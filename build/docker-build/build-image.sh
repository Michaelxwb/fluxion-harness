#!/usr/bin/env bash
# Build exactly one service image. Each service is a separate Qianliu task/pipeline.
#
# Usage:
#   ./build/docker-build/build-image.sh console-platform
#   ./build/docker-build/build-image.sh agent-runtime
#
# No tests, lint or unit checks are run here: the intranet pipeline builds/pushes
# the image directly. Input existence checks only fail fast on missing artifacts.
set -euo pipefail

SERVICE="${1:-}"
[[ -n "${SERVICE}" ]] || { echo "usage: $0 <service>" >&2; exit 2; }

REPO_ROOT="$(pwd)"
if [[ ! -f "${REPO_ROOT}/build/docker-build/Dockerfile.${SERVICE}" ]]; then
  REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
fi
cd "${REPO_ROOT}"

IMAGE_NAMESPACE="${IMAGE_NAMESPACE:-}"
IMAGE_PREFIX="${IMAGE_PREFIX:-muad-}"
TAG="${TAG:-}"
PLATFORM="${PLATFORM:-linux/amd64}"
PYTHON_BASE_IMAGE="${PYTHON_BASE_IMAGE:-docker.sangfor.com/mss-base/python:3.12.13}"
NODE_BASE_IMAGE="${NODE_BASE_IMAGE:-docker.sangfor.com/mss-base/python-node:3.12.13-node24}"
PIP_INDEX_URL="${PIP_INDEX_URL:-http://mirrors.sangfor.org/pypi/simple}"
PIP_TRUSTED_HOST="${PIP_TRUSTED_HOST:-mirrors.sangfor.org}"
NPM_REGISTRY="${NPM_REGISTRY:-http://npm.uedc.sangfor.com.cn/}"
# PUSH is optional: with registry credentials present the scripts push by
# default, without credentials they only build. Set PUSH=0 to force a local
# build even when credentials are exported.
if [[ -z "${PUSH:-}" ]]; then
  if [[ -n "${DOCKER_USER:-}" && -n "${DOCKER_PASS:-}" ]]; then
    PUSH=1
  else
    PUSH=0
  fi
fi
FRONTEND_CACHE_DIR="${FRONTEND_CACHE_DIR:-/tmp/muad-console-frontend}"
IMAGE_CACHE_DIR="${IMAGE_CACHE_DIR:-/tmp/muad-image-${SERVICE}}"

log() { printf '[image:%s] %s\n' "${SERVICE}" "$*"; }
die() { printf '[image:%s][ERROR] %s\n' "${SERVICE}" "$*" >&2; exit 1; }

hash_file() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  else
    shasum -a 256 "$1" | awk '{print $1}'
  fi
}

# Content digest shared with scripts/skill_system_deps.py; the image label and
# the dependency record both carry exactly this value.
skill_deps_digest() {
  local directory="$1" manifest
  manifest="$(mktemp)"
  (
    cd "${directory}"
    find . -type f | LC_ALL=C sort | while IFS= read -r file; do
      printf '%s  %s\n' "$(hash_file "${file}")" "${file#./}"
    done
  ) > "${manifest}"
  hash_file "${manifest}"
  rm -f "${manifest}"
}

STARTED_AT="$(date +%s)"
TOTAL_STEPS=6
case "${SERVICE}" in
  # console 额外做前端产物装配；runtime/worker 额外做审核 so 制品拉取。
  console-platform|agent-runtime|agent-worker) TOTAL_STEPS=7 ;;
esac
STEP=0
step() { STEP=$((STEP + 1)); log "[${STEP}/${TOTAL_STEPS}] $*"; }

step "resolve configuration"
[[ -f "build/docker-build/Dockerfile.${SERVICE}" ]] || die "unknown service"

