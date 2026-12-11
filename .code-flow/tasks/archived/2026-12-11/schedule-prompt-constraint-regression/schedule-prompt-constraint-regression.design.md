---
design_template: lite
requirement: schedule-prompt-constraint-regression
status: draft
---

# 定时任务创建保留多轮对话中的列约束 · 后端设计

## 1. 问题与范围

现有 Worker 测试将完整列约束直接写入 `TaskExecution.input_json`，只验证执行端透传。本次 P2 的缺口在 `FEAT-01` 的创建入口。测试必须能识别模型收到的约束提示被撤回，并用一次真实模型场景验证模型生成的草稿内容。范围限于 `draft_schedule` 创建 `AGENT_TURN` 的回归和验收。[需求](schedule-prompt-constraint-regression.prd.md)

## 2. 设计

| 边界 | 验证方式 |
|---|---|
| Runtime 向模型发布的工具定义 | 在 `tests/agent_runtime/test_scheduled_v2_intent_tools.py` 复用 `_registry` 装配真实 `BackgroundTaskToolSet`。从 `ToolRegistry.model_tools()` 找到 `draft_schedule`，检查 `payload.prompt.description` 明确要求提示能独立执行，并沿用前序对话中已确认的约束，包括列约束。断言关键短语，允许调整无关文案。 |
| 模型生成的真实草稿 | 在隔离的测试环境，用真实 WebChat 和配置好的模型执行 S-01。Worker 的 AGENT_TURN 草稿预览将已保存的 `payload.prompt` 放在「执行内容」，可直接对照多轮约束。以系统生成的预览为证据。 |
| Worker 执行输入 | 保留 `tests/agent_worker/test_scheduled_agent_turn.py` 的列约束透传用例，继续检查已保存的提示能进入执行时的模型输入。 |

使用工作区现有的 `payload.prompt` 工具描述作为待验证改动。新增自动化回归从注册后的定义读取提示，与 `AgentRunner` 取工具定义的入口一致。草稿预览复用 `draft_what` 及聊天预览消息。现有确认权限按 `worker/harness-worker#RULE-011` 执行。[工具注册](../../../../apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py) · [草稿预览来源](../../../../apps/agent-worker/src/muad_agent_worker/application/schedule_drafts.py)

## 3. 验证

- 在隔离 PostgreSQL 和 Redis 上，定向执行 `tests/agent_runtime/test_scheduled_v2_intent_tools.py` 与 `tests/agent_worker/test_scheduled_agent_turn.py`。沿用测试夹具的服务身份和 Worker 请求边界。
- 在独立测试进程中仅替换为旧 `payload.prompt` 描述，确认新契约测试失败。现行描述下新旧测试均应通过。
- S-01 依赖真实测试模型、可登录 WebChat 的测试账号和可创建自主执行定时任务的 Agent。验收记录包括模型、实际输入和系统草稿预览。如果环境缺项，记录缺项和负责人。[人工验收 S-01](schedule-prompt-constraint-regression.scenarios.md)

## 4. 后续设计：定时 AGENT_TURN 工具面补齐（S-06，独立需求）

### 4.1 证据

- S-05 的每日任务 `e246674f…` 已取消；立即副本 `8b19703e…` 在 01:17 触发，Execution `fc6c3a45…` 为 `COMPLETED` + `result_status=blocked`、0 文件。
- `daily-duty-report-mssp-local` 实际产出两个 xlsx（含 `INTERNET_THREAT / MALWARE`、`主机存在感染木马远控家族 silverfox`、`处置中`），文件在 `.data/workspaces/.../outputs/fc6c3a45…/值守日报存档/...`。
- 模型拿不到 `outputs`/`artifact_id`，没有文件系统/shell 读取入口，也没有 `deliver_artifact`，因此拒绝编造并阻塞。

### 4.2 设计边界

