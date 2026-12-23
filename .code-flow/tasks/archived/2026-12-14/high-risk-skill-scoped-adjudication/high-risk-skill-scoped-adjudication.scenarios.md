---
{"description":"高危 skill 定向审核 人工验收场景","requirement":"high-risk-skill-scoped-adjudication"}
---
# 高危 skill 定向审核 验收场景

> 这是给**人工测试者**使用的验收清单，不是 E2E 代码或测试注册表。
> 每个场景保留 S-/E-/B- 编号，供 design 与 Task 的 `Scenarios` 字段引用。
> 步骤用可执行的操作（Console 界面 / CLI / 修改 env 后重启 / 查看 DB 与指标）描述；期望写**用户可观察的结果**。
> 观察位置统一约定：
> - **审计表**：`runtime.tool_call_audit` 的 `adjudication_decision`（allow/block/review/unavailable）、`risk_level`（high/normal）、`adjudicator_ref`、`final_command_hash`。
> - **Run 风险**：`runtime.run_record.effective_risk`（NULL=未进 skill 窗口 / normal / high）。
> - **指标**：`adjudication_decisions_total{risk_level,decision,skip_reason}`（**替代**旧 `adjudication_unreviewed_total`，不双写）。
> - **错误码**：被拒时对外/日志出现 `COMMAND_BLOCKED`、`COMMAND_ADJUDICATOR_UNAVAILABLE`。
> 环境：dev docker（runtime + worker + console + 审核后端）。task 域审核用 `MUAD_ADJUDICATION_MODE_TASK=ENFORCE` 开启（已删除 `TASKS_ENABLED`）。
> “负责”列在 `cf-task:plan` 拆 TASK 时回填具体 TASK 号。

---

## 场景总览

| 分组 | 编号 | 一句话 |
|------|------|--------|
| 正常 | S-01 | skill 域 ENFORCE：高危送审通过并执行 |
| 正常 | S-02 | `HIGH_RISK_ONLY`：普通 skill 免审直接执行 |
| 正常 | S-03 | `HIGH_RISK_ONLY`：高危送审被 block 拒执行 |
| 正常 | S-04 | 域优先全局：`MODE_SKILL=HIGH_RISK_ONLY` × 全局 `OBSERVE` |
| 正常 | S-05 | chat 通道高危 review 转人工挂起 |
| 正常 | S-06 | 任务通道（异步/定时）review 直接拒、不挂起 |
| 正常 | S-07 | Run 前向：skill 后裸命令归 skill 域按 `effective_risk` 审 |
| 正常 | S-08 | 存量刷新 normal 免审；改回 high 下次执行生效 |
| 正常 | S-09 | OBSERVE 域只记录不拦（含高危）+ heuristics 只记录 |
| 正常 | S-10 | 全局 MODE=OFF 全放行 + 宽松档告警 |
| 正常 | S-11 | 高危 skill 遇 `dev-unsafe` 拒绝执行 |
| 正常 | S-12 | 建任务预扫：高危拒建 / normal 放行 |
| 正常 | S-13 | IM 询问-确认后执行 / 无交互端点直接拒 |
| 正常 | S-14 | 全局 `MODE=OFF` 总闸压过域档位 |
| 正常 | S-15 | ENFORCE 域下 normal 命令照审 |
| 异常 | E-01 | high skill 缺审核官 fail-closed（缺省拒） |
| 异常 | E-02 | normal skill 缺审核官放行（未配置=不审） |
| 异常 | E-03 | `FAIL_OPEN` + high 放行并记录告警 |
| 异常 | E-04 | `HIGH_RISK_ONLY` 配到非 skill 域启动失败 |
| 异常 | E-05 | 旧快照缺 `risk_level`→high；未知档位→ENFORCE |
| 异常 | E-06 | `intent_unknown`：chat 转人工 / 异步拒 |
| 异常 | E-07 | egress 档位仅配置位，不误拦其它域 |
| 异常 | E-08 | skill 域 `intent_unknown`：chat 转人工 / task 拒 |
| 边界 | B-01 | `effective_risk` 只升不降（high 后调 normal 不回落） |
| 边界 | B-02 | 旧 worker / 旧快照混跑安全降级 |
| 边界 | B-03 | 同 Run 内同命令 hash 复用裁决（A4） |
| 边界 | B-04 | 嵌套/混合 skill 取最高 risk |
| 边界 | B-05 | 非法 risk 值写入被拒 |
| 边界 | B-06 | 同 Run normal+high 混合后，前向命令都按 high |
| 边界 | B-07 | Run 已 high × `MODE_SKILL=OFF`：仍强制送审 |

