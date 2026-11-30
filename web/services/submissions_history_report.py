#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Administrative snapshots of all judging and dispatch history, without freeze rules."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import JudgmentStatus
from shared.services.contest_history_dispatches import load_contest_history_dispatches
from shared.services.judge_diagnostics_model import as_utc, seconds_between
from shared.services.render_spool import RenderJobSpec, RenderTemplate
from shared.timing import compute_timestamp_seconds
from web.models import Contest, SubmissionJudgment
from web.routes.contest_admin_problem_helpers import _label
from web.services.judging_service.history import compose_judging_history
from web.services.judging_service.history_data import load_history_data
from web.version import APP_VERSION

LEGACY = "Unavailable (legacy record)"
TEXT_LIMIT = 2000


def _text(value: Any, fallback: str = "N/A") -> str:
    """Bound diagnostics, explicitly marking every cut; never truncate record lists."""
    if value is None or value == "":
        return fallback
    text = str(value)
    return text[:TEXT_LIMIT] + " [truncated]" if len(text) > TEXT_LIMIT else text


def _value(value: Any) -> str | None:
    """Serialize enum values while preserving absent verdicts."""
    return str(value.value if hasattr(value, "value") else value) if value is not None else None


def _elapsed(total_seconds: int) -> str:
    """Format contest elapsed time without wrapping hours at the day boundary."""
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    total_minutes = total_seconds // 60
    unit = "minute" if total_minutes == 1 else "minutes"
    return f"{hours:02d}:{minutes:02d}:{seconds:02d} ({total_minutes} {unit})"


def _utc_time(value: datetime) -> str:
    """Format an actual timestamp independently of its contest-relative offset."""
    utc = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return f"{utc:%Y-%m-%d %H:%M:%S} UTC"


def _time(contest: Contest, value: datetime | None) -> str:
    """Show stored UTC time and elapsed contest time without inventing missing times."""
    if value is None:
        return "Not recorded"
    utc = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    seconds = compute_timestamp_seconds(contest.start_time, utc)
    return f"{_elapsed(seconds)} - {_utc_time(utc)}"


def _dispatch(contest: Contest, row: dict[str, Any], judgment: SubmissionJudgment) -> dict[str, Any]:
    """Keep attempt ownership, terminal outcome, and last-case verdict distinct."""
    current = bool(judgment.attempt_token) and judgment.attempt_token == row["attempt_token"]
    lost_claim = row["state"] == "active" and not current
    produced = current and row["state"] == "completed" and row["end_reason"] == "verdict"
    last = row["last_case"]
    queue_seconds = seconds_between(as_utc(row["queued_at"]), as_utc(row["dispatched_at"]))
    execution_seconds = seconds_between(as_utc(row["dispatched_at"]), as_utc(row["finished_at"]))
    return {
        "id": row["id"],
        "worker": row["worker_id"] or "Not recorded",
        "queued": _time(contest, row["queued_at"]),
        "started": _time(contest, row["dispatched_at"]),
        "finished": _time(contest, row["finished_at"]) if row["finished_at"] else "End time unavailable",
        "queue_seconds": queue_seconds,
        "queue_time": _elapsed(int(queue_seconds)) if queue_seconds is not None else "Unavailable",
        "execution_seconds": execution_seconds,
        "execution_time": _elapsed(int(execution_seconds)) if execution_seconds is not None else "Unavailable",
        "state": "abandoned (claim lost; end unrecorded)" if lost_claim else row["state"],
        "end_reason": row["end_reason"] or "Not recorded",
        "result": (_value(judgment.autojudge_verdict) or "Not recorded") if produced else "Not recorded",
        "last_case": {
            "ordinal": last["test_case_ordinal"],
            "attempt": last["attempt_number"],
            "verdict": _value(last["verdict"]) or "Not recorded",
            "failure": _value(last["failure_reason"]) or _value(last["crash_reason"]) or "N/A",
        }
        if last
        else None,
    }


def _judgment(contest: Contest, judgment: SubmissionJudgment, dispatches: list[dict[str, Any]]) -> dict[str, Any]:
    """Present current state together with retained evidence of historical failure."""
    failed = judgment.status == JudgmentStatus.FAILED or any(
        audit.event_type != "REJUDGE_REQUESTED"
        and (audit.from_status == JudgmentStatus.FAILED or audit.to_status == JudgmentStatus.FAILED)
        for audit in judgment.audit_logs
    )
    awaiting = (
        judgment.status == JudgmentStatus.QUEUED
        and judgment.started_at is None
        and judgment.operational_attempt_count == 0
        and judgment.last_operational_reason is None
        and not any(
            audit.to_status
            in {JudgmentStatus.DISPATCHED, JudgmentStatus.JUDGING, JudgmentStatus.DONE, JudgmentStatus.FAILED}
            for audit in judgment.audit_logs
        )
    )
    return {
        "id": judgment.id,
        "created": _time(contest, judgment.created_at),
        "finished": _time(contest, judgment.finished_at),
        "status": judgment.status.value,
        "historical_failure": failed,
        "autojudge": _value(judgment.autojudge_verdict) or "Not recorded",
        "final": _value(judgment.final_verdict) or "Not recorded",
        "error": _text(judgment.error_message),
        "compile_log": _text(judgment.compile_log),
        "hold": judgment.hold_reason,
        "operational_reason": _text(judgment.last_operational_reason),
        "attempt_count": judgment.operational_attempt_count,
        "held_at": _time(contest, judgment.held_at),
        "retry_not_before": _time(contest, judgment.retry_not_before),
        "dispatches": [_dispatch(contest, row, judgment) for row in dispatches],
        "dispatch_notice": "Awaiting dispatch" if awaiting else LEGACY,
    }


