---
{"description":"高危 skill 定向审核（命令审核范围收敛）后端设计","design_template":"lite","requirement":"high-risk-skill-scoped-adjudication"}
---
# 高危 skill 定向审核（命令审核范围收敛）后端设计

> 需求来源：`high-risk-skill-scoped-adjudication.prd.md`（PRD-2026-12-14-01）。本文只写 How；What 以 PRD 为准。
> 验收场景唯一源：`high-risk-skill-scoped-adjudication.scenarios.md`（S-/E-/B-）。
> 前端部分见 `high-risk-skill-scoped-adjudication.frontend.design.md`（FEAT-08 的 Console 交互）。
> 文档版本：v1.0（设计评审中）｜创建日期：2026-12-14

**评审边界**
- 需求基线：PRD 第 2–8 章已锁定（A1–A7 / B8–B14 / C15–C17 已拍板、Q1–Q4 已决）。
- 设计基线：本文第 3 章（技术设计）评审通过后锁定。

---

## 2. 需求分析

### 2.1 需求概述

| 项目 | 内容 |
|------|------|
| **模块名称** | 命令审核（command adjudication）范围收敛 |
| **需求类型** | 功能优化 / 安全策略重构 |
| **业务背景** | 现有命令审核对"`effect==EXTERNAL` 且非只读"的命令**全局触发**，不区分 skill 与通道，审核成本高、误扰多，无法表达"只有高危 skill 必须审"。 |
| **核心目标** | 给 skill 打 `risk_level(high/normal)`；高危必审、明确普通可免审；用「全局 MODE + 4 域档位」按通道精确控制姿态，**收窄范围但不引入漏审**。 |

### 2.2 功能清单（承接 PRD 第 4 章）

| 功能ID | 名称 | 本文落点 | 优先级 |
|--------|------|---------|--------|
| FEAT-01 | skill 风险标记（正式列 / 存量刷新 normal / 导入编辑可选 / 旧快照 fail-safe high / 快照传播） | §3.3 数据设计、§3.4.1、§3.5.1 | P0 |
| FEAT-02 | 全局 MODE + 4 域档位（缺省继承全局；`HIGH_RISK_ONLY` 仅 skill 域，配错启动失败） | §3.2、§3.4.2 | P0 |
| FEAT-03 | 风险态收敛 `settle(mode,outcome,risk)`；`HIGH_RISK_ONLY` 过滤；四级优先级（总闸/强制审/域姿态/兜底）；无审核官按 risk 处置 | §3.4.3、§3.5.2 | P0 |
| FEAT-04 | 按通道处置：chat 转人工 / task 异步定时直接拒 / IM 询问-确认（无交互端点直接拒） | §3.5.2 | P0 |
| FEAT-05 | 快照冻结 + Run `effective_risk`（只升不降、前向、可持久化） | §3.3、§3.5.3 | P0 |
| FEAT-06 | 高危强制沙箱（禁 `dev-unsafe`） | §3.5.4 | P0 |
| FEAT-07 | 可观测：`adjudication_decisions_total` + 高危未审告警（替代旧指标，不双写） | §3.6.3 | P1 |
| FEAT-08 | 存量打标 + Console（前端为主，后端提供改标 + 审计） | §3.4.5、前端设计 | P1 |
| FEAT-09 | `scan_task_payload` 与运行期同判据按高危收敛 | §3.5.5 | P1 |
| FEAT-10 | 影子期 heuristics：OBSERVE 下运行只记录 | §3.5.2 | P1 |

### 2.3 范围与边界

| 类别 | 内容 |
|------|------|
| **范围（In）** | argv / 工具参数层审核；全局与 4 域档位；`HIGH_RISK_ONLY`；风险态 `settle`；Run `effective_risk`（前向 + 粘性）；高危强制沙箱；chat 裸命令档位；预扫同判据；指标/审计/告警；存量打标；快照冻结。 |
| **非范围（Out）** | 二期 egress 出口按目标维度审（本期只保留 `MODE_EGRESS` 配置位与校验，不接 egress 工具）；body 级审；`deliver_artifact`；多租户 `PlatformSettings`（本期 env 经单一 resolver）；Windows 命令语义（交审核后端）。 |
| **前置假设** | 部署已配审核官（mcp/so/builtin 之一）；生产有 bwrap；task 域关闭用 `MODE_TASK=OFF` 表达（删除 `TASKS_ENABLED`，见 D-9）。 |
| **有意妥协 / 技术债** | ① 本期配置走 env（重启生效），多租户运行期设置后置；② **删除 `enabled`**，统一用 `MODE`（审核未上线，无兼容负担，见 D-1）；③ egress 档位只落配置，无本期触发点。 |

### 2.4 验收条件

#### 2.4.1 业务规则与约束

| ID | 类型 | 描述 | 验证场景 |
|----|------|------|---------|
| RULE-D1 | 规则 | 审核优先级：① 全局 `MODE=OFF` 总闸，全放行（含高危）+告警；② 否则 Run `effective_risk=high` **强制送审**（域 `OFF` 跳过不了，A1）；③ 否则域档位显式优先、未配继承全局 `MODE`；域 `OBSERVE` 仍只记录不拦。 | S-04、S-10、S-14、B-07 |
| RULE-D2 | 规则 | `HIGH_RISK_ONLY` 仅允许配在 `MODE_SKILL`，配到其它域 → 启动 `ConfigError`。 | E-04 |
| RULE-D3 | 规则 | `HIGH_RISK_ONLY` 下：`risk!=high` 不送审直接放行（`skip_reason=not_high_risk_skill`）；`risk=high` 走 ENFORCE 姿态；**skill 风险缺失按 `high`**（fail-safe）。 | S-02、S-03 |
| RULE-D4 | 规则 | `OBSERVE` 是"观察不是关"：域内触发的命令送审但只记录不拦（含高危），heuristics 只记录。 | S-09、S-10 |
| RULE-D5 | 规则 | Run `effective_risk` = 已调 skill 最高 risk，只升不降；first skill 调用起**前向**，其后 agent 推导命令归 skill 域。 | S-07、B-01 |
| RULE-D6 | 规则 | 无审核官：`normal` 放行（未配置=不审）；`high` 走 `on_unavailable`（缺省 `FAIL_CLOSED`→拒；`FAIL_OPEN`→放行+告警；`REQUIRE_HUMAN`→chat 转人工/task 拒）。 | E-01、E-02、E-03 |
| RULE-D7 | 规则 | 高危 skill 禁 `dev-unsafe`/`disabled`，要求 bwrap；无 bwrap 则高危直接失败，不回落宿主。 | S-11 |
| RULE-D8 | 约束 | 旧快照/旧 worker：快照 `adjudication` 段缺域档位→继承全局；未知档位值→`ENFORCE`；skill 缺 `risk_level`→`high`。 | E-05、B-02 |
| RULE-D9 | 约束 | 宽松档（OBSERVE/OFF/FAIL_OPEN）生效须落审计并打告警指标；配置变更记录操作者/时间/前后值（env 场景=启动快照）。 | S-10、§3.6.3 |

