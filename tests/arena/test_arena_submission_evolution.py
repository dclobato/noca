#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Tests for the evolution of a student's solution to a set problem (#299).

Covers:
  arena.services.arena_submission_evolution_service
  GET /classes/{class_id}/problem-sets/{set_id}/report/student/{user_id}/problems/{problem_id}/evolution
  the ``student_evolution`` origin on the submission detail, feedback and download routes
"""

from __future__ import annotations

import hashlib
import html
import json
import re
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from arena.dependencies import export_rate_limit
from arena.models.arena_classes import ArenaClass
from arena.models.arena_problem_sets import ArenaProblemSet
from arena.models.arena_problems import ArenaProblem
from arena.models.arena_users import ArenaUser
from arena.services.arena_problem_set_service import (
    ArenaProblemSetNotFoundError,
    ArenaProblemSetPermissionError,
)
from arena.services.arena_submission_evolution_service import (
    SubmissionEvolution,
    get_student_problem_evolution,
)
from arena.services.source_evolution_diff import MAX_DIFF_SOURCE_BYTES
from shared.db_schema.arena import (
    arena_problem_set_problems,
    arena_submission_judgments,
    arena_submission_teacher_feedback,
    arena_submissions,
)
from shared.enumerations import ArenaRole
from shared.services.arena_query_helpers import single_active_arena_judgment_subquery
from tests.arena.test_arena_teacher_feedback import (
    _build_app,
    _login,
    _make_class,
    _make_language,
    _make_problem,
    _make_set,
    _make_user,
)
from web.models.language import Language

_T0 = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
_UNJUDGED: tuple[str, str | None] | None = None


class _Scene:
    """A class with one set, one problem in it, its teacher, a student and an admin."""

    teacher: ArenaUser
    student: ArenaUser
    admin: ArenaUser
    lang: Language
    problem: ArenaProblem
    arena_class: ArenaClass
    pset: ArenaProblemSet

    def url(self, *, class_id: str | None = None, problem_id: str | None = None, user_id: str | None = None) -> str:
        """Return the evolution URL, optionally with one identifier swapped."""
        return (
            f"/classes/{class_id or self.arena_class.id}/problem-sets/{self.pset.id}"
            f"/report/student/{user_id or self.student.id}/problems/{problem_id or self.problem.id}/evolution"
        )

    def back_query(self, context: str = "student_evolution") -> str:
        """Return the ``back_*`` query string the evolution page puts on detail links."""
        return (
            f"back_class_id={self.arena_class.id}&back_set_id={self.pset.id}"
            f"&back_user_id={self.student.id}&back_context={context}"
        )


async def _link(session: AsyncSession, pset: ArenaProblemSet, problem: ArenaProblem) -> None:
    await session.execute(insert(arena_problem_set_problems).values(problem_set_id=pset.id, problem_id=problem.id))
    await session.commit()


async def _scene(session: AsyncSession) -> _Scene:
    scene = _Scene()
    scene.teacher = await _make_user(session, role=ArenaRole.ARENA_JUDGE, prefix="teacher")
    scene.student = await _make_user(session, prefix="student")
    scene.admin = await _make_user(session, role=ArenaRole.ARENA_ADMIN, prefix="admin")
    scene.lang = await _make_language(session)
    scene.problem = await _make_problem(session, scene.teacher)
    scene.arena_class = await _make_class(session, scene.teacher)
    scene.pset = await _make_set(session, scene.arena_class)
    await _link(session, scene.pset, scene.problem)
    return scene


async def _judge(
    session: AsyncSession,
    submission_id: str,
    status: str,
    verdict: str | None,
    *,
    created_at: datetime | None = None,
    judgment_id: str | None = None,
) -> None:
    values: dict[str, object] = {
        "id": judgment_id or str(uuid.uuid4()),
        "submission_id": submission_id,
        "status": status,
        "final_verdict": verdict,
        "autojudge_verdict": verdict,
    }
    if created_at is not None:
        values["created_at"] = created_at
    await session.execute(insert(arena_submission_judgments).values(**values))
    await session.commit()


async def _submit(
    session: AsyncSession,
    scene: _Scene,
    source: str,
    *,
    minute: int = 0,
    judgment: tuple[str, str | None] | None = ("DONE", "WA"),
    student: ArenaUser | None = None,
    problem: ArenaProblem | None = None,
    lang: Language | None = None,
    problem_set_id: str | None = "",
    submission_id: str | None = None,
) -> str:
    """Insert a submission ``minute`` minutes after the scene start, with one judgment."""
    sub_id = submission_id or str(uuid.uuid4())
    encoded = source.encode("utf-8")
    await session.execute(
        insert(arena_submissions).values(
            id=sub_id,
            user_id=(student or scene.student).id,
            problem_id=(problem or scene.problem).id,
            language_id=(lang or scene.lang).id,
            source_code=source,
            source_hash=hashlib.sha256(encoded).hexdigest(),
            source_size_bytes=len(encoded),
            problem_set_id=scene.pset.id if problem_set_id == "" else problem_set_id,
            created_at=_T0 + timedelta(minutes=minute),
        )
    )
    await session.commit()
    if judgment is not None:
        await _judge(session, sub_id, judgment[0], judgment[1])
    return sub_id


async def _load(session: AsyncSession, scene: _Scene, *, actor: ArenaUser | None = None) -> SubmissionEvolution:
    actor = actor or scene.teacher
    return await get_student_problem_evolution(
        session,
        actor_id=actor.id,
        actor_role=actor.role,
        class_id=scene.arena_class.id,
        set_id=scene.pset.id,
        user_id=scene.student.id,
        problem_id=scene.problem.id,
    )


def _app(session: AsyncSession) -> FastAPI:
    """Return the shared feedback test app, which mounts the evolution router."""
    return _build_app(session)


def _client(app: FastAPI, user: ArenaUser) -> AsyncClient:
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test", follow_redirects=False)
    _login(client, app, user)
    return client


def _sources(page: str) -> dict[str, str]:
    """Return the copy payload of every attempt on a page, keyed by submission id."""
    found = re.findall(r'<script id="attempt-([0-9a-f-]+)-source" type="application/json">(.*?)</script>', page, re.S)
    return {submission_id: json.loads(payload) for submission_id, payload in found}


# ---------------------------------------------------------------------------
# Service: sequence, ordering and predecessor choice
# ---------------------------------------------------------------------------


async def test_attempts_are_listed_oldest_first_with_diffs_between_consecutive_ones(session: AsyncSession) -> None:
    scene = await _scene(session)
    third = await _submit(session, scene, "read()\nif a >= b:\n    go()\n", minute=2, judgment=("DONE", "AC"))
    first = await _submit(session, scene, "input()\nif a > b:\n    go()\n", minute=0)
    second = await _submit(session, scene, "read()\nif a > b:\n    go()\n", minute=1)

    evolution = await _load(session, scene)

    assert evolution.problem_title == scene.problem.title
    assert evolution.arena_number == scene.problem.arena_number
    assert evolution.problem_set_name == scene.pset.name
    attempts = evolution.attempts
    assert [a.submission_id for a in attempts] == [first, second, third]
    assert [a.number for a in attempts] == [1, 2, 3]
    assert [a.verdict for a in attempts] == ["WA", "WA", "AC"]
    assert attempts[0].diff is None and attempts[0].compared_to is None
    assert not any(line.added for block in attempts[0].blocks for line in block.lines)
    assert attempts[1].compared_to is attempts[0]
    assert attempts[2].compared_to is attempts[1]
    changed = [line.text for block in attempts[2].blocks if not block.removed for line in block.lines if line.added]
    removed = [line.text for block in attempts[2].blocks if block.removed for line in block.lines]
    assert (changed, removed) == (["if a >= b:"], ["if a > b:"])
    assert attempts[2].source_code == "read()\nif a >= b:\n    go()\n"


async def test_equal_timestamps_are_ordered_by_submission_id(session: AsyncSession) -> None:
    scene = await _scene(session)
    ids = sorted(str(uuid.uuid4()) for _ in range(4))
    for submission_id in (ids[2], ids[0], ids[3], ids[1]):
        await _submit(session, scene, f"v {submission_id}", minute=5, submission_id=submission_id)

    first_load = await _load(session, scene)
    second_load = await _load(session, scene)

    assert [a.submission_id for a in first_load.attempts] == ids
    assert [a.submission_id for a in second_load.attempts] == ids


async def test_no_submissions_gives_an_empty_sequence(session: AsyncSession) -> None:
    scene = await _scene(session)
    assert (await _load(session, scene)).attempts == ()


async def test_only_the_requested_student_problem_and_set_are_read(session: AsyncSession) -> None:
    scene = await _scene(session)
    mine = await _submit(session, scene, "mine")
    other_student = await _make_user(session, prefix="other")
    other_problem = await _make_problem(session, scene.teacher)
    await _link(session, scene.pset, other_problem)
    other_set = await _make_set(session, scene.arena_class)
    await _link(session, other_set, scene.problem)
    await _submit(session, scene, "other student", student=other_student)
    await _submit(session, scene, "other problem", problem=other_problem)
    await _submit(session, scene, "other set", problem_set_id=other_set.id)
    await _submit(session, scene, "private", problem_set_id=None)

    evolution = await _load(session, scene)

    assert [(a.submission_id, a.source_code) for a in evolution.attempts] == [(mine, "mine")]


async def test_identical_resubmissions_stay_separate_attempts(session: AsyncSession) -> None:
    scene = await _scene(session)
    first = await _submit(session, scene, "same\n", minute=0)
    second = await _submit(session, scene, "same\n", minute=1)

    attempts = (await _load(session, scene)).attempts

    assert [a.submission_id for a in attempts] == [first, second]
    assert attempts[1].diff is not None and attempts[1].diff.status == "unchanged"


async def test_line_ending_only_change_leaves_the_stored_source_untouched(session: AsyncSession) -> None:
    scene = await _scene(session)
    await _submit(session, scene, "a\r\nb\r\n", minute=0)
    await _submit(session, scene, "a\nb\n", minute=1)

    attempts = (await _load(session, scene)).attempts

    assert attempts[1].diff is not None and attempts[1].diff.status == "unchanged_line_endings"
    assert [a.source_code for a in attempts] == ["a\r\nb\r\n", "a\nb\n"]


async def test_unevaluated_attempts_are_shown_without_diff_and_skipped_as_predecessors(session: AsyncSession) -> None:
    scene = await _scene(session)
    await _submit(session, scene, "v1", minute=0, judgment=("DONE", "WA"))
    await _submit(session, scene, "v2", minute=1, judgment=("QUEUED", None))
    await _submit(session, scene, "v3", minute=2, judgment=("JUDGING", None))
    await _submit(session, scene, "v4", minute=3, judgment=("FAILED", None))
    held = await _submit(session, scene, "v5", minute=4, judgment=("QUEUED", None))
    await session.execute(
        update(arena_submission_judgments)
        .where(arena_submission_judgments.c.submission_id == held)
        .values(held_at=_T0, hold_reason="operator")
    )
    await session.commit()
    await _submit(session, scene, "v6", minute=5, judgment=_UNJUDGED)
    await _submit(session, scene, "v7", minute=6, judgment=("DONE", "AC"))

    attempts = (await _load(session, scene)).attempts

    assert [a.source_code for a in attempts] == ["v1", "v2", "v3", "v4", "v5", "v6", "v7"]
    assert [a.evaluated for a in attempts] == [True, False, False, False, False, False, True]
    assert [a.verdict for a in attempts] == ["WA", None, None, None, None, None, "AC"]
    assert all(a.diff is None and a.compared_to is None for a in attempts[:6])
    assert attempts[6].compared_to is attempts[0]
    assert attempts[6].diff is not None and attempts[6].diff.status == "changed"


async def test_first_evaluated_attempt_after_unevaluated_ones_has_no_diff(session: AsyncSession) -> None:
    scene = await _scene(session)
    await _submit(session, scene, "v1", minute=0, judgment=("QUEUED", None))
    await _submit(session, scene, "v2", minute=1, judgment=("DONE", "WA"))

    attempts = (await _load(session, scene)).attempts

    assert [a.evaluated for a in attempts] == [False, True]
    assert attempts[1].diff is None and attempts[1].compared_to is None


async def test_only_unevaluated_attempts(session: AsyncSession) -> None:
    scene = await _scene(session)
    await _submit(session, scene, "v1", minute=0, judgment=("QUEUED", None))
    await _submit(session, scene, "v2", minute=1, judgment=_UNJUDGED)

    attempts = (await _load(session, scene)).attempts

    assert len(attempts) == 2
    assert all(a.diff is None and not a.evaluated for a in attempts)


async def test_a_rejudge_adds_no_attempt_and_shows_the_current_verdict(session: AsyncSession) -> None:
    scene = await _scene(session)
    first = await _submit(session, scene, "v1", minute=0, judgment=_UNJUDGED)
    await _judge(session, first, "SUPERSEDED", "WA", created_at=_T0)
    await _judge(session, first, "DONE", "AC", created_at=_T0 + timedelta(hours=1))
    await _submit(session, scene, "v2", minute=1)

    attempts = (await _load(session, scene)).attempts

    assert [a.submission_id for a in attempts][0] == first
    assert len(attempts) == 2
    assert attempts[0].verdict == "AC"


async def test_a_running_rejudge_does_not_resurrect_the_superseded_verdict(session: AsyncSession) -> None:
    scene = await _scene(session)
    await _submit(session, scene, "v1", minute=0)
    rejudging = await _submit(session, scene, "v2", minute=1, judgment=_UNJUDGED)
    await _judge(session, rejudging, "SUPERSEDED", "WA", created_at=_T0)
    await _judge(session, rejudging, "JUDGING", None, created_at=_T0 + timedelta(hours=1))
    await _submit(session, scene, "v3", minute=2)

    attempts = (await _load(session, scene)).attempts

    assert (attempts[1].evaluated, attempts[1].verdict, attempts[1].diff) == (False, None, None)
    # Attempt 2 is no predecessor while it has no completed evaluation.
    assert attempts[2].compared_to is attempts[0]


async def test_a_finished_judgment_older_than_the_active_one_is_ignored(session: AsyncSession) -> None:
    """Choosing among DONE judgments first would wrongly pick this older verdict."""
    scene = await _scene(session)
    submission = await _submit(session, scene, "v1", judgment=_UNJUDGED)
    await _judge(session, submission, "DONE", "WA", created_at=_T0)
    await _judge(session, submission, "QUEUED", None, created_at=_T0 + timedelta(hours=1))

    (attempt,) = (await _load(session, scene)).attempts

    assert (attempt.evaluated, attempt.verdict) == (False, None)


async def test_tied_active_judgments_yield_one_attempt_chosen_by_judgment_id(session: AsyncSession) -> None:
    scene = await _scene(session)
    submission = await _submit(session, scene, "v1", judgment=_UNJUDGED)
    low, high = sorted(str(uuid.uuid4()) for _ in range(2))
    await _judge(session, submission, "DONE", "WA", created_at=_T0, judgment_id=low)
    await _judge(session, submission, "DONE", "AC", created_at=_T0, judgment_id=high)

    for _ in range(2):
        (attempt,) = (await _load(session, scene)).attempts
        assert attempt.verdict == "AC"


async def test_oversized_source_blocks_the_diff_but_stays_the_predecessor(session: AsyncSession) -> None:
    scene = await _scene(session)
    huge = "x" * (MAX_DIFF_SOURCE_BYTES + 1)
    await _submit(session, scene, "small one", minute=0)
    await _submit(session, scene, huge, minute=1)
    await _submit(session, scene, "small two", minute=2)

    attempts = (await _load(session, scene)).attempts

    assert attempts[1].diff is not None and attempts[1].diff.status == "too_large"
    assert attempts[1].source_code == huge
    assert [line.text for block in attempts[1].blocks for line in block.lines] == [huge]
    # The oversized attempt is not skipped in favour of the older one that would fit.
    assert attempts[2].compared_to is attempts[1]
    assert attempts[2].diff is not None and attempts[2].diff.status == "too_large"
    assert attempts[2].source_code == "small two"


async def test_first_evaluated_attempt_over_the_limit_claims_no_omitted_diff(session: AsyncSession) -> None:
    scene = await _scene(session)
    await _submit(session, scene, "x" * (MAX_DIFF_SOURCE_BYTES + 1))

    (attempt,) = (await _load(session, scene)).attempts

    assert attempt.diff is None


async def test_language_change_is_reported_against_the_previous_attempt(session: AsyncSession) -> None:
    scene = await _scene(session)
    other = await _make_language(session)
    await session.execute(update(Language).where(Language.id == other.id).values(name="Other Language"))
    await session.commit()
    await _submit(session, scene, "v1", minute=0)
    await _submit(session, scene, "v2", minute=1, lang=other)
    await _submit(session, scene, "v3", minute=2, lang=other)

    attempts = (await _load(session, scene)).attempts

    assert [a.language_name for a in attempts] == ["Test Language", "Other Language", "Other Language"]
    assert [a.previous_language_name for a in attempts] == [None, "Test Language", None]
    assert attempts[1].diff is not None and attempts[1].diff.status == "changed"


async def test_feedback_flag_follows_the_feedback_row(session: AsyncSession) -> None:
    scene = await _scene(session)
    with_feedback = await _submit(session, scene, "v1", minute=0)
    await _submit(session, scene, "v2", minute=1)
    await session.execute(
        insert(arena_submission_teacher_feedback).values(
            submission_id=with_feedback, teacher_id=scene.teacher.id, feedback_text="fix it", feedback_at=_T0
        )
    )
    await session.commit()

    attempts = (await _load(session, scene)).attempts

    assert [a.has_feedback for a in attempts] == [True, False]


# ---------------------------------------------------------------------------
# Service: scope and authorization
# ---------------------------------------------------------------------------


async def test_admin_may_read_and_other_teacher_may_not(session: AsyncSession) -> None:
    scene = await _scene(session)
    await _submit(session, scene, "v1")
    outsider = await _make_user(session, role=ArenaRole.ARENA_JUDGE, prefix="outsider")

    assert len((await _load(session, scene, actor=scene.admin)).attempts) == 1
    with pytest.raises(ArenaProblemSetPermissionError):
        await _load(session, scene, actor=outsider)
    with pytest.raises(ArenaProblemSetPermissionError):
        await _load(session, scene, actor=scene.student)


@pytest.mark.parametrize("actor_name", ["admin", "teacher"])
async def test_a_set_of_another_class_is_not_found_even_for_whoever_manages_both(
    session: AsyncSession, actor_name: str
) -> None:
    scene = await _scene(session)
    await _submit(session, scene, "v1")
    class_a = await _make_class(session, scene.teacher)
    actor: ArenaUser = getattr(scene, actor_name)

    with pytest.raises(ArenaProblemSetNotFoundError):
        await get_student_problem_evolution(
            session,
            actor_id=actor.id,
            actor_role=actor.role,
            class_id=class_a.id,
            set_id=scene.pset.id,
            user_id=scene.student.id,
            problem_id=scene.problem.id,
        )


async def test_a_problem_outside_the_set_is_not_found(session: AsyncSession) -> None:
    scene = await _scene(session)
    outside = await _make_problem(session, scene.teacher)

    with pytest.raises(ArenaProblemSetNotFoundError):
        await get_student_problem_evolution(
            session,
            actor_id=scene.teacher.id,
            actor_role=scene.teacher.role,
            class_id=scene.arena_class.id,
            set_id=scene.pset.id,
            user_id=scene.student.id,
            problem_id=outside.id,
        )


# ---------------------------------------------------------------------------
# Route: rendering
# ---------------------------------------------------------------------------


async def test_page_shows_every_attempt_in_full_with_marked_changes(session: AsyncSession) -> None:
    scene = await _scene(session)
    first = await _submit(session, scene, "input()\nif a > b:\n    go()\n", minute=0)
    second = await _submit(session, scene, "read()\nif a > b:\n    go()\n", minute=1)
    third = await _submit(session, scene, "read()\nif a >= b:\n    go()\n", minute=2, judgment=("DONE", "AC"))
    app = _app(session)

    async with _client(app, scene.teacher) as client:
        resp = await client.get(scene.url())

    assert resp.status_code == 200
    page = resp.text
    positions = [page.index(f'id="attempt-{submission_id}"') for submission_id in (first, second, third)]
    assert positions == sorted(positions)
    assert "Initial version: there is no earlier attempt to compare with." in page
    assert "Compared with attempt 1:" in page
    assert "Compared with attempt 2:" in page
    assert "Removed from attempt 2" in page
    # Unchanged lines stay visible in every attempt, with nothing to expand.
    assert page.count('<td class="arena-evolution-text">    go()</td>') == 3
    assert "<details" not in page and 'data-bs-toggle="collapse"' not in page
    # Plain text only: no syntax highlighting and no line-number plugin.
    assert "highlight" not in page and "hljs" not in page
    assert page.count("arena-evolution-line--added") == 2
    assert page.count('class="arena-evolution-line arena-evolution-line--removed"') == 2
    assert f"/submissions/{third}?{html.escape(scene.back_query())}" in page
    assert _sources(page) == {
        first: "input()\nif a > b:\n    go()\n",
        second: "read()\nif a > b:\n    go()\n",
        third: "read()\nif a >= b:\n    go()\n",
    }


async def test_page_returns_to_the_report_anchored_on_a_submission(session: AsyncSession) -> None:
    scene = await _scene(session)
    await _submit(session, scene, "v1", minute=0)
    last = await _submit(session, scene, "v2", minute=1)
    app = _app(session)

    async with _client(app, scene.teacher) as client:
        resp = await client.get(scene.url() + "?page=3&back_search=maria")

    report = f"/classes/{scene.arena_class.id}/problem-sets/{scene.pset.id}/report/student/{scene.student.id}"
    assert f'href="http://test{report}?page=3&amp;back_search=maria#{last}"' in resp.text


async def test_student_code_is_rendered_as_text(session: AsyncSession) -> None:
    scene = await _scene(session)
    hostile = "</script><script>alert(1)</script>\n<img src=x onerror=alert(2)>\n"
    await _submit(session, scene, "safe\n", minute=0)
    submission = await _submit(session, scene, hostile, minute=1)
    app = _app(session)

    async with _client(app, scene.teacher) as client:
        resp = await client.get(scene.url())

    page = resp.text
    assert "<script>alert(1)" not in page
    assert "<img src=x" not in page
    assert "&lt;/script&gt;&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert _sources(page)[submission] == hostile


async def test_copy_payload_is_the_stored_source_without_diff_content(session: AsyncSession) -> None:
    scene = await _scene(session)
    await _submit(session, scene, "gone\r\nkept\r\n", minute=0)
    current = await _submit(session, scene, "kept\r\nnew\r\n", minute=1)
    app = _app(session)

    async with _client(app, scene.teacher) as client:
        resp = await client.get(scene.url())

    # Original terminators, no removed line, no marker and no numbering.
    assert _sources(resp.text)[current] == "kept\r\nnew\r\n"
    assert '<td class="arena-evolution-text">gone</td>' in resp.text


async def test_page_states_are_explicit(session: AsyncSession) -> None:
    scene = await _scene(session)
    other = await _make_language(session)
    await session.execute(update(Language).where(Language.id == other.id).values(name="Other Language"))
    await session.commit()
    await _submit(session, scene, "a\r\n", minute=0)
    await _submit(session, scene, "a\r\n", minute=1)
    await _submit(session, scene, "a\n", minute=2)
    await _submit(session, scene, "a", minute=3)
    await _submit(session, scene, "pending", minute=4, judgment=("QUEUED", None))
    await _submit(session, scene, "x" * (MAX_DIFF_SOURCE_BYTES + 1), minute=5, lang=other)
    app = _app(session)

    async with _client(app, scene.teacher) as client:
        resp = await client.get(scene.url())

    page = resp.text
    assert "No changes in the code since attempt 1." in page
    assert "No changes since attempt 2 after normalizing line endings." in page
    assert "The line break at the end of the file was removed since attempt 3." in page
    assert "This attempt has no completed evaluation, so it is shown without a comparison." in page
    assert "Not evaluated" in page
    assert "No comparison with attempt 4: one of the two source codes is larger than 32 KiB." in page
    assert "Language changed from Test Language (attempt 5) to Other Language." in page
    assert page.count("x" * (MAX_DIFF_SOURCE_BYTES + 1)) == 2  # the rendered line and the copy payload


async def test_feedback_indicator_follows_the_report_rule(session: AsyncSession) -> None:
    scene = await _scene(session)
    given = await _submit(session, scene, "v1", minute=0, judgment=("DONE", "WA"))
    await _submit(session, scene, "v2", minute=1, judgment=("DONE", "WA"))
    stale = await _submit(session, scene, "v3", minute=2, judgment=("DONE", "AC"))
    pending = await _submit(session, scene, "v4", minute=3, judgment=("QUEUED", None))
    for submission_id in (given, stale, pending):
        await session.execute(
            insert(arena_submission_teacher_feedback).values(
                submission_id=submission_id,
                teacher_id=scene.teacher.id,
                feedback_text="zq-feedback-body",
                feedback_at=_T0,
            )
        )
    await session.commit()
    app = _app(session)

    async with _client(app, scene.teacher) as client:
        resp = await client.get(scene.url())

    sections = resp.text.split('<section class="arena-evolution-attempt"')[1:]
    indicators = []
    for section in sections:
        feedback = section.split("<dt>Feedback</dt>")[1].split("</dl>")[0]
        indicators.append("Given" if "Given" in feedback else "None" if "None" in feedback else "—")
    # Feedback left before a rejudge to AC, or on an unevaluated attempt, is not advertised.
    assert indicators == ["Given", "None", "—", "—"]
    assert "zq-feedback-body" not in resp.text


async def test_single_and_empty_sequences(session: AsyncSession) -> None:
    scene = await _scene(session)
    app = _app(session)

    async with _client(app, scene.teacher) as client:
        empty = await client.get(scene.url())
        only = await _submit(session, scene, "only\n")
        single = await client.get(scene.url())

    assert empty.status_code == 200
    assert "No submissions for this problem" in empty.text
    assert "arena-evolution-attempt" not in empty.text
    report = f"/classes/{scene.arena_class.id}/problem-sets/{scene.pset.id}/report/student/{scene.student.id}"
    assert f'href="http://test{report}"' in empty.text
    assert single.text.count('<section class="arena-evolution-attempt"') == 1
    assert "1 attempt, oldest first" in single.text
    assert 'aria-label="Attempts"' not in single.text
    assert list(_sources(single.text)) == [only]


async def test_ten_attempts_fit_one_page(session: AsyncSession) -> None:
    scene = await _scene(session)
    lines = [f"line {i}" for i in range(40)]
    for attempt in range(12):
        lines[attempt] = f"edited in attempt {attempt + 1}"
        await _submit(session, scene, "\n".join(lines), minute=attempt)
    app = _app(session)

    async with _client(app, scene.teacher) as client:
        resp = await client.get(scene.url())

    assert resp.text.count('<section class="arena-evolution-attempt"') == 12
    assert resp.text.count('class="arena-evolution-nav-link"') == 12
    assert resp.text.count('<td class="arena-evolution-no">40</td>') == 12


# ---------------------------------------------------------------------------
# Route: access and scope
# ---------------------------------------------------------------------------


async def test_route_access(session: AsyncSession) -> None:
    scene = await _scene(session)
    await _submit(session, scene, "secret code")
    outsider = await _make_user(session, role=ArenaRole.ARENA_JUDGE, prefix="outsider")
    app = _app(session)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as guest:
        assert (await guest.get(scene.url(), follow_redirects=False)).status_code in (302, 303, 307)
    for user, expected in ((scene.admin, 200), (scene.teacher, 200), (outsider, 403), (scene.student, 403)):
        async with _client(app, user) as client:
            resp = await client.get(scene.url())
        assert resp.status_code == expected, user.role
        assert ("secret code" in resp.text) == (expected == 200)


@pytest.mark.parametrize("actor_name", ["admin", "teacher"])
async def test_route_refuses_a_set_under_another_class(session: AsyncSession, actor_name: str) -> None:
    scene = await _scene(session)
    await _submit(session, scene, "v1")
    class_a = await _make_class(session, scene.teacher)
    app = _app(session)

    async with _client(app, getattr(scene, actor_name)) as client:
        resp = await client.get(scene.url(class_id=class_a.id))

    assert resp.status_code == 404


async def test_route_404_for_unknown_or_unrelated_resources(session: AsyncSession) -> None:
    scene = await _scene(session)
    outside_problem = await _make_problem(session, scene.teacher)
    app = _app(session)

    async with _client(app, scene.teacher) as client:
        statuses = [
            (await client.get(scene.url(problem_id=outside_problem.id))).status_code,
            (await client.get(scene.url(problem_id=str(uuid.uuid4())))).status_code,
            (await client.get(scene.url(user_id=str(uuid.uuid4())))).status_code,
            (await client.get(scene.url(class_id=str(uuid.uuid4())))).status_code,
        ]

    assert statuses == [404, 404, 404, 404]


async def test_removing_the_problem_from_the_set_ends_the_sequence(session: AsyncSession) -> None:
    scene = await _scene(session)
    submission = await _submit(session, scene, "v1")
    app = _app(session)
    # Removing a problem from a set unties its submissions, which become private.
    await session.execute(
        update(arena_submissions).where(arena_submissions.c.id == submission).values(problem_set_id=None)
    )
    await session.commit()

    async with _client(app, scene.teacher) as client:
        untied = await client.get(scene.url())
        await session.execute(
            delete(arena_problem_set_problems).where(arena_problem_set_problems.c.problem_id == scene.problem.id)
        )
        await session.commit()
        removed = await client.get(scene.url())

    assert untied.status_code == 200
    assert "No submissions for this problem" in untied.text
    assert removed.status_code == 404


async def test_route_shares_the_teacher_report_budget_with_admins(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    scene = await _scene(session)
    settings = export_rate_limit.settings
    monkeypatch.setattr(settings, "TEACHER_REPORT_RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(settings, "TEACHER_REPORT_RATE_LIMIT_MAX_REQUESTS", 2)
    monkeypatch.setattr(settings, "TEACHER_REPORT_RATE_LIMIT_WINDOW_SECONDS", 600)
    app = _app(session)

    async with _client(app, scene.admin) as client:
        statuses = [(await client.get(scene.url())).status_code for _ in range(3)]

    assert statuses == [200, 200, 429]


# ---------------------------------------------------------------------------
# Submission detail, feedback and download reached from the evolution page
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("actor_name", ["admin", "teacher"])
async def test_detail_returns_to_the_attempt_on_the_evolution_page(session: AsyncSession, actor_name: str) -> None:
    scene = await _scene(session)
    submission = await _submit(session, scene, "v1")
    app = _app(session)

    async with _client(app, getattr(scene, actor_name)) as client:
        resp = await client.get(f"/submissions/{submission}?{scene.back_query()}")

    assert resp.status_code == 200
    assert f'href="http://test{scene.url()}#attempt-{submission}"' in resp.text
    assert f"Return to {scene.student.nome}'s solution evolution" in resp.text
    assert "My Submissions" not in resp.text
    # The download and both feedback forms keep the origin.
    assert f"/submissions/{submission}/source?{scene.back_query()}" in resp.text
    assert resp.text.count('name="back_context" value="student_evolution"') >= 1


async def test_detail_keeps_the_student_report_origin(session: AsyncSession) -> None:
    scene = await _scene(session)
    submission = await _submit(session, scene, "v1")
    app = _app(session)

    async with _client(app, scene.teacher) as client:
        resp = await client.get(f"/submissions/{submission}?{scene.back_query('student_report')}")

    report = f"/classes/{scene.arena_class.id}/problem-sets/{scene.pset.id}/report/student/{scene.student.id}"
    assert f'href="http://test{report}#{submission}"' in resp.text
    assert f"Return to {scene.student.nome}'s submissions" in resp.text


async def test_evolution_origin_grants_nothing_on_its_own(session: AsyncSession) -> None:
    scene = await _scene(session)
    submission = await _submit(session, scene, "v1")
    private = await _submit(session, scene, "private", problem_set_id=None)
    outsider = await _make_user(session, role=ArenaRole.ARENA_JUDGE, prefix="outsider")
    other_class = await _make_class(session, outsider)
    other_set = await _make_set(session, other_class)
    forged = (
        f"back_class_id={other_class.id}&back_set_id={other_set.id}"
        f"&back_user_id={scene.student.id}&back_context=student_evolution"
    )
    app = _app(session)

    async with _client(app, outsider) as client:
        statuses = [
            (await client.get(f"/submissions/{submission}?{scene.back_query()}")).status_code,
            (await client.get(f"/submissions/{submission}?{forged}")).status_code,
            (await client.get(f"/submissions/{submission}/source?{scene.back_query()}")).status_code,
            (await client.get(f"/submissions/{submission}/source?{forged}")).status_code,
        ]
    async with _client(app, scene.teacher) as client:
        statuses.append((await client.get(f"/submissions/{private}?{scene.back_query()}")).status_code)
        statuses.append((await client.get(f"/submissions/{private}/source?{scene.back_query()}")).status_code)

    assert statuses == [404] * 6


async def test_admin_with_tampered_origin_gets_no_report_link(session: AsyncSession) -> None:
    scene = await _scene(session)
    submission = await _submit(session, scene, "v1")
    other_class = await _make_class(session, scene.teacher)
    tampered = scene.back_query().replace(scene.arena_class.id, other_class.id)
    app = _app(session)

    async with _client(app, scene.admin) as client:
        resp = await client.get(f"/submissions/{submission}?{tampered}")

    assert resp.status_code == 200
    assert "solution evolution" not in resp.text
    assert "/evolution" not in resp.text


async def test_teacher_downloads_source_from_the_evolution_origin(session: AsyncSession) -> None:
    scene = await _scene(session)
    submission = await _submit(session, scene, "the code\r\n")
    app = _app(session)

    async with _client(app, scene.teacher) as client:
        allowed = await client.get(f"/submissions/{submission}/source?{scene.back_query()}")
        unknown = await client.get(f"/submissions/{submission}/source?{scene.back_query('somewhere_else')}")

    assert allowed.status_code == 200
    assert allowed.content == b"the code\r\n"
    assert unknown.status_code == 404


async def test_feedback_redirects_keep_the_evolution_origin(session: AsyncSession) -> None:
    scene = await _scene(session)
    submission = await _submit(session, scene, "v1")
    form = {
        "back_class_id": scene.arena_class.id,
        "back_set_id": scene.pset.id,
        "back_user_id": scene.student.id,
        "back_context": "student_evolution",
    }
    expected = f"http://test/submissions/{submission}?{scene.back_query()}"
    app = _app(session)

    async with _client(app, scene.teacher) as client:
        empty = await client.post(f"/submissions/{submission}/teacher-feedback", data={**form, "feedback": "  "})
        saved = await client.post(f"/submissions/{submission}/teacher-feedback", data={**form, "feedback": "first"})
        edited = await client.post(f"/submissions/{submission}/teacher-feedback", data={**form, "feedback": "second"})
        removed = await client.post(f"/submissions/{submission}/teacher-feedback/remove", data=form)
        landing = await client.get(removed.headers["location"])

    for resp in (empty, saved, edited, removed):
        assert resp.status_code == 303
        assert resp.headers["location"] == expected
    assert f'href="http://test{scene.url()}#attempt-{submission}"' in landing.text


async def _student_report(session: AsyncSession, scene: _Scene, query: str = "") -> Response:
    """Render the real student report, which the shared app factory only stubs."""
    from arena.routes.problem_sets_report import router as arena_problem_sets_report_router

    app = _app(session)
    replaced = {"arena_class_problem_set_report_student", "arena_class_problem_set_report"}
    app.router.routes[:] = [route for route in app.router.routes if getattr(route, "name", "") not in replaced]
    app.include_router(arena_problem_sets_report_router)
    report = f"/classes/{scene.arena_class.id}/problem-sets/{scene.pset.id}/report/student/{scene.student.id}"

    async with _client(app, scene.teacher) as client:
        return await client.get(f"{report}{query}")


async def test_student_report_links_to_each_problem_evolution(session: AsyncSession) -> None:
    scene = await _scene(session)
    await _submit(session, scene, "v1")
    await _submit(session, scene, "v2")

    resp = await _student_report(session, scene, "?page=2")

    assert resp.status_code == 200
    link = f'href="http://test{scene.url()}?page=2"'
    assert link in resp.text
    assert "View evolution" in resp.text
    # The link sits in the accordion header, as a sibling of the toggle button rather than inside it.
    start = resp.text.index('<h2 class="accordion-header">')
    header = resp.text[start : resp.text.index("</h2>", start)]
    assert header.index("</button>") < header.index(link)


async def test_student_report_omits_the_evolution_link_for_a_single_attempt(session: AsyncSession) -> None:
    scene = await _scene(session)
    await _submit(session, scene, "v1")

    resp = await _student_report(session, scene)

    assert resp.status_code == 200
    assert "1 attempt" in resp.text
    assert "/evolution" not in resp.text
    assert "View evolution" not in resp.text


# ---------------------------------------------------------------------------
# Class navigation context across evolution -> detail -> evolution
# ---------------------------------------------------------------------------

_NAV_QUERY = "page=3&back_search=maria"


async def test_evolution_page_hands_the_list_context_to_the_detail_links(session: AsyncSession) -> None:
    scene = await _scene(session)
    submission = await _submit(session, scene, "v1")
    app = _app(session)

    async with _client(app, scene.teacher) as client:
        resp = await client.get(f"{scene.url()}?{_NAV_QUERY}")

    expected = html.escape(f"/submissions/{submission}?{scene.back_query()}&{_NAV_QUERY}")
    assert expected in resp.text


@pytest.mark.parametrize("context", ["student_evolution", "student_report"])
async def test_detail_returns_with_the_list_context_it_was_given(session: AsyncSession, context: str) -> None:
    scene = await _scene(session)
    submission = await _submit(session, scene, "v1")
    app = _app(session)
    report = f"/classes/{scene.arena_class.id}/problem-sets/{scene.pset.id}/report/student/{scene.student.id}"
    target = f"{scene.url()}?{_NAV_QUERY}#attempt-{submission}"
    if context == "student_report":
        target = f"{report}?{_NAV_QUERY}#{submission}"

    async with _client(app, scene.teacher) as client:
        resp = await client.get(f"/submissions/{submission}?{scene.back_query(context)}&{_NAV_QUERY}")

    assert f'href="http://test{html.escape(target)}"' in resp.text
    # Both feedback forms carry the context on to their redirect.
    assert resp.text.count('<input type="hidden" name="page" value="3">') == 1
    assert resp.text.count('<input type="hidden" name="back_search" value="maria">') == 1


async def test_detail_without_a_report_origin_ignores_list_parameters(session: AsyncSession) -> None:
    scene = await _scene(session)
    submission = await _submit(session, scene, "v1", student=scene.student)
    app = _app(session)

    async with _client(app, scene.student) as client:
        resp = await client.get(f"/submissions/{submission}?{_NAV_QUERY}")

    assert resp.status_code == 200
    assert 'name="back_search"' not in resp.text
    assert "maria" not in resp.text


async def test_feedback_redirects_keep_the_list_context(session: AsyncSession) -> None:
    scene = await _scene(session)
    submission = await _submit(session, scene, "v1")
    form = {
        "back_class_id": scene.arena_class.id,
        "back_set_id": scene.pset.id,
        "back_user_id": scene.student.id,
        "back_context": "student_evolution",
        "page": "3",
        "back_search": "maria",
    }
    expected = f"http://test/submissions/{submission}?{scene.back_query()}&{_NAV_QUERY}"
    app = _app(session)

    async with _client(app, scene.teacher) as client:
        saved = await client.post(f"/submissions/{submission}/teacher-feedback", data={**form, "feedback": "text"})
        landing = await client.get(saved.headers["location"])
        removed = await client.post(f"/submissions/{submission}/teacher-feedback/remove", data=form)

    assert saved.headers["location"] == expected
    assert removed.headers["location"] == expected
    back = html.escape(f"{scene.url()}?{_NAV_QUERY}#attempt-{submission}")
    assert f'href="http://test{back}"' in landing.text


# ---------------------------------------------------------------------------
# Shared helper: one active judgment per submission
# ---------------------------------------------------------------------------


async def test_single_active_judgment_subquery_without_a_scope(session: AsyncSession) -> None:
    scene = await _scene(session)
    tied = await _submit(session, scene, "v1", judgment=_UNJUDGED)
    low, high = sorted(str(uuid.uuid4()) for _ in range(2))
    await _judge(session, tied, "DONE", "WA", created_at=_T0, judgment_id=low)
    await _judge(session, tied, "DONE", "AC", created_at=_T0, judgment_id=high)
    await _judge(session, tied, "SUPERSEDED", "TLE", created_at=_T0 + timedelta(hours=2))
    rejudging = await _submit(session, scene, "v2", judgment=_UNJUDGED)
    await _judge(session, rejudging, "DONE", "WA", created_at=_T0)
    await _judge(session, rejudging, "JUDGING", None, created_at=_T0 + timedelta(hours=1))
    await _submit(session, scene, "v3", judgment=_UNJUDGED)

    active = single_active_arena_judgment_subquery()
    rows = (
        await session.execute(
            select(active.c.submission_id, active.c.id, active.c.status, active.c.final_verdict).where(
                active.c.submission_id.in_([tied, rejudging])
            )
        )
    ).all()

    by_submission = {row.submission_id: (row.status, row.final_verdict) for row in rows}
    assert len(rows) == 2
    assert by_submission == {tied: ("DONE", "AC"), rejudging: ("JUDGING", None)}
    assert {row.id for row in rows if row.submission_id == tied} == {high}
