#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Valkey signalling between render producers and the renderer worker.

Like every NOCA queue, this one carries identifiers only: the render hash that
names a job directory in the spool (see :mod:`shared.services.render_spool`),
plus the token of one enqueue *attempt*. The bytes -- Markdown in, PDF out --
stay on the shared filesystem.

Three keys per job:

- ``render:queue:pending`` -- a list of ``<hash>:<attempt token>`` entries;
- ``render:job:<hash>`` -- the *deadline marker*, set NX with a TTL when the
  job is enqueued, holding the attempt token. Its existence deduplicates
  enqueues, and its expiry is the job's deadline: the renderer drops an
  attempt whose marker is gone (or now belongs to a newer attempt) before
  launching Chromium, since nobody is waiting for that attempt any more;
- ``render:error:<hash>`` -- a short-lived failure note, so the producer can
  report a failed render instead of polling until the deadline.

The token is what keeps a late worker from settling someone else's attempt:
if an attempt's marker expires while it renders and an admin retries, the new
attempt gets a new token, and the old worker's finish is a no-op on the
marker and the failure note -- it can neither delete the new marker nor stamp
its stale error over the retry. Settling compares and acts in one script.

There is no inflight list and no reaper. A job lost to a renderer crash keeps
its marker until the TTL, after which the next request enqueues it again; the
content-addressed cache makes the retry idempotent.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass

from shared.services.valkey_service import ValkeyRuntime

RENDER_PENDING_KEY = "render:queue:pending"
RENDER_MARKER_PREFIX = "render:job"
RENDER_ERROR_PREFIX = "render:error"

_ENQUEUE_SCRIPT = """
if redis.call("SET", KEYS[1], ARGV[2], "NX", "EX", ARGV[3]) then
    redis.call("DEL", KEYS[2])
    redis.call("LPUSH", KEYS[3], ARGV[1] .. ":" .. ARGV[2])
    return 1
end
return 0
"""

_DEQUEUE_SCRIPT = """
return redis.call("RPOP", KEYS[1])
"""

# Settle only the attempt that still owns the marker. A stale attempt's
# finish changes nothing: the newer attempt keeps its marker and no old
# failure note lands over it.
_FINISH_SCRIPT = """
if redis.call("GET", KEYS[1]) ~= ARGV[1] then
    return 0
end
redis.call("DEL", KEYS[1])
if ARGV[2] ~= "" then
    redis.call("SET", KEYS[2], ARGV[2], "EX", ARGV[3])
end
return 1
"""

_QUEUE_SIZE_SCRIPT = """
return redis.call("LLEN", KEYS[1])
"""


class RenderQueueUnavailableError(RuntimeError):
    """Raised when a render job could not be handed to Valkey."""


@dataclass(frozen=True, slots=True)
class RenderAttempt:
    """One dequeued attempt: the job's hash and the token its enqueue minted."""

    render_hash: str
    token: str

    @classmethod
    def parse(cls, entry: str) -> RenderAttempt | None:
        """Parse a queue entry, or return ``None`` for a malformed one."""
        render_hash, separator, token = entry.partition(":")
        if not separator or not render_hash or not token:
            return None
        return cls(render_hash, token)


def marker_key(render_hash: str) -> str:
    """Return the deadline-marker key for ``render_hash``."""
    return f"{RENDER_MARKER_PREFIX}:{render_hash}"


def error_key(render_hash: str) -> str:
    """Return the failure-note key for ``render_hash``."""
    return f"{RENDER_ERROR_PREFIX}:{render_hash}"


async def enqueue_render(runtime: ValkeyRuntime, render_hash: str, *, ttl_seconds: int) -> bool:
    """Enqueue one render attempt unless one is already waiting.

    Clears any stale failure note, so a retry starts clean.

    Args:
        runtime: Connected Valkey runtime.
        render_hash: Hash of a job directory already materialized in the spool.
        ttl_seconds: Attempt deadline; the renderer skips the attempt once it passes.

    Returns:
        ``True`` when the attempt was queued, ``False`` when one was already pending.

    Raises:
        RenderQueueUnavailableError: When Valkey could not be reached.
    """
    result = await runtime.eval(
        _ENQUEUE_SCRIPT,
        3,
        marker_key(render_hash),
        error_key(render_hash),
        RENDER_PENDING_KEY,
        render_hash,
        secrets.token_hex(8),
        str(ttl_seconds),
    )
    if result is None:
        raise RenderQueueUnavailableError("Valkey is unavailable; the render job was not queued")
    return int(str(result)) == 1


async def dequeue_render(runtime: ValkeyRuntime) -> str | None:
    """Pop the next queue entry (parse it with :meth:`RenderAttempt.parse`).

    Returns:
        The raw entry, or ``None`` when the queue is empty or Valkey is down.
    """
    result = await runtime.eval(_DEQUEUE_SCRIPT, 1, RENDER_PENDING_KEY)
    return str(result) if result is not None else None


async def render_pending(runtime: ValkeyRuntime, render_hash: str) -> bool:
    """Return whether any attempt at ``render_hash`` is still waiting (producer view)."""
    return await runtime.get(marker_key(render_hash)) is not None


async def attempt_is_current(runtime: ValkeyRuntime, attempt: RenderAttempt) -> bool:
    """Return whether ``attempt`` still owns its job's deadline marker (worker view)."""
    return await runtime.get(marker_key(attempt.render_hash)) == attempt.token


async def finish_render(
    runtime: ValkeyRuntime, attempt: RenderAttempt, *, error: str | None, error_ttl_seconds: int
) -> bool:
    """Settle ``attempt``: clear its marker and, on failure, leave a failure note.

    Does nothing when a newer attempt owns the marker (or none does).

    Args:
        runtime: Connected Valkey runtime.
        attempt: The attempt being settled.
        error: A short, operator-facing reason, or ``None`` on success.
        error_ttl_seconds: How long the failure note stays readable.

    Returns:
        ``True`` when the attempt was still current and got settled.
    """
    result = await runtime.eval(
        _FINISH_SCRIPT,
        2,
        marker_key(attempt.render_hash),
        error_key(attempt.render_hash),
        attempt.token,
        error or "",
        str(error_ttl_seconds),
    )
    return result is not None and int(str(result)) == 1


async def render_error(runtime: ValkeyRuntime, render_hash: str) -> str | None:
    """Return the failure note for ``render_hash``, if one is still live."""
    return await runtime.get(error_key(render_hash))


async def render_queue_size(runtime: ValkeyRuntime) -> int | None:
    """Return the number of pending render attempts, or ``None`` when Valkey is down."""
    result = await runtime.eval(_QUEUE_SIZE_SCRIPT, 1, RENDER_PENDING_KEY)
    return int(str(result)) if result is not None else None