#### 2.4.2 非功能指标

| 指标ID | 类型 | 要求 | 落地 |
|--------|------|------|------|
| NFR-SEC-01 | 安全 | 高危漏审=0；宽松档变更可审计 + 告警 | §3.6.1、§3.6.3 |
| NFR-COMPAT-01 | 兼容 | 旧快照/旧 worker 混跑安全降级 | §3.4.2、E-05 |
| NFR-PERF-01 | 性能 | 普通 skill 免审不调后端，仅一次 O(1) 判定 + 轻量计数器 | §3.5.2、§3.6.2 |

#### 2.4.3 验证环境假设

| 维度 | 假设 | 验证方式 / 参数 | 不满足时 |
|------|------|----------------|---------|
| 容量 | 单 Run 内 skill 调用次数 ≤ `max_tool_calls`（上限由 `run.py` 预算控制） | 单测覆盖累计逻辑 | 记录缺失项与 owner |
| 硬件 | dev docker（10.67.251.56）可运行 runtime + worker + console | `devops/build_all.sh` 构建镜像 | 记录缺失项与 owner |
| 依赖 | 审核后端（mcp/so/builtin）可配；生产/预发有 bwrap；dev 允许 `dev-unsafe` | 人工核对部署参数 | 记录缺失项与 owner |
| 测试预算 | 单测覆盖 settle/域判定/effective_risk/沙箱门禁；集成覆盖快照冻结与审计落库；E2E 留 CI | 人工核对任务文档 | 记录未覆盖风险与 owner |

---

## 3. 技术设计

### 3.1 技术选型与关键决策

#### 关键决策记录

| 决策点 | 选择 | 被否决项 | 理由 | 可逆性 |
|--------|------|---------|------|--------|
| **D-1** `enabled` 字段去留 | **删除 `enabled`，统一用 `MODE`**（审核未上线，无存量兼容负担） | 保留映射（假设有老部署） | 审核尚未部署上线，无老部署/旧仪表盘/旧 worker；项目原则"最优设计优先、不做兼容 shim"；`enabled` 与 `mode=OFF` 双重表达易混淆。删改波及 `from_env/parse/settle/__call__/evaluate_text/_build_task_adjudication` 与快照序列化，均为内部重构 | 中（一次性重构） |
| **D-2** `HIGH_RISK_ONLY` 建模 | 独立 `DomainMode` 枚举（`ENFORCE/OBSERVE/OFF/HIGH_RISK_ONLY`），全局 `MODE` 仍为 `AdjudicationMode`（不含 `HIGH_RISK_ONLY`） | 把 `HIGH_RISK_ONLY` 塞进全局 `AdjudicationMode` | 防"全局只审高危"造成的语义混淆（egress/chat 无 risk 概念）；校验只在 skill 域合法 | 易 |
| **D-3** `HIGH_RISK_ONLY` 语义 | = "ENFORCE 姿态 + risk 过滤"：normal 不送审直接放行，high 走完整 ENFORCE 矩阵 | 把它做成独立第四种姿态（自带 block 规则） | 复用 `settle` 既有 ENFORCE 分支，减少分支爆炸；与"域优先全局兜底"一致 | 易 |
| **D-4** 域判定 | 新增 `RiskDomainResolver`：skill 执行→skill；Run 已调用过 skill（前向）→skill；否则 chat/task；命令提取失败→`intent_unknown` | 按工具名硬编码白名单 | 前向作用域（A6）必须依赖 Run 状态而非工具名；resolver 单一入口可测 | 易 |
| **D-5** 指标标签命名 | 统一 `adjudication_decisions_total{risk_level, decision, skip_reason}` | gaps 的 `{risk, action, skip_reason}` / `{risk_level, decision, skip_reason}` 混用 | 与 `tool_call_audit.adjudication_decision` 的命名习惯对齐；`risk_level` 与 skill 列同名。**这是对 gaps 命名不一致的拍板** | 易（旧指标直接替换，不双写） |
| **D-6** `effective_risk` 落点 | `runtime.run_record` 新增 `effective_risk` 列，每次 skill 调用**按 high 优先取最大值**抬升 | 塞进 `runtime_snapshot` JSON 键 | 快照冻结只读，不能运行中递增；列 + 条件 UPDATE（high 优先）天然幂等、可崩溃恢复 | 易 |
| **D-7** 高危强制沙箱 | 高危 skill 在 `dev-unsafe`/`disabled` 下直接失败；非 Linux/无 bwrap 也失败 | "尽力 bwrap，失败回落宿主" | C17/R4：回落宿主等于高危在裸环境执行，安全不可接受 | 易 |
| **D-8** 预扫判据 | `scan_task_payload` 接收 settings + skill `risk_level`，对 high 复用 `heuristics.classify` 下限（同步、不调后端） | 预扫同步调用审核后端 | 建任务路径同步调后端会拖慢/引入外部依赖；预扫只做"明确 block/review 下限"，最终以运行期为准 | 易 |
| **D-9** 删除 `TASKS_ENABLED` | 删除 `MUAD_ADJUDICATION_TASKS_ENABLED`，task 域关闭统一用 `MODE_TASK=OFF` | 保留 kill-switch（独立总闸） | 与 D-1 同一逻辑：避免 `enabled` 式双重表达；审核未上线无兼容负担。代价：语义从"即时生效"变为"随快照冻结"（未上线无影响） | 中 |

