// NOCA -- Next Online Contest Administrator
// Copyright (c) 2026 The NOCA Authors (see AUTHORS)
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

// The single home of the `data-import-progress` enhancement: a form carrying
// the attribute is sent through XMLHttpRequest -- the one web API that
// reports real upload progress -- instead of a native navigation, so the
// author importing a problem package watches the upload advance, then an
// indeterminate processing state, and a refused import comes back as an
// inline alert with the form ready for another attempt. Without this script
// the form posts natively and the server answers with its usual redirect
// plus flash.
//
// The listener is delegated on the document, matching submit-once.js, so a
// form swapped in later keeps it with no per-page wiring. It lives on
// `submit`, never on a click, so the browser's own validation of the
// required file field runs first. Labels come from `data-label-*`
// attributes on the form, with the English defaults below. The file field
// is never named: `new FormData(form)` carries whatever the form carries.
//
// The status region lives OUTSIDE the form, referenced by id through the
// form's `data-import-progress-region` attribute. The form carries
// `aria-busy` during the attempt, and a live region inside a busy ancestor
// may have its announcements deferred by assistive technology until the
// busy ends -- exactly when they no longer matter. The region holds the
// bar, the processing spinner, the status text, the error alert slot and
// the Cancel button, which aborts the upload and reports a cancelled
// state instead of a network error. Once the upload completes, cancellation
// is unavailable because aborting the request cannot stop server processing.
//
// Contract with the server:
//   * Request: POST multipart to the form's `action` with
//     `X-Requested-With: XMLHttpRequest` and `Accept: application/json`.
//   * `{"ok": true, "redirect_to": "<url>"}` navigates.
//   * `{"ok": false, "errors": [...]}` (422 or 413) renders the errors
//     inline and re-enables the form.
//   * A non-JSON 413 (an edge proxy page, whose ceiling is not the
//     application's) names the upload limit; any other non-JSON answer (a
//     login page, an HTML error) is a generic failure. The page is never
//     left stuck in "importing".
//
// Four deliberate details:
//   * `FormData` is built before the controls are disabled, because a
//     disabled control is not collected.
//   * Only the controls this script disabled are re-enabled -- they carry a
//     `data-import-progress-disabled` mark. A form rendered with disabled
//     controls (a locked contest) survives `pageshow` untouched.
//   * Percent announcements through the polite live region are throttled to
//     a new ten-percent bucket or half a second, so a fast connection does
//     not flood a screen reader; the bar itself follows every event.
//   * `pageshow` restores every form, because the back button serves this
//     page from the bfcache with the DOM exactly as it was left -- busy.

