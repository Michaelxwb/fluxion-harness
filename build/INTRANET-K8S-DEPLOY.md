# 新版内网 K8s 部署配置

适用分支：`feat/intranet-build`。5 个服务镜像 + 5 个独立 Helm chart。

## 1. 前置资源

### 时间同步前置检查

部署前，确认 PostgreSQL **实际后端主机**及所有运行服务的 K8s 节点使用可靠、彼此一致的时间源（如内网 NTP），并在运行期间持续同步。时区可以不同；应比较换算为 UTC 后的实际时间。建议偏差保持在秒级以内，这不是系统已验证的容错上限。

在各节点及 PG 后端主机上检查时间和同步状态；同步工具以现场配置为准：

```bash
date -u
timedatectl status
```

若数据库入口是代理或虚拟 IP，请数据库管理员确认实际后端并检查其时钟。服务启动后，从 Runtime 实测 PG 与应用的时间差（不输出连接凭据）：

```bash
kubectl -n muad exec -i deployment/muad-agent-runtime -- python - <<'PY'
import asyncio
import os
from datetime import datetime, timezone
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

async def main():
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.connect() as conn:
            db_time = await conn.scalar(text("SELECT clock_timestamp()"))
            app_time = datetime.now(timezone.utc)
            print("数据库 UTC:", db_time.astimezone(timezone.utc))
            print("Runtime UTC:", app_time)
            print("数据库减 Runtime（秒）:", (db_time - app_time).total_seconds())
    finally:
        await engine.dispose()

asyncio.run(main())
PY
```

该命令检查选中的一个 Runtime Pod；多副本部署需对各 Runtime Pod 分别执行（将 `deployment/muad-agent-runtime` 替换为 Pod 名），并检查所有节点。测量包含查询和网络延迟，偏差较大时应由运维排查并校时。若 WebChat 刚发消息就出现 `RUN_DEADLINE_EXCEEDED`，应检查时钟；校时后用新 Run 验证回复和正常终态。

```bash
kubectl create namespace muad --dry-run=client -o yaml | kubectl apply -f -
```

### 1.1 共享 PVC

```yaml
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: muad-artifacts-rwx
  namespace: muad
spec:
  accessModes:
    - ReadWriteMany
  storageClassName: muad-nfs-public-provisoner
  resources:
    requests:
      storage: 100Gi
```

```bash
kubectl apply -f muad-artifacts-rwx.yaml
kubectl -n muad get pvc muad-artifacts-rwx
```

5 个服务都挂载 artifacts：

```text
PV: muad-artifacts-rwx
MountPath: /mnt/muad-artifacts
```

Skill/Shell workspace 使用**独立 PVC**，不与 artifacts 共卷：

```yaml
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: muad-workspaces-rwx
  namespace: muad
spec:
  accessModes:
    - ReadWriteMany
  storageClassName: muad-nfs-public-provisoner
  resources:
    requests:
      storage: 100Gi
```

```bash
kubectl apply -f muad-workspaces-rwx.yaml
kubectl -n muad get pvc muad-workspaces-rwx
```

Console/Runtime/Worker 挂载（Console 只写 `skill-drafts/` 子目录）：

```text
PV: muad-workspaces-rwx
MountPath: /mnt/muad-workspaces
```

```text
WORKSPACE_ROOT=/mnt/muad-workspaces
/mnt/muad-workspaces/{tenant_id}/{user_id}/{agent_id}/
  ├── data/
  └── outputs/{run_id}/
```

Helm 的 runtime/worker 需要加 workspace 参数（console/gateway/connector 不需要）：

```text
--set global.workspaces.existingClaim=muad-workspaces-rwx \
--set global.workspaces.mountPath=/mnt/muad-workspaces
```

部署后验证目录可写（以 Runtime 的 UID 10001 执行）：

```bash
kubectl -n muad exec deploy/muad-agent-runtime -- python -c '
from pathlib import Path
root = Path("/mnt/muad-workspaces")
root.mkdir(parents=True, exist_ok=True)
probe = root / ".write-probe"
probe.write_text("ok")
probe.unlink()
print("workspace writable:", root)
'
```

**workspace canary（P1 发布门禁，先跑 1 个 Runtime/Worker 副本）**

```bash
python3 scripts/workspace_canary.py --namespace muad \
  --runtime deployment/muad-agent-runtime \
  --worker deployment/muad-agent-worker \
  --expected-root /mnt/muad-workspaces \
  --output docs/operations/evidence/workspace-canary/$(date +%Y-%m-%d)-canary.json
```

脚本只用标准库，宿主机有 Python 3.9+ 即可（不需要 uv）。宿主机没有 Python 时，按
`deploy/k8s/README.md`「P1 workspace canary」一节的 Pod 内步骤执行：把脚本拷进
Runtime/Worker Pod，用 `--probe-only` 跑探针、`--cleanup-only` 清理，其余证据用 kubectl 采集。

脚本在真实 Pod 内检查并以 JSON 记录：PVC `Bound` + `ReadWriteMany`、两个 Pod 挂同一
claim 且可写、Runtime 写入后 Worker 能跨 Pod 读到、两个 Pod 内 `bwrap --version` 与
workspace 子目录 bind 写入（真实执行器映射为 `/workspace`）、两个 Pod 的 imageID
（`sha256:` digest）和节点内核/OS/容器运行时
指纹；结束清理 `.canary/<run-id>` 临时目录。任一项失败返回非零，**不得进入全量发布**。
本地/内网证据目录见 `docs/operations/evidence/workspace-canary/`。

容量注意：

- workspace 与 artifacts 分开计费；`muad-artifacts-rwx` 继续只存不可变 Skill 包/附件；
- 按每用户 500 MiB 估算，1000 用户约 500 GiB，100Gi 初始卷按实际用户数扩容；
- 监控两个 PVC 的使用率；workspace 写满不应影响 Skill 包/附件；
- 清理只处理 `WORKSPACE_ROOT`，不触碰 artifact 目录。

### 1.2 Secret

