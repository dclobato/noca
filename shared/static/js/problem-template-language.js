// NOCA -- Next Online Contest Administrator
// Copyright (c) 2026 The NOCA Authors (see AUTHORS)
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

/**
 * Keep a new problem's starters in the language the author picks.
 *
 * Reads the starters embedded by `_partials/problem_template_sources.html` and
 * listens to the select it names (Arena's statement language, or Web's
 * template-only select). On a change, the statement and the editorial are each
 * replaced by the chosen language's starter -- but only while that field still
 * holds an unedited starter in some language. Text the author has touched is
 * never replaced. An empty choice ("Detect automatically") means the default.
 */
(function () {
  'use strict';

  var FIELDS = [
    { kind: 'statement', textareaId: 'stmt-md-editor' },
    { kind: 'editorial', textareaId: 'editorial-md-editor' }
  ];

  /**
   * Return the form two texts are compared in, matching the server's rule.
   *
   * @param {string} text Markdown text.
   * @returns {string} Text with LF line endings and no surrounding whitespace.
   */
  function normalize(text) {
    return (text || '').replace(/\r\n?/g, '\n').trim();
  }

  /**
   * Parse the starters blob: `{kind: {languageCode: markdown}}`.
   *
   * @param {Element} blob The `application/json` script element.
   * @returns {Object} The starters, or an empty object when the blob is unreadable.
   */
  function readTemplates(blob) {
    try {
      return JSON.parse(blob.textContent || '{}') || {};
    } catch (error) {
      return {};
    }
  }

  function isStarter(text, byLanguage) {
    var candidate = normalize(text);
    if (!candidate) return false;
    for (var language in byLanguage) {
      if (Object.prototype.hasOwnProperty.call(byLanguage, language)
          && normalize(byLanguage[language]) === candidate) {
        return true;
      }
    }
    return false;
  }

  /**
   * Read a field from its textarea and write it through its editor.
   *
   * The textarea is the source of truth for reading. EasyMDE keeps it in sync
   * while the author types (`forceSync`), and a draft restore
   * (`noca-form-draft.js`) writes the textareas first and refreshes the editors
   * only afterwards, firing `change` on the language select along the way.
   * Reading the editor there would see the stale starter and overwrite the
   * restored text.
   *
   * @param {string} textareaId Id of the field's textarea.
   * @returns {?{value: function(): string, setValue: function(string): void}} Accessors, or null.
   */
  function fieldAccess(textareaId) {
    var textarea = document.getElementById(textareaId);
    if (!textarea) return null;
    var editor = window.NocaStatementEditor ? window.NocaStatementEditor.get(textareaId) : null;
    return {
      value: function () { return textarea.value; },
      setValue: function (text) {
        if (editor) {
          editor.setValue(text);
          return;
        }
        textarea.value = text;
        textarea.dispatchEvent(new Event('input', { bubbles: true }));
      }
    };
  }

  document.addEventListener('DOMContentLoaded', function () {
    var blob = document.getElementById('problem-template-sources');
    if (!blob) return;
    var select = document.getElementById(blob.getAttribute('data-template-language-source') || '');
    if (!select) return;
    var defaultLanguage = blob.getAttribute('data-default-template-language') || 'en';
    var templates = readTemplates(blob);

    select.addEventListener('change', function () {
      var language = select.value || defaultLanguage;
      FIELDS.forEach(function (field) {
        var byLanguage = templates[field.kind];
        var access = fieldAccess(field.textareaId);
        if (!byLanguage || !access || typeof byLanguage[language] !== 'string') return;
        var current = access.value();
        if (!isStarter(current, byLanguage)) return;
        if (normalize(current) === normalize(byLanguage[language])) return;
        access.setValue(byLanguage[language]);
      });
    });
  });
})();
