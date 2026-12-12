---
{"description":"交互式 workspace 平台会话查询后端设计","design_template":"lite"}
---

# 恢复交互式 workspace 平台会话查询设计

> v0.1 · 2026-12-12 · 待复核

## 1. 需求与范围

依据 [PRD](workspace-session-discovery.prd.md) 的 FEAT-01 至 FEAT-04，恢复 `execute(target="workspace", command="session-manager list-platforms")` 的无参查询能力。用户只发一条消息，即可看到获授权的平台实际会话状态。实现沿用现有 `execute`、CLI、Unix socket、Console 目录和 Redis 会话管理。

`2404cb02` 删除共用 SDK 的 `AUTO` 后，未指定平台的交互式 workspace 与空声明 Skill 都落到 `NONE`。本次将状态查询权限绑定到交互式 workspace 的 broker 回调。平台会话文件仍由原来的 `SELECTED` 范围控制。

## 2. 调用与授权契约

| 执行入口 | `list-platforms` | `get-state`、`refresh` 和 `get-state --skill-name` |
| --- | --- | --- |
| 交互式 workspace 省略 `platforms` | 按受信 Run 的租户和用户查实际状态。 | 继续返回 `PLATFORM_ACCESS_UNAVAILABLE`。 |
| workspace 显式传非空 `platforms` | 按显式范围查询，沿用 Console 的选择校验。 | 在同一显式范围内校验和读写会话。 |
| Skill 或草稿 Shell | 按 manifest 声明范围执行。空声明仍拒绝平台会话访问。 | 按 manifest 声明范围校验。 |

模型的 `execute` schema 和 CLI 参数保持现有契约。用户明确要求获取 MSSP 的执行期会话文件时，模型传入 `platforms: ["mssp"]`，再执行 `session-manager get-state --platform mssp`。对话里查询当前状态时用 `list-platforms`。成功的列表仍在 stdout 返回 `version: 2` 和 `platforms`，目录或查询身份不可用时走现有 stderr JSON 和非零退出。

## 3. 实现路径

### 3.1 只在收到列表操作时装配查询

1. `skill_tools.py` 在交互式、无 `platforms` 且具备受信 `platform_context` 的 workspace 分支，向 `WorkspaceShellRequest` 传入可选的异步查询回调。该回调由 Runtime 组装，捕获当前 Run 身份和工具调用 ID，并返回 `PlatformSessionReport`。普通命令无需预查目录、预解析平台或额外申请出网调用身份。显式平台分支、Worker 和 Skill/草稿装配均使用缺省的空回调。
2. `workspace_shell.py` 把回调传给 `skill_platform_environment()`。broker 先执行现有连接和请求预算校验，再按已有的 `list: true` 明确分派。列表请求与 `platform`、`refresh` 或 `legacy` 混用时返回 `invalid_arguments`，缺少操作时也返回 `invalid_arguments`。Skill 或显式 workspace 的列表仍进入原声明范围。会话文件写入只受原上下文的 `platform_keys` 约束。
3. broker 调用宿主回调时，Runtime 按当前 `call_id` 绑定现有出网调用身份和审计 transport。共享出网启用时沿用 `HostEgressExecution.host_invocation()` 与 `transport()`，以列表查询自己的调用身份计量。判定及错误出口沿用当前 Run 的出网策略。在本次 shell 的期限和取消边界内执行查询，broker 退出时等待本次查询清理连接。

### 3.2 由 SDK 复用真实登录检查

1. `skill_access.py` 复用现有 `/internal/runtime/list-platforms` 的请求与响应解析。目录请求层继续校验服务身份，现有 Skill 的 `list_platforms()` 仍先要求 `SELECTED` 并过滤到声明范围。宿主回调调用专门的查询函数，以 Run 的租户和 actor 读取目录，从中选择平台 key 合法、`authentication == "session"` 且目录 `available is True` 的项。候选按平台 key 去重并保持目录顺序。
2. 查询函数从当前 Run 上下文派生临时 `SELECTED` 上下文，复用 `collect_batch()` 的当前凭据解析与 `acquire()`。解析阶段已失去授权的项从自动查询结果移除。实际平台登录失败保留脱敏错误。命中已有会话时可复用缓存，缺少有效会话时可能登录并更新缓存。查询结束显式释放临时访问对象及 Redis 连接。
3. broker 只投影 `report.payload()` 到列表 stdout。临时 `SELECTED` 上下文不进入供 `get-state` 和 `refresh` 使用的 broker 实例。候选为空时直接返回空列表。部分登录失败仍返回完整报告。限流或预算中断时保留已检查的结果，剩余项标为未检查。目录故障使用非零退出，用户可区分查询失败与授权范围为空。

