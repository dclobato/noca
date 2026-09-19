# Shared judged-output ceiling, before v22.2.0

`NOCA_JUDGE_OUTPUT_LIMIT_BYTES` now belongs to the shared `storage` environment layer because Web
and Arena use the judge's ceiling when warning problem authors. Autojudge still enforces the value.
There is no database migration and no downtime-only operation.

Before starting v22.2.0 Web, Arena, or Autojudge, move any customized value from the old
Autojudge-only environment file into the shared storage file:

1. Add `NOCA_JUDGE_OUTPUT_LIMIT_BYTES=<your value>` to `.env.storage` (or the deployment's copy of
   `.env.storage.full`). The default is `67108864` bytes and the minimum accepted value is 1024.
2. Delete `NOCA_JUDGE_OUTPUT_LIMIT_BYTES` from `.env.autojudge` and every other Autojudge-only
   override.
3. Start or roll Web, Arena, and Autojudge with the same storage layer.

Do not leave the old Autojudge entry in place. Compose loads the module layer after `storage`, so
that stale line would override the shared value for Autojudge alone: the authoring UIs would assess
one ceiling while the judge enforced another.
