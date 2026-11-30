#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The streaming ceiling of both modules' reference-output upload (issue #13).

The production rules are rescaled to a tiny limit, as the other upload-limit
tests do, so "exactly the limit" and "one byte over" are cheap to send.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient

from arena.image_upload_limits import arena_image_upload_rules
from shared.services.multipart_file_size import MultipartFileSizeLimitMiddleware, MultipartFileSizeRule
from shared.services.testcase_reference_upload import MAX_REFERENCE_UPLOAD_BYTES, REFERENCE_UPLOAD_FIELD
from web.upload_limit_rules import REFERENCE_UPLOAD_RULES

_LIMIT = 16


def _rescaled(rules: tuple[MultipartFileSizeRule, ...]) -> tuple[MultipartFileSizeRule, ...]:
    return tuple(
        MultipartFileSizeRule(
            path_pattern=rule.path_pattern, max_file_size=_LIMIT, label=rule.label, field_names=rule.field_names
        )
        for rule in rules
        if rule.label == "Reference output"
    )


def _app(rules: tuple[MultipartFileSizeRule, ...], path: str) -> tuple[FastAPI, list[int]]:
    app = FastAPI()
    app.add_middleware(MultipartFileSizeLimitMiddleware, rules=_rescaled(rules))
    received: list[int] = []

    @app.post(path)
    async def _upload(request: Request) -> dict[str, bool]:
        form = await request.form()
        upload = form[REFERENCE_UPLOAD_FIELD]
        assert not isinstance(upload, str)
        received.append(len(await upload.read()))
        return {"ok": True}

    return app, received


_CASES = [
    (arena_image_upload_rules(1), "/admin/problems/{problem}/judgment/test-cases/{tc}/reference"),
    (REFERENCE_UPLOAD_RULES, "/c/{slug}/admin/problems/{problem}/judgment/test-cases/{tc}/reference"),
]


def test_both_rules_carry_the_64_mib_ceiling() -> None:
    for rules, _path in _CASES:
        (rule,) = (rule for rule in rules if rule.label == "Reference output")
        assert rule.max_file_size == MAX_REFERENCE_UPLOAD_BYTES == 64 * 1024 * 1024
        assert rule.field_names == frozenset({REFERENCE_UPLOAD_FIELD})


@pytest.mark.asyncio
@pytest.mark.parametrize(("rules", "path"), _CASES, ids=["arena", "web"])
async def test_the_limit_is_enforced_while_streaming(rules: tuple[MultipartFileSizeRule, ...], path: str) -> None:
    app, received = _app(rules, path)
    url = path.format(slug="s", problem="p", tc="t")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        at_limit = await client.post(url, files={REFERENCE_UPLOAD_FIELD: ("r.txt", b"x" * _LIMIT)})
        over = await client.post(
            url, files={REFERENCE_UPLOAD_FIELD: ("r.txt", b"x" * (_LIMIT + 1))}, headers={"accept": "application/json"}
        )

    assert at_limit.status_code == 200
    assert over.status_code == 413
    assert over.json()["detail"].startswith("Reference output file too large.")
    assert received == [_LIMIT]
