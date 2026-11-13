#!/usr/bin/env bash
#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

set -Eeuo pipefail
umask 077

readonly SCRIPT_NAME="${0##*/}"
readonly BACKUP_FORMAT_VERSION="1"
readonly BACKUP_RETENTION_COUNT=1
readonly RESTIC_MAX_RETRIES=3
readonly RESTIC_RETRY_DELAY_SECONDS=120
readonly TIMESTAMP="$(date -u +%Y%m%dT%H%M%SZ)"
readonly RESTIC_BINARY="${NOCA_RESTIC_BINARY:-/opt/scripts/restic}"

# Run from the production Compose directory. Override NOCA_PROJECT_DIR and
# NOCA_BACKUP_DIR when the deployment or Restic source directory is elsewhere.

log() {
    printf '%s [%s] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$SCRIPT_NAME" "$*" >&2
}

die() {
    log "ERROR: $*"
    exit 1
}

require_command() {
    command -v "$1" >/dev/null 2>&1 || die "Required command not found: $1"
}

require_restic_environment() {
    local variable_name

    for variable_name in AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY \
        RESTIC_REPOSITORY RESTIC_PASSWORD RESTIC_HOST; do
        [[ -n "${!variable_name:-}" ]] || \
            die "Backup requires $variable_name"
        export "$variable_name"
    done
}

find_compose_file() {
    local candidate
    for candidate in docker-compose.yaml docker-compose.yml compose.yaml compose.yml; do
        if [[ -f "$PROJECT_DIR/$candidate" ]]; then
            printf '%s\n' "$PROJECT_DIR/$candidate"
            return
        fi
    done
    die "No Compose file found in $PROJECT_DIR"
}

# Every `.env`-style file in the project directory, in increasing precedence:
# the `.full` templates first, then the operator's filled-in copies, then the
# root `.env` last. Populated once, below.
ENV_FILES=()

discover_env_files() {
    local path
    local -a templates=() copies=()

    for path in "$PROJECT_DIR"/.env "$PROJECT_DIR"/.env.*; do
        [[ -f "$path" ]] || continue
        case "$path" in
            "$PROJECT_DIR/.env") continue ;;
            *.full) templates+=("$path") ;;
            *) copies+=("$path") ;;
        esac
    done
    ENV_FILES=("${templates[@]}" "${copies[@]}" "$PROJECT_DIR/.env")
}

