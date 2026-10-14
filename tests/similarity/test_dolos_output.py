#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Validation of Dolos CSV reports: what is accepted, and what is refused."""

from __future__ import annotations

from pathlib import Path

import pytest

from similarity.engine.dolos_output import read_report
from similarity.engine.errors import DolosOutputError
from tests.similarity.fake_dolos import write_report

FILES = [("a.src", 5), ("b.src", 6), ("c.src", 0)]
NAMES = [name for name, _ in FILES]
DENSE = [("a.src", "b.src", "0.75"), ("a.src", "c.src", "0"), ("b.src", "c.src", "0")]


def _rewrite(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def test_a_dense_report_is_read_as_written(tmp_path: Path) -> None:
    """Dolos 2.9.3 lists every pair, zeros included."""
    write_report(tmp_path, FILES, DENSE)

    report = read_report(tmp_path, NAMES, "python")

    assert report.kgram_counts == {"a.src": 5, "b.src": 6, "c.src": 0}
    assert report.score("b.src", "a.src") == 0.75
    assert report.score("a.src", "c.src") == 0.0


def test_a_sparse_report_means_the_same_as_a_dense_one(tmp_path: Path) -> None:
    """A pair missing from pairs.csv is zero once every file is accounted for."""
    write_report(tmp_path / "dense", FILES, DENSE)
    write_report(tmp_path / "sparse", FILES, DENSE[:1])

    dense = read_report(tmp_path / "dense", NAMES, "python")
    sparse = read_report(tmp_path / "sparse", NAMES, "python")

    for first, second in (("a.src", "b.src"), ("a.src", "c.src"), ("b.src", "c.src")):
        assert sparse.score(first, second) == dense.score(first, second)


def test_a_reversed_pair_is_the_same_pair(tmp_path: Path) -> None:
    """Dolos orders left and right by argument position, not by name."""
    write_report(tmp_path, FILES, [("b.src", "a.src", "0.5")])

    assert read_report(tmp_path, NAMES, "python").score("a.src", "b.src") == 0.5


def test_an_omitted_file_is_a_failure_not_a_zero(tmp_path: Path) -> None:
    """Without coverage, a missing pair proves nothing."""
    write_report(tmp_path, FILES[:2], DENSE[:1])

    with pytest.raises(DolosOutputError, match="does not cover every input file"):
        read_report(tmp_path, NAMES, "python")


def test_an_unexpected_file_is_refused(tmp_path: Path) -> None:
    """A file the engine did not submit cannot be mapped to a submission."""
    write_report(tmp_path, [*FILES, ("d.src", 3)], DENSE)

    with pytest.raises(DolosOutputError, match="not submitted"):
        read_report(tmp_path, NAMES, "python")


@pytest.mark.parametrize("artefact", ["metadata.csv", "files.csv", "pairs.csv"])
def test_a_missing_artefact_is_a_failure(tmp_path: Path, artefact: str) -> None:
    """Each of the three files read is required."""
    write_report(tmp_path, FILES, DENSE)
    (tmp_path / artefact).unlink()

    with pytest.raises(DolosOutputError, match="missing or unreadable"):
        read_report(tmp_path, NAMES, "python")


@pytest.mark.parametrize(
    ("artefact", "old", "new"),
    [
        pytest.param("metadata.csv", "property,value,type", "property,value", id="metadata"),
        pytest.param("files.csv", "amountOfKgrams", "kgrams", id="files"),
        pytest.param("pairs.csv", "similarity", "score", id="pairs"),
    ],
)
def test_a_changed_header_is_a_failure(tmp_path: Path, artefact: str, old: str, new: str) -> None:
    """A renamed or missing column means the format is no longer the validated one."""
    write_report(tmp_path, FILES, DENSE)
    _rewrite(tmp_path / artefact, old, new)

    with pytest.raises(DolosOutputError, match="unexpected header"):
        read_report(tmp_path, NAMES, "python")


@pytest.mark.parametrize("similarity", ["nan", "inf", "-0.1", "1.0001", "", "high"])
def test_a_score_must_be_a_finite_number_between_zero_and_one(tmp_path: Path, similarity: str) -> None:
    """Anything else is not a score."""
    write_report(tmp_path, FILES, [("a.src", "b.src", similarity)])

    with pytest.raises(DolosOutputError, match="similarity"):
        read_report(tmp_path, NAMES, "python")


@pytest.mark.parametrize("similarity", ["0", "1", "0.5", "1e-3"])
def test_the_bounds_are_inclusive(tmp_path: Path, similarity: str) -> None:
    """Zero and one are ordinary scores."""
    write_report(tmp_path, FILES, [("a.src", "b.src", similarity)])

    assert read_report(tmp_path, NAMES, "python").score("a.src", "b.src") == float(similarity)


def test_a_pair_listed_twice_is_a_failure(tmp_path: Path) -> None:
    """Even when mirrored, two rows for one pair leave the score ambiguous."""
    write_report(tmp_path, FILES, [("a.src", "b.src", "0.5"), ("b.src", "a.src", "0.6")])

    with pytest.raises(DolosOutputError, match="twice"):
        read_report(tmp_path, NAMES, "python")


def test_a_file_compared_with_itself_is_a_failure(tmp_path: Path) -> None:
    """Dolos never does it; a row that does is corrupt."""
    write_report(tmp_path, FILES, [("a.src", "a.src", "1")])

    with pytest.raises(DolosOutputError, match="with itself"):
        read_report(tmp_path, NAMES, "python")


def test_an_unknown_file_id_in_a_pair_is_a_failure(tmp_path: Path) -> None:
    """Pairs are resolved through files.csv, never through their own path column."""
    write_report(tmp_path, FILES, DENSE)
    _rewrite(tmp_path / "pairs.csv", "100,0,a.src", "100,9,a.src")

    with pytest.raises(DolosOutputError, match="unknown file id"):
        read_report(tmp_path, NAMES, "python")


def test_a_pair_whose_path_contradicts_its_id_is_a_failure(tmp_path: Path) -> None:
    """Both columns must name the same file."""
    write_report(tmp_path, FILES, DENSE)
    _rewrite(tmp_path / "pairs.csv", "100,0,a.src", "100,0,c.src")

    with pytest.raises(DolosOutputError, match="disagrees"):
        read_report(tmp_path, NAMES, "python")


def test_a_duplicated_file_row_is_a_failure(tmp_path: Path) -> None:
    """Every input file appears exactly once."""
    write_report(tmp_path, FILES, DENSE)
    lines = (tmp_path / "files.csv").read_text(encoding="utf-8")
    (tmp_path / "files.csv").write_text(lines + '0,false,a.src,x,5,"[]",[],\n', encoding="utf-8")

    with pytest.raises(DolosOutputError, match="twice"):
        read_report(tmp_path, NAMES, "python")


def test_an_ignored_file_is_a_failure(tmp_path: Path) -> None:
    """The engine passes no template, so nothing may be ignored."""
    write_report(tmp_path, FILES, DENSE)
    _rewrite(tmp_path / "files.csv", "0,false,a.src", "0,true,a.src")

    with pytest.raises(DolosOutputError, match="ignored an input file"):
        read_report(tmp_path, NAMES, "python")


def test_a_non_integer_fingerprint_count_is_a_failure(tmp_path: Path) -> None:
    """The count decides comparability, so it must be exact."""
    write_report(tmp_path, FILES, DENSE)
    _rewrite(tmp_path / "files.csv", 'line two",5,', 'line two",5.5,')

    with pytest.raises(DolosOutputError, match="non-integer"):
        read_report(tmp_path, NAMES, "python")


def test_a_truncated_row_is_a_failure(tmp_path: Path) -> None:
    """A short row is a damaged file, not a row of empty values."""
    write_report(tmp_path, FILES, DENSE)
    with (tmp_path / "pairs.csv").open("a", encoding="utf-8") as handle:
        handle.write("999,0,a.src\n")

    with pytest.raises(DolosOutputError, match="wrong number of fields"):
        read_report(tmp_path, NAMES, "python")


@pytest.mark.parametrize(
    ("name", "value"),
    [
        pytest.param("kgramLength", "25", id="kgram-length"),
        pytest.param("kgramsInWindow", "40", id="window"),
        pytest.param("maxFingerprintPercentage", "0.9", id="corpus-percentage"),
        pytest.param("maxFingerprintCount", "10", id="corpus-count"),
        pytest.param("minSimilarity", "0.5", id="min-similarity"),
        pytest.param("minFragmentLength", "2", id="min-fragment"),
        pytest.param("limitResults", "100", id="limit"),
        pytest.param("includeComments", "true", id="comments"),
        pytest.param("languageDetected", "true", id="detected-language"),
        pytest.param("language", "java", id="other-language"),
        pytest.param("warnings", "The language of the files was detected as python", id="warning"),
    ],
)
def test_a_run_with_any_other_configuration_is_refused(tmp_path: Path, name: str, value: str) -> None:
    """Scores are only comparable under the one fixed configuration."""
    write_report(tmp_path, FILES, DENSE, metadata={name: value})

    with pytest.raises(DolosOutputError, match=f"unexpected {name}"):
        read_report(tmp_path, NAMES, "python")


def test_only_the_columns_needed_are_kept(tmp_path: Path) -> None:
    """Sources and syntax trees in files.csv are read past, never retained."""
    write_report(tmp_path, FILES, DENSE)

    report = read_report(tmp_path, NAMES, "python")

    assert set(report.kgram_counts) == set(NAMES)
    assert all(isinstance(count, int) for count in report.kgram_counts.values())
    assert "line one" not in repr(report)
