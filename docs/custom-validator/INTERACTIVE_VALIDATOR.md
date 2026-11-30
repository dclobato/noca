# Custom interactive validators

A custom validator turns a problem into an **interactive** problem: instead of comparing the
contestant's output against a fixed expected-output file, NOCA runs a program you supply — the
validator — and lets the two processes talk to each other. The validator decides the verdict
and reports it through its **process exit code**.

The validator is **parametrized by test-case input**: the judge replays the conversation once
per test case, feeding that case's input to the validator's stdin before the two sides start
talking. One validator source therefore plays many rounds — one per case — the same way a
Kattis interactive problem does.

Both problem domains support this: Contest problems (web module) and Arena problems.

Related references:

- [Default token validator](TOKEN_VALIDATOR.md) — the built-in comparison used
  by standard, non-interactive problems
- [Submission data flow](../DATA_FLOW_FROM_SUBMISSION_TO_VERDICT.md) — where
  the interactive branch sits in the submission lifecycle
- [Autojudge infrastructure](../../autojudge/docs/AUTOJUDGE_INFRA.md) — worker
  isolation and the queue protocol
- [Configuration](../CONFIG.md) —
  `NOCA_JUDGE_CUSTOM_VALIDATOR_WATCHDOG_SECONDS` and the container limits
- [Output checker validator](OUTPUT_CHECKER_VALIDATOR.md) — the contract for
  the separate, non-interactive custom validation strategy

## 1. How judging works

For each submission to a validator problem, the Autojudge:

1. Loads the problem's **active** validator revision and compiles it. The validator is
   recompiled for every submission; binaries are never cached.
2. Compiles the contestant's source. (A contestant compile failure is still a normal `CE`.)
3. Acquires **two** fresh, network-disabled run containers — one for the contestant, one for
   the validator — and copies both compiled artifacts in. The same pair judges the whole
   submission.
4. Then, **for each test case in ordinal order**:
   1. Starts a fresh process on each side and wires them together: contestant stdout →
      validator stdin, validator stdout → contestant stdin. EOF (half-close) propagates in
      both directions.
   2. Writes the **test case's input** to the validator's stdin, ahead of anything the
      contestant says. The validator reads it to learn which round it must play (the secret
      number, the hidden graph, the query budget — whatever the problem needs).
   3. Runs the conversation to completion and turns the validator's exit code into that
      case's verdict.
   4. If the case is `AC`, moves on to the next case. **Otherwise the iteration stops** and
      that case's verdict is the submission's verdict.
5. Releases both containers. A submission whose every case ended `AC` is `AC`.

So the first case that does not pass decides the submission, exactly as a non-interactive
problem's first failing case does.

Container lifecycle and reuse follow strict isolation rules: a judgment acquires
one contestant container and one validator container and copies each compiled
artifact once; the pair is reused for the next case only after a clean `AC`
exit; any crash or unclean exit discards both containers before the single
retry; and both containers are destroyed when the judgment ends, never returned
to the warm pool or shared across judgments.

Interactive judging **never reads expected-output files** — only inputs. The rest of the
protocol is generated live by the validator. Consequences:

- Every problem needs **at least one test case**, interactive or not: the validator has
  nothing to play without one. The UIs refuse to create a problem, enable it, or accept a
  submission to it otherwise.
- A validator problem's test cases hold **input and optional explanation only** — no
  expected output and no sample flag. The editors hide the expected-output field, and the
  packages, ZIPs, and downloads for such a problem carry `.in` files only.
- Every test case is **secret**. Interactive problems publish separate sample
  interactions instead of test-case inputs or expected outputs.
