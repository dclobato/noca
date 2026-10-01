# PDF renderer and render spool, before v22.4.0

v22.4.0 adds `noca-renderer`, a worker that prints Markdown to A4 PDF in headless Chromium. Web
uses it for the contest problem booklet and Arena for its problem print button. The renderer
talks to Web and Arena only through Valkey and a shared spool directory. It holds no database
credentials, has no HTTP surface, and mounts nothing but the spool.

The upgrade also carries one database migration. It runs automatically and needs no downtime.

Without the renderer, Web and Arena still start and run normally. The booklet and print buttons
answer `503` until a renderer is running, so steps 1-5 can also follow the upgrade.

## 1. Create the spool directory

Create the directory on the host before any container mounts it. Docker creates a missing
bind-mount source as `root:root`, and no entrypoint `chown`s the spool. Web, Arena, and the
renderer all run as `PUID:PGID`, so a root-owned spool makes the renderer exit at startup and
every print request fail.

```bash
mkdir -p "${NOCA_DATA_ROOT:-.}/render_spool"
chown "${PUID:-1000}:${PGID:-100}" "${NOCA_DATA_ROOT:-.}/render_spool"
```

Web, Arena, and the renderer must use the same `PUID` and `PGID`. The renderer deletes idle
cached PDFs, and Web and Arena mark each PDF they serve as recently used. Both only work when
all three run as the same user.

Keep the spool outside the problem storage roots. It holds only derived, disposable data, and
it doesn't need a backup. Deleting its contents is always safe: a missing PDF is rendered again
on its next request.

## 2. Add the two new environment layers

Copy the new templates next to the other layers:

- `.env.render.full` holds `NOCA_SPOOL_DIR`, which Web, Arena, and the renderer all read.
- `.env.renderer.full` holds the renderer-only settings.

In the sample stack, leave `NOCA_SPOOL_DIR` empty in the layer. Compose sets it per service to
the container mount path (`/data/render_spool`). While `NOCA_SPOOL_DIR` is empty in Web or Arena,
that module turns PDF rendering off.

Settings worth reviewing in `.env.renderer.full`:

| Variable | Default | Notes |
| --- | --- | --- |
| `NOCA_RENDERER_CACHE_MAX_AGE_DAYS` | `30` | Deletes cached PDFs nobody requested for this many days; `0` keeps them forever. |
| `NOCA_RENDERER_CHROMIUM_SANDBOX` | `true` | Keep it on; step 4's seccomp profile lets the sandbox start in Docker. |
| `NOCA_RENDERER_MAX_PAGES` | `100` | Longer PDFs are rejected instead of cached. |

See `docs/CONFIG.md` for the rest.

## 3. Move `NOCA_RENDER_JOB_TTL_SECONDS` to the shared Web/Arena layer

`NOCA_RENDER_JOB_TTL_SECONDS` sets how long a queued render job stays valid (30-3600 seconds,
default 300). It moved from Web's own layer to `.env.webarena` because Arena reads it too. If you
changed it from the default:

1. Add `NOCA_RENDER_JOB_TTL_SECONDS=<your value>` to `.env.webarena`.
2. Delete it from `.env.web` and every other Web-only override.

Don't leave the old Web entry in place. Compose loads the module layer after `webarena`, so a
stale Web line would override the shared value for Web alone.

## 4. Update the Compose file

Merge these changes from `docker-compose.yml.sample`:

- **`web` and `arena`:** add `.env.render.full` to `env_file:`, just before the module's own
  layer. Set `NOCA_SPOOL_DIR: /data/render_spool` under `environment:`. Mount
  `${NOCA_DATA_ROOT:-.}/render_spool:/data/render_spool`.
- **New `renderer` service:** copy it whole. It loads the `common`, `render`, and `renderer`
  layers, mounts only the spool, and sets `shm_size: 256m` because Chromium needs more shared
  memory than Docker's 64 MiB default.
- **Seccomp profile for `renderer`:** copy `containers/renderer/seccomp.json` from the release
  to the same relative path next to your Compose file. The service's `security_opt:` points at
  it. Docker's default seccomp profile blocks the user namespaces Chromium's sandbox needs, so
  without this profile the renderer exits at startup with `No usable sandbox!`. The profile is
  Docker's default plus `clone` and `unshare`.

If you already upgraded and set `NOCA_RENDERER_CHROMIUM_SANDBOX=false` to get past that error,
add the profile and `security_opt:`, set the variable back to `true`, and run
`docker compose up -d renderer`. The log should show `Chromium ... launched (sandbox=True)`.

Run `uv run pytest tests/test_env_layers.py` against your copy if it tracks the sample closely.
It checks each service's `env_file:` order.

## 5. Pull the renderer image and start it

The release publishes the `renderer` image with the other application images.

```bash
docker compose pull renderer
docker compose up -d renderer
```

The renderer publishes worker presence, so it appears on the health monitor. It then prunes the
spool at startup and every hour.

## 6. Let the database migration run

Migration `202609180001` adds five columns to `arena_submission_judgments` for Arena's
infrastructure-failure recovery. It has no data backfill, and the one column with a default uses
a constant, so PostgreSQL adds the columns without rewriting the table.

Nothing to do by hand: the Web and Arena entrypoints run `scripts/run_migrations.py` on start, and
Autojudge waits for the schema before it starts.

## 7. Check the reverse proxy timeout

Arena's print route waits up to 30 seconds for an uncached PDF before answering
`503 Retry-After: 5`. Set the proxy's upstream read timeout above 30 seconds, with some headroom,
or users get a gateway error instead of Arena's retry response. Arena sends nothing, not even
headers, until the PDF is ready or its wait ends, so the timeout that matters is the one for the
upstream's response headers.

- **nginx:** the default `proxy_read_timeout` of 60 seconds is enough.
- **Caddy:** `reverse_proxy` has no upstream timeouts by default, so nothing needs changing. If
  your Caddyfile sets `response_header_timeout` or `read_timeout` in a `transport http` block, or
  a `write` timeout under the global `servers` options, keep each above 30 seconds:

  ```caddy
  arena.example.org {
      reverse_proxy arena:8001 {
          transport http {
              response_header_timeout 60s
              read_timeout 60s
          }
      }
  }
  ```

- **Cloudflare in front of the proxy:** its default 100-second wait for the origin is enough.

## 8. Verify

1. As a contest admin in Web, open the contest's Export/Import page and generate the problem
   booklet.
2. In Arena, open any problem and press the print button. The PDF opens in the browser.
3. `render_spool/cache/` now holds `<hash>.pdf` files with `.pdf.sha256` sidecars, and
   `render_spool/jobs/` is empty or nearly so.
