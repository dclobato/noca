# Mailer worker — modules and contracts

The `mailer` module is the one NOCA process that talks to the email provider. The
Web and Arena HTTP processes render every outbound email and push it, fully
formed, onto the Valkey mail queue (see
[SHARED_SERVICES.md](../../docs/SHARED_SERVICES.md) — `email_service.py`,
`email_budget.py`, and the `valkey_service/` mail queue helpers); this worker
drains that queue at the deployment's own pace. It has no HTTP surface and no
`ROUTES.md`.

## `worker.py`

Entry point `main` (console script `noca-mailer`), with the watchfiles
hot-reload supervisor in development exactly as the other workers.

| Function | Description |
|---|---|
| `build_provider() -> EmailProvider` | `EmailConfig.from_settings(settings).create_worker_provider()` — the **only** place in NOCA that builds an `SMTPProvider`; the SMTP settings are validated here and nowhere else. `NOCA_SEND_EMAIL=false` or `NOCA_EMAIL_PROVIDER=mock` yields the mock provider, which drains the queue into the log. |
| `async process_job(job_id, valkey_runtime, provider, *, job_ttl_seconds, class_max_per_minute=60, now=None) -> bool` | Deliver one dequeued job and settle its queue state. A missing or unreadable hash is discarded (the TTL expired it, or it was handled elsewhere) — unless the runtime reports Valkey unavailable, in which case the job is left inflight for the reaper rather than deleted on reconnect. A job whose `enqueued_at` is older than `job_ttl_seconds` is **dropped unsent** with a warning — a credential email nobody delivered in time must not be delivered late. Otherwise `provider.send` runs in a worker thread; success completes the job, and an `EmailProviderError` **leaves it inflight on purpose** so the reaper retries it after the stale threshold. A job carrying a `rate_key` first spends one unit of that key's per-minute capacity (`NOCA_MAILER_CLASS_MAX_PER_MINUTE`); with none left it is **deferred** — parked in `mail:queue:deferred` with its hash, age, TTL and `requeue_count` untouched, no provider call, no global pace — and returns `False`. Every exit records the job's terminal `MailJobState` (`delivered`, `rejected`, `expired`, `discarded`) when it has a state record. Returns whether a delivery attempt was made, which is what the pace applies to. |
| `_dequeue_loop(...)` | Pause check → `promote_due_deferred` (jobs whose class window reopened return to the queue) → `dequeue_mail_job_id` → `publish_worker_last_job` → `process_job`, then rest `60 / NOCA_MAILER_MAX_PER_MINUTE` seconds after every attempt (interruptible on shutdown). This is the deployment-wide provider budget: no burst of requests can exceed it. |
| `run_mailer_worker()` | Boots the provider, PostgreSQL (pause-state reconciliation only), the Valkey runtime, the heartbeat file, signal handling, and the pause machinery when `NOCA_WORKER_COMMAND_SECRET` is set; then gathers the dequeue loop, the reaper, the heartbeat loop, the worker-presence loop, and the command loop. Shutdown marks the worker offline and prunes stale presence records. |

## `reaper.py`

| Function | Description |
|---|---|
| `run_reaper_loop(valkey_runtime, stop_event, logger, stale_threshold_s, reaper_interval_s, max_requeue_count)` | Every `reaper_interval_s`, scans `mail:queue:inflight:times` for jobs inflight longer than `stale_threshold_s` — a crash mid-delivery, or a provider refusal the worker deliberately left behind, so the threshold doubles as the retry delay. |
| `handle_stale_job(valkey_runtime, job_id, max_requeue_count, logger) -> str` | One atomic Valkey script (`requeue_stale_mail_job`): requeues the job with `requeue_count + 1` only while it is still inflight and its hash still exists (`requeued`), drops it past `max_requeue_count` (`dropped`), cleans an expired one (`expired`) or leaves a completed one alone (`not_inflight`). The hash keeps its original TTL, so a retry never extends how long a credential sits at rest; `unavailable` is retried next scan. |

## `config.py`

`Settings` reads the same `NOCA_`-prefixed `.env` as every module. The
provider block (`NOCA_SEND_EMAIL`, `NOCA_EMAIL_PROVIDER`, `NOCA_SMTP_*`,
`NOCA_EMAIL_MBOX_LOG_DIR`) exists **only here** — Web and Arena carry none of
it — and its validators (absolute mbox path, SMTP fields required for real
sending) moved here with it. `NOCA_EMAIL_SENDER` / `NOCA_EMAIL_QUEUE_JOB_TTL_SECONDS`
are shared with the producers; the worker-specific knobs live under
`NOCA_MAILER_*` (see [CONFIG.md](../../docs/CONFIG.md), "Mailer worker"). The
budget knobs are read only to satisfy the shared `EmailSettings` contract:
budgets are charged at enqueue, never here.

## `healthcheck.py`

`heartbeat_is_healthy()` / `main()` — the container healthcheck
(`python -m mailer.healthcheck`): healthy while `NOCA_MAILER_HEARTBEAT_FILE` is
fresher than `NOCA_MAILER_HEARTBEAT_STALE_SECONDS`, unhealthy on any failure
including an unloadable configuration.

## `database.py`

`create_engine(db_url)` — a two-connection pool used only by the pause-state
reconciliation (`arena_worker_pause_state`); the worker never reads or writes
application tables.

## Operational notes

