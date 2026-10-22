#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Deterministic fixture histories injected into every scenario.

Random bulk activity makes some badges common and leaves others to chance
(STRIKE_365, PROBLEMS_1000, CLEAN_CODE, LONE_WOLF, ...). These hand-written
histories make every family take its *granting* path at every scale, and put
submissions exactly on the rule boundaries (05:00/07:00 local, 720 h, 24 h, the
10-minute and 24-hour set windows, 90 s bursts, 9 vs 10 WAs) on both sides, plus
the judgment shapes (ties, superseded ties, rejudges, pending, failed,
unjudged) on fixture problems. They live on dedicated problems and users, so bulk
noise cannot change their outcome, except the grinder, who solves bulk problems
0..999.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from .generate_bulk import BulkContext, Row, user_row
from .generate_model import Corpus, Emitter

_DAY = datetime(2026, 3, 10, tzinfo=UTC)  # a Tuesday
_WINDOW = datetime(2026, 2, 2, 12, tzinfo=UTC)
_FULL = datetime(2026, 5, 4, 12, tzinfo=UTC)
_UTC, _SAO_PAULO = 0, 1
_FIXTURE_PROBLEMS = 24


class _Plan:
    """Collects fixture entities and submissions while keeping the stream order fixed."""

    def __init__(self, emitter: Emitter, corpus: Corpus) -> None:
        self.emitter, self.corpus = emitter, corpus
        self.users: dict[str, str] = {}
        self.rows: list[Row] = []

    def user(self, label: str, tz_index: int = _UTC) -> str:
        if label not in self.users:
            row = user_row(self.emitter, f"fx_{label}", tz_index)
            self.corpus.users.append(row)
            self.users[label] = str(row[0])
        return self.users[label]

    def sub(
        self,
        label: str,
        problem: str,
        at: datetime,
        verdict: str,
        *,
        language: int = 0,
        set_id: str | None = None,
        shape: str = "clean",
        metrics: tuple[int | None, int | None] | None = None,
    ) -> None:
        self.rows.append(
            self.emitter.emit(
                self.user(label), problem, f"bench-l{language:02d}", set_id, at, verdict, shape=shape, metrics=metrics
            )
        )


def build_fixtures(emitter: Emitter, corpus: Corpus, ctx: BulkContext) -> list[Row]:
    """Add the fixture entities to ``corpus`` and return the fixture submissions."""
    plan = _Plan(emitter, corpus)
    owner = plan.user("owner")
    problems = [emitter.new_id() for _ in range(_FIXTURE_PROBLEMS)]
    corpus.problems += [(pid, f"Fixture problem {i}", owner, "-", "standard", True) for i, pid in enumerate(problems)]
    fp = problems
    for label in ("er_yes", "er_edge", "er_no", "holiday"):
        plan.user(label, _SAO_PAULO)

    _grinder(plan, ctx)
    plan.sub("er_yes", fp[0], _DAY.replace(hour=8), "AC")  # 05:00:00 local: EARLY_RISER
    plan.sub("er_edge", fp[0], _DAY.replace(hour=9, minute=59, second=59), "AC")  # 06:59:59 local: yes
    plan.sub("er_no", fp[0], _DAY.replace(hour=10), "AC")  # 07:00:00 local: no
    plan.sub("night", fp[0], _DAY.replace(hour=2), "AC")  # NIGHT_WORKER
    plan.sub("syn_yes", fp[1], _DAY.replace(hour=13), "CE")
    plan.sub("syn_yes", fp[1], _DAY.replace(hour=13, minute=5), "AC")  # CE -> AC: SYNTAX_SLAYER
    for minute, verdict in ((0, "CE"), (2, "WA"), (5, "AC")):  # CE -> WA -> AC: no
        plan.sub("syn_no", fp[1], _DAY.replace(hour=13, minute=minute), verdict)
    for label, wrong in (("ns_yes", 10), ("ns_no", 9)):  # NEVER_SURRENDER needs 10 WAs
        for minute in range(wrong):
            plan.sub(label, fp[2], _DAY.replace(hour=14, minute=minute), "WA")
        plan.sub(label, fp[2], _DAY.replace(hour=14, minute=30), "AC")
    for problem, verdict in ((fp[3], "TLE"), (fp[4], "RE"), (fp[5], "PE")):  # BIT_SCRUBBER, BUG_KILLER, TRIMMER
        plan.sub("repair", problem, _DAY.replace(hour=15), verdict)
        plan.sub("repair", problem, _DAY.replace(hour=15, minute=10), "AC")
    for label, last in (("loco_yes", 90), ("loco_no", 91)):  # 3 non-AC within 90 s: LOCO_CODER
        for seconds in (0, 30, last):
            plan.sub(label, fp[6], _DAY.replace(hour=16) + timedelta(seconds=seconds), "WA")
    for language in range(10):  # LANGUAGES_3/5/10 and POLYGLOT
        plan.sub("polylang", fp[7], _DAY.replace(hour=17, minute=language), "AC", language=language)
    for label, extra in (("hat_yes", 0), ("hat_no", 1)):  # 3 problems in exactly 24 h vs 24 h + 1 s
        for hours, problem in ((0, fp[8]), (12, fp[9]), (24, fp[10])):
            at = _DAY.replace(hour=6) + timedelta(hours=hours, seconds=extra if hours == 24 else 0)
            plan.sub(label, problem, at, "AC")
    for label, gap in (("cb_yes", timedelta(hours=720)), ("cb_no", timedelta(hours=720, seconds=-1))):
        plan.sub(label, fp[11], _DAY.replace(hour=7), "WA")
        plan.sub(label, fp[11], _DAY.replace(hour=7) + gap, "AC")  # COMEBACK at exactly 720 h
    plan.sub("holiday", fp[12], datetime(2025, 12, 25, 2, tzinfo=UTC), "AC")  # 24/12 23:00 local: no
    plan.sub("holiday", fp[12], datetime(2026, 1, 1, 3, tzinfo=UTC), "AC")  # 01/01 00:00 local: NEW_YEAR_CODER
    _sets(plan, fp)
    _populations(plan, fp)
    for shape, problem in (("tie", fp[21]), ("superseded_tie", fp[22]), ("pending", fp[23]), ("failed", fp[23])):
        plan.sub("ties", problem, _DAY.replace(hour=20), "AC", shape=shape)
    plan.sub("ties", fp[23], _DAY.replace(hour=21), "WA", shape="rejudge")  # AC rejudged to WA
    plan.sub("ties", fp[23], _DAY.replace(hour=22), "AC", shape="unjudged")
    return plan.rows


