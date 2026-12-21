# 定时任务预览：代码核查与方案评审

> 历史分析记录：本文的“单条 Runtime 最终回复”建议已被后续讨论替代。当前方案以 [PRD v0.3](schedule-draft-preview-ux.prd.md) 为准，保留两段式；生产证据见 [生产链路核查](schedule-draft-preview-ux.production-review.md)。

日期：2026-12-12。状态：分析建议，待产品复核；不是已批准的 design 或实现任务。

本次依据用户提供的 MSSW 会话、当前 PRD 和工作区代码核查。未读取该次生产 Run、Draft 或投递记录，因此能确认代码存在的问题，不能断言现场具体工具参数、发送顺序和执行依赖。

## 1. 结论

PRD 的产品目标正确，但“等待模型最终回复 → 抽取补充 → 合并预览 → 失败再兜底”不是当前最优路径。

建议采用：**Draft 保存成功后，在完整工具轮边界由 Runtime 用确定性预览结束这次草稿操作；预览就是最终回复。** 用户决策字段与执行配置分开投影，复用现有普通助手消息、终态投递与确认授权机制。

这比文字去重多改一个执行收口边界，但同时去掉额外模型总结、重复发送、总结失败、补充抽取和等待总结的延迟。不能把它包装成“只改一个 renderer”：Runner 当前没有成功工具直接完成本轮的通用出口，企微的终态收尾和确认送达检查也必须一起接通。

首期不做模型补充说明，不做相似度去重，不做任意 Cron 的自然语言翻译，不自动废弃较早草稿，不扩展成通用消息合并框架。

## 2. 已核实的根因与证据

| 问题 | 当前代码事实 | 对方案的影响 |
|---|---|---|
| 第二条回复是协议要求 | `task_tools.py::_submit_draft` 创建后立即 `_publish_preview`；`_next_step` 又要求模型再回复一句确认提示 | 改提示词只能降低重复，不能建立单条消息不变量 |
| 当前去重没有消除第二条消息 | `run_service.py::_drop_repeated_preview` 仅在正文逐字相同且标题匹配时替换为另一句提示 | 用户案例里的自然语言摘要不会命中；即使命中仍有第二条 |
| 完整执行计划进入正文 | Worker `draft_what` 对 `AGENT_TURN` 返回 `payload.prompt`，Runtime 原样渲染 `preview.what` | 根因是字段用途混淆，不是正文太长；截断可能删掉四列要求等关键约束 |
| 内部字段主动外发 | `render_schedule_draft_preview` 拼入 dependencies、budget；UPDATE diff 对一般值使用 JSON 序列化和截断 | 只删 CREATE 中的两行不够，UPDATE 仍会泄漏参数和内部标识 |
| 通道标识不是安全显示名 | Worker `delivery_target_label` 返回 `channel:external_user_id`，虽注释称安全标签，实际仍暴露不透明 ID | 必须从可信目标事实生成用户标签，不能把所有目标都替换为“本会话” |
| 时间字段不可直接本地化 | Worker `draft_when` 产生 `ONCE ...` / `CRON ...`；`SchedulePreview` 没有结构化 recurrence | 应传结构化 recurrence 并使用现有词条系统，不解析英文字符串前缀 |
| 展示名缺少事实来源 | 当前 `SchedulePreview` 没有 name；确认时 `create_name` 还允许确认请求名覆盖 Draft 名 | 展示名称应与实际将采用的名称同源，不能让模型最后一轮重新起名 |
| 完成路径会再发正文 | `_finalize_run` 写另一条 `ASSISTANT_MESSAGE`，并经 `write_run_notification` 入队终态消息 | 单条预览必须覆盖 canonical 历史和出站队列两处，不能只在前端藏消息 |
| 预览和终态的传输职责不同 | `message_delivery_pump.py::_delivery_message` 将 ASSISTANT 映射为普通 text，将 TERMINAL 映射为 terminal；Gateway 收到 Run 终态后把发送和 finish 留给持久投递链 | 单纯禁止 terminal push 会漏掉企微回复流的正常收尾 |