#### 技术栈（沿用现状）

| 类别 | 选型 | 说明 |
|------|------|------|
| 语言 | Python 3.12 | `packages/agent-core`、`apps/agent-runtime`、`apps/agent-worker`、`apps/console-platform/backend` |
| 框架 | FastAPI / SQLAlchemy / Alembic | 控制台 API、ORM、迁移 |
| 数据库 | PostgreSQL | `control` 与 `runtime` schema 同一迁移日志 |
| 指标 | Prometheus counter（`record_counter`） | 现有 recorder 注入机制 |

### 3.2 架构设计

#### 组件与职责

```mermaid
graph TB
    subgraph CORE["packages/agent-core (纯逻辑)"]
        RES["AdjudicationConfigResolver<br/>env/快照 → AdjudicationSettings"]
        SET["AdjudicationSettings<br/>+ effective_mode(domain)"]
        SED["settle(mode, outcome, risk)"]
        RDR["RiskDomainResolver<br/>tool+ctx → (domain, risk, intent_unknown)"]
        POL["AdjudicationPolicy<br/>触发/送审/应用"]
        MET["adjudication metrics"]
    end
    subgraph WORKER["apps/agent-worker (异步/定时)"]
        WEX["SkillTaskExecutor._run_skill"]
        WADJ["SkillCommandAdjudicator"]
        WSCAN["scan_task_payload"]
        WBUILD["_build_task_adjudication"]
    end
    subgraph RUNTIME["apps/agent-runtime (chat Run)"]
        REX["executor._adjudication_policy"]
        RRUN["Run effective_risk 抬升"]
        RDB[("run_record<br/>effective_risk")]
    end
    subgraph CONSOLE["apps/console-platform/backend"]
        CAPI["skill CRUD + 改标审计"]
        CDB[("control.skill<br/>risk_level")]
        AUD[("runtime.tool_call_audit<br/>+risk_level")]
    end
    RES --> SET
    SET --> POL
    RDR --> POL
    SED --> POL
    POL --> MET
    WADJ --> RES
    WADJ --> POL
    WEX --> WADJ
    WBUILD --> POL
    WSCAN --> RDR
    REX --> RES
    REX --> RDR
    REX --> RRUN
    RRUN --> RDB
    POL --> AUD
    CAPI --> CDB
```

职责分层：**纯逻辑（agent-core）**只做"读配置、定域、裁决、结算"，不碰 DB；**worker/runtime** 负责装配 backend、抬升 Run 风险、落审计；**console** 负责 skill 打标与改标审计。

#### 请求到裁决的分层

```mermaid
graph LR
    A["工具/命令调用"] --> B["RiskDomainResolver 定域+定risk"]
    B --> C["AdjudicationSettings.effective_mode(domain)"]
    C --> D["AdjudicationPolicy 触发判断"]
    D --> E["审核后端 adjudicate"]
    E --> F["settle(mode,outcome,risk)"]
    F --> G["执行 / 阻断 / 转人工 / 记录"]
```

### 3.3 数据设计

#### 新增/修改列

**`control.skill`（Console 控制面）**

| 字段 | 类型 | 可空 | 默认 | 索引 | 说明 |
|------|------|------|------|------|------|
| `risk_level` | `String(16)` | N | `'normal'` | 无 | 二值 `high`/`normal`；存量统一刷新 `normal`（Q2）；写入只允许这两个值（应用层校验） |

落点：`apps/console-platform/backend/src/muad_console_platform/infrastructure/models/control.py`（`Skill` 类，仿 `user_scope`/`source` 的 `String(16)+server_default` 写法）。

**`runtime.run_record`（Run 级风险）**

| 字段 | 类型 | 可空 | 默认 | 索引 | 说明 |
|------|------|------|------|------|------|
| `effective_risk` | `String(16)` | Y | `NULL` | 无 | 本 Run 已调 skill 的最高 risk；`NULL`=尚未调用任何 skill（前向窗口未开）；只升不降 |

落点：`apps/agent-runtime/src/muad_agent_runtime/infrastructure/models/runtime.py`（`RunRecord`，与 `unattended` 同迁移批次）。

**`runtime.tool_call_audit`（审计风险维度）**

| 字段 | 类型 | 可空 | 默认 | 索引 | 说明 |
|------|------|------|------|------|------|
| `risk_level` | `String(16)` | Y | `NULL` | 无 | 该次裁决对应的风险等级；`NULL`=未审核（legacy/非 external），与 `adjudication_decision` 的 NULL 语义一致 |

落点：`runtime.py` `ToolCallAudit`（紧邻 `adjudication_decision`/`adjudicator_ref`/`final_command_hash`）。

#### 迁移

新建 `migrations/versions/0072_skill_risk_and_run_effective_risk.py`，`down_revision` 接审核合并迁移 `0071_adjudication_consolidated`（其 `down_revision=0070`）。**迁移编号仅示意**：每次合并 main 若带入更高编号迁移，需重排 `revision`/`down_revision`，使审核相关迁移（`0071` 及本需求新增迁移）始终位于迁移链最后一个节点：

```mermaid
flowchart TD
    A["alembic upgrade 0070"] --> B["add column control.skill.risk_level default 'normal'"]
    B --> C["存量行由 server_default 自动回填 normal (PostgreSQL ADD COLUMN DEFAULT 即时生效, Q2)"]
    C --> D["add column runtime.run_record.effective_risk nullable"]
    D --> E["add column runtime.tool_call_audit.risk_level nullable"]
    E --> F["alembic downgrade 0070 逆序删列 (可回滚)"]
```

要点：`risk_level` 用 `server_default='normal'`——PostgreSQL `ADD COLUMN ... DEFAULT` 会回填存量行，**无需额外 UPDATE**（非空列不存在 NULL，原 UPDATE 属死代码）。三列均可空/有默认，**不破坏存量行**；`downgrade` 逆序删除。

#### ER 关系

```mermaid
erDiagram
    SKILL ||--o{ SKILL_ARTIFACT : has
    RUN_RECORD ||--o{ TOOL_CALL_AUDIT : emits
    SKILL {
        string key
        string risk_level "high|normal"
    }
    RUN_RECORD {
        uuid id
        string effective_risk "NULL|normal|high"
    }
    TOOL_CALL_AUDIT {
        string adjudication_decision "allow|block|review|unavailable|NULL"
        string risk_level "NULL|normal|high"
    }
```

