#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Exercise the Web judging-data fix through the editor and its reconciler."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from valkey.asyncio import Valkey

from autojudge.db import open_db
from autojudge.types import JudgmentOwnershipLost
from shared.contest_events import ContestEventKind
from shared.db_schema import judging_fixes, submission_judgments
from shared.enumerations import (
    CustomValidatorActiveState,
    CustomValidatorCandidateState,
    JudgmentStatus,
    ProblemValidatorType,
    RoleEnum,
    TaskType,
    Verdict,
)
from tests.web.test_contest_admin_problem_checker import _LANGUAGE, _seed_language
from tests.web.test_contest_admin_problem_judgment import (  # noqa: F401
    _make_problem,
    _on_disk,
    _page,
    client,
    upcoming_contest,
)
from web.dependencies import ContestContext, get_contest_context
from web.models import Contest, ContestEvent, Problem, Submission, SubmissionJudgment, UberAdmin, User
from web.models.contest import Task
from web.models.problem import ProblemCustomValidator
from web.routes.contest_judging_fix import get_judging_data_context
from web.services.judging_service import override_verdict
from web.services.judging_service.fix_completion import active_judging_fix_generations, settle_problem_fixes
from web.services.submissions_history_report import build_submissions_history_data
from web.services.task_service import (
    create_balloon_task,
)


@pytest.fixture(autouse=True)
def _enable_auth_throttle_runtime(client: AsyncClient, valkey_client: Valkey) -> None:  # noqa: F811
    """Use the actual shared password budget and queue in this HTTP harness."""
    client._transport.app.state.valkey_runtime = valkey_client  # type: ignore[attr-defined]


async def _member(
    session: AsyncSession,
    problem: Problem,
    team: User,
    status: JudgmentStatus,
    *,
    suffix: str = "",
) -> SubmissionJudgment:
    """Seed a submission and set its latest worker state."""
    submission = Submission(
        problem_id=problem.id,
        team_id=team.id,
        language_id=_LANGUAGE,
        source_code=team.username,
        source_hash=team.username + suffix,
        source_size_bytes=1,
    )
    session.add(submission)
    await session.flush()
    judgment = SubmissionJudgment(submission=submission, submission_id=submission.id, status=JudgmentStatus.QUEUED)
    session.add(judgment)
    await session.flush()
    await session.execute(
        update(submission_judgments)
        .where(submission_judgments.c.id == judgment.id)
        .values(
            status=status,
            final_verdict=Verdict.AC if status == JudgmentStatus.DONE else None,
            autojudge_verdict=Verdict.AC if status == JudgmentStatus.DONE else None,
            test_data_generation=problem.artifact_generation,
            attempt_token=f"worker:{team.id}",
        )
    )
    return judgment


async def _team(
    session: AsyncSession,
    contest: Contest,
    username: str,
    role: RoleEnum = RoleEnum.TEAM,
) -> User:
    """Create a team with its own balloon state."""
    team = User(
        contest_id=contest.id,
        username=username,
        fullname=username,
        role=role,
        created_by_uberadmin_id=contest.created_by_uberadmin_id,
    )
    team.password = "TestPass1!"
    session.add(team)
    await session.flush()
    return team


def _fix_data(problem: Problem, count: int, **overrides: str) -> dict[str, str]:
    """Return the fields displayed by the post-start editor."""
    return {
        "fix_problem": problem.id,
        "fix_count": str(count),
        "fix_generation": str(problem.artifact_generation),
        "fix_ack": "yes",
        "fix_category": "test_cases",
        "fix_reason": "Repair the incorrect expected output.",
        "fix_password": "TestPass1!",
        "tc_in_0": "new input",
        "tc_out_0": "new output",
        **overrides,
    }


@pytest.mark.parametrize(
    ("override", "status"),
    [
        ({"fix_ack": ""}, 409),
        ({"fix_category": "limits"}, 400),
        ({"fix_password": "wrong"}, 403),
        ({"fix_reason": "short"}, 400),
        ({"fix_count": "8"}, 409),
        ({"fix_generation": "9"}, 409),
    ],
)
async def test_rejected_fix_changes_no_artifacts_or_events(
    client: AsyncClient,  # noqa: F811
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    override: dict[str, str],
    status: int,
) -> None:
    """Required confirmation fields are enforced on the server."""
    problem = await _make_problem(session, upcoming_contest)
    problem_id = problem.id
    before = _on_disk(problem_id)
    upcoming_contest.start_time = datetime.now(UTC) - timedelta(minutes=10)
    await session.commit()
    response = await client.post(_page(problem_id), data=_fix_data(problem, 0, **override))
    assert response.status_code == status
    assert _on_disk(problem_id) == before
    assert await session.scalar(select(ContestEvent).where(ContestEvent.problem_id == problem_id)) is None