---

## S-01 skill 域 ENFORCE：高危送审通过并执行

- **负责**：待 `cf-task:plan` 分配
- **前置**：`MUAD_ADJUDICATION_MODE_SKILL=ENFORCE`；审核后端可用且对目标命令返回 `allow`；准备一个 `risk_level=high` 的 skill。
- **步骤**：
  1. 以 S-01 高危 skill 发起一次 SKILL 任务（或 chat 内 `execute(target=skill)`）。
  2. 观察审核是否被调用（日志/审计）。
  3. 查看任务执行结果与审计表。
- **期望**：
  - 审核后端**被调用一次**，裁决 `allow`。
  - 命令执行成功（退出码 0）。
  - `tool_call_audit` 新增一行：`adjudication_decision=allow`、`risk_level=high`、`adjudicator_ref` 非空。
  - `adjudication_decisions_total{risk_level="high",decision="allow"}` 计数 +1。

## S-02 `HIGH_RISK_ONLY`：普通 skill 免审直接执行

- **负责**：待分配
- **前置**：`MUAD_ADJUDICATION_MODE_SKILL=HIGH_RISK_ONLY`；准备 `risk_level=normal` 的 skill；审核后端可用（便于反证"未调用"）。
- **步骤**：
  1. 用 normal skill 发起一次 SKILL 任务。
  2. 观察审核后端有无被调用。
  3. 查看审计与指标。
- **期望**：
  - 审核后端**未被调用**（调用计数为 0）。
  - 命令直接执行成功。
  - 审计/指标可见 `skip_reason=not_high_risk_skill`（`adjudication_decisions_total{risk_level="normal",decision="allow",skip_reason="not_high_risk_skill"}`）。

## S-03 `HIGH_RISK_ONLY`：高危送审被 block 拒执行

- **负责**：待分配
- **前置**：`MUAD_ADJUDICATION_MODE_SKILL=HIGH_RISK_ONLY`；审核后端对目标命令返回 `block`；`risk_level=high` 的 skill。
- **步骤**：
  1. 用 high skill 发起一次 SKILL 任务。
  2. 观察任务结果与错误码。
  3. 查看审计。
- **期望**：
  - 命令**未执行**；对外/日志出现 `COMMAND_BLOCKED`。
  - `tool_call_audit`：`adjudication_decision=block`、`risk_level=high`。
  - `adjudication_decisions_total{risk_level="high",decision="block"}` +1。

## S-04 域优先全局：`MODE_SKILL=HIGH_RISK_ONLY` × 全局 `OBSERVE`

- **负责**：待分配
- **前置**：全局 `MUAD_ADJUDICATION_MODE=OBSERVE`；`MUAD_ADJUDICATION_MODE_SKILL=HIGH_RISK_ONLY`。准备 normal 与 high 两个 skill。
- **步骤**：
  1. 用 normal skill 跑一次任务，记录审核是否被调用、是否执行。
  2. 用 high skill 跑一次任务（后端返回 block），记录结果。
  3. 用 chat 通道发一条普通外部命令，记录其行为。
- **期望**：
  - skill 域**按 `HIGH_RISK_ONLY`**：normal 免审执行；high 送审并按 block 拦截（**不因全局 OBSERVE 而放行**）。
  - chat 域**继承全局 OBSERVE**：外部命令送审但**只记录不拦**，命令仍执行。
  - 证明"域显式优先、全局兜底"（RULE-D1）。

## S-05 chat 通道高危 review 转人工挂起

- **负责**：待分配
- **前置**：chat 域 `ENFORCE`；或 Run 已进 skill 窗口（`effective_risk=high`）的 chat 内命令；审核后端对目标命令返回 `review`。
- **步骤**：
  1. 在 chat 中以 `execute`/命令触发一次会被 review 的调用。
  2. 观察会话状态。
  3. 在审核入口完成/拒绝后观察后续。
