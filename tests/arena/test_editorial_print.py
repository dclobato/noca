#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Editorial PDF metadata, escaping, privacy, and content cache checks."""

from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from arena.services.problem_browse_service import AuthorInfo
from arena.services.problem_print_service import build_editorial_print_spec
from renderer.page import build_page
from shared.services.render_spool import RenderJobSpec
from tests.arena.test_problem_print import _problem


def test_editorial_pdf_contains_only_public_metadata_and_editorial() -> None:
    """Editorial printing excludes statement content and escapes attribution."""
    problem = _problem(editorial="# Editorial\nSolution with $x$.")
    author = AuthorInfo("Ada <L>", "University", "BR", None)
    spec = build_editorial_print_spec(problem, author, brand_name="Arena")
    html = build_page(spec)
    assert "Problem #12: Sum &lt;two&gt;" in html
    assert "<h2>Editorial</h2>" in html
    assert "<strong>Author:</strong> Ada &lt;L&gt; (University)" in html
    assert "ICPC" in html and "Arrays, Math" in html
    assert "Solution with $x$" in html
    assert "# Statement" not in html
    problem.editorial = "Changed editorial"
    assert build_editorial_print_spec(problem, author, brand_name="Arena").render_hash != spec.render_hash
    problem.hide_author_show_source = True
    private = build_page(build_editorial_print_spec(problem, author, brand_name="Arena"))
    assert "Ada" not in private and "University" not in private


