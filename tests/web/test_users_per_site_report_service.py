#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import RoleEnum
from shared.services.render_spool import RenderTemplate
from web.models.contest import Contest
from web.models.site import Site
from web.models.users import UberAdmin, User
from web.services.problem_booklet.content import build_rules_markdown
from web.services.site_service import normalize_site_name_key
from web.services.users_per_site_report_service import build_users_per_site_report


async def _make_site(session: AsyncSession, contest_id: str, name: str) -> Site:
    site = Site(
        sitename=name,
        sitename_normalized=normalize_site_name_key(name),
        contest_id=contest_id,
    )
    session.add(site)
    await session.flush()
    return site


async def _make_user(
    session: AsyncSession,
    contest_id: str,
    uberadmin: UberAdmin,
    username: str,
    fullname: str,
    role: RoleEnum,
    *,
    site_id: str | None = None,
    location: str | None = None,
) -> User:
    user = User(
        username=username,
        fullname=fullname,
        role=role,
        contest_id=contest_id,
        created_by_uberadmin_id=uberadmin.id,
        site_id=site_id,
        location=location,
    )
    user.password = "TestPass1!"
    session.add(user)
    await session.flush()
    return user


@pytest.mark.asyncio
async def test_build_users_per_site_report_groups_printable_tables(
    session: AsyncSession,
    running_contest: Contest,
    uberadmin: UberAdmin,
) -> None:
    site = await _make_site(session, running_contest.id, "Campus A")
    chief_judge = await _make_user(
        session,
        running_contest.id,
        uberadmin,
        "judge-chief",
        "Judge Chief",
        RoleEnum.JUDGE,
        site_id=site.id,
        location="Room 101",
    )
    running_contest.chief_judge_id = chief_judge.id
    await _make_user(
        session,
        running_contest.id,
        uberadmin,
        "team-no-site",
        "Team No Site",
        RoleEnum.TEAM,
    )
    await _make_user(
        session,
        running_contest.id,
        uberadmin,
        "staff-campus",
        "Staff Campus",
        RoleEnum.STAFF,
        site_id=site.id,
        location="Lab",
    )
    await _make_site(session, running_contest.id, "Campus B")
    await _make_user(
        session,
        running_contest.id,
        uberadmin,
        "aaa-team",
        "Name <script>alert(1)</script> | $x$",
        RoleEnum.TEAM,
        site_id=site.id,
        location="Room <A>",
    )
    await session.commit()

    spec = await build_users_per_site_report(session, running_contest, "https://example.test/login")
    content = spec.markdown

    assert spec.template is RenderTemplate.DOCUMENT
    assert spec.number_pages
    assert "```text" not in content
    assert '<table class="noca-print-users-table">' in content
    assert "<th>Username</th>" in content
    assert "<td>team-no-site</td>" in content
    assert "Site: Campus A (3 users)" in content
    assert "Site: Campus B (0 users)" in content
    assert content.index("Site: Campus A") < content.index("Site: Campus B")
    assert "Judge Chief <strong>(Chief judge)</strong>" in content
    assert content.count("(Chief judge)") == 1
    assert "<td>Room 101</td>" in content
    assert "<td>Not assigned</td>" in content
    assert "Name &lt;script&gt;alert(1)&lt;/script&gt; | $x$" in content
    assert "<td>Room &lt;A&gt;</td>" in content
    assert "<script>" not in content
    assert content.index("https://example.test/login") < content.index(build_rules_markdown(running_contest))
    assert content.index(build_rules_markdown(running_contest)) < content.index("Users by site and role")
    assert content.index("Users by site and role") < content.index("Users with no site assigned")
    assert (
        '<th scope="row">No site assigned</th><td>0</td><td>0</td><td>0</td><td>1</td><td>0</td><td>1</td>' in content
    )
    assert '<th scope="row">Campus A</th><td>0</td><td>1</td><td>1</td><td>1</td><td>0</td><td>3</td>' in content
    assert '<th scope="row">Campus B</th><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td>' in content
    assert (
        '<tfoot><tr><th scope="row">Total</th><td>0</td><td>1</td><td>1</td><td>2</td><td>0</td><td>4</td>' in content
    )
    assert content.index("### Judges (1)") < content.index("### Staff (1)") < content.rindex("### Teams (1)")


