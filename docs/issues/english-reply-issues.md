# Bot 英文回复问题清单

核查日期为 2026-12-09，代码版本为 `9be595a8`。01 历史语言偏好已确认为预期行为。以下缺陷的验收前提是本轮有效回复语言为英文；中文提问、中文文件名和上游中文错误本身都不应触发语言切换。

## 已复现的问题

| 编号 | 触发条件 | 实际结果 | 修复后的验收条件 |
|---|---|---|---|
| 02 | 英文租户触发附件数量限制，上游返回已经渲染好的中文错误 | 网关实际发送“一次最多接收 5 个附件” | 英文回执保留真实数量上限和处理结果，覆盖上游已渲染错误的分支 |
| 03 | 工具执行失败，业务平台返回错误码 `9002` 和中文原因“权限不足” | 即使关闭技术详情，用户可见的正文仍包含 `Platform response: code=9002, 权限不足` | 用户可见的失败原因使用英文，并保留可用于排查的错误码 |
| 04 | 英文租户的入站消息因网关排队过载被拒绝 | 实际发送“当前消息较多，请稍后重发” | 用户收到英文的繁忙提示和重发指引 |
| 05 | 终态投递收到正文为空的取消事件，读取租户设置失败 | 已有测试复现回退文本“当前任务已停止”。入站阶段读取设置失败也显式指定中文兜底 | 英文租户在设置服务短时不可用时，取消和入站失败提示仍能使用英文 |
| 06 | 英文场景中进入计划预览、记忆确认或确认输入无效的流程 | 文案目录中有 5 项英文值直接包含“确认”或“拒绝”。相关解析代码也使用中文指令 | 英文提示给出可执行的英文操作词，并验证用户按提示输入后确实能确认或拒绝 |
| 07 | 网关收到附件类型拒绝码，按单项或整批失败生成回执 | 单项实际输出 `Unsupported attachment type ({type}).`，整批重发提示也包含字面量 `{type}` | 两种路径都给出完整英文说明。有类型信息时显示实际值，缺少时仍能生成完整句子 |
| 08 | 英文 Bot 场景中，请求参数无效，API 收到中文页面语言头或缺少语言头 | 已在 HTTP 层复现：422 的 `msg` 为“请求参数校验失败”。该次错误是否原样送达聊天窗口待端到端核对 | 保留 HTTP 422 和 `COMMON_VALIDATION_ERROR`，英文对话最终展示 `Request validation failed`，包括上游已返回中文的情形 |

第 07 项是英文提示的完整性问题。相同网关入口下，文件过大、数量超限、取件失败和不支持的媒体消息已有英文回执通过测试。附件类问题复测时应同时覆盖网关直接拒收与上游拒收。

### 代码定位

- **01 · 历史语言偏好（预期行为）**　[语言裁决](../../packages/agent-core/src/muad_agent_core/memory/language.py) 与 [回复语言提示词](../../packages/agent-core/src/muad_agent_core/prompt/builder.py)。
- **02、04、07 · 网关回执**　分别定位到 `_reply_error` 的 `rendered_message` 分支、`_refuse_overloaded` 和 `_feedback_text` / `_receipt_text`。[网关入站处理](../../apps/im-gateway/src/muad_im_gateway/application/inbound.py)
- **03 · 平台错误正文**　`_platform_detail` 将平台返回的 `message` 放入已本地化的模板。[失败摘要渲染](../../apps/agent-runtime/src/muad_agent_runtime/application/finalization/render.py)
- **05 · 终态兜底**　[终态投递](../../apps/im-gateway/src/muad_im_gateway/api/delivery.py) 与 [设置读取失败回归用例](../../tests/gateway/test_delivery_locale_fallback.py)。
- **06 · 中英文确认流程**　涉及 `MEMORY_CONFIRMATION_INVALID`、`schedule_draft_preview_sent`、`schedule_draft_preview_footer`、`memory_confirm_footer` 和 `memory_confirmation_clarify`。[文案目录](../../config/api-messages.yaml) · [记忆确认指令](../../apps/agent-runtime/src/muad_agent_runtime/application/memory_proposals.py) · [计划确认解析](../../apps/agent-runtime/src/muad_agent_runtime/application/draft_authorization.py)

