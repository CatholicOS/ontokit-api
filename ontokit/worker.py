"""ARQ worker for background task processing."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from collections.abc import Set as AbstractSet
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pygit2
from arq import ArqRedis, Retry, cron, func
from sqlalchemy import select
from sqlalchemy.exc import ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import selectinload

from ontokit.core.config import settings
from ontokit.core.constants import (
    LINT_UPDATES_CHANNEL,
    NORMALIZATION_UPDATES_CHANNEL,
    ONTOLOGY_INDEX_UPDATES_CHANNEL,
    PR_PARTY_CREDENTIAL_REWRAP_APPLY_JOB_ID,
    PR_PARTY_CREDENTIAL_REWRAP_CONFIRMATION,
    PR_PARTY_CREDENTIAL_REWRAP_DRY_RUN_JOB_ID,
    PR_PARTY_CREDENTIAL_REWRAP_TASK,
    QUALITY_UPDATES_CHANNEL,
    REMOTE_SYNC_UPDATES_CHANNEL,
)
from ontokit.core.redis import get_redis_settings
from ontokit.git.bare_repository import BareGitRepositoryService
from ontokit.models.lint import LintIssue, LintRun, LintRunStatus
from ontokit.models.lint_config import ProjectLintConfig
from ontokit.models.project import Project, get_git_ontology_path
from ontokit.models.pull_request import GitHubIntegration
from ontokit.services.ai_origin_service import AIOriginService
from ontokit.services.change_history_reconciler import (
    ChangeHistoryReconciler,
    ReconciliationResult,
    enqueue_change_history,
    history_branches,
)
from ontokit.services.demo_project_provisioning import demo_generation_attempt_lease
from ontokit.services.demo_retention import DemoRetentionService
from ontokit.services.demo_target_authorizer import DemoTargetDenied, integration_target_load
from ontokit.services.github_sync import GITHUB_PROJECT_SYNC_TASK, sync_github_project
from ontokit.services.linter import LintResult, get_linter
from ontokit.services.normalization_service import NormalizationService
from ontokit.services.ontology import get_ontology_service
from ontokit.services.statement_origin_service import StatementOriginService
from ontokit.services.storage import get_storage_service
from ontokit.services.translation_jobs import (
    TRANSLATION_ENTITY_MAX_TRIES,
    run_label_diff_job,
    run_translation_backfill_job,
    run_translation_entity_job,
)

logger = logging.getLogger(__name__)

# Format map matching ontokit.services.ontology.FORMAT_MAP
_FORMAT_MAP: dict[str, str] = {
    ".ttl": "turtle",
    ".owl": "xml",
    ".rdf": "xml",
    ".n3": "n3",
    ".nt": "nt",
    ".jsonld": "json-ld",
    ".json": "json-ld",
}


def _parse_rdf(content_str: str, rdf_format: str) -> Any:
    """Parse RDF content into a Graph (for use with ProcessPoolExecutor).

    RDFLib's graph.parse() is CPU-bound and holds the GIL, so it must run
    in a separate process to keep the worker event loop responsive.
    """
    from rdflib import Graph

    graph = Graph()
    graph.parse(data=content_str, format=rdf_format)
    return graph


def _parse_and_run_consistency_check(
    content_str: str, rdf_format: str, project_id: str, branch: str
) -> Any:
    """Parse RDF and run consistency check in a single subprocess.

    Avoids double-pickling the Graph object across process boundaries.
    """
    from ontokit.services.consistency_service import run_consistency_check

    graph = _parse_rdf(content_str, rdf_format)
    return run_consistency_check(graph, project_id, branch)


async def run_ontology_index_task(
    ctx: dict[str, Any],
    project_id: str,
    branch: str = "main",
    commit_hash: str | None = None,
) -> dict[str, Any]:
    """
    Background task to build/rebuild the PostgreSQL ontology index.

    Args:
        ctx: ARQ context with db session and services
        project_id: The project UUID to index
        branch: The branch to index
        commit_hash: The commit hash to record (if None, determined from git)

    Returns:
        Dict with entity_count and status
    """
    db: AsyncSession = ctx["db"]
    redis: ArqRedis = ctx["redis"]

    project_uuid = UUID(project_id)

    try:
        # Verify project exists (eagerly load github_integration for file path)
        result = await db.execute(
            select(Project)
            .options(selectinload(Project.github_integration))
            .where(Project.id == project_uuid)
        )
        project = result.scalar_one_or_none()

        if not project:
            raise ValueError(f"Project {project_id} not found")

        filename = get_git_ontology_path(project)

        if not project.source_file_path and not project.github_integration:
            raise ValueError(f"Project {project_id} has no ontology file")

        logger.info("Starting ontology index for project %s branch %s", project_id, branch)

        # Notify start
        await redis.publish(
            ONTOLOGY_INDEX_UPDATES_CHANNEL,
            json.dumps({"type": "index_started", "project_id": project_id, "branch": branch}),
        )

        # Load ontology from git or storage
        storage = get_storage_service()
        ontology_service = get_ontology_service(storage)

        git_service = BareGitRepositoryService()
        if git_service.repository_exists(project_uuid):
            graph = await ontology_service.load_from_git(
                project_uuid, branch, filename, git_service
            )
            # Determine commit hash from git if not provided
            if commit_hash is None:
                try:
                    repo = git_service.get_repository(project_uuid)
                    commit_hash = repo.get_branch_commit_hash(branch)
                except Exception:
                    commit_hash = "unknown"
        elif project.source_file_path:
            graph = await ontology_service.load_from_storage(
                project_uuid, project.source_file_path, branch
            )
            if commit_hash is None:
                commit_hash = "storage"
        else:
            raise ValueError(f"Project {project_id} has no git repository and no storage file")

        # Run indexing
        from ontokit.services.ontology_index import OntologyIndexService

        index_service = OntologyIndexService(db)
        entity_count = await index_service.full_reindex(project_uuid, branch, graph, commit_hash)

        # Notify completion
        await redis.publish(
            ONTOLOGY_INDEX_UPDATES_CHANNEL,
            json.dumps(
                {
                    "type": "index_complete",
                    "project_id": project_id,
                    "branch": branch,
                    "entity_count": entity_count,
                }
            ),
        )

        return {
            "entity_count": entity_count,
            "status": "completed",
            "commit_hash": commit_hash,
        }

    except Exception as e:
        logger.exception(
            "Ontology index failed for project %s branch %s: %s",
            project_id,
            branch,
            e,
        )

        # Notify failure
        await redis.publish(
            ONTOLOGY_INDEX_UPDATES_CHANNEL,
            json.dumps(
                {
                    "type": "index_failed",
                    "project_id": project_id,
                    "branch": branch,
                    "error": str(e),
                }
            ),
        )

        raise


async def run_lint_task(
    ctx: dict[str, Any],
    project_id: str,
    branch: str = "main",
) -> dict[str, Any]:
    """
    Background task to lint an ontology project.

    Args:
        ctx: ARQ context with db session and services
        project_id: The project UUID to lint
        branch: The git branch to lint (default: "main")

    Returns:
        Dict with run_id and issues_found
    """
    db: AsyncSession = ctx["db"]
    redis: ArqRedis = ctx["redis"]

    project_uuid = UUID(project_id)
    run: LintRun | None = None

    try:
        # Verify project exists (eagerly load github_integration for file path)
        result = await db.execute(
            select(Project)
            .options(selectinload(Project.github_integration))
            .where(Project.id == project_uuid)
        )
        project = result.scalar_one_or_none()

        if not project:
            raise ValueError(f"Project {project_id} not found")

        if not project.source_file_path and not project.github_integration:
            raise ValueError(f"Project {project_id} has no ontology file")

        filename = get_git_ontology_path(project)

        # Create lint run record
        run = LintRun(
            project_id=project_uuid,
            status=LintRunStatus.RUNNING.value,
        )
        db.add(run)
        await db.commit()
        await db.refresh(run)

        run_id = run.id
        logger.info(f"Started lint run {run_id} for project {project_id}")

        # Notify via pubsub that lint has started
        await redis.publish(
            LINT_UPDATES_CHANNEL,
            json.dumps(
                {
                    "type": "lint_started",
                    "project_id": project_id,
                    "run_id": str(run_id),
                }
            ),
        )

        # Load ontology from git or storage
        storage = get_storage_service()
        ontology_service = get_ontology_service(storage)

        git_service = BareGitRepositoryService()
        if git_service.repository_exists(project_uuid):
            graph = await ontology_service.load_from_git(
                project_uuid, branch, filename, git_service
            )
        elif project.source_file_path:
            graph = await ontology_service.load_from_storage(
                project_uuid, project.source_file_path, branch
            )
        else:
            raise ValueError(f"Project {project_id} has no git repository and no storage file")

        # Load per-project lint configuration. Tolerate the table being absent
        # (migration not yet applied) by falling back to all rules; let any
        # other SQL error propagate.
        enabled_rules: AbstractSet[str] | None
        try:
            config_result = await db.execute(
                select(ProjectLintConfig).where(ProjectLintConfig.project_id == project_uuid)
            )
            lint_config = config_result.scalar_one_or_none()
            enabled_rules = lint_config.get_enabled_rule_ids() if lint_config else None
        except ProgrammingError as e:
            # 42P01 = undefined_table. Re-raise anything else (syntax errors,
            # missing columns, permission failures, ...) so we don't mask bugs.
            if getattr(e.orig, "pgcode", None) != "42P01":
                raise
            logger.warning(
                "project_lint_configs table not found; using all lint rules. "
                "Run `alembic upgrade head` to enable per-project lint configuration."
            )
            await db.rollback()
            enabled_rules = None

        # Run linting
        linter = get_linter(enabled_rules=enabled_rules)
        lint_results: list[LintResult] = await linter.lint(graph, project_uuid)

        # Save issues to database
        for lint_result in lint_results:
            issue = LintIssue(
                run_id=run_id,
                project_id=project_uuid,
                issue_type=lint_result.issue_type,
                rule_id=lint_result.rule_id,
                message=lint_result.message,
                subject_iri=lint_result.subject_iri,
                subject_type=lint_result.subject_type,
                details=lint_result.details,
            )
            db.add(issue)

        # Update run status
        run.status = LintRunStatus.COMPLETED.value
        run.completed_at = datetime.now(UTC)
        run.issues_found = len(lint_results)

        await db.commit()

        logger.info(
            f"Completed lint run {run_id} for project {project_id}: "
            f"found {len(lint_results)} issues"
        )

        # Notify via pubsub that lint is complete
        await redis.publish(
            LINT_UPDATES_CHANNEL,
            json.dumps(
                {
                    "type": "lint_complete",
                    "project_id": project_id,
                    "run_id": str(run_id),
                    "issues_found": len(lint_results),
                }
            ),
        )

        return {
            "run_id": str(run_id),
            "issues_found": len(lint_results),
            "status": "completed",
        }

    except Exception as e:
        logger.exception(f"Lint run failed for project {project_id}: {e}")

        # Update run status to failed
        if run:
            run.status = LintRunStatus.FAILED.value
            run.completed_at = datetime.now(UTC)
            run.error_message = str(e)
            await db.commit()

            # Notify via pubsub that lint failed
            await redis.publish(
                LINT_UPDATES_CHANNEL,
                json.dumps(
                    {
                        "type": "lint_failed",
                        "project_id": project_id,
                        "run_id": str(run.id),
                        "error": str(e),
                    }
                ),
            )

        raise


async def check_normalization_status_task(
    ctx: dict[str, Any],
    project_id: str,
) -> dict[str, Any]:
    """
    Background task to check if a project needs normalization.

    Args:
        ctx: ARQ context with db session and services
        project_id: The project UUID to check

    Returns:
        Dict with needs_normalization status
    """
    db: AsyncSession = ctx["db"]
    redis: ArqRedis = ctx["redis"]

    project_uuid = UUID(project_id)

    try:
        # Verify project exists
        result = await db.execute(select(Project).where(Project.id == project_uuid))
        project = result.scalar_one_or_none()

        if not project:
            logger.warning(f"Project {project_id} not found for normalization check")
            return {"needs_normalization": False, "error": "Project not found"}

        if not project.source_file_path:
            return {"needs_normalization": False, "error": "No ontology file"}

        # Check normalization status
        storage = get_storage_service()
        norm_service = NormalizationService(db, storage)

        status = await norm_service.check_normalization_status(project)

        # Publish status update via Redis
        await redis.publish(
            NORMALIZATION_UPDATES_CHANNEL,
            json.dumps(
                {
                    "type": "normalization_status",
                    "project_id": project_id,
                    "needs_normalization": status["needs_normalization"],
                }
            ),
        )

        logger.info(
            f"Normalization check for project {project_id}: "
            f"needs_normalization={status['needs_normalization']}"
        )

        return {
            "project_id": project_id,
            "needs_normalization": status["needs_normalization"],
            "last_run": str(status["last_run"]) if status["last_run"] else None,
            "error": status.get("error"),
        }

    except Exception as e:
        logger.exception(f"Normalization check failed for project {project_id}: {e}")
        return {
            "project_id": project_id,
            "needs_normalization": False,
            "error": str(e),
        }


async def run_normalization_task(
    ctx: dict[str, Any],
    project_id: str,
    user_id: str | None = None,
    user_name: str | None = None,
    user_email: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """
    Background task to run normalization with canonical bnode identifiers.

    This is the expensive operation that creates deterministic bnode IDs
    using SHA-256 hashing. It should be run as a background task for large
    ontologies.

    Args:
        ctx: ARQ context with db session and services
        project_id: The project UUID to normalize
        user_id: ID of the user who triggered normalization
        user_name: Name of the user (for commit author)
        user_email: Email of the user (for commit author)
        dry_run: If True, don't commit changes

    Returns:
        Dict with run_id and status
    """
    db: AsyncSession = ctx["db"]
    redis: ArqRedis = ctx["redis"]

    project_uuid = UUID(project_id)

    try:
        # Notify start
        await redis.publish(
            NORMALIZATION_UPDATES_CHANNEL,
            json.dumps(
                {
                    "type": "normalization_started",
                    "project_id": project_id,
                    "dry_run": dry_run,
                }
            ),
        )

        # Get project
        result = await db.execute(select(Project).where(Project.id == project_uuid))
        project = result.scalar_one_or_none()

        if not project:
            raise ValueError(f"Project {project_id} not found")

        if not project.source_file_path:
            raise ValueError(f"Project {project_id} has no ontology file")

        # Create mock user for the service
        class MockUser:
            def __init__(self, uid: str | None, name: str | None, email: str | None):
                self.id = uid
                self.name = name or "OntoKit System"
                self.email = email or "system@ontokit.dev"

        user = MockUser(user_id, user_name, user_email) if user_id else None

        # Run normalization
        storage = get_storage_service()
        norm_service = NormalizationService(db, storage)

        run, original_content, normalized_content = await norm_service.run_normalization(
            project=project,
            user=user,  # type: ignore[arg-type]
            trigger_type="manual",
            dry_run=dry_run,
        )

        logger.info(
            f"Normalization {'preview' if dry_run else 'run'} completed for project {project_id}, "
            f"run_id={run.id}"
        )

        # Notify completion
        await redis.publish(
            NORMALIZATION_UPDATES_CHANNEL,
            json.dumps(
                {
                    "type": "normalization_complete",
                    "project_id": project_id,
                    "run_id": str(run.id),
                    "dry_run": dry_run,
                    "commit_hash": run.commit_hash or "",
                }
            ),
        )

        return {
            "project_id": project_id,
            "run_id": str(run.id),
            "dry_run": dry_run,
            "commit_hash": run.commit_hash,
            "status": "completed",
        }

    except Exception as e:
        logger.exception(f"Normalization failed for project {project_id}: {e}")

        # Notify failure
        await redis.publish(
            NORMALIZATION_UPDATES_CHANNEL,
            json.dumps(
                {
                    "type": "normalization_failed",
                    "project_id": project_id,
                    "error": str(e),
                }
            ),
        )

        return {
            "project_id": project_id,
            "error": str(e),
            "status": "failed",
        }


async def check_all_projects_normalization(ctx: dict[str, Any]) -> dict[str, Any]:
    """
    Cron task to check all projects for normalization needs.

    This runs periodically and publishes updates for any projects
    that need normalization.
    """
    db: AsyncSession = ctx["db"]
    redis: ArqRedis = ctx["redis"]

    try:
        # Get all projects with ontology files
        result = await db.execute(select(Project).where(Project.source_file_path.isnot(None)))
        projects = result.scalars().all()

        storage = get_storage_service()
        norm_service = NormalizationService(db, storage)

        projects_needing_normalization = []

        for project in projects:
            try:
                status = await norm_service.check_normalization_status(project)
                if status["needs_normalization"]:
                    projects_needing_normalization.append(str(project.id))

                    # Publish status update
                    await redis.publish(
                        NORMALIZATION_UPDATES_CHANNEL,
                        json.dumps(
                            {
                                "type": "normalization_status",
                                "project_id": str(project.id),
                                "needs_normalization": True,
                            }
                        ),
                    )
            except Exception as e:
                logger.warning(f"Failed to check normalization for project {project.id}: {e}")

        logger.info(
            f"Normalization check complete: {len(projects_needing_normalization)} of "
            f"{len(projects)} projects need normalization"
        )

        return {
            "total_projects": len(projects),
            "projects_needing_normalization": len(projects_needing_normalization),
            "project_ids": projects_needing_normalization,
        }

    except Exception as e:
        logger.exception(f"All projects normalization check failed: {e}")
        raise


async def auto_submit_stale_suggestions(ctx: dict[str, Any]) -> dict[str, Any]:
    """Auto-create PRs for abandoned suggestion sessions (inactive 30+ min)."""
    db: AsyncSession = ctx["db"]

    try:
        from ontokit.services.suggestion_service import SuggestionService

        service = SuggestionService(db)
        count = await service.auto_submit_stale_sessions()
        # Anonymous sessions get a dedicated reaper (discard + branch delete at
        # token TTL) — the authed sweep excludes them by design (PR-7).
        reaped = await service.reap_stale_anonymous_sessions()

        logger.info(
            f"Auto-submit complete: {count} stale suggestion sessions submitted, "
            f"{reaped} stale anonymous sessions reaped"
        )
        return {"auto_submitted": count, "anonymous_reaped": reaped}

    except Exception as e:
        logger.exception(f"Auto-submit stale suggestions failed: {e}")
        raise


async def auto_accept_suggestions(ctx: dict[str, Any]) -> dict[str, Any]:
    """Merge trusted suggestions whose quiet period has elapsed (R11).

    Anonymous, untrusted and LLM-generated suggestions are excluded at the
    query, at the atomic claim, and again by the merge-time tier re-check —
    R13 ("LLM output never auto-accepts, at any tier, ever") is not allowed to
    depend on a single guard.
    """
    db: AsyncSession = ctx["db"]

    try:
        from ontokit.services.suggestion_service import SuggestionService

        count = await SuggestionService(db).auto_accept_ripe_sessions()
        logger.info(f"Auto-accept complete: {count} trusted suggestions merged")
        return {"auto_accepted": count}

    except Exception as e:
        logger.exception(f"Auto-accept sweep failed: {e}")
        raise


async def run_consistency_check_task(
    ctx: dict[str, Any],
    project_id: str,
    branch: str = "main",
    job_id: str | None = None,
) -> dict[str, Any]:
    """
    Background task to run consistency checks on a project ontology.

    Loads the graph, runs all consistency rules, caches the result in Redis,
    and publishes progress via the QUALITY_UPDATES_CHANNEL.
    """
    db: AsyncSession = ctx["db"]
    redis: ArqRedis = ctx["redis"]

    project_uuid = UUID(project_id)

    try:
        # Notify start
        await redis.publish(
            QUALITY_UPDATES_CHANNEL,
            json.dumps(
                {
                    "type": "consistency_started",
                    "project_id": project_id,
                    "branch": branch,
                    "job_id": job_id,
                }
            ),
        )

        # Load project (eagerly load github_integration for file path resolution)
        result = await db.execute(
            select(Project)
            .options(selectinload(Project.github_integration))
            .where(Project.id == project_uuid)
        )
        project = result.scalar_one_or_none()
        if not project:
            raise ValueError(f"Project {project_id} not found")
        if not project.source_file_path and not project.github_integration:
            raise ValueError(f"Project {project_id} has no ontology file")

        # Load ontology content and parse in a subprocess (CPU-bound, holds GIL)
        import asyncio
        from concurrent.futures import ProcessPoolExecutor

        git_service = BareGitRepositoryService()
        filename = get_git_ontology_path(project)

        if git_service.repository_exists(project_uuid):
            content_bytes = git_service.get_file_from_branch(project_uuid, branch, filename)
            content_str = content_bytes.decode("utf-8")
        elif project.source_file_path:
            storage = get_storage_service()
            content_bytes = await storage.download_file(project.source_file_path)
            content_str = content_bytes.decode("utf-8")
        else:
            raise ValueError(f"Project {project_id} has no git repository and no storage file")

        ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        rdf_format = _FORMAT_MAP.get(ext, "turtle")

        # Parse RDF and run consistency check in a single subprocess
        # (avoids double-pickling the Graph object across process boundaries)
        loop = asyncio.get_running_loop()
        with ProcessPoolExecutor(max_workers=1) as pool:
            check_result = await loop.run_in_executor(
                pool,
                _parse_and_run_consistency_check,
                content_str,
                rdf_format,
                project_id,
                branch,
            )

        # Cache result in Redis and clear the pending status key
        result_json = check_result.model_dump_json()
        cache_key = f"quality:{project_id}:{branch}"
        if job_id:
            job_key = f"quality_job:{project_id}:{job_id}"
            await redis.set(job_key, result_json, ex=600)
            await redis.delete(f"quality_job_status:{project_id}:{job_id}")
        await redis.set(cache_key, result_json, ex=600)

        logger.info(
            "Consistency check completed for project %s branch %s: %d issues",
            project_id,
            branch,
            len(check_result.issues),
        )

        # Notify completion
        await redis.publish(
            QUALITY_UPDATES_CHANNEL,
            json.dumps(
                {
                    "type": "consistency_complete",
                    "project_id": project_id,
                    "branch": branch,
                    "job_id": job_id,
                    "issues_found": len(check_result.issues),
                }
            ),
        )

        return {
            "job_id": job_id,
            "issues_found": len(check_result.issues),
            "status": "completed",
        }

    except Exception as e:
        logger.exception(
            "Consistency check failed for project %s branch %s: %s",
            project_id,
            branch,
            e,
        )
        if job_id:
            # Write a short-lived failed status so polling clients can surface the error
            await redis.set(
                f"quality_job_status:{project_id}:{job_id}",
                json.dumps({"state": "failed", "error": str(e)}),
                ex=600,
            )
        await redis.publish(
            QUALITY_UPDATES_CHANNEL,
            json.dumps(
                {
                    "type": "consistency_failed",
                    "project_id": project_id,
                    "branch": branch,
                    "job_id": job_id,
                    "error": str(e),
                }
            ),
        )
        raise


async def run_duplicate_detection_task(
    ctx: dict[str, Any],
    project_id: str,
    branch: str = "main",
    threshold: float = 0.85,
    job_id: str | None = None,
) -> dict[str, Any]:
    """
    Background task to detect duplicate entities in a project ontology.

    Uses the PostgreSQL trigram index on indexed_labels for fast fuzzy matching,
    caches the result in Redis, and publishes progress via QUALITY_UPDATES_CHANNEL.
    """
    db: AsyncSession = ctx["db"]
    redis: ArqRedis = ctx["redis"]

    project_uuid = UUID(project_id)

    try:
        # Notify start
        await redis.publish(
            QUALITY_UPDATES_CHANNEL,
            json.dumps(
                {
                    "type": "duplicates_started",
                    "project_id": project_id,
                    "branch": branch,
                    "job_id": job_id,
                }
            ),
        )

        # Run duplicate detection via PostgreSQL trigram similarity
        from ontokit.services.duplicate_detection_service import find_duplicates_sql

        detection_result = await find_duplicates_sql(db, project_uuid, branch, threshold)

        # Cache result in Redis and clear the pending status key
        result_json = detection_result.model_dump_json()
        cache_key = f"duplicates:{project_id}:{branch}"
        if job_id:
            job_key = f"duplicates_job:{project_id}:{job_id}"
            await redis.set(job_key, result_json, ex=600)
            await redis.delete(f"duplicates_job_status:{project_id}:{job_id}")
        await redis.set(cache_key, result_json, ex=600)

        logger.info(
            "Duplicate detection completed for project %s branch %s: %d clusters",
            project_id,
            branch,
            len(detection_result.clusters),
        )

        # Notify completion
        await redis.publish(
            QUALITY_UPDATES_CHANNEL,
            json.dumps(
                {
                    "type": "duplicates_complete",
                    "project_id": project_id,
                    "branch": branch,
                    "job_id": job_id,
                    "clusters_found": len(detection_result.clusters),
                }
            ),
        )

        return {
            "job_id": job_id,
            "clusters_found": len(detection_result.clusters),
            "status": "completed",
        }

    except Exception as e:
        logger.exception(
            "Duplicate detection failed for project %s branch %s: %s",
            project_id,
            branch,
            e,
        )
        if job_id:
            # Write a short-lived failed status so polling clients can surface the error
            await redis.set(
                f"duplicates_job_status:{project_id}:{job_id}",
                json.dumps({"state": "failed", "error": str(e)}),
                ex=600,
            )
        await redis.publish(
            QUALITY_UPDATES_CHANNEL,
            json.dumps(
                {
                    "type": "duplicates_failed",
                    "project_id": project_id,
                    "branch": branch,
                    "job_id": job_id,
                    "error": str(e),
                }
            ),
        )
        raise


async def run_embedding_generation_task(
    ctx: dict[str, Any],
    project_id: str,
    branch: str,
    job_id: str,
) -> dict[str, Any]:
    """Background task to generate embeddings for an entire project."""
    db: AsyncSession = ctx["db"]

    try:
        from ontokit.services.embedding_service import EmbeddingService

        service = EmbeddingService(db)
        ran = await service.embed_project(UUID(project_id), branch, UUID(job_id))
        if not ran:
            return {
                "project_id": project_id,
                "branch": branch,
                "job_id": job_id,
                "status": "skipped",
            }

        logger.info(f"Embedding generation completed for project {project_id} branch {branch}")
        return {"project_id": project_id, "branch": branch, "job_id": job_id, "status": "completed"}

    except BaseException as e:
        # Includes asyncio.CancelledError, which is how arq's job timeout lands.
        logger.exception(f"Embedding generation failed for project {project_id}: {e!r}")
        await _mark_embedding_job_failed(ctx, job_id, e)
        raise


async def _mark_embedding_job_failed(
    ctx: dict[str, Any], job_id: str, error: BaseException
) -> None:
    """Backstop: record failure on a fresh session if the job is still active.

    The task's own session may be mid-query when a timeout cancels it, so the
    service's cleanup can fail. Only a still-active row is updated, so a
    message the service already recorded is kept.
    """
    session_factory = ctx.get("session_factory")
    if session_factory is None:
        return

    from sqlalchemy import update

    from ontokit.models.embedding import EmbeddingJob
    from ontokit.services.embedding_service import (
        ACTIVE_EMBEDDING_JOB_STATUSES,
        embedding_job_timeout_message,
    )

    if isinstance(error, asyncio.CancelledError | TimeoutError):
        message = embedding_job_timeout_message()
    else:
        message = str(error) or type(error).__name__
    session = session_factory()
    try:
        await session.execute(
            update(EmbeddingJob)
            .where(
                EmbeddingJob.id == UUID(job_id),
                EmbeddingJob.status.in_(ACTIVE_EMBEDDING_JOB_STATUSES),
            )
            .values(status="failed", error_message=message, completed_at=datetime.now(UTC))
        )
        await session.commit()
    except Exception:
        logger.exception("Backstop could not mark embedding job %s failed", job_id)
    finally:
        await session.close()


async def run_single_entity_embed_task(
    ctx: dict[str, Any],
    project_id: str,
    branch: str,
    entity_iri: str,
) -> dict[str, Any]:
    """Background task to re-embed a single entity."""
    db: AsyncSession = ctx["db"]

    try:
        from ontokit.services.embedding_service import EmbeddingService

        service = EmbeddingService(db)
        await service.embed_single_entity(UUID(project_id), branch, entity_iri)

        logger.info(f"Re-embedded entity {entity_iri} for project {project_id}")
        return {"project_id": project_id, "entity_iri": entity_iri, "status": "completed"}

    except Exception as e:
        logger.exception(f"Single entity embed failed for {entity_iri}: {e}")
        raise


async def run_batch_entity_embed_task(
    ctx: dict[str, Any],
    project_id: str,
    branch: str,
    entity_iris: list[str],
) -> dict[str, Any]:
    """Background task to re-embed a batch of entities."""
    db: AsyncSession = ctx["db"]

    try:
        from ontokit.services.embedding_service import EmbeddingService

        service = EmbeddingService(db)
        for entity_iri in entity_iris:
            await service.embed_single_entity(UUID(project_id), branch, entity_iri)

        logger.info(f"Re-embedded {len(entity_iris)} entities for project {project_id}")
        return {
            "project_id": project_id,
            "entity_count": len(entity_iris),
            "status": "completed",
        }

    except Exception as e:
        logger.exception(f"Batch entity embed failed for project {project_id}: {e}")
        raise


async def run_translation_label_diff_task(
    ctx: dict[str, Any],
    project_id: str,
    branch: str,
    commit_hash: str,
    actor_id: str,
    role: str,
) -> dict[str, Any]:
    """Discover newly minted labels and enqueue bounded per-language work."""
    return await run_label_diff_job(ctx, project_id, branch, commit_hash, actor_id, role)


async def run_translation_backfill_task(
    ctx: dict[str, Any], project_id: str, branch: str, job_id: str, actor_id: str
) -> dict[str, Any]:
    """Run a durable translation backfill job."""
    return await run_translation_backfill_job(ctx, project_id, branch, job_id, actor_id)


async def run_translation_entity_task(
    ctx: dict[str, Any],
    project_id: str,
    branch: str,
    entity_iri: str,
    predicate: str,
    source_value: str | None,
    source_language: str | None,
    target_language: str | None,
    actor_id: str,
    mode: str,
) -> dict[str, Any]:
    """Run TranslationService and its gated commit stage for one source field."""
    return await run_translation_entity_job(
        ctx,
        project_id,
        branch,
        entity_iri,
        predicate,
        source_value,
        source_language,
        target_language,
        actor_id,
        mode,
    )


GITHUB_SYNC_SYNCED = "synced"
GITHUB_SYNC_ERROR = "error"
GITHUB_SYNC_SKIPPED = "skipped"


async def sync_github_integration(
    db: AsyncSession,
    integration: GitHubIntegration,
    git_service: BareGitRepositoryService,
) -> str:
    """Sync one GitHub integration; shared by the cron sweep and the push-webhook task.

    Returns ``GITHUB_SYNC_SYNCED`` when the sync ran (its own status lands on the
    integration), ``GITHUB_SYNC_ERROR`` for a refusal or failure, and
    ``GITHUB_SYNC_SKIPPED`` when there is nothing to do. Operational failures
    (target refusal, a database error during credential lookup, a sync error)
    are logged with project and branch context and never raised, and the
    session is rolled back so the caller can keep using it. A programming error
    in the credential resolver propagates so it stays visible.
    """
    project_id = integration.project_id
    branch = integration.default_branch or "main"

    # A conflicted integration needs an operator; syncing again cannot help.
    if not integration.sync_enabled or integration.sync_status == "conflict":
        return GITHUB_SYNC_SKIPPED

    # One system-owned identity pushes every mirror (KD6). The per-user PAT
    # remains a deprecated fallback for one release so an in-flight deployment
    # keeps syncing.
    from ontokit.services.mirror_credential import resolve_mirror_credential

    try:
        pat = await resolve_mirror_credential(db, integration)
    except DemoTargetDenied as exc:
        integration.sync_status = "error"
        integration.sync_error = str(exc)
        logger.warning(
            "GitHub mirror target refused for project %s branch %s: %s",
            project_id,
            branch,
            exc,
        )
        try:
            await db.commit()
        except SQLAlchemyError:
            logger.exception(
                "Failed to persist GitHub mirror target refusal for project %s branch %s",
                project_id,
                branch,
            )
            await db.rollback()
        return GITHUB_SYNC_ERROR
    except SQLAlchemyError:
        # No exception text: a driver error can carry connection details.
        # Anything else (a resolver bug) propagates so it stays visible.
        logger.error(
            "GitHub mirror identity lookup failed for project %s branch %s",
            project_id,
            branch,
        )
        await db.rollback()
        return GITHUB_SYNC_ERROR

    if pat is None:
        logger.info(
            "GitHub sync for project %s branch %s skipped: no mirror credential",
            project_id,
            branch,
        )
        return GITHUB_SYNC_SKIPPED

    try:
        sync_result = await sync_github_project(integration, pat, git_service, db)
    except Exception:
        logger.exception("GitHub sync failed for project %s branch %s", project_id, branch)
        await db.rollback()
        return GITHUB_SYNC_ERROR

    if sync_result.get("status") in {"error", "conflict", "diverged"}:
        logger.warning(
            "GitHub sync for project %s branch %s did not complete: %s",
            project_id,
            branch,
            sync_result,
        )
    else:
        logger.info("GitHub sync for project %s branch %s: %s", project_id, branch, sync_result)
    return GITHUB_SYNC_SYNCED


async def sync_github_projects(ctx: dict[str, Any]) -> dict[str, Any]:
    """Periodic task: pull from remote + push local commits for all GitHub-connected projects."""
    db: AsyncSession = ctx["db"]

    try:
        # Get all integrations with sync_enabled=True and sync_status != "conflict"
        result = await db.execute(
            select(GitHubIntegration)
            .options(integration_target_load())
            .where(
                GitHubIntegration.sync_enabled == True,  # noqa: E712
                GitHubIntegration.sync_status != "conflict",
            )
        )
        integrations = result.scalars().all()

        git_service = BareGitRepositoryService()
        synced = 0
        errors = 0

        for integration in integrations:
            outcome = await sync_github_integration(db, integration, git_service)
            if outcome == GITHUB_SYNC_SYNCED:
                synced += 1
            elif outcome == GITHUB_SYNC_ERROR:
                errors += 1

        logger.info(
            f"GitHub sync complete: {synced} synced, {errors} errors, {len(integrations)} total"
        )

        return {
            "total": len(integrations),
            "synced": synced,
            "errors": errors,
        }

    except Exception as e:
        logger.exception(f"GitHub sync cron job failed: {e}")
        raise


async def sync_github_project_task(ctx: dict[str, Any], project_id: str) -> dict[str, Any]:
    """Background task: sync one project with GitHub after a default-branch push webhook.

    Runs the same per-integration logic as the ``sync_github_projects`` cron
    (conflict skip, credential resolution, target refusal persistence,
    outbound-only direction) off the API's event loop.
    """
    db: AsyncSession = ctx["db"]
    pid = UUID(project_id)
    result = await db.execute(
        select(GitHubIntegration)
        .options(integration_target_load())
        .where(GitHubIntegration.project_id == pid)
    )
    integration = result.scalar_one_or_none()
    if integration is None:
        logger.info("GitHub push sync for project %s skipped: no integration", project_id)
        return {"project_id": project_id, "status": GITHUB_SYNC_SKIPPED}

    outcome = await sync_github_integration(db, integration, BareGitRepositoryService())
    return {"project_id": project_id, "status": outcome}


async def sweep_pr_party_prs(ctx: dict[str, Any]) -> dict[str, Any]:
    """Periodic task: reconcile every open CatholicOS PR into ``pr_party_pr``.

    KTD14's sweep-first intake. This is deliberately thin — discovery, the
    call-budget gate, author classification, ``missing_since`` bookkeeping and
    the 90-minute brewing timeout all live in ``pr_party_intake`` so they are
    testable without arq. Per-item failures are contained there; a failure that
    reaches here means the cycle itself could not run.

    ``ctx["redis"]`` is the pool the sweep enqueues U5's brief jobs on.
    """
    if not settings.is_pr_party_enabled():
        return {"status": "disabled", "reason": "pr_party_disabled"}

    db: AsyncSession = ctx["db"]

    try:
        from ontokit.services.pr_party_intake import sweep_open_prs

        result = await sweep_open_prs(db, pool=ctx.get("redis"))
        return result.as_dict()
    except Exception as e:
        logger.exception(f"PR Party sweep cron job failed: {e}")
        raise


async def run_pr_party_credential_rewrap_task(
    ctx: dict[str, Any],
    apply: bool = False,
    confirmation: str | None = None,
) -> dict[str, Any]:
    """Operator-only ARQ seam for an atomic reviewer-credential key rewrap.

    ``apply`` defaults false so an accidentally enqueued task is a dry run.
    The service sanitizes all failures before they reach this boundary; this
    function likewise logs only the ARQ job id, safe error code, row UUIDs, and
    aggregate counts.
    """
    from ontokit.services.pr_party_credentials import (
        CredentialRewrapError,
        rewrap_reviewer_credentials,
    )

    job_id = str(ctx.get("job_id", "unknown"))
    expected_job_id = (
        PR_PARTY_CREDENTIAL_REWRAP_APPLY_JOB_ID
        if apply is True
        else PR_PARTY_CREDENTIAL_REWRAP_DRY_RUN_JOB_ID
    )
    valid_confirmation = (
        confirmation == PR_PARTY_CREDENTIAL_REWRAP_CONFIRMATION
        if apply is True
        else confirmation is None
    )
    if type(apply) is not bool or job_id != expected_job_id or not valid_confirmation:
        logger.error(
            "PR Party rewrap request rejected: job_id=%s error_code=invalid_operator_request",
            job_id,
        )
        raise RuntimeError("credential rewrap failed: invalid_operator_request")

    try:
        receipt = await rewrap_reviewer_credentials(ctx["db"], dry_run=not apply)
    except CredentialRewrapError as exc:
        logger.error(
            "PR Party rewrap failed: job_id=%s error_code=%s",
            job_id,
            exc.code,
        )
        raise RuntimeError(str(exc)) from None

    payload = receipt.as_dict()
    logger.info(
        "PR Party rewrap completed: job_id=%s dry_run=%s scanned=%s verified=%s rewrapped=%s",
        job_id,
        payload["dry_run"],
        payload["credentials_scanned"],
        payload["credentials_verified"],
        payload["credentials_rewrapped"],
    )
    return payload


async def generate_pr_brief(
    ctx: dict[str, Any],
    pr_id: str,
    repo_full_name: str,
    pr_number: int,
    head_sha: str,
) -> dict[str, Any]:
    """Generate the LLM brief for one PR revision (U5).

    Enqueued by name from ``pr_party_intake`` with a revision-scoped job id, so
    webhook redelivery and a concurrent sweep collapse to one job per head SHA.
    Registered with ``max_tries=1``: the brief runs a tool-denied LLM call
    against a fail-closed daily budget, and an automatic retry would either
    re-spend on a call that already failed deterministically or re-attempt one
    the budget just refused. When a brief cannot run, the row is left brewing
    and U4's 90-minute timeout releases the card.

    Everything testable lives in ``pr_party_brief``; this is the arq seam.
    """
    if not settings.is_pr_party_enabled():
        return {"status": "disabled", "reason": "pr_party_disabled"}

    db: AsyncSession = ctx["db"]

    try:
        from ontokit.services.pr_party_brief import generate_brief

        outcome = await generate_brief(
            db,
            pr_id=pr_id,
            repo_full_name=repo_full_name,
            pr_number=pr_number,
            head_sha=head_sha,
            redis=ctx.get("redis"),
        )
        return outcome.as_dict()
    except Exception as e:
        logger.exception(f"PR Party brief job failed for {repo_full_name}#{pr_number}: {e}")
        raise


def _pr_party_sweep_minutes() -> set[int]:
    """Cron minutes for the sweep, derived from ``PR_PARTY_SWEEP_MINUTES``.

    Clamped to 1–60: a zero or negative interval would fire every minute of
    every hour and burn the org's search budget, and anything above 60 has no
    expressible cron form here (use an hourly cron if that is ever wanted).
    """
    interval = max(1, min(60, settings.pr_party_sweep_minutes))
    return {minute for minute in range(60) if minute % interval == 0}


async def run_remote_check_task(
    ctx: dict[str, Any],
    project_id: str,
) -> dict[str, Any]:
    """
    Background task to check a remote GitHub repository for changes.

    Compares the remote file content with the current project ontology
    and records a SyncEvent with the outcome.
    """
    db: AsyncSession = ctx["db"]
    redis: ArqRedis = ctx["redis"]

    project_uuid = UUID(project_id)

    # Imported before the try so they stay bound in the except handler below.
    from ontokit.models.remote_sync import RemoteSyncConfig, SyncEvent

    try:
        from ontokit.services.github_service import get_github_service

        # Get sync config
        config_result = await db.execute(
            select(RemoteSyncConfig).where(RemoteSyncConfig.project_id == project_uuid)
        )
        config = config_result.scalar_one_or_none()

        if not config:
            return {"status": "failed", "error": "Remote sync not configured"}

        # Get project
        project_result = await db.execute(select(Project).where(Project.id == project_uuid))
        project = project_result.scalar_one_or_none()

        if not project:
            return {"status": "failed", "error": "Project not found"}

        # Notify start
        await redis.publish(
            REMOTE_SYNC_UPDATES_CHANNEL,
            json.dumps({"type": "remote_check_started", "project_id": project_id}),
        )

        # Get a GitHub token — try the project's connected user first
        token: str | None = None
        integration_result = await db.execute(
            select(GitHubIntegration).where(GitHubIntegration.project_id == project_uuid)
        )
        integration = integration_result.scalar_one_or_none()

        if integration:
            from ontokit.services.mirror_credential import resolve_mirror_credential

            token = await resolve_mirror_credential(db, integration)

        if not token:
            config.status = "error"
            config.error_message = "No GitHub token available for remote check"
            event = SyncEvent(
                project_id=project_uuid,
                config_id=config.id,
                event_type="error",
                error_message="No GitHub token available",
            )
            db.add(event)
            await db.commit()
            return {"status": "failed", "error": "No GitHub token available"}

        # Fetch remote file content
        github_service = get_github_service()
        remote_content = await github_service.get_file_content(
            token=token,
            owner=config.repo_owner,
            repo=config.repo_name,
            path=config.file_path,
            ref=config.branch,
        )

        # Load current project ontology content for comparison
        storage = get_storage_service()
        current_content: bytes | None = None
        if project.source_file_path:
            try:
                # Strip bucket prefix if present
                parts = project.source_file_path.split("/", 1)
                if len(parts) == 2 and parts[0] == storage.bucket:
                    object_name = parts[1]
                else:
                    object_name = project.source_file_path
                current_content = await storage.download_file(object_name)
            except Exception:
                logger.warning(f"Could not load current ontology for project {project_id}")

        # Compare contents
        has_changes = current_content is None or remote_content != current_content

        if has_changes:
            event_type = "update_found"
            config.status = "update_available"
            changes_summary = "Remote file differs from local ontology"
        else:
            event_type = "check_no_changes"
            config.status = "up_to_date"
            changes_summary = None

        config.last_check_at = datetime.now(UTC)
        config.error_message = None

        event = SyncEvent(
            project_id=project_uuid,
            config_id=config.id,
            event_type=event_type,
            changes_summary=changes_summary,
        )
        db.add(event)
        await db.commit()

        logger.info(
            f"Remote check for project {project_id}: "
            f"{'changes found' if has_changes else 'up to date'}"
        )

        # Notify completion
        await redis.publish(
            REMOTE_SYNC_UPDATES_CHANNEL,
            json.dumps(
                {
                    "type": "remote_check_complete",
                    "project_id": project_id,
                    "has_changes": has_changes,
                }
            ),
        )

        return {
            "project_id": project_id,
            "status": "completed",
            "has_changes": has_changes,
            "event_type": event_type,
        }

    except Exception as e:
        logger.exception(f"Remote check failed for project {project_id}: {e}")

        # Record error event
        try:
            err_result = await db.execute(
                select(RemoteSyncConfig).where(RemoteSyncConfig.project_id == project_uuid)
            )
            config = err_result.scalar_one_or_none()
            if config:
                config.status = "error"
                config.error_message = str(e)
                event = SyncEvent(
                    project_id=project_uuid,
                    config_id=config.id,
                    event_type="error",
                    error_message=str(e),
                )
                db.add(event)
                await db.commit()
        except Exception:
            logger.exception("Failed to record remote check error event")

        # Notify failure
        await redis.publish(
            REMOTE_SYNC_UPDATES_CHANNEL,
            json.dumps(
                {
                    "type": "remote_check_failed",
                    "project_id": project_id,
                    "error": str(e),
                }
            ),
        )

        raise


async def purge_demo_generations(ctx: dict[str, Any]) -> dict[str, Any]:
    """Run retention with a dedicated session and a separate connection per lease."""

    @asynccontextmanager
    async def lease() -> AsyncIterator[None]:
        async with ctx["engine"].connect() as connection, demo_generation_attempt_lease(connection):
            yield

    async with ctx["session_factory"]() as db:
        summary = await DemoRetentionService(db, lease_factory=lease).apply()
    result = asdict(summary)
    logger.info("demo_retention %s", json.dumps(result, default=str, sort_keys=True))
    return result


# One chain of continuation jobs reconciles at most this many batches (2000
# commits at the default batch size) before yielding to the next trigger.
RECONCILE_CHANGE_HISTORY_MAX_JOBS = 40


async def reconcile_change_history_task(
    ctx: dict[str, Any], project_id: str, branch: str
) -> ReconciliationResult:
    """Run a batch, retaining the deduplicated job ID for continuation."""
    async with ctx["session_factory"]() as db:
        result = await ChangeHistoryReconciler(db, BareGitRepositoryService()).reconcile_branch(
            UUID(project_id), branch
        )
    if result["more"]:
        if ctx.get("job_try", 1) >= RECONCILE_CHANGE_HISTORY_MAX_JOBS:
            # The watermark keeps the rest for the next landing or nightly sweep,
            # so one push of many commits cannot hold the worker indefinitely.
            logger.info(
                "Change history for project %s branch %s paused after %d jobs; "
                "the remaining commits resume on the next landing or sweep",
                project_id,
                branch,
                RECONCILE_CHANGE_HISTORY_MAX_JOBS,
            )
            return result
        # ARQ cannot enqueue an ID that is already running. Retry requeues
        # the same job after the transaction and its lock have been released.
        raise Retry(defer=1)
    return result


async def sweep_change_history(ctx: dict[str, Any]) -> None:
    """Queue every recorded branch of each project for periodic catch-up."""
    async with ctx["session_factory"]() as db:
        project_ids = list(await db.scalars(select(Project.id)))
    git = BareGitRepositoryService()
    for project_id in project_ids:
        try:
            if not git.repository_exists(project_id):
                continue
            branches = history_branches(git.get_repository(project_id).repo)
        except (OSError, ValueError, pygit2.GitError):
            logger.warning(
                "Could not resolve repository for history sweep of project %s", project_id
            )
            continue
        for branch in branches:
            await enqueue_change_history(project_id, branch, pool=ctx["redis"], git=git)


async def purge_generated_entity_ledger(ctx: dict[str, Any]) -> int:
    """Expire old generation and statement proposals in one transaction."""
    async with ctx["session_factory"]() as db:
        days = settings.llm_generated_entity_retention_days
        purged = await AIOriginService(db).purge_older_than(days)
        purged += await StatementOriginService(db).purge_older_than(days)
        await db.commit()
    return purged


async def startup(ctx: dict[str, Any]) -> None:
    """Initialize worker context on startup."""
    logger.info("Starting ARQ worker...")

    # Create database engine and session factory
    engine = create_async_engine(
        str(settings.database_url),
        echo=settings.debug,
        hide_parameters=True,
        pool_pre_ping=True,
    )
    session_factory = async_sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    # Store in context
    ctx["engine"] = engine
    ctx["session_factory"] = session_factory

    # PR Party ready notifications (U9, R22). The sweep's brewing timeout and the
    # brief worker both fire the intake hook seam from *this* process, so the
    # notifier has to be attached here as well as in the API lifespan — the two
    # processes share no imports. register_ready_hook() is idempotent.
    if settings.is_pr_party_enabled():
        from ontokit.services.pr_party_notifications import register_ready_hook

        register_ready_hook()

    logger.info("ARQ worker started successfully")


async def shutdown(ctx: dict[str, Any]) -> None:
    """Cleanup worker context on shutdown."""
    logger.info("Shutting down ARQ worker...")

    # Close database engine
    engine = ctx.get("engine")
    if engine:
        await engine.dispose()

    logger.info("ARQ worker shut down successfully")


async def on_job_start(ctx: dict[str, Any]) -> None:
    """Called before each job starts. Creates a new database session."""
    session_factory = ctx["session_factory"]
    ctx["db"] = session_factory()


async def on_job_end(ctx: dict[str, Any]) -> None:
    """Called after each job ends. Closes the database session."""
    db = ctx.get("db")
    if db:
        await db.close()


class WorkerSettings:
    """ARQ worker settings."""

    functions = [
        func(purge_demo_generations, timeout=settings.demo_retention_run_budget_seconds + 300),
        func(
            reconcile_change_history_task,
            keep_result=0,
            max_tries=RECONCILE_CHANGE_HISTORY_MAX_JOBS,
        ),
        run_ontology_index_task,
        run_lint_task,
        func(run_consistency_check_task, timeout=900),  # 15 min for large ontologies
        func(run_duplicate_detection_task, timeout=900),  # 15 min for large ontologies
        check_normalization_status_task,
        run_normalization_task,
        check_all_projects_normalization,
        sync_github_projects,
        # Push-webhook sync: one queued-or-running job per project (fixed job
        # id), no stored result so the id frees on completion, no arq retry
        # (the 5-minute cron is the retry).
        func(sync_github_project_task, keep_result=0, max_tries=1),
        auto_submit_stale_suggestions,
        auto_accept_suggestions,
        # Own timeout: a local CPU embed of a large ontology runs for well over
        # the 300 s worker default.
        func(
            run_embedding_generation_task,
            timeout=settings.embedding_job_timeout_seconds,
            # No arq retry: a re-run after shutdown would repeat a job its
            # handlers already marked failed. Users re-trigger generation.
            max_tries=1,
        ),
        run_single_entity_embed_task,
        run_batch_entity_embed_task,
        run_translation_label_diff_task,
        run_translation_backfill_task,
        func(run_translation_entity_task, max_tries=TRANSLATION_ENTITY_MAX_TRIES),
        run_remote_check_task,
        # KTD14: bounded under both the 300s worker default and the 5-minute
        # cadence, so a wedged sweep cannot overlap the next one.
        func(sweep_pr_party_prs, timeout=settings.pr_party_sweep_timeout_seconds),
        # Explicit operator task: no cron/API caller and no automatic retry.
        # A fixed enqueue job id prevents overlapping runs (see the script).
        func(run_pr_party_credential_rewrap_task, max_tries=1),
        # U5: one brief per PR revision. max_tries=1 — see the docstring; the
        # brewing timeout is the retry mechanism, not arq.
        func(
            generate_pr_brief,
            timeout=settings.pr_party_brief_timeout_seconds,
            max_tries=1,
        ),
    ]
    redis_settings = get_redis_settings()

    on_startup = startup
    on_shutdown = shutdown
    on_job_start = on_job_start
    on_job_end = on_job_end

    # Cron jobs
    cron_jobs = [
        cron(sweep_change_history, hour=3, minute=0),
        cron(purge_generated_entity_ledger, hour=5, minute=0),
        # After the 03:17 host refresh; the service leases one generation at a time.
        cron(
            purge_demo_generations,
            hour=4,
            minute=30,
            timeout=settings.demo_retention_run_budget_seconds + 300,
        ),
        # Normalization check every hour
        cron(check_all_projects_normalization, hour=None, minute=0),
        # GitHub sync every 5 minutes
        cron(
            sync_github_projects,
            hour=None,
            minute={0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55},
        ),
        # Auto-submit stale suggestion sessions every 10 minutes
        cron(
            auto_submit_stale_suggestions,
            hour=None,
            minute={5, 15, 25, 35, 45, 55},
        ),
        # Auto-accept ripe trusted suggestions every 15 minutes. The quiet
        # period is measured in days, so finer granularity buys nothing.
        cron(
            auto_accept_suggestions,
            hour=None,
            minute={0, 15, 30, 45},
        ),
        # PR Party reconciliation sweep (KTD14). Registered only where the
        # reviewer registry is configured: on a deployment with no reviewers
        # there is no queue for the results to land in, and sweeping anyway
        # would spend the org's GitHub search budget on nothing.
        *(
            [
                cron(
                    sweep_pr_party_prs,
                    hour=None,
                    minute=_pr_party_sweep_minutes(),
                    timeout=settings.pr_party_sweep_timeout_seconds,
                )
            ]
            if settings.is_pr_party_enabled()
            else []
        ),
    ]

    # Job settings
    max_jobs = 10
    job_timeout = 300  # 5 minutes
    keep_result = 3600  # 1 hour
    poll_delay = 0.5

    # Queue name
    queue_name = "arq:queue"


assert run_pr_party_credential_rewrap_task.__name__ == PR_PARTY_CREDENTIAL_REWRAP_TASK
assert sync_github_project_task.__name__ == GITHUB_PROJECT_SYNC_TASK
