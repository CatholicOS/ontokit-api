"""Entity-level comparison between two refs of a project's ontology."""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import StringConstraints
from rdflib import Graph
from sqlalchemy.ext.asyncio import AsyncSession

from ontokit.core.auth import CurrentUser, OptionalUser, RequiredUser
from ontokit.core.database import get_db
from ontokit.core.limits import MAX_TURTLE_PAYLOAD_BYTES
from ontokit.git import GitRepositoryService, get_git_service, serialize_deterministic
from ontokit.schemas.compare import (
    ApplyRequest,
    ApplyResponse,
    BulkDecisionRequest,
    CompareChangeType,
    CompareItem,
    CompareOrigin,
    CompareResponse,
    CompareSummary,
    CompareValue,
    DecisionFilter,
    DecisionListResponse,
    DecisionSetRequest,
    DecisionSetResponse,
    StoredDecision,
)
from ontokit.schemas.pull_request import PRCreate
from ontokit.services.branch_lock import branch_write_locks, pull_request_write_locks
from ontokit.services.commit_identity import resolve_commit_author
from ontokit.services.compare_decision_service import (
    CompareDecisionService,
    DecisionError,
    DecisionInput,
)
from ontokit.services.compare_service import (
    ApplyError,
    CompareFilters,
    CompareResult,
    CompareTooLarge,
    InvalidCompareCursor,
    StaleCompareCursor,
    apply_accepted,
    compare_cache,
    compare_graphs,
    page_items,
)
from ontokit.services.compare_service import (
    CompareItem as CompareItemData,
)
from ontokit.services.ontology import FORMAT_MAP
from ontokit.services.project_service import get_project_service
from ontokit.services.pull_request_service import get_pull_request_service
from ontokit.services.statement_origin_service import (
    StatementOriginService,
    collect_translation_digests,
)

logger = logging.getLogger(__name__)

router = APIRouter()

# Refs are branch names or commit hashes; NUL and over-long values are refused.
_Ref = Annotated[str, StringConstraints(pattern=r"^[^\x00]+$", min_length=1, max_length=255)]
_FilterText = Annotated[str, StringConstraints(pattern=r"^[^\x00]*$", max_length=64)]
_MAX_FILTER_VALUES = 50

# Cap on changed statements in one comparison. A full FOLIO re-import stays well under it.
MAX_COMPARE_CHANGES = 250_000
# Page size cap: the response cap for one call.
MAX_COMPARE_PAGE = 500
MAX_REVIEW_SOURCE_BYTES = MAX_TURTLE_PAYLOAD_BYTES
MAX_COMPARE_RESPONSE_BYTES = 8 * 1024 * 1024
# Parsing two ontologies is CPU-heavy; bound concurrent fresh computations per process.
_compute_slots = asyncio.Semaphore(2)


def get_git() -> GitRepositoryService:
    return get_git_service()


def review_rdf_format(filename: str) -> str:
    ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    rdf_format = FORMAT_MAP.get(ext)
    if rdf_format is None or rdf_format not in {"xml", "turtle", "n3", "nt"}:
        raise ValueError(f"Unsupported file format: {ext or 'none'}")
    return rdf_format


def parse_review_graph(content: bytes, filename: str) -> Graph:
    if len(content) > MAX_REVIEW_SOURCE_BYTES:
        raise CompareTooLarge("The RDF source file exceeds the 50 MiB review limit.")
    return Graph().parse(data=content, format=review_rdf_format(filename))


def _resolve(
    git: GitRepositoryService, project_id: UUID, base: str, head: str
) -> tuple[str, str, bool]:
    """Return both commit SHAs and whether ``head`` names a branch."""
    repo = git.get_repository(project_id)
    head_is_branch = f"refs/heads/{head}" in repo.repo.references
    return repo.get_branch_commit_hash(base), repo.get_branch_commit_hash(head), head_is_branch


