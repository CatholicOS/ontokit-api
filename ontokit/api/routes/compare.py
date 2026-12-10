"""Entity-level comparison between two refs of a project's ontology."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
from typing import Annotated, Any, cast
from uuid import UUID, uuid4

import pygit2
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from pydantic import StringConstraints
from rdflib import RDFS, Graph, URIRef
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ontokit.core.auth import CurrentUser, OptionalUser, RequiredUser
from ontokit.core.database import get_db
from ontokit.core.limits import MAX_TURTLE_PAYLOAD_BYTES
from ontokit.git import GitRepositoryService, get_git_service, serialize_deterministic
from ontokit.git.bare_repository import BranchHeadMismatchError
from ontokit.models.branch_metadata import BranchMetadata
from ontokit.models.compare_decision import CompareDecision
from ontokit.models.pull_request import PRStatus, PullRequest
from ontokit.schemas.compare import (
    ApplyLeftOut,
    ApplyRequest,
    ApplyResponse,
    BulkDecisionRequest,
    CompareChangeType,
    CompareFilterSet,
    CompareIRI,
    CompareItem,
    CompareLocateResponse,
    CompareNextResponse,
    CompareOrigin,
    ComparePullRequest,
    CompareResponse,
    CompareSummary,
    CompareTreeResponse,
    CompareValue,
    DecisionCascade,
    DecisionClosureMark,
    DecisionFilter,
    DecisionListResponse,
    DecisionOrphan,
    DecisionPreviewMark,
    DecisionPreviewRequest,
    DecisionPreviewResponse,
    DecisionSetRequest,
    DecisionSetResponse,
    DecisionValue,
    ReviewDirection,
    RevisePreviousDecision,
    ReviseRequest,
    ReviseResponse,
    StoredDecision,
)
from ontokit.schemas.pull_request import PRCreate
from ontokit.services.branch_lock import branch_write_locks, pull_request_write_locks
from ontokit.services.commit_identity import resolve_commit_author
from ontokit.services.compare_decision_closure import (
    DecisionPlan,
    SupersededChangeError,
    current_decision,
    plan_decisions,
)
from ontokit.services.compare_decision_service import (
    CompareDecisionService,
    DecisionError,
    DecisionIndex,
    DecisionInput,
)
from ontokit.services.compare_parents import (
    SUBCLASS,
    ReviewParents,
    current_marks,
    eligible_changes,
    mark_needs_parent,
)
from ontokit.services.compare_revise_service import generate_replacement, model_failed, revise_graph
from ontokit.services.compare_service import (
    UNDECIDED,
    ApplyError,
    ChangeValue,
    CompareFilters,
    CompareHierarchy,
    CompareResult,
    CompareTooLarge,
    HierarchyKind,
    InvalidCompareCursor,
    StaleCompareCursor,
    apply_accepted,
    compare_cache,
    compare_graphs,
    is_undecided,
    page_items,
    summarize,
)
from ontokit.services.compare_service import (
    CompareItem as CompareItemData,
)
from ontokit.services.compare_service import (
    CompareSummary as CompareSummaryData,
)
from ontokit.services.compare_tree_service import ReviewHierarchy, ReviewTree, review_tree
from ontokit.services.llm.prompts.compare_revise import fits_revise_prompt
from ontokit.services.ontology import FORMAT_MAP
from ontokit.services.project_service import get_project_service
from ontokit.services.pull_request_service import get_pull_request_service
from ontokit.services.reader_privacy import (
    can_see_identity,
    redact_compare_item,
    redact_stored_decision,
)
from ontokit.services.statement_origin_service import (
    COMPARE_REPARENT_SOURCE,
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
# An applied review must stay small enough for compare to read it back.
MAX_REVIEW_RESULT_BYTES = MAX_REVIEW_SOURCE_BYTES
MAX_COMPARE_RESPONSE_BYTES = 8 * 1024 * 1024
# Parsing two ontologies is CPU-heavy; bound concurrent fresh computations per process.
_compute_slots = asyncio.Semaphore(2)
# Signed-out readers of public projects compute in their own slot with a short
# queue, so they cannot hold up the reviewers' reads and writes.
_anonymous_slots = asyncio.Semaphore(1)
_MAX_ANONYMOUS_WAITERS = 4
_anonymous_waiters = 0


@asynccontextmanager
async def _compute_slot(user: CurrentUser | None) -> AsyncIterator[None]:
    """Admit one fresh comparison; refuse a signed-out caller when the queue is full."""
    global _anonymous_waiters
    if user is not None:
        async with _compute_slots:
            yield
        return
    if _anonymous_waiters >= _MAX_ANONYMOUS_WAITERS:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "The comparison service is busy. Try again shortly, or sign in.",
            headers={"Retry-After": "10"},
        )
    _anonymous_waiters += 1
    try:
        async with _anonymous_slots:
            yield
    finally:
        _anonymous_waiters -= 1


def get_git() -> GitRepositoryService:
    return get_git_service()


def review_rdf_format(filename: str) -> str:
    ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    rdf_format = FORMAT_MAP.get(ext)
    if rdf_format is None or rdf_format not in {"xml", "turtle", "n3", "nt"}:
        raise ValueError(f"Unsupported file format: {ext or 'none'}")
    return rdf_format


_XML_ENTITY = re.compile(rb"<!ENTITY\s+(%\s+)?([^\s>]+)\s+(?:\"([^\"]*)\"|'([^']*)')")
_MAX_XML_ENTITIES = 512


def guard_xml_entities(content: bytes) -> None:
    """Refuse RDF/XML whose internal entities could expand past the source limit.

    The XML parser fetches nothing external, but it expands internal entities
    up to a hundredfold. Namespace entities are common in OWL files, so they
    stay allowed while their total expansion fits the review source limit.
    """
    if content[:2] in (b"\xff\xfe", b"\xfe\xff") or b"\x00" in content[:64]:
        raise ValueError("RDF/XML must be encoded as UTF-8")
    if b"<!ENTITY" not in content:
        return
    expanded = len(content)
    declared = 0
    for match in _XML_ENTITY.finditer(content):
        declared += 1
        value = match.group(3) if match.group(3) is not None else match.group(4) or b""
        nested = re.search(rb"&(?!#)", value) is not None
        if match.group(1) or nested or declared > _MAX_XML_ENTITIES:
            raise ValueError("RDF/XML entity declarations of this kind are not supported")
        expanded += content.count(b"&" + match.group(2) + b";") * len(value)
        if expanded > MAX_REVIEW_SOURCE_BYTES:
            raise CompareTooLarge("The RDF/XML entities expand past the 50 MiB review limit.")
    if declared != content.count(b"<!ENTITY"):
        raise ValueError("RDF/XML entity declarations of this kind are not supported")


def parse_review_graph(content: bytes, filename: str) -> Graph:
    if len(content) > MAX_REVIEW_SOURCE_BYTES:
        raise CompareTooLarge("The RDF source file exceeds the 50 MiB review limit.")
    rdf_format = review_rdf_format(filename)
    if rdf_format == "xml":
        guard_xml_entities(content)
    return Graph().parse(data=content, format=rdf_format)


def _resolve(
    git: GitRepositoryService, project_id: UUID, base: str, head: str
) -> tuple[str, str, bool, bool]:
    """Return both commit SHAs and whether each ref names a branch."""
    repo = git.get_repository(project_id)
    base_sha, base_is_branch = repo.resolve_review_ref(base)
    head_sha, head_is_branch = repo.resolve_review_ref(head)
    return base_sha, head_sha, base_is_branch, head_is_branch


def _compare_review_graphs(base: Graph, head: Graph) -> CompareResult:
    result = compare_graphs(base, head, max_changes=MAX_COMPARE_CHANGES)
    collect_translation_digests(head, result)
    return result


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
    result = _compare_review_graphs(base_graph, head_graph)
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
    page_summary: CompareSummaryData | None = None
    hierarchy: CompareHierarchy = field(default_factory=CompareHierarchy)
    review_cache_key: tuple[str, ...] | None = None
    head_is_branch: bool = False
    role: str | None = None
    # Fails closed: only `_comparison` grants it, after the project lookup.
    reviewer_visible: bool = False


async def _comparison(
    project_id: UUID,
    db: AsyncSession,
    git: GitRepositoryService,
    user: CurrentUser | None,
    base: str,
    head: str,
    *,
    require_editor: bool = False,
    page_snapshot: bool = False,
    hierarchy_only: bool = False,
) -> _Comparison:
    """Check access, resolve both refs, and return the origin-tagged items."""
    project = await get_project_service(db).get(project_id, user)
    role = project.user_role
    reviewer_visible = can_see_identity(project, user)
    if require_editor and role not in _EDITOR_ROLES:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Must be an editor or higher to review")
    if not project.source_file_path or not git.repository_exists(project_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Project has no ontology history")
    filename = project.git_ontology_path or os.path.basename(project.source_file_path)

    try:
        base_sha, head_sha, base_is_branch, head_is_branch = await asyncio.to_thread(
            _resolve, git, project_id, base, head
        )
    except ValueError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc

    head_branch = head if head_is_branch else None
    decisions = CompareDecisionService(db)
    revision = await decisions.ledger_revision(project_id) if page_snapshot else None
    page_key = (str(project_id), filename, base_sha, head_sha, base, head, head_branch or "")
    if revision is not None:
        cached = compare_cache.get(page_key)
        if cached is not None and cached.ledger_revision == revision:
            return _Comparison(
                base_sha,
                head_sha,
                cached.items,
                page_summary=cached.page_summary,
                hierarchy=cached.hierarchy,
                review_cache_key=(*page_key, str(revision)),
                reviewer_visible=reviewer_visible,
            )

    try:
        async with _compute_slot(user):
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
        # Parser messages quote the offending input; log the error type only.
        logger.warning("Compare failed for project %s (%s)", project_id, type(exc).__name__)
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "The ontology could not be parsed at one ref"
        ) from exc

    if hierarchy_only:
        return _Comparison(
            base_sha,
            head_sha,
            [],
            hierarchy=result.hierarchy,
            reviewer_visible=reviewer_visible,
        )
    items = await StatementOriginService(db).tag(project_id, result, head_branch=head_branch)
    if revision is not None:
        items = await decisions.apply_states(items, project_id, base, head)
        items = mark_needs_parent(items, result.hierarchy)
        page_summary = summarize(items)
        compare_cache.put(
            page_key,
            CompareResult(
                items,
                ledger_revision=revision,
                page_summary=page_summary,
                hierarchy=result.hierarchy,
            ),
        )
        return _Comparison(
            base_sha,
            head_sha,
            items,
            page_summary=page_summary,
            hierarchy=result.hierarchy,
            review_cache_key=(*page_key, str(revision)),
            reviewer_visible=reviewer_visible,
        )
    return _Comparison(
        base_sha,
        head_sha,
        items,
        filename,
        base_is_branch,
        hierarchy=result.hierarchy,
        head_is_branch=head_is_branch,
        role=role,
        reviewer_visible=reviewer_visible,
    )


def _audience_item(item: Any, comparison: _Comparison) -> CompareItem:
    """Shape one item for this caller; the cached item itself stays unredacted."""
    shaped = CompareItem.model_validate(item)
    return shaped if comparison.reviewer_visible else redact_compare_item(shaped)


def _audience_decision(comparison: _Comparison, mark: StoredDecision) -> StoredDecision:
    return mark if comparison.reviewer_visible else redact_stored_decision(mark)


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
    decision: Annotated[list[DecisionFilter] | None, Query(max_length=5)] = None,
    entity: Annotated[list[CompareIRI] | None, Query(max_length=_MAX_FILTER_VALUES)] = None,
    subtree: Annotated[CompareIRI | None, Query()] = None,
    limit: int = Query(default=100, ge=1, le=MAX_COMPARE_PAGE),
    cursor: str | None = Query(default=None, max_length=512),
) -> Response:
    """List every entity-level change from ``base`` to ``head``, grouped by entity.

    The summary counts the whole comparison; ``total`` counts the filtered items.
    Each item carries the reviewer's mark for this base and head, if any.
    A cursor is bound to the commits and filters it was issued for. A moved
    ref or a changed origin or decision filter result requires a fresh page.
    """
    page_snapshot = db.get_bind().dialect.name == "postgresql"
    if page_snapshot:
        # The revision, overlay, and full page marks must share a snapshot.
        # Otherwise a commit between those reads could cache mismatched counts.
        await db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    comparison = await _comparison(
        project_id, db, git, user, base, head, page_snapshot=page_snapshot
    )
    decisions = CompareDecisionService(db)
    items = comparison.items
    if not page_snapshot:
        marks = await decisions.load(project_id, base, head)
        items = decisions.apply(items, marks, comparison.base_sha, comparison.head_sha)
        items = mark_needs_parent(items, comparison.hierarchy)

    filters = CompareFilters(
        change_type=change_type or (),
        language=[value.lower() for value in language or ()],
        origin=origin or (),
        entity_type=entity_type or (),
        decision=decision or (),
        entity=entity or (),
        subtree=subtree,
        hierarchy=comparison.hierarchy,
        cursor_context=(str(project_id), base, head),
    )
    try:
        page = page_items(
            items,
            base_sha=comparison.base_sha,
            head_sha=comparison.head_sha,
            filters=filters,
            limit=limit,
            cursor=cursor,
            summary=comparison.page_summary,
        )
    except StaleCompareCursor as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except InvalidCompareCursor as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    if page_snapshot:
        marks = await decisions.load(
            project_id,
            base,
            head,
            change_ids=[item.change_id for item in page.items if item.decision],
        )
        page.items = decisions.hydrate(page.items, marks)
    pull_request = await _find_apply_request(db, project_id, base, head)
    summary = CompareSummary.model_validate(page.summary)
    if pull_request is not None:
        summary.pull_request = ComparePullRequest(
            id=str(pull_request.id),
            number=pull_request.pr_number,
            branch=pull_request.source_branch,
            status=PRStatus(pull_request.status),
        )
    response = CompareResponse(
        base=base,
        head=head,
        base_sha=comparison.base_sha,
        head_sha=comparison.head_sha,
        summary=summary,
        total=page.total,
        items=[_audience_item(item, comparison) for item in page.items],
        next_cursor=page.next_cursor,
    )
    content = response.model_dump_json().encode()
    if len(content) > MAX_COMPARE_RESPONSE_BYTES:
        raise HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE,
            "The compare response exceeds 8 MiB. Request a smaller page or narrower filters.",
        )
    return Response(content=content, media_type="application/json")


def _review_tree_filters(
    change_type: Annotated[
        list[CompareChangeType] | None, Query(max_length=_MAX_FILTER_VALUES)
    ] = None,
    language: Annotated[list[_FilterText] | None, Query(max_length=_MAX_FILTER_VALUES)] = None,
    origin: Annotated[list[CompareOrigin] | None, Query(max_length=3)] = None,
    entity_type: Annotated[list[_FilterText] | None, Query(max_length=_MAX_FILTER_VALUES)] = None,
    decision: Annotated[list[DecisionFilter] | None, Query(max_length=5)] = None,
    entity: Annotated[list[CompareIRI] | None, Query(max_length=_MAX_FILTER_VALUES)] = None,
    subtree: Annotated[CompareIRI | None, Query()] = None,
) -> CompareFilterSet:
    return CompareFilterSet(
        change_type=change_type or [],
        language=language or [],
        origin=origin or [],
        entity_type=entity_type or [],
        decision=decision or [],
        entity=entity or [],
        subtree=subtree,
    )


async def _review_comparison(
    project_id: UUID,
    db: AsyncSession,
    git: GitRepositoryService,
    user: CurrentUser | None,
    base: str,
    head: str,
) -> _Comparison:
    page_snapshot = db.get_bind().dialect.name == "postgresql"
    if page_snapshot:
        # The ledger generation and lightweight marks come from the same snapshot.
        await db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    return await _comparison(project_id, db, git, user, base, head, page_snapshot=page_snapshot)


def _build_review_filters(
    wanted: CompareFilterSet,
    hierarchy: CompareHierarchy,
    *,
    undecided_default: bool = False,
) -> CompareFilters:
    return CompareFilters(
        change_type=wanted.change_type,
        language=[value.lower() for value in wanted.language],
        origin=wanted.origin,
        entity_type=wanted.entity_type,
        decision=wanted.decision or ((UNDECIDED,) if undecided_default else ()),
        entity=wanted.entity,
        subtree=wanted.subtree,
        hierarchy=hierarchy,
    )


async def _review_tree(
    project_id: UUID,
    db: AsyncSession,
    base: str,
    head: str,
    comparison: _Comparison,
    wanted: CompareFilterSet,
    kind: HierarchyKind,
    *,
    undecided_default: bool = False,
) -> ReviewTree:
    items = comparison.items
    if comparison.review_cache_key is None:
        items = await CompareDecisionService(db).apply_states(items, project_id, base, head)
        items = mark_needs_parent(items, comparison.hierarchy)
    filters = _build_review_filters(
        wanted, comparison.hierarchy, undecided_default=undecided_default
    )
    return await asyncio.to_thread(
        review_tree, comparison.review_cache_key, comparison.hierarchy, items, kind, filters
    )


def _review_json(
    body: CompareTreeResponse | CompareLocateResponse | CompareNextResponse,
) -> Response:
    content = body.model_dump_json(exclude_unset=True).encode()
    if len(content) > MAX_COMPARE_RESPONSE_BYTES:
        raise HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE,
            "The review response exceeds 8 MiB.",
        )
    return Response(content=content, media_type="application/json")


@router.get(
    "/{project_id}/compare/tree",
    response_model=CompareTreeResponse,
    response_model_exclude_unset=True,
)
async def compare_tree_level(
    project_id: UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
    git: Annotated[GitRepositoryService, Depends(get_git)],
    user: OptionalUser,
    base: Annotated[_Ref, Query()],
    head: Annotated[_Ref, Query()],
    filters: Annotated[CompareFilterSet, Depends(_review_tree_filters)],
    kind: Annotated[HierarchyKind, Query()] = "class",
    parent: Annotated[CompareIRI | None, Query()] = None,
) -> Response:
    comparison = await _review_comparison(project_id, db, git, user, base, head)
    if parent is not None and (kind, parent) not in comparison.hierarchy.nodes:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown review tree parent")
    tree = await _review_tree(project_id, db, base, head, comparison, filters, kind)
    nodes = await asyncio.to_thread(tree.level, parent)
    if parent is None:
        return _review_json(
            CompareTreeResponse(
                base_sha=comparison.base_sha,
                head_sha=comparison.head_sha,
                parent=None,
                nodes=nodes,
                unplaced=tree.unplaced,
            )
        )
    return _review_json(
        CompareTreeResponse(
            base_sha=comparison.base_sha, head_sha=comparison.head_sha, parent=parent, nodes=nodes
        )
    )


@router.get("/{project_id}/compare/locate", response_model=CompareLocateResponse)
async def locate_compare_entity(
    project_id: UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
    git: Annotated[GitRepositoryService, Depends(get_git)],
    user: OptionalUser,
    base: Annotated[_Ref, Query()],
    head: Annotated[_Ref, Query()],
    entity: Annotated[CompareIRI, Query()],
    kind: Annotated[HierarchyKind, Query()] = "class",
) -> Response:
    comparison = await _comparison(project_id, db, git, user, base, head, hierarchy_only=True)
    if (kind, entity) not in comparison.hierarchy.nodes:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown review tree entity")

    def locate() -> list[list[str]]:
        return ReviewHierarchy(comparison.hierarchy, kind).locate(entity)

    return _review_json(CompareLocateResponse(paths=await asyncio.to_thread(locate)))


@router.get("/{project_id}/compare/next", response_model=CompareNextResponse)
async def next_compare_change(
    project_id: UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
    git: Annotated[GitRepositoryService, Depends(get_git)],
    user: OptionalUser,
    base: Annotated[_Ref, Query()],
    head: Annotated[_Ref, Query()],
    filters: Annotated[CompareFilterSet, Depends(_review_tree_filters)],
    kind: Annotated[HierarchyKind, Query()] = "class",
    after: Annotated[str | None, Query(min_length=1, max_length=32, pattern=r"^[0-9a-f]+$")] = None,
    direction: Annotated[ReviewDirection, Query()] = "next",
) -> Response:
    comparison = await _review_comparison(project_id, db, git, user, base, head)
    tree = await _review_tree(
        project_id, db, base, head, comparison, filters, kind, undecided_default=True
    )
    item, path = await asyncio.to_thread(tree.step, after, direction)
    if item is not None and item.decision is not None:
        decisions = CompareDecisionService(db)
        marks = await decisions.load(project_id, base, head, change_ids=[item.change_id])
        (item,) = decisions.hydrate([item], marks)
    return _review_json(
        CompareNextResponse(
            change=_audience_item(item, comparison) if item is not None else None, path=path
        )
    )


async def _decision_target(
    project_id: UUID,
    db: AsyncSession,
    git: GitRepositoryService,
    user: CurrentUser,
    request: BulkDecisionRequest
    | DecisionSetRequest
    | DecisionPreviewRequest
    | ApplyRequest
    | ReviseRequest,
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
        base_sha, head_sha, _, _ = await asyncio.to_thread(_resolve, git, project_id, base, head)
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
    closure_count: int,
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
        await db.commit()
    except DecisionError as exc:
        await db.rollback()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except Exception:
        await db.rollback()
        raise
    return DecisionSetResponse(updated=updated, closure_applied=closure_count)


async def _marked_items(
    db: AsyncSession, project_id: UUID, base: str, head: str, comparison: _Comparison
) -> list[CompareItemData]:
    decisions = CompareDecisionService(db)
    marks = await decisions.load(project_id, base, head)
    return decisions.apply(comparison.items, marks, comparison.base_sha, comparison.head_sha)


def _has_decided_filter(wanted: CompareFilterSet) -> bool:
    return bool({"accepted", "rejected"}.intersection(wanted.decision))


def _scoped_inputs(
    items: list[CompareItemData],
    hierarchy: CompareHierarchy,
    wanted: CompareFilterSet,
    decision: str,
    *,
    overwrite: bool,
    comment: str | None = None,
) -> list[DecisionInput]:
    overwrite = overwrite and _has_decided_filter(wanted)
    filters = _build_review_filters(wanted, hierarchy, undecided_default=True)
    return [
        DecisionInput(item.change_id, decision, None, comment)
        for item in items
        if (
            is_undecided(item)
            or (
                overwrite
                and item.decision is not None
                and item.decision.state != "superseded"
                and item.decision.decision in wanted.decision
            )
        )
        and filters.matches(item)
    ]


def _superseded_conflict(change_id: str, superseded_by: str | None) -> HTTPException:
    return HTTPException(
        status.HTTP_409_CONFLICT,
        {"code": "change_superseded", "change_id": change_id, "superseded_by": superseded_by},
    )


def _decision_plan(
    items: list[CompareItemData], hierarchy: CompareHierarchy, inputs: list[DecisionInput]
) -> DecisionPlan:
    try:
        return plan_decisions(items, hierarchy, inputs)
    except SupersededChangeError as exc:
        raise _superseded_conflict(exc.change_id, exc.superseded_by) from exc
    except DecisionError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc


def _preview_mark(item: CompareItemData) -> DecisionPreviewMark:
    return DecisionPreviewMark(
        change_id=item.change_id,
        iri=item.entity.iri,
        current_decision=cast(DecisionValue | None, current_decision(item)),
    )


def _closure_mark(item: CompareItemData) -> DecisionClosureMark:
    return DecisionClosureMark(
        change_id=item.change_id,
        iri=item.entity.iri,
        current_decision=cast(DecisionValue | None, current_decision(item)),
        label=item.entity.label,
    )


def _require_reversal_confirmation(plan: DecisionPlan, reverse_rejections: bool) -> None:
    if plan.reverses_rejections and not reverse_rejections:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {
                "code": "closure_rejected",
                "reverses_rejections": [
                    _closure_mark(item).model_dump() for item in plan.reverses_rejections
                ],
            },
        )


def _cascade_plan(
    items: list[CompareItemData],
    hierarchy: CompareHierarchy,
    direct: list[DecisionInput],
    plan: DecisionPlan,
) -> DecisionPlan | None:
    """Re-plan a selection with ``reject_descendants``; None when it cannot resolve."""
    if (
        not plan.orphans
        or plan.acceptance_orphans
        or any(not orphan.added_in_draft for orphan in plan.orphans)
    ):
        return None
    parents = ReviewParents(items, hierarchy)
    roots = {orphan.iri for orphan in plan.orphans}
    cascade = roots | parents.descendants(roots, added_only=True)
    direct_ids = {entry.change_id for entry in direct}
    return _decision_plan(
        items,
        hierarchy,
        [
            *direct,
            *(
                DecisionInput(parents.added[iri], "rejected")
                for iri in sorted(cascade)
                if parents.added[iri] not in direct_ids
            ),
        ],
    )


def _cascade_summary(
    items: list[CompareItemData],
    hierarchy: CompareHierarchy,
    direct: list[DecisionInput],
    plan: DecisionPlan,
) -> tuple[DecisionPlan, DecisionCascade] | None:
    """Count what the cascade writes beyond the plan, and which stored marks it replaces."""
    try:
        cascaded = _cascade_plan(items, hierarchy, direct, plan)
    except HTTPException:
        return None
    if cascaded is None or cascaded.orphans:
        return None
    by_id = {item.change_id: item for item in items}
    extra = [by_id[key] for key in cascaded.inputs.keys() - plan.inputs.keys()]
    summary = DecisionCascade.model_validate(
        {
            "changes": len(extra),
            "will_overwrite": {
                "accepted": sum(current_decision(item) == "accepted" for item in extra),
                "rejected": sum(current_decision(item) == "rejected" for item in extra),
            },
        }
    )
    return cascaded, summary


def _orphan_conflict(plan: DecisionPlan, cascade: DecisionCascade | None = None) -> HTTPException:
    return HTTPException(
        status.HTTP_409_CONFLICT,
        {
            "code": "orphans_need_decision",
            "orphans": [
                DecisionOrphan.model_validate(orphan).model_dump() for orphan in plan.orphans
            ],
            "cascade": cascade.model_dump() if cascade is not None else None,
        },
    )


def _require_orphan_policy(
    plan: DecisionPlan,
    request: BulkDecisionRequest | DecisionSetRequest,
    items: list[CompareItemData],
    hierarchy: CompareHierarchy,
    direct: list[DecisionInput],
) -> None:
    if plan.orphans and (
        request.orphan_policy is None
        or (plan.acceptance_orphans and request.orphan_policy != "reparent")
    ):
        summary = _cascade_summary(items, hierarchy, direct, plan)
        raise _orphan_conflict(plan, summary[1] if summary else None)


def _invalid_parent(message: str) -> HTTPException:
    return HTTPException(
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        {"code": "invalid_orphan_parent", "message": message},
    )


def _replacement_parents(
    parents: ReviewParents,
    plan: DecisionPlan,
    marks: dict[str, str],
    explicit_parent: str | None,
) -> dict[str, str]:
    replacements: dict[str, str] = {}
    for orphan in plan.orphans:
        target = explicit_parent or (
            orphan.suggested_parents[0].iri if orphan.suggested_parents else None
        )
        if target is None:
            raise _orphan_conflict(plan)
        if not parents.replacement_target(target, marks):
            raise _invalid_parent(
                "The replacement parent must be a surviving class in the project."
            )
        replacements[orphan.iri] = target
    for child, target in replacements.items():
        if parents.would_cycle(child, target, marks, replacements):
            raise _invalid_parent("The replacement parent would create a subclass cycle.")
    return replacements


def _prepare_reparent(
    git: GitRepositoryService,
    project_id: UUID,
    comparison: _Comparison,
    replacements: dict[str, str],
    discarded_links: list[CompareItemData],
) -> tuple[bytes | None, CompareResult | None]:
    repo = git.get_repository(project_id)
    filename = comparison.filename
    original = repo.read_file(comparison.head_sha, filename)
    head = parse_review_graph(original, filename)
    links = {
        (URIRef(child), RDFS.subClassOf, URIRef(target)) for child, target in replacements.items()
    }
    if not discarded_links and all(link in head for link in links):
        return None, None
    base = parse_review_graph(repo.read_file(comparison.base_sha, filename), filename)
    for item in discarded_links:
        assert item.after is not None
        head.remove((URIRef(item.entity.iri), RDFS.subClassOf, URIRef(item.after.value)))
    for link in links:
        head.add(link)
    rdf_format = review_rdf_format(filename)
    content = (
        serialize_deterministic(head).encode()
        if rdf_format == "turtle"
        else head.serialize(format=rdf_format, encoding="utf-8")
    )
    return content, _compare_review_graphs(base, parse_review_graph(content, filename))


async def _rollback_draft_write(
    db: AsyncSession,
    git: GitRepositoryService,
    project_id: UUID,
    branch: str,
    original_sha: str,
    failed_sha: str | None,
) -> None:
    try:
        if failed_sha is not None:
            restored = await asyncio.to_thread(
                git.restore_branch_head,
                project_id,
                branch,
                expected_head=failed_sha,
                target_head=original_sha,
            )
            if not restored:
                logger.critical("Could not restore the draft head for project %s", project_id)
    finally:
        await db.rollback()


async def _write_reparent(
    project_id: UUID,
    db: AsyncSession,
    git: GitRepositoryService,
    user: CurrentUser,
    request: BulkDecisionRequest | DecisionSetRequest,
    comparison: _Comparison,
    items: list[CompareItemData],
    plan: DecisionPlan,
    direct_ids: set[str],
) -> DecisionSetResponse:
    if not comparison.head_is_branch:
        raise _invalid_parent("The head must be a branch.")
    default_branch = await asyncio.to_thread(git.get_default_branch, project_id)
    if request.head in {request.base, default_branch}:
        raise _invalid_parent("The head must be a separate review branch.")
    parents = ReviewParents(items, comparison.hierarchy)
    marks = current_marks(items) | {key: entry.decision for key, entry in plan.inputs.items()}
    replacements = _replacement_parents(parents, plan, marks, request.orphan_parent)
    # A move group must have one decision. Keep rejected links in the ledger but
    # drop them from the draft if they'd otherwise join the replacement move.
    discarded_links = [
        item
        for child, target in replacements.items()
        if parents.nodes[child].base_parents
        and set(parents.nodes[child].base_parents or ())
        - set(parents.nodes[child].head_parents or ())
        for item in parents.items[child]
        if item.change_type == "parent_added"
        and item.property == SUBCLASS
        and item.after is not None
        and item.after.kind == "iri"
        and item.after.value != target
        and marks.get(item.change_id) == "rejected"
    ]
    try:
        async with _compute_slots:
            content, result = await asyncio.to_thread(
                _prepare_reparent, git, project_id, comparison, replacements, discarded_links
            )
    except CompareTooLarge as exc:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, str(exc)) from exc
    service = CompareDecisionService(db)
    stored = await service.load(project_id, request.base, request.head)
    revised_items = (
        service.apply(result.items, stored, comparison.base_sha, comparison.head_sha)
        if result is not None
        else items
    )
    hierarchy = result.hierarchy if result is not None else comparison.hierarchy
    revised_parents = ReviewParents(revised_items, hierarchy)
    revised_ids = {item.change_id for item in revised_items}
    inputs = {key: entry for key, entry in plan.inputs.items() if key in revised_ids}
    historical = [
        entry
        for key, entry in plan.inputs.items()
        if key not in revised_ids and entry.decision == "rejected"
    ]
    if (direct_ids - revised_ids) - {entry.change_id for entry in historical}:
        raise _invalid_parent("The replacement conflicts with an explicitly selected change.")
    replacement_ids: set[str] = set()
    for (child, _), original_id in parents.additions.items():
        if (
            child in replacements
            and original_id in revised_ids
            and marks.get(original_id) == "rejected"
        ):
            inputs.setdefault(original_id, DecisionInput(original_id, "rejected"))
    for child, target in replacements.items():
        declaration = revised_parents.added.get(child)
        if declaration is not None and declaration not in inputs:
            inputs[declaration] = DecisionInput(declaration, "accepted")
        link_id = revised_parents.additions.get((child, target))
        if link_id is not None:
            replacement_ids.add(link_id)
            existing = inputs.get(link_id)
            if existing is not None and existing.decision != "accepted":
                raise _invalid_parent("The replacement conflicts with a decision on that link.")
            if existing is None:
                inputs[link_id] = DecisionInput(link_id, "accepted")
    revised_plan = _decision_plan(revised_items, hierarchy, list(inputs.values()))
    _require_reversal_confirmation(revised_plan, request.reverse_rejections)
    final_marks = current_marks(revised_items) | {
        key: entry.decision for key, entry in revised_plan.inputs.items()
    }
    if revised_plan.orphans or any(
        target not in revised_parents.sources(child, final_marks, accepted_only=True)
        for child, target in replacements.items()
    ):
        raise _invalid_parent("The replacement parent would be left out of the review.")
    commit_sha = None
    commit_task = None
    try:
        if content is not None:
            author_name, author_email = await resolve_commit_author(db, user)
            commit_task = asyncio.create_task(
                asyncio.to_thread(
                    git.commit_changes,
                    project_id=project_id,
                    ontology_content=content,
                    filename=comparison.filename,
                    message="Reparent classes during compare review",
                    author_name=author_name,
                    author_email=author_email,
                    branch_name=request.head,
                    expected_head=comparison.head_sha,
                )
            )
            commit_sha = (await asyncio.shield(commit_task)).hash
            new_links = replacement_ids - {item.change_id for item in items}
            if new_links:
                await StatementOriginService(db).record(
                    project_id=project_id,
                    batch_id=uuid4(),
                    branch=request.head,
                    items=[item for item in revised_items if item.change_id in new_links],
                    source=COMPARE_REPARENT_SOURCE,
                    user_id=user.id,
                )
        writes = [*revised_plan.inputs.values(), *historical]
        updated = await service.upsert(
            project_id=project_id,
            base_ref=request.base,
            head_ref=request.head,
            base_sha=comparison.base_sha,
            head_sha=commit_sha or comparison.head_sha,
            items=[*revised_items, *(item for item in items if item.change_id not in revised_ids)],
            inputs=writes,
            user_id=user.id,
        )
        await db.commit()
    except BranchHeadMismatchError:
        await _require_current_refs(git, project_id, request.base, request.head, comparison)
        raise HTTPException(status.HTTP_409_CONFLICT, "The compared refs moved.") from None
    except BaseException as exc:
        # Cancellation cannot stop a Git write already running in a thread.
        if (
            isinstance(exc, asyncio.CancelledError)
            and commit_task is not None
            and commit_sha is None
        ):
            with suppress(Exception):
                commit_sha = (await commit_task).hash
        await _rollback_draft_write(
            db, git, project_id, request.head, comparison.head_sha, commit_sha
        )
        if isinstance(exc, DecisionError):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
        if not isinstance(exc, Exception):
            raise
        logger.error("Compare reparent failed for project %s (%s)", project_id, type(exc).__name__)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "The draft could not be reparented; try again"
        ) from exc
    return DecisionSetResponse(
        updated=updated,
        closure_applied=sum(entry.change_id not in direct_ids for entry in writes),
        head_sha=commit_sha or comparison.head_sha,
    )


def _bulk_overwrite_scope(
    hierarchy: CompareHierarchy,
    plan: DecisionPlan,
    cascaded: DecisionPlan | None = None,
) -> tuple[int, set[str]]:
    """Count the original overwrites plus separately authorized cascade move members."""
    move_overwrites = {
        item.change_id: decision
        for item in (cascaded or plan).closure
        if item.change_id in hierarchy.move_changes
        and (decision := current_decision(item)) is not None
        and decision in ("accepted", "rejected")
    }
    return (
        plan.will_overwrite + len(move_overwrites.keys() - plan.inputs.keys()),
        set(move_overwrites.values()),
    )


def _require_cascade_overwrite(
    filters: CompareFilterSet, overwrite: bool, cascade: DecisionCascade | None
) -> None:
    if (
        overwrite
        and not _has_decided_filter(filters)
        and (cascade is None or not cascade.will_overwrite.accepted)
    ):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Overwrite requires a decided filter or a cascade that would overturn accepted marks",
        )


def _require_bulk_overwrite(
    request: BulkDecisionRequest, will_overwrite: int, move_overwrites: set[str]
) -> None:
    if (
        request.overwrite
        and _has_decided_filter(request.filters)
        and request.expected_count != will_overwrite
        or move_overwrites
        and (not request.overwrite or not move_overwrites.issubset(request.filters.decision))
    ):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {"code": "count_mismatch", "will_overwrite": will_overwrite},
        )


async def _write_decision_plan(
    project_id: UUID,
    db: AsyncSession,
    git: GitRepositoryService,
    user: CurrentUser,
    request: BulkDecisionRequest | DecisionSetRequest,
    comparison: _Comparison,
    items: list[CompareItemData],
    direct: list[DecisionInput],
    plan: DecisionPlan,
) -> DecisionSetResponse:
    hierarchy = comparison.hierarchy
    summary = (
        _cascade_summary(items, hierarchy, direct, plan)
        if plan.orphans and request.orphan_policy == "reject_descendants"
        else None
    )
    cascaded, cascade = summary if summary else (None, None)
    if isinstance(request, BulkDecisionRequest):
        _require_cascade_overwrite(request.filters, request.overwrite, cascade)

    _require_orphan_policy(plan, request, items, hierarchy, direct)
    will_overwrite = plan.will_overwrite
    if isinstance(request, BulkDecisionRequest):
        will_overwrite, move_overwrites = _bulk_overwrite_scope(hierarchy, plan, cascaded)
        if cascade and cascade.will_overwrite.accepted and not request.overwrite:
            # Ask for cascade confirmation before enforcing its move authorization.
            _, move_overwrites = _bulk_overwrite_scope(hierarchy, plan)
        _require_bulk_overwrite(request, will_overwrite, move_overwrites)
        if not plan.inputs:
            await db.commit()
            return DecisionSetResponse(updated=0, closure_applied=0)

    direct_ids = {entry.change_id for entry in direct}
    if plan.orphans:
        policy = request.orphan_policy
        if policy == "reparent":
            return await _write_reparent(
                project_id, db, git, user, request, comparison, items, plan, direct_ids
            )
        if policy == "reject_descendants":
            if cascaded is None or cascade is None:
                raise _orphan_conflict(plan)
            if cascade.will_overwrite.accepted and not request.overwrite:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    {
                        "code": "count_mismatch",
                        "will_overwrite": will_overwrite,
                        "cascade": cascade.model_dump(),
                    },
                )
            plan = cascaded
        if policy == "leave_undecided":
            affected = {key for orphan in plan.orphans for key in orphan.change_ids}
            for item in items:
                if (
                    item.change_id in affected
                    and item.change_id not in plan.inputs
                    and item.decision is not None
                    and item.decision.state != "superseded"
                    and item.decision.decision == "accepted"
                    and item.change_id not in comparison.hierarchy.move_changes
                ):
                    plan.inputs[item.change_id] = DecisionInput(item.change_id, "pending")

    _require_reversal_confirmation(plan, request.reverse_rejections)
    return await _store(
        project_id,
        db,
        user,
        request,
        comparison,
        list(plan.inputs.values()),
        len(plan.inputs.keys() - direct_ids),
    )


@router.post("/{project_id}/compare/decisions/preview", response_model=DecisionPreviewResponse)
async def preview_decisions(
    project_id: UUID,
    request: DecisionPreviewRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    git: Annotated[GitRepositoryService, Depends(get_git)],
    user: RequiredUser,
) -> DecisionPreviewResponse:
    """Describe a decision's exact write scope and closure without storing marks."""
    comparison = await _decision_target(project_id, db, git, user, request)
    items = await _marked_items(db, project_id, request.base, request.head, comparison)
    hierarchy = comparison.hierarchy
    if request.filters is not None:
        inputs = _scoped_inputs(
            items,
            hierarchy,
            request.filters,
            request.decision,
            overwrite=request.overwrite,
        )
    else:
        inputs = [
            DecisionInput(change_id, request.decision) for change_id in request.change_ids or ()
        ]
    plan = _decision_plan(items, hierarchy, inputs)
    summary = _cascade_summary(items, hierarchy, inputs, plan)
    cascaded, cascade = summary if summary else (None, None)
    will_overwrite = plan.will_overwrite
    if request.filters is not None:
        _require_cascade_overwrite(request.filters, request.overwrite, cascade)
        will_overwrite, _ = _bulk_overwrite_scope(hierarchy, plan, cascaded)
    return DecisionPreviewResponse(
        will_change=len(plan.inputs),
        will_overwrite=will_overwrite,
        closure=[_closure_mark(item) for item in [*plan.closure, *plan.preview_only]],
        reverses_rejections=[_closure_mark(item) for item in plan.reverses_rejections],
        overrides_acceptances=[_preview_mark(item) for item in plan.overrides_acceptances],
        multi_parent_entities=plan.multi_parent_entities,
        orphans=[DecisionOrphan.model_validate(orphan) for orphan in plan.orphans],
        cascade=cascade,
    )


