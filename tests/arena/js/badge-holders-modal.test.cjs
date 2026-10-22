//  NOCA -- Next Online Contest Administrator
//  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
//  This program is distributed in the hope that it will be useful,
//  but WITHOUT ANY WARRANTY; without even the implied warranty of
//  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

// Contract test for `arena-badge-holders.js`, the profile badge holders modal.
//
// The server decides who may appear; the script must only render what it is
// given, without innerHTML, and must never let a slow response for one badge
// overwrite the modal after another badge was opened. The script is a classic
// IIFE, so it is evaluated in a `vm` context holding a DOM stand-in.

"use strict";

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const SCRIPT = path.join(__dirname, "..", "..", "..", "arena", "static", "js", "arena-badge-holders.js");

function makeEl(tag) {
  const el = {
    tagName: tag,
    dataset: {},
    hidden: false,
    textContent: "",
    children: [],
    attributes: {},
    appendChild(child) {
      this.children.push(child);
      return child;
    },
    replaceChildren(...nodes) {
      this.children = nodes;
    },
    removeAttribute(name) {
      delete this.attributes[name];
      if (name === "src") delete this.src;
    },
    querySelector() {
      return null;
    },
  };
  Object.defineProperty(el, "innerHTML", {
    set() {
      throw new Error("innerHTML must not be used");
    },
  });
  return el;
}

function setup() {
  const parts = {
    "[data-badge-title]": makeEl("h2"),
    "[data-badge-image]": makeEl("img"),
    "[data-badge-description]": makeEl("p"),
    "[data-badge-share]": makeEl("p"),
    "[data-badge-status]": makeEl("p"),
    "[data-badge-holders-section]": makeEl("section"),
    "[data-badge-holders]": makeEl("ul"),
  };
  const listeners = {};
  const modal = makeEl("div");
  modal.querySelector = (selector) => parts[selector];
  modal.addEventListener = (type, fn) => {
    listeners[type] = fn;
  };
  const pending = [];
  const context = {
    document: {
      getElementById: (id) => (id === "arena-badge-holders-modal" ? modal : null),
      createElement: makeEl,
    },
    fetch: (url) =>
      new Promise((resolve) => {
        pending.push({ url, resolve });
      }),
  };
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(SCRIPT, "utf8"), context);

  function open(key) {
    const label = makeEl("span");
    label.textContent = ` ${key} label `;
    const trigger = makeEl("button");
    trigger.dataset.badgeHoldersUrl = `/badges/${key}/holders.json`;
    trigger.querySelector = () => label;
    listeners["show.bs.modal"]({ relatedTarget: trigger });
  }
  return { parts, pending, open };
}

function jsonResponse(body, extra = {}) {
  return { ok: true, status: 200, redirected: false, json: async () => body, ...extra };
}

function payload(label, holders, share = "40.0%") {
  return {
    badge: { label, description: `${label} requirement`, image_url: `/img/${label}.png` },
    share_label: share,
    holders,
  };
}

const flush = () => new Promise((resolve) => setImmediate(resolve));

async function rendersHolders() {
  const { parts, pending, open } = setup();
  open("helloworld");
  assert.strictEqual(parts["[data-badge-title]"].textContent, "helloworld label");
  assert.strictEqual(parts["[data-badge-status]"].textContent, "Loading…");
  assert.strictEqual(pending[0].url, "/badges/helloworld/holders.json");

  const name = "<b>evil</b>";
  pending[0].resolve(
    jsonResponse(payload("Hello, World!", [{ name, profile_url: "/profile/1", avatar_url: "/user/1/avatar?v=3" }])),
  );
  await flush();

  assert.strictEqual(parts["[data-badge-title]"].textContent, "Hello, World!");
  assert.strictEqual(parts["[data-badge-description]"].textContent, "Hello, World! requirement");
  assert.strictEqual(parts["[data-badge-share]"].textContent, "40.0% of active Arena users hold this badge.");
  assert.strictEqual(parts["[data-badge-share]"].hidden, false);
  assert.strictEqual(parts["[data-badge-status]"].hidden, true);
  assert.strictEqual(parts["[data-badge-holders-section]"].hidden, false);
  const [item] = parts["[data-badge-holders]"].children;
  const [link] = item.children;
  const [avatar] = link.children;
  assert.strictEqual(link.href, "/profile/1");
  assert.strictEqual(link.title, name);
  assert.strictEqual(avatar.alt, name);
  assert.strictEqual(avatar.src, "/user/1/avatar?v=3");
}

async function emptyHolders() {
  const { parts, pending, open } = setup();
  open("oneshot");
  pending[0].resolve(jsonResponse(payload("One Shot", [], null)));
  await flush();
  assert.strictEqual(parts["[data-badge-status]"].textContent, "No holders to display.");
  assert.strictEqual(parts["[data-badge-holders-section]"].hidden, true);
  assert.strictEqual(parts["[data-badge-share]"].hidden, true);
}

async function sessionEnded() {
  for (const extra of [{ ok: false, status: 401 }, { redirected: true }]) {
    const { parts, pending, open } = setup();
    open("helloworld");
    pending[0].resolve(jsonResponse({}, extra));
    await flush();
    assert.match(parts["[data-badge-status]"].textContent, /session has expired/);
  }
}

async function staleResponseIsDiscarded() {
  const { parts, pending, open } = setup();
  open("helloworld");
  open("oneshot");
  pending[1].resolve(jsonResponse(payload("One Shot", [])));
  await flush();
  pending[0].resolve(jsonResponse(payload("Hello, World!", [{ name: "x", profile_url: "/p", avatar_url: "/a" }])));
  await flush();
  assert.strictEqual(parts["[data-badge-title]"].textContent, "One Shot");
  assert.deepStrictEqual(parts["[data-badge-holders]"].children, []);
}

(async () => {
  await rendersHolders();
  await emptyHolders();
  await sessionEnded();
  await staleResponseIsDiscarded();
  console.log("badge-holders-modal: ok");
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
