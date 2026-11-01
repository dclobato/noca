#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Build the printable contest rules and user roster grouped by site and role."""

from __future__ import annotations

from collections import Counter
from html import escape

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import RoleEnum
from shared.services.render_spool import RenderJobSpec, RenderTemplate
from web.config import settings
from web.models.contest import Contest
from web.models.users import User
from web.services.problem_booklet.content import build_rules_markdown
from web.services.site_service import list_contest_sites
from web.version import APP_VERSION

_ROLE_ORDER: list[RoleEnum] = [
    RoleEnum.ADMIN,
    RoleEnum.JUDGE,
    RoleEnum.STAFF,
    RoleEnum.TEAM,
    RoleEnum.USER,
]

_ROLE_SECTION_TITLES: dict[RoleEnum, str] = {
    RoleEnum.ADMIN: "Admins",
    RoleEnum.JUDGE: "Judges",
    RoleEnum.STAFF: "Staff",
    RoleEnum.TEAM: "Teams",
    RoleEnum.USER: "Users",
}


def _text(value: str) -> str:
    """Keep administrator-entered text literal in HTML blocks."""
    return escape(value)


def _summary_section(groups: list[tuple[str, list[User]]]) -> list[str]:
    """Summarize each site's role counts and the contest-wide totals."""
    rows: list[str] = []
    totals: Counter[RoleEnum] = Counter()
    for name, users in groups:
        counts = Counter(user.role for user in users)
        totals.update(counts)
        cells = "".join(f"<td>{counts[role]}</td>" for role in _ROLE_ORDER)
        rows.append(f'<tr><th scope="row">{_text(name)}</th>{cells}<td>{len(users)}</td></tr>')
    headers = "".join(f'<th scope="col">{_ROLE_SECTION_TITLES[role]}</th>' for role in _ROLE_ORDER)
    total_cells = "".join(f"<td>{totals[role]}</td>" for role in _ROLE_ORDER)
    return [
        '<h2 class="noca-print-users-site">Users by site and role</h2>',
        "",
        '<table class="noca-print-users-summary"><thead><tr><th scope="col">Site</th>'
        + headers
        + '<th scope="col">Total</th></tr></thead><tbody>'
        + "".join(rows)
        + '</tbody><tfoot><tr><th scope="row">Total</th>'
        + total_cells
        + f"<td>{sum(totals.values())}</td></tr></tfoot></table>",
        "",
    ]


def _role_sections(users: list[User], chief_judge_id: str | None) -> list[str]:
    """Build role headings and wrapping tables for one site's users."""
    lines: list[str] = []
    for role in _ROLE_ORDER:
        role_users = [user for user in users if user.role == role]
        lines.extend([f"### {_ROLE_SECTION_TITLES[role]} ({len(role_users)})", ""])
        if not role_users:
            lines.extend(["No users with this role in this site.", ""])
            continue
        rows = []
        for user in role_users:
            name = _text(user.fullname)
            if user.id == chief_judge_id:
                name += " <strong>(Chief judge)</strong>"
            location = (user.location or "").strip() or "Not assigned"
            rows.append(f"<tr><td>{_text(user.username)}</td><td>{name}</td><td>{_text(location)}</td></tr>")
        lines.extend(
            [
                '<table class="noca-print-users-table"><thead><tr>'
                "<th>Username</th><th>Fullname</th><th>Location</th></tr></thead><tbody>"
                + "".join(rows)
                + "</tbody></table>",
                "",
            ]
        )
    return lines


async def build_users_per_site_report(
    session: AsyncSession,
    contest: Contest,
    login_url: str,
) -> RenderJobSpec:
    """Snapshot users by site and role, preceded by the booklet's contest rules.

    Args:
        session: Database session for loading users and sites.
        contest: Contest whose users are being reported.
        login_url: Absolute URL to the contest login page.

    Returns:
        The document job for the shared PDF renderer.
    """
    result = await session.execute(select(User).where(User.contest_id == contest.id).order_by(User.username))
    users = list(result.scalars().all())
    sites = await list_contest_sites(session, contest.id)
    users_no_site = [user for user in users if user.site_id is None]
    groups = [("No site assigned", users_no_site)] + [
        (site.sitename, [user for user in users if user.site_id == site.id]) for site in sites
    ]
    lines = [
        f"<h1>Contest {_text(contest.contest_name)} ({_text(contest.login_slug)})</h1>",
        "",
        f"<p>Login URL: {_text(login_url)}</p>",
        "",
        build_rules_markdown(contest),
        *_summary_section(groups),
        '<h2 class="noca-print-users-site">Users with no site assigned</h2>',
        "",
    ]
    if users_no_site:
        lines.extend(_role_sections(users_no_site, contest.chief_judge_id))
    else:
        lines.extend(["No users without a site assignment.", ""])
    for name, site_users in groups[1:]:
        lines.extend(
            [
                f'<h2 class="noca-print-users-site">Site: {_text(name)} ({len(site_users)} users)</h2>',
                "",
                *_role_sections(site_users, contest.chief_judge_id),
            ]
        )
    return RenderJobSpec(
        template=RenderTemplate.DOCUMENT,
        markdown="\n".join(lines),
        footer_credit=f"Powered by {settings.BRAND_NAME} v{APP_VERSION}",
        number_pages=True,
    )
