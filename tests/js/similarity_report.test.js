//  NOCA -- Next Online Contest Administrator
//  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
//  This program is distributed in the hope that it will be useful,
//  but WITHOUT ANY WARRANTY; without even the implied warranty of
//  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const { installDom, loadScript, makeElement } = require("./_dom_stub.js");

const SELECTORS = [
    "[data-similarity-controls]",
    "[data-similarity-threshold]",
    "[data-similarity-n]",
    "[data-similarity-n-auto]",
    "[data-similarity-n-help]",
    "[data-similarity-error]",
    "[data-similarity-error-text]",
    "[data-similarity-retry]",
    "[data-similarity-views]",
    "[data-similarity-groups]",
    "[data-similarity-aggregate]",
    "[data-similarity-problems]",
];

function payload(overrides) {
    return Object.assign({
        problems: [{ problem_id: "p1", available: true, arena_number: 1, title: "One" }],
        reading: {
            pair_url_template: "/pair/{problem}/{low}/{high}?threshold=0.9",
            parameters: { problems: ["p1"], threshold: 0.9, n_mode: "auto", n_requested: null, n: 2,
                groups_applicable: true, query: { problems: "p1", threshold: "0.9", n: "auto" } },
            participants: [{ user_id: "a", name: "Ana" }, { user_id: "b", name: "Bia" }],
            aggregate: [], groups: [], problem_readings: [],
        },
    }, overrides || {});
}

function setup(extraWin) {
    const dom = installDom([]);
    const nodes = {};
    SELECTORS.forEach((sel) => { nodes[sel] = makeElement("div"); });
    nodes["[data-similarity-threshold]"].value = "0.9";
    nodes["[data-similarity-n]"].value = "2";
    nodes["[data-similarity-n-auto]"].checked = true;
    nodes["[data-similarity-error]"].hidden = true;
    const root = Object.assign(makeElement("div"), {
        dataset: { avatarUrl: "/user/__USER__/avatar?v=__avatar_revision__", avatarRevisions: '{"a":7}',studentUrl: "/student/__USER__?page=2", dataUrl: "/data", navQuery: "page=2&back_search=a%26b", pagePath: "/report" },
        ownerDocument: global.document,
        querySelector: (sel) => nodes[sel],
        querySelectorAll: () => [],
    });
    const calls = [];
    const pending = [];
    const history = { pushes: [], replaces: [],
        pushState: (s, t, u) => history.pushes.push(u), replaceState: (s, t, u) => history.replaces.push(u) };
    const win = {
        history, location: { search: "" }, addEventListener: () => {},
        AbortController: class { constructor() { this.signal = {}; } abort() { this.aborted = true; } },
        fetch: (url) => new Promise((resolve) => { calls.push(url); pending.push(resolve); }),
    };
    Object.assign(win, extraWin || {});
    win.NocaSimilarityMatrix = loadScript("shared/static/js/noca-similarity-matrix.js");
    const Report = loadScript("arena/static/js/arena-similarity-report.js");
    const controller = Report.create(root, win);
    return { dom, nodes, win, calls, pending, history, controller, Report };
}

function ok(body) {
    return { ok: true, status: 200, redirected: false, headers: { get: () => "application/json" }, json: () => Promise.resolve(body) };
}

function fail(status, body) {
    return { ok: false, status, redirected: false, headers: { get: () => "application/json" }, json: () => Promise.resolve(body) };
}

function textOf(node) {
    let out = String(node.textContent || "");
    Object.values(node.attributes || {}).forEach((v) => { out += " " + v; });
    (node.children || []).forEach((child) => { out += " " + textOf(child); });
    return out;
}

const tick = () => new Promise((resolve) => setImmediate(resolve));

test("query keeps empty selection and auto/manual N", () => {
    const { Report } = setup();
    assert.equal(Report.readingQuery({ problems: [], threshold: "0.8", nAuto: true, n: "" }).toString(),
        "problems=&threshold=0.8&n=auto");
    assert.equal(Report.readingQuery({ problems: ["a", "b"], threshold: "0.9", nAuto: false, n: "3" }).toString(),
        "problems=a%2Cb&threshold=0.9&n=3");
});