def _compute(
    git: GitRepositoryService, project_id: UUID, filename: str, base_sha: str, head_sha: str
) -> CompareResult:
    key = (str(project_id), filename, base_sha, head_sha)
    cached = compare_cache.get(key)
    if cached is not None:
        return cached
    repo = git.get_repository(project_id)
    base_graph = parse_review_graph(repo.read_file(base_sha, filename), filename)
    head_graph = parse_review_graph(repo.read_file(head_sha, filename), filename)
    result = compare_graphs(base_graph, head_graph, max_changes=MAX_COMPARE_CHANGES)
    collect_translation_digests(head_graph, result)
    compare_cache.put(key, result)
    return result


_EDITOR_ROLES = ("owner", "admin", "editor")


@dataclass(slots=True)
class _Comparison:
    base_sha: str
    head_sha: str
    items: list[CompareItemData]
    filename: str = ""
    base_is_branch: bool = False


async def _comparison(
    project_id: UUID,
    db: AsyncSession,
    git: GitRepositoryService,
    user: CurrentUser | None,
    base: str,
    head: str,
    *,
    require_editor: bool = False,
) -> _Comparison:
    """Check access, resolve both refs, and return the origin-tagged items."""
    project = await get_project_service(db).get(project_id, user)
    role = project.user_role
    if require_editor and role not in _EDITOR_ROLES:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Must be an editor or higher to review")
    if not project.source_file_path or not git.repository_exists(project_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Project has no ontology history")
    filename = project.git_ontology_path or os.path.basename(project.source_file_path)

    try:
        base_sha, head_sha, head_is_branch = await asyncio.to_thread(
            _resolve, git, project_id, base, head
        )
    except ValueError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc

    try:
        async with _compute_slots:
            result = await asyncio.to_thread(
                _compute, git, project_id, filename, base_sha, head_sha
            )
    except KeyError as exc:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, "The ontology file is missing at one of the refs"
        ) from exc
    except CompareTooLarge as exc:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, str(exc)) from exc
    except Exception as exc:
        logger.warning("Compare failed for project %s: %s", project_id, exc)
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "The ontology could not be parsed at one ref"
        ) from exc

    items = await StatementOriginService(db).tag(
        project_id, result, head_branch=head if head_is_branch else None
    )
    base_is_branch = await asyncio.to_thread(
        lambda: f"refs/heads/{base}" in git.get_repository(project_id).repo.references
    )
    return _Comparison(
        base_sha,
        head_sha,
        items,
        filename,
        base_is_branch,
    )


def _value(value: Any) -> CompareValue | None:
    return CompareValue.model_validate(value) if value is not None else None


@router.get("/{project_id}/compare", response_model=CompareResponse)
async def compare_refs(
    project_id: UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
    git: Annotated[GitRepositoryService, Depends(get_git)],
    user: OptionalUser,
    base: Annotated[_Ref, Query(description="Base branch name or commit hash")],
    head: Annotated[_Ref, Query(description="Head branch name or commit hash")],
    change_type: Annotated[
        list[CompareChangeType] | None, Query(max_length=_MAX_FILTER_VALUES)
    ] = None,
    language: Annotated[list[_FilterText] | None, Query(max_length=_MAX_FILTER_VALUES)] = None,
    origin: Annotated[list[CompareOrigin] | None, Query(max_length=3)] = None,
    entity_type: Annotated[list[_FilterText] | None, Query(max_length=_MAX_FILTER_VALUES)] = None,
    decision: Annotated[list[DecisionFilter] | None, Query(max_length=4)] = None,
    limit: int = Query(default=100, ge=1, le=MAX_COMPARE_PAGE),
    cursor: str | None = Query(default=None, max_length=512),
) -> Response:
    """List every entity-level change from ``base`` to ``head``, grouped by entity.

    The summary counts the whole comparison; ``total`` counts the filtered items.
    Each item carries the reviewer's mark for this base and head, if any.
    A cursor is bound to the commits and filters it was issued for. A moved
    ref or a changed origin or decision filter result requires a fresh page.
    """
    comparison = await _comparison(project_id, db, git, user, base, head)
    marks = await CompareDecisionService(db).load(project_id, base, head)
    items = CompareDecisionService.apply(
        comparison.items, marks, comparison.base_sha, comparison.head_sha
    )

    filters = CompareFilters(
        change_type=change_type or (),
        language=[value.lower() for value in language or ()],
        origin=origin or (),
        entity_type=entity_type or (),
        decision=decision or (),
    )
    try:
        page = page_items(
            items,
            base_sha=comparison.base_sha,
            head_sha=comparison.head_sha,
            filters=filters,
            limit=limit,
            cursor=cursor,
        )
    except StaleCompareCursor as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except InvalidCompareCursor as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    response = CompareResponse(
        base=base,
        head=head,
        base_sha=comparison.base_sha,
        head_sha=comparison.head_sha,
        summary=CompareSummary.model_validate(page.summary),
        total=page.total,
        items=[CompareItem.model_validate(item) for item in page.items],
        next_cursor=page.next_cursor,
    )
    content = response.model_dump_json().encode()
    if len(content) > MAX_COMPARE_RESPONSE_BYTES:
        raise HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE,
            "The compare response exceeds 8 MiB. Request a smaller page or narrower filters.",
        )
    return Response(content=content, media_type="application/json")


