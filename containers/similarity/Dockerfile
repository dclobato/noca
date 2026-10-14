#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

# noca/similarity
#
# The similarity engine and the one Dolos installation it drives. Dolos is a
# Node CLI whose tree-sitter parsers are native modules: they are compiled once
# here, at build time, against the same Debian release the runtime stage uses,
# and nothing is installed when an analysis starts.
#
# The service is the single-replica ``noca-similarity`` worker. Its entrypoint
# waits for PostgreSQL, Valkey and the schema (it never migrates), then starts
# it. The engine contract tests and the probe bypass the entrypoint:
#
#   docker run --rm -i --entrypoint python noca/similarity -m similarity.probe < records.json
#
# Built with repo root as context.

ARG APP_BASE_REF=noca/app-base:latest

# Digest-pinned like every other base. The Dolos version itself is pinned by
# containers/similarity/dolos/package-lock.json, which also fixes tree-sitter
# and the parser grammars: a different grammar can change a score.
FROM node:24.19.0-trixie-slim@sha256:ab3eebe934147fee049b5eb83c570f68c849a13c930bdfa482de99fcdfa3b3de AS dolos

RUN apt-get -o Acquire::Retries=3 update \
    && apt-get -o Acquire::Retries=3 install -y --no-install-recommends \
        g++ make python3 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/dolos

COPY containers/similarity/dolos/package.json containers/similarity/dolos/package-lock.json /opt/dolos/

# `npm ci` installs exactly the locked tree. The native modules are then built
# by name: npm does not run dependency install scripts unless they are approved,
# and rebuilding these three explicitly is that approval, written down.
RUN npm ci --ignore-scripts --no-audit --no-fund

COPY containers/similarity/dolos/select_parsers.py /tmp/select_parsers.py
COPY similarity/engine/languages.py /tmp/dolos_languages.py

# The upstream package builds and eagerly imports every bundled parser. Filter
# both lists before compiling, using the engine's map as the single allowlist.
RUN python3 /tmp/select_parsers.py /opt/dolos/node_modules/@dodona/dolos-parsers /tmp/dolos_languages.py \
    && npm rebuild --foreground-scripts tree-sitter tree-sitter-compat @dodona/dolos-parsers \
    && npm cache clean --force

FROM ${APP_BASE_REF}

LABEL org.opencontainers.image.source="https://github.com/dclobato/noca"

COPY --from=dolos /usr/local/bin/node /usr/local/bin/node
COPY --from=dolos /opt/dolos /opt/dolos

RUN ln -s /opt/dolos/node_modules/.bin/dolos /usr/local/bin/dolos \
    && dolos --version

RUN --mount=type=cache,target=/tmp/uv-cache \
    uv sync --frozen --no-dev --package noca-similarity --no-install-workspace

COPY shared /app/shared
COPY similarity /app/similarity
COPY migrations /app/migrations
COPY scripts/wait_for_migrations.py /app/scripts/wait_for_migrations.py
COPY containers/similarity/entrypoint.sh /app/entrypoint.sh

RUN chmod +x /app/entrypoint.sh

RUN --mount=type=cache,target=/tmp/uv-cache \
    uv sync --frozen --no-dev --package noca-similarity

# One real analysis per supported parser: a native module that failed to build
# or load breaks the image build here instead of a later analysis.
RUN python -m similarity.probe --selfcheck

ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["noca-similarity"]
