//  NOCA -- Next Online Contest Administrator
//  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
//  This program is distributed in the hope that it will be useful,
//  but WITHOUT ANY WARRANTY; without even the implied warranty of
//  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.


(function (root) {
  "use strict";

  function watchState(win, doc, client) {
    win.setInterval(function () {
      if (!doc.hidden && client.hasSecret()) {
        client.refreshFromWatch();
      }
    }, 5000);
  }

  function renderNotice(element, projection) {
    if (!element) return;
    var notice = projection && projection.restart_notice || "";
    if (element.textContent !== notice) element.textContent = notice;
    element.hidden = !notice;
  }

  function loadScopes(win, root, doc, select) {
    return win.fetch(root.getAttribute("data-meta-url"), {
      headers: { Accept: "application/json" },
      cache: "no-store",
    }).then(function (response) {
      return response.ok ? response.json() : null;
    }).then(function (meta) {
      if (!meta || !meta.sites) return;
      meta.sites.forEach(function (site) {
        var option = doc.createElement("option");
        option.value = site.site_id;
        option.textContent = site.name;
        select.appendChild(option);
      });
      var initial = root.getAttribute("data-initial-scope");
      select.value = !initial || initial === "global" ? "" : initial;
    }).catch(function () {
      // The global control panel can still run without the site list.
    });
  }

  root.NocaControlRejudge = { watchState: watchState, renderNotice: renderNotice, loadScopes: loadScopes };
})(typeof globalThis === "object" ? globalThis : this);
