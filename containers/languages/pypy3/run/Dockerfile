#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

# noca/judge-pypy3:run

ARG ISOLATE_BASE_REF=noca/isolate-base:latest
FROM ${ISOLATE_BASE_REF} AS isolate

FROM debian:trixie-slim@sha256:d7e12182ce18b85b93007c1dedf31f2d29e01ccf3182cc4017c709b6259bc132 AS pypy

ARG TARGETARCH

RUN apt-get -o Acquire::Retries=3 update \
    && apt-get -o Acquire::Retries=3 install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

# Official PyPy 8.0.1 / Python 3.12.15 binaries and upstream SHA-256 checksums.
RUN case "$TARGETARCH" in \
        amd64) platform=linux64; checksum=aeed27797777296d9c94e53bdfa608804696dbd4ff9f2213003cce064ee46ef8 ;; \
        arm64) platform=aarch64; checksum=4dd9611f782f0974ffd25b521120b4297049daec05a3cec5698dbc6022c74fb9 ;; \
        *) echo "Unsupported PyPy architecture: $TARGETARCH" >&2; exit 1 ;; \
    esac \
    && curl --fail --location --retry 3 "https://downloads.python.org/pypy/pypy3.12-v8.0.1-${platform}.tar.gz" -o /tmp/pypy.tar.gz \
    && echo "$checksum  /tmp/pypy.tar.gz" | sha256sum --check --strict \
    && mkdir -p /usr/local/lib/pypy3 \
    && tar -xzf /tmp/pypy.tar.gz -C /usr/local/lib/pypy3 --strip-components=1 \
    && rm /tmp/pypy.tar.gz \
    && /usr/local/lib/pypy3/bin/pypy3 --version

FROM debian:trixie-slim@sha256:d7e12182ce18b85b93007c1dedf31f2d29e01ccf3182cc4017c709b6259bc132

LABEL org.opencontainers.image.source="https://github.com/dclobato/noca"

COPY --from=pypy /usr/local/lib/pypy3 /usr/local/lib/pypy3

RUN apt-get -o Acquire::Retries=3 update \
    && apt-get -o Acquire::Retries=3 install -y --no-install-recommends libcap2 libseccomp2 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=isolate /usr/local/bin/isolate /usr/local/bin/isolate

RUN mkdir -p /usr/local/etc /var/local/lib/isolate /run/isolate/locks /sandbox \
    && if [ ! -e /lib64 ]; then ln -s /lib /lib64; fi \
    && printf '%s\n' \
        'box_root = /var/local/lib/isolate' \
        'lock_root = /run/isolate/locks' \
        'cg_root = /sys/fs/cgroup' \
        'first_uid = 60000' \
        'first_gid = 60000' \
        'num_boxes = 1000' \
        > /usr/local/etc/isolate \
    && chmod 755 /usr/local/bin/isolate /usr/local/etc/isolate \
    && chmod 1777 /sandbox

WORKDIR /sandbox

CMD ["sleep", "infinity"]
