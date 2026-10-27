#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Regressions reported in issue #336's implementation review (comment 3065)."""

from datetime import UTC, date, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaCollection
from arena.routes.problem_list_back_state import problem_detail_url, problem_list_back_url
from arena.services import admin_collection_service
from arena.services import problem_browse_service as browse
from shared.db_schema.arena import arena_class_memberships, arena_problem_set_problems
from shared.enumerations import ArenaClassMembershipStatus, ArenaRole
from tests.arena.collection_test_helpers import collection_app
from tests.arena.test_arena_problem_detail_routes import _create_problem_set, _create_user, _login_token
from tests.arena.test_problem_browse_service import _make_problem, _make_user


@pytest.mark.parametrize("path_scope", [False, True])
@pytest.mark.parametrize("sort", ["number_asc", "number_desc", "relevance"])
async def test_search_back_and_detail_hops_preserve_explicit_sort(
    session: AsyncSession,
    path_scope: bool,
    sort: str,
) -> None:
    """Search never changes an explicit number sort when an URL is rebuilt."""
    app = collection_app(session)
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "scheme": "http",
            "path": "/",
            "headers": [(b"host", b"testserver")],
            "query_string": b"",
            "app": app,
        }
    )
    state = {
        "back_page": "3",
        "back_search": "tree",
        "back_sort_by": sort,
        "back_category_slugs": ["graphs"],
        "back_collection_slug": "event",
        "collection_path": path_scope,
    }
    back = problem_list_back_url(request, **state)
    detail = problem_detail_url(request, arena_number=42, **state)
    assert parse_qs(urlsplit(back).query)["sort_by"] == [sort]
    assert parse_qs(urlsplit(detail).query)["back_sort_by"] == [sort]
    assert parse_qs(urlsplit(back).query)["page"] == ["3"]


@pytest.mark.parametrize("ending", ["\r\n", "\r", "\n"])
async def test_description_limit_uses_normalized_newlines(session: AsyncSession, ending: str) -> None:
    """Exactly 20,000 textarea characters remain valid after browser CRLF encoding."""
    source = ("x\n" * 200) + ("x" * 19_600)
    assert len(source) == 20_000
    item = await admin_collection_service.create_collection(
        session,
        name="Event",
        slug="event",
        description=source.replace("\n", ending),
    )
    assert item.description == source
    assert "\r" not in item.description
    with pytest.raises(admin_collection_service.CollectionValidationError):
        await admin_collection_service.update_collection(
            session,
            item,
            name=item.name,
            slug=item.slug,
            description=(source + "x").replace("\n", ending),
        )


@pytest.mark.parametrize("sort,expected", [("number_asc", (10, 30)), ("number_desc", (30, 10))])
async def test_number_navigation_uses_two_bounded_queries_without_window_or_solver_aggregate(
    session: AsyncSession,
    sort: str,
    expected: tuple[int, int],
) -> None:
    """The common detail path retains indexed bounds, with an out-of-list anchor."""
    owner = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    for number in (10, 20, 30):
        problem = await _make_problem(session, owner, arena_number=number)
        if number == 20:
            problem.enabled = False
    await session.flush()
    assert session.bind is not None
    statements: list[str] = []

    def capture(
        connection: object, cursor: object, statement: str, parameters: object, context: object, many: bool
    ) -> None:
        """Capture actual statements executed by the adjacency service."""
        statements.append(statement.upper())

    event.listen(session.bind.sync_engine, "before_cursor_execute", capture)
    try:
        actual = await browse.get_adjacent_problem_numbers(session, 20, sort_by=sort)
    finally:
        event.remove(session.bind.sync_engine, "before_cursor_execute", capture)
    assert actual == expected
    assert len(statements) == 2
    assert all("LIMIT" in sql and "ARENA_NUMBER" in sql for sql in statements)
    assert all("OVER (" not in sql and "ARENA_PROBLEM_SOLVERS" not in sql and "JOIN" not in sql for sql in statements)