| 边界 | 现状 | 目标 |
|---|---|---|
| Skill 产物 | `AgenticSkillTools._result_text` 丢弃 `SkillExecutionResult.outputs`；`worker/executor.py::_register_outputs` 只服务 SKILL 任务 | Agentic 执行后同样登记 `outputs` 为 Task-owned artifact，并把 `artifact_id`/文件名/media type 回投给模型 |
| 文件生成 | 定时 AGENT_TURN 只注册 `execute(target=skill)`，无 workspace 入口 | 注册 `execute(target=workspace)`，复用 `WorkspaceStore` lease/quota/TTL 与 sandbox |
| 交付 | 无中途交付工具 | 只有成功终态由 `task_message_outbox` 投递 `OUTPUT`；不新增中途交付通道 |
| 读取 | `read_attachment`/`view_image` 依赖已有 artifact_id | 与 Skill outputs 的 artifact_id 打通；新增 `list_outputs`，共享 outbox 的交付查询，不合并 `list_attachments` |
| 安全 | workspace 已有租户/用户/Agent 隔离 | 工具只允许 Task-owned artifact/workspace 相对路径；禁止宿主路径与跨租户读取 |

### 4.3 落点

- `apps/agent-worker/src/muad_agent_worker/worker/agentic_skills.py`：`_execute` 后登记 `result.outputs`；`_result_text`/返回体带 `outputs`。
- `apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py`：`build_registry` 注册 workspace execute 与 artifact 工具。
- `apps/agent-worker/src/muad_agent_worker/application/agentic/run.py`：注入 `artifacts`、workspace runner、delivery route。
- `apps/agent-worker/src/muad_agent_worker/worker/assembly.py`：装配依赖。
- 复用 `apps/agent-worker/src/muad_agent_worker/worker/executor.py::_register_outputs` 的登记逻辑，避免第二套 artifact 写入；交付查询统一到 `application/task_outputs.py`。

### 4.4 规模判断

- **Phase 1（已实现）**：Skill outputs 回投 + `execute(target=workspace)` + 终态 `OUTPUT` 投递；约 3 个生产文件 + 装配 + 定向测试，属于中等改动，不是重写。
- **Phase 2（审计修复）**：交付物分类/版本、`list_outputs` 共享查询、路径边界、配额、更新策略与 MISFIRE 审计；见 §6。
- **最快验证路径**：先做 Phase 1 的 Skill outputs + workspace + deliver；再用一次性任务立即触发，验证“有附件可交付”和“无附件模型写脚本生成”两条路径。

## 5. 工作日/节假日设计（S-05 真实场景）

### 5.1 数据与设置

- `holidays` 离线包提供国家/地区节假日和 `weekend` 集合；不引入 `chinese-calendar`，中国调休不特殊处理。
- `LocaleSettings.workday_calendar: str = "CN"`，校验 `^[A-Z]{2}$`；Console 设置目录的枚举由 `holidays.list_supported_countries()` 生成，前端搜索下拉用 `Intl.DisplayNames` 本地化。
- `WorkdayCalendar` 位于 `agent-core`，Runtime/Worker/Scheduler 共用；非法地区或数据不可用时 `calendar_available=false`，工作日字段为 `null`，`workday_only` 调度 fail-closed。

### 5.2 `current_time`

抽一份共享 `TimeToolSet`（Runtime/Worker 共用），返回结构化 JSON：

```json
{
  "now": "...",
  "timezone": "Asia/Shanghai",
  "local_date": "2026-12-11",
  "weekday": "FRIDAY",
  "is_workday": true,
  "previous_workday": "2026-12-10",
  "next_workday": "2026-12-14",
  "calendar_region": "CN",
  "calendar_available": true
}
```

### 5.3 调度

- `SchedulePolicy.workday_only: bool = false`；`SkipReason.NON_WORKDAY`。
- `fire.py` 在 `workday_only` 且本地日期非工作日时写 `SKIPPED(NON_WORKDAY)`，不创建 Execution。
- `schedule_authoring._window_variables` 与 `scheduler/templates.py` 增加 `previous_workday`，由同一个 `WorkdayCalendar` 计算。
- `draft_schedule` schema 暴露 `workday_only`，由模型在用户说“工作日”时设置。

### 5.4 规模

- 日历/时间工具：`agent-core` 新增约 1 个模块 + Runtime/Worker 各一处替换 + 设置目录/契约字段。
- 调度：`SchedulePolicy`、`SkipReason`、`fire.py`、`templates.py`、Authoring 各一处小改。
- 测试：日历单测、`current_time` 结构化断言、`workday_only` 跳过、`previous_workday` 渲染。

### 4.5 P0 缺陷修正

