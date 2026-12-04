"""Draft intake: an AI-enriched ontology becomes a reviewable draft branch."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from typing import Annotated, Any
from urllib.parse import quote
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Form, HTTPException, UploadFile, status
from rdflib import Graph
from sqlalchemy.ext.asyncio import AsyncSession

from ontokit.api.routes.compare import MAX_COMPARE_CHANGES, parse_review_graph, review_rdf_format
from ontokit.core.api_paths import DRAFT_INTAKE_PATH
from ontokit.core.auth import RequiredUser
from ontokit.core.database import get_db
from ontokit.core.limits import MAX_TURTLE_PAYLOAD_BYTES
from ontokit.git import GitRepositoryService, get_git_service, serialize_deterministic
from ontokit.models.branch_metadata import BranchMetadata
from ontokit.schemas.compare import DraftIntakeResponse
from ontokit.services.branch_lock import branch_write_lock
from ontokit.services.change_history_reconciler import enqueue_change_history
from ontokit.services.commit_identity import resolve_commit_author
from ontokit.services.compare_service import (
    CompareResult,
    CompareTooLarge,
    compare_cache,
    compare_graphs,
)
from ontokit.services.llm.rate_limiter import RATE_LIMITS, RateMeterUnavailable, check_rate_limit
from ontokit.services.ontology import FORMAT_MAP
from ontokit.services.project_service import get_project_service
from ontokit.services.statement_origin_service import (
    StatementOriginService,
    collect_translation_digests,
)

logger = logging.getLogger(__name__)

router = APIRouter()

MAX_DRAFT_FILE_SIZE = MAX_TURTLE_PAYLOAD_BYTES
_DRAFT_FILE_TYPES = {
    "application/octet-stream",
    "application/n-triples",
    "application/owl+xml",
    "application/rdf+xml",
    "application/turtle",
    "application/x-turtle",
    "application/xml",
    "text/n3",
    "text/plain",
    "text/rdf+n3",
    "text/turtle",
    "text/xml",
}
_EDITOR_ROLES = ("owner", "admin", "editor")
_SLUG_CHARS = re.compile(r"[^a-z0-9]+")
_ModelName = Annotated[str | None, Form(max_length=255, pattern=r"^[^\x00]*$")]
_DraftName = Annotated[str | None, Form(max_length=80, pattern=r"^[^\x00]*$")]
_BaseBranch = Annotated[str | None, Form(max_length=255, pattern=r"^[^\x00]+$")]


def get_git() -> GitRepositoryService:
    return get_git_service()


def _get_redis() -> Any:
    try:
        from ontokit.main import redis_pool
    except ImportError:
        return None
    return redis_pool


def _slug(name: str | None) -> str:
    slug = _SLUG_CHARS.sub("-", (name or "").lower()).strip("-")[:40].strip("-")
    return slug or "ai"


def _upload_label(filename: str | None) -> str:
    """Return a one-line, bounded file name that is safe inside a commit message."""
    name = os.path.basename((filename or "").replace("\\", "/"))
    name = "".join(ch for ch in name if ch.isprintable())[:100].strip()
    return name or "upload"


def _parse_upload(content: bytes, filename: str) -> Graph:
    graph = parse_review_graph(content, filename)
    if len(graph) == 0:
        raise ValueError("The file holds no statements")
    return graph


def _prepare(
    git: GitRepositoryService,
    project_id: UUID,
    filename: str,
    base_branch: str,
    upload: bytes,
    upload_name: str,
) -> tuple[str, bytes, CompareResult]:
    """Parse, normalize, and compare the draft against the base head (blocking)."""
    repo = git.get_repository(project_id)
    base_sha, _ = repo.resolve_review_ref(base_branch, branch_only=True)
    draft = _parse_upload(upload, upload_name)
    base_graph = parse_review_graph(repo.read_file(base_sha, filename), filename)
    result = compare_graphs(base_graph, draft, max_changes=MAX_COMPARE_CHANGES)
    normalized = serialize_deterministic(draft).encode()
    if len(normalized) > MAX_DRAFT_FILE_SIZE:
        raise CompareTooLarge("The normalized draft exceeds the 50 MiB file limit.")
    collect_translation_digests(draft, result)
    return base_sha, normalized, result


async def _check_rate(project_id: UUID, user_id: str, role: str) -> None:
    """Charge one call against the role's daily allowance before preparation."""
    if RATE_LIMITS[role] is None:
        return
    redis = _get_redis()
    try:
        if redis is None:
            raise RateMeterUnavailable("No Redis rate meter is configured")
        allowed = await check_rate_limit(redis, str(project_id), user_id, role, fail_open=False)
    except RateMeterUnavailable as exc:
        logger.warning("Draft rate metering unavailable for project %s", project_id)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Draft rate metering is unavailable; try again"
        ) from exc
    if not allowed:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"Daily AI limit reached for your role ({role}). Try again tomorrow.",
        )


