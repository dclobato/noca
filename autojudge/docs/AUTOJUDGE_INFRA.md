### (Auto)Judge Infrastructure

- The judge worker is a separate async process in `judge/` and does not import from `web/`.
- API and judge communicate only through PostgreSQL, Redis, and the shared test-case filesystem.
- Worker concurrency is fixed-width: one async consumer loop per slot, plus a reaper loop and a reconciler loop.
- Queue protocol:
  - priority queue: `judge:queue:priority`
  - normal queue: `judge:queue:pending`
  - inflight list: `judge:queue:inflight`
  - per-job hash: `judge:job:<job_id>` — the id is a `judgment_id` for web/Arena submissions, a `profiling_run_id`, a `validation_id`, or a `solution_test_run_id`, depending on `job_kind`
    - expected fields for web jobs: `judgment_id`, `contest_id`, `is_rejudge`, `requeue_count`, `job_kind`
    - expected fields for Arena jobs: `judgment_id`, `submission_id`, `user_id`, `problem_id`, `language_id`, `requeue_count`, `job_kind`
    - optional traceability field: `submission_id`
    - rollout compatibility: older hashes may miss `contest_id`; tooling must bucket them as unknown
    - expected fields for solution-test jobs: `solution_test_run_id`, `contest_id`, `problem_id`, `language_id`, `requeue_count`, `job_kind`
    - `job_kind` distinguishes normal `submission`, `arena_submission`, `profiling` (Auto-Limit), `custom_validator_validation`, and `solution_test` jobs
    - `requeued_at` (epoch seconds) is written by the reaper with each requeue; the next dispatch reads it, with `requeue_count`, to record its queue time in `judge_dispatches`
  - result channel: `judge:results`
- Non-scoring solution tests (`job_kind=solution_test`) are staff-triggered runs
  of a candidate solution against a contest problem's real compiler, sandbox,
  limits, test cases, and custom validator. They share the contestant
  priority/pending queues and the same `priority=contest.is_running` rule, and
  their processor takes no Valkey handle at all. Publishing a verdict event,
  invalidating the scoreboard cache, or creating a balloon task is structurally
  impossible rather than test-enforced. Results land in `solution_test_runs` /
  `solution_test_case_results`; ordinary case rows snapshot input, expected
  output, and submission output with a 10 KB cap per value.
- Exhaustion tombstone: when a `solution_test` job exceeds `REAPER_MAX_REQUEUE_COUNT`, the reaper does **not** delete its job hash. It rewrites the hash with `reaper_dropped=true` (the same treatment `custom_validator_validation` gets) and clears the lock and inflight entries. Deleting the hash would make the run look like missing queue state and resurrect it on every pass. The reconciler detects the tombstone inside its atomic decision, marks the run `FAILED` with an explanatory `error_message`, and only then deletes the hash.
- Jobs are intentionally lightweight in Redis. The worker dequeues a bare `job_id`, reads `job_kind` from that job's hash to pick a pipeline, and loads the full payload for that kind from PostgreSQL.
- Arena jobs share the normal pending queue and the same compile/run containers as web
  jobs. Every job reads its test cases through one snapshot path,
  `load_test_case_snapshot`: case rows from the domain's table and content from
  `<NOCA_PROBLEM_TESTCASE_DIR>/arena/<problem_id>/NNN.in|out` for Arena or
  `<root>/contest/<problem_id>` for web jobs, once per dispatch and before compiling.
  The Arena adapter stores only the first non-AC test result and does not publish
  `judge:results` events.
- The worker uses a Redis `SET NX` lock keyed on the dequeued `job_id` (`judge:lock:<job_id>`), whatever its kind, to avoid duplicate processing after requeue races.

### Attempt claims: why the lock is not enough

The Valkey lock does not make a run single-writer. The reaper deletes it and
requeues a job whose inflight timestamp exceeds its staleness threshold
(`_REAP_STALE_JOB_SCRIPT`). Submissions and solution tests refresh that
timestamp at case-attempt boundaries, in both judge modes; profiling and
validator-candidate jobs retain the dispatch time.
A worker can stall past the threshold and resume after recovery, so two
attempts can still execute concurrently. They can share a `worker_id`: a
replacement can run on the same host or process, so that id cannot distinguish
their ownership.

The claim can. Every `set_*_dispatched` accessor stamps an **attempt token** — the
dispatch's Valkey lock token, which is already attempt-scoped (`worker_id:uuid4`), so the
database and the queue agree on who holds the job. It is stored in `attempt_token` on all
four worker-owned run tables: `submission_judgments`, `arena_submission_judgments`,
`profiling_runs`, and `solution_test_runs`. The status fence on dispatch is deliberately
*not* a claim (`DISPATCHED`/`JUDGING`/`RUNNING` are accepted, since taking a run over from
a stalled attempt is the whole point of the requeue); stamping the new token is what
revokes the older attempt's right to write.

Every subsequent write of an attempt is then fenced on the token it stamped:

- `set_*_judging` / `set_*_running` and `set_*_done` update
  `WHERE id = … AND attempt_token = …`, so a stale attempt finishing late cannot overwrite
  the new owner's verdict, append a second terminal audit row, re-notify the user, re-run
  first-solve accounting, or — for profiling — publish its `problem_language_limits` over
  the new owner's. `set_profiling_done` takes the claim *before* writing the limits, in the
  same transaction, so a lost claim leaves nothing behind.
- `record_arena_test_data_generation` and `record_contest_test_data_generation`
  write the snapshot's `artifact_generation` immediately after loading it and
  before compilation. The attempt token and non-terminal status fence both
  writes. Dispatch clears the value so a replacement attempt never carries
  the previous attempt's provenance (#14, #389).
