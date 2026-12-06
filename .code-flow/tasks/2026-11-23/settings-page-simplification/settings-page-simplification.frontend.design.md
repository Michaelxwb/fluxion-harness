---
design_template: frontend
---
# 系统设置页精简：Console 前端设计

> v0.10 · 2026-12-03 · 待评审 · FEAT-01、FEAT-03、FEAT-05、FEAT-07

## 入口与页面

不新增页面、不改路由、不新增展示分区。继续使用「系统设置」单页和现有单面板分组导航；字段由后端设置目录（dataclass 派生）自动渲染。前端只负责：

- 分组导航顺序与当前分组展示；
- 字段词条、单位、范围与说明；
- 保存错误落到字段；
- 契约测试断言“页面字段集 = 后端页面字段集”。

**不采用**“前端隐藏字段”：隐藏字段仍然存在 schema、consumer、i18n 与测试里，管理员既看不到也排查不了。字段必须从后端 schema 与页面同时消失。

**不做 7 个展示分区**：PRD 已把“前端页面重构为多级导航/展示分区”列为非范围；现有单面板分组导航保持不变。`egress` 继续在独立 `/egress` 页面维护，不出现在设置页导航。

`settings-page-simplification.prototype.html` 已同步到 v0.10：精简方案按**设置页口径 13 组 / 57 项**导航与计数，`egress` 2 项不进入设置页；页脚仍标注 catalog 59 / 设置页 57。字段集以本文和后端 catalog 为准。

## 页面结构

- catalog：**14 个分组 / 59 个叶子**（含 `compaction` 4、`egress` 2）。
- 设置页实际渲染：**13 个分组 / 57 个叶子**（`egress` 2 项在 `/egress`）。
- `mcp` 分组已从 schema 删除，不再出现在 catalog、导航或页面。
- 分组顺序沿用后端返回顺序；不在前端写死分组或字段清单。

| 设置页分组 | 字段数 |
|---|---:|
| 上下文压缩 `compaction` | 4 |
| Agent 执行 `agent` | 5 |
| 后台任务 `task` | 4 |
| 记忆 `memory` | 12 |
| 学习 `learning` | 1 |
| 产物 `artifact` | 1 |
| 认证策略 `auth` | 4 |
| 默认区域 `locale` | 2 |
| IM 进度 `im` | 2 |
| 并发容量 `capacity` | 3 |
| 模型池调度 `model_pool` | 5 |
| 网页聊天 `webchat` | 8 |
| 定时调度 `schedule` | 6 |
| **设置页合计** | **57** |
| 独立页面 `egress` | 2 |
| **catalog 合计** | **59** |

`compaction` 的 4 个字段来自 `conversation-context-retention`；本需求不重复定义其词条。

## 字段与词条

### 删除/下沉的字段与词条

| 分组 | 删除/下沉的字段 | 删除的词条 |
|---|---|---|
| `task` | `misfire_grace_sec`、`delivery_max_attempts`、`delivery_backoff_base_sec` | 对应 `settings.field.task.*` |
| `memory` | `max_recall_bytes`、`recall_default_limit`、`consolidation_min_user_messages`、`consolidation_max_input_bytes`、`consolidation_max_output_tokens`、`consolidation_timeout_sec`、`consolidation_max_candidates`、`consolidation_max_attempts`、`consolidation_retry_delay_sec`、`consolidation_lease_sec` | 对应 `settings.field.memory.*` |
| `learning` | **删除 7 个**：`signal_detection_enabled`、`experience_min_success_runs`、`experience_auto_activate`、`experience_trial_runs`、`experience_trial_max_regression`、`verification_max_attempts`、`eval_max_items_per_case`；**下沉 6 个**：`retrieval_min_score`、`retrieval_preference_items`、`retrieval_preference_bytes`、`eval_min_improvement`、`eval_min_cases`、`eval_max_cases` | 对应 `settings.field.learning.*` |
| `artifact` | `max_archive_files`、`cleanup_batch_size` | 对应 `settings.field.artifact.*` |
| `im` | `inbound_batch_quiet_ms`、`inbound_batch_max_wait_ms` | 对应 `settings.field.im.*` |
| `mcp` | `max_tools_per_server` | `settings.field.mcp.max_tools_per_server`；整个 `settings.group.mcp` 一并删除 |
| `capacity` | `model_wait_timeout_sec` | `settings.field.capacity.model_wait_timeout_sec` |
| `webchat` | `upload_staging_ttl_sec`、`history_page_size`、`notification_poll_sec`、`reconnect_base_ms`、`reconnect_cap_ms`、`reconnect_max_attempts`、`stream_replay_retention_hours`、`max_conversations_per_entry` | 对应 `settings.field.webchat.*` |
| `schedule` | `max_fire_history_days`、`max_execution_history_days`、`max_snapshot_bytes`、`confirmation_ttl_sec` | 对应 `settings.field.schedule.*` |

