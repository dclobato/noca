// NOCA -- Next Online Contest Administrator
// Copyright (c) 2026 The NOCA Authors (see AUTHORS)
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

/**
 * Shared statement-editor core for the web and arena problem create/edit forms.
 *
 * Owns the parts that are identical between both modules: KaTeX preview
 * rendering, the EasyMDE instance with its restricted toolbar, the
 * `noca:problem-statement-changed` notification, and value/enabled/sync helpers.
 *
 * Exposes `window.NocaStatementEditor.create()`, which builds an EasyMDE editor
 * for a configured textarea and returns a `StatementEditor` instance. Statement
 * and editorial fields therefore use exactly the same toolbar and preview
 * pipeline without sharing state. When EasyMDE or the textarea is missing, the
 * returned instance wraps a null editor and all methods degrade gracefully.
 * `.get(textareaId)` returns the live instance built for a textarea, for page
 * scripts that need an editor they did not create.
 */
(function () {
  'use strict';

  /**
   * Run the shared post-parse passes (Mermaid, Graphviz, KaTeX, directives) on a preview.
   *
   * EasyMDE owns the preview element and its Markdown parser, so the preview
   * cannot be a `data-noca-markdown` container. Delegating the passes keeps it
   * on the same pipeline as published Markdown instead of a private copy. The
   * `preview` flag makes Graphviz show its error messages to the author.
   *
   * @param {Element} preview EasyMDE preview element.
   * @returns {void}
   */
  function enhancePreview(preview) {
    if (!preview || !window.NocaMarkdown) return;
    return window.NocaMarkdown.enhance(preview, { preview: true });
  }

  // Live editors by textarea id, so a page script that does not own an editor
  // (the template-language switch) can still read and replace its text.
  var instances = {};

  function register(editor) {
    if (editor.textarea && editor.textarea.id) instances[editor.textarea.id] = editor;
    return editor;
  }

  /**
   * Return the live editor built for a textarea, or null.
   *
   * @param {string} textareaId Id of the textarea the editor was created for.
   * @returns {StatementEditor|null} The editor, unless none exists or it was destroyed.
   */
  function get(textareaId) {
    var editor = instances[textareaId];
    return editor && !editor.disposed ? editor : null;
  }

  function StatementEditor(mde, textarea, changeEventName) {
    this.mde = mde;
    this.textarea = textarea;
    this.form = textarea ? textarea.form : null;
    this.changeEventName = changeEventName;
    this.disposed = false;
    this.timers = new Set();
    this.cleanups = [];
  }

  var DEFAULT_TABLE_MARKDOWN = [
    '::: table-border on',
    '::: table-align left',
    '',
    '| Column 1 | Column 2 | Column 3 |',
    '| -------- | -------- | -------- |',
    '| Text     | Text     | Text     |'
  ].join('\n');

  /**
   * Insert a starter table with NOCA's explicit default presentation directives.
   *
   * @param {EasyMDE} mde Active Markdown editor.
   */
  function insertTable(mde) {
    var codemirror = mde.codemirror;
    var from = codemirror.getCursor('from');
    var to = codemirror.getCursor('to');
    var lastLine = codemirror.lastLine();
    var documentEnd = { line: lastLine, ch: codemirror.getLine(lastLine).length };
    var before = codemirror.getRange({ line: 0, ch: 0 }, from);
    var after = codemirror.getRange(to, documentEnd);
    var prefix = '';
    var suffix = '';

    if (before && !before.endsWith('\n\n')) {
      prefix = before.endsWith('\n') ? '\n' : '\n\n';
    }
    if (after && !after.startsWith('\n\n')) {
      suffix = after.startsWith('\n') ? '\n' : '\n\n';
    }

    codemirror.replaceSelection(prefix + DEFAULT_TABLE_MARKDOWN + suffix);
    codemirror.focus();
  }

  /** Build the EasyMDE toolbar control for a starter table. */
  function tableButton() {
    return {
      name: 'noca-table',
      action: insertTable,
      className: 'fa fa-table',
      title: 'Insert table (bordered, left-aligned)'
    };
  }

  /**
   * Insert or replace the alignment directive for the paragraph at the cursor.
   *
   * @param {EasyMDE} mde Active Markdown editor.
   * @param {'left'|'center'|'right'} alignment Requested paragraph alignment.
   */
  function insertParagraphAlignment(mde, alignment) {
    var codemirror = mde.codemirror;
    var cursor = codemirror.getCursor('from');
    var paragraphStart = cursor.line;

    while (
      paragraphStart > 0
      && codemirror.getLine(paragraphStart).trim() !== ''
      && codemirror.getLine(paragraphStart - 1).trim() !== ''
    ) {
      paragraphStart -= 1;
    }

    var directive = '::: align ' + alignment;
    var currentLine = codemirror.getLine(paragraphStart);
    if (/^:::\s+align\s+(left|center|right)\s*$/.test(currentLine.trim())) {
      codemirror.replaceRange(
        directive,
        { line: paragraphStart, ch: 0 },
        { line: paragraphStart, ch: currentLine.length }
      );
    } else if (
      paragraphStart >= 2
      && codemirror.getLine(paragraphStart - 1).trim() === ''
      && /^:::\s+align\s+(left|center|right)\s*$/.test(
        codemirror.getLine(paragraphStart - 2).trim()
      )
    ) {
      var existingLine = codemirror.getLine(paragraphStart - 2);
      codemirror.replaceRange(
        directive,
        { line: paragraphStart - 2, ch: 0 },
        { line: paragraphStart - 2, ch: existingLine.length }
      );
    } else {
      codemirror.replaceRange(directive + '\n\n', { line: paragraphStart, ch: 0 });
    }
    codemirror.focus();
  }

  /** Build one EasyMDE toolbar control for paragraph alignment. */
  function alignmentButton(alignment) {
    return {
      name: 'noca-align-' + alignment,
      action: function (mde) {
        insertParagraphAlignment(mde, alignment);
      },
      className: 'fa fa-align-' + alignment,
      title: 'Align paragraph ' + alignment
    };
  }

  /** Release only this instance and restore its original textarea/source. */
  StatementEditor.prototype.destroy = function () {
    if (this.disposed) return;
    this.syncToTextarea();
    this.disposed = true;
    this.timers.forEach(window.clearTimeout);
    this.timers.clear();
    this.cleanups.forEach(function (cleanup) { cleanup(); });
    this.cleanups = [];
    if (this.mde) {
      // CodeMirror registers cm.save on the original form. Its toTextArea()
      // skips removal once a detached textarea no longer has a .form.
      if (this.form) this.form.removeEventListener('submit', this.mde.codemirror.save);
      this.mde.cleanup();
      this.mde.toTextArea();
    }
    this.mde = null;
  };

  StatementEditor.prototype.schedule = function (callback, delay) {
    var editor = this;
    var timer = window.setTimeout(function () {
      editor.timers.delete(timer);
      if (!editor.disposed) callback();
    }, delay || 0);
    this.timers.add(timer);
  };

  StatementEditor.prototype.value = function () {
    if (this.mde) return this.mde.value();
    return this.textarea ? this.textarea.value : '';
  };

  StatementEditor.prototype.setValue = function (text) {
    if (this.mde) this.mde.value(text || '');
    else if (this.textarea) this.textarea.value = text || '';
  };

  StatementEditor.prototype.notifyChanged = function () {
    if (!this.changeEventName) return;
    document.dispatchEvent(new CustomEvent(this.changeEventName, {
      detail: { value: this.value() }
    }));
  };

  StatementEditor.prototype.syncToTextarea = function () {
    if (!this.mde) return;
    if (this.textarea) this.textarea.value = this.mde.value();
  };

  /**
   * Re-measure the editor after it becomes visible.
   *
   * CodeMirror computes its layout from the element's box, and a `display:none`
   * tab pane has none -- so an editor built while its pane is hidden renders
   * blank until something forces a reflow (which is why clicking into it used to
   * make the statement "appear"). The text was never lost: the document is read
   * from the textarea at construction, so `value()` was correct all along.
   */
  StatementEditor.prototype.refresh = function () {
    if (this.mde && this.mde.codemirror) this.mde.codemirror.refresh();
  };

  StatementEditor.prototype.setEnabled = function (enabled) {
    if (!this.mde) return;
    var cm = this.mde.codemirror;
    if (enabled) {
      cm.setOption('readOnly', false);
      cm.getWrapperElement().classList.remove('noca-editor-disabled');
    } else {
      cm.setOption('readOnly', 'nocursor');
      cm.getWrapperElement().classList.add('noca-editor-disabled');
    }
    this.mde.gui.toolbar.querySelectorAll('button:not(.no-disable)').forEach(function (button) {
      button.disabled = !enabled;
    });
  };

  /**
   * Build the restricted toolbar: text and formatting only, never images.
   *
   * Links are refused by default -- the statement validator rejects them -- and
   * are added only for a surface whose validator allows them (`allowLinks`),
   * such as the announcement board. The gate lives here so the toolbar and the
   * server-side rule cannot disagree about which button exists.
   *
   * Images follow the same rule independently (`allowImages`): only the
   * editorial, whose validator accepts absolute HTTP(S) image destinations.
   *
   * @param {boolean} allowLinks Whether to offer EasyMDE's link action.
   * @param {boolean} allowImages Whether to offer EasyMDE's image action.
   * @returns {Array} EasyMDE toolbar definition.
   */
  function buildToolbar(allowLinks, allowImages) {
    var toolbar = [
      'bold', 'italic', 'heading', '|',
      'quote', 'unordered-list', 'ordered-list', '|',
      'code', 'horizontal-rule'
    ];
    if (allowLinks) toolbar.push('link');
    if (allowImages) toolbar.push('image');
    return toolbar.concat([
      '|',
      tableButton(), alignmentButton('left'), alignmentButton('center'),
      alignmentButton('right'), '|',
      'preview'
    ]);
  }

  // EasyMDE — restricted toolbar (text + formatting only; link and image are opt-in)
  function create(options) {
    options = options || {};
    var textareaId = options.textareaId || 'stmt-md-editor';
    var changeEventName = options.changeEventName === undefined
      ? 'noca:problem-statement-changed'
      : options.changeEventName;
    var textarea = options.textarea || document.getElementById(textareaId);
    if (!textarea || typeof EasyMDE === 'undefined') {
      return register(new StatementEditor(null, textarea, changeEventName));
    }

    // CodeMirror normally wraps form.submit for every textarea. Restoring an
    // out-of-order disposed editor would otherwise resurrect an older wrapper.
    // These consumers synchronize explicitly and retain normal submit events.
    var form = options.scopedForm ? textarea.form : null;
    var originalSubmit = form ? form.submit : null;
    var mde = new EasyMDE({
      element: textarea,
      autoDownloadFontAwesome: false,
      forceSync: true,
      autofocus: textarea.autofocus,
      indentWithTabs: false,
      toolbar: buildToolbar(options.allowLinks === true, options.allowImages === true),
      spellChecker: false,
      status: ['lines', 'words', 'cursor'],
      tabSize: 4,
      autosave: { enabled: false },
      previewRender: function (plainText, preview) {
        if (editor && editor.disposed) return '';
        if (options.ready && !options.ready()) {
          options.onFailure();
          return '';
        }
        var html;
        try {
          html = window.NocaMarkdown && typeof marked !== 'undefined'
            ? window.NocaMarkdown.toHtml(plainText, {
              editorial: options.allowImages === true, localOnly: options.localOnly === true
            })
            : this.parent.markdown(
            window.NocaMarkdownDirectives
              ? window.NocaMarkdownDirectives.prepareMarkdown(plainText)
              : plainText
          );
        } catch (error) {
          if (!options.onFailure) throw error;
          options.onFailure();
          return '';
        }
        if (editor) editor.schedule(function () {
          if (!preview.isConnected || !preview.getClientRects().length) return;
          Promise.resolve().then(function () {
            if (!editor.disposed && preview.isConnected) return enhancePreview(preview);
          }).catch(function () {
            if (!editor.disposed && options.onFailure) options.onFailure();
          });
        }, 20);
        return html;
      }
    });

    if (form) form.submit = originalSubmit;
    var editor = new StatementEditor(mde, textarea, changeEventName);
    // EasyMDE toolbar actions and shortcuts use CodeMirror's programmatic
    // replacement API, which can otherwise modify a read-only document.
    mde.codemirror.on('beforeChange', function (cm, change) {
      if (cm.getOption('readOnly') && change.origin !== 'setValue') change.cancel();
    });
    mde.codemirror.on('change', function () {
      // `forceSync` updates the hidden form control before this later listener.
      // Surface the change so required-field validity does not retain its
      // page-load state while the author is typing in CodeMirror.
      textarea.dispatchEvent(new Event('input', { bubbles: true }));
      editor.notifyChanged();
    });

    // The problem editor mounts every tab pane at once and lets Bootstrap toggle
    // visibility, so this editor is usually built inside a hidden pane. Re-measure
    // when its pane is shown; harmless on pages that have no tab strip.
    var tabs = document.getElementById('problem-edit-tabs');
    if (tabs) {
      var refresh = function () { editor.refresh(); };
      tabs.addEventListener('shown.bs.tab', refresh);
      editor.cleanups.push(function () { tabs.removeEventListener('shown.bs.tab', refresh); });
    }
    // Also re-measure once after layout settles, for the case where the editor's
    // own pane is the one open on load.
    editor.schedule(function () { editor.refresh(); });
    if (textarea.disabled || textarea.readOnly) editor.setEnabled(false);
    return register(editor);
  }

  // `renderLatex` is intentionally not exported: post-parse passes now belong to
  // the shared pipeline, so callers use `window.NocaMarkdown.enhance()` instead.
  window.NocaStatementEditor = {
    create: create,
    get: get,
    insertTable: insertTable,
    insertParagraphAlignment: insertParagraphAlignment
  };
})();
