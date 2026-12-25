# 需求：fluxion 接入命令审核能力（通用，具体提供方由配置决定）

> **给 fluxion 团队的需求说明书**，用于评估与排期。
> **命名解耦声明（贯穿全文）**：本文课题是"fluxion 接入**一种命令审核能力**"。文中出现的 `cmdinspect` / `adjudicate_command` 等只是 MSS 侧**当前**的实现名/工具名，**不代表 fluxion 要绑死这个具体实现**——未来可能被替换、改名或更换提供方。fluxion 侧的接入设计（尤其第八节）必须做到：**换一个审核能力提供方仍自动生效，代码不绑定任何具体 server/tool 名**。凡涉及"fluxion 应如何调用/依赖"的契约性描述，一律以能力角色 `COMMAND_ADJUDICATOR` + 配置映射表达；提及具体名处仅供理解当前对接对象。
> 背景：MSS 侧将提供命令审核能力（对 bash/sql/redis 等命令做 allow / block / review 三态判定），当前实现名 `cmdinspect`。本文列出 fluxion 侧为接入"命令审核能力"需要补齐的功能与改造点。
> 说明：MSS 侧文档中的 **`mss-claw` 即 `fluxion`**（同一对象，代码库 `fluxion-harness`），阅读时二者等同。
> 日期：2026-11-25（2026-11-30 按代码复核更新：见 2.6、2.7）

---

## 一、背景：我们提供什么，为什么找 fluxion

MSS 侧提供 `cmdinspect` 审核能力，负责**判定一条命令能不能执行**（规则 + 意图识别，输出 allow / block / review + 原因）。它**只做判定，不做执行、不做人工交互**。

fluxion 是命令真正执行与 Agent 交互的地方，所以**执行收口、人工确认、传输协议**这些必须由 fluxion 承接。本文就是把这些承接点讲清楚。

**能力提供方式**：`cmdinspect` 将以 **MCP（优先）/ so 库** 等方式提供，fluxion 侧按"调用一个审核能力"来抽象即可，不必绑死某种形态。

**与 fluxion「高危命令授权」的关系**：我们了解到该需求目前处于草稿阶段。建议**合流**——`cmdinspect` 做判定引擎，fluxion 做人工确认与挂起载体，避免两套并行。

---

## 二、能力接口速览（fluxion 调用的对象）

审核能力核心是一个"判定"调用：

```
输入: { command, input_form(命令/命令+自然语言/prompt), context(用户意图/平台/目标画像), policy_ref, command_id }
输出: { decision: allow|block|review, score, reason, source, command_id, trace,
        requiresHuman: bool, suggestedAction: execute|refuse|ask_user }
```

> **⚠ 字段边界（P1-3）**：上面是**审核能力提供方的原生接口**（如 cmdinspect），**不是 fluxion 要实现的契约**。fluxion 侧送审只组装最小集 `AdjudicationRequest{command_id, command_text, tool_name, source, effect}`，裁决只取经 `verdict_paths` 映射后的 `AdjudicationVerdict{decision, reason, raw_ref}`（以 `backend.design.md` §3.2.2 为准）。`input_form`/`context`/`policy_ref`/`score`/`trace` 等由审核工具自己处理，fluxion 不组装、不承接。

- `allow` → 可执行（`suggestedAction=execute`, `requiresHuman=false`）
- `block` → 禁止执行（`suggestedAction=refuse`, `requiresHuman=false`）
- `review` → 需人工确认（`suggestedAction=ask_user`, `requiresHuman=true`）；具体呈现须由 fluxion 走平台内置 `ask_user` 文本问答实现（一条待确认文本 + 文本回复），详见需求 3「触发机制」

fluxion 需要做的是：**在执行前调它、按结果决定执行/拦截/转人工、并把结果落审计**。

### 交互时序（正常 / 拦截 / 人工确认 / 审核失效 四条路径）

```mermaid
sequenceDiagram
    participant U as 用户在 chat
    participant F as fluxion
    participant C as 审核能力提供方
    participant T as execute(目标机)

    U->>F: 发起诊断诉求
    F->>F: Agent 生成命令
    F->>C: 审核请求(command, context)

    alt 审核返回 allow
        C-->>F: decision=allow
        F->>T: 执行命令
        T-->>F: 结果
        F-->>U: 回显结果

    else 审核返回 block
        C-->>F: decision=block + reason
        F-->>U: 拒绝执行（粗糙原因）

    else 审核返回 review
        C-->>F: decision=review + reason
        F-->>U: 出「待确认文本提示」(命令原文 + reason；命中规则/类别等由审核工具侧展示)
        U->>F: 文本回复 批准/拒绝
        alt 批准
            F->>T: 执行命令
            T-->>F: 结果
            F-->>U: 回显结果
        else 拒绝
            F-->>U: 拦截，理由回给 Agent
        end

    else 审核不可用(超时/连接/协议错)
        C--x F: 无有效裁决（fail-closed，不执行）
        F-->>U: 出「待确认文本提示」(降级人工)
        Note over U,F: 人工长时间无响应→超时 block
    end
```

> 关键：**审核不可用时不是静默放行/拦截，而是降级为人工确认（文本提示 + 文本回复）**；人工超时则 block（对应需求 2 与需求 4）。
>
> **注（fluxion 落地取舍）**：上图"审核不可用→降级人工卡"是审核能力提供方的通用期望。**fluxion 落地默认 `on_unavailable=FAIL_CLOSED`（快速失败明确报错、不静默全转人工，见 design NFR-REL-01）；降级转人工文本确认仅在 `on_unavailable=REQUIRE_HUMAN` 时发生。** 二者不矛盾，是"能力期望 vs 落地默认档位"的关系。

---

### 2.5 链路与拦截点（重要前提）

**完整链路**：

```
agent(fluxion) → 调 skill → 得出命令 → 命令通道 API（第三方）→ mss_server → mss_tool → 目标机执行
```

**三条硬约束**：

1. **命令通道是第三方、不能改**：它不会透传上下文元数据（用户诉求、skill、会话），且**有报文大小限制**（请求/响应包受限）。
2. **mss_server 侧的拦截只是过渡 / demo**，最终撤掉；**长期唯一的有效拦截点在 agent 侧（fluxion）**。
3. 因此**意图识别必须在 fluxion 侧完成**——只有这里能拿到"用户诉求 + skill + 生成的命令 + 上下文"；往下走只剩命令字符串，判不准。
4. **命令通道必须对命令原文零改写、逐条透传**（关键前提）：命令通道若对命令做拼接/转义/引号重写/多条合并/变量替换等任何改写，会出现"**fluxion 审的是命令 A，mss_tool 实际执行的是 A'**"，审核即失效。**必须与命令通道方书面确认：通道只搬运、不改写**。若通道无法保证，则 fluxion 侧须**审"最终下发形态"**（命令完全组装好，通道仅搬运）。**审的和执行的必须是同一条命令**，不可二者分离。

**推论（决定了需求怎么落）**：

- **上下文就地取、不下传**：fluxion 发起审核时本地装配上下文，一次性随审核请求传入；**不要指望命令通道帮传**。
- **审核结果不塞回命令报文**：过闸结果随命令下行只能带**极小字段**（如 command_id/token）；trace、风险摘要等**走独立回传通道**，不混进命令通道（否则撞报文限制）。
- **审的就是执行的那条命令**：fluxion 在命令**进入通道前**完成审核，且通道对命令**零改写**；命令一旦下行即锁定，不再变更。审核必须是命令进通道前的**最后一道判定**，禁止"先下发再补审"。
- **mss_server 拦截可拔除**：撤掉它不影响主链路（主闸在 fluxion）。

### command_id 的生成与透传（跨层契约，需与 fluxion 对齐）

双层闸（fluxion 侧主闸 + mss_server 过渡闸）的审计要靠**同一个 `command_id`** 串起来。约定：