`learning` 删除的 7 个字段不再有环境变量或替代字段；它们的代码默认值登记为 code invariant，不在设置页出现。

### 新增字段的词条

- `memory.injection_enabled`：「自动注入记忆」总开关；说明写“关闭后停止自动注入记忆与任务线索；显式召回工具仍可用”。
- `schedule.history_retention_days`：「调度历史保留期」；说明写“触发记录和执行历史共享保留期；在途执行与待投递记录受保护”。

### 保留字段的词条与展示

- `agent` 5 项全部保留；词条不变，并明确“交互式 Run 与后台 Agentic 任务共用这份执行预算”。
- `auth`、`locale`、`egress`、`model_pool` 的词条不变。
- `task` 只保留：`default_deadline_hours`、`execution_timeout_sec`、`max_attempts`、`batch_max_concurrency`。`execution_timeout_sec` 说明写“直接 Skill 任务的单次子进程超时；Agentic 执行使用 Agent 执行预算”。
- `memory` 只保留：写入开关、注入总开关、注入条数/字节、推断注入、任务线索注入、单用户条数、单用户总字节硬配额、三个 TTL、consolidation 开关。
- `learning` 只保留：`learning_enabled`。
- `artifact` 只保留：`retention_days`。
- `im` 只保留：`progress_interval_sec`、`inbound_batch_max_attachments`。
- `capacity` 只保留：租户/用户未结束 Run 上限、队列等待上限。
- `webchat` 只保留：访问/会话 TTL、文本/上传大小、每消息上传数、通知保留、历史保留、会话保留。
- `schedule` 只保留：配额、最小间隔、每日 Fire/Agentic、并发、历史保留期。
- `model_pool` 5 项维持现状，本需求不改。

### IM 进度的作用域说明

`im.progress_interval_sec` 的标签改为 **「IM 回复进度节拍」**，说明写：

> 仅对经 IM Gateway 回复的 IM 渠道（当前为企微/远程 Connector 路由渠道）生效。WebChat 使用 SSE 流式事件与心跳，不受此设置影响。

不得把该字段描述成“所有聊天入口的进度节拍”。若后续需要 WebChat 进度节拍，另立需求。

### 分组说明

每个分组保留一行说明，明确“这里是租户策略”；被下沉的技术参数不再显示，运维通过部署配置档案管理。不得用“高级设置”折叠隐藏已删除字段。

## 交互流程

### 加载

1. 进入设置页，调用设置目录 API，拿到 `groups`、`revision`、`readonly_notes`。
2. 导航渲染 `groups` 中除 `egress` 外的全部分组；`mcp` 已不存在，不需要“空组过滤”逻辑。
3. 默认选中第一个分组；保存失败时按字段路径定位到所属分组并切换。
4. loading / empty / error / success 四态沿用现有实现；错误态不渲染任何分组值。

### 保存

1. 保存携带当前 `revision`；后端版本冲突时显示冲突提示并允许重新加载。
2. 旧字段被提交时后端按未知键拒绝；前端把错误按字段路径落到控件；无法定位的错误显示可见提示。
3. 不新增“旧字段兼容”分支；不在前端维护 removed-key 清单。
4. 保存成功后更新 revision 与审计展示。

### 版本历史与恢复

1. 版本历史继续展示 revision、时间、操作者、`changed_keys`。
2. 非目标 revision 恢复时，后端返回统一校验错误（400）；前端显示“该版本包含已废弃字段，无法恢复”，不静默恢复、不自动补默认。
3. 不新增“schema 过旧”专用 API 或前端状态。

### WebChat

