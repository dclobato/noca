# Project instructions

NOCA is a competitive programming platform. Start with
[the architecture overview](docs/ARCHITECTURE.md) when you need module context;
read the linked module documentation relevant to your task.
All paths below are relative to the repository root.

## Development and commands

This Python 3.14+ uv workspace contains `shared`, `web`, `arena`, `autojudge`,
`rating`, `aiassistant`, `healthmonitor`, `animator`, `mailer`, `renderer`, and
`similarity`. Runtime dependencies belong in the owning module's `pyproject.toml`.

- Install the developer environment: `uv sync --all-packages`.
- Install a deployment slice: `uv sync --package noca-<module> --frozen --no-dev`.
- Fetch shared web/arena assets after a fresh install:
  `uv run python scripts/fetch_assets.py`.
- Run an application: `uv run noca-<module>` for any workspace member except
  `shared`. Run only one replica each of `rating`, `mailer` and `similarity`.
  `noca-similarity` needs the pinned Dolos CLI (Node), which only its image
  carries; see `containers/BUILD.md`.

Editable installs load source and templates directly from the workspace.
Run web, arena, and autojudge locally during development. PostgreSQL and Valkey
already run in Docker; use the credentials in `.env`, without starting new
instances.

Use these checks for the affected files and behavior:

| Purpose | Command |
| --- | --- |
| Format Python | `uv run ruff format .` |
| Lint and fix Python | `uv run ruff check --fix .` |
| Type check application code | `uv run mypy .` |
| Test a module | `uv run pytest tests/<module>` |
| Test everything | `uv run pytest` |
| Test in parallel | `uv run pytest -n $(( $(nproc) / 2 ))` |
| Format templates | `uv run djlint <template-path> --reformat` |

For focused changes, pass changed paths to Ruff and djlint to avoid unrelated
formatting. Run relevant tests and type checks before committing code; broaden
coverage for shared behavior or cross-module changes. Documentation-only edits
need link, accuracy, and whitespace checks, not the application test suite.
Fix errors introduced or exposed by your changes. Report unrelated failures
with enough evidence to distinguish them from regressions.

The serial test suite takes over 14 minutes; a parallel run on every core takes
about five to nine, and longer on half of them. Allow generous timeouts. Run parallel tests on half of the available
cores, `-n $(( $(nproc) / 2 ))`, so the machine stays usable; don't use
`-n auto`, which takes every core. Parallel tests use one Valkey logical
database per worker and support at most 14 workers.
Mypy excludes `tests/`, `scripts/`, `sample_question/`, and `migrations/` in
`pyproject.toml`; `uv run mypy .` covers the same application surface as listing
all eleven members explicitly.

## Code conventions

Reuse existing project utilities and dependencies before adding new ones.
Before implementing substantial functionality that an external library could
provide, check PyPI for a maintained option. Routine fixes, refactors, and
frontend edits do not require a package search.

- Follow PEP 8, use descriptive names, and add type hints to all function
  parameters and return types.
- Write Google-style docstrings for functions and classes.
- Use four spaces for Python. Follow `pyproject.toml` for formatting: Ruff's
  line length is 120; djlint uses two-space indentation and 100-character lines.
- Python 3.14 permits `except X, Y:` without parentheses; do not flag it as
  invalid syntax.
- Keep source files focused, usually below 300 lines. Smaller files are fine;
  do not pad them. Review files above 500 lines for cohesive extraction; avoid
  files above 1,000 lines and do not create or grow files to 1,500+ lines.
  See [the clean code guidelines](docs/CLEAN_CODE_SOURCE_CODE.md).
- For every new table, assess its write pattern. High-churn tables and tables
  pruned by retention/reaper loops need tightened per-table `autovacuum_*`
  parameters in a migration. Low-churn/reference tables do not. See
  `migrations/versions/202607180003_tune_autovacuum.py`.

Add this header to new source files and update it in source files you modify,
using the language's comment syntax. Do not touch otherwise unchanged files
solely to update a header.

```python
#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
```

## Frontend

Use HTML, CSS, vanilla JavaScript, and Bootstrap. Follow
[the UI patterns](docs/PADROES_UI.md) and reuse existing assets before adding
styles or scripts:

| Module | Styles | Scripts |
| --- | --- | --- |
| Shared | `shared/static/css/common.css` | `shared/static/js/` |
| Web | `web/static/css/contest.css` | `web/static/js/` |
| Arena | `arena/static/css/arena.css` | `arena/static/js/` |

Do not use inline styles or executable inline JavaScript. Put new page scripts
in the owning module's script directory and include them from the template.
Non-executable data blobs, including the Markdown source below, are allowed.
Use Flatpickr for every date/time picker; reuse `shared/static/js/flatpickr-init.js`.
Examples: `arena/template/auth/login.html` and
`arena/template/classes/problem_set_manage.html`.

### Markdown rendering

`shared/static/js/noca-markdown.js` is the only rendering pipeline. Never
reimplement its parsing, sanitization, DOM injection, Mermaid, KaTeX, or
directive steps. Page scripts must not call `marked.parse()`,
`DOMPurify.sanitize()`, or `renderMathInElement()` directly.

Bind declaratively with the required `noca-markdown` class:

