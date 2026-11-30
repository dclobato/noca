#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Lock order of the contest event writers on a real PostgreSQL (#391, review findings C1, C2).

A limit save holds its problem ``FOR UPDATE`` and inserts batch rows that reference
submissions; a rejudge holds a submission ``FOR UPDATE`` and inserts an event that
references the problem. The rejudge now takes the problem's key share first, so the
two serialize instead of deadlocking, in either order. Two batch imports that each
create a site and then lock the contest must not deadlock either.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.pool import NullPool

from shared.enumerations import JudgmentStatus, ProblemValidatorType, RoleEnum, TaskType, Verdict
from shared.services.balloon_reconciliation import reconcile_problem_balloons
from shared.services.problem_editor_save import lock_problem_row
from tests.conftest import skip_unless_schema_at_head
from tests.web.test_contest_service import _metadata_input
from web.database import create_engine
from web.models import (
    Clarification,
    Contest,
    ContestEvent,
    Language,
    Problem,
    ProblemLanguageLimit,
    ProblemLimitChangeBatch,
    ProblemLimitChangeBatchLanguage,
    ProblemLimitChangeBatchSubmission,
    Site,
    Submission,
    SubmissionJudgment,
    SubmissionJudgmentAudit,
    UberAdmin,
    User,
    VerdictOverride,
)
from web.models.contest import Task
from web.services.contest_service import update_contest_metadata
from web.services.contest_service.lifecycle_actions import set_problem_set_release
from web.services.contest_user_service import batch_import_users, remove_user, update_user
from web.services.judging_service import JudgmentNotDoneError, override_verdict, rejudge_submission, set_chief_judge
from web.services.problem_service.limit_changes import apply_limits_tab_change

REASON = "Lock-order regression test."


@dataclass
class _Seed:
    suffix: str
    contest_id: str
    uber_id: str
    problem_id: str
    language_id: str
    submission_id: str
    judgment_id: str
    admin_id: str
    judge_ids: list[str]


async def _seed(engine: AsyncEngine, suffix: str) -> _Seed:
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        uber = UberAdmin(username=f"ua-{suffix}", fullname="UA", email_normalizado=f"ua-{suffix}@test.example.com")
        uber.password = "TestPass1!"
        session.add(uber)
        await session.flush()
        contest = Contest(
            contest_name=f"Locks {suffix}", contest_url="http://test.example.com", login_slug=f"lo-{suffix}",
            start_time=datetime.now(UTC) - timedelta(minutes=30), duration_minutes=120, stop_answers_after=120,
            stop_updating_scoreboard=120, clarifications_timeout_minutes=10, created_by_uberadmin_id=uber.id,
        )  # fmt: skip
        session.add(contest)
        await session.flush()
        site = Site(sitename="Main", sitename_normalized="main", contest_id=contest.id)
        language = Language(
            id=f"py-{suffix}", name="Python", icon="python", compile_image="c", run_image="r",
            compile_cmd=["true"], run_cmd=["true"], source_filename="main.py", artifact_path="/sandbox/main.py",
            artifact_is_source=True, compile_timeout_s=10.0, active=True,
        )  # fmt: skip
        session.add_all([site, language])
        await session.flush()
        team = User(
            username=f"team-{suffix}", fullname="Team", role=RoleEnum.TEAM, contest_id=contest.id,
            created_by_uberadmin_id=uber.id, site_id=site.id,
        )  # fmt: skip
        team.password = "TestPass1!"
        staff = [
            User(
                username=f"{name}-{suffix}",
                fullname=name.title(),
                role=role,
                contest_id=contest.id,
                created_by_uberadmin_id=uber.id,
            )  # fmt: skip
            for name, role in (("admin", RoleEnum.ADMIN), ("judge0", RoleEnum.JUDGE), ("judge1", RoleEnum.JUDGE))
        ]
        for user in staff:
            user.password = "TestPass1!"
        problem = Problem(
            contest_id=contest.id, title="P", ordinal=1, color="#ff0000", validator_type=ProblemValidatorType.STANDARD
        )
        session.add_all([team, *staff, problem])
        await session.flush()
        contest.chief_judge_id = staff[1].id
        submission = Submission(
            problem_id=problem.id, team_id=team.id, language_id=language.id, source_code="x",
            source_hash=uuid.uuid4().hex * 2, source_size_bytes=1, timestamp_seconds=0,
        )  # fmt: skip
        session.add(submission)
        await session.flush()
        judgment = SubmissionJudgment(
            submission_id=submission.id,
            status=JudgmentStatus.DONE,
            autojudge_verdict=Verdict.TLE,
            final_verdict=Verdict.TLE,
        )
        session.add(judgment)
        await session.flush()
        # The model hook derives final_verdict from confirmations; set it directly, as the suite's helpers do.
        await session.execute(
            update(SubmissionJudgment).where(SubmissionJudgment.id == judgment.id).values(final_verdict=Verdict.TLE)
        )
        await session.commit()
        return _Seed(
            suffix,
            contest.id,
            uber.id,
            problem.id,
            language.id,
            submission.id,
            judgment.id,
            admin_id=staff[0].id,
            judge_ids=[staff[1].id, staff[2].id],
        )