| 事项 | 约定 |
|------|------|
| 谁生成 | **fluxion 侧**在发起审核时生成（全局唯一，如 UUID），作为审核请求入参传入；审核提供方内部**不另生成**，原样使用并回填审计 |
| 怎么下传 | 随命令经命令通道下行时**只带 `command_id` 这一个小字段**（符合"仅极小凭证、报文受限"约束）；trace、风险摘要等**不走命令通道**，走独立回传通道 |
| 下游怎么用 | mss_server 过渡闸用**同一个 `command_id`** 写审计；审核提供方的 `AuditRecord.command_id` 与之对齐，便于事后把两层记录关联为一条链 |
| 兜底 | 若命令通道无法透传该字段（极端受限场景），退化为"命令内容指纹"派生 id 对齐两层记录（相同命令同指纹）；仅为兜底，优先透传 |

> 结论：**`command_id` 由调用方（fluxion）生成、全链路透传单一值**，是双层闸可关联的前提；fluxion 需要保证下行链路能携带这一个极小字段。

```mermaid
graph LR
    A["agent(fluxion)<br/>🚦 主闸·意图识别在此"]
    CH["命令通道(第三方,不改)<br/>不透传上下文·报文受限"]
    S["mss_server<br/>拦截=过渡/demo"]
    T["mss_tool 执行"]
    A -->|"过闸后下发(仅极小凭证)"| CH --> S --> T
```

---

### 2.6 现状勘误：`ask_user` 现为普通文本问答（2026-12-08 复核更新）

> **⚠️ 更正（2026-12-08）**：本节 2026-11-30 版曾称"`ask_user` 已有结构化卡片载体（`ConfirmationCard` + `WebchatConfirmation`）"。**该结论已被后续代码推翻**——提交 `b02e7dff`「make ask_user a normal text question」把 ask_user 改为**普通文本问题**：一条 `ASSISTANT_MESSAGE`（`message.completed`），不再下发 `confirmation` 卡、不再用 `INTERRUPT_REQUIRED` 承载问答；前端 `ConfirmationCard.tsx` 组件已从仓库移除（`apps/console-platform/frontend/src` 内 grep 为零）。下方 2026-11-30 的细节**仅作历史记录保留**，与当前代码不符处以本更正段为准；真正的现状见 §2.6.1。

#### 2.6.1 当前真实形态（`ask_user` 普通文本问答）

1. `ask_user` 工具入参：`question`（必填）+ `options`（可选，`{id,label}` 仅作建议）+ `multi_select`（可选）；**不再有 `allow_custom`**。
2. 挂起时把题干渲染成**一条助手文本消息**（`ASSISTANT_MESSAGE` / `message.completed`），用户以**普通文本回复**作答：可回编号、可回选项标签、也可自由作答，任何非空回复都被接受并由模型结合题干解释（`human_question.py` `suspend` + `run_resume` 宽松消费）。
3. 不再有"点选卡片"交互；不再有 `confirmation` DTO 承载问答；`INTERRUPT_REQUIRED` 仅在 run-observability 时间线作为事件类型展示，不承载交互。
4. **审核待确认（review）同构**：落到 `COMMAND_REVIEW` 时呈现为一条待确认文本提示（命令原文 + `reason`），用户文本回复"批准/拒绝"，由 `normalize_decision` 收敛为 approve/reject（非法一律视为拒绝）。
5. `/task-center/pending` 仍不含 chat 的 `ask_user`（此项仍成立）。

**对本需求的真实影响（2026-12-08）**：需求 3/4 的"前置载体"是**普通文本问答**（题干 + 文本回复），不是结构化卡片。待办：① 把审核 review 结果接到该文本问答链路（呈现命令原文 + `reason`，文本回复收敛 approve/reject）；② 补降级编排链；③ 若要在"任务 tab"统一展示 chat 审核待办，需扩展 pending 接口。

> 以下为 2026-11-30 版历史记录（⚠️ 与当前代码不符，仅存档）：

**`ask_user` 的真实产品形态（当前代码，已核 file:line）**：

1. `WebchatConfirmation` 已支持结构化字段：`options`/`allow_custom`/`multi_select`/`free_text`（均在 `muad_contracts/webchat.py` 的 `WebchatConfirmation`）；选项类型 `WebchatConfirmationOption{value,label}`。
2. `ask_user` 工具入参支持 `options(id+label) / allow_custom / multi_select`（`human_question.py` 的 ask_user 处理），落库为 `RunInterrupt.options_json` + `proposal_json`，产出携带完整 `confirmation` DTO 的 `INTERRUPT_REQUIRED` 事件。
3. 用户选择以**结构化数据**回传（`resolution_json={"input","selections"}`，多选换行分隔、`run_resume` 逐项校验）。
4. 前端有可渲染的确认卡 `apps/console-platform/frontend/src/modules/webchat/components/ConfirmationCard.tsx`（无状态展示单元，渲染 options/多选/受控输入）。

因此，原"勘误"的大部分结论需纠正：

- **"没有问答卡片" → 已不成立**：卡片载体（`ConfirmationCard` + `WebchatConfirmation` 结构化字段）已具备。
- **"没有结构化回传" → 已不成立**：选择以结构化 `selections` 回传 Agent。
- **`/task-center/pending` 仍不含 `ask_user`（此项仍成立）**：im-gateway `task_center.py` 的 `list_pending` 只走 `TaskCenterService`（定时任务的 HUMAN/NEEDS_ATTENTION），**不含 chat 的 `ask_user`**。所以 chat 内的 review 待办仍**不能**靠它汇总。
- **"外部平台结构化接口" 仍缺**：`ask_user` 尚无对外（BFF/外部平台）的统一待回答列表接口。

**对本需求的真实影响（2026-11-30 版，⚠️ 已被 2026-12-08 更正推翻，仅存档）**：

| 受影响处 | 当时的现实 | 剩余缺口 |
|----------|-------------|----------|
| 需求 3 触发机制 | `ask_user` 当时能弹结构化卡片（options=批准/拒绝），用户点选并经结构化回传 | 缺"审核结果驱动弹卡"的接线 |
| 需求 4 降级链路 | 卡片载体已可复用 | 缺降级编排：不可用→fail-closed→人工→超时 block |
| 职责分工「chat 审核卡」 | fluxion 有可复用的结构化卡片/选项回传载体 | 直接做"审核卡内容 + 审核联动" |
| `/task-center/pending` | 仍只含定时任务，不含 `ask_user`（**此项仍成立**） | 若需汇总 chat 的 review 待办，需另建统一 pending 视图 |

> 结论已过期：2026-12-08 起前置载体是**普通文本问答**（非结构化卡片），见 §2.6.1。

---

### 2.7 代码实现现状核对（2026-11-30）

> 以下按当前代码逐条核对 6 项需求 + 附加项。**`cmdinspect` / `adjudicate_command` 在 `apps/` + `packages/` 代码中零引用**（仅本需求文档出现），故接入尚未开始；下表区分"能力载体已具备"与"业务接入未做"。

| 需求 | 状态 | 证据锚点 |
|------|------|----------|
| 1. 执行前统一审核 | **未实现** | 内置执行类只有**一个** `EXECUTE_TOOL`（`skill_tools.py` 的 `execute`，单 `ToolDefinition`、`effect=EXTERNAL`，按 `target` 分 `workspace`/`draft`/`skill` 三支）**加 MCP 下发**，均无审核，**统一收口在 `ToolExecutionPipeline.prepare_execution`**；MCP 执行处硬编码 `policy_decision="ALLOW"`（`mcp_runtime_adapter.py` 的 tool-result 归一化处）；技能内自执行命令可绕过 |
| 2. 审核失败 fail-closed | **未实现** | 无审核调用点，无"拿不到 allow 不执行"兜底；`mcp_runtime_adapter.py` 现有逻辑仅为 MCP 传输错误归一化 |
| 3. chat 人工审核确认（review→确认） | **载体已具备，联动未接** | 载体：`human_question.py` 普通文本问答（`b02e7dff` 后不再有 `ConfirmationCard`/`WebchatConfirmation` 卡片）；联动：审核裁决未接入，无 review→ask_user 接线 |
| 4. 降级链路（不可用→fail-closed→人工→超时 block） | **未实现** | `source=unavailable`/`review` 字段零引用；`RunInterrupt.expires_at`（`human_question.py`）是问答超时，非审核超时 block |
| 5. 后台/定时任务禁高危 | **未实现** | `schedule_promotion.py` 仅调度推导与变量绑定，无 `requiresHuman`/review 拦截 |
| 6. MCP 多传输（stdio/SSE） | **仅 HTTP** | `mcp_client.py` 钉死 `httpx.AsyncClient`；`_decode_sse` 仅解析 HTTP 响应体 SSE，非独立传输；`stdio` 零命中 |
| 附加：审核能力接入形态 | **未接入** | 无承载审核能力的外部依赖配置（server/skill/测试），审核能力提供方尚未登记 |
| 附加：`command_id` 生成/透传 | **未实现** | 仓库 `command_id` 均为 IM 投递/记忆幂等语义，与审核无关 |

