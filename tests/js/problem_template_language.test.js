//  NOCA -- Next Online Contest Administrator
//  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
//  This program is distributed in the hope that it will be useful,
//  but WITHOUT ANY WARRANTY; without even the implied warranty of
//  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"use strict";

// Contract of shared/static/js/problem-template-language.js: a language change
// swaps each field to the chosen starter only while it still holds a starter.

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const SCRIPT = fs.readFileSync(
    path.resolve(__dirname, "..", "..", "shared", "static", "js", "problem-template-language.js"),
    "utf8",
);

const STARTERS = {
    statement: { en: "Statement EN\n", pt: "Enunciado PT\n", es: "Enunciado ES\n" },
    editorial: { en: "Editorial EN\n", pt: "Editorial PT\n", es: "Editorial ES\n" },
};

function setup({ statement = STARTERS.statement.en, editorial = STARTERS.editorial.en, source = "lang" } = {}) {
    const listeners = {};
    const select = {
        value: "",
        addEventListener(type, fn) {
            listeners[type] = fn;
        },
    };
    const blob = {
        textContent: JSON.stringify(STARTERS),
        getAttribute(name) {
            return { "data-template-language-source": source, "data-default-template-language": "en" }[name];
        },
    };
    // The textareas hold what the form submits; each fake editor shows its own
    // copy and, like EasyMDE's `forceSync`, writes it back to the textarea.
    const textareas = {
        "stmt-md-editor": { value: statement },
        "editorial-md-editor": { value: editorial },
    };
    const shown = { "stmt-md-editor": statement, "editorial-md-editor": editorial };
    let ready = null;
    const context = {
        JSON,
        Object,
        Event: function Event() {},
        document: {
            getElementById(id) {
                return { "problem-template-sources": blob, [source]: select, ...textareas }[id] || null;
            },
            addEventListener(type, fn) {
                if (type === "DOMContentLoaded") ready = fn;
            },
        },
        window: {
            NocaStatementEditor: {
                get(id) {
                    return {
                        value: () => shown[id],
                        setValue: (text) => {
                            shown[id] = text;
                            textareas[id].value = text;
                        },
                    };
                },
            },
        },
    };
    vm.runInNewContext(SCRIPT, context);
    ready();
    const values = new Proxy({}, { get: (_target, id) => textareas[id].value });
    return {
        values,
        shown,
        textareas,
        choose(language) {
            select.value = language;
            listeners.change();
        },
    };
}

test("a language change swaps both untouched starters", () => {
    const page = setup();
    page.choose("pt");
    assert.equal(page.values["stmt-md-editor"], STARTERS.statement.pt);
    assert.equal(page.values["editorial-md-editor"], STARTERS.editorial.pt);
});

test("an edited field is never replaced, the other one still is", () => {
    const page = setup({ statement: "My own words." });
    page.choose("es");
    assert.equal(page.values["stmt-md-editor"], "My own words.");
    assert.equal(page.values["editorial-md-editor"], STARTERS.editorial.es);
});

test("CRLF and surrounding whitespace still count as the starter", () => {
    const page = setup({ statement: "  Enunciado PT\r\n\r\n" });
    page.choose("en");
    assert.equal(page.values["stmt-md-editor"], STARTERS.statement.en);
});

test("the empty choice (Detect automatically) means the default language", () => {
    const page = setup({ statement: STARTERS.statement.es });
    page.choose("");
    assert.equal(page.values["stmt-md-editor"], STARTERS.statement.en);
});

test("an empty field is left alone", () => {
    const page = setup({ editorial: "" });
    page.choose("pt");
    assert.equal(page.values["editorial-md-editor"], "");
});

test("a draft restored into the textarea is never overwritten by the stale editor", () => {
    // noca-form-draft.js writes the textareas, fires `change` on the language
    // select on its way, and refreshes the editors only at the end.
    const page = setup();
    page.textareas["stmt-md-editor"].value = "Restored statement.";
    page.choose("pt");
    assert.equal(page.values["stmt-md-editor"], "Restored statement.");
    assert.equal(page.values["editorial-md-editor"], STARTERS.editorial.pt);
});

test("a page without the starters blob does nothing", () => {
    let ready = null;
    vm.runInNewContext(SCRIPT, {
        document: {
            getElementById: () => null,
            addEventListener: (type, fn) => {
                ready = fn;
            },
        },
        window: {},
    });
    assert.doesNotThrow(() => ready());
});
