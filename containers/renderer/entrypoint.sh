#!/usr/bin/env bash
# NOCA -- Next Online Contest Administrator
# Copyright (c) 2026 The NOCA Authors (see AUTHORS)
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

# containers/renderer/entrypoint.sh
#
# Drop to the runtime user, then start the renderer worker. The worker waits
# for Valkey itself; it has no database and therefore no migration wait.

set -euo pipefail

setup_runtime_user() {
    local target_uid="${PUID:-1000}"
    local target_gid="${PGID:-100}"
    local target_user="noca"
    local target_group="noca"
    local target_home="/home/${target_user}"
    local current_uid
    local current_gid
    local existing_group
    local existing_user

    [[ "$target_uid" =~ ^[0-9]+$ ]] || {
        echo "[renderer-entrypoint] PUID must be numeric: ${target_uid}" >&2
        exit 1
    }
    [[ "$target_gid" =~ ^[0-9]+$ ]] || {
        echo "[renderer-entrypoint] PGID must be numeric: ${target_gid}" >&2
        exit 1
    }

    current_uid="$(id -u)"
    current_gid="$(id -g)"
    if [[ "$current_uid" == "$target_uid" && "$current_gid" == "$target_gid" ]]; then
        export HOME="${HOME:-$target_home}"
        export USER="${USER:-$target_user}"
        export LOGNAME="${LOGNAME:-$target_user}"
        return
    fi

    if [[ "$current_uid" != "0" ]]; then
        echo "[renderer-entrypoint] startup requires root for ${target_uid}:${target_gid}" >&2
        exit 1
    fi

    existing_group="$(getent group "$target_gid" | cut -d: -f1 || true)"
    if [[ -n "$existing_group" ]]; then
        target_group="$existing_group"
    elif getent group "$target_group" >/dev/null; then
        groupmod -g "$target_gid" "$target_group"
    else
        groupadd -g "$target_gid" "$target_group"
    fi

    existing_user="$(getent passwd "$target_uid" | cut -d: -f1 || true)"
    if [[ -n "$existing_user" ]]; then
        target_user="$existing_user"
        target_home="$(getent passwd "$target_uid" | cut -d: -f6)"
    elif getent passwd "$target_user" >/dev/null; then
        usermod -u "$target_uid" -g "$target_gid" -d "$target_home" "$target_user"
    else
        useradd -u "$target_uid" -g "$target_gid" -m -d "$target_home" "$target_user"
    fi

    mkdir -p "$target_home" /tmp/uv-cache
    chown -R "$target_uid:$target_gid" "$target_home" /tmp/uv-cache

    exec env HOME="$target_home" USER="$target_user" LOGNAME="$target_user" \
        setpriv --reuid="$target_uid" --regid="$target_gid" --clear-groups \
        "$0" "$@"
}

setup_runtime_user "$@"

cd /app

if [[ "$#" -eq 0 ]]; then
    set -- noca-renderer
fi

echo "[renderer-entrypoint] starting: $*"
exec "$@"