async def test_legacy_judgment_is_rechecked_after_waiting_for_publication(
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    uberadmin: UberAdmin,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A superseded unstamped result cannot read bytes from the new publication."""
    from web.routes import contest_submissions_files

    problem = await _make_problem(session, upcoming_contest)
    await _seed_language(session)
    team = await _team(session, upcoming_contest, "legacy")
    judgment = await _member(session, problem, team, JudgmentStatus.DONE)
    await session.execute(
        update(submission_judgments).where(submission_judgments.c.id == judgment.id).values(test_data_generation=None)
    )
    await session.refresh(judgment)
    submission = await session.get(Submission, judgment.submission_id)
    assert submission is not None
    await session.refresh(submission, attribute_names=["problem"])

    async def publish_while_waiting(*_args: object) -> None:
        await session.execute(
            update(submission_judgments)
            .where(submission_judgments.c.id == judgment.id)
            .values(status=JudgmentStatus.SUPERSEDED)
        )

    monkeypatch.setattr(contest_submissions_files, "lock_web_problem_data", publish_while_waiting)
    ctx = ContestContext(contest=upcoming_contest, session=session, actor=uberadmin)
    with pytest.raises(HTTPException) as error:
        await contest_submissions_files._lock_current_case_snapshot(ctx, submission, judgment)
    assert error.value.status_code == 409


async def test_fix_uses_shared_password_lockout(
    client: AsyncClient,  # noqa: F811
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same budget refuses a correct password after a failed confirmation."""
    from web.config import settings

    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_ACCOUNT_MAX_FAILURES", 1)
    problem = await _make_problem(session, upcoming_contest)
    upcoming_contest.start_time = datetime.now(UTC) - timedelta(minutes=10)
    await session.commit()
    url = _page(problem.id)
    assert (await client.post(url, data=_fix_data(problem, 0, fix_password="wrong"))).status_code == 403
    locked = await client.post(url, data=_fix_data(problem, 0))
    assert locked.status_code == 429 and int(locked.headers["retry-after"]) > 0
    await session.refresh(problem)
    assert problem.artifact_generation == 0


async def test_only_current_chief_judge_gets_the_judging_editor_after_start(
    client: AsyncClient,  # noqa: F811
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
) -> None:
    """Use the real editor dependency and exercise its scoped chief-judge exception."""
    problem = await _make_problem(session, upcoming_contest)
    chief = await _team(session, upcoming_contest, "chief", RoleEnum.JUDGE)
    judge = await _team(session, upcoming_contest, "judge", RoleEnum.JUDGE)
    upcoming_contest.chief_judge_id = chief.id
    await session.commit()
    actor = chief

    async def context() -> ContestContext:
        return ContestContext(contest=upcoming_contest, session=session, actor=actor)

    app = client._transport.app  # type: ignore[attr-defined]
    app.dependency_overrides.pop(get_judging_data_context)
    app.dependency_overrides[get_contest_context] = context

    assert (await client.get(_page(problem.id))).status_code == 403
    upcoming_contest.start_time = datetime.now(UTC) - timedelta(minutes=10)
    await session.commit()
    response = await client.get(_page(problem.id))
    assert response.status_code == 200
    assert 'name="fix_count"' in response.text
    actor = judge
    assert (await client.get(_page(problem.id))).status_code == 403
    assert (await client.post(_page(problem.id), data=_fix_data(problem, 0))).status_code == 403


async def test_fix_without_submissions_starts_and_completes(
    client: AsyncClient,  # noqa: F811
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
) -> None:
    """A fix with nothing to rejudge bumps the generation once and completes at once."""
    problem = await _make_problem(session, upcoming_contest)
    await _seed_language(session)
    generation = problem.artifact_generation
    upcoming_contest.start_time = datetime.now(UTC) - timedelta(minutes=10)
    await session.commit()

    response = await client.post(_page(problem.id), data=_fix_data(problem, 0), follow_redirects=False)

    assert response.status_code == 303
    await session.refresh(problem)
    assert problem.artifact_generation == generation + 1
    kinds = await session.scalars(select(ContestEvent.kind).where(ContestEvent.problem_id == problem.id))
    assert sorted(kinds) == sorted([ContestEventKind.JUDGING_FIX_STARTED, ContestEventKind.JUDGING_FIX_COMPLETED])


async def test_ended_fix_supersedes_inflight_and_keeps_delivered_balloons(
    client: AsyncClient,  # noqa: F811
    session: AsyncSession,
    engine: AsyncEngine,
    upcoming_contest: Contest,  # noqa: F811
) -> None:
    """Commit artifacts, audit, replacement judgments, and subsequent staff tasks."""
    problem = await _make_problem(session, upcoming_contest)
    await _seed_language(session)
    team_pending = await _team(session, upcoming_contest, "pending")
    team_delivered = await _team(session, upcoming_contest, "delivered")
    team_running = await _team(session, upcoming_contest, "running")
    originals = [
        await _member(session, problem, team_pending, JudgmentStatus.DONE),
        await _member(session, problem, team_delivered, JudgmentStatus.DONE),
        await _member(session, problem, team_running, JudgmentStatus.JUDGING),
    ]
    old_ids = [row.id for row in originals]
    for team in (team_pending, team_delivered):
        task = await create_balloon_task(session, contest=upcoming_contest, problem_id=problem.id, team_id=team.id)
        if team is team_delivered:
            task.acquired_at = datetime.now(UTC)
            task.finished_at = task.acquired_at
    upcoming_contest.start_time = datetime.now(UTC) - timedelta(days=1)
    judge = await _team(session, upcoming_contest, "chief", RoleEnum.JUDGE)
    upcoming_contest.chief_judge_id = judge.id
    overridden_submission = originals[1].submission_id
    await session.execute(
        update(submission_judgments)
        .where(submission_judgments.c.id == old_ids[1])
        .values(
            final_verdict=Verdict.WA,
            autojudge_verdict=Verdict.WA,
        )
    )
    await session.commit()
    await override_verdict(
        session, overridden_submission, Verdict.AC, "Official override before correction", judge, upcoming_contest
    )
    await session.commit()

    response = await client.post(_page(problem.id), data=_fix_data(problem, 3))
    assert response.status_code == 303
    await session.refresh(problem)
    assert problem.artifact_generation == 1
    assert len(_on_disk(problem.id)) == 6
    old = (await session.execute(select(submission_judgments).where(submission_judgments.c.id.in_(old_ids)))).all()
    assert len(old) == 3 and all(row.status == JudgmentStatus.SUPERSEDED and row.attempt_token is None for row in old)
    new = (
        (
            await session.execute(
                select(submission_judgments.c.id).where(
                    submission_judgments.c.status == JudgmentStatus.QUEUED,
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(new) == 3
    history = await build_submissions_history_data(session, upcoming_contest)
    assert history["totals"]["origins"]["judging_fix"] == 3
    async with open_db(engine) as worker:
        with pytest.raises(JudgmentOwnershipLost):
            await worker.record_contest_test_data_generation(old_ids[2], f"worker:{team_running.id}", 0)
        with pytest.raises(JudgmentOwnershipLost):
            await worker.set_judgment_done(
                old_ids[2],
                Verdict.AC,
                autojudge_only=True,
                attempt_token=f"worker:{team_running.id}",
            )
    assert await session.scalar(select(judging_fixes.c.event_id).where(judging_fixes.c.problem_id == problem.id))
    assert await active_judging_fix_generations(session, upcoming_contest.id) == {problem.id: 1}
    assert not await settle_problem_fixes(session, problem.id)

    await session.execute(
        update(submission_judgments)
        .where(submission_judgments.c.id.in_(new))
        .values(
            status=JudgmentStatus.DONE,
            final_verdict=Verdict.WA,
            test_data_generation=problem.artifact_generation,
        )
    )
    await session.commit()
    assert await settle_problem_fixes(session, problem.id)
    await session.commit()
    assert not await settle_problem_fixes(session, problem.id)
    assert await active_judging_fix_generations(session, upcoming_contest.id) == {}
    tasks = (await session.scalars(select(Task).where(Task.problem_id == problem.id))).all()
    assert {(task.team_id, task.type, task.balloon_revoked) for task in tasks} == {
        (team_delivered.id, TaskType.BALLOON, False),
        (team_pending.id, TaskType.BALLOON, False),
    }
    kinds = (await session.scalars(select(ContestEvent.kind).where(ContestEvent.problem_id == problem.id))).all()
    assert set(kinds) == {
        ContestEventKind.JUDGING_FIX_STARTED,
        ContestEventKind.JUDGING_FIX_COMPLETED,
        ContestEventKind.VERDICT_OVERRIDE,
        ContestEventKind.OVERRIDE_SUPERSEDED,
    }


@pytest.mark.parametrize("strategy", [ProblemValidatorType.INTERACTIVE, ProblemValidatorType.OUTPUT_CHECKER])
async def test_publication_uses_exact_compiled_revision(
    client: AsyncClient,  # noqa: F811
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    strategy: ProblemValidatorType,
) -> None:
    """Interactive and checker candidates publish through the same confirmed edit."""
    await _seed_language(session)
    problem = await _make_problem(session, upcoming_contest, validator_type=strategy, cases=0)
    upcoming_contest.start_time = datetime.now(UTC) - timedelta(days=1)
    validator = ProblemCustomValidator(
        problem_id=problem.id,
        validator_type=strategy,
        active_language_id=_LANGUAGE,
        active_source="old",
        active_state=CustomValidatorActiveState.VALID,
        active_validated_at=datetime.now(UTC),
        candidate_language_id=_LANGUAGE,
        candidate_source="new",
        candidate_token="sandbox-candidate",
        candidate_state=CustomValidatorCandidateState.VALIDATED,
        candidate_validated_at=datetime.now(UTC),
    )
    session.add(validator)
    await session.commit()
    url = _page(problem.id, "validator") + "/publish"
    response = await client.post(url, data=_fix_data(problem, 0, candidate_token="stale-token"))
    assert response.status_code == 409
    assert validator.active_source == "old"
    response = await client.post(url, data=_fix_data(problem, 0, candidate_token="sandbox-candidate"))
    assert response.status_code == 303
    assert validator.active_source == "new" and validator.candidate_state is None
    assert (
        await session.scalar(select(judging_fixes.c.event_id).where(judging_fixes.c.problem_id == problem.id)) is None
    )
    kinds = (await session.scalars(select(ContestEvent.kind).where(ContestEvent.problem_id == problem.id))).all()
    assert set(kinds) == {ContestEventKind.JUDGING_FIX_STARTED, ContestEventKind.JUDGING_FIX_COMPLETED}


async def test_start_crossed_during_file_promotion_rolls_back(
    client: AsyncClient,  # noqa: F811
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An edit that was authorized before the start cannot slip past the commit check."""
    from shared.services.problem_package.edit_swap import EditArtifactSwap
    from web.routes import contest_judging_fix

    problem = await _make_problem(session, upcoming_contest)
    problem_id = problem.id
    before = _on_disk(problem_id)
    original_promote = EditArtifactSwap.promote
    crossed = False

    def promote_then_start(swap: EditArtifactSwap) -> None:
        nonlocal crossed
        original_promote(swap)
        crossed = True

    monkeypatch.setattr(EditArtifactSwap, "promote", promote_then_start)
    monkeypatch.setattr(contest_judging_fix, "contest_has_started", lambda contest: crossed)
    response = await client.post(_page(problem_id), data={"tc_in_0": "new input", "tc_out_0": "new output"})
    assert response.status_code == 409
    assert _on_disk(problem_id) == before
    assert await session.scalar(select(ContestEvent).where(ContestEvent.problem_id == problem_id)) is None


async def test_fix_during_an_active_reveal(
    client: AsyncClient,  # noqa: F811
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    valkey_client: Valkey,
) -> None:
    """Reveal state does not gate a confirmed Web correction."""
    from shared.reveal_schema import GLOBAL_SCOPE
    from shared.services.valkey_service.revelation import reveal_state_key
    from tests.animator.test_reveal_session_store import _global_state

    problem = await _make_problem(session, upcoming_contest)
    upcoming_contest.start_time = datetime.now(UTC) - timedelta(days=1)
    upcoming_contest.animator_enabled = True
    await session.commit()
    state = _global_state(upcoming_contest.id, log=("s1",))
    key = reveal_state_key(upcoming_contest.id, GLOBAL_SCOPE)
    await valkey_client.set(key, state.to_payload_json())

    response = await client.post(_page(problem.id), data=_fix_data(problem, 0))
    assert state.phase == "revealing"
    assert response.status_code == 303
    assert (
        await session.scalar(
            select(ContestEvent.id).where(
                ContestEvent.problem_id == problem.id, ContestEvent.kind == ContestEventKind.JUDGING_FIX_COMPLETED
            )
        )
        is not None
    )
