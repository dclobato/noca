# Full Contest Backup Format (v10)

This document describes the portable ZIP archive produced by the Web
`contest_backup_service` when an uberadmin exports a whole contest, and how the
companion importer restores it faithfully.

The goal is **backup and faithful historical replay**: a finished contest is
serialized and later re-imported under a new name/slug with replay-relevant
rows, verdicts, timings, and timestamps written **verbatim**. Nothing is
re-judged.

This is distinct from the per-problem package importer
(`web/services/problem_service/importing.py`), which is intentionally lossy
(new balloon color, all cases become secret, no timestamps preserved, active
validator downgraded to a pending candidate). The backup path never reuses that
importer; it serializes DB metadata itself via SQLAlchemy Core and reuses the
per-problem package *file* layout only for bulky payload bytes.

## Archive layout

The archive uses the following fixed top-level members and one directory for
each problem; the layout is compatible across all supported versions.

```
contest-backup-<slug>-<YYYYMMDD-HHMMSS>.zip
├── manifest.json          format_version, exported_at, includes flags
│                          (include_password_hashes, include_media), lossless
│                          contest row, sites[], language_ids[], and
│                          problems[] map {original_id, ordinal, dir}
├── problems.json          per-problem DB metadata: problem row, test_cases[],
│                          language_limits[], sample_interactions[],
│                          custom_validator (or null), categories[] (names), dir
├── users.json             all ALL_CONTEST_ROLES users, verbatim ids.
│                          password_hash present only when chosen at export.
├── media.json             users_media rows (only when include_media chosen)
├── submissions.json       every submission row (source + hash + timings)
├── judgments.json         FULL judgment history (incl. SUPERSEDED/FAILED); each
│                          entry nests test_results, confirmations, overrides,
│                          interactive_attempts, and submission_judgment_audit
├── clarifications.json    every clarification row (incl. soft-hide fields and
│                          the requesting team's `answer_read_at` marker);
│                          `problem_id` is null for general, contest-wide ones
├── tasks.json             every staff task row
└── problems/<ordinal:03d>/  per-problem package payload from build_export_zip:
                             statement.md|pdf, in/NNN.in, out/NNN.out,
                             optional editorial.md, and other package members
                             (editorial, image, validator, and interactions are
                             restored from the lossless JSON rows)
```

Only the **statement** and **test-case input/output files** are read back from
the per-problem folder on import; every other value (image base64, validator
source, editorial Markdown, and sample-interaction transcripts) is restored from
the JSON rows.

## Serialization contract

Rows are stored as plain JSON objects keyed by column name. Round-tripping
through JSON only needs two special cases:

- `DateTime` columns are ISO-8601 strings, parsed back with
  `datetime.fromisoformat`.
- Enum values are their string `.value`, accepted verbatim on Core insert.

Everything else (`str`, `int`, `bool`, `null`, JSON columns) is stored as-is.

## Restore fidelity and remapping

The whole restore runs in **one transaction** with Core `insert()` (bypassing
the submission-immutability and judgment-`final_verdict` ORM hooks so rows land
verbatim), committing exactly once at the end. All new rows get fresh UUIDs;
old→new id maps are built for users, sites, problems, test cases, submissions,
and judgments and applied to every foreign key. Every file is written under a
**new-UUID-namespaced path**, and any failure removes every file written so far
and rolls back.

Deliberate transformations on restore:

- **Contest:** inserted with the exported timing (including a past
  `start_time`), a new `id`, the chosen new name/slug, and
  `created_by_uberadmin_id` set to the importing uberadmin. `owner_user_id` /
  `chief_judge_id` are relinked to the remapped user ids after users exist.
- **Users:** `created_by_uberadmin_id` = importing uberadmin,
  `created_by_admin_id` = NULL (to satisfy
  `ck_users_exactly_one_creator`). When password hashes are excluded, each
  `password_hash` is set to a freshly generated **unusable random** hash (never
  NULL).
- **Custom validator:** restored as its active revision, **data only** — all
  candidate fields are cleared and no compile job is enqueued. A restored
  interactive problem is display-only until a validator is re-staged.
