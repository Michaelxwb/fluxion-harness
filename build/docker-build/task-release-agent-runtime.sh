#!/usr/bin/env bash
# Qianliu release task: build/push one service image, then package/upload its
# Helm chart in the same pipeline node.
#
# Qianliu runs this from the checkout root; do not derive paths from BASH_SOURCE.
# The console pipeline must run task0-console-frontend.sh first and restore
# /tmp/muad-console-frontend/ before this node starts.
set -euo pipefail

# CI must publish: without registry credentials the build would silently skip
# pushing, so fail fast here instead of needing a PUSH flag.
: "${DOCKER_USER:?DOCKER_USER is required (Qianliu Secret)}"
: "${DOCKER_PASS:?DOCKER_PASS is required (Qianliu Secret)}"

AUTH_TOKEN="${AUTH_TOKEN:-${sfspm_token:-}}"
: "${AUTH_TOKEN:?AUTH_TOKEN is required (Qianliu Secret)}"
export AUTH_TOKEN

# 审核 so 制品坐标（sfspm download <REPOSITORY> <PACKAGE>）；版本空=最新。
export MUAD_SO_REPOSITORY="${MUAD_SO_REPOSITORY:-mss_release}"
export MUAD_SO_PACKAGE="${MUAD_SO_PACKAGE:-cmdinspect-core}"
export MUAD_SO_VERSION="${MUAD_SO_VERSION:-}"

log() { printf '[release:agent-runtime] %s\n' "$*"; }

log "[1/2] build and push image"
bash "$(pwd)/build/docker-build/build-image.sh" "agent-runtime"
log "[2/2] package and upload Helm chart"
bash "$(pwd)/build/helm-build/package-service.sh" "agent-runtime"
log "release agent-runtime done"
