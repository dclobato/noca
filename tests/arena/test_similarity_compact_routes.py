#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Compact report links retain navigation and the private JSON/HTML contract."""

import json
import re
from urllib.parse import parse_qs, urlsplit

from sqlalchemy.ext.asyncio import AsyncSession

from tests.arena.test_similarity_report import _get, _scene


async def test_compact_links_and_initial_payload_agree(session: AsyncSession) -> None:
    """Server first paint and refreshed links resolve to the same authorized pair."""
    scene = await _scene(session)
    query = "?threshold=0.9&n=2&page=2&back_search=a%26b%20%C3%A9"
    response = await _get(session, scene.teacher, scene.base() + query)
    assert response.status_code == 200
    blob = re.search(r'<script id="similarity-initial"[^>]*>(.*?)</script>', response.text, re.S)
    assert blob is not None
    payload = json.loads(blob.group(1))
    data = await _get(session, scene.teacher, scene.base() + "/data" + query)
    assert data.json() == payload
    assert data.headers["cache-control"] == "private, no-store"
    reading = payload["reading"]
    template = reading["pair_url_template"]
    assert "{problem}" in template and "{low}" in template and "{high}" in template
    assert parse_qs(urlsplit(template).query)["back_search"] == ["a&b é"]
    edge = reading["groups"][0]["edges"][0]
    evidence = edge["evidence"][0]
    assert "url" not in evidence
    link = template.format(problem=evidence["problem_id"], low=edge["low"], high=edge["high"])
    assert link.replace("&", "&amp;") in response.text
    assert (await _get(session, scene.teacher, link)).status_code == 200
    single = (await _get(session, scene.teacher, scene.base() + "/problems/" + scene.problem_1.id + query)).json()
    assert single["pair_url_template"] == template
    assert single["participants"] == reading["participants"]
    assert single["reading"] == next(p for p in reading["problem_readings"] if p["problem_id"] == scene.problem_1.id)
