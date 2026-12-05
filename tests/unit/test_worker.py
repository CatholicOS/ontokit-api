"""Tests for ARQ worker background task functions."""

from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from sqlalchemy import TextClause
from sqlalchemy.exc import SQLAlchemyError

from ontokit.core.constants import (
    PR_PARTY_CREDENTIAL_REWRAP_APPLY_JOB_ID,
    PR_PARTY_CREDENTIAL_REWRAP_CONFIRMATION,
    PR_PARTY_CREDENTIAL_REWRAP_DRY_RUN_JOB_ID,
)
from ontokit.models.project import Project
from ontokit.models.pull_request import GitHubIntegration
from ontokit.services.demo_retention import RetentionSummary
from ontokit.services.demo_target_authorizer import DemoTargetDenied
from ontokit.services.pr_party_credentials import (
    CredentialRewrapError,
    CredentialRewrapErrorCode,
)
from ontokit.worker import (
    WorkerSettings,
    auto_submit_stale_suggestions,
    check_all_projects_normalization,
    check_normalization_status_task,
    on_job_end,
    on_job_start,
    purge_demo_generations,
    run_batch_entity_embed_task,
    run_embedding_generation_task,
    run_lint_task,
    run_normalization_task,
    run_ontology_index_task,
    run_pr_party_credential_rewrap_task,
    run_remote_check_task,
    run_single_entity_embed_task,
    shutdown,
    startup,
    sync_github_projects,
)


def test_demo_retention_cron_is_daily_at_0430() -> None:
    jobs = [job for job in WorkerSettings.cron_jobs if job.coroutine is purge_demo_generations]
    assert len(jobs) == 1
    job = jobs[0]
    assert job.hour == 4 and job.minute == 30
    assert job.month is None and job.day is None and job.weekday is None
    assert job.timeout_s > 600


@pytest.mark.asyncio
async def test_demo_retention_worker_owns_session_and_per_generation_lease(caplog) -> None:
    engine = MagicMock()
    connection = object()
    engine.connect.return_value.__aenter__ = AsyncMock(return_value=connection)
    session_factory = MagicMock()
    db = object()
    session_factory.return_value.__aenter__ = AsyncMock(return_value=db)
    lease_entries = []

    @asynccontextmanager
    async def lease(actual_connection):
        assert actual_connection is connection
        lease_entries.append("enter")
        try:
            yield
        finally:
            lease_entries.append("exit")

    def service(actual_db, *, lease_factory):
        assert actual_db is db

        async def apply():
            for _ in range(2):
                async with lease_factory():
                    pass
            return RetentionSummary(retained=[], purged=["a" * 64], yielded=["b" * 64])

        return Mock(apply=apply)

    with (
        patch("ontokit.worker.DemoRetentionService", side_effect=service),
        patch("ontokit.worker.demo_generation_attempt_lease", lease),
        caplog.at_level("INFO", logger="ontokit.worker"),
    ):
        result = await purge_demo_generations(
            {"engine": engine, "session_factory": session_factory, "db": object()}
        )
    assert lease_entries == ["enter", "exit", "enter", "exit"]
    assert engine.connect.call_count == 2
    assert engine.connect.return_value.__aexit__.await_count == 2
    session_factory.return_value.__aexit__.assert_awaited_once()
    records = [r.message for r in caplog.records if r.message.startswith("demo_retention ")]
    assert len(records) == 1
    assert json.loads(records[0].removeprefix("demo_retention ")) == result


@pytest.fixture
def mock_ctx(mock_db_session: AsyncMock, mock_redis: AsyncMock) -> dict[str, Any]:
    """Create a minimal ARQ context dict with mock db and redis."""
    return {"db": mock_db_session, "redis": mock_redis}


@pytest.fixture
def project_id() -> str:
    """A stable project UUID string for tests."""
    return str(uuid.UUID("12345678-1234-5678-1234-567812345678"))


