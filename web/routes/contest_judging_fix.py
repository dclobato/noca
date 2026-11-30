#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Authorization and commit coordination for edits to contest judging data."""

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import anyio
from fastapi import Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm.attributes import set_committed_value

from shared.contest_events import REASON_CATEGORY_LABELS, ContestEventReasonCategory
from shared.db_datetime import as_utc
from shared.enumerations import RoleEnum
from shared.queue_schema import JudgeJob
from shared.services.lock_service import LockClient
from shared.services.locked_testcase_reads import read_unavailable_error
from shared.services.output_limit_advisory import OutputLimitAdvisory
from shared.services.problem_editor_save import lock_problem_row
from shared.services.problem_package.edit_swap import bump_artifact_generation
from shared.services.problem_package.journal import journal_root_for
from shared.services.problem_package.publication_fence import unresolved_publication
from shared.services.scoreboard_cache import invalidate_contest_result_caches
from shared.services.testcase_pending_ops import PendingTestCaseOps
from web.config import settings
from web.dependencies import ContestAdminContext, ContestContext, get_contest_context
from web.models import Contest, Problem, UberAdmin, User
from web.routes.contest_problem_access import current_contest_role
from web.services.contest_event_service.writer import contest_has_started
from web.services.contest_service.locking import lock_contest_for_update
from web.services.judging_service.problem_fix import QueuedFix, problem_submission_count, queue_problem_fix
from web.services.judging_service.rejudge import normalize_rejudge_reason, release_review_locks
from web.services.password_confirm_throttle import confirm_password
from web.services.problem_case_actions import ProblemVanished, apply_case_action
from web.services.valkey_service import enqueue_job

logger = logging.getLogger(__name__)

_FIX_CATEGORIES = tuple(item for item in ContestEventReasonCategory if item != ContestEventReasonCategory.LIMITS)


class StaleJudgingFixError(HTTPException):
    """Reject confirmation based on different judging data or a different submission count."""

    def __init__(self) -> None:
        super().__init__(409, "The judging data or submission count changed. Reload and confirm again.")


def may_edit_judging_data(contest: Contest, actor: User | UberAdmin, role: RoleEnum | None) -> bool:
    """Apply the original pre-start gate and the rejudge authorization after it."""
    return contest.active and (
        role in (RoleEnum.ADMIN, RoleEnum.UBERADMIN)
        or (role == RoleEnum.JUDGE and actor.id == contest.chief_judge_id and contest_has_started(contest))
    )


async def get_judging_data_context(
    ctx: Annotated[ContestContext, Depends(get_contest_context)],
) -> ContestAdminContext:
    """Allow only administrators or the current chief judge into the judging editor."""
    if not may_edit_judging_data(ctx.contest, ctx.actor, ctx.actor.role):
        raise HTTPException(403)
    return ContestAdminContext(ctx.contest, ctx.session, ctx.actor)


def editor_fix_allowed(ctx: ContestAdminContext) -> bool:
    """Return whether the actor may use the judging-data controls."""
    return may_edit_judging_data(ctx.contest, ctx.actor, ctx.actor.role)


async def judging_fix_form(ctx: ContestAdminContext, problem: Problem) -> dict[str, object] | None:
    """Build the confirmation fields for an editor page loaded after the start."""
    if not contest_has_started(ctx.contest) or not editor_fix_allowed(ctx):
        return None
    return {
        "generation": problem.artifact_generation,
        "count": await problem_submission_count(ctx.session, problem.id),
        "categories": _FIX_CATEGORIES,
        "category_labels": REASON_CATEGORY_LABELS,
    }


async def lock_judging_editor(ctx: ContestAdminContext, problem: Problem) -> bool:
    """Serialize judging edits with start-time and role changes, in contest/problem order."""
    await lock_contest_for_update(ctx.session, ctx.contest)
    if not await lock_problem_row(ctx.session, "contest", problem.id):
        raise ProblemVanished(problem.id)
    await ctx.session.refresh(ctx.contest, attribute_names=["start_time", "active", "chief_judge_id"])
    set_committed_value(ctx.contest, "start_time", as_utc(ctx.contest.start_time))
    if isinstance(ctx.actor, UberAdmin):
        await ctx.session.execute(select(UberAdmin.id).where(UberAdmin.id == ctx.actor.id).with_for_update(read=True))
    role = await current_contest_role(ctx.session, ctx.contest, ctx.actor)
    if not may_edit_judging_data(ctx.contest, ctx.actor, role):
        raise HTTPException(404 if role is None or not ctx.contest.active else 403)
    journal = await anyio.to_thread.run_sync(
        unresolved_publication, journal_root_for(settings.PROBLEM_TESTCASE_DIR), problem.id
    )
    if journal is not None:
        raise read_unavailable_error()
    return contest_has_started(ctx.contest)


