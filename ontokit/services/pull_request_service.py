"""Pull request service for managing PRs, reviews, comments, and branches."""

import logging
import secrets
import uuid
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import delete as sa_delete
from sqlalchemy import func, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ontokit.core.auth import CurrentUser
from ontokit.core.config import settings
from ontokit.core.encryption import decrypt_token
from ontokit.core.exceptions import GuidedHTTPException
from ontokit.git import GitRepositoryService, get_git_service
from ontokit.models.branch_metadata import BranchMetadata
from ontokit.models.project import Project, ProjectMember
from ontokit.models.pull_request import (
    GitHubIntegration,
    GitHubSyncStatus,
    PRStatus,
    PullRequest,
    PullRequestComment,
    PullRequestReview,
    ReviewStatus,
)
from ontokit.models.remote_sync import RemoteSyncConfig
from ontokit.models.suggestion_session import SuggestionSession
from ontokit.models.user_github_token import UserGitHubToken
from ontokit.schemas.project import ProjectRole
from ontokit.schemas.pull_request import (
    MAX_COMMENT_REPLY_DEPTH,
    BranchCreate,
    BranchInfo,
    BranchListResponse,
    CommentCreate,
    CommentListResponse,
    CommentResponse,
    CommentUpdate,
    GitHubIntegrationCreate,
    GitHubIntegrationResponse,
    GitHubIntegrationUpdate,
    OpenPRsSummary,
    PRCommit,
    PRCommitListResponse,
    PRCreate,
    PRDiffResponse,
    PRFileChange,
    PRListResponse,
    PRMergeRequest,
    PRMergeResponse,
    ProjectOpenPRCount,
    PRResponse,
    PRSettingsResponse,
    PRSettingsUpdate,
    PRUpdate,
    PRUser,
    ReviewCreate,
    ReviewListResponse,
    ReviewResponse,
)
from ontokit.services.branch_lock import (
    acquire_pull_request_allocation_db_lock,
    branch_write_lock,
    pull_request_write_locks,
)
from ontokit.services.change_history_reconciler import enqueue_change_history
from ontokit.services.commit_identity import resolve_commit_author
from ontokit.services.github_service import GitHubPR, GitHubService, get_github_service
from ontokit.services.mirror_credential import resolve_mirror_credential
from ontokit.services.notification_service import NotificationService
from ontokit.services.project_access_policy import (
    require_user_managed_project,
    require_visible_project,
)
from ontokit.services.pull_request_github_sync import (
    GitHubPRIntentState,
    GitHubPRSyncIntent,
    GitHubPullRequestReconciler,
)
from ontokit.services.trust_service import SYSTEM_AUTO_ACCEPT_ACTOR
from ontokit.services.user_service import UserService, get_user_service

logger = logging.getLogger(__name__)


