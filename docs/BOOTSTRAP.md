# NOCA Bootstrap

This document describes the current bootstrap flow for running the `web` app,
the `arena` app, the `autojudge` worker, the `rating` worker, the `aiassistant`
worker, the `healthmonitor` server, and the `animator` server from a fresh
clone. It also covers the standalone `landingpage` Caddy container.

The repo supports two real startup modes:

- local development: run `web`, `arena`, `autojudge`, `rating`, `aiassistant`, `mailer`, `healthmonitor`, and `animator` directly on the host
- container runtime: run `web`, `arena`, `autojudge`, `rating`, `aiassistant`,
  `healthmonitor`, `animator`, and `landingpage` from Docker images

For day-to-day development, the intended workflow is host-run `web`, `arena`,
`autojudge`, `rating`, `aiassistant`, `mailer`, `healthmonitor`, and `animator`, with
PostgreSQL and Valkey running in Docker containers and accessed via the host
network.

Scripts are organized by ownership:

- shared startup and maintenance scripts stay at `scripts/`
- web-specific scripts live under `scripts/web/`
- arena-specific scripts live under `scripts/arena/`
- autojudge-specific scripts live under `scripts/autojudge/`

The landing page owns no host-run script. Build and run it through the
`landingpage` service in `docker-compose.yml.sample`.

---

## Quick Start

### Local development

1. Install dependencies:

```bash
uv sync --all-packages
uv lock
```

2. Copy the tracked environment templates. Configuration is split into layers --
one file per coherent group of settings, composed per service (see
[ENV_LAYERS.md](ENV_LAYERS.md)). A development install running everything on one
host can flatten them into a single `.env`, which is what the console-script
entrypoints read:

```bash
cat .env.common.full .env.database.full .env.http.full .env.webarena.full \
    .env.email.full .env.storage.full .env.profiling.full .env.workers.full \
    .env.aireview.full .env.render.full .env.web.full .env.arena.full \
    .env.autojudge.full .env.rating.full .env.aiassistant.full .env.mailer.full \
    .env.renderer.full .env.similarity.full .env.healthmonitor.full .env.animator.full \
    .env.compose.full .env.devtools.full > .env
```

A container deployment keeps them separate instead and lists each service's stack
in `env_file:`, as `docker-compose.yml.sample` does. The sample stack bind-mounts
`problem_statements`, `problem_testcases`, `email_log`, and `email_overrides`
directly below the project directory. Keep `NOCA_DATA_ROOT=.` so
`scripts/backup_noca.sh` archives the live directories it expects.

`email_overrides` is optional host state: it holds a deployment's own email
subjects and bodies (`web/` and `arena/` namespaces), it is never seeded, and an
empty directory changes nothing. Web and Arena **refuse to start if a file in
their own namespace is invalid**, so validate a tree before publishing it. With
a repository checkout and `uv`:

```bash
# The module and the root are positional and come first; options follow them.
uv run python scripts/validate_email_templates.py arena email_overrides --export
uv run python scripts/validate_email_templates.py arena email_overrides
```

A field deployment running only `docker-compose.yml.sample` -- published images,
no checkout, no `uv` -- runs the same script inside the container instead, since
`scripts/validate_email_templates.py` is baked into both the `web` and `arena`
images and the sample mount is read-write for exactly this reason:

```bash
docker compose exec web python scripts/validate_email_templates.py web /data/email_overrides --export
```

That writes straight into the bind-mounted directory on the host, so the files
land in `./email_overrides/web/` ready to edit and commit -- no `docker compose
cp` step needed. Keep the directory in Git for review and rollback, publish each
file with an atomic same-directory rename, and mount the same tree into every
replica. See [CONFIG.md](CONFIG.md) for the full contract.

`problem_template_overrides` is the same kind of optional host state for the
problem authoring guidelines and the statement and editorial starters. Web and
Arena read **one shared tree** (`<kind>.<language>.md`, no namespaces) and both
refuse to start if a file in it is invalid:

```bash
uv run python scripts/validate_problem_templates.py problem_template_overrides --export statement.pt
uv run python scripts/validate_problem_templates.py problem_template_overrides
docker compose exec arena python scripts/validate_problem_templates.py /data/problem_template_overrides --export
```

