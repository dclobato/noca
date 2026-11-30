# Judge diagnostics history

The judge keeps a diagnostics history of every dispatch of a Contest judgment,
an Arena judgment, or a solution-test run, in both judge modes. It records
timing and resource measures for every case attempt and every dispatch, without
protocol text or program output, so you can tell queue time, execution time,
discarded work, and the slowest case apart after the fact. Admin pages read it
(see [Who sees the history](#who-sees-the-history)); issue #348 consumes it for
the [submission lists](#reaper-requeues-in-the-submission-lists).

The history was introduced for interactive judgments (issue #339) and extended
to the standard judge (issue #347). Interactive-only details, such as bridge
counters and the retained conversation, are described in the
[interactive validator guide](custom-validator/INTERACTIVE_VALIDATOR.md#diagnostics-history).

## Dispatches

`judge_dispatches` holds one row per dispatch. The pipeline opens it right after
`set_*_dispatched` claims the owner, before language lookup, validator
preparation, or compilation, so a compilation error or an infrastructure
failure still leaves a row. Exactly one owner column is set:
`submission_judgment_id`, `arena_judgment_id`, or `solution_test_run_id`.

A row records:

- `judge_mode`: `interactive` or `standard`, taken from the problem's
  `validator_type` when the dispatch opens. That column is the problem's
  immutable validation strategy, and the pipeline chooses its path from it.
- `attempt_token` and `worker_id`, copied from the dispatch's claim.
- `queued_at` and `queued_at_source`: the owner's creation (`created`) or the
  last reaper requeue (`reaper_requeue`), read from the job's `requeued_at` hash
  field. `requeue_count` is the reaper count at dispatch.
- `dispatched_at`, the owner's `started_at` stamped by this dispatch.
- `cases_started_at`, stamped once when the case loop starts. It is NULL when
  the dispatch ended before running any case, for example on a compilation
  error.
- `finished_at`, `state`, and `end_reason`, written by `dispatch_job` once the
  whole job has ended, after the owner's terminal write.

The closing states and reasons are:

| State | Reason | Meaning |
| --- | --- | --- |
| `completed` | `verdict` | The verdict, including `CE`, was persisted. |
| `interrupted` | `judge_failed` | The pipeline persisted `FAILED` (no verdict) and returned: a problem without a usable custom validator, a validator that fails to compile, or an output checker's contract failure (exit `3` or an undocumented code). A missing language, a test-file mismatch or no container are operational: they close as `error` and the judgment is retried or held. |
| `interrupted` | `validator_failure` | The interactive validator, or the output checker, failed by its own fault twice on one case. |
| `interrupted` | `ownership_lost` | Another attempt took the run over. |
| `interrupted` | `error` | An exception ended the job, including a failed terminal write. |
| `abandoned` | `superseded` | A later dispatch of the same owner opened while this one was still `active`. |
| `active` | none | Still running, or cancelled (a cancelled worker leaves its row `active`). |

Opening a dispatch locks the owner row while it still carries the attempt's
claim, so it is serialized with any dispatch taking the run over: the
successor's claim waits for that commit. Inside the same transaction, earlier
rows still `active` become `abandoned`, and their `finished_at` stays NULL,
because the judge doesn't know when they stopped. An attempt that has already
lost its claim opens nothing and can never abandon its successor. If the
abandoned attempt later observes its own end, it records that real time and
stays `abandoned`, which shows how long the discarded work kept running.

## Case attempts

`judge_case_attempts` holds one row per execution attempt of a case, keyed by
`(dispatch_id, test_case_ordinal, attempt_number)`. A rerun of the whole
judgment is a new dispatch, never a new attempt number.

Every row records `started_at`, `finished_at`, `duration_ms` (worker-observed,
excluding the queue renewal and the database write), the contestant's
`wall_time_ms` and `memory_kb`, and the `verdict`. The two modes differ in
granularity and in which columns they fill:

| Column | Interactive | Standard |
| --- | --- | --- |
| `attempt_number` 2 | Retry after an unclean validator exit | Retry after a recoverable sandbox failure (`isolate_runtime`) |
| `duration_ms` | From before acquiring the container pair until the result is finalized | Across every repetition of the attempt |
| `wall_time_ms` | One run of the contestant | Total of the repetitions (the value stored in the result tables) |
| `repetitions_run` | NULL | Runs performed: fewer than configured when a run failed or the shared budget ran out |
| `output_bytes` | NULL | Peak output across the runs |
| `acquire_ms`, `setup_ms`, `conversation_ms`, `finalize_ms` | Phase timings | NULL |
| `user_lines`, `validator_lines`, `user_bytes`, `validator_bytes` | Bridge counters | NULL |
| `crash_reason`, `watchdog_stalled_side` | Validator crash and watchdog details | NULL |
| `failure_reason` | NULL | `isolate_runtime` or `internal_error` on an attempt that raised |

A NULL interactive-only column on a standard row means "not applicable," never
zero. The pages print "Not applicable" for it.

In the standard judge, an attempt that raises is recorded before the exception
is acted on. A recoverable sandbox failure writes attempt 1 with
`isolate_runtime`, and only then releases its container and retries. Any other
failure writes the attempt with `internal_error` and ends the dispatch with
`error`. If recording itself fails, an ownership loss takes precedence over the
execution error, so the attempt never persists `FAILED`; any other recording
error is logged and the execution error stands.

An output-checker judgment (#381) runs the standard pipeline and is recorded
with `judge_mode = standard`. A case's row carries the checker's verdict; when
the checker failed internally the row keeps the contestant's measurements with
no verdict and `internal_error`, since that failure ended the dispatch. Checker
retries are not case attempts: they live in the owner's
`*_output_checker_attempts` table (see
[DATA_FLOW_FROM_SUBMISSION_TO_VERDICT.md](DATA_FLOW_FROM_SUBMISSION_TO_VERDICT.md#output-checker-judging)).

## Writes and ownership

Case rows are written in the transaction that already records the case result
whenever there is one: the Contest result, the solution-test result, the Arena
failing case, and the interactive attempt record. That adds no commit. Two
cases have no result row of their own and are written alone, fenced on the
claim in the same statement: an Arena case that ended `AC`, and an attempt that
raised. A failed standalone write is rolled back before it propagates, so the
connection stays usable for the retry and the terminal write.

An attempt that lost its claim writes nothing, and its rows belong to its own
dispatch, so it can never change the current dispatch's history.

## Measures

These measures derive from the history. Missing values stay missing; nothing is
rebuilt from `started_at`, `max_wall_time_ms`, or intervals that mix queue and
execution.

| Measure | Source |
| --- | --- |
| Queue time of a dispatch | `dispatched_at - queued_at` |
| Duration of a dispatch | `finished_at - dispatched_at`, including the terminal write; unknown when `finished_at` is NULL |
| Total since creation | Owner `finished_at - created_at` |
| Cases a dispatch finished | Its decisive case rows: a verdict, an attempt 2, or an `internal_error` |
| Slowest case | The owner's `max_wall_time_ms`, a separate measure |

The page identifies the current attempt by the owner's claim token, not by the
newest row. Contest and Arena judgments stop at the first case that is not
`AC` in both modes, so the last decisive row tells where a dispatch stopped.
Standard solution tests run every case; interactive solution tests stop at the
first case that is not `AC`, like interactive judgments.

## Reaper requeues in the submission lists

The admin submission lists show how many times the reaper recovered a judgment
and put it back in the queue (issue #348). Two lists carry the column: the Arena
admin dashboard list (`/admin/dashboard/submissions`) and the Contest runs list
(`/c/{slug}/runs/`, including its HTMX partial `/runs/list`) for non-team
viewers. The Arena admin user-profile "Submissions" tab doesn't carry it.

The count is the largest `requeue_count` among the dispatches of the judgment
the row shows. In the Arena that is the active judgment, the newest one not
superseded. In the Contest it is the run's newest judgment, the one the row
already shows and the one the review page's diagnostics read. Each dispatch
copies the reaper count from the job's queue hash when it opens. The rule takes
the maximum, not the newest row's value, because reconciliation rebuilds a lost
queue hash with a count of 0. It does not count rows whose `queued_at_source` is
`reaper_requeue`.

| Judgment | Cell |
| --- | --- |
| Has dispatches, status `DONE`, `FAILED`, or `SUPERSEDED` | The maximum |
| Has dispatches, still running | The maximum, marked provisional |
| No dispatch, `QUEUED` | `0`, marked provisional: it was never dispatched |
| No dispatch, any other status | "Not available": the judgment predates the history, or its dispatch row was never opened |

A provisional count can lag by one. After a requeue, the job waits in the queue
with its new count, and the dispatch that records that count opens only when a
worker claims it. Nothing is estimated from `started_at` or other timestamps.

The count is reaper recovery only. It isn't a case retry, a resubmission, or a
rejudge. In the Arena it also isn't `operational_attempt_count`, the separate
budget of retries after infrastructure failures that can hold a judgment. A
footer under each list says so.

An Arena admin "Re-enqueue" of a `FAILED` judgment resets that judgment in place
and starts a new job at count 0, so its earlier dispatches, and their count,
stay in the maximum. "Force rejudgment" creates a new judgment, which starts
again.

Each page runs one aggregate query (`MAX(requeue_count) ... GROUP BY` the owner
column), served by the owner's partial index, and reads no case rows or
transcripts. The counts are computed only for the roles that see the history
(see [Who sees the history](#who-sees-the-history)), so a team request never
runs the query. Neither list sorts or filters by the count.

## Retention and write cost

The history only serves operational diagnosis: investigating a slow or
requeued judgment, answering a contested verdict after a contest, and
comparing behavior before and after a deployment. Each has a horizon of days
to weeks, so the history is kept for `NOCA_JUDGE_DIAGNOSTICS_RETENTION_DAYS`
(default 90) and then deleted without consolidation. A pruned judgment reads
exactly like one judged before the history existed. Contest removal still
deletes its rows by cascade, and Contest backups don't export them.

### Retention rule

Retention is decided per owner (a Contest judgment, an Arena judgment, or a
solution-test run), never per dispatch. Deleting only the old dispatches of a
re-dispatched owner would leave holes that the current-attempt and
discarded-work reading above would misinterpret. An owner's dispatches and
case rows are deleted together once all of these hold:

1. its most recent `dispatched_at` is older than the retention window. The cut
   uses `dispatched_at` because it is always set; an abandoned dispatch has no
   `finished_at`;
2. its status is terminal (`DONE`, `FAILED` or `SUPERSEDED`). A queued,
   dispatched or still-judging owner keeps its history however old it is,
   including a long run that keeps renewing its progress;
3. no `active` dispatch carries the owner's current `attempt_token`. A
   terminal status alone does not stop every write. The worker's status
   transitions (`JUDGING` and `DONE`, in all three domains) are
   fenced on the claim and on a non-terminal status, so an attempt cannot
   revive a terminal owner. Case-result and diagnostic inserts are fenced on
   the token only, so an attempt whose terminal owner still carries its token
   could keep adding case rows. An `active` dispatch with an older token has
   lost the claim, so its fenced writes match nothing and it doesn't protect
   the owner.

No route leaves a superseded owner claimed by a running attempt (#372):

- Arena force rejudge refuses a queued or running judgment. It accepts a held
  one and clears its `attempt_token` while superseding it, because one hold
  path keeps the failing attempt's token. `DONE` and `FAILED` judgments keep
  their token when superseded, because the current-attempt reading above
  depends on it.
- The Arena `rejudge-all` locks the problem's submission rows first and then,
  in a second statement, skips every submission with a non-terminal judgment, so
  it also skips one an individual rejudge queued while it waited (#14).
- The Contest rejudge refuses queued or running judgments, and its holds clear
  the claim.

Owners that never satisfy rule 2 or 3 keep their few rows. This covers:

- a judgment stuck before finishing, which needs operator recovery anyway;
- a worker that died while still holding the claim, for example between its
  terminal write and the close of its dispatch;
- an Arena judgment superseded while running before #372, whose token was never
  cleared.

The rule never guesses whether such an attempt is still running.

### The retention loop

`shared/services/judge_diagnostics_reaper.py` runs in both HTTP runtimes,
like the security-event reaper, each over the owners it produces:

- Web prunes Contest judgments and solution-test runs, because solution tests
  belong to Contest problems.
- Arena prunes Arena judgments.

A Web-only or Arena-only deployment therefore still bounds its own history.
The loop runs one cycle at startup and then one every
`NOCA_JUDGE_DIAGNOSTICS_REAPER_INTERVAL_SECONDS` (default daily). Setting the
retention to `0` disables it.

`shared/services/judge_diagnostics_retention.py` deletes up to 200 owners per
transaction, which keeps every lock short:

- A transaction-scoped advisory lock per domain keeps two replicas from
  pruning the same domain at once. A replica that is refused the lock stops its
  pass for that domain.
- The owner rows are locked `FOR UPDATE SKIP LOCKED`, the same row lock
  `open_judge_dispatch` takes before inserting a dispatch, and the rule is
  checked again under that lock. A dispatch committed before the lock is seen
  by the recheck. One opened afterwards waits for the commit. An owner a worker
  holds is skipped and retried in the next cycle.
- The batches walk owner ids in order with a cursor, so skipped owners never
  stall a pass.
- Case rows are deleted explicitly before their dispatches. The foreign key
  would cascade on PostgreSQL, but the explicit delete also counts them.

After each committed Contest batch, the loop rotates the report generation of
the affected contests. A cached `submissions-history.pdf` therefore never keeps
showing deleted dispatches, and a later failing batch cannot skip the rotation
of an earlier one.

Candidates are found by grouping `judge_dispatches` by owner. The cost
therefore follows the retained history, not every judgment ever made, most of
which have no history. No index was added for it. On PostgreSQL with 15,000
dispatches over 12,000 Arena judgments, among 112,000 judgments in all, one
batch's candidate query took about 27 ms. It was one pass over the history
table plus primary-key lookups.

### Write cost

A dispatch gets one insert, one update when its case loop starts, and one
closing update; case rows are insert-only. Each Arena `AC` case adds one fenced
insert and commit. Because the loop deletes whole histories in bulk, migration
`202611070001` gives both tables the log-table autovacuum settings of
`202607180003`:

- vacuum and analyze scale factors of 0.05 and thresholds of 100;
- an insert-driven vacuum scale factor of 0.05, so visibility maps and
  freezing keep up with appended case rows.

A case row costs about 300 bytes on disk. The row itself takes 160 bytes for a
standard case and 184 bytes for an interactive one, as `pg_column_size`
reports, or about 190 bytes with page overhead. The two indexes add about 120
bytes because identifiers are `varchar(36)`: about 55 bytes for the primary key
and 65 bytes for `uq_judge_case_attempts_case`. A dispatch row adds a few
hundred bytes per judgment, not per case.

A judgment writes one row for each case it runs. The standard judge stops at
the first non-`AC` case, so a rejected judgment writes rows only up to the
failing case, and a compilation error writes none. An `AC` judgment writes
every case of the problem. The largest Arena problem has 426 cases, about
130 KB of rows per accepted judgment.

The following table estimates the volume from the judgments recorded through
October 26, 2026, most of them before the history existed. It counts the cases
each judgment ran: every case for `AC`, the cases up to the stored failing case
otherwise, and none for a compilation error.

| Month | Arena judgments | Arena case rows | Contest case rows |
| --- | --- | --- | --- |
| June 2026 | 1,575 | 11,986 | — |
| July 2026 | 306 | 1,574 | — |
| August 2026 | 517 | 4,052 | — |
| September 2026 | 1,691 | 12,233 | 24,199 (1,712 judgments) |
| October 2026, through the 26th | 1,162 | 9,894 | — |

The Arena averages 7 to 8 case rows per judgment, because many submissions fail
early. At the September 2026 peak, about 36,000 case rows take about 11 MB,
plus 1 to 2 MB of dispatch rows. At that pace the history grows by about 150 MB
a year without retention. Two factors raise the volume:

- A rejudge writes every case again in a new dispatch, so rejudging a whole
  Contest doubles its rows.
- Contest volume arrives in bursts on contest days instead of spreading over
  the month.

With the 90-day window, the September pace caps both tables at about 35 to
40 MB, a stable ceiling instead of linear growth.

Judgments recorded before the history existed, and judgments whose history the
retention loop deleted, have no dispatch rows. Treat both as incomplete
history. The pages show the same "not available" state for them, and the
requeue column shows "Not available", never zero.

## Who sees the history

The Contest review page shows the history to Uberadmins, contest admins, and
judges. The Arena detail page shows it to Arena admins only. Both pages show it
for interactive and standard problems, from the judgment the page shows,
including one that ended in an internal failure. Both fragment routes check the
role themselves, so hiding the section is not the only guard. Solution tests
record a history but have no page for it.

The reaper requeue column follows the same audience: Arena admins on the Arena
list, and Uberadmins, contest admins, and judges on the Contest runs list. Teams
never get it, from the page, the HTMX partial, or the live-update stream, whose
payload carries no row content.

## Related documents

- [Submission to verdict data flow](DATA_FLOW_FROM_SUBMISSION_TO_VERDICT.md)
- [Autojudge architecture](ARCHITECTURE_AUTOJUDGE.md)
- [Shared services: judge diagnostics read model](SHARED_SERVICES.md)


## Complete contest history export

The Web administrative `submissions-history.pdf` report includes every
judgment and recorded dispatch, ordered chronologically. Shared
`contest_history_dispatches.py` selects dispatches and their last case in two
set queries. The last-case outcome is separate from the attempt outcome:
only the completed dispatch whose claim matches the judgment can receive
that judgment's AutoJudge verdict. An older attempt never receives a later
verdict. Missing end times remain unavailable and have no execution duration.
An active row that lost its claim is explicitly marked abandoned/unobserved.

The worker invalidates the report generation after committed dispatch open,
case-loop start, validator-failure notes, case writes, and dispatch close.
Judgment state, operational retry, and hold commits invalidate it too.
Arena and solution-test owners do not rotate Contest report generations.
The normal submission diagnostics page retains its existing detailed reader.
