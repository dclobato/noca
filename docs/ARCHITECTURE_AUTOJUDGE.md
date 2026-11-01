# NOCA Autojudge Module Architecture

This document describes the `autojudge/` module: the asynchronous worker that
consumes queued judgments, compiles and runs untrusted submissions inside
containers, and writes verdicts back. It is deliberately short, because the
judge's internals are documented where they are implemented; this page states
what the module owns and points to the documents that cover the rest. Read
[ARCHITECTURE.md](ARCHITECTURE.md) first for the boundary that keeps the judge
isolated from the HTTP processes.

Related references:
- [ARCHITECTURE.md](ARCHITECTURE.md) for the system overview and the infrastructure boundary
- [autojudge/docs/AUTOJUDGE_INFRA.md](../autojudge/docs/AUTOJUDGE_INFRA.md) for worker isolation, queue protocol, and container execution details, including how a per-run time limit becomes a test case's shared budget and the run-phase watchdog that outlives it
- [DATA_FLOW_FROM_SUBMISSION_TO_VERDICT.md](DATA_FLOW_FROM_SUBMISSION_TO_VERDICT.md) for the submission lifecycle
- [CONTAINER_STARTUP_OPTIONS.md](CONTAINER_STARTUP_OPTIONS.md) for the judge container Dockerfile and startup behavior
- [ARCHITECTURE_RUNTIME.md](ARCHITECTURE_RUNTIME.md) for the judging architecture and the communication model with `web`

## Responsibilities

The autojudge module is a separate async worker process. It owns queued submission
and profiling jobs, Docker container pool management, compilation, isolate-based
execution, result persistence, stale in-flight recovery, startup and periodic
reconciliation of non-terminal jobs missing from the queue (recovering jobs lost
between a producer's DB commit and its follow-up enqueue), zombie container
cleanup, and worker heartbeat health monitoring.

Submissions and solution tests renew their inflight timestamp and lock before
every case attempt, in both judge modes, through one attempt-token-fenced Lua
operation (`refresh_job_progress`). The reaper therefore measures inactivity
for these executions, rather than the total duration of the test suite.
Renewal stops with execution progress; a process heartbeat cannot keep an
abandoned evaluation alive. Profiling and validator-candidate jobs retain their
dispatch-based recovery deadline. The standard judge renews from
`autojudge/standard_case_attempts.py`, the case step shared by the Contest,
Arena, and solution-test loops, which also owns the single retry after a
recoverable sandbox failure and the container swap it needs. See the
[recovery boundary](../autojudge/docs/AUTOJUDGE_INFRA.md#recovery-boundary-reconciler-vs-reaper)
for configuration and ownership details.

Contest judgments also persist `last_progress_at` on the judgment row at
claim, compilation boundaries, and case checkpoints. The database clock and
row lock govern both renewal and stale recovery, so an exhausted attempt can
reach hold after its worker and all Valkey metadata are lost. Diagnostics are
not a progress lease. Existing per-table autovacuum tuning covers these writes.

Every submission and solution-test dispatch also keeps a diagnostics history in
two shared tables. Right after a pipeline claims its owner,
`autojudge/db/_judge_diagnostics.py` opens one `judge_dispatches` row under a
row lock on the attempt's claim, with the judge mode taken from the problem's
`validator_type`; `dispatch_job` closes it by attempt token after the job's
terminal write. Case rows go to `judge_case_attempts`, inside the transaction
that records each case result, or alone and claim-fenced when a case has no
result row. The interactive bridge supplies traffic counters and phase timings
from `autojudge/interactive_metrics.py`; the standard judge supplies the real
repetition count. The reaper stamps `requeued_at` on the job hash, and
`dispatch_job` reads it once to record the dispatch's queue time. See the
[judge diagnostics history](JUDGE_DIAGNOSTICS.md) for each measure and its
retention.

Infrastructure failures do not become contestant verdicts, in Arena or in a Contest. Compilation,
Docker, pool, database, and unexpected worker failures abort the current attempt
while its queue ownership remains available to the stale-job reaper. The Arena
judgment row stores a bounded attempt count, a low-cardinality reason, and a retry
deadline; `submission_judgments` has the same columns, and both kinds share the
budget and delay rules in `autojudge/recovery_policy.py`. Exhaustion places the
non-terminal judgment on a durable hold. An Arena hold is resumed by the operator
recovery command; a Contest hold is recovered by staff through the audited rejudge.
A Contest judgment still ends as `FAILED` only when the problem has no usable
custom validator or its validator does not compile. A process-wide cooldown slows intake
after repeated failures so every worker slot does not amplify the same outage.
Interactive judging types its worker-local failures the same way
(`autojudge/interactive_failure.py`), including an active validator that fails
to compile, so one broken worker can't trigger validator crash containment and
disable a problem everywhere.

It also owns one piece of Arena progress state. Every Arena judgment that
finishes with a verdict or `FAILED` reconciles the
submitter's `arena_problem_solvers` row against the submissions that are still
Accepted (`autojudge/db/_arena_solver.py`), so a rejudge that withdraws an AC
stops the user counting as a solver and one that moves the first AC re-anchors
`solved_at`. The write happens in the judgment's own transaction under a
per-`(user, problem)` advisory lock. The derived counters in
`arena_problem_ratings` are not maintained here -- the rating worker rebuilds
them from these rows, and the judge cannot safely increment them because an
absent solver row does not distinguish a first solve from a withdrawn one. See
[DATA_FLOW_FROM_SUBMISSION_TO_VERDICT.md](DATA_FLOW_FROM_SUBMISSION_TO_VERDICT.md).

## What the judge shares with the other modules

The judge never imports `web` or `arena`. It reads and writes the shared schema
through its own focused data access layer (`autojudge/db/`), ignores the ORM
hooks the web module layers on top of the same tables, and reads test-case
files directly from the domain subdirectory of `NOCA_PROBLEM_TESTCASE_DIR`. Its
container is a pure schema consumer: the entrypoint waits for the schema to
reach the head revision it expects rather than running migrations itself, so a
mismatched worker image cannot drive the schema during a rolling deploy.

Several behaviors the judge implements are documented with the feature that
needs them rather than here:

- Custom interactive validators, the per-test-case replay, and the stall
  watchdog are in [ARCHITECTURE_SHARED.md](ARCHITECTURE_SHARED.md).
- The non-scoring solution-test jobs, which the worker processes without a
  Valkey handle so they can never publish a verdict or touch the scoreboard,
  are in [ARCHITECTURE_WEB.md](ARCHITECTURE_WEB.md).
- Pause and resume from the Arena dashboard, which the judge reconciles from
  PostgreSQL on every poll, is in [ARCHITECTURE.md](ARCHITECTURE.md) and
  [SHARED_SERVICES.md](SHARED_SERVICES.md).


## Complete-history report invalidation

`open_db(..., report_valkey=...)` supplies the runtime used by committed
Contest writers to rotate the shared report generation. Judgment transitions,
retry/hold, dispatch open/close, and standard/interactive case commits invoke
`db/_history_invalidation.py` after durability. The helper resolves the Contest
owner, releases its read transaction, and treats cache failure as best-effort
within a fixed one-second budget;
it cannot turn a committed judge result into an operational failure.
Worker and reconciler connections provide this runtime. Arena and solution-test
dispatches have no Contest judgment owner and cause no Contest invalidation.
