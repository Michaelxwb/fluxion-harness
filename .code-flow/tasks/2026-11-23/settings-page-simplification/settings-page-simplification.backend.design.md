---
design_template: full
---
# 系统设置页精简：后端设计

> v0.10 · 2026-12-03 · 待评审 · FEAT-01 至 FEAT-08

## 1. 方案选型

**D1 · 一个值只有一个所有者、一个生命周期。**

本需求把所有设置值分成三层，禁止跨层双读：

| 层 | 载体 | 生命周期 | 允许的内容 |
|---|---|---|---|
| **租户控制策略** | `PlatformSettings` / `control.platform_setting` | 租户保存后，新 Run/新 Task/下一次操作生效 | 租户业务策略、安全边界、硬配额、保留期、功能开关 |
| **冻结执行策略** | Run `policy_json` / Task `execution_snapshot.budget` | Run/Task 创建时冻结，执行期只读 | 一次执行需要的有效值：Agent 预算、memory 执行策略、learning 检索策略、模型等待预算、归档上限、Skill 超时 |
| **操作边界部署配置** | `SharedSettings`（进程启动缓存） | 进程启动/滚动重启；在各自操作边界读一次 | 调度器节拍、投递重试/退避、IM 入站聚合、MCP 发现上限、WebChat 客户端配置/清理、learning 评估参数、产物清理批量 |

三层之间不是兼容层：非目标 revision/快照与未知字段一律显式拒绝，不做缺键补默认、不做双读、不做 removed-key 分类器；开发阶段无旧业务数据，不提供迁移层。

**D2 · 非压缩分组从 97 个叶子降到 55 个。**

本需求从 97 个当前叶子中：

- **保留 53 个**（含 `agent` 5、`auth` 4、`locale` 2、`egress` 2、`model_pool` 5）；
- **下沉 37 个**（含 `schedule` 的 2 合 1）；
- **删除 7 个**（`learning` 的无 consumer 字段）；
- 另**新增 2 个**：`memory.injection_enabled`、`schedule.history_retention_days`。

最终非压缩 **55 叶**；加 `compaction` 4 叶，整页 **59 叶 / 14 组**。`mcp` 分组整体删除，不保留空组。

**D3 · Agent 执行 5 项全保留，但按执行类型冻结。**

`max_turns` / `max_tool_calls` / `deadline_ms` / `max_model_retries` / `max_identical_failures` 全部保留为租户设置。

- **交互式 Run** 与**真正跑模型循环的定时 `AGENTIC` 任务**：冻结 5 项 Agent 预算；
- **Run 发起的 Task** 与 **Agentic ASYNC 子 Task** 都是 `SKILL` Task，只冻结 `execution_timeout_sec`、绝对 `deadline_at`、`retry_safety`、`egress_budget`；立即 Skill 执行器不消费回合数/工具数/模型重试，因此**不复制 5 项 Agent 预算**。

**当前代码事实与真实缺口**（按 `main@e55e4119` 复核）：

- `snapshot_policy` **已经**冻结全部 5 个 Agent 叶子（`run_service.py:301-308`），`execution_defaults_of` 也读取 `max_identical_failures`（`:447-449`）；本需求只保留回归测试。
- `schedule_admission._snapshot_budget` 目前只取 `PlatformSettings.agent`，**未应用 Agent `runtime_config` 覆盖**（`schedule_admission.py:429-450`）。
- 平台允许 `max_tool_calls=0`、`max_model_retries=0`；`SnapshotBudget` 是 `ge=1`，`agent_policy` 的 `or defaults.*` 会把 0 吞掉。值域必须统一。
- `build_task_snapshot` 直接展开 `agent.runtime_config.budget` 原始字典（`contracts/snapshot.py:113-122`），会把旧任务预算形状和 `retry_safety`/`compaction` 一起带进/带出；必须改为显式字段。
- `TaskService._creation_values` 对非 `runtime_operation` 直接写当前 `TASK_SNAPSHOT_SCHEMA_VERSION`，`freeze_task_execution_timeout` 还重写 `schema_version`；旧文档会被重盖成新版本。
- 定时 Agentic 的 `agent_policy(frozen)` 用 `remaining_task + budget.deadline_ms` 现算；等待恢复后可能重新获得一整段 Agent 预算，没有在首次 claim 收紧 `TaskExecution.deadline_at`。
- `agentic_skills._timeout()` 只看到 Task deadline，没有受 Agent 执行期限约束（`agentic_skills.py:459-461`）。

**D4 · 下沉值进入完整部署配置，并生成而不是手写。**

新增 **35 个环境键**，`SharedSettings` 146 → **181**（5 Secret / 176 非敏感）。base ConfigMap 由 `SharedSettings` 默认值 + `configmap.overrides.yaml` 的集群有意偏离项生成，覆盖 **176** 个非敏感键；`.env.example` 与 `docs/configuration-profiles.md` 同步生成，CI `--check` 比对。

**D5 · 开发阶段直接采用目标 schema，不做旧数据迁移。**

空库/无 `control.platform_setting` 行时读取 `revision=0` + schema 默认且不落库；首次保存写 `revision=1` 并写审计。当前无旧业务数据：不迁移旧租户设置、不清理旧 Agent 覆盖、不做反向迁移/回滚、不暂停 Fire、不引入维护 Job/advisory lock。非目标 revision/快照与未知字段由现有契约在产生副作用前拒绝；历史只存在本版本产生的 revision。

**D6 · 用执行策略类型、字段清单、配置档案和所有权矩阵做守卫。**

新增 `MemoryExecutionPolicy`、`LearningExecutionPolicy`、严格的 Agent 预算解析；新增字段/环境映射清单、配置 profile 契约测试、性能守卫；任何新增字段/环境键必须显式登记。

**被否方案**：

- 仅在前端隐藏（schema/consumer/i18n 仍维护，管理员无法排查）；
- 把内部调参整体搬进一个“高级设置”页面（配置面没有缩小，只是换了入口）；
- 把下沉值全部写成代码常量、只靠发布调整（内网/生产不可见、不可按环境取值）；
- 把记忆注入条数/字节合并成一个布尔开关（会把租户已有预算静默改成全局默认）；
- 让后台任务保留自有的回合/工具/模型重试默认（同一租户出现两套 Agent 上限）；
- 保留旧 `policy_json.memory` / `FrozenLearning` 键形状只是为了少改 consumer（这是兼容性妥协，不是最优设计）；
- 新增 `memory_limits` 子节（与 `policy_json.memory` 重复，制造第二个执行策略源）；
- 给 7 个无 consumer 的 learning 字段加环境键（制造“有开关但不生效”的死配置）；
- 保留空 `mcp` 分组（schema/API/i18n 仍维护一个永远空的组）；
- 前端增加 7 个展示分区（PRD 已把页面重构列为非范围）；
- 维护 removed-key 清单来区分“schema 过旧”（额外兼容层，现有未知键校验已足够）；
- 手工维护 176 键 ConfigMap（必然漂移）。

## 2. 契约与数据

### 2.1 字段分类与目标

以下只列非 `compaction` 分组；`compaction` 见 `conversation-context-retention.backend.design.md`。

#### `agent`（5 → 5，保留）

`max_turns` / `max_tool_calls` / `deadline_ms` / `max_model_retries` / `max_identical_failures` 全部保留：执行预算与失败保护属于租户业务策略。内网真实任务触发上限时由管理员调高，不改成无上限。

**统一预算契约**：

1. `AgentPolicy` 只由 `AgentPolicy.from_runtime_config(agent.runtime_config, base=<由 PlatformSettings.agent 构造的 AgentPolicy>)` 构建；Agent 覆盖只认顶层五个键。
2. 值域统一：`max_tool_calls >= 0`、`max_model_retries >= 0`（0 = 不允许工具/不重试）、`max_turns >= 1`、`deadline_ms >= 1`、`max_identical_failures` 2..10。`SnapshotBudget` 对应字段改 `ge=0`；`AgentPolicy.from_runtime_config` 按字段分别校验；`agent_policy(frozen)` 用显式 `is not None`，不得 `or defaults.*`。
3. 交互式 Run 在 `snapshot_policy` 中冻结全部 5 个叶子；Run 的绝对期限由 `RunRecord.deadline_at` 承担。新增 contracts 纯函数 `agent_deadline_at(now, deadline_ms, *, ceiling)`：先比较预算与 `ceiling - now`，只有预算更短才做日期加法，否则返回 `ceiling`，从根上避免溢出。交互式 Run 的 `ceiling` 是 contracts 持有的可表示上界 `MAX_AGENT_DEADLINE_AT`；首次 claim 的 `ceiling` 是 `TaskExecution.deadline_at`。
4. 定时 `AGENTIC` 任务在 admission 时用同一构建函数取 5 个叶子，写入 `SnapshotBudget`；预检复用现有构建/校验路径，校验结构、大小与 hash，但不落 Execution、不做期限收紧；实际执行在首次 claim 用 `agent_deadline_at(claim_time, effective.deadline_ms, ceiling=task.deadline_at)` 收紧 `TaskExecution.deadline_at`，执行/恢复只读该列。
5. Run 发起的 Task 与 Agentic ASYNC 子 Task 使用**显式 Skill 执行预算**：`execution_timeout_sec`、`deadline_at`/`run_deadline_at`、`retry_safety`、`egress_budget`；`build_task_snapshot` 不再展开 `agent.runtime_config.budget` 原始字典，也不复制 5 项 Agent 预算。`retry_safety` 取**所选工具/Skill 声明**，不取 Agent 混入的同名键；`budget.compaction` 保留在 Agent 覆盖，不进入 Skill Task 快照。JOIN 路径的 `run_deadline_at` 受父 Run 截止约束；DETACH 使用独立 Task 期限。
6. Agentic ASYNC 子 Task 继承父执行的 `TaskExecution.deadline_at` 与 `execution_timeout_sec`；父 v6 `SnapshotBudget` 必须冻结 `execution_timeout_sec`，子快照构建读取父任务快照的该值并显式传给 `build_task_snapshot`，不重新请求 Console、不读当前租户设置。`retry_safety` 取**所选 Skill 工具声明**，不照抄父任务，不重新解析当前 Agent 配置。
7. Worker `agent_policy(frozen)` 只读定时 Agentic 的冻结值；缺键显式失败。预检复用现有构建/校验路径，校验结构、大小与 hash，但不落 Execution；实际执行在首次 claim 时用 `agent_deadline_at(claim_time, budget.deadline_ms, ceiling=task.deadline_at)` 原子收紧 `TaskExecution.deadline_at`；后续 claim、续跑、模型、工具、结算统一读该列。合法大值（如 `10**18` 毫秒）不得触发溢出或事务回滚。`AgenticSkillTools` 使用 `TaskExecution.deadline_at`；`_timeout()` 只算剩余秒数，剩余 ≤0 显式失败，不授予 `MIN_TOOL_TIMEOUT_SEC` 最小超时。直接 `SKILL` 任务仍用 `task.execution_timeout_sec`。