async def _cleanup(engine: AsyncEngine, suffix: str) -> None:
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        contest = await session.scalar(select(Contest).where(Contest.login_slug == f"lo-{suffix}"))
        if contest is not None:
            submissions = select(Submission.id).join(Problem).where(Problem.contest_id == contest.id)
            problem_ids = select(Problem.id).where(Problem.contest_id == contest.id)
            batches = select(ProblemLimitChangeBatch.id).where(ProblemLimitChangeBatch.contest_id == contest.id)
            contest.chief_judge_id = None
            await session.flush()
            await session.execute(delete(VerdictOverride).where(VerdictOverride.submission_id.in_(submissions)))
            await session.execute(delete(ContestEvent).where(ContestEvent.contest_id == contest.id))
            await session.execute(
                delete(SubmissionJudgmentAudit).where(SubmissionJudgmentAudit.submission_id.in_(submissions))
            )
            for table in (ProblemLimitChangeBatchSubmission, ProblemLimitChangeBatchLanguage):
                await session.execute(delete(table).where(table.batch_id.in_(batches)))
            await session.execute(
                delete(ProblemLimitChangeBatch).where(ProblemLimitChangeBatch.contest_id == contest.id)
            )
            await session.execute(delete(SubmissionJudgment).where(SubmissionJudgment.submission_id.in_(submissions)))
            await session.execute(delete(Submission).where(Submission.id.in_(submissions)))
            await session.execute(delete(ProblemLanguageLimit).where(ProblemLanguageLimit.problem_id.in_(problem_ids)))
            await session.execute(delete(Clarification).where(Clarification.problem_id.in_(problem_ids)))
            await session.execute(delete(Task).where(Task.problem_id.in_(problem_ids)))
            await session.execute(delete(Problem).where(Problem.contest_id == contest.id))
            await session.execute(delete(User).where(User.contest_id == contest.id))
            await session.execute(delete(Site).where(Site.contest_id == contest.id))
            await session.execute(delete(Contest).where(Contest.id == contest.id))
        await session.execute(delete(Language).where(Language.id == f"py-{suffix}"))
        await session.execute(delete(UberAdmin).where(UberAdmin.username == f"ua-{suffix}"))
        await session.commit()


