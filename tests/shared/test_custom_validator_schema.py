#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Validator schema and ORM relationship contracts."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from typing import Any

import pytest
from sqlalchemy import Connection, Table, create_engine, insert
from sqlalchemy.orm import configure_mappers

from shared.db_schema import arena_problem_custom_validators, problem_custom_validators
from shared.enumerations import CustomValidatorActiveState, ProblemValidatorType

_TABLES = (problem_custom_validators, arena_problem_custom_validators)


@pytest.fixture
def connection() -> Iterator[Connection]:
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        for table in _TABLES:
            table.create(conn)
        yield conn
    engine.dispose()


def _active(strategy: ProblemValidatorType) -> dict[str, Any]:
    return {
        "problem_id": "p1",
        "validator_type": strategy,
        "active_language_id": "python3",
        "active_source": "src",
        "active_state": CustomValidatorActiveState.VALID,
        "active_validated_at": datetime(2026, 11, 19),
    }


@pytest.mark.parametrize("table", _TABLES, ids=lambda t: t.name)
def test_an_active_checker_stores_only_language_and_source(connection: Connection, table: Table) -> None:
    connection.execute(insert(table).values(_active(ProblemValidatorType.OUTPUT_CHECKER)))
    assert not any("_checker_" in column.name for column in table.columns)


def test_mappers_configure_with_two_foreign_key_paths() -> None:
    """The composite strategy FK adds a second path; both relationship ends must still resolve."""
    import arena.models  # noqa: F401 - registers the Arena mappers
    import web.models  # noqa: F401 - registers the Contest mappers

    configure_mappers()
