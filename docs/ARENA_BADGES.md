# Arena badges

Arena badges are achievement markers awarded to Arena users. The `rating`
module computes them through the badge-assignment loop in `rating/loops.py`,
which runs `shared.services.arena_badge_cycle.run_badge_cycle()` once per
cycle. The rules themselves live behind
`shared.services.arena_badges.compute_badge_awards()`, which the cycle and the
single-transaction callers share.

Every badge names the submission that earned it, and the badge set is derived
rather than accumulated: each full reconciliation re-derives every badge from
live data, awards what's newly earned, and revokes what isn't earned any more.
See [Which submission earned a badge](#which-submission-earned-a-badge) and
[Badges are reconciled, not accumulated](#badges-are-reconciled-not-accumulated).

The badge enum and display metadata live in `shared/enumerations.py`. Each
awardable badge image is stored under `arena/static/img/badges/`, and each
image filename matches the badge value with a `.png` extension. The UI uses
`missing_badge.png` only as the locked or fallback image; it isn't an awardable
badge.

## Awardable badges

The following list includes every Arena badge that can be awarded by the rating
worker.

- **Hello, World!** Image filename: `helloworld.png`. Description: Solve at
  least one problem.
- **One Shot** Image filename: `oneshot.png`. Description: Solve a problem on
  the first attempt.
- **Full Clear** Image filename: `fullclear.png`. Description: Solve all
  problems in at least one problem set of a class you're an active member of.
  Solving the same problems in the public catalogue doesn't clear a set you
  weren't assigned. See [Class membership](#class-membership).
- **Bug Killer** Image filename: `bugkiller.png`. Description: Get an accepted
  submission immediately after a runtime error on the same problem.
- **Clean Code** Image filename: `cleancode.png`. Description: Have a solution
  in the top 5% for execution time and memory on a problem. See [Dynamic
  badges](#dynamic-badges).
- **Bit Scrubber** Image filename: `bitscrubber.png`. Description: Get an
  accepted submission after a time-limit or memory-limit error on the same
  problem.
- **Night Worker** Image filename: `nightworker.png`. Description: Solve a
  problem between midnight and 5:00 AM in the user's local timezone.
- **Weekend Worker** Image filename: `weekendworker.png`. Description: Solve a
  problem on Saturday or Sunday in the user's local timezone.
- **Strike 3** Image filename: `strike3.png`. Description: Solve problems on 3
  consecutive days.
- **Strike 7** Image filename: `strike7.png`. Description: Solve problems on 7
  consecutive days.
- **Strike 30** Image filename: `strike30.png`. Description: Solve problems on
  30 consecutive days.
- **Never Give Up** Image filename: `nevergiveup.png`. Description: Solve a
  problem after at least 5 wrong-answer verdicts on that problem.
- **10 Problems** Image filename: `10problems.png`. Description: Solve 10
  different problems.
- **25 Problems** Image filename: `25problems.png`. Description: Solve 25
  different problems.
- **100 Problems** Image filename: `100problems.png`. Description: Solve 100
  different problems.
- **500 Problems** Image filename: `500problems.png`. Description: Solve 500
  different problems.
- **First to Hand In** Image filename: `firsttohandin.png`. Description: Be
  the first user to solve a problem through a problem set.
- **First Solver** Image filename: `firstsolver.png`. Description: Be the first
  user to solve a problem you do not own. Eligibility is gated by problem
  ownership, not role: the problem owner is excluded, and any other user earns
  the badge regardless of role.
- **3 Languages** Image filename: `3languages.png`. Description: Solve the
  same problem in 3 different languages.
- **5 Languages** Image filename: `5languages.png`. Description: Solve the
  same problem in 5 different languages.
- **10 Languages** Image filename: `10languages.png`. Description: Solve the
  same problem in 10 different languages.
- **Loco Coder** Image filename: `lococoder.png`. Description: Get 3
  non-accepted verdicts on the same problem within 90 seconds.
- **This Is the Way** Image filename: `thisistheway.png`. Description: Solve 15
  different problems in a row without a non-accepted submission.
  When one submission has two finished judgments at the same moment, they count
  in the order of their judgment ids.
- **Rock Cracker** Image filename: `rockcracker.png`. Description: Solve a
  problem whose solve rate is below 20%. See [Dynamic
  badges](#dynamic-badges).
- **Almost Late** Image filename: `almostlate.png`. Description: Be the last
  on-time solver for a problem in a problem set after the deadline passes.
- **Trimmer** Image filename: `trimmer.png`. Description: Get an accepted
  submission immediately after a presentation error on the same problem.
- **Early Riser** Image filename: `earlyriser.png`. Description: Get an accepted submission from 05:00 (inclusive) to 07:00 (exclusive) local time.
- **Syntax Slayer** Image filename: `syntaxslayer.png`. Description: Get an accepted submission immediately after a compilation error on the same problem.
- **Marathon** Image filename: `marathon.png`. Description: Solve 5 different problems on the same local calendar day.
- **Strike 100** Image filename: `strike100.png`. Description: Solve problems on 100 consecutive days.
- **Strike 365** Image filename: `strike365.png`. Description: Solve problems on 365 consecutive days.
- **50 Problems** Image filename: `50problems.png`. Description: Solve 50 different problems.
- **250 Problems** Image filename: `250problems.png`. Description: Solve 250 different problems.
- **1000 Problems** Image filename: `1000problems.png`. Description: Solve 1000 different problems.
- **Never Surrender** Image filename: `neversurrender.png`. Description: Get an accepted submission after at least 10 wrong-answer verdicts on that problem, consecutive or not.
- **Polyglot** Image filename: `polyglot.png`. Description: Get accepted submissions in 5 different language ids, on any problems.
- **Santa's Helper** Image filename: `santashelper.png`. Description: Get an accepted submission on 25 December, any year, in local time.
- **New Year Coder** Image filename: `newyearcoder.png`. Description: Get an accepted submission on 1 January, any year, in local time.
- **Photo Finish** Image filename: `photofinish.png`. Description: Solve a problem through a problem set less than 10 minutes before its deadline.
- **Early Bird** Image filename: `earlybird.png`. Description: Solve a problem through a problem set within 24 hours of its opening.
- **Hat Trick** Image filename: `hattrick.png`. Description: Solve 3 different problems within a 24-hour window.
- **Comeback** Image filename: `comeback.png`. Description: Get an accepted submission at least 720 hours after your previous submission.
- **Flawless** Image filename: `flawless.png`. Description: Solve every problem of a problem set, with every attempt on those problems accepted.
- **Lone Wolf** Image filename: `lonewolf.png`. Description: Be the only active class member to solve a problem through a problem set.
- **Explorer** Image filename: `explorer.png`. Description: Solve problems that cover at least 5 different categories.
- **Full House** Image filename: `fullhouse.png`. Description: Solve problems that cover every non-empty category.

## Previous attempts on a problem

One Shot, Bug Killer, Trimmer, Bit Scrubber, and Never Give Up judge an
accepted submission by your earlier submissions on the same problem, in
`(created_at, id)` order. Each earlier submission counts once, with the verdict
of its single active judgment: the newest judgment that isn't superseded, with
the judgment id breaking a tie on `created_at`.

- A rejudge that produced two judgments at the same instant counts as one
  attempt, not two, so it can't add a wrong answer to Never Give Up, and a
  superseded time-limit verdict doesn't grant Bit Scrubber.
- A submission with no judgment that isn't superseded isn't an earlier attempt.
- While the current judgment is still running, the submission has no verdict,
  so an older runtime or presentation error on it doesn't grant Bug Killer or
  Trimmer.

This rule was fixed in issue #324. Before it, tied judgments made Bug Killer and
Trimmer depend on the order the database returned rows. The effort badges below
follow their own, separate history contract.

## Effort badges

The 20 badges above from Early Riser to Full House share one contract. They
are derived from each user's complete submission history by
`shared/services/arena_badge_rules_effort.py`, which loads that history once
(`arena_badge_attempts.py`, including attempts with no result) and runs the pure
rules in `arena_badge_rules_effort_low.py`, `arena_badge_rules_effort_medium.py`
and `arena_badge_rules_lists.py`. On the full reconciliation pass, Explorer,
Full House, Lone Wolf and Flawless are derived in SQL by
`arena_badge_population_lists.py` and `arena_badge_population_sets.py` under the
same contract, so nothing changes for you.

- **AC and order.** AC is the current judgment. Times use `created_at` (the
  send time), and ties break on submission id.
- **Local time.** Early Riser, Santa's Helper, New Year Coder and Marathon use
  the user's *current* timezone (`user_timezone.py`, UTC fallback), so a
  location change can grant or revoke them. Hat Trick and Comeback measure
  elapsed time (24 h and 720 h, both inclusive).
- **History, not events.** Disabled problems and languages keep counting.
  Passing time never revokes: a finished Strike, Marathon day, window or
  holiday stays earned.
- **Problem sets.** Photo Finish, Early Bird, Lone Wolf and Flawless need the
  user to be an ACTIVE member of the set's class now; empty sets award nothing.
  Photo Finish needs `deadline - 10 min < created_at < deadline` (and
  `created_at >= starts_on` when set); Early Bird needs
  `starts_on <= created_at < starts_on + 24 h` (and `<= deadline` when set).
  Flawless requires *every* attempt of the user on the set's current problems
  to be AC, through any set or the catalogue; a pending attempt blocks it.
  Lone Wolf compares only set-linked ACs of currently active members.
- **Categories.** Explorer and Full House use the current taxonomy. Full House
  covers every category with at least one problem (disabled included); with no
  non-empty category nobody earns it.
- **Anchors.** The AC that first completes the requirement. Problems badges
  order problems by their first AC `(created_at, id)`; Strike badges anchor to
  the first AC of the day the run reached the length; Flawless reuses the Full
  Clear completion selection (`completing_problem`, by `solved_at`), so both
  badges anchor on the same problem.
- **Reconciliation.** Only the full pass revokes or re-anchors (keeping
  `awarded_at`); the incremental pass grants only. Applying the new badges to
  history needs no data migration: the first full reconciliation after deploy
  derives them. Migration `202610140001` only extends the PostgreSQL enum.

## Which submission earned a badge

A badge is a claim about a piece of work. If it can't name the submission that
earned it, it isn't a badge — it's an assertion with nothing behind it. So every
badge row records that submission in `arena_user_badges.submission_id`, and you
can answer "which submission got me One Shot?" and not only "when did I get it?"
The problem is reachable from there through `arena_submissions.problem_id`, so no
separate problem column is needed.

The column is `NOT NULL`. A rule that can't derive an anchor awards nothing
rather than awarding a claim with nothing behind it. The foreign key is
`ON DELETE CASCADE`, so deleting a submission deletes the badges that named it.

### Profile visibility

Arena profile pages expose badge provenance according to the viewer's access.
Your own profile links a badge to the awarding submission. The admin user profile
uses the same submission link, because Arena administrators can already inspect
user submissions. A public profile links only to the problem and never exposes
the submission or its source code.

The one earned badge without a provenance link is a public view of a badge whose
problem is disabled. The badge otherwise renders normally. Separately from provenance, every
earned badge opens its holders modal; see [Who else holds a badge](#who-else-holds-a-badge).

Badges fall into four shapes, and each names something different:

- **Event badges** fire on one specific accepted submission: One Shot, Bug
  Killer, Bit Scrubber, Trimmer, Night Worker, Weekend Worker, Never Give Up,
  First Solver, First to Hand In, Almost Late, and Hello, World! These name the
  accepted submission that qualified. Loco Coder is the one event badge whose
  submission is *not* accepted: it names the third non-accepted verdict in the
  90-second window, which is exactly what the badge records.
- **Aggregate badges** are earned by a set of submissions crossing a threshold:
  the Strike, Problems, and Languages tiers, plus Full Clear and This Is the Way.
  These name the submission that *crossed* the threshold — the accepted
  submission that completed the streak, that reached your 25th distinct problem,
  that finished the set. That's a convention rather than a fact, because no
  single submission earned the badge on its own. Full Clear is worth calling out:
  its anchor is your first accepted submission on whichever of the set's problems
  you solved last, which is usually not the submission that prompted the rating
  worker to notice. When you've cleared more than one set, the badge names the
  set you completed earliest.
- **Clean Code names a representative.** It records a rank rather than an event,
  and qualification takes your best time and your best memory on a problem
  independently, so the two can come from different submissions. The row
  therefore names the cleanest of them: among your accepted submissions on a
  qualifying problem, the one minimizing `(wall_time, memory, created_at, id)`,
  and the same comparison across several qualifying problems. It's deterministic
  and re-derives identically every pass.
- **Rock Cracker names current evidence.** Its anchor is your first accepted
  submission on the earliest-solved problem that qualifies *now*, so when the
  problem that used to keep you eligible stops qualifying, the row moves to the
  solve that keeps you eligible today.

### When several submissions could be the anchor

More than one submission can witness the same badge, and the row names only one.
The choice is always deterministic, so a reconciliation re-derives the same
anchor every pass instead of shuffling rows:

- Event and aggregate badges take the **earliest** qualifying submission, in
  canonical `(created_at, id)` order.
- First to Hand In and Almost Late take the earliest of the pairs you won, by the
  same order.
- First Solver takes the earliest of the problems you solved first, by
  `(solved_at, problem_id)`.
- Clean Code takes the cleanest, as described above.

## Who else holds a badge

On every profile that shows earned badges — your own, someone's public profile, and the admin
user profile — clicking the image or the name of an earned badge opens a modal, without
leaving the page. Locked badges stay `???` and open nothing, and the provenance link (awarding
submission or problem) stays where it was. You don't need to hold a badge to open it.

The modal shows the badge's image, name and requirement from `ARENA_BADGE_METADATA` — the
same catalogue the profiles use, not a second copy of the rules — and up to 200 holders as
avatars, under "Some of the holders". Each avatar opens that holder's public profile. The
modal ships empty: every time it opens, `arena-badge-holders.js` fetches
`/badges/<badge>/holders.json`, and the server decides who is in it. The script renders
names with `textContent` only and drops a late response for a badge you've already closed.

- **Who appears.** Only holders whose public profile you could open: active, opted in to a
  public profile, visible in the ranking, and not age-shielded (an unknown birth date counts
  as shielded). That's `can_view_public_profile`, applied in SQL *before* the draw and the
  limit, so a hidden holder never takes a place. An Arena administrator draws from every
  holder instead, private and shielded ones included.
- **How common.** Above the avatars, the modal states which share of active accounts holds the
  badge. It counts *every* holder, hidden ones included, over active accounts, and every viewer
  sees the same figure. It's one aggregate — never a count or a list — so it publishes nothing
  about anyone. Inactive holders still count, so the figure is capped at 100%.
- **Which 200.** A uniform random draw, in random order, made again every time the modal opens and
  never cached (`Cache-Control: private, no-store`). Two opens can still coincide by chance.
  There's no holder count, no pagination and no re-roll button.
- **Names.** The modal shows no names. The name in each avatar's tooltip and alternative text
  is the one `resolve_display_identity` allows — your username unless you're an adult who chose
  to publish your full name — for administrators too.
- **Changes.** A privacy change applies from the next time the modal opens. A link already on screen
  leads to the profile route, which checks again and answers 404 if the profile is no longer
  public.

The draw is a single `ORDER BY random() LIMIT 200` over the joined rows, which PostgreSQL runs
as a bounded top-N sort. There's no index on `arena_user_badges.badge`: for a regular viewer
the planner filters `arena_users` first and probes the existing
`uq_arena_user_badges_user_badge (user_id, badge)` index per user. On the development data set
(792 badge rows) the query runs in under a millisecond. Revisit with a new `EXPLAIN ANALYZE`
before adding an index; the table is bounded by users × badges.

## Badges are reconciled, not accumulated

The badge set reflects the situation as of the last full reconciliation. Each
full pass re-derives every badge from live data and writes the difference: a
badge that's newly earned is awarded, one whose criterion no longer holds is
revoked, and one whose canonical submission moved is re-anchored in place.

Revocation has exactly three triggers:

- The criterion no longer holds under live data.
- The awarding submission was deleted, which cascades.
- A rejudge moved the awarding submission off Accepted, and no other submission
  earns the badge.

A **disabled problem revokes nothing.** No rule filters on `problem.enabled` and
none should start. Disabling is routinely temporary — pulling a problem to fix a
test case — and revoking on it would strip badges from everyone who earned one
there and hand them back on re-enable, churn caused by an administrative act the
user had no part in. The public profile already declines to *link* a disabled
problem, and that stays.

A re-anchored row keeps its `awarded_at` and its row identity, because
eligibility was never interrupted. A revoked and later re-earned badge is a new
row with a new `awarded_at`.

Each cycle groups newly inserted badges into one unread notification per
user, in the same transaction as the awards. A single conquest produces
**Badge earned**, with the name and labeled requirement. Multiple conquests
produce **Badges earned**, with the count and all names. The link opens the
owner's profile on the Badges tab. Notifications are inserted in bounded
batches, rather than one database round trip per award.

This applies to incremental and full passes, including retroactive grants
from new rules: a deploy that awards 20 historical badges to one user consumes
only one topbar notification slot. Re-earning a revoked badge notifies again,
grouped with any other conquests in that cycle. Re-anchoring, revocation, and
repeated cycles over an existing award create no notifications. Badges already
held when this behavior is deployed do not receive retrospective notifications,
even if an old notification is deleted. Notifications remain as historical
messages if a badge is revoked.

Only the **full** pass reconciles. The cheaper incremental pass is bounded by a
watermark and sees a subset of history, so it may only insert; revoking from a
partial view would delete every badge it didn't happen to look at. The deploy
that ships a rule change is itself the trigger when the worker runs with
`NOCA_RATING_COMPUTE_ON_STARTUP=true`: its startup cycle is a full
reconciliation, so new rules apply as the worker comes up rather than up to
`NOCA_RATING_BADGE_RECONCILE_INTERVAL` later.

A full pass commits one page of users at a time, each with its awards,
revocations, re-anchors, notifications and progress together. While it runs,
users on pages already committed see their new badge set, and the rest see
their old one. A pass that fails or is interrupted keeps its committed pages
and resumes after the last one, so no user is processed or notified twice. A
pass left pending when the rules change is abandoned and started again under
the new rules: its committed pages stay, and the new pass re-derives them. The
rules version is `BADGE_RULES_VERSION` in `shared/services/arena_badges.py`;
bump it in the change that alters what a rule derives. See [Committed pages
and recovery](ARCHITECTURE_RATING.md#committed-pages-and-recovery).

A pass over an unchanged database writes nothing at all — no insert, no update,
no delete. That's a requirement rather than an observation: the table is rewritten
every cycle, and an unconditional write would leave a dead tuple per badge per
cycle. The table carries per-table autovacuum tuning sized for real movement in
the badge set, applied by migration `202609100002`.

## Class membership

Full Clear, First to Hand In, and Almost Late reward work on a class's problem
sets, so they count only users whose membership in the set's class is currently
`ACTIVE`. `arena_class_memberships` is an append-only event log, and the current
status of a (class, user) pair is its row with the latest `event_date`. The rules
resolve it with `active_class_members_subquery()` from
`shared/services/arena_query_helpers.py`, the same definition the Arena class
pages use.

- **Full Clear** considers only sets of classes the user is an active member of.
  Set problems also appear in the public catalogue, and solving them there
  doesn't clear the set, whether the user belongs to no class or to a different
  one.
- **First to Hand In** and **Almost Late** rank only active members'
  submissions. Submitting through a set already requires an active membership,
  so this matters when a student is removed after submitting. The badge then
  moves to the next-ranked active member, as it does after a rejudge.

Removing a student from a class appends a `REMOVED` row; nothing is deleted, and
the student's submissions keep their `problem_set_id`. The next full pass revokes
the set badges that the student held through that class. Re-enrolling the
student restores them on the following full pass. Badges that don't depend on a
set are unaffected.

Deleting a problem set does clear `arena_submissions.problem_set_id`, which
leaves the submissions themselves in place. First to Hand In, Almost Late, and
Full Clear then have no set left to rank against, so the next full pass revokes
them.

## Dynamic badges

Every badge follows current state, but Clean Code and Rock Cracker are the two
whose criteria are explicitly a *ranking* against a moving population, so they're
worth describing on their own.

### Clean Code

Clean Code records a rank, and that rank moves as other people submit faster
solutions.

Three rules keep the badge close to the 5% it advertises:

- **A problem needs at least 20 distinct solvers to rank anyone.** Below that, a
  5% band can't hold even one user without being a large share of the
  population, and being the only person to solve an unpopular problem isn't
  evidence of an efficient solution.
- **You must place in the top 5% on both axes.** Your best accepted submission
  must be in the band by execution time *and* by memory. Either axis on its own
  is easy to hit by accident, because a small program sits near the memory floor
  whatever algorithm it uses.
- **A tie that overflows the band qualifies nobody.** Ranking includes ties, but
  never past the size of the band. When more users share the leading value than
  the band can hold, none of them qualify. This matters most for memory, where
  many solutions report the same interpreter baseline down to the kilobyte.

The rating worker re-derives the complete set of holders on each full
reconciliation pass. The cheaper incremental pass skips Clean Code entirely: it
loads only the problems touched that cycle, so it can neither rank a full solver
population nor safely revoke against a partial view.

A qualifier with no accepted submission carrying *both* measurements has no
representative to name, and so gets no badge. A submission missing one of the two
hasn't been shown to sit inside that band at all.

### Rock Cracker

Rock Cracker requires a solver to currently solve at least one problem whose
participant-only solve rate is strictly below 20%. Attempted users are distinct
submitters from raw `arena_submissions`, regardless of verdict or whether a
judgment exists. Solved users come from the current `arena_problem_solvers`
rows. Both populations exclude the problem owner through the same policy used
for problem difficulty. The rule uses the exact comparison
`solved_users * 5 < attempted_users`, so exactly 20% doesn't qualify.

An incremental badge pass evaluates the complete current populations of every
problem touched by either an accepted or non-accepted event. It may award every
current solver of a newly qualifying problem, but it never revokes against that
partial problem set. A full pass evaluates grouped attempt and solver counts for
the whole catalogue and derives the complete holder set. These queries read the
authoritative tables, not the batch-derived counters in `arena_problem_ratings`,
so rating-cycle timing doesn't affect the badge.

## First to Hand In and Almost Late follow the live ranking

Two badges record a position among solvers rather than a personal fact: First to
Hand In goes to the earliest solver of a problem through a set, Almost Late to
the last on-time one. The rating worker picks each winner from the submissions
that are Accepted *right now* — it reads each submission's most recent judgment,
not the verdict it had when the badge was awarded.

A rejudge therefore moves the badge. If the winning submission stops being
Accepted because a test case was added, a limit tightened, or a validator
corrected, the next full pass awards the badge to the solver who now holds the
position and revokes the previous holder. A pair has one holder, which is what
"first" and "last" mean.

`arena_problem_solvers` follows the same rule, and always has: solver rows follow
the verdict, so a user with no Accepted submission for a problem stops being
counted as a solver of it, and the judge reconciles the row on every Arena
judgment that finishes with a verdict or `FAILED`. That table is the input to a
measurement — problem difficulty and Rock Cracker eligibility are computed over
its rows — and the badge rules now read live data the same way.
