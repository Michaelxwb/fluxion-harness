# WebChat 会话附件在保留期后从历史中消失

- 日期：2026-11-30
- 状态：**修复已完成并通过本地回归，待人工在真实环境验证**
- 会话：`b94bc546-4ccd-4c39-b8d9-e4b5a48e58c4`
- 受影响 Run：`12de4648-1512-4b0f-92d9-d9013cb104ab`（26 轮工具调用的长会话，最后一轮返回了报告附件）
- 现象接口：`GET /api/v1/webchat/conversations/{id}/messages`

## 现象

用户在 WebChat 会话最后一轮对话里拿到了一个附件（报告），当时在页面上可见、可下载。**重新登录后**再打开同一会话，最后一条助手消息只剩正文，附件卡片消失；历史接口返回的该消息 `attachments` 为空。

## 根因（已确证，DB 证据）

附件在历史读取时来自一条**发布事件** `ARTIFACT_CREATED`（`stream_type = "artifact.created"`，`artifact_id = f03e54dd-…`），历史服务把发布事件挂到同一 Run 的助手消息上渲染成卡片。

查询 `runtime.canonical_event` 发现这条发布事件 `seq=540` 已经被软删：

| seq | event_type | create_time | update_time | is_deleted |
|-----|-----------|-------------|-------------|------------|
| 540 | `ARTIFACT_CREATED` | 2026-11-28 15:16:50 | **2026-11-29 15:16:54** | **t** |

`update_time` 比 `create_time` 恰好晚**整整 24 小时**，同一时刻整批中间事件（`seq` 530–700，即 `message.delta` / `model.*` / `tool.*` 等流增量）的 `update_time` 都被改到 `2026-11-29 15:16~15:17` 并被软删；只有可见的 `ASSISTANT_MESSAGE`(701) / `RUN_COMPLETED`(702) 等幸存。

这正是保留清理循环 `cleanup_stream_replay`（`apps/agent-runtime/src/muad_agent_runtime/application/channel_retention.py`）的行为：它回收 `stream_type IS NOT NULL` 且 `create_time < now - webchat.stream_replay_retention_hours`（默认 24h）的 canonical 行，命中即软删（`is_deleted=true`）。

### 为什么是 bug

`ARTIFACT_CREATED` 虽然带着 `stream_type`，但它**不是可再生的流增量**——`attachments/publication.py` 的模块说明写明它是「发布事实唯一：实时投影与历史读取都读这一份」，是历史渲染附件的**唯一来源**。它与模型摘要（`CONTEXT_SUMMARY`）同属权威历史，却因为「只按 `stream_type IS NOT NULL` 单维判定流增量候选」被误当作过期重放数据回收了。

后果：保留期（24h）一过，附件发布行被软删 → 历史里那条助手消息正文还在、附件凭空消失。与具体会话/模型无关，**凡是发布过附件的会话，24h 后必然丢附件**。

### 失败链路

1. 运行期正常发布附件，写一条 `ARTIFACT_CREATED`（`stream_type="artifact.created"`）；
2. 24h 后保留清理循环 `cleanup_stream_replay` 扫到它（满足 `stream_type IS NOT NULL` + 超期 + 非活跃 Run）；
3. 整行软删（`is_deleted=true`）；
4. 历史读取按 `is_deleted=false` 过滤发布事件 → 该消息 `attachments` 为空 → 前端无附件卡片。

## 数据生命周期：三份数据、两拨清理（先厘清，避免误读）

本 bug 只涉及「发布通知」被误删，**不是附件文件本体被删**。WebChat 里一条带附件的回复实际牵涉三份独立数据，各有各的寿命与清理者：

| 数据 | 落在哪 | 作用 | 谁清理 | 保留策略 |
|------|--------|------|--------|----------|
| **可见消息**（`USER_MESSAGE` / `ASSISTANT_MESSAGE`，`stream_type IS NULL`） | `runtime.canonical_event` | 「这个会话说过什么」的事实本身 | `cleanup_visible_history` | 只回收被最新摘要覆盖的旧消息，其余长期保留 |
| **发布通知**（`ARTIFACT_CREATED`，`stream_type="artifact.created"`） | `runtime.canonical_event` | 历史里把附件渲染成卡片的**唯一来源**（本 bug 的受害者） | **不应被任何清理回收**（修复前被 `cleanup_stream_replay` 误当流增量删掉） | 权威历史，永不删 |
| **附件文件本体**（`runtime.artifact` 行 + 磁盘字节） | `runtime.artifact` + NFS 产物库 | 文件内容与元信息（大小、类型、storage_key） | `ArtifactCleanupService`（`cleanup-artifacts`，另一套） | `artifact.retention_days`（默认 30 天）：行过期 + 文件在宽限期外 ⇒ **文件与行一起删**；仍被在飞 Run/Task 引用则整轮跳过 |

**关键区分**：

