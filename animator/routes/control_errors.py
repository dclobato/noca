#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Shared HTTP and audit mapping for reveal operator refusals."""

import logging

from fastapi import HTTPException, Request

from animator.services.control_audit import note_control_outcome
from animator.services.control_service import (
    ActiveSessionError,
    MissingSessionError,
    ReusedKeyError,
    SupersededCommandError,
)
from animator.services.controller_lease_service import (
    ControllerLeaseContendedError,
    ControllerLeaseLostError,
    ControllerLeaseUnavailableError,
)
from animator.services.rejudge_reveal import RevealRejudgePendingError, StaleRevealGenerationError
from animator.services.reveal_engine import (
    NoPendingSubmissionError,
    RevealNotStartedError,
    UnknownTeamError,
    UnreachableTeamError,
)
from animator.services.reveal_loader import UnknownSiteError
from animator.services.reveal_session_store import (
    RevealStoreLockedError,
    RevealStoreLockLostError,
    RevealStorePayloadError,
    RevealStoreUnavailableError,
)

# Retain the existing log channel used by operator diagnostics.
logger = logging.getLogger("animator.routes.control")

_RETRY_AFTER_SECONDS = "1"
"""Retry hint for contention and store unavailability.

A reveal lock is held for exactly one load-decide-save round trip, so a retry a
second later is very likely to succeed. Corrupt persisted state deliberately
gets **no** such hint: retrying cannot repair it."""

# Exception -> (status, detail, outcome, retryable). Ordered most specific
# first; lookup is by isinstance, so a subclass must precede its base.
_ERROR_MAP: tuple[tuple[type[Exception], int, str, str, bool], ...] = (
    (
        ControllerLeaseLostError,
        409,
        "This controller no longer owns the ceremony.",
        "lease_lost",
        False,
    ),
    (
        ControllerLeaseContendedError,
        503,
        "Another command is mutating this reveal session; retry shortly.",
        "contended",
        True,
    ),
    (
        ControllerLeaseUnavailableError,
        503,
        "Controller ownership is unavailable; retry shortly.",
        "store_unavailable",
        True,
    ),
    (MissingSessionError, 404, "No reveal session has been started for this scope.", "no_session", False),
    (
        ActiveSessionError,
        409,
        "A reveal session is already active; reset it or restart explicitly.",
        "already_active",
        False,
    ),
    (
        SupersededCommandError,
        409,
        "That command was already applied and the ceremony has moved past it; reload the state.",
        "superseded",
        False,
    ),
    (
        ReusedKeyError,
        409,
        "That idempotency key already identifies a different command.",
        "key_reused",
        False,
    ),
    (UnknownSiteError, 404, "The credential's site does not belong to this contest.", "unknown_site", False),
    (UnknownTeamError, 400, "The requested team is not part of this ceremony's scope.", "unknown_team", False),
    (RevealNotStartedError, 409, "The reveal session has not been started.", "not_started", False),
    (
        NoPendingSubmissionError,
        409,
        "No pending submission remains in this ceremony.",
        "no_pending_submission",
        False,
    ),
    (
        UnreachableTeamError,
        409,
        "The requested team can no longer become the focused team.",
        "unreachable_team",
        False,
    ),
    (
        RevealStoreLockedError,
        503,
        "Another operator is mutating this reveal session; retry shortly.",
        "contended",
        True,
    ),
    (
        RevealStoreLockLostError,
        503,
        "Another operator is mutating this reveal session; retry shortly.",
        "contended",
        True,
    ),
    (
        RevealStoreUnavailableError,
        503,
        "The reveal session store is unavailable; retry shortly.",
        "store_unavailable",
        True,
    ),
    (
        RevealRejudgePendingError,
        503,
        "The ceremony is rebuilding after a rejudge. Retry shortly.",
        "rejudging",
        True,
    ),
    (
        StaleRevealGenerationError,
        409,
        "The ceremony changed. Reload its state before sending a command.",
        "stale_generation",
        False,
    ),
    (RevealStorePayloadError, 500, "The stored reveal session is unusable.", "corrupt_state", False),
)

_MAPPED_ERRORS = tuple(entry[0] for entry in _ERROR_MAP)


def refuse(
    request: Request,
    *,
    status: int,
    detail: str,
    outcome: str,
    retryable: bool = False,
) -> HTTPException:
    """Note a refusal and build the exception the route raises for it.

    The audit record is emitted once by :class:`ControlAuditRoute` when the
    request finishes, so a refusal noted here can never be double-counted with
    one noted by a dependency.
    """
    note_control_outcome(request, outcome=outcome)
    headers = {"Retry-After": _RETRY_AFTER_SECONDS} if retryable else None
    return HTTPException(status_code=status, detail=detail, headers=headers)


def mapped_refusal(
    request: Request,
    exc: Exception,
    *,
    contest_id: str,
    scope: str,
) -> HTTPException:
    """Map a service/engine/store failure to its audited HTTP refusal."""
    for exc_type, status, detail, outcome, retryable in _ERROR_MAP:
        if isinstance(exc, exc_type):
            if outcome == "corrupt_state":
                # Only unusable persisted state gets a traceback: it needs an
                # operator to look at it. Contention and a briefly unavailable
                # store are expected, self-healing conditions and stay at the
                # warning level the audit record already logs them at.
                logger.error(
                    "reveal state for contest=%s scope=%s is unusable",
                    contest_id,
                    scope,
                    exc_info=exc,
                )
            if isinstance(exc, StaleRevealGenerationError) and exc.restart_notice:
                detail = f"{exc.restart_notice} {detail}"
            return refuse(request, status=status, detail=detail, outcome=outcome, retryable=retryable)
    raise exc  # pragma: no cover - _MAPPED_ERRORS keeps this unreachable
