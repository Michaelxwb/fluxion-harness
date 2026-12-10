# 审核 so 产物目录（短期方案）

本目录放 `cmdinspect-core` 编译出的审核动态库：

```
libmuad_adjudicate.so          # linux/amd64，C ABI 见 docs/operations/adjudication-backend-integration.md §7
libmuad_adjudicate.so.sha256   # 可选：发布时附带的校验和
```

## 约定

- **二进制不入库**：`*.so` 已被 `.gitignore` 忽略；本目录只随工作区/构建机存在。换机器需重新获取产物，或在 CI 里由 `cmdinspect-core` 编译。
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

## 升级 / 回滚

- 升级：替换本目录产物 → 重建镜像 → 审计里 `adjudicator_ref = so:<basename>@<sha256前12位>` 会变，可确认生效版本；
- 回滚：换回上一版产物重建镜像（或回退镜像 tag）。

详细背景见 `docs/operations/adjudication-backend-integration.md` §6、§7。
