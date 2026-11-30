#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The contract with the real Dolos binary, checked inside the image.

Everything the fake cannot prove lives here: that the pinned Dolos loads its
five parsers, that it normalizes what the report says it normalizes, that a
score does not depend on what else was analyzed, and how it treats sources
with nothing to fingerprint. Records are piped to ``similarity.probe`` in a
container with no network and no mount.

Run with ``NOCA_RUN_REAL_DOCKER_TESTS=1`` after ``./containers/build.sh
similarity``. Set ``NOCA_SIMILARITY_IMAGE`` to test another tag.
"""

from __future__ import annotations

import json
import os
import random
import subprocess
from pathlib import Path
from typing import Any

import pytest

from similarity.engine import DOLOS_PARAMETERS, ENGINE_ADAPTER_VERSION, SUPPORTED_LANGUAGE_IDS, VALIDATED_DOLOS_VERSION
from tests.similarity.synthetic import synthetic_records

pytestmark = pytest.mark.real_docker

FIXTURES = Path(__file__).parent / "fixtures"
IMAGE = os.environ.get("NOCA_SIMILARITY_IMAGE", "noca/similarity")
LANGUAGES = sorted(SUPPORTED_LANGUAGE_IDS)

# What the pinned Dolos scores each disguised copy, to two decimals. Renamed
# identifiers, changed literals, added comments and reflowed whitespace all
# normalize away, so every copy scores as an identical one would. A different
# number after a Dolos or grammar change is exactly what this pins.
#
# Normalization is structural, not textual: a literal's value is ignored, but an
# escape sequence inside a string is a syntax node of its own. Replacing "\n"
# with "!" in the C++ fixture drops the score to 0.95, so the disguises swap
# one escape for another instead.
DISGUISED_SCORE = {"c-sharp": 1.0, "gcc-c17": 1.0, "gcc-cpp23": 1.0, "java": 1.0, "pypy3": 1.0, "python3": 1.0}


@pytest.fixture(scope="module", autouse=True)
def _require_real_docker() -> None:
    if os.environ.get("NOCA_RUN_REAL_DOCKER_TESTS") != "1":
        pytest.skip("Set NOCA_RUN_REAL_DOCKER_TESTS=1 to run real Docker integration tests")


def _fixture(language_id: str, name: str) -> str:
    directory = "python3" if language_id == "pypy3" else language_id  # PyPy runs the same Python grammar
    return (FIXTURES / directory / f"{name}.src").read_text(encoding="utf-8")


def _record(submission: str, participant: str, source: str, language_id: str, problem: str = "p1") -> dict[str, str]:
    return {
        "grouper_id": "g1",
        "participant_id": participant,
        "problem_id": problem,
        "language_id": language_id,
        "submission_id": submission,
        "source_code": source,
    }


def _probe(records: list[dict[str, str]], *, timeout: int = 300) -> dict[str, Any]:
    """Run the engine on the records inside the image and return the probe's report."""
    completed = subprocess.run(
        ["docker", "run", "--rm", "-i", "--network", "none", "--entrypoint", "python", IMAGE, "-m", "similarity.probe"],
        input=json.dumps(records),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr[-2000:]
    return json.loads(completed.stdout)


def _result(records: list[dict[str, str]]) -> dict[str, Any]:
    report = _probe(records)
    assert report["ok"], report
    return report["result"]


def _pairs(result: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    return {(pair["participant_low"], pair["participant_high"]): pair for pair in result["pairs"]}


def _trio(language_id: str) -> list[dict[str, str]]:
    return [
        _record("s-original", "alice", _fixture(language_id, "original"), language_id),
        _record("s-disguised", "bob", _fixture(language_id, "disguised"), language_id),
        _record("s-unrelated", "carol", _fixture(language_id, "unrelated"), language_id),
    ]


def test_the_image_runs_the_pinned_dolos_with_the_fixed_parameters() -> None:
    """Version, adapter version and configuration are the validated ones."""
    result = _result([])

    assert result["engine"] == {
        "dolos_version": VALIDATED_DOLOS_VERSION,
        "adapter_version": ENGINE_ADAPTER_VERSION,
        "parameters": dict(DOLOS_PARAMETERS),
    }


@pytest.mark.parametrize("language_id", LANGUAGES)
def test_an_identical_copy_scores_one(language_id: str) -> None:
    """The same source submitted by two participants is a perfect match."""
    source = _fixture(language_id, "original")

    result = _result([_record("s1", "alice", source, language_id), _record("s2", "bob", source, language_id)])

    (pair,) = result["pairs"]
    assert pair["score"] == 1.0
    assert (pair["submission_low"], pair["submission_high"], pair["language_id"]) == ("s1", "s2", language_id)


@pytest.mark.parametrize("language_id", LANGUAGES)
def test_comments_whitespace_identifiers_and_literals_are_normalized(language_id: str) -> None:
    """A copy disguised in all four ways still scores as a copy, and nothing else does."""
    pairs = _pairs(_result(_trio(language_id)))

    copy = pairs[("alice", "bob")]
    assert round(copy["score"], 2) == DISGUISED_SCORE[language_id]
    assert (copy["submission_low"], copy["submission_high"]) == ("s-original", "s-disguised")
    assert pairs[("alice", "carol")]["score"] < 0.3
    assert pairs[("bob", "carol")]["score"] < 0.3
    assert all(0.0 <= pair["score"] <= 1.0 for pair in pairs.values())


@pytest.mark.parametrize("language_id", LANGUAGES)
def test_scores_and_witnesses_survive_repetition_reordering_and_new_sources(language_id: str) -> None:
    """The same two sources always score the same, whatever surrounds them."""
    trio = _trio(language_id)
    expected = _pairs(_result(trio))

    assert _pairs(_result(trio)) == expected
    assert _pairs(_result(trio[::-1])) == expected

    crowd = [
        _record(f"x{index}", f"extra{index}", _fixture(other, kind), language_id)
        for index, (other, kind) in enumerate(
            (other, kind) for other in LANGUAGES if other != language_id for kind in ("original", "unrelated")
        )
    ]
    crowd += [
        _record(f"dup{index}", f"dup{index}", _fixture(language_id, "original"), language_id) for index in range(6)
    ]
    mixed = [*crowd, *trio]
    random.Random(302).shuffle(mixed)
    grown = _pairs(_result(mixed))

    for key, pair in expected.items():
        assert grown[key] == pair


def test_the_best_of_many_attempts_is_found_with_its_witnesses() -> None:
    """A copy among other attempts is the pair's score, attributed to the right submissions."""
    records = [
        _record("a1", "alice", _fixture("python3", "unrelated"), "python3"),
        _record("a2", "alice", _fixture("python3", "original"), "python3"),
        _record("a3", "alice", "print(1)\n", "python3"),
        _record("b1", "bob", _fixture("java", "unrelated"), "python3"),
        _record("b2", "bob", _fixture("python3", "disguised"), "python3"),
    ]

    result = _result(records)

    (pair,) = result["pairs"]
    assert round(pair["score"], 2) == 1.0
    assert (pair["submission_low"], pair["submission_high"]) == ("a2", "b2")
    assert result["uncomparable_submission_ids"] == ["a3"]


def test_languages_and_problems_are_compared_apart() -> None:
    """The same text under another language or problem is not compared."""
    source = _fixture("gcc-c17", "original")
    records = [
        _record("c1", "alice", source, "gcc-c17", problem="p1"),
        _record("c2", "bob", source, "gcc-cpp23", problem="p1"),
        _record("c3", "carol", source, "gcc-c17", problem="p2"),
    ]

    assert _result(records)["pairs"] == []


def test_sources_with_nothing_to_fingerprint_are_uncomparable_not_zero() -> None:
    """Empty and very short sources produce no fingerprint, even when identical."""
    records = [
        _record("empty-a", "alice", "", "python3"),
        _record("empty-b", "bob", "", "python3"),
        _record("short-c", "carol", "print(1)\n", "python3"),
        _record("short-d", "dave", "print(1)\n", "python3"),
        _record("blank-e", "erin", "\n\n   \n# only a comment\n", "python3"),
        _record("real-f", "frank", _fixture("python3", "original"), "python3"),
        _record("real-g", "grace", _fixture("python3", "unrelated"), "python3"),
    ]

    result = _result(records)

    assert result["uncomparable_submission_ids"] == ["blank-e", "empty-a", "empty-b", "short-c", "short-d"]
    assert list(_pairs(result)) == [("frank", "grace")]


@pytest.mark.parametrize("language_id", LANGUAGES)
def test_a_syntactically_invalid_source_is_scored_on_its_recovered_tree(language_id: str) -> None:
    """Dolos reports no parse failure: a broken source is compared, never a crash."""
    original = _fixture(language_id, "original")
    cut = len(original) * 2 // 3
    broken = original[:cut] + "\n)))) ]] }} ((( = = =\n"
    records = [
        _record("whole", "alice", original, language_id),
        _record("broken", "bob", broken, language_id),
        _record("other", "carol", _fixture(language_id, "unrelated"), language_id),
    ]

    result = _result(records)

    pairs = _pairs(result)
    assert result["uncomparable_submission_ids"] == []
    assert 0.3 < pairs[("alice", "bob")]["score"] <= 1.0
    assert pairs[("alice", "bob")]["score"] > pairs[("bob", "carol")]["score"]


def test_unsupported_languages_never_reach_dolos() -> None:
    """They are listed, and the supported sources beside them are still analyzed."""
    source = _fixture("python3", "original")
    records = [
        _record("r1", "alice", "fn main() {}", "rust"),
        _record("r2", "bob", "fn main() {}", "rust"),
        _record("p1", "alice", source, "python3"),
        _record("p2", "bob", source, "python3"),
    ]

    result = _result(records)

    assert result["unsupported_submission_ids"] == ["r1", "r2"]
    assert [pair["score"] for pair in result["pairs"]] == [1.0]


def test_a_timeout_is_a_typed_failure_with_no_result() -> None:
    """A limit Dolos cannot meet yields the timeout error, not a partial answer."""
    completed = subprocess.run(
        ["docker", "run", "--rm", "-i", "--network", "none", "--entrypoint", "python", IMAGE]
        + ["-m", "similarity.probe", "--timeout", "0.01"],
        input=json.dumps(_trio("python3")),
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )

    report = json.loads(completed.stdout)
    assert (report["ok"], report["error"]) == (False, "DolosTimeoutError")
    assert "result" not in report


def test_a_workload_shaped_like_the_reference_experiment_completes(record_property: Any) -> None:
    """35 participants, 8 problems, 727 submissions: measured, with no capacity target."""
    records = synthetic_records()
    assert len(records) == 727

    report = _probe(records, timeout=900)

    assert report["ok"], report
    assert len(report["result"]["pairs"]) == 8 * (35 * 34 // 2)
    assert report["result"]["uncomparable_submission_ids"] == []
    for name, value in report["usage"].items():
        record_property(name, value)
    print(f"\nsimilarity synthetic workload: {report['usage']}")


def test_the_image_can_import_the_arena_source_and_its_schema() -> None:
    """The worker package installs with ``shared``: the source and its tables import."""
    script = (
        "from similarity.arena_source import ArenaSimilaritySource\n"
        "from shared.db_schema.arena import arena_similarity_pairs, arena_similarity_runs\n"
        "print(ArenaSimilaritySource.name, arena_similarity_runs.name, arena_similarity_pairs.name)\n"
    )
    completed = subprocess.run(
        ["docker", "run", "--rm", "--network", "none", "--entrypoint", "python", IMAGE, "-c", script],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr[-2000:]
    assert completed.stdout.split() == ["arena", "arena_similarity_runs", "arena_similarity_pairs"]


def test_the_image_carries_the_worker_entry_point_and_healthcheck() -> None:
    """The service console script and its healthcheck module are installed."""
    completed = subprocess.run(
        ["docker", "run", "--rm", "--network", "none", "--entrypoint", "sh"]
        + ["-e", "NOCA_DB_USER=u", "-e", "NOCA_DB_PASSWORD=p", "-e", "NOCA_DB_SERVER=db", "-e", "NOCA_DB_NAME=n"]
        + [IMAGE, "-c"]
        + ["command -v noca-similarity && python -c 'import similarity.healthcheck, similarity.worker'"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr


def test_the_entrypoint_refuses_to_start_without_database_settings() -> None:
    """The service entrypoint fails fast, with a message, when it cannot reach PostgreSQL."""
    completed = subprocess.run(
        ["docker", "run", "--rm", "--network", "none", "-e", "NOCA_DB_USER=x", IMAGE],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert completed.returncode != 0
    assert "NOCA_DB_PASSWORD" in completed.stderr or "KeyError" in completed.stderr