class PullRequestService:
    """Service for pull request CRUD operations, reviews, and comments."""

    GITHUB_SYNC_FAILED_MESSAGE = (
        "GitHub synchronization failed. Retry when the integration is available."
    )
    GITHUB_SYNC_PENDING_TIMEOUT = timedelta(minutes=5)

    def __init__(
        self,
        db: AsyncSession,
        git_service: GitRepositoryService | None = None,
        github_service: GitHubService | None = None,
        user_service: UserService | None = None,
    ) -> None:
        self.db = db
        self.git_service = git_service or get_git_service()
        self.github_service = github_service or get_github_service()
        self.github_reconciler = GitHubPullRequestReconciler(self.github_service)
        self.user_service = user_service or get_user_service()

    async def _halt_linked_suggestion_auto_accept(self, pr_id: UUID) -> None:
        """Stop auto-accept when a reviewer objects to a linked suggestion PR."""
        await self.db.execute(
            update(SuggestionSession)
            .where(SuggestionSession.pr_id == pr_id)
            .values(
                auto_accept_after=None,
                auto_accept_halted_at=datetime.now(UTC),
            )
        )

    async def _sync_merge_commits_to_prs(self, project_id: UUID) -> None:
        """Sync merge commits from git history to PR records.

        This creates PR records for merge commits that were done directly
        via git (bypassing the PR workflow), and also backfills commit hashes
        for existing merged PRs that are missing them.
        """
        try:
            # Get revision history with merge commits
            history = self.git_service.get_history(project_id, limit=100)
        except Exception as e:
            logger.warning(f"Failed to get revision history for PR sync: {e}")
            return

        # Build a map of merge commits by source branch name
        merge_commits_by_branch: dict[str, Any] = {}
        for commit in history:
            if (
                commit.is_merge
                and commit.merged_branch
                and commit.merged_branch not in merge_commits_by_branch
            ):
                # Only keep the most recent merge for each branch
                merge_commits_by_branch[commit.merged_branch] = commit

        # This legacy import path also allocates project-scoped PR numbers.
        # Share the same transaction lock as interactive and suggestion PRs so
        # concurrent list requests cannot race each other or a new PR claim.
        await acquire_pull_request_allocation_db_lock(self.db, project_id)

        # Get all existing merged PRs for this project
        result = await self.db.execute(
            select(PullRequest).where(
                PullRequest.project_id == project_id,
                PullRequest.status == PRStatus.MERGED.value,
            )
        )
        existing_prs = {pr.source_branch: pr for pr in result.scalars().all()}

        # Backfill commit hashes for existing PRs that are missing them
        for source_branch, pr in existing_prs.items():
            if pr.merge_commit_hash and pr.base_commit_hash and pr.head_commit_hash:
                # Already has all commit hashes
                continue

            # Try to find matching merge commit
            if source_branch in merge_commits_by_branch:
                commit = merge_commits_by_branch[source_branch]

                # Extract commit hashes from merge commit parents
                base_commit_hash = (
                    commit.parent_hashes[0] if len(commit.parent_hashes) > 0 else None
                )
                head_commit_hash = (
                    commit.parent_hashes[1] if len(commit.parent_hashes) > 1 else None
                )

                # Update PR with commit hashes
                if not pr.merge_commit_hash:
                    pr.merge_commit_hash = commit.hash
                if not pr.base_commit_hash and base_commit_hash:
                    pr.base_commit_hash = base_commit_hash
                if not pr.head_commit_hash and head_commit_hash:
                    pr.head_commit_hash = head_commit_hash

                # Backfill author name/email if missing
                if not pr.author_name:
                    pr.author_name = commit.author_name
                if not pr.author_email:
                    pr.author_email = commit.author_email

                logger.info(
                    f"Backfilled commit hashes for PR #{pr.pr_number} "
                    f"'{source_branch}' (merge commit {commit.short_hash})"
                )

        # Get max PR number for creating new PRs
        max_number_result = await self.db.execute(
            select(func.max(PullRequest.pr_number)).where(PullRequest.project_id == project_id)
        )
        next_pr_number = (max_number_result.scalar() or 0) + 1

        # Create new PRs for merge commits that don't have corresponding PRs
        for merged_branch, commit in merge_commits_by_branch.items():
            # Skip if we already have a PR for this branch
            if merged_branch in existing_prs:
                continue

            # Parse the merge timestamp
            try:
                merged_at = datetime.fromisoformat(commit.timestamp.replace("Z", "+00:00"))
            except (ValueError, AttributeError):
                merged_at = datetime.now(UTC)

            # Extract commit hashes from merge commit parents
            base_commit_hash = commit.parent_hashes[0] if len(commit.parent_hashes) > 0 else None
            head_commit_hash = commit.parent_hashes[1] if len(commit.parent_hashes) > 1 else None

            # Create a retroactive PR record
            db_pr = PullRequest(
                project_id=project_id,
                pr_number=next_pr_number,
                title=f"Merge branch '{merged_branch}'",
                description=f"Retroactively created PR for direct git merge.\n\nOriginal commit: {commit.hash}\nMessage: {commit.message}",
                source_branch=merged_branch,
                target_branch="main",  # Assume main as target for direct merges
                author_id=commit.author_email,  # Use email as author identifier
                author_name=commit.author_name,
                author_email=commit.author_email,
                status=PRStatus.MERGED.value,
                merged_by=commit.author_email,
                merged_at=merged_at,
                merge_commit_hash=commit.hash,
                base_commit_hash=base_commit_hash,
                head_commit_hash=head_commit_hash,
            )
            self.db.add(db_pr)

            # Track this in existing_prs to avoid duplicates in this batch
            existing_prs[merged_branch] = db_pr
            next_pr_number += 1
            logger.info(
                f"Created retroactive PR #{db_pr.pr_number} for merge of "
                f"'{merged_branch}' (commit {commit.short_hash})"
            )

        # This method already owns the history-import unit of work. Commit even
        # when it was read-only so the transaction-scoped allocation lock is
        # released before the caller serializes the list response.
        await self.db.commit()

    # Pull Request CRUD

    async def create_pull_request(
        self, project_id: UUID, pr_create: PRCreate, user: CurrentUser
    ) -> PRResponse:
        """Create a new pull request."""
        project = await self._get_project(project_id)
        self._require_pull_request_author(project, user)
        if pr_create.source_branch == pr_create.target_branch:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Source and target branches must be different",
            )

        async with pull_request_write_locks(
            self.db,
            project_id,
            {pr_create.source_branch, pr_create.target_branch},
        ):
            db_pr, project = await self._claim_pull_request_already_locked(
                project_id, pr_create, user, project=project
            )
        return await self._finalize_created_pull_request(
            project_id, pr_create, user, project, db_pr
        )

    async def _claim_pull_request_already_locked(
        self,
        project_id: UUID,
        pr_create: PRCreate,
        user: CurrentUser,
        *,
        project: Project | None = None,
        commit: bool = True,
    ) -> tuple[PullRequest, Project]:
        """Claim and persist a PR while its project and branch locks are held.

        This internal seam lets suggestion submission own the complete lock set
        once. Compare apply can defer the commit to persist its receipt in the
        same transaction. External work happens after the locks are released.
        """
        project = project or await self._get_project(project_id)
        self._require_pull_request_author(project, user)

        if pr_create.source_branch == pr_create.target_branch:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Source and target branches must be different",
            )

        branches = self.git_service.list_branches(project_id)
        branch_names = {branch.name for branch in branches}
        if pr_create.source_branch not in branch_names:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Source branch '{pr_create.source_branch}' does not exist",
            )
        if pr_create.target_branch not in branch_names:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Target branch '{pr_create.target_branch}' does not exist",
            )

        existing_result = await self.db.execute(
            select(PullRequest.id)
            .where(
                PullRequest.project_id == project_id,
                PullRequest.source_branch == pr_create.source_branch,
                PullRequest.status == PRStatus.OPEN.value,
            )
            .limit(1)
        )
        if existing_result.scalar_one_or_none() is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="An open pull request already exists for this source branch",
            )

        max_number_result = await self.db.execute(
            select(func.max(PullRequest.pr_number)).where(PullRequest.project_id == project_id)
        )
        pr_number = (max_number_result.scalar() or 0) + 1
        db_pr = PullRequest(
            project_id=project_id,
            pr_number=pr_number,
            title=pr_create.title,
            description=pr_create.description,
            source_branch=pr_create.source_branch,
            target_branch=pr_create.target_branch,
            author_id=user.id,
            author_name=user.name,
            author_email=user.email,
            status=PRStatus.OPEN.value,
        )
        self.db.add(db_pr)
        try:
            await self.db.flush()
            if commit:
                await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise

        return db_pr, project

    async def _finalize_created_pull_request(
        self,
        project_id: UUID,
        pr_create: PRCreate,
        user: CurrentUser,
        project: Project,
        db_pr: PullRequest,
    ) -> PRResponse:
        """Perform best-effort external synchronization after a PR claim commits."""
        pr_number = db_pr.pr_number

        await self._sync_pull_request_to_github(project_id, db_pr)
        await self.db.refresh(db_pr, ["reviews", "comments"])

        # Notify project owners/admins about the new PR
        notif = NotificationService(self.db)
        await notif.notify_project_roles(
            project_id=project_id,
            project_name=project.name,
            roles=["owner", "admin"],
            notification_type="pr_opened",
            title=f"PR #{pr_number}: {pr_create.title}",
            body=pr_create.description[:200] if pr_create.description else None,
            target_id=str(db_pr.id),
            exclude_user_id=user.id,
        )
        await self.db.commit()
        await self._refresh_pr_for_response(db_pr)

        return await self._to_pr_response(db_pr, project_id)

    def _require_pull_request_author(self, project: Project, user: CurrentUser) -> None:
        if self._get_user_role(project, user) not in ("owner", "admin", "editor"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only editors and above can create pull requests",
            )

    async def list_pull_requests(
        self,
        project_id: UUID,
        user: CurrentUser | None,
        status_filter: str | None = None,
        author_id: str | None = None,
        skip: int = 0,
        limit: int = 20,
    ) -> PRListResponse:
        """List pull requests for a project."""
        project = await self._get_project(project_id)

        if not self._can_view(project, user):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You don't have access to this project",
            )

        # Sync merge commits from git history to PR records
        await self._sync_merge_commits_to_prs(project_id)

        # Build query
        query = (
            select(PullRequest)
            .options(selectinload(PullRequest.reviews))
            .options(selectinload(PullRequest.comments))
            .where(PullRequest.project_id == project_id)
        )

        if status_filter:
            query = query.where(PullRequest.status == status_filter)

        if author_id:
            query = query.where(PullRequest.author_id == author_id)

        # Count total
        count_query = select(func.count()).select_from(query.subquery())
        total = await self.db.scalar(count_query) or 0

        # Apply pagination and ordering
        query = query.order_by(PullRequest.created_at.desc()).offset(skip).limit(limit)

        result = await self.db.execute(query)
        prs = result.scalars().all()

        items = [await self._to_pr_response(pr, project_id) for pr in prs]

        return PRListResponse(items=items, total=total, skip=skip, limit=limit)

    async def get_pull_request(
        self, project_id: UUID, pr_number: int, user: CurrentUser | None
    ) -> PRResponse:
        """Get a pull request by number."""
        project = await self._get_project(project_id)

        if not self._can_view(project, user):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You don't have access to this project",
            )

        pr = await self._get_pr(project_id, pr_number)
        return await self._to_pr_response(pr, project_id)

    async def update_pull_request(
        self, project_id: UUID, pr_number: int, pr_update: PRUpdate, user: CurrentUser
    ) -> PRResponse:
        """Update a pull request."""
        project = await self._get_project(project_id)
        pr = await self._get_pr(project_id, pr_number)

        # Only author, admin, or owner can update
        user_role = self._get_user_role(project, user)
        if user.id != pr.author_id and user_role not in ("owner", "admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the author or admins can update this pull request",
            )

        if pr.status != PRStatus.OPEN.value:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot update a closed or merged pull request",
            )

        # Apply updates
        if pr_update.title is not None:
            pr.title = pr_update.title
        if pr_update.description is not None:
            pr.description = pr_update.description

        # Make the new local metadata durable before any external request. The
        # unified reconciler replays the complete title/body.
        await self.db.commit()
        await self.db.refresh(pr)
        await self._sync_pull_request_to_github(project_id, pr)

        return await self._to_pr_response(pr, project_id)

    async def close_pull_request(
        self, project_id: UUID, pr_number: int, user: CurrentUser
    ) -> PRResponse:
        """Close a pull request without merging."""
        project = await self._get_project(project_id)
        pr = await self._get_pr(project_id, pr_number)

        # Only author, admin, or owner can close
        user_role = self._get_user_role(project, user)
        if user.id != pr.author_id and user_role not in ("owner", "admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the author or admins can close this pull request",
            )

        if pr.status != PRStatus.OPEN.value:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Pull request is already closed or merged",
            )

        pr.status = PRStatus.CLOSED.value

        # The local transition is authoritative and commits before network I/O.
        await self.db.commit()
        await self.db.refresh(pr)
        await self._sync_pull_request_to_github(project_id, pr)

        return await self._to_pr_response(pr, project_id)

    async def _close_pull_request_for_suggestion(
        self, project_id: UUID, pr_number: int, user: CurrentUser
    ) -> None:
        """Internal close authorized by the suggestion reviewer policy.

        The interactive close endpoint retains its author/owner/admin rule.
        A retry after a committed local close can finish the suggestion decision.
        """
        from ontokit.services.suggestion_service import SuggestionService

        await SuggestionService(self.db, self.git_service)._verify_reviewer_access(project_id, user)
        pr = await self._get_pr(project_id, pr_number)
        async with branch_write_lock(self.db, project_id, pr.source_branch):
            await self.db.refresh(pr)
            if pr.status not in (PRStatus.OPEN.value, PRStatus.CLOSED.value):
                raise HTTPException(status_code=400, detail="Pull request is already merged")
            pr.status = PRStatus.CLOSED.value
            await self.db.commit()
        try:
            await self._sync_pull_request_to_github(project_id, pr)
        except Exception:
            # The committed local close remains authoritative if its mirror fails.
            await self.db.rollback()
            logger.warning("Failed to sync rejected suggestion PR to GitHub", exc_info=True)

    async def _close_pull_request_for_discard_already_locked(
        self, project_id: UUID, pr_number: int, source_branch: str
    ) -> PullRequest:
        """Close a discarded session's PR without changing a settled PR.

        Internal only: SuggestionService authorizes the owner or system cleanup,
        holds the session branch lock, and commits the PR and session together.
        """
        pr = await self._get_pr(project_id, pr_number)
        await self.db.refresh(pr)
        if pr.source_branch != source_branch:
            raise HTTPException(status_code=409, detail="Suggestion pull request branch mismatch")
        if pr.status == PRStatus.OPEN.value:
            pr.status = PRStatus.CLOSED.value
        return pr

    async def reopen_pull_request(
        self, project_id: UUID, pr_number: int, user: CurrentUser
    ) -> PRResponse:
        """Reopen a closed pull request."""
        project = await self._get_project(project_id)
        pr = await self._get_pr(project_id, pr_number)

        # Only author, admin, or owner can reopen
        user_role = self._get_user_role(project, user)
        if user.id != pr.author_id and user_role not in ("owner", "admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the author or admins can reopen this pull request",
            )

        if pr.status != PRStatus.CLOSED.value:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Only closed pull requests can be reopened",
            )

        async with branch_write_lock(self.db, project_id, pr.source_branch):
            # The object fetched before waiting for the lock may be stale.
            await self.db.refresh(pr)
            if pr.status != PRStatus.CLOSED.value:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Only closed pull requests can be reopened",
                )
            await self._mark_pull_request_open_already_locked(project_id, pr)

            # Make the validated local transition durable while the branch is
            # locked. External synchronization is best-effort and must not hold
            # the write lock across network I/O.
            await self.db.commit()
            await self.db.refresh(pr)

        await self._sync_pull_request_to_github(project_id, pr)

        return await self._to_pr_response(pr, project_id)

    async def retry_github_sync(
        self, project_id: UUID, pr_number: int, user: CurrentUser
    ) -> PRResponse:
        """Safely retry an open PR's best-effort GitHub mirror.

        The local branch lock protects only the claim. It is committed and
        released before any GitHub network request. A recent ``pending`` claim
        makes repeated/concurrent retries idempotent; a stale claim can be
        reclaimed after the bounded timeout.
        """
        project = await self._get_project(project_id)
        pr = await self._get_pr(project_id, pr_number)
        user_role = self._get_user_role(project, user)
        if user.id != pr.author_id and user_role not in ("owner", "admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the author or admins can retry GitHub synchronization",
            )
        if pr.status not in (
            PRStatus.OPEN.value,
            PRStatus.CLOSED.value,
            PRStatus.MERGED.value,
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Only open, closed, or merged pull requests can retry GitHub synchronization",
            )

        gh_result: tuple[GitHubIntegration, str] | None = None
        attempt_id: uuid.UUID | None = None
        intent: GitHubPRSyncIntent | None = None
        pull_request_id: UUID | None = None
        pull_request_number: int | None = None
        generation: int | None = None
        skip_sync = False
        async with branch_write_lock(self.db, project_id, pr.source_branch):
            await self.db.refresh(pr)
            if pr.status not in (
                PRStatus.OPEN.value,
                PRStatus.CLOSED.value,
                PRStatus.MERGED.value,
            ):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Only open, closed, or merged pull requests can retry GitHub synchronization",
                )
            attempted_at = pr.github_sync_last_attempted_at
            if (
                pr.github_sync_status == GitHubSyncStatus.PENDING.value
                and attempted_at is not None
                and attempted_at > datetime.now(UTC) - self.GITHUB_SYNC_PENDING_TIMEOUT
            ):
                skip_sync = True
            else:
                gh_result = await self._get_github_token(project_id)
                if gh_result is None:
                    self._mark_github_sync_not_configured(pr)
                    skip_sync = True
                else:
                    attempt_id = self._mark_github_sync_pending(pr, gh_result[0])
                    intent = self._github_sync_intent(pr)
                    pull_request_id = pr.id
                    pull_request_number = pr.pr_number
                    generation = pr.github_sync_generation
                await self.db.commit()

        if skip_sync:
            await self._refresh_pr_for_response(pr)
            return await self._to_pr_response(pr, project_id)

        if (
            gh_result is None
            or attempt_id is None
            or intent is None
            or pull_request_id is None
            or pull_request_number is None
            or generation is None
        ):  # pragma: no cover - defensive invariant
            raise RuntimeError("GitHub synchronization claim was not initialized")

        await self._perform_github_sync(
            pr,
            gh_result,
            attempt_id=attempt_id,
            generation=generation,
            intent=intent,
            pull_request_id=pull_request_id,
            pull_request_number=pull_request_number,
        )
        return await self._to_pr_response(pr, project_id)

    async def _sync_pull_request_to_github(
        self,
        project_id: UUID,
        pr: PullRequest,
        *,
        desired_state: GitHubPRIntentState | None = None,
        merge_title: str | None = None,
    ) -> None:
        """Claim and reconcile the latest durable local PR intent."""
        claim_result = await self.db.execute(
            select(PullRequest)
            .where(PullRequest.id == pr.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        latest = claim_result.scalar_one_or_none()
        if latest is None:  # pragma: no cover - deleted between local commit and sync
            await self.db.rollback()
            return
        pr = latest
        if merge_title is not None:
            pr.github_sync_merge_title = merge_title
        gh_result = await self._get_github_token(project_id)
        if gh_result is None:
            self._mark_github_sync_not_configured(pr)
            await self.db.commit()
            await self._refresh_pr_for_response(pr)
            return

        attempt_id = self._mark_github_sync_pending(pr, gh_result[0])
        intent = self._github_sync_intent(pr, desired_state=desired_state)
        pull_request_id = pr.id
        pull_request_number = pr.pr_number
        generation = pr.github_sync_generation
        # This commit is intentionally before network I/O so clients can see
        # the complete local intent before any remote mutation.
        await self.db.commit()
        await self._perform_github_sync(
            pr,
            gh_result,
            attempt_id=attempt_id,
            generation=generation,
            intent=intent,
            pull_request_id=pull_request_id,
            pull_request_number=pull_request_number,
        )

    async def _perform_github_sync(
        self,
        pr: PullRequest,
        gh_result: tuple[GitHubIntegration, str],
        *,
        attempt_id: uuid.UUID,
        generation: int,
        desired_state: GitHubPRIntentState | None = None,
        intent: GitHubPRSyncIntent | None = None,
        pull_request_id: UUID | None = None,
        pull_request_number: int | None = None,
        repair_budget: int = 3,
    ) -> None:
        integration, token = gh_result
        intent = intent or self._github_sync_intent(pr, desired_state=desired_state)
        pull_request_id = pull_request_id or pr.id
        pull_request_number = pull_request_number or pr.pr_number
        try:
            gh_pr = await self.github_reconciler.reconcile(
                token=token,
                owner=integration.repo_owner,
                repo=integration.repo_name,
                intent=intent,
            )
        except Exception as exc:
            # Exception messages can contain request or credential material.
            # Log only the class and local identifiers; expose a fixed message.
            logger.warning(
                "GitHub PR synchronization failed for pull_request_id=%s pr=%s error_type=%s",
                pull_request_id,
                pull_request_number,
                type(exc).__name__,
            )
            finished = await self._finish_github_sync(
                pr,
                attempt_id,
                pull_request_id=pull_request_id,
                generation=generation,
                sync_status=GitHubSyncStatus.FAILED,
                message=self.GITHUB_SYNC_FAILED_MESSAGE,
            )
        else:
            finished = await self._finish_github_sync(
                pr,
                attempt_id,
                pull_request_id=pull_request_id,
                generation=generation,
                sync_status=GitHubSyncStatus.SYNCED,
                github_pr_number=gh_pr.number,
                github_pr_url=gh_pr.html_url,
                github_repo_owner=integration.repo_owner,
                github_repo_name=integration.repo_name,
            )

        if not finished and repair_budget > 0:
            # A stale remote side effect may have landed last; boundedly replay
            # the newest durable intent instead of discarding only its receipt.
            await self._repair_superseded_github_sync(pull_request_id, repair_budget - 1)

    async def _mirror_pull_request_to_github(
        self,
        pr: PullRequest,
        integration: GitHubIntegration,
        token: str,
        *,
        desired_state: GitHubPRIntentState,
    ) -> GitHubPR:
        """Compatibility seam for focused tests and downstream extensions."""
        return await self.github_reconciler.reconcile(
            token=token,
            owner=integration.repo_owner,
            repo=integration.repo_name,
            intent=self._github_sync_intent(pr, desired_state=desired_state),
        )

    async def _verified_stored_github_pr(
        self,
        pr: PullRequest,
        integration: GitHubIntegration,
        token: str,
    ) -> GitHubPR | None:
        """Return the stored mirror only after repository/head/base verification."""
        if pr.github_pr_number is None:
            return None
        if (
            pr.github_integration_id not in (None, integration.id)
            or pr.github_repo_owner not in (None, integration.repo_owner)
            or pr.github_repo_name not in (None, integration.repo_name)
        ):
            return None
        mirror = await self.github_service.get_pull_request_or_none(
            token=token,
            owner=integration.repo_owner,
            repo=integration.repo_name,
            pr_number=pr.github_pr_number,
        )
        if mirror is None:
            return None
        if mirror.head_ref != pr.source_branch or mirror.base_ref != pr.target_branch:
            return None
        return mirror

    def _github_sync_intent(
        self,
        pr: PullRequest,
        *,
        desired_state: GitHubPRIntentState | None = None,
    ) -> GitHubPRSyncIntent:
        state = desired_state or cast(GitHubPRIntentState, pr.status)
        return GitHubPRSyncIntent(
            title=pr.title,
            body=pr.description,
            head=pr.source_branch,
            base=pr.target_branch,
            state=state,
            merge_title=pr.github_sync_merge_title,
            stored_number=pr.github_pr_number,
            stored_repo_owner=pr.github_repo_owner,
            stored_repo_name=pr.github_repo_name,
        )

    def _mark_github_sync_pending(
        self,
        pr: PullRequest,
        integration: GitHubIntegration | None = None,
    ) -> uuid.UUID:
        attempt_id = uuid.uuid4()
        generation = getattr(pr, "github_sync_generation", 0)
        pr.github_sync_generation = generation + 1 if isinstance(generation, int) else 1
        if integration is not None:
            previous_integration_id = getattr(pr, "github_integration_id", None)
            previous_owner = getattr(pr, "github_repo_owner", None)
            previous_repo = getattr(pr, "github_repo_name", None)
            if (
                previous_integration_id is not None
                or previous_owner is not None
                or previous_repo is not None
            ) and (
                previous_integration_id not in (None, integration.id)
                or previous_owner != integration.repo_owner
                or previous_repo != integration.repo_name
            ):
                pr.github_pr_number = None
                pr.github_pr_url = None
            pr.github_integration_id = integration.id
            pr.github_repo_owner = integration.repo_owner
            pr.github_repo_name = integration.repo_name
        pr.github_sync_status = GitHubSyncStatus.PENDING.value
        pr.github_sync_last_attempted_at = datetime.now(UTC)
        pr.github_sync_message = None
        pr.github_sync_attempt_id = attempt_id
        return attempt_id

    def _mark_github_sync_not_configured(self, pr: PullRequest) -> None:
        pr.github_sync_status = GitHubSyncStatus.NOT_CONFIGURED.value
        pr.github_sync_last_attempted_at = datetime.now(UTC)
        pr.github_sync_message = None
        pr.github_sync_attempt_id = None

    async def _finish_github_sync(
        self,
        pr: PullRequest,
        attempt_id: uuid.UUID,
        *,
        sync_status: GitHubSyncStatus,
        message: str | None = None,
        github_pr_number: int | None = None,
        github_pr_url: str | None = None,
        github_repo_owner: str | None = None,
        github_repo_name: str | None = None,
        generation: int | None = None,
        pull_request_id: UUID | None = None,
    ) -> bool:
        """Complete an attempt only if it still owns the per-PR claim."""
        values: dict[str, Any] = {
            "github_sync_status": sync_status.value,
            "github_sync_message": message,
            "github_sync_attempt_id": None,
        }
        if github_pr_number is not None:
            values["github_pr_number"] = github_pr_number
        if github_pr_url is not None:
            values["github_pr_url"] = github_pr_url
        if github_repo_owner is not None:
            values["github_repo_owner"] = github_repo_owner
        if github_repo_name is not None:
            values["github_repo_name"] = github_repo_name
        conditions = [
            PullRequest.id == (pull_request_id or pr.id),
            PullRequest.github_sync_attempt_id == attempt_id,
        ]
        if generation is not None:
            conditions.append(PullRequest.github_sync_generation == generation)
        result = cast(
            CursorResult[Any],
            await self.db.execute(
                update(PullRequest)
                .where(*conditions)
                .values(**values)
                .execution_options(synchronize_session=False)
            ),
        )
        await self.db.commit()
        if result.rowcount == 0:
            # A newer retry owns the receipt. Its result is authoritative.
            await self._refresh_pr_for_response(pr)
            return False
        for key, value in values.items():
            setattr(pr, key, value)
        await self._refresh_pr_for_response(pr)
        return True

    async def _refresh_pr_for_response(self, pr: PullRequest) -> None:
        """Reload committed columns and response relationships after expiration."""
        await self.db.refresh(pr)
        await self.db.refresh(pr, ["reviews", "comments"])

    async def _repair_superseded_github_sync(
        self,
        pull_request_id: UUID,
        repair_budget: int,
    ) -> None:
        """Boundedly replay the latest durable row after a stale side effect."""
        result = await self.db.execute(
            select(PullRequest).where(PullRequest.id == pull_request_id).with_for_update()
        )
        latest = result.scalar_one_or_none()
        if latest is None:
            await self.db.rollback()
            return
        gh_result = await self._get_github_token(latest.project_id)
        if gh_result is None:
            self._mark_github_sync_not_configured(latest)
            await self.db.commit()
            await self._refresh_pr_for_response(latest)
            return
        attempt_id = self._mark_github_sync_pending(latest, gh_result[0])
        intent = self._github_sync_intent(latest)
        pull_request_id = latest.id
        pull_request_number = latest.pr_number
        generation = latest.github_sync_generation
        await self.db.commit()
        await self._perform_github_sync(
            latest,
            gh_result,
            attempt_id=attempt_id,
            generation=generation,
            intent=intent,
            pull_request_id=pull_request_id,
            pull_request_number=pull_request_number,
            repair_budget=repair_budget,
        )

    async def _mark_pull_request_open_already_locked(
        self, project_id: UUID, pr: PullRequest
    ) -> None:
        """Enforce the one-open-source invariant before exposing a reopen."""
        conflict_result = await self.db.execute(
            select(PullRequest.id)
            .where(
                PullRequest.project_id == project_id,
                PullRequest.source_branch == pr.source_branch,
                PullRequest.status == PRStatus.OPEN.value,
                PullRequest.id != pr.id,
            )
            .limit(1)
        )
        if conflict_result.scalar_one_or_none() is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Another open pull request already exists for this source branch",
            )

        pr.status = PRStatus.OPEN.value
        try:
            await self.db.flush()
        except IntegrityError as exc:
            await self.db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Another open pull request already exists for this source branch",
            ) from exc

    async def merge_pull_request(
        self,
        project_id: UUID,
        pr_number: int,
        merge_request: PRMergeRequest,
        user: CurrentUser,
        *,
        system_auto_accept: bool = False,
    ) -> PRMergeResponse:
        """Merge a pull request.

        ``system_auto_accept`` is an internal-only authorization seam for the
        quiet-period worker. It is fail-closed unless the caller also supplies
        the reserved system actor; HTTP routes never set this flag.
        """
        project = await self._get_project(project_id)
        pr = await self._get_pr(project_id, pr_number)

        if system_auto_accept:
            if user.id != SYSTEM_AUTO_ACCEPT_ACTOR:
                raise RuntimeError("System auto-accept requires the reserved system actor")
        else:
            # Only admin or owner can merge through the interactive path.
            user_role = self._get_user_role(project, user)
            if user_role not in ("owner", "admin"):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Only admins and owners can merge pull requests",
                )

        return await self._merge_authorized_pull_request(
            project, pr, merge_request, user, system_auto_accept=system_auto_accept
        )

    async def _merge_pull_request_for_suggestion(
        self,
        project_id: UUID,
        pr_number: int,
        merge_request: PRMergeRequest,
        user: CurrentUser,
    ) -> PRMergeResponse:
        """Internal merge authorized by the suggestion reviewer policy.

        Provisional editor approval policy: only the role gate differs from
        interactive PR merge; recorded PR approvals are still required.
        """
        from ontokit.services.suggestion_service import SuggestionService

        project = await SuggestionService(self.db, self.git_service)._verify_reviewer_access(
            project_id, user
        )
        pr = await self._get_pr(project_id, pr_number)
        return await self._merge_authorized_pull_request(project, pr, merge_request, user)

    async def _merge_authorized_pull_request(
        self,
        project: Project,
        pr: PullRequest,
        merge_request: PRMergeRequest,
        user: CurrentUser,
        *,
        system_auto_accept: bool = False,
    ) -> PRMergeResponse:
        """Apply the shared merge checks and effects after caller authorization."""
        project_id = project.id
        pr_number = pr.pr_number
        if pr.status != PRStatus.OPEN.value:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Pull request is not open",
            )

        # Check approval requirements
        approval_count = sum(1 for r in pr.reviews if r.status == ReviewStatus.APPROVED.value)
        if not system_auto_accept and approval_count < project.pr_approval_required:
            raise GuidedHTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Pull request requires {project.pr_approval_required} approvals, but has {approval_count}",
                code="approvals_required",
                message="This pull request needs more approvals before it can be merged.",
                recovery="Obtain the required reviews before attempting to merge.",
            )

        # Hold the target branch from the ref move through the commit that
        # records the merge. Change-history reconciliation takes the same lock,
        # so it attributes the merge commit to this pull request's author.
        async with branch_write_lock(self.db, project_id, pr.target_branch):
            # Capture commit hashes before merge
            branches = self.git_service.list_branches(project_id)
            branch_map = {b.name: b for b in branches}

            base_commit_hash = None
            head_commit_hash = None
            if pr.target_branch in branch_map:
                base_commit_hash = branch_map[pr.target_branch].commit_hash
            if pr.source_branch in branch_map:
                head_commit_hash = branch_map[pr.source_branch].commit_hash

            # Perform merge in local git
            merge_message = (
                merge_request.merge_message or f"Merge pull request #{pr_number}: {pr.title}"
            )
            author_name, author_email = await resolve_commit_author(self.db, user)
            merge_result = self.git_service.merge_branch(
                project_id=project_id,
                source=pr.source_branch,
                target=pr.target_branch,
                message=merge_message,
                author_name=author_name,
                author_email=author_email,
            )

            if not merge_result.success:
                # Release the transaction-scoped branch lock with the refusal.
                await self.db.rollback()
                raise GuidedHTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Merge failed: {merge_result.message}",
                    code="merge_failed",
                    message="The pull request could not be merged.",
                    recovery="Review the current branches and merge result, resolving any reported conflicts before trying again.",
                )

            # Update PR status and store commit hashes
            pr.status = PRStatus.MERGED.value
            pr.merged_by = user.id
            merged_at = datetime.now(UTC)
            pr.merged_at = merged_at
            pr.merge_commit_hash = merge_result.merge_commit_hash
            pr.base_commit_hash = base_commit_hash
            pr.head_commit_hash = head_commit_hash

            # Delete source branch if requested
            if merge_request.delete_source_branch:
                try:
                    self.git_service.delete_branch(project_id, pr.source_branch)
                    # Clean up branch metadata
                    await self.db.execute(
                        sa_delete(BranchMetadata).where(
                            BranchMetadata.project_id == project_id,
                            BranchMetadata.branch_name == pr.source_branch,
                        )
                    )
                except Exception as e:
                    logger.warning(f"Failed to delete source branch: {e}")

            # Persist the authoritative local merge and its replayable GitHub title
            # before the best-effort remote operation.
            pr.github_sync_merge_title = merge_message
            await self.db.commit()
        if merge_result.merge_commit_hash != base_commit_hash:
            await enqueue_change_history(project_id, pr.target_branch)
        await self.db.refresh(pr)
        await self._sync_pull_request_to_github(
            project_id,
            pr,
            merge_title=merge_message,
        )

        # Notify PR author that their PR was merged
        if pr.author_id != user.id:
            notif = NotificationService(self.db)
            await notif.create_notification(
                user_id=pr.author_id,
                notification_type="pr_merged",
                title=f"PR #{pr_number}: {pr.title} was merged",
                project_id=project_id,
                project_name=project.name,
                target_id=str(pr.id),
            )
            await self.db.commit()

        return PRMergeResponse(
            success=True,
            message="Pull request merged successfully",
            merged_at=merged_at,
            merge_commit_hash=merge_result.merge_commit_hash,
        )

    # Reviews

    async def create_review(
        self, project_id: UUID, pr_number: int, review_create: ReviewCreate, user: CurrentUser
    ) -> ReviewResponse:
        """Create a review on a pull request."""
        project = await self._get_project(project_id)

        if not self._can_view(project, user):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You don't have access to this project",
            )

        pr = await self._get_pr(project_id, pr_number)

        # Only admin or owner can approve or request changes
        user_role = self._get_user_role(project, user)
        if review_create.status in ("approved", "changes_requested") and user_role not in (
            "owner",
            "admin",
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only admins and owners can approve or request changes",
            )

        if pr.status != PRStatus.OPEN.value:
            raise GuidedHTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot review a closed or merged pull request",
                code="pull_request_not_open",
                message="This pull request is no longer open for review.",
                recovery="Refresh the pull request and check whether it is closed or merged.",
            )

        # Create review
        db_review = PullRequestReview(
            pull_request_id=pr.id,
            reviewer_id=user.id,
            status=review_create.status,
            body=review_create.body,
        )
        self.db.add(db_review)

        is_reviewer = user.is_superadmin or user_role in ("owner", "admin", "editor")
        is_objection = review_create.status == ReviewStatus.CHANGES_REQUESTED.value or (
            review_create.status == ReviewStatus.COMMENTED.value
            and is_reviewer
            and user.id != pr.author_id
        )
        if is_objection:
            await self._halt_linked_suggestion_auto_accept(pr.id)

        # Sync with GitHub if integration exists
        if pr.github_pr_number:
            gh_result = await self._get_github_token(project_id)
            if gh_result:
                github_integration, token = gh_result
                try:
                    mirror = await self._verified_stored_github_pr(pr, github_integration, token)
                    if mirror is None:
                        raise RuntimeError("Stored GitHub pull request is not a verified mirror")
                    # Map status to GitHub event
                    event_map = {
                        "approved": "APPROVE",
                        "changes_requested": "REQUEST_CHANGES",
                        "commented": "COMMENT",
                    }
                    gh_review = await self.github_service.create_review(
                        token=token,
                        owner=github_integration.repo_owner,
                        repo=github_integration.repo_name,
                        pr_number=mirror.number,
                        event=event_map.get(review_create.status, "COMMENT"),
                        body=review_create.body,
                    )
                    db_review.github_review_id = gh_review.id
                except Exception as e:
                    logger.warning(f"Failed to create GitHub review: {e}")

        await self.db.commit()
        await self.db.refresh(db_review)

        # Notify PR author about the review
        if pr.author_id != user.id:
            status_label = {
                "approved": "approved",
                "changes_requested": "requested changes on",
                "commented": "commented on",
            }.get(review_create.status, "reviewed")
            notif = NotificationService(self.db)
            await notif.create_notification(
                user_id=pr.author_id,
                notification_type="pr_review",
                title=f"{user.name or user.id} {status_label} PR #{pr_number}: {pr.title}",
                body=review_create.body[:200] if review_create.body else None,
                project_id=project_id,
                project_name=project.name,
                target_id=str(pr.id),
            )
            await self.db.commit()

        return self._to_review_response(db_review)

    async def list_reviews(
        self, project_id: UUID, pr_number: int, user: CurrentUser | None
    ) -> ReviewListResponse:
        """List reviews for a pull request."""
        project = await self._get_project(project_id)

        if not self._can_view(project, user):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You don't have access to this project",
            )

        pr = await self._get_pr(project_id, pr_number)

        items = [self._to_review_response(r) for r in pr.reviews]
        return ReviewListResponse(items=items, total=len(items))

    # Comments

    async def _validate_comment_parent(self, pr_id: UUID, parent_id: UUID) -> None:
        """Verify that a reply fits within the depth limit of its original thread."""
        for _ in range(MAX_COMMENT_REPLY_DEPTH):
            result = await self.db.execute(
                select(PullRequestComment).where(
                    PullRequestComment.id == parent_id,
                    PullRequestComment.pull_request_id == pr_id,
                )
            )
            parent = result.scalar_one_or_none()
            if parent is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Parent comment not found",
                )
            if parent.parent_id is None:
                return
            parent_id = parent.parent_id

        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Replies cannot exceed {MAX_COMMENT_REPLY_DEPTH} levels below a root comment",
        )

    async def create_comment(
        self, project_id: UUID, pr_number: int, comment_create: CommentCreate, user: CurrentUser
    ) -> CommentResponse:
        """Create a comment on a pull request."""
        project = await self._get_project(project_id)
        pr = await self._get_pr(project_id, pr_number, load_related=False)

        if not self._can_view(project, user):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You don't have access to this project",
            )

        if comment_create.parent_id is not None:
            await self._validate_comment_parent(pr.id, comment_create.parent_id)

        # Create comment
        db_comment = PullRequestComment(
            pull_request_id=pr.id,
            author_id=user.id,
            author_name=user.name,
            author_email=user.email,
            body=comment_create.body,
            parent_id=comment_create.parent_id,
        )
        self.db.add(db_comment)

        if user.id != pr.author_id and (
            user.is_superadmin or self._get_user_role(project, user) in ("owner", "admin", "editor")
        ):
            await self._halt_linked_suggestion_auto_accept(pr.id)

        # Sync with GitHub if integration exists (only for top-level comments)
        if not comment_create.parent_id and pr.github_pr_number:
            gh_result = await self._get_github_token(project_id)
            if gh_result:
                github_integration, token = gh_result
                try:
                    mirror = await self._verified_stored_github_pr(pr, github_integration, token)
                    if mirror is None:
                        raise RuntimeError("Stored GitHub pull request is not a verified mirror")
                    gh_comment = await self.github_service.create_comment(
                        token=token,
                        owner=github_integration.repo_owner,
                        repo=github_integration.repo_name,
                        pr_number=mirror.number,
                        body=comment_create.body,
                    )
                    db_comment.github_comment_id = gh_comment.id
                except Exception as e:
                    logger.warning(f"Failed to create GitHub comment: {e}")

        await self.db.commit()
        await self.db.refresh(db_comment)

        return self._to_comment_response(db_comment)

    async def list_comments(
        self, project_id: UUID, pr_number: int, user: CurrentUser | None
    ) -> CommentListResponse:
        """List comments for a pull request."""
        project = await self._get_project(project_id)

        if not self._can_view(project, user):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You don't have access to this project",
            )

        pr = await self._get_pr(project_id, pr_number, load_related=False)

        result = await self.db.execute(
            select(PullRequestComment)
            .where(PullRequestComment.pull_request_id == pr.id)
            .order_by(PullRequestComment.created_at.asc(), PullRequestComment.id.asc())
        )

        comments = {row.id: self._to_comment_response(row) for row in result.scalars().all()}
        children: dict[UUID, list[CommentResponse]] = defaultdict(list)
        pending: list[tuple[CommentResponse, int]] = []
        for comment in comments.values():
            if comment.parent_id is not None and comment.parent_id in comments:
                children[comment.parent_id].append(comment)
            else:
                pending.append((comment, 0))

        nested_ids: set[UUID] = set()
        while pending:
            comment, depth = pending.pop()
            replies = children.get(comment.id, [])
            if depth == MAX_COMMENT_REPLY_DEPTH:
                pending.extend((reply, 0) for reply in replies)
            else:
                comment.replies.extend(replies)
                nested_ids.update(reply.id for reply in replies)
                pending.extend((reply, depth + 1) for reply in replies)

        items = [comment for comment in comments.values() if comment.id not in nested_ids]
        return CommentListResponse(items=items, total=len(items))

    async def update_comment(
        self,
        project_id: UUID,
        pr_number: int,
        comment_id: UUID,
        comment_update: CommentUpdate,
        user: CurrentUser,
    ) -> CommentResponse:
        """Update a comment."""
        await self._get_project(project_id)
        pr = await self._get_pr(project_id, pr_number, load_related=False)

        result = await self.db.execute(
            select(PullRequestComment)
            .options(
                selectinload(
                    PullRequestComment.replies, recursion_depth=MAX_COMMENT_REPLY_DEPTH - 1
                )
            )
            .where(
                PullRequestComment.id == comment_id,
                PullRequestComment.pull_request_id == pr.id,
            )
        )
        comment = result.scalar_one_or_none()

        if not comment:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Comment not found",
            )

        # Only author can update their comment
        if comment.author_id != user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You can only edit your own comments",
            )

        comment.body = comment_update.body
        await self.db.commit()
        await self.db.refresh(comment, ["updated_at"])

        return self._to_comment_response(comment, remaining_depth=MAX_COMMENT_REPLY_DEPTH)

    async def delete_comment(
        self, project_id: UUID, pr_number: int, comment_id: UUID, user: CurrentUser
    ) -> None:
        """Delete a comment."""
        project = await self._get_project(project_id)
        pr = await self._get_pr(project_id, pr_number)

        result = await self.db.execute(
            select(PullRequestComment).where(
                PullRequestComment.id == comment_id,
                PullRequestComment.pull_request_id == pr.id,
            )
        )
        comment = result.scalar_one_or_none()

        if not comment:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Comment not found",
            )

        # Only author, admin, or owner can delete
        user_role = self._get_user_role(project, user)
        if comment.author_id != user.id and user_role not in ("owner", "admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You can only delete your own comments",
            )

        await self.db.delete(comment)
        await self.db.commit()

    # Branches

    async def list_branches(self, project_id: UUID, user: CurrentUser | None) -> BranchListResponse:
        """List branches for a project."""
        project = await self._get_project(project_id)

        if not self._can_view(project, user):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You don't have access to this project",
            )

        branches = self.git_service.list_branches(project_id)
        current = self.git_service.get_current_branch(project_id)
        default = self.git_service.get_default_branch(project_id)

        items = [
            BranchInfo(
                name=b.name,
                is_current=b.is_current,
                is_default=b.is_default,
                commit_hash=b.commit_hash,
                commit_message=b.commit_message,
                commit_date=b.commit_date,
                commits_ahead=b.commits_ahead,
                commits_behind=b.commits_behind,
            )
            for b in branches
        ]

        return BranchListResponse(
            items=items,
            current_branch=current,
            default_branch=default,
        )

    async def create_branch(
        self, project_id: UUID, branch_create: BranchCreate, user: CurrentUser
    ) -> BranchInfo:
        """Create a new branch."""
        project = await self._get_project(project_id)
        user_role = self._get_user_role(project, user)

        if user_role not in ("owner", "admin", "editor"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only editors and above can create branches",
            )

        from_branch = branch_create.from_branch or self.git_service.get_current_branch(project_id)

        try:
            branch_info = self.git_service.create_branch(
                project_id, branch_create.name, from_branch
            )
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(e),
            ) from e

        return BranchInfo(
            name=branch_info.name,
            is_current=branch_info.is_current,
            is_default=branch_info.is_default,
            commit_hash=branch_info.commit_hash,
            commit_message=branch_info.commit_message,
            commit_date=branch_info.commit_date,
            commits_ahead=branch_info.commits_ahead,
            commits_behind=branch_info.commits_behind,
        )

    async def switch_branch(
        self, project_id: UUID, branch_name: str, user: CurrentUser
    ) -> BranchInfo:
        """Switch to a different branch."""
        project = await self._get_project(project_id)
        user_role = self._get_user_role(project, user)

        if user_role not in ("owner", "admin", "editor"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only editors and above can switch branches",
            )

        try:
            branch_info = self.git_service.switch_branch(project_id, branch_name)
        except KeyError as e:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Branch '{branch_name}' not found",
            ) from e
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(e),
            ) from e

        return BranchInfo(
            name=branch_info.name,
            is_current=branch_info.is_current,
            is_default=branch_info.is_default,
            commit_hash=branch_info.commit_hash,
            commit_message=branch_info.commit_message,
            commit_date=branch_info.commit_date,
            commits_ahead=branch_info.commits_ahead,
            commits_behind=branch_info.commits_behind,
        )

    # PR Commits and Diff

    async def get_pr_commits(
        self, project_id: UUID, pr_number: int, user: CurrentUser | None
    ) -> PRCommitListResponse:
        """Get commits for a pull request."""
        project = await self._get_project(project_id)

        if not self._can_view(project, user):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You don't have access to this project",
            )

        pr = await self._get_pr(project_id, pr_number)

        # For merged PRs with stored commit hashes, use those
        # Otherwise fall back to branch names (for open PRs)
        if pr.status == PRStatus.MERGED.value and pr.base_commit_hash and pr.head_commit_hash:
            from_ref = pr.base_commit_hash
            to_ref = pr.head_commit_hash
        else:
            from_ref = pr.target_branch
            to_ref = pr.source_branch

        # Get commits between target and source
        try:
            commits = self.git_service.get_commits_between(project_id, from_ref, to_ref)
        except ValueError:
            # If we can't get commits (e.g., branch deleted, no stored hashes)
            commits = []

        items = [
            PRCommit(
                hash=c.hash,
                short_hash=c.short_hash,
                message=c.message,
                author_name=c.author_name,
                author_email=c.author_email,
                timestamp=datetime.fromisoformat(c.timestamp),
            )
            for c in commits
        ]

        return PRCommitListResponse(items=items, total=len(items))

    async def get_pr_diff(
        self, project_id: UUID, pr_number: int, user: CurrentUser | None
    ) -> PRDiffResponse:
        """Get diff for a pull request."""
        project = await self._get_project(project_id)

        if not self._can_view(project, user):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You don't have access to this project",
            )

        pr = await self._get_pr(project_id, pr_number)

        # For merged PRs with stored commit hashes, use those
        # Otherwise fall back to branch names (for open PRs)
        if pr.status == PRStatus.MERGED.value and pr.base_commit_hash and pr.head_commit_hash:
            from_ref = pr.base_commit_hash
            to_ref = pr.head_commit_hash
        else:
            from_ref = pr.target_branch
            to_ref = pr.source_branch

        # Get diff between target and source
        try:
            diff_info = self.git_service.diff_versions(project_id, from_ref, to_ref)
        except ValueError as e:
            # Branch may have been deleted after merge without stored hashes
            if pr.status == PRStatus.MERGED.value:
                # Return empty diff for merged PRs with deleted branches
                return PRDiffResponse(
                    files=[],
                    total_additions=0,
                    total_deletions=0,
                    files_changed=0,
                )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Cannot compute diff: {e}",
            ) from e

        # Map change types
        change_type_map = {
            "A": "added",
            "M": "modified",
            "D": "deleted",
            "R": "renamed",
        }

        files = []
        for change in diff_info.changes:
            change_type = change_type_map.get(change.change_type, "modified")
            files.append(
                PRFileChange(
                    path=change.path,
                    change_type=change_type,  # type: ignore
                    old_path=change.old_path,
                    additions=change.additions,
                    deletions=change.deletions,
                    patch=change.patch,
                )
            )

        return PRDiffResponse(
            files=files,
            total_additions=diff_info.total_additions,
            total_deletions=diff_info.total_deletions,
            files_changed=diff_info.files_changed,
        )

    # GitHub Integration

    async def get_github_integration(
        self, project_id: UUID, user: CurrentUser
    ) -> GitHubIntegrationResponse | None:
        """Get GitHub integration for a project."""
        project = await self._get_project(project_id)
        user_role = self._get_user_role(project, user)

        if user_role not in ("owner", "admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only admins and owners can view GitHub integration",
            )

        integration = await self._get_github_integration(project_id)
        if not integration:
            return None

        return self._to_github_integration_response(integration)

    async def _sync_remote_config_for_webhooks(
        self,
        project_id: UUID,
        integration: GitHubIntegration,
        webhooks_enabled: bool,
    ) -> None:
        """Create or update RemoteSyncConfig when webhook state changes."""
        result = await self.db.execute(
            select(RemoteSyncConfig).where(RemoteSyncConfig.project_id == project_id)
        )
        sync_config = result.scalar_one_or_none()

        if webhooks_enabled:
            if sync_config is None:
                sync_config = RemoteSyncConfig(
                    project_id=project_id,
                    repo_owner=integration.repo_owner,
                    repo_name=integration.repo_name,
                    branch=integration.default_branch or "main",
                    file_path=integration.ontology_file_path or "",
                    frequency="webhook",
                    enabled=True,
                    update_mode="review_required",
                )
                self.db.add(sync_config)
            else:
                sync_config.frequency = "webhook"
                sync_config.enabled = True
        else:
            if sync_config is not None and sync_config.frequency == "webhook":
                sync_config.frequency = "manual"

    async def create_github_integration(
        self,
        project_id: UUID,
        integration_create: GitHubIntegrationCreate,
        user: CurrentUser,
    ) -> GitHubIntegrationResponse:
        """Create GitHub integration for a project."""
        project = await self._get_project(project_id)
        require_user_managed_project(project)

        if project.owner_id != user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the owner can setup GitHub integration",
            )

        # Check if integration already exists
        existing = await self._get_github_integration(project_id)
        if existing:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="GitHub integration already exists. Delete it first to reconfigure.",
            )

        # Generate webhook secret only if webhooks are enabled
        webhook_secret = secrets.token_urlsafe(32) if integration_create.webhooks_enabled else None

        # Create integration
        db_integration = GitHubIntegration(
            project_id=project_id,
            repo_owner=integration_create.repo_owner,
            repo_name=integration_create.repo_name,
            installation_id=None,
            webhook_secret=webhook_secret,
            connected_by_user_id=user.id,
            webhooks_enabled=integration_create.webhooks_enabled,
            default_branch=integration_create.default_branch,
            ontology_file_path=integration_create.ontology_file_path,
            turtle_file_path=integration_create.turtle_file_path,
        )
        self.db.add(db_integration)

        # Setup remote in git repository
        remote_url = (
            f"https://github.com/{integration_create.repo_owner}/{integration_create.repo_name}.git"
        )
        self.git_service.setup_remote(project_id, remote_url)

        # Auto-create remote sync config when webhooks are enabled
        if integration_create.webhooks_enabled:
            await self._sync_remote_config_for_webhooks(
                project_id, db_integration, webhooks_enabled=True
            )

        await self.db.commit()
        await self.db.refresh(db_integration)

        return self._to_github_integration_response(db_integration)

    async def update_github_integration(
        self,
        project_id: UUID,
        integration_update: GitHubIntegrationUpdate,
        user: CurrentUser,
    ) -> GitHubIntegrationResponse:
        """Update GitHub integration settings."""
        project = await self._get_project(project_id)
        require_user_managed_project(project)

        if project.owner_id != user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the owner can update GitHub integration",
            )

        integration = await self._get_github_integration(project_id)
        if not integration:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="GitHub integration not found",
            )

        if integration_update.default_branch is not None:
            integration.default_branch = integration_update.default_branch
        if integration_update.sync_enabled is not None:
            integration.sync_enabled = integration_update.sync_enabled
        if integration_update.webhooks_enabled is not None:
            integration.webhooks_enabled = integration_update.webhooks_enabled
            # Generate webhook secret if enabling webhooks and none exists
            if integration_update.webhooks_enabled and not integration.webhook_secret:
                integration.webhook_secret = secrets.token_urlsafe(32)
            # Clear hook ID when disabling webhooks
            if not integration_update.webhooks_enabled:
                integration.github_hook_id = None

            # Auto-create/update remote sync config
            await self._sync_remote_config_for_webhooks(
                project_id, integration, integration_update.webhooks_enabled
            )

        await self.db.commit()
        await self.db.refresh(integration)

        return self._to_github_integration_response(integration)

    async def get_webhook_secret(
        self, project_id: UUID, user: CurrentUser
    ) -> dict[str, str | None]:
        """Retrieve the webhook secret for a project's GitHub integration."""
        project = await self._get_project(project_id)

        if project.owner_id != user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the owner can view the webhook secret",
            )

        integration = await self._get_github_integration(project_id)
        if not integration:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="GitHub integration not found",
            )

        if not integration.webhooks_enabled:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Webhooks are not enabled for this integration",
            )

        return {
            "webhook_secret": integration.webhook_secret,
            "webhook_url": f"/api/v1/webhooks/github/{project_id}",
        }

    async def setup_or_detect_webhook(self, project_id: UUID, user: CurrentUser) -> dict[str, Any]:
        """Auto-detect or auto-create a GitHub webhook for the project.

        Returns a dict with status, github_hook_id, and message.
        """
        from ontokit.core.config import settings

        project = await self._get_project(project_id)
        require_user_managed_project(project)
        if project.owner_id != user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the owner can setup webhooks",
            )

        integration = await self._get_github_integration(project_id)
        if not integration:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="GitHub integration not found",
            )

        if not integration.webhooks_enabled:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Webhooks are not enabled",
            )

        # Get user's PAT
        result = await self.db.execute(
            select(UserGitHubToken).where(UserGitHubToken.user_id == user.id)
        )
        token_record = result.scalar_one_or_none()
        if not token_record:
            return {
                "status": "no_token",
                "github_hook_id": None,
                "message": "No GitHub token configured. Connect your GitHub account in Settings.",
            }

        pat = decrypt_token(token_record.encrypted_token)
        scopes = token_record.token_scopes or ""

        webhook_url = f"{settings.api_base_url}/api/v1/projects/webhooks/github/{project_id}"

        # Try to detect existing hook
        if self.github_service.has_hook_read_scope(scopes):
            try:
                existing = await self.github_service.find_hook_by_url(
                    pat, integration.repo_owner, integration.repo_name, webhook_url
                )
                if existing:
                    hook_id = existing.get("id")
                    integration.github_hook_id = hook_id
                    await self.db.commit()
                    return {
                        "status": "configured",
                        "github_hook_id": hook_id,
                        "message": "Existing webhook detected on GitHub.",
                    }
            except Exception:
                logger.warning("Failed to list hooks on GitHub", exc_info=True)

            # Try to create if we have write scope
            if self.github_service.has_hook_write_scope(scopes):
                # GitHub rejects localhost URLs — can't auto-create in dev
                if "localhost" in webhook_url or "127.0.0.1" in webhook_url:
                    return {
                        "status": "manual_required",
                        "github_hook_id": None,
                        "message": "Cannot auto-create webhooks with a localhost URL. "
                        "Set API_BASE_URL to a publicly reachable address, "
                        "or configure the webhook manually on GitHub.",
                    }

                if not integration.webhook_secret:
                    integration.webhook_secret = secrets.token_urlsafe(32)

                try:
                    created = await self.github_service.create_repo_hook(
                        pat,
                        integration.repo_owner,
                        integration.repo_name,
                        webhook_url,
                        integration.webhook_secret,
                    )
                    hook_id = created.get("id")
                    integration.github_hook_id = hook_id
                    await self.db.commit()
                    return {
                        "status": "created",
                        "github_hook_id": hook_id,
                        "message": "Webhook auto-created on GitHub.",
                    }
                except Exception as exc:
                    logger.warning("Failed to create hook on GitHub: %s", exc, exc_info=True)
                    return {
                        "status": "error",
                        "github_hook_id": None,
                        "message": f"Failed to create webhook on GitHub: {exc}",
                    }

            # Has read but not write
            return {
                "status": "manual_required",
                "github_hook_id": None,
                "message": "Your token can read hooks but not create them. "
                "Add the admin:repo_hook scope or configure the webhook manually.",
            }

        # No hook scopes at all
        return {
            "status": "no_scope",
            "github_hook_id": None,
            "message": "Your token lacks the admin:repo_hook scope. "
            "Add it to auto-configure webhooks, or set up the webhook manually.",
        }

    async def delete_github_integration(self, project_id: UUID, user: CurrentUser) -> None:
        """Delete GitHub integration for a project."""
        project = await self._get_project(project_id)
        require_user_managed_project(project)

        if project.owner_id != user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the owner can delete GitHub integration",
            )

        integration = await self._get_github_integration(project_id)
        if not integration:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="GitHub integration not found",
            )

        await self.db.delete(integration)
        await self.db.commit()

    # PR Settings

    async def get_pr_settings(self, project_id: UUID, user: CurrentUser) -> PRSettingsResponse:
        """Get PR workflow settings for a project."""
        project = await self._get_project(project_id)
        user_role = self._get_user_role(project, user)

        if user_role not in ("owner", "admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only admins and owners can view PR settings",
            )

        integration = await self._get_github_integration(project_id)
        github_resp = self._to_github_integration_response(integration) if integration else None

        return PRSettingsResponse(
            pr_approval_required=project.pr_approval_required,
            github_integration=github_resp,
        )

    async def update_pr_settings(
        self,
        project_id: UUID,
        settings_update: PRSettingsUpdate,
        user: CurrentUser,
    ) -> PRSettingsResponse:
        """Update PR workflow settings for a project."""
        project = await self._get_project(project_id)
        require_user_managed_project(project)

        if project.owner_id != user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the owner can update PR settings",
            )

        project.pr_approval_required = settings_update.pr_approval_required

        await self.db.commit()
        await self.db.refresh(project)

        integration = await self._get_github_integration(project_id)
        github_resp = self._to_github_integration_response(integration) if integration else None

        return PRSettingsResponse(
            pr_approval_required=project.pr_approval_required,
            github_integration=github_resp,
        )

    # Webhook Handlers

    async def handle_github_pr_webhook(
        self, project_id: UUID, action: str, pr_data: dict[str, Any]
    ) -> None:
        """Handle GitHub pull_request webhook events."""
        integration = await self._get_github_integration(project_id)
        if not integration or not integration.sync_enabled:
            return

        github_pr_number = pr_data["number"]

        # Find local PR by GitHub PR number
        result = await self.db.execute(
            select(PullRequest).where(
                PullRequest.project_id == project_id,
                PullRequest.github_pr_number == github_pr_number,
            )
        )
        pr = result.scalar_one_or_none()

        if action == "closed":
            if pr:
                if pr_data.get("merged"):
                    pr.status = PRStatus.MERGED.value
                    pr.merged_at = datetime.now(UTC)
                else:
                    pr.status = PRStatus.CLOSED.value
                await self.db.commit()

        elif action == "reopened":
            if pr:
                async with branch_write_lock(self.db, project_id, pr.source_branch):
                    await self.db.refresh(pr)
                    try:
                        await self._mark_pull_request_open_already_locked(project_id, pr)
                    except HTTPException:
                        logger.warning(
                            "Rejected GitHub reopen for project=%s github_pr=%s "
                            "source_branch=%s because another local PR is open",
                            project_id,
                            github_pr_number,
                            pr.source_branch,
                        )
                        raise
                    await self.db.commit()

        elif action == "edited" and pr:
            pr.title = pr_data["title"]
            pr.description = pr_data.get("body")
            await self.db.commit()

    async def handle_github_review_webhook(
        self, project_id: UUID, action: str, review_data: dict[str, Any], pr_data: dict[str, Any]
    ) -> None:
        """Handle GitHub pull_request_review webhook events."""
        if action != "submitted":
            return

        integration = await self._get_github_integration(project_id)
        if not integration or not integration.sync_enabled:
            return

        github_pr_number = pr_data["number"]
        github_review_id = review_data["id"]

        # Find local PR
        result = await self.db.execute(
            select(PullRequest).where(
                PullRequest.project_id == project_id,
                PullRequest.github_pr_number == github_pr_number,
            )
        )
        pr = result.scalar_one_or_none()
        if not pr:
            return

        # Check if review already exists
        existing = await self.db.execute(
            select(PullRequestReview).where(PullRequestReview.github_review_id == github_review_id)
        )
        if existing.scalar_one_or_none():
            return

        # Map GitHub state to our status
        state_map = {
            "APPROVED": ReviewStatus.APPROVED.value,
            "CHANGES_REQUESTED": ReviewStatus.CHANGES_REQUESTED.value,
            "COMMENTED": ReviewStatus.COMMENTED.value,
        }
        status_value = state_map.get(review_data["state"], ReviewStatus.COMMENTED.value)

        # Create review (we don't have the user ID from GitHub, use login as placeholder)
        db_review = PullRequestReview(
            pull_request_id=pr.id,
            reviewer_id=f"github:{review_data['user']['login']}",
            status=status_value,
            body=review_data.get("body"),
            github_review_id=github_review_id,
        )
        self.db.add(db_review)
        if status_value in (
            ReviewStatus.COMMENTED.value,
            ReviewStatus.CHANGES_REQUESTED.value,
        ):
            await self._halt_linked_suggestion_auto_accept(pr.id)
        await self.db.commit()

    async def handle_github_push_webhook(
        self,
        project_id: UUID,
        ref: str,
        commits: list[dict[str, Any]],  # noqa: ARG002
    ) -> bool:
        """Decide whether a GitHub push webhook should sync the project.

        Returns True for a push to the integration's default branch on an
        enabled, non-conflicted, bidirectional mirror. The caller then enqueues
        the ``sync_github_project_task`` worker job, which runs the same
        per-integration sync as the periodic cron off the request's event loop.
        The handler itself performs no git or network I/O.
        """
        integration = await self._get_github_integration(project_id)
        if not integration or not integration.sync_enabled:
            return False

        branch = integration.default_branch or "main"
        # Only sync pushes to the default branch
        if ref != f"refs/heads/{branch}":
            return False

        if settings.github_mirror_outbound_only:
            logger.info(
                "Ignoring inbound GitHub push for outbound-only mirror on project %s",
                project_id,
            )
            return False

        if integration.sync_status == "conflict":
            logger.info(
                "Ignoring GitHub push for project %s branch %s: integration is in conflict",
                project_id,
                branch,
            )
            return False

        return True

    # Open PR Summary (for notification bell)

    async def get_open_pr_summary(self, user: CurrentUser) -> OpenPRsSummary:
        """Get a summary of open PRs across projects the user manages."""
        if user.is_superadmin:
            query = (
                select(
                    PullRequest.project_id,
                    Project.name.label("project_name"),
                    func.count().label("open_count"),
                )
                .join(Project, PullRequest.project_id == Project.id)
                .where(
                    PullRequest.status == PRStatus.OPEN.value,
                    or_(Project.is_demo.is_(False), Project.is_public.is_(True)),
                )
                .group_by(PullRequest.project_id, Project.name)
            )
        else:
            query = (
                select(
                    PullRequest.project_id,
                    Project.name.label("project_name"),
                    func.count().label("open_count"),
                )
                .join(Project, PullRequest.project_id == Project.id)
                .join(
                    ProjectMember,
                    (ProjectMember.project_id == PullRequest.project_id)
                    & (ProjectMember.user_id == user.id)
                    & (ProjectMember.role.in_(["owner", "admin"])),
                )
                .where(
                    PullRequest.status == PRStatus.OPEN.value,
                    or_(Project.is_demo.is_(False), Project.is_public.is_(True)),
                )
                .group_by(PullRequest.project_id, Project.name)
            )

        result = await self.db.execute(query)
        rows = result.all()

        by_project = [
            ProjectOpenPRCount(
                project_id=row.project_id,
                project_name=row.project_name,
                open_count=row.open_count,
            )
            for row in rows
        ]

        total_open = sum(p.open_count for p in by_project)

        return OpenPRsSummary(total_open=total_open, by_project=by_project)

    # Helper methods

    async def _get_project(self, project_id: UUID) -> Project:
        """Get a project by ID or raise 404."""
        result = await self.db.execute(
            select(Project).options(selectinload(Project.members)).where(Project.id == project_id)
        )
        project = result.scalar_one_or_none()

        if project is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Project not found",
            )

        require_visible_project(project)
        return project

    async def _get_pr(
        self, project_id: UUID, pr_number: int, *, load_related: bool = True
    ) -> PullRequest:
        """Get a pull request by project ID and PR number or raise 404."""
        query = select(PullRequest).where(
            PullRequest.project_id == project_id,
            PullRequest.pr_number == pr_number,
        )
        if load_related:
            query = query.options(
                selectinload(PullRequest.reviews), selectinload(PullRequest.comments)
            )
        result = await self.db.execute(query)
        pr = result.scalar_one_or_none()

        if pr is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Pull request not found",
            )

        return pr

    async def _get_github_integration(self, project_id: UUID) -> GitHubIntegration | None:
        """Get GitHub integration for a project."""
        result = await self.db.execute(
            select(GitHubIntegration).where(GitHubIntegration.project_id == project_id)
        )
        return result.scalar_one_or_none()

    async def _get_github_token(self, project_id: UUID) -> tuple[GitHubIntegration, str] | None:
        """Resolve the system mirror credential for GitHub API calls.

        ``resolve_mirror_credential`` retains the explicitly time-limited
        per-user fallback for an in-flight deployment, while ensuring every
        configured installation prefers the system-owned identity.
        """
        integration = await self._get_github_integration(project_id)
        if not integration or not integration.sync_enabled:
            return None
        token = await resolve_mirror_credential(self.db, integration)
        if token is None:
            return None
        return integration, token

    def _can_view(self, project: Project, user: CurrentUser | None) -> bool:
        """Check if user can view the project."""
        if project.is_public:
            return True

        if user is None:
            return False

        return any(m.user_id == user.id for m in project.members)

    def _get_user_role(self, project: Project, user: CurrentUser) -> ProjectRole | None:
        """Get user's role in the project."""
        for member in project.members:
            if member.user_id == user.id:
                return member.role  # type: ignore[return-value]
        return None

    async def _to_pr_response(self, pr: PullRequest, project_id: UUID) -> PRResponse:
        """Convert PullRequest model to response schema."""
        # Count reviews and approvals
        review_count = len(pr.reviews)
        approval_count = sum(1 for r in pr.reviews if r.status == ReviewStatus.APPROVED.value)
        comment_count = len(pr.comments)

        # Get commits ahead
        commits_ahead = 0
        try:
            commits = self.git_service.get_commits_between(
                project_id, pr.target_branch, pr.source_branch
            )
            commits_ahead = len(commits)
        except Exception:
            pass

        # Check if can merge
        project = await self._get_project(project_id)
        can_merge = (
            pr.status == PRStatus.OPEN.value and approval_count >= project.pr_approval_required
        )

        # Look up author info from Zitadel if missing
        author_name = pr.author_name
        author_email = pr.author_email
        if not author_name and pr.author_id:
            try:
                user_info = await self.user_service.get_user_info(pr.author_id)
                if user_info:
                    author_name = user_info.get("name")
                    author_email = user_info.get("email")
                    # Update the database record for future calls
                    if author_name or author_email:
                        if author_name:
                            pr.author_name = author_name
                        if author_email:
                            pr.author_email = author_email
                        await self.db.commit()
                        logger.info(f"Updated PR #{pr.pr_number} with author info from Zitadel")
            except Exception as e:
                logger.warning(f"Failed to look up user info for {pr.author_id}: {e}")

        return PRResponse(
            id=pr.id,
            project_id=pr.project_id,
            pr_number=pr.pr_number,
            title=pr.title,
            description=pr.description,
            source_branch=pr.source_branch,
            target_branch=pr.target_branch,
            status=pr.status,  # type: ignore
            author_id=pr.author_id,
            author=PRUser(id=pr.author_id, name=author_name, email=author_email),
            github_pr_number=pr.github_pr_number,
            github_pr_url=pr.github_pr_url,
            github_sync_status=pr.github_sync_status,  # type: ignore[arg-type]
            github_sync_last_attempted_at=pr.github_sync_last_attempted_at,
            github_sync_message=pr.github_sync_message,
            merged_by=pr.merged_by,
            merged_by_user=PRUser(id=pr.merged_by) if pr.merged_by else None,
            merged_at=pr.merged_at,
            merge_commit_hash=pr.merge_commit_hash,
            base_commit_hash=pr.base_commit_hash,
            head_commit_hash=pr.head_commit_hash,
            created_at=pr.created_at,
            updated_at=pr.updated_at,
            review_count=review_count,
            approval_count=approval_count,
            comment_count=comment_count,
            commits_ahead=commits_ahead,
            can_merge=can_merge,
        )

    def _to_review_response(self, review: PullRequestReview) -> ReviewResponse:
        """Convert PullRequestReview model to response schema."""
        return ReviewResponse(
            id=review.id,
            pull_request_id=review.pull_request_id,
            reviewer_id=review.reviewer_id,
            reviewer=PRUser(id=review.reviewer_id),
            status=review.status,  # type: ignore
            body=review.body,
            github_review_id=review.github_review_id,
            created_at=review.created_at,
        )

    def _to_comment_response(
        self, comment: PullRequestComment, *, remaining_depth: int = 0
    ) -> CommentResponse:
        """Convert PullRequestComment model to response schema."""
        replies = (
            [
                self._to_comment_response(reply, remaining_depth=remaining_depth - 1)
                for reply in comment.replies
            ]
            if remaining_depth > 0
            else []
        )

        return CommentResponse(
            id=comment.id,
            pull_request_id=comment.pull_request_id,
            author_id=comment.author_id,
            author=PRUser(
                id=comment.author_id,
                name=comment.author_name,
                email=comment.author_email,
            ),
            body=comment.body,
            parent_id=comment.parent_id,
            github_comment_id=comment.github_comment_id,
            created_at=comment.created_at,
            updated_at=comment.updated_at,
            replies=replies,
        )

    def _to_github_integration_response(
        self, integration: GitHubIntegration
    ) -> GitHubIntegrationResponse:
        """Convert GitHubIntegration model to response schema."""
        return GitHubIntegrationResponse(
            id=integration.id,
            project_id=integration.project_id,
            repo_owner=integration.repo_owner,
            repo_name=integration.repo_name,
            repo_url=f"https://github.com/{integration.repo_owner}/{integration.repo_name}",
            connected_by_user_id=integration.connected_by_user_id,
            webhooks_enabled=integration.webhooks_enabled,
            github_hook_id=integration.github_hook_id,
            default_branch=integration.default_branch,
            ontology_file_path=integration.ontology_file_path,
            turtle_file_path=integration.turtle_file_path,
            sync_enabled=integration.sync_enabled,
            last_sync_at=integration.last_sync_at,
            created_at=integration.created_at,
            updated_at=integration.updated_at,
        )


def get_pull_request_service(db: AsyncSession) -> PullRequestService:
    """Factory function for dependency injection."""
    return PullRequestService(db)