- **Required by Web and Arena at startup.** Both call `wait_for_mailer` once their
  Valkey runtime is up and fail after `NOCA_STARTUP_TIMEOUT_SECONDS` without a live
  mailer, since they cannot send on their own. Only at startup: a later restart of
  the mailer refuses no request, the queue simply waits.
- **Single replica by default.** The pace is per process; two replicas would double the
  provider rate. Running more than one is supported when each replica is
  configured as described in [Running more than one mailer](#running-more-than-one-mailer).
- **Pausable** from the Arena admin dashboard like autojudge and aiassistant:
  pause state is authoritative in PostgreSQL, the Valkey command is only a
  nudge. A paused mailer lets the queue grow (the dashboard card shows the
  count) and drains it on resume at the configured pace.
- **Health monitor.** The worker publishes `WorkerClass.MAILER` presence, so it
  appears on the health monitor dashboard as *Mailer*.
- **The mbox audit copy knows the queue.** With `NOCA_EMAIL_MBOX_LOG_DIR` set on
  the worker, each delivered copy carries `X-NOCA-Queued-At`, `X-NOCA-Queue-Seconds`
  and `X-NOCA-Delivery-Attempt` (from the job's `enqueued_at` and `requeue_count`),
  so a slow or retried delivery can be read off the log later.
- **Per-class pacing and backlog sizing.** The class limit (`NOCA_MAILER_CLASS_MAX_PER_MINUTE`)
  is a fixed one-minute window: up to twice the value can pass across a window edge, and
  the sum of the class limits may exceed the global pace, so a class's real rate is
  `min(class limit, share of the global pace)`. There is no fairness between classes: FIFO
  plus the global pace can delay a later class under continuous load. A deferred job waits
  at most one window per deferral and keeps its original age, so the TTL must cover
  *backlog ÷ effective rate* plus worker pauses and retry delays
  (`NOCA_MAILER_STALE_THRESHOLD_SECONDS` × requeues) — `N / X` alone is not the worst
  case. A job whose TTL passes while deferred or paused is expired, never sent late.
- **Idempotent jobs and recovery.** A producer-supplied `job_id` is deduplicated through
  `mail:state:<job_id>`, which outlives the payload hash by 24 h (see
  [SHARED_SERVICES.md](../../docs/SHARED_SERVICES.md), "Job states and horizon"); the
  worker and reaper write its terminal state in the same atomic step that clears the
  queue keys. An absent hash is never treated as proof of delivery.
- **Nothing at rest survives the TTL.** Every job hash expires on its own after
  `NOCA_EMAIL_QUEUE_JOB_TTL_SECONDS`, and the worker refuses to deliver an older
  one, so a stopped mailer never delivers stale credentials when it comes back.

## Running more than one mailer

A second mailer on another host (for example, two VPS with one `.env` each, sharing
only Valkey and PostgreSQL and no filesystem) is safe: every queue transition is one
atomic Valkey script, so the replicas never take the same job and never corrupt the
queue. Nothing is sent twice because of it; what changes is the rate and the
per-host state.

| Concern | Behavior with two mailers |
|---|---|
| Dequeue | `RPOP` + inflight bookkeeping run in one Lua script, so each job goes to exactly one worker. |
| Reaper | Every replica runs one. Requeue is atomic and checks the job is still inflight, so a double scan is a no-op (`not_inflight`). A dead replica's inflight jobs are requeued by the survivor after `NOCA_MAILER_STALE_THRESHOLD_SECONDS`. |
| Provider rate | `NOCA_MAILER_MAX_PER_MINUTE` is enforced **per process**; the effective rate is the sum. Divide the intended budget between the replicas. |
| Ordering | FIFO is no longer strict, since two sends overlap. |
| mbox audit log | Each host writes its own `NOCA_EMAIL_MBOX_LOG_DIR`, so there is no lock contention but the audit trail is split: a message's record is on whichever host sent it, and the `X-NOCA-*` headers do not name that host. Merge or search both. A shared directory is safe only on one host's local filesystem (mbox locking is flock/dotlock based); do not put it on NFS. |
| Heartbeat file | `NOCA_MAILER_HEARTBEAT_FILE` is local to each host, as it should be. Never point two replicas at one shared file: one healthy worker would mask a dead one. |

### Configuration checklist

1. **`NOCA_MAILER_WORKER_ID`** must differ per replica, or be empty. Presence,
   last-job and pause state are keyed by `(worker class, worker id)`, so a value
   copied into both `.env` files makes the replicas indistinguishable. Prefer an
   explicit stable ID per host (`mailer-vps1`, `mailer-vps2`): the empty default,
   `<fqdn>:<pid>`, changes on every restart, so a pause recorded in PostgreSQL
   would not follow the restarted process.
2. **`NOCA_MAILER_MAX_PER_MINUTE`**: set each replica to its share of the
   provider budget (half each for two).
3. **`NOCA_WORKER_COMMAND_SECRET`** must match the value Arena signs pause and
   resume commands with. It may be identical on every mailer.
4. **SMTP settings** (`NOCA_SMTP_*`) must work from every host; if the relay
   restricts by source address, allow each one.
5. Every replica needs the same Valkey (the queue) and PostgreSQL (pause state).

### Operating notes

- Pause and resume target one worker ID, so pausing all mail means pausing every
  replica.
- `wait_for_mailer` in Web and Arena is satisfied by any live replica.
- The at-least-once caveat is unchanged: a send slower than
  `NOCA_MAILER_STALE_THRESHOLD_SECONDS` can be requeued and delivered again,
  and a second replica makes it easier for the requeued copy to be picked up
  while the first send is still in flight.
