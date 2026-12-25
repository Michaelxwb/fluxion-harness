# PRD: 高危 skill 定向审核（命令审核范围收敛）

> **文档编号**: PRD-2026-12-14-01
> **文档版本**: v1.0（草稿）
> **创建日期**: 2026-12-14
> **产品负责人**: 待填
> **状态**: 草稿
> **依据（已定稿）**: `D:\Code\clawplans\2026-12-11\command-adjudication-risk-scope.gaps.md`（A1–A7 / B8–B14 / C15–C17 均拍板；OBSERVE=只记录不拦含高危、作用域=Run 前向、优先级链=全局 OFF ＞ Run high ＞ 域档位 ＞ 全局兜底）

**评审边界**: 第 2–8 章为需求基线；第 3–8 章为 `cf-task:align` 的设计输入。

---

## 2. 背景与目标

### 2.1 问题陈述

| 维度 | 内容 |
|------|------|
| **问题** | 现有命令审核**全局触发**（`effect==EXTERNAL 且非只读`一律送审），不区分 skill/工具，审核成本高、误扰多，无法表达"只有高危 skill 必须审"。 |
| **当前替代** | 只能整体开/关（ENFORCE/OBSERVE/OFF）或全局 FAIL_OPEN，无法按通道/按 skill 收敛。 |
| **触发** | `mss-command-inspector-integration` 下一阶段；TASK-012「按 skill 名单审核」前身。 |

### 2.2 目标与价值

| 维度 | 内容 |
|------|------|
| **核心目标** | 给 skill 打 high/normal 标记，**高危必审、明确普通可免审**；用「域档位」按通道精确控制审核姿态，**收窄范围但不引入漏审**。 |
| **预期价值** | 审核调用量下降、review 工时下降、高危漏审=0。 |

**成功指标**：审核调用量显著下降（普通 skill 不调后端）｜高危漏审=0｜review 工时下降。

---

## 3. 用户与场景

### 3.1 目标用户

| 维度 | 内容 |
|------|------|
| **用户画像** | 平台管理员/安全运维（配档位、打标、看审计）；chat 业务用户；任务调度（异步/定时）。 |
| **使用场景** | 渗透/扫描类高危 skill 必审；日常普通 skill 免审；灰度期观察不拦后再收紧。 |

### 3.2 用户故事

| 编号 | 用户故事 | 优先级 |
|------|---------|--------|
| US-01 | 管理员：给 skill 标 high/normal（**存量刷新 normal**；旧快照缺字段 fail-safe 按 high），高危必审、普通可省 | P0 |
| US-02 | 安全运维：按域设 `MODE_SKILL/CHAT/TASK/EGRESS`（ENFORCE/OBSERVE/OFF），精确控范围 | P0 |
| US-03 | 安全运维：skill 域设 `HIGH_RISK_ONLY`（只审高危） | P0 |
| US-04 | 用户：chat 高危 review 转人工；任务通道无人值守直接拒；IM 有确认交互时询问-确认后再执行 | P0 |
| US-05 | 安全运维：灰度期 `OBSERVE`（只记录不拦，含高危）验证后再收紧 | P1 |
| US-06 | 管理员：改风险标记/档位有权限 + 审计留痕 | P1 |

---

## 4. 功能需求

### 4.1 功能清单