**收敛后的真实待办清单**（按落地顺序）：

1. 在审核能力提供方（任意外部实现，经 `capabilities.role=COMMAND_ADJUDICATOR` 登记）上声明入口工具与 `request_map/verdict_paths`，进入 ToolRegistry；fluxion 代码不绑定具体 server/tool 名。
2. 在 `ToolExecutionPipeline.prepare_execution`（所有执行类 handler 的统一收口）的 policy 处插入审核判定（按能力角色解析提供方），堵住技能自执行绕过（无需逐点改 `skill_tools.py`）。
3. 审核调用 fail-closed：提供方异常/超时/未登记时，fluxion 侧兜底"拿不到 allow 不执行"。
4. 把 `review` 接到 `ask_user`（用现有文本问答出"待确认文本提示"：命令原文 + `reason`，文本回复批准/拒绝）。**注：提示仅取 `reason`，更丰富的风险摘要（命中规则/类别/AI意图/建议动作，对方能力支持时）由审核工具侧自行展示，fluxion 不承接（P1-1，见 design §3.2.2）。**
5. 补降级编排：不可用→转人工文本确认→超时 block（与现有问答超时区分）。
6. 定时/无人值守任务遇 review 命令禁止下发。
7. 生成并透传审核 `command_id`，供双层闸审计关联。
8. （P1）扩展 MCP 客户端支持 stdio/SSE 传输。
9. （如需）扩展 `/task-center/pending` 或新建统一视图，把 chat `ask_user` 并入待回答列表。

---

## 三、fluxion 需要补齐的能力

### 需求 1：执行前必须过审核（P0）

**现状**：`execute` 工具直接执行命令；技能内部自执行命令可能绕过任何卡点。

**要做**：
- 在 `execute` 执行前统一调用审核能力（经能力角色解析的提供方，不绑定具体实现）判定；
- 非 `execute` 路径**禁止**直接执行命令（堵住技能内部自执行）。
- 保证"所有执行都经过同一个审核点"。
- **审核对象必须是最终下发形态**：审核的命令文本与经命令通道到达 mss_tool 执行的命令**逐字节一致**；依赖"命令通道零改写"保证（见 2.5硬约束 4），否则 fluxion 侧须在组装完成后自审最终形态。

**验收**：任意命令执行前都有一次审核记录；绕过 `execute` 无法执行；审核所用的命令与 mss_tool 实际执行的命令一致（抽查对账）。

---

### 需求 2：审核调用失败必须按"不放行"处理（P0）

**现状**：MCP 工具失败被当作普通工具失败，按 `retry_safety` 重试或放弃，**不会**自动转成"命令不放行"。

**要做**：
- 审核调用超时/连接失败/协议错误时，**不得执行命令**（fail-closed）；
- 审核提供方（经其 MCP 壳）应尽量保证**异常时也返回合法裁决（block/review）而非抛错**；但 fluxion 侧也要独立兜底：**拿不到"allow"就不执行**（不依赖提供方自觉）。

**验收**：断开审核服务，命令不执行。

---

### 需求 3：chat 内的人工命令审核（P0，新增）

**现状**：fluxion 已有通用 `ask_user` 文本问答（题干 + 文本回复，见 2.6），但**尚无"chat 中逐条高危命令人工确认"的业务联动**——即没有代码把审核结果转成待确认提示。此外还有定时任务草稿确认（`ScheduleConfirmService`）、记忆确认（`MEMORY_CONFIRMATION`）；确认面为 `WEBCHAT / WECOM / MSSWWEB`。

**要做**：
- 审核结果为 `review` 时，在 chat 中出**待确认文本提示**；
- 提示展示：命令原文 + `reason`（一句话审核原因）。**（注：这里"风险摘要"指审核能力侧可展示的富信息——命中规则/类别/AI意图/建议动作；fluxion 只取 `reason`，富信息由审核工具侧展示，不进入 fluxion 契约，见 design §3.2.2。）**
- 用户**文本回复"批准/拒绝"**；
- 批准 → 继续执行；拒绝 → 回退，理由回给 Agent；
- 结果回填审核侧（`by=human`）。

**验收**：review 命令出现待确认文本提示；回复"批准"才执行，回复"拒绝"则拦截。

### 触发机制（关键：MCP 工具无法自己挂起）

审核能力以 **MCP 工具形态**接入（具体工具名由配置决定，当前实现示例为 `adjudicate_command`；fluxion 不绑定该名），而 MCP 工具在 fluxion 里是**被动调用型**的工具——它只能返回一段结构化结果给模型，**本身没有能力挂起回合、等待用户输入**。fluxion 里"停下并提问"是**平台内置 `ask_user` 工具独有**的能力（走 `HUMAN_INPUT` 挂起 → `SuspensionResume` 恢复）。

> ✅ **前置载体已就绪（见 2.6，2026-12-08 复核）**：`ask_user` 已是**普通文本问答**（一条助手文本消息 + 文本回复），用户以文本作答。因此"走 `ask_user` 出待确认文本提示（文本回复批准/拒绝）"**现在可直接落地**，无需再等前置载体。
> ⚠️ 唯一仍需注意：`/task-center/pending` **仍不含 `ask_user`**（只含定时任务 HUMAN），若要在"任务 tab"统一展示 chat 审核待办需另行处理（见 2.6）。

因此"review → 人工确认"的分工必须是：

- **审核 MCP 工具**：只负责判定，并在返回里明确标注是否需人工；
- **fluxion agent**：看到"需人工"信号后，**走平台内置 `ask_user`**（或等价确认面）真正呈现待确认提示、等待用户文本批准/拒绝；
- **不要**指望 MCP 壳直接呈现——它做不到。

为让 fluxion 侧**无需解析自然语言就能判断**，审核工具的响应（经配置映射到统一裁决，字段名由 `verdict_paths` 决定，不绑死具体名）除 `decision/score/reason` 外，**稳定附带两个语义字段**：

| 字段 | 取值 | fluxion 应做什么 |
|------|------|------------------|
| `requiresHuman` | `true` | **必须**走人工确认：走 `ask_user` 出待确认文本提示，不得直接执行 |
| `requiresHuman` | `false` | 无需人工：`suggestedAction` 为 `execute` 则执行、`refuse` 则拦截 |
| `suggestedAction` | `execute` / `refuse` / `ask_user` | 直白动作建议，与三态一一对应 |

映射关系：`allow → execute / requiresHuman=false`；`block → refuse / requiresHuman=false`；`review → ask_user / requiresHuman=true`；审核不可用（`source=unavailable`）同样 `requiresHuman=true`。

**验收补充**：fluxion agent 在 `requiresHuman=true` 时**改调 `ask_user`** 而非直接执行命令；后台/定时任务（unattended，无人在场）遇到 `requiresHuman=true` 时按需求 5 直接禁止下发（因为无人可答 `ask_user`）。

---

### 需求 4：审核失败的降级链路（P0）

**问题**：审核能力不可用时怎么办？

**定论**：走"**fail-closed → 人工降级 → 超时 block**"三段：

```mermaid
flowchart LR
    A["审核不可用/超时"] --> B["不放行自动执行"]
    B --> C["出待确认文本提示"]
    C -->|"文本回复批准"| D["执行"]
    C -->|"文本回复拒绝"| E["拦截+理由"]
    C -->|"长时间无响应"| F["超时 block"]
```

- 不静默放行、不静默拦截，而是**转人工**；
- 人工长时间无响应 → 超时降级 block；
- 审计标注 `source=unavailable` / `by=human` / `timeout`。

> ✅ `ask_user` 普通文本问答已具备（见 2.6），"出待确认文本提示"可按文本问答实现；本需求剩余的缺口是**降级编排本身**（不可用→出提示→超时 block 的串联），载体不再是障碍。

**验收**：断审核 → 出待确认文本提示；无人回复 → 超时 block；有完整审计。

