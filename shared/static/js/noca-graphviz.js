// NOCA -- Next Online Contest Administrator
// Copyright (c) 2026 The NOCA Authors (see AUTHORS)
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

/**
 * Graphviz step of the single Markdown pipeline (`noca-markdown.js`).
 *
 * Never included by a page: `noca-markdown.js` loads this file on demand, from
 * its own directory, only when rendered content holds a ```dot or ```graphviz
 * block, and then calls `NocaGraphviz.render()`. Layout runs in
 * `noca-graphviz-worker.js`, which loads Viz.js (`viz-global.js`) the first time
 * a diagram is drawn, so pages without diagrams never download either file.
 *
 * Limits:
 * - each layout may take LAYOUT_TIMEOUT_MS; a slower one terminates the worker,
 *   which is recreated for the next diagram;
 * - starting the worker (download and WebAssembly compilation) may take
 *   LOAD_TIMEOUT_MS;
 * - outside the editor preview, all Graphviz work on a page shares one
 *   PAGE_BUDGET_MS deadline counted from the first diagram request (including
 *   the download of this file), and MAX_PAGE_TIMEOUTS layout timeouts end it
 *   early. Afterwards every remaining diagram falls back at once, so the
 *   renderer's PDF job keeps time to print instead of failing.
 *
 * A diagram that cannot be drawn keeps its source as a code block: the preview
 * adds Graphviz's message so the author can fix it, published pages and PDFs
 * add a short note. One failure never stops the other diagrams or the later
 * pipeline passes.
 *
 * The SVG is sanitized with DOMPurify's SVG profile, which strips scripts,
 * event handlers and `javascript:` targets. Links and images in the DOT are
 * kept by design; links open in a new tab.
 */
