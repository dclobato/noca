#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Role boundaries, navigation and safe rendering of the real similarity guide."""

from dataclasses import replace
from html import unescape
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlparse

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from arena.services.similarity_help_examples import build_help_examples
from shared.enumerations import ArenaRole
from tests.arena.help_similarity_helpers import build_help_app
from tests.arena.test_arena_teacher_feedback import _login, _make_user

GUIDE = "/help/similarity"


class _Markup(HTMLParser):
    """Collect actual elements, attributes and anchor targets without a DOM library."""

    def __init__(self, html: str) -> None:
        super().__init__()
        self.elements: list[tuple[str, dict[str, str | None]]] = []
        self.feed(html)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.elements.append((tag, dict(attrs)))


@pytest.mark.parametrize("role", [ArenaRole.ARENA_JUDGE, ArenaRole.ARENA_ADMIN])
async def test_managers_can_read_guide_and_resolve_section_anchors(session: AsyncSession, role: ArenaRole) -> None:
    app = build_help_app(session)
    user = await _make_user(session, role=role)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        _login(client, app, user)
        response = await client.get(GUIDE)

    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    assert "does not decide whether someone copied" in response.text
    assert "not Dolos measurements" in response.text
    assert "0.96" in response.text
    assert "Reading the graph" in response.text
    assert "Distances are approximate" in response.text
    assert 'data-help-similarity-graph="help-graph-data"' in response.text
    assert 'id="help-graph-data" type="application/json"' in response.text
    assert "arena-help-similarity-graph.js" in response.text
    elements = _Markup(response.text).elements
    ids = [attrs["id"] for _, attrs in elements if "id" in attrs]
    assert len(ids) == len(set(ids))
    anchors = [attrs["href"][1:] for tag, attrs in elements if tag == "a" and (attrs.get("href") or "").startswith("#")]
    assert {
        "score",
        "witnesses",
        "groups",
        "graph",
        "matrices",
        "median",
        "pair",
        "availability",
        "limits",
        "next-steps",
    } <= set(anchors)
    assert set(anchors) - {""} <= set(ids)
    assert not any("style" in attrs for _, attrs in elements)


async def test_student_redirect_renders_permission_banner_without_help_content(session: AsyncSession) -> None:
    app = build_help_app(session)
    user = await _make_user(session)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        _login(client, app, user)
        denied = await client.get(GUIDE)
        assert denied.status_code == 303
        assert urlparse(denied.headers["location"]).path == "/dashboard"
        assert "Shared structural" not in denied.text
        dashboard = await client.get(denied.headers["location"])
        assert dashboard.status_code == 200
        assert "You do not have permission to view the similarity guide." in dashboard.text
        assert "alert-warning" in dashboard.text
        assert "How to read the similarity report" not in dashboard.text
        consumed = await client.get("/dashboard")
        assert "You do not have permission" not in consumed.text


async def test_anonymous_login_redirect_preserves_destination_and_rechecks_role(session: AsyncSession) -> None:
    app = build_help_app(session)
    user = await _make_user(session)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get(GUIDE)
        assert response.status_code == 303
        location = urlparse(response.headers["location"])
        assert location.path == "/auth/login"
        assert parse_qs(location.query)["next"] == [GUIDE]
        assert "structural fingerprints" not in response.text
        _login(client, app, user)
        returned = await client.get(parse_qs(location.query)["next"][0])
        assert returned.status_code == 303
        assert urlparse(returned.headers["location"]).path == "/dashboard"


@pytest.mark.parametrize("role", [None, *ArenaRole])
async def test_index_and_sidebar_only_offer_guide_to_managers(session: AsyncSession, role: ArenaRole | None) -> None:
    app = build_help_app(session)
    user = await _make_user(session, role=role) if role else None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        if user:
            _login(client, app, user)
        index = await client.get("/help")
        assert index.status_code == 200
        links = [(tag, attrs) for tag, attrs in _Markup(index.text).elements if GUIDE in (attrs.get("href") or "")]
        expected = role in (ArenaRole.ARENA_JUDGE, ArenaRole.ARENA_ADMIN)
        assert len(links) == (2 if expected else 0)
        for path in ("/help/rating", "/help/languages"):
            public = await client.get(path)
            assert public.status_code == 200
            assert (GUIDE in public.text) == expected


async def test_displayed_source_and_metadata_are_escaped(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    import arena.routes.help as help_routes

    payload = '<script id="student-script">window.injected=true</script><img src=x onerror=alert(1)>'
    examples = build_help_examples()
    source = replace(examples.sources[0], left=payload, right=payload, title=payload, explanation=payload)
    monkeypatch.setattr(help_routes, "build_help_examples", lambda: replace(examples, sources=(source,)))
    app = build_help_app(session)
    user = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        _login(client, app, user)
        response = await client.get(GUIDE)
    assert response.status_code == 200
    assert payload in unescape(response.text)
    assert payload not in response.text
    assert not any(
        attrs.get("id") == "student-script" or "onerror" in attrs for _, attrs in _Markup(response.text).elements
    )


async def test_matrix_example_comes_from_the_reader_and_separates_zero_from_no_comparison(
    session: AsyncSession,
) -> None:
    app = build_help_app(session)
    user = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        _login(client, app, user)
        response = await client.get(GUIDE)

    html = response.text
    start = html.index('data-example="matrix"')
    table = html[start : html.index("</table>", start)]
    assert "n/c" in table
    assert "0.00" in table  # A-D was measured as zero
    assert table.count("n/c") == 2  # B-D and C-D, once each: lower triangle only
    assert table.count("noca-sim-cell--empty") == 6
    assert table.count("noca-sim-cell--diagonal") == 4
    assert "0.95" in table
    assert "Reading the matrices" in html
