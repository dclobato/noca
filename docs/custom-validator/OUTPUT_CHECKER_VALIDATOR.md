# Output checker validator

An output checker is a program that belongs to a problem and decides whether a
contestant's output is a valid answer. NOCA runs it after the contestant's
program finishes, so a problem can accept many different correct outputs, such
as any valid schedule, path, or construction. This document is the contract for
the `checker` validation strategy in Web (Contest) and Arena: what the checker
receives, how it reports a verdict, how NOCA runs and retries it, and how its
data is stored, packaged, and shown.

Related references:

- [Interactive validator guide](INTERACTIVE_VALIDATOR.md): the concurrent
  strategy, whose runtime safeguards and build model the checker reuses.
- [Problem package format](../PROBLEM_PACKAGE_FORMAT.md#what-version-6-changes):
  how version 6 packages carry a checker and its references.
- [Submission data flow](../DATA_FLOW_FROM_SUBMISSION_TO_VERDICT.md#output-checker-judging):
  where the checker sits in the judging pipeline.

## Validation strategies

Every problem stores one of three validation strategies, chosen when the
problem is created and never changed afterward.

| Strategy | Package `validator_type` | How a case is judged |
| --- | --- | --- |
| `STANDARD` | `standard` | NOCA compares the output with the expected output through its built-in comparator. |
| `OUTPUT_CHECKER` | `checker` | The contestant runs normally, then the problem's checker receives the completed output and decides the verdict. |
| `INTERACTIVE` | `interactive` | The contestant and the validator run concurrently, connected through their standard streams. |

NOCA never infers the strategy from validator source, sample interactions, or
the presence of expected output. Problems that existed before the strategy
became explicit map to `STANDARD`, or to `INTERACTIVE` when they had a custom
validator.

The checker is a separate strategy because neither of the other two fits a
problem with many valid outputs. The built-in comparator accepts only one
expected output, up to its whitespace rules. An interactive validator talks to a
live contestant process. A checker reads a finished output, so it keeps the
contestant's execution limits and verdicts exactly as in `STANDARD`, while its
own time, memory, output, and failures belong to trusted judging code. A
checker crash is an internal judging failure, never `WA` or contestant `RE`.

The contract is NOCA's own. It doesn't follow an external judge's file layout,
helper library, invocation convention, or verdict protocol.

## Creating a checker problem

The Web and Arena problem choosers offer the **Output checker** card next to
**Standard** and **Interactive**. A new checker problem starts without a
checker and opens on its checker page, because it can't accept submissions
until a checker is active.

The strategy is immutable. Web and Arena services, forms, package operations,
and administrative workflows refuse every attempt to change `validator_type`;
switching strategies requires a new problem. Replacing or removing the checker
source keeps the `checker` strategy. A checker problem without an active
checker stays a checker problem and accepts no submissions until another
checker compiles.

Packages always create a new problem; no flow applies a package to an existing
one. The rule that such a flow must refuse a different `validator_type` is
tracked in #386 and recorded in "Imports always create a new problem" in
[PROBLEM_PACKAGE_FORMAT.md](../PROBLEM_PACKAGE_FORMAT.md).

## Checker input files

Before every checker attempt, NOCA creates a clean `/data` directory inside the
checker container and stages these files:

- `/data/testcase.in` always exists and holds the current test-case input.
- `/data/contestant.out` always exists and holds the contestant's complete
  bounded output from the last configured repetition.
- `/data/reference.out` exists only when the current case has a private
  reference, whether the case is a sample or secret.

The public sample output is never staged.

The files hold the exact stored or captured bytes. NOCA doesn't decode,
convert newlines, or tokenize while staging. A zero-byte file is valid: a
present, empty `/data/reference.out` means the case has an explicitly empty
reference, while an absent one means the case has no reference.

The checker receives no path arguments, because the paths are fixed. NOCA
starts it through the selected language's registered run command. The checker
may read or modify its staged copies and create temporary files under `/data`
or `/tmp`. Both are reset before every case attempt, retries included, and are
destroyed with the judgment's container, so a checker can't rely on a file
surviving another case, retry, judgment, or container.

`autojudge/checker_staging.py` builds the file set from the job's snapshot, and
`autojudge/checker_runner.py` recreates `/data` and resets the isolate box
before every attempt.

### Checker environment

NOCA passes the checker the same seven limit metadata variables that an
interactive validator receives:

- `PROBLEM_TIME_LIMIT`: the budget for the **whole test case** in milliseconds,
  which is `PROBLEM_TIME_LIMIT_PER_RUN` times `PROBLEM_REPETITIONS`.
- `PROBLEM_TIME_LIMIT_PER_RUN`: the time limit for **one run** of a test case,
  in milliseconds.
- `PROBLEM_REPETITIONS`: how many times each case runs for the submitted
  language (`1` unless the problem sets a per-language row).
- `PROBLEM_OUTPUT_LIMIT`: the effective contestant-output limit in bytes.
- `PROBLEM_MEMORY_LIMIT`: the submitted language's effective memory limit in
  KiB.
- `PROBLEM_PID_LIMIT`: the submitted language's effective PID limit.
- `USER_LANGUAGE`: the submitted language ID.

`PROBLEM_TIME_LIMIT` reports the whole case's budget rather than the per-run
value because that is what it has always reported; redefining it would make
every deployed checker silently stricter. See
[the interactive validator guide](INTERACTIVE_VALIDATOR.md#limit-metadata-available-to-the-validator).

These seven values are everything the checker learns about limits. NOCA
doesn't inject the limits of other languages, so a checker's behavior can't
depend on which unrelated languages are enabled. The values are metadata only:
they don't apply the contestant's limits to the checker process. NOCA always
sets them, although a checker may handle missing values defensively when you
run it outside NOCA.

## Checker verdict protocol

The contestant and the checker own their failures separately. The checker runs
only after the contestant compiles and every configured repetition exits
normally with code `0` within every contestant resource limit. Otherwise NOCA
returns the contestant's `CE`, `TLE`, `MLE`, `OLE`, or `RE` without starting
the checker.

When the checker runs, its exit code is the verdict:

| Exit code | Verdict |
| --- | --- |
| `0` | `AC` |
| `1` | `WA` |
| `2` | `PE` |
| `3` | Internal validator failure: checker contract error |

Exit code `3` is the checker's deliberate abort for a missing required input,
an invalid environment value, or another contract error. Any other clean exit
code is also a contract failure. A signal other than `SIGKILL`, a startup
failure after the inputs were staged (the process ends with no exit code or
signal), or a watchdog timeout is a checker crash, handled by the
[retry policy](#runtime-limits-and-retry-policy). `SIGKILL` (including
container memory exhaustion) is classified as an operational worker fault, and
the checker has no output-limit violation because NOCA drains both streams to
the end. None of these ever becomes a contestant verdict.

### Verdict precedence

Within one test case, contestant compilation and execution limits are checked
first. The checker runs only after every configured contestant repetition exits
cleanly with code `0`:

| Situation | Checker outcome | Contestant verdict / system outcome |
| --- | --- | --- |
| Contestant fails to compile | Not run | `CE` |
| Any contestant repetition hits a limit or crashes | Not run | `TLE`, `MLE`, `OLE`, or `RE` |
| Every repetition exits `0` | Clean exit `0` | `AC` |
| Every repetition exits `0` | Clean exit `1` | `WA` |
| Every repetition exits `0` | Clean exit `2` | `PE` |
| Every repetition exits `0` | Clean exit `3` or undocumented clean exit | Contract failure: `FAILED` immediately, no retry, no containment |
| Every repetition exits `0` | Signal (except `SIGKILL`), startup failure, or watchdog expiry | Checker crash: retried once; second crash triggers domain containment (Arena) or operator hold (Contest) |
| Every repetition exits `0` | Staging failure before checker start | Operational `checker_staging`: retried once; then job retry/hold (Contest/Arena) or `FAILED` (solution test/profiling) |
| Every repetition exits `0` | `SIGKILL` (including container OOM), broken stream, missing isolate metadata, or worker exception | Worker fault: retried once; then operational retry/hold, never contained |

`PE` means that the answer is correct but breaks a presentation rule of the
problem statement. The checker decides what counts as `PE` or `WA`; for
example, it may return `PE` for an extra separator around a correct answer and
`WA` for a wrong value.

For exits `0`, `1`, and `2`, NOCA shows the checker's bounded stdout to the
contestant as **Validation result** and its bounded stderr as **Validation
errors**. Either stream may be empty, and neither can override the exit code:
an exit of `1` may carry `Wrong Answer` on stdout and `Too many rounds` on
stderr.

After an internal validator failure, both streams are kept for judges and
operators only, because they may contain stack traces, internal paths, or
secret test data.

## Problem and test-case model

An output-checker problem needs at least one test case and an active checker
before it accepts submissions. Unlike an interactive problem, it keeps normal
sample and secret test cases rather than sample interaction transcripts.

The checker always receives the input and the contestant's output. Some
checkers also need trusted problem data, such as an answer, an optimum, or a
tolerance, while checkers that only verify constraints need none. Each case
therefore has an optional private reference, and a problem may mix cases with
and without one. Whether a reference exists never selects the strategy.

### Reference-output contract

Each case has an input. A sample case also has a public sample output, which
shows one accepted answer. Any case, sample or secret, may have one
independent private reference. A secret case's supplied output is discarded.

| Data | Problem package member | Stored case file | Checker workspace |
| --- | --- | --- | --- |
| Input | `in/0001.in` | `001.in` | `/data/testcase.in` |
| Sample output | `out/0001.out` | `001.out` | — |
| Private reference | `reference/0001.ref` | `001.ref` | `/data/reference.out` when present |

Archive members associate by the input's case identifier. An output or
reference without its input is invalid, and a declared sample requires both
input and output. Bare bulk test-case uploads create secret cases. A
single-case ZIP upload uses the sample flag of the operation or of the case it
replaces.

The reference is opaque UTF-8 text. NOCA normalizes CRLF and lone CR to LF on
intake and preserves every other byte. A present empty reference is a
zero-byte file with `reference_size_bytes = 0`; an absent reference has no
file and a `NULL` size. The judgment editor requires UTF-8 without NUL bytes
for sample outputs and references.

In Web and Arena, editors manage the sample output through the individual case
editor, including standalone download and replacement for large samples. The
**Reference output** panel has its own upload, download, and remove actions,
uses bounded previews, and distinguishes absent from empty references. Making
a case secret removes its sample output; supplying an output in the case
editor is how a case becomes a sample. The case list shows the sample output
and the reference in separate columns.

### Public sample reference data

Contestant-facing sample pages, print views, and archives show the sample input
and output. Every public sample has an **Output** block, even when its output is
empty, and the checker may accept other valid outputs.

References are private even for samples. Public exports, contestant downloads,
and the ZIP released after a contest omit every reference member and its
digest. An administrative test-case ZIP, a full package, and a contest backup
preserve every present reference.

### Missing reference data

An absent `/data/reference.out` is a valid case configuration, not a staging
failure. NOCA can't tell from source code whether a checker needs a reference,
and candidate validation never runs the checker. A checker that needs the file
must detect its absence and exit with code `3`. NOCA then records the contract
failure without a retry, assigns no contestant verdict, and changes neither the
active checker nor the problem's enabled state.

### Reference-data changes and rejudging

In Arena, adding or removing a case, replacing its input, or adding, replacing,
or removing its reference changes the judging data. Editing only a sample output
doesn't: the checker's input and reference stay the same, and no rejudge is
needed.

An Arena change to judging data doesn't alter completed judgments, invalidate the
active checker, disable the problem, or requeue submissions. To evaluate every
existing submission against the new data, an administrator or the problem
owner requests a full rejudge, which uses the active checker and the cases
published at its dispatch time. The one exception to "doesn't disable" is a
change that leaves an enabled Arena problem unable to judge, which for a
checker problem means removing its last case: the problem is disabled in the
same transaction (`arena/services/problem_auto_disable.py`).

At dispatch, the autojudge loads one coherent, job-local copy of the ordered
cases, with each input and optional reference
(`load_test_case_snapshot`, see
[ARCHITECTURE_AUTOJUDGE.md](../ARCHITECTURE_AUTOJUDGE.md#job-local-test-case-snapshot)).
A queued job that hasn't been dispatched uses the latest published cases. A
running job keeps its copy, so an edit never makes one judgment mix old and new
files. The snapshot is read under `FOR KEY SHARE` on the problem row, refuses a
problem whose edit journal is unresolved, and keeps absent (`None`) and empty
(`b""`) references apart. The copy is destroyed when the job ends; NOCA keeps no
historical test-case revisions.

In Arena:

- **Rejudge prompt and action.** On a problem with submissions, the judgment
  data pages say that a rejudge is needed and offer **Rejudge all**
  (`arena_admin_problem_rejudge_all`). It requires current-password
  confirmation, applies a per-problem cooldown, and writes an audit row. It
  supersedes the judgment of every settled submission and queues a fresh one,
  skipping submissions still being judged. The in-flight check runs after the
  submission rows are locked, so a bulk request that waited on an individual
  rejudge skips the judgment queued by that rejudge.
- **Completed results keep their history.** `arena_submission_test_results`
  stores `test_case_ordinal`, the case's ordinal in the snapshot the judgment
  ran, and its `test_case_id` is `ON DELETE SET NULL`. Deleting, replacing, or
  reordering cases neither removes nor relabels the results of completed
  judgments, and readers never derive the ordinal from the current cases. A
  case deleted while a job runs still gets its row, with a `NULL` case ID, and
  counts as secret.
- **Expected-output diffs only from unchanged data.** Each judgment records
  `test_data_generation`, the problem's `artifact_generation` in its snapshot.
  A WA or PE diff is built only while that still equals the problem's
  generation and the case still exists at the judged ordinal; otherwise the
  page shows only the contestant's output with a note. Checker problems never
  show such a diff, because the reference is not an expected output.
- **Judgments from before revision `202611250001`** were backfilled with their
  case's ordinal and their problem's generation at the upgrade.

In Contest, every saved judging-data correction after the start requires a
password, a public reason and the number of submissions to rejudge. The change
commits with one replacement judgment per submission, even after the contest
ends or the reveal starts. A compiled checker candidate needs a separate
confirmed publish. Its predecessor stays active until then.

### Comparison policy

The problem statement defines a valid output, and the checker implements that
definition, including any whitespace, letter-case, or numeric-tolerance rule
the problem needs. A checker may verify constraints directly, compare with the
optional reference, or both. NOCA never applies its built-in comparator to a
checker case; the exit code is the verdict.

## Package representation

The problem package is the source of truth for the validation strategy and the
checker source. Package format version 6 requires a top-level
`validator_type` with one of three lowercase values:

- `standard` selects the built-in comparator. It requires
  `custom_validator: null` and has no `validator/` members.
- `interactive` selects a concurrent validator. It requires a non-null
  `custom_validator` and follows the interactive test-case and sample
  interaction rules.
- `checker` selects a post-execution output checker. It requires a non-null
  `custom_validator`. Cases have inputs, declared samples have sample outputs,
  and any case may have an optional `reference/<case>.ref`.

The existing `custom_validator` object declares the source for both
code-bearing strategies, with `language_id` and `source_file`. The source is a
single file under `validator/`, named `validator/validator<ext>` after the
language's extension; there is no separate `checker/` directory or
`output_checker` key. For example:

```json
{
  "format_version": 6,
  "validator_type": "checker",
  "custom_validator": {
    "language_id": "python3",
    "source_file": "validator/validator.py"
  }
}
```

Version 1 packages map to `standard`, or to `interactive` when they declare a
`custom_validator`; no version infers `checker`, and versions 2 through 5
refuse it. Import stages the checker language and source as a `PENDING`
candidate. A full export ships the active revision, falling back to the
candidate, and refuses a checker problem that has no checker source. Until the
release increments the shared `FORMAT_VERSION` to 6, only checker problems are
exported as version 6 (`OUTPUT_CHECKER_FORMAT_VERSION`). See
[PROBLEM_PACKAGE_FORMAT.md](../PROBLEM_PACKAGE_FORMAT.md#what-version-6-changes).
`scripts/build_pkg.py` builds version 6 packages, checker problems included,
from a problem directory; see
[BUILD_PKG.readme.md](../../scripts/BUILD_PKG.readme.md).

Contest backups carry the active checker source and every reference; restoring
drops a staged candidate. See
[CONTEST_BACKUP_FORMAT.md](../CONTEST_BACKUP_FORMAT.md).

## Source and build model

A checker uses the interactive validator's single-source build model: exactly
one non-empty, non-blank UTF-8 source file of at most 256 KiB. Multi-file
bundles, prebuilt binaries, archives, and package-defined build commands aren't
supported.

The checker may use any globally active autojudge language, even one the
contest doesn't enable for submissions; an unknown or inactive language makes
the candidate invalid. NOCA uses the language's registered source filename,
compile image, compile command, compile timeout, artifact rules, run image, and
run command. The run command is the checker's entry point, and a package can't
override it.

NOCA provides no checker helper library. A checker is a standalone program
that uses its language's normal runtime and this contract.

NOCA stores only the checker language, source, revision state, and validation
diagnostics, never a compiled artifact. Candidate validation discards its
artifact. Each submission, solution test, profiling run, rejudge, or recovered
job compiles the active source once and reuses that job-local artifact across
its cases. No artifact is cached across jobs or revisions.

## Candidate validation

A checker becomes active through the interactive validator's compile-validation
workflow. **Validated** means that the source and metadata pass structural
validation and the language's compiler or syntax check produces its artifact.
Candidate validation never runs the checker, reads a test case, or tests the
checker against sample answers.

The candidate follows this lifecycle:

1. Web or Arena validates the source, the language, and the problem's
   `validator_type` on the checker page.
2. The language, source, a fresh candidate token, and the `PENDING` state are
   committed together, and then the shared candidate job is enqueued on the
   profiling-priority queue.
3. The worker reloads the candidate only while its token still matches and its
   state is still `PENDING`; a stale or superseded job does nothing.
4. The candidate compiles through the ordinary autojudge compile pipeline.
5. On success, one token-fenced `UPDATE` promotes the language and source
   together, marks the active revision `VALID`, and clears the candidate.
6. On a compiler rejection or a compile-limit violation, only the matching
   candidate becomes `INVALID`, with compiler diagnostics capped at 8,192
   characters. The previous active revision is unchanged.

A replacement is staged over a live checker, which keeps judging until the
candidate compiles.

Docker, image, worker, queue, database, storage, and artifact-transfer errors
are infrastructure failures, never compiler rejections. They leave the
candidate `PENDING` and the active revision intact, and the existing queue
recovery and reaper retry the same token. When those retries are exhausted
(decision B of #368), the candidate becomes `INVALID` with a diagnostic saying
that validation couldn't complete after repeated internal failures; details
stay in operator logs. An administrator can retry or upload again without
removing the active revision.

If staging can't commit the candidate, the request fails and nothing is
published. If enqueueing fails after the commit, the candidate stays `PENDING`
for reconciliation. If a promotion transaction rolls back, neither the active
revision nor the candidate changes. No partially promoted language or source is
ever visible.

Compilation uses the interactive safeguards: a disposable network-disabled
compile container, the language's compile timeout, a 512 MB container memory
limit, and a 128-PID container limit.

Compilation can't prove that a checker follows its runtime contract. A checker
that later exits with code `3` or another undocumented code produces a
contract failure, and one that crashes follows the retry policy; neither
changes the active revision or reruns candidate validation. A checker that
returns a documented verdict while applying the wrong rules is a checker defect
that NOCA can't detect.

Removing the checker keeps the `checker` strategy and blocks submissions until
another candidate compiles. Downloads always serve the active revision,
labeled "current active checker", from the checker page and from a
submission's review page.

## Writing a checker

Every output checker, in any supported language, follows the same lifecycle on
each test case:

1. **Name your exit codes.** Keep `AC = 0`, `WA = 1`, `PE = 2`, and
   `CONTRACT_ERROR = 3` in one place so every exit path is explicit.
2. **Read `/data/testcase.in` and `/data/contestant.out`.** Both files always
   exist, though either may be empty. Parse the contestant's output
   defensively: never trust token counts, integer sizes, or UTF-8 validity.
3. **Read `/data/reference.out` when your problem uses references.** Check
   whether the file exists before opening it. If your checker requires a
   reference and `/data/reference.out` is missing, write a brief diagnostic to
   stderr and exit with code `3`.
4. **Read limit metadata from the environment when needed.** All seven
   environment variables are always set inside NOCA; add defensive fallbacks
   only if you also run the checker locally outside NOCA.
5. **Validate and report feedback.** Print concise, contestant-safe feedback
   to stdout (shown as **Validation result**) and optional error details to
   stderr (shown as **Validation errors** on clean exits `0`, `1`, and `2`).
   Never leak secret test inputs or private reference data in stdout or stderr
   on clean exits.
6. **Exit cleanly with `0`, `1`, `2`, or `3`.** Catch unexpected I/O or
   parsing errors in your own inputs and exit `3` rather than letting an
   unhandled exception crash or exit with code `1` (which NOCA would read as
   contestant `WA`).

Example (Python, checking a floating-point answer against a private reference
with absolute/relative tolerance):

```python
import math
import sys
from pathlib import Path

AC, WA, PE, CONTRACT_ERROR = 0, 1, 2, 3
DATA = Path("/data")
TOLERANCE = 1e-6


def main() -> int:
    ref_path = DATA / "reference.out"
    if not ref_path.is_file():
        print("Missing required /data/reference.out", file=sys.stderr)
        return CONTRACT_ERROR

    expected = float(ref_path.read_text(encoding="utf-8").strip())
    tokens = (DATA / "contestant.out").read_bytes().split()
    if len(tokens) != 1:
        print("Expected a single floating-point number.")
        return WA

    try:
        actual = float(tokens[0])
    except ValueError:
        print("Output is not a valid floating-point number.")
        return WA

    allowed = max(TOLERANCE, TOLERANCE * abs(expected))
    if not math.isfinite(actual) or abs(actual - expected) > allowed:
        print("Value is outside the allowed tolerance.")
        return WA
    return AC


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError) as exc:
        print(exc, file=sys.stderr)
        sys.exit(CONTRACT_ERROR)
```

### Reference implementations

The repository includes two complete multi-language example problems (each with
`sample-validator.{c,cpp,java,py}`, reference solutions `main.{c,cpp,java,py}`,
and `in/`, `out/`, `reference/` directories):

- `sample_question/output_checker_path/`: validates any valid directed path
  between two vertices directly from `/data/testcase.in` and
  `/data/contestant.out`.
- `sample_question/output_checker_tolerance/`: validates a floating-point
  distance within absolute and relative tolerance.

<!-- prettier-ignore -->
> [!WARNING]
> In Python and similar languages, an unhandled exception normally exits with
> code `1`. For an output checker, exit code `1` means contestant `WA`, not an
> internal failure. Wrap top-level I/O and input-parsing logic so checker bugs
> on trusted inputs exit with code `3` instead of misreporting `WA`.

## Judging with a checker

Every judging workflow runs the active checker through one path
(`autojudge/checker_case.py`, `autojudge/checker_runner.py`): Web and Arena
submissions, solution tests, profiling and Auto-Limit runs, rejudges, and jobs
recovered by the reaper. None of them has its own repetition or correctness
behavior.

### Execution boundary

For each case, NOCA separates the contestant's execution from validation:

1. Compile the contestant, and stop with `CE` when compilation fails.
2. Execute the contestant and produce a bounded execution result.
3. Stop with `TLE`, `MLE`, `OLE`, or `RE` when execution produces that verdict.
4. For a normal exit with code `0`, run the checker instead of the built-in
   comparator.
5. Store the contestant result and the checker diagnostics under their own
   identities.

### Repetitions, profiling, and traversal

The checker replaces the built-in comparison; it never runs after it, so NOCA
can't reject an alternative valid output before the checker sees it. For each
case, NOCA:

1. Runs every configured contestant repetition under the shared execution
   budget.
2. Stops as soon as any repetition fails with `TLE`, `MLE`, `OLE`, `RE`, or
   another execution failure. The checker doesn't run.
3. Aggregates the contestant's measurements with the usual rules: total wall
   time and peak memory, output, and process counts across repetitions.
4. Keeps the complete bounded stdout of the last repetition.
5. Runs the checker once for the case, on the last repetition's output only.
6. Uses the checker's result as the case verdict.

An earlier repetition's output therefore never affects correctness, while an
execution or resource failure in any repetition still ends the case.

Traversal follows each workflow's own rules:

- Contest, Arena, and profiling run cases in ordinal order and stop at the
  first `WA`, `PE`, or contestant failure, which becomes the verdict. Cases
  after it aren't run and get no result row. The judgment is `AC` only when
  every case runs and returns `AC`.
- A solution test runs every case and aggregates, as it does for a standard
  problem.

Profiling and Auto-Limit keep their hard limits, repetition counts, shared
budget, and aggregation. Only an `AC` checker result makes a profiling case
correct, and `WA` or `PE` rejects the profiling solution. The checker's own
time, memory, output, and processes never count toward the contestant's
measurements, and calculated limits are published only after every profiling
case returns `AC`.

Dispatch history records a checker judgment as `standard` judge mode (matching
the contestant pipeline it runs).

### Runtime limits and retry policy

A checker is trusted problem-author code that runs under the interactive
validator's safety policy and settings; there are no checker-specific
deployment settings. The contestant's time, memory, and PID limits don't apply
to it. It runs under isolate in its own network-disabled run container, with
the shared container limits as outer backstops: 512 MB of memory
(`NOCA_JUDGE_CONTAINER_MEM_LIMIT_MB`) and 256 PIDs
(`NOCA_JUDGE_CONTAINER_PID_LIMIT`) by default. Each attempt has the
interactive validator's emergency wall-clock watchdog,
`NOCA_JUDGE_CUSTOM_VALIDATOR_WATCHDOG_SECONDS` (300 seconds by default). Its
expiry is an internal validator failure, never contestant `TLE`.

The outcome of an attempt decides what happens next:

- **Clean exit `0`, `1`, or `2`.** The verdict counts, with no retry.
- **Contract failure** (exit `3` or any other clean code). The judgment,
  solution test, or profiling run is `FAILED` immediately: it is never retried,
  because the defect is deterministic, and never contained.
- **Checker crash** (a signal other than `SIGKILL`, a startup failure after
  staging where the process ends with no exit code or signal, or a watchdog
  expiry). NOCA retries the checker once for the same case, in a fresh
  container, with the output it already captured; the contestant isn't compiled
  or run again. A valid result from the retry continues judging.
- **Second checker crash.** NOCA applies the interactive validator's
  containment for the domain:
  - In Contest, the judgment goes through the bounded retry and operator hold
    (`validator_abnormal_exit`): no verdict and no containment. The checker
    stays `VALID` and the problem stays available. A checker crash never
    disables a Contest problem.
  - In Arena, the active checker becomes `RUNTIME_FAILED`, the problem is
    disabled, the current judgment is held, and its other queued judgments are
    dequeued and held (`validator_failure`). The problem owner and every active
    Arena admin are notified. Containment first checks that the failing
    checker's language and source still match the active revision. The problem
    needs a validated replacement before it can be enabled again; the held
    judgments then resume through operator hold recovery.
- **Worker faults** follow #368. A broken output stream, missing isolate
  metadata, an exception around the attempt, or a `SIGKILL` from outside
  isolate is retried once in a fresh container and, if no clean exit is
  obtained, makes the case operational — never a checker crash. One worker
  fault in either attempt makes the case operational, so containment requires
  two crashes by the checker itself. A checker that exhausts its container's
  memory dies by `SIGKILL` and is likewise operational.
- **Active checker compile failure at submission time.** An active checker that
  fails to compile when a job runs is never contestant `CE` and never disables
  the problem, because the revision already compiled during candidate
  validation. In Arena, it raises an operational failure (`validator_compile`)
  so the judgment is retried and eventually held; in Contest, the judgment is
  marked `FAILED` so staff can investigate.

### Input-staging failures

A staging failure happens before the checker starts and belongs to NOCA, not to
the contestant or the checker. An intentionally absent `/data/reference.out` is
not one.

Missing or inconsistent problem data is caught when the job's snapshot loads at
dispatch, which treats it as an asset failure. A failure to stage `/data` in
the checker container, such as an error creating the directory or copying a
file, belongs to the worker. After a single retry in a fresh container, it
becomes the operational failure `checker_staging`: Web and Arena judgments go
through bounded job retry and then operator hold, while solution tests and
profiling runs become `FAILED`.

NOCA keeps the case's contestant measurements but records the failure's owner
instead of a verdict. The contestant sees only a generic internal-judging
failure; storage, permission, and container details are for judges and
operators. A staging failure never marks the checker `RUNTIME_FAILED`, disables
the problem, or removes queued judgments.

### Container reuse

The checker reuses the interactive validator's container lifecycle:

- A judgment acquires one checker run container and copies the compiled
  checker into it once.
- Each case starts a fresh checker process and resets the per-run files.
- The container is reused for the next case only after a clean `AC` exit.
- A crashed container is discarded before the single retry, and a successful
  retry container may be reused for later cases under the same rules.
- The container is destroyed when the judgment ends. It never returns to the
  warm pool or serves another judgment.

### Isolation

The checker runs without network access, with bounded resources, and without
access to other submissions or test cases. Each attempt receives only the
files and metadata it needs to validate the current case.

## Persistence and diagnostics

Checker diagnostics are stored apart from the contestant's execution results,
so each failure keeps its owner. The retention, byte caps, and text decoding
follow the interactive validator's rules.

### Records and attempt retention

For each executed case, NOCA stores the normal contestant result, with the
repetition aggregates and bounded stdout and stderr excerpts. After an internal
checker failure, that row keeps the contestant's measurements, its verdict is
null, and `internal_failure` is set. An Arena checker judgment stores a result
row for every executed case; standard and interactive Arena judgments keep
storing only their stopping case.

Each checker attempt also gets one row in one of four tables, by owner:
`submission_output_checker_attempts` (Contest),
`arena_submission_output_checker_attempts`,
`solution_test_output_checker_attempts`, and
`profiling_output_checker_attempts`. Each row holds:

- the owner's ID, the case ordinal, and the attempt number (`1` or `2`);
- the checker's exit code and signal;
- its wall time, memory use, and stdout byte count;
- bounded stdout and stderr excerpts, and whether stdout was truncated;
- the clean verdict, or a typed staging, crash, or contract-failure reason;
- the creation time.

The contestant result is the per-case record and the checker row is the
per-attempt record. They stay separate so that a retry never duplicates or
replaces the contestant's result.

Only the last executed case's attempts are kept, at most two. Recording attempt
1 for a new case clears the previous case's attempts, and recording attempt 2
replaces only an existing attempt-2 row, which makes a recovered duplicate
write idempotent. After a crash and a clean retry, both rows stay while that
case is the last one executed. A staging failure is stored the same way, with
null process fields and its typed reason. Contest backups carry the Contest
submission attempts.

### Captured stream limits

Checker stdout keeps its first 256 KiB of raw bytes per attempt, with a
`stdout_truncated` flag when there was more; the UI shows a truncation notice
from the flag, and NOCA never appends a marker to the text. NOCA keeps draining
the stream, so the cap can't block the checker or change its verdict.

Checker stderr keeps its first 16 KiB of raw bytes per attempt, with no
truncation flag and no marker, as for interactive validator stderr. A stored
stderr of exactly 16 KiB therefore doesn't prove that nothing more was written.

Both are byte limits applied before decoding. They're independent of the
contestant output limit and don't limit the complete contestant output staged
as `/data/contestant.out`, which is destroyed with the checker workspace.

### Text decoding

Before storing checker stdout or stderr in a text column, NOCA decodes the
retained bytes as UTF-8 with replacement, so each invalid sequence becomes
`U+FFFD`, and then removes every NUL character (`U+0000`), which PostgreSQL text
can't hold. The byte caps are applied before this conversion.

### Diagnostic visibility

`shared/services/checker_attempt_view.py` decides who sees what.

- **Staff** see every retained attempt with full details: Contest admins,
  judges, and the UberAdmin on the review page; in Arena, admins and `can_edit`
  users who own the problem. The same details appear on the Web solution-test
  and profiling pages. Operators can also reach them through database and
  service-log access; there is no separate operator role or page.
- **The submitter**, and an Arena teacher or similarity reviewer the detail
  page admits, see only the clean feedback: stdout as **Validation result** and
  stderr as **Validation errors**, for exits `0`, `1`, and `2`. Other
  contestants never see them.
- **Internal failures** (staging, contract, crash, timeout, or resource) show
  the submitter only a generic internal-judging-failure notice. Arena stores an
  internal failure's staff summary as the judgment's error message, and viewers
  without authority over the problem see the generic notice instead.

The feedback follows these rules:

- **Only the stopping case.** Feedback appears only for the case judging stopped
  on: the first case not accepted, or the last case of an accepted run. Because
  attempts are cleared only when the checker runs again, rows left from an
  earlier accepted case after a later contestant failure are labeled as that
  case's for staff and are not shown to the submitter.
- **Only the latest clean attempt.** After a crash and a clean retry, the
  submitter sees the retry alone. Unlike the interactive UI, a clean final `AC`
  attempt isn't hidden, because checker output is part of the feedback.
- **Contest teams** have no submission page, so their feedback has its own page,
  linked from the team's **Submissions** row. It never shows while silence
  withholds the result or before the judges confirm a verdict, and it's hidden
  when the confirmed or overriding verdict differs from the checker's. A
  `FAILED` or held judgment shows only the generic notice.

Checker source is separate from diagnostics. A submitter never receives it, and
an authorized download exposes only the current active checker; it can't
recover the source that judged a historical submission.

### Diagnostics history

Alongside the last-case checker attempts above, NOCA records per-dispatch and
per-case execution timing in the shared
[judge diagnostics history](../JUDGE_DIAGNOSTICS.md). Checker dispatches carry
`judge_mode = 'standard'`, matching the contestant execution pipeline they run.
On the Web Contest submission review page, Uberadmins, contest admins, and
judges see the diagnostics history; on the Arena submission detail page, only
Arena admins see it (submitters, teachers, and similarity reviewers do not).

## History and snapshot policy

A job's dispatch snapshot holds each checker case's input and optional
reference. The sample output stays outside it.

A completed judgment keeps its results and diagnostics but doesn't record the
checker source, language, or revision, or the case data it ran. The
last-repetition contestant output, staged files, compiled checker, and
workspace are ephemeral, and the per-case result keeps only its bounded
excerpts. Replacing the checker or the test data can therefore make an exact
historical run impossible to reconstruct, and rejudging is how the current
configuration is applied. Any download offered next to a historical submission
is labeled as the current active checker.

## Limits and constants at a glance

| Thing | Value |
| --- | --- |
| Validation strategy | `OUTPUT_CHECKER` (`validator_type = "checker"` in package format v6) |
| Checker source upload | Single UTF-8 file, max **256 KiB**, non-empty, non-blank |
| Candidate validation | Source/metadata validation plus compilation or syntax check only; the checker is not run |
| Candidate compile container | Network disabled, **512 MB** memory limit, **128-PID** limit, registered per-language compile timeout |
| Compiler diagnostics cap | **8,192 characters** |
| Compiled checker retention | None; compiled once per judgment and reused across its cases |
| Test cases required | At least **1** test case (sample or secret); private references are optional per case |
| Staged workspace files | `/data/testcase.in`, `/data/contestant.out`, and `/data/reference.out` (when present) |
| Checker limit env vars | `PROBLEM_TIME_LIMIT` (whole case), `PROBLEM_TIME_LIMIT_PER_RUN`, `PROBLEM_REPETITIONS`, `PROBLEM_OUTPUT_LIMIT`, `PROBLEM_MEMORY_LIMIT`, `PROBLEM_PID_LIMIT`, `USER_LANGUAGE` |
| Clean verdict exit codes | `0` (`AC`), `1` (`WA`), `2` (`PE`); `3` or other clean code = contract failure (no retry) |
| Checker container backstops | Network disabled, `NOCA_JUDGE_CONTAINER_MEM_LIMIT_MB` (default **512 MB**), `NOCA_JUDGE_CONTAINER_PID_LIMIT` (default **256 PIDs**) |
| Checker watchdog | `NOCA_JUDGE_CUSTOM_VALIDATOR_WATCHDOG_SECONDS`, default **300 s**, per attempt |
| Attempts per test case | Up to **2** (one retry in a fresh container for crashes, staging failures, or worker faults) |
| Attempt rows kept per judgment | Up to **2** (last executed case only), across 4 owner tables |
| Checker stdout / stderr caps | **256 KiB** stdout (`stdout_truncated` flag); **16 KiB** stderr (no truncation flag) |
| Arena per-case result rows | Stored for **every** executed case (unlike `standard`/`interactive`) |
| Dispatch history `judge_mode` | `standard` |

## Scope and limits

These are outside the current contract:

- multi-file checker bundles, scoring checkers, a checker helper library, and
  checker templates;
- running the checker against sample answers during candidate validation;
- retaining all historical checker source and test-case bytes for later replay;
- applying a package to an existing problem (#386).
