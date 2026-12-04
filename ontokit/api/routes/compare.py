"""Entity-level comparison between two refs of a project's ontology."""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import StringConstraints
from rdflib import Graph
from sqlalchemy.ext.asyncio import AsyncSession

from ontokit.core.auth import CurrentUser, OptionalUser, RequiredUser
from ontokit.core.database import get_db
from ontokit.git import GitRepositoryService, get_git_service
from ontokit.schemas.compare import (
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
from ontokit.services.compare_decision_service import (
    CompareDecisionService,
    DecisionError,
    DecisionInput,
)
from ontokit.services.compare_service import (
    CompareFilters,
    CompareResult,
    CompareTooLarge,
    InvalidCompareCursor,
    StaleCompareCursor,
    compare_cache,
    compare_graphs,
    page_items,
)
from ontokit.services.compare_service import (
    CompareItem as CompareItemData,
)
from ontokit.services.ontology import FORMAT_MAP
from ontokit.services.project_service import get_project_service
from ontokit.services.statement_origin_service import StatementOriginService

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
# Parsing two ontologies is CPU-heavy; bound concurrent fresh computations per process.
_compute_slots = asyncio.Semaphore(2)


def get_git() -> GitRepositoryService:
    return get_git_service()


def _parse(content: bytes, filename: str) -> Graph:
    ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    rdf_format = FORMAT_MAP.get(ext)
    if rdf_format is None:
        raise ValueError(f"Unsupported file format: {ext}")
    graph = Graph()
    graph.parse(data=content, format=rdf_format)
    return graph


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
    base_graph = _parse(repo.read_file(base_sha, filename), filename)
    head_graph = _parse(repo.read_file(head_sha, filename), filename)
    result = compare_graphs(base_graph, head_graph, max_changes=MAX_COMPARE_CHANGES)
    compare_cache.put(key, result)
    return result


_EDITOR_ROLES = ("owner", "admin", "editor")


@dataclass(slots=True)
class _Comparison:
    base_sha: str
    head_sha: str
    items: list[CompareItemData]
    role: str | None


async def _comparison(
    project_id: UUID,
    db: AsyncSession,
    git: GitRepositoryService,
    user: CurrentUser | None,
    base: str,
    head: str,
) -> _Comparison:
    """Check access, resolve both refs, and return the origin-tagged items."""
    project = await get_project_service(db).get(project_id, user)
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
    return _Comparison(base_sha, head_sha, items, getattr(project, "user_role", None))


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
) -> CompareResponse:
    """List every entity-level change from ``base`` to ``head``, grouped by entity.

    The summary counts the whole comparison; ``total`` counts the filtered items.
    Each item carries the reviewer's mark for this base and head, if any.
    A cursor is bound to the commits it was issued for: if either ref moves,
    the next page answers 409 and the client restarts from the first page.
    """
    comparison = await _comparison(project_id, db, git, user, base, head)
    marks = await CompareDecisionService(db).load(project_id, base, head)
    items = CompareDecisionService.apply(comparison.items, marks, comparison.head_sha)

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

    return CompareResponse(
        base=base,
        head=head,
        base_sha=comparison.base_sha,
        head_sha=comparison.head_sha,
        summary=CompareSummary.model_validate(page.summary),
        total=page.total,
        items=[CompareItem.model_validate(item) for item in page.items],
        next_cursor=page.next_cursor,
    )


async def _decision_target(
    project_id: UUID,
    db: AsyncSession,
    git: GitRepositoryService,
    user: CurrentUser,
    request: BulkDecisionRequest | DecisionSetRequest,
) -> _Comparison:
    comparison = await _comparison(project_id, db, git, user, request.base, request.head)
    if comparison.role not in _EDITOR_ROLES:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Must be an editor or higher to review")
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
    marks = await CompareDecisionService(db).load(project_id, request.base, request.head)
    items = CompareDecisionService.apply(comparison.items, marks, comparison.head_sha)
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
) -> DecisionListResponse:
    """List every stored mark for the pair, flagging stale and orphaned ones."""
    comparison = await _comparison(project_id, db, git, user, base, head)
    marks = await CompareDecisionService(db).load(project_id, base, head)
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
                stale=mark.head_sha != comparison.head_sha,
                orphaned=mark.change_id in orphaned,
            )
            for mark in sorted(marks, key=lambda m: m.change_id)
        ],
    )