> 注：`skill` 与 `run_record` 分属 `control`/`runtime` schema，无外键；skill 风险经**快照传播**到执行侧，不在运行期跨 schema 查表。

#### 快照字段扩展（FEAT-01 / FEAT-05）

快照 `adjudication` 段新增域档位与版本，`skills[]`/`SnapshotSkill` 新增 `risk_level`：

| 位置 | 新增键 | 兼容 |
|------|--------|------|
| `policy.adjudication`（v3 `snapshot.py` / v4 `schedule_admission.py` 冻结处） | `mode_skill/mode_chat/mode_task/mode_egress`、`schema_version` | 旧段缺域档位→继承全局 `mode`；缺 `schema_version`→按 `1` |
| `skills[]`（v3 `_skill_entry`） | `risk_level` | 旧快照缺→`high`（fail-safe） |
| `SnapshotSkill`（v4） | `risk_level` | 同上 |

落点：`packages/contracts/src/muad_contracts/snapshot.py`（`_skill_entry` / `build_task_snapshot`）、`packages/contracts/src/muad_contracts/scheduling.py`（`SnapshotSkill`）、`apps/agent-worker/.../application/schedule_admission.py`（`_snapshot_skills` / `policy["adjudication"]`）、`apps/agent-runtime/.../application/run_service.py`（`snapshot_policy`）。

### 3.4 接口设计（形态 C：函数/库接口）

#### 3.4.1 风险标记读写（FEAT-01 / FEAT-08）

| 函数/契约 | 入参 | 返回 | 错误处理 |
|-----------|------|------|---------|
| `SkillService.import_skill(... risk_level: str = "normal")` | zip/version/key/...、`risk_level` | 新 skill | 非法值（非 high/normal）→`400` |
| `SkillService.update_skill(id, ..., risk_level: str \| None)` | 部分更新 | 更新后 skill | 非法值→`400`；改标落审计（操作者/前后值） |
| `SkillDetail/SkillListItem.risk_level: Literal["high","normal"]` | — | — | 读取缺失/非法 fail-safe `high`（与运行期同口径；写入默认仍 `normal`） |

> HTTP 契约见前端设计 §3.4（`POST /skills/import` multipart 增 `risk_level`；`PUT /skills/{id}` body 增 `risk_level`）。

#### 3.4.2 配置解析与档位（FEAT-02 / NFR-COMPAT）

| 函数 | 入参 | 返回 | 说明 |
|------|------|------|------|
| `AdjudicationConfigResolver.resolve(frozen: dict \| None) -> AdjudicationSettings` | 冻结快照段（可空） | settings | 单一 resolver：优先 `parse(frozen)`，否则 `from_env()`。取代当前散落的多处 `from_env()`（worker/runtime 全部改走它） |
| `AdjudicationSettings.effective_mode(domain: str) -> DomainMode` | 域 | 域档位或全局 `mode` | 域显式优先、全局兜底；全局 `OFF` 与 Run high 的更高优先级见 RULE-D1 |
| `AdjudicationSettings.validate()` | — | — | `HIGH_RISK_ONLY` 出现在非 skill 域→`ConfigError`（RULE-D2） |

`DomainMode` = `{ENFORCE, OBSERVE, OFF, HIGH_RISK_ONLY}`；全局 `mode` 保持 `AdjudicationMode = {ENFORCE, OBSERVE, OFF}`（D-2）。**不保留 `enabled` 字段**：`MODE=OFF` 即"关闭"（D-1，审核未上线，无兼容负担）。

env 变量（经 resolver 统一读取）：

| 变量 | 作用 | 缺省 |
|------|------|------|
| `MUAD_ADJUDICATION_MODE` | 全局档位 | `OBSERVE`（部署默认只观察；`parse`/裸构造仍 `ENFORCE`） |
| `MUAD_ADJUDICATION_MODE_SKILL` | skill 域档位（可 `HIGH_RISK_ONLY`） | 未配置任何档位键（`MODE`/`MODE_*`）时 `HIGH_RISK_ONLY`；配置了档位键后未显式设置则继承全局 |
| `MUAD_ADJUDICATION_MODE_CHAT` | chat 域档位 | 继承全局 |
| `MUAD_ADJUDICATION_MODE_TASK` | task 域档位（`OFF` 只关闭非高危的异步任务送审；Run `effective_risk=high` 与高危 skill 仍强制送审） | 继承全局 |
| `MUAD_ADJUDICATION_MODE_EGRESS` | egress 域档位（本期无触发点，仅解析/冻结/校验；实际出口不拦截） | 继承全局 |
| `MUAD_ADJUDICATION_ON_UNAVAILABLE` | 不可用处置 | `FAIL_CLOSED` |
| `MUAD_ADJUDICATION_BACKEND` / `_SO_PATH` | 审核后端 | `MCP` |
| ~~`MUAD_ADJUDICATION_TASKS_ENABLED`~~ | **删除**：合并为 `MODE_TASK=OFF`（Q-E / D-9），避免与域档位双重表达 | — |

#### 3.4.3 风险态结算（FEAT-03）

| 函数 | 入参 | 返回 | 说明 |
|------|------|------|------|
| `settle(mode, outcome, risk) -> AdjudicationAction` | **已算好的 effective_mode**、后端 outcome、risk | 动作 | 纯函数、不含 settings；域/risk 决策上移到 policy（gaps §15.5） |

`settle` 决策矩阵（`mode` 由 `effective_mode(domain)` 传入）：

| mode | outcome=allow | block | review | unavailable |
|------|---------------|-------|--------|-------------|
| `ENFORCE` | `EXECUTE` | `BLOCK` | `REVIEW` | 按 `on_unavailable`（缺省 `FAIL_CLOSED`） |
| `HIGH_RISK_ONLY`（仅 high 会进来） | `EXECUTE` | `BLOCK` | `REVIEW` | 按 `on_unavailable` |
| `OBSERVE` | `EXECUTE` | `EXECUTE_UNREVIEWED`（记录） | `EXECUTE_UNREVIEWED`（记录） | `EXECUTE_UNREVIEWED`（记录+高危告警） |
| `OFF` | 不送审，直接 `EXECUTE_UNREVIEWED`（`skip_reason=mode_off`） | — | — | — |

