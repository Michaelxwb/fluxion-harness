---
design_template: full
domain: backend
requirement: mss-command-inspector-integration
prd: ./mss-command-inspector-integration.prd.md
gaps: ./mss-command-inspector-integration.gaps.md
scenarios: ./mss-command-inspector-integration.scenarios.md
---

# 命令执行审核卡点（可插拔后端）后端设计

> **文档编号**: MOD-CMD-ADJ-001
> **文档版本**: v0.2
> **创建日期**: 2026-12-01
> **最后更新**: 2026-12-01（按 doc-review 修订，见文末处理记录）
> **文档状态**: 设计基线待评审

**评审边界说明**:
- **需求评审**: 第 2 章（需求分析）→ 需求基线见 PRD `mss-command-inspector-integration.prd.md`，本章只做承接与补充
- **设计评审**: 第 3-4 章（技术设计 + 部署运维）→ 通过后锁定设计基线
- **交接契约**: 2.5 验收条件；场景唯一源是 `./mss-command-inspector-integration.scenarios.md`

**ID 体系**: US/FEAT/NFR 引用 PRD；本文件新增 API（内部函数契约）、RULE（设计约束）、RISK、TC。场景编号 S-/E-/B- 见 scenarios 文件。

**本设计以后端为主**：前端无新增页面/组件，review 待确认复用现有 `ask_user` 普通文本问答（一条助手文本消息 + 用户文本回复；`ConfirmationCard.tsx` 结构化确认卡已移除），故不单列 frontend.design。前端影响详见 §3.4.3「前端影响核结论」，可观测影响在 scenarios 的 S-/E- 场景里描述。

---

## 目录

