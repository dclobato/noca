// NOCA -- Next Online Contest Administrator
// Copyright (c) 2026 The NOCA Authors (see AUTHORS)
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

/**
 * Dedicated worker that lays out Graphviz (DOT) diagrams with Viz.js.
 *
 * Started by `noca-graphviz.js`. Layout runs here, off the page's main thread,
 * so a large graph cannot freeze the tab and a runaway layout can be stopped by
 * terminating the worker. The worker has no DOM: it returns the SVG as a string
 * and the page sanitizes and inserts it.
 *
 * Messages in:  {type: 'init', vizUrl}      — load Viz.js (`viz-global.js`) once
 *               {type: 'render', id, dot}   — lay out one diagram
 * Messages out: {type: 'ready'} | {type: 'failed', message}
 *               {type: 'result', id, status, svg, errors: [{level, message}]}
 */
'use strict';

var vizInstance = null;

/**
 * Reduce a thrown value to a message the page can show.
 *
 * @param {*} error Thrown value.
 * @returns {string} Message.
 */
function messageOf(error) {
    return String((error && error.message) || error || 'Unknown error');
}

/**
 * Load Viz.js and compile its WebAssembly, then report readiness.
 *
 * @param {string} vizUrl Same-origin URL of `viz-global.js`.
 * @returns {void}
 */
function init(vizUrl) {
    try {
        importScripts(vizUrl);
        vizInstance = self.Viz.instance();
    } catch (error) {
        self.postMessage({ type: 'failed', message: messageOf(error) });
        return;
    }
    vizInstance.then(function () {
        self.postMessage({ type: 'ready' });
    }, function (error) {
        self.postMessage({ type: 'failed', message: messageOf(error) });
    });
}

/**
 * Lay out one diagram and post the result.
 *
 * `render()` reports invalid DOT in its result instead of throwing; anything it
 * does throw is reported as a failed result for the same request.
 *
 * @param {number} id Request id chosen by the page.
 * @param {string} dot DOT source.
 * @returns {void}
 */
function render(id, dot) {
    vizInstance.then(function (viz) {
        var result = viz.render(String(dot), { format: 'svg' });
        self.postMessage({
            type: 'result',
            id: id,
            status: result.status,
            svg: result.status === 'success' ? result.output : '',
            errors: (result.errors || []).map(function (error) {
                return { level: error.level, message: error.message };
            })
        });
    }).catch(function (error) {
        self.postMessage({
            type: 'result',
            id: id,
            status: 'failure',
            svg: '',
            errors: [{ level: 'error', message: messageOf(error) }]
        });
    });
}

self.onmessage = function (event) {
    var data = event.data || {};
    if (data.type === 'init') {
        init(data.vizUrl);
    } else if (data.type === 'render' && vizInstance) {
        render(data.id, data.dot);
    }
};
