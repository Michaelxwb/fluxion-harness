---
{"description":"Agent 失败收敛与错误暴露人工验收","requirement":"agent-failure-convergence"}
---

# Agent 失败收敛与错误暴露人工验收

使用真实构建产物、真实浏览器和隔离运行服务。失败样本由 `tools/fake-business-platform` 构造；不要求生产环境存在 MSSP 专用查询入口。

## S-01 重复平台拒绝时及时停止并说明权限

- **前置**　`tools/fake-business-platform` 启动，目标平台返回 `{"code":9002,"msg":"权限不足"}`；Skill/适配层把它归一化为失败封套（`SKILL_EXECUTION_FAILED` + `platform`），而不是成功结果。
- **步骤**
  1. 新建聊天，输入“查一下河北机电今天产生多少安全事件，都分别是什么二级类型”。
  2. 观察工具调用；当同一查询结果重复出现时，Run 应停止，不再继续几十轮。
  3. 查看最后一条用户消息和运行详情。
- **期望**　Run 在少量重复失败内停止；用户消息用直白语言说明平台 `code=9002`/“权限不足”、同类失败次数和下一步；不得出现 Agent 内部错误码（如 `TOOL_*`/`RUN_*`）；成功但重复的合法调用不得触发停止。

## S-02 响应没有 code 字段时仍能停止

- **前置**　平台返回 `{"error":"permission denied"}` 或纯文本“权限不足”，没有 `code` 字段。
- **步骤**　重复 S-01 的提问。
- **期望**　适配层把无 `code` 的响应归一化为失败封套；同一失败签名达到阈值后停止，用户消息用直白语言说明原因；不展示原始报文；不出现“达到最大轮次”作为唯一原因。

## S-03 预算停止时带真实阻塞

- **前置**　Agent 在多个不同失败之间切换，最终触发轮次预算。
- **步骤**　发起需要多次平台查询的任务，制造资源缺失或参数错误。
- **期望**　最终正文除预算原因外，包含实际阻塞的直白说明；原始报文和技术码只在运行详情。

## S-04 正常完成但漏报失败时强制披露

- **前置**　模型给出看似完成的回答，但工具结果中仍有未解决的权限拒绝。
- **步骤**　用 S-01 的样本让模型正常结束。
- **期望**　最终正文追加补充说明，包含阻塞和下一步；不把部分结果说成完整结果。

## S-05 假平台具名失败场景

- **前置**　`tools/fake-business-platform` 已启动。
- **步骤**
  1. `POST /__control/faults` 选择 `http_denied`、`business_denied`、`missing_code`、`invalid_shape`、`page_unavailable` 等场景。
  2. 分别发起查询，核对返回与请求计数。
- **期望**　每个场景只影响目标操作/客户/页；复位后恢复正常；MSSP 与 MSSW 模式都可选同一套场景。

## S-11 平台异常矩阵

- **前置**　`tools/fake-business-platform` 已启动；Skill `daily-duty-report-mssp-local` 0.1.6 已上传；用 `company_list` 覆盖让“河北机电”解析到 `1001`。
- **步骤**　依次注入并复位以下故障，用原始问法或客户 ID 发起查询：
  1. `http_unauthorized`：event_table 返回 HTTP 401。
  2. `http_denied`：event_table 返回 HTTP 403。
  3. `http_unavailable`：event_table 返回 HTTP 503。
  4. `business_denied`：event_table 返回 `code=9002`。
  5. 业务码 `9001`：event_table 返回 `code=9001（请求参数错误）`。
  6. `missing_code`：响应没有 `code`。
  7. `invalid_shape`：响应缺少事件列表。
  8. `event_total_conflict`：`total=0` 但返回一条事件。
  9. `page_unavailable` / `page_denied`：客户 `9003`（150 条事件）第 2 页失败。
  10. 空数据客户 `1003`：正常返回 0 条。
- **期望**　每次失败都收敛为一段用户可读的收尾：具体原因、平台码或 HTTP 状态、与该原因匹配的下一步；不出现 `MSSP_*`、`TOOL_*`、`RUN_*` 等 Agent 内部码；分页故障不影响第 1 页已取到的数据判断，直接报告取数失败；空数据正常回答 0 条。

## S-12 未识别平台异常的通用兜底

- **前置**　`tools/fake-business-platform` 已启动；Skill `daily-duty-report-mssp-local` 0.1.7 已上传；用 `company_list` 覆盖让“河北机电”解析到 `1001`。
- **步骤**　依次注入 9002、HTTP 503、HTTP 401、缺业务码、未登记业务码 `7777`，用原始问法查询并观察最终正文。
- **期望**　agent 不按平台码做分支，只展示结构化错误封套里的平台 code/message；模板与码族文案来自 `config/agent-messages.yaml`，下一步固定为“请根据返回的信息处理；若持续失败，请联系管理员查看运行记录”；不出现 `MSSP_*`、`TOOL_*`、`RUN_*` 等 Agent 内部码；新增 `7777` 不需要改 agent 代码。

