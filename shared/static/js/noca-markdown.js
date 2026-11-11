// NOCA -- Next Online Contest Administrator
// Copyright (c) 2026 The NOCA Authors (see AUTHORS)
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

/**
 * The single Markdown rendering pipeline for every NOCA surface.
 *
 * Pipeline, in order:
 *   0. NocaMathShield.shieldMathSpans()         — hide LaTeX bodies from Marked
 *   1. NocaMarkdownDirectives.prepareMarkdown() — NOCA directives, literal `\$`
 *   2. marked.parse()                          — Markdown → HTML
 *   3. NocaMathShield.restoreMathSpans()        — put LaTeX bodies back
 *   4. DOMPurify.sanitize()                    — strip unsafe HTML
 *   5. DOM injection
 *   6. Mermaid                                 — promote fenced diagrams, load
 *                                                Mermaid on demand, and run it
 *   7. Graphviz (`noca-graphviz.js`)           — ```dot/```graphviz blocks,
 *                                                loaded on demand, laid out in
 *                                                a worker
 *   8. KaTeX renderMathInElement()             — inline/display math
 *   9. NocaMarkdownDirectives.apply()          — directive paragraphs → classes
 *
 * Steps 0 and 3 (see `noca-math-shield.js`) exist because Marked applies
 * CommonMark's generic backslash-escape rule to LaTeX exactly like any other
 * text (`\{` becomes `{`, a matrix row's `\\` becomes `\`), which corrupts
 * the source before KaTeX ever sees it. `shieldMathSpans()` replaces each
 * `$…$`/`$$…$$` body with an opaque, single-line placeholder token before
 * Marked runs, so Marked cannot misinterpret any character inside it (and,
 * with `breaks: true`, cannot split a multiline body across a `<br>`).
 * Restoring happens BEFORE sanitizing, not after: `restoreMathSpans()` is a
 * blind string substitution that can land inside an HTML attribute value
 * (e.g. raw HTML the author wrote containing a `$`, such as
 * `title="$x" onmouseover="alert(1)$"`), so it must run before DOMPurify has
 * the chance to inspect and strip whatever that substitution introduces —
 * restoring after sanitizing would splice unsanitized markup into HTML
 * DOMPurify already approved, defeating it entirely.
 *
 * Pages bind declaratively; no page ships its own copy of this pipeline:
 *
 *   External source (entity-escaped inside a `text/plain` script blob):
 *     <div class="noca-markdown" data-noca-markdown="statement-src"></div>
 *     <script id="statement-src" type="text/plain">{{ value | e }}</script>
 *
 *   In place (the element already holds its own decoded source text):
 *     <div class="noca-markdown" data-noca-markdown>{{ value | e }}</div>
 *
 * Every optional dependency is feature-detected, so a page that omits KaTeX
 * still renders Markdown rather than failing. Diagram libraries are never
 * included by a page. Mermaid is fetched from the vendor directory named by
 * this module's tag's `data-noca-vendor-base` attribute, and only when rendered
 * content holds a fenced `mermaid` block. Graphviz support (`noca-graphviz.js`
 * and its worker) is fetched from this module's own directory, and Viz.js from
 * the vendor directory, only when content holds a ```dot or ```graphviz block.
 * Every such download carries this module's own query string (`?v=` with the
 * application version), so browser caches turn over with each release. If a
 * download is impossible or fails, the diagram source stays visible as text.
 * `noca-math-shield.js`
 * is required, not optional — every page that loads this module must load it
 * first (see `docs/SHARED_SERVICES.md`); its absence degrades `toHtml()` back
 * to the pre-shielding, escape-vulnerable behavior rather than failing.
 */
