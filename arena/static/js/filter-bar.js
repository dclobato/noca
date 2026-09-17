/*
 * NOCA -- Next Online Contest Administrator
 * Copyright (c) 2026 The NOCA Authors (see AUTHORS)
 * This program is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
 */

/*
 * Summarises the secondary tier of an admin filter bar as removable chips.
 *
 * The markup is the source of truth: every control the page puts inside
 * [data-filter-more-panel] is read generically, so a page gains a filter by
 * adding the control and nothing here changes. A control is active when its
 * value differs from data-filter-default (absent means an empty default).
 *
 * This is an enhancement. Without it the tier still opens through Bootstrap's
 * collapse and still renders expanded when a filter is active; the chips add
 * one-click removal and keep the state readable while the tier is closed.
 */
document.addEventListener("DOMContentLoaded", function () {
  "use strict";

  // Replaces the onchange="this.form.submit()" the project's frontend rules ban.
  document.querySelectorAll("[data-filter-autosubmit]").forEach(function (control) {
    control.addEventListener("change", function () {
      if (control.form) {
        control.form.submit();
      }
    });
  });

  const bars = document.querySelectorAll("[data-filter-bar]");
  if (!bars.length) {
    return;
  }

  // A group is one chip for many controls: the category dropdown is a dozen
  // checkboxes that mean one filter, and a dozen chips would bury the rest.
  const groupOf = function (control) {
    const wrapper = control.closest("[data-filter-group]");
    return wrapper ? wrapper.getAttribute("data-filter-group") : null;
  };

  const defaultOf = function (control) {
    return control.getAttribute("data-filter-default") || "";
  };

  const labelOf = function (control) {
    const wrapper = control.closest("[data-filter-group]");
    if (wrapper) {
      return wrapper.getAttribute("data-filter-group");
    }
    const labelled = control.id
      ? document.querySelector('label[for="' + CSS.escape(control.id) + '"]')
      : null;
    return labelled ? labelled.textContent.trim() : control.name;
  };

  const valueOf = function (control) {
    if (control.tagName === "SELECT") {
      const option = control.options[control.selectedIndex];
      return option ? option.textContent.trim() : control.value;
    }
    return control.value;
  };

  const isActive = function (control) {
    if (control.type === "checkbox" || control.type === "radio") {
      return control.checked;
    }
    return control.value !== defaultOf(control);
  };

  const resetControl = function (control) {
    if (control.type === "checkbox" || control.type === "radio") {
      control.checked = false;
      return;
    }
    control.value = defaultOf(control);
  };

  bars.forEach(function (bar) {
    const panel = bar.querySelector("[data-filter-more-panel]");
    const chipsHost = bar.querySelector("[data-filter-chips]");
    const countBadge = bar.querySelector("[data-filter-more-count]");
    if (!panel || !chipsHost) {
      return;
    }

    const controls = panel.querySelectorAll("select, input");

    const buildChip = function (label, value, members) {
      const chip = document.createElement("span");
      chip.className = "arena-filter-chip";

      const text = document.createElement("span");
      const name = document.createElement("span");
      name.className = "arena-filter-chip-label";
      name.textContent = label + ": ";
      text.appendChild(name);
      text.appendChild(document.createTextNode(value));
      chip.appendChild(text);

      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "arena-filter-chip-remove";
      remove.setAttribute("aria-label", "Remove filter " + label + ": " + value);

      const icon = document.createElement("span");
      icon.className = "material-symbols-outlined";
      icon.setAttribute("aria-hidden", "true");
      icon.textContent = "close";
      remove.appendChild(icon);

      remove.addEventListener("click", function () {
        members.forEach(resetControl);
        // Re-filtering from page 1: the removed filter's page number rarely
        // survives a wider result set, and a stale ?page= reads as an empty list.
        const page = bar.querySelector('[name="page"]');
        if (page) {
          page.value = "1";
        }
        bar.submit();
      });

      chip.appendChild(remove);
      return chip;
    };

    const render = function () {
      chipsHost.replaceChildren();

      const grouped = new Map();
      const chips = [];

      controls.forEach(function (control) {
        if (!control.name || !isActive(control)) {
          return;
        }
        const group = groupOf(control);
        if (group) {
          if (!grouped.has(group)) {
            grouped.set(group, []);
          }
          grouped.get(group).push(control);
          return;
        }
        chips.push(buildChip(labelOf(control), valueOf(control), [control]));
      });

      grouped.forEach(function (members, group) {
        const value =
          members.length === 1 ? valueOf(members[0]) : String(members.length) + " selected";
        chips.push(buildChip(group, value, members));
      });

      chips.forEach(function (chip) {
        chipsHost.appendChild(chip);
      });

      if (countBadge) {
        countBadge.textContent = String(chips.length);
        countBadge.classList.toggle("d-none", chips.length === 0);
      }
    };

    render();
  });
});