- No submission `test_results` rows are produced. The per-attempt record is an
  interactive-attempt row instead (see [Diagnostics](#8-diagnostics)).

## 2. Setting a validator on a problem

The validator is a single **UTF-8 source file** in any globally active
Autojudge language, not necessarily a language enabled for the contest. NOCA
compiles it with that language's normal compile command.

The source must be non-empty and non-blank, and its encoded upload must not
exceed 256 KiB. Multi-file bundles, prebuilt binaries, archives, and
problem-defined build commands are not supported. NOCA uses the selected
language's registered source filename, compile image, compile command, compile
timeout, artifact rules, run image, and run command. The registered run command
is the validator entry point; the problem cannot override it.

NOCA does not supply or inject a validator helper library. A validator must be
a standalone program that uses its language's normal runtime facilities and
this protocol. The reference implementations later in this guide are examples,
not runtime dependencies.

The validation strategy is selected when the problem is created and is
immutable afterward:

| Strategy | Package `validator_type` | How a case is judged |
| --- | --- | --- |
| `STANDARD` | `standard` | NOCA compares the output with the expected output through its built-in comparator. |
| `OUTPUT_CHECKER` | `checker` | The contestant runs normally, then the problem's checker receives the completed output and decides the verdict. |
| `INTERACTIVE` | `interactive` | The contestant and the validator run concurrently, connected through their standard streams. |

An interactive problem cannot become a standard or checker problem; changing
strategy requires creating a new problem from scratch. Web and Arena
**enforce** this: the strategy is stored in `problems.validator_type` /
`arena_problems.validator_type`, creation and import state it explicitly, and
both the update services and a `before_flush` ORM guard refuse to change it
(see [SHARED_SERVICES.md](../SHARED_SERVICES.md), `validator_type_guard.py`).
The enforcement covers every supported workflow but not direct SQL. Packages
always create a new problem; no flow applies a package to an existing one (the
rule that such a flow must refuse a different `validator_type` is tracked in
#386 and recorded in "Imports always create a new problem" in
[PROBLEM_PACKAGE_FORMAT.md](../PROBLEM_PACKAGE_FORMAT.md)).

Removing validator source leaves the problem interactive but unable to accept
submissions until another validator candidate becomes active — and because the
stored strategy, not the presence of source, is what makes a problem interactive,
such a problem still presents itself as interactive everywhere and may upload a
replacement candidate. Uploading a validator to a problem that is *not* stored as
interactive is refused.

NOCA stores the language, UTF-8 source, and revision metadata, but never retains
a compiled validator artifact. Candidate validation discards its artifact. The
active source is compiled once for every submission or solution-test judgment,
and that judgment-local artifact may be reused across its test cases. No
artifact is cached across judgments or revisions.

**Creating and managing an interactive validator:** the Web and Arena problem
choosers offer the **Interactive** card next to **Standard** and **Output
checker**. A new interactive problem starts without a validator and opens on
its validator page in the **Judgment data** editor (in Contest,
`/c/{slug}/admin/problems/{id}/judgment/validator`; in Arena,
`/admin/problems/{id}/judgment/validator`), where you pick a language, upload
the UTF-8 source, and submit.

In both cases the upload only stages a **candidate**. The application commits it, then queues
a compile-validation job on the Autojudge profiling-priority queue; the page polls for the
result:

- **Compiles** → the candidate is promoted to the active `VALID` revision. The problem can now
  be enabled and accept submissions.
- **Compiler rejection or compilation-limit violation** → the candidate is kept
  as `INVALID`, with bounded diagnostics shown on the page. An older active
  revision, if any, keeps working.
- **Infrastructure failure** → the candidate remains `PENDING` while queue
  recovery retries validation. The previous active revision, if any, keeps
  working.

Here, **validated** means compilation or syntax checking only. Candidate
validation never starts the validator, uses no problem test case or sample
interaction, and accepts no author-provided valid or invalid protocol vectors.
It therefore cannot prove that the compiled validator follows the runtime
protocol; runtime crashes and other protocol outcomes follow
[Failure handling and retries](#7-failure-handling-and-retries) when an actual
judgment runs.

Candidate compilation uses a disposable network-disabled compile container,
the selected language's registered compile timeout, a 512 MB container memory
limit, and a 128-PID container limit. Retained compiler diagnostics are capped
at 8,192 characters by the shared compiler. There is no interactive watchdog
or protocol-stream limit during candidate validation because the validator is
not run.

Promotion is token-fenced and transactional. The candidate is committed before
its job is enqueued. The worker compiles it only while the candidate token still
matches and its state is `PENDING`; a stale or superseded result is a no-op.
Successful promotion updates the active language, source, state, and validation
timestamp and clears the candidate fields in one commit. A compiler rejection
or compilation-limit violation changes only the matching candidate to `INVALID`
and preserves any active revision.

Docker startup or communication errors, missing judge images, worker crashes,
queue failures, database or storage failures, and artifact-transfer failures are
infrastructure failures. They must not be reported as compiler rejections. The
worker must leave the matching candidate `PENDING`, preserve the active
revision, and let the existing queue recovery and reaper workflow retry the same
candidate token. If retry recovery is exhausted, NOCA marks the candidate
`INVALID` with a bounded diagnostic that states validation could not complete
after repeated internal failures. Detailed infrastructure diagnostics remain in
operator logs. An administrator can then retry validation or upload the
candidate again without first removing the active revision.

If staging cannot commit the candidate, the request fails and no candidate is
published. If enqueueing fails after the commit, the committed candidate stays
`PENDING` for reconciliation; an HTTP error alone is not the asynchronous
recovery mechanism. If a promotion transaction rolls back, neither the active
revision nor candidate state changes, and queue recovery may retry the job.

When a problem has no active `VALID` validator, submissions to it are refused,
and an Arena problem cannot be enabled. A pending or invalid replacement does
not block judging with the previous active `VALID` revision.

**Replacing a validator:** upload the new source as a candidate without removing
the active revision. Both domains continue judging with the previous active
`VALID` revision while the replacement is `PENDING` or `INVALID`. A successful
candidate promotion atomically replaces the active revision. **Removing** a
validator clears both the active and candidate revisions; any in-flight
validation job for the removed candidate is discarded harmlessly because its
token no longer matches. Removal does not convert the problem to another
validation strategy.

Removing a validator also leaves the problem's [sample interactions](#3-test-cases-and-sample-interactions)
with nothing to illustrate, so the removal is confirmed through a modal that makes you choose:
**keep** them (they are hidden, and resurface if you add a validator again) or **delete** them
permanently. The endpoints require that choice as an exact `keep_interactions=true|false`; there
is no default.

**Downloading:** the problem edit page offers the current active validator
source. The Web Contest submission review page also offers that current source
to authorized staff and labels it as current. Arena submission detail pages do
not display a validator source or version. NOCA does not retain the validator
revision that originally judged a completed submission, and no submission page
can reconstruct it. Replacing or removing the active validator may therefore
change or remove the source available from a historical Web submission page.

Changing a validator does not change completed judgment records automatically.
An administrator who wants existing submissions evaluated with the replacement
must explicitly requeue those submissions; the new judgments use the active
validator at dispatch time. Persistently pinning each judgment to its validator
revision may be added in a future release.

**Profiling and Auto-Limit:** interactive problems support neither profiling nor
Auto-Limit. Their limits must be configured explicitly. Candidate compilation
still uses the profiling-priority queue; that queue placement does not make the
problem eligible for profiling.

**Problem packages and backups:** an export of an interactive problem declares
`"validator_type": "interactive"` and `custom_validator: {language_id, source_file}`
in `problem.json`, carries `validator/validator<ext>` (for example,
`validator/validator.py`, named for the validator's language), ships its test
cases as `in/0001.in` files with **no** `out/` members — there is no expected
output to export — and ships its sample interactions as
`interaction/0001.interaction` / `interaction/0001.explain`. Importing such a
package stages the validator as a fresh `PENDING` candidate (compiled and
validated on import, exactly like an upload), imports the inputs as secret
cases, and imports the interactions. Legacy version 1 packages map to
`interactive` when they declare `custom_validator` (and to `standard`
otherwise); versions 2 through 6 require explicit `validator_type` alignment.
Until the release increments the shared `FORMAT_VERSION` from 5 to 6,
interactive problems continue to export at `FORMAT_VERSION` while version 6 is
accepted on import. A package with **no** validator has its `interaction/`
folder dropped; a validator package with no interactions imports fine but warns
you that the problem shows no examples. Public exports never include validator
source, but they *do* include the sample interactions — those are the public
examples. `scripts/build_pkg.py` builds interactive packages from a problem
directory; see [BUILD_PKG.readme.md](../../scripts/BUILD_PKG.readme.md) and
[problem package format](../PROBLEM_PACKAGE_FORMAT.md).

Contest backups carry the active validator source, test-case inputs, sample
interactions, and Contest submission interactive attempts; restoring drops any
staged candidate. See [CONTEST_BACKUP_FORMAT.md](../CONTEST_BACKUP_FORMAT.md).

## 3. Test cases and sample interactions

An interactive problem's test cases work differently from a plain problem's, and its public
examples are a different thing entirely.

### Test cases: input only, and always secret

Each case carries **input and an optional explanation, no expected output**. The input is written
to the validator's stdin before the conversation starts, so it *parametrizes* one round rather
than declaring an answer; the validator decides the verdict.

Every case is **secret**. A bare input reveals a secret without showing the
contestant what to do with it, so there is nothing worth publishing. Every
problem whose immutable strategy is `interactive` must therefore satisfy this
rule, even while it has no active validator source:

> **zero public test cases, and at least one secret one.**

The application keeps it that way from several directions: selecting the
interactive strategy during creation makes every case secret, the sample/secret
toggle is refused for interactive problems, and new cases are forced secret.
Removing the last secret case is not refused: in Arena, the edit that does it
disables an enabled problem in the same transaction
(`arena/services/problem_auto_disable.py`), and both modules refuse submissions
to a problem without one.

The "at least one secret case" half is a **gate**, not a write barrier. Arena's create form
legitimately stages a validator on a brand-new *disabled* problem that has no cases yet, so an
incomplete draft is allowed to exist. It is only forced to be complete where it would become
visible or judgeable: the Arena enable gate, and the submission preflight in both modules.

### Test-case changes and rejudging

In Arena, adding, removing, reordering, or replacing an interactive test-case input does
not alter completed judgments, invalidate the active validator, disable the
problem, or automatically requeue submissions. An administrator or problem
owner who wants all existing submissions evaluated against the changed cases
must explicitly request a full rejudgment for that problem. The rejudgment uses
the active validator and test-case data available at its dispatch time.

The one exception to "does not disable" is a change that leaves an enabled Arena
problem unable to judge -- here, removing its last secret case: the problem is
disabled in the same transaction, as the enable gate requires. A change that
leaves it judgeable never disables it.

Implementation (#14): in Arena, the judgment-data pages of a problem with
submissions say that a rejudge is needed and offer the password-confirmed
**Rejudge all** (`arena_admin_problem_rejudge_all`). It applies a per-problem
cooldown, writes an audit row, supersedes the judgment of every settled
submission, and queues a fresh one, skipping submissions still being judged
(checked after the submission rows are locked, so a bulk request waiting on an
individual rejudge skips the judgment queued by that rejudge). An interactive
judgment's history is its `arena_submission_interactive_attempts` rows, which
store the judgment-time `test_case_ordinal` and no case reference, so editing
cases never changes them. In Contest, the chief judge, administrators and UberAdmins can correct judging
data after the start. A confirmed correction rejudges the whole problem,
including in-flight submissions. A replacement validator compiles as a
candidate before it can be published with that confirmation. The shared rules,
including how completed results keep their history, are in
[Output checker](OUTPUT_CHECKER_VALIDATOR.md#reference-data-changes-and-rejudging).

A queued judgment that has not been dispatched uses the latest published case
set when it is dispatched. At dispatch, Autojudge loads one coherent, ordered,
job-local copy of every test-case input (`load_test_case_snapshot`, see
[ARCHITECTURE_AUTOJUDGE.md](../ARCHITECTURE_AUTOJUDGE.md#job-local-test-case-snapshot)).
The snapshot is read under `FOR KEY SHARE` on the problem row and refuses a
problem whose edit journal is unresolved. A running judgment continues to use
that copy, so a concurrent edit cannot make one judgment mix old and new test
cases. The copy is ephemeral and is destroyed when the job ends; completed
judgments do not retain an immutable test-case revision or complete input
snapshot.

### Sample interactions: the public examples

What contestants see instead of sample cases are up to **five sample interactions** — worked
transcripts of the conversation a correct program has with the validator. They are authored
on their own page of the problem's **Judgment data** editor, one message per line, using the
exact two-character prefixes `> ` (a line the validator sends) and `< ` (a line the contestant's
program sends back):

```
> 3
< 5
> !8
```

The parser is strict: every line must carry one of those prefixes **including the space**. Bare
`>` / `<`, leading whitespace, and blank lines are rejected, naming the line to fix. An empty
protocol line is written as `> ` with nothing after it. Each interaction may carry an optional
Markdown explanation, shown below the conversation.

The transcript is stored in the same JSON shape the judge records for a real interactive attempt,
so the problem page renders your authored examples with exactly the UI the submission page uses
for the conversation that actually happened.

Sample interactions are managed with the same UX as test cases, on their own page of the
problem's **Judgment data** editor: deleting and reordering apply immediately, and only the
transcripts you type inline wait for that page's **Save new interactions**.

The five-interaction cap is simply the row count. If you are already at five, delete one first
and its slot is free at once — the deletion has already been applied when the page comes back.
An addition that would not fit is refused before it changes anything.

## 4. Writing a validator

Every validator, in every language, follows the same skeleton. Read [The algorithm](#the-algorithm)
for the steps, then the rest of this section for the rules behind them.

### The algorithm

A validator plays one round, from the top, on a fresh process. Do these seven things in order:

1. **Name your exit codes.** They are the whole verdict vocabulary, so give them names rather
   than scattering `exit(1)` through the file: `AC = 0`, `WA = 1`, `TLE = 2`, `RE = 3`, `PE = 4`.
   Write one `finish(code, message)` helper that optionally prints `message` to stderr and then
   exits with `code`; every decision below is one call to it.
2. **Read the test case from stdin.** This is the round's secret data — the number to guess, the
   hidden graph, the query budget. Read *exactly* as many bytes as the case holds and not one
   more, because the contestant's first message is already queued behind it on the same stream.
3. **Read limits from the environment when needed.** `PROBLEM_TIME_LIMIT`,
   `USER_LANGUAGE`, and the other core values listed in
   [Limit metadata available to the validator](#limit-metadata-available-to-the-validator)
   are guaranteed by the runtime contract. They let you scale a query budget to
   the submitted language instead of hard-coding one. A validator may still use
   defensive fallbacks so it can run in a local development environment that
   does not reproduce NOCA's complete contract.
4. **Open the conversation.** Print whatever the protocol says the contestant hears first — the
   upper bound, the board size, the number of queries it gets — and **flush**.
5. **Loop over the contestant's messages.** For each line it sends:
   1. **Check for the final answer first** (say, a line starting with `!`). Parse it; a malformed
      answer is `RE`. A correct one is `AC`, a wrong one is `WA` — and either way, this round is
      over, so exit here.
   2. **Charge the query against the budget.** If the contestant has now exceeded the number of
      queries the case allows, exit `TLE`. The judge does not do this for you (see
      [Which limits are enforced, and by whom](#6-which-limits-are-enforced-and-by-whom)).
   3. **Parse the query.** Garbage the protocol does not permit is `RE` (or `PE`, if it is merely
      malformed rather than nonsensical).
   4. **Answer it, and flush.**
6. **Handle end of input.** If the contestant crashes or closes its output, your read hits EOF.
   Exit with a verdict code — do not fall off the end of the loop or let an EOF exception escape.
7. **Never exit any other way.** Every path out of the program is a `finish(...)` call.

In pseudocode:

```text
AC, WA, TLE, RE, PE = 0, 1, 2, 3, 4

max_value, max_tries, secret = read three lines of case input
limits = read guaranteed environment values when needed

print(max_value); flush                  # open the conversation

for iteration, line in contestant messages:   # ends at EOF
    if line starts with "!":
        answer = parse(line[1:]) or finish(RE, "Invalid data")
        finish(AC) if answer == secret else finish(WA, f"!{secret}")

    if iteration > max_tries:
        finish(TLE, "Exceeded number of allowed iterations")

    guess = parse(line) or finish(RE, "Invalid data")
    print("<" if secret < guess else ">="); flush

finish(RE, "Unexpected flow")             # the contestant stopped talking
```

### Reference implementations

`sample_question/custom_validator/` holds this exact validator — the guess-the-number game above —
written out in **every language the judge supports**, as `sample-validator.<ext>`. They are line-
for-line equivalents: same exit codes, same environment dump to stderr, same protocol. Start from
the one in your language rather than from a blank file.

The same directory holds `main.<ext>`, the *contestant* side of the same game, which is what you
want when you are testing a validator you just wrote.

<!-- prettier-ignore -->
> [!WARNING]
> A sentinel loop over your language's line-reading function is a classic way to get this wrong.
> Python's `input()`, for one, signals end of input by **raising `EOFError`**, never by returning
> `None` — so `iter(lambda: input().strip(), None)` never ends, and the `EOFError` escapes as exit
> code 1, which the judge reads as a contestant `WA`. Test for end of input explicitly, and make
> that path exit with the code you meant.

### The rules behind it

The validator is an ordinary program, run once per test case. It:

- **first reads the test case's input from stdin** — this is what makes each round different,
- then reads the contestant's messages from that same **stdin**,
- writes its messages to the contestant on **stdout**,
- may write anything it likes to **stderr** — this is never shown to the contestant, only
  retained as a diagnostic for staff,
- ends by **exiting with the code that expresses the verdict** (next section).

Three practical rules:

- **Make the case input self-delimiting, and consume exactly it.** The case's bytes and the
  contestant's first message arrive on the *same* stream, back to back. Your validator must
  know where the input ends — read a fixed number of lines, or lead with a count — and stop
  there. Read one line too many and you will swallow the contestant's opening move; read one
  too few and you will mistake leftover input for it.
- **Flush after every message.** Both programs are blocked on each other's output. A validator
  that leaves its prompt sitting in a buffered stdout will deadlock against a contestant
  waiting to read it, and the attempt will die on the watchdog. Use `flush=True` (Python),
  `fflush(stdout)` / `endl` (C/C++), `System.out.flush()` (Java), etc.
- **Handle a contestant that stops talking.** If the contestant crashes or closes its output,
  the validator's stdin reaches EOF. Exit cleanly with a verdict code (typically `1` / WA)
  rather than crashing — a validator crash is treated as a judge failure, not a contestant
  mistake.

Example (Python, a binary-guessing game). The test case supplies the secret and the query
budget, so `001.in` might hold `42 50` and a harder `002.in` might hold `999999 20`:

```python
import sys

# The test case comes first, on one line: the secret and the query budget.
secret, budget = (int(value) for value in sys.stdin.readline().split())

for _ in range(budget):
    line = sys.stdin.readline()        # now the contestant is talking
    if not line:                       # contestant went away
        sys.exit(1)                    # WA
    guess = int(line)
    if guess == secret:
        sys.exit(0)                    # AC
    print("<" if guess > secret else ">", flush=True)
sys.exit(2)                            # too many queries -> TLE
```

Each case runs this program from the top on a fresh process, so there is no state to reset
between rounds. The judge stops at the first case that does not exit `0`.

## 5. Exit codes and verdicts

The validator exits once **per test case**, and that exit is that case's verdict. A **clean
exit** (it terminated normally, not by a signal) maps as follows:

| Validator exit code | Verdict | Meaning |
| --- | --- | --- |
| `0` | `AC` | Accepted |
| `1` | `WA` | Wrong Answer |
| `2` | `TLE` | Time Limit Exceeded — see the note below |
| `4` | `PE` | Presentation Error (malformed but otherwise plausible output) |
| any other clean exit | `RE` | Treated as a **contestant** Runtime Error |

Note that an *undocumented* clean exit code (`3`, `5`, `127`, …) is not a judge error: it is
reported as contestant `RE`. Only exit codes `0`, `1`, `2`, `4` carry meaning.

Terminating by a **signal** (segfault, uncaught exception in some runtimes, OOM-kill of the
validator itself) is *not* a verdict — it is an internal judge failure, and is retried
(see [Failure handling](#7-failure-handling-and-retries)).

### Verdict precedence

Within one test case, judge-enforced contestant limits are checked first. After that, a clean
validator exit is the verdict, unless the contestant *crashed* — which is what "broken protocol"
actually means.

| Situation | Validator outcome | Contestant outcome | Verdict |
| --- | --- | --- | --- |
| Contestant memory limit reached | any | OOM-killed by isolate | `MLE` |
| Contestant output limit reached | any | output byte limit reached | `OLE` |
| Both complete cleanly | clean exit `0` | clean exit `0` | `AC` |
| Validator exits first | clean exit `0` | exits later, or is terminated | `AC` |
| Validator exits first | clean exit `1` | exits later, or is terminated | `WA` |
| Validator exits first | clean exit `2` | exits later, or is terminated | `TLE` |
| Validator exits first | clean exit `4` | exits later, or is terminated | `PE` |
| Validator exits first | other clean exit | exits later, or is terminated | `RE` |
| Contestant exits `0` first | any clean exit | clean exit `0` | the validator's verdict |
| Contestant crashes | any | nonzero exit or killed by a signal | `RE` |
| Contestant exits first, validator never exits cleanly | no clean validator exit | any | `RE` |
| Validator crashes | signal, startup failure, or communication failure | any | internal failure, retried once |
| Validator never exits cleanly | no clean validator exit, and the contestant did not exit first | any | internal failure, retried once |
| Watchdog after a complete validator line | no clean validator exit | does not send a complete reply | `TLE` |
| Watchdog after a complete contestant line | does not send a complete reply | still running | internal failure, retried once |
| Watchdog before any complete line | no attributable stalled side | any | internal failure, retried once |

A clean validator exit is a verdict signal, and it is authoritative whichever side the judge
observes terminating first. A contestant that prints its final answer and exits `0` is *not*
breaking the protocol: it has simply finished, and its exit races the validator's own, so
deciding on the observed order would make a correct solution pass or fail at random. The
contestant is only charged `RE` when it actually crashed (nonzero exit or a signal), or when it
ended first and left the validator with no clean verdict at all.

Your solution therefore does **not** need to linger after its final answer — printing the answer
and exiting immediately is fine.

Lingering buys nothing either. The validator's exit settles the case, so a contestant still
running **2 s** after that exit is terminated. A contestant that sleeps, spins, or never reads
its stdin again therefore can't hold the case open, and its termination doesn't change the
verdict. A terminated contestant leaves no resource readings for that case, so the reported
wall time and memory come from the cases whose contestant exited on its own.

The submission's verdict is then simply the verdict of the **first case that was not `AC`**, or
`AC` when every case passed. Its reported wall time and memory are the worst readings across
the cases that actually ran.

## 6. Which limits are enforced, and by whom

This is the part that most often surprises people: **for interactive problems, the time limit
is the validator's responsibility.**

### Enforced by the judge (isolate / Docker), on the contestant

| Limit | Enforced by | Effect |
| --- | --- | --- |
| Problem **memory limit** | isolate `--cg-mem` | Contestant OOM-kill → `MLE` |
| Problem **PIDs limit** | isolate `--processes` | Fork bomb / excess processes killed |
| Problem **output limit** (bytes of contestant stdout) | the judge's own byte counter on the relayed stream | Both processes killed → `OLE` |
| Lifetime after the verdict | the bridge, 2 s after the validator exits | Contestant terminated; the validator's verdict stands |
| Network | Docker `network_mode` (`none` in production) | No network access |
| Container memory / PIDs backstop | Docker `mem_limit` / `pids_limit` (`NOCA_JUDGE_CONTAINER_MEM_LIMIT_MB`, `NOCA_JUDGE_CONTAINER_PID_LIMIT`) | Hard ceiling above the problem limits |

### **Not** enforced by the judge

- **The problem's CPU and wall-time limits are *not* applied** to an interactive run. The
  contestant runs under isolate without `--time` / `--wall-time`, because the contestant
  legitimately spends most of its wall-clock time *blocked* waiting for the validator, and a
  naive wall clock would punish a correct solution for the validator's own slowness.
  **If your problem needs a time or query budget, the validator must enforce it** — count
  queries, measure elapsed time yourself, and exit `2` (`TLE`) when the contestant exceeds it.
  The example in §4 does exactly this with a query cap.

### The relay cost per round trip

The two processes don't share a pipe. The judge relays every line between them through Docker,
so each round trip (the validator sends a line, and the contestant answers) carries a fixed
infrastructure cost on top of the time both programs spend computing. A validator that measures
elapsed time counts this cost against the contestant. Size each case by its **number of round
trips**, not only by its algorithmic work.

These figures come from the development host (12-core x86_64, Docker 29.8.2) in October 2026.
They're an order of magnitude, not a promise, and production hardware and load differ:

| Interactive judgments running at once | Relay cost per round trip |
| --- | --- |
| 1 | about 0.22 ms |
| 2 | about 0.27 ms |
| 4 | about 0.53 ms |

They come from a ping-pong benchmark that echoes short lines without isolate. In a real
judgment with isolate, a case of about 3,450 round trips took about 1 s of wall time in total.

When you choose a time budget, assume about 0.5 ms per round trip so the judgment survives other
interactive judgments running concurrently. Keep the relay share well below the budget, for
example under a quarter of it. A 30 s budget then fits about 15,000 round trips. A protocol
that needs much more than that has to give the contestant a larger budget or exchange fewer,
longer messages.

### Limit metadata available to the validator

The validator process always receives the submitted language and the effective
problem limits as the seven core environment variables below. Their presence is
part of the runtime contract. These values let you adapt the protocol or enforce
a custom time budget from inside the validator; they do not change which limits
the judge enforces automatically. Defensive handling of missing values is only
portability advice for running a validator outside NOCA.

| Environment variable | Value |
| --- | --- |
| `PROBLEM_TIME_LIMIT` | Time budget for the **whole test case**, in milliseconds — `PROBLEM_TIME_LIMIT_PER_RUN × PROBLEM_REPETITIONS` |
| `PROBLEM_TIME_LIMIT_PER_RUN` | Time limit for **one run** of a test case, in milliseconds — the number an admin types |
| `PROBLEM_REPETITIONS` | How many times each test case is run for the submitted language; `1` unless the problem sets a per-language row |
| `PROBLEM_OUTPUT_LIMIT` | Effective contestant-output limit, in bytes |
| `PROBLEM_MEMORY_LIMIT` | Effective memory limit for the submitted language, in KiB |
| `PROBLEM_PID_LIMIT` | Effective PID limit for the submitted language |
| `USER_LANGUAGE` | Submitted language ID, such as `python3` |

These values contain everything the validator receives about problem limits. Web
and Arena do not inject the limits of other languages. A validator's behavior
must not depend on which unrelated languages are enabled or on their configured
limits.

**On `PROBLEM_TIME_LIMIT` and the per-run split.** The stored limit is now the
time for a single run; the limit for a whole test case is that number times the
repetition count. `PROBLEM_TIME_LIMIT` deliberately keeps reporting the **whole
case's budget**, which is what it has always reported and what deployed
validators enforce against. Changing its meaning underneath them would have made
every already-installed validator silently stricter the moment the judge was
upgraded, and no amount of documentation reaches a validator source that is
already in the field. Use `PROBLEM_TIME_LIMIT_PER_RUN` when you want the per-run
number. For a problem with no per-language row — the common case — the two are
equal, because that path runs each case once.

### Applied to the validator

The validator is **trusted code** (you wrote it, not the contestant), and it runs *without* the
problem's resource limits: no `--cg-mem`, no problem PID limit, no time limit. It is still
confined to its own network-disabled container under isolate, with the Docker-level container
memory and PID ceilings as a backstop.

### The watchdog

An emergency wall-clock watchdog covers **each test case's attempt**:
`NOCA_JUDGE_CUSTOM_VALIDATOR_WATCHDOG_SECONDS` (default **300 s**, applied
per case, not to the submission as a whole). This protects against a stalled
line protocol, such as both sides waiting on each other because one side didn't
send or flush its next line. It is **not** the problem's CPU or wall-time limit.
A contestant that outlives the validator doesn't reach the watchdog, because the
bridge terminates it 2 s after the validator exits.

The watchdog is also a hard ceiling on the case budget. It covers the whole
interaction, the validator's own work included. A case whose budget
(`PROBLEM_TIME_LIMIT`, repetitions included) comes near or passes the watchdog can
be stopped before the validator decides. Keep that budget well below the
watchdog. A retried internal failure gets a fresh watchdog budget.

Whole-evaluation recovery is separate from this case watchdog. Interactive
evaluations renew their queue activity and owned lock at case-attempt
boundaries, so a long suite can continue while cases advance. Startup requires
the reaper inactivity window to exceed the watchdog plus its 30-second outer
grace; the default window is 10 minutes. See the
[recovery boundary](../../autojudge/docs/AUTOJUDGE_INFRA.md#recovery-boundary-reconciler-vs-reaper)
for preparation, persistence, and lock-sizing requirements.

Each autojudge publishes its watchdog in its worker presence. The validator page
in both Contest and Arena shows the **lowest value among the currently live
judges**. That is a snapshot: a job can land on any of them, and the strictest
one decides. The value reads *unknown* when no judge is live, when a live judge
runs a release that doesn't publish it, or when the judges' status can't be read.
The page warns when a case budget is at or above that value. In a Contest, the
check runs for each accepted language, after its overrides and repetitions. In
Arena, the budget is the problem's time limit.

When neither process has finished, the bridge uses the last complete relayed
line to attribute the stall. If the validator sent that line, the contestant
failed to reply and receives `TLE`; the judge doesn't retry the case. If the
contestant sent that line, the validator failed to reply, so the judge treats
the watchdog as an internal failure and retries once. A partial line isn't
enough to blame its receiver, and a watchdog before any complete line remains
an ambiguous internal failure.

## 7. Failure handling and retries

An attempt that ends with a validator signal, container startup or communication
failure, or a watchdog attributed to the validator is an **internal failure**,
not a contestant verdict. An ambiguous watchdog is also internal. That **test
case** is retried **once**, on two brand-new containers (an unclean exit leaves
both containers killed, so the retry cannot reuse them). A case that then passes
lets the judgment carry on to the next case as normal. A watchdog attributed to
the contestant is `TLE`, so it doesn't retry and never activates validator
crash containment.

If the second attempt at a case also fails, the judge decides whose fault each
attempt was. Some failures belong to the worker, not to your validator, and are
treated as **operational failures**. One such failure in either attempt makes
the whole case operational, so containment needs two failures that are both
your validator's:

- the container pair can't be acquired or started (pool, image, Docker, or
  isolate errors);
- the bridge's streams fail, or the validator's isolate metadata is missing
  (`COMMUNICATION`);
- the validator is killed by `SIGKILL` outside the watchdog. Your validator runs
  without a memory limit of its own, so that signal comes from outside it: the
  container's memory limit, the host's OOM killer, or Docker.

An operational failure never disables a problem. In Arena it follows the
bounded retry and operator hold of any worker failure; a Contest judgment follows the
same retry and hold, without a verdict. Every other failure — a watchdog attributed to the
validator, an ambiguous watchdog, or any other signal, such as `SIGSEGV` or
`SIGABRT` — is the validator's, and it's presumed broken:

- **Contest:** there is no containment. The judgment follows the bounded retry and
  operator hold (`validator_abnormal_exit`) and gets no verdict; staff recover it
  once the validator is fixed.
- **Arena:** *crash containment* fires. The active revision is marked
  `RUNTIME_FAILED`, the problem is **disabled**, and the problem's owner and
  every active Arena admin receive a notification. No judgment gets a verdict:
  the triggering judgment and the problem's other queued judgments are put on
  hold (`validator_failure`). Fix the validator, upload a new revision, re-enable
  the problem, and then resume the held judgments through the operator hold
  recovery.

Things that never count as a validator crash: a clean but undocumented exit
code, a contestant crash, a contestant that hits `MLE` / `OLE`, and a watchdog
attributed to a contestant that didn't reply. An active validator that **fails to
compile** at submission time is an internal failure too, never `CE` — a `CE`
would wrongly blame the contestant. It never disables the problem either: the
revision already compiled when it was validated, so failing now points at the
worker. Arena retries it and eventually holds the judgment; a Contest marks it
`FAILED`, because staff must fix the validator and a retry cannot cure it.

## 8. Diagnostics

Interactive diagnostics preserve the last conversation that could explain a
judgment without retaining every secret interaction. Attempt records, captured
streams, and validator-source access remain separate concerns.

### Submission-attempt records

Each attempt is recorded in `submission_interactive_attempts` or
`arena_submission_interactive_attempts`. Its row holds the test-case ordinal,
attempt number, both exit codes and signals, contestant wall time and memory,
contestant output byte count, enforced-limit outcome, clean validator verdict
or typed crash reason, bounded stderr excerpts for both sides, and the
transcript.

A judgment retains only the attempts of the last executed test case, with at
most two rows. Recording attempt 1 for a new case clears the previous case's
rows. Recording attempt 2 replaces only an existing attempt-2 row. A crash on
attempt 1 followed by a valid retry therefore leaves both rows only while that
case remains the last executed case.

On an accepted submission every case passed. The final case's attempt rows may
remain in the database, but the frontends show no transcript for `AC`. They
render attempts only for a non-`AC` or failed judgment and identify the test
case that produced them.

### Transcript and stderr capture

The transcript is the conversation captured while the judge relays it. It is
an ordered, line-split JSON list of
`{"dir": "user" | "validator", "line": ..., "partial"?: true}` entries. A
trailing line without a newline carries `partial: true`. The test-case input is
not part of the transcript because it is problem data rather than a message
produced by either process.

The transcript retains a prefix of complete protocol lines containing at most
256 KiB of raw line-content bytes across both directions. Newline separators do
not count toward the cap. If the next complete line would exceed the cap, NOCA
omits that whole line, sets `truncated: true`, and records no later lines. The UI
renders a truncation notice from that flag. Recording is capture-only: the judge
continues relaying bytes, and the cap cannot change the verdict.

Contestant and validator stderr each retain their first 16 KiB of raw bytes per
attempt. NOCA appends no marker and stores no stderr truncation flag. A stored
excerpt of exactly 16 KiB therefore does not prove that the process produced no
additional stderr.

Byte caps apply before decoding. NOCA decodes transcript lines and stderr as
UTF-8 with replacement, so invalid sequences become `U+FFFD`, then removes NUL
characters because PostgreSQL text columns cannot store them.

### Solution-test attempts

Interactive solution tests use `solution_test_case_results`, with a non-null
`attempt_number` distinguishing interactive attempts from ordinary case rows.
They follow the same last-case-only, two-attempt retention policy and the same
transcript and stderr capture limits as submission judgments.

Solution-test attempts retain the same contract as
`submission_interactive_attempts`: both process exit codes and signals, both
stderr excerpts, the transcript, contestant measurements, the enforced-limit
outcome, and the clean validator verdict or typed crash reason. The
validator-side columns (`validator_exit_code`, `validator_signal`,
`validator_stderr_excerpt`, `limit_outcome`, `validator_verdict`,
`crash_reason`) apply table-wide on `solution_test_case_results`, not only to
interactive rows — ordinary case rows simply leave them NULL, since they never
run against a validator. Solution-test diagnostics are visible only to the
Contest administrators and judges authorized to access that solution-test run.

### Diagnostics history

The attempt records above keep one conversation; the diagnostics history keeps
timing and traffic for every case and every dispatch, without protocol text.
The [judge diagnostics history](../JUDGE_DIAGNOSTICS.md) describes the shared
contract for both judge modes: dispatch rows, states, ownership, measures, and
retention. This section covers what is specific to interactive judgments, whose
dispatches carry `judge_mode = 'interactive'`.

Each case attempt row of an interactive dispatch records:

- `duration_ms`: the worker-observed span from before acquiring the container
  pair until the result is finalized.
- The phases inside that span: `acquire_ms` (pool acquisition and artifact
  copy, zero when the pair is reused), `setup_ms` (run reset, isolate init, and
  process start), `conversation_ms` (the bridge relay), and `finalize_ms`
  (reading isolate metadata).
- `wall_time_ms` and `memory_kb` of one contestant run, as isolate measured
  them. Wall time is not the case duration.
- `crash_reason` and `watchdog_stalled_side`, next to the `verdict`.
- `user_lines`, `validator_lines`, `user_bytes`, and `validator_bytes`, counted
  by the bridge for every relayed byte, independently of the transcript cap.
  The test-case input sent to the validator is not counted.

Attempt 2 is the retry after an unclean validator exit. When the validator fails
twice, the case loop notes `validator_failure` on the still-open dispatch, and
the close turns it into `interrupted` with that reason.

A line is newline-terminated protocol text, plus a final unterminated line at
EOF. It is not a query: the bridge doesn't know the protocol, so NOCA records no
query count.

Case rows are written in the transaction that already records the attempt, so
the history adds no commit and no write per message. Recording attempt 1 of a
new case still clears the previous case's transcript; it never deletes case
rows.

### Visibility and validator source

Web Contest submission diagnostics are visible only to Uberadmins, contest
admins, and judges. Contestants cannot access the submission-review page, even
for their own submissions.

Arena diagnostics are visible to the submission owner, Arena admins, and an
authorized teacher viewing the submission through its class-report context.
Other Arena users and unrelated contestants cannot access them. Operators can
inspect persisted attempts and service logs through operational access; this
contract does not introduce an operator-facing application role or page.

The diagnostics history (dispatches and case attempts) has a narrower audience
on Arena. The Contest review page shows it to the same Uberadmins, contest
admins, and judges. The Arena detail page shows it to Arena admins only: owners
and teachers keep the attempt and transcript view above, but not the history.
Both pages read it from the judgment the page shows, including one that ended
in an internal failure, and both fragment routes check the role themselves, so
hiding the section is not the only guard. The section reads the measures as
described in the [judge diagnostics history](../JUDGE_DIAGNOSTICS.md#measures):
queue time and duration per dispatch, with the current attempt identified by
the judgment's claim token rather than by the newest row (a successor that
crashed before recording its dispatch has no row, so its measures read "Not
available" and no older dispatch is credited with the result), "unknown" for an
end never observed, "Not available" for a missing value, completed cases without
a started count, and timestamps with their zone (UTC in Contest, the viewer's
zone in Arena). The same section appears for standard problems.

Validator-source access is separate. Authorized problem managers can download
the current active source from the problem's Judgment data editor, on its validator page. Authorized Web Contest staff
can also download that current source from a historical submission page, where
it must be labeled as current. Arena submission pages expose no validator source
or version. No submission page can recover the validator revision that produced
a historical judgment.

## 9. Limits and constants at a glance

| Thing | Value |
| --- | --- |
| Validator source upload | UTF-8, max **256 KiB**, non-empty |
| Candidate validation | Source/metadata validation plus compilation or syntax check only; the validator is not run |
| Candidate compiler failure | `INVALID`; retain bounded compiler diagnostics and preserve any active revision |
| Candidate infrastructure failure | Keep `PENDING` and retry through queue recovery; after exhaustion, mark `INVALID` with an internal-failure diagnostic |
| Candidate compile container | Network disabled, 512 MB memory limit, 128-PID limit, registered per-language compile timeout |
| Compiler diagnostics retained on a failed candidate | **8,192 characters** |
| Profiling and Auto-Limit | Not supported; configure interactive problem limits explicitly |
| Compiled validator retention | None; compile the active source once per judgment |
| Test cases required | **at least 1 secret** case; an interactive problem has no public ones |
| Sample interactions per problem | max **5** (`MAX_SAMPLE_INTERACTIONS`) |
| Attempts per test case | 2 (one retry, only for unclean validator exits) |
| Attempt rows kept per judgment | 2 (the last executed case only) |
| Interactive watchdog | `NOCA_JUDGE_CUSTOM_VALIDATOR_WATCHDOG_SECONDS`, default **300 s**, **per test case** |
| Contestant output limit | `min(` the problem's `output_limit_in_bytes`, `NOCA_JUDGE_OUTPUT_LIMIT_BYTES)` (global ceiling, default 64 MB), counted per test case. The problem always states one — the column is NOT NULL — so the global value is a ceiling, not a fallback. |
| Validator limit env vars | `PROBLEM_TIME_LIMIT` (whole case), `PROBLEM_TIME_LIMIT_PER_RUN`, `PROBLEM_REPETITIONS`, `PROBLEM_OUTPUT_LIMIT`, `PROBLEM_MEMORY_LIMIT`, `PROBLEM_PID_LIMIT`, `USER_LANGUAGE` |
| Transcript recording cap | 256 KiB per attempt, then flagged truncated |
| stderr excerpt cap (per side) | 16 KiB |
| Dispatch history `judge_mode` | `interactive` |

## 10. Scope and limits

These are outside the current contract:

- multi-file validator bundles, validator helper libraries, and prebuilt binaries;
- running the validator against sample interactions during candidate validation;
- profiling and Auto-Limit for interactive problems;
- pinning a completed judgment to an immutable validator revision or test-data version;
- Contest edits to judging data after the start, with a mandatory full rejudge (#389);
- applying a package to an existing problem (#386).