- Result inserts, standard case attempts and both interactive writers **lock the claim**
  first: `_DatabaseBase._lock_claim` reads the run row `WHERE id = … AND attempt_token = …`
  `FOR SHARE`, in the writer's transaction, and rolls back and raises when the claim is gone
  (#390). The insert still folds the ownership test into its source
  (`INSERT … SELECT … WHERE EXISTS (claim)`, `_claimed_insert_source`) as a second check.
- `insert_interactive_attempt` and its solution-test counterpart lock the claim *before*
  their delete, which would otherwise drop the new owner's transcript.
- `set_*_failed` is fenced on a non-terminal status **and** on a claim that is either this
  attempt's or absent: a run claimed by another attempt is that attempt's to finish, while
  an unclaimed one (the job failed before dispatch could stamp it) is legitimately ours to
  fail.

A lost claim raises `JudgmentOwnershipLost`, which `dispatch_job` treats as a clean abort:
the attempt is logged and counted as `jobs_completed_total{outcome="ownership_lost"}`, and
**no** terminal `FAILED` is persisted — stamping one would bury the verdict the new owner
is about to write. Legacy rows with a NULL token, and callers that pass no token, keep the
previous unfenced behavior.

Two result tables have a unique key of their own: `submission_test_results` on
`(judgment_id, test_case_id)`, and `arena_submission_test_results` on
`(judgment_id, test_case_ordinal)` -- the case's ordinal in the job's snapshot, since an
Arena row outlives its case and keeps a `NULL` case id once the case is deleted (#14; the
Arena key was the judgment alone until output-checker judgments began storing every
executed case, #381). Those keep it as a second line of defence, and `_insert_result_row_once` reconciles a collision from
the *same* attempt rather than failing a judgment that already holds a correct verdict: the
replay is accepted when both writes recorded the same outcome (verdict and
`internal_failure`) for the case (re-measured time, memory, exit
status, and output legitimately differ between two executions and are only logged), and
raised only when they disagree on *which* failure was recorded, which no ordering of one
attempt's own work can produce. `profiling_case_results` and `solution_test_case_results`
have no such key — a stale row there would silently interleave with the new owner's rather
than collide — so for them the claim is the only guard, applied through
`_DatabaseBase._insert_claimed_row`.

#### Why the claim is locked, and in which order

Under READ COMMITTED an unlocked check reads the last *committed* token, and the result
row's foreign key takes only `FOR KEY SHARE` on the run row, which does not conflict with a
non-key `UPDATE`. So a stale attempt could check, see its committed token while a
replacement's dispatch (`UPDATE` the token, `DELETE` the results) was still uncommitted,
insert, and commit; the replacement's `DELETE` had run before the row existed, and the row
survived in the new owner's result set. `FOR SHARE` closes that: it conflicts with the
dispatch's `UPDATE`, so the stale attempt waits for a takeover in flight and then re-reads
the token and loses, and once held it makes the next takeover wait until the write commits,
after which the dispatch's `DELETE` removes the row. `open_judge_dispatch` and
`refresh_judgment_progress` already take the claim row lock the same way.

**Lock order: run row (`FOR SHARE`) → test case (`FOR KEY SHARE`, `_lock_live_test_case`)
→ result rows.** Writers that reference a case go through
`_lock_claim_then_live_case`; the interactive solution-test writer resolves its case before
deleting its earlier rows. The order was checked against every path that can race a writer,
and none closes a cycle with it:

- **Replacement dispatch** (`set_*_dispatched`): `UPDATE` run row, then `DELETE` results;
  no test case.
- **Arena editor Save** (`arena/services/admin_problem_tc_pending.py`): deletes dropped
  cases first (setting their result rows' case to `NULL`), then renumbers the survivors (a
  key update on each case). With the test case locked first, Save → stale writer →
  replacement dispatch → Save would be a cycle: Save waits on the writer's case, the writer
  on the dispatch's run row, the dispatch's `DELETE` on the row Save nulled. Taking the run
  row first leaves the writer holding nothing while it waits.
- **Contest editor Save** (`web/services/problem_edit_save.py`): renumbers every case first,
  then deletes the dropped ones. The interactive solution-test writer used to delete its
  earlier result row before locking its case, which deadlocked with this Save's
  `ON DELETE SET NULL`; it now locks the case first.
- **Holds and recovery**, **rejudge and supersede** (Contest and Arena, single, batch and
  bulk), **diagnostics retention** (`SKIP LOCKED`): they lock or update run rows, never a
  test case or a result row the writer needs afterwards. Only the Arena force rejudge of a
  held judgment clears a live token; the others skip, refuse or supersede judgments no live
  attempt owns.
- **Deletions that cascade into judging data**: contest removal deletes judgments and runs
  before the problems; Arena problem deletion locks submissions and judgments before deleting;
  Arena account and contest-user deletion never reach a test case. The **Web problem
  removal** (`remove_problem_and_resequence`) cascades from one `DELETE` to the cases and
  the profiling and solution-test runs in an order PostgreSQL chooses, so it locks the runs
  `FOR UPDATE` first, as the writers do.

This is "no cycle among the listed paths", not a proof for every future path: a new
transaction that locks a test case or a result row and then waits on a run row would close
one. If a deadlock does occur, PostgreSQL aborts one transaction after `deadlock_timeout`
and nothing hangs. On the worker the error reaches `dispatch_job`'s generic handler: a
Contest or Arena judgment is recorded as an operational failure and retried or held
(`record_operational_failure` rolls back first), and a profiling or solution-test run is
marked `FAILED` (`set_profiling_failed` and `set_solution_test_failed` roll back first, so
an aborted transaction does not leave the run waiting for the reaper). On the Web or Arena
side the victim gets its route's ordinary database error. Inside one cascading `DELETE`
PostgreSQL chooses the order, which is why each deletion above that reaches test cases removes or locks the run rows
in an earlier statement than the one that cascades into test cases.

Custom-validator validation jobs need none of this: they are already idempotent through the
candidate token, which the worker re-checks before promoting or updating a revision.

- Compile phase:
  - always uses a short-lived compile container
  - interpreted languages still go through the same abstraction, but may only syntax-check and return the source as the artifact
- Python runtimes:
  - `python3` is CPython; `pypy3` is PyPy 8.0.1 implementing Python 3.12.15.
  - Both use syntax checking and source artifacts, including for solution tests
    and profiling. PyPy has its own images and per-language limits.
  - The PyPy distribution lives under `/usr/local/lib/pypy3`, exposed by the
    read-only `/usr` runtime binding. Each run starts a fresh JIT process.
- Language registry:
  - each language row persists profiling defaults used by Auto-Limit runs
  - `profiling_repetitions_default` controls how many times each test case is repeated while profiling that language; the count a run actually used is frozen in `profiling_runs.repetitions` when the run starts, so the suggestion can be recomputed later without depending on a default that may since have been edited
  - `profiled_pids_floor` defines the minimum PID limit that can be persisted from profiling for that language
  - profiled repetition counts are copied into `problem_language_limits.repetitions` so judging keeps the exact per-language profiling semantics that produced the stored limits
  - the observed wall time is a sum across repetitions while the stored limit is the mean of one run, so the safety factor and that division happen in a single rounding, in `shared/profiling_limits.py` — the one formula the worker and the Web layer's Limits tab both call, because they disagreed when each owned a copy
  - the profiling hard cap is enforced as two bounds at once, because it is an infrastructure ceiling rather than a problem's time limit. Paired with the repetition count it sets the *aggregate* at cap x repetitions, so each repetition gets a full cap's worth instead of a tenth of one (previously ten repetitions shared a single cap, failing a legitimately slow reference implementation on the ceiling rather than on its merits). It is *also* passed as `per_run_ceiling_ms`, bounding any single execution: unlike a problem's limit, where one slow run borrowing from a fast one is the design, this cap exists to stop one hung reference implementation from spending the whole aggregate in its first run and holding a container for all of it
- Reaper:
  - profiling jobs use `NOCA_JUDGE_PROFILING_REAPER_STALE_THRESHOLD_MINUTES` (default 10) rather than the
    submission threshold. A submission is bounded by `n_test_cases x time_limit`; a profiling run is bounded by
    `n_test_cases x repetitions x runtime`, a factor of 10 for the languages defaulting to 10 repetitions, so one
    threshold could not fit both -- a legitimately slow reference implementation on a many-case problem was reaped
    mid-run and retried until it hit the requeue ceiling
  - the advisory scan uses the looser of the two cutoffs and `reap_stale_job` re-decides against the candidate's own
    kind, so a job that is not yet stale by its own rule is returned untouched
  - both thresholds are validated at startup against `NOCA_JUDGE_LOCK_TTL_SECONDS`: the lock is what makes the stale
    decision atomic, so a threshold outliving it would let the lock expire first
- Run phase:
  - uses a warm container pool per active language; when `NOCA_JUDGE_PRE_WARM_CONTAINERS=True` each
    language's pool is filled lazily on the first submission for that language (not at startup),
    with concurrent Docker creates across languages capped by `NOCA_JUDGE_WORKER_CONCURRENCY`
  - acquires one idle container, immediately schedules a replacement, and destroys the used container after the run
  - runs contestant programs through `isolate --init/--run/--cleanup` for each executed test case
  - if a problem has no per-language limit row for the submission language, the worker uses the
    problem's own simple resource limits with exactly 1 repetition
  - the stored time limit is the time for **one** run of a test case, on both paths. The budget
    for the whole case is that limit times the repetition count (`autojudge.types.case_budget_ms`),
    which is the same total BOCA's `safeexec -r$nruns -t$time` enforces — BOCA's operator types
    the total, NOCA's types the per-run time and NOCA multiplies. isolate cannot enforce a budget
    across separate invocations, so the worker emulates it by re-slicing: each repetition is
    launched with whatever is left, and the case is TLE once the budget is spent. A slow
    repetition therefore borrows from a fast one, and TLE means the *average* run exceeded the
    limit — which is what makes repetitions smooth measurement noise rather than give a
    submission N independent chances to get unlucky
  - because that per-repetition slice decays toward zero by design, the outer
    `asyncio.wait_for()` watchdog is floored at `inner_wall_limit + NOCA_JUDGE_OUTER_TIMEOUT_FIXED_OVERHEAD_S`.
    That watchdog bounds a whole Docker exec round trip, whose overhead is fixed and unrelated
    to the time limit, so scaling it off the decaying slice alone made it fire on Docker
    latency — and firing it means SIGKILLing the run container, since Docker cannot kill a
    single exec. The killed container then fails every later exec with a 409, which
    `is_recoverable_isolate_runtime_error()` classifies as recoverable so the job recycles the
    container and retries that test case instead of failing the judgment
  - treats isolate meta output as the authoritative source for time and memory persisted to PostgreSQL
- Current isolation strategy:
  - Docker containers remain the outer safety boundary
  - `network_mode=none` by default
  - generous container-level cgroup memory / PID / CPU limits as a first line of defense
  - `isolate` as the authoritative inner judge for time, memory, process/thread, and stdout-file growth limits
  - run containers are created with `CAP_SYS_ADMIN` and `CAP_NET_ADMIN`, host cgroup namespace, and a read-write bind of `/sys/fs/cgroup` so `isolate` can create namespaces, bring up loopback in the sandbox netns, and manage per-box child cgroups
  - because the host cgroup namespace is shared and `/sys/fs/cgroup` is bind-mounted read-write into every container, an isolate `--box-id=N` resolves to the *same* host cgroup `/sys/fs/cgroup/box-N` across all containers on the host. Each container is therefore assigned a **unique isolate box-id for its entire lifetime** by a process-global allocator (`autojudge/box_registry.py`): allocated at creation (used by the creation preflight), reused for that container's run phase, and released on destruction. This prevents concurrent containers from racing on a shared `box-N` cgroup — the cause of intermittent `Cannot remove control group /sys/fs/cgroup/box-0: Device or resource busy` (EBUSY) / `No such file or directory` (ENOENT) init/cleanup failures that previously hit compile+run-heavy languages (e.g. C++) under load. The id range is `0 .. NOCA_JUDGE_ISOLATE_MAX_BOXES - 1` and assumes one worker process per host.
  - some Ubuntu hosts also require an explicit AppArmor override for run containers; `NOCA_JUDGE_DOCKER_APPARMOR_PROFILE=unconfined` is available when the default profile blocks mount privatization inside `isolate --run`
  - `no-new-privileges` is intentionally not used on isolate-enabled run containers because isolate needs privileged namespace/cgroup setup inside the container
- `/sandbox` lives on the container overlay filesystem, not on a tmpfs mount.
- File injection is done with in-memory tar streams via Docker `put_archive()`.
- Timeout enforcement is layered:
  - compile timeout via `asyncio.wait_for(...)`
  - inner run timeout via `isolate --time/--wall-time`
  - outer run timeout via `asyncio.wait_for(...)` plus container kill if isolate itself hangs
- PID accounting:
  - some isolate builds enforce `--processes` correctly but do not emit peak PID usage in the meta file
  - when isolate meta omits PID usage, the runner falls back to the kernel cgroup file at `/sys/fs/cgroup/box-<id>/pids.peak`
  - profiling therefore uses kernel-observed peak PID counts instead of assuming that missing meta means low PID usage
- Host/runtime prerequisites:
  - isolate must be installed in every run image at `/usr/local/bin/isolate`; the binary is compiled once
    in `noca/isolate-base` and copied into each run image via `COPY --from=isolate` — runtime image-ref
    resolution in `autojudge/image_sync.py` and `shared/language_registry.py` is unchanged
  - run images are standardized on Debian-family or other mainstream glibc-based bases and expose `/lib64`
    as a real path or compatibility symlink so the worker can use deterministic runtime binds
  - the host Docker/cgroup setup must allow a run container with host cgroup namespace and a writable `/sys/fs/cgroup` bind mount to create sub-cgroups
  - worker/container preflight fails fast when isolate or its cgroup init/cleanup prerequisites are unavailable
- Validation scripts:
  - `uv run scripts/autojudge/probe_sandbox_limits.py` validates core sandbox mechanics through the real judge path using small C probes. It is the fast baseline for `network=none`, TLE, stdout OLE, generic file-growth `--fsize`, expected `/tmp` writability inside the sandbox, blocked writes to unmounted paths, read-only system directories, memory, and process-count enforcement.
    - some probes are enforcement assertions: the probe intentionally checks that an operation is blocked, prints `BLOCKED`, exits `0`, and therefore expects `AC`
    - companion probes intentionally do not handle the blocked operation and therefore expect the contestant-visible outcome `RE`
  - `uv run scripts/autojudge/smoke_test_judge.py` validates per-language integration through the same judge path using real sample solutions and test cases. It is the compatibility check for runtime wiring, compile/run images, and language-specific execution details.
  - `uv run scripts/autojudge/smoke_test_output_checker.py` compiles the solutions
    and checkers for the path and numeric-tolerance samples in real judge
    containers. It checks the solutions' outputs and the saved samples for AC,
    and deliberately invalid outputs for WA. It stages a reference only when
    the sample has a `.ref` file. Use `--problem path` or `--problem tolerance`
    and `--language python3`, `gcc-cpp23`, `gcc-c17`, or `java` to narrow the run.
    The script returns a nonzero status if any selected combination fails.
    Run it on a Docker host without another AutoJudge process using the same
    isolate box IDs.
- The reaper scans stale inflight jobs and requeues them up to a configured retry limit.
- Operational failures of Arena and Contest judgments preserve the inflight claim
  instead of writing `FAILED`. Each dispatch increments a PostgreSQL attempt counter before running
  contestant code. The reaper retries stale work after the configured delay; at
  exhaustion it leaves a Valkey tombstone until reconciliation has persisted an
  operator-recoverable PostgreSQL hold. The reconciler excludes holds and honors
  `retry_not_before`, including after restart or Valkey loss. Contest
  (`submission`) jobs leave the same tombstone, plus `reaper_dropped_token` (the
  claim the reaper dropped), so the reconciler holds the judgment only while that
  attempt, or nobody, still owns it. Previously the hash of an exhausted Contest
  job was deleted and the reconciler rebuilt the job with a fresh budget.
  Phantom jobs (a hash with no database row) now leave an inert tombstone;
  that is the same residue Arena and solution tests already have.
- A Contest claim beyond the budget preserves a healthy last attempt. It
  applies hold only after a recorded failure, a closed dispatch, or expiry of
  the judgment's durable `last_progress_at` checkpoint. The claim initializes
  this checkpoint; the worker renews it between compilation phases and before
  each case attempt (also after interactive transcripts), before renewing the
  Valkey claim. Checkpoints and hold decisions lock the same judgment row and
  validate attempt ownership. Both measure progress with PostgreSQL wall time,
  read after acquiring the row lock. No process heartbeat renews progress.
  Losing Valkey and crashing the last worker therefore still converges to an
  audited hold after the stale threshold and a reconciliation pass. Missing
  checkpoints receive a full grace period from database time; diagnostics and
  old `started_at` values never substitute for progress. The stale threshold
  must exceed the longest legitimate interval between checkpoints. A Contest
  job that fails before its claim keeps its queue state and spends no attempt.
- A Contest hold has no command: staff use *Recover Submission* on the review
  page. Deploy it as the Arena support was: pause intake, migrate, replace every
  worker, resume. See the `MIGRATE_BEFORE_` runbook of the release; judgments that
  were in flight at migration time and have no dispatch audit are held as
  `budget_unknown` for review.
- `scripts/arena/recover_judgments.py --list-held` inventories holds. An explicit
  `--resume JUDGMENT_ID --apply` clears one active hold under the Arena account,
  submission, and judgment locks, commits, and then enqueues it. A failed enqueue
  is repaired by reconciliation. The command also provides a dry-run inventory
  for the September 15 incident, filtered by time window, active `FAILED` state,
  and the exact SecretsManager signature; applying recovery still requires every
  judgment id to be named.
  Inventory the September 15 incident with an explicit offset-aware window:

  ```bash
  uv run python scripts/arena/recover_judgments.py --inventory-incident \
    --incident-start 2026-09-15T00:00:00-03:00 \
    --incident-end 2026-09-16T00:00:00-03:00
  ```

  Recovery remains a dry run unless both the filtered judgment ids and
  `--apply` are supplied with `--recover-incident`.
- Deploy recovery support by pausing Autojudge intake, migrating PostgreSQL,
  replacing every Autojudge worker, and only then resuming intake. An old worker
  does not understand durable holds and must never run against this schema
  during a mixed-version rollout. Recover held or incident judgments only after
  the new workers are healthy. Production incident recovery additionally needs
  a reviewed concrete id list; local validation does not prove those judgments
  were repaired.
- Repeated operational failures activate one process-wide intake cooldown across
  all worker slots. It starts at `NOCA_JUDGE_REAPER_INTERVAL_S`, doubles for
  consecutive failures, is capped by the stale threshold, and resets after a
  successful job.
- The reconciler periodically (and at startup) re-scans the database for non-terminal jobs (QUEUED/DISPATCHED/JUDGING) that are missing from the Valkey queue and re-enqueues them. This recovers jobs lost between a producer's DB commit and its follow-up Valkey enqueue (the web/arena submission and rejudge paths commit first, then enqueue) without waiting for a worker restart.

## Standard output comparison

For a `STANDARD` problem, the runner compares the contestant's bounded stdout
with the expected-output file as raw bytes. It does not decode text, fold case,
or interpret numeric tokens. The
[default token validator guide](../../docs/custom-validator/TOKEN_VALIDATOR.md)
is the author-facing contract. The
[comparison implementation](../verdict.py) applies the following checks in
order:

1. Return `AC` when the two outputs are byte-identical.
2. Normalize trailing whitespace and line endings. Return `AC` when the
   normalized outputs match.
3. Split both outputs into whitespace-delimited tokens. Return `PE` when the
   token sequences are byte-identical.
4. Return `WA` when the token sequences differ.

The normalization in step 2 splits on LF (`0x0a`), CR (`0x0d`), and CRLF line
endings. It removes trailing whitespace from every line, removes trailing blank
lines, and joins the remaining lines with LF. It does not remove leading
whitespace or change whitespace between tokens.

Tokenization in step 3 recognizes exactly these ASCII whitespace bytes:

- horizontal tab (`0x09`);
- line feed (`0x0a`);
- vertical tab (`0x0b`);
- form feed (`0x0c`);
- carriage return (`0x0d`);
- space (`0x20`).

One or more consecutive whitespace bytes form one delimiter. Leading and
trailing whitespace does not create an empty token. Tokens remain raw,
case-sensitive byte strings.

For example, when the expected output is `10 20` followed by LF, the comparator
produces these verdicts:

- `10 20` followed by LF is `AC` because the bytes match.
- `10 20` followed by spaces and LF is `AC` because normalization removes the
  trailing spaces.
- `10` followed by five spaces, `20`, and LF is `PE` because only the tokens
  match.
- A leading space followed by `10 20` and LF is `PE` for the same reason.
- `10 30` followed by LF is `WA` because a token differs.

The comparison function also supports a strict internal mode. With
`ignore_trailing_whitespace=False`, only an exact byte match is `AC`, and every
other difference is `WA`; strict mode does not produce `PE`. The current
submission runner does not select this mode and always uses the default
comparison described above.

`STANDARD` keeps this existing behavior for compatibility with historical
judgments and rejudging. An `OUTPUT_CHECKER` problem never reaches this
comparator: the runner skips it for every case (`expected_output=None`) and the
problem's checker decides, applying whatever whitespace, letter-case or numeric
rules the problem defines (#381, `52e3c366`). The checker runs in its own run container from
the same pool, with no contestant limits; `NOCA_JUDGE_CUSTOM_VALIDATOR_WATCHDOG_SECONDS`
bounds each attempt, and `NOCA_JUDGE_CONTAINER_MEM_LIMIT_MB` /
`NOCA_JUDGE_CONTAINER_PID_LIMIT` remain the outer backstops. See the
[output-checker comparison policy](../../docs/custom-validator/OUTPUT_CHECKER_VALIDATOR.md#comparison-policy)
for that distinction.

## Recovery boundary: reconciler vs reaper

The two loops recover different failures and must not overlap:

Infrastructure recovery exports
`autojudge_operational_failures_total{job_kind,reason}`,
`autojudge_operational_retries_total{reason}`, and
`autojudge_operational_held_total{reason}`. Labels contain only finite reason
codes. Alert when held jobs increase, for example:

```promql
increase(autojudge_operational_held_total[10m]) > 0
```

Use worker logs, keyed by job and worker id, for the corresponding traceback.
Never add exception text to a metric label.

- **The reconciler rebuilds *missing* queue state.** Its discriminator is queue membership, never the database status. An initial snapshot can conservatively skip a known queued job for one pass, but every repair or enqueue reads current membership and mutates it in one Lua script. The script cannot interleave with a worker's atomic dequeue: an inflight or locked job is left alone, an already-queued job is never pushed twice, and only a job absent from every queue and unlocked is rebuilt and enqueued.
- **The reaper reclaims *stale inflight* work.** It is the only loop that requeues a job a worker was executing. Candidate discovery from `judge:queue:inflight:times` is advisory; one Lua transition revalidates the current score and inflight membership before deleting a lock or requeueing. Multiple worker replicas therefore cannot requeue the same stale attempt twice, and an old candidate cannot delete a replacement attempt's fresh lock. When the reconciler finds an inflight job with no timestamp, it writes one without moving an existing score forward.

Submissions in Contest and Arena, and solution tests, renew their timestamp and
lock before each case attempt, in both judge modes (#349). Interactive
judgments also renew after persisting each attempt's transcript; the standard
judge renews from `autojudge/standard_case_attempts.py`, including before the
retry that follows a recoverable sandbox failure. A single Lua operation checks the exact attempt token, inflight
membership, and the job hash before updating the timestamp and extending the
lock TTL. A missing or replaced lock raises `JudgmentOwnershipLost`; renewal
never recreates it. The solution-test pipeline receives only a progress
callback and still has no Valkey handle or event-publishing capability.

These checkpoints measure execution progress, independently of worker presence
or the heartbeat file. There is no periodic renewal while a case is stalled
and no write per protocol message. If renewal wins a race with the reaper, the
reaper's atomic score check leaves the attempt alone. If recovery wins, the old
attempt cannot renew the lock or start another case. Container cleanup still
runs when the progress callback fails.

Set `REAPER_STALE_THRESHOLD_MINUTES` above the longest legitimate interval
without a checkpoint: initial compilation and container preparation before the
first case, then one case attempt, persistence, and cleanup. For an interactive
case, that attempt is bounded by the case watchdog plus its 30-second outer
grace. For a standard case, it is bounded by the problem's time limit times its
repetitions (the case budget), plus sandbox overhead. The worker does not
validate the standard bound at startup, because time limits and repetitions are
per-problem data it doesn't know then; keep the threshold above the largest case
budget you configure. An evaluation can exceed this threshold in total while
continuing to advance. Profiling and validator-validation jobs do not report
these checkpoints; their thresholds must still exceed their total legitimate
runtime. An abandoned job becomes eligible after its last timestamp ages past
its threshold and is handled on a subsequent reaper scan. The reaper does not
use lock existence alone as evidence of activity.

The startup invariant `LOCK_TTL_SECONDS > threshold * 60` applies to both
reaper thresholds. Interactive progress extends the TTL together with the
timestamp; without further progress, the reaper can still remove the lock and
recover the job. Retry ceilings and exhaustion behavior remain unchanged.

Startup also requires the submission inactivity threshold to exceed
`CUSTOM_VALIDATOR_WATCHDOG_SECONDS + 30` seconds. The outer grace is shared
between execution and settings validation. The default reaper threshold is
10 minutes, leaving room for the default 300-second watchdog and its grace;
the default lock remains 660 seconds. An explicit five-minute threshold with
the default watchdog is rejected. A five-minute threshold with a 60-second
watchdog remains valid, provided other legitimate gaps also fit that window.

Successful dispatch cleanup is also one Lua transition. Each lock contains an attempt-specific token prefixed by the worker id, and cleanup removes the hash, inflight entry, timestamp, and lock only when that exact token still owns the lock. An expired worker can therefore finish late without deleting a replacement attempt's state.

## Interactive performance benchmark

The [Find the Box benchmark report](../../docs/benchmarks/find-the-box-2026-10-25.md)
records the complete 133-case comparison and its limitations.

Use `scripts/autojudge/benchmark_interactive.py` to compare local fixture files
through the existing compiler, pool, isolate, and interactive replay pipeline.
It creates disposable containers on the configured Docker daemon and uses a
memory sink for results. It does not enqueue jobs, contact PostgreSQL or
Valkey, or alter the deployed worker. Use a development Docker daemon.

Keep inputs in an `in/` directory with numeric names such as `001.in`. Place a
JSON manifest beside the source files. For Find the Box, include both fast and
2500-query solutions in Python and C++23, and the active validator. Problem
numbers are irrelevant to this fixture-based benchmark. For example:

```json
{
  "input_dir": "in",
  "validator": {"language": "python3", "source": "validator.py"},
  "solutions": [
    {"name": "python-fast", "language": "python3", "source": "fast.py"},
    {"name": "python-2500", "language": "python3", "source": "slow.py", "queries_per_case": 2500},
    {"name": "cpp-fast", "language": "gcc-cpp23", "source": "fast.cpp"},
    {"name": "cpp-2500", "language": "gcc-cpp23", "source": "slow.cpp", "queries_per_case": 2500}
  ],
  "limits": {
    "time_limit_ms": 20000,
    "memory_limit_kb": 262144,
    "pids_limit": 64,
    "output_limit_in_bytes": 1048576
  },
  "images": {
    "python3": {
      "compile_image": "dclobato/noca-judge-python3:compile-v24.0.0",
      "run_image": "dclobato/noca-judge-python3:run-v24.0.0"
    },
    "gcc-cpp23": {
      "compile_image": "dclobato/noca-judge-gcc-cpp23:compile-v24.0.0",
      "run_image": "dclobato/noca-judge-gcc-cpp23:run-v24.0.0"
    }
  }
}
```

Use the actual validator language, limits, sources, and locally available image
references. The JSON numbers above illustrate the manifest; only the time
limit is taken from the historical Find the Box report. Query counts are
fixture declarations, never inferred from generic protocol lines. Results
record input and source hashes without copying their content into the report.

First run a small pilot. Then omit `--cases` for the full suite, and repeat
with `--concurrency 2`. Each batch runs that many copies of the same solution;
solutions and repetitions run sequentially. For reproducible measurements, run
the commands sequentially on an otherwise idle development host:

```bash
NOCA_JUDGE_PRE_WARM_CONTAINERS=false uv run scripts/autojudge/benchmark_interactive.py \
  --manifest /tmp/find-the-box/manifest.json --cases 3 \
  --concurrency 1 --output /tmp/find-the-box/pilot.json

NOCA_JUDGE_PRE_WARM_CONTAINERS=false uv run scripts/autojudge/benchmark_interactive.py \
  --manifest /tmp/find-the-box/manifest.json --repeat 3 \
  --concurrency 1 --output /tmp/find-the-box/current-1.json

NOCA_JUDGE_PRE_WARM_CONTAINERS=false uv run scripts/autojudge/benchmark_interactive.py \
  --manifest /tmp/find-the-box/manifest.json --repeat 3 --bridge-ref '708016b6^' \
  --concurrency 1 --output /tmp/find-the-box/previous-1.json
```

`--bridge-ref` executes the endpoint source from a trusted local Git revision.
The example selects the parent of #256 and replaces only `DockerExecEndpoint`;
all other pipeline code stays current. This isolates the effect of the bridge
change and does not reproduce the complete historical worker image. Reports
include the resolved revision, endpoint and script hashes, image IDs, host,
Python and Docker versions, configuration, and per-evaluation results.

Timing boundaries are explicit in the JSON output:

- Compilation is measured separately for validator and contestant.
- `pool_acquire_s` includes pool waiting and on-demand container creation.
- `artifact_prepare_s` measures initial artifact injection and pair setup.
- Per-attempt `preparation_s` covers reset, isolate initialization, and exec
  attachment before the bridge starts. `bridge_s` includes communication,
  program/validator processing, and process exit handling; it is not pure
  transport latency. `finalization_s` covers subsequent metric collection and
  result classification. `case_s` spans all three phases.
- `container_disposal_s` measures destruction of used containers.
- `memory_sink_s` measures only the in-memory collector, not database latency.
- `evaluation_s` includes compilation and cleanup. Batch wall time and worker
  process CPU time cover all concurrent evaluations; CPU time excludes the
  programs running inside Docker containers.

This tool quantifies pipeline costs without queue or database interference.
It cannot measure production queue delay, PostgreSQL persistence, or reaper
restarts. Validate those through the persisted diagnostics in #339. The
case-attempt renewal tests cover reaper behavior separately. On hosts where
AppArmor blocks isolate mount privatization, apply the documented
`NOCA_JUDGE_DOCKER_APPARMOR_PROFILE` override to these local test processes.

## Terminal-state fence on dispatch

`set_judgment_dispatched`, `set_arena_judgment_dispatched`, `set_solution_test_dispatched` and `set_profiling_dispatched` all reset the row and delete its partial per-test-case rows, so each first runs a status-filtered `UPDATE ... WHERE status IN (QUEUED, DISPATCHED, JUDGING/RUNNING)` and raises `JobNotDispatchable` (a `LookupError` subclass) when it matches nothing — before deleting anything. `dispatch_job` treats that as "this job cannot be processed", cleans up the job's Valkey state, and counts it as `lookup_error`.

This is a **fence, not a claim**: `DISPATCHED`/`JUDGING` are accepted so a legitimate retry after a reaper requeue still works, and two workers holding the same active job would both pass it. Mutual exclusion comes from the queue protocol and the Valkey lock. What the fence guarantees is narrower: a dequeue that races with the job's own completion can no longer reset the row or delete the results it already produced. Because the fence is a `LookupError` *subclass*, the legacy web→Arena fallback in `dispatch_job` can tell "this id is not a web submission" apart from "this web judgment is already terminal", and does not retry the latter in the Arena domain.
- The worker writes detailed judgment state transitions and audit entries back to PostgreSQL.
# Custom validator validation

See the
[interactive validator guide](../../docs/custom-validator/INTERACTIVE_VALIDATOR.md)
for the author-facing contract (exit codes, limits, and how to write a
validator). This section covers the worker side.

Custom validator candidates share the profiling-priority queue. The worker
loads the globally active language registry, compiles the candidate in a
disposable compile container, caps diagnostics, and promotes only the matching
candidate token. Languages that are unknown or inactive in the database produce
an `INVALID` candidate. A language that is active but missing from this
worker's registry, which is loaded at startup, is a `missing_language`
operational failure instead: the job stays claimed for the reaper to requeue,
so another worker or a restarted one validates it.

Interactive verdicts use the validator's clean exit code: `0` is `AC`, `1` is
`WA`, `2` is `TLE`, and `4` is `PE`. Any other clean exit is contestant `RE`.
Signals, startup or communication failures, and watchdog expiration are
internal failures and are eligible for one retry.

The validator is **parametrized by test-case input**, so the worker iterates the
problem's cases rather than running one conversation per submission. It loads the
case inputs (`NNN.in`; no `.out` is read or required), acquires **one** container
pair for the whole judgment, copies both compiled artifacts in once, and then per
case resets the run artifacts, re-inits isolate, starts a fresh process on each
side, and writes that case's input to the validator's stdin before relaying
anything. A case ending `AC` advances to the next; the first case that does not
stops the iteration and its verdict is the submission's. Judgment wall time and
memory are the worst readings across the cases that ran. An empty case list is an
internal `FAILED`, never a contestant verdict.

Container reuse across cases is safe because a case that ends `AC` ends cleanly —
the bridge only kills containers on OLE, watchdog, or a communication failure, and
all of those end the iteration anyway. A retryable failure therefore always
releases the pair and reacquires a fresh one. Resetting a run clears only stdout,
stderr and the isolate meta file, so the artifacts copied in at the start survive
every case.

For each submission, the active validator is compiled again; binaries are never
cached. Contestant and validator artifacts are ready before run containers are
acquired. Either container may consume a prewarmed one from `PoolManager`, and the
validator does not consume another worker slot. Both are destroyed afterward.

The contestant runs through isolate with the problem memory and PID limits but
without the problem CPU or wall-time limits. The trusted validator is supervised in
its separate network-disabled container without problem resource limits. Docker
SDK bidirectional exec sockets carry the full-duplex protocol, including
half-close/EOF propagation. Contestant stdout alone counts toward OLE — the
test-case input written to the validator does not — and the two retained stderr
streams are independently excerpt-capped. The watchdog and the output-limit counter
both apply per case.

`DockerExecEndpoint` (`autojudge/docker_interactive_endpoint.py`) drives each
attached exec socket from the event loop. The socket is non-blocking and uses
`loop.sock_recv` and `loop.sock_sendall`. Each read takes up to 64 KiB and may
carry several Docker stream frames, which an incremental decoder splits into
stdout and stderr. The decoder drops empty frames and discards a truncated frame
at EOF. The reader yields to the loop after every read, so a peer that never
stops writing can't starve the pumps, the output-limit counter, or the watchdog.
Only Docker API calls (exec create, start, and inspect, and the container kill)
use the shared `docker-sdk` executor. The earlier design ran every read and
write on that executor, which cost several hundred microseconds per round trip
and serialized concurrent interactive judgments.

A TLS (`https://`) or SSH daemon gives docker-py a socket-like object that
asyncio can't drive. For those, the endpoint keeps blocking I/O on the executor,
with one call per read or write, through the same decoder. This exception is
deliberate. The default `unix://` and plain `tcp://` transports always use the
event-loop path.

Because every byte the two sides exchange is relayed through the bridge, both
stdout streams are recorded together as one ordered, line-split `transcript` (the
two former per-side stdout excerpts are gone). The test-case input fed to the
validator is deliberately not recorded: it is the problem's data, not part of the
conversation. Ordering is *as observed by the judge*: the two pumps are separate
tasks, so this is not a causal proof, but these protocols are strict
request/response — neither side can speak until the peer's line has been relayed
to it — so observed order is protocol order. Recording is capture-only and cannot
affect a verdict: past its 256 KiB cap the transcript is flagged `truncated` and
stops growing, while the pump keeps reading, keeps relaying, keeps counting
contestant output bytes, and still trips the real output limit.

Attempt rows are written per case and tagged with `test_case_ordinal`, but a
judgment retains only the **last executed case's** attempts: starting a case's
first attempt clears the judgment's earlier rows, so the surviving one or two rows
are the round that actually decided the submission.

Pending validation jobs are durable database state. Reconciliation recreates a
missing profiling-queue job, and the reaper requeues stale validation work up
to the ordinary retry ceiling. A validation that exhausts its retries is
flagged (`reaper_dropped`) rather than silently discarded: the reconciler then
marks the matching pending candidate `INVALID` so it stops being requeued. Its
compile log states that the workers failed, not the source, and that uploading
it again retries. No separate candidate state exists for this case. Token
matching suppresses results from removed or superseded candidates.

Arena crash containment applies only after two attempts at the same test case
without a clean validator exit, and only when the failure is attributable to the
validator. `autojudge/interactive_failure.py` raises worker-local causes as
operational failures first: container, pool, image, Docker, or isolate errors
(`pool_*`, `missing_image`, `interaction`), a failed bridge or missing validator
metadata (`interaction`), and a validator killed by `SIGKILL` outside the
watchdog (`validator_killed`). Containment marks the matching active revision
`RUNTIME_FAILED`, disables the problem, holds the triggering judgment and the
other queued ones with `hold_reason='validator_failure'`, dequeues them, and
notifies the owner and every active `ARENA_ADMIN`. The notification key carries
a digest of the failing revision, so a repaired validator that fails again
notifies again. Clean undocumented exits, contestant failures/limits, and
compilation failures do not create strikes; an active revision that fails to
compile is a `validator_compile` operational failure.
