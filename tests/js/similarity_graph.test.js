//  NOCA -- Next Online Contest Administrator
//  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
//  This program is distributed in the hope that it will be useful,
//  but WITHOUT ANY WARRANTY; without even the implied warranty of
//  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const { installDom, makeElement } = require("./_dom_stub.js");
const Graph = require("../../arena/static/js/arena-similarity-graph.js");

const PALETTE = ["#1", "#2", "#3", "#4", "#5", "#6", "#7", "#8"];
const TOKENS = { palette: PALETTE, emptyText: "#999", ink: "#000", label: "#555" };

function ev(problem, score, url) {
    return { problem_id: problem, score, earlier: "low", url };
}

function reading(overrides) {
    return Object.assign({
        parameters: { problems: ["p1", "p2"], threshold: 0.9, n: 2, n_mode: "auto", groups_applicable: true, query: {} },
        participants: [
            { user_id: "a", name: "Ana" }, { user_id: "b", name: "Bia" },
            { user_id: "c", name: "Caio" }, { user_id: "d", name: "Dani" },
        ],
        aggregate: [],
        groups: [{ members: ["a", "b", "c"], edges: [
            { low: "a", high: "b", count: 2, evidence: [ev("p1", 1, "/pair/p1/a/b?threshold=0.9"), ev("p2", 0.95, "/pair/p2/a/b?threshold=0.9")] },
            { low: "b", high: "c", count: 1, evidence: [ev("p1", 0.92, "/pair/p1/b/c?threshold=0.9")] },
        ] }],
        problem_readings: [],
    }, overrides || {});
}

test("nodes follow the groups and isolated students are neutral", () => {
    const model = Graph.buildModel(reading(), PALETTE, false);
    assert.deepEqual(model.nodes.map((n) => n.group), [0, 0, 0, -1]);
    assert.equal(model.groups[0].label, "Group 1");
    assert.equal(model.groups[0].size, 3);
});

test("chained group draws only support edges, never A-C", () => {
    const model = Graph.buildModel(reading(), PALETTE, false);
    const pairs = model.edges.map((e) => e.low + e.high).sort();
    assert.deepEqual(pairs, ["ab", "bc"]);
});

test("stronger edges are shorter and thicker; equal counts get the midpoint", () => {
    const model = Graph.buildModel(reading(), PALETTE, false);
    const strong = model.edges.find((e) => e.count === 2);
    const weak = model.edges.find((e) => e.count === 1);
    assert.ok(strong.length < weak.length);
    assert.ok(strong.width > weak.width);
    const equal = reading();
    equal.groups[0].edges[1].count = 2;
    const flat = Graph.buildModel(equal, PALETTE, false);
    assert.equal(flat.edges[0].length, flat.edges[1].length);
    assert.equal(typeof flat.edgeLengthRange, "number");
    assert.ok(flat.edges[0].length > 50 && flat.edges[0].length < 190);
});

test("every group gets a distinct color beyond the palette size", () => {
    const colors = Graph.groupColors(30, PALETTE, false);
    assert.equal(new Set(colors).size, 30);
    assert.notDeepEqual(Graph.groupColors(12, PALETTE, true).slice(8), Graph.groupColors(12, PALETTE, false).slice(8));
});

test("no groups yields an empty model", () => {
    const model = Graph.buildModel(reading({ groups: [] }), PALETTE, false);
    assert.equal(model.edges.length, 0);
    assert.equal(model.groups.length, 0);
});

test("option maps value to count and escapes names in tooltips", () => {
    const data = reading();
    data.participants[0].name = "<img src=x onerror=alert(1)>";
    const model = Graph.buildModel(data, PALETTE, false);
    const option = Graph.buildOption(model, TOKENS);
    const series = option.series[0];
    assert.equal(series.type, "graph");
    assert.equal(series.layout, "force");
    assert.deepEqual(series.force.edgeLength, [50, 190]);
    assert.deepEqual(series.links.map((l) => l.value), [2, 1]);
    const html = option.tooltip.formatter({ dataType: "node", data: series.data[0] });
    assert.ok(!html.includes("<img"));
    const edge = option.tooltip.formatter({ dataType: "edge", data: series.links[0] });
    assert.match(edge, /2 problems/);
});

