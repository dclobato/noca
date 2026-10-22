//  NOCA -- Next Online Contest Administrator
//  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
//  This program is distributed in the hope that it will be useful,
//  but WITHOUT ANY WARRANTY; without even the implied warranty of
//  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"use strict";

// Filter controller of the similarity report page. It asks the server for a
// reading (/data) and draws what comes back; aggregation, groups, N
// normalisation and ordering are never done here. Only the answer to the
// newest request is applied, the URL follows the server's canonical query, and
// a failed request leaves the old view visibly marked as stale.
var ArenaSimilarityReport = (function () {
    var DEBOUNCE_MS = 350;

    // Reading parameters as the server's query mapping: `problems` is a comma
    // list ("" = explicitly none), `threshold`, and `n` = "auto" | integer.
    function readingQuery(selection) {
        var params = new URLSearchParams();
        params.set("problems", selection.problems.join(","));
        params.set("threshold", String(selection.threshold));
        params.set("n", selection.nAuto ? "auto" : String(selection.n));
        return params;
    }

    // Reading query of the server (a mapping) plus the navigation query string.
    function fullQuery(queryMapping, navQuery) {
        var params = new URLSearchParams();
        Object.keys(queryMapping || {}).forEach(function (key) {
            params.set(key, queryMapping[key]);
        });
        new URLSearchParams(navQuery || "").forEach(function (value, key) {
            params.set(key, value);
        });
        return params;
    }

    function errorKind(status) {
        if (status === 422) { return "parameters"; }
        if (status === 429) { return "rate"; }
        if (status === 403 || status === 404) { return "gone"; }
        if (status === 401) { return "login"; }
        return "server";
    }

    function create(root, win) {
        var doc = root.ownerDocument || document;
        var Matrix = (win || window).NocaSimilarityMatrix;
        var Graph = (win || window).ArenaSimilarityGraph;
        var graph = Graph ? Graph.create(root, { win: win || window, formatScore: Matrix.formatScore }) : null;
        var dataUrl = root.dataset.dataUrl;
        var navQuery = root.dataset.navQuery || "";
        var pagePath = root.dataset.pagePath;
        var avatarRevisions = {};
        try {
            avatarRevisions = JSON.parse(root.dataset.avatarRevisions || "{}") || {};
        } catch (error) {
            avatarRevisions = {};
        }
        var seq = 0;
        var inflight = null;
        var timer = null;
        var payload = null;

        function $(sel) { return root.querySelector(sel); }

        function text(node, value) { node.textContent = value; return node; }

        function make(tag, className, value) {
            var node = doc.createElement(tag);
            if (className) { node.className = className; }
            if (value !== undefined) { node.textContent = value; }
            return node;
        }

        function names(data) {
            var map = {};
            data.reading.participants.forEach(function (p) { map[p.user_id] = p.name; });
            return map;
        }

        function meta(data) {
            var map = {};
            data.problems.forEach(function (p) { map[p.problem_id] = p; });
            return map;
        }

        function problemLabel(info) { return "#" + info.arena_number + " " + info.title; }

        function selection() {
            var ids = [];
            root.querySelectorAll("[data-similarity-problem-check]").forEach(function (box) {
                if (box.checked) { ids.push(box.value); }
            });
            var nInput = $("[data-similarity-n]");
            var auto = $("[data-similarity-n-auto]");
            return {
                problems: ids,
                threshold: $("[data-similarity-threshold]").value,
                nAuto: auto.checked,
                n: nInput.value,
            };
        }

        function setBusy(on) {
            root.setAttribute("aria-busy", on ? "true" : "false");
        }

        function showError(kind, message) {
            var box = $("[data-similarity-error]");
            var views = $("[data-similarity-views]");
            var copy = {
                parameters: message || "The chosen parameters are not valid.",
                rate: "Too many requests. Wait a moment and change the filters again.",
                gone: "This report or its evidence is no longer available (the list may have been reopened or your access changed).",
                login: "Your session has ended. Reload the page to sign in again.",
                server: "The report could not be loaded. Check the connection and try again.",
            };
            text($("[data-similarity-error-text]"), copy[kind] || copy.server);
            box.hidden = false;
            if (kind === "gone" || kind === "login") {
                if (graph) { graph.dispose(); }
                views.textContent = "";
                views.setAttribute("data-stale", "false");
            } else {
                views.setAttribute("data-stale", "true");
                views.classList.add("arena-sim-stale");
            }
        }

        function clearError() {
            $("[data-similarity-error]").hidden = true;
            var views = $("[data-similarity-views]");
            views.setAttribute("data-stale", "false");
            views.classList.remove("arena-sim-stale");
        }

        function renderControls(data) {
            var reading = data.reading;
            var chosen = {};
            reading.parameters.problems.forEach(function (id) { chosen[id] = true; });
            root.querySelectorAll("[data-similarity-problem-check]").forEach(function (box) {
                box.checked = !!chosen[box.value];
            });
            $("[data-similarity-threshold]").value = String(reading.parameters.threshold);
            var nInput = $("[data-similarity-n]");
            var auto = $("[data-similarity-n-auto]");
            auto.checked = reading.parameters.n_mode === "auto";
            nInput.disabled = !reading.parameters.groups_applicable || auto.checked;
            auto.disabled = !reading.parameters.groups_applicable;
            nInput.value = reading.parameters.n === null ? "" : String(reading.parameters.n);
            nInput.max = String(Math.max(2, reading.parameters.problems.length));
            text($("[data-similarity-n-help]"), reading.parameters.groups_applicable
                ? "Minimum number of problems in which a pair must reach the threshold."
                : "Fewer than two problems are selected: no group is formed.");
        }

        // Mirrors the server markup of problem_set_similarity.html (avatars,
        // support-edge table, score chips) so a refreshed view looks the same.
        function person(id, who) {
            var link = make("a", "arena-sim-person");
            link.setAttribute("href", root.dataset.studentUrl.replace("__USER__", encodeURIComponent(id)));
            link.setAttribute("title", who[id] || "");
            link.setAttribute("aria-label", who[id] || "");
            var wrap = make("span", "avatar-wrapper avatar-wrapper--md");
            wrap.setAttribute("data-user-id", id);
            var img = make("img", "rounded-circle object-fit-cover");
            // The revision busts the avatar cache; a student unknown to the
            // page when it was rendered falls back to 0, which only revalidates.
            var revision = String(avatarRevisions[id] || 0);
            img.setAttribute("src", root.dataset.avatarUrl.replace("__USER__", encodeURIComponent(id))
                .replace("__avatar_revision__", revision));
            img.setAttribute("width", "32");
            img.setAttribute("height", "32");
            img.setAttribute("alt", "");
            wrap.appendChild(img);
            link.appendChild(wrap);
            return link;
        }

        function people(ids, who, overlap) {
            var box = make("div", "arena-sim-people" + (overlap ? " arena-sim-people--overlap" : ""));
            ids.forEach(function (id) { box.appendChild(person(id, who)); });
            return box;
        }

        function scoreChip(ev, edge, who, info) {
            var meta = info[ev.problem_id] || { arena_number: "", title: "" };
            var order = ev.earlier === "low" ? (who[edge.low] || "") + " registered first"
                : ev.earlier === "high" ? (who[edge.high] || "") + " registered first"
                    : "same registration time";
            var label = "#" + meta.arena_number;
            var link = make("a", "arena-sim-score");
            link.setAttribute("href", Matrix.pairUrl(
                payload.reading.pair_url_template, ev.problem_id, edge.low, edge.high
            ));
            link.setAttribute("title", label + ": " + meta.title + " \u00b7 " + order);
            link.appendChild(make("span", "arena-sim-score-problem", label));
            link.appendChild(make("span", "arena-sim-score-value", Matrix.formatScore(ev.score)));
            link.appendChild(make("span", "visually-hidden",
                ", " + meta.title + ", score " + Matrix.formatScore(ev.score) + ", " + order));
            return link;
        }

        function renderGroups(data) {
            var holder = $("[data-similarity-groups]");
            holder.textContent = "";
            var who = names(data);
            var info = meta(data);
            var groups = data.reading.groups;
            if (!groups.length) {
                holder.appendChild(make("p", "mb-3", data.reading.parameters.groups_applicable
                    ? "No two students reach the threshold on enough problems."
                    : "Fewer than two problems are selected, so no group is formed."));
                return;
            }
            groups.forEach(function (group, groupIndex) {
                var section = make("section", "arena-sim-group");
                section.setAttribute("data-similarity-group", "");
                var title = make("h3", "h6 mb-2", "Group " + (groupIndex + 1) + ": " + group.members.length + " students ");
                title.appendChild(make("span", "text-body-secondary fw-normal", "\u00b7 " + group.edges.length +
                    " linked pair" + (group.edges.length === 1 ? "" : "s")));
                section.appendChild(title);
                var members = people(group.members, who, group.members.length > 15);
                members.setAttribute("data-similarity-members", "");
                section.appendChild(members);
                if (group.members.length > 2) {
                    section.appendChild(make("p", "small text-body-secondary mt-2 mb-0",
                        "Members can be linked through others: not every two students in this group are similar to each other."));
                }
                var pairs = make("details", "arena-sim-pairs mt-3");
                pairs.setAttribute("data-similarity-pairs", "");
                pairs.appendChild(make("summary", "", "Linked pairs (" + group.edges.length + ")"));
                var scroll = make("div", "table-responsive mt-2");
                var table = make("table", "arena-table arena-sim-edges");
                table.setAttribute("data-similarity-edges", "");
                table.appendChild(make("caption", "visually-hidden",
                    "Linked pairs of this group and the problems where each reached the threshold"));
                // Same fixed first two columns as the server-rendered table.
                var cols = make("colgroup");
                ["arena-sim-col-pair", "arena-sim-col-problems", ""].forEach(function (cls) {
                    cols.appendChild(make("col", cls));
                });
                table.appendChild(cols);
                var head = make("tr");
                ["Pair", "Problems", "Score on each problem"].forEach(function (label) {
                    var th = make("th", "", label);
                    th.setAttribute("scope", "col");
                    head.appendChild(th);
                });
                var thead = make("thead");
                thead.appendChild(head);
                table.appendChild(thead);
                var body = make("tbody");
                group.edges.forEach(function (edge) {
                    var row = make("tr");
                    var lowFirst = group.members.indexOf(edge.low) <= group.members.indexOf(edge.high);
                    var pair = make("td");
                    pair.appendChild(people(lowFirst ? [edge.low, edge.high] : [edge.high, edge.low], who, false));
                    row.appendChild(pair);
                    row.appendChild(make("td", "arena-sim-number", edge.count));
                    var cell = make("td");
                    var list = make("ul", "arena-sim-scores list-unstyled mb-0");
                    edge.evidence.forEach(function (ev) {
                        var li = make("li");
                        li.appendChild(scoreChip(ev, edge, who, info));
                        list.appendChild(li);
                    });
                    cell.appendChild(list);
                    row.appendChild(cell);
                    body.appendChild(row);
                });
                table.appendChild(body);
                scroll.appendChild(table);
                pairs.appendChild(scroll);
                section.appendChild(pairs);
                holder.appendChild(section);
            });
        }

        function renderAggregate(data) {
            var holder = $("[data-similarity-aggregate]");
            holder.textContent = "";
            var reading = data.reading;
            var selected = reading.parameters.problems.length;
            holder.appendChild(Matrix.buildAggregateMatrix(doc, {
                participants: reading.participants,
                aggregate: reading.aggregate,
                selectedCount: selected,
                caption: "Number of selected problems on which each pair reached the threshold",
            }));
        }

        function renderProblems(data) {
            var holder = $("[data-similarity-problems]");
            holder.textContent = "";
            var info = meta(data);
            var reading = data.reading;
            var readings = {};
            reading.problem_readings.forEach(function (item) { readings[item.problem_id] = item; });
            data.problems.forEach(function (problem) {
                var section = make("details", "arena-sim-problem");
                section.id = "sim-problem-" + problem.problem_id;
                section.setAttribute("data-similarity-problem", problem.problem_id);
                var item = readings[problem.problem_id];
                var summary = make("summary", "h6 mb-2", problemLabel(problem));
                section.appendChild(summary);
                if (!problem.available || !item) {
                    section.appendChild(make("p", "text-body-secondary mb-3",
                        "This problem was purged: no matrix is available."));
                    holder.appendChild(section);
                    return;
                }
                var stats = make("p", "small text-body-secondary mb-1");
                stats.textContent = (item.selected ? "Selected" : "Not selected") + " · median " +
                    (item.median_score === null ? "n/a" : Matrix.formatScore(item.median_score)) +
                    " · typical size " +
                    (item.typical_size_bytes === null ? "n/a" : item.typical_size_bytes + " bytes (UTF-8)");
                section.appendChild(stats);
                section.appendChild(make("p", "small text-body-secondary mb-2",
                    Matrix.scaleNote(item.scale_state, item.median_score)));
                var wrap = make("div", "noca-sim-scroll");
                wrap.appendChild(Matrix.buildProblemMatrix(doc, {
                    participants: reading.participants,
                    cells: item.cells,
                    problemId: item.problem_id,
                    pairUrlTemplate: reading.pair_url_template,
                    medianScore: item.median_score,
                    caption: "Similarity of each pair of students on " + problemLabel(info[problem.problem_id]),
                }));
                section.appendChild(wrap);
                holder.appendChild(section);
            });
        }

        // `keepGroups` leaves the server-rendered groups as they are (first paint).
        function render(data, keepGroups) {
            payload = data;
            if (!data.reading) { return; }
            renderControls(data);
            if (!keepGroups) { renderGroups(data); }
            renderAggregate(data);
            renderProblems(data);
            if (graph) { graph.update(data); }
        }

        function pushUrl(data, replace) {
            var query = fullQuery(data.reading.parameters.query, navQuery).toString();
            var url = pagePath + (query ? "?" + query : "");
            var state = { similarity: true };
            var history = (win || window).history;
            if (replace) { history.replaceState(state, "", url); } else { history.pushState(state, "", url); }
        }

        // Fetch a reading; `query` is a URLSearchParams of the reading only.
        function request(query, historyMode) {
            seq += 1;
            var mine = seq;
            if (inflight && inflight.abort) { inflight.abort(); }
            var Abort = (win || window).AbortController;
            inflight = Abort ? new Abort() : null;
            setBusy(true);
            var url = dataUrl + "?" + fullQuery(Object.fromEntries(query), navQuery).toString();
            var init = { credentials: "same-origin", headers: { Accept: "application/json" } };
            if (inflight) { init.signal = inflight.signal; }
            return (win || window).fetch(url, init).then(function (response) {
                var type = response.headers && response.headers.get ? response.headers.get("content-type") || "" : "";
                if (response.redirected || (response.ok && type.indexOf("json") === -1)) {
                    return { kind: "login" };
                }
                if (!response.ok) {
                    return response.json().then(function (body) {
                        var detail = body && body.detail;
                        return { kind: errorKind(response.status), message: detail && detail.message };
                    }, function () { return { kind: errorKind(response.status) }; });
                }
                return response.json().then(function (body) { return { ok: true, body: body }; });
            }).then(function (result) {
                if (mine !== seq) { return; }
                setBusy(false);
                if (result.ok) {
                    clearError();
                    render(result.body);
                    if (historyMode && result.body.reading) { pushUrl(result.body, historyMode === "replace"); }
                } else {
                    showError(result.kind, result.message);
                }
            }, function (error) {
                if (mine !== seq || (error && error.name === "AbortError")) { return; }
                setBusy(false);
                showError("server");
            });
        }

        function onChange() {
            var auto = $("[data-similarity-n-auto]");
            var nInput = $("[data-similarity-n]");
            nInput.disabled = auto.checked;
            if (timer) { clearTimeout(timer); }
            // The old view no longer matches the controls until the answer lands.
            var views = $("[data-similarity-views]");
            views.setAttribute("data-stale", "true");
            views.classList.add("arena-sim-stale");
            timer = setTimeout(function () {
                request(readingQuery(selection()), "push");
            }, DEBOUNCE_MS);
        }

        function onPopState() {
            var params = new URLSearchParams((win || window).location.search);
            var query = new URLSearchParams();
            ["problems", "threshold", "n"].forEach(function (key) {
                if (params.has(key)) { query.set(key, params.get(key)); }
            });
            request(query, null);
        }

        function init() {
            var form = $("[data-similarity-controls]");
            if (!form) { return; }
            form.addEventListener("input", onChange);
            form.addEventListener("change", onChange);
            form.addEventListener("submit", function (event) { event.preventDefault(); });
            $("[data-similarity-retry]").addEventListener("click", function () {
                request(readingQuery(selection()), "push");
            });
            (win || window).addEventListener("popstate", onPopState);
        }

        return { init: init, render: render, request: request, state: function () { return payload; } };
    }

    function bind() {
        if (typeof window === "undefined") { return; }
        var root = document.querySelector("[data-similarity-report]");
        if (root) {
            var controller = create(root, window);
            controller.init();
            var blob = document.getElementById("similarity-initial");
            if (blob) {
                try {
                    controller.render(JSON.parse(blob.textContent), true);
                } catch (error) {
                    // The server-rendered groups stay as they are.
                }
            }
            root.similarityController = controller;
        }
    }

    if (typeof document !== "undefined") {
        if (document.readyState === "loading") {
            document.addEventListener("DOMContentLoaded", bind);
        } else {
            bind();
        }
    }

    return { create: create, readingQuery: readingQuery, fullQuery: fullQuery, errorKind: errorKind };
})();
