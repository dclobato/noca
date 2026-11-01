// NOCA -- Next Online Contest Administrator
// Copyright (c) 2026 The NOCA Authors (see AUTHORS)
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

(function () {
  function parseVerdictEvent(rawData) {
    if (rawData === 'ping') return null;

    try {
      var payload = JSON.parse(rawData);
      if (!payload || payload.kind !== 'verdict-update') return null;
      return payload;
    } catch (err) {
      return null;
    }
  }

  function closeSubmissionAlert(alert) {
    if (!alert || alert.getAttribute('data-dismissed') === 'true') return;

    alert.setAttribute('data-dismissed', 'true');
    if (window.bootstrap && window.bootstrap.Alert) {
      window.bootstrap.Alert.getOrCreateInstance(alert).close();
      return;
    }
    alert.remove();
  }

  function initializeSubmissionAlert() {
    var alert = document.querySelector('[data-verdict-submission-id]');
    if (!alert) return null;

    var delay = Number.parseInt(alert.getAttribute('data-auto-dismiss-ms'), 10);
    if (Number.isFinite(delay) && delay >= 0) {
      window.setTimeout(function () {
        closeSubmissionAlert(alert);
      }, delay);
    }
    return alert;
  }

  function dismissAlertForVerdict(alert, eventPayload) {
    if (!alert || !eventPayload || !eventPayload.submission_id) return;
    if (alert.getAttribute('data-verdict-submission-id') !== eventPayload.submission_id) return;
    closeSubmissionAlert(alert);
  }

  function getWrapper() {
    return document.getElementById('submissions-list-wrapper');
  }

  function wrapperAcceptsPE(wrapper) {
    return !!wrapper && wrapper.getAttribute('data-accept-pe') === 'true';
  }

  function getTopMarker(wrapper) {
    if (!wrapper) return null;
    var row = wrapper.querySelector('tbody tr[id]');
    if (!row) return null;
    return {
      submissionId: row.id || '',
      status: row.getAttribute('data-judgment-status') || '',
      autojudge: row.getAttribute('data-autojudge') || '',
      finalVerdict: row.getAttribute('data-final-verdict') || ''
    };
  }

  function showNotice(message) {
    var notice = document.getElementById('submissions-sse-notice');
    if (!notice || !message) return;

    notice.textContent = message;
    notice.classList.remove('d-none');

    if (notice._hideTimer) {
      window.clearTimeout(notice._hideTimer);
    }
    notice._hideTimer = window.setTimeout(function () {
      notice.classList.add('d-none');
      notice.textContent = '';
    }, 6000);
  }

  function describeTopChange(previousMarker, nextMarker) {
    if (!previousMarker || !nextMarker) return '';

    if (previousMarker.submissionId !== nextMarker.submissionId) {
      if (nextMarker.finalVerdict) {
        return 'A newer judged submission is now at the top of the submissions list.';
      }
      return 'A newer submission is now at the top of the submissions list.';
    }

    if (!previousMarker.finalVerdict && nextMarker.finalVerdict) {
      return 'The top submission received final verdict ' + nextMarker.finalVerdict + '.';
    }

    if (previousMarker.autojudge !== nextMarker.autojudge && nextMarker.autojudge) {
      return 'The top submission received autojudge verdict ' + nextMarker.autojudge + '.';
    }

    if (previousMarker.status !== nextMarker.status && nextMarker.status === 'DONE') {
      return 'The top submission finished judging.';
    }

    return '';
  }

  function isAcceptedVerdict(verdict, acceptPE) {
    return verdict === 'AC' || (verdict === 'PE' && acceptPE);
  }

  function findAcceptedVisibleRow(wrapper, eventPayload) {
    if (!wrapper || !eventPayload || !eventPayload.team_id || !eventPayload.problem_id || !eventPayload.verdict) {
      return null;
    }

    var rows = wrapper.querySelectorAll('tbody tr[data-team-id][data-problem-id][data-final-verdict]');
    for (var i = 0; i < rows.length; i += 1) {
      var row = rows[i];
      if (row.getAttribute('data-team-id') !== eventPayload.team_id) continue;
      if (row.getAttribute('data-problem-id') !== eventPayload.problem_id) continue;
      if (row.getAttribute('data-final-verdict') !== eventPayload.verdict) continue;
      return row;
    }

    return null;
  }

  function dispatchAcceptedVisible(wrapper, eventPayload) {
    var acceptPE = wrapperAcceptsPE(wrapper);
    if (!eventPayload || !isAcceptedVerdict(eventPayload.verdict, acceptPE)) return;

    var row = findAcceptedVisibleRow(wrapper, eventPayload);
    if (!row) return;

    document.dispatchEvent(new CustomEvent('submissions:accepted-visible', {
      detail: {
        submissionId: row.id || '',
        teamId: eventPayload.team_id,
        problemId: eventPayload.problem_id,
        verdict: eventPayload.verdict,
        updateKind: eventPayload.update_kind || null
      }
    }));
  }

  var submissionAlert = initializeSubmissionAlert();
  var wrapper = getWrapper();
  if (!wrapper) return;

  var sseUrl = wrapper.getAttribute('data-sse-url');
  if (!sseUrl || !window.EventSource) return;

  var pendingTopMarker = null;
  var pendingEvents = [];
  var refreshInFlight = false;

  function onVerdictMessage(e) {
    var parsedEvent = parseVerdictEvent(e.data);
    if (!parsedEvent) return;

    dismissAlertForVerdict(submissionAlert, parsedEvent);
    document.dispatchEvent(new CustomEvent('submissions:verdict-received', { detail: parsedEvent }));

    var currentWrapper = getWrapper();
    if (!currentWrapper) return;

    pendingEvents.push(parsedEvent);
    if (refreshInFlight) return;

    pendingTopMarker = getTopMarker(currentWrapper);
    refreshInFlight = true;
    htmx.trigger(currentWrapper, 'verdict-update');
  }

  // NocaSse leaves transient failures to the browser's own reconnection and
  // handles the one case it never retries -- a refused connection (429 from
  // the SSE lease), which it surfaces and retries with backoff. On recovery
  // the list is refreshed once, since verdicts may have landed meanwhile.
  if (window.NocaSse) {
    NocaSse.open(sseUrl, {
      onMessage: onVerdictMessage,
      onRecovered: function () {
        var currentWrapper = getWrapper();
        if (currentWrapper) htmx.trigger(currentWrapper, 'verdict-update');
      }
    });
  } else {
    new EventSource(sseUrl).onmessage = onVerdictMessage;
  }

  document.addEventListener('htmx:afterSwap', function (evt) {
    if (!evt.detail || !evt.detail.target || evt.detail.target.id !== 'submissions-list-wrapper') return;

    var nextMarker = getTopMarker(evt.detail.target);
    var message = describeTopChange(pendingTopMarker, nextMarker);
    for (var i = 0; i < pendingEvents.length; i += 1) {
      dispatchAcceptedVisible(evt.detail.target, pendingEvents[i]);
    }
    pendingTopMarker = null;
    pendingEvents = [];
    refreshInFlight = false;
    if (message) {
      showNotice(message);
    }
  });
})();
