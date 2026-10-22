#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Load the synthetic corpus into a migrated benchmark database with ``COPY``.

:func:`plan_corpus` is pure (no database): it builds the entities and returns the
submission stream, which is what the determinism tests hash. :func:`load_corpus`
streams that plan into PostgreSQL in chunks, so memory stays bounded by one chunk
plus the entity tables, and then derives ``arena_problem_solvers`` with the
application's own ``first_live_ac_per_pair_select`` -- the definition the judge
and ``scripts/arena/reconcile_arena_solvers.py`` use.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterable, Iterator
from datetime import datetime
from itertools import chain
from typing import Any

from sqlalchemy.dialects import postgresql

from shared.services.arena_query_helpers import first_live_ac_per_pair_select

from .fixtures import build_fixtures
from .generate_bulk import Row, build_bulk_entities, bulk_submissions, long_calendar_submissions
from .generate_model import (
    CATEGORY_COLUMNS,
    CATEGORY_MAP_COLUMNS,
    CLASS_COLUMNS,
    JUDGMENT_COLUMNS,
    MEMBERSHIP_COLUMNS,
    PROBLEM_COLUMNS,
    SET_COLUMNS,
    SET_LINK_COLUMNS,
    SUBMISSION_COLUMNS,
    USER_COLUMNS,
    Corpus,
    Emitter,
)
from .scenarios import ScenarioParams

COPY_CHUNK = 50_000

_LANGUAGE_SQL = (
    "INSERT INTO languages (id, name, icon, compile_image, run_image, run_cmd, source_filename, artifact_path, "
    "artifact_is_source, compile_timeout_s, profiling_repetitions_default, profiled_pids_floor, active) "
    "VALUES ($1, $2, 'code', 'bench', 'bench', $3::json, 'main', 'main', false, 60, 3, 32, true) "
    "ON CONFLICT (id) DO NOTHING"
)


def plan_corpus(params: ScenarioParams, seed: int, now: datetime) -> tuple[Corpus, Iterator[Row]]:
    """Build the entities and return the submission stream, fixtures first.

    The bulk target is what remains of ``params.submissions`` after the fixtures
    and the long calendars, so the total is exactly ``params.submissions`` unless
    the fixed blocks alone exceed it.
    """
    emitter = Emitter(params, seed, now)
    corpus = Corpus()
    ctx = build_bulk_entities(emitter, corpus)
    fixtures = build_fixtures(emitter, corpus, ctx)
    calendar = params.long_calendar_users * params.long_calendar_days
    bulk_target = max(params.submissions - len(fixtures) - calendar, 0)
    stream = chain(fixtures, long_calendar_submissions(emitter, ctx), bulk_submissions(emitter, ctx, bulk_target))
    return corpus, stream


def chunked(
    rows: Iterable[Row], size: int = COPY_CHUNK
) -> Iterator[tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]]:
    """Group the stream into ``(submissions, judgments)`` chunks of ``size`` submissions."""
    submissions: list[tuple[Any, ...]] = []
    judgments: list[tuple[Any, ...]] = []
    for submission, judged in rows:
        submissions.append(submission)
        judgments.extend(judged)
        if len(submissions) >= size:
            yield submissions, judgments
            submissions, judgments = [], []
    if submissions:
        yield submissions, judgments


async def _copy(conn: Any, table: str, columns: tuple[str, ...], records: list[tuple[Any, ...]]) -> None:
    """COPY ``records`` into ``table`` (no-op when empty)."""
    if records:
        await conn.copy_records_to_table(table, records=records, columns=list(columns))


async def load_corpus(conn: Any, params: ScenarioParams, seed: int, now: datetime) -> dict[str, Any]:
    """Generate and load the whole corpus; return timings and actual row counts.

    Args:
        conn: asyncpg connection to the (already gated and migrated) seed database.
        params: Scenario parameters.
        seed: Generator seed.
        now: Logical end of history.

    Returns:
        ``{"seconds": ..., "counts": {table: rows}}``.
    """
    started = time.perf_counter()
    corpus, stream = plan_corpus(params, seed, now)
    await conn.executemany(_LANGUAGE_SQL, [(lang, lang, json.dumps(["./main"])) for lang in corpus.languages])
    for table, columns, records in (
        ("arena_users", USER_COLUMNS, corpus.users),
        ("arena_problems", PROBLEM_COLUMNS, corpus.problems),
        ("arena_problem_categories", CATEGORY_COLUMNS, corpus.categories),
        ("arena_problem_category_map", CATEGORY_MAP_COLUMNS, corpus.category_map),
        ("arena_classes", CLASS_COLUMNS, corpus.classes),
        ("arena_class_memberships", MEMBERSHIP_COLUMNS, corpus.memberships),
        ("arena_problem_sets", SET_COLUMNS, corpus.sets),
        ("arena_problem_set_problems", SET_LINK_COLUMNS, corpus.set_links),
    ):
        await _copy(conn, table, columns, records)
    for submissions, judgments in chunked(stream):
        await _copy(conn, "arena_submissions", SUBMISSION_COLUMNS, submissions)
        await _copy(conn, "arena_submission_judgments", JUDGMENT_COLUMNS, judgments)
    await derive_tables(conn, seed)
    await conn.execute("ANALYZE")
    return {"seconds": round(time.perf_counter() - started, 3), "counts": await row_counts(conn)}


async def derive_tables(conn: Any, seed: int) -> None:
    """Fill ``arena_problem_solvers`` and part of ``arena_user_ratings`` like production would."""
    select_sql = first_live_ac_per_pair_select().compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    await conn.execute(f"INSERT INTO arena_problem_solvers (user_id, problem_id, solved_at) {select_sql}")
    # Half the users already have a ratings row, so the streak upsert both inserts and updates.
    await conn.execute(
        "INSERT INTO arena_user_ratings (user_id) SELECT id FROM arena_users WHERE md5(id || $1) < '8'", str(seed)
    )


COUNTED_TABLES = (
    "arena_users",
    "arena_problems",
    "arena_problem_categories",
    "arena_problem_category_map",
    "arena_classes",
    "arena_class_memberships",
    "arena_problem_sets",
    "arena_problem_set_problems",
    "arena_submissions",
    "arena_submission_judgments",
    "arena_problem_solvers",
    "arena_user_ratings",
    "arena_user_badges",
    "arena_notifications",
)


async def row_counts(conn: Any) -> dict[str, int]:
    """Return exact row counts of the tables the badge pass reads or writes."""
    return {table: int(await conn.fetchval(f"SELECT count(*) FROM {table}")) for table in COUNTED_TABLES}
