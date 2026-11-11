# NOCA - Next Online Contest Administrator

NOCA is an ecosystem for competitive programming. It combines two independent
products: **Contest**, for organizing and running ICPC-style competitions, and
**Arena**, a free-to-use training environment. Both products use the same
AutoJudge infrastructure for compiling submissions and running them against
problem test cases.

Contest and Arena can run together or as separate deployments. Arena also has
optional Rating and AI Assistant workers for ratings, statistics, badges, and
submission feedback. Contest can add the optional Animator presentation runtime
for a live scoreboard and site-aware, post-freeze reveal ceremonies.

# Project structure

NOCA is a `uv` workspace. Each runtime module is an independent package, while
`shared` contains the contracts and services that the modules use in common.

```text
noca/
|-- web/                    # Contest FastAPI application
|   |-- routes/             # HTTP endpoints
|   |-- services/           # Contest business logic
|   |-- models/             # Contest ORM models
|   |-- template/           # Jinja templates
|   `-- static/             # Contest CSS, JavaScript, and images
|-- arena/                  # Arena FastAPI application
|   |-- routes/             # HTTP endpoints
|   |-- services/           # Arena business logic
|   |-- models/             # Arena ORM models
|   |-- template/           # Jinja templates
|   `-- static/             # Arena CSS, JavaScript, and images
|-- autojudge/              # Compilation and execution worker
|-- rating/                 # Arena rating, statistics, and badge worker
|-- aiassistant/            # Arena AI review worker
|-- mailer/                 # Outbound-email worker (the only mail sender)
|-- renderer/               # Markdown-to-A4-PDF worker (headless Chromium)
|-- similarity/             # Source-code similarity engine (pinned Dolos CLI)
|-- healthmonitor/          # Public health-monitoring server
|-- animator/               # Contest live scoreboard and reveal runtime
|   |-- routes/             # HTTP endpoints
|   |-- services/           # Animator business logic
|   |-- models/             # Animator ORM models
|   |-- template/           # Jinja templates
|   `-- static/             # Animator CSS, JavaScript, and images
|-- landingpage/            # Standalone Caddy-served environment entry point
|-- shared/                 # Shared schemas, services, assets, and contracts
|   |-- db_schema/          # SQLAlchemy Core table definitions
|   |-- services/           # Cross-module services
|   |-- static/             # Shared browser assets
|   `-- template/           # Shared Jinja templates
|-- containers/             # Application and judge image definitions
|-- migrations/             # Alembic database migrations
|-- scripts/                # Bootstrap, maintenance, and diagnostic tools
|-- tests/                  # Test suite for all workspace packages
|-- docs/                   # System-wide architecture and operations docs
|-- web/docs/               # Contest route and service references
|-- arena/docs/             # Arena route and service references
|-- docker-compose.yml.sample
`-- pyproject.toml          # Workspace and development tool configuration
```

## Modules

The runtime is composed of five user-facing applications, six workers, and
one shared library. Arrows in the following figure show logical dependencies and
workflows, not direct imports between runtime applications. Mailer, Health
Monitor, and Landing Page are omitted from the figure to keep the submission
flow legible; Similarity is drawn apart because it reads PostgreSQL and
exchanges no job messages with the other workers.
The Health Monitor observes runtime presence without joining a business
workflow. Animator reads Contest data from PostgreSQL, consumes live Valkey
events, and imports only shared contracts and services. The Landing Page has no
data-plane dependency; it links browsers to the configured public applications.
Similarity is a single-replica worker that drives an engine with a pinned
Dolos CLI: it polls PostgreSQL for closed problem sets through an Arena source
and stores the results there. Nothing else depends on it.

```text

 ┌──────────────────────────────────────────────────────────────────────────────┐
 │                  Shared (shared ws) contracts and services                   │
 └┬──────┬────────────┬─────────────┬──────────┬──────────────┬────────────┬────┘
  │ ┌────▼─────┐ ┌────▼─────┐       │     ┌────▼─────┐   ┌────▼─────┐      │
  │ │ Animator │ │ Contest  │       │     │  Arena   │   │  Rating  │      │
  │ └────▲─────┘ └─┬─┬───┬──┘       │     └────┬─┬─▲─┘   └────┬─────┘      │
  │      └─────────┘ │   │          │          │ │ └──────────┘            │
  │  contest data    │   │          │          │ │   ratings, statistics   │
  │                  │   │          │          │ │   and badges            │
  │  submission and  │   │ PDF jobs │ PDF jobs │ │                    ┌────▼─────┐
  │  profiling jobs  │   │          │          │ │                    │    AI    │
  │                  │   │          │          │ ├── review jobs ─────► Assistant│
  │                  │   │          │          │ │                    └────┬─────┘
  │ ┌───────────┐    │   │     ┌────▼──────┐   │ │  Responses & Batch APIs │
  └─► AutoJudge ◄────┘   └─────►  Renderer ◄───┘ │                         │
    └────▲──────┘              └───────────┘     │                    ┌────▼─────┐
         │                                       │                    │  OpenAI  │
         └──────────── submission jobs ──────────┘                    │    API   │
                                                                      └──────────┘

    ┌───────────────────┐
    │    Similarity     │
    │ polls PostgreSQL  │
    └───────────────────┘
