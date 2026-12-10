"""Regression tests for pull-request comment nesting and public serialization."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from ontokit.api.routes import pull_requests
from ontokit.core.auth import CurrentUser, get_current_user_optional
from ontokit.core.database import get_db
from ontokit.models.pull_request import PullRequestComment
from ontokit.schemas.pull_request import CommentCreate, CommentUpdate
from ontokit.services.pull_request_service import PullRequestService

REPLY_LIMIT = 10
PROJECT_ID = UUID(int=1)
PR_ID = UUID(int=2)
AUTHOR = CurrentUser(id="synthetic-author", name="Test Author", email="author@example.test")
CREATED_AT = datetime(2026, 12, 10, tzinfo=UTC)
COMMENTS_URL = f"/{PROJECT_ID}/pull-requests/1/comments"


def make_comment(number: int, parent: PullRequestComment | None = None) -> PullRequestComment:
    return PullRequestComment(
        id=UUID(int=100 + number),
        pull_request_id=PR_ID,
        author_id=AUTHOR.id,
        author_name=AUTHOR.name,
        author_email=AUTHOR.email,
        body=f"Comment {number}",
        parent_id=parent.id if parent else None,
        created_at=CREATED_AT + timedelta(seconds=number),
    )


def make_chain(length: int) -> list[PullRequestComment]:
    comments = [make_comment(0)]
    for number in range(1, length):
        comments.append(make_comment(number, comments[-1]))
    return comments


def scalar_result(value: object) -> Mock:
    return Mock(scalar_one_or_none=Mock(return_value=value))


@pytest.fixture
def service_and_db(
    mock_db_session: AsyncMock,
) -> tuple[PullRequestService, AsyncMock]:
    project = Mock(is_public=True, members=[Mock(user_id=AUTHOR.id, role="editor")])
    pr = Mock(id=PR_ID, author_id="synthetic-pr-author", github_pr_number=42)
    mock_db_session.execute.side_effect = [scalar_result(project), scalar_result(pr)]
    service = PullRequestService(
        mock_db_session,
        git_service=Mock(),
        github_service=Mock(create_comment=AsyncMock()),
        user_service=Mock(),
    )
    return service, mock_db_session


@pytest.mark.parametrize("parent_depth", [REPLY_LIMIT - 1, REPLY_LIMIT, 1100])
async def test_create_reply_checks_its_absolute_depth(
    service_and_db: tuple[PullRequestService, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
    parent_depth: int,
) -> None:
    service, db = service_and_db
    project, pr = db.execute.side_effect
    chain = make_chain(parent_depth + 1)
    parent = chain[-1]
    db.execute.side_effect = [
        project,
        pr,
        *(scalar_result(comment) for comment in reversed(chain)),
    ]
    halt = AsyncMock()
    monkeypatch.setattr(service, "_halt_linked_suggestion_auto_accept", halt)

    def refresh(comment: PullRequestComment, *_attrs: object) -> None:
        comment.id = UUID(int=9000)
        comment.created_at = CREATED_AT

    db.refresh.side_effect = refresh
    reply = CommentCreate(body="Reply", parent_id=parent.id)

    if parent_depth >= REPLY_LIMIT:
        with pytest.raises(HTTPException) as exc:
            await service.create_comment(PROJECT_ID, 1, reply, AUTHOR)
        assert exc.value.status_code == 422
        assert str(REPLY_LIMIT) in exc.value.detail
        db.add.assert_not_called()
        db.commit.assert_not_awaited()
        halt.assert_not_awaited()
    else:
        response = await service.create_comment(PROJECT_ID, 1, reply, AUTHOR)
        assert response.parent_id == parent.id
        assert response.replies == []
        db.add.assert_called_once()
        db.commit.assert_awaited_once()
        halt.assert_awaited_once_with(PR_ID)

    # The two initial lookups are for the project and PR. Ancestry reads
    # stay scoped to this PR and stop once the limit has been established.
    ancestor_queries = db.execute.await_args_list[2:]
    assert 1 <= len(ancestor_queries) <= REPLY_LIMIT
    for lookup, ancestor in zip(ancestor_queries, reversed(chain), strict=False):
        assert set(lookup.args[0].compile().params.values()) == {ancestor.id, PR_ID}
    service.github_service.create_comment.assert_not_awaited()


@pytest.mark.parametrize(
    ("chain_length", "member"),
    [(3, True), (1101, True), (1101, False)],
    ids=["ordinary-thread", "legacy-member", "legacy-public-reader"],
)
async def test_list_comment_subthreads_at_public_boundary(
    service_and_db: tuple[PullRequestService, AsyncMock],
    chain_length: int,
    member: bool,
) -> None:
    service, db = service_and_db
    project, pr = db.execute.side_effect
    chain = make_chain(chain_length)
    sibling = make_comment(chain_length, chain[0])
    second_root = make_comment(chain_length + 1)
    comments = [*chain, sibling, second_root]
    result = Mock()
    result.scalars.return_value.all.return_value = comments
    db.execute.side_effect = [project, pr, result]
    db.scalar.return_value = member

    app = FastAPI()
    app.include_router(pull_requests.router)

    async def get_test_service() -> PullRequestService:
        return service

    async def get_test_user() -> CurrentUser:
        return CurrentUser(id="synthetic-reader")

    async def get_test_db() -> AsyncMock:
        return db

    app.dependency_overrides.update(
        {
            pull_requests.get_service: get_test_service,
            get_current_user_optional: get_test_user,
            get_db: get_test_db,
        }
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(COMMENTS_URL)

    assert response.status_code == 200
    data = response.json()
    roots = [*chain[:: REPLY_LIMIT + 1], second_root]
    assert data["total"] == len(roots)
    assert [item["id"] for item in data["items"]] == [str(root.id) for root in roots]
    assert [reply["id"] for reply in data["items"][0]["replies"]] == [
        str(chain[1].id),
        str(sibling.id),
    ]

    by_id = {str(comment.id): comment for comment in comments}
    seen = set()
    pending = [(item, 0) for item in data["items"]]
    while pending:
        item, depth = pending.pop()
        assert depth <= REPLY_LIMIT
        assert item["id"] not in seen
        seen.add(item["id"])
        comment = by_id[item["id"]]
        assert item["body"] == comment.body
        assert item["parent_id"] == (str(comment.parent_id) if comment.parent_id else None)
        assert item["author_id"] == (AUTHOR.id if member else None)
        assert item["author"] == (
            {"id": AUTHOR.id, "name": AUTHOR.name, "email": AUTHOR.email} if member else None
        )
        for reply in item["replies"]:
            assert reply["parent_id"] == item["id"]
            pending.append((reply, depth + 1))
    assert seen == by_id.keys()


async def test_update_comment_returns_bounded_subtree(
    service_and_db: tuple[PullRequestService, AsyncMock],
) -> None:
    service, db = service_and_db
    project, pr = db.execute.side_effect
    chain = make_chain(REPLY_LIMIT + 2)
    for parent, child in zip(chain, chain[1:], strict=False):
        parent.replies.append(child)
    db.execute.side_effect = [project, pr, scalar_result(chain[0])]

    response = await service.update_comment(
        PROJECT_ID, 1, chain[0].id, CommentUpdate(body="Edited"), AUTHOR
    )

    assert response.body == "Edited"
    for comment in chain[1 : REPLY_LIMIT + 1]:
        (response,) = response.replies
        assert response.id == comment.id
    assert response.replies == []
