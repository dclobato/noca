#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Resolve clarification contest ownership for Core and ORM queries."""

from sqlalchemy import ColumnElement, and_, exists, or_

from shared.db_schema import clarifications, problems, users


def clarification_in_contest(contest_id: str) -> ColumnElement[bool]:
    """Match a contest user author or an authorless announcement's problem."""
    problem = problems.alias()
    author = users.alias()
    return or_(
        exists().where(author.c.id == clarifications.c.team_id, author.c.contest_id == contest_id),
        and_(
            clarifications.c.team_id.is_(None),
            exists().where(problem.c.id == clarifications.c.problem_id, problem.c.contest_id == contest_id),
        ),
    )
