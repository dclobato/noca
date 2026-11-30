#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Generation metadata and Lua operations for stored reveal ceremonies."""

from dataclasses import dataclass

from pydantic import BaseModel, NonNegativeInt, ValidationError

from animator.models.reveal_session import RevealSessionState

# The state and its sidecar are read atomically. Absent metadata identifies
# a session written by an older release.
LOAD_STATE_SCRIPT = """
local value = redis.call('GET', KEYS[1])
if value then
    return {1, value, redis.call('GET', KEYS[2]) or ''}
end
return {0}
"""

RELEASE_LOCK_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""

ACQUIRE_SYSTEM_LOCK = """
if redis.call('SET', KEYS[1], ARGV[1], 'EX', tonumber(ARGV[2]), 'NX') then
    return 1
end
return 0
"""

REJUDGE_RESTART_NOTICE = "The ceremony restarted because a rejudge completed."


class RevealJudgingMetadata(BaseModel, frozen=True):
    """Sidecar stored atomically with its matching ceremony generation."""

    generation: str
    completion_revision: NonNegativeInt
    restarted: bool = False


@dataclass(frozen=True, slots=True)
class StoredReveal:
    """A ceremony with its generation-matched judging metadata, if present."""

    state: RevealSessionState
    judging: RevealJudgingMetadata | None

    @property
    def revision(self) -> int:
        """Use zero for legacy, mismatched, or missing metadata."""
        return self.judging.completion_revision if self.judging else 0

    @property
    def restart_notice(self) -> str | None:
        """Tell the operator why this generation was rebuilt."""
        return REJUDGE_RESTART_NOTICE if self.judging and self.judging.restarted else None


def matching_metadata(raw: str, state: RevealSessionState) -> RevealJudgingMetadata | None:
    """Ignore stale metadata when a legacy writer replaced the state."""
    if raw:
        try:
            metadata = RevealJudgingMetadata.model_validate_json(raw)
        except ValidationError:
            return None
        if metadata.generation == state.dataset_generation:
            return metadata
    return None
