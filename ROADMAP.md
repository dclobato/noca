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

## Problem package updates

The remaining validator contract applies to a future package-based update
flow. Web and Arena must refuse a package whose validation strategy differs
from the existing problem's strategy before writing anything. Current package
imports create a new problem.

[Open `custom-validator` issues](https://git.lobato.org:10880/dclobato/noca/issues?labels=55&state=open)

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

[Find the open Valkey issue](https://git.lobato.org:10880/dclobato/noca/issues?q=Valkey+payloads&state=open)

## Stylesheet delivery

Each module's stylesheet is a chain of `@import`s that the browser discovers one
level at a time, so a page waits several sequential round trips before it can
paint with its real colours. The open item combines that chain into one
stylesheet per module at build or release time, keeping the split files as the
editing source and leaving the rendered result unchanged. The dark-theme white
flash the chain caused is already mitigated separately; this removes the
underlying delay for every page in both themes.

[Open `docker` issues](https://git.lobato.org:10880/dclobato/noca/issues?labels=56&state=open)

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
dependency-ordered children for storage, calibration, packages, validation
batches, the limits-page action and history, and backups. The children carry
accepted contracts and are grouped under a release milestone. Those children carry no module
label, so the milestone is the way to reach them.

[Open `web` issues](https://git.lobato.org:10880/dclobato/noca/issues?labels=50&state=open) ·
[their milestone](https://git.lobato.org:10880/dclobato/noca/issues?milestone=12&state=open)

## Package authoring formats

The open TOML evaluation keeps JSON as the canonical interchange format.
A TOML front end for authoring packages remains an idea.

[Open `shared` issues](https://git.lobato.org:10880/dclobato/noca/issues?labels=49&state=open)

## Dispatch suspension in Web contests

The accepted dispatch-control work lets the chief judge and administrators
suspend a problem's dispatches with a justification and audit trail. New
submissions stay queued, and already authorized attempts can finish. An
authorized operator must revalidate the current revision and release the
problem explicitly.

[Find the open dispatch issue](https://git.lobato.org:10880/dclobato/noca/issues?q=suspens%C3%A3o&state=open)

## Backup downtime

The backup script stops the application while it captures PostgreSQL, Valkey,
and the application files, and that pause grows with the data. Archiving and
checksums already run after the services resume. The open item takes the rest
out of the pause: a coordinated, drained window in which a PostgreSQL exported
snapshot, a confirmed Valkey capture point, and a file snapshot are fixed
together, with serialization, copying, and upload after the restart. It weighs
LVM, ZFS/Btrfs, reflinks, pre-copying, and PostgreSQL physical backups, and
requires a full restore test and a portable fallback for hosts without
snapshots.

[Open `shared` issues](https://git.lobato.org:10880/dclobato/noca/issues?labels=49&state=open)

## Similarity analysis

The accepted work extends Arena's Dolos language coverage with bundled and
additional Tree-sitter parsers. Open ideas include sharing the supported
language list and bringing a similarity report to ended Web contests. The
Web idea still has open decisions about team anonymity, shared templates,
and report access.

[Find open similarity issues](https://git.lobato.org:10880/dclobato/noca/issues?q=similarity&state=open) ·
[`shared`](https://git.lobato.org:10880/dclobato/noca/issues?labels=49&state=open)

## Arena

The deferred batch-rejudge fix rechecks whether a submission is still in
progress after acquiring its lock, so a batch cannot supersede a judgment
that another request has just created. A Telegram bot for notifications
and second-factor authentication remains an idea.

[Open `arena` issues](https://git.lobato.org:10880/dclobato/noca/issues?labels=51&state=open)

## Problem classification

Arena problems are to be organized by subject, technique, and fundamentals
instead of a single flat category list. An umbrella splits the work into
dependency-ordered children scheduled for a release milestone: the
classification model, taxonomy, and its data migration; administering the
taxonomy; classifying a problem when creating and editing it; presenting and
filtering by the new classification in the catalogue; a new problem-package
version that carries the classification; and importing that classification into
Web contests as free text.

[Open `problem-editor` issues](https://git.lobato.org:10880/dclobato/noca/issues?labels=59&state=open) ·
[`arena`](https://git.lobato.org:10880/dclobato/noca/issues?labels=51&state=open) ·
[their milestone](https://git.lobato.org:10880/dclobato/noca/issues?milestone=12&state=open)

## What has landed

Implemented contracts stay as closed issues rather than being deleted, so the
issue that recorded what was built remains the reference for why it is built
that way. Browse [closed
issues](https://git.lobato.org:10880/dclobato/noca/issues?state=closed), or a
single release through its
[milestone](https://git.lobato.org:10880/dclobato/noca/milestones).
