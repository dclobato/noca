# NOCA Similarity Module Architecture

This document describes the `similarity/` module: the engine that scores how
alike two submitted sources are, the Arena source that feeds it and stores
its results, and the worker that drives them. It covers the engine's contract, what the pinned Dolos CLI was
observed to do, the decisions built on those observations, how the engine
fails, and how results are published and kept consistent with the life cycle of
a problem set. Read [ARCHITECTURE.md](ARCHITECTURE.md) first for the
system overview.

Related references:
- [containers/BUILD.md](../containers/BUILD.md#the-similarity-image) for the
  image, the Dolos pin, and how to upgrade it
- [Dolos: running](https://dolos.ugent.be/docs/running.html) and
  [Dolos: algorithm](https://dolos.ugent.be/about/algorithm.html), the upstream
  documentation this contract was checked against

## Scope

The module is the first of three layers of the similarity report:

1. **Engine** (`similarity/`, this document): sources in, one score per
   participant pair and problem out.
2. **Aggregation**: pure functions that count, group and order those scores
   for a reader. Not part of this module: they live in
   `shared/services/similarity_reading/` and are described in
   [SHARED_SERVICES.md](SHARED_SERVICES.md#similarity_reading). See
   [Reading the results](#reading-the-results) for how the two meet.
3. **Source and presentation**: what selects submissions, stores results, and
   shows them. Specific to Arena or Web. The Arena source lives in this module
   (`similarity/arena_source/`); presentation doesn't.

The module delivers the engine, the contract a data source implements, the
Arena source with its result tables, and the worker: a polling loop with
presence, pause and a healthcheck, in an image that holds its Dolos
installation. See [The worker](#the-worker). The [last section](#not-delivered-yet)
lists what later work adds.

The score is a lead for a person to investigate. It measures structural
overlap between two programs; it isn't a probability of plagiarism and says
nothing about who copied from whom.

## Independence

The engine imports only the Python standard library and itself. It imports
nothing from `shared`, no database or Valkey client, and no application.
`tests/similarity/test_import_isolation.py` enforces all three, and also that
no identifier in the engine names a domain entity.

The `noca-similarity` package as a whole depends on `noca-shared`, because the
[Arena source](#arena-source) reads and writes the shared schema. The rule is
about direction: the source imports the engine, and the engine never imports the
source. The same test checks that the source imports only the standard library,
`similarity`, `shared` and SQLAlchemy, and never an application.

The vocabulary is neutral on purpose, so Arena and Web can share the engine:

| Term | Meaning | Arena | Web |
| --- | --- | --- | --- |
| Grouper | The unit whose submissions are compared with each other | Problem set | Contest |
| Participant | Who submitted; never compared with itself | Student | Team |
| Problem | What a source answers | Problem | Problem |
| Submission | One attempt | Submission | Submission |

Every identifier is an opaque `str`. The engine only compares identifiers, and
plain string comparison is the canonical order. A source must pass a stable
string form of each identifier.

## Public contract

Import from `similarity.engine`. The submodules are an implementation detail.

```python
result = await analyze(records, timeout_seconds=..., dolos_executable="dolos")
```

### Input

`records` is an iterable of `SourceRecord(grouper_id, participant_id,
problem_id, language_id, submission_id, source_code)`.

- Every identifier is a non-empty string.
- `submission_id` is unique across the whole input.
- `language_id` is the NOCA language key, such as `python3`.
- Every attempt handed over is compared. The engine applies no verdict filter,
  problem selection, score threshold, minimum-problem count or enrolment check;
  those belong to whoever reads the result.

`timeout_seconds` is required and has no default. It bounds each Dolos run,
and there is one run per grouper, problem and language. The caller owns the
value: the engine defines what happens when it's exceeded, and the worker will
choose the operational default.

### Output

`analyze` returns an `AnalysisResult`:

| Field | Content |
| --- | --- |
| `pairs` | One `PairScore` per grouper, problem and participant pair that has a comparison, ordered by those keys |
| `uncomparable_submission_ids` | Analyzed submissions that produced no fingerprint, sorted |
| `unsupported_submission_ids` | Submissions whose language has no parser, sorted |
| `engine` | `EngineInfo`: the Dolos version, the adapter version, and the effective Dolos parameters |

A `PairScore` carries `participant_low < participant_high`, the `score` in
`[0, 1]`, the two witnesses `submission_low` and `submission_high` (each
submitted by the participant on the same side), and their `language_id`.

Three outcomes stay distinct:

| Outcome | How it appears |
| --- | --- |
| Compared, nothing in common | A `PairScore` with `score == 0.0` |
| No comparison possible | No `PairScore` for that pair |
| Analysis failed | An exception; no result at all |

### How a pair's score is chosen

1. Supported records are split by `(grouper_id, problem_id, language_id)`.
   Sources of different groupers, problems or languages never meet.
2. Each group is one Dolos run. A group with fewer than two participants is
   skipped, since no pair can come out of it.
3. Within a run, every combination of two attempts by two different
   participants is a candidate. A participant is never compared with itself.
4. The highest-scoring candidate wins. Two participants with attempts in
   several common languages get the best candidate across all of them.
5. Equal maxima are broken by the smaller tuple `(submission_low,
   submission_high)`. This depends on the input alone, so the same input always
   names the same witnesses, in any order and on any run. The tie-break doesn't
   imply which attempt was submitted first.

### Languages

`similarity/engine/languages.py` holds the only map from a NOCA language key to
a Dolos parser. Dolos is always told the parser and never detects one.

The set of supported keys exists twice, on purpose. The engine may import only
the standard library and `similarity` (`tests/similarity/test_import_isolation.py`),
so it keeps its own map. Readers of the results that must know which attempts are
eligible, such as the Arena report when it computes typical sizes, cannot depend
on the worker package, so `shared/services/similarity_reading/languages.py`
exposes the same keys as `SUPPORTED_LANGUAGE_IDS`.
`test_supported_languages_match_the_engines_parser_map`
(`tests/similarity/test_supported_languages_parity.py`) fails if the two differ.

| NOCA `language_id` | Dolos parser |
| --- | --- |
| `python3` | `python` |
| `pypy3` | `python` |
| `gcc-c17` | `c` |
| `gcc-cpp23` | `cpp` |
| `c-sharp` | `c-sharp` |
| `java` | `java` |

Any other language is unsupported, even where Dolos ships a parser for it.
Those submissions are set aside and returned in `unsupported_submission_ids`
so a source can count them. Adding a language means adding it to the engine's map, to
`SUPPORTED_LANGUAGE_IDS` in `shared`, and to the contract tests.

### Engine identification

`EngineInfo` exists so a stored result can name what produced it:

- `dolos_version`: what the `dolos` executable reported.
- `adapter_version`: `ENGINE_ADAPTER_VERSION`, an integer starting at 1. Bump
  it whenever a change could alter a score, a witness, or the set of emitted
  pairs for the same input: the Dolos parameters, the uncomparable-source
  policy, the tie-break, or the language map.
- `parameters`: the effective Dolos configuration, by Dolos property name.

## The Dolos contract

Dolos (`@dodona/dolos`) is a Node CLI that parses sources with tree-sitter,
fingerprints the token stream, and reports how much of two files' fingerprints
coincide. Its documentation doesn't describe the CSV layout or its behaviour on
degenerate input, so the facts below were measured on **Dolos 2.9.3** and are
pinned by `tests/similarity/test_image_contract.py`, which runs inside the
image.

### Invocation

```text
dolos run --language <parser> --output-format csv --output-destination report \
    --kgram-length 23 --kgrams-in-window 17 s000000.src s000001.src ...
```

The engine passes exactly these options. It never passes a template file
(`--ignore`), a fingerprint-frequency limit (`--max-fingerprint-count`,
`--max-fingerprint-percentage`), a minimum similarity, a result limit, or
`--include-comments`.

The frequency limits matter most. They drop fingerprints that appear in many
files, which makes the score of two sources depend on what else was analyzed.
Without them the score is a function of the two sources alone: the contract
tests score the same pair alone, reordered, and surrounded by unrelated sources
and duplicates, and require identical scores and witnesses each time.

The Dolos help text says the percentage limit defaults to 0.9. It doesn't: the
option is unset unless passed, which is what each run's `metadata.csv` reports.

### Report

Dolos writes four CSV files. The engine reads three and ignores `kgrams.csv`.

| File | Read for | Columns used |
| --- | --- | --- |
| `metadata.csv` | The effective configuration | `property`, `value` |
| `files.csv` | Proof that each input was processed, and its fingerprint count | `id`, `ignored`, `path`, `amountOfKgrams` |
| `pairs.csv` | The scores | `leftFileId`, `leftFilePath`, `rightFileId`, `rightFilePath`, `similarity` |

`files.csv` also holds each source and its syntax tree, about 3 MB for 124
small files. It's read as a stream and those columns are dropped as they pass.
Nothing from a report is kept after the run.

Dolos 2.9.3 writes every file pair to `pairs.csv`, including pairs that score
zero. Its documentation describes a report with only the pairs that share a
fingerprint. The engine accepts both shapes: once `files.csv` proves every
input was processed, a pair missing from `pairs.csv` is zero.

### Validation

A report is accepted only when all of this holds. Anything else raises
`DolosOutputError` and the analysis fails.

- Each of the three files exists and has exactly the expected header.
- `metadata.csv` reports the fixed parameters, the requested language,
  `languageDetected` false, and no warning.
- `files.csv` lists every input file exactly once, lists no other file, marks
  none as ignored, and gives each a non-negative integer fingerprint count.
- Every row of `pairs.csv` references two known, different file ids whose paths
  agree with `files.csv`; no pair appears twice; every `similarity` is a finite
  number in `[0, 1]`.

### Normalization

The score is the fraction of fingerprints two files share, computed on the
syntax tree and not on the text. For each of the five languages, the contract
tests take a program and a copy with every identifier renamed, numeric and
string literals changed, comments added, and whitespace and blank lines
reflowed. The copy scores 1.0 against the original, and an unrelated program
scores below 0.3 against both.

Normalization is structural. A literal's value is ignored, but an escape
sequence inside a string is a syntax node: replacing `"\n"` with `"!"` in the
C++ fixture lowers the score to 0.95. Similarly, a docstring added to a Python
function adds a statement and lowers the score slightly. Present the score as a
structural metric, not as a share of identical lines.

### Degenerate sources

| Source | What Dolos does | What the engine does |
| --- | --- | --- |
| Empty, whitespace only, or comments only | Zero fingerprints, exit 0, no warning | Uncomparable |
| Too short to fill one fingerprint window, such as `print(1)` | Zero fingerprints | Uncomparable |
| Two identical sources of that kind | Scores them 0 | Uncomparable; no pair |
| Syntactically invalid | Parses what it can and fingerprints the recovered tree; reports no error | Compared like any other source |

**Sources without fingerprints are uncomparable.** Dolos scores such a source
zero against everything, an identical copy included. That zero isn't a
measurement, so the engine doesn't report it. The submission takes part in no
candidate and is listed in `uncomparable_submission_ids`. Two participants
whose only attempts in a common language are uncomparable get no pair, the
same as two participants with no common language. A participant with one empty
attempt and one real attempt is compared through the real one.

The alternative was to fail the whole analysis when any source has no
fingerprints. An empty or one-line attempt is routine in a beginner problem
set, so that would make most reports unavailable. The project owner chose the
uncomparable policy on 2026-10-13.

**Syntactically invalid sources are compared.** Dolos gives no signal that a
file failed to parse, so the engine can't tell such a file from a valid one.
The contract tests cut a program off two-thirds of the way through, append
unbalanced brackets, and require it to still score higher against its original
than against an unrelated program, in all five languages.

A submission in a group that's skipped for having a single participant is never
passed to Dolos, so it isn't classified and doesn't appear in
`uncomparable_submission_ids`.

### Version gate

`VALIDATED_DOLOS_VERSION` in `similarity/engine/dolos_runner.py` is `2.9.3`.
Before any source is written, the engine asks the executable for its version
and raises `DolosUnavailableError` on any other. A new Dolos or grammar release
can change scores, so an upgrade has to pass the contract tests first. The
steps are in [containers/BUILD.md](../containers/BUILD.md#the-similarity-image).

The engine never falls back to another similarity tool. When Dolos fails, the
analysis fails.

## Failures

An analysis returns a complete result or raises. It never returns a partial
result: runs are sequential, and the first failure aborts the call.

| Exception | Raised when |
| --- | --- |
| `InvalidInputError` | A record has an empty or non-string identifier, a submission id repeats, or the timeout isn't a positive finite number |
| `DolosUnavailableError` | The executable can't be started, doesn't report a version, or isn't the validated version |
| `DolosProcessError` | Dolos exits with a non-zero status, which includes a parser that can't load |
| `DolosTimeoutError` | A run exceeds `timeout_seconds`; the process is killed first |
| `DolosOutputError` | A report fails [validation](#validation) |

All five derive from `SimilarityEngineError`. A cancelled analysis raises
`asyncio.CancelledError` unchanged, after the same cleanup as a timeout.

Error messages are safe to log and to store. They carry counts, an exit
status, the parser name and internal file names. They never carry source text,
Dolos output, or a participant or submission identifier.

## Containment

- **No execution.** Dolos parses sources. Nothing submitted is compiled or run.
- **No shell.** Dolos is started with `asyncio.create_subprocess_exec` and an
  argument list, with standard input closed.
- **Internal names.** Each source is written as `s<index>.src`, named by its
  position in the run. No part of a source, participant or submission
  identifier reaches a command line or a path.
- **Private directory.** Each run gets its own directory from
  `tempfile.mkdtemp`, mode `0700`, used as the working directory and as the
  report destination. It's removed on success, failure, timeout and
  cancellation.
- **Process cleanup.** Dolos runs in its own process group, and the group is
  killed when the run ends, whether it succeeded, failed, timed out or was
  cancelled, before the directory is removed. The kill doesn't depend on Dolos
  itself still running: a descendant that outlives it and keeps its output open
  is a timeout, and dies with the group. A descendant that leaves the group
  (`setsid`) would escape; nothing in this layer contains that.
- **Executable path.** `dolos_executable` is resolved to an absolute path once,
  against the caller's directory and `PATH`, before the version probe. Every run
  starts in its own temporary directory, so a relative path would otherwise
  pass the probe and fail on the first run.
- **No output retained.** Dolos's standard error is discarded and its standard
  output is read only for the version line. Neither is logged or attached to an
  error, because nothing guarantees they are free of source text.
- **Local only.** No source leaves the machine. The contract tests run the
  container with no network.

## Data source protocol

`similarity/sources.py` defines `SimilaritySource`, the contract a data source
implements, and `PendingGrouper`. The [Arena source](#arena-source) is its first
implementation.

| Operation | Responsibility |
| --- | --- |
| `select_pending(limit)` | Return groupers that are final and have no published analysis, oldest first. A grouper whose analysis was published as failed isn't due again. |
| `load(pending)` | Return every submission of the grouper as `SourceRecord`s, whatever its verdict, language or author. |
| `publish_result(pending, result)` | Store a complete result atomically. |
| `publish_failure(pending, error)` | Record a failed analysis, with no pair. |

`PendingGrouper.generation` is an opaque identity of the state the grouper was
selected in. Both publish operations return `False`, and store nothing, when
the grouper is no longer in that generation. That's how a result computed
before a grouper was reopened and closed again is discarded instead of stored.

## Arena source

`similarity/arena_source/` implements `SimilaritySource` for Arena: groupers
are problem sets and participants are Arena users. It is the only part of the
package that knows a domain. It uses SQLAlchemy Core over the shared schema and
imports nothing from the `arena` application; `test_import_isolation.py`
enforces that, and that the engine never imports the source.

```python
from similarity.arena_source import ArenaSimilaritySource

source = ArenaSimilaritySource(engine)          # an AsyncEngine on the Arena schema
for pending in await source.select_pending(limit=1):
    records = await source.load(pending)
    try:
        result = await analyze(records, ...)
    except SimilarityEngineError as error:
        await source.publish_failure(pending, error)
    else:
        await source.publish_result(pending, result)
```

The source has no loop, configuration or entry point; the worker that drives it
is later work.

### What is due

Pending work lives in PostgreSQL alone. A problem set is due while all of these
hold, and nothing is queued anywhere:

- its deadline has passed;
- its membership is frozen and its snapshot is recorded. That is the exact
  complement of what `snapshot_due_problem_sets` still has to do: the set has
  membership history, or has no live membership to record;
- it has no row in `arena_similarity_runs`, completed or failed.

Sets are returned oldest deadline first, then by id. A set that closed while the
worker was down, or before the worker was ever deployed, is found by the same
query.

### Closure identity

A set is analysed once per closure, and "the deadline has passed" doesn't
identify one. The closure identity is built from three values read from the
database:

| Part | Changes when |
| --- | --- |
| `arena_problem_sets.closure_generation` | An administrator reopens the set. It is incremented in the transaction that discards the snapshots, the only place a closure ends. |
| `arena_problem_sets.membership_frozen_at` | The set is frozen at another instant. |
| Digest of the frozen composition | A problem of the membership snapshot is purged. |

The counter is what makes the identity sound. Existing data can't prove two
closures apart: an empty set has no membership row to tell them apart, and
nothing forces two freezes to happen at different instants.

`PendingGrouper.generation` is the closure identity followed by a token unique
to the selection that produced it. `closure_identity()` returns the first part.
The token binds a publication to one load: selecting a set again yields a new
`PendingGrouper`, and loading it replaces what an older, unpublished selection
loaded. A result or failure that arrives later for the older selection finds no
load of its own and is refused. So an analysis that was superseded can never be
published against another load's submissions, and nothing has to be cancelled
explicitly.

### What is loaded

`load` returns one record per submission that is tied to the set
(`problem_set_id`) and answers a problem of the frozen composition that still
exists. Private submissions, submissions tied to another set, and submissions
to a problem outside the composition are left out. Neither the verdict nor the
submitter's enrolment is consulted, and submissions in languages without a
parser are loaded too: the engine sets them aside and their count is stored.

The closure, the submissions and a digest of their identity (`id`, user,
problem, language, `source_hash`) are read in one `REPEATABLE READ`, read-only
transaction. It ends before `load` returns, so no lock is held while Dolos runs.

A purged problem is unavailable, not a zero. Its membership snapshot row keeps
its historical key with `problem_id` NULL, it contributes no record, and it has
no pair rows.

### Result tables

Both tables are defined in `shared/db_schema/arena/arena_similarity.py`.

| Table | One row per | Holds |
| --- | --- | --- |
| `arena_similarity_runs` | Problem set | `status` (`completed` or `failed`), the closure identity, `membership_frozen_at`, when the load and the publication happened, the Dolos version, adapter version and parameters, the counts of analysed, unsupported and uncomparable submissions, and the failure code and message |
| `arena_similarity_pairs` | Problem set, problem and pair of users | The raw score and the two witness submissions |

Constraints carry what a row alone can prove: one run per set, a completed run
has engine information and no failure fields, a failed run has a failure code,
the score is in `[0, 1]` (which also rejects NaN and infinity on PostgreSQL),
the two users differ and are in code-point order (`COLLATE "C"`, PostgreSQL
only), a pair is unique per set, problem and pair, and its problem belongs to
the set's frozen composition. Every foreign key cascades.

That each witness belongs to the participant on its side, to the problem and to
the set, and is written in the pair's supported language, is checked at
publication rather than by a composite foreign key. Such a key would need a new
unique index on `arena_submissions`, the busiest Arena table, and would meet
that table's `problem_set_id ... SET NULL`.

A reader tells four situations apart:

| State | What is stored |
| --- | --- |
| Not analysed yet | No run row |
| Analysis failed | A `failed` run and no pair |
| Analysed | A `completed` run, possibly with no pair at all |
| Problem purged | The membership snapshot row has `problem_id` NULL and the problem has no pair |

No source code, syntax tree, or aggregate is stored. Enrolment is never
consulted when writing: a reader projects the pairs onto the current roster, so
removing or reinstating a student changes neither table and needs no new
analysis.

Autovacuum keeps its defaults. A run and its pairs are written once per closure
and deleted only by rare administrative events; no loop updates or prunes them.

### Reading the results

Nothing in this module aggregates. A reader loads the pairs of a completed run
and hands them to `shared.services.similarity_reading.read_similarity`, which
counts how often each pair reaches a threshold across the selected problems,
forms the groups, and returns the per-problem matrices with their medians. The
package can't import the engine (`noca-similarity` depends on `noca-shared`,
not the reverse), so it defines its own input type with the engine's field
names, and a test keeps the two aligned.

| Reader needs | Comes from |
| --- | --- |
| `PairScoreInput` | A row of `arena_similarity_pairs`: `problem_id`, `user_low_id`, `user_high_id`, `score`, `submission_low_id`, `submission_high_id`. It is `PairScore` without the grouper, which is the one set being read, and without the language |
| `Participant` | The current roster, queried by the reader on every read. Pairs of anyone else are dropped by the projection, not deleted |
| `Problem` | The set's membership snapshot rows. A purged problem keeps its `snapshot_problem_key` while `problem_id` is NULL: the reader passes that key with `available=False` and gets a problem with no cells and no statistics instead of a row of zeros |
| `AttemptSize` | `source_size_bytes` of every eligible attempt, not only the witnesses |

A pair absent from the table is passed as nothing at all and comes back as
"no comparison"; a stored zero comes back as a compared pair with score 0.
The library's tests are `tests/shared/test_similarity_reading_*.py`; they use
hand-built scores and need neither Dolos nor a database.

### Authorized queries and evidence (Arena)

`arena/services/similarity_report/` and `arena/routes/problem_sets_similarity.py`
are the third layer. Every request re-authenticates, requires
`set.class_id == class_id` (admins included), the class teacher or an admin and
an elapsed deadline, and reads the stored results; nothing is computed,
persisted or queued. The roster is read once per response and is the universe of
that response: pairs and attempt sizes do not depend on enrolment, are loaded
whole and narrowed in Python to that roster, so a concurrent change of
enrolment cannot make participants, medians, sizes and groups disagree.

| Stored situation | Report state |
| --- | --- |
| No frozen composition or no run (or a run for another freeze) | awaiting analysis |
| `failed` run | unavailable (no pair is read) |
| `completed` run, no stored pair | empty |
| `completed` run with pairs | available |
| Problem purged (`problem_id` NULL) | listed unavailable, no cells, no statistics |

A pair opens exactly the two witnesses its row points at. Both must belong to
the set, the pair's problem and the participant they are stored for, in the same
supported language, and both participants must be active now; any failure is a
404 and nothing is shown partially. The submission detail, source download and
feedback forms accept `back_context=similarity_pair` only after the same
resolver confirms the submission is one of the two witnesses of the stored pair,
so an old URL cannot reopen the evidence of a student who left the roster or of
a reopened list. The similarity origin grants nothing the viewer did not already
have; it only chooses the return link.

The teacher/admin guide at `/help/similarity` explains these results with
fictional examples. It uses the real reader and pair-diff functions for its
structural examples; displayed source scores are labelled illustrative and
never invoke Dolos. The report and pair screen link to the guide. Its handler
checks authentication and role explicitly, since the Help prefix bypasses the
global authentication gate. See the [Arena route reference](../arena/docs/ROUTES.md#help-arenarouteshelppy).

### Publication

`publish_result` first checks the result against what was loaded, without the
database: every pair belongs to the set and to an available problem, is in
canonical order, appears once, has a finite score in `[0, 1]`, and names two
loaded witnesses of the right participants, problem and supported language;
the unsupported and uncomparable lists name loaded submissions once each. A
result that fails raises `InvalidAnalysisResultError`: it is a breach of the
engine contract, not a stale analysis, so nothing is stored and the set stays
due.

It then opens one short transaction:

1. Take the `arena:derived-data` advisory lock. Reopening, snapshotting,
   account deletion, problem purge and set deletion all take it first.
2. Lock the result's problems, then its users, with the lock a foreign-key
   check needs, in id order.
3. Lock the set row and read its closure again.
4. Stop, storing nothing, if the closure identity changed, a run already
   exists, or the digest of the set's submissions differs from the load's.
5. Lock the witness submissions, insert the run and every pair, and commit.

Problem, user, set is the order submission creation locks in. That is the one
writer that doesn't take the advisory lock, so matching it keeps the two from
deadlocking. The row locks are taken before any insert, so the foreign-key
checks find them already held.

`publish_failure` takes the same lock and makes the same closure and digest
checks, then stores a `failed` run with the error's class name and a message
reduced to one short line. Its unsupported count is derived from the loaded
submissions, since a failure returns no result to take it from; its
uncomparable count is zero, because that is only known once Dolos has run. A failure is recorded only for the closure and the
submissions that were analysed; if either changed, it says nothing about the
current closure and is dropped.

| Outcome | Returned or raised | Stored | Set afterwards |
| --- | --- | --- | --- |
| Result stored | `True` | Completed run and all pairs | Not due |
| Failure stored | `True` | Failed run, no pair | Not due; never retried |
| Closure or submissions changed, or the selection was superseded | `False` | Nothing | Due, as its current closure |
| Invalid result | `InvalidAnalysisResultError` | Nothing | Due |
| Database error or crash before commit | The error | Nothing | Due |

Nothing is persisted while an analysis runs, so there is no "processing" state
to clean up after a crash.

### Life cycle

| Event | Effect on the results |
| --- | --- |
| Reopen | `reopen_problem_set` deletes the pairs and the run in the transaction that discards the snapshots and increments `closure_generation`. The next closure makes the set due again. |
| Snapshot rewrite | `snapshot_problem_set` deletes the set's run before it writes new history, so a run never outlives the composition it describes. |
| Account deletion | The account's pairs go with its submissions and its user row, by cascade. The run stays; it holds only counts. |
| Problem purge | The problem's pairs go with its submissions and its row, by cascade. The membership snapshot keeps the problem marked unavailable. |
| Set deletion | The run and its pairs go with the set, by cascade. `delete_problem_set` takes the advisory lock first. |
| Enrolment change | None. |

Each of these either commits before a publication takes the advisory lock, in
which case the publication sees the change and stores nothing, or waits for the
publication to commit and then removes its rows. Neither order leaves a partial
result or an orphan row.

A completed run is complete only if no submission can join a closure after it
is recorded. Submission creation therefore decides acceptance after it holds the
set row lock, the same lock the snapshot writer freezes under: it refuses a
frozen set whatever its dates say and reads the clock again instead of trusting
a reading from before the wait. See
[the submission flow](DATA_FLOW_FROM_SUBMISSION_TO_VERDICT.md).

## Measurements

The reference experiment behind the report analyzed 35 participants, 8
problems and 727 Python submissions. `tests/similarity/synthetic.py` builds a
workload of that shape from a seed, and the contract tests run it in the image.

| Workload | Dolos runs | Pairs returned | Wall time | Peak memory, Dolos | Peak memory, Python |
| --- | --- | --- | --- | --- | --- |
| 35 participants, 8 problems, 727 submissions | 8 | 4,760 | 9.4 s | 189 MiB | 34 MiB |

Measured on 2026-10-13 on a developer machine, including the container's
start-up. These are observations, not a capacity target: there is none.

## Tests

| File | Runs | Covers |
| --- | --- | --- |
| `test_reduction.py` | Host | Maximum over attempts, self-pairs, canonical order, tie-break, zero maximum, uncomparable sources, cross-language merge, order independence |
| `test_dolos_output.py` | Host | Every validation rule, and dense versus sparse `pairs.csv` |
| `test_dolos_runner.py` | Host, fake Dolos | Arguments, private directory, cleanup on every exit path, timeout, cancellation, version gate, no output leak |
| `test_analysis.py` | Host, fake Dolos | Isolation across groupers, problems and languages; no partial result; determinism; input validation |
| `test_import_isolation.py` | Host | No application import, no driver and neutral vocabulary in the engine; the source protocol; what the Arena source may import |
| `test_image_contract.py` | Image, real Dolos | The five parsers, normalization, corpus invariance, degenerate sources, timeout, the synthetic workload, importing the Arena source |
| `test_image_parsers.py` | Image, real Node | Exactly the enabled parsers are compiled and loadable |
| `arena_source/test_selection_and_loading.py` | SQLite and PostgreSQL | What is due and in which order, old sets, missing snapshot, empty set, what is loaded and left out, purged problems, reopen then re-close |
| `arena_source/test_publication.py` | SQLite and PostgreSQL | Run and pairs together, a run with no pair, failed runs, every invalid result, crash and database error before commit, superseded selections, enrolment changes |
| `arena_source/test_lifecycle_postgresql.py` | PostgreSQL, two connections | Reopen, re-close, account deletion, purge and set deletion during the analysis and during the publication, in both lock orders; lock order against submission creation; the database constraints |
| `arena_source/test_arena_services_postgresql.py` | PostgreSQL | The real account deletion, purge, set deletion and reopen services against published results; the closure barrier of submission creation |

The engine's host tests use `tests/similarity/fake_dolos.py`, a stand-in that
writes reports in the Dolos 2.9.3 layout and can be told to crash, hang, or
misreport. They need no Node, PostgreSQL or Valkey.

The Arena source tests run no Dolos: they publish hand-built results so each
one isolates a transactional rule. The PostgreSQL ones follow the project's
"try, then skip" contract and need the test database at the migration head.

The image tests are marked `real_docker` and pipe records to
`python -m similarity.probe` inside `noca/similarity`:

```bash
./containers/build.sh similarity
NOCA_RUN_REAL_DOCKER_TESTS=1 uv run pytest -n 0 tests/similarity -m real_docker
```

`similarity.probe` is a diagnostic entry point. It reads a JSON array of
records on standard input and prints the result, or the typed failure, as
JSON. `python -m similarity.probe --selfcheck` analyzes a built-in pair for
each parser; the image build runs it.

The image builds only the parsers named in the engine language map. Before
native compilation, `containers/similarity/dolos/select_parsers.py` filters
the pinned parser package's build targets and eager imports together. The
runtime image test checks both the exported parser names and compiled native
modules, so unused parsers cannot silently return to the build. See
[the image build documentation](../containers/BUILD.md#the-similarity-image).

## The worker

`noca-similarity` (`similarity/worker.py`) is a single-replica process. It has
no HTTP surface and no queue: a list stays due in PostgreSQL until its result
is published, so a list closed while the worker was down, or before it was
deployed, is found by the same loop when the worker runs. Valkey carries
presence and the signed pause nudge only.

### Files

| File | Role |
| --- | --- |
| `loop.py` | The neutral polling loop. Standard library and `similarity` only. |
| `cooldown.py` | In-memory, bounded exponential holds. |
| `registry.py` | The one place sources are registered (`build_sources`). |
| `config.py`, `database.py` | Settings (`NOCA_SIMILARITY_*`) and the engine factory. |
| `healthcheck.py` | `python -m similarity.healthcheck`, the heartbeat-file probe. |
| `worker.py` | Startup, tasks, pause, bounded shutdown, console script. |

Adding the Web source means adding it to `registry.py`; the engine and the loop
do not change.

### One pass of the loop

1. Stop requested: leave. Paused: wait one second and check again; nothing is
   selected.
2. Rotate over the registered sources, starting after the one served last, and
   ask each for its due groupers (`select_pending`), skipping the ones held by
   the cooldown. The limit asked for is `1 + groupers held`, so a held grouper
   at the head of the order cannot hide the ones behind it.
3. Nothing due: wait one poll interval.
4. Announce the attempt (best-effort presence), then check stop and pause
   again. An attempt counts as started only once `load` is called, so a pause
   adopted while selecting starts nothing.
5. `load`, then `analyze`, then exactly one publish, all with the
   `PendingGrouper` of this selection. The object is never reused: a retry
   always begins from a new `select_pending`.

One grouper is processed at a time. A stop cancels the attempt in progress:
the engine kills the Dolos process group and removes its temporary directory
(see [Containment](#containment)), nothing is published and the list stays due.

### Outcomes

| What happened | What the loop does |
| --- | --- |
| Publication returns `True` | Release any hold, select again at once. |
| Publication returns `False` (stale) | No failure is published. The grouper is held for one poll interval and the ones behind it are served. |
| `analyze` raises a `SimilarityEngineError` | `publish_failure`: a final failed run, never retried. |
| `analyze` raises `DolosUnavailableError` | **Not** a failed run: nothing is published, the loop waits one poll interval. See the decision below. |
| `publish_result` raises `InvalidAnalysisResultError` | Logged at ERROR, never recorded as a failure, and the grouper is held for a doubling time (below). |
| `select_pending`, `load` or a publication raises anything else | Infrastructure error: logged by class name only, nothing is published, wait one poll interval; the list stays due. |
| An empty `load` | Not an error: the engine's empty result is published, or refused as stale. |

### Decisions

**An unavailable Dolos is not a failed analysis.** A failed run is final in this
version (a reopen is the only way to clear it), and a missing or wrong-version
executable is a property of the deployment, not of the list: a mistyped
`NOCA_SIMILARITY_DOLOS_EXECUTABLE` would otherwise mark every due list failed
for good within seconds. The worker also probes Dolos once at startup
(`similarity.engine.engine_version`) and refuses to start when it is
unavailable. The other typed engine failures (process, timeout, output,
invalid input) are properties of the list and are published as failed runs.

**An invalid engine result is retried with a doubling hold.**
`InvalidAnalysisResultError` is a breach of the engine contract: the source
stores nothing and the list stays due. The loop holds it for one poll interval,
doubling on every repeat up to one hour, in memory. It is not skipped for the
life of the process: a reopen and re-close, or a restart, may make the next
result valid, and one retry per hour costs little. The error class lives in
`similarity/sources.py` (the neutral contract) so the loop can catch it without
importing a source.

**Pause is durable.** The committed row in `arena_worker_pause_state` is read at
startup (a read error aborts the start: a worker that cannot tell whether it
was paused must not analyse) and again every
`NOCA_SIMILARITY_PAUSE_RECONCILE_SECONDS` on its own task, with or without
`NOCA_WORKER_COMMAND_SECRET`. The signed Valkey command only makes that read
immediate; a lost or forged one changes nothing. Pausing never interrupts an
analysis that has started: it finishes and publishes atomically.

**Valkey cannot stall the work.** The Valkey pool has no socket timeout, so the
worker bounds its own call on the work path (`publish_worker_last_job`, five
seconds, failure logged and ignored), reads the durable pause on a task that
never touches Valkey, and treats `worker_command_loop` as a nudge that may hang
without harming anything.

**Shutdown is bounded.** Sequential bounds, the worst case being their sum:
tasks get 5 s to end before they are cancelled and 1 s more to unwind,
retiring presence in Valkey 5 s, `ValkeyRuntime.stop()` 5 s (cancelling it also
cancels its health task), and `engine.dispose()` 5 s: 21 s. Every bound is a
real limit: a step that is cancelled and then unwinds slowly, or ignores the
cancellation, is abandoned instead of awaited. The Compose service sets
`stop_grace_period: 30s`; a test asserts the budget stays below it. Resources
are acquired inside one `try`/`finally`, so a startup failure, including the
pause read or the Dolos probe, runs the same cleanup.

**The timeout is per Dolos run.** `NOCA_SIMILARITY_ANALYSIS_TIMEOUT_SECONDS`
bounds one run (one problem and language of one list), as the engine defines
it; a list with many problems takes up to that per run.

### Logs

Each attempt logs one line: source name, grouper id, duration, number of
records, problems and pairs, and the outcome (`published`, `failed`, `stale`).
Engine failures log the engine's own message, which is free of source text
(see [Failures](#failures)). Any other exception is logged by class name only.
No log line carries source code, a participant id or a user name, and the
database engine is created with statement echo off and bound parameters hidden
at every log level.

### Dependencies on other workers

A list becomes due only after the rating worker's snapshot pass; without a
running rating worker nothing is ever due. Run one replica: a second worker
would analyse the same list twice. The older publication loses and nothing is
corrupted, but the work is wasted.

## Not delivered yet

The engine, its contract, the Arena source, the result tables, the worker, the
shared library that reads the results and the teacher interface
(`arena-similarity-report.js`, `arena-similarity-graph.js` and `noca-similarity-matrix.js` over the
authorized queries below, entered from the problem set report) are complete.
These belong to later work:

- **The Web source:** registering a second source in `registry.py`.
- **Retries of failed runs and several replicas:** a failed run is final and
  one replica is assumed; both need their own scope.
