# syntax=docker/dockerfile:1
# Test-only probe image: same base family + same dependency install script as
# build/docker-build/Dockerfile.agent-runtime and Dockerfile.agent-worker.
ARG BASE_IMAGE
FROM ${BASE_IMAGE}

ARG BASE_IMAGE
ARG SKILL_DEPS_SHA256=unknown
ARG PIP_INDEX_URL=https://pypi.org/simple
ARG NPM_REGISTRY=https://registry.npmjs.org/

USER root
COPY build/docker-build/skill-deps /tmp/skill-deps
RUN PIP_INDEX_URL="${PIP_INDEX_URL}" \
      NPM_REGISTRY="${NPM_REGISTRY}" \
      sh /tmp/skill-deps/install.sh /tmp/skill-deps \
 && rm -rf /tmp/skill-deps \
 && chmod -R a+rX /usr/local/lib/node /usr/local/lib/node_modules
# workspace_shell probe imports muad_contracts, which imports croniter; runtime/worker
# images get it from requirements.txt, so the probe image must match that boundary.
RUN python -m pip install --no-cache-dir --disable-pip-version-check \
      --index-url "${PIP_INDEX_URL}" "croniter>=2,<3"
LABEL org.muad.base-image="${BASE_IMAGE}"
LABEL org.muad.skill-deps.sha256="${SKILL_DEPS_SHA256}"

USER 10001:10001
RUN node -e "require.resolve('uuid/package.json')"