**Task 快照版本**：

- 立即 Task 快照 `TASK_SNAPSHOT_SCHEMA_VERSION` 从 3 升到 **5**；预算只含 `execution_timeout_sec` / `run_deadline_at` / `retry_safety` / `egress_budget` 等 Skill 执行字段。
- 定时 Agentic 快照删除重复的 `budget.deadline_at`，`SCHEDULE_SNAPSHOT_SCHEMA_VERSION` 从 4 升到 **6**；旧 v4 显式拒绝。`budget.deadline_ms` 只表达冻结时长，`TaskExecution.deadline_at` 是唯一绝对截止，不新增 `agent_deadline_at`。
- `TaskService` 必须校验入参 `schema_version`：非 `runtime_operation` 与 `runtime_operation` 都要求当前版本，非目标版本拒绝；`freeze_task_execution_timeout` 不得重写 `schema_version`。
- Worker 执行入口校验版本列与预算必需键，加载 JSON 后再核对 `schema_version`；非目标版本在产生副作用前拒绝。历史只存在本版本快照，恢复按目标版本解析。

#### `task`（7 → 4）

| 字段 | 处理 | 新承载 | 消费点/边界 |
|---|---|---|---|
| `default_deadline_hours` | 保留 | — | Task 创建默认 |
| `execution_timeout_sec` | 保留 | — | 直接 `SKILL` 任务的单次子进程超时；冻结进 Run `policy_json.task` / Task snapshot budget |
| `max_attempts` | 保留 | — | Task 重试预算 |
| `batch_max_concurrency` | 保留 | — | 租户级批次并发上限；仍受 `SharedSettings.batch_platform_limit` 硬上限约束 |
| `misfire_grace_sec` | **下沉部署配置** | `TASK_MISFIRE_GRACE_SEC` | `scheduler/service.py`，调度操作边界 |
| `delivery_max_attempts` | **下沉部署配置** | `TASK_DELIVERY_MAX_ATTEMPTS` | `delivery/service.py`、`delivery/message_outbox.py` |
| `delivery_backoff_base_sec` | **下沉部署配置** | `TASK_DELIVERY_BACKOFF_BASE_SEC` | `delivery/service.py`、`delivery/message_outbox.py`、`application/channel_delivery.py` |

#### `memory`（21 → 12 控制叶；执行策略 22 键）

保留（12）：`write_enabled`、`injection_enabled`（新增总开关，默认 `true`）、`max_injected_memories`、`max_injected_bytes`、`inject_inferred`、`task_state_injection_enabled`、`max_entries_per_user`、`max_memory_bytes_per_user`、`ttl_days_user`、`ttl_days_agent`、`ttl_days_task_state`、`consolidation_enabled`。

`injection_enabled=false` 停止自动注入记忆与任务线索；显式召回工具仍可用。保留 `max_injected_memories` / `max_injected_bytes`，不把两个预算合并成布尔开关。`max_memory_bytes_per_user` 是租户级**每人总记忆字节硬配额**（`memory_write.py` 用它做写入/淘汰硬限，`platform_settings_service` 禁止在线降低），不属于部署容量，保留租户设置。

下沉部署配置（10）：

| 字段 | 新承载 | 消费点 |
|---|---|---|
| `max_recall_bytes` | `MEMORY_MAX_RECALL_BYTES` | `memory_tools.py` |
| `recall_default_limit` | `MEMORY_RECALL_DEFAULT_LIMIT` | `memory_tools.py` |
| `consolidation_min_user_messages` | `MEMORY_CONSOLIDATION_MIN_USER_MESSAGES` | `memory_job_enqueue.py` |
| `consolidation_max_input_bytes` | `MEMORY_CONSOLIDATION_MAX_INPUT_BYTES` | `memory_jobs.py`、`memory_consolidation_input.py`、`memory_consolidation.py` |
| `consolidation_max_output_tokens` | `MEMORY_CONSOLIDATION_MAX_OUTPUT_TOKENS` | `memory_consolidation.py` |
| `consolidation_timeout_sec` | `MEMORY_CONSOLIDATION_TIMEOUT_SEC` | `memory_consolidation.py` |
| `consolidation_max_candidates` | `MEMORY_CONSOLIDATION_MAX_CANDIDATES` | `memory_job_effects.py`、`memory_consolidation.py` |
| `consolidation_max_attempts` | `MEMORY_CONSOLIDATION_MAX_ATTEMPTS` | `memory_jobs.py`、`memory_job_effects.py` |
| `consolidation_retry_delay_sec` | `MEMORY_CONSOLIDATION_RETRY_DELAY_SEC` | `memory_job_effects.py` |
| `consolidation_lease_sec` | `MEMORY_CONSOLIDATION_LEASE_SEC` | `memory_jobs.py` |

**执行策略**：新增 `MemoryExecutionPolicy`，包含上述 12 个控制值与 10 个部署值的**有效快照**，共 22 键。Run 创建边界把租户控制值与当前部署配置合并成 `policy_json.memory`；`memory_jobs` / `memory_consolidation` / `memory_tools` / `memory_write` / `memory_job_enqueue` / `memory_job_effects` / `memory_consolidation_input` / `memory_resume` / `memory_context` / `schedule_admission.build_memory_snapshot` 只读冻结策略（定时 admission 的 memory block 在准入边界读取并冻结实际注入内容）。

- 不新增 `memory_limits` 子节；`policy_json.memory` 就是唯一执行策略。
- 旧 `policy_json.memory` 缺少 `injection_enabled` 或键集不是 22 时显式拒绝。
- `harness-memory#RULE-memory-006` 的“完整 memory 设置冻结”由 22 键执行策略满足，执行期不读 env。
- `SharedSettings` 启动校验：`MEMORY_CONSOLIDATION_LEASE_SEC ≥ MEMORY_CONSOLIDATION_TIMEOUT_SEC + 15`。
- `PlatformSettingsService._require_non_decreasing_memory_quota` 继续校验 `max_entries_per_user` 与 `max_memory_bytes_per_user` 两个租户硬配额；在线降额继续由现有非递减校验拒绝，需要下调时按运维流程处理，本需求不新增旁路。

#### `learning`（14 → 1）

保留：`learning_enabled`。

**删除 7 个无生产 consumer 的字段**：

| 字段 | 当前真实消费 | 处理 | 代码不变量 |
|---|---|---|---|
| `signal_detection_enabled` | 无 | 删除 | — |
| `experience_min_success_runs` | `ExperienceCandidates` 用 `CandidateLimits()` 默认 3，不读设置 | 删除 | `CandidateLimits.min_success_runs = 3` |
| `experience_auto_activate` | `LearningActivation` 用 `ActivationPolicy()` 默认 `("PROCEDURE","FAILURE_PATTERN")` | 删除 | `ActivationPolicy.auto_activate` |
| `experience_trial_runs` | 同上，默认 20 | 删除 | `ActivationPolicy.trial_runs = 20` |
| `experience_trial_max_regression` | 同上，默认 0.05 | 删除 | `ActivationPolicy.trial_max_regression = 0.05` |
| `verification_max_attempts` | Agentic runner 硬编码 1，不读设置 | 删除 | `AgentRunner(verification_max_attempts=1)` |
| `eval_max_items_per_case` | `GoldenSetLimits()` 默认 10，不读设置 | 删除 | `GoldenSetLimits.max_items_per_case = 10` |

**下沉部署配置（6）**：

| 字段 | 新承载 | 消费点/边界 |
|---|---|---|
| `retrieval_min_score` | `LEARNING_RETRIEVAL_MIN_SCORE` | Run 创建边界冻结（`LearningExecutionPolicy`） |
| `retrieval_preference_items` | `LEARNING_RETRIEVAL_PREFERENCE_ITEMS` | Run 创建边界冻结 |
| `retrieval_preference_bytes` | `LEARNING_RETRIEVAL_PREFERENCE_BYTES` | Run 创建边界冻结 |
| `eval_min_improvement` | `LEARNING_EVAL_MIN_IMPROVEMENT` | learning scheduler/job 操作边界 |
| `eval_min_cases` | `LEARNING_EVAL_MIN_CASES` | learning scheduler/job 操作边界 |
| `eval_max_cases` | `LEARNING_EVAL_MAX_CASES` | learning scheduler/job 操作边界 |

**执行策略**：`LearningExecutionPolicy` 只含 4 键：`learning_enabled` + 3 个 retrieval 值。Run 创建边界从租户 `learning_enabled` + 当前部署配置构建并冻结进 `policy_json.learning`；`_memory_runtime_for`、`learning_repository` 的诊断只读这 4 键。

- `eval_*` 3 项不进 Run 快照；`LearningSupervisor` / `LearningJobRunner` 在每次调度/作业边界读缓存 `SharedSettings`。
- 定时 Agentic admission 的 `build_memory_snapshot` 从缓存 `SharedSettings` 读取 `retrieval_*`，只冻结选中的 memory block；v6 快照不需要新增 learning 段。
- `FrozenLearning` 从 12 键缩到 4 键；旧 12 键快照显式拒绝。
- 删除字段的代码默认值登记为 `code invariant`，配置清单标记 `code`，不再进入环境变量或租户设置。

#### `artifact`（3 → 1）

保留：`retention_days`。

| 字段 | 新承载 | 消费点/边界 |
|---|---|---|
| `max_archive_files` | `ARTIFACT_MAX_ARCHIVE_FILES` | Run 创建边界冻结进 `policy_json.artifact.max_archive_files`；`archive_tools.py` 读冻结值 |
| `cleanup_batch_size` | `ARTIFACT_CLEANUP_BATCH_SIZE` | Console 清理操作边界；CLI `--limit` 仍可单次覆盖 |

#### `auth`（4 → 4，保留）

`min_password_length` / `max_failed_attempts` / `lock_duration_minutes` / `session_ttl_hours` 全部保留：安全边界。

#### `locale`（2 → 2，保留）

`default_locale` / `default_timezone` 保留。

#### `im`（4 → 2）

保留：`progress_interval_sec`（仅 IM 渠道回复生命周期）、`inbound_batch_max_attachments`（单批附件业务上限）。

| 字段 | 新承载 | 消费点/边界 |
|---|---|---|
| `inbound_batch_quiet_ms` | `IM_INBOUND_BATCH_QUIET_MS` | `im-connector/platform_settings.py` → `InboundBatchPolicy`，入站批次边界 |
| `inbound_batch_max_wait_ms` | `IM_INBOUND_BATCH_MAX_WAIT_MS` | 同上 |

