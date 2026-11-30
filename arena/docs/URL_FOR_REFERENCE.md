# Arena url_for() Reference

Quick lookup for writing new Arena templates or debugging `url_for` calls.
All names are stable — changing a route's path no longer breaks templates.

## PDF rendering errors

Browser navigation explicitly accepting `text/html` receives a branded HTML
`503` page with the heading **PDF temporarily unavailable**, a safe message,
and a **Try again** link to the current URL. Non-HTML clients and AJAX
requests keep the JSON `{"detail": ...}` response, even when AJAX accepts
HTML. Worker, queue, timeout, and spool failures retain `Retry-After: 5`;
unconfigured rendering returns `503` without that header.

A valid cached PDF is served without consulting renderer presence or Valkey.
On a cache miss, the shared waiter checks the existing renderer live markers
before creating or enqueuing a job. If none is active, generation is refused
immediately. If presence is unknown because the lookup fails or times out,
generation is also refused, with a generic infrastructure message rather
than a claim that no worker exists. Both refusals use the same `503` HTML/JSON
contract and `Retry-After: 5` above. The lookup has a one-second cap within
the existing `min(NOCA_RENDER_JOB_TTL_SECONDS, 30)` request budget. A worker
can disappear afterwards, so the normal bounded render wait still applies.

This contract applies to `arena_problem_print`
(`/problems/{arena_number}/print`), `arena_problem_editorial_print`
(`/problems/{arena_number}/editorial/print`),
`arena_class_problem_set_report_print`
(`/classes/{class_id}/problem-sets/{set_id}/report/print`), and
`arena_class_problem_set_report_student_evolution_print`
(`/classes/{class_id}/problem-sets/{set_id}/report/student/{user_id}/problems/{problem_id}/evolution/print`).
The page reuses the existing 5xx capybara (`500.webp`), because the PDF
service is temporarily unavailable rather than the requested page missing.

## Static Assets

| `url_for` call | Generated path | Mount name |
|---|---|---|
| `request.url_for('arena_static_css', path='<file>.css')` | `/static/css/<file>.css` | `arena_static_css` |
| `request.url_for('arena_static_js', path='<file>.js')` | `/static/js/<file>.js` | `arena_static_js` |
| `request.url_for('static_shared_js', path='<file>.js')` | `/static/shared-js/<file>.js` | `static_shared_js` |
| `request.url_for('static_shared_css', path='<file>.css')` | `/static/shared-css/<file>.css` | `static_shared_css` |
| `request.url_for('static_shared_img', path='<file>')` | `/static/shared-img/<file>` | `static_shared_img` |
| `request.url_for('arena_static_img', path='<file>')` | `/static/img/<file>` | `arena_static_img` |
| `request.url_for('static_vendor', path='<file>')` | `/static/vendor/<file>` | `static_vendor` |
| `request.url_for('static_vendor', path='img/state-flags/<code>.svg')` | `/static/vendor/img/state-flags/<code>.svg` | `static_vendor` |
| `request.url_for('static_webfonts', path='<file>')` | `/static/webfonts/<file>` | `static_webfonts` |
| `request.url_for('arena_medal', band='<gold|silver|bronze>')` | `/assets/medal/<band>` | `arena_medal` |

## Health Route (`health.py`)

Use this endpoint for runtime health probes.

| Hardcoded path | Endpoint name | Path params | File |
|---|---|---|---|
| `GET /health` | `arena_health` | — | `health.py` |

## Help Routes (`arena/routes/help.py`)

