# Default token validator

NOCA's default validator runs a submission to completion and compares its
standard output with the test case's expected output. It requires no
problem-specific validator program. This guide explains the complete comparison
contract, including which whitespace differences produce `AC`, `PE`, or `WA`.

This guide uses `TOKEN_VALIDATOR` to name that default path. The repository also
calls it the built-in comparator or the `STANDARD` validation strategy. The
comparison itself is implemented by
[`compare_output()`](../../autojudge/verdict.py). It is available for both
Contest problems in the Web module and Arena problems.

Related references:

- [Submission data flow](../DATA_FLOW_FROM_SUBMISSION_TO_VERDICT.md) explains
  where comparison occurs in the submission lifecycle.
- [Autojudge infrastructure](../../autojudge/docs/AUTOJUDGE_INFRA.md) describes
  worker isolation, execution limits, and queue recovery.
- [Problem package format](../PROBLEM_PACKAGE_FORMAT.md) defines test-case
  files, normalization, samples, and package limits.
- [Interactive validator guide](INTERACTIVE_VALIDATOR.md) covers problems in
  which a validator and contestant communicate while both are running.
- [Output checker validator](OUTPUT_CHECKER_VALIDATOR.md) covers the strategy
  for accepting multiple semantically correct outputs.

## 1. How judging works

The token validator is the final step of the normal compile-and-run path. It
only compares output after the contestant program exits normally within every
execution limit.

For a real Contest or Arena submission, Autojudge performs these steps:

1. Load the problem, ordered test cases, expected outputs, language, and
   effective limits.
2. Compile the contestant's source. A compilation failure ends the judgment
   with `CE` before any test case runs.
3. Acquire an isolated, network-disabled run container for the contestant.
4. For each test case in ordinal order:
   1. Start a fresh isolated process with the test-case input on standard input.
   2. Run every configured repetition under the test case's shared execution
      budget.
   3. Stop with an execution verdict when the program exceeds a limit, crashes,
      or exits abnormally.
   4. For a normal exit, compare the complete bounded standard output with the
      expected-output file.
   5. Record the case result. Continue only when the verdict is `AC`.
5. Return `AC` only when every test case and every configured repetition is
   accepted.

The first non-`AC` case decides a real submission. Later cases do not run and
receive no result. This includes `PE`: a presentation error is not accepted by
the default validator.

The validator does not inspect standard error, source code, execution time, or
memory usage to decide output correctness. Those values belong to execution
and diagnostics. It compares only the contestant's standard-output bytes with
the expected-output bytes.

## 2. Configuring a problem

Every problem stores one of three immutable validation strategies, chosen when
the problem is created and never changed afterward:

| Strategy | Package `validator_type` | How a case is judged |
| --- | --- | --- |
| `STANDARD` | `standard` | NOCA compares the output with the expected output through its built-in comparator. |
| `OUTPUT_CHECKER` | `checker` | The contestant runs normally, then the problem's checker receives the completed output and decides the verdict. |
| `INTERACTIVE` | `interactive` | The contestant and the validator run concurrently, connected through their standard streams. |

The Web and Arena problem choosers offer the **Standard** card next to **Output
checker** and **Interactive**. Web and Arena enforce strategy immutability in
`problems.validator_type` / `arena_problems.validator_type`: creation and import
state the strategy explicitly, and both the update services and a `before_flush`
ORM guard refuse every attempt to change it (see
[SHARED_SERVICES.md](../SHARED_SERVICES.md), `validator_type_guard.py`).
Switching strategies requires creating a new problem. Packages always create a
new problem; no flow applies a package to an existing one (the rule that such a
flow must refuse a different `validator_type` is tracked in #386 and recorded in
"Imports always create a new problem" in
[PROBLEM_PACKAGE_FORMAT.md](../PROBLEM_PACKAGE_FORMAT.md)).

The token validator has no source file, language, compile step, runtime, or
validator-specific setting. A problem uses this path only when its stored
validation strategy is `standard` — never merely because it holds no validator
source. A problem stored as `interactive` or `checker` whose source was removed
is *not* judged by the token comparator; it is refused as non-judgeable until an
active `VALID` revision exists.

