# Badge reconciliation benchmark

This document explains how you measure the full Arena badge reconciliation
(`compute_badge_awards(full_reconcile=True)`, run by the rating worker's badge
loop) on synthetic data, how you compare two revisions of the code exactly, and
what the baseline measured. It is the evidence base for the scaling work tracked
in issue #318: delivery 1 (#321) built the tool and the baseline, and deliveries 2
(#322) and 3 (#323) use it to prove that their optimizations change nothing but
cost.

Related references:

- [ARENA_BADGES.md](ARENA_BADGES.md) for the badge rules being measured
- [ARCHITECTURE_RATING.md](ARCHITECTURE_RATING.md) for the badge loop and its passes
- [SHARED_SERVICES.md](SHARED_SERVICES.md) for `arena_badges` and the badge writer

## What the tool does

The benchmark is a command-line tool, `scripts/bench_badge_reconcile.py`, backed
by the `scripts/badge_bench/` package. It never changes application code: it
generates a corpus, runs the unmodified pass of a chosen git revision against a
copy of it, and records what the pass cost and what it wrote.

1. `generate` creates a `noca_bench_*` seed database, migrates it with the
   revision's own `alembic upgrade head`, bulk-loads a seeded synthetic corpus
   with `COPY`, derives `arena_problem_solvers`, and gives it a realistic
   starting ledger (see [Starting state](#starting-state)).
2. `run` clones the seed with `CREATE DATABASE ... TEMPLATE`, migrates the
   clone with the revision under test, snapshots it, runs one full pass in a
   supervised child process, snapshots it again, writes a JSON report, and drops
   the clone.
3. `compare` diffs two runs' snapshots exactly.
4. `explain` replays the slowest captured statements under
   `EXPLAIN (ANALYZE, BUFFERS)` on a fresh clone, inside rolled-back
   transactions.
5. `explain-pages` explains the history read of every page of a full pass, on
   the pass's own connection, and gates each page's access (see
   [Explaining every page](#explaining-every-page)). Its output is diagnostic,
   never an acceptance result.
6. `cleanup` drops benchmark databases, and `suite` chains `generate` (when the
   seed is missing), two full runs, one minimal run, and `compare`.

Outputs go to `.scratch/badge-bench/` by default (`--out-dir`), which git
ignores. Raw reports stay there; this document carries the summarized numbers.

## Safety model

The tool creates, writes, and drops whole databases, so it refuses every target
it doesn't own before issuing any writing statement.

- **Explicit admin connection.** You must pass `--admin-dsn
  postgresql://user@host:port/maintenance_db`. The tool never falls back to the
  application's `NOCA_DB_*` connection, and it refuses a DSN that contains a
  password. Supply the password through libpq's own mechanisms: `PGPASSWORD`,
  `PGPASSFILE`, or `~/.pgpass`. Reports and logs record the target as
  `user@host:port/db` only.
- **One gate for every database.** Each database the tool creates, clones from,
  clones into, migrates, snapshots, runs against, explains, or drops passes the
  same check: the name matches `noca_bench_[a-z0-9_]{1,40}`, it isn't the
  database named by `NOCA_DB_NAME` (environment or `.env`) or the admin
  maintenance database, and, when it already exists, its database comment is the
  marker `noca-badge-benchmark`. A clone validates its source and its
  destination; a valid destination never authorizes copying an unmarked
  database.
- **No foreign databases dropped.** `cleanup` only lists `noca_bench_*`
  lookalikes without the marker; it never drops them.
- **Isolated children.** Alembic and the runner start with an environment built
  from scratch: `PATH`, `HOME`, locale, libpq variables, `PYTHONPATH`, and
  exactly the five `NOCA_DB_*` variables of the benchmark database. All five are
  set explicitly because `migrations/env.py` loads the repository `.env` without
  overriding, so a missing one would be filled from your developer
  configuration. Nothing else is inherited, so no Valkey, mail, or storage
  setting reaches the child. The runner imports only the badge services, never a
  module's configuration.

`tests/scripts/test_badge_bench_safety.py` and
`tests/scripts/test_badge_bench_postgresql.py` cover these refusals, the absence
of writes before a refusal, the child environment, and the absence of
credentials in the outputs.

## Reproducing a measurement

You need a PostgreSQL role that can create databases, and the workspace
environment (`uv sync --all-packages`).

1. Export the password for libpq, without putting it on the command line:

   ```bash
   export PGPASSWORD=...   # or rely on ~/.pgpass
   ```

2. Run a scenario end to end for a revision (here, the baseline reference):

   ```bash
   uv run python scripts/bench_badge_reconcile.py \
     --admin-dsn postgresql://noca@localhost:5432/postgres \
     suite --scenario s100k --ref 708016b6 --capture-sql
   ```

3. Optional: measure a candidate tree against the same seed and compare it with
   the reference:

   ```bash
   B="uv run python scripts/bench_badge_reconcile.py --admin-dsn postgresql://noca@localhost:5432/postgres"
   $B run --seed-db noca_bench_s100k_seed --label s100k_candidate --tree .
   $B compare .scratch/badge-bench/s100k_708016b6_a.snapshot.json.gz \
     .scratch/badge-bench/s100k_candidate.snapshot.json.gz
   ```

4. Drop what you created:

   ```bash
   $B cleanup --name noca_bench_s100k_seed
   ```

`--ref` resolves a revision to its SHA and checks it out once as a detached
worktree under `<out-dir>/worktrees/<sha12>`, so the reference stays runnable
after the branch moves on. `--tree` runs an existing directory, by default this
repository. The runner child starts with that tree first on `PYTHONPATH` and its
working directory set to it, and it refuses to run if `shared` was imported from
anywhere else. Every report records the tree's SHA and any uncommitted change
under `shared/` or `migrations/`. The child uses the current virtual
environment's libraries, whose versions the report records.

Each run uses the generation's logical `now` (September 30, 2026, by default),
so two runs of the same revision see the same clock. `--timeout` (default 7,200
seconds) and `--max-rss-gib` (default 10) are the declared limits after which the
supervisor kills the runner.

`run --override module.CONSTANT=value` (repeatable) sets a batch or chunk size in
the runner before the pass, so you can vary it without editing the tree under
test. Only existing integer constants of the `shared.services.arena_badge*`
modules are accepted, and the value must be a positive integer, for example:

```bash
$B run --seed-db noca_bench_s1m_seed --label s1m_batch500 --tree . \
  --override arena_badge_reconcile.USER_BATCH=500 \
  --override arena_badge_history.HISTORY_YIELD_PER=1000
```

The applied overrides are recorded in the report, in the side file's `meta`
line, and in the runner's result.

### Explaining every page

`explain` can't explain the full pass's page reads: they read temporary tables
that exist only on the connection that staged them, and the pass reads each
page through a cursor that `auto_explain` never logs. `explain-pages` does it on
one connection instead:

```bash
$B explain-pages --seed-db noca_bench_s1m_seed --label s1m_pages --tree .
```

It clones the seed and migrates the clone like `run`. A supervised child,
isolated like the runner and refusing a `shared` from any other tree, stages the
pass with the tree's own `build_pass_population` and enumerates the pages with
the pass's own `_user_pages`, on one session. Then, for every page in order, it
explains the history read twice:

- **Prepared, the page's verdict.** This is the regime production runs in. The
  child starts the tree's `stream_history` for the page, captures the exact SQL
  and parameters it sends, and closes it the way the pass does. It `PREPARE`s
  that text once per distinct form, then runs
  `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) EXECUTE` of it with the page's own
  parameters. A full page's statement is therefore reused, as in production, and
  PostgreSQL may switch it to a generic plan after its first custom ones;
  `plan_cache_mode` is left as configured. The `pg_prepared_statements`
  counters before and after each execution record whether that plan was
  `custom` or `generic`.
- **Literal, diagnostic only.** The same statement compiled with literal
  values. It is reported beside the prepared plan and never stands in for it.

Everything is rolled back and the clone is dropped. `--override` works as for
`run`, for example to make the pages smaller.

The result, `<label>.pages.json`, records the tree, the imported `shared`
path, and `plan_cache_mode`. For every page it records:
- its users, its own submissions and judgments;
- for each plan, its regime and execution number, time, JIT time, buffers,
  spills, and every scan of `arena_submissions` and
  `arena_submission_judgments`, at any depth.

The child keeps the raw plans in `<label>.pages.jsonl`.

The access gate (`scripts/badge_bench/plan_gate.py`, with its provenance rules
in `plan_provenance.py`) passes a plan only if every such scan:

1. isn't a sequential scan, parallel or not;
2. has, in its index condition and with no `OR` anywhere in it, a conjunct that
   is exactly one of these shapes on the page key (`user_id` for submissions,
   `submission_id` for judgments), once casts and parentheses are removed:
   - `key = 'v'` or `key = ANY '{v,...}'`, every value in the page;
   - `key = $n`, `key = ANY ARRAY[$n, ...]` or `key = ANY $n`, where every
     value bound to the parameters, as captured from production, is in the page;
   - `key = alias.column`, where the reference is proven. For submissions, that
     means a Function Scan of `unnest` that ran once over a literal array or a
     bound parameter, holds exactly the page's users, and has that column as
     its only output. For judgments, it means the `id` of a submissions scan in
     the same plan that passed. Nothing is traced through a Subquery Scan: its
     outputs don't map to its child's by position, and the plan doesn't say
     which child expression each one is, so a reference through one fails.
     PostgreSQL removes a subquery that only passes its child through. Values
     and CTE scans don't show their values in a plan, so they are never page
     sources.

   A fragment isn't a shape: `key >= 'v'`, or an array widened with `||`,
   proves nothing.
3. for a correlated equality, runs no more loops than the page has keys;
4. returns, over all its loops, no more rows than the page has in that table;
5. examined no more rows than that either, counting the rows it removed by
   filter or by index recheck.

`Actual Rows` is a per-loop average printed to two decimals, so check 4 allows
0.005 rows per loop. The two removed-row counters are averages printed as whole
numbers, each rounded on its own, so check 5 takes each one's lower bound (0.5
per loop below it, never below zero) separately. That still rejects whole-table
work, and never treats removed rows as zero. A scan the gate can't classify
fails. The child explains with `VERBOSE`, which gives every node its output
columns and function calls.

The run passes only if the child succeeded with no error record, and every page
was explained, in order, and its prepared plan passed. Anything less is kept as
partial, failing evidence. The raw stream is cleared before each launch, so a
child that fails to start can't leave an earlier run's pages behind. A label
that already names an acceptance report is refused.

## Scenarios

Every scenario combines random bulk activity with a fixed block of fixture
histories. Bulk activity is Zipf-skewed across users (a heavy head and a long
tail) and problems, spread over 18 months, in eight time-zone configurations
(UTC fallback, Brazil, United States, New Zealand, Portugal, Russia, and Japan
through `pytz`). It arrives in attempt sessions that usually end Accepted, so
CE→AC, WA×n→AC, TLE/RE/PE→AC, and 90-second bursts occur naturally. Enrolled
users submit part of their sessions through their classes' sets, some of them
near `starts_on` and the deadline. Memberships include removed and re-enrolled
users, and about 5% of problems are disabled.

Judgments vary in shape: about 2% of submissions are rejudged (a superseded row
plus a newer one), 0.3% have two non-superseded judgments tied on `created_at`,
0.2% have a superseded row tied at the active timestamp, and some are pending,
failed, or unjudged. These are the cases where the loaders' judgment selections
differ.

The fixture block (`scripts/badge_bench/fixtures.py`, 1,123 submissions)
guarantees that every badge takes its granting path at every scale, with
submissions on both sides of the rule boundaries: 05:00, 06:59:59, and 07:00
local time; exactly 720 hours versus one second less; exactly 24 hours versus
one second more; 9 versus 10 WAs; the 10-minute Photo Finish and 24-hour Early
Bird windows; 90 versus 91 seconds for Loco Coder; a grinder who solves 1,000
problems in about 400 consecutive days; 25 measured solvers for Clean Code; and a
low solve-rate problem for Rock Cracker.

| Scenario | Submissions | Users | Problems | Purpose |
| --- | ---: | ---: | ---: | --- |
| `coverage` | 12,000 | 150 | 1,100 | Small, every badge; used by the tests |
| `s100k` | 100,000 | 2,000 | 1,200 | Scale |
| `s500k` | 500,000 | 10,000 | 2,000 | Scale |
| `s1m` | 1,000,000 | 20,000 | 3,000 | Scale |
| `s5m` | 5,000,000 | 30,000 | 5,000 | Scale (attempted) |
| `users33k` | 400,000 | 40,000 | 1,500 | More than 32,767 users with ACs (uniform activity) |
| `problems33k` | 400,000 | 4,000 | 40,000 | More than 32,767 problems |
| `hot_user` | 1,000,000 | 20,000 | 3,000 | One user with 30% of sessions |
| `hot_pair` | 1,000,000 | 20,000 | 3,000 | One user/problem pair with 20% |
| `hot_problem` | 1,000,000 | 20,000 | 3,000 | One problem with 30% |
| `long_calendar` | 500,000 | 10,000 | 2,000 | 50 users with one AC a day for 10 years |
| `many_links` | 500,000 | 10,000 | 2,000 | One class whose sets hold 110,000 set/problem links |

The scale scenarios up to `s1m` keep users and problems below asyncpg's 32,767
bind-parameter limit on purpose, so they measure time and memory instead of
stopping at the first unbatched `IN` list; the two `*33k` scenarios test the
limit separately. `s5m` crosses it, because one statement binds users and
problems together (see [Parameter limit](#parameter-limit)). Fixture and
long-calendar users come on top of the bulk users.
`generate --set name=value` overrides any parameter of
`scripts/badge_bench/scenarios.py`.

### Starting state

The production pass runs over a ledger that is mostly right, so the seed gets
one too. By default (`--ledger prime`), the reference pass runs once on the
seed at `now - 1 day`, and the result is then perturbed deterministically: 3% of
rows deleted (the measured pass re-inserts and notifies), 3% moved to another
submission of the same user (re-anchored in place), 2% of users given a badge
they don't earn (revoked), 20% of streak rows reset, and half of the historical
notifications marked read. If priming fails at a scale, `--ledger random` (the
automatic fallback) builds a cruder ledger in SQL alone; the generation report
records which mode was used.

## Metrics

A report (`<label>.report.json`) holds the revision, tool SHA, scenario
parameters, seed, real row counts, host CPU and memory, cgroup limit, rlimits,
library and PostgreSQL versions, the PostgreSQL settings that shape query cost,
the declared limits, and these measurements:

- **Outcome.** `ok`, `error` (with the exception), `timeout`, `rss_limit`,
  `oom` (only with a new `oom_kill` in the cgroup's `memory.events`), or
  `killed_by_signal:<n>`.
- **Time.** `pass_total` is the whole pass including reads, writer,
  notifications, and commit. `compute` excludes the commit, `commit` is the
  commit alone, and `transaction` runs from the first statement to the end of
  the commit. Generation and migration times are reported separately.
- **Stages.** Inclusive and exclusive seconds per stage path, for example
  `compute_badge_awards > _desired_badges > award_streaks`. The runner wraps the
  badge functions at runtime in their defining module and in every module that
  imported them, so internal calls such as the writer's
  `_notify_awards > create_arena_notifications` are attributed. Per-row
  helpers (`as_utc`, `timezone_name`, private sync helpers) are never wrapped.
- **SQL.** Statements, bound parameters, executemany rows, failures, and the
  largest number of parameters bound to one statement, with its stage. The top
  statements by total time are aggregated by a fingerprint whose `IN` and
  `VALUES` lists are collapsed.
- **Memory.** Runner RSS at start, after imports, before the pass, at the end,
  and its peak (`VmHWM`), plus the supervisor's one-second RSS samples.
- **Coverage.** Holders per badge, badges without holders, and the rows the
  pass inserted, re-anchored, and revoked.

- **Phases.** For a tree that has `build_pass_population`, `phases` splits the
  full pass at the moment it returns. `staging` is that call, which stages the
  population inputs and runs every population statement. `pages` is the rest of
  `reconcile_full_pass`, including the first page's history read. Minimal
  instrumentation always times that function as a phase marker. A tree without
  it, such as the #321 reference, has no split (`null`).
- **Contention.** The host's load averages and the server's other active
  backends (per database, autovacuum workers included), taken just before and
  just after the pass (`contention` in the report). A run is attributable to
  the code only when nothing else competed for the machine.

The runner streams stages and failed statements to `<label>.side.jsonl` as they
happen, so a run that is killed still reports how far it got.

`--instrument full` (the default) times every stage; `--instrument minimal`
times only the stages `arena_badges` calls directly. `suite` runs both, so you
can read the instrumentation overhead off the two reports. Budgets use the
minimal runs.

## Comparing runs

`compare` refuses to compare runs whose starting snapshots differ, because a
difference could then come from the starting state. For runs that started from
the same state, it reports these categories, and it exits non-zero on any
difference:

- **Per run, against its own starting state:** surviving badges keep their row
  `id` and `awarded_at`; historical notifications are unchanged; each user with
  newly inserted badges gets exactly one new notification whose `source_ref` is
  the smallest inserted badge id and whose `context.badges` lists exactly the
  inserted badges.
- **Across runs:** the ledger `(user_id, badge) -> submission_id`, survivor
  identity, the `arena_user_ratings` streak columns, the new notifications by
  user, kind, title, message, target URL, read state, and `context` (badge order
  included; new ids and timestamps may differ), and the cycle-state row.

`tests/scripts/test_badge_bench_compare.py` introduces each kind of difference
deliberately and checks that it is detected.

### Known reference nondeterminism

The reference itself isn't deterministic when a submission has two judgments
sharing the active `created_at` (issue #324). `load_pair_history` returns one row
per tied judgment, superseded ones included, ordered only by submission, and
`per_ac_awards` reads the verdict of the last earlier row for BUG_KILLER (RE)
and TRIMMER (PE). Two runs of the same revision can therefore differ in those
two badges, and in their notifications, on corpora with tied judgments. The
other per-AC badges count rows or use `any()`, so they don't depend on the
order.

Exact equivalence is therefore demonstrated on tie-free twins of the scenarios
(`--set tie_rate=0 --set superseded_tie_rate=0`); the default scenarios keep the
ties, which the issue requires, and their BUG_KILLER and TRIMMER differences are
reported as this known cause. A candidate that fixes #324 is expected to change
exactly those rows.

Issue #324 fixed this: `load_pair_history` now gives each earlier submission the
verdict of its single active judgment, with the judgment id breaking a tie. The
fix also changes Never Give Up and Bit Scrubber, which used to count tied rows.
`708016b6` stays the measured baseline and is still nondeterministic on tied
corpora. Any revision that includes #324 is deterministic on them, so use one as
the reference when you compare candidates on the default scenarios. Against
`708016b6`, a revision with #324 differs only in those four badges, on users
whose history has tied judgments.

## Interpreting the results

Read a report in this order: outcome, then `pass_total`, then the top stages by
exclusive time, then the top SQL fingerprints of those stages. A stage whose
call count equals the user count is an N+1. "Max params in one statement" is
what asyncpg binds to a single execution; its limit is 32,767 parameters per
statement, so any count that grows with users or problems eventually fails.
Peak RSS includes about 70 MB of imports; compare it with `before_pass`.

## Baseline

This section records the baseline of the reference revision `708016b6`, measured
from October 15 to 16, 2026. Every number is measured unless it's marked as an
extrapolation. Raw reports stay in `.scratch/badge-bench/` on the measuring
host.

### Environment

All runs used the same host and PostgreSQL instance, with no container memory
limit (`memory.max` is `max`).

- **Host:** Intel Core i5-10500T (12 logical CPUs, 2.30 GHz), 14.9 GiB RAM,
  Linux 7.0.
- **PostgreSQL:** 18.6 (Debian), `shared_buffers` 128 MB, `work_mem` 4 MB,
  `effective_cache_size` 4 GB, `max_parallel_workers_per_gather` 2, JIT on.
  Reports written before #322 record `shared_buffers` as `163848kB` and
  `effective_cache_size` as `5242888kB`: the tool joined the raw page count to
  its `8kB` unit. The
  server's settings did not change; reports now record what `SHOW` returns.
- **Limits:** 7,200 seconds and 9 GiB RSS per run, except `s1m` (14,400
  seconds).

### Campaign and overrides

The campaign was reduced from the full plan to fit about 10 hours of machine
time. These deviations from the scenario table apply:

- `s100k` and `s500k` started from a primed ledger and ran twice in full and
  once minimal (`s100k`). Every other scenario started from `--ledger random`
  and ran once.
- The concentration and residual-state scenarios (`hot_user`, `hot_pair`,
  `hot_problem`, `long_calendar`, and `many_links`) ran with `--set users=4000`,
  so they finish within the limits while the concentration stays the same.
- The first `users33k` run used Zipf activity and left only about 18,000 users
  with an AC, so it didn't test the limit. The scenario now uses uniform
  activity (`zipf_users=0.0`), and the table reports the rerun.

### Results

The table lists one run per scenario. Peak RSS is the runner's `VmHWM`; every
run starts the pass at about 70 MiB. "Max params" is the largest number of
parameters bound to one statement.

| Run | Submissions | Users | Outcome | Pass (s) | Peak RSS (MiB) | Statements | Max params | Dominant stage (exclusive) |
| --- | ---: | ---: | --- | ---: | ---: | ---: | ---: | --- |
| `coverage` | 12,000 | 206 | ok | 3.9 | 95 | 702 | 1,309 | — |
| `s100k` | 100,000 | 2,056 | ok | 114.5 | 225 | 6,235 | 3,330 | `award_streaks` 101 s |
| `s500k` | 500,000 | 10,056 | ok | 2,859 | 778 | 28,489 | 10,925 | `award_streaks` 2,745 s |
| `s1m` | 1,000,000 | 20,056 | ok | 11,362 | 1,472 | 60,503 | 20,202 | `award_streaks` 11,041 s |
| `s5m` | 5,000,000 | 30,056 | error at 400 s | — | 3,299 | — | > 32,767 | `load_pair_history` |
| `users33k` | 400,000 | 40,056 | error at 7 s | — | 310 | — | > 32,767 | `load_pair_history` |
| `problems33k` | 400,000 | 4,056 | error at 7 s | — | 314 | — | 38,673 | `load_pair_history` |
| `hot_user` | 1,000,000 | 4,056 | ok | 2,927 | 1,483 | 14,635 | 9,000 | `award_streaks` 2,641 s |
| `hot_pair` | 1,000,000 | 4,056 | timeout at 7,200 s | — | 1,255 | — | — | `per_ac_awards` 6,253 s |
| `hot_problem` | 1,000,000 | 4,056 | ok | 3,578 | 1,450 | 14,683 | 9,000 | `award_streaks` 2,683 s |
| `long_calendar` | 500,000 | 4,106 | ok | 1,546 | 796 | 14,277 | 9,000 | `award_streaks` 1,456 s |
| `many_links` | 500,000 | 4,056 | ok | 1,378 | 776 | 14,535 | 9,000 | `award_streaks` 1,287 s |

Repeat runs agree closely: `s100k` took 114.5 and 115.1 seconds, and `s500k`
took 2,859 and 2,869 seconds. The minimal `s100k` run took 113.5 seconds, so the
full instrumentation costs about 1%. Loading the corpus took 109 seconds at one
million submissions and 1,245 seconds at five million.

### Bottlenecks

Two code paths cost more than everything else combined, and a third limit stops
the pass outright.

- **`award_streaks` is an N+1 that rescans the table.** It issues one query per
  user with an AC (fingerprint `dd94968cd3b3`: 1,932 calls at `s100k`, 8,900 at
  `s500k`, and 17,177 at `s1m`). Each call joins the unscoped active-judgment
  subquery, so it re-aggregates the whole `arena_submission_judgments` table:
  the `s1m` plan hashes 998,000 aggregated rows and spills them to disk in 16
  batches under the 4 MB `work_mem`. The mean call costs 50 ms at `s100k`,
  304 ms at `s500k`, and 635 ms at `s1m`, so the stage grows with users times
  table size. It's 75% to 97% of every completed pass from 100,000
  submissions up.
- **`per_ac_awards` is quadratic in a pair's history.** For each AC,
  `_submissions_before` rescans the whole history of its user/problem pair, so
  a pair with n submissions and k ACs costs k × n. It took 130 seconds on
  `hot_user`, 732 seconds on `hot_problem`, and 6,253 seconds on `hot_pair`,
  whose run then hit the time limit inside `award_streaks`.
- **`_solved_at`** is a second per-user query (fingerprint `fd564db9d043`,
  17,177 calls and 154 seconds at `s1m`). It's cheap per call but scales the
  same way.

Other captured statements run once per pass. At `s1m`, the slowest ones are
`_load_set_ac_rows` (12.6 seconds), `award_this_is_the_way` (10.7 seconds), and
`load_pair_history` (9.6 seconds) under `EXPLAIN ANALYZE`. The many set/problem
links of `many_links` didn't create a bottleneck of their own.

Memory grows with the corpus, not with the concentration: peak RSS is about
225 MiB at 100,000 submissions, 778 MiB at 500,000, and 1.45 GiB at one million,
whether or not one user, pair, or problem dominates.

### Parameter limit

The 32,767 bind-parameter limit of asyncpg is confirmed. `load_pair_history`
binds one `IN` list with every user who has an AC and another with every
problem that has one, so the limit applies to the sum of the two. The pass
fails with `InterfaceError: the number of query arguments cannot exceed 32767`
whenever that sum exceeds it:

- `problems33k` binds 38,673 parameters (about 4,000 users and 34,600
  problems).
- `users33k` binds more than 32,767 parameters, nearly all of them for its
  40,000 uniformly active users.
- `s5m` binds about 30,000 users and 5,000 problems, after 400 seconds and
  3.3 GiB spent loading events.

At `s1m`, the largest statement binds 20,202 parameters. No later stage was
reached in the failing runs, so other unbatched statements may hit the limit
once this one is batched.

### Measured and extrapolated scales

The pass completed at 100,000, 500,000, and one million submissions. It can't
complete at five million on this code at all, because of the parameter limit.
These figures for five million are extrapolations, not measurements:

- **Time.** The mean streak query grew about linearly with table size (50 ms,
  304 ms, and 635 ms), so it would reach about 3.2 seconds at five million.
  With about 30,000 users with an AC, `award_streaks` alone would take about
  27 hours.
- **Memory.** Peak RSS grew about linearly at roughly 1.45 GiB per million
  submissions, so five million would need about 7 GiB, close to the 9 GiB
  limit.

### Equivalence

Two runs of the same revision are exactly equal on the tie-free twins: `compare`
found no differences at `s100k` (13,642 badges, 325 new notifications) or
`s500k` (57,925 badges, 8,787 new notifications). With ties, the same revision
differs from itself in BUG_KILLER and TRIMMER only: 4 ledger rows and 2
notifications at `s100k`, and 7 ledger rows and 5 notifications at `s500k`,
all explained by [Known reference nondeterminism](#known-reference-nondeterminism).

### Budget for delivery 2

The issue leaves the numeric limits to be set after this baseline. Delivery 2
(#322) must meet these limits on the recorded host and configuration, measured
with `--instrument minimal`:

| Scenario | Outcome | Pass time | Peak runner RSS |
| --- | --- | ---: | ---: |
| `s1m` | ok | at most 240 s | at most 1 GiB |
| `s5m` | ok | at most 900 s | at most 2 GiB |
| `users33k`, `problems33k` | ok | at most 120 s | at most 1 GiB |
| `hot_user`, `hot_pair`, `hot_problem` (4,000 users) | ok | at most 240 s | at most 1 GiB |

No statement may bind more than 32,767 parameters at any scale. Compared with
the tie-free twins, a candidate must produce no differences other than the
documented #324 rows.

The reasoning behind these values is this:

- **Time.** Without `award_streaks` and `per_ac_awards`, the `s1m` pass would
  take about 300 seconds. Without the per-user `_solved_at` query too, it would
  take about 142 seconds, which is the sum of about fifteen statements of 5 to
  17 seconds each. Most of them re-aggregate the active judgments on their own.
  Removing those three per-user and quadratic paths is enough to meet 240
  seconds at one million. The same statements grow with the table, so five
  million gets 900 seconds instead of five times as much, which leaves room
  for batching. The PRD's indicative "few minutes" goal at five million needs
  the repeated scans shared as well, and stays a goal rather than a limit.
  `users33k` and `problems33k` have 400,000 submissions and keep 120 seconds.
- **Memory.** The 2 GiB limit at five million is a quarter of the extrapolated
  7 GiB of the current design. It can be reached only by processing users in
  bounded batches instead of loading every event at once, which is what the
  first optimization of #318 proposes.
- **Concentration.** The concentration scenarios have the same corpus size as
  `s1m`, so they get its limits. A hot pair must not cost more than a spread-out
  corpus.

## Delivery 2 results

This section records the final #322 candidate against that budget, measured
from October 20 to 21, 2026 on the host and configuration of the baseline. The
candidate is `fd1032d2` plus the C6 changes, including the FLAWLESS join (see
[The FLAWLESS join](#the-flawless-join)). The reference is `4d31f19a`, the first
revision with #324. Every run used `--instrument minimal`, and the raw reports
stay in `.scratch/badge-bench/`.

Issue #324 made the reference's per-AC history selection deterministic on
tied judgments, but not every tied history: the reference leaves the order of
tied judgments with different verdicts undefined for THIS_IS_THE_WAY, which the
candidate fixes by judgment id (the maintainer's decision D1). Every comparison
below was equal; that does not make the reference deterministic for every tied
history.

### Method

Each scenario's candidate ran twice (`a` and `b`) on clones of one seed, and
`compare` checked `a` against `b`. The equivalence check against the reference
depends on the scenario:

- **Kept seeds:** `hot_user` and `hot_problem` started from a primed ledger.
  Their reference runs, about three hours each, finished before the FLAWLESS
  join. The seeds were kept, and the final candidate was compared with those
  saved reference snapshots.
- **Random-ledger seeds:** `s1m`, `long_calendar`, and `many_links` ran the
  reference again on a new seed generated with `--ledger random`, and the
  candidate ran on clones of the same seed. A primed seed can't be regenerated
  identically, because priming runs the reference, and priming costs about as
  long as a reference run (three hours at `s1m`). `compare` needs the same
  starting state for both runs, so a random-ledger seed shared by both was the
  cheaper way to get it. The seeds were kept until every comparison finished.
- **Ties and no ties:** `s100k` and `s500k` ran the reference and the candidate
  on a primed seed, with tied judgments and on their tie-free twins.
- **Budget only:** `s5m`, `users33k`, `problems33k`, and `hot_pair` compared `a`
  with `b`. The reference can't complete on them (see [Baseline](#baseline)).

### Results

Every run finished `ok` with no SQL errors, and every comparison was equal.
Times are `pass_total`, the pass from its first statement to the end of its
commit, which is what the budget limits. The child process's wall time adds
about 0.5 seconds of startup and shutdown. Peak RSS is the runner's `VmHWM`,
the larger of the two candidate runs. "Max params" is the largest number of
parameters bound to one statement.

| Scenario | Reference (s) | Candidate a / b (s) | Peak RSS (MiB) | Max params | Badges | Budget |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| `s100k` | 110.4 | 8.5 / 8.5 | 85.6 | 5,832 | 13,656 | — |
| `s500k` | 2,827.7 | 46.4 / 46.8 | 90.3 | 5,706 | 58,054 | — |
| `s1m` | 11,193.8 | 118.9 / 118.7 | 102.5 | 8,307 | 107,642 | met (240 s, 1 GiB) |
| `s5m` | — | **1,275.4** / 673.2 | 115.4 | 8,955 | 275,169 | **missed by `a`** (900 s, 2 GiB) |
| `users33k` | — | 92.2 / 87.8 | 106.8 | 8,856 | 224,368 | met (120 s, 1 GiB) |
| `problems33k` | — | 40.3 / 42.1 | 113.4 | 8,928 | 36,266 | met (120 s, 1 GiB) |
| `hot_user` | 10,308.4 | 98.4 / 99.2 | 96.5 | 5,424 | 88,772 | met (240 s, 1 GiB) |
| `hot_pair` | — | 121.6 / 119.0 | 105.1 | 8,145 | 95,730 | met (240 s, 1 GiB) |
| `hot_problem` | 11,717.4 | 103.6 / 103.3 | 94.2 | 5,610 | 111,289 | met (240 s, 1 GiB) |
| `long_calendar` | 2,570.4 | 58.2 / 58.1 | 96.3 | 8,046 | 45,327 | — |
| `many_links` | 2,833.8 | 84.7 / 85.2 | 96.6 | 8,451 | 57,968 | — |

The tie-free twins were equal to the reference too: 13,642 badges at `s100k`
(8.5 seconds against 110.1) and 57,925 at `s500k` (45.3 against 2,820.8). No
statement binds more than 8,955 parameters in these runs, against the 32,767
limit; every bound list is capped by a module constant.

Peak runner RSS stayed between about 85 and 115.4 MiB in the measured
scenarios, from 100,000 to five million submissions, about 70 MiB of which are
imports. That is an observation, not a constant bound: a user's accumulator
state still grows with their distinct problems, local days, and languages,
which are the residual limits of the design.

### Transaction duration

The pass still runs in one transaction, as #322 requires, so the transaction
lasts as long as the pass: from 8.5 seconds at `s100k` to 673.2 and 1,275.4
seconds at `s5m`. The commit itself took at most 0.141 seconds in the final
runs (`users33k` run `b`). That transaction holds the `arena_badge_cycle_state`
row lock throughout, and it is the duration that delivery 3 (#323) is meant to
bound.

### The s5m budget miss

The 900-second limit at five million stays unmet: the first candidate run took
1,275.4 seconds, the second 673.2. Nearly all of the difference is in the
population stage before the first page of users: the first page started about
802 seconds into `a` and 201 seconds into `b`, and the 31 pages took about 473
seconds in both.

The variance repeats an earlier pattern. The C5 candidate took 984.8 and 719.6
seconds, while four runs of an earlier experiment, two of them
after an explicit `VACUUM ANALYZE` of the seed, all took 719 to 726 seconds.
What was observed around the slow run:

- The `contention` sample taken just before `a` saw one other active backend on
  the freshly generated seed; the sample before `b` saw none. `users33k` showed
  the same pattern, with a 4.4-second difference between its runs. These are
  two samples per run, taken before and after the pass and excluding the
  measured clone, so they can't show what competed during the run or identify
  the backend.
- The server log shows no checkpoint during `a`'s population stage.

The cause is unknown. A concurrent autovacuum of the new seed is one
hypothesis, and the earlier `VACUUM ANALYZE` experiment didn't support it. The
miss is recorded as measured, and seed preparation and server memory settings
were left unchanged.

### Query plans (diagnostic)

The final candidate's dominant statements were explained on October 21, 2026,
on new `--ledger random` seeds of `s1m` and `s5m`. These are diagnostic runs,
separate from the acceptance results above: plan analysis adds timing overhead,
every pass was rolled back, and no seed preparation or server setting changed.
The statements over the pass's temporary tables can only be explained on the
connection that staged them, so `explain` (which replays statements on a fresh
connection) couldn't be used. Two scratch scripts were used instead:

- One full pass per seed with `auto_explain` (`log_analyze`, `log_buffers`,
  statements of 500 ms or more) loaded on the pass's own connection. The pass
  took 126.4 seconds at `s1m` and 740.7 at `s5m` with analysis on.
- The streamed per-page history read is closed by a rolled-back savepoint, which
  `auto_explain` doesn't log. So that statement, built by the pass's own
  `_history_select(page, staged_members=True)`, ran under
  `EXPLAIN (ANALYZE, BUFFERS)` after staging on the same connection, for the
  first page and for the page of the user with the most submissions.

The plans show where the time goes:

- **Staging dominates the population stage.** At `s5m`, filling
  `badge_pass_ac` took 91.1 seconds and `badge_pass_accepted` 68.1, out of about
  223 seconds before the first page; at `s1m`, 9.7 and 9.9 out of about 32.
  Both select the latest judgment of each submission. The planner estimates 1
  row (9,599 for `badge_pass_accepted`) where there are about 1.95 million at
  `s5m`, so it chooses a nested loop of that many primary-key lookups into
  `arena_submissions`. Those lookup nodes read about 2.94 and 1.94 million
  shared buffers, out of 7.3 and 6.4 million for each whole statement.
- **Observations on the inserts, not measured causes.** Both tables get their
  indexes before they are filled: `badge_pass_ac` has two secondary indexes
  and no primary key, and `badge_pass_accepted` has a primary key on
  `submission_id` and two secondary indexes. Each insert wrote about 2.6
  million local buffers, and each `Insert` node ends 27 to 30 seconds after the
  plan below it. The plans don't show how much of that gap is buffer writes,
  index maintenance, or anything else. Building the indexes after the insert,
  and the 8 MB `temp_buffers`, are hypotheses to measure, not findings.
- **The other population statements are small.** FLAWLESS took 8.8 seconds at
  `s5m` and 1.9 at `s1m`; no other population statement took more than 14.7
  seconds at `s5m`.
- **The sampled history reads scan every judgment.** Two pages per seed were
  explained: the first page and the page of the user with the most
  submissions. In all four plans, the statement reads the whole of
  `arena_submission_judgments` (5.0 million rows at `s5m`) with a sequential
  scan and hash-joins it to the page's submissions. At `s5m`, the first page
  (106,800 rows) took 5.1 seconds and the heaviest user's page (882,247 rows)
  9.5; at `s1m`, 0.9 and 1.9. Their sorts spill to disk under the 4 MB
  `work_mem` (23 MB and 191 MB at `s5m`). The other pages weren't explained, so
  this doesn't measure the whole page phase. If they plan the same way, the
  page phase grows with pages times table size: statement counts are bounded
  by pages, as required, but the database work per page isn't. That is a
  scaling risk of the candidate.

Neither diagnostic reproduced the slow `s5m` run: the population stage took
about 223 seconds in the `auto_explain` pass, and `build_pass_population` took
224.9 seconds in the history-read run, near the 201 seconds of run `b`. The
contention sample before the `s1m` `auto_explain` pass saw one other active
backend on its freshly generated seed, and that pass ran at its usual speed.
That is one more observation, not evidence for or against a cause.

### The FLAWLESS join

The first C6 measurement of `many_links` took 868.2 and 869.7 seconds, about
793 of them in the FLAWLESS population statement. It tested each set/problem
link for a clean solve with a correlated `EXISTS`, which ran once per link:
110,000 times on that scenario. The final candidate joins the
user's clean problems instead (`_completing` in
`arena_badge_population_lists`), and `many_links` takes 85 seconds with an equal
result. FULL_CLEAR shares the same links CTE and is
unchanged.

### Batch size

Before the FLAWLESS join, on a tied `s1m` seed,
`--override arena_badge_reconcile.USER_BATCH=500` took 119.0 seconds and
`USER_BATCH=2000` took 105.6, against about 110 seconds at the default 1,000,
all with equal results. The default stays at 1,000.