### 3.3 Agent 在同一次 Run 更正调用

- `execute` 的 workspace 描述直接给出查询用法。Skill 描述明确由已选中的业务 Skill 在自己的沙箱内调用 CLI。工具失败说明区分重复原调用与更正入口，提示有明确更正路径时先执行更正。
- Runtime 在 `_frozen_tool_policy()` 的未命中 Skill 分支识别精确的 `skill_key="session-manager"`。只有当前 Registry 暴露 workspace 且当前 Run 具备该查询能力时，使用现有 `COMMON_VALIDATION_ERROR`，回执写出 `execute(target="workspace", command="session-manager list-platforms")`。一般未知 Skill 继续返回原来的 `SKILL_NOT_EFFECTIVE`。政策拒绝发生在原工具 handler 执行前，纠正后的调用由模型发起并重新经过工具授权。
- Runner 将该回执交给下一轮模型，按原有轮次、超时和止损规则推进。真实模型可能直接选对入口。自动化回归固定首轮选错，验证下一轮可以读取更正回执并完成查询，以便稳定覆盖真实对话中难以强制出现的路径。

## 4. 验证与验收

| 层级 | 覆盖与验证方式 |
| --- | --- |
| SDK Unix socket 和 CLI | 扩展 `tests/platform_sdk/test_skill_bridge.py` 的真实 socket 和 CLI 回归。覆盖授权候选筛选、部分失败、空目录、目录错误、权限撤销、混合操作被拒绝，以及查询之后无参 `get-state`、`refresh`、旧式取文件仍失败。保留显式平台和空声明 Skill 的既有回归。 |
| Runtime 与沙箱 | 扩展 `tests/agent_runtime/test_workspace_shell_tool.py`，复用真实子进程和会话测试链路。验证无参查询、按需绑定宿主 transport、普通命令不触发回调，以及显式 MSSP 调用。对启用共享出网的路径验证会话请求归到本次工具调用。 |
| Runtime 工具政策与循环 | 扩展 `tests/agent_runtime/test_skill_tools.py`，用脚本模型分别发出错误的 `load_skill` 或 `execute(target="skill")`，验证工具回执给出 workspace 参数，随后同一 Run 发出正确调用并返回列表。覆盖普通未知 Skill 的原拒绝以及 workspace 能力缺失时的回执。 |
| 人工验收 | [场景文档](workspace-session-discovery.scenarios.md) 的 S-01、S-02、E-01、E-02、B-01、B-02。在隔离环境使用真实构建、浏览器和服务。平台登录失败使用可控测试账号，执行记录只保留可审查的状态和标识。 |

## 5. 风险与规范

主要风险是把目录候选当作登录成功，或把列表得到的范围用于会话文件交付。分别用实际 `acquire()` 结果和查询私有的上下文隔离控制。人工验收记录真实模型的首条回复，脚本模型回归只验证可纠正的调用链。真实平台故障和出网限流按现有错误语义呈现。

适用 `platform/harness-project-platform#RULE-001`、`#RULE-002`、`#RULE-003`，`artifact/harness-skill#RULE-009`，`secret/harness-secret#RULE-001`、`#RULE-003` 与 `test/harness-test#RULE-test-001`。任务文档补一条平台 Spec Delta，记录交互式 workspace 自动查询限于状态操作，并给出无参列表与会话文件交付的正反例。

## 6. Agent 回复时区补充设计

交互 Run 将已冻结的 execution defaults 时区传入共享 Agent 提示词；定时 Agent 传入已冻结的 schedule 时区。提示词要求默认按该时区展示并标注时区，当前用户明确要求优先，业务自身时区应注明；来源时区不明时不推断。旧 Run 使用现有 execution defaults 的恢复语义，不额外读取平台设置。

扩展已授权的 `current_time`：无参保持原行为；带 `datetime` 时把带 offset 的 ISO 时间转换到可选 `timezone` 指定的 IANA 时区，省略时用执行时区，返回时刻与时区。缺少 offset、非法时间或时区返回明确的工具校验错误。调度显式禁用 `current_time` 时不增加新能力。内部 UTC 时间、平台 SDK 契约与前端正文均不变。

针对共享工具、提示装配、Runtime 和 Worker 参数传递提供自动测试；真实模型与浏览器按 S-03、E-03 人工验收。模型遵循提示词不构成确定性输出保证。