> `HIGH_RISK_ONLY` 的**过滤**（normal 免审）发生在 policy 触发层（§3.5.2），不进 `settle`；`settle` 只处理"已决定要审"之后的结果。这样 `settle` 仍是 outcome×mode 的纯矩阵。

#### 3.4.4 域判定与 Run 风险（FEAT-05 / A6）

| 函数 | 入参 | 返回 | 说明 |
|------|------|------|------|
| `RiskDomainResolver.resolve(tool, arguments, ctx) -> DomainDecision` | 工具名/参数、Run 上下文（channel、`effective_risk`） | `(domain, risk, intent_unknown)` | 前向作用域；命令提取失败标记 `intent_unknown` |
| `raise_effective_risk(session, run_id, skill_risk)` | DB 会话、Run、本次 skill risk | 新 effective_risk | `UPDATE ... SET effective_risk = CASE WHEN effective_risk='high' OR :risk='high' THEN 'high' ELSE 'normal' END`，幂等、只升不降（**勿用 `GREATEST`：text 按字典序比较，`'normal' > 'high'`，会导致永远升不到 high**） |

`DomainDecision` 判定优先级：① 当前调用是 skill 执行 → `(skill, skill.risk_level)`；② Run `effective_risk` 非空（已前向进入 skill 窗口）→ `(skill, effective_risk)`；③ 否则按 channel → `(chat|task, "normal")`；④ 命令文本提取失败 → `intent_unknown`（**与"skill 风险缺失→high"正交**，不归 high）。

**审核优先级（RULE-D1）**：全局 `MODE=OFF` 总闸全放行；否则 Run `effective_risk=high` 时，**无论域档位（含 `OFF`）一律强制送审**（A1），审后按 `ENFORCE` 姿态；其余情况按 `effective_mode(domain)`（域优先、全局兜底），其中域 `OBSERVE` 只记录不拦。

#### 3.4.5 skill 改标审计（FEAT-08 / RULE-002）

| 行为 | 落点 | 内容 |
|------|------|------|
| 改标审计 | `SkillService.update_skill` | 记录操作者、时间、`before/after risk_level`，写入现有审计通道（与 mss 需求 TASK-013 同一落库口径） |
| 宽松档启动快照 | resolver/启动装配 | 启动时以结构化日志 + 告警指标记录 effective 档位（env 变更=重启，作为"变更审计"的等价物，RULE-D9） |

### 3.5 核心流程

#### 3.5.1 skill 风险标记的生命周期（FEAT-01）

```mermaid
flowchart TD
    A["管理员导入/编辑 skill"] --> B{"显式选 risk_level?"}
    B -->|"是"| C["high 或 normal (Q4)"]
    B -->|"否(导入默认)"| D["normal"]
    C --> E["写 control.skill.risk_level"]
    D --> E
    E --> F["构建执行快照时读取并冻结到 skills[].risk_level"]
    F --> G{"旧快照缺 risk_level?"}
    G -->|"是"| H["按 high (fail-safe)"]
    G -->|"否"| I["用冻结值"]
    H --> J["执行期 RiskDomainResolver 使用"]
    I --> J
    K["存量上线刷新"] --> L["一律 normal (Q2)"]
    L --> M["管理员按高危清单复核, 识别即改回 high (人工兜底)"]
    M --> E
```

#### 3.5.2 审核主流程（FEAT-02/03/04/10）— 核心

```mermaid
flowchart TD
    A["命令/工具调用进入"] --> B{"RiskDomainResolver 定域"}
    B -->|"当前是 skill 执行"| DS["domain=skill, risk=skill.risk_level"]
    B -->|"Run 已调用过 skill (前向)"| DS2["domain=skill, risk=Run.effective_risk"]
    B -->|"未进 skill 窗口"| DC["domain=chat/task, risk=normal"]
    B -->|"命令文本提取失败"| IU["intent_unknown"]

    DS --> G{"全局 MODE=OFF?"}
    DS2 --> G
    DC --> G
    G -->|"是(总闸)"| OFFG["全放行: EXECUTE_UNREVIEWED + skip=mode_off + 高危告警"]
    G -->|"否"| RH{"Run effective_risk=high?"}
    RH -->|"是(域 OFF 跳过不了)"| FORCE["强制送审, 按 ENFORCE 处置"]
    RH -->|"否"| M["mode = effective_mode(domain)"]
    FORCE --> ADJ

    M -->|"OFF"| OFF["EXECUTE_UNREVIEWED<br/>skip=mode_off + 告警"]
    M -->|"HIGH_RISK_ONLY 且 risk!=high"| SKIP["EXECUTE<br/>skip=not_high_risk_skill (不调后端)"]
    M -->|"ENFORCE / OBSERVE"| ADJ["送审: 后端 adjudicate + heuristics 下限"]
    M -->|"HIGH_RISK_ONLY 且 risk==high"| ADJ

    ADJ --> P{"backend 可用?"}
    P -->|"否"| UNAV["outcome=unavailable"]
    P -->|"是"| OC["outcome=allow/block/review"]
    OC --> SET
    UNAV --> SET

    SET["settle(mode, outcome, risk)"] --> ENF{"mode 姿态"}
    ENF -->|"ENFORCE / HIGH_RISK_ONLY"| E1{"outcome"}
    E1 -->|"allow"| EXEC["EXECUTE"]
    E1 -->|"block"| BLK["BLOCK (COMMAND_BLOCKED)"]
    E1 -->|"review"| REV["REVIEW: chat 转人工 / task 直接拒"]
    E1 -->|"unavailable"| ONU["on_unavailable:<br/>FAIL_CLOSED→拒 / REQUIRE_HUMAN→转人工或拒 / FAIL_OPEN→放行+告警"]
    ENF -->|"OBSERVE"| OBS["EXECUTE_UNREVIEWED (不拦)<br/>记录启发式命中(审计/日志) + 高危告警"]

    IU -->|"chat / IM(有交互)"| REV2["转人工 / 挂起"]
    IU -->|"task/异步 / IM(无交互端点)"| BLK2["直接拒 (COMMAND_BLOCKED)"]
    IU -->|"skill 域(按 Run 通道)"| BLK3["同上: chat 转人工 / task 拒"]
```

