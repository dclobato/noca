#!/usr/bin/env bash
# NOCA -- Next Online Contest Administrator
# Copyright (c) 2026 The NOCA Authors (see AUTHORS)
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

# containers/build.sh
#
# Build all NOCA container images.
#
# Usage:
#   ./containers/build.sh              # build app images + all judge images
#   ./containers/build.sh webapp       # build only webapp
#   ./containers/build.sh arena        # build only arena
#   ./containers/build.sh autojudge    # build only autojudge worker
#   ./containers/build.sh rating       # build only rating worker
#   ./containers/build.sh aiassistant  # build only aiassistant worker
#   ./containers/build.sh renderer     # build only the PDF renderer worker
#   ./containers/build.sh similarity   # build only the similarity worker image
#   ./containers/build.sh healthmonitor
#                                  # build only healthmonitor server
#   ./containers/build.sh animator # build only animator server
#   ./containers/build.sh landingpage
#                                  # build only the standalone landing page
#   ./containers/build.sh gcc-c17      # build only gcc-c17 compile + run
#   ./containers/build.sh gcc-cpp23    # build only gcc-cpp23 compile + run
#   ./containers/build.sh python3      # build only python3 compile + run
#   ./containers/build.sh webapp java javascript go rust
#                                  # build webapp + only selected language compile + run
#   ./containers/build.sh --repo ghcr.io/acme/noca
#                                  # set image repository prefix (default: noca)
#   ./containers/build.sh --naming flat
#                                  # flatten image names as <repo>-<component>
#   ./containers/build.sh --alt-repo docker.io/acme/noca --alt-naming flat
#                                  # also tag/push publishable images to a second registry
#   ./containers/build.sh --platforms linux/arm64
#                                  # build single-platform image with buildx and load locally
#   ./containers/build.sh --platforms linux/amd64,linux/arm64 --push
#                                  # push via Buildx Bake without publishing internal bases
#   ./containers/build.sh --cache-repo ghcr.io/acme/noca/buildcache
#                                  # reuse layers between runs through a registry build cache.
#                                  # Reads on every Bake build; writes only with --push, which
#                                  # is the only mode guaranteed to hold registry credentials.
#   ./containers/build.sh --parallel
#                                  # build concurrently via Buildx Bake and load the results
#                                  # into the local daemon (no registry). Single-platform only,
#                                  # since a manifest list cannot be loaded into dockerd; the
#                                  # host platform is selected automatically unless --platforms
#                                  # names exactly one.
#   ./containers/build.sh --no-cache   # force full rebuild
#   ./containers/build.sh --version v2.9.0
#                                  # tag each image with both its slot tag and :slot-v2.9.0
#
# After building, verify images are present with:
#   docker images | grep noca

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NO_CACHE=""
TARGETS=()
PUSH=0
PARALLEL=0
# Registry build cache. Empty disables it entirely, so a developer with no registry
# credentials is unaffected. Each target gets its own tag under this repository:
# a single shared ref cannot work, because concurrent targets in one Bake would each
# overwrite the others' cache manifest.
CACHE_REPO="${NOCA_BUILD_CACHE_REPO:-}"
PLATFORMS="${PLATFORMS:-linux/amd64,linux/arm64}"
PLATFORMS_SET=0
IMAGE_PREFIX="${NOCA_IMAGE_PREFIX:-noca}"
IMAGE_NAMING="${NOCA_IMAGE_NAMING:-path}"
ALT_IMAGE_PREFIX="${NOCA_ALT_IMAGE_PREFIX:-}"
ALT_IMAGE_NAMING="${NOCA_ALT_IMAGE_NAMING:-path}"
VERSION=""
JUDGE_ISOLATE_TAG="${JUDGE_ISOLATE_TAG:-v2.7}"
# Name of the dedicated docker-container builder the push path falls back to when
# the active buildx builder uses the embedded "docker" driver. See containers/BUILD.md
# (Builder Driver / Troubleshooting).
BUILDX_BUILDER="${NOCA_BUILDX_BUILDER:-noca-builder}"
# Extra args appended to the bake command to target an isolated builder, when needed.
BAKE_BUILDER_ARGS=()