**作用域事实**：`progress_interval_sec` 只在 `im-gateway/application/inbound.py` 的回复生命周期读取；WebChat 走 `webchat_service.admit_sync` + SSE 流，不经过 `inbound.consume`，也不读取该字段。WebChat 的心跳/增量节拍由 `RUN_EVENT_HEARTBEAT_SEC`、`STREAM_DELTA_FLUSH_INTERVAL_MS` / `STREAM_DELTA_FLUSH_BYTES` 管理。

**启动校验**：`IM_INBOUND_BATCH_QUIET_MS < IM_INBOUND_BATCH_MAX_WAIT_MS` 迁到 `SharedSettings`。

#### `mcp`（1 → 0，分组删除）

`max_tools_per_server` 下沉部署配置 `MCP_MAX_TOOLS_PER_SERVER`；MCP 连接参数继续由 MCP 页面管理。

- 从 `PlatformSettings` 删除 `McpSettings` 分组（不是保留空组）；
- `platform_settings_catalog._GROUP_APPLIES_TO` 删除 `mcp`；
- `mcp_service.discover_tools` 从缓存 `SharedSettings` 读取上限；
- i18n 删除 `settings.group.mcp` 与 `settings.field.mcp.max_tools_per_server`。

#### `capacity`（4 → 3）

保留：`max_open_runs_per_tenant` / `max_open_runs_per_user` / `queue_wait_timeout_sec`。

`model_wait_timeout_sec` 下沉部署配置 `CAPACITY_MODEL_WAIT_TIMEOUT_SEC`；Run 创建边界把它冻结进 `policy_json.capacity`（现有 `PoolExecutionPolicy` 的 `model_wait_timeout_sec` 叶）。

#### `model_pool`（5 → 5，本需求不动）

`dispatch_epoch_sec` / `input_estimate_multiplier` / `interactive_weight` / `background_weight` / `aging_interval_sec` 维持现状。模型池调度单独需求讨论；本需求不新增/删除/下沉该分组字段。

#### `webchat`（16 → 8）

保留：`access_ttl_days`、`session_ttl_hours`、`text_max_bytes`、`upload_max_bytes`、`upload_max_per_message`、`notification_retention_days`、`history_retention_days`、`conversation_retention_days`。

| 字段 | 新承载 | 消费点/边界 |
|---|---|---|
| `upload_staging_ttl_sec` | `WEBCHAT_UPLOAD_STAGING_TTL_SEC` | `channel_uploads.py` 上传、`channel_retention.py` 清理 |
| `history_page_size` | `WEBCHAT_HISTORY_PAGE_SIZE` | `webchat_history.py`，请求边界 |
| `notification_poll_sec` | `WEBCHAT_NOTIFICATION_POLL_SEC` | `webchat_config.py` client-config，页面初始化 |
| `reconnect_base_ms` | `WEBCHAT_RECONNECT_BASE_MS` | client-config |
| `reconnect_cap_ms` | `WEBCHAT_RECONNECT_CAP_MS` | client-config |
| `reconnect_max_attempts` | `WEBCHAT_RECONNECT_MAX_ATTEMPTS` | client-config |
| `stream_replay_retention_hours` | `WEBCHAT_STREAM_REPLAY_RETENTION_HOURS` | `channel_retention.py` 清理 |
| `max_conversations_per_entry` | `WEBCHAT_MAX_CONVERSATIONS_PER_ENTRY` | `channel_conversations.py`、`conversation_policy.py` |

**client-config 契约**：

- 响应字段形状保持不变：`webchat` 仍返回 `history_page_size` / `text_max_bytes` / `upload_max_bytes` / `upload_max_per_message` / `notification_poll_sec` / `upload_formats`；`transport` 仍返回 `sse_event_max_bytes` / `sse_heartbeat_sec` / `reconnect_*`。
- 值来源：剩余 8 个租户设置来自平台设置快照；8 个下沉值来自缓存 `SharedSettings`。
- `settings_revision` 仍表示租户设置版本；`transport_revision` 必须包含 `sse_event_max_bytes`、`sse_heartbeat_sec` 与 3 个 reconnect 值；`history_page_size` / `notification_poll_sec` 不改变传输绑定，但每次 client-config 请求返回当前 env 值。
- `WebchatClientLimits` / `WebchatClientTransport` 的 bounds 改由 `muad_contracts` 的部署配置常量校验，不再调用 `parse_platform_settings`；`SharedSettings` 复用同一组常量。
- 启动校验：`WEBCHAT_RECONNECT_BASE_MS ≤ WEBCHAT_RECONNECT_CAP_MS`。

#### `egress`（2 → 2，保留）

`enabled` / `rules_json` 保留：安全边界。设置页继续过滤 `egress`，规则在独立 `/egress` 页面维护。

#### `schedule`（9 → 6）

保留：`max_schedules_per_user`、`min_schedule_interval_sec`、`max_fires_per_day_per_user`、`max_agentic_runs_per_day_per_user`、`max_concurrent_agentic_executions_per_user`、`history_retention_days`（新增，默认 90，合并原 Fire/执行历史保留期）。

| 字段 | 处理 | 新承载 | 消费点/边界 |
|---|---|---|---|
| `max_fire_history_days` | **合并** → `history_retention_days`；目标 schema 默认 90 | — | `schedule_retention.py`、`api/schedules.py`、`channel_retention.py` |
| `max_execution_history_days` | **合并** → `history_retention_days` | — | 同上 |
| `max_snapshot_bytes` | **下沉部署配置** | `SCHEDULE_MAX_SNAPSHOT_BYTES` | `schedule_admission.py`，Fire admission 边界；`ScheduleSnapshotTooLarge` 语义不变 |
| `confirmation_ttl_sec` | **下沉部署配置** | `SCHEDULE_CONFIRMATION_TTL_SEC` | `schedule_drafts.py`，Draft 创建边界 |

**合并语义**：`HistoryWindow(fire_history_days=history_retention_days, execution_history_days=history_retention_days)`；清理任务对 Fire 与执行历史使用同一保留期。该字段由目标 schema 默认值或首次保存产生，不做旧值合并。

### 2.2 计数

| 分组 | 当前 | 最终 | 净变化 | 说明 |
|---|---:|---:|---:|---|
| `compaction` | 4 | 4 | 0 | 已完成需求 |
| `agent` | 5 | 5 | 0 | 全保留 |
| `task` | 7 | 4 | -3 | 3 下沉 |
| `memory` | 21 | 12 | -9 | 10 下沉、新增 1 总开关 |
| `learning` | 14 | 1 | -13 | 6 下沉、7 删除 |
| `artifact` | 3 | 1 | -2 | 2 下沉 |
| `auth` | 4 | 4 | 0 | — |
| `locale` | 2 | 2 | 0 | — |
| `im` | 4 | 2 | -2 | 2 下沉 |
| `mcp` | 1 | 0 | -1 | 分组删除、1 下沉 |
| `capacity` | 4 | 3 | -1 | 1 下沉 |
| `model_pool` | 5 | 5 | 0 | 单独需求 |
| `webchat` | 16 | 8 | -8 | 8 下沉 |
| `egress` | 2 | 2 | 0 | 独立页面 |
| `schedule` | 9 | 6 | -3 | 4 下沉/合并、新增 1 合并字段 |
| **合计** | **101** | **59** | **-42** | 14 组（mcp 删除） |

非压缩：**97 → 55**。当前 97 叶分类：**53 保留、37 下沉、7 删除**；新增 2 个。设置页实际渲染：**13 组 / 57 叶**（`egress` 2 项独立页面）。

### 2.3 环境键清单（35 个新增）

| 分组 | 环境键 | 默认 | 原字段 | 消费边界 |
|---|---|---|---:|---|
| task | `TASK_MISFIRE_GRACE_SEC` | 60 | `misfire_grace_sec` | scheduler |
| task | `TASK_DELIVERY_MAX_ATTEMPTS` | 5 | `delivery_max_attempts` | delivery/outbox |
| task | `TASK_DELIVERY_BACKOFF_BASE_SEC` | 5 | `delivery_backoff_base_sec` | delivery/outbox/channel_delivery |
| memory | `MEMORY_MAX_RECALL_BYTES` | 4096 | `max_recall_bytes` | frozen → memory_tools |
| memory | `MEMORY_RECALL_DEFAULT_LIMIT` | 10 | `recall_default_limit` | frozen → memory_tools |
| memory | `MEMORY_CONSOLIDATION_MIN_USER_MESSAGES` | 1 | `consolidation_min_user_messages` | frozen → memory_job_enqueue |
| memory | `MEMORY_CONSOLIDATION_MAX_INPUT_BYTES` | 32768 | `consolidation_max_input_bytes` | frozen → memory_jobs/consolidation |
| memory | `MEMORY_CONSOLIDATION_MAX_OUTPUT_TOKENS` | 1024 | `consolidation_max_output_tokens` | frozen → consolidation |
| memory | `MEMORY_CONSOLIDATION_TIMEOUT_SEC` | 30 | `consolidation_timeout_sec` | frozen → consolidation |
| memory | `MEMORY_CONSOLIDATION_MAX_CANDIDATES` | 8 | `consolidation_max_candidates` | frozen → effects/consolidation |
| memory | `MEMORY_CONSOLIDATION_MAX_ATTEMPTS` | 2 | `consolidation_max_attempts` | frozen → memory_jobs/effects |
| memory | `MEMORY_CONSOLIDATION_RETRY_DELAY_SEC` | 5 | `consolidation_retry_delay_sec` | frozen → effects |
| memory | `MEMORY_CONSOLIDATION_LEASE_SEC` | 60 | `consolidation_lease_sec` | frozen → memory_jobs |
| learning | `LEARNING_RETRIEVAL_MIN_SCORE` | 0.35 | `retrieval_min_score` | frozen → memory runtime |
| learning | `LEARNING_RETRIEVAL_PREFERENCE_ITEMS` | 3 | `retrieval_preference_items` | frozen → memory runtime |
| learning | `LEARNING_RETRIEVAL_PREFERENCE_BYTES` | 512 | `retrieval_preference_bytes` | frozen → memory runtime |
| learning | `LEARNING_EVAL_MIN_IMPROVEMENT` | 0.05 | `eval_min_improvement` | learning scheduler/job |
| learning | `LEARNING_EVAL_MIN_CASES` | 10 | `eval_min_cases` | learning scheduler/job |
| learning | `LEARNING_EVAL_MAX_CASES` | 50 | `eval_max_cases` | learning scheduler/job |
| artifact | `ARTIFACT_MAX_ARCHIVE_FILES` | 2000 | `max_archive_files` | frozen → archive_tools |
| artifact | `ARTIFACT_CLEANUP_BATCH_SIZE` | 500 | `cleanup_batch_size` | Console cleanup |
| im | `IM_INBOUND_BATCH_QUIET_MS` | 300 | `inbound_batch_quiet_ms` | connector |
| im | `IM_INBOUND_BATCH_MAX_WAIT_MS` | 5000 | `inbound_batch_max_wait_ms` | connector |
| mcp | `MCP_MAX_TOOLS_PER_SERVER` | 200 | `max_tools_per_server` | Console MCP discovery |
| capacity | `CAPACITY_MODEL_WAIT_TIMEOUT_SEC` | 30 | `model_wait_timeout_sec` | frozen → policy_json.capacity |
| webchat | `WEBCHAT_UPLOAD_STAGING_TTL_SEC` | 86400 | `upload_staging_ttl_sec` | upload/cleanup |
| webchat | `WEBCHAT_HISTORY_PAGE_SIZE` | 50 | `history_page_size` | history request |
| webchat | `WEBCHAT_NOTIFICATION_POLL_SEC` | 5.0 | `notification_poll_sec` | client-config |
| webchat | `WEBCHAT_RECONNECT_BASE_MS` | 500 | `reconnect_base_ms` | client-config |
| webchat | `WEBCHAT_RECONNECT_CAP_MS` | 30000 | `reconnect_cap_ms` | client-config |
| webchat | `WEBCHAT_RECONNECT_MAX_ATTEMPTS` | 10 | `reconnect_max_attempts` | client-config |
| webchat | `WEBCHAT_STREAM_REPLAY_RETENTION_HOURS` | 24 | `stream_replay_retention_hours` | cleanup |
| webchat | `WEBCHAT_MAX_CONVERSATIONS_PER_ENTRY` | 50 | `max_conversations_per_entry` | conversation create/archive |
| schedule | `SCHEDULE_MAX_SNAPSHOT_BYTES` | 262144 | `max_snapshot_bytes` | Fire admission |
| schedule | `SCHEDULE_CONFIRMATION_TTL_SEC` | 900 | `confirmation_ttl_sec` | Draft create |

