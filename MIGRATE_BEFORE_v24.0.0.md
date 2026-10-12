# Frozen problem-set verdict counts before v24.0.0

v24.0.0 adds submission distributions to the class-report CSV. Migration
`202610110001`, after `202610100001`, creates
`arena_problem_set_verdict_count_snapshots` and adds the nullable
`arena_problem_sets.verdict_counts_frozen_at` marker. Existing accepted-problem
columns and the HTML report keep their meaning.
Follow-up migration `202610110002` requires positive submission counts and
known final verdicts. Databases already at `202610110001` must also apply this
migration; it preserves valid count snapshots, including backfilled rows.

New closures write counts with membership and result snapshots. Older frozen
sets initially have no marker: their new CSV blocks are empty until you run the
backfill below. No automatic backfill runs during the migration.

## Prepare and migrate

Use the v24.0.0 checkout or image and the environment for the target database.
Follow your normal database backup procedure before applying the migration.

1. Confirm the v23.2.0 migrations are complete. See the
   [v23.2.0 runbook](MIGRATE_BEFORE_v23.2.0.md) if upgrading from an earlier release.
2. Apply the migration through the normal Web/Arena container startup, or run
   this from the repository root with the target `.env`:

   ```bash
   uv run python scripts/run_migrations.py
   ```

3. Deploy every Arena and rating instance at v24.0.0 before backfilling, so all
   snapshot writers populate the count marker. Other workers continue to use
   their normal schema startup guard.

The migration adds structure without changing existing values. The new table
is written once per closure and deleted on reopening or account/set deletion;
no retention loop or per-submission writer updates it. The migration therefore
retains the default autovacuum settings.

## Preview and backfill historical sets

The script selects frozen sets that have membership history and no count marker.
It uses the same target database configuration as Arena. Preview first:

```bash
uv run python scripts/arena/backfill_problem_set_verdict_counts.py --dry-run
```

To restrict the preview to one set, append `--set-id UUID`. Inspect the reported
set names, IDs, count-row totals, and every `SKIPPED` reason, then write:

```bash
uv run python scripts/arena/backfill_problem_set_verdict_counts.py
```

The Arena image includes the script. After rebuilding and deploying the image,
run the preview and write pass inside the running container:

```bash
docker compose exec arena python /app/scripts/arena/backfill_problem_set_verdict_counts.py --dry-run
docker compose exec arena python /app/scripts/arena/backfill_problem_set_verdict_counts.py
```

Both modes take the shared `arena:derived-data` transaction lock before locking
candidate set rows. Snapshotting, reopening, purge, account deletion, and other
derived-data rebuilds wait until this pass finishes. Use a quiet maintenance
period for large histories, or run individual sets with `--set-id` to shorten
each transaction. The write pass commits once; an error rolls back the pass.
A dry run writes neither counts nor markers and releases its locks when the
script's session closes.

The backfill counts distinct attempts by their active judgment, excludes null
verdicts, and writes AC counts too, so the denominator is stored in the snapshot.
It writes a set only when every rebuilt best verdict matches the frozen result
and no snapshot problem has been purged. Empty or pending-only sets can be
reconstructed with zero rows and a populated marker. Already marked sets are
skipped on rerun without replacing their counts.

The check establishes consistency with the retained best verdicts. Historical
snapshots did not record the whole attempt distribution, so it cannot detect
every past change that left the best verdict unchanged.

## Interpret skipped sets and verify the result

`SKIPPED` sets retain a null marker. The report identifies purged problem keys,
or the user/problem pair whose reconstructed result differs or is absent from
the frozen results. Purged submissions cannot be recovered from membership or
best-verdict snapshots alone. Keep rejected sets unavailable unless you have an
independently verified historical source; do not set their marker manually.
The script exits successfully after reporting skips; review its output even
when the exit code is zero.

Confirm migration `202610110002` is applied and inspect coverage:

```sql
SELECT ps.id, ps.name, ps.verdict_counts_frozen_at
FROM arena_problem_sets AS ps
WHERE ps.membership_frozen_at IS NOT NULL
  AND EXISTS (
    SELECT 1 FROM arena_problem_set_membership_snapshots AS ms
    WHERE ms.problem_set_id = ps.id
  )
ORDER BY ps.name, ps.id;
```

Download a class report CSV. Each available set has 15 submission columns:
`Judged`, then count/percentage pairs for PE, WA, TLE, MLE, OLE, RE, and CE.
An unavailable set has 15 empty cells for every student and `Class average`, and
is excluded from submission totals. A set with zero judged submissions has
zero counts and empty percentages. See [CSV semantics](arena/docs/ROUTES.md#class-wide-report-csv)
and [shared snapshot services](docs/SHARED_SERVICES.md#arena_problem_set_snapshotspy).
If no set has count data, submission-total cells are empty for students and
`Class average`; an available set without judged submissions gives zero counts.

## Rollback

Downgrading removes all stored submission counts and their marker; the existing
membership and best-verdict snapshots remain. Preserve a database backup if you
need the new distributions later.

Stop v24.0.0 Arena and rating instances before downgrading. From a checkout or
image containing this migration, run:

```bash
uv run alembic downgrade 202610100001
```

Deploy v23.2.0 and restart the services. Never run v24.0.0 snapshot writers
against the downgraded schema.
