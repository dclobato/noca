# Arena AI Review Flow

This document describes the end-to-end life cycle of an Arena AI code review
request, from the user clicking "Want some help?" and confirming in the
"Confirm AI review" modal through to the review being displayed on the
submission detail page.

For the worker module boundary, runtime loops, and security guardrails, see
[AI assistant module](AIASSISTANT.md).

There are two distinct execution paths:

- **Online path (fast-track)** — used when the user has configured a personal
  OpenAI API key. The review is produced synchronously and stored immediately,
  typically within a few seconds.
- **Batch path** — used when no user key exists and the platform key
  (`NOCA_AI_OPENAI_API_KEY`) is configured. The job is first staged in
  PostgreSQL, then submitted to the OpenAI Batch API in a windowed multi-item
  batch and polled for completion. Results typically arrive within a few
  hours, up to 24 hours.

---

## Table of Contents

- [1. Overview](#1-overview)
- [2. Key components](#2-key-components)
- [3. Valkey data structures](#3-valkey-data-structures)
- [4. Database tables](#4-database-tables)
- [5. Online path (fast-track)](#5-online-path-fast-track)
- [6. Batch path](#6-batch-path)
- [7. Stale-job reaper](#7-stale-job-reaper)
- [8. Idempotency and crash safety](#8-idempotency-and-crash-safety)
- [9. User notifications](#9-user-notifications)
- [10. UI states](#10-ui-states)
- [11. Configuration reference](#11-configuration-reference)

---

## 1. Overview

```
Arena user
    │
    │  POST /submissions/{id}/request-ai-review
    ▼
arena (FastAPI)
    │
    ├── credit gate (form field `mode`: `batch` default, or `online`):
    │     user.ai_api_key set?  → key_source=user, online, 0 credits (`mode` ignored)
    │     mode=batch, credits≥1 → key_source=platform, batch, 1 credit
    │     mode=online, credits≥NOCA_ARENA_AI_ONLINE_REVIEW_CREDIT_COST
    │                           → key_source=platform, online, that many credits
    │     else                  → 303 redirect with flash error (nothing written)
    │
    ├── one transaction: INSERT arena_ai_review_requests (mode, key_source, credits_charged),
    │   debit credits + `consumption` row linked to the request, submit_to_ai=True
    ├── writes job hash (including request_id) to ai:job:{request_id}
    └── LPUSH request_id → ai:queue:pending
                │
                ▼
           Valkey: ai:queue:pending (LIST)
                │
    ┌───────────┘ Lua script (atomic RPOP → LPUSH)
    │
    ▼
aiassistant worker (dequeue loop)
    │
    ├── reads mode and key_source from the arena_ai_review_requests row (never from the job hash
    │   or the user's current profile)
    │       user key, or platform + online → Online path (Responses API, sync) ──► stored immediately
    │       platform + batch               → Batch path: stage row, then windowed ──► poller stores
    │                                          result later (flush + poll, async)
    │
    ▼
arena_submission_ai_reviews (PostgreSQL)
arena_notifications (PostgreSQL)
    │
    ▼
arena (FastAPI) displays review on submission detail page
```

---

## 2. Key components

| Component | Location | Responsibility |
|-----------|----------|---------------|
| Arena HTTP layer | `arena/routes/submissions.py` → `arena/services/ai_review_request_service.py` | Accepts the review request, counts it against the per-user window (`NOCA_ARENA_AI_REVIEW_RATE_LIMIT_*`) before any lookup, locks the submission row (`SELECT … FOR UPDATE`), enforces the credit gate, creates the `arena_ai_review_requests` row (mode, key origin, credits charged), debits the credits of the chosen mode (1 for batch, `NOCA_ARENA_AI_ONLINE_REVIEW_CREDIT_COST` for immediate) when using the platform key, sets `submit_to_ai`, commits, then enqueues **one** job keyed by the request id. A request on an already-flagged submission answers the pending state and enqueues nothing |
| Arena admin requeue | `arena/routes/admin_dashboard_ai_usage.py` → `arena/services/admin_ai_requeue_service.py` | Second entry point into the pipeline. An admin requeues a submission whose newest request is `failed`/`expired` (any mode; old history without a request falls back to a `failed`/`expired` batch row) from `/admin/dashboard/ai-usage`: re-checks eligibility under a submission row lock, creates a **new `batch` request** (origin `admin_requeue`, platform key, 1 credit), grants the owner one admin-attributed credit and consumes it (both linked to the new request), sets `submit_to_ai`, commits, then enqueues one job keyed by the request id. Recovery rebuilds the job from the request, so the frozen key origin survives. Works because the dequeue loop deletes a spent terminal batch row |
| Valkey queue | `ai:queue:pending` LIST | Holds pending queue ids: the request id, or the submission id for jobs queued before request records existed |
| Valkey inflight | `ai:queue:inflight` LIST + `ai:queue:inflight:times` ZSET | Tracks jobs being processed; used by the reaper |
| Valkey job hash | `ai:job:{queue id}` HASH | Stores recovery metadata while the Valkey job is active; terminal cleanup deletes it |
| `aiassistant` worker — dequeue loop | `aiassistant/worker.py` | Dequeues jobs, dispatches to online or batch path |
| `aiassistant` worker — reaper loop | `aiassistant/reaper.py` | Recovers stale inflight jobs |
| `aiassistant` worker — reconciler loop | `aiassistant/reconciler.py` | The **only** recovery path for jobs lost between the request route's DB commit and Valkey enqueue; re-enqueues them after the grace window from the pending **requests** (key origin and mode read from the request row); it also adopts legacy flagged submissions that have no request |
| `aiassistant` worker — batch flusher loop | `aiassistant/batch_flusher.py` | Collects `staged` rows and submits them as one windowed multi-item OpenAI batch |
| `aiassistant` worker — batch poller | `aiassistant/batch_poller.py` | Polls OpenAI for completed batches, stores results |
| Online reviewer | `aiassistant/reviewer.py` | Synchronous OpenAI Responses API call |
| Batch reviewer | `aiassistant/batch_reviewer.py` | Builds the windowed multi-item JSONL, uploads files, calls `batches.create` |
| Batch job table | `arena_ai_batch_jobs` | Durable state machine for each submitted batch |
| Review result table | `arena_submission_ai_reviews` | Stores the final AI response text and cost |
| Notifications table | `arena_notifications` | `AI_REVIEW_COMPLETED` or `AI_REVIEW_FAILED` events |

---

## 3. Valkey data structures

| Key | Type | Purpose |
|-----|------|---------|
| `ai:queue:pending` | LIST (LPUSH enqueue; Lua RPOP → LPUSH dequeue) | FIFO queue of request ids (submission ids for legacy jobs) awaiting processing |
| `ai:queue:inflight` | LIST | Queue ids currently being processed by the worker |
| `ai:queue:inflight:times` | ZSET (score = epoch seconds) | Dispatch timestamps; used by the reaper to detect stale jobs |
| `ai:job:{queue id}` | HASH | `submission_id`, `request_id`, `user_id`, `problem_id`, `language_id`, `use_platform_key` (hint only), `requeue_count`, `job_kind` |
| `ai:batch:turnaround:stats` | STRING (JSON) | Statistics for the 100 most recent successful platform-key reviews |

The atomic dequeue uses a Lua script that `RPOP`s the item from
`ai:queue:pending` and `LPUSH`es it to `ai:queue:inflight` in a single
operation, preventing double-processing even under concurrent workers. The
dispatch timestamp (`ZADD ai:queue:inflight:times`) is a separate follow-up
command.

---

## 4. Database tables

| Table | Relevant columns | Purpose |
|-------|-----------------|---------|
| `arena_ai_review_requests` | `submission_id`, `user_id`, `mode`, `key_source`, `origin`, `credits_charged`, `status`, `failure_reason`, `processing_attempts`, `batch_send_attempts`, `adopted_legacy` | One row per request; freezes mode, key origin and charge. At most one `pending` per submission (partial unique index) |
| `arena_submissions` | `submit_to_ai` (bool) | Derived indicator: set when a request is created, cleared in the transaction that ends it |
| `arena_submission_ai_reviews` | `submission_id`, `ai_response`, `ai_response_at`, `_ai_review_cost`, `used_platform_key` | Stores the completed review result |
| `arena_ai_batch_jobs` | `submission_id`, `request_id`, `openai_batch_id`, `local_status`, `openai_status`, `input_file_id`, `code_file_id`, `statement_file_id`, `error_file_id`, `last_error`, `request_counts_*`, `last_polled_at`, `submitted_at`, `completed_at` | Durable state machine for batch-path jobs (`submitted_at` drives stale detection) |
| `arena_notifications` | `notification_kind`, `source_ref`, `message` | `AI_REVIEW_COMPLETED` or `AI_REVIEW_FAILED` notification row |
| `arena_ai_credit_transactions` | `amount`, `transaction_type`, `submission_id`, `request_id`, `admin_id` | One `consumption` per platform-key request (1 credit in batch, the configured cost online) and at most one `refund` per request (unique index) of the credits it charged. An admin requeue additionally writes an admin-attributed `topup` immediately before its `consumption`, so the owner's balance is unchanged at requeue time |
| `security_events` | `event_type`, `actor_user_id`, `metadata` | Stores `ai_response_redacted` audit rows when output guardrails suppress code-like content |

### 4.1 Review requests (issue #298)

Every request has a record in `arena_ai_review_requests`. It freezes, at request
time, the delivery `mode` (`batch`/`online`), the `key_source` (`platform`/`user`)
and `credits_charged`; recovery, refunds, the admin history and the requeue read
it instead of the user profile, so a personal key added later is never used for a
credit-paid request and the reverse.

**Single terminal transition.** `aiassistant/request_lifecycle.py` is the only
code that ends a request. `complete_request` / `fail_request` run a conditional
`pending → completed|failed|expired` update first and perform their effects
(review row, refund of `credits_charged` linked to the request, notification,
`submit_to_ai` clear, closing a still-`staged` batch row) only in the transaction
where that update took effect. Duplicated or concurrent events — a failure
delivered twice, success racing failure, a late event of an old request — find
the request terminal and do nothing.

**Queue isolation.** The queue item and hash key are the request id, so two
requests of one submission never share Valkey state; cleanup, inflight removal
and requeue of one cannot touch the other. Legacy jobs keep the submission id and
no `request_id`.

**Adoption of legacy state.** A job without `request_id`, a flagged submission
without a pending request, or a staged/submitted/polling batch row with a NULL
`request_id` is adopted once, under the user then submission locks, into a
request with `adopted_legacy=true`. Adoption never debits: an unrefunded, unlinked
`consumption` is linked to the request and defines `credits_charged`; without one
the request records 0 credits (logged) and no refund can be invented. Mode is
`batch` for platform, `online` for user key; the key origin comes from the job
hint, then from evidence (active batch row, unrefunded consumption), and only
then from the profile. A legacy event never binds a request that is not itself
adopted.

**Batch event identity.** An OpenAI result or failure names a batch, and only the
`arena_ai_batch_jobs` row submitted in *that* batch may receive it (looked up by
`submission_id` + `openai_batch_id`; the stale-expiry claim is filtered the same
way). Once a re-request has replaced the row, a delayed event of the old batch
finds no row and is dropped, so it can neither complete nor fail the newer
request. Legacy rows are adopted *before* the poller changes their status, and
the handlers link the original row to the request, so `request_id` is never left
NULL on a row that went terminal. The reconciler treats a job carried under the
submission id as the presence of an adopted legacy request.

**Durable attempt budget.** `processing_attempts` is incremented atomically before
each processing attempt, bounded by `1 + NOCA_AI_MAX_REQUEUE_COUNT` (four with
the default). The fourth attempt may still succeed; if it fails recoverably — or
crashes and the reaper finds the budget spent — the request fails with a refund.
`batch_send_attempts` is a separate counter for batch preparation/send while
`staged` with the same bound; losing Valkey or restarting the worker resets
neither. Recoverable failures while preparing submission data, uploading files,
or creating the batch keep requests staged only while attempts remain. Failure
on the last attempt ends the affected requests with a refund and notification
in the same cycle.

**OpenAI error classification** (online path and batch send):

| Error | Outcome |
|-------|---------|
| `AuthenticationError`, `PermissionDeniedError` | Terminal at once. Platform key: failure + refund, logged as an operational error. Personal key: failure, no refund, key-invalid notification |
| `BadRequestError`, `NotFoundError`, `UnprocessableEntityError` | Terminal at once (a retry cannot succeed); failure + refund |
| Rate limit, timeout, connection, 5xx, anything else | Recoverable: retried (reaper / next flush window) until the attempt budget is spent, then failure + refund |
| Platform key not configured | Terminal failure + refund, both modes (also for `staged` rows in the flusher) |
| Personal key removed after the request | Terminal failure, 0 credits, key notification |

---

Both paths apply the security guardrails documented in
[AI assistant module](AIASSISTANT.md#security-guardrails). The worker wraps
uploaded source and statement files in untrusted-data boundaries, tells the
model not to follow instructions inside those files, redacts fenced code blocks
and overlong code-like output before storage, and records an
`ai_response_redacted` security event when redaction occurs.

## 5. Online path (fast-track)

Used when `user.ai_api_key` was set at request time (`use_platform_key=False` in the job hash).

```
arena HTTP ──► credit gate passed (user has own API key)
           ──► use_platform_key=False frozen in job hash
           ──► submit_to_ai=True, LPUSH ai:queue:pending
                            │
                    dequeue loop (Lua RPOP → LPUSH)
                            │
                    reads use_platform_key=False from hash
                            │
                    _process_job(use_platform_key=False)
                            │
                      idempotency checks
                      (already reviewed? active batch? → skip)
                            │
                    api_key = user_api_key          ← user's own key
                    is_platform_key = False
                            │
                    _process_job_online()
                            │
                    ┌───────────────────────────────────────┐
                    │  reviewer.call_ai_review()            │
                    │                                       │
                    │  1. write source code to temp file    │
                    │  2. write problem statement to temp   │
                    │  3. files.create(code, user_data)     │
                    │  4. files.create(stmt, user_data)     │
                    │  5. responses.create(                 │
                    │       model, instructions, reasoning, │
                    │       input=[input_file, input_file,  │
                    │              input_image?, input_text]│
                    │     )                                 │
                    │  6. delete both OpenAI files          │
                    │  7. delete both temp files            │
                    └───────────────────────────────────────┘
                            │
                    ┌── AuthenticationError / PermissionDeniedError?
                    │     clear submit_to_ai flag
                    │     store AI_REVIEW_FAILED notification
                    │     complete_arena_ai_review_job()
                    │     (no retry — bad user key)
                    │
                    └── success:
                          store_ai_review_result()
                            → INSERT arena_submission_ai_reviews
                          store_ai_review_completed_notification()
                            → INSERT arena_notifications (AI_REVIEW_COMPLETED)
                          complete_arena_ai_review_job()
```

**Request body structure (OpenAI Responses API):**

```json
{
  "model": "gpt-5.4-mini",
  "instructions": "<SYSTEM_PROMPT>",
  "max_output_tokens": 500,
  "reasoning": { "effort": "<NOCA_AI_OPENAI_REASONING_EFFORT>" },
  "input": [
    {
      "role": "user",
      "content": [
        { "type": "input_file",  "file_id": "<code_file_id>" },
        { "type": "input_file",  "file_id": "<stmt_file_id>" },
        { "type": "input_image", "image_url": "data:<mime>;base64,..." },  ← only when problem has an image
        { "type": "input_text",  "text": "Analyze the submitted program…<lang_context><interactive_context?>" }
      ]
    }
  ]
}
```

### Interactive problems

When the reviewed submission belongs to a problem with a `VALID` active custom
validator, both paths inline an `<interactive_context>` section into the
`input_text` block (never a separate uploaded file, so the batch file-cleanup
bookkeeping is unchanged). `get_interactive_context()` reads the problem's
validator state, the latest judgment verdict, the retained deciding attempt
(`arena_submission_interactive_attempts` — the judge keeps only the last executed
case's rows), and the public author sample interactions. `build_interactive_note()`
renders them: a trusted lead-in (verdict + secret case ordinal + judge crash
reason), the recorded conversation, and up to three author example conversations —
the last two wrapped in untrusted-data boundaries like the source and statement.
Transcripts are head/tail-capped (60+60 lines for the recorded attempt, 40+40 per
sample) on top of the judge's 256 KB cap, and the `truncated` flag is surfaced to
the model. Non-interactive problems are unaffected: the context query returns
`None` and the request shape is identical to before. The `SYSTEM_PROMPT` carries a
matching `# INTERACTIVE PROBLEMS` section teaching the coach to read `> `/`< `
transcripts and map verdicts (TLE → wrong interaction complexity, WA → wrong final
answer or protocol violation, RTE → malformed line / premature exit).

**Cost recording:**  
`cost = (input_tokens / 1_000_000) × OPENAI_INPUT_TOKEN_PRICE + (output_tokens / 1_000_000) × OPENAI_OUTPUT_TOKEN_PRICE`  
Stored as integer micros (`round(cost × 1_000_000)`) in `_ai_review_cost`.
`used_platform_key = False`.

---

## 6. Batch path

Used when the user had no personal API key at request time (`use_platform_key=True` in the job hash). One `ai_backend_credits` credit was consumed atomically by the Arena HTTP layer before enqueuing. Requires `NOCA_AI_OPENAI_API_KEY` to be set on the worker side.

### 6.1 Staging phase (dequeue loop)

The dequeue loop makes no OpenAI call for platform-key jobs. It stages the job
in PostgreSQL and completes the Valkey job; the batch flusher loop (§6.2)
submits it to OpenAI later.

```
dequeue loop → reads use_platform_key=True from hash
             → _process_job(use_platform_key=True)
                    │
              _process_job_batch()       ← no OpenAI calls here
                    │
              (a) insert_staged_batch_job()
                    → INSERT arena_ai_batch_jobs (local_status = 'staged')
              (b) complete_arena_ai_review_job()
                    → remove pending and inflight entries, dispatch
                      timestamp, and job hash from Valkey
```

> **Crash safety:** `(a)` writes the DB row before `(b)` removes the Valkey
> job state. If the process crashes between the two, the reaper re-enqueues
> the job. On re-processing, the idempotency guard detects the non-terminal
> (`staged`) `arena_ai_batch_jobs` row and skips without creating a duplicate.

### 6.2 Windowed flush (batch flusher loop)

The batch flusher loop wakes every `5 × AI_BATCH_POLL_INTERVAL_SECONDS`
(default 25 minutes), or immediately on the signed `flush-now` worker command.
Each cycle collects every `staged` row and submits all of them as **one**
multi-item OpenAI batch, so several submissions share a single
`openai_batch_id`. If nothing is staged, the cycle is a no-op.

```
run_batch_flusher_loop()
    │
    └── every flush window (or flush-now trigger):
            get_staged_batch_jobs()  ← rows where local_status = 'staged'
                │
                └── staged rows exist and NOCA_AI_OPENAI_API_KEY is set:
                        build one StagedItem per row
                          (submission, problem statement, preferred language,
                           interactive context)
                        submit_windowed_batch()
                          1. per item: write wrapped source and statement
                             temp files
                          2. per item: files.create(code, purpose="user_data")
                          3. per item: files.create(stmt, purpose="user_data")
                          4. one JSONL line per item:
                             { "custom_id": submission_id,
                               "method": "POST",
                               "url": "/v1/responses",
                               "body": { model, instructions,
                                         max_output_tokens, reasoning,
                                         input: [input_file, input_file,
                                                 input_image?, input_text] } }
                          5. files.create(jsonl, purpose="batch")
                             → shared input_file_id
                          6. batches.create(endpoint="/v1/responses",
                                            completion_window="24h")
                             → shared openai_batch_id
                          7. delete all temp files from disk
                          *** OpenAI files are NOT deleted here ***
                        mark_staged_jobs_submitted()
                          → every flushed row: local_status = 'submitted',
                            shared openai_batch_id and input_file_id,
                            per-item code_file_id and statement_file_id
```

Staged rows whose submission no longer exists are skipped and left `staged`.
If the flusher crashes after `batches.create` but before
`mark_staged_jobs_submitted` commits, the staged rows are unchanged and the
next window submits a fresh batch; the orphaned OpenAI batch is an accepted
side effect.

### 6.3 `arena_ai_batch_jobs` local status state machine

```
                  [staged]   (dequeue loop insert; excluded from polling)
                      │  batch flusher window (§6.2)
                      ▼
                  [submitted]
                      │
          ┌───────────┘  (first poller cycle)
          │
          ▼
       [polling]  ◄─────────────────── (every poll cycle, non-terminal)
          │
          ├── openai_status = "completed"  ──► [completed]
          ├── openai_status = "failed"     ──► [failed]
          ├── openai_status = "expired"    ──► [expired]
          ├── openai_status = "cancelling"
          │   openai_status = "cancelled"  ──► [cancelled]
          │
          └── submitted_at older than AI_BATCH_STALE_HOURS (stale detector):
                  claim ──► [expiring] ──(commit)──► [expired]
```

`expiring` is a transient in-transaction sentinel used only by the stale-batch
detector to atomically claim a row before refunding credit and notifying the
user. At READ COMMITTED isolation other connections never observe it: the row is
invisible until the transaction commits, at which point it is already `expired`.
It is **not** a terminal status (so a crashed mid-expiry row is re-detected and
retried), but it is excluded from the pollable set and from `update_batch_job_poll`.

`staged` rows are excluded from the pollable set as well — they have no OpenAI
batch until the flusher submits one. The `ArenaAIBatchJobStatus` enum also
defines `preparing`, a legacy value written by no current code.

OpenAI statuses that are tracked verbatim in `openai_status`:
`validating`, `in_progress`, `finalizing`, `completed`,
`failed`, `expired`, `cancelling`, `cancelled`.

### 6.4 Polling phase (batch poller loop)

The batch poller loop wakes every `AI_BATCH_POLL_INTERVAL_SECONDS` (default 300 s)
and processes every non-terminal `arena_ai_batch_jobs` row.

```
batch_poller.run_batch_poller_loop()
    │
    └── every AI_BATCH_POLL_INTERVAL_SECONDS:
            _expire_stale_batches()  ← runs first; see §6.5
            get_pending_batch_jobs()  ← rows where local_status NOT IN terminal set
                │
                └── for each job:
                        client.batches.retrieve(openai_batch_id)
                            │
                        update_batch_job_poll()   ← openai_status, last_polled_at,
                                                     request_counts_*, local_status
                            │
                        ┌── non-terminal (in_progress, validating, finalizing)?
                        │     → log and continue to next job
                        │
                        └── terminal status reached:
                                │
                        ┌───── openai_status = "completed"?
                        │           │
                        │   download output_file_id (JSONL)
                        │   for each line (custom_id = submission_id):
                        │       status_code == 200?
                        │           ├── YES: extract output_text from body.output[].content[]
                        │           │         compute cost from body.usage (input+output tokens)
                        │           │         store_ai_review_result()
                        │           │         store_ai_review_completed_notification()
                        │           └── NO:  clear submit_to_ai flag
                        │                     store_ai_review_failed_notification()
                        │
                        │   error_file_id present?
                        │       download error file (JSONL)
                        │       for each line:
                        │           clear submit_to_ai flag
                        │           store_ai_review_failed_notification()
                        │           record error_file_id on batch row
                        │
                        └───── failed / expired / cancelling / cancelled?
                                    clear submit_to_ai flag
                                    store_ai_review_failed_notification()
                                    record last_error on batch row
                                │
                        finalize_batch_job()  ← local_status, completed_at
                        delete_openai_files()
                            delete: input_file_id, code_file_id,
                                    statement_file_id, error_file_id
                            (each deletion guarded by its own try/except —
                             a failure on one does not abort the others;
                             failed deletions are recorded durably via
                             record_batch_cleanup_error)
                │
                └── if at least one batch completed:
                        recompute turnaround statistics from PostgreSQL
                        SET ai:batch:turnaround:stats (one atomic JSON value)
```

The turnaround window contains the 100 most recently stored successful
platform-key reviews. Each duration is the non-negative whole number of seconds
from `arena_ai_batch_jobs.created_at` to
`arena_submission_ai_reviews.ai_response_at`. The persistent JSON payload
contains `version`, `average_seconds`, `median_seconds`, `stddev_seconds`,
`sample_count`, and `updated_at`. If no qualifying reviews exist, the poller
deletes the key. Publication is best-effort and cannot roll back completed
reviews. Arena validates this payload before showing its average, median,
standard deviation, and sample count on the AI credits dashboard. The
platform-credit confirmation modal shows the average and median; both views
render an unavailable state when the key is missing or invalid.

**Cost recording (batch path):**  
`cost = (input_tokens / 1_000_000) × effective_batch_input_price + (output_tokens / 1_000_000) × effective_batch_output_price`  
`effective_batch_*_price` defaults to `OPENAI_*_TOKEN_PRICE / 2` (the ~50 % batch discount).
Overrideable via `NOCA_AI_OPENAI_BATCH_INPUT_TOKEN_PRICE` / `NOCA_AI_OPENAI_BATCH_OUTPUT_TOKEN_PRICE`.  
`used_platform_key = True`.

### 6.5 Stale-batch detector (`_expire_stale_batches`)

OpenAI batch jobs can hang without reaching a terminal status — either because of
a pipeline issue on our side or at OpenAI. When that happens the user's platform
credit is already consumed, `submit_to_ai=True` blocks a re-request, and the
review never arrives. The stale-batch detector runs at the **top of every batch
poll cycle**, before `get_pending_batch_jobs`.

```
_expire_stale_batches()
    │
    threshold = now - AI_BATCH_STALE_HOURS
    get_stale_batch_jobs(threshold)  ← staleness decided PER openai_batch_id:
                                        MAX(submitted_at of non-terminal rows) <= threshold
                                        AND the batch has NO 'completed' row
                                        (expiring rows included → crash recovery)
        │
        └── group by openai_batch_id; for each group:
                claimed = handle_stale_batch()  ← one engine.begin() per submission:
                    claim_batch_job_for_expiry()  → [expiring]  (skip if already claimed/terminal)
                    get_submission_for_review()
                    clear_submit_to_ai_flag()
                    refund_ai_credit_for_submission()   (+1 credit, 'refund' txn row)
                    store_ai_review_stale_notification()
                    finalize_expired_batch_job()  → [expired], completed_at
                │
                if len(claimed) == len(jobs) and platform key:   ← whole group expired only
                    _cancel_and_cleanup()
                        client.batches.cancel(openai_batch_id)   (best-effort)
                        delete_openai_files() per job
                        record_batch_cleanup_error()  ← durable last_error on any failure
```

**Group-level staleness (no partial expiry).** Staleness is decided per
`openai_batch_id`, not per row. A batch is expired only when the *newest* of its
non-terminal rows crossed the threshold (`MAX(submitted_at) <= threshold`), so
legacy rows whose `submitted_at` was backfilled per-row from `created_at` can
never cross independently of their siblings. A batch with any `completed` row is
excluded entirely — its results are arriving and must not be expired or have its
OpenAI files deleted.

**Atomic per-submission expiry.** The claim → refund → notify → finalize sequence
runs in **one transaction per submission**, so a crash mid-step rolls the row back
to its pre-claim status and the next cycle retries. Because the row is only
`expired` after a successful commit, a credit can never be refunded without the row
being finalized, and the atomic claim (`UPDATE … RETURNING` under a row lock)
guarantees no double-refund even with two workers racing. Every
`arena_ai_batch_jobs` row is a platform-key submission, so each stale row always
warrants a refund. When the submission was deleted, the row is still finalized as
`expired` (no credit, no notification).

**Cancellation only on full-group expiry.** `handle_stale_batch` returns the rows
it actually claimed; the OpenAI batch is cancelled and its files deleted only when
this worker expired the *entire* group, so a batch another worker is completing is
never cancelled. Cancellation and file-deletion failures are non-fatal but recorded
durably in `last_error`. The normal poller is protected symmetrically:
`update_batch_job_poll` skips `expiring`/terminal rows and returns the affected-row
count, and `_process_batch` bails when that count is `0` (the batch was already
expired), so a race can never produce both a refund and a stored review.

Configurable via `NOCA_AI_BATCH_STALE_HOURS` (default 24 h).

---

## 7. Stale-job reaper

The reaper loop wakes every `AI_REAPER_INTERVAL_SECONDS` (default 60 s) and
scans `ai:queue:inflight:times` for jobs dispatched more than
`AI_STALE_THRESHOLD_SECONDS` (default 300 s) ago.

```
reaper loop wakes
    │
    get_stale_ai_review_job_ids()
      ← ZRANGEBYSCORE ai:queue:inflight:times 0 (now - stale_threshold)
        │
        └── for each stale submission_id:
                get_ai_review_job_hash()
                    │
                ┌── hash missing?  (worker already finished, ZSET not yet cleaned)
                │     remove_from_ai_review_inflight()
                │     done
                │
                └── hash present:
                        requeue_count = hash.requeue_count + 1
                        use_platform_key = hash.use_platform_key  ← preserved from original job
                    ┌── requeue_count > AI_MAX_REQUEUE_COUNT?
                    │     complete_arena_ai_review_job()
                    │       → delete queue entries, timestamp, and hash
                    │     log warning, discard job
                    │
                    └── remove_from_ai_review_inflight()
                        enqueue_arena_ai_review_job()
                          LPUSH ai:queue:pending  (incremented requeue_count, same use_platform_key)
```

On re-enqueue, `_process_job` runs the idempotency checks again:
- If an `arena_submission_ai_reviews` row now exists → skip (online path completed).
- If a non-terminal `arena_ai_batch_jobs` row exists → skip (batch already submitted).

---

## 8. Idempotency and crash safety

| Scenario | Protection |
|----------|-----------|
| Review requested twice (double-click, or two overlapping first requests) | The request service reads the submission row `SELECT … FOR UPDATE`, so the second request blocks on the first and then sees `submit_to_ai=True`; it returns the pending state without charging a credit and **without enqueueing**. (The route used to re-enqueue on every repeat "to self-heal" — with no dedupe on `ai:queue:pending` that pushed a duplicate, free job per click; removed in #153.) A completed review returns early too |
| Request route crashes (or Valkey enqueue fails) after the `submit_to_ai=True` commit but before the enqueue | The reconciler loop — and only it — finds the flagged submission with no pending/inflight queue presence, no review row, and no active batch job, and re-enqueues it after `NOCA_AI_RECONCILER_GRACE_SECONDS`; worst-case recovery is the grace window plus one sweep interval (≈ 4 min by default) |
| A user floods the request route | Every authenticated `POST` is counted per user in a Valkey fixed window (bucket `arena:ai-review`, `NOCA_ARENA_AI_REVIEW_RATE_LIMIT_*`, default 30 per 10 min) before any database work; over budget the route flashes an error and redirects |
| Re-request after a previous attempt failed (terminal `arena_ai_batch_jobs` row, no review) | Dequeue loop's guard deletes the spent terminal batch row and stages a fresh one instead of skipping; the flusher submits it in the next window |
| Admin requeues the same failed review twice (double-click) | The service re-reads the submission `SELECT … FOR UPDATE` and answers `PENDING` on the second call, so no second credit is granted and no second job is pushed. The dashboard also hides the button once `submit_to_ai` is set |
| Admin requeue commits but the Valkey publish fails | The committed state is left alone and the admin sees a warning. A transport error does not prove the queue rejected the job — the runtime buffers recoverable failures for replay, and the push may have landed before the client lost the response — so clearing `submit_to_ai` could detach an accepted job from its database state and invite a second charge. Flagged-but-unqueued is precisely what the reconciler recovers. Caveat: that recovery re-derives `use_platform_key` from the owner's *current* key, so an owner who added a personal key after the original failure could have it used. Accepted; closing it would mean persisting the frozen mode in PostgreSQL |
| Worker crashes after API call but before `complete_arena_ai_review_job` | Reaper re-enqueues; dequeue loop finds existing `arena_submission_ai_reviews` row and performs terminal cleanup |
| Flusher crashes after `batches.create` but before `mark_staged_jobs_submitted` | Orphaned OpenAI batch and files; the `staged` rows are unchanged, so the next flush window submits a fresh batch (old files must be cleaned manually) |
| Worker crashes after `insert_staged_batch_job` but before `complete_arena_ai_review_job` | Reaper re-enqueues; dequeue loop finds the non-terminal (`staged`) `arena_ai_batch_jobs` row and performs terminal cleanup |
| Batch poller crashes mid-output-processing | `finalize_batch_job` not called; job remains non-terminal; next poller cycle retries the whole output parse (result storage uses `ON CONFLICT DO NOTHING`) |

---

## 9. User notifications

Both paths send an `arena_notifications` row when complete.

| Event | `notification_kind` | When sent |
|-------|-------------------|-----------|
| Review finished successfully | `AI_REVIEW_COMPLETED` | After `store_ai_review_result` |
| Review failed (bad key, provider error, expired batch, per-request failure) | `AI_REVIEW_FAILED` | After `clear_submit_to_ai_flag` |
| Batch went stale (locally expired by the stale detector after `AI_BATCH_STALE_HOURS`) | `AI_REVIEW_FAILED` ("AI review timed out") | After `refund_ai_credit_for_submission`, inside the expiry transaction |

An admin requeue sends **no** notification of its own: the owner already received `AI_REVIEW_FAILED`, and will receive `AI_REVIEW_COMPLETED` when the retry lands.

The Arena HTTP layer reads these rows and displays them in the notification bell.
`source_ref` contains the `submission_id` so the notification links directly to
the submission detail page.

---

## Account deletion coordination

Online and batch result transactions call
`shared.services.arena_account_lifecycle.lock_arena_submission()` before they
store a review, clear its request flag, refund credit, or create the user
notification. The helper locks the owning Arena user before the submission. If
an account deletion already won, the worker treats the missing submission as a
completed queue item and writes no replacement user data. If the worker won,
deletion waits for that transaction and then removes the newly written rows.
The admin route separately removes any remaining Valkey job records after the
database deletion commits; a missed cleanup is harmless because the worker's
database check is authoritative and normal completion/reaper handling removes
the stale queue state.

## 10. UI states

The submission detail page (`arena/template/submissions/submission_detail.html`)
shows one of four states for the AI review section, evaluated in this order:

| Priority | Condition | UI displayed |
|----------|-----------|-------------|
| 1 | `ai_review` row exists | Review text, timestamp, and cost (if recorded) |
| 2 | `batch_local_status` is non-terminal (batch path pending) | "Your review has been queued for batch processing — results are usually ready within a few hours (up to 24 h)" |
| 3 | `submission_submit_to_ai = True` (online path pending) | "AI review pending — you'll be notified when it's ready." |
| 4 | None of the above | "Want some help?" button (opens the "Confirm AI review" modal) |

The batch state is checked before `submit_to_ai` because the flag stays `True`
while a staged or submitted batch is pending — the opposite order would
permanently shadow the batch-queued state.

The admin AI usage dashboard applies the opposite precedence for the same underlying reason: there, `submit_to_ai` is checked **before** the batch status, because a requeued review keeps its spent terminal (`failed`/`expired`) batch row until the worker dequeues the job and deletes it. Without that ordering the row would keep reading Failed and keep offering Requeue for a retry already in flight.

The `batch_local_status` is surfaced by LEFT JOINing `arena_ai_batch_jobs` in
the submission detail query (`arena/routes/submissions.py`).

---

## 11. Configuration reference

| Variable | Default | Description |
|----------|---------|-------------|
| `NOCA_AI_OPENAI_API_KEY` | *(unset)* | Platform-level API key. Unset = batch path inactive; user keys only |
| `NOCA_AI_OPENAI_MODEL` | `gpt-5.4-mini` | OpenAI model for all reviews |
| `NOCA_AI_OPENAI_MAX_OUTPUT_TOKENS` | `500` | Maximum output tokens per review |
| `NOCA_AI_OPENAI_REASONING_EFFORT` | `medium` | Reasoning effort for the Responses API (`none`, `low`, `medium`, `high`, `xhigh`) |
| `NOCA_AI_OPENAI_INPUT_TOKEN_PRICE` | `0.75` | USD per 1M input tokens (online path cost recording) |
| `NOCA_AI_OPENAI_OUTPUT_TOKEN_PRICE` | `4.50` | USD per 1M output tokens (online path cost recording) |
| `NOCA_AI_OPENAI_BATCH_INPUT_TOKEN_PRICE` | *(unset — half of online)* | USD per 1M input tokens (batch path). Defaults to `OPENAI_INPUT_TOKEN_PRICE / 2` |
| `NOCA_AI_OPENAI_BATCH_OUTPUT_TOKEN_PRICE` | *(unset — half of online)* | USD per 1M output tokens (batch path). Defaults to `OPENAI_OUTPUT_TOKEN_PRICE / 2` |
| `NOCA_AI_POLL_INTERVAL_SECONDS` | `5.0` | Seconds between queue polls when `ai:queue:pending` is empty |
| `NOCA_AI_STALE_THRESHOLD_SECONDS` | `300.0` | Age in seconds after which an inflight job is treated as stale |
| `NOCA_AI_REAPER_INTERVAL_SECONDS` | `60.0` | Seconds between reaper scans |
| `NOCA_AI_MAX_REQUEUE_COUNT` | `3` | Maximum re-enqueue attempts before discarding a stale job |
| `NOCA_AI_BATCH_POLL_INTERVAL_SECONDS` | `300.0` | Seconds between batch poller cycles (60–3600) |
| `NOCA_AI_BATCH_STALE_HOURS` | `24` | Hours after `submitted_at` before a non-terminal batch job is locally expired (refund + notify + cancel), 1–168 |
| `NOCA_AI_RECONCILER_INTERVAL_SECONDS` | `120.0` | Seconds between reconciler sweeps for jobs lost after commit (min 10) |
| `NOCA_AI_RECONCILER_GRACE_SECONDS` | `120.0` | Minimum age before a flagged submission is reconciled, to avoid racing a fresh enqueue (min 10) |
| `NOCA_AI_RECONCILER_BATCH_SIZE` | `100` | Maximum lost jobs re-enqueued per reconciler sweep (1–1000) |
| `NOCA_ARENA_AI_REVIEW_RATE_LIMIT_ENABLED` | `true` | *(Arena)* Cap AI review requests per user on `POST /submissions/{id}/request-ai-review` |
| `NOCA_ARENA_AI_REVIEW_RATE_LIMIT_MAX_REQUESTS` | `30` | *(Arena)* Requests accepted per user in each fixed window, whatever the outcome |
| `NOCA_ARENA_AI_REVIEW_RATE_LIMIT_WINDOW_SECONDS` | `600` | *(Arena)* Fixed-window length in seconds |
| `NOCA_CRYPTO_ENV_FILE` | `.env.crypto` | Path to the crypto env file required for `EncryptedString` decryption of user API keys |