@pytest.mark.asyncio
async def test_editorial_print_route_delivers_pdf(
    session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An authorized viewer receives the renderer PDF inline."""
    from unittest.mock import AsyncMock

    from httpx import ASGITransport, AsyncClient

    from arena.config import settings
    from shared.enumerations import ArenaEditorialReleasePolicy, ArenaRole
    from tests.arena.test_arena_problem_detail_routes import (
        _build_problem_detail_app,
        _create_enabled_problem,
        _create_user,
        _login_token,
    )

    app = _build_problem_detail_app(session)
    user = await _create_user(
        session, name="PDF Author", email="editorial-pdf@test.example", role=ArenaRole.ARENA_JUDGE
    )
    problem = await _create_enabled_problem(session, user, title="Editorial PDF")
    problem.editorial = "# Solution\nUse sorting."
    problem.editorial_release_policy = ArenaEditorialReleasePolicy.ALWAYS
    await session.commit()
    number = problem.arena_number
    token = _login_token(app, user)
    pdf = tmp_path / "editorial.pdf"
    pdf.write_bytes(b"%PDF-editorial")
    render = AsyncMock(return_value=pdf)
    monkeypatch.setattr(settings, "SPOOL_DIR", tmp_path)
    monkeypatch.setattr("arena.routes.problem_editorial.ensure_problem_pdf", render)
    app.state.valkey_runtime = AsyncMock()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver", cookies={"arena_access_token": token}
    ) as client:
        response = await client.get(f"/problems/{number}/editorial/print")
    assert response.status_code == 200
    assert response.content == b"%PDF-editorial"
    assert response.headers["content-disposition"].startswith("inline;")
    assert response.headers["cache-control"] == "private, no-store"
    render.assert_awaited_once()


def test_editorial_spec_carries_the_editorial_markdown_context_and_a_distinct_cache_key() -> None:
    """The editorial context changes the render identity, so old cached PDFs cannot be reused."""
    problem = _problem(editorial="![Graph](https://example.org/g.png)")
    author = AuthorInfo("Ada", None, "BR", None)
    spec = build_editorial_print_spec(problem, author, brand_name="Arena")

    assert spec.data["markdown_context"] == "editorial"
    assert 'data-noca-markdown-context="editorial"' in build_page(spec)
    plain = RenderJobSpec(spec.template, markdown=spec.markdown, fields=spec.fields, data={})
    assert plain.render_hash != spec.render_hash


@pytest.mark.asyncio
async def test_editorial_viewer_opts_into_external_images_and_other_pages_do_not(session: AsyncSession) -> None:
    """Only the editorial viewer asks the security middleware to widen ``img-src``."""
    from httpx import ASGITransport, AsyncClient

    from shared.enumerations import ArenaEditorialReleasePolicy, ArenaRole
    from tests.arena.test_arena_problem_detail_routes import (
        _build_problem_detail_app,
        _create_enabled_problem,
        _create_user,
        _login_token,
    )

    app = _build_problem_detail_app(session)
    user = await _create_user(session, name="Viewer", email="editorial-csp@test.example", role=ArenaRole.ARENA_JUDGE)
    problem = await _create_enabled_problem(session, user, title="Editorial CSP")
    problem.editorial = "![Graph](https://example.org/g.png)"
    problem.editorial_release_policy = ArenaEditorialReleasePolicy.ALWAYS
    await session.commit()
    token = _login_token(app, user)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver", cookies={"arena_access_token": token}
    ) as client:
        viewer = await client.get(f"/problems/{problem.arena_number}/editorial")
        detail = await client.get(f"/problems/{problem.arena_number}")

    assert viewer.status_code == 200
    assert viewer.headers["X-NOCA-External-Images"] == "1"
    assert 'data-noca-markdown-context="editorial"' in viewer.text
    assert "X-NOCA-External-Images" not in detail.headers


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("policy", "solved", "allowed"),
    [("never", False, False), ("always", False, True), ("after_ac", False, False), ("after_ac", True, True)],
)
async def test_external_editorial_content_obeys_view_and_print_release_gates(
    session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    policy: str,
    solved: bool,
    allowed: bool,
) -> None:
    """Neither image URLs nor the PDF renderer are exposed before editorial release."""
    from unittest.mock import AsyncMock

    from httpx import ASGITransport, AsyncClient

    from arena.config import settings
    from shared.enumerations import ArenaEditorialReleasePolicy, ArenaRole
    from tests.arena.test_arena_problem_detail_routes import (
        _build_problem_detail_app,
        _create_enabled_problem,
        _create_user,
        _login_token,
        _mark_solved,
    )

    app = _build_problem_detail_app(session)
    author = await _create_user(session, name="Author", email="release-author@test.example", role=ArenaRole.ARENA_JUDGE)
    user = await _create_user(session, name="Reader", email="release-reader@test.example", role=ArenaRole.ARENA_USER)
    problem = await _create_enabled_problem(session, author, title="Release gate")
    editorial = "[Guide](https://editorial.example/guide)\n\n![Graph](https://images.example/graph.png)"
    problem.editorial = editorial
    problem.editorial_release_policy = ArenaEditorialReleasePolicy(policy)
    await session.commit()
    if solved:
        await _mark_solved(session, problem=problem, user=user)
    number = problem.arena_number
    pdf = tmp_path / "editorial.pdf"
    pdf.write_bytes(b"%PDF-editorial")
    render = AsyncMock(return_value=pdf)
    monkeypatch.setattr(settings, "SPOOL_DIR", tmp_path)
    monkeypatch.setattr("arena.routes.problem_editorial.ensure_problem_pdf", render)
    app.state.valkey_runtime = AsyncMock()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _login_token(app, user)},
    ) as client:
        detail = await client.get(f"/problems/{number}")
        viewer = await client.get(f"/problems/{number}/editorial")
        printed = await client.get(f"/problems/{number}/editorial/print")
    assert "images.example" not in detail.text and "editorial.example" not in detail.text
    assert viewer.status_code == printed.status_code == (200 if allowed else 404)
    if allowed:
        assert "images.example/graph.png" in viewer.text
        assert printed.content == b"%PDF-editorial"
        render.assert_awaited_once()
        assert render.call_args.args[2].markdown == editorial
    else:
        assert "images.example" not in viewer.text and "editorial.example" not in viewer.text
        assert "X-NOCA-External-Images" not in viewer.headers
        render.assert_not_awaited()