```bash
export INTERNAL_TOKEN="$(openssl rand -hex 32)"
# 内网 Redis 只有 Cluster（3 主 3 从），且只支持 db 0；密码含 @ : / ? # 时先做 URL 编码。
export REDIS_PASSWORD='CHANGE_ME'
export REDIS_SEED='10.74.145.45:6393'

kubectl -n muad create secret generic muad-external \
  --from-literal=DATABASE_URL='postgresql+asyncpg://muad:CHANGE_ME@postgres:5432/muad_db' \
  --from-literal=REDIS_URL="redis://:${REDIS_PASSWORD}@${REDIS_SEED}/0" \
  --from-literal=INTERNAL_SERVICE_TOKEN="$INTERNAL_TOKEN" \
  --dry-run=client -o yaml | kubectl apply -f -

kubectl -n muad create secret generic muad-connector-external \
  --from-literal=REDIS_URL="redis://:${REDIS_PASSWORD}@${REDIS_SEED}/0" \
  --from-literal=INTERNAL_SERVICE_TOKEN="$INTERNAL_TOKEN" \
  --dry-run=client -o yaml | kubectl apply -f -

# 添加MSSW的对接配置
cat > ./eap.json <<'JSON'
{
    "mssw": {
        "display_name": "MSSW 智能客服",
        "issuer": "bce0e2127824dea11cb153bad3ae4512",
        "audience": "9d7cdc4178c342482b0fb26fa75b8f71",
        "public_key": "-----BEGIN RSA PUBLIC KEY-----\nMIIBCgKCAQEAklKq8iJB1t+GHZm6qpU5ncwca49sPBNKqFAwaYsMm2xOCkARnrfs\nTunagxF3Jp+7hgVfwhf22QmZUPNBacBaGQyDN4gFXbFY7YNBhA/zlEvOeHbLmzJ5\njH1Pzx287EAJiaBoUIBSWMTj7fU1EpQqxma6lkvf/KjS4hbqMcbhq5ksk9dWyxMs\nchNnnQXUKM87NspeVUCZFYgD8l7Zv6Huhtpu4BlqplHc91F66kVEKOa5BDszlDXR\n9KNHbmobD/5pQHqbXyiMLF0jj4o/ibToTNxZIApdsU7FzzQn2doK6MlufV0cW+hB\nTTBJSDAg3rpKJ5gRYAEUR2n9Vdim37uVvQIDAQAB\n-----END RSA PUBLIC KEY-----",
        "salt": "dxbwzhls2019qflzwcwwyc510zxgwlzm",
        "identity_keys": [
            "_id"
        ],
        "identity_field_labels": {
            "_id": "专家 ID"
        },
        "channel": "MSSWWEB"
    }
}
JSON

# patch追加到 muad-external 里面
B64=$(base64 -w0 ./eap.json)
kubectl -n muad patch secret muad-external --type merge \
  --patch "{\"data\":{\"EXTERNAL_ASSERTION_PLATFORMS_JSON\":\"${B64}\"}}"
 
# 检查MSSW的对接配置添加成功
kubectl -n muad get secret muad-external \
  -o jsonpath='{.data.EXTERNAL_ASSERTION_PLATFORMS_JSON}' | base64 -d | jq .
```

`DATABASE_URL` 用 `postgresql+asyncpg://`；两个 Secret 的 `INTERNAL_SERVICE_TOKEN` 与
`REDIS_URL` 必须一致（同一集群、同一凭据）。

`REDIS_URL` 在 Cluster 模式下只承载**凭据 + 一个 seed**；`REDIS_MODE=cluster` 与
`REDIS_CLUSTER_SEEDS` 是非敏感配置，放 `muad-common` ConfigMap（见 §1.3），不要写进 Secret。
Cluster 只有 db 0，URL 路径必须是 `/0`。dev/本地单机仍可用 `REDIS_MODE=standalone` +
`REDIS_URL=redis://redis:6379/0`。

外部托管 PostgreSQL / Redis 时的完整变量：

```text
DATABASE_URL=postgresql+asyncpg://<user>:<password>@<pg-host>:5432/<db>
REDIS_MODE=cluster
REDIS_URL=redis://:<password>@<seed1>:6393/0
REDIS_CLUSTER_SEEDS=<seed1>:6393,<seed2>:6393,<seed3>:6393
```

- `REDIS_CLUSTER_SEEDS` 写全部发现 seed（内网为
  `10.74.145.45:6393,10.74.145.46:6393,10.74.145.47:6393`）。
- 客户端按 `CLUSTER SLOTS` 的**通告地址**连接所有 master，不只是 seed：内网 3 个 master
  分别监听 `10.74.145.46:6393`（5461–10922）、`10.74.145.46:6394`（0–5460）、
  `10.74.145.47:6393`（10923–16383）。防火墙必须放行 **6 个通告地址**
  （`10.74.145.45/46/47` × `6393/6394`），否则部分 key 无法路由。
- 服务端版本必须 ≥ 6.2（`XAUTOCLAIM` 下限；内网实测 6.2.20）。
- 上线前跑两条只读探针：
  - `python scripts/probe_redis_cluster.py --url "$REDIS_URL" --nodes <6 个通告地址>`：
    地址可达、`redis_mode=cluster`、版本、槽位全覆盖、`maxmemory`/`maxclients`；
  - `python scripts/probe_redis_cluster_commands.py --url "$REDIS_URL" --seeds "$REDIS_CLUSTER_SEEDS"`：
    同 slot `XREADGROUP`/`XAUTOCLAIM`/双 key `EVAL`、跨节点 `PUBLISH`、`SCAN`、跨 slot 拒绝
    与三族 key 的 hash tag 布局（11 项）。
- 两条探针在能访问集群 6 个通告地址的运维机/跳板机执行；不需要打进应用镜像。

#### 平台 Session 的 Redis ACL（升级前检查）

平台 Skill 获取 MSSP/MSSW 登录态时，Runtime/Worker 使用 Redis Session；保存、续期和
释放锁会执行 `EVAL` Lua 脚本。Redis 应用账号需要有 `EVAL`、脚本实际使用的命令及
Session 键的访问权限。`PING` 成功只说明基本连接可用，不代表这些权限已具备。

升级前由 Redis 管理员检查 `REDIS_URL` 对应的账号及集群各节点 ACL；URL 未指定用户名时
通常使用 `default`，以实际认证身份为准。自建 Redis 可在各节点的 `redis-cli` 中查看和授权：

```redis
ACL WHOAMI
ACL GETUSER <应用用户名>
ACL SETUSER <应用用户名> +eval
```

`ACL WHOAMI` 显示的是当前 CLI 的身份，不一定是应用身份；`ACL GETUSER` 包含密码哈希，
不要复制到工单或聊天中。`ACL SETUSER` 会影响该用户的所有客户端；优先使用专用应用账号，
不要为排障直接授予 `+@all` 或所有键权限。分别确认各节点权限一致，并按 Redis 部署的配置
管理方式持久化（配置了外部 ACL 文件时可使用 `ACL SAVE`）；托管 Redis 按其管理平台操作。

