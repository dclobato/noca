#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Derive the link of an Arena notification from its kind and context.

Producers record business identifiers in ``arena_notifications.context``; this
module is the single place that turns them into a destination, at display time
and against the current route table. The top-bar dropdown JSON and both
notification list templates read from here, so one notification always opens
the same page wherever it is clicked.

The stored ``target_url`` is only a fallback for rows written before producers
stopped recording it (and for the generic ``OTHER`` kind). Resolution never
queries the database, and it does not check that the destination still exists
or that the viewer may open it -- the destination route does that.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from fastapi import Request

from shared.enumerations import ArenaNotificationKind
from shared.http_params import PG_INT32_MAX


@dataclass(frozen=True, slots=True)
class ContextParam:
    """One route path parameter filled from a notification context key.

    Attributes:
        route_param: Path parameter name declared by the destination route.
        context_key: Key of ``arena_notifications.context`` holding the value.
        integer: Whether the route expects a positive integer (``dbid`` routes).
    """

    route_param: str
    context_key: str
    integer: bool = False


@dataclass(frozen=True, slots=True)
class NotificationTarget:
    """Destination of one notification kind, expressed as a named route.

    Attributes:
        route_name: Name of the Arena route the notification opens.
        params: Path parameters read from the notification context.
        query: Fixed query parameters, such as the tab to open.
    """

    route_name: str
    params: tuple[ContextParam, ...] = ()
    query: Mapping[str, str] = field(default_factory=dict)

    @property
    def context_keys(self) -> frozenset[str]:
        """Return the context keys this destination needs."""
        return frozenset(param.context_key for param in self.params)


_SUBMISSION = NotificationTarget("arena_submission_detail", (ContextParam("submission_id", "submission_id"),))
_CLASS_DETAIL = NotificationTarget("arena_class_detail", (ContextParam("class_id", "class_id"),))
_CLASSES_REGISTERED = NotificationTarget("arena_classes_registered")
_PROBLEM_EDIT = NotificationTarget("arena_admin_problem_edit", (ContextParam("problem_id", "problem_id"),))

#: Destination of every notification kind that has one.
NOTIFICATION_TARGETS: Mapping[ArenaNotificationKind, NotificationTarget] = {
    ArenaNotificationKind.SUBMISSION_JUDGED: _SUBMISSION,
    ArenaNotificationKind.AI_REVIEW_COMPLETED: _SUBMISSION,
    ArenaNotificationKind.AI_REVIEW_FAILED: _SUBMISSION,
    ArenaNotificationKind.TEACHER_FEEDBACK_POSTED: _SUBMISSION,
    ArenaNotificationKind.BADGE_AWARDED: NotificationTarget("arena_user_profile", query={"tab": "badges"}),
    ArenaNotificationKind.CLASS_REGISTRATION_REQUEST: NotificationTarget(
        "arena_class_manage", (ContextParam("class_id", "class_id"),), query={"tab": "students"}
    ),
    ArenaNotificationKind.CLASS_REGISTRATION_APPROVED: _CLASS_DETAIL,
    ArenaNotificationKind.CLASS_MEMBERSHIP_ADDED: _CLASS_DETAIL,
    ArenaNotificationKind.CLASS_REGISTRATION_DENIED: _CLASSES_REGISTERED,
    ArenaNotificationKind.CLASS_MEMBERSHIP_REMOVED: _CLASSES_REGISTERED,
    ArenaNotificationKind.PROBLEM_REMOVAL_REQUEST: _PROBLEM_EDIT,
    ArenaNotificationKind.CUSTOM_VALIDATOR_DISABLED: _PROBLEM_EDIT,
    ArenaNotificationKind.PROBLEM_RETIRED: NotificationTarget(
        "arena_problem_detail", (ContextParam("arena_number", "arena_number", integer=True),)
    ),
    ArenaNotificationKind.PROBLEM_SET_FEEDBACK_POSTED: NotificationTarget(
        "arena_student_class_problem_set_detail",
        (ContextParam("class_id", "class_id"), ContextParam("set_id", "problem_set_id")),
    ),
}

