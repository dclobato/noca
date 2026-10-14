//  NOCA -- Next Online Contest Administrator
//  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
//  This program is distributed in the hope that it will be useful,
//  but WITHOUT ANY WARRANTY; without even the implied warranty of
//  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const { installDom, loadScript } = require("./_dom_stub.js");

const people = [
    { user_id: "a", name: "Ana <b>" },
    { user_id: "b", name: "Bia" },
    { user_id: "c", name: "Caio" },
];

function setup() {
    installDom([]);
    return loadScript("shared/static/js/noca-similarity-matrix.js");
}

function find(node, pred, acc = []) {
    if (pred(node)) acc.push(node);
    node.children.forEach((c) => find(c, pred, acc));
    return acc;
}

const tdsOf = (table) => find(table, (n) => n.tag === "td");

test("bucket keeps zero neutral and caps at the maximum", () => {
    const M = setup();
    assert.equal(M.bucket(0), 0);
    assert.equal(M.bucket(-1), 0);
    assert.equal(M.bucket(1), 5);
    assert.equal(M.bucket(0.01), 1);
    assert.equal(M.bucket(7), 5);
});

test("problem matrix separates no comparison, zero and compared cells", () => {
    const M = setup();
    const table = M.buildProblemMatrix(global.document, {
        participants: people,
        medianScore: 0.5,
        caption: "caption",
        cells: [
            { low: "a", high: "b", state: "compared", score: 0.0, intensity: 0, url: "/pair/a/b" },
            { low: "a", high: "c", state: "no_comparison", score: null, intensity: 0, url: null },
        ],
    });
    const tds = tdsOf(table);
    assert.equal(tds.length, 9);
    assert.match(tds[0].className, /--diagonal/);
    const links = find(table, (n) => n.tag === "a");
    // only the lower triangle is drawn: one link per pair, empty cells above the diagonal
    assert.equal(links.length, 1);
    assert.equal(links[0].getAttribute("href"), "/pair/a/b");
    assert.equal(links[0].textContent, "0.00");
    assert.match(tds[1].className, /--empty/);
    assert.match(tds[2].className, /--empty/);
    assert.match(tds[5].className, /--empty/);
    assert.match(tds[6].className, /--none/);
    assert.equal(find(tds[6], (n) => n.textContent === "n/c").length, 1);
    // a pair absent from the payload is "no comparison", never zero
    assert.match(tds[7].className, /--none/);
});

test("names are inserted as text, never as markup", () => {
    const M = setup();
    const table = M.buildProblemMatrix(global.document, { participants: people, cells: [], caption: "c" });
    const heads = find(table, (n) => n.tag === "th" && n.getAttribute("title") === "Ana <b>");
    assert.ok(heads.length >= 1);
    assert.equal(heads[0].getAttribute("aria-label"), "Ana <b>");
});

test("aggregate distinguishes zero count from no comparison and never links a pair", () => {
    const M = setup();
    const table = M.buildAggregateMatrix(global.document, {
        participants: people,
        selectedCount: 4,
        caption: "agg",
        aggregate: [
            { low: "a", high: "b", state: "compared", count: 0, compared_problems: 3, matched_problems: [] },
            { low: "a", high: "c", state: "no_comparison", count: null, compared_problems: 0, matched_problems: [] },
        ],
    });
    const tds = tdsOf(table);
    assert.equal(find(table, (n) => n.tag === "a").length, 0);
    assert.equal(find(tds[3], (n) => n.textContent === "0/3").length, 1);
    assert.match(tds[6].className, /--none/);
});

test("scaleNote explains median 1.0 and absent median", () => {
    const M = setup();
    assert.match(M.scaleNote("no_contrast", 1), /Median 1\.0: no relative contrast/);
    assert.match(M.scaleNote("no_data", null), /median is unavailable/);
    assert.match(M.scaleNote("contrast", 0.5), /0\.50/);
});
