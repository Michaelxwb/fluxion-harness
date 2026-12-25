# Kubernetes 部署

四个逻辑部署单元（`harness-arch#RULE-arch-001`）：`console-platform` / `agent-runtime` / `agent-worker` / `im-gateway`。
`im-gateway` 可拆成**无状态 web（Gateway）** 与**有状态 connector（Connector）** 两个运行时角色；
Connector 不是第五个业务微服务，只在启用企微时部署（`deploy/k8s/with-connector/`，5 单元）。
Runtime 与 Worker **无状态、可横向扩展**（`docs/01 §4.2`：runtime 2~N、worker 2~N、gateway N、console 1）。

## 目录

| 路径 | 内容 |
|---|---|
| `base/` | 四个 Deployment + Service + ConfigMap(=服务间接线) + RWX PVC（artifacts + workspaces）+ **迁移 Job** |
| `base/secret.example.yaml` | Secret 模板（**不含真实凭据**，键名是契约） |
| `with-connector/` | 启用企微的 **5 单元 overlay**：只多一个 Connector Deployment/Service/PDB（自身 secret、无公开入口）；Gateway 多副本与远程通道开关在 base |
| `with-connector/secret-connector.example.yaml` | Connector 专属 Secret 模板（只有 `REDIS_URL`/`INTERNAL_SERVICE_TOKEN`；**没有** `DATABASE_URL`） |
| `verify-multipod/` | 多 Pod 冒烟用 overlay（runtime/worker 撑到 2 副本）+ 怎么跑 |

## 部署顺序

```bash
# 0) 发布前预检（失败即阻断发布；见「发布前预检」一节）
uv run python scripts/check_agent_capacity_deployment.py

# 1) 命名空间与共享依赖（PG/Redis/NFS 按 docs/01 §4.3 作为外部依赖另行部署）
kubectl apply -f deploy/k8s/base/namespace.yaml

# 2) Secret：键名见 secret.example.yaml —— DATABASE_URL / REDIS_URL / INTERNAL_SERVICE_TOKEN
#    后加的键（EXTERNAL_ASSERTION_PLATFORMS_JSON、CMDINSPECT_LLM_KEY 等）不在这里重建 Secret，
#    一律对已有 Secret 用 patch 追加：见 docs/operations/adjudication-backend-integration.md §6.4.2
kubectl -n muad create secret generic muad-external \
  --from-literal=DATABASE_URL='postgresql+asyncpg://muad:***@postgres:5432/muad' \
  --from-literal=REDIS_URL='redis://redis:6379/0' \
  --from-literal=INTERNAL_SERVICE_TOKEN='<足够随机的值>'

# 3) 配置（服务间地址 + 默认租户）与共享卷
kubectl apply -f deploy/k8s/base/configmap.yaml \
  -f deploy/k8s/base/pvc-artifacts.yaml \
  -f deploy/k8s/base/pvc-workspaces.yaml

# 4) **先迁移再起服务**：维护窗口的备份/排空/单次迁移见下一节；
#    Job 用 console-platform 镜像做载体（见 migrate-job.yaml 的注释）
kubectl -n muad delete job muad-migrate --ignore-not-found
kubectl apply -f deploy/k8s/base/migrate-job.yaml
kubectl -n muad wait --for=condition=complete job/muad-migrate --timeout=300s

# 5) 四个单元
kubectl apply -k deploy/k8s/base        # 或逐个 apply 四个 *.yaml
kubectl -n muad rollout status deploy/muad-console-platform --timeout=180s
```

## 内网 Redis Cluster（UAT/生产）

内网 Redis 只有集群（3 主 3 从，客户端端口 6393/6394），base ConfigMap 的
`REDIS_MODE: standalone` 只适用于 dev/CI/verify-multipod。**部署步骤不变**：照常
`kubectl apply -f deploy/k8s/base/configmap.yaml`，随后补一次 merge patch（非敏感项）：

```bash
kubectl -n muad patch configmap muad-common --type merge -p \
  '{"data":{"REDIS_MODE":"cluster","REDIS_CLUSTER_SEEDS":"10.74.145.45:6393,10.74.145.46:6393,10.74.145.47:6393"}}'
kubectl -n muad get configmap muad-common -o jsonpath='{.data.REDIS_MODE}'   # cluster
```

patch 可重复执行；ConfigMap 更新不会自动重启 Pod，改完需重启 5 个 Deployment：

```bash
kubectl -n muad rollout restart deploy/muad-console-platform deploy/muad-agent-runtime \
  deploy/muad-agent-worker deploy/muad-im-gateway
# 启用 Connector 时再加 deploy/muad-connector
```

