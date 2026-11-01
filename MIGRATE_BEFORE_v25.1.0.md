# Bounded retry and hold for Contest judgments before v25.1.0

v25.1.0 gives Contest (Web) judgments the same durable recovery Arena already
has (issue #365). An infrastructure failure (missing language, pool, Docker, a
test-file mismatch, a validator that exits uncleanly) no longer ends the
judgment as `FAILED`: it is retried up to `NOCA_JUDGE_REAPER_MAX_REQUEUE_COUNT`
times and then held for staff. **An old worker must never run against the
migrated schema, and a new worker needs the migrated schema.** Roll out in this
order. There are no new settings.

## 1. Pause intake and let in-flight work finish

Stop Web from enqueuing (or accept that new submissions wait in PostgreSQL), and
wait until no Contest judgment is `DISPATCHED` or `JUDGING`:

```sql
SELECT status, count(*) FROM submission_judgments
WHERE status IN ('DISPATCHED', 'JUDGING') GROUP BY status;
```

## 2. Migrate

```bash
uv run alembic upgrade head
```

`202610300001` adds six columns to `submission_judgments`
(`operational_attempt_count`, `last_operational_reason`, `retry_not_before`,
`held_at`, `hold_reason`, `last_progress_at`) and the partial index
`ix_submission_judgments_recoverable`. No table is added and the existing
autovacuum tuning already covers the table.

`last_progress_at` is the attempt's durable progress checkpoint. Existing
non-terminal, unheld judgments receive the migration's database timestamp,
granting a full stale-threshold grace period before recovery can infer
abandonment. Claims and compilation/case checkpoints then renew progress using
the database clock. It is independent of optional diagnostics and disposable
Valkey keys.

The attempt counter is backfilled once from the audit log: one
`STATUS_CHANGE` to `DISPATCHED` per past claim. A judgment that is
`DISPATCHED` or `JUDGING` at migration time and has no such audit row has an
unknown budget; the migration holds it as `budget_unknown` instead of granting a
fresh one. If you drained in step 1 there are none.

## 3. Replace every autojudge worker, then resume

Replace all autojudge replicas before resuming intake. An old worker still writes
`FAILED` for these causes and ignores holds.

## 4. Review `budget_unknown` holds

```sql
SELECT id, submission_id, status FROM submission_judgments
WHERE hold_reason = 'budget_unknown' AND held_at IS NOT NULL;
```

Staff recover each one with *Recover Submission* on the review page. The
action supersedes the held judgment and queues a fresh one.

## Rolling back

`alembic downgrade 202610290001` drops the columns and the index; held judgments
lose their hold and become ordinary non-terminal judgments again, so drain them
first.
