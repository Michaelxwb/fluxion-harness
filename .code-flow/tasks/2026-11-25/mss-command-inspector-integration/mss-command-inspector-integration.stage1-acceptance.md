# 阶段 1 验收：任务通道命令审核（无人值守全拒）

> 适用提交：`feat(adjudication): 任务通道接入命令审核并按无人值守全拒`（8dc97458）
> 验收环境：远端 dev docker（主机 `webserver` / `10.67.251.56:11300`）
> 编写日期：2026-12-10
> **部署状态（2026-12-10 20:02 已部署）**：代码已同步到 `/opt/muad`，DB 已迁移到 `0068`，
> `/opt/muad/.env` 已设 `MUAD_ADJUDICATION_TASKS_ENABLED=1`，`agent-runtime`/`agent-worker` 已重建。
> 注意：合并 main 后 runtime 新增依赖 `muad_agent_tools`，旧镜像未包含。已在 `compose.mount.yaml`
> 的 `PYTHONPATH` 补 `/app/packages/agent-tools/src`（bind mount 代码直接可见），无需重建镜像即可 import；
> 同时把 `STATIC_DIR` 改为可由 `.env` 覆盖，指向 `apps/console-platform/frontend/dist`——否则 rsync
> `--delete` 会清空镜像默认的 `/app/build/frontend/dist`，导致页面 404（`COMMON_NOT_FOUND`）。

## 1. 验收目标

开启任务通道审核开关后，worker 任务执行中的**执行类命令**（`effect=EXTERNAL` 且非 READ_ONLY）必须经过审核，并按"无人值守"收敛：

- `block` → 拒绝执行（`COMMAND_BLOCKED`）；
- `review` → 拒绝执行，不挂起、不等人（`COMMAND_BLOCKED`）；
- `unavailable` → 按 `on_unavailable` 收敛（远端当前 `REQUIRE_HUMAN`，在无人值守下仍收敛为拒绝）；
- 只写 worker 结构化日志，**不落任务审计、不进 PendingPanel、不记录命令正文**；
- 开关关闭时，行为与接入前完全一致（仅冻结白名单）。

### 覆盖边界（务必先读）

| 执行路径 | 是否经过本次审核 | 说明 |
|---|---|---|
| `TaskType.AGENTIC`（定时 `AGENT_TURN`；AGENTIC 即时任务） | ✅ 覆盖 | 走 worker agent 循环 → `AgenticToolRegistry.policy` |
| `TaskType.SKILL` / `BATCH`（直接执行 Skill 脚本） | ❌ 不覆盖 | 不经 agent 循环与工具策略，命令直接执行 |
| 聊天内同步命令（webchat 直接对话执行） | ❌ 不是本通道 | 走 runtime Run 通道，已有审核；`review` 会挂起文本确认等人 |

因此**阶段 1 的主验收场景是定时 `AGENT_TURN` 任务**。在 webchat 里"让 agent 后台执行 Skill"创建的是 SKILL 子任务，不能用来验收本阶段。

## 2. 远端环境现状（2026-12-10 实测）

- 容器运行中：`muad-worker` / `muad-runtime` / `muad-console` / `muad-gateway` / `muad-nginx` / `biz-mcp`。
- `/opt/muad` 是 rsync 快照（不是 git 仓库）。**当前代码不含本阶段改动**：
  - `TASKS_FLAG=0`、`BUILD_TASK=0`（`apps/agent-worker/.../agentic/tools.py` 中无相关符号）；
  - `MIG0068=no`（无 `migrations/versions/0068_run_unattended.py`）；
  - `muad_contracts/runtime.py` 无 `unattended`。
- `/opt/muad/.env` 已配置 so 审核：`MUAD_ADJUDICATION_BACKEND=so`、`MODE=ENFORCE`、`ON_UNAVAILABLE=REQUIRE_HUMAN`、`ENABLED`、`SO_PATH`；**无** `MUAD_ADJUDICATION_TASKS_ENABLED`。
- `muad-worker` 启动命令为 `uvicorn ... --reload --reload-dir /app/packages --reload-dir /app/apps/agent-worker`：改 `.py` 会热重载，但 `.env` 是启动期读取，**改环境变量必须 recreate**。

