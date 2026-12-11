# PRD: 命令执行审核卡点（接入外部审核能力，可插拔）

> **文档编号**: PRD-2026-12-01-001
> **文档版本**: v1.1
> **创建日期**: 2026-12-01
> **最后更新**: 2026-12-08（review 呈现形态改为普通文本问答：ask_user 已改为普通文本问题，`ConfirmationCard`/`WebchatConfirmation` 卡片交互移除）
> **产品负责人**: （待填）
> **状态**: 需求基线待评审

**评审边界说明**:
- **需求基线**: 第 2-8 章 → 通过后锁定
- **设计输入**: 第 3-8 章 → 为 `cf-task:align` 提供 US / FEAT / NFR / 范围 / Spec refs

**ID 体系**: US（用户故事）、FEAT（功能）、NFR（非功能指标）、Spec/Rule（已有规范引用）

**关联输入**: 同目录 `mss-command-inspector-integration.gaps.md`（需求说明书 + 第八节通用化卡点设计定稿）

---

## 目录

- [1. 文档控制](#1-文档控制)
- [2. 背景与目标](#2-背景与目标)
- [3. 用户与场景](#3-用户与场景)
- [4. 功能需求](#4-功能需求)
- [5. 非功能需求](#5-非功能需求)
- [6. 范围与边界](#6-范围与边界)
- [7. 依赖与风险](#7-依赖与风险)
- [8. Existing Spec Constraints](#8-existing-spec-constraints)
- [附录：术语表](#附录术语表)

---

## 1. 文档控制

### 1.1 责任人

| 角色 | 姓名 | 职责范围 |
|------|------|---------|
| 产品经理 | | 需求定义、业务验收 |
| 开发负责人 | | 技术方案确认 |

### 1.2 修订历史

| 版本 | 日期 | 作者 | 变更描述 |
|------|------|------|---------|
| v0.1 | 2026-12-01 | | 初始草稿（基于 gaps + 第八节设计） |
| v1.1 | 2026-12-01 | | 按 doc-review 修订：成功指标分档（SC-3）、FEAT-06 无人值守机制澄清（SC-2）、review 卡片口径收敛到最小契约（P1-1） |
| v1.2 | 2026-12-08 | | review 呈现形态改为普通文本问答：ask_user 已改为普通文本问题（`b02e7dff`），`ConfirmationCard`/`WebchatConfirmation` 卡片交互移除；同步更新 US-03、FEAT-04、范围、前置假设、依赖 |

---

## 2. 背景与目标

### 2.1 问题陈述 [必填]

| 维度 | 内容 |
|------|------|
| **问题描述** | AI 在风险排查等场景会执行 bash/sql/redis 等命令，当前所有执行路径（直接执行、技能内自执行、MCP 下发）**没有任何执行前审核**，高危命令可被直接执行，存在误删/越权/合规风险。 |
| **当前替代方案** | 无。命令一旦由模型发起即执行；fluxion 侧没有执行前审核机制，无法按命令内容判定 allow/block/review，也无法在敏感命令上引入人工确认。 |
| **触发原因** | MSS 提供命令审核能力（当前实现名 `cmdinspect`），需要 fluxion 在执行前接入审核；同时要求接入方式不可写死该具体实现——未来可能换实现、改名，甚至内建为 core 包/so 库。 |

---

### 2.2 目标与价值 [必填]

| 维度 | 内容 |
|------|------|
| **核心目标** | 为 fluxion 的所有"执行类"工具调用建立**唯一、必经、可插拔**的命令审核卡点：执行前必须获得审核裁决（allow/block/review），拿不到 allow 一律不执行；敏感命令转人工确认。 |
| **预期价值** | 把"未审核即执行"降为 0；高危命令强制人工把关；审核能力实现可替换（外部 MCP → 内建 core/so）而业务代码零改动；全程可审计追溯。 |

**成功指标**

| 指标 | 当前值 | 目标值 | 衡量方式 |
|------|--------|--------|----------|
| 执行类调用进审核卡点比例（**ENFORCE 模式下**） | 0% | 100% | 审计表 `tool_call_audit.adjudication_decision` 非空占比（**ENFORCE 模式下所有执行类调用都会到达卡点**；OBSERVE/OFF 模式按定义不阻断/不审核，故指标仅在 ENFORCE 模式计） |
| 直执行类审跑一致 | 不保证 | 100%（送审==下发，逐字节） | `final_command_hash` 断言；**直执行类**=`workspace_shell`/`skill_draft_shell` 等能暴露最终命令文本的工具 |
| 封装型工具审核覆盖 | 无 | 100%（调用级）+ 不可见最终串一律默认 review | **封装型**=`execute skill`/`mcp::` 等运行时才拼最终命令的调用；审核覆盖到"调用动作+可见参数"，最终串不可见者按 FEAT-09 默认 review 兜底 |
| 审核能力可替换性 | 不可替换 | 仅改配置/换后端实现即生效 | 回归用例：替换 `AdjudicationBackend` 上层零改动跑通 |

> **SC-3 指标分档说明**：封装型工具的命令文本在送审时尚不存在（运行时才拼出），"逐字节审跑一致"对它们无从谈起。故指标分两类：**直执行类**要求审跑一致 100%；**封装型**要求"调用级 100% 覆盖 + 不可见最终串默认 review 兜底"。避免"100%"被字面验收卡住。

---

## 3. 用户与场景

### 3.1 目标用户 [必填]

| 维度 | 内容 |
|------|------|
| **用户画像** | ① 安全/合规审核人：需要在高危命令执行前批准/拒绝；② 运维（Ops）：需要配置审核开关与审核能力接入；③ 业务使用人：通过 chat/定时任务让 AI 执行命令，期望安全可控。 |
| **使用场景** | 风险排查 agent 在目标机执行命令；CI/定时任务无人值守执行；chat 内 AI 执行需人工确认的敏感命令。 |

---

### 3.2 用户故事 [必填]

| 编号 | 用户故事 | 优先级 |
|------|---------|--------|
| US-01 | 作为业务使用人，我希望 AI 执行的每条命令在真正执行前都经过安全审核，以便高危命令不会未经把关就跑起来 | P0 |
| US-02 | 作为审核能力提供方（外部 MCP 或未来 core/so），我希望 fluxion 只依赖一个稳定的"审核后端接口"，以便我换实现/换形态时业务代码不用改 | P0 |
| US-03 | 作为安全审核人，我希望审核判定为"需人工"时 chat 内出现一条待确认的文本提示（命令原文 + 审核原因），让我用文本回复"批准/拒绝"即可拍板（**WebChat 与所有外部 IM surface 均支持**，经共享 stream 自动生效，本期以 MSSW 为验证通道），以便敏感操作由人决定 | P0 |
| US-04 | 作为运维，我希望审核能力不可用/未接入时系统按明确策略处置（默认不放行），并可配置审核开关，以便可控地决定审核强度而不至于让业务全停摆 | P0 |
| US-05 | 作为运维，我希望无人值守（定时/批量）任务中遇到需人工的命令在**建任务时就被拒**，以便不会半夜无人处理 | P0 |
| US-06 | 作为合规/审计人员，我希望每次审核（谁审、审了什么、结论、是否人工、最终执行文本指纹）都被记录，以便事后追溯 | P0 |

---

## 4. 功能需求

### 4.1 功能清单 [必填]

| 功能ID | 功能名称 | 功能描述 | 优先级 | 来源用户故事 |
|--------|---------|---------|--------|-------------|
| FEAT-01 | 唯一执行前审核卡点 | 所有执行类工具调用经同一 pipeline 卡点，执行前必须取得审核裁决 | P0 | US-01 |
| FEAT-02 | 可插拔审核后端接口 | 定义 `AdjudicationBackend` 接口 + 稳定请求/裁决契约；外部 MCP 为首个实现，预留 core/so | P0 | US-02 |
| FEAT-03 | 审核裁决分流 | allow→执行；block→不执行并回原因；review→转人工；不可用→按 fail-closed 策略 | P0 | US-01/04 |
| FEAT-04 | 人工审核确认（review） | review 时呈现一条待确认文本提示（命令原文+`reason`），用户文本回复"批准/拒绝"，批准后重放 | P0 | US-03 |
| FEAT-05 | 审核开关与降级 | `adjudication_mode`（ENFORCE/OBSERVE/OFF）+ `on_unavailable`（FAIL_CLOSED/REQUIRE_HUMAN/FAIL_OPEN），运维侧配置 | P0 | US-04 |
| FEAT-06 | 无人值守拒高危 | 定时/批量任务落到 review 的命令一律拒绝执行（静态可判建任务时拒，动态运行时拒），不挂起等人 | P0 | US-05 |
| FEAT-07 | 审跑一致 | 送审文本与最终下发文本逐字节相等，冻结 hash | P0 | US-01/06 |
| FEAT-08 | 审核审计 | 交互通道落库（审核决策/审核方/最终 hash/人工结果）；任务通道同样落 `runtime.tool_call_audit`（`task_id` 非空、`run_id` 空），任务详情导出可见 | P0 | US-06 |
| FEAT-09 | 执行已有脚本默认转人工 | 执行目标机已有脚本（`bash x.sh`、`./x`、`curl\|sh` 等）默认 review，`curl\|sh` 类直接 block | P0 | US-01/03 |

> P0=核心必做，P1=重要

#### FEAT-01: 唯一执行前审核卡点

- **描述**: 在 `ToolExecutionPipeline` 的唯一 policy 卡点处接入审核；所有执行类工具（含技能自执行、MCP 下发）都必经，无法绕过。
- **验收标准**:
  - [ ] 执行类调用（effect=EXTERNAL 且非只读）100% 经审核卡点；
  - [ ] 审核拒绝时 handler 不执行，返回受控错误；
  - [ ] 无任何执行路径可绕过该卡点。

#### FEAT-02: 可插拔审核后端接口

- **描述**: 定义 `AdjudicationBackend` 接口与稳定的 `AdjudicationRequest`/`AdjudicationVerdict` 契约；外部 MCP 为首个实现（`McpAdjudicationBackend`，按能力角色+配置映射解析，不写死 server/tool 名）。
- **验收标准**:
  - [ ] 上层（卡点/分流/人工确认/审计）只依赖接口，不依赖"是 MCP"；
  - [ ] 代码中不出现具体 server key/工具名；
  - [ ] 替换为另一个后端实现（如 fake core 后端）上层零改动即可跑通。

#### FEAT-03: 审核裁决分流

- **描述**: allow→执行；block→不执行并回原因；review→转人工；不可用/异常→按 `on_unavailable` 处置（默认不放行）。
- **验收标准**:
  - [ ] 四种裁决各自行为正确；
  - [ ] fail-closed 默认生效：拿不到 allow 不执行。

#### FEAT-04: 人工审核确认（review）

- **描述**: review 时向用户呈现一条**待确认文本提示**（命令原文 + `reason` 审核能力提供的一句话原因），与普通 `ask_user` 文本问答同构——不再使用结构化确认卡（`ConfirmationCard`/`WebchatConfirmation` 卡片交互形态已移除）。用户以文本回复"批准/拒绝/同意"等，由 `normalize_decision` 收敛为 approve/reject（非法输入一律视为拒绝）。批准后以冻结参数重放该调用。详细的命中规则/风险类别等附加信息由审核能力侧自行展示（如 cmdinspect 审计页），fluxion 不承接（见 design §3.2.2 最小契约）。
- **验收标准**:
  - [ ] review 命令出现待确认文本提示（命令原文 + reason），用户回复"批准"后才执行，回复"拒绝"则不执行并记录；
  - [ ] 重放仍是同一 `command_id`+同一冻结参数（防 TOCTOU）；
  - [ ] 人工超时默认 deny 且计入 Run deadline。

#### FEAT-05: 审核开关与降级

- **描述**: 运维配置 `adjudication_mode`（ENFORCE 默认 / OBSERVE 只审不拦 / OFF）与 `on_unavailable`（FAIL_CLOSED 默认 / REQUIRE_HUMAN / FAIL_OPEN 需显式开通且强告警）；随 Run 快照冻结。
- **验收标准**:
  - [ ] 三种模式行为符合定义；
  - [ ] FAIL_CLOSED 表现为快速失败并明确报错，而非静默全转人工；
  - [ ] 开关变更落审计。

#### FEAT-06: 无人值守拒高危

- **描述**: 无人值守（定时/批量）任务中，凡落到 review 的命令一律拒绝执行、原因可追溯，**绝不挂起等待人工**。责任划分：任务定义里**显式声明**的执行类命令 → 建任务时静态预扫描，命中即拒绝创建；命令由模型**运行时动态生成** → 运行时遇 review 即 deny 并终止该步。（注：运行时命令内容建任务时未知，故不能一律"建任务时拒"。）
- **验收标准**:
  - [ ] 无人值守任务中凡落到 review 的命令均被拒绝执行（静态可判建任务时拒；动态运行时拒），且绝不挂起等待人工；
  - [ ] 拒绝原因可追溯。

#### FEAT-07: 审跑一致

- **描述**: 对**能暴露最终命令文本**的执行（直执行类，如 `workspace_shell`/`skill_draft_shell`），execute 必须把"最终执行命令文本"（变量展开/包装后）作为送审与下发同一文本，计算 `final_command_hash`。对**封装型**（`execute skill`/`mcp::`，运行时才拼最终串），审核覆盖到调用级，最终串不可见者按 FEAT-09 默认 review 兜底（见 §2.2 指标分档）。
- **验收标准**:
  - [ ] 直执行类：送审文本 == 下发文本（逐字节）；
  - [ ] hash 不等视为缺陷：不执行 + 告警。

#### FEAT-08: 审核审计

- **描述**: 交互通道与任务通道（定时/批量/即时）共用 `tool_call_audit`：记录审核决策/审核方标识/最终命令 hash，细节进 `diagnostic_json`；`egress_audit` 记录审核 MCP 调用本身。任务通道行以 `task_id` 归属（`run_id`/`conversation_id` 为空，满足 `ck_tool_call_audit_run_or_task`），按 `uq_tool_call_audit_task_tool_call` 幂等；命令正文脱敏后进 `args_preview_json`，与审核列一同在任务详情导出渲染。
- **验收标准**:
  - [ ] 交互通道：一条命令可经两张表还原：谁审→审了什么→结论→是否人工→执行文本指纹→结果；
  - [ ] 任务通道：每次审核（放行/拒绝）都落一条 `runtime.tool_call_audit`，含 decision/reason/adjudicator_ref/mode/code 与 final_command_hash，且在任务详情导出可见；
  - [ ] 审核方标识含后端类型（mcp:/core:/so:）。

#### FEAT-09: 执行已有脚本默认转人工

- **描述**: `bash/sh/python <路径>`、`./x`、`sudo <脚本>`、`source <路径>` 等"执行已有文件"默认 review；`curl|sh`、`wget|bash`、`eval $(...)`、`base64 -d|sh` 等直接 block。
- **验收标准**:
  - [ ] 执行已有脚本形态不被直接 allow；
  - [ ] 内容不可见的执行链被 block。

---

### 4.2 边缘情况 [可选]

| 场景 | 预期行为 |
|------|----------|
| 审核后端超时/不可用 | 按 `on_unavailable`（默认 FAIL_CLOSED 不执行） |
| 审核后端返回格式异常 | 视为不可用，fail-closed |
| 同一命令已人工批准后再次出现 | 按命令身份（最终命令串 hash）识别：直接执行、不再重复送审；执行失败把真实错误/原因回传给模型和用户，由其据此调整命令 |
| 命令审批入口唯一 | 命令审批只经运行时对 `execute` 的 `command_review` 一次；模型不自行调用 inspector 工具、也不用 `ask_user` 预先征求执行许可（裁决器工具不对模型暴露），避免"同一命令审两次"的体感 |
| 目标机脚本内容被改写后执行 | 改写后全文须重新送审（审跑一致） |
| OBSERVE/FAIL_OPEN 下放行 | 强制打"未审核放行"高危审计+告警 |

---

## 5. 非功能需求 [可选]

| 指标ID | 类型 | 要求 |
|--------|------|------|
| NFR-PERF-01 | 性能 | 审核为执行前同步前置；审核调用超时/重试沿用平台现有工具调用配置 |
| NFR-SEC-01 | 安全 | 审核凭证（auth_secret）不得进入 auth_config/审计/Snapshot/API 响应；开关变更须审计 |
| NFR-SEC-02 | 安全 | 默认 ENFORCE+FAIL_CLOSED；OBSERVE/FAIL_OPEN 需显式开通并有强告警 |
| NFR-REL-01 | 可用性 | 审核不可用不得导致"静默全转人工"；须快速失败并明确报错 |
| NFR-COMPAT-01 | 兼容性 | 审核能力实现可替换（MCP/core/so），上层零改动 |

---

## 6. 范围与边界 [必填]

| 类别 | 内容 |
|------|------|
| **范围（In Scope）** | 执行类调用的唯一审核卡点；可插拔审核后端接口 + MCP/so/builtin 实现；allow/block/review 分流；review 人工确认（待确认文本提示 + 文本回复批准/拒绝，逐条；**WebChat 与所有外部 IM surface 均支持，经共享 stream 同构生效，本期以 MSSW 为验证通道**）；审核开关与降级；无人值守拒高危；审跑一致；审核审计；执行已有脚本默认转人工。 |
| **非范围（Out of Scope）** | 多个审核 MCP/按 target 分流（本期只接一个）；翻译表的高级表达（数组/公式，仅支持简单映射+一层嵌套）；审核开关的双人审批/多级审批（本期不做，仅由 fluxion 后台一个开关配置控制）；审核判定算法本身由外部 core 仓库维护（本期接入其 `.so` 产物作为 `so` 后端，不在本仓实现算法）；MCP stdio/SSE 传输（当前 spec 仅 Streamable HTTP，属独立需求另列）；**批量/多机任务通用化（TaskItem/多机扇出/任务工作台）另立独立需求**。**注：所有外部 IM surface（`MSSWWEB`/`WECOM` 等）的 review 本期纳入**——经共享 stream 与 WebChat 同构呈现待确认文本提示、正常批准重放，本期以 MSSW 为验证通道。 |
| **前置假设** | 审核能力可由外部 MCP 或 core `.so` 提供（当前 cmdinspect）；Run 冻结快照机制可用；ask_user 文本问答（题干 + 文本回复）可用。 |

### 6.1 多审核接入点扩展说明（本期不做，留档以便后续需求直接引用）

本期审核配置为**单后端、单审核工具**：一个租户至多一个 `COMMAND_ADJUDICATOR` 能力、每个 MCP server 至多一条该能力；`AdjudicationPolicy` 只持有单个 `backend`，`find_role` 取第一个匹配即止，Console 侧强制唯一。**单次工具调用内部存在"取最严"**，但那是"启发式下限 vs 后端裁决"的合并，**不是多后端聚合**。一个 Run 内若有多次工具调用，是**逐次独立审核**（每条命令各自裁决、互不聚合）。

若后续引入多个审核接入点，需在以下位置扩展（当前**未支持**）：

- `AdjudicationPolicy.backend` 由单值改为"后端列表"，新增聚合器：任一 `block` 即 `BLOCK`；否则任一 `review` 即 `REVIEW`；全部 `allow` 才 `ALLOW`；任一 `unavailable` 按 `on_unavailable` 处理（聚合结果应可审计，记录每个后端的裁决）。
- `find_role` 由"取第一个"改为"返回全部 `COMMAND_ADJUDICATOR`"，并放开 Console 的"同租户至多一个"唯一性校验（是否按 target/命令特征分流是独立设计议题）。
- 多后端的超时、熔断、部分成功（一个后端不可用、其它可用）语义需在 `settle` 降级矩阵之上再定义，避免"一个挂全挂"或"一个放行就放行"。

本节的约束与扩展点以代码事实为准；引入多后端时应另立需求，不在本需求范围内。

### 6.2 验证用内置后端（仅验证，非生产能力）

为验证"换后端上层零改动"，本期提供**仅用于验证的内置后端**（进程内函数形态），通过独立开关启用，默认关闭。生产态是 `so` 后端：ctypes 加载外部 `cmdinspect-core` 编译的 `.so`（判定算法由 core 仓库维护，本仓只做 ABI 适配与装配）。启用方式、开关语义与验证步骤见 `docs/operations/adjudication-backend-integration.md`。

### 6.3 阶段规划与通道后端一致性（2026-12-11 对齐）

**通道后端一致性（阶段 2 已补齐，纳入本期）**：审核后端选择（`mcp` / `so` / `builtin`）在**聊天（Run）通道**与**任务（worker）通道**必须一致——不允许出现"聊天用 MCP、任务侧却没有 MCP 审核"。阶段 2 已把 `mcp` 后端接入任务通道：worker 从任务冻结快照的 MCP catalog 里按 `COMMAND_ADJUDICATOR` 能力定位审核官、解析其凭据、经 `McpToolBox` 适配器调用；审核官缺失/不可用才按 `on_unavailable` 收敛（无人值守→拒）。这与 §6.1 的"多审核点聚合"是两件事：**多后端聚合仍不在本期范围**，本期保证的是"同一后端在各通道可用且语义一致"。

**阶段 2 已实现（登记走读 §12 与验收文档）**：C-01 建任务期静态预扫、C-02 审核开关随 Run/Task 快照冻结、D-04 危险命令归一化识别、聊天通道审核到期以普通助手消息提示并拒绝、任务通道 MCP 审核官接线。

**阶段 3（合入本需求，以 TASK-012/013 跟进；多审核点聚合视情况另立）**：

1. **SKILL / BATCH 运行期审核（TASK-012，已实现）**：在技能执行路径启动前对实际 `argv` 做一次审核（与任务通道同矩阵，`unattended=True`；`mcp`/`so`/`builtin` 后端齐备，MCP 审核官按 `COMMAND_ADJUDICATOR` 解析并免模型取钥）。边界：argv 级；脚本内部运行期生成的命令仍需沙箱级拦截，另议。
2. **任务审核裁决落库与可见（TASK-013，已实现）**：裁决写入 `runtime.tool_call_audit`（`task_id` 非空、`run_id` 空），经现有导出链路在任务详情渲染 `decision/reason/adjudicator_ref/mode/code` 与 `final_command_hash`；写失败不阻断执行但告警 + 指标留痕。
3. **多审核点聚合**（§6.1 所述）：多个 `COMMAND_ADJUDICATOR`/按 target 分流，独立设计（待办）。

> 1、2 为代码完成 + dev docker 部署，端到端验收待执行；不以单测/部署通过替代验收。

---

## 7. 依赖与风险 [可选]

### 7.1 项目依赖

| 依赖方 | 依赖内容 | 最晚交付时间 | 风险等级 |
|--------|----------|--------------|---------|
| 外部审核能力（MCP） | 提供 adjudicate 工具与 allow/block/review 判定 | 待定 | 中 |
| 现有 ask_user 文本问答 | 题干 + 文本回复（自由文本/选项建议） | 已具备 | 低 |
| Run 快照冻结 | 审核后端与 catalog 冻结 | 已具备 | 低 |

### 7.2 风险识别

| 风险ID | 描述 | 影响 | 缓解方案 |
|--------|------|------|---------|
| RISK-01 | 审核能力"执行已有脚本"识别不足 | 脚本盲区绕过审核 | fluxion 侧保守启发式兜底（FEAT-09），默认 review |
| RISK-02 | 审跑不一致（变量展开/包装） | 审 A 跑 B | FEAT-07 显式暴露最终文本 + hash 断言 |
| RISK-03 | 开关被误设 OFF/FAIL_OPEN 绕过审核 | 审核形同虚设 | 运维侧配置 + 变更审计 + 强告警（NFR-SEC-02） |
| RISK-04 | 审核能力不可用导致 automation 停摆 | 业务阻塞 | 提供 OBSERVE/FAIL_OPEN 显式档位（FEAT-05） |

---

## 8. Existing Spec Constraints

> 仅列出与需求范围相关、必须落地的 Rule。

| Spec/Rule | 约束 | 对范围/验收的影响 | 状态 |
|-----------|------|------------------|------|
| `mcp/harness-mcp#RULE-mcp-001` | MCP Tool 必须进统一 ToolRegistry；catalog 由 discover-tools 维护；用户范围 Server 级 | FEAT-02 审核 MCP 接入须走统一 Registry；catalog 随 Snapshot 冻结 | applied |
| `mcp/harness-mcp#RULE-002` | 逻辑审计在解码校验后记录；MCP effect 来自冻结 catalog | FEAT-08 审计落点遵循；FEAT-02 effect 取冻结 catalog | applied |
| `snapshot/harness-snapshot` | Run/Task 快照冻结、不漂移 | FEAT-05 开关与 FEAT-02 后端随快照冻结，只影响新 Run | applied |
| `secret/harness-secret` | 密钥不得进入 auth_config/审计/Snapshot/API 响应 | NFR-SEC-01；capabilities 只放非密引用 | applied |
| `persistence/harness-data` | 表设计/迁移/索引规范 | FEAT-08 新增列须按迁移规范 | applied |
| `rel/harness-rel` | 关系变更与审计 | 开关/绑定变更审计 | applied |

---

## 附录：术语表

| 术语 | 定义 |
|------|------|
| PRD | Product Requirements Document，产品需求文档 |
| US | User Story，用户故事 |
| FEAT | Feature，功能项 |
| NFR | Non-Functional Requirement，非功能性需求 |
| 审核后端（AdjudicationBackend） | 执行命令审核的逻辑后端接口，外部 MCP/内建 core/so 均为其实现 |
| 能力角色（COMMAND_ADJUDICATOR） | 标识"一个服务承担命令审核"的契约标识，不绑定具体实现 |
| 审跑一致 | 送审的命令文本与最终下发执行的文本逐字节相同 |
| fail-closed | 拿不到明确 allow 时不执行 |

---

*文档结束*