(function () {
    'use strict';

    var BINDING_SELECTOR = '[data-noca-markdown]';
    // Math-only surfaces: pages that author LaTeX directly in HTML rather than
    // through Markdown still get their KaTeX pass from this module, so the
    // delimiters and ignored tags are defined exactly once.
    var MATH_SELECTOR = '[data-noca-math]';
    var MERMAID_CODE_SELECTOR = 'pre > code.language-mermaid, pre > code.lang-mermaid';
    var KATEX_OPTIONS = {
        delimiters: [
            { left: '$$', right: '$$', display: true },
            { left: '$', right: '$', display: false },
            { left: '\\(', right: '\\)', display: false },
            { left: '\\[', right: '\\]', display: true }
        ],
        throwOnError: false,
        ignoredTags: ['script', 'noscript', 'style', 'textarea', 'pre', 'code', 'svg']
    };

    var MERMAID_FILE = 'mermaid.tiny.min.js';
    var GRAPHVIZ_CODE_SELECTOR = [
        'pre > code.language-dot', 'pre > code.lang-dot',
        'pre > code.language-graphviz', 'pre > code.lang-graphviz'
    ].join(', ');
    var GRAPHVIZ_MODULE_FILE = 'noca-graphviz.js';
    var GRAPHVIZ_WORKER_FILE = 'noca-graphviz-worker.js';
    var VIZ_FILE = 'viz-global.js';
    // How long the Graphviz module itself may take to arrive.
    var GRAPHVIZ_MODULE_TIMEOUT_MS = 10000;

    // Read while this script executes: `document.currentScript` is null later,
    // inside event handlers and promise callbacks.
    var ownScript = document.currentScript;
    var vendorBase = ownScript ? ownScript.getAttribute('data-noca-vendor-base') || '' : '';
    var ownUrl = ownScript && ownScript.src ? new URL(ownScript.src, document.baseURI) : null;
    // `new URL(name, base)` drops the base's query, so the release query
    // (`?v=<app version>`) is re-applied to every file this module loads.
    var assetQuery = ownUrl ? ownUrl.search : '';

    var mermaidReady = false;
    var mermaidFailureReported = false;
    var graphvizFailureReported = false;
    // URL -> promise of one load attempt. A rejected attempt stays rejected for
    // the page's lifetime, so the editor preview, which re-renders on every
    // change, cannot turn one failure into a request storm.
    var scriptLoads = {};

    /**
     * Return the URL of a vendor file, or '' when the page declares no vendor directory.
     *
     * @param {string} file File name inside the vendor directory.
     * @returns {string} URL carrying the release query.
     */
    function vendorUrl(file) {
        return vendorBase ? vendorBase.replace(/\/?$/, '/') + file + assetQuery : '';
    }

    /**
     * Return the URL of a file next to this module, or '' when it cannot be located.
     *
     * @param {string} file File name in this module's directory.
     * @returns {string} URL carrying the release query.
     */
    function siblingUrl(file) {
        return ownUrl ? new URL(file, ownUrl).pathname + assetQuery : '';
    }

    /**
     * Load a script once, only when a caller needs it.
     *
     * @param {string} url Script URL; '' means the location is unknown.
     * @param {string} globalName Global the script defines when it loads.
     * @returns {Promise<void>} Resolves once the global exists; rejects when the
     *     URL is unknown, the request fails, or the script ran without defining
     *     the global.
     */
    function loadScriptOnce(url, globalName) {
        if (typeof window[globalName] !== 'undefined') return Promise.resolve();
        if (!url) return Promise.reject(new Error('No location to load ' + globalName + ' from'));
        if (scriptLoads[url]) return scriptLoads[url];

        scriptLoads[url] = new Promise(function (resolve, reject) {
            var script = document.createElement('script');
            script.src = url;
            script.async = true;
            script.addEventListener('load', function () {
                if (typeof window[globalName] !== 'undefined') {
                    resolve();
                } else {
                    reject(new Error(url + ' loaded without defining ' + globalName));
                }
            }, { once: true });
            script.addEventListener('error', function () {
                reject(new Error('Could not load ' + url));
            }, { once: true });
            document.head.appendChild(script);
        });
        return scriptLoads[url];
    }

    /**
     * Load a vendor script once, only when a caller needs it.
     *
     * @param {string} file File name inside the vendor directory.
     * @param {string} globalName Global the script defines when it loads.
     * @returns {Promise<void>} See `loadScriptOnce()`.
     */
    function loadVendorScript(file, globalName) {
        return loadScriptOnce(vendorUrl(file), globalName);
    }

    /**
     * Reject a promise that has not settled within a time limit.
     *
     * @param {Promise<*>} promise Promise to bound.
     * @param {number} milliseconds Time limit.
     * @returns {Promise<*>} The promise's outcome, or a timeout rejection.
     */
    function withTimeout(promise, milliseconds) {
        return new Promise(function (resolve, reject) {
            var timer = setTimeout(function () {
                reject(new Error('Timed out after ' + milliseconds + ' ms'));
            }, milliseconds);
            promise.then(function (value) {
                clearTimeout(timer);
                resolve(value);
            }, function (error) {
                clearTimeout(timer);
                reject(error);
            });
        });
    }

    /**
     * Decode HTML entities carried by a `text/plain` script blob.
     *
     * The HTML parser leaves script content escaped, so `{{ value | e }}` must be
     * decoded before Marked sees it. Text held directly by a rendered element is
     * already decoded by the parser and must not pass through here.
     *
     * @param {string} text Escaped text.
     * @returns {string} Decoded text.
     */
    function decodeHtmlEntities(text) {
        var textarea = document.createElement('textarea');
        textarea.innerHTML = text;
        return textarea.value;
    }

    /**
     * Convert Markdown source to sanitized HTML.
     *
     * @param {string} rawMarkdown Raw Markdown source.
     * @param {{editorial?: boolean, localOnly?: boolean}} [options] `editorial` applies the editorial
     *     context: external HTTP(S) images are kept, but loaded without a referrer.
     * @returns {string} Sanitized HTML, or an empty string when Marked is absent.
     */
    function toHtml(rawMarkdown, options) {
        if (typeof marked === 'undefined') return '';

        marked.setOptions({ breaks: true, gfm: true });

        var shielded = window.NocaMathShield
            ? window.NocaMathShield.shieldMathSpans(rawMarkdown)
            : { markdown: rawMarkdown, spans: {} };
        var prepared = window.NocaMarkdownDirectives
            ? window.NocaMarkdownDirectives.prepareMarkdown(shielded.markdown)
            : shielded.markdown;
        var html = marked.parse(prepared);
        // Restore BEFORE sanitizing, not after: restoration is a blind string
        // substitution that can land inside an attribute value (e.g. a `$`
        // inside raw HTML the author wrote, such as `title="$x"
        // onmouseover="alert(1)$"`), which would otherwise splice unsanitized
        // markup into HTML DOMPurify already approved. Sanitizing last means
        // DOMPurify inspects the actual final HTML — including anything a
        // restored body introduces — and strips anything dangerous exactly as
        // it would for hand-authored input.
        var restored = window.NocaMathShield
            ? window.NocaMathShield.restoreMathSpans(html, shielded.spans)
            : html;

        // Unsaved local-only content may still contain invalid destinations.
        // Keep the preview inert until the server has validated the source.
        var localOnly = options && options.localOnly;
        if (localOnly && typeof DOMPurify === 'undefined') return '';
        var sanitized = typeof DOMPurify !== 'undefined' ? DOMPurify.sanitize(restored, localOnly ? {
            FORBID_TAGS: ['a', 'img', 'video', 'audio', 'source', 'iframe', 'object', 'embed', 'style', 'link'],
            FORBID_ATTR: ['style', 'src', 'srcset', 'href', 'xlink:href', 'poster', 'background']
        } : {}) : restored;
        return options && options.editorial ? applyEditorialImages(sanitized) : sanitized;
    }

    /**
     * Constrain images in already-sanitized editorial HTML.
     *
     * Runs on an inert `template`, so nothing is fetched here. Only absolute
     * HTTP(S) sources survive; every kept image is tagged so it is requested
     * without a referrer and marked as an external editorial image, which the
     * renderer replaces with a textual reference in generated PDFs.
     *
     * @param {string} html Sanitized HTML.
     * @returns {string} HTML with constrained images.
     */
    function applyEditorialImages(html) {
        var template = document.createElement('template');
        template.innerHTML = html;
        template.content.querySelectorAll('img').forEach(function (image) {
            var source = image.getAttribute('src') || '';
            if (!/^https?:\/\//i.test(source)) {
                image.remove();
                return;
            }
            image.setAttribute('referrerpolicy', 'no-referrer');
            image.setAttribute('loading', 'lazy');
            image.setAttribute('data-noca-external-image', '');
        });
        return template.innerHTML;
    }

    /**
     * Replace fenced `mermaid` code blocks with the elements Mermaid expects.
     *
     * @param {Element} container Rendered Markdown container.
     * @returns {void}
     */
    function promoteMermaidBlocks(container) {
        container.querySelectorAll(MERMAID_CODE_SELECTOR).forEach(function (code) {
            var block = document.createElement('pre');
            block.className = 'mermaid';
            block.textContent = (code.textContent || '')
                .replace(/\r\n/g, '\n')
                .replace(/\r/g, '\n')
                .trim();
            code.parentElement.replaceWith(block);
        });
    }

    /**
     * Render any Mermaid diagrams inside a container.
     *
     * Mermaid is fetched only when the container holds a diagram. If it cannot
     * be loaded, each diagram keeps its source text, and the failure is logged
     * once per page rather than on every preview re-render.
     *
     * @param {Element} container Rendered Markdown container.
     * @returns {Promise<void>} Resolves once Mermaid has run or been skipped;
     *     never rejects.
     */
    async function runMermaid(container) {
        promoteMermaidBlocks(container);

        var nodes = container.querySelectorAll('.mermaid');
        if (!nodes.length) return;

        try {
            await loadVendorScript(MERMAID_FILE, 'mermaid');
        } catch (err) {
            if (!mermaidFailureReported) {
                mermaidFailureReported = true;
                console.warn('Mermaid unavailable; diagrams stay as source text:', err);
            }
            return;
        }

        if (!mermaidReady) {
            mermaid.initialize({ startOnLoad: false, securityLevel: 'strict' });
            mermaidReady = true;
        }

        try {
            await mermaid.run({ nodes: nodes, suppressErrors: false });
        } catch (err) {
            console.error('Mermaid render failed:', err);
        }
    }

    /**
     * Draw any Graphviz diagrams inside a container.
     *
     * `noca-graphviz.js` is fetched only when the container holds a ```dot or
     * ```graphviz block; it owns the worker, the time limits and the failure
     * display (see that file). If it cannot be loaded, each block stays a plain
     * code block and the failure is logged once per page.
     *
     * @param {Element} container Rendered Markdown container.
     * @param {boolean} preview Whether the container is the editor preview.
     * @returns {Promise<void>} Resolves once every diagram is final; never rejects.
     */
    async function runGraphviz(container, preview) {
        if (!container.querySelector(GRAPHVIZ_CODE_SELECTOR)) return;

        // The page's Graphviz deadline includes downloading the module itself.
        var startedAt = performance.now();
        try {
            await withTimeout(
                loadScriptOnce(siblingUrl(GRAPHVIZ_MODULE_FILE), 'NocaGraphviz'),
                GRAPHVIZ_MODULE_TIMEOUT_MS
            );
        } catch (err) {
            if (!graphvizFailureReported) {
                graphvizFailureReported = true;
                console.warn('Graphviz unavailable; diagrams stay as source text:', err);
            }
            return;
        }

        try {
            await window.NocaGraphviz.render(container, {
                preview: preview,
                startedAt: startedAt,
                workerUrl: siblingUrl(GRAPHVIZ_WORKER_FILE),
                vizUrl: vendorUrl(VIZ_FILE)
            });
        } catch (err) {
            console.error('Graphviz render failed:', err);
        }
    }

    /**
     * Apply post-parse passes to already-injected Markdown HTML.
     *
     * KaTeX runs on the container itself: `pre`, `code`, and `svg` are ignored
     * tags, so code blocks and rendered diagrams are skipped without needing to
     * walk children individually.
     *
     * @param {Element} container Element holding rendered Markdown HTML.
     * @param {{preview?: boolean}} [options] `preview` marks the editor preview:
     *     Graphviz then shows its error messages and has no page time budget.
     * @returns {Promise<void>} Resolves once every pass has run.
     */
    async function enhance(container, options) {
        await runMermaid(container);
        await runGraphviz(container, !!(options && options.preview));
        renderMath(container);

        if (window.NocaMarkdownDirectives) {
            window.NocaMarkdownDirectives.apply(container);
        }
    }

    /**
     * Run the KaTeX pass over a container, using the shared delimiters.
     *
     * Public so a page that authors LaTeX directly in HTML (no Markdown) shares
     * this configuration instead of repeating it.
     *
     * @param {Element} container Element that may contain LaTeX.
     * @returns {void}
     */
    function renderMath(container) {
        if (typeof renderMathInElement !== 'function') return;
        renderMathInElement(container, KATEX_OPTIONS);
    }

    /**
     * Read the Markdown source a bound container declares.
     *
     * @param {Element} container Element carrying `data-noca-markdown`.
     * @returns {string} Raw Markdown source.
     */
    function readSource(container) {
        var sourceId = container.getAttribute('data-noca-markdown');

        if (!sourceId) return container.textContent || '';

        var source = document.getElementById(sourceId);
        return source ? decodeHtmlEntities(source.textContent || '') : '';
    }

    /**
     * Render one bound container through the full pipeline.
     *
     * @param {Element} container Element carrying `data-noca-markdown`.
     * @returns {Promise<void>} Resolves once the container is fully rendered.
     */
    async function render(container) {
        // Without Marked there is nothing to render. Returning early matters for
        // in-place containers, whose own text is the source: blanking them would
        // destroy the content instead of leaving it as readable plain text.
        if (typeof marked === 'undefined') return;

        container.innerHTML = toHtml(readSource(container), {
            editorial: container.getAttribute('data-noca-markdown-context') === 'editorial'
        });
        await enhance(container);
    }

    /**
     * Render every bound container at or below a root.
     *
     * @param {Document|Element} [root] Search root; defaults to the document.
     * @returns {Promise<void>} Resolves once every container is rendered.
     */
    async function renderAll(root) {
        var scope = root || document;
        var isElement = scope.nodeType === Node.ELEMENT_NODE;
        var containers = Array.from(scope.querySelectorAll(BINDING_SELECTOR));

        if (isElement && scope.matches(BINDING_SELECTOR)) {
            containers.unshift(scope);
        }

        for (var index = 0; index < containers.length; index += 1) {
            await render(containers[index]);
        }

        var mathOnly = Array.from(scope.querySelectorAll(MATH_SELECTOR));
        if (isElement && scope.matches(MATH_SELECTOR)) {
            mathOnly.unshift(scope);
        }
        mathOnly.forEach(renderMath);
    }

    window.NocaMarkdown = Object.freeze({
        enhance: enhance,
        render: render,
        renderAll: renderAll,
        renderMath: renderMath,
        toHtml: toHtml
    });

    // Wait for DOMContentLoaded rather than for `readyState !== 'loading'`. This
    // module is deferred from `<head>`, while a page's vendor libraries are
    // commonly deferred at the end of `<body>`: deferred scripts run in document
    // order while `readyState` is already 'interactive', so running here would
    // find Marked undefined and render nothing. DOMContentLoaded fires only once
    // every deferred script has executed.
    if (document.readyState === 'complete') {
        renderAll();
    } else {
        document.addEventListener('DOMContentLoaded', function () { renderAll(); }, { once: true });
    }
})();