# Branch routing is shared by all five independent pipelines.
if [[ -z "${IMAGE_NAMESPACE}" ]]; then
  if [[ -n "${CI_COMMIT_TAG:-}" ]]; then
    IMAGE_NAMESPACE="docker.sangfor.com/mss-release"
  elif [[ "${CI_COMMIT_BRANCH:-}" =~ ^(feature|bug) ]]; then
    IMAGE_NAMESPACE="docker.sangfor.com/mss-dev"
  elif [[ "${CI_COMMIT_BRANCH:-}" =~ ^(patch|master|release) ]]; then
    IMAGE_NAMESPACE="docker.sangfor.com/mss-release"
  else
    IMAGE_NAMESPACE="docker.sangfor.com/mss-dev"
  fi
fi
IMAGE_NAMESPACE="${IMAGE_NAMESPACE_OVERRIDE:-${IMAGE_NAMESPACE}}"

# shellcheck source=build/lib/image-tag.sh
source "${REPO_ROOT}/build/lib/image-tag.sh"
TAG="$(default_image_tag "${REPO_ROOT}")"

case "${SERVICE}" in
  agent-runtime|agent-worker) base_image="${NODE_BASE_IMAGE}" ;;
  *) base_image="${PYTHON_BASE_IMAGE}" ;;
esac

SKILL_DEPS_SHA256="$(skill_deps_digest "${REPO_ROOT}/build/docker-build/skill-deps")"
[[ -n "${SKILL_DEPS_SHA256}" ]] || die "cannot compute skill dependency baseline digest"

image="${IMAGE_NAMESPACE}/${IMAGE_PREFIX}${SERVICE}:${TAG}"
log "image=${image}"
log "base=${base_image} platform=${PLATFORM} push=${PUSH}"
log "skill-deps=${SKILL_DEPS_SHA256}"
log "dockerfile=build/docker-build/Dockerfile.${SERVICE} context=."

# Console image is assembled from the separately built frontend cache.
if [[ "${SERVICE}" == "console-platform" ]]; then
  step "restore console frontend cache from ${FRONTEND_CACHE_DIR}"
  [[ -f "${FRONTEND_CACHE_DIR}/dist/index.html" ]] || \
    die "frontend cache missing: ${FRONTEND_CACHE_DIR}/dist/index.html"
  rm -rf build/frontend/dist
  mkdir -p build/frontend/dist
  cp -a "${FRONTEND_CACHE_DIR}/dist/." build/frontend/dist/
  log "frontend files=$(find build/frontend/dist -type f | wc -l | tr -d ' ') size=$(du -sh build/frontend/dist | cut -f1)"
fi

registry_host="${IMAGE_NAMESPACE%%/*}"
step "docker login ${registry_host}"
if [[ -n "${DOCKER_USER:-}" && -n "${DOCKER_PASS:-}" ]]; then
  log "username=${DOCKER_USER}"
  printf '%s' "${DOCKER_PASS}" | docker login "${registry_host}" \
    --username "${DOCKER_USER}" --password-stdin
  log "login ok"
elif [[ "${PUSH}" == "1" ]]; then
  die "DOCKER_USER and DOCKER_PASS are required when PUSH=1"
else
  log "no credentials; skip login (build only)"
fi

# The base image lives in the private registry. Pull it explicitly while the
# login is fresh; otherwise `docker build` fails later with a less clear error.
step "ensure base image ${base_image}"
if docker image inspect "${base_image}" >/dev/null 2>&1; then
  log "base image present locally"
else
  log "pulling ${base_image}"
  docker pull "${base_image}" || \
    die "cannot pull base image ${base_image}; check registry login/permissions"
  log "base image pulled"
fi