async def build_submissions_history_data(session: AsyncSession, contest: Contest) -> dict[str, Any]:
    """Load one contest's complete history with a constant query count."""
    data = await load_history_data(session, contest)
    dispatches = await load_contest_history_dispatches(session, str(contest.id))
    rows: list[dict[str, Any]] = []
    failures: set[str] = set()
    holds: set[str] = set()
    retries: set[str] = set()
    origins: dict[str, set[str]] = {
        key: set()
        for key in (
            "individual",
            "limit_change_batch",
            "failure_recovery_batch",
            "judging_fix",
            LEGACY,
        )
    }
    for submission in data.submissions:
        history = compose_judging_history(submission, contest, data)
        entries = []
        for entry in sorted(history.entries, key=lambda item: item.timestamp.replace(tzinfo=None)):
            row = entry.model_dump(mode="json")
            row["time"] = _time(contest, entry.timestamp)
            row["reason"] = _text(entry.reason, "N/A" if "confirmation" in entry.kind else LEGACY)
            if entry.kind == "rejudge":
                origins[entry.request_origin or LEGACY].add(submission.id)
                for key in ("actor_display", "actor_type", "actor_role", "batch_creator_display", "request_origin"):
                    row[key] = row[key] or LEGACY
            entries.append(row)
        judgments = [_judgment(contest, judgment, dispatches.get(judgment.id, [])) for judgment in submission.judgments]
        failed_predecessors = {
            audit.related_judgment_id
            for item in submission.judgments
            for audit in item.audit_logs
            if audit.event_type == "REJUDGE_REQUESTED" and audit.from_status == JudgmentStatus.FAILED
        }
        for judgment in judgments:
            judgment["historical_failure"] = judgment["historical_failure"] or judgment["id"] in failed_predecessors
        if any(judgment["historical_failure"] for judgment in judgments):
            failures.add(submission.id)
        current = next(
            (item for item in reversed(submission.judgments) if item.status != JudgmentStatus.SUPERSEDED), None
        )
        if current and current.status not in {JudgmentStatus.DONE, JudgmentStatus.FAILED}:
            if current.held_at is not None:
                holds.add(submission.id)
            elif current.retry_not_before is not None and current.last_operational_reason:
                retries.add(submission.id)
        rows.append(
            {
                "id": submission.id,
                "created": _time(contest, submission.created_at),
                "elapsed": _elapsed(submission.timestamp_seconds),
                "when": f"{_elapsed(submission.timestamp_seconds)} - {_utc_time(submission.created_at)}",
                "team": f"{submission.team.fullname} ({submission.team.username})",
                "problem": f"{_label(submission.problem.ordinal)} - {submission.problem.title}",
                "language": f"{submission.language.name} - {submission.language.version or 'Not recorded'}",
                "judgments": [
                    {**judgment, "events": [event for event in entries if event["judgment_id"] == judgment["id"]]}
                    for judgment in judgments
                ],
            }
        )
    return {
        "rows": rows,
        "totals": {
            "submissions": len(rows),
            "judgments": sum(len(row["judgments"]) for row in rows),
            "dispatches": sum(len(items) for items in dispatches.values()),
            "historical_failure": len(failures),
            "current_hold": len(holds),
            "current_retry": len(retries),
            "problems": len(failures | holds | retries),
            "rejudged": len(set().union(*origins.values())),
            "origins": {key: len(value) for key, value in origins.items()},
        },
    }


def submissions_history_spec(
    contest: Contest, data: dict[str, Any], *, base_url: str, brand_name: str
) -> RenderJobSpec:
    """Attach request-specific absolute links after reading request-independent cached data."""
    rows = [
        {**row, "url": f"{base_url.rstrip('/')}/c/{contest.login_slug}/submissions/{row['id']}/review"}
        for row in data["rows"]
    ]
    return RenderJobSpec(
        RenderTemplate.SUBMISSIONS_HISTORY,
        fields={"title": f"{contest.contest_name} — Submission history", "layout_version": "7"},
        data={**data, "rows": rows},
        footer_credit=f"Powered by {brand_name} v{APP_VERSION}",
        number_pages=True,
    )