@pytest_asyncio.fixture
async def seeded() -> AsyncIterator[tuple[AsyncEngine, _Seed]]:
    """Commit a running contest with one TLE submission; skip when PostgreSQL is unavailable."""
    engine = create_engine(poolclass=NullPool)
    safe_url = engine.url.render_as_string(hide_password=True)
    suffix = uuid.uuid4().hex[:8]
    try:
        try:
            connection = await engine.connect()
        except Exception as exc:  # noqa: BLE001 -- drivers raise unwrapped errors here
            pytest.skip(f"PostgreSQL at {safe_url} is unavailable for tests: {exc}")
        try:
            await skip_unless_schema_at_head(connection, safe_url)
        finally:
            await connection.close()
        yield engine, await _seed(engine, suffix)
    finally:
        try:
            await _cleanup(engine, suffix)
        finally:
            await engine.dispose()


async def _limit_save(session: AsyncSession, seed: _Seed) -> None:
    contest = await session.get(Contest, seed.contest_id)
    problem = await session.get(Problem, seed.problem_id)
    language = await session.get(Language, seed.language_id)
    actor = await session.get(UberAdmin, seed.uber_id)
    assert contest is not None and problem is not None and language is not None and actor is not None
    form = {
        f"lang_time_{language.id}": str(problem.time_limit_ms + 500),
        f"lang_mem_{language.id}": str(problem.memory_limit_kb),
        f"lang_pids_{language.id}": str(problem.pids_limit),
        f"lang_out_{language.id}": "",
    }
    await apply_limits_tab_change(session, contest, problem, actor, languages=[language], form=form)


async def _rejudge(session: AsyncSession, seed: _Seed) -> None:
    contest = await session.get(Contest, seed.contest_id)
    actor = await session.get(UberAdmin, seed.uber_id)
    assert contest is not None and actor is not None
    await rejudge_submission(
        session, seed.submission_id, actor, contest, reason=REASON, expected_judgment_id=seed.judgment_id
    )


async def _kinds(engine: AsyncEngine, seed: _Seed) -> list[str]:
    async with async_sessionmaker(engine)() as session:
        rows = await session.scalars(
            select(ContestEvent.kind).where(ContestEvent.contest_id == seed.contest_id).order_by(ContestEvent.kind)
        )
        return list(rows.all())


@pytest.mark.parametrize("first", ["rejudge", "limit_save"])
async def test_limit_save_and_rejudge_serialize_in_either_order(seeded: tuple[AsyncEngine, _Seed], first: str) -> None:
    """The second transaction waits for the first instead of forming a lock cycle (C1)."""
    engine, seed = seeded
    steps = {"rejudge": _rejudge, "limit_save": _limit_save}
    second = "limit_save" if first == "rejudge" else "rejudge"
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as one, factory() as two:
        await steps[first](one, seed)
        waiting = asyncio.create_task(steps[second](two, seed))
        await asyncio.sleep(0.3)
        assert not waiting.done(), "the second transaction must wait for the problem lock"
        await one.commit()
        await asyncio.wait_for(waiting, timeout=10)
        await two.commit()
    kinds = await _kinds(engine, seed)
    assert "LIMITS_CHANGED" in kinds and "REJUDGE" in kinds


async def test_rejudge_arriving_inside_a_limit_save_never_deadlocks(seeded: tuple[AsyncEngine, _Seed]) -> None:
    """Reproduce the C1 interleaving deterministically.

    The save takes its problem lock first; the rejudge then starts; only after that does
    the save insert batch rows referencing the submission. With the old order the
    rejudge held the submission and waited on the problem (through its event's foreign
    key), while the save waited on the submission: a deadlock every time. Now the
    rejudge waits on the problem before touching the submission.
    """
    engine, seed = seeded
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as save, factory() as judge:
        await lock_problem_row(save, "contest", seed.problem_id)
        rejudging = asyncio.create_task(_rejudge(judge, seed))
        await asyncio.sleep(0.3)
        assert not rejudging.done(), "the rejudge must wait for the in-flight save"
        await asyncio.wait_for(_limit_save(save, seed), timeout=10)
        await save.commit()
        await asyncio.wait_for(rejudging, timeout=10)
        await judge.commit()
    kinds = await _kinds(engine, seed)
    assert "LIMITS_CHANGED" in kinds and "REJUDGE" in kinds


