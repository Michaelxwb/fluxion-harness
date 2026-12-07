# 企微聊天 Run 待确认与文本回答 · 前端设计

> v0.7 · 2026-12-04 · 评审中

> v0.7 最终口径：WebChat 继续复用现有确认卡、停止和会话恢复；ASYNC Skill 的参数校验/确认由聊天 Agent 完成，任务异常 Human 交互通过 `get_task` + `answer_task` 在对话里修复；不新增 `/answer-task` 命令。后台任务运行中 Human 交互由任务中心兜底。

## 1. 用户路径

| 场景 | WebChat 的操作与结果 |
| --- | --- |
| 首次提问 | 在现有对话内展示一张卡。记忆显示完整候选和「确认／拒绝」。普通提问依据现有字段显示按钮、多选或自定义输入；卡片内部继续使用 option ID。 |
| 回答 | 用卡片提交原问题的答案。提交中禁用重复提交。可重试错误保留当题输入和重试能力。旧题失效时锁定旧卡，当前仍待答的题目使用自己的卡和状态。 |
| 停止 | 等待期间在原位置显示「停止」，沿用现有停止确认和状态。停止成功后清理卡片，恢复同一会话的输入与发送。 |
| 刷新或重连 | 用现有会话详情及 SSE 恢复待答卡。已经回答、取消或过期的题目不会重新变为可操作。 |

企微端的文字提示、编号指令、纠错回执和退出路径由后端设计负责。WebChat 无需用户输入企微指令。ASYNC Skill 的参数校验/确认在聊天内完成；任务异常 Human 交互由 Agent 通过 `get_task` 查看、`answer_task` 回答，任务中心继续作为兜底。

## 2. 组件和状态

- **单卡片实例**。继续从 `ActiveRunState.confirmation` 在 `ChatMessageArea` 展示现有 `ConfirmationCard`。以 `runId + submission_id + source_event_id` 标识一次交互，同 Run 换题时清掉前一题的选择、输入、提交提示和消息幂等号。卡片的控制器按该身份约束请求与响应，迟到请求结果只属于发出时的题目。重试同一次提交复用原消息号。
- **唯一提交入口**。卡片按现有 `webchatApi.resumeRun` 发送选项值或输入及原身份。有可用卡片时，会话输入区显示「请在上方回答，或停止后继续聊天」，暂时拦住普通发送和上传动作，保留用户草稿，现有停止按钮可操作。只有已失效的记忆候选时恢复普通输入，服务端在处理消息时复核是否出现新题。
- **状态恢复**。复用详情、现有 SSE 游标和 Run 阶段。Run 离开等待阶段时清理当前卡和提交状态。当前卡到达显示的有效期，或收到服务端的旧题失效结果时，如果推送还没反映变化，按题目身份合并为一次现有会话详情刷新。新的可用卡可立即回答。详情确认当前没有可用卡时恢复输入。刷新期间保留停止操作。
- **模型上下文事实不进入前端**。后端新增的回答/关闭事实只服务模型续跑，不新增用户可见消息、不改变卡片历史、不改变会话详情渲染。前端不订阅新事件，也不展示内部 option ID。
- **运行中消息**。WebChat 在 Run 执行中继续禁用普通发送（现有 `runActive` 状态）；服务端 `RUN_BUSY` 的“上一条还在处理，这条暂未处理”提示作为多窗口/API 兜底。不新增排队、轮询或本地 pending 消息。
- **ASYNC Skill 预检与任务异常**。参数由聊天 Agent 在触发前校验/确认；WebChat 不新增确认卡或命令。任务 `WAITING_HUMAN` 时，任务中心沿用现有待处理详情与回答；聊天内由 Agent 工具处理，前端不新增 API、轮询或卡片。
- **错误与语言**。把无效选择、过期和网络错误显示在当前卡片。失效卡不可提交，网络错误可重试。可访问名称及固定文案接入现有前端 i18n。复用现有布局、按钮和输入控件。多窗口/API 兜底收到 `RUN_BUSY` 时显示专用文案：上一条还在处理、这条暂未处理、稍后回复可能和新问题无关；不复用通用失败提示。

代码落点见 [ChatPage](../../../../apps/console-platform/frontend/src/modules/webchat/ChatPage.tsx)、[确认卡及提交控制器](../../../../apps/console-platform/frontend/src/modules/webchat/components/ConfirmationCard.tsx)、[输入与停止](../../../../apps/console-platform/frontend/src/modules/webchat/components/ChatComposer.tsx)、[SSE 状态](../../../../apps/console-platform/frontend/src/modules/webchat/runState.ts)。

## 3. 性能与验收

复用现有 SSE 订阅和详情、resume、stop 端点。正常聊天与成功答题不新增请求、轮询或订阅；ASYNC Skill 的 preflight 在模型工具调用内完成，不新增前端请求；任务异常 Human 只在用户主动询问/回答时走工具调用。刷新限于发现卡片失效而阶段尚未更新的分支。用同一版本基线环境比较正常聊天首帧与等待卡可用时延。人工验证连续两道题、刷新、失效、旧卡、停止、ASYNC preflight 和异常 Human 回复，见 [验收场景](wecom-run-human-input.scenarios.md)。

对应约束为 `im/harness-im` 的 WebChat 同步受理和事件语义、`frontend/harness-frontend` 的服务层以及 `i18n/harness-i18n` 的固定提示本地化。
