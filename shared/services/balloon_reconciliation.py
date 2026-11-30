#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Keep the contest's physical balloon tasks aligned with final judgments."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import RowMapping, and_, case, delete, func, literal, or_, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from shared.contest_event_payloads import normalize_payload
from shared.contest_events import ContestEventKind, ContestEventVisibility
from shared.db_datetime import as_utc
from shared.db_schema import (
    contest_events,
    contests,
    judging_fixes,
    pending_rejudges,
    problems,
    submission_judgment_audit,
    submission_judgments,
    submissions,
    tasks,
    users,
    verdict_overrides,
)
from shared.enumerations import JudgmentStatus, TaskType, Verdict
from shared.services.judgment_provenance import current_judgment_generation
from shared.timing import compute_timestamp_seconds

type BalloonDB = AsyncConnection | AsyncSession
_DELIVERIES = (TaskType.BALLOON, TaskType.FIRST_BALLOON)
_EMPTY_SOURCE_HASH = sha256(b"").hexdigest()


@dataclass(frozen=True)
class _Change:
    """Describe a task change for the staff-only event log."""

    kind: ContestEventKind
    team_id: str
    task_type: TaskType
    task_id: str | None
    balloon_type: TaskType
    action: str | None = None


def _task_values(
    *, problem_id: str, team_id: str, kind: TaskType, start: datetime, now: datetime, delivery_id: str | None = None
) -> dict[str, object]:
    """Build either a delivery or the collection of a specific delivery."""
    return {
        "id": str(uuid4()),
        "problem_id": problem_id,
        "team_id": team_id,
        "type": kind,
        "retrieval_delivery_id": delivery_id,
        "source_code": "",
        "source_hash": _EMPTY_SOURCE_HASH,
        "source_size_bytes": 0,
        "created_at": now,
        "updated_at": now,
        "created_timestamp_seconds": compute_timestamp_seconds(start, now),
    }


async def _record_changes(
    db: BalloonDB,
    changes: list[_Change],
    *,
    contest_id: str,
    problem_id: str,
    cause_id: str | None,
    start: datetime,
    now: datetime,
) -> None:
    """Persist staff-only balloon changes in the caller's transaction."""
    if not changes:
        return
    names = dict(
        (await db.execute(select(users.c.id, users.c.fullname).where(users.c.id.in_({c.team_id for c in changes}))))
        .tuples()
        .all()
    )
    visibility = ContestEventVisibility.STAFF
    await db.execute(
        contest_events.insert(),
        [
            {
                "id": str(uuid4()),
                "contest_id": contest_id,
                "kind": change.kind.value,
                "visibility": visibility.value,
                "actor_label": "System",
                "created_at": now,
                "timestamp_seconds": compute_timestamp_seconds(start, now),
                "problem_id": problem_id,
                "team_id": change.team_id,
                "task_id": change.task_id,
                "caused_by_event_id": cause_id,
                "payload": normalize_payload(
                    change.kind,
                    visibility,
                    {
                        "public": {},
                        "staff": {
                            "task": {
                                "task_type": change.task_type.value,
                                "team": names.get(change.team_id),
                                "balloon_type": change.balloon_type.value,
                            },
                            **({"action": change.action} if change.action is not None else {}),
                        },
                    },
                ),
            }
            for change in changes
        ],
    )


async def _withdraw_delivery(
    db: BalloonDB, row: RowMapping, *, problem_id: str, start: datetime, now: datetime
) -> _Change:
    """Remove an unclaimed delivery or enqueue collection of a handled one."""
    delivery_id, team_id, kind = row["id"], row["team_id"], row["type"]
    if row["acquired_at"] is None and (row["finished_at"] is None or row["auto_concluded"]):
        await db.execute(delete(tasks).where(tasks.c.id == delivery_id))
        return _Change(ContestEventKind.BALLOON_TASK_REMOVED, team_id, kind, None, kind)
    await db.execute(update(tasks).where(tasks.c.id == delivery_id).values(balloon_revoked=True))
    retrieval = _task_values(
        problem_id=problem_id,
        team_id=team_id,
        kind=TaskType.REVOKE_BALLOON,
        start=start,
        now=now,
        delivery_id=delivery_id,
    )
    await db.execute(tasks.insert().values(**retrieval))
    return _Change(ContestEventKind.BALLOON_REVOKED, team_id, TaskType.REVOKE_BALLOON, str(retrieval["id"]), kind)


