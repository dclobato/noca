//  NOCA -- Next Online Contest Administrator
//  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
//  This program is distributed in the hope that it will be useful,
//  but WITHOUT ANY WARRANTY; without even the implied warranty of
//  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

(() => {
  "use strict";

  const confirmation = document.querySelector("form[data-judging-fix]");
  if (!confirmation) {
    return;
  }
  const base = confirmation.dataset.judgingBase.replace(/\/judgment$/, "");

  function isFixForm(form) {
    if (!(form instanceof HTMLFormElement) || form === confirmation || form.method !== "post") {
      return false;
    }
    const target = new URL(form.action, document.baseURI);
    return target.origin === location.origin && target.pathname.startsWith(base + "/")
      && ![base + "/validator", base + "/checker"].includes(target.pathname);
  }

  confirmation.addEventListener("submit", (event) => event.preventDefault());
  document.addEventListener("submit", (event) => {
    if (isFixForm(event.target) && !confirmation.reportValidity()) {
      event.preventDefault();
      event.stopImmediatePropagation();
    }
  }, true);
  document.addEventListener("formdata", (event) => {
    if (isFixForm(event.target)) {
      new FormData(confirmation).forEach((value, key) => event.formData.set(key, value));
    }
  }, true);
})();
