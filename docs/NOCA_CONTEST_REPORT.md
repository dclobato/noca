# Contest stats page

The contest stats page (`/c/{slug}/stats`) is the analytics dashboard for a
single contest. It aggregates every judged submission into a set of summary
tables and charts so admins and judges can see, at a glance, how many submissions each
problem received, how they were verdicted, which languages contestants used, and
how activity was spread across teams and time.

This document explains what each table and chart on that page means, how its
numbers are computed, and how to read the cells.

The same roles also see the **Contest events** report (`/c/{slug}/stats/events`,
linked from this page), which lists every unusual change to the contest --
rejudges, overrides, users added after the start, timing, settings and limit
changes -- with its own PDF. It is described with the contest event service in
`web/docs/SERVICES.md`.

## Who can see it

Access is limited to the **uberadmin**, **admin**, and **judge** roles for the
contest. The page also has two empty states:

- If the contest has not started yet, the page shows "Stats are only available
  after the contest starts."
- If the contest has started but nothing has been judged, it shows "No judged
  submissions yet."

## What counts as a "submission"

Every table and chart is built from the same population of submissions, computed
in `web/services/contest_report_service/computation.py`:

- A submission is counted only when its **active judgment** is complete
  (`JudgmentStatus.DONE`) and has a final verdict. Pending, in-flight, or
  superseded judgments are ignored.
- "Submissions" therefore means **judged submissions**. The total appears throughout as
  `total_submissions`.
- Problems are labeled by their contest ordinal (A, B, C, and so on) and carry
  their balloon color; languages carry their registry name and icon.

## Accepted, and the AC + PE toggle

Several tables report an "accepted" count. What qualifies depends on the
contest's `accept_pe` setting:

- By default, only **AC** (Accepted) counts, and the column is labeled `AC`.
- If the contest accepts presentation errors, **PE** also counts as accepted,
  and the column label becomes `AC + PE`.

Wherever you see `accept_label` below, read it as `AC` or `AC + PE` depending on
this setting.

## How to read a cell

Most cross-table cells share one format, produced by the `cv()` template macro:

- A non-zero cell shows the **count** on the first line and the **percentage**
  in parentheses on the line below it.
- A zero cell shows a muted dash (`-`).

The percentage's denominator is stated for each table below, because it differs
between reports (some are a share of the whole contest, others a share of a
single row).

## The tables and charts

The page renders eight reports, top to bottom. Above the first one, a
**Problems** legend maps each problem's balloon letter and color to its title.

### 1. Problem summary

A transposed summary table — one column per problem, plus a **Total** column —
with one row per metric:

- **Submissions:** total judged submissions for the problem.
- **AC:** accepted count for the problem. The percentage is the problem's AC
  rate (AC divided by that problem's submissions).
- **AC + PE:** shown only when the contest accepts PE, using the same
  denominator.

The **Total** column totals the submissions, AC, and (when shown) AC + PE across all
problems.

### 2. Submissions distribution by problem

Shows how the contest's total submission volume is split across problems, as both a
table and a single stacked bar.

- **Submissions:** judged submissions for the problem.
- **% Total:** the problem's share of `total_submissions` (all judged submissions in the
  contest). The column sums to 100%.

The stacked bar uses one segment per problem, colored like its balloon. On
wide screens it stands vertically beside the table and follows the table's
height. On smaller screens it moves below the table and becomes horizontal.
Segments follow the table order from top to bottom vertically and from left
to right horizontally. Hovering a segment shows its count and percentage.

### 3. `AC + PE` solves distribution by problem

Shows distinct solving teams per problem. Multiple accepted submissions by
the same team for the same problem count as one solve.

- Each problem occupies one row, with **Teams Solved** and **% Total** columns.
- **% Total:** the problem's share of all team/problem solves in the contest. The
  column sums to 100%.
- The footer totals solves across problems. A team that solves several
  problems contributes once to each of those problems.

This report uses the same responsive stacked-bar layout as the submissions
section. The table keeps one problem per row on screen and in the PDF.
PDFs use vertical stacked bars beside the tables, capped to fit a landscape
page when a long table continues onto subsequent pages.

