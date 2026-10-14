# NOCA roadmap

This document gives a high-level, theme-by-theme summary of open work across
NOCA. It is a reading guide, not the source of truth: every item lives in a
[Gitea issue](https://git.lobato.org:10880/dclobato/noca/issues) holding its
full contract, remaining scope, and status. You must consult that issue before
starting implementation work.

Issues carry module labels (`autojudge`, `shared`, `web`, `arena`, `animator`,
`rating`, `aiassistant`, `mailer`, `custom-validator`, `problem-editor`,
`docs-rendering`, `docker`) and are grouped for release by
[milestone](https://git.lobato.org:10880/dclobato/noca/milestones).
An issue labelled `idea` is not yet an accepted contract; one labelled
`will-not-fix` was considered and declined.

Because the issues are authoritative, this file deliberately states no counts
and links to no individual issue. Both would be a second copy of what Gitea
already answers, and a copy is what goes stale.

## REST API and access tokens

The largest body of open work, spanning all three application modules. NOCA is
server-rendered throughout and exposes no programmatic interface today; this
would add one, gated by per-user access tokens rather than session cookies.

The shared layer models the tokens themselves — validity, revocation, and
per-token capabilities. Web and Arena each get a token tab on the user profile,
individual and administrative revocation, automatic replacement on revoke, and
IP/port auditing of every token operation through the existing
`security_events` table.

The endpoints follow: for Web, listing contest problems, fetching a competitor
package, submitting a solution, reading a verdict, the clarification round trip,
and the current scoreboard. For Arena, searching problems, fetching a package,
submitting, reading a verdict, ranking position and neighbourhood, a user's
badges, and the editorial subject to its release policy.

[Open `shared`](https://git.lobato.org:10880/dclobato/noca/issues?labels=49&state=open) ·
[`web`](https://git.lobato.org:10880/dclobato/noca/issues?labels=50&state=open) ·
[`arena`](https://git.lobato.org:10880/dclobato/noca/issues?labels=51&state=open)

## Custom validators and output checkers

Interactive validators are implemented; the output-checker strategy is not, and
it is the oldest open theme in the repository.

Autojudge must persist checker attempt diagnostics separately from ordinary
per-test-case results, stage coherent reference data per job, and stop passing
`PER_LANGUAGE_LIMITS` so a validator only ever sees the submitted language's own
limits. The shared package layer needs strategy-aware pairing, validation, and
normalization so an optional checker `.out` reference file round-trips through
ZIP uploads, problem packages, and contest backups without being interpreted.

Web and Arena share the rest: letting problem owners manage and publish checker
reference files, requiring an explicit rejudgment after a checker or interactive
test-case change, showing checker diagnostics only to authorized audiences, and
closing two remaining gaps in the validation-strategy immutability guarantee —
enabling the disabled `checker` creation option once checker support lands, and
rejecting a mismatched `validator_type` on a future package-based update-import
path.

[Open `custom-validator` issues](https://git.lobato.org:10880/dclobato/noca/issues?labels=55&state=open)

## Heavy downloads, exports, and their caches

Most of this theme has landed. The contestant-facing problem exports have
generation-keyed on-disk caches; every heavy export and report on both surfaces
now carries a per-actor budget; the contest reports aggregate is cached and the
large exports stream from a temp file instead of being built in memory; and the
deterministic A+B sample package is memoized on both import pages. The Valkey
entries all of that relies on are catalogued.

What remains is the anonymous post-contest problem-set archive cache and its
review follow-ups: it re-hashes the whole cached file on every request instead
of a cheap staleness check, its build lock serializes only within one process so
a multi-replica deployment can still run one full build per replica, and the
lock dictionary is never pruned. Replacing the local-disk cache with an
S3-compatible endpoint would give a persistent, replica-shared one and could
subsume the cross-process locking gap.

[Open `web` issues](https://git.lobato.org:10880/dclobato/noca/issues?labels=50&state=open)

## Valkey payload authentication

Every value NOCA writes to Valkey is unauthenticated today, and one of them is
load-bearing: the autojudge reads a job hash to decide which pipeline to run, so
a routing decision comes from unsigned data, and a mail job carries its whole
rendered message with no database row behind it. The open item adds an HMAC
envelope over queue-job hashes and cache entries, with deliberately opposite
failure modes — caches fail open and recompute, queues fail closed and refuse —
secrets split by authority so a compromised worker cannot mint another module's
jobs, and a staged rollout because enforcing signatures ahead of the producers
would silently drop real work. It is explicit that signing buys integrity and
authenticity but *not* replay protection, which needs PostgreSQL-anchored state
and is recorded as follow-on work.

[Open issues](https://git.lobato.org:10880/dclobato/noca/issues?state=open)

## Stylesheet delivery

Each module's stylesheet is a chain of `@import`s that the browser discovers one
level at a time, so a page waits several sequential round trips before it can
paint with its real colours. The open item combines that chain into one
stylesheet per module at build or release time, keeping the split files as the
editing source and leaving the rendered result unchanged. The dark-theme white
flash the chain caused is already mitigated separately; this removes the
underlying delay for every page in both themes.

[Open issues](https://git.lobato.org:10880/dclobato/noca/issues?state=open)

## Reference implementations and limit calibration

Reference implementations (`good`/`wrong`/`slow`/`pass`) stored with the Web
problem, so limits can be *validated* — does the test data reject a wrong
solution, does the time limit reject a slow one — rather than only derived from
a single correct one. Calibration changes limits and takes per-resource maxima
over every good source; validation checks the current limits and never changes
them. Both stay explicit administrator actions, and a problem carries an
explicit `manual` or `derived` limit mode enforced at the service boundary
rather than only in the form. A problem may hold no references at all, but any
nonempty set must cover good, wrong and slow.

The transport and execution halves follow: a bumped problem-package format that
Web round-trips and Arena parses and then discards with an explicit notice,
validation reusing the existing non-scoring solution-test path as asynchronous
batches whose expectations are snapshotted and never rewritten by later edits,
and a bumped contest-backup format that preserves authored sources together
with the mode. The umbrella still carries `idea`, but it has been split into
six dependency-ordered children — storage, calibration, packages, validation
batches, the limits-page action and history, and backups — which do not, and
which are grouped under a release milestone. Those children carry no module
label, so the milestone is the way to reach them.

[Open `web` issues](https://git.lobato.org:10880/dclobato/noca/issues?labels=50&state=open) ·
[their milestone](https://git.lobato.org:10880/dclobato/noca/issues?milestone=12&state=open)

## Shared problem data and packages

Two ideas outside the checker, token, and reference-implementation themes.
Reaping derived objects on S3 backends without lifecycle rules, which follows
from the portability decision that NOCA rely only on features every
S3-compatible provider has. And an evaluation of replacing JSON with TOML
across the project, which concludes against it: TOML has no null, and the
package format deliberately writes every key — as `null` where a producer
cannot store it — so a consumer never has to guess whether absence means unset
or unsupported. The narrow additive option it leaves open is a TOML *front end*
for authoring a problem package, with JSON staying canonical.

[Open `shared` issues](https://git.lobato.org:10880/dclobato/noca/issues?labels=49&state=open)

## Autojudge

Beyond the checker work above, one accepted item, found in production, and one
idea.

The accepted item is the interactive bridge. Relaying one line between contestant and
validator crosses several thread-pool hand-offs, so a round trip costs about a
millisecond against roughly twenty microseconds over plain pipes, and the cost
grows with the number of concurrent interactive judgments. Because an
interactive validator charges relay latency to the contestant, protocols built
from many short exchanges give correct solutions TLE and hold a worker for
minutes. Driving the hijacked socket from the event loop instead is the
proposed fix; the issue carries the measurements, the remaining dockerd-side
cost it does not address, and the per-round-trip budget problem setters should
be given once the real figure is known.

The idea is adding APL as a judge language.

[Open `autojudge` issues](https://git.lobato.org:10880/dclobato/noca/issues?labels=48&state=open)

## Document rendering

The PDF renderer has landed. It is a schema-free Playwright worker that prints
Markdown to A4, and it already backs the Web contest problem booklet, the Web
contest close-out documents (the statistics report, the clarification record,
and the full submission record with its judging decisions), and Arena's problem
print. Its accepted issue stays open for the consumers and options it
has not reached yet: converting contest logistics documents, offering editorials
as PDF downloads, and moving rendered output to S3-compatible object storage.
The issue also records why an existing open-source service (`pdfoid`) was
rejected in favour of a NOCA-native worker.

One idea sits beside it: a `table-caption` directive for the shared Markdown
pipeline.

[Open `docs-rendering` issues](https://git.lobato.org:10880/dclobato/noca/issues?labels=52&state=open)

## Similarity analysis

The Arena side has landed: the `similarity` worker runs Dolos over problem-set
submissions, and Arena shows a restricted report with a per-problem heat map,
aggregated groups, a cluster graph, and a pair screen with a line diff. The
report is an investigative hint and never changes a verdict.

What is open is its reach. The accepted item widens the engine from the five
languages it covers today to fifteen, seven of them already bundled with the
pinned Dolos and three needing Tree-sitter parsers whose compatibility with
that exact Dolos and Node is still to be proven. It carries no module label,
so it is found by title. Two ideas, neither an accepted contract, sit beside
it: taking the same engine to ended Web contests, with team anonymity,
shared-template handling, and who may see it as open decisions; and deciding
whether the supported-language list should live once in `shared` instead of
being duplicated and guarded by a parity test.

[Search open similarity issues](https://git.lobato.org:10880/dclobato/noca/issues?q=similarity&state=open) ·
[`shared`](https://git.lobato.org:10880/dclobato/noca/issues?labels=49&state=open)

## Resizable table columns

Wide Web and Arena tables give the user no way to change column widths. The
accepted item is a small shared, dependency-free script that enhances opted-in
server-rendered tables rather than a grid library: layout stays untouched until
the first drag, widths persist per stable table key instead of per URL, and the
grips are keyboard-accessible and survive live re-rendering of the runs list.

[Open `shared`](https://git.lobato.org:10880/dclobato/noca/issues?labels=49&state=open) ·
[`web`](https://git.lobato.org:10880/dclobato/noca/issues?labels=50&state=open) ·
[`arena`](https://git.lobato.org:10880/dclobato/noca/issues?labels=51&state=open)

## Arena

Beyond the token and API work above, one accepted proposal and one idea.

The proposal extends Arena's badge set, which reconciles awards from live data
on every rating pass. It grades candidates by implementation effort: variations
of existing rules (new day, streak and problem-count tiers, holiday dates),
rules that need a new cross-reference such as deadlines, inactivity gaps or
category coverage, and a high-effort tier — rating-threshold and community
badges — that first needs an architecture decision on how a historical
milestone fits a reconciled model.

The idea, not an accepted contract, is a Telegram bot, both for pushing
notifications to users and as a second-factor device.

[Open `arena` issues](https://git.lobato.org:10880/dclobato/noca/issues?labels=51&state=open)

## What has landed

Implemented contracts stay as closed issues rather than being deleted, so the
issue that recorded what was built remains the reference for why it is built
that way. Browse [closed
issues](https://git.lobato.org:10880/dclobato/noca/issues?state=closed), or a
single release through its
[milestone](https://git.lobato.org:10880/dclobato/noca/milestones).
