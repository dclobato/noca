#!/usr/bin/env python3
#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Inspect and explicitly recover Arena judgments after infrastructure repair.

Examples:
    uv run python scripts/arena/recover_judgments.py --list-held
    uv run python scripts/arena/recover_judgments.py --resume JUDGMENT_ID
    uv run python scripts/arena/recover_judgments.py --resume JUDGMENT_ID --apply
    uv run python scripts/arena/recover_judgments.py --inventory-incident \\
        --incident-start 2026-09-15T00:00:00-03:00 \\
        --incident-end 2026-09-16T00:00:00-03:00

Every mutation defaults to a dry run. ``--apply`` still requires explicit
judgment ids; this command never blanket-rejudges an incident query.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime
from typing import Any

import valkey.asyncio as aiovalkey
from sqlalchemy import Row, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.pool import NullPool

from arena.services.judgment_recovery_service import (
    list_held_arena_judgments,
    resume_held_arena_judgment,
)
from shared.db_schema.arena import arena_submission_judgments
from shared.enumerations import JudgmentStatus
from shared.queue_schema import ArenaSubmissionJob
from shared.services.valkey_service.queue_ops import enqueue_arena_submission_job

_INCIDENT_SIGNATURE = "EncryptedString: SecretsManager has not been initialised"


def _parse_datetime(value: str) -> datetime:
    """Parse an ISO 8601 timestamp that includes its UTC offset."""
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise argparse.ArgumentTypeError("incident timestamps must include a UTC offset")
    return parsed


def _parse_args() -> argparse.Namespace:
    """Parse one explicit inspection or recovery action."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--list-held", action="store_true")
    actions.add_argument("--resume", action="append", metavar="JUDGMENT_ID")
    actions.add_argument("--inventory-incident", action="store_true")
    actions.add_argument("--recover-incident", action="append", metavar="JUDGMENT_ID")
    parser.add_argument("--incident-start", type=_parse_datetime)
    parser.add_argument("--incident-end", type=_parse_datetime)
    parser.add_argument("--apply", action="store_true", help="commit and enqueue explicitly named recoveries")
    return parser.parse_args()


async def _incident_rows(
    session: AsyncSession,
    *,
    start: datetime,
    end: datetime,
    ids: set[str] | None = None,
) -> list[Row[Any]]:
    """Return only active FAILED judgments carrying the incident signature."""
    active_created_at = (
        select(
            arena_submission_judgments.c.submission_id,
            func.max(arena_submission_judgments.c.created_at).label("created_at"),
        )
        .where(arena_submission_judgments.c.status != JudgmentStatus.SUPERSEDED.value)
        .group_by(arena_submission_judgments.c.submission_id)
        .subquery()
    )
    stmt = (
        select(
            arena_submission_judgments.c.id,
            arena_submission_judgments.c.submission_id,
            arena_submission_judgments.c.finished_at,
        )
        .join(
            active_created_at,
            (active_created_at.c.submission_id == arena_submission_judgments.c.submission_id)
            & (active_created_at.c.created_at == arena_submission_judgments.c.created_at),
        )
        .where(
            arena_submission_judgments.c.status == JudgmentStatus.FAILED.value,
            arena_submission_judgments.c.finished_at >= start,
            arena_submission_judgments.c.finished_at < end,
            arena_submission_judgments.c.error_message.contains(_INCIDENT_SIGNATURE),
        )
        .order_by(arena_submission_judgments.c.finished_at, arena_submission_judgments.c.id)
    )
    if ids is not None:
        stmt = stmt.where(arena_submission_judgments.c.id.in_(ids))
    return list((await session.execute(stmt)).all())


async def _enqueue_jobs(jobs: list[ArenaSubmissionJob], *, valkey_url: str) -> None:
    """Enqueue committed jobs through the shared Arena queue contract."""
    client = await aiovalkey.from_url(valkey_url)  # type: ignore[no-untyped-call]
    try:
        for job in jobs:
            await enqueue_arena_submission_job(client, job)
    finally:
        await client.aclose()


async def _run() -> int:
    """Execute the requested dry-run or explicit recovery."""
    args = _parse_args()
    from arena.config import settings
    from arena.database import create_engine, create_session_factory
    from arena.services.admin_submission_service import reenqueue_failed_submission

    engine = create_engine(settings.db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    jobs: list[ArenaSubmissionJob] = []
    try:
        async with session_factory() as session:
            if args.list_held:
                for item in await list_held_arena_judgments(session):
                    print(item)
                return 0

            if args.resume:
                for judgment_id in args.resume:
                    job = await resume_held_arena_judgment(session, judgment_id=judgment_id)
                    if job is None:
                        raise ValueError(f"Judgment {judgment_id} is not an active held judgment")
                    jobs.append(job)
            else:
                if args.incident_start is None or args.incident_end is None:
                    raise ValueError("incident actions require --incident-start and --incident-end")
                requested = set(args.recover_incident or []) or None
                rows = await _incident_rows(
                    session,
                    start=args.incident_start,
                    end=args.incident_end,
                    ids=requested,
                )
                for row in rows:
                    print(f"judgment={row.id} submission={row.submission_id} failed_at={row.finished_at}")
                if args.inventory_incident:
                    return 0
                found = {str(row.id) for row in rows}
                missing = set(args.recover_incident) - found
                if missing:
                    raise ValueError(f"Requested judgments no longer match the incident filter: {sorted(missing)}")
                for row in rows:
                    job = await reenqueue_failed_submission(session, submission_id=str(row.submission_id))
                    if job is None or job.judgment_id != str(row.id):
                        raise ValueError(f"Judgment {row.id} changed while recovery was being prepared")
                    jobs.append(job)

            if not args.apply:
                await session.rollback()
                print(f"DRY RUN: {len(jobs)} explicitly selected judgment(s) would be resumed")
                return 0
            await session.commit()
        await _enqueue_jobs(jobs, valkey_url=settings.valkey_url)
        print(f"SUCCESS: resumed and enqueued {len(jobs)} judgment(s)")
        return 0
    finally:
        await engine.dispose()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_run()))