## 3. 前置：同步代码并重启

### 3.1 同步仓库到远端

在本地仓库根执行（Windows Git Bash）：

```bash
# 推送到远端暂存目录（默认 $HOME/fluxion-harness）
python devops/remote.py push . '$HOME/fluxion-harness'
```

在远端把暂存目录同步进 bind mount 的 `/opt/muad`，**保留远端 .env**：

```bash
rsync -a --delete --exclude .env --exclude .git \
  "$HOME/fluxion-harness/" /opt/muad/
```

同步后校验（应分别输出大于 0 和非 no）：

```bash
W=/opt/muad/apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py
grep -c MUAD_ADJUDICATION_TASKS_ENABLED "$W"
grep -c _build_task_adjudication "$W"
test -f /opt/muad/migrations/versions/0068_run_unattended.py && echo yes
```

### 3.2 打开任务通道开关

在远端 `/opt/muad/.env` 追加：

```bash
MUAD_ADJUDICATION_TASKS_ENABLED=1
```

（若想先做"零后端接线验证"，见场景 A，先不要设 `MUAD_ADJUDICATION_BACKEND` 或把它临时改成 `mcp`。）

### 3.3 重建 runtime 与 worker

迁移 0067 由 runtime 启动时应用；环境变量需 recreate 才生效：

```bash
cd /opt/muad && docker compose \
  -f /opt/muad/devops/docker/compose.dev.yaml \
  -f /opt/muad/devops/docker/compose.mount.yaml \
  -f /root/adj.override.yml \
  --env-file /opt/muad/.env \
  up -d --force-recreate agent-runtime agent-worker
```

> `/root/adj.override.yml` 若不存在则去掉该 `-f`；它是内网 LLM 域名 `extra_hosts` 的临时配置，so 后端需要。

校验：

```bash
docker logs --tail 100 muad-runtime 2>&1 | grep -i "migration\|0067" || true
docker logs --tail 100 muad-worker  2>&1 | grep -i "task adjudication" || true
```

worker 启动日志里出现 `task adjudication enabled backend=... ref=... mode=... on_unavailable=...` 即表示开关已生效。

## 4. 验收场景

### 场景 A：接线验证（零后端，最确定）

目的：只证明"任务通道审核已接上"，不依赖任何审核后端。

1. `/opt/muad/.env` 中把 `MUAD_ADJUDICATION_BACKEND` 临时设为 `mcp`（任务侧未接线），保留 `MUAD_ADJUDICATION_TASKS_ENABLED=1`；
2. 按 3.3 recreate worker；
3. 建一个 `AGENT_TURN` 定时任务（见场景 C 的创建步骤），让它执行任意一条普通命令（如 `echo hi`）；
4. 预期：命令被拒（`task:unavailable` → fail-closed），worker 日志出现 `task command adjudication denied tool=execute code=...`。

> 此场景下**所有** EXTERNAL 命令都会被拒，包括无害命令。

### 场景 B：真实审核分流（推荐 builtin）

目的：证明审核后端确实在判定，普通命令放行、危险命令拒绝。

1. `/opt/muad/.env` 临时设 `MUAD_ADJUDICATION_BACKEND=builtin`，保留 `TASKS_ENABLED=1`、`MODE=ENFORCE`；
2. recreate worker；
3. 建 `AGENT_TURN` 定时任务，prompt 让 agent 执行 `bash /tmp/adjudication_probe.sh`（先 `echo 'echo probe' > /tmp/adjudication_probe.sh` 造个无害脚本）。builtin 对"执行已有脚本"默认 `review`；
4. 预期：该命令因 `review` 在无人值守下被拒；同任务里一条简单的 `echo hi` 若被审核则放行（allow）——用日志对比两种裁决。

