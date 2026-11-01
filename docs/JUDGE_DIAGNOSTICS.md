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
| `interrupted` | `judge_failed` | The pipeline persisted `FAILED` (no verdict) and returned: a problem without a usable custom validator, or a validator that fails to compile. A missing language, a test-file mismatch or no container are operational: they close as `error` and the judgment is retried or held. |
| `interrupted` | `validator_failure` | Interactive only: the validator exited uncleanly twice on one case. |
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

Both tables live as long as their owner and are deleted by cascade or by
Contest removal. Contest backups don't export them. A dispatch gets one insert,
one update when its case loop starts, and one closing update; case rows are
insert-only. With no retention loop, default autovacuum applies. Each Arena
`AC` case adds one fenced insert and commit.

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
a year, linearly and without a ceiling. Two factors raise the volume:

- A rejudge writes every case again in a new dispatch, so rejudging a whole
  Contest doubles its rows.
- Contest volume arrives in bursts on contest days instead of spreading over
  the month.

Issue #358 tracks a retention loop that deletes the history after 90 days.

Judgments recorded before the history existed have no dispatch rows. Treat them
as incomplete history.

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