升级后可从实际 Runtime Pod 做一次只读 `EVAL` 检查，不打印 Redis 连接串或密码：

```bash
kubectl -n muad exec <runtime-pod> -- python -c '
import asyncio, os, uuid
from muad_common.redis_client import create_redis_client

async def main():
    seeds = [s.strip() for s in os.getenv("REDIS_CLUSTER_SEEDS", "").split(",") if s.strip()]
    client = create_redis_client(os.environ["REDIS_URL"], mode=os.getenv("REDIS_MODE", "standalone"), seeds=seeds)
    key = "platform_session:{" + uuid.uuid4().hex + "}:diagnostic"
    try:
        print("EVAL:", await asyncio.wait_for(client.execute_command("EVAL", "return 1", 1, key), 10))
    except Exception as exc:
        print("EVAL 失败，异常类型:", type(exc).__name__)
    finally:
        await client.aclose()

asyncio.run(main())
'
```

返回 `1` 表示本次命中的节点允许该测试；随机键只覆盖命中的 slot，不能代替各节点 ACL
检查，也不能证明 Session 实际写入及平台登录成功。还需触发真实平台 Skill，验证客户解析和
业务查询。出现 `PLATFORM_SESSION_STORE_UNAVAILABLE` 时，检查 Redis 配置、连接和 ACL；
`NoPermissionError` 可能是命令或键权限不足，由管理员通过节点 ACL 日志区分。

Runtime 日志可用 `kubectl -n muad logs -f -l app=muad-agent-runtime --since=1m
--all-containers=true --prefix=true --max-log-requests=10` 查看；Skill 子进程的输出可能要
等脚本结束才返回，没有实时输出不等于没有执行。

### 1.3 共享 ConfigMap

`muad-common` 是 5 个服务共用的进程启动配置，不归属任何服务 chart：

```bash
# 部署步骤不变：照常 apply base ConfigMap，再补一次 merge patch 切到内网 Cluster
kubectl apply -f deploy/k8s/base/configmap.yaml
kubectl -n muad patch configmap muad-common --type merge -p \
  '{"data":{"REDIS_MODE":"cluster","REDIS_CLUSTER_SEEDS":"10.74.145.45:6393,10.74.145.46:6393,10.74.145.47:6393"}}'
kubectl -n muad get configmap muad-common -o jsonpath='{.data.REDIS_MODE}'   # cluster
```

`base/configmap.yaml` 默认 `REDIS_MODE: standalone`（dev/CI/verify-multipod 复用该文件），
内网只需把下面两个键改成：

```yaml
REDIS_MODE: cluster
REDIS_CLUSTER_SEEDS: "10.74.145.45:6393,10.74.145.46:6393,10.74.145.47:6393"
```

`REDIS_CLUSTER_SEEDS` 只写非敏感 seed，密码只放 Secret。服务仍按本文后面的
`helm upgrade --install` 步骤安装，不要用 `kubectl apply -k deploy/k8s/base` 把原始清单
铺进 Helm 管理的 namespace。

Skill/Shell workspace 使用独立 PVC；配置在 `muad-common`，Runtime/Worker Helm 参数见 §2.2/§2.3：

```yaml
WORKSPACE_ROOT: /mnt/muad-workspaces
WORKSPACE_QUOTA_MIB: "500"
WORKSPACE_USER_QUOTA_MIB: "500"
WORKSPACE_FILE_LIMIT: "5000"
WORKSPACE_OUTPUT_TTL_DAYS: "30"
WORKSPACE_DATA_TTL_DAYS: "30"
```

已有 ConfigMap 时 `kubectl apply` 会原地更新，但**不会重启 Pod**；`kubectl patch` 可重复
执行。顺序固定为「先 apply（会把值重置为 standalone）→ 再 patch」，然后重启 5 个
Deployment（`muad-common` 是外部资源，Helm 不会因它变化自动滚动）：

```bash
kubectl -n muad rollout restart deploy/muad-console-platform deploy/muad-agent-runtime \
  deploy/muad-agent-worker deploy/muad-im-gateway
# 启用 Connector 时再加 deploy/muad-connector
kubectl -n muad rollout status deploy/muad-im-gateway --timeout=180s
```

### 1.4 镜像拉取 Secret（不需要）

内网集群的节点可以直接匿名拉取 `docker.sangfor.com` 的镜像，5 个服务和 nginx 都**不用**
配置 `global.imagePullSecrets`，也不需要在 `muad` 里建 docker-registry Secret。chart 的
`global.imagePullSecrets` 默认是 `[]`，模板用 `{{- with }}` 包裹，为空时整个
`imagePullSecrets` 字段不渲染。

只有换成需要认证的私有仓库时才需要：

```bash
kubectl -n muad create secret docker-registry regcred \
  --docker-server=docker.sangfor.com \
  --docker-username="$DOCKER_USER" \
  --docker-password="$DOCKER_PASS" \
  --dry-run=client -o yaml | kubectl apply -f -
# 然后在部署参数里加：--set 'global.imagePullSecrets[0].name=regcred'
```

## 2. 五个独立配置

每个服务一份，直接交给发布平台对应的 release。

> **参数块用完整 `image.repository`。** 每个参数块显式写
> `--set image.repository=docker.sangfor.com/mss-release/muad-<service>`，其中已经包含
> 服务名；`image.tag` 由发布平台从 `release-<service>.env` 注入，手工执行时自己补
> `--set image.tag=<tag>`。如果发布平台也注入 `image.repository`，以后注入的值为准。
>
> `global.imageRegistry` / `global.imageTag` / `service.image` / `service.tag` 仍保留为
> chart 默认值，只用于本地 `helm template` 或调试，不作为发布参数。
>
> 实际镜像名以 `build/docker-build/build-image.sh` 生成的
> `docker.sangfor.com/mss-release/muad-<service>` 为准。
>
> 也不要在参数块里写 `$TAG`：平台生成的脚本是 `set -euo pipefail`，未定义的变量会
> 直接退出（`bash: line 22: TAG: unbound variable`），命令一行都不会执行。

