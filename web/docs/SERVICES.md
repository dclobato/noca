# NOCA Web Service Reference

This document lists the service modules under `web/services/` and the main capabilities they already provide.

For shared/cross-module services (email, network utils, image processing, Valkey, lock service, token revocation)
used by both `web` and `arena`, see [docs/SHARED_SERVICES.md](../../docs/SHARED_SERVICES.md).

The platform announcement board uses the shared announcement service directly.
Web exposes the complete Web-domain history through public list and detail
pages; its gateway banner is an optional link to a recent notice. Web doesn't
introduce compulsory presentation or acknowledgments. The account-activation
cutoff applies only to Arena's compulsory flow, as documented in the
[shared acknowledgment contract](../../docs/SHARED_SERVICES.md#announcement_acknowledgment_servicepy).

Purpose:
- help future development discover existing business logic before adding new code
- reduce duplicate implementations across routes and services
- make it clear which module should own a given kind of behavior

Conventions:
- prefer reusing documented public helpers before creating new ones
- treat names starting with `_` as internal implementation details unless there is a strong reason to reuse them
- if route behavior changes, keep this file and `web/docs/ROUTES.md` in sync

---

## `web/access_matrix/` (declaration, not a service)

Purpose:
- the declared access and capability matrices for contest roles, as data: which contest modules each actor reaches and in which contest states, and what each actor may do once there
- replaces the two markdown tables `web/docs/ROUTES.md` used to carry, which drifted because nothing checked them

**It enforces nothing.** No route, service, or ORM hook consults this package. The
enforcing layers are unchanged: the route guards, the per-domain `permissions.py`
predicates, and the `before_flush` hook in `web/models/submission_invariants.py`. Editing a
cell here changes documentation and UI and grants nobody anything. Change
behaviour first, then update the declaration.

Internal structure:
- `models.py` — vocabulary: `MatrixActor`, `AccessLevel`, `Grant`, and the frozen `AccessRule` / `CapabilityGrant` / `AccessArea` / `Capability` / `CapabilityGroup` records
- `access.py` — `ACCESS_AREAS`, one area per contest module (scoreboard, problems, clarifications, runs, tasks)
- `capabilities.py` — `CAPABILITY_GROUPS`, the clarification, task, verdict, and administration capabilities
- `__init__.py` — public exports plus the legends, `UBERADMIN_ATTRIBUTION_NOTE`, and `CHIEF_JUDGE_NOTE`

Main entrypoints:
- `MatrixActor.for_role(role) -> MatrixActor` / `MatrixActor.role -> RoleEnum | None` — the mapping between the seven matrix actors and the six roles; `CHIEF_JUDGE` has no role, because it is the single `JUDGE` named by `contests.chief_judge_id`
- `area_by_key(key) -> AccessArea` / `areas_for_actor(actor) -> tuple[AccessArea, ...]`
- `capability_by_key(key) -> Capability` / `capabilities_for_actor(actor) -> tuple[Capability, ...]` / `all_capabilities() -> tuple[Capability, ...]`
- `Capability.enforced_by` — dotted path of the predicate that decides the row at runtime, or `None` when only a route role tuple gates it

How it stays true:
- `tests/web/test_access_matrix.py` builds a real actor per `MatrixActor` in both a running and a not-yet-started contest, calls the predicate each capability names and the gate each area is guarded by, and asserts the answers match the declared cells
- rows with no predicate are checked structurally, and `test_every_capability_without_a_predicate_is_known` pins that set so it shrinks on purpose and never grows by accident

Consumers:
- `web/template_globals.py` exposes the whole thing as the `role_matrix` template global, alongside `all_contest_roles`
- `web/template/admin/users/_role_reference.html` renders both matrices as a reusable card, on every page where an admin chooses a role. Its lead-in is overridable through `role_reference_intro`, because the default one assumes a role picker sits directly above the card
- `admin/users/add.html` mounts it in the `col-lg-5` column that otherwise stays empty until a user is created, and loads `web/static/js/role-reference.js` to highlight the role chosen in its `#role` select
- `admin/users/batch_import.html` mounts it full width (`col-12`) — that page's right column already holds the file-format card — and overrides the lead-in. It has no `#role` control, so it deliberately does not load the highlight script; the script no-ops without one in any case

---

## `clarification_service/`

Purpose:
- full lifecycle management for contest clarifications: creation, acquisition, answering, release, moderation (hide/unhide), and role-scoped listing with redacted judge identity for non-admin viewers

Internal structure:
- `errors.py` — service exception types
- `reads.py` — acknowledgement of everything a team was shown, across both read-state shapes
- `views.py` — `ClarificationView` plus lock-merging helpers
- `queries.py` — contest-scoped reads and role-filtered listing
- `lifecycle.py` — creation, acquisition, answering, release, announcement, and hide/unhide flows
- `permissions.py` — who may answer and who may force-release

Main types:
- `ClarificationView` — role-scoped DTO returned by `list_clarifications`; `judge_id` is `None` for JUDGE and TEAM callers, populated only for ADMIN/UBERADMIN
- `ClarificationError` — base class for all clarification service errors
- `ContestNotRunningError` — state-changing action attempted outside the contest window
- `ForbiddenClarificationActionError` — actor's role is insufficient for the action
- `ClarificationAlreadyAnsweredError` — answer or acquire attempted on an already-answered clarification
- `ClarificationAlreadyAcquiredError` — second judge tries to acquire an already-locked clarification
- `ClarificationLockUnavailableError` — Valkey coordination is unavailable for acquire/release flows
- `ClarificationNotAcquiredByActorError` — judge tries to release or answer a lock they do not hold
- `ClarificationHiddenError` — answer or acquire attempted on a hidden clarification
- `ClarificationRateLimitError` — per-window clarification budget exhausted; carries `next_allowed_at`
- `TooManyUnansweredClarificationsError` — the team already holds the maximum unanswered questions; carries `open_count` and `limit`

Main entrypoints:
- `create_clarification(session, contest, actor, *, problem_id, question, rate_limit_window_seconds, rate_limit_max_requests, max_open_clarifications) -> Clarification` — TEAM only; contest must be running; question is immutable; `problem_id=None` creates a general, contest-wide clarification. After validation (so a request that writes nothing never consumes budget) it enforces the unanswered cap and then the rolling window through `rate_limit_service`; `create_announcement` is deliberately not throttled
- `create_announcement(session, contest, actor, *, problem_id, announcement) -> Clarification` — ADMIN/JUDGE only; a JUDGE may publish only while the contest is running, while a contest ADMIN and the contest's chief judge may publish at any point in the contest lifecycle (see `can_create_announcement`); `problem_id=None` publishes a general, contest-wide announcement; creates a clarification pre-answered with `question="Announcement"`, `is_contest_public=True`; actor is recorded as both team and judge
- `get_clarification(session, contest, clarification_id) -> Clarification | None` — contest-scoped lookup; no actor; caller is responsible for authorization
- `list_clarifications(session, contest, actor, lock_client, sort_by="time_desc") -> tuple[list[ClarificationView], bool]` — orders Time or Problem in SQL (general clarifications group last in both problem directions), merges PostgreSQL rows with Valkey lock state, and returns whether lock coordination is available for the UI
- `count_pending_clarifications(session, contest, team_id=None) -> int` — counts visible unanswered clarifications for the judge/admin dashboard badge; optional `team_id` narrows the query to one requester
- `count_unread_clarification_answers(session, contest, team_id) -> int` — counts visible answers to the team's **own** questions that it has not acknowledged. Announcements are excluded even though they are answered rows: they store `team_id` as their *author*, so a judge later changed to TEAM would otherwise be counted here and by `count_unread_announcements` at once
- `count_unread_announcements(session, contest, team_id) -> int` — counts visible announcements with no `clarification_reads` marker for that team. An announcement matches *every* team, so unlike the answer counter the query cannot scope the caller through the row: it checks the target user's own TEAM membership of the contest explicitly, or a `team_id` from another contest would be handed these announcements
- `count_unread_team_clarifications(session, contest, team_id) -> int` — the merged number the team dashboard badge shows: the two disjoint counts above
- `get_read_announcement_ids(session, team_id, clarification_ids) -> frozenset[str]` — which of the given announcements that team has already read; used by `list_clarifications` to project `unread` without a join or a lazy load
- `mark_clarification_answers_read(session, contest, actor, clarification_ids) -> int` — TEAM only (`reads.py`); acknowledges both kinds in one call, so a caller can never record half of what it rendered: the team's own answered questions get `answer_read_at`, and the contest's visible announcements get a `clarification_reads` row inserted `ON CONFLICT DO NOTHING`, since a page load racing the 60 s HTMX refresh is normal traffic rather than an error. Returns the number newly marked across both. Callers pass IDs actually rendered, to avoid acknowledging a concurrent unseen answer
- `acquire_clarification(session, contest, actor, clarification, lock_client) -> Clarification` — JUDGE or ADMIN; acquires a Valkey TTL lock keyed by contest and clarification id
- `release_clarification(session, contest, actor, clarification, lock_client) -> Clarification` — JUDGE may release own lock; ADMIN/UBERADMIN may force-release any lock through Valkey
- `answer_clarification(session, contest, actor, clarification, lock_client, *, answer, is_contest_public) -> Clarification` — JUDGE or ADMIN; enforces the Valkey lock when available; in degraded mode the DB remains authoritative for answer validity and judge identity
- `can_answer_clarifications(actor) -> bool` / `can_force_release_clarifications(actor) -> bool` — the single source of truth the routes and templates share; uberadmins may force-release but never answer, since `clarifications.judge_id` is a foreign key into `users`
- `can_request_clarification(actor, contest) -> bool` — permits only a TEAM actor in a running contest; the request form and `create_clarification()` share this lifecycle gate, while list visibility remains available in every contest lifecycle state
- `can_create_announcement(actor, contest) -> bool` — whether the actor may publish an announcement in the contest's current lifecycle state; ADMIN/JUDGE while running, plus contest ADMINs and the contest's chief judge at any time (via `has_chief_authority` from `chief_judge_permissions.py`). The route passes the result to the template as `can_create_announcement`, and `create_announcement()` re-checks it, so the form and the guard cannot disagree. Uberadmins are excluded for the same reason they cannot answer
- `toggle_hidden_clarification(session, actor, clarification) -> Clarification` — JUDGE/ADMIN/UBERADMIN; sets `hidden_by_judge_id` XOR `hidden_by_admin_id` on hide; clears both on unhide

Reuse this module when:
- building any clarification UI (team question view, judge queue, admin moderation panel)
- implementing any clarification-related API endpoint

Do not reimplement:
- the XOR logic for `hidden_by_judge_id` vs `hidden_by_admin_id`
- the Valkey lock payload/TTL semantics outside this service
- role-scoped visibility filtering and judge-identity redaction for listing

Notes:
- services flush, never commit; routes are responsible for `await session.commit()`
- contest membership validation is the caller's responsibility (routes enforce this via `get_actor_from_token` in `dependencies.py`); the service trusts the caller has passed a correctly-scoped actor
- `question` and `answer` are immutable after creation/answering respectively; the service enforces this via guard exceptions, not column constraints
- there is no contest FK on `Clarification`, and `problem_id` is nullable for general clarifications, so contest scoping joins through the author (`Clarification.team_id` → `users.contest_id`) — the same total scoping path the SOS-task queries use; every contest-scoped consumer (reaper, dashboards, counters, timeline export, backup export, contest removal) must scope this way or it silently drops general rows
- `is_contest_public` is the only public-visibility flag on the model; setting it `True` when answering makes the Q&A visible to all teams
- `answer_read_at` records when the requesting team acknowledges an answer; new answers leave it null, the team dashboard counts those null markers, and the Clarifications page highlights only rows rendered before acknowledgement
- announcement read state does **not** live in `answer_read_at`. An announcement is one row read by many teams, so a per-row scalar cannot express it; it lives in `clarification_reads(clarification_id, user_id, read_at)`, where absence means unread. That is why a team created after an announcement correctly sees what it missed
- `is_announcement` is stored, not derived from the author's role. `update_user()` can change a role, which would otherwise reclassify historical rows in both directions
- active clarification locks live only in Valkey; PostgreSQL now keeps the durable clarification state and answering judge identity

---

## `clarification_reaper.py`

Purpose:
- auto-answer still-open clarifications for contests that have already ended

Main entrypoints:
- `conclude_finished_contest_clarifications(session, now=None) -> int` — auto-answers unanswered, non-hidden clarifications for past contests using the placeholder response stored in `AUTO_ANSWER_PLACEHOLDER`; records `contest.owner_user_id` as the answering actor when present
- `run_clarification_reaper(session_factory, poll_interval_seconds, stop_event, logger) -> None` — delegates to `reaper_runner.run_reaper_loop`

Reuse this module when:
- wiring post-contest clarification collection into app startup

Do not reimplement:
- the placeholder-answer finalization rule for ended contests
- the periodic loop and shutdown handling for the in-process reaper

Notes:
- active clarification locks live only in Valkey; this module only finalizes unanswered clarifications after the contest ends
- FastAPI startup in `web.main` enables this loop only when `NOCA_WEB_ENABLE_CLARIFICATION_REAPER=true`
- polling interval is controlled by `NOCA_WEB_CLARIFICATION_REAPER_INTERVAL_SECONDS` and must stay within 180 to 300 seconds

---

## `session_lock_reaper.py`

Purpose:
- release the single-session IP bindings (`users.locked_ip` / `locked_at`) of contests that have ended

Main entrypoints:
- `release_ended_contest_ip_locks(session) -> int` — one cycle; returns rows released. No `now`
  parameter, unlike the sibling reapers: "ended" is `Contest.is_past`, which reads the clock itself, and
  an injectable one here would be a second answer free to disagree with the policy's.
- `run_session_lock_reaper(session_factory, poll_interval_seconds, stop_event, logger) -> None` — delegates to
  `reaper_runner.run_reaper_loop`

The policy stops applying at the end instant, so a binding on a finished contest is already inert and nothing
needs cleaning up for correctness *today*. It matters for the contest's next life: `start_time` is editable, so a
rescheduled or re-run contest would start enforcing again against addresses recorded at the previous sitting and
refuse every team from a seat it never sat in.

Three decisions:

- **It never touches `session_epoch`.** `session_policy.clear_ip_lock` bumps it, because a mid-contest release
  must supersede the sessions bound to the old address or the first of them re-binds it. After the end there is
  nothing to supersede, and bumping would sign out every team of a finished contest while they are still reading
  their runs and the final scoreboard.
- **It works per contest, not per user.** The bound population of a large contest is every team it has, so a cycle
  asks which *contests* still hold a binding, keeps the ended ones, and releases each in one statement — flat in
  the number of teams.
- **`is_past` is evaluated in Python, not reproduced in SQL.** One definition of "ended" governs the login, the
  per-request check and this loop; a second expression written here would be free to disagree with it.

`NOCA_WEB_ENABLE_SESSION_LOCK_REAPER` defaults to **false**, like every other in-process reaper — `test_main_reaper.py`
pins that invariant, allowing only the worker-presence heartbeat to start unasked. Enable it only where a contest is
re-run by moving its start time; a re-run staged as a new contest carries no bindings, so the loop has nothing to do.

---

## `reaper_runner.py`

Purpose:
- generic async loop used by all periodic reaper services

Main entrypoints:
- `run_reaper_loop(session_factory, poll_interval_seconds, stop_event, logger, *, collect_message, failure_message, cycle) -> None` — opens a session, calls the `cycle` callback, commits, sleeps until `stop_event` is set or the interval elapses; exceptions are logged and swallowed per cycle

Reuse this module when:
- adding a new periodic background task that follows the session-per-cycle pattern

Do not reimplement:
- the graceful shutdown and error-swallowing loop

Notes:
- currently consumed by `clarification_reaper`, `task_reaper`, and `session_lock_reaper`
- the `cycle` callback receives the active session; the runner commits after it returns

---

## `category_service.py`

Purpose:
- standalone CRUD for `ProblemCategory` records
- guards deletion when a category is assigned to one or more problems

Main types:
- `CategoryInUseError` — raised by `delete_category` when the category is in use

Main entrypoints:
- `list_categories(session, query=None, limit=None) -> list[ProblemCategory]` — all categories ordered by name; optional substring filter and row cap
- `get_category(session, category_id) -> ProblemCategory | None`
- `get_or_create_categories(session, names) -> list[ProblemCategory]` — normalises names to lowercase, creates missing ones
- `create_category(session, name) -> ProblemCategory` — raises `ValueError` if blank, too long (>48), or already exists
- `rename_category(session, category, new_name) -> None` — raises `ValueError` on conflict; no-op if name unchanged
- `delete_category(session, category) -> None` — raises `CategoryInUseError` if any problem references the category
- `replace_problem_categories(session, problem, categories) -> None` — replaces all categories on a problem atomically
- `count_problems_for_category(session, category) -> int`

Reuse this module when:
- building any category management UI
- validating or applying category names from an import payload
- checking whether a category can be safely removed

Do not reimplement:
- name normalisation (always lowercase, stripped)
- in-use guard for deletion

---

## `actor_service.py`

Purpose:
- resolve the authenticated actor for contest-scoped routes from the JWT cookie
- reuse the request-cached validation result so contest-scoped auth does not
  validate the same JWT repeatedly

Main entrypoints:
- `get_actor_from_token(request, contest, session) -> UberAdmin | User`
  Use when a route accepts either a contest user from the same contest or an enabled UberAdmin.
- `load_enabled_uberadmin(request, session, username) -> UberAdmin | None`
  Loads an enabled account by token subject and reuses it for the same request,
  database session, and username. The global auth guard checks it before
  enabling refresh, and the contest, dashboard, and avatar resolvers use the
  same loader. Missing and disabled accounts both return `None`.

Typical consumers:
- `web.dependencies.get_contest_context`
- `web.dependencies.get_contest_admin_context`

---

## `session_policy.py`

Purpose:
- express the single-session, single-IP team login policy in exactly one place
- decide, for one authenticated request, whether the session is the current one
  and whether it comes from the address the user is bound to
- own the three state transitions the policy needs, each as one conditional SQL
  statement rather than a read-then-write

Once a contest has started, a user whose `allow_concurrent_login` is false holds
one session, from one client IP. Before the start nothing is enforced, and after
the end nothing is enforced either (`Contest.is_running` is exactly the window).
Staff are exempt by **current role** (`EXEMPT_ROLES`), never by the column's
default: an administrator whose flag was cleared by the contest-wide bulk toggle
must still be exempt, and getting that wrong locks the organisers out of their
own running contest.

Two properties are load-bearing:

- **The epoch is bumped by every login, including pre-start logins**, and only
  *enforced* from the start instant. By the time enforcement begins, each
  pre-start session already carries a distinct epoch and only the newest matches
  the row. Without the unconditional bump those sessions would share one epoch
  and the survivor would be whichever made the first request after the start --
  a race a forgotten background tab can win against the machine at the venue.
- **No transition is a read-then-write.** Two requests can observe the same
  unbound user and two logins can read the same epoch. The binding is an
  `UPDATE ... WHERE locked_ip IS NULL` whose row count says who won, and the
  bump is `SET session_epoch = session_epoch + 1 RETURNING`, evaluated by the
  database.

Main entrypoints:
- `policy_applies(user, contest) -> bool`
  Pure. Whether the policy governs this user on this contest right now.
- `policy_may_apply(user) -> bool`
  Pure. The half of that question a caller holding only the user can answer, so
  a request that could never be governed loads no contest. It is a *half* of the
  predicate rather than a second copy: `policy_applies` is defined in terms of
  it, so the two cannot drift apart about who is exempt.
- `evaluate_session(session, user, contest, *, token_epoch, client_ip) -> SessionVerdict`
  The per-request decision, binding the address when the user is still unbound.
  Only `ALLOW` may proceed; `STALE_SESSION` means a newer login superseded this
  one and `FOREIGN_ADDRESS` means the request came from elsewhere.
- `bind_client_ip(session, user, client_ip, *, expected_epoch) -> SessionVerdict`
  Binds, or says which guard refused: `FOREIGN_ADDRESS` when another address won
  the race, `STALE_SESSION` when a login superseded the session while the bind
  was in flight. Commits on its own.
- `authorize_login(session, user, contest, *, client_ip) -> LoginOutcome`
  The login-time transition: mints this login's epoch and, when the policy
  applies, does so in the *same* guarded statement that binds the address.
  Raises `SessionLoginRefusedError` when the binding refuses the login. Left to
  the caller's transaction.
- `bump_session_epoch(session, user_id) -> int`
  Supersedes every session a user holds. Left to the caller's transaction.
- `clear_ip_lock(session, user_id) -> int`
  Releases the binding *and* bumps the epoch, so the release means "start
  again" rather than letting a bound session immediately re-bind the same
  address. Left to the caller's transaction.

Two argument edges are decided rather than incidental:

- A `token_epoch` of `None` is accepted **only while the stored epoch is still
  zero**, which is exactly "this user has not logged in since the feature
  deployed". Every session live at that moment carries a token minted before the
  claim existed, and refusing them all would sign out a running contest on a
  rolling deploy; accepting them unconditionally would be worse, since such a
  token would outlive the login meant to supersede it. The grace period closes
  by itself, per user, at that user's first login.
- A `client_ip` of `None` never *binds* -- there is nothing to bind -- but is
  refused against an existing binding, since the request cannot be shown to come
  from the bound address. `authorize_login` refuses a login the same way, and
  guards that decision in SQL rather than reading it off the loaded row.

`authorize_login` is where the login-time rule lives, and two things about it are
decided rather than incidental:

- **The bump is unconditional** -- before the start, and for users the policy
  never governs -- because that is what gives each pre-start session a distinct
  epoch. Only the *enforcement* is windowed.
- **The bump is guarded by the binding, in one statement.** Bumping first and
  checking the address second would let a refused attempt advance the epoch,
  signing the venue's session out on behalf of a login that was never allowed to
  start. A known address guards on `locked_ip IS NULL OR locked_ip =
  :client_ip`, so a same-address relogin matches it -- a team whose browser
  crashed can sign back in, and still supersedes its own older tab. An address
  that cannot be determined guards on `locked_ip IS NULL` alone and binds
  nothing. That second guard is not cosmetic: an unbound row read into memory may
  have been bound by another transaction since, and an unguarded bump would then
  invalidate the token of the session that had just won the binding while minting
  one that no address can use.

`SessionLoginRefusedError` is deliberately **not** a `ValueError`, and the route
catches that base class rather than its subclasses, so a refusal added later
cannot fall through to the credentials branch by omission. The password was
already proven, so the route must not count a refusal against the credentials
throttle nor report it as a wrong password. `SessionIpLockedError` names the
address the sessions are bound to and points at the staff's *Clear IP lock*;
`SessionBindingContendedError` says the binding kept moving and asks for a
retry -- it is reachable only when an administrator's release repeatedly lands
between the guarded write and the read that diagnoses it
(`_AUTHORIZE_LOGIN_ATTEMPTS`). Refusing there is the safe direction: the
alternative is an unguarded bump that would supersede whichever session actually
holds the binding.

That retry exists because an *unlocked* row read back after a missed write is
not a missing one. Reporting it as missing would surface a correct password as
invalid credentials and charge the throttle for it, so the two are told apart and
only the missing row is an error.

`bind_client_ip` commits its own write and the others do not, and the split is
deliberate. A binding must survive a request that fails afterwards, or it would
simply be re-raced by the next one; it runs before the route body, when the
session holds nothing else. The epoch bump, the login authorization and the lock
release must instead land with what the caller is doing -- the token it mints,
the login history row, the audit row it writes.

`bind_client_ip` and `authorize_login` are the two functions handed a loaded
`User`, and both synchronize it with `set_committed_value` rather than
assignment, so the attribute is not left pending for a later flush to write back
over a release made in the same request. `bump_session_epoch` and `clear_ip_lock`
take a user **id** and touch no ORM object at all; a caller holding a loaded
`User` refreshes it if it needs the new values.

`SESSION_EPOCH_CLAIM` is the token claim carrying the epoch a session was minted
at. It lives here rather than beside the other token claims because it is the
policy's vocabulary: the login stamps it and the resolvers read it, but only this
module knows what it means.

Typical consumers:
- `web.services.authentication_service.AuthenticationService.user_login`
- `web.services.session_guard` (every authenticated request)
- (not yet) the admin clear-IP-lock route lands in a later step of #216

---

## `session_guard.py`

Purpose:
- apply the single-session policy to one Web *request*, as opposed to one row
- load the request's contest user once, however many resolvers ask for it

`session_policy` owns the rule; this module is the plumbing that reaches it from
a request -- reading the epoch claim off the validated token, loading the user
and its contest, and turning a refusal into the bounce a browser understands.
The split keeps the policy module free of FastAPI and lets the rule be tested
against rows while this is tested against requests.

Main entrypoints:
- `enforce_session_policy(request, session) -> None`
  Allows the request, or raises the redirect that signs a refused session out.
  Idempotent per request: the verdict is cached on `request.state`.
- `load_request_contest_user(request, session, *, username, contest_id) -> User | None`
  The request's contest user, loaded once and cached against the session that
  loaded it -- a user attached to a *different* session is never handed back.

Four decisions are worth stating:

- **It runs in `enforce_web_default_auth`, not in the actor resolvers.** Web has
  three resolvers plus `POST /session/heartbeat`, which resolves nobody at all;
  a rule written into the resolvers would have left the one endpoint whose whole
  purpose is to extend a session as the one endpoint that never checked whether
  the session still exists.
- **It runs before `mark_auth_refresh_eligible`.** That call used to fire on
  token validity alone, so a session the policy rejects still left the request
  with a rotated cookie -- a sign-out that renewed itself.
- **The contest is loaded only when the user could be governed at all**
  (`policy_may_apply`). Every staff member, and every team on a deployment that
  never turned the flag off, is settled by the user row the resolver was going
  to load anyway, which is what makes this affordable in front of every route.
- **A token naming no contest, or naming a user or contest that no longer
  exists, is left alone.** The policy has nothing to say about an UberAdmin, and
  the resolver that runs next already bounces the others with the message that
  fits them.

Typical consumers:
- `web.dependencies.enforce_web_default_auth`, `get_request_user`,
  `get_avatar_viewer`
- `web.services.actor_service.get_actor_from_token`

---

## `authentication_service.py`

Purpose:
- authenticate UberAdmins and contest users
- issue JWTs
- refresh active web-session JWTs while preserving actor claims
- record login history with optional geolocation

Main types:
- `AuthAction`
- `AuthenticationService`

Main entrypoints on `AuthenticationService`:
- `uberadmin_login(username, password, session, *, ip_address=None, source_port=None, user_agent=None) -> str`
- `user_login(username, password, contest_id, session, *, ip_address=None, source_port=None, user_agent=None) -> str`
- `create_access_token(*, sub, audience, extra_data=None, session_started_at=None) -> str`
- `should_refresh_token(result) -> bool`
- `is_absolute_session_cap_exceeded(result) -> bool`
- `build_refreshed_access_token(result) -> str | None`
- `logout(token) -> None` — revokes the raw JWT string via `JWTService.revoke()`; best-effort (no-op when store is unavailable)
- `jwt_service`

Notes:
- successful login writes `Login_History`, resolving the client IP via
  `GeolocationIP.get_details_by_ip` into structured columns (`country_code`,
  `subdivision_code`, `district`, `city`, `is_eu`, `as_number`); the web module has
  no login-history viewer, so these are captured for parity/audit only
- `/login` and `/c/{slug}/login` use shared auth throttling from
  `shared.services.auth_rate_limit`; lockouts return HTTP 429 with
  `Retry-After`. The settings builder lives in
  `password_confirm_throttle.auth_rate_limit_settings()` and is shared with the
  password-reconfirmation routes
- login history uses generated BIGINT identifiers to keep append-only audit
  storage compact
- login-issued tokens include a `session_started_at` marker used to enforce the
  optional absolute sliding-session cap
- `user_login` runs every contest login through
  `session_policy.authorize_login`: the user's `session_epoch` advances on every
  login (pre-start ones included) and is stamped into the token, and a governed
  team's first login of a running contest binds `locked_ip` to its address in the
  same statement. A login from a different address raises `SessionIpLockedError`
  after the password check, which the route reports as itself rather than as a
  credentials failure -- it writes no `Login_History` row, advances no epoch, and
  never touches the auth throttle
- logout revocation is backed by `ValkeyRevocationStore`; revoked JTIs are stored with a
  TTL matching the token's remaining lifetime so entries expire automatically
- IP geolocation and external request helpers are shared services under `shared/services/`
  (`geolocation.py` and `network_utils/`) so web and arena login flows use the same behavior

Typical consumers:
- `web.routes.auth`
- `web.middleware.auth_token_refresh`
- dependency helpers that reuse the request-cached token validation result

---

## `dependencies.py`

Purpose:
- enforce Web's default-deny authentication gate
- resolve authenticated actors for contest-scoped and admin-scoped routes

Main entrypoints:
- `enforce_web_default_auth(request, session) -> None`
- `get_request_user(request, session) -> User`
- `get_uberadmin(request, session) -> UberAdmin`
- contest context and role helpers used by Web route modules

Notes:
- the global gate allows only `/`, `/contests`, `/contests/past`, `/login`,
  `/c/{slug}/login`, `/health`, `/favicon.ico`, `/assets/*`, `/static/*`,
  `/problem-set/*`, and `/announcements/*` (the public announcement board)
  without a valid session cookie
- route-local role checks remain the authoritative authorization layer

---

## `web/middleware/auth_token_refresh.py`

Purpose:
- validate `noca_access_token` at most once per request
- rotate active web-session JWTs when the remaining lifetime reaches half of
  `NOCA_JWT_EXPIRE_SECONDS`
- expire the auth cookie when the optional absolute session cap is exceeded

Canonical location:
- `web/middleware/auth_token_refresh.py` (middleware, not a service)

Main entrypoints:
- `AuthTokenRefreshMiddleware`

Notes:
- stores the validated token result on `request.state.validated_token`
- downstream auth dependencies must explicitly mark the request as refreshable
  only after they resolve a real actor from the database
- skips refresh on login and logout endpoints to avoid overwriting route-owned
  cookie changes

---

## `contest_removal_service.py` and `contest_removal_files.py`

Purpose:

- permanently remove one inactive contest across PostgreSQL, Valkey, and the
  problem-artifact filesystem
- collect the complete contest-owned identifier set before cleanup, including the
  per-team announcement read markers in `clarification_reads`, which are deleted
  explicitly just before their clarifications rather than left to the FK cascade,
  so the deletion graph stays readable and testable; the output-checker attempts
  of its judgments, solution tests and profiling runs
  (`submission_output_checker_attempts`, `solution_test_output_checker_attempts`,
  `profiling_output_checker_attempts`, #8) are deleted explicitly with their owners
  the same way
- delete the contest event log (`contest_events`, #391) explicitly, after the
  audit and override rows that link to it and before the submissions, tasks,
  clarifications, users, and problems it references
- quarantine PDF, Markdown, and test-case artifacts until the database
  transaction commits
- retain global languages, global problem categories, UberAdmins, unrelated
  contests, and existing security events

Main entrypoints:

- `remove_inactive_contest(session, *, contest_id, actor_uberadmin_id,
  actor_uberadmin_label=None, valkey_runtime, statement_dir, testcase_dir) ->
  ContestRemovalResult` locks
  and rechecks the contest, strictly purges its runtime state, quarantines its
  files, deletes its database graph, writes one sanitized warning audit event,
  and commits
- `quarantine_problem_files(problem_ids, *, statement_dir, testcase_dir) ->
  ContestFileQuarantine` moves guarded artifacts to same-root quarantine
  directories for rollback or final erasure
- `ContestRemovalTargets` and `ContestRemovalResult` expose typed cleanup input
  and result data
- `ContestRemovalNotFoundError`, `ContestRemovalActiveError`, and
  `ContestRemovalError` expose actionable failure classes

Notes:

- the route must reconfirm the acting UberAdmin password before calling the
  service; passwords never enter the service or audit record
- Valkey cleanup runs before files or PostgreSQL are changed and must verify
  that queue entries, job hashes, locks, buffered commands, and scoreboard
  variants are absent
- failures before commit roll back PostgreSQL and restore every quarantined
  artifact; successful commits erase the quarantine
- the retained `contest_deleted` security event stores only the acting
  UberAdmin ID, that UberAdmin's username as the event `actor_label` (so the
  viewers name the actor instead of showing an opaque id), and the deleted
  contest ID

---

## `contest_service/`

Purpose:
- active and inactive contest lookup
- contest dashboard grouping
- contest metadata validation/update
- past contest deactivation
- contest-level (global) animator medal-cutoff updates
- contest creation with initial owner admin
- contest clock payload generation
- chief judge assignment validation

Internal structure:
- `models.py` — shared DTOs and normalized metadata state
- `queries.py` — contest and language lookup helpers
- `authorization.py` — admin access and chief-judge guard helpers
- `forms.py` — `ContestMetadataInput` and form serialization helpers
- `presentation.py` — metadata view-building, dashboard grouping, and clock/status helpers
- `validation.py` — metadata field validation and in-memory update staging
- `updates.py` — persisted metadata/language update flows
- `locking.py` — `lock_contest_for_update()`: re-reads the contest `FOR NO KEY UPDATE` before a contest-level decision (#391); it serializes contest-level writers without conflicting with the foreign-key key share of inserted sites, users and events
- `lifecycle_actions.py` — `start_contest_now()`, `release_final_scoreboard()`, `set_problem_set_release()`: decided on the locked row, each records its contest event; a concurrent second request reports `unchanged` and writes nothing
- `lifecycle_events.py` — `settings_snapshot()` and the recorders of `CONTEST_STARTED_EARLY`, `CONTEST_ENDED_EARLY`, `CONTEST_SETTINGS_CHANGED` and the release events
- `creation.py` — create-contest flow and blank create form defaults
- `metadata.py` — compatibility re-export module that preserves the previous import surface

Main types:
- `ContestMetadataInput`
- `ContestMetadataView`
- `ContestMetadataResult`
- `ContestDashboardGroups`
- `ContestCreationResult`
- `ContestRulesSummary`

Main entrypoints:
- `get_contest_by_slug(slug, session) -> Contest`
- `get_contest_by_id(session, contest_id) -> Contest | None`
- `get_inactive_contests(session) -> list[Contest]`
- `deactivate_past_contest(session, contest_id) -> Contest | None`
- `update_contest_global_medals(session, contest, gold, silver, bronze) -> Contest` — thin wrapper over `shared.services.animator_access_service.update_contest_global_medals`, mirroring `site_service.update_site_medals`. All-or-nothing: pass three ordered positive ints, or three `None`s to disable the contest's global medals. Does **not** commit, so the caller can batch the global and per-site cutoffs into one transaction.
- `ensure_contest_admin_or_uberadmin(actor) -> None`
- `contest_metadata_validation_errors(exc) -> list[str]`
- `build_contest_metadata_form_data(contest) -> dict[str, Any]`
- `build_contest_metadata_view(contest, *, site_names=None) -> ContestMetadataView`
- `build_contest_metadata_view_with_sites(session, contest) -> ContestMetadataView`
- `contest_status_label(contest) -> str`
- `build_contest_clock_payload(contest) -> dict[str, int | str]` — returns the
  server time and the contest's start, end, scoreboard-freeze, and
  answer-silence boundaries as absolute epoch milliseconds, plus the current
  `upcoming`, `running`, `frozen`, `silence`, or `past` state. The browser uses
  the boundary fields to advance the persistent navbar phase between polls.
- `build_contest_rules_summary(contest) -> ContestRulesSummary` — template-ready
  view of the contest's public rules for the dashboard banner: printing
  availability, duration and local start/end, scoreboard-freeze and
  answer-silence moments, wrong-answer penalty minutes, and the penalizing
  verdict list (mirrors `shared.services.scoreboard_projection`, honoring
  `ce_adds_penalty` and `accept_pe`). The banner template also states the three
  ranking keys in tie-break order; they are invariant across contests, so they
  are literal in `contest/_rules_summary.html` rather than fields here. Key 3
  names its resolution ("to the second") because it is the one place the
  scoreboard reads finer than the whole minutes shown everywhere else.
- `get_active_contests_grouped(session) -> ContestDashboardGroups`
  groups active contests by lifecycle state and sorts upcoming contests by
  `(start_time, login_slug)` ascending, earliest start first.
- `sort_past_contests_recent_first(contests) -> list[Contest]` — pure helper sorting `ContestDashboardGroups.past_contests` by `(end_time, login_slug)` descending; used by the `/` and `/contests/past` gateway pages to preview and paginate past contests most-recently-ended first
- `validate_contest_metadata_update(contest, *, metadata, site_names=None) -> ContestMetadataResult`
- `update_contest_metadata(session, contest, actor, *, metadata, site_names, language_ids) -> ContestMetadataResult`
- `build_blank_contest_form(default_start_time) -> dict[str, Any]`
- `create_contest_with_owner(session, *, creator_username, contest_name, login_slug, metadata, owner_username, owner_fullname, language_ids) -> ContestCreationResult`
- `ensure_contest_has_sites(session, contest) -> None`
- `validate_chief_judge_assignment(session, contest, user_id) -> list[str]` — validates that a user is a JUDGE member of the contest; returns errors list (empty = valid)
- `list_contest_judge_ids(session, contest, *, exclude_user_id=None) -> list[str]` — ids of the contest JUDGE users, ordered by `fullname, username`
- `ensure_chief_judge_reassignable(session, contest, user) -> None` — raises `ChiefJudgeInvariantError` (a `ValueError`) when `user` is the current chief judge and two or more other judges remain, so there is no unambiguous successor; call **before** demoting or removing a user
- `reconcile_chief_judge(session, contest, *, excluded_user_id=None) -> None` — restores the chief-judge invariant after a role change or removal: keeps a still-valid chief judge, promotes the contest's only judge, clears the assignment when no judge is left; call **after** the change, before commit

**Chief-judge invariant**: a contest with at least one JUDGE must have a chief judge, and a
contest with no judge has none. `contest_user_service.crud` enforces it on every role
mutation (`create_user`, `update_user`, `remove_user`, and therefore the batch importer), and
`judging_service.chief_judge` refuses to clear the assignment while the contest has judges —
the role can only be handed over to another judge. Contests that already violated the
invariant are not backfilled; they are repaired the next time their users are touched.

Reuse this module when:
- you need contest metadata rules
- you need contest-scoped site list synchronization inside the metadata screen
- you need contest creation logic
- you need contest lifecycle labels or clock payloads
- you need active contests grouped for dashboards or public listing
- you need inactive contest listing or past contest deactivation for UberAdmin flows
- validating a chief judge assignment candidate

Do not reimplement:
- timing validation
- timezone/start-time validation
- contest metadata/site synchronization and the "at least one site" rule
- contest creation + owner bootstrap
- chief judge eligibility checks

Notes:
- `ContestMetadataView` now carries `site_names` for the metadata page's editable site list.
- `create_contest_with_owner` bootstraps each new contest with a default `"Main"` site and inserts the `contest_languages` rows in the same transaction. `language_ids` must be non-empty.
- `build_blank_contest_form` defaults a 300-minute contest to stop scoreboard updates at minute 280 and answers at minute 290, matching the create wizard's duration-relative offsets.
- `update_contest_metadata` locks the contest row before validating, so its diff comes from the row it writes and it serializes with the problem-set release route; a change on a started contest records `CONTEST_SETTINGS_CHANGED` (public only when duration, answer cutoff, freeze, print requests or the problem-set release flag changed; timeouts and sites stay in the staff part)
- `lock_contest_for_update` relabels the SQLite-naive `start_time` as UTC (`shared.db_datetime.as_utc`) without marking it dirty, so callers comparing it with an aware clock behave as on PostgreSQL
- `update_contest_metadata` now also synchronizes `contest_languages` while the contest is upcoming. Removed languages trigger transactional cleanup of stale `problem_language_limits` rows across that contest's problems; newly added languages rely on fallback problem limits until explicit overrides are set.
- contest metadata includes `allow_print_requests`, which remains editable even while the contest is running/past (explicit exception to the general lock behavior for non-timing fields).
- contest metadata accepts a blank `contest_url`; create and edit persist an empty string when no website is provided.
- `ensure_contest_has_sites` is used before `start-now`; contests cannot be started or metadata-edited without at least one site.
- `get_contest_by_slug` only returns active contests. Contest-scoped routes and contest login therefore reject inactive contests with 404; UberAdmin inactive-list views use `get_inactive_contests` instead.
- `deactivate_past_contest` commits the `active=False` change only for active contests whose end time has passed; it returns `None` for live, upcoming, missing, or already inactive contests.
- forced `end-now` contest termination shortens `duration_minutes` and clamps dependent timing fields so `stop_updating_scoreboard <= stop_answers_after <= duration` and timeout fields remain strictly below duration.

---

## `judging_service/`

Purpose:
- chief-judge assignment, removal, and verdict override
- submission review lock lifecycle (acquire, release, timeout)
- human verdict confirmation for non-`autojudge_only` contests
- submission rejudging
- admin bulk rejudging for persisted problem-limit-change batches
- balloon task reconciliation after final verdict changes
- submission judging-history assembly

Internal structure:
- `types.py` — request/response DTOs and Pydantic models
- `chief_judge.py` — chief-judge assignment, listing, and removal rules
- `review.py` — review lock acquisition/release and human confirmations
- `verdicts.py` — verdict override flow
- `history.py` — shared audit-log interpretation for review pages and reports
- `history_data.py` — fixed-count set queries for submissions, judgments, decisions, actors, and batches
- `rejudge.py` — individual rejudge/`FAILED`/held-judgment recovery, submission lock, transactional request audit, and balloon side effects
- `rejudge_batch.py` — rejudge of the pending rows of a problem limit-change batch
- `failure_selection.py` — the single definition of a *current* judgment that needs an operator (`FAILED` without verdict, or held), shared by list, counters, dashboard warning, preview and execution
- `failure_recovery_prepare.py` — prepares/cancels failure-recovery batches and prunes abandoned previews
- `failure_recovery_confirm.py` — confirms a prepared batch: revalidation under lock and one-transaction recovery
- `failure_recovery_view.py` — paginated read models for the failure list and the batch preview/result
- `rejudge_history.py` — explicit/legacy request provenance and separate batch creator resolution
- `rejudge_events.py` — contest-event helpers: the pending individual `REJUDGE` event, the `OVERRIDE_SUPERSEDED` consequence, and recovery-batch problem snapshots (#391)

Main types:
- `VerdictOverrideRequest`
- `VerdictOverrideResponse`
- `JudgingHistoryEntry`
- `JudgingHistoryResponse`
- `ContestSetChiefJudgeRequest`
- `ChiefJudgeAdminPanel` — named tuple with `current_chief_judge`, `judges`, and `can_remove`
- `JudgingServiceError` — base class
- `JudgmentNotDoneError`
- `SameVerdictError`
- `ChiefJudgeRemovalBlockedError`
- `AlreadyConfirmedError`
- `JudgmentNotReadyError`
- `NoFinalVerdictError` — rejudge attempted when the current `DONE` judgment has no final verdict (awaits human confirmation)
- `RejudgeNotEligibleError` — the current judgment is queued or in progress and the judge has not given up on it (held)
- `StaleRejudgeOriginError` — the judgment the requester saw is no longer the current one
- `ReviewAlreadyLockedError`
- `ReviewLockUnavailableError`
- `ReviewNotHeldByActorError`

Main entrypoints:
- `acquire_submission_review(session, judgment, actor, contest, lock_client) -> SubmissionJudgment` — JUDGE or ADMIN; acquires a Valkey TTL lock keyed by contest and judgment id; blocks if actor already confirmed this judgment or if `final_verdict` is already set
- `release_submission_review(session, judgment, actor, contest, lock_client, *, force=False) -> None` — releases the Valkey review lock; `force=True` allows privileged force-release
- `set_chief_judge(session, contest, judge_id, requesting_user) -> Contest` — owner or UberAdmin only; validates the selected user via `validate_chief_judge_assignment`; a `None` id clears the assignment and is refused with `400` while the contest still has judges (chief-judge invariant)
- `list_contest_judges(session, contest) -> list[User]` — returns contest judges ordered by full name then username
- `get_chief_judge_admin_panel(session, contest) -> ChiefJudgeAdminPanel` — returns current chief judge, assignable judges, and whether removal is allowed (`can_remove` is only true for a judgeless contest with no override history)
- `remove_chief_judge(session, contest, requesting_user) -> Contest` — owner or UberAdmin only; blocked once the current chief judge has executed any verdict override in the contest, and refused with `400` while the contest still has judges (chief-judge invariant)
- `override_verdict(session, submission_id, new_verdict, reason, actor, contest) -> VerdictOverride` — chief judge or ADMIN; contest-scoped DONE-only override; locks the submission with `lock_submission_for_rejudge` (so an override and a rejudge serialize), records a staff `VERDICT_OVERRIDE` contest event linked from the override row, creates the `VerdictOverride` row and relies on the submission model hook to update `SubmissionJudgment.final_verdict` (that transition is linked to the event too)
- `get_judging_history(session, submission_id, requesting_user, contest) -> JudgingHistoryResponse` — assembles audit-derived status/verdict-change rows, explicit rejudge requests and overrides. Includes request actor/type/current role, reason, origin, predecessor/replacement IDs, batch reference/creator, legacy unavailability and `worker_name` (read back from the autojudge's "Worker <name> dispatched judgment" message, so the review page can render it as code); lists `OPERATIONAL_HOLD` rows (kind `hold`, staff only, since the history is never served to teams); preserves other status-only transitions, including FAILED before SUPERSEDED, and suppresses the replacement hook-created duplicate
- `lock_submission_for_rejudge(session, submission_id, contest) -> Submission | None` — locks the contest submission `FOR UPDATE` and reloads its judgments and their overrides under the lock; shared by the individual and batch paths and by `override_verdict`, so they all serialize
- `rejudge_submission(session, submission_id, actor, contest, lock_client=None, *, reason, expected_judgment_id) -> SubmissionJudgment` — chief judge, ADMIN or UBERADMIN; locks the submission, requires `expected_judgment_id` to still be the current judgment (`get_current_judgment`, which includes `FAILED`), recovers a `FAILED` judgment without a verdict or a non-terminal one the judge held after exhausting its attempts (`is_held_judgment`), or rejudges a `DONE` one with a final verdict, supersedes it, force-releases its Valkey review lock when available, and creates a new `QUEUED` judgment with an atomic `REJUDGE_REQUESTED` event. Requires a trimmed 10–500 character reason; audit identity supports both User and UberAdmin
- `queue_limit_change_batch_rejudges(session, batch, contest, actor, lock_client, *, language_id=None) -> list[SubmissionJudgment]` — ADMIN/UBERADMIN only; re-reads the batch rows `FOR UPDATE` (so two overlapping requests serialize and the loser finds them already `QUEUED`), then locks the submissions in id order like the individual path, requeues the pending ones and marks drifted rows as `STALE`
- `count_interventions(session, contest, filters=None) -> InterventionCounts` / `list_intervention_ids(...)` / `intervention_entities_query(...)` (`failure_selection.py`) — current judgments needing intervention, split into `FAILED` (no verdict) and held. A submission counts by its newest non-`SUPERSEDED` judgment, never by a historical failure; held is a non-terminal judgment with `held_at`, so it is not also counted as queued or running. `condition_of(judgment)` is the Python-side twin used under lock
- `prepare_recovery_batch(session, contest, actor, *, filters, submission_ids) -> JudgmentRecoveryBatch` — chief judge, ADMIN or UBERADMIN; persists the fixed set of `(submission, origin judgment, observed condition)` items (`rows`: only ticked submissions that still need intervention, so client ids never widen the set; `all_filtered`: every match of the filters across all pages) and prunes the contest's `PREPARED` previews older than `PREPARED_BATCH_TTL` (7 days, a product rule, no setting). The preparer is the only actor who may confirm. Nothing is superseded or published
- `confirm_recovery_batch(session, contest, actor, batch_id, *, reason) -> RecoveryOutcome` — locks the batch `FOR UPDATE` (a completed batch returns its persisted result with no successors), requires the author and permission, then locks the submissions in id order like the limit-change batch and re-reads each origin: an origin that is no longer the current judgment (`already_recovered`/`missing`), no longer needs intervention (`no_longer_eligible`) or changed condition (`condition_changed`) is `SKIPPED` with its reason; the rest go through `queue_rejudge_for_loaded_submission` (the individual path's code) with `recovery_batch_id` and `release_review_lock=False`. Everything, including the item results and `COMPLETED`, is one transaction; an unexpected error propagates and rolls all of it back, leaving the batch `PREPARED`. No Valkey or queue call happens in the service
- `cancel_recovery_batch(session, contest, actor, batch_id) -> bool` — deletes an unconfirmed preview (author only)
- `release_review_locks(lock_client, contest, judgment_ids)` / `normalize_rejudge_reason(reason)` (`rejudge.py`) — shared by the individual and batch paths
- `confirm_verdict(session, submission_id, verdict, judge, contest, lock_client) -> HumanSubmissionConfirmation` — JUDGE or ADMIN; creates a human confirmation for the active `DONE` judgment; requires the caller to hold the review lock when Valkey is available; the submission model hook derives `final_verdict` from confirmations
- `can_confirm_verdict(actor, contest) -> bool` / `confirmation_is_decisive(actor, contest) -> bool` / `can_override_verdict(actor, contest) -> bool` / `is_chief_judge(actor, contest) -> bool` — the single source of truth the routes and templates share. The chief-authority pair (chief judge **and contest admins**, from `chief_judge_permissions.py`) cast decisive confirmations and may override; uberadmins may do neither, since `human_submission_confirmations.judge_id` and `verdict_overrides.overridden_by` are foreign keys into `users`
- `create_balloon_task_if_needed(session, submission_id, contest) -> Task | None` — reconciles balloons after a normal accepted final verdict and returns any new delivery for that submission’s team

Reuse this module when:
- assigning or changing `contest.chief_judge_id`
- implementing any manual post-DONE verdict override flow
- implementing manual verdict confirmation for non-`autojudge_only` contests
- rendering first-solve balloon highlights in tasks, runs, or scoreboard views
- implementing the review lock lifecycle (acquire/release/force-release)
- presenting or returning authoritative submission judging history, including request reason, actor type, origin, old/new judgment links, optional batch reference/creator, and explicit legacy unavailability
- triggering rejudges
- queuing bulk rejudges from running-contest problem-limit changes

Do not reimplement:
- chief-judge validation and authorization
- chief-judge removal guard based on existing override activity
- active-judgment selection rules for override
- guard logic that blocks repeated confirmation by the same judge
- review lock acquisition, release, and degraded-mode enforcement via Valkey
- history filtering that drops status-only audit rows and suppresses duplicate override audit rows
- balloon task deduplication logic

Notes:
- services flush, never commit; routes own `await session.commit()`
- `override_verdict` does not publish Valkey events; callers must commit first, then call `publish_verdict(...)`
- `confirm_verdict` raises `JudgmentNotReadyError` when the active judgment is not `DONE`
- `confirm_verdict` raises `AlreadyConfirmedError` when the same judge tries to confirm the same judgment twice
- `confirm_verdict` raises `ReviewNotHeldByActorError` when the caller does not hold the review lock
- `confirm_verdict` raises `DecisiveConfirmationExistsError` when a decisive (chief or admin) confirmation already settled the judgment
- `remove_chief_judge` raises `ChiefJudgeRemovalBlockedError` when the current chief judge has already executed an override in the contest
- `rejudge_submission` raises `StaleRejudgeOriginError` for an outdated origin, `NoFinalVerdictError` for a `DONE` judgment awaiting confirmation and `RejudgeNotEligibleError` for a queued or running one; a missing `expected_judgment_id` is a 400
- `judgment_utils.get_current_judgment` returns the newest non-`SUPERSEDED` judgment, `FAILED` included, with a deterministic `(created_at, id)` tie-break; `get_active_judgment` keeps excluding `FAILED`
- a failure-recovery batch stores its items in `judgment_recovery_batch_items` (`UNIQUE(batch_id, submission_id)`); its audit rows carry `request_origin = failure_recovery_batch` and `recovery_batch_id`, never the limit-change `source_batch_id`
- the batch routes publish after the commit: release the review locks of the superseded origins, enqueue each successor on the **normal** queue with `is_rejudge=True` (so a mass recovery never outranks new submissions), then invalidate the result caches; each step is best effort because the autojudge reconciliation re-enqueues a `QUEUED` judgment missing from the queue
- `queue_limit_change_batch_rejudges` is intentionally idempotent at the batch-row level: rows are processed once into `QUEUED` or `STALE`, under a row lock so concurrency cannot break that
- batch requests record the actor who queues the batch, separately from its creator; no individual justification is required
- explicit request metadata is committed with supersession and replacement; history suppresses its hook-created duplicate and never attributes missing requester information to the system
- the routes that call it add the throttled password reconfirmation, the batch-wide per-problem cooldown (`shared/services/rejudge_cooldown.py`, `NOCA_WEB_REJUDGE_COOLDOWN_SECONDS`) and the warning-severity `admin_action` audit row; none of that lives in the service
- the `web.models.submission_invariants` hook enforces override authority and derives the final verdict; the override service reconciles eligible balloon tasks before committing
- every rejudge path writes its contest event through a `PendingContestEvent` that `queue_rejudge_for_loaded_submission(..., event=...)` ensures only after its eligibility checks: one public `REJUDGE`, `REJUDGE_LIMIT_BATCH` or `REJUDGE_RECOVERY_BATCH` per request, plus an `OVERRIDE_SUPERSEDED` consequence when the superseded judgment had an override; a request that queues or recovers nothing writes none (see `contest_event_service/`)
- `set_chief_judge` and `remove_chief_judge` lock the contest row first and record `CHIEF_JUDGE_CHANGED` on a real change
- TEAM callers are forbidden from judging-history and review access; STAFF may fetch history JSON but cannot access the HTML review page

---

## `scoreboard/`

Purpose:
- compute, cache, and serve ICPC-style contest standings
- apply contest freeze/final-release behavior consistently across roles

Internal structure:
- `service.py` — DB loading and Valkey cache orchestration (the only implementation file left in the package)
- `__init__.py` — re-exports the shared DTOs (`ProblemResult`, `TeamStanding`, `ScoreboardSnapshot`) for backwards compatibility
- the scoreboard DTOs, snapshot serialization, and the pure `compute_icpc` logic live in `shared/services/scoreboard_projection.py` (see `docs/SHARED_SERVICES.md`); this package only adapts web queries, caching, and orchestration

Ranking rules:
- teams rank by most problems solved, then lowest total time, then the earliest
  last accepted submission (`TeamStanding.last_accepted_seconds`, the only key
  read at second rather than minute resolution); teams equal on
  all three share a rank number and the next distinct team takes its
  position-based rank
- the rules themselves live in `shared/services/scoreboard_projection.py` and are
  documented once under **Ranking rules** in `docs/SHARED_SERVICES.md`; the
  animator applies the identical rules through the same function

Main types:
- `ProblemResult`
- `TeamStanding`
- `ScoreboardSnapshot`
- `ScoreboardService`

Main entrypoints:
- `ScoreboardService.compute_standings(contest, viewer_role, db) -> ScoreboardSnapshot` — computes a fresh snapshot from the database; `viewer_role` is `"admin"`, `"judge"`, or `"public"`
- `ScoreboardService.get_cached_or_compute(contest, viewer_role, db, valkey) -> ScoreboardSnapshot` — role-aware scoreboard with freeze rules and Valkey caching; uses versioned keys containing viewer, phase, scoring policy, and the shared contest-report generation; public live TTL is 180 s, full/frozen TTL is 5 s. Post-freeze submissions stay pending; earlier submissions can still receive verdicts during full silence
- `ScoreboardService.get_or_compute_final(contest, db, valkey) -> ScoreboardSnapshot` — released final scoreboard with all results visible and a 5 s cache entry; later corrections rotate the generation and reach the next render
- `ScoreboardService.invalidate_cache(contest_id, valkey) -> None` — rotates the shared result generation and retires legacy live/final keys via `shared.services.scoreboard_cache`

Reuse this module when:
- rendering contest scoreboard pages
- releasing final standings after the contest ends
- invalidating scoreboard cache after verdict events
- needing authoritative scoreboard snapshots instead of route-local ranking code

Do not reimplement:
- scoreboard freeze visibility rules
- cache-key selection for admin/judge vs public/final/frozen views
- ICPC ranking aggregation logic

---

## `team_result_visibility.py`

Purpose:
- apply the team's submission-time silence boundary to Submissions and dashboard data
- provide sanitized result objects for visible badges and HTML data attributes

Main entrypoints:
- `silence_cutoff(contest)` — active full-silence boundary, or `None` before
  silence and after an ended contest's final scoreboard is released
- `team_result_eligibility(contest)` — SQL predicate allowing submissions at or
  before `stop_answers_after * 60`; eligible results continue to settle
- `team_run_views(session, contest, submissions)` — current eligible verdicts
  and first-solve IDs; later runs expose only uniform pending status, no final
  verdict, and no automatic verdict
- `team_result_masked(contest, submission)` — whether silence withholds every
  judgment field of one submission from its team; `team_submission_views` and
  the team's output-checker feedback page (#15) share it

`TeamSubmissionResult` stays limited to status and final verdict. The
output-checker feedback link and page (`web/routes/contest_submissions_checker.py`)
read a judgment's hold themselves, and only for submissions this rule leaves
visible, so a hold is never exposed for a silenced submission.

The dashboard applies the same eligibility predicate to its solved shelf and
pending counter. First-solve queries use the same optional submission cutoff.
TEAM verdict/team query filters are ignored by `submission_service`, preventing
hidden outcomes from being inferred through row counts. Admin/judge views retain
current verdicts and their filters. Final release removes the silence restriction.

---

## `contest_presence.py`

Purpose:
- record that a contest **team** is active right now, so the scoreboard's absence
  marker means "no sign of life" rather than "has not signed in since the start",
  and so the team status map (`team_status_service.py`) can show who is online
  and from which address

Main entrypoints:
- `mark_contest_presence(request, session) -> None` — called from
  `enforce_web_default_auth` after the session policy has allowed the request
- `clear_contest_presence(request, user_id) -> None` — called from the logout
  route once the token has been resolved to an actor

Six decisions:

- **It rides the contest clock.** Every contest page re-fetches
  `GET /c/{slug}/clock` once a minute through `_base.html`, and that request is
  authenticated, so presence needs no new endpoint, no SSE stream and no client
  change. The session keepalive would have been the obvious carrier and is the
  wrong one: its cadence is derived from the token lifetime and fires every 15
  minutes at the default, far too coarse to tell an occupied seat from an empty
  one.
- **Teams only.** No other role is ever marked absent on a scoreboard, so
  marking staff would buy nothing and put a Valkey write on every
  administrator's request.
- **`GET` only**, as Arena does. A `POST` is equally good evidence, but the clock
  guarantees a `GET` from every open page within the minute, so counting writes
  would add round trips without shortening the gap.
- **After the policy verdict**, never before: a session being bounced is not
  evidence that anybody is sitting at that seat.
- **Logout clears it.** The marker otherwise outlives the session by its TTL
  (three minutes at the default) -- right for a closed lid, wrong for a team
  that pressed **Logout**, the one moment the seat is known to be released. The
  logout route drops the marker at once so the team status map does not show
  the seat occupied for another three minutes. Any resolved actor is passed;
  a marker that was never written makes the removal a no-op.
- **The marker carries the address.** The live key's value is the client
  address (`NetworkService.get_ip_from_request`), so the team status map can
  say *where* a team is working from. It never decides *whether* the team is
  online -- that is the key existing -- and a request with no usable address
  stores the reader-neutral `"1"`.

The identity domain is imported from `shared.services.team_absence_status` rather
than redeclared, because a writer and a reader naming it differently would fail
silently — as a scoreboard that marks everyone absent.

---

## `team_status_service.py`

Purpose:
- assemble the team status board -- one card per team, grouped by site, each in
  one of three states with the address to walk to -- for
  `GET /c/{slug}/team-status`, which re-renders it every 10 s

Main types:
- `TeamStatusCard(user_id, username, fullname, location, media_cache_version, status, ip, ip_is_live, last_login_at)`
  — `status` is `"online" | "offline" | "never"`; `location` is the team's room (`users.location`) or `None`
- `TeamStatusCounts(online, offline, never)` with `.total`
- `TeamStatusSiteGroup(key, label, cards, counts, attention_states)` with `.attention_cards` (the
  states shown as cards in this phase, offline before never), `.folded_cards` (the rest, online first,
  then not-yet-signed-in), `.folded_counts` and `.needs_attention`; the unassigned group's key is
  `UNASSIGNED_KEY` (`"unassigned"`)
- `TeamStatusBoard(site_groups, unassigned, counts, presence_enabled, phase, generated_at)` with
  `.groups` (every group in display order) — `phase` is `"before" | "running" | "ended"`, from the
  contest's own clock. The phase decides `attention_states`: `{offline}` before the start (a team that
  has not signed in yet is expected and folds beside the online ones), `{offline, never}` once the
  contest runs or has ended; the template also tints by phase

Main entrypoints:
- `load_team_status_board(session, contest, *, presence) -> TeamStatusBoard` —
  `presence` is the Valkey runtime, or `None` when `PRESENCE_ENABLED` is off or
  no runtime exists

Contract:
- **"never" is not decided here.** It is
  `shared.services.team_absence_status.load_teams_without_activity(session, contest.id, since=contest.start_time)`,
  the same call the scoreboard and the animator make, so the three surfaces can
  never disagree on who has shown no activity (sign-in, submission or
  clarification) since the start
- the address is a separate fact: an online team shows the value its presence
  marker carries (falling back to the last sign-in when the marker holds the
  neutral `"1"`), an offline team the address of its latest sign-in, whenever it
  happened -- a team competing on its warm-up session (#270) has no later one
  (one ordered query over `login_history`, first row per team, asked only for
  teams outside the "never" set), a team with no activity none
- presence is read with `get_users_presence_values` in chunks of
  `MAX_PRESENCE_BATCH`, so the shared reader's cap becomes a chunk size instead
  of silently reporting the tail of a large contest offline
- grouping is `group_users_by_site` from `contest_user_service`, the enrolled
  page's own, with teams that have no site in a trailing group; sites with an
  empty seat come before sites without one (a stable sort over the enrolled
  page's site order); inside a site the cards run offline, then no activity,
  then online (again stable, so ties keep the full-name order). The board is
  for triage at three hundred teams: the page renders the attention cards and
  folds the online ones into a count
- a missing or unreachable Valkey reports every signed-in team offline -- the
  honest answer rather than a false alarm -- and `presence_enabled` tells the
  template to say so; `User.media` is never loaded (the card links the avatar
  route instead)

---

## `scoreboard_display_cache.py`

Purpose:
- cache what the scoreboard page renders *around* the snapshot -- team display
  names, each team's site, and the contest's site list -- so a page that hits
  the snapshot cache does no database work at all

Why it exists:
- the snapshot has been Valkey-cached for a long time, but the two queries
  behind that decoration ran on **every** hit, including cached ones. The
  scoreboard is the most-polled page in a live contest (one HTMX refresh per
  open browser every 30 s), and each hit paid a team scan with an eager site
  load plus a site select
- it is a separate cache entry rather than extra fields on `ScoreboardSnapshot`
  because that snapshot is the shared projection the animator also reads;
  widening it for one page's template would change a contract two modules
  deploy against

Main types:
- `ScoreboardSite` — the `id` and `sitename` the page renders
- `ScoreboardDisplayData` — team names, team-to-site ids, team-to-site names,
  sites, and `teams_absent`

Main entrypoints:
- `get_scoreboard_display_data(session, contest_id, valkey, signed_in_since=None) -> ScoreboardDisplayData`
  — `signed_in_since` is the contest start while the contest is running and
  `None` otherwise, which skips the no-activity lookup entirely
- `scoreboard_display_key(contest_id) -> str` — `noca:scoreboard:display:{contest_id}`

Contract:
- 5 s TTL, matching the tightest scoreboard TTL, so a roster edit surfaces as
  fast as the standings it belongs to while the entry still absorbs the poll
  storm
- staleness is harmless by construction: the template falls back to the
  standing's own `team_fullname` for a name it does not find, and a team missing
  from the site map is one the snapshot it decorates has not published either
- reads and writes are best-effort; an unreadable payload is treated as a miss
  and a Valkey failure falls back to the queries, exactly as the snapshot cache
  does
- `teams_absent` (from `shared.services.team_absence_status`, via
  `load_absent_teams`) rides this entry rather than a second one, so the absence
  marker costs a cached scoreboard hit nothing. It is empty outside a running
  contest, and an entry cached moments before the contest ended keeps its
  markers for the rest of its 5 s TTL — the same boundary staleness the names
  and sites already carry
- a team is listed only when it has **neither** signed in, submitted nor asked a
  clarification since the start **nor** been seen since (#219, #270). The presence half reads
  `shared.services.user_presence` under the `contest` domain, written by
  `web.services.contest_presence` on ordinary authenticated `GET`s; it is
  consulted inside the 5 s entry precisely because presence moves far faster
  than a roster does. Passing no Valkey handle — which `PRESENCE_ENABLED=false`
  does — leaves the sign-in window alone, and so does a Valkey outage

---

## `problem_list_service.py`

Purpose:
- compute the per-problem solving rate and the current team's own status for the participant-facing contest problem list (`contest/problems_list.html`)

Internal structure:
- single module, no submodules

Main types:
- `ProblemCardData` — one card's worth of data: the `Problem` row, its display `label`, `solving_rate` (int percentage, 0 when the contest has no teams), and `viewer_status` (`"solved"` / `"pending"` / `"attempted"` / `"untried"` / `None`)

Main entrypoints:
- `build_problem_cards(problems, snapshot, actor) -> list[ProblemCardData]` — combines contest problems with a `ScoreboardSnapshot` (see `scoreboard/` above); `solving_rate` is `round(teams_solved / total_teams * 100)` over all teams in the snapshot, so it automatically respects the same freeze visibility the caller requested from `ScoreboardService`; `viewer_status` is populated only when `actor` is a `RoleEnum.TEAM` user with a standing in the snapshot — staff, judge, admin, and uberadmin viewers always get `None`

Reuse this module when:
- rendering any page that needs a per-problem solving rate or a team's own per-problem status, instead of querying submissions/judgments directly

Do not reimplement:
- per-problem AC-team counting or percentage rounding
- team-standing lookup by actor id

---

## `public_rate_limits.py`

Purpose:
- per-IP fixed windows for Web's two anonymous read routes, over the shared
  `shared.services.request_rate_limit` primitive

Provides:
- `enforce_problem_set_rate_limit(request)` — bucket `web:problem-set`
  (`NOCA_WEB_PUBLIC_RATE_LIMIT_PROBLEM_SET_MAX_REQUESTS` / `_WINDOW_SECONDS`,
  default 10 per 600 s), route-level on `GET /problem-set/{slug}.zip`
- `enforce_live_feed_rate_limit(request)` — bucket `web:live-feed`
  (`NOCA_WEB_PUBLIC_RATE_LIMIT_LIVE_FEED_MAX_REQUESTS` / `_WINDOW_SECONDS`,
  default 120 per 60 s), route-level on `GET /c/{slug}/live/feed.json`
- `PROBLEM_SET_LIMITER` / `LIVE_FEED_LIMITER` — the module-level in-memory
  fallbacks (tests reset them; `tests/web/conftest.py` does so autouse)

Behavior notes:
- both buckets share `NOCA_WEB_PUBLIC_RATE_LIMIT_ENABLED` and
  `NOCA_WEB_PUBLIC_RATE_LIMIT_TRUSTED_CIDRS`; policies are rebuilt from
  `settings` on every call
- installed as route-level dependencies so they run *before* the contest gate
  query: the answer depends on the client IP alone, so a `429` never confirms
  a slug or a release state
- `/c/{slug}/live/events` is deliberately **not** in either bucket: it is a
  long-lived stream and is bounded by `sse_limits.py` instead

---

## `sse_limits.py`

Purpose:
- hold the `web:sse` concurrent-connection slots for the two Web event streams
  over the shared `shared.services.sse_connection_limit` lease

Provides:
- `sse_slot_policy()` — rebuilt from `settings` on every call (`SSE_LIMIT_ENABLED`,
  `SSE_MAX_PER_IP`, `SSE_MAX_PER_USER`, `SSE_CONNECTION_TTL_SECONDS`,
  `SSE_TRUSTED_CIDRS`) so tests can monkeypatch the knobs
- `enforce_live_events_slots(request)` — yield dependency holding a per-IP slot
  for `GET /c/{slug}/live/events`
- `enforce_submissions_events_slots(request, ctx)` — yield dependency holding a per-IP
  and a per-actor slot (`ctx.actor.id`, `User` or `UberAdmin`) for
  `GET /c/{slug}/submissions/events`; depends on the same `get_contest_context` the
  route declares, so FastAPI resolves it once

Behavior notes:
- both are *yield* dependencies: teardown runs after the streamed response
  finishes, i.e. on client disconnect, and that is what releases the slots
- refusal is `429` with `Retry-After: 5`; a Valkey outage admits the stream
- lives in `services/` rather than `dependencies.py` to keep that module small

---

## `live_feed_service.py`

Purpose:
- build the public contest live-feed snapshot (last 20 finalized TEAM submissions, newest first)
- own the scoreboard-blackout anonymization for the feed

Main types:
- `LiveFeedRow` — one feed row (timestamp, team, problem label/name, language, verdict, badge class, `frozen` flag)
- `ContestLiveFeedSnapshot` — `rows` plus `limit` and `has_more` overflow metadata
- `CONTEST_LIVE_FEED_LIMIT` — configured row cap (20)

Main entrypoints:
- `build_contest_live_feed_snapshot(session, contest) -> ContestLiveFeedSnapshot` — single SQL join against the latest non-superseded judgment with `final_verdict IS NOT NULL`, fetching `CONTEST_LIVE_FEED_LIMIT + 1` rows to set `has_more`; when the scoreboard is frozen, rows whose `timestamp_seconds` exceed `stop_updating_scoreboard * 60` have their team name (`"—"`) and verdict masked **server-side** before the snapshot is built, so no post-freeze identity or verdict ever reaches the JSON snapshot or the browser

Reuse this module when:
- rendering or refetching the public `/c/{slug}/live` feed (`contest_live_feed.py`)

Do not reimplement:
- the blackout anonymization rule for post-freeze rows
- verdict badge class selection (use `assorted_utils.contest_verdict_badge_class`)

---

## `password_confirm_throttle.py`

Purpose:
- one throttled budget for the seven routes that ask an authenticated actor to
  reconfirm their password (`/profile/password`, contest `start-now` /
  `end-now`, uberadmin contest `remove`, uberadmin contest `export` with
  password hashes, and the two uberadmin lockout unlocks under
  `/uberadmin/lockouts`), so none of them is an unthrottled online password
  oracle

Provides:
- `confirm_password(request, session, *, actor, password, action) -> PasswordConfirmResult`
  — the one call every route makes. Builds the identity (`module="web"`,
  `action="password-confirm"`, identifier `user:{id}` / `uberadmin:{id}`, plus
  the client IP), checks the lockout **before** the hash, then verifies with
  `password_service.password_matches`. A mismatch is counted
  (`record_auth_failure`) and written as an `auth_failure` security event
  (`metadata.action="password_confirm"`, `metadata.route=<action>`); a lockout
  is written as `auth_throttle_lockout` at warning severity; a match resets the
  budget immediately, even if the route's later validation fails
- `PasswordConfirmResult(ok, locked, retry_after_seconds)`
- `render_lockout(request, *, retry_after_seconds, back_url, back_label)` — the
  shared `429` page (`errors/too_many_attempts.html`) with `Retry-After`
- `auth_rate_limit_settings()` — the `AuthRateLimitSettings` builder from
  `NOCA_AUTH_RATE_LIMIT_*` + `JWT_SECRET_KEY`, shared with `/login`
- `PASSWORD_CONFIRM_LIMITER` — the in-memory fallback (`tests/web/conftest.py`
  resets it)

Behavior notes:
- same caps as login (20 per IP, 5 per account, 15-minute window and lockout),
  and **one** bucket across the seven routes, so rotating routes, IPs, or actors
  cannot multiply the allowance
- locked means refused before the password is checked: no protected mutation,
  export, or removal starts, and the correct password does not help until the
  lockout lifts
- an ordinary wrong password keeps each route's existing response; only the
  lockout is rendered by this module
- **`confirm_password` owns the transaction for its own writes**: on a
  mismatch or a lockout it inserts the security-event row on the supplied
  session and **commits** it, so the record survives whatever the route does
  next. Call it before staging any protected change on that session — anything
  pending is committed with the event. The callers all reconfirm first and
  mutate only on `ok=True`; a new caller must keep that order or pass a
  dedicated session. A match writes and commits nothing

---

## `lockout_admin_service.py`

Purpose:
- Web's vocabulary for the administrative lockout reset: which raw identifiers
  Web's throttle buckets hash for one login, which key modules an UberAdmin may
  clear, and which contests an unlock may be scoped to

Provides:
- `WEB_LOCKOUT_MODULES = ("web", "animator")` — an UberAdmin clears the Web
  buckets and the animator's operator-token lockout, which has no admin
  surface of its own; Arena buckets are never touched
- `contest_login_identifier(contest_id, raw) -> str | None` — the raw
  identifier the `web`/`contest-login` bucket hashes: `{contest_id}:{username}`.
  The **single** definition of that shape, called by `web/routes/auth.py` when
  it throttles a contest login and by `resolve_login` when it unlocks one, so
  the producer and the resolver cannot drift. It strips the name *before*
  prefixing — `normalize_identifier` strips and casefolds the whole string, so
  an unstripped `"  Team042 "` would keep its inner spaces and hash to something
  no unlock could rebuild — and returns `None` for a blank name, which would
  otherwise mint an account bucket where today there is none
- `active_contest_choices(session) -> list[ContestChoice]` — the contests an
  operator may pick as an unlock scope, reusing the UberAdmin dashboard's own
  `get_active_contests_grouped` (all three collections flattened, so "active"
  means exactly what the dashboard means, including ended-but-not-deactivated
  contests). Only an active contest can mint a `contest-login` lock, because
  `get_contest_by_slug` refuses an inactive one. Labels carry the login slug
  beside the name, since names are not unique and slugs are
- `resolve_login(session, raw, *, contest_id=None) -> ResolvedLogin` — turns a
  typed login **within one scope** into the hashes to clear. With `contest_id`
  given: only that contest's `{contest_id}:{username}` bucket and that
  contest's matching users' `user:<id>` buckets. The bare-name hash (the
  UberAdmin `login` bucket) and `uberadmin:<id>` are deliberately left alone —
  an UberAdmin is not a contest, and reaching a global bucket from a
  contest-scoped unlock would make "leave the other contests locked" false.
  With `contest_id=None` (*all contests*): the bare name, the UberAdmin's own
  bucket, one scoped identifier per contest carrying the name, and every
  matching `user:<id>`. `ResolvedLogin.summary` states what matched and
  `.scope_label` how the scope reads, both for the audit row
- `ResolvedLogin.contest_labels` — `hash -> contest label` for each
  `contest-login` bucket the resolution built, so the status panel can name the
  contest a lock belongs to. Hashes are one-way, so a lock whose hash is in no
  map stays unlabelled rather than guessed
- `ALL_CONTESTS_SCOPE` — the form value naming the deliberate wide unlock
- `subject_for_ip(ip)`, `subject_for_hashes(hashes)` — Web-scoped
  `LockoutSubject` builders for `shared/services/auth_lockout_admin.py`

Behavior notes:
- the wording and the audited flow live in the shared `auth_lockout_flow.py`,
  so Web and Arena record an unlock identically
- **the scope is chosen, never defaulted.** The route refuses a typed login
  with a blank or unknown scope rather than picking one, because the two
  mistakes are not symmetric: a silent *all contests* default releases every
  contest and flashes exactly like the narrow unlock, while a silent
  single-contest default leaves locks standing the operator believes gone. The
  refusal lives in the route, not in the HTML `required`

---

## `rate_limit_service.py`

Purpose:
- enforce per-team submission rate limits using a PostgreSQL sliding-window count
- enforce the independent per-actor budget for non-scoring solution-test runs
- enforce the per-team write throttles on SOS tasks, print tasks, and clarifications

Two rule shapes, both counting committed rows so a refused, duplicate, or invalid request never
consumes budget:

- **rolling window** — rows created in the last `window_seconds`; refusal carries `next_allowed_at`,
  the moment the oldest in-window row falls out, so the caller can name a time
- **open count** — rows still unfinished (`tasks.finished_at IS NULL`) or unanswered
  (`clarifications.answered_at IS NULL`); refusal carries no time, because only staff action
  releases it

Every maximum treats `0` (or less) as **unlimited** and short-circuits before the lock is taken.

Main entrypoints:
- `acquire_submission_rate_lock(session, team_id)` — acquires a transaction-scoped PostgreSQL advisory lock keyed on `team_id`; no-op on non-PostgreSQL dialects so SQLite test fixtures work without patching
- `check_submission_rate_limit(session, team_id, window_seconds, max_submissions) -> tuple[bool, datetime | None]` — acquires the lock, counts submissions in the rolling window, returns `(True, None)` if within limit or `(False, next_allowed_at)` when the limit is reached
- `check_solution_test_rate_limit(session, actor_key, window_seconds, max_runs) -> tuple[bool, datetime | None]` — the same shape over `solution_test_runs`. `actor_key` is `"user:<id>"` or `"uberadmin:<id>"`, and the advisory lock is namespaced (`hashtext('solution_test:' || actor_key)`) so it neither collides across the two actor id spaces nor serializes against team submissions. A judge's tests never consume a team's allowance.
- `check_sos_task_rate_limit(session, team_id, window_seconds, max_tasks) -> tuple[bool, datetime | None]` — the window over `tasks` scoped to `type = SOS`, so balloon tasks created by the judging path never consume a team's budget. Namespace `sos_task`.
- `check_open_sos_task_limit(session, team_id, max_open) -> tuple[bool, int]` — unfinished SOS tasks the team holds; returns the count so the caller can name it. Shares the `sos_task` namespace with the window check, so both counts are taken under one lock (`pg_advisory_xact_lock` is re-entrant in a transaction).
- `check_print_task_rate_limit(session, team_id, window_seconds, max_tasks) -> tuple[bool, datetime | None]` — the same window scoped to `type = PRINT`. Namespace `print_task`.
- `check_clarification_rate_limit(session, team_id, window_seconds, max_requests) -> tuple[bool, datetime | None]` — the window over `clarifications`, excluding announcements (which are stored with their author as `team_id`). Namespace `clarification`.
- `check_open_clarification_limit(session, team_id, max_open) -> tuple[bool, int]` — unanswered, non-hidden clarifications the team holds. Hidden rows are excluded because hiding is how a judge dismisses a question: such a row is never answered, so counting it would block the team permanently.

The services own the enforcement and translate a refusal into a typed error —
`TaskRateLimitError` / `OpenSosTaskLimitError` (`task_service`) and
`ClarificationRateLimitError` / `TooManyUnansweredClarificationsError`
(`clarification_service`) — which the routes turn into a danger flash and a 303. Two classes per
domain, not one with an optional timestamp: the two refusals produce structurally different copy.

Reuse this module when:
- adding rate limiting to any web submission endpoint
- adding a per-actor cap to any web write endpoint

Do not reimplement:
- the advisory-lock + count pattern (use this service directly)
- the namespaced-lock trick for a second budget over a different table
- the `0 = unlimited` short-circuit

Notes:
- `hashtext` is 32-bit, so a namespaced key can collide with another (or with the legacy
  unnamespaced submission key). The only consequence is two unrelated actors serializing against
  each other, never a wrong decision.
- The lock is held from the check until the caller's transaction ends, which is exactly the
  check-then-INSERT window that must be serialized. Refusal paths must not commit.

---

## `solution_test_service.py`

Purpose:
- create, list, and enqueue non-scoring solution-test runs for JUDGE/ADMIN/UBERADMIN actors

Runs live in `solution_test_runs` / `solution_test_case_results` rather than behind a flag on
`submissions`. A flag would make correctness depend on every present and future consumer
remembering `WHERE is_test = false`, and one missed filter silently corrupts standings.
Separate tables make leakage into standings, balloons, Submissions, reports, feeds, and exports
**structurally impossible** rather than test-enforced.

The run status reuses `JudgmentStatus` (`QUEUED/DISPATCHED/JUDGING/DONE/FAILED`) instead of a
third enum: the status machine mirrors submissions so the autojudge state machine is reused
verbatim. This deliberately couples staff tooling to submission status semantics; revisit only
if the reuse becomes painful.

The judgeability gate is the same shared contract contestant submissions use
(`shared.services.problem_judgeability`), fed by
`problem_service.load_contest_problem_judgeability_facts`, so a staff test run
and a real submission agree on whether a problem is ready.

Main types:
- `SolutionTestRateLimitError(next_allowed_at)` — the actor exceeded their independent budget
- `RUNS_PER_PAGE = 50`

Main entrypoints:
- `actor_key(actor) -> str` — `"user:<id>"` or `"uberadmin:<id>"`; the two are separate id spaces
- `create_solution_test_run(session, actor, contest, *, problem_id, language_id, source_code, source_hash, source_size, rate_limit_window_seconds, rate_limit_max_runs) -> SolutionTestRun` — rate-limits, validates judgeability, snapshots `triggered_by_label`, inserts and flushes. Does **not** commit; the caller owns the transaction
- `get_solution_test_run(session, contest, run_id, *, restrict_to_user_id=None) -> SolutionTestRun | None` — `restrict_to_user_id` scopes a JUDGE to their own runs, so the route can answer 404 rather than 403
- `list_solution_test_runs_paginated(session, contest, *, page, per_page, problem_id=None, restrict_to_user_id=None) -> Pagination[SolutionTestRun]`
- `enqueue_solution_test_job(valkey, run, contest, *, priority)` — pushes a `SolutionTestJob` onto the ordinary contestant queues with the same `priority=contest.is_running` rule

Reuse this module when:
- adding any staff-facing "run this code for real, but do not score it" workflow

Do not reimplement:
- the contest scope (there is no `contest_id` column — join `problems`, as profiling does)
- the judgeability gate (validator available, test cases exist, outputs present)

---

## `submission_service.py`

Purpose:
- list submissions visible to the current actor
- create a submission and its initial queued judgment atomically
- build per-team submission archive ZIPs for finished contests

Main types:
- `DuplicateSubmissionError`
- `SubmissionRateLimitError`
- `SubmissionFilters` — optional Problem, Team, Autojudge verdict, and Final verdict predicates for server-side Submissions filtering

Main entrypoints:
- `list_submissions(session, contest, actor, sort_by="time_desc", *, filters=None) -> list[Submission]` — applies role visibility, optional `SubmissionFilters`, and Time or Problem SQL ordering, with eager-loaded team, team site, judgments, judge confirmations, judge sites, overrides, and reviewer site. TEAM requests ignore verdict/team filters, retaining only the problem filter so hidden outcomes cannot be inferred from row counts.
- `list_submission_teams(session, contest) -> list[User]` — returns teams that have contest submissions for an independently populated Team filter
- `create_submission(session, actor, contest, problem_id, language_id, source_code, source_hash, source_size, *, rate_limit_window_seconds=60, rate_limit_max_submissions=3) -> tuple[Submission, SubmissionJudgment]` — checks the per-team rate limit (raises `SubmissionRateLimitError` if exceeded), refuses the submission with a `ValueError` when the problem cannot be judged, via the shared `shared.services.problem_judgeability` contract decided from the problem's **stored strategy** (a standard problem needs cases that all carry an expected output; an interactive one needs an active `VALID` validator and at least one secret case; the reserved output checker is never judgeable), creates `Submission` plus initial `SubmissionJudgment(status=QUEUED)`, and inserts the explicit WEB audit row
- `write_team_submissions_zip(session, contest, team, *, statement_dir, destination) -> str` — writes a ZIP archive to the caller-owned path and returns its download filename; submissions are organized by problem with statement PDFs/MDs, AC/PE solutions in an `AC/` folder, and other submissions in `Other/`; ZIP assembly runs via `anyio.to_thread.run_sync` for request safety

Reuse this module when:
- implementing submission list pages or partials
- creating a new judged run from uploaded source code
- exporting team submission archives

Do not reimplement:
- duplicate-submission detection
- initial `SubmissionJudgment` creation
- initial WEB audit-row insertion for new submissions
- team submission ZIP layout and naming conventions
- per-team rate-limit enforcement (use `rate_limit_service` or call `create_submission` with the rate-limit params)

Notes:
- service flushes but does not commit
- duplicate protection uses both a pre-flight query and DB-constraint race handling
- `write_team_submissions_zip` uses `judgment_utils.get_active_judgment` to find the effective verdict per submission

---

## `users_per_site_report_service.py`

Builds an A4 PDF render job for contest logistics, grouped by site and role.

Main entrypoint:

- `build_users_per_site_report(session, contest, login_url) -> RenderJobSpec`
  loads contest users and sites and returns a document for the renderer worker.

The document starts with the login URL and reuses
`problem_booklet.content.build_rules_markdown()` for the schedule and ranking
rules, without the booklet's language commands. A separate summary page follows,
with one row per site (including unassigned users), one column per role, and
row, column, and grand totals. Empty sites display zero counts.
Sites are ordered A-Z through
`list_contest_sites()`. Each site, including the unassigned-user section,
groups users by ADMIN, JUDGE, STAFF, TEAM, and USER, then by username.
Tables include username, full name, and location; an empty location displays
"Not assigned". The chief judge is annotated on their own row. HTML-escaped
identity fields remain literal table content. The job includes page numbers
and a platform footer. Each site, including the unassigned-user section, starts
on a new page with a shaded heading. All roster tables fill the page width
with fixed columns: username 25%, full name 50%, and location 25%. Long tables
repeat their headers across pages and keep individual rows together.

---

## `contest_event_service/`

The contest event log (#391) records every unusual change to a contest:
anything outside the normal submit, judge and answer flow. Staff read it in the
**Contest events** report, and #392 reads its public projection. The log is a
record, not the mechanism: each action keeps changing its own data and writes
its event in the same transaction, before its commit.

Purpose:
- the only owner of writing and reading `contest_events`
- the audience-safe public projection of public events

Internal structure:
- `writer.py` — `record_contest_event()`, `PendingContestEvent`, `contest_event_scope()`, `actor_label()`, `contest_has_started()`
- `reader.py` — `list_staff_events()`, `list_public_events()`, `list_contest_events(audience=...)`, `event_problem_ids()`
- `restore.py` — `restore_contest_events()`, the only inserter used by contest backup restore
- `report.py` — staff report rows, per-kind summaries and the `contest_events` PDF job

The vocabulary lives in `shared/contest_events.py` (kinds, visibility, reason
categories, the per-kind visibility policy) and the payload schemas in
`shared/contest_event_payloads.py`.

Main entrypoints:
- `record_contest_event(session, contest, kind, *, actor, public=None, staff=None, reason_category=None, reason=None, problem_id=None, submission_id=None, team_id=None, task_id=None, clarification_id=None, caused_by=None, now=None) -> ContestEvent | None` — adds and flushes one event, never commits. The visibility follows the kind's fixed policy (`KIND_ALLOWED_VISIBILITY`); a settings change is public exactly when its public part records a change. The payload is validated against the kind's Pydantic schemas (`extra="forbid"`, nested and typed). The reason is trimmed and bounded to 1000 characters, and the actor label is snapshotted (`Full Name (username)`, an UberAdmin marked as such, `System` for no actor). Returns `None` before the contest starts, except for `CONTEST_STARTED_EARLY`
- `PendingContestEvent(session, contest, kind, *, actor, **fields)` — async context manager for actions that may change nothing: `ensure()` creates the event on the first item that actually changes (after that item's checks), and `finalize(public=, staff=, problem_id=)` replaces the payload with the final counts by reassignment. While open with an event, the session carries its id, so the judgment audit hook links the transitions this action causes
- `contest_event_scope(session, event)` — the same audit scope for a single event (verdict overrides)
- `list_staff_events(session, contest, *, kinds=None, problem_id=None)` — full rows; only behind a contest-staff role check
- `list_public_events(session, contest, *, kinds=None, problem_id=None) -> list[PublicContestEvent]` — public rows only: kind, contest time, problem letter and title, reason category, the reason only for the judging-fix kinds, the actor label, and the re-validated public payload part. A row whose kind cannot be public, whose public part breaks its schema, or a settings change with an empty public part is dropped and logged
- `list_contest_events(..., audience=...)` — raises `ValueError` for any audience other than `"staff"` or `"public"`

Kinds and writers. Every primary event is written by the action's own service
after the action's own checks pass. Every rejudge is public (owner decision on
#391), without team or free-text reason in the public projection.

| Kind | Visibility | Writer |
| --- | --- | --- |
| `REJUDGE` | public | `judging_service.rejudge_submission` (individual rejudge and recovery of a `FAILED` or held judgment) |
| `REJUDGE_LIMIT_BATCH` | public | `queue_limit_change_batch_rejudges` (one per request that queues something) |
| `REJUDGE_RECOVERY_BATCH` | public | `confirm_recovery_batch` (one per confirmation that recovers something; problem snapshots and ids) |
| `JUDGING_FIX_STARTED`, `JUDGING_FIX_COMPLETED` | public | judging-data fix queue and settlement |
| `REJUDGE_COMPLETED` | public | ordinary rejudge settlement |
| `VERDICT_OVERRIDE` | staff | `override_verdict` |
| `OVERRIDE_SUPERSEDED` | staff | `queue_rejudge_for_loaded_submission`, as a consequence of a rejudge (`caused_by_event_id`) |
| `USER_ADDED`, `USER_UPDATED` | staff | `contest_user_service.create_user` / `update_user` (single and batch rows; `subject` snapshot; email and password only as `"changed"`) |
| `BALLOON_TASK_REMOVED`, `BALLOON_REVOKED`, `BALLOON_TASK_ADJUSTED` | staff | shared balloon reconciliation |
| `CONTEST_STARTED_EARLY` | public | `contest_service.lifecycle_actions.start_contest_now` (contest time 0) |
| `CONTEST_ENDED_EARLY` | public | `contest_admin` end-now route via `lifecycle_events.record_ended_early` (timeouts in the staff part) |
| `CONTEST_SETTINGS_CHANGED` | public or staff | `contest_service.update_contest_metadata` |
| `CHIEF_JUDGE_CHANGED` | staff | `judging_service.set_chief_judge` / `remove_chief_judge` |
| `SCOREBOARD_RELEASED` | public | `lifecycle_actions.release_final_scoreboard` |
| `PROBLEM_SET_RELEASED`, `PROBLEM_SET_WITHDRAWN` | public | `lifecycle_actions.set_problem_set_release` (a withdrawal before the start writes nothing) |
| `LIMITS_CHANGED` | public | `problem_service.limit_changes.apply_limits_tab_change` / `apply_fallback_limit_change` |

Rules:
- **Exactly one event per action.** Batch rejudges write one event per
  request, never one per submission. A user batch import commits per row, so each
  committed row is its own action. Consequence events name their primary through
  `caused_by_event_id` when a rejudge or override caused them. Balloon changes
  caused by ordinary judgments finishing out of order have no parent event. A
  no-op, a batch that queues or recovers nothing, or a request that loses a race
  writes nothing; a rolled-back action leaves no event.
- **Decisions under the row lock.** Contest-level actions re-read the contest
  `FOR NO KEY UPDATE` (`contest_service.locking.lock_contest_for_update`) before
  their guard and diff, and recheck their eligibility there (a user cannot be
  added or edited once the locked row shows the contest over); judging actions
  hold the submission lock (`lock_submission_for_rejudge`, which overrides now take
  too); limit changes hold the problem's save lock and lock the override rows they
  snapshot. Lock order: the contest row before any user row (`remove_user`
  included); a problem's `FOR KEY SHARE` before its submissions
  (`lock_problems_before_submissions`), so a rejudge or override waits for an
  in-flight limit save instead of forming a lock cycle with it. The contest lock is
  `FOR NO KEY UPDATE` rather than `FOR UPDATE` so it does not conflict with the
  foreign-key key share that inserting a site, user or event takes on the contest.
- **Audit links.** The action's explicit rows carry `contest_event_id`: the
  `REJUDGE_REQUESTED` audit row and the `verdict_overrides` row. The `model_hook`
  audits the action causes are stamped through the session scope
  (`web.models.submission_invariants.CONTEST_EVENT_SESSION_KEY`); every other
  transition, including the autojudge's, stays NULL. `request_origin` keeps its
  three values: the event kind carries the cause.
- **Append-only.** There is no update or delete API; contest removal deletes the
  log with the contest.

Not logged (decided in #391):
- the normal flow: submissions, autojudge, human review confirmation,
  clarifications and announcements, tasks and the task reaper
- security and operations that `security_events` covers: team session policy and
  clearing an IP lock; credential emails
- credential changes: the admin credentials-only edit after the end
  (`update_user_credentials`) and the self-service `POST /profile/email` and
  `POST /profile/password`; they change no contest or scoring data
- the self-service display-name change of an admin, user photos and audio,
  animator settings, medals and secrets, and booklet requests
- failure-recovery prepare/cancel, review pages, exports and backups
- actions already blocked after the start (problem and judging-data edits,
  profiling enqueue, languages, user removal), UberAdmin deactivation of a past
  contest, and contest removal
- a profiling run queued before the start that finishes after it
  (`autojudge/db/_profiling.py::set_profiling_done`): its limits are written by the
  autojudge, which cannot use this service; accepted without an event by owner
  decision

Notes:
- the contest timeline export (`contest_timeline_export_service`) deliberately
  does not read the log: it already derives rejudges and overrides from the
  per-submission rows, so the log would list them twice. The report reuses its
  pieces instead: the actor label format, problem letters, and the records time
  format and stylesheet
- nothing in this package imports `web.routes`, so services everywhere can import
  the writer without reopening the `web.dependencies` startup cycle

---

## `contest_timeline_export_service/`

Purpose:
- generates a markdown-formatted contest timeline from persisted contest history
- normalizes submissions, judgments, confirmations, overrides, clarifications, tasks (issued/acquired/concluded), and contest timing boundaries into one wrapped text table
- identifies each submission and judging row by an eight-character submission id prefix, so repeated submissions by one team on one problem stay distinguishable

Internal structure:
- `common.py` — timeline DTOs plus rendering and label helpers
- `submissions.py` — submission and judging event normalization
- `events.py` — clarification, task, and contest-boundary event builders
- `service.py` — contest-scoped data loading and final report assembly

Main entrypoints:
- `build_contest_timeline_report(session, contest) -> tuple[str, str]` — async orchestrator that loads contest-scoped persisted history and produces `(filename, markdown_text)`

Reuse this module when:
- adding new human-readable contest history exports
- sharing the wrapped PrettyTable configuration with future fixed-width reports

Notes:
- task and clarification acquisitions come from the persisted `acquired_at` / `acquired_timestamp_seconds` columns; a row closed administratively by the end-of-contest reaper has them cleared and reports no acquisition, and a re-acquired row reports only the last handler
- uses `assorted_utils.render_prettytable()` with per-column `max_width`, top vertical alignment, and right-aligned time column so wrapped cells remain readable within the 90-character width budget
- includes contest boundary rows for start, scoreboard freeze, answer freeze, and end even when no user-generated events exist at those moments
- problem labels reuse `_label()` from `contest_admin_problem_helpers.py` for consistency with admin UI problem lettering

---

## `problem_booklet/`

Purpose:
- builds the contest problem booklet (#269): an A4 PDF rendered by the renderer
  worker from render jobs Web writes to `NOCA_SPOOL_DIR` (see
  [ARCHITECTURE_RENDERER.md](../../docs/ARCHITECTURE_RENDERER.md))
- the parts, in print order: a cover page, a rules-and-languages page, then every problem
  in label order; an uploaded PDF statement is its own part, inserted as it is

Internal structure:
- `content.py` — shares `build_rules_markdown(contest)` with the users-per-site
  PDF report and defines the render jobs: `build_cover_spec(contest)` (contest name, start date
  and time in the contest timezone, URL, and a "Powered by" credit with the brand name and web
  version) and `build_rules_spec(contest, languages)` (schedule with the dashboard's coloured
  phase timeline drawn as SVG geometry, ranking, penalty, printing, and each allowed
  language's neutral compile and run commands), always in English
- `problems.py` — `problem_parts(...)`: one `problem` render job per problem (header,
  figure, Markdown statement as authored, per-language limits when `show_limits` is set,
  and the public samples, or the visible sample interactions of an interactive problem; an
  output-checker sample prints its public sample output, while an empty reference still prints one);
  for a PDF statement, the PDF itself and then a render job with the rest of the problem.
  Figure normalization uses `shared.services.render_problem_image`, also used by Arena printing.
  Loads only test cases, sample interactions, and language limits, because the status
  partial recomputes the parts on every poll
- `parts.py` — `BookletPart`: exactly one of a `RenderJobSpec` or an uploaded `pdf_path`
- `pdf_pages.py` — `fit_to_a4(page)` and `append_a4(writer, pdf)`: pages that aren't
  portrait A4 are scaled to fit, centred, onto a blank A4 page;
  `stamp_page_numbers(writer, *, first_page)`: numbers every page from the one after the
  cover, bottom right, through `shared.services.pdf_footer.stamp_footer`, uploaded
  statement pages included. Numbering happens at merge time because only the
  merged booklet knows each page's final position
- `service.py` — `booklet_parts`, `booklet_status`, `request_booklet`, and `write_booklet`

Main entrypoints:
- `booklet_parts(session, contest) -> list[BookletPart]` — the parts in print order,
  recomputed from the database on every call
- `request_booklet(runtime, spool, parts, *, job_ttl_seconds) -> BookletStatus` —
  materializes every part and enqueues the uncached ones; raises
  `RenderQueueUnavailableError` when Valkey is down
- `booklet_status(runtime, spool, parts) -> BookletStatus` — read-only; a part is
  `ready`, `pending`, `failed`, or `stalled`; an uploaded PDF is `ready` while its file
  exists
- `write_booklet(spool, parts, destination, *, title)` — concatenates the parts with
  pypdf, fitting uploaded pages to A4; raises `BookletAssemblyError` when a rendered part
  left the cache or an uploaded PDF is missing or unreadable

Reuse this module when:
- adding more booklet parts (a table of contents, clarification answers): each is one more
  `BookletPart`

Notes:
- no state is stored: each part's content hash says where its PDF is or will be, so a
  contest change produces new hashes and shows as not generated
- the rules page draws every value from `contest_service.presentation.build_contest_rules_summary`,
  the view model behind the dashboard's `contest/_rules_summary.html`, and repeats that
  banner's labels and ranking keys, so the printed rules can't drift from the screen
- the ranking section of `build_rules_markdown()` prints as one keep-together block
  (`noca-print-keep-together`), so a long schedule, such as one that crosses midnight
  and prints dates on every time, moves the whole section to the next page instead of
  leaving its last bullet alone there; the users-per-site report shares this layout
- language commands go through `shared.services.language_command_display`, which strips
  sandbox paths and `sh -c` housekeeping
- administrator-entered text (language names and versions) is escaped for Markdown and
  KaTeX before it enters a job

---

## Judging-data fixes

The judging editor holds the contest row and then the problem write lock.
Submission creation takes a compatible read lock on the problem, so the
acknowledged count includes every committed submission the fix supersedes.
`problem_fix.queue_problem_fix` links each replacement to the start event,
including judgments still owned by a worker. The transaction clears old
attempt claims, retains the historical rows and records superseded overrides.
After commit, replacement jobs go on the normal queue. The fix bypasses the
per-problem rejudge cooldown so staff can correct another defect in the same
problem immediately. Each correction revalidates the current generation.

`fix_completion.settle_problem_fixes` checks the current descendants of the
original membership. It settles a failure without a verdict, and keeps an
operational hold or a pending human confirmation open. It writes a completion
linked to the start and removes pending rows under the problem lock. The shared
balloon reconciler then checks the final solves against the delivery queue.
Never-acquired deliveries can be deleted. Previously acquired or delivered
balloons get a typed retrieval when they need to be collected.
The Web lifespan reconciler resumes this work after a restart. The
`active_judging_fix_generations` query exposes pending generations to #392.

## `contest_backup_service/`

This package creates and restores bounded historical-replay archives.

Purpose:

- exports the historical replay dataset (problems, users, submissions, judgment
  history, clarifications, staff tasks, sites, and optional media/password hashes)
  into one portable ZIP and restores it under a new name and slug
- restores verdicts, timings, and timestamps verbatim without re-judging

Internal structure:

- `models.py` — format constants, size ceilings, DTOs, `ContestBackupError`, and
  the shared `remap_optional` id helper
- `serialization.py` — column-driven row-to-JSON and insert conversion
- `export_payload.py` — queries the replay dataset and renders the JSON members
- `export.py` — writes metadata first, then appends and releases one problem
  package at a time; only finished or inactive contests are accepted
- `validation.py` — bounded member reads, strict manifest/row-list parsing, safe
  names, size ceilings, slug validation, and fail-closed language checks
- `row_validation.py` — generic table-driven row/identifier validation primitives
- `integrity.py` — composes the primitives into contest-scope, foreign-key, and
  manifest-to-payload checks across the whole archive graph before restore
- `validator_validation.py` — checks a problem's custom-validator row against the
  problem: its `validator_type` copy (optional below `OUTPUT_CHECKER_VERSION`)
  must name the problem's strategy
- `checker_attempt_validation.py` — checks a judgment entry's
  `output_checker_attempts` against every constraint of the attempt table, and a
  test result's verdict against its `internal_failure` flag; both are optional below
  `OUTPUT_CHECKER_VERSION` and restored whenever present (#381, #8)
- `restore.py` — coordinates the one-transaction Core restore and rollback cleanup
- `restore_problems.py` — restores problem rows and lazily reads their files.
  It restores the active validator revision and derives `validator_type` from the
  restored problem, so older archives without that column restore too
- `restore_history.py` — restores submissions, judgments, clarifications, and tasks,
  recording the clarification and task id maps and remapping `contest_event_id`
  on audit and override rows
- `event_validation.py` — validates `contest_events.json` and the event links of
  audit and override rows (#391): kind, allowed visibility, payload schema, actor
  exclusivity, contest scope, in-archive references, one level of causes, and link
  scope (same submission, or the batch's problem). The member and the
  `contest_event_id` column are optional below `CONTEST_EVENTS_VERSION` (10,
  pending) and required from it; while `FORMAT_VERSION` is 9 the exporter keeps
  the released shape (no member, link stripped). Restore order: submissions →
  clarifications → tasks → events (`contest_event_service.restore`) → judgments.
  An event's problem and team must agree with its submission, and only a
  `model_hook` audit row may link to a `VERDICT_OVERRIDE` event.
  `validate_backup_integrity` returns the validated, normalized event rows, and
  restore writes those, never the raw archive values. The exporter reads every
  metadata member from one `REPEATABLE READ` snapshot (a separate connection), so
  a rejudge committed during an export cannot leave a dangling event link
- `export_payload.py` includes the worker's `test_data_generation` in
  judgment rows from `JUDGMENT_PROVENANCE_VERSION` (10, pending).
  `restore_history.py` uses the archived problem generation for completed
  judgments in older backups that omit the field.
- `importing.py` — coordinates validation and restoration, and normalizes a
  pre-NOT-NULL backup's `null` `output_limit_in_bytes` to 65536 **before**
  integrity validation, which would otherwise reject the whole archive

Main entrypoints:

- `build_contest_backup(...)` — writes a temporary archive off the event loop at
  `FORMAT_VERSION` 6, carrying each user's `allow_concurrent_login`,
  `session_epoch`, `locked_ip` and `locked_at`, each problem's `validator_type`,
  `artifact_generation`, `public_export_generation`, and optional `editorial`,
  plus each clarification's `is_announcement`, in the payload rows and
  embedding version-6 problem packages. It builds those packages with
  `require_importable=False`, so a
  contest holding an interactive problem whose validator source was removed stays
  backupable; restore never parses the embedded `problem.json`, and the validator
  row is preserved verbatim in `problems.json`
- `import_contest_backup(...) -> ContestImportResult` — validates, then restores
  **version 6 only**, refusing anything else with a message naming the supported
  version. Every column the live table has is mandatory in a v6 row, so both the
  integrity checker and the restorer read stored values rather than deriving
  them: `validator_type` is read straight from the row (and decides whether an
  `out/NNN.out` payload member is required), and so is
  `clarifications.is_announcement`. Versions 1 to 5 have been retired — 1 to 4
  with the v5 bump, and 5 with the v6 one. Each of 1 to 4 needed its own
  optional-column set plus an inference rule, and every such rule was a place the
  checker and the restorer could disagree — admitting an archive that validates
  as one kind of row and restores as another. Row validation compares an archived
  row against the *live* table, which is why every column added to `users`,
  `problems` or `clarifications` forces a bump rather than being optional.
  The four session-binding columns are restored by kind, not as a block:
  `allow_concurrent_login` is contest policy and is restored as archived, while
  `session_epoch`, `locked_ip` and `locked_at` describe sessions of the contest
  that was archived and are reset, so a restored contest cannot bind a team to
  the address of a machine that went home with the backup

Reuse this module when:

- adding archival/replay export-import flows for whole contests
- changing the format; bump `FORMAT_VERSION` and update the format document

Notes:

- password hashes and user media are optional; hash export additionally requires
  password reconfirmation, and each sensitive opt-in (hashes or media) writes its
  own admin-action audit event after archive creation
- restored custom validators contain data only and aren't compiled
- unknown language identifiers reject the whole import
- the HTTP upload has a compressed-size ceiling; expanded payloads are read one
  member at a time and remain subject to per-member and total ceilings
- profiling runs and problem-limit change batches are operational history and are
  explicitly outside the historical replay format

See the [contest backup format](../../docs/CONTEST_BACKUP_FORMAT.md) for the
archive layout and fidelity notes.

---

## `problem_set_service.py`

Purpose:
- build the public post-contest problem-set archive: one ZIP bundling every
  problem of a contest as its full version-6 package (statement, all test
  cases — including secret ones, validator source, and `editorial.md` when
  set) plus a top-level `index.json` manifest, for anonymous download once the
  contest is over and its scoreboard has been released

Main entrypoints:
- `build_problem_set_archive(session, contest, dest_path, *, testcase_dir, statement_dir)` — writes the archive off the event loop; each embedded package is produced by `problem_service.build_problem_export(profile="full", require_importable=False)` and spliced under `problems/{ordinal:03d}-{label}/` via the shared `shared.services.problem_package.merge.append_package_folder`, so peak disk usage is the outer archive plus one problem package. Embedded packages are a convenience artifact, not a restore source of record: `require_importable=False` means an incomplete one (e.g. an interactive problem whose validator source was removed) exports fine but is **not** re-importable
- `problem_set_filename(contest) -> str` — slug-derived download filename (`problem-set-<slug>.zip`)

Reuse this module when:
- exposing contest problem materials to the public after a contest ends
- adding another multi-problem archive export (the merge helper is shared with `contest_backup_service`)

Do not reimplement:
- the ordinal-to-label bijection beyond the local `_problem_label` (the routes-layer `_label` cannot be imported without a service → routes cycle)
- per-problem package assembly — always go through `build_problem_export`

Notes:
- the release gate (`contest.is_past and contest.release_problem_set_after_end`) lives in the route (`web/routes/problem_set.py`), not here — callers are responsible for checking it first. The flag is independent of `release_scoreboard_after_end`, which still gates the scoreboard and the team submissions download; `is_past` is not optional and keeps the materials private while the contest runs
- a problem whose stored statement file is missing aborts the whole build with `PackageError` (the route answers 409) rather than serving a silently incomplete archive
- `index.json` is a small manifest (`format_version` 1, `kind: "problem_set"`, contest slug/name, and per-problem `label`/`title`/`dir`) so consumers can list contents without opening every embedded package

---

## `problem_set_cache.py`

Purpose:
- keep the anonymous `GET /problem-set/{slug}.zip` endpoint from exhausting the database pool and disk under a burst: when `NOCA_WEB_PUBLIC_PROBLEM_PACK_PATH` is configured, each contest's archive is built once and reused

Main entrypoints:
- `ensure_cached_archive(cache_dir, contest, build) -> Path` — returns a digest-verified cached archive, building it via the async `build` callable when missing or corrupted; concurrent builds for the same contest are serialized by a per-slug `anyio.Lock` with a double-checked cache test inside the lock
- `cached_archive_path(cache_dir, contest) -> Path` — the deterministic per-contest location (`problem-set-<slug>.zip`)
- `discard_cached_archive(cache_dir, contest) -> None` — drops the cached archive and its sidecar so the next download rebuilds; called when an admin withdraws a problem-set release. Removing nothing is a normal outcome (the contest may never have been downloaded), so a missing file is not an error

Do not reimplement:
- the integrity contract: a `<name>.sha256` sidecar must match the file on disk, and publishing is atomic (temp sibling + `os.replace`), so no reader ever observes a half-written archive

Notes:
- there is no invalidation bookkeeping: the route re-checks the release gate per request, so un-releasing a contest stops serving immediately **on every replica**, since the gate is a database read rather than cached state; force a rebuild by deleting the cached file
- what is not cluster-wide is `discard_cached_archive`: it removes the archive the handling replica can see, so a deployment whose replicas do not share the cache directory keeps its other copies until each rebuilds. That is a wasted rebuild, never a disclosure — no replica serves a cached file without passing the gate first
- the cache directory is created at Web startup when configured; a relative or non-directory path is rejected by config validation
- when the setting is unset the route rebuilds on every download (development mode)

---

## `problem_export_cache.py`

Moved to `shared/services/problem_export_cache.py` (#204): Arena caches its public export and
sample-case ZIP with the same module. See [SHARED_SERVICES.md](../../docs/SHARED_SERVICES.md).

---

## `problem_export_rate_limit.py`

Purpose:
- give the per-problem export a much tighter budget than the router-wide `web:user-read` ceiling it sits under. That ceiling is deliberately loose (300 requests a minute) because it guards polled partials whose per-call cost is bounded; a problem package build is not, and 300 of them a minute per team bounds nothing

Main entrypoints:
- `web_problem_export_rate_limit` — the `Depends`-ready per-actor limiter, attached to the `/export` route only
- `problem_export_policy() -> RateLimitPolicy` — rebuilt from settings per request, so a knob change (and a test's monkeypatch) takes effect without rebuilding the dependency
- `PROBLEM_EXPORT_BUCKET` / `PROBLEM_EXPORT_DETAIL` / `PROBLEM_EXPORT_LIMITER`

Do not reimplement:
- build it with `shared.services.request_rate_limit.make_user_rate_limit_dependency`, exactly as `user_read_rate_limit.py` does, and share that module's `web_actor_key` so both budgets count the same identity

Notes:
- keyed per actor, not per client IP: the route is authenticated and a whole venue legitimately shares one address, so counting by address would refuse a room full of contestants for one team's behaviour
- charged before the cache is consulted, so a caller can neither widen the budget by arranging for hits nor be spared by arranging for misses
- no trusted-network bypass: an exemption keyed on an address could only ever lift a per-actor budget for callers with no valid session
- register `PROBLEM_EXPORT_LIMITER` in `tests/web/conftest.py`'s reset fixture — the Web test apps carry no Valkey runtime, so the limiter runs on its process-local fallback and state would leak across tests

---

## `export_rate_limit.py`

Purpose:
- put a per-actor budget on every Web route that builds something per request and grows with the contest, and had no cap but the actor's patience before #157: the contest-admin downloads, the Stats page, the team's own-submissions ZIP, and the UberAdmin security-events CSV

Main entrypoints:
- `web_admin_export_rate_limit` — bucket `web:admin-export`, on `GET /c/{slug}/admin/problems/{id}/export`, `/export-events`, `/users-per-site-report`, `/users/export.json`, `POST /booklet`, and `GET /booklet.pdf`
- `web_contest_report_rate_limit` — bucket `web:contest-report`, on `GET /c/{slug}/stats/`; looser, because staff refresh and re-scope it by site during a contest
- `web_team_download_rate_limit` — bucket `web:team-download`, on `GET /c/{slug}/submissions/download-all`, the one route here a team reaches
- `web_uberadmin_export_rate_limit` — bucket `web:uberadmin-export`, on `GET /uberadmin/security-events.csv`
- one `*_policy()` per budget, rebuilt from `NOCA_WEB_{ADMIN_EXPORT,CONTEST_REPORT,TEAM_DOWNLOAD,UBERADMIN_EXPORT}_RATE_LIMIT_*` per request, and one module-level `*_LIMITER` fallback each

Do not reimplement:
- the four are `make_user_rate_limit_dependency` instances keyed through `user_read_rate_limit.web_actor_key`, exactly like the problem-export budget; a fifth surface is one more policy and one more dependency here, not a new module

Notes:
- **one bucket per surface**, deliberately: the surfaces have different callers and different honest usage, and a shared allowance would let ordinary report navigation spend the budget of an unrelated administrative download (the #157 review's point 2)
- the key is `{audience}:{contest_id}:{login}` for a contest actor and `{audience}:{login}` for an UberAdmin — `web_actor_key` was widened for this change and every Web per-actor budget now shares the wider key. A contest login is unique only per contest and an UberAdmin `admin` is not the contest user `admin`, so the bare subject would have let three people spend one budget
- charged on every request, including one the route's own role check then refuses (`download-all` on a running contest answers `403` and still spends one); route-level `dependencies=` run before the handler's own parameter dependencies, so the count happens ahead of any query
- these budgets bound *frequency*, not one request's cost; `download-all` and the Animeitor export write to owned temporary paths and stream them through `OwnedTemporaryFileResponse`, which removes the file after success, send failure, or cancellation
- register the four `*_LIMITER`s in `tests/web/conftest.py`'s reset fixture, as the other fallbacks are

---

## `task_service/`

Purpose:
- full lifecycle management for contest tasks: creation, listing, acquisition, release, finish, and duplicate-print protection

Internal structure:
- `errors.py` — service exception types
- `views.py` — `TaskView` plus lock-merging helpers
- `queries.py` — contest-scoped reads and role-filtered listing
- `lifecycle.py` — creation, acquisition, release, and finish flows
- `permissions.py` — who may view, handle, and force-release tasks

Main types:
- `TaskError`
- `ContestNotRunningError`
- `ForbiddenTaskActionError`
- `TaskAlreadyAcquiredError`
- `TaskLockUnavailableError`
- `TaskAlreadyFinishedError`
- `TaskNotAcquiredByActorError`
- `DuplicatePrintTaskError`
- `PrintRequestsDisabledError`
- `TaskRateLimitError` — per-window SOS or PRINT budget exhausted; carries `next_allowed_at`
- `OpenSosTaskLimitError` — the team already holds the maximum unfinished SOS tasks; carries `open_count` and `limit`
- `TaskView`

Main entrypoints:
- `create_sos_task(session, contest, actor, *, rate_limit_window_seconds, rate_limit_max_tasks, max_open_tasks) -> Task` — enforces the open-SOS cap first (waiting does not release it) and then the rolling window, both after the TEAM role gate, so staff, judges, and admins never reach them
- `create_print_task(session, contest, actor, *, problem_id, source_code, rate_limit_window_seconds, rate_limit_max_tasks) -> Task` — requires `contest.allow_print_requests=True`, validates source code size against `contest.max_problem_file_size_bytes`, deduplicates by source hash, and only then applies the rolling window, so the duplicate warning is never masked by the throttle
- `create_balloon_task(session, *, problem_id, team_id) -> Task` — system-level call with no actor or contest-running requirement
- `get_task(session, contest, task_id) -> Task | None` — includes SOS tasks (NULL `problem_id`) via LEFT JOIN through team user
- `get_task_with_details(session, contest, task_id) -> Task | None` — applies the same contest scoping while eagerly loading the team, site, problem, and finished-task staff relationships required by source printouts
- `list_tasks(session, contest, actor, lock_client) -> tuple[list[TaskView], bool]` — merges PostgreSQL rows with Valkey lock state; bool indicates whether lock coordination is available for the UI
- `acquire_task(session, contest, actor, task, lock_client) -> Task` — STAFF, ADMIN, or the contest chief judge; acquires a Valkey TTL lock keyed by contest and task id
- `release_task(session, contest, actor, task, lock_client) -> Task` — STAFF and the chief judge may release own lock; ADMIN/UBERADMIN may force-release any lock through Valkey
- `finish_task(session, contest, actor, task, lock_client) -> Task` — STAFF, ADMIN, or the chief judge; enforces the Valkey lock when available; PostgreSQL remains authoritative for finished state and finisher identity
- `can_view_tasks(actor, contest) -> bool` / `can_handle_tasks(actor, contest) -> bool` / `can_force_release_tasks(actor) -> bool` / `is_chief_judge(actor, contest) -> bool` — the single source of truth the routes and templates share (`is_chief_judge` comes from `chief_judge_permissions.py`); uberadmins may force-release but never handle a task, since `tasks.staff_id` is a foreign key into `users`

For retrieval tasks, `list_tasks` reads `TaskView.is_first_balloon` from the
delivery referenced by `tasks.retrieval_delivery_id`. The task list and modal
explicitly name the star or regular balloon, including in finished history. The
task reaper automatically closes open retrievals when the contest ends.
Format 10 archives preserve delivery references and balloon acquisition history.

`list_tasks` includes revoked deliveries in staff and admin views. Acquiring a
balloon delivery records its handler in `tasks.staff_id`, and an explicit
release clears that assignment on unfinished deliveries. Active task views
still use the live Valkey lock for assignment. The assigned handler can
record an already-delivered balloon after revocation, even after the lock
expires or the contest ends. The delivery stays revoked and the separate
retrieval task keeps its own state. Older acquisitions require a surviving
lock if the delivery has no stored handler.

Reuse this module when:
- building any staff/team/admin task workflow
- creating SOS, print, or balloon tasks

Do not reimplement:
- task acquisition concurrency guard
- duplicate print-task detection
- Valkey lock merging for unfinished tasks
- role-scoped task listing behavior

Notes:
- services flush, never commit
- active task locks live only in Valkey; PostgreSQL stores queue/finished state plus the staff member who completed the task

---

## `task_reaper.py`

Purpose:
- auto-finish unfinished tasks for contests that have already ended

Main entrypoints:
- `release_expired_tasks(session) -> int` — no-op compatibility helper; active task expiration is handled by Valkey TTL
- `conclude_finished_contest_tasks(session, now=None) -> int` — marks unfinished tasks as finished for past contests, assigning the contest owner as the finishing actor and setting `tasks.auto_concluded = true` so the close is not mistaken for the owner handling the task; uses `time_utils.normalize_now_for_reference`
- `run_task_reaper(session_factory, poll_interval_seconds, stop_event, logger) -> None` — delegates to `reaper_runner.run_reaper_loop`; each cycle runs the no-op compatibility hook plus post-contest conclusion

Reuse this module when:
- wiring post-contest task conclusion into app startup

Do not reimplement:
- post-contest task conclusion logic
- periodic loop and shutdown handling

Notes:
- active task locks now live only in Valkey; this module keeps only the post-contest task conclusion behavior
- FastAPI startup in `web.main` enables this loop only when `NOCA_WEB_ENABLE_TASK_REAPER=true`
- contests without an `owner_user_id` are skipped during post-contest conclusion

---

## `contest_report_service/`

Purpose:
- pure aggregation service for contest report analytics; produces a single `ContestReport` dataclass from a list of submissions and a contest; contains no I/O

Internal structure:
- `models.py` — report DTOs used by templates
- `computation.py` — pure aggregation and table-building logic
- `tables.py` — cross-table and per-problem solve-metric builders consumed by `computation.py`

Contests without problems return an empty report with zero submission and solve
totals. The most-solved highlight has an empty problem list and zero solved teams;
the least-solved highlight is `None`. This lets the Stats page display its existing
empty-report message instead of failing during aggregation.

Main types:
- `ProblemInfo` — lightweight problem descriptor (label, title, color)
- `LanguageInfo` — lightweight language descriptor (id, name, icon)
- `CellValue` — count + percentage cell for cross-tables
- `SolveMetrics` — per-problem submission/solve-time metrics: `avg_submissions`/`median_submissions` (mean/median of per-team submission count, over distinct attempting teams); `median_time_solved`, `avg_time_solved`, `first_solved_minutes`, `first_solver_name`, `dirt_ratio` (all `None` until the problem has a solve) computed from each solving team's *first* accepted submission only. `dirt_ratio` is the ICPC resolver "dirt" metric -- pooled wrong-submission count from solving teams (attempts before each one's solve) divided by that count plus the solver count, *not* an average of each team's own ratio
- `ProblemSummaryRow` — row for problem summary (runs, AC count/%, AC+PE count/%, `solve_metrics`)
- `DistributionRow` — row for distribution tables (problem, count, %). `ContestReport.submissions_distribution` counts accepted-or-not *submissions*; `ContestReport.accepted_distribution` deliberately counts distinct *solving teams* instead (the same population as `Highlights.most_solved`/`least_solved` and `SolveMetrics.dirt_ratio`), not accepted submissions -- a team that submits an accepted verdict twice to the same problem is one solve, not two
- `TeamRow` — row for team x problem table (team display, totals, per-problem cells)
- `TimeWindow` — one bar in time-distribution charts (label, all_count, accepted_count)
- `ProblemRaceSeries` — one line in the Problem Race chart: `solved_minutes` is every solving team's first-accepted-submission minute for that problem, sorted ascending (one entry per solve, empty when unsolved); the client derives the cumulative step curve by counting entries rather than the server pre-computing one
- `ProblemHighlight` — most/least-solved problem card data; `problems` lists every problem tied for the extreme solved-team count (usually one, all of them on a tie) rather than picking an arbitrary winner; `pct_of_teams` is out of every *active* team (at least one submission, judged or not), not the full enrolled roster -- a team that never showed up must not deflate a problem's acceptance rate
- `LanguageHighlight` — most-used-language card data (language, submission count, % of all judged submissions)
- `ActiveTeamsHighlight` — how many enrolled teams actually showed up: `active` (at least one submission, judged or not), `enrolled` (full contest roster), `pct` -- the one Highlights figure that measures participation rather than performance
- `Highlights` — the five top-of-page KPI cards: `most_solved`, `least_solved` (by distinct solving-team count), `most_used_language` (`None` only if the contest has no configured languages), `global_acceptance_pct`, `active_teams`
- `FiveNumberSummary` — Min/Q1/Median/Q3/Max plus Mean for an integer distribution, from `statistics.quantiles(..., n=4)` (stdlib's default "exclusive" method)
- `SolvedCountBucket` — one bar in the Performance section's "Active Teams by Problems Solved" histogram (`solved`, `team_count`)
- `PerformanceSummary` — the Performance section's contest-wide distributions across every *active* team, including teams with 0 solves (0 penalty too): `active_team_count`; `solved_summary`/`penalty_summary` (`FiveNumberSummary | None`, `None` below two active teams since `statistics.quantiles` needs at least two points); `solved_histogram`; `top_10pct_solved` (ceiling of the solved-count distribution's own 90th percentile, clamped to the observed maximum since the stdlib's exclusive-method percentile can otherwise extrapolate past it on a small sample -- not a full ICPC-rank threshold, which would pull in penalty-time tie-breaking from outside this distribution). `penalty_summary` uses the real ICPC penalty formula (solve-minute plus penalizing-verdict attempts × the contest's WA penalty, respecting `accept_pe`/`ce_adds_penalty`), computed separately from `SolveMetrics.dirt_ratio`'s broader "any non-accepted submission is wrong" predicate -- the two metrics answer different questions and must not share one wrongness definition
- `ContestReport` — all aggregated data: highlights, problem summary, distributions, cross-tables (problem×verdict, problem×language, language×verdict), team×problem, time windows, time window minutes (`time_window_minutes`), problem race, performance

Main entrypoints:
- `compute_time_window_minutes(duration_minutes) -> int` — pure bucket-width sizing for the Submissions by Time chart; 10 minutes for contests up to 5h (<= 300 minutes); for longer contests, the smallest multiple of 10 minutes that keeps nominal buckets <= 30 (`ceil(duration_minutes / 300) * 10`)
- `compute_contest_report(contest, submissions, problems, languages, enrolled_teams) -> ContestReport` — `submissions` is `list[ContestReportSubmissionRow]` and `problems` is `list[ContestReportProblemRow]`, both from `contest_report_query_service`, not ORM rows; filters submissions to DONE judgments with non-null final_verdict; sorts them chronologically (`shared.services.scoreboard_projection.submission_sort_key`) since `SolveMetrics` needs each team's attempt order; aggregates all data in a single pass; respects `contest.accept_pe` for accepted predicate. Sizing for the Submissions by Time chart derives `window_minutes = compute_time_window_minutes(contest.duration_minutes)`; runs at the exact contest duration endpoint (`timestamp_seconds == contest.duration_minutes * 60`) are clamped into the final nominal bucket, while late runs past duration add extra windows without being dropped. `problem_infos` (and therefore every table's problem set) is built from `problems` directly, *not* derived from which problems appear in `submissions` -- a problem with zero judged submissions in the current scope (e.g. a site whose teams never touched it) still appears, with every count defaulting to zero, instead of silently vanishing; the distinct `team_id`s across the full (unfiltered) `submissions` list -- teams with at least one submission, judged or not -- become `Highlights.most_solved`/`least_solved`'s percentage denominator, `Highlights.active_teams.active`, and `PerformanceSummary`'s population; `enrolled_teams` (every TEAM-role user enrolled, from `contest_user_service.count_contest_teams`) is used only by `Highlights.active_teams`

Constants:
- `ALL_VERDICTS` — ordered list of all `Verdict` values used as cross-table columns

---

## `contest_report_pdf_service.py`

`build_contest_report_spec(contest, context, *, brand_name)` snapshots the
same report and chart aggregates as the HTML page, including its validated
site scope. The PDF header always identifies the scope as **Site: All sites**
or **Site: <selected site name>**. The explicit site label is part of the job
data, so cached PDFs without that label are regenerated. The report-specific
`fields.layout_version` is `2`, invalidating older chart layouts without
changing the shared render-template version used by other PDF types.
The job contains plain data and embedded balloons rendered by the
shared SVG utility. The renderer uses the shared report partials and chart
builders to produce A4 landscape pages in light theme, with a page break before
each section, intact charts, a platform footer, and page numbers. Large tables
continue across pages with repeated headers and intact rows.

The `/stats/pdf` route releases its database transaction before calling
`shared.services.render_pdf.ensure_render_pdf`. The helper reuses cached PDFs,
checks renderer live markers before creating a job on a cache miss,
deduplicates pending jobs, and caps the HTTP wait at 30 seconds without removing
the queue marker on timeout. Confirmed absence and unknown presence both
refuse generation before spool/queue writes; unknown presence reports a
generic infrastructure error. The one-second lookup cap is inside that
30-second budget. A later request can retrieve the completed result.
Changes to report content, site scope, or chart markers change the render hash.
The page uses **Generate PDF** to open the result in a new tab.

---

## `contest_records_pdf_service.py`

`build_contest_records_spec(session, contest, kind, *, brand_name, base_url="")` snapshots
complete administrative records as a `contest_records` renderer job. The
supported kinds are `clarifications` and `submissions`. Both cover all sites,
ignore operational page filters, order records chronologically with stable
tie breakers, and produce an explicit empty report when no records exist.

Clarifications include questions, answers, announcements, actor identities,
problem references, contest-relative times in HH:MM:SS with truncated minutes
on the next line (including answer times), and visibility
flags. Private, hidden, and unanswered records remain included. Text is escaped
and printed verbatim, with multiline questions and answers flowing across A4
portrait pages.

Submissions include only TEAM-role authors belonging to the selected contest
and problems in that contest. The query loads metadata and judging decisions
without loading source code. `get_active_judgment` selects the current attempt;
human confirmations and the latest chief override come from that attempt only.
The final column uses the persisted final verdict. Missing decisions read
**Pending**; human stages in AutoJudge-only contests and unused chief decisions
read **N/A**. A4 landscape tables repeat their headers on each page.
Submission times also use HH:MM:SS over truncated minutes. The submissions table shows
only problem letters, with a final ordered legend of every contest problem.
Language name and version are separated by ` - `, with `N/A` when the version
is unavailable. Submission IDs show their first eight characters with an ellipsis
and link to absolute review URLs using the configured Web base or request base.
The complete UUID remains in each link target and title. Verdict columns are
compact; Language and Team receive 22% and 24% of the submissions table width. Human
authors appear in a separate decisions table before the problem legend, with
Run ID, stage, verdict, and author. The run table keeps the verdicts only.

The admin export routes authorize before querying and release their database
transactions before calling the shared bounded PDF waiter. They reuse the
content-addressed cache and return private inline PDFs. A cache miss checks
renderer presence before creating/enqueuing work, with a one-second lookup
cap inside the existing request budget. Absent or unknown presence refuses
generation using the existing PDF 503 response; cached PDFs need no worker.
The timestamp printed on the document is its actual rendering time in UTC,
so identical record snapshots can reuse a cached PDF without changing hashes on every request.
The reports include the platform footer and page numbers.

---

## `contest_report_cache.py`

Purpose:
- cache the viewer-independent report and static chart DTO in Valkey for 600 seconds, scoped by contest, effective site, payload version, and the contest's current report generation

Main entrypoints:
- `get_contest_report_page_data(session, contest, *, site_id, enrolled_teams, valkey)` — returns a shared Valkey hit, coalesces same-process misses through `SingleFlightCache`, or computes from PostgreSQL when the cache is missing, malformed, or unavailable
- `ContestReportPageData` — the JSON-compatible report mapping and static chart mapping; request actor/template data and the running contest's elapsed-minute marker remain route-owned

Invalidation:
- `shared.services.contest_report_cache.invalidate_contest_report_cache` rotates one generation token after report-relevant commits; data written by a racing old computation stays unreachable under its former generation and expires naturally
- submission/verdict paths share `invalidate_contest_result_caches` with the scoreboard; problem, roster/site, profile-name, and contest-metadata writes rotate the shared result generation
- the 600-second TTL is the maximum stale interval after a missed invalidation, not the normal refresh interval

---

## `contest_report_query_service.py`

Purpose:
- the one I/O boundary feeding `contest_report_service`'s pure aggregation; a lean, report-only submission query, deliberately separate from `submission_service.list_submissions` (built for the Submissions page, which needs full ORM `Submission` rows: `source_code`, judgment confirmations, verdict overrides). At a few thousand submissions the difference is noise; a busy contest clearing five figures of submissions makes loading every source file into memory just to discard it real, avoidable I/O and RAM. This module selects only the columns the report aggregates.

Main types:
- `ContestReportSubmissionRow` — one submission's report-relevant columns, flattened (problem ordinal/title/color, team username/fullname/site name, language id, timestamps) with its judgment already resolved to `judgment_status`/`final_verdict`. Structurally compatible with `shared.services.scoreboard_projection.SubmissionInput` (`id`, `team_id`, `problem_id`, `timestamp_seconds`, `created_at`), so `submission_sort_key` accepts it directly without a protocol cast.

Main entrypoints:
- `list_contest_report_submissions(session, contest, *, site_id=None) -> list[ContestReportSubmissionRow]` — one SQL round trip: submissions joined to their problem and team (with the team's site), outer-joined to every non-`SUPERSEDED`, non-`FAILED` judgment; the effective one is then picked per submission in Python by latest `created_at`, mirroring `judgment_utils.get_active_judgment`'s exact exclusion set (not the animator's "prefer DONE" ordering, which is a different selection rule for a different consumer). `site_id` scopes the query to one site's teams (a team with no site is excluded); `None` returns the whole contest -- this is the Stats page's per-site filter, and since `compute_contest_report` is a pure function over whatever list it is handed, every downstream figure (Highlights, Performance, Dirt Ratio, Problem Race) is automatically scoped too, with no aggregation-side awareness of sites at all
- `list_contest_report_problems(session, contest) -> list[ContestReportProblemRow]` — every problem in the contest (id, ordinal, title, color), regardless of submission activity; this, not "which problems appear in `list_contest_report_submissions`'s result", is `compute_contest_report`'s problem set, so a problem nobody in the current scope has touched still shows up with honest zeros instead of vanishing from the legend and every table

---

## `contest_user_service/`

Purpose:
- contest user validation, lookup, creation, update, removal, media-mutation authorization, batch import, and user export shaping

Internal structure:
- `models.py` — DTOs and shared constants for grouped users and batch-import results
- `queries.py` — contest-scoped reads and grouped enrolled-user presentation
- `credentials.py` — password, email, username, role, and form validation helpers
- `sites.py` — site-assignment rules and import/export helpers
- `imports.py` — CSV and JSON batch payload parsing
- `permissions.py` — contest-state and actor-authorization guards
- `crud.py` — create, update, and remove flows
- `events.py` — `USER_ADDED`, `USER_UPDATED` and `CHIEF_JUDGE_CHANGED` contest events: `subject` snapshot, safe diff, chief-judge delta (#391)
- `batch.py` — batch import orchestration
- `session_binding.py` — the organiser's side of the single-session policy: the contest-wide team toggle and the counts the enrolled page reports
- `validation.py` — compatibility re-export module that preserves the previous validation import surface

Main types:
- `UserImportResult`
- `BatchImportResult`
- `ContestUserGroups`
- `RoleUserGroups`
- `SiteUserGroup`

Main entrypoints:
- `normalize_username(username) -> str`
- `parse_single_user_role(raw_role) -> RoleEnum`
- `validate_create_user_form(username, fullname, raw_role, email) -> tuple[...]`
- `validate_edit_user_form(fullname, email) -> tuple[...]`
- `validate_edit_credentials_form(email) -> tuple[str | None, list[str]]` — email-only validation for the post-contest credentials edit path
- `role_requires_site(role) -> bool`
- `validate_role_site_requirement(role, site_id) -> None`
- `resolve_site_for_user(session, contest, *, role, site_id) -> Site | None`
- `resolve_or_create_import_site(session, contest, *, role, raw_site) -> Site | None`
- `build_user_export_row(user) -> dict[str, str]` — emits `allow_concurrent_login` on **every** row, not only the
  restricted ones, so an exported roster re-imported elsewhere keeps the policy it left with rather than inheriting
  the destination's upload checkbox.
- `parse_batch_upload(slug, filename, content) -> list[BatchUserRow]`
- `normalize_batch_users_payload(slug, raw_payload) -> list[BatchUserRow]`
- `ensure_contest_user_add_or_edit_allowed(contest) -> None`
- `ensure_contest_user_remove_allowed(contest) -> None`
- `ensure_user_edit_allowed(actor, target_user) -> None`
- `ensure_user_media_upload_allowed(actor, target_user) -> None`
- `ensure_user_media_removal_allowed(actor, target_user) -> None`
- `get_contest_user_groups(session, contest) -> ContestUserGroups`
- `group_users_by_site(users) -> RoleUserGroups` — the enrolled page's site
  grouping and ordering, public so the team status map orders its cards the
  same way (two orderings would disagree on screen)
- `count_contest_teams(session, contest) -> int` — cheap `COUNT(*)` of TEAM-role users; used by the Stats page's Highlights "Active Teams" card as the enrolled-roster figure, distinct from the "active" (submitted at least once) count `contest_report_service` derives itself
- `count_teams_by_site(session, contest) -> dict[str, int]` — TEAM-role user counts per site (one grouped query, a team with no site excluded); labels each tile in the Stats page's site picker without a query per site
- `get_user_in_contest(session, contest, user_id) -> User | None`
- `get_user_by_username_in_contest(session, contest, username) -> User | None`
- `create_user(session, contest, actor, *, username, fullname, role, password, email=None, site_id=None, allow_concurrent_login=True) -> tuple[User, str]` — locks the contest row first; a user added after the start records a staff `USER_ADDED` event with the chief-judge change reconciliation made, before the commit
- `update_user(session, contest, user, *, actor, fullname, role, password=None, email=..., site_id=None, allow_concurrent_login=None, session_policy_for_teams_only=False) -> str | None` — `actor` is required (#391); locks the contest row (rechecking that the contest is not over), then re-reads the user `FOR UPDATE`. `role=None` keeps the locked row's role (the single-user edit form, so a concurrent role change is never undone), and `session_policy_for_teams_only=True` applies `allow_concurrent_login` only when the locked row is a team. Records a staff `USER_UPDATED` event only when something changed (profile fields old/new, email and password only as `"changed"`, IP-lock fields never, the chief-judge delta)
  `allow_concurrent_login` is **tri-state** here, and that is the point: `None` leaves the stored flag alone. The
  credentials-only path after a contest ends renders no such control, and neither does the edit form for a non-team,
  so a plain `bool` would have silently reset an organiser's decision on every unrelated save.
- `update_user_credentials(session, contest, user, *, email=..., password=None) -> str | None` — updates only the email and optional password; permitted even after the contest ends (unlike `update_user`, it skips the `is_past` guard and never touches profile fields). The edit route dispatches here when `contest.is_past`.
- `list_contest_sites_for_form(session, contest) -> list[tuple[str, str]]`
- `list_users_for_export(session, contest) -> list[User]`
- `remove_user(session, contest, user) -> None` — locks the contest row first, the order every user writer follows (deleting the chief judge updates the contest through `ON DELETE SET NULL`), and rechecks that removal is allowed there
- `batch_import_users(session, contest, actor, users_data, *, allow_concurrent_login=True) -> BatchImportResult`
  The parameter is the **default** for rows that say nothing, and only for rows the import creates. A row carrying its
  own `allow_concurrent_login` field states that user's policy, so it wins over the default and applies on **update**
  too; a silent row updating an existing user leaves the flag untouched, because an import is a roster and reversing a
  per-team decision on re-upload would be a change nobody asked for.
- `parse_optional_bool_field(raw) -> bool | None` — the tri-state reader behind that field. Absent, empty or blank is
  `None`, meaning "use the default" rather than `False`; `true|yes|1` and `false|no|0` are the only accepted spellings,
  and anything else raises so the row fails. Guessing is refused because the two possible misreadings are both bad: one
  silently restricts a roster, the other silently leaves it unrestricted.
- `set_contest_team_session_policy(session, contest, *, allow_concurrent_login) -> SessionPolicyChange` — applies one
  policy to every **team** of a contest, returning the teams it changed and the bindings it released. Teams only,
  because staff are exempt by role, so setting their flag would change nothing while making the page imply otherwise.
  **Lifting the policy releases the bindings it made**, over every bound team of the contest rather than only the rows
  whose flag moved, so a team released individually earlier does not keep an address nobody will enforce until the rule
  returns. Keeping them was the original decision and it made the round trip a trap: re-applying enforced addresses
  captured before the lift and refused every team that had moved. The release does not bump `session_epoch` -- the
  policy has stopped applying, so there is nothing to supersede, which is the opposite of `clear_ip_lock`, releasing one
  team *while the rule still governs it*. Left to the caller's transaction, so it lands with its audit row.
- `count_bound_teams(session, contest) -> int` — teams currently holding an IP binding, whatever their flag says.
- `count_restricted_teams(session, contest) -> int` — teams the policy governs; the enrolled page uses it to describe
  which way the contest-wide control is set, including the mixed state a per-user edit creates.

Reuse this module when:
- adding any contest-user admin feature
- validating or parsing batch import payloads
- exporting contest users in an import-compatible JSON shape
- applying contest-state restrictions to user management
- setting the single-session policy for a whole contest's teams

Do not reimplement:
- username normalization
- role allow/deny rules for contest users
- TEAM/STAFF site-assignment requirements
- import-side case-insensitive site lookup/creation
- batch import parsing and per-row result shaping

Notes:
- `TEAM` and `STAFF` users must always have a site assigned; other roles may keep `site_id=None`.
- cross-service implementations import the defining `contest_user_service`
  submodule directly instead of the package re-export surface, avoiding
  package-initialization cycles
- batch import accepts optional `email` and `site` in JSON and CSV headers (`username,fullname,role,password[,email][,site][,location]`).
- batch import creates missing contest sites on demand using case-insensitive uniqueness (`sitename_normalized`).
- `build_user_export_row` intentionally omits passwords and emits a JSON row compatible with the batch import route, including optional `email`, `site`, and `location`.
- `get_contest_user_groups` returns flat no-site rows plus per-site groups for the enrolled-users admin page; site groups are ordered by `sitename_normalized`.

---

## `site_service.py`

Purpose:
- normalize, list, create, remove, and synchronize contest sites
- enforce contest-scoped case-insensitive site uniqueness
- provide presentation helpers for metadata and user-management screens

Main entrypoints:
- `normalize_site_name(raw_name) -> str`
- `normalize_site_name_key(raw_name) -> str`
- `list_contest_sites(session, contest_id) -> list[Site]`
- `get_site_names_from_sites(sites) -> list[str]`
- `list_contest_site_entries(session, contest_id) -> list[dict[str, int | str]]`
- `parse_site_names_payload(raw_payload) -> list[str]`
- `contest_has_sites(session, contest_id) -> bool`
- `get_site_in_contest(session, contest, site_id) -> Site | None`
- `get_site_by_name_in_contest(session, contest, raw_name) -> Site | None`
- `create_site(session, contest, raw_name) -> Site`
- `remove_site(session, contest, site) -> None`
- `sync_contest_sites(session, contest, raw_site_names) -> list[str]`

Animator medal and operator-secret wrappers (thin Web boundary over
`shared/services/animator_access_service.py`; see
[docs/SHARED_SERVICES.md](../../docs/SHARED_SERVICES.md)):
- `update_site_medals(session, site, gold, silver, bronze) -> Site`
  — validate and persist the ordered cutoffs, returning the refreshed site
- `list_site_secrets(session, contest, site_id) -> list[SiteSecretMetadata]`
  — digest-free credential metadata for one site, scoped to the contest (a site
  from another contest returns nothing)
- `create_site_secret(session, site, label) -> str`
  — generate a site-scoped operator secret, returning the plaintext once
- `create_global_secret(session, contest, label) -> str`
  — generate a contest-global control secret, returning the plaintext once
- `delete_site_secret(session, contest, secret_id) -> bool` — revoke a secret
  owned by the contest; returns whether a row was removed (a foreign contest's
  secret is never touched)
- `get_site_by_secret(session, contest_id, secret) -> Site | None`
  — resolve a site-scoped operator secret to its site (global secrets do not
  match)
- `get_contest_by_global_secret(session, contest_id, secret) -> Contest | None`
  — resolve a global control secret to its contest (site secrets do not match)

Reuse this module when:
- building or validating contest site-management UI
- resolving a site from either a site ID or a human site name
- enforcing contest-scoped site uniqueness and TEAM/STAFF deletion guards
- configuring animator site medals or generating and revoking reveal
  operator secrets

Do not reimplement:
- `casefold()`-based site normalization
- the "cannot remove the only remaining site" rule
- the guard that blocks site removal while TEAM/STAFF users are assigned
- animator token generation, digesting, or scope resolution (these delegate to
  the shared animator access service)

Notes:
- `sync_contest_sites` updates display casing for existing sites when the normalized key matches a submitted value.
- removing a site unassigns non-TEAM/non-STAFF users automatically, but refuses removal if any TEAM/STAFF user still points at that site.
- the animator wrappers persist only the fixed-length secret digest; the plaintext operator token is returned once at creation and never stored.

---

## `password_service.py`

Purpose:
- compatibility wrapper for the shared password service using `web.config.settings`

Canonical implementation:
- `shared/services/password_service.py`
- shared API is documented in [docs/SHARED_SERVICES.md](../../docs/SHARED_SERVICES.md)

Main types:
- `PasswordPolicyError`
- `PasswordPolicy`

Main entrypoints:
- `generate_diceware_password(*, wordlist_path=None, size=None) -> str`
- `password_matches(actor, password) -> bool` — validates non-empty password
  reconfirmation against a Werkzeug-compatible actor hash
- `PasswordPolicy.validate_new_password(password) -> None`
- `PasswordPolicy.policy_hint -> str` — returns the current policy description for UI display

Notes:
- policy is controlled by `web.config.settings` through the shared password service

Reuse this module when:
- maintaining legacy web imports
- new code should import `shared.services.password_service` directly

Do not reimplement:
- password complexity checks
- diceware generation

---

## `problem_edit_save.py`

The Contest half of joining a Save's test-case plan to rows. The plan itself is decided in
`shared.services.testcase_save_plan`, which knows nothing about either module's models;
`arena.services.admin_problem_tc_pending` is the Arena half.

Nothing here touches the filesystem: by the time these rows are written the Save's complete desired
directory already exists in staging, and the swap renames it in as part of the commit. That is the
point — no row is ever committed ahead of a file write that could still fail.

| Function | Purpose |
|----------|---------|
| `load_current_cases(session, problem_id)` | The planner's view of the problem's rows, in ordinal order. Called after the problem-row lock; it selects plain columns, not entities, because instances the request loaded before the lock keep their old ordinals in the identity map, and planning from them would park and restore the wrong files after a concurrent reorder. |
| `apply_materialized_cases(session, problem, materialized)` | Make the rows describe the staged directory exactly. It loads the rows with `load_problem_test_cases(..., fresh=True)` (`populate_existing`). Every row is first pushed into a disjoint high range, then the dropped ones are deleted, and only then do survivors and added rows take their final 1..n positions in one flush — because `(problem_id, ordinal)` is unique, a flush emits UPDATEs before DELETEs, and `web.models.problem` maintains dense ordinals on every flush, so a naive delete-then-renumber collides with the row it is deleting. |

---

## `problem_service/`

Purpose:
- ordered problem mutations within a contest
- ordered test-case mutations within a problem
- deterministic append, move, and removal operations for ordinal-based collections
- problem statement I/O (PDF and Markdown)
- database-backed, editor-only problem editorials
- problem illustration image round-trip through the package ZIP (the image itself is stored in
  the database as base64 + MIME + caption; see `shared/services/problem_image.py`)
- problem and test case ZIP import/export
- per-language and simple problem limits, and profiling-run orchestration
- persisted affected-submission batch creation for running-contest limit changes

Internal structure:
- `models.py` — shared limit dataclasses and import-result types
- `ordering.py` — ordered problem and test-case append, move, and removal helpers
- `interactions.py` — sample-interaction persistence (the worked conversations an interactive
  problem shows instead of sample test cases) plus the interactive test-case invariant
- `queries.py` — contest-scoped problem and allowed-language reads
- `files.py` — statement/test-case file I/O plus the projection of a problem onto the shared package contract
- `importing.py` — the Contest adapter over the shared problem-package subsystem: balloon colors, contest-allowed languages, ORM rows, and the validator token
- `language_limits.py` — per-language limits and effective-limit diff helpers
- `profiling.py` — profiling-run creation, lookup, derived limits, and queueing
- `limit_batches.py` — persisted running-contest limit-change batch helpers
- `limit_changes.py` — `apply_limits_tab_change()` / `apply_fallback_limit_change()`: take the problem's save lock, snapshot the **stored** limits (locking the override rows, so a late profiling result waits instead of being attributed to the admin), apply the change, create the batch and record `LIMITS_CHANGED` in one transaction (#391); both running-contest limit paths call these. The fallback path computes effective limits before and after the mutation, so a language whose override inherits the output limit counts as changed

Main entrypoints:
- `append_problem(session, contest, problem) -> Problem`
- `append_test_case(session, problem, test_case) -> ProblemTestCase`
- `move_problem(session, contest, problem, new_ordinal) -> None`
- `move_test_case(session, problem, test_case, new_ordinal) -> None`
- `remove_problem_and_resequence(session, contest, problem) -> None` — locks the problem's profiling
  and solution-test runs `FOR UPDATE` before deleting it. The delete cascades to its test cases and
  runs in an order PostgreSQL chooses, and a worker writing a result locks its run before the case,
  so taking the runs first keeps the removal from deadlocking with an in-flight job (#390).
- `remove_test_case_and_resequence(session, problem, test_case) -> None`

Sample interactions (`interactions.py`) — an interactive problem has no public test cases; its
public examples are up to `MAX_SAMPLE_INTERACTIONS` authored transcripts. Parsing and format rules
live in `shared/services/sample_interactions.py`; this module owns only the SQL:
- `load_sample_interactions(session, problem_id, *, include_hidden=False) -> list[ProblemSampleInteraction]`
- `count_sample_interactions(session, problem_id) -> int` — counts hidden ones too; this is what the cap is judged against
- `append_sample_interaction(session, problem, *, transcript, explanation) -> ProblemSampleInteraction`
- `update_sample_interaction(interaction, *, transcript, explanation) -> None`
- `move_sample_interaction(session, problem, interaction, new_ordinal) -> None`
- `remove_sample_interaction_and_resequence(session, problem, interaction) -> None`
- `hide_sample_interactions(session, problem_id) -> int` / `unhide_sample_interactions(session, problem_id) -> int` — hiding is what "keep" does when a validator is removed; staging a validator again un-hides
- `delete_sample_interactions(session, problem_id) -> int` — permanently drop the set
- `convert_sample_test_cases_to_secret(session, problem_id) -> int` — called whenever a validator is staged
- `interactive_testcase_error(session, problem_id) -> str | None` — why an interactive problem's cases are invalid (a public case, or no secret case at all)

Additional entrypoints (query helpers):
- `get_contest_problems(session, contest) -> list[Problem]` — eager-loads categories + test_cases, ordered by ordinal
- `load_contest_problem_judgeability_facts(session, problem_id) -> ProblemJudgeabilityFacts` — gathers the facts the shared judgeability gate needs (stored strategy, case counts, missing expected-output files, active `VALID` validator) in one query pass; used by both the submission and solution-test gates
- `get_problem_in_contest(session, contest, problem_id) -> Problem | None` — full export/judgment profile with categories, test cases, validator, interactions, language limits, and profiling runs
- `get_problem_definition_in_contest(session, contest, problem_id) -> Problem | None` — definition-editor profile with categories, language limits, and profiling runs; deliberately excludes test cases, validator, and sample interactions
- `get_profiling_runs_for_problem(session, problem) -> list[ProfilingRun]`
- `get_active_profiling_run_for_problem(session, problem) -> ProfilingRun | None`

Additional entrypoints (language helpers):
- `get_active_languages(session) -> list[Language]` — all active languages globally; used for contest creation form and uberadmin screens
- `get_contest_languages(session, contest) -> list[Language]` — languages allowed for the given contest, ordered by name; use this instead of `get_active_languages` for all contest-scoped callers
- `import_problem_package(session, contest, package, testcase_dir, statement_dir, image_service) -> ProblemImportResult` — persists an already-validated `ProblemPackage`, setting the new problem's immutable `validator_type` from the package's normalized strategy — stated explicitly by a version-2 package, derived from `custom_validator` presence by the shared parser for a version-1 one (the shared reader having handled every format decision); stages a packaged validator through the shared `stage_packaged_validator`, so a version-6 output checker's source and language become a `PENDING` candidate whose token the route enqueues; supports PDF and Markdown statements; picks an unused balloon color when the package states none; filters `language_limits` to the contest's currently allowed languages, reporting the skipped ones as structured warnings; validates a staged illustration image through `shared.services.problem_image.load_staged_image`. Test-case and statement files are **promoted before** the commit and deleted again if it fails, and stale import journals are reconciled first
- `get_language_limits_map(session, problem) -> dict[str, ProblemLanguageLimit]`
- `problem_fallback_limits(problem) -> EffectiveProblemLimits` — normalized snapshot of the problem's own limits (the UI calls these the *simple limits*) with `repetitions=1`
- `submitted_language_limits(languages, submitted_form, existing_limits) -> dict[str, LanguageLimitInput]` — extracts posted per-language limits and preserves repetitions for unchanged rows; a language with no existing row is created with the registry's `profiling_repetitions_default` (3 or 10), **not** with 1. That count decides how many times a case runs, not what the submitted time limit means
- `changed_effective_limits(problem, languages, *, before_overrides, after_overrides, before_fallback=None, after_fallback=None) -> dict[str, tuple[str, EffectiveProblemLimits, EffectiveProblemLimits]]` — computes which languages had an effective-limit change and whether it was explicit or driven by a change to the problem's own limits
- `upsert_language_limits(session, problem, limits) -> None` — re-writes per-language limit rows, preserving stored repetitions when editing an existing row and defaulting new rows from the language registry. Rows are rewritten wholesale: a language left blank keeps no row and judges from the problem's own simple limits at 1 repetition
- `apply_fallback_limits(session, problem) -> bool` — copies separate `MAX()` values from `problem_language_limits` into `problems`; judging from the problem's own limits still uses exactly 1 repetition, and since every `time_limit_ms` is a per-run value the copied maximum is directly comparable
- `create_problem_limit_change_batch(session, contest, problem, actor, changed_limits) -> ProblemLimitChangeBatch | None` — persists one stable running-contest batch plus captured affected submissions: current active `AC`, `RE`, `TLE`, `MLE`, `OLE`, and `PE` only when `contest.accept_pe` is true
- `get_problem_limit_change_batch(session, contest, problem_id, batch_id) -> ProblemLimitChangeBatch | None` — eager-loads one persisted batch for the admin review page
- `create_profiling_run(session, problem, language_id, source_code, safety_factor, triggered_by_user_id) -> ProfilingRun`
- `compute_profiling_limits_map(profiling_runs) -> dict[str, dict[str, int | None]]` — recomputes the Auto-Limit suggestion for the Limits tab from stored case results, through the shared `profiled_time_limit_ms()` so it cannot drift from what the worker persisted; divides by the run's own frozen `repetitions`
- `enqueue_profiling_job(valkey_runtime, profiling_run) -> None`

> **`time_limit_ms` is always the time for one run of a test case.** That holds for a per-language row and for the problem's own columns alike — the UI calls the latter the *simple limits*, and they are the one-repetition case of the same rule. The judge multiplies by the row's `repetitions` (`autojudge.types.case_budget_ms`) to get the budget for the whole case, then spends that one budget across the runs rather than re-imposing the limit on each: a slow run borrows from a fast one, so TLE means the **average** run went over, not that a single unlucky one did. That is exactly what makes repetitions smooth measurement noise instead of giving a submission N chances to fail. Memory, PID and output limits are peaks rather than sums and are unaffected by the count.

> **Limit-change batch snapshots predating the per-run change are historical.** `EffectiveProblemLimits.as_dict()` snapshots stored in `problem_limit_change_batch_languages` before the `202609070001` migration recorded `time_limit_ms` under the old meaning — a budget shared across repetitions. They are an audit record of what was decided at the time and are not rewritten, so a very old batch review page shows numbers on the old scale.

Additional entrypoints (file I/O — sync, call via `anyio.to_thread.run_sync`):
- `get_statement_path(problem_id, statement_dir) -> Path` — PDF statement path
- `get_md_statement_path(problem_id, statement_dir) -> Path` — Markdown statement path
- `get_active_statement_path(problem_id, statement_dir) -> Path | None` — returns MD path if it exists, PDF path otherwise, or `None`
- `save_problem_statement(problem_id, pdf_bytes, statement_dir) -> None`
- `save_md_statement(problem_id, md_text, statement_dir) -> None`
- `delete_problem_statement(problem_id, statement_dir) -> None` — deletes both PDF and MD files
- `delete_md_statement(problem_id, statement_dir) -> None`
- `validate_editorial_content(md_text) -> list[str]` — validates editorial Markdown: absolute HTTP(S) links and images allowed, raw HTML and other destinations rejected; used by problem create/edit and `editorial.md` import
- `validate_md_content(md_text, *, allow_links=False) -> list[str]` — validates Markdown statement content; returns errors for disallowed features or oversized content (>512 KB). `allow_links=True` (the announcement board) accepts links while still refusing raw HTML and images
- `get_testcase_path(problem_id, ordinal, ext, testcase_dir) -> Path`
- `save_testcase_files(problem_id, ordinal, in_bytes, out_bytes, testcase_dir) -> tuple[int, int]` — normalizes content to Unix line endings (LF only) before writing and returns the written `(input_size_bytes, output_size_bytes)`; the add/edit/zip handlers persist those onto the `test_cases` row. The contest test-case root resolves to `<NOCA_PROBLEM_TESTCASE_DIR>/contest`. Inline add/edit is gated to ≤ `MAX_INLINE_TESTCASE_BYTES` (10 KB) per side; larger cases use the single-case ZIP download/replace routes (`download_test_case` / `replace_test_case`, with shared archive ceilings)
- `read_testcase_preview(problem_id, ordinal, testcase_dir, max_bytes=32) -> tuple[str, str]`
- `read_testcase_full(problem_id, ordinal, testcase_dir) -> tuple[str, str]`
- `delete_testcase_files(problem_id, ordinal, testcase_dir) -> None`
- `delete_all_testcase_files(problem_id, testcase_dir) -> None`
- `renumber_testcase_files(problem_id, old_ordinal, new_ordinal, testcase_dir) -> None`
- `reorder_testcase_files(problem_id, ordinal_map, testcase_dir) -> None` — collision-free arbitrary testcase file reorder using temporary paths

Test-case explanations use the shared local-only Markdown policy before any
case-save mutation or import. Links, images, raw HTML, and bare URL/e-mail
autolinks are rejected with an explanation-specific error; fenced and inline
code stay literal. Rejected operations retain the previous case data. No new
inline explanation size cap is imposed; existing archive limits remain.

Additional entrypoints (ZIP):
- `parse_testcases_zip(zip_bytes, *, output_policy=REQUIRED) -> ParsedTestCases` — uses v5
  aliases and arbitrary paired names, root and `test/`/`tests/` flat layouts, shared archive
  safety, and numeric-first ordering. Returns `.pairs`, `.explanations`, and structured
  `.warnings`. Ambiguous streams and mixed layouts fail; unmatched members warn for a
  standard problem. Callers pass `output_policy_for(problem.validator_type)`: an interactive
  archive's outputs are ignored, and a checker archive keeps each `.out` when present and
  refuses an `.out` without its `.in`.
- `problem_to_package(problem, testcase_dir, statement_dir, language_limits) -> ProblemPackage` — projects a contest problem onto the shared package contract, carrying its stored `validator_type` and attaching validator source **only** when that strategy is interactive or output checker through the shared `project_validator`, so a standard problem holding a stale validator row cannot produce a self-contradictory version-2 package. Each case's `output_path` follows `packaged_output_path`: none for an interactive case, and for a checker case only when its `output_size_bytes` is not null; raises `PackageError` when no statement file is stored
- `build_problem_export(problem, testcase_dir, statement_dir, destination, *, profile, language_limits=None, require_importable=True, testcase_width=4) -> Path` — writes through the shared version-6 package writer. For an output-checker problem, the shared `project_validator` chooses the source and language from one revision. A full package includes optional `editorial.md` with an independent nested digest, all test cases, the legacy `sha256` manifest, and validator source; a public package omits the editorial, private data, and `problem.json`. Full and released packages require an explicit `language_limits` map, which may be empty. Full interactive exports still require validator source unless the Contest backup exporter passes `require_importable=False`. Backups also pass
- `build_public_problem_export_from_snapshot(snapshot, destination, *, testcase_width=4) -> Path` — writes the contestant-facing `public` package exclusively from a `PublicExportSnapshot` captured under `FOR SHARE` (`shared/services/locked_archive_snapshot.py`, #393), never reading ORM relationships or live test-case directories.
  `testcase_width=3` to preserve exact manifest-driven member names.

Reuse this module when:
- adding contest-problem management features
- adding test-case management features
- adding profiling or automatic limit-setting flows
- capturing and reviewing submissions affected by running-contest limit changes
- rendering "profiling in progress" UI that needs the current active run
- implementing explicit reorder UI/actions for problems or test cases
- appending or removing ordered items while preserving dense ordinals
- reading, writing, or deleting problem statement PDFs/MDs or test case files

Do not reimplement:
- manual sibling shifting for `Problem.ordinal`
- manual sibling shifting for `ProblemTestCase.ordinal`
- route-local reorder logic based on direct ordinal edits
- ZIP parsing or export logic
- statement format detection (MD preferred over PDF)

Notes:
- these helpers are the intended API for ordered mutations
- model hooks still enforce dense ordinal invariants as a safety net
- test-case file helpers delegate to `shared.services.testcase_files`, which
  validates UUID/slug-like problem ids and verifies resolved paths stay under
  the contest test-case root
- direct writes like `problem.ordinal = 1` are not a safe substitute for `move_problem(...)`
- file I/O helpers are synchronous; always call them via `anyio.to_thread.run_sync` in async routes
- `move_problem`, `move_test_case`, and removal resequencing helpers use collision-safe ordinal updates to avoid PostgreSQL per-row unique-constraint violations
- ZIP upload (`upload_testcase_zip` route) **replaces** all existing test cases; it does not append
- add/edit test case operations are served on dedicated pages (`testcase_edit.html`), not inline on the problem edit page

---

## `profile_service.py`

Purpose:
- self-service profile validation and persistence for contest users

Main entrypoints:
- `validate_fullname(fullname) -> str`
- `validate_email(email) -> str | None`
- `validate_new_password(new_password) -> str | None`
- `update_fullname(session, user, fullname) -> None`
- `update_email(session, user, email) -> None`
- `update_password(session, user, new_password, *, current_password=None) -> str | None`

Reuse this module when:
- implementing current-user profile changes

Do not reimplement:
- current-password verification (the `/profile/password` route verifies the
  current password through `password_confirm_throttle.confirm_password` and
  then calls `update_password` **without** `current_password`, so the hash is
  checked once and under the shared lockout)

---

## `user_media_service.py`

Purpose:
- validate and persist contest-user photo and audio media

Main types:
- `AudioProcessingResult`

Main entrypoints:
- `process_audio_upload(upload, max_file_size=DEFAULT_AUDIO_MAX_FILE_SIZE) -> AudioProcessingResult`
- `get_user_media(session, user_id) -> UserMedia | None`
- `update_photo(session, user, result) -> UserMedia`
- `remove_photo(session, user) -> UserMedia | None`
- `update_audio(session, user, result) -> UserMedia`
- `remove_audio(session, user) -> UserMedia | None`

Reuse this module when:
- reading or mutating media stored in `users_media`
- validating MP3, OGG, or WAV uploads for contest users

Do not reimplement:
- the configurable audio limit, its 5 MiB hard cap, or file-signature validation
- base64 encoding and media-row creation

---

## `user_credentials_email_service.py`

This service composes credential messages through Web's constrained template
catalogue, then delegates their delivery to the shared email service.

Purpose:
- compose and send contest user, UberAdmin, and animator operator credential emails
- render both subject and body through the Web catalogue in
  `web/email_templates/`

Main types:
- `CredentialEmailContent`
- `CredentialEmailSendResult`

Main entrypoints:
- `build_animator_credential_email_content(...) -> CredentialEmailContent`
- `build_user_credentials_email_content(...) -> CredentialEmailContent`
- `build_uberadmin_credentials_email_content(...) -> CredentialEmailContent`
- `async send_credentials_email(email_service, *, to_email, fullname, content, actor_key) -> CredentialEmailSendResult`
- `async send_user_credentials_email(email_service, *, to_email, fullname, contest_name, contest_login_url, username, password, actor_key) -> CredentialEmailSendResult`
- `email_actor_key(actor) -> str` -- the budget identity of a Web actor (`user:<id>` / `uberadmin:<id>`)

Notes:
- both senders are async and charge the admin's email budget (`tier="admin"`);
  `CredentialEmailSendResult` reports the outcome without raising: `queued`
  when the message went to the mailer rather than out the door, and
  `budget_exceeded` (with `retry_after_seconds`) when the budget refused it --
  the batch route stops at the first such result
- each packaged default is a TOML subject/body unit keyed by its filename stem;
  the shared constrained renderer validates its placeholder contract and
  injects `brand_name`, while `sender_name` remains explicitly declared per key
- the credentials templates mark login URLs, usernames, passwords, and the
  animator token as required, so an edited unit cannot silently omit them --
  including in a deployment's own override, which is validated against the same
  contract
- `GET /uberadmin/email-templates` is the read-only view of the same registry:
  one row per key, each rendered on its own so an unrenderable template is
  reported rather than failing the page, with retained errors naming the file
  rather than its path on the host
- when `NOCA_EMAIL_TEMPLATE_OVERRIDE_DIR` is set, a key with a file under its
  `web/` namespace renders from that file instead of the packaged default.
  `web_email_templates()` builds the registry on first use (never at import, so
  the validation CLI can read this catalogue without Web configuration) and
  `validate_email_template_overrides()` is what the lifespan calls to refuse a
  start on an invalid tree. See [SHARED_SERVICES.md](../../docs/SHARED_SERVICES.md)
- `GET /uberadmin/email-templates` is read-only visibility for the same process
  registry: it renders declared sample values, reports the effective source and
  `based_on` state, and shows a retained runtime error without reading or
  validating the override tree a second time. Its diagnostics are replica-local
- animator credential content identifies whether the one-time plaintext token is
  global or site-scoped, including the authorized site name, for delivery to the
  administrator who generated it
- sending is delegated to `EmailService`; transport/provider behavior is inherited from email configuration

---

## `session_service.py`

Purpose:
- session-adjacent helpers tied to request/logout flow
- share request-scoped auth-token helpers used by dependencies and middleware

Main entrypoints:
- `get_validated_auth_token(request) -> TokenVerificationResult | None`
- `mark_auth_refresh_eligible(request) -> None`
- `build_logout_redirect_url(request, session) -> str`

Current use:
- auth dependencies and actor-resolution helpers
- `/logout` route

Notes:
- uses route names via `request.url_for(...)`
- respects the middleware-populated cached JWT validation result when available
- sends contest users back to their contest login page when possible
- `mark_auth_refresh_eligible` allows the refresh middleware to rotate a cookie
  when it is due. The app-wide `enforce_web_default_auth` dependency marks
  eligible requests after checking the UberAdmin account or contest session
  policy. This also governs `POST /session/heartbeat`
  (`web/routes/session.py`), the keepalive an open page pings so a long edit does
  not end at the login page with the form discarded; the interval comes from
  `web/template_globals.py::session_heartbeat_config`

---

## `uberadmin_service.py`

Purpose:
- create and manage UberAdmin accounts with validation, generated credentials,
  searchable listing, profile updates, and enable/disable controls

Main types:
- `UberAdminCreationResult`
- `UberAdminUpdateResult`

Main entrypoints:
- `create_uberadmin_account(session, *, creator_username, fullname, email, username) -> UberAdminCreationResult`
- `list_uberadmins(session, *, query=None) -> list[UberAdmin]`
- `get_uberadmin_by_id(session, uberadmin_id) -> UberAdmin | None`
- `update_uberadmin(session, *, uberadmin_id, fullname, email, new_password) -> UberAdminUpdateResult`
- `toggle_uberadmin_status(session, *, uberadmin_id, actor_id) -> UberAdmin | None`

Reuse this module when:
- building any admin-facing UberAdmin creation flow
- building any admin-facing UberAdmin management flow

Do not reimplement:
- username/email duplicate checks for UberAdmins
- UberAdmin email update validation and uniqueness checks
- UberAdmin password policy validation
- generated password + result payload shaping
- self-disable protection for UberAdmin accounts

---

## `valkey_service.py`

Purpose:
- thin web-layer shim over `shared/services/valkey_service/`
- re-exports all shared Valkey symbols so existing `web.services.valkey_service` imports continue to work
- provides `create_web_valkey_runtime` configured from web application settings

Main entrypoints:
- `create_web_valkey_runtime(*, healthcheck_interval_s) -> ValkeyRuntime` — creates a `ValkeyRuntime` using `web.config.settings.valkey_url`

Re-exported from `shared/services/valkey_service/`:
- `ValkeyRuntime` — owns pool/client lifecycle, periodic ping health checks, reconnect attempts, and local buffering of write commands while Valkey is unavailable
- `create_valkey_pool() -> ConnectionPool`
- `enqueue_job(client_or_runtime, job, *, priority) -> None`
- `dequeue_job_id(client_or_runtime) -> str | None`
- `get_contest_queue_metrics(client_or_runtime, contest_id) -> ContestQueueMetrics | None`
- `remove_from_inflight(client_or_runtime, judgment_id) -> None`
- `publish_verdict(client_or_runtime, event) -> None`
- Queue key constants: `QUEUE_PENDING_KEY`, `QUEUE_PRIORITY_KEY`, `QUEUE_INFLIGHT_KEY`, `QUEUE_INFLIGHT_TIMES_KEY`, `QUEUE_JOB_HASH_PREFIX`, `QUEUE_RESULTS_CHANNEL`

Reuse this module when:
- enqueuing a new submission for judgment (use `enqueue_job`)
- building the autojudge worker dequeue loop (use `dequeue_job_id`)
- cleaning up after a finished or failed judgment (use `remove_from_inflight`)
- delivering verdict events to SSE subscribers (use `publish_verdict`)
- reading per-contest queue backlog directly from Valkey (use `get_contest_queue_metrics`)
- creating the web-layer Valkey runtime at startup (use `create_web_valkey_runtime`)

Do not reimplement:
- connection pool creation or URL construction
- queue key name strings (always read from the constants)
- the profiling/priority/pending fallback logic in `dequeue_job_id`

Notes:
- `app.state.valkey_runtime` is initialized in lifespan startup and is the preferred integration point for routes/services
- startup still fails fast if Valkey is unreachable
- while runtime detects Valkey outage, write operations are queued in process memory and replayed in FIFO order after reconnect
- `enqueue_job` uses a pipeline (non-atomic); `hset` + `lpush` are batched but not transactional
- per-job hash contract for new jobs includes `judgment_id`, `contest_id`, `is_rejudge`, `requeue_count`, and optional `submission_id`
- queue list payload remains only `judgment_id`; per-contest queue metrics are expected to read `judge:queue:*` + `judge:job:*`
- `dequeue_job_id` atomically moves an already queued profiling, priority, or pending job into
  inflight with Lua; it returns `None` immediately when all queues are empty
- `remove_from_inflight` and `publish_verdict` swallow exceptions and log them; callers should not rely on these raising on failure
- buffered commands are in-memory only and are lost on process restart
- internal implementation is split by concern into runtime, queue-ops, queue-metrics, pool, constants, and error-helper modules behind a shared facade

---

## Utility Modules

### `chief_judge_permissions.py`

Purpose:
- contest-scoped chief-judge authority predicates shared by the per-domain `permissions.py` modules, so the rule cannot drift across domains

Main entrypoints:
- `is_chief_judge(actor, contest) -> bool` — `True` only for the JUDGE-role user whose id matches `contests.chief_judge_id`; uberadmins and other roles never match
- `has_chief_authority(actor, contest) -> bool` — `True` for contest admins and the contest's chief judge; the pair carries decisive verdict confirmations, verdict overrides, and lifecycle-independent announcement publishing

Reuse this module when:
- a permission rule needs the chief-judge designation or the chief-authority pair

Do not reimplement:
- a per-service `is_chief_judge` variant; import it from here

### `judgment_utils.py`

Purpose:
- active judgment selection for submissions

Main entrypoints:
- `get_active_judgment(submission) -> SubmissionJudgment | None` — returns the latest non-superseded, non-failed judgment eligible for the current problem generation, ordered by `created_at`
- `is_held_judgment(judgment) -> bool` — a non-terminal judgment the judge gave up on (`held_at` set)
- `judgment_operational_state(judgment) -> "failed" | "held" | "retrying" | None` — staff-facing recovery state of the current judgment: `failed` is a `FAILED` judgment without a verdict (the review page shows its `error_message`), `held` and `retrying` are non-terminal; never shown to teams

Reuse this module when:
- determining the current effective judgment for a submission
- any code that needs to find the active judgment without re-querying

Do not reimplement:
- the superseded/failed exclusion logic
- the "latest by created_at" tiebreak

### `time_utils.py`

Purpose:
- timezone normalization, elapsed-time formatting, and timeout calculation
  helpers

Main entrypoints:
- `normalize_now_for_reference(now, reference) -> datetime` — strips tzinfo from `now` when `reference` is naive; used for SQLite compatibility
- `elapsed_since(reference, *, now) -> timedelta` — returns elapsed wall time with timezone normalization
- `format_elapsed_minutes(reference, *, now) -> str` — renders non-negative
  elapsed wall time as whole minutes in the compact `"Xm"` queue-time format
- `is_timeout_exceeded(reference, timeout_minutes, *, now) -> bool` — returns `True` when elapsed time exceeds the configured timeout; returns `False` for non-positive timeouts

Reuse this module when:
- checking whether a lock timeout has expired
- computing elapsed time between two timestamps with mixed timezone awareness
- rendering queue durations consistently across Tasks and Clarifications

### `assorted_utils.py`

Purpose:
- small standalone helpers used by models/services

Current helpers:
- `format_seconds_compact(total_seconds) -> str` — converts seconds to `"Xh Ymin Zs"`, omitting zero units; returns `"0s"` for zero input
- `minutes_from_contest_start(contest_start, timestamp) -> int` — returns whole elapsed minutes between contest start and a timestamp
- `contest_minutes(timestamp_seconds) -> int | None` — returns the display minute value for a contest-relative second offset
- `format_hidden_window(total_seconds) -> str` — renders a withheld-results duration the way a person says it (`"45 min"`, `"1 h"`, `"1 h 20 min"`), for the frozen-scoreboard band. Deliberately not `format_seconds_compact`, which reads as a stopwatch. It is the Python twin of `formatHiddenWindow` in `animator/static/js/animator-render.js`: the Web scoreboard and the animator board describe the same freeze, so changing one means changing the other
- `format_site_identity(site_name, base_name) -> str` — prefixes labels as `"[site] Name"` when a site is present. The scoreboard is the one surface that deliberately does *not* use it: it gives each team two lines, name then site, so the site is rendered on its own line rather than prefixed onto the first
- `render_prettytable(headers, rows, *, header_alignments=None, max_widths=None, vertical_alignments=None) -> str` — shared ASCII table renderer for service-generated markdown/text exports

### `__init__.py`

Purpose:
- package marker only

---

## Gaps to Note

The following capabilities do not currently have dedicated service support:
- editing an existing UberAdmin
- deleting an UberAdmin
- server-side logout/token revocation

When adding those features, prefer extending the relevant existing service module instead of creating route-local business logic.

## `problem_output_limit_advisory.py`

`assess_problem_output_limits(session, problem, *, output_sizes=None)` adapts the shared
output-limit advisory to Contest ORM state. It resolves nullable per-language output overrides
through `effective_limits_for_language()`, groups limits that resolve to the same byte value, and
uses Web's shared `NOCA_JUDGE_OUTPUT_LIMIT_BYTES` ceiling. Test-case actions pass their final staged
sizes while the problem row remains locked; definition/limit saves and other callers may load the
stored sizes. `problem_case_actions.apply_case_action()` returns the computed advisories only after
the row/file commit succeeds. Only a problem whose cases require an expected output (the `REQUIRED`
policy, standard) is assessed: an interactive case has none, and an output checker's reference
output is not what the contestant prints, so a large or missing one never produces an advisory
(#13).

## Output-checker reference outputs (#13)

Public samples need no Web service: `contest_problems._load_problem_view_data` reads every sample's
full text with `shared/services/public_sample_text.load_sample_texts`, for the problem page and the
print view alike, and both render it with `_partials/sample_test_cases.html`. Each checker sample shows its own public output. The private reference stays in the
judging data and administrative exports.

Case actions for a reference output alone (`contest_admin_problem_judgment_reference.py`) use
`problem_case_actions.apply_case_action()` with `testcase_pending_ops.reference_change_content()`,
under the same `_is_edit_allowed` gate as every judgment-data edit. They pass `recheck=`, which
`apply_case_action()` runs once it holds the problem row lock and before it stages anything: it
refreshes the contest's start and active flag, re-reads the actor's role
(`contest_problem_access.current_contest_role`: a contest user still in the contest, an UberAdmin
still present and enabled) and refreshes the problem's strategy, and refuses by raising, so a
request that waited past the contest's start, or whose actor was demoted, removed or disabled
meanwhile, changes nothing.

## `interactive_watchdog_budgets.py`

`contest_case_budgets(session, contest, problem)` returns the whole-test-case budgets that
the interactive-watchdog warning compares (see `shared/services/interactive_watchdog.py`).
It resolves each language the Contest accepts through `effective_limits_for_language()`:
an override brings its own time limit and repetitions, and any other language gets the
problem's limit with a single run, which is the judge's `coalesce`. Languages with the
same budget are grouped under one label. Overrides for languages the Contest does not
accept are ignored. A Contest with no languages gets the fallback budget labelled "all
languages".

## Custom validators

Contest problem import and export services persist full-package validator
metadata in `problem.json` and source in `validator/validator<ext>` (named for the
validator's language; the legacy `validator/source.txt` is still accepted on import). Imports stage a fresh `PENDING` candidate and preserve the package’s sample
flags. Public statement bundles omit validator source and checker references.


### Test-case archive imports (version 5)

Problem packages declaring version 5 and bare test-case ZIPs share discovery,
pairing, validation, source association, and warnings. Inputs accept `in/` or
`input/`; outputs accept `out/`, `output/`, `sol/`, or `solution/`. Arbitrary
matching direct-child names are supported. Flat `.in`/`.out`, `.sol`, or `.ans` pairs
remain accepted at the root and are also accepted directly in `test/` or
`tests/`. Mixed flat/separate-directory layouts and competing streams fail.

Numeric keys sort first by value, followed by normalized named keys in
code-point order. Samples and numeric explanations attach to source identities
before contiguous renumbering. Missing sample references and ambiguous numeric
metadata fail the whole import; unmatched files and orphan explanations warn
through HTML flashes. Single-case uploads require exactly one usable case and
retain the existing `input.txt`/`output.txt` representation.

V5 exports use four-digit minimum case/explanation padding. Persistent storage
and contest backups retain three-digit minimum padding; backup restore remains
manifest-driven. Full packages declaring versions 1–4 keep legacy rules.


Public problem and sample ZIP cache sidecars record the package format version
alongside the digest and problem generation. Whole problem-set cache sidecars
record the format version and digest as JSON. Older sidecars rebuild in place,
so a deployment of v5 cannot keep serving the previous export naming policy.


ZIP imports enforce 256 MiB compressed, 64 MiB per expanded file, and 512 MiB
expanded total, including single-case replacement. Offline editing bypasses the
10 KiB inline gate, not the archive ceilings. Parser warnings are flashed only
after successful mutation. Relaxed single-case imports may include
`explanation.txt`, provided no numbered explanation competes with it.


## Complete submission history reports

`submissions_history_report.build_submissions_history_data(session, contest)`
builds an administrative snapshot of every submission, judgment, and recorded
dispatch. `submissions_history_spec` adds absolute review links after cache
lookup, using the configured Web base or the request base. No source code is
loaded. Diagnostics longer than 2000 characters receive a `[truncated]` marker;
record lists remain complete. Elapsed contest times and queue/execution durations use
`HH:MM:SS (XXX minutes)`, with zero-padded fields, truncated whole minutes, and
hours that do not wrap after 24 hours. Timestamps show elapsed time first,
then the UTC calendar time, separated by ` - `. Each submission starts on a
new page, with labeled metadata and a review-link icon beside its ID. Problem
labels use letters; language name and version are separated by ` - `. Judging
events lead with their bold status and kind, followed by author, reason, and
verdict on separate lines. Dispatches reuse aligned label/value columns for
worker, combined state/end reason/result, last case, and timestamps, followed
by queue wait and execution duration. Time units use English minute/minutes. Missing legacy data, initial dispatch waits,
and missing dispatch end times have distinct, explicit labels.

`judging_service/history_data.py` loads judgments, audits, overrides,
confirmations, identities, and both batch types with set queries. Its statement
count stays constant above 500 submissions. `compose_judging_history` and
`rejudge_history_entries` interpret this graph for both the review page and
report, including status-only transitions and FAILED before SUPERSEDED.
Requesters have their current role, including current chief assignment; batch
creators remain separate from requesters. Confirmations show reason `N/A`.

`submissions_history_cache.get_submissions_history_data` caches JSON data for
600 seconds under `noca:web:contest-report:history:v5:<contest>:<generation>`.
It shares the statistics report generation but has a separate payload key.
Generation/cache failures bypass local and shared cache; racing builders only
publish under their captured generation. This differs from the renderer's
content-addressed PDF cache.

`history_cache_session.HistoryCacheSession` tracks relevant ORM flushes and
Core statements made through Web sessions. After a successful commit it awaits
report invalidation for the request contest, or all contests for global
identity changes. Rollbacks discard pending invalidation. This covers current
actor names/roles, chief assignment, batch metadata, and human decisions as
well as submission/judgment writes. `get_db` supplies the request scope and
Valkey runtime; application session factories use this session class.

The PDF includes distinct-submission sets for historical failure, current
hold, and current operational retry, with their union counted once. Rejudge
origins also use distinct sets and may overlap. Dispatch counts count only
stored rows. Attempt results are attributed only to the matching claim of a
completed dispatch; the last case result is presented independently.

## Rejudge announcements and settlement

`judging_service/rejudge_lifecycle.py` writes problem-scoped system clarifications
and links them to rejudge events in the caller's transaction. Every actual queue
action announces its affected problems. The pending-rejudges table and the
existing fix state record which problems are still awaiting terminal judgments.
The reconciler uses `judging_service/rejudge_settlement.py` to check linked
audit members under the problem lock and write a single completion per start
and problem. Judging-data fixes use strict generation checking and defer all
balloon changes for the problem until settlement. Ordinary rejudges keep the
previous verdict for each pending member in the balloon projection. Both
settlement paths use the shared balloon reconciler. Verdict overrides invoke it
in their own transaction.

`clarification_service/announcements.py` builds both manual and system
announcements. System messages are answered, public, problem-scoped, and
authorless. They use the usual per-team unread/read markers. The event log keeps
the requester's identity for public history. Manual role and timing checks
continue to apply to human-authored announcements.

`contest_backup_service/rejudge_state.py` validates and remaps event,
announcement, and pending-work links in format 10 archives.
