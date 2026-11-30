#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Both modules assess the stdout limit only when cases require an expected output (#13).

An output checker's reference output is opaque: it is not what the contestant
must print, so its size -- large or missing -- never produces an advisory.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

import web.services.problem_service  # noqa: F401 - loads the package before its advisory (existing import cycle)
from arena.services import problem_output_limit_advisory as arena_advisory
from shared.enumerations import ProblemValidatorType
from web.services import problem_output_limit_advisory as web_advisory

_HUGE = 512 * 1024 * 1024


def _problem(strategy: ProblemValidatorType) -> Any:
    return SimpleNamespace(id="p", validator_type=strategy, output_limit_in_bytes=1024, language_limits=[])


async def _no_overrides(*_args: object) -> dict[str, object]:
    return {}


@pytest.mark.asyncio
@pytest.mark.parametrize("sizes", [[_HUGE], [None], [_HUGE, None]], ids=["large", "missing", "both"])
async def test_a_checker_reference_never_produces_an_advisory(
    monkeypatch: pytest.MonkeyPatch, sizes: list[int | None]
) -> None:
    monkeypatch.setattr(web_advisory, "get_language_limits_map", _no_overrides)
    problem = _problem(ProblemValidatorType.OUTPUT_CHECKER)

    assert await arena_advisory.assess_problem_output_limits(cast(Any, None), problem, output_sizes=sizes) == ()
    assert await web_advisory.assess_problem_output_limits(cast(Any, None), problem, output_sizes=sizes) == ()


@pytest.mark.asyncio
async def test_a_standard_expected_output_still_warns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(web_advisory, "get_language_limits_map", _no_overrides)
    problem = _problem(ProblemValidatorType.STANDARD)

    assert await arena_advisory.assess_problem_output_limits(cast(Any, None), problem, output_sizes=[4096])
    assert await web_advisory.assess_problem_output_limits(cast(Any, None), problem, output_sizes=[4096])