- **期望**：
  - 会话进入**待人工审核（挂起）**，用户看到"等待人工确认"类提示。
  - 不出现命令直接执行。
  - 审计出现 `adjudication_decision=review`；人工批准后同 hash 可继续、拒绝则不执行。

## S-06 任务通道（异步/定时）review 直接拒、不挂起

- **负责**：待分配
- **前置**：`MUAD_ADJUDICATION_MODE_TASK=ENFORCE`；后端对目标命令返回 `review`；准备触发该命令的 SKILL 任务。
- **步骤**：
  1. 创建并运行一次 SKILL 任务（异步或定时）。
  2. 观察任务终态与错误码。
- **期望**：
  - 任务**直接失败/拒执行**，错误码 `COMMAND_BLOCKED`；**不产生挂起等待**。
  - 审计 `adjudication_decision=review`（记录裁决，但处置为拒）。

## S-07 Run 前向：skill 后裸命令归 skill 域按 `effective_risk` 审

- **负责**：待分配
- **前置**：一个 `risk_level=high` 的 skill；chat Run 内先调用该 skill，再由 agent 发一条外部裸命令；`MODE_CHAT=OFF`（用于反证"裸命令被前向拉进 skill 域"）。
- **步骤**：
  1. 在 chat 中先调用 high skill。
  2. 同一 Run 内，agent 继续发一条外部裸命令。
  3. 查看该裸命令是否被审、归属域、以及 `run_record.effective_risk`。
- **期望**：
  - 调用 skill 后 `run_record.effective_risk=high`。
  - 其后裸命令**归 skill 域**（前向），按 high 走审核（即使 `MODE_CHAT=OFF` 也不被 chat 域放行）。
  - 审计该命令 `risk_level=high`。
  - skill **之前**的裸命令则归 chat 域、按 `MODE_CHAT=OFF` 放行（对照）。

## S-08 存量刷新 normal 免审；改回 high 下次执行生效

- **负责**：待分配
- **前置**：迁移后存量 skill 的 `risk_level` 均为 `normal`；`MODE_SKILL=HIGH_RISK_ONLY`；审核后端可用。
- **步骤**：
  1. 迁移后查看若干存量 skill 的 `risk_level`（Console 列表 / DB）。
  2. 对其中一个存量 skill 跑任务，确认免审执行。
  3. 在 Console 把该 skill 改为 `high`（保存），观察提示。
  4. 重新加载/新建执行该 skill，确认送审。
- **期望**：
  - 存量 skill 全部显示 `normal`（Q2），任务免审执行。
  - 改标成功提示含"下次执行生效"；审计记录改标（操作者/前后值）。
  - 改标**之后发起的执行**按 high 送审；**改标前已在跑/已下发**的执行不追溯。

## S-09 OBSERVE 域只记录不拦（含高危）+ heuristics 只记录

- **负责**：待分配
- **前置**：`MODE_SKILL=OBSERVE`；一个 high skill，且其命令会命中 heuristics（如 `rm -rf` 类）；后端返回 `block`。
- **步骤**：
  1. 用 high skill 跑任务。
  2. 观察命令是否执行、审计与指标。
- **期望**：
  - 命令**仍执行**（OBSERVE 不拦）。
  - 审计记录 `adjudication_decision=block`（**后端原始裁决**）与 `risk_level=high`；指标出现 `decision=execute_unreviewed`、`skip_reason=mode_observe`；启发式命中记入**审计诊断/日志**（heuristics 在 OBSERVE 下运行但只记录）。
  - `adjudication_decisions_total{risk_level="high",decision="execute_unreviewed"}` +1（触发高危未审告警）。

## S-10 全局 MODE=OFF 全放行 + 宽松档告警

- **负责**：待分配
- **前置**：全局 `MUAD_ADJUDICATION_MODE=OFF`（未配任何域档位）；high skill。
- **步骤**：
  1. 跑一次 high skill 任务与一次 chat 外部命令。
  2. 观察执行、Skip 原因与告警指标。
- **期望**：
  - 全部放行，审核后端不被调用。
  - 指标 `skip_reason=mode_off`；`adjudication_decisions_total{risk_level="high",decision="execute_unreviewed"}` 递增（OBSERVE/OFF 属宽松档，触发告警）。
  - 启动日志记录 effective 档位（OFF）作为配置审计（RULE-D9）。

