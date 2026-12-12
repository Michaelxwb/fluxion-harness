# 恢复交互式 workspace 平台会话查询 PRD

> PRD-2026-12-12-01 · v0.1 · 待复核

## 1. 文档控制

| 版本 | 日期 | 变更描述 |
| --- | --- | --- |
| v0.1 | 2026-12-12 | 明确首轮查询、误选入口后的恢复、逐平台状态与会话访问边界 |

## 2. 背景与目标

审计整改关闭空 `platforms` 的平台会话访问后，交互式 workspace 的无参 `session-manager list-platforms` 返回 `PLATFORM_ACCESS_UNAVAILABLE`。显式选择平台的调用仍可用。工具说明沿用了旧口径，Agent 有时会把 `session-manager` 当成 Skill 调用。

恢复用户在对话中直接列出自己有权查询的平台会话。用户只需发出一条自然语言消息，Agent 在首条答复里报告各平台的实际登录状态。

## 3. 用户与场景

| 编号 | 用户故事 | 优先级 |
| --- | --- | --- |
| US-01 | 作为已登录的交互式 Agent 用户，我希望直接问“列一下我的平台 session”，从首条回复看出哪些平台可用、哪些登录失败。 | P0 |
| US-02 | 作为执行平台业务的用户，我希望继续按明确的范围访问指定平台会话，使已有 Skill 和显式 workspace 调用可以继续执行。 | P0 |

## 4. 功能需求

| 编号 | 功能 | 可验收行为 |
| --- | --- | --- |
| FEAT-01 | 首轮会话查询 | 用户未提供平台名时，Agent 通过现有 workspace 的 `session-manager list-platforms` 直接查询，即使没有生效的业务 Skill 也可使用。返回当前用户具备会话查询资格的平台。其他租户、当前用户无权访问和已停用的平台均排除。 |
| FEAT-02 | 逐平台状态 | 回复区分可用、登录失败和未检查。已知的有效期随可用项返回，失败项给出脱敏原因。部分失败时仍返回已取得的其他结果。查询成功且范围为空时明确告知无可查询平台，目录不可用时明确告知查询失败。 |
| FEAT-03 | 显式会话访问 | workspace 省略 `platforms` 时，平台会话能力限于状态查询。`get-state`、`refresh` 和 `get-state --skill-name` 均按显式范围校验。空声明 Skill 的平台访问仍被拒绝，声明平台的 Skill 只查询和获取声明范围内、当前身份获授权的会话。显式指定 MSSP 的 workspace 调用仍可获取会话文件。 |
| FEAT-04 | 更正误选的调用入口 | 查询平台会话时，若 Agent 误用 Skill 入口调用 `session-manager`，工具结果应指出适用的 workspace 调用方式。workspace 查询可用且 Run 还有执行预算时，Agent 在本次 Run 改走 workspace 并报告实际状态，用户无需补充平台名或寻找管理员给 CLI 授权。 |

## 5. 非功能需求

| 编号 | 要求 |
| --- | --- |
| NFR-SEC-01 | 自动查询使用受信 Run 的租户与用户身份。查询仅返回状态信息，凭据和会话文件不进入查询结果。 |
| NFR-REL-01 | 平台登录检查沿用现有出网预算、限流和审计。普通 workspace 命令无需先查询平台目录。 |

## 6. 范围与边界

范围限于交互式 workspace 的自动会话状态查询及 Agent 对现有入口的使用。继续复用 Runtime、Console 平台目录、session broker 和现有 CLI。平台凭据配置和业务 Skill 执行沿用各自的既有入口。

## 7. 依赖与风险

Console 目录中的凭据可用性用于筛选查询候选，首条用户答复以实际登录检查为准。主要风险是将查询范围误用于会话文件交付。验收同时覆盖无参查询成功、无参取会话文件被拒绝，以及显式 MSSP 调用成功。

## 8. Existing Spec Constraints

| Spec/Rule | 约束 | 落点 |
| --- | --- | --- |
| `platform/harness-project-platform#RULE-001` | 列表按查询范围检查实际登录状态。 | FEAT-01、FEAT-02 |
| `platform/harness-project-platform#RULE-002` | 失败主文案使用直白描述，技术细节须脱敏。 | FEAT-02、NFR-SEC-01 |
| `platform/harness-project-platform#RULE-003` | Skill 的平台访问范围取自 manifest。 | FEAT-03、NFR-SEC-01 |

## 9. 补充需求：Agent 回复时区

- FEAT-05：Agent 默认以执行冻结的时区展示时间并标明时区；当前请求明确指定时区时优先遵循。定时任务使用冻结的任务时区。来源未标注时区时不猜测。
- FEAT-06：支持将带 offset 的时间按 IANA 时区换算，正确处理跨日和夏令时；非法或无时区时间明确报错。
- 范围包括交互 Run 和定时 Agent；不改变内部时间契约、历史消息或客户端 Markdown 渲染。模型生成的自然语言不保证绝对一致。适用 `time/harness-time#RULE-time-001`、`snapshot/harness-snapshot#RULE-snapshot-001` 和 `test/harness-test#RULE-test-001`。
