# 定时任务详情与执行结果 · 前端设计

2026-12-13 · 待评审 · [需求](schedule-draft-preview-ux.prd.md) · [后端契约](schedule-draft-preview-ux.backend.design.md) · [人工验收](schedule-draft-preview-ux.scenarios.md)

## 1. 范围与信息层级

服务经理在聊天中核对业务与计划，有权限的 Console 用户在定时任务详情查当前修订，在调度历史查每次执行。沿用 React、现有 SideSheet、Tabs、DetailGrid、StatusTag、DateTimeText 和任务详情样式。沿用现有导航，不增加页面。

### 聊天示例 · FEAT-01/02

用户主动提出“不要推送”时，已绑定企微也展示“结果保存在任务中心，不主动推送”。从推送改为不推送或恢复推送，预览显示变更前后去向。只改时间时保留原选择。沿用聊天草稿确认，无需新增渠道选择弹窗。见 B-04。

模型业务说明示例

> 导出 MSSW 全部在线客户的 Excel，仅保留客户ID、客户名称、负责人、服务项，汇总客户总家数和数据行数（不含表头）。

Runtime 预览示例，假设 WebChat 实际绑定企微

> **定时任务草稿 · 待确认，尚未生效**  
> MSSW 在线客户四字段明细导出  
> 2026-12-12 12:03（Asia/Shanghai），仅执行一次  
> 结果推送到你的企业微信  
> 回复「确认」使其生效，回复「拒绝」放弃草稿。

两段按消息到达顺序显示。WebChat 沿用 message.completed 与历史按 (run_id, seq) 合并，不二次解析、拼接、过滤或生成确认口令。正文归 Runtime。仅结果目标与来源企微会话一致时允许“当前企微会话”。NONE 显示“结果保存在任务中心，不主动推送”。不向 WebChat 详情增加内部 Prompt。

## 2. 详情交互 · FEAT-03

### 2.1 用户操作与回执 · FEAT-02

沿用聊天创建、修改和确认。Console 详情只读，不新增绕开预览确认的开关。结果位置由服务端 destination 驱动，前端不查询绑定列表推算历史目标。

| 用户操作 | 预览或回执文案示例 | 页面表现 |
|---|---|---|
| “不要推送，结果我自己看” | 结果保存在任务中心，不主动推送 | 结果位置为“仅任务中心” |
| “每天改到十点” | 结果保存在任务中心，不主动推送 | 沿用原设置，无投递变更行 |
| “以后推送到我的企微” | 结果位置从“仅任务中心”改为“你的企业微信” | 用户确认后刷新详情，历史行不改变 |
| “把报告换到另一个已绑定目标” | 展示可区分的原目标和新目标 | 不用相同渠道名掩盖收件人变化 |
| 目标不可用 | 原推送目标已不可用，请重新指定或选择仅保存在任务中心 | 保留已生效设置，不出现可确认的成功卡片 |
| 版本冲突 | 任务已变更，请按最新设置重新生成预览 | 重新获取详情，禁止客户端自动重试确认 |

关闭或改换目标时增加一条简短提示“对后续执行生效，已开始的任务仍按原设置发送”。若原设置为不推送，改为“已开始的任务仍按原设置处理”。不影响预览与确认在原聊天入口显示。

### 2.2 当前修订与历史分开显示

- 基本信息的“结果位置”取代重复的“投递意图”文案，保留 intent 作为数据。结果位置只说明计划安排，不标记送达成功。配置为 PUSH 但缺少安全标签时用已核实渠道，渠道也未知时显示“已配置的推送目标”。
- 历史行读取该次 delivery_summary。NONE 且没有相反证据时显示“不主动推送”，不显示红色错误。旧执行有发送记录时即使当前计划已关闭，也保留原回执。CANCELLED 为“发送已取消”，区别于发送失败和主动关闭。结果位置与当次发送事实冲突时展示实际状态及“配置与投递记录不一致”。
- 长文本、任务切换、结果状态和投递变更各复用现有组件与词条。测试 B-04、B-05、E-04 覆盖跨入口继承、版本冲突与失效目标。

### 2.3 配置正文

ScheduleDetailSideSheet 的基本信息保留名称、模式、时间，投递配置以“结果位置”显示。将原“指令”改成以下两项，跨整行排列。

