//  NOCA -- Next Online Contest Administrator
//  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
//  This program is distributed in the hope that it will be useful,
//  but WITHOUT ANY WARRANTY; without even the implied warranty of
//  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"use strict";

// Draws the small, non-interactive sample graph of the similarity guide. The
// data is an invented reading embedded by the server; the model and the ECharts
// option come from the same code as the report's graph, so the guide shows
// exactly what the report draws.
var ArenaHelpSimilarityGraph = (function () {
    function isDark(doc) {
        return doc.documentElement.getAttribute("data-bs-theme") === "dark";
    }

    // The sample is for reading, not for working with: no zoom, pan or drag.
    function sampleOption(Graph, data, tokens, dark) {
        var option = Graph.buildOption(Graph.buildModel(data, tokens.palette, dark), tokens);
        var series = option.series[0];
        series.roam = false;
        series.draggable = false;
        series.legendHoverLink = false;
        series.force.repulsion = 180;
        // The guide's figure names its points by letter, so the text can refer
        // to them; the report itself shows the group number inside the point.
        series.data.forEach(function (node) {
            node.label = { show: true, position: "right", formatter: node.id, color: tokens.ink, fontSize: 13 };
        });
        return option;
    }

    function render(holder, data, win) {
        var doc = holder.ownerDocument || win.document;
        var Graph = win.ArenaSimilarityGraph;
        if (!Graph || !win.NocaECharts || !win.echarts) { return null; }
        var manager = win.NocaECharts.create(holder);
        manager.render(function (chart) {
            chart.setOption(sampleOption(Graph, data, win.NocaECharts.tokens(), isDark(doc)), true);
        });
        return manager;
    }

    function bind() {
        if (typeof document === "undefined") { return; }
        var holder = document.querySelector("[data-help-similarity-graph]");
        if (!holder) { return; }
        var blob = document.getElementById(holder.getAttribute("data-help-similarity-graph"));
        if (!blob) { return; }
        try {
            render(holder, JSON.parse(blob.textContent), window);
        } catch (error) {
            // The example list above carries the same information in text.
        }
    }

    if (typeof document !== "undefined") {
        if (document.readyState === "loading") {
            document.addEventListener("DOMContentLoaded", bind);
        } else {
            bind();
        }
    }

    return { render: render, sampleOption: sampleOption };
})();

if (typeof module !== "undefined" && module.exports) {
    module.exports = ArenaHelpSimilarityGraph;
}
