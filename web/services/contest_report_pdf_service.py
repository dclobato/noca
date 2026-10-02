#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Snapshot Web contest reports for the isolated PDF renderer."""

from __future__ import annotations

import base64
from typing import Any

from shared.services.balloon_assets import normalize_hex_color, normalize_letter, render_balloon_svg
from shared.services.render_spool import RenderJobSpec, RenderTemplate
from web.models.contest import Contest
from web.services.contest_report_service import ALL_VERDICTS
from web.version import APP_VERSION


def build_contest_report_spec(contest: Contest, context: dict[str, Any], *, brand_name: str) -> RenderJobSpec:
    """Build a viewer-independent snapshot of the report's selected site.

    Args:
        contest: Authorized, started contest.
        context: Report and chart data used by the HTML page.
        brand_name: Web's configured public brand name.

    Returns:
        A landscape, light-theme report job with embedded balloon artwork.
    """
    balloons = {}
    for problem in context["report"]["problems"]:
        svg = render_balloon_svg(normalize_hex_color(problem["color"]), normalize_letter(problem["label"]))
        balloons[problem["label"]] = "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode("ascii")
    return RenderJobSpec(
        RenderTemplate.CONTEST_REPORT,
        fields={"title": f"{contest.contest_name} - Reports", "layout_version": "2"},
        data={
            "contest": {"contest_name": contest.contest_name},
            "report": context["report"],
            "chart_data": context["chart_data"],
            "selected_site_name": context["selected_site_name"],
            "site_label": context["selected_site_name"] or "All sites",
            "all_verdicts": [{"value": verdict.value} for verdict in ALL_VERDICTS],
            "balloon_urls": balloons,
        },
        footer_credit=f"Powered by {brand_name} v{APP_VERSION}",
        number_pages=True,
    )