```

The modules and their entry points are:

| Workspace | Package | Entrypoint | Responsibility |
| --- | --- | --- | --- |
| `web/` | `noca-web` | `uv run noca-web` | Contest application |
| `arena/` | `noca-arena` | `uv run noca-arena` | Arena application |
| `autojudge/` | `noca-autojudge` | `uv run noca-autojudge` | Shared judge worker |
| `rating/` | `noca-rating` | `uv run noca-rating` | Arena rating worker |
| `aiassistant/` | `noca-aiassistant` | `uv run noca-aiassistant` | Arena AI review worker |
| `mailer/` | `noca-mailer` | `uv run noca-mailer` | Outbound-email worker: drains the mail queue Web and Arena fill; the only process that talks to a mail provider |
| `renderer/` | `noca-renderer` | `uv run noca-renderer` | PDF renderer worker: prints spooled Markdown jobs to A4 in headless Chromium, for Contest booklets and reports and Arena problem printing |
| `healthmonitor/` | `noca-healthmonitor` | `uv run noca-healthmonitor` | Public health-monitoring server |
| `animator/` | `noca-animator` | `uv run noca-animator` | Live scoreboard and reveal presentation runtime |
| `similarity/` | `noca-similarity` | `uv run noca-similarity` | Code-similarity worker: polls PostgreSQL for closed problem sets, runs the pinned Dolos CLI through a domain-neutral engine and publishes the best score per participant pair and problem atomically; run one replica, and note that Dolos (Node) is in its container image only |
| `landingpage/` | Container only | `./containers/build.sh landingpage` | Standalone environment landing page |
| `shared/` | `noca-shared` | Library only | Shared contracts and services |

`landingpage` deliberately stays outside the `uv` workspace. Its runtime is the
official Caddy image plus static files, so it has no Python or Node.js dependency.

## Module relationships

Runtime modules don't import code from one another. They coordinate through
shared infrastructure and import only the `shared` package for common schemas,
enumerations, queue payloads, and services.

- **PostgreSQL is authoritative.** It stores identities, contests, problems,
  submissions, immutable judgment attempts, results, ratings, AI reviews,
  notifications, worker pause state, and other durable application data.
- **Valkey provides cache and synchronization.** It carries judge and AI work
  queues, idempotency locks, short-lived coordination state, cache entries,
  worker presence, and signed worker-control notifications. Durable state is
  reconciled from PostgreSQL when queue delivery is interrupted.
- **The shared filesystem stores problem data.** Contest statements and test
  cases are stored in configured directories. Test cases use separate
  `contest/` and `arena/` namespaces and are shared with AutoJudge. The test-case
  root must support **atomic same-directory renames**: that is how an editor save
  promotes its staged files and how a failed save puts the originals back.
  Hardlinks are used when the filesystem supports them, so staging a change costs
  a link per case rather than a copy of the whole problem; where they are
  unavailable the code falls back to copying and logs it once, which is slower on
  large problems but otherwise identical.
- **Docker provides the execution boundary.** AutoJudge manages language
  containers through the Docker daemon. Contest and Arena never execute
  submitted code in their application processes.
- **OpenAI is optional.** Only AI Assistant calls the OpenAI API, and Arena
  remains usable when the worker or API is unavailable.
- **Animator is an independent presentation runtime.** It reads authoritative
  Contest data from PostgreSQL, consumes live update signals from Valkey, and
  reuses the shared scoreboard projection without importing `web`.

This separation lets you deploy and scale the user-facing applications and
workers independently while keeping durable transitions auditable.

## Contest

Contest is the `web` workspace. It organizes and runs programming competitions,
including ICPC-style events, with contest-scoped users, roles, problems,
submissions, clarifications, operational tasks, and scoreboards.

Its main features include:

- Support for every active language in the shared NOCA language registry. The
  built-in registry currently defines 22 languages.
- Multiple concurrent contests with isolated users, problems, schedules,
  rules, and scoreboards.
- Contest-scoped role-based access control for administrators, judges, staff,
  teams, and read-only users.
- Automatic judging or a human-confirmation workflow, with rejudging and chief
  judge overrides.
- Live, frozen, and final scoreboards, plus contest reports and analytics.
- Multi-site organization for teams, staff, and event logistics.
- CSV and JSON user import and export.
- Import and export of NOCA-compatible problem packages.
- PDF and Markdown problem statements with math, Mermaid and Graphviz support.
- An online test case editor and ZIP-based test case management.
- Auto-Limit profiling of reference solutions to calculate per-language time,
  memory, process, and output limits.
- Per-contest language selection and problem limits.
- Clarification, balloon, print, and SOS task workflows.
- Submission and verdict audit trails without executing untrusted code in the
  web process.
- A platform announcement board for deployment-wide notices, published by
  uberadmins and readable without an account.

See the [architecture overview](docs/ARCHITECTURE.md),
[Contest routes](web/docs/ROUTES.md), and
[Contest services](web/docs/SERVICES.md) for implementation details.

## Animator

Animator is the optional `animator` workspace for live Contest presentation. It
is a native NOCA FastAPI runtime, not an integration with
`maratona-animeitor`: it reads the shared PostgreSQL schema and Valkey directly,
uses NOCA's own contest scoring rules, and serves its own frontend on port 8003
by default.

Its current capabilities include:

- A public live scoreboard for contests with `animator_enabled=true`, with the
  same non-specific `404` response for missing and disabled contests.
- Authoritative `/meta` and `/snapshot` feeds calculated through the shared
  `compute_icpc` implementation, so standings agree with Contest.
- Server-Sent Events for submissions, verdicts, scoreboard refreshes, and timer
  ticks, with bounded client queues and PostgreSQL snapshot reconciliation.
- Animated rank and problem-cell updates, a freeze-safe pending-submission
  view, session activity, balloon and first-solver artwork, and polling fallback
  when the event stream is unavailable.
- Site-aware medal cutoffs and reveal-domain services for global or per-site
  ceremonies using explicit team-to-site relationships.
- A reversible, bottom-up reveal engine whose ranking always comes from shared
  scoring, plus Valkey-backed session state with single-writer locking and
  restart recovery.

- Credential-free public reveal pages (projector and spectator feed) plus the
  authenticated operator control API, gated by the per-contest
  `animator_enabled` flag and the `NOCA_ANIMATOR_ENABLE_CONTROL` kill switch.

Contest administrators control whether the presentation feed is enabled and can
manage site medal cutoffs and scoped operator credentials. The Animator
container publishes a Valkey worker-presence heartbeat like the other runtimes,
so it appears as its own service on the health monitor's status and uptime
dashboards. It is a schema consumer, not a steward: its entrypoint waits for
`web`/`arena` to migrate rather than running migrations itself.

See the [Animator routes](animator/docs/ROUTES.md),
[Animator services](animator/docs/SERVICES.md), and
[Animator unified implementation plan](docs/noca-animator/PLANO_UNIFICADO.md)
for the current contracts and phased roadmap.

## Arena

Arena is the `arena` workspace. It is a free-to-use training environment where
users can browse problems, submit solutions, track progress, and participate in
teacher-managed classes. Arena has its own identity and authorization domain,
separate from Contest accounts.

Its main features include:

- Free self-service registration, email confirmation, password recovery, and
  optional two-factor authentication.
- Optional "Login with Google" as a second door to the same account, off by
  default. Google proves identity; two-factor authentication, the age gate, and
  the terms gate still apply, and an account is linked only from an
  already-authenticated session.
- Regular user and teacher roles. Teachers can create classes and assign
  scheduled problem sets.
- Optional class self-registration and teacher-reviewed registration requests.
- A similarity report for the responsible teacher and administrators of a
  closed problem set, opened from the problem set report: an aggregate matrix,
  groups of recurring pairs, filters (problems, threshold, minimum problems)
  kept in the URL and refreshed without reloading, a matrix per problem with
  keyboard-reachable cells, and the two compared submissions side by side.
  Scores come from stored results projected onto the current class roster; the
  report is an indication for review, not a verdict. See
  [Similarity](#similarity).
- A teacher/admin reading guide at `/help/similarity`, linked from the
  similarity report and pair screen: fictional examples explain structural
  scores, witness selection, recurring pairs, chained groups, relative color,
  and the limits of the evidence. Students cannot access the guide or its menu
  entries.
- AutoJudge-only submissions using every active language in the shared NOCA
  language registry.
- Public problem browsing, samples, statistics, and rating history.
- Interactive problems with custom validators. Arena marks these problems in
  the list and detail pages, validates uploaded validator source before
  publishing, and blocks submissions while a configured validator is not usable.
- User profiles with solved and attempted problems, submission statistics,
  rating history, affiliation, and optional public visibility.
- Leaderboards and live submission activity.
- Gamification through Capybara badges, because everybody loves capybaras.
- An LGPD/GDPR age gate that rejects registrations under age 13 and requires
  parental or legal-guardian consent for users aged 13 through 17. A guardian
  can withdraw that consent at any time through a signed link of their own.
- A minor shield over every public read path: a user aged 13 through 17, and any
  adult who has not opted in, is published under a pseudonymous username rather
  than a legal name. Every account gets such a username at signup, and it is
  what leaderboards, profiles, and search expose.
- Editorials with a per-problem release policy -- never, always, or only once
  the reader has solved the problem.
- A platform announcement board, plus announcements an administrator can require
  every user to acknowledge before continuing.
- Notifications for judging, rating, and optional AI review events.
- Administrative tools for users, affiliations, categories, problems, test
  cases, and worker status.

See the [Arena overview](arena/docs/ARENA.md),
[Arena routes](arena/docs/ROUTES.md), and
[Arena services](arena/docs/SERVICES.md) for implementation details. See
[the default token validator](docs/custom-validator/TOKEN_VALIDATOR.md) for
standard output-comparison behavior, or
[custom interactive validators](docs/custom-validator/INTERACTIVE_VALIDATOR.md)
for interactive authoring, packaging, judging, and diagnostics.

### Rating

Rating is an optional, single-replica Arena worker. It periodically derives
competitive and analytical data from authoritative Arena submission records.

The worker:

- Computes problem difficulty from accepted submissions.
- Computes user ratings and rating-history snapshots.
- Aggregates institution and affiliation ratings.
- Precomputes problem and user statistics.
- Assigns Capybara badges through incremental passes and periodic full
  reconciliation.
- Publishes scheduler metadata so Arena can display consistent update timing.

Rating isn't required to submit or judge Arena solutions, but rating,
statistics, and badge data won't update while it is stopped.

### AI Assistant

AI Assistant is an optional Arena worker that provides feedback on a user's
submission. A review request combines the problem statement, submitted source
code, and a system prompt that asks the model to guide the user without writing
the solution for them.

AI Assistant supports two API-key paths:

- **Bring your own key (BYOK):** Arena encrypts the user's OpenAI API key at
  rest. The worker processes that user's request through the OpenAI Responses
  API and stores the review immediately.
- **Platform key:** When `NOCA_AI_OPENAI_API_KEY` is configured, users without
  a personal key can use platform-funded reviews. These requests use the OpenAI
  Batch API and complete asynchronously.

The worker tracks credits, token usage, estimated cost, durable batch jobs,
notifications, stale-job recovery, and queue reconciliation. Prompt-injection
patterns in submission content are rejected before an OpenAI request is made.

See [AI Assistant](docs/AIASSISTANT.md) and the
[AI review flow](docs/AIREVIEW_FLOW.md) for the full lifecycle.

## AutoJudge

AutoJudge is the `autojudge` workspace and is shared by Contest and Arena. Each
submission is stored in PostgreSQL and queued through Valkey. One worker slot
claims the job, compiles the source when required, runs it against the problem's
test cases, and persists the judgment and test results.

Its main capabilities include:

- **Language registry:** AutoJudge uses the database-backed registry shared by
  Contest and Arena. NOCA currently ships definitions for 22 languages, and
  deployments can activate the required subset.
- **Container-based isolation:** Each submission runs in isolated Docker
  containers. `isolate` is the authoritative inner sandbox for time, memory,
  PID, and output limits, while Docker is the outer safety boundary. Languages
  can define custom compilation and execution images and commands.
- **Verdict aggregation:** The final priority is CE -> RE -> TLE -> MLE -> OLE
  -> WA -> PE -> AC, with per-test results stored alongside the final verdict.
- **Immutable submissions, mutable judgments:** Source submissions aren't
  changed. Separate judgment-attempt rows support rejudging without modifying
  the original submission.
- **Separate machine and human verdict flows:** Contest can require a judge to
  confirm a machine verdict. Arena uses machine verdicts directly.
- **Container pool:** Pre-warmed run containers per language reduce execution
  latency.
- **Auto-Limit profiling:** Dedicated priority jobs execute reference solutions
  repeatedly and persist measured per-language resource limits.
- **Stale in-flight recovery:** Startup and periodic reconciliation requeue
  non-terminal database jobs missing from Valkey, including jobs lost between a
  producer's commit and follow-up enqueue.
- **Zombie container cleanup and worker heartbeat:** Background reapers clean
  up stuck containers and publish worker liveness.
- **Fixed-width concurrency:** Each worker process runs a configured number of
  independent consumer slots.

See the [AutoJudge infrastructure reference](autojudge/docs/AUTOJUDGE_INFRA.md)
and [submission data flow](docs/DATA_FLOW_FROM_SUBMISSION_TO_VERDICT.md) for
implementation details.

### Prometheus observability

AutoJudge can expose Prometheus metrics for job processing, verdicts,
compilation, execution resources, queue depth, container-pool saturation,
recovery activity, and worker health.

Set `NOCA_JUDGE_METRICS_ENABLED=true` and configure
`NOCA_JUDGE_METRICS_PORT` for the exposition server. A minimal Prometheus scrape
job is:

```yaml
scrape_configs:
  - job_name: autojudge
    static_configs:
      - targets: ["autojudge:9101"]
