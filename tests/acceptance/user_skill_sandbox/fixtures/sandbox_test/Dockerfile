# syntax=docker/dockerfile:1
# CI/public fallback for fx-sandbox-test:local: Python 3.12 + Node 24 + bwrap,
# runnable as UID 10001 with read-only system site-packages (same contract as the
# private internal base image). Used by tests/acceptance/user_skill_sandbox.
FROM node:24-bookworm AS node_runtime

# Debian bookworm's packaged bubblewrap (0.8.0) is older than the
# MIN_BWRAP_VERSION required by muad_agent_core; build the pinned release.
FROM python:3.12-bookworm AS bwrap-build
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      build-essential ca-certificates git libcap-dev meson ninja-build pkg-config \
 && rm -rf /var/lib/apt/lists/*
RUN git clone --depth 1 --branch v0.13.1 https://github.com/containers/bubblewrap.git /src
WORKDIR /src
RUN meson setup build -Dselinux=disabled -Dman=disabled -Dtests=false \
 && ninja -C build

FROM python:3.12-bookworm
USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates libcap2 \
 && rm -rf /var/lib/apt/lists/*
COPY --from=bwrap-build /src/build/bwrap /usr/local/bin/bwrap
RUN chmod 0755 /usr/local/bin/bwrap && bwrap --version
COPY --from=node_runtime /usr/local/bin/node /usr/local/bin/node
COPY --from=node_runtime /usr/local/bin/npm /usr/local/bin/npm
COPY --from=node_runtime /usr/local/bin/npx /usr/local/bin/npx
COPY --from=node_runtime /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -sf /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -sf /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && groupadd --gid 10001 sandbox \
 && useradd --uid 10001 --gid 10001 --no-create-home --shell /bin/sh sandbox
USER 10001:10001
WORKDIR /app
CMD ["sleep", "infinity"]
