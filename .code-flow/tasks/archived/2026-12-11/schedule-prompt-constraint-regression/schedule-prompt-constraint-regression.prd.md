# PRD: 定时任务创建保留多轮对话中的列约束

> **文档编号**: PRD-2026-12-11-01  
> **版本**: v0.1  
> **状态**: 草稿

## 2. 背景与目标

用户分几轮指定定时报表应保留和排除的列，随后要求创建定时任务。Runtime 的工具描述已要求模型把这些约束写入 `payload.prompt`。现有回归直接把完整提示写进任务，即使恢复旧工具描述也会通过。目标是让创建入口的提示契约可自动回归，并验证模型在多轮对话中生成的实际草稿。

## 3. 用户与场景

**US-01**：作为从聊天创建自主执行任务的用户，我希望前几轮确认的报表列约束也进入定时任务，这样任务到点运行时仍按我确认的范围导出。

## 4. 功能需求与验收

**FEAT-01：创建入口与多轮行为回归**（US-01，P2）

- [ ] 从模型可见的 `draft_schedule` 工具定义验证 `payload.prompt` 被要求写成可独立执行的业务提示，并保留先前对话中的用户约束。撤销该提示要求时，自动化回归应失败。
- [ ] 在测试环境用真实模型走多轮聊天。第一轮指定保留列，第二轮明确排除列，最后只要求按指定时间创建任务。检查实际 `AGENT_TURN` 草稿的 `payload.prompt`，确认两类列约束均完整保留，语义无反转。记录模型、对话输入及草稿中的对应内容。
- [ ] Worker 侧的透传回归继续验证已保存的约束进入执行模型输入。

## 6. 范围与边界

范围为聊天创建 `AGENT_TURN` 草稿时的列约束及其回归。使用合成报表列和测试环境。已有生产任务补写、Skill 缓存修复及报表脚本行为独立处理。

### 6.1 验收中发现的后续需求（S-06，已由 TASK-002/005/006-012 补齐）

真实顺序验收 S-05 的草稿层通过，S-06 暴露过“定时 AGENT_TURN 只有 Skill 执行、没有 workspace/交付”的缺口。当前已按以下最终口径补齐：

1. Skill 产出的 `outputs` 登记为 Task-owned `TOOL_RESULT`，并在 `execute(target=skill)` 返回中带 `artifact_id`；
2. 定时 AGENT_TURN 把 workspace 作为任务类型基线能力，模型可生成/修改文件；
3. 只有 workspace 命令本次新增/修改的文件登记为 `OUTPUT`；交付仍走 `task_message_outbox`，不新增中途通道；
4. `list_outputs` 与 outbox 共用 `load_task_outputs`，查询失败以模型可见错误回投；
5. workspace 继续使用现有 lease/quota/TTL 与无网络 sandbox，路径从部署配置的可信根逐级校验。

S-06 复验已 PASS；详细审计修复口径见 §9。

### 6.2 工作日/节假日识别（S-05 真实场景）

用户场景包含“仅工作日、非工作日顺延、周一窗口为上周五 09:00 至周一 09:00”。仅靠 Prompt 让模型按星期几推算不可靠，必须由平台提供统一的工作日事实：

- 统一日历：`holidays` 离线包覆盖 251 个国家/地区；中国调休上班日**不特殊处理**（周六调休仍按周末算非工作日）；
- 系统设置“默认区域”新增 `locale.workday_calendar`（默认 `CN`），枚举来自 `holidays.list_supported_countries()`，前端搜索下拉并用 `Intl.DisplayNames` 本地化；
- `current_time` 结构化返回 `is_workday` / `previous_workday` / `next_workday`；
- `SchedulePolicy.workday_only=true` 时调度器在非工作日写 `SKIPPED`，不创建 Execution；
- `{{previous_workday}}` 模板变量与 `current_time` 复用同一个 `WorkdayCalendar`。

该项与 §6.1 的工具面补齐一起作为本需求的验收前置；在完成前，S-05 只证明 Prompt 层，不证明真实工作日调度。

### 6.3 P0 缺陷（S-06 证据）

- 文件-only 结果不得被 `AGENTIC_EMPTY_RESULT` 判失败：已有 OUTPUT artifact 时按成功收口，附件由终态 outbox 投递。
- workspace 产物登记的相对路径以 execution output root 为基准，最终 xlsx 必须进入 OUTPUT 并随终态 outbox 投递。
- 未接 egress 的 workspace shell 不允许直连公网；`network=false`，联网需求走 Skill/egress。

## 7. 依赖与风险

自动化回归验证模型收到的工具契约。真实模型场景验证该模型在所记录对话中的实际表现，由测试环境配置的模型执行，结果随验收记录保存。

S-06 已证明“文件-only 成功 + 附件统一投递”；审计复核发现的路径边界、交付物分类、版本、查询、配额、更新策略与 MISFIRE 审计问题见 §9，并按 TASK-007～TASK-012 修复。

## 8. Existing Spec Constraints

| Spec / Rule | 约束 | 落点 |
|---|---|---|
| `test/harness-test#RULE-test-001` | 关键流程的测试明确真实边界 | FEAT-01 分别检查模型可见工具定义、真实模型产出的草稿及 Worker 执行输入 |
| `worker/harness-worker#RULE-011` | 草稿生效由用户确认驱动 | FEAT-01 检查草稿内容，确认仍由用户操作 |

## 9. 审计修复（实现后复核，最终口径）

