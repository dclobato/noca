#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Authenticated reveal control API for one enabled contest.

Every route here is protected by three independent gates, applied in this order
by ``ControlContest`` → ``OperatorScope``:

1. **Contest** — an unknown slug and an animator-disabled contest are the same
   bare ``404``.
2. **Kill switch** — ``NOCA_ANIMATOR_ENABLE_CONTROL``, checked inside
   ``ControlContest`` *after* the contest resolves, answering that same ``404``.
   It is deliberately not a router-level dependency: FastAPI resolves those
   before parameter dependencies, which would invert the required order.
3. **Credential** — the ``Authorization: Bearer`` token, resolved through the
   shared digest service to exactly one authorized scope.

The order is what keeps the gates from leaking each other: a token is never
consulted for a contest the caller is not allowed to know exists, and a
deployment with control switched off never answers in an authentication shape.

Every request that reaches a control operation is audited **exactly once**, by
the :class:`~animator.routes.control_audit_route.ControlAuditRoute` boundary this
router installs. Nothing here logs directly: gates, dependencies, and routes only
*note* what they know onto the request, and the boundary emits the single record
when the request finishes — so refusals that never reach a route function (gate
``404``s, credential ``403``s, body-validation ``422``s) are audited on the same
line format as accepted commands, and no request can produce two records.

**Credentials never travel in a URL.** They are read from the ``Authorization``
header only, so they cannot land in an access log, a ``Referer``, or browser
history. Nothing logged or returned here contains the token or its digest.

**Scope is not caller-supplied after start.** ``start-reveal`` accepts a
``site_id`` solely so it can be compared for exact equality with the token's own
scope (``None`` included); every later command derives its scope from the
credential, so a valid site token can never drive the global ceremony or another
site's.

