# NOCA Arena Module Architecture

This document describes the `arena/` module: the public-facing FastAPI
application for Arena users (default port 8001), with its own identity domain
separate from contest users and uberadmins. It covers what the module owns,
its default-deny access control, Google sign-in, the pseudonymous identity and
age shield that protect minors, parental consent, and the Arena-owned tables of
the shared schema. Read [ARCHITECTURE.md](ARCHITECTURE.md) first for the module
boundary, and [ARCHITECTURE_SHARED.md](ARCHITECTURE_SHARED.md) for the problem
model and security contracts Arena shares with Web.

Related references:
- [ARCHITECTURE.md](ARCHITECTURE.md) for the system overview and the boundary between modules
- [arena/docs/ROUTES.md](../arena/docs/ROUTES.md) and [arena/docs/SERVICES.md](../arena/docs/SERVICES.md) for arena-layer responsibilities
- [ARENA_GOOGLE_OAUTH.md](ARENA_GOOGLE_OAUTH.md) for the Google sign-in configuration
- [ARENA_BADGES.md](ARENA_BADGES.md) and [ARCHITECTURE_RATING.md](ARCHITECTURE_RATING.md) for badges and rating cycles
- [AIREVIEW_FLOW.md](AIREVIEW_FLOW.md) and [ARCHITECTURE_AIASSISTANT.md](ARCHITECTURE_AIASSISTANT.md) for the AI review pipeline
- [FASTAPI_FLASH.md](FASTAPI_FLASH.md) for the flash-message pattern

## Responsibilities