## S-11 高危 skill 遇 `dev-unsafe` 拒绝执行

- **负责**：待分配
- **前置**：执行环境 `sandbox_mode=dev-unsafe`（或 disabled），`ENV=dev` 允许该模式；一个 high skill。
- **步骤**：
  1. 用 high skill 尝试执行。
  2. 用 normal skill 对照执行。
- **期望**：
  - high skill **被拒绝执行**（不回落宿主），错误明确指向"高危 skill 禁止非隔离执行"或 `SandboxUnavailable`。
  - normal skill 在 dev 下仍可按现有 `dev-unsafe` 行为执行（对照）。
  - 生产/无 bwrap 环境下 high skill 直接失败（不回落宿主）。

## S-12 建任务预扫：高危拒建 / normal 放行

- **负责**：待分配
- **前置**：`MODE_TASK=ENFORCE`；准备 high 与 normal 两个 skill，且 high skill 的命令会命中 heuristics（如 `rm -rf` 类）。
- **步骤**：
  1. 用 high skill 创建一个"命令命中启发式下限"的任务。
  2. 观察创建结果。
  3. 用 normal skill 创建同类任务。
  4. 置全局 `MODE=OFF` 后再创建 high 任务。
- **期望**：
  - high + 命中下限 → **创建被拒**（`TASK_COMMAND_BLOCKED`/等价提示），任务不落地；与运行期同档位判据（FEAT-09）。
  - ENFORCE 下 normal 命令**同样跑启发式下限**：命中即拒建；未命中放行创建、留运行期全审（task 域无 `HIGH_RISK_ONLY`，不存在"normal 免扫"）。
  - 全局 `OFF` → 放行创建（`skip_reason=mode_off`）。

## S-13 IM 询问-确认后执行 / 无交互端点直接拒

- **负责**：待分配
- **前置**：**依赖 im-gateway（他仓，本仓无 `apps/im-gateway`）就绪**；IM 通道（有确认交互的 bot，如企微/飞书）；high skill 或 high 窗口命令；后端返回 `review`。
- **步骤**：
  1. 在 IM 发起一条会被 `review` 的命令。
  2. 观察 bot 是否向用户发起询问。
  3. 用户**同意**，观察是否执行；另一次用户**拒绝**，观察是否终止。
  4. 若有"无确认交互"的端点，重复一次。
- **期望**：
  - 有交互：Run 挂起、bot 询问；同意 → 执行、拒绝 → 终止；审计 `decision=review`。
  - 无交互端点：**直接拒**（`COMMAND_BLOCKED`）并提示去 Web 操作。
  - 与 chat（S-05）、task（S-06）共同构成 FEAT-04 的三通道覆盖。

## S-14 全局 `MODE=OFF` 总闸压过域档位

- **负责**：待分配
- **前置**：全局 `MUAD_ADJUDICATION_MODE=OFF`，**同时显式** `MODE_SKILL=ENFORCE`。
- **步骤**：
  1. 用 high skill 跑任务、normal skill 跑任务。
  2. 在 chat 发一条外部命令。
- **期望**：
  - **全部放行（含 high）**，审核后端不被调用（总闸压过域 `ENFORCE`）。
  - 指标 `skip_reason=mode_off` + 高危未审告警。
  - 与 S-04（全局 `OBSERVE` **不压**域档位）对照：**只有全局 `OFF` 是总闸**（RULE-D1 / §4.3）。

## S-15 ENFORCE 域下 normal 命令照审

- **负责**：待分配
- **前置**：`MODE_SKILL=ENFORCE`；normal skill；后端对命令返回 allow 或 block。
- **步骤**：
  1. 用 normal skill 跑任务。
- **期望**：
  - normal skill 命令**被送审**（`ENFORCE` 审全部，不因 normal 免审）。
  - 审计/指标可见（`skip_reason=""`，真实送审）。
  - 与 S-02（`HIGH_RISK_ONLY` 下 normal 免审）对照。

---

## E-01 high skill 缺审核官 fail-closed（缺省拒）

- **负责**：待分配
- **前置**：不配置任何审核后端（或 MCP 无 `COMMAND_ADJUDICATOR` 角色）；`on_unavailable` 缺省 `FAIL_CLOSED`；high skill。
- **步骤**：
  1. 用 high skill 跑任务与 chat 命令各一次。
  2. 观察结果与错误码。
