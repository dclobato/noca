#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Only a judgment of current published data contributes its verdict."""

from sqlalchemy import ColumnElement, SQLColumnExpression, or_


def current_judgment_generation(
    stamped: SQLColumnExpression[int | None],
    current: SQLColumnExpression[int],
) -> ColumnElement[bool]:
    """Compare generations, allowing unstamped legacy rows and pending judgments."""
    return or_(stamped.is_(None), stamped == current)
