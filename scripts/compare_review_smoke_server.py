"""Run the API for a local compare-review smoke or web end-to-end run.

DANGER: this script turns authentication OFF. Every request acts as the user
named in the ``X-Smoke-User`` header (default ``smoke-editor``). It exists for
a developer's own machine and disposable test data only.

It refuses to start unless all of these hold:

- it runs as a script (importing it gives no application object to serve);
- ``ONTOKIT_SMOKE_AUTH_BYPASS=1`` is set for this one command;
- ``APP_ENV`` is unset or ``development``, and no hosting-platform marker is set;
- the process is not inside a container;
- the database and Redis hosts are loopback addresses.

It binds to 127.0.0.1 only and offers no option to change that. It is left out
of the Python package, the source distribution, and the Docker images.

    ONTOKIT_SMOKE_AUTH_BYPASS=1 uv run python scripts/compare_review_smoke_server.py [port]
"""

from __future__ import annotations

import ipaddress
import os
import sys
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

OPT_IN = "ONTOKIT_SMOKE_AUTH_BYPASS"
BIND_HOST = "127.0.0.1"
# Set by hosting platforms and by this project's production deployment.
DEPLOYMENT_MARKERS = (
    "RAILWAY_ENVIRONMENT",
    "RAILWAY_PROJECT_ID",
    "RAILWAY_SERVICE_ID",
    "KUBERNETES_SERVICE_HOST",
    "PROD_ENVIRONMENT_READY",
    "FLY_APP_NAME",
    "DYNO",
    "K_SERVICE",
    "AWS_EXECUTION_ENV",
    "ECS_CONTAINER_METADATA_URI",
    "ECS_CONTAINER_METADATA_URI_V4",
)
BANNER = """
######################################################################
#  COMPARE-REVIEW SMOKE SERVER: AUTHENTICATION IS DISABLED           #
#  Any caller can act as any user. Local test data only.             #
#  Bound to 127.0.0.1. Never run this in a deployment.               #
######################################################################
"""


def _is_loopback(host: str | None) -> bool:
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def refusal(
    environ: Mapping[str, str],
    *,
    app_env: str,
    service_urls: Mapping[str, str],
    in_container: bool,
) -> str | None:
    """Return why the server must not start, or None when it may."""
    if environ.get(OPT_IN) != "1":
        return f"set {OPT_IN}=1 for this command to confirm that authentication will be off"
    declared = environ.get("APP_ENV", "development")
    if declared != "development" or app_env != "development":
        return "APP_ENV is not development"
    for marker in DEPLOYMENT_MARKERS:
        if environ.get(marker):
            return f"the deployment marker {marker} is set"
    if in_container:
        return "the process runs inside a container"
    for name, url in service_urls.items():
        if not _is_loopback(urlsplit(url).hostname):
            return f"{name} does not point at a loopback host"
    return None


def _in_container() -> bool:
    return os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv")


def main(argv: list[str]) -> int:
    if os.environ.get(OPT_IN) != "1":
        print(
            f"Refusing to start the smoke server: set {OPT_IN}=1 for this command "
            "to confirm that authentication will be off.",
            file=sys.stderr,
        )
        return 2

    from ontokit.core.config import settings

    reason = refusal(
        os.environ,
        app_env=settings.app_env,
        service_urls={
            "DATABASE_URL": str(settings.database_url),
            "REDIS_URL": str(settings.redis_url),
        },
        in_container=_in_container(),
    )
    if reason is not None:
        print(f"Refusing to start the smoke server: {reason}.", file=sys.stderr)
        return 2
    port = int(argv[1]) if len(argv) > 1 else 8710

    import uvicorn
    from fastapi import Request

    from ontokit.core import auth
    from ontokit.main import app

    def _user(request: Request) -> Any:
        return auth.CurrentUser(
            id=request.headers.get("x-smoke-user", "smoke-editor"),
            email="smoke@example.test",
            name="Smoke User",
            username="smoke",
        )

    async def _required(request: Request) -> Any:
        return _user(request)

    async def _optional(request: Request) -> Any:
        return _user(request)

    app.dependency_overrides[auth.get_current_user] = _required
    app.dependency_overrides[auth.get_current_user_optional] = _optional

    print(BANNER, file=sys.stderr, flush=True)
    uvicorn.run(app, host=BIND_HOST, port=port)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
