# syntax=docker/dockerfile:1
# CI/public fallback for fx-sandbox-test:local: Python 3.12 + Node 24.22.2 + bwrap,
# runnable as UID 10001 with read-only system site-packages (same contract as the
# private internal base image). Used by tests/acceptance/user_skill_sandbox.
FROM node:24.22.2-bookworm-slim AS node_runtime

# Debian bookworm's packaged bubblewrap (0.8.0) is older than the
# MIN_BWRAP_VERSION required by muad_agent_core; build the pinned release against
# musl like build/docker-build/base/Dockerfile.python-node.
FROM alpine:3.20 AS bwrap-build
RUN apk add --no-cache build-base meson ninja linux-headers libcap-dev git
RUN git clone --depth 1 --branch v0.13.1 https://github.com/containers/bubblewrap.git /src
WORKDIR /src
RUN meson setup build -Dselinux=disabled -Dman=disabled -Dtests=false \
 && ninja -C build

FROM python:3.12-slim-bookworm
USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates libcap2 libstdc++6 \
 && rm -rf /var/lib/apt/lists/*
# 与私有基础镜像对齐：pip 的 --no-build-isolation 临时安装需要 setuptools/wheel。
RUN python -m pip install --no-cache-dir --disable-pip-version-check \
      setuptools==84.2.1 wheel==0.48.0
COPY --from=bwrap-build /src/build/bwrap /usr/local/bin/bwrap
COPY --from=bwrap-build /lib/ld-musl-x86_64.so.1 /usr/lib/ld-musl-x86_64.so.1
COPY --from=bwrap-build /usr/lib/libcap.so.2 /usr/lib/libcap.so.2
COPY --from=node_runtime /usr/local/bin/node /usr/local/bin/node
COPY --from=node_runtime /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN chmod 0755 /usr/local/bin/bwrap \
 && ln -sf /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -sf /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && bwrap --version \
 && groupadd --gid 10001 sandbox \
 && useradd --uid 10001 --gid 10001 --no-create-home --shell /bin/sh sandbox
USER 10001:10001
WORKDIR /app
CMD ["sleep", "infinity"]
