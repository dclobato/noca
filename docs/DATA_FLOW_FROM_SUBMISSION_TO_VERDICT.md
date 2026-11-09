# Data flow: submission to verdict

This document follows a contest submission from the Web request through
autojudge execution and, when configured, human confirmation. PostgreSQL is the
authoritative store; Valkey coordinates queue work and sends live-update nudges.

## Automated judging phase

Every contest submission follows this phase. A completed autojudge-only
judgment receives a final verdict immediately. A contest that requires human
review retains the autojudge verdict but does not publish a final-verdict event
until confirmation.

```
Team user
    │
    │  POST /c/{slug}/submissions/submit
    │  multipart { problem_id, language_id, source_file }
    ▼
Web route + submission service
    │  1. Authenticate the contest-scoped JWT cookie; require TEAM
    │  2. Require the contest to be running
    │  3. Validate the problem and contest-assigned language
    │  4. Validate the source upload:
    │     - non-empty text without NUL bytes
    │     - within the contest's maximum source-file size
    │     - within the rolling submission-rate limit
    │     - not a duplicate for this team, problem, language, and source hash
    │  5. Validate judge inputs, from the problem's stored strategy:
    │     - standard: >=1 case, every case has an expected-output file
    │     - interactive: active VALID revision and >=1 secret input-only case
    │     - output checker (reserved): never judgeable in this build
    │  6. INSERT submissions row
    │  7. INSERT submission_judgments row (status = QUEUED)
    │  8. INSERT model-hook and WEB submission-created audit rows
    │  9. COMMIT PostgreSQL transaction
    │  10. HSET judge:job:<judgment_id> {
    │        judgment_id,
    │        contest_id,
    │        submission_id,
    │        is_rejudge,
    │        requeue_count,
    │        job_kind
    │      }
    │  11. LPUSH judgment_id to judge:queue:priority
    │  12. PUBLISH SubmissionEvent on judge:submissions
    ▼
Valkey
    │
    │  Lua RPOP profiling|priority|pending and LPUSH inflight
    │  ZADD dispatch time to judge:queue:inflight:times
    ▼
Judge worker
    │  1. Read job_kind and acquire an attempt-token Valkey lock with SET NX EX
    │  2. Load the authoritative submission payload from PostgreSQL
    │  3. UPDATE status = DISPATCHED and stamp worker_id + attempt_token
    │  4. Load effective limits and any active custom validator
    │  5. Compile in a short-lived compile container
    │     - contestant compile failure produces CE
    │  6. UPDATE status = JUDGING
    │  7. Load test-case bytes from the shared filesystem and IDs from PostgreSQL
    │  8. Acquire a warm or on-demand run container for the language
    │  9. For each test case, including configured repetitions:
    │     (the stored limit is the time for one run; the case's budget is that
    │      times the repetition count, re-sliced so each repetition runs with
    │      what is left, TLE once spent -- so TLE means the average run went over)
    │     - inject input and artifact with put_archive()
    │     - reset isolate box state
    │     - run the program through isolate inside the container
    │     - read isolate meta as the authoritative time and memory result
    │     - a fired outer watchdog kills the container; the next case's 409 is
    │       recoverable, so the job recycles the container and retries that case
    │     - enforce the NOCA output cap (OLE precedes RE on fsize hits)
    │     - compare output
    │     - INSERT submission_test_results row under the attempt claim
    │     - stop on the first non-AC verdict
    │  10. Destroy the used run container
    │  11. UPDATE submission_judgments and append audit rows:
    │      - status = DONE
    │      - autojudge_verdict = worker result
    │      - final_verdict = worker result only for autojudge-only contests
    │      - final_verdict = NULL when human review is required
    │  12. For an accepted autojudge-only result, create the balloon task
    │  13. For an autojudge-only result, PUBLISH final VerdictEvent
    │      on judge:results
    │  14. Invalidate the contest scoreboard cache
    │  15. Atomically remove the inflight entry, activity timestamp, job hash,
    │      and owned attempt lock
    ▼
If contest.autojudge_only = true
    │
    │  autojudge_verdict == final_verdict immediately
    ▼
Submission is fully resolved
```

