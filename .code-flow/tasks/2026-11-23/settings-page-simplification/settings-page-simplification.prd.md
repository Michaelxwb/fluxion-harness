# PRD：系统设置页精简（租户策略 / 冻结执行策略 / 部署配置三层分离）

> 版本 v0.10 · 2026-12-03 · 评审中

## 1. 文档控制

v0.10 按 2026-12-03 第三轮复核修订：

- 内网 Redis Cluster 的 `REDIS_MODE` / seeds / `REDIS_URL` db 0 纳入最终生效值预检。
- 交互式 Run 与首次 claim 共用 `agent_deadline_at`：先比较预算与可表示上界，`10**18` 不再溢出。
- 定时 AGENTIC v6 父预算冻结 `execution_timeout_sec`，ASYNC 子 Skill 显式继承。
- 部署验收按服务核对挂载；Gateway 以 `secretKeyRef` 注入可选 `GATEWAY_WEBHOOK_CHANNELS`；更新外部平台 Secret 后 Runtime 一并重启。
- 消息 outbox 改读缓存部署配置，每条投递对 Console 设置调用为 0。

v0.9 按 2026-12-03 第二轮复核修订：

- ConfigMap 生成改为“默认值 + 精简集群 `configmap.overrides.yaml`”，保留存储路径、服务 DNS 与 Connector 路由；发布先 apply `muad-common` 再升级 Helm chart。
- 批次并发读取不按新部署上限拒绝已保存设置，保存/恢复仍严格；新批次实际并发取计划、租户、部署三者最小值。
- 首次 claim 先比较预算与剩余期限，仅必要时做日期加法，避免 `10**18` 毫秒溢出。
- 反馈表与 FEAT-02 对齐：只有交互式 Run 与定时 `AGENTIC` 冻结 5 项 Agent 预算；定时 v6 的 5 项预算只要求 AGENTIC。
- WebChat 验收拆分配置刷新与 Pod 重启；不承诺跨进程流继续。

以下既定结论继续有效：

- 设置值分三层，一个值只有一个所有者：**租户控制 schema**（`PlatformSettings`）、**冻结执行策略**（Run `policy_json` / Task `execution_snapshot.budget`）、**操作边界部署配置**（`SharedSettings`，进程启动缓存）。
- 最终整页 **14 个分组 / 59 个叶子**（含 compaction 4），非压缩 **55 个叶子**；Console 设置页实际渲染 **13 个分组 / 57 个叶子**，`egress` 2 项在独立 `/egress` 页面。
- 当前 97 个非压缩叶子中：**53 保留、37 下沉、7 删除**；另新增 2 个字段（`memory.injection_enabled`、`schedule.history_retention_days`），最终 55。
- **新增环境键 35 个**（不是 42）：`SharedSettings` 146 → **181**，其中 **5 个 Secret、176 个非敏感**；base ConfigMap 覆盖 **176** 个非敏感键。
- `learning` 的 7 个无生产 consumer 字段直接删除，不新造环境键；保留下来的 6 个下沉项才进入部署配置。
- `memory.max_memory_bytes_per_user` 是租户级每人总记忆字节硬配额，**保留为租户设置**；`MemoryExecutionPolicy` 仍为 22 键（12 租户 + 10 部署）。
- `mcp` 分组从 schema 删除，不再保留空分组；MCP 连接参数仍在 MCP 页面。
- 开发阶段直接采用目标 schema；无旧业务数据迁移。旧格式/非目标版本由现有契约拒绝，不做缺键补默认、不做双读、不做“schema 过旧”第二套分类器。
- 前端不做 7 个展示分区；继续现有单面板分组导航。

口径：

- 当前 schema 为 **15 个分组 / 101 个叶子**（`compaction` 4 个叶子，由已归档的 `conversation-context-retention` 完成）。
- 本需求处理其余 14 个分组的 97 个叶子；`model_pool` 5 个叶子维持现状，不在本需求范围。
- 本需求不把技术调参一律塞进代码常量：运营可能按环境调整的值进入 `SharedSettings` + ConfigMap/Secret；只有协议、状态机、schema 边界、跨字段关系与算法不变量留在代码。

## 2. 背景与目标

### 2.1 问题陈述

| 维度 | 内容 |
|------|------|
| **问题描述** | 系统设置页同时承载租户业务策略、部署容量、重试/退避/租约/轮询/分页/重连、内部评估阈值等不同层级的值。管理员找不到真正需要决策的开关，误改内部参数又可能影响全租户；开发和评审还要为大量不面向用户的字段维护 schema、i18n 和测试。 |
| **当前替代方案** | 靠分组/字段说明和运维口口相传；没有“租户策略 vs 执行策略 vs 部署配置”的硬边界；部署 ConfigMap 只覆盖 34 个键，内网实际运行时大量参数只能依赖代码默认，排障和调优不可见。 |
| **触发原因** | 内网真实任务频繁触发 Agent 回合/工具调用上限，证明 Agent 执行预算必须保留为租户可调项；同时多轮需求持续把实现常量迁入平台设置，设置页继续膨胀。 |
| **本轮复核发现** | 部分“下沉字段”今天没有任何生产 consumer（`learning.experience_*` 4 项、`verification_max_attempts`、`eval_max_items_per_case`），如果直接加环境键就是制造新的死配置；本轮改为删除，并登记为代码不变量。 |

### 2.2 目标与价值

| 维度 | 内容 |
|------|------|
| **核心目标** | 系统设置页只保留租户级业务策略与安全/配额边界；执行相关值在 Run/Task 创建边界冻结成显式执行策略；不绑定 Run/Task 的运维参数进入部署配置并在操作边界读取；Agent 与后台任务共用同一套 agent-core 执行预算。 |
| **预期价值** | 页面叶子数 101 → 59（catalog）；管理员可理解、可审计；运维拿到一份可直接部署的全量配置，而不是靠代码默认；新增需求不再把内部常量塞进租户设置，也不再产生“有开关但无 consumer”的假配置。 |

**成功指标**

