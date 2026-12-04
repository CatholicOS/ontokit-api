"""Request middleware for OntoKit API."""

import logging
import time
import uuid
from typing import Any

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ontokit.core.api_paths import (
    ANONYMOUS_BEACON_PATH_PATTERN,
    ANONYMOUS_SAVE_PATH_PATTERN,
    DRAFT_INTAKE_PATH_PATTERN,
)
from ontokit.core.limits import MAX_ANONYMOUS_REQUEST_BYTES, MAX_DRAFT_REQUEST_BYTES

logger = logging.getLogger(__name__)


class _RequestBodyLimitMiddleware:
    """Reject oversized request bodies before request parsing.

    ``Content-Length`` provides an early refusal for honest clients. The
    bounded pre-read is authoritative for chunked, missing, or spoofed lengths;
    the downstream application is not invoked until the complete body is known
    to fit.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        max_body_bytes: int,
    ) -> None:
        self.app = app
        self.max_body_bytes = max_body_bytes

    # Streaming subclasses count the body in flight and never buffer it.
    streaming = False

    @staticmethod
    def _is_limited_request(scope: Scope) -> bool:
        raise NotImplementedError

    @staticmethod
    def _declared_length(scope: Scope) -> int | None:
        values = [
            value for name, value in scope.get("headers", []) if name.lower() == b"content-length"
        ]
        if not values:
            return None
        try:
            lengths = {int(value) for value in values}
        except ValueError:
            return -1
        if len(lengths) != 1:
            return -1
        return lengths.pop()

    @staticmethod
    async def _respond(
        scope: Scope,
        receive: Receive,
        send: Send,
        status_code: int,
        detail: str,
    ) -> None:
        response = JSONResponse(status_code=status_code, content={"detail": detail})
        await response(scope, receive, send)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self._is_limited_request(scope):
            await self.app(scope, receive, send)
            return

        declared = self._declared_length(scope)
        if declared is not None and declared < 0:
            await self._respond(scope, receive, send, 400, "Invalid Content-Length")
            return
        if declared is not None and declared > self.max_body_bytes:
            await self._respond(scope, receive, send, 413, "Request body too large")
            return
        if self.streaming:
            await self._stream(scope, receive, send)
            return
        body = bytearray()
        total = 0
        disconnected = False
        while True:
            message = await receive()
            if message["type"] == "http.request":
                chunk = message.get("body", b"")
                total += len(chunk)
                if total > self.max_body_bytes:
                    await self._respond(scope, receive, send, 413, "Request body too large")
                    return
                body.extend(chunk)
                if not message.get("more_body", False):
                    break
            elif message["type"] == "http.disconnect":
                disconnected = True
                break

        replayed_body = False

        async def replay() -> Message:
            nonlocal replayed_body
            if not replayed_body and body:
                replayed_body = True
                return {
                    "type": "http.request",
                    "body": bytes(body),
                    "more_body": disconnected,
                }
            if disconnected:
                return {"type": "http.disconnect"}
            if not replayed_body:
                replayed_body = True
            return {"type": "http.request", "body": b"", "more_body": False}

        await self.app(scope, replay, send)


    async def _stream(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Count the body as the application reads it; hold no copy in memory.

        Past the limit the application sees a disconnect, its own response is
        dropped, and the client gets 413.
        """
        total = 0
        exceeded = False
        started = False

        async def counted() -> Message:
            nonlocal total, exceeded
            if exceeded:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                total += len(message.get("body", b""))
                if total > self.max_body_bytes:
                    exceeded = True
                    return {"type": "http.disconnect"}
            return message

        async def guarded(message: Message) -> None:
            nonlocal started
            if exceeded and not started:
                return
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, counted, guarded)
        except Exception:
            if not exceeded or started:
                raise
        if exceeded and not started:
            await self._respond(scope, receive, send, 413, "Request body too large")


class AnonymousSuggestionBodyLimitMiddleware(_RequestBodyLimitMiddleware):
    def __init__(self, app: ASGIApp, *, max_body_bytes: int = MAX_ANONYMOUS_REQUEST_BYTES) -> None:
        super().__init__(app, max_body_bytes=max_body_bytes)

    @staticmethod
    def _is_limited_request(scope: Scope) -> bool:
        if scope["type"] != "http":
            return False
        method = scope.get("method", "")
        path = scope.get("path", "")
        return bool(
            (method == "PUT" and ANONYMOUS_SAVE_PATH_PATTERN.fullmatch(path))
            or (method == "POST" and ANONYMOUS_BEACON_PATH_PATTERN.fullmatch(path))
        )


class DraftIntakeBodyLimitMiddleware(_RequestBodyLimitMiddleware):
    # The draft route authenticates only after the body arrives, so an
    # unauthenticated caller must not be able to make the process hold it.
    streaming = True

    def __init__(self, app: ASGIApp, *, max_body_bytes: int = MAX_DRAFT_REQUEST_BYTES) -> None:
        super().__init__(app, max_body_bytes=max_body_bytes)

    @staticmethod
    def _is_limited_request(scope: Scope) -> bool:
        return (
            scope["type"] == "http"
            and scope["method"] == "POST"
            and DRAFT_INTAKE_PATH_PATTERN.fullmatch(scope["path"]) is not None
        )


class RequestIDMiddleware(BaseHTTPMiddleware):
    """Attach a unique request ID to every request and include it in the response.

    If the client sends an ``X-Request-ID`` header the value is reused;
    otherwise a new UUID4 is generated.  The ID is stored in
    ``request.state.request_id`` so downstream code can reference it and is
    returned in the ``X-Request-ID`` response header.
    """

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        request_id = request.headers.get("x-request-id") or str(uuid.uuid4())
        request.state.request_id = request_id

        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response


class AccessLogMiddleware(BaseHTTPMiddleware):
    """Log every request with method, path, status code and duration."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        start = time.perf_counter()

        response = await call_next(request)

        duration_ms = (time.perf_counter() - start) * 1000
        request_id = getattr(request.state, "request_id", "-")

        logger.info(
            "%s %s %d %.1fms [%s]",
            request.method,
            request.url.path,
            response.status_code,
            duration_ms,
            request_id,
        )

        return response


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Add standard security headers to every response."""

    def __init__(self, app: Any, *, is_production: bool = False) -> None:
        super().__init__(app)
        self.is_production = is_production

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)

        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-XSS-Protection"] = "1; mode=block"
        response.headers["Content-Security-Policy"] = "default-src 'self'; frame-ancestors 'none'"

        if self.is_production:
            response.headers["Strict-Transport-Security"] = (
                "max-age=63072000; includeSubDomains; preload"
            )

        return response