服务仍按 `build/INTRANET-K8S-DEPLOY.md` 的 Helm 步骤安装；不要把 base 清单用
`kubectl apply -k` 铺进由 Helm 管理的 namespace（会产生未纳管的 Deployment）。

Secret 的 `REDIS_URL` 用 `redis://:<password>@<seed>:6393/0`（只支持 db 0），上线前跑
`scripts/probe_redis_cluster.py` 与 `scripts/probe_redis_cluster_commands.py`，详见
`build/INTRANET-K8S-DEPLOY.md` §1.2/§1.3。

## 发布前预检（渲染清单 → typed 容量配置，失败阻断发布）

### 企微问答版本切换

- 用新 Console 镜像连接目标租户数据库并挂载共享制品卷，执行
  `python -m muad_console_platform.cli revalidate-skill-contracts --tenant <租户>`。
  命令会记录存量版本的校验结果并列出需重新导入的版本。为可执行 Skill 补齐调用契约后，
  按正常发布流程导入新版本，再运行同一命令确认目录准入。
- 在维护窗口停止产生旧版投递，保留旧 Worker、Gateway 和 Connector 处理余量。
  按租户核对 `task.task_delivery` 中 `status = 'PENDING'`、
  `attempt_count > 0`、未软删的行，逐条确认原路由与原 `delivery_key` 对应的送达结论。
  旧回执已送达的行由旧 Worker 按原键重试并确认成 `SENT`。送达未知的行先人工核实，
  待已尝试的未决投递收口后再切换到带 `target_key` 的版本。
