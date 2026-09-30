// NOCA -- Next Online Contest Administrator
// Copyright (c) 2026 The NOCA Authors (see AUTHORS)
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

/**
 * Render the print page's Markdown and signal completion to the renderer.
 *
 * `noca-markdown.js` auto-renders `[data-noca-markdown]` containers but
 * discards the promise, so a printer could not tell when Mermaid and KaTeX
 * finished. The print templates therefore omit that attribute and this script
 * owns the containers: it renders each through the shared pipeline's public
 * API, waits for web fonts, and sets `data-noca-render` on the root element to
 * `done` or `error`. The renderer waits for that attribute before printing.
 */
(function () {
    'use strict';

    var root = document.documentElement;

    async function renderContainer(container) {
        var source = container.textContent || '';
        if (!source.trim()) {
            container.textContent = '';
            return;
        }
        container.innerHTML = window.NocaMarkdown.toHtml(source);
        await window.NocaMarkdown.enhance(container);
    }

    async function renderPage() {
        var containers = Array.from(document.querySelectorAll('.noca-print-markdown'));
        for (var index = 0; index < containers.length; index += 1) {
            await renderContainer(containers[index]);
        }
        await document.fonts.ready;
    }

    renderPage().then(
        function () { root.setAttribute('data-noca-render', 'done'); },
        function (error) {
            root.setAttribute('data-noca-render-error', String(error && error.message || error));
            root.setAttribute('data-noca-render', 'error');
        }
    );
})();