@router.put(
    "/{project_id}/compare/decisions",
    response_model=DecisionSetResponse,
    response_model_exclude_unset=True,
)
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
        items = await _marked_items(db, project_id, request.base, request.head, comparison)
        plan = _decision_plan(items, comparison.hierarchy, inputs)
        return await _write_decision_plan(
            project_id, db, git, user, request, comparison, items, inputs, plan
        )


@router.post(
    "/{project_id}/compare/decisions/bulk",
    response_model=DecisionSetResponse,
    response_model_exclude_unset=True,
)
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
        items = await _marked_items(db, project_id, request.base, request.head, comparison)
        inputs = _scoped_inputs(
            items,
            comparison.hierarchy,
            request.filters,
            request.decision,
            overwrite=request.overwrite,
            comment=request.comment,
        )
        plan = _decision_plan(items, comparison.hierarchy, inputs)
        return await _write_decision_plan(
            project_id, db, git, user, request, comparison, items, inputs, plan
        )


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
    index = DecisionIndex(comparison.items)
    return DecisionListResponse(
        base=base,
        head=head,
        base_sha=comparison.base_sha,
        head_sha=comparison.head_sha,
        items=[
            _audience_decision(
                comparison,
                StoredDecision(
                    change_id=mark.change_id,
                    decision=mark.decision,  # type: ignore[arg-type]
                    edited_value=_value(mark.edited_value),
                    comment=mark.comment,
                    user_id=mark.user_id,
                    updated_at=mark.updated_at.isoformat() if mark.updated_at else None,
                    base_sha=mark.base_sha,
                    head_sha=mark.head_sha,
                    state=index.state(
                        mark.change_id, mark.dependency_fingerprint, mark.superseded_by
                    ),
                    superseded_by=mark.superseded_by,
                    orphaned=mark.change_id not in index.items and mark.superseded_by is None,
                ),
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
    content = serialize_deterministic(apply_accepted(base_graph, head_graph, accepted)).encode()
    if len(content) > MAX_REVIEW_RESULT_BYTES:
        raise CompareTooLarge("The applied ontology would exceed the 50 MiB review limit.")
    return content


async def _find_apply_request(
    db: AsyncSession,
    project_id: UUID,
    base: str,
    head: str,
    *,
    for_update: bool = False,
) -> PullRequest | None:
    query = (
        select(PullRequest)
        .where(
            PullRequest.project_id == project_id,
            PullRequest.target_branch == base,
            PullRequest.compare_head_ref == head,
        )
        .order_by(PullRequest.pr_number.desc())
        .limit(1)
    )
    if for_update:
        query = query.with_for_update().execution_options(populate_existing=True)
    return next(iter(await db.scalars(query)), None)


def _decision_snapshot(comparison: _Comparison, marks: list[CompareDecision]) -> str:
    """Hash semantic marks on the current diff, independently of write timestamps."""
    present = {item.change_id for item in comparison.items}
    digest = hashlib.sha256()
    # Earlier snapshots may point to a PR containing a now-ineligible class.
    digest.update(f"review-parents-v1:{comparison.base_sha}:{comparison.head_sha}\n".encode())
    for mark in sorted(marks, key=lambda row: row.change_id):
        if mark.change_id in present or mark.decision == "accepted":
            value = (
                mark.change_id,
                mark.base_sha,
                mark.head_sha,
                mark.decision,
                mark.edited_value,
                mark.comment,
                mark.dependency_fingerprint,
                mark.superseded_by,
            )
            digest.update(json.dumps(value, sort_keys=True).encode())
            digest.update(b"\n")
    return digest.hexdigest()


def _apply_response(
    pr: PullRequest, left_out: ApplyLeftOut, *, already_existed: bool
) -> ApplyResponse:
    assert pr.compare_commit_sha is not None and pr.compare_applied is not None
    return ApplyResponse(
        branch=pr.source_branch,
        commit_sha=pr.compare_commit_sha,
        applied=pr.compare_applied,
        pull_request_number=pr.pr_number,
        pull_request_id=str(pr.id),
        already_existed=already_existed,
        left_out=left_out,
    )


def _eligible_acceptances(
    items: list[CompareItemData], marks: list[CompareDecision], hierarchy: CompareHierarchy
) -> tuple[list[CompareItemData], ApplyLeftOut]:
    accepted = {
        item.change_id: item
        for item in items
        if item.decision
        and item.decision.decision == "accepted"
        and item.decision.state == "current"
    }
    by_id = {item.change_id: item for item in items}
    left_out = ApplyLeftOut(undecided=sum(is_undecided(item) for item in items))
    for mark in marks:
        if mark.decision != "accepted":
            continue
        if mark.superseded_by is not None:
            left_out.superseded += 1
        elif (item := by_id.get(mark.change_id)) is None or (
            item.decision is not None and item.decision.state == "stale"
        ):
            left_out.stale += 1

    parents = ReviewParents(items, hierarchy)
    eligibility = eligible_changes(items, hierarchy, set(accepted), parents)
    left_out.dependency_left_out = eligibility.dependency_left_out
    flagged = parents.needs_parent(current_marks(items))
    left_out.needs_parent = len(flagged | eligibility.needs_parent)
    if not eligibility.ids:
        if left_out.needs_parent:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                {"message": "No changes are eligible to apply", "left_out": left_out.model_dump()},
            )
        if eligibility.missing:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                {
                    "message": "Accept the new entities these changes need, or reject the changes.",
                    "missing_entity_changes": eligibility.missing,
                },
            )
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "No changes are accepted")
    return [item for change_id, item in accepted.items() if change_id in eligibility.ids], left_out