async def test_concurrent_imports_creating_sites_do_not_deadlock(seeded: tuple[AsyncEngine, _Seed]) -> None:
    """Each import creates its own site (a key share on the contest) and then locks the contest (C2)."""
    engine, seed = seeded
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def import_one(tag: str) -> int:
        async with factory() as session:
            contest = await session.get(Contest, seed.contest_id)
            actor = await session.get(UberAdmin, seed.uber_id)
            assert contest is not None and actor is not None
            rows = [{"username": f"t-{tag}-{seed.suffix}", "role": "team", "fullname": f"T {tag}", "site": f"S {tag}"}]
            result = await batch_import_users(session, contest, actor, rows)
            return result.created

    created = await asyncio.wait_for(asyncio.gather(import_one("a"), import_one("b")), timeout=20)
    assert created == [1, 1]
    async with factory() as session:
        count = await session.scalar(
            select(func.count()).where(ContestEvent.contest_id == seed.contest_id, ContestEvent.kind == "USER_ADDED")
        )
    assert count == 2


Step = Callable[[AsyncSession, _Seed], Awaitable[object]]


async def _serialized(engine: AsyncEngine, seed: _Seed, first: Step, second: Step) -> BaseException | None:
    """Run ``first``, start ``second`` while ``first`` holds its locks, commit both in order.

    Returns:
        The exception ``second`` raised, if any (its transaction is rolled back).
    """
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as one, factory() as two:
        await first(one, seed)
        waiting = asyncio.create_task(second(two, seed))
        await asyncio.sleep(0.3)
        assert not waiting.done(), "the second transaction must wait for the first one's lock"
        await one.commit()
        try:
            await asyncio.wait_for(waiting, timeout=10)
        except Exception as exc:  # noqa: BLE001 -- returned to the caller to assert on
            await two.rollback()
            return exc
        await two.commit()
    return None


async def _override(session: AsyncSession, seed: _Seed) -> None:
    contest = await session.get(Contest, seed.contest_id)
    admin = await session.get(User, seed.admin_id)
    assert contest is not None and admin is not None
    await override_verdict(session, seed.submission_id, Verdict.AC, REASON, admin, contest)


async def test_concurrent_identical_limit_saves_write_one_event(seeded: tuple[AsyncEngine, _Seed]) -> None:
    """The second save re-reads the stored limits under the problem lock and finds nothing to change."""
    engine, seed = seeded
    assert await _serialized(engine, seed, _limit_save, _limit_save) is None
    assert (await _kinds(engine, seed)).count("LIMITS_CHANGED") == 1


async def test_override_then_concurrent_rejudge_supersedes_the_override(seeded: tuple[AsyncEngine, _Seed]) -> None:
    """The rejudge waits for the override's submission lock, then supersedes it and records that."""
    engine, seed = seeded
    assert await _serialized(engine, seed, _override, _rejudge) is None
    assert await _kinds(engine, seed) == ["BALLOON_TASK_ADJUSTED", "OVERRIDE_SUPERSEDED", "REJUDGE", "VERDICT_OVERRIDE"]


async def test_rejudge_then_concurrent_override_is_refused(seeded: tuple[AsyncEngine, _Seed]) -> None:
    """The override waits for the rejudge, then finds a queued judgment and writes nothing."""
    engine, seed = seeded
    error = await _serialized(engine, seed, _rejudge, _override)
    assert isinstance(error, JudgmentNotDoneError)
    assert await _kinds(engine, seed) == ["REJUDGE"]