### 4. Submissions by problem and verdict

A cross-table with one row per problem and one column per verdict (AC, WA, TLE,
and so on, from the full verdict list).

- Each cell is the count of submissions for that problem with that verdict, and the
  percentage is that verdict's share of the problem's submissions (the row).
- The **Total** column is the problem's total submissions.
- The footer row totals each verdict column across all problems, with each
  percentage being that verdict's share of `total_submissions`.

Use this table to see, per problem, where submissions landed: how many were accepted
versus wrong-answer, timed out, and so on.

### 5. Submissions by problem and language

A cross-table with one row per problem and one column per active language.

- Each cell is the count of submissions for that problem in that language; the
  percentage is that language's share of the problem's submissions (the row).
- The **Total** column is the problem's total submissions.
- The footer totals each language column across all problems, with each
  percentage being that language's share of `total_submissions`.

This shows the language mix contestants chose for each problem.

### 6. Submissions by language and verdict

A cross-table with one row per language and one column per verdict.

- Each cell is the count of submissions in that language with that verdict; the
  percentage is that verdict's share of the language's submissions (the row).
- The **Total** column is the language's total submissions.
- The footer totals each verdict column across all languages, with each
  percentage being that verdict's share of `total_submissions`.

Use this to compare how different languages fared: for example, whether one
language shows a higher timeout rate.

### 7. Submissions by team and problem

A team-by-problem matrix. Each row is one participating team, sorted by total
submissions in descending order, so the busiest teams appear first.

- The **Team** column shows the team's site identity, display name, and login,
  for example `[Site name] Team full name (username)`. When the team has no
  site, the bracketed prefix is omitted; when it has no full name, the username
  is used as the display name.
- Each problem column is the count of that team's submissions against the problem; the
  percentage is that problem's share of the **team's** total submissions (the row).
- **Total:** the team's total judged submissions across all problems.
- **`AC` / `AC + PE`:** how many of the team's submissions were accepted, as a share of
  the team's total submissions.

Reading across a row tells you how a team spread its attempts among the
problems; the accepted column tells you how many of all its submissions succeeded.

The **Team**, **Total**, and **`AC` / `AC + PE`** headers are buttons that
re-sort the table in the browser: by team name (A to Z), by total submissions
(busiest first, the default), or by acceptance rate. The acceptance-rate
ordering ranks teams by the Wilson score lower bound of their accepted share,
a sample-size-aware rate, so a lucky 1/1 does not outrank a solid 40/50.

### 8. Submissions by time

A stacked bar chart of all judged submissions bucketed into time windows based
on each submission's contest-relative timestamp. For contests lasting up to
5 hours (<= 300 minutes), 10-minute windows are used. For longer contests,
the window width is dynamically set to the smallest multiple of 10 minutes
that keeps the number of nominal buckets bounded at 30 (`ceil(duration_minutes / 300) * 10`).

Submissions without a valid non-negative contest timestamp are excluded from the
chart. Submissions submitted at the exact contest duration endpoint
(`timestamp_seconds == duration_minutes * 60`) are included in the final nominal
bucket. Each bar's total height is that window's submission volume, split into an
accepted segment (`AC`, or `AC + PE` when the contest accepts PE) and a
non-accepted segment, so you can see when accepted solutions arrived relative to
overall submission activity.

The nominal windows span the contest duration (`ceil(duration_minutes / window_minutes)`
windows), extended with extra windows when a submission's timestamp lands beyond the
nominal contest duration.

## Where the code lives

- Route: `web/routes/contest_reports.py`
- Aggregation: `web/services/contest_report_service/computation.py`
- Shared verdict list and helpers: `web/services/contest_report_service/common.py`
- Table builders and DTOs: `web/services/contest_report_service/tables.py` and
  `models.py`
- Template: `web/template/admin/stats.html`
- Charts: `shared/static/js/reports-charts.js` (rendered with ECharts)
- Responsive distribution bars: `shared/static/js/reports-distribution-chart.js`
- Team-table sorting: `web/static/js/reports-team-sort.js`