- [1. 文档控制](#1-文档控制)
- [2. 需求分析](#2-需求分析)
- [3. 技术设计](#3-技术设计)
- [4. 部署与运维](#4-部署与运维)
- [5. 风险与依赖](#5-风险与依赖)
- [6. 需求追溯矩阵](#6-需求追溯矩阵)
- [Spec Compliance Matrix](#spec-compliance-matrix)
- [附录：术语表](#附录术语表)

---

## 1. 文档控制

### 1.1 责任人

| 角色 | 姓名 | 职责范围 |
|------|------|---------|
| 产品经理 | | 需求定义、业务验收 |
| 开发负责人 | | 技术方案、代码实现 |
| 测试负责人 | | 测试策略、质量保证 |
| 架构师（如有） | | 架构审核、技术决策 |

### 1.2 修订历史

| 版本 | 日期 | 作者 | 变更描述 |
|------|------|------|---------|
| v0.1 | 2026-12-01 | | 初始设计草稿（承接 PRD v1.0 + gaps 第八节定稿） |

---

## 2. 需求分析

### 2.1 需求概述

| 项目 | 内容 |
|------|------|
| **模块名称** | 命令执行审核卡点 |
| **模块ID** | MOD-CMD-ADJ |
| **所属系统/产品线** | fluxion-harness（agent-runtime 执行内核 + console-platform 配置） |
| **需求类型** | 新功能 |
| **业务背景** | AI 在风险排查等场景执行 bash/sql/redis 等命令，当前所有执行路径无执行前审核。MSS 提供命令审核能力，需 fluxion 在执行前接入，且接入方式必须可插拔（换实现/换形态不改业务代码）。 |
| **核心目标** | 为所有"执行类"工具调用建立唯一、必经、可插拔的执行前审核卡点：拿不到 allow 一律不执行，敏感命令转人工。 |

### 2.2 痛点与价值

| 维度 | 内容 |
|------|------|
| **目标用户** | 安全/合规审核人、运维（Ops）、业务使用人（详见 PRD 3.1） |
| **当前问题** | 执行类调用经审核比例 = 0%；高危命令可直接执行；无 review 通道；审核实现与业务代码无解耦点 |
| **业务影响** | 误删/越权/合规风险；审核能力无法替换演进（MCP→core/so）|
| **预期价值** | 执行类调用 100% 经审核；高危强制人工；审核实现对上层透明可替换；全程可审计 |

**用户故事**：直接引用 PRD 3.2 的 US-01 ~ US-06（P0），本文件不重复。

### 2.3 功能方案

#### 2.3.1 功能清单（承接 PRD 4.1）

| 功能ID | 功能名称 | 设计落点（本文件章节） | 来源 |
|--------|---------|----------------------|------|
| FEAT-01 | 唯一执行前审核卡点 | §3.2.1 卡点选型、§3.5.1 | US-01 |
| FEAT-02 | 可插拔审核后端接口 | §3.2.2 AdjudicationBackend、§3.4.1 | US-02 |
| FEAT-03 | 审核裁决分流 | §3.2.3 判定映射 | US-01/04 |
| FEAT-04 | 人工审核确认（review） | §3.4.3 review 通道、§3.2.4 重放 | US-03 |
| FEAT-05 | 审核开关与降级 | §3.3.3 配置、§3.2.5 降级链 | US-04 |
| FEAT-06 | 无人值守拒高危 | §3.5.2 准入期拦截 | US-05 |
| FEAT-07 | 审跑一致 | §3.5.3 冻结与 hash 断言 | US-01/06 |
| FEAT-08 | 审核审计 | §3.3.4 审计落点 | US-06 |
| FEAT-09 | 执行已有脚本默认转人工 | §3.5.4 启发式兜底 | US-01/03 |

### 2.4 范围与边界

| 类别 | 内容 |
|------|------|
| **范围（In Scope）** | 承接 PRD 6「范围」：唯一卡点、可插拔后端 + MCP 实现、allow/block/review 分流、review 人工文本确认（复用 ask_user 文本问答，逐条；**WebChat 与所有外部 IM surface 均支持，经共享 stream 同构复用，本期以 MSSW 为验证通道**）、审核开关与降级、无人值守拒高危、审跑一致、审核审计、执行已有脚本默认转人工 |
| **非范围（Out of Scope）** | 承接 PRD 6「非范围」：多审核官/按 target 分流、翻译表高级表达（仅简单映射+一层嵌套）、开关的双人/多级审批、内建 core/so 实现本身（仅预留接口）、MCP stdio/SSE 传输（另立独立需求）、**批量/多机任务通用化（gaps §7：TaskItem/多机扇出/任务工作台）另立独立需求**（注：**所有外部 IM surface 的 review 本期纳入**，经共享 stream 与 WebChat 同构呈现待确认文本提示，本期以 MSSW 为验证通道，见 §3.4.3） |
| **前置假设** | 审核能力可由外部 MCP 提供；Run 冻结快照机制可用；ask_user 普通文本问答 + 中断恢复机制可用（已核实，见 gaps 2.6） |
| **有意妥协 / 技术债** | ① 翻译表只支持简单字段映射+一层路径（不为配置引入编程能力）；② 审计 `adjudicator_ref` 的 core/so 形态本期仅预留字符串约定，无对应实现；③ 执行已有脚本的启发式兜底黑名单由 fluxion 侧维护，需人工同步漂移（见 8.10 待讨论项），属已知技术债 |

### 2.5 验收条件

#### 2.5.1 业务规则与约束

| ID | 类型 | 描述 | 验证场景 |
|----|------|------|---------|
| RULE-01 | 业务规则 | 执行类调用 100% 经审核卡点：AGENTIC 工具按 `effect=EXTERNAL` 且非只读判定；SKILL/BATCH 在 `_run_skill` 启动前对 `frozen_argv` 无条件送审（TASK-012；skill 命令本身即执行体，不另按 effect 过滤） | S-01 |
| RULE-02 | 系统约束 | 拿不到 allow（无后端/异常/超时/格式异常）默认不执行（fail-closed） | E-01 |
| RULE-03 | 业务规则 | `review` 转人工，一条命令一次确认：批准后以同一 `tool_call_id`+冻结参数重放；同一命令（同 `final_command_hash`）本 Run 内再次出现直接执行、不再重复送审，失败回传真实错误 | S-02 / E-07 |
| RULE-04 | 系统约束 | 送审文本 == 下发文本（逐字节），`final_command_hash` 不等则不执行+告警 | E-04 |
| RULE-05 | 业务规则 | 含 review 命令的定时/批量任务建任务时即拒绝 | S-04 |
| RULE-06 | 系统约束 | `auth_secret` 不进 auth_config/审计/Snapshot/API 响应 | E-05 |
| RULE-07 | 业务规则 | 执行已有脚本形态默认 review，`curl\|sh` 类直接 block | E-02 |
| RULE-08 | 系统约束 | `adjudication_mode`/`on_unavailable` 随 Run 快照冻结，只影响新 Run；变更落审计 | S-05 |
| RULE-09 | 业务规则 | review 人工超时默认 deny，且计入 Run deadline | E-03 |

#### 2.5.2 功能验收场景

> 场景唯一源：`./mss-command-inspector-integration.scenarios.md`。此处只列设计影响。

| 场景ID | 设计影响 / 备注 |
|--------|----------------|
| S-01 | allow 正常执行；经 §3.2.1 卡点 + §3.2.2 MCP 后端；审计落 §3.3.4 |
| S-02 | review 待确认→文本回复批准→以冻结参数重放入 pipeline；涉及 §3.4.3 + §3.2.4 |
| S-03 | block 不执行并回原因；§3.2.3 |
| S-04 | 建定时任务含 review 命令被拒；§3.5.2 |
| S-05 | 改 `adjudication_mode`/`on_unavailable` 只影响新 Run 且落审计；§3.3.3 |
| E-01 | 后端不可用→按 `on_unavailable`，默认 FAIL_CLOSED；§3.2.5 |
| E-02 | `curl\|sh` 直接 block；§3.5.4 |
| E-03 | review 超时→ deny + 计入 deadline；§3.4.3 |
| E-04 | 审跑不一致→不执行+告警；§3.5.3 |
| E-05 | 审核凭证无泄露；§3.3.3 |

#### 2.5.3 非功能指标（承接 PRD 5）

| 指标ID | 类型 | 要求 | 设计落点 |
|--------|------|------|---------|
| NFR-PERF-01 | 性能 | 审核为执行前同步前置；超时/重试沿用平台现有工具调用配置（D7） | §3.5.5 |
| NFR-SEC-01 | 安全 | 凭证不泄露；开关变更审计 | §3.3.3 |
| NFR-SEC-02 | 安全 | 默认 ENFORCE+FAIL_CLOSED；OBSERVE/FAIL_OPEN 需显式开通+强告警 | §3.2.5 |
| NFR-REL-01 | 可用性 | 审核不可用不得静默全转人工；快速失败并明确报错 | §3.2.5 |
| NFR-COMPAT-01 | 兼容性 | 后端可替换（MCP/core/so），上层零改动 | §3.2.2 |

#### 2.5.4 验证环境假设

| 维度 | 假设 | 验证方式 / 参数 | 不满足时 |
|------|------|----------------|---------|
| 容量 | 单命令审核，无批量压测；审跑一致 hash 断言必过 | 单测 fixture + integration | 记录缺失项与 owner |
| 硬件 | 标准 dev/test 环境 | 人工检查 | 记录缺失项与 owner |
| 依赖 | 一个可调用的审核 MCP（带 allow/block/review 判定）+ 一个 fake 后端；PostgreSQL（含迁移） | 人工检查 | 记录缺失项与 owner |
| 测试预算 | Task tests 覆盖 unit（映射/降级/启发式）+ integration（卡点/审计/迁移）；全量回归与 E2E 留 CI | 人工核对任务文档 | 记录未覆盖风险与 owner |

---

## 3. 技术设计

### 3.1 方案选型

#### 关键决策记录

| 决策点 | 选择 | 被否决项 | 理由 | 可逆性 |
|--------|------|---------|------|--------|
| 审核卡点位置 | 叠加进现有 `ToolExecutionPipeline.policy` | 新开独立卡点 / 在 handler 内前置 | policy 是所有工具唯一必经处且在 handler IO 前，天然覆盖全部执行路径、新增工具零改动（gaps 8.1） | 易 |
| policy 同步→异步 | `policy` 改为 `async Callable`，`_blocked` 处 `await` | 同步查缓存表 | MCP 调用是 async；缓存表有竞态且复杂（gaps 8.2） | 易 |
| 后端抽象 | `AdjudicationBackend` Protocol + 工厂，MCP 为首个实现 | 直接绑定 MCP 客户端 | 未来 core/so 接入时上层零改动（FEAT-02/NFR-COMPAT-01） | 易 |
| 审核方定位 | 能力角色 `COMMAND_ADJUDICATOR` + 配置映射 | 写死 server key / 工具名 | 换实现/改名只改配置（gaps 8.3） | 易 |
| review 人工确认载体 | 复用 ask_user 文本问答 + 中断恢复 | 新造阻塞式同步等待通道 | 复用已验证的挂起/恢复与文本回传；不重复造轮子（D1/D3） | 中 |
| 审跑一致 | 送审用 pipeline 冻结的 `PreparedToolCall.arguments`，`final_command_hash` 断言 | 审核侧自行拼命令 | 杜绝审 A 跑 B（D5/8.11d） | 易 |

#### 技术栈

| 类别 | 选型 | 选型理由 |
|------|------|---------|
| 语言 | Python 3.12 | 现有栈 |
| 框架 | FastAPI / SQLAlchemy / pydantic v2 | 现有栈 |
| 数据库 | PostgreSQL（JSONB + 迁移） | 现有栈，capabilities 与审计用 JSONB |
| 消息/缓存 | Redis | 沿用平台现有工具调用超时/重试 |

### 3.2 架构设计

```mermaid
graph TB
    subgraph "执行内核 agent-core"
        P["ToolExecutionPipeline.prepare_execution"]
        G["DispatchGate（现有）"]
        POL["_blocked → await policy（改异步）"]
        ADJ["AdjudicationPolicy 装饰器"]
        H["handler IO（run_prepared）"]
    end
    subgraph "审核能力（可插拔）"
        BE["AdjudicationBackend（Protocol）"]
        MCP["McpAdjudicationBackend"]
        CORE["CoreAdjudicationBackend（预留）"]
        SO["SoAdjudicationBackend（预留）"]
        FAC["Backend 工厂（配置决定实现）"]
    end
    subgraph "外部"
        SRV["审核 MCP Server（能力角色 COMMAND_ADJUDICATOR）"]
    end
    subgraph "人工与审计"
        SUS["SuspensionRequest / ask_user 文本问题"]
        TA["runtime.tool_call_audit"]
        EA["runtime.egress_audit"]
    end
    P --> G --> POL --> ADJ
    ADJ --> BE
    FAC --> BE
    MCP -.实现.-> BE
    CORE -.预留.-> BE
    SO -.预留.-> BE
    MCP --> SRV
    ADJ -->|review| SUS
    ADJ -->|落审计| TA
    MCP -->|调用记录| EA
    ADJ -->|allow| H
```

#### 技术分层

```mermaid
graph LR
    A["runner._prepare_call"] --> B["pipeline.prepare_execution"]
    B --> C["_blocked(): await policy"]
    C --> D["AdjudicationPolicy.adjudicate"]
    D --> E["AdjudicationBackend.adjudicate"]
    E --> F["McpAdjudicationBackend → MCP"]
    D --> G["判定映射 → ToolPolicyDecision / 中断信号"]
```

#### 外部依赖清单

| 外部系统 | 依赖类型 | 协议 | 超时 | 降级策略 |
|---------|---------|------|------|---------|
| 审核 MCP Server | 远程调用 | Streamable HTTP（本期） | 沿用平台工具调用超时/重试（D7） | 按 `on_unavailable`（默认 FAIL_CLOSED） |

### 3.2.1 卡点选型细节（FEAT-01）

- `prepare_execution` 现有顺序：`registry.get → jsonschema → validate_and_hook → gate → _blocked(policy) → run_prepared(handler IO)`。
- 审核叠加进 `_blocked` 调用 policy 的位置，**不新增卡点**。`gate` 仍在 policy 之前，保持"blocked attempt / unknown write 不被 policy 绕过"。
- 审核对象判定：`build_prepared_call` 已算好的 `PreparedCall.effect`，当 `effect == ToolEffect.EXTERNAL` 且 `retry_safety != READ_ONLY` 时纳入审核（通用识别，不写死工具名）。
- MCP 调用（`mcp::`）在 `build_prepared_call` 中，若 `source=="MCP"` 且非只读，`effect` 已被提升为 `EXTERNAL`，自动被覆盖 —— 对应 gaps 2.2 指出的"MCP 执行处硬编码 ALLOW"缺陷。

#### 执行路径对 agent 透明，但对审核必须"可见最终串"（重要前提）

命令审核通过后，实际执行路径（已核代码）：**两类**——① 内置执行工具 `EXECUTE_TOOL`（`name="execute"`，`skill_tools.py`），它是**同一个 ToolDefinition**、`effect=ToolEffect.EXTERNAL`，按 `target` 分三支：`target=workspace`（workspace shell）、`target=draft`（技能草稿 shell）、`target=skill`（技能自执行）；② MCP 下发（`mcp::`）。**"透明"要分两层理解，不可混淆**：

- **对 agent（模型）透明** ✓：模型只看到 `execute`（带 target 参数）和 `mcp::`，无需知道背后是 sandbox、命令通道还是接口。审核插在 `ToolExecutionPipeline.prepare_execution`（policy），模型完全无感——这一层就是现状，也是本设计不逐点改 skill_tools 的理由（一个 `execute` 工具天然整体被覆盖）。
- **对审核必须可见、且审的必须是"最终执行的那一条"** ✓（硬约束）：审核发生在工具入参的**命令字段**上（`target=workspace`/`target=draft` 的 `arguments["command"]`），这与最终下发到执行通道的是**同一份冻结字符串**，满足 FEAT-07 审跑一致。**注意 `target=skill` 的最终 bash 是技能运行时才拼的**，审核只到"调用级"（见下方封装型工具的诚实口径）。

**真实陷阱（透明≠审不到实际内容）**：像 `execute skill`、`mcp::` 这类**封装型工具**，工具名本身代表一个封装动作，审核看到的"工具入参"未必等于目标机上最终执行的 bash（技能内部可能再拼命令/自执行）。这对应 gaps 2.2「技能内自执行命令可绕过」缺陷。**强制约束**：

1. 凡"最终落到执行一条命令/一次写"的工具，**必须把"最终命令文本"作为可审字段暴露给卡点**（`effect=EXTERNAL` 的通用识别负责触发，命令字段负责提供文本）；
2. 若某封装型工具**无法**向卡点暴露最终执行串（如技能内部隐藏自执行），则按 FEAT-09 的保守启发式兜底——**默认 review，不得因"模型透明"而跳过审核**；
3. 后续若有新增执行类工具未声明 `EXTERNAL` 或未暴露最终串，视为**绕过审核的缺陷**，测试用例应覆盖"新增执行类工具自动纳入审核"。

> **产品诚实承诺（P-1，写进 PRD/用户可见文案口径）**：对 `target=skill`、`mcp::` 等**运行时才拼最终命令**的封装型调用，fluxion **审核到"调用级"（工具标识 + 可见参数 + 调用意图），不保证审到技能/远程 MCP 内部最终执行的 bash 文本**。这类调用若审核工具无法判定，一律按 FEAT-09 默认 review 转人工，由人结合命令调用上下文拍板。**文档与验收不得承诺"所有命令级审跑逐字节一致"**——逐字节一致只对 `target=workspace`/`target=draft` 这类能暴露最终串的直执行分支成立。

### 3.2.2 可插拔审核后端（FEAT-02）

稳定内部契约（审核逻辑只依赖它们，与"MCP/core/so/任何具体审核工具"无关）。

> **设计原则（关键）**：契约只保留**最小必需集**——换任何审核工具（MCP/core/so，字段多寡、命名各异）都只需满足这一组最小字段即可接入。**审核工具自己产出的附加信息（分数、命中规则、findings、trace 等）由审核工具自己负责记录/呈现，fluxion 契约不承接、不透传、不解释。**

**契约：仅最小必需集**

| 契约 | 字段 | 说明 |
|------|------|------|
| `AdjudicationRequest` | `command_id`(=tool_call_id) | 送审命令的唯一标识，与 `tool_call_audit.tool_call_id` 关联 |
| | `command_text`(送审文本，==下发文本) | 送审与下发同一份冻结串（D5 审跑一致） |
| | `tool_name`、`source`、`effect` | 调用元信息 |
| `AdjudicationVerdict` | `decision: Literal["allow","block","review","unavailable"]` | **唯一必需裁决**；`review` 隐含需人工，`unavailable` 隐含不可用 |
| | `reason: str` | block/review 回给模型的可见原因（FEAT-03 要求的受控回因，非附加信息） |
| | `raw_ref`(后端类型+版本) | fluxion 后端自身填充，用于审计 `adjudicator_ref`；非审核工具提供 |

| 契约 | 形态 | 说明 |
|------|------|------|
| `AdjudicationBackend` | Protocol | `async def adjudicate(req) -> AdjudicationVerdict` |
| Backend 工厂 | 函数/注册项 | 按配置选实现：`mcp` → `McpAdjudicationBackend`；`so` → `SoAdjudicationBackend`（ctypes 加载 core `.so`）；`builtin` → `BuiltinAdjudicationBackend`（仅验证） |

- `McpAdjudicationBackend`：按 role 解析审核官（`catalog.find_role("COMMAND_ADJUDICATOR")`），用 `request_map` 组装入参、`verdict_paths` 解析响应 → `AdjudicationVerdict`。代码中不出现具体 server key/工具名。
- **最小接入**：`verdict_paths` 只需配 `decision`（可选再配 `reason`）；审核工具只回一个 `allow/block/review[/unavailable]` 就能接入。解析不到 `decision` → 视为 `unavailable` → 走 `on_unavailable`。
- **附加信息归审核工具自己管**：分数、命中规则、findings、trace 等一概不进 fluxion 契约、不进 fluxion 审计字段；审核工具要在自己侧记录/呈现就自己负责。fluxion 侧不承接、不透传。
- 后端类型进入审计 `adjudicator_ref`：`mcp:<server_key>@<revision>`、`so:<basename>@<sha256前12位>`（已实现）、`builtin:<name>`（验证桩）。
- **换后端零改动验收（扩展性，FEAT-02/NFR-COMPAT-01）**：不能只"换一种 MCP"，必须验证**形态无关**。三种形态跑同一用例集：
  - `BuiltinAdjudicationBackend`：进程内函数形态（验证桩，配置 `builtin` 启用）；
  - `SoAdjudicationBackend`：ctypes 加载外部 core `.so` 的生产形态（配置 `so` 启用，C ABI 见 §7）；
  - `McpAdjudicationBackend`（TASK-003）：网络 MCP 形态。
  契约测试对三形态驱动相同用例（allow/block/review/unavailable + 异常→unavailable），断言 `AdjudicationPolicy` 行为、`AdjudicationVerdict` 字段、审计产出**逐项一致**。**边界**：判定算法本身在外部 `cmdinspect-core`（独立 Go 仓库），本仓只做 ABI 适配、装配与降级；`builtin` 仅用于验证可插拔性。

#### 以 cmdinspect 为"第一个实现"的取舍（**不以其字段为设计基准**）

cmdinspect 分内核 `cmdinspect-core`（Go，判定 + 审计记录结构）与壳 `cmdinspect-biz`（MCP server + 存储 + HTML 审计页）。**它只是第一个接入的审核实现，不允许它反过来塑造 fluxion 契约**——否则换一个字段更少/命名不同的审核工具就适配不了。以下按"换一套审核也能用"的视角给出取舍：

**只借两类东西（与具体工具无关）**：

| 借鉴点 | 为什么与"具体工具"无关 | fluxion 侧落点 |
|--------|----------------------|---------------|
| `command_id` 作跨层关联键 | 任何审核都要能"审了哪条命令、跑了哪条"对上号 | D5：`command_id = tool_call_id`（由 fluxion 主动传入，不依赖对方指纹兜底） |
| “审计不参与判定、失败不阻断裁决” | 这是通用可靠性原则，与谁实现无关 | 审计写失败打告警但不阻断执行裁决 |

**不借它的字段形状（重要）**：cmdinspect 的 `Verdict` 有 `Score/Operations/Findings/Source/Trace/Context/Target` 等丰富字段。**这些属于审核工具自己的关注点，由审核工具自己记录/呈现；fluxion 契约不承接、不建字段、不透传。**

- 不进 `AdjudicationVerdict`，也不引入 `context`/`extras` 之类可选层——契约只有 `decision`(+`reason`/`raw_ref`)；
- 运维若想看某审核工具的分数/命中规则等，直接去该审核工具自己的审计页（如 cmdinspect 的 `/audit`）看。

**完全不借的部分**：存储层（cmdinspect 用 `audit_records` 单表，fluxion 用 `tool_call_audit`+新列）、HTML 审计页、JSONL/SQLite/pgx 代码（Go，fluxion 是 Python）。

**一句话**：fluxion 只向审核工具要**一个裁决 `decision`（+可见原因 `reason`）**；其余一切审核工具自己负责。换一个只会回 `allow/block/review` 的工具，`verdict_paths` 配 `decision` 一条映射即可接入，上层零改动。

#### 常见误解澄清（两个正交维度，别混淆）

> 复核时反复出现的两个疑问，回答如下。核心：**"谁是审核官"和"哪些调用要审"是两个正交的维度。**

**(1) agent 怎么知道接入的 MCP 就是"审核 MCP"？—— agent 不需要知道，也不应该知道。**

- **不是让模型认**：模型看到的是普通 MCP 工具目录（`mcp::<server>::<tool>`），它不知道该调哪个来审核；我们也不让模型自己调审核。
- **是框架按能力角色认**：运行时准入扫该租户所有 enabled 的 MCP server，找**声明了 `role=COMMAND_ADJUDICATOR`** 的那一个（`find_role`）。"谁是审核官"完全由配置声明（`control.mcp_server.capabilities`），**代码不出现任何 server key / 工具名**。
- 换 MCP / 改名 / 换工具，只要配置那条 role 指过去，框架自动认新的，模型无感、代码零改动。
- **现状前提**：`mcp_runtime_adapter.py` 当前的 server 描述里 `"capabilities": {}` 是空占位、`ResolvedMcpServer` 无该字段——所以"按 role 认审核官"是本需求**新建**能力（§3.2.2/§3.3.1/§3.3.2）。

**(2) agent 接了很多 MCP，怎么知道"哪些调用要卡点审核"？—— 不看"接了哪个 MCP"，只看"这次调用是不是执行类副作用"。**

- 审核判定**不按 MCP 来源**，而按 `PreparedCall.effect == EXTERNAL 且 retry_safety != READ_ONLY`（执行类）统一判定，对**所有工具**一视同仁（MCP/技能/内置）。
- 只读 MCP 工具（查询类）→ 不审；有副作用 MCP 工具 → 审（`build_prepared_call` 对 `source=="MCP"` 且非只读的把 effect 提升为 `EXTERNAL`，自动命中）。
- **接了 100 个 MCP 也只需维护"哪些调用是执行类"这一个判定**，不随 MCP 数量膨胀。

### 3.2.3 判定映射（FEAT-03）

| 审核结果 | 映射到 pipeline | 行为 |
|----------|----------------|------|
| `decision=allow` | `ToolPolicyDecision(allowed=True)` | handler 执行 |
| `decision=block` | `ToolPolicyDecision(False, reason, "COMMAND_BLOCKED")` | handler 不执行，错误回模型（可纠正换写法） |
| `decision=review` | 抛"需人工确认"中断信号（见 §3.4.3） | 本回合不执行，回合末挂起呈现待确认文本提示；批准后以冻结参数重放（§3.2.4） |
| `decision=unavailable` / 无后端 / 异常 / 超时 / 格式异常 | 按 `on_unavailable`（§3.2.5） | 默认 `COMMAND_ADJUDICATOR_UNAVAILABLE` fail-closed |

**单次执行类调用的判定主流程（含启发式下限，串起 §3.2.2 后端与 §3.2.5 降级）**：

```mermaid
flowchart TD
    S["执行类调用（effect=EXTERNAL 且 retry_safety≠READ_ONLY）"] --> T{"mode"}
    T -->|OFF| EX["直接执行 + 未审核标记审计"]
    T -->|OBSERVE / ENFORCE| H{"启发式 classify（仅 ENFORCE 生效）"}
    H -->|"命中 block（内容不可见/可变形链）"| BLK1["直接拦截 COMMAND_BLOCKED（不进后端）"]
    H -->|review 或 None| BE["调用后端 backend.adjudicate"]
    BE -->|异常 / 无后端| UN["unavailable"]
    BE -->|allow / block / review| SET["settle(settings, outcome)"]
    UN --> SET
    SET -->|"ENFORCE+allow"| CHK{"启发式下限=review?"}
    CHK -->|是| REV["升级为 review（不掩盖需确认）"]
    CHK -->|否| EXE["执行"]
    SET -->|block| BLK2["拦截回模型"]
    SET -->|review| REV
    SET -->|"OBSERVE 任意裁决"| EXE
    REV --> SUS["回合末挂起 COMMAND_REVIEW 文本提示（§3.4.3）"]
```

图说明：该流程图回答"一次执行类调用在 policy 层被如何判定"。三个关键结论：① **启发式 `block` 链根本不进后端**（安全前置拦截）；② 后端放行也可能被**启发式 review 下限**升级为需确认（执行已有脚本不当放行）；③ `OBSERVE` 下任何裁决都不阻断，`ENFORCE` 下按 `settle` 收敛。与 §3.2.5 降级矩阵一一对应，图仅作主路径速览，全 9 组合以 §3.2.5 表为准。

### 3.2.4 review 重放机制（FEAT-04，技术要点）

> 这是本设计最关键的落地细节，也是评审需要拍板的技术点。

**约束冲突**：当前 runner 批次内工具失败只转成 `ToolResult`（`_prepare_call` 把结果收成 `_CallOutcome`），**不能"批次内单工具阻塞等人工"**；挂起只发生在完整回合边界（`_checkpoint_tool_round`）。要同时满足：① review 不执行；② 批准后以**同一 `tool_call_id`+冻结参数**重放（D5 审跑一致、TOCTOU 防护）；③ 不静默卡死。

**选定方案（回合末挂起 + 冻结调用重放）**：

1. review 结果当作该工具的**终态「待人工」**（`_CallOutcome` 带 `PENDING_REVIEW` 语义），本回合不执行 handler。
2. 回合末 `_checkpoint_tool_round` 检测到有待人工调用 → 用现有 `SuspensionRequest(kind=HUMAN_INPUT)` 机制挂起（`reason=COMMAND_REVIEW`），同时把**待审冻结调用**（`tool_call_id` + `prepared_args_hash` + `final_command_hash`）写入 checkpoint/`RunInterrupt.proposal_json`。
3. 用户文本回复"批准/拒绝" → `resolve_generic_interrupts` 的 `COMMAND_REVIEW` 分支用 `normalize_decision` 收敛（命中 approve/批准/同意 视为批准，其余一律视为拒绝），标记 RESOLVED 并记 input。
4. **批准后重放**：runner 恢复时读取冻结调用，**仅跳过 adjudication 这一步**，以原冻结参数重放；拒绝则产出 `COMMAND_BLOCKED` 终态回模型并记录拒绝理由。

**review 生命周期状态机（覆盖批准/拒绝/超时/重启四条出口）**：

```mermaid
stateDiagram-v2
    [*] --> 判定中: 执行类调用进入 policy
    判定中 --> 已放行: allow
    判定中 --> 已拦截: block
    判定中 --> 待人工: review（本回合不执行 handler）
    判定中 --> 不可用: unavailable / 超时 / 异常
    不可用 --> 已放行: FAIL_OPEN（强告警）
    不可用 --> 已拦截: FAIL_CLOSED / REQUIRE_HUMAN 无人值守
    不可用 --> 待人工: REQUIRE_HUMAN 有人值守
    待人工 --> 已挂起: 回合末写 checkpoint（tool_call_id+prepared_args_hash+final_command_hash）
    已挂起 --> 已批准: 文本回复命中 approve/批准/同意
    已挂起 --> 已拒绝: 文本回复其它（fail-closed）
    已挂起 --> 已拒绝: 超时 expires_at（计入 Run deadline）
    已挂起 --> 已挂起: 进程重启（checkpoint 无 review_outcome，原样重挂起）
    已批准 --> 已放行: 恢复重放（仅跳过 adjudication，其余校验照常）
    已放行 --> [*]
    已拦截 --> [*]
    已拒绝 --> [*]
```

图说明：该状态机回答"一条 review 命令从判定到终态可能走的全部路径"，重点是四个非平凡出口——**批准放行、文本拒绝、超时拒绝、进程重启仍待人工**，以及 `unavailable` 在不同 `on_unavailable`/值守态下的分叉。它与 §3.2.5 降级矩阵一致：`已放行/已拦截` 对应最终 `ToolPolicyDecision`，`待人工` 对应 `ReviewSignal` 挂起。正文（上文 1–4 步）已完整描述每条迁移，图仅为阅读加速。

**首轮挂起时序（review 判定 → 回合末挂起 → 文本呈现 → 等待回复）**：

```mermaid
sequenceDiagram
    autonumber
    participant R as runner（本回合）
    participant P as AdjudicationPolicy
    participant CK as checkpoint
    participant U as 用户
    R->>P: prepare_execution 逐条送审
    P-->>R: review → ReviewSignal（本回合不调 handler）
    R->>R: _prepare_call 产 PENDING_REVIEW（不清计数/不报完成）
    R->>CK: 回合末 _checkpoint_tool_round：写冻结调用 + adjudication=review
    R->>U: COMMAND_REVIEW 文本提示（命令原文 + reason，串行逐条）
    Note over U,R: 无人值守通道（CI/定时）不挂起，一律 deny（§3.5.2）
    U-->>R: 文本回复（approve/批准/同意 或 其它）
    alt 批准
        R->>R: 登记已批准冻结调用 → 进入重放时序
    else 其它 / 超时
        R->>R: 产 COMMAND_BLOCKED 终态回模型 + 记 deny_reason
    end
```

图说明：该时序图回答"review 首次发生这一回合里，谁在什么时机做了什么"，补状态机只画状态、不画交互的空缺。关键点：**挂起发生在回合末（不是批次内阻塞）**，文本提示串行逐条呈现，无人值守通道不进入等待分支。批准后转入「重放执行时序」，拒绝/超时直接落终态。

**重放执行序列（SC-4，精确到 gate 与 policy 边界）**：重放**只豁免 adjudication**，其余校验照常。按以下顺序：

1. 从 checkpoint 读冻结调用（`tool_call_id` + `prepared_args_hash` + 冻结参数原文 + `final_command_hash`）。
2. 校验 `prepared_args_hash` 与冻结值一致（防参数被篡改/漂移）；不一致 → 视为审跑不一致缺陷，不执行 + 告警（E-04）。
3. **`gate` 正常重跑**（blocked attempt / unknown write 判据按既定语义，不豁免）。
4. 进入 `prepare_execution`（policy 卡点）时，`AdjudicationPolicy` 识别到该 `command_id` 在"已批准登记"中 → **只跳过 adjudication 二次审核，直接 allow**；同一 `prepare_execution` 里 `_preflight_gate` 的其它校验（blocked attempt / unknown write / skill 校验等）照常执行。
5. 进入 handler 执行；执行前断言 `sha256(实际下发文本) == final_command_hash`，不等 → 不执行 + 告警。
6. 写审计（含 `final_command_hash`、`human_review.outcome=approved`）。

**重放执行时序（批准后恢复，展示"只豁免 adjudication"边界）**：

```mermaid
sequenceDiagram
    autonumber
    participant U as 用户
    participant R as runner（恢复）
    participant CP as checkpoint
    participant G as gate / _preflight_gate
    participant P as AdjudicationPolicy
    participant H as handler IO
    participant A as 审计
    U->>R: 文本回复"批准"
    R->>CP: 读冻结调用（tool_call_id + prepared_args_hash + 参数原文 + final_command_hash）
    R->>R: 校验 prepared_args_hash 与冻结值一致
    alt hash 不一致（E-04）
        R->>A: 记审跑不一致缺陷 + 告警，不执行
    else hash 一致
        R->>G: gate 正常重跑（blocked attempt / unknown write 不豁免）
        G-->>R: 通过
        R->>P: prepare_execution（policy 卡点）
        P->>P: 命中"已批准登记"→ 只跳过 adjudication，直接 allow
        P-->>R: allow
        R->>H: 执行前断言 sha256(下发文本)==final_command_hash
        alt 断言通过
            H-->>R: 执行结果
            R->>A: 写审计（final_command_hash, human_review.outcome=approved）
        else 断言失败
            R->>A: 不执行 + 告警
        end
    end
```

图说明：时序图回答"批准后重放时，哪些步骤被豁免、哪些照常"。结论是**只有 `AdjudicationPolicy` 的 adjudication 一步被跳过**（由已批准登记识别），`gate`/`_preflight_gate`/两次 hash 校验都照常执行——这正是审跑一致与 TOCTOU 防护的落点。参与者与职责见正文 1–6 步与「关键实现点」。

**关键实现点**：
- 需要一个「已批准冻结调用」的登记（按 `tool_call_id`），使重放时 policy 层识别"该调用已被人工批准 → 跳过 adjudication"。**该豁免仅作用于 adjudication，不豁免 `_preflight_gate`（gate）/ `prepare_execution` 其余校验 / hash 断言**。登记随 checkpoint 持久化，跨挂起/恢复不丢。
- **批准记忆下沉到命令身份（`final_command_hash`）**：一次批准后，**同一命令串**在本 Run 内再次被模型提交（新的 `tool_call_id`、相同 `final_command_hash`）时**直接执行、不再二次送审**——避免"批准一次→执行失败/原样重试→又被拦→又要批准"的死循环（"不该出现多次审核"）。判定与持久化：`runner` 在重放批准时把 `final_command_hash` 记入本 Run 的 `approved_command_hashes`（随 checkpoint 持久化、恢复时读回）；`_prepare_call` 捕获 review 信号时若命中该集合则经 `prepare_execution(skip_policy=True)` **跳过 adjudication 卡点**、按模型本次真实入参直接执行，**真实结果/错误原文回传模型与用户**用于优化命令。命令一旦改动（hash 变化）即视为新命令，重新送审（审跑一致）。拒绝仍按 `tool_call_id` 处理，互不影响。
- 重放**必须**使用 checkpoint 里的冻结参数原文与复用的 `final_command_hash`，禁止模型重新生成命令文本（否则违反 D5）。
- **裁决器工具不向模型暴露（单一审核入口）**：`capabilities` 声明了 `role`（如 `COMMAND_ADJUDICATOR`）的工具属于**运行时审核能力**，`executor` 在构造"注册给模型的 MCP 工具清单"时把这些 role 工具摘除；裁决后端仍用完整 `request.mcp_servers`（`_make_policy`），审核能力不变。效果：模型看不到 inspector 工具、不会自行"预检→`ask_user`→再 `execute`"，命令审批只经运行时对 `execute` 的**那一次 `command_review`**（配合 `execute` 工具描述里的"直接执行、不要用 `ask_user` 预确认"指令）。同服务器的非 role 工具不受影响；若需连 sibling 检测工具也隐藏，把它在 `capabilities` 里也声明为 role，无需改代码。
- **送审路由归策略层（skill 路由预留）**：某条工具/skill 是否送审，由 `AdjudicationPolicy` 依工具 `effect`/风险标记决定（高危 skill→`review`，未标记→`allow`）。这与"模型能否看到裁决工具"是两件事，互不影响；后续"高危 skill 强制审核"只需在策略层按 skill 风险标记路由，无需改动模型工具暴露。
- **已落地（库版 backend）**：`AdjudicationBackend` 是 Protocol，policy 与之解耦；已实现 `SoAdjudicationBackend`（ctypes 加载 core `.so`）与验证用 `BuiltinAdjudicationBackend`，用配置在 `mcp` / `so` / `builtin` 间切换。库版从结构上根除"模型误调审核器"问题，也不引入外部 MCP 的网络跳数；代价是审核逻辑与 runtime 发版耦合（`.so` 随镜像发布，升级/回滚以 `adjudicator_ref` 的哈希确认）。
- **配置面（Console UI）**：MCP 的 `capabilities` 声明输入框归入「高级设置」；其提示文案说明"声明了 `role` 的工具属运行时直接调用、不暴露给模型，以防模型自行发现并调用一次"，让配置者理解 role 工具为何对模型不可见。
- 超时（D6）：挂起沿用 `RunInterrupt.expires_at`（= Run deadline），到时按 deny 处理并计入 Run deadline。

**与快照规则的对应（A3，必须钉死——否则重启恢复会误判）**：

`PENDING_REVIEW` 不是"结果未知的外部操作"，而是**结果确定（尚未派发）+ 等待人工**的中间态。按 `harness-snapshot` 规则对齐：

- **RULE-005「检查点保留待完成操作」**：挂起时把待审调用作为**"已准备但未派发"事实**写入持久检查点（`tool_call_id` + `prepared_args_hash` + 冻结参数原文 + `final_command_hash` + `adjudication=review`）。恢复时**必须从检查点读回该事实**，不得重新解析当前工具定义、不得换入口。
- **RULE-003/007「已准备无可核实完成事实的调用视为结果未知，不得变参/换入口重做」**：正因如此，重放**只能用冻结参数原文 + 同一 `tool_call_id` + 同一入口**（方案甲满足；方案乙"模型重新发命令"违反此条，已排除）。`PENDING_REVIEW` 的 `_CallOutcome` 是**本回合内**的瞬态；**持久化的是检查点里那条"已准备未派发 + 已批准登记"事实**，二者不可混淆。
- **RULE-001「恢复同一执行不能重新解析当前定义」**：恢复路径从检查点读冻结调用，沿用冻结的 `tool_name`/参数/身份再进 `prepare_execution`，不重新 discover。
- **进程重启场景（A3 要点）**：重启后若 Run 仍处于"待审核"挂起（用户还没批），恢复必须**原样重新挂起/继续等待**，而**不是**把它当成"未核实外部操作"重新送审或直接禁止重做。判定依据：检查点里 `adjudication=review` + 无 `review_outcome` → 仍待人工；有 `review_outcome=approved` + 未派发 → 走批准重放；有 `review_outcome=rejected` → 终态拒绝。**这一条需在 TASK 里补「重启后待审 Run 恢复」单测**。

> **评审拍板点（已定）**：采用**方案甲 = 回合末挂起 + 已批准冻结调用按同一 `tool_call_id`+参数重放**。另一条更省事的「批准后让模型下一轮重新发命令」（方案乙）会让模型重新生成命令文本，可能与原送审文本不一致，**违反 FEAT-07 审跑一致与 D5，已排除**。方案甲改动面主要在 `runner.py` + pipeline 协同 + 审计/checkpoint 字段，非全仓连锁，但下述消费方风险必须逐个处理。

#### ⚠ `_CallOutcome` 消费方风险备注（`PENDING_REVIEW` 落地的关键）

`_CallOutcome`（`runner.py` 的 `class _CallOutcome`）是贯穿 runner 的一等公民，当前只有 `status: str` + `content: str`。新增 `PENDING_REVIEW` 终态后，**下列所有消费点都必须显式认得它**，漏一处就会把"待人工"误判成"成功"或"失败"：

| 消费方 | 位置 | 对 `PENDING_REVIEW` 的正确处理 | 漏改后果 |
|--------|------|------------------------------|---------|
| `_TOOL_STATUSES` 映射表 | `runner.py` 的 `_TOOL_STATUSES` | 新增 `PENDING_REVIEW → PENDING_REVIEW`（或不映射、在该处特判） | 落 `ERROR`/`KEY` 缺失，审计/事件状态错 |
| `_prepare_call` / `_run_prepared` 产出点 | `runner.py` 的 `_prepare_call` / `_run_prepared` | review 结果产出 `PENDING_REVIEW`，**不调 handler** | review 命令被直接执行（安全失效）|
| `_track_failure` | `runner.py` 的 `_track_failure`（判据 `code is None and outcome.status != "ERROR"`） | **必须排除 `PENDING_REVIEW`**：不得清空 `identical_failures`、不得计入失败、不得置 `no_progress` | 待人工被当"成功"清零计数，或误触发失败停止 |
| `_execute_tools` 主循环 | `runner.py` 的 `_execute_tools` | `executed` 收集与 `_track_failure` 调用需区分 PENDING_REVIEW（本回合不执行、待挂起） | 被当正常完成收口 |
| `_finish_tool_round` | `runner.py` 的 `_finish_tool_round` | **不得把 `PENDING_REVIEW` 当"已完成"发 `tool.completed`**（否则用户以为命令已跑）；改由挂起路径上报"待审核" | `tool.completed` 谎报执行完成 |
| 回合末挂起判定（新增） | 在 `_checkpoint_tool_round` 前 | 检测到任一 `PENDING_REVIEW` → 用 `SuspensionRequest(HUMAN_INPUT, reason=COMMAND_REVIEW)` 挂起，并冻结调用写入 checkpoint | 待人工不挂起，Run 卡住无卡 |

**`PENDING_REVIEW` 穿透各消费点（漏改一处即安全失效或谎报完成）**：

```mermaid
flowchart LR
    PR(["review 裁决"])
    PR --> C1["_prepare_call / _run_prepared<br/>产出 PENDING_REVIEW，不调 handler"]
    C1 --> C2["_TOOL_STATUSES<br/>映射 PENDING_REVIEW"]
    C2 --> C3["_track_failure<br/>排除：不清计数/不计失败/no_progress"]
    C3 --> C4["_execute_tools<br/>区分 PENDING_REVIEW，本回合不执行"]
    C4 --> C5["_finish_tool_round<br/>不发 tool.completed"]
    C5 --> C6["回合末挂起判定（新增）<br/>SuspensionRequest(HUMAN_INPUT, COMMAND_REVIEW)"]
    C6 --> WAIT(["挂起等待文本回复"])
    C1 -.漏改.-> X1["review 命令被直接执行（安全失效）"]
    C3 -.漏改.-> X3["待人工被当成功清零 / 误触发失败停止"]
    C5 -.漏改.-> X5["谎报 tool.completed，用户以为已执行"]
    C6 -.漏改.-> X6["不挂起，Run 卡死无提示"]
```

图说明：该图回答"新增 `PENDING_REVIEW` 终态必须流过哪些消费点、漏改各自后果"。结论：6 个消费点缺一不可，其中 `_prepare_call`（不调 handler）、`_track_failure`（不清计数/不计失败）、`_finish_tool_round`（不谎报完成）三处漏改会分别导致**安全失效、状态误判、谎报完成**。逐点正确语义以上表为准，图为漏改风险速览。

**落地要求**：实现该 TASK 时，先把上表逐行核对改写，并补单测覆盖"PENDING_REVIEW 不清计数、不报完成、必挂起"，再写重放机制。这是本需求**语义最易出错**的地方，复杂度标「大」即源于此，不是代码量。

#### 3.2.4.1 挂起完整性：为被拦命令补"待审批"合成结果（方案甲落地要点）

**问题（缺陷根因）**：checkpoint 的完整回合校验 `continuation_service._ensure_complete_round` 要求「assistant 声明 + 每个声明的 tool 都有结果」必须 1:1 配对，否则抛 `ValueError`。而 review 挂起的语义恰恰是"已声明、**故意不执行、无结果**"，两者冲突 → **任何一条命令真正转 review，`_suspend_command_review` 写检查点即崩**。block/allow/unavailable(FAIL_CLOSED/FAIL_OPEN)/OFF 都不产生 `pending_reviews`，不触碰此路（`human_question.suspend` 仅在 `progress.pending_reviews` 非空时进该分支；`runner._track_failure` 对 `PENDING_REVIEW` 早退）。

**方案（合成结果事件，模仿 `TOOL_BUDGET_EXHAUSTED`）**：挂起前，为每条被 review 拦下的命令补一条 canonical `TOOL_CALL` 结果事件，结果码 `COMMAND_REVIEW_PENDING`（语义=已声明、待人工、未执行）。目的是让完整回合校验通过，并把"故意未执行"变成**可追踪的正式状态**，恢复时能区分"待审批"与"漏执行"。

**硬约束（方案落地必须满足，否则引入新缺陷）**：

1. **只补 canonical/流事件，不补审计行**。审计按 `(run_id, tool_call_id)` 幂等（`infrastructure/audit_writer.py` `ON CONFLICT DO NOTHING`）；若挂起时写审计，人工批准后真实执行的第二次审计会被 `DO NOTHING` 吞掉，**丢失真实执行审计事实**。故合成结果不走 `record_tool_call`，审计仍只在真实 `tool.completed` 时落。
2. **结果码纳入"合成/未执行"集中白名单**，且把现有分散字面量抽成单一常量入口。当前四处各自维护：`recovery.DENIED_BEFORE_PREPARED_CODES`、`recovery`（失败重算跳过）、`execution_checkpoint._recover_window_limit`、`finalization.render._GATE_FAILURE_CODES`。新码若漏纳，分别导致：恢复抛 `RecoveryConsistencyError`、被计为失败、占用限流窗口、被误当收尾决定性失败。
3. **`recover_call` 一致性**：合成结果"有 completed、无 prepared"，须满足 `handler_entered=False` 或 `status` 归一为 `BLOCKED` 或结果码∈白名单之一，否则 `recover_call` 抛 `RecoveryConsistencyError`。本方案取"结果码∈白名单 + status 非 ERROR"。
4. **不得计失败、不得谎报完成**：`runner._track_failure` 对 `PENDING_REVIEW` 继续早退（不进 no_progress/失败计数）；合成结果的 status 不可落成 `ERROR`（否则 `executor` 的 `TOOL_CALLS_METRIC` 计失败）。
5. **重放不受影响**：批准重放只读 checkpoint 的 `adjudication=review`+`review_outcome=approved`（`adjudication/replay.py`、`policy.py`），**不读结果事件**；补结果不会让系统误判"已执行"而跳过重放。

**渠道/前端**：im-gateway 公开状态对未知值返回 `None`（不误标失败），console 时间线不因错误码转错误色调；如需在 UI 正确显示"待审批"，在 `webchat_streams` 的公开状态映射与 console 事件详情状态白名单补 `COMMAND_REVIEW_PENDING` 条目。

**验收**：转人工挂起能成功写检查点 → 重启恢复仍待人工 → 批准后按冻结参数重放 → **真实执行审计行存在且未被合成结果吞掉**；拒绝/超时落终态；关闭审核/block/unavailable 走原路径零影响。

```mermaid
flowchart TD
    R["review 裁决（pending_reviews 非空）"] --> C["_suspend_command_review 挂起前"]
    C --> E["为每条被拦命令补 canonical TOOL_CALL 结果<br/>COMMAND_REVIEW_PENDING（不写审计）"]
    E --> V{"_ensure_complete_round 校验"}
    V -->|声明:结果 1:1 配对| OK["写 checkpoint 成功，Run 挂起等待"]
    V -->|缺结果| BAD["ValueError（修复前的崩溃点）"]
    OK --> AP{"人工裁决"}
    AP -->|批准| RP["按冻结参数重放 → 真实执行"]
    RP --> AU["写审计（首次真实 tool.completed，未被吞）"]
    AP -->|拒绝/超时| TERM["COMMAND_BLOCKED 终态"]
```

图说明：该图回答"方案甲的挂起→校验→重放→审计"全链。核心：合成结果只为过完整回合校验，**不写审计**；真实审计在批准重放执行时首次落库，避免被幂等 `DO NOTHING` 吞掉。

### 3.2.5 降级链与开关（FEAT-05）

```mermaid
flowchart LR
    A["执行类调用"] --> M{"adjudication_mode"}
    M -->|OFF| EXEC["直接执行 + 未审核标记审计"]
    M -->|OBSERVE| ADJ1["调审核+落审计，不阻断（block/review 仅记录+告警）"]
    M -->|ENFORCE（默认）| BE{"后端可用?"}
    BE -->|可用 allow| EXEC2["执行"]
    BE -->|可用 block| BLK["拦截"]
    BE -->|可用 review| HUMAN["转人工文本确认"]
    BE -->|不可用/超时/异常| U{"on_unavailable"}
    U -->|FAIL_CLOSED（默认）| FC["快速失败 COMMAND_ADJUDICATOR_UNAVAILABLE"]
    U -->|REQUIRE_HUMAN| HUMAN
    U -->|FAIL_OPEN（需显式+强告警）| EXEC3["放行 + 未审核高危审计+指标+告警"]
```

- 默认 `ENFORCE` + `FAIL_CLOSED`；**FAIL_CLOSED 表现为快速失败明确报错**，不静默全转人工（NFR-REL-01）。
- `OBSERVE`/`FAIL_OPEN` 需显式开通，强制打"未审核放行"高危审计+指标+告警（NFR-SEC-02）。
- 开关随 Run 快照冻结，改动只影响新 Run（RULE-08）；变更落审计。

**降级矩阵（`adjudication_mode` × `on_unavailable` 全 9 组合；SC-5）**：

| mode ＼ 后端状态 | 后端可用且裁决=allow/block/review | 后端可用但裁决=review | 后端不可用（超时/异常/`decision=unavailable`） |
|----------------|-----------------------------------|----------------------|----------------------------------------------|
| **OFF** | 不调审核，直接执行 + "未审核"标记审计 | 同左（不调审核） | **无关**（不调审核），直接执行；`on_unavailable` 不生效 |
| **OBSERVE** | 调审核+落审计，**不阻断**：allow 执行；block/review 均放行 + "未审核放行"高危审计+指标+告警 | 放行 + 高危审计；**不出人工确认** | 放行 + 高危审计；`on_unavailable` 在 OBSERVE 下**不区分**，一律"只审不拦" |
| **ENFORCE** | allow 执行 / block 拦截 / review 转人工确认（WebChat 与 MSSW 通道均可，见 §3.4.3）/ 无人值守通道（CI/定时）deny | 转人工确认（§3.4.3） | 按 `on_unavailable`：FAIL_CLOSED 快速失败 / REQUIRE_HUMAN 转人工确认 / FAIL_OPEN 放行+高危审计 |

**写死的语义（消除歧义）**：
- **OBSERVE 下 review 一律放行、不出人工确认**，但必打"未审核放行"高危审计+指标+告警（NFR-SEC-02）。
- **OFF 下 `on_unavailable` 无意义**（压根不调审核），配置仍冻结保存但不生效。
- **FAIL_OPEN 仅在 ENFORCE 下有意义**（ENFORCE+过期后端时放行）；OBSERVE/OFF 本身已是放行，FAIL_OPEN 冗余。
- FAIL_OPEN 与 OBSERVE 放行都必须强告警，不得静默。

### 3.3 数据设计

#### 3.3.1 `control.mcp_server` 新增 `capabilities`（迁移）

| 字段名 | 类型 | 可空 | 默认值 | 说明 |
|--------|------|------|--------|------|
| `capabilities` | JSONB | N | `'[]'::jsonb` | 能力声明数组；每条含 `role`/`tool`/`request_map`/`verdict_paths`（**只映射 decision，可选 reason**）。不借用 `auth_config_json`，保持语义干净 |

- 唯一性：同租户同 `role=COMMAND_ADJUDICATOR` 唯一（应用层校验或部分唯一索引），避免歧义。
- `auth_secret` 等密文不得进入 `capabilities`（只放非密引用），遵循 `harness-secret`。

##### 页面如何配置 capabilities（需新增 Console 前端 + DTO + 接口）

**现状（已核）**：Console 的 MCP 编辑弹窗 `McpFormModal.tsx` 当前字段只有 name/key/endpoint/headers_json/user_scope/enabled/timeout/cacheTtl；后端 `McpServerDetail`/`McpCreateRequest`/`McpUpdateRequest`**均无 capabilities**。所以"在页面配置 capabilities"是**本需求要新建的能力**，不是现成字段。注意：前文所说"前端零改动"**只指 review 待确认**，不含配置页——配置页需要新增。

**新增/改动清单（落在 mcp-management 模块）**：

| 层 | 改动 | 说明 |
|----|------|------|
| DB | `control.mcp_server.capabilities` JSONB（§3.3.1 迁移） | 存储能力声明数组 |
| Backend DTO | `McpServerDetail` 增 `capabilities`；`McpCreate/UpdateRequest` 增可选 `capabilities` | `dto.py` 的 MCP DTO |
| Backend 校验 | 保存时校验：`role` 合法、同租户 `COMMAND_ADJUDICATOR` 唯一、`tool` 必须存在于该 server 的 catalog、`request_map`/`verdict_paths` 为简单字段/一层路径、不含密文 | 落应用层校验（`harness-api` 错误码）|
| Frontend | `McpFormModal` 增"能力声明"区块 | 见下方 UI 形态建议 |
| i18n | 新增能力声明相关词条 | `harness-i18n` |

**UI 形态建议（给 plan 阶段定稿，运维友好优先）**：

- **首选：结构化子表单**（推荐）。在 MCP 编辑弹窗内新增一个"能力声明"折叠区，支持"新增一条能力"：
  - `role`：下拉（当前仅 `COMMAND_ADJUDICATOR`，未来可扩展）；选中后展示其含义提示。
  - `tool`：下拉，选项来自该 server **已发现工具目录**（`tool_catalog_json`），避免手填错名。
  - `request_map`：键值对表格（左=工具入参字段，右=fluxion 内部字段：command/target/command_id 三选一下拉）。
  - `verdict_paths`：只配 `decision` 一条必填（路径，如 `data.decision`，支持一层点路径）；`reason` 可选再配一条。**不提供 requires_human/suggested_action 等附加字段映射**——附加信息归审核工具自己管。
  - 保存前前端做基本校验（role 必填、tool 必选、verdict_paths.decision 必填），后端做权威校验。
- **兜底：JSON 文本框**（与现有 `headers_json` 一致体验）。先以 JSON 文本保存 `capabilities` 数组，后端校验结构；结构化表单可作为后续增强。若工期紧，先上 JSON 框 + 严格后端校验，功能等价且最低成本。

**运维操作路径（无论哪种 UI）**：进 MCP 管理 → 编辑承担审核的那个 server → 填一条 `role=COMMAND_ADJUDICATOR` 的能力声明（tool + 映射 + 路径）→ 保存。之后该租户的审核官即指向它；换审核 MCP 就是改这条声明的归属 server/工具，运行时按 `find_role` 自动认。

#### 3.3.2 `SnapshotMcpServer` 冻结（FEAT-02 + 快照 spec）

- 准入期 `find_role("COMMAND_ADJUDICATOR")` 解析出的 server 的 `endpoint + catalog_revision + catalog_hash + definitions` 随 `SnapshotMcpServer` 冻结。
- 准入校验：冻结时确认该 server catalog 里确有声明的 `tool`，否则准入期即 fail-closed（不拖到运行中）。
- 本期 `SnapshotMcpServer` 已含 `key/endpoint/catalog_revision/catalog_hash/definitions`；**需要新增能力角色映射的冻结**（把被选审核官的 `role→tool→request_map→verdict_paths` 一并冻结，或冻结可从中恢复的最小集）。具体字段在 plan 阶段定。

#### 3.3.3 审核开关配置（FEAT-05）

- 租户级平台设置 + 按 agent 覆盖（同 `budget` 覆盖方式）：
  - `adjudication_mode`: `ENFORCE`(默认) / `OBSERVE` / `OFF`
  - `on_unavailable`: `FAIL_CLOSED`(默认) / `REQUIRE_HUMAN` / `FAIL_OPEN`
- 随 Run 快照冻结；变更落审计（谁/何时/改成什么）。

#### 3.3.4 `runtime.tool_call_audit` 审计（FEAT-08）

**复用现有列**：`tool_call_id`(=command_id)、`prepared_args_hash`、`args_preview_json`(命令原文，脱敏去 NUL)、`status`/`error_code`/`agent_disposition`/`retry_disposition`。

**新增 3 列（一次迁移，均 nullable，存量行留空）**：

| 新列 | 类型 | 含义 |
|------|------|------|
| `adjudication_decision` | varchar | `allow`/`block`/`review`/`unavailable` |
| `adjudicator_ref` | varchar | `<后端类型>:<标识>@<版本>`，如 `mcp:<key>@<rev>` |
| `final_command_hash` | varchar | 最终执行命令文本 hash（D5 证据）|

**进 `diagnostic_json`**：`adjudication{decision,reason,latency_ms,mode,on_unavailable,adjudicator}` + `human_review{outcome,reviewer_id,waited_ms,deny_reason}`。**不承接审核工具的附加信息**（分数/命中规则/findings/trace 等由审核工具自己在自己侧记录）。

**`runtime.egress_audit` 复用**：审核 MCP 调用记 `target_type=MCP`、`target=<server_key>`、`operation=审核工具`、`policy_decision`、`status_code`、`latency_ms`、`error_code`、`business_trace_id=command_id`。

#### 索引设计

| 索引名 | 类型 | 字段 | 使用场景 |
|--------|------|------|---------|
| （沿用现有） | btree | `tool_call_audit(run_id, create_time)` | 已有 |
| ix_tool_call_audit_tenant_adjudication（按需） | btree | `tenant_id, adjudication_decision` | 按决策筛选/统计"执行类经审核比例" |

#### 容量预估

| 维度 | 预估值 |
|------|--------|
| 初始数据量 | 与现有 tool_call_audit 同量级（每次执行类调用 +1 行）|
| 3年预估 | 不单独估，随工具调用量线性增长 |

### 3.4 接口设计

> 形态 C：函数 / 库接口（内部后端 API）。无新增对外 HTTP API；前端复用 ask_user 文本问答。

#### 3.4.1 AdjudicationBackend 与契约（FEAT-02）

| 函数签名 | 入参 | 返回 | 错误处理 |
|---------|------|------|---------|
| `AdjudicationBackend.adjudicate(req) -> AdjudicationVerdict` | `AdjudicationRequest` | `AdjudicationVerdict` | 后端应尽量返回合法裁决；抛错/超时由 policy 按 `on_unavailable` 兜底 |
| `build_backend(settings, snapshot) -> AdjudicationBackend` | 配置 + 快照 | 具体后端实例 | 无配置/无 role → 返回 None，由 policy fail-closed |
| `McpAdjudicationBackend.adjudicate(req)` | `AdjudicationRequest` | 经 map/paths 翻译的 `AdjudicationVerdict` | MCP 异常 → `unavailable=True` 裁决，不抛到 handler 层 |

#### 3.4.2 判定映射函数

| 函数签名 | 入参 | 返回 | 错误处理 |
|---------|------|------|---------|
| `map_verdict(v, mode, on_unavailable) -> ToolPolicyDecision \| ReviewSignal` | 裁决 + 模式 | allow/block 的 `ToolPolicyDecision`，或 review 的 `ReviewSignal` | 不可用按策略；FAIL_OPEN 打高危审计后放行 |

#### 3.4.3 review 人工确认通道（FEAT-04）

> **呈现形态变更（2026-12-08）**：`ask_user` 已改为普通文本问题（提交 `b02e7dff`：一条 `ASSISTANT_MESSAGE` / `message.completed`，不再下发 `confirmation` 卡、不再用 `INTERRUPT_REQUIRED` 承载问答）。原设计中的"复用 `ConfirmationCard.tsx` + `WebchatConfirmation` 结构化确认卡"形态**已废弃**——前端 `ConfirmationCard` 组件已移除。review 待确认与普通问答同构：**一条文本题干 + 用户文本回复**。

- **拍板（已定）**：沿用 `interrupt_type="COMMAND_REVIEW"` 区分审核待确认与普通问答；用户输入经 `normalize_decision` 显式收敛为 approve/reject（输入命中 `approve/批准/同意` 视为批准，其余一律视为拒绝，fail-closed）。
- 复用 `SuspensionRequest(kind=HUMAN_INPUT, reason="COMMAND_REVIEW")` + `RunInterrupt(interrupt_type="COMMAND_REVIEW")`；用户看到的是**一条待确认文本提示**（不再弹结构化卡片）。
- **提示内容（收敛到最小契约口径，见 §3.2.3）**：命令原文（与 `args_preview_json` 同源）+ **`reason`（审核能力提供的一句话原因）**。**不展示 score/命中规则/风险类别/findings/trace 等附加信息**——那些归审核工具自己（如 cmdinspect `/audit` 页），fluxion 只承载命令原文 + `reason`。
- 用户以文本回复"批准/拒绝/同意"等决策，不再点选按钮、不再走 `allow_custom` 自由文本补理由。
- 一条命令一次确认，逐条审（D3「一条命令一次确认」）。
- **批量并发多 EXTERNAL 调用的确认体验（P-2）**：一个回合可能并发多条执行类调用被判 review。**本期定为串行逐条呈现**——回合末把所有 `PENDING_REVIEW` 调用按调用序排队，**一次只呈现一条**，用户决策后呈现下一条；全部决策完（批准的重放、拒绝的产出 `COMMAND_BLOCKED`）再进入下一回合。这样"一条命令一次确认 + 逐条审"语义清晰、无歧义。**不做聚合**（聚合会模糊"审跑一致"的逐条身份）。决策粒度仍逐条；本期最小实现为串行逐条。
- 恢复：`resolve_generic_interrupts` 对 `COMMAND_REVIEW` 标记 RESOLVED 并记 input（参考 `memory_confirmation_resume.py` 的框架主动发起确认 + resume 范例，见 `run_resume.py`）；`COMMAND_REVIEW` 分支用 `normalize_decision(text)` 收敛 approve/reject，非法 input 视为拒绝；已过期（`expires_at <= now`）直接判拒绝。

##### 通道适配（SC-1，MSSW 通道**本期纳入**，已按代码事实确认）

review 待确认**不再依赖 `WebchatConfirmation` 卡片载体**。**代码事实**：im-gateway 的 `ChatSurface` 明确"**WEBCHAT 与 MSSWWEB 共享同一套 router / service / core，差异只有 `channel` 名与鉴权头**"（`webchat_core.py`）。故 MSSW 通道与 WebChat 走**同一套 SSE 事件流**，待确认文本提示在 MSSW 通道**天然可用**，无需另做"IM 消息 + 回复批准"等价形态——因为呈现本身就是文本消息、回复本身就是文本。

| 发起通道 | review 待确认能否呈现 | 本期处置 |
|---------|----------------------|---------|
| Console WebChat（文本消息） | 能（一条助手文本消息，用户文本回复） | 正常呈现、回复批准后重放 |
| **所有外部 IM surface（`MSSWWEB`/`WECOM` 等，按 `parse_external_platform_surfaces` 配置挂载）** | **能（同构复用同一套 router/SSE，仅 channel/鉴权头不同）** | **与 WebChat 同等：正常呈现、回复批准后重放（本期以 MSSW 为验证通道）** |
| CI / 定时批量（无人值守） | 无人可答 | 同 SC-2：遇 review 一律 deny，不挂起 |

> **落地约束**：`COMMAND_REVIEW` 只需产出标准文本提示事件，**通道侧无需特判**——所有外部 IM surface 由共享 stream 自动传递，"按 surface 通用"而非硬编码某个通道。测试需覆盖 **WebChat + 至少一个外部 IM surface（本期用 MSSWWEB）** 的 review 呈现/回复批准重放。

```
处理逻辑：执行类调用 → 审核
  allow → 执行
  block → 回错误
  decision=review → 派发 ReviewSignal
      → 回合末挂起 → COMMAND_REVIEW 待确认文本提示（命令原文 + reason）
      → 用户文本回复"批准"：登记已批准冻结调用 → 恢复重放（同 tool_call_id+参数）→ 执行
      → 用户文本回复"拒绝/其它"：COMMAND_BLOCKED 回模型 + 记 deny_reason
      → 超时：视同 deny + 计入 Run deadline
```

##### 前端影响核结论（已核对，前端零改动）

**结论**：review 待确认**不需要改前端**。2026-12-08 复核：`ask_user` 已改为普通文本问题（`b02e7dff`），`ConfirmationCard.tsx` 组件已从仓库移除；review 待确认与普通问答走同一条文本消息链路，前端无需任何专门渲染。核对依据：

- 普通问答已以 `ASSISTANT_MESSAGE` / `message.completed` 形式落 canonical 消息，chat 历史与 SSE 读同一份事实，客户端无需解析卡片或调用 Run 专有 resume 接口（见 `human_question.py` `suspend`）。
- 前端 `apps/console-platform/frontend/src` 中已无 `ConfirmationCard` 组件、无 `confirmation` 载荷渲染逻辑（grep 为零）；`INTERRUPT_REQUIRED` 仅在 run-observability 时间线作为事件类型展示，不承载交互。

**约束（落到后端实现）**：review 待确认以文本题干（命令原文 + `reason`）呈现，用户文本回复由 `normalize_decision` 收敛 approve/reject。**只要后端把待确认表达为一条可读文本提示，前端即为"零代码改动"。**

> 备注：如果产品要求"命令审核提示"与普通问答在视觉上区分（如加"高危命令"样式/图标），才需要前端改动；本期按 PRD「复用现有文本问答」不要求区分，故不纳入范围。

### 3.5 质量实现方案

#### 3.5.1 唯一卡点覆盖（FEAT-01）

- policy 改异步（pipeline 的 `_blocked` 处对 `self._policy(call)` 加 `await`），`AdjudicationPolicy` 作为**外层包装**叠加在现有 `_frozen_tool_policy`（`executor.py` 传给 pipeline 的真实 policy 函数）之上：先跑原有静态校验，再仅对 `EXTERNAL`+非只读调用追加审核，其余放行。
- **统一收口在 `ToolExecutionPipeline.prepare_execution`**：执行类**不是多个独立工具**——内置执行只有**一个** `EXECUTE_TOOL`（`name="execute"`，`skill_tools.py` 的 `_execute_definition` 声明为单个 `ToolDefinition`、`effect=ToolEffect.EXTERNAL`），按 `target` 分 `workspace`/`draft`/`skill` 三支（`execute()` 内部分派，**无 `run_skill_script` 之类独立方法**）；另一类是 MCP 下发（`mcp::`，`mcp_runtime_adapter.py`）。**它们都经 pipeline 收口**，审核叠加在 pipeline 的 policy，故**无需逐点改 skill_tools**（一个 `execute` 工具天然整体被覆盖）；只需修正 `mcp_runtime_adapter.py` 硬编码的 `policy_decision="ALLOW"`（MCP tool-result 归一化处），使其回归 pipeline 统一判定。

#### 3.5.2 无人值守拒高危（FEAT-06，已按 SC-2 澄清机制）

> **SC-2 澄清（重要）**：命令通常由模型**运行时**生成，建任务时任务定义里没有"具体命令"，故"建任务时按命令内容判 review 并拒绝"在机制上做不到。FEAT-06 的真实含义分两种情况，落地如下：

- **情况 A：任务定义里显式声明了执行类命令（可静态判）** → 建任务时即预扫描，命中 `decision=review`（或静态启发式判高危）→ **拒绝创建**，拒绝原因可追溯。
- **情况 B：命令由模型运行时动态生成（最常见）** → 建任务时不预判；**运行时遇 `decision=review` 一律 deny（不挂起等待人工）**，该步终止并回明确原因、拒绝原因落审计。**绝不"挂起等人半夜处理"**（D4）。这等价于"无人值守任务禁用 review 通道，review=拒绝"。

因此 FEAT-06 验收改写为：**无人值守（定时/批量）任务中，凡落到 review 的命令均被拒绝执行且原因可追溯**（静态可判在建任务时拒，动态可判在运行时拒）。

#### 3.5.3 审跑一致（FEAT-07）

- 审核入参 `command_text` = `PreparedToolCall.arguments` 经 `execute` 组装后的**最终执行命令串**（变量展开/shell 包装后），与 handler 实际下发**同一份冻结值**。
- `final_command_hash = sha256(送审文本)`；写审计前断言 `final_command_hash == sha256(下发文本)`，不等 = 实现缺陷 → fail-closed + 告警，绝不执行（8.11d）。

#### 3.5.4 执行已有脚本启发式兜底（FEAT-09）

- 在 policy 层对命令形态做保守启发式：
  - **默认 review**：`bash/sh/zsh/python/perl/ruby <路径>`、`./x`、`source <路径>`、`sudo <脚本>`、`<路径>` 直接执行。
  - **直接 block**：`curl ... | sh`、`wget ... | bash`、`eval $(...)`、`base64 -d | sh` 等"内容不可见/可变形"链。
- 启发式是审核能力之外的兜底；是否要求"内容可见（cat 内容审 或 内联下发）"由审核能力提供方语义决定，fluxion 侧只兜底不 allow。

#### 3.5.5 性能与可靠性

| 指标ID | 热点路径 | 目标 | 实现 |
|--------|---------|------|------|
| NFR-PERF-01 | 审核 MCP 调用 | 沿用平台工具调用超时/重试 | 复用现有重试/超时参数，不另立一套（D7） |

**风险 / 失效应对**

| 风险ID | 失效模式 | 影响 | 应对 | 验证场景 |
|--------|---------|------|------|---------|
| RISK-01 | 审核后端不可用/超时 | automation 停摆 或 误放行 | `on_unavailable` 分档，默认快速失败 | E-01 |
| RISK-02 | 审跑不一致 | 审 A 跑 B | hash 断言 fail-closed | E-04 |
| RISK-03 | 开关被误设 OFF/FAIL_OPEN | 审核形同虚设 | 变更审计+强告警 | S-05/E-05 |
| RISK-04 | 执行脚本盲区 | 绕过审核 | 启发式默认 review/block | E-02 |
| RISK-05 | review 挂起卡死 | 任务挂起不推进 | 超时 deny + 计入 deadline | E-03 |

#### 安全性设计

| 指标ID | 验收标准 | 实现 |
|--------|---------|------|
| NFR-SEC-01 | 凭证不进 auth_config/审计/Snapshot/API 响应 | `capabilities` 只放非密引用；审计只记 `adjudicator_ref`（不含 secret）；遵循 `harness-secret` |
| NFR-SEC-02 | 默认最严；宽松档显式+告警 | `ENFORCE`+`FAIL_CLOSED` 默认；`OBSERVE`/`FAIL_OPEN` 打高危审计+告警 |

---

## 4. 部署与运维

### 4.1 部署架构

| 环境 | 配置 | 用途 |
|------|------|------|
| dev/test | 标准 | 接入审核 MCP，验证 allow/block/review/降级 |
| prod | 跟随现行 agent-runtime | 默认 ENFORCE+FAIL_CLOSED |

### 4.2 发布与回滚

- 迁移先行：`control.mcp_server` 加 `capabilities`；`runtime.tool_call_audit` 加 3 列（均 nullable，兼容存量）。
- 灰度：先 `adjudication_mode=OBSERVE` 观察审核准确性，再切 `ENFORCE`。
- 运行期回滚：切回 `OFF` 或 `OBSERVE`（显式、可审计），无需回退代码。
- **代码级回滚兜底（P2-5，不依赖新开关可用）**：`adjudication_mode` 默认值经配置下发，另设一个**部署级总开关**（如环境变量 `ADJUDICATION_ENABLED=false`），使 `AdjudicationPolicy` 直接 no-op（等价 OFF 但不依赖用户改开关）。这样若新功能本身出问题，运维可整体关闭，避免"回滚依赖新功能可用"的循环。最终兜底仍是部署上一版镜像（不依赖任何新开关）。

### 4.3 监控告警

| 指标 | 阈值 | 级别 | 处理 |
|------|------|------|------|
| `COMMAND_ADJUDICATOR_UNAVAILABLE` 次数 | >0 突增 | P1 | 检查审核 MCP |
| 未审核放行（OBSERVE/FAIL_OPEN）审计计数 | 出现即告警 | P1 | 立即核查开关 |
| review 超时 deny 计数 | 趋势上升 | P2 | 人力/超时阈值评估 |

### 4.4 数据迁移

| 阶段 | 操作 | 验证 |
|------|------|------|
| 1 | `control.mcp_server` 加 `capabilities` JSONB 默认 `'[]'` | 查 Schema |
| 2 | `runtime.tool_call_audit` 加 3 列（nullable） | 查 Schema，存量行留空 |
| 3 | （按需）`tenant_id, adjudication_decision` 索引 | EXPLAIN |

---

## 5. 风险与依赖

### 5.1 项目依赖

| 依赖模块/团队 | 依赖内容 | 状态 | 风险等级 |
|-------------|---------|------|---------|
| 外部审核能力（MCP） | adjudicate 工具 + allow/block/review 判定 | 待定 | 中 |
| ask_user 文本问答/中断恢复 | 普通文本问答 + 恢复 | 已具备 | 低 |
| Run 快照冻结 | 审核后端与 catalog 冻结 | 已具备 | 低 |

### 5.2 风险识别

| 风险ID | 类型 | 描述 | 概率 | 影响 | 应对 | 验证场景 |
|--------|------|------|------|------|------|---------|
| RISK-01 | 可用性 | 后端不可用致停摆/误放行 | 中 | 高 | on_unavailable 分档 | E-01 |
| RISK-02 | 一致性 | 审跑不一致 | 中 | 高 | hash 断言 | E-04 |
| RISK-03 | 安全 | 开关被绕过 | 低 | 高 | 变更审计+告警 | S-05/E-05 |
| RISK-04 | 安全 | 脚本盲区 | 中 | 中 | 启发式兜底 | E-02 |
| RISK-05 | 流程 | review 挂起卡死 | 中 | 中 | 超时 deny | E-03 |

---

## 6. 需求追溯矩阵

| 用户故事 | 功能ID | 接口/落点 | 场景ID | 测试层级 | 执行方式 | 负责 TASK |
|---------|--------|----------|--------|---------|---------|----------|
| US-01 | FEAT-01/03/09 | §3.2.1/3.2.3/3.5.4 | S-01, S-03, E-02 | integration | auto+manual | 待拆 |
| US-02 | FEAT-02 | §3.2.2/3.4.1 | S-01 | integration | auto | 待拆 |
| US-03 | FEAT-04 | §3.2.4/3.4.3（WebChat+MSSW） | S-02, S-02b, E-03 | integration | auto+manual | 待拆 |
| US-04 | FEAT-05 | §3.2.5 | S-05, E-01 | integration | auto | 待拆 |
| US-05 | FEAT-06 | §3.5.2 | S-04 | integration | auto | 待拆 |
| US-06 | FEAT-07/08 | §3.3.4/3.5.3 | E-04 | integration | auto | 待拆 |

---

## Spec Compliance Matrix

| Spec/Rule | 设计影响 | 设计落点 | 验收场景 | 状态 |
|-----------|---------|---------|---------|------|
| `mcp/harness-mcp#RULE-mcp-001` | 审核 MCP 走统一 Registry；catalog 随 Snapshot 冻结 | §3.3.2 | S-01 | applied |
| `mcp/harness-mcp#RULE-002` | 审计在解码校验后记录；effect 取冻结 catalog | §3.3.4 | E-04 | applied |
| `snapshot/harness-snapshot` | 开关与后端随快照冻结，只影响新 Run | §3.3.2/3.3.3 | S-05 | applied |
| `secret/harness-secret` | 密钥不进 auth_config/审计/Snapshot/API 响应 | §3.3.1/3.3.3 | E-05 | applied |
| `persistence/harness-data` | 表设计/迁移/索引规范 | §3.3、§4.4 | — | applied |
| `rel/harness-rel` | 开关/绑定变更审计 | §3.2.5 | S-05 | applied |

---

## 附录：术语表

> 通用术语（AdjudicationBackend、COMMAND_ADJUDICATOR、审跑一致、fail-closed）定义见 **PRD 附录术语表**，此处不重复，仅列本设计新增：

| 术语 | 定义 |
|------|------|
| PENDING_REVIEW | 待人工裁决的工具终态（本回合不执行） |
| ReviewSignal | policy 抛出的 review 中断信号，驱动回合末挂起 |

---

*文档结束*

---

## 阶段 2 增补（2026-12-11）

- **任务通道 MCP 审核官接线（通道后端一致性）**：`worker/agentic/{mcp,run,tools}.py` 在 `backend=mcp` 时，从**任务冻结快照的 MCP catalog** 按 `COMMAND_ADJUDICATOR` 角色定位审核官（`find_role`），把 `SnapshotMcpServer` 转成最小服务视图（鸭子类型等价 `McpServerDefinition`），凭据经 `_mcp_servers(include=...)` 一并解析进 `McpToolBox` 池，`McpAdjudicationAdapter.execute_tool_result` 走 `tools/call`；`_build_task_adjudication` 新增 `mcp_adjudicator` 入参并优先使用，`build_registry` 透传。聊天（Run）与任务（worker）通道对 `mcp`/`so`/`builtin` 语义一致。
- **阶段 3 增补（2026-12-11，TASK-012/013）**：原“已知边界”两项已实现——(1) `SKILL`/`BATCH` 在 `_run_skill` 启动前对 `frozen_argv(task)` 送审（`skill_command_adjudication.py`，`mcp`/`so`/`builtin` 齐备，MCP 审核官按 `COMMAND_ADJUDICATOR` 解析并免模型取钥）；(2) 任务裁决写 `runtime.tool_call_audit`（`task_id` 非空、`run_id` 空），`build_report` 渲染裁决列，任务详情导出可见。边界仍在 argv 级（脚本内部运行期生成的命令需沙箱级拦截，另议）；详见 `mss-command-inspector-integration.gaps.md` §五。