---

### 需求 5：后台/定时任务禁止高危命令（P0）

**现状**：后台任务无人实时确认。

**要做**：定时/后台任务若含会落到 `review` 的命令 → **禁止下发**（或强制先交互确认后才允许建定时）。

**验收**：含高危命令的定时任务被拒或强制先确认。

---

### 需求 6：MCP 客户端支持多种传输（P1）

**现状**：`mcp_runtime_adapter.py` 走 httpx（HTTP）传输。

**要做**：
- 扩展支持 **stdio / SSE**，与传输无关地调用审核工具；
- 配合 `cmdinspect` MCP 壳的"协议层 + 传输层"分层（我们负责壳侧多层，fluxion 侧客户端支持即可）。

**验收**：能以非 HTTP 传输连上审核 MCP 并完成判定。

---

## 四、需要与 fluxion 共同确认的点

| # | 事项 | 我们的建议 |
|---|------|-----------|
| 1 | 高危授权是否与 cmdinspect 合流 | 合流：cmdinspect 判定、fluxion 确认载体 |
| 2 | 审核失败语义 | fail-closed → 人工降级 → 超时 block（需求4） |
| 3 | 能力提供形态 | 先 MCP(HTTP) 跑通，预留 so 库/其他传输 |
| 4 | 人工审核界面 | 复用现有 `ask_user` 文本问答（载体已具备），新增"执行审查"待确认文本提示（命令原文 + reason）与文本回复批准/拒绝；无需先补载体 |
| 5 | review 超时阈值 | 默认 1 小时，做成可配置；后台场景直接禁（需求5） |
| 6 | `ask_user` 文本问答能力（**前置，已就绪**） | 2026-12-08 复核：普通文本问答（题干 + 文本回复）已具备（`b02e7dff`）；仅 `/task-center/pending` 仍不含 `ask_user` |

---

## 五、建议的落地顺序

```mermaid
flowchart LR
    S1["1 接入审核能力<br/>（按角色解析提供方）"] --> S2["2 执行前审核<br/>+ 失败 fail-closed"]
    S2 --> S3["3 chat 人工审核确认<br/>（review→文本确认）"]
    S3 --> S4["4 降级链路<br/>（挂→人工→超时block）"]
    S4 --> S5["5 后台禁高危"]
    S5 --> S6["6 stdio/SSE 传输扩展"]
```

---

## 六、职责分工

| 能力 | MSS（cmdinspect） | fluxion |
|------|-------------------|---------|
| 命令判定（规则+意图） | ✅ 提供 | 调用 |
| 三态裁决 | ✅ 提供 | 消费 |
| 审计数据产生 | ✅ 产生 AuditRecord | 落地存储 |
| 执行收口 | — | ✅ execute 边界保证 |
| 人工确认交互 | — | ⏳ `ask_user` 文本问答（题干 + 文本回传）**已具备**（见 2.6）；待做：把 review 接到 `ask_user` 出待确认文本提示、补降级编排、按需扩展统一 pending 接口 |
| MCP/传输 | ✅ 提供 MCP 壳（协议+传输分层） | ✅ 客户端多传输 |
| 后台任务约束 | — | ✅ 禁止高危定时 |

> 有问题随时对接 MSS cmdinspect 侧；接口契约与判定规则由 MSS 维护，fluxion 侧只需按上述需求承接执行/交互/传输。

---

## 七、批量/多机场景：任务管理通用化（2026-11-30 补充，本期先不做）

> 前六节解决的是"**单条命令**怎么接审核"。但风险排查场景是 **N 台机 × M 条命令**的批量执行，其中会有大量 `review`。本文补充该场景的承载问题与改造思路。与 MSS 侧 `cmdinspect.batch-review.md`（批量 review 处置）、`cmdinspect.fluxion-task-generalization.md` 对应。

### 7.1 核心判断：批量排查不应在 chat 里承载

chat 是**同步、线性、一问一答**；风险排查是**多机器、多分支、长事务、需并行查看与批量操作**。形态错配，导致：chat 里弹 N×M 条 review 会淹没/卡死；无法看进度、按机器分组、批量审批。

**结论**：chat 只做入口（下发意图→建任务→返回 task_id）；**任务页做工作台**（进度/机器/意图识别/审批）；core 只做逐条判定。

### 7.2 现状：fluxion 里"任务"是两套并行模型

| 维度 | Runtime 域（对话 Run） | Worker 域（TaskExecution） |
|---|---|---|
| 核心表 | `runtime.conversation` / `run_record` / `canonical_event` | `task.task_execution` / `task_schedule` / `task_human_interaction` |
| 谁用 | **webchat 对话实际执行于此** | 后台任务、定时任务 |
| 层级 | Conversation → 多 Run（同会话仅 1 活跃）→ 事件流（无 step 表） | Schedule → Fire → TaskExecution → 子 TaskExecution（item_key 扇出） |
| 执行位置 | agent-runtime **进程内**（不经 worker） | agent-worker 按 lease 领取 |
| 人工介入 | `RunInterrupt` + `WAITING_INPUT`，`/runs/{id}/resume` | `TaskHumanInteraction` + `WAITING_HUMAN`，`/human-interactions/{id}/respond` |
| 页面 | **无独立任务页**，仅会话内 SSE 流 | **有** `task-center`（三组） |
| 进度 | 离散 stage 状态机 + 工具相位，**无百分比** | counts/children |
| 多机 | ❌ 单 agent_id | ❌ 单 agent_id + 单 lease（"多目标"仅投递渠道） |

两套靠 `TaskExecution.source_run_id` 单向松耦合。

### 7.3 三个硬缺口

1. **webchat 对话无"任务"实体**：对话里"排查这批机器"只变成一个 `Run`，无异步、可挂起、可多机编排的 Task 容器；`task-center` 与对话是两条线，"chat 下发→建任务→任务页看进度"链路不存在。
2. **无"多机器"概念**：两套均单 agent_id、单 lease；`TaskType.BATCH` 只是单池父子扇出，非多机并行。
3. **进度非条目级**：只有"正在执行 X + 秒表"，无"某机第 N 步什么结论"的逐条视图；风险排查恰需机器×命令×裁决明细。

### 7.4 改造思路：抽象编排层，不合并底层模型

通用化 ≠ 把两套揉成一个大 Task（执行模型根本不同：进程内 vs worker 池、事件流 vs 状态表）。应在"任务"概念上做**抽象编排层**：

- **Task（编排容器）**：一个 Task = N 个 target（机器）× 排查计划（M 步）；补缺口 2（按 target 扇出）。
- **TaskItem（条目级结果）**：每个 (target, step) 一条，承载 机器/命令/裁决/意图识别(score/operation)/状态/追踪 `commandId`。补缺口 3，任务页展示核心。
- **chat→Task 桥**：webchat 消息处理加"排查意图→建 Task→返回 task_id"分支（普通对话仍走 Run），复用 `TaskClient.submit_task` 通道。
- **任务页扩展**：`task-center` 增加"风险排查任务"类型（机器矩阵 × 步骤 × 裁决明细 × 审批队列）。
- **审批统一呈现**：`RunInterrupt` 与 `TaskHumanInteraction` 在任务页**视图层**统一展示（底层各自保留）。
- **灵活性**：排查计划与处置策略可配置/可插拔（基线风险/应急/合规用不同模板与 review 处置：人审 / 自动拒绝引导）。

### 7.5 批量 review 的处置（承接 MSS `batch-review.md`）

- 简单场景：人审（经 `ask_user` 呈现待确认文本提示 + 文本回复，见需求 3）。
- 风险排查/批量场景：倾向**自动拒绝 + 引导重试**——不问人，直接拒绝让 LLM 换安全方式（避免 N×M 条 review 淹没；但拒绝须带方向性引导，防 LLM 绕过）。
- 无人值守/定时任务：遇 review 直接禁止下发（见需求 5）。
- 处置策略与拒绝-重试回路由 fluxion 侧承担；core 只出三态，零改动即可支撑。

### 7.6 待决问题

1. 多机扇出模型选型：扩展 `TaskExecution targets[]` vs 新建 `RiskScanTask` 编排层。
2. chat→Task 触发条件：关键词 / agent 主动建任务 / 显式命令。
3. 审批归属：任务内审 / 全局审批中心 / 混合。
4. 计划模板与处置策略的配置形态（谁维护、怎么下发）。
5. 批量任务的收敛语义：部分成功 vs 整体原子。

