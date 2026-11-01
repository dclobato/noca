#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Hard cut of the ``/c/{slug}/runs`` family to ``/c/{slug}/submissions`` (#371).

The rename keeps no redirect and no alias: the old addresses must answer 404,
the new ones must resolve to the renamed handlers, the failure-recovery paths
must not fall into the ``{submission_id}`` patterns, and the guards each route
had before the rename must travel with it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.routing import Match

import web.main as web_main
from web.services.sse_limits import enforce_submissions_events_slots
from web.services.user_read_rate_limit import web_user_read_rate_limit

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SUBMISSION_ID = "11111111-2222-3333-4444-555555555555"


def _match(method: str, path: str) -> Any | None:
    """Return the route the app router picks for a request, mirroring its order."""
    scope = {"type": "http", "method": method, "path": path, "headers": []}
    for route in web_main.app.routes:
        matched, _ = route.matches(scope)
        if matched == Match.FULL:
            return route
    return None


def _guards(route: APIRoute) -> set[Any]:
    return {dependency.dependency for dependency in route.dependencies}


def test_no_route_is_registered_under_the_old_runs_prefix() -> None:
    """No endpoint may answer below ``/c/{slug}/runs`` anymore."""
    offenders = [route.path for route in web_main.app.routes if "/runs" in getattr(route, "path", "")]
    assert offenders == []


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/c/demo/runs/"),
        ("GET", "/c/demo/runs"),
        ("GET", "/c/demo/runs/list"),
        ("GET", "/c/demo/runs/events"),
        ("POST", "/c/demo/runs/submit"),
    ],
)
def test_old_urls_answer_404(method: str, path: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The hard cut is loud: every old address 404s instead of redirecting."""
    monkeypatch.setattr(web_main.app.state, "auth_service", None, raising=False)
    client = TestClient(web_main.app, raise_server_exceptions=False)
    response = client.request(method, path)
    assert response.status_code == 404


@pytest.mark.parametrize(
    ("method", "path", "name"),
    [
        ("GET", "/c/demo/submissions/", "contest_submissions"),
        ("GET", "/c/demo/submissions/list", "contest_submissions_list"),
        ("GET", "/c/demo/submissions/language-info", "contest_submissions_language_info"),
        ("GET", "/c/demo/submissions/events", "contest_submissions_events"),
        ("POST", "/c/demo/submissions/submit", "contest_submissions_submit"),
        ("POST", f"/c/demo/submissions/{_SUBMISSION_ID}/override", "submission_override_post"),
        ("GET", f"/c/demo/submissions/{_SUBMISSION_ID}/judging-history", "submission_judging_history"),
        ("GET", "/c/demo/submissions/failures", "failure_recovery_list"),
        ("POST", "/c/demo/submissions/failures/prepare", "failure_recovery_prepare"),
        ("GET", "/c/demo/submissions/failures/batches/42", "failure_recovery_batch"),
        ("POST", "/c/demo/submissions/failures/batches/42/confirm", "failure_recovery_confirm"),
        ("POST", "/c/demo/submissions/failures/batches/42/cancel", "failure_recovery_cancel"),
    ],
)
def test_new_urls_resolve_to_the_renamed_handlers(method: str, path: str, name: str) -> None:
    """Each canonical address routes to exactly the renamed handler."""
    route = _match(method, path)
    assert route is not None, f"{method} {path} matched no route"
    assert route.name == name


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/c/demo/submissions/failures"),
        ("POST", "/c/demo/submissions/failures/prepare"),
        ("GET", "/c/demo/submissions/failures/batches/42"),
        ("POST", "/c/demo/submissions/failures/batches/42/confirm"),
    ],
)
def test_failure_recovery_paths_never_collapse_into_a_submission_id_route(method: str, path: str) -> None:
    """``/failures/...`` is static and must win over the ``{submission_id}/...`` patterns."""
    route = _match(method, path)
    assert route is not None
    assert route.name is not None and route.name.startswith("failure_recovery")
    assert "{submission_id}" not in route.path


def test_renamed_routes_keep_their_guard_dependencies() -> None:
    """Rate-limit and SSE-slot guards travel with the renamed routes."""
    by_name = {route.name: route for route in web_main.app.routes if isinstance(route, APIRoute) and route.name}
    for name in ("contest_submissions", "contest_submissions_list", "contest_submissions_language_info"):
        assert web_user_read_rate_limit in _guards(by_name[name]), name
    assert enforce_submissions_events_slots in _guards(by_name["contest_submissions_events"])
    assert web_user_read_rate_limit in _guards(by_name["submission_judging_history"])


def test_user_visible_labels_use_submission_terminology() -> None:
    """Screens in scope say Submissions, never Run/Runs (#371)."""
    nav = (_REPO_ROOT / "web/template/_partials/_contest_nav.html").read_text()
    assert "nav_item('contest_submissions', 'terminal', 'Submissions')" in nav

    counters = (_REPO_ROOT / "web/template/admin/counters.html").read_text()
    assert "chart-counters-submissions" in counters
    assert '"category": "Submissions"' in counters
    assert 'aria-label="Submissions stacked chart"' in counters
    assert "counters.submissions." in counters

    stats = (_REPO_ROOT / "web/template/admin/stats.html").read_text()
    assert "No judged submissions yet" in stats

    records = (_REPO_ROOT / "renderer/templates/contest_records.html").read_text()
    assert "Submission ID" in records
    assert "Run ID" not in records

    charts = (_REPO_ROOT / "shared/static/js/reports-charts.js").read_text()
    assert "chart-submissions-dist" in charts
    assert "chart-submissions-time" in charts
    assert "submissions_pie" in charts
    assert "runs_pie" not in charts
    assert "chart-runs-" not in charts