# The application images, as opposed to the per-language judge images.
APP_TARGETS=(webapp arena autojudge rating aiassistant mailer renderer healthmonitor animator landingpage similarity)

# Languages whose compile image is built FROM noca/judge-compile-base. Single source
# of truth for both the prerequisite detection and the per-language build loop below;
# every other language builds its compile image from its own upstream base.
COMPILE_BASE_LANGUAGES=(gcc-c17 gcc-cpp23 fpc-pascal haskell lua prolog fortran ocaml harbour)

# The available languages are whatever has a directory under languages/, so adding a
# language means adding its directory — never editing an inventory in this script.
AVAILABLE_LANGUAGES=()
for _lang_dir in "$SCRIPT_DIR"/languages/*/; do
    [[ -d "$_lang_dir" ]] && AVAILABLE_LANGUAGES+=("$(basename "$_lang_dir")")
done
unset _lang_dir

contains_element() {
    local needle="$1"
    shift
    local item
    for item in "$@"; do
        [[ "$item" == "$needle" ]] && return 0
    done
    return 1
}

is_app_target() {
    contains_element "$1" "${APP_TARGETS[@]}"
}

is_language() {
    contains_element "$1" "${AVAILABLE_LANGUAGES[@]}"
}

uses_compile_base() {
    contains_element "$1" "${COMPILE_BASE_LANGUAGES[@]}"
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --no-cache)
            NO_CACHE="--no-cache"
            shift
            ;;
        --repo)
            if [[ $# -lt 2 ]]; then
                echo "--repo requires a value (e.g. ghcr.io/acme/noca)"
                exit 1
            fi
            IMAGE_PREFIX="$2"
            shift 2
            ;;
        --repo=*)
            IMAGE_PREFIX="${1#*=}"
            shift
            ;;
        --version)
            if [[ $# -lt 2 ]]; then
                echo "--version requires a value (e.g. v2.9.0)"
                exit 1
            fi
            VERSION="$2"
            shift 2
            ;;
        --version=*)
            VERSION="${1#*=}"
            shift
            ;;
        --naming)
            if [[ $# -lt 2 ]]; then
                echo "--naming requires a value (path or flat)"
                exit 1
            fi
            IMAGE_NAMING="$2"
            shift 2
            ;;
        --naming=*)
            IMAGE_NAMING="${1#*=}"
            shift
            ;;
        --alt-repo)
            if [[ $# -lt 2 ]]; then
                echo "--alt-repo requires a value (e.g. docker.io/acme/noca)"
                exit 1
            fi
            ALT_IMAGE_PREFIX="$2"
            shift 2
            ;;
        --alt-repo=*)
            ALT_IMAGE_PREFIX="${1#*=}"
            shift
            ;;
        --alt-naming)
            if [[ $# -lt 2 ]]; then
                echo "--alt-naming requires a value (path or flat)"
                exit 1
            fi
            ALT_IMAGE_NAMING="$2"
            shift 2
            ;;
        --alt-naming=*)
            ALT_IMAGE_NAMING="${1#*=}"
            shift
            ;;
        --push)
            PUSH=1
            shift
            ;;
        --parallel|-j)
            PARALLEL=1
            shift
            ;;
        --cache-repo)
            if [[ $# -lt 2 ]]; then
                echo "--cache-repo requires a value (e.g. ghcr.io/acme/noca/buildcache)"
                exit 1
            fi
            CACHE_REPO="$2"
            shift 2
            ;;
        --cache-repo=*)
            CACHE_REPO="${1#*=}"
            shift
            ;;
        --platforms)
            if [[ $# -lt 2 ]]; then
                echo "--platforms requires a value (e.g. linux/amd64,linux/arm64)"
                exit 1
            fi
            PLATFORMS="$2"
            PLATFORMS_SET=1
            shift 2
            ;;
        --platforms=*)
            PLATFORMS="${1#*=}"
            PLATFORMS_SET=1
            shift
            ;;
        --all-languages)
            TARGETS+=("${AVAILABLE_LANGUAGES[@]}")
            shift
            ;;
        *)
            if is_app_target "$1" || is_language "$1"; then
                TARGETS+=("$1")
                shift
            else
                echo "Unknown argument: $1"
                exit 1
            fi
            ;;
    esac
done

case "$IMAGE_NAMING" in
    path|flat) ;;
    *)
        echo "--naming must be either 'path' or 'flat'"
        exit 1
        ;;
esac

case "$ALT_IMAGE_NAMING" in
    path|flat) ;;
    *)
        echo "--alt-naming must be either 'path' or 'flat'"
        exit 1
        ;;
esac

# Default: build app images and all languages that have a directory
if [ ${#TARGETS[@]} -eq 0 ]; then
    TARGETS+=("${APP_TARGETS[@]}")
    TARGETS+=("${AVAILABLE_LANGUAGES[@]}")
fi

USE_BUILDX=0
if [[ "$PLATFORMS_SET" -eq 1 || "$PUSH" -eq 1 || "$PARALLEL" -eq 1 ]]; then
    USE_BUILDX=1
fi

# `--load` writes into the local daemon, which stores one image per tag and cannot hold a
# manifest list, so the concurrent local path is single-platform by construction. Narrow the
# default platform pair down to whatever the daemon actually runs rather than failing on it;
# an explicit multi-platform --platforms is a contradiction and is refused.
if [[ "$PARALLEL" -eq 1 && "$PUSH" -eq 0 ]]; then
    if [[ "$PLATFORMS" == *,* ]]; then
        if [[ "$PLATFORMS_SET" -eq 1 ]]; then
            echo "--parallel loads images into the local daemon and cannot build a manifest list."
            echo "Pass a single platform (e.g. --platforms linux/amd64), or add --push."
            exit 1
        fi
        _host_arch="$(docker version --format '{{.Server.Arch}}' 2>/dev/null || true)"
        [[ -n "$_host_arch" ]] || _host_arch="$(uname -m)"
        case "$_host_arch" in
            x86_64) _host_arch="amd64" ;;
            aarch64) _host_arch="arm64" ;;
        esac
        PLATFORMS="linux/${_host_arch}"
        echo "--parallel: narrowing platforms to the host platform (${PLATFORMS})."
        unset _host_arch
    fi
fi

if [[ "$USE_BUILDX" -eq 1 ]]; then
    if ! docker buildx version >/dev/null 2>&1; then
        echo "docker buildx is required when using --platforms or --push."
        exit 1
    fi
fi

IS_MULTI_PLATFORM=0
if [[ "$PLATFORMS" == *","* ]]; then
    IS_MULTI_PLATFORM=1
fi

if [[ "$USE_BUILDX" -eq 1 && "$IS_MULTI_PLATFORM" -eq 1 && "$PUSH" -ne 1 ]]; then
    echo "Multi-platform builds require --push (manifest lists cannot be loaded locally)."
    exit 1
fi

if [[ -n "$ALT_IMAGE_PREFIX" && "$PUSH" -ne 1 ]]; then
    echo "--alt-repo is only supported with --push."
    exit 1
fi

echo "Building container images for: ${TARGETS[*]}"
echo "Image prefix: $IMAGE_PREFIX"
echo "Image naming: $IMAGE_NAMING"
if [[ -n "$ALT_IMAGE_PREFIX" ]]; then
    echo "Alternate image prefix: $ALT_IMAGE_PREFIX"
    echo "Alternate image naming: $ALT_IMAGE_NAMING"
fi
if [[ -n "$VERSION" ]]; then
    echo "Version tag:  $VERSION"
fi
if [[ "$PUSH" -eq 1 ]]; then
    echo "Mode: buildx bake push"
    echo "Internal bases: kept unpublished"
    echo "Platforms: $PLATFORMS"
elif [[ "$USE_BUILDX" -eq 1 ]]; then
    echo "Mode: buildx"
    echo "Platforms: $PLATFORMS"
    echo "Output: load into local Docker image store"
else
    echo "Mode: single-arch local Docker build"
fi
echo ""

docker_native_platform() {
    local arch
    arch="$(docker version --format '{{.Server.Arch}}' 2>/dev/null || uname -m)"
    case "$arch" in
        x86_64) arch="amd64" ;;
        aarch64) arch="arm64" ;;
    esac
    echo "linux/${arch}"
}

build_image() {
    local tag="$1"
    local context="$2"
    local dockerfile="${3:-}"
    shift 3 || true
    # Remaining positional arguments are KEY=VALUE pairs forwarded as --build-arg.
    local -a extra_build_args=()
    for arg in "$@"; do
        extra_build_args+=(--build-arg "$arg")
    done
    local cmd=()
    echo "──────────────────────────────────────────────────"
    echo "  Building: $tag"
    echo "  Context:  $context"
    if [[ -n "$dockerfile" ]]; then
        echo "  Dockerfile: $dockerfile"
    fi
    echo "──────────────────────────────────────────────────"
    # Compute optional version tag: append VERSION to the slot suffix or add it as a new tag.
    local versioned_tag=""
    if [[ -n "$VERSION" ]]; then
        if [[ "$tag" == *":"* ]]; then
            versioned_tag="${tag}-${VERSION}"
        else
            versioned_tag="${tag}:${VERSION}"
        fi
    fi

    if [[ "$USE_BUILDX" -eq 1 ]]; then
        local output_flag="--load"
        if [[ "$PUSH" -eq 1 ]]; then
            output_flag="--push"
        fi
        cmd=(docker buildx build)
        if [[ -n "$NO_CACHE" ]]; then
            cmd+=("$NO_CACHE")
        fi
        cmd+=(--platform "$PLATFORMS" "$output_flag")
        if [[ -n "$dockerfile" ]]; then
            cmd+=(-f "$dockerfile")
        fi
        cmd+=(-t "$tag")
        if [[ -n "$versioned_tag" ]]; then
            cmd+=(-t "$versioned_tag")
        fi
        cmd+=("${extra_build_args[@]}")
        cmd+=("$context")
    else
        cmd=(docker build)
        if [[ -n "$NO_CACHE" ]]; then
            cmd+=("$NO_CACHE")
        fi
        if [[ -n "$dockerfile" ]]; then
            cmd+=(-f "$dockerfile")
        fi
        cmd+=(-t "$tag")
        if [[ -n "$versioned_tag" ]]; then
            cmd+=(-t "$versioned_tag")
        fi
        cmd+=("${extra_build_args[@]}")
        cmd+=("$context")
    fi
    "${cmd[@]}"
    echo "  ✓  $tag"
    echo ""
}

image_name() {
    local component="$1"
    if [[ "$IMAGE_NAMING" == "flat" ]]; then
        echo "${IMAGE_PREFIX}-${component}"
    else
        echo "${IMAGE_PREFIX}/${component}"
    fi
}

# Ensure the push-mode bake runs on a snapshotter that survives the concurrent
# multi-target build.
#
# The default buildx builder runs BuildKit embedded in dockerd with the containerd
# snapshotter. Under the large NOCA bake (30+ targets, hundreds of concurrent steps)
# it can abort the whole graph with:
#   failed to commit ... during finalize:
#   failed to stat active key during commit: snapshot ... does not exist: not found
# The docker-container driver runs BuildKit isolated in its own container with its
# own snapshot store and does not hit this race. When the active builder already
# uses a non-"docker" driver, nothing changes; otherwise the bake is routed through
# a dedicated docker-container builder via --builder (the caller's default builder
# selection is left untouched).
ensure_container_builder() {
    local current_driver=""
    # Read all of inspect's output (no early awk exit) so the pipe is never closed
    # under the reader, which would SIGPIPE docker and trip pipefail/set -e.
    current_driver="$(docker buildx inspect 2>/dev/null \
        | awk -F': *' '/^Driver:/ { driver = $2 } END { print driver }')" || true

    if [[ -n "$current_driver" && "$current_driver" != "docker" ]]; then
        echo "Buildx driver in use: ${current_driver} (suitable for the NOCA bake)."
        echo ""
        return 0
    fi

    echo "Active buildx builder uses the '${current_driver:-docker}' driver, which is"
    echo "unreliable for the concurrent multi-target NOCA bake (it can abort with"
    echo "\"failed to stat active key during commit: snapshot ... does not exist\")."
    echo "Routing this build through a dedicated docker-container builder: ${BUILDX_BUILDER}"

    if ! docker buildx inspect "$BUILDX_BUILDER" >/dev/null 2>&1; then
        echo "Creating buildx builder '${BUILDX_BUILDER}' (docker-container, host network)..."
        # network=host gives the isolated BuildKit container the host's DNS, routes,
        # and MTU. Without it, network-dependent build steps (e.g. fetch_assets.py)
        # can fail egress, notably on WSL2. See containers/BUILD.md (Builder Driver).
        docker buildx create --name "$BUILDX_BUILDER" \
            --driver docker-container --driver-opt network=host --bootstrap >/dev/null
    fi
    BAKE_BUILDER_ARGS=(--builder "$BUILDX_BUILDER")
    echo ""
    echo "Note: cross-arch platforms need QEMU/binfmt registered on the host."
    echo "      If the foreign-arch build fails with 'exec format error', run:"
    echo "        docker run --privileged --rm tonistiigi/binfmt --install all"
    echo ""
}

build_with_bake() {
    # $1: "push" to publish manifest lists, or "load" to import into the local daemon.
    local bake_mode="${1:-push}"
    local name_separator="/"
    local alt_name_separator="/"
    local bake_no_cache="false"
    local -a bake_targets=()
    local repo_root
    local target=""
    local dir=""
    local -a bake_output=()
    local -a bake_cache=()
    local cache_target=""

    repo_root="$(cd "$SCRIPT_DIR/.." && pwd)"

    if [[ "$IMAGE_NAMING" == "flat" ]]; then
        name_separator="-"
    fi
    if [[ "$ALT_IMAGE_NAMING" == "flat" ]]; then
        alt_name_separator="-"
    fi
    if [[ -n "$NO_CACHE" ]]; then
        bake_no_cache="true"
    fi

    for target in "${TARGETS[@]}"; do
        case "$target" in
            webapp|arena|autojudge|rating|aiassistant|mailer|renderer|healthmonitor|animator|landingpage|similarity)
                bake_targets+=("$target")
                ;;
            *)
                dir="$SCRIPT_DIR/languages/$target"
                if [[ ! -d "$dir" ]]; then
                    echo "  ✗  No directory for language '$target' at $dir — skipping"
                    continue
                fi
                if [[ -d "$dir/compile" ]]; then
                    bake_targets+=("judge-${target}-compile")
                fi
                if [[ -d "$dir/run" ]]; then
                    bake_targets+=("judge-${target}-run")
                fi
                ;;
        esac
    done

    if [[ ${#bake_targets[@]} -eq 0 ]]; then
        echo "No publishable targets were selected."
        exit 1
    fi

    if [[ "$bake_mode" == "load" ]]; then
        # Set the output per requested target rather than passing --load, which expands to
        # `--set *.output=type=docker` and would also flip the four internal base targets away
        # from their `type=cacheonly`. Those bases are resolved in-graph through bake `contexts`
        # and are deliberately never exported; loading them would leave dangling untagged
        # images and break the invariant the bake file documents.
        for target in "${bake_targets[@]}"; do
            bake_output+=(--set "${target}.output=type=docker")
        done
        echo "Build path: Buildx Bake (parallel, loading into the local daemon)"
    else
        bake_output+=(--push)
        echo "Publish path: Buildx Bake"
    fi
    if [[ -n "$CACHE_REPO" ]]; then
        # The internal bases carry the most expensive layers in the graph -- isolate is
        # compiled from source and judge-compile-base is shared by eight compile images --
        # and they are `type=cacheonly`, so without their own cache entries every run
        # rebuilds them before it can reuse anything downstream. They are dependencies
        # rather than requested targets, so they are named explicitly here.
        for cache_target in "${bake_targets[@]}" \
            app-base assets-base isolate-base judge-compile-base; do
            bake_cache+=(--set "${cache_target}.cache-from=type=registry,ref=${CACHE_REPO}:${cache_target}")
            if [[ "$bake_mode" == "push" ]]; then
                # mode=max keeps intermediate stages, which is what makes the multi-stage
                # builders (isolate, lua) reusable rather than just their final layer.
                # Writing needs push access to the cache repository, so it is limited to
                # the mode that is already authenticated against a registry.
                # image-manifest=true,oci-mediatypes=true writes the cache as an OCI image
                # manifest. Buildx's default cache manifest type is rejected by Docker Hub
                # and ECR; GHCR accepts either, so this is set unconditionally rather than
                # branched on the registry.
                bake_cache+=(--set "${cache_target}.cache-to=type=registry,ref=${CACHE_REPO}:${cache_target},mode=max,image-manifest=true,oci-mediatypes=true")
            fi
        done
        if [[ "$bake_mode" == "push" ]]; then
            echo "Build cache: ${CACHE_REPO} (read/write)"
        else
            echo "Build cache: ${CACHE_REPO} (read-only; writes require --push)"
        fi
    fi
    echo "Bake targets: ${bake_targets[*]}"
    echo ""

    (
        cd "$repo_root"
        env \
            REPO="$IMAGE_PREFIX" \
            ALT_REPO="$ALT_IMAGE_PREFIX" \
            VERSION="$VERSION" \
            PLATFORMS="$PLATFORMS" \
            NAME_SEPARATOR="$name_separator" \
            ALT_NAME_SEPARATOR="$alt_name_separator" \
            BAKE_NO_CACHE="$bake_no_cache" \
            JUDGE_ISOLATE_TAG="$JUDGE_ISOLATE_TAG" \
            docker buildx bake "${BAKE_BUILDER_ARGS[@]}" \
            --file containers/docker-bake.hcl \
            "${bake_cache[@]}" "${bake_output[@]}" "${bake_targets[@]}"
    )
}

if [[ "$PUSH" -eq 1 ]]; then
    ensure_container_builder
    build_with_bake push
    echo "══════════════════════════════════════════════════"
    echo "  All requested images built successfully."
    echo ""
    echo "  Verify manifests:"
    echo "    docker buildx imagetools inspect $(image_name webapp)"
    echo "    docker buildx imagetools inspect $(image_name rating)"
    echo "    docker buildx imagetools inspect $(image_name "judge-<language>"):<compile|run>"
    echo "══════════════════════════════════════════════════"
    exit 0
fi

if [[ "$PARALLEL" -eq 1 ]]; then
    ensure_container_builder
    build_with_bake load
    echo "══════════════════════════════════════════════════"
    echo "  All requested images built successfully."
    echo ""
    echo "  Verify images:"
    echo "    docker images | grep '${IMAGE_PREFIX%%/*}'"
    echo "══════════════════════════════════════════════════"
    exit 0
fi

# Determine which base images are needed and build them as prerequisites.
NEED_APP_BASE=0
NEED_ASSETS_BASE=0
NEED_ISOLATE_BASE=0
NEED_JUDGE_COMPILE_BASE=0

for target in "${TARGETS[@]}"; do
    if [[ "$target" == "webapp" || "$target" == "arena" \
       || "$target" == "autojudge" || "$target" == "rating" \
       || "$target" == "aiassistant" || "$target" == "mailer" || "$target" == "healthmonitor" \
       || "$target" == "animator" || "$target" == "renderer" \
       || "$target" == "similarity" ]]; then
        NEED_APP_BASE=1
    fi
    if [[ "$target" == "webapp" || "$target" == "arena" \
       || "$target" == "healthmonitor" || "$target" == "animator" \
       || "$target" == "landingpage" || "$target" == "renderer" ]]; then
        NEED_ASSETS_BASE=1
    fi
    lang_dir="$SCRIPT_DIR/languages/$target"
    if [[ -d "$lang_dir/run" ]]; then
        NEED_ISOLATE_BASE=1
    fi
    if uses_compile_base "$target"; then
        NEED_JUDGE_COMPILE_BASE=1
    fi
done

if [[ "$NEED_APP_BASE" -eq 1 ]]; then
    build_image "$(image_name app-base)" "$SCRIPT_DIR/.." "$SCRIPT_DIR/app-base/Dockerfile"
fi

# Compute pinned base refs for consumers: versioned when --version set, else :latest.
APP_BASE_REF="$(image_name app-base):${VERSION:-latest}"
ASSETS_PLATFORM="$(docker_native_platform)"
if [[ "$USE_BUILDX" -eq 1 && "$PLATFORMS_SET" -eq 1 ]]; then
    ASSETS_PLATFORM="$PLATFORMS"
fi

if [[ "$NEED_ASSETS_BASE" -eq 1 ]]; then
    # Assets are platform-agnostic (JS/CSS/fonts/SVGs). Local single-platform
    # builds keep assets-base on the selected/native platform so it can inherit
    # the locally built app-base image. Multi-platform push uses Bake, where the
    # assets target remains linux/amd64 and resolves app-base through target:.
    if ! docker buildx version >/dev/null 2>&1; then
        echo "docker buildx is required to build assets-base."
        exit 1
    fi
    local_tag="$(image_name assets-base):${VERSION:-latest}"
    echo "──────────────────────────────────────────────────"
    echo "  Building: $local_tag ($ASSETS_PLATFORM)"
    echo "  Context:  $SCRIPT_DIR/.."
    echo "  Dockerfile: $SCRIPT_DIR/assets-base/Dockerfile"
    echo "──────────────────────────────────────────────────"
    docker buildx build \
        ${NO_CACHE} \
        --platform "$ASSETS_PLATFORM" \
        --load \
        -f "$SCRIPT_DIR/assets-base/Dockerfile" \
        --build-arg "APP_BASE_REF=${APP_BASE_REF}" \
        -t "$local_tag" \
        "$SCRIPT_DIR/.."
    echo "  ✓  $local_tag"
    echo ""
fi

if [[ "$NEED_ISOLATE_BASE" -eq 1 ]]; then
    build_image "$(image_name isolate-base)" "$SCRIPT_DIR/isolate-base" "" \
        "JUDGE_ISOLATE_TAG=${JUDGE_ISOLATE_TAG}"
fi

if [[ "$NEED_JUDGE_COMPILE_BASE" -eq 1 ]]; then
    build_image "$(image_name judge-compile-base)" "$SCRIPT_DIR/judge-compile-base"
fi

ASSETS_BASE_REF="$(image_name assets-base):${VERSION:-latest}"
ISOLATE_BASE_REF="$(image_name isolate-base):${VERSION:-latest}"
JUDGE_COMPILE_BASE_REF="$(image_name judge-compile-base):${VERSION:-latest}"

for target in "${TARGETS[@]}"; do
    if [[ "$target" == "webapp" ]]; then
        build_image "$(image_name webapp)" "$SCRIPT_DIR/.." "$SCRIPT_DIR/webapp/Dockerfile" \
            "APP_BASE_REF=${APP_BASE_REF}" \
            "ASSETS_BASE_REF=${ASSETS_BASE_REF}" \
            "ASSETS_PLATFORM=${ASSETS_PLATFORM}"
        continue
    fi

    if [[ "$target" == "arena" ]]; then
        build_image "$(image_name arena)" "$SCRIPT_DIR/.." "$SCRIPT_DIR/arena/Dockerfile" \
            "APP_BASE_REF=${APP_BASE_REF}" \
            "ASSETS_BASE_REF=${ASSETS_BASE_REF}" \
            "ASSETS_PLATFORM=${ASSETS_PLATFORM}"
        continue
    fi

    if [[ "$target" == "autojudge" ]]; then
        build_image "$(image_name autojudge)" "$SCRIPT_DIR/.." "$SCRIPT_DIR/autojudge/Dockerfile" \
            "APP_BASE_REF=${APP_BASE_REF}"
        continue
    fi

    if [[ "$target" == "rating" ]]; then
        build_image "$(image_name rating)" "$SCRIPT_DIR/.." "$SCRIPT_DIR/rating/Dockerfile" \
            "APP_BASE_REF=${APP_BASE_REF}"
        continue
    fi

    if [[ "$target" == "aiassistant" ]]; then
        build_image "$(image_name aiassistant)" "$SCRIPT_DIR/.." "$SCRIPT_DIR/aiassistant/Dockerfile" \
            "APP_BASE_REF=${APP_BASE_REF}"
        continue
    fi

    if [[ "$target" == "mailer" ]]; then
        build_image "$(image_name mailer)" "$SCRIPT_DIR/.." "$SCRIPT_DIR/mailer/Dockerfile" \
            "APP_BASE_REF=${APP_BASE_REF}"
        continue
    fi

    if [[ "$target" == "renderer" ]]; then
        build_image "$(image_name renderer)" "$SCRIPT_DIR/.." "$SCRIPT_DIR/renderer/Dockerfile" \
            "APP_BASE_REF=${APP_BASE_REF}" \
            "ASSETS_BASE_REF=${ASSETS_BASE_REF}" \
            "ASSETS_PLATFORM=${ASSETS_PLATFORM}"
        continue
    fi

    if [[ "$target" == "similarity" ]]; then
        build_image "$(image_name similarity)" "$SCRIPT_DIR/.." "$SCRIPT_DIR/similarity/Dockerfile" \
            "APP_BASE_REF=${APP_BASE_REF}"
        continue
    fi

    if [[ "$target" == "healthmonitor" ]]; then
        build_image "$(image_name healthmonitor)" "$SCRIPT_DIR/.." "$SCRIPT_DIR/healthmonitor/Dockerfile" \
            "APP_BASE_REF=${APP_BASE_REF}" \
            "ASSETS_BASE_REF=${ASSETS_BASE_REF}" \
            "ASSETS_PLATFORM=${ASSETS_PLATFORM}"
        continue
    fi

    if [[ "$target" == "animator" ]]; then
        build_image "$(image_name animator)" "$SCRIPT_DIR/.." "$SCRIPT_DIR/animator/Dockerfile" \
            "APP_BASE_REF=${APP_BASE_REF}" \
            "ASSETS_BASE_REF=${ASSETS_BASE_REF}" \
            "ASSETS_PLATFORM=${ASSETS_PLATFORM}"
        continue
    fi

    if [[ "$target" == "landingpage" ]]; then
        build_image "$(image_name landingpage)" "$SCRIPT_DIR/.." "$SCRIPT_DIR/landingpage/Dockerfile" \
            "ASSETS_BASE_REF=${ASSETS_BASE_REF}" \
            "ASSETS_PLATFORM=${ASSETS_PLATFORM}"
        continue
    fi

    lang="$target"
    dir="$SCRIPT_DIR/languages/$lang"
    if [ ! -d "$dir" ]; then
        echo "  ✗  No directory for language '$lang' at $dir — skipping"
        continue
    fi

    if [ -d "$dir/compile" ]; then
        if uses_compile_base "$lang"; then
            build_image "$(image_name "judge-${lang}"):compile" "$dir/compile" "" \
                "JUDGE_COMPILE_BASE_REF=${JUDGE_COMPILE_BASE_REF}"
        else
            build_image "$(image_name "judge-${lang}"):compile" "$dir/compile"
        fi
    fi

    if [ -d "$dir/run" ]; then
        build_image "$(image_name "judge-${lang}"):run" "$dir/run" "" \
            "ISOLATE_BASE_REF=${ISOLATE_BASE_REF}"
    fi
done

echo "══════════════════════════════════════════════════"
echo "  All requested images built successfully."
echo ""
if [[ "$USE_BUILDX" -eq 1 && "$PUSH" -eq 1 ]]; then
    echo "  Verify manifests:"
    echo "    docker buildx imagetools inspect $(image_name webapp)"
    echo "    docker buildx imagetools inspect $(image_name rating)"
    echo "    docker buildx imagetools inspect $(image_name "judge-<language>"):<compile|run>"
else
    echo "  Verify local images:"
    echo "    docker images | grep ${IMAGE_PREFIX}"
fi
echo "══════════════════════════════════════════════════"