Set the required database, Valkey, and storage variables in `.env`, plus the
public URL variables needed by your environment. Also set
`NOCA_WEB_UBERADMIN_*` and `NOCA_ARENA_ADMIN_*` to unique administrator
identities and strong, randomly generated passwords before running the account
bootstrap commands below. Create the storage directories that match the
documented development values:

```bash
mkdir -p .docker/problem_test_cases .docker/problem_statements
```

3. Fetch shared vendor assets (needed by both web and arena):

```bash
uv run python scripts/fetch_assets.py
```

4. Create and start the PostgreSQL and Valkey compose file:

```bash
# Start from the sample and keep only postgres + valkey.
cp docker-compose.yml.sample docker-compose-db-valkey.yml
# Then edit the file:
# - keep only the postgres and valkey services (remove caddy, web, arena,
#   autojudge, rating, aiassistant, mailer, healthmonitor, animator, and landingpage)
# - add ports:
#   postgres: - 5432:5432
#   valkey:   - 6379:6379
wsl docker compose -f docker-compose-db-valkey.yml up -d
```

5. Generate the crypto key file (required before Arena and the AI worker start;
    encrypts OTP secrets and user-owned API keys):

```bash
uv run python scripts/secrets_config.py generate
```

See [CONFIG.md](CONFIG.md#in-container-bootstrap-and-rotation) for the equivalent
in-container procedure and for key rotation.

6. Run migrations, create the web UberAdmin, and seed languages:

```bash
uv run python scripts/run_migrations.py
uv run python scripts/arena/copy_legal_docs.py
uv run python scripts/bootstrap_languages.py
uv run python scripts/web/create_uberadmin.py
```

7. Seed the Arena initial user and categories:

```bash
uv run python scripts/arena/create_arena_admin.py
uv run python scripts/arena/upsert_arena_categories.py scripts/arena/categories-en.txt
```

To seed Portuguese categories instead, use
`scripts/arena/categories-pt.txt`.

8. Start the mailer worker first -- the web app and Arena wait for it at startup
   (they queue every email for it), and with `NOCA_SEND_EMAIL=false` it simply
   prints each email to its log:

```bash
uv run noca-mailer
```

9. Start the web app:

```bash
uv run noca-web
```

9. Build the judge images if they are not present locally:

```bash
./containers/build.sh gcc-c17 gcc-cpp23 python3 java javascript kotlin fpc-pascal go rust c-sharp scala ocaml php harbour
```

That list covers the commonly used languages; `containers/languages/` defines
21 language images in total (the list above plus `bash`, `fortran`, `haskell`,
`lua`, `perl`, `prolog`, `ruby`, and `swift`). Use
`./containers/build.sh --all-languages` to build every one of them, and see
the usage header at the top of `containers/build.sh` for the remaining targets
and flags (`--repo`, `--naming`, `--push`, `--platforms`, `--version`,
`--no-cache`).

10. Start the worker:

```bash
uv run noca-autojudge
```

11. Start the Arena app:

```bash
uv run noca-arena
```

12. Start the rating worker:

```bash
uv run noca-rating
```

13. Start the AI review worker (optional; requires `NOCA_AI_OPENAI_API_KEY` or user-supplied keys):

```bash
uv run noca-aiassistant
```

14. Start the animator presentation server (optional; serves only contests with
    `animator_enabled=true`):

```bash
uv run noca-animator
```

15. Start the health monitor server (optional; probes the other services
    through their Valkey presence keys and serves the uptime dashboard on the
    port from `NOCA_HEALTHMON_PORT`, default 8002):

```bash
uv run noca-healthmonitor
```

### Full container runtime

```bash
wsl docker compose -f docker-compose.yml.sample up --build
```

That path uses the container entrypoints described below.

---

## Local Development Bootstrap

### Shared prerequisites

The host-run `web` and `autojudge` processes both read `.env` from the repo root
through `pydantic-settings`.

Prerequisites:

- Python 3.14+ with [uv](https://docs.astral.sh/uv/) installed
- Docker
- On WSL2, prefix all `docker` commands with `wsl`
- Run commands below from the repo root

Minimum requirements:

- `NOCA_DB_*` must point to PostgreSQL
- `NOCA_VALKEY_*` must point to Valkey
- `NOCA_WEB_PROBLEM_STATEMENT_DIR` must exist and be readable/writable by `web`
- `NOCA_PROBLEM_TESTCASE_DIR` must exist and be readable/writable by `web` and `arena`, and readable by `autojudge`. Web problems are stored under `<root>/contest/`, Arena problems under `<root>/arena/` (subdirs created on demand).

#### Filesystem requirements for the test-case root

Two capabilities matter, and only one of them is optional.

- **Atomic same-directory rename is required.** A problem-editor save writes its
  new test-case directory beside the live one and renames it into place, keeping
  what it displaced in a hidden sibling until the database transaction commits. A
  filesystem that cannot rename atomically cannot make that swap safe, which was
  already true before this was written down.
- **Hardlinks are preferred, and their absence only costs speed.** Staging seeds
  itself with `os.link` so an action on a problem with 5 GB of test data does not
  copy 5 GB to change one case; nothing is ever written *through* a link (writes go
  to a temporary name and are renamed into position), so the live files cannot be
  touched by staging. Where `os.link` fails the seed falls back to copying and logs
  one WARNING naming the directory. Behaviour is identical either way.

Windows itself is not the constraint -- NTFS supports hardlinks and `os.link`
works there. What varies is the *filesystem*: FAT32/exFAT (USB and SD media), some
SMB/CIFS shares, some FUSE mounts, and Docker Desktop bind mounts from a Windows or
macOS host. If you develop against one of those, expect the copy fallback and its
log line. Production deployments keep the data root on a Linux volume, since
isolate-based judging requires Linux anyway.

Typical dev values:

```env
NOCA_DB_SERVER=127.0.0.1
NOCA_DB_PORT=5432
NOCA_VALKEY_SERVER=127.0.0.1
NOCA_VALKEY_PORT=6379
NOCA_WEB_PROBLEM_STATEMENT_DIR=.docker/problem_statements
NOCA_PROBLEM_TESTCASE_DIR=.docker/problem_test_cases
NOCA_VALKEY_USER=
NOCA_VALKEY_PASSWORD=
```

Important variable guidance:

| Variable | Notes |
|---|---|
| `NOCA_DB_USER` | PostgreSQL username, typically `noca` in development |
| `NOCA_DB_PASSWORD` | Must match the password stored in the PostgreSQL data volume |
| `NOCA_DB_SERVER` | Use `127.0.0.1` on WSL2; avoid `localhost` because `asyncpg` may prefer IPv6 first |
| `NOCA_DB_NAME` | Database name, typically `noca` |
| `NOCA_DATA_ROOT` | Compose-only root for bind-mounted data. The sample container stack uses `.` to match `scripts/backup_noca.sh`; direct development paths can remain under `.docker`. |
| `NOCA_WEB_PROBLEM_STATEMENT_DIR` | Usually `<NOCA_DATA_ROOT>/problem_statements` |
| `NOCA_PROBLEM_TESTCASE_DIR` | Usually `<NOCA_DATA_ROOT>/problem_test_cases`; shared root for web, arena, and autojudge (subdirs `contest/` and `arena/`). Must support atomic same-directory renames; hardlinks are used when available (see above) |
| `NOCA_SPOOL_DIR` | Optional in Web and Arena; required by the renderer. Usually `<NOCA_DATA_ROOT>/render_spool`. Keep it outside the problem storage roots: it holds only derived, disposable data |
| `NOCA_VALKEY_USER` | Leave empty in development when using the local container without auth |
| `NOCA_VALKEY_PASSWORD` | Leave empty in development when using the local container without auth |

If you change `NOCA_DB_PASSWORD` after PostgreSQL has already initialized its
data volume, the container credentials do not update automatically. Reset the
password inside PostgreSQL or recreate the volume.

### Windows clones and the `CLAUDE.md` symlink

`CLAUDE.md` is a symlink to `AGENTS.md`, so both agent tools always read the
same project instructions. Linux and macOS clones handle this automatically.
On Windows, git needs OS-level permission to create symlinks, so you must
enable Developer Mode (or run the terminal as Administrator) before cloning:

1. On Windows 11, open Settings → System → For developers and toggle
   **Developer Mode** on. On Windows 10, open Settings → Update & Security →
   For developers and select **Developer Mode**.
2. Set `core.symlinks=true` (for example with
   `git config --global core.symlinks true`).
3. Clone the repo. Git decides whether to materialize symlinks at checkout
   time, so both steps must happen before the clone.

For an existing clone that already checked out `CLAUDE.md` as a plain text
file containing the string `AGENTS.md`, fix it after enabling Developer Mode
with:

```bash
git config core.symlinks true
rm CLAUDE.md && git restore CLAUDE.md
```

### Web bootstrap on the host

Run:

```bash
uv run noca-web
```

What happens:

1. `web.main:main()` starts Uvicorn on `NOCA_WEB_HOST`:`NOCA_WEB_PORT`, which default to `0.0.0.0:8000`.
2. Uvicorn parses `X-Forwarded-*` headers only from trusted proxies configured in `NOCA_FORWARDED_ALLOW_IPS`.
3. Reload is enabled automatically when `NOCA_ENVIRONMENT=development`.
4. During FastAPI lifespan startup, the app:
   - configures logging
   - waits for PostgreSQL and Valkey to become reachable
   - opens the async SQLAlchemy engine and session factory
   - starts the Valkey runtime
   - initializes JWT/auth/image services
   - builds the Jinja environment
   - reconciles interrupted problem-import journals
   - optionally starts the clarification, task, security-events, and judge-diagnostics retention reapers
   - starts a worker-presence heartbeat loop

Important notes:

- `web` does not run migrations automatically in host-run development
- `web` does not seed languages automatically in host-run development
- shared static vendor assets must already exist under `shared/static/vendor`
- if running behind a reverse proxy, configure both sides:
  - proxy must forward `X-Forwarded-Proto`, `X-Forwarded-Host`, and `X-Forwarded-For`
  - `NOCA_FORWARDED_ALLOW_IPS` must include only trusted proxy IPs/CIDRs; avoid
    `*` unless the network is fully private and clients cannot access `web` directly
  - `NOCA_WEB_URL_BASE` is still recommended for stable absolute links in emails/reports

The Quick Start above already runs this full sequence in order.

### Autojudge bootstrap on the host

Run:

```bash
uv run noca-autojudge
```

What the worker requires before startup:

- reachable PostgreSQL
- reachable Valkey
- migrated schema
- seeded languages in the database
- readable `NOCA_PROBLEM_TESTCASE_DIR` (reads `<root>/contest/` and `<root>/arena/`)
- access to the Docker daemon
- local judge images for every active language

What happens during worker startup:

1. `autojudge.worker:main()` configures logging and starts the async worker.
2. The worker connects to PostgreSQL and Valkey.
3. It loads the language registry from the database and syncs the registry's
   image tags from settings.
4. It verifies that every required compile/run image is already present locally.
5. It reconciles leftover queue state from any previous run.
6. It starts the fixed-width worker loops, reaper loop, and heartbeat loop.
   When `NOCA_JUDGE_PRE_WARM_CONTAINERS` is enabled (the default), container
   pools are warmed lazily on the first submission for each language.

If the judge images are missing, startup aborts with a message like:

```text
Missing required judge images. Worker startup aborted.
```

Build them with `containers/build.sh` before retrying.

### Judge validation scripts

After rebuilding judge images or changing sandbox/runtime behavior, run the two
operator scripts for different purposes:

```bash
uv run scripts/autojudge/probe_sandbox_limits.py
uv run scripts/autojudge/smoke_test_judge.py
```

Use them differently:

- `probe_sandbox_limits.py` is the fast sandbox baseline. It uses small C probes through the real judge path to verify core enforcement such as `network=none`, TLE, stdout OLE, generic file-growth `--fsize`, expected `/tmp` writability inside the sandbox, blocked writes to unmounted paths, read-only system directories, memory, and PID/process limits.
- `probe_sandbox_limits.py` includes both enforcement-assertion probes and contestant-visible probes. Some checks intentionally print `BLOCKED` and exit `0`, so they expect `AC` when the sandbox correctly denies the operation. Companion probes intentionally do not handle the denial and therefore expect `RE`.
- `smoke_test_judge.py` is the per-language integration check. It uses the sample solutions and test cases to verify compile/run images, runtime command wiring, and language-specific compatibility across all supported languages.

### Rating worker bootstrap on the host

Run:

```bash
uv run noca-rating
```

What the worker requires before startup:

- reachable PostgreSQL
- reachable Valkey
- migrated schema

What happens during worker startup:

1. `rating.worker:main()` configures logging and starts the async worker.
2. The worker connects to PostgreSQL and Valkey.
3. It starts the rating loops: the three sequential rating recomputation loops
   (problem → user → affiliation), the problem and user stats loops, the badge
   assignment loop, and a worker-presence heartbeat loop.

### AI assistant bootstrap on the host

Run:

```bash
uv run noca-aiassistant
```

What the worker requires before startup:

- reachable PostgreSQL
- reachable Valkey
- migrated schema
- AI provider API credentials (`NOCA_AI_OPENAI_API_KEY` or similar)

What happens during worker startup:

1. `aiassistant.worker:main()` configures logging and starts the async worker.
2. The worker connects to PostgreSQL and Valkey.
3. It starts its async loops: the dequeue loop (online reviews), the stale-job
   reaper loop, the batch flusher loop, the batch poller loop (platform-key
   reviews), the reconciler loop, and a worker-presence heartbeat loop. When
   `NOCA_WORKER_COMMAND_SECRET` is set, it also starts a pause/resume and
   trigger command loop.

### Mailer bootstrap on the host

Run:

```bash
uv run noca-mailer
```

What the worker requires before startup:

- reachable PostgreSQL (pause-state reconciliation only)
- reachable Valkey
- its own email settings (`NOCA_SEND_EMAIL`, `NOCA_EMAIL_PROVIDER`,
  `NOCA_SMTP_*`) -- the only place in NOCA they exist; with sending disabled or
  the mock provider it drains the queue into its log

What happens during worker startup:

1. `mailer.worker:main()` configures logging and starts the async worker.
2. The worker builds the email provider, then connects to PostgreSQL and Valkey.
3. It starts its async loops: the dequeue loop (paced to
   `NOCA_MAILER_MAX_PER_MINUTE`), the stale-job reaper loop, the heartbeat and
   worker-presence loops, and the pause/resume command loop when
   `NOCA_WORKER_COMMAND_SECRET` is set.

Web and Arena always hand their email to this worker and **wait for it at
startup** (`wait_for_mailer`, bounded by `NOCA_STARTUP_TIMEOUT_SECONDS`), so
start it before them. In development, with `NOCA_SEND_EMAIL=false`, it prints
each email to its log instead of sending it. Once the servers are up a mailer
restart is harmless: sends only need Valkey, and queued mail waits.

There is no circular dependency with migrations: the web/arena container
entrypoints migrate the schema *before* the app -- and this wait -- starts, and
the mailer's `wait_for_migrations` clears on that. Do not add a compose
`depends_on` from `web`/`arena` to the mailer's healthcheck: the mailer only
becomes healthy after a steward migrated.

### Renderer bootstrap on the host

The renderer prints Markdown to PDF for Web's problem booklet and contest
reports, and for Arena problem printing. Install its browser once, then run it:

```bash
uv run playwright install chromium
uv run noca-renderer
```

What the worker requires before startup:

- reachable Valkey
- `NOCA_SPOOL_DIR` set to the same absolute directory Web and Arena use
- a Chromium that can start its sandbox, or `NOCA_RENDERER_CHROMIUM_SANDBOX=false`
  on hosts that can't (for example, Ubuntu 23.10 and later, which restrict
  unprivileged user namespaces; in Docker, use the renderer's seccomp profile
  instead)

The worker has no database connection and doesn't wait for migrations. Web
and Arena don't wait for it: while no renderer runs, a requested Web PDF stays
**Rendering** until its deadline and then offers to generate again, and an
Arena print request times out with `503`.

### Host-run worker checklist:

- Valkey is reachable (`NOCA_VALKEY_*`)
- Schema is migrated (`alembic upgrade head`)
- Docker socket is reachable from the host user (for `autojudge` only)
- `docker images` shows the `noca/judge-...` images expected by the language registry (for `autojudge` only)
- `NOCA_JUDGE_DOCKER_BASE_URL` matches the daemon you want to use (for `autojudge` only)
- `NOCA_JUDGE_DOCKER_NETWORK=none` unless you are intentionally debugging (for `autojudge` only)
- AI API credentials are set (for `aiassistant` only)
- Playwright Chromium is installed and `NOCA_SPOOL_DIR` matches Web and Arena (for `renderer` only)

### Pytest integration markers

The default test command runs every collected test:

```bash
uv run pytest
```

That includes tests that exercise real infrastructure paths.

Use markers to target or exclude them:

```bash
# Tests that exercise the real SQL database engine fixtures
uv run pytest -m real_db

# Tests that exercise a real Valkey instance
uv run pytest -m real_valkey

# Everything except infrastructure-backed tests
uv run pytest -m "not real_db and not real_valkey"
```

Notes:

- `real_db` tests use the SQLAlchemy test engine/session fixtures.
- `real_valkey` tests require reachable Valkey (`NOCA_VALKEY_*`).
- When Valkey is unavailable, Valkey-backed tests are skipped.
- Additional markers target other optional infrastructure: `slow`
  (performance checks), `real_docker` (a real Docker daemon), `real_openai`
  (requires `NOCA_AI_OPENAI_API_KEY`), and `real_ipqualityscore` (requires
  `NOCA_IPQUALITYSCORE_APIKEY`).

### Startup verification

Check all host-run terminals for errors after startup.

Common issues:

- `password authentication failed`: `.env` does not match the PostgreSQL password stored in the container volume
- `invalid username-password pair or user is disabled`: `NOCA_VALKEY_USER` or `NOCA_VALKEY_PASSWORD` is set, but the local dev Valkey container runs without auth
- `ModuleNotFoundError`: `uv sync` was not run, or the editable install is stale
- connection refused on `127.0.0.1:5432` or `127.0.0.1:6379`: PostgreSQL or Valkey is not running
- missing static assets: run `uv run python scripts/fetch_assets.py`
- `Directory '...' is not readable/writable`: the problem data directories do not exist or have the wrong permissions
- `Missing required judge images`: build the local judge images before starting `noca-autojudge`
- Docker permission errors from autojudge: the host user cannot access the Docker daemon
- AI assistant startup failure: verify `NOCA_AI_OPENAI_API_KEY` or your AI provider credentials are set

---

## Container Bootstrap

The container runtime is slightly different because `web`, `arena`,
`autojudge`, `rating`, `aiassistant`, `mailer`, `healthmonitor`, and `animator` have
entrypoint scripts.

The `landingpage` container has its own smaller entrypoint. It validates the
four required public application URLs and the required `NOCA_LANDINGPAGE_VERSION`
release tag, then starts Caddy as an unprivileged user. It doesn't wait for
PostgreSQL, Valkey, migrations, or another service.

Every entrypoint first runs a privilege-drop phase: it creates (or reuses) a
runtime user matching the `PUID`/`PGID` environment variables (default
`1000:100`) and re-executes itself as that user via `setpriv`, so the
application never runs as root. The autojudge entrypoint additionally maps the
Docker socket's group so the runtime user can reach the daemon.

### Web container bootstrap

`containers/webapp/entrypoint.sh` performs this sequence:

1. wait for PostgreSQL
2. wait for Valkey
3. run `scripts/run_migrations.py`
4. optionally run `scripts/web/create_uberadmin.py` when `NOCA_WEB_UBERADMIN_USERNAME` is set
5. optionally run `scripts/bootstrap_languages.py` when `NOCA_SEED_LANGUAGES=true`
6. start `noca-web` if no explicit command was provided

Operational consequence:

- schema migration is serialized by a PostgreSQL advisory lock, so any runtime
  container may request `alembic upgrade head` safely during startup
- the web container can also seed languages and bootstrap the first UberAdmin
- with `NOCA_EMAIL_TEMPLATE_OVERRIDE_DIR` set, `noca-web` validates every file in
  the mount's `web/` namespace before it serves traffic and exits on any error,
  naming the file and the reason. Arena does the same for `arena/`
- with `NOCA_PROBLEM_TEMPLATE_OVERRIDE_DIR` set, `noca-web` and `noca-arena` both
  validate every file in that shared tree before serving traffic and exit on
  any error, naming the file and the reason

### Arena container bootstrap

`containers/arena/entrypoint.sh` performs this sequence:

1. wait for PostgreSQL
2. wait for Valkey
3. run `scripts/run_migrations.py`
4. optionally run `scripts/arena/create_arena_admin.py` when
   `NOCA_ARENA_ADMIN_EMAIL` is set
5. optionally run `scripts/bootstrap_languages.py` when `NOCA_SEED_LANGUAGES=true`
6. start `noca-arena` if no explicit command was provided

### Autojudge container bootstrap

`containers/autojudge/entrypoint.sh` performs this sequence:

1. wait for PostgreSQL TCP reachability
2. wait for Valkey TCP reachability
3. wait for the schema to reach the latest migration via
   `scripts/wait_for_migrations.py`
4. exec the worker command

### Rating container bootstrap

`containers/rating/entrypoint.sh` performs this sequence:

1. wait for PostgreSQL to accept connections
2. wait for Valkey to answer `PING`
3. wait for the schema to reach the latest migration via
   `scripts/wait_for_migrations.py`
4. exec the worker command

### AI assistant container bootstrap

`containers/aiassistant/entrypoint.sh` performs this sequence:

1. wait for PostgreSQL to accept connections
2. wait for Valkey to answer `PING`
3. wait for the schema to reach the latest migration via
   `scripts/wait_for_migrations.py`
4. exec the worker command

### Mailer container bootstrap

`containers/mailer/entrypoint.sh` performs the same sequence as the AI
assistant one: wait for PostgreSQL, wait for Valkey, wait for the schema to
reach the latest migration via `scripts/wait_for_migrations.py`, then exec the
worker command (`noca-mailer`). The worker never migrates: it reads PostgreSQL
only to reconcile its pause state.

### Similarity bootstrap

The worker needs the pinned Dolos CLI, which is Node-based and only the
`noca/similarity` image carries, so it normally runs as a container. On a host
with a matching Dolos installed, `uv run noca-similarity` runs it directly.

What it requires before startup: reachable PostgreSQL with the schema at head,
reachable Valkey, and Dolos at the validated version
(`NOCA_SIMILARITY_DOLOS_EXECUTABLE`). It refuses to start, with a clear
message, when Dolos is missing or is another version, and when it cannot read
its durable pause state.

What happens during startup:

1. `similarity.worker:main()` configures logging and starts the async worker.
2. It waits for PostgreSQL and Valkey, opens a small database pool and probes
   Dolos once.
3. It reads its committed pause state from PostgreSQL (`arena_worker_pause_state`),
   then starts four tasks: the polling loop, the heartbeat file, worker
   presence, and the durable pause reconcile. When `NOCA_WORKER_COMMAND_SECRET`
   is set it also starts the signed command loop.

Run **one** replica. The worker is not required by Web, Arena or any other
service: without it a closed list stays awaiting analysis and is processed when
it runs, including lists closed before it was ever deployed. A list becomes due
only after the rating worker's snapshot pass, so run rating too.

### Similarity container bootstrap

`containers/similarity/entrypoint.sh` performs the same sequence as the
rating one: drop to the runtime user, wait for PostgreSQL, wait for Valkey,
wait for the schema to reach the latest migration via
`scripts/wait_for_migrations.py`, then exec the worker command
(`noca-similarity`). The worker never migrates. The sample stack sets
`stop_grace_period: 30s`: a stop cancels an analysis in progress (nothing is
published and the list stays due) and the shutdown steps are bounded to 21 s
in total, so Docker's default 10 s grace would cut it short.

### Renderer container bootstrap

`containers/renderer/entrypoint.sh` drops to the runtime user and execs the
worker command (`noca-renderer`). The worker waits for Valkey itself. It has no
database connection and never waits for migrations. The container mounts only
the render spool, and the sample stack gives it `shm_size: 256m`, because
Chromium needs more shared memory than Docker's 64 MiB default.

<!-- prettier-ignore -->
> [!IMPORTANT]
> The image runs Chromium with its sandbox (`NOCA_RENDERER_CHROMIUM_SANDBOX=true`).
> Docker's default seccomp profile blocks the user namespaces the sandbox needs,
> so the sample stack runs the renderer with
> `security_opt: [seccomp=./containers/renderer/seccomp.json]`. That profile is
> Docker's default plus `clone` and `unshare`. Without it the worker exits at
> startup with a "No usable sandbox" error. Keep the profile next to the Compose
> file rather than disabling the sandbox: the renderer processes untrusted
> author content.

### Health monitor container bootstrap

`containers/healthmonitor/entrypoint.sh` performs this sequence:

1. wait for Valkey to answer `PING`
2. start `noca-healthmonitor` if no explicit command was provided

The health monitor does not connect to PostgreSQL and never runs migrations;
it probes the monitored services through their Valkey presence keys.

### Animator container bootstrap

`containers/animator/entrypoint.sh` performs this sequence:

1. wait for PostgreSQL to accept connections
2. wait for Valkey to answer `PING`
3. wait for the schema to reach the latest migration via
   `scripts/wait_for_migrations.py`
4. start `noca-animator` if no explicit command was provided

The animator is a read-only presentation consumer of the shared schema: it
blocks until `web` or `arena` migrates, and never runs migrations itself.

Operational consequence:

- concurrent startup of all containers is safe: only `web` and `arena` run
  migrations (serialized by a PostgreSQL advisory lock), while `autojudge`,
  `rating`, `aiassistant`, and `animator` block on
  `scripts/wait_for_migrations.py` until the schema reaches the head their
  image expects, and `healthmonitor` skips the schema entirely
- language seeding is available in the web and arena containers, controlled by
  `NOCA_SEED_LANGUAGES=true`

---

## Versioning

All nine workspace members derive their version from the root `pyproject.toml` via
Hatchling's `regex` version source. There is one place to bump the version:

```toml
# pyproject.toml (root)
[project]
version = "9.1.0"
```

Each member's `pyproject.toml` declares `dynamic = ["version"]` and reads it with:

```toml
[tool.hatch.version]
source = "regex"
path = "../pyproject.toml"
pattern = '(?m)^version = "(?P<version>[^"]+)"'
```

After changing the version, force-reinstall the workspace packages to refresh their
installed metadata (a plain `uv sync` skips rebuilding editable packages when only the
version changes):

```bash
uv sync --all-packages --reinstall-package noca-shared --reinstall-package noca-web \
  --reinstall-package noca-arena --reinstall-package noca-autojudge \
  --reinstall-package noca-rating --reinstall-package noca-aiassistant --reinstall-package noca-mailer \
  --reinstall-package noca-healthmonitor --reinstall-package noca-animator
```

---

## Source Of Truth

The current bootstrap behavior is defined in:

- `web/main.py` for host-run web startup
- `arena/main.py` for host-run arena startup
- `rating/worker.py` for host-run rating worker startup
- `aiassistant/worker.py` for host-run AI assistant startup
- `mailer/worker.py` for host-run mailer startup
- `similarity/worker.py` for host-run similarity worker startup
- `healthmonitor/main.py` for host-run health monitor startup
- `landingpage/Caddyfile` and `containers/landingpage/entrypoint.sh` for the
  standalone landing-page runtime
- `animator/main.py` for host-run animator startup
- `autojudge/worker.py` for host-run autojudge worker startup
- `containers/webapp/entrypoint.sh` for containerized web bootstrap
- `containers/arena/entrypoint.sh` for containerized arena bootstrap
- `containers/rating/entrypoint.sh` for containerized rating worker bootstrap
- `containers/aiassistant/entrypoint.sh` for containerized AI assistant bootstrap
- `containers/mailer/entrypoint.sh` for containerized mailer bootstrap
- `containers/similarity/entrypoint.sh` for containerized similarity bootstrap
- `containers/autojudge/entrypoint.sh` for containerized autojudge worker bootstrap
- `containers/healthmonitor/entrypoint.sh` for containerized health monitor
  bootstrap (Valkey-only: it never touches PostgreSQL or migrations)
- `containers/animator/entrypoint.sh` for containerized animator bootstrap (a
  schema consumer: it waits for `web`/`arena` to migrate, and never migrates)
- `CONFIG.md` for environment variable definitions