| Hardcoded path | Endpoint name | Path params | File |
|---|---|---|---|
| `GET /help` | `arena_help_index` | — | `help.py` |
| `GET /help/rating` | `arena_help_rating` | — | `help.py` |
| `GET /help/rating/difficulty-distribution` | `arena_help_difficulty_distribution` | — | `help.py` |
| `GET /help/languages` | `arena_help_languages` | — | `help.py` |
| `GET /help/similarity` | `arena_help_similarity` | — (explains the report's force graph in `#graph`) | `help.py` |

Use `request.url_for("arena_help_similarity")` for **How to read this report**
on the similarity report and pair screen. The guide and its Help menu/index
entries are restricted to `ARENA_JUDGE` and `ARENA_ADMIN`. The handler explicitly
guards this route despite the public `/help/*` prefix. Guests are redirected
to login with `next`; other authenticated roles return to `arena_dashboard`
with a permission warning. The guide response is private and not cached.

## Legal Routes (`arena/routes/legal.py`)

| Hardcoded path | Endpoint name | Path params | File |
|---|---|---|---|
| `GET /legal/terms` | `arena_terms_of_service` | — | `legal.py` |
| `GET /legal/privacy` | `arena_privacy_policy` | — | `legal.py` |

## Announcement Routes (`arena/routes/announcements.py`)

The public list and detail retain the full Arena history. Compulsory modals
include only unacknowledged required notices published strictly after the active
account's latest activation; missing activation dates yield no compulsory
notices. See [the route behavior](ROUTES.md#announcements-arenaroutesannouncementspy).

| Hardcoded path | Endpoint name | Path params | File |
|---|---|---|---|
| `GET /announcements` | `arena_announcement_list` | Query: `page=` | `announcements.py` |
| `GET /announcements/{announcement_id}` | `arena_announcement_detail` | `announcement_id=`; query: `page=` (list page for the Back link) | `announcements.py` |
| `POST /announcements/{announcement_id}/acknowledge` | `arena_announcement_acknowledge` | `announcement_id=`; form: `acknowledge` (checkbox) | `announcements.py` |

## Problem routes (`arena/routes/problems.py`, `arena/routes/problem_editorial.py`, `arena/routes/problem_problem_sets.py`)

**User Solves** and `solvers_asc` / `solvers_desc` use the last rating cycle's
`solved_users`, also used for the AC-rate numerator, on both the global and
collection lists and their Previous/Next navigation. Counts normally refresh
daily (`NOCA_RATING_INTERVAL`); worker delays can make them older. A missing
rating row or cached zero displays a dash and sorts as zero, with number
ascending as the solver-sort tie-breaker. Positive counts do not require the
minimum difficulty display threshold. The **Favorites** column and
`favorites_asc` / `favorites_desc` likewise use the last cycle's cached
`favorite_users` (owner included), including in Previous/Next navigation and
on `/admin/problems`; a missing rating row or zero displays a dash and sorts as
zero. The **Source** column and `source_asc` / `source_desc` sort the free-text
source case-insensitively, with number ascending as the tie-breaker, on both
public lists, their Previous/Next navigation, and `/admin/problems`; problems
without a source display a dash and come last in both directions. Long sources
are clipped to one line with an ellipsis and keep their full text on hover. The
personal **Solved?** marker and the viewer's favorite heart remain live.

| `url_for` call | Generated path | Notes |
|---|---|---|
| `request.url_for('arena_problem_list')` | `/problems` | Query: `search`, `sort_by` (`relevance`, `number_asc`, `number_desc`, `title_asc`, `title_desc`, `solvers_asc`, `solvers_desc`, `favorites_asc`, `favorites_desc`, `rating_asc`, `rating_desc`, `source_asc`, `source_desc`), `category_slugs`, `collection` (one slug; nonblank legacy scope 302 to collection path preserving supported filters and repeated categories, 404 when unknown), `language`, `judge_type` (`standard`/`interactive`/`checker`; any other value means all judge types), `source` (exact trimmed source, case-sensitive; `__none__` = no source; an unknown value lists nothing), `page`; omitted sort defaults to relevance while searching and number ascending otherwise |
| `request.url_for('arena_collection_index')` | `/collections` | Public collection index; no query params. Cards show logo/fallback, name with enabled count in English, and rendered Markdown preview limited visually to three lines; link to `arena_collection_problem_list` with a path slug |
| `request.url_for('arena_collection_problem_list', slug=S)` | `/problems/c/{S}` | Public collection catalogue; fixed path scope; same search/category/language/judge-type/source/sort/page fields as global list; the Source select offers only the collection's sources. Unknown slug: 404. |
| `request.url_for('arena_collection_problem_detail', slug=S, arena_number=N)` | `/problems/c/{S}/{N}` | Protected detail; same `back_*` filters including `back_judge_type`, `back_source`, and explicit number sorting during search; ignores conflicting query collection scope. Readable out-of-list anchors retain filtered neighbours. Stale membership: canonical 302 after auth/access, preserving query state and the existing origin collection via `back_collection_slug`; unknown collection scope resets `back_page` to 1. The Back link appends `#<problem_id>` (the internal UUID) to highlight the problem row on return to the list. |
| `request.url_for('arena_collection_logo', collection_id=ID)` | `/collections/{ID}/logo` | Public processed image, stable UUID key; append `?v=<updated_at>` in HTML. Missing collection/logo: 404; ETag/304 supported. |
| `request.url_for('arena_problem_detail', arena_number=N)` | `/problems/{N}` | Query: `back_page`, `back_search`, `back_sort_by`, `back_category_slugs`, `back_language`, `back_collection_slug` (scalar; restored as `?collection=` on the way back to the list), `back_judge_type` (restored as `?judge_type=`; also keeps the prev/next arrows inside that judge type), `back_source` (restored as `?source=`; also keeps the prev/next arrows inside that source). The displayed collection name links to `/problems/c/{slug}`. The Back link appends `#<problem_id>` (the internal UUID) to highlight the problem row on return to the list. Standard and output-checker samples show in full under the problem lock (#393), or a "temporarily unavailable" notice on lock/journal refusal. |
| `request.url_for('arena_problem_print', arena_number=N)` | `/problems/{N}/print` | Inline A4 PDF from the renderer (Arena header, metadata, statement, samples, limits); requires auth. Checker samples print their public output; `503` + `Retry-After` if test data is unavailable (#393). |
| `request.url_for('arena_problem_editorial_view', arena_number=N)` | `/problems/{N}/editorial` | Standalone Markdown editorial viewer with problem number/title, plain author and optional affiliation, collection, categories, and a Print PDF action, opened in a new tab from the detail page; requires auth; 404 unless the problem has an editorial and its `editorial_release_policy` gate passes (`always`, or `after_ac` with the current user already AC'd) Editorial Markdown may link to and embed external HTTP(S) images; this document relaxes `img-src` and loads images with `referrerpolicy="no-referrer"`. |
| `request.url_for('arena_problem_editorial_print', arena_number=N)` | `/problems/{N}/editorial/print` | Inline editorial PDF through the renderer; same access and release gates as the viewer, with the problem export rate limit. |
| `request.url_for('arena_problem_rating_history_public', arena_number=N)` | `/problems/{N}/rating-history` | Returns JSON `{history:[…]}`; requires auth despite the endpoint name |
| `request.url_for('arena_problem_statistics', arena_number=N)` | `/problems/{N}/statistics` | Per-problem statistics page |
| `request.url_for('arena_problem_statistics_data', arena_number=N)` | `/problems/{N}/statistics.json` | Returns the precomputed statistics payload, or `{}`. Solver names are re-resolved through the age shield, so a shielded solver is named by their handle and carries no `profile_url` |
| `request.url_for('arena_problem_sample_testcases_zip', arena_number=N)` | `/problems/{N}/sample-testcases.zip` | Returns `application/zip` download of the sample (non-secret) test cases (Layout A) built from a locked snapshot and streamed via `PinnedFileResponse`; requires auth, returns `409` if a required checker sample file is missing, and `503` + `Retry-After` on refusal (#393) |
| `request.url_for('arena_problem_export', arena_number=N)` | `/problems/{N}/export` | Returns `application/zip` download of the public problem package (not importable), built from a locked snapshot and streamed via `PinnedFileResponse`; `503` + `Retry-After` on refusal (#393) |
| `request.url_for('arena_problem_submit', arena_number=N)` | `/problems/{N}/submit` | POST only; requires auth; form fields `language_id`, `source_code`, and `problem_set_id` (ties the submission to a problem set so its teacher can see it; omitted = private). Normally optional, offered as an opt-in checkbox; on a disabled or retired problem the detail page sends it as a fixed hidden field, because the service accepts no submission without it A `problem_set_id` naming a set whose membership is already frozen, or whose language policy excludes `language_id`, is refused. |
| `request.url_for('arena_problem_problem_set_add', arena_number=N)` | `/problems/{N}/problem-sets` | POST only; exact `ARENA_JUDGE` role and teacher-owned eligible set required; form field `problem_set_id`, optional `back_page`, `back_search`, `back_sort_by`, repeatable `back_category_slugs`, `back_collection_slug`, `back_language`, `back_judge_type`, `back_source`, and `back_collection_path`; contextual or canonical success/error return (303); both modes validate collection scope and discard unknown slugs with page reset to 1 |
| `request.url_for('arena_problem_toggle_favorite', arena_number=N)` | `/problems/{N}/favorite` | POST only; requires auth; returns `{"is_favorite": bool}`; guests get 401 |
| `request.url_for('arena_problem_request_removal', arena_number=N)` | `/problems/{N}/request-removal` | POST only; requires auth; owner without edit rights only; notifies all ARENA_ADMINs |

## Public Routes (`arena/routes/root.py`)

| Hardcoded path | Endpoint name | Path params | File |
|---|---|---|---|
| `GET /` | *(redirect, no name)* | — | `root.py` |
| `GET /dashboard` | `arena_dashboard` | — (public; authenticated users additionally see recent notices from their actively registered or owned classes; the leaderboard shows pseudonymous handles unless an adult opted in to their legal name) | `root.py` |
| `GET /assets/medal/{band}` | `arena_medal` | `band=` | `root.py` |
| `GET /<favicon asset>` | `arena_favicon_<file>` *(not used in templates; base templates reference the literal root paths)* | — | `root.py` |
| `GET /live` | `arena_live` | — | `live.py` |
| `GET /live/feed.json` | `arena_live_feed` | — | `live.py`; `language_icon_svg_url` resolves Devicon and custom PyPy SVGs locally |
| `GET /live/events` | `arena_live_events` | — | `live.py` (answers `429` when the IP/user already holds `NOCA_ARENA_SSE_MAX_PER_*` open streams) |

The `arena_live_feed` snapshot supplies separate affiliation and origin data.
Brazilian origins include the user's UF and local state-flag URL when available.

## Submission Routes (`arena/routes/submissions.py`)

| `url_for` call | Generated path | Notes |
|---|---|---|
| `request.url_for('arena_submission_diagnostics_summary', submission_id=ID)` | `/submissions/{ID}/diagnostics/summary` | `ARENA_ADMIN` only (`require_arena_admin`); HTML fragment re-rendering the diagnostics summary of the active judgment, interactive or standard; `404` for an unjudged submission |
| `request.url_for('arena_submission_diagnostics_cases', submission_id=ID, dispatch_id=DID)` | `/submissions/{ID}/diagnostics/dispatches/{DID}/cases` | `ARENA_ADMIN` only; HTML fragment with 50 case attempts per page (`?page=N`); `404` when the dispatch does not belong to the submission's active judgment |
| `request.url_for('arena_submission_detail', submission_id=ID)` | `/submissions/{ID}` | Requires auth; direct access is owner-only unless `ARENA_ADMIN`, while an authorized class-report drill-down may add `back_context=student_report` (or `student_evolution` from the evolution page, or `similarity_pair` with `sim_peer` and the `sim_*` reading from the similarity pair screen, which is revalidated against the stored pair), `back_class_id`, `back_set_id`, and `back_user_id` to show the report return link. Those query values are navigation-only and checked against the persisted submission. The class navigation context (`page`, `sort`, `direction`, `back_*` list state) may be appended too and is carried onto the return link and through the feedback forms. Participant and teacher views suppress internal judge diagnostics and show a safe repair message for held judgments; admins retain raw operator detail and can expand the **Judgment diagnostics** card, which starts collapsed. The owner confirms AI review requests in a balance-preview modal and sees pending, batch-queued, or completed review states for non-AC submissions. The page shows the judgment's stopping case only, numbered as the judgment ran it, and no expected-output diff for an output-checker problem (#381) or when its expected output is not provably the one the judgment ran (#14). On an output-checker problem, an `ARENA_ADMIN` or a `can_edit` owner of the problem sees every retained checker attempt; other admitted viewers see the checker's clean feedback and a generic internal-judging-failure message in place of an internal checker failure's staff summary (#15). For `WA` and `PE`, the checker panel also shows the program's captured stdout excerpt from the stopping case when available |
| `request.url_for('arena_submission_source_download', submission_id=ID)` | `/submissions/{ID}/source` | Downloads the raw source code as a UTF-8 attachment. Uses the same owner/admin authorization as the detail page; authorized class-report viewers must forward `back_context`, `back_class_id`, `back_set_id`, and `back_user_id` |
| `request.url_for('arena_submission_request_ai_review', submission_id=ID)` | `/submissions/{ID}/request-ai-review` | POST only; owner-only (no admin bypass); idempotent (a pending submission is never re-enqueued); capped per user by `NOCA_ARENA_AI_REVIEW_RATE_LIMIT_*` (danger flash + 303 over budget); form field `mode` (`batch` default, `online`; unknown → `batch`; ignored with a personal key); requires `ai_api_key` or enough `ai_backend_credits` for the mode (1 batch, `NOCA_ARENA_AI_ONLINE_REVIEW_CREDIT_COST` online); creates an `arena_ai_review_requests` row and consumes the mode's credits when using the platform key |
| `request.url_for('arena_submission_teacher_feedback', submission_id=ID)` | `/submissions/{ID}/teacher-feedback` | POST only; manager-only (set's teacher or ARENA_ADMIN); non-AC, set-tied submissions; upserts feedback and notifies the student; `back_class_id`/`back_set_id`/`back_user_id`/`back_context` form fields are navigation-only |
| `request.url_for('arena_class_problem_set_student_feedback_save', class_id=ID, set_id=ID, user_id=ID)` | `/classes/{class_id}/problem-sets/{set_id}/report/student/{user_id}/feedback` | POST only; manager-only; saves one student's Markdown overall feedback (at most 64 KB per Graphviz diagram) for a problem set and notifies that student |
| `request.url_for('arena_class_problem_set_student_feedback_remove', class_id=ID, set_id=ID, user_id=ID)` | `/classes/{class_id}/problem-sets/{set_id}/report/student/{user_id}/feedback/remove` | POST only; manager-only; removes one student's overall problem-set feedback |
| `request.url_for('arena_submission_force_rejudge', submission_id=ID)` | `/submissions/{ID}/force-rejudge` | POST only; ARENA_ADMIN-only; supersedes the active judgment, queues a new one, and enqueues a fresh judging job; refused with a warning flash while the active judgment is queued or being judged and not held; rendered as a confirmation modal on the submission detail page; module `arena/routes/submission_rejudge.py` |

## Notification Routes (`arena/routes/notifications.py`)

| Hardcoded path | Endpoint name | Path params | File |
|---|---|---|---|
| `GET /arena/notifications` | `arena_notifications_list` | — | `notifications.py` |
| `POST /arena/notifications/read-all` | `arena_notifications_mark_all_read` | — | `notifications.py` |
| `POST /arena/notifications/{notification_id}/read` | `arena_notification_mark_read` | `notification_id=` | `notifications.py` |

Notification destinations are not stored URLs: `arena/services/notification_links.py`
derives them with `request.url_for` from each kind's route name and `context`
keys (for example `arena_submission_detail(submission_id)` or
`arena_user_profile` with `tab=badges`). Templates call the
`arena_notification_url(request, notif)` global; never build a notification link
inline.

## Presence Routes (`arena/routes/presence.py`)

| Hardcoded path | Endpoint name | Path params | File |
|---|---|---|---|
| `POST /arena/presence/heartbeat` | `arena_presence_heartbeat` | — | `presence.py` |
| `POST /arena/presence/status` | `arena_presence_status` | body `{"ids": [...]}` | `presence.py` |

## Class Routes (`arena/routes/classes.py`)

The management flow carries a navigation context: `page`, `sort`, and
`direction` belong to the list of the active tab, and `back_page`,
`back_search`, `back_sort`, and `back_direction` hold the state of the parent
`/classes/manage` list. In Python, build these URLs with the helpers in
`arena/routes/class_route_guards.py` (`class_manage_url`,
`classes_manage_list_url`, `problem_set_list_url`, `problem_set_manage_url`,
`problem_set_report_url`, `with_nav_context`) instead of assembling the query by
hand. In templates, append the `nav_params` or `back_params` mapping with
`.include_query_params(**nav_params)`, and include
`classes/_nav_context_fields.html` in every form.

| `url_for` call | Generated path | Notes |
|---|---|---|
| `request.url_for('arena_classes_index')` | `/classes` | Classes landing page with choice cards |
| `request.url_for('arena_classes_registered')` | `/classes/registered` | Registered classes; query: `search`, `sort`, `direction`, `page` |
| `request.url_for('arena_classes_open')` | `/classes/open` | Open for registration; query: `search`, `teacher_id`, `sort`, `direction`, `page` |
| `request.url_for('arena_classes_manage')` | `/classes/manage` | Manage classes (judges/admins only); query: `search`, `sort`, `direction`, `page` |
| `request.url_for('arena_class_manage', class_id=ID)` | `/classes/{ID}/manage` | Teacher/admin class management page with a persistent class details panel above the tabs; query: `tab` (`students`\|`problem-sets`\|`board`; default `students`, including missing, unknown, or former `details` values), the active tab's `page`, `sort`, `direction` (the `board` tab takes `page` only), and `back_*`. Build tab URLs with `class_manage_url()` |
| `request.url_for('arena_class_new')` | `/classes/new` | Judge/admin create form |
| `request.url_for('arena_class_create')` | `/classes/new` | POST only |
| `request.url_for('arena_class_teacher_autocomplete')` | `/classes/teachers/autocomplete` | Authenticated JSON endpoint; query: `q`. Admins see all judges; regular users see affiliation-matching judges. |
| `request.url_for('arena_class_detail', class_id=ID)` | `/classes/{ID}` | Student-facing class page; query: `tab` (`board`\|`problem-sets`, default `board`) and, on the board tab, `page`. Build tab URLs with `class_detail_url()` from `arena/routes/class_route_guards.py`, which omits the default tab and the first page and appends the row fragment |
| `request.url_for('arena_class_board_new', class_id=ID)` | `/classes/{ID}/board/new` | Teacher/admin publication form of a class notice, with the compulsory and email options; optional `back_*` query params |
| `request.url_for('arena_class_board_publish', class_id=ID)` | `/classes/{ID}/board` | POST only; `title`, `body`, `required` (checkbox, compulsory notice), `send_email` (checkbox, also email the notice; one per teacher and class per `NOCA_ARENA_CLASS_ANNOUNCEMENT_EMAIL_INTERVAL_SECONDS`, admins exempt), `confirm_permanent`, plus `back_*` |
| `request.url_for('arena_class_board_detail', class_id=ID, announcement_id=NID)` | `/classes/{ID}/board/{NID}` | One class notice, with the tracking section and an unpaginated grid of recipient cards in collapsible groups, ordered by full name within each group (Pending first and expanded; Seen/Acknowledged second and collapsed) below its body for whoever manages the class (anchor `#notice-tracking`), and for a notice published with email an **Email delivery** summary (`#notice-email-status`, managers only); query: `page` (list page to return to) and, from the management tab, `origin=manage` plus `back_*`. Board rows add them through `board_link_params()` in `arena/routes/class_board_listing.py` |
| `request.url_for('arena_class_board_view', class_id=ID, announcement_id=NID)` | `/classes/{ID}/board/{NID}/view` | POST only, no body; 204. Records the caller's first view of a compulsory notice. Called by `arena-announcement-required.js` when the mandatory-notice pop-up is shown; the partial exposes it as `data-view-url` |
| `request.url_for('arena_class_board_acknowledge', class_id=ID, announcement_id=NID)` | `/classes/{ID}/board/{NID}/acknowledge` | POST only; form: `acknowledge` (checkbox). Form target of the mandatory-notice pop-up for a class notice; 303 back to the same-origin `Referer` |
| `request.url_for('arena_class_request_registration', class_id=ID)` | `/classes/{ID}/request-registration` | POST only; creates in-app notification + best-effort email to teacher |
| `request.url_for('arena_class_edit', class_id=ID)` | `/classes/{ID}/edit` | Judge/admin edit form; optional `back_*` query params |
| `request.url_for('arena_class_update', class_id=ID)` | `/classes/{ID}/edit` | POST only; form also sends `back_*` |
| `request.url_for('arena_class_members', class_id=ID)` | `/classes/{ID}/members` | Legacy; redirects (303) to `arena_class_manage` with `tab=students`, preserving the query. Link to the tab directly in new code |
| `request.url_for('arena_class_members_add', class_id=ID)` | `/classes/{ID}/members` | POST only; form fields: repeated `student_ids` plus the navigation context; creates CLASS_MEMBERSHIP_ADDED in-app notification + best-effort email per added student |
| `request.url_for('arena_class_member_student_autocomplete', class_id=ID)` | `/classes/{ID}/members/autocomplete` | Teacher/admin JSON endpoint; query: `q` |
| `request.url_for('arena_class_problem_set_list', class_id=ID)` | `/classes/{ID}/problem-sets` | Legacy; redirects (303) to `arena_class_manage` with `tab=problem-sets`, preserving the query. Link to the tab directly in new code |
| `request.url_for('arena_class_problem_set_create', class_id=ID)` | `/classes/{ID}/problem-sets` | POST only; form also sends the navigation context |
| `request.url_for('arena_class_full_report', class_id=ID)` | `/classes/{ID}/problem-sets/report` | Teacher/admin class-wide students x problem-sets report; optional return query params `page`, `sort`, `direction`, `back_*` |
| `request.url_for('arena_class_full_report_csv', class_id=ID)` | `/classes/{ID}/problem-sets/report/csv` | Teacher/admin CSV download: accepted-problem rates, then judged submissions and PE/WA/TLE/MLE/OLE/RE/CE counts and percentages per set and in total; submission totals are empty when no set has count data; no query params. See [CSV semantics](ROUTES.md#class-wide-report-csv). |
| `request.url_for('arena_class_problem_set_manage', class_id=ID, set_id=SID)` | `/classes/{ID}/problem-sets/{SID}/problems` | Teacher/admin manage-problems page; optional return query params `page`, `sort`, `direction`, `back_*` |
| `request.url_for('arena_class_problem_set_problem_add', class_id=ID, set_id=SID)` | `/classes/{ID}/problem-sets/{SID}/problems` | POST only; form fields: repeated `problem_refs`, optional legacy `problem_ref` |
| `request.url_for('arena_class_problem_set_problem_remove', class_id=ID, set_id=SID, problem_id=PID)` | `/classes/{ID}/problem-sets/{SID}/problems/{PID}/remove` | POST only |
| `request.url_for('arena_class_problem_set_update_schedule', class_id=ID, set_id=SID)` | `/classes/{ID}/problem-sets/{SID}/schedule` | POST only; form fields: `description`, `starts_on`, `deadline` (all optional; dates use datetime-local format). Changed dates must not be in the past; an expired form deadline cannot undo reopening. |
| `request.url_for('arena_class_problem_set_update_languages', class_id=ID, set_id=SID)` | `/classes/{ID}/problem-sets/{SID}/languages` | POST only, teacher/admin; form fields: `language_mode` (`ALL`/`SELECTED`), repeated `language_ids`. Refused while the set is closed. |
| `request.url_for('arena_class_problem_set_reopen', class_id=ID, set_id=SID)` | `/classes/{ID}/problem-sets/{SID}/reopen` | POST only, admin only; form fields: `deadline` (datetime-local), `reason` Also discards the set's similarity run and pairs. |
| `request.url_for('arena_class_problem_set_stop_now', class_id=ID, set_id=SID)` | `/classes/{ID}/problem-sets/{SID}/stop-now` | POST only; no form fields |
| `request.url_for('arena_class_problem_set_delete', class_id=ID, set_id=SID)` | `/classes/{ID}/problem-sets/{SID}/delete` | POST only; form also sends `password`, `page`, `sort`, `direction`, `back_*` Removes the set's similarity run and pairs with it. |
| `request.url_for('arena_class_problem_set_report', class_id=ID, set_id=SID)` | `/classes/{ID}/problem-sets/{SID}/report` | Teacher/admin report page; optional return query params `page`, `sort`, `direction`, `back_*`. Links to `arena_class_problem_set_similarity` (button beside the student matrix, closed sets only) with the same navigation context |
| `request.url_for('arena_class_problem_set_report_print', class_id=ID, set_id=SID)` | `/classes/{ID}/problem-sets/{SID}/report/print` | Teacher/admin; inline A4 PDF of the report from the renderer (portrait up to 7 problems, landscape beyond); `503` when rendering is unavailable |
| `request.url_for('arena_class_problem_set_report_student', class_id=ID, set_id=SID, user_id=UID)` | `/classes/{ID}/problem-sets/{SID}/report/student/{UID}` | Teacher/admin student drill-down; optional return query params `page`, `sort`, `direction`, `back_*` |
| `request.url_for('arena_class_problem_set_report_student_evolution', class_id=ID, set_id=SID, user_id=UID, problem_id=PID)` | `/classes/{ID}/problem-sets/{SID}/report/student/{UID}/problems/{PID}/evolution` | Teacher/admin view of one student's attempts at one set problem, oldest first, with the full source of each and the diff against the previous evaluated attempt. 404 unless the set belongs to the class and contains the problem. Each attempt is anchored as `#attempt-{submission_id}`; same optional return query params as the student drill-down |
| `request.url_for('arena_class_problem_set_report_student_evolution_print', class_id=ID, set_id=SID, user_id=UID, problem_id=PID)` | `/classes/{ID}/problem-sets/{SID}/report/student/{UID}/problems/{PID}/evolution/print` | Teacher/admin; inline A4 PDF of the evolution page from the renderer; `503` when rendering is unavailable |
| `request.url_for('arena_class_problem_set_similarity', class_id=ID, set_id=SID)` | `/classes/{ID}/problem-sets/{SID}/similarity` | Teacher/admin similarity report of a closed set (force graph of the groups in a modal opened from the Graph section); optional `problems`, `threshold`, `n` and the class navigation context. 404 unless the set belongs to the class and its deadline elapsed. Linked from the problem set report; the page itself fetches the `.../similarity/data` URL it receives in `data-data-url` and keeps the navigation context on every request and history entry |
| `request.url_for('arena_class_problem_set_similarity_data', class_id=ID, set_id=SID)` | `/classes/{ID}/problem-sets/{SID}/similarity/data` | Compact indexed JSON aggregate, groups and per-problem matrices with one pair URL template for the same optional parameters; no source code |
| `request.url_for('arena_class_problem_set_similarity_problem', class_id=ID, set_id=SID, problem_id=PID)` | `/classes/{ID}/problem-sets/{SID}/similarity/problems/{PID}` | Compact JSON matrix and statistics of one available problem; includes participants and pair URL template and serializes only that matrix |
| `request.url_for('arena_class_problem_set_similarity_pair', class_id=ID, set_id=SID, problem_id=PID, user_low=LOW, user_high=HIGH)` | `/classes/{ID}/problem-sets/{SID}/similarity/problems/{PID}/pairs/{LOW}/{HIGH}` | Two stored witnesses side by side; `LOW < HIGH` in plain string order. Same optional reading parameters, carried onto detail links as `back_context=similarity_pair`, `sim_peer`, `sim_problems`, `sim_threshold`, `sim_n` |
| `request.url_for('arena_class_problem_set_batch_feedback', class_id=ID, set_id=SID, problem_id=PID)` | `/classes/{ID}/problem-sets/{SID}/problems/{PID}/batch-feedback` | Teacher/admin batch-feedback page for one problem; optional return query params `page`, `sort`, `direction`, `back_*`. Its failing-case diff follows the submission detail page's rule, so it is withheld when the test data is not provably the one the judgment ran (#14) |
| `request.url_for('arena_class_problem_set_batch_feedback_submit', class_id=ID, set_id=SID, problem_id=PID)` | `/classes/{ID}/problem-sets/{SID}/problems/{PID}/batch-feedback` | POST only; form fields: `feedback__{submission_id}` per entry |
| `request.url_for('arena_class_problem_set_problem_autocomplete', class_id=ID, set_id=SID)` | `/classes/{ID}/problem-sets/{SID}/problems/autocomplete` | Teacher/admin JSON endpoint; query: `q` |
| `request.url_for('arena_class_request_approve', request_id=ID)` | `/classes/registration-requests/{ID}/approve` | POST only; creates CLASS_REGISTRATION_APPROVED in-app notification + best-effort email to student |
| `request.url_for('arena_class_request_deny', request_id=ID)` | `/classes/registration-requests/{ID}/deny` | POST only; creates CLASS_REGISTRATION_DENIED in-app notification + best-effort email to student (with optional reason) |
| `request.url_for('arena_class_member_remove', class_id=ID, user_id=UID)` | `/classes/{ID}/members/{UID}/remove` | POST only; when actor ≠ removed user: CLASS_MEMBERSHIP_REMOVED notification + best-effort email; self-removal: no notification or email |

## Student Problem Set Routes (`arena/routes/student_problem_sets.py`)

| `url_for` call | Generated path | Notes |
|---|---|---|
| `request.url_for('arena_student_class_problem_set_detail', class_id=ID, set_id=SID)` | `/classes/{ID}/my-problem-sets/{SID}` | Student-facing problem-set detail with submission times matching displayed verdicts and frozen rating totals, including migrated history without legacy user-total rows; the back button goes to `/classes/{ID}?tab=problem-sets#set-{SID}` |

## Auth Routes (`arena/routes/auth.py`)

| Hardcoded path | Endpoint name | Path params | File |
|---|---|---|---|
| `GET /auth/login` | `arena_login` | Optional query: `next` (same-origin path target; defaults to `/auth/google/link-existing` while a `pending_google_existing_uid` session key is live) | `auth.py` |
| `POST /auth/login` | `arena_login_submit` | Optional form: `next` (same-origin path target) | `auth.py` |
| `POST /auth/resend-activation` | `arena_resend_activation` | — | `auth.py` |
| `POST /auth/resend-parental-consent` | `arena_resend_parental_consent` | — | `auth.py` |
| `POST /auth/update-parental-email` | `arena_update_parental_email` | Form: `email_responsavel_legal` (disposable replacements are refused before mutation; `303` to login with a flash) | `auth.py` |
| `POST /auth/update-date-of-birth` | `arena_update_date_of_birth` | — (IP-throttled; `429` + `Retry-After` when locked) | `auth.py` |
| `GET /auth/change-password` | `arena_change_password` | — | `auth.py` |
| `POST /auth/change-password` | `arena_change_password_submit` | — (password check throttled per user id + IP; `429` + `Retry-After` when locked) | `auth_password.py` |
| `GET /auth/2fa` | `arena_2fa` | — (redirects to `arena_login` without a valid pending-2FA token) | `auth_2fa.py` |
| `POST /auth/2fa/cancel` | `arena_2fa_cancel` | — | `auth_2fa.py` |
| `POST /auth/2fa` | `arena_2fa_submit` | — (successful verification clears only the account throttle; IP spray history remains) | `auth_2fa.py` |
| `GET /auth/signup` | `arena_signup` | — | `auth_signup.py` |
| `POST /auth/signup` | `arena_signup_submit` | — (the request flood guard runs before form or multipart parsing; `429` + `Retry-After` when locked. `409` when a unique username could not be allocated after retries; `422` for every other validation failure, including disposable user or guardian domains) | `auth_signup.py` |
| `POST /auth/logout` | `arena_logout` | — | `auth.py` |
| `GET /auth/accept-terms` | `arena_accept_terms` | — | `auth.py` |
| `POST /auth/accept-terms` | `arena_accept_terms_submit` | — (IP-throttled; `429` + `Retry-After` when locked) | `auth_signup.py` |
| `GET /auth/activate` | `arena_activate` | Query: `token` | `auth.py` |
| `GET /auth/parental-consent` | `arena_parental_consent` | Query: `token` | `auth_parental_grant.py`; renders the review page, mutates nothing |
| `POST /auth/parental-consent` | `arena_parental_consent_submit` | Form: `token` (`token_redeem`-throttled; `429` + `Retry-After` when locked) | `auth_parental_grant.py`; `303` to `arena_login` |
| `GET /auth/parental-consent/revoke` | `arena_parental_consent_revoke` | Query: `token` | `auth_parental_revoke.py` |
| `POST /auth/parental-consent/revoke` | `arena_parental_consent_revoke_submit` | Form: `token` (IP-throttled; `429` + `Retry-After` when locked) | `auth_parental_revoke.py`; `303` to `arena_parental_consent_revoked` on success |
| `GET /auth/parental-consent/revoked` | `arena_parental_consent_revoked` | — | `auth_parental_revoke.py` |
| `GET /auth/google/login` | `arena_google_login` | Optional query: `next` (same-origin path target). `404` while Google sign-in is disabled | `auth_google.py` |
| `GET /auth/google/callback` | `arena_google_callback` | — (IP-throttled under the `google-login` action; `429` + `Retry-After` when locked. `404` while disabled; existing canonical emails produce a linking conflict before disposable policy; new disposable emails are refused before account creation) | `auth_google.py` |
| `POST /auth/google/link` | `arena_google_link` | — (requires a logged-in Arena user; `404` while disabled) | `auth_google.py` |
| `POST /auth/google/unlink` | `arena_google_unlink` | — (requires a logged-in Arena user; refused by the last-method guard when the account has no usable password) | `auth_google.py` |
| `POST /auth/google/avatar-source` | `arena_google_avatar_source` | Form: `source` (`arena` or `google`; requires a logged-in user with a linked Google identity) | `auth_google.py` |
| `POST /auth/google/name-source` | `arena_google_name_source` | Form: `source` (`arena` or `google`; requires a logged-in user with a linked Google identity, and a stored Google name to select `google`) | `auth_google.py` |
| `GET /auth/google/complete` | `arena_google_complete` | — (requires a `pending_google_signup_uid` session key) | `auth_google_complete.py` |
| `POST /auth/google/complete` | `arena_google_complete_submit` | Form: `date_of_birth`, `terms`, optional `email_responsavel_legal` (required for ages 13-17; disposable guardian domains return `422` before account-completion writes) | `auth_google_complete.py` |
| `GET /auth/google/blocked` | `arena_google_blocked` | — (stateless; no session required) | `auth_google_complete.py` |
| `GET /auth/google/pending-consent` | `arena_google_pending_consent` | — (requires a `pending_google_consent_uid` session key) | `auth_google_complete.py` |
| `POST /auth/google/pending-consent/resend` | `arena_google_pending_consent_resend` | — (IP-throttled under the `resend_google_parental_consent` action) | `auth_google_complete.py` |
| `POST /auth/google/complete/existing-account` | `arena_google_complete_existing_account` | — (requires a `pending_google_signup_uid` session key naming a never-completed signup) | `auth_google_existing.py` |
| `GET /auth/google/link-existing` | `arena_google_link_existing` | — (requires a logged-in Arena user and a live `pending_google_existing_uid` session key) | `auth_google_existing.py` |
| `POST /auth/google/link-existing` | `arena_google_link_existing_submit` | Form: `decision` (`link`; any other value declines). Same requirements as the `GET` | `auth_google_existing.py` |
| `GET /auth/password-reset` | `arena_password_reset` | Optional query: `token` | `auth.py` |
| `POST /auth/password-reset` | `arena_password_reset_submit` | — | `auth.py` |

## User Routes (`arena/routes/users.py`)

| Hardcoded path | Endpoint name | Path params | File |
|---|---|---|---|
| `GET /user/profile` | `arena_user_profile` | Query: `tab` (`badges` supported), `solved_page`, `attempted_page`, `notifications_page` | `users.py` |
| `POST /user/profile/photo` | `arena_user_profile_photo_update` | — | `users.py` |
| `POST /user/profile/personal-data` | `arena_user_profile_personal_data_update` | JSON: optional `name` (omit to keep the name and its source), `date_of_birth`, optional location/affiliation/programming language, `prefered_language`, `ranking_visible`, `public_profile`, `full_name_public` (enabling either publication flag on an age-shielded account is `400 age_shielded`) | `user_profile_api.py` |
| `POST /user/profile/notifications/{notification_id}/delete` | `arena_user_profile_notification_delete` | `notification_id=` | `users.py` |
| `POST /user/profile/notifications/delete-all` | `arena_user_profile_notifications_delete_all` | — | `users.py` |
| `POST /user/profile/notifications/mark-all-read` | `arena_user_profile_notifications_mark_all_read` | — | `users.py` |
| `GET /user/profile/subdivisions` | `arena_user_profile_subdivisions` | Query: `country_code` | `user_profile_api.py` |
| `POST /user/profile/location` | `arena_user_profile_location_update` | — | `user_profile_api.py` |
| `POST /user/profile/location/detect` | `arena_user_profile_location_detect` | JSON: `latitude`, `longitude` | `user_profile_api.py` |
| `GET /user/profile/affiliations/search` | `arena_user_profile_affiliations_search` | Query: `q` | `user_profile_api.py` |
| `POST /user/profile/affiliation` | `arena_user_profile_affiliation_update` | — | `user_profile_api.py` |
| `POST /user/profile/language` | `arena_user_profile_language_update` | — | `user_profile_api.py` |
| `GET /user/profile/rating-history` | `arena_user_profile_rating_history` | — | `user_profile_api.py` |
| `GET /user/profile/submission-heatmap` | `arena_user_profile_submission_heatmap` | — | `user_profile_api.py` |
| `GET /user/profile/statistics` | `arena_user_profile_statistics` | — | `user_profile_api.py` |
| `POST /user/profile/api-key` | `arena_user_profile_api_key_update` | — | `user_profile_api.py` |
| `GET /user/profile/username/available` | `arena_user_profile_username_available` | Query: `q` (per-user rate limit; `429` + `Retry-After` when exceeded) | `user_username_api.py` |
| `POST /user/profile/username` | `arena_user_profile_username_update` | JSON: `username` (`400` invalid, `409` taken, `429` cooldown) | `user_username_api.py` |
| `GET /user/submissions/status.json` | `arena_user_submissions_status` | Query: `ids` (CSV of owned submission UUIDs) | `user_submission_status.py` |
| `GET /user/submissions/status/events` | `arena_user_submissions_events` | Query: `ids` (CSV of owned submission UUIDs) | `user_submission_status.py` (answers `429` when the IP/user already holds `NOCA_ARENA_SSE_MAX_PER_*` open streams) |
| `GET /user/{user_id}/photo` | `arena_user_photo_by_id` | `user_id=` | `users.py` |
| `GET /user/{user_id}/avatar` | `arena_user_avatar_by_id` | `user_id=` | `users.py` |

## Public Profile Routes (`arena/routes/user_public_profile.py`)

"Public" names the opt-in profile other *logged-in* users may view; all four routes require auth.
All four also answer **404** when the profile owner is age-shielded (13-17, or an unknown date of
birth), whatever their stored `public_profile` flag says — an `ARENA_ADMIN` viewer bypasses that
for moderation. The refusal is a 404 rather than a 403 so a shielded profile stays
non-enumerable.

| Hardcoded path | Endpoint name | Path params | File |
|---|---|---|---|
| `GET /profile/{user_id}` | `arena_user_profile_public` | `user_id=` | `user_public_profile.py` |
| `GET /profile/{user_id}/rating-history.json` | `arena_user_profile_rating_history_public` | `user_id=` | `user_public_profile.py` |
| `GET /profile/{user_id}/submission-heatmap.json` | `arena_user_profile_submission_heatmap_public` | `user_id=` | `user_public_profile.py` |
| `GET /profile/{user_id}/statistics.json` | `arena_user_profile_statistics_public` | `user_id=` | `user_public_profile.py` |

## Badge Holders Routes (`arena/routes/badges.py`)

`users/_badges_grid.html` puts `arena_badge_holders(badge_key=user_badge.badge.value)` in the
`data-badge-holders-url` of every earned badge's button, so the owner profile
(`arena_user_profile`, Badges tab), the public profile (`arena_user_profile_public`) and the
admin user profile all open the shared holders modal. The JSON builds each holder's
`profile_url` with `arena_user_profile_public(user_id=...)`, which re-checks visibility on the
click, and `avatar_url` with `arena_user_avatar_by_id(user_id=...)`.

| Hardcoded path | Endpoint name | Path params | File |
|---|---|---|---|
| `GET /badges/{badge_key}/holders.json` | `arena_badge_holders` | `badge_key=` (`ArenaBadge` value) | `badges.py` |

## User Security Routes (`arena/routes/user_security.py`)

| Hardcoded path | Endpoint name | Path params | File |
|---|---|---|---|
| `GET /user/profile/2fa/setup` | `arena_2fa_setup` | — | `user_security.py` |
| `POST /user/profile/2fa/confirm` | `arena_2fa_confirm` | — (TOTP check throttled per user id + IP; `429` + `Retry-After` when locked) | `user_security.py` |
| `POST /user/profile/2fa/disable` | `arena_2fa_disable` | — (password check throttled per user id + IP; `429` + `Retry-After` when locked) | `user_security.py` |
| `POST /user/profile/backup-codes/regenerate` | `arena_backup_codes_regenerate` | — | `user_security.py` |
| `GET /user/profile/backup-codes` | `arena_backup_codes` | — | `user_security.py` |

## Arena Admin – Dashboard Routes

The dashboard routes require an Arena administrator and use HTMX for worker
card polling and removal. The AI credits route renders batch turnaround in
compact adaptive units when both staging and review-storage timestamps exist,
and summarizes the recent Valkey turnaround statistics above its filters.

| Hardcoded path | Endpoint name | Path params | File |
|---|---|---|---|
| `GET /admin/dashboard` | `arena_admin_dashboard` | — | `admin_dashboard.py` |
| `GET /admin/dashboard/email-templates` | `arena_admin_dashboard_email_templates` | none; read-only effective template previews and local runtime diagnostics | `admin_dashboard_email_templates.py` |
| `GET /admin/dashboard/problem-templates` | `arena_admin_dashboard_problem_templates` | none; read-only effective problem authoring templates and local runtime override diagnostics | `admin_dashboard_problem_templates.py` |
| `GET /admin/dashboard/service-status` | `arena_admin_dashboard_service_status` | — | `admin_dashboard.py` |
| `GET /admin/dashboard/workers` | `arena_admin_dashboard_workers` | — | `admin_dashboard.py` |
| `POST /admin/dashboard/workers/remove` | `arena_admin_dashboard_worker_remove` | Form: `worker_class`, `worker_id` | `admin_dashboard.py` |
| `POST /admin/dashboard/workers/pause` | `arena_admin_dashboard_worker_pause` | Form: `worker_class` (`autojudge`, `aiassistant`, `mailer` or `similarity`), `worker_id` | `admin_dashboard.py` |
| `POST /admin/dashboard/workers/resume` | `arena_admin_dashboard_worker_resume` | Form: `worker_class` (`autojudge`, `aiassistant`, `mailer` or `similarity`), `worker_id` | `admin_dashboard.py` |
| `POST /admin/dashboard/workers/flush-now` | `arena_admin_dashboard_worker_flush_now` | Form: `worker_class`, `worker_id` | `admin_dashboard.py` |
| `POST /admin/dashboard/workers/poll-now` | `arena_admin_dashboard_worker_poll_now` | Form: `worker_class`, `worker_id` | `admin_dashboard.py` |
| `GET /admin/dashboard/ai-usage` | `arena_admin_dashboard_ai_usage` | `search=`, `sort_dir=`, `per_page=`, `page=`, `date_from=`, `date_to=` | `admin_dashboard_ai_usage.py` |
| `POST /admin/dashboard/ai-usage/{submission_id}/requeue` | `arena_admin_dashboard_ai_review_requeue` | `submission_id` | `admin_dashboard_ai_usage.py` |
| `GET /admin/dashboard/login-history` | `arena_admin_dashboard_login_history` | `search=`, `sort_dir=`, `per_page=`, `page=`, `date_from=`, `date_to=` | `admin_dashboard_history.py` |
| `GET /admin/dashboard/submissions` | `arena_admin_dashboard_submissions` | `search=`, `verdict_filter=`, `status_filter=`, `ai_filter=`, `language_filter=`, `problem_filter=`, `date_from=`, `date_to=`, `sort_dir=`, `per_page=`, `page=` | `admin_dashboard_history.py` |
| `POST /admin/dashboard/submissions/{submission_id}/reenqueue` | `arena_admin_dashboard_submission_reenqueue` | path: `submission_id` | `admin_dashboard_history.py` |
| `GET /admin/dashboard/security-events` | `arena_admin_dashboard_security_events` | `module=`, `event_type=`, `per_page=`, `page=` | `admin_dashboard_security.py` |
| `GET /admin/dashboard/security-events.csv` | `arena_admin_dashboard_security_events_csv` | none | `admin_dashboard_security.py` |
| `GET /admin/dashboard/terms` | `arena_admin_dashboard_terms` | none | `admin_dashboard_terms.py` |
| `POST /admin/dashboard/terms/reset` | `arena_admin_terms_reset` | Form: `confirm_password` | `admin_dashboard_terms.py` |
| `GET /admin/dashboard/lockouts` | `arena_admin_dashboard_lockouts` | `ip=`, `identifier=`, `identifier_hash=` (prefill + live status); lists active Arena addresses and resolvable registered users | `admin_dashboard_lockouts.py` |
| `POST /admin/dashboard/lockouts/unlock-ip` | `arena_admin_dashboard_unlock_ip` | Form: `ip`, `confirm_password` | `admin_dashboard_lockouts.py` |
| `POST /admin/dashboard/lockouts/unlock-account` | `arena_admin_dashboard_unlock_account` | Form: `identifier` and/or `identifier_hash`, `confirm_password` | `admin_dashboard_lockouts.py` |

## Arena Admin – User Management Routes

GET routes: `arena/routes/admin_users.py` · POST routes: `arena/routes/admin_users_actions.py`, `arena/routes/admin_users_delete.py` · Helpers: `arena/routes/admin_user_route_support.py`

| Hardcoded path | Endpoint name | Path params | File |
|---|---|---|---|
| `GET /admin/users` | `arena_admin_user_list` | `search=` (name, username, account email, guardian email), `role=`, `affiliation=` (affiliation id, or `none` for users with no affiliation), `can_edit=`, `google=` (`1` linked / `0` not linked), `online=` (`1` online / `0` offline), `per_page=`, `page=` | `admin_users.py` |
| `GET /admin/users/{user_id}` | `arena_admin_user_profile` | `user_id=`, query: list filters (`search`, `page`, `per_page`, `role`, `affiliation`, `can_edit`, `google`, `online`) for the back link, `tab`, `credits_page`, `notifications_page`, `submissions_page`, `submissions_search`, `submissions_verdict`, `login_page`, `login_per_page`, `login_sort_dir`, `login_date_from`, `login_date_to` | `admin_users.py` |
| `GET /admin/users/{user_id}/rating-history` | `arena_admin_user_rating_history` | `user_id=` | `admin_users.py` |
| `GET /admin/users/{user_id}/submission-heatmap` | `arena_admin_user_submission_heatmap` | `user_id=` | `admin_users.py` |
| `GET /admin/users/{user_id}/statistics` | `arena_admin_user_statistics` | `user_id=` | `admin_users.py` |
| `POST /admin/users/{user_id}/delete` | `arena_admin_user_delete` | `user_id=`; form `confirm_password`, optional transfer ids `replacement_problem_owner_id`, `replacement_class_teacher_id`, plus `NavState` fields | `admin_users_delete.py` Removes the account's similarity pairs. |
| `POST /admin/users/{user_id}/role` | `arena_admin_user_change_role` | `user_id=` | `admin_users_actions.py` |
| `POST /admin/users/{user_id}/toggle-active` | `arena_admin_user_toggle_active` | `user_id=` | `admin_users_actions.py` |
| `POST /admin/users/{user_id}/force-password-change` | `arena_admin_user_force_pw_change` | `user_id=` | `admin_users_actions.py` |
| `POST /admin/users/{user_id}/remove-photo` | `arena_admin_user_remove_photo` | `user_id=` | `admin_users_actions.py` |
| `POST /admin/users/{user_id}/disable-2fa` | `arena_admin_user_disable_2fa` | `user_id=` | `admin_users_actions.py` |
| `POST /admin/users/{user_id}/unlock` | `arena_admin_user_unlock` | `user_id=` (admin-only; password-confirmed; Form: `confirm_password` + `NavState` fields) | `admin_users_lockout.py` |
| `POST /admin/users/{user_id}/unlink-google` | `arena_admin_user_unlink_google` | `user_id=` (admin-only; password-confirmed; allowed for a completed Google-only account, unlike the self-service unlink, but refused for an unfinished Google-first signup) | `admin_users_google.py` |
| `POST /admin/users/{user_id}/change-name` | `arena_admin_user_change_name` | `user_id=` | `admin_users_actions.py` |
| `POST /admin/users/{user_id}/date-of-birth` | `arena_admin_user_change_date_of_birth` | `user_id=` | `admin_users_actions.py` |
| `POST /admin/users/{user_id}/personal-info` | `arena_admin_user_change_personal_info` | `user_id=` | `admin_users_actions.py` |
| `POST /admin/users/{user_id}/remove-location` | `arena_admin_user_remove_location` | `user_id=` | `admin_users_actions.py` |
| `POST /admin/users/{user_id}/remove-affiliation` | `arena_admin_user_remove_affiliation` | `user_id=` | `admin_users_actions.py` |
| `POST /admin/users/{user_id}/reset-api-key` | `arena_admin_user_reset_api_key` | `user_id=` | `admin_users_actions.py` |
| `POST /admin/users/{user_id}/topup-credits` | `arena_admin_user_topup_credits` | `user_id=` | `admin_users_actions.py` |
| `POST /admin/users/{user_id}/toggle-email-confirmed` | `arena_admin_user_toggle_email_confirmed` | `user_id=` | `admin_users_actions.py` |
| `POST /admin/users/{user_id}/toggle-parental-consent` | `arena_admin_user_toggle_parental_consent` | `user_id=`, form: `confirm_password` | `admin_users_consent.py` |
| `POST /admin/users/{user_id}/toggle-can-edit` | `arena_admin_user_toggle_can_edit` | `user_id=` | `admin_users_actions.py` |
| `POST /admin/users/{user_id}/toggle-ranking-visible` | `arena_admin_user_toggle_ranking_visible` | `user_id=` | `admin_users_actions.py` |
| `POST /admin/users/{user_id}/toggle-public-profile` | `arena_admin_user_toggle_public_profile` | `user_id=` (enabling is refused for an age-shielded target) | `admin_users_actions.py` |
| `GET /admin/users/{user_id}/username/available` | `arena_admin_user_username_available` | `user_id=`; query `q` (admin-only; excludes the target, not the caller) | `admin_users_username.py` |
| `POST /admin/users/{user_id}/change-username` | `arena_admin_user_change_username` | `user_id=`; form `new_username`, `confirm_password`, optional `allow_immediate_change` (clears the target's cooldown instead of restarting it) | `admin_users_username.py` |

## Arena Admin – Category Management Routes (`arena/routes/admin_categories.py`)

| Hardcoded path | Endpoint name | Path params | File |
|---|---|---|---|
| `GET /admin/categories` | `arena_admin_category_list` | — | `admin_categories.py` |
| `GET /admin/categories/new` | `arena_admin_category_new` | — | `admin_categories.py` |
| `POST /admin/categories/new` | `arena_admin_category_create` | — | `admin_categories.py` |
| `GET /admin/categories/{category_id}/edit` | `arena_admin_category_edit` | `category_id=` | `admin_categories.py` |
| `POST /admin/categories/{category_id}/edit` | `arena_admin_category_update` | `category_id=` | `admin_categories.py` |
| `POST /admin/categories/{category_id}/delete` | `arena_admin_category_delete` | `category_id=` | `admin_categories.py` |

## Arena Admin – Collection Management Routes (`arena/routes/admin_collections.py`)

| Hardcoded path | Endpoint name | Path params | File |
|---|---|---|---|
| `GET /admin/collections` | `arena_admin_collection_list` | Row/name open read-only collection detail; Add opens the create form and only the pencil opens editing; logo, reference URL, and problem count visible | `admin_collections.py` |
| `GET /admin/collections/new` | `arena_admin_collection_new` | — | `admin_collections.py` |
| `POST /admin/collections/new` | `arena_admin_collection_create` | Form `name`, `slug`, required `description`, optional `url`; invalid fields (including a Graphviz block over 64 KB in the description): retained HTML 422 | `admin_collections.py` |
| `GET /admin/collections/{collection_id}/edit` | `arena_admin_collection_edit` | `collection_id=`, optional `page`, `per_page`, `search`; linked by the pencil action only | `admin_collections.py` |
| `POST /admin/collections/{collection_id}/edit` | `arena_admin_collection_update` | Same metadata form and 422 behavior, plus existing list-return fields | `admin_collections.py` |
| `POST /admin/collections/{collection_id}/logo` | `arena_admin_collection_logo` | `collection_id=`; multipart `foto_cropada` or `remove_logo=1`; admin-only JSON result with revisioned `logo_url`; no description required | `collection_logos.py` |
| `POST /admin/collections/{collection_id}/delete` | `arena_admin_collection_delete` | `collection_id=` | `admin_collections.py` |

## Arena Admin – Announcement Management Routes (`arena/routes/admin_announcements.py`)

| Hardcoded path | Endpoint name | Path params | File |
|---|---|---|---|
| `GET /admin/announcements` | `arena_admin_announcement_list` | Query: `page=` | `admin_announcements.py` |
| `GET /admin/announcements/new` | `arena_admin_announcement_new` | — | `admin_announcements.py` |
| `POST /admin/announcements` | `arena_admin_announcement_create` | Form: `title`, `body`, `required` (checkbox) | `admin_announcements.py` |
| `POST /admin/announcements/{announcement_id}/delete` | `arena_admin_announcement_delete` | `announcement_id=`; form: `page` | `admin_announcements.py` |

## Arena Admin – Problem Management Routes (`arena/routes/admin_problems.py`)

*List-return state* below means the problem list's filters: `page`, `per_page`, `search`,
`sort_by`, `owner_id`, `category_slugs`, `collection`, `language`, `status`, `editorial`,
`judge_type`, `source`. The definition editor posts them as `return_*` form fields
(`return_source`, ...), distinct from the problem's own `source` field.

| Hardcoded path | Endpoint name | Path params | File |
|---|---|---|---|
| `GET /admin/problems` | `arena_admin_problem_list` | Query: `search`, `sort_by` (`relevance`, `number_asc`, `number_desc`, `title_asc`, `title_desc`, `rating_asc`, `rating_desc`, `source_asc`, `source_desc`), `owner_id`, `category_slugs`, `language`, `status` (`enabled`/`disabled`/`retired`, any other value means all statuses; the legacy `enabled=1|0` is still accepted), `editorial` (`none`/`never`/`always`/`after_ac`, any other value means all), `judge_type` (`standard`/`interactive`/`checker`, any other value means all), `source` (exact trimmed source; `__none__` = no source; options cover every problem the caller may see, independent of the other filters), `per_page`, `page`; omitted sort defaults to relevance while searching and number ascending otherwise | `admin_problems.py` |
| `GET /admin/problems/new` | `arena_admin_problem_new_choose` | Optional query: list-return state | `admin_problem_new.py` |
| `GET /admin/problems/new/{validator_type}` | `arena_admin_problem_new` | `validator_type=` (`standard`, `interactive` or `checker`; anything else is 404); optional query: list-return state, `tab=` | `admin_problems.py` |
| `POST /admin/problems/new/{validator_type}` | `arena_admin_problem_create` | `validator_type=` (`standard`, `interactive` or `checker`; anything else is 404); form `active_tab`, list-return state as `return_*` (including `return_source`), optional `next_url`. Definition only; `source` may not be `__none__`; HTML 422 on invalid fields (including a Graphviz block over 64 KB in the statement), otherwise redirects to a validated same-origin `next_url` when given, else to judgment with the list-return state as its query: the validator page for `interactive` and `checker`, test cases for `standard` | `admin_problem_save.py` |
| `GET /admin/problems/{problem_id}/edit` | `arena_admin_problem_edit` | `problem_id=`, optional query: list-return state, `tab=`; renders draft-deletion blockers and the retirement confirmation | `admin_problems.py` Editorial pane offers link/image insertion; the document relaxes `img-src`. |
| `POST /admin/problems/{problem_id}/edit` | `arena_admin_problem_update` | `problem_id=`; form `active_tab`, required `save_action` (`keep_editing`/`enable`/`disable`), list-return state as `return_*` (including `return_source`); `source` may not be `__none__`. Saves the definition and targets the publication state atomically; HTML 422 opens the first invalid field (a Graphviz block over 64 KB in the statement or editorial is one) or reports a failed enablement gate | `admin_problem_save.py` |
| `POST /admin/problems/{problem_id}/toggle-enabled` | `arena_admin_problem_toggle_enabled` | `problem_id=`, Query: list-return state (including `source`) | `admin_problems.py` |
| `POST /admin/problems/{problem_id}/set-enabled` | `arena_admin_problem_set_enabled` | `problem_id=`, Form: `save_action`, `next_url`, optional `done_url` | `admin_problems.py` |
| `POST /admin/problems/{problem_id}/delete` | `arena_admin_problem_delete` | `problem_id=`, Form: `password`, list-return state (including `source`); dependency conflicts redirect to the blocker inventory | `admin_problems.py` |
| `POST /admin/problems/{problem_id}/retire` | `arena_admin_problem_retire` | `problem_id=`; editor-owner/admin; submitted after the editor confirms retirement consequences | `admin_problem_lifecycle.py` |
| `POST /admin/problems/{problem_id}/unretire` | `arena_admin_problem_unretire` | `problem_id=`; Arena admin only | `admin_problem_lifecycle.py` |
| `GET /admin/problems/{problem_id}/purge` | `arena_admin_problem_purge_preview` | `problem_id=`; Arena admin only | `admin_problem_lifecycle.py` |
| `POST /admin/problems/{problem_id}/purge` | `arena_admin_problem_purge` | `problem_id=`; form `password`, `confirmation_number`, `confirmation_token`, `reason`; Arena admin only | `admin_problem_lifecycle.py` Removes the problem's similarity pairs. |
| `POST /admin/problems/{problem_id}/rejudge-all` | `arena_admin_problem_rejudge_all` | `problem_id=`, Form: `password`, optional safe local `next_url` | `admin_problems.py` |
| `GET /admin/problems/suggestions` | `arena_admin_problem_suggestions` | Required query: `field` (`author`, `license`, or `source`), literal `q` (3–256 characters) whose whitespace-separated terms are matched independently as substrings; shorter-than-three-letter terms only narrow the longer ones, a query of short terms only is matched contiguously, and a query with fewer than three letters or digits in all is declined, not scanned for; admins see all problems, while editors see enabled problems plus their own disabled drafts | `admin_problem_api.py` |
| `POST /admin/problems/detect-language` | `arena_admin_problem_detect_language` | JSON body: `statement`, `title` | `admin_problem_api.py` |

## Arena Admin – Problem Import/Export Routes (`arena/routes/admin_problem_io.py`)

| Hardcoded path | Endpoint name | Path params | File |
|---|---|---|---|
| `GET /admin/problems/import` | `arena_admin_problem_import_form` | — | `admin_problem_io.py` |
| `GET /admin/problems/import/sample` | `arena_admin_problem_sample_package` | — | `admin_problem_io.py` |
| `POST /admin/problems/import` | `arena_admin_problem_import_submit` | Form: `package` (file); with `X-Requested-With: XMLHttpRequest` + `Accept: application/json` answers JSON `200`/`422`/`413` instead of 303 + flash; a Markdown member with a Graphviz block over 64 KB fails the import; a version-6 output-checker package stages a `PENDING` checker candidate and enqueues its compile job | `admin_problem_io.py` |
| `GET /admin/problems/{problem_id}/export` | `arena_admin_problem_export` | `problem_id=`; an output-checker problem downloads as format version 6 with the checker source | `admin_problem_io.py` |

## Arena Admin – Affiliation Management Routes (`arena/routes/admin_affiliations.py`, `arena/routes/affiliations.py`)

| Hardcoded path | Endpoint name | Path params | File |
|---|---|---|---|
| `GET /admin/affiliations` | `arena_admin_affiliation_list` | Query: `search`, `country_code`, `subdivision_code`, `per_page`, `page` | `admin_affiliations.py` |
| `POST /admin/affiliations/new` | `arena_admin_affiliation_create` | — | `admin_affiliations.py` |
| `POST /admin/affiliations/{affiliation_id}/edit` | `arena_admin_affiliation_update` | `affiliation_id=` | `admin_affiliations.py` |
| `POST /admin/affiliations/{affiliation_id}/logo` | `arena_admin_affiliation_logo` | `affiliation_id=` | `admin_affiliations.py` |
| `POST /admin/affiliations/{affiliation_id}/delete` | `arena_admin_affiliation_delete` | `affiliation_id=` | `admin_affiliations.py` |
| `GET /affiliations/{affiliation_id}/logo` | `arena_affiliation_logo` | `affiliation_id=` | `affiliations.py` |
| `GET /affiliations/{affiliation_id}/logo/thumbnail` | `arena_affiliation_logo_thumbnail` | `affiliation_id=` | `affiliations.py` |
| `GET /affiliations/{affiliation_id}/rating-history` | `arena_affiliation_rating_history` | `affiliation_id=` | `affiliations.py` |

## Ranking Routes (`arena/routes/ranking.py`)

| Hardcoded path | Endpoint name | Path params | File |
|---|---|---|---|
| `GET /ranking` | `arena_ranking_index` | — | `ranking.py` |
| `GET /ranking/users` | `arena_ranking_users` | Query: `search`, `page` (pseudonymous display; `search` will not match an age-shielded user by real name, only by username or email) | `ranking.py` |
| `GET /ranking/affiliations` | `arena_ranking_affiliations` | Query: `search`, `country_code`, `subdivision_code`, `page` | `ranking.py` |
| `GET /ranking/affiliations/{affiliation_id}/users` | `arena_ranking_affiliation_users` | `affiliation_id=`, Query: `search`, `page` (same pseudonymous display and shielded search as `/ranking/users`) | `ranking.py` |

## Arena Admin – Problem Test Case Routes (`arena/routes/admin_problem_tc.py`)

Content-changing test-case POSTs, including the retained single-case edit and replace routes, may
add a warning flash when an expected output reaches the effective judged-output limit. Problem
update and package import use the same check; move and sample-toggle routes do not.

| Hardcoded path | Endpoint name | Path params | File |
|---|---|---|---|
| `GET /admin/problems/{problem_id}/judgment` | `arena_admin_problem_judgment` | `problem_id=` | `admin_problem_judgment.py` |
| `GET\|POST /admin/problems/{problem_id}/judgment/test-cases` | `arena_admin_problem_judgment_cases` / `..._cases_save` | `problem_id=`; invalid inline rows, including explanation-only drafts, disallowed references and a Graphviz block over 64 KB, return retained HTML (422) with sparse indices | `admin_problem_judgment.py` |
| `POST /admin/problems/{problem_id}/judgment/test-cases/upload` | `arena_admin_problem_judgment_case_upload` | `problem_id=`; `tc_upload_samples=true` adds checker cases as samples. | `admin_problem_judgment.py` |
| `POST /admin/problems/{problem_id}/judgment/test-cases/bulk` | `arena_admin_problem_judgment_cases_replace_all` | `problem_id=` | `admin_problem_judgment.py` |
| `POST /admin/problems/{problem_id}/judgment/test-cases/{tc_id}/toggle-sample` | `arena_admin_problem_judgment_case_toggle_sample` | `problem_id=`, `tc_id=` | `admin_problem_judgment.py` |
| `POST /admin/problems/{problem_id}/judgment/test-cases/{tc_id}/replace` | `arena_admin_problem_judgment_case_replace` | `problem_id=`, `tc_id=` | `admin_problem_judgment.py` |
| `POST /admin/problems/{problem_id}/judgment/test-cases/{tc_id}/delete` | `arena_admin_problem_judgment_case_delete` | `problem_id=`, `tc_id=` | `admin_problem_judgment.py` |
| `GET /admin/problems/{problem_id}/judgment/test-cases/{tc_id}/reference` | `arena_admin_problem_judgment_reference_download` | `problem_id=`, `tc_id=`; download private `.ref` for output-checker problems only, read under the problem lock, with ownership rechecked under it | `admin_problem_judgment_reference.py` |
| `POST /admin/problems/{problem_id}/judgment/test-cases/{tc_id}/reference` | `arena_admin_problem_judgment_reference_upload` | `problem_id=`, `tc_id=`; multipart `reference_file`, optional `return_to=edit`; ownership and strategy are rechecked under the problem lock | `admin_problem_judgment_reference.py` |
| `POST /admin/problems/{problem_id}/judgment/test-cases/{tc_id}/reference/delete` | `arena_admin_problem_judgment_reference_delete` | `problem_id=`, `tc_id=`; optional `return_to=edit` | `admin_problem_judgment_reference.py` |
| `GET /admin/problems/{problem_id}/judgment/validator` | `arena_admin_problem_judgment_validator` | `problem_id=` | `admin_problem_judgment.py` |
| `GET\|POST /admin/problems/{problem_id}/judgment/interactions` | `arena_admin_problem_judgment_interactions` / `..._interactions_save` | `problem_id=`; invalid inline rows, including explanation-only drafts and disallowed references, return retained HTML (422) with sparse indices | `admin_problem_judgment.py` |
| `POST /admin/problems/{problem_id}/judgment/interactions/{si_id}/delete` | `arena_admin_problem_judgment_interaction_delete` | `problem_id=`, `si_id=` | `admin_problem_judgment.py` |
| `GET /admin/problems/{problem_id}/testcases/{tc_id}/edit` | `arena_admin_problem_tc_edit` | `problem_id=`, `tc_id=`; resolved by `tc_id` under problem lock with ownership recheck (`503` + `Retry-After` on refusal, #393); Back/Cancel return to `#tc-{tc_id}` on judgment data; a checker case has separate sample output and Reference output controls, whose actions post to the `arena_admin_problem_judgment_reference_*` endpoints with `return_to=edit` (#13) | `admin_problem_tc.py` |
| `POST /admin/problems/{problem_id}/testcases/{tc_id}/edit` | `arena_admin_problem_tc_update` | `problem_id=`, `tc_id=`; local-only explanation errors (including a Graphviz block over 64 KB) return retained HTML (422). Missing sample fields and explanation errors are returned together. | `admin_problem_tc.py` |
| `POST /admin/problems/{problem_id}/testcases/{tc_id}/move` | `arena_admin_problem_tc_move` | `problem_id=`, `tc_id=`, Query: `new_ordinal`; the returned list fragment keeps an output-checker row's reference cell and menu (#13) | `admin_problem_tc.py` |
| `GET /admin/problems/{problem_id}/testcases/{tc_id}/download` | `arena_admin_problem_tc_download` | `problem_id=`, `tc_id=`; `?file=output` streams a checker sample output. The admin ZIP retains any private reference. | `admin_problem_tc.py` |
| `POST /admin/problems/{problem_id}/testcases/{tc_id}/replace` | `arena_admin_problem_tc_replace` | `problem_id=`, `tc_id=`; accepts `zip_file` or `sample_output_file` for a checker. `make_sample=true` promotes a secret case with the uploaded output. | `admin_problem_tc.py` |

## Notes

- `GET /` performs a plain 302 redirect to `/dashboard` and has no endpoint name.
- For StaticFiles mounts, `path=` is the filename relative to the mount directory (no leading slash).
| `POST /admin/problems/{problem_id}/validator` | `arena_admin_problem_validator_upload` | `problem_id=` (deprecated: the editor uploads through the problem Save) |
| `GET /admin/problems/{problem_id}/validator/status` | `arena_admin_problem_validator_status` | `problem_id=` |
| `GET /admin/problems/{problem_id}/validator/source` | `arena_admin_problem_validator_download` | `problem_id=` |
| `GET /admin/problems/{problem_id}/validator/source/view` | `arena_admin_problem_validator_source_view` | `problem_id=` |
| `POST /admin/problems/{problem_id}/validator/remove` | `arena_admin_problem_validator_remove` | `problem_id=`, Form: `keep_interactions` (`"true"`/`"false"`, required) (deprecated: the editor removes through the problem Save); interactive problems only, like the validator read routes above |
| `POST /admin/problems/{problem_id}/checker` | `arena_admin_problem_checker_upload` | `problem_id=`; multipart `language_id` and `source_file`; output-checker problems only |
| `POST /admin/problems/{problem_id}/checker/remove` | `arena_admin_problem_checker_remove` | `problem_id=` |
| `GET /admin/problems/{problem_id}/checker/status` | `arena_admin_problem_checker_status` | `problem_id=` |
| `GET /admin/problems/{problem_id}/checker/source` | `arena_admin_problem_checker_download` | `problem_id=`; current active checker only |
| `GET /admin/problems/{problem_id}/checker/source/view` | `arena_admin_problem_checker_source_view` | `problem_id=`; current active checker only |
| `GET /admin/problems/{problem_id}/interactions/{si_id}/edit` | `arena_admin_problem_interaction_edit` | `problem_id=`, `si_id=` |
| `POST /admin/problems/{problem_id}/interactions/{si_id}/edit` | `arena_admin_problem_interaction_update` | `problem_id=`, `si_id=` |
| `POST /admin/problems/{problem_id}/interactions/{si_id}/move` | `arena_admin_problem_interaction_move` | `problem_id=`, `si_id=`, Query: `new_ordinal` |

## Similarity report transport

The similarity data and single-problem routes use the
[compact similarity report JSON contract](ROUTES.md#compact-similarity-report-json).
The template owns the route and complete query; substitute its path placeholders
with URL-encoded problem and canonical low/high participant UUIDs. Participant
indices refer to the response's display order, not UUID sort order.


### Test-case archive imports (version 5)

Problem packages declaring version 5 and bare test-case ZIPs share discovery,
pairing, validation, source association, and warnings. Inputs accept `in/` or
`input/`; outputs accept `out/`, `output/`, `sol/`, or `solution/`. Arbitrary
matching direct-child names are supported. Flat `.in`/`.out`, `.sol`, or `.ans` pairs
remain accepted at the root and are also accepted directly in `test/` or
`tests/`. Mixed flat/separate-directory layouts and competing streams fail.

Numeric keys sort first by value, followed by normalized named keys in
code-point order. Samples and numeric explanations attach to source identities
before contiguous renumbering. Missing sample references and ambiguous numeric
metadata fail the whole import; unmatched files and orphan explanations warn
through HTML flashes. Single-case uploads require exactly one usable case and
retain the existing `input.txt`/`output.txt` representation.

V5 exports use four-digit minimum case/explanation padding. Persistent storage
and contest backups retain three-digit minimum padding; backup restore remains
manifest-driven. Full packages declaring versions 1–4 keep legacy rules.


Test-case ZIP uploads, including single-case replacement, enforce 256 MiB
compressed, 64 MiB per expanded file, and 512 MiB expanded total. Upload help
states these ceilings separately from the inline editing gate. Parser warnings
are shown after the mutation succeeds. A relaxed single-case archive can also
carry `explanation.txt`; competing explanation representations fail.