---

## 八、通用化审核卡点设计（审核能力提供方不可变依赖、可替换）

> 本节回答两个关键设计质疑：**① 怎么保证"执行类调用前必经审核"且所有执行路径都绕不过；② 怎么做到"替换审核能力提供方仍自动生效"，审核逻辑不绑定任何具体外部依赖。** 设计遵循 `harness-mcp` RULE-mcp-001（Streamable HTTP、catalog 由 discover-tools 维护、server 级注册、MCP tool 必须进统一 ToolRegistry）与 snapshot 冻结口径。**本节是设计稿，待评审，尚未落地。**

### 8.0 先通俗讲一遍：这套东西到底怎么运转

把"审核"想象成机场安检，fluxion 是登机口，"审核能力提供方"是安检机。

1. **所有旅客都得过同一道安检门（唯一卡点）**。现在 fluxion 里 AI 想执行命令有好几条路（直接执行、技能里执行、别的工具执行），但它们**最后都汇到同一个"登机口"**（代码里叫 `ToolExecutionPipeline`）。我们不新增门，而是**在这道必经的门上加一台安检机**——所以不存在"某条小路绕过安检"。
2. **拿号排队、核对身份（冻结 + 审跑一致）**。旅客进门前先"拍照存底"（把这次要执行的命令和它的参数冻结下来，生成一个 `command_id`）。**安检机看的和最后真正登机的是同一张脸**（审的命令 == 跑的命令），防止"审的时候是好人、登机时换了人"。
3. **安检机是一台"插槽"，不是焊死的（可替换）**。门上的安检机不是固定某个型号——它认的是"**这个插槽里插了一台安检机**"这个事实（能力角色 `COMMAND_ADJUDICATOR`），至于插的是哪家、型号叫啥、怎么操作，**全写在配置里**。换一台新安检机，只要在配置里登记"我是一台安检机 + 怎么用我"，fluxion 代码一行不用改。
4. **三种放行结果**：
   - **绿灯（allow）** → 直接过，执行命令；
   - **红灯（block）** → 不让过，把理由回给 AI，AI 可以换个方式再来；
   - **叫人工（review / requiresHuman）** → 这台命令太敏感，安检机不敢拍板，**在聊天里出一条待确认文本提示让人文本回复"批准/拒绝"**。人回批准才执行。
5. **安检机坏了怎么办（fail-closed）** → 拿不到绿灯就**一律不让过**（宁可错杀），绝不"机器坏了就随便放行"。
6. **一次航班内安检机不变（冻结快照）** → 一架飞机起飞前确定好用哪台安检机，飞行途中不换——保证这趟里"按什么规矩审"是一致的、可复盘。换安检机只影响下一趟航班。

**流程一句话**：AI 要执行命令 → 走到唯一入口 → 取冻结参数+编号 → 交给"插槽里的安检机" → 绿/红/人工三选一 → 绿了才真正执行；安检机坏了就不放行；换安检机只改配置。

### 8.1 卡点选在哪：`ToolExecutionPipeline.policy` 是唯一必经闸

现有执行链（`packages/agent-core/src/muad_agent_core/tools/pipeline.py` 的 `prepare_execution`）是**所有工具调用的唯一收口**：

```
registry.get → jsonschema 校验 → validate_and_hook → gate → _blocked(policy) → run_prepared(handler IO)
```

- `execute`（含技能自执行 `target=skill`、`draft_shell`、`workspace_shell`）、MCP 工具、平台工具，**全部**经过 `prepare_execution`；`skill_tools.py` 的统一 `execute` 入口最终也被 runner 包进此 pipeline。**"技能内自执行命令绕过审核"在 pipeline 层本就不成立**。
- `policy` 在 **handler IO 之前**运行；policy 拒绝 → `POLICY_DENIED`，handler 不执行。
- `policy` **已在用**：`executor.py` 构造 pipeline 时传入 `_frozen_tool_policy(request)`，当前只做"技能有效性/参数"静态校验。

**结论**：审核不新增卡点，而是**叠加进现有 `policy`**——把审核做成 policy 的一层装饰器。这样天然覆盖全部执行路径、新增工具零改动。

### 8.2 硬约束：policy 需改异步

`policy: Callable[[PreparedToolCall], ToolPolicyDecision]` 目前是**同步**；审核能力的 MCP 调用是 **async HTTP**。`prepare_execution` 本就处于异步上下文、在 handler 之前，**将 policy 改为 `async Callable` 并在 `_blocked` 处 `await`** 是最干净的方案（仅一处改动）。不采用"同步查缓存表"方案（有竞态、复杂）。

### 8.3 通用化核心：按"能力角色"定位审核能力提供方，而非按外部实现硬编码

> **命名解耦声明（重要）**：fluxion 侧审核逻辑**不得出现任何具体的外部实现标识（server key 或工具名）**——它们是外部系统的当前实现，未来可能被替换、改名甚至更换提供方。代码只认**能力角色 `COMMAND_ADJUDICATOR`**；具体由哪个外部服务承担、用哪个工具、参数/响应结构如何，**全部来自配置**。下文出现的任何具体名称都只是**中性示例占位**，不代表实现依赖。

**问题**：若审核调用里写死某个固定的外部服务/工具名，替换外部实现即失效、无扩展性。

**设计**：审核逻辑只认一个**声明的能力角色** `COMMAND_ADJUDICATOR`，具体由哪个外部服务承担、用哪个工具、参数/响应如何映射，全部**配置化**。

**(a) 在 MCP server 记录上增加 `capabilities` 声明**（`control.mcp_server` 新 JSONB 字段，需迁移；不借用 `auth_config_json`，保持语义干净）。下例中的 `server_key`/`tool`/字段名**均为示例**：

```jsonc
{
  "key": "<任意 server key，示例：某审核服务>",        // 由 deploy/Console 配置，代码不感知其值
  "capabilities": [
    {
      "role": "COMMAND_ADJUDICATOR",                  // 唯一被代码识别的契约标识
      "tool": "<该 server 上的审核工具名，示例：任意>",   // 由配置给出，换名/换工具不改代码
      "request_map": {                                 // fluxion 调用 → 该工具入参 的字段映射
        "<工具入参字段>": "command",                    //   值 = fluxion 内部字段名，如 command/target/command_id
        "...": "..."
      },
      "verdict_paths": {                               // 该工具响应 → 统一裁决 的字段映射
        "decision": "<响应中表示判定的字段路径>",
        "requires_human": "<表示是否需人工的字段路径>",
        "reason": "<表示原因的字段路径>",
        "suggested_action": "<表示建议动作的字段路径，可选>"
      },
      "unavailable_flag": "<可选：响应中标识"审核不可用"的字段>" 
    }
  ]
}
```

**替换审核能力提供方 = 在任一 server 上声明一条 `role=COMMAND_ADJUDICATOR` + 填它自己的 `tool`/`request_map`/`verdict_paths`。fluxion 代码零改动。** 换 server、换工具、改名、换字段结构都只动这条配置。

**(b) Runtime 按 role 解析审核能力提供方**：

```python
adjudicator = catalog.find_role("COMMAND_ADJUDICATOR")        # 扫 enabled 且声明该 role 的 server
if adjudicator is None:
    return block_fail_closed("no adjudicator configured")     # 需求2
result = await mcp_client.call(adjudicator.server_key, adjudicator.tool,
                               build_request(call, adjudicator.request_map))
verdict = parse_verdict(result, adjudicator.verdict_paths)     # → AdjudicationVerdict
```

约束：**同一租户同 role 唯一**（DB 唯一约束，避免歧义）。

**(c) 统一内部契约**（审核逻辑只依赖它，与具体 MCP 解耦）：

> **⚠ 契约以 design 为准**：以下为本节草案。**最终契约以 `mss-command-inspector-integration.backend.design.md` §3.2.2 为准**——已收敛为最小必需集：`decision: Literal["allow","block","review","unavailable"]` + `reason` + `raw_ref`；`requires_human`/`suggested_action` 已并入 `decision` 语义（review 隐含需人工），`decision` 增加 `unavailable`（供 fail-closed）。附加信息（score/findings/trace 等）不进 fluxion 契约，由审核工具自己负责。

