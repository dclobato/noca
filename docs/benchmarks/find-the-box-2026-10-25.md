# Find the Box interactive evaluation benchmark

The current Docker socket adapter reduces the observed elapsed time of two
concurrent 2500-query evaluations by about 61%, and their combined worker
process CPU time by about 72%, relative to the adapter before #256. This
development-host experiment supports #345 under the #338 umbrella. It does
not measure PostgreSQL persistence or validate a production deployment.

## Method

The experiment runs the existing compilation, container pool, isolate, and
interactive replay pipeline with an in-memory diagnostic sink. All 24 complete
evaluations finish AC: 3192 case attempts, with no retries. The load solutions
execute 2500 queries per case, totaling 3,990,000 queries across their runs.

- Host: `bacuri.internal.lobato.org`, 12 logical CPUs, Python 3.14.4,
  Docker 29.8.2. Production reports four CPUs; these are not production timings.
- Fixtures: development Arena problem 352, UUID
  `170c23b4-197e-4581-8396-234ae0eb953b`, 133 cases, active C++23 validator.
  Input hashes match production problem 400 exactly. Validator text matches
  after newline normalization. The new submission sources have different
  hashes from the historical production submissions.
- Sources: the user's Python submission
  `2264f418-dbdf-478a-8377-f7b3b6ae0d4f` and C++23 submission
  `c14f6c5b-9930-4380-9171-c26290c3f82c`, plus the fast sources from the local
  imported EGOI package. The fast Python strategy is independently simulated
  over all cases: at most two queries per case, 233 total.
- Limits: 20000 ms, 1048576 KiB, 64 processes, 67108864 output bytes.
  The case watchdog is 300 s. Containers use the documented local AppArmor
  override, `unconfined`; pre-warming is disabled.
- Images: Python and C++23 compile/run images tagged `v24.0.0`. Exact image IDs,
  fixture hashes, settings, and script hashes are in the raw results.
- One batch per solution, bridge, and concurrency. A concurrent batch runs
  two copies of the same solution. Batches run sequentially after both user
  submissions finish. Code, fixtures, images, and instrumentation have identical
  hashes across all four conditions.
- Only `DockerExecEndpoint` changes: current source SHA-256
  `a8c383c398ff8d9c6ff35f2cd4b8a2943324a87859c8eaf98363d4626d965566`
  versus revision `be56d6598296aff98817615eb7cfc894600a5586`, the parent
  of `708016b6` (#256). This does not recreate the complete historical image.

The measured checkout is based on `c6d386450a4b9f116309ffd9a4072d6a570b076c`.
The later configuration correction raises the default reaper window to ten
minutes and validates its relation to the case watchdog. The benchmark has no
queue or reaper, and the case watchdog and its grace remain unchanged.

## Elapsed time

Times below are batch wall-clock seconds, including compilation and container
cleanup. With concurrency two, each batch completes two full evaluations.
Positive reduction means the current adapter is faster.

| Concurrent evaluations | Solution | Previous adapter | Current adapter | Reduction |
| --- | --- | ---: | ---: | ---: |
| 1 | Python, fast | 29.678 | 35.172 | -18.5% |
| 1 | Python, 2500 queries | 173.927 | 152.762 | 12.2% |
| 1 | C++23, fast | 22.791 | 33.262 | -45.9% |
| 1 | C++23, 2500 queries | 164.572 | 137.884 | 16.2% |
| 2 | Python, fast | 27.440 | 27.243 | 0.7% |
| 2 | Python, 2500 queries | 310.674 | 120.292 | 61.3% |
| 2 | C++23, fast | 25.701 | 25.378 | 1.3% |
| 2 | C++23, 2500 queries | 308.746 | 118.197 | 61.7% |

The fast serial runs are slower with the current adapter in this experiment.
Do not generalize the load-case speedup to low-query solutions or infer a
stable regression from one batch. Preparation time also varies: serial C++
preparation totals 12.112 s with the previous adapter and 17.385 s with the
current one in the load runs. Repetition and alternating run order would be
needed to estimate variance and distinguish warm-up or host effects.

## Worker process CPU time

CPU seconds cover the benchmark process and its threads for the whole batch.
They exclude the contestant, validator, and Docker daemon processes.

| Concurrent evaluations | Load solution | Previous CPU s | Current CPU s | Reduction |
| --- | --- | ---: | ---: | ---: |
| 1 | Python | 170.004 | 84.285 | 50.4% |
| 1 | C++23 | 163.784 | 80.937 | 50.6% |
| 2 | Python | 384.824 | 106.228 | 72.4% |
| 2 | C++23 | 382.522 | 105.424 | 72.4% |

For serial load evaluations, the measured interaction phase falls from
156.935 to 128.889 s in Python and from 147.670 to 113.354 s in C++23.
That phase includes protocol transport, program/validator processing, and
exit handling. It is not a measurement of pure transport overhead. Raw data
also separates compilation, acquisition, artifact setup, per-case preparation,
finalization, and disposal. The phase sums have been checked for double
counting. Recorded stdout volumes match the known 2500-query fixture workload
for every load case, independently of transcript truncation.

## Operational reference and recovery

The user's development submissions provide a separate operational reference:

| Language | Dispatch to completion | Largest case wall time | Creation to dispatch |
| --- | ---: | ---: | ---: |
| C++23 | 220.268921 s | 2191 ms | 0.348326 s |
| Python | 147.898878 s | 1488 ms | 150.277050 s |

These are different measures and execution conditions. Do not attribute the
difference between an operational evaluation and this memory-sink benchmark
entirely to database persistence or queueing.

Both concurrent load batches with the previous adapter exceed five minutes
while completing all cases. Queue recovery must therefore consider execution
progress. The separate renewal tests use real Valkey and a simulated clock to
validate 133 cases over 1330 s, recovery without progress, and ownership races.
The 11 Docker integration tests also pass with the documented host override.
The benchmark itself does not exercise a live reaper or the new renewal callback.

## Artifacts and remaining work

The [compressed raw JSON](find-the-box-2026-10-25.json.gz) contains all four
conditions, per-case measurements, fixture hashes, and operational references.
No test contents, submitted source code, or credentials are included. See the
[benchmark procedure](../../autojudge/docs/AUTOJUDGE_INFRA.md#interactive-performance-benchmark)
for the manifest and commands. The local fixture manifest used for these runs
is `/tmp/noca-find-the-box-352/manifest.json`.

The final validation with persisted queue, dispatch, and case histories remains
dependent on #339. Pure program CPU costs and PostgreSQL latency have not been
isolated here. No production configuration, code, queue, or service was changed;
validation of an eventual deployment remains separate.
