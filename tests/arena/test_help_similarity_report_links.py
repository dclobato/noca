#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The report and pair lead to Help without expanding report authorization."""

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from tests.arena.test_similarity_report import _get, _scene


@pytest.mark.parametrize("run,pairs", [(None, False), ("failed", False), ("completed", False), ("completed", True)])
async def test_report_states_offer_reading_help(session: AsyncSession, run: str | None, pairs: bool) -> None:
    scene = await _scene(session, run=run, pairs=pairs)
    report = await _get(session, scene.teacher, scene.base())
    assert report.status_code == 200
    assert 'href="http://test/help/similarity"' in report.text
    assert "How to read this report" in report.text
    if pairs:
        pair = await _get(session, scene.teacher, scene.pair_url(scene.problem_1, scene.ana, scene.bia))
        assert pair.status_code == 200
        assert 'href="http://test/help/similarity"' in pair.text


async def test_other_teacher_can_read_generic_help_but_not_another_class_report(session: AsyncSession) -> None:
    scene = await _scene(session)
    assert (await _get(session, scene.other_teacher, "/help/similarity")).status_code == 200
    assert (await _get(session, scene.other_teacher, scene.base())).status_code == 403
    pair_url = scene.pair_url(scene.problem_1, scene.ana, scene.bia)
    assert (await _get(session, scene.other_teacher, pair_url)).status_code == 403
    assert (await _get(session, scene.ana, scene.base())).status_code == 403
    assert (await _get(session, scene.ana, "/help/similarity")).status_code == 303