| 指标 | 当前值 | 目标值 | 衡量方式 |
|------|--------|--------|----------|
| 系统设置页 catalog 叶子数 | 101 | 59（含 compaction 4） | schema 字段计数 + Console catalog 契约测试 |
| 系统设置页实际渲染叶子数 | 99（14 组；egress 2 项已过滤） | 57（13 组；egress 2 项独立页面） | 前端契约测试 |
| 非 compaction 分组叶子数 | 97 | 55 | 同上 |
| 当前 97 叶分类 | 未分类 | 53 保留、37 下沉、7 删除；新增 2 | 字段清单逐项核对 |
| Agent 执行字段数 | 5 | 5（全部租户可调） | schema/catalog 精确字段集 |
| 后台 Agentic 任务执行预算来源 | 平台默认 + 任务自有预算 | 与 Agent 执行同一份冻结策略 | 快照/预算契约测试 |
| 部署配置覆盖 | 34 个 ConfigMap 键 | 176 个非敏感键；新增 35 个环境键 | 配置契约测试 + 渲染清单比对 |
| 部署配置总量 | 146 个 `SharedSettings` 字段 | 181 个字段；5 Secret / 176 非敏感 | 字段集/Secret 派生测试 |
| 下沉值隐藏默认 | 未知 | 0（每个下沉字段有真实 consumer；无 consumer 的 7 项删除） | 字段清单 + consumer 路径核对 |
| learning 死字段 | 至少 7 个 | 0（删除并登记为 code invariant） | 字段清单 + 全仓 grep |
| 空库首轮读取/首次保存 | 未知 | revision=0 默认可读且不落库；首次保存 revision=1 + 审计 | 真实 PostgreSQL 初始化测试 |
| 非目标版本/非法快照被接受 | 未知 | 0 | 分派/执行入口在副作用前拒绝 |
| 保留字段行为回归 | — | 0 处非预期变化 | 分组级 consumer 测试 + 人工场景 |

## 3. 用户与场景

**US-01** 作为租户管理员，我希望系统设置页只出现我能决策的业务策略（预算、配额、保留期、安全开关），不要让我面对重试次数、租约、轮询、评估阈值这类实现细节。

**US-02** 作为运维，我希望有一份**最全的部署配置**：所有非敏感环境键都有明确取值，并且内网与生产可以各自定义，而不是在代码默认和残缺 ConfigMap 之间猜。

**US-03** 作为开发，我希望内部算法不变量留在代码里，运营可能调整的参数有唯一环境键和默认值；**没有任何生产 consumer 的字段直接删除**，不需要为它们维护租户设置 schema/i18n/测试。

**US-04** 作为评审/测试，我希望设置页、执行策略和部署配置都有可机检的“保留字段/环境键/执行策略键/consumer 路径”清单，新增或删除时能自动发现漏改的 consumer、词条、文档和 ConfigMap。

**US-05** 作为平台使用者，我希望后台定时/Agentic 任务与交互式 Run 使用同一套 Agent 执行预算，不会出现“同一租户两套上限”。

**US-06** 作为验收负责人，我需要在内网/UAT 用真实的 MSSP/MSSW 平台、真实模型和真实企微跑通用户旅程；dev 环境只能用 fake 平台验证契约，不能代表真实用户感受。

## 4. 功能需求

**FEAT-01 · 字段分类基线**（P0，US-01、US-02、US-03）

- [ ] 对其余 14 个分组的 97 个叶子给出唯一分类：`保留`、`下沉部署配置`、`删除`、`合并`；`compaction` 已是 4 个叶子，本需求不重复分类。
- [ ] 分类结果固定为：**53 保留、37 下沉（含 schedule 的 2 合 1）、7 删除**；另新增 2 个字段。任何“待定”都不允许进入实现。
- [ ] `保留` 只允许租户级业务策略、安全边界、硬配额、保留期、功能开关。
- [ ] `下沉部署配置` 用于运营可能按环境/规模调整、且**当前确有生产 consumer** 的值（并发、超时、租约、重试/退避、批大小、资源配额、客户端传输参数、算法阈值），必须进入 `SharedSettings`、`.env.example` 和完整部署配置。
- [ ] `合并` 只允许同一语义的两个旋钮收敛为一个；目标 schema 不得缩短保留期或降低租户已有上限。`memory` 的注入条数/字节上限**不合并成布尔开关**：新增 `memory.injection_enabled` 作为总开关，原上限继续保留。
- [ ] `删除` 只允许全仓无生产 consumer 的死字段。本需求删除 7 个：
  - `learning.signal_detection_enabled`；
  - `learning.experience_min_success_runs`；
  - `learning.experience_auto_activate`；
  - `learning.experience_trial_runs`；
  - `learning.experience_trial_max_regression`；
  - `learning.verification_max_attempts`；
  - `learning.eval_max_items_per_case`。
- [ ] 上述 7 个字段的现有代码默认值（`ActivationPolicy`、`CandidateLimits`、`GoldenSetLimits`、`AgentRunner`）登记为 **code invariant**，不再进入环境变量或租户设置；配置清单标记为 `code`。
- [ ] 分类表必须覆盖其余 14 个分组的全部 97 个叶子，不能留“待定”；完整逐叶分类见 backend design §2.1。`compaction` 4 个叶子沿用已完成结果，不在本需求分类表中重复。

**FEAT-02 · Agent 执行预算保留与后台任务统一**（P0，US-01、US-05）

- [ ] `agent` 分组 **5 个叶子全部保留**：`max_turns`、`max_tool_calls`、`deadline_ms`、`max_model_retries`、`max_identical_failures`。不得改成“无上限”或代码固定值；内网真实任务触发上限时由租户管理员调高。
- [ ] **按执行类型冻结**：
  - 交互式 Run 与真正跑模型循环的定时 `AGENTIC` 任务：冻结 5 项 Agent 预算；
  - Run 发起的后台 Task 与 Agentic ASYNC 子 Task 都是 `SKILL` Task，只冻结 `execution_timeout_sec`、绝对 `deadline_at`、`retry_safety`、`egress_budget`，**不复制 5 项 Agent 预算**（立即 Skill 执行器不消费回合数/工具数/模型重试）。
