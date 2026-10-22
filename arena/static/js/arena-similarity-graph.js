//  NOCA -- Next Online Contest Administrator
//  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
//  This program is distributed in the hope that it will be useful,
//  but WITHOUT ANY WARRANTY; without even the implied warranty of
//  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"use strict";

// Force-directed graph of the similarity report (#313). It only draws what the
// server already decided: one node per student, one undirected edge per support
// pair of a group, coloured by group with the group number inside the point;
// a student's name appears on hover. The edge strength is the number
// of selected problems on which the pair reached the threshold; raw scores are
// shown on interaction and never folded into distance. Distances are a visual
// aid: they are approximate and say nothing about copying or direction.
var ArenaSimilarityGraph = (function () {
    var EDGE_LENGTH_MIN = 50;
    var EDGE_LENGTH_MAX = 190;
    var WIDTH_MIN = 1.5;
    var WIDTH_MAX = 6;
    var GOLDEN_ANGLE = 137.508;

    // One distinct colour per group: the theme palette first, then hues stepped
    // by the golden angle so no two groups ever share a colour.
    function groupColors(total, palette, dark) {
        var colors = [];
        for (var i = 0; i < total; i += 1) {
            if (i < palette.length) {
                colors.push(palette[i]);
            } else {
                var hue = Math.round(((i - palette.length) * GOLDEN_ANGLE + 20) % 360 * 10) / 10;
                colors.push("hsl(" + hue + ", 62%, " + (dark ? 66 : 42) + "%)");
            }
        }
        return colors;
    }

    // Target length of an edge: the stronger the pair, the shorter. A single
    // distinct strength has nothing to contrast, so it gets the middle length.
    function edgeLength(count, low, high) {
        if (high === low) { return Math.round((EDGE_LENGTH_MIN + EDGE_LENGTH_MAX) / 2); }
        var ratio = (count - low) / (high - low);
        return Math.round(EDGE_LENGTH_MAX - ratio * (EDGE_LENGTH_MAX - EDGE_LENGTH_MIN));
    }

    function edgeWidth(count, low, high) {
        if (high === low) { return (WIDTH_MIN + WIDTH_MAX) / 2; }
        return WIDTH_MIN + (count - low) / (high - low) * (WIDTH_MAX - WIDTH_MIN);
    }

    // Pure mapping from the serialized reading to the graph model.
    function buildModel(reading, palette, dark) {
        var who = {};
        reading.participants.forEach(function (p) { who[p.user_id] = p.name; });
        var groupOf = {};
        reading.groups.forEach(function (group, index) {
            group.members.forEach(function (id) { groupOf[id] = index; });
        });
        var colors = groupColors(reading.groups.length, palette, dark);
        var edges = [];
        reading.groups.forEach(function (group, index) {
            group.edges.forEach(function (edge) {
                edges.push({ low: edge.low, high: edge.high, count: edge.count, group: index, evidence: edge.evidence });
            });
        });
        var counts = edges.map(function (edge) { return edge.count; });
        var low = counts.length ? Math.min.apply(null, counts) : 0;
        var high = counts.length ? Math.max.apply(null, counts) : 0;
        edges.forEach(function (edge) {
            edge.length = edgeLength(edge.count, low, high);
            edge.width = edgeWidth(edge.count, low, high);
        });
        return {
            nodes: reading.participants.map(function (p) {
                var index = Object.prototype.hasOwnProperty.call(groupOf, p.user_id) ? groupOf[p.user_id] : -1;
                return { id: p.user_id, name: p.name, group: index };
            }),
            groups: reading.groups.map(function (group, index) {
                return {
                    index: index,
                    label: "Group " + (index + 1),
                    size: group.members.length,
                    color: colors[index],
                };
            }),
            edges: edges,
            names: who,
            minCount: low,
            maxCount: high,
            edgeLengthRange: low === high ? EDGE_LENGTH_MIN + (EDGE_LENGTH_MAX - EDGE_LENGTH_MIN) / 2
                : [EDGE_LENGTH_MIN, EDGE_LENGTH_MAX],
        };
    }

    function escapeHtml(value) {
        return String(value).replace(/[&<>"']/g, function (ch) {
            return { "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;" }[ch];
        });
    }

    // ECharts option for a model. `ink` and `muted` come from the shared theme.
    function buildOption(model, tokens) {
        var categories = model.groups.map(function (group) {
            return { name: group.label, itemStyle: { color: group.color } };
        });
        categories.push({ name: "Not in a group", itemStyle: { color: tokens.emptyText } });
        var neutral = categories.length - 1;
        return {
            animation: false,
            tooltip: { trigger: "item", confine: true, renderMode: "html", formatter: function (params) {
                if (params.dataType === "edge") {
                    return escapeHtml(model.names[params.data.source] + " – " + model.names[params.data.target]) +
                        "<br>" + params.data.value + " problem" + (params.data.value === 1 ? "" : "s");
                }
                var group = params.data.group;
                return escapeHtml(params.data.name) + "<br>" +
                    (group < 0 ? "Not in a group" : escapeHtml(model.groups[group].label));
            } },
            legend: { type: "scroll", bottom: 0, data: categories.map(function (c) { return c.name; }) },
            series: [{
                type: "graph",
                layout: "force",
                roam: true,
                draggable: true,
                categories: categories,
                label: { show: false },
                emphasis: { focus: "adjacency", lineStyle: { width: WIDTH_MAX + 2 } },
                legendHoverLink: false,
                force: { repulsion: 260, gravity: 0.05, edgeLength: model.edgeLengthRange, layoutAnimation: true },
                lineStyle: { color: tokens.label, opacity: 0.7, curveness: 0 },
                data: model.nodes.map(function (node) {
                    var grouped = node.group >= 0;
                    return {
                        id: node.id,
                        name: node.name,
                        group: node.group,
                        category: grouped ? node.group : neutral,
                        symbol: "circle",
                        label: grouped ? {
                            show: true,
                            position: "inside",
                            formatter: String(node.group + 1),
                            color: tokens.sliceBorder,
                            fontWeight: "bold",
                            fontSize: 11,
                        } : { show: false },
                        symbolSize: grouped ? 26 : 10,
                        itemStyle: { color: grouped ? model.groups[node.group].color : tokens.emptyText },
                    };
                }),
                links: model.edges.map(function (edge, index) {
                    return {
                        id: String(index),
                        source: edge.low,
                        target: edge.high,
                        value: edge.count,
                        lineStyle: { width: edge.width },
                    };
                }),
            }],
        };
    }

    function create(root, deps) {
        var doc = root.ownerDocument || document;
        var win = deps.win || window;
        var model = null;
        var meta = {};
        var manager = null;
        var formatScore = deps.formatScore;
        var pairUrlTemplate = null;

        function $(sel) { return root.querySelector(sel); }

        function make(tag, className, value) {
            var node = doc.createElement(tag);
            if (className) { node.className = className; }
            if (value !== undefined) { node.textContent = value; }
            return node;
        }

        function isDark() {
            var attr = doc.documentElement && doc.documentElement.getAttribute("data-bs-theme");
            return attr === "dark";
        }

        function problemLabel(id) {
            var info = meta[id];
            return info ? "#" + info.arena_number + " " + info.title : id;
        }

        // Exact scores and the existing pair links of the chosen edges, as
        // text nodes and anchors only.
        function showDetail(edges, heading) {
            var panel = $("[data-similarity-graph-detail]");
            if (!panel) { return; }
            panel.textContent = "";
            var top = make("div", "d-flex justify-content-between align-items-start gap-2 mb-2");
            top.appendChild(make("h3", "h6 mb-0", heading));
            var close = make("button", "btn-close");
            close.setAttribute("type", "button");
            close.setAttribute("aria-label", "Close the details");
            close.addEventListener("click", hideDetail);
            top.appendChild(close);
            panel.appendChild(top);
            edges.forEach(function (edge) {
                var title = model.names[edge.low] + " – " + model.names[edge.high];
                var block = make("div", "mb-2");
                block.appendChild(make("p", "mb-1 fw-semibold", title + " · " + edge.count +
                    " problem" + (edge.count === 1 ? "" : "s")));
                var list = make("ul", "list-unstyled mb-0");
                edge.evidence.forEach(function (item) {
                    var li = make("li");
                    var link = make("a", "arena-sim-graph-pair", problemLabel(item.problem_id) + ": score " +
                        formatScore(item.score));
                    link.setAttribute("href", pairUrlTemplate
                        ? win.NocaSimilarityMatrix.pairUrl(pairUrlTemplate, item.problem_id, edge.low, edge.high)
                        : item.url);
                    li.appendChild(link);
                    list.appendChild(li);
                });
                block.appendChild(list);
                panel.appendChild(block);
            });
            panel.hidden = false;
        }

        function hideDetail() {
            var panel = $("[data-similarity-graph-detail]");
            if (panel) { panel.textContent = ""; panel.hidden = true; }
        }

        function onClick(params) {
            if (!model) { return; }
            if (params.dataType === "edge") {
                var edge = model.edges[Number(params.data.id)];
                if (edge) { showDetail([edge], "Pair comparisons"); }
            } else if (params.dataType === "node") {
                var id = params.data.id;
                var linked = model.edges.filter(function (e) { return e.low === id || e.high === id; });
                if (linked.length) { showDetail(linked, "Pairs of " + model.names[id]); } else { hideDetail(); }
            }
        }

        function onBackground(event) {
            if (!event.target) { hideDetail(); }
        }

        function draw(chart) {
            var tokens = win.NocaECharts.tokens();
            chart.setOption(buildOption(model, tokens), true);
            // The managed chart may be recreated on a theme change and is reused
            // on a refresh: rebinding must never stack handlers.
            chart.off("click");
            chart.on("click", onClick);
            // A click on the empty background (no node or edge under it) closes
            // the details; the zrender handler is replaced, never stacked.
            var zr = chart.getZr();
            zr.off("click", onBackground);
            zr.on("click", onBackground);
            bindLegendHover(chart);
        }

        // The legend's own hover link maps a category name onto the wrong
        // data, so it is disabled: hovering a group name focuses exactly the
        // members of that group and fades everything else.
        function legendGroup(event) {
            var item = event && event.batch ? event.batch[0] : event;
            if (!item || item.dataIndex !== undefined || !model) { return -1; }
            for (var i = 0; i < model.groups.length; i += 1) {
                if (model.groups[i].label === item.name) { return i; }
            }
            return -1;
        }

        function groupIndexes(group) {
            var indexes = [];
            model.nodes.forEach(function (node, position) {
                if (node.group === group) { indexes.push(position); }
            });
            return indexes;
        }

        function bindLegendHover(chart) {
            chart.off("highlight");
            chart.off("downplay");
            ["highlight", "downplay"].forEach(function (action) {
                chart.on(action, function (event) {
                    var group = legendGroup(event);
                    if (group >= 0) {
                        chart.dispatchAction({ type: action, seriesIndex: 0, dataIndex: groupIndexes(group) });
                    }
                });
            });
        }

        function setMessage(text) {
            var node = $("[data-similarity-graph-empty]");
            if (!node) { return; }
            node.textContent = text || "";
            node.hidden = !text;
        }

        function summary(m) {
            return "Graph of " + m.nodes.length + " students in " + m.groups.length + " group" +
                (m.groups.length === 1 ? "" : "s") + " with " + m.edges.length + " linked pair" +
                (m.edges.length === 1 ? "" : "s") + ". The tables below hold the same information.";
        }

        function dispose() {
            if (manager) { manager.dispose(); manager = null; }
        }

        var shown = false;

        // The chart only exists while the modal is open: ECharts needs a
        // laid-out container, and a closed graph costs nothing.
        function ensureDrawn() {
            var holder = $("[data-similarity-graph]");
            if (!shown || !model || !holder) { return; }
            holder.hidden = false;
            holder.setAttribute("aria-label", summary(model));
            if (!manager) { manager = win.NocaECharts.create(holder); }
            manager.render(draw);
        }

        function bindModal() {
            var modal = $("[data-similarity-graph-modal]");
            if (!modal) { return; }
            modal.addEventListener("shown.bs.modal", function () { shown = true; ensureDrawn(); });
            modal.addEventListener("hidden.bs.modal", function () {
                shown = false;
                hideDetail();
                dispose();
            });
        }

        function setAvailable(on) {
            var button = $("[data-similarity-graph-open]");
            if (button) { button.disabled = !on; }
        }

        // The wheel belongs to the page (it scrolls the modal); the chart only
        // zooms on Ctrl/Cmd + wheel. Dragging the background still pans.
        function bindWheel() {
            var holder = $("[data-similarity-graph]");
            if (!holder) { return; }
            holder.addEventListener("wheel", function (event) {
                if (!event.ctrlKey && !event.metaKey) { event.stopPropagation(); }
            }, { capture: true, passive: true });
        }

        bindModal();
        bindWheel();

        // Redraws the graph for a new reading; any open detail belongs to the
        // old one, so it is dropped.
        function update(data) {
            var holder = $("[data-similarity-graph]");
            hideDetail();
            if (!holder || !data || !data.reading) { return; }
            meta = {};
            data.problems.forEach(function (p) { meta[p.problem_id] = p; });
            var reading = data.reading;
            pairUrlTemplate = reading.pair_url_template;
            if (!reading.groups.length || !reading.participants.length) {
                model = null;
                dispose();
                setAvailable(false);
                holder.hidden = true;
                setMessage(reading.parameters.groups_applicable
                    ? "No two students reach the threshold on enough problems, so there is nothing to connect."
                    : "Fewer than two problems are selected, so no group is formed.");
                return;
            }
            if (!win.NocaECharts || !win.echarts) {
                model = null;
                setAvailable(false);
                holder.hidden = true;
                setMessage("The graph could not be loaded. The tables below hold the same information.");
                return;
            }
            var tokens = win.NocaECharts.tokens();
            model = buildModel(reading, tokens.palette, isDark());
            setMessage("");
            setAvailable(true);
            ensureDrawn();
        }

        return { update: update, dispose: dispose, model: function () { return model; } };
    }

    return {
        create: create,
        buildModel: buildModel,
        buildOption: buildOption,
        groupColors: groupColors,
        edgeLength: edgeLength,
    };
})();

if (typeof module !== "undefined" && module.exports) {
    module.exports = ArenaSimilarityGraph;
}