- **期望**：
  - high skill / high 窗口命令**被拒**（fail-closed），错误含 `COMMAND_ADJUDICATOR_UNAVAILABLE` 或等价。
  - 审计 `adjudication_decision=unavailable`、`risk_level=high`。
  - 不出现"无审核官就静默放行 high"。

## E-02 normal skill 缺审核官放行（未配置=不审）

- **负责**：待分配
- **前置**：同 E-01（无审核官）；normal skill；`MODE_SKILL=HIGH_RISK_ONLY`。
- **步骤**：
  1. 用 normal skill 跑任务。
- **期望**：
  - normal skill **正常执行**（未配置审核官=不审）。
  - 不报 `COMMAND_ADJUDICATOR_UNAVAILABLE`。

## E-03 `FAIL_OPEN` + high 放行并记录告警

- **负责**：待分配
- **前置**：无审核官；`on_unavailable=FAIL_OPEN`；high skill。
- **步骤**：
  1. 用 high skill 跑任务。
  2. 观察执行与指标。
- **期望**：
  - 命令**放行执行**（FAIL_OPEN）。
  - 审计 `adjudication_decision=unavailable`、`risk_level=high`（审计存**后端原始裁决**）；指标 `decision=execute_unreviewed` 递增（高危未审告警）。

## E-04 `HIGH_RISK_ONLY` 配到非 skill 域启动失败

- **负责**：待分配
- **前置**：设置 `MUAD_ADJUDICATION_MODE_CHAT=HIGH_RISK_ONLY`（或 TASK/EGRESS）。
- **步骤**：
  1. 重启 runtime/worker。
  2. 观察启动结果与日志。
- **期望**：
  - 启动**失败**，日志报配置错误（`HIGH_RISK_ONLY` 仅允许 skill 域）。
  - 不进入"带错误档位运行"的状态。

## E-05 旧快照缺 `risk_level`→high；未知档位→ENFORCE

- **负责**：待分配
- **前置**：构造一份旧版执行快照（`skills[]` 无 `risk_level`，`policy.adjudication` 无域档位或含未知档位值）。
- **步骤**：
  1. 用该旧快照执行任务。
  2. 观察风险判定与档位。
- **期望**：
  - 缺 `risk_level` 的 skill **按 high** 处理（fail-safe，送审）。
  - 缺域档位→继承全局 `MODE`；未知档位值→回落 `ENFORCE`。
  - 不因字段缺失而免审或崩溃。

## E-06 `intent_unknown`：chat 转人工 / 异步拒

- **负责**：待分配
- **前置**：构造命令文本无法提取/解析的场景（脚本内部动态构造等）。
- **步骤**：
  1. chat 通道触发该场景。
  2. 任务（异步/定时）通道触发该场景。
- **期望**：
  - chat：转人工（或提示无法自动判定，挂起等待）。
  - 异步/定时：直接拒（`COMMAND_BLOCKED` 或等价），不挂起。
  - 指标/审计可见 `skip_reason=intent_unknown`，且**不**被误归为 high（除 OBSERVE 记录外）。

## E-07 egress 档位仅配置位，不误拦其它域

- **负责**：待分配
- **前置**：`MUAD_ADJUDICATION_MODE_EGRESS` 设为任意合法值。
- **步骤**：
  1. 启动系统，跑一次 skill 与 chat 命令。
  2. 观察是否因 egress 档位误影响其它域。
- **期望**：
  - egress 档位被正确解析/冻结/校验，但**本期无 egress 工具**，不产生审核触发。
  - skill/chat/task 行为不受 egress 档位影响。

## E-08 skill 域 `intent_unknown`：chat 转人工 / task 拒

- **负责**：待分配
- **前置**：skill 执行时命令文本不可提取（脚本内部动态构造）。
- **步骤**：
  1. chat 内触发该 skill。
  2. 异步/定时任务内触发该 skill。
- **期望**：
  - chat → 转人工（挂起）；task → 直接拒（`COMMAND_BLOCKED`）。
  - 审计/指标 `skip_reason=intent_unknown`；**不误当 high 送审**（与"skill 风险缺失→high"正交）。

---