- [ ] 交互式 Run 与定时 `AGENTIC` 共用同一套 `PlatformSettings.agent` 预算；Agent 覆盖只认**顶层** `max_turns` / `max_tool_calls` / `deadline_ms` / `max_model_retries` / `max_identical_failures`，不保留 `runtime_config.budget.max_steps` 等第二套形状。
- [ ] 统一值域：`max_tool_calls >= 0`、`max_model_retries >= 0` 是合法语义（0 = 不允许工具/不重试）；`max_turns >= 1`、`deadline_ms >= 1`、`max_identical_failures` 2..10。`SnapshotBudget`、`agent_policy(frozen)`、`AgentPolicy.from_runtime_config` 必须一致，不能用 `or defaults.*` 吞掉 0。
- [ ] 当前 `max_identical_failures` 已经由 `snapshot_policy` 冻结，本需求保留回归测试，不再安排重复实现。
- [ ] 修复真实缺口：
  - 定时 Agentic admission 的 `SnapshotBudget` 必须应用 Agent `runtime_config` 覆盖；预检复用现有构建/校验路径，校验结构、部署配置 `SCHEDULE_MAX_SNAPSHOT_BYTES` 与 hash，返回诊断字节数，但不落 Execution、不做首次 claim 期限收紧。
  - Run 发起的 Task 不再展开 `agent.runtime_config.budget` 原始字典，改为显式携带 `execution_timeout_sec`、`retry_safety`、`run_deadline_at`、`egress_budget`；`retry_safety` 取**所选工具声明**，不取 Agent 混入的同名键。
  - Agentic ASYNC 子 Task 继承父执行的 `TaskExecution.deadline_at` 与快照中的 `execution_timeout_sec`；`retry_safety` 取**所选 Skill 工具声明**，不照抄父任务；子快照构建显式传父冻结超时，不重新请求 Console。
  - Agentic 执行入口只加载一次 `frozen`，同时传给 `load_resume_state()` 与 `skill_runner`；不得在同一次执行里重复解析/哈希完整快照。
  - JOIN 路径受父 Run 截止约束；DETACH 使用独立 Task 期限，不能被父截止改写。
  - Worker `agent_policy(frozen)` 缺预算键必须显式失败，不得 `or AgentPolicy()` 补默认。
- [ ] 新 Run 的 `policy_json` 必须冻结全部 5 个 Agent 叶子；非目标版本/缺键快照按“版本不支持”显式拒绝，不按当前租户值或 schema 默认补写。
- [ ] 定时 Agentic 的 Agent 预算期限不在预检/快照里另存一套：预检复用构建器做结构/大小/hash 校验但不落 Execution、不做期限收紧；**交互式 Run 与首次 claim 共用 contracts 的 `agent_deadline_at(now, deadline_ms, *, ceiling)`**：先比较预算与 `ceiling - now`，仅当预算更短时才做日期加法，否则返回 `ceiling`。交互式 Run 的 ceiling 是 contracts 持有的可表示上界 `MAX_AGENT_DEADLINE_AT`，首次 claim 的 ceiling 是 `TaskExecution.deadline_at`；`10**18` 等合法大值不得溢出或回滚。后续 claim、续跑、模型、工具、结算统一读 `TaskExecution.deadline_at`。排队时间不扣 Agent 预算；若产品要求排队也扣，必须在 Fire 写入同一权威字段并明确声明。
- [ ] 模型调用、工具调用、失败重试、重复失败终止全部走同一套 `agent-core` 规则；Worker 不得另写执行循环或第二套失败判定。
- [ ] **快照版本**：
  - 立即 Task 快照版本从 3 升到 **5**（预算只含 Skill 执行字段）；
  - 定时 Agentic 快照删除重复的 `budget.deadline_at`，版本从 4 升到 **6**；非目标 v4 显式拒绝；`budget.deadline_ms` 只表达冻结时长，`SnapshotBudget` 同时冻结 `execution_timeout_sec` 供子 Skill 继承，`TaskExecution.deadline_at` 是唯一绝对截止；
  - `TaskService` 必须校验入参快照版本，非目标版本拒绝，不得把非目标文档重盖成新版本；Worker 执行入口校验版本列与预算必需键，加载 JSON 后核对 `schema_version`。
  - 定时任务在 `TaskTypeExecutor` 分派前统一核对版本列（v6）；REMINDER / SKILL / AGENTIC 各自加载快照后立即核对 JSON `schema_version` 与版本列，再做本模式校验，非目标版本在产生副作用前拒绝。

**FEAT-03 · 已认可分组精简**（P0，US-01、US-02）

- [ ] `memory` 21 → 12：保留写入开关、新增注入总开关、注入条数/字节、推断注入、任务线索注入、单用户条数、三个 TTL、提炼总开关；召回字节/默认条数、提炼 8 个内部调参下沉部署配置；`max_memory_bytes_per_user` 是租户硬配额，保留。执行侧使用 **22 键的 `MemoryExecutionPolicy`**（12 租户 + 10 部署），不新增 `memory_limits` 子节。
- [ ] `learning` 14 → 1：只保留 `learning_enabled`；删除 7 个无 consumer 字段；其余 6 个检索/评估参数下沉部署配置。
- [ ] `artifact` 3 → 1：只保留 `retention_days`；归档文件数上限与清理批大小下沉部署配置。`max_archive_files` 在 Run 创建边界冻结，`cleanup_batch_size` 在清理操作边界读取。
- [ ] `mcp` 1 → 0：单服务工具数上限下沉部署配置；MCP 连接参数继续由 MCP 页面管理。**整个 `mcp` 分组从 `PlatformSettings` 删除**，不保留空分组。
- [ ] `capacity` 4 → 3：保留租户/用户未结束 Run 上限与队列等待上限；模型等待上限下沉部署配置，并在 Run 创建边界冻结。
- [ ] `webchat` 16 → 8：保留访问/会话 TTL、文本/上传大小、每消息附件数、通知/历史/会话保留；上传暂存、分页、轮询、重连、流重放保留、每入口会话上限下沉部署配置。
- [ ] WebChat 传输配置采用“**活跃流继续、新连接使用新配置**”：配置刷新只影响后续新建连接，已建立的 SSE 流保持原绑定，不因 `transport_revision` 变化强制断开/重连；若变化来自 Gateway Pod 重启，连接随 Pod 断开并由客户端重连策略恢复，不承诺跨进程继续。client-config 响应形状不变。
- [ ] `schedule` 9 → 6：保留配额、最小间隔、每日 Fire/Agentic、并发、合并后的历史保留期；Snapshot 大小上限与确认时效下沉部署配置。
- [ ] `task` 7 → 4：保留默认截止、单次 Skill 超时、最大尝试、批次并发；错过宽限、投递尝试、投递退避下沉部署配置。
- [ ] 批次并发的读取与写入边界分开：保存/恢复时 `batch_max_concurrency` 不得超过当前 `batch_platform_limit`；读取已保存设置时只校验结构、未知键、字段自身值域与跨字段联动，不按新部署上限拒绝整份文档。降低部署上限后，页面仍显示已保存的租户值，新批次实际并发取计划、租户值与部署上限的最小值，不新增查询。
- [ ] 消息 outbox 的投递尝试/退避改读缓存部署配置，不再逐条向 Console 取租户设置；正常投递循环仍需租户 `locale`，保留它实际需要的设置读取。设置接口不可用时 outbox 仍能入队投递。
- [ ] `im` 4 → 2：保留回复进度节拍与单批附件上限；入站静默窗口/最长等待下沉部署配置。
- [ ] `agent` 5 → 5、`auth` 4 → 4、`locale` 2 → 2、`egress` 2 → 2 不变。
- [ ] `model_pool` 5 → 5 不变，单独需求处理。

