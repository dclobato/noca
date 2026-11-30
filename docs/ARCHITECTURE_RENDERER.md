# NOCA Renderer Module Architecture

This document describes the `renderer/` module: the worker that turns spooled
Markdown jobs into A4 PDFs in headless Chromium. It covers the render spool, the
render queue, how the worker prints a page, and how it keeps untrusted content
away from the network. Read [ARCHITECTURE.md](ARCHITECTURE.md) first for the
infrastructure boundary the renderer sits behind.

Related references:
- [ARCHITECTURE.md](ARCHITECTURE.md) for the system overview and the render
  boundary
- [SHARED_SERVICES.md](SHARED_SERVICES.md) for `render_spool.py`,
  `render_queue.py`, and `language_command_display.py`
- [CONFIG.md](CONFIG.md#renderer-worker) for the worker's settings
- [web/docs/SERVICES.md](../web/docs/SERVICES.md) for the problem booklet producer
- [arena/docs/SERVICES.md](../arena/docs/SERVICES.md#problem_print_servicepy) for
  Arena problem printing

## Responsibilities

The renderer is the headless surface of the shared Markdown pipeline. It runs
the real `shared/static/js/noca-markdown.js` in Chromium, so a printed statement
can't disagree with what a browser shows, and no Python copy of the pipeline
exists to drift from it.

The worker owns three things:

- Popping render hashes from Valkey and skipping any job whose deadline passed.
- Printing each job to A4 in an isolated browser context.
- Publishing the PDF to the spool cache, or leaving a failure note.

It owns nothing else. It holds no database credentials, knows nothing about
NOCA's schema, has no HTTP surface, and is not pausable: it has no pause state
to reconcile. It appears on the health monitor and on the Arena worker
dashboard as *Renderer*, with the render queue length on its card.

## Producers normalize, the renderer renders

The renderer never fetches its own input. NOCA keeps Markdown in several places
(statement files, `arena_problems` columns, editorial columns, base64 images),
and a renderer that read them would encode every storage decision NOCA makes.
Instead, each producer reads its own content and writes one normalized job:

```
<NOCA_SPOOL_DIR>/jobs/<render-hash>/job.json   template name and plain-text fields
<NOCA_SPOOL_DIR>/jobs/<render-hash>/index.md   Markdown body
<NOCA_SPOOL_DIR>/jobs/<render-hash>/img/...    images the template embeds
<NOCA_SPOOL_DIR>/cache/<render-hash>.pdf       rendered output
<NOCA_SPOOL_DIR>/cache/<render-hash>.pdf.sha256
```

`job.json` also carries structured `data` a template lays out, such as a
problem's sample cases, and the digest of each image. The render hash is a
SHA-256 of the template, its fields and data, the image digests, the Markdown,
and `RENDER_TEMPLATE_VERSION`. Because the key is content-derived:

- The cache never needs invalidating. Changed input is a different key.
- Materializing a job is idempotent, and a lost queue entry is recovered by
  asking again.
- A repeat request for cached content never reaches Chromium.

During `bump-version`, increment `RENDER_TEMPLATE_VERSION` in
`shared/services/render_spool.py` once if rendering changes since the last
release alter the output. This includes templates, print CSS/JavaScript, and
the shared Markdown pipeline. Leave the constant unchanged during feature
work. Without the release increment, cached PDFs can retain the old output.

A producer writes the job directory as a temporary sibling, flushes it, and
renames it into place before it enqueues, so the renderer never sees a partial
job. The renderer publishes the PDF before its `.sha256` sidecar, and a PDF
whose sidecar is missing or disagrees is treated as absent.

## Synchronous producer availability

Web and Arena's synchronous PDF downloads use
`shared.services.render_pdf.ensure_render_pdf`. It first serves any valid
cached PDF, even when no renderer or Valkey is available. Only a cache miss
reads renderer presence, before materializing or enqueuing a job.

`read_worker_availability` reuses the durable registry and expiring live
markers. One live replica is enough; offline or expired markers do not
qualify. Confirmed absence refuses generation immediately with a safe,
document-specific error. An unavailable or failed presence read also
refuses generation, but reports generic service unavailability instead of
claiming that no worker exists. The lookup is capped at one second inside
the existing `min(ttl_seconds, 30)` HTTP budget, not added to it.

The routes reuse their PDF-specific HTML 503 pages and JSON/AJAX errors,
with `Retry-After: 5`. Presence is a snapshot: a worker can die just after
it is read, so the normal queue errors and bounded render timeout remain.
Early refusal does not remove pending attempts. This adds neither a renderer
startup dependency nor an HTTP API. The asynchronous Web booklet flow
continues to use its existing queue and status/flash behavior.

## Render queue

Valkey carries the hash only; the bytes stay on the filesystem. Each job has
three keys:

| Key | Purpose |
| --- | --- |
| `render:queue:pending` | List of `<hash>:<attempt token>` entries waiting for a renderer. |
| `render:job:<hash>` | Deadline marker holding the current attempt's token, set `NX` with `NOCA_RENDER_JOB_TTL_SECONDS` when the job is enqueued. |
| `render:error:<hash>` | Failure note with `NOCA_RENDERER_ERROR_TTL_SECONDS`, so the producer can report the failure. |

The marker does two jobs. It deduplicates enqueues, so a job already waiting is
not queued twice, and its expiry is the job's deadline. A queued job has no
client-disconnect signal, so the renderer checks the marker before it launches
a page and skips a job nobody is still waiting for.

Each enqueue mints an *attempt token* that the marker and the queue entry both
carry. The worker renders an attempt only while it still owns the marker, and
it settles the job -- deleting the marker, or leaving a failure note -- only
if it still does, comparing and acting in one Lua script. Without the token, an
attempt whose deadline passed mid-render could, after an admin retried, delete
the retry's marker and stamp its stale failure over it, and the retry would
then be skipped as expired. A stale attempt that succeeds still publishes its
PDF, which is correct because the cache is content-addressed.

There is no inflight list and no reaper. A job lost to a renderer crash keeps
its marker until the TTL; after that, the next request enqueues it again, and
the content-addressed cache makes the retry harmless.

## Printing a page

The worker keeps one Chromium process for its lifetime and gives each job a
fresh browser context that it closes afterwards. It relaunches Chromium if the
browser disconnects. For each job, the worker:

1. Loads the job and builds the page from the named template in
   `renderer/templates/` (`document` for flowing Markdown with optional structured heading and metadata, `cover` for a title
   page, `problem` for one contest problem, `contest_report` for contest
   analytics, `contest_records` for administrative clarification and
   submission lists, `contest_events` for the staff contest event log (#391,
   A4 landscape, sharing the `contest-records.css` stylesheet), `submission_evolution` for Arena's attempt-by-attempt
   view of one student's solution, and `problem_set_report` for a teacher's
   problem set matrix, each with its own stylesheet and no Markdown). A
   template may choose its own paper through a named `@page`; `problem_set_report`
   prints portrait or landscape according to the `orientation` its producer sets.
   Jinja escapes every field, every
   data value, and the Markdown body. Arena also uses `problem` for individual
   PDFs, with its public author, affiliation, source, last-update, collection,
   and category metadata. The loader also searches
   `shared/template`, so the problem page reuses the partials Web and Arena
   render a problem figure and an interaction transcript with, and the shared
   stylesheet already styles them. An image is embedded as a `data:` URI whose
   MIME type comes from its validated file extension.
2. Serves the page and its assets, and waits for the page to set
   `data-noca-render` on its root element.
3. Prints to A4 with `page.pdf()` and rejects output longer than
   `NOCA_RENDERER_MAX_PAGES`, except the complete administrative
   `submissions_history` template, which has no page ceiling.
4. Stamps the footer the job asks for, if any, with
   `shared/services/pdf_footer.py`: `footer_credit` bottom left on every page,
   and, with `number_pages`, the page number bottom right when the PDF has more
   than one page. The footer is drawn after printing rather than by Chromium's
   header/footer templates because only the finished PDF knows its page count.
   The renderer writes the footer as a pypdf incremental update, preserving
   Chromium's object IDs, document metadata, and links. This avoids the object
   count warning a full clone can emit when compared to the original trailer.

`noca-markdown.js` auto-renders `[data-noca-markdown]` containers but discards
the promise, so a printer couldn't tell when Mermaid and KaTeX finished. The
print templates therefore omit that attribute. A container carrying
`data-noca-markdown-context="editorial"` (the Arena editorial PDF, via `data.markdown_context`)
has each external image replaced, before it reaches the live DOM, by the text
`External image: <alt> — <source URL>` with a clickable source link (and a labelled link for an
enclosing image link), so no external request is attempted. `RENDER_TEMPLATE_VERSION` was bumped
to 5 so cached editorial PDFs are rebuilt. Linked-image references retain their
source URL at the original image position and list the enclosing destination
separately. `renderer/static/print.js` owns
the containers instead: it renders each one separately, so an author's
unclosed code fence in a statement can't swallow the samples after it, through
the module's public
`toHtml()` and `enhance()`, waits for web fonts, and then sets
`data-noca-render` to `done` or `error`.

The print skeleton does not list Mermaid. `noca-markdown.js` carries
`data-noca-vendor-base="/static/vendor/"` and fetches `mermaid.tiny.min.js`
from that allowlisted root only when a job's Markdown holds a diagram;
`enhance()` awaits that download, so `print.js` still waits for every diagram
before printing. A job without diagrams never requests the file.

Graphviz blocks (```` ```dot ````/```` ```graphviz ````) work the same way:
`noca-markdown.js` fetches `noca-graphviz.js` from `/static/js/`, which starts
`noca-graphviz-worker.js`, and the worker imports `/static/vendor/viz-global.js`.
The context-wide request interception in `renderer/browser.py` sees a dedicated
worker's own requests too (its script and `importScripts`), so they come from
the same allowlisted roots and nothing reaches the network; Viz.js's
WebAssembly compiles inside the worker. A diagram must never cost the PDF: the
print page is not the editor preview, so all Graphviz work on it shares one
15 s deadline (module download, worker start, layouts, restarts; 5 s per
layout, 10 s to start the worker), which also closes after two layout timeouts.
Leftover diagrams print as their source with "Diagram could not be drawn.",
leaving at least half of the default 30 s `NOCA_RENDERER_RENDER_TIMEOUT_SECONDS`
for the rest of the page and printing. A contest booklet is one job per
problem, so the deadline applies per problem. The residual risk is a print page
that is slow for reasons outside Graphviz; operators can raise the job timeout.
`tests/browser/test_renderer_graphviz.py` pins a stalled worker and slow
layouts.

`NOCA_RENDERER_RENDER_TIMEOUT_SECONDS` bounds loading, rendering, and printing
together.

On a problem page, a sample (input, output, and explanation) never splits
across pages: the page breaks before it instead, and only a sample taller than
a whole page still splits. Samples print input and output side by side while
every line fits one column (`SIDE_BY_SIDE_MAX_COLUMNS` in `renderer/page.py`,
44 characters of the 9 pt monospace font). When any sample line of a problem
is wider, all of that problem's samples stack input above output, so one
problem never mixes both layouts. Checker sample producers submit only the
public input and sample output. An empty sample output prints an empty block.
The renderer still accepts `null` for an omitted output in earlier manifests.
The render digest includes the actual sample content.

A producer can mark a short section of its Markdown as one unit by wrapping it
in `<div class="noca-print-keep-together">`, with a blank line after the
opening tag and before the closing one so the Markdown inside still renders.
`print.css` gives the block `break-inside: avoid`, so it moves to the next page
whole instead of leaving a lone line behind. The contest ranking rules use it.

Sample interactions print every protocol line without the shared screen
transcript's height cap or scrolling. A transcript taller than a page continues
on subsequent pages, keeping each protocol row together.

Contest reports use a separate A4 landscape template fixed to the light theme.
The producer supplies report aggregates, chart data, site identity, and
embedded balloon artwork. The header explicitly identifies **Site: All sites**
or the selected site name. The renderer includes the same shared report
partials, stylesheet, and ECharts builders as Web, without importing Web or
fetching its authenticated routes. `renderer/static/contest-report.js` waits
for fonts, verifies every chart mounted, freezes charts as PNG images, and
waits for all images to decode before signalling completion. Chart failures
fail the job instead of publishing a PDF with placeholders.

Distribution sections use a single vertical stacked bar beside the table,
through the same `reports-distribution-chart.js` builder as Web. The print
stylesheet caps chart height to fit a landscape page when a table is longer.

Each report section starts on a new page. Charts and table rows stay intact;
large tables continue with repeated headers. Collapsed explanatory captions
stay collapsed, matching the initial HTML view. The problem summary places
its table beside its pie chart to use the landscape page width.

## Network isolation

Chromium processes author-supplied content, and DOMPurify permits
`<img src="http://10.0.0.5/...">`. The renderer therefore never lets the
browser reach the network. The isolation has three layers:

1. The page is served from a fictitious origin, `https://render.noca.invalid`,
   through Playwright request interception. `renderer/page.py:resolve_asset`
   is the complete list of what that origin serves: the shared vendor
   libraries, web fonts, the shared Markdown scripts and styles (under the
   same `/static/shared-css/` prefix Web uses, so `common.css` can import
   `tokens.css` and its siblings), and the renderer's own print assets, by allowlisted directory and file type. Every
   other request is aborted.
2. The browser points at an unreachable proxy with the implicit loopback bypass
   removed, so anything that escapes interception can't connect.
3. Host resolution is disabled.

Chromium runs with its sandbox by default (`NOCA_RENDERER_CHROMIUM_SANDBOX`).
The sandbox creates user namespaces, which Docker's default seccomp profile
blocks without `CAP_SYS_ADMIN`. The sample stack therefore gives the renderer
`containers/renderer/seccomp.json`: Docker's default profile
(`moby/profiles`, `seccomp/default.json`) plus one rule allowing `clone` and
`unshare`. Refresh it from upstream when Docker's default changes, and keep
that rule. Outside Docker, Ubuntu 23.10 and later can also block the sandbox
by restricting unprivileged user namespaces with AppArmor. Disable the
sandbox only where neither fix is possible.

## Deployment

The container installs only Chromium's headless shell
(`playwright install --with-deps --only-shell chromium`) and copies the shared
vendor libraries and fonts from `assets-base`. It mounts the spool and nothing
else. It never mounts the problem storage roots. The sample stack gives it
256 MiB of shared memory, because Chromium needs more than Docker's default.

Several replicas can share one spool and queue. Each renderer prunes the spool
at startup and then hourly. A cached PDF goes once nobody has requested it for
`NOCA_RENDERER_CACHE_MAX_AGE_DAYS` (default 30; `0` keeps them). Every cache hit
refreshes its sidecar's mtime, which is the "last requested" clock. Job
directories, staging directories, and temporary files older than a day go too:
a job outlives its deadline only when nobody is waiting for it, and a new
request for the same content refreshes the job's age. Deleting the spool's
contents by hand is still always safe; a missing PDF is re-rendered.


## Complete submission history template

`submissions_history` is a plain-data administrative template supplied by Web.
It renders nested submissions, judgments, human decisions, and dispatches on
portrait pages, with escaped text and absolute review links. Each submission
starts on a new page; its heading includes a review-link icon, and labeled
metadata and event details flow below it. It uses
only renderer-owned CSS and the existing print completion script.
`process_job` disables the page-count ceiling for this template alone through
`PdfPrinter.print_page(..., enforce_page_limit=False)`. The normal rendering
timeout, retry/error handling, content hash, and PDF cache still apply. Other
templates retain `NOCA_RENDERER_MAX_PAGES`.
