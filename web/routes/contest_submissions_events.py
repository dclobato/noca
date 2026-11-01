#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from typing import cast

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from shared.enumerations import RoleEnum
from shared.queue_schema import VerdictEvent
from web.dependencies import ContestContext, ensure_allowed_role, get_contest_context
from web.models.contest import Contest
from web.models.users import UberAdmin, User
from web.routes.contest_submissions_helpers import _ALLOWED
from web.services.judging_service import get_judging_history
from web.services.sse_limits import enforce_submissions_events_slots
from web.services.user_read_rate_limit import web_user_read_rate_limit
from web.services.valkey_service import ValkeyRuntime

logger = logging.getLogger(__name__)

_LIVE_SCOREBOARD_ROLES = (RoleEnum.UBERADMIN, RoleEnum.ADMIN, RoleEnum.JUDGE)

router = APIRouter(prefix="/c/{slug}/submissions", tags=["contest_submissions"])


def _actor_has_live_scoreboard_visibility(actor: UberAdmin | User, contest: Contest) -> bool:
    if isinstance(actor, UberAdmin):
        return True
    if actor.role in _LIVE_SCOREBOARD_ROLES:
        return True
    return not contest.is_scoreboard_frozen


def _shape_sse_payload(event: VerdictEvent, actor: UberAdmin | User, contest: Contest) -> str:
    if _actor_has_live_scoreboard_visibility(actor, contest):
        payload: dict[str, str | None] = {
            "kind": "verdict-update",
            "update_kind": event.update_kind,
            "submission_id": event.submission_id,
            "team_id": event.team_id,
            "problem_id": event.problem_id,
            "verdict": event.verdict,
            "contest_id": event.contest_id,
        }
    else:
        payload = {"kind": "verdict-update"}
    return f"data: {json.dumps(payload)}\n\n"


async def _iter_verdict_sse_events(
    *,
    runtime: ValkeyRuntime,
    contest_id: str,
    actor: UberAdmin | User,
    contest: Contest,
    is_disconnected: Callable[[], Awaitable[bool]],
    heartbeat_interval_seconds: float = 15,
    reconnect_delay_seconds: float = 1,
) -> AsyncIterator[str]:
    while not await is_disconnected():
        event_iter = cast(AsyncGenerator[VerdictEvent], runtime.iter_verdict_events())
        if await is_disconnected():
            break

        next_event_task: asyncio.Task[VerdictEvent] | None = None
        try:
            while not await is_disconnected():
                if next_event_task is None:
                    next_event_task = asyncio.create_task(anext(event_iter))

                done, _ = await asyncio.wait({next_event_task}, timeout=heartbeat_interval_seconds)
                if not done:
                    yield "data: ping\n\n"
                    continue

                try:
                    event = next_event_task.result()
                except StopAsyncIteration:
                    logger.info("Verdict SSE source ended; reopening pub/sub stream")
                    break
                finally:
                    next_event_task = None

                if event.contest_id is None or event.contest_id == contest_id:
                    yield _shape_sse_payload(event, actor, contest)
        finally:
            if next_event_task is not None:
                next_event_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration, Exception):
                    await next_event_task

            with contextlib.suppress(Exception):
                await event_iter.aclose()

        if not await is_disconnected():
            await asyncio.sleep(reconnect_delay_seconds)


# Per route rather than on the router: the SSE stream below is one long-lived
# connection bounded by its own slot lease, and counting the request that opens
# it against a per-minute read ceiling would mean nothing.
@router.get(
    "/{submission_id}/judging-history",
    name="submission_judging_history",
    dependencies=[Depends(web_user_read_rate_limit)],
)
async def judging_history(
    submission_id: str,
    ctx: ContestContext = Depends(get_contest_context),
) -> JSONResponse:
    history = await get_judging_history(ctx.session, submission_id, ctx.actor, ctx.contest)
    return JSONResponse(history.model_dump(mode="json"))


@router.get("/events", name="contest_submissions_events", dependencies=[Depends(enforce_submissions_events_slots)])
async def submissions_events(
    request: Request,
    ctx: ContestContext = Depends(get_contest_context),
) -> Response:
    """Stream freeze-aware verdict events for this contest's submissions pages.

    ``enforce_submissions_events_slots`` holds a ``web:sse`` per-IP and per-actor
    slot for the life of the stream (``429`` when either is exhausted); the
    request session is closed before streaming so no pooled connection is pinned.
    """
    ensure_allowed_role(ctx.actor, _ALLOWED)
    contest_id = str(ctx.contest.id)
    actor = ctx.actor
    contest = ctx.contest
    await ctx.session.close()

    async def _stream() -> AsyncIterator[str]:
        runtime = request.app.state.valkey_runtime
        async for chunk in _iter_verdict_sse_events(
            runtime=runtime,
            contest_id=contest_id,
            actor=actor,
            contest=contest,
            is_disconnected=request.is_disconnected,
        ):
            yield chunk

    return StreamingResponse(_stream(), media_type="text/event-stream")