```python
# 草案（已废弃，以 design §3.2.2 为准）
@dataclass(frozen=True)
class AdjudicationVerdict:
    decision: Literal["allow", "block", "review", "unavailable"]  # 以 design 为准
    reason: str
    raw_ref: str  # 后端类型+版本，fluxion 后端填充
```

不同 MCP 的入参/返回差异，由 `request_map` + `verdict_paths` 声明式翻译到 `AdjudicationVerdict`；上层（决策映射、人工确认、审计）完全无感。

**(d) 可插拔审核后端（关键扩展性约束）**

> 要求：**审核能力"怎么实现"必须可替换，且上层代码零改动**。外部 MCP **只是当前的默认实现**；未来同一能力可能以内建形态提供——**core 包（进程内 Python 调用）或 so 动态库（本地 FFI 调用）**，届时直接接入、不再走 MCP。

**设计：定义统一的审核后端接口（adapter 契约），外部 MCP 是它的一个实现；内建 core/so 是未来另外的实现。**

```python
class AdjudicationBackend(Protocol):
    async def adjudicate(self, req: AdjudicationRequest) -> AdjudicationVerdict: ...
```

- **当前**：`McpAdjudicationBackend`——按 8.3 的 role 解析 MCP 审核官，`request_map/verdict_paths` 翻译（配置驱动）。
- **未来-内建 core 包**：`CoreAdjudicationBackend`——直接 `import` 审核 core 包、进程内调用，**无网络、无 MCP 配置**。
- **未来-so 库**：`SoAdjudicationBackend`——通过 `ctypes/cffi` 加载 `.so` 本地调用。

**三条铁律保证"换后端不换上层"**：

1. **上层（policy 卡点、判定映射 8.4、人工确认 8.1、审计 8.11）只依赖 `AdjudicationBackend` 接口，绝不依赖"它是 MCP"**。即：审核后端的选择是一个**工厂/工厂注册项**，由配置决定用哪个实现。
2. **`AdjudicationRequest` / `AdjudicationVerdict` 是稳定内部契约**——所有后端都入此、出此。外部 MCP 的 schema 差异靠 8.3 的 `request_map/verdict_paths` 吸收；core/so 后端按同一契约原生返回即可。
3. **fail-closed 与审计口径与后端无关**：无论 MCP / core / so，拿不到 `allow` 一律不放行（8.4）、审计字段一致（8.11）。**审计里的 `adjudicator_ref` 扩展为带后端类型**（如 `mcp:<key>@<rev>` / `core:<pkg>@<ver>` / `so:<path>@<hash>`），便于追溯是哪类后端裁决的。

**对落地的影响**：8.7 第 1/2/3 步都以"先做 `AdjudicationBackend` 接口 + 一个 `McpAdjudicationBackend` 实现"为形状——**接口先立、实现后补**。这样将来接 core/so 时只新增一个 Backend 实现 + 一条工厂配置，**不动 policy、不动人工确认、不动审计**。

### 8.4 判定映射到现有 pipeline

| 审核结果 | 映射 | 说明 |
|----------|------|------|
| `decision=allow` | `ToolPolicyDecision(True)` | 放行，handler 执行 |
| `decision=block` | `ToolPolicyDecision(False, reason, "COMMAND_BLOCKED")` | handler 不执行，错误回模型（模型可纠正换写法） |
| `requires_human=true`（review） | 抛"需人工确认"中断信号 | **不是 False**：由 runner 捕获→`ask_user` 出待确认文本提示→用户文本回复批准后**重放该调用重新进入 pipeline**（需求3） |
| 无可用审核能力提供方 / 调用异常 / 超时 | `ToolPolicyDecision(False, ..., "COMMAND_ADJUDICATOR_UNAVAILABLE")` | **fail-closed**，绝不默认放行（需求2） |

**通用识别"执行类调用"**：用 pipeline 已算好的 `call.effect is EXTERNAL` 且 `retry_safety != READ_ONLY` 判定，**不写死工具名**——任何声明了"外部副作用"的工具自动纳入审核。

**审跑一致（防 TOCTOU）**：policy 拿到的 `PreparedToolCall.arguments` 与 handler 即将执行的参数是**同一份冻结值**，审核直接喂它；同时生成 `command_id` 落审计，保证"审的命令==跑的命令"可追溯。

### 8.5 冻结到快照（可复现、替换外部实现 只影响新 Run）

遵循 `harness-mcp` "Run 内禁止 tools/list、catalog 随 Snapshot 冻结不漂移"：

- Run/Task 准入时，`find_role("COMMAND_ADJUDICATOR")` 解析出的 server 的 **endpoint + catalog_revision + catalog_hash + definitions（含被审工具）** 随 `SnapshotMcpServer` 冻结。
- Run 执行期只读冻结定义，**不重新发现、不漂移**；替换审核能力提供方 只影响**新** Run，不影响在跑 Run。
- 准入校验：冻结时必须确认该 server 的 catalog 里**确有**声明的 `tool`，否则准入期即 fail-closed（不拖到运行中才失败）。

### 8.6 与 6 项需求的对应

| 需求 | 满足方式 |
|------|----------|
| 1 执行前统一审核 | policy 装饰器 + `effect=EXTERNAL` 通用识别，覆盖全部执行路径 |
| 2 fail-closed | 无可用审核能力提供方/异常/超时 → block，绝不默认放行 |
| 3 chat 人工审核确认 | `requires_human` → 人工中断 → `ask_user` 文本问答（载体已具备）→ 文本回复批准重放 |
| 4 降级链 | 不可用 → 可配 fallback 审核能力提供方（另一 role）或直接转人工 → 超时 block |
| 5 定时禁高危 | 准入期检查目标命令命中 review → 拒建/强制人工前置确认 |
| 可扩展 | 替换外部实现 仅改 `control.mcp_server.capabilities`，代码零改动 |
| P1-6 传输 | `request_map/verdict_paths` 与传输解耦；stdio/SSE 仅需扩 `mcp_client` 传输层 |

### 8.7 落地拆解（建议顺序，待评审后开工）

> **贯穿约束**：以下每一步的代码**都不得出现具体 server key 或工具名**；一律通过 `role=COMMAND_ADJUDICATOR` + 配置映射解析。**上层只依赖 `AdjudicationBackend` 接口**（见 8.3(d)），MCP 只是首个实现。验收应包含两条测试：①"仅改配置、替换外部实现"即可生效；②"替换为另一 `AdjudicationBackend`（如 fake core 后端）"上层零改动即可跑通。

| 步 | 内容 | 需求 | 复杂度 |
|----|------|------|--------|
| 0 | **定义 `AdjudicationBackend` 接口 + `AdjudicationRequest`/`AdjudicationVerdict` 契约 + 后端工厂**（接口先行，实现后补） | 8.3(d) 地基 | 小 |
| 1 | pipeline `policy` 改 async（`_blocked` 处 await）；新增 `_needs_command_review`（按 effect） | 1 地基 | 中 |
| 2 | `control.mcp_server.capabilities` 字段 + 迁移 + Console 维护；`find_role` 解析器 | 可扩展地基 | 中 |
| 3 | `McpAdjudicationBackend` 实现：MCP 调用 + `request_map/verdict_paths` 翻译 → `AdjudicationVerdict`；上层 allow/block→ToolPolicyDecision + **fail-closed** | 1+2 | 中 |
| 4 | 审计落库（见 8.11）：`command_id` 复用 `tool_call_id`；`tool_call_audit` 加 3 列迁移（`adjudication_decision`/`adjudicator_ref`/`final_command_hash`）+ `diagnostic_json.adjudication/human_review`；写库断言「审==跑」hash 相等 | 附加 | 小~中 |
| 5 | review→人工中断→`ask_user` 文本确认→resume 重放 | 3 | **大** |
| 6 | 降级编排 + 审核开关（`adjudication_mode` / `on_unavailable`，见 8.9）：fallback 审核能力提供方 / 转人工 / 超时 block / OBSERVE·OFF 模式 | 4 + 开关 | 中 |
| 7 | 定时/无人值守准入期禁 review 命令 | 5 | 小 |
| 8 | （P1）MCP stdio/SSE 传输扩展 | 6 | 中 |