> **workspace 使用独立 PVC**：console/runtime/worker 的 chart 已支持
> `global.workspaces.existingClaim` / `global.workspaces.mountPath`（Console 用它写
> `{tenant}/{user}/{agent}/skill-drafts`）；gateway/connector 不挂 workspace，不要给它们加参数。
> workspace 配额/TTL 在 `muad-common` ConfigMap 中配置。

> 如果使用第 9 节的 nginx 统一入口，把 console 和 gateway 的 `service.type` 改成
> `ClusterIP`，并去掉 `service.nodePort` / `service.externalTrafficPolicy`。

### 2.1 muad-console-platform

```bash
--set image.repository=docker.sangfor.com/mss-release/muad-console-platform \
--set global.imagePullPolicy=Always \
--set global.nodeSelector.app=openclaw \
--set global.existingSecret=muad-external \
--set global.connectorSecret=muad-connector-external \
--set global.artifacts.existingClaim=muad-artifacts-rwx \
--set global.artifacts.mountPath=/mnt/muad-artifacts \
--set serviceAccount.create=true \
--set service.port=8000 \
--set autoscaling.minReplicas=2 \
--set autoscaling.maxReplicas=2 \
--set service.type=NodePort \
--set service.nodePort=30090 \
--set service.externalTrafficPolicy=Cluster \
--set service.resources.requests.cpu=500m \
--set service.resources.requests.memory=1Gi \
--set service.resources.limits.cpu=1 \
--set service.resources.limits.memory=2Gi \
--set console.workers=2 \
--set ingress.enabled=false
```

