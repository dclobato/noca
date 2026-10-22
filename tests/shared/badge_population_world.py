#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Random badge worlds for the population property tests (#322).

A world is users, problems with owners, classes with membership histories, sets
with windows and links, categories, and submissions whose judgments include ties,
superseded and pending rows, missing ``finished_at`` and missing metrics, plus
``arena_problem_solvers`` rows that do and do not match a live AC. Every insert
is portable, so the same seed builds the same world on SQLite and PostgreSQL.
"""

from __future__ import annotations

import random
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import languages
from shared.db_schema.arena import (
    arena_class_memberships,
    arena_classes,
    arena_problem_categories,
    arena_problem_category_map,
    arena_problem_set_problems,
    arena_problem_sets,
    arena_problem_solvers,
    arena_problems,
    arena_submission_judgments,
    arena_submissions,
    arena_users,
)
from shared.enumerations import ArenaClassMembershipStatus, JudgmentStatus, ProblemValidatorType, Verdict

T0 = datetime(2026, 5, 4, 12, 0, tzinfo=UTC)
_VERDICTS = (Verdict.AC, Verdict.AC, Verdict.AC, Verdict.WA, Verdict.TLE, Verdict.CE)


@dataclass
class World:
    """Ids of what a world inserted, for building on it."""

    users: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    sets: list[str] = field(default_factory=list)
    language_id: str = ""


def _instant(rng: random.Random) -> datetime:
    """Return one of few instants, so equal timestamps are common."""
    return T0 + timedelta(hours=rng.choice((0, 1, 2, 5, 9, 30, 31, 60)))


async def _insert_user(session: AsyncSession) -> str:
    """Insert a world user with a username as unique as its primary key."""
    user_id = str(uuid.uuid4())
    await session.execute(
        arena_users.insert().values(
            id=user_id,
            nome="Population User",
            username=f"pop-{user_id}",
            email_normalizado=f"{user_id}@test.example",
            password_hash="x",
        )
    )
    return user_id


async def _insert_language(session: AsyncSession) -> str:
    language_id = f"pop-{uuid.uuid4().hex[:8]}"
    await session.execute(
        languages.insert().values(
            id=language_id,
            name="Python 3.14",
            icon="python",
            compile_image="noca/judge-python3:compile",
            run_image="noca/judge-python3:run",
            compile_cmd=["python3", "-m", "py_compile", "/sandbox/source.py"],
            run_cmd=["python3", "-u", "/sandbox/source.py"],
            source_filename="source.py",
            artifact_path="/sandbox/source.py",
            artifact_is_source=True,
            compile_timeout_s=10.0,
        )
    )
    return language_id


async def _insert_problem(session: AsyncSession, owner_id: str) -> str:
    problem_id = str(uuid.uuid4())
    await session.execute(
        arena_problems.insert().values(
            id=problem_id,
            arena_number=int(uuid.uuid4().int % 1_000_000_000) + 1,
            title=f"Population Problem {uuid.uuid4().hex[:8]}",
            owner_id=owner_id,
            problem_statement="<p>Echo.</p>",
            validator_type=ProblemValidatorType.STANDARD,
        )
    )
    return problem_id


async def _insert_classes(session: AsyncSession, rng: random.Random, world: World, now: datetime) -> None:
    """Insert two classes, membership histories, and sets with windows and links."""
    for _ in range(2):
        class_id = str(uuid.uuid4())
        await session.execute(
            arena_classes.insert().values(
                id=class_id,
                name="Population Class",
                teacher_id=world.users[0],
                starts_on=date(2026, 1, 1),
                finishes_on=date(2026, 12, 31),
            )
        )
        for user_id in world.users:
            for day in sorted(rng.sample(range(1, 20), rng.choice((0, 1, 1, 2)))):
                status = (
                    ArenaClassMembershipStatus.ACTIVE if rng.random() < 0.75 else ArenaClassMembershipStatus.REMOVED
                )
                await session.execute(
                    arena_class_memberships.insert().values(
                        class_id=class_id, user_id=user_id, event_date=date(2026, 4, day), status=status.value
                    )
                )
        for _ in range(rng.randint(1, 3)):
            set_id = str(uuid.uuid4())
            deadline = rng.choice(
                (None, now, now - timedelta(hours=1), now + timedelta(hours=1), T0 + timedelta(hours=2))
            )
            starts_on = rng.choice((None, T0, T0 + timedelta(hours=1)))
            await session.execute(
                arena_problem_sets.insert().values(
                    id=set_id, class_id=class_id, name="Population Set", deadline=deadline, starts_on=starts_on
                )
            )
            for problem_id in rng.sample(world.problems, rng.randint(0, min(3, len(world.problems)))):
                await session.execute(
                    arena_problem_set_problems.insert().values(problem_set_id=set_id, problem_id=problem_id)
                )
            world.sets.append(set_id)


async def _insert_categories(session: AsyncSession, rng: random.Random, world: World) -> None:
    """Insert up to seven categories over random problems; some stay empty."""
    for _ in range(rng.randint(0, 7)):
        category_id = str(uuid.uuid4())
        await session.execute(
            arena_problem_categories.insert().values(
                id=category_id, name=f"Cat {category_id[:8]}", slug=f"cat-{category_id[:8]}", color="#6c757d"
            )
        )
        for problem_id in rng.sample(world.problems, rng.choice((0, 1, 1, 2, 3))):
            await session.execute(
                arena_problem_category_map.insert().values(problem_id=problem_id, category_id=category_id)
            )


async def _insert_submission(
    session: AsyncSession,
    rng: random.Random,
    world: World,
    user_id: str,
    problem_id: str,
    *,
    verdict: Verdict | None = None,
    skill: float | None = None,
) -> tuple[datetime, bool]:
    """Insert one submission and its judgments; return its time and whether it is a live AC.

    ``verdict`` forces the first judgment's verdict. ``skill`` (0 best, 1 worst)
    draws correlated wall time and memory, with some quantized ties; without it
    the metrics come from a few coarse values.
    """
    submission_id = str(uuid.uuid4())
    when = _instant(rng)
    await session.execute(
        arena_submissions.insert().values(
            id=submission_id,
            user_id=user_id,
            problem_id=problem_id,
            language_id=world.language_id,
            source_code="print()",
            source_hash=submission_id,
            source_size_bytes=7,
            problem_set_id=rng.choice((None, None, *world.sets)) if world.sets else None,
            created_at=when,
        )
    )
    shape = rng.random()
    judgments: list[tuple[JudgmentStatus, Verdict | None]] = [(JudgmentStatus.DONE, verdict or rng.choice(_VERDICTS))]
    if shape < 0.1:
        judgments = []  # unjudged
    elif shape < 0.2:
        judgments.append((JudgmentStatus.DONE, rng.choice(_VERDICTS)))  # a tie at the same instant
    elif shape < 0.27:
        judgments.append((JudgmentStatus.SUPERSEDED, Verdict.AC))
    elif shape < 0.32:
        judgments.append((JudgmentStatus.JUDGING, None))
    live_ac = False
    for status, judged in judgments:
        finished = status is not JudgmentStatus.JUDGING and rng.random() > 0.15
        wall, memory = _metrics(rng, skill)
        await session.execute(
            arena_submission_judgments.insert().values(
                id=str(uuid.uuid4()),
                submission_id=submission_id,
                status=status.value,
                autojudge_verdict=judged.value if judged else None,
                final_verdict=judged.value if judged else None,
                finished_at=when if finished else None,
                created_at=when,
                max_wall_time_ms=wall,
                max_memory_kb=memory,
            )
        )
        live_ac = live_ac or (status is JudgmentStatus.DONE and judged is Verdict.AC)
    return when, live_ac


def _metrics(rng: random.Random, skill: float | None) -> tuple[int | None, int | None]:
    """Return a judgment's ``(wall ms, memory kB)``, either of which may be missing."""
    if skill is None:
        return rng.choice((None, 10, 20, 20, 30, 40)), rng.choice((None, 100, 100, 200, 300))
    wall = int(skill * 200) + rng.randint(0, 4) if rng.random() > 0.05 else None
    memory = (int(skill * 30) + rng.choice((0, 0, 1))) * 100 if rng.random() > 0.05 else None
    return wall, memory