| 字段 | 来源 | 行为 |
|---|---|---|
| 执行 Prompt（当前修订） | payload.kind 为 AGENT_TURN 时读取 payload.prompt | 默认显示前几行，溢出时可展开、收起。复制始终使用完整原文，保留换行和变量 |
| 原始请求 | detail.instruction | 原样展示本轮用户请求，如“改成一次行的定时任务吧19:50执行，” |

REMINDER 显示提醒正文，SKILL_PLAN 沿用技能配置，不渲染空 Prompt。自主执行缺少有效 prompt 时显示“执行配置不可用”，禁止以原始请求代填。使用纯文本节点、pre-wrap 及长词折行。复用现有复制控件，失败时允许手选复制。键盘可操作，展开按钮标注状态，收起后焦点留在按钮。

## 3. 调度历史与任务详情 · FEAT-06/07

在 ScheduleHistoryTable 原执行信息区下方显示业务和交付短标签，不挤占时间和跳转入口。TaskBasicDetails 在生命周期旁分列相同两项，保留结果正文、附件和既有下载入口。按当次 Execution 查看，历史不拿当前配置重算。跳过、未产生执行或夏令时事件保留原原因，不展示虚构业务结论。

| 数据 | 显示 |
|---|---|
| execution_status / Task.status | 保留已有运行状态，COMPLETED 仅表达执行结束 |
| result_status | done 已完成、progress 有进展、blocked 受阻、needs_attention 需关注、no_change 无变化。无记录显示“未记录” |
| delivery_summary.status | PENDING 待发送、DELIVERED 渠道已确认、DEGRADED 降级交付、FAILED 发送失败、UNKNOWN 送达未知、NOT_PUSHED 不主动推送、SUPPRESSED 本次静默、MIXED 各项结果不同 |

MIXED 展开 delivery_summary.items，逐项展示 target_label 与 status。仅在 delivery_summary.intent_mismatch 为 true 时显示配置冲突，不比较当前计划与历史。仅在附件列表有独立证据时展示附件差异。已登记的附件仍可查看，不以下载入口推断已推送。使用文字加状态颜色，业务受阻或需关注即使执行完成仍醒目可见。导出沿用现有入口，统计和诊断由服务端生成。

本次案例预期为“执行已结束 · 业务需关注 · 送达未知”，可在结果中看到未完成实时查询的原因。

## 4. 接口与状态

- modules/task-schedule/services/schedules.ts 同步 ScheduleDetail.destination、FireItem.result_status、delivery_summary。services/tasks.ts 的 TaskDetail 共用相同的类型定义。渠道及标签可空，状态以服务端枚举为准。安全目标呈现逻辑和结果标签放在 scheduleCatalog，沿用中英文词条。
- 沿用原服务层、详情和历史分页请求。切换详情、修订或关闭时重置展开状态，迟到响应不能覆盖新对象。加载沿用骨架，失败可重试，未授权不显示缓存内容。未知值展示“未知”，不输出原始 JSON。无新增轮询和逐行请求。
- 任务详情与历史按后端返回的业务、交付事实展示。列表操作权限只依赖原状态机，业务需关注不触发暂停或重试。复制内容以有权限用户当前已加载的修订为准。

## 5. 验证与规范

| 需求 | 回归检查 | 人工场景 |
|---|---|---|
| FEAT-01/02 | test_schedule_preview_contract、WebChat 消息历史去重、缺失标签与无推送 | S-01、S-02、B-01 |
| FEAT-03 | test_scheduled_v2_console_ui、test_task_schedule_services，覆盖三种 payload、折叠复制、切换及权限 | S-02、B-03 |
| FEAT-06/07 | history_artifacts_ui、execution_export_ui_contract，覆盖组合状态、旧记录、跳过与混合结果 | S-03、E-02、E-03、B-02、B-03 |

真实前端构建连接隔离服务，人工检查窄屏、键盘、长文本及中英文。遵循 ui-detail/harness-ui-detail#RULE-ui-detail-001、frontend/harness-frontend#RULE-front-001、#RULE-004、#RULE-005 和 i18n/harness-i18n#RULE-i18n-001。与 agent-tools-package 共用结果状态展示实现。