- **文件-only 成功**：模型只登记附件、正文为空时，`execute_agentic` 在 `AGENTIC_EMPTY_RESULT` 之前查本执行是否已有 `runtime.artifact(type=OUTPUT)`；有则按成功收口（终态 outbox 只投附件），无才判空回复。
- **workspace 产物登记**：`write_from_workspace` 的 `relative_path` 以 execution output root 为基准；不能重复拼 `outputs/<execution_id>/`，否则 Runtime 侧双前缀返回 `TASK_ARTIFACT_NOT_FOUND`。
- **workspace 联网**：未接 egress broker 的 workspace shell 把 `SandboxPolicy.network` 收敛为 `false`，杜绝直连公网绕过 egress 计量；需要联网的脚本走 Skill/egress 通道。

## 6. 审计修复设计（最终口径）

### 6.1 可信路径与产物登记

- Runtime `write_task_artifact_from_workspace` 不再接收裸 `output_root` 作为根；改为接收部署配置的 `workspace_root` 和相对组件（tenant/user/agent/outputs/execution_id/relative），全程 `open_dir_no_follow`/`open_file_at`。
- 禁止 `canonical_root(output_root)` 重新解析 execution 目录；`workspace_root` 只解析一次，后续组件逐级 `O_NOFOLLOW`。
- Worker 的 `checksum_file` 改为从同一 workspace root 安全打开，读取字节与 Runtime 发布阶段保持同一路径事实；不再先用 `Path.open()` 跟随 symlink。
- `RULE-014` 的“输出登记复用已校验路径，不重新解析根”是唯一实现口径。

### 6.2 workspace 基线能力

- `AGENT_TURN` 的 workspace 是任务类型基线，不是 `tools_allow` 项；`tools_allow` 仍只控制 Skill/MCP/平台工具。
- `build_registry` 对 `AGENT_TURN` 注册 `execute(target=workspace)`；执行侧不按 MCP 白名单拒绝 workspace。旧 Revision 不增加兼容分支，按默认基线处理。
- workspace 写入身份固定为宿主确定的 `workspace:<execution_id>`；`execute` 按 target 拒绝跨字段，`skill_key` 不再影响 workspace 的失败门禁。
- 安全边界由 workspace 租户/用户/Agent 隔离、quota、TTL、`network=false` 和路径校验承担，不由用户选择工具承担。

### 6.3 交付物分类与版本

- Task 的 workspace 交付目录是 `deliverables/<execution_id>/attempt-<attempt>/`，Skill 输出目录是 `outputs/<execution_id>/attempt-<attempt>/`。续接沿用原尝试，重试使用新目录。Agentic 的同步与异步 Skill 源文件登记为 `TOOL_RESULT`。
- `WorkspaceShellRunner` 从可信 workspace 根逐级打开当前尝试的交付目录，异步执行一次有界扫描。`WorkspaceShellTool` 逐文件登记，单个文件校验失败时继续处理其余文件。
- 版本由 Runtime 账本决定：`write_task_artifact_from_workspace` 读取当前逻辑版本，存在则追加、不存在则 v1；workspace 请求不再携带 `base_version`，显式版本写入接口保留自己的 CAS 契约。
- workspace 登记请求使用 `origin=WORKSPACE|SKILL` 选择来源根，Runtime 核对请求的尝试编号和租约。
- 终态 outbox 与 `list_outputs` 共用 `load_task_outputs`。交付和任务中心按产物所属执行的当前尝试过滤，再按 `logical_file_id` 取最新版本。

### 6.4 `list_outputs` 与空结果

- 新增 `application/task_outputs.py::load_task_outputs(session, task, include_children=...)`；outbox 使用父 + 直接子任务、`OUTPUT` 最新版本、`size > 0`、上限 20。
- `list_outputs` 只列当前 execution 的 `OUTPUT`，上限 20，与终态投递的实际范围区分；正常路径不强制调用，登记回执优先，查询仅用于续接或结果不明确。
- `_has_output_artifacts` 删除独立 SQL 与 `except -> True`；终态兜底调用 `load_task_outputs(include_children=True)`。查询失败以明确错误处理，不静默成功。
- `list_attachments(scope=task)` 保持交互式语义，不合并两个工具；子任务附件仍由 outbox 投递，但不承诺父任务可读。

### 6.5 配额告警

