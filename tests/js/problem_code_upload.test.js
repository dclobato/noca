/*
 * NOCA -- Next Online Contest Administrator
 * Copyright (c) 2026 The NOCA Authors (see AUTHORS)
 * This program is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
 */

"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");

const upload = require(path.resolve(__dirname, "../../arena/static/js/problem-code-upload.js"));

const OPTIONS = [
  { value: "cpp17", sourceFilename: "main.cpp" },
  { value: "cpp20", sourceFilename: "main.cpp" },
  { value: "java", sourceFilename: "Main.java" },
  { value: "py311", sourceFilename: "main.py" },
  { value: "py312", sourceFilename: "main.py" },
];

test("fileExtension lower-cases and ignores directories and dotfiles", () => {
  assert.equal(upload.fileExtension("Solution.CPP"), "cpp");
  assert.equal(upload.fileExtension("C:\\work\\a.b\\main.py"), "py");
  assert.equal(upload.fileExtension("Makefile"), "");
  assert.equal(upload.fileExtension(".bashrc"), "");
});

test("languageForFile keeps a current language that already fits the file", () => {
  assert.equal(upload.languageForFile(OPTIONS, "sol.cpp", "cpp20"), "cpp20");
  assert.equal(upload.languageForFile(OPTIONS, "sol.py", "py312"), "py312");
});

test("languageForFile switches to the first language with the file's extension", () => {
  assert.equal(upload.languageForFile(OPTIONS, "sol.py", "cpp17"), "py311");
  assert.equal(upload.languageForFile(OPTIONS, "Main.JAVA", "py311"), "java");
});

test("languageForFile leaves the selection alone for an unknown or missing extension", () => {
  assert.equal(upload.languageForFile(OPTIONS, "sol.rs", "java"), "java");
  assert.equal(upload.languageForFile(OPTIONS, "README", "java"), "java");
});

test("decodeSource returns UTF-8 text and drops a byte order mark", () => {
  const bytes = new TextEncoder().encode("\uFEFFprint('olá')\n");
  assert.deepEqual(upload.decodeSource(bytes), { text: "print('olá')\n" });
});

test("decodeSource refuses empty, binary, non-UTF-8 and oversized files", () => {
  assert.match(upload.decodeSource(new Uint8Array(0)).error, /empty/);
  assert.match(upload.decodeSource(new Uint8Array([0x50, 0x4b, 0x00, 0x03])).error, /not a text source file/);
  // "olá" in Latin-1: 0xE1 is not valid UTF-8 on its own.
  assert.match(upload.decodeSource(new Uint8Array([0x6f, 0x6c, 0xe1])).error, /not UTF-8/);
  assert.match(upload.decodeSource(new Uint8Array(upload.MAX_FILE_BYTES + 1).fill(0x61)).error, /larger than 1 MiB/);
});

test("sizeError is checked before reading", () => {
  assert.equal(upload.sizeError(upload.MAX_FILE_BYTES), "");
  assert.match(upload.sizeError(upload.MAX_FILE_BYTES + 1), /larger than 1 MiB/);
});
