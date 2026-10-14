#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

from shared.services.output_limit_advisory import ResolvedOutputLimit, output_limit_advisories


def assess(
    sizes: list[int | None],
    limits: list[ResolvedOutputLimit],
    *,
    ceiling: int = 64 * 1024 * 1024,
    interactive: bool = False,
) -> tuple[str, ...]:
    return tuple(
        warning.message
        for warning in output_limit_advisories(
            sizes,
            limits,
            global_ceiling_bytes=ceiling,
            interactive=interactive,
        )
    )


def test_warns_at_limit_and_recommends_25_percent_headroom() -> None:
    messages = assess([1024], [ResolvedOutputLimit(None, 1024)])
    assert len(messages) == 1
    assert "1024 bytes (1.00 KiB)" in messages[0]
    assert "Consider at least 1282 bytes (1.25 KiB)" in messages[0]


def test_large_output_adds_only_25_percent_headroom() -> None:
    """Recommendations do not inflate the headroom to reach a power of two."""
    messages = assess([900009], [ResolvedOutputLimit(None, 65536)])
    assert ("Consider at least 1125013 bytes (1.07 MiB) (25% headroom, rounded up to a whole byte).") in messages[0]
    assert "power of two" not in messages[0]


def test_below_limit_and_interactive_problem_do_not_warn() -> None:
    limit = [ResolvedOutputLimit(None, 1025)]
    assert assess([1024], limit) == ()
    assert assess([1025], limit, interactive=True) == ()


def test_groups_equal_limits_and_names_distinct_language_limit() -> None:
    messages = assess(
        [2048],
        [
            ResolvedOutputLimit(None, 2048),
            ResolvedOutputLimit("cpp", 2048),
            ResolvedOutputLimit("python", 1024),
        ],
    )
    assert len(messages) == 2
    assert any("problem default and language cpp" in message for message in messages)
    assert any("language python" in message for message in messages)


def test_reports_unknown_metadata_without_hiding_known_mismatch() -> None:
    messages = assess([None, 100], [ResolvedOutputLimit(None, 100)])
    assert len(messages) == 2
    assert "1 test case has unknown" in messages[0]
    assert "may receive OLE" in messages[1]


def test_global_ceiling_and_reduced_headroom_messages() -> None:
    impossible = assess([4096], [ResolvedOutputLimit(None, 8192)], ceiling=4096)
    assert "raise NOCA_JUDGE_OUTPUT_LIMIT_BYTES" in impossible[0]

    reduced = assess([3500], [ResolvedOutputLimit(None, 3000)], ceiling=4096)
    assert "Set at least 3501 bytes" in reduced[0]
    assert "preferred 25% headroom" in reduced[0]
    assert "4377 bytes (4.27 KiB), above the global ceiling of 4096 bytes (4.00 KiB)" in reduced[0]


def test_preferred_value_equal_to_ceiling_is_actionable() -> None:
    messages = assess([3275], [ResolvedOutputLimit(None, 3275)], ceiling=4095)
    assert "Consider at least 4095 bytes (4.00 KiB)" in messages[0]
    assert "above the global ceiling" not in messages[0]


def test_headroom_below_ceiling_does_not_require_a_power_of_two() -> None:
    """A valid 25% recommendation stays actionable below the judge ceiling."""
    messages = assess([3000], [ResolvedOutputLimit(None, 3000)], ceiling=4000)
    assert "Consider at least 3752 bytes (3.66 KiB)" in messages[0]
    assert "above the global ceiling" not in messages[0]