## S-13 非标准平台响应归一化

- **前置**　`tools/fake-business-platform` 启动；Skill `daily-duty-report-mssp-local` 0.1.8；平台可能返回标准 JSON、嵌套 JSON、HTML、纯文本、空 body。
- **步骤**　依次注入 `business_denied`、`html_error`、`text_error`、`empty_body`，直接执行 Skill 的 `--events-only`，再用假平台控制面核对响应类型。
- **期望**　Skill/适配层输出统一的 `AgentErrorEnvelope`：`code=SKILL_EXECUTION_FAILED`，`platform.code/message` 可选；截断后的平台信息可展示，HTML/纯文本/空 body 不原样透传。agent-runtime 只读该封套，不再递归猜平台 JSON、文本或 HTML；没有平台字段时走通用兜底。

## E-01 原事故回归

- **前置**　使用 Run `7aa2d2dd-fbd1-474b-9da9-0253cdf7545b` 的同型样本：Skill 执行失败并返回 `code=9002`，并伴随 `SKILL_RESOURCE_NOT_FOUND`/`SCHEMA_INVALID`。
- **步骤**　发起同一自然语言问题，观察轮次和最终消息。
- **期望**　不再出现 200 轮/15 分钟死循环；同一失败签名在“连续同类失败停止阈值”内停止；用户能看到权限阻塞、同类失败次数和下一步。

## 本次验收记录（2026-12-07，kimi-webbridge + dev 服务）

- 假平台：`tools/fake-business-platform/services.sh restart platform` 后加载当前代码；`business_denied` 场景返回 `{"code":9002,"msg":"权限不足"}`。
- 使用 Console WebChat 入口 `http://localhost:5173/chat/2ebfbf9b-d7fd-46e9-be91-a867c4fb5494`，Agent `demo01`。

> S-11 早先行记录的是 A 方案之前的分类文案；最终 agent 收尾以 S-12 为准。S-01 早先行记录的是“成功调用/结果重复”时代的证据；按失败场景专用后，成功轮询不再触发停止，当前以 S-13、`test_runner.py` 的失败重复用例和 `test_finalization_render.py` 的 `repeat_count` 用例为准。

