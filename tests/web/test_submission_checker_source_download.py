#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""A submission's checker download is named for the current active checker (#382).

No judgment records which checker judged it, so the file a judge downloads from
a submission must say it is the problem's current active checker.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import languages as languages_t
from shared.enumerations import CustomValidatorActiveState, ProblemValidatorType
from web.dependencies import ContestContext, get_contest_context
from web.models.contest import Contest
from web.models.problem import Problem, ProblemCustomValidator
from web.models.submission import Submission
from web.models.users import UberAdmin, User
from web.routes.contest_submissions_files import router


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("strategy", "prefix"),
    [(ProblemValidatorType.OUTPUT_CHECKER, "checker-active-A-"), (ProblemValidatorType.INTERACTIVE, "validator-A-")],
)
async def test_the_download_names_what_it_serves(
    session: AsyncSession,
    running_contest: Contest,
    uberadmin: UberAdmin,
    team_user: User,
    strategy: ProblemValidatorType,
    prefix: str,
) -> None:
    await session.execute(
        insert(languages_t).values(
            id="py-dl",
            name="Python",
            icon="python",
            compile_image="i",
            run_image="i",
            run_cmd=["python3"],
            source_filename="main.py",
            artifact_path="/main.py",
        )
    )
    problem = Problem(contest_id=running_contest.id, title="P", ordinal=1, color="#123456", validator_type=strategy)
    session.add(problem)
    await session.flush()
    session.add(
        ProblemCustomValidator(
            problem_id=problem.id,
            validator_type=strategy,
            active_language_id="py-dl",
            active_source="print('active')\n",
            active_state=CustomValidatorActiveState.VALID,
            active_validated_at=datetime.now(UTC),
        )
    )
    submission = Submission(
        problem_id=problem.id,
        team_id=team_user.id,
        language_id="py-dl",
        source_code="print(1)\n",
        source_hash="h",
        source_size_bytes=9,
        timestamp_seconds=1,
    )
    session.add(submission)
    await session.commit()

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_contest_context] = lambda: ContestContext(
        contest=running_contest, session=session, actor=uberadmin
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/c/{running_contest.login_slug}/submissions/{submission.id}/validator-source")

    assert response.status_code == 200
    assert response.content == b"print('active')\n"
    assert f'filename="{prefix}main.py"' in response.headers["content-disposition"]