**FEAT-04 · 完整部署配置与内网/生产取值**（P0，US-02、US-03）

- [ ] `SharedSettings` 新增 **35** 个环境键（不是 42）；字段总数 146 → 181，其中 5 个 Secret、176 个非敏感。
- [ ] `deploy/k8s/base/configmap.yaml` 覆盖**全部 176 个非敏感 `SharedSettings` 键**；Secret 键（数据库/Redis/内部令牌/Webhook 签名/外部断言）只出现在 Secret 模板与 `.env.example` 占位值，不得进 ConfigMap 或配置档案明文。
- [ ] Secret 模板补齐第 5 个键 `GATEWAY_WEBHOOK_CHANNELS`；Secret 键集由 `SharedSettings` 的 `repr=False` 字段唯一派生，不另写硬编码清单。Gateway Deployment（Helm chart 与 base 清单）必须以 `optional: true` 的 `secretKeyRef` 注入该键，不能只在 Secret 模板里存在。
- [ ] **复用生产 Helm 发布链**：5 个服务继续用 `build/helm-build/*` chart + values；不新增 Kustomize Deployment/HPA overlay，不把原始清单铺进 Helm 管理的 namespace。完整 ConfigMap 可以继续生成；副本、资源、HPA 通过现有 Helm values / capacity profile 管理。
- [ ] **集群配置覆盖**：`configmap.overrides.yaml` 只保存有意偏离 `SharedSettings` 默认值的键，生成器用它覆盖默认值并由 schema 补齐其余键。必须保留存储/配置路径（`LOG_DIR`、`ARTIFACT_ROOT`、`WORKSPACE_ROOT`、`SKILL_CACHE_ROOT`、`API_MESSAGES_FILE`）、4 个服务 DNS 与 `GATEWAY_ROUTED_CHANNELS`（启用 Connector 时为 WECOM）；覆盖文件不得复制未偏离默认值的键。
- [ ] 生成的 ConfigMap 不得把服务地址写成 `127.0.0.1`；预检同时核对最终 env 与**按服务**的 volumeMounts：Runtime/Worker 挂 artifacts/workspaces/skill-cache，Console 挂 artifacts/workspaces，Gateway/Connector 只挂 artifacts；不得强制无关服务加卷。启用 Connector 时核对 `GATEWAY_ROUTED_CHANNELS` 路由。
- [ ] 内网 Redis Cluster 的环境值纳入**最终生效值**预检：`REDIS_MODE=cluster`、`REDIS_CLUSTER_SEEDS` 与环境一致、`REDIS_URL` 使用 db 0；沿用现有 patch/Helm values 和 `probe_redis_cluster*.py`，不能只验 base 的 176 键。
- [ ] **发布顺序**：五个 Helm chart 都引用 `muad-common` 但不生成它；必须先把生成的 ConfigMap apply 到目标 namespace，再发布 chart。离线验收用该 ConfigMap 叠加各 Pod 的显式 env 得出最终值。
- [ ] 容量相关值（副本、资源、HPA、并发）必须与锁定的 capacity profile 一致；预检比较 `helm template` 渲染的 Pod env/volumeMounts 与生成的 ConfigMap，并覆盖启用 Connector 的部署。
- [ ] `.env.example`、base ConfigMap、`docs/configuration-profiles.md` 由 `SharedSettings` 默认值 + 显式集群覆盖表生成，CI 使用 `--check` 比对；不得手工维护 176 个键。
- [ ] 新增配置档案文档：逐键列出默认值、内网值、生产值、消费服务、是否敏感、生效边界；与 `.env.example`、`SharedSettings`、ConfigMap 四方一致。
- [ ] 下沉值在本需求中全部有明确归属：35 个新环境键；无“留在代码但没有任何文档”的运营参数；7 个删除字段只作为 code invariant 登记。
- [ ] 环境键缺失时使用 `SharedSettings` 默认并在启动时做一次缺失键汇总 warning；不得回落到平台设置里的旧字段或服务私有默认。
- [ ] 跨字段约束迁入 `SharedSettings` 启动校验：`MEMORY_CONSOLIDATION_LEASE_SEC ≥ MEMORY_CONSOLIDATION_TIMEOUT_SEC + 15`、`IM_INBOUND_BATCH_QUIET_MS < IM_INBOUND_BATCH_MAX_WAIT_MS`、`WEBCHAT_RECONNECT_BASE_MS ≤ WEBCHAT_RECONNECT_CAP_MS` 等。
- [ ] 可选非敏感键（如 `WECOM_WS_URL`、`WECOM_WS_CA_FILE`、`WECOM_MEDIA_MAX_TLS_VERSION`、`SANDBOX_BWRAP_PATH`）在生成配置中统一用空串表示未设置，消费方按未设置处理；不得生成 `null` 字面量。

**FEAT-05 · IM 进度作用域澄清**（P0，US-01、US-04）

- [ ] `im.progress_interval_sec` 保留为租户设置，但只作用于经 IM Gateway 回复的 IM 渠道（当前为企微/远程 Connector 路由渠道）。
- [ ] WebChat 使用 SSE 流式事件与心跳，不读取 `im.progress_interval_sec`；设置页标签/说明必须明确“WebChat 不受此设置影响”，避免管理员误以为能调整网页聊天的进度节拍。
- [ ] `im_progress_updates_per_second` 仍是 IM 状态刷新的服务资源预算，留在环境，不与租户节拍混用。
- [ ] 若后续需要 WebChat 进度节拍，另立需求；本需求不新增 WebChat 等价字段。