@router.post(
    "/{project_id}/compare/apply",
    response_model=ApplyResponse,
    status_code=status.HTTP_201_CREATED,
    responses={200: {"model": ApplyResponse, "description": "Existing pull request"}},
)
async def apply_accepted_changes(
    project_id: UUID,
    request: ApplyRequest,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
    git: Annotated[GitRepositoryService, Depends(get_git)],
    user: RequiredUser,
) -> ApplyResponse:
    """Materialize accepted changes on a new or existing review pull request."""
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
    accepted, left_out = _eligible_acceptances(items, marks, comparison.hierarchy)

    snapshot = _decision_snapshot(comparison, marks)
    new_branch = f"review/{_slug(request.head)}-{uuid4().hex[:8]}"
    count = len(accepted)
    service = get_pull_request_service(db)
    branches = {request.base, request.head, new_branch}
    # Find the existing review branch under the project allocation lock, then
    # acquire all affected branch locks in the normal sorted order.
    async with pull_request_write_locks(db, project_id, set()):
        existing = await _find_apply_request(db, project_id, request.base, request.head)
        if existing is not None:
            branches.add(existing.source_branch)
        async with branch_write_locks(db, project_id, branches):
            await _require_current_refs(git, project_id, request.base, request.head, comparison)
            existing = await _find_apply_request(
                db, project_id, request.base, request.head, for_update=True
            )
            current_marks = await CompareDecisionService(db).load(
                project_id, request.base, request.head
            )
            if _decision_snapshot(comparison, current_marks) != snapshot:
                raise HTTPException(status.HTTP_409_CONFLICT, "The decisions changed during apply")
            if existing is not None and existing.compare_snapshot == snapshot:
                result = _apply_response(existing, left_out, already_existed=True)
                await db.commit()
                response.status_code = status.HTTP_200_OK
                return result

            try:
                content = await asyncio.to_thread(
                    _build_review, git, project_id, comparison, accepted
                )
            except ApplyError as exc:
                raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
            except CompareTooLarge as exc:
                raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, str(exc)) from exc
            await _require_current_refs(git, project_id, request.base, request.head, comparison)
            current_marks = await CompareDecisionService(db).load(
                project_id, request.base, request.head
            )
            if _decision_snapshot(comparison, current_marks) != snapshot:
                raise HTTPException(status.HTTP_409_CONFLICT, "The decisions changed during apply")

            open_request = (
                existing if existing is not None and existing.status == PRStatus.OPEN else None
            )
            branch = open_request.source_branch if open_request is not None else new_branch
            prior_head = open_request.compare_commit_sha if open_request is not None else None
            author_name, author_email = await resolve_commit_author(db, user)
            description = (
                f"Applies {count} accepted changes from `{request.head}` "
                f"(reviewed at {comparison.head_sha[:12]}) to `{request.base}`."
            )
            pr_create = PRCreate(
                title=request.title or f"Accepted changes from {request.head}",
                description=request.description or description,
                source_branch=branch,
                target_branch=request.base,
            )
            created = False
            commit_sha = None
            try:
                if open_request is None:
                    await asyncio.to_thread(
                        git.create_branch, project_id, branch, comparison.base_sha
                    )
                    created = True
                    db.add(
                        BranchMetadata(
                            project_id=project_id,
                            branch_name=branch,
                            created_by_id=user.id,
                            created_by_name=user.name,
                        )
                    )
                elif prior_head is not None:
                    await asyncio.to_thread(
                        _discard_interrupted_apply,
                        git,
                        project_id,
                        branch,
                        prior_head,
                        request.head,
                    )
                commit = await asyncio.to_thread(
                    lambda: git.commit_changes(
                        project_id=project_id,
                        ontology_content=content,
                        filename=comparison.filename,
                        message=f"Apply {count} accepted changes from {request.head}",
                        author_name=author_name,
                        author_email=author_email,
                        branch_name=branch,
                        expected_head=prior_head or comparison.base_sha,
                        review_base=comparison.base_sha if open_request is not None else None,
                    )
                )
                commit_sha = commit.hash
                if open_request is not None:
                    pull_request = open_request
                    project = None
                    if request.title is not None:
                        pull_request.title = request.title
                    if request.description is not None:
                        pull_request.description = request.description
                else:
                    pull_request, project = await service._claim_pull_request_already_locked(
                        project_id, pr_create, user, commit=False
                    )
                pull_request.compare_head_ref = request.head
                pull_request.compare_snapshot = snapshot
                pull_request.compare_commit_sha = commit_sha
                pull_request.compare_applied = count
                result = _apply_response(
                    pull_request, left_out, already_existed=open_request is not None
                )
                await db.commit()
            except BaseException as exc:
                # Compensate on cancellation too: a client disconnect or a
                # shutdown must not leave Git ahead of the stored receipt.
                try:
                    if created:
                        await _drop_branch(git, project_id, branch)
                    elif commit_sha is not None and prior_head is not None:
                        restored = await asyncio.to_thread(
                            git.restore_branch_head,
                            project_id,
                            branch,
                            expected_head=commit_sha,
                            target_head=prior_head,
                        )
                        if not restored:
                            logger.critical("Could not restore review branch %s", branch)
                finally:
                    await db.rollback()
                logger.warning(
                    "compare_apply_failed project=%s branch=%s error=%s compensated=%s",
                    project_id,
                    branch,
                    type(exc).__name__,
                    "branch_removed" if created else "branch_restored_or_untouched",
                )
                if not isinstance(exc, Exception):
                    raise
                if isinstance(exc, BranchHeadMismatchError):
                    raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
                if commit_sha is None:
                    logger.exception("Applying accepted changes failed for project %s", project_id)
                    raise HTTPException(
                        status.HTTP_503_SERVICE_UNAVAILABLE,
                        "The review branch could not be written",
                    ) from exc
                raise

    logger.info(
        "compare_apply project=%s pull_request=%s branch=%s commit=%s applied=%d "
        "refreshed=%s base_sha=%s head_sha=%s user=%s",
        project_id,
        result.pull_request_id,
        result.branch,
        result.commit_sha,
        count,
        project is None,
        comparison.base_sha,
        comparison.head_sha,
        user.id,
    )
    try:
        if project is not None:
            await service._finalize_created_pull_request(
                project_id, pr_create, user, project, pull_request
            )
        else:
            response.status_code = status.HTTP_200_OK
            await service._sync_pull_request_to_github(project_id, pull_request)
    except Exception:
        logger.exception("Could not finalize review PR %s", result.pull_request_id)
        await db.rollback()
    return result


