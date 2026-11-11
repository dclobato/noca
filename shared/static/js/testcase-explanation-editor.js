// NOCA -- Next Online Contest Administrator
// Copyright (c) 2026 The NOCA Authors (see AUTHORS)
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

/** Independent, form-scoped explanation editors over the shared statement core. */
(function () {
  'use strict';

  var selector = 'textarea[data-testcase-explanation]';
  var entries = new Map();
  var resizeEntries = new WeakMap();
  var resizeObserver = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(function (changes) {
    changes.forEach(function (change) {
      var entry = resizeEntries.get(change.target);
      if (entry && entry.editor && change.contentRect.width && entry.width !== change.contentRect.width) {
        entry.width = change.contentRect.width;
        entry.editor.refresh();
      }
    });
  });

  // Mermaid is not required here: `noca-markdown.js` loads it only when a
  // preview holds a diagram, and a failed load leaves the diagram as source text.
  function ready() {
    return !!(window.EasyMDE && window.NocaStatementEditor && window.NocaMarkdown
      && window.marked && window.DOMPurify && window.NocaMathShield
      && window.NocaMarkdownDirectives && window.katex && window.renderMathInElement);
  }

  function fail(entry) {
    if (entry.failed) return;
    entry.failed = true;
    if (entry.wrapper && resizeObserver) resizeObserver.unobserve(entry.wrapper);
    if (entry.editor) entry.editor.destroy();
    entry.editor = null;
    entry.textarea.hidden = false;
    entry.textarea.style.removeProperty('display');
    var error = document.createElement('div');
    error.className = 'invalid-feedback d-block';
    error.setAttribute('role', 'alert');
    error.id = entry.textarea.id + '_editor_error';
    error.textContent = 'The explanation editor could not load. You can edit and save Markdown in this text box.';
    entry.textarea.insertAdjacentElement('afterend', error);
    entry.error = error;
    entry.textarea.setAttribute('aria-describedby', [entry.description, error.id].filter(Boolean).join(' '));
  }

  function mount(textarea) {
    if (entries.has(textarea)) return;
    var entry = { textarea: textarea, editor: null, failed: false,
      description: textarea.getAttribute('aria-describedby') || '' };
    entries.set(textarea, entry);
    if (!ready()) {
      fail(entry);
      return;
    }
    try {
      entry.editor = window.NocaStatementEditor.create({
        textarea: textarea,
        changeEventName: null,
        scopedForm: true,
        localOnly: true,
        ready: ready,
        onFailure: function () { fail(entry); }
      });
      if (!entry.editor.mde) throw new Error('Explanation editor unavailable');
      var cm = entry.editor.mde.codemirror;
      // CodeMirror's input is the keyboard/screen-reader target, while the
      // labelled original textarea remains the one successful form control.
      var input = cm.getInputField();
      input.setAttribute('aria-label', 'Explanation (optional)');
      input.setAttribute('aria-describedby', entry.description);
      if (textarea.getAttribute('aria-invalid')) input.setAttribute('aria-invalid', 'true');
      entry.wrapper = cm.getWrapperElement().closest('.EasyMDEContainer');
      entry.wrapper.classList.add('noca-explanation-editor');
      resizeEntries.set(entry.wrapper, entry);
      if (resizeObserver) resizeObserver.observe(entry.wrapper);
    } catch (error) {
      fail(entry);
    }
  }

  function init(root) {
    root = root || document;
    if (root.matches && root.matches(selector)) mount(root);
    root.querySelectorAll(selector).forEach(mount);
  }

  function dispose(root) {
    var fields = root.matches && root.matches(selector) ? [root] : root.querySelectorAll(selector);
    fields.forEach(function (textarea) {
      var entry = entries.get(textarea);
      if (!entry) return;
      if (entry.wrapper && resizeObserver) resizeObserver.unobserve(entry.wrapper);
      if (entry.editor) entry.editor.destroy();
      if (entry.error) entry.error.remove();
      textarea.setAttribute('aria-describedby', entry.description);
      entries.delete(textarea);
    });
  }

  function sync(form) {
    entries.forEach(function (entry, textarea) {
      if (textarea.form !== form) return;
      if (!ready()) fail(entry);
      if (entry.editor) entry.editor.syncToTextarea();
    });
    return true;
  }

  document.addEventListener('submit', function (event) {
    sync(event.target);
  }, true);

  function refresh() {
    entries.forEach(function (entry) { if (entry.editor) entry.editor.refresh(); });
  }
  window.addEventListener('pageshow', refresh);
  document.addEventListener('shown.bs.tab', refresh);
  document.addEventListener('shown.bs.collapse', refresh);

  // Covers fragment replacement and removals made outside the row controller.
  // One page observer/listener set is shared by all instances, including drafts.
  var observer = new MutationObserver(function (changes) {
    changes.forEach(function (change) {
      // CodeMirror and preview rendering mutate their own DOM while typing.
      // Original source controls live outside these wrappers and need no scan.
      if (change.target instanceof Element && change.target.closest('.EasyMDEContainer')) return;
      change.removedNodes.forEach(function (node) {
        if (node.nodeType !== Node.ELEMENT_NODE) return;
        var fields = node.matches(selector) ? [node] : node.querySelectorAll(selector);
        fields.forEach(function (textarea) {
          if (!textarea.isConnected && entries.has(textarea)) dispose(textarea);
        });
      });
      change.addedNodes.forEach(function (node) {
        if (node.nodeType === Node.ELEMENT_NODE && node.isConnected) init(node);
      });
    });
  });
  document.addEventListener('DOMContentLoaded', function () {
    init(document);
    observer.observe(document.body, { childList: true, subtree: true });
  });

  window.NocaTestcaseExplanations = { init: init, dispose: dispose, sync: sync,
    get: function (textarea) { return entries.get(textarea)?.editor || null; },
    get size() { return entries.size; }
  };
})();
