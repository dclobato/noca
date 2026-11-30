# NOCA Web Module Architecture

This document describes the `web/` module: the server-rendered contest
administration and participant-facing FastAPI application (default port 8000).
It covers what the module owns, how it authenticates and binds team sessions,
the contest-side tables it is responsible for, and the contest-level workflows
-- problem-set release, backups, permanent removal, and non-scoring solution
tests -- whose design decisions live here. Read
[ARCHITECTURE.md](ARCHITECTURE.md) first for the module boundary, and
[ARCHITECTURE_SHARED.md](ARCHITECTURE_SHARED.md) for the problem model and
security contracts Web shares with Arena.

Related references:
- [ARCHITECTURE.md](ARCHITECTURE.md) for the system overview and the boundary between modules
- [ARCHITECTURE_RUNTIME.md](ARCHITECTURE_RUNTIME.md) for judging flow, RBAC, and background processing
- [web/docs/ROUTES.md](../web/docs/ROUTES.md) and [web/docs/SERVICES.md](../web/docs/SERVICES.md) for web-layer responsibilities
- [CONTEST_BACKUP_FORMAT.md](CONTEST_BACKUP_FORMAT.md) for the contest backup/restore ZIP format
- [DATA_FLOW_FROM_SUBMISSION_TO_VERDICT.md](DATA_FLOW_FROM_SUBMISSION_TO_VERDICT.md) for the submission lifecycle
- [FASTAPI_FLASH.md](FASTAPI_FLASH.md) for the flash-message pattern

## Responsibilities