# Read one variable out of the layered environment files.
#
# Configuration is split across `.env.<layer>` files (see docs/ENV_LAYERS.md), so
# reading the root `.env` alone would miss NOCA_VALKEY_* entirely and the backup
# would talk to an authenticated Valkey with no credentials. A variable has
# exactly one home -- tests/test_env_layers.py enforces that no two templates
# define the same name -- so scanning them all is unambiguous. The last non-empty
# match wins, which is what makes a filled-in copy beat the empty `.full`
# template it was copied from.
read_dotenv_value() {
    local key="$1"
    local file
    local pattern_prefix
    local value
    local found=""

    pattern_prefix="^[[:space:]]*(export[[:space:]]+)?${key}"
    for file in "${ENV_FILES[@]}"; do
        value="$(sed -n -E \
            "s/${pattern_prefix}[[:space:]]*=[[:space:]]*(.*)$/\\2/p" \
            "$file" | tail -n 1)"
        if [[ "$value" == \"*\" && "$value" == *\" ]]; then
            value="${value:1:${#value}-2}"
        elif [[ "$value" == \'*\' && "$value" == *\' ]]; then
            value="${value:1:${#value}-2}"
        else
            value="${value%%[[:space:]]#*}"
        fi
        # An `if` rather than `&&`: under `set -e` a trailing failed test on the
        # last iteration would make the whole function exit non-zero, aborting
        # the backup whenever the variable is legitimately empty.
        if [[ -n "$value" ]]; then
            found="$value"
        fi
    done
    printf '%s' "$found"
}

service_exists() {
    local wanted="$1"
    local service
    for service in "${COMPOSE_SERVICES[@]}"; do
        [[ "$service" == "$wanted" ]] && return 0
    done
    return 1
}

start_stopped_services() {
    if ((${#STOPPED_SERVICES[@]} > 0)); then
        log "Restarting application services"
        if ! "${COMPOSE[@]}" up -d "${STOPPED_SERVICES[@]}"; then
            log "ERROR: failed to restart one or more application services"
            return 1
        fi
        STOPPED_SERVICES=()
    fi
}

prune_old_backups() {
    local candidate
    local directory_name
    local delete_count
    local index
    local -a backup_directories=()

    # Shell pathname expansion orders these fixed-width UTC timestamps oldest first.
    for candidate in "$BACKUP_ROOT"/*; do
        [[ -d "$candidate" && ! -L "$candidate" ]] || continue
        directory_name="${candidate##*/}"
        [[ "$directory_name" =~ ^[0-9]{8}T[0-9]{6}Z$ ]] || continue
        backup_directories+=("$candidate")
    done

    delete_count=$((${#backup_directories[@]} - BACKUP_RETENTION_COUNT))
    if ((delete_count <= 0)); then
        return
    fi

    log "Removing $delete_count obsolete local backup(s); retaining newest $BACKUP_RETENTION_COUNT"
    for ((index = 0; index < delete_count; index++)); do
        rm -rf -- "${backup_directories[$index]}"
    done
}

ensure_restic_repository() {
    log "Checking Restic repository configuration"
    if ! "$RESTIC_BINARY" cat config >/dev/null 2>&1; then
        log "Restic repository is not initialized; creating it"
        "$RESTIC_BINARY" init || die "Restic repository initialization failed"
    fi

    log "Checking Restic repository integrity"
    "$RESTIC_BINARY" check || die "Restic repository check failed"
}

upload_backups_to_restic() {
    local attempt

    log "Removing stale Restic locks"
    "$RESTIC_BINARY" unlock

    for ((attempt = 1; attempt <= RESTIC_MAX_RETRIES; attempt++)); do
        log "Uploading backups to Restic (attempt $attempt/$RESTIC_MAX_RETRIES)"
        if "$RESTIC_BINARY" backup --tag noca "$BACKUP_ROOT"; then
            log "Restic upload completed"
            return
        fi
        if ((attempt < RESTIC_MAX_RETRIES)); then
            log "Restic upload failed; retrying in $RESTIC_RETRY_DELAY_SECONDS seconds"
            sleep "$RESTIC_RETRY_DELAY_SECONDS"
        fi
    done

    die "Restic upload failed after $RESTIC_MAX_RETRIES attempts"
}

apply_restic_retention() {
    log "Applying Restic retention policy"
    "$RESTIC_BINARY" forget --prune --host "$RESTIC_HOST" --tag noca \
        --keep-daily 7 --keep-weekly 4 --keep-monthly 4
}

cleanup() {
    local exit_status=$?
    start_stopped_services || exit_status=1
    if [[ -n "${STAGING_DIR:-}" && -d "$STAGING_DIR" ]]; then
        rm -rf -- "$STAGING_DIR"
    fi
    exit "$exit_status"
}

PROJECT_DIR="${NOCA_PROJECT_DIR:-$(pwd -P)}"
BACKUP_ROOT="${NOCA_BACKUP_DIR:-$PROJECT_DIR/backups}"

require_command docker
require_command tar
require_command cp
require_command sha256sum
require_command flock
require_command "$RESTIC_BINARY"
require_restic_environment
[[ -f "$PROJECT_DIR/.env" ]] || die "Missing $PROJECT_DIR/.env"
[[ -f "$PROJECT_DIR/.env.crypto" ]] || die "Missing $PROJECT_DIR/.env.crypto"

COMPOSE_FILE="$(find_compose_file)"
COMPOSE=(docker compose --project-directory "$PROJECT_DIR" --env-file "$PROJECT_DIR/.env" \
    -f "$COMPOSE_FILE")
mapfile -t COMPOSE_SERVICES < <("${COMPOSE[@]}" config --services)
mapfile -t RUNNING_SERVICES < <("${COMPOSE[@]}" ps --status running --services)
service_exists postgres || die "Compose service 'postgres' is required"
service_exists valkey || die "Compose service 'valkey' is required"

discover_env_files
# Configuration lives in one file per layer (docs/ENV_LAYERS.md). Archiving a
# fixed pair would restore a host that has the Compose file but none of the
# templates its services name in `env_file:`, so the list is discovered.
FILESYSTEM_CONFIG_PATHS=()
for path in "${ENV_FILES[@]}"; do
    FILESYSTEM_CONFIG_PATHS+=("${path#"$PROJECT_DIR/"}")
done
FILESYSTEM_CONFIG_PATHS+=("${COMPOSE_FILE#"$PROJECT_DIR/"}")
readonly FILESYSTEM_CONFIG_PATHS
readonly REQUIRED_DATA_PATHS=(problem_statements problem_testcases email_log)
# Email and problem template overrides are host state a deployment may simply not
# have: both features are opt-in (NOCA_EMAIL_TEMPLATE_OVERRIDE_DIR,
# NOCA_PROBLEM_TEMPLATE_OVERRIDE_DIR) and their directories are never seeded, so
# their absence is a normal install rather than a broken one. Each is archived
# when it exists, because losing it silently reverts every customized email or
# authoring template to the wording that ships in the image.
readonly OPTIONAL_DATA_PATHS=(email_overrides problem_template_overrides)
for path in "${REQUIRED_DATA_PATHS[@]}" "${FILESYSTEM_CONFIG_PATHS[@]}"; do
    [[ -e "$PROJECT_DIR/$path" ]] || die "Required backup path is missing: $PROJECT_DIR/$path"
done
FILESYSTEM_DATA_PATHS=("${REQUIRED_DATA_PATHS[@]}")
for path in "${OPTIONAL_DATA_PATHS[@]}"; do
    [[ -d "$PROJECT_DIR/$path" ]] && FILESYSTEM_DATA_PATHS+=("$path")
done
readonly FILESYSTEM_DATA_PATHS

mkdir -p -- "$BACKUP_ROOT"
exec 9>"$BACKUP_ROOT/.backup.lock"
flock -n 9 || die "Another Noca backup is already running"

FINAL_DIR="$BACKUP_ROOT/$TIMESTAMP"
[[ ! -e "$FINAL_DIR" ]] || die "Backup directory already exists: $FINAL_DIR"
STAGING_DIR="$(mktemp -d "$BACKUP_ROOT/.${TIMESTAMP}.tmp.XXXXXX")"
STOPPED_SERVICES=()
trap cleanup EXIT INT TERM HUP

ensure_restic_repository

for service in web arena autojudge rating aiassistant mailer renderer similarity healthmonitor animator; do
    for running_service in "${RUNNING_SERVICES[@]}"; do
        if [[ "$running_service" == "$service" ]]; then
            STOPPED_SERVICES+=("$service")
            break
        fi
    done
done

log "Quiescing application services"
if ((${#STOPPED_SERVICES[@]} > 0)); then
    "${COMPOSE[@]}" stop "${STOPPED_SERVICES[@]}"
fi

log "Backing up PostgreSQL"
"${COMPOSE[@]}" exec -T postgres sh -euc \
    'pg_dump --username "$POSTGRES_USER" --format=custom --compress=6 "$POSTGRES_DB"' \
    >"$STAGING_DIR/postgres.dump"
"${COMPOSE[@]}" exec -T postgres sh -euc \
    'pg_dumpall --username "$POSTGRES_USER" --globals-only --no-role-passwords' \
    >"$STAGING_DIR/postgres-globals.sql"

log "Backing up Valkey"
VALKEY_RDB_PATH="/tmp/noca-backup-$TIMESTAMP.rdb"
VALKEY_USER="$(read_dotenv_value NOCA_VALKEY_USER)"
VALKEY_PASSWORD="$(read_dotenv_value NOCA_VALKEY_PASSWORD)"
VALKEY_COMMAND=("${COMPOSE[@]}" exec -T)
if [[ -n "$VALKEY_PASSWORD" ]]; then
    VALKEY_COMMAND+=(-e "VALKEYCLI_AUTH=$VALKEY_PASSWORD")
fi
VALKEY_COMMAND+=(valkey valkey-cli)
if [[ -n "$VALKEY_USER" ]]; then
    VALKEY_COMMAND+=(--user "$VALKEY_USER")
fi
"${VALKEY_COMMAND[@]}" --rdb "$VALKEY_RDB_PATH"
"${COMPOSE[@]}" cp "valkey:$VALKEY_RDB_PATH" "$STAGING_DIR/valkey.rdb"
"${COMPOSE[@]}" exec -T valkey rm -f -- "$VALKEY_RDB_PATH"

# Keep a private copy of the cut: archiving live paths after restarting would
# mix database state with files written after the dump. Reflinks avoid copying
# file contents on supporting filesystems; other filesystems use a full copy.
log "Staging Noca filesystem data"
FILESYSTEM_STAGE="$STAGING_DIR/filesystem"
mkdir -- "$FILESYSTEM_STAGE"
(
    cd "$PROJECT_DIR"
    cp --archive --parents --reflink=auto -- "${FILESYSTEM_DATA_PATHS[@]}" "$FILESYSTEM_STAGE/"
    cp --archive --parents --dereference --reflink=auto -- \
        "${FILESYSTEM_CONFIG_PATHS[@]}" "$FILESYSTEM_STAGE/"
)
start_stopped_services

log "Archiving staged Noca filesystem data"
tar --create --file="$STAGING_DIR/filesystem.tar" --acls --xattrs \
    --numeric-owner --directory="$FILESYSTEM_STAGE" -- "${FILESYSTEM_DATA_PATHS[@]}"
tar --append --file="$STAGING_DIR/filesystem.tar" --acls --xattrs --dereference \
    --numeric-owner --directory="$FILESYSTEM_STAGE" -- "${FILESYSTEM_CONFIG_PATHS[@]}"
rm -rf -- "$FILESYSTEM_STAGE"

cat >"$STAGING_DIR/MANIFEST" <<EOF
backup_format=$BACKUP_FORMAT_VERSION
created_at=$TIMESTAMP
compose_file=${COMPOSE_FILE#"$PROJECT_DIR/"}
EOF
(
    cd "$STAGING_DIR"
    sha256sum MANIFEST filesystem.tar postgres.dump postgres-globals.sql valkey.rdb \
        >SHA256SUMS
)

mv -- "$STAGING_DIR" "$FINAL_DIR"
STAGING_DIR=""
ln -sfn -- "$TIMESTAMP" "$BACKUP_ROOT/latest"
prune_old_backups
upload_backups_to_restic
apply_restic_retention
trap - EXIT INT TERM HUP

log "Local and remote backup completed: $FINAL_DIR"