test("grouped students show the group number inside the point; names stay in the tooltip", () => {
    const model = Graph.buildModel(reading(), PALETTE, false);
    const series = Graph.buildOption(model, TOKENS).series[0];
    assert.equal(series.label.show, false);
    assert.equal(series.data[0].label.formatter, "1");
    assert.equal(series.data[0].label.position, "inside");
    assert.equal(series.data[3].label.show, false);
    assert.ok(series.data.every((node) => node.symbol === "circle"));
});

function setup() {
    installDom([]);
    const doc = global.document;
    const nodes = {
        "[data-similarity-graph]": makeElement("div"),
        "[data-similarity-graph-empty]": makeElement("p"),
        "[data-similarity-graph-detail]": makeElement("div"),
        "[data-similarity-graph-modal]": makeElement("div"),
        "[data-similarity-graph-open]": makeElement("button"),
    };
    const root = Object.assign(makeElement("div"), { ownerDocument: doc, querySelector: (sel) => nodes[sel] });
    const chart = { handlers: {}, options: [], actions: [], setOption(o) { this.options.push(o); },
        on(name, fn) { this.handlers[name] = (this.handlers[name] || []).concat(fn); },
        off(name) { this.handlers[name] = []; },
        dispatchAction(a) { this.actions.push(a); },
        zr: { handlers: [], on(n, fn) { this.handlers.push(fn); }, off(n, fn) { this.handlers = this.handlers.filter((f) => f !== fn); } },
        getZr() { return this.zr; } };
    let created = 0;
    const win = {
        echarts: {},
        NocaECharts: {
            tokens: () => TOKENS,
            create: () => { created += 1; return { render(fn) { fn(chart); }, dispose() { chart.disposed = true; } }; },
        },
    };
    const graph = Graph.create(root, { win, formatScore: (s) => s.toFixed(2) });
    const open = () => nodes["[data-similarity-graph-modal]"].listeners["shown.bs.modal"]();
    const close = () => nodes["[data-similarity-graph-modal]"].listeners["hidden.bs.modal"]();
    return { graph, nodes, chart, open, close, created: () => created };
}

function payload(r) {
    return { problems: [{ problem_id: "p1", arena_number: 1, title: "One" }, { problem_id: "p2", arena_number: 2, title: "Two" }],
        reading: r || reading() };
}

function text(node) {
    let out = String(node.textContent || "");
    Object.values(node.attributes || {}).forEach((v) => { out += " " + v; });
    (node.children || []).forEach((c) => { out += " " + text(c); });
    return out;
}

