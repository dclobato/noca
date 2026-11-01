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


@pytest.mark.asyncio
@pytest.mark.parametrize("theme,values", [("light", [30, 20, 10, 0]), ("dark", [0, 0, 0, 0])])
async def test_distributions_switch_stacked_orientation_on_resize(theme: str, values: list[int]) -> None:
    """One bar switches both axes while retaining every segment, even at zero."""
    contest, context = _context(problem_count=4)
    items = [
        {"name": name, "value": value, "color": color}
        for name, value, color in zip("ABCD", values, ["#cc0000", "#ffffff", "#000000", "#4488ee"], strict=True)
    ]
    context["chart_data"]["submissions_pie"] = items
    context["chart_data"]["accepted_pie"] = items
    spec = build_contest_report_spec(contest, context, brand_name="NOCA")
    html = build_page(spec).replace('<script src="/renderer/contest-report.js" defer></script>', "")
    html = html.replace('<link rel="stylesheet" href="/renderer/contest-report.css">', "")
    html = html.replace('class="noca-contest-report-print"', 'class="px-3"')
    html = html.replace('data-bs-theme="light"', f'data-bs-theme="{theme}"')
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(args=["--no-sandbox"])
        try:
            page = await browser.new_page(viewport={"width": 1360, "height": 900})
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))

            async def handle(route: Route) -> None:
                if route.request.url == RENDER_ORIGIN + PAGE_PATH:
                    await route.fulfill(body=html, content_type="text/html")
                elif asset := resolve_asset(route.request.url):
                    await route.fulfill(body=asset[0].read_bytes(), content_type=asset[1])
                else:
                    await route.abort()

            await page.route("**/*", handle)
            await page.goto(RENDER_ORIGIN + PAGE_PATH)
            for width, vertical in [(1360, True), (390, False), (1360, True)]:
                await page.set_viewport_size({"width": width, "height": 900})
                for chart_id in ("chart-submissions-dist", "chart-accepted-dist"):
                    await page.wait_for_function(
                        """([id, vertical]) => {
                            const chart = echarts.getInstanceByDom(document.getElementById(id));
                            const option = chart?.getOption();
                            return option?.xAxis?.[0].type === (vertical ? 'category' : 'value')
                                && option.yAxis[0].type === (vertical ? 'value' : 'category');
                        }""",
                        arg=[chart_id, vertical],
                    )
                    result = await page.locator(f"#{chart_id}").evaluate(
                        """(element, vertical) => {
                            const option = echarts.getInstanceByDom(element).getOption();
                            return {
                                series: option.series.map(s => ({name:s.name, value:s.data[0], stack:s.stack})),
                                categories: (vertical ? option.xAxis : option.yAxis)[0].data,
                                maximum: (vertical ? option.yAxis : option.xAxis)[0].max,
                                tooltip: option.tooltip[0].formatter({seriesName:'A', value:30}),
                                width: element.getBoundingClientRect().width
                            };
                        }""",
                        vertical,
                    )
                    expected = list(zip("ABCD", values, strict=True))
                    if vertical:
                        expected.reverse()
                    assert result["series"] == [
                        {"name": name, "value": value, "stack": "total"} for name, value in expected
                    ]
                    assert len(result["categories"]) == 1
                    assert result["maximum"] == (sum(values) or 1)
                    assert "NaN" not in result["tooltip"]
                    assert result["width"] <= width
            assert not errors
        finally:
            await browser.close()