test("navigation query with & and unicode survives the round trip", () => {
    const { Report } = setup();
    const params = Report.fullQuery({ problems: "", threshold: "0.9", n: "auto" }, "back_search=a%26b%20%C3%A9");
    assert.equal(params.get("problems"), "");
    assert.equal(params.get("back_search"), "a&b é");
});

test("only the answer of the newest request is applied", async () => {
    const { controller, pending, history, nodes } = setup();
    const first = controller.request(new URLSearchParams("problems=p1&threshold=0.5&n=auto"), "push");
    const second = controller.request(new URLSearchParams("problems=p1&threshold=0.8&n=auto"), "push");
    const newest = payload();
    newest.reading.parameters.threshold = 0.8;
    newest.reading.parameters.query = { problems: "p1", threshold: "0.8", n: "auto" };
    const older = payload();
    older.reading.parameters.threshold = 0.5;
    older.reading.parameters.query = { problems: "p1", threshold: "0.5", n: "auto" };
    pending[1](ok(newest));
    await second;
    pending[0](ok(older));
    await first;
    await tick();
    assert.equal(history.pushes.length, 1);
    assert.match(history.pushes[0], /threshold=0\.8/);
    assert.match(history.pushes[0], /back_search=a%26b/);
    assert.equal(nodes["[data-similarity-threshold]"].value, "0.8");
});

test("requests carry the navigation parameters", async () => {
    const { controller, calls, pending } = setup();
    const done = controller.request(new URLSearchParams("problems=&threshold=0.9&n=auto"), "push");
    assert.match(calls[0], /^\/data\?/);
    assert.match(calls[0], /problems=&/);
    assert.match(calls[0], /page=2/);
    pending[0](ok(payload()));
    await done;
});

test("422 keeps the old view but marks it stale with a recoverable message", async () => {
    const { controller, pending, nodes } = setup();
    const done = controller.request(new URLSearchParams("threshold=2"), "push");
    pending[0](fail(422, { detail: { error: "invalid_threshold", message: "threshold must be between 0 and 1" } }));
    await done;
    assert.equal(nodes["[data-similarity-error]"].hidden, false);
    assert.match(nodes["[data-similarity-error-text]"].textContent, /threshold must be between/);
    assert.equal(nodes["[data-similarity-views]"].getAttribute("data-stale"), "true");
});

test("429 is recoverable and 404 clears the evidence", async () => {
    const t = setup();
    let done = t.controller.request(new URLSearchParams("n=auto"), "push");
    t.pending[0](fail(429, {}));
    await done;
    assert.match(t.nodes["[data-similarity-error-text]"].textContent, /Too many requests/);
    assert.equal(t.nodes["[data-similarity-views]"].getAttribute("data-stale"), "true");

    done = t.controller.request(new URLSearchParams("n=auto"), "push");
    t.pending[1](fail(404, {}));
    await done;
    assert.match(t.nodes["[data-similarity-error-text]"].textContent, /no longer available/);
    assert.equal(t.nodes["[data-similarity-views]"].getAttribute("data-stale"), "false");
    assert.equal(t.nodes["[data-similarity-views]"].textContent, "");
});

test("a redirect to login is not rendered as a reading", async () => {
    const { controller, pending, nodes, history } = setup();
    const done = controller.request(new URLSearchParams("n=auto"), "push");
    pending[0]({ ok: true, status: 200, redirected: true, headers: { get: () => "text/html" }, json: () => Promise.reject(new Error("html")) });
    await done;
    assert.match(nodes["[data-similarity-error-text]"].textContent, /session has ended/);
    assert.equal(history.pushes.length, 0);
});

test("fewer than two problems disables N and says no group is formed", () => {
    const { controller, nodes } = setup();
    const data = payload();
    data.reading.parameters.groups_applicable = false;
    data.reading.parameters.n = null;
    data.reading.parameters.n_mode = "auto";
    controller.render(data);
    assert.equal(nodes["[data-similarity-n]"].disabled, true);
    assert.equal(nodes["[data-similarity-n]"].value, "");
    assert.match(nodes["[data-similarity-n-help]"].textContent, /no group is formed/);
});

