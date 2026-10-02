#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Real report curves and legend controls stay visible across themes."""

from __future__ import annotations

import pytest
from playwright.async_api import Route, async_playwright

from renderer.page import PAGE_PATH, RENDER_ORIGIN, build_page, resolve_asset
from tests.web.test_contest_report_pdf import _context
from web.services.contest_report_pdf_service import build_contest_report_spec


@pytest.mark.asyncio
@pytest.mark.parametrize("theme,name,count", [("light", "White", 1), ("dark", "Black", 3)])
async def test_problem_race_contrast_and_legend_toggle(theme: str, name: str, count: int) -> None:
    """Inspect actual canvas pixels, tooltip entries, and both legend-controlled strokes."""
    contest, context = _context()
    context["chart_data"]["problem_race"] = [
        {"name": "White", "color": "#ffffff", "solved_minutes": [10]},
        {"name": "Black", "color": "#000000", "solved_minutes": [20, 60, 110]},
        {"name": "Red", "color": "#cc0000", "solved_minutes": [30, 90]},
    ]
    spec = build_contest_report_spec(contest, context, brand_name="NOCA")
    # Keep the shared builders interactive as on Web instead of freezing to PNG.
    html = build_page(spec).replace('<script src="/renderer/contest-report.js" defer></script>', "")
    html = html.replace('data-bs-theme="light"', f'data-bs-theme="{theme}"')

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(args=["--no-sandbox"])
        try:
            page = await browser.new_page(viewport={"width": 1280, "height": 900})

            async def handle(route: Route) -> None:
                if route.request.url == RENDER_ORIGIN + PAGE_PATH:
                    await route.fulfill(body=html, content_type="text/html")
                elif asset := resolve_asset(route.request.url):
                    await route.fulfill(body=asset[0].read_bytes(), content_type=asset[1])
                else:
                    await route.abort()

            await page.route("**/*", handle)
            await page.goto(RENDER_ORIGIN + PAGE_PATH)
            await page.wait_for_function(
                "echarts.getInstanceByDom(document.getElementById('chart-problem-race'))?.getOption().series.length > 0"
            )
            result = await page.evaluate(
                """([name, count]) => {
                    const chart = echarts.getInstanceByDom(document.getElementById('chart-problem-race'));
                    const option = chart.getOption();
                    const index = option.series.findIndex(s => s.name === name && !s.silent);
                    const position = chart.convertToPixel({seriesIndex: index}, [150, count]);
                    const canvas = chart.getDom().querySelector('canvas');
                    const ctx = canvas.getContext('2d');
                    const scale = canvas.width / chart.getWidth();
                    const pixels = Array.from(ctx.getImageData(
                        Math.round(position[0] * scale), Math.round(position[1] * scale) - 3, 1, 7
                    ).data);
                    const legend = option.legend[0].data.find(item => item.name === name);
                    const background = option.backgroundColor;
                    chart.dispatchAction({type: 'legendUnSelect', name});
                    const models = chart.getModel().getSeriesByName(name);
                    const hidden = models.map(model => chart.getModel().isSeriesFiltered(model));
                    chart.dispatchAction({type: 'legendSelect', name});
                    chart.dispatchAction({type: 'showTip', seriesIndex: index, dataIndex: count});
                    return {pixels, legend, hidden, background};
                }""",
                [name, count],
            )
            # A contrasting border must reach the actual rendered line pixels.
            rgb = [result["pixels"][offset : offset + 3] for offset in range(0, 28, 4)]
            brightness = [sum(pixel) for pixel in rgb]
            assert max(brightness) - min(brightness) > 300
            assert result["legend"]["itemStyle"]["borderWidth"] > 0
            assert result["legend"]["itemStyle"]["color"] == ("#ffffff" if name == "White" else "#000000")
            assert result["hidden"] == [True, True], "the outline must hide with the problem"
            assert result["background"] == "transparent"
            tooltip = await page.locator("#chart-problem-race").inner_text()
            assert tooltip.count(name) == 1, "the outline must not duplicate the tooltip entry"

            # Retheming must recompute contrast for the opposite problem color.
            other_theme = "dark" if theme == "light" else "light"
            other_name = "Black" if name == "White" else "White"
            await page.evaluate("theme => document.documentElement.dataset.bsTheme = theme", other_theme)
            await page.wait_for_function(
                """name => echarts.getInstanceByDom(document.getElementById('chart-problem-race'))
                    .getOption().series.filter(s => s.name === name).length === 2""",
                arg=other_name,
            )
        finally:
            await browser.close()