@pytest.mark.parametrize("case", ["disabled_owner", "disabled_admin", "retired_member", "changed_search"])
async def test_accessible_out_of_list_problem_keeps_contextual_arrows(session: AsyncSession, case: str) -> None:
    """Legacy access keeps its two public neighbours without widening list visibility."""
    app = collection_app(session)
    owner = await _create_user(
        session, name="Owner", email="review-owner@example.org", role=ArenaRole.ARENA_JUDGE, can_edit=True
    )
    collection = ArenaCollection(name="Event", slug="event")
    session.add(collection)
    await session.flush()
    problems = []
    for number, title in [(10, "Graph A"), (20, "Graph M"), (30, "Graph Z")]:
        problem = await _make_problem(session, owner, arena_number=number, title=title)
        problem.collection_id = collection.id
        problems.append(problem)
    await session.commit()
    current = problems[1]
    viewer = owner
    if case.startswith("disabled"):
        current.enabled = False
        if case.endswith("admin"):
            viewer = await _create_user(
                session, name="Admin", email="review-admin@example.org", role=ArenaRole.ARENA_ADMIN
            )
    elif case == "retired_member":
        viewer = await _create_user(
            session, name="Student", email="review-student@example.org", role=ArenaRole.ARENA_USER
        )
        group, problem_set = await _create_problem_set(
            session, teacher=owner, name="Set", deadline=datetime.now(UTC) + timedelta(days=5)
        )
        await session.execute(
            arena_class_memberships.insert().values(
                class_id=group.id,
                user_id=viewer.id,
                event_date=date.today() - timedelta(days=1),
                status=ArenaClassMembershipStatus.ACTIVE.value,
            )
        )
        await session.execute(
            arena_problem_set_problems.insert().values(problem_set_id=problem_set.id, problem_id=current.id)
        )
        current.enabled = False
        current.retired_at = datetime.now(UTC)
    else:
        current.title = "No longer matches"
    await session.commit()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _login_token(app, viewer)},
    ) as client:
        page = await client.get("/problems/c/event/20?back_search=Graph&back_sort_by=number_asc")
        listing = await client.get("/problems/c/event?search=Graph&sort_by=number_asc")
    assert page.status_code == 200
    assert "/problems/c/event/10?" in page.text and "/problems/c/event/30?" in page.text
    assert "/problems/c/event/20?" not in listing.text


async def test_context_collection_resolved_once_and_math_css_only_on_collection(session: AsyncSession) -> None:
    """No repeated slug lookup or unused math asset in the global catalogue."""
    app = collection_app(session)
    owner = await _create_user(session, name="Owner", email="review-query@example.org", role=ArenaRole.ARENA_JUDGE)
    collection = ArenaCollection(name="Event", slug="event")
    session.add(collection)
    await session.flush()
    problem = await _make_problem(session, owner, arena_number=20)
    problem.collection_id = collection.id
    await session.commit()
    assert session.bind is not None
    statements: list[str] = []

    def capture(
        connection: object, cursor: object, statement: str, parameters: object, context: object, many: bool
    ) -> None:
        """Track actual slug-resolving SELECTs rather than identity-map claims."""
        if "WHERE arena_collections.slug =" in statement:
            statements.append(statement)

    event.listen(session.bind.sync_engine, "before_cursor_execute", capture)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
            cookies={"arena_access_token": _login_token(app, owner)},
        ) as client:
            detail = await client.get("/problems/c/event/20")
            assert detail.status_code == 200 and len(statements) == 1
            global_page = await client.get("/problems")
            collection_page = await client.get("/problems/c/event")
    finally:
        event.remove(session.bind.sync_engine, "before_cursor_execute", capture)
    assert "katex.min.css" not in global_page.text and "katex.min.css" in collection_page.text
    assert "back_collection_slug=" not in collection_page.text