test("manual N shows the effective normalised value", () => {
    const { controller, nodes } = setup();
    const data = payload();
    data.reading.parameters.n_mode = "manual";
    data.reading.parameters.n_requested = 9;
    data.reading.parameters.n = 4;
    controller.render(data);
    assert.equal(nodes["[data-similarity-n-auto]"].checked, false);
    assert.equal(nodes["[data-similarity-n]"].value, "4");
    assert.equal(nodes["[data-similarity-n]"].disabled, false);
});

test("chained groups are described without claiming everyone is alike", () => {
    const { controller, nodes } = setup();
    const data = payload();
    data.reading.participants.push({ user_id: "c", name: "Caio" });
    data.reading.groups = [{ members: ["a", "b", "c"], edges: [
        { low: "a", high: "b", count: 2, evidence: [{ problem_id: "p1", score: 1, earlier: "low" }] },
        { low: "b", high: "c", count: 2, evidence: [{ problem_id: "p1", score: 0.95, earlier: "simultaneous" }] },
    ] }];
    controller.render(data);
    const holder = nodes["[data-similarity-groups]"];
    const text = textOf(holder);
    assert.match(text, /not every two students in this group are similar/);
    assert.match(text, /\/user\/a\/avatar\?v=7/);
    assert.match(text, /\/user\/b\/avatar\?v=0/);
    assert.match(text, /\/student\/b\?page=2/);
    assert.match(text, /Ana registered first/);
    assert.match(text, /\/pair\/p1\/a\/b\?threshold=0\.9/);
    assert.match(text, /same registration time/);
});

test("a purged problem has no matrix and a median of 1.0 says no contrast", () => {
    const { controller, nodes } = setup();
    const data = payload();
    data.problems.push({ problem_id: "p2", available: false, arena_number: 2, title: "Gone" });
    data.reading.problem_readings = [{ problem_id: "p1", selected: true, median_score: 1, typical_size_bytes: 120,
        scale_state: "no_contrast", cells: [] }];
    controller.render(data);
    const text = textOf(nodes["[data-similarity-problems]"]);
    assert.match(text, /purged/);
    assert.match(text, /Median 1\.0: no relative contrast/);
    assert.match(text, /120 bytes \(UTF-8\)/);
});

test("the graph follows every successful refresh and is disposed when the report is gone", async () => {
    const updates = [];
    let disposed = 0;
    const stub = { create: () => ({ update: (data) => updates.push(data), dispose: () => { disposed += 1; } }) };
    const { controller, pending } = setup({ ArenaSimilarityGraph: stub });
    controller.render(payload(), true);
    assert.equal(updates.length, 1);
    controller.request(new URLSearchParams("problems=p1&threshold=0.8&n=2"), "push");
    pending.shift()(ok(payload()));
    await tick();
    await tick();
    assert.equal(updates.length, 2);
    controller.request(new URLSearchParams("problems=p1"), "push");
    pending.shift()(fail(422, { detail: { message: "bad" } }));
    await tick();
    await tick();
    assert.equal(updates.length, 2);
    assert.equal(disposed, 0);
    controller.request(new URLSearchParams("problems=p1"), "push");
    pending.shift()(fail(404, {}));
    await tick();
    await tick();
    assert.equal(disposed, 1);
});

test("the linked pairs of each group are folded by default", () => {
    const { controller, nodes } = setup();
    const data = payload();
    data.reading.groups = [{ members: ["a", "b"], edges: [
        { low: "a", high: "b", count: 1, evidence: [{ problem_id: "p1", score: 1, earlier: "low" }] },
    ] }];
    controller.render(data);
    const section = nodes["[data-similarity-groups]"].children[0];
    const details = section.children.find((child) => child.tag === "details");
    assert.ok(details, "pairs are wrapped in details");
    assert.equal(details.attributes.open, undefined);
    assert.match(textOf(details.children[0]), /Linked pairs \(1\)/);
});
