#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""A language-policy edit and a tied submission serialise on the set row (issue #316).

SQLite serialises every writer, so the race is shown on PostgreSQL with two
independent sessions, beside the other set-row-lock proofs that share this
committed world.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from arena.services.arena_problem_set_language_service import load_language_policy, update_language_policy
from arena.services.submission_service import (
    ArenaSubmissionServiceError,
    _validate_problem_set_language,
    _validate_problem_set_tie,
)
from shared.enumerations import ArenaProblemSetLanguageMode, ArenaRole
from tests.similarity.arena_source.world import World

_BLOCK_PROBE_SECONDS = 0.75


async def _restrict(world: World, session, set_id: str, language_id: str) -> None:
    await update_language_policy(
        session,
        actor_id=world.teacher_id,
        actor_role=ArenaRole.ARENA_JUDGE,
        class_id=world.class_id,
        set_id=set_id,
        mode="SELECTED",
        language_ids=[language_id],
        now=datetime.now(UTC),
    )


async def _tie(session, user: str, problem: str, set_id: str, language_id: str) -> None:
    await _validate_problem_set_tie(session, user, problem, set_id)
    await _validate_problem_set_language(session, set_id, language_id)


async def test_a_tie_waiting_on_a_policy_edit_obeys_the_new_policy(pg_world: World) -> None:
    problem = await pg_world.problem()
    student = await pg_world.user()
    set_id = await pg_world.open_set([problem])

    async with pg_world.session() as editing:
        await _restrict(pg_world, editing, set_id, pg_world.python)

        async with pg_world.session() as submitting:
            tie = asyncio.create_task(_tie(submitting, student, problem, set_id, pg_world.java))
            await asyncio.sleep(_BLOCK_PROBE_SECONDS)
            assert not tie.done(), "the language was decided while the edit held the set row"

            await editing.commit()

            with pytest.raises(ArenaSubmissionServiceError, match="not allowed in this problem set"):
                await asyncio.wait_for(tie, timeout=10)
            await submitting.rollback()


async def test_an_edit_waits_for_a_tie_that_already_holds_the_set(pg_world: World) -> None:
    problem = await pg_world.problem()
    student = await pg_world.user()
    set_id = await pg_world.open_set([problem])

    async with pg_world.session() as submitting:
        # Accepted under ALL: the tie keeps the set row until it commits.
        await _tie(submitting, student, problem, set_id, pg_world.java)

        async with pg_world.session() as editing:
            edit = asyncio.create_task(_restrict(pg_world, editing, set_id, pg_world.python))
            await asyncio.sleep(_BLOCK_PROBE_SECONDS)
            assert not edit.done(), "the policy changed under a tie that was already decided"

            await submitting.commit()
            await asyncio.wait_for(edit, timeout=10)
            await editing.commit()

    async with pg_world.session() as reading:
        policy = await load_language_policy(reading, set_id)
    assert policy.mode is ArenaProblemSetLanguageMode.SELECTED
    assert policy.selected_ids == {pg_world.python}