- 外部 MSSWWeb BFF 按 [会话恢复协议 §4.13](../../docs/operations/bff-agent-integration.md#413-post-runsrun_idresume--继续等待输入)
  验证普通问答选项提交和过期卡片处理。Runtime 先于 Gateway 完成滚动更新，使新 Gateway
  的回执重投能读取已经持久化的拒绝结论。

在 `psql` 用 `-v tenant_id=<租户>` 设定核对范围，再查询已尝试过的未决投递。

```sql
SELECT id, delivery_key, delivery_route_id, attempt_count, last_error_code
FROM task.task_delivery
WHERE tenant_id = :'tenant_id' AND NOT is_deleted
  AND status = 'PENDING' AND attempt_count > 0
ORDER BY update_time, id;
```

压测拓扑：**Console 1 Pod（容量口径）、Gateway/Connector N 副本（按 profile 声明）、Runtime/Worker 可多副本**。
清单预检不会自动核对集群中的手动扩容；每轮施压前额外执行实际拓扑检查：

```bash
uv run python scripts/check_agent_capacity_deployment.py --live-namespace muad-cap

# 启用企微（5 单元）：
uv run python scripts/check_agent_capacity_deployment.py \
  --base deploy/k8s/with-connector \
  --profile tests/capacity/profiles/agent-capacity-webchat-connector.example.yml
kubectl apply -k deploy/k8s/with-connector
```

该检查读取实际 Deployment、Pod、HPA：Console 期望/实际/就绪副本不为 1、存在额外或终止中
Pod、未就绪或被 HPA 扩容时非零退出；Gateway/Connector/Runtime/Worker 要求期望=实际=就绪
（扩缩未结束不得开始压测），不再约束 Gateway 单 Pod。

渲染正式清单，把**将要 apply 的那份**与 typed 容量配置逐项对齐（design §3.7 配置契约与
生效边界 / §4.2 发布与迁移）：对不上就不要发布。

```bash
# 默认渲染 deploy/k8s/base、校验 tests/capacity/profiles/agent-capacity-webchat.example.yml；
# 正式测量请换成锁定过的那份 profile（profile hash 记进容量报告）：
uv run python scripts/check_agent_capacity_deployment.py --profile tests/capacity/profiles/<锁定的>.yml
```

| 检查项 | 口径 |
|---|---|
| 渲染 | `kubectl kustomize deploy/k8s/base`（与 `kubectl apply -k` 同一条渲染路径）；没被 kustomization 收集的清单不生效、也不参与判定 |
| 单元集合 | 由 profile 的 `resources.hardware`/`process_counts`/`replica_counts`/`max_replica_counts` 声明：四个核心单元必填，`connector` 可选；渲染集合的 Deployment/Service 必须恰好等于该集合 |
| 资源声明 | 各单元的 requests/limits 必须等于 profile 的 `resources.hardware` |
| 总连接 | PG 总连接 = Σ 进程数 × 最大副本数 × (pool+overflow)（取自真实 engine 工厂），须留维护余量并 ≤ `pg_connection_budget` |
| FD | 每 Pod FD = `process_counts` ×（出站池连接 + PG 上限 + Redis + 入站订阅），须 ≤ `fd_budget` |
| DB 池 | Runtime 和 Worker 使用 `DB_POOL_SIZE`/`DB_MAX_OVERFLOW`，Console 使用 `CONSOLE_DB_POOL_SIZE`/`CONSOLE_DB_MAX_OVERFLOW`。`pool+overflow` 必须 ≥ 该单元的并发闸门，且只在持库单元声明 |
| Connector | 启用时必须渲染 PDB、显式 lease 节拍（TTL ≥ 5s、renew < TTL/2）、且没有任何 Ingress 指向它 |
| 内存缓冲 | 进程级 SSE 总缓冲 ≤ 内存上限的 50%（`sse_total_buffer_bytes` 受进程内存预算约束） |
| 下游扇入 | Gateway 流池上界 ≤ Runtime 上界订阅容量（`runtime_max_sse_subscribers` × 最大副本） |
| 业务出站并发 | Gateway 的 egress 池上界（`EGRESS_HTTP_MAX_CONNECTIONS` × 最大副本）≥ `workload.users` × `active_runs_per_user`：单 Pod 下每个用户建会话/提交消息各占一条连接，池不够会在池里排队到超时变 500 |
| 排空 | `terminationGracePeriodSeconds` ≥ 60 秒；HPA 缩容稳定化窗口覆盖终止宽限 |
| 探针 | readiness 接 `/readyz`、liveness 接 `/healthz`；显式超时 ≥5s、周期 ≥10s、连续失败次数 ≥3，避免突发调度延迟触发重启 |
| 迁移 | `muad-migrate` Job 在渲染集合里，且真的调用 `migrations/db_migrate.py` |

**数据库连接池配置与升级**

每个进程独立建池。Runtime 和 Worker 共用一组配置，默认各 50 条，额外连接为 0。Console 每进程按需建连，最多保留 10 条空闲连接，高峰可额外使用 10 条，同时最多使用 20 条。取连接等待时间分别由 `DB_POOL_TIMEOUT_SEC` 和 `CONSOLE_DB_POOL_TIMEOUT_SEC` 控制，默认均为 5 秒。

示例拓扑按最大副本计算，Console 4×(10+10)、Runtime 8×50、Worker 4×50，业务池含额外连接上限合计 680。示例 profile 的 800 是预检预算。发布前另核对 Worker 降级连接（此拓扑最多 12 条）、滚动更新期间的新旧副本、维护和其他应用占用。

Deployment 的显式 env 优先于 muad-common ConfigMap。先核对已有覆盖，尤其是预检不读取的 Secret。旧版 Console 读取 DB_*，建议先设置 CONSOLE_DB_* 并升级 Console，再调高 DB_POOL_SIZE。更新环境变量后需滚动重启对应服务。回退旧版 Console 前先恢复原 DB_* 值。

**退出码**：`0` 通过；`1` 存在阻断发布的违规（逐项打印单元与预算明细）；`2` 渲染/配置读取
失败（预检无法给出结论，同样阻断）。预检不连库、不读 Secret 值，输出只有预算数字与单元名。

## 发布前预检（Skill 系统依赖基线）

用户 Skill 的 Python/Node 依赖随 runtime/worker 镜像预装，**不在运行中的 Pod 上安装**：

```bash
# 基线文件 / Dockerfile / 构建脚本一致性
uv run python scripts/skill_system_deps.py validate --json

# 构建产出的两个记录必须来自同一基线，且记录 image digest
uv run python scripts/skill_system_deps.py verify-records \
  --runtime /tmp/muad-image-agent-runtime/system-deps-record.json \
  --worker  /tmp/muad-image-agent-worker/system-deps-record.json

# 所有副本的 imageID 必须与记录一致（只读检查，不改 Pod）
kubectl -n muad get pods -l app=muad-agent-runtime \
  -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.containerStatuses[0].imageID}{"\n"}{end}'
kubectl -n muad get pods -l app=muad-agent-worker \
  -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.containerStatuses[0].imageID}{"\n"}{end}'

# 预装依赖在真实 Pod 内可 import/require（只读探针）
kubectl -n muad exec deploy/muad-agent-runtime -- python -c "import tabulate; print(tabulate.__version__)"
kubectl -n muad exec deploy/muad-agent-runtime -- node -e "console.log(require('uuid').version)"
```

新增/升级依赖、image digest/变更记录、回滚步骤见
`docs/operations/system-dependencies.md`。**禁止**用
`kubectl exec ... pip install` / `npm install -g` 在生产 Pod 上补装；重启/换副本会丢失，
且副本间不一致。

## P1 workspace canary（bwrap + 共享 PVC，发布门禁）

全量发布前先让 **1 个 Runtime/Worker 副本**通过 canary（design §4.2 P1 canary）：

```bash
python3 scripts/workspace_canary.py --namespace muad \
  --runtime deployment/muad-agent-runtime \
  --worker deployment/muad-agent-worker \
  --expected-root /mnt/muad-workspaces \
  --output docs/operations/evidence/workspace-canary/$(date +%Y-%m-%d)-canary.json
```

`scripts/workspace_canary.py` 只用标准库，宿主机有 Python 3.9+ 就能直接用，不需要
uv/venv/pip。宿主机没有 Python 时，把脚本拷进 Pod 用 `--probe-only` 在 Pod 内执行
（镜像自带 Python），其余证据用 kubectl 采集：

```bash
NS=muad
RUN_ID=canary-$(date +%Y%m%d%H%M%S)
RUNTIME_POD=$(kubectl -n "$NS" get pod -l app=muad-agent-runtime -o jsonpath='{.items[0].metadata.name}')
WORKER_POD=$(kubectl -n "$NS" get pod -l app=muad-agent-worker -o jsonpath='{.items[0].metadata.name}')

kubectl -n "$NS" cp scripts/workspace_canary.py "$RUNTIME_POD":/tmp/workspace_canary.py
kubectl -n "$NS" cp scripts/workspace_canary.py "$WORKER_POD":/tmp/workspace_canary.py
# 镜像里没有 tar 时 kubectl cp 会失败，改用管道（等价）：
#   kubectl -n "$NS" exec -i "$POD" -- sh -c 'cat > /tmp/workspace_canary.py' < scripts/workspace_canary.py

# 必须先 runtime 后 worker：worker 的探针要读到 runtime 写下的标记
kubectl -n "$NS" exec "$RUNTIME_POD" -- env CANARY_ROLE=runtime CANARY_RUN_ID="$RUN_ID" \
  WORKSPACE_ROOT=/mnt/muad-workspaces python /tmp/workspace_canary.py --probe-only
kubectl -n "$NS" exec "$WORKER_POD" -- env CANARY_ROLE=worker CANARY_RUN_ID="$RUN_ID" \
  WORKSPACE_ROOT=/mnt/muad-workspaces python /tmp/workspace_canary.py --probe-only

# 证据：PVC 状态 / 挂载与 imageID / 节点指纹
kubectl -n "$NS" get pvc muad-workspaces-rwx \
  -o jsonpath='{.status.phase}{" "}{.spec.accessModes}{" "}{.spec.storageClassName}{"\n"}'
for POD in "$RUNTIME_POD" "$WORKER_POD"; do
  kubectl -n "$NS" get pod "$POD" -o go-template='{{.metadata.name}} {{.spec.nodeName}} {{(index .status.containerStatuses 0).imageID}} {{range .spec.containers}}{{range .volumeMounts}}{{if eq .name "workspaces"}}{{.mountPath}}{{end}}{{end}}{{end}}{{"\n"}}'
done
for NODE in $(kubectl -n "$NS" get pod "$RUNTIME_POD" "$WORKER_POD" -o jsonpath='{range .items[*]}{.spec.nodeName}{"\n"}{end}' | sort -u); do
  kubectl get node "$NODE" -o jsonpath='{.metadata.name}{" "}{.status.nodeInfo.kernelVersion}{" "}{.status.nodeInfo.osImage}{" "}{.status.nodeInfo.containerRuntimeVersion}{"\n"}'
done

# 清理共享 PVC 上的临时目录
kubectl -n "$NS" exec "$RUNTIME_POD" -- env CANARY_RUN_ID="$RUN_ID" \
  WORKSPACE_ROOT=/mnt/muad-workspaces python /tmp/workspace_canary.py --cleanup-only
```

两种方式判定相同：两个 Pod 的探针 JSON 里 `bwrap_ok`/`pvc_write_ok`/`bwrap_write_ok`
全为 `true`、worker 的 `cross_pod_ok` 为 `true`，PVC `Bound` + `ReadWriteMany`，imageID
带 `sha256:` digest；`--probe-only` / `--cleanup-only` 通过时退出码 0。Pod 内方式没有
编排模式的证据 JSON，把两段探针输出与上面的 kubectl 结果一并存进
`docs/operations/evidence/workspace-canary/`。

真实边界：`kubectl exec` 进入两个真实 Pod，以运行用户（UID 10001）写共享 PVC；Runtime
写标记后 Worker 读取，验证 `muad-workspaces-rwx` 跨 Pod 共享；两个 Pod 内执行
`bwrap --version` 并把 workspace 子目录 bind 到可写挂载点写入文件（真实执行器映射为
`/workspace`）。证据 JSON 记录
PVC 状态、Pod image/imageID（digest）、节点内核/OS/容器运行时指纹和清理结果。任一项
失败返回非零，阻断全量发布；回滚条件与步骤见本文件「维护窗口」及 design §4.2。

## 维护窗口：备份、排空、单次迁移（§4.2 发布与迁移）

先记录基线、再排空、再迁移，最后才发布四单元；迁移只走 Job（集群里唯一的 schema 变更入口）。

```bash
# 1) 记录生产版本/head，做备份（回退按备份恢复；不能假设回滚旧镜像即可降级 schema）
kubectl -n muad get deploy -o wide > release-$(date +%Y%m%d%H%M).txt
kubectl -n muad exec deploy/muad-console-platform -- sh -c \
  'printf "[alembic]\nscript_location = migrations\nprepend_sys_path = .\nsqlalchemy.url = %s\n" "$DATABASE_URL" > /tmp/alembic.window.ini && python migrations/db_migrate.py -c /tmp/alembic.window.ini current'
pg_dump --format=custom --file=muad-pre-release.dump "$DATABASE_URL"   # 在 PG 主机/备份系统上执行

# 2) 停新受理并排空：把容量设置降到最小（新受理暂停），等 Run/Task/提炼 job 全部到终态；
#    已有 Run 不因降额被回收，readiness 先停新受理/领取、终止宽限 60 秒后有界排空。
#    模型池迁移的排空门禁与迁移清单见 docs/model-pool-control-migration.md。

# 3) 单次迁移到完整 head（先 delete 再 apply：Job 规格不可变）
kubectl -n muad delete job muad-migrate --ignore-not-found
kubectl apply -f deploy/k8s/base/migrate-job.yaml
kubectl -n muad wait --for=condition=complete job/muad-migrate --timeout=300s

# 4) 结构 parity 与受控探针通过后，发布四单元（先跑「发布前预检」）
kubectl apply -k deploy/k8s/base
```

历史快照只读审计：迁移不双写、不做旧快照运行兼容层，历史 Run/快照只读查看，新执行只按新
结构；数据库变更回退需确认新写入数据的保留策略（见 `docs/model-pool-control-migration.md`）。

## 三条容易踩的坑（都是实测踩出来的）

1. **服务间地址必须显式给**：`CONSOLE_PLATFORM_URL` / `AGENT_RUNTIME_URL` / `AGENT_WORKER_URL` /
   `IM_GATEWAY_URL` 都在 `configmap.yaml` 里。缺了应用会回落到 `SharedSettings` 的
   `http://127.0.0.1:8000` 这类本机默认值，而 Pod 里的 `127.0.0.1` 是它自己 ⇒ 表现为
   "服务都 ready 了但什么都跑不动"。
2. **`INTERNAL_SERVICE_TOKEN` 必须给且四个单元一致**：内部端点要求 `X-Internal-Service`，
   缺它时 Console 侧一律拒绝（Gateway 取 Bot 快照、Runtime 取定义/凭据、Worker 取快照都走这条路）。
3. **`DEFAULT_TENANT_ID` 决定 Gateway 取哪个租户的 Bot 快照**：不给就用设置默认值 `default`；
   单租户部署把它设成实际租户，否则 `/readyz` 会显示 `bots_revision` 为空（= 一个 bot 都没拉到）。

## 探针口径

`readinessProbe` 接 `/readyz`（依赖缺失回 503，**不该往这种 Pod 转发流量**），
`livenessProbe` 接 `/healthz`（存活，不因依赖抖动重启 Pod）。四个清单都按这个接，且均显式给出
5s 超时、10s 周期、连续 3 次失败的预算。800 并发实测中，省略超时会沿用 Kubernetes 默认的
1s：一个仍在执行任务的 Runtime 被存活探针重启，同秒网关出现 77 次传输错误。
发布预检同时检查路径和预算，防止只核对探针路径而放过这个回归。

## 多 Pod（横向扩展）验收

见 `verify-multipod/README.md`。要点：Runtime 与 Worker 的"任意 Pod 都能接手"不靠 sticky
session，权威状态全在 PostgreSQL/Redis（`docs/10 §11`），所以撑副本数不需要额外配置；
验收跑的是 `tests/k8s_multipod_smoke.py`（跨 Pod 接续同一会话 + 任务只被执行一次 + 杀 Pod 后接管）。
