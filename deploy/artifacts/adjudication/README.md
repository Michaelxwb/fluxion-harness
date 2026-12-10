# 审核 so 产物目录（短期方案）

本目录放 `cmdinspect-core` 编译出的审核动态库：

```
libmuad_adjudicate.so          # linux/amd64，C ABI 见 docs/operations/adjudication-backend-integration.md §7
libmuad_adjudicate.so.sha256   # 可选：发布时附带的校验和
```

## 约定

- **二进制不入库**：`*.so` 已被 `.gitignore` 忽略；本目录只随工作区/构建机存在。换机器需重新获取产物；CI 可调用下面的 `fetch_artifact.sh` 从发布产物获取（不从 core 源码编译）。
- **架构绑定**：产物是 `linux/amd64`（运行容器架构）；ARM 环境需用 `linux/arm64` 重新编译。
- **glibc 基线**：编译镜像 glibc 必须 ≤ 运行镜像 glibc（运行镜像为 Debian trixie，2.41；bookworm 2.36 编的产物可加载）。

## 生成

在 `cmdinspect-core` 仓库根：

```bash
docker run --rm -v "$PWD":/src -w /src \
  -e PATH=/usr/local/go/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
  golang:1.25 bash -c 'command -v gcc >/dev/null || (apt-get update -qq && apt-get install -y -qq gcc); \
  /usr/local/go/bin/go build -mod=vendor -buildmode=c-shared -o libmuad_adjudicate.so ./cmd/cshared'
cp libmuad_adjudicate.so ~/fluxion-harness/deploy/artifacts/adjudication/
sha256sum libmuad_adjudicate.so > libmuad_adjudicate.so.sha256
```

> 不要用 `bash -l`：golang 镜像的 login shell 会重置 PATH 导致 `go: command not found`。

## 消费方式

- **生产镜像**：`build/docker-build/Dockerfile.agent-runtime` / `Dockerfile.agent-worker` 会 `COPY deploy/artifacts/adjudication/libmuad_adjudicate.so /app/lib/` 并 `chmod 755`。构建前必须保证本文件存在，否则镜像构建失败。
- **docker 开发环境**：把产物放到宿主 `/opt/muad/lib/`（compose.mount.yaml 挂载到容器 `/app/lib/`），配 `MUAD_ADJUDICATION_SO_PATH=/app/lib/libmuad_adjudicate.so`。
- **k8s**：随镜像走；或挂共享卷，但需给 runtime/worker 两个 Deployment 都加卷。

## CI 获取产物（可选辅助，当前未接入流水线）

`cmdinspect-core` 是独立 Go 仓库，不在本仓（无 submodule/vendor），CI 里没有源码可编。
流水线接入时可用 `scripts/adjudication-so/fetch_artifact.sh` 从**发布产物**获取并校验：

| 变量 | 说明 |
|---|---|
| `ADJUDICATION_SO_URL` | 产物下载地址（**CI Secret**；内网千流与 GitHub Actions 各配一份） |
| `ADJUDICATION_SO_FILE` | 已在本机的产物路径（构建机预置/缓存命中，优先于 URL） |
| `ADJUDICATION_SO_SHA256` | 期望哈希；缺省时读取本目录提交的 `libmuad_adjudicate.so.sha256` |

脚本任何一项缺失或哈希不符都会**明确失败**——绝不产出“没有审核库”的镜像。

- **GitHub Actions**（`.github/workflows/release.yml`）：可在 `images` job 的 `agent-runtime` /
  `agent-worker` 构建前调用该脚本；若沿用当前 amd64 产物，需把这两镜像平台收敛为
  `linux/amd64`（见下）。
- **内网千流**（`build/docker-build/build-image.sh`）：可在 `SERVICE` 为 `agent-runtime` /
  `agent-worker` 时调用该脚本。

### 架构说明（arm64 尚未覆盖）

当前产物只有 `linux/amd64`。两个 agent 镜像因此在 CI 中收敛为单架构，避免把 x86 库塞进
arm64 镜像（运行时 `dlopen` 失败、审核静默不可用）。如需 arm64，需在 `cmdinspect-core`
用 `linux/arm64` 再出一份产物，并按平台分别构建该两镜像。

## 升级 / 回滚

- 升级：替换本目录产物 → 重建镜像 → 审计里 `adjudicator_ref = so:<basename>@<sha256前12位>` 会变，可确认生效版本；
- 回滚：换回上一版产物重建镜像（或回退镜像 tag）。

详细背景见 `docs/operations/adjudication-backend-integration.md` §6、§7。