**A retry is safe when it carries its key.** Every mutating command accepts an
optional ``Idempotency-Key`` header. Repeating the command just applied returns
that command's own result — a plain ``200`` — without moving the ceremony;
repeating one the ceremony has moved past, or reusing a key for a different
command, is a stated ``409`` that changed nothing. Without a key the command is
applied as sent, which is why an operator facing an ambiguous outcome and no key
must reload state rather than retry.
"""

from __future__ import annotations

from fastapi import APIRouter, Request

from animator.dependencies import (
    FORBIDDEN_DETAIL,
    ControlContest,
    ControllerId,
    DbSession,
    FeedCache,
    IdempotencyKey,
    OperatorScope,
    RevealStore,
    get_feed_cache,
)
from animator.models.control import EmptyCommandRequest, JumpTeamRequest, StartRevealRequest
from animator.models.query_records import ContestRecord
from animator.models.responses import RevealProjectionResponse
from animator.routes.control_audit_route import ControlAuditRoute
from animator.routes.control_errors import _ERROR_MAP as _ERROR_MAP
from animator.routes.control_errors import _MAPPED_ERRORS, mapped_refusal, refuse
from animator.services import control_service
from animator.services.control_audit import note_control_outcome, scope_label
from animator.services.reveal_engine import RevealTransition
from shared.reveal_schema import RevealCommand
from shared.services.animator_access_service import ResolvedScope

router = APIRouter(
    prefix="/c/{slug}/control",
    tags=["animator-control"],
    route_class=ControlAuditRoute,
)


def _project(projection: RevealTransition) -> RevealProjectionResponse:
    """Convert a service projection to its safe response model."""
    return RevealProjectionResponse.from_projection(
        projection.state, projection.teams, projection.next_cell, restart_notice=projection.restart_notice
    )


async def _run(
    request: Request,
    db: DbSession,
    store: RevealStore,
    contest: ContestRecord,
    scope: ResolvedScope,
    *,
    controller_id: str,
    command: RevealCommand,
    idempotency_key: str | None,
    team_id: str | None = None,
    restart: bool = False,
) -> RevealProjectionResponse:
    """Execute one mutating command and map every failure to its status.

    Args:
        request: Current request, for structured logging and the feed cache.
        db: Active database session.
        store: The durable reveal-session store.
        contest: The enabled contest.
        scope: The scope the operator's credential authorizes.
        controller_id: Opaque id that must own the controller lease.
        command: The command to apply.
        idempotency_key: The caller's key, when one was sent.
        team_id: Jump target; only for ``jump``.
        restart: Explicit restart opt-in; only for ``start``.

    Returns:
        The safe projection of the state that was just persisted — or, for a
        recognized retry, of the state that command already persisted.

    Raises:
        HTTPException: With the mapped status for every refusal.
    """
    label = scope_label(scope.site_id)
    try:
        result = await control_service.execute_command(
            db,
            store,
            contest,
            controller_id=controller_id,
            site_id=scope.site_id,
            command=command,
            team_id=team_id,
            restart=restart,
            idempotency_key=idempotency_key,
            cache=get_feed_cache(request),
            expected_generation=request.headers.get("X-Animator-Dataset-Generation"),
        )
    except _MAPPED_ERRORS as exc:
        raise mapped_refusal(request, exc, contest_id=contest.id, scope=label) from exc

    if result.replayed:
        # A success, but not a command: nothing was saved and nothing published.
        # Auditing it as "success" would count one operator action twice and hide
        # exactly the retries this mechanism exists to make visible.
        note_control_outcome(request, outcome="replayed")
    return _project(result.transition)


@router.post("/start-reveal", name="animator_control_start", response_model=RevealProjectionResponse)
async def start_reveal(
    request: Request,
    contest: ControlContest,
    db: DbSession,
    store: RevealStore,
    scope: OperatorScope,
    controller_id: ControllerId,
    idempotency_key: IdempotencyKey,
    body: StartRevealRequest | None = None,
) -> RevealProjectionResponse:
    """Open — or explicitly restart — the ceremony this credential authorizes.

    The body's ``site_id`` is compared for **exact** equality with the token's
    own scope, ``None`` included: a site token may only start its own site's
    ceremony, and a global token may only start the global one. A mismatch gets
    the same uniform ``403`` an invalid token does, so the body cannot be used to
    enumerate sites.

    An already ``revealing`` or ``done`` session is refused with ``409`` unless
    ``restart`` is true; an ``idle`` session (a fresh one, or one returned to
    idle by ``reset``) starts normally.
    """
    payload = body or StartRevealRequest()
    if payload.site_id != scope.site_id:
        raise refuse(request, status=403, detail=FORBIDDEN_DETAIL, outcome="scope_mismatch")
    return await _run(
        request,
        db,
        store,
        contest,
        scope,
        controller_id=controller_id,
        command="start",
        idempotency_key=idempotency_key,
        restart=payload.restart,
    )


@router.post("/step", name="animator_control_step", response_model=RevealProjectionResponse)
async def step(
    request: Request,
    contest: ControlContest,
    db: DbSession,
    store: RevealStore,
    scope: OperatorScope,
    controller_id: ControllerId,
    idempotency_key: IdempotencyKey,
    body: EmptyCommandRequest | None = None,
) -> RevealProjectionResponse:
    """Reveal exactly one relevant frozen submission.

    Takes no input: ``body`` exists only so that a request carrying unexpected
    JSON (a smuggled ``site_id``, say) is rejected with ``422`` rather than
    silently ignored.
    """
    return await _run(
        request,
        db,
        store,
        contest,
        scope,
        controller_id=controller_id,
        command="step",
        idempotency_key=idempotency_key,
    )


@router.post("/back", name="animator_control_back", response_model=RevealProjectionResponse)
async def back(
    request: Request,
    contest: ControlContest,
    db: DbSession,
    store: RevealStore,
    scope: OperatorScope,
    controller_id: ControllerId,
    idempotency_key: IdempotencyKey,
    body: EmptyCommandRequest | None = None,
) -> RevealProjectionResponse:
    """Un-reveal the most recent submission (an exact ``pop``).

    Takes no input; ``body`` only rejects unexpected JSON with ``422``.
    """
    return await _run(
        request,
        db,
        store,
        contest,
        scope,
        controller_id=controller_id,
        command="back",
        idempotency_key=idempotency_key,
    )


@router.post("/jump-pending", name="animator_control_jump_pending", response_model=RevealProjectionResponse)
async def jump_pending(
    request: Request,
    contest: ControlContest,
    db: DbSession,
    store: RevealStore,
    scope: OperatorScope,
    controller_id: ControllerId,
    idempotency_key: IdempotencyKey,
    body: EmptyCommandRequest | None = None,
) -> RevealProjectionResponse:
    """Advance cursor-only steps until the next pending cell is focused.

    Takes no input; ``body`` only rejects unexpected JSON with ``422``.
    """
    return await _run(
        request,
        db,
        store,
        contest,
        scope,
        controller_id=controller_id,
        command="jump_pending",
        idempotency_key=idempotency_key,
    )


@router.post("/reset", name="animator_control_reset", response_model=RevealProjectionResponse)
async def reset(
    request: Request,
    contest: ControlContest,
    db: DbSession,
    store: RevealStore,
    scope: OperatorScope,
    controller_id: ControllerId,
    idempotency_key: IdempotencyKey,
    body: EmptyCommandRequest | None = None,
) -> RevealProjectionResponse:
    """Empty the reveal log and return the ceremony to ``idle``.

    Takes no input; ``body`` only rejects unexpected JSON with ``422``.
    """
    return await _run(
        request,
        db,
        store,
        contest,
        scope,
        controller_id=controller_id,
        command="reset",
        idempotency_key=idempotency_key,
    )


@router.post("/jump-team", name="animator_control_jump_team", response_model=RevealProjectionResponse)
async def jump_team(
    request: Request,
    contest: ControlContest,
    db: DbSession,
    store: RevealStore,
    scope: OperatorScope,
    controller_id: ControllerId,
    idempotency_key: IdempotencyKey,
    body: JumpTeamRequest,
) -> RevealProjectionResponse:
    """Replay ordinary steps until ``team_id`` is the focused team."""
    return await _run(
        request,
        db,
        store,
        contest,
        scope,
        controller_id=controller_id,
        command="jump",
        idempotency_key=idempotency_key,
        team_id=body.team_id,
    )


@router.get("/state", name="animator_control_state", response_model=RevealProjectionResponse)
async def state(
    request: Request,
    contest: ControlContest,
    db: DbSession,
    store: RevealStore,
    scope: OperatorScope,
    cache: FeedCache,
) -> RevealProjectionResponse:
    """Return the current projection without locking, mutating, or publishing."""
    label = scope_label(scope.site_id)
    try:
        projection = await control_service.load_projection(db, store, contest, site_id=scope.site_id, cache=cache)
    except _MAPPED_ERRORS as exc:
        raise mapped_refusal(request, exc, contest_id=contest.id, scope=label) from exc

    return _project(projection)