_APPLY_MESSAGE = re.compile(r"Apply \d+ accepted changes from (?P<head>.+)\n?\Z")


def _discard_interrupted_apply(
    git: GitRepositoryService, project_id: UUID, branch: str, prior_head: str, head_ref: str
) -> None:
    """Move a review branch back when an interrupted apply left it one commit ahead.

    An apply that dies between its Git commit and its database commit leaves
    the branch ahead of the recorded receipt, and every later apply would then
    fail the head check for good. The stray commit is recognized by its parent
    (the recorded head) and by the apply commit message; anything else, such
    as a person's commit on the review branch, is left for the 409.
    """
    repo = git.get_repository(project_id)
    try:
        actual = repo.repo.references[f"refs/heads/{branch}"].peel(pygit2.Commit)
    except (KeyError, ValueError, pygit2.GitError):
        return
    if str(actual.id) == prior_head or not actual.parent_ids:
        return
    match = _APPLY_MESSAGE.fullmatch(actual.message)
    if str(actual.parent_ids[0]) != prior_head or match is None or match["head"] != head_ref:
        return
    restored = repo.restore_branch_head(
        branch, expected_head=str(actual.id), target_head=prior_head
    )
    logger.warning(
        "compare_apply_recovered project=%s branch=%s discarded=%s restored_to=%s ok=%s",
        project_id,
        branch,
        actual.id,
        prior_head,
        restored,
    )