class JudgingEdit:
    """Own one edit transaction and publish its durable replacements after commit."""

    def __init__(self, request: Request, ctx: ContestAdminContext, problem: Problem) -> None:
        self.request = request
        self.ctx = ctx
        self.problem = problem
        self.confirmation: tuple[ContestEventReasonCategory, str, int] | None = None
        self.queued: QueuedFix | None = None

    async def authorize(self) -> None:
        """Recheck authorization, the displayed generation/count, and the password."""
        if not await lock_judging_editor(self.ctx, self.problem):
            return
        form = await self.request.form()
        if form.get("fix_ack") != "yes":
            raise HTTPException(409, "Confirm how many submissions this fix will rejudge.")
        category = form.get("fix_category")
        reason = form.get("fix_reason")
        password = form.get("fix_password")
        if (
            not isinstance(category, str)
            or category not in _FIX_CATEGORIES
            or not isinstance(reason, str)
            or not isinstance(password, str)
            or not password
        ):
            raise HTTPException(400, "Provide a reason category, a reason and your current password.")
        normalized_reason = normalize_rejudge_reason(reason)
        session = self.ctx.session
        generation = await session.scalar(select(Problem.artifact_generation).where(Problem.id == self.problem.id))
        count = await problem_submission_count(session, self.problem.id)
        if (
            form.get("fix_problem") != self.problem.id
            or form.get("fix_generation") != str(generation)
            or form.get("fix_count") != str(count)
        ):
            raise StaleJudgingFixError
        await session.refresh(self.ctx.actor)
        result = await confirm_password(
            self.request, session, actor=self.ctx.actor, password=password, action="judging_data_fix"
        )
        if result.locked:
            raise HTTPException(
                429,
                "Too many password confirmation attempts.",
                headers={"Retry-After": str(result.retry_after_seconds or 1)},
            )
        if not result.ok:
            raise HTTPException(403, "Current password is incorrect.")
        self.confirmation = (ContestEventReasonCategory(category), normalized_reason, count)

    async def queue(self, generation: int) -> None:
        """Supersede the origins before any operation that writes their cases."""
        if self.confirmation is None:
            return
        category, reason, count = self.confirmation
        self.queued = await queue_problem_fix(
            self.ctx.session,
            self.ctx.contest,
            self.problem,
            generation=generation,
            actor=self.ctx.actor,
            reason_category=category,
            reason=reason,
            confirmed_count=count,
            now=datetime.now(UTC),
        )

    async def check_boundary(self) -> None:
        """Reject a pre-start edit that crossed the boundary during staging."""
        if self.confirmation is None and contest_has_started(self.ctx.contest):
            raise HTTPException(409, "The contest started during the edit. Reload and confirm the rejudge.")

    async def prepare_changes(self) -> None:
        """Lock and supersede judgments before changing any case row."""
        if self.confirmation is not None and self.queued is None:
            generation = await bump_artifact_generation(self.ctx.session, "contest", self.problem.id)
            await self.queue(generation)

    async def commit(self) -> None:
        """Publish a database-only judging-data edit and its rejudge together."""
        await self.prepare_changes()
        await self.ctx.session.flush()
        await self.check_boundary()
        await self.ctx.session.commit()
        await self.publish()

    async def publish(self) -> None:
        """Release review locks, enqueue normal-priority jobs, and refresh results."""
        if self.queued is None:
            return
        runtime = getattr(self.request.app.state, "valkey_runtime", None)
        if runtime is None:
            return
        contest = self.ctx.contest
        lock_client: LockClient = runtime
        try:
            await release_review_locks(lock_client, contest, list(self.queued.origins))
        except Exception:
            logger.exception("Could not release review locks for judging fix on %s", self.problem.id)
        for submission_id, judgment_id in self.queued.replacements:
            try:
                await enqueue_job(
                    runtime,
                    JudgeJob(
                        judgment_id=judgment_id,
                        contest_id=contest.id,
                        submission_id=submission_id,
                        is_rejudge=True,
                        requeue_count=0,
                    ),
                    priority=False,
                )
            except Exception:
                logger.exception("Judgment %s will be enqueued by reconciliation", judgment_id)
        try:
            await invalidate_contest_result_caches(runtime, contest.id)
        except Exception:
            logger.exception("Could not invalidate result caches for judging fix on %s", self.problem.id)

    async def apply_cases(
        self,
        ops: PendingTestCaseOps,
        *,
        testcase_dir: Path,
        recheck: Callable[[], Awaitable[None]] | None = None,
    ) -> tuple[OutputLimitAdvisory, ...]:
        """Apply case changes while holding the lock acquired by authorize."""
        advisories = await apply_case_action(
            self.ctx.session,
            self.problem,
            ops,
            testcase_dir=testcase_dir,
            recheck=recheck,
            before_apply=self.queue,
            before_commit=self.check_boundary,
        )
        await self.publish()
        return advisories


async def apply_judging_case_action(
    request: Request,
    ctx: ContestAdminContext,
    problem: Problem,
    ops: PendingTestCaseOps,
    *,
    testcase_dir: Path,
    recheck: Callable[[], Awaitable[None]] | None = None,
) -> tuple[OutputLimitAdvisory, ...]:
    """Commit a staged case action, atomically including any required rejudge."""
    edit = JudgingEdit(request, ctx, problem)
    await edit.authorize()
    return await edit.apply_cases(ops, testcase_dir=testcase_dir, recheck=recheck)