| 功能ID | 名称 | 描述 | 优先级 | 来源 |
|--------|------|------|--------|------|
| FEAT-01 | skill 风险标记 | 二值 `risk_level(high/normal)` 正式列；**存量上线后统一刷新为 `normal`（Q2，覆盖原 D7 的 NULL→high）**；**新导入/编辑时可选 high/normal（Q4）**；旧快照缺字段仍 fail-safe 按 high；随契约/快照传播 | P0 | US-01 |
| FEAT-02 | 域档位配置 | 全局 `MODE` + 4 域档位（缺省继承全局；`HIGH_RISK_ONLY` 仅 `MODE_SKILL`，配错启动报错） | P0 | US-02/03 |
| FEAT-03 | 风险态收敛 | `settle(mode,outcome,risk)`；`HIGH_RISK_ONLY` 过滤（normal 放行 / high 审 / **skill 风险缺失→high**）；审核优先级四级（见 §4.3） | P0 | US-03 |
| FEAT-04 | 按通道处置 | chat→转人工；task 异步/定时→直接拒；IM→**询问-确认**（有确认交互时转人工挂起，用户同意后执行；确无交互的端点才直接拒并提示 Web） | P0 | US-04 |
| FEAT-05 | 快照冻结与 Run 风险 | `mode`+`skill.risk_level` 冻结；Run `effective_risk`=已调 skill 最高值、**只升不降、前向**、可持久化 | P0 | US-02 |
| FEAT-06 | 高危强制沙箱 | 高危 skill 禁 `dev-unsafe`（拒绝或强制 bwrap，无 bwrap 则失败） | P0 | US-01 |
| FEAT-07 | 可观测 | `adjudication_decisions_total{risk_level,decision,skip_reason}`；`high+execute_unreviewed` 告警；旧指标直接替换（审核未上线，无需双写） | P1 | US-05 |
| FEAT-08 | 存量打标 + Console | **存量刷新 normal（Q2）+ 高危清单复核**；Console 表单/列表/i18n（导入/编辑可选 high/normal，Q4）；改标审计 | P1 | US-01/06 |
| FEAT-09 | 建任务预扫一致 | `scan_task_payload` 与运行期**同档位 + 共享 heuristics 下限**，运行期为最终权威 | P1 | — |
| FEAT-10 | 影子期 heuristics | `OBSERVE` 下 heuristics 运行、只记录 `heuristic_hit`（不拦） | P1 | US-05 |

**关键验收（每组一句）**
- FEAT-02：`MODE_SKILL=HIGH_RISK_ONLY` → normal 免审、high 审；`HIGH_RISK_ONLY` 配到非 skill 域启动失败。
- FEAT-03：无审核官 + high → `unavailable→settle`（缺省拒；`FAIL_OPEN` 放行+告警）；无审核官 + normal → 放行（未配置=不审）。
- FEAT-04：任务通道 review / unavailable-`REQUIRE_HUMAN` → **直接拒、不挂起**。
- FEAT-05：高危→普通**不降级**（Run `effective_risk` 粘性）；升级前已下发不追溯。
- FEAT-06：高危 skill 遇 `dev-unsafe` → 拒绝执行。

### 4.2 边缘情况

| 场景 | 预期行为 |
|------|----------|
| 无审核官 | normal 放行；high 按 `on_unavailable`（缺省拒） |
| 旧快照 / 旧 worker | 缺 `risk_level`→high；未知档位→降级 ENFORCE |
| skill 嵌套 / 混合 | Run `effective_risk` 取最高、只升不降 |
| 脚本内部动态命令 | 对 harness 不可见 → 沙箱(D12)兜底 |
| Run 内既有 skill 又有裸命令 | 首个 skill 调用**之后**归 skill（前向）；之前 / 无 skill 归 chat/task |
| `OBSERVE`（含高危） | 只记录不拦 |
| 全局 `MODE=OFF` | 总闸：全放行（含高危）+ 告警，**压过一切域档位**（见 §4.3） |

### 4.3 审核优先级（设计阶段拍板）

审核分两问：**先决定"要不要送审"，再决定"审后怎么处置"**。

