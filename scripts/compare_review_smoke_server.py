"""Run the API for a local compare-review smoke or web end-to-end run.

Bypasses token validation: every request acts as the user named in the
``X-Smoke-User`` header (default ``smoke-editor``). Never deploy this script.
It binds to 127.0.0.1 only. Environment variables select the database, Redis,
and repository directory as for the normal API.

    uv run python scripts/compare_review_smoke_server.py [port]
"""

import sys

import uvicorn
from fastapi import Request

from ontokit.core import auth
from ontokit.main import app


def _user(request: Request) -> auth.CurrentUser:
    return auth.CurrentUser(
        id=request.headers.get("x-smoke-user", "smoke-editor"),
        email="smoke@example.test",
        name="Smoke User",
        username="smoke",
    )


async def _required(request: Request) -> auth.CurrentUser:
    return _user(request)


async def _optional(request: Request) -> auth.CurrentUser | None:
    return _user(request)


app.dependency_overrides[auth.get_current_user] = _required
app.dependency_overrides[auth.get_current_user_optional] = _optional

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]) if len(sys.argv) > 1 else 8710)