新增键必须先登记默认值、消费点和取值范围；`.env.example`、base ConfigMap、内网/生产 Helm values、配置档案同步更新。`SharedSettings` 启动校验保留跨字段约束（memory、IM、WebChat）。新增默认值直接写在 `SharedSettings` 字段声明里，不再定义大写模块常量，避免在配置盘点里产生第二套 `python-constant`。

### 2.4 执行策略类型

`MemoryExecutionPolicy` / `LearningExecutionPolicy` 定义在 `muad_contracts`（与 `PlatformSettings` 同包），供 Runtime/Worker/Console 共用。类型可以提供显式 `default_*()` 工厂供直构/测试使用，但**持久化解析（`parse_frozen_*`）不设默认**，要求精确键集；不得用 dataclass 默认给非目标快照补键。

| 类型 | 键数 | 写入位置 | 解析规则 |
|---|---:|---|---|
| `AgentPolicy` | 5 | Run `policy_json` 顶层 / 定时 Agentic `SnapshotBudget` | 必需 5 键；缺键失败；Agent 覆盖只认顶层；立即 Skill Task 不写这 5 键 |
| `SnapshotBudget`（定时 AGENTIC v6） | 5 + 1 | 定时 AGENTIC `execution_snapshot.budget` | 必需 5 个 Agent 叶子 + `retry_safety` + `execution_timeout_sec`（子 Skill 继承）；0 值保留；不再写 `budget.deadline_at`；`TaskExecution.deadline_at` 是唯一绝对期限 |
| `MemoryExecutionPolicy` | 22 | `policy_json.memory` | 必需 22 键；多键/缺键失败；不再调用 `parse_platform_settings` |
| `LearningExecutionPolicy` | 4 | `policy_json.learning` | 必需 4 键；旧 12 键失败 |
| `PoolExecutionPolicy` | 6 | `policy_json.model_pool` + `policy_json.capacity` | 现有严格解析；`model_wait_timeout_sec` 来源改为部署配置 |
| 归档上限 | 1 | `policy_json.artifact.max_archive_files` | 必需正整数 |
| Task 执行超时 | 1 | `policy_json.task.execution_timeout_sec` / 立即 Skill Task budget | 现有范围校验 |
| `compaction` | 4 | `policy_json.compaction` | 现有严格解析，不改写 |

**禁止**：

- 新增 `policy_json.memory_limits`；
- 用 `parse_platform_settings` 解析 `policy_json.memory`（控制 schema 已不含 10 个部署字段）；
- 在 `agent_policy(frozen)` 中回落到 `AgentPolicy()`；
- 从 `agent.runtime_config.budget` 原始字典写 Task budget。

### 2.5 数据与初始化

**表**：无新增表；`control.platform_setting` 继续 append-only。

**形态**：无 DDL、无数据迁移。开发阶段直接使用目标 schema；`control.platform_setting.settings_json` 与 `control.agent_definition.runtime_config_json` 只由正常保存/编辑写入。

**新环境初始化**：

1. 无 `platform_setting` 行时，`read` 返回 `revision=0` + schema 默认且不落库。
2. 首次保存写 `revision=1`，`changed_keys` 只含目标字段，写 `config_audit_log`。
3. 读取/恢复本版本产生的历史 revision 正常；历史字段集必须仍是目标 schema。
4. `compaction` 目标 schema 恒为 4 项；首次保存/读取回归覆盖 `history_budget_tokens`、`tool_result.persist_threshold_bytes`、`summary.*`。
5. Agent `runtime_config_json` 只写目标结构：顶层 5 个预算覆盖 + `budget.retry_safety` / `budget.compaction` / `egress_budget`；不再写入已废弃任务预算键。
6. 不提供迁移脚本、迁移幂等、反向迁移、维护窗口、Fire pause lock 或维护 Job；已有旧数据的环境清空重建，不纳入本需求。

**解析边界**：读取持久化设置使用 `parse_persisted_platform_settings`（校验 schema、未知键、字段自身值与跨字段联动，跳过当前部署上限）；写入、恢复和具体操作边界继续使用严格的 `parse_platform_settings`/`validate_platform_settings`。Console 读取与 Worker 快照解析走前者，批次执行用 `effective_concurrency` 取计划/租户/部署最小值，不新增查询。

**快照版本**：

- 立即 SKILL Task 快照 `TASK_SNAPSHOT_SCHEMA_VERSION=5`；预算含 `execution_timeout_sec` / `run_deadline_at` / `retry_safety` / `egress_budget`，不含 5 项 Agent 预算，也不含原始 `agent.runtime_config.budget` 展开。
- 定时 Agentic 快照 `SCHEDULE_SNAPSHOT_SCHEMA_VERSION=6`（非目标版本拒绝）；`SnapshotBudget` 含 5 项 Agent 预算、`retry_safety` 与 `execution_timeout_sec`（供子 Skill 继承），删除重复的 `budget.deadline_at`；`budget.deadline_ms` 只表达冻结时长。
- `TaskService` 对普通提交与 `runtime_operation` 都校验入参版本等于当前版本，非目标版本拒绝；`freeze_task_execution_timeout` 不改写 `schema_version`。
- Worker 执行入口先校验版本列，加载 JSON 后再核对 `schema_version`；定时任务走 v6 加载器；首次 claim 收紧 `TaskExecution.deadline_at`。

**快照边界**：本版本只产生目标版本快照；非目标版本恢复/续跑按“版本不支持”显式拒绝，不做双读/补默认的兼容层。Worker 分派后各执行器把已加载的 `frozen` 传给 `load_resume_state()` 与 `skill_runner`，同一次执行不重复解析/哈希完整快照。

**配置初始化**：环境键不落库；部署时由 base ConfigMap + Helm values 提供。缺少新键时 `SharedSettings` 使用默认并记录一次缺失键汇总 warning，不读取平台设置旧字段。

## 3. 接口设计

### 3.1 Console 设置目录

- `build_groups` 继续按 schema 全量派生；本需求不新增 API。
- `_FIELD_META` 删除被删字段条目；新增 `memory.injection_enabled`、`schedule.history_retention_days`；`im.progress_interval_sec` 的标签改为“IM 回复进度节拍”，说明写明只对 IM 渠道生效。
- `_GROUP_APPLIES_TO` 删除 `mcp`；`count_resource_overrides` 的 agent 覆盖仍计 5 个顶层键，`memory_write` 仍计 memory 分组。
- `MEMORY_SETTING_BOUNDS` 删除 10 个已下沉字段；`max_memory_bytes_per_user` 继续保留 bounds，`memory.injection_enabled` 是布尔，无 bounds。
- `_bounded_schema_metadata` 只处理仍留在 schema 的字段；`webchat` 的 `text_max_bytes` / `upload_max_bytes` 硬上限保持不变。
- catalog 返回 14 个分组 / 59 个字段；`egress` 仍在 catalog 但设置页导航过滤；`mcp` 分组不存在。
- 设置页实际渲染 13 组 / 57 叶；前端契约测试分别断言 catalog 59、页面 57、egress 独立页面 2。
- **读取已保存设置不套用当前部署上限**：`read_current` / `read_revision` 的快照投影解析持久化文档时校验未知键、字段自身值域与跨字段联动，但不传当前 `batch_platform_limit`；`list_revisions` 只读 `changed_keys`，不解析整份文档；`save` / `restore` 仍用当前部署上限严格校验。这样降低 `BATCH_PLATFORM_LIMIT` 后，页面仍能读出已保存的租户值，而不是 `COMMON_INTERNAL_ERROR`。

### 3.2 WebChat client-config

