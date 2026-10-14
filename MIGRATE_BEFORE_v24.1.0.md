# Similarity worker and result tables before v24.1.0

v24.1.0 adds source-code similarity analysis for closed Arena problem sets. It
brings one database migration and one new service, `noca-similarity`, a
single-replica worker with its own image. There is no report page yet: this
release prepares the data.

Migration `202610130001`, after `202610120002`, creates
`arena_similarity_runs` and `arena_similarity_pairs` and adds the integer
`arena_problem_sets.closure_generation`. It runs automatically through the
normal Web/Arena startup and needs no downtime.

Nothing else depends on the new service. Without it Web, Arena and every other
worker behave as before, and a closed list simply stays awaiting analysis.

## 1. Migrate

Confirm the v24.0.0 migrations are complete (see the
[v24.0.0 runbook](MIGRATE_BEFORE_v24.0.0.md)), follow your normal database
backup procedure, then apply the migration through the normal Web/Arena
container startup, or from the repository root with the target `.env`:

```bash
uv run python scripts/run_migrations.py
```

## 2. Add the service

1. Copy the layer templates the service reads and fill them in; see
   [docs/ENV_LAYERS.md](docs/ENV_LAYERS.md):

   ```bash
   cp .env.similarity.full .env.similarity
   ```

   The service also reads `.env.common`, `.env.database` and `.env.workers`,
   which you already have. Set `NOCA_WORKER_COMMAND_SECRET` if you want the
   dashboard's signed pause nudge; the durable pause works without it.
2. Add the `similarity` service from `docker-compose.yml.sample`, including its
   `stop_grace_period: 30s`. Build or pull `noca/similarity`: the image holds
   the pinned Dolos CLI, compiled at build time.
3. Run **one** replica. A second worker would analyse the same list twice.
4. Set `NOCA_SIMILARITY_WORKER_ID` to a stable value if you want a pause to
   survive recreating the container; otherwise it gets a new identity each time
   and starts unpaused.

The container waits for PostgreSQL, Valkey and the migrations and never runs
them, so it is safe to start before or after the Web and Arena deployments.

## 3. What happens next

- A list becomes due once it is closed **and** the rating worker's snapshot pass
  has run, so keep the rating worker deployed.
- The worker finds due lists by polling PostgreSQL every
  `NOCA_SIMILARITY_POLL_INTERVAL_SECONDS` (60 s by default). Lists closed before
  this release are processed by the same loop; there is no backfill script.
- Each list's results are stored in one transaction. A failed analysis is
  recorded once and is not retried; reopening the list clears it.
- Pause or resume the worker from the Arena administration dashboard, where it
  appears as "Similarity workers". The health monitor lists it as "Similarity".

Rollback: stop the service. The tables are derived data and are removed with
their list; an older image ignores them.
