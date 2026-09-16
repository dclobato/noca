//  NOCA -- Next Online Contest Administrator
//  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
//  This program is distributed in the hope that it will be useful,
//  but WITHOUT ANY WARRANTY; without even the implied warranty of
//  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

package org.noca.animator.remote.core

/**
 * The result of one command attempt.
 *
 * The distinction that matters is [StatedRefusal] versus [Ambiguous]. A refusal
 * the server *described* — `400`, `403`, `404`, `409`, `422` — changed nothing:
 * no fenced save ran, no event was published, and the operator may correct and
 * resend at once. Anything else — no HTTP status at all, or any `5xx` including
 * the reveal store's `503` — may have arrived *after* a fenced save committed,
 * so the command's effect is genuinely unknown and the controls must lock until
 * authoritative state is reloaded. Collapsing these two into one "error" is
 * exactly how an operator double-reveals a team in front of an audience.
 */
sealed interface CommandOutcome {

    /** The server applied (or replayed) the command and returned a projection. */
    data class Confirmed(val projection: RevealProjection) : CommandOutcome

    /**
     * The credential has no ceremony yet — `GET /control/state` answered `404`.
     *
     * Not an error: it is the honest answer before `start-reveal`.
     */
    data object NoCeremony : CommandOutcome

    /** The server refused and said why; nothing was applied. */
    data class StatedRefusal(val status: Int, val detail: String?) : CommandOutcome

    /**
     * The command's effect is unknown.
     *
     * @property status The `5xx` status, or `null` when no response arrived.
     * @property cause Diagnostic text for the operator-facing banner.
     */
    data class Ambiguous(val status: Int?, val cause: String) : CommandOutcome

    /** The credential was rejected; it has been forgotten and must be re-entered. */
    data object AuthFailure : CommandOutcome

    /**
     * Nothing was sent.
     *
     * Either no credential is held, another command is in flight, or the client
     * is locked after an ambiguous outcome. A suppressed command reached no
     * network at all, which is what makes the lock a real safety property rather
     * than a UI hint.
     */
    data object Suppressed : CommandOutcome

    /**
     * The stored ceremony state cannot be read (`500`, unusable session).
     *
     * Recoverable only by `start-reveal` with `restart=true`, which replaces the
     * state instead of loading it.
     */
    data class StateUnusable(val detail: String) : CommandOutcome

    /**
     * A state *read* failed.
     *
     * Kept apart from [Ambiguous] because a read cannot have mutated anything:
     * it leaves the controls hidden until a successful reload, but it never sets
     * the ambiguous-outcome lock.
     */
    data class StateLoadFailed(val status: Int?, val cause: String) : CommandOutcome
}

/**
 * The result of a multi-step sequence such as "Step 10".
 *
 * @property requested How many single commands were asked for.
 * @property completed How many were confirmed before the sequence stopped.
 * @property last The outcome that ended the sequence.
 */
data class SequenceOutcome(
    val requested: Int,
    val completed: Int,
    val last: CommandOutcome,
)

/** Whether this process may issue ceremony mutations. */
enum class ControllerLeaseState {
    UNCLAIMED,
    ACTIVE,
    READ_ONLY,
    LOST,
    UNAVAILABLE,

    /**
     * The animator refused this app's version and will never grant it a lease.
     *
     * Terminal, and deliberately not [UNAVAILABLE]: an unavailable lease is
     * worth retrying and a refused version is not, so folding the two together
     * would leave an operator tapping "Retry lease" at a problem only a new APK
     * fixes. It is also not [READ_ONLY] or [LOST], which both say a *controller*
     * took the scope and invite a takeover that cannot work either.
     */
    UPGRADE_REQUIRED,
}