@pytest.mark.asyncio
async def test_pr_party_credential_rewrap_task_returns_safe_receipt(
    mock_ctx: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The ARQ seam returns the service receipt without credential material."""
    receipt = MagicMock()
    receipt.as_dict.return_value = {
        "status": "completed",
        "dry_run": True,
        "credentials_scanned": 1,
        "credentials_verified": 1,
        "credentials_rewrapped": 0,
        "credential_ids": ["aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"],
    }

    mock_ctx["job_id"] = PR_PARTY_CREDENTIAL_REWRAP_DRY_RUN_JOB_ID
    with (
        patch(
            "ontokit.services.pr_party_credentials.rewrap_reviewer_credentials",
            AsyncMock(return_value=receipt),
        ) as rewrap,
        caplog.at_level("INFO", logger="ontokit.worker"),
    ):
        result = await run_pr_party_credential_rewrap_task(mock_ctx, apply=False)

    rewrap.assert_awaited_once_with(mock_ctx["db"], dry_run=True)
    assert result == receipt.as_dict.return_value
    assert "token" not in repr(result).lower()
    assert "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("apply", "confirmation", "job_id"),
    [
        ("false", None, PR_PARTY_CREDENTIAL_REWRAP_DRY_RUN_JOB_ID),
        (True, None, PR_PARTY_CREDENTIAL_REWRAP_APPLY_JOB_ID),
        (True, "wrong", PR_PARTY_CREDENTIAL_REWRAP_APPLY_JOB_ID),
        (True, PR_PARTY_CREDENTIAL_REWRAP_CONFIRMATION, "unexpected-job"),
        (False, PR_PARTY_CREDENTIAL_REWRAP_CONFIRMATION, PR_PARTY_CREDENTIAL_REWRAP_DRY_RUN_JOB_ID),
    ],
)
async def test_pr_party_credential_rewrap_task_rejects_invalid_operator_request(
    mock_ctx: dict[str, Any],
    apply: Any,
    confirmation: str | None,
    job_id: str,
) -> None:
    mock_ctx["job_id"] = job_id

    with (
        patch(
            "ontokit.services.pr_party_credentials.rewrap_reviewer_credentials",
            AsyncMock(),
        ) as rewrap,
        pytest.raises(RuntimeError, match="invalid_operator_request"),
    ):
        await run_pr_party_credential_rewrap_task(
            mock_ctx,
            apply=apply,
            confirmation=confirmation,
        )

    rewrap.assert_not_awaited()


@pytest.mark.asyncio
async def test_pr_party_credential_rewrap_task_accepts_confirmed_apply(
    mock_ctx: dict[str, Any],
) -> None:
    receipt = MagicMock()
    receipt.as_dict.return_value = {
        "status": "completed",
        "dry_run": False,
        "credentials_scanned": 0,
        "credentials_verified": 0,
        "credentials_rewrapped": 0,
        "credential_ids": [],
    }
    mock_ctx["job_id"] = PR_PARTY_CREDENTIAL_REWRAP_APPLY_JOB_ID

    with patch(
        "ontokit.services.pr_party_credentials.rewrap_reviewer_credentials",
        AsyncMock(return_value=receipt),
    ) as rewrap:
        result = await run_pr_party_credential_rewrap_task(
            mock_ctx,
            apply=True,
            confirmation=PR_PARTY_CREDENTIAL_REWRAP_CONFIRMATION,
        )

    rewrap.assert_awaited_once_with(mock_ctx["db"], dry_run=False)
    assert result == receipt.as_dict.return_value


@pytest.mark.asyncio
async def test_pr_party_credential_rewrap_task_sanitizes_service_failure(
    mock_ctx: dict[str, Any],
) -> None:
    mock_ctx["job_id"] = PR_PARTY_CREDENTIAL_REWRAP_DRY_RUN_JOB_ID
    failure = CredentialRewrapError(CredentialRewrapErrorCode.transaction_failed)

    with (
        patch(
            "ontokit.services.pr_party_credentials.rewrap_reviewer_credentials",
            AsyncMock(side_effect=failure),
        ),
        pytest.raises(RuntimeError, match="transaction_failed") as caught,
    ):
        await run_pr_party_credential_rewrap_task(mock_ctx, apply=False)

    assert caught.value.__cause__ is None
    assert "token" not in str(caught.value).lower()


def test_pr_party_credential_rewrap_task_is_registered_without_retries() -> None:
    registered = {
        getattr(item, "name", getattr(item, "__name__", "")): item
        for item in WorkerSettings.functions
    }

    entry = registered[run_pr_party_credential_rewrap_task.__qualname__]
    assert entry.max_tries == 1


# ---------------------------------------------------------------------------
# run_ontology_index_task
# ---------------------------------------------------------------------------


class TestRunOntologyIndexTask:
    """Tests for the run_ontology_index_task background function."""

    @pytest.mark.asyncio
    async def test_project_not_found_raises(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """Raises ValueError when the project does not exist in the DB."""
        mock_result = Mock()
        mock_result.scalar_one_or_none.return_value = None
        mock_ctx["db"].execute.return_value = mock_result

        with pytest.raises(ValueError, match="not found"):
            await run_ontology_index_task(mock_ctx, project_id)

    @pytest.mark.asyncio
    async def test_project_no_source_file_raises(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """Raises ValueError when the project has no source_file_path and no integration."""
        project = Mock()
        project.source_file_path = None
        project.github_integration = None
        mock_result = Mock()
        mock_result.scalar_one_or_none.return_value = project
        mock_ctx["db"].execute.return_value = mock_result

        with pytest.raises(ValueError, match="has no ontology file"):
            await run_ontology_index_task(mock_ctx, project_id)

    @pytest.mark.asyncio
    async def test_successful_index_returns_completed(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """Successful indexing returns status=completed with entity_count."""
        project = Mock()
        project.source_file_path = "ontokit/test.ttl"
        project.git_ontology_path = "test.ttl"
        mock_result = Mock()
        mock_result.scalar_one_or_none.return_value = project
        mock_ctx["db"].execute.return_value = mock_result

        mock_graph = Mock()
        mock_repo = Mock()
        mock_repo.get_branch_commit_hash.return_value = "abc123"

        with (
            patch("ontokit.worker.get_storage_service"),
            patch("ontokit.worker.get_ontology_service") as mock_onto_svc,
            patch("ontokit.worker.BareGitRepositoryService") as mock_git_cls,
            patch("ontokit.services.ontology_index.OntologyIndexService") as mock_idx_cls,
        ):
            mock_git_svc = mock_git_cls.return_value
            mock_git_svc.repository_exists.return_value = True
            mock_git_svc.get_repository.return_value = mock_repo

            onto_svc = mock_onto_svc.return_value
            onto_svc.load_from_git = AsyncMock(return_value=mock_graph)

            idx_svc = mock_idx_cls.return_value
            idx_svc.full_reindex = AsyncMock(return_value=42)

            result = await run_ontology_index_task(mock_ctx, project_id, "main")

        assert result["status"] == "completed"
        assert result["entity_count"] == 42
        assert result["commit_hash"] == "abc123"

    @pytest.mark.asyncio
    async def test_index_publishes_start_and_complete(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """Redis publish is called for both start and complete notifications."""
        project = Mock()
        project.source_file_path = "ontokit/test.ttl"
        project.git_ontology_path = "test.ttl"
        mock_result = Mock()
        mock_result.scalar_one_or_none.return_value = project
        mock_ctx["db"].execute.return_value = mock_result

        with (
            patch("ontokit.worker.get_storage_service"),
            patch("ontokit.worker.get_ontology_service") as mock_onto_svc,
            patch("ontokit.worker.BareGitRepositoryService") as mock_git_cls,
            patch("ontokit.services.ontology_index.OntologyIndexService") as mock_idx_cls,
        ):
            mock_git_svc = mock_git_cls.return_value
            mock_git_svc.repository_exists.return_value = True
            mock_git_svc.get_repository.return_value = Mock(
                get_branch_commit_hash=Mock(return_value="abc")
            )
            mock_onto_svc.return_value.load_from_git = AsyncMock(return_value=Mock())
            mock_idx_cls.return_value.full_reindex = AsyncMock(return_value=5)

            await run_ontology_index_task(mock_ctx, project_id)

        # At least 2 publish calls: start + complete
        assert mock_ctx["redis"].publish.await_count >= 2

    @pytest.mark.asyncio
    async def test_index_uses_storage_fallback(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """When git repo does not exist, falls back to storage loading."""
        project = Mock()
        project.source_file_path = "ontokit/test.ttl"
        project.git_ontology_path = None
        mock_result = Mock()
        mock_result.scalar_one_or_none.return_value = project
        mock_ctx["db"].execute.return_value = mock_result

        with (
            patch("ontokit.worker.get_storage_service"),
            patch("ontokit.worker.get_ontology_service") as mock_onto_svc,
            patch("ontokit.worker.BareGitRepositoryService") as mock_git_cls,
            patch("ontokit.services.ontology_index.OntologyIndexService") as mock_idx_cls,
        ):
            mock_git_svc = mock_git_cls.return_value
            mock_git_svc.repository_exists.return_value = False

            onto_svc = mock_onto_svc.return_value
            onto_svc.load_from_storage = AsyncMock(return_value=Mock())
            mock_idx_cls.return_value.full_reindex = AsyncMock(return_value=10)

            result = await run_ontology_index_task(mock_ctx, project_id)

        assert result["commit_hash"] == "storage"
        onto_svc.load_from_storage.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_index_failure_publishes_error(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """On failure, publishes an index_failed message and re-raises."""
        project = Mock()
        project.source_file_path = "ontokit/test.ttl"
        project.git_ontology_path = "test.ttl"
        mock_result = Mock()
        mock_result.scalar_one_or_none.return_value = project
        mock_ctx["db"].execute.return_value = mock_result

        with (
            patch("ontokit.worker.get_storage_service"),
            patch("ontokit.worker.get_ontology_service") as mock_onto_svc,
            patch("ontokit.worker.BareGitRepositoryService") as mock_git_cls,
        ):
            mock_git_svc = mock_git_cls.return_value
            mock_git_svc.repository_exists.return_value = True
            mock_onto_svc.return_value.load_from_git = AsyncMock(
                side_effect=RuntimeError("parse error")
            )

            with pytest.raises(RuntimeError, match="parse error"):
                await run_ontology_index_task(mock_ctx, project_id)

        # Should have published start + failure
        assert mock_ctx["redis"].publish.await_count >= 2


# ---------------------------------------------------------------------------
# run_lint_task
# ---------------------------------------------------------------------------


class TestRunLintTask:
    """Tests for the run_lint_task background function."""

    @pytest.mark.asyncio
    async def test_lint_project_not_found_raises(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """Raises ValueError when the project does not exist."""
        mock_result = Mock()
        mock_result.scalar_one_or_none.return_value = None
        mock_ctx["db"].execute.return_value = mock_result

        with pytest.raises(ValueError, match="not found"):
            await run_lint_task(mock_ctx, project_id)

    @pytest.mark.asyncio
    async def test_lint_no_source_file_raises(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """Raises ValueError when the project has no source_file_path and no git integration."""
        project = Mock()
        project.source_file_path = None
        project.github_integration = None
        mock_result = Mock()
        mock_result.scalar_one_or_none.return_value = project
        mock_ctx["db"].execute.return_value = mock_result

        with pytest.raises(ValueError, match="has no ontology file"):
            await run_lint_task(mock_ctx, project_id)

    @pytest.mark.asyncio
    async def test_lint_success_returns_completed(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """Successful lint returns status=completed with issues count."""
        project = Mock()
        project.source_file_path = "ontokit/test.ttl"

        # First call returns project, subsequent calls are for the LintRun
        mock_result = Mock()
        mock_result.scalar_one_or_none.return_value = project
        mock_ctx["db"].execute.return_value = mock_result

        mock_run = MagicMock()
        mock_run.id = uuid.uuid4()
        mock_run.status = None
        mock_run.completed_at = None
        mock_run.issues_found = None

        mock_lint_result = Mock()
        mock_lint_result.issue_type = "warning"
        mock_lint_result.rule_id = "R001"
        mock_lint_result.message = "test issue"
        mock_lint_result.subject_iri = "http://example.org/A"
        mock_lint_result.details = None

        with (
            patch("ontokit.worker.get_storage_service"),
            patch("ontokit.worker.get_ontology_service") as mock_onto_svc,
            patch("ontokit.worker.get_linter") as mock_get_linter,
            patch("ontokit.worker.LintRun", return_value=mock_run),
            patch("ontokit.worker.LintIssue"),
        ):
            onto_svc = mock_onto_svc.return_value
            onto_svc.load_from_storage = AsyncMock(return_value=Mock())
            linter = mock_get_linter.return_value
            linter.lint = AsyncMock(return_value=[mock_lint_result])

            result = await run_lint_task(mock_ctx, project_id)

        assert result["status"] == "completed"
        assert result["issues_found"] == 1

    @pytest.mark.asyncio
    async def test_lint_publishes_notifications(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """Lint task publishes start and complete events to Redis."""
        project = Mock()
        project.source_file_path = "ontokit/test.ttl"
        mock_result = Mock()
        mock_result.scalar_one_or_none.return_value = project
        mock_ctx["db"].execute.return_value = mock_result

        mock_run = MagicMock()
        mock_run.id = uuid.uuid4()

        with (
            patch("ontokit.worker.get_storage_service"),
            patch("ontokit.worker.get_ontology_service") as mock_onto_svc,
            patch("ontokit.worker.get_linter") as mock_get_linter,
            patch("ontokit.worker.LintRun", return_value=mock_run),
        ):
            mock_onto_svc.return_value.load_from_storage = AsyncMock(return_value=Mock())
            mock_get_linter.return_value.lint = AsyncMock(return_value=[])

            await run_lint_task(mock_ctx, project_id)

        assert mock_ctx["redis"].publish.await_count >= 2

    @pytest.mark.asyncio
    async def test_lint_falls_back_when_config_table_missing(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """If project_lint_configs table is absent (migration not run, pgcode
        42P01), the worker logs, rolls back, and falls back to all rules."""
        from sqlalchemy.exc import ProgrammingError

        project = Mock()
        project.source_file_path = "ontokit/test.ttl"

        project_result = Mock()
        project_result.scalar_one_or_none.return_value = project

        # asyncpg's UndefinedTableError carries pgcode "42P01" on .pgcode;
        # SQLAlchemy exposes that via ProgrammingError.orig.
        orig = Mock()
        orig.pgcode = "42P01"
        # First execute() returns the project; second (lint config lookup) raises.
        mock_ctx["db"].execute.side_effect = [
            project_result,
            ProgrammingError("relation does not exist", None, orig),
        ]

        mock_run = MagicMock()
        mock_run.id = uuid.uuid4()

        with (
            patch("ontokit.worker.get_storage_service"),
            patch("ontokit.worker.get_ontology_service") as mock_onto_svc,
            patch("ontokit.worker.get_linter") as mock_get_linter,
            patch("ontokit.worker.LintRun", return_value=mock_run),
        ):
            mock_onto_svc.return_value.load_from_storage = AsyncMock(return_value=Mock())
            mock_get_linter.return_value.lint = AsyncMock(return_value=[])

            result = await run_lint_task(mock_ctx, project_id)

        assert result["status"] == "completed"
        # The session must be rolled back to clear the failed transaction.
        mock_ctx["db"].rollback.assert_awaited()
        # Linter must be constructed with enabled_rules=None (= all rules).
        mock_get_linter.assert_called_with(enabled_rules=None)

    @pytest.mark.asyncio
    async def test_lint_propagates_non_undefined_table_programming_error(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """A ProgrammingError that is *not* undefined_table (42P01) — e.g. a
        syntax error or missing column — must propagate, not be swallowed."""
        from sqlalchemy.exc import ProgrammingError

        project = Mock()
        project.source_file_path = "ontokit/test.ttl"

        project_result = Mock()
        project_result.scalar_one_or_none.return_value = project

        # 42703 = undefined_column. Should NOT be treated as missing-table.
        orig = Mock()
        orig.pgcode = "42703"
        mock_ctx["db"].execute.side_effect = [
            project_result,
            ProgrammingError("column does not exist", None, orig),
        ]

        mock_run = MagicMock()
        mock_run.id = uuid.uuid4()

        with (
            patch("ontokit.worker.get_storage_service"),
            patch("ontokit.worker.get_ontology_service") as mock_onto_svc,
            patch("ontokit.worker.LintRun", return_value=mock_run),
        ):
            mock_onto_svc.return_value.load_from_storage = AsyncMock(return_value=Mock())

            with pytest.raises(ProgrammingError):
                await run_lint_task(mock_ctx, project_id)


# ---------------------------------------------------------------------------
# Lifecycle hooks
# ---------------------------------------------------------------------------


class TestStartupShutdown:
    """Tests for worker startup and shutdown hooks."""

    @pytest.mark.asyncio
    async def test_startup_creates_engine_and_factory(self) -> None:
        """startup populates ctx with engine and session_factory."""
        ctx: dict[str, Any] = {}
        with patch("ontokit.worker.create_async_engine") as mock_engine_fn:
            mock_engine = Mock()
            mock_engine_fn.return_value = mock_engine

            with patch("ontokit.worker.async_sessionmaker") as mock_factory_fn:
                mock_factory = Mock()
                mock_factory_fn.return_value = mock_factory

                await startup(ctx)

        assert ctx["engine"] is mock_engine
        assert ctx["session_factory"] is mock_factory
        assert mock_engine_fn.call_args.kwargs["hide_parameters"] is True

    @pytest.mark.asyncio
    async def test_shutdown_disposes_engine(self) -> None:
        """shutdown calls engine.dispose()."""
        mock_engine = AsyncMock()
        ctx: dict[str, Any] = {"engine": mock_engine}
        await shutdown(ctx)
        mock_engine.dispose.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_shutdown_without_engine(self) -> None:
        """shutdown is a no-op when engine is missing from ctx."""
        ctx: dict[str, Any] = {}
        await shutdown(ctx)  # should not raise


class TestJobLifecycle:
    """Tests for on_job_start and on_job_end hooks."""

    @pytest.mark.asyncio
    async def test_on_job_start_creates_session(self) -> None:
        """on_job_start creates a db session from the factory."""
        mock_session = Mock()
        mock_factory = Mock(return_value=mock_session)
        ctx: dict[str, Any] = {"session_factory": mock_factory}

        await on_job_start(ctx)

        assert ctx["db"] is mock_session
        mock_factory.assert_called_once()

    @pytest.mark.asyncio
    async def test_on_job_end_closes_session(self) -> None:
        """on_job_end closes the db session."""
        mock_session = AsyncMock()
        ctx: dict[str, Any] = {"db": mock_session}

        await on_job_end(ctx)

        mock_session.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_on_job_end_without_session(self) -> None:
        """on_job_end is a no-op when db is missing from ctx."""
        ctx: dict[str, Any] = {}
        await on_job_end(ctx)  # should not raise


# ---------------------------------------------------------------------------
# run_normalization_task
# ---------------------------------------------------------------------------


class TestRunNormalizationTask:
    """Tests for the run_normalization_task background function."""

    @pytest.mark.asyncio
    async def test_normalization_success(self, mock_ctx: dict[str, Any], project_id: str) -> None:
        """Successful normalization returns status=completed."""
        project = Mock()
        project.source_file_path = "ontokit/test.ttl"
        mock_result = Mock()
        mock_result.scalar_one_or_none.return_value = project
        mock_ctx["db"].execute.return_value = mock_result

        mock_run = MagicMock()
        mock_run.id = uuid.uuid4()
        mock_run.commit_hash = "abc123"

        with (
            patch("ontokit.worker.get_storage_service"),
            patch("ontokit.worker.NormalizationService") as mock_norm_cls,
        ):
            norm_svc = mock_norm_cls.return_value
            norm_svc.run_normalization = AsyncMock(
                return_value=(mock_run, b"original", b"normalized")
            )

            result = await run_normalization_task(
                mock_ctx, project_id, user_id="user-1", user_name="Test", user_email="t@t.com"
            )

        assert result["status"] == "completed"
        assert result["run_id"] == str(mock_run.id)

    @pytest.mark.asyncio
    async def test_normalization_project_not_found(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """Returns status=failed when project not found."""
        mock_result = Mock()
        mock_result.scalar_one_or_none.return_value = None
        mock_ctx["db"].execute.return_value = mock_result

        result = await run_normalization_task(mock_ctx, project_id)

        assert result["status"] == "failed"
        assert "not found" in result["error"]


# ---------------------------------------------------------------------------
# check_normalization_status_task
# ---------------------------------------------------------------------------


class TestCheckNormalizationStatusTask:
    """Tests for the check_normalization_status_task background function."""

    @pytest.mark.asyncio
    async def test_check_normalization_success(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """Returns needs_normalization status when check succeeds."""
        project = Mock()
        project.source_file_path = "ontokit/test.ttl"
        mock_result = Mock()
        mock_result.scalar_one_or_none.return_value = project
        mock_ctx["db"].execute.return_value = mock_result

        with (
            patch("ontokit.worker.get_storage_service"),
            patch("ontokit.worker.NormalizationService") as mock_norm_cls,
        ):
            norm_svc = mock_norm_cls.return_value
            norm_svc.check_normalization_status = AsyncMock(
                return_value={"needs_normalization": True, "last_run": None}
            )

            result = await check_normalization_status_task(mock_ctx, project_id)

        assert result["needs_normalization"] is True

    @pytest.mark.asyncio
    async def test_check_normalization_project_not_found(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """Returns needs_normalization=False when project not found."""
        mock_result = Mock()
        mock_result.scalar_one_or_none.return_value = None
        mock_ctx["db"].execute.return_value = mock_result

        result = await check_normalization_status_task(mock_ctx, project_id)

        assert result["needs_normalization"] is False
        assert "not found" in result.get("error", "").lower()

    @pytest.mark.asyncio
    async def test_check_normalization_no_source_file(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """Returns needs_normalization=False when project has no source file."""
        project = Mock()
        project.source_file_path = None
        mock_result = Mock()
        mock_result.scalar_one_or_none.return_value = project
        mock_ctx["db"].execute.return_value = mock_result

        result = await check_normalization_status_task(mock_ctx, project_id)

        assert result["needs_normalization"] is False


# ---------------------------------------------------------------------------
# run_remote_check_task
# ---------------------------------------------------------------------------


class TestRunRemoteCheckTask:
    """Tests for the run_remote_check_task background function."""

    @pytest.mark.asyncio
    async def test_remote_check_no_sync_config(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """Returns failed when no remote sync config exists."""
        mock_result = Mock()
        mock_result.scalar_one_or_none.return_value = None
        mock_ctx["db"].execute.return_value = mock_result

        result = await run_remote_check_task(mock_ctx, project_id)

        assert result["status"] == "failed"
        assert "not configured" in result["error"].lower()

    @pytest.mark.asyncio
    async def test_remote_check_success_with_changes(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """Returns has_changes=True when remote differs from local."""
        mock_config = MagicMock()
        mock_config.id = uuid.uuid4()
        mock_config.repo_owner = "owner"
        mock_config.repo_name = "repo"
        mock_config.file_path = "ontology.ttl"
        mock_config.branch = "main"
        mock_config.status = "idle"

        mock_project = MagicMock()
        mock_project.source_file_path = "projects/123/ontology.ttl"

        mock_integration = MagicMock()
        mock_integration.connected_by_user_id = "user-1"

        mock_token_row = MagicMock()
        mock_token_row.encrypted_token = "encrypted"

        # Sequence of execute calls
        mock_config_result = Mock()
        mock_config_result.scalar_one_or_none.return_value = mock_config
        mock_project_result = Mock()
        mock_project_result.scalar_one_or_none.return_value = mock_project
        mock_integration_result = Mock()
        mock_integration_result.scalar_one_or_none.return_value = mock_integration
        mock_token_result = Mock()
        mock_token_result.scalar_one_or_none.return_value = mock_token_row

        mock_ctx["db"].execute.side_effect = [
            mock_config_result,
            mock_project_result,
            mock_integration_result,
            mock_token_result,
        ]

        with (
            patch(
                "ontokit.services.mirror_credential.decrypt_token",
                return_value="decrypted-pat",
            ),
            patch("ontokit.worker.get_storage_service") as mock_storage_fn,
            patch("ontokit.services.github_service.get_github_service") as mock_gh_fn,
        ):
            mock_storage = MagicMock()
            mock_storage.bucket = "projects"
            mock_storage.download_file = AsyncMock(return_value=b"old content")
            mock_storage_fn.return_value = mock_storage

            mock_gh_svc = MagicMock()
            mock_gh_svc.get_file_content = AsyncMock(return_value=b"new content")
            mock_gh_fn.return_value = mock_gh_svc

            result = await run_remote_check_task(mock_ctx, project_id)

        assert result["status"] == "completed"
        assert result["has_changes"] is True


# ---------------------------------------------------------------------------
# run_embedding_generation_task
# ---------------------------------------------------------------------------


class TestRunEmbeddingGenerationTask:
    """Tests for the run_embedding_generation_task background function."""

    @pytest.mark.asyncio
    async def test_embedding_generation_success(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """Successful embedding generation returns status=completed."""
        job_id = str(uuid.uuid4())

        with patch("ontokit.services.embedding_service.EmbeddingService") as mock_cls:
            mock_svc = mock_cls.return_value
            mock_svc.embed_project = AsyncMock()

            result = await run_embedding_generation_task(mock_ctx, project_id, "main", job_id)

        assert result["status"] == "completed"
        assert result["project_id"] == project_id
        assert result["branch"] == "main"
        assert result["job_id"] == job_id

    @pytest.mark.asyncio
    async def test_embedding_generation_failure(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """Embedding generation failure re-raises the exception."""
        job_id = str(uuid.uuid4())

        with patch("ontokit.services.embedding_service.EmbeddingService") as mock_cls:
            mock_svc = mock_cls.return_value
            mock_svc.embed_project = AsyncMock(side_effect=RuntimeError("embed failed"))

            with pytest.raises(RuntimeError, match="embed failed"):
                await run_embedding_generation_task(mock_ctx, project_id, "main", job_id)


# ---------------------------------------------------------------------------
# sync_github_projects
# ---------------------------------------------------------------------------


class TestSyncGithubProjects:
    """Tests for the sync_github_projects cron function."""

    @pytest.mark.asyncio
    async def test_sync_no_integrations(self, mock_ctx: dict[str, Any]) -> None:
        """Returns zeroes when no integrations exist."""
        mock_result = Mock()
        mock_result.scalars.return_value.all.return_value = []
        mock_ctx["db"].execute.return_value = mock_result

        with patch("ontokit.worker.BareGitRepositoryService"):
            result = await sync_github_projects(mock_ctx)

        assert result["total"] == 0
        assert result["synced"] == 0
        assert result["errors"] == 0

    @pytest.mark.asyncio
    async def test_sync_skips_integration_without_connected_user(
        self, mock_ctx: dict[str, Any]
    ) -> None:
        """Skips integrations that have no connected_by_user_id."""
        integration = MagicMock()
        integration.project_id = uuid.uuid4()
        integration.connected_by_user_id = None

        mock_result = Mock()
        mock_result.scalars.return_value.all.return_value = [integration]
        mock_ctx["db"].execute.return_value = mock_result

        with patch("ontokit.worker.BareGitRepositoryService"):
            result = await sync_github_projects(mock_ctx)

        assert result["total"] == 1
        assert result["synced"] == 0
        assert result["errors"] == 0

    @pytest.mark.asyncio
    async def test_sync_skips_when_no_token_row(self, mock_ctx: dict[str, Any]) -> None:
        """Skips integrations when user has no GitHub token stored."""
        integration = MagicMock()
        integration.project_id = uuid.uuid4()
        integration.connected_by_user_id = "user-1"

        mock_integrations_result = Mock()
        mock_integrations_result.scalars.return_value.all.return_value = [integration]

        # Second execute returns no token row
        mock_token_result = Mock()
        mock_token_result.scalar_one_or_none.return_value = None

        mock_ctx["db"].execute.side_effect = [mock_integrations_result, mock_token_result]

        with patch("ontokit.worker.BareGitRepositoryService"):
            result = await sync_github_projects(mock_ctx)

        assert result["total"] == 1
        assert result["synced"] == 0

    @pytest.mark.asyncio
    async def test_sync_skips_when_decrypt_fails(self, mock_ctx: dict[str, Any]) -> None:
        """Skips integrations when token decryption fails."""
        integration = MagicMock()
        integration.project_id = uuid.uuid4()
        integration.connected_by_user_id = "user-1"

        mock_integrations_result = Mock()
        mock_integrations_result.scalars.return_value.all.return_value = [integration]

        mock_token_row = MagicMock()
        mock_token_row.encrypted_token = "bad-token"
        mock_token_result = Mock()
        mock_token_result.scalar_one_or_none.return_value = mock_token_row

        mock_ctx["db"].execute.side_effect = [mock_integrations_result, mock_token_result]

        with (
            patch("ontokit.worker.BareGitRepositoryService"),
            patch(
                "ontokit.services.mirror_credential.decrypt_token",
                side_effect=RuntimeError("decrypt failed"),
            ),
        ):
            result = await sync_github_projects(mock_ctx)

        assert result["total"] == 1
        assert result["synced"] == 0

    @pytest.mark.asyncio
    async def test_sync_successful_sync(self, mock_ctx: dict[str, Any]) -> None:
        """Successfully syncs a project and increments synced count."""
        integration = MagicMock()
        integration.project_id = uuid.uuid4()
        integration.connected_by_user_id = "user-1"

        mock_integrations_result = Mock()
        mock_integrations_result.scalars.return_value.all.return_value = [integration]

        mock_token_row = MagicMock()
        mock_token_row.encrypted_token = "encrypted"
        mock_token_result = Mock()
        mock_token_result.scalar_one_or_none.return_value = mock_token_row

        mock_ctx["db"].execute.side_effect = [mock_integrations_result, mock_token_result]

        with (
            patch("ontokit.worker.BareGitRepositoryService"),
            patch("ontokit.services.mirror_credential.decrypt_token", return_value="pat-123"),
            patch("ontokit.worker.sync_github_project", new_callable=AsyncMock) as mock_sync,
        ):
            mock_sync.return_value = {"status": "ok"}
            result = await sync_github_projects(mock_ctx)

        assert result["total"] == 1
        assert result["synced"] == 1
        assert result["errors"] == 0

    @pytest.mark.asyncio
    async def test_sync_counts_errors_on_sync_failure(self, mock_ctx: dict[str, Any]) -> None:
        """Counts errors when sync_github_project raises."""
        integration = MagicMock()
        integration.project_id = uuid.uuid4()
        integration.connected_by_user_id = "user-1"

        mock_integrations_result = Mock()
        mock_integrations_result.scalars.return_value.all.return_value = [integration]

        mock_token_row = MagicMock()
        mock_token_row.encrypted_token = "encrypted"
        mock_token_result = Mock()
        mock_token_result.scalar_one_or_none.return_value = mock_token_row

        mock_ctx["db"].execute.side_effect = [mock_integrations_result, mock_token_result]

        with (
            patch("ontokit.worker.BareGitRepositoryService"),
            patch("ontokit.services.mirror_credential.decrypt_token", return_value="pat-123"),
            patch(
                "ontokit.worker.sync_github_project",
                new_callable=AsyncMock,
                side_effect=RuntimeError("sync boom"),
            ),
        ):
            result = await sync_github_projects(mock_ctx)

        assert result["errors"] == 1
        assert result["synced"] == 0

    @pytest.mark.asyncio
    async def test_credential_lookup_failure_does_not_abort_later_integrations(
        self, mock_ctx: dict[str, Any], caplog: pytest.LogCaptureFixture
    ) -> None:
        first = MagicMock(project_id=uuid.uuid4())
        second = MagicMock(project_id=uuid.uuid4())
        integrations_result = Mock()
        integrations_result.scalars.return_value.all.return_value = [first, second]
        mock_ctx["db"].execute.return_value = integrations_result

        raw_error = "database-password-leak-marker"
        with (
            patch("ontokit.worker.BareGitRepositoryService"),
            patch(
                "ontokit.services.mirror_credential.resolve_mirror_credential",
                new_callable=AsyncMock,
                side_effect=[SQLAlchemyError(raw_error), "system-token"],
            ),
            patch("ontokit.worker.sync_github_project", new_callable=AsyncMock) as mock_sync,
            caplog.at_level("ERROR", logger="ontokit.worker"),
        ):
            mock_sync.return_value = {"status": "ok"}
            result = await sync_github_projects(mock_ctx)

        assert result == {"total": 2, "synced": 1, "errors": 1}
        mock_ctx["db"].rollback.assert_awaited_once()
        mock_sync.assert_awaited_once()
        assert mock_sync.await_args.args[0] is second
        assert raw_error not in caplog.text

    @pytest.mark.asyncio
    async def test_target_denial_is_persisted_and_does_not_abort_batch(
        self, mock_ctx: dict[str, Any]
    ) -> None:
        first = MagicMock(project_id=uuid.uuid4(), sync_status="idle", sync_error=None)
        second = MagicMock(project_id=uuid.uuid4())
        integrations_result = Mock()
        integrations_result.scalars.return_value.all.return_value = [first, second]
        mock_ctx["db"].execute.return_value = integrations_result
        denial = DemoTargetDenied("mirror credential resolution refused: wrong demo target")

        with (
            patch("ontokit.worker.BareGitRepositoryService"),
            patch(
                "ontokit.services.mirror_credential.resolve_mirror_credential",
                new_callable=AsyncMock,
                side_effect=[denial, "system-token"],
            ),
            patch("ontokit.worker.sync_github_project", new_callable=AsyncMock) as mock_sync,
        ):
            mock_sync.return_value = {"status": "ok"}
            result = await sync_github_projects(mock_ctx)

        assert result == {"total": 2, "synced": 1, "errors": 1}
        assert first.sync_status == "error"
        assert first.sync_error == str(denial)
        mock_ctx["db"].commit.assert_awaited_once()
        mock_sync.assert_awaited_once()
        assert mock_sync.await_args.args[0] is second

    @pytest.mark.asyncio
    async def test_batch_reuses_one_eager_loaded_target_context_query(
        self, mock_ctx: dict[str, Any]
    ) -> None:
        integrations: list[GitHubIntegration] = []
        repositories: list[MagicMock] = []
        for index in range(2):
            project = Project(
                id=uuid.uuid4(),
                name=f"Project {index}",
                owner_id="owner",
                is_demo=False,
            )
            integration = GitHubIntegration(
                project_id=project.id,
                repo_owner="ordinary-owner",
                repo_name=f"repository-{index}",
                default_branch="main",
                connected_by_user_id=None,
                sync_enabled=True,
                sync_status="idle",
            )
            integration.project = project
            integrations.append(integration)

            reference = MagicMock(target="same-commit")
            references = MagicMock()
            references.__getitem__.return_value = reference
            repository = MagicMock()
            repository.fetch.return_value = True
            repository.repo.references = references
            repositories.append(repository)

        integrations_result = Mock()
        integrations_result.scalars.return_value.all.return_value = integrations
        mock_ctx["db"].execute.return_value = integrations_result
        git_service = MagicMock()
        git_service.repository_exists.return_value = True
        git_service.get_repository.side_effect = repositories

        with (
            patch("ontokit.worker.BareGitRepositoryService", return_value=git_service),
            patch("ontokit.services.mirror_credential.settings") as mock_settings,
        ):
            mock_settings.github_mirror_token = "system-token"
            result = await sync_github_projects(mock_ctx)

        assert result == {"total": 2, "synced": 2, "errors": 0}
        calls = mock_ctx["db"].execute.await_args_list
        # Each sync also takes its branch write lock; that is not a target query.
        queries = [call for call in calls if not isinstance(call.args[0], TextClause)]
        assert len(queries) == 1
        assert len(calls) - len(queries) == len(integrations)
        statement = queries[0].args[0]
        loader_paths = {str(option.path) for option in statement._with_options}
        assert any("GitHubIntegration.project" in path for path in loader_paths)
        assert any("Project.demo_source_project" in path for path in loader_paths)
        assert any("Project.github_integration" in path for path in loader_paths)

    @pytest.mark.asyncio
    async def test_credential_programming_error_remains_visible(
        self, mock_ctx: dict[str, Any]
    ) -> None:
        integration = MagicMock(project_id=uuid.uuid4())
        integrations_result = Mock()
        integrations_result.scalars.return_value.all.return_value = [integration]
        mock_ctx["db"].execute.return_value = integrations_result

        with (
            patch("ontokit.worker.BareGitRepositoryService"),
            patch(
                "ontokit.services.mirror_credential.resolve_mirror_credential",
                new_callable=AsyncMock,
                side_effect=TypeError("credential resolver bug"),
            ),
            pytest.raises(TypeError, match="credential resolver bug"),
        ):
            await sync_github_projects(mock_ctx)

        mock_ctx["db"].rollback.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_sync_outer_exception_reraises(self, mock_ctx: dict[str, Any]) -> None:
        """Re-raises when the outer try block fails (e.g. DB query fails)."""
        mock_ctx["db"].execute.side_effect = RuntimeError("db down")

        with pytest.raises(RuntimeError, match="db down"):
            await sync_github_projects(mock_ctx)


# ---------------------------------------------------------------------------
# check_all_projects_normalization
# ---------------------------------------------------------------------------


class TestCheckAllProjectsNormalization:
    """Tests for the check_all_projects_normalization cron function."""

    @pytest.mark.asyncio
    async def test_check_all_no_projects(self, mock_ctx: dict[str, Any]) -> None:
        """Returns zero counts when no projects have ontology files."""
        mock_result = Mock()
        mock_result.scalars.return_value.all.return_value = []
        mock_ctx["db"].execute.return_value = mock_result

        with (
            patch("ontokit.worker.get_storage_service"),
            patch("ontokit.worker.NormalizationService"),
        ):
            result = await check_all_projects_normalization(mock_ctx)

        assert result["total_projects"] == 0
        assert result["projects_needing_normalization"] == 0

    @pytest.mark.asyncio
    async def test_check_all_finds_projects_needing_normalization(
        self, mock_ctx: dict[str, Any]
    ) -> None:
        """Identifies projects needing normalization and publishes updates."""
        project1 = MagicMock()
        project1.id = uuid.uuid4()
        project2 = MagicMock()
        project2.id = uuid.uuid4()

        mock_result = Mock()
        mock_result.scalars.return_value.all.return_value = [project1, project2]
        mock_ctx["db"].execute.return_value = mock_result

        with (
            patch("ontokit.worker.get_storage_service"),
            patch("ontokit.worker.NormalizationService") as mock_norm_cls,
        ):
            norm_svc = mock_norm_cls.return_value
            norm_svc.check_normalization_status = AsyncMock(
                side_effect=[
                    {"needs_normalization": True, "last_run": None},
                    {"needs_normalization": False, "last_run": None},
                ]
            )

            result = await check_all_projects_normalization(mock_ctx)

        assert result["total_projects"] == 2
        assert result["projects_needing_normalization"] == 1
        # Publishes for the project that needs normalization
        mock_ctx["redis"].publish.assert_awaited()

    @pytest.mark.asyncio
    async def test_check_all_handles_per_project_error(self, mock_ctx: dict[str, Any]) -> None:
        """Continues checking other projects when one fails."""
        project1 = MagicMock()
        project1.id = uuid.uuid4()
        project2 = MagicMock()
        project2.id = uuid.uuid4()

        mock_result = Mock()
        mock_result.scalars.return_value.all.return_value = [project1, project2]
        mock_ctx["db"].execute.return_value = mock_result

        with (
            patch("ontokit.worker.get_storage_service"),
            patch("ontokit.worker.NormalizationService") as mock_norm_cls,
        ):
            norm_svc = mock_norm_cls.return_value
            norm_svc.check_normalization_status = AsyncMock(
                side_effect=[
                    RuntimeError("check failed"),
                    {"needs_normalization": False, "last_run": None},
                ]
            )

            result = await check_all_projects_normalization(mock_ctx)

        # First project errored but second was processed
        assert result["total_projects"] == 2
        assert result["projects_needing_normalization"] == 0

    @pytest.mark.asyncio
    async def test_check_all_outer_exception_reraises(self, mock_ctx: dict[str, Any]) -> None:
        """Re-raises when the outer try block fails."""
        mock_ctx["db"].execute.side_effect = RuntimeError("db down")

        with pytest.raises(RuntimeError, match="db down"):
            await check_all_projects_normalization(mock_ctx)


# ---------------------------------------------------------------------------
# auto_submit_stale_suggestions
# ---------------------------------------------------------------------------


class TestAutoSubmitStaleSuggestions:
    """Tests for the auto_submit_stale_suggestions cron function."""

    @pytest.mark.asyncio
    async def test_auto_submit_success(self, mock_ctx: dict[str, Any]) -> None:
        """Returns count of auto-submitted sessions."""
        with patch("ontokit.services.suggestion_service.SuggestionService") as mock_cls:
            mock_svc = mock_cls.return_value
            mock_svc.auto_submit_stale_sessions = AsyncMock(return_value=3)
            mock_svc.reap_stale_anonymous_sessions = AsyncMock(return_value=2)

            result = await auto_submit_stale_suggestions(mock_ctx)

        assert result["auto_submitted"] == 3
        assert result["anonymous_reaped"] == 2

    @pytest.mark.asyncio
    async def test_auto_submit_failure_reraises(self, mock_ctx: dict[str, Any]) -> None:
        """Re-raises when the suggestion service fails."""
        with patch("ontokit.services.suggestion_service.SuggestionService") as mock_cls:
            mock_svc = mock_cls.return_value
            mock_svc.auto_submit_stale_sessions = AsyncMock(
                side_effect=RuntimeError("submit failed")
            )

            with pytest.raises(RuntimeError, match="submit failed"):
                await auto_submit_stale_suggestions(mock_ctx)


# ---------------------------------------------------------------------------
# run_single_entity_embed_task
# ---------------------------------------------------------------------------


class TestRunSingleEntityEmbedTask:
    """Tests for the run_single_entity_embed_task background function."""

    @pytest.mark.asyncio
    async def test_single_embed_success(self, mock_ctx: dict[str, Any], project_id: str) -> None:
        """Successful single entity embed returns status=completed."""
        with patch("ontokit.services.embedding_service.EmbeddingService") as mock_cls:
            mock_svc = mock_cls.return_value
            mock_svc.embed_single_entity = AsyncMock()

            result = await run_single_entity_embed_task(
                mock_ctx, project_id, "main", "http://example.org/Entity1"
            )

        assert result["status"] == "completed"
        assert result["entity_iri"] == "http://example.org/Entity1"

    @pytest.mark.asyncio
    async def test_single_embed_failure_reraises(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """Re-raises when embedding fails."""
        with patch("ontokit.services.embedding_service.EmbeddingService") as mock_cls:
            mock_svc = mock_cls.return_value
            mock_svc.embed_single_entity = AsyncMock(side_effect=RuntimeError("embed err"))

            with pytest.raises(RuntimeError, match="embed err"):
                await run_single_entity_embed_task(
                    mock_ctx, project_id, "main", "http://example.org/Entity1"
                )


# ---------------------------------------------------------------------------
# run_batch_entity_embed_task
# ---------------------------------------------------------------------------


class TestRunBatchEntityEmbedTask:
    """Tests for the run_batch_entity_embed_task background function."""

    @pytest.mark.asyncio
    async def test_batch_embed_success(self, mock_ctx: dict[str, Any], project_id: str) -> None:
        """Successful batch embed returns entity_count and status=completed."""
        iris = ["http://example.org/A", "http://example.org/B"]

        with patch("ontokit.services.embedding_service.EmbeddingService") as mock_cls:
            mock_svc = mock_cls.return_value
            mock_svc.embed_single_entity = AsyncMock()

            result = await run_batch_entity_embed_task(mock_ctx, project_id, "main", iris)

        assert result["status"] == "completed"
        assert result["entity_count"] == 2
        assert mock_svc.embed_single_entity.await_count == 2

    @pytest.mark.asyncio
    async def test_batch_embed_failure_reraises(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """Re-raises when batch embedding fails."""
        with patch("ontokit.services.embedding_service.EmbeddingService") as mock_cls:
            mock_svc = mock_cls.return_value
            mock_svc.embed_single_entity = AsyncMock(side_effect=RuntimeError("batch err"))

            with pytest.raises(RuntimeError, match="batch err"):
                await run_batch_entity_embed_task(
                    mock_ctx, project_id, "main", ["http://example.org/A"]
                )


# ---------------------------------------------------------------------------
# run_ontology_index_task – additional edge cases
# ---------------------------------------------------------------------------


class TestRunOntologyIndexTaskEdgeCases:
    """Additional edge cases for run_ontology_index_task."""

    @pytest.mark.asyncio
    async def test_commit_hash_unknown_on_git_error(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """Falls back to commit_hash='unknown' when get_branch_commit_hash raises."""
        project = Mock()
        project.source_file_path = "ontokit/test.ttl"
        project.git_ontology_path = "test.ttl"
        mock_result = Mock()
        mock_result.scalar_one_or_none.return_value = project
        mock_ctx["db"].execute.return_value = mock_result

        with (
            patch("ontokit.worker.get_storage_service"),
            patch("ontokit.worker.get_ontology_service") as mock_onto_svc,
            patch("ontokit.worker.BareGitRepositoryService") as mock_git_cls,
            patch("ontokit.services.ontology_index.OntologyIndexService") as mock_idx_cls,
        ):
            mock_git_svc = mock_git_cls.return_value
            mock_git_svc.repository_exists.return_value = True
            mock_repo = Mock()
            mock_repo.get_branch_commit_hash.side_effect = RuntimeError("ref not found")
            mock_git_svc.get_repository.return_value = mock_repo

            mock_onto_svc.return_value.load_from_git = AsyncMock(return_value=Mock())
            mock_idx_cls.return_value.full_reindex = AsyncMock(return_value=7)

            result = await run_ontology_index_task(mock_ctx, project_id, "main")

        assert result["commit_hash"] == "unknown"

    @pytest.mark.asyncio
    async def test_no_git_repo_and_no_storage_file_raises(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """Raises ValueError when git repo doesn't exist and project has no source_file_path."""
        project = Mock()
        project.source_file_path = None
        project.github_integration = MagicMock()  # has integration so early guard passes
        mock_result = Mock()
        mock_result.scalar_one_or_none.return_value = project
        mock_ctx["db"].execute.return_value = mock_result

        with (
            patch("ontokit.worker.get_storage_service"),
            patch("ontokit.worker.get_ontology_service"),
            patch("ontokit.worker.BareGitRepositoryService") as mock_git_cls,
            patch("ontokit.worker.get_git_ontology_path", return_value="ontology.ttl"),
        ):
            mock_git_svc = mock_git_cls.return_value
            mock_git_svc.repository_exists.return_value = False

            with pytest.raises(ValueError, match="no git repository and no storage file"):
                await run_ontology_index_task(mock_ctx, project_id, "main")


# ---------------------------------------------------------------------------
# run_lint_task – failure path
# ---------------------------------------------------------------------------


class TestRunLintTaskFailure:
    """Tests for the run_lint_task failure/exception path."""

    @pytest.mark.asyncio
    async def test_lint_failure_updates_run_and_publishes(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """When lint fails after run creation, updates status to FAILED and publishes error."""
        project = Mock()
        project.source_file_path = "ontokit/test.ttl"
        mock_result = Mock()
        mock_result.scalar_one_or_none.return_value = project
        mock_ctx["db"].execute.return_value = mock_result

        mock_run = MagicMock()
        mock_run.id = uuid.uuid4()
        mock_run.status = None
        mock_run.completed_at = None
        mock_run.error_message = None

        with (
            patch("ontokit.worker.get_storage_service"),
            patch("ontokit.worker.get_ontology_service") as mock_onto_svc,
            patch("ontokit.worker.LintRun", return_value=mock_run),
        ):
            mock_onto_svc.return_value.load_from_storage = AsyncMock(
                side_effect=RuntimeError("parse error")
            )

            with pytest.raises(RuntimeError, match="parse error"):
                await run_lint_task(mock_ctx, project_id)

        # Run status should be set to FAILED
        assert mock_run.status == "failed"
        assert mock_run.error_message == "parse error"
        # Published: start + failed
        assert mock_ctx["redis"].publish.await_count >= 2

    @pytest.mark.asyncio
    async def test_lint_failure_payload_is_valid_json_with_quoted_error(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """Regression for #111: error messages containing quotes/newlines must
        produce valid JSON (json.dumps escapes), not the f-string concatenation
        that previously produced unparseable payloads."""
        import json

        project = Mock()
        project.source_file_path = "ontokit/test.ttl"
        mock_result = Mock()
        mock_result.scalar_one_or_none.return_value = project
        mock_ctx["db"].execute.return_value = mock_result

        mock_run = MagicMock()
        mock_run.id = uuid.uuid4()

        # Realistic Python error message with both " and \n — would have
        # produced invalid JSON under the old f-string code.
        nasty_msg = "'foo' has no attribute \"bar\"\nstacktrace line"

        with (
            patch("ontokit.worker.get_storage_service"),
            patch("ontokit.worker.get_ontology_service") as mock_onto_svc,
            patch("ontokit.worker.LintRun", return_value=mock_run),
        ):
            mock_onto_svc.return_value.load_from_storage = AsyncMock(
                side_effect=RuntimeError(nasty_msg)
            )

            with pytest.raises(RuntimeError):
                await run_lint_task(mock_ctx, project_id)

        # Find the lint_failed publish call and verify its payload parses.
        failed_calls = [
            c.args
            for c in mock_ctx["redis"].publish.await_args_list
            if len(c.args) >= 2 and '"lint_failed"' in c.args[1]
        ]
        assert failed_calls, "expected a lint_failed publish"
        payload = json.loads(failed_calls[-1][1])  # must not raise
        assert payload["type"] == "lint_failed"
        assert payload["error"] == nasty_msg


# ---------------------------------------------------------------------------
# check_normalization_status_task – exception path
# ---------------------------------------------------------------------------


class TestCheckNormalizationStatusTaskException:
    """Tests for exception handling in check_normalization_status_task."""

    @pytest.mark.asyncio
    async def test_check_normalization_exception_returns_error(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """Returns error dict when normalization check raises an exception."""
        project = Mock()
        project.source_file_path = "ontokit/test.ttl"
        mock_result = Mock()
        mock_result.scalar_one_or_none.return_value = project
        mock_ctx["db"].execute.return_value = mock_result

        with (
            patch("ontokit.worker.get_storage_service"),
            patch("ontokit.worker.NormalizationService") as mock_norm_cls,
        ):
            norm_svc = mock_norm_cls.return_value
            norm_svc.check_normalization_status = AsyncMock(side_effect=RuntimeError("check boom"))

            result = await check_normalization_status_task(mock_ctx, project_id)

        assert result["needs_normalization"] is False
        assert "check boom" in result["error"]


# ---------------------------------------------------------------------------
# run_normalization_task – no source file
# ---------------------------------------------------------------------------


class TestRunNormalizationTaskNoSourceFile:
    """Tests for run_normalization_task when project has no source file."""

    @pytest.mark.asyncio
    async def test_normalization_no_source_file(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """Returns status=failed when project has no source_file_path."""
        project = Mock()
        project.source_file_path = None
        mock_result = Mock()
        mock_result.scalar_one_or_none.return_value = project
        mock_ctx["db"].execute.return_value = mock_result

        result = await run_normalization_task(mock_ctx, project_id)

        assert result["status"] == "failed"
        assert "no ontology file" in result["error"].lower()


# ---------------------------------------------------------------------------
# run_remote_check_task – additional paths
# ---------------------------------------------------------------------------


class TestRunRemoteCheckTaskAdditional:
    """Additional tests for run_remote_check_task covering uncovered paths."""

    @pytest.mark.asyncio
    async def test_remote_check_project_not_found(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """Returns failed when project not found (config exists but project doesn't)."""
        mock_config = MagicMock()
        mock_config.id = uuid.uuid4()

        mock_config_result = Mock()
        mock_config_result.scalar_one_or_none.return_value = mock_config
        mock_project_result = Mock()
        mock_project_result.scalar_one_or_none.return_value = None

        mock_ctx["db"].execute.side_effect = [mock_config_result, mock_project_result]

        result = await run_remote_check_task(mock_ctx, project_id)

        assert result["status"] == "failed"
        assert "not found" in result["error"].lower()

    @pytest.mark.asyncio
    async def test_remote_check_no_token_available(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """Returns failed when no GitHub token is available."""
        mock_config = MagicMock()
        mock_config.id = uuid.uuid4()
        mock_config.status = "idle"

        mock_project = MagicMock()
        mock_project.source_file_path = "test.ttl"

        # Integration exists but no token
        mock_integration = MagicMock()
        mock_integration.connected_by_user_id = "user-1"

        mock_config_result = Mock()
        mock_config_result.scalar_one_or_none.return_value = mock_config
        mock_project_result = Mock()
        mock_project_result.scalar_one_or_none.return_value = mock_project
        mock_integration_result = Mock()
        mock_integration_result.scalar_one_or_none.return_value = mock_integration
        mock_token_result = Mock()
        mock_token_result.scalar_one_or_none.return_value = None

        mock_ctx["db"].execute.side_effect = [
            mock_config_result,
            mock_project_result,
            mock_integration_result,
            mock_token_result,
        ]

        with patch("ontokit.worker.get_storage_service"):
            result = await run_remote_check_task(mock_ctx, project_id)

        assert result["status"] == "failed"
        assert "no github token" in result["error"].lower()

    @pytest.mark.asyncio
    async def test_remote_check_no_changes(self, mock_ctx: dict[str, Any], project_id: str) -> None:
        """Returns has_changes=False when remote matches local."""
        mock_config = MagicMock()
        mock_config.id = uuid.uuid4()
        mock_config.repo_owner = "owner"
        mock_config.repo_name = "repo"
        mock_config.file_path = "ontology.ttl"
        mock_config.branch = "main"
        mock_config.status = "idle"

        mock_project = MagicMock()
        mock_project.source_file_path = "projects/123/ontology.ttl"

        mock_integration = MagicMock()
        mock_integration.connected_by_user_id = "user-1"

        mock_token_row = MagicMock()
        mock_token_row.encrypted_token = "encrypted"

        mock_config_result = Mock()
        mock_config_result.scalar_one_or_none.return_value = mock_config
        mock_project_result = Mock()
        mock_project_result.scalar_one_or_none.return_value = mock_project
        mock_integration_result = Mock()
        mock_integration_result.scalar_one_or_none.return_value = mock_integration
        mock_token_result = Mock()
        mock_token_result.scalar_one_or_none.return_value = mock_token_row

        mock_ctx["db"].execute.side_effect = [
            mock_config_result,
            mock_project_result,
            mock_integration_result,
            mock_token_result,
        ]

        same_content = b"identical content"

        with (
            patch(
                "ontokit.services.mirror_credential.decrypt_token",
                return_value="decrypted-pat",
            ),
            patch("ontokit.worker.get_storage_service") as mock_storage_fn,
            patch("ontokit.services.github_service.get_github_service") as mock_gh_fn,
        ):
            mock_storage = MagicMock()
            mock_storage.bucket = "projects"
            mock_storage.download_file = AsyncMock(return_value=same_content)
            mock_storage_fn.return_value = mock_storage

            mock_gh_svc = MagicMock()
            mock_gh_svc.get_file_content = AsyncMock(return_value=same_content)
            mock_gh_fn.return_value = mock_gh_svc

            result = await run_remote_check_task(mock_ctx, project_id)

        assert result["status"] == "completed"
        assert result["has_changes"] is False
        assert result["event_type"] == "check_no_changes"

    @pytest.mark.asyncio
    async def test_remote_check_storage_download_fails(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """Treats content as changed when storage download fails."""
        mock_config = MagicMock()
        mock_config.id = uuid.uuid4()
        mock_config.repo_owner = "owner"
        mock_config.repo_name = "repo"
        mock_config.file_path = "ontology.ttl"
        mock_config.branch = "main"
        mock_config.status = "idle"

        mock_project = MagicMock()
        mock_project.source_file_path = "bucket/path/ontology.ttl"

        mock_integration = MagicMock()
        mock_integration.connected_by_user_id = "user-1"

        mock_token_row = MagicMock()
        mock_token_row.encrypted_token = "encrypted"

        mock_config_result = Mock()
        mock_config_result.scalar_one_or_none.return_value = mock_config
        mock_project_result = Mock()
        mock_project_result.scalar_one_or_none.return_value = mock_project
        mock_integration_result = Mock()
        mock_integration_result.scalar_one_or_none.return_value = mock_integration
        mock_token_result = Mock()
        mock_token_result.scalar_one_or_none.return_value = mock_token_row

        mock_ctx["db"].execute.side_effect = [
            mock_config_result,
            mock_project_result,
            mock_integration_result,
            mock_token_result,
        ]

        with (
            patch(
                "ontokit.services.mirror_credential.decrypt_token",
                return_value="decrypted-pat",
            ),
            patch("ontokit.worker.get_storage_service") as mock_storage_fn,
            patch("ontokit.services.github_service.get_github_service") as mock_gh_fn,
        ):
            mock_storage = MagicMock()
            mock_storage.bucket = "bucket"
            mock_storage.download_file = AsyncMock(side_effect=RuntimeError("download err"))
            mock_storage_fn.return_value = mock_storage

            mock_gh_svc = MagicMock()
            mock_gh_svc.get_file_content = AsyncMock(return_value=b"remote content")
            mock_gh_fn.return_value = mock_gh_svc

            result = await run_remote_check_task(mock_ctx, project_id)

        # current_content is None due to download failure, so has_changes=True
        assert result["status"] == "completed"
        assert result["has_changes"] is True

    @pytest.mark.asyncio
    async def test_remote_check_exception_records_error_event(
        self, mock_ctx: dict[str, Any], project_id: str
    ) -> None:
        """Records error event and publishes failure when remote check raises."""
        mock_config = MagicMock()
        mock_config.id = uuid.uuid4()
        mock_config.status = "idle"
        mock_config.error_message = None

        mock_project = MagicMock()
        mock_project.source_file_path = "test.ttl"

        # No integration found
        mock_integration = MagicMock()
        mock_integration.connected_by_user_id = "user-1"

        mock_token_row = MagicMock()
        mock_token_row.encrypted_token = "encrypted"

        mock_config_result = Mock()
        mock_config_result.scalar_one_or_none.return_value = mock_config
        mock_project_result = Mock()
        mock_project_result.scalar_one_or_none.return_value = mock_project
        mock_integration_result = Mock()
        mock_integration_result.scalar_one_or_none.return_value = mock_integration
        mock_token_result = Mock()
        mock_token_result.scalar_one_or_none.return_value = mock_token_row

        # For the error handler: re-fetch config
        mock_err_config_result = Mock()
        mock_err_config_result.scalar_one_or_none.return_value = mock_config

        mock_ctx["db"].execute.side_effect = [
            mock_config_result,
            mock_project_result,
            mock_integration_result,
            mock_token_result,
            mock_err_config_result,  # error handler re-fetches config
        ]

        with (
            patch("ontokit.services.mirror_credential.decrypt_token", return_value="pat"),
            patch("ontokit.worker.get_storage_service") as mock_storage_fn,
            patch(
                "ontokit.services.github_service.get_github_service",
            ) as mock_gh_fn,
        ):
            mock_storage_fn.return_value = MagicMock()
            mock_gh_svc = MagicMock()
            mock_gh_svc.get_file_content = AsyncMock(side_effect=RuntimeError("github api error"))
            mock_gh_fn.return_value = mock_gh_svc

            with pytest.raises(RuntimeError, match="github api error"):
                await run_remote_check_task(mock_ctx, project_id)

        # Config status should be set to error
        assert mock_config.status == "error"
        assert mock_config.error_message == "github api error"
        # Published: start + failed
        assert mock_ctx["redis"].publish.await_count >= 2


@pytest.mark.asyncio
@pytest.mark.parametrize("more", [True, False])
async def test_history_job_continues_under_the_same_queue_id(mock_ctx, project_id, more):
    from arq import Retry
    from arq.worker import Function

    from ontokit import worker

    mock_ctx["session_factory"] = MagicMock(return_value=MagicMock())
    branch = "trunk"
    result = {"processed": 2, "recorded": 2, "skipped": 0, "parse_errors": 0, "more": more}
    reconcile = AsyncMock(return_value=result)
    with patch.object(
        worker, "ChangeHistoryReconciler", return_value=Mock(reconcile_branch=reconcile)
    ):
        if more:
            with pytest.raises(Retry):
                await worker.reconcile_change_history_task(mock_ctx, project_id, branch)
        else:
            assert (
                await worker.reconcile_change_history_task(mock_ctx, project_id, branch) == result
            )

    reconcile.assert_awaited_once_with(uuid.UUID(project_id), branch)
    job = next(
        job
        for job in worker.WorkerSettings.functions
        if isinstance(job, Function) and job.coroutine is worker.reconcile_change_history_task
    )
    assert job.keep_result_s == 0 and job.max_tries > 5


def _repository_with_branches(*branches: str) -> Mock:
    names = [f"refs/heads/{branch}" for branch in branches]
    references = {
        name: Mock(peel=Mock(return_value=Mock(id=f"head-of-{name.rsplit('/', 1)[1]}")))
        for name in [*names, "refs/remotes/origin/main", "refs/tags/v1"]
    }
    return Mock(repo=Mock(references=references))


@pytest.mark.asyncio
async def test_history_and_ledger_crons_run_daily(mock_ctx, mock_db_session, mock_redis):
    from ontokit import worker

    first, second = uuid.uuid4(), uuid.uuid4()
    session_manager = MagicMock()
    session_manager.__aenter__.return_value = mock_db_session
    mock_ctx["session_factory"] = MagicMock(return_value=session_manager)
    mock_db_session.scalars.return_value = [first, second]
    git = Mock()
    git.get_repository.side_effect = {
        first: _repository_with_branches("trunk", "work"),
        second: _repository_with_branches("main", "suggest/contributor/proposal"),
    }.__getitem__
    purge = AsyncMock(return_value=2)
    purge_statements = AsyncMock(return_value=3)
    with (
        patch.object(worker, "BareGitRepositoryService", return_value=git),
        patch.object(worker, "AIOriginService", return_value=Mock(purge_older_than=purge)),
        patch.object(
            worker,
            "StatementOriginService",
            return_value=Mock(purge_older_than=purge_statements),
        ),
    ):
        await worker.sweep_change_history(mock_ctx)
        purged = await worker.purge_generated_entity_ledger(mock_ctx)

    assert [call.args for call in mock_redis.enqueue_job.await_args_list] == [
        ("reconcile_change_history_task", str(first), "trunk"),
        ("reconcile_change_history_task", str(first), "work"),
        ("reconcile_change_history_task", str(second), "main"),
    ]
    assert [call.kwargs["_job_id"] for call in mock_redis.enqueue_job.await_args_list] == [
        f"change-history:{first}:trunk:head-of-trunk",
        f"change-history:{first}:work:head-of-work",
        f"change-history:{second}:main:head-of-main",
    ]
    purge.assert_awaited_once_with(365)
    purge_statements.assert_awaited_once_with(365)
    assert purged == 5
    mock_db_session.commit.assert_awaited_once()
    for coroutine in (worker.sweep_change_history, worker.purge_generated_entity_ledger):
        (job,) = [job for job in worker.WorkerSettings.cron_jobs if job.coroutine is coroutine]
        assert isinstance(job.hour, int) and isinstance(job.minute, int)
        assert job.month is None and job.day is None and job.weekday is None


@pytest.mark.asyncio
async def test_history_sweep_skips_suggestions_and_continues_after_repository_error(
    mock_ctx, mock_db_session, mock_redis, caplog
):
    import pygit2

    from ontokit import worker

    broken, suggestion, good = (uuid.uuid4() for _ in range(3))
    session_manager = MagicMock()
    session_manager.__aenter__.return_value = mock_db_session
    mock_ctx["session_factory"] = MagicMock(return_value=session_manager)
    mock_db_session.scalars.return_value = [broken, suggestion, good]
    git = Mock()
    git.repository_exists.side_effect = [pygit2.GitError("Invalid repository"), True, True]
    git.get_repository.side_effect = {
        suggestion: _repository_with_branches("suggest/contributor/proposal"),
        good: _repository_with_branches("trunk"),
    }.__getitem__

    with patch.object(worker, "BareGitRepositoryService", return_value=git):
        await worker.sweep_change_history(mock_ctx)

    mock_redis.enqueue_job.assert_awaited_once()
    assert mock_redis.enqueue_job.call_args.args == (
        "reconcile_change_history_task",
        str(good),
        "trunk",
    )
    assert str(broken) in caplog.text


@pytest.mark.asyncio
async def test_history_job_chain_stops_at_its_bound_and_leaves_the_rest_for_later(
    mock_ctx, project_id, caplog
):
    import logging

    from arq.worker import Function

    from ontokit import worker

    caplog.set_level(logging.INFO, logger=worker.logger.name)
    mock_ctx["session_factory"] = MagicMock(return_value=MagicMock())
    job = next(
        job
        for job in worker.WorkerSettings.functions
        if isinstance(job, Function) and job.coroutine is worker.reconcile_change_history_task
    )
    mock_ctx["job_try"] = job.max_tries
    result = {"processed": 50, "recorded": 50, "skipped": 0, "parse_errors": 0, "more": True}
    reconcile = AsyncMock(return_value=result)
    with patch.object(
        worker, "ChangeHistoryReconciler", return_value=Mock(reconcile_branch=reconcile)
    ):
        # No Retry: the watermark keeps the remainder for the next landing or sweep.
        assert await worker.reconcile_change_history_task(mock_ctx, project_id, "trunk") == result

    assert job.max_tries <= 50
    assert any("remaining" in record.getMessage() for record in caplog.records)