**FEAT-06 · 新环境初始化与首轮读写验收**（P0，US-04）

- [ ] 当前开发阶段直接采用目标 schema；**不迁移旧租户设置、不清理旧 Agent 覆盖、不做反向迁移/回滚、不暂停 Fire、不引入维护 Job/advisory lock**。
- [ ] 空库/无 `control.platform_setting` 行时，读取返回 `revision=0` + schema 默认且不落库；首次保存写入 `revision=1` 并写审计。
- [ ] 空库首登沿用现有 `uv run muad-console-admin create-admin --username … --tenant default`；启动时的无账号告警不视为初始化失败。
- [ ] 首次打开设置页、首次保存、读取/恢复本版本产生的历史、创建交互式 Run 与 REMINDER/SKILL/AGENTIC 定时任务全部正常。
- [ ] 未知字段、非目标快照版本、非法快照由现有契约统一拒绝；不提供旧格式兼容解析，也不为旧数据保留发布窗口。
- [ ] `compaction` 目标 schema 恒为 4 项；无需迁移历史，只做目标 schema 回归。
- [ ] `memory.injection_enabled`、`schedule.history_retention_days` 作为目标 schema 字段由默认值/首次保存产生，不做旧值换算。
- [ ] 目标快照版本：立即 Skill v5、定时 Agentic v6；分派入口核对版本列，执行器加载 JSON 后立即核对 `schema_version`，二者不一致或非目标版本都在产生副作用前拒绝；已加载 frozen 传给 `load_resume_state()`/`skill_runner`，同一执行不重复解析/哈希。

**FEAT-07 · Console、词条与文档同步**（P0，US-04）

- [ ] Console 设置目录按新 schema 派生；catalog 为 14 个分组 / 59 个叶子；设置页实际渲染 13 个分组 / 57 个叶子；`egress` 2 项留在独立 `/egress` 页面；`mcp` 分组不存在。
- [ ] 页面不再出现被删字段；分组标签与单位保持完整；不得用“高级设置”折叠隐藏已删除字段。
- [ ] `im.progress_interval_sec` 的标签改为“IM 回复进度节拍”，说明中写明只对 IM 渠道生效。
- [ ] 删除对应 i18n 键（含 `settings.group.mcp`、被删字段词条）；新增 `memory.injection_enabled`、`schedule.history_retention_days` 词条；环境键说明进入配置档案文档而不是设置页。
- [ ] `docs/configuration-inventory.csv` / `docs/configuration-inventory.md` 重新生成；`python-constant` 行按 AST 对齐，新增 35 个 `shared-setting` 行、2 个新字段 `policy-field` 行，44 个下沉/删除字段从 `policy-field` 移除（37 下沉 + 7 删除）；7 个删除字段的代码默认值登记为 code invariant（配置清单/所有权矩阵）。
- [ ] 设置页契约测试断言每个分组的**精确字段集合**、catalog 59、页面 57、`mcp` 不存在、`egress` 不在设置页导航，防止“前端隐藏、schema 还在”。

**FEAT-08 · 守卫与回归**（P0，US-04）

- [ ] 每个保留字段至少有一个 consumer 测试或 API 契约测试；每个下沉字段必须有真实生产 consumer、默认值等价测试和边界测试；7 个删除字段必须有“字段不存在 + code invariant 行为不变”测试。
- [ ] 配置契约测试覆盖：`SharedSettings` 字段集 == `.env.example` 键集；默认值 + `configmap.overrides.yaml` 生成的 ConfigMap == 全部 176 个非敏感键；五个 chart 引用 `muad-common` 且不生成它；`helm template` 的 Pod env/volumeMounts 与生成值一致；Gateway 以 `secretKeyRef` 注入可选 `GATEWAY_WEBHOOK_CHANNELS`；Secret 键不出现在 ConfigMap；5 个 Secret 键都出现在 Secret 模板；内网/生产 Helm values 的值能通过 `SharedSettings` 校验。
- [ ] Agent 统一预算测试覆盖：交互式 Run 与定时 Agentic 冻结的 5 个叶子一致；定时 AGENTIC 父快照冻结非默认 `execution_timeout_sec`；Run 发起的 Skill Task 与 Agentic ASYNC 子 Task 只冻结 `execution_timeout_sec` / `deadline_at` / `retry_safety` / `egress_budget`，子 Task 在租户设置变更后仍取父冻结超时；0 值（工具调用/模型重试）不再被默认值吞掉；首次 claim 在同一事务收紧 `TaskExecution.deadline_at`，第二次 claim/续接/租约回收不放宽；坏快照只领取一次、终态保留原错误码且不卡队头；`load_resume_state` 复用已加载 frozen；claim SQL 次数/p95/p99 不退化；父任务可重试而子工具不可重试时按工具声明结算；JOIN / DETACH 两条期限路径正确。
- [ ] 定时快照版本测试覆盖 REMINDER / SKILL / AGENTIC 三种模式：合法 v6 均执行；仅 AGENTIC 校验 5 项 Agent 预算，REMINDER/SKILL 不要求该预算；版本列与 JSON `schema_version` 不一致、非目标版本均在产生副作用前拒绝；REMINDER 不解析完整 Agentic 快照。
- [ ] Agentic 快照加载测试：执行入口只加载一次 `frozen`，`load_resume_state` 与 `skill_runner` 复用；完整快照解析/哈希次数按执行计量，不重复。

