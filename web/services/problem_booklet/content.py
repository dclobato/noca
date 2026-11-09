#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Render-job content for the front matter of a contest problem booklet.

The booklet's own pages (cover, rules and languages) are always in English;
problem statements are printed as authored. The rules page draws every value
from :func:`build_contest_rules_summary` -- the same view model behind the
dashboard's rules banner (``contest/_rules_summary.html``) -- and repeats that
banner's labels and ranking keys, so the printed rules cannot drift from what
participants see on screen.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import timedelta
from html import escape

from shared.services.language_command_display import display_command
from shared.services.render_spool import RenderJobSpec, RenderTemplate
from web.config import settings
from web.models.contest import Contest
from web.models.language import Language
from web.services.contest_service.presentation import build_contest_rules_summary
from web.version import APP_VERSION

_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)

# Characters that change the meaning of inline Markdown, table cells, or the
# KaTeX pass when they appear in administrator-entered text.
_MARKDOWN_SPECIAL = re.compile(r"([\\`*_\[\]<>|$#~])")


def _md_text(value: str) -> str:
    """Escape ``value`` so it prints literally inside Markdown prose or a table cell."""
    return _MARKDOWN_SPECIAL.sub(r"\\\1", " ".join(value.split()))


def _command_lines(lines: Sequence[str]) -> list[str]:
    """Prefix each command with a ``$`` prompt, so a wrapped line reads as a continuation."""
    return [f"$ {line}" for line in lines]


def _code_block(lines: Sequence[str]) -> list[str]:
    """Return a fenced code block that no line of ``lines`` can close early."""
    fence = "```"
    while any(fence in line for line in lines):
        fence += "`"
    return [f"{fence}text", *lines, fence]


def build_cover_spec(contest: Contest) -> RenderJobSpec:
    """Return the cover page job: contest name, start, URL, and the platform credit.

    The start is printed in the contest's own timezone, named after the time so
    a reader in another zone does not misread it.

    Args:
        contest: The contest.

    Returns:
        The cover render job.
    """
    start = contest.local_start_time
    timezone_name = getattr(start.tzinfo, "key", "UTC")
    fields = {
        "eyebrow": "Problem booklet",
        "title": contest.contest_name,
        "subtitle": (f"{_MONTHS[start.month - 1]} {start.day}, {start.year} — {start:%H:%M} ({timezone_name})"),
        "colophon": f"Powered by {settings.BRAND_NAME} v{APP_VERSION}",
    }
    if contest.contest_url and contest.contest_url.strip():
        fields["footer"] = contest.contest_url.strip()
    return RenderJobSpec(template=RenderTemplate.COVER, fields=fields)


# Width of the timeline's SVG coordinate space; the bar scales to the page.
_TIMELINE_UNITS = 1000

_TIMELINE_PHASES = (
    ("live", "Live scoreboard"),
    ("frozen", "Frozen scoreboard"),
    ("silence", "Full silence"),
)


def _timeline_html(contest: Contest) -> str:
    """Return the coloured phase timeline of the dashboard's rules banner, for print.

    Mirrors ``_timing_timeline.html``: live scoreboard, then frozen scoreboard,
    then full silence, with the same state colours. Widths are SVG geometry
    rather than inline styles, and the legend carries each phase's clock
    times. Returns an empty string for timings the banner could not draw
    either.

    Args:
        contest: The contest.

    Returns:
        One line of HTML (a Markdown HTML block), or ``""``.
    """
    duration = contest.duration_minutes
    freeze = contest.stop_updating_scoreboard
    blind = contest.stop_answers_after
    if duration <= 0 or not 0 <= freeze <= blind <= duration:
        return ""

    start = contest.local_start_time
    # A contest spanning days needs the date, or "22:32–22:12" reads backwards.
    spans_days = (start + timedelta(minutes=duration)).date() != start.date()
    clock = "%Y-%m-%d %H:%M" if spans_days else "%H:%M"
    bounds = (0, freeze, blind, duration)
    rects: list[str] = []
    legend: list[str] = []
    for index, (phase, label) in enumerate(_TIMELINE_PHASES):
        begin, end = bounds[index], bounds[index + 1]
        if end > begin:
            x = round(begin * _TIMELINE_UNITS / duration, 2)
            width = round((end - begin) * _TIMELINE_UNITS / duration, 2)
            rects.append(f'<rect class="noca-print-phase-{phase}" x="{x}" y="0" width="{width}" height="20"></rect>')
        window = (
            f"{(start + timedelta(minutes=begin)).strftime(clock)}–{(start + timedelta(minutes=end)).strftime(clock)}"
        )
        legend.append(
            f'<span class="noca-print-timeline-item"><span class="noca-print-timeline-swatch '
            f'noca-print-phase-{phase}"></span>{escape(label)} <strong>{window}</strong></span>'
        )
    return (
        '<div class="noca-print-timeline">'
        f'<svg class="noca-print-timeline-bar" viewBox="0 0 {_TIMELINE_UNITS} 20" preserveAspectRatio="none" '
        'role="img" aria-label="Contest timing overview">' + "".join(rects) + "</svg>"
        '<div class="noca-print-timeline-legend">' + "".join(legend) + "</div></div>"
    )