The arena module is the public-facing FastAPI application for Arena users. It owns
Arena signup and login, OTP-protected accounts, login history, LGPD age-gate handling,
Arena submissions, classes (teacher-owned groups with dated membership history, a
self-service registration-request workflow and a private notice board of permanent
notices), problem sets (teacher-owned, scheduled
problem collections within a class; students may opt a submission into a set at submit
time to make it visible to the teacher, and post-deadline rating snapshots freeze each
student's AC totals), and Arena-specific user identity separate from contest users and
uberadmins.

Arena also serves the platform announcement board described in [ARCHITECTURE_SHARED.md](ARCHITECTURE_SHARED.md): the
anonymous list and detail pages under `/announcements` (a sidebar entry for
everyone), and `ARENA_ADMIN`-only management under `/admin/announcements` that
publishes through the same shared service and editor Web uses, with one Arena-only
control -- the `required` checkbox, chosen once at publication and stored now, whose
acknowledgment pop-up is a separate feature.

The public dashboard shows recent platform news within a 14-day window. For
logged-in users, a second card lists the newest notice from each actively
registered or owned class within that same window, newest first. Ownership
qualifies even without enrollment. The read-only
`arena_class_board_dashboard_service` selects these notices in one query, using
latest membership status or current ownership. Class dates and administrative
access alone do not qualify a class.
Reading or acknowledgment does not hide recent notices, and loading the card
records no view. Guests never query or receive this private class data.

Teachers and Arena administrators can also attach one current Markdown feedback
message to a student's work across a problem set after that student has made a
set-tied submission. The record is keyed by problem set and student, and the
student-facing problem-set detail renders it through the shared Markdown
pipeline. Each save creates an Arena notification that links back to that detail
page; deletion withdraws the current message without creating a notification.

## Problem lifecycle and assignment history

Arena separates three lifecycle operations. Ordinary delete is limited to an
unretired disabled draft that has never been submitted to or assigned. Retire
is reversible, forces the problem disabled, removes it from discovery and new
assignment, and preserves existing assignments and submissions. An Arena
administrator may unretire it to disabled draft state. Purge is the exceptional,
password-reconfirmed destructive path; it shows an exact dependency review,
refuses in-flight work, records an audit reason, and notifies set managers.
The definition editor disables ordinary deletion when these conditions are not
met. It distinguishes submission history from problem-set membership and names
every blocking set, its schedule, and its managing teacher before confirmation.

Each problem set carries a language policy (`arena_problem_sets.language_mode`):
`ALL`, the default every pre-existing set received, follows the active language
catalog, including languages enabled later; `SELECTED` accepts only the rows of
`arena_problem_set_languages`. `language_mode` is a VARCHAR with a CHECK rather
than a native PostgreSQL enum, so the column was added portably and can grow
without `ALTER TYPE`. `arena_problem_set_language_service` is the one rule used
by the manage page, the problem-detail selector and the submission service. The
submission service enforces it for set-tied submissions under the set row lock,
after the closure checks and before any write; a policy edit takes the
derived-data lock and then the same row lock, so a concurrent tie sees either
the old policy or the new one, and edits are refused once the set is closed
until an administrator reopens it. Changing the policy never touches earlier
submissions or rejudges. On the problem page the opt-in tie only flags excluded
languages and blocks Submit for that combination; the fixed tie lists only the
accepted ones.

Open problem sets remain editable after students submit. Removing a problem
nulls those submissions' `problem_set_id`, making them private. Membership
freezes only when the set closes or its snapshot is created. Explicit closure
writes the snapshot in the request transaction. Natural deadline closure is
captured at the start of the next single-replica rating cycle, before problem
ratings are recomputed. The snapshot owns the historical Arena number and title
and every submitting student's best verdict, accepted rating, and submission
counts by final verdict, all from the same active-judgment read. Its nullable
live-problem foreign key uses `ON DELETE SET NULL`, so purge renders a
non-linkable placeholder without changing the problems students faced, report
columns, accepted counts, frozen submission counts, or frozen totals. The
class-report CSV reads those counts only when `verdict_counts_frozen_at` is
populated; older sets that cannot be backfilled faithfully have empty verdict
blocks. Reopening discards the counts with the other snapshots and clears the
marker. See the [v24.0.0 runbook](../MIGRATE_BEFORE_v24.0.0.md).

A closure is also what the similarity worker analyses, and the report that reads
its results (`arena/services/similarity_report/`) is a read-only projection onto
the current roster; see [ARCHITECTURE_SIMILARITY.md](ARCHITECTURE_SIMILARITY.md#authorized-queries-and-evidence-arena).
Similarity report serialization uses compared-only indexed matrix/aggregate
rows and a single server-owned pair URL template. Sparse display overrides
preserve score text and colours across four-decimal transport rounding. The
single-problem endpoint serializes only its requested matrix; see the
[JSON contract](../arena/docs/ROUTES.md#compact-similarity-report-json).
Arena compresses responses of at least 1,000 bytes using Starlette gzip at
level 6 when negotiated, while SSE and pre-encoded responses bypass it.

A closure is also what the similarity worker analyses. Its results
(`arena_similarity_runs`, `arena_similarity_pairs`) are derived data of one
closure, so reopening deletes them in the same transaction and increments
`arena_problem_sets.closure_generation`, which keeps a result still being
computed for the old closure from ever being stored for the next one. Deleting
a set takes `arena:derived-data` first and removes them by cascade. A tied
submission is accepted only after the set row lock is held, with the set not
frozen and the deadline judged by a clock read after the wait, so nothing can
join a closure once it is recorded. See
[ARCHITECTURE_SIMILARITY.md](ARCHITECTURE_SIMILARITY.md#life-cycle).

Editorials may contain absolute HTTP(S) links and external images. The viewer and the
problem create/edit documents opt into a wider `img-src` through
`allow_external_images`; editorial PDFs list each external image as a source link instead of
fetching it (see [ARCHITECTURE_RENDERER.md](ARCHITECTURE_RENDERER.md)).

Disabled and retired problems use one access predicate across detail, print,
editorial, statistics, exports, samples, favourites, and submission routes.
Administrators, the editor-owner, prior submitters, managers of referencing
sets, and active students in those sets retain access. New private submissions
and new assignments require an enabled, non-retired problem; a retired problem
continues to accept submissions through an existing open assignment.

Purge shares `arena:derived-data` with the rating worker and acquires it before
problem, set, user, submission, and judgment row locks. It intentionally leaves
derived ratings, rankings, statistics, heatmaps, and histories for their next
successful worker cycles rather than rebuilding them inside the request. It
forces the next badge pass to be a full reconciliation. Public Arena numbers are
sequence-backed and never reused. The purged problem's similarity pairs go with
its submissions by cascade; the membership snapshot keeps it marked unavailable,
which a similarity reader must not present as a score of zero.

Arena judgments distinguish contestant outcomes, broken problem assets, and
worker infrastructure failures. Infrastructure failures keep the judgment
non-terminal and store only a finite reason code, retry deadline, attempt count,
and optional operator hold. Participant and teacher reads never expose worker
tracebacks. An operator resumes a held judgment by explicit id after repairing
the worker; the account, submission, and judgment locks prevent that recovery
from racing account deletion or a replacement rejudge.

When `NOCA_ARENA_GOOGLE_OAUTH_ENABLED` is set, Arena additionally serves Google
sign-in under `/auth/google` (`arena/routes/auth_google.py` for start, callback,
link and unlink; `arena/routes/auth_google_complete.py` for the step that collects
the date of birth and terms Google cannot supply). The trust model, the gate reuse,
and the placeholder-password decision are described below under [Google sign-in](#google-sign-in).

Public account creation checks user and guardian email domains against a
disposable-domain set in Valkey before account writes. Guardian replacements use
the same policy in `user_email_service.atualizar_email_responsavel`, covering
pending password and Google signup flows. The normal upstream `domains.txt`
list is used instead of `domains_strict.txt`: the strict greylist includes
permanent anonymous-signup providers, which Arena does not intend to block.

Password signup checks domain policy before looking up accounts to prevent
enumeration. Google-first signup checks canonical email collisions first,
because Google has verified ownership; an existing account receives linking
instructions even when its domain is disposable.

The lifespan creates `DisposableEmailService`, which schedules one startup
refresh check and cancels in-flight refresh work at shutdown; there is no
periodic loop. Each check is one pipelined Valkey round trip. A missing list,
or one older than 72 hours, schedules a background refresh that the request
never awaits; a short `SET NX EX` lease suppresses duplicate fetches across
replicas, and a staging-set `RENAME` publishes atomically. Processes hold no
copy of the list, and domain parsing runs in a worker thread through
`asyncio.to_thread`. Failed updates retain the stale list; with Valkey or the
list unavailable, signup is permitted and the degraded state is logged. This pre-creation check is independent of optional paid IPQS
reputation analysis, which still runs after signup. See
[Arena services](../arena/docs/SERVICES.md#disposable_email_servicepy) and
[Valkey state](VALKEY_CACHING.md#what-is-not-a-cache) for refresh and fallback
details.

## Two problem taxonomies: categories and collections

Arena classifies a problem along two deliberately different axes.

**Categories** (`arena_problem_categories` + the `arena_problem_category_map`
junction) are technique tags. A problem has *many*, and the public filter ORs
them: selecting `arvores` and `grafos` returns problems in either.

**Collections** (`arena_collections`, plus the nullable
`arena_problems.collection_id` foreign key) name an *event* -- ICPC, Maratona
SBC, InterIF -- or a *class* -- Iniciantes, Expressões regulares. A problem
belongs to **at most one**, which is why the link is a column rather than a
junction table: the cardinality is then enforced by the database, not by
application code. The foreign key is `ON DELETE SET NULL`, so deleting a
collection unfiles its problems instead of deleting them.

The second axis exists because one OR-filter could not express a question users
actually ask. With only categories, "InterIF problems about trees or graphs" is
unstatable: `interif OR arvores OR grafos` also returns every Maratona SBC
problem. The collection scope **ANDs** with the category OR-set, so it narrows
rather than widens, and the question becomes expressible.

The two axes overlap in the data today and that is intentional. Six of the
existing category slugs (`icpc`, `ioi`, `obi`, `ncpc`, `maratona-sbc`,
`interif`) are origins rather than techniques. Introducing collections migrated
nothing: those categories stay exactly as they are, collections ship empty, and
they are populated deliberately afterwards, so no existing filter or saved link
changed meaning on the day the feature landed.

The two axes also differ in how much they carry. A category has a badge color;
a collection carries reference metadata (website, Markdown description and an
optional uploaded logo) rather than a badge color.

What they do share -- slug normalization and its stop-word list, the
128-character caps -- lives in `arena/services/taxonomy_validation.py`, so a
change to one axis cannot silently diverge from the other. That module also
holds the category-only color helpers (the `#RRGGBB` rule and the random badge
color), alongside the WCAG contrast picker `BadgeColorMixin`
(`arena/models/mixins.py`); per-row category colors are painted from
`data-swatch-color` by `shared/static/js/swatch-color.js` rather than by inline
styles.

Browsing has two entry points. `/problems` is the catalogue, with a
single-select collection filter beside the category checkboxes. `/collections`
is a public index of cards -- one per collection plus an "All collections" card
-- and each card links into `/problems/c/{slug}`. Legacy query scope redirects
with 302 and preserved filters. The scoped view
is deliberately the same catalogue page rather than a second listing, so search,
sort, language, judge type, pagination, and the category filter keep working inside a scope
with no duplicated code. An unknown `collection` slug is a 404 on the public
list: rendering an empty catalogue under no name would be indistinguishable from
a collection that genuinely has no problems.

## Statement language

Every Arena problem records the natural language of its statement in
`arena_problems.statement_language` (`pt`, `en`, or `es`; nullable while unknown), which
both problem lists expose as a filter and the problem package carries as the optional
`statement_language` key. The value is normally derived rather than typed: the author may
leave the form on "detect automatically", and `arena.services.statement_language_service`
detects it with `lingua`. An explicit choice that disagrees with detection is refused until
the author confirms it, and an import that stated no language is flagged for the importer to
verify. Rows predating the column are filled by
`scripts/arena/backfill_statement_language.py`, which only ever writes rows whose language is
still NULL.

## Default-deny access control

Arena access is **default-deny**: a single global FastAPI dependency
(`arena.dependencies.access_control.enforce_arena_authentication`, registered on
the app in `arena/main.py`) requires a valid logged-in session for every route
except a small public allowlist — `/dashboard`, the `/problems` list (the problem
*detail* page and sub-resources stay protected), `/legal/*`, `/help/*`,
`/announcements/*` (the public announcement board; its `/admin/announcements`
management stays gated), the entire `/auth/*` namespace (login, signup, the
Google sign-in routes, and the other pre-login flows), `/`, `/health`, and the root
favicon assets. The gate reads only
`request.state.validated_token` (populated by `ArenaAuthMiddleware`, no database
I/O) and raises `HTTPException(401)`, which the Arena exception handler turns into
a login redirect (HTML), an `HX-Redirect` (HTMX), or a plain 401 (API). Per-route
`get_current_arena_user` / `require_arena_*` dependencies still apply full
database gating and role checks on top of the gate. New routes are therefore
protected automatically unless their path is added to the allowlist.

## Terms of Service reset

Publishing new Terms of Service or a new Privacy Policy retires every acceptance
already on file, so `ARENA_ADMIN` can clear them all from
`GET /admin/dashboard/terms` (`arena/services/admin_terms_service.py`). The reset
is one bulk `UPDATE` rather than a per-row loop because it must be atomic -- a
partial one would leave two populations bound to two different documents -- and
the acting admin's own acceptance is re-dated to now rather than cleared, so the
operation can neither end the session performing it nor strand that admin at an
acceptance screen Arena gives them no other way to reach. What makes it *effective* is optional and explicit: the acceptance
gate runs at **login**, so clearing the flag alone leaves a live session browsing
under the retired documents until its cookie expires, and a `sign_users_out`
checkbox therefore bumps `session_version` in the same statement to invalidate
every affected session at once. The choice is per reset because a terms change
that merely clarifies wording does not warrant signing an entire user base out
mid-submission, while one that changes what users consent to does.

## Authentication state

`ultimo_login`, `ultimo_otp`, `session_version`, `precisa_trocar_senha` and
`dta_marcacao_troca_senha` live in `arena_user_auth_state`, a 1:1 table with `arena_users`
(PK = FK, `ON DELETE CASCADE`), so logins, OTP use, session invalidation and the forced-change
flag never advance `arena_users.updated_at`. Password, 2FA configuration, permissions and
profile edits still do. `ArenaUser.auth_state` loads with `selectin` (a joined load would turn
`SELECT ... FOR UPDATE` into an outer join PostgreSQL rejects) and same-named attribute proxies
keep reads working.

The row is created with the account (registration, Google signup, seed scripts). A user without it
cannot sign in and no session of theirs validates; nothing creates it implicitly, and admin pages
still list and delete such an account so it can be repaired. `session_version` bumps are atomic
SQL increments, and the password change writes the hash and the state in one transaction through
`user_auth_state_service.apply_password_change`. OTP replay detection locks the row, so two
concurrent requests with the same code cannot both succeed. OTP validation also re-reads the
account under those locks: a login that began before an administrator disabled 2FA or revoked
sessions is rejected, because the pending-2FA token carries the `session_version` the login began
with (claim `sv`) and the 2FA step compares it with the locked row. Locks are always taken in the
order account row, then state row, matching deletion and the terms reset.

## AI credit balance

The AI backend credit balance lives in `arena_user_ai_credits`, a 1:1 table with `arena_users`
(PK = FK, `ON DELETE CASCADE`, `CHECK (ai_backend_credits >= 0)`), so top-ups, consumption and
refunds never advance `arena_users.updated_at`. `arena_ai_credit_transactions` remains the
history. Every movement is one atomic SQL statement on the balance row (`UPSERT ... RETURNING`
for top-ups, `UPDATE ... WHERE balance > 0 RETURNING` for consumption and the worker's
`UPDATE ... RETURNING` refund) followed by the transaction row in the same database transaction,
so concurrent movements never lose an update, the account row is locked before the balance (an AI
review request, a top-up and the worker refund all take that order, so none can deadlock), the last credit is never spent twice, and
`balance_after` is the value that statement produced. The `aiassistant` worker uses only the
shared Core table. Registration creates the row with the initial five credits.

## Administrative lockout resolution

Arena authentication throttle keys contain HMAC-SHA256 account identifiers,
not clear email addresses. The admin lockout dashboard therefore resolves active
account locks through `arena_user_throttle_hashes`, a materialized forward index
with a composite primary key over the secret generation, identifier hash, and
user id. Which secret derived a hash is part of its identity, because rotating
`JWT_SECRET_KEY` invalidates every hash at once; that generation lives once per
secret in `arena_throttle_secret_versions` and is referenced by a 4-byte integer
rather than repeating a 64-character fingerprint on every row, which would
otherwise make the primary-key index larger than the table it indexes. Dropping
a generation cascades to its mappings, which is how a rotation retires the old
hashes. The composite key intentionally permits one hash to map to several
users: a normalized email for one account can equal a canonical email for
another account. The UI lists every match deterministically and reports
unmatched identifiers without attempting to reverse or expose them.

`arena/services/user_throttle_hash_service.py` maintains the index. New-user
registration writes the user and hash rows in one transaction. Arena startup
reconciles the index, but is gated: one indexed anti-join asks whether any user
is missing from the current generation, and a boot that changes nothing stops
there. Rebuilding unconditionally would rewrite every row on every boot,
making readiness scale with the user count and producing a table's worth of dead
tuples per restart. When a rebuild is required -- a backfill after this
migration, a `JWT_SECRET_KEY` rotation, or a genuine gap -- it streams user
identities in batches of 1,000, computes each batch's HMACs in a worker thread,
and commits once, so a user's rows are complete or absent but never partial;
obsolete generations are deleted only after the replacement is ready. Index
writes are therefore low-churn, so the table uses the server-wide autovacuum
defaults.

The dashboard request now scales with active locks rather than registered users.
It scans Arena lock keys once, obtains TTLs from Valkey through 500-key pipeline
batches, and resolves account hashes through indexed database queries capped at
1,000 hashes each. A Valkey failure or incomplete TTL batch makes the list
unavailable rather than silently presenting a partial or empty result.

## Reverse-geocoder relay

Arena's reverse-geocoder relay, the profile reverse-geocoder proxy
(`POST /user/profile/location/detect`), is governed by
`arena/services/geocode_service.py` rather than by the route. The provider's usage
policy is stated **per application** — Nominatim allows one request per second for the
whole deployment — so a per-user cap alone cannot honour it. A detection is capped per
user, then answered from a Valkey cache of each 0.001-degree cell (about 100 m), and
only a cache miss consults a deployment-wide gate whose per-second pacing and windowed
budget are decided in one atomic Lua step against *Valkey server time*, so replicas
cannot disagree and a request refused by pacing burns no budget. That gate is the one
limiter in NOCA that **fails closed** -- on any Valkey failure, not merely an
unreachable server -- because `request_rate_limit`'s fallback is process-local, so an
outage across N replicas would multiply the upstream budget by N, and a `503` that calls
nobody is the safe answer. It also has no off switch: `ARENA_REVERSE_GEOCODER_ENABLED`
disables the proxy itself, and headroom comes from raising the ceilings rather than from
skipping the gate. The provider call itself runs in a worker
thread, since the underlying `NetworkService` is synchronous and would otherwise stall
the event loop for a full upstream round trip.

## Google sign-in

**Google sign-in is Arena's first external identity provider**, and therefore its
first *trust* relationship with a third party rather than merely an outbound call:
an assertion made by Google decides who someone is. It is off by default
(`NOCA_ARENA_GOOGLE_OAUTH_ENABLED`), and while off every `/auth/google` route
answers the same `404` an unknown path does -- except `GET /auth/google/blocked`,
deliberately left reachable so a visitor already refused there for being under 13
can still see why even after the feature is later disabled -- so a deployment
that has not registered an OAuth client is otherwise indistinguishable from one
built before the feature existed. Nothing else in NOCA depends on it: the session
it produces is the same local HS256 JWT the password form produces, logout is
unchanged (Google's session
is not Arena's to end), and `ArenaAuthMiddleware` and the access-control gate see
no difference between the two doors.

The identity trust is deliberately narrow. Google is believed about exactly two things --
the stable `sub` claim and whether it verified the address. The optional name and picture
claims are presentation hints, never authorization evidence.
`arena_user_google_identities.google_sub` is the join key, never the email,
because a Google account's address can change while its subject identifier cannot;
an unverified address is refused outright; and a Google address that matches an
existing Arena account is **not** auto-linked, because possession of an address
would otherwise be enough to take over an account. Linking happens only from an
already-authenticated session, which is what makes "the email need not match" safe.

The matching-address case is the easy one: the callback refuses to create a
second account and tells the visitor to sign in and link from the profile. A
Google address that *differs* from the user's Arena address is indistinguishable,
at the callback, from a genuine new user, so it creates a Google-first account that
holds the subject -- and the real account can then never link it, because the
subject's `UNIQUE` constraint is doing exactly its job. The completion form
therefore offers an "I already have an account" exit
(`arena/routes/auth_google_existing.py`) that changes the rule's *shape* without
weakening it. Leaving the form parks the orphan's id in a time-bounded session
marker (`pending_google_existing_uid`, thirty minutes) and sends the visitor to
the password login, whose page defaults its `next` to a confirmation page while
that marker is live. The claims are not copied anywhere: the orphan's own identity
row holds them. Nothing is hooked into the post-login chain -- the chain is spread
over three routes and the terms gate drops `next`, so the confirmation is simply
where `next` lands once terms, 2FA and a forced password change have all run. It
is an authenticated page that names the Google address, and only its explicit
`POST` re-creates the identity under the signed-in account and deletes the orphan
in one transaction (`google_signup_service.transfer_pending_signup_identity`),
guarded by `describe_pending_google_signup(orphan) == "needs_completion"` so a
completed account is never removed by this path, and deleting with a Core
`DELETE` because the ORM mapping cascades through collections the async session
cannot lazily load. The identity is thus still bound only from an authenticated
session, on an explicit action, so possession of a Google address still takes over
nothing; a marker planted on a shared browser cannot link silently, and starting
Google sign-in again drops it as a statement of a different intent. Declining
leaves the orphan for the Google door to finish as a separate account later. For a
mistaken signup that was already *completed*, the administrator's unlink is the
support escape instead.

That "only from an authenticated session" rule is enforced at **both** ends of the
round trip, and the second half is what makes it hold. `POST /auth/google/link`
records the account to link in a `pending_google_link_uid` session marker, but the
callback never trusts that marker on its own: it re-resolves the request's current
authenticated user and requires an exact match before attaching anything. The
marker lives in the Starlette session, which outlives the JWT cookie that logout
clears, so without that check a session that started a link and then logged out --
or switched accounts -- could attach a Google account to whoever the stale marker
named. Logout deliberately leaves the marker *in place*: it is what makes such a
callback recognizable as a link, and therefore refusable. Clearing it there would
instead make the callback indistinguishable from an ordinary login and send an
unknown Google identity down the signup path, creating a stray second account in
place of a clean refusal. Starting a fresh `GET /auth/google/login` does clear it,
since that is an explicit statement of a different intent.

*When* the callback consumes the marker matters for the same reason. It is read
only after throttle admission and a successful authorization, immediately before
dispatch, because the marker belongs to one OAuth round trip and that round trip
is spent only once Authlib has redeemed its `state`. A callback refused with `429`
never reached Authlib, so its state and code are still valid and the user will
retry them; a marker consumed on entry would have made that retry
indistinguishable from an ordinary login -- the same stray-account path, and this
time for a still-authenticated linker too, since the current-user check only runs
once the callback knows it is a link. A forged callback that fails the state check
likewise spends nothing, so it cannot strip a genuine link attempt of its intent.

What Google cannot assert is what the LGPD age gate and the terms gate need. So an
unknown subject creates an account that is deliberately unusable -- inactive, no
date of birth, terms not accepted -- written in the same transaction as its identity
row, and a completion step collects the rest and applies the same age rules the
ordinary signup applies. An abandoned completion leaves an account that fails
`evaluate_account_access_gates` everywhere, which is the safe direction -- but it is
not a dead end. A visitor who returns through the Google door has just re-proved
control of the same Google account, so the callback resumes the flow where it
stopped rather than answering the generic "deactivated, contact support" message:
back to the completion form when no date of birth was collected, to a waiting page
when a guardian has not yet consented, or to the permanent under-13 refusal.
`google_signup_service.describe_pending_google_signup` decides which, keyed on
`password_is_placeholder` rather than on `ativo` alone, because an ordinary account an
administrator deactivated must still get the generic message and never be swept
into a flow it never went through. Resuming grants nothing the first visit would not
have, and each landing page trusts its own session marker (`pending_google_signup_uid`
to resume the form, `pending_google_consent_uid` for the waiting page) rather than
inferring the stage from account state. The 13-17 outcome and the under-13 outcome
each have a page of their own instead of a flash on a login form the visitor cannot
use: the waiting page renders the same dated consent chronology the guardian pages
render, seen from the student's side, with an IP-throttled resend of its own.

That helper is the reason a second door does not mean a second set of rules.
`arena_auth_service.evaluate_account_access_gates` is the single expression of the
account-state rule (active, date of birth known, LGPD age status) and is consulted
by `efetuar_login`, by the Google callback, and by the per-request dependency;
`auth_common.complete_arena_login` is the single expression of the post-authentication
chain (terms, 2FA, forced password change, token, cookie) and is called by the
password form and the Google callback. Both were extracted from the existing password
path before any Google code was written, so the existing suite proved the extraction
changed nothing. Google login on a 2FA account still requires TOTP -- Google proves
identity, TOTP still proves possession -- and the originating door is carried through
the pending-2FA token so login history records `google_2fa` rather than losing it.

The OIDC flow itself is delegated to **Authlib**, which owns `state`, `nonce`, PKCE,
and ID-token verification against Google's rotating JWKS. PKCE is opt-in there -- a
`code_challenge` is emitted only when the client declares a challenge method -- so the
client registration passes `code_challenge_method=S256` explicitly, and a test builds
the real client and reads the authorization URL rather than assuming the default. It deliberately does not go
through `shared/services/network_utils`: that helper is a synchronous, SSRF-validating
`requests` wrapper for arbitrary operator-supplied URLs, whereas Google's endpoints are
fixed and public and the flow needs async plus JWKS caching. The callback is anonymous
and publicly reachable -- `/auth` is already an allowlisted public prefix, so each
handler gates itself -- and is auth-throttled per client IP exactly as the password form
is, with every refusal answering one generic message so a failure cannot say which half
of the flow it reached.

The optional OIDC `picture` claim is refreshed on successful login only when Google is the
selected avatar source, and immediately when the user selects Google on the profile page.
`google_avatar_service` accepts HTTPS URLs only on Google's profile-image hosts, disables
redirects and environment proxies, enforces the configured upload-size limit while streaming,
then reuses `ImageProcessingService` to decode, validate, and resize the bytes. Arena stores
the processed image locally and the browser continues to request `/user/{id}/avatar`; a
network, status, size, or decode failure is non-fatal and preserves the previous cache and
source. A Google-first signup defaults to Arena until the user explicitly chooses otherwise,
and uploading an Arena photo selects Arena without discarding the Google cache.

The optional `name` claim offers the same choice for the account name, but it cannot be
resolved the way the avatar is. The avatar has one read point; `arena_users.nome` is read
directly by well over a hundred queries and templates, many of them `ilike`, `similarity`
and `ORDER BY` in SQL. So the choice is **materialized on write**: `nome` stays the
effective name, no read path changes, and the minor shield keeps reading it. Selecting
Google copies the stored claim into `nome` and keeps the typed name aside; each later
Google login that passes the account gates copies a changed claim again; selecting Arena
or unlinking puts the typed name back. A teacher therefore sees a student's name change
in reports at the student's next Google login, which is no new power -- the student can
already edit the name -- but is where the change now originates. A claim that is absent,
blank or longer than the column is ignored rather than truncated, leaving name and choice
as they were, so a bad claim neither blocks a login nor ends the synchronization. A typed
edit, by the user or an administrator, ends the synchronization and discards the kept
name, so the next login cannot undo it; the profile form omits the name while it follows
Google, so saving another field does not count as an edit. The name is a presentation
datum only -- never evidence of identity or authorization -- and
`arena/services/user_name_service.py` owns every write under the account lock, re-reading
the state after taking it. Two rules keep that lock safe for the requests around it: the
account is always locked before the identity row is written, so a login and a name change
cannot each hold one row and wait for the other; and a login confirms under the lock that
the identity it resolved is still the one linked, so a claim from a Google account that
was unlinked or replaced in the meantime is written nowhere and signs nobody in.

A Google-created account holds a **real** Werkzeug hash of a random secret, so
`get_token_id()` and `session_version` are untouched; `arena_users.password_is_placeholder`
is what records that no password can match it. Setting a password later -- through the
ordinary reset flow -- clears the flag in the one setter that owns every password write,
after which both doors work and unlinking Google is permitted. Until then the last-method
guard refuses the unlink, since it would leave the account with no way in at all.

That guard is a *self-service* protection, and the administrator's unlink
(`POST /admin/users/{user_id}/unlink-google`) deliberately does not apply it. The
guard stops a user from locking themselves out by accident; an administrator
detaching a lost, compromised, or mis-attached Google account is doing it on
purpose, and refusing would leave the wrong credential attached with no operator
recourse. What makes the bypass acceptable is that the account keeps the recovery
path the guard was protecting -- the ordinary password reset still works for a
placeholder-password account and sets a real password over it -- so the route says
so in both directions: a warning flash for the administrator and, in the
notification email, the reset link for the user. That justification is also the
bypass's limit. It is false for every *unfinished* Google-first signup
`describe_pending_google_signup` names -- a never-completed row is inactive with no
date of birth, so a freshly set password logs in to the generic "deactivated"
refusal while the Google door can no longer resume it and a fresh signup with the
same address is refused as already registered; a 13-17 account held for consent,
whether an unfinished signup or a completed one whose consent was withdrawn,
reaches the consent flow only through the Google callback; and an under-13
refusal, enforced by the date of birth rather than by the identity row, is
*explained* only through it -- without the row the next Google sign-in ends at
the same dead-end "already registered" message -- so `admin_unlink_refusal`
refuses those
outright, with the reason, and the profile page shows it in place of the control.
The admin path is otherwise no
weaker than the user path: it is password-confirmed, signs the user out (a stripped
credential may be one an attacker holds), and is recorded twice, as an `admin_action`
row and as the same `google_account_unlinked` security event the self-service route
writes, marked `source=admin`. It also ignores `NOCA_ARENA_GOOGLE_OAUTH_ENABLED`,
because the identity row outlives the feature switch and an operator who turned
Google sign-in off must still be able to detach the identities it created.

## Bounded output diff

A failed Arena submission is explained with a **bounded side-by-side diff**, not the
expected output. The submission detail page and the teacher's batch-feedback page
used to render the failing case's whole expected output whether the case was a sample
or a secret, so a Wrong Answer on secret case 7 handed over secret case 7's answer and
repeated wrong submissions walked the secret set one case per submission. Hiding secret
outputs would have been the contest answer; Arena is an educational platform and a bare
"wrong on a secret case" teaches nothing. Instead `arena/services/output_diff.py` shows
the first six differing lines, with one unchanged line of context, between the
student's output and the expected output -- identically for sample and secret cases.
What bounds it is the judge, not the page: the student's side is the
`stdout_excerpt` the judge persisted (at most `NOCA_JUDGE_STDOUT_EXCERPT_BYTES`,
default 8 KB), and the expected side is a fixed 16 KB prefix read through
`read_testcase_output_prefix`, so no request reads an unbounded test file and the
comparison can never reach past the stored excerpt. **Accepted trade-off:** a
determined student can still reveal a secret case's expected output a few lines per
wrong submission, up to the excerpt window and no further. The read happens only for
`WA` and `PE`; every other verdict has no answer to contrast and skips the file
entirely. The expected side must also be the one the judgment saw (#14): the diff is
built only while the judgment's `test_data_generation` equals the problem's
`artifact_generation`, read under `FOR KEY SHARE` on the problem row (waiting out an
editor Save, for at most a few seconds) and behind the edit-journal fence, and only
while the case still exists at the judged ordinal and its `.out` can be read. A page
takes that lock once per problem, however many results it renders (teacher batch
feedback shares one `ExpectedOutputGuard`). After a later edit, or for a judgment that records no snapshot, the page says
the test cases may have changed and that a rejudgment would compare against the
current ones; when the
check cannot be made during the request (lock timeout, unresolved publication,
unreadable file) it says the expected output could not be loaded. Either way it
still shows the student's output.

An output checker's public samples show like a standard problem's: full
text, stacked, in the shared `_partials/sample_test_cases.html`, with the ZIP of
the public cases as a ZIP. The sample output is public. The private reference
is preserved in administrative archives. The owner's reference and sample
output downloads take `FOR KEY SHARE` on
the problem row and the journal fence before it opens the file
(`shared/services/locked_testcase_reads.py`), so a concurrent reorder cannot
make it serve another case's file. Every reference route decides its access
again from fresh rows once it holds the lock -- ownership and strategy, and the
actor's account as it is now (active and clearing the per-request gates, with
its current role and `can_edit`) -- so an account transfer, a demotion or a
deactivation committed while it waited wins. Public problem detail pages,
Arena PDFs, public package and sample-ZIP archives (and their cache), and
owner edit forms likewise read under the problem lock and edit-journal fence
via `locked_problem_connection` (#393), with `FOR SHARE` for archive snapshots
and `PinnedFileResponse` for cache hits and misses.

## Notification destinations

`Producer → kind + business context → arena_notifications → notification_links → JSON or template`

An Arena notification stores **what happened** (its kind and identifiers in
`context`), not **where to go**. Producers -- `autojudge`, `aiassistant`, the badge
writer run by `rating`, and Arena routes -- used to persist `target_url` in three
inconsistent shapes: hand-written paths in the workers (which have no `url_for`),
absolute URLs carrying the scheme and host of the request that created the row, and
an occasional bare path. The dropdown read that column while the two profile lists
recomputed links for three kinds only, so the same notification could open two
different pages, and a renamed route, tab, prefix or domain left dead links in the
database with no test noticing.

`arena/services/notification_links.py` now derives the destination at display time
from a per-kind registry of named routes, so it always follows the current route
table and `root_path`. Every display surface calls it. The stored `target_url`
column survives only as a fallback for rows written before producers stopped
filling it, and for the generic `OTHER` kind; such legacy rows keep whatever they
stored until notification retention removes them. Rows are not migrated, and the
resolver never parses an old URL or `source_ref` to reconstruct context.

**Rollout order:** every Arena replica must run the resolver before any producer
stops writing `target_url`, or an older Arena's dropdown renders those notifications
without a link. Arena replicas are producers too, so a rolling replacement of
several replicas needs the intermediate step-1 build first, or a coordinated
cut-over. `MIGRATE_BEFORE_v24.2.0.md` records both procedures.

## Required announcements

The announcement board itself is a shared table with a per-surface `domain`
column, documented in [ARCHITECTURE_SHARED.md](ARCHITECTURE_SHARED.md). Arena
is the only surface that sets its `required` flag, and Arena alone gives that
flag its meaning.

The `required` flag is given its meaning by `arena_announcement_acknowledgments`:
one row per Arena user per required announcement, composite primary key, absence
meaning pending for eligible notices -- the `clarification_reads` shape -- with
both foreign keys cascading, so deleting an announcement takes its
acknowledgments with it (the #138 decision), and so does deleting the user.
Append-only and small, on the
server-wide autovacuum defaults. Eligibility requires an active account and
`published_at > arena_users.dta_ativacao_conta`: notices before or exactly at
activation aren't compulsory, even if published after account creation. A
missing activation date yields no compulsory notices; creation and first login
aren't substitutes. Deactivation clears the date; reactivation records a new
cutoff, preserving the acknowledgment ledger. Activating an already active
account doesn't move the cutoff. The board and detail pages still expose the
full Arena history for voluntary reading. Web has no compulsory flow.

The pop-up itself is deliberately **not** part of the login redirect chain
(terms, 2FA, forced password change): those redirects fire once, while a
mandatory notice must come back on every page until it is acknowledged.
It is instead a second app-level dependency beside the authentication gate that
runs only for authenticated HTML `GET` page loads outside `/auth`, reads the
user id from the validated token without loading the user, opens a session only
past that gate, and leaves the first notice of the user's queue -- with the
size of the queue, for the modal's "1 of N" -- on the request for `_base.html`
to render as a static-backdrop modal whose Acknowledge button the checkbox
enables. The server never trusts the modal: an un-acknowledged notice simply
returns on the next page. A `POST` that re-renders a page shows no pop-up for
that render; the next `GET` restores it. Because the `/announcements` prefix is
public, the platform acknowledge `POST` requires the user itself rather than
relying on the global gate.

**One queue, two sources.** The queue joins the platform announcements above
and the compulsory notices of the user's classes (see "Class notice board").
The sources share nothing but `arena/services/required_notice_service.py`:
each keeps its own table, its own eligibility and its own acknowledge endpoint,
and each answers with its own query for its oldest pending notice and its
count. The platform query is bounded by the number of *required* announcements
(each a primary-key probe into the ledger); the class query reads only the
user's own pending recipient rows through a partial index. Nothing is merged in
SQL, so neither rule set can leak into the other: the activation cutoff does
not apply to class notices, and the retroactivity of class notices -- a student
enrolled later owes the earlier ones -- does not apply to platform
announcements. Acknowledging in one source never touches the other.

The combiner only picks which head comes first and adds the two counts. The
order is publication instant ascending, then origin, then id. The origin order
is fixed: at the very same instant a platform announcement comes before a class
notice. Ids are compared only inside one source. The modal says where the
notice comes from ("Arena" or the class name) and posts to the endpoint of that
source. This order is the queue's only; the boards list newest first.

There is deliberately no cache in front of the lookup. An earlier version kept
a process-local "no required announcement exists" answer that let most page
loads skip the session; with class notices the question depends on the user's
own rows, a session is opened anyway, and that answer would save nothing while
adding an invalidation path. A per-user Valkey marker is not cheaper than the
two index-bound queries either, and would need invalidating on every
publication, enrolment and acknowledgment.

## Class notice board

Each class has a private notice board, separate from the platform announcement
board above: its notices live in `arena_class_announcements`, never in
`announcements`, so nothing that lists or gates on platform announcements can
see them. The board has no page of its own. It is the **Notice board** tab of
the student class page (read-only for everyone) and of the class management
page (where the class teacher or an admin publishes), plus one page per notice.

A published notice is **permanent**: no service function and no route edits,
deletes or retracts one, for any role, and the publisher must confirm that
before the backend accepts the publication. A mistake is corrected by publishing
again. Authorship is an opaque id without a foreign key plus a display-name
snapshot, so the notice survives the deletion of the account that wrote it.

**Recipients are materialized.** `arena_class_announcement_recipients` holds one
row per (notice, user), written when the notice is published, for the members
active at that instant, and when a user is enrolled, by direct assignment or by
approval of a request, for every notice the class already has. Removing a
membership writes nothing there. This is what the dated membership history
cannot give: it keeps one status per day, so a same-day enrol-and-remove leaves
no trace of who was a member when a notice went out. Because the rows outlive
the membership, a returning student gets only the pairs still missing and keeps
the first-view and acknowledgment timestamps of the earlier stay. Each row
copies the notice's immutable `required` flag, so "does this user owe an
acknowledgment" is an index probe on the user alone.

**Who reads.** An admin, the current class teacher and active members read the
whole board, including what was published before they joined. A former member
reads exactly the compulsory notices addressed to them and not yet acknowledged,
whether already viewed or not, and never the list. Everything else is answered
as if the notice did not exist.

**Ordering of writers.** Publication, enrolment, approval and removal take one
advisory transaction lock per class (`arena:class-board:{class_id}`) before
reading the membership, so each sees what the previous one committed: an
enrolment that goes first is in the audience, a publication that goes first is
picked up by the enrolment, and a removal either precedes the publication or
keeps the row it already had. The lock is advisory rather than a row lock on
`arena_classes` because account deletion locks user rows first and then rewrites
the class teacher; a class row lock held while recipient rows take key-share
locks on users would run in the opposite order. Before inserting recipient rows
the service locks the candidate accounts `FOR KEY SHARE` in id order and skips
the ones that are gone, so a concurrent account deletion delays a publication
instead of failing it. Enrolment, approval and removal take those account locks
before they write any membership row: deletion holds the account lock while it
cascade-deletes that account's memberships, so a membership row written first
would leave the two waiting for each other. The teacher is read after the lock: a transfer that
already committed refuses the former teacher.

**Views.** A view is the first time the body of a notice was shown to a student
it is addressed to; it is stored once in `first_viewed_at` and serves tracking
only, never an authorization. Opening the notice page with an authorized `GET`
records it. That makes this `GET` a write, by design: it is idempotent, touches
only the reader's own row, and is committed before the page is rendered, so a
rendering failure still leaves the view recorded. `HEAD` is not served for the
page (405) and the handler records on `GET` only. Prefetch requests are
deliberately not detected: Arena pages ask for none, and a request a browser
makes on its own is counted like any other. The lists, the manager's tracking section and
email never record a view.

The write is one conditional `UPDATE ... WHERE first_viewed_at IS NULL`
(`arena_class_board_view_service.mark_first_viewed`). It never inserts, so a
read cannot create a recipient, and under READ COMMITTED a concurrent second
update waits for the row and then changes nothing, which keeps the first
timestamp. It locks that single row, so it has no order to keep against the
class lock or account deletion. The acknowledgment of a compulsory notice calls
the same function with its own instant: acknowledging implies viewing, and
neither timestamp replaces an existing one.

Only students are recorded. An admin and the current class teacher never are,
from either view and even when they hold a recipient row (an enrolled admin, a
teacher who was once a student of the class); a judge enrolled in another
teacher's class is a student there. A former member is recorded through the
exceptional access to a pending compulsory notice.

`POST /classes/{class_id}/board/{announcement_id}/view` is the same operation
for the mandatory-notice pop-up. It accepts compulsory notices only, takes no
body, and can only affect the session's user and the one notice in the URL, so
preparing a page or fetching the pending queue cannot mark a batch. The pop-up
script calls it on `shown.bs.modal`, that is, once the body is on screen, and
only for the notice displayed: the page holds no URL of a notice it does not
show.

**Acknowledgment.** A compulsory notice is owed by whoever holds a recipient
row of it with no acknowledgment. The row is the entitlement: no membership
and no date is consulted, so a removed student and the student of a finished
class still owe it, also after viewing it, a student enrolled later owes the
earlier notices, and a re-entry reopens nothing already acknowledged.
`POST /classes/{class_id}/board/{announcement_id}/acknowledge` is authorized by
that same row -- a compulsory notice of the class in the URL, addressed to the
session's user -- and not by the right to read the board. A former member
loses the exceptional access at the first acknowledgment; authorizing by the
row keeps a repeated submit a harmless success. Everything else answers the
same `404`. The write is one conditional `UPDATE` of that row, so a second
acknowledgment waits, re-checks and changes nothing, and it takes no class
lock, so it never waits for an enrolment, a removal or a publication.

Acknowledging implies viewing: a row with no first view gets both timestamps at
the same instant, and an existing first view is kept. This holds for every
recipient, including an admin or the class teacher who holds a row of their
own. Their passive reads are not recorded; an explicit acknowledgment is, so
tracking never shows "acknowledged but not viewed". After acknowledging, the
user returns to the page the pop-up was on, except a non-reader of the board
who acknowledged from the page of that very notice, who goes to the dashboard
because that page no longer exists for them.

**Tracking.** The class teacher and admins, and nobody else, get the tracking
as a section below the body of the notice page,
`/classes/{class_id}/board/{announcement_id}#notice-tracking`; the management
board tab, whose list shows `viewed / recipients` per notice, links straight to
it. For anybody else the section is neither queried nor rendered. Totals and rows
come from the recipient rows: a student enrolled after the publication is part
of the earlier notices, a removed student stays listed and flagged, and a
deleted account disappears with its cascade. Viewing and acknowledging are
shown as separate facts, the second only for compulsory notices. All recipients
appear without pagination, grouped by completion and ordered by full name within
each group. Both groups are collapsible: pending appears first and expanded,
while seen/acknowledged appears second and collapsed by default. Cards show full
name and email; tooltips carry membership and, for
completed recipients, one **Seen at** timestamp (acknowledgment time for
compulsory notices, first-view time for common notices). In the student
list each student sees their own state (**New**, **Confirmation pending**),
read from their own row; staff see none.

Publication runs in the caller's transaction, which owns the commit. The
publication form offers the compulsory option, which is what puts a notice in
the mandatory pop-up of its recipients, and the email option described next.
The two are independent.

### Email of a notice (outbox and dispatcher)

A notice published with **Also send by email** is also emailed to the members
active at that instant. Email never records a view, never acknowledges and
never changes who owes an acknowledgment; a student enrolled later is not
emailed (the notice is addressed to them, the email is not retroactive).

**One transaction.** After the class lock and the teacher/admin check the
publication (1) checks the window, (2) resolves and locks the audience, (3)
renders every message, and only then (4) inserts the notice, the recipients and
one row per addressee in `arena_class_announcement_email_outbox`. A refusal at
any step, or a rollback afterwards, leaves nothing: no notice, no recipients,
no outbox rows, no consumed window. The messages are rendered once, in the
request, from the Arena template `class_announcement_published` (class, title,
body as plain text, student name, absolute link to the student's detail page
built with `request.url_for`); the subject and body are stored, so a retry never
re-renders and a later change of template, override, name or address cannot
alter it. The template grammar limits a subject to 200 characters on one line
and a body to 16 KiB of UTF-8; content beyond that is refused with the draft
kept, never truncated. The link is not a capability: the page still applies the
same authorization as any visit.

**Window.** One publication with email per teacher and class every
`NOCA_ARENA_CLASS_ANNOUNCEMENT_EMAIL_INTERVAL_SECONDS` (default 3600). It is
derived, not stored: the latest `published_at` of that teacher's
`email_requested` notices in the class, read under the class lock the
publication already holds, so check and insert are one atomic step and it rolls
back with the transaction. Publishing without email never counts, other
classes and teachers are independent, an `arena_admin` is exempt (but their
emails pace under the mailer's class and global limits like anyone's), and
nothing about a delivery -- failure, retry, expiry -- can release or renew it.
The refusal names the first permitted instant in the user's timezone and the
draft stays in the form.

**Outbox state machine.** Terminal states are final.

```text
scheduled -> claimed -> enqueued -> delivered | rejected | expired
                                    | exhausted | discarded | lost
claimed   -> scheduled            (enqueue refused; backoff, error kept)
scheduled | claimed -> dispatch_expired   (recovery window closed)
```

`enqueued` means the shared queue took the job -- never that the message was
delivered. `delivered` means the provider accepted it. `lost` and
`dispatch_expired` mean the outcome could not be confirmed; the message is
never sent again. The manager's notice page shows these as four groups (waiting
to be queued, queued for delivery, accepted by the provider, not sent).

**Dispatcher** (`class_notice_email_dispatcher`, started in the Arena
lifespan, one per replica): a sweep at startup, then on a wake-up after each
publication commit or every 30 s. It never runs before the commit because the
rows are invisible until then.

1. *Claim* due rows in batches of 50 with `FOR UPDATE SKIP LOCKED`, a 120 s
   lease, `claimed_by` and an owner token. A lease that ended (crashed replica)
   makes the row claimable again. Every later write of a claimed row must match
   state and token, so a worker that lost its lease cannot overwrite the new
   owner.
2. *Enqueue* with `send_email(job_id="class-notice:<notice>:<user>",
   rate_key="class:<class id>", actor_key=None)`; the queue deduplicates
   atomically. A crash between the enqueue and the row update is repaired by the
   repeat, which returns `deduplicated` and moves the row to `enqueued`. Just
   before the call the row is locked (`FOR UPDATE`) and its claim re-checked: an
   account deletion that already cascaded the row stops the handoff, and one
   that arrives later waits for it. Time is read per row. Lock acquisition and
   enqueue share one timeout at whichever comes first, the end of the row's
   lease or its `recover_until`; time is checked again after the lock is
   acquired. A lock wait that runs out of time rolls back without enqueueing
   or spending an attempt, leaving the claim for a later recovery sweep.
   Enqueue and retry timestamps include the lock wait. A slow earlier row or
   lock wait cannot push a handoff past its deadline, and a short job TTL still
   gets its enqueue.
3. *Deadline.* Each row has an immutable `recover_until = created_at +
   min(NOCA_EMAIL_QUEUE_JOB_TTL_SECONDS, 12 h)`, and nothing is enqueued after
   it. The shared queue keeps the job's state record for at least 24 h after the
   first enqueue (`MAIL_STATE_GRACE_SECONDS`), so while enqueuing is allowed any
   earlier enqueue of the row is still remembered and a repeat is a no-op,
   whatever TTL the process that enqueued had. Past the deadline a row is
   *settled*, not sent: the queue's state record is adopted if it exists,
   otherwise the row becomes `dispatch_expired`. A hash that is absent is never
   read as delivery.
4. *Reconcile* `enqueued` rows (200 per sweep, least recently checked first so
   unchanged rows rotate) from `get_mail_job_state`: queue outcomes are stored
   as they are, and a missing record becomes `lost`.
5. *Prune* terminal rows older than `mail_state_horizon_seconds(ttl)` (500 per
   sweep). Non-terminal rows are never pruned and notices and recipients are
   never touched; no code path recreates an outbox row, so pruning cannot cause
   a resend.

A Valkey outage fails a sweep softly: the refused row returns to `scheduled`
with a backoff (30 s doubling to 10 min), the rest of the batch is released
without an attempt, and the rows stay in PostgreSQL. Deleting an addressee's
account cascades its outbox rows (a not yet enqueued email is then never sent).
Poll interval, lease, batch sizes and backoff are code constants, not settings.

**Delivery guarantee.** At-least-once, bounded by the recovery window and the
mailer's TTL and retries. The outbox and the idempotent enqueue prevent a
second *scheduling*; they do not make SMTP exactly-once: a crash after the
provider accepted a message and before the mailer recorded it can send it
twice. There is no promise that every addressee receives it before it expires,
and TTL must be sized for backlog, concurrent classes, the global rate, pauses
and retries (`docs/CONFIG.md`, `NOCA_MAILER_*`).

## Worker pause and resume tables

Authenticated worker pause/resume adds two Arena-owned tables to the shared schema:
`arena_worker_pause_state` (authoritative `paused`/`paused_by` plus a monotonic
per-worker, nonnegative `generation`) and `arena_worker_command_audit` (one row
per issued pause/resume attempt, including rejected and malformed worker-class
requests). The Arena route writes them; the autojudge and aiassistant workers
read pause state through
`shared/services/worker_pause_state.py`.

## Pseudonymous handles and parental consent

Arena user identity carries a pseudonymous handle of its own. `arena_users.username`
(`String(64)`, `UNIQUE`, NOT NULL) is a globally unique lowercase name assigned at signup
from the shared `animal-adjetivo-NNN` generator; `full_name_public` (adult opt-in to publish
the legal name instead), `dta_troca_username` (change cooldown), and `consent_generation`
(the parental-consent epoch counter, following the `session_version` /
`artifact_generation` monotonic-counter idiom) land with it. All four are low-churn and
stay on the server-wide autovacuum defaults.

**The consent epoch is what makes a guardian's withdrawal link safe to hand out.** LGPD
art. 8 §5 grants the parent or legal guardian withdrawal at any time, so Arena mails them a
signed `PARENTAL_CONSENT_REVOKE` token. A bearer token that never expires after use would be
wrong in two ways at once: after a re-grant the original link would revoke again, and after
the guardian address changed the **former** guardian would keep authority. So the token
carries a `gen` claim bound to `consent_generation` at minting time, and the route requires
an exact match. Every transition -- grant, revoke, guardian-email change, date-of-birth
change -- bumps the counter, which is why replay and former-guardian authority are closed by
one mechanism rather than by a used-token table. The route additionally refuses to act
unless `check_age(dob)` still returns `NEEDS_PARENTAL_CONSENT`, so the link goes inert on
its own the morning the child turns 18, needing no scheduler and no stored expiry -- the
same per-request evaluation the shield itself relies on.

Because the epoch invalidates anything minted before the transition it records, the
revocation link can only live in the mail sent **after** a grant commits, never in the
consent invitation: a link minted before the grant fails the consent check while consent is
pending and carries a stale epoch afterwards, so there is no window in which it works. That
makes the confirmation mail load-bearing, which is stated rather than hidden -- a failed
delivery is audited at warning severity, and an administrator is the interim recovery.

The withdrawal itself is one write path (`user_service.revoke_parental_consent`) that the
guardian link and the admin toggle both call, so an administrative revocation cannot be
weaker than the guardian's own -- the defect that motivated this work, where the admin
toggle flipped a flag and left a suspended minor holding a live JWT. It **suspends rather
than erases**, and deliberately does not touch `ranking_visible`: the public ranking already
drops the row through `ativo`, while the affiliation aggregation filters on
`ranking_visible` alone, so clearing it would move a third party's institutional rating as a
side effect of one family's consent decision. Both routes commit the state change and its
security events **before** queueing any mail, and isolate each recipient's delivery, so a
provider refusal can neither unwind a legally effective revocation nor let a queued message
describe one that failed to commit. The `POST` re-resolves the token under a row lock and
mutates inside it, because the epoch check is otherwise a read-then-write that two
simultaneous submissions could both pass.

**Neither consent direction ever mutates on a `GET`.** Both emailed links land on a
review page that renders the decision and writes nothing -- not even throttle
accounting -- and only an explicit guardian `POST` grants or revokes, re-validating its
token at submission time. Mail scanners, preview generators, and prefetchers follow
links in email, so a `GET` that consented (as the grant link originally did) let a robot
consent on a guardian's behalf. The grant `POST` carries the `token_redeem` throttle the
old `GET` held, and refuses an account that has since dropped into the under-13 blocked
band, so a stale link cannot restore consent that a date-of-birth change cleared.

## Permanent account deletion

An Arena administrator can permanently delete a non-admin account from its
Personal & Security tab after re-entering the administrator password. An
explicit id comparison rejects self-deletion regardless of the target's current
role, so demoting the acting admin cannot bypass the guard. The modal names all
losses and requires an eligible replacement for every owned problem and class;
when no candidate exists, it explains the prerequisite and disables deletion.

Deletion is one PostgreSQL transaction. It locks the target, sets `ativo=false`
and increments `session_version`, transfers owned content, snapshots notification
recipients, reserves the username, removes submissions before the RESTRICT user
FK, and deletes the account. A rollback restores the active/session state too,
so retrying never starts from a deliberately disabled partial account. Every
application path that creates a submission or writes a judge/AI result locks the
user row first. An earlier writer therefore finishes before the deletion removes
its result; a later writer waits and finds no user. A shared transaction advisory
lock also serializes deletion against rating, statistics, and heatmap rebuilds.

Deletion removes class memberships and the deleted student's problem-set
snapshots and received feedback, so other teachers lose that roster and graded
history. It also removes every similarity pair the student took part in, with
the submissions that were its evidence; the run row of each set stays, since it
holds only counts. Problems and classes survive under their selected replacements;
owner-backed problem credit becomes a text author before transfer. Feedback the
user wrote for another student survives with its teacher reference cleared.
Problem-statistics snapshots touched by the account are deleted immediately.
Problem difficulty, solver counters, user ratings/history, affiliation history,
user statistics, and heatmaps converge through their normal rating-worker
cycles. `NOCA_RATING_INTERVAL` and `NOCA_RATING_STATS_INTERVAL` both default to
24 hours, which is the default worst-case stale window; operators can shorten
them within their documented ranges.

The retained surface is deliberate. `security_events` and
`arena_worker_command_audit` remain for audit history, including snapshot text
such as actor labels, usernames, emails, and metadata. Delivered messages in an
external mail system or the mbox log also remain under those systems' retention
rules. The deleted `arena_user_throttle_hashes` rows no longer resolve retained
one-way identifier hashes. Valkey presence, queue jobs, and account lockout keys
are removed best-effort after commit. Queue workers/reapers discard jobs whose
database rows disappeared, and lockout keys otherwise expire by TTL. Notification
mail to the deleted user, a minor's guardian, and replacement recipients is also
best-effort after commit; queue failure is visible to the admin but cannot undo
the deletion.

`arena_username_reservations` permanently keeps the deleted handle without an
email or user FK. Signup and rename reject these rows, while the email becomes
available for a new account. This prevents old public links and retained audit
labels from silently naming a later person.

## Canonical usernames

**The canonical form is the stored form.** `normalize_username()` (NFKC → strip → casefold)
canonicalizes at every write path, backed by a plain `UNIQUE` plus the deleted-handle
reservation table — no functional `lower()`
index and no second canonical column. A functional index reflects poorly through Alembic
autogenerate and adds SQLite test-path friction, while a `username_canonical` column would
be one more place for an invariant to drift. The accepted cost is that a handle has no
display casing. Active-account uniqueness is guaranteed by the constraint, never by the
availability pre-check, which is a TOCTOU: signup redraws and retries inside a savepoint on
a clash and answers `409` only when the retries are exhausted. Rename and deletion share a
per-handle transaction advisory lock so reservation cannot race reassignment. Signup does
not take that lock: a concurrent reservation implies an existing same-handle user that its
availability check already rejects, while concurrent signups remain covered by `UNIQUE`.
This keeps the registration transaction from holding an advisory lock across email queueing.

The same migration installs `ck_arena_users_public_profile_requires_ranking`
(`NOT (public_profile AND NOT ranking_visible)`), collapsing an invariant the
`public_profile` column comment had always claimed but which lived only in three
application call sites. No equivalent constraint is possible for the *age* half of the
same policy, because age is time-varying and a CHECK is evaluated at write time — which is
precisely why that half needs both a write-path guard and a read-path mask rather than a
database rule.

That migration backfills every existing row **in one step, in Python, inside the
migration** rather than deferring to a script. `username` becomes a public display name the
moment it lands, so a placeholder cleaned up later would leave everyone's public identity as
`user-3f2b1c9d4e6a` between `alembic upgrade head` and an operator remembering to run the
script — permanently if they never do. The repo's usual migration-plus-script shape is for
backfills that are expensive or fallible; drawing a word pair is neither. It reads the word
lists through an **inlined** reader rather than importing
`shared.services.random_username_service`, because a frozen historical migration must not
couple to mutable application code — which obliges it to repeat that module's NFD folding,
since the shipped lists are Title-Case with diacritics and an unfolded read would write
handles that Arena's own validator rejects. An unreadable word list falls back to
id-derived handles rather than bricking the upgrade.

## The age shield

That handle is what Arena actually **publishes**. Every public read path resolves the name it
renders through `arena/services/user_visibility_service.py`, never from `arena_users.nome`:
the display name is the legal name only for an adult who set `full_name_public`, and the
username for everyone else — a 13-17 year-old, an account whose date of birth is unknown
(the shield **fails closed**), and any adult who never opted in. The stored `public_profile`
flag is masked the same way, so a row that predates the rule cannot publish a profile the
shield would refuse, and a shielded user's masked email is withheld entirely, since a masked
address beside an affiliation and a country re-identifies a minor.

The shield is layered on the age oracle in `shared/age_check.py`, which is evaluated per
request. That is what makes it need no scheduler and no stored expiry: a shielded account
stops being shielded on the morning of its eighteenth birthday, and turning 18 only
*unblocks* the opt-in rather than turning a flag on. It deliberately never touches
`ranking_visible` — a minor stays in the ranking, under their pseudonym — which is why
`_eligible_users_where()` carries no age predicate.

The per-request evaluation is exactly why the shield cannot be a read-path rule **alone**,
and the second half is easy to mistake for redundancy. A shielded row that merely *hides* a
stored `public_profile = true` is a row whose profile publishes itself on its owner's
eighteenth birthday: the mask lifts, the stored `True` is honoured, and nobody chose
anything. So the stored flags are refused on the way in — `400 age_shielded` on the user's
own route, and the same refusal in the admin service, since an admin path weaker than the
user path it mirrors is simply a way around the control — and cleared on every transition
into the shielded band. The invariant is that **no shielded row ever persists
`public_profile = true` or `full_name_public = true`**, which is what leaves the read-side
mask with only the cases it can actually cover: a row whose date of birth is unknown, and
whatever path someone adds later. Neither half is sufficient on its own.

The same reasoning is why `NOCA_ARENA_USERNAME_CHANGE_COOLDOWN_DAYS` exists at all. The
handle is the pseudonym the shield publishes *instead* of a name, so unlimited renaming
would let an observer watching the ranking correlate a shielded user's old and new handles
and reconstruct the identity the shield is protecting — the same confirmation-oracle shape
that moved the avatar seed off the email address. An administrator bypasses the cooldown,
because it protects a user from their own churn rather than from a rename made in response
to a report, and that bypass is password-confirmed and audited with both handles named.

Being one rule with two expressions, it follows the **one-shared-predicate** idiom this
codebase already uses for `is_announcement`: a single Python function (`is_shielded`) and a
single SQL mirror (`shielded_users_clause`), living in one module, with a table-driven test
that executes both over the same boundary rows and asserts they agree — so an archive, a
query, and a template cannot classify the same user three ways. The SQL half takes the table
**or an alias** as a parameter, because its one consumer builds candidate-ID branches over
`arena_users.alias(...)`, and binding the predicate to the base table would add an unjoined
FROM element: a cross join carrying an uncorrelated age test.

Search is shielded by a **separate function** rather than a flag.
`identity_search_service.prepare_public_user_search()` suppresses name matching for shielded
users and adds username matching for everyone; `prepare_user_search()` stays untouched for
the teacher-scoped class autocompletes, where looking a student up by the name on the roll
has a legitimate basis. Without the search half the shield would be self-defeating: a page
that renders a pseudonym while still answering "is this real name in the ranking?" is a
confirmation oracle for the very secret it is hiding. The username branches are backed by
`ix_arena_users_username_trgm` (migration `202608310002`), because the `UNIQUE` B-tree the
column already carries serves neither a leading-wildcard `ILIKE` nor the `%` operator. A
username *full-text* branch is deliberately absent — it would need a second expression index
beside the one on `nome`, whose DDL must stay byte-identical to `202608030001`.

One surface has to override stored data rather than pick a column: the problem-statistics
snapshot written by the rating worker freezes `arena_users.nome` as the first- and
last-solver name. Arena re-resolves it at read time in `problem_stats_service`, rather than
changing the snapshot, precisely because that snapshot is written in `shared/` and the shield
is Arena product policy. A solver whose account no longer exists cannot be aged at all, so
its name is withheld rather than taken from the snapshot — the same fail-closed direction as
an unknown date of birth.

## Avatars

Arena's deterministic fallback avatar is seeded on `username` rather than
`email_normalizado`, matching Web. The email seed was a confirmation oracle: the generator
is deterministic and the image is public, so a guessed address could be rendered and
compared against a user's avatar to test mailbox ownership. The reseed changes every
existing user's generated avatar exactly once, which is why it ships in the same release
as the NOT NULL column it depends on.

`arena_users.avatar_revision` is the cache key for the avatar a visitor can currently see.
It advances when an Arena photo is uploaded or removed, the username changes the fallback,
the Google/Arena source preference changes, or a selected Google picture is refreshed. The
canonical `/user/{id}/avatar` route serves the selected locally stored Google thumbnail when
available, otherwise the preserved Arena photo or deterministic fallback. **Every** template
that renders an avatar appends `?v=<avatar_revision>` -- list pages included, whose row DTOs
(`RankedUser`, `TopRatedUser`, `AdminSubmissionListRow`, `ClassMemberManagementRow`, the two
class-report rows) carry the column for exactly that purpose. This is not cosmetic: a
versioned URL gets the configured public cache lifetime, while an unversioned one is
answered `max-age=0, must-revalidate`. Until #199, the shared image helper emitted no
`ETag`, so "revalidate" meant "download again": a list page that omitted the version turned
the Arena ranking into up to a hundred full avatar fetches per view, each holding a pool
connection. Two fixes, deliberately both: every shipped template now appends the version,
and `tests/arena/test_arena_avatar_url_versioning.py` fails the suite if one stops; and the
helper now stamps a strong content-derived `ETag` on every image response and answers a
matching `If-None-Match` with a bodyless `304`, so the unversioned branch — still the safety
net for a caller that forgets — costs a header exchange rather than the image. The tag is
derived from the bytes rather than supplied by the caller because only the avatar route has
a revision to offer; affiliation logos have nothing to version by, and a content tag is
correct for every caller and cannot go stale when an avatar source switches.

## Signup reputation

Arena signup reputation adds the `arena_user_reputation` table to the shared schema:
one row per Arena user (unique `user_id` FK) holding the client IP captured at signup
plus the IPQualityScore IP and email reputation reports (fraud scores as columns and the
full signals as JSON). The signup IP is recorded for every account even when the
IPQualityScore integration is disabled, so `scripts/backfill_email_reputation.py` can
later score both the email and any recorded signup IP. The Arena HTTP process owns the
writes (a post-signup background task through `arena.services.signup_reputation_service`,
which also emails every `ARENA_ADMIN` a report); the Arena admin user profile reads the
snapshot on its Reputation tab.

## Google identity rows

Arena's Google sign-in adds `arena_user_google_identities`, a 1:1 satellite of
`arena_users` modelled on `arena_user_reputation`. Two UNIQUE constraints state the
whole invariant: an Arena account has at most one Google identity (`user_id`) and a
Google identity belongs to at most one Arena account (`google_sub`). `google_sub` --
Google's stable subject claim -- is the join key, never `google_email`, which is
stored for display only because a Google account's address can change while its
subject identifier cannot. The same row stores the latest optional `picture` claim,
a validated local avatar cache, its MIME type and refresh time, and the user's explicit
Arena/Google source preference. The Arena photo remains untouched while Google is selected,
so switching back or unlinking is lossless. For the name it stores `google_name` (the last
valid claim), `use_google_name` and `manual_name`, the typed name kept while Google is the
source; a CHECK constraint ties the backup to the choice, and the migration's downgrade
restores every kept name before dropping the columns. Uniqueness is enforced by those constraints alone, never
by a lookup-then-insert, which would be a TOCTOU; the resulting `IntegrityError` is
presented as a stated conflict. There is deliberately **no** separate index on
`user_id`: the UNIQUE constraint already provides one over exactly that column. The
FK cascades, so deleting an account takes its identity and Google-derived cache with it.
Metadata is written on link, unlink, preference changes, and Google login; image bytes change
only after a bounded successful refresh. This remains low-churn account metadata on the
server-wide autovacuum defaults, so the migration deliberately adds no per-table tuning.

The same migration adds `arena_users.password_is_placeholder` (`Boolean`, NOT NULL,
server default `false`) and widens the `arena_login_history.mode` comment to name
`google`, `google_2fa`, and `google_backup_code`. The flag exists because the
unusable-random-password decision leaves nothing to *test*: a random Werkzeug hash is
indistinguishable from a real one, so the last-method guard and the skip-forced-password-change
branch would have no predicate. It is set only by a Google-first signup and cleared by
the `ArenaUser.password` setter -- the single path in the codebase that writes
`password_hash` -- so setting a real password self-corrects it with no caller obliged
to remember. `ArenaUser.has_usable_password` is simply its negation. Backfilling
`false` is correct rather than merely convenient: every account predating the column
was created by a path that wrote a real password.


## Problem PDF printing

Arena's authenticated `/problems/{arena_number}/print` route produces an inline
A4 PDF through the renderer worker. Arena resolves problem access and snapshots
public content and attribution into a content-addressed job in `NOCA_SPOOL_DIR`.
It releases its database read transaction before waiting for the PDF. Only the
renderer launches Chromium, with no database access or network. The reusable
problem template supplies the Web booklet's sample layout and adds Arena's
problem metadata, plus a "Powered by" footer with page numbers past one page. No Arena-to-Web import or HTTP
call is involved. See [Arena services](../arena/docs/SERVICES.md#problem_print_servicepy)
and [renderer architecture](ARCHITECTURE_RENDERER.md).

### Test-case explanation authoring

Judgment-data pending rows and individual case forms use the shared
statement-feature EasyMDE editor. Each explanation has independent source,
preview, cursor, and undo history. Input/output fields remain plain text.
The local-only explanation policy is enforced before the complete action saves;
422 responses retain submitted source and sparse indices. Large cases retain
the offline ZIP workflow. Public samples keep their existing visibility and
rendering rules; interactive case explanations remain notes for judges.

## Collection identity and scoped problem browsing

`ArenaCollection` retains one nullable membership per problem and SET NULL on
collection deletion. Reference metadata adds a website, Markdown description,
and processed logo fields to the existing low-churn table. Both full and
thumbnail payloads are deferred with raiseload; headers read derived `has_logo`
and `updated_at`, and the public UUID-keyed image endpoint explicitly selects the
payload. `has_logo` reads the already loaded MIME column; the database enforces
matching payload/MIME nullability. This needs no session hooks or refresh query.
The single additive migration `202610230002` adds reference fields and the
pairing CHECK with native PostgreSQL DDL, preserving collection identities and
problem memberships without rebuilding the parent table. Legacy descriptions
stay empty until their next metadata save. CRLF/CR descriptions normalize to LF
before trimming, length validation, and storage.

The public catalogue at `/problems/c/{slug}` shares its list template and query
implementation with `/problems`. The path fixes collection scope; the global
catalogue remains unscoped. Legacy collection query links redirect with 302,
preserving supported filters and repeated categories. The collection index
emits the new paths. New descriptions use the existing editorial Markdown
validator/editor/rendering pipeline, including response-scoped external-image
CSP support. The public collection heading is plain text; a separate accessible
external-link icon opens its reference website. The collection page keeps its
All collections return and does not add an All problems shortcut. Logo mutations
reuse the affiliation crop interaction and shared image processing without
requiring a metadata save.
The admin collection list opens complete creation through Add and editing only
through the pencil. The collection name and non-interactive row cells open the
read-only collection detail. It shows logo, URL, and problem count, and retains
only the removal modal. Browser journey coverage starts from that list and
follows real form redirects back to management.
The collection index shows a revisioned logo or generic fallback, the enabled
count beside the name in English, and shared-pipeline Markdown below, limited
to three displayed lines after rendering. The global
problem list omits collection selection and the collection column; collection
scope comes from dedicated navigation. The collection name shown on a problem's
detail page links to that collection's dedicated page. The old collection query remains a
redirect for existing links, and unused collection-choice/enrichment queries
are removed from the global catalogue path.

The problems parent router composes catalogue, detail, and download routers and
keeps its existing request ceiling. Canonical and contextual detail share one
implementation. The global gate and normal problem access run before checking
current collection membership. Stale paths return a canonical 302 preserving
query state and editor prefill. An existing origin collection remains the
back/adjacency scope through `back_collection_slug`; abandoning an unknown
collection resets the originating page to 1. Canonical detail URLs and assignment
POSTs also revalidate legacy scope before generating Back, neighbour, and form
state, so deleting the origin between requests cannot leave a stale Back link.
Only exact collection landing paths and exact UUID logo paths are public;
trailing/extra logo paths and trailing collection paths require authentication.
No contextual submission, favorite, editorial, or print routes are introduced.

Catalogue list and adjacency use the same predicates and deterministic ordering
through `problem_catalogue_query`; the admin problem list reuses its
`sort_terms` for the subset of sort keys it offers. The exact-source filter
(`problem_source_filter`) is one of those shared predicates, applied by
`apply_scope_filters` and by the admin list, and its select options come from one
grouped query scoped to what the screen may show. `problem_adjacency_service` uses two bounded
number-index lookups for numeric sorts without search, and one aggregate search
statement for numeric sorts with search. Nonnumeric sorts union filtered IDs
with the anchor before windowing, with only the needed display joins. Rating,
solver, and favorite sorts outer-join the rating row; solver order and the
public **User Solves** count use its cached `solved_users`, matching the AC-rate
numerator, and favorite order and the **Favorites** count use its cached
`favorite_users`. Missing/zero counts display a dash and sort as zero. The
counts refresh with the rating cycle (daily by default, longer if delayed); the
viewer's personal solved marker and favorite heart remain live.
Only relevance sorting joins the search ranking columns. An accessible disabled,
retired, or
filtered-out current problem stays an anchor, while every neighbour remains
inside the enabled, filtered list. No path loads the catalogue into Python.
`problem_list_back_state` preserves search, category, language, judge type, sort,
and page across contextual Back/Previous/Next and
add-to-set returns. Canonical links without context remain canonical; historical
query-context detail links retain their existing semantics.
