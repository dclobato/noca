#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Contest event log service (#391): the one owner of writing and reading the log.

* :mod:`.writer` — :func:`record_contest_event` and :class:`PendingContestEvent`, the
  only live inserters.
* :mod:`.reader` — staff rows and the audience-safe public projection.
* :mod:`.restore` — the only inserter used by contest backup restore.
* :mod:`.report` — the staff report rows and its PDF job.

The contest timeline export (``contest_timeline_export_service``) deliberately does not
read the log: it already derives rejudges and overrides from the per-submission audit
and override rows, so adding the log there would list them twice. The report reuses its
pieces instead: the ``Full Name (username)`` actor label, problem letters, and the
contest-records time format and stylesheet.
"""

from shared.services.contest_public_events import PublicContestEvent

from .reader import (
    Audience,
    event_problem_ids,
    list_contest_events,
    list_public_events,
    list_staff_events,
)
from .writer import (
    PendingContestEvent,
    actor_label,
    contest_event_scope,
    contest_has_started,
    record_contest_event,
)

__all__ = [
    "Audience",
    "PendingContestEvent",
    "PublicContestEvent",
    "actor_label",
    "contest_event_scope",
    "contest_has_started",
    "event_problem_ids",
    "list_contest_events",
    "list_public_events",
    "list_staff_events",
    "record_contest_event",
]