主要证据入口：

- [工具入口及回执](/Users/jahan/workspace/fluxion-harness/apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py:994)
- [预览渲染与发布](/Users/jahan/workspace/fluxion-harness/apps/agent-runtime/src/muad_agent_runtime/application/schedule_draft_events.py:120)
- [Worker 预览字段构造](/Users/jahan/workspace/fluxion-harness/apps/agent-worker/src/muad_agent_worker/application/schedule_drafts.py:678)
- [预览契约](/Users/jahan/workspace/fluxion-harness/packages/contracts/src/muad_contracts/scheduling.py:476)
- [Run 完成事务](/Users/jahan/workspace/fluxion-harness/apps/agent-runtime/src/muad_agent_runtime/application/run_service.py:4002)
- [逐字去重逻辑](/Users/jahan/workspace/fluxion-harness/apps/agent-runtime/src/muad_agent_runtime/application/run_service.py:4439)
- [传输消息分类](/Users/jahan/workspace/fluxion-harness/apps/agent-runtime/src/muad_agent_runtime/application/message_delivery_pump.py:577)
- [Gateway 终态只停流、不代发](/Users/jahan/workspace/fluxion-harness/apps/im-gateway/src/muad_im_gateway/application/inbound.py:1858)

### 2.1 长依赖列表不能直接认定为执行错误

`schedule_drafts.py::check_plan_materials` 在 `AGENT_TURN.tools_allow` 为空或为通配策略时，返回解析到的 owner 可用工具集合；显式指定时返回指定 allowlist。它不是运行时实际调用清单。

因此用户案例里的多个 Skill ID 可能来自继承工具策略，也可能来自显式 allowlist。没有现场 Draft payload，不能确定是哪一种，更不能据此把工具权限收窄为单个 Skill。这个任务需要查询、生成文件、校验、交付，贸然收窄可能破坏执行。

本需求应隐藏内部依赖列表，保留原准入和权限语义。是否需要独立治理工具授权范围，须另查现场数据，不能混入预览优化。

### 2.2 现有用户需求字段可以直接复用

`ScheduleJob.instruction` 和工具 schema 均约定保存用户原始需求；`payload.prompt` 保存自主执行所需的完整指令。已有两类字段，不必增加第三份模型摘要作为权威输入。

首期优先展示已有 name 与 instruction，允许适当分行，保留范围、字段、交付物和结果统计要求。这个案例的原始需求已经足够短；不需要再调用模型压缩。

但 UPDATE 不能只展示“改到明天”这样的本轮 instruction：必须结合更新后的完整配置与用户可理解的差异。不能通过一句短摘要证明执行 prompt 与用户意图完全一致；完整执行配置仍须可审计。

## 3. 方案比较

| 方案 | 能解决什么 | 代价或缺口 | 结论 |
|---|---|---|---|
| 提示词禁止复述 + 现有逐字去重 | 部分措辞噪声 | 仍存在两条发送路径，非确定性 | 不采用 |
| 先发预览，模型继续跑，最后丢弃正文 | 部分重复正文 | 流式内容可能已外发；多付一轮模型成本；空回复、其他结果和终态 finish 仍需处理 | 不作为最终方案 |
| 当前 PRD：等模型总结，提取补充再发布 | 可组织为一条最终预览 | 新增补充过滤、等待、模型失败兜底；自然语言去重不能证明语义不冲突 | 不推荐首期 |
| 完整工具轮结束后，确定性预览直接作为最终回复 | 重复、噪声、额外总结延迟及其失败来源 | 需最小的成功收口信号，贯通完成事务、投递与授权 | 推荐 |

推荐方案不是在工具 handler 中抛异常、伪造取消或使用失败 STOP。应在现有完整工具轮、结果持久化和 checkpoint 边界收口；Kernel 不识别 `draft_schedule` 业务名，只消费宿主提供的成功完成事实。