(function () {
    'use strict';

    var CODE_SELECTOR = [
        'pre > code.language-dot', 'pre > code.lang-dot',
        'pre > code.language-graphviz', 'pre > code.lang-graphviz'
    ].join(', ');
    var LAYOUT_TIMEOUT_MS = 5000;
    var LOAD_TIMEOUT_MS = 10000;
    var PAGE_BUDGET_MS = 15000;
    var MAX_PAGE_TIMEOUTS = 2;
    var FAILED_ATTRIBUTE = 'data-noca-graphviz-failed';

    var worker = null;
    var workerReady = null;
    var pending = {};
    var nextId = 1;
    var queue = Promise.resolve();
    var pageDeadline = null;
    var pageTimeouts = 0;
    // Set when the worker cannot start at all (missing file, blocked WebAssembly).
    // Kept for the page's lifetime so the preview does not retry on every keystroke;
    // a timeout is not a breakage and may succeed on the next diagram.
    var brokenReason = null;

    /**
     * Error raised when a wait exceeds its limit.
     *
     * @param {string} message User-facing explanation.
     */
    function GraphvizTimeout(message) {
        this.name = 'GraphvizTimeout';
        this.message = message;
    }
    GraphvizTimeout.prototype = Object.create(Error.prototype);

    /**
     * Return how long a wait may last: its own limit, cut by the page deadline.
     *
     * @param {number} limit Limit of this wait, in milliseconds.
     * @param {boolean} preview Whether the caller is the editor preview.
     * @returns {number} Milliseconds, possibly zero or negative.
     */
    function allowance(limit, preview) {
        if (preview || pageDeadline === null) return limit;
        return Math.min(limit, pageDeadline - performance.now());
    }

    /**
     * Whether the page has used up its Graphviz budget.
     *
     * @param {boolean} preview Whether the caller is the editor preview.
     * @returns {boolean} True once no more layouts may start.
     */
    function budgetSpent(preview) {
        if (preview || pageDeadline === null) return false;
        return pageTimeouts >= MAX_PAGE_TIMEOUTS || performance.now() >= pageDeadline;
    }

    /**
     * Stop the worker and fail every request still waiting on it.
     *
     * @param {Error} reason Error handed to waiting requests.
     * @returns {void}
     */
    function stopWorker(reason) {
        if (worker) worker.terminate();
        worker = null;
        workerReady = null;
        Object.keys(pending).forEach(function (id) {
            var request = pending[id];
            delete pending[id];
            clearTimeout(request.timer);
            request.reject(reason);
        });
    }

    /**
     * Start the worker if needed and wait until Viz.js is ready in it.
     *
     * @param {{workerUrl: string, vizUrl: string, preview: boolean}} options Urls and context.
     * @returns {Promise<void>} Resolves when the worker can lay out diagrams.
     */
    function ensureWorker(options) {
        if (workerReady) return workerReady;
        if (brokenReason) return Promise.reject(new Error(brokenReason));
        if (!options.workerUrl || !options.vizUrl) {
            return Promise.reject(new Error('Graphviz could not be loaded on this page.'));
        }
        workerReady = new Promise(function (resolve, reject) {
            var timer = setTimeout(function () {
                stopWorker(new GraphvizTimeout('Graphviz took too long to load.'));
                reject(new GraphvizTimeout('Graphviz took too long to load.'));
            }, Math.max(0, allowance(LOAD_TIMEOUT_MS, options.preview)));
            worker = new Worker(options.workerUrl);
            worker.onmessage = function (event) {
                var data = event.data || {};
                if (data.type === 'ready') {
                    clearTimeout(timer);
                    resolve();
                } else if (data.type === 'failed') {
                    clearTimeout(timer);
                    brokenReason = 'Graphviz could not be loaded.';
                    console.warn('Graphviz worker failed to start:', data.message);
                    stopWorker(new Error(brokenReason));
                    reject(new Error(brokenReason));
                } else if (data.type === 'result' && pending[data.id]) {
                    var request = pending[data.id];
                    delete pending[data.id];
                    clearTimeout(request.timer);
                    request.resolve(data);
                }
            };
            worker.onerror = function (event) {
                event.preventDefault();
                clearTimeout(timer);
                brokenReason = 'Graphviz could not be loaded.';
                console.warn('Graphviz worker error:', event.message);
                stopWorker(new Error(brokenReason));
                reject(new Error(brokenReason));
            };
            worker.postMessage({ type: 'init', vizUrl: options.vizUrl });
        });
        return workerReady;
    }

    /**
     * Lay out one diagram in the worker.
     *
     * @param {string} dot DOT source.
     * @param {{workerUrl: string, vizUrl: string, preview: boolean}} options Urls and context.
     * @returns {Promise<{status: string, svg: string, errors: Array}>} Worker result.
     */
    async function layout(dot, options) {
        await ensureWorker(options);
        return new Promise(function (resolve, reject) {
            var id = nextId++;
            var limit = allowance(LAYOUT_TIMEOUT_MS, options.preview);
            var timer = setTimeout(function () {
                if (!options.preview) pageTimeouts += 1;
                stopWorker(new GraphvizTimeout('Diagram took longer than 5 s to lay out.'));
            }, Math.max(0, limit));
            pending[id] = { resolve: resolve, reject: reject, timer: timer };
            worker.postMessage({ type: 'render', id: id, dot: dot });
        });
    }

    /**
     * Turn Viz.js output into a sanitized figure.
     *
     * @param {string} svgText SVG document text from Viz.js.
     * @returns {HTMLElement} Figure holding the sanitized SVG.
     */
    function buildFigure(svgText) {
        var start = svgText.indexOf('<svg');
        var fragment = DOMPurify.sanitize(start >= 0 ? svgText.slice(start) : svgText, {
            USE_PROFILES: { svg: true, svgFilters: true },
            RETURN_DOM_FRAGMENT: true
        });
        fragment.querySelectorAll('a').forEach(function (link) {
            link.setAttribute('target', '_blank');
            link.setAttribute('rel', 'noopener noreferrer');
        });
        var figure = document.createElement('figure');
        figure.className = 'noca-graphviz';
        figure.appendChild(fragment);
        return figure;
    }

    /**
     * Keep the source as a code block and explain why it was not drawn.
     *
     * @param {HTMLElement} block The `pre` holding the DOT source.
     * @param {string} message Why the diagram was not drawn.
     * @param {boolean} preview Whether to show the detailed message.
     * @returns {void}
     */
    function showFailure(block, message, preview) {
        block.setAttribute(FAILED_ATTRIBUTE, '');
        var notice;
        if (preview) {
            notice = document.createElement('div');
            notice.className = 'noca-graphviz-error alert alert-warning small';
            notice.setAttribute('role', 'status');
            notice.appendChild(document.createTextNode('Graphviz: '));
            // A `code` element keeps the KaTeX pass away from a `$` in the message.
            var detail = document.createElement('code');
            detail.textContent = message;
            notice.appendChild(detail);
        } else {
            notice = document.createElement('p');
            notice.className = 'noca-graphviz-note small text-muted';
            notice.textContent = 'Diagram could not be drawn.';
        }
        block.after(notice);
    }

    /**
     * Pick the message to show for a failed layout result.
     *
     * @param {{errors: Array}} result Worker result.
     * @returns {string} First error message, or a generic one.
     */
    function resultMessage(result) {
        var errors = result.errors || [];
        var first = errors.filter(function (error) { return error.level === 'error'; })[0] || errors[0];
        return first && first.message ? String(first.message).trim() : 'Invalid Graphviz diagram.';
    }

    /**
     * Draw one diagram, or show why it could not be drawn.
     *
     * @param {HTMLElement} block The `pre` holding the DOT source.
     * @param {{workerUrl: string, vizUrl: string, preview: boolean}} options Urls and context.
     * @returns {Promise<void>} Resolves when the block is final.
     */
    async function drawBlock(block, options) {
        // A preview re-render replaces its content; skip blocks it already discarded.
        if (!block.isConnected) return;
        if (budgetSpent(options.preview)) {
            showFailure(block, 'The page ran out of time for diagrams.', options.preview);
            return;
        }
        if (typeof DOMPurify === 'undefined') {
            showFailure(block, 'The sanitizer is not available on this page.', options.preview);
            return;
        }
        try {
            var source = (block.textContent || '').replace(/\r\n?/g, '\n').trim();
            var result = await layout(source, options);
            if (result.status === 'success') {
                block.replaceWith(buildFigure(result.svg));
            } else {
                showFailure(block, resultMessage(result), options.preview);
            }
        } catch (error) {
            showFailure(block, String((error && error.message) || error), options.preview);
        }
    }

    /**
     * Draw every Graphviz block inside a rendered Markdown container.
     *
     * Diagrams are drawn one at a time across all callers, so overlapping
     * preview re-renders queue behind each other instead of racing the worker.
     *
     * @param {Element} container Rendered Markdown container.
     * @param {{preview?: boolean, startedAt?: number, workerUrl: string, vizUrl: string}} options
     *     `startedAt` is when the pipeline began handling Graphviz on this page.
     * @returns {Promise<void>} Resolves once every block is final; never rejects.
     */
    function render(container, options) {
        var context = {
            preview: !!(options && options.preview),
            workerUrl: (options && options.workerUrl) || '',
            vizUrl: (options && options.vizUrl) || ''
        };
        if (!context.preview && pageDeadline === null) {
            var startedAt = options && typeof options.startedAt === 'number' ? options.startedAt : performance.now();
            pageDeadline = startedAt + PAGE_BUDGET_MS;
        }
        var blocks = Array.from(container.querySelectorAll(CODE_SELECTOR))
            .map(function (code) { return code.parentElement; })
            .filter(function (block) { return !block.hasAttribute(FAILED_ATTRIBUTE); });
        var run = queue.then(async function () {
            for (var index = 0; index < blocks.length; index += 1) {
                await drawBlock(blocks[index], context);
            }
        });
        queue = run.catch(function () {});
        return queue;
    }

    window.NocaGraphviz = Object.freeze({ render: render });
})();
