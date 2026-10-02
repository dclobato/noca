// NOCA -- Next Online Contest Administrator
// Copyright (c) 2026 The NOCA Authors (see AUTHORS)
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

/** Freeze fully rendered report charts before signalling readiness to print. */
document.addEventListener("DOMContentLoaded", async function () {
    "use strict";
    var root = document.documentElement;
    try {
        await document.fonts.ready;
        document.querySelectorAll("[id^='chart-']").forEach(function (element) {
            var chart = window.echarts && window.echarts.getInstanceByDom(element);
            if (!chart) throw new Error("Report chart could not be rendered: " + element.id);
            chart.resize();
            if (chart.getOption().series[0].type === "pie") {
                chart.setOption({ series: [{
                    radius: ["25%", "50%"],
                    label: { fontSize: 10 },
                    labelLine: { length: 8, length2: 8 }
                }] });
            }
            var image = document.createElement("img");
            image.src = chart.getDataURL({ type: "png", pixelRatio: 2, backgroundColor: "#ffffff" });
            image.alt = element.getAttribute("aria-label") || "Report chart";
            image.className = "noca-report-chart-image";
            chart.dispose();
            element.replaceChildren(image);
        });
        await Promise.all(Array.from(document.images, function (image) { return image.decode(); }));
        root.setAttribute("data-noca-render", "done");
    } catch (error) {
        root.setAttribute("data-noca-render-error", String(error.message || error));
        root.setAttribute("data-noca-render", "error");
    }
});