(() => {
  "use strict";

  const ANNOUNCE_MS = 500;
  const ANNOUNCE_STEP = 10;

  const DEFAULTS = {
    uploading: "Uploading… {percent}%",
    processing: "Processing and validating the package…",
    networkError: "The upload could not reach the server. Check your connection and try again.",
    genericError: "The import could not be completed. Reload the page and try again.",
    tooLarge:
      "The package is too large for this upload path. The application accepts up to 256 MiB, " +
      "but a proxy between you and the server may enforce a smaller limit.",
    cancel: "Cancel upload",
    cancelled: "Upload cancelled.",
  };

  const labelsOf = (form) => ({
    uploading: form.dataset.labelUploading || DEFAULTS.uploading,
    processing: form.dataset.labelProcessing || DEFAULTS.processing,
    networkError: form.dataset.labelNetworkError || DEFAULTS.networkError,
    genericError: form.dataset.labelGenericError || DEFAULTS.genericError,
    tooLarge: form.dataset.labelTooLarge || DEFAULTS.tooLarge,
    cancel: form.dataset.labelCancel || DEFAULTS.cancel,
    cancelled: form.dataset.labelCancelled || DEFAULTS.cancelled,
  });

  const uploadingText = (template, percent) => {
    if (percent === null) {
      return template.replace(/\s*\{percent\}\s*%/, "").replace("{percent}", "").trimEnd();
    }
    return template.replace("{percent}", String(percent));
  };

  const partsOf = (form) => {
    const region = form.dataset.importProgressRegion
      ? document.getElementById(form.dataset.importProgressRegion)
      : null;
    if (!region) return null;
    return {
      region,
      barWrap: region.querySelector("[data-import-progress-bar-wrap]"),
      bar: region.querySelector("[data-import-progress-bar]"),
      spinner: region.querySelector("[data-import-progress-spinner]"),
      text: region.querySelector("[data-import-progress-status-text]"),
      alert: region.querySelector("[data-import-progress-alert]"),
      cancel: region.querySelector("[data-import-progress-cancel]"),
    };
  };

  const submitControlsOf = (form) => {
    const owned = form.id ? document.querySelectorAll(`[form="${CSS.escape(form.id)}"]`) : [];
    return Array.from(form.elements)
      .concat(Array.from(owned))
      .filter((element) => element.type === "submit");
  };

  const stateByForm = new WeakMap();

  const restoreForm = (form, parts) => {
    delete form.dataset.importProgressBusy;
    form.removeAttribute("aria-busy");
    if (form.dataset.importProgressHidden === "true") {
      delete form.dataset.importProgressHidden;
      form.hidden = false;
    }
    for (const control of submitControlsOf(form)) {
      if (control.dataset.importProgressDisabled === "true") {
        delete control.dataset.importProgressDisabled;
        control.disabled = false;
      }
    }
    stateByForm.delete(form);
    if (!parts) return;
    parts.region.hidden = true;
    if (parts.barWrap) parts.barWrap.classList.remove("d-none");
    if (parts.bar) {
      parts.bar.style.width = "0%";
      parts.bar.setAttribute("aria-valuenow", "0");
    }
    if (parts.spinner) parts.spinner.classList.add("d-none");
    if (parts.text) parts.text.textContent = "";
    if (parts.alert) {
      parts.alert.replaceChildren();
      parts.alert.hidden = true;
    }
    if (parts.cancel) parts.cancel.hidden = true;
  };

  const fail = (form, parts, messages) => {
    restoreForm(form, parts);
    if (!parts || !parts.alert) return;
    parts.region.hidden = false;
    if (parts.barWrap) parts.barWrap.classList.add("d-none");
    if (parts.spinner) parts.spinner.classList.add("d-none");
    if (parts.text) parts.text.textContent = "";
    const box = document.createElement("div");
    box.className = "alert alert-danger py-2 small";
    box.setAttribute("role", "alert");
    box.tabIndex = -1;
    if (messages.length === 1) {
      box.textContent = messages[0];
    } else {
      const list = document.createElement("ul");
      list.className = "mb-0";
      for (const message of messages) {
        const item = document.createElement("li");
        item.textContent = message;
        list.appendChild(item);
      }
      box.appendChild(list);
    }
    parts.alert.appendChild(box);
    parts.alert.hidden = false;
    box.focus();
  };

  const reportCancelled = (form, parts, labels) => {
    restoreForm(form, parts);
    if (!parts) return;
    parts.region.hidden = false;
    if (parts.barWrap) parts.barWrap.classList.add("d-none");
    if (parts.spinner) parts.spinner.classList.add("d-none");
    if (parts.text) parts.text.textContent = labels.cancelled;
    const fileInput = form.querySelector('input[type="file"]');
    if (fileInput) fileInput.focus();
  };

  const finish = (form, parts, labels, xhr) => {
    const contentType = xhr.getResponseHeader("Content-Type") || "";
    if (contentType.includes("application/json")) {
      let payload = null;
      try {
        payload = JSON.parse(xhr.responseText);
      } catch {
        payload = null;
      }
      if (payload && payload.ok === true && typeof payload.redirect_to === "string" && payload.redirect_to) {
        window.location.assign(payload.redirect_to);
        return;
      }
      if (payload && payload.ok === false) {
        const errors = Array.isArray(payload.errors)
          ? payload.errors.filter((message) => typeof message === "string" && message)
          : [];
        fail(form, parts, errors.length ? errors : [labels.genericError]);
        return;
      }
      fail(form, parts, [labels.genericError]);
      return;
    }
    if (xhr.status === 413) {
      fail(form, parts, [labels.tooLarge]);
      return;
    }
    fail(form, parts, [labels.genericError]);
  };

  document.addEventListener("submit", (event) => {
    const form = event.target.closest("form[data-import-progress]");
    if (!form || event.defaultPrevented) return;
    if (form.dataset.importProgressBusy === "true") {
      event.preventDefault();
      return;
    }
    event.preventDefault();
    const labels = labelsOf(form);
    const parts = partsOf(form);
    const body = new FormData(form);
    const formHadFocus = form.contains(document.activeElement);

    form.dataset.importProgressBusy = "true";
    form.setAttribute("aria-busy", "true");
    for (const control of submitControlsOf(form)) {
      if (control.disabled) continue;
      control.dataset.importProgressDisabled = "true";
      control.disabled = true;
    }
    const state = {
      lastAt: 0,
      lastBucket: -1,
      indeterminate: false,
      cancelled: false,
      uploadComplete: false,
      xhr: null,
    };
    stateByForm.set(form, state);

    if (parts) {
      if (!form.hidden) {
        form.dataset.importProgressHidden = "true";
        form.hidden = true;
      }
      if (parts.alert) {
        parts.alert.replaceChildren();
        parts.alert.hidden = true;
      }
      if (parts.barWrap) parts.barWrap.classList.remove("d-none");
      if (parts.bar) {
        parts.bar.style.width = "0%";
        parts.bar.setAttribute("aria-valuenow", "0");
      }
      if (parts.spinner) parts.spinner.classList.add("d-none");
      if (parts.text) parts.text.textContent = uploadingText(labels.uploading, 0);
      parts.region.hidden = false;
    }

    const xhr = new XMLHttpRequest();
    state.xhr = xhr;
    xhr.open("POST", form.action);
    xhr.setRequestHeader("X-Requested-With", "XMLHttpRequest");
    xhr.setRequestHeader("Accept", "application/json");

    if (parts && parts.cancel) {
      parts.cancel.textContent = labels.cancel;
      parts.cancel.hidden = false;
      if (formHadFocus) parts.cancel.focus();
      parts.cancel.onclick = () => {
        if (state.uploadComplete) return;
        state.cancelled = true;
        xhr.abort();
      };
    }

    xhr.upload.onprogress = (progress) => {
      if (!parts) return;
      if (progress.lengthComputable && progress.total > 0) {
        const percent = Math.min(100, Math.floor((progress.loaded / progress.total) * 100));
        if (parts.bar) {
          parts.bar.style.width = `${percent}%`;
          parts.bar.setAttribute("aria-valuenow", String(percent));
        }
        const now = Date.now();
        const bucket = Math.floor(percent / ANNOUNCE_STEP);
        if (parts.text && (bucket !== state.lastBucket || now - state.lastAt >= ANNOUNCE_MS)) {
          parts.text.textContent = uploadingText(labels.uploading, percent);
          state.lastBucket = bucket;
          state.lastAt = now;
        }
      } else if (!state.indeterminate) {
        state.indeterminate = true;
        if (parts.bar) {
          parts.bar.style.width = "100%";
          parts.bar.removeAttribute("aria-valuenow");
        }
        if (parts.text) parts.text.textContent = uploadingText(labels.uploading, null);
      }
    };

    xhr.upload.onload = () => {
      state.uploadComplete = true;
      if (!parts) return;
      const cancelHadFocus = parts.cancel && document.activeElement === parts.cancel;
      if (parts.cancel) {
        parts.cancel.hidden = true;
        parts.cancel.onclick = null;
      }
      if (parts.barWrap) parts.barWrap.classList.add("d-none");
      if (parts.spinner) parts.spinner.classList.remove("d-none");
      if (parts.text) {
        parts.text.textContent = labels.processing;
        if (cancelHadFocus) {
          parts.text.tabIndex = -1;
          parts.text.focus();
        }
      }
    };

    xhr.onload = () => finish(form, parts, labels, xhr);
    xhr.onerror = () => fail(form, parts, [labels.networkError]);
    xhr.onabort = () => {
      if (state.cancelled) {
        reportCancelled(form, parts, labels);
      } else {
        fail(form, parts, [labels.networkError]);
      }
    };

    xhr.send(body);
  });

  window.addEventListener("pageshow", () => {
    for (const form of document.querySelectorAll("form[data-import-progress]")) {
      restoreForm(form, partsOf(form));
    }
  });
})();