- Worker 读取 `WorkspaceQuotaWarning.reason/ratio/workspace/user/limits`，或复用抽出的共享 `quota_warning_payload`；不再读不存在的 `kind/used_bytes/limit_bytes`。
- 告警只影响返回载荷，不影响已经完成的命令与产物登记；补一条达到告警阈值的用例。

### 6.6 更新策略合并

- `draft_schedule_update` 的 `workday_only` 改为“可缺省”；UPDATE 时 Runtime 读取 base Revision 的完整 `SchedulePolicy`，只覆盖显式提供的字段；CREATE 未提供时用契约默认值。
- `update_diff` 不再把整个 policy 塞进一条差异，而是拆成 `policy.workday_only` 等原子字段；卡片直接显示「仅工作日：false → true」，避免 120 字符截断。`execution_affecting` 继续复用同一 diff。
- 只改名称/时间时保留 `workday_only=true`；预览和执行影响判断都能看到差异。

### 6.7 MISFIRE 审计

- `write_fire` 不再把 MISFIRE 的整段错过区间改写成 `NON_WORKDAY`；保留 `SKIPPED(MISFIRE)`，写入原始 `missed_count` 与错过区间首槽。
- 如需表达区间内包含非工作日，在 Fire 事件 payload 增加审计字段，不改变 `skip_reason` 的聚合语义；`occurrence_count` 继续按 `slots_consumed` 推进。
- 单槽 FIRE 的 `workday_only` 跳过逻辑不变：非工作日写 `SKIPPED(NON_WORKDAY)`，不创建 Execution。

### 6.8 时间与 lifecycle 优化

- 模板只计算实际使用的变量；准入已经渲染的 `plan_input`/`argv` 直接冻结进 Execution，`_fire_input` 不再在事务内二次渲染。
- `AGENT_TURN` 在 fire 时渲染并冻结 prompt，支持 `{{previous_workday}}`；`load_scheduled_turn` 只读取冻结值，不再另行改变日期。
- `_match_schedule` 默认返回列表项；只有 `get_schedule` 与更新草稿取完整配置，pause/resume/cancel/delete 不再多一次串行 HTTP。

### 6.10 第二轮复审收敛

- dev-unsafe 的 Worker workspace store 与 Runtime 同口径使用宿主真实路径，`SKILL_OUTPUT_DIR` 不指向不存在的 `/workspace`；生产仍只暴露 `/workspace`。
- 扫描不使用 `os.dup` 的额外 fd；目录 fd 由扫描函数显式关闭，达到 limit 即停止，不再为每个文件采集无人消费的 size/mtime/ctime。
- Worker 对同一执行内的交付文件缓存 `(size, mtime_ns, ctime_ns)` 签名；只读命令命中签名时不再读取文件内容。
- AgentTurn prompt 在草稿预检做白名单词法校验；Fire 在锁外准入阶段渲染一次并冻结进 snapshot（`context.prompt` + `window`），Fire 只读冻结值，未知变量/日历不可用走 `FAILED_ADMISSION`。
- 冻结窗口由 prompt 实际引用的变量决定：`previous_workday` 使用实际日期差（周一为 -3），`previous_day` 为 -1，未引用为 0；显式 context window 优先。
- Skill 准入渲染的 `input`/`argv` 从 snapshot 直接复用，Fire 不再二次渲染；workspace 登记请求删除失效的 `base_version`。

### 6.9 测试落点

- 路径：`tests/agent_runtime/test_scheduled_v2_task_artifacts.py` 覆盖 root/中间目录/最终文件 symlink；Worker 侧补 `test_agentic_artifact_parity.py`。
- 交付：`tests/agent_worker/test_agentic_artifact_parity.py` 覆盖只登记新文件、同名改写 v2、Skill 源文件不投递。
- 查询：`tests/agent_worker/test_agentic_output_listing.py` 覆盖当前执行/子任务范围、最新版本、查询失败回投。
- 更新：`tests/agent_worker/test_scheduled_v2_confirm.py`、`test_schedule_authoring_e2e.py` 覆盖策略保留与预览差异。
- 调度：`tests/agent_worker/test_scheduled_v2_fire.py` 覆盖周末开始跨周一、`missed_count` 保留。
- 配额：`test_agentic_artifact_parity.py` 覆盖告警字段与正常返回。
