//  NOCA -- Next Online Contest Administrator
//  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
//  This program is distributed in the hope that it will be useful,
//  but WITHOUT ANY WARRANTY; without even the implied warranty of
//  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.


(function (root) {
  "use strict";

  function createJudgingUpdates(doc, container, list) {
    var entries = new Map();

    function render(snapshot) {
      if (!container || !list) return;
      var next = snapshot.judging_updates || [];
      container.hidden = next.length === 0;
      var active = new Set(next.map(function (update) { return update.id; }));
      entries.forEach(function (item, id) {
        if (!active.has(id)) {
          list.removeChild(item);
          entries.delete(id);
        }
      });
      // Reuse the retained nodes so polling doesn't announce the same updates.
      next.forEach(function (update, index) {
        var item = entries.get(update.id);
        if (!item) {
          item = doc.createElement("li");
          item.className = "animator-events-item";
          var time = doc.createElement("span");
          time.className = "animator-events-time";
          time.textContent = update.time;
          var message = doc.createElement("span");
          message.className = "animator-events-text animator-judging-message";
          message.textContent = [update.problems, update.status, update.actor, update.reason].filter(Boolean).join(" · ");
          message.title = message.textContent;
          item.append(time, message);
          entries.set(update.id, item);
        }
        var position = list.children[index] || null;
        if (position !== item) list.insertBefore(item, position);
      });
    }

    return { render: render };
  }

  function markColumns(doc, header, rows, problems, activeLabels) {
    if (!header || !rows) return;
    var labels = new Set(activeLabels || []);
    var problemIds = new Set(problems.filter(function (problem) {
      return labels.has(problem.label);
    }).map(function (problem) {
      return String(problem.problemId);
    }));

    header.querySelectorAll("[data-problem-id]").forEach(function (column) {
      var active = problemIds.has(column.getAttribute("data-problem-id"));
      column.classList.toggle("noca-rejudging-column", active);
      var status = column.querySelector(".noca-rejudging-label");
      if (active && !status) {
        status = doc.createElement("span");
        status.className = "noca-rejudging-label";
        status.textContent = "Rejudging";
        column.appendChild(status);
      } else if (!active && status) {
        status.remove();
      }
    });
    rows.querySelectorAll("[data-problem-id]").forEach(function (cell) {
      cell.classList.toggle("noca-rejudging-column", problemIds.has(cell.getAttribute("data-problem-id")));
    });
  }

  var api = { createJudgingUpdates: createJudgingUpdates, markColumns: markColumns };
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.NocaAnimatorJudgingUpdates = api;
})(typeof globalThis === "object" ? globalThis : this);