@router.post(
    DRAFT_INTAKE_PATH,
    response_model=DraftIntakeResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_draft(
    project_id: UUID,
    file: UploadFile,
    db: Annotated[AsyncSession, Depends(get_db)],
    git: Annotated[GitRepositoryService, Depends(get_git)],
    user: RequiredUser,
    name: _DraftName = None,
    base: _BaseBranch = None,
    model: _ModelName = None,
) -> DraftIntakeResponse:
    """Commit an AI-enriched ontology file to a new draft branch for review.

    The file is parsed, normalized through the deterministic Turtle serializer,
    and committed to ``draft/<name>-<batch>`` from ``base`` (the default branch
    if omitted). Every statement it adds or removes is recorded as an AI
    proposal under one ``batch_id``, so the compare view reads them as ``ai``.
    Requires the editor role or higher and counts as one call against the
    role's daily AI limit.
    """
    project = await get_project_service(db).get(project_id, user)
    role = project.user_role or "viewer"
    if role not in _EDITOR_ROLES:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Must be an editor or higher to add drafts")
    if not project.source_file_path or not git.repository_exists(project_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Project has no ontology history")
    filename = project.git_ontology_path or os.path.basename(project.source_file_path)
    if FORMAT_MAP.get(os.path.splitext(filename)[1].lower()) != "turtle":
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Draft intake needs a project whose ontology is stored as Turtle",
        )

    try:
        review_rdf_format(file.filename or "")
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    media_type = (file.content_type or "application/octet-stream").partition(";")[0].strip().lower()
    if media_type not in _DRAFT_FILE_TYPES:
        raise HTTPException(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "Unsupported RDF file media type"
        )
    upload = await file.read(MAX_DRAFT_FILE_SIZE + 1)
    if len(upload) > MAX_DRAFT_FILE_SIZE:
        raise HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE,
            f"File too large. Maximum size is {MAX_DRAFT_FILE_SIZE // (1024 * 1024)} MB",
        )
    await _check_rate(project_id, user.id, role)

    base_branch: str = (
        base if base is not None else await asyncio.to_thread(git.get_default_branch, project_id)
    )
    try:
        base_sha, normalized, result = await asyncio.to_thread(
            _prepare, git, project_id, filename, base_branch, upload, file.filename or ""
        )
    except CompareTooLarge as exc:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except Exception as exc:
        # Parser messages quote the offending input; log the error type only.
        logger.warning(
            "Draft intake could not read project %s (%s)", project_id, type(exc).__name__
        )
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "The file or the base branch could not be read"
        ) from exc
    if not result.items:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "The draft makes no changes to the base"
        )

    batch_id = uuid4()
    branch = f"draft/{_slug(name)}-{batch_id.hex[:8]}"
    author_name, author_email = await resolve_commit_author(db, user)
    async with branch_write_lock(db, project_id, branch):
        created = False
        try:
            await asyncio.to_thread(git.create_branch, project_id, branch, base_sha)
            created = True
            db.add(
                BranchMetadata(
                    project_id=project_id,
                    branch_name=branch,
                    created_by_id=user.id,
                    created_by_name=user.name,
                )
            )
            commit = await asyncio.to_thread(
                lambda: git.commit_changes(
                    project_id=project_id,
                    ontology_content=normalized,
                    filename=filename,
                    message=f"Add AI draft {batch_id} from {_upload_label(file.filename)}",
                    author_name=author_name,
                    author_email=author_email,
                    branch_name=branch,
                    expected_head=base_sha,
                )
            )
            recorded = await StatementOriginService(db).record(
                project_id=project_id,
                batch_id=batch_id,
                branch=branch,
                items=result.items,
                source="draft_intake",
                user_id=user.id,
                model=model,
            )
            await db.commit()
        except BaseException as exc:
            # Compensate on cancellation too: a client disconnect or a shutdown
            # must not leave a draft branch without its proposal ledger.
            await db.rollback()
            if created:
                try:
                    await asyncio.to_thread(git.delete_branch, project_id, branch, True)
                except Exception:
                    logger.critical(
                        "Could not remove draft branch %s of project %s after a failed intake",
                        branch,
                        project_id,
                        exc_info=True,
                    )
            if not isinstance(exc, Exception):
                raise
            logger.exception("Draft intake failed for project %s", project_id)
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, "The draft could not be saved; try again"
            ) from exc

    # The committed file parses to the same canonical statements as the upload.
    compare_cache.put((str(project_id), filename, base_sha, commit.hash), result)
    try:
        await enqueue_change_history(project_id, branch, git=git)
    except Exception:
        logger.warning("Could not queue change history for draft %s", branch, exc_info=True)

    return DraftIntakeResponse(
        branch=branch,
        base=base_branch,
        base_sha=base_sha,
        head_sha=commit.hash,
        batch_id=str(batch_id),
        changes=len(result.items),
        statements_recorded=recorded,
        compare_url=(
            f"/api/v1/projects/{project_id}/compare?base={quote(base_branch, safe='')}"
            f"&head={quote(branch, safe='')}"
        ),
    )