## 4. 推荐行为与实现边界

### 4.1 一份权威回复贯穿完成、历史、投递与确认

建议的正常路径：

1. 模型提交 Draft；Worker 完成现有校验并保存 Draft，业务查询和导出尚未执行。
2. Runtime 保存工具结果及 Draft 引用，完成本批工具调用的结果收口。
3. 对已完成的草稿操作，不再请求模型生成“草稿已创建”总结；Runtime 从 Draft 事实渲染最终预览。
4. 在 Runtime 完成事务里写入唯一预览消息、Run 终态及唯一出站意图。预览仍为 `ASSISTANT_MESSAGE + message.completed`，保留 draft ID、hash、expiry 等内部确认证据。
5. WebChat 实时与历史按同一个消息身份展示；企微用既有 terminal 传输把同一份预览发出并关闭原回复流。
6. 下一条真实用户“确认/拒绝”，仍绑定用户输入前最近已展示的预览；企微还必须证明送达早于用户动作到达。

“唯一出站意图”必须落实到同一个稳定交付身份，不能先按 draft key 发 text、再按 run terminal key 重发同一正文。建议预览 canonical 事件继续使用既有 Draft 幂等身份，出站统一复用既有 Run terminal 交付键，并持久保存两者的精确关联；停止工具侧独立的预览 text 投递。终态通知继续用于收件箱和状态收敛，不额外建立第二条正文交付。这样复用现有 terminal 发送、重试和 finish，具体关联字段需在 design 中明确。

这里会影响 `draft_authorization.py::_preview_was_delivered`：当前查询把 kind 固定为 ASSISTANT。改成 terminal 传输时，授权必须继续精确绑定这份 canonical 预览对应的交付事实，并保留回执截止时间、同目标校验和竞争消息检查。**不能接受任意终态回执作为草稿已送达的证明。**

Worker 与 Runtime 不是同一个事务。Worker 已建 Draft、Runtime 尚未完成的崩溃窗口，应复用现有创建幂等键和持久工具事实恢复；不引入双写兼容层，也不把只存在进程内的 pending preview 当恢复来源。

### 4.2 内容按来源投影，避免事后黑名单过滤

| 用户看到的字段 | 权威来源与呈现要求 |
|---|---|
| 状态 | 草稿待确认，尚未生效；不声称已经执行或已发送文件 |
| 名称 | Draft 将采用的有效名称；与确认创建的命名规则同源 |
| 内容 | 优先使用 instruction；保留用户指定范围、字段、交付物、数量口径。UPDATE 结合完整配置生成差异 |
| 计划 | 从结构化 recurrence 取类型；中文“仅执行一次”或“按 Cron 计划执行”，英文相应词条 |
| 时间 | 使用已有 first_fire_at 与 IANA 时区；ONCE 不再同时重复显示两遍同一时间；CRON 保留首次触发 |
| 结果位置 | 与可信来源路由相同才显示“本会话”；其他目标使用已解析的安全业务标签；NONE 如实说明留在任务中心 |
| 确认方式 | 统一由 Runtime 模板提供一次，不能让模型再拼一遍 |

`SchedulePreview` 需要携带用户投影所需的有效名称、需求文本及结构化 recurrence；直接复用现有契约类型，不增加独立 cron parser 或新摘要服务。是否继续保留无消费者的派生 `when` 字符串，应按实际调用者清理，不保留新旧两套用户渲染逻辑。

内部 payload、dependencies、budget_source、dispatch_check 保留作执行与诊断事实，不进入用户正文。PRD 不能把“已有这些字段”写成“Console 当前一定存在完整展示页面”；本轮未验证这一点。

UPDATE 只展示用户可理解的变化：名称、时间、内容要求、目标、工作日限制；不再将 payload/tools/context 原样 JSON 化。影响执行但难以解释的配置变化至少明确提示“执行配置已调整，详见任务详情”，不能无声隐藏。

