# Notification links and rollout order before v24.2.0

v24.2.0 stops storing the destination of Arena notifications. Producers --
`noca-autojudge`, `noca-aiassistant`, `noca-rating` (badge awards) and the Arena
routes themselves -- now record only the notification kind and its business
identifiers in `context`, and the Arena derives each link when it renders the
top-bar dropdown and the profile notification lists (issue #320).

There is **no database migration and no backfill**. The `target_url` column stays
and is still honoured as a fallback for rows written before this release.

## 1. Never let an old Arena serve notifications written by a new producer

A v24.1.x Arena renders the stored `target_url` for most kinds, so it shows a
notification written by any v24.2.0 producer **without a link**. The Arena
replicas are producers too (class registration and membership, problem removal
and lifecycle, teacher feedback): a v24.2.0 Arena replica starts writing rows
without `target_url` as soon as it serves its first request. Updating the Arena
before the workers is therefore not enough while old and new Arena replicas
serve traffic side by side.

Pick one of these procedures.

### Option A -- two-step rollout (no downtime)

1. Deploy the intermediate build at commit `4a912d53` (issue #320, step 1) to
   **every** `noca-arena` replica, and wait until no older replica serves
   traffic. That build resolves links from `context` but still writes
   `target_url`, so old and new readers stay correct throughout.
2. Then deploy v24.2.0 everywhere: `noca-arena` replicas in any order, then
   `noca-autojudge`, `noca-aiassistant` and `noca-rating`.

### Option B -- coordinated rollout

1. Stop Arena traffic (maintenance page or load balancer drain) and stop
   `noca-autojudge`, `noca-aiassistant` and `noca-rating`.
2. Make sure no v24.1.x `noca-arena` replica is still running.
3. Start the v24.2.0 Arena replicas, then the v24.2.0 workers, and reopen
   traffic.

Recreating the whole stack at once, as usual, is option B in practice -- **as
long as** no old Arena replica keeps answering requests while new ones start. A
single-replica Arena recreated in place satisfies that; a rolling replacement of
several replicas does not, and needs option A.

If a few notifications were rendered without a link during an uncoordinated
rollout, nothing needs repair: the v24.2.0 Arena derives their links from
`context` once every replica is updated.

## 2. Rolling back

Do not roll the Arena back below v24.2.0 while v24.2.0 producers keep running.
Rolling back only the workers does not restore links for notifications they
already created without a `target_url`; keep the v24.2.0 Arena, which renders
them, or roll back the whole stack together and accept that those notifications
show no link.

## 3. What to expect afterwards

- Links follow the current routes, public prefix and domain. Notifications
  created before the upgrade for submissions, AI reviews, teacher feedback,
  badges, retired problems, disabled validators and the class-removal and
  registration-denied kinds pick up the derived link immediately, because their
  `context` already carries what is needed.
- Older class registration and membership notifications, problem removal
  requests and problem-set feedback notifications lack the new `context` keys
  and keep their stored URL (sometimes absolute) until notification retention
  removes them. This is expected; there is nothing to repair.
- Notifications of a purged problem never link, even if an old row stored a URL.