# ── 审核 so 后端制品：从内网制品库拉取并暂存，供 Dockerfile COPY ──────────────
# 关键约束：任何失败都**不得**中断镜像构建。拉取不到时写 0 字节占位文件，镜像照常
# 产出；运行期 so 后端会因文件缺失/非 ELF 降级为 unavailable（由
# MUAD_ADJUDICATION_ON_UNAVAILABLE 决定 FAIL_CLOSED/REQUIRE_HUMAN/FAIL_OPEN）。
# 坐标与凭据走环境变量：AUTH_TOKEN（千流已注入）+ MUAD_SO_REPOSITORY/MUAD_SO_PACKAGE，
# MUAD_SO_VERSION 可选（空=最新），MUAD_SO_SHA256 可选（额外校验，sfspm 已自带 md5）。
MUAD_SO_REPOSITORY="${MUAD_SO_REPOSITORY:-}"
MUAD_SO_PACKAGE="${MUAD_SO_PACKAGE:-}"
MUAD_SO_VERSION="${MUAD_SO_VERSION:-}"
MUAD_SO_SHA256="${MUAD_SO_SHA256:-}"
SFSPM_URL="${SFSPM_URL:-http://artifacts.sangfor.com}"
SFSPM_INSTALL_URL="${SFSPM_INSTALL_URL:-http://mirrors.sangfor.org/nexus/repository/centos-hosted/ee/sfspm/install-sfspm.sh}"
SO_VENDOR_DIR="${REPO_ROOT}/build/docker-build/so-vendor"
SO_VENDOR_FILE="${SO_VENDOR_DIR}/libmuad_adjudicate.so"

stage_adjudication_so() {
  mkdir -p "${SO_VENDOR_DIR}"
  # 占位：保证 Dockerfile 的 COPY 永远能找到文件，构建不因缺制品失败。
  : > "${SO_VENDOR_FILE}"
  if [[ -z "${AUTH_TOKEN:-}" || -z "${MUAD_SO_REPOSITORY}" || -z "${MUAD_SO_PACKAGE}" ]]; then
    log "adjudication so: skip (set AUTH_TOKEN + MUAD_SO_REPOSITORY + MUAD_SO_PACKAGE); image builds without it"
    return 0
  fi
  if ! command -v sfspm >/dev/null 2>&1; then
    log "adjudication so: installing sfspm"
    curl -fsSL "${SFSPM_INSTALL_URL}" | bash -s >/dev/null 2>&1 || true
    if ! command -v sfspm >/dev/null 2>&1; then
      for d in /usr/local/bin "${HOME:-/root}/.local/bin" "${HOME:-/root}/bin"; do
        if [[ -x "${d}/sfspm" ]]; then export PATH="${d}:${PATH}"; break; fi
      done
    fi
  fi
  if ! command -v sfspm >/dev/null 2>&1; then
    log "adjudication so: sfspm unavailable; image builds without it (runtime degrades)"
    return 0
  fi
  sfspm auth "${AUTH_TOKEN}" --url="${SFSPM_URL}" >/dev/null 2>&1 || true

  local tmp="${SO_VENDOR_FILE}.part" ok=1
  rm -f "${tmp}"
  if [[ -n "${MUAD_SO_VERSION}" ]]; then
    sfspm download "${MUAD_SO_REPOSITORY}" "${MUAD_SO_PACKAGE}" \
      --version="${MUAD_SO_VERSION}" --target_path="${tmp}" || ok=0
  else
    sfspm download "${MUAD_SO_REPOSITORY}" "${MUAD_SO_PACKAGE}" \
      --target_path="${tmp}" || ok=0
  fi
  if [[ "${ok}" != "1" || ! -s "${tmp}" ]]; then
    log "adjudication so: download failed/empty; image builds without it (runtime degrades)"
    rm -f "${tmp}"
    return 0
  fi
  if [[ -n "${MUAD_SO_SHA256}" ]]; then
    local got
    got="$(hash_file "${tmp}")"
    if [[ "${got}" != "${MUAD_SO_SHA256}" ]]; then
      log "adjudication so: sha256 mismatch (want ${MUAD_SO_SHA256} got ${got}); image builds without it"
      rm -f "${tmp}"
      return 0
    fi
  fi
  # 制品形态：内网 sfspm(mss_release/cmdinspect-core) 取到的是 .tar.gz，内含
  #   <pkg>-<version>-linux-amd64/libmuad_adjudicate.so（伴随 .h/BUILD_INFO）。
  # 同时兼容裸 .so；两者都归一为 SO_VENDOR_FILE 处的 ELF。
  local raw="" exdir=""
  if LC_ALL=C head -c4 "${tmp}" 2>/dev/null | grep -qa 'ELF'; then
    raw="${tmp}"
  elif LC_ALL=C head -c2 "${tmp}" 2>/dev/null | od -An -tx1 | grep -qi '1f 8b'; then
    exdir="$(mktemp -d)"
    if ! tar -xzf "${tmp}" -C "${exdir}" --wildcards --strip-components=1 '*/libmuad_adjudicate.so' 2>/dev/null; then
      tar -xzf "${tmp}" -C "${exdir}" 2>/dev/null || true
    fi
    raw="$(find "${exdir}" -type f -name 'libmuad_adjudicate.so' 2>/dev/null | LC_ALL=C sort | head -n1)"
  fi
  if [[ -z "${raw}" || ! -f "${raw}" ]] || ! LC_ALL=C head -c4 "${raw}" 2>/dev/null | grep -qa 'ELF'; then
    log "adjudication so: WARN no usable ELF libmuad_adjudicate.so in artifact; image builds without it (runtime degrades)"
    rm -f "${tmp}"; [[ -n "${exdir}" ]] && rm -rf "${exdir}"
    return 0
  fi
  install -m 0755 "${raw}" "${SO_VENDOR_FILE}"
  rm -f "${tmp}"; [[ -n "${exdir}" ]] && rm -rf "${exdir}"
  log "adjudication so: staged $(wc -c < "${SO_VENDOR_FILE}" | tr -d ' ') bytes (ELF)"
  return 0
}