@pytest.mark.asyncio
async def test_users_pdf_preserves_rows_across_pages(
    session: AsyncSession,
    running_contest: Contest,
    uberadmin: UberAdmin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify site page breaks, aligned columns, and complete paginated rows."""
    import io

    from playwright.async_api import Page
    from pypdf import PdfReader

    from renderer.browser import PdfPrinter
    from renderer.page import build_page
    from renderer.worker import _with_footer

    # The fixture starts the contest relative to now, and a schedule that
    # crosses midnight prints dates on every time, which lengthens the cover.
    # A fixed same-day schedule keeps this layout test independent of the clock.
    running_contest.start_time = datetime(2026, 1, 15, 9, 0, tzinfo=UTC)
    site_a = await _make_site(session, running_contest.id, "Campus A")
    site_b = await _make_site(session, running_contest.id, "Campus B")
    for username, fullname, role, site_id in [
        ("admin-a", "Administrator", RoleEnum.ADMIN, site_a.id),
        ("judge-a", "Judge with a much longer full name", RoleEnum.JUDGE, site_a.id),
        ("team-b", "Team at Campus B", RoleEnum.TEAM, site_b.id),
    ]:
        await _make_user(session, running_contest.id, uberadmin, username, fullname, role, site_id=site_id)
    users = [
        User(
            username=f"roster-{i:03d}",
            fullname=f"Full name {i:03d}",
            role=RoleEnum.TEAM,
            contest_id=running_contest.id,
            location="Room 101",
        )
        for i in range(80)
    ]
    for user in users:
        user.password_hash = "unused-test-password-hash"
        user.created_by_uberadmin_id = uberadmin.id
    session.add_all(users)
    await session.flush()
    spec = await build_users_per_site_report(session, running_contest, "https://example.test/login")
    original_pdf = Page.pdf

    async def check_columns_and_print(page: Page, **kwargs: object) -> bytes:
        columns = await page.locator(".noca-print-users-table").evaluate_all(
            """tables => tables.map(table => Array.from(table.querySelectorAll('th'), cell => {
                const rect = cell.getBoundingClientRect();
                return [rect.left, rect.width];
            }).flat())"""
        )
        assert len(columns) == 4
        for column in columns:
            assert column == pytest.approx(columns[0], abs=0.1)
            assert column[3] == pytest.approx(2 * column[1], abs=0.1)
            assert column[5] == pytest.approx(column[1], abs=0.1)
        return await original_pdf(page, **kwargs)

    monkeypatch.setattr(Page, "pdf", check_columns_and_print)
    printer = PdfPrinter(sandbox=False, timeout_seconds=30, max_pages=30)
    try:
        await printer.start()
        pdf = _with_footer(await printer.print_page(build_page(spec)), spec)
    finally:
        await printer.stop()
    (tmp_path / "users-per-site.pdf").write_bytes(pdf)
    reader = PdfReader(io.BytesIO(pdf), strict=True)
    assert len(reader.pages) > 1
    page_texts = [page.extract_text() for page in reader.pages]
    text = "\n".join(page_texts)
    assert "https://example.test/login" in text
    assert "Contest rules" in text
    # The summary opens a page of its own after the cover, however long the
    # cover runs; locate it by its heading rather than by a page number.
    summary_pages = [index for index, page in enumerate(page_texts) if page.startswith("Users by site and role")]
    assert len(summary_pages) == 1
    assert summary_pages[0] > 0
    summary = page_texts[summary_pages[0]]
    assert "No site assigned" in summary
    assert "Campus A" in summary and "Campus B" in summary
    assert "Total" in summary
    assert "Users with no site assigned" not in summary
    assert "Site: Campus A" not in summary
    for i in range(80):
        assert text.count(f"roster-{i:03d}") == 1
    for heading in ("Users with no site assigned", "Site: Campus A", "Site: Campus B"):
        matches = [index for index, page in enumerate(page_texts) if heading in page]
        assert len(matches) == 1
        assert matches[0] > 0
        assert page_texts[matches[0]].startswith(heading)
    roster_pages = [page for page in page_texts if "roster-" in page]
    assert len(roster_pages) > 1
    assert all("Username" in page and "Fullname" in page and "Location" in page for page in roster_pages)


@pytest.mark.asyncio
async def test_rules_ranking_section_never_splits_across_pages(session: AsyncSession, running_contest: Contest) -> None:
    """A cover that runs long moves the whole ranking section to the next page.

    Filler lines before the rules push the cover past one page. The section is
    one keep-together block, so its heading text and its last bullet always
    print on the same page, and never as a lone bullet on an otherwise empty page.
    """
    import dataclasses
    import io

    from pypdf import PdfReader

    from renderer.browser import PdfPrinter
    from renderer.page import build_page

    running_contest.start_time = datetime(2026, 1, 15, 9, 0, tzinfo=UTC)
    spec = await build_users_per_site_report(session, running_contest, "https://example.test/login")
    assert '<div class="noca-print-keep-together">' in spec.markdown
    head, rules_heading, rest = spec.markdown.partition("# Contest rules")
    printer = PdfPrinter(sandbox=False, timeout_seconds=30, max_pages=30)
    try:
        await printer.start()
        for filler in (2, 8):
            markdown = head + "".join(f"Filler line {i}.\n\n" for i in range(filler)) + rules_heading + rest
            pdf = await printer.print_page(build_page(dataclasses.replace(spec, markdown=markdown)))
            pages = [page.extract_text() for page in PdfReader(io.BytesIO(pdf)).pages]
            ranking = [index for index, page in enumerate(pages) if "Teams are ranked" in page]
            printing = [index for index, page in enumerate(pages) if "Printing:" in page]
            assert ranking == printing == [1], (filler, ranking, printing)
    finally:
        await printer.stop()
