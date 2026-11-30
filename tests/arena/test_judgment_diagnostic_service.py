#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Participant diagnostic filtering for historical infrastructure failures."""

from datetime import UTC, datetime

from arena.services.judgment_diagnostic_service import participant_judgment_diagnostics


def test_hides_historical_traceback_and_incident_signature() -> None:
    """Internal messages are replaced with one safe participant-facing note."""
    visible = participant_judgment_diagnostics(
        compile_log="Internal judge error during compilation: Docker unavailable",
        error_message=("Internal judge error: EncryptedString: SecretsManager has not been initialised\nTraceback ..."),
        held_at=None,
    )
    assert visible.compile_log is None
    assert visible.error_message == "Judging is temporarily unavailable. An administrator has been notified."


def test_preserves_real_compiler_output_with_similar_words() -> None:
    """Contestant compiler output is not hidden by broad keyword matching."""
    visible = participant_judgment_diagnostics(
        compile_log="main.c:1: error: Docker is an undeclared identifier",
        error_message=None,
        held_at=None,
    )
    assert visible.compile_log == "main.c:1: error: Docker is an undeclared identifier"
    assert visible.error_message is None


def test_held_judgment_has_safe_waiting_message() -> None:
    """A held attempt exposes no old compile or worker diagnostics."""
    visible = participant_judgment_diagnostics(
        compile_log="syntax error",
        error_message="details",
        held_at=datetime.now(UTC),
    )
    assert visible.compile_log is None
    assert visible.error_message == "Judging is waiting for administrator repair. No verdict has been assigned."


def test_a_checker_internal_failure_replaces_the_staff_summary() -> None:
    """An output checker's failure summary is replaced; real compiler output stays (#15)."""
    visible = participant_judgment_diagnostics(
        compile_log="main.c:1: warning: unused variable",
        error_message="The output checker reported a contract error (exit code 3).",
        held_at=None,
        checker_internal_failure=True,
    )
    assert visible.compile_log == "main.c:1: warning: unused variable"
    assert visible.error_message == (
        "An internal judging error stopped this submission from being judged. No verdict has been assigned."
    )


def test_a_checker_message_is_kept_without_the_flag() -> None:
    """The flag, not the text, decides: the caller passes it only for viewers without authority."""
    visible = participant_judgment_diagnostics(
        compile_log=None,
        error_message="The output checker reported a contract error (exit code 3).",
        held_at=None,
    )
    assert visible.error_message == "The output checker reported a contract error (exit code 3)."