原始用户需求本身可能合法包含工具名、JSON 或预算要求，所以“正文永远不得出现 argv/预算 等单词”不是可靠安全契约。应约束**平台不得把内部字段和技术执行计划自动拼入预览**；凭据等敏感内容仍遵守已有脱敏边界。

### 4.3 不扩大到多草稿状态机

同一 Draft/hash 的重放必须复用同一消息；不同 Draft 不能只因为同属一个 Run 就被视为重复。

PRD 的“只留最后一个，并让前面草稿失效”会改变任务状态及用户意图。用户可能确实请求两个任务；失效已展示 Draft 也不是纯显示优化。当前授权已经只取最近预览，不回退更早 Draft，没必要为了消除复述去批量改状态。

建议首期把保证写成“单个草稿操作只产生一份权威预览”。多任务请求沿既有能力处理；若要提供一次确认多个任务，应单独定义批量确认产品语义。

成功收口只能发生在完整工具轮边界，不能看到任意一个 Draft 成功就静默抛弃同批其他工具结果、失败或用户要求的另一项工作。混合请求的后续工作处理，是 design 必须明确的边界，不能仅凭 `draft_id` 存在就强制把整个 Run 判成功。

### 4.4 失败与时间边界

- 没有成功保存 Draft：走正常错误/澄清路径，不生成可确认的成功预览。
- Draft 已保存而公开预览未提交：恢复或显式报告预览未能发布；不把当前无条件 `_next_step` 的“已经发布”提示继续给模型使用。
- 预览已提交而企微投递未成功：保留待投递/失败事实，确认门禁继续阻止无送达证据的操作；PUBLISHED 只证明事件已提交，不等于 DELIVERED。
- Run 被取消、失约或同批关键工具失败：沿既有终态和错误披露，不因为有 Draft 就掩盖失败。已保存 Draft 与 Run 状态分别如实记录。
- 恢复时 Draft 已过期，或 ONCE 指定时刻已过去：重新核验权威时间与状态，不自动把 12:03 改成“现在”或下一天；确认仍使用 Worker 的权威校验。
- 不再发生额外模型总结，也就不需要正常路径附加“说明生成失败，预览仍可确认”。

流式前言需明确口径：模型在调用工具前已经公开输出的文字，不能靠事后去重保证用户从未见过。首期不为这项需求全局缓存普通对话流。若要求连瞬时前言也绝不出现，必须增加发送前的工具轮文本暂存策略，并单独评估首字延迟；提示词不是硬保证。

## 5. 建议修订 PRD 的内容

| PRD 项 | 建议 |
|---|---|
| FEAT-01 | 改为预览本身是草稿操作的最终回复，删除“等模型最终总结再合并”的约束 |
| FEAT-02 | 不强制一句话；要求保留用户决策条件。明确 CREATE 与 UPDATE 均只投影用户字段 |
| FEAT-03 | 保留本地化；增加结构化 recurrence 来源，ONCE 消除重复时间行 |
| FEAT-04 | 首期删除模型补充说明；明确的限制/风险由宿主事实和词条呈现 |
| FEAT-05 | 保留内部诊断事实；不承诺未经验证的新 Console 展示功能 |
| 多 Draft 边界 | 删除自动失效和 last-wins，区分重试同一 Draft 与多个独立草稿 |
| 模型失败边界 | 区分创建失败、发布失败、投递失败与 Run 失败，不统称说明生成失败 |
| 单条消息指标 | 同时检查 canonical 助手消息、WebChat 实时/历史、企微持久交付；说明前言与混合请求边界 |
| 兼容性 | 保留已经发生的历史事实；需要可运行的旧 pending 数据时使用明确数据迁移，不加双渲染兼容分支 |
| 非范围 | Schedule 触发/执行状态机仍不改；Runtime 成功收口、投递分类和确认交付绑定必须列入范围 |
| 前置假设 | `draft_schedule` 不是唯一入口；还需覆盖 draft_schedule_update、promote_run 及 Worker API 的调用者 |
| Spec 引用 | 当前 im 规则实际 ID 是 RULE-012/016/019，PRD 写成 RULE-im-*；补充 worker/harness-worker#RULE-011 授权约束 |

