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

    /**
     * Replace external editorial images with a labelled, clickable source link.
     *
     * Chromium never fetches them (network access is blocked), so each image is
     * swapped for text on an inert template before it reaches the live DOM.
     * An enclosing link keeps its text and other content as a span; its destination is
     * listed as a separate labelled link after it.
     *
     * @param {string} html Sanitized editorial HTML.
     * @returns {string} HTML with no external images.
     */
    function replaceExternalImages(html) {
        var template = document.createElement('template');
        template.innerHTML = html;
        function link(url) {
            var element = document.createElement('a');
            element.setAttribute('href', url);
            element.textContent = url;
            return element;
        }

        // Unwrap image links first: source links must stay at each image's
        // original position without creating nested anchors or losing prose.
        template.content.querySelectorAll('a').forEach(function (anchor) {
            if (!anchor.querySelector('img[data-noca-external-image]')) return;
            var wrapper = document.createElement('span');
            wrapper.className = 'noca-print-external-image';
            while (anchor.firstChild) wrapper.appendChild(anchor.firstChild);
            var destination = anchor.getAttribute('href') || '';
            if (destination) {
                wrapper.appendChild(document.createTextNode(' (image link: '));
                wrapper.appendChild(link(destination));
                wrapper.appendChild(document.createTextNode(')'));
            }
            anchor.replaceWith(wrapper);
        });
        template.content.querySelectorAll('img[data-noca-external-image]').forEach(function (image) {
            var source = image.getAttribute('src') || '';
            var alt = (image.getAttribute('alt') || '').trim() || 'Image';
            var wrapper = document.createElement('span');
            wrapper.className = 'noca-print-external-image';
            wrapper.appendChild(document.createTextNode('External image: ' + alt + ' \u2014 '));
            wrapper.appendChild(link(source));
            image.replaceWith(wrapper);
        });
        return template.innerHTML;
    }

    async function renderContainer(container) {
        var source = container.textContent || '';
        if (!source.trim()) {
            container.textContent = '';
            return;
        }
        if (container.getAttribute('data-noca-markdown-context') === 'editorial') {
            container.innerHTML = replaceExternalImages(window.NocaMarkdown.toHtml(source, { editorial: true }));
        } else {
            container.innerHTML = window.NocaMarkdown.toHtml(source);
        }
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
