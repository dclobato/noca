//  NOCA -- Next Online Contest Administrator
//  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
//  This program is distributed in the hope that it will be useful,
//  but WITHOUT ANY WARRANTY; without even the implied warranty of
//  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const Graph = require("../../arena/static/js/arena-similarity-graph.js");
const Help = require("../../arena/static/js/arena-help-similarity-graph.js");

const TOKENS = { palette: ["#1", "#2"], emptyText: "#999", ink: "#000", label: "#555", sliceBorder: "#fff" };

// The chain example of the guide: A-B-C in one group, D outside.
const CHAIN = {
    participants: ["A", "B", "C", "D"].map((id) => ({ user_id: id, name: "Student " + id })),
    groups: [{ members: ["A", "B", "C"], edges: [
        { low: "A", high: "B", count: 2, evidence: [] },
        { low: "B", high: "C", count: 2, evidence: [] },
    ] }],
};

function fakeDoc() {
    return { documentElement: { getAttribute: () => null } };
}

test("the sample is a read-only force graph of the chain, without an A-C line", () => {
    const option = Help.sampleOption(Graph, CHAIN, TOKENS, false);
    const series = option.series[0];
    assert.equal(series.type, "graph");
    assert.equal(series.layout, "force");
    assert.equal(series.roam, false);
    assert.equal(series.draggable, false);
    assert.deepEqual(series.links.map((l) => l.source + l.target).sort(), ["AB", "BC"]);
    assert.deepEqual(series.data.map((n) => n.label.formatter), ["A", "B", "C", "D"]);
    assert.ok(series.data.every((n) => n.label.show));
});

test("render draws through the managed chart and does nothing without ECharts", () => {
    const options = [];
    const win = {
        ArenaSimilarityGraph: Graph,
        echarts: {},
        NocaECharts: {
            tokens: () => TOKENS,
            create: () => ({ render(fn) { fn({ setOption: (o) => options.push(o) }); } }),
        },
    };
    const holder = { ownerDocument: fakeDoc() };
    assert.ok(Help.render(holder, CHAIN, win));
    assert.equal(options.length, 1);
    assert.equal(Help.render(holder, CHAIN, { ArenaSimilarityGraph: Graph }), null);
});