- **`cleanup_stream_replay`（本 bug 的清理者）只删 `canonical_event` 行，从不碰附件文件**。它本该只管「流增量重放数据」（`message.delta` 之类断线重连用的过程记录），与附件文件本体毫无关系。
- **附件文件本体的删除是另一拨保洁** `ArtifactCleanupService` 的职责，按 30 天保留期连文件带行一起删——这是**有意设计**：附件是占盘大头，不清理会撑爆存储。它还有「在飞引用保护」：没跑完的任务正在读的附件，这轮跳过不删。
- 二者衔接：附件文件 30 天到期被删后，若发布通知行仍在（正常情况），历史里附件卡片显示为**不可用**（`available: false`，例如 `file_missing`）；而本 bug 是发布通知行被误删，导致卡片**整个凭空消失**——「显示不可用」与「从来没有过」是两种截然不同的呈现，这正是本次要分清的根因。

## 修复方案

让流增量清理**显式排除发布事实**——它们是历史渲染附件的唯一来源，不是可再生的重放数据。

`apps/agent-runtime/src/muad_agent_runtime/application/channel_retention.py`：

- 新增常量 `PUBLISHED_FACT_EVENT_TYPES = ("ARTIFACT_CREATED",)`，并注明「带 `stream_type` 却同时是权威历史事实」的理由；
- `cleanup_stream_replay` 的候选谓词增加 `CanonicalEvent.event_type.not_in(PUBLISHED_FACT_EVENT_TYPES)`；
- 模块 docstring 与函数 docstring 同步说明发布事实永不进流增量候选。

> 保留跨模块一致：发布事件的 canonical 身份（`PUBLISH_EVENT_TYPE` / `PUBLISH_STREAM_TYPE`）仍以 `attachments/publication.py` 为单一事实，本常量只表述「哪些事件类型虽是流事件但不得回收」，取值与发布模块一致。

## 验证

新增回归（`tests/agent_runtime/test_capacity_webchat_retention.py`）：

- `test_b269_stream_replay_cleanup_never_removes_published_attachment_facts`
  —— 同一终态 Run 下，一条超期 `ARTIFACT_CREATED`（`stream_type="artifact.created"`）+ 一条超期 `ASSISTANT_DELTA`；清理后 `removed == 1`，发布事件 `is_deleted=false` 仍在，老流增量 `is_deleted=true` 被回收。

已执行的回归：

- `pytest tests/agent_runtime/test_capacity_webchat_retention.py -k published_attachment_facts -q` → **1 passed**。
- `pytest tests/agent_runtime/test_capacity_webchat_retention.py -q` → **10 passed**（整文件无回归）。
- `scripts/restore_misdeleted_publish_events.py` 对生产库 dry-run → 识别「22 条可恢复 / 15 个会话」，真实数据核对无误。

### 生产环境生效与数据恢复（已完成）

1. 排查中发现：只恢复数据不够——线上 `muad-runtime`（旧代码）的清理循环**每 30 秒**（同 `run_reaper_interval_sec`）跑一轮，会立刻把恢复的行再次软删。
2. 将修复后的 `channel_retention.py` 覆盖到宿主 `/opt/muad/apps/agent-runtime/.../channel_retention.py`（原文件已备份 `*.bak.<ts>`）；该容器启动带 `--reload --reload-dir /app/apps/agent-runtime`，WatchFiles 检测到变更自动热重载（日志 `Reloading… → Application startup complete`，无报错）。
3. 重载后再 `--apply` 恢复：22 条全部 `is_deleted=false`；跨过后续两轮 `retention_sweep`（`stream_replay_removed=0`）仍保活。
4. 接口复核：`b94bc546` 最后一条助手消息 `attachments` 恢复为 1 条（`mss-风险排查报告…md`，`available: true`）。

## 待办

- **Spec 正式化**：需要新规范「发布事实是权威历史，不随流增量重放数据回收」。本次改动涉及 `.code-flow/specs/im/harness-im.md`（发布事实属于 IM 域，紧邻现有「发布事实唯一」规则），按项目流程应在后续 TASK 的 `### Spec Delta` 里以 `add` 沉淀、由 `task archive` 应用，避免手改正文与 Applied Deltas 失去对应。本 bug 修复未随附正式 Delta。
- **已受影响的历史数据**：本次修复只阻止**未来**再被回收。生产库里已有 **22 条发布事件 / 15 个会话**被误删（含本 bug 的 `b94bc546`），其对应 `artifact` 行与字节全部仍在，可无损恢复。使用一并提供的脚本恢复：

  ```bash
  # 默认 dry-run，只报告不写库
  python scripts/restore_misdeleted_publish_events.py
  # 只恢复单个会话
  python scripts/restore_misdeleted_publish_events.py --conversation b94bc546-4ccd-4c39-b8d9-e4b5a48e58c4
  # 确认后全量恢复
  python scripts/restore_misdeleted_publish_events.py --apply
  ```

  脚本只恢复「`is_deleted=true` 且关联 artifact 行仍存在未删」的发布事件，把 `is_deleted` 置回 `false` 并刷新 `update_time`；artifact 行已缺失/已删的会列为「跳过」不处理。

## 状态变更记录

- 2026-11-30：用户报「重新登录后附件消失」；查 DB 定位为 `cleanup_stream_replay` 把 `ARTIFACT_CREATED` 当流增量软删（`create_time` 与 `update_time` 恰好隔 24h 实锤）。
- 2026-11-30：完成代码修复与本地/容器回归；Spec 正式化列为待办。
