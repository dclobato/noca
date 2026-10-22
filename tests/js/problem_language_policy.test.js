//  NOCA -- Next Online Contest Administrator
//  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
//  This program is distributed in the hope that it will be useful,
//  but WITHOUT ANY WARRANTY; without even the implied warranty of
//  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");

const { initLanguagePolicy } = require(
    path.resolve(__dirname, "..", "..", "arena", "static", "js", "problem-language-policy.js"),
);

function element(extra) {
    const listeners = {};
    return Object.assign(
        {
            hidden: false,
            disabled: false,
            textContent: "",
            dataset: {},
            listeners,
            addEventListener(type, fn) {
                (listeners[type] = listeners[type] || []).push(fn);
            },
            fire(type) {
                (listeners[type] || []).forEach((fn) => fn());
            },
        },
        extra,
    );
}

function setup({ checked = true, selected = 0, withModal = true } = {}) {
    const options = [
        { value: "python3", text: "Python 3", dataset: { setAllowed: "1" } },
        { value: "java", text: "Java", dataset: { setAllowed: "0" } },
    ];
    const select = element({ options, selectedIndex: selected });
    const optin = element({ checked, dataset: { problemSetName: "Lista 1" } });
    const submit = element();
    const message = element({ hidden: true });
    const modal = element();
    const byId = {
        "problem-set-optin": optin,
        "language-select": select,
        "submit-btn": submit,
        "language-policy-message": message,
    };
    if (withModal) {
        byId["language-change-confirm-modal"] = modal;
    }
    const doc = { getElementById: (id) => byId[id] || null };
    return { doc, select, optin, submit, message, modal };
}

test("an allowed language with the box ticked keeps Submit enabled", () => {
    const { doc, submit, message } = setup({ selected: 0 });
    initLanguagePolicy(doc);
    assert.equal(submit.disabled, false);
    assert.equal(message.hidden, true);
});

test("a disallowed language with the box ticked explains and disables Submit", () => {
    const { doc, submit, message } = setup({ selected: 1 });
    initLanguagePolicy(doc);
    assert.equal(submit.disabled, true);
    assert.equal(message.hidden, false);
    assert.match(message.textContent, /not allowed in problem set Lista 1/);
});

test("unticking the box or choosing an allowed language clears the block", () => {
    const { doc, select, optin, submit, message } = setup({ selected: 1 });
    initLanguagePolicy(doc);
    optin.checked = false;
    optin.fire("change");
    assert.equal(submit.disabled, false);
    assert.equal(message.hidden, true);

    optin.checked = true;
    optin.fire("change");
    assert.equal(submit.disabled, true);
    select.selectedIndex = 0;
    select.fire("change");
    assert.equal(submit.disabled, false);
});

test("the guard never changes the selected language", () => {
    const { doc, select, optin } = setup({ selected: 1 });
    initLanguagePolicy(doc);
    optin.checked = false;
    optin.fire("change");
    optin.checked = true;
    optin.fire("change");
    assert.equal(select.selectedIndex, 1);
});

test("a programmatic revert from the language-change modal is re-evaluated", () => {
    const { doc, select, modal, submit } = setup({ selected: 0 });
    initLanguagePolicy(doc);
    select.selectedIndex = 1; // reverted without a change event
    modal.fire("hidden.bs.modal");
    assert.equal(submit.disabled, true);
});

test("without the opt-in box (free practice or mandatory tie) the guard is inert", () => {
    const { doc } = setup();
    const getById = doc.getElementById;
    doc.getElementById = (id) => (id === "problem-set-optin" ? null : getById(id));
    assert.equal(initLanguagePolicy(doc), null);
});