The web module is the server-rendered contest administration and participant-facing
FastAPI app. It owns authentication and authorization, contest management, problem
management, Auto-Limit profiling requests, contest-scoped user management,
clarifications, staff task queues, submission lifecycle actions, scoreboards, and
chief-judge workflows. It applies authentication by default outside a small public
route allowlist -- the contest gateway pages, the login pages, `/health`, static
assets, the released problem-set archives, and the anonymous announcement board
(`/announcements`). Role and capability gates may raise `403` at any layer; the Web
exception boundary converts that result into the role-aware dashboard redirect and
flash described below under [Error responses](#error-responses).

## Authentication bounce and browser drafts

Web checks that the account named by an UberAdmin token is enabled before
granting access to protected routes or allowing cookie renewal. The global
check also covers `POST /session/heartbeat`. The contest, dashboard, and avatar
resolvers reuse the account loaded for the request. A missing or disabled
account is sent to `/contests` without a refreshed cookie. `POST /logout` can
still clear the cookie and record the logout while the account is disabled.

Disabling an account blocks access and renewal on the next request regardless
of the absolute session cap. An explicit re-enable restores access with an
existing token if it still passes expiry, cap, and revocation checks. The
account flag controls this behavior, so a per-account session counter is
unnecessary for denying access while the account is disabled.

When a protected contest request lacks a valid cookie,
`enforce_web_default_auth` appends `?next=` to `/c/{slug}/login`. It uses the
request's own path for a `GET` and the same-origin `Referer` for a `POST`, since
a save target cannot be revisited with a `GET`. The contest login honours it
only after re-validating it (`safe_contest_next_url`: same-origin, inside
`/c/{slug}/`, never the login page itself). This makes the browser-draft safety
net reachable in Web. Both problem definition editors (Web and Arena) bind
`shared/static/js/noca-form-draft.js`, which keeps an account-scoped copy of the
form in `localStorage`, probes the session heartbeat before a Save, and offers --
never applies -- the draft on the next load, clearing it only once the save route
confirms the commit through the session (`shared/services/form_draft.py`). See
[SHARED_SERVICES.md](SHARED_SERVICES.md).

## Team session binding

A contest may also require its teams to hold **one session, from one place**,
once it has started. The rule lives in exactly one module
(`web/services/session_policy.py`) and is opt-in per user through
`users.allow_concurrent_login`, whose default is `true`, so nothing changes for a
contest that does not ask for it and nothing can change for staff, who are exempt
by **current role** rather than by that column -- an administrator whose flag the
contest-wide toggle cleared must still be able to run the contest.

Two columns carry it, and the reason there are two is that they answer different
questions. `session_epoch` is a monotonic counter -- the `session_version` /
`artifact_generation` idiom -- stamped into the token at login and compared to
the row on every request, which gives "every other session of this user is
signed out" from PostgreSQL alone, with no dependency on the revocation store or
on Valkey. `locked_ip` (with `locked_at`) is the address the user's sessions are
bound to.

**Every login advances the epoch, including logins before the contest starts,
but the epoch is only enforced from the start instant onward.** That asymmetry is
what makes the cutover pick a session rather than a coin. Several pre-start
logins that shared one epoch would all match the row when enforcement begins, and
the survivor would be whichever session made the first request afterwards -- a
race a forgotten browser tab polling in the background wins against the machine
at the venue. With the unconditional bump, each pre-start session already carries
a distinct epoch and the one that logged in last is the one that survives. The
*address*, by contrast, is bound by the first authenticated request after the
start, so a team that logged in at home and walked to the venue is never
interrupted at the gun; that request now necessarily comes from the surviving
session. A login from an address the user is already bound to is accepted and
still advances the epoch, so a crashed browser is recoverable; a login from any
other address is refused after the password check, which is deliberately not an
authentication failure -- it charges no throttle and says which address the
sessions are bound to.

**Every transition is one conditional statement, never a read-then-write.** Two
requests can observe the same unbound user and two logins can read the same
epoch, so binding, relogin and release are each an `UPDATE ... WHERE` whose guard
decides the outcome and whose `RETURNING` supplies the value the token carries.
The login-time bump is guarded *by the binding itself* rather than performed
first, so a refused attempt cannot advance the epoch and sign out the session
that is actually competing.

**Enforcement is per request, not per login**, or a copied cookie would work from
anywhere and the address rule would be decoration. It runs in the global
authentication dependency (`web/services/session_guard.py`) rather than in the
three actor resolvers, because Web also has `POST /session/heartbeat`, which
resolves no actor at all: a rule written into the resolvers would have left the
one endpoint whose entire purpose is to extend a session as the one endpoint that
never checked whether the session still exists. It runs *before* the request is
marked refresh-eligible, so a session the policy rejects is not handed a rotated
cookie on its way out. The contest row is loaded only for a user the policy could
govern at all, so the ordinary request costs the user query the resolver was
going to run anyway.

Two consequences are accepted rather than mitigated. A forgotten background tab
*can* still bind the address if it is also the session that logged in last, and
the recourse is the administrator's release rather than an endpoint allowlist or
an explicit activation step. And an open Submissions SSE stream resolves its actor once,
at connection time, so a superseded session keeps that read-only feed until it
reconnects.

The organiser drives all of this from two controls, and they are deliberately
different kinds of thing. The **contest-wide toggle** on the enrolled-users page
is a preference -- it sets `allow_concurrent_login` for every *team* of the
contest, in one guarded statement that skips rows already holding the requested
value, and it can be set at any time, including before anyone has logged in. It
covers teams alone because staff are exempt by role: setting their flag would
change nothing while making the page imply otherwise. Lifting it **releases the bindings it
made**, so the round trip is a fresh start: re-applying the rule binds each team
wherever it is then. Keeping those addresses was the original decision -- they
are inert the moment the flag is set, and they record where each team sat -- but
it made the round trip a trap, since re-applying the rule enforced addresses
captured before the lift and refused every team that had moved, at exactly the
moment an organiser was trying to let them back in. The release does not bump
`session_epoch`, for the same reason the reaper does not: the policy has stopped
applying, so there is no session left to supersede. The per-user control follows
the same rule, or the guarantee would hold for a contest and break for one team. The same flag is offered
per-user on the create and edit forms, and on the batch-import form, where the
checkbox is only a *default*: a roster row may state `allow_concurrent_login`
itself, and a stated value wins and applies on update as well, because a value
written in the file is the author saying what that user's policy is while the
checkbox only decides for rows that are silent. A silent row updating an
existing user therefore leaves the flag alone, so re-uploading a roster never
reverses a per-team decision, and an unreadable value fails its row rather than
being guessed at -- reading a typo as `false` would silently restrict a roster
and reading it as `true` would silently leave one unrestricted. The user export
emits the field on every row for the same reason, so a roster moved between
contests keeps the policy it left with instead of inheriting the destination's
checkbox.

After the contest ends the policy stops enforcing, so a binding left behind is
already inert -- but `start_time` is editable, and a rescheduled or re-run
contest would begin enforcing again against addresses recorded at the previous
sitting, refusing every team from a seat it never sat in. A reaper
(`web/services/session_lock_reaper.py`, on the same `run_reaper_loop` used by the
task and clarification reapers) therefore releases the bindings of ended
contests. It clears the address only and never bumps the epoch: there is nothing
left to supersede, and bumping would sign out teams still reading their submissions and
the final scoreboard. It works per contest rather than per user, so a cycle costs
the same whatever the roster size. Like every other in-process reaper it is
opt-in, since the stale binding it prevents only arises when a contest is re-run
by moving its start time -- a re-run staged as a new contest carries none.

**Clear IP lock** is not a preference but a *release*, and it is the reason the
feature is safe to turn on at all. A team whose DHCP lease changed, that moved
from wifi to cable, or whose machine died is otherwise locked out for the rest of
the contest with no recourse. So the button sits on each bound team's row --
beside the address it is bound to -- and, unlike **Remove**, stays available
*during* the contest, because a running contest is the only time a lock exists.
It clears the address **and** bumps the epoch, since clearing the address alone
would leave every session bound to it still valid and the first of them would
simply re-bind what the operator just released. It is password-confirmed through
the shared `web:password-confirm` budget and audited at warning severity naming
the released address: handing a running contest's team a fresh start from a new
address is a legitimate recovery, and the audit row is what keeps it
distinguishable from a quiet act of help.

## Team presence and the team status map

Web tracks which contest **teams** are active right now, and two surfaces read
it: the scoreboard's absence marker (shared with the animator) and the team
status map at `/c/{slug}/team-status`. The signal is the shared
`user_presence` service under the `contest` identity domain, written by
`web/services/contest_presence.py` from `enforce_web_default_auth` on every
team's authenticated `GET` once the session policy has allowed the request.
No client change was needed: every contest page already re-fetches the contest
clock once a minute, and that request is authenticated, so presence rides it.
The marker expires after `NOCA_WEB_PRESENCE_TTL_SECONDS` (default 180 s, room
for two missed polls); an explicit logout drops it at once, since that is the
one moment the seat is known to be released. It is best-effort throughout -- a Valkey outage is
swallowed on write and reads degrade to "everyone offline", which lands back on
the sign-in window rather than on a screen of false alarms.

The marker's **value** is the client address, so the same key answers *whether*
a team is present (it exists) and *where* (what it holds). Readers never decide
"online" from the value, so Arena's historical `"1"` and Web's addresses coexist
under one reader.

The **team status map** is a contest section of its own, open to uberadmin,
admin, judge and staff -- the people running the venue -- and therefore not an
administration page, which judges and staff never reach. It shows one card per
team, grouped by site in the enrolled page's order, each in one of three states:
*online* (marker present), *no activity* (no sign-in, submission or
clarification at or after the contest start) and *offline* (the rest). "Never"
is deliberately the shared `load_teams_without_activity` question the scoreboard
already asks, so the two boards cannot disagree on who is late; a team that
signed in during warm-up and competed on that session is therefore offline, not
"no activity" (#270). The address shown is the live one for an online team and the
latest sign-in for an offline one -- possibly the warm-up one, since that is the
seat such a team competed from. The board is
built for triage at three hundred teams: inside a site the empty seats come
first and the online teams fold into a count, a site with an empty seat is
listed before one without, and which empty seat is the alarm follows the
contest phase: before the start a team that has not signed in yet is expected
and folds into the count beside the online ones, and only once the contest runs
is it shown as an empty seat. The
reader's scope and unfolded sites ride the URL, and the page polls its own
current URL through htmx every 10 s and swaps the grid, the shape the
scoreboard uses, so there is no JSON twin to keep in step with the template.
Each state is told three ways on its card -- tint, icon and word -- so the wall
display still reads on a projector, in greyscale and through a screen reader.
The Web routes, service and template are described in
[web/docs/ROUTES.md](../web/docs/ROUTES.md) and
[web/docs/SERVICES.md](../web/docs/SERVICES.md); the shared service contract is
in [SHARED_SERVICES.md](SHARED_SERVICES.md).

## Error responses

Web adds one authenticated-browser policy on top of the shared neutral error
contract described in [ARCHITECTURE_SHARED.md](ARCHITECTURE_SHARED.md). Its HTTP exception handler intercepts every `403` raised by a route,
dependency, or service after authentication, resolves the actor's role from the
validated token, and redirects contest users to `/c/{slug}/` or UberAdmins to
`/uberadmin/`. A danger flash names the role that cannot access the feature.
Normal requests use a `303`, which safely turns denied POSTs into dashboard GETs;
HTMX requests use `HX-Redirect`. An unauthenticated `403` remains an ordinary
HTTP error response.

## Contest data model

The web module owns the contest-side tables of the shared schema. Two of them
carry per-user payloads and contest-scoped configuration, and the clarification
tables carry two kinds of team notification that cannot share one storage
shape.

Contest-user photo and audio payloads live in `users_media`, keyed one-to-one by
`user_id` with cascade deletion from `users`. The table keeps the original photo,
derived avatar, MIME metadata, update timestamps, and an optional MP3, OGG, or WAV
clip. Web routes load this row explicitly so normal authentication and user-list
queries do not fetch multi-megabyte base64 payloads. The animator module reads the
same shared table for team presentation media.

Contest-scoped programming language availability is stored in the `contest_languages`
junction table. The web layer uses `get_contest_languages(session, contest)` as the
authoritative query for contest-scoped language lists; the autojudge continues to use
all active languages from the registry.

### Clarification notifications

Clarifications carry **two** kinds of team notification, and they cannot share one
storage shape. An answer belongs to the team that asked, so its read state is the
row's own `clarifications.answer_read_at`. A judge or admin **announcement** is one row
read by *many* teams, so a per-row scalar cannot express it: read state lives in
`clarification_reads(clarification_id, user_id, read_at)`, a composite-PK junction where
absence means unread. No marker is ever seeded on an ongoing basis — not at contest start,
not when a team is created — which is what makes a team created after publication (a late
registration, a mid-contest addition) correctly see the announcements it missed rather
than being silently caught up. The one exception is a single backfill in the migration
that introduced the table, which marked every announcement then existing read by every
team then existing: without it, deploying the feature would have badged the entire
installed base with the whole announcement history at once, exactly as the earlier
`answer_read_at` migration backfilled from `answered_at` for the same reason. The table is
append-only
(written once at first render, never updated, removed only with its contest or by FK
cascade), so it stays on the server-wide autovacuum defaults with no per-table tuning.
It is deliberately **not** archived in a contest backup: read state is per-team UI state,
and "unread" is the safe default for a restored contest.

Which rows are announcements is **stored**, in `clarifications.is_announcement`
(`Boolean`, NOT NULL, server default `false`), set by `create_announcement()` and never
flipped afterwards. Deriving it from the author's role would have been free — the
contest-scoping join already loads that row — but wrong: `update_user()` can change a
role, which would reclassify historical clarifications in both directions, a promoted
team's old questions becoming announcements and a demoted judge's announcements becoming
questions. The stored flag also makes the team dashboard's two counters *disjoint by
construction* rather than by coincidence: an announcement stores `team_id` as its author,
so the own-answers counter must exclude the flag or a demoted author would be counted
twice in the merged number.

System rejudge announcements reuse the same read markers and list visibility.
They have no contest user author. Their required problem identifies their
contest, and the linked event records who requested the rejudge. Automated
announcements are written with the rejudge event, even after the contest ends.
Manual announcements still follow the existing role and timing checks.

## Problem-set release

Finished contests whose problem set has been released (`is_past` and
`release_problem_set_after_end`) expose their complete problem materials to
**anonymous** callers:
`GET /problem-set/{slug}.zip` (listed in Web's public auth allowlist) streams one
ZIP with an `index.json` manifest plus each problem's full version-6 package
spliced under `problems/{ordinal:03d}-{label}/`. Because the packages are built
with `require_importable=False`, a contest holding an interactive problem whose
validator source was removed still exports. The package-merge step lives in
`shared/services/problem_package/merge.py` and is shared with contest backups.

That flag is deliberately **not** the scoreboard's. Publishing standings and
publishing every secret test case, validator source and editorial are separate
decisions with separate audiences — a contest may release its problems and
editorials for study while standings stay embargoed, or release standings while
keeping test data private so the problems can be reused in a mirror contest — so
each has its own column and all four combinations are legal. Only the second half
decoupled: `is_past` remains an unconditional `AND` in the route, because
publishing secret material mid-contest would break the contest itself. Since
`is_past` derives from `start_time + duration_minutes`, extending a running
contest withdraws the download again, which is the safe direction and needs no
bookkeeping. `release_scoreboard_after_end` continues to gate the scoreboard and
the team submissions download, and the migration that introduced the split
backfills from it, because every contest with a released scoreboard was already
serving this archive. The release archive excludes all checker reference files and their digests
(#395). Its cache accepts sidecars written with that exclusion, so an older
digest-valid archive is rebuilt before it can be served.

Two admin surfaces write the flag, and both are usable in any contest state:
a contest-configuration radio on the metadata form — setting it before the end
arms the publication for then, which needs no scheduler because the gate is
evaluated per request — and `POST /c/{slug}/admin/release-problem-set`, whose
guard is asymmetric: publishing requires `is_past` (arming is the form's job)
while withdrawing is always allowed, serving as both Revoke after the end and
Cancel on an armed contest. An armed contest shows the pending publication and
its Cancel on the admin dashboard, so the decision cannot be forgotten between
configuration and contest end. Both directions are audited through
`shared.services.admin_audit`, publication at warning severity.

Since that endpoint is anonymous, it is Web's most exposed one, and it is
guarded twice. Every request first counts against a per-IP fixed window
(bucket `web:problem-set`, `NOCA_WEB_PUBLIC_RATE_LIMIT_PROBLEM_SET_*`, through
the shared `request_rate_limit` primitive) checked ahead of the gate query, so
a `429` never confirms a slug. Then, when
`NOCA_WEB_PUBLIC_PROBLEM_PACK_PATH` is set, `web/services/problem_set_cache.py`
builds each contest's archive once, publishes it atomically (temp sibling +
rename) with a `.sha256` sidecar, and serves the cached file while the sidecar
digest matches; concurrent first-hit requests are serialized by a per-slug lock,
and the gate check itself is one indexed query per request. Without the setting,
every download is rebuilt — a development-only posture that production refuses
outright, and now refuses at startup: Web will not boot in production without the
setting, because the same directory also backs the contestant-facing per-problem
export. The route's guard remains, so with `ENVIRONMENT=production` and no cache
path it answers
`503` before any query, since in that state every download is refused
regardless of slug. The other anonymous Web read, `GET /c/{slug}/live/feed.json`,
carries its own per-IP window (`web:live-feed`) and a five-second public
`Cache-Control`. Withdrawing a release
also discards that contest's cached archive, so a later re-release cannot serve
an archive built before the problems were edited; the gate, not the discard, is
what makes the withdrawal effective everywhere.

## Problem booklet

Contest admins generate an A4 problem booklet from the Export page
(#269). Web never runs a browser for it. It's the first producer for the
[renderer worker](ARCHITECTURE_RENDERER.md):

1. `web/services/problem_booklet/` turns the contest into booklet parts. Each
   part is a render job written to `NOCA_SPOOL_DIR`, or an uploaded PDF
   statement, which is never rendered.
2. It enqueues the hashes of the render jobs that aren't cached yet.
3. The Export card polls until the renderer has published every part.
4. The download concatenates the parts with pypdf, scaling uploaded pages that
   aren't A4 to fit.

The booklet opens with a cover page (contest name, start date and time in the
contest timezone, URL, and a "Powered by" credit with the brand name and
version) and a
page of contest rules and language commands, both in English. The rules page
repeats the dashboard's coloured phase timeline (live, frozen, and silent),
drawn as SVG so no width travels as an inline style. Every problem follows in
label order, printed like its contestant print view: header with the balloon
colour, figure, statement as authored, resource limits when the contest shows
them, and the public samples, or the visible sample interactions of an
interactive problem. Each problem starts on a new page. An uploaded PDF
statement is inserted as it is, and the rest of that problem starts on the page
after it. Pages are numbered in the bottom-right corner from 1, starting on the
rules page. The numbers are stamped when the parts are merged, because only the
merged booklet knows each page's position, so the numbering runs through
uploaded statement pages too.

Web stores no booklet state. The parts are recomputed from the database on
every request, and each part's content hash names its PDF, so a changed contest
setting simply shows as **Not generated** until the admin generates the booklet
again. The rules page reuses `build_contest_rules_summary`, the view model
behind the dashboard's rules banner, so the printed rules and the screen agree.
With `NOCA_SPOOL_DIR` unset, the card reports that rendering is not configured.

## Contest report PDFs

The Stats page offers **Generate PDF** for its selected site scope. Web
checks the same admin/judge permissions and report-start gate as the HTML
report, snapshots its aggregated data, and submits a `contest_report` job to
the shared render spool. It releases the database transaction before the
shared PDF waiter polls the renderer, for at most 30 seconds. The route returns
a private inline PDF or a retryable `503`; empty scopes return `409`.

The renderer reads no contest tables. It reuses the report partials under
`shared/template/_partials/contest_report`, the shared report stylesheet, and
`shared/static/js/reports-charts.js` and the responsive distribution builder
`shared/static/js/reports-distribution-chart.js`. Its report template fixes the theme to
light and the page size to A4 landscape. Each section starts on a new page;
charts stay intact, while long tables repeat their headers across pages.

The admin **Export** page groups five independent PDF actions: users per site,
all-sites statistics, all clarifications and announcements, all team submissions
with current judging decisions, and complete submission history. The user
roster is available before contest start and replaces the admin dashboard's
direct download action. It uses the document template, shares schedule and
ranking content with the problem booklet, and groups users by site and role.
A summary page between the rules and detailed rosters counts users by site and
role, including unassigned users, with totals. Each site starts on a new page
with a shaded heading; fixed column widths align the role tables across the
entire roster.
The Stats page retains its
site-scoped PDF shortcut and existing judge access. Detailed record PDFs use
admin authorization because they expose author and judge identities, private
clarifications, and hidden records. They become available after contest start;
empty record sets produce explicit empty reports.

`contest_records_pdf_service` builds plain-data snapshots without submission
source code. It uses the existing active-judgment selection and includes only
that attempt's human confirmations and latest chief override. The renderer
prints clarification text on flowing A4 portrait pages and submission tables
on A4 landscape pages with repeated headers. Both record PDFs show elapsed
time as HH:MM:SS with truncated minutes underneath. Submission rows abbreviate
Submission IDs with absolute review links, use problem letters with a final problem
legend, display language name/version with ` - `, and show `N/A` for unused
human stages. It adds the actual UTC rendering
time, footer, and page numbers. Identical content reuses the cached document;
the printed generation time therefore remains the cached PDF's rendering time.
Both routes release the transaction before the same bounded renderer wait.
Deploy the updated renderer before exposing the new Web actions: older workers
do not recognize the `contest_records` template.

## Contest backups

Contest **backups** are versioned independently, and the format is now at **version 6** —
which the server restores, and *only* version 6. Strict row validation compares each archived row
against the *live* table, so every column added to `problems`, `clarifications` or `users` forces a
bump: version 2 introduced the stored strategy, version 3 the nullable editorial, version 4 the
stored announcement flag, version 5 the `public_export_generation` counter, and version 6 the four
team session-binding columns.

Version 6 is also where the archive stops treating a row as one kind of thing. `users` now carries
both contest *policy* (`allow_concurrent_login`, an organiser's decision, restored as archived) and
live *session state* (`session_epoch`, `locked_ip`, `locked_at`, which describe sessions of the
contest that was archived and exist nowhere in the restored copy). Restore preserves the first and
resets the other three, so a restored contest cannot bind a team to the address of a machine that
went home with the contest that was backed up.

Support for versions 1 to 4 was **deliberately dropped** with the version 5 bump, and the
simplification is
the point. Each retired version needed its own set of columns-it-predates plus an inference rule for
what those columns would have held — the validation strategy guessed from validator-row presence, the
announcement flag guessed from the archived author's role — and every such rule was a place where the
integrity checker and the restorer could disagree, admitting an archive that validates as one kind of
row and restores as another. Keeping them in step required a shared predicate per rule, written once
and consulted from both sides. Version 5 states every column, so the inference layer is gone
entirely, along with the two modules that held those predicates and the "version 1 covers two archive
shapes" ambiguity that motivated them. An older archive is refused with a message naming the
supported version rather than restored approximately.

## Contest event log

The contest event log (#391) records every unusual change to a contest:
rejudges, verdict overrides, users added or edited after the start, early start
and end, settings and chief-judge changes, scoreboard and problem-set releases,
and limit changes. It is a record, not the mechanism: each action keeps changing
its own data and writes its event in the same transaction, so a rolled-back
action leaves none.

- **Table.** `contest_events` (`shared/db_schema/contest_event.py`) is
  append-only: kind, contest time in seconds since the start, the actor (contest
  user or UberAdmin, mutually exclusive) with a label snapshot, visibility
  (`public` or `staff`), a reason category and free-text reason, references to the
  affected problem, submission, team, task and clarification, an optional
  `caused_by_event_id`, and a `{"public", "staff"}` payload. It keeps the default
  autovacuum settings: low volume and no retention loop.
- **Ownership.** `web/services/contest_event_service/` is the only writer and
  reader. Each kind has a fixed visibility (`shared/contest_events.py`) and a typed
  payload schema (`shared/contest_event_payloads.py`), enforced on write, on backup
  restore, and on the public read path.
- **One event per action.** Primary events are written after the action's own
  checks pass, with decisions taken under the row lock the action already holds
  (contest row `FOR NO KEY UPDATE`, submission lock, or the problem's save lock).
  Lock order: contest before user, and a problem's key share before its
  submissions, so a rejudge waits for an in-flight limit save rather than
  deadlocking with it. Consequence events name their primary through
  `caused_by_event_id`. A no-op, an empty batch or a request that loses a race
  writes nothing.
- **Per-submission detail stays.** `submission_judgment_audit` and
  `verdict_overrides` remain the per-submission detail and gain a
  `contest_event_id` link instead of a new `request_origin` value per cause. The
  `model_hook` audits an action causes are stamped through a session scope
  (`web/models/submission_invariants.py`); ordinary judging transitions stay
  unlinked.
- **Readers.** The staff **Contest events** report (`/c/{slug}/stats/events`
  and its PDF, roles UberAdmin, admin and judge) shows every row. The public
  projection (`list_public_events`) exposes only public rows, and from them only
  the kind, time, problem, category, actor and re-validated public payload; it is
  the contract #392 builds the scoreboard list and the animator ticker on.
- **Backups and removal.** Backups carry the log from format version 10
  (pending), and contest removal deletes it with the contest.

## Permanent contest removal

Permanent inactive-contest removal coordinates all three infrastructure
boundaries synchronously. Web locks and rechecks the inactive contest row,
collects its database and runtime identifiers, and requires strict Valkey
cleanup before changing PostgreSQL or files. It then moves each problem's PDF,
Markdown, and test-case directory into guarded same-filesystem quarantine and
deletes the contest graph in one PostgreSQL transaction. The transaction also
adds one warning-level `contest_deleted` security event containing only the
acting UberAdmin ID, that UberAdmin's username as the event actor label, and the
deleted contest ID. A pre-commit failure rolls back the
database and restores the quarantine; a successful commit erases it. Global
languages, global problem categories, UberAdmins, unrelated contests, and
existing security events remain outside the deletion graph.

## Non-scoring solution tests

JUDGE, ADMIN, and UBERADMIN actors can run a candidate solution against any problem
in an active contest through the real compiler, sandbox, limits, test cases, and
custom validator, and see a verdict — with zero effect on the competition.

The runs live in their **own** tables (`solution_test_runs`,
`solution_test_case_results`) rather than behind an `is_test` flag on
`submissions`. A flag would make correctness depend on every present and future
consumer remembering `WHERE is_test = false`, and a single missed filter silently
corrupts standings. Separate tables make leakage into standings, balloons, Submissions,
reports, feeds, and exports **structurally impossible** rather than test-enforced.
The worker enforces the same boundary by signature: `process_solution_test_job`
takes no Valkey handle, so it cannot publish a verdict event, invalidate the
scoreboard cache, or create a balloon task.

Execution semantics mirror real submissions rather than profiling: an ordinary
problem runs *every* test case and aggregates the verdict, while an interactive
problem stops at the first case that does not end `AC` — the custom validator
replay's own contract. Interactive attempts are routed to the solution-test tables
by an `attempt_target` axis independent of `domain`, since a solution test always
runs against a *contest* problem.

Each ordinary case-result row snapshots the executed problem input, expected
output, and submission output for later diagnosis. Each value is capped at 10
KB, including an explicit truncation marker, so one run cannot duplicate
unbounded test data in PostgreSQL. Interactive runs retain their transcript
instead because they have no static expected output.

Runs reuse `JudgmentStatus` so the autojudge state machine is reused verbatim.
They share the contestant queues and the `priority=contest.is_running` rule, are
retained for the life of the contest and purged only by permanent contest removal,
and are **excluded from contest backups** exactly as Auto-Limit profiling runs are.

## Result visibility and scoreboard refresh

The public Web and animator boards withhold submissions after
`stop_updating_scoreboard`; verdicts for earlier submissions remain live during
full silence. Team Submissions remain live until `stop_answers_after`, then withhold
only later submissions. `team_result_visibility.py` supplies sanitized Submissions
result objects and the dashboard's SQL eligibility predicate. The solved shelf,
first-solve stars, pending counter, HTML attributes, and forged query filters
follow that same private rule. Final release after the end removes it.

Scoreboard keys include phase, policy, and the shared result generation. Frozen
and released-final entries expire after 5 s and receive result invalidations.
HTMX swaps the full dynamic region every 30 s while running and 60 s after
the end, including after final release. The site filter stays outside it.


Public problem and sample ZIP cache sidecars record the package format version
alongside the digest and problem generation. Whole problem-set cache sidecars
record the format version and digest as JSON. Older sidecars rebuild in place,
so a deployment of v5 cannot keep serving the previous export naming policy.

### Judging updates

Scoreboard refreshes load the public rejudge log and pending problem labels
independently of cached standings. This applies to global and site views, and
to live, frozen, and released final standings. The rejudge history stays
visible when a column returns to its normal appearance. The submission-time
freeze still determines which results may appear.

Ordinary rejudges leave one pending row for each affected problem. Judging-data
fixes use their existing pending generations. The Web reconciler follows the
linked audit members to their current judgments and settles each problem under
its publication lock. A completion event, a team announcement, and removal of
pending state commit together. An unconfirmed machine verdict keeps the work
pending.

### Test-case explanation authoring

Judgment-data pending rows and individual case forms use the shared
statement-feature EasyMDE editor. Each explanation has independent source,
preview, cursor, and undo history. Input/output fields remain plain text.
The local-only explanation policy is enforced before the complete action saves;
422 responses retain submitted source and sparse indices. Large cases retain
the offline ZIP workflow. Public samples keep their existing visibility and
rendering rules; interactive case explanations remain notes for judges.


## Complete submission history PDF

The administrative `submissions-history.pdf` export shares the judging-history
batch loader and interpretation with submission review. It reads all judgments,
including FAILED and SUPERSEDED, and joins recorded dispatches and their last
cases through shared set-based diagnostics queries. It never applies scoreboard
freeze rules. Rejudge actors, current roles, both batch creators, and reasons
come from the existing audit graph; no parallel audit source is introduced.

Its data cache uses a separate history key and the existing report generation.
Web session commits invalidate metadata, identities, and human decisions;
worker commit owners invalidate dispatch, case, retry, hold, and result writes.
Operational changes therefore also invalidate the statistics report cache.
Web releases the transaction before waiting for a `submissions_history` render
job. The PDF flows on portrait pages without a page-count ceiling, retaining
the normal renderer timeout and retry behavior. Deploy the updated renderer
before exposing the new action; older workers do not know this template.

## Terminology: remaining Run/Runs uses (#371)

The Web module names a code submission **Submission**, one judgment of it
**Judgment**, and one operational execution attempt **Dispatch**. The former
`/c/{slug}/runs*` family, the `contest_runs*` endpoint names, and every
submission-named artifact (templates, scripts, chart keys, counters, report
fields) were renamed accordingly; the old URLs answer `404` with no redirect.
"Run"/"runs" survives only in these classified uses:

**Execution (a run is an execution, not a submission):**

- Solution tests: `SolutionTestRun`, `solution_test_runs`,
  `solution_test_case_results`, `run_id`, `RUNS_PER_PAGE`,
  `list_solution_test_runs_paginated`, `create_solution_test_run`,
  `_solution_test_status.html`, the "Run solution test" button, "Showing your
  own runs", and the `runs` pagination variable on the solution-tests pages.
- Language compile/run commands: `run_cmd`, `run_image`,
  `SHOW_COMPILE_RUN_CMDS`, and the "Run:" label of the language-info partial.
- Auto-Limit profiling runs: `ProfilingRun`, `profiling_runs`, and the
  "profiling run(s)" wording on the Limits tab and the contest import page.
- The `running` state of a judgment in the "Judgment" filter
  ("Not done (pending, running, failed, held)").
- "Run(s)" as a verb in docstrings and comments ("the contest runs", "the
  check runs before...", `run_reaper_loop`, "run the migration").

**Other meaning:**

- "Running total" (cumulative) in the `submissions_time.html` legend and the
  corresponding chart series ("Cumulative submissions").
- The "Not run yet" overlay label in `shared/static/js/reports-charts.js`:
  contest time that has not elapsed, shaded past "now" on the time axes.

**Out of scope:** Arena, autojudge, rating, animator, and the database schema
(`solution_test_runs`, `profiling_runs` tables, their indexes and constraints,
`per_run_time_limit` columns).

## Output-checker reference downloads (#13)

An output checker's public samples show like a standard problem's: full text,
stacked, in the shared `_partials/sample_test_cases.html`. The sample output
is public. Authorized editors manage each private reference on the judgment
pages. The routes recheck the actor's role while holding the problem row lock.
Sample and reference downloads hold `FOR KEY SHARE` and check the edit journal
before reading, so a concurrent reorder cannot make a download serve another
case's file. Public problem pages, standalone print, multi-problem booklets,
public archives, and the per-case edit form use `locked_problem_connection`
to check the edit journal under the problem lock. Rolling back the Core
savepoint releases the lock and leaves the caller's ORM objects usable.
Contest backups also fence their reads of judging data.


## Judging-data fixes

After the start, a correction requires current-password confirmation, a reason
and the count of submissions to rejudge. The editor serializes against the
contest start and submission admission. It commits a new artifact generation,
an audit event and one replacement judgment per submission. The worker pins
test data and the active validator revision to its dispatched snapshot.

A periodic Web reconciler tracks replacement chains and writes the completion
event after every member settles. The pending state and completion event drive
the scoreboard and reveal behavior described above.

Web and AutoJudge share a balloon reconciler. Under the problem lock it compares
the live delivery queue with current final judgments. It moves the star to the
first solver, removes unclaimed deliveries and queues typed retrievals for
deliveries someone may have handled. Rejudge settlements and verdict overrides
link their staff-only task events to the initiating action. During a freeze,
only pre-freeze solves can decide the star. After the contest ends the task
reaper closes open retrievals and verdict changes leave balloon tasks alone.
