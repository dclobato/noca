# `build_pkg.py` — build a problem package from a directory

`scripts/build_pkg.py` turns a problem directory into a `full` problem package ZIP
that the Web and Arena importers accept. It writes format version 6, as described in
[PROBLEM_PACKAGE_FORMAT.md](../docs/PROBLEM_PACKAGE_FORMAT.md), for built-in
comparator, output-checker and interactive problems alike. Before reporting success, it
reads every package back with the importers' reader (`shared/services/problem_package`).

The `problemas` repository keeps a standalone copy of this script that runs without
NOCA installed. It generates the same packages but does not read them back.

## Running it

From a development checkout:

```bash
uv run python scripts/build_pkg.py -o packages path/to/problem [more/problems ...]
```

The script is also in the `arena` and `webapp` images, under `/app/scripts`. Mount
or copy the problem directories into the container and write the packages to a
mounted path:

```bash
docker compose exec arena python scripts/build_pkg.py -o /data/packages /data/problems/rodovia
```

Each package is written to `<out>/<directory name>.zip`, and the default output
directory is `./packages`. The script prints one summary line per package and any
warning from the reader. It exits with `1` and an `error:` line at the first
directory that cannot be packaged, or whose package the reader refuses.

## Source layout

All paths are relative to the problem directory.

| Path | Required | Purpose |
| --- | --- | --- |
| `statement.md` | yes | Statement. The title is its first `# ` heading, minus any `Problema:` prefix. |
| `tests/NN.in` | yes, at least one | Case inputs, numbered. |
| `tests/NN.out` (or `.sol`) | see below | Expected outputs. |
| `tests/NN.ref` | no | Private checker reference; output-checker problems only. |
| `tests/explanation/NN.txt` | no | Explanation of case `NN`. Outside interactive problems, it also makes the case public (a sample). A top-level `explanation/` folder is also read. |
| `checker.cpp` or `checker.py` | no | Makes the problem an output-checker problem. |
| `interactor.cpp` or `interactor.py` | no | Makes the problem an interactive problem. |
| `interaction/NN.txt` | no | Sample interaction transcript; interactive problems only. |
| `interaction/explanation/NN.txt` | no | Explanation shown below sample interaction `NN`. |
| `editorial.md` | no | Editorial. |
| `image.<ext>` | no | Statement illustration (`gif`, `png`, `jpg`, `jpeg` or `webp`). |
| `categ.txt` | no | Category names, one per line. |
| `author.txt`, `source.txt`, `license.txt` | no | One line each. |
| `difficulty.txt` | no | Expected difficulty from 0 to 10, written to the package multiplied by 10. |
| `release-policy.txt` | no | Editorial release policy: `never`, `always` or `after_ac`. |

The matching option (`--categories`, `--author`, `--source`, `--license`,
`--expected-difficulty`, `--release-policy`) overrides each optional file. Without
an author, `hide_author_show_source` is true, so the public page shows the source.
Without `release-policy.txt` the policy is `after_ac`, and without `categ.txt` the
category is `ad-hoc`.

## Built-in comparator problems

Without a validator source, every case needs `tests/NN.out` (or `.sol`), and every
output is packaged with `validator_type: "standard"`.

## Output-checker problems

A problem with several correct answers needs a checker: a program that NOCA runs
after the submission to decide the verdict. Put one of these in the problem directory:

| File | Language | Package member |
| --- | --- | --- |
| `checker.cpp` | `gcc-cpp23` | `validator/validator.cpp` |
| `checker.py` | `python3` | `validator/validator.py` |

The package then uses `validator_type: "checker"`.

- **Public cases need an output.** Their `out/NNNN.out` is the sample output shown
  on the problem page.
- **A secret case's `.out` stays out of the package.** NOCA would discard it. It may
  stay in the directory: `--output-limit auto` still counts it.
- **References are optional and private.** `tests/NN.ref` becomes
  `reference/NNNN.ref`, and the checker receives it as `/data/reference.out`. It is
  never shown to contestants, even for a sample case. Use it for precomputed data the
  checker needs, such as an official answer or an optimum.

The checker contract, with its files in `/data`, its exit codes (`0` AC, `1` WA,
`2` PE, `3` checker error) and its messages, is in
[OUTPUT_CHECKER_VALIDATOR.md](../docs/custom-validator/OUTPUT_CHECKER_VALIDATOR.md).
Test a checker against the official outputs, the reference solutions and invalid
answers before publishing the problem.

## Interactive problems

In an interactive problem, the contestant's program talks to an interactor that NOCA
runs alongside it. Put one of these in the problem directory:

| File | Language | Package member |
| --- | --- | --- |
| `interactor.cpp` | `gcc-cpp23` | `validator/validator.cpp` |
| `interactor.py` | `python3` | `validator/validator.py` |

The package then uses `validator_type: "interactive"`.

- **Cases are input-only.** A `tests/NN.out`, `.sol` or `.ref` is an error, because
  a version-6 interactive package cannot carry outputs.
- **There are no public cases.** The problem page shows sample interactions instead,
  so `sample_testcases` is empty. Explanations in `tests/explanation/` are still
  packaged with their secret cases.
- **Sample interactions** come from `interaction/NN.txt`, at most five, in numeric
  order. Each file is a transcript in the format of the admin pages: every line
  starts with `> ` (the interactor speaking) or `< ` (the contestant's program),
  including the space. A bare `> ` is an empty line. The optional
  `interaction/explanation/NN.txt` renders below the transcript with the same number.
  The package numbers them `interaction/001.interaction` (JSON) and
  `interaction/001.explain`, as NOCA's exports do.

```text
> 10
< 5
> >=
< 8
> <
```

The validator contract is in
[INTERACTIVE_VALIDATOR.md](../docs/custom-validator/INTERACTIVE_VALIDATOR.md).

## Refused directories

The script stops with an error for:

- more than one validator source (`checker.*` and `interactor.*` count together);
- a `.ref` file without a checker, or without a matching `.in`;
- a public case of a checker problem without an output;
- an output or reference file in an interactive problem;
- `interaction/` files without an interactor, a malformed transcript, more than five
  transcripts, or an interaction explanation without its transcript.

## Main options

| Option | Effect |
| --- | --- |
| `-o DIR` | Output directory (default `./packages`). |
| `--output-limit auto` | 1.5× the largest expected output in `tests/`, never below 65536 bytes. |
| `--output-limit N` | Fixed output limit in bytes (default 65536). |
| `--time-limit-ms N` | Time limit per case (default 1000). |
| `--memory-limit-kb N` | Memory limit (default 262144). |
| `--pids-limit N` | PID limit (default 64). |
| `--collection SLUG` | Arena collection the problem is filed under. |
| `--statement-language` | `pt` (default), `en` or `es`. |
| `--title`, `--notes`, `--color`, `--image-caption` | Metadata written to `problem.json` as given. |

Run `uv run python scripts/build_pkg.py --help` for the full list. The defaults come
from `shared/services/problem_package/constants.py`.

To check a package built elsewhere, use `scripts/validate_problem_package.py`. It
runs the same reader without building anything.