Console 模板在每个 Pod 的独立内存型 `emptyDir` 中汇总进程指标。
保留容器的 `PROMETHEUS_MULTIPROC_DIR` 和对应的可写挂载。不要在 `muad-common` 中设置此变量。
每个 Pod 启动后确认 `/metrics` 中的 `muad_process_up` 包含本 Pod 的所有服务进程，
再按[压测手册](../scripts/capacity/PLAYBOOK.md#agentloop-对照前的副本与进程核验)执行实时预检。

### 2.2 muad-agent-runtime

```bash
--set image.repository=docker.sangfor.com/mss-release/muad-agent-runtime \
--set global.imagePullPolicy=Always \
--set global.nodeSelector.app=openclaw \
--set global.existingSecret=muad-external \
--set global.connectorSecret=muad-connector-external \
--set global.artifacts.existingClaim=muad-artifacts-rwx \
--set global.artifacts.mountPath=/mnt/muad-artifacts \
--set global.workspaces.existingClaim=muad-workspaces-rwx \
--set global.workspaces.mountPath=/mnt/muad-workspaces \
--set serviceAccount.create=true \
--set service.port=8001 \
--set service.executionConcurrency=8 \
--set autoscaling.minReplicas=8 \
--set autoscaling.maxReplicas=8 \
--set service.type=ClusterIP \
--set service.resources.requests.cpu=1 \
--set service.resources.requests.memory=2Gi \
--set service.resources.limits.cpu=2 \
--set service.resources.limits.memory=4Gi
```

### 2.3 muad-agent-worker

```bash
--set image.repository=docker.sangfor.com/mss-release/muad-agent-worker \
--set global.imagePullPolicy=Always \
--set global.nodeSelector.app=openclaw \
--set global.existingSecret=muad-external \
--set global.connectorSecret=muad-connector-external \
--set global.artifacts.existingClaim=muad-artifacts-rwx \
--set global.artifacts.mountPath=/mnt/muad-artifacts \
--set global.workspaces.existingClaim=muad-workspaces-rwx \
--set global.workspaces.mountPath=/mnt/muad-workspaces \
--set serviceAccount.create=true \
--set service.port=8002 \
--set service.executionConcurrency=8 \
--set autoscaling.minReplicas=4 \
--set autoscaling.maxReplicas=4 \
--set service.type=ClusterIP \
--set service.resources.requests.cpu=1 \
--set service.resources.requests.memory=1Gi \
--set service.resources.limits.cpu=2 \
--set service.resources.limits.memory=2Gi
```

### 2.4 muad-im-gateway

```bash
--set image.repository=docker.sangfor.com/mss-release/muad-im-gateway \
--set global.imagePullPolicy=Always \
--set global.nodeSelector.app=openclaw \
--set global.existingSecret=muad-external \
--set global.connectorSecret=muad-connector-external \
--set global.artifacts.existingClaim=muad-artifacts-rwx \
--set global.artifacts.mountPath=/mnt/muad-artifacts \
--set serviceAccount.create=true \
--set service.port=8003 \
--set autoscaling.minReplicas=2 \
--set autoscaling.maxReplicas=2 \
--set service.type=NodePort \
--set service.nodePort=30093 \
--set service.externalTrafficPolicy=Cluster \
--set service.resources.requests.cpu=1 \
--set service.resources.requests.memory=1Gi \
--set service.resources.limits.cpu=2 \
--set service.resources.limits.memory=2Gi
```

### 2.5 muad-im-connector

```bash
--set image.repository=docker.sangfor.com/mss-release/muad-im-connector \
--set global.imagePullPolicy=Always \
--set global.nodeSelector.app=openclaw \
--set global.existingSecret=muad-external \
--set global.connectorSecret=muad-connector-external \
--set global.artifacts.existingClaim=muad-artifacts-rwx \
--set global.artifacts.mountPath=/mnt/muad-artifacts \
--set serviceAccount.create=true \
--set service.port=8004 \
--set autoscaling.minReplicas=2 \
--set autoscaling.maxReplicas=2 \
--set service.type=ClusterIP \
--set service.resources.requests.cpu=250m \
--set service.resources.requests.memory=512Mi \
--set service.resources.limits.cpu=1 \
--set service.resources.limits.memory=1Gi
```

### 2.6 压测结论对齐

默认值按压测生产表设置：

| 服务 | 副本 | request / limit | 内存 |
|---|---:|---|---:|
| console-platform | 2（2 workers） | 500m / 1 | 1Gi / 2Gi |
| agent-runtime | 8 | 1 / 2 | 2Gi / 4Gi |
| agent-worker | 4 | 1 / 2 | 1Gi / 2Gi |
| im-gateway | 2 | 1 / 2 | 1Gi / 2Gi |
| im-connector | 2 | 250m / 1 | 512Mi / 1Gi |

副本控制：

```text
autoscaling.enabled=true  -> HPA 使用 minReplicas/maxReplicas
autoscaling.enabled=false -> Deployment replicas = minReplicas，maxReplicas 不生效
```

平台统一缩到 1 副本：

```bash
--set autoscaling.minReplicas=1 --set autoscaling.maxReplicas=1
```

### 内核参数

`nofile` 不能直接在 Pod spec 设置；当前容器默认 soft 20480 / hard 1048576，已高于
`fd_budget` 16384。需要 `net.core.somaxconn` 等参数时：

```bash
--set 'service.sysctls[0].name=net.core.somaxconn' --set 'service.sysctls[0].value=4096'
```

非 safe sysctl 需要节点/kubelet 允许；`nofile` 需要在节点/容器运行时配置。

### 2.7 `.env` 完整映射

先分清三层配置：

| 层 | 内容 | 存放 | 生效方式 |
|---|---|---|---|
| 进程启动配置 | DB/Redis、服务地址、池大小、租约、SSE/CHAT 硬上限 | ConfigMap `muad-common` + Secret | 重启 Pod 生效 |
| 业务设置 | 口令策略、压缩预算、任务默认、记忆策略、保留天数、语言/时区、IM 节拍、MCP、容量 | PostgreSQL `control.platform_setting` | 页面保存后新请求/新 Run 生效 |
| 部署参数 | 镜像、副本、资源、NodePort、PVC、nodeSelector | Helm values | 发布时生效 |

`muad-common` 由第 1.3 步的 `deploy/k8s/base/configmap.yaml` 创建，不归属任何服务 chart；
5 个服务可以任意顺序安装。

下面这段是**可选的**全量显式覆盖：不写就走代码默认值；只有需要固定某些进程启动参数时才加。
页面「系统设置」里的业务参数**不要**写进 ConfigMap，写了也不会生效。

5 份独立配置已经覆盖 K8s 关键项。下面是把 `.env.example` 里**所有非敏感项**显式放进
`muad-common` ConfigMap 的完整 `data` 块。

需要全量可控时，用下面这段替换 `deploy/k8s/base/configmap.yaml` 的 `data:`；
不需要改的可以删掉，未设置的项使用代码默认值。

```yaml
data:
  DEFAULT_TENANT_ID: "default"
  ENV: "prod"
  LOG_DIR: /app/.data/logs
  LOG_LEVEL: INFO
  API_MESSAGES_FILE: /app/config/api-messages.yaml

  ARTIFACT_ROOT: /mnt/muad-artifacts
  WORKSPACE_ROOT: /mnt/muad-workspaces
  WORKSPACE_QUOTA_MIB: "500"
  WORKSPACE_USER_QUOTA_MIB: "500"
  WORKSPACE_FILE_LIMIT: "5000"
  WORKSPACE_OUTPUT_TTL_DAYS: "30"
  WORKSPACE_DATA_TTL_DAYS: "30"
  SKILL_CACHE_ROOT: /var/cache/muad/skills
  MIGRATIONS_DIR: /app/migrations/versions

  CONSOLE_PLATFORM_URL: http://muad-console-platform:8000
  AGENT_RUNTIME_URL: http://muad-agent-runtime:8001
  AGENT_WORKER_URL: http://muad-agent-worker:8002
  IM_GATEWAY_URL: http://muad-im-gateway:8003

  CHANNEL_PROBE_URL: ""
  WECOM_WS_URL: ""
  WECOM_WS_CA_FILE: ""

  RUN_LEASE_SEC: "60"
  RUN_HEARTBEAT_SEC: "20"
  RUN_REAPER_INTERVAL_SEC: "30"
  RUN_EVENT_HEARTBEAT_SEC: "15"

  TASK_LEASE_SEC: "60"
  TASK_HEARTBEAT_SEC: "20"
  TASK_CANCEL_CHECK_SEC: "2"
  WORKER_POLL_INTERVAL_SEC: "5"
  BATCH_PLATFORM_LIMIT: "16"

  SCHEDULER_POLL_INTERVAL_SEC: "10"
  SCHEDULER_BATCH_SIZE: "100"
  TASK_DEADLINE_SWEEP_INTERVAL_SEC: "30"
  DELIVERY_POLL_INTERVAL_SEC: "5"
  DELIVERY_BATCH_SIZE: "20"

  ASYNC_TOOL_DISPATCH_TIMEOUT_SEC: "5"
  ASYNC_TOOL_DISPATCH_LEASE_SEC: "30"
  ASYNC_TOOL_DISPATCH_POLL_SEC: "1"
  ASYNC_TOOL_DISPATCH_BATCH_SIZE: "32"
  ASYNC_TOOL_DISPATCH_RETRY_BASE_SEC: "1"
  ASYNC_TOOL_DISPATCH_RETRY_CAP_SEC: "30"
  ASYNC_TOOL_DISPATCH_MAX_ATTEMPTS: "20"

  IM_PROGRESS_UPDATES_PER_SECOND: "10"

  GATEWAY_MAX_CONCURRENT_HANDLERS: "8"
  GATEWAY_MAX_PENDING_HANDLERS: "256"
  GATEWAY_MAX_PENDING_PER_ROUTE: "8"
  GATEWAY_MAX_PENDING_COMMANDS: "32"
  GATEWAY_MAX_SSE_SUBSCRIBERS: "1100"
  RUNTIME_MAX_SSE_SUBSCRIBERS: "1100"
  BOT_SNAPSHOT_POLL_SEC: "30"
  # 内网到企微媒体 CDN 的 TLS 1.3 握手被安全设备 RST；媒体下载上限降到 TLS 1.2（空 = 不限制）
  WECOM_MEDIA_MAX_TLS_VERSION: "TLSv1_2"

  GATEWAY_ROUTED_CHANNELS: WECOM
  DELIVERY_STREAM_WAIT_SEC: "2.0"
  WEBHOOK_TIMESTAMP_TOLERANCE_SEC: "300"

  REDIS_MODE: "cluster"
  REDIS_CLUSTER_SEEDS: "10.74.145.45:6393,10.74.145.46:6393,10.74.145.47:6393"
  REDIS_MAX_CONNECTIONS: "50"

  INBOUND_STREAM_SHARDS: "32"
  INBOUND_STREAM_MAXLEN: "5000"
  INBOUND_STREAM_LOST_AFTER_SEC: "60"
  INBOUND_STREAM_RETENTION_SEC: "600"
  OUTBOUND_STREAM_RETENTION_SEC: "3600"

  RUNTIME_ADMISSION_QUEUE_LIMIT: "256"
  MEMORY_CONSOLIDATION_QUEUE_MAX: "10000"

  # 每进程 PostgreSQL 池。Runtime 与 Worker 共用 DB_*，Console 仅使用 CONSOLE_DB_*。
  DB_POOL_SIZE: "50"
  DB_MAX_OVERFLOW: "0"
  DB_POOL_TIMEOUT_SEC: "5"
  CONSOLE_DB_POOL_SIZE: "10"
  CONSOLE_DB_MAX_OVERFLOW: "10"
  CONSOLE_DB_POOL_TIMEOUT_SEC: "5"

  CONTROL_HTTP_MAX_CONNECTIONS: "32"
  CONTROL_HTTP_MAX_KEEPALIVE: "16"
  STREAM_HTTP_MAX_CONNECTIONS: "1100"
  STREAM_HTTP_MAX_KEEPALIVE: "64"
  MODEL_HTTP_MAX_CONNECTIONS: "64"
  MODEL_HTTP_MAX_KEEPALIVE: "32"
  MCP_HTTP_MAX_CONNECTIONS: "16"
  MCP_HTTP_MAX_KEEPALIVE: "8"
  MCP_MAX_INFLIGHT: "8"
  EGRESS_HTTP_MAX_CONNECTIONS: "16"
  EGRESS_HTTP_MAX_KEEPALIVE: "8"
  EGRESS_MAX_INFLIGHT: "8"
  UPLOAD_HTTP_MAX_CONNECTIONS: "8"
  UPLOAD_HTTP_MAX_KEEPALIVE: "4"
  HTTP_CONNECT_TIMEOUT_SEC: "5"
  HTTP_POOL_TIMEOUT_SEC: "2"
  CONTROL_HTTP_READ_TIMEOUT_SEC: "10"
  STREAM_HTTP_READ_TIMEOUT_SEC: "45"
  MODEL_HTTP_READ_TIMEOUT_SEC: "60"
  UPLOAD_HTTP_READ_TIMEOUT_SEC: "60"
  MCP_HTTP_READ_TIMEOUT_SEC: "30"
  EGRESS_HTTP_READ_TIMEOUT_SEC: "30"

  RUN_EVENT_FALLBACK_POLL_SEC: "5"
  MODEL_CALL_LEASE_SEC: "60"
  MODEL_CALL_HEARTBEAT_SEC: "20"
  STREAM_DELTA_FLUSH_INTERVAL_MS: "50"
  STREAM_DELTA_FLUSH_BYTES: "4096"
  SSE_EVENT_MAX_BYTES: "262144"
  SSE_SUBSCRIBER_BUFFER_BYTES: "1048576"
  SSE_TOTAL_BUFFER_BYTES: "67108864"

  CHAT_AUTH_RECHECK_SEC: "15"
  CHAT_EXCHANGE_MAX_BODY_BYTES: "4096"
  CHAT_EXCHANGE_PER_IP_PER_MINUTE: "6000"
  CHAT_MESSAGE_HARD_MAX_BYTES: "1048576"
  CHAT_UPLOAD_HARD_MAX_BYTES: "52428800"

  CHANNEL_DELIVERY_CONCURRENCY: "4"
  CHANNEL_DELIVERY_TIMEOUT_SEC: "5"
  CHANNEL_DELIVERY_LEASE_SEC: "30"
  CHANNEL_DELIVERY_POLL_SEC: "1"
  CHANNEL_DELIVERY_BATCH_SIZE: "32"
  CHANNEL_DELIVERY_RETRY_BASE_SEC: "1"
  CHANNEL_DELIVERY_RETRY_CAP_SEC: "30"
  CHANNEL_DELIVERY_MAX_ATTEMPTS: "20"
```

`DEFAULT_TENANT_ID` 在 `muad-common` 的 `data` 里，默认 `default`。
不接企业微信时，把 `GATEWAY_ROUTED_CHANNELS` 设为空字符串。

### Secret 项（不要放 ConfigMap）

| Key | Secret | 必填 | 说明 |
|---|---|---|---|
| `DATABASE_URL` | `muad-external` | 是 | PostgreSQL DSN，`postgresql+asyncpg://` |
| `REDIS_URL` | `muad-external` | 是 | Redis Cluster 凭据 + 主 seed：`redis://:<pwd>@<seed>:6393/0`（只支持 db 0） |
| `INTERNAL_SERVICE_TOKEN` | `muad-external` | 是 | 内部服务鉴权，随机值 |
| `GATEWAY_WEBHOOK_CHANNELS` | `muad-external` | 否 | 仅启用 webhook 通道时使用，JSON 数组，内含 secret |

Connector 使用独立 Secret：

```text
muad-connector-external
  REDIS_URL                 (必填)
  INTERNAL_SERVICE_TOKEN    (必填，和 muad-external 相同)
```

`REDIS_MODE` / `REDIS_CLUSTER_SEEDS` / `REDIS_MAX_CONNECTIONS` / `INBOUND_STREAM_*` 是
非敏感项，放 `muad-common` ConfigMap；内网必须显式 `REDIS_MODE=cluster`，否则会按
`standalone` 连接并因拓扑不匹配启动失败。

`GATEWAY_WEBHOOK_CHANNELS` 格式：

```json
[{"channel":"wecom","secret":"<回调验签密钥>"}]
```

不接 webhook 通道时不要设置这个 key。

### 不需要配置的项

```text
SECRET_PROVIDER
DEFAULT_LOCALE
```

这两个不是当前 `SharedSettings` 字段，配了也不会生效。

## 3. 安装顺序

新环境的前置资源就绪后（namespace、Secret、`muad-common` ConfigMap、PVC），
5 个服务可并行安装。已有环境升级企微问答版本时，按发布预检说明完成存量 Skill 复验、
Worker 未决投递核对和 Runtime/Gateway 切换。 [企微问答版本切换](../deploy/k8s/README.md#企微问答版本切换)

```text
muad-console-platform
muad-agent-runtime
muad-agent-worker
muad-im-gateway
muad-im-connector
```

## 4. 数据库迁移（部署前手动执行）

数据库必须先存在，迁移脚本不会建库：

```sql
-- 用 postgres 维护库连接后执行一次
CREATE DATABASE muad_db;
```

连接串指向这个库：

```text
postgresql+asyncpg://<user>:<password>@<pg-host>:5432/muad_db
```

每个新版本部署前执行一次。`upgrade head` 是幂等的：没有新迁移时是 no-op，
不确定有没有新迁移时直接跑也安全：

```bash
export DATABASE_URL='postgresql+asyncpg://muad:CHANGE_ME@postgres:5432/muad_db'
export CONSOLE_IMAGE=docker.sangfor.com/mss-release/muad-console-platform:$TAG

docker run --rm -e DATABASE_URL="$DATABASE_URL" "$CONSOLE_IMAGE" \
  sh -c 'printf "[alembic]\nscript_location = migrations\nprepend_sys_path = .\nsqlalchemy.url = %s\n" "$DATABASE_URL" > /tmp/alembic.ini
         python migrations/db_migrate.py -c /tmp/alembic.ini
         python migrations/db_migrate.py -c /tmp/alembic.ini current'
```

迁移失败不要部署新版本。

怎么判断有没有新迁移：

```bash
docker run --rm -e DATABASE_URL="$DATABASE_URL" "$CONSOLE_IMAGE" \
  sh -c 'printf "[alembic]\nscript_location = migrations\nprepend_sys_path = .\nsqlalchemy.url = %s\n" "$DATABASE_URL" > /tmp/alembic.ini
         echo "db:";      python migrations/db_migrate.py -c /tmp/alembic.ini current
         echo "code:";    python migrations/db_migrate.py -c /tmp/alembic.ini heads
         echo "pending:"; python migrations/db_migrate.py -c /tmp/alembic.ini history -r current:head'
```

- `db` 和 `code` 一致：没有待执行迁移
- 不一致：有新迁移，跑 `upgrade head`
- 空库还没有 revision，`history -r current:head` 会报错，直接跑 `upgrade head`

新迁移一般是表结构变更（建表、加列、索引、约束、schema），也可能包含数据回填
（例如 0025 的存量会话迁移），所以准确说是“数据库变更”，不只是“表结构变更”。

只有 `migrations/versions/` 新增文件的版本才需要动库；每次发布前跑一遍 `upgrade head`
只是确认已经到最新。

### 用户记忆 v2（0049）说明

- **新增步骤：无。** 本次没有新的 ConfigMap/Secret 键、端口或服务；四个镜像重建后照常部署。
- **升级已有库**：`upgrade head` 会把所有**非终态**的 `runtime.memory_consolidation_job`
  置为 `FAILED`（`error_code=LEGACY_DRAINED`）。旧快照缺 `task.execution_timeout_sec` 时
  后台提炼会反复失败并拖住整条记忆维护循环，所以迁移主动排空；这是预期行为，不需要额外清理。
- **全新环境**：库内没有在途 job，迁移只有结构变更。
- 记忆策略（注入阈值、TTL、配额、提炼预算等）在「系统设置 → 记忆」有默认值；调整只影响新 Run。
- 发布窗口按常规停止旧版本写入；已冻结的在途 Run 由其原快照继续执行。

## 5. 验证

```bash
kubectl -n muad get pods -o wide
kubectl -n muad get svc,ingress
kubectl -n muad logs deploy/muad-console-platform --tail=100

kubectl -n muad port-forward svc/muad-console-platform 8000:8000
curl -fsS http://127.0.0.1:8000/healthz
curl -fsS http://127.0.0.1:8000/readyz
```

Redis 拓扑自检（Gateway 的 `/readyz` detail 会带 `redis_mode`）：

```bash
kubectl -n muad port-forward svc/muad-im-gateway 8003:8003
curl -fsS http://127.0.0.1:8003/readyz   # data.redis_mode 应为 "cluster"
```

进程级配置真的进了 Pod（ConfigMap 改完不重启不会生效）：

```bash
kubectl -n muad exec deploy/muad-im-connector -- printenv WECOM_MEDIA_MAX_TLS_VERSION   # TLSv1_2
```

端口：

```text
console-platform 8000
agent-runtime    8001
agent-worker     8002
im-gateway       8003
im-connector     8004
```

## 6. 老参数替换

| 老参数 | 新参数 |
|---|---|
| `nodeSelector.app` | `global.nodeSelector.app` |
| `workerNodeSelector.app` | agent-worker 的 `service.nodeSelector.app` |
| `image.pullPolicy` | `global.imagePullPolicy` |
| `imagePullSecrets[0].name` | `global.imagePullSecrets[0].name` |
| `serviceAccount.create` | `serviceAccount.create` |
| 副本数 | `autoscaling.minReplicas` / `autoscaling.maxReplicas` |
| `resources.*` | `service.resources.*` |
| `service.type/nodePort/externalTrafficPolicy` | `service.type/nodePort/externalTrafficPolicy` |
| `publicSkills.pvcName` | `global.artifacts.existingClaim` |

`autoscaling.enabled` 默认：runtime/worker 为 true，console/gateway/connector 为 false。
平台只传 `minReplicas` / `maxReplicas` 即可；非 HPA 服务的 `maxReplicas` 不生效。

镜像参数统一用 `image.repository`（完整仓库，含服务名）+ `image.tag`；`global.imageRegistry` / `service.image` 只是 chart 默认值，不再作为发布参数。

删除这些老参数：

```text
data.storageClassName
configFile.enabled
image.openclawtag
```

## 7. NodePort 注意

新项目的聊天/SSE 在 gateway：

```text
/api/v1/webchat      -> im-gateway:8003
/api/v1/webchat/runs -> im-gateway:8003
```

NodePort 模式需要 console 30090 + gateway 30093，入口侧按路径分流。
不想维护两个 NodePort、也不想上 Ingress 时，用第 9 节的 nginx 统一入口：console 和 gateway
都设 `service.type=ClusterIP`，只暴露 nginx 的 30090。

## 8. 固定 console 到 openclaw 节点

线上 5 台 worker 都有 `app=openclaw` 标签时：

```bash
kubectl get nodes -l app=openclaw
```

### 只让 console 跑在这 5 台节点池

```bash
--set service.nodeSelector.app=openclaw
```

这是 5 台节点池，调度器会从这 5 台里选一台，不是固定某一台。

### 固定到其中一台

给目标节点加唯一标签：

```bash
kubectl label node <node-name> muad-console=true
```

console release 设置：

```bash
--set service.nodeSelector.muad-console=true
```

如果要同时限制在 openclaw 节点池：

```bash
--set service.nodeSelector.app=openclaw \
--set service.nodeSelector.muad-console=true
```

### 只让 console / worker 在 openclaw 节点

从其它 3 个 release 去掉 `global.nodeSelector.app=openclaw`，只给 console 和 agent-worker 加：

```bash
--set service.nodeSelector.app=openclaw
```

`service.nodeSelector` 会覆盖 `global.nodeSelector`；两者不要同时配成不同节点池。

### 注意

- console 已按 2 副本部署，但如果两个副本都被 `nodeSelector` 固定到同一个节点，节点故障仍然全部不可用。
- 2 副本必须配 `service.affinity` 的 podAntiAffinity 分散到不同节点，否则 HA 只是纸面上的。
- runtime/worker 的多副本不需要逐个固定节点，交给调度器按资源分布即可。


## 9. 统一入口 nginx（单 NodePort）

用一个 nginx 镜像把 console 页面和 gateway 聊天/SSE 收到同一个 NodePort：

```text
http://<master-ip>:30090/
```

### 9.1 构建镜像

```bash
BASE_IMAGE=docker.sangfor.com/mss-base/platos-kylin:1.3.2 \
IMAGE_REPOSITORY=docker.sangfor.com/mss-release/muad-nginx \
  ./build/nginx-build/build.sh
```

千流：单独一条 `nginx-entry` 流水线，命令
`bash ./build/docker-build/task-image-nginx-entry.sh`，变量同上。

默认从 PlatOS/Kylin RPM 安装 nginx。RPM 装不上时用 copy 模式：

```bash
NGINX_BUILD_MODE=copy \
NGINX_SOURCE_IMAGE=<和底座 glibc 兼容的 nginx 镜像> \
BASE_IMAGE=docker.sangfor.com/mss-base/platos-kylin:1.3.2 \
IMAGE_REPOSITORY=docker.sangfor.com/mss-release/muad-nginx \
  ./build/nginx-build/build.sh
```

`nginx:1.24-bullseye` 是 glibc 2.31；底座是 glibc 2.28 时不要直接用它。
优先用 RPM 模式，或把 `NGINX_SOURCE_IMAGE` 指向你们现有 `portal-nginx` 用的镜像。

### 9.2 调整 console / gateway

```text
console-platform: service.type=ClusterIP，去掉 service.nodePort=30090
im-gateway:       service.type=ClusterIP，去掉 service.nodePort=30093
```

`ingress.enabled` 保持 `false`。

### 9.3 nginx 的 --set 参数

```text
chart:   muad-nginx
release: muad-nginx
```

和 2.x 的服务一样，把下面整块交给发布平台的 nginx release：

```bash
--set image.repository=docker.sangfor.com/mss-release/muad-nginx \
--set global.imagePullPolicy=Always \
--set service.port=8080 \
--set service.type=NodePort \
--set service.nodePort=30090 \
--set service.externalTrafficPolicy=Cluster \
--set autoscaling.minReplicas=2 \
--set autoscaling.maxReplicas=2 \
--set service.resources.requests.cpu=100m \
--set service.resources.requests.memory=128Mi \
--set service.resources.limits.cpu=500m \
--set service.resources.limits.memory=512Mi
```

参数说明：

| 参数 | 默认 | 说明 |
|---|---|---|
| `image.repository` | `''` | 完整仓库，含服务名；发布平台自动注入 |
| `image.tag` | `''` | 发布平台自动注入；手工执行时填 |
| `global.imagePullPolicy` | `IfNotPresent` | 生产建议 `Always` |
| `global.imagePullSecrets` | `[]` | 内网匿名拉取，不用配；私有仓库才填 Secret 名（如 `regcred`） |
| `service.port` | `8080` | 容器和 Service 端口，镜像固定 8080 |
| `service.type` | `NodePort` | 统一入口用 `NodePort`；走 Ingress 改 `ClusterIP` |
| `service.nodePort` | `30090` | 对外端口 |
| `service.externalTrafficPolicy` | `''` | 只对 `NodePort` / `LoadBalancer` 生效 |
| `autoscaling.minReplicas` | `2` | 副本数（没有 HPA 时即实际副本数） |
| `autoscaling.maxReplicas` | `2` | 与 5 个服务保持同一组参数 |
| `service.resources.*` | 100m/128Mi、500m/512Mi | requests / limits |
| `probes.path` | `/healthz` | 就绪/存活探针路径 |
| `global.nodeSelector` | `{}` | 不限制节点；要固定时加 `--set global.nodeSelector.app=openclaw` |

镜像统一由 `image.repository`（完整仓库，含服务名）+ `image.tag` 指定；发布平台自动注入，
参数块里不用写镜像仓库、服务名或 tag。`global.imageRegistry` / `global.imageTag` /
`service.image` / `service.tag` 只作为 chart 默认值，供本地 `helm template` 使用。

命令行安装时，把上面整块 `--set` 接在下面这条命令后面：

```text
helm upgrade --install muad-nginx mss-release-helm/muad-nginx --namespace muad
```

nginx 会使用同 namespace 的 Service DNS：

```text
muad-console-platform:8000
muad-im-gateway:8003
```

不用 Helm 时，仍可直接 apply 静态 YAML：

```bash
TAG=<流水线产出的 tag>
sed "s#muad-nginx:1.0.0#muad-nginx:${TAG}#" build/nginx-entry.yaml \
  | kubectl apply -f -
```

### 9.4 路由

```text
/                       -> console
/api                    -> console
/chat, /assets          -> console
/api/v1/webchat/auth    -> console
/api/v1/webchat/*       -> gateway
/api/v1/webchat/runs/*  -> gateway（SSE，不缓冲）
/healthz                -> 200
```

### 9.5 验证

```bash
kubectl -n muad get pods -l app=muad-nginx
kubectl -n muad get svc muad-nginx

curl -I http://<master-ip>:30090/
curl -i http://<master-ip>:30090/api/v1/webchat/auth
curl -N http://<master-ip>:30090/api/v1/webchat/runs
```

- `/` 返回 200：页面入口通
- `/api/v1/webchat/auth` 返回 401/403：已经到 console
- `/api/v1/webchat/runs` 返回 401/403：已经到 gateway
- 返回 404：nginx 没有把路径分到 gateway

### 9.6 说明

- `portal-nginx` 是普通反向代理，不是 Ingress Controller；本方案不修改 `mss-pro/portal-nginx`。
- nginx 镜像运行 UID 10001，pid/temp 都在 `/tmp/nginx`。
- 这个改动不需要重建 5 个服务镜像，也不需要重建基础镜像。
- 详细构建说明见 `build/nginx-build/README.md`。