关键：**normal 免审**只在 `HIGH_RISK_ONLY` 成立；`ENFORCE` 域仍审全部（high+normal）。要"normal 也免审"必须显式配 `MODE_SKILL=HIGH_RISK_ONLY`。

#### 3.5.3 域判定与 Run `effective_risk` 前向/粘性（FEAT-05）

```mermaid
stateDiagram-v2
    [*] --> NoSkill: Run 开始 effective_risk=NULL
    NoSkill --> HasSkill: 调用任意 skill (抬升为 skill.risk_level)
    HasSkill --> HasSkill: 后续命令/工具归 skill 域 (前向窗口开启)
    HasSkill --> HighRisk: 调用 high skill (抬升)
    HighRisk --> HighRisk: 后续任意调用 (粘性, 不回落)
    NoSkill --> NoSkill: 裸命令归 chat/task
    HasSkill --> [*]: Run 结束 (落 run_record.effective_risk)
    HighRisk --> [*]: Run 结束
```

```mermaid
flowchart LR
    S["Run 开始"] --> Q1{"当前调用是 skill 执行?"}
    Q1 -->|"是"| SK["domain=skill; raise_effective_risk"]
    Q1 -->|"否"| Q2{"effective_risk 非空? (已前向)"}
    Q2 -->|"是"| SK2["domain=skill; risk=effective_risk"]
    Q2 -->|"否"| CH["domain=chat/task; risk=normal"]
```

要点：`effective_risk` 每次 skill 调用后按 **high 优先取最大值**抬升并落 `run_record`（不可用 `GREATEST`，见 §3.4.4）；崩溃恢复直接读该列重建前向窗口，无需重放事件（D-6）。

#### 3.5.4 高危强制沙箱（FEAT-06）

```mermaid
flowchart TD
    A["_run_skill 执行前"] --> B{"skill.risk_level == high?"}
    B -->|"否"| C["沿用现有沙箱选择 (dev-unsafe 仅 ENV=dev)"]
    B -->|"是"| D{"sandbox_mode ∈ {dev-unsafe, disabled}?"}
    D -->|"是"| E["拒绝: 高危 skill 禁止非隔离执行"]
    D -->|"否"| F{"bwrap 可用? (Linux + 探针)"}
    F -->|"否"| G["失败: 高危 skill 无 bwrap 不回落宿主"]
    F -->|"是"| H["bwrap 隔离执行"]
```

落点：`packages/agent-core/src/muad_agent_core/sandboxed.py`（`build_sandboxed_skill_executor` 的 `dev_unsafe` 装配）与 `skill/sandboxed.py` 的 `SandboxUnavailable` 路径；worker `_run_skill` 在送审通过后、执行前做风险门禁。**当前无"按风险禁某模式"机制，需新增**。

#### 3.5.5 预扫与运行期同判据（FEAT-09）

```mermaid
flowchart TD
    A["创建任务/日程确认"] --> B["scan_task_payload(payload, settings, skill_risk)"]
    B --> C{"effective_mode(task) = OFF?"}
    C -->|"是"| Z["放行 (记录 mode_off)"]
    C -->|"否"| D{"skill_risk == high 或域 ENFORCE?"}
    D -->|"否(normal 且非全审)"| Y["放行 (skip not_high_risk_skill)"]
    D -->|"是"| E["heuristics.classify 下限扫描"]
    E -->|"block"| F["拒建: TASK_COMMAND_BLOCKED"]
    E -->|"review"| G["拒建: 转人工/提示"]
    E -->|"None"| H["放行, 运行期再按完整判据审"]
```

要点：预扫读取冻结的 `skill.risk_level` 与档位，**只做启发式下限**（同步、不调后端），与运行期共享"是否属于高危触发 + heuristics 下限"（D-8）。当前 `scan_task_payload`（`application/task_command_preflight.py`）只吃 payload、无 settings/risk，需扩签名。**AGENTIC 任务建单时尚不确定会调用哪个 skill → `skill_risk` 视为 `normal`/不预扫，由运行期兜底**；预扫的 skill 风险仅对已确定的 SKILL/BATCH 任务生效。

### 3.6 质量实现方案

#### 3.6.1 安全性设计

| 项 | 实现 |
|----|------|
| 高危漏审=0 | `HIGH_RISK_ONLY` skill 风险缺失按 high；无审核官 high 走 `on_unavailable`（缺省拒）；旧快照缺 risk 按 high（fail-safe） |
| 高危执行隔离 | §3.5.4 强制 bwrap，禁 `dev-unsafe`/宿主回落 |
| 宽松档可见 | OBSERVE/OFF/FAIL_OPEN 打 `adjudication_decisions_total{risk_level="high",decision="execute_unreviewed"}` 告警（§3.6.3） |

#### 3.6.2 可靠性设计

| 风险ID | 失效模式 | 影响 | 应对 | 验证场景 |
|--------|---------|------|------|---------|
| RISK-R1 | 审核后端超时/不可用 | 高危可能放行 | `settle` 按 `on_unavailable`；缺省 `FAIL_CLOSED` | E-01 |
| RISK-R2 | `effective_risk` 抬升并发覆盖 | 风险被降级 | high 优先取最大（`CASE`）+ 行级 UPDATE（幂等，只升不降；勿用 `GREATEST`） | B-01 |
| RISK-R3 | 旧 worker 不认新快照域档位 | 错判姿态 | 未知档位→`ENFORCE`；缺域档位→继承全局（NFR-COMPAT） | E-05、B-02 |
| RISK-R4 | 预扫与运行期判据不一致 | 建任务放行但运行期拦/反之 | 共享 heuristics 下限 + 同档位；运行期为最终权威 | S-03、E-06 |

#### 3.6.3 可观测性设计

**新增指标**（D-5 命名拍板）：

| 指标 | 类型 | 标签 | 记录点 |
|------|------|------|--------|
| `adjudication_decisions_total` | counter | `{risk_level, decision, skip_reason}` | `policy._apply` / 触发层；**替代** `adjudication_unreviewed_total`（审核未上线，无需双写过渡） |

