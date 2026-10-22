//  NOCA -- Next Online Contest Administrator
//  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
//  This program is distributed in the hope that it will be useful,
//  but WITHOUT ANY WARRANTY; without even the implied warranty of
//  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"use strict";

// Participant x participant matrices for the similarity report. Pure drawing:
// every number, state, order and URL comes from the server payload; nothing is
// aggregated, grouped or ranked here. Matrices are real <table>s, so the cells
// are reachable by keyboard and carry their score as text; colour is only a
// redundant cue. Every name, title and number is inserted with textContent.
var NocaSimilarityMatrix = (function () {
    var BUCKETS = 5;

    // Intensity 0 is the neutral colour (score at or below the median).
    function bucket(intensity) {
        if (!(intensity > 0)) {
            return 0;
        }
        return Math.min(BUCKETS, Math.ceil(Math.min(intensity, 1) * BUCKETS));
    }

    function formatScore(score) {
        return typeof score === "number" ? score.toFixed(2) : "";
    }

    function el(doc, tag, className, text) {
        var node = doc.createElement(tag);
        if (className) {
            node.className = className;
        }
        if (text !== undefined && text !== null) {
            node.textContent = String(text);
        }
        return node;
    }

    function pairKey(a, b) {
        return a < b ? a + "|" + b : b + "|" + a;
    }

    // The server owns the route and query; only path identifiers are substituted.
    function pairUrl(template, problem, low, high) {
        return template.replace("{problem}", encodeURIComponent(problem))
            .replace("{low}", encodeURIComponent(low)).replace("{high}", encodeURIComponent(high));
    }

    // Header cells carry the 1-based position (compact for 35+ people); the
    // full name is the accessible name and the title.
    function headerCell(doc, scope, index, name) {
        var th = el(doc, "th", "noca-sim-head", String(index + 1));
        th.setAttribute("scope", scope);
        th.setAttribute("title", name);
        th.setAttribute("aria-label", name);
        return th;
    }

    function rowHeader(doc, index, name) {
        var th = el(doc, "th", "noca-sim-rowhead");
        th.setAttribute("scope", "row");
        th.appendChild(el(doc, "span", "noca-sim-rownum", index + 1));
        th.appendChild(el(doc, "span", "noca-sim-rowname", name));
        return th;
    }

    // The matrix is symmetric, so only the lower triangle (diagonal included)
    // is drawn: one cell and one link per pair. Cells above it are empty.
    function emptyCell(doc) {
        var td = el(doc, "td", "noca-sim-cell noca-sim-cell--empty");
        td.setAttribute("aria-hidden", "true");
        return td;
    }

    // Shared table skeleton: `cellFor(rowUser, colUser)` returns the <td>.
    function skeleton(doc, participants, caption, cellFor) {
        var table = el(doc, "table", "noca-sim-matrix");
        var cap = el(doc, "caption", "visually-hidden", caption);
        var thead = el(doc, "thead");
        var headRow = el(doc, "tr");
        var tbody = el(doc, "tbody");
        var corner = el(doc, "th", "noca-sim-corner", "#");
        corner.setAttribute("scope", "col");
        headRow.appendChild(corner);
        participants.forEach(function (person, index) {
            headRow.appendChild(headerCell(doc, "col", index, person.name));
        });
        thead.appendChild(headRow);
        participants.forEach(function (rowPerson, rowIndex) {
            var tr = el(doc, "tr");
            tr.appendChild(rowHeader(doc, rowIndex, rowPerson.name));
            participants.forEach(function (colPerson, colIndex) {
                tr.appendChild(colIndex > rowIndex ? emptyCell(doc) : cellFor(rowPerson, colPerson));
            });
            tbody.appendChild(tr);
        });
        table.appendChild(cap);
        table.appendChild(thead);
        table.appendChild(tbody);
        return table;
    }

    function diagonalCell(doc) {
        var td = el(doc, "td", "noca-sim-cell noca-sim-cell--diagonal");
        td.appendChild(el(doc, "span", "noca-sim-cell-text", "—"));
        td.setAttribute("title", "The same student: not comparable");
        td.appendChild(el(doc, "span", "visually-hidden", "Same student, not comparable"));
        return td;
    }

    // One problem. `cells` are the unordered pairs of the payload; a pair
    // absent from them is treated as "no comparison", never as zero.
    function buildProblemMatrix(doc, options) {
        var participants = options.participants;
        var byPair = {};
        (options.cells || []).forEach(function (row) {
            var cell = row;
            if (Array.isArray(row)) {
                var overrides = row[4] || {};
                cell = {
                    low: participants[row[0]].user_id, high: participants[row[1]].user_id,
                    state: "compared", score: overrides.score === undefined ? row[2] : overrides.score,
                    intensity: row[3], bucket: overrides.bucket,
                };
            }
            byPair[pairKey(cell.low, cell.high)] = cell;
        });
        var median = formatScore(options.medianScore);
        return skeleton(doc, participants, options.caption, function (rowPerson, colPerson) {
            if (rowPerson.user_id === colPerson.user_id) {
                return diagonalCell(doc);
            }
            var cell = byPair[pairKey(rowPerson.user_id, colPerson.user_id)];
            var pair = rowPerson.name + " and " + colPerson.name;
            if (!cell || cell.state !== "compared") {
                var none = el(doc, "td", "noca-sim-cell noca-sim-cell--none");
                none.setAttribute("title", pair + ": no comparison");
                none.appendChild(el(doc, "span", "noca-sim-cell-text", "n/c"));
                none.appendChild(el(doc, "span", "visually-hidden", pair + ": no comparison possible"));
                return none;
            }
            var td = el(doc, "td", "noca-sim-cell noca-sim-cell--i" +
                (cell.bucket === undefined ? bucket(cell.intensity) : cell.bucket));
            var raw = formatScore(cell.score);
            var label = pair + ": score " + raw + (median ? ", median " + median : "");
            var link = el(doc, "a", "noca-sim-cell-link", raw);
            link.setAttribute("href", options.pairUrlTemplate
                ? pairUrl(options.pairUrlTemplate, options.problemId, cell.low, cell.high) : cell.url);
            link.setAttribute("aria-label", label + ". Open the pair.");
            link.setAttribute("title", label);
            td.appendChild(link);
            return td;
        });
    }

    // The aggregate: how many selected problems a pair reached the threshold
    // on. Cells have no witness of their own, so they are not links to a pair;
    // matched problems link to the per-problem matrix on the same page.
    function buildAggregateMatrix(doc, options) {
        var participants = options.participants;
        var byPair = {};
        (options.aggregate || []).forEach(function (row) {
            var item = Array.isArray(row) ? {
                low: participants[row[0]].user_id, high: participants[row[1]].user_id,
                state: "compared", count: row[2], compared_problems: row[3],
            } : row;
            byPair[pairKey(item.low, item.high)] = item;
        });
        var anchor = options.anchorFor || function () { return ""; };
        return skeleton(doc, participants, options.caption, function (rowPerson, colPerson) {
            if (rowPerson.user_id === colPerson.user_id) {
                return diagonalCell(doc);
            }
            var item = byPair[pairKey(rowPerson.user_id, colPerson.user_id)];
            var pair = rowPerson.name + " and " + colPerson.name;
            if (!item || item.state !== "compared" || item.count === null) {
                var none = el(doc, "td", "noca-sim-cell noca-sim-cell--none");
                none.setAttribute("title", pair + ": no comparison");
                none.appendChild(el(doc, "span", "noca-sim-cell-text", "n/c"));
                none.appendChild(el(doc, "span", "visually-hidden", pair + ": no comparison possible"));
                return none;
            }
            var max = Math.max(1, options.selectedCount || 1);
            var td = el(doc, "td", "noca-sim-cell noca-sim-cell--i" + bucket(item.count / max));
            var text = item.count + "/" + item.compared_problems;
            var label = pair + ": reached the threshold on " + item.count + " of " + item.compared_problems +
                " compared problems";
            td.setAttribute("title", label);
            td.appendChild(el(doc, "span", "noca-sim-cell-text", text));
            td.appendChild(el(doc, "span", "visually-hidden", label));
            return td;
        });
    }

    // Plain-language note under a problem matrix, from the server's scale state.
    function scaleNote(scaleState, medianScore) {
        if (scaleState === "no_data" || medianScore === null || medianScore === undefined) {
            return "No compared pairs: the median is unavailable.";
        }
        if (scaleState === "no_contrast") {
            return "Median 1.0: no relative contrast.";
        }
        return "Colour starts above the median (" + formatScore(medianScore) + ") and reaches the maximum at 1.0.";
    }

    return {
        bucket: bucket,
        formatScore: formatScore,
        pairKey: pairKey,
        pairUrl: pairUrl,
        scaleNote: scaleNote,
        buildProblemMatrix: buildProblemMatrix,
        buildAggregateMatrix: buildAggregateMatrix,
    };
})();

if (typeof module !== "undefined" && module.exports) {
    module.exports = NocaSimilarityMatrix;
}