## B-01 `effective_risk` 只升不降（high 后调 normal 不回落）

- **负责**：待分配
- **前置**：同一 Run 内先调 high skill，再调 normal skill，之后发裸命令。
- **步骤**：
  1. 依次执行 high skill → normal skill → 裸命令。
  2. 每步查看 `run_record.effective_risk` 与该步的风险判定。
- **期望**：
  - 调用 high 后 `effective_risk=high`。
  - 调用 normal 后仍为 `high`（粘性，不回落）。
  - 其后裸命令按 high 审。

## B-02 旧 worker / 旧快照混跑安全降级

- **负责**：待分配
- **前置**：部署新 console/runtime 但保留一份旧 worker（不认 `risk_level`/域档位）。
- **步骤**：
  1. 用旧快照在新/旧 worker 各触发一次执行。
  2. 观察行为一致性。
- **期望**：
  - 旧 worker 不崩溃；缺字段按 fail-safe（skill 视为 high、档位继承/ENFORCE）。
  - 新旧路径均不产生"高危静默放行"。

## B-03 同 Run 内同命令 hash 复用裁决（A4）

- **负责**：待分配
- **前置**：同一 Run 内多次出现**完全相同**命令（`final_command_hash` 相同）。
- **步骤**：
  1. 触发相同命令两次。
  2. 观察审核后端调用次数与审计。
- **期望**：
  - 该原始命令**只送审一次**，后续复用裁决（不再调后端）。
  - 审计对两次执行均可见裁决结果。

## B-04 嵌套/混合 skill 取最高 risk

- **负责**：待分配
- **前置**：Run 内嵌套调用 normal skill 与 high skill（含子任务）。
- **步骤**：
  1. 先 normal 后 high（及反向）各跑一次。
  2. 查看 `effective_risk` 与子任务风险。
- **期望**：
  - `effective_risk` 取**最高** risk，只升不降（两种顺序最终都到 high）。
  - 子任务快照继承父 Run 的风险上下文（不降级）。

## B-05 非法 risk 值写入被拒

- **负责**：待分配
- **前置**：Console 导入/编辑接口或 DB 层。
- **步骤**：
  1. 通过 API 提交 `risk_level=medium`（非法值）。
  2. 观察响应。
- **期望**：
  - 后端返回 `400`（参数错误），不写入非法值。
  - 前端选择项只提供 high/normal，正常路径无法提交非法值。

## B-06 同 Run normal+high 混合后，前向命令都按 high

- **负责**：待分配
- **前置**：Run 内同时存在 normal 与 high skill，`MODE_SKILL=HIGH_RISK_ONLY`。
- **步骤**：
  1. 先 normal skill，再 high skill，再发旁路裸命令。
  2. 观察每步是否送审。
- **期望**：
  - normal 阶段裸命令（若已进 skill 窗口）按当时 `effective_risk=normal` 处置。
  - 一旦 high 被调用，其后所有前向命令按 high 送审（不因后续 normal 而下调）。

## B-07 Run 已 high × `MODE_SKILL=OFF`：仍强制送审

- **负责**：待分配
- **前置**：`MODE_SKILL=OFF`；Run 已调用 high skill（`effective_risk=high`）；其后发一条外部裸命令。
- **步骤**：
  1. 先调用 high skill，再在同一 Run 内发外部裸命令。
  2. 观察裸命令是否被审。
- **期望**：
  - 裸命令**仍被强制送审**（域 `OFF` 跳过不了，A1），审后按 `ENFORCE` 姿态处置。
  - `run_record.effective_risk=high`。
  - 对照：无 high（`effective_risk` 为空）时，`MODE_SKILL=OFF` 的域内命令放行（域 OFF 自身行为，区别于 S-10 的全局 OFF）。

---

## 场景编写约定

- 一个场景只验证一个可理解的目标；步骤按真实操作顺序编号。
- 期望写"用户/系统可观察的结果"（错误码、审计行、指标标签、DB 列、UI 提示），不写内部函数名。
- “观察位置”沿用文首统一约定；涉及 DB 的用只读查询核对，不改生产数据。
- 场景不生成 manifest、不登记执行结果、不阻断 `task finish` / `task archive`；机器回归放 Task 的 `### Tests`，E2E 与全量回归留 CI。