```html
<!-- External, entity-escaped source -->
<div class="noca-markdown" data-noca-markdown="statement-src"></div>
<script id="statement-src" type="text/plain">{{ value | e }}</script>

<!-- In-place source -->
<div class="noca-markdown" data-noca-markdown>{{ value | e }}</div>
```

- Both web/arena `_base.html` templates load the module. Include the vendor
  libraries needed by the page: marked, DOMPurify, and, when used, KaTeX
  (including auto-render and CSS). Never include Mermaid or Viz.js/Graphviz:
  the module fetches them only when content holds a diagram, from the
  directory named by its tag's `data-noca-vendor-base` and from its own
  directory. Standalone pages must also load `noca-markdown.js`,
  with `data-noca-vendor-base="{{ request.url_for('static_vendor', path='') }}"`.
- Code that owns an element, such as EasyMDE previews, uses
  `window.NocaMarkdown.toHtml()`, `.enhance()`, `.render()`, or `.renderAll()`.
- Put rendered-Markdown styles in `shared/static/css/common.css` under
  `:is(.noca-markdown, .editor-preview)`. Preserve `:is()` and explicit table
  element selectors so EasyMDE does not override directive styling.
- Never enumerate Markdown container IDs in CSS or JS selector lists.

Read [the full Markdown contract](docs/SHARED_SERVICES.md) when changing this
pipeline or its integrations.

### Arena reusable components

For admin list pages, follow the **Admin List Page** section in
`docs/PADROES_UI.md` and `arena/template/admin/problem_list.html`:

- Header: `d-flex flex-wrap gap-2 align-items-center justify-content-between mb-3`;
  use `mb-0` on the heading.
- Add button: `btn btn-primary btn-sm`, `add` icon, "Add new <entity>".
- Search wrapper: `flex-grow-1 arena-filter-search`.
- Filter button: `btn btn-secondary btn-sm`, `filter_list` icon, "Filter".
- Always show the clear-filters link; style it according to `_filters_active`.

Reuse `arena/static/js/arena-rating-history-chart.js` for rating charts.
Provide an endpoint returning
`{"history": [{"ts": "<ISO8601>", "rating": <int>}, ...]}`, and include
`users/_rating_history_chart.html` with a unique `chart_id` and endpoint
`data_url`. Copy the ECharts and chart-script includes from
`arena/template/users/profile.html` into the page's `extra_script` block.
Reusing the chart for other entities requires no new chart JavaScript.

## Configuration

For each new, renamed, or removed configuration variable, update all applicable
locations in the same change:

1. `docs/CONFIG.md`: meaning, range, and default.
2. The environment template: `.env.<module>.full` for one reader, otherwise the
   shared layer matching the exact set of readers (`common`, `database`,
   `http`, `webarena`, `email`, `storage`, `workers`, or `aireview`). Define each
   variable in exactly one template. If no layer matches, add one to
   `env_layers.toml` and every stack that needs it.
3. `docker-compose.yml.sample` only when the container requires a different
   value, such as a bind address, service hostname, mount path, or pinned port.

Never interpolate application variables with `${...}` in Compose. Only
variables owned by `.env.compose.full` may be interpolated. Compose reads
interpolation from the shell/project-root `.env`, not `env_file`, and
`environment` overrides `env_file` values.
Read [environment layering](docs/ENV_LAYERS.md) and run
`uv run pytest tests/test_env_layers.py` for configuration changes.

## Version changes

Keep application versions and internal cache, format, protocol, and rules
version constants unchanged during feature work. Defer their increments to
the [bump-version skill](.claude/skills/bump-version/SKILL.md), which audits the
complete release diff and increments each affected marker once before the
release checks. Identify pending version changes in the feature's handoff.
Prepare compatibility handling and tests with the feature; a deferred increment
does not permit redefining an already released format or protocol version.

The [internal version inventory](.claude/skills/bump-version/references/internal-versions.md)
lists the markers and their triggers. Historical compatibility thresholds stay
fixed; dependency pins, encryption-key versions, and per-user session counters
follow their own update or rotation workflows, not application releases.

For an image-only hotfix, use the
[publish-hotfix skill](.claude/skills/publish-hotfix/SKILL.md): rebuild affected
applications and retag unchanged image digests in both registries, preserving
both architectures. This is separate from a full Git release.

## Documentation impact

Review documentation impact for every change. Update every applicable document
in the same change; requirements overlap. Avoid edits that do not change the
meaning merely to satisfy this checklist.

| Change | Required documentation |
| --- | --- |
| Web/arena route created, updated, or removed | Both `<module>/docs/ROUTES.md` and `<module>/docs/URL_FOR_REFERENCE.md` |
| Service created, updated, or removed | Owning module's `docs/SERVICES.md`, or `docs/SHARED_SERVICES.md` for shared services |
| Cross-module architecture | `docs/ARCHITECTURE.md` |
| Internal module architecture | `docs/ARCHITECTURE_<MODULE>.md` |
| AI review flow | `docs/AIREVIEW_FLOW.md` and `docs/AIASSISTANT.md` |
| Shared service | `docs/SHARED_SERVICES.md` |
| Judge Dockerfile or startup behavior | `docs/CONTAINER_STARTUP_OPTIONS.md` |
| Submission lifecycle or autojudge flow | `docs/DATA_FLOW_FROM_SUBMISSION_TO_VERDICT.md` |
| Configuration variable | Locations in the configuration section above |