async def _drop_branch(git: GitRepositoryService, project_id: UUID, branch: str) -> None:
    try:
        await asyncio.to_thread(git.delete_branch, project_id, branch, True)
    except Exception:
        logger.critical(
            "Could not remove review branch %s of project %s", branch, project_id, exc_info=True
        )


def _prepare_revision(
    git: GitRepositoryService,
    project_id: UUID,
    comparison: _Comparison,
    item: CompareItemData,
    value: ChangeValue,
) -> tuple[bytes, CompareResult, CompareItemData]:
    repo = git.get_repository(project_id)
    filename = comparison.filename
    base = parse_review_graph(repo.read_file(comparison.base_sha, filename), filename)
    head = parse_review_graph(repo.read_file(comparison.head_sha, filename), filename)
    content = revise_graph(base, head, item, value, review_rdf_format(filename))
    # Compare the serialized graph to ensure the replacement survives a round trip.
    revised = parse_review_graph(content, filename)
    result = _compare_review_graphs(base, revised)
    for candidate in result.items:
        if (
            candidate.entity.iri == item.entity.iri
            and candidate.property == item.property
            and candidate.change_type == item.change_type
            and candidate.after == value
        ):
            return content, result, candidate
    raise model_failed()


@router.post("/{project_id}/compare/revise", response_model=ReviseResponse)
async def revise_change(
    project_id: UUID,
    request: ReviseRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    git: Annotated[GitRepositoryService, Depends(get_git)],
    user: RequiredUser,
    x_byo_api_key: Annotated[str | None, Header(alias="X-BYO-API-Key")] = None,
) -> ReviseResponse:
    """Commit one new AI proposal and link the previous decision to it."""
    comparison = await _decision_target(project_id, db, git, user, request)
    if not comparison.head_is_branch:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The head must be a branch")
    default_branch = await asyncio.to_thread(git.get_default_branch, project_id)
    if request.head in {default_branch, request.base}:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            {
                "code": "not_revisable",
                "message": "The head must be a separate review branch.",
            },
        )
    item = next((item for item in comparison.items if item.change_id == request.change_id), None)
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "The change is absent from this comparison")
    if (
        item.origin not in ("ai", "ai_edited")
        or item.after is None
        or item.after.kind != "literal"
        or not item.change_type.endswith(("_added", "_changed"))
    ):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            {
                "code": "not_revisable",
                "message": "Only added or changed AI literals can be revised.",
            },
        )
    if not fits_revise_prompt(item.after.value):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            {
                "code": "not_revisable",
                "message": "This value is too long to revise with AI. Edit it by hand instead.",
            },
        )
    decisions = CompareDecisionService(db)
    old_marks = await decisions.load(
        project_id, request.base, request.head, change_ids=[item.change_id]
    )
    if old_marks and old_marks[0].superseded_by is not None:
        raise _superseded_conflict(item.change_id, old_marks[0].superseded_by)
    value, model = await generate_replacement(
        db, project_id, user, comparison.role or "", item, x_byo_api_key
    )
    try:
        async with _compute_slots:
            content, result, candidate = await asyncio.to_thread(
                _prepare_revision, git, project_id, comparison, item, value
            )
    except CompareTooLarge as exc:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, str(exc)) from exc

    batch_id = uuid4()
    author_name, author_email = await resolve_commit_author(db, user)
    async with branch_write_locks(db, project_id, {request.base, request.head}):
        await _require_current_refs(git, project_id, request.base, request.head, comparison)
        marks = await decisions.load(
            project_id, request.base, request.head, change_ids=[item.change_id, candidate.change_id]
        )
        for mark in marks:
            if mark.change_id == candidate.change_id:
                # A content ID with an older mark cannot identify a new undecided proposal.
                raise model_failed()
            if mark.superseded_by is not None:
                raise _superseded_conflict(item.change_id, mark.superseded_by)
        commit_sha = None
        try:
            commit = await asyncio.to_thread(
                git.commit_changes,
                project_id=project_id,
                ontology_content=content,
                filename=comparison.filename,
                message=f"Revise AI proposal {item.change_id}",
                author_name=author_name,
                author_email=author_email,
                branch_name=request.head,
                expected_head=comparison.head_sha,
            )
            commit_sha = commit.hash
            await StatementOriginService(db).record(
                project_id=project_id,
                batch_id=batch_id,
                branch=request.head,
                items=[replace(candidate, before=None)],
                source="compare_revise",
                user_id=user.id,
                model=model,
            )
            previous = await decisions.supersede(
                project_id, request.base, request.head, item.change_id, candidate.change_id
            )
            response = ReviseResponse(
                head_sha=commit_sha,
                change=CompareItem.model_validate(
                    replace(
                        candidate,
                        origin="ai",
                        batch_id=str(batch_id),
                        supersedes=previous
                        if previous and previous.decision != "pending"
                        else None,
                    )
                ),
                supersedes=RevisePreviousDecision(
                    change_id=item.change_id,
                    decision=previous.decision if previous else None,  # type: ignore[arg-type]
                ),
            )
            await db.commit()
        except BranchHeadMismatchError:
            # Keep the same fresh-SHA 409 as decision writes.
            await _require_current_refs(git, project_id, request.base, request.head, comparison)
            raise HTTPException(status.HTTP_409_CONFLICT, "The compared refs moved.") from None
        except BaseException as exc:
            # Compensate on cancellation too, so the head never keeps a
            # replacement that has no proposal ledger row.
            await _rollback_draft_write(
                db, git, project_id, request.head, comparison.head_sha, commit_sha
            )
            logger.error(
                "Compare revise write failed for project %s (%s)", project_id, type(exc).__name__
            )
            if not isinstance(exc, Exception):
                raise
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, "The draft could not be revised; try again"
            ) from exc

    logger.info(
        "compare_revise project=%s branch=%s commit=%s change=%s replacement=%s "
        "batch=%s model=%s user=%s",
        project_id,
        request.head,
        commit_sha,
        item.change_id,
        candidate.change_id,
        batch_id,
        model,
        user.id,
    )
    compare_cache.put(
        (str(project_id), comparison.filename, comparison.base_sha, commit_sha), result
    )
    return response
