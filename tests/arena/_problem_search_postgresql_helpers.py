#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""PostgreSQL search assertions for the problem-set candidate picker."""

from datetime import date
from uuid import uuid4

from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from arena.services.arena_problem_set_management_service import search_set_candidate_problems
from shared.db_schema.arena import arena_classes, arena_problem_sets, arena_problems
from shared.enumerations import ArenaRole, ProblemValidatorType


async def _seed_competing_search_problems(session: AsyncSession, owner_id: str) -> None:
    """Fill a global result page with exact matches outside the fixture collection."""
    await session.execute(
        insert(arena_problems),
        [
            {
                "id": str(uuid4()),
                "arena_number": 2_100_000_100 + index,
                "title": f"Programador {index}",
                "owner_id": owner_id,
                "validator_type": ProblemValidatorType.STANDARD,
                "enabled": True,
                "problem_statement": "Unrelated collection fixture.",
                "statement_language": "pt",
            }
            for index in range(26)
        ],
    )


async def _assert_problem_picker_behavior(session: AsyncSession, owner_id: str) -> None:
    """Exercise the problem-set autocomplete call site against PostgreSQL."""
    class_id = "00000000-0000-4000-8000-000000000902"
    set_id = "00000000-0000-4000-8000-000000000903"
    today = date.today()
    await session.execute(
        insert(arena_classes).values(
            id=class_id,
            name="PostgreSQL Picker Class",
            teacher_id=owner_id,
            starts_on=today,
            finishes_on=today,
        )
    )
    await session.execute(
        insert(arena_problem_sets).values(
            id=set_id,
            class_id=class_id,
            name="PostgreSQL Picker Set",
        )
    )

    blank_rows = await search_set_candidate_problems(
        session,
        actor_id=owner_id,
        actor_role=ArenaRole.ARENA_JUDGE,
        set_id=set_id,
        query="",
        limit=1,
    )
    wildcard_rows = await search_set_candidate_problems(
        session,
        actor_id=owner_id,
        actor_role=ArenaRole.ARENA_JUDGE,
        set_id=set_id,
        query="%",
    )
    typo_rows = await search_set_candidate_problems(
        session,
        actor_id=owner_id,
        actor_role=ArenaRole.ARENA_JUDGE,
        set_id=set_id,
        query="Airplne",
        limit=1,
    )
    number_rows = await search_set_candidate_problems(
        session,
        actor_id=owner_id,
        actor_role=ArenaRole.ARENA_JUDGE,
        set_id=set_id,
        query="2100000013",
        limit=1,
    )

    assert blank_rows
    assert wildcard_rows
    assert wildcard_rows[0].title == "%"
    assert all("%" in row.title for row in wildcard_rows)
    assert [row.title for row in typo_rows] == ["Airplane Routes"]
    assert [row.arena_number for row in number_rows] == [2_100_000_013]