/**
 * Result of a team-media cue.
 *
 * Deliberately its own type rather than a [CommandOutcome]. A cue answers `204`,
 * so there is no projection to carry, and — more importantly — it has no
 * *ambiguous* case at all. A reveal command that fails opaquely may or may not
 * have moved the ceremony, which is what the ambiguity lock exists for; a cue
 * either reached the projectors or did not, and pressing again is the correct,
 * harmless response either way. Modelling it as a [CommandOutcome] would invite
 * exactly the lock this must never engage.
 *
 * Note that [Sent] means the animator accepted and published it, never that a
 * projector rendered it: the cue is not replayed, and a browser that was
 * disconnected at that instant simply never sees it.
 */
sealed interface MediaCueOutcome {
    /** Accepted and published to the ceremony's scope. */
    data object Sent : MediaCueOutcome

    /** The server stated a reason; nothing was published. */
    data class Refused(val status: Int, val detail: String?) : MediaCueOutcome

    /** The request never completed. Retrying is safe. */
    data class Failed(val cause: String) : MediaCueOutcome

    /** The credential was rejected; it has been forgotten. */
    data object AuthFailure : MediaCueOutcome

    /** Not dispatched: no credential, no ownership, or a request already in flight. */
    data object Suppressed : MediaCueOutcome
}

/** Result of a controller-lease operation. */
sealed interface LeaseOutcome {
    data class Active(val lease: ControllerLeaseResponse) : LeaseOutcome
    data object ReadOnly : LeaseOutcome
    data object Lost : LeaseOutcome
    data class Unavailable(val cause: String) : LeaseOutcome
    data object AuthFailure : LeaseOutcome
    data object Released : LeaseOutcome
    data object Suppressed : LeaseOutcome

    /**
     * The animator refused this app's version; no lease will ever be granted.
     *
     * Both fields are nullable because a proxy can damage the body on the way
     * back. The status alone is the decision -- the text only improves what the
     * banner can say -- so a mangled body must not demote the outcome to a
     * retryable [Unavailable].
     *
     * @property detail The server's own explanation, when it arrived intact.
     * @property serverVersion The animator's version, for the operator to quote.
     */
    data class UpgradeRequired(val detail: String?, val serverVersion: String?) : LeaseOutcome
}

/**
 * Consecutive heartbeat blips (transport failure or `503`) tolerated inside the
 * lease TTL before the ticker gives up and surfaces an ownership problem.
 *
 * The server's validator requires `TTL >= 3x heartbeat`, so two missed ticks
 * (~20 s at the default 10 s cadence) still leave comfortable margin before a
 * 45 s lease expires — a one-second network blip must not cost command
 * authority plus a manual recovery click.
 */
const val MAX_MISSED_HEARTBEATS: Int = 2

/** What the heartbeat ticker should do after one renewal attempt. */
enum class HeartbeatStep {
    /** Renewal confirmed; reset the miss counter and keep the cadence. */
    CONFIRMED,

    /** No authoritative answer (transport busy with a command, or a blip still inside the miss budget); retry next tick. */
    RETRY,

    /** Ownership ended or is unverifiable within the budget; surface the outcome and stop the loop. */
    TERMINATE,
}

/**
 * Pure decision for the heartbeat loop, so the "a suppressed renewal must not
 * kill the ticker" rule is testable on a plain JVM without Android types.
 *
 * [LeaseOutcome.UpgradeRequired] needs no branch of its own: it falls to
 * [HeartbeatStep.TERMINATE], which is exactly right. A version the animator has
 * refused will be refused again a tick later, so the only thing a retry could
 * add is a doomed request behind a banner the operator is already reading.
 */
fun heartbeatStep(outcome: LeaseOutcome, missedHeartbeats: Int): HeartbeatStep = when {
    outcome is LeaseOutcome.Active -> HeartbeatStep.CONFIRMED
    outcome is LeaseOutcome.Suppressed -> HeartbeatStep.RETRY
    outcome is LeaseOutcome.Unavailable && missedHeartbeats < MAX_MISSED_HEARTBEATS -> HeartbeatStep.RETRY
    else -> HeartbeatStep.TERMINATE
}