| 顺序 | 条件 | 是否送审 | 审后处置 |
|------|------|---------|---------|
| 1（总闸） | 全局 `MODE=OFF` | 不送审 | 全放行（含高危）+ 告警 |
| 2 | Run `effective_risk=high`（已进 skill 窗口） | **强制送审**（域 `OFF` 也跳过不了，A1） | 按 `ENFORCE` 拦（域 `OBSERVE` 例外：只记录） |
| 3a | 域档位 `ENFORCE` / `HIGH_RISK_ONLY` | 送审（`HIGH_RISK_ONLY` 仅 high 送） | 拦 |
| 3b | 域档位 `OBSERVE` | 送审 | 只记录不拦（含高危） |
| 3c | 域档位 `OFF` | 不送审 | 放行 |
| 4（兜底） | 域未配 | 继承全局 `MODE`（同上） | 同上 |

优先级链：**全局 `OFF` ＞ Run high ＞ 域档位 ＞ 全局兜底**。

> 注意两处例外：①`OBSERVE` 域里连"命令文本不可见 / 意图不可判"也放行（只记录 `intent_unknown`），异步任务的 `ENFORCE`/`HIGH_RISK_ONLY` 才会拒绝；②`MODE_TASK=OFF` 只关闭**非高危**的异步任务送审，Run `effective_risk=high` 或高危 skill 仍强制送审（`OFF` 不能跳过 high，与设计 RULE-D1 一致）。

**两个正交的"无法判定"维度（勿混用）**：
- **skill 风险缺失（risk 维度）** → fail-safe 按 `high`（FEAT-03）。
- **命令意图不可判（intent 维度）** → `intent_unknown`：chat 转人工 / 异步拒（E-06），**不是 high 也不是 normal**。

---

## 5. 非功能需求

| 指标ID | 类型 | 要求 |
|--------|------|------|
| NFR-SEC-01 | 安全 | 高危漏审=0；宽松档（OBSERVE/OFF/FAIL_OPEN）变更须审计 + 告警 |
| NFR-COMPAT-01 | 兼容 | 旧快照/旧 worker 混跑安全降级（未知档位→ENFORCE） |
| NFR-PERF-01 | 性能 | 普通 skill 免审不调后端（轻量 counter） |

---

## 6. 范围与边界

| 类别 | 内容 |
|------|------|
| **范围（In）** | 一期 argv + 工具参数层审；域档位；强制沙箱；chat 裸命令档位；可观测；存量打标；快照冻结 |
| **非范围（Out）** | 二期 egress 出口按目标维度审；body 级审；`deliver_artifact`；多租户 PlatformSettings（本期 env）；Windows 语义（交审核后端） |
| **前置假设** | 部署已配审核官；生产有 bwrap；task 域关闭用 `MODE_TASK=OFF` 表达（**删除 `TASKS_ENABLED`**，见 Q-E） |

---

## 7. 依赖与风险

### 7.1 项目依赖

| 依赖方 | 内容 | 时间 | 风险 |
|--------|------|------|------|
| `mss-command-inspector-integration` | TASK-006 转人工 + TASK-013 审计落库 | 已完成 | 低 |
| 审核后端(so/builtin/mcp) | 高危裁决 + 目标 OS 语义 | 现有 | 中 |

### 7.2 风险识别

| ID | 描述 | 影响 | 缓解 |
|----|------|------|------|
| R1 | 收紧范围=缩小安全面 | 可能漏高危 | 影子验证(OBSERVE) + 高危未审告警 |
| R2 | 删 `ENABLED` 配置变更 | 审核未上线，无老部署 → 无失效风险 | 直接删除 `ENABLED`，用 `MODE=OFF` 表达关闭 |
| R3 | 在途 Run 沿用冻结值 | 刚标高危但在跑任务仍 normal | 声明"下次执行起生效" |
| R4 | 脚本内构造命令不可见 | 真实逃逸 | 强制沙箱 + 目标机侧管控 |

---

## 8. Existing Spec Constraints