```

See the `NOCA_JUDGE_METRICS_*` entries in the
[configuration reference](docs/CONFIG.md) for the complete settings.

## Similarity

Similarity is the `similarity` workspace. It measures how structurally alike
two submissions are, to support a human review of possible copying. It is an
engine, an Arena data source, a worker that runs them continuously, a shared
library that reads the stored scores, and the Arena report that presents them:
an entry beside the problem set report's student matrix, an aggregate matrix
and groups, filters kept in the URL, a matrix per problem and a side-by-side
comparison of the two stored submissions of a pair.

The engine takes neutral records (grouper, participant, problem, language,
submission, and source code) and returns, for each pair of participants and
each problem, the highest score among all their attempts, together with the two
submissions that produced it. It imports no application module and needs
neither PostgreSQL nor Valkey.

The Arena source connects the engine to closed problem sets. It finds the sets
that are due, loads their submissions, and stores each result in PostgreSQL.

One high score says little, because short problems make most solutions look
alike. The shared aggregation (`shared/services/similarity_reading/`) therefore
looks for recurrence: for each pair of participants it counts the problems on
which their score reaches a threshold. It is a set of pure functions with no
database access, so the same stored scores can be read again with other
parameters without a new analysis.

The Arena queries are read-only and available only to the responsible teacher
and to administrators, for a problem set whose deadline has passed. They project
the stored results onto the class's current roster at each request, so removing
or reinstating a student changes the next read without a new analysis. A pair
opens exactly the two submissions that produced its score, side by side with a
line comparison, and only while both students are still in the roster.

Its main characteristics include:

- **Dolos as the comparison tool:** Similarity runs a pinned
  [Dolos](https://dolos.ugent.be/) CLI as a local subprocess. Dolos only parses
  the sources; no submitted program is compiled or executed.
- **Five languages:** Python, C, C++, C#, and Java. Submissions in other
  languages are listed as unsupported and aren't compared.
- **Structural scores:** Comments, whitespace, identifier names, and literal
  values don't change a score. A score between two submissions doesn't depend on
  which other submissions were analyzed with them.
- **No invented scores:** A zero is a real comparison. Sources too short to
  fingerprint are reported as uncomparable and form no pair, and any Dolos
  failure, timeout, or malformed report aborts the analysis with a typed error.
- **Containment:** Sources are written under internal names in a private
  temporary directory that is removed afterwards. Dolos output is never logged
  or attached to an error.
- **Pending work lives in PostgreSQL:** A problem set is due once it is closed
  and snapshotted and has no stored analysis. Nothing is queued, so a set that
  closed while no worker was running, or before the feature existed, is still
  found by the next poll.
- **One list at a time, one replica:** The worker polls on an interval
  (`NOCA_SIMILARITY_POLL_INTERVAL_SECONDS`), analyses a single list at a time
  and must run as a single replica. A failed analysis is recorded once and not
  retried; an infrastructure error such as a database outage waits and tries
  again without losing the list.
- **Pause from the dashboard:** The Arena administration dashboard pauses and
  resumes it like the other queue consumers. A pause keeps the next list from
  starting; an analysis already running finishes and publishes. The durable
  state lives in PostgreSQL and is re-read periodically, so a lost Valkey
  signal never hides a pause. Presence and the container heartbeat keep running
  during an analysis.
- **Atomic publication:** A completed analysis and all its pairs are stored in
  one transaction, after checking that the set is still in the closure that was
  analyzed and still holds the same submissions. A failed analysis is stored as
  failed, with no pairs. A crash leaves nothing behind and the set stays due.
- **Reopening and deletions:** Reopening a set discards its analysis, and the
  next closure is analyzed again; a result computed for the earlier closure is
  never accepted. Deleting an account, purging a problem, or deleting a set
  removes the pairs that depend on it. Changing enrollment changes nothing
  stored.
- **Three reading parameters:** Which problems count (all by default), the
  score threshold (0.9), and the minimum number of problems N (half of the
  selected problems, rounded up, and at least 2). A manually chosen N is capped
  at the number of selected problems and stays manual. With fewer than two
  problems selected there are no groups.
- **Groups with their evidence:** Participants are linked when their count
  reaches N, and a group is a chain of such links. Members of a group needn't
  all resemble each other, so each group lists the pairs that hold it together
  and the problems and submissions behind each one. A group gives no direction
  of copying.
- **Read against the current participants:** The caller passes who is enrolled
  now. Scores of anyone else are left out, and a pair that was never compared
  stays distinct from a pair that scored zero.
- **Context per problem:** The median score and the typical solution size show
  where similarity is expected. Colors start at the problem's median, so a
  problem where everyone writes the same code doesn't light up.

The `noca/similarity` image carries the pinned Dolos (Node and its native
parsers are installed at build time, never when an analysis starts), and its
build fails unless all five parsers load. Its entrypoint waits for PostgreSQL,
Valkey and the schema without running migrations. Build it with
`./containers/build.sh similarity`; Contest and Arena start, close lists and
snapshot without it, and a closed list simply stays awaiting analysis.

See the [Similarity architecture](docs/ARCHITECTURE_SIMILARITY.md) for the
contract, the validated Dolos behavior, the Arena source and its result tables,
and what isn't delivered yet, and the
[shared service reference](docs/SHARED_SERVICES.md#similarity_reading) for the
aggregation rules.

## Communication model

A submission follows the same durable queue pattern in Contest and Arena. The
consumer-specific persistence step differs because Contest can include human
review, while Arena uses the machine judgment directly.

```text
User                 App                           PG                  VK                  AJ
  (User)          (Contest/Arena)                (PostgreSQL)          (Valkey)          (AutoJudge)
    |                    |                              |                   |                   |
    | Submit source code |                              |                   |                   |
    |------------------->|                              |                   |                   |
    |                    | Store submission and queued judgment             |                   |
    |                    |----------------------------->|                   |                   |
    |                    | Enqueue job identifier       |                   |                   |
    |                    |------------------------------------------------->|                   |
    |                    |                              |                   | Claim one job     |
    |                    |                              |                   |<------------------|
    |                    | Load source, language, limits, and test cases    |                   |
    |                    |                              |<--------------------------------------|
    |                    |                              |                   |                   |---+ Compile and
    |                    |                              |                   |                   |   | run in Docker 
    |                    |                              |                   |                   |<--+ and isolate
    |                    | Store test results and final machine verdict     |                   |
    |                    |                              |<--------------------------------------|
    |                    |                              |                   |                   |
    |                    |                              | Remove in-flight state & publish updates
    |                    |                              |                   |<------------------|
    |                    | Read current judgment state  |                   |                   |
    |                    |----------------------------->|                   |                   |
    | Display result     |                              |                   |                   |
    |< - - - - - - - - - |                              |                   |                   |
    |                    |                              |                   |                   |