- 响应字段保持不变；`history_page_size` / `notification_poll_sec` / `reconnect_*` / `upload_staging_ttl_sec` / `stream_replay_retention_hours` / `max_conversations_per_entry` 从缓存 `SharedSettings` 取值。
- `upload_staging_ttl_sec` 不在 client-config 返回；Runtime 上传/清理任务使用 `SharedSettings`。
- `settings_revision` 仍来自平台设置快照；`transport_revision` 的输入扩展为 `{sse_event_max_bytes, sse_heartbeat_sec, reconnect_base_ms, reconnect_cap_ms, reconnect_max_attempts}`，任一 env 值变化即生成新的传输版本。
- `history_page_size` / `notification_poll_sec` 不参与 `transport_revision`；每次 client-config 请求返回当前值。
- `WebchatClientLimits` / `WebchatClientTransport` 的 schema bounds 使用 `muad_contracts` 的部署配置常量；`SharedSettings` 复用同一组常量，避免两套范围。
- 不新增 `WebchatRuntimePolicy` 8 参数镜像：扩展现有 `WebchatTransportBudget` 承载 `reconnect_base_ms` / `reconnect_cap_ms` / `reconnect_max_attempts`，在装配根启动时计算一次 `transport_revision`；`history_page_size` / `notification_poll_sec` 在 client-config 边界直接从缓存 `SharedSettings` 取值。`WebchatClientConfig.from_settings` 接收租户 `WebchatSettings` + 上述显式值，响应字段名保持不变。
- 新连接绑定新 `transport_revision`；已建立的 SSE 流继续按原绑定运行，不因配置刷新强制断开/重连；下一次新建连接才使用新配置。若变化来自 Gateway Pod 重启，连接会随 Pod 断开，由客户端按现有重连策略恢复，不承诺跨进程继续。不做每请求重算。
- 消费方：`webchat_history.py`、`channel_uploads.py`、`channel_retention.py`、`channel_conversations.py`、`conversation_policy.py`、`webchat_config.py`。

### 3.3 IM 入站批次与进度

- Gateway/Connector 的 `InboundBatchPolicy` 从缓存 `SharedSettings` 的 `IM_INBOUND_BATCH_*` 取值；`im.inbound_batch_max_attachments` 仍来自平台设置。
- `im.progress_interval_sec` 仍来自平台设置；WebChat 不读取它。
- Connector 的 `platform_settings.py` 保留 `progress_interval_sec` 与 `inbound_batch_max_attachments` 的映射；静默窗口/最长等待用共享环境值。
- 启动校验 `quiet < max_wait`。

### 3.4 后台任务预算与快照边界

- **交互式 Run**：`snapshot_policy` 冻结 5 项；Run 的 `deadline_at` 由 `agent_deadline_at(now, deadline_ms, ceiling=MAX_AGENT_DEADLINE_AT)` 计算，不直接做 `now + timedelta`，`10**18` 等合法大值取 contracts 可表示上界。
- **定时 Agentic**：`_snapshot_budget`：
  - `base = AgentPolicy(**asdict(settings.agent))`；
  - `effective = AgentPolicy.from_runtime_config(materials.agent.runtime_config, base=base)`；
  - 映射到 `SnapshotBudget(max_steps=effective.max_turns, max_tool_calls=effective.max_tool_calls, deadline_ms=effective.deadline_ms, max_model_retries=effective.max_model_retries, max_identical_failures=effective.max_identical_failures, retry_safety=..., execution_timeout_sec=settings.task.execution_timeout_sec)`；`execution_timeout_sec` 用于 ASYNC 子 Skill 继承；
  - 旧 payload/Revision budget 不参与；预检复用现有构建/校验路径，提前返回结构/大小/hash 诊断，但不落 Execution。
- **预检**：`schedule_drafts` 与生命周期准入复用现有 `build_snapshot`/材料校验路径，提前校验结构、部署配置 `SCHEDULE_MAX_SNAPSHOT_BYTES` 与 hash，返回 `snapshot_bytes` 诊断；不落 Execution、不做首次 claim 期限收紧。只有实际 Fire occurrence 才持久化快照并写 `TaskExecution.deadline_at`；超限/结构错误仍在草稿或恢复边界返回。
- **首次 claim**：调用共享 `agent_deadline_at(claim_time, budget.deadline_ms, ceiling=task.deadline_at)` 收紧权威 `TaskExecution.deadline_at`；先比较、仅在预算更短时做日期加法，`10**18` 等合法大值不得溢出或让事务回滚；只收紧不放宽。复用现有行锁与 `started_at IS NULL` 判据，不新增查询/字段/状态；只从已加载快照读取 `deadline_ms` 所需最小字段，完整快照校验/hash 仍在执行入口。预算非法时**不在 claim 内抛错回滚**：保持原 deadline 让执行入口确定性失败（`SCHEMA_INCOMPATIBLE`）；该行已被 claim，不再卡队头，后一条合法任务可继续领取。
- **坏快照去向**：Agentic 执行入口在 `try` 外捕获 `FrozenExecutionError`，保留原错误码转换为 `TaskExecutionError(exc.code, str(exc), retryable=False)`；不得落入通用异常分支被按 retry safety 分类成 RETRY/TASK_RESULT_UNVERIFIED。已加载的 `frozen` 直接传给 `load_resume_state()` 与 `skill_runner`，避免同一次执行第二次解析/哈希。claim 循环下一轮可领取后续任务。
- **调度分派版本检查**：`TaskTypeExecutor` 在分派前对 `trigger_type=SCHEDULED` 的任务统一检查版本列等于当前定时版本；REMINDER/SKILL/AGENTIC 各自执行器加载快照后立即核对 JSON `schema_version` 与版本列，二者不一致或非目标版本都在产生任何副作用前拒绝。REMINDER 只加载提醒所需最小结构，不承担 Agentic 快照解析成本。
- **立即 SKILL Task / Agentic ASYNC 子 Task**：不携带 5 项 Agent 预算；只携带 `execution_timeout_sec`、`run_deadline_at`/`deadline_at`、`retry_safety`、`egress_budget`。Agentic ASYNC 子快照从父任务快照读取冻结的 `execution_timeout_sec` 并显式传给 `build_task_snapshot`；不得回退到当前租户设置或默认 3600 秒。`retry_safety` 取所选工具/Skill 声明；JOIN 受父 Run 截止约束，DETACH 使用独立 Task 期限。`build_task_snapshot` 不再展开 `agent.runtime_config.budget`。
- `agent_policy(frozen, task_deadline_at)`：
  - 定时 Agentic 必需 5 键；缺键失败；
  - `deadline_ms = max(0, (task_deadline_at - now).ms)`；
  - 0 值显式保留，不 `or defaults.*`。
- `AgenticSkillTools` 使用 `TaskExecution.deadline_at`；`_timeout()` 返回剩余秒数，剩余 ≤0 失败；直接 Skill 任务仍用 `task.execution_timeout_sec`。
- **Worker 读取已保存设置**：唯一解析缝 `resolve_platform_settings` 调用 `parse_persisted_platform_settings`，只校验 schema、未知键与字段自身值域，不按当前部署上限拒绝整份文档；`BatchFanoutService.effective_concurrency` 仍取计划、租户值与 `batch_platform_limit` 的最小值。读取路径不新增查询。
- Worker 只读冻结值；立即 Task 快照 v5，定时 AGENTIC v6，版本不匹配即拒绝。

### 3.5 部署配置档案

**文件布局**：

```
build/helm-build/
  muad-console-platform/values.yaml      # 现有发布链；副本/资源/HPA 以 values 为准
  muad-agent-runtime/values.yaml
  muad-agent-worker/values.yaml
  muad-im-gateway/values.yaml
  muad-im-connector/values.yaml
deploy/k8s/base/configmap.overrides.yaml # 精简集群配置：只写有意偏离代码默认的键
deploy/k8s/base/configmap.yaml           # 176 个非敏感键，由默认值 + overrides 生成
docs/configuration-profiles.md           # 逐键默认/内网/生产对照，由脚本生成
scripts/render_deployment_config.py      # 生成 + --check；预检 helm template / volumeMounts
```

**契约**：

- base ConfigMap 键集 == `SharedSettings` 字段集 - Secret 键集 = **176**；不得出现未知键。
- **集群配置覆盖**：`configmap.overrides.yaml` 是生成器输入而非 Kubernetes 清单，不加入 kustomization resources；它只保存有意偏离 `SharedSettings` 默认值的键，生成器用它覆盖默认值、再由 schema 补齐其余键。当前覆盖 `LOG_DIR`、`ARTIFACT_ROOT`、`WORKSPACE_ROOT`、`SKILL_CACHE_ROOT`、`API_MESSAGES_FILE`（集群挂载/镜像路径）、4 个服务 DNS 与 `GATEWAY_ROUTED_CHANNELS`（启用 Connector 时为 WECOM），共 10 个语义偏离键；这是当前 base 的核对结果，不是各环境固定要求。各环境只覆盖自己有意偏离的键；数值格式差异按 typed 值归一，不算偏离。不得把未偏离默认值的键复制进覆盖文件。
- 覆盖文件出现未知键、回环服务地址，或启用 Connector 时缺少 `GATEWAY_ROUTED_CHANNELS`，生成器拒绝产出。`ARTIFACT_ROOT` / `WORKSPACE_ROOT` / `SKILL_CACHE_ROOT` 必须与 Helm values 的 `global.artifacts.mountPath` / `global.workspaces.mountPath` / `global.skillCache.mountPath` 及对应 Pod volumeMounts 一致。挂载按服务核对：Runtime/Worker 三卷，Console 只挂 artifacts/workspaces，Gateway/Connector 只挂 artifacts；不得为无关服务补卷。Helm `service.extraEnv` 可覆盖同名键，但预检必须验证 `helm template` 后各 Pod 的最终 env 是集群地址。
- **ConfigMap 发布**：五个 Helm chart 都 `envFrom` 引用 `muad-common`，但没有任何 chart 创建该 ConfigMap。发布顺序必须是先 apply 生成的 ConfigMap 到目标 namespace，再 `helm upgrade`；离线预检用该 ConfigMap 叠加各 Pod 的显式 env 计算最终值。
- `SharedSettings` 总字段 **181**；Secret 键集由 `repr=False` 字段唯一派生（5 个：`database_url` / `redis_url` / `internal_service_token` / `gateway_webhook_channels` / `external_assertion_platforms_json`）。
- Secret 键只出现在 `secret.example.yaml` / `with-connector/secret-connector.example.yaml` 与 `.env.example` 占位值；`GATEWAY_WEBHOOK_CHANNELS` 必须补进 base Secret 模板，并在 Gateway Deployment（Helm chart 与 base 清单）以 `optional: true` 的 `secretKeyRef` 注入；只验模板存在不算完成。
- **不新增 Kustomize Deployment/HPA overlay**：生产/内网沿用 `build/helm-build` 的 Helm chart + values；副本、资源、HPA 由 Helm values / capacity profile 管理，完整 ConfigMap 可以继续生成。
- 预检用 `helm template` 渲染的 Pod `env`/`volumeMounts` 与最终 ConfigMap 比对；覆盖启用 Connector 的部署。值通过 `SharedSettings` 构造校验；任何跨字段约束失败都阻断发布。预检同时解析 Helm 渲染的 Pod `volumeMounts`，核对存储路径 env 与挂载点一致，并核对启用 Connector 时的渠道路由。测试构造时禁用 `.env`/环境泄漏（`_env_file=None` + 显式 mapping）。
- **环境 Redis 配置**：base 只保留 `REDIS_MODE=standalone` 默认；内网 Cluster 的 `REDIS_MODE=cluster`、`REDIS_CLUSTER_SEEDS` 与 `REDIS_URL` db 0 属于环境最终生效值，必须通过现有 Helm values/部署 patch 注入并纳入预检。沿用 `probe_redis_cluster.py` / `probe_redis_cluster_commands.py` 做连通性验证，不新增配置体系。
- 生产容量值必须来自锁定的 capacity profile；预检比对关键容量键与 Helm values。
- 可选非敏感键统一生成空串；消费方按未设置处理。
- 生成脚本从 `SharedSettings.model_fields` 读取默认值/类型/bounds；所有有意偏离默认值的键只从 `configmap.overrides.yaml` 取最终值；`--check` 与仓库文件逐字节比对。

