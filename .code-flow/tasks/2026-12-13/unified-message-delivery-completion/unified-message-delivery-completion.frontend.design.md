---
design_template: frontend
---

# 统一消息与产物投递 · Console 设计

## 1. 文档控制

2026-12-13 · 设计评审稿 · [PRD](unified-message-delivery-completion.prd.md) · [后端与读模型](unified-message-delivery-completion.backend.design.md) · [人工场景](unified-message-delivery-completion.scenarios.md)

## 2. 需求与验收

US-01、US-02，FEAT-01 至 FEAT-04。用户可分辨执行是否结束、业务是否成功、正文与文件是否交付。管理员能在同一租户、同一任务范围内核对概览、详情、调度历史和导出。保持现有页面、权限、下载与导航。真实构建中以中文和英文验证；不会因查看状态或刷新而发消息。

## 3. 前端技术设计

### 3.1 技术与路由

沿用 React、TypeScript、Semi UI、react-i18next。继续在 task-schedule 的 TaskBasicDetails 和 ScheduleHistoryTable 使用同一 ExecutionResults。概览保留 overview-dashboard/components/AttentionSummary 到 /tasks 的现有入口。WebChat 沿用公共消息与附件展示；重连和刷新按已有消息身份合并，回执变化不生成新的助手正文。

### 3.2 组件和数据流

| 组件 | 输入与职责 | 验收 |
|---|---|---|
| CMP-01 ExecutionResults | 接受 services/schedules.ts 的 ExecutionResult。分别呈现 result_status、delivery_summary.status 和 intent_mismatch。复用 task.receipt.* 及 task.business.*，未知值走本地化兜底 | S-01、S-04、B-01 |
| CMP-02 ExecutionResults 内的 details | 多目标或有分项证据即可展开，包括所有目标同状态。按后端顺序区分同渠道目标，正文、附件序号与各自结论用文本表示。没有证据不推断 | E-02、B-02 |
| CMP-03 AttentionSummary | overviewService.ts 沿用 attention.failed_deliveries，展示所选时段根任务下失败的投递目标次数，仅计实际失败的提问，排除已回答、取消或过期引起的发送抑制、重试、未知或静默。沿用服务器数字，禁止对当前页求和 | S-04、B-04 |

services/tasks.ts 与 services/schedules.ts 共享 ExecutionResult；页面经原查询、详情和历史分页获取，不增加逐行取件、轮询、额外全局状态或新的聚合函数。响应跟随现有查询键更新；切换任务或租户立即清掉旧明细，迟到响应不得覆盖当前对象。导出由服务端生成，页面不重算。

### 3.3 即时对话文件卡片（API-04）

WebChat 使用 ChatPage、runState、MessageThread 与 webchatApi.ts。MSSWWeb 由外部宿主实现相同的可见行为，使用启用的入口和外部身份断言。仓库可验证 Gateway 的共用接口，宿主渲染需要在真实客户端验收。两个入口均在当前会话呈现卡片，后台任务的站内未读只按原通知规则处理。

| 时点 | 界面行为 | 验收 |
|---|---|---|
| 生成中 | ChatStreamingReply 收到 artifact.created 即显示 MessageAttachmentCard。沿用 attachmentVersionKey，在当前会话、当前 Run 内按产物与校验和合并，保留不同版本 | S-05、S-06 |
| 完成或失败 | WebChat 沿用 useTerminalRunRefresh 重读当前会话，普通输出从历史助手消息取得。mergeMessages 按 Run 与序号合并已完成消息，历史优先。提问、预览和最终回复各保留自己的正文 | S-05、E-04 |
| 重连、翻页或取消 | 从已应用事件序号续读，历史分页沿用首屏水位。取消保留停止提示和已发布文件，重开会话可从历史取回无正文卡片 | S-06、E-04 |
| 下载 | 展示名称、类型和大小，键盘可操作下载。createAttachmentDownloader 传当前会话、产物和卡片校验和。不可用时显示本地化提示，传输或保存失败允许重试同一版本 | B-05、E-04 |

ChatPage 同时渲染 MessageThread 与流式回复，withoutPersistedReply 当前只消除重复正文，空正文会提前返回。将附件判重独立于正文判断，按同 Run 已展示的助手附件版本过滤流式副本。只过滤本次渲染，保留尚未进入历史的文件。相同文件名、不同版本或其他轮次均不能互相覆盖。切换会话后忽略旧订阅和历史响应。禁止逐卡预下载或在取件失败后触发重新生成、企微转发。