```

PostgreSQL remains the recovery source when the queue and database temporarily
disagree. AutoJudge's reconciler finds durable, non-terminal jobs missing from
Valkey and enqueues them again. Idempotency locks and judgment state transitions
prevent duplicate consumers from applying the same attempt concurrently.

# Running

You can run NOCA as a complete ecosystem or deploy only the product and workers
you need. PostgreSQL and Valkey are common dependencies for normal deployments;
AutoJudge additionally needs access to Docker and the configured test case
storage.

## Configuration

NOCA reads configuration from environment variables. They ship as **layered
templates** rather than one monolithic file: each `.env.<layer>.full` is a
coherent group of settings with one set of readers, and each service loads only
the layers it actually reads. A value has exactly one home, so copies cannot
drift apart, and no container receives credentials for a subsystem it does not
have.

Variables use prefixes that identify their owners:

| Prefix | Scope |
| --- | --- |
| `NOCA_` | Shared database, Valkey, security, email, and runtime settings |
| `NOCA_WEB_` | Contest application |
| `NOCA_ARENA_` | Arena application |
| `NOCA_ANIMATOR_` | Animator application |
| `NOCA_HEALTHMON_` | Health Monitor application |
| `NOCA_LANDINGPAGE_` | Landing Page container |
| `NOCA_JUDGE_` | AutoJudge worker |
| `NOCA_RATING_` | Rating worker |
| `NOCA_AI_` | AI Assistant worker |
| `NOCA_MAILER_` | Mailer worker |
| `NOCA_SIMILARITY_` | Similarity worker |

A container deployment copies the templates its services need and lists each
service's stack in `env_file:`, as `docker-compose.yml.sample` does. A
single-host development install can concatenate the templates into one `.env`;
[Bootstrap and deployment](docs/BOOTSTRAP.md) gives the exact command.
`NOCA_DATA_ROOT` must stay in the project-root `.env` either way, because
Compose reads that file to interpolate the Compose file itself.

The [configuration reference](docs/CONFIG.md) lists every supported option,
its default, validation rules, ownership, and operational notes, and the
[environment layer map](docs/ENV_LAYERS.md) shows which template file each
setting lives in and which services load it. Production deployments must use
secure secrets, secure cookies behind HTTPS, persistent storage, and a
network-disabled judge execution environment.

Default values are a safe start.

## Quickstart

Install all workspace packages, assemble the environment file, and fetch the
shared browser assets before starting a development environment:

```bash
uv sync --all-packages
# Assemble .env from the layer templates -- see docs/BOOTSTRAP.md for the
# exact concatenation, which must list every layer the entrypoints read.
uv run python scripts/fetch_assets.py
uv run alembic upgrade head
uv run python scripts/bootstrap_languages.py
```

Start each selected runtime in a separate terminal. `noca-mailer` belongs to
**every** combination, including development: Contest and Arena hold no SMTP
settings of their own, hand every outbound message to the mail queue, and
refuse to start until a mailer has published its presence. Common combinations
are:

- Contest: `noca-web` + `noca-autojudge` + `noca-mailer`.
- Contest with live presentation: `noca-web` + `noca-autojudge` +
  `noca-mailer` + `noca-animator`.
- Arena core: `noca-arena` + `noca-autojudge` + `noca-mailer`.
- Arena with ratings: `noca-arena` + `noca-autojudge` + `noca-mailer` +
  `noca-rating`.
- Arena with AI feedback: `noca-arena` + `noca-autojudge` + `noca-mailer` +
  `noca-aiassistant`.
- PDF output (Contest booklets and reports, Arena problem printing): add
  `noca-renderer` to a Contest or Arena combination, with `NOCA_SPOOL_DIR` set
  for both (see [BOOTSTRAP.md](docs/BOOTSTRAP.md)).
- Public status dashboards: add `noca-healthmonitor` to any combination.
- Similarity analysis (Arena closed lists): add `noca-similarity` and
  `noca-rating`, whose snapshot pass makes a list due. Dolos is only in the
  container image, so run it with Compose rather than with `uv run`.
- Full ecosystem: all eleven runtime modules. Run the ten Python entry points
  below and the `landingpage` container.

For example, start the complete ecosystem with:

```bash
uv run noca-web
uv run noca-arena
uv run noca-autojudge
uv run noca-rating
uv run noca-aiassistant
uv run noca-mailer
uv run noca-renderer
uv run noca-healthmonitor
uv run noca-animator
uv run noca-similarity  # needs the Dolos CLI; normally run from its image
```

Start the non-Python landing page through the sample Compose service after
setting its four required public URL variables and its release tag
(`NOCA_LANDINGPAGE_VERSION`, shown in the page footer):

```bash
docker compose -f docker-compose.yml.sample up --build landingpage
```

Run **only one** Rating replica, **only one** Mailer replica and **only one**
Similarity replica. Contest doesn't depend on Arena, Rating, or AI Assistant. Animator is optional and
serves only contests enabled by a Contest administrator. Arena doesn't depend
on Contest, and its Rating and AI Assistant workers are optional.

See [Bootstrap and deployment](docs/BOOTSTRAP.md) for database setup, secrets,
language images, and production preparation.

## Docker

The repository includes [a Docker Compose sample](docker-compose.yml.sample)
with Caddy, Contest, Arena, AutoJudge, Rating, AI Assistant, Mailer, Renderer,
Similarity, Health Monitor, Animator, Landing Page, PostgreSQL, and Valkey
services. Use it
as a deployment template and remove application or worker services that you
don't need.

Each service in the sample lists its own `env_file:` stack, so copy the
templates those stacks name before starting it. Only variables owned by
`.env.compose.full` belong in the project-root `.env`: Compose resolves `${...}`
from the shell and that file alone, never from an `env_file`, so interpolating a
layer-owned variable would silently override the layer's real value.

The sample mounts persistent PostgreSQL and Valkey volumes, problem statements,
shared test case storage, the crypto environment file, and the Docker socket
required by AutoJudge. Review every environment value and volume path before
using it in production, especially:

- Database, JWT, worker-command, and encryption secrets.
- `NOCA_COOKIE_SECURE` and reverse-proxy trust settings.
- Test case and statement storage paths.
- The problem-package cache directories
  (`NOCA_WEB_PUBLIC_PROBLEM_PACK_PATH`, `NOCA_ARENA_PUBLIC_PROBLEM_PACK_PATH`),
  which are mandatory in production: both applications refuse to start without
  the one they use.
- A running Mailer worker, without which Contest and Arena refuse to start.
- Docker socket access and the judge container network mode.
- OpenAI credentials and AI credit policy.
- The single-replica requirement for Rating, Mailer, and Similarity, and the
  Similarity service's `stop_grace_period`.

Build and start the selected Compose services with:

```bash
docker compose -f docker-compose.yml.sample up --build
```

# Development

NOCA requires Python 3.14 and uses `uv` for workspace and dependency management.
PostgreSQL, Valkey, and Docker must be available for integration paths that use
them. During local application development, run Contest, Arena, AutoJudge,
Rating, AI Assistant, Mailer, Renderer, Health Monitor, and Animator directly
instead of placing them in containers. Similarity needs the Dolos CLI, which
only its image carries, so run that one with Compose.

The repository's implementation conventions are documented in
[AGENTS.md](AGENTS.md), the architecture is in
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and its per-module companions
(`docs/ARCHITECTURE_<MODULE>.md`), and accepted-but-unimplemented
work is tracked in [ROADMAP.md](ROADMAP.md), a reading guide that links into
the Gitea issues holding each full contract.

## Code quality

Run formatting, linting, type checking, and the relevant tests before opening a
change:

```bash
uv run ruff format .
uv run ruff check --fix .
uv run mypy web shared autojudge arena rating aiassistant healthmonitor animator mailer renderer similarity
uv run pytest
```

The full test suite takes over 14 minutes serially, or around 5 minutes in
parallel with pytest-xdist (`uv run pytest -n auto`). During development, run the
focused module or test file first, then run the full suite before release.
Template changes also require `djlint`:

```bash
uv run djlint web/template --reformat
uv run djlint arena/template --reformat
```

# Credits and acknowledgments

NOCA builds on open-source projects and the work of the competitive programming
community.

- [FastAPI](https://fastapi.tiangolo.com/) by Sebastian Ramirez provides the
  asynchronous web framework.
- [HTMX](https://htmx.org/) provides focused browser interactions without a
  client-side application framework.
- SQLAlchemy, Pydantic, Uvicorn, Starlette, PostgreSQL, Valkey, Docker, and
  `isolate` provide core runtime infrastructure.
- [Dolos](https://dolos.ugent.be/) by Team Dodona at Ghent University provides
  the source-code similarity analysis behind the Similarity engine.
- [Country Flags](https://github.com/hampusborgos/country-flags) by Hampus
  Borgos provides the ISO 3166-1 flag assets used in Arena.
- [Brazil State Flags Icons](https://github.com/pierrelapalu/icones-bandeiras-br-uf)
  by Pierre Lapalu provides the circular Brazilian national and UF flag assets.
- [BOCA](https://www.github.com/cassiopc/boca) Online Contest Administrator and Brazil's competitive programming
  community inspired NOCA's Contest workflows.

See [CREDITS](CREDITS) for the maintained attribution list.

# Legal

NOCA is distributed under the terms in [LICENSE](LICENSE), without warranty.
Deployment operators are responsible for their own privacy notices, terms of
service, data-retention policies, OpenAI usage, and compliance obligations.

Arena's user-facing legal documents live in [docs/legal](docs/legal/). Review
and adapt them for the organization and jurisdiction operating the deployment.