def _grinder(plan: _Plan, ctx: BulkContext) -> None:
    """One AC a day for ~400 days over bulk problems 0..999, never failing.

    Earns STRIKE_3..365, PROBLEMS_10..1000, MARATHON (5 on day 0), HAT_TRICK,
    THIS_IS_THE_WAY, POLYGLOT, EXPLORER, FULL_HOUSE and both holiday badges.
    """
    first = datetime(2025, 8, 6, 12, tzinfo=UTC)
    solved, day = 0, 0
    while solved < min(1000, len(ctx.problem_ids)):
        per_day = 5 if day == 0 else 3 - day % 2
        for slot in range(per_day):
            if solved >= min(1000, len(ctx.problem_ids)):
                break
            at = first + timedelta(days=day, minutes=10 * slot)
            plan.sub("grinder", ctx.problem_ids[solved], at, "AC", language=solved % 6)
            solved += 1
        day += 1


def _sets(plan: _Plan, fp: list[str]) -> None:
    """Two sets of one fixture class: a 48 h window set and a full-clear set."""
    emitter, corpus = plan.emitter, plan.corpus
    class_id, window_set, full_set = emitter.new_id(), emitter.new_id(), emitter.new_id()
    corpus.classes.append((class_id, "Fixture class", plan.user("owner"), datetime(2025, 1, 1).date(), _FULL.date()))
    deadline = _WINDOW + timedelta(hours=48)
    corpus.sets.append((window_set, class_id, "Fixture window set", _WINDOW, deadline))
    corpus.sets.append((full_set, class_id, "Fixture full set", _FULL, _FULL + timedelta(days=7)))
    corpus.set_links += [(window_set, p) for p in fp[13:16]] + [(full_set, p) for p in fp[16:19]]
    members = ("photo_yes", "photo_no", "photo_dead", "eb_yes", "eb_no", "wolf", "flawless", "fullclear", "removed")
    joined = datetime(2025, 1, 2).date()
    for label in members:
        corpus.memberships.append((class_id, plan.user(label), joined, "ACTIVE"))
    corpus.memberships.append((class_id, plan.user("removed"), joined + timedelta(days=10), "REMOVED"))
    for label, before in (("photo_yes", 599), ("photo_no", 600), ("photo_dead", 0)):  # PHOTO_FINISH: 9:59 only
        plan.sub(label, fp[13], deadline - timedelta(seconds=before), "AC", set_id=window_set)
    plan.sub("eb_yes", fp[14], _WINDOW, "AC", set_id=window_set)  # EARLY_BIRD at exactly starts_on
    plan.sub("eb_no", fp[14], _WINDOW + timedelta(hours=24), "AC", set_id=window_set)  # 24 h later: no
    plan.sub("wolf", fp[15], _WINDOW + timedelta(hours=30), "AC", set_id=window_set)  # LONE_WOLF
    plan.sub("catalogue", fp[15], _WINDOW + timedelta(hours=31), "AC")  # catalogue AC does not count
    for index, problem in enumerate(fp[16:19]):  # FULL_CLEAR + FLAWLESS + FIRST_TO_HAND_IN
        plan.sub("flawless", problem, _FULL + timedelta(hours=1, minutes=index), "AC", set_id=full_set)
    plan.sub("fullclear", fp[16], _FULL + timedelta(hours=2), "WA", set_id=full_set)  # FULL_CLEAR, not FLAWLESS
    plan.sub("fullclear", fp[16], _FULL + timedelta(hours=2, minutes=5), "AC", set_id=full_set)
    plan.sub("fullclear", fp[17], _FULL + timedelta(hours=2, minutes=9), "AC", set_id=full_set)
    plan.sub("fullclear", fp[18], _FULL + timedelta(days=7, hours=-1), "AC", set_id=full_set)  # ALMOST_LATE
    for index, problem in enumerate(fp[16:19]):  # removed member: nothing from this set
        plan.sub("removed", problem, _FULL + timedelta(hours=3, minutes=index), "AC", set_id=full_set)


def _populations(plan: _Plan, fp: list[str]) -> None:
    """CLEAN_CODE (25 measured solvers on one problem) and ROCK_CRACKER (1 of 11)."""
    for index in range(25):
        metrics = (100 + 10 * index, 1000 + 10 * index)
        plan.sub(f"cc_{index:02d}", fp[19], _DAY.replace(hour=18) + timedelta(minutes=index), "AC", metrics=metrics)
    for index in range(10):
        plan.sub(f"cc_{index:02d}", fp[20], _DAY.replace(hour=19) + timedelta(minutes=index), "WA")
    plan.sub("rock", fp[20], _DAY.replace(hour=19, minute=30), "AC")