The PostgreSQL commit and Valkey enqueue form an intentional dual write. The
startup and periodic reconciler rebuild missing queue state for non-terminal
judgments and place recovered submissions on `judge:queue:pending`. The
stale-job reaper handles abandoned inflight work. Submissions and solution
tests refresh the inflight timestamp and lock before each case attempt, in both
judge modes; interactive judgments also refresh after each attempt's transcript
is persisted. One Lua transition checks the exact
attempt token, inflight membership, and job hash before renewing both values.
The reaper rechecks the current timestamp atomically, so a renewal that wins
the race prevents recovery; recovery that wins prevents the old attempt from
renewing or recreating queue state. The threshold must exceed the longest gap
between checkpoints: compilation and preparation before the first case, one
case attempt (the case watchdog and its grace for interactive judgments; the
time limit times the repetitions for the standard judge), and persistence.
Profiling and validator-candidate jobs have no checkpoints and retain
dispatch-based recovery.
Attempt-token fences prevent
an older worker from writing results or cleaning up state owned by a replacement
attempt. The worker's `JUDGING` and `DONE` transitions, in Contest, Arena and
solution tests, are also fenced on a non-terminal status, so an attempt never
revives a judgment that is already `DONE`, `FAILED` or `SUPERSEDED` (#372).
Arena's single-submission force rejudge refuses a queued or running judgment,
as the Contest rejudge does, and clears the claim of a held one it supersedes. New contest submissions and contest rejudge requests use
`judge:queue:priority`; Arena submissions and Arena rejudges use
`judge:queue:pending`, which is also the conservative recovery target. The two
mass rejudge actions (Web's limit-change batches, Arena's `rejudge-all`) are
idempotent -- a batch row is consumed once, and Arena skips any submission
whose judgment is still in flight -- and sit behind a per-problem cooldown, so
a repeated request never stacks duplicate jobs on either queue. A Web
failure-recovery batch (below) is a third mass action: its successors go to the
normal queue, so a recovery of hundreds of judgments never outranks new
submissions.
An interactive validator that fails by its own fault disables the problem for
administrator repair and holds the triggering and queued judgments without a
contestant verdict. Worker infrastructure failures follow a different path,
including those met while running or compiling a validator: the attempt aborts, no
completion event or notification is published, and the judgment remains
non-terminal for bounded recovery. Dispatch resets partial case results before
each retry. After retry exhaustion the judgment stays on an explicit operator
hold rather than becoming `FAILED` or disappearing.

A Contest (Web) judgment follows the same rules. `submission_judgments` carries
its own attempt count, last operational reason, `retry_not_before`, `held_at`,
`hold_reason`, and `last_progress_at`. Every dispatch spends one attempt in the claiming `UPDATE`,
which also refuses a held judgment, one still inside its retry window, and one
whose budget (`NOCA_JUDGE_REAPER_MAX_REQUEUE_COUNT` retries after the first
attempt) is spent. A failure the attempt itself catches waits
`NOCA_JUDGE_REAPER_STALE_THRESHOLD_MINUTES` from the failure; an abandoned
attempt the reaper requeues is eligible at once, since the stale threshold
already elapsed. Only two causes still end as `FAILED`: a problem without a usable
custom validator and a validator that fails to compile. Everything else (missing
language, pool, Docker, a test-file or database mismatch, a validator that
exits uncleanly twice) is operational. A claim beyond the budget is refused without
revoking a healthy last attempt. Exhaustion, in either the failing attempt or the
reaper, ends in a hold with an `OPERATIONAL_HOLD` audit row and no verdict;
the reaper leaves a `reaper_dropped` tombstone, with the dropped claim token,
until the reconciler has persisted the hold. Staff see the state on the review
page and in the judging history, and recover a held judgment through the same
audited rejudge as a `FAILED` one. Teams never see it.

The claim initializes `last_progress_at` using database wall time and clears
the previous retry deadline. The worker renews durable progress between
compilation phases and at the same case boundaries as its Valkey progress,
before renewing the queue claim. An exhausted attempt whose checkpoint has
expired can be held even after losing every queue key and its worker. Progress
and hold serialize on the judgment row, fenced by the owning attempt token;
recovery reads database wall time after acquiring that lock. A recent
checkpoint preserves the healthy attempt. A missing checkpoint receives a full
grace period, rather than using old start times or optional diagnostics.

An Arena rejudge has a side effect beyond the verdict itself. Every Arena
judgment that finishes with a verdict or `FAILED` reconciles the submitter's `arena_problem_solvers` row against
the submissions that are still Accepted, in the judgment's own transaction:
no Accepted submission remains and the row is deleted, an Accepted one remains
and `solved_at` moves to the first of them. That table is the input to a
measurement -- problem difficulty, the `PROBLEMS_*` counts, First Solver's
ordering, Full Clear, and the profile progress list all read it -- so a
withdrawn AC must stop counting. Badges themselves are never taken back; see
[ARENA_BADGES.md](ARENA_BADGES.md).

The same reconciliation runs when a judgment reaches `FAILED`. `FAILED` is
terminal and produces no verdict, so an Accepted judgment superseded for a
rejudge that then failed would otherwise leave the pair counted as solved with
nothing Accepted behind it. Validator containment doesn't fail queued
judgments: it holds them, which keeps them non-terminal, so like any hold it
leaves the pair as the pending rejudge left it until a resumed judgment
produces a verdict.

The reconciliation runs on every finishing judgment, not only on a non-Accepted
verdict, because a bulk rejudge supersedes each prior judgment and queues a
replacement: a submission rejudged to Accepted *again* would otherwise keep a
`solved_at` copied from a judgment that is now `SUPERSEDED`, since the insert
path returns early whenever a row already exists. Jobs also settle out of
submission order, so only a full re-derivation of the pair converges regardless
of the order results arrive in. Each reconciliation holds a transaction-scoped
advisory lock on its `(user, problem)` pair, because two results for one pair
routinely land together during a bulk rejudge and would otherwise each act on a
partial view.

The aggregate counters are deliberately left alone.
`arena_problem_ratings.solved_users` and `total_tries_before_solve` are a
batch-derived cache of the solver rows, rewritten from them by the rating worker
on every cycle, and the judge writes neither. It cannot: an absent solver row
does not mean a first solve, because a withdrawn AC deletes the row while
leaving the counters untouched, so incrementing on the next AC for that pair
would credit the same user twice. Rows written before this behavior existed are
corrected once by `scripts/arena/reconcile_arena_solvers.py`.

Arena account deletion coordinates with both ends of this flow through
`shared.services.arena_account_lifecycle`. Submission creation locks and freshly
checks the user immediately before inserting. The route's authentication gate
has already required an active account. The autojudge locks the
same user, then the submission, before it stores a completed judgment. That user
lock reads the primary key alone: the autojudge needs to know only whether the
account still exists, and it runs without a `SecretsManager`, so it must not
load the account's encrypted columns. If either
writer acquired the user lock first, deletion waits and then removes what it
wrote; if deletion acquired it first, the writer resumes to a missing account
and writes nothing. Because deactivation and deletion are atomic, no other
transaction observes the temporary inactive row. The delete transaction
explicitly removes Arena submissions before deleting the user because that FK
is RESTRICT. Post-commit Valkey queue cleanup is only an optimization: stale
jobs cannot recreate rows because the database lock and existence checks remain
authoritative.

Arena problem purge uses the same concurrency boundary. Submission creation
locks the problem row before the user row, while purge first takes the global
`arena:derived-data` advisory lock and then locks problem, affected problem-set,
user, submission, and judgment rows. Purge is refused while a judgment, AI job,
or validator compilation is non-terminal, so it never removes inputs from an
active worker. Once committed, stale Valkey notifications are harmless: their
database rows no longer exist. Ratings, rankings, statistics, heatmaps, and
rating history converge during their next worker cycles rather than in the
purge request. Purge clears the badge cycle's reconciliation timestamp, forcing
its next pass to re-derive badges from all remaining submissions.

Retirement is non-destructive. It forces the problem disabled but existing open
problem-set assignments may still create set-tied submissions; private practice
submissions and new assignments are rejected. Removing a problem from an open
set preserves the submission and clears only its `problem_set_id`. Closing a set
freezes self-contained membership and result snapshots, allowing a later purge
to delete live submissions without changing closed assignment history. A
set-tied submission locks the problem-set row and only then decides whether the
set accepts it: the row is re-read, a set whose membership is frozen is refused
whatever its dates say, and the deadline is judged by a clock read after the
wait. The closure snapshot freezes the set under the same lock, so a tied
submission either commits before the freeze, and is part of the snapshot and of
the similarity analysis, or is refused. A request that began before the deadline
and waited past the closure is refused. Under the same lock the set's language
policy is checked: a set in `SELECTED` mode refuses a language outside
`arena_problem_set_languages`, before any submission, judgment, counter or job
exists. A policy edit takes that row lock too, so a tie sees either the old
policy or the new one.
Explicit closure snapshots immediately; the rating worker snapshots naturally
elapsed sets before its next problem-rating recomputation.

An administrator can reopen a closed set from the manage page. Reopening, in one
transaction under the `arena:derived-data` lock, deletes the four snapshot
tables, clears `membership_frozen_at`, stores the new future deadline, requests
a full badge reconciliation, and writes an `admin_action` audit event. Rating
is unaffected (it derives from solvers, not snapshots). The set accepts
submissions again and is re-snapshotted when the new deadline passes, capturing
the verdicts and ratings then in force. Reopening is refused when the frozen
history refers to purged problems, since that history cannot be rebuilt.

## Contests requiring human review

Judges and contest administrators can confirm an autojudge result. UberAdmins
can view the review page but cannot create confirmations because confirmation
records reference contest users.

```
If contest.autojudge_only = false
    │
    │  judges, admins, and uberadmins may open the review page
    │     GET /c/{slug}/submissions/{submission_id}/review
    │  page shows:
    │     - source code with syntax highlighting
    │     - active judgment test-case results
    │     - current autojudge/final-verdict confirmation panel
    │     - confirmation controls for eligible judges and admins
    ▼
Human review and confirmation flow
    │  1. Only contest JUDGE and ADMIN users can confirm
    │  2. Autojudge-only contests hide confirmation controls; acquire and
    │     confirm endpoints return 404
    │  3. The active judgment must be DONE
    │  4. With Valkey available, the actor acquires the review lock with
    │     POST /c/{slug}/submissions/{submission_id}/acquire-review
    │  5. Submit the confirmation with
    │     POST /c/{slug}/submissions/{submission_id}/confirm
    │  6. One actor may confirm a judgment at most once
    │  7. A chief-judge or ADMIN confirmation sets final_verdict immediately
    │  8. Otherwise, two non-decisive confirmations must match the
    │     autojudge_verdict
    │  9. Model hooks derive final_verdict and append audit rows
    │  10. When final_verdict becomes available, Web:
    │      - creates an accepted-result balloon task when required
    │      - commits the authoritative result
    │      - publishes a final VerdictEvent on judge:results
    │      - invalidates the contest scoreboard cache
    ▼
Submission is fully resolved
```

## Rejudge requests and audit

Failed and held Web judgments are surfaced to the chief judge and contest
admins by a standing warning on the contest dashboard (`FAILED` and held counts,
a link to the list; no email, no per-attempt notification, never shown to
teams). The admin counters list held judgments apart from queued and running
ones. A recovery batch recovers many of them at once; see
[Failure-recovery batches](#failure-recovery-batches).

The chief judge, a contest administrator, or an UberAdmin can request an
individual rejudge after a final verdict exists, or recover a submission whose
current judgment is `FAILED` (an internal failure with no verdict) or held
by the judge after exhausting its attempts. The
review page posts the judgment it showed; under a `FOR UPDATE` lock on the
submission, shared with the limit-change batches, the service checks that it is
still the current judgment, so a repeated, concurrent or outdated request
creates no second replacement, even if the first one already finished. Queued,
running and `DONE`-awaiting-confirmation judgments are refused. The failed
judgment keeps its error, results and diagnostics as `SUPERSEDED`; the
replacement keeps the submission's original time. The confirmation modal requires
a reason, trimmed and validated server-side to 10–500 characters. The service
marks the old judgment `SUPERSEDED`, creates its `QUEUED` replacement, and adds
one `WEB` / `REJUDGE_REQUESTED` audit event in the same database transaction.
The route commits before enqueueing the replacement in Valkey. If publishing
fails the request stays registered and the reconciliation re-enqueues the
`QUEUED` replacement, so nothing is orphaned.

The event references the replacement, its predecessor, the submission, the
request time and contest-relative time, and exactly one available identity
(`actor_user_id` or `actor_uberadmin_id`). A limit-change batch supplies a fixed
message and its batch ID instead of requiring an individual justification. Its
requester is the authenticated actor who queues the batch, independently of the
actor who originally changed the limits.

### Failure-recovery batches

From the failure list the operator selects ticked rows or all filtered results
(every page). Preparing fixes that set on the server (`judgment_recovery_batches`
and `judgment_recovery_batch_items`), so a later filter, page or new failure never
changes it; failures that appear after the preview are not included. The preparer,
and only the preparer, confirms with a 10–500 character justification.

Confirmation locks the batch row (a repeat returns the saved result), then locks the
submissions in id order and re-reads each origin: one that is no longer the current
judgment, no longer failed or held, or changed condition is skipped with a reason,
never replaced, and its successor is never substituted. Each remaining origin is
recovered by the same code as the individual path. The item results, the successors,
the `REJUDGE_REQUESTED` audit rows (`request_origin = failure_recovery_batch`,
`recovery_batch_id`) and the `COMPLETED` batch commit together; an unexpected error
rolls back all of it and leaves the batch `PREPARED`. The batch keeps each
submission's original time. Only after the commit does the route release the review
locks, enqueue the successors on the normal queue and invalidate the caches; if
publishing fails the successors stay `QUEUED` in the database and the reconciliation
re-enqueues them. A registered recovery means the new judgment exists and is queued,
not that a verdict was produced. Unconfirmed previews older than seven days are
deleted when a batch is next prepared or cancelled; completed batches are kept.

The history shows the requester, reason, origin, previous/new judgment IDs,
optional batch reference and creator, date, and contest time. The hook-created
row for the replacement is represented by the request entry rather than shown
a second time. The explicit event does not change exported timeline events.

Legacy replacement judgments with a `SUPERSEDED` predecessor show unavailable
requester/reason data; no backfill invents an identity. Available legacy batch
associations identify the batch and its creator, not its requester. Initial
submissions and automatic retries are not inferred to be rejudge requests.
Deleted or non-restored actors are also shown as unavailable, never as system
requesters. `request_origin` is stored separately from the nullable batch FK so
the origin survives deletion of the batch. This is database atomicity; it does
not make the PostgreSQL commit and Valkey operations a distributed transaction.

## Custom-validator branch

Whether this branch applies is decided by the problem's **stored validation
strategy** (`problems.validator_type` / `arena_problems.validator_type`), never
by the presence of a `problem_custom_validators` row. The two disagree in both
directions, and each disagreement used to be a silent mis-judgment: a standard
problem carrying a stale validator row was judged interactively, and an
interactive problem whose source had been removed was judged by the token
comparator against test cases that carry no expected output.

`AutojudgeDb.get_custom_validator_dispatch_state` therefore reads the strategy
from the problem row and returns it explicitly. A **standard** problem never
takes this branch whatever the validator table holds; an **interactive** problem
takes it and fails closed as non-judgeable without an active `VALID` revision;
the reserved **output checker** fails as unsupported and never falls back to the
comparator.

Incomplete drafts are allowed to exist and be saved -- a problem may have no
cases and no validator source -- and are refused at these gates instead:
submission creation, solution tests, Arena enablement, dispatch, and full
export. The rule is one shared decision
(`shared/services/problem_judgeability.py`), so the gates cannot drift apart.

When a problem is interactive, submission and dispatch both require
an active `VALID` revision. Autojudge reloads that revision at dispatch,
compiles the validator first, and then compiles the contestant. Validator
compilation or infrastructure failure never becomes a contestant verdict: a
contest judgment ends as internal `FAILED` when the validator cannot compile, and an Arena judgment follows the
operational retry and hold, because the active revision already compiled when it
was validated. Worker-local failures (pool, Docker, isolate, a missing language)
follow the operational retry and hold in a Contest too. Contestant compilation still ends as `CE` once a validator
artifact exists.

Interactive judging reads test-case **input** but never expected output: the
input parametrizes the validator. One container pair judges the whole
submission, and the judge replays the conversation once per test case in
ordinal order, writing that case's input to the validator's stdin before the two
sides talk. A case that ends `AC` advances to the next; the first non-`AC` case
stops the iteration, and its verdict becomes the submission's, exactly as the
first failing case does on a non-interactive problem. Reported wall time and
memory are the worst readings across the cases that ran. A problem with no test
cases cannot be judged and ends as internal `FAILED`.

Each side runs as an attached Docker exec, and the bridge relays every line
between them. The worker's event loop reads and writes both exec sockets
directly, without passing through the Docker SDK thread pool, so a round trip
costs a few hundred microseconds. Concurrent interactive judgments don't queue
behind each other on the pool. Validators that time the contestant still count
this relay cost; the
[interactive validator guide](custom-validator/INTERACTIVE_VALIDATOR.md#the-relay-cost-per-round-trip)
gives measured figures for sizing cases.

Interactive judging creates no test-result rows. It stores one or two
interactive-attempt rows for only the last executed test case, tagged with its
`test_case_ordinal`, carrying both exit codes/signals, contestant
resource usage, enforced-limit outcome (`MLE`, `OLE`, or a contestant-attributed
watchdog `TLE`), either the clean validator verdict or a typed crash reason,
bounded stderr excerpts, and an ordered `transcript` of the conversation.
Starting a new case clears the previous case's rows, so what survives is the
round that decided the submission.

Alongside that single conversation, the diagnostics history keeps every case.
Every submission and solution-test dispatch, interactive or standard, opens a
`judge_dispatches` row as soon as it claims its owner, and every case attempt
adds a `judge_case_attempts` row in the same transaction as its result record
(or alone and claim-fenced when the case has no result row, such as an Arena
`AC` case). Those rows hold timing, isolate measurements, and, for interactive
judgments, relayed line and byte counts, never protocol text, and they survive
later cases and later dispatches. The Web and Arena retention loop removes an
owner's whole history once it has finished and its latest dispatch is older
than `NOCA_JUDGE_DIAGNOSTICS_RETENTION_DAYS`. A reaper requeue stamps `requeued_at` on the
job hash, so the next dispatch records when it re-entered the queue and marks
the previous dispatch `abandoned` without inventing its end time. The
[judge diagnostics history](JUDGE_DIAGNOSTICS.md) defines each measure.

The `transcript` JSON column is the record of the protocol itself:
`{"lines": [{"dir": "user" | "validator", "line": ..., "partial"?: true}],
"truncated": bool}`. The judge relays every byte between the two processes, so
it records both sides in the order it observed them, split into protocol lines
(`partial` marks a trailing line that ended without a newline). The test case's
own input is deliberately excluded — it is the problem's data, not something
either side said. It is null when the bridge never ran, such as after a startup
failure or outer safety timeout. A bridge watchdog retains every line exchanged
before the stall. Recording is capture-only: past a 256 KiB cap the transcript
reports itself `truncated` while the bridge keeps relaying, so capture
truncation never changes a verdict. The Arena submission-detail and web
submission-review pages render it as the User/Validator conversation, and only
for a non-`AC` verdict — an accepted submission has no failing round to explain.

Per case, final precedence is `MLE`, `OLE`, contestant-attributed watchdog
`TLE`, unclean validator failure, contestant `RE`, then validator exit mapping:
`0` to `AC`, `1` to `WA`, `2` to `TLE`, and `4` to `PE`. Every other clean
validator exit is contestant `RE`. On watchdog expiry, the last complete
protocol line identifies the stalled receiver: a validator line followed by no
contestant reply is contestant `TLE`; a contestant line followed by no validator
reply is an internal validator failure. A partial line or no complete line is
ambiguous and remains internal. The validator's exit settles the case: a
contestant still running 2 s after it is terminated without changing the
verdict, and because that kills its container, a following case runs on a fresh
pair. Only an internal failure retries once, on a fresh container pair, for that
case. If the retry also fails and either attempt failed for a worker-local
reason (container, Docker, or isolate errors, a broken bridge, or a validator
killed by `SIGKILL` outside the watchdog), the case becomes an operational
failure, retried and eventually held in Arena and Contest alike. Only two internal
Arena attempts that are both attributable to the validator activate crash
containment; a Contest has no containment, so a validator that exits uncleanly
twice also ends in the retry and hold. Diagnostics are available only through the existing
authorized submission-detail/review pages.

## Key architectural decisions

These decisions preserve immutable submissions, recoverable queue work, and
clear ownership between Web and the judge worker.

### Why separate `submission` from `submission_judgment`?

Submissions are immutable legal records of what the contestant sent. Judgment
is a process that can be repeated through rejudging. Keeping them separate
preserves full rejudge history without changing the original record.

### Why keep `autojudge_verdict` and `final_verdict` separate?

The worker always records what the machine concluded, even when contest policy
requires human review. This preserves the raw autojudge result for audits and
rejudges while the final visible verdict remains unresolved until judges
confirm it.

### Why use `judgment_id` as the queued job identity?

Rejudges create new `submission_judgment` rows for the same immutable
submission. Queueing the judgment rather than the submission lets each judgment
attempt move independently through the worker, audit, and confirmation
pipeline.

### Why use Valkey lists and inflight tracking?

The queue protocol is deliberately small: Valkey lists, inflight timestamps,
per-attempt locks, and Lua transitions for dequeue, reconciliation, stale
recovery, and owned cleanup. This keeps each cross-replica state transition
atomic while leaving the runtime state inspectable with standard Valkey tools.

### Why are Web and the judge separate processes?

The worker executes untrusted code and needs a different security posture from
the `web/` process. Keeping the boundary at PostgreSQL, Valkey, and shared
filesystems makes it possible to harden and scale each side independently.

### Why warm run-container pools but use short-lived compile containers?

Run-phase latency matters on every submission and test case, so warm pools
amortize startup cost even though `isolate` is the authoritative inner judge.
Compilation happens once per judgment and has different write patterns, so a
disposable compile container is simpler and safer.

### Why destroy a run container after one judged submission?

The pool provides warm startup, not reuse across contestants. After contestant
code runs, the container is tainted and is destroyed to prevent state leakage
between submissions.

### Why use overlay-backed `/sandbox` instead of tmpfs?

The Docker file-injection mechanism uses `put_archive()`. A tmpfs mount at
`/sandbox` would shadow the injected files. The per-container overlay filesystem
keeps the workspace ephemeral while remaining compatible with Docker's archive
APIs.

### Why support decisive confirmation or two matching confirmations?

A contest administrator or the chief judge can finalize immediately. Other
judges require two confirmations that match the autojudge verdict. The data
model records the confirmations and the derived final verdict.


## Administrative history reports

The complete submission-history PDF reads every judgment and recorded dispatch
without applying scoreboard freeze. Its history builder is shared with the
review page. Worker judgment, dispatch, case, retry, and hold commits rotate
the report generation after commit; rollback does not invalidate it. Web
commits cover human decisions and current identity metadata. No retry creates
a new judgment: retries add dispatches, while audited rejudges create successor
judgments. This report does not change verdict or queue ownership semantics.
