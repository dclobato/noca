#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The judge-type filter of the public catalogue and of its prev/next neighbours.

The filter is a plain equality on the stored ``validator_type``. It lives in the
scope predicate the list and its neighbours share, so the arrows of a filtered
list can never walk onto a problem of another type.
"""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaCategory, ArenaCollection, ArenaProblem
from arena.services.problem_browse_service import get_adjacent_problem_numbers, list_enabled_problems_paginated
from shared.db_schema.arena import arena_problem_category_map
from shared.enumerations import ArenaRole, ProblemValidatorType, StatementLanguage
from tests.arena.test_problem_browse_service import _make_problem, _make_user

_STANDARD = ProblemValidatorType.STANDARD
_INTERACTIVE = ProblemValidatorType.INTERACTIVE
_CHECKER = ProblemValidatorType.OUTPUT_CHECKER


async def _mixed_catalogue(session: AsyncSession) -> dict[str, ArenaProblem]:
    """Create interleaved problems of every judge type, plus a disabled interactive one."""
    owner = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    layout = {
        "s1": (6101, _STANDARD),
        "i1": (6102, _INTERACTIVE),
        "s2": (6103, _STANDARD),
        "c1": (6104, _CHECKER),
        "i2": (6105, _INTERACTIVE),
        "off": (6106, _INTERACTIVE),
        "s3": (6107, _STANDARD),
        "i3": (6108, _INTERACTIVE),
    }
    problems = {
        key: await _make_problem(session, owner, arena_number=number, title=f"Judge {key}", validator_type=strategy)
        for key, (number, strategy) in layout.items()
    }
    problems["off"].enabled = False
    await session.flush()
    return problems


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("strategy", "expected"),
    [
        (_STANDARD, [6101, 6103, 6107]),
        (_INTERACTIVE, [6102, 6105, 6108]),
        (_CHECKER, [6104]),
        (None, [6101, 6102, 6103, 6104, 6105, 6107, 6108]),
    ],
)
async def test_list_returns_exactly_the_enabled_problems_of_the_judge_type(
    session: AsyncSession,
    strategy: ProblemValidatorType | None,
    expected: list[int],
) -> None:
    """Each type matches only its own enabled rows; a stored checker matches like any other."""
    await _mixed_catalogue(session)

    pagination = await list_enabled_problems_paginated(session, page=1, validator_type=strategy)

    assert [item.arena_number for item in pagination.items] == expected
    assert pagination.total == len(expected)


@pytest.mark.asyncio
async def test_checker_filter_is_empty_when_no_checker_is_stored(session: AsyncSession) -> None:
    """With no stored checker the filter yields the ordinary empty page, not an error."""
    owner = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    await _make_problem(session, owner, arena_number=6201, validator_type=_STANDARD)

    pagination = await list_enabled_problems_paginated(session, page=1, validator_type=_CHECKER)

    assert pagination.items == []
    assert pagination.total == 0


@pytest.mark.asyncio
async def test_totals_and_pagination_count_only_matching_rows(session: AsyncSession) -> None:
    """Page size and page count follow the filtered set, not the whole catalogue."""
    await _mixed_catalogue(session)

    second_page = await list_enabled_problems_paginated(session, page=2, per_page=2, validator_type=_INTERACTIVE)

    assert second_page.total == 3
    assert second_page.pages == 2
    assert [item.arena_number for item in second_page.items] == [6108]


@pytest.mark.asyncio
async def test_judge_type_ands_with_the_other_filters(session: AsyncSession) -> None:
    """The judge type narrows search, categories, collection, and language rather than widening them."""
    problems = await _mixed_catalogue(session)
    collection = ArenaCollection(name="Judge Collection", slug="judge-collection")
    category = ArenaCategory(name="Judge Category", slug="judge-category")
    session.add_all([collection, category])
    await session.flush()
    for key in ("s1", "i1", "i2"):
        problems[key].collection_id = collection.id
        problems[key].statement_language = StatementLanguage.PT
    await session.flush()
    await session.execute(
        arena_problem_category_map.insert(),
        [{"problem_id": problems[key].id, "category_id": category.id} for key in ("s1", "i1", "i2", "i3")],
    )
    await session.flush()

    scoped = await list_enabled_problems_paginated(
        session,
        page=1,
        category_slugs=[category.slug],
        collection_id=collection.id,
        language=StatementLanguage.PT,
        validator_type=_INTERACTIVE,
    )
    searched_same_type = await list_enabled_problems_paginated(
        session, page=1, search="Judge i2", validator_type=_INTERACTIVE
    )
    searched_other_type = await list_enabled_problems_paginated(
        session, page=1, search="Judge i2", validator_type=_STANDARD
    )

    assert sorted(item.arena_number for item in scoped.items) == [6102, 6105]
    assert scoped.total == 2
    assert 6105 in [item.arena_number for item in searched_same_type.items]
    assert all(item.arena_number != 6105 for item in searched_other_type.items)


@pytest.mark.asyncio
async def test_adjacent_problems_stay_inside_the_judge_type(session: AsyncSession) -> None:
    """Neighbours skip other types and disabled problems; no filter walks the whole catalogue."""
    await _mixed_catalogue(session)

    assert await get_adjacent_problem_numbers(session, 6102, validator_type=_INTERACTIVE) == (None, 6105)
    # 6106 is interactive but disabled, so it is skipped too.
    assert await get_adjacent_problem_numbers(session, 6105, validator_type=_INTERACTIVE) == (6102, 6108)
    assert await get_adjacent_problem_numbers(session, 6108, validator_type=_INTERACTIVE) == (6105, None)
    assert await get_adjacent_problem_numbers(session, 6103, validator_type=_STANDARD) == (6101, 6107)
    assert await get_adjacent_problem_numbers(session, 6105) == (6104, 6107)