async def test_chief_judge_assignment_racing_a_demotion_keeps_a_judge_as_chief(
    seeded: tuple[AsyncEngine, _Seed],
) -> None:
    """Both writers take the contest lock first, so the demotion sees the new chief and reconciles it."""
    engine, seed = seeded

    async def assign(session: AsyncSession, seed: _Seed) -> None:
        contest = await session.get(Contest, seed.contest_id)
        actor = await session.get(UberAdmin, seed.uber_id)
        assert contest is not None and actor is not None
        await set_chief_judge(session, contest, seed.judge_ids[1], actor)

    async def demote(session: AsyncSession, seed: _Seed) -> None:
        contest = await session.get(Contest, seed.contest_id)
        actor = await session.get(UberAdmin, seed.uber_id)
        user = await session.get(User, seed.judge_ids[1])
        assert contest is not None and actor is not None and user is not None
        await update_user(session, contest, user, actor=actor, fullname=user.fullname, role=RoleEnum.USER)

    assert await _serialized(engine, seed, assign, demote) is None
    async with async_sessionmaker(engine)() as session:
        contest = await session.get(Contest, seed.contest_id)
        assert contest is not None and contest.chief_judge_id == seed.judge_ids[0]
    assert sorted(await _kinds(engine, seed)) == ["CHIEF_JUDGE_CHANGED", "USER_UPDATED"]


async def test_metadata_save_racing_the_problem_set_release_records_the_flag_once(
    seeded: tuple[AsyncEngine, _Seed],
) -> None:
    """Both writers lock the contest row, so only the first one records the publication flag change."""
    engine, seed = seeded
    async with async_sessionmaker(engine)() as session:
        await session.execute(
            update(Contest)
            .where(Contest.id == seed.contest_id)
            .values(start_time=datetime.now(UTC) - timedelta(hours=5), duration_minutes=60, stop_answers_after=60,
                    stop_updating_scoreboard=60, contest_timezone="America/Sao_Paulo")
        )  # fmt: skip
        await session.commit()

    async def release(session: AsyncSession, seed: _Seed) -> None:
        contest = await session.get(Contest, seed.contest_id)
        actor = await session.get(UberAdmin, seed.uber_id)
        assert contest is not None and actor is not None
        await set_problem_set_release(session, contest, actor, release=True)

    async def save_metadata(session: AsyncSession, seed: _Seed) -> None:
        contest = await session.get(Contest, seed.contest_id)
        actor = await session.get(UberAdmin, seed.uber_id)
        assert contest is not None and actor is not None
        metadata = _metadata_input(
            start_time=contest.local_start_time.strftime("%Y-%m-%dT%H:%M"),
            contest_timezone="America/Sao_Paulo",
            duration_minutes=contest.duration_minutes,
            stop_answers_after=contest.stop_answers_after,
            stop_updating_scoreboard=contest.stop_updating_scoreboard,
            clarifications_timeout_minutes=contest.clarifications_timeout_minutes,
            tasks_timeout_minutes=contest.tasks_timeout_minutes,
            review_timeout_minutes=contest.review_timeout_minutes,
            allow_print_requests=contest.allow_print_requests,
            release_problem_set_after_end=True,
        )
        result = await update_contest_metadata(
            session, contest, actor, metadata=metadata, site_names=["Main"], language_ids=[]
        )
        assert result.success, result.errors

    assert await _serialized(engine, seed, release, save_metadata) is None
    assert await _kinds(engine, seed) == ["PROBLEM_SET_RELEASED"]