**配置分层：用户面 vs 基础设施**

- `user-facing`：会影响用户实际感受的值，例如 Agent 预算相关默认、记忆/学习阈值、IM 入站聚合、WebChat 客户端分页/轮询/重连、调度确认时效、MCP 工具规模、平台通道/模型接入开关。内网/UAT 与生产默认必须一致；差异必须进入显式 allowlist 并写明原因、批准人和失效条件。
- `infrastructure`：只随部署规模/网络/容量变化的值，例如 Redis seed、DB 池、副本/并发、SSE 缓冲、资源上限、清理批大小、日志级别。允许按环境不同，但必须在档案中写明取值依据。

如果当前只有一个内网集群、生产集群尚未就绪：把内网作为 **production-like 验收环境**，生产 Helm values 只作为上线前待填模板（`user-facing` 键从内网复制，`infrastructure` 键待生产集群确认），并在配置档案中明确标记 `template` 状态。

**Helm 组合**：

- 使用 Connector 的环境：在现有 release 中启用 `muad-im-connector` chart（values 打开），不新增 raw Deployment。
- WebChat-only 环境：不启用 Connector chart。
- 容量 values 与 `capacity-autoscaling.yaml` 的 HPA 上界一致；不得只改 ConfigMap 而留下旧副本/资源。

**租户设置基线**：`deploy/profiles/platform-settings.production-like.json` 由 `parse_platform_settings` 校验，包含 `agent` 5 项、`memory`、`learning`、`im`、`webchat`、`capacity`、`schedule` 等租户字段；不含 Secret/资源 ID/egress 规则。内网/UAT 与生产按同一份基线配置，验收记录保留实际值 diff。

**真实场景验收环境**：

- dev/CI 只用 `tools/fake-business-platform` 的 fake MSSP/MSSW 做契约、初始化和 UI 回归；不得把 fake 结果当成真实用户感受验收。
- 内网/UAT 必须接真实 MSSP/MSSW：`EXTERNAL_ASSERTION_PLATFORMS_JSON` 写入真实验签因子（Secret，`optional: true`），重启 Console、Gateway 与 Runtime；Runtime 的历史查询通道白名单也在启动期读取，漏重启会让历史查询返回 422。管理员建入口、绑定真实用户；按 `docs/operations/mssw-channel-deploy.md` 验证平台列表与会话。
- 证据记录 run id、平台请求 id、截图、关键日志与生效配置；不得记录 Secret 明文。
- 生产发布门禁：没有内网/UAT 真实场景验收记录，不得以“dev 通过”作为上线依据。

### 3.6 设置保存错误

- 旧字段被提交时按未知键拒绝（现有 fail-closed 行为），错误走 `harness-api#RULE-api-001` 的统一封套。
- 非目标 revision（含已废弃字段）读取/恢复同样由未知键校验拒绝；不新增“schema 过旧”专用错误，也不维护 removed-key 清单。
- 环境字段不再出现在字段路径中，不会产生“字段不存在”之外的兼容分支。

## 4. 质量实现方案

### 4.1 正确性

- 保留下沉字段的**当前有效默认值**，逐字段写等价测试；不得因精简改变默认。
- 交互式 Run 与定时 Agentic 的 5 个 Agent 叶子保持一致；Run 发起的 Skill Task / ASYNC 子 Task 的 `execution_timeout_sec` / `deadline_at` 与父执行一致，`retry_safety` 取所选工具声明；测试覆盖“父任务可重试、子工具不可重试”和 JOIN / DETACH 两条路径。
- `MemoryExecutionPolicy` 的 22 键在 Run 创建边界一次性冻结；`memory_jobs`/`memory_tools`/`memory_write` 执行期不读 env。
- `LearningExecutionPolicy` 的 4 键冻结；`eval_*` 3 项只由 learning scheduler/job 从缓存 env 读取。
- `task.batch_max_concurrency` 保留；保存/恢复按当前 `batch_platform_limit` 拒绝超限值，读取已保存文档不按新上限整份拒绝；测试断言实际并发取计划/租户/部署三者最小值。
- WebChat client-config 字段形状不变；契约测试断言租户值来自平台设置、下沉值来自 `SharedSettings`；`transport_revision` 覆盖 reconnect/SSE 值。
- `memory.injection_enabled=false` 时自动注入路径不产生记忆/任务线索；显式召回仍可用。
- `schedule.history_retention_days` 由目标 schema 默认/首次保存生效；清理任务不得因合并提前删除 Fire/执行历史。
- `TaskMessageOutboxLoop` 只读 `SharedSettings` 中 `TASK_DELIVERY_*` 对应的缓存字段，不再持有/调用 Console 设置客户端；设置接口不可用不影响入队。`delivery/service.py` 仍读取租户设置以取得 `locale`；投递次数/退避改用缓存部署配置。
- 7 个删除字段不出现于 schema/catalog/i18n/env；对应代码默认值的行为由 consumer 测试钉住。

### 4.2 初始化与版本兼容

- 空库真实 PostgreSQL 测试：无 `platform_setting` 行 → 读取 `revision=0` + schema 默认且不落库；首次保存 `revision=1` + 审计；读取/恢复本版本历史、新 Run 与三种定时任务准入成功。
- 非目标 revision/未知字段由现有未知键校验返回 400；不新增“schema 过旧”分类器，也不维护 removed-key 清单。
- `compaction` 回归：首次保存后仍为 4 个字段，`settings_json` 满足压缩 schema。
- 快照版本：非目标立即版本与定时 v4 拒绝；立即目标版本校验 Skill 预算键；定时 AGENTIC v6 校验 5 项预算、`execution_timeout_sec` 且无 `budget.deadline_at`，REMINDER/SKILL 只校验本模式所需字段；版本列与 JSON `schema_version` 不一致时在执行入口拒绝。
- 快照加载：同一 Agentic 执行只解析/哈希一次 `frozen`，`load_resume_state` 与 `skill_runner` 复用。
- 期限计算：同一租户 `deadline_ms=10**18` 分别创建交互式 Run 与定时 AGENTIC；交互式 Run 使用 `agent_deadline_at(..., ceiling=MAX_AGENT_DEADLINE_AT)`，定时 claim 使用 `ceiling=TaskExecution.deadline_at`，两条路径都不溢出；交互式 Run 不早于可表示上界，定时任务不突破原绝对 deadline。
- 子 Skill 超时：父 v6 预算冻结非默认 `execution_timeout_sec`，随后修改租户设置；生成的 ASYNC 子 Task 仍取父冻结值，且不新增 Console 设置请求。

### 4.3 性能

- **不新增每请求 DB 查询**：设置读取/保存路径的 SQL 条数与改动前一致；平台设置 JSON 从 101 叶缩到 59 叶，解析更轻。
- **部署配置只读缓存**：所有新环境键通过 `process_settings()` / 装配根注入读取；热点模块禁止 `SharedSettings()` 构造。当前单次构造约毫秒级，字段 +35 后必须避免落在请求路径。**本需求必须修掉 `agent-worker/api/deps.py` 的 fallback 直接构造 `SharedSettings()`**；Runtime/Worker/Gateway/Connector 装配根注入 `SharedSettings` 或复用 `process_settings()` 缓存，不新增字段镜像类型。
- **执行期不读 env**：Agent/memory/learning/capacity/artifact 的执行值在 Run/Task 创建边界冻结；工具调用、模型调用、子进程超时只读冻结值。
- **policy_json 体积**：`memory` 22 键（比当前多 1 个 `injection_enabled`）、`learning` 4 键（比当前少 8 个）、`capacity`/`artifact` 不变；立即 Skill Task 不再复制 5 项 Agent 预算，定时 Agentic v6 删除重复的 `budget.deadline_at`，字节数下降。
- **端到端性能门禁**：基线与候选都从全新 schema 初始化并灌入同一数据规模，用同一部署资源与并发对比；不只比较字段数和 SQL 条数。
  - Console 读取/保存/历史：HTTP/SQL 次数、响应字节、服务端 p95/p99、设置页可交互时间；保存覆盖幂等与非幂等。
  - Run 创建、Fire 准入、Task 续跑：Console 调用、SQL、序列化字节、队列等待、执行吞吐；立即 Skill v5 与定时 Agentic v6 快照字节分别计量，并加入“基线恰好通过 `SCHEDULE_MAX_SNAPSHOT_BYTES`”样本；覆盖零重试、子任务超时、等待恢复、首次 claim 收紧期限。
  - WebChat/IM/记忆/清理：首帧与重连 p95/p99、IM 首次响应、轮询请求率、关闭自动注入后的查询数、大保留窗口下的清理耗时与积压；定时记忆候选由 Console 查询，`injection_enabled=false` 必须在 Console 候选查询前短路。
  - 消息 outbox：每条投递对 Console 设置接口调用数为 **0**；设置接口不可用时消息仍能入队；普通 `delivery/service.py` 仍需租户 `locale`，保留其设置读取。
  - 先锁成功完成率与超时率，再比较成功请求的吞吐、p95/p99、CPU；用现有容量脚本固定负载、样本量、预热与波动判定规则，产出可复核报告。
  - CI 锁确定性指标：请求次数、SQL 次数、`SharedSettings` 构造次数、快照字节、outbox 设置调用次数；延迟/CPU/吞吐用多轮同负载对比，稳定退化阻止发布。
- **验收墙钟**：`TASK_DELIVERY_BACKOFF_BASE_SEC` 等新 env 键必须在验收夹具注入小值；否则按默认 5s 退避跑，测试变慢。
- **守卫测试**：
  - 设置读取/保存 SQL 条数不变；
  - 热点模块与 Worker 请求依赖源码不出现 `SharedSettings()`；
  - `process_settings` 缓存命中；
  - WebChat client-config 仍只调用一次 Console settings；
  - `injection_enabled=false` 在候选查询前短路，显式召回仍可用；
  - 执行期 memory/learning/capacity/artifact 不读 env（monkeypatch env 后冻结值不变）。

