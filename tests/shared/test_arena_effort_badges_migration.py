#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The effort-badge migration extends the PostgreSQL enum and covers every new badge."""

from __future__ import annotations

from importlib import import_module
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from shared.enumerations import ArenaBadge

_MIGRATION = import_module("migrations.versions.202610140001_add_effort_arena_badges")
_EXISTING = {
    "helloworld", "oneshot", "fullclear", "bugkiller", "cleancode", "bitscrubber", "nightworker", "weekendworker",
    "strike3", "strike7", "strike30", "nevergiveup", "10problems", "25problems", "100problems", "500problems",
    "firsttohandin", "firstsolver", "3languages", "5languages", "10languages", "lococoder", "thisistheway",
    "rockcracker", "almostlate", "trimmer",
}  # fmt: skip


def _run(direction: str, dialect: str) -> list[str]:
    """Run a migration body against a fake op and return the executed SQL."""
    fake = MagicMock()
    fake.get_bind.return_value = SimpleNamespace(dialect=SimpleNamespace(name=dialect))
    with patch.object(_MIGRATION, "op", fake):
        getattr(_MIGRATION, direction)()
    return [call.args[0] for call in fake.execute.call_args_list]


def test_labels_cover_exactly_the_new_enum_values() -> None:
    """Every ArenaBadge value is either pre-existing or added by this migration."""
    assert set(_MIGRATION._NEW_BADGE_VALUES) | _EXISTING == {badge.value for badge in ArenaBadge}
    assert len(_MIGRATION._NEW_BADGE_VALUES) == 20


def test_upgrade_extends_enum_on_postgresql_only() -> None:
    """PostgreSQL issues one ADD VALUE per label; SQLite is a no-op."""
    statements = _run("upgrade", "postgresql")
    assert len(statements) == 20
    assert all(s.startswith("ALTER TYPE arenabadge ADD VALUE IF NOT EXISTS") for s in statements)
    assert _run("upgrade", "sqlite") == []


def test_downgrade_is_a_noop() -> None:
    """PostgreSQL enum labels cannot be dropped safely."""
    assert _run("downgrade", "postgresql") == []