async def test_removing_the_chief_judge_racing_an_edit_of_it_never_deadlocks(
    seeded: tuple[AsyncEngine, _Seed],
) -> None:
    """Removal and edit both lock the contest before the user row (C2), so they serialize.

    Deleting the chief judge updates the contest through ``ON DELETE SET NULL``; had the
    removal locked the user first, an edit holding the contest would deadlock with it.
    Both services commit on their own, so the race runs them concurrently and only a
    deadlock counts as a failure: whichever loses either finds the user gone or
    removes the freshly edited row.
    """
    engine, seed = seeded
    async with async_sessionmaker(engine)() as session:
        await session.execute(
            update(Contest)
            .where(Contest.id == seed.contest_id)
            .values(start_time=datetime.now(UTC) + timedelta(days=1))
        )
        await session.commit()
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def remove() -> None:
        async with factory() as session:
            contest = await session.get(Contest, seed.contest_id)
            user = await session.get(User, seed.judge_ids[0])
            assert contest is not None and user is not None
            await remove_user(session, contest, user)

    async def edit() -> None:
        async with factory() as session:
            contest = await session.get(Contest, seed.contest_id)
            actor = await session.get(UberAdmin, seed.uber_id)
            user = await session.get(User, seed.judge_ids[0])
            assert contest is not None and actor is not None and user is not None
            await update_user(session, contest, user, actor=actor, fullname="Renamed Chief", role=None)

    # A third transaction holds the contest lock while both operations start, so both
    # are queued behind it and must contend once it is released. With the old order
    # (removal deleting the user before touching the contest) this deadlocks every time:
    # the removal holds the user and waits on the contest, the edit holds the contest
    # and waits on the user.
    async with factory() as holder:
        await holder.execute(select(Contest.id).where(Contest.id == seed.contest_id).with_for_update(key_share=True))
        removing = asyncio.create_task(remove())
        editing = asyncio.create_task(edit())
        await asyncio.sleep(0.5)
        assert not removing.done(), "the removal must be waiting for the contest lock"
        assert not editing.done(), "the edit must be waiting for the contest lock"
        await holder.commit()
    results = await asyncio.wait_for(asyncio.gather(removing, editing, return_exceptions=True), timeout=20)
    assert not any("deadlock" in str(result).lower() for result in results), results
    async with factory() as session:
        contest = await session.get(Contest, seed.contest_id)
        assert contest is not None and await session.get(User, seed.judge_ids[0]) is None
        assert contest.chief_judge_id == seed.judge_ids[1]


async def test_balloon_reconciliation_serializes_two_simultaneous_overrides(
    seeded: tuple[AsyncEngine, _Seed], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both overrides hold problem key-share locks when they reconcile the same star."""
    engine, seed = seeded
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        original = await session.get_one(Submission, seed.submission_id)
        sibling = Submission(
            problem_id=seed.problem_id,
            team_id=original.team_id,
            language_id=seed.language_id,
            source_code="other",
            source_hash=uuid.uuid4().hex * 2,
            source_size_bytes=5,
            timestamp_seconds=2,
        )
        session.add(sibling)
        await session.flush()
        judgment = SubmissionJudgment(
            submission_id=sibling.id,
            status=JudgmentStatus.DONE,
            autojudge_verdict=Verdict.TLE,
        )
        session.add(judgment)
        await session.flush()
        await session.execute(
            update(SubmissionJudgment).where(SubmissionJudgment.id == judgment.id).values(final_verdict=Verdict.TLE)
        )
        await session.commit()
        sibling_id = sibling.id

    ready = asyncio.Barrier(2)

    async def reconcile_together(
        session: AsyncSession, problem_id: str, *, cause_id: str | None, override_timestamp_seconds: int
    ) -> dict[str, str]:
        await ready.wait()
        return await reconcile_problem_balloons(
            session, problem_id, cause_id=cause_id, override_timestamp_seconds=override_timestamp_seconds
        )

    monkeypatch.setattr("web.services.judging_service.verdicts.reconcile_problem_balloons", reconcile_together)

    async def override(submission_id: str) -> None:
        async with factory() as session:
            contest = await session.get_one(Contest, seed.contest_id)
            actor = await session.get_one(User, seed.admin_id)
            await override_verdict(session, submission_id, Verdict.AC, REASON, actor, contest)
            await session.commit()

    async with asyncio.timeout(10), asyncio.TaskGroup() as jobs:
        jobs.create_task(override(seed.submission_id))
        jobs.create_task(override(sibling_id))

    async with factory() as session:
        assert list(await session.scalars(select(Task.type).where(Task.problem_id == seed.problem_id))) == [
            TaskType.FIRST_BALLOON
        ]