test("an edge click shows exact scores and the unchanged pair links", () => {
    const { graph, nodes, chart, open } = setup();
    graph.update(payload());
    open();
    assert.equal(nodes["[data-similarity-graph]"].hidden, false);
    chart.handlers.click.forEach((fn) => fn({ dataType: "edge", data: { id: "0" } }));
    const detail = nodes["[data-similarity-graph-detail]"];
    const html = text(detail);
    assert.match(html, /Ana – Bia/);
    assert.match(html, /#1 One: score 1\.00/);
    assert.match(html, /#2 Two: score 0\.95/);
    assert.match(html, /\/pair\/p1\/a\/b\?threshold=0\.9/);
    assert.equal(detail.hidden, false);
});

test("refreshes never stack click handlers and drop the open detail", () => {
    const { graph, nodes, chart, open } = setup();
    graph.update(payload());
    open();
    chart.handlers.click.forEach((fn) => fn({ dataType: "edge", data: { id: "0" } }));
    graph.update(payload());
    graph.update(payload());
    assert.equal(chart.handlers.click.length, 1);
    assert.equal(nodes["[data-similarity-graph-detail]"].hidden, true);
    assert.equal(chart.options.length, 3);
});

test("the graph stays hidden until the modal opens and is disposed when it closes", () => {
    const { graph, nodes, chart, open, close, created } = setup();
    graph.update(payload());
    assert.equal(created(), 0);
    assert.equal(nodes["[data-similarity-graph-open]"].disabled, false);
    open();
    assert.equal(created(), 1);
    close();
    assert.equal(chart.disposed, true);
    open();
    assert.equal(created(), 2);
});

test("the detail closes from its button and from a click on the empty background", () => {
    const { graph, nodes, chart, open } = setup();
    graph.update(payload());
    open();
    const detail = nodes["[data-similarity-graph-detail]"];
    const show = () => chart.handlers.click.forEach((fn) => fn({ dataType: "edge", data: { id: "0" } }));
    show();
    assert.equal(detail.hidden, false);
    const button = detail.children[0].children.find((c) => c.className === "btn-close");
    assert.equal(button.getAttribute("aria-label"), "Close the details");
    button.click();
    assert.equal(detail.hidden, true);
    show();
    chart.zr.handlers.forEach((fn) => fn({ target: { id: "node" } }));
    assert.equal(detail.hidden, false);
    chart.zr.handlers.forEach((fn) => fn({ target: undefined }));
    assert.equal(detail.hidden, true);
    graph.update(payload());
    assert.equal(chart.zr.handlers.length, 1);
});

test("the wheel only reaches the chart with Ctrl or Cmd held", () => {
    const { nodes } = setup();
    const wheel = nodes["[data-similarity-graph]"].listeners.wheel;
    let stopped = 0;
    const event = (extra) => Object.assign({ ctrlKey: false, metaKey: false, stopPropagation: () => { stopped += 1; } }, extra);
    wheel(event());
    assert.equal(stopped, 1);
    wheel(event({ ctrlKey: true }));
    wheel(event({ metaKey: true }));
    assert.equal(stopped, 1);
});

test("hovering a legend group highlights only that group's students", () => {
    const { graph, chart, open } = setup();
    graph.update(payload());
    open();
    assert.equal(chart.options[0].series[0].legendHoverLink, false);
    chart.handlers.highlight.forEach((fn) => fn({ type: "highlight", name: "Group 1" }));
    assert.deepEqual(chart.actions[0], { type: "highlight", seriesIndex: 0, dataIndex: [0, 1, 2] });
    chart.handlers.downplay.forEach((fn) => fn({ type: "downplay", batch: [{ name: "Group 1" }] }));
    assert.equal(chart.actions[1].type, "downplay");
    chart.handlers.highlight.forEach((fn) => fn({ type: "highlight", dataIndex: [0, 1, 2] }));
    assert.equal(chart.actions.length, 2);
});

test("a reading without groups hides the chart and explains why", () => {
    const { graph, nodes } = setup();
    graph.update(payload());
    graph.update(payload(reading({ groups: [] })));
    assert.equal(nodes["[data-similarity-graph-open]"].disabled, true);
    assert.equal(nodes["[data-similarity-graph]"].hidden, true);
    assert.match(nodes["[data-similarity-graph-empty]"].textContent, /No two students reach the threshold/);
    const few = reading({ groups: [] });
    few.parameters.groups_applicable = false;
    graph.update(payload(few));
    assert.match(nodes["[data-similarity-graph-empty]"].textContent, /Fewer than two problems/);
});

test("compact report graph reconstructs evidence links using the current template", () => {
    const { graph, nodes, chart, open } = setup();
    const Matrix = require("../../shared/static/js/noca-similarity-matrix.js");
    // The graph's window is supplied when it is created; use a fresh instance.
    const root = Object.assign(makeElement("div"), { ownerDocument: global.document,
        querySelector: (selector) => nodes[selector] });
    const compact = Graph.create(root, { formatScore: Matrix.formatScore, win: {
        NocaSimilarityMatrix: Matrix, echarts: {}, NocaECharts: {
            tokens: () => TOKENS, create: () => ({ render: (draw) => draw(chart), dispose() {} }),
        },
    } });
    const data = payload();
    data.reading.pair_url_template = "/pair/{problem}/{low}/{high}?threshold=0.8&page=2";
    data.reading.groups.forEach((group) => group.edges.forEach((edge) =>
        edge.evidence.forEach((evidence) => { delete evidence.url; })));
    compact.update(data);
    open();
    chart.handlers.click.forEach((fn) => fn({ dataType: "edge", data: { id: "0" } }));
    assert.match(text(nodes["[data-similarity-graph-detail]"]), /\/pair\/p1\/a\/b\?threshold=0\.8&page=2/);
});