`skip_reason ∈ {not_high_risk_skill, mode_off, mode_observe, intent_unknown, ""}`（空串=真实送审、非跳过）；`decision ∈ {allow, block, review, unavailable, execute_unreviewed}`。启发式命中 `heuristic_hit` 记为**审计诊断/日志**，不进指标标签（避免高基数）。

**告警语义**：`risk_level="high"` 且 `decision="execute_unreviewed"` 即"高危未审放行"，必须告警（OBSERVE/FAIL_OPEN/OFF 场景）。仓库当前无 PrometheusRule 文件，告警规则随部署配置（本期以指标 + 部署侧规则交付）。

**审计**：`tool_call_audit` 增 `risk_level`；`adjudication_decision` 存**后端原始裁决**（allow/block/review/unavailable）——**注意它 ≠ 指标 `decision`**（指标含最终动作 `execute_unreviewed`）。任务通道审计是 **raw SQL INSERT**（`agent-worker/.../infrastructure/tool_call_audit.py`），加列须同步补 INSERT 列。改标审计见 §3.4.5。

### 3.7 补充实现点（查漏后确认）

> 本节补充 §3.1–§3.6 未展开、但实现必须处理、否则会漏审或 CI 失败的点。

#### 3.7.1 运行时 skill 风险来源（FEAT-01）

`risk_level` 在执行期的权威来源，按通道区分，**缺省一律 `high`（fail-safe）**：

| 通道 | 风险来源 | 落点 |
|------|---------|------|
| SKILL / BATCH 任务 | 执行快照 `skills[].risk_level`（v3 `_skill_entry` / v4 `SnapshotSkill`） | 已冻结，直接读取 |
| AGENTIC 任务 / chat Run 内动态 `execute(target=skill)` | `RuntimeSnapshot.skill_catalog_json` 需带 `risk_level`（构造时从 `control.skill` 读并入） | `run_service.py` 快照构造；缺失字段→`high` |

> 否则：动态 skill 调用取不到 risk，会被误判为 normal 而漏审——必须保证 catalog 带 risk。

#### 3.7.2 送审顺序：先升 Run 再审 argv（A1）

SKILL/BATCH 任务执行 skill 时，**先** `raise_effective_risk(run_id, skill.risk_level)`、**再**用该 risk 审自身 argv。保证高危 skill 的第一条命令本身就在 high 上下文被审，且其后命令继承 high。
落点：worker `SkillTaskExecutor._run_skill`（`executor.py` 送审调用前）。

#### 3.7.3 BATCH 与子任务风险传播（FEAT-05）

- BATCH skill 的 risk 同样抬升 Run；
- 子任务快照 `agentic_skills._child_task_snapshot` 从父快照继承 `effective_risk` 上下文；
- 子 skill risk 参与取最高（**high 优先**，非字典序），不被子任务降级。

#### 3.7.4 域与 unattended 判定（FEAT-04）

- `chat` 域 = 交互式 Run（`unattended=False`）；`task` 域 = 异步/定时（`unattended=True`）。
- `review` 与 `unavailable-REQUIRE_HUMAN` 的处置由 `unattended` 决定：chat→挂起转人工；task→直接拒（`COMMAND_BLOCKED`），不挂起。
- **IM 通道走"询问-确认"，与 chat 同语义**（依据最新澄清：IM bot 有确认交互）：IM 请求按 `unattended=False` 触发 `review`→挂起，bot 询问用户、同意后恢复执行、拒绝则终止；需 IM gateway（他仓，本仓无 `apps/im-gateway`）桥接"询问+收集回复"。**确无确认交互的端点才按 `unattended=True` 直接拒**。

#### 3.7.5 worker 指标 recorder 缺口（FEAT-07，关键）

现状仅 `agent-runtime` 安装 recorder（`application/adjudication/__init__.py:21` `install_recorder(...)`），**`agent-worker` 未安装** → 任务通道的 `adjudication_decisions_total`/`unreviewed_total` 实为 no-op。实现需在 worker 启动装配处也 `install_recorder(...)` 接入 Prometheus，否则"任务通道可观测"不成立。

#### 3.7.6 CI 门禁与文档（必须同步，否则 check 失败）

| 项 | 处理 |
|----|------|
| 指标标签 allowlist | 新指标 `adjudication_decisions_total{risk_level,decision,skip_reason}` 加入 `tests/architecture/test_capacity_webchat_runtime_gateway_metrics.py` 的标签 allowlist |
| 配置盘点 | 新 env（`MODE_SKILL/CHAT/TASK/EGRESS`）核对 `tests/test_configuration_inventory.py` + `docs/configuration-inventory.csv` 的生成规则（现 CSV 未登记 `MUAD_ADJUDICATION_*`，需确认是否纳入） |
| 运维文档 | 更新 `docs/operations/adjudication-backend-integration.md`：新 env、域档位；**删除 `MUAD_ADJUDICATION_ENABLED`**，用 `MODE=OFF` 表达关闭（审核未上线，无迁移包袱） |

#### 3.7.7 启动校验与权限（FEAT-02 / US-06）

- runtime / worker / console 启动装配时调用 `settings.validate()`：`HIGH_RISK_ONLY` 配到非 skill 域→启动失败。
- 改标沿用 Console 现有 skill 编辑权限校验（不新造权限模型）。

#### 3.7.8 OBSERVE 下运行启发式（FEAT-10）

代码现状：`policy._adjudicate_request` 仅 `mode is ENFORCE` 才跑 `script_floor`（`policy.py:260-265`）。需求要：`ENFORCE`/`HIGH_RISK_ONLY` **拦**（block 直接 BLOCK、review 下限升级）、`OBSERVE` **跑但只记录**。
改动：拦截分支条件改为 `mode in (ENFORCE, HIGH_RISK_ONLY)`；`OBSERVE` 仍调用 `classify`，结果只记入审计诊断/日志，不升级动作。

#### 3.7.9 worker 审计 raw INSERT 补列

`agent-worker/.../infrastructure/tool_call_audit.py` 用 **raw SQL INSERT**。migration 给 `tool_call_audit` 加 `risk_level` 后，须同步在该 INSERT 的列与参数中补 `risk_level`，否则任务通道审计缺风险维度。

