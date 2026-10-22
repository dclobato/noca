/*
 * NOCA -- Next Online Contest Administrator
 * Copyright (c) 2026 The NOCA Authors (see AUTHORS)
 * This program is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
 */

/*
 * Badge holders modal (users/_badge_holders_modal.html).
 *
 * Every open fetches the clicked badge's holders.json again, so each open is a
 * fresh server-side draw. The server already filtered the holders for this
 * viewer; this script only renders them, with textContent and attributes,
 * never innerHTML. A response that arrives after another badge was opened is
 * discarded.
 */
(function () {
    "use strict";

    const modal = document.getElementById("arena-badge-holders-modal");
    if (!modal) {
        return;
    }

    const title = modal.querySelector("[data-badge-title]");
    const image = modal.querySelector("[data-badge-image]");
    const description = modal.querySelector("[data-badge-description]");
    const share = modal.querySelector("[data-badge-share]");
    const status = modal.querySelector("[data-badge-status]");
    const section = modal.querySelector("[data-badge-holders-section]");
    const list = modal.querySelector("[data-badge-holders]");
    let currentRequest = 0;

    function showStatus(message) {
        status.textContent = message;
        status.hidden = false;
        section.hidden = true;
    }

    function reset(trigger) {
        const label = trigger ? trigger.querySelector(".arena-badge-trigger-label") : null;
        title.textContent = label ? label.textContent.trim() : "Badge";
        image.hidden = true;
        image.removeAttribute("src");
        description.textContent = "";
        share.hidden = true;
        share.textContent = "";
        list.replaceChildren();
        showStatus("Loading…");
    }

    function holderItem(holder) {
        const link = document.createElement("a");
        link.href = holder.profile_url;
        link.className = "arena-badge-holder";
        link.title = holder.name;

        const avatar = document.createElement("img");
        avatar.src = holder.avatar_url;
        avatar.alt = holder.name;
        avatar.width = 64;
        avatar.height = 64;
        avatar.loading = "lazy";
        avatar.className = "rounded-circle object-fit-cover";
        link.appendChild(avatar);

        const item = document.createElement("li");
        item.appendChild(link);
        return item;
    }

    function render(data) {
        title.textContent = data.badge.label;
        image.src = data.badge.image_url;
        image.hidden = false;
        description.textContent = data.badge.description;
        if (data.share_label) {
            share.textContent = `${data.share_label} of active Arena users hold this badge.`;
            share.hidden = false;
        }
        if (data.holders.length === 0) {
            showStatus("No holders to display.");
            return;
        }
        list.replaceChildren(...data.holders.map(holderItem));
        status.hidden = true;
        section.hidden = false;
    }

    async function load(url, request) {
        try {
            const response = await fetch(url, {
                headers: { Accept: "application/json" },
                credentials: "same-origin",
                cache: "no-store",
            });
            if (request !== currentRequest) {
                return;
            }
            // A guest gets 401; an account that fails a gate is logged out with a
            // redirect, which fetch follows to the login page.
            if (response.status === 401 || response.redirected) {
                showStatus("Your session has expired. Sign in again to see the holders.");
                return;
            }
            if (!response.ok) {
                showStatus("The holders could not be loaded. Try again later.");
                return;
            }
            const data = await response.json();
            if (request === currentRequest) {
                render(data);
            }
        } catch {
            if (request === currentRequest) {
                showStatus("The holders could not be loaded. Try again later.");
            }
        }
    }

    modal.addEventListener("show.bs.modal", (event) => {
        const trigger = event.relatedTarget;
        currentRequest += 1;
        reset(trigger);
        const url = trigger ? trigger.dataset.badgeHoldersUrl : null;
        if (url) {
            load(url, currentRequest);
        } else {
            showStatus("The holders could not be loaded. Try again later.");
        }
    });
})();