def _unclaimed_retrievals(rows: list[RowMapping]) -> dict[tuple[str, TaskType], tuple[str, str]]:
    """Index reversible collections by team and the exact type of balloon."""
    deliveries = {row["id"]: row for row in rows if row["type"] in _DELIVERIES and row["balloon_revoked"]}
    candidates: dict[tuple[str, TaskType], tuple[str, str]] = {}
    for row in rows:
        if (
            row["type"] != TaskType.REVOKE_BALLOON
            or row["balloon_revoked"]
            or row["acquired_at"] is not None
            or row["finished_at"] is not None
        ):
            continue
        delivery = deliveries.get(row["retrieval_delivery_id"])
        if delivery is not None:
            candidates.setdefault((row["team_id"], delivery["type"]), (row["id"], delivery["id"]))
    return candidates


async def _current_acceptances(db: BalloonDB, problem_id: str, generation: int, *, accept_pe: bool) -> list[RowMapping]:
    """Use final accepted solves, holding each open rejudge at its previous verdict."""
    audit = submission_judgment_audit
    pending = (
        select(
            audit.c.submission_id,
            audit.c.related_judgment_id,
            audit.c.from_verdict,
            func.row_number()
            .over(
                partition_by=audit.c.submission_id,
                order_by=(audit.c.created_at, audit.c.id),
            )
            .label("request_order"),
        )
        .join(pending_rejudges, pending_rejudges.c.event_id == audit.c.contest_event_id)
        .where(pending_rejudges.c.problem_id == problem_id, audit.c.event_type == "REJUDGE_REQUESTED")
        .subquery()
    )
    verdicts = (Verdict.AC, Verdict.PE) if accept_pe else (Verdict.AC,)
    judgment = submission_judgments
    previous = judgment.alias("previous_judgment")
    has_override = select(1).where(verdict_overrides.c.judgment_id == judgment.c.id).exists().correlate(judgment)
    use_current = or_(pending.c.submission_id.is_(None), has_override)
    effective_verdict = case((use_current, judgment.c.final_verdict), else_=pending.c.from_verdict)
    effective_generation = case((use_current, judgment.c.test_data_generation), else_=previous.c.test_data_generation)
    return list(
        (
            await db.execute(
                select(
                    submissions.c.id,
                    submissions.c.team_id,
                    submissions.c.timestamp_seconds,
                    case((use_current, judgment.c.id)).label("judgment_id"),
                )
                .outerjoin(pending, and_(pending.c.submission_id == submissions.c.id, pending.c.request_order == 1))
                .outerjoin(previous, previous.c.id == pending.c.related_judgment_id)
                .outerjoin(
                    judgment,
                    and_(judgment.c.submission_id == submissions.c.id, judgment.c.status == JudgmentStatus.DONE),
                )
                .where(
                    submissions.c.problem_id == problem_id,
                    current_judgment_generation(effective_generation, literal(generation)),
                    effective_verdict.in_(verdicts),
                )
                .order_by(submissions.c.timestamp_seconds, submissions.c.created_at, submissions.c.id)
            )
        ).mappings()
    )