- [ ] 初始化测试覆盖：空库无 `platform_setting` 行时读取 revision=0 默认且不落库；首次保存 revision=1 + 审计；读取/恢复本版本历史；新 Run 与三种定时任务准入成功。
- [ ] 部署配置测试覆盖：`configmap.overrides.yaml` 只含 10 个有意偏离键；默认值 + overrides 生成 176 键 ConfigMap；五个 chart 引用 `muad-common` 且不生成它；Pod 最终 env、按服务 volumeMounts、内网 Redis cluster/seeds/DB 0 与 Connector 渠道路由一致。
- [ ] 批次并发边界测试覆盖：保存/恢复超部署上限被拒；降低部署上限后读取已保存设置成功；新批次实际并发取三者最小值，不新增查询。
- [ ] 首次 claim 测试覆盖：同一租户 `deadline_ms=10**18` 分别创建交互式 Run 与定时 AGENTIC，两条路径都不触发日期溢出或事务回滚；交互式不早于 `MAX_AGENT_DEADLINE_AT`，定时保留原 task deadline；后续任务可继续领取。
- [ ] 预检测试覆盖：超限/结构错误在 Draft preflight 或恢复调度边界返回 `SNAPSHOT_TOO_LARGE`/`SCHEMA_INCOMPATIBLE`，返回 `snapshot_bytes`/hash，不落 Execution；合法边界快照仍可通过。
- [ ] 性能守卫：设置读取/保存 SQL 条数不增加；热点模块与 Worker 请求依赖不得出现 `SharedSettings()` 构造；执行期不得读环境变量；`process_settings` 缓存命中；`policy_json` 不新增重复执行策略子节；`injection_enabled=false` 在 Console 候选查询/Worker 渲染前短路；消息 outbox 每条投递对 Console 设置接口调用为 **0**，设置接口不可用时仍可入队；补 Console、Run/Fire/Task、WebChat/IM/记忆/清理的同负载基线与候选对比；先锁成功完成率/超时率，再比较成功请求吞吐、p95/p99、SQL 次数与完整快照加载次数。
- [ ] 需求字段/环境映射清单随任务文档维护；本需求不新增 inventory 自测。测试集中覆盖真实行为：零值预算、快照版本拒绝、首轮保存/初始化、工具 `retry_safety`、Console 记忆候选短路、完整快照加载次数；TASK/测试/场景声明留在任务文档。
- [ ] `tests/test_configuration_convergence.py` 改写成“租户策略 / 部署配置 / code invariant”所有权矩阵，不再保留旧的“这些键永远不能回环境”的静态清单。

**FEAT-09 · 真实用户场景验收**（P0，US-06）

- [ ] 验收分两层：dev/CI 只用 fake MSSP/MSSW 做契约、初始化和 UI 回归，明确不作为“真实感受”验收；内网/UAT 必须接真实 MSSP/MSSW、真实模型、真实企微和真实用户数据跑完整旅程。
- [ ] 内网/UAT 的用户面配置必须与生产一致：Agent 执行预算、记忆/学习、IM/WebChat、定时调度、平台通道、模型接入、功能开关等；基础设施配置（Redis seed、副本数、资源上限、容量 profile、Secret）可以按环境不同。
- [ ] 配置档案增加 `user-facing` / `infrastructure` 分类；`user-facing` 键在内网与生产之间默认必须一致，差异必须进入显式 allowlist 并写明原因。
- [ ] 租户级平台设置提供 production-like 基线（`deploy/profiles/platform-settings.production-like.json`），由 schema 校验；内网/UAT 与生产按同一份基线配置，验收记录保留实际值 diff。
- [ ] 真实场景验收至少覆盖：MSSP/MSSW 登录与入口绑定、流式对话、停止、上传/下载、历史/通知、企微回复进度、后台 Agentic/Skill 任务、Agent 上限调整后的新 Run/新任务。
- [ ] 在已有 UAT 更新 `EXTERNAL_ASSERTION_PLATFORMS_JSON` 后，重启 Console、Gateway 与 Runtime；Runtime 的历史查询通道白名单也是启动期读取，漏重启会返回 422。
- [ ] 验收证据记录 run id、平台请求 id、页面截图、关键日志与生效配置；不得记录 Secret 明文。
- [ ] 生产发布门禁：没有内网/UAT 真实场景验收记录，不得把“dev 通过”当成上线依据。

### 4.2 边缘情况

| 场景 | 预期行为 |
|------|----------|
| 空库无 `platform_setting` 行 | 读取 revision=0 + schema 默认且不落库；首次保存 revision=1 |
| 首次保存 | 写入目标 schema + 审计；不产生旧字段/旧快照 |
| `memory.injection_enabled=false` | 自动注入路径停止；显式召回仍可用 |
| `schedule.history_retention_days` | 目标 schema 默认/首次保存生效；清理不提前删除 |
| 非目标 revision/快照版本 | 现有契约拒绝；不静默补默认、不做旧格式兼容 |
| 旧 Run/Task 快照恢复 | 显式“schema 过旧/版本不支持”；不做双读、不补默认 |
| 功能关闭（如 learning） | 只保留总开关；删除的 7 个字段不出现，代码不变量继续生效；6 个下沉参数由部署配置默认值生效 |
| 环境键缺失 | 启动时用代码默认并做一次缺失键汇总 warning；不得回落到平台设置里的旧字段 |
| 内网/生产 Helm values 漏键 | 配置契约测试失败；不得靠代码默认发布 |
| 前端仍请求旧字段 | API 目录不再返回；保存按未知键拒绝；前端契约测试变红；不做旧客户端兼容分支 |
| 首次保存失败 | 事务回滚；库仍为空或保持前一 revision |
| 压缩分组 | 目标 schema 恒为 4 项；只做回归 |
| 管理员想调 WebChat 进度 | 设置页明确提示 WebChat 使用 SSE，不受 `im.progress_interval_sec` 影响 |
| 设置页与 catalog 数量不一致 | catalog 59；设置页 57；egress 独立页面 2；测试分别断言 |
| 内网/UAT 真实 MSSP/MSSW 暂时不可达 | 真实场景验收标记 blocked，不得用 dev fake 平台结果替代；修复后重跑并记录 |

## 5. 非功能需求

