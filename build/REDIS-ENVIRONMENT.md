# 生产 Redis 环境实测记录（2026-12-16）

来源：在 `muad-agent-runtime-6fc8f9d54d-9jm2q` Pod 内执行只读探针
`scripts/probe_runtime_redis_control.py`（读取 Pod 的 `REDIS_URL`、`REDIS_MODE`、
`REDIS_CLUSTER_SEEDS`，不打印凭据）。

重跑方式：

```bash
kubectl -n muad exec -i muad-agent-runtime-6fc8f9d54d-9jm2q -- \
  python3 - < scripts/probe_runtime_redis_control.py --iterations 20
```

## 集群与节点

| 项目 | 实测值 |
|---|---|
| Redis 版本 | `6.2.20` |
| 模式 | `cluster`，`cluster_state=ok`，16384/16384 槽位覆盖 |
| 拓扑 | **4 masters + 2 replicas**（原 PRD 假设为 3M3R） |
| Masters | `10.114.8.206:6379`、`10.114.8.207:6379`、`10.114.8.208:6379`、`10.114.8.211:6379`，每个 4096 槽 |
| Replicas | `10.114.8.209:6379 -> 206`、`10.114.8.210:6379 -> 207` |
| 无 replica 的 master | **`10.114.8.208:6379`、`10.114.8.211:6379`** |
| ACL | 命令与 key 权限均通过检查（`patterns=*`，含 `+info`）；`CONFIG GET` 可读 |

## 节点配置与资源

每个节点一致：

- `maxmemory = 2791000000`（约 2.6 GiB）
- `maxmemory_policy = volatile-lfu`（**不是 noeviction**）
- `appendonly = no`，`aof_enabled = 0`（只有 RDB）；`rdb_last_status = ok`
- `appendfsync = everysec`（AOF 未开启，该配置当前不生效）
- `min-replicas-to-write = 0`，`min-replicas-max-lag = 10`
- 探针时 `used_memory`：约 3–135 MB / 节点；`evicted_keys=0`、`rejected_connections=0`
- `maxclients` 等配置可读；`CONFIG GET` 无 ACL 阻塞

## 命令面 / Lua / 延迟实测

| 检查项 | 结果 |
|---|---|
| 同 slot multi-key `EVAL` | PASS（值 `12`） |
| 跨 slot `EVAL` | 被客户端拒绝：`EVAL - all keys must map to the same key slot` |
| `SCRIPT LOAD` + `EVALSHA`（100 次，经 RedisCluster 客户端） | PASS，p50 ≈ **0.67 ms**，p99 ≈ **0.89 ms** |
| Lua `redis.call('TIME')` + 写（plain，无 `replicate_commands`） | 4 个 master 全部 PASS（Redis 6.2.20 实际支持） |
| Lua 内 `redis.call('INFO', 'server')` 提取 `run_id` | 4 个 master 全部 PASS |
| 同连接 `WAIT 1`（206、207，有 replica） | 返回 `replicas=1`，约 1.3–2.9 ms |
| 同连接 `WAIT 1`（208、211，无 replica） | 返回 `replicas=0`，等待约 300 ms 超时 |

## 对模型控制面设计的约束

生产 Redis **配置和拓扑都不能修改**，因此：

1. **不能把 per-reserve `WAIT 1` 作为全局要求**：208/211 没有 replica，按
   `{tenant_id}` hash tag 落到这些槽位的租户无法通过；`min-replicas-to-write` 也不能设为 1。
2. **改用 `run_id` + cooldown 守卫**：控制面 `meta` 保存当前处理节点的 `server_run_id`；
   每个 Lua 脚本读取 `INFO server` 的 `run_id`；`meta` 缺失或 `run_id` 变化（master 重启、
   replica 提升、slot 迁移/reshard）时进入 `recovery_until_ms = now + lease_ttl` 冷却，
   期间新 reserve fail-closed，旧 lease 的 renew/settle 被拒绝并停手，冷却后按新代际重建控制态。
3. **`volatile-lfu` 下正确性状态不能带被动 TTL**：`meta`、容量、dispatch、ACTIVE/UNKNOWN
   租约、各索引使用持久 key，通过 Lua 主动清理与维护扫描回收；`SETTLED` tombstone 的 TTL
   可能被提前淘汰，需在设计中明确其幂等边界或改为持久 key + 有界清理。
4. **Redis OOM/READONLY/CLUSTERDOWN/超时统一 fail-closed**：映射为可重试控制错误并告警，
   不回退 PG、不静默放行。
5. **无 replica 的 shard 是可用性边界**：208/211 master 故障无法切主，且可能使集群
   `cluster_state=fail`（取决于 `cluster-require-full-coverage`）；在无法改配置的前提下，
   按控制面不可用 fail-closed 处理，并记录在需求/风险/验收 owner 中。
6. **Redis 6.2 兼容**：`TIME` 在写 Lua 中实测可用；`SCRIPT LOAD` 覆盖 4 个 master；
   ACL 后续若收紧需保留 `+info`（模型控制 Lua 读取 `run_id` 使用）。

## 本地 / CI 版本对齐

已统一为 `redis:6.2.20`：

- 仓库内：
  - `.github/workflows/check.yml` 两个 Redis service
  - `.github/workflows/capacity-nightly.yml`
  - `.github/workflows/release.yml`
  - `scripts/ci/start_redis_cluster.sh`
  - `deploy/k8s/verify-multipod/deps.yaml`
  - `build/INTRANET-K8S-DEPLOY.md`（服务端版本说明）
- 本地 `$HOME/workspace/localdb`：
  - `docker-compose.yaml` 的 `redis` 与 `redis-cluster`
  - `redis-cluster/README.md`

本地验证：standalone `scripts/probe_runtime_redis_control.py` PASS；cluster
`scripts/probe_redis_cluster_commands.py` 11/11 PASS；
`tests/acceptance/redis_cluster/test_cluster_commands.py` 1 passed。
