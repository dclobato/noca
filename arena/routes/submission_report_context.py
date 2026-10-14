#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Report origins a teacher or admin may reach a submission's detail from.

The detail page, its feedback forms and the source download carry ``back_*``
parameters naming the class report the viewer came from. ``back_context``
selects which report page the return link leads to. The parameters are always
checked against the submission's persisted class, set and student before they
are used, and they never grant access on their own.

The class navigation context (:class:`ClassNavContext`: list page, sort and the
parent list's ``back_*`` state) rides along on the same links and forms, so the
round trip through the detail page returns the viewer to where they came from.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from fastapi import Request

from arena.routes.class_route_guards import ClassNavContext, with_nav_context

#: The student's submission report for a problem set.
STUDENT_REPORT_BACK_CONTEXT = "student_report"

#: The evolution page of one problem within that report.
STUDENT_EVOLUTION_BACK_CONTEXT = "student_evolution"

#: The pair screen of the similarity report. Unlike the two contexts above it
#: names a second student, so it carries a :class:`SimilarityReturn`, and it is
#: authorized against the stored pair at every destination it reaches.
SIMILARITY_PAIR_BACK_CONTEXT = "similarity_pair"

REPORT_BACK_CONTEXTS = frozenset(
    {STUDENT_REPORT_BACK_CONTEXT, STUDENT_EVOLUTION_BACK_CONTEXT, SIMILARITY_PAIR_BACK_CONTEXT}
)

_PEER_FIELD = "sim_peer"
_READING_FIELDS = {"sim_problems": "problems", "sim_threshold": "threshold", "sim_n": "n"}


@dataclass(frozen=True, slots=True)
class SimilarityReturn:
    """Where a similarity pair screen was opened from, and how it was read.

    Navigation only: it shapes return links and nothing else. Every destination
    revalidates the pair, the roster and the viewer's permission.

    Attributes:
        peer_user_id: The other participant of the pair.
        problems: The ``problems`` value as the report URL had it; ``None`` when
            omitted, ``""`` when explicitly empty.
        threshold: The ``threshold`` value as spelled, or ``None``.
        n: The ``n`` value as spelled, or ``None``.
    """

    peer_user_id: str
    problems: str | None = None
    threshold: str | None = None
    n: str | None = None

    @classmethod
    def from_mapping(cls, source: Mapping[str, Any]) -> SimilarityReturn | None:
        """Read the context from query parameters or form fields.

        Args:
            source: Query parameters or submitted form.

        Returns:
            The context, or ``None`` when no peer is named.
        """
        peer = source.get(_PEER_FIELD)
        if not isinstance(peer, str) or not peer.strip():
            return None
        values: dict[str, str | None] = {}
        for field, name in _READING_FIELDS.items():
            raw = source.get(field)
            values[name] = raw if isinstance(raw, str) else None
        return cls(
            peer_user_id=peer.strip(),
            problems=values["problems"],
            threshold=values["threshold"],
            n=values["n"],
        )

    def params(self) -> dict[str, str]:
        """Return the ``sim_*`` parameters that carry this context on a link or form."""
        params = {_PEER_FIELD: self.peer_user_id}
        for field, name in _READING_FIELDS.items():
            value = getattr(self, name)
            if value is not None:
                params[field] = value
        return params

    def reading_query(self) -> dict[str, str]:
        """Return the report's own ``problems``/``threshold``/``n`` parameters."""
        return {name: value for name in _READING_FIELDS.values() if (value := getattr(self, name)) is not None}


async def read_similarity_return(request: Request) -> SimilarityReturn | None:
    """Read the similarity context: query string on GET, form fields otherwise."""
    if request.method in {"GET", "HEAD"}:
        return SimilarityReturn.from_mapping(request.query_params)
    return SimilarityReturn.from_mapping(await request.form())


def evolution_attempt_anchor(submission_id: str) -> str:
    """Return the fragment identifying a submission on the evolution page."""
    return f"attempt-{submission_id}"


def report_back_link(
    request: Request,
    *,
    back_context: str | None,
    class_id: str,
    set_id: str,
    user_id: str,
    problem_id: str,
    submission_id: str,
    nav_context: ClassNavContext,
    similarity: SimilarityReturn | None = None,
) -> str:
    """Build the return URL from a submission's detail to its report page.

    Every identifier must already be validated against the submission's
    persisted data; ``problem_id`` in particular comes from the submission
    itself, never from the request.

    Args:
        request: Current HTTP request.
        back_context: Origin identifier; anything but the evolution context
            returns to the student's submission report.
        class_id: UUID of the class owning the set.
        set_id: UUID of the submission's problem set.
        user_id: UUID of the submitting student.
        problem_id: UUID of the submission's problem.
        submission_id: UUID of the submission, used as the return anchor.
        nav_context: List state the viewer arrived with, carried back so the
            report can return them to the same page of the lists above it.
        similarity: The pair the viewer came from. With the similarity context
            it rebuilds the pair URL, including the report's reading parameters.

    Returns:
        The return URL, anchored on the submission.
    """
    if back_context == SIMILARITY_PAIR_BACK_CONTEXT and similarity is not None:
        low, high = sorted((user_id, similarity.peer_user_id))
        pair_url = str(
            request.url_for(
                "arena_class_problem_set_similarity_pair",
                class_id=class_id,
                set_id=set_id,
                problem_id=problem_id,
                user_low=low,
                user_high=high,
            )
        )
        query = {**similarity.reading_query(), **nav_context.params("problem-sets")}
        url = f"{pair_url}?{urlencode(query)}" if query else pair_url
        return f"{url}#{submission_id}"
    if back_context == STUDENT_EVOLUTION_BACK_CONTEXT:
        evolution_url = request.url_for(
            "arena_class_problem_set_report_student_evolution",
            class_id=class_id,
            set_id=set_id,
            user_id=user_id,
            problem_id=problem_id,
        )
        return with_nav_context(str(evolution_url), nav_context, fragment=evolution_attempt_anchor(submission_id))
    student_url = request.url_for(
        "arena_class_problem_set_report_student",
        class_id=class_id,
        set_id=set_id,
        user_id=user_id,
    )
    return with_nav_context(str(student_url), nav_context, fragment=submission_id)


def feedback_redirect_url(
    request: Request,
    submission_id: str,
    *,
    back_class_id: str,
    back_set_id: str,
    back_user_id: str,
    back_context: str,
    nav_context: ClassNavContext,
    similarity: SimilarityReturn | None = None,
) -> str:
    """Build the detail-page redirect, forwarding report-view params when present.

    Args:
        request: Current HTTP request.
        submission_id: UUID of the submission detail page.
        back_class_id: Navigation-only class id for the return link.
        back_set_id: Navigation-only problem-set id for the return link.
        back_user_id: Navigation-only student id for the return link.
        back_context: Navigation-only origin identifier.
        nav_context: Class list state to carry back to the report.
        similarity: Similarity pair context to carry back; revalidated by the page.

    Returns:
        str: The detail-page URL, optionally with report navigation parameters.
    """
    url = str(request.url_for("arena_submission_detail", submission_id=submission_id))
    if back_set_id and back_user_id:
        query_params = {
            "back_class_id": back_class_id,
            "back_set_id": back_set_id,
            "back_user_id": back_user_id,
        }
        if back_context in REPORT_BACK_CONTEXTS:
            query_params["back_context"] = back_context
        query_params.update(nav_context.params())
        if back_context == SIMILARITY_PAIR_BACK_CONTEXT and similarity is not None:
            query_params.update(similarity.params())
        return f"{url}?{urlencode(query_params)}"
    return url