### 场景 C：定时任务主场景（console 观察）

1. 在 webchat 聊天里让 agent 创建一个**定时任务**：类型必须是 `AGENT_TURN`（"定时让我执行一段命令"），prompt 明确要求执行场景 B 的 `bash /tmp/adjudication_probe.sh`，时间设为 1~2 分钟后；agent 草拟后回复"确认"生效；
2. 打开 console `/schedules`，确认任务存在、`nextFireAt` 正确；
3. 到点后打开 console `/tasks`，按 `SCHEDULED` 过滤，进入该任务详情：
   - **TaskTimeline** 看 `tool_name` / `error_code` / 原始 payload；
   - **ScheduleHistoryTable** 看本次 fire 的 `execution_status`；
4. 打开 webchat `/chat/tasks`，确认 `PendingPanel` / 待处理**没有**该任务；
5. worker 日志出现 `task command adjudication denied` 且**无命令正文**。

### 场景 D：关闭开关回归

1. 从 `/opt/muad/.env` 移除 `MUAD_ADJUDICATION_TASKS_ENABLED`（或置 0），recreate worker；
2. 重复场景 C；
3. 预期：不再出现 `task command adjudication` 拒绝日志，行为回到"仅白名单"。

### 场景 E：通道对照（可选，帮助理解边界）

在 webchat 聊天里直接让 agent 执行同一个危险命令（同步，不是任务）：

- 预期：走 runtime 通道，`review` 会**挂起并给出文本确认提示**（不是任务通道的全拒）；
- 这用于确认"聊天同步"和"任务执行"是两条不同通道，阶段 1 只改了后者。

## 5. 观察面与证据

**强证据（必须留存）**——worker 日志：

```bash
docker logs --since 15m muad-worker 2>&1 | grep -i "task command adjudication"
```

期望样本：

```
task command adjudication denied tool=execute code=COMMAND_BLOCKED reason=...
```

**弱证据（页面）**：

- console `/tasks` → 任务详情 → `TaskTimeline`（`tool_name` / `error_code` / payload）；
- console `/schedules` → `ScheduleHistoryTable`（`execution_status`）；
- webchat `/chat/tasks` → 后台分组（仅当是 AGENTIC 即时任务时）；`PendingPanel` 应无该任务。

**页面看不到的**：审核裁决本身（`decision` / `reason` / `adjudicator_ref`）。阶段 1 不落任务审计，页面也不展示工具/命令。这是已知限制，不是缺陷。

## 6. 已知限制（验收时不要误判）

1. 阶段 1 只覆盖 `TaskType.AGENTIC`；SKILL/BATCH 直接执行不经审核。
2. 不落审计、不进任务时间线的裁决字段；`TaskTimeline` 里只有原有的事件级 `tool_name` / `error_code`。
3. builtin 与 so 的判定口径不同；远端当前是 so，验收前请明确用的是哪个后端。
4. 模型可能改写或拒绝执行危险命令；用"执行已有脚本"（`bash /tmp/x.sh`）配合 builtin 最稳定。
5. 远端 `/opt/muad` 是快照同步，不是 git；回滚需重新同步旧代码或回退镜像。

## 7. 验收记录

| # | 检查项 | 预期 | 实际 | 证据（日志/截图） |
|---|---|---|---|---|
| 1 | 代码同步校验 | 三个校验全部通过 | | |
| 2 | worker 启动日志 | 出现 `task adjudication enabled` | | |
| 3 | 场景 A 接线 | 普通命令也被拒（`task:unavailable`） | | |
| 4 | 场景 B 分流 | 危险命令拒、无害命令放行 | | |
| 5 | 场景 C 定时任务 | 拒绝日志 + 无待办 + 无审计行 | | |
| 6 | 场景 D 回归 | 关闭后无审核拒绝日志 | | |
| 7 | 边界确认 | SKILL 任务不经审核（可选） | | |

**验收结论**：☐ 通过　☐ 不通过

**备注 / 问题记录**：

- 