### 3.4 接口契约与展示

API-03 的 DeliverySummary 保留 status、items、intent_mismatch。每个 DeliveryItem 仍代表一个目标，保留 target_label、status，增加有界 parts 数组，元素为 kind（TEXT 或 ATTACHMENT）、ordinal（正文为 0，附件从 1 开始）、status（DELIVERED、DEGRADED、FAILED、UNKNOWN、CANCELLED）。MSSWWEB 使用公共映射的 MSSWWeb，缺少标签时沿用 task.receipt.target 的本地化兜底。无分项证据返回空数组。仅在目标层呈现排队状态。后端仅对已有权限的明细返回安全字段，禁止下发路由键、外部用户 ID、敏感错误正文和签名地址作为状态标签。附件下载沿用受权产物入口。

- 一个目标的正文成功、第二个文件失败时，目标显示发送失败，展开显示已确认正文、附件顺序与可核实结局。已终止且未尝试的项显示已取消。已送达或降级与取消并存时目标显示失败，全部明确取消时显示已取消，存在不确定项时显示未知。多目标结局不同才显示 MIXED。业务“已完成”保持不变。
- 即时任务明确无路由且无交付记录时显示不主动推送。PENDING 显示待发送。已受理且仍在排队或发送时继续显示待发送。只有转交完成凭据却缺少对应发送记录时显示送达未知。DEGRADED 显示降级交付，不能暗示原文件已送达。配置关闭但有真实发送记录时展示记录和冲突提示。
- 复用 task.receipt.targets，新增正文、附件序号、同渠道目标序号和分项展开文案时同步 zh-CN.json、en-US.json。序号只用于同条消息内辨认。分项数量和顺序由后端冻结，同渠道按稳定顺序编号，禁止用状态排序导致序号跳动。

### 3.5 页面状态与可访问性

| 状态 | 处理 |
|---|---|
| 加载 | 沿用表格和侧栏加载状态，不提前显示失败或未知 |
| 空 | 无执行记录沿用空态；执行中且尚无最终交付记录时隐藏交付结论，终态缺证据显示未知；明确不推送和本次静默分开显示 |
| 错误 | 读取失败保留现有本地化错误和重新读取入口，禁止触发重投 |
| 成功 | Tag 配文字，异常不单靠颜色。沿用 taskDetail.css 与现有 token，长标签换行，窄屏保留展开入口。原生 details/summary 支持键盘，焦点留在当前行 |

## 4. 风险、回归与 Spec Compliance Matrix

NFR-PERF-01 分入口记录提交到首卡可见、重连到卡片恢复、历史首屏和下载耗时。显式发布与普通终态附件分组比较。另比较同页大小下请求数、首屏与展开耗时。保持折叠，分项只在展开时渲染；列表不加载二进制。NFR-REL-01 按实际收件记录验证界面，不能只检查文案。建议实施后运行：

```sh
npm --prefix apps/console-platform/frontend run typecheck
uv run python -m pytest -q tests/frontend/test_capacity_webchat_reply_stream_state.py tests/frontend/test_capacity_webchat_message_history_ui.py tests/frontend/test_scheduled_v2_console_ui.py tests/frontend/test_scheduled_v2_history_artifacts_ui.py tests/frontend/test_overview_services_contract.py tests/frontend/test_overview_i18n_contract.py tests/console_tasks/test_scheduled_v2_console_api.py tests/console_platform/test_overview_api.py tests/console_platform/test_execution_export_task_events.py
```

| 规则 | 设计落点 | 人工验证 |
|---|---|---|
| frontend/harness-frontend RULE-front-001、ui/harness-ui RULE-ui-001 | §3.1–3.2 复用服务层和页面组件 | S-04 |
| ui-detail/harness-ui-detail RULE-ui-detail-001、i18n/harness-i18n RULE-i18n-001 | §3.3–3.5 侧栏、文本、键盘 | B-02、B-04 |
| im/harness-im RULE-im-005、RULE-im-006、RULE-014、RULE-019 | §3.3 当前入口认证、回放和版本取件 | S-05、S-06、B-05、E-04 |
| im/harness-im RULE-015、RULE-019、secret/harness-secret RULE-001 | §3.1–3.3 复用消息身份、真实结局、脱敏 | S-03、E-01、E-02 |
