#!/usr/bin/env bash
# 获取审核 so 产物到 deploy/artifacts/adjudication/ 并做 sha256 校验。
#
# 背景：`cmdinspect-core` 是独立 Go 仓库，不在本仓；`*.so` 不入库（只提交 `.sha256`）。
# 因此 CI 必须从外部获取“发布产物”，而不是在镜像里编译 core（保持解耦）。
#
# 输入（二选一，优先 FILE）：
#   ADJUDICATION_SO_FILE   已在本机的产物路径（构建机预置/缓存命中）
#   ADJUDICATION_SO_URL    产物下载地址（CI Secret；如制品库直链）
# 期望哈希（二选一，优先显式值）：
#   ADJUDICATION_SO_SHA256 显式 sha256
#   <DEST>.sha256          仓库内提交的校验和（默认来源）
# 输出：
#   ADJUDICATION_SO_DEST   （默认 deploy/artifacts/adjudication/libmuad_adjudicate.so）
#
# 任一缺失/不匹配都明确失败：宁可构建失败，也不产出一个“没有审核库”的镜像。
set -euo pipefail

DEST="${ADJUDICATION_SO_DEST:-deploy/artifacts/adjudication/libmuad_adjudicate.so}"
SUM_FILE="${DEST}.sha256"

expected="${ADJUDICATION_SO_SHA256:-}"
if [[ -z "${expected}" && -f "${SUM_FILE}" ]]; then
  expected="$(awk '{print $1}' "${SUM_FILE}")"
fi
[[ -n "${expected}" ]] || {
  echo "[adjudication-so][ERROR] missing expected sha256: set ADJUDICATION_SO_SHA256 or commit ${SUM_FILE}" >&2
  exit 1
}

tmp="$(mktemp)"
trap 'rm -f "${tmp}"' EXIT

if [[ -n "${ADJUDICATION_SO_FILE:-}" ]]; then
  [[ -f "${ADJUDICATION_SO_FILE}" ]] || {
    echo "[adjudication-so][ERROR] ADJUDICATION_SO_FILE not found: ${ADJUDICATION_SO_FILE}" >&2
    exit 1
  }
  cp "${ADJUDICATION_SO_FILE}" "${tmp}"
elif [[ -n "${ADJUDICATION_SO_URL:-}" ]]; then
  command -v curl >/dev/null 2>&1 || {
    echo "[adjudication-so][ERROR] curl not available for ADJUDICATION_SO_URL" >&2
    exit 1
  }
  curl -fsSL --retry 3 --retry-delay 2 "${ADJUDICATION_SO_URL}" -o "${tmp}" || {
    echo "[adjudication-so][ERROR] download failed: ADJUDICATION_SO_URL" >&2
    exit 1
  }
else
  echo "[adjudication-so][ERROR] no artifact source: set ADJUDICATION_SO_URL (CI secret) or ADJUDICATION_SO_FILE" >&2
  echo "[adjudication-so][ERROR] refusing to build an image without the adjudication library" >&2
  exit 1
fi

if command -v sha256sum >/dev/null 2>&1; then
  actual="$(sha256sum "${tmp}" | awk '{print $1}')"
else
  actual="$(shasum -a 256 "${tmp}" | awk '{print $1}')"
fi
if [[ "${actual}" != "${expected}" ]]; then
  echo "[adjudication-so][ERROR] sha256 mismatch: expected=${expected} actual=${actual}" >&2
  exit 1
fi

mkdir -p "$(dirname "${DEST}")"
install -m 755 "${tmp}" "${DEST}"
echo "[adjudication-so] OK ${DEST} sha256=${actual}"