- **`problems.output_limit_in_bytes`:** the column used to be nullable, with NULL
  meaning "no limit" — which the judge already clamped to the global ceiling
  anyway. It is now NOT NULL, and row validation rejects NULL for a non-nullable
  column, so an older backup carrying `null` would otherwise be **unrestorable**.
  A missing or null value is therefore normalized to the documented default,
  65536, before validation. Nothing else about such a backup changes.

## Sensitivity gates

`password_hash` and `users_media` are optional, chosen with two checkboxes at
export time. Exporting password hashes requires the uberadmin to reconfirm their
password, writes a `security_events` / `admin_audit` row, and shows an
offline-cracking/reuse warning.

## Validation (before any write)

The importer applies these gates before it creates database rows or files.

1. **Manifest gate:** a supported `format_version` (`9`, `8`, or `7` — see
   [Versioning](#versioning)), presence of all
   required JSON members, and every referenced per-problem folder.
2. **Safe members:** reject path traversal, absolute names, drive letters,
   duplicate members, and excessive member counts.
3. **Bounded reads:** enforce compressed-upload, per-member, JSON-member, and
   total uncompressed size ceilings. Payload files are read one at a time.
4. **Schema and graph:** reject missing or unknown columns, duplicate IDs and
   ordinals, dangling references, mismatched contest scope, and missing
   statement or test-case files before restore starts.
5. **Slug:** validate format, length, and availability.
6. **Languages fail-closed:** require every referenced `language_id` to be
   registered on this server.

## Out of scope

The historical replay format intentionally excludes these operational assets.

- Queue re-judging (historical restore only)
- Uberadmin accounts
- Compiled validator binaries (only source is stored)
- Auto-Limit profiling runs and profiling case results
- Solution-test runs and their case results
- Problem-limit change batches and their operational re-judging state
- Per-team clarification read markers (`clarification_reads`)
- The judge diagnostics history (`judge_dispatches` and
  `judge_case_attempts`), for both judge modes

The read markers are excluded deliberately rather than by omission. They are
per-team UI state, not contest content, and their absence means "unread" — the
safe default for a restored contest, where every announcement it carries should
show as new to the restored teams.

The diagnostics history is operational data about how the judge ran, not
contest content. A restored judgment keeps its test results (and, if
interactive, its attempt records and transcript), and has no dispatch rows,
like any judgment recorded before the history existed.

## Versioning

The archive is versioned by `format_version` (currently `9`, `FORMAT_VERSION` in
`web/services/contest_backup_service/models.py`). This server restores **versions 9,
8, and 7**; anything else is refused with a message naming the supported versions. Bump
it on any breaking layout change and update this document.

Accepting more than the current version is normally *not* what this format does, and
versions 8 and 9 document the compatibility rules retained for older
archives below. Missing nullable request metadata is preserved as unknown.

### Version 9: rejudge request audit

Version 9 adds `actor_uberadmin_id`, `related_judgment_id`, `source_batch_id`,
`recovery_batch_id` and `request_origin` to judgment audit rows (`request_origin` is
`individual`, `limit_change_batch` or `failure_recovery_batch`). Current archives must contain these
columns. Versions 7 and 8 remain accepted with these fields omitted; their
absence means the request metadata was not recorded, so no identity is inferred
(`REJUDGE_AUDIT_VERSION`). Older servers reject version 9 rather than silently
reading its new columns as an older format.

Restoration builds the complete judgment ID map before restoring audit children
and remaps `related_judgment_id` to another judgment of the same submission.
The importer rejects dangling, self, or cross-submission predecessor links and
simultaneous User/UberAdmin identities. Contest User actors are remapped as
before. UberAdmins and batches (limit-change and failure-recovery) are not portable contest
content: restoration clears `actor_uberadmin_id`, `source_batch_id` and
`recovery_batch_id`, preserving the
message, request origin, and timestamps. It never binds a restored audit to a
global actor or batch from the source deployment. The UI marks unavailable
requesters explicitly; the stored origin remains even when the batch ID is null.
This metadata extension does not introduce a legacy backfill.

### Version 9: automatically concluded tasks

Version 9 also adds one column to every row in `tasks.json`: `auto_concluded`. It is `true`
when the task reaper closed the task after the contest ended, recording the contest
owner as the finisher, and `false` when a handler finished it (or it is still open).

Versions 8 and 7 stay restorable, and unlike earlier column additions this one needs no
inference: before version 9 the reaper recorded nothing that could be recovered, so an
older archive's tasks restore as `false`, the column's server default. The only
version-dependent step is the integrity check, which treats `auto_concluded` as an
optional task column below version 9 (`TASK_AUTO_CONCLUDED_VERSION`); the restorer
needs no branch, because a column absent from the row is omitted from the insert.
Refusing versions 7 and 8 would have made every backup taken before the upgrade
unrestorable.

### Version 8: per-run problem time limits

Version 8 changes no columns, no members, and no shapes. It changes what one existing
number **means**: `problem_language_limits.time_limit_ms` is now the limit for one run
of a test case, where before it was the budget shared by all of that case's
repetitions. The judge multiplies by the row's `repetitions` to recover the budget.

That is why version 7 stays restorable. Every earlier retirement was driven by a
*column* an older archive could not supply, which forced an inference rule per version
per column -- and each such rule is a place for the integrity check and the restorer to
disagree, admitting an archive that validates as one thing and restores as another.
Version 7 needs none of that: it validates against the live table exactly as version 8
does, because the columns are identical. All it needs is one arithmetic conversion,
applied by `_restore_language_limits` on the way in -- `ceil(time_limit_ms /
repetitions)`, the same rounding the `202609070001` schema migration used, so a restore
is never stricter than the contest that was archived. Every row carries its own
`repetitions` (the archive is a whole-table dump), so nothing has to be inferred.

Refusing version 7 was considered and rejected: it would have made every backup taken
before the upgrade unrestorable, which is a far larger loss than the one exception costs.

### Version 7: task and clarification service time

Version 7 adds two columns each to every row in `clarifications.json` and
`tasks.json`: `acquired_at` and `acquired_timestamp_seconds`. They record when a
task or clarification was last acquired by its handler, so a finished row's
service time (how long its handler spent on it) is a real, final number rather
than unavailable the moment the row finishes -- previously the only record of
that instant lived on the Valkey lock, which is released as soon as the row is
answered or finished. Row validation compares an archived row against the
**live** table, so both columns are mandatory on every row of both files: a v7
archive that omits either is refused as malformed.

Restore splits the two cases the same way version 6 split contest policy from
session state. A **finished** task or **answered** clarification restores both
columns as archived -- that is contest history, on the same terms as
`finished_at` / `answered_at`. An **unfinished** or **unanswered** one instead
has them cleared on restore: the Valkey lock they describe is not restored
along with the row, so a restored acquisition instant would report a service
time that keeps growing against a handler who holds nothing in the restored
copy.

The bump **retires version 6** on the same terms version 6 retired 5: an archive
captured by an earlier release cannot be restored by this one. Restore it with
the release that wrote it, or re-export the contest before upgrading.

### Version 6: team session binding

Version 6 adds four columns to every row in `users.json`: `allow_concurrent_login`,
`session_epoch`, `locked_ip`, and `locked_at`. They back the single-session, single-IP
team login policy, which holds a team to one session from one client IP once its contest
has started. Row validation compares an archived row against the **live** table, so all
four are mandatory: a v6 archive that omits one is refused as malformed.

Restore treats them as **two different kinds of data**, and the split is the point.
`allow_concurrent_login` is contest *policy* — an organiser's decision about how this
contest is run — so it is restored as archived. The other three are live *session state*:
they describe sessions of the contest that was archived, none of which exist in the
restored copy. A restored `locked_ip` would bind a team to the address of a machine at a
venue that has since gone home, and a restored `session_epoch` would be compared against
tokens that were never issued. Restore therefore resets the epoch to `0` and clears the
binding, exactly as a freshly created user starts.

The bump **retires version 5** on the same terms version 5 retired 1 to 4: an archive
captured by an earlier release cannot be restored by this one. Restore it with the
release that wrote it, or re-export the contest before upgrading.

### Version 5: the public export counter, and the end of legacy restore

Version 5 adds the `public_export_generation` column to every row in `problems.json`.
Row validation compares an archived row against the **live** table, so the column is
mandatory: a v5 archive that omits it is refused as malformed. Nothing infers it — the
counter is per-deployment cache state with no meaning across installs, and a restored
problem simply carries whatever the archive recorded, with its first export built on
demand.

The same bump **retires versions 1 to 4**, and that is the larger change. Each retired
version carried its own set of columns-it-predates plus an inference rule for what those
columns would have held: the validation strategy guessed from custom-validator presence,
the announcement flag guessed from the archived author's role. Every such rule had to be
written once and consulted from *both* the integrity checker and the restorer, because
the two disagreeing means an archive validates as one kind of row and restores as
another. Version 5 states every column, so the entire inference layer is gone — along
with `strategy.py`, `announcement.py`, the per-version optional-column tables, and the
"version 1 covers two archive shapes" ambiguity that made those predicates necessary in
the first place.

The cost is stated plainly: an archive captured by an earlier release cannot be restored
by this one. Restore it with the release that wrote it, or re-export the contest from a
server still running that release before upgrading.

### Retired versions

Versions 1 to 6 are no longer restorable. They are recorded here only so an operator
holding such an archive can tell what it is:

| Version | Introduced |
| --- | --- |
| 1 | The original layout. Two shapes existed in the wild: captured before `problems.validator_type` existed, and captured after it landed but before the format bump, still labelled version 1. |
| 2 | The stored validation strategy (`validator_type`) and `artifact_generation` as mandatory problem-row columns, plus embedded version 2 problem packages. |
| 3 | The nullable problem `editorial` column, required even when `null`. |
| 4 | The stored `clarifications.is_announcement` flag, required as a row key. |
| 5 | The `problems.public_export_generation` cache counter, required as a row key. |
| 6 | The team session binding columns (`allow_concurrent_login`, `session_epoch`, `locked_ip`, `locked_at`) on every `users.json` row. |
| 7 | The task and clarification service-time columns (`acquired_at`, `acquired_timestamp_seconds`). Still restorable: version 8 changed no columns, and version 9's new columns default to `false` or `NULL`. |

### Why an archive states every column

Writing a deliberately reduced archive — omitting a column to stay compatible with an
older server — was considered and rejected. It is lossy in exactly the cases these
columns exist to fix: a standard problem carrying a stale validator row would restore as
interactive, and an interactive problem whose source was removed has nothing to infer
from and would restore as standard. Silent corruption on a round trip is worse than the
forward-compatibility cost, which is that an archive written by this version is rejected
by an older server with a clear error rather than restored wrongly — the same bargain,
in the same direction, that retiring the legacy branches makes.

A consequence worth stating: the strategy also decides whether a
`problems/NNN/out/NNN.out` payload member is required. Expected output is required by
the *strategy*, not by whether a validator row happens to hold active source, and with
the strategy always present that check reads one column instead of reproducing an
inference.

### The embedded packages are not the restore source of record

Each problem folder embeds a `full` problem package, but **restore never parses
its `problem.json`**: it reads the JSON payload rows and the `in/`/`out/` members
directly. The embedded package is a convenience artifact for operators who want
to extract one problem.

That distinction matters because problem-package version 2 cannot represent an
interactive problem with no validator source, and a full export normally refuses
one. Applying that rule here would make a contest **un-backupable** merely because
one problem's validator source was removed — a state the application supports by
design. The backup exporter therefore passes `require_importable=False`, and the
validator row itself is preserved verbatim in `problems.json`, so nothing is lost.
The consequence to know about is that such an embedded package, extracted and fed
to a problem importer on its own, is refused.