### 4.4 可观测性

- 首次保存审计：tenant_id、revision 0→1、`changed_keys`；不记录敏感值。
- 设置读取失败：现有 `platform_settings_fetch_total{result="failed"}` 保持。
- 配置启动日志：打印非敏感生效值（如 `batch_platform_limit`、新增环境键的分组计数）与缺失键汇总；不逐键刷屏、不打印 Secret。
- 配置档案渲染失败：发布预检非零退出。
- 部署配置缺失：启动时汇总 warning；不回落平台设置旧字段。
- 版本拒绝：记录错误码与快照版本列/JSON `schema_version`，不打印快照正文。

## 5. 测试与验证

- 需求字段/环境映射清单、TASK/测试/场景闭合由任务文档维护；本需求不新增 inventory 自测。行为测试覆盖：零值预算、快照版本拒绝、首轮初始化、降低部署上限后的已保存设置读取、交互式/定时合法大期限、outbox 设置调用为 0、工具 `retry_safety`、Console 记忆候选短路、完整快照加载次数、性能计数。
- `tests/test_platform_settings_schema.py`：新 schema 字段集/默认值/范围；被删字段拒绝；`memory.injection_enabled` 与 `schedule.history_retention_days` 的默认/边界。
- `tests/console_platform/test_platform_settings_api.py`：catalog 14 组/59 叶、设置页 57、保存/读取、首次初始化、`mcp` 不存在；降低 `BATCH_PLATFORM_LIMIT` 后读取已保存值仍返回 200，保存/恢复超限值仍被拒绝。
- `tests/frontend/test_platform_settings_contract.py`：精确字段集、catalog 59、页面 57、`mcp` 不存在、`egress` 不在设置页导航、被删字段不在 DOM/catalog/i18n。
- `tests/frontend/test_capacity_webchat_settings_ui.py`：字段投影、单位、范围、保存错误落字段。
- `tests/console_platform/test_platform_settings_initialization.py`（新增，真实 PG）：空库读取 `revision=0` 默认且不落库；首次保存 `revision=1` + 审计；读取/恢复本版本历史；`mcp` 不存在、learning 7 字段不存在、`compaction` 4 字段；未知字段拒绝。
- `tests/agent_worker/test_schedule_preflight.py`（新增/改写）：超限/结构错误在 Draft preflight 或恢复调度边界返回 `SNAPSHOT_TOO_LARGE`/`SCHEMA_INCOMPATIBLE`，返回 `snapshot_bytes`/hash，不落 Execution；合法边界快照仍可通过。
- `tests/agent_worker/test_agentic_snapshot_failure.py`（新增）：坏快照只被 claim 一次；`FrozenExecutionError` 原错误码转成非重试 `TaskExecutionError`，终态不被改写成 RETRY/`TASK_RESULT_UNVERIFIED`；`load_resume_state` 与 `skill_runner` 复用已加载 `frozen`，同一次执行不重复解析/哈希；下一条合法任务正常完成。
- `tests/agent_worker/test_scheduled_snapshot_versions.py`（新增，参数化）：REMINDER/SKILL/AGENTIC 合法 v6 均在产生副作用前通过并执行；只有 AGENTIC 校验 5 项 Agent 预算，REMINDER/SKILL 不加载/不要求该预算；非目标版本在分派前拒绝；版本列与 JSON `schema_version` 不一致时拒绝；REMINDER 不解析完整 Agentic 快照。
- `tests/agent_worker/test_claim_deadline.py`（新增）：首次 claim 在同一事务收紧 `TaskExecution.deadline_at`；第二次 claim/续接/租约回收不放宽；双 Worker 竞争、等待续接、坏快照后合法任务继续领取；同一租户 `deadline_ms=10**18` 的交互式 Run 与定时 AGENTIC 都不溢出；定时 claim 保留原 task deadline；claim SQL 次数与 p95/p99 不退化。
- `tests/agent_worker/test_task_snapshot_versions.py`（新增）：立即 v5 构建与加载、定时 AGENTIC v6 构建与加载；`TaskService` 拒绝非目标版本且不重盖 `schema_version`；版本列与 JSON `schema_version` 不一致时显式失败。
- `tests/agent_runtime/test_agent_policy_freeze.py`（新增）：`snapshot_policy` 冻结全部 5 个 Agent 叶子；Run policy 与 `AgentPolicy.from_runtime_config` 一致；交互式 Run 使用 `agent_deadline_at` 且 `deadline_ms=10**18` 不溢出。
- `tests/agent_worker/test_task_budget_bridge.py`（新增）：交互式 Run 与定时 Agentic 冻结 5 个叶子；定时 AGENTIC v6 父预算包含非默认 `execution_timeout_sec`；立即 Skill Task / ASYNC 子 Task 只冻结 `execution_timeout_sec` / `deadline_at` / `retry_safety` / `egress_budget`，子 Task 在租户设置变更后仍取父冻结超时且不新增 Console 请求；0 值（工具调用/模型重试）不被默认吞掉；父任务可重试而子工具不可重试时按工具声明结算；JOIN / DETACH 期限路径正确；修改设置只影响新对象；非目标版本快照拒绝。
- `tests/agent_worker/test_agentic_skill_timeout.py`（新增/改写）：Agentic Skill 超时不超过首次 claim 收紧后的 `TaskExecution.deadline_at`；等待恢复/预算耗尽后不重置；剩余 ≤0 显式失败；直接 Skill 任务仍用 `task.execution_timeout_sec`。
- `tests/test_deployment_config_profiles.py`（新增）：`SharedSettings` 键集 == `.env.example`（181）；默认值 + `configmap.overrides.yaml` == 176 个非敏感键；overrides 只含有意偏离项且无未知键/无重复默认值；五个 chart 的 Deployment 都引用 `muad-common` 且没有 chart 生成它；各 Pod 最终 env 不含 `127.0.0.1`；按服务核对挂载：Runtime/Worker 三卷、Console 两卷、Gateway/Connector 仅 artifacts；Gateway 以 `secretKeyRef` 注入可选 `GATEWAY_WEBHOOK_CHANNELS`；内网 Redis 最终值为 cluster/seeds/DB 0；启用 Connector 时 `GATEWAY_ROUTED_CHANNELS=WECOM`；5 个 Secret 隔离且都在 Secret 模板；内网/生产值通过校验；生产容量键与 locking profile 一致；`user-facing` parity（allowlist 除外）；`platform-settings.production-like.json` 能通过 `parse_platform_settings`；可选键空串语义。
- `tests/test_configuration_inventory.py`：重新生成 CSV，删除 44 个 `policy-field`（37 下沉 + 7 删除），新增 2 个新字段 `policy-field` 与 35 个 `shared-setting`；所有权矩阵按新归属改写；`ActivationPolicy` / `CandidateLimits` / `GoldenSetLimits` / `AgentRunner` 的删除字段默认值在所有权矩阵/清单中标记 `code`。
- `tests/test_configuration_convergence.py`：改写成 `TENANT_POLICY_FIELDS` / `DEPLOYMENT_ENV_FIELDS` / `CODE_INVARIANTS` 所有权矩阵；不再保留旧的“这些键永远不能回环境”清单。
- `tests/agent_runtime/test_memory_redesign_settings.py`：memory 控制 12 叶 bounds；`MemoryExecutionPolicy` 22 键解析；`injection_enabled` 行为。
- `tests/agent_runtime/test_learning_*.py`：`LearningExecutionPolicy` 4 键、`eval_*` 从 SharedSettings 生效、7 个删除字段不存在且 code invariant 行为不变。
- `tests/agent_runtime/test_execution_defaults_settings.py`：`policy_json.memory` 22 键、`learning` 4 键、`artifact.max_archive_files` 冻结；执行期改 env 不影响旧 Run。
- `tests/agent_worker/test_batch_fanout.py`：降低 `batch_platform_limit` 后持久化设置仍可解析，实际并发取计划/租户/部署最小值，读取不新增查询。
- `tests/agent_worker/test_task_message_outbox.py`：每条投递不调用 Console 设置接口；`TASK_DELIVERY_MAX_ATTEMPTS` / `TASK_DELIVERY_BACKOFF_BASE_SEC` 从 `SharedSettings` 生效；设置接口不可用时仍能入队；退避/耗尽行为不变。
- `tests/agent_worker/test_schedule_budget_from_settings.py`：Agent 顶层覆盖进入 `SnapshotBudget`；`SnapshotBudget.execution_timeout_sec` 取租户非默认值；`max_tool_calls=0` / `max_model_retries=0` 被保留；首次 claim 收紧 `TaskExecution.deadline_at`；旧 payload/Revision budget 不参与；缺键失败。
- `tests/contracts/test_capacity_webchat_webchat_schema.py` / `test_capacity_webchat_capacity_schema.py` / `test_scheduled_v2_settings.py`：精确字段集/边界。
- `tests/gateway/test_capacity_webchat_client_config_api.py`：client-config 形状、`settings_revision`、`transport_revision`、env 值来源；删除“env 不得成为第二默认源”的旧断言，改为“env 是下沉字段唯一来源、平台设置是租户字段唯一来源”。
- `tests/console_mcp/test_discover_api.py`：`MCP_MAX_TOOLS_PER_SERVER` 从 SharedSettings 生效。
- `tests/im_connector/test_platform_settings_client.py`：inbound batch 从 SharedSettings 生效；租户附件上限仍来自平台设置。
- `tests/acceptance/...`：`dfx/environment.py`、`task_schedule/environment.py`、`capacity/test_worker_delivery.py`、`im_gateway/environment.py`、`im_connector` 等夹具改为注入 `TASK_DELIVERY_BACKOFF_BASE_SEC` 等新 env 键；这些**下沉字段**不得继续 seed 平台设置，其余租户设置仍按平台设置 seed。
- `tests/acceptance/real_platform/`（人工验收清单）：真实 MSSP/MSSW 连接、入口绑定、流式/停止/上传/下载/历史/通知、企微进度、后台任务；标记 manual、不纳入默认 pytest/CI 分片（CI 配置显式排除），证据按场景文档记录。
- 性能守卫：设置读取/保存 SQL 条数；热点模块与 `agent-worker/api/deps.py` 的 `SharedSettings()` 源码扫描；`process_settings` 缓存；client-config 单次 Console 调用；`injection_enabled=false` 候选查询短路；claim SQL 次数/p95/p99 不退化。
- `scripts/perf/settings_page_gate.py`（新增或复用现有容量脚本）：在全新 schema 上灌入同规模数据，同部署资源/并发跑基线与候选，采集 HTTP/SQL 次数、claim SQL/p95、响应/快照字节、完整快照加载次数、p95/p99、队列等待、成功完成率/超时率、CPU/吞吐；CI 锁确定性指标，多轮对比稳定退化阻止发布。
- `tests/test_settings_page_perf_guards.py`（新增）：SQL 条数、构造次数、快照字节、零重试/子任务超时/等待恢复路径的结构性断言；延迟/CPU/吞吐由发布前对比报告判定。