#### 3.7.10 删除 `TASKS_ENABLED` 的实现落点

删除 `MUAD_ADJUDICATION_TASKS_ENABLED`：改 `agentic/tools.py`（`task_adjudication_enabled` / `_build_task_adjudication` 的 `return None` 早退）与 `skill_command_adjudication.py` 的 kill-switch 判定为"基于 resolver 的 `MODE_TASK=OFF`"；移除常量与 env 读取。

#### 3.7.11 删除旧指标注册点

`adjudication_unreviewed_total` 直接替换为 `adjudication_decisions_total`：替换 `adjudication/metrics.py` 常量、`agent-runtime` 注册点、`policy._apply` 记录点；同步更新指标标签 allowlist 测试（§3.7.6）。

#### 3.7.12 全局 OFF 总闸的解析落点

resolver 解析后强制：全局 `MODE=OFF` 时 `effective_mode` 一律返回 `OFF`（总闸，压过一切域档位）；Run high 强制送审在 policy 触发层实现（不经 `effective_mode`）。

### 3.8 决策结论（已拍板）

| 编号 | 决策 | 结论 |
|------|------|------|
| Q-A | `intent_unknown` 判定口径 | **已同意**：本期缩为"工具参数无可审文本即 unknown"，skill 脚本信任清单后置（A5 完整版二期） |
| Q-B | IM 通道语义 | **已定**：IM 走"询问-确认"（chat 语义，`unattended=False`），gateway 桥接用户回复；确无交互的端点才直接拒 |
| Q-C | 指标命名 D-5 | **已定**：`adjudication_decisions_total{risk_level, decision, skip_reason}`（替代 gaps 的 `risk/action`） |
| Q-D | `enabled` 去留 + egress 范围 | **已定**：审核未上线，**删除 `enabled`** + 去指标双写；`MODE=OFF` 表达关闭；egress 仅配置位 |
| Q-E | `TASKS_ENABLED` 去留 | **已定**：删除，合并为 `MODE_TASK=OFF`（D-9） |
| Q-F | 审核优先级链 | **已定**：全局 `OFF` ＞ Run high ＞ 域档位 ＞ 全局兜底（RULE-D1） |

---

## 4. 风险与依赖

### 4.1 项目依赖

| 依赖模块 | 依赖内容 | 风险等级 |
|---------|---------|---------|
| `mss-command-inspector-integration` | 转人工（TASK-006）+ 审计落库（TASK-013） | 低（已完成） |
| 审核后端（mcp/so/builtin） | 高危裁决、目标 OS 语义 | 中 |
| `contracts`（快照 v3/v4） | 新增 `risk_level`/域档位字段 | 中（契约变更需双向兼容） |

### 4.2 风险识别

| 风险ID | 描述 | 影响 | 应对 | 验证场景 |
|--------|------|------|------|---------|
| R1 | 收紧范围=缩小安全面 | 漏高危 | OBSERVE 影子期 + 高危未审告警 + skill 风险缺失按 high | S-09、E-03 |
| R2 | 存量一律 normal（Q2）的 fail-open | 存量高危 skill 暂时免审 | 业务已接受；管理员随时改回 high；高危未审告警兜底 | S-08 |
| R3 | 在途 Run 沿用冻结值 | 刚标 high 的在跑任务仍 normal | 声明"下次执行起生效"；Run 级一次抬升即生效 | B-02 |
| R4 | 脚本内构造命令不可见 | 真实逃逸 | 强制沙箱（D-7）+ 目标机侧管控 | S-11、C15 |

---

## Spec Compliance Matrix

| Spec/Rule | 设计影响 | 设计落点 | 验收场景 | 状态 |
|-----------|---------|---------|---------|------|
| `rel/harness-rel#RULE-002` | 域档位属平台设置：随快照冻结、变更审计、宽松档告警；本期 env（Q1）→ 打 Spec Delta 声明 env 合规，多租户后置 | §3.4.2、§3.4.5、§3.6.3 | S-10、E-05 | applied（需 Spec Delta） |
| `persistence/harness-data#RULE-008` | `tool_call_audit` 增 `risk_level` 维度；decision/ref/hash 沿用 | §3.3、§3.6.3 | S-01、S-03 | applied（需 Spec Delta） |
| `snapshot/harness-snapshot#RULE-snapshot-001` | 域档位 + skill risk 随快照冻结，只影响新执行 | §3.3、§3.4.2 | E-05、B-02 | applied |
| `snapshot/harness-snapshot#RULE-009` | 工具事件 v2 已含技能/工具来源，支撑审计风险维度 | §3.6.3 | S-07 | applied |
| `snapshot/harness-snapshot#RULE-010` | `SnapshotSkill` 冻结正式 key；新增 `risk_level` 同口径 | §3.3 | S-01 | applied |
| `worker/harness-worker#RULE-015` | 高危禁 `dev-unsafe` 与"未启动"重试基线相邻 | §3.5.4 | S-11 | applied |
| `auth/harness-auth#RULE-auth-001` | skill 授权三层模型；域归属判定不绕过授权 | §3.4.4 | S-07 | confirmed N/A（未改授权） |

---

## 附录：术语表

| 术语 | 定义 |
|------|------|
| 域（domain） | `skill`/`chat`/`task`/`egress` 四通道 |
| `DomainMode` | 域档位枚举：`ENFORCE/OBSERVE/OFF/HIGH_RISK_ONLY`（`HIGH_RISK_ONLY` 仅 skill） |
| `effective_mode(domain)` | 域显式档位，未配则继承全局 `MODE` |
| `HIGH_RISK_ONLY` | skill 域专档：ENFORCE 姿态 + risk 过滤（normal 免审、high 审、skill 风险缺失按 high） |
| `effective_risk` | Run 级风险 = 已调 skill 最高 risk，只升不降、前向生效 |
| `intent_unknown` | 命令意图不可判（提取失败）——与"fail-safe high"正交；chat 转人工 / 异步拒 |
| `settle` | 纯函数：(mode, outcome, risk) → 动作 |
| fail-safe high | 旧快照/skill 缺 `risk_level` 时按 high 处理 |

---

*文档结束*