async def _decision_target(
    project_id: UUID,
    db: AsyncSession,
    git: GitRepositoryService,
    user: CurrentUser,
    request: BulkDecisionRequest | DecisionSetRequest | ApplyRequest,
) -> _Comparison:
    comparison = await _comparison(
        project_id, db, git, user, request.base, request.head, require_editor=True
    )
    seen = (request.base_sha, request.head_sha)
    if not (comparison.base_sha.startswith(seen[0]) and comparison.head_sha.startswith(seen[1])):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {
                "message": "The compared refs moved; reload the comparison before deciding.",
                "base_sha": comparison.base_sha,
                "head_sha": comparison.head_sha,
            },
        )
    return comparison


async def _require_current_refs(
    git: GitRepositoryService,
    project_id: UUID,
    base: str,
    head: str,
    comparison: _Comparison,
) -> None:
    """Check the immutable comparison again while the write locks are held."""
    try:
        base_sha, head_sha, _ = await asyncio.to_thread(_resolve, git, project_id, base, head)
    except ValueError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "A reviewed ref no longer exists") from exc
    if (base_sha, head_sha) != (comparison.base_sha, comparison.head_sha):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {
                "message": "The compared refs moved; reload the comparison.",
                "base_sha": base_sha,
                "head_sha": head_sha,
            },
        )


async def _store(
    project_id: UUID,
    db: AsyncSession,
    user: CurrentUser,
    request: BulkDecisionRequest | DecisionSetRequest,
    comparison: _Comparison,
    inputs: list[DecisionInput],
) -> DecisionSetResponse:
    try:
        updated = await CompareDecisionService(db).upsert(
            project_id=project_id,
            base_ref=request.base,
            head_ref=request.head,
            base_sha=comparison.base_sha,
            head_sha=comparison.head_sha,
            items=comparison.items,
            inputs=inputs,
            user_id=user.id,
        )
    except DecisionError as exc:
        await db.rollback()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    await db.commit()
    return DecisionSetResponse(updated=updated)


@router.put("/{project_id}/compare/decisions", response_model=DecisionSetResponse)
async def set_decisions(
    project_id: UUID,
    request: DecisionSetRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    git: Annotated[GitRepositoryService, Depends(get_git)],
    user: RequiredUser,
) -> DecisionSetResponse:
    """Accept, reject, or reset (``pending``) individual changes, with optional edits.

    ``base_sha`` and ``head_sha`` name the commits the reviewer saw; if either
    ref has moved since, nothing is stored and the response is 409.
    """
    comparison = await _decision_target(project_id, db, git, user, request)
    inputs = [
        DecisionInput(entry.change_id, entry.decision, entry.edited_value, entry.comment)
        for entry in request.decisions
    ]
    async with branch_write_locks(db, project_id, {request.base, request.head}):
        await _require_current_refs(git, project_id, request.base, request.head, comparison)
        return await _store(project_id, db, user, request, comparison, inputs)


