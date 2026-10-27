/*
 * NOCA -- Next Online Contest Administrator
 * Copyright (c) 2026 The NOCA Authors (see AUTHORS)
 * This program is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
 */

"use strict";

// Integration tests for "Upload file" in the real problem-code-editor.js: the
// script runs in a vm sandbox against stand-ins for Ace, Bootstrap's modal and
// the handful of elements it looks up, so what is asserted is the editor
// wiring itself -- replacement confirmation, automatic language changes, and
// the hidden textarea the plain-POST form submits.

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "..", "..");
const EDITOR_SRC = fs.readFileSync(path.join(ROOT, "arena/static/js/problem-code-editor.js"), "utf8");
const UPLOAD_SRC = fs.readFileSync(path.join(ROOT, "arena/static/js/problem-code-upload.js"), "utf8");

const LANGUAGES = [
  { value: "cpp17", text: "C++17", aceMode: "c_cpp", stub: "// cpp stub\n", sourceFilename: "main.cpp" },
  { value: "cpp20", text: "C++20", aceMode: "c_cpp", stub: "// cpp stub\n", sourceFilename: "main.cpp" },
  { value: "py311", text: "Python 3.11", aceMode: "python", stub: "# py stub\n", sourceFilename: "main.py" },
];

class FakeEvent {
  constructor(type, init) {
    this.type = type;
    this.bubbles = Boolean(init && init.bubbles);
  }
}

function makeElement(id) {
  const listeners = {};
  return {
    id,
    hidden: false,
    textContent: "",
    value: "",
    dataset: {},
    addEventListener(type, fn) {
      (listeners[type] = listeners[type] || []).push(fn);
    },
    dispatchEvent(event) {
      event.target = this;
      (listeners[event.type] || []).forEach((fn) => fn(event));
      return true;
    },
  };
}

function makeSelect(selected) {
  const select = makeElement("language-select");
  select.options = LANGUAGES.map((lang) => ({
    value: lang.value,
    text: lang.text,
    dataset: { aceMode: lang.aceMode, stub: lang.stub, sourceFilename: lang.sourceFilename },
  }));
  select.selectedIndex = LANGUAGES.findIndex((lang) => lang.value === selected);
  Object.defineProperty(select, "value", {
    get() {
      return select.options[select.selectedIndex].value;
    },
    set(value) {
      select.selectedIndex = select.options.findIndex((option) => option.value === value);
    },
  });
  return select;
}

function makeAce() {
  const state = { value: "", mode: "", changeListeners: [] };
  const editor = {
    setOptions() {},
    setTheme() {},
    focus() {},
    resize() {},
    getValue: () => state.value,
    getCursorPosition: () => ({ row: 0, column: 0 }),
    selection: { on() {} },
    session: {
      // Like Ace, a programmatic setValue fires the session's change event.
      setValue(value) {
        state.value = value;
        state.changeListeners.forEach((fn) => fn());
      },
      setMode(mode) {
        state.mode = mode;
      },
      getLength: () => state.value.split("\n").length,
      on(type, fn) {
        if (type === "change") state.changeListeners.push(fn);
      },
    },
  };
  return {
    state,
    ace: { config: { set() {} }, edit: () => editor },
    type(text) {
      editor.session.setValue(text);
    },
  };
}

function makeBootstrap() {
  return {
    Modal: {
      getOrCreateInstance(el) {
        if (!el.modal) {
          el.modal = {
            shown: false,
            show() {
              this.shown = true;
            },
            hide() {
              this.shown = false;
              el.dispatchEvent(new FakeEvent("hidden.bs.modal"));
            },
          };
        }
        return el.modal;
      },
    },
  };
}

function setup({ selected = "cpp17", prefill = "" } = {}) {
  const ids = [
    "code-editor",
    "code-area",
    "code-editor-status",
    "language-change-confirm-modal",
    "language-change-target",
    "language-change-confirm-btn",
    "code-file-input",
    "code-file-message",
    "code-file-confirm-modal",
    "code-file-confirm-name",
    "code-file-confirm-btn",
  ];
  const byId = Object.fromEntries(ids.map((id) => [id, makeElement(id)]));
  byId["language-select"] = makeSelect(selected);
  byId["code-area"].value = prefill;
  byId["code-file-message"].hidden = true;
  const ready = [];
  const document = {
    documentElement: { getAttribute: () => null },
    getElementById: (id) => byId[id] || null,
    addEventListener(type, fn) {
      if (type === "DOMContentLoaded") ready.push(fn);
    },
  };
  const aceStub = makeAce();
  const sandbox = {
    document,
    ace: aceStub.ace,
    bootstrap: makeBootstrap(),
    Event: FakeEvent,
    MutationObserver: class {
      observe() {}
    },
    TextEncoder,
    TextDecoder,
    Uint8Array,
    Promise,
  };
  sandbox.window = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(UPLOAD_SRC, sandbox);
  vm.runInContext(EDITOR_SRC, sandbox);
  ready.forEach((fn) => fn());

  // Any other listener on the select, standing in for problem-language-policy.js.
  const policyEvents = [];
  byId["language-select"].addEventListener("change", () => policyEvents.push(byId["language-select"].value));

  return {
    el: byId,
    editor: aceStub,
    policyEvents,
    async choose(name, content) {
      const bytes = typeof content === "string" ? new TextEncoder().encode(content) : content;
      const input = byId["code-file-input"];
      input.files = [{ name, size: bytes.length, arrayBuffer: () => Promise.resolve(bytes.buffer) }];
      input.value = "C:\\fakepath\\" + name;
      input.dispatchEvent(new FakeEvent("change"));
      // Let the file's arrayBuffer() promise settle.
      await new Promise((resolve) => setImmediate(resolve));
    },
  };
}