Each test case must contain both of these files:

- an input file, which Autojudge writes to the contestant's standard input;
- an expected-output file, which Autojudge compares with the contestant's
  standard output.

An expected-output file is mandatory, but it may be empty. A present, empty
file means that the correct answer has no tokens. A missing file is invalid
judge data: submission preflight blocks it, or a queued judgment that reaches
the worker fails internally. It is not treated as an empty answer or as
contestant `WA`.

Standard problems require at least one test case before they can be enabled in
Arena or accept submissions in either domain. Removing the last test case of an
enabled Arena problem disables the problem in the same transaction
(`arena/services/problem_auto_disable.py`).

Standard problems may mark test cases as sample or secret. A sample case shows
its input and expected output to contestants. A secret case remains available
only to authorized staff and Autojudge. An optional explanation can document
why a sample has its expected output.

## 3. Test-case storage, packaging, and rejudging

NOCA treats test-case input and expected output as UTF-8 text at every authoring
and import boundary. It stores each standard case as a numbered pair under the
configured test-case root.

| Data | Problem package member | Stored case file | Judging role |
| --- | --- | --- | --- |
| Input | `in/0001.in` | `001.in` | Written to contestant stdin |
| Expected output | `out/0001.out` | `001.out` | Compared with contestant stdout by `compare_output()` |

On disk, the number is the zero-padded, one-based ordinal (`001.in`, `001.out`).
Autojudge loads cases in ordinal order and refuses a set with no input files or
an input without its matching output.

When NOCA saves or imports a test case, it converts CRLF and lone CR line
endings to LF. Autojudge repeats this normalization while loading legacy files.
Empty content and empty lines are preserved; NOCA does not trim test-case
content at the storage boundary.

### Package representation and backups

