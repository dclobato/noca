# Reaper settings and judge diagnostics before v25.0.0

v25.0.0 changes how the autojudge recovers interactive judgments (issue #345) and
records a diagnostics history for them (issue #339). One part is breaking:
**the worker refuses to start when the reaper, watchdog, and lock settings leave
no margin between them.** Check your configuration before you deploy.

## 1. Check the reaper, watchdog, and lock settings

The worker validates these relations at startup and exits with a configuration
error when any of them fails:

| Rule | Defaults | Since |
| --- | --- | --- |
| `NOCA_JUDGE_REAPER_STALE_THRESHOLD_MINUTES * 60` > `NOCA_JUDGE_CUSTOM_VALIDATOR_WATCHDOG_SECONDS + 30` | 600 s > 330 s | **v25.0.0** |
| `NOCA_JUDGE_LOCK_TTL_SECONDS` > `NOCA_JUDGE_REAPER_STALE_THRESHOLD_MINUTES * 60` | 660 s > 600 s | earlier |
| `NOCA_JUDGE_LOCK_TTL_SECONDS` > `NOCA_JUDGE_PROFILING_REAPER_STALE_THRESHOLD_MINUTES * 60` | 660 s > 600 s | earlier |

The 30 s are the interactive cleanup grace that follows a case watchdog. The
default reaper threshold also rises from 5 to 10 minutes. Raising the reaper
threshold to satisfy the new rule can break the existing lock rule, so check
`NOCA_JUDGE_LOCK_TTL_SECONDS` whenever you change it.

An installation that relies on every default passes. The common failure is a
reaper threshold pinned to the old default with the watchdog left at its
default:

```text
NOCA_JUDGE_REAPER_STALE_THRESHOLD_MINUTES=5     # 300 s
NOCA_JUDGE_CUSTOM_VALIDATOR_WATCHDOG_SECONDS    # unset: 300 s
```

300 s is not greater than 330 s, so the worker stops with:

```text
NOCA_JUDGE_REAPER_STALE_THRESHOLD_MINUTES * 60 must be greater than
NOCA_JUDGE_CUSTOM_VALIDATOR_WATCHDOG_SECONDS + 30s of interactive cleanup grace
```

Fix it in the environment file that defines the variable, before deploying:

- Raise `NOCA_JUDGE_REAPER_STALE_THRESHOLD_MINUTES` (we recommend the new
  default, `10`), and keep `NOCA_JUDGE_LOCK_TTL_SECONDS` above it in seconds.
- Or lower `NOCA_JUDGE_CUSTOM_VALIDATOR_WATCHDOG_SECONDS`. A five-minute reaper
  stays valid with a 60 s watchdog, provided compilation, preparation, and
  persistence also fit in the window.

The reaper threshold now measures time **without progress** for submissions
and solution tests, interactive or standard: each case attempt renews the job's
timestamp and lock. A long judgment that keeps advancing is no longer requeued,
so you don't need a large threshold to protect it; it only has to exceed the
longest single step (compilation, or one case). Profiling and validator-candidate
jobs still measure time since dispatch, so keep their thresholds above their
longest runtime.
`docs/CONFIG.md` describes each variable.

You can validate the settings without starting the worker. From a v25.0.0
checkout or image, with the deployment's environment loaded:

```bash
uv run python -c "from autojudge.config import settings"
```

The command prints nothing when the configuration is valid.

## 2. Apply the migration before starting new workers

The release carries one additive migration, `202610260001`, which creates
`judge_dispatches` and `judge_case_attempts`. It does not touch existing rows
and has no backfill.

<!-- prettier-ignore -->
> [!NOTE]
> An earlier development build used revision `202610250002`, with tables named
> `interactive_dispatches` and `interactive_case_attempts`. It was never
> released. If a database of yours was migrated from an unreleased `master`
> checkout to that revision, run `alembic downgrade 202610250001` from that same
> checkout before deploying v25.0.0; Alembic refuses to run against a revision
> it doesn't know.

1. Deploy v25.0.0 and run the migrations (`scripts/run_migrations.py`, or let
   the container do it).
2. Start the v25.0.0 workers. The worker container waits for the schema head
   it expects and never migrates by itself.

v24.x workers keep running against the migrated schema: they ignore the new
tables, so their judgments simply record no history. Rolling the workers in any
order is safe.

## 3. What to expect afterwards

- Interactive and standard judgments, and solution tests, dispatched by a
  v25.0.0 worker record one row per dispatch and one row per case attempt. Judgments recorded earlier have no
  dispatch rows and stay identifiable as incomplete history; nothing is
  rebuilt from `max_wall_time_ms`.
- When the reaper requeues a job, it writes `requeued_at` on the job's Valkey
  hash. Older workers ignore the field.
- Standard judgments now renew their queue ownership before every case, like
  interactive ones, so a long standard judgment that keeps advancing is no
  longer requeued. The reaper threshold must still exceed one standard case:
  the problem's time limit times its repetitions, plus compilation before the
  first case.
- Contest backups do not export the diagnostics history, and Contest removal
  deletes it.

## 4. Rolling back

Rolling the workers back to v24.x needs no schema change. To remove the tables,
run `alembic downgrade 202610250001` from a checkout or image that still
contains v25.0.0. The downgrade drops only the diagnostics history;
transcripts and verdicts are untouched. If you restore a v24.x worker, its
configuration rules no longer apply, but the values that pass v25.0.0 remain
valid there.