| 指标ID | 类型 | 要求 |
|--------|------|------|
| NFR-PERF-01 | 性能 | 设置读取与保存路径不新增每请求 DB 查询；部署配置在进程启动时读取并缓存，执行期不读环境变量；热点路径禁止构造 `SharedSettings()`；`policy_json` 不新增重复执行策略子节。发布验收必须在全新 schema 上灌入同一数据规模，用同一部署资源/并发对比基线与候选版本：先锁成功完成率与超时率，再比较成功请求的 Console 读取/保存/历史、Run 创建/Fire 准入/Task 续跑、WebChat/IM/记忆/清理的 HTTP/SQL 次数、响应/快照字节、p95/p99、队列等待与吞吐；立即 v5 与定时 v6 快照分别计量并覆盖上限边界样本；CI 锁请求次数、SQL 次数、`SharedSettings` 构造次数、快照字节、完整快照加载次数、outbox 设置调用次数，延迟/CPU/吞吐用多轮同负载对比，稳定退化阻止发布 |
| NFR-REL-01 | 可用性 | 首次保存/初始化事务原子；失败不留下半写文档；设置读取 fail-closed 且可定位 |
| NFR-SEC-01 | 安全 | 删除/下沉不影响 auth、egress、配额、密钥边界；5 个 Secret 键不得进入 ConfigMap 或配置档案明文 |
| NFR-TEST-01 | 可验证性 | 字段分类、页面字段集、执行策略键集、初始化/首次保存、consumer 默认值、配置档案均可机检 |
| NFR-COMPAT-01 | 兼容性 | 本需求不做旧字段兼容解析、不做旧快照补默认、不做旧客户端兼容分支；当前开发阶段直接采用目标 schema，无旧数据迁移/回滚要求 |
| NFR-PARITY-01 | 环境一致性 | 内网/UAT 与生产的 `user-facing` 配置默认必须一致；基础设施配置允许显式差异；真实平台验收必须在内网/UAT 执行 |

## 6. 范围与边界

| 类别 | 内容 |
|------|------|
| **范围（In Scope）** | `agent` 5 项保留与统一预算；`task`/`memory`/`learning`/`artifact`/`im`/`mcp`/`capacity`/`webchat`/`schedule` 的精简；35 个新环境键与完整 ConfigMap/内网/生产 Helm values；`user-facing`/`infrastructure` 配置分层与 parity 检查；内网/UAT 真实 MSSP/MSSW 场景验收；新环境初始化/首轮读写；Console catalog/i18n/docs/tests |
| **非范围（Out of Scope）** | `compaction` 分组（已由 `conversation-context-retention` 完成，本需求只做回归）；`model_pool` 调度（单独讨论）；`auth`、`locale`、`egress` 的保留字段；前端页面重构为多级导航/展示分区；新增“高级设置”折叠层；给无 consumer 的 learning 字段补接线；dev 环境真实平台接入（dev 使用 fake 平台） |
| **前置假设** | `compaction` 目标 schema 为 4 个字段；开发库可清空/重建；当前无旧业务数据需要保留；生产容量值来自锁定的 capacity profile；内网/UAT 具备真实 MSSP/MSSW 网络与凭据 |
| **已对齐的决策** | Agent 5 项全保留；后台 Agentic 与交互式 Run 共用 Agent 预算；租户控制/冻结执行策略/操作边界部署配置三层分离；learning 7 个死字段删除而不是下沉；mcp 分组删除；IM 进度只作用于 IM 渠道；模型池单独处理 |

## 7. 依赖与风险

**依赖**：`platform_settings.py` schema、`SharedSettings` / `.env.example`、`build/helm-build` Helm charts/values 与 ConfigMap、Console 设置目录与前端页面、Agent `runtime_config_json`、`control.platform_setting` 版本表、i18n、配置清单与测试。

| 风险ID | 描述 | 影响 | 缓解方案 |
|--------|------|------|---------|
| RISK-01 | 下沉字段默认值与平台默认不一致 | 行为变化 | 逐字段记录当前有效默认并作为环境默认；加等价测试；`verification` 等死字段直接删除，不再保留错误默认 |
| RISK-02 | 遗漏 consumer 或测试 | 运行时读不到字段/静默降级 | 字段表 + 全仓 grep + consumer 测试 + 配置清单 |
| RISK-03 | 空库初始化/首次保存错误 | 设置页或新 Run/任务准入失败 | 真实 PG 初始化测试；revision=0/1 契约测试 |
| RISK-04 | 配置档案与代码默认漂移 | 内网/生产行为不一致 | `SharedSettings` 单一默认源 + 生成脚本 + 配置契约测试 + 渲染清单比对 |
| RISK-05 | 35 个新环境键造成运维负担 | 漏配/误配 | base 全量键 + Helm values 只写差异 + 配置档案逐键说明 + 启动缺失键汇总 |
| RISK-06 | Agent 预算冻结缺口 | 后台任务使用默认值而非租户值 | 交互式 Run/定时 Agentic 五叶冻结 + 立即 Skill 子 Task 边界测试 + 缺键失败 |
| RISK-07 | 生成 ConfigMap 丢失集群 overrides（服务地址/存储路径/渠道路由） | Pod 连 127.0.0.1、绕过共享卷或失去企微路由 | overrides 文件 + 最终 env/volumeMounts/渠道路由校验 |
| RISK-08 | 内网/UAT 与生产用户面配置漂移 | 内网测试通过但生产体验不同 | `user-facing` 键 parity 检查；差异 allowlist + 原因 |
| RISK-09 | 真实 MSSP/MSSW 凭据或网络不可用 | 真实场景验收阻塞，退回 dev 假平台导致误判 | 提前申请联调窗口与 Secret；blocked 场景明确记录，不以 fake 结果替代 |
| RISK-10 | 旧配置收敛方向回退未登记 | 现有测试/所有权矩阵冲突 | 改写 `test_configuration_convergence.py`；Spec Delta 明确 |
| RISK-11 | 删除的 learning 字段被重新加回 | 又出现假配置 | 配置清单/所有权矩阵标记 code invariant；consumer 测试断言字段不存在且行为不变 |
| RISK-12 | 重复解析/哈希完整快照 | 执行 CPU/延迟退化 | Agentic 入口 frozen 传给 skill_runner；快照加载次数门禁 |
| RISK-13 | 性能只比较字段数/SQL 条数 | 端到端退化未被发现 | 同负载基线与候选对比；CI 锁确定性指标，稳定退化阻止发布 |

## 8. Existing Spec Constraints