A full standard problem package declares `"validator_type": "standard"` and
`"custom_validator": null` in `problem.json`, contains no `validator/` members,
and carries every case as matched `in/0001.in` and `out/0001.out` members. A
public package carries only sample pairs. Package imports also accept `.sol`
and `.ans` as output suffixes and remap source ordinals into a contiguous
sequence. Legacy version 1 packages map to `standard` when they declare no
`custom_validator` (and to `interactive` otherwise); versions 2 through 6
require explicit `validator_type` alignment. `scripts/build_pkg.py` builds
standard packages from a problem directory; see
[BUILD_PKG.readme.md](../../scripts/BUILD_PKG.readme.md) and the
[test-case package contract](../PROBLEM_PACKAGE_FORMAT.md#test-cases).

Contest backups carry all standard test cases, expected outputs, and Contest
submission test results. See
[CONTEST_BACKUP_FORMAT.md](../CONTEST_BACKUP_FORMAT.md).

### Test-case changes and rejudging

Editing, adding, removing, or reordering test cases does not alter completed
judgments, disable the problem (except removing the last test case of an enabled
Arena problem via `arena/services/problem_auto_disable.py`), or automatically
requeue submissions. An administrator or problem owner who wants existing
submissions evaluated against the updated cases must request a full rejudge.

At dispatch, Autojudge loads one coherent, ordered, job-local copy of every
input and expected output (`load_test_case_snapshot`, see
[ARCHITECTURE_AUTOJUDGE.md](../ARCHITECTURE_AUTOJUDGE.md#job-local-test-case-snapshot)).
A queued job that has not been dispatched uses the latest published cases; a
running job keeps its copy so a concurrent edit never mixes old and new files.
The snapshot is read under `FOR KEY SHARE` on the problem row, refuses a problem
whose edit journal is unresolved, and is destroyed when the job ends. NOCA keeps
no historical test-case revisions.

In Arena:

- **Rejudge prompt and action.** On a problem with submissions, the judgment
  data pages say that a rejudge is needed and offer **Rejudge all**
  (`arena_admin_problem_rejudge_all`). It requires current-password
  confirmation, applies a per-problem cooldown, and writes an audit row. It
  supersedes the judgment of every settled submission and queues a fresh one,
  skipping submissions still being judged (checked after the submission rows are
  locked, so a bulk request waiting on an individual rejudge skips the judgment
  queued by that rejudge).
- **Completed results keep their history.** `arena_submission_test_results`
  stores `test_case_ordinal` (the case's ordinal in the snapshot the judgment
  ran) and sets `test_case_id` to `ON DELETE SET NULL`. Deleting, replacing, or
  reordering cases neither removes nor relabels completed results, and a case
  deleted while a job runs still records its row with a `NULL` case ID and
  counts as secret.
- **Expected-output diffs only from unchanged data.** Each judgment records
  `test_data_generation`, the problem's `artifact_generation` in its snapshot.
  A `WA` or `PE` expected-output diff is built only while that generation still
  equals the problem's current generation and the case still exists at the
  judged ordinal; otherwise the page shows only the contestant's output with a
  note.
- **Judgments from before revision `202611250001`** were backfilled with their
  case's ordinal and their problem's generation at the upgrade.

In Contest, judgment-data edits are accepted only before the contest starts.
Fixing judging data at any time, with a mandatory full rejudge, is tracked in
#389.

## 4. The comparison algorithm

The comparator uses raw bytes. It does not decode contestant output, apply
Unicode normalization, fold letter case, parse numbers, or call a locale-aware
comparison function.

It applies the following checks in order:

1. Return `AC` when contestant output and expected output are byte-identical.
2. Normalize line endings and trailing whitespace in both outputs. Return `AC`
   when the normalized byte strings match.
3. Split both outputs into whitespace-delimited tokens. Return `PE` when the
   token sequences are byte-identical.
4. Return `WA` when the token sequences differ.

The order matters. A result accepted by an earlier check never reaches a later
one. In particular, token equality alone does not always produce `AC`.

The comparison function has a strict internal mode in which only an exact byte
match is `AC` and every difference is `WA`. The current submission runner never
selects that mode, and problem authors cannot configure it. All standard
judgments use the four-step behavior documented here.

### Exact-byte comparison

The first check is deliberately simple. Every byte, including whitespace and
line endings, must occur at the same position in both outputs.

This fast path returns `AC` immediately. The remaining checks exist only to
classify outputs that are not exact matches.

### Line and trailing-whitespace normalization

The second check accepts common differences at the ends of lines without
changing the content or indentation at the start and middle of a line.

For each output, the comparator:

1. Splits lines at LF, CR, or CRLF boundaries.
2. Removes trailing ASCII whitespace from every line.
3. Removes trailing lines that are empty after that trimming.
4. Joins the remaining lines with LF.

This normalization means that the following differences are accepted as `AC`:

- LF, CRLF, or CR line endings;
- a missing or present final line ending;
- spaces or tabs after the last non-whitespace byte on a line;
- blank or whitespace-only lines after the last content line.

The normalization does not remove leading whitespace, collapse whitespace
between tokens, reorder lines, or change any non-whitespace byte. A difference
in one of those positions proceeds to token comparison.

### Token comparison

The third check determines whether the answer is textually correct but has a
different whitespace structure. A token is a maximal non-whitespace byte
sequence.

Tokenization recognizes exactly these ASCII whitespace bytes as delimiters:

- horizontal tab (`0x09`);
- line feed (`0x0a`);
- vertical tab (`0x0b`);
- form feed (`0x0c`);
- carriage return (`0x0d`);
- space (`0x20`).

One or more consecutive delimiter bytes form one separator. Leading and
trailing whitespace creates no empty token. All other bytes remain part of a
token.

Token sequences must have the same length, values, and order. Comparison is
case-sensitive and byte-for-byte. Therefore:

- `YES` and `yes` are different tokens;
- `1`, `01`, `1.0`, and `1.00` are different tokens;
- `1 2 3` and `3 2 1` have different token order;
- an extra or missing token produces a different sequence.

The default validator has no floating-point tolerance. A problem that expects
a numeric value must define the exact accepted textual token in each expected
output. The [output-checker strategy](OUTPUT_CHECKER_VALIDATOR.md) exists for
problems that need numeric tolerances, case-insensitive matching, unordered
answers, or multiple semantically valid constructions.

### Reference solutions

`sample_question/token_validator/` contains a complete standard problem (`in/`
and `out/` cases plus `main.<ext>` solutions across supported languages) for
end-to-end testing of the default token comparator.

### Examples

The following examples use expected output `10 20` followed by LF. They show
which comparison stage decides each result.

| Contestant output | Verdict | Reason |
| --- | --- | --- |
| `10 20` followed by LF | `AC` | Exact byte match. |
| `10 20` followed by CRLF | `AC` | Only the newline representation differs. |
| `10 20   ` followed by LF and blank lines | `AC` | Only trailing whitespace differs. |
| `10     20` followed by LF | `PE` | Tokens match, but internal spacing differs. |
| A leading space followed by `10 20` and LF | `PE` | Tokens match, but leading spacing differs. |
| `20 10` followed by LF | `WA` | Token order differs. |
| `10 20 30` followed by LF | `WA` | The contestant printed an extra token. |
| `10 020` followed by LF | `WA` | Numeric-looking tokens are still raw bytes. |

For an empty expected-output file, empty contestant output is an exact `AC`.
Whitespace-only contestant output is also `AC` because trailing-whitespace
normalization reduces both sides to the same empty byte string. Any
non-whitespace token produces `WA`.

## 5. Verdicts and precedence

Output comparison can produce only `AC`, `PE`, or `WA`. Compile, sandbox, and
resource failures are classified before the comparator runs.

The relevant outcomes are:

- `CE`: the source did not compile, so no test case ran.
- `TLE`: the contestant exceeded its execution-time budget.
- `MLE`: the contestant exceeded its memory limit.
- `OLE`: standard output reached the effective output ceiling.
- `RE`: the contestant exited abnormally, crashed, or was terminated by a
  runtime signal.
- `WA`: the contestant's token sequence differed from the expected sequence.
- `PE`: the tokens matched, but non-tolerated whitespace differed.
- `AC`: execution succeeded, and the output passed the exact or normalized
  comparison.

The effective stdout ceiling is the smaller of the problem or per-language
limit and Autojudge's global hard ceiling. When output reaches that ceiling,
Autojudge returns `OLE` without asking the token validator to compare a
truncated prefix.

Likewise, `TLE`, `MLE`, and `RE` are execution results. Output that happens to
match before one of those failures does not override the failure.

### Verdict precedence

Within one test case, compilation and execution limits are evaluated before
output comparison runs:

| Situation | Comparator runs? | Verdict / outcome |
| --- | --- | --- |
| Contestant fails to compile | No | `CE` |
| Shared time budget exceeded on any repetition | No | `TLE` |
| Contestant exceeds cgroup memory limit | No | `MLE` |
| Contestant stdout reaches effective output ceiling | No | `OLE` |
| Contestant crashes, exits non-zero, or is killed by a signal | No | `RE` |
| Normal exit `0`, exact or normalized byte match | Yes | `AC` |
| Normal exit `0`, identical token sequence, different non-tolerated whitespace | Yes | `PE` |
| Normal exit `0`, token sequences differ | Yes | `WA` |
| Missing test case, snapshot error, or unrecovered worker/container failure | No | Internal failure (retry/hold or `FAILED`), never a contestant verdict |

## 6. Repetitions and related workflows

A standard problem can configure multiple repetitions for a language. The
current token-validator path executes and compares every repetition
independently.

For one test case, Autojudge:

1. Starts with the effective time budget for that case: the stored per-run time
   limit multiplied by the repetition count.
2. Runs the contestant up to the configured repetition count.
3. Subtracts each observed run time from the remaining shared budget.
4. Stops immediately when a repetition is not `AC` or no time remains.
5. Reports total wall time and peak memory, output, and process usage across the
   repetitions that ran.

Because the budget is shared rather than re-imposed per run, a slow repetition
borrows from a fast one: `TLE` means the *average* run exceeded the stored limit,
not that a single one did.

Every repetition must therefore produce accepted output. Nondeterministic code
that prints a wrong or differently formatted answer on any repetition fails the
case.

The surrounding workflows use the same comparator with different traversal
goals:

- Real Contest and Arena submissions stop at the first non-`AC` test case.
- Standard solution tests run every test case so judges and administrators can
  inspect the complete non-scoring result set.
- Profiling and Auto-Limit require every repetition and every case to be `AC`;
  a different verdict rejects the reference implementation instead of
  publishing calculated limits.
- Rejudging and recovered jobs use the same comparison rules as a new judgment.

## 7. Limits, isolation, and container lifecycle

The token validator does not execute as a separate process, so it has no
validator-specific time, memory, process, or output limit. It is a pure
in-worker comparison over already bounded byte strings.

### Enforced limits on the contestant

| Limit | Enforced by | Effect |
| --- | --- | --- |
| Problem **time limit** (shared across repetitions) | `isolate` `--time` / `--wall-time` | Remaining budget exhausted → `TLE` |
| Problem **memory limit** | `isolate` `--cg-mem` | Contestant OOM-kill → `MLE` |
| Problem **PIDs limit** | `isolate` `--processes` | Fork bomb / excess processes killed → `RE` |
| Problem **output limit** (`min(output_limit_in_bytes, NOCA_JUDGE_OUTPUT_LIMIT_BYTES)`) | Runner stdout byte cap (default problem limit 64 KiB, global ceiling 64 MB) | Truncated read aborted → `OLE` |
| Network | Docker `network_mode` (`none` in production) | No network access |
| Container memory / PIDs backstop | Docker `mem_limit` / `pids_limit` (`NOCA_JUDGE_CONTAINER_MEM_LIMIT_MB` default 512 MB, `NOCA_JUDGE_CONTAINER_PID_LIMIT` default 256 PIDs) | Hard ceiling above problem limits |

### Container lifecycle and reuse

Each run is network-disabled and executes through `isolate`:

- A judgment acquires one run container for the contestant and copies the
  judgment-local compiled artifact into it once.
- Autojudge resets the sandbox artifacts before each repetition, so a test case
  cannot depend on files or process state created by an earlier repetition or
  case.
- The container is reused across cases while execution proceeds normally.
- If a recoverable `isolate` runtime error occurs, Autojudge destroys the
  container, acquires a fresh one, and retries the current case once.
- The container is destroyed when the judgment ends and never returns to the
  warm pool or serves another judgment.

Standard error is bounded and may be retained for diagnostics, but it never
participates in token comparison. Writing the correct answer to standard error
instead of standard output produces `WA` when standard output lacks the
expected tokens.

## 8. Failure handling and retries

NOCA separates contestant outcomes from judge-side failures. A missing case,
missing expected-output file, unresolved edit journal, filesystem/database
mismatch, or failure to acquire a run container is an internal judgment failure,
not contestant `WA`, `RE`, or `CE`.

When Autojudge recognizes a recoverable `isolate` runtime failure, it destroys
the affected container, acquires another one, and retries the current test case
once. The retry reruns every configured repetition for that case. A repeated or
unrecoverable worker or infrastructure failure follows the domain's operational
failure path: Web Contest and Arena judgments go through bounded retry and
operator hold without a contestant verdict, while solution tests and profiling
runs are marked `FAILED`, with detailed diagnostics left in operator logs.

Queue reconciliation and stale-job recovery may dispatch the judgment again.
Attempt-token fences (`FOR UPDATE` claim checks) prevent an older worker attempt
from overwriting results owned by a replacement attempt. Retrying infrastructure
work never changes the comparison policy.

## 9. Persistence, diagnostics, and visibility

The judge stores enough bounded data to explain execution and comparison
outcomes without treating diagnostic excerpts as the authoritative output used
for comparison. The comparator reads the complete output up to the effective
output ceiling; persisted excerpts are capped separately.

### Stored records and excerpt caps

- **Contest submissions (`submission_test_results`):** stores one row per
  executed test case up to and including the stopping case (verdict, ordinal,
  wall time, memory, output bytes, peak PIDs, exit code, exit signal, and
  bounded stdout/stderr excerpts).
- **Arena submissions (`arena_submission_test_results`):** stores a row only
  for the stopping non-`AC` case (an accepted standard Arena submission stores
  no per-case result rows), along with `test_case_ordinal` and `test_case_id`
  (`ON DELETE SET NULL`).
- **Solution tests (`solution_test_case_results`):** stores one row for every
  test case, including bounded input, expected-output, and contestant-output
  snapshots capped at **10 KiB** per field.

For submission results, contestant stdout excerpts are capped at
`NOCA_JUDGE_STDOUT_EXCERPT_BYTES` (default **8 KiB**) and stderr excerpts at
`NOCA_JUDGE_STDERR_EXCERPT_BYTES` (default **4 KiB**). Before storing any
excerpt in a PostgreSQL text column, NOCA applies the byte cap, decodes as
UTF-8 with replacement (`U+FFFD`), and removes NUL characters (`U+0000`).

### Diagnostics history

Alongside per-case results, NOCA records per-dispatch and per-case execution
timing in the shared [judge diagnostics history](../JUDGE_DIAGNOSTICS.md).
Standard dispatches carry `judge_mode = 'standard'`. On the Web Contest
submission review page, Uberadmins, contest admins, and judges see the
diagnostics history; on the Arena submission detail page, only Arena admins see
it.

### Diagnostic visibility

- **Contest:** Uberadmins, contest admins, and judges see compiler output,
  per-case results, excerpts, and diagnostics history on the submission review
  page. Contest teams do not have access to per-case excerpts or diffs.
- **Arena:** the submitter, Arena admins, an authorized teacher viewing a
  submission in its class-report context, and a similarity reviewer see the
  verdict, measurements, and bounded excerpts of the stopping case. For `WA`
  and `PE`, an expected-output diff is shown only when the judgment's
  `test_data_generation` still matches the problem's current generation and the
  case still exists at the judged ordinal.

## 10. Limits and constants at a glance

| Thing | Value |
| --- | --- |
| Validation strategy | `STANDARD` (`validator_type = "standard"`, `custom_validator = null`) |
| Validator source | None (built-in `compare_output()` in worker) |
| Test cases required | At least **1** case, each with `.in` and mandatory `.out` (empty `.out` allowed) |
| Comparison input | Raw, bounded contestant stdout and expected-output bytes |
| Accepted tolerance | Line-ending differences (`LF`/`CRLF`/`CR`), trailing ASCII whitespace per line, trailing blank lines |
| Presentation error (`PE`) | Identical ordered ASCII-whitespace-delimited tokens with non-tolerated whitespace differences |
| Wrong answer (`WA`) | Different token value, count, case, spelling, or order (no numeric tolerance) |
| Contestant output ceiling | `min(output_limit_in_bytes, NOCA_JUDGE_OUTPUT_LIMIT_BYTES)` (default problem limit **64 KiB**, global ceiling **64 MB**) |
| Container backstops | Network disabled, `NOCA_JUDGE_CONTAINER_MEM_LIMIT_MB` (default **512 MB**), `NOCA_JUDGE_CONTAINER_PID_LIMIT` (default **256 PIDs**) |
| Submission stdout / stderr excerpt caps | `NOCA_JUDGE_STDOUT_EXCERPT_BYTES` (default **8 KiB**) / `NOCA_JUDGE_STDERR_EXCERPT_BYTES` (default **4 KiB**) |
| Solution-test snapshot cap | **10 KiB** per input, expected-output, and contestant-output field |
| Arena per-case result rows | Stored only for the stopping non-`AC` case |
| Dispatch history `judge_mode` | `standard` |

## 11. Scope and limits

These are outside the built-in token comparator:

- floating-point tolerance, case-insensitive comparison, unordered answers, or
  multiple valid constructions (use the
  [output-checker strategy](OUTPUT_CHECKER_VALIDATOR.md));
- concurrent two-way protocols (use the
  [interactive strategy](INTERACTIVE_VALIDATOR.md));
- configuring strict byte-only mode (`ignore_trailing_whitespace=False`) from
  the UI or package metadata. Whether a presentation error counts as accepted
  is a contest setting (`accept_pe`), not a problem setting;
- pinning a completed judgment to an immutable test-data revision;
- applying a package to an existing problem (#386).