对已实现的定时 `AGENT_TURN` workspace/产物/工作日链路做独立复核，确认 8 项问题全部成立。以下口径取代 §6.1、§6.3 中与本节冲突的表述。

### 9.1 唯一交付事实

- 仍然只有一条交付通道：`runtime.artifact(purpose=OUTPUT)` → `task_message_outbox` → `runtime.message_delivery`；不新增中途交付、不新增物理交付目录。
- Skill 源文件继续登记为 `TOOL_RESULT`，只给模型读取，不默认投递；只有 workspace 命令本次新增或修改的文件才登记为 `OUTPUT`。
- 同名文件被再次写入时，必须追加为该逻辑文件的新不可变版本；终态交付取最新版本，不能把第一版发给用户。
- 新增模型可见的 `list_outputs`：与本任务终态交付共用同一个 `load_task_outputs` 查询（父任务 + 直接子任务的 `OUTPUT` 最新版本），返回 `artifact_id`/文件名/媒体类型/大小/时间，不返回存储路径。
- 附件查询失败不静默当成功，也不直接判空；以模型可见错误回投，由模型决定重试、换生成方式或 `record_result(blocked)`。

### 9.2 workspace 默认能力

- workspace 是 `AGENT_TURN` 的平台基线能力，不是用户或模型需要理解的工具白名单项；所有 `AGENT_TURN` 默认允许写自己的 workspace。
- `tools_allow` 继续只表达外部工具（Skill/MCP/平台只读工具），不再要求 `PLATFORM:execute_workspace`。
- workspace 仍受租户/用户/Agent 隔离、配额、TTL 与无网络沙箱约束；不新增用户配置项。
- 按“不做旧任务兼容”的结论，部署后已有 `AGENT_TURN` 同样按默认允许处理；不额外保留旧行为分支。

### 9.3 路径与沙箱边界

- Runtime 从部署配置的可信 workspace 根开始，按 `tenant/user/agent/outputs/<execution_id>/<relative>` 逐级无跟随打开目录和文件；不得把 execution output 目录本身解析成新的可信根。
- Worker 计算 checksum 也必须走同一安全打开路径，禁止直接 `path.open()` 跟随 symlink。
- 任何 symlink 组件、宿主路径、跨租户路径一律拒绝；错误保持 `TASK_ARTIFACT_NOT_FOUND` 或现有稳定错误码。

### 9.4 更新与调度审计

- 更新 Schedule 时，未提供的 `SchedulePolicy` 字段必须保留 base Revision 的值；`workday_only` 变化要进入确认预览差异，并触发 `execution_affecting` 判断。
- `workday_only` 的 MISFIRE 不得因为错过区间首槽是非工作日就整段改写成 `SKIPPED(NON_WORKDAY)` 并丢掉 `missed_count`；保留聚合 MISFIRE 的原因与次数，使审计能看到区间内的工作日漏跑。
- workspace 达到配额告警阈值时，命令仍返回正常结果；告警载荷使用 `WorkspaceQuotaWarning` 的 `reason/workspace/user/limits`，不得因读取不存在字段抛 `AttributeError`。

### 9.5 验收

- S-06 复验：最终只交付最终 xlsx（或明确声明的最终交付物），源 xlsx/report.txt 不作为附件投递。
- 同名改写：第二次写入后交付 v2，任务详情只显示最新版本。
- 更新草稿：只改名称/时间时保留 `workday_only=true`，预览显示策略差异；确认后待执行 occurrence 的行为符合 `execution_affecting`。
- 路径边界：root、父目录、最终文件任一 symlink 均被拒绝；Worker 读取和 Runtime 发布都不越界。

## 10. 复审修复（最终实现）

- **交付范围**：任务 workspace 最终交付写入 `deliverables/<execution_id>/attempt-<attempt>/`。Skill 写入 `outputs/<execution_id>/attempt-<attempt>/`，Agentic 调用的同步与异步 Skill 源文件均登记为 `TOOL_RESULT`。扫描从可信 workspace 根逐级打开本次尝试的交付目录，达到上限即停。任务中心、交付和空结果判定只读取各文件所有者当前尝试的 `OUTPUT`。
- **版本**：同名改写由 Runtime 产物账本在租约事务内决定版本，workspace 登记请求不再携带 `base_version`；请求用 `origin` 区分 `deliverables/` 与 `outputs/` 来源根，续接/重启后仍交付最新版。
- **写入身份**：workspace 使用宿主确定的 `workspace:<execution_id>`，`execute` 按 target 拒绝跨字段；`skill_key` 不再影响 workspace 失败门禁。
- **策略差异**：SchedulePolicy 拆成 `policy.workday_only` 等原子差异，确认卡片直接显示「仅工作日：否 → 是」。
- **时间变量**：按实际使用变量计算；草稿预检校验变量白名单；`AGENT_TURN` 在 Fire 锁外准入时渲染并冻结 prompt 与 DAY 窗口，支持 `{{previous_workday}}`（周一冻结周五窗口）。
- **list_outputs**：正常路径使用登记回执，不强制查询；工具只列当前 execution、上限 20；outbox 仍按父 + 直接子任务投递。
- **lifecycle**：按名称 pause/resume/cancel/delete 不再额外取详情；只有 get 和更新草稿取完整配置。

验收以 S-06/S-08/S-09 及对应定向回归为准；dev-unsafe 的 `SKILL_OUTPUT_DIR` 与宿主 workspace 路径一致。
