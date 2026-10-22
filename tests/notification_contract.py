#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Producer-side contract of Arena notifications, shared by every producer's tests.

A producer must not store a destination URL; it must record the ``context`` keys
the Arena needs to derive one (``arena/services/notification_links.py``). Each
producer test calls :func:`assert_notification_contract` on the rows it created,
so a producer that drops a key, or goes back to writing ``target_url``, fails in
its own module's suite.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import select
from starlette.requests import Request

import arena.main
from arena.services.notification_links import NOTIFICATION_TARGETS, notification_url
from shared.db_schema.arena.arena_notifications import arena_notifications
from shared.enumerations import ArenaNotificationKind


def _arena_request() -> Request:
    """Return a request bound to the real Arena route table, served without a prefix."""
    return Request(
        {
            "type": "http",
            "app": arena.main.app,
            "router": arena.main.app.router,
            "method": "GET",
            "scheme": "http",
            "server": ("testserver", 80),
            "root_path": "",
            "path": "/",
            "query_string": b"",
            "headers": [(b"host", b"testserver")],
        }
    )


def _field(row: Any, name: str) -> Any:
    """Read one column from a row mapping or an ORM instance."""
    return row[name] if isinstance(row, Mapping) else getattr(row, name)


def assert_notification_contract(row: Any, **expected_context: Any) -> None:
    """Assert one stored notification follows the derived-link contract.

    Args:
        row: Row mapping or ``ArenaNotification`` instance.
        **expected_context: Context values the producer must have recorded.
    """
    kind = ArenaNotificationKind(_field(row, "notification_kind"))
    context = _field(row, "context") or {}
    target_url = _field(row, "target_url")
    assert target_url is None, f"{kind} still stores target_url={target_url!r}"
    target = NOTIFICATION_TARGETS.get(kind)
    if target is not None:
        missing = target.context_keys - context.keys()
        assert not missing, f"{kind} context lacks {sorted(missing)}: {context!r}"
        assert notification_url(_arena_request(), kind, context, None) is not None, (kind, context)
    for key, value in expected_context.items():
        assert context.get(key) == value, (kind, key, context)


async def notification_rows(executor: Any, *, user_id: str, kind: ArenaNotificationKind) -> Sequence[Any]:
    """Return the stored notifications of one kind for one user.

    Args:
        executor: Async SQLAlchemy session or connection.
        user_id: Recipient Arena user id.
        kind: Notification kind to select.

    Returns:
        The matching row mappings.
    """
    result = await executor.execute(
        select(arena_notifications).where(
            arena_notifications.c.user_id == user_id,
            arena_notifications.c.notification_kind == kind.value,
        )
    )
    return list(result.mappings().all())
