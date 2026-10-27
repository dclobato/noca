/*
 * NOCA -- Next Online Contest Administrator
 * Copyright (c) 2026 The NOCA Authors (see AUTHORS)
 * This program is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
 */

/**
 * Rules for loading a source file into the problem detail code editor.
 *
 * The file is read in the browser and placed in the editor, never uploaded as
 * a file: the author sees exactly what will be submitted, and the plain text
 * submit form stays the only way code reaches the server. These are the pure
 * decisions -- what bytes are acceptable and which language a file implies --
 * kept apart from `problem-code-editor.js` so Node can test them.
 *
 * Exported as UMD: `window.ArenaCodeUpload` / `module.exports`.
 */
(function (root, factory) {
  "use strict";
  var api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.ArenaCodeUpload = api;
  }
})(typeof window !== "undefined" ? window : null, function () {
  "use strict";

  // The server stores whatever text the form carries; this only keeps a stray
  // large file from freezing the editor that has to display it.
  var MAX_FILE_BYTES = 1024 * 1024;

  /**
   * Return a file name's lower-cased extension, without the dot, or "".
   *
   * @param {string} name File name such as "Main.java".
   * @returns {string}
   */
  function fileExtension(name) {
    var base = String(name || "").split(/[\\/]/).pop();
    var dot = base.lastIndexOf(".");
    return dot > 0 ? base.slice(dot + 1).toLowerCase() : "";
  }

  /**
   * Choose the language a loaded file implies.
   *
   * The current language is kept whenever it already uses the file's extension:
   * several languages share one (two Python versions, C++17 and C++20), and the
   * author's choice among them must not be overridden. Otherwise the first
   * option with that extension wins, and an unknown extension changes nothing.
   *
   * @param {{value: string, sourceFilename: string}[]} options Selectable languages, in list order.
   * @param {string} fileName The loaded file's name.
   * @param {string} currentValue The selected language id.
   * @returns {string} The language id to select.
   */
  function languageForFile(options, fileName, currentValue) {
    var extension = fileExtension(fileName);
    if (!extension) return currentValue;
    var matching = options.filter(function (option) {
      return fileExtension(option.sourceFilename) === extension;
    });
    if (!matching.length) return currentValue;
    var keepCurrent = matching.some(function (option) {
      return option.value === currentValue;
    });
    return keepCurrent ? currentValue : matching[0].value;
  }

  /**
   * Say why a file of this size is refused, or return "" when it is not.
   *
   * Checked before reading, so a huge file is never loaded at all.
   *
   * @param {number} size The file's size in bytes.
   * @returns {string}
   */
  function sizeError(size) {
    return size > MAX_FILE_BYTES ? "The selected file is larger than 1 MiB, which no source file needs." : "";
  }

  /**
   * Decode a loaded file as source text, or say why it cannot be one.
   *
   * @param {ArrayBuffer|Uint8Array} buffer The file's bytes.
   * @returns {{text: string}|{error: string}}
   */
  function decodeSource(buffer) {
    var bytes = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
    if (bytes.length === 0) return { error: "The selected file is empty." };
    if (sizeError(bytes.length)) return { error: sizeError(bytes.length) };
    // The server refuses a NUL byte (PostgreSQL text cannot hold one), and no
    // source file carries it -- a ZIP or a compiled binary does.
    if (bytes.indexOf(0) !== -1) return { error: "The selected file is not a text source file." };
    try {
      // A BOM is dropped by default; `fatal` refuses anything that is not UTF-8
      // instead of silently replacing characters the author would then submit.
      return { text: new TextDecoder("utf-8", { fatal: true }).decode(bytes) };
    } catch (_error) {
      return { error: "The selected file is not UTF-8 text. Save it as UTF-8 and try again." };
    }
  }

  return {
    MAX_FILE_BYTES: MAX_FILE_BYTES,
    fileExtension: fileExtension,
    sizeError: sizeError,
    languageForFile: languageForFile,
    decodeSource: decodeSource,
  };
});