| Spec/Rule | 对本需求的约束 | 状态 |
|-----------|----------------|------|
| `api/harness-api#RULE-api-001` | 设置字段校验错误走统一封套与错误码，文案只来自配置 → FEAT-01/07 | applied |
| `persistence/harness-data#RULE-data-001` | 平台设置版本表追加行、审计与 JSONB 约束；首次保存/恢复本版本历史 → FEAT-06 | applied |
| `frontend/harness-frontend` | 设置页只通过契约访问 API，不写死字段清单 → FEAT-07 | applied |
| `ui/harness-ui` | 设置页字段/分组展示与错误定位沿用现有组件；egress 保持独立页面 → FEAT-07 | applied |
| `i18n/harness-i18n` | 词条增删同步 zh-CN/en-US，禁止硬编码文案 → FEAT-07 | applied |
| `memory/harness-memory#RULE-memory-006` | 新 Run/job 冻结完整 memory 执行策略；本需求用 22 键 `MemoryExecutionPolicy` 满足，不用 live env | applied |
| `snapshot/harness-snapshot#RULE-snapshot-001` | 交互式 Run/定时 Agentic 冻结 Agent 五叶；立即 Skill Task 只冻结 timeout/deadline/retry_safety/egress；定时 v6 删除 `budget.deadline_at`，分派前覆盖 REMINDER/SKILL/AGENTIC 三模式；首次 claim 收紧 `TaskExecution.deadline_at`，恢复沿用原期限；memory 执行策略完整；快照大小上限由部署配置提供；入口核对版本列与 JSON `schema_version`，已加载 frozen 复用；缺键/非目标版本拒绝 → FEAT-02/06 | **需要 Delta** |
| `worker/harness-worker` | 首次 claim 在同一事务确定唯一绝对截止；坏快照确定性失败且不卡队头；分派入口核对版本列、执行器加载 JSON 后核对 `schema_version`，frozen 复用；Task 投递/调度默认值从设置项迁到部署配置；验收注入键同步 → FEAT-03/04/06 | **需要 Delta** |
| `im/harness-im#RULE-010` | 入站批次行为不变；租户附件上限与部署批量窗口拆分；进度节拍只作用于 IM 渠道 → FEAT-03/05 | **需要 Delta** |
| `mcp/harness-mcp` | `max_tools_per_server` 从平台设置迁到部署配置；MCP 连接参数仍在 MCP 页面 → FEAT-03/04 | **需要 Delta** |
| `test/harness-test` | 配置清单重生成、真实 PG 初始化测试、验收注入键；需求 inventory 不再强制，证据由任务文档 + 现有配置 inventory + 行为测试共同提供 → FEAT-06/08 | **需要 Delta** |
| `arch/harness-arch#RULE-arch-001` | 四个部署单元边界不变；配置注入不建立第五个业务服务 → FEAT-04 | applied |

## 9. 评审反馈闭环

| 反馈 | 处理 |
|---|---|
| Agent 执行 5 项都要保留；内网真实任务一直触发上限 | `agent` 5 → 5 全保留；不再重复修已完成的 `max_identical_failures` 冻结；修复定时 admission Agent 覆盖、Run 发起 Task、ASYNC 子 Task、Worker fallback 四个真实缺口 |
| 后台任务执行 Skill 配置要与 Agent 执行统一，工具/模型都走一套 agent-core | 交互式 Run 与定时 Agentic 由同一 `AgentPolicy` 构建并冻结 5 项；Run 发起的 Task 与 ASYNC 子 Task 只冻结 Skill 执行字段，不复制 5 项 Agent 预算；直接 Skill 任务只保留子进程超时；Worker 不保留第二套默认 |
| 记忆/学习/产物/MCP/容量/网页聊天/定时调度精简方案认可；代码固定值要有一版生产配置，ConfigMap 要最全，并区分内网/生产 | 35 个环境键（37 个下沉字段中，schedule 的 2 个历史保留期合并为租户字段）全部改为部署配置；base ConfigMap 覆盖全部 176 个非敏感键；新增内网/生产 Helm values 与逐键配置档案；不再把运营参数藏在代码 |
| IM 进度是否只管企微、不涉及 WebChat | 确认 `im.progress_interval_sec` 只作用于 IM Gateway 回复生命周期（当前企微）；WebChat 走 SSE，不读取它；保留字段但改标签/说明，避免误导 |
| 模型池调度单独讨论，后续重新优化模型接入 | `model_pool` 5 项维持现状，移出本需求范围 |
| 内网/生产配置是否一样；dev 连不上真实 MSSP/MSSW，无法给出真实感受 | 用户面配置（Agent 预算、记忆/学习、IM/WebChat、调度、平台通道、模型、开关）内网与生产必须一致；基础设施配置允许不同；真实场景验收必须在内网/UAT 接真实 MSSP/MSSW 执行，dev 只做 fake 契约回归 |
| 复核发现“保留旧快照形状/给死字段加 env”不是最优 | 改为显式执行策略类型；learning 7 个无 consumer 字段删除并登记 code invariant；非目标快照版本/非法快照严格拒绝；无旧数据迁移；前端不做展示分区 |
| ConfigMap 只保服务地址，存储路径/渠道路由可能丢失 | 改为“默认值 + 当前 base 10 个语义 overrides”；预检最终 env、volumeMounts、存储路径与 Connector 路由；先 apply `muad-common` 再 Helm |
| 降低部署上限后 B-03B 读取失败 | Console/Worker 读取用 persisted parser；保存/恢复严格；新批次取计划/租户/部署最小值 |
| `deadline_ms=10**18` 可能溢出 | 首次 claim 先比较预算与剩余期限，仅必要时做日期加法；加入合法大值边界测试 |
| 立即 Skill 冻结要求/SSE 验收混淆重启 | 反馈表与 FEAT-02 对齐；v6 五项预算只要求 AGENTIC；SSE 拆配置刷新与 Pod 重启恢复 |
| 内网 Redis Cluster 可能漏发 | 最终生效值预检纳入 mode/seeds/DB 0，并跑现有探针 |
| 交互式 Run 仍可能溢出 | 与 claim 共用 `agent_deadline_at`，以 contracts 可表示上界收口 |
| v6 父快照漏子 Skill 超时 | 父预算冻结 `execution_timeout_sec`，子快照显式继承，不回读 Console |
| 按 Pod 强制三卷 / Gateway 缺 webhook Secret / Runtime 漏重启 | 按服务核对挂载；Gateway 增加可选 `secretKeyRef`；更新外部平台 Secret 后重启 Runtime |
| outbox 每消息取 Console 设置 | 改读缓存部署配置；断言每条投递设置调用为 0，设置不可用仍可入队 |

---

*文档结束*
