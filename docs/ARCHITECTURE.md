# NOCA Architecture Overview

This document is the entry point to NOCA's architecture. It describes the
runtime modules, what each one owns, how they communicate across the
infrastructure boundary, how the code is laid out as a uv workspace, and who
owns the database schema. The design decisions that belong to a single module
live in that module's own architecture document, listed in
[section 5](#5-per-module-architecture-documents).

Related references:
- [ARCHITECTURE_RUNTIME.md](ARCHITECTURE_RUNTIME.md) for detailed runtime architecture and operational constraints
- [autojudge/docs/AUTOJUDGE_INFRA.md](../autojudge/docs/AUTOJUDGE_INFRA.md) for worker isolation, queue protocol, and container execution details
- [DATA_FLOW_FROM_SUBMISSION_TO_VERDICT.md](DATA_FLOW_FROM_SUBMISSION_TO_VERDICT.md) for the submission lifecycle
- [JUDGE_DIAGNOSTICS.md](JUDGE_DIAGNOSTICS.md) for the per-dispatch and per-case diagnostics history of both judge modes
- [CONTEST_BACKUP_FORMAT.md](CONTEST_BACKUP_FORMAT.md) for the contest
  backup/restore ZIP format (version 6, the only version restored) and fidelity notes
- [Interactive validator guide](custom-validator/INTERACTIVE_VALIDATOR.md) for
  authoring, exit codes, and applicable limits
- [Output checker validator](custom-validator/OUTPUT_CHECKER_VALIDATOR.md)
  for the non-interactive output-checker strategy: the validator source and language are stored and validated. The autojudge runs the
  active checker after the contestant in every judging workflow, keeping its
  bounded attempt diagnostics (#381, #8)
- [FASTAPI_FLASH.md](FASTAPI_FLASH.md) for the flash-message pattern used in the web and arena modules
- [web/docs/ROUTES.md](../web/docs/ROUTES.md) and [web/docs/SERVICES.md](../web/docs/SERVICES.md) for web-layer responsibilities
- [Checker test-case data](custom-validator/OUTPUT_CHECKER_VALIDATOR.md#reference-output-contract)
  defines the public sample output and optional private reference shared by
  Web, Arena, and Autojudge.
- [SHARED_SERVICES.md](SHARED_SERVICES.md) for cross-module shared services (email, network, image, Valkey, locks)
- [VALKEY_CACHING.md](VALKEY_CACHING.md) for the Valkey entries written to avoid expensive recomputation

## 1. High-level design

NOCA is split into ten main runtime modules:

- `web/`: the FastAPI application that serves HTML pages, handles authentication, enforces authorization, manages contests/problems/users, and creates judging work
- `autojudge/`: the asynchronous judge worker that consumes queued judgments, compiles and runs submissions inside containers, and writes results back
- `arena/`: the FastAPI application that serves the Arena platform, with its own user identity domain, OTP-protected accounts, and login history
- `rating/`: the single-replica Arena rating worker that snapshots newly closed
  problem sets, periodically recomputes problem difficulty, user scores, and
  affiliation ratings, and publishes the next-cycle timestamp to Valkey for the
  Arena footer. The worker also owns the cached solver and favorite counts read
  by the Arena catalogue and admin problem list, their ordering, and
  Previous/Next navigation; these share the AC-rate snapshot (see [rating architecture](ARCHITECTURE_RATING.md#problem-difficulty))
- `aiassistant/`: the Arena AI review worker that dequeues AI review jobs,
  uses the OpenAI Responses API for user-key reviews, uses the OpenAI Batch API
  for platform-key reviews, and stores feedback in the database
- `mailer/`: the single-replica outbound-email worker that drains the Valkey
  mail queue the Web and Arena processes fill with fully rendered messages and
  delivers them through the configured provider at the deployment's own pace
  (a global ceiling, plus a per-`rate_key` sub-limit such as one per class)
- `renderer/`: the PDF renderer worker that turns spooled Markdown jobs into A4
  PDFs in headless Chromium, running the shared `noca-markdown.js` pipeline;
  its consumers are Web contest problem booklets and report PDFs, and Arena
  problem printing
- `similarity/`: the domain-neutral similarity engine that compares submitted
  sources with a pinned Dolos CLI and returns the best score per participant
  pair and problem, plus the Arena source that finds closed problem sets in
  PostgreSQL, loads their submissions and publishes the results atomically.
  Reading those results (recurrence across problems, groups, reading
  parameters) is not here but in `shared/services/similarity_reading/`, pure
  functions for Arena and later Web to call. `similarity/` also runs as the
  single-replica `noca-similarity` worker: it polls PostgreSQL for closed,
  snapshotted problem sets, analyses one at a time and publishes the result;
  no queue or Valkey message finds work, and Valkey carries presence and the
  pause nudge only
- `healthmonitor/`: the public health-monitoring FastAPI server that probes the
  other modules through their Valkey worker-presence keys and renders a 30-day
  uptime heatmap dashboard with live per-service statuses
- `animator/`: the standalone FastAPI presentation runtime (default port 8003) that reads
  PostgreSQL and Valkey directly to serve a live scoreboard and post-freeze reveal
  ceremony; it reuses the shared scoreboard projection and never imports `web`
- `landingpage/`: a standalone Caddy-served entry point (default internal port
  8080) that presents the NOCA environment and links to the configured Web,
  Arena, Animator, and Health Monitor deployments without using Python,
  PostgreSQL, or Valkey

Those modules are intentionally separated. The web app owns contest-admin
workflows; the autojudge owns untrusted-code execution and verdict production;
the arena owns public participant registration and authentication; the rating
worker owns closed-set snapshotting and periodic rating recomputation cycles so
they run exactly once regardless of how many Arena replicas are deployed; the
aiassistant worker owns
external AI provider calls and cost recording; the mailer owns every
conversation with the email provider, so no HTTP process blocks on SMTP and the
deployment's sending rate is set in exactly one place; the renderer owns the
only browser in NOCA, over author-supplied content, holding no database
credentials and reaching no network; the health monitor owns
availability observation and uptime history without participating in any
business workflow; the animator owns public scoreboard and reveal presentation,
reading the shared schema directly through SQLAlchemy Core; the landing page
owns only public navigation into an environment and has no data-plane access.

Both public scoreboards (Web and animator) use the shared submission-time freeze
rule for visible results. Earlier submissions can still receive verdicts during
full silence. On the Animator, an unsolved cell with a post-freeze submission
shows `?` until final release.
Private team Submissions and dashboard results use the later `stop_answers_after`
submission deadline. An ended contest's final release reveals all results.
Web caches include phase, scoring policy, and the shared result generation;
cache loss does not change visibility.

Between them there is one important shared module:

- `shared/`: cross-module source of truth for database schema, enums, queue payloads, language registry helpers, logging, and shared services

The shared language registry includes independent CPython (`python3`) and PyPy
(`pypy3`) runtimes. Web and Arena select them through the same persisted language
rows the judge consumes. Their editor modes are both Python; their images,
versions, and per-language limits remain separate. Language SVG URLs are resolved
by `shared/language_icons.py`, including PyPy's custom locally served artwork.

Web and Animator read the same public rejudge history from PostgreSQL. Web
records the event and team announcement in the action's transaction. Animator
uses the committed log to refresh its scoreboard and rebuild stored reveal
ceremonies after a rejudge finishes. The shared readers apply the same event
visibility on both surfaces.

## 2. Main architectural boundary

`web`, `autojudge`, and `arena` do not call each other directly through Python imports or HTTP APIs. They collaborate through infrastructure boundaries:

- PostgreSQL
- Valkey
- Shared filesystem directories

This keeps the judge isolated from the web process and makes each side independently scalable and easier to harden.
Durable Arena notifications follow this same boundary: worker-side producers
insert rows in PostgreSQL through shared schema and service helpers, and the
Arena HTTP process owns user-facing display and read state.

Outbound email crosses the same boundary, and the `mailer` worker is the only
process in NOCA that talks to a mail provider. The Web and Arena HTTP processes
hold no SMTP settings at all. Each producer owns a catalogue under its
`email_templates/` package, while `shared/services/email_templates/` owns the
constrained `{name}` grammar, TOML loading, validation, and one-pass
substitution. Subjects and plain-text bodies are packaged together, and the
producer resolves all branching and placeholders before handing the fully
formed message to the shared `EmailService`,
which charges the acting user's per-actor budget and pushes a `MailJob` onto the
Valkey mail queue (`mail:queue:*`, `mail:job:{id}` with a TTL). The worker
delivers it at the deployment's own pace, with retries -- or, with sending
disabled, logs it, which is what a development install runs. That enqueue is
the one Valkey write that is never buffered through an outage: a rendered
message has no database row to recover from, so an unreachable queue is
reported to the caller as "not sent" rather than accepted. Because a deployment
without a mailer would accept mail it never delivers, Web and Arena refuse to
start until a mailer has published its presence (`wait_for_mailer`, bounded by
`NOCA_STARTUP_TIMEOUT_SECONDS`); that is a startup dependency only -- a send
never checks mailer liveness, so a mailer restart refuses no request. See
[SHARED_SERVICES.md](SHARED_SERVICES.md) for the contract and the budget's
fail-open rule.

That wording is deployment-changeable without a rebuild. Web and Arena read
optional TOML overrides from `NOCA_EMAIL_TEMPLATE_OVERRIDE_DIR`, one namespace
per module, mounted into those two processes only -- the mailer receives
messages that are already rendered and needs no such mount. Neither process
ever writes to that mount itself; the sample compose stack mounts it
read-write only so `scripts/validate_email_templates.py --export`, baked into
both images, can seed it from inside a running container with no repository
checkout. An operator who wants that guaranteed at the filesystem level, not
just by the code's own behavior, can mount it `:ro` instead and export from a
host checkout.

The asymmetry that matters is between start and run: the tree is validated
before a process serves traffic and any error refuses the start, because that
is the one check every replica performs identically on the same tree, while an edit
published under a running process that does not validate is logged and the last
valid version keeps sending. That retained version is per process, so replicas
can disagree until the file is fixed -- which is why publication is an atomic
rename and every replica mounts the same directory. See
[SHARED_SERVICES.md](SHARED_SERVICES.md).

Web UberAdmins and Arena admins can inspect that process-local effective state
through read-only email-template pages. Each page renders the existing module
registry with only catalogue-declared sample values, then reports the source,
baseline metadata, and retained runtime diagnostic the serving process already
holds. These pages never parse, validate, or write the host-managed directory,
so deployment operators remain responsible for publishing overrides and the
mailer's boundary remains unchanged.

Problem authoring templates follow the same override lifecycle with one
difference: Web and Arena read a **single** tree,
`NOCA_PROBLEM_TEMPLATE_OVERRIDE_DIR`, with no module namespaces, because an
authoring convention does not depend on where a problem is created. The
packaged defaults live in `shared/problem_template/` and the registry, override
source, and unedited-starter rule in `shared/services/problem_templates/`. Both
modules show the guidelines before the validation strategy is chosen, open a
new problem's editor with the statement and editorial starters, and refuse to
save either field while it still equals a starter. The generic override
bookkeeping both trees use is `shared/services/override_files.py`. See
[SHARED_SERVICES.md](SHARED_SERVICES.md) and [CONFIG.md](CONFIG.md).

PDF rendering crosses the same boundary, with the bytes kept off Valkey. A
producer (Web or Arena) normalizes what it wants printed into a job directory
under `NOCA_SPOOL_DIR`, named by a content hash, and pushes only that hash onto
`render:queue:pending`. The `renderer` worker prints the job in headless
Chromium and publishes the PDF to the same spool's cache under the same hash.
The spool is a shared-filesystem root of its own, apart from the problem
storage roots: it holds only derived, disposable data, and the renderer mounts
nothing else. The renderer holds no database credentials and knows nothing
about the schema, so each producer does its own reading and normalizing. See
[ARCHITECTURE_RENDERER.md](ARCHITECTURE_RENDERER.md).

User online-presence (the green dot on avatars) lives entirely on the Valkey
side of the boundary: the shared `user_presence` service writes a short-TTL live
key per user and reads presence in batch, best-effort with no database writes, so
a Valkey outage simply shows everyone as offline.

Authenticated worker pause/resume follows the boundary too. The Arena admin can
pause or resume the queue-consuming workers (autojudge, aiassistant, mailer,
similarity; rating and renderer are always-on) from the dashboard. PostgreSQL is the authoritative, monotonic source
of truth (`arena_worker_pause_state`); the Arena route commits the pause-state
bump and an `arena_worker_command_audit` row before publishing a signed
`HMAC-SHA256` command over Valkey. That command is only an authenticated *nudge*:
each worker derives its paused state solely from committed PG rows and treats the
command as a trigger to reconcile now, so a replayed, forged, raced, or
undelivered command can never advance state on its own (workers reconcile from PG
every poll and at startup). See [SHARED_SERVICES.md](SHARED_SERVICES.md) for the
trust and ordering model.

Long-lived Server-Sent-Events connections are bounded across the same boundary.
Every SSE route in Web, Arena, and the animator holds a slot in a Valkey-backed
connection lease (`shared/services/sse_connection_limit.py`): one gauge per
module bucket and client IP, plus one per authenticated user on the Web runs
stream and both Arena streams, taken before the handler runs and released when
the client disconnects, with a TTL that the open connection renews so only a
crashed process can leak a slot. The lease fails open -- a Valkey outage never
refuses a stream -- and the animator adds a per-process ceiling that needs no
Valkey at all. See [SHARED_SERVICES.md](SHARED_SERVICES.md).

Runtime isolation:

The PostgreSQL boundary also makes Arena and Contest judge recovery durable. Valkey owns the
live claim and stale deadline, while PostgreSQL owns the attempt budget, retry
deadline, and operator hold. If either service restarts, reconciliation rebuilds
only judgments that PostgreSQL still permits; held judgments cannot be silently
resurrected from missing queue state.
Contest judgments also record progress using database wall time, under the
same row lock as their hold decisions. Exhausted, abandoned attempts therefore
converge to hold even if their worker and all Valkey state are lost together.

- **web**: FastAPI server with async database and Valkey connections, serving HTTP requests (default port 8000)
- **autojudge**: Independent async worker process with fixed-width concurrency, processing judge jobs
- **arena**: FastAPI server with async database and Valkey connections, serving the Arena platform (default port 8001)
- **rating**: Independent single-replica async worker running the Arena rating recomputation loops
- **aiassistant**: Independent async worker dequeuing AI review jobs from
  Valkey, calling the OpenAI Responses API for synchronous reviews (personal
  key, or immediate platform-key reviews paid with extra credits), and polling
  OpenAI Batch API jobs for batch platform-key reviews. Each review request is a
  row in `arena_ai_review_requests` that freezes its mode, key origin and charge
- **mailer**: Independent single-replica async worker draining the Valkey mail
  queue and delivering through SMTP off any request path; pausable from the
  Arena dashboard like the other queue consumers
- **similarity**: Independent single-replica async worker that finds due
  problem sets by polling PostgreSQL (no queue), runs the pinned Dolos CLI in
  its own image and publishes results atomically; pausable from the Arena
  dashboard, and not required by any other service: without it a closed list
  simply stays awaiting analysis
- **renderer**: Independent async worker with a Valkey connection and the render
  spool only (no database, no HTTP surface), keeping one headless Chromium for
  its lifetime; several replicas may share one queue
- **healthmonitor**: FastAPI server with a Valkey connection only (no database),
  serving the public uptime dashboard (default port 8002)
- **animator**: FastAPI server with async database (SQLAlchemy Core) and Valkey
  connections, serving the public live scoreboard and reveal presentation (default port 8003).
  Publishes a presence-only `WorkerClass.ANIMATOR` heartbeat from its lifespan, so
  the health monitor shows it as its own service
- **landingpage**: Caddy static-file and template server with no database,
  Valkey, Python, or Node.js runtime (default internal port 8080)
- No Python imports between modules; all communication goes through infrastructure

Web and Arena share the test-case explanation editor and its local-only
Markdown validator. Each pending case owns an independent editor, synchronized
through its own form control. Saves and package imports validate explanations
before changing case data; previews and PDFs reuse the shared Markdown pipeline.
See [shared architecture](ARCHITECTURE_SHARED.md#test-case-explanations).

## 3. uv workspace and package layout

The repository root is a non-package uv workspace defined by `pyproject.toml`.
It provides shared development tooling and resolves these workspace packages:

- `noca-shared` from `shared/`
- `noca-web` from `web/`
- `noca-arena` from `arena/`
- `noca-autojudge` from `autojudge/`
- `noca-rating` from `rating/`
- `noca-aiassistant` from `aiassistant/`
- `noca-healthmonitor` from `healthmonitor/`
- `noca-animator` from `animator/`
- `noca-mailer` from `mailer/`
- `noca-renderer` from `renderer/`
- `noca-similarity` from `similarity/`

Each runtime module has its own `pyproject.toml`, build metadata, dependency list, and console script.
`noca-similarity` depends on `noca-shared` for the Arena schema; its engine and loop import nothing
outside the standard library. The runtime entrypoints are:

- `uv run noca-web`
- `uv run noca-arena`
- `uv run noca-autojudge`
- `uv run noca-rating`
- `uv run noca-aiassistant`
- `uv run noca-healthmonitor`
- `uv run noca-animator`
- `uv run noca-mailer`
- `uv run noca-renderer`
- `uv run noca-similarity` (needs the Dolos CLI that only the image carries)

The module packages use Hatchling `dev-mode-dirs = [".."]` and `packages = ["."]`
so workspace installs are true live editable installs. Console scripts resolve
`web`, `arena`, `shared`, `autojudge`, `rating`, `aiassistant`,
`healthmonitor`, `animator`, `mailer`, `renderer`, and `similarity` from the repository workspace rather than copied
package directories in the virtual environment.

The runtime packages depend on `noca-shared` through the uv workspace source
mapping. This keeps shared schema and service contracts importable without
turning the root project into an installable Python package.

The `landingpage/` module is intentionally not a workspace package. Its
container copies the Caddy configuration, the HTML page and its static assets,
the startup validator, and the two product illustrations owned by `web/` and
`arena/`. It also imports the shared font stylesheet and the Public Sans, Inter,
and IBM Plex Mono files from the internal `assets-base` build stage, so the
landing page renders in the same typefaces as every other NOCA surface without
depending on a CDN. It runs no Python and no Node.js.

## 4. Data model and schema ownership

PostgreSQL is the system of record. The web, arena, and autojudge modules access
it through SQLAlchemy with async drivers.

Schema ownership is centralized in `shared/db_schema/`:

- `shared/db_schema/` (package) defines the physical SQLAlchemy Core tables
- `web/database.py` binds the web ORM base metadata to that shared metadata
- `arena/database.py` binds the arena ORM base metadata to that shared metadata
- `autojudge/db/` package uses the same shared tables directly through SQLAlchemy Core queries

Alembic migrations target `shared.db_schema.metadata`, so the migration environment
is independent of the `web`, `arena`, and `autojudge` runtime modules. Schema
stewardship is limited to the independently-deployable HTTP front doors: the `web`
and `arena` container entrypoints run `scripts/run_migrations.py` (`alembic upgrade
head` under a PostgreSQL advisory lock that serializes concurrent attempts), so a
Web-only or Arena-only install can still bring the schema to head on its own. The
worker and presentation containers (`autojudge`, `rating`, `aiassistant`,
`mailer`, `similarity`, `animator`) are pure schema consumers:
their entrypoints instead run `scripts/wait_for_migrations.py`, which blocks until
`alembic_version` is at or ahead of the head revision the worker image expects (a
revision the image does not recognize counts as "ahead", i.e. newer than the
worker). This keeps a mismatched worker image from driving the schema during a
rolling deploy. The optional `NOCA_WAIT_FOR_MIGRATIONS_TIMEOUT` (seconds, default
300) bounds that wait. The `renderer` is neither: it has no database
connection, so it runs no migration wait and only waits for Valkey at startup.

That guard is one-directional, and the asymmetry decides how a release is
deployed. It stops a *new* worker from running against a database that has not
caught up, but nothing stops an *old* worker from running against one that has
gone past it -- a revision the image does not recognize counts as "ahead", so the
worker proceeds. That is harmless for a migration that only adds structure, and
unsafe for one that changes what an existing value *means*: the old image keeps
reading the column under the old rule. Revision `202609070001`, which redefined
`problem_language_limits.time_limit_ms` as a per-run limit, is the worked
example -- an old judge would have divided every multi-repetition budget by its
repetition count. A migration of that kind is deployed by pausing the queue
consumers from the Arena dashboard, migrating through `web`/`arena`, rolling the
worker images, and resuming; the migration's own docstring is where that
requirement is recorded for the next reader.

The web module adds application-specific ORM behavior on top of the shared tables:
relationships, computed properties, hybrid properties, model hooks, and invariants.
The autojudge intentionally does not depend on those ORM hooks. It reads and writes
only the shared schema plus its own focused worker-side data access layer.

Table-level decisions are documented with the module that owns the tables and
the reasoning behind them:

- The cross-domain problem model (stored validation strategy, the
  validator-row strategy copy, the two
  generation counters, editorials, test-case storage, packages, and the
  import and edit durability rules), the platform announcement board,
  `security_events`, and the HTTP hardening every server installs are in
  [ARCHITECTURE_SHARED.md](ARCHITECTURE_SHARED.md).
- Test-case publication crosses the Web/Arena-to-autojudge boundary. Web and
  Arena publish a problem's test cases under `FOR UPDATE` on its row, with a
  journaled whole-directory swap. The autojudge reads one snapshot per dispatch
  under `FOR KEY SHARE` on the same row, and skips a problem whose edit journal
  is unresolved. A running job keeps its in-memory copy whatever is published
  afterwards. Web and Arena preserve the snapshot ordinal on their judgment
  results when a case is deleted and its foreign key becomes null. After a Web
  contest starts, an edit to judging data supersedes all current judgments for
  the problem. Web commits the new artifact generation and the replacement jobs
  together. Autojudge records that generation against the owning attempt.
  Web and Animator use current-generation verdicts when reading contest results.
  An edit journal the judge cannot read stops judging of the problem it names, or
  of every problem of its domain when it names none, and a journal directory it
  cannot list stops the whole domain, until an operator repairs or removes the
  cause. See
  [ARCHITECTURE_AUTOJUDGE.md](ARCHITECTURE_AUTOJUDGE.md#job-local-test-case-snapshot).
  The download routes added for output-checker references (#13) -- public
  sample input/output and the owner reference download, in both modules --
  read the same way: `FOR KEY SHARE` on the row, access decided again from
  fresh rows, the journal fence, then the open
  (`shared/services/locked_testcase_reads.py`); the reference upload and
  removal likewise recheck their guard once they hold the row lock. Public
  HTML sample pages, standalone print views, multi-problem booklets, Arena
  PDFs, public problem/sample archives (and their cache), and owner edit forms
  also read under the problem lock and edit-journal fence (#393) via a
  single-connection Core savepoint (`locked_problem_connection`) rolled back
  on exit so the row lock releases immediately without expiring caller ORM
  objects; archive snapshots take `FOR SHARE` so non-key metadata updates
  cannot split the recorded generation from the exported content, and the
  export cache verifies snapshot provenance and pins the served inode
  (`shared/services/locked_archive_snapshot.py`,
  `shared/services/problem_export_cache.py`, `shared/services/pinned_file.py`).
  Web also fences test data reads in contest backups.
- Contest-side tables and workflows (`users_media`, `contest_languages`,
  clarification read state, problem-set release, contest backups, permanent
  contest removal, and the non-scoring solution-test tables) are in
  [ARCHITECTURE_WEB.md](ARCHITECTURE_WEB.md).
- Rollback-safe destructive filesystem work in Web contest removal and Arena
  problem deletion shares `shared/services/file_quarantine.py`. Domain services
  discover and validate their own paths; the shared primitive only moves,
  restores, or finalizes already-approved targets after the database outcome.
- Arena identity, parental consent, the age shield, permanent account deletion,
  avatars, signup reputation, Google identities, required announcements, the
  per-class notice board (including its email outbox and dispatcher), and the worker pause tables are in
  [ARCHITECTURE_ARENA.md](ARCHITECTURE_ARENA.md). Deletion coordinates Arena,
  rating, autojudge, and AI assistant database writes through the shared
  account-lifecycle locks.
- Badges, the difficulty histogram, and the author's difficulty estimate are
  in [ARCHITECTURE_RATING.md](ARCHITECTURE_RATING.md).
- The animator gate, medal cutoffs, and operator secrets are in
  [ARCHITECTURE_ANIMATOR.md](ARCHITECTURE_ANIMATOR.md).
- The judge diagnostics history (`judge_dispatches`, `judge_case_attempts`)
  is written by the autojudge and read by the Web and Arena admin pages. Web
  and Arena each run the shared retention loop over the owners they produce:
  Web prunes Contest judgments and solution tests, Arena prunes Arena
  judgments. The loop deletes an owner's whole history once it has finished
  and its latest dispatch is older than `NOCA_JUDGE_DIAGNOSTICS_RETENTION_DAYS`.
  The rule, the replica lock and the shared owner-row lock are in
  [JUDGE_DIAGNOSTICS.md](JUDGE_DIAGNOSTICS.md#retention-and-write-cost).

## 5. Per-module architecture documents

Every runtime module, and the `shared/` contract layer, has an architecture
document of its own. This overview is the place for anything that spans
modules -- the boundary, the workspace, schema ownership -- and a decision that
belongs to one module belongs in that module's document, so a change to how a
module works updates the module document and a change to how modules relate
updates this one.

- [ARCHITECTURE_WEB.md](ARCHITECTURE_WEB.md) -- the contest administration and
  participant application: authentication, team session binding, contest-side
  tables, problem-set release, backups, permanent removal, and non-scoring
  solution tests
- [ARCHITECTURE_AUTOJUDGE.md](ARCHITECTURE_AUTOJUDGE.md) -- the sandboxed judge
  worker and where its execution details are documented
- [ARCHITECTURE_ARENA.md](ARCHITECTURE_ARENA.md) -- the public Arena platform:
  default-deny access, identity and the age shield, parental consent, Google
  sign-in, required announcements, the class notice board, and the worker
  pause tables
- [ARCHITECTURE_RATING.md](ARCHITECTURE_RATING.md) -- the single-replica rating
  worker, badges, and problem difficulty
- [ARCHITECTURE_AIASSISTANT.md](ARCHITECTURE_AIASSISTANT.md) -- the AI review
  worker and its batch, reaper, and reconciler loops
- [ARCHITECTURE_MAILER.md](ARCHITECTURE_MAILER.md) -- the outbound-email worker
  and the mail queue it drains
- [ARCHITECTURE_RENDERER.md](ARCHITECTURE_RENDERER.md) -- the PDF renderer
  worker, its render spool and queue, and its network isolation
- [ARCHITECTURE_SIMILARITY.md](ARCHITECTURE_SIMILARITY.md) -- the similarity
  engine: its neutral contract, the validated Dolos behaviour, and its failures
- [ARCHITECTURE_HEALTHMONITOR.md](ARCHITECTURE_HEALTHMONITOR.md) -- the public
  uptime dashboard, its prober, and its amplification guards
- [ARCHITECTURE_ANIMATOR.md](ARCHITECTURE_ANIMATOR.md) -- the live scoreboard
  and reveal ceremony: feeds, event stream, ceremony state, and operator control
- [ARCHITECTURE_LANDINGPAGE.md](ARCHITECTURE_LANDINGPAGE.md) -- the Caddy-served
  environment entry point
- [ARCHITECTURE_SHARED.md](ARCHITECTURE_SHARED.md) -- the contracts both domains
  share: the problem model and its durability rules, interactive validators and
  sample interactions, the announcement board, security auditing, and the HTTP
  hardening every server installs

## 6. Summary

NOCA is a ten-process contest platform:

- `web` manages contest and business workflows (default port 8000)
- `autojudge` manages sandboxed compilation and execution
- `arena` manages the public Arena participant platform (default port 8001)
- `rating` manages the single-replica Arena rating recomputation cycles
- `aiassistant` manages the Arena AI code review pipeline (OpenAI Responses API
  and Batch API)
- `mailer` manages outbound email delivery, at the deployment's pace, off every request path
- `renderer` renders Markdown to A4 PDF for the other modules, off every request path
- `healthmonitor` manages the public uptime dashboard (default port 8002)
- `animator` manages the public live scoreboard and reveal presentation (default port 8003)
- `landingpage` serves the environment entry point and public module links
  (default internal port 8080)
- `shared` defines the common contract between them

The architecture is built around separation of concerns, a shared PostgreSQL schema
contract, lightweight Valkey coordination, shared problem/testcase storage,
server-rendered FastAPI pages with flash-based feedback, role-based access control
with strict contest scoping, and background reapers for asynchronous processing.