async def reconcile_problem_balloons(
    db: BalloonDB,
    problem_id: str,
    *,
    cause_id: str | None = None,
    submission_id: str | None = None,
    judgment_id: str | None = None,
    override_timestamp_seconds: int | None = None,
) -> dict[str, str]:
    """Reconcile one problem under its writer lock and return new deliveries by team.

    A normal judge supplies its accepted submission (and optionally its exact
    judgment). A rejudge settlement or override passes its event as the cause.
    Active delivery rows describe what staff may have already handed out.
    Ordinary rejudges keep their previous verdict until settlement. A pending
    judging-data fix defers the entire problem.
    The caller commits along with its verdict or settlement.
    """
    problem = (
        await db.execute(
            select(problems.c.contest_id, problems.c.artifact_generation)
            .where(problems.c.id == problem_id)
            # Compatible with the KEY SHARE already held by human judging flows.
            .with_for_update(key_share=True)
        )
    ).one_or_none()
    if problem is None:
        return {}
    if await db.scalar(select(judging_fixes.c.event_id).where(judging_fixes.c.problem_id == problem_id).limit(1)):
        return {}
    contest = (await db.execute(select(contests).where(contests.c.id == problem.contest_id))).mappings().one()
    start = as_utc(contest["start_time"])
    end = start + timedelta(minutes=contest["duration_minutes"])
    if not start <= datetime.now(UTC) <= end:
        return {}
    accepted = await _current_acceptances(db, problem_id, problem.artifact_generation, accept_pe=contest["accept_pe"])
    trigger = next(
        (
            row
            for row in accepted
            if row["id"] == submission_id
            and row["judgment_id"] is not None
            and (judgment_id is None or row["judgment_id"] == judgment_id)
        ),
        None,
    )
    if submission_id is not None and trigger is None:
        return {}
    rows = list(
        (
            await db.execute(
                select(tasks)
                .where(tasks.c.problem_id == problem_id, tasks.c.type.in_((*_DELIVERIES, TaskType.REVOKE_BALLOON)))
                .order_by(tasks.c.created_at.desc(), tasks.c.id)
                .with_for_update()
            )
        ).mappings()
    )
    now = datetime.now(UTC)
    if now > end:
        return {}
    freeze_seconds = contest["stop_updating_scoreboard"] * 60
    frozen = now > start + timedelta(seconds=freeze_seconds)
    changed_at = trigger["timestamp_seconds"] if trigger is not None else override_timestamp_seconds
    if frozen and changed_at is not None and changed_at > freeze_seconds:
        return {}
    visible = {row["team_id"]: None for row in accepted if not frozen or row["timestamp_seconds"] <= freeze_seconds}
    winner = next(iter(visible), None)
    desired = dict.fromkeys(visible, TaskType.BALLOON)
    if winner is not None:
        desired[winner] = TaskType.FIRST_BALLOON

    changes = []
    retained = set()
    displaced = set()
    for row in rows:
        team, kind = row["team_id"], row["type"]
        if kind not in _DELIVERIES or row["balloon_revoked"]:
            continue
        if desired.get(team) == kind and team not in retained:
            retained.add(team)
            continue
        if kind == TaskType.FIRST_BALLOON or desired.get(team) is not None:
            displaced.add(team)
        changes.append(await _withdraw_delivery(db, row, problem_id=problem_id, start=start, now=now))

    reusable = _unclaimed_retrievals(rows)
    created = {}
    for team, kind in desired.items():
        if team in retained:
            continue
        swap = team in displaced or (kind == TaskType.FIRST_BALLOON and bool(displaced))
        if trigger is not None and team != trigger["team_id"] and not swap:
            continue
        if frozen and not swap and kind != TaskType.FIRST_BALLOON:
            continue
        if pair := reusable.get((team, kind)):
            retrieval_id, delivery_id = pair
            await db.execute(update(tasks).where(tasks.c.id == retrieval_id).values(balloon_revoked=True))
            await db.execute(update(tasks).where(tasks.c.id == delivery_id).values(balloon_revoked=False))
            changes.append(_Change(ContestEventKind.BALLOON_TASK_ADJUSTED, team, kind, delivery_id, kind, "restored"))
        else:
            values = _task_values(problem_id=problem_id, team_id=team, kind=kind, start=start, now=now)
            await db.execute(tasks.insert().values(**values))
            task_id = created[team] = str(values["id"])
            if cause_id is not None or swap:
                changes.append(_Change(ContestEventKind.BALLOON_TASK_ADJUSTED, team, kind, task_id, kind, "created"))
    await _record_changes(
        db, changes, contest_id=problem.contest_id, problem_id=problem_id, cause_id=cause_id, start=start, now=now
    )
    return created
