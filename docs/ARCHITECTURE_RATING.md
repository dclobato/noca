# NOCA Rating Module Architecture

This document describes the `rating/` module: the single-replica worker that
recomputes Arena problem difficulty, user scores, and affiliation ratings,
precomputes the statistics snapshots Arena reads, and awards gamification
badges. Before each problem-rating pass, it snapshots newly elapsed Arena
problem sets so their membership and results use the last completed rating
state. It covers what the worker owns, the badge ledger, and how difficulty is
stored, displayed, and seeded from the author's estimate. Read
[ARCHITECTURE.md](ARCHITECTURE.md) first for why these cycles run in exactly
one process.

Related references:
- [ARCHITECTURE.md](ARCHITECTURE.md) for the system overview and the boundary between modules
- [ARENA_BADGES.md](ARENA_BADGES.md) for the badge catalogue and rules
- [BADGE_RECONCILE_BENCHMARK.md](BADGE_RECONCILE_BENCHMARK.md) for measuring the full badge pass on synthetic data
- [SHARED_SERVICES.md](SHARED_SERVICES.md) for `arena_badges`, `arena_problem_stats`, and the difficulty display helpers
- [ARCHITECTURE_ARENA.md](ARCHITECTURE_ARENA.md) for the Arena surfaces that read what this worker writes

## Responsibilities

