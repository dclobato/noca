//  NOCA -- Next Online Contest Administrator
//  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
//  This program is distributed in the hope that it will be useful,
//  but WITHOUT ANY WARRANTY; without even the implied warranty of
//  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"use strict";

// The inline "Add test case" row follows the problem's test-case output policy
// (#382): standard rows carry an expected output, interactive rows input only,
// output-checker rows input and a public sample output.

const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");

const { rowMarkup, normalizePolicy } = require(
    path.resolve(__dirname, "..", "..", "shared", "static", "js", "tc-add-row.js"),
);

test("a standard row carries input, expected output, and the sample toggle", () => {
    const html = rowMarkup(3, "tc-add-form", "required");
    assert.match(html, /name="tc_in_3"/);
    assert.match(html, /name="tc_out_3"/);
    assert.match(html, /name="tc_is_sample_3"/);
    assert.match(html, /show input\/output to contestants/);
});

test("an interactive row carries input only and is never a sample", () => {
    const html = rowMarkup(0, "tc-add-form", "ignored");
    assert.match(html, /name="tc_in_0"/);
    assert.doesNotMatch(html, /tc_out_0/);
    assert.doesNotMatch(html, /tc_is_sample_0/);
    assert.match(html, /never shown to contestants/);
});

test("an output-checker row includes an output for the public sample", () => {
    const html = rowMarkup(1, "tc-add-form", "optional");
    assert.match(html, /name="tc_in_1"/);
    assert.match(html, /name="tc_out_1"/);
    assert.match(html, /Sample output/);
    assert.match(html, /name="tc_is_sample_1"/);
    assert.match(html, /show input\/output to contestants/);
});

test("a missing or unknown policy keeps the standard row", () => {
    assert.equal(normalizePolicy(undefined), "required");
    assert.equal(normalizePolicy("checker"), "required");
    assert.match(rowMarkup(0, "f", undefined), /name="tc_out_0"/);
});