@router.post("/{project_id}/compare/decisions/bulk", response_model=DecisionSetResponse)
async def set_decisions_by_filter(
    project_id: UUID,
    request: BulkDecisionRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    git: Annotated[GitRepositoryService, Depends(get_git)],
    user: RequiredUser,
) -> DecisionSetResponse:
    """Set one decision on every change matching the filters, such as all Spanish labels."""
    comparison = await _decision_target(project_id, db, git, user, request)
    async with branch_write_locks(db, project_id, {request.base, request.head}):
        await _require_current_refs(git, project_id, request.base, request.head, comparison)
        marks = await CompareDecisionService(db).load(project_id, request.base, request.head)
        items = CompareDecisionService.apply(
            comparison.items, marks, comparison.base_sha, comparison.head_sha
        )
        wanted = request.filters
        filters = CompareFilters(
            change_type=wanted.change_type,
            language=[value.lower() for value in wanted.language],
            origin=wanted.origin,
            entity_type=wanted.entity_type,
            decision=wanted.decision,
        )
        inputs = [
            DecisionInput(item.change_id, request.decision, None, request.comment)
            for item in items
            if filters.matches(item)
        ]
        if not inputs:
            await db.commit()
            return DecisionSetResponse(updated=0)
        return await _store(project_id, db, user, request, comparison, inputs)


@router.get("/{project_id}/compare/decisions", response_model=DecisionListResponse)
async def list_decisions(
    project_id: UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
    git: Annotated[GitRepositoryService, Depends(get_git)],
    user: OptionalUser,
    base: Annotated[_Ref, Query()],
    head: Annotated[_Ref, Query()],
    limit: int = Query(default=100, ge=1, le=MAX_COMPARE_PAGE),
    cursor: str | None = Query(default=None, pattern=r"^[0-9a-f]{32}$"),
) -> DecisionListResponse:
    """List stored marks in change ID order, flagging stale and orphaned ones."""
    comparison = await _comparison(project_id, db, git, user, base, head)
    rows = await CompareDecisionService(db).load(
        project_id, base, head, cursor=cursor, limit=limit + 1
    )
    marks = rows[:limit]
    orphaned = set(CompareDecisionService.orphaned(comparison.items, marks))
    return DecisionListResponse(
        base=base,
        head=head,
        base_sha=comparison.base_sha,
        head_sha=comparison.head_sha,
        items=[
            StoredDecision(
                change_id=mark.change_id,
                decision=mark.decision,  # type: ignore[arg-type]
                edited_value=_value(mark.edited_value),
                comment=mark.comment,
                user_id=mark.user_id,
                updated_at=mark.updated_at.isoformat() if mark.updated_at else None,
                base_sha=mark.base_sha,
                head_sha=mark.head_sha,
                stale=(mark.base_sha, mark.head_sha) != (comparison.base_sha, comparison.head_sha),
                orphaned=mark.change_id in orphaned,
            )
            for mark in marks
        ],
        next_cursor=marks[-1].change_id if len(rows) > limit else None,
    )


def _slug(ref: str) -> str:
    slug = "".join(ch if ch.isalnum() else "-" for ch in ref.lower()).strip("-")
    return "-".join(part for part in slug.split("-") if part)[:40] or "head"


def _build_review(
    git: GitRepositoryService,
    project_id: UUID,
    comparison: _Comparison,
    accepted: list[CompareItemData],
) -> bytes:
    """Parse both commits and return the base with the accepted changes, serialized."""
    repo = git.get_repository(project_id)
    filename = comparison.filename
    base_graph = parse_review_graph(repo.read_file(comparison.base_sha, filename), filename)
    head_graph = parse_review_graph(repo.read_file(comparison.head_sha, filename), filename)
    return serialize_deterministic(apply_accepted(base_graph, head_graph, accepted)).encode()