async def build_world(
    session: AsyncSession, rng: random.Random, *, now: datetime, crowd: int = 0, problems: int | None = None
) -> World:
    """Insert a random world; ``crowd`` extra users all try two shared problems.

    The crowd gives CLEAN_CODE a problem with enough distinct solvers to rank,
    with metrics that follow each user's skill, and ROCK_CRACKER a problem that
    most of them fail. ``problems`` fixes the number of problems, so a user's
    history can span more of them.
    """
    world = World(language_id=await _insert_language(session))
    world.users = [await _insert_user(session) for _ in range(rng.randint(4, 9))]
    count = problems if problems is not None else rng.randint(3, 6)
    world.problems = [await _insert_problem(session, rng.choice(world.users)) for _ in range(count)]
    await _insert_classes(session, rng, world, now)
    await _insert_categories(session, rng, world)
    solved: dict[tuple[str, str], datetime] = {}
    for user_id in world.users:
        for _ in range(rng.randint(0, 14)):
            problem_id = rng.choice(world.problems)
            when, live_ac = await _insert_submission(session, rng, world, user_id, problem_id)
            if live_ac and rng.random() < 0.9:
                solved[(user_id, problem_id)] = min(when, solved.get((user_id, problem_id), when))
    if crowd:
        shared, hard = world.problems[0], world.problems[-1]
        for _ in range(crowd):
            user_id = await _insert_user(session)
            world.users.append(user_id)
            skill = rng.random()
            attempts = [(shared, Verdict.AC)] * rng.randint(1, 2)
            attempts.append((hard, Verdict.AC if rng.random() < 0.1 else Verdict.WA))
            for problem_id, verdict in attempts:
                when, live_ac = await _insert_submission(
                    session, rng, world, user_id, problem_id, verdict=verdict, skill=skill
                )
                if live_ac:
                    solved[(user_id, problem_id)] = min(when, solved.get((user_id, problem_id), when))
    for _ in range(rng.randint(0, 2)):  # a solve whose ACs are gone: no anchor
        solved[(rng.choice(world.users), rng.choice(world.problems))] = _instant(rng)
    for (user_id, problem_id), solved_at in solved.items():
        await session.execute(
            arena_problem_solvers.insert().values(problem_id=problem_id, user_id=user_id, solved_at=solved_at)
        )
    return world
