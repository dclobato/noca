#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

# noca/judge-harbour:compile
#
# Short-lived container — one per submission, destroyed after artifact extraction.
#
# Pinned family: debian:trixie-slim + Harbour 3.2.1dev (source build, pinned commit)
#
# Clipper 5.x is served by Harbour, the maintained open-source Clipper-compatible
# compiler. Debian does not package it, and upstream has published no release tag
# since 3.0.0 (2011) — development continues on master — so the builder stage
# compiles a pinned commit. Bump HARBOUR_COMMIT to upgrade, and update the
# `version` string in shared/language_configs.py to match `harbour -build`.
#
# HB_BUILD_CONTRIBS=no skips the contrib libraries (GUI, database and network
# bindings), which a stdin/stdout judge never links and which dominate build time.
# HB_BUILD_DYN=no skips the shared libharbour.so, whose build compiles every core
# source a second time with -fPIC. Submissions link the runtime statically
# (hbmk2 -static), so the shared library would never be used.
#
# hbmk2 translates the .prg into C and calls gcc to build the native binary, so gcc
# and libc6-dev must be present in this image, not just in the builder stage.
#
# The image also carries nocaio, the NOCA standard I/O library the judge links into
# every submission (see nocaio.prg). It is built here so a submission never pays to
# compile it.

ARG JUDGE_COMPILE_BASE_REF=noca/judge-compile-base:latest

FROM debian:trixie-slim@sha256:d7e12182ce18b85b93007c1dedf31f2d29e01ccf3182cc4017c709b6259bc132 AS harbour-builder

ARG HARBOUR_COMMIT=6deac9cf3ad977ae829e5bca543d553b92dd4b6d

# Parallel make jobs for the Harbour build; empty means one per CPU. Lower it for a
# local cross-platform build, where every job runs under QEMU and loads the host
# far more than a native compile.
ARG HARBOUR_MAKE_JOBS=

RUN apt-get -o Acquire::Retries=3 update \
    && apt-get -o Acquire::Retries=3 install -y --no-install-recommends \
        build-essential \
        ca-certificates \
        curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /tmp

RUN curl -fsSL "https://github.com/harbour/core/archive/${HARBOUR_COMMIT}.tar.gz" -o harbour.tar.gz \
    && mkdir harbour-src \
    && tar -xzf harbour.tar.gz -C harbour-src --strip-components=1 \
    && HB_BUILD_CONTRIBS=no HB_BUILD_DYN=no HB_INSTALL_PREFIX=/opt/harbour make -C harbour-src -j"${HARBOUR_MAKE_JOBS:-$(nproc)}" install \
    && rm -rf harbour-src harbour.tar.gz

COPY nocaio.prg /opt/noca-harbour/src/nocaio.prg

RUN /opt/harbour/bin/hbmk2 -hblib -quiet -w3 -es2 \
        -o/opt/noca-harbour/lib/nocaio /opt/noca-harbour/src/nocaio.prg

FROM ${JUDGE_COMPILE_BASE_REF}

LABEL org.opencontainers.image.source="https://github.com/dclobato/noca"

USER root

RUN apt-get -o Acquire::Retries=3 update \
    && apt-get -o Acquire::Retries=3 install -y --no-install-recommends gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*

COPY --from=harbour-builder /opt/harbour /opt/harbour
COPY --from=harbour-builder /opt/noca-harbour /opt/noca-harbour

ENV PATH="/opt/harbour/bin:${PATH}"

USER judge