The rating module is a standalone single-replica worker. It owns Arena problem,
user, and affiliation rating recomputation cycles. The affiliation cycle also
stores the sum of ranking-visible members' precomputed solved-problem counts.
At the start of the problem cycle, `snapshot_due_problem_sets` takes the shared
`arena:derived-data` advisory lock and freezes every elapsed set that lacks
durable membership history. It records the set's deadline as the freeze time,
including per-verdict submission counts from the same read as best verdicts,
then the same transaction recomputes problem ratings. This ordering prevents a
later rating change from altering closed assignment totals.
The worker publishes scheduler metadata to Valkey so all Arena replicas can show
consistent footer and help-page timing.
It also runs an independent per-problem statistics loop (`run_problem_stats_loop`,
on its own `NOCA_RATING_STATS_INTERVAL` timer) that precomputes the JSON snapshots
read by the Arena problem statistics page
(`shared.services.arena_problem_stats`) — rebuilt in bounded per-problem batches
over a streamed submission cursor, so the worker's peak memory tracks the busiest
batch rather than the whole submission history — and a parallel per-user statistics loop
(`run_user_stats_loop`, sharing the same
`NOCA_RATING_STATS_INTERVAL` timer) that precomputes the verdict and language
distribution snapshots stored in `arena_user_statistics` and read by the Arena
public profile page. A third independent loop (`run_badge_assignment_loop`, on its
own `NOCA_RATING_BADGE_INTERVAL`
timer) awards Arena gamification badges from submission and catalogue state
(`shared.services.arena_badges`): each cycle runs a cheap incremental pass bounded by a
watermark, and periodically a full reconciliation pass re-evaluates all relevant
history so dynamic badges (CLEAN_CODE and ROCK_CRACKER) and late data stay correct.
Each cycle owns its connection and commits a full pass one page of users at a
time, so a failed or interrupted pass resumes where it stopped; see
[Committed pages and recovery](#committed-pages-and-recovery).
The effort badges (time-of-day, holiday, Strike 100/365, problem-count, adjacency,
language-diversity, Marathon, Hat Trick, Comeback, problem-set quality and
category-coverage rules) read each affected user's complete submission history,
including attempts without a result; only the full pass may revoke them. See
[ARENA_BADGES.md](ARENA_BADGES.md#effort-badges).
`NOCA_RATING_COMPUTE_ON_STARTUP` makes that startup cycle a full reconciliation
rather than an incremental pass, on the same reasoning as the rating and
statistics loops it also applies to: a restart is normally a deploy, the one
moment when the award rules themselves may have changed and the ledger has to be
re-derived rather than merely extended. Without it a deploy waits up to
`NOCA_RATING_BADGE_RECONCILE_INTERVAL` for rules it has already shipped.

## Badges

Arena gamification adds the `arena_user_badges` table to the shared schema: the
set of badges each Arena user currently holds (`ArenaBadge` enum), when each row
was awarded (`awarded_at`), and what earned it (`submission_id`). A unique
`(user_id, badge)` constraint permits at most one current row. The rating
worker's badge-assignment loop (`shared.services.arena_badges`) owns every write;
the Arena ORM exposes the ledger through `ArenaUser.badges`, and each row's
awarding submission through `ArenaUserBadge.submission`. Streak badges are backed
by the `arena_user_ratings.current_streak` / `longest_streak` / `last_ac_date` columns
the loop upserts, and the loop tracks its incremental watermark plus last full
reconciliation in the singleton `arena_badge_cycle_state` table.

The table is **derived, not accumulated**. `submission_id` is `NOT NULL` with an
`ON DELETE CASCADE` FK to `arena_submissions`, so no row can name nothing and
deleting a submission deletes the badges that named it. Every rule family returns
its complete qualifying set as a `(user, badge) -> submission` mapping, and
`shared.services.arena_badge_writer` turns that mapping into the minimum set of
statements that makes the table match it: insert what is missing, re-anchor a
surviving row whose canonical submission moved, revoke what nothing derives. Only
the full-reconcile pass may revoke or re-anchor — an incremental pass sees a
subset of history and would delete every badge it did not look at — and a pass
over an unchanged database issues no statement at all. Because it is now rewritten
rather than appended to, the table carries per-table autovacuum storage parameters
(migration `202609100002`) and an index on `submission_id` so the cascade does not
scan.

### The full reconciliation pass

A full pass derives the complete ledger, which on a large platform is too much
to hold, load or write at once. It is therefore split by user (#322), and the
rating worker commits each page as it finishes (#323; see
[Committed pages and recovery](#committed-pages-and-recovery)):

1. **Population badges in SQL.** FIRST_SOLVER, FIRST_TO_HAND_IN, ALMOST_LATE,
   CLEAN_CODE, ROCK_CRACKER, LONE_WOLF, FLAWLESS, FULL_CLEAR, EXPLORER and
   FULL_HOUSE rank or join populations larger than any user. Each is one
   `INSERT … SELECT` into the per-pass temporary table `badge_pass_population`,
   over inputs staged once per pass into temporary tables and analyzed
   (`arena_badge_population`, `arena_badge_population_sources`). Only their
   final rows ever reach Python. Staging produces seven temporary tables: six
   staged inputs and `badge_pass_population`.
2. **Pages of users.** The users with a submission or a badge are paged by id,
   1,000 at a time (`arena_badge_reconcile`), so a holder whose history is gone
   is still visited and revoked.
3. **One streamed history per page.** Each page's history is read through a
   server-side cursor (`arena_badge_history`) and fed to per-user accumulators
   (`arena_badge_user_pass`), whose state is bounded by distinct problems, days
   or languages, never by submissions. On PostgreSQL the page is read as bounded
   units (`arena_badge_read_ranges`): runs of users looked up by `user_id`, and
   each heavy user's history in staged `created_at` intervals, so no lookup
   reads a whole large history at once. The units follow the stream's order,
   so the accumulators see one continuous history per user.
4. **A scoped write per page.** The page's per-user awards and its rows of the
   population table are its users' complete desired state. Before writing,
   the page locks every anchor submission that state names (`FOR KEY SHARE`),
   so none can be deleted until the page commits. The writer then applies the
   state with `scope_user_ids` set to the page. Each user is in one page, so
   they get one writer call and at most one notification per pass; the streak
   columns are upserted per page. Both paths run this body as one function,
   `arena_badge_reconcile.reconcile_page`, so they can't diverge.

Every list a statement binds is capped by a module constant, never by the
platform's size, so no statement approaches PostgreSQL's 32,767-parameter
limit. The temporary tables live for one pass: they're dropped before it
starts and when it ends. In a single-transaction pass they're `ON COMMIT
DROP`; in the owned cycle they're `ON COMMIT PRESERVE ROWS`, so they survive
every page commit, and the cycle drops them before it unlocks. The
incremental pass is not batched: it keeps the per-family loaders over its
watermark batch, and the list rules feed the same accumulators. The measured
cost of the full pass by platform size is in
[BADGE_RECONCILE_BENCHMARK.md](BADGE_RECONCILE_BENCHMARK.md).

### Committed pages and recovery

A full pass at a few million submissions takes minutes, and holding it in one
transaction would keep a snapshot open for all of it and lose all of it to one
failure. The loop therefore calls `shared.services.arena_badge_cycle.run_badge_cycle`
(#323), which owns its connection and its transactions and never asks the
loop to commit.

**Transactions.** The cycle takes one connection from the pool and pins it for
the whole cycle. It takes a session-level advisory lock, then runs each step
in its own transaction on that connection, with its isolation level set while
no transaction is open:

1. **Claim** (`READ COMMITTED`): lock the `arena_badge_cycle_state` row and
   decide what this cycle does.
2. **Staging** (`REPEATABLE READ`): build the seven temporary tables from one
   snapshot, at the pass's logical instant `pass_now`.
3. **One transaction per page** (`REPEATABLE READ`): read and write the next
   `USER_BATCH` users after the cursor, then advance the cursor and the
   pass's counts in the same commit. A page's effects and its progress
   commit together or not at all, so a page is never applied twice and its
   notifications can't repeat.
4. **Completion** (`READ COMMITTED`): set the schedule and the watermark, and
   clear the pass.

Every step joins its session to the connection's transaction
(`join_transaction_mode="rollback_only"`), so the existing service functions
keep taking a session and none of them commits. An incremental pass is one
`READ COMMITTED` transaction. The single-transaction API,
`compute_badge_awards(session, ...)`, is unchanged for callers that want one
atomic pass, such as tests and the benchmark's cost reference.

**Durable progress.** A pending pass lives in nullable `pass_*` columns of
the singleton `arena_badge_cycle_state` row (migration `202610230001`): its
identity, `pass_now`, start time, rules version, cursor, committed pages,
running counts and attempts. The cursor is the last committed user id, and
it's the only progress record; staging is never durable. The claim decides:

- A pending pass with the current `BADGE_RULES_VERSION` is resumed, even on a
  forced startup. It restages with its own `pass_now` and continues after its
  cursor.
- A pending pass with another version is abandoned and a new one starts. Its
  committed pages stay, since each was a complete result for its users.
- Otherwise a full pass starts when one is forced or due, and an incremental
  runs when it isn't.

`BADGE_RULES_VERSION` in `arena_badges.py` is a compatibility contract kept by
code review; no tool enforces it. Bump it whenever a derivation rule, a
threshold, a time zone, an anchor selection, the population SQL, the staged
tables or the page order changes.

**Schedule and watermark.** Completion sets `last_reconciled_at` to `pass_now`,
so the next full pass is due counted from the instant the pass covered, and a
long or resumed pass makes it due sooner, never later. The watermark becomes
`max(prior, pass_started_at)`. It is monotonic: a prior watermark that is
already later is kept. Otherwise it is the pass's start, and never later, so
every judgment that finishes during the pass is scanned again by the next
incremental. That relies on the incremental's existing assumption that a
judgment becomes visible within `lookback_seconds` of its `finished_at`. A
commit delayed beyond that is missed by the incremental, as before, and the
next full pass picks it up. While a pass is pending, the cycle resumes it
instead of running an incremental. A single-transaction full pass sets
`max(prior, now)` and clears any pending pass, since its result is complete;
a single-transaction incremental leaves the watermark alone while a pass is
pending.

**Exclusion.** The cycle's advisory lock (`pg_try_advisory_lock` on
`hashtextextended('noca.arena_badge_cycle', 0)`) is held at session level
across every commit, which the row lock alone can't do. A cycle that can't
take it is skipped and logged. The single-transaction path takes the same key
with `pg_advisory_xact_lock`, so it waits for a running cycle. The deployment
stays at one rating replica: the lock guards against overlap, not for
several replicas.

**Recovery inside a cycle.** A page that hits a serialization failure,
deadlock or foreign-key violation is rolled back and retried with a new
snapshot, up to `PAGE_ATTEMPTS` (3) attempts. A page whose staged population
names an anchor submission that's gone is rolled back with nothing written,
and the pass restages and redoes it, up to `RESTAGES` (2) times, so a user is
never published without the alternative evidence another submission
provides. When either bound runs out, the cycle fails with its committed
pages and cursor kept, and the next cycle resumes: retry exhaustion re-raises
the last attempt's database error, and restage exhaustion raises
`BadgeCycleError`.

**Cleanup.** On the way out, whether the cycle returned, raised or was
cancelled, the release rolls back any open transaction, drops the temporary
tables in a committed transaction, unlocks, and returns the connection to the
pool. Each step has a `RELEASE_STEP_TIMEOUT` (10 s). The connection is
discarded instead of pooled, which closes the backend and with it the lock
and the tables, when any step fails or times out, when the unlock finds no
lock, when the lock's acquisition didn't finish, or when a cancellation
arrives during the release. The release runs in one task, awaited through a
shield, so a second cancellation can stop the tidying but never the discard.

**Read model.** The population badges come from the staging snapshot. Each
page reads its users' history in its own snapshot, and a heavy user's
several interval reads share it. A resume or a restage stages again, so the
remaining pages see newer data; a ranking that changed between attempts can
leave a stale result on a page already committed. A rejudge or a membership
change after staging gives that attempt a stale population result; the
window badges (PHOTO_FINISH and EARLY_BIRD) join the staged memberships with
the page's live set windows. In each case the next full pass corrects it.
Users are paged by id, so a user created during the pass is visited only if
their id lies beyond the cursor; otherwise the incremental and the next full
pass cover them.

**Measured duration.** On the benchmark host at five million submissions, a
full pass takes about as long as the single transaction did, about 630
seconds, but no transaction lasts that long. Staging is the longest: 218.5 and
225.8 seconds in the two measured runs, holding its `REPEATABLE READ` snapshot
throughout. This is the design's accepted residual limit, and a restage costs
about as much again. The page transactions had a median of about 10 seconds
and a maximum of about 65. See [Delivery 3
results](BADGE_RECONCILE_BENCHMARK.md#delivery-3-results).

The badge writer groups actually inserted awards into one `BADGE_AWARDED`
notification per user per cycle. Award inserts and the shared notification
service's inserts use bounded batches; their transaction commits or rolls
back together. A summary uses the lexicographically smallest inserted award
row id as `source_ref` and lists the badge keys in `context.badges`. This
includes retroactive grants and re-earned badges, whose fresh row ids identify
distinct events. Existing awards, re-anchors, revocations, and inserts skipped
by a uniqueness conflict are silent. The Arena displays these messages through
its existing notification UI, linked to the owner's Badges tab; the rating
worker imports no Arena routes or models.

See [Which submission earned a badge](ARENA_BADGES.md#which-submission-earned-a-badge)
for what each rule names and how a badge with several possible witnesses picks
one, and [Badges are reconciled, not
accumulated](ARENA_BADGES.md#badges-are-reconciled-not-accumulated) for the
revocation triggers. Badge families cover per-submission recovery, solve streaks,
distinct solved-problem counts, distinct-language counts per problem, first-solver
and problem-set hand-in positions, latest on-time problem-set solves after
deadlines, non-AC bursts, unbroken distinct-AC runs, and dynamic low-solve-rate
problem solves.

ROCK_CRACKER derives its solve rate directly from authoritative data rather than
`arena_problem_ratings`: distinct raw submitters are attempted users, current
`arena_problem_solvers` rows are solved users, and both exclude the problem
owner. Incremental cycles evaluate complete populations for problems named by
either their AC or non-AC event batches and only award. Full cycles aggregate
the whole catalogue and derive the complete qualifying set, so users outside it
are revoked. A surviving row keeps its identity and `awarded_at` but is
re-anchored to the earliest-solved problem that qualifies now, since the anchor
is current evidence rather than a record of the original award; a revoked badge
that is earned again receives a fresh row and timestamp.

## Problem difficulty

Difficulty is computed over the users who **currently** hold an Accepted
submission. `rate_all_problems()` starts each problem by rewriting
`arena_problem_ratings.solved_users` and `total_tries_before_solve` from
`arena_problem_solvers` (`_recompute_stats_for_problem`), and the judge keeps
that table in step with the live verdicts on every Arena judgment that finishes
with a verdict or `FAILED`, so a
rejudge that withdraws an AC removes the solver and the next cycle recomputes
difficulty without them. Those two counters are therefore a batch-derived cache
of the solver rows rather than an independently maintained tally, and the judge
writes neither of them: an absent solver row does not mean a first solve, since
a withdrawn AC deletes the row and leaves the counters alone, so a later AC for
the same pair would credit the user twice. Between cycles the two counters
therefore lag the solver rows. The public Arena catalogue and collection lists
read the same cached `solved_users` for **User Solves**, its `solvers_*` sort,
and the AC-rate numerator. Previous/Next navigation uses that cached count too,
so list order and neighbours share a snapshot. This deliberately accepts the
same cycle delay as difficulty and AC rate instead of aggregating the solver
table on each request. `NOCA_RATING_INTERVAL` defaults to 86400 seconds (daily);
a delayed or stopped worker can leave the snapshot older than that interval.
The judge continues to write neither counter for the rejudge reason above.

A missing rating row sorts as zero. Missing rows and cached zero counts render
as a dash in **User Solves**, even if a live solve already exists; a positive
cached count is shown regardless of the difficulty display threshold. A missing
rating row has no AC rate, and a zero-attempt rating row has a 0% AC rate.
The viewer's **Solved?** marker still reads their current solver row, so it
changes immediately. The displayed difficulty remains written solely by the
rating cycle.

The same rewrite also stores `favorite_users`: every row of
`arena_problem_favorites` for the problem, the owner's included, because a
favorite is not difficulty evidence. The public catalogue, collection lists,
their `favorites_*` sorts and Previous/Next navigation, and `/admin/problems`
read this cached count, so favorites share the solver snapshot and its delay.
Nothing else writes the column: `toggle_favorite()` changes only the favorites
table, so marking or unmarking a problem lights or clears the viewer's own heart
at once while the count waits for the next cycle. A missing rating row reads as
zero. The column is written in the same UPDATE as the solver stats, so it adds
no writes to `arena_problem_ratings`, which keeps default autovacuum settings.


The rating worker's problem-difficulty cycle (`rate_all_problems()`) ends by
snapshotting a 20-bin histogram of the catalogue's current difficulty
distribution into the singleton `arena_rating_cycle_state` table, read by the
Arena `/help/rating` page to render a current-distribution chart without an
aggregate query at request time. A difficulty is stored for every problem, but
it is **displayed** — and counted in that histogram — only once the problem has
at least `MIN_ATTEMPTS_FOR_DISPLAY` (5) unique attempters
(`shared/services/arena_difficulty_display.py`). Below that the Bayesian prior
pins the value to the centre of the scale, so a bare `5.0` would mean both
"medium" and "unknown"; every Arena surface instead renders the shared
`DifficultyDisplay` value, which shows a dash labelled "Not enough data yet",
and the histogram records how many problems it left out. The gate keys on the
attempter count alone: an author's estimate is a prior, not evidence.

That estimate is `arena_problems.expected_difficulty` (nullable integer on the
internal 1–100 scale, entered in the editor as one of five worded anchors —
Introductory 15, Easy 30, Standard 50, Challenging 70, Hard 85 — and carried by
the problem package as an additive optional key). The rating worker uses it as
the **mean** of the Bayesian solve-rate prior, inverted through the display
pipeline so a never-attempted problem rates exactly at its declaration; the
prior's weight is unchanged, so evidence overrides the estimate at the same
rate it overrides the flat 0.5 prior, and above the display threshold only the
measured value is ever shown. Below it, a problem with an estimate renders as
`7.0?` whose accessible label names it an estimate, so a reader can always tell
"we measured this" from "the author thinks this". Low-churn reference data on
the server-wide autovacuum defaults.

The anchors are the editor's *vocabulary*, not the column's constraint: an
imported package may carry any value in `[1, 100]`. Such a value gets an
"Imported value" option of its own in the editor's select, and the save parser
accepts exactly the value already stored alongside the anchors. Without both
halves the browser would fall back to the first option — "No estimate" — and a
Save of an unrelated field would silently discard the author's estimate.
