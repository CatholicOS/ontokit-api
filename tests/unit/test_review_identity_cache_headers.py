from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from fastapi import Depends, FastAPI, Response
from httpx import ASGITransport, AsyncClient

from ontokit.api.routes import pull_requests
from ontokit.core.auth import CurrentUser, get_current_user_optional
from ontokit.core.database import get_db
from ontokit.schemas.pull_request import PRListResponse, PRResponse, PRUser
from ontokit.services.reader_privacy import SeesIdentity

PROJECT_ID = UUID("00000000-0000-4000-8000-000000000001")
AUTHOR = PRUser(id="test-author", name="Test Author", email="author@example.test")


@pytest.mark.parametrize("suffix", ["", "/1"], ids=["list", "detail"])
@pytest.mark.parametrize(
    "membership", [True, False, None], ids=["member", "stranger", "signed-out"]
)
async def test_review_response_cache_headers(suffix: str, membership: bool | None) -> None:
    app = FastAPI()
    app.include_router(pull_requests.router)
    db = AsyncMock()
    db.scalar.return_value = membership
    pr = PRResponse(
        id=UUID("00000000-0000-4000-8000-000000000002"),
        project_id=PROJECT_ID,
        pr_number=1,
        title="Synthetic review",
        source_branch="proposal",
        target_branch="main",
        status="open",
        author_id=AUTHOR.id,
        author=AUTHOR,
        created_at=datetime(2026, 12, 10, tzinfo=UTC),
    )
    service = AsyncMock()
    service.get_pull_request.return_value = pr
    service.list_pull_requests.return_value = PRListResponse(items=[pr], total=1, skip=0, limit=20)

    async def get_test_user() -> CurrentUser | None:
        return CurrentUser(id="test-reader") if membership is not None else None

    async def get_test_db() -> AsyncMock:
        return db

    async def get_test_service() -> AsyncMock:
        return service

    app.dependency_overrides[get_current_user_optional] = get_test_user
    app.dependency_overrides[get_db] = get_test_db
    app.dependency_overrides[pull_requests.get_service] = get_test_service

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/{PROJECT_ID}/pull-requests{suffix}")

    assert response.status_code == 200
    data = response.json()
    item = data if suffix else data["items"][0]
    assert item["title"] == pr.title
    assert item["author_id"] == (AUTHOR.id if membership else None)
    assert item["author"] == (AUTHOR.model_dump() if membership else None)
    assert db.scalar.await_count == (0 if membership is None else 1)
    assert response.headers.get("cache-control") == "private"
    assert response.headers.get("vary") == "Authorization"


@pytest.mark.parametrize(
    ("vary", "expected_vary"),
    [
        ("Accept-Language", "Accept-Encoding, Accept-Language, Authorization"),
        ("authorization", "Accept-Encoding, authorization"),
        ("*", "*"),
    ],
)
async def test_review_cache_headers_merge(vary: str, expected_vary: str) -> None:
    app = FastAPI()
    original_cache = 'Public, max-age=60, s-maxage=120, private="X-Name", no-cache="X-A, X-B"'

    async def get_test_user() -> None:
        return None

    async def get_test_db() -> AsyncMock:
        return AsyncMock()

    async def set_existing_headers(response: Response) -> None:
        response.headers.append("Cache-Control", original_cache)
        response.headers.append("Cache-Control", "no-store")
        if vary != "*":
            response.headers.append("Vary", "Accept-Encoding")
        response.headers.append("Vary", vary)

    @app.get("/review/{project_id}", dependencies=[Depends(set_existing_headers)])
    async def review(sees_identity: SeesIdentity) -> dict[str, bool]:
        return {"sees_identity": sees_identity}

    @app.get("/public", dependencies=[Depends(set_existing_headers)])
    async def public() -> dict[str, bool]:
        return {"public": True}

    app.dependency_overrides[get_current_user_optional] = get_test_user
    app.dependency_overrides[get_db] = get_test_db

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        review_response = await client.get(f"/review/{PROJECT_ID}")
        control = await client.get("/public")

    assert control.status_code == 200
    assert control.json() == {"public": True}
    assert control.headers.get_list("cache-control") == [original_cache, "no-store"]
    assert control.headers["vary"] == (f"Accept-Encoding, {vary}" if vary != "*" else "*")
    assert review_response.status_code == 200
    assert review_response.json() == {"sees_identity": False}
    assert (
        review_response.headers["cache-control"]
        == 'private, max-age=60, no-cache="X-A, X-B", no-store'
    )
    assert review_response.headers["vary"] == expected_vary