case "${SERVICE}" in
  agent-runtime|agent-worker) step "stage adjudication so"; stage_adjudication_so ;;
esac

step "docker build ${image}"
docker build \
  --platform "${PLATFORM}" \
  --build-arg "BASE_IMAGE=${base_image}" \
  --build-arg "PIP_INDEX_URL=${PIP_INDEX_URL}" \
  --build-arg "PIP_TRUSTED_HOST=${PIP_TRUSTED_HOST}" \
  --build-arg "NPM_REGISTRY=${NPM_REGISTRY}" \
  --build-arg "SKILL_DEPS_SHA256=${SKILL_DEPS_SHA256}" \
  --label "org.muad.base-image=${base_image}" \
  --label "org.muad.skill-deps.sha256=${SKILL_DEPS_SHA256}" \
  -t "${image}" \
  -f "build/docker-build/Dockerfile.${SERVICE}" \
  .
size="$(docker image inspect --format '{{.Size}}' "${image}" 2>/dev/null || true)"
if [[ -n "${size}" ]]; then
  log "built ${image} ($((size / 1024 / 1024)) MiB)"
else
  log "built ${image}"
fi

step "docker push ${image}"
if [[ "${PUSH}" == "1" ]]; then
  docker push "${image}"
  log "pushed ${image}"
else
  log "PUSH=0; push skipped"
fi

step "write build metadata"
mkdir -p "${IMAGE_CACHE_DIR}"
printf '%s\n' "${image}" > "${IMAGE_CACHE_DIR}/image.txt"
printf '%s\n' "${TAG}" > "${IMAGE_CACHE_DIR}/IMAGE_TAG"
printf '%s\n' "${SKILL_DEPS_SHA256}" > "${IMAGE_CACHE_DIR}/skill-deps.sha256"
IMAGE_ID="$(docker image inspect --format '{{.Id}}' "${image}")"
printf '%s\n' "${IMAGE_ID}" > "${IMAGE_CACHE_DIR}/image_id.txt"
if [[ "${PUSH}" == "1" ]]; then
  REPO_DIGEST="$(docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "${image}" | head -n 1)"
  if [[ -n "${REPO_DIGEST}" ]]; then
    printf '%s\n' "${REPO_DIGEST}" > "${IMAGE_CACHE_DIR}/image_digest.txt"
  fi
fi
log "metadata=${IMAGE_CACHE_DIR} (image.txt, IMAGE_TAG, image_id.txt, skill-deps.sha256)"

log "done in $(( $(date +%s) - STARTED_AT ))s: ${image}"