## WebChat 与 HTTP 错误的语言差异

系统设置了 Bot 回复语言，WebChat 页面另有界面语言。上传文件时，扩展名和大小校验可能在浏览器中直接结束，此时提示使用页面语言。前端请求也使用页面当前语言填写 `X-Locale`。因此，**系统设为英文、页面设为中文**是需要单独验收的组合。[页面语言来源](../../apps/console-platform/frontend/src/i18n/index.ts) · [上传预检](../../apps/console-platform/frontend/src/modules/webchat/hooks/usePendingSend.ts) · [请求头设置](../../apps/console-platform/frontend/src/api/client.ts)

进程内 HTTP 测试对同一个 `AGENT_NOT_FOUND` 错误得到了以下结果。浏览器实际展示尚待验证。

| 请求语言头 | HTTP 状态 | 返回的错误信息 |
|---|---|---|
| `X-Locale: en-US` | 404 | `Agent not found` |
| 仅 `Accept-Language: en-US` | 404 | `Agent not found` |
| `X-Locale: zh-CN` 且 `Accept-Language: en-US` | 404 | `Agent 不存在` |
| 无语言头 | 404 | `Agent 不存在` |

复测时分别检查浏览器上传预检、接口响应中的 `msg` 和最终聊天回执。三处可能使用不同的语言来源。

### 08 · HTTP 422 参数校验失败

在进程内用项目的 FastAPI 异常处理器向整数参数传入 `abc`。四次请求均返回 HTTP 422 和错误码 `COMMON_VALIDATION_ERROR`，仅改变请求语言头。

| 请求语言头 | 响应 Content-Language | 响应 msg |
|---|---|---|
| 无语言头 | zh-CN | 请求参数校验失败 |
| 仅 X-Locale: en-US | en-US | Request validation failed |
| 仅 Accept-Language: en-US | en-US | Request validation failed |
| X-Locale: zh-CN 与 Accept-Language: en-US | zh-CN | 请求参数校验失败 |

API 优先读取 `X-Locale`，其次读取 `Accept-Language`，缺省时使用中文。Console 会把当前页面语言写入 `X-Locale`。网关还可能直接发送上游已渲染的错误文本。回归时应以中文页面、英文对话触发一次无效请求，同时记录原始响应和最终回执，分别核对错误码、数值状态和可见文案。[校验异常处理](../../packages/api-kit/src/muad_api/handlers.py) · [语言中间件](../../packages/api-kit/src/muad_api/middleware.py) · [API 默认语言](../../packages/api-kit/src/muad_api/app.py)

## 测试记录与边界

- 网关英文专项共 **11 项，7 项通过、4 项失败**。失败项对应上游中文错误透传、过载中文提示，以及单项和整批回执中的类型占位符。具备仓库 Python 测试环境后，可运行 `python -m pytest -q tests/gateway/test_english_reply_policy.py` 复测。[专项用例](../../tests/gateway/test_english_reply_policy.py)
- 另有 **171 项已有用例通过**。一个前端用例因缺少 esbuild 跳过，一个依赖真实 Redis 的附件重投用例未完成。已有用例中部分断言验证的是当前行为，例如设置读取失败时回退到中文。
- 静态核查中，Agent 文案目录的 199 项均有英文值，英文值未检出汉字。API 目录的 196 项接口码和 96 项活动提示中，分别有 1 项和 4 项英文值含中文确认指令。动态插入的上游文本仍需通过渲染和投递测试检查。[Agent 文案](../../config/agent-messages.yaml) · [接口与活动文案](../../config/api-messages.yaml)
- **待真实对话验证**：在同一会话连续发送“帮我检查设备”→“请用中文总结”→“继续检查”，预期依次收到英文、中文、英文。该序列使用无历史语言偏好的用户。另在英文对话、中文页面的组合下上传不支持的文件，核对最终可见提示。
