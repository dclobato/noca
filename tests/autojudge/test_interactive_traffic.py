#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Traffic counters kept by the interactive bridge (#339)."""

import pytest
from test_interactive_runner import endpoint

from autojudge.interactive_metrics import InteractiveTraffic, TrafficCounter
from autojudge.interactive_runner import run_interaction


def test_lines_are_counted_across_chunk_boundaries() -> None:
    counter = TrafficCounter()
    counter.record("user", b"1 2\n3")
    counter.record("user", b" 4\n")
    counter.record("validator", b"ok\nok\n")

    assert counter.build() == InteractiveTraffic(user_lines=2, validator_lines=2, user_bytes=8, validator_bytes=6)


def test_a_trailing_line_without_newline_counts_once() -> None:
    counter = TrafficCounter()
    counter.record("user", b"answer")
    counter.close("user")
    counter.close("user")

    assert counter.build().user_lines == 1


@pytest.mark.asyncio
async def test_the_bridge_counts_both_directions_but_not_the_case_input() -> None:
    contestant = endpoint(b"? 1\n", b"? 2\n", b"! 3")
    validator = endpoint(b"0\n", b"1\n", exit_code=0)

    result = await run_interaction(
        contestant,
        validator,
        testcase_input=b"3 1000\n",
        output_limit_bytes=100,
        watchdog_seconds=1,
    )

    assert result.traffic == InteractiveTraffic(user_lines=3, validator_lines=2, user_bytes=11, validator_bytes=4)


@pytest.mark.asyncio
async def test_counters_keep_going_after_the_transcript_is_truncated() -> None:
    queries = [f"? {number}\n".encode() for number in range(50)]
    contestant = endpoint(*queries)
    validator = endpoint(*(b"0\n" for _ in queries), exit_code=0)

    result = await run_interaction(
        contestant,
        validator,
        output_limit_bytes=10_000,
        watchdog_seconds=1,
        transcript_max_bytes=20,
    )

    assert result.transcript is not None and result.transcript.truncated
    assert result.traffic.user_lines == 50
    assert result.traffic.validator_lines == 50
    assert result.traffic.user_bytes == sum(len(query) for query in queries)