### 8.8 决策记录与待厘清清单

#### 已定结论（评审拍板，落地依据）

| # | 问题 | 结论 |
|---|------|------|
| D1 | `review` 人工确认落哪个界面 | **复用现有 `ask_user` 文本问答**：待确认文本提示含命令原文 + `reason`，用户文本回复"批准/拒绝"（由 `normalize_decision` 收敛）；批准后重放该调用（风险摘要等富信息由审核工具侧展示，不进入 fluxion 契约） |
| D2 | 审核官挂在哪、什么粒度 | **挂 `control.mcp_server.capabilities` JSONB（不新开表）**；审核官"是谁"= 同租户同 role 唯一；开关档位 = 租户级平台设置 + 按 agent 覆盖（同 `budget` 覆盖方式） |
| D3 | 谁能控制审核开关 | **运维场景**（Ops/运维角色）控制 `adjudication_mode` / `on_unavailable`；每次变更落审计 |
| D4 | 批量/无人值守遇 `review` | **建任务时就拒**（含 review 命令的定时/批量任务不允许创建，或强制人工前置确认后才建），不放运行时无限挂起 |
| D5 | "审跑一致"强保证 | **`execute` 必须把"最终执行命令文本"显式暴露给 policy 审**（变量展开/shell 包装后的最终串）。**硬约束：送审文本与最终下发文本必须逐字节相等**，冻结进 `command_id`（复用 `tool_call_id`），杜绝审 A 跑 B（详见 8.10） |
| D6 | 人工 review 超时策略 | **超时默认 deny**（不执行）；超时等待**计入 Run deadline** |
| D7 | 审核调用自身超时/重试 | **沿用平台现有工具调用重试配置**（复用统一的重试/超时参数，不另立一套） |
| D8 | 执行已有脚本（8.10） | **落到人工 review 确认，并落审计**（默认 review，不直接 allow；见 8.10 规则） |
| D9 | 审核能力实现形态 | **外部 MCP 仅为当前默认实现**；定义 `AdjudicationBackend` 接口，预留内建 core 包 / so 库实现，将来直接接入、上层零改动（见 8.3(d)） |

#### 未定/待细化（不阻塞骨架，落地中逐项定）

**A. 配置与建模**

1. ✅ **已定：只接一个审核 MCP（单审核官）**。同一租户只有一个 `COMMAND_ADJUDICATOR`，不做按 target 分流。复杂度归零；将来若需多审核官再扩展。
2. ✅ **已定：翻译表（`request_map`/`verdict_paths`）只支持"简单字段映射 + 一层嵌套路径"**（如 `data.decision`）。**不支持数组、聚合、条件、公式**——避免"配置变编程"。适配单审核官已足够。

**B. 流程与状态**

3. ✅ **已定：复用现有 `ask_user` 中断恢复机制**做 review 暂停/续跑；续跑时以冻结的 `tool_call_id`+参数重放（保证不变、防 TOCTOU）。
4. ✅ **已定：一条命令一次确认**（逐条 review）。不做合并确认（批量/无人值守已在 D4 定为建任务时拒）。

**C. 一致性与可观测**

5. ✅ **审计字段定稿见 8.11**（`command_id` 复用 `tool_call_id`；加 3 列 + `diagnostic_json`）。
6. ✅ **已定：审核开关由运维侧配置**（`adjudication_mode`/`on_unavailable` 属运维配置项）；开启宽松档（`OBSERVE`/`FAIL_OPEN`）时的告警指标作为配套可观测项，实施时随开关一并落地（详见 8.9）。

**D. 安全边界**

7. `auth_secret`（审核凭证）不得进入 auth_config、审计、Snapshot、API 响应（依 `harness-secret`）——`capabilities` 里只能放非密引用。（不变，实现遵循 spec）
8. ✅ **已定：开关归运维侧配置**；是否需要双人审批属运维侧流程约束，本期不做系统强制（不在 fluxion 内实现双人审批）。

### 8.9 开关与降级：审核能力缺失/失效时不能全压到人工

> 直击一个真实风险：**若照 8.2/8.4 的 fail-closed 一刀切，"没接入审核能力"或"审核能力临时失效"时，所有执行类命令都会转人工（或直接失败），automation 等于停摆。** 必须提供一个可控开关，而不是要么全审要么全崩。

**设计：审核模式（`adjudication_mode`）+ 可用性回退策略（`on_unavailable`），二者按租户配置，冻结进 Run 快照（遵循 `snapshot` spec，改动只影响新 Run）。**

- **`adjudication_mode`（审核强度）**：
  | 模式 | 行为 | 适用 |
  |------|------|------|
  | `ENFORCE`（强制，默认） | 必须拿到 allow 才执行；block 拒；review 转人工；拿不到裁决 → 按 `on_unavailable` | 生产、合规场景 |
  | `OBSERVE`（只审不拦） | 照常调用审核并**落审计**，但**不阻断执行**（block/review 只记录+告警） | 灰度接入、验证审核准确性、审核能力不稳定期 |
  | `OFF`（关闭） | 完全不调审核，直接执行（留一条"未经审核"审计标记） | 明确不需要审核的场景（如纯本地开发/可信内网） |

- **`on_unavailable`（审核能力不可用时的降级，仅 `ENFORCE` 下生效）**：
  | 策略 | 含义 | 风险 |
  |------|------|------|
  | `FAIL_CLOSED`（默认） | 不可用即不执行（报 `COMMAND_ADJUDICATOR_UNAVAILABLE`） | 最安全，但审核机一挂 automation 停摆 |
  | `REQUIRE_HUMAN` | 不可用即转人工确认（文本提示） | 安全但压人力（你担心的情形） |
  | `FAIL_OPEN`（需显式开启+强告警） | 不可用则放行执行，但**强制打"未审核放行"高危审计 + 指标 + 告警** | 最不安全的"可用性优先"档，默认**禁止**，仅供明确授权的场景显式打开 |

**关键原则**：
1. **默认 `ENFORCE` + `FAIL_CLOSED`**，但不允许"隐式全转人工"——`FAIL_CLOSED` 表现为**快速失败并明确报错**（让运维立刻知道审核能力挂了），而不是静默把每条命令弹给人（那样用户会以为系统坏了）。
2. **需要"审核机挂了业务还得跑"**：显式把 `on_unavailable` 设成 `FAIL_OPEN`（并接受强告警与审计留痕），或临时把 `adjudication_mode` 降到 `OBSERVE`——**都是显式、可审计的动作，不能靠兜底默认**。
3. 上述开关**本身要进审计**：谁在什么时候把模式/回退改成什么，必须可追溯（避免被人偷偷 `OFF` 绕过审核）。

### 8.10 执行"目标机上已有的脚本/可执行文件"：审核盲区，默认转人工

> 场景：目标机器上已存在一个脚本（如 `/opt/xxx/scan.sh`），AI 只需**执行它**（下发 `bash /opt/xxx/scan.sh`）。此时审核工具**只看得到外壳命令串，看不到脚本文件内容**——无法判断脚本里是 `cat /etc/shadow` 还是 `rm -rf /`。这是审核可被绕过的高危口子。

**规则（强制）**：

1. **执行已有文件/解释器跑脚本的命令形态，默认判 `review`（转人工），不得直接 `allow`**。典型形态：
   - `bash/sh/zsh/python/perl/ruby <路径>`、`./<相对路径>`、`source <路径>`、`<路径>` 直接执行；
   - `sudo/doas <上述形态>`；
   - 下载后执行链（`curl ... | sh`、`wget ... && chmod +x && ./`）—— 一律 `block` 或 `review`。
2. **要 allow 的前提是"内容可见"**：必须让审核能看到**脚本全量内容**，二选一：
   - **内容审 + 执行审**：先 `cat /path/x.sh`（或其内容）送审，内容过审后再送执行命令；或
   - **内联下发**：把脚本内容内联进命令（`sh -c '<全文>'`）后整串送审，确保审核看到的就是将要执行的全文。
3. **审跑一致（承 8.8 第 9 条）**：送审文本必须与最终下发文本**逐字节一致**；不允许"审 `bash x.sh`、实际文件已被替换"的 TOCTOU。
4. **对 `curl|sh`、`wget|bash`、`eval $(...)`、`base64 -d|sh` 等"内容不可见/可变形"的执行链，直接 `block`**——这类天然无法审到最终执行内容。

