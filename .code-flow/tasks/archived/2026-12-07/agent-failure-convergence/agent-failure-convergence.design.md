# Agent 失败收敛与错误暴露 · 设计

> 版本 v0.1 · 2026-12-07 · 待评审
>
> 需求来源：[PRD](agent-failure-convergence.prd.md)

## 1. 范围和决策

以聊天 Run 的通用失败收敛与用户收尾为首期范围。平台只是工具输出的一种来源，生产代码不按平台响应结构分支。

| 决策 | 依据 |
|---|---|
| 用“同一调用/同一结果重复”判定无进展 | 平台响应结构不统一，无法用字段判断失败；重复是跨平台、跨工具的统一信号。 |
| 错误信息保留在工具输出里，由 Agent 读取 | 工具输出本来就在模型上下文；宿主不解析平台 schema。 |
| 收尾从已持久化事实生成，不信任模型自觉 | Run `7aa2d2dd...` 的最终正文只有预算原因，真实阻塞只在运行详情。 |
| 测试场景全部由假平台构造 | MSSP/MSSW 及其他平台的异常只影响测试；生产不引入查询契约。 |
| 删除 `target=mssp`/admission `mssp_queries` | 该实现只覆盖单一场景，无法泛化，且是本次失败链路的旁路代码。 |

## 2. 调用链

```mermaid
flowchart LR
    A["Agent 调用 skill/workspace/execute"] --> B["工具结果进入上下文"]
    B --> C["通用重复检测：调用签名/结果摘要"]
    C -->|有进展| D["继续模型回合"]
    C -->|重复达阈值| E["冻结 NO_PROGRESS + 最后输出"]
    E --> F["确定性收尾"]
    B --> G["模型看到错误输出并说明"]
    F --> H["用户：进展/阻塞/错误信息/下一步"]
    G --> H
```

| 层 | 职责和落点 |
|---|---|
| 工具执行 | 保留原始输出；`execute` 工具说明要求把错误/权限拒绝当作失败；不新增平台 schema 解析。 |
| 收敛 | `packages/agent-core/.../agent/runner.py` 记录调用签名和结果摘要；达阈值设置 `no_progress` 和合成 `FailureEvidence`。 |
| 收尾 | `finalization/facts.py` 从快照和审计构建事实；`render.py` 输出真实阻塞的直白原因和下一步；预算/期限也带阻塞；原始报文只留运行详情。 |
| 测试 | `tools/fake-business-platform` 构造具名失败场景；测试只选择场景，不写生产契约。 |

## 3. 失败收敛

- 不新增成功调用/结果重复检测：合法的轮询、压缩后重读、同一查询二次执行不得被卡住。
- 复用既有 failure state：同一失败签名 `tool + error_code + failure_layer` 累计达到 Run 冻结的 `agent.max_identical_failures` 时设置 `no_progress`；交替失败（A-B-A-B）同样按各自签名累计。
- 失败证据来自既有 tool audit，不写合成 `FailureEvidence`，因此收尾的 `decisive_failure` 始终能匹配审计行。
- 同工具成功调用会清除该工具的失败计数；失败路径继续走既有错误提示、重试门禁和收尾。
- 收尾在事实中带 `repeat_count`；达到阈值时显示“同类失败已出现 N 次，请补充更明确的参数或调整操作后重试”。
- 阈值复用 Run 冻结的 `agent.max_identical_failures`（默认 2、范围 2–10），不新增第二套配置。

## 4. 错误感知与用户收尾

- 工具输出原样进入模型上下文；`execute` 描述明确要求：
  - 输出即使命令退出码为 0，也可能包含失败；
  - 看到错误/权限拒绝时，向用户说明并给出下一步；
  - 不要原样重复同一调用。
- 收尾渲染：
  - `NO_PROGRESS`/`TOOL_FAILURE`：使用合成失败的提示和直白原因；
  - `TURN_BUDGET`/`TOOL_BUDGET`/`DEADLINE`：除预算原因外，追加“阻塞：<直白原因或提示>”；
  - 正常完成但仍有未解决失败：追加“补充说明：<提示/直白原因>”。
- 用户正文只放直白原因（如“平台拒绝了当前访问（权限不足）”或“平台登录态失效”）。若工具输出里能提取到平台自己的业务码（数字或非 Agent 前缀的字符串）和消息，可显示“平台返回：code=9002，权限不足”；不得显示 Agent 内部错误码（`TOOL_RESULT_REPEATED`/`PLATFORM_AUTH_REJECTED`/`RUN_*` 等）。完整预览与技术码留在运行详情。

## 5. 平台与测试边界

- 生产：删除 `target=mssp`、`mssp_queries` admission 字段、MSSP 查询契约和 Runtime 分支。
- `platform-sdk`：只保留通用会话/传输能力；不为测试场景新增参数。
- 假平台：`fixtures/failure-scenarios.json` 提供具名场景；`POST /__control/faults {"scenario": ...}` 选择；MSSP/MSSW 共用。
- 生产代码不 import 假平台，也不按平台响应字段分支。

## 6. 持久化与观测

| 对象 | 设计 |
|---|---|
| Run 快照 | 合成失败事实写入既有 `failure_state`，随 checkpoint 持久化。 |
| 审计 | 工具调用、结果摘要、重复计数和停止原因可查；错误预览有界。 |
| 指标 | 复用既有失败/收敛指标；新增重复停止日志与计数。 |
| 数据结构 | 不新增表；复用 `FailureEvidence`、失败事实和收尾 payload。 |

## 7. 验证

| 范围 | 验证方式 |
|---|---|
| 重复调用/结果 | 参数化单元测试：不同冻结阈值下，相同结果/相同调用达到阈值停止，不同结果不停止。 |
| 收尾 | 预算停止带阻塞和直白原因；正常完成带补充说明；原始报文/技术码仅在运行详情。 |
| 失败样本 | 假平台具名场景覆盖 HTTP 403/503、200+9002、缺码、非法码、结构异常、第二页失败；MSSP/MSSW 模式均可选。 |
| 原事故 | 用 workspace 重复返回 `{"code":9002}` 的样本验证 Run 在远早于 200 轮时停止，最终正文含权限信息和下一步。 |
| 人工验收 | 见 [验收场景](agent-failure-convergence.scenarios.md)。 |