| 场景 | Run | 结果 |
|---|---|---|
| S-01 重复 9002 | `87a9124d-fd2e-4066-be42-1918e31678f3` | workspace 连续返回 `{"code":9002,"msg":"权限不足"}`；第 2 次后 `RUN_NO_PROGRESS` 停止。用户正文：原因“Agent 反复执行同一操作…”、说明“平台拒绝了当前访问（权限不足）”、平台返回 `code=9002，权限不足`、下一步；无 `TOOL_CALL_REPEATED`。运行详情保留 `TOOL_CALL_REPEATED` 和原始证据。 |
| S-01 Skill 自查 | `e4b5c331-8e8c-4ee3-b5eb-f21c061b96b4` | `daily-duty-report-mssp-local` 查询 event_table 得到 9002；模型自行说明权限不足、未取得数据，没有死循环，Run 正常完成。 |
| S-01 原始问法 + 0.1.4 event-only | `3af2aad4-3c9e-43f0-b64d-9868d7319156` | 技能新增 `events-only` 并上传 0.1.4；原始问法最终正文显示“平台取数失败”、权限不足、`code=9002` 和下一步；无 Agent 内部码。 |
| S-02 无 code | `320a641a-7df4-42f7-a4a8-c9ab802c3c01` | 人工构造的 `printf '{"error":"permission denied"}'` 被模型识别为字面文本，未按错误重试；该项未被强制触发，宿主不依赖 code 的行为由收尾单测覆盖。 |
| S-04 正常完成披露 | `e4b5c331-8e8c-4ee3-b5eb-f21c061b96b4` | 模型已自行说明 9002；无关的 execute 失败不再追加空泛“另有步骤未成功”，避免干扰正常回答。 |
| S-05 具名场景 | 直接控制面 | `business_denied` 返回 9002/权限不足；`page_unavailable`、`page_denied`、`missing_code`、`invalid_shape`、`event_total_conflict` 由 `tests/tools/test_fake_mssp_scenarios.py` 和 `tests/agent_worker/test_local_report_skill.py` 覆盖；`__control/reset` 可复位。 |
| S-11 HTTP 401（A 方案前） | `ae0886f3-786d-42eb-a4a7-36f7480220ec` | A 方案前记录：正文“平台登录态失效或认证失败”“平台返回：HTTP 401”，下一步“请重新登录”。A 方案后以 S-12 为准。 |
| S-11 HTTP 403 | `dca3a17b-5723-4a07-abfa-1ef26385eed1` | event_table 返回 403；正文“平台拒绝了当前访问（权限不足）”“平台返回：HTTP 403”；无 Agent 内部码。 |
| S-11 HTTP 503 | `ecbd31a6-021b-447d-8bf7-90123dfa4b45` | event_table 返回 503；正文“平台暂时不可用或限流”“平台返回：HTTP 503”，下一步改为“请稍后重试”，不再提示核对权限。 |
| S-11 业务码 9001 | `2dc28b12-9125-4bf9-8c94-e388aa707464` | event_table 返回 `code=9001（请求参数错误）`；模型换日期对照一次后收敛；正文含“请求参数或数据格式不正确”和 `code=9001`。 |
| S-11 缺少业务码 | `02afac12-d6b0-4e56-a3c0-86a57dac2282` | 响应无 `code`；Skill 报“平台响应缺少业务码”，正文说明并给出“联系管理员核对平台对接配置或返回数据”；不再显示 `code=None`。 |
| S-11 响应结构异常 | `b490d17a-2938-486a-a4d8-ddc484bcb528` | 响应缺少事件列表；正文“平台响应结构异常”，下一步指向平台对接排查。 |
| S-11 总数冲突 | `59a1432b-b6d2-426f-bc3c-1bb97fb7c38c` | `total=0` 但返回一条事件；正文“平台分页数据不完整或冲突”，不把该条当有效结果。 |
| S-11 第 2 页 503 | `0edd8609-e706-4d77-a6af-c9cfd1b9989e` | 客户 9003 有 150 条事件，第 1 页成功后第 2 页返回 503；正文报告取数失败、HTTP 503 和稍后重试，不输出半份统计。 |
| S-11 第 2 页 9002 | `b7f7ac38-a1a1-4d8e-b979-249ebeb09e03` | 客户 9003 第 2 页返回 9002；正文含权限不足、`code=9002` 和权限处理建议。 |
| S-11 空数据 | `3fbfeec6-aace-4d23-9d24-fa9ea61670a2` | 客户 1003 正常完成，回答安全事件总数 0、二级类型无，不产生失败收尾。 |
| S-12 业务码 9002 | `a7fd3e36-4e59-4787-96e5-59107bd5449b` | 正文“平台返回：接口返回错误 code=9002（权限不足）”，下一步统一通用文案；无 Agent 内部码。 |
| S-12 HTTP 503 | `17a7cb9f-20d4-48d5-be02-2179d7aae499` | 正文“平台返回：接口返回 HTTP 503（服务内部错误）”，下一步统一通用文案。 |
| S-12 HTTP 401 | `c1242942-accb-4dae-bb2e-0d1e01f19cd4` | 正文“平台返回：登录态失效或认证失败（HTTP 401）”，下一步统一通用文案。 |
| S-12 缺少业务码 | `10874fc8-39bb-48ed-b0d0-4fdf1c257e6e` | 正文“平台返回：平台响应缺少业务码”，下一步统一通用文案。 |
| S-12 未登记业务码 7777 | `07e121eb-e527-43bc-b186-f0e2bbc73dd1` | 正文“平台返回：接口返回错误 code=7777（未知异常）”，下一步统一通用文案；未改 agent 代码即可展示。 |
| S-12 catalog 化后 9002 | `acc5bead-68a4-4e28-82b9-c19c87a4b48f` | `render.py`/`failures.py` 文案迁入 `config/agent-messages.yaml`；正文“原因：工具 execute 执行失败”“平台返回：接口返回错误 code=9002（权限不足）”，下一步统一；无 Agent 内部码。 |
| S-13 9002 归一化 | 本地 Skill 0.1.8 | `{"error":{"code":"SKILL_EXECUTION_FAILED","message":"接口返回错误","retryable":false,"platform":{"code":"9002","message":"权限不足"}}}` |
| S-13 HTML 502 | 本地 Skill 0.1.8 | `{"error":{"code":"SKILL_EXECUTION_FAILED","message":"接口返回非 JSON（HTTP 502）","retryable":false,"platform":{"code":"HTTP 502","message":"响应不是 JSON"}}}`；HTML 未进入用户正文。 |
| S-13 纯文本 403 | 本地 Skill 0.1.8 | `{"error":{"code":"SKILL_EXECUTION_FAILED","message":"接口返回非 JSON（HTTP 403）","retryable":false,"platform":{"code":"HTTP 403","message":"响应不是 JSON"}}}` |
| S-13 空 body | 本地 Skill 0.1.8 | `{"error":{"code":"SKILL_EXECUTION_FAILED","message":"平台响应缺少业务码","retryable":false}}` |
| S-13 框架解析 | 单测 | `test_finalization_render.py` 覆盖归一化 `platform`、安全 `message`、原始平台 JSON 不再被识别；`AgentErrorEnvelope` 契约测试覆盖缺失 code。 |
| S-13 message_key | Skill 0.1.10 + 单测 | Skill 错误封套带 `message_key`（如 `skill.error.fetch_failed`/`skill.error.missing_code`）；`test_finalization_render.py` 验证 zh-CN/en-US 按 Run locale 取词条，未登记 key 回退到安全 `message`。 |
| E-01 原事故 | `87a9124d-fd2e-4066-be42-1918e31678f3` | 未出现 200 轮/15 分钟；2 次重复即停止；用户能看到权限阻塞、平台码和下一步。 |
| S-06 企微失败（协议探针） | `b053897b-2300-48b9-b303-104082831ccc` | 本地企微协议探针 → Connector → Gateway → Runtime 真实链路；企微最终回复与 WebChat 一致，含“权限不足”和 `code=9002`，无 Agent 内部码。 |
| S-06 企微失败（真实 UI） | `2fc80a7d-ef8e-4108-afe6-c5ff703555f1` | macOS UI 自动化在“fluxion测试”会话发送；回复表格显示客户 1002 安全事件取数失败、`code=9002（权限不足）`、二级类型无数据；无 Agent 内部码。 |
| S-06 企微原始问法（0.1.5） | `a9c4f961-6534-4732-a051-79f35315ac9e` | 在“fluxion测试02”干净会话发送原始问法；Skill 0.1.5 自动解析“河北机电”并执行 events-only；最终正文：平台取数失败、权限不足、`code=9002`、下一步；无 Agent 内部码。 |
| S-07 企微正常 | `e09ea5ca-5016-460e-a4f3-a56b2fa28d61` | 企微收到“我在线，随时可以帮你查数据…”；无补充失败说明。 |
| S-08 无 code | `4ebf451a-8a7f-4472-9138-5013f0a256ec` | 企微链路；平台返回 `{"error":"permission denied"}`（无 `code`）。模型明确说明取数失败、不可把 0 当结果，并给出权限处理建议；未出现 Agent 内部码。 |
| S-09 无关失败 | `e4b5c331-8e8c-4ee3-b5eb-f21c061b96b4` + 单测 | 模型正常回答；无关 execute 失败不再追加空泛补充说明，仅运行记录可见；`test_pending_generic_failure_without_a_concrete_cause_is_not_shown` 覆盖。 |
| S-10 预算 | 单测 | 预算收尾带阻塞和直白原因由 `test_budget_stop_reports_the_actual_blocker_and_error_message` 覆盖；未在浏览器强制长 Run。 |