@router.post(
    "/{project_id}/compare/apply",
    response_model=ApplyResponse,
    status_code=status.HTTP_201_CREATED,
)
async def apply_accepted_changes(
    project_id: UUID,
    request: ApplyRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    git: Annotated[GitRepositoryService, Depends(get_git)],
    user: RequiredUser,
) -> ApplyResponse:
    """Open a pull request into ``base`` that holds only the accepted changes.

    The base commit gets every accepted change (with the reviewer's edits) and
    nothing else, is committed to a new ``review/`` branch, and goes through
    the normal pull request and merge path. Rejected, pending, and undecided
    changes stay out. Every accepted change that needs a new entity must have
    that entity's ``entity_added`` accepted too.
    """
    comparison = await _decision_target(project_id, db, git, user, request)
    if not comparison.base_is_branch:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "The base must be a branch to open a pull request",
        )
    if FORMAT_MAP.get(os.path.splitext(comparison.filename)[1].lower()) != "turtle":
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Applying changes needs a project whose ontology is stored as Turtle",
        )
    marks = await CompareDecisionService(db).load(project_id, request.base, request.head)
    items = CompareDecisionService.apply(
        comparison.items, marks, comparison.base_sha, comparison.head_sha
    )
    accepted = [i for i in items if i.decision and i.decision.decision == "accepted"]
    if any(item.decision and item.decision.stale for item in accepted):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "The compared refs moved since some changes were accepted. Review those changes again.",
        )
    if not accepted:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "No changes are accepted")
    accepted_ids = {item.change_id for item in accepted}
    missing = sorted(
        {i.depends_on for i in accepted if i.depends_on and i.depends_on not in accepted_ids}
    )
    if missing:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            {
                "message": "Accept the new entities these changes need, or reject the changes.",
                "missing_entity_changes": missing,
            },
        )

    try:
        content = await asyncio.to_thread(_build_review, git, project_id, comparison, accepted)
    except ApplyError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc

    branch = f"review/{_slug(request.head)}-{uuid4().hex[:8]}"
    count = len(accepted)
    author_name, author_email = await resolve_commit_author(db, user)
    pr_create = PRCreate(
        title=request.title or f"Accepted changes from {request.head}",
        description=request.description
        or (
            f"Applies {count} accepted changes from `{request.head}` "
            f"(reviewed at {comparison.head_sha[:12]}) to `{request.base}`."
        ),
        source_branch=branch,
        target_branch=request.base,
    )
    service = get_pull_request_service(db)
    async with pull_request_write_locks(db, project_id, {request.base, request.head, branch}):
        await _require_current_refs(git, project_id, request.base, request.head, comparison)
        current_marks = await CompareDecisionService(db).load(
            project_id, request.base, request.head
        )
        current_items = CompareDecisionService.apply(
            comparison.items, current_marks, comparison.base_sha, comparison.head_sha
        )
        if [
            i for i in current_items if i.decision and i.decision.decision == "accepted"
        ] != accepted:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "The accepted decisions changed during apply"
            )

        created = False
        try:
            await asyncio.to_thread(git.create_branch, project_id, branch, comparison.base_sha)
            created = True
            commit = await asyncio.to_thread(
                lambda: git.commit_changes(
                    project_id=project_id,
                    ontology_content=content,
                    filename=comparison.filename,
                    message=f"Apply {count} accepted changes from {request.head}",
                    author_name=author_name,
                    author_email=author_email,
                    branch_name=branch,
                    expected_head=comparison.base_sha,
                )
            )
        except Exception as exc:
            await db.rollback()
            if created:
                await _drop_branch(git, project_id, branch)
            logger.exception("Applying accepted changes failed for project %s", project_id)
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, "The review branch could not be created"
            ) from exc

        try:
            pull_request, project = await service._claim_pull_request_already_locked(
                project_id, pr_create, user
            )
        except Exception:
            await db.rollback()
            await _drop_branch(git, project_id, branch)
            raise
        result = ApplyResponse(
            branch=branch,
            commit_sha=commit.hash,
            applied=count,
            pull_request_number=pull_request.pr_number,
            pull_request_id=str(pull_request.id),
        )

    try:
        await service._finalize_created_pull_request(
            project_id, pr_create, user, project, pull_request
        )
    except Exception:
        logger.exception("Review PR %s was created but finalization failed", result.pull_request_id)
        await db.rollback()
    return result


async def _drop_branch(git: GitRepositoryService, project_id: UUID, branch: str) -> None:
    try:
        await asyncio.to_thread(git.delete_branch, project_id, branch, True)
    except Exception:
        logger.critical(
            "Could not remove review branch %s of project %s", branch, project_id, exc_info=True
        )