#: Kinds with no derived destination; a stored ``target_url`` is still honoured.
FALLBACK_ONLY_KINDS: frozenset[ArenaNotificationKind] = frozenset({ArenaNotificationKind.OTHER})

#: Kinds that never link, even when a stored ``target_url`` remains.
LINKLESS_KINDS: frozenset[ArenaNotificationKind] = frozenset({ArenaNotificationKind.PROBLEM_PURGED})

#: Digit strings short enough to convert safely; longer ones exceed ``PG_INT32_MAX`` anyway.
_BOUNDED_DIGITS = re.compile(rf"[0-9]{{1,{len(str(PG_INT32_MAX))}}}")


def _context_value(value: Any, *, integer: bool) -> str | int | None:
    """Return a context value usable as a path parameter, or ``None`` if invalid.

    Args:
        value: Raw value read from the notification context.
        integer: Whether the route expects a positive integer.

    Returns:
        The value to pass to ``url_for``, or ``None`` when it cannot name a resource.
    """
    if isinstance(value, bool):
        return None
    if integer:
        # Bound the digit count before converting: CPython refuses very long
        # strings, and the ``dbid`` routes reject anything past int32 anyway.
        if isinstance(value, str) and _BOUNDED_DIGITS.fullmatch(value):
            value = int(value)
        if isinstance(value, int) and 1 <= value <= PG_INT32_MAX:
            return value
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str) and value and "/" not in value:
        return value
    return None


def _derived_url(request: Request, target: NotificationTarget, context: Mapping[str, Any] | None) -> str | None:
    """Build the origin-relative path for ``target``, or ``None`` if context falls short.

    Args:
        request: Current request; supplies the route table and ``root_path``.
        target: Destination of the notification kind.
        context: Notification context, possibly ``None`` for legacy rows.

    Returns:
        A path starting with ``/`` (including the public prefix and query), or
        ``None`` when a required context value is missing or invalid.
    """
    path_params: dict[str, str | int] = {}
    for param in target.params:
        value = _context_value((context or {}).get(param.context_key), integer=param.integer)
        if value is None:
            return None
        path_params[param.route_param] = value
    url = request.url_for(target.route_name, **path_params)
    if target.query:
        url = url.include_query_params(**target.query)
    return f"{url.path}?{url.query}" if url.query else url.path


def notification_url(
    request: Request,
    kind: str,
    context: Mapping[str, Any] | None,
    target_url: str | None,
) -> str | None:
    """Return the link for a notification, derived from its kind and context.

    A destination derived from the context wins over a stored ``target_url``.
    When the kind has no destination of its own, or the context lacks a valid
    value, the stored ``target_url`` is returned unchanged as a legacy fallback.

    Args:
        request: Current request; supplies the route table and ``root_path``.
        kind: Stored ``notification_kind`` value; unknown values are tolerated.
        context: Stored notification context.
        target_url: Stored legacy destination, absolute or relative.

    Returns:
        The destination to link to, or ``None`` when the notification has none.
    """
    try:
        known_kind = ArenaNotificationKind(kind)
    except ValueError:
        return target_url or None
    if known_kind in LINKLESS_KINDS:
        return None
    target = NOTIFICATION_TARGETS.get(known_kind)
    if target is not None:
        derived = _derived_url(request, target, context)
        if derived is not None:
            return derived
    return target_url or None


def notification_row_url(request: Request, row: Mapping[Any, Any]) -> str | None:
    """Return the link for one ``arena_notifications`` row mapping.

    Args:
        request: Current request.
        row: Row mapping with ``notification_kind``, ``context`` and ``target_url``.

    Returns:
        The destination to link to, or ``None`` when the notification has none.
    """
    return notification_url(request, row["notification_kind"], row["context"], row["target_url"])