> 2026-12-07 13:20 WebChat 聊天 Token 失效，S-13 的 Skill 0.1.8 未重跑浏览器；已由本地 Skill 命令、假平台场景和 runtime 单测覆盖。拿到有效 Token 后补一条 WebChat E2E。

## S-06 企微入口重复平台拒绝

- **前置**　企微 Connector 连接到本地协议探针，消息经真实 WebSocket、Gateway、Runtime 链路进入 Agent；假平台 event_table 返回 9002。
- **步骤**　从企微侧发送与 S-01 同型的重复命令，读取最终企微回复。
- **期望**　与 WebChat 相同的收敛和文案；用户可见平台 `code=9002`/权限说明，不出现 Agent 内部码。

## S-07 企微入口正常回复

- **前置**　同上。
- **步骤**　发送“你好，请用一句话确认你在线”。
- **期望**　企微收到正常回复，不出现补充失败说明。

## S-08 无 code 的平台错误

- **前置**　平台返回 `{"error":"permission denied"}` 或纯文本权限错误，没有 `code`。
- **步骤**　通过 Skill/workspace 发起查询并重复。
- **期望**　不依赖 `code` 判断；用户看到直白权限原因；运行记录保留原文。

## S-09 无关工具失败

- **前置**　主任务成功，但同一 Run 中有一个与结论无关的工具失败。
- **步骤**　完成一次成功查询，同时制造一个无关的 execute 参数错误。
- **期望**　用户正文不追加空泛“另有步骤未成功”；失败只在运行记录。

## S-10 预算停止带真实阻塞

- **前置**　多个不同失败交替出现，最终达到轮次预算。
- **步骤**　发起需要多次查询的任务并注入失败。
- **期望**　除预算原因外，正文给出实际阻塞的直白原因；原始报文和技术码只在运行详情。