test("a file replaces a stub-only editor at once and syncs the submitted textarea", async () => {
  const page = setup({ selected: "cpp17" });
  assert.equal(page.editor.state.value, "// cpp stub\n");

  await page.choose("sol.cpp", "int main() {}\n");

  assert.equal(page.editor.state.value, "int main() {}\n");
  assert.equal(page.el["code-area"].value, "int main() {}\n", "the textarea the form posts follows the editor");
  assert.equal(page.el["code-file-confirm-modal"].modal.shown, false, "nothing to lose, so no confirmation");
  assert.equal(page.el["code-file-input"].value, "", "cleared so the same file can be chosen again");
});

test("a file over written code asks first and replaces it on confirm", async () => {
  const page = setup({ selected: "cpp17" });
  page.editor.type("my own work\n");

  await page.choose("sol.cpp", "from file\n");

  const modal = page.el["code-file-confirm-modal"].modal;
  assert.ok(modal && modal.shown, "the replacement is confirmed first");
  assert.equal(page.el["code-file-confirm-name"].textContent, "sol.cpp");
  assert.equal(page.editor.state.value, "my own work\n", "nothing changes before the confirmation");

  page.el["code-file-confirm-btn"].dispatchEvent(new FakeEvent("click"));

  assert.equal(modal.shown, false);
  assert.equal(page.editor.state.value, "from file\n");
  assert.equal(page.el["code-area"].value, "from file\n");
});

test("cancelling the confirmation keeps the code and forgets the file", async () => {
  const page = setup({ selected: "cpp17" });
  page.editor.type("my own work\n");

  await page.choose("sol.py", "print(1)\n");
  page.el["code-file-confirm-modal"].modal.hide();
  // A stale confirm click after the cancel must not resurrect the file.
  page.el["code-file-confirm-btn"].dispatchEvent(new FakeEvent("click"));

  assert.equal(page.editor.state.value, "my own work\n");
  assert.equal(page.el["code-area"].value, "my own work\n");
  assert.equal(page.el["language-select"].value, "cpp17", "a cancelled file changes no language either");
});

test("a file switches to the language its extension implies, without the new stub", async () => {
  const page = setup({ selected: "cpp17" });

  await page.choose("sol.py", "print(1)\n");

  assert.equal(page.el["language-select"].value, "py311");
  assert.equal(page.editor.state.mode, "ace/mode/python");
  assert.equal(page.editor.state.value, "print(1)\n", "the file, not the Python stub");
  assert.equal(page.el["code-area"].value, "print(1)\n");
  assert.deepEqual(page.policyEvents, ["py311"], "other select listeners still hear the change");
  assert.equal(page.el["language-change-confirm-modal"].modal.shown, false, "no language-change prompt");

  // The loaded code is now real work: changing language by hand must ask.
  page.el["language-select"].value = "cpp17";
  page.el["language-select"].dispatchEvent(new FakeEvent("change"));
  assert.ok(page.el["language-change-confirm-modal"].modal.shown);
  assert.equal(page.editor.state.value, "print(1)\n");
});

test("a confirmed file over written code switches language without a second prompt", async () => {
  const page = setup({ selected: "cpp17" });
  page.editor.type("my own work\n");

  await page.choose("sol.py", "print(1)\n");
  page.el["code-file-confirm-btn"].dispatchEvent(new FakeEvent("click"));

  // The switch the file causes must not be treated as the author's own: that
  // would raise the language-change prompt over the loaded code, and
  // dismissing it would revert the language under the file.
  assert.equal(page.el["language-change-confirm-modal"].modal.shown, false);
  assert.equal(page.el["language-select"].value, "py311");
  assert.equal(page.editor.state.mode, "ace/mode/python");
  assert.equal(page.editor.state.value, "print(1)\n");
  assert.equal(page.el["code-area"].value, "print(1)\n");
});

test("a language that already fits the file is kept", async () => {
  const page = setup({ selected: "cpp20" });

  await page.choose("sol.cpp", "int main() {}\n");

  assert.equal(page.el["language-select"].value, "cpp20");
  assert.deepEqual(page.policyEvents, [], "no change event when the language stays");
});

test("a refused file shows why and leaves the editor alone", async () => {
  const page = setup({ selected: "cpp17" });
  page.editor.type("my own work\n");

  await page.choose("archive.zip", new Uint8Array([0x50, 0x4b, 0x00, 0x03]));

  assert.equal(page.el["code-file-message"].hidden, false);
  assert.match(page.el["code-file-message"].textContent, /not a text source file/);
  assert.equal(page.editor.state.value, "my own work\n");
  assert.equal(page.el["code-file-confirm-modal"].modal.shown, false);

  // The next good file clears the message.
  await page.choose("sol.cpp", "ok\n");
  assert.equal(page.el["code-file-message"].hidden, true);
});