## 6. 发布与初始化

- **前提**：当前开发阶段没有旧业务数据需要保留。本需求不执行数据迁移、不提供迁移脚本/幂等/回滚点、不暂停 Fire、不引入维护 Job/advisory lock；已有旧数据的环境不在本需求范围，必须清空重建或另立迁移需求。
- **新环境初始化**：
  1. 按 `deploy/k8s/README.md` 建 namespace/Secret/PVC；生成并 `--check` `.env.example`、`configmap.overrides.yaml`、base ConfigMap 与配置档案，先 `kubectl apply` 生成的 `muad-common`；
  2. 运行 `muad-migrate` Job，用 Alembic 到目标 schema；
  3. 更新 Helm values 并 `helm upgrade` 五个 chart；确认 Deployment 引用 `muad-common`；
  4. 确认各 Pod 最终 env 的服务地址不是 `127.0.0.1`，存储路径与 volumeMounts 一致，启用 Connector 时 `GATEWAY_ROUTED_CHANNELS` 生效；
  5. 按 README 执行 `uv run muad-console-admin create-admin …` 建首个管理员并登录；打开设置页确认 13 组 / 57 叶，首次保存写 `revision=1` + 审计；
  6. 创建交互式 Run、REMINDER/SKILL/AGENTIC 定时任务与 Skill 子任务，确认准入、快照版本与首次 claim 期限收紧正常；
  7. 打开 WebChat：配置刷新时活跃流继续、后开流使用新值；Pod 重启断线后客户端可重连；打开 `/egress` 确认编辑器可用。
- **配置发布**：ConfigMap/Helm values 更新不会自动触发滚动；必须先 apply ConfigMap 再升级 chart，配置与镜像在同一发布批次完成。发布前用 `helm template` 校验 176 个非敏感键、Secret 隔离、Pod 最终 env/volumeMounts 与容量 values。
- **回滚**：仅回退镜像/配置；本版本不承诺旧 schema 数据回滚，也不提供反向迁移。回退后清空/重建环境即可，旧快照/旧 revision 仍由现有契约拒绝。
- **真实场景门禁**：生产发布前必须完成内网/UAT 真实 MSSP/MSSW 场景验收；`user-facing` 配置 parity 检查通过；dev/fake 平台结果不能替代。
- **监控**：观察 `platform_settings_fetch_total`、设置保存失败率、新 Run/任务准入失败率、Task 投递/调度错误率、WebChat 重连/分页错误率、Agent deadline/turn 上限指标、配置缺失 warning、快照版本拒绝计数。

## 7. 风险与依赖

| 风险ID | 描述 | 影响 | 缓解方案 |
|---|---|---|---|
| RISK-01 | 默认值漂移 | 行为变化 | 逐字段等价测试；精简前后默认值对比；删除字段登记 code invariant |
| RISK-02 | consumer 漏改 | 运行时读不到字段 | 字段清单 + 全仓 grep + consumer 测试 |
| RISK-03 | 空库初始化或首次保存错误 | 设置页/准入失败 | 真实 PG 初始化测试；revision=0/1 契约测试；非目标版本显式拒绝 |
| RISK-04 | 后台任务预算与交互式 Run 不一致 | 同一租户两套上限 | 统一 `AgentPolicy` 构建函数 + 快照对比测试 |
| RISK-05 | 35 个环境键漏配/漂移 | 内网/生产行为不一致 | base 全量 + Helm values 差异 + 配置档案测试 + 生成脚本 |
| RISK-06 | WebChat client-config 形状变化 | 前端断连/分页异常 | 保持响应形状；值来源分字段；契约测试 |
| RISK-07 | 生成 ConfigMap 丢失集群 overrides（服务地址/存储路径/渠道路由） | Pod 连 `127.0.0.1`、绕过共享卷或失去企微路由 | `configmap.overrides.yaml` + 最终 env/volumeMounts/渠道路由校验 |
| RISK-08 | 内网/UAT 与生产用户面配置漂移 | 内网通过、生产体验不同 | `user-facing` parity 测试 + 差异 allowlist |
| RISK-09 | 真实 MSSP/MSSW 不可达/凭据未就绪 | 真实场景验收阻塞 | 提前申请联调窗口与 Secret；blocked 场景显式记录，不以 fake 替代 |
| RISK-10 | 旧配置收敛方向回退未登记 | 现有 `test_configuration_convergence` 冲突 | 改写为所有权矩阵；Spec Delta 明确 |
| RISK-11 | 删除的 learning 字段被重新加回 | 又出现假配置 | 配置清单/所有权矩阵标记 code invariant；consumer 测试断言字段不存在且行为不变 |
| RISK-12 | 重复解析/哈希完整快照 | 执行 CPU/延迟退化 | `frozen` 传给 `load_resume_state()`/`skill_runner`；快照加载次数门禁 |
| RISK-13 | 性能只比较字段数/SQL 条数 | 端到端退化未被发现 | 同负载基线与候选对比；CI 锁确定性指标，稳定退化阻止发布 |

## 8. 规范引用

| 规范 | 约束 | 状态 |
|---|---|---|
| `api/harness-api#RULE-api-001` | 设置校验错误走统一封套与错误码 → §3.6 | applied |
| `persistence/harness-data#RULE-data-001` | 版本表追加、审计、JSONB 不原地改历史 → §2.5 | applied |
| `frontend/harness-frontend` | 设置页只通过契约访问 API；不写死字段清单 → §3.1/§5 | applied |
| `ui/harness-ui` | 字段/分组展示与错误定位沿用现有组件；egress 独立页面 → §3.1 | applied |
| `i18n/harness-i18n` | 词条增删同步 zh-CN/en-US → §5 | applied |
| `memory/harness-memory#RULE-memory-006` | 新 Run/job 冻结完整 memory 执行策略 → §2.1/§2.4 | applied（22 键执行策略） |
| `snapshot/harness-snapshot#RULE-snapshot-001` | 交互式 Run/定时 Agentic 五叶；立即 Skill Task 只冻结 timeout/deadline/retry_safety/egress；定时 v6 删除 `budget.deadline_at`，首次 claim 收紧 `TaskExecution.deadline_at`，恢复沿用原期限；memory 执行策略完整；快照大小上限由部署配置提供；入口核对版本列与 JSON `schema_version`，已加载 frozen 复用；缺键/非目标版本拒绝 → §2.4/§3.4 | **需要 Delta** |
| `worker/harness-worker` | 首次 claim 在同一事务确定唯一绝对截止；坏快照确定性失败且不卡队头；分派入口核对版本列、执行器加载 JSON 后核对 `schema_version`，frozen 复用；Task 投递/调度默认值迁到部署配置 → §2.1/§3.4/§6 | **需要 Delta** |
| `im/harness-im#RULE-010` | 入站批次行为不变；租户附件上限与部署批量窗口拆分；进度只作用 IM → §3.3 | **需要 Delta** |
| `mcp/harness-mcp` | `max_tools_per_server` 迁到部署配置 → §2.1 | **需要 Delta** |
| `test/harness-test` | 配置清单重生成、真实 PG 初始化测试、部署配置 overrides/volumeMounts 校验、验收注入键；需求 inventory 不再强制，证据由任务文档 + 现有配置 inventory + 行为测试共同提供 → §5 | **需要 Delta** |
| `arch/harness-arch#RULE-arch-001` | 四个部署单元边界不变 → §3.5 | applied |

**Spec Delta 计划**（在任务文档中按 TASK 落地）：

- `snapshot/harness-snapshot`：按执行类型冻结实际消费的预算；交互式 Run/定时 Agentic 五叶、立即 Skill Task 只冻结 timeout/deadline/retry_safety/egress；定时 v6 删除 `budget.deadline_at`，分派前覆盖 REMINDER/SKILL/AGENTIC 三模式；只有定时 AGENTIC 冻结 5 项 Agent 预算与 `execution_timeout_sec`（供子 Skill 继承），REMINDER/SKILL 只校验本模式字段；交互式 Run 与首次 claim 共用 `agent_deadline_at` 先比较预算再决定是否做日期加法，交互式取 contracts 可表示上界，claim 取任务原期限，恢复沿用原期限；快照大小上限改由部署配置 `SCHEDULE_MAX_SNAPSHOT_BYTES` 提供；入口同时核对版本列与 JSON `schema_version`，已加载 `frozen` 复用；把“完整 memory schema”改为“完整 memory 执行策略（22 键）”；明确缺键/非目标版本拒绝；版本号与字段数量以代码契约为准，不写在 spec 文本里。
- `worker/harness-worker`：首次 claim 复用原 claim 事务通过 `agent_deadline_at` 收紧 `TaskExecution.deadline_at`，交互式 Run 使用同一 helper 的可表示上界；坏快照走确定性失败、不卡队头；分派前核对快照版本列，执行器加载 JSON 后核对 `schema_version`；`frozen` 传给 `load_resume_state()`/`skill_runner`，同次执行不重复解析；读取持久化平台设置校验结构与自身值域，批次并发取计划/租户/部署最小值；Task 投递/调度默认值迁到部署配置（`TASK_MISFIRE_GRACE_SEC` / `TASK_DELIVERY_MAX_ATTEMPTS` / `TASK_DELIVERY_BACKOFF_BASE_SEC`），消息 outbox 只读部署配置，普通 delivery 保留 locale 读取；验收注入键同步。
- `im/harness-im#RULE-010`：把 `im.inbound_batch_*` 拆成“租户附件上限 + 部署批量窗口”，进度节拍只作用于 IM 渠道。
- `mcp/harness-mcp`：`max_tools_per_server` 从平台设置迁到部署配置。
- `test/harness-test`：申请 Delta，**需求 inventory 不再作为强制产物**；闭合证据由任务文档 TASK/测试/场景表、现有配置 inventory、行为测试共同提供；取消 inventory 自身 4 类扰动；增加部署配置 overrides/volumeMounts 校验；验收注入键改为新 env 键；manual 真实平台目录不纳入默认 CI。
- `memory/harness-memory`：22 键执行策略继续满足 RULE-memory-006，不需要改规则文本；只更新实现说明。
- `frontend` / `ui`：本版不做展示分区，不需要 Delta；如果后续坚持分区，另立需求。

---

*文档结束*