def _schedule_section(contest: Contest) -> list[str]:
    rules = build_contest_rules_summary(contest)
    timeline = _timeline_html(contest)
    return [
        "## Schedule",
        "",
        f"All times are in the contest time zone, {_md_text(rules.timezone_text)}.",
        "",
        "| Moment | Time |",
        "| --- | --- |",
        f"| Start | {rules.start_time_text} |",
        f"| End | {rules.end_time_text} |",
        f"| Duration | {rules.duration_text} |",
        f"| Scoreboard freezes | {rules.freeze_at_text} |",
        f"| Answers stop | {rules.blind_at_text} |",
        "",
        *([timeline, ""] if timeline else []),
        "After the scoreboard freezes, it no longer shows new results. After answers stop, "
        "submissions are still judged, but teams no longer see their verdicts.",
        "",
    ]


def _scoring_section(contest: Contest) -> list[str]:
    """Return the ranking rules as one block that prints on a single page.

    The section sits in a ``noca-print-keep-together`` block (``renderer/static/print.css``),
    so a cover that grows, for example when the schedule crosses midnight and
    every time gains its date, moves the whole section to the next page
    instead of leaving its last bullet alone there. The blank lines around the
    wrapper let the Markdown inside it render normally.
    """
    rules = build_contest_rules_summary(contest)
    verdicts = ", ".join(rules.penalty_verdicts)
    lines = [
        '<div class="noca-print-keep-together">',
        "",
        "## Ranking",
        "",
        "Teams are ranked by the following keys, in order:",
        "",
        "1. Most problems solved",
        "2. Lowest total time, in minutes",
        "3. Earliest last accepted solution, to the second",
        "",
        "Teams tied on all three share a rank.",
        "",
        "A problem is solved by its first accepted submission. Each solved problem adds to the "
        "total time the contest minute of that submission plus the penalty for every failed "
        "attempt before it. Attempts on problems that are never solved add nothing.",
        "",
        f"- **Wrong-answer penalty:** {rules.wa_penalty_minutes} min per failed attempt on a problem later solved",
        f"- **Penalizing verdicts:** {verdicts}",
    ]
    if rules.pe_counts_as_accepted:
        lines.append("- **Presentation error (PE)** counts as accepted")
    lines += [
        f"- **Printing:** {'available on request' if rules.printing_enabled else 'not available'}",
        "",
        "</div>",
        "",
    ]
    return lines


def _language_section(languages: Sequence[Language]) -> list[str]:
    lines = [
        "## Languages",
        "",
        "Solutions are compiled and run with the commands below, one step per line, in the "
        "order shown. Your source file is saved under the name shown for its language, and "
        "every step runs from the directory that holds it.",
        "",
    ]
    for language in languages:
        lines += [f"### {_md_text(language.name)}", ""]
        details = [f"Source file: `{language.source_filename}`"]
        if language.version:
            details.append(f"Version: {_md_text(language.version)}")
        lines += ["  \n".join(details), ""]
        compile_lines = display_command(language.compile_cmd)
        if compile_lines:
            lines += ["Compile:", "", *_code_block(_command_lines(compile_lines)), ""]
        run_lines = display_command(language.run_cmd, run=True)
        lines += ["Run:", "", *_code_block(_command_lines(run_lines)), ""]
    return lines


def build_rules_markdown(contest: Contest) -> str:
    """Return the shared schedule and ranking rules for contest PDFs."""
    return "\n".join(["# Contest rules", "", *_schedule_section(contest), *_scoring_section(contest)])


def build_rules_spec(contest: Contest, languages: Sequence[Language]) -> RenderJobSpec:
    """Return the rules-and-languages page job.

    Args:
        contest: The contest.
        languages: The contest's allowed languages, in display order.

    Returns:
        The rules render job.
    """
    lines = [build_rules_markdown(contest), *_language_section(languages)]
    return RenderJobSpec(template=RenderTemplate.DOCUMENT, markdown="\n".join(lines))