## 6. 影响面与验收证据

| 层 | 必须覆盖的内容 |
|---|---|
| Contracts / Worker | SchedulePreview、有效名称、instruction、recurrence、路由标签、UPDATE diff；所有构造 fixture 与契约消费者 |
| Runtime 工具 | CREATE / UPDATE / promotion 共用的 `_submit_draft`，工具回执、发布失败、幂等重放 |
| Agent Core / Executor | 完整工具轮成功收口、结果/审计/checkpoint 顺序；不得改坏普通回复、失败、取消、挂起、续行 |
| Runtime 完成与投递 | 单个 canonical 预览、单个出站意图、终态通知、空回复判断、崩溃恢复 |
| 确认授权 | 绑定同一份预览和交付事实；原入站消息身份、回执时间、乱序/UNKNOWN/竞争消息、跨用户/租户隔离 |
| Gateway / Connector / WebChat | 复用原消息与终态协议；真实企微原回复流完成、失效后投递，网页实时/重连/刷新一致 |
| 配置与文档 | api-messages 的中英文词条、当前预览契约/渲染测试及 PRD；后续 Task 声明测试和必要 Spec Delta |

最有价值的回归是：

1. 用户给出的 MSSW 请求作为固定 fixture：原始执行 prompt 留在内部，用户预览保留全量、四字段、家数/行数、本会话和单次时刻；创建时不执行查询、导出或文件交付。
2. 草稿成功后模型若还被调用就让 fake model 失败，用调用次数证明不需要第二次总结；同时断言一份助手预览、一份出站正文及正常终态。
3. zh-CN/en-US × ONCE/CRON × CREATE/UPDATE；UNKNOWN diff 不直接输出原始 JSON；“本会话”不覆盖显式其他目标。
4. 草稿保存后、预览提交前崩溃；预览提交后、投递回执前崩溃；同一身份恢复不新增 Draft、不重复入队。
5. 实际送达早于确认才授权；失败/UNKNOWN/迟到回执/竞争预览一律不得放宽。拒绝不创建 Schedule。
6. 空模型正文、有其他工具结果、同批失败、多 Draft、取消、过期、单次时刻已过；普通非草稿 Run 行为不变。
7. 人工在企微及 WebChat 验证实时、刷新、重连、确认/拒绝；企微特别检查状态占位正确收尾，不再出现一条摘要加一条预览。

本轮执行现有基线：

```text
.venv/bin/python -m pytest tests/agent_runtime/test_schedule_draft_preview_render.py tests/frontend/test_schedule_preview_contract.py -q
5 passed in 5.21s
```

这些测试只证明当前渲染与契约基线可运行，不证明推荐方案已实现，也不覆盖生产企微复现。

## 7. 本次会话的目标预览示例

以下是建议用户文案，不是本轮真的创建了定时任务，也不是已经执行的结果：

> 定时任务草稿（待确认，尚未生效）  
> 名称：MSSW 在线客户四字段明细导出  
> 时间：2026-12-12 12:03（Asia/Shanghai），仅执行一次。  
> 内容：查询 MSSW 全部在线客户，导出 Excel，仅保留客户ID、客户名称、负责人、服务项四列，排除其余字段；结果说明客户总家数和 Excel 数据行数（不含表头）。  
> 结果发送：本会话。  
> 回复「确认」使任务生效；回复「拒绝」放弃草稿。

不显示“当前基线 46 家”：这是历史信息，不能当作未来执行的校验标准。执行时家数以实际查询结果为准；本轮也没有核验 MSSW Skill 的 stdout 契约或 Excel 生成能力。

本次仅新增这份分析，未修改 PRD、Spec 或业务代码，未进入 design/TASK/finish/archive。下一阶段应先按上述取舍复核 PRD，再形成正式设计。
