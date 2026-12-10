#!/usr/bin/env bash
# 在装有 docker 的构建机上编译参考 so（无需宿主机装 gcc）。
# 产物落在本目录：libmuad_adjudicate.so（linux/amd64）。
#
#   ./build.sh            # 用 gcc 镜像编译
#   PLATFORM=linux/arm64 ./build.sh
#
# 注意：目标运行容器的架构必须与产物一致（x86_64 就编 amd64）。
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLATFORM="${PLATFORM:-linux/amd64}"

docker run --rm --platform "${PLATFORM}" \
  -v "${HERE}:/src" -w /src \
  gcc:13 \
  sh -c 'make clean && make CC=gcc && ls -l libmuad_adjudicate.so && file libmuad_adjudicate.so'