**落地影响**：该判定需要审核能力本身具备"识别执行脚本形态"的能力；若当前审核工具不具备，则 fluxion 侧 policy 应至少对上述形态做**保守启发式拦截（转 review）**，作为审核能力之外的兜底，避免盲区完全敞开。

**待讨论**（并入 8.8 一起定）：
- 启发式黑名单由 fluxion 侧维护，还是要求审核能力提供方负责？漂移由谁同步？
- "内容审 + 执行审"是两道独立审核（两次 MCP 调用）还是背靠背合并为一次？
- 目标机上脚本**先被 AI 改写**（如 sed 改参数）再执行，是否要求改写后的全文也送审？

### 8.11 审计字段设计（定稿）

> 原则：**尽量复用现有审计列，避免表膨胀**；只有"需按此查询/统计"的才升为独立列，其余结构化细节进现有 `diagnostic_json`。`command_id` **复用现有 `tool_call_id`**，不新增列。核验依据：`runtime.tool_call_audit`、`runtime.egress_audit` 现有字段（2026-12-01 核）。

#### (a) `runtime.tool_call_audit`（每次工具/命令调用一行）

**复用现有列**：
- `tool_call_id` → 即 `command_id`（审跑同一标识）；
- `prepared_args_hash` → 冻结参数 hash；
- `args_preview_json` → 命令原文（脱敏、去 NUL 后）；
- `status` / `error_code` / `agent_disposition` / `retry_disposition` → 现有语义沿用。

**新增独立列（仅 3 个，需一次迁移）**：
| 新列 | 类型 | 含义 |
|------|------|------|
| `adjudication_decision` | varchar | `allow` / `block` / `review` / `unavailable` —— 便于按决策筛选与统计 |
| `adjudicator_ref` | varchar | 审核方标识 `<server_key>@<catalog_revision>`（谁审的、哪个版本） |
| `final_command_hash` | varchar | **最终执行命令文本的 hash**（D5「审==跑」的证据） |

**进 `diagnostic_json`（不常查、结构化保存）**：
```jsonc
{
  "adjudication": {
    "decision": "review", "requires_human": true,
    "reason": "...", "suggested_action": "...",
    "hit_rules": ["EXEC_LOCAL_SCRIPT"],
    "latency_ms": 128, "mode": "ENFORCE", "on_unavailable": null,
    "adjudicator": { "server_key": "...", "revision": 7 }
  },
  "human_review": { "outcome": "approved|denied|timeout", "reviewer_id": "...", "waited_ms": 42000, "deny_reason": null }
}
```

#### (b) `runtime.egress_audit`（审核 MCP 调用等外部调用一行）

**复用现有列**：`target_type=MCP`、`target=<server_key>`、`operation`/`method`=审核工具、`policy_decision`、`status_code`、`latency_ms`、`error_code`、`business_trace_id`（关联 `tool_call_id`/`command_id`）。审核调用失败（超时/连不上）在此记 `ERROR`+原因。

#### (c) 可追溯链

```
命令组装 → command_id(= tool_call_id) 冻结、final_command_hash 计算
  → egress_audit(target_type=MCP, operation=审核工具, business_trace_id=command_id)   # 谁审的
  → tool_call_audit(tool_call_id, adjudication_decision, adjudicator_ref, final_command_hash,
                    diagnostic_json.adjudication + human_review)                       # 审了什么+结论+跑什么
```
一条命令两张表即可还原：谁审 → 审了啥 → 结论 → 是否人工 → 最终执行文本 hash → 执行结果。

#### (d) 一致性断言（落到实现与测试）

- 写 `tool_call_audit` 时必须校验：`final_command_hash == sha256(送审文本) == sha256(下发文本)`，不等则视为实现缺陷（fail-closed + 告警），**绝不执行**。
- 迁移脚本单列：`tool_call_audit` 加 3 列，均 nullable（存量行留空）。

---

## 五、阶段 3 待办（2026-12-11 对齐，另立需求）

> 阶段 2 已完成（C-01 建任务预扫、C-02 快照冻结、D-04 归一化识别、聊天到期消息、**任务通道 MCP 审核官接线**）。
> 以下为阶段 2 收口后确认的剩余缺口，**合入本需求**，以 **TASK-012（SKILL/BATCH argv 审核，一步到位 MCP）/ TASK-013（裁决落 `runtime.tool_call_audit` + 导出可见）** 跟进；多审核点聚合视情况另立。

### 待办 1：SKILL / BATCH 运行期审核（B 形态）

> **状态：已完成（TASK-012）**。`SkillCommandAdjudicator` 在 `_run_skill` 启动前对 `frozen_argv(task)` 送审，与任务通道同矩阵（`unattended=True`），`mcp`/`so`/`builtin` 三后端齐备；MCP 审核官经 `SnapshotMcpAdjudicatorFactory` 从任务快照 catalog 按 `COMMAND_ADJUDICATOR` 角色定位（免模型取钥）。以下“现状/目标/成本”为立项时记录，保留作背景。

- **现状**：仅 `TaskType.AGENTIC`（即时 AGENTIC / 定时 `AGENT_TURN`）走 `registry.policy` 审核；`SKILL` / `BATCH` 由 `worker/executor.py::_run_skill` 直接经沙箱执行，运行期**不经过**审核，只有 C-01 创建期对显式 `argv/script` 预扫。`backend.design.md` 已承认"`target=skill` 审核只到调用级"。
- **目标**：在技能执行路径启动前，用与任务通道一致的审核矩阵对**实际 `argv`**（`frozen_argv(task)`，与 C-01 同源）做一次审核；`review`/`block`/`unavailable` 在无人值守下 `COMMAND_BLOCKED`。
- **边界**：argv 级；脚本**内部运行期生成**的命令（如 python 内 `os.system`）静态不可见，需沙箱/exec-shim 级拦截，另议。
- **成本**：`builtin`/`so` 后端 **S（约 0.5–1 天）**；接 `mcp` 审核官 **M（约 1.5–3 天）**（SKILL 任务快照不携带 MCP catalog，需在执行期按 Console catalog 现取审核官 server + 凭据 + 适配器，且是"实时 catalog"而非"冻结 catalog"，需设计取舍）。

### 待办 2：任务审核裁决落库与可见

> **状态：已完成（TASK-013）**。任务裁决写入 `runtime.tool_call_audit`（`task_id` 非空、`run_id`/`conversation_id` 空，`ON CONFLICT (task_id, tool_call_id)` 幂等），`execution_export_view.build_report` 的 `tool_calls` 段渲染 `decision/adjudicator_ref/final_command_hash/detail`；写失败告警 + `tool_call_audit_total` 指标。原 FEAT-08“任务通道不落库”结论已推翻（见 PRD）。以下“现状/目标/成本”为立项时记录，保留作背景。

- **现状**：任务通道只把裁决写**结构化日志**，不写 `task.event`、不写 `runtime.tool_call_audit`；任务详情「导出链路」（`ExecutionExportRepository.task_bundle` 读 `task.event` + `runtime.tool_call_audit`）里**看不到** `decision/reason/adjudicator_ref/mode/code/final_command_hash`。原 FEAT-08 的"任务通道不落库"结论需推翻。
- **目标**：把裁决落库（优先复用 `runtime.tool_call_audit` 的审核列，见上文"可追溯链"/"一致性断言"），并让导出渲染（`execution_export_view.build_report`）展示。任务执行应产生与聊天一致的可追溯链（谁审 → 审了啥 → 结论 → 是否人工 → 最终 hash → 结果）。
- **成本**：**M**（落库点 + 导出渲染 + 一致性断言 + 存量兼容）。

### 待办 3：多审核点聚合（PRD §6.1）

- 多个 `COMMAND_ADJUDICATOR` / 按 target 分流 / 结果合并策略，独立设计。

### 明确已闭合的不一致

- **通道后端一致性**："聊天用 MCP、任务侧没有 MCP 审核"已由本轮 **TASK-011** 补齐（任务通道在 `backend=mcp` 时用冻结 catalog 的 `COMMAND_ADJUDICATOR` 真实判定）；`so`/`builtin` 两通道同样可用。多**后端聚合**仍不在本期。