- `history_page_size`、`notification_poll_sec`、`reconnect_*` 从设置页移除，但 client-config 响应形状不变，值来自后端 `SharedSettings`；WebChat 前端不需要改类型或逻辑。
- `settings_revision` 仍表示租户设置版本；`transport_revision` 会因 reconnect/SSE env 值变化而变化。语义统一为“**配置刷新后活跃流继续、新连接使用新配置**”：已建立的 SSE 流保持原绑定，不因配置刷新强制断开/重连；下一次新建连接才使用新值。同一页面先成功刷新 client-config，之后新建订阅才绑定新值；不为每次建连新增配置请求。若变化来自 Gateway Pod 重启，连接会随 Pod 断开，由客户端按现有重连策略恢复，不承诺跨进程继续。
- `history_page_size` / `notification_poll_sec` 不参与传输绑定；每次 client-config 请求拿到当前值即可。
- 设置页不再显示这些项。

### IM 入站批次

- IM 入站静默窗口/最长等待从设置页移除；Connector/Gateway 用共享环境值。
- 设置页保留回复进度与单批附件上限；IM 进度说明明确不影响 WebChat。

### Egress

- 设置页导航不包含 `egress`；`/egress` 页面继续使用 `EgressRulesEditor` 维护规则。
- 本需求不改变 egress 字段、编辑器或交互。

### MCP

- 设置页不再有 `mcp` 分组；MCP 连接参数继续在 MCP 页面维护。
- 单服务工具数上限不再显示；由部署配置 `MCP_MAX_TOOLS_PER_SERVER` 控制。

## 校验与错误

- 保留字段的 min/max/unit 继续由后端目录下发；前端不写死范围。
- 旧字段被提交时按未知键拒绝，错误按字段路径落到控件；不新增前端兼容分支。
- 删除字段不产生空的表单行；`mcp` 不存在，不需要空组过滤。
- `egress` 不在设置页导航，但字段错误仍按现有路径映射到独立页面。

## 审计与可观测

- 设置保存审计的 `changed_keys` 只包含目标字段；首次保存 `revision=1` 的审计可在 Console 版本历史中看到。
- 非目标 revision（含已废弃字段）恢复时前端显示后端返回的校验错误，不静默恢复；新环境不会产生这类 revision。
- 精简后设置页可访问字段总数从 99 降到 57（catalog 从 101 降到 59）；首屏仍只挂载当前分组（默认 `compaction` 4 项），不因精简改变首屏挂载机制。可在组件测试中分别断言“可访问总数”和“首屏分组字段数”。

## 验收与测试

- 真实用户场景验收在**内网/UAT**执行：接真实 MSSP/MSSW、真实模型、真实企微；dev/local 只用 fake 平台做契约与 UI 回归，不作为“真实感受”验收。
- 内网/UAT 的 `user-facing` 配置必须与生产一致；基础设施配置允许不同。
- 人工场景见 `settings-page-simplification.scenarios.md` 的 S-01、S-02、S-03、S-04、S-05、S-06、E-01、E-02、E-03、E-04、E-05、E-06、E-07、E-08、B-01、B-02、B-03A、B-03B、B-04、B-05、B-06、P-01、R-01、R-02。
- 前端契约测试：
  - catalog 59 叶 / 14 组；
  - 设置页 57 叶 / 13 组；
  - 每个分组精确字段集（不允许“多一个隐藏字段”）；
  - `mcp` 分组不在 catalog、不在导航、不在 DOM；
  - `egress` 不在设置页导航，`/egress` 页面仍可用；
  - 被删字段不在 DOM、不在 catalog、不在 i18n；
  - WebChat client-config 仍返回分页/轮询/重连字段，值来源分别为租户设置与部署配置；
  - IM 进度字段带“仅 IM 渠道”说明；
  - 保存错误仍落到保留字段；
  - 非目标 revision 恢复错误可见。
- i18n 同步 `zh-CN` / `en-US`，删除被删字段词条与 `settings.group.mcp`，新增 `schedule.history_retention_days` 与 `memory.injection_enabled` 词条。

## 发布

前端产物随 Console 镜像发布。发布后：

1. 打开系统设置，确认 13 个分组、57 个字段、无被删字段、无 MCP 分组；
2. 打开 `/egress`，确认 egress 规则编辑器仍可用；
3. 保存一个保留字段并刷新；
4. 打开 WebChat，确认历史分页、通知轮询、重连参数仍按后端配置工作；同一页面刷新 client-config 后新流用新值，活跃流不被强制重连；
5. 打开非目标 revision 恢复，确认校验错误可见；
6. 检查 IM 进度字段说明，确认不会误导为 WebChat 节拍。