| Spec/Rule | 约束 | 影响 | 状态 |
|-----------|------|------|------|
| `rel/harness-rel#RULE-002` | adjudication 开关属平台设置（租户级/按 agent）、随快照冻结、变更审计、宽松档告警 | 本需求扩展为域档位（须冻结+审计+告警）。**Q1 定：本期 env（经单一 `AdjudicationConfigResolver`），多租户后置；对 RULE-002 打 Spec Delta 明确本期 env 合规** | applied（Q1 已决：env + Spec Delta，多租户后置） |
| `persistence/harness-data#RULE-008` | `tool_call_audit` 审核列（decision/ref/hash） | 新增 risk 维度/审计沿用（applied） | applied |

---

## 评审反馈（已决）

- **Q1 = 多租户后置**：本期配置走 env（经单一 `AdjudicationConfigResolver`）；对 `rel/harness-rel#RULE-002` 打 **Spec Delta** 明确本期 env 合规；多租户 / `PlatformSettings` 后置。
- **Q2 = 存量刷新 normal（已确认接受）**：**上线后把所有存量 skill 刷新为 `normal`（豁免）**；之后单独导入的默认按 `normal`（导入时可在 Q4 里显式选 `high`）。此决定覆盖 gaps 的 D7（原定"存量 NULL→按 high 审"）。**兜底 = 管理员可随时修改 skill 风险标记（人工控制）**：识别出高危即改回 `high`，其后新 Run/新任务按 high 审；建议叠加"高危未审放行告警"作为可观测兜底。
- **Q3 = 确认**：`MODE_SKILL=HIGH_RISK_ONLY` × 全局 `MODE=OBSERVE` → 域优先、不继承 OBSERVE。
- **Q4 = 导入时可选**：导入/编辑 skill 时显式选风险等级（默认建议 `normal`，可选 `high`）。

**Q2 × D7 处置（已确认接受）**
- 存量一律 `normal` 的 fail-open 风险**已被业务确认接受**；**兜底 = 管理员可随时修改 skill 风险标记（人工控制）**——识别出高危即改回 `high`，其后新 Run/新任务按 high 审。
- 建议（非强制）叠加"高危未审放行告警"作为可观测兜底。

**补充决策（设计阶段澄清）**
- **Q-B = IM 询问-确认**：IM bot 有确认交互时，沿用 chat 的询问-确认（`review`→挂起→bot 问用户→同意后执行/拒绝则终止），不再一律"直接拒"；确无交互的端点才退回直接拒并提示 Web。跨仓前提：IM gateway 桥接"询问+收集回复"。
- **Q-C = 指标命名**：`adjudication_decisions_total{risk_level, decision, skip_reason}`（与 `tool_call_audit.adjudication_decision` 及 skill `risk_level` 对齐）。
- **Q-D = 删 `enabled` / 去指标双写**：审核尚未部署上线，无存量兼容负担；删除 `MUAD_ADJUDICATION_ENABLED`，用 `MODE=OFF` 表达关闭；新指标直接替换旧 `adjudication_unreviewed_total`，不做双写。egress 档位本期仅配置位。
- **Q-A = `intent_unknown` 缩范围**：本期"工具参数无可审文本即 unknown"，skill 脚本信任清单后置。
- **Q-E = 删除 `TASKS_ENABLED`**：与删 `enabled` 同理（避免双重表达），合并为 `MODE_TASK=OFF`；task 域审核档位随快照冻结。
- **Q-F = 审核优先级链**：全局 `OFF` ＞ Run high ＞ 域档位 ＞ 全局兜底（见 §4.3）。

---

## 附录：术语表

| 术语 | 定义 |
|------|------|
| 域 | `skill` / `chat` / `task` / `egress` 四通道 |
| `MODE_<域>` | 域档位（缺省继承全局 `MODE`） |
| `HIGH_RISK_ONLY` | 仅 skill 域：normal 免审、high 审、skill 风险缺失按 high |
| `effective_risk` | Run 级风险 = 已调 skill 最高 risk，只升不降、前向生效 |
| `intent_unknown` | 命令意图不可判（脚本内部构造等）——与"skill 风险缺失→high"正交；chat 转人工 / 异步拒 |
