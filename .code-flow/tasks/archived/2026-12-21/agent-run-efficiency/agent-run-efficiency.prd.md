# PRD Agent 长任务重复执行与长时间静默治理

## 1. 文档控制

PRD-20261221-02 · 2026-12-22 · v0.11 · 待复核

### 修订历史

| 版本 | 日期 | 作者 | 变更描述 |
|------|------|------|---------|
| v0.1 | 2026-12-21 | Agent | 基于 76 份 Run 导出与用户对话记录整理问题事实、需求与待确认项 |
| v0.2 | 2026-12-21 | Agent | 按“最优设计、不过度设计、复用封装、无兼容改造、不增 DB IO、性能不降”收紧范围：保留配置侧与 `incident-auto-response` 单 Skill 侧修复，移除通用进度框架、草稿隔离改造、重复调用守卫、新增监控表等平台大改 |
| v0.3 | 2026-12-22 | Agent | 核实生产配置（rev16/17/18、Agent `runtime_config={}`、冻结快照）并修正归因（配置已到上限且已生效，重复读/降级仍复现）；补充 `SKILL_DATA_DIR` 数据域作用域不一致/伪隔离/跨 Skill 共享设计缺陷与规范修订（FEAT-04）；补充密钥合规缺口（FEAT-05）；更新重复读治理、可观测性与开放问题；移除“配置调整可解决”的错误验收 |
| v0.4 | 2026-12-22 | Agent | 按产品口径更正密钥策略：Skill 自带业务密钥支持上传/保存/读取，不限制脱敏，不视为缺陷（FEAT-05 改为 Skill 配置/密钥上传支持；规范范围需修订）；新增 2.3 问题台账（全部问题事实→举措→建议→优先级）；同步 NFR/开放问题/规范约束与回归用例 |
| v0.5 | 2026-12-22 | Agent | 问题台账每条补齐“原因 + 修改建议”两列并完成覆盖核对（P-01~P-31，新增 P-30 有效预算来源核对、P-31 输出 writer 其他同步写路径）；深度分析并纳入 Skill 输出收尾登记链（collect_outputs→registrar→Artifact Store）的重复哈希/整文件入内存/事件循环阻塞/长事务问题（新增 FEAT-07、P-27~P-29），记录共享 RWX PVC 与子进程数据面约束（P-28） |
| v0.6 | 2026-12-22 | Agent | P-30 经生产库核实关闭：有效执行预算来自 `control.platform_setting` 的 `agent` 分组（rev16/17/18 一致：1500/2000/4800000/3/5），与 Agent `runtime_config={}` 及 `compaction` 分组无覆盖关系；同步 2.1 配置事实 |
| v0.7 | 2026-12-22 | Agent | 吸收 opencode 设计评审：确认并修正 FEAT-01 主因（`fit_history` 填充顺序 older 先于 working 导致当前 Run 工作集被历史挤掉；撤销 RunReadLedger 可见性短路与“degraded 19 次/重复读归零”口径）；修正 review 计数/发现项语义、FEAT-05 密钥扫描代码改动面与全局脱敏边界、S-09 trust 冲突并放弃 outputs/deliverables 物理统一（P-19）、FEAT-04 改裁剪版（保留 skill-drafts/draft-tests/.draft-activity 原位，隐藏并由共享解析器拒绝，仅正式 Skill 数据域新增 `<PRIVATE_ROOT>/<tenant>/<user>/<agent>/skills/<skill_key>/data`）、FEAT-07 流式登记顺序/清理/查询口径；修正导出 `partial` 是有意命名、行分页语义、取消事实缺失（context_builder 丢弃未完成工具调用）、Spec 规则号与规范过时描述；新增 P-32~P-36 |
| v0.8 | 2026-12-22 | Agent | 吸收第二轮深度评审：修正 Run 结果基线（63/8/5）；FEAT-01 根因归属降级为待验证（842/974 集中 5 Run、427 次重复发生在无降级 Run、a64b2da8 重读早于首次降级记录），补充多指标验证；FEAT-04 正式 Skill 数据域移到 `WORKSPACE_ROOT` 内、`agent_root` 外的独立私有根（旧镜像/回滚不可见）+ 部署排空 + JS RULE-020 不授共享数据；FEAT-05 同步 self-skill-review SS-R012（保留内部地址检查、业务密钥不报错）；FEAT-07 修复提交不确定误删风险（幂等重试/不确定保留+孤儿清理+故障注入）；FEAT-02 两分钟目标改为实测门槛；FEAT-06 不以固定轨迹回放验证实际调用次数；新增 P-37~P-42 |
| v0.9 | 2026-12-22 | Agent | 吸收 GPT 第三轮静态复核：① 最终孤儿清理增加在途登记协调（PostgreSQL session advisory lock，按 tenant+storage_key）、DB 查询失败/提交状态无法确认跳过、register/save(bytes)/append_artifact 统一 outbound 发布协议与清理覆盖、E-02 增加清理与提交并发故障注入；② PRIVATE_ROOT 表述统一为“位于 WORKSPACE_ROOT 内、agent_root 外”，迁移发布顺序改为排空旧 Runtime/Worker → 确认归属并备份 → 迁移并校验 → 部署新版本 → 冒烟 → 恢复业务执行；③ review 无进展区分最近一次检查结果与历史最佳进展（revision+errors+warnings+findings 摘要），同 revision+同摘要第二次直接停止并补检查点恢复测试；④ NFR-REL-01 统一取消/中断保证边界；⑤ 优先级同步四方向分批（FEAT-02/05 P1、FEAT-07 P0、FEAT-06 随对应功能交付）；新增 P-43~P-47 |
| v0.10 | 2026-12-22 | Agent | 吸收 GPT 第四轮性能防退化复核：① 最终孤儿清理改为独立低频率 leader-only 有界节拍（单轮文件数/时间预算、确定性分片轮转+内存游标、批量 Artifact 查询禁止逐文件查询、仅疑似孤儿 try-lock+持锁二次核实、复用 LeaderElector/leader_lease 互斥、最多一条连接且不挤占业务连接池）；② 输出登记锁开销约束：`stage_stream` 完成且校验通过后才加锁，加锁/短事务/解锁复用同一物理连接且禁止同时占两条连接，预查重命中直接返回零读且不加锁；补充小文件批量/高并发 P50/P95 对比；③ PRIVATE_ROOT 用量统计与 agent_root 合并为单次多根遍历、共享 file_count/file_limit 预算，禁止每 Skill 单独全量扫描，验证迁移后旧数据保留的配额双副本口径；④ 新增性能防退化验收矩阵与 NFR-PERF-08~10（P95 退化 >5% 为初步预警线），新增 P-48~P-51、RISK-11 |
| v0.11 | 2026-12-22 | Agent | 按产品确认撤销 FEAT-04 按 `skill_key` 强制隔离与 `PRIVATE_ROOT`：保留现有 `tenant+user+agent` 共享 `data/`（同 Agent 所有正式 Python Skill/会话/定时任务共享，不同 Agent 隔离；跨 Agent 共享另立评估），取消私有根、双目录配额/TTL 扫描、历史迁移、排空发布与回滚数据切换；保留草稿隔离、JS 离线隔离与 outputs/deliverables 隔离，补充共享数据文件命名/原子写/并发约定；新增 NFR-REG-01 既有能力防回归与 B-07～B-16 回归场景；明确共享文件版本变化后的重读有效、取消事实仅按 CANCEL/中断判定不误伤异步在途/迟到结果、共享业务密钥可见范围与长期数据 TTL 单列评估；问题台账新增 P-52～P-58 |

---

## 2. 背景与目标

### 2.1 问题陈述

用户反馈“Claw 太蠢、好像在重复执行某些动作”。对 `/Users/jahan/Downloads/run` 下全部 **76 份 Run 导出**（同一会话 `cc08b0cc-...`，用户孟翔，2026-12-04 ～ 12-21）的分析，并经生产数据库核对配置与冻结快照后确认：重复动作真实存在，集中在少数超长 Run，且**在上下文配置调到允许上限后仍然复现**。

**全量事实：**

- 76 个 Run：导出目录标注 51 succeeded / 12 partial / 8 cancelled / 5 failed；按导出 `execution.outcome` 复核为 **63 SUCCEEDED / 8 CANCELLED / 5 FAILED**（此前 61/8/7 笔误已更正）。**`partial` 是 `export_filename_status` 的有意命名**（SUCCEEDED 但存在失败节点时避免文件名谎称 succeeded，`execution_export_service.py:30-36`，测试 `test_execution_export_api.py:224-243`），不是口径缺陷，不改。第二轮复核：842/974 次重复集中 5 Run、427 次在无 degraded Run、546/567 degraded 同时丢组、`a64b2da8` 重读早于首次降级记录（详见下方第二轮评审复核）。
- 3851 次工具调用：`execute` 2369、`read_skill_resource` 446、`skill_draft` 414、`search_skill_resource` 160、`read_attachment` 138。
- 同 Run 内完全相同参数的额外重复调用 974 次（23 个 Run）；按工具拆：`read_skill_resource` 340、`execute` 246、`skill_draft` 211、`read_workspace_file` 52、`read_attachment` 41、`current_time` 40、`search_skills` 28、`search_skill_resource` 13、`search_attachment` 2、`list_attachments` 1。
- `CONTEXT_COMPACTED` 共 3478 个事件：`budget` 层 fired 3475 次（其中 **262 次为 `groups=0, bytes_saved=0` 的 marker-only**，真正丢组 3192 次），含 degraded tool result 的事件 **567 次**（共 632 个 degraded groups）；`summary` 层在 **64 个 Run 中各触发 1 次**（每次压缩 19–51 组、89–229KB 材料）。
- 累计模型输入 311,720,597 tokens、输出 2,571,436 tokens。
- 最近阶段（2026-12-21 17:14 ～ 23:10 本地时间）37 个 Run：导出 outcome 为 29 SUCCEEDED / 7 CANCELLED / 1 FAILED；合计 224.9 分钟、1133 次模型调用、1085 次工具、1.02 亿输入 token。

**第二轮评审复核（2026-12-22，opencode/导出复核）：**

- 结果计数按导出 `execution.outcome` 为 **63 succeeded / 8 cancelled / 5 failed**（非 61/8/7）。
- 974 次同参数额外重复中 **842 次集中在 5 个 Run**（`10d13a36` 247、`7aa2d2dd` 168、`a24a37e9` 163、`ad178d17` 136、`4eba7489` 128）；**427 次重复调用所在 Run 没有任何 degraded_groups 记录**；567 个 degraded 事件中 **546 个同时发生丢组**。
- `a64b2da8` 时间线：`23228` 读 `push_entry.py` → `23234` 读 `run.py` → `23240` 再读 `push_entry.py` → `23246` 再读 `run.py` → `23247` 才首次记录 `push_entry.py` 降级；**重复读发生在首次降级记录之前**，期间有丢组但当前记录无法确认具体丢失哪条结果。
- 结论：`fit_history` 先填 `older` 后填 `working` 是**已确认的机制缺陷**，但“上下文降级是重复读的主因”**尚未被现有统计证明**；`fit_history` 优先级修复保留，但必须同时验证工作集保留率、实际重复读取率、Token 消耗和任务完成率（固定轨迹回放不能验证实际调用次数下降）。

**生产配置事实（已核实，2026-12-22）：**

- `control.platform_setting`（tenant `default`）：
  - rev16（2026-12-18 03:01 UTC）与 rev17（2026-12-18 16:55 UTC）：`history_budget_tokens=251904`、`persist_threshold_bytes=8192`、`summary.enabled=true`；
  - rev18（2026-12-21 10:21:31 UTC，本地 18:21:31）：**仅把 `persist_threshold_bytes` 从 8192 改为 32768**，其余不变。
- `control.agent_definition.runtime_config_json`：`mssclaw`（`29bea5cf-…`）与 `mssclaw-proxy`（`14da2bc4-…`）均为 `{}`，**没有任何 Agent 级 compaction 或执行预算覆盖**（Agent 页面也不暴露 `runtime_config` 编辑，形成排障盲区，见台账 P-22）。
- `control.platform_setting` 的 `agent` 分组（rev16/rev17/rev18 一致）：`max_turns=1500`、`max_tool_calls=2000`、`deadline_ms=4800000`、`max_model_retries=3`、`max_identical_failures=5`；导出 `effective_budget` 与最新 Run（`e12e78cc`/`9e52a574`/`a64b2da8`）冻结 policy 字段逐项一致，来源已闭环（P-30 已关闭）。
- `runtime.runtime_snapshot.policy_json.compaction` 冻结值核验：`a64b2da8`（15:08 UTC）、`1f9b13ab`（14:44 UTC）、`0446d3b4`（11:11 UTC）等 rev18 之后的 Run 均冻结 `history_budget_tokens=251904 / persist_threshold_bytes=32768 / summary enabled`；保存 rev18 时仍在执行的 `63a9f076` 冻结旧值 8192。
- 生效方式是**新 Run**：同一会话 `cc08b0cc` 中 rev18 之后的新 Run 已拿到 32768，不需要新建会话。
- `251904` 已是平台允许上限（`model_context_window_min_tokens=256000 - 4096`）。
- 导出/报告把 `effective_budget.history_budget_tokens` 脱敏为 `***`（键名含 `token` 被敏感键规则匹配），无法从导出直接核验冻结预算，需修脱敏白名单。

**rev18 之后 32 个 Run 仍然复现（配置已生效、机制未解决）：**

| Run | 工具数 | 压缩次数 | degraded groups | 同参数额外重复 | 说明 |
|---|---|---|---|---|---|
| `0446d3b4` | 185 | 186 | 31 | 24 | `skill_draft read SKILL.md` 被 degraded 12 次，`scripts/run.py` 5 次 |
| `1f9b13ab` | 32 | 32 | 21 | 2 | 实际 `read_attachment` 共 6 次（对 `a8c9a180…` 5 次，offset/limit 各不相同）；“19 次 degraded”是同一 label 在后续请求被反复重算降级的**事件计数**（重复记，不是 19 次重读） |
| `a64b2da8` | 17 | 18 | 11 | 10 | 仅 17 次工具就反复读 `push_entry.py`(7)/`run.py`(5)；8 个含 degraded 的压缩事件 / 11 degraded groups；主因是本轮 working 被 older 历史挤出（见归因 1） |
| `0098d508` | 0 | 1 | 0 | 0 | 36 秒、零工具、用户说“先别干活”，第一请求仍触发 summary，压掉 108KB |

> **口径修正（v0.7，opencode 核验）**：`degraded groups`/`degraded 事件` 是**每请求重算 `fit_history` 的累计事件口径**；同一组结果可能连续多轮被降级并重复记录（如 `1f9b13ab` 同一 `read_attachment` 的 label 在后续请求重复出现 19 次），不能当成重读次数或唯一结果数。导出/回归必须同时区分“每请求事件数”与“按 tool_call_id/资源版本去重的唯一结果数”（design 增补 additive `degraded_call_ids`）。

**关键失败/异常 Run：**

| Run | 时间与结果 | 可核验事实 |
|---|---|---|
| `4eba7489` | 17:14 本地，22m，RUN_NO_PROGRESS | 222 轮 / 237 工具 / 222 次压缩 / 46 次 degraded；126 次 `skill_draft read`，两个 `SKILL.md` 分别读 39/37 次；同一 revision 6 被 `self-skill-review` 连续检查多次，发现项不变，最终 5 次同类失败触发 NO_PROGRESS |
| `63a9f076` | 17:58 本地，66.8m，用户取消 | 411 轮 / 409 工具 / 410 次压缩 / 54 次 degraded / 3726 万输入 token；407 次 `execute`；反复跑 8 月事件/情报/计划；多处跨草稿 `cp`/探测 `draft-tests` |
| `0446d3b4` | 19:11 本地，18.9m，用户取消 | 186 轮 / 185 工具 / 186 次压缩 / 31 次 degraded；54 次 `skill_draft` + 128 次 `execute`，实际脚本运行仅 4 次；大量轮次用于逐行读改代码、研究草稿沙箱隔离和搬文件 |
| `bd9308ff` | 19:30 本地，7.9m，用户取消 | 16 轮 / 14 工具；最后全量 `execute` 挂起 318s 无进度输出，用户取消；期间用 `target=workspace` 列出并复制 `draft-tests` 下其他草稿数据 |
| `7639d374` | 19:48 本地，6.4m，用户取消 | 3 轮 / 1 个完成工具；先清缓存再启动全量 `run.py`，挂起 358s 无输出，用户取消 |
| `d11e3d6b` | 19:57 本地，10.1m，用户取消 | 用户问“为什么这么久”；Agent 仍在 `/usr/bin/time` 失败后启动全量脚本，挂起 581s，用户取消 |
| `bb045961` | 20:07 本地，10.9m，用户取消 | 用户问“你告诉我为啥这次又这么久”；Agent 仍启动全量脚本，挂起 627s，用户取消 |
| `54bf2d9e` | 21:11 本地，13.9m，用户取消 | 全量 `auto` 工具调用（模型传 `timeout_sec=1800`）挂起 809s 无进度，用户取消 |
| `9dfc7448` | 21:41 本地，15.6m，目录标注 partial（outcome=SUCCEEDED） | 单次全量 `execute`（模型传 `timeout_sec=900`）触发 `SANDBOX_TIMEOUT`；已产出结果仅为 partial |
| `6b090e9e` | 22:02 本地，14.6m，succeeded | 冷缓存全量 85 个指标逐条实时查询，总耗时 813s（平均约 9.6s/条）；token 已复用、情报结果未缓存 |
| `ad178d17` | 14:49 本地，51.7m，用户取消 | 882 轮 / 901 工具 / 882 次压缩 / 189 次 degraded / 8119 万输入 token；`read_workspace_file(probe_ev/mssw.py)` 51 次、`cat` 30 次 |
| 更早的 `10d13a36` / `7aa2d2dd` / `a24a37e9` | 12-05 ～ 12-08 / 12-21 凌晨 | 长轮次后 BUDGET/TOOL_FAILURE/NO_PROGRESS；单份 `api_config.json` 被读 104 次、`fetch.py` 54 次；442 轮、37.8m 的 `a24a37e9` 读同一份 rules.md 39 次；期间模型把 `TI_API_KEY` 写进 `execute` 命令，并读取草稿包 `config/ti_source.json` |

**归因层级（v0.7 修订）：**

1. **上下文填充顺序缺陷（已确认）+ 降级/占位重读环路（候选放大因素，因果待验证）**：历史预算已自 12-18 起为上限 251904，但长会话里每轮请求仍会重算 `fit_history`（`compactor.py:445-450` **先填 `older` 历史区到预算用完，再填 `working` 当前 Run 区**），旧历史可能把当前 Run 刚读到的工具结果挤出/降级；降级占位“需要细节时用原参数重新读取”可能诱导重读。**但现有统计不足以证明降级是重复读主因**：974 次重复 842 次集中 5 个 Run、427 次发生在无 degraded 的 Run、`a64b2da8` 重复读早于首次降级记录且无法确认丢的是哪些结果；`fit_history` working 优先保留作为修复方向，同时必须验证工作集保留率、实际重复读率、Token 消耗、任务完成率（固定轨迹回放不能验证实际调用次数下降）。**撤销 RunReadLedger 读取版本短路**（`AgentRunner._compacted` 共享入口无可见性接缝、降级/外置/预览状态无法按 call_id 区分、主循环分支不命中）。`read_skill_resource` 属内容投递工具，贡献最多重复调用（340/974），说明外置阈值不是主因；`skill_draft read` 无分段参数且外置引用无 `read_attachment` 提示仍是真实 UX 缺陷（预览固定上限 `PREVIEW_CAP_BYTES=8KB/4`，与阈值 32768 无关）。
2. **会话级历史饱和（背景放大器）**：76 个 Run 同属一个会话。每个新 Run 的第一请求都要对继承的历史做一次摘要（64 个 Run 各 1 次，19–51 组 / 89–229KB）；零工具 Run 也压掉 108KB。摘要是模型生成的 lossy 压缩，历史里的文件内容、规则、上一步结论消失，模型随之重读。
3. **Skill/草稿数据目录（`SKILL_DATA_DIR`）作用域设计不一致（平台设计问题）**：
   - 正式 Skill：`SKILL_DATA_DIR=/workspace/data` = `<tenant>/<user>/<agent>/data`，**同一 user+agent 下所有 Skill、所有 Run、所有并发执行共享**；MSS 一个 Agent 下已有 40 个 Skill，`cache/config/logs` 等文件名天生冲突，且并发执行之间没有互斥（workspace 租约按 `execution_id` 建，可并存）。
   - 草稿测试：`SKILL_DATA_DIR` 来自 `<workspace>/draft-tests/<draft_id>/data`，**按 draft_id 隔离**；与正式执行的 user+agent 共享口径不一致——草稿测试无法复现正式跨 Skill 行为，Agent 被迫手工 `cp`/探测。
   - 伪隔离：正式 Skill 沙箱与 `execute target=workspace` 都把整个 `<tenant>/<user>/<agent>` workspace 根挂到 `/workspace`（`bwrap.py` bind `workspace_dir`），因此 `draft-tests/<其他草稿>/data` 对其可读可写；导出中 Agent 正是通过 `target=workspace` 列出/复制其他草稿数据，规范声称的“草稿测试数据隔离”只在 `target=draft` 单条路径成立。
   - 数据域混放：`draft-tests/` 位于 workspace 树内，与正式数据共用配额与 TTL，靠 `.draft-activity` 标记文件保活（**该标记保留，v0.7 不再要求迁移/移除**）；`SKILL_OUTPUT_DIR` 在正式 Skill 是 `outputs/{execution_id}`、Workspace Shell 是 `deliverables/{execution_id}`——v0.7 复核后**不做物理统一**（workspace shell 的 `execution_id` 是 `skill-<32hex>`，会撞 `SkillOutputTrust` 的受管白名单并把合法交付拒成 `SKILL_OUTPUT_UNTRUSTED`；Worker Task 的 `origin=WORKSPACE|SKILL` 也依赖该区分），作为有意契约保留并记录。
4. **长时间阻塞 `execute` 无细粒度进度 + 超时由模型自选 + 取消事实缺失**：网关已有阶段计时（按 `im.progress_interval_sec` 默认写“执行中 mm:ss”到可见正文）、企微 10 分钟流式上限已有 `reply_window_handoff` 转后台持久投递、`/stop` 已有取消探测与进程组 killpg；缺的是脚本内部“阶段/当前/总数/已用/缓存命中”的进度上行通道。`9dfc7448` 的 900s 不是平台固定上限：是模型在 `execute(timeout_sec=…)` 传入（平台按 Run `deadline_ms=4,800,000` 夹紧），`54bf2d9e` 传的是 1800。冷情报查询 85 条串行约 813s，属于 Skill 脚本实现。**取消事实缺失**：`context_builder._tool_pair_results/_tool_exchange` 只回放有配对 `TOOL_CALL` 结果的调用，没有结果的 assistant tool_calls 整轮被丢弃，取消后的下一 Run 看不到“已取消/结果未知”事实（需在该处补具体合成 TOOL 事实与测试）。
5. **Agent/模型行为**：把缓存命中 19s/45s 误承诺为“15 秒”；用户明确问“为什么这么久/只解释”时仍启动全量脚本；未修改草稿反复 review（且 `_review_progress` 第 1 次只登记、阈值 5 时第 6 次才触发；只比较 errors 数量不比较 findings/warnings）；186 轮逐行编辑未收敛；主动删缓存后跑全量。上下文丢失会放大这些问题，但指令遵循与进度沟通本身也需约束。
6. **密钥产品口径（v0.4 更正，v0.7 补代码现实）**：`a24a37e9` 中模型把 `TI_API_KEY` 写进 `execute` 命令；`assistant.turn` 把 tool_calls 参数原样写入 CanonicalEvent；草稿包 `config/ti_source.json` 存密钥。**按产品决定：Skill 自带的业务配置/密钥支持随 Skill 包、草稿、`SKILL_DATA_DIR` 上传、保存与读取，平台不要求脱敏、不拦截、不限制**；这不是缺陷，不新增密钥注入通道。**但当前代码并非只改 Spec 即可**：`console-platform/.../skill_validator.py` 的 `_scan_secrets` 在 `validated_package`（导入/新版本）与 `review_package`（草稿 review/submit）中会以 `SECRET_DETECTED`/`SECRET_SCAN` 拒绝，必须移除并同步 UI/测试/规范。仅平台自身 Owner 凭据（模型/Bot/MCP/用户凭据）继续遵守既有 secret 规范（`RULE-secret-001` 与 `RULE-001` 都要修订范围，且 `harness-secret.md:33` 的“无密钥扫描”已过时）；平台全局日志/事件/导出仍按既有 redaction 打码，Skill 文件上传/保存/读取/执行原样不限制。
7. **非主因/已澄清**：
   - “结果外置阈值 8192 使 12–20KB 源码只剩 4KB preview”不成立：预览头尾各固定最多 2KB，阈值 32768 只让 8–32KB 结果内联；主因见第 1 条。
   - “900s 沙箱超时上限”不成立：模型自选 `timeout_sec`，Run 策略 deadline 为 80 分钟；`draft_shell` 缺省 60s。
   - “企微 10 分钟上限/取消未实现”不成立：已有 handoff 与 killpg；问题在缺细粒度进度和“取消后下一 Run 的上下文事实”。
   - “草稿隔离本身需要取消”不成立：隔离方向正确，问题是作用域不一致、伪隔离与正式共享过宽；应收敛为统一数据域契约。
   - 上游平台旧鉴权/权限错误（MSSP 9002、`SKILL_NOT_EFFECTIVE`、`SCHEMA_INVALID`、`COMMON_VALIDATION_ERROR`）为次因。

**已生效配置与结论：**

- rev16/rev17 已将历史预算设为上限 251904；rev18 仅调整外置阈值 32768。
- 配置线已关闭：不存在“再调大预算/阈值即可解决”的空间；后续需求聚焦重复读机制修复、Skill 改造、数据域设计与可观测性。

### 2.2 目标与价值

| 维度 | 内容 |
|------|------|
| **核心目标** | 用最小必要机制消除重复读取/重复执行与长时间静默：打断“驱逐/降级→重读”闭环；**保留用户现有共享业务数据能力**，草稿/JS/输出隔离不变，补文件命名与并发写规范；`incident-auto-response` 单 Skill 冷查询并发与 ETA/指令遵循；支持 Skill 自带密钥/配置上传且不加限制；不新增表/迁移/事件写库。 |
| **预期价值** | 同样一次“8 月事件 → 情报 → 计划”从数十分钟/一小时缩短到可接受时长；减少无效 token 消耗（当前 76 个 Run 已消耗 3.1 亿输入 token）；**保持企业信息/事件/情报/卡片等多 Skill 共享数据协作不回归**，同时消除逐 Skill 重复查询/搬运与数据迁移/双目录扫描开销；减少用户反复 `/stop` 和重复发问；不引入平台新的数据库写入或兼容层。 |

**最优设计结论（v0.4 修订）：**

1. **配置线关闭**：`history_budget_tokens=251904` 自 rev16 起已是上限，`persist_threshold_bytes=32768` 自 rev18 起生效，无 Agent 覆盖；不再调整数值，也不把“重新配置/新会话验证”作为交付。
2. **上下文机制修复用最小闭环（v0.8 修订）**：不新增进度/压缩/读取缓存框架；修正 `fit_history` 填充顺序（**先 `working` 当前 Run，再 `older` 历史**，保护 pinned/head/当前完整轮；无新表/配置/runner seam），保留降级可见；**把根因归因降级为“已确认填充顺序缺陷 + 待验证重复读因果”**，用工作集保留率/实际重复读率/Token/完成率多指标验证，不用固定轨迹回放宣称调用次数下降；`skill_draft read` 纯文本行分页 + 外置引用 `read_attachment` 指引 + 占位文案改写；review 以 revision+findings 摘要判定第二次相同即停；修复导出脱敏与“事件/去重结果”统计口径。撤销 `RunReadLedger` 可见性短路。
3. **Skill 侧保持最小改动**：`incident-auto-response` 单 Skill 内嵌事件→情报→计划；85 条情报查询改为有限并发并复用现有 token 获取/重试/12004 处理；不缓存情报结果；不拆分平台进度框架；长调用进度如并发后仍不可接受再另行评估。
4. **工作区与数据管理（v0.11 纠正：保留共享）**：正式 Python Skill 继续共享现有 `<tenant>/<user>/<agent>/data`（同用户同 Agent 的所有正式 Skill、会话、定时任务共享；不同 Agent 仍隔离；跨 Agent 共享另行评估）；**撤销 `PRIVATE_ROOT`、按 `skill_key` 隔离、双目录配额/TTL 扫描、历史数据迁移、发布排空与回滚数据切换**。草稿 `skill-drafts/`、`draft-tests/<draft_id>/data`、`.draft-activity` 原位隔离保留；workspace shell/宿主工具不得访问或拒绝 `skill-drafts`/`draft-tests`（含 symlink 解析目标），正式 Python Skill 保留共享 `data/` 访问但不暴露草稿目录；**JavaScript（offline）入口遵守 `harness-skill#RULE-020`：temp isolated workspace、断网、无 platform/egress，不挂共享工作区/技能数据**；outputs/deliverables 按执行隔离不变；同 Agent 共享数据采用命名规范（业务数据可跨 Skill 共享、Skill 自身缓存用独立子目录）、原子写与按需并发控制；不改变现有用户数据 TTL/生命周期（长期业务数据持久化、草稿调试读正式数据、跨 Agent 共享、共享业务密钥可见范围另行评估）。
5. **行为约束用 Skill/提示词**：用户明确“不执行/只解释”时不调用长工具；长任务启动前报告真实预计（实时指标数 × 单条耗时）；`/stop` 取消沿用现有机制，并补取消回执与 `context_builder` 合成“已取消/结果未知”事实；**取消事实只在有 CANCEL/明确执行中断事实时生成，后台异步仍在执行/结果延迟到达/用户明确要求继续时保持等待/接收真实结果/继续，不得仅凭缺少 TOOL_CALL 结果认定已取消**。
6. **Skill 业务密钥不设限且是代码改动（v0.8 补 self-skill-review）**：支持密钥随 Skill 包/草稿/`SKILL_DATA_DIR` 上传、保存、读取、执行（移除平台 `skill_validator._scan_secrets`/`SECRET_SCAN`/`SECRET_DETECTED` 拒绝与测试/UI/规范）；**同步修订内置 `skills/self-skill-review` 的 SS-R012：保留内部地址/硬编码内部 URL 独立检查，移除/放宽“硬编码业务凭据”报错（否则平台通过后 self-skill-review 仍报错导致 Agent 反复改配置）并更新 `references/rules.md`、`SKILL.md`、`tests/skills/self_skill_review` fixtures**；平台全局日志/事件/导出仍按既有全局脱敏；修订 `secret/harness-secret` 两条规则及过时描述，明确只管平台 Owner 凭据。
7. **可观测修复最小化**：修复导出脱敏误伤（`history_budget_tokens`）；压缩统计区分丢组/marker/degraded/summary；不新增表、迁移、事件流或监控写入。
8. **输出收尾登记流式化复用既有原语（v0.8 修订提交不确定/孤儿）**：`open_file_no_follow` 从受信根打开 → `to_thread` `stage_stream` 单次校验 → 发布唯一 storage_key（`publish_staged`，文件先于行）→ 短事务查重+插入/提交；**提交结果不确定时不得因新事务查询不到行就删除已发布最终文件**（原 `verify_artifacts_committed` 查询存在“原 COMMIT 仍在处理、新事务暂时查不到、删文件后原 COMMIT 成功”竞态）——改为有限次幂等重试同一 artifact_id 插入/按 id 核实，仍未确定则保留文件并记录孤儿告警；**新增/扩展最终文件孤儿清理（现行 `cleanup_staged` 只清 `.staging`）**并补充故障注入测试（提交在飞后成功、发布后落行前崩溃）；失败/冲突清理自己的 key/staged；预查重多一次既有索引查询（NFR 如实写）；`deliver_artifact(path)` 本就 to_thread、仅 `FinalMediaRegistrar` 同步移入；重复登记零读仅对已有 checksum 的 `OutputFile`；不新增表/配置/发布原语；共享 PVC 跨卷一次读+一次写、实测基线、不加复杂调度。
9. **既有能力防回归原则（v0.11，NFR-REG-01）**：性能优化不得擅自收缩用户现有数据访问能力、业务协作能力及合法工具使用能力；除需求明确声明的数据隔离（草稿/JS/输出）、凭据策略与停止策略变化外，普通对话、跨轮上下文、定时任务、异步执行、Worker、附件/图片/ZIP/导出/IM 交付等既有契约保持。涉及共享底层组件（`OutputArtifactWriter`、`WorkspaceStore`、`failure`、`context_builder` 等）的修改必须覆盖全部调用方回归；第一批执行效率与第二批输出可靠性独立验收，避免底层变更叠加后难定位。

**成功指标（修订版）：**

| 指标 | 当前值 | 目标值 | 衡量方式 |
|------|--------|--------|----------|
| 本轮工作集被历史挤掉（已确认机制缺陷；重复读因果待验证） | `a64b2da8` 17 工具 10 次重复/11 degraded groups；`0446d3b4` 24 次重复；`fit_history` 先填 `older` 再填 `working`；**但 974 次重复中 842 次集中 5 Run、427 次发生在无降级 Run、`a64b2da8` 重读早于首次降级记录** | `fit_history` 先填 `working` 再填 `older`；验收同时看工作集保留率、实际重复读率、Token 消耗、任务完成率；不以固定轨迹回放宣称调用次数下降 | 合成/结构单测 + 真实场景/人工 A-B 指标对比；现有工具参数去重统计；无新增库表 |
| 降级/丢组对刚读内容的伤害 | 全局 567 事件 / 632 degraded groups（事件口径含每请求重复降级同一组）；rev18 后 `a64b2da8` 11、`1f9b13ab` 21、`0446d3b4` 31 | 区分 `degraded_occurrences`（每请求事件）与 `degraded_unique_results`（按 tool_call_id/资源版本去重）；本轮工作集 preserved；占位文案准确不诱导无条件重读 | 新 Run 导出 `CONTEXT_COMPACTED` / 新增 additive `degraded_call_ids`；回归同时报两种口径 |
| 每 Run 起始摘要成本 | 64 Run 各 1 次，19–51 组 / 89–229KB（零工具 Run 也 108KB） | 建立可观测基线；摘要不因丢失任务关键事实导致重读 | 导出 summary 层 groups/bytes |
| 冷缓存全量 85 指标 | 813s（接近模型自选 900s 超时） | 不触发 900s 超时并显著低于 813s（具体目标值和并发上限待确认，建议 ≤ 2 分钟） | 脚本耗时与 Run 导出 |
| 草稿/技能数据域 | 正式按 `tenant+user+agent` 共享（同 Agent 40 Skill 共用 `data/`）；草稿按 draft_id；workspace/skill/宿主可见草稿目录 | **保持现有共享 `data/` 不变（无 PRIVATE_ROOT/无按 skill_key 隔离/无迁移）**；草稿测试保持 `draft-tests/<draft_id>/data`、`skill-drafts`、`.draft-activity` 原位；workspace/宿主工具拒绝 `skill-drafts`/`draft-tests`，正式 Skill 不暴露草稿目录；JS/offline 不挂共享数据（RULE-020）；共享写采用文件命名/原子写/并发规范；跨 Agent 共享与长期 TTL 另评 | 多 Skill 共享数据回归（A 写 companies.json，B/C 读取）+ 草稿隐藏/拒绝 + JS 隔离 + B-07～B-16 |
| 用户“只解释不执行”指令遵循 | `d11e3d6b`、`bb045961` 仍执行 | 在人工场景与提示词回归中稳定遵守，不启动长命令 | 对话/工具记录 |
| Skill 密钥上传/读取 | 情报配置放草稿包 `config/ti_source.json`，模型曾写入命令；**但 `skill_validator._scan_secrets` 现在会以 `SECRET_DETECTED` 拒绝导入/review/submit** | 移除 Skill 包/草稿的密钥扫描拒绝路径与 UI/测试/规范项；Skill 文件上传/保存/读取/执行原样不限制；平台全局日志/事件/导出仍按既有脱敏打码；情报配置随单 Skill 配置读取即可 | 导入/草稿/读取/执行测试（含 Skill 包 validator 原 SECRET_DETECTED 用例改为通过；定时任务 Draft 业务密钥检查保持 `SECRET_DETECTED` 拒绝）+ 平台凭据 canary |
| 既有能力防回归（NFR-REG-01） | 共享文件修改后的重复读取需有效；普通对话/定时任务/Worker/附件/ZIP/导出/IM/异步延迟等既有能力无专门回归 | 除声明变化外全部既有契约保持；共享底层组件修改覆盖全部调用方；第一批与第二批独立验收 | B-07～B-16 人工回归 + 对应自动化既有套件；不把共享文件版本变化后的合理重读算作无效重复 |
| 平台 DB IO / 性能 | 无新增平台代码 | 无新增表/迁移/事件写入；总轮次、总 token、端到端耗时下降；输出登记不再整文件入内存/重复哈希/事件循环阻塞；数据域路径纯内存、无新增 workspace 查询/行；输出登记新增一次既有索引预查重（如实计入） | 性能与导出对比；输出登记压测/单测；DB 查询计数 |
| 输出登记链 | 16MiB 文件：collect 1×SHA-256 + 登记整文件读入内存 1×SHA-256 + 行构造再 1×SHA-256 + 事件循环同步写且在 PG 事务内；重复登记也读全文；并发登记按文件大小放大内存/CPU | 流式登记：`open_file_no_follow` + `stage_stream`（≤2×SHA-256、峰值 O(chunk)）→ 发布唯一 key（文件先于行）→ 短事务查重+插入/提交；失败/冲突只清理自己的 key/staged；重复登记（已有 checksum 的 `OutputFile`）零读，路径交付（`deliver_artifact(path)`/FinalMedia）仍需先算 checksum；语义（校验和/不可变/去重/提交失败清理）不变 | FEAT-07 单测 + 16MiB 内存/事务/耗时对比；真实 PVC 吞吐基线记录 |

### 2.3 问题台账（全部已梳理问题 → 举措与建议）

> 编号 P-xx 为本次分析（76 份 Run 导出 + 生产库核对 + 代码审计）收录的**全部问题/观察**；即使不在当前范围或已证伪，也留档并给出建议，避免后续重复误判。
>
> **覆盖核对（42 条，按主题归类，无遗漏）**：
> - 上下文压缩/读取：P-01、P-02、P-03、P-04、P-05、P-06、P-07、P-08、P-09、P-32、P-35、P-37、P-42
> - 长任务执行/进度/取消：P-10、P-11、P-12、P-13、P-33
> - Skill 能力与模型行为：P-14、P-24、P-25、P-26、P-39、P-41
> - 数据域/沙箱/Workspace：P-15、P-16、P-17、P-18、P-19、P-20、P-38
> - 输出收尾登记/存储 IO：P-27、P-28、P-29、P-31、P-40
> - 可观测/排障：P-21、P-22、P-30
> - 密钥与规范：P-23、P-34、P-36、P-39

| 编号 | 问题/事实与证据 | 原因 | 举措与修改建议 | 优先级/归属 |
|---|---|---|---|---|
| P-01 | 配置已到上限且已生效：rev16/17 已 `251904`，rev18（2026-12-21 10:21:31 UTC）仅改阈值 `8192→32768`；两 Agent `runtime_config={}`；32 个新 Run 冻结值确认；但 `0446d3b4`/`1f9b13ab`/`a64b2da8` 仍重复/降级 | 配置已到允许上限（256000-4096）且新 Run 立即冻结；重复读/降级由机制造成，不是阈值/预算未生效 | 关闭配置线，不再调数值；PRD/验收不以“调配置/新会话验证”为交付；用 rev18 后基线做机制回归 | 已关闭；FEAT-01 |
| P-02 | 压缩统计口径混淆：3475 次 budget fired 中 262 次 marker-only，真正丢组 3192；degraded 567 事件/632 groups；summary 64 个 Run 各 1 次（19–51 组/89–229KB） | 导出/现有统计未区分 `budget.fired` 的丢组、marker-only 与 `degraded`，`summary` 未单列，导致把 marker 当压缩、误判严重度 | 导出/指标拆分丢组、marker-only、degraded、summary（含 bytes/groups）；回归以 rev18 后基线区分；不新增表 | P0；FEAT-01/06 |
| P-03 | 机制缺陷（重复读因果待验证）：预算驱逐 + 降级占位“需要细节时用原参数重新读取”疑似形成读→丢→再读闭环；`1f9b13ab` 同 artifact label 被反复记 degraded 19 次（实际 `read_attachment` 6 次/对该 artifact 5 次不同 offset），`a64b2da8` 17 工具 10 重复 | `fit_history` 每请求重算并先填 `older` 历史、后填 `working` 当前 Run，当前工作集被挤出/降级；降级占位文案诱导原参数重读；`skill_draft read` 无分段/引用提示 | **改填充优先级：`fit_history` 先填 `working` 再填 `older`**（保 pinned/head/当前完整轮，无新表/配置/runner seam）；改写降级占位文案；`skill_draft read` 行分页 + `read_attachment` 提醒；**撤销 RunReadLedger 可见性短路**（runner `_compacted` 无接缝、降级/外置/预览状态无法按 call_id 判可见、主循环分支不命中） | P0；FEAT-01 |
| P-04 | 会话级历史饱和：每个新 Run 首请求摘要继承历史（19–51 组/89–229KB），零工具 Run `0098d508` 也压 108KB；摘要为模型 lossy 压缩，文件内容/规则丢失引发重读 | 76 个 Run 共用同一长会话；新 Run 加载旧历史遇到预算/earlier gap 即触发 summary；摘要丢弃路径/revision/上一步结论 | 建立 summary 成本基线；摘要保留任务关键事实与产物引用；交互/文档提示“一个任务一个新会话”可选；后续再评估会话上下文策略 | P1；FEAT-01/06 |
| P-05 | 预算估算按“1 字节≈1 token”极保守口径，实际输入仅 88–99k token（模型窗口 256k），有效利用率低；251904 为当前校验上限 | `estimate_messages_tokens` 以 UTF-8 字节当 token 做下界，与 model_context_window_min_tokens 的实际 token 单位不一致，保守浪费窗口 | 本轮不作为 P0；后续评估更贴近 tokenizer 的估算与安全余量（需 `snapshot#RULE-004` Delta 与压测） | P1 可选；开放问题 |
| P-06 | `skill_draft read` 无 offset/limit 分段；>阈值外置后只有 2KB+2KB 预览（`PREVIEW_CAP_BYTES=8KB/4` 固定，与 32768 无关）；`reference_payload` 仅 4 键无 `read_attachment` 指引；`read_attachment` 单页最多 20000 字符（`MAX_TEXT_CHARS`） | 读取工具 schema 只有 path（`additionalProperties:false` 需补字段）；预览上限是代码常量不随阈值变；外置引用未告知全文读取路径；`line_page` 是 `Path` 文件接口而 draft read 拿到 HTTP 字符串；越界 `offset_line` 在 `line_page` 返回空页 `truncated=false`（不是参数错误）；仅给 `key` 时 `_resolve_draft` 会调 create | 在 `muad_skill_sdk.skill_resources` 抽纯文本行分页 helper（`line_page` 复用同一实现，不写临时文件）；`skill_draft read` schema 补 `offset_line/limit_lines`、响应含 `revision`（Console read additive）与分页字段；越界 offset 与 `read_skill_resource` 同语义（空页/truncated=false），类型/范围非法才参数错误；`reference_payload` 显式提示 `read_attachment(artifact_id, offset, limit)`+单页 20000 字符/cursor 续读；同步外置约定 Spec Delta/机检 | P0；FEAT-01 |
| P-07 | `read_skill_resource` 是内容投递工具（`externalizable_result=False`，>256KB 才外置），不参与阈值外置，却贡献最多重复调用（340/974）；`read_workspace_file` 52、`read_attachment` 41 | 重复读源于预算驱逐（working 被 older 挤掉）而非外置；内容投递类工具按既有规则保持内联 | 不改外置规则；靠 P-32 填充顺序修复 + P-06 分页/提示改善；保留内容投递类不外置约定 | P0；FEAT-01 |
| P-08 | 同一 revision 6 草稿被 `self-skill-review` 重复检查多次，发现项不变，等 `max_identical_failures=5` 才触发 NO_PROGRESS（`4eba7489`） | `_review_progress` 首次 `previous is None` 只登记不计数，之后每次 +1，`_count_failure` 阈值 `max(MIN_IDENTICAL_FAILURES=2, max_identical_failures=5)=5` → 第 6 次才触发；即使阈值改 2 也是第 3 次（第 2 次 count=1）；只比较 revision/errors 数量，不比较 findings/warnings | 扩展 `ReviewSignal.review_progress` 携带 findings/errors/warnings 摘要（review 报告已有 `summary.errors/warnings/fingerprint` + findings 列表）；`FailureState` 区分最近一次结果 last 与历史最佳进展 best（随既有检查点持久化，无 DB 迁移）；对同 draft+同 revision+同摘要且 errors>0 的**第二次 review 直接特判触发 NO_PROGRESS**（不依赖 `_count_failure` 阈值）；非相同结果仅新 revision 且 errors 严格低于 best 才重置计数，否则更新 last 按既有阈值计数；同步 RULE-04/S-04/检查点恢复测试 | P0；FEAT-01 |
| P-09 | “结果外置阈值 8192 导致 12–20KB 源码只剩 4KB preview”的归因不成立：预览头尾固定最多 2KB+2KB；32768 只影响 8–32KB 内联 | 把 `PREVIEW_CAP_BYTES/PREVIEW_SHARE` 固定上限误当成阈值派生预览 | 不再把调阈值列为方案；只保留 P-06 的分段与引用提示；台账留档避免重复误判 | 已澄清；写入台账 |
| P-10 | 模型传入 `timeout_sec=900/1800`（`9dfc7448` 900s 触发 `SANDBOX_TIMEOUT`，`54bf2d9e` 1800s），非平台固定 900s；超时返回无部分输出；`draft_shell` 缺省 60s | `execute` 的 `timeout_sec` 由模型参数决定（仅被 Run deadline 夹紧）；`draft_shell` 缺省 60s；超时异常未带出已采集输出 | 澄清现状；若后续纳入超时策略：平台统一默认/上限并返回部分输出或明确转后台（复用既有 ASYNC/Task）；当前最小范围不新增平台超时框架 | P1/另开需求；开放问题 |
| P-11 | 长 `execute` 阻塞 318–809s（`7639d374`/`d11e3d6b`/`bb045961`/`54bf2d9e`/`bd9308ff`）；网关已有 2s 级“执行中 mm:ss”可见正文，缺脚本内部“当前/总数/阶段/缓存命中”进度；输出重定向文件 | 平台只有 `tool.started/completed` 工具事件，没有工具进度通道；脚本输出重定向文件且无进度契约 | 当前最小范围不建通用进度框架；记录为后续需求候选：独立于 stdout 结果契约的进度出口（受控文件/结构化 stderr）→ canonical 进度事件 → 网关可见正文；验收不污染 `RULE-skill-019` | P1/另开需求；开放问题 |
| P-12 | 企微 10 分钟流式上限已由 `reply_window_handoff` + `BIND_REPLY_WINDOW` + 后台终态投递处理；网关已有阶段计时 | 既有机制覆盖；问题不在 10 分钟或计时缺失 | 不重复建设；后续进度需求只补细粒度内容 | 已澄清，无动作 |
| P-13 | `/stop` 已有 1s 取消探测 + 进程组 killpg；pending 工具保持未知能正确不重做；但无明确取消回执，且 `context_builder._paired_tool_results/_tool_exchange` 只回放有配对 `TOOL_CALL` 的调用，未完成工具调用整轮被丢弃，下一 Run 看不到“已取消/结果未知”事实 | 取消只终止当前执行并落 CANCEL；历史重建没有为无结果 tool_calls 生成合成 TOOL 事实的路径，缺“用户已停止、勿自动续跑”提示 | 取消后给用户明确回执；在 `context_builder` 对未完成工具调用按 `CANCEL` 事件生成合成 TOOL 消息（保持 `RULE-003/008`：结果为未知，不写成成功/失败）+“用户已停止，未再次明确要求不得自动恢复全量执行”说明与单测；沿用 killpg，不加进度框架 | P0；FEAT-03（轻量） |
| P-14 | 85 指标冷查询串行约 813s（9.6s/条），token 已复用，情报结果未缓存；`6b090e9e` 成功 814s、`9dfc7448` 900s 超时 | Skill 脚本逐条串行请求外部接口；用户明确不缓存情报结果 | Skill 侧受控并发（先探测限流、可配置 4–8、失败重试、12004 口径不变、不缓存结果）；运行前按未缓存指标数×单条耗时给 ETA | P0；FEAT-02 |
| P-15 | 跨草稿手工搬运/探测：`63a9f076`/`0446d3b4`/`bd9308ff`/`4eba7489` 等反复 `cp`/`ls draft-tests` | 早期三草稿开发流程 + 数据域语义不一致 + `target=workspace` 可见全部 draft-tests，导致 Agent 被迫手工复制 | `incident-auto-response` 单 Skill 收敛；数据域统一（P-16~P-19）；跨 Skill 走 outputs/产物/工具结果；清理无用 probe/草稿需用户确认 | P0；FEAT-02/04 |
| P-16 | `SKILL_DATA_DIR` 作用域不一致：正式 Skill 按 `<tenant>/<user>/<agent>/data`（user+agent 共享），草稿测试按 `draft-tests/<draft_id>/data`（按 draft 隔离）；草稿测试不能复现正式行为 | 历史设计以 user+Agent 为单位分配正式 data；草稿测试另起 draft 维度隔离，两套口径并存 | **裁剪版（v0.7）**：唯一纯路径 helper 放 `muad_skill_sdk`（agent-core/Console/Runtime 均依赖，不新增依赖）：正式 Skill 按 `skill_key` 用 `<PRIVATE_ROOT>/<tenant>/<user>/<agent>/skills/<skill_key>/data`（新路径，旧 `data/` 留用户工作区、人工迁移长期数据/重置 cache logs）；草稿保持 `draft-tests/<draft_id>/data` 不迁移；Workspace Shell `/workspace/data` 为用户工作区；沙箱内路径统一 `/workspace/data`；SandboxSpec/request 需同步改造（见 P-18/P-32） | P0；FEAT-04 |
| P-17 | 正式 Skill 数据目录共享过宽：一个 Agent（MSS 40 Skill）同一 user+agent 共用 `/workspace/data`，`cache/config/logs` 撞名；并发执行租约按 `execution_id` 建、可并存 | `WorkspaceLayout` 只有 tenant/user/agent 三维，缺 skill 维度；WorkspaceLease 按 execution 建 | 正式 Skill 按 `skill_key` 隔离；跨 Skill 同名文件不冲突；**同 Skill 并发共享其数据域，按原子写约定（临时文件+`os.replace`、最后完整写入生效），本轮不加分布式锁**（PRD RULE-06/验收相应收窄）；复用租约/配额/TTL，不新增表/查询/行 | P0；FEAT-04 |
| P-18 | 伪隔离：正式 Skill 与 `target=workspace` 均把整个 workspace 根 bind 到 `/workspace`（`bwrap.py`）；`skill-drafts/`、`draft-tests/`、`.draft-activity` 都在 agent 根下；宿主侧 `resolve_workspace_path` 只做包含校验、不拒绝这些目录/符号链接目标；旧版 bwrap 挂 agent 根也会看到放在根内的新私有数据 | 沙箱挂载直接 bind 整个 user+agent 根；宿主工具（`read_workspace_file`/`deliver_artifact(path)`/FinalMedia）也直接按 root 校验，bwrap 遮挡无法防宿主读取 | ① 正式 Skill 数据域放 **`WORKSPACE_ROOT` 内、`agent_root` 之外** `<PRIVATE_ROOT>/<tenant>/<user>/<agent>/skills/<skill_key>/data`（旧/新 bwrap、回滚镜像都看不到；配额/TTL/清理覆盖 agent_root+私有根）；② workspace shell 用 bwrap 空挂载/`--tmpfs` 隐藏原位 `skill-drafts`、`draft-tests`（真实 bwrap 验证）；③ 拒绝逻辑下沉共享 `resolve_workspace_path/resolve_workspace_file`（拒绝 `skill-drafts`/`draft-tests` 前缀、symlink 解析后目标、workspace cwd、私有根路径）；④ 正式 Python Skill 沙箱 temp sandbox root + 仅 bind 自身 data/outputs，不挂 agent 根；`SkillExecutionRequest` 分离 host workspace/sandbox mount root；Worker 两条 Skill 路径传 `skill_key`；**JS/offline 入口继续隔离 temp workspace/断网/无 platform/egress，不挂数据域（RULE-020）**；⑤ `skill-drafts`/`draft-tests`/`.draft-activity` 保留原位不迁移；`SkillDraftStore._remove_test_data` 与 worker `_draft_recently_active` 路径不变；⑥ 发布/回滚排空旧 Runtime/Worker 执行实例 | P0（发布阻塞）；FEAT-04 |
| P-19 | `SKILL_OUTPUT_DIR` 语义分叉：正式 Skill 为 `outputs/{execution_id}`，Workspace Shell 为 `deliverables/{execution_id}` | workspace shell 的 `_workspace_execution_id` 返回 `skill-<32hex>`，匹配 `_MANAGED_SKILL_OUTPUT_PATH`；workspace shell 不调用 `mark_skill_execution`，改到 `outputs/` 后 `SkillOutputTrust.check` 会返回 `SKILL_OUTPUT_UNTRUSTED`，`deliver_artifact(path)`/FinalMedia 被拒；Worker Task `origin=WORKSPACE=SKILL` 也依赖该根；agentic Task 中 Skill 与 workspace shell 共用 `execution_id=task.id` 会互相覆盖 | 两套根不是缺陷，是 Skill 可信白名单与 Task origin 契约的区分 | **不再统一物理路径**：保留正式 Skill `outputs/{execution_id}`、Workspace shell/Worker Task `deliverables/{execution_id}`；删除原验收“消除 outputs/deliverables 分叉”；PRD/设计记录原因，避免误改 | **已复核拒绝**（不再纳入 FEAT-04） |
| P-20 | 每次工具执行 `WorkspaceStore.acquire/release` 含多条 SQL（workspace upsert + `FOR UPDATE` + lease upsert + select + release）；数据域若按 scope 另建表/锁会放大 DB IO | `WorkspaceStore` 以一次 execution 一次 lease 的方式记录 workspace 访问与 TTL；按 scope 建新表/行会直线放大写 | 数据域只用现有 workspace 布局做纯内存路径解析，不新增表/行/查询；复用 lease/TTL/配额；如需优化 lease 复用另评估，本轮不引入额外写 | 设计约束；NFR-DBIO-01 |
| P-21 | 导出脱敏误伤：`history_budget_tokens` 因键名含 `token` 被敏感键规则打成 `***`，无法核验冻结预算 | `is_sensitive_key` 的 `token` 正则匹配 `history_budget_tokens`，且该键不在 `_DIAGNOSTIC_TOKEN_KEYS` 白名单 | 将 `history_budget_tokens` 加入诊断计数白名单（`muad_logging.redaction`），导出可直接核验；保留 `effective_budget` 其他字段 | P0；FEAT-01/06 |
| P-22 | 可观测/排障盲区：Agent 页面不暴露/不可编辑 `runtime_config`；`partial` 目录命名（**有意命名，不是缺陷**：SUCCEEDED 但有失败节点时 `export_filename_status` 返回 partial）；Console 设置页 label 写“新会话生效”但实际是“新 Run 冻结”；导出无重复读/pending/摘要成本统计 | `runtime_config` 只走 API/DB 且 Console Agent 表单只编辑 instructions/model；导出统计字段有限；设置页文案未区分 Run/会话 | 台账记录；后续在 Agent 详情展示生效/覆盖的 runtime_config（可选 UI 小改）；设置页文案改为“新 Run 生效”；**保留 `partial` 有意命名并加测试说明（不统一）**；导出/指标补 P-02/P-03/P-11 所需字段（含 `degraded_occurrences` vs `degraded_unique_results`）；不新增表 | P1；FEAT-06 |
| P-23 | Skill 业务密钥：模型把 `TI_API_KEY` 写入 `execute` 命令、`assistant.turn` 原样落参、草稿包 `config/ti_source.json` 存 key；**产品口径：Skill 自带业务密钥支持上传/保存/读取，不做脱敏/拦截/限制，不是缺陷**；但 **`console-platform/.../skill_validator.py:_scan_secrets` 当前会在导入/新版本/草稿 review/submit 时以 `SECRET_DETECTED` 拒绝**（见 P-34） | v0.1~v0.3 按 `secret` 字面视为缺口；现在既要落实产品允许，也要移除现有拦截代码 | 移除 Skill 包/草稿的密钥扫描拒绝（P-34）；Skill 文件上传/保存/读取/执行原样不限制；**平台全局日志/CanonicalEvent/导出仍按既有 redaction 打码（S-08 措辞改为“文件环节原样，平台日志/导出仍脱敏”）**；修订 `secret/harness-secret#RULE-secret-001` 与 `RULE-001` 范围仅限平台 Owner 凭据；不新增注入通道 | P0（代码+规范）；FEAT-05 |
| P-34 | 密钥扫描拒绝代码面：`skill_validator._scan_secrets`（`console-platform/.../infrastructure/skill_validator.py:59-66,288,419-427`）被 `validated_package`（`skill_service.py:503,628`）和 `review_package`（`skill_draft_service.py:538,589-595`）调用；`SECRET_SCAN` UI 检查、`SECRET_DETECTED` 文案/错误码、测试 `tests/console_skill/test_validator_boundaries.py:195-209`/`test_import_api.py:49-52`/`test_javascript_package.py:93`/`tests/frontend/test_skill_module_contract.py:60`（另 `tests/agent_worker/test_scheduled_v2_drafts.py:1043` 属定时任务 Draft 凭据检查，保持 `SECRET_DETECTED` 拒绝，不随 Skill 包扫描移除）、`harness-skill.md:66` 导入失败清单、`harness-secret.md:33` 过时描述 | 代码与文档把 Skill 包密钥当禁止项；只改 Spec 会继续被拦截/测试红 | 删除 `_scan_secrets` 调用与 `SECRET_SCAN`/`SECRET_DETECTED` 拒绝/文案映射（保留平台凭据 canary 与全局日志脱敏）；同步上述 Skill 包测试、前端契约、`harness-skill.md:66` 失败原因清单、`harness-secret.md` 两条规则与 line 33；保留定时任务 `schedule_drafts.scan_draft_secrets` 的 `SECRET_DETECTED` 拒绝；明确安全取舍：移除扫描后平台 Owner 凭据误贴 Skill 包不再机检拦截，规范禁令仍保留 | P0；FEAT-05 |
| P-35 | 证据/可观测口径错误：`1f9b13ab` 的“19 次 degraded”是同一 label 在后续请求被反复记的事件计数（实际 `read_attachment` 6 次/对该 artifact 5 次不同 offset）；`a64b2da8` 8 个含 degraded 事件/11 groups；`partial` 目录命名是有意的；`line_page` 是 Path 文件接口且越界 offset 返回空页不是参数错；`skill_draft` schema `additionalProperties:false` 需补分页字段；`_resolve_draft` 仅 key 会调 create | 早期分析把每请求重复事件当成独立重读；契约/接口细节未核对 | 按本行修正 PRD/设计/场景证据与口径；导出增加 `degraded_call_ids`（additive）区分事件与唯一结果；不以此前错误指标作验收 | P0（证据/设计修正）；FEAT-01/06 |
| P-32 | `fit_history` 填充顺序：`compactor.py:445-450` 先 `_fill_groups(older...)` 再 `_fill_groups(working...)`，长会话历史把当前 Run 工作集（刚读文件/工具结果）挤出，除最新受保护轮外下一轮即降级/丢弃（`a64b2da8` 17 工具即复现；长 Run 185+ 轮） | 优先级把历史 `older` 放在当前 Run `working` 前；预算已达上限，无法靠调大解决 | **最优修法**：`fit_history` 在保护 pinned/head/当前完整轮后，**先填 `working`（当前 Run 最新→最旧），再用剩余预算填 `older`**；预算仍不足时保持可见降级；无新表/配置/runner seam；`tests/agent_core/test_context_compactor.py` 增合成用例（older 超预算 + working 结果，断言 working 保留）；不承诺 185+ 轮零降级（需分页/引文提示恢复） | P0；FEAT-01 |
| P-33 | 取消事实缺失：`context_builder._paired_tool_results/_tool_exchange` 只保留有 `TOOL_CALL` 结果的 calls，未完成 tool_calls 整轮被丢弃；取消后下一 Run 无“已取消/结果未知”上下文事实 | 历史重建没有未完成调用合成 TOOL 消息路径；仅落 CANCEL 事件 | 在 `context_builder` 对未完成 tool_calls（按后续 `CANCEL` 事件区分用户取消/执行中断）生成合成 TOOL 消息：保留 `RULE-003/008`（结果未知，不写成成功/失败），附“用户已停止，未再次明确要求不得自动恢复全量执行”；单测覆盖取消/中断两种来源 | P0；FEAT-03 |
| P-36 | 规范/矩阵漂移：`artifact/harness-skill.md:12` 不可变发布是 `RULE-skill-001`（原设计误引 `RULE-001` 目录截断）；`RULE-008` 是产物准备/截断预览约束；矩阵漏 `secret#RULE-secret-001`；`harness-skill.md:66` 导入失败原因含“命中密钥扫描”；`harness-secret.md:33` 写“skill_validator.py 无密钥扫描”与代码矛盾 | 设计矩阵凭记忆引规则号、规范未随历史实现同步 | 重列 Spec Compliance Matrix 的真实规则号；按 FEAT-04/05 同步修订 `harness-skill` 数据域/导入失败清单/外置引用、`harness-secret` 两条规则与 line 33；不保留过时描述 | P0（规范修订）；FEAT-04/05/06 |
| P-24 | 上游平台错误与旧问题：MSSP 9002、`SKILL_NOT_EFFECTIVE`、`SCHEMA_INVALID`、`COMMON_VALIDATION_ERROR` 增加重试；`expected_revision must be a positive integer` 等参数错误；属次因 | Skill/模型调用参数或平台凭据/权限问题；错误语义静默重试放大成本 | 保持既有错误语义与重试口径，不在本需求改业务规则；Skill/提示词避免无效重试（如 expected_revision 缺省已由 key 解析） | 次因；不纳入 FEAT |
| P-25 | 模型行为：错误承诺 15 秒、`d11e3d6b`/`bb045961` 用户问原因仍启动全量、`7639d374` 删缓存后跑全量、`0446d3b4` 186 轮逐行编辑不收敛 | 模型指令遵循与进度沟通不足，上下文丢失/摘要进一步放大 | Skill `SKILL.md` 指引 + 提示词约束（“只解释不执行、ETA 说明缓存命中、批量编辑”）；人工场景 + 提示词回归验收，不做不确定的引擎级 NL 拦截 | P0；FEAT-03/06 |
| P-26 | 多草稿/ probe 历史遗留：用户确认只保留 `incident-auto-response`；平台不自动删用户其他 Skills/草稿；workspace 里还残留 `skill-drafts/`、`probe_ev/`、`probe_*/` 等历史副本/探测文件 | 历史开发产生多空壳草稿、probe 文件与 workspace 内旧草稿副本；平台策略禁止自动删除用户数据 | 用户确认后清理（含 workspace 内无用副本）；不擅自删除；d3afb5b9 已删两个空壳草稿可追溯 | 依用户确认；FEAT-02 |
| P-27 | Skill 输出收尾登记链重复计算与阻塞：`collect_outputs` 流式 SHA-256 一次（to_thread，正常）；`SkillOutputArtifactRegistrar.register` 调 `_read_output_snapshot` 把**整文件读进 bytes**（且用 resolve 后 `path.open` 而非 `open_file_no_follow`）再 SHA-256 第二次；`OutputArtifactWriter._row` 对同一 bytes 再 SHA-256 第三次；`_register_in_transaction` 在 **PG 事务内**调 `_write_registration_file` 同步 `write_bytes` 整文件复制（事件循环线程、持 DB 事务），成功后才 `os.link`；重复登记也在读完/哈希全文件后才去重；`FinalMediaRegistrar.apply` 同步整文件 `checksum_file`；`deliver_artifact(path)` 已 `asyncio.to_thread(resolve_workspace_file)` 正确；并发 Skill/Run 内存峰值=文件大小×并发、CPU 3×SHA-256、NFS 写阻塞 Runtime 事件循环 | 登记链用 bytes 函数签名、未复用 `stage_stream/publish_staged/copy_stream_to_temp` 与 task_artifacts 模式；`_row` 不信 `OutputFile` checksum；先读后判重；同步 IO/哈希在事件循环与 PG 事务内；`verify_artifacts_committed` 只查行不查文件；先 commit 后 publish 崩溃会留“有行无文件” | **定稿顺序（复用现有原语，不新增表/配置）**：① 入口先做一次既有索引短查询查重（相对路径+checksum 命中即返回；**新增一次预查重查询，NFR 如实写**）；② 未命中：`to_thread` 用 `open_file_no_follow` 从受信根打开 + `NfsArtifactStore.stage_stream` 流式复制到 `.staging` 并**单次 SHA-256 校验** size/checksum，行复用 `checksum/size`（删除 `_row` 二次哈希与整文件 bytes）；③ **文件先于行**：`publish_staged` 发布唯一 storage_key（每个尝试有唯一 artifact_id，不冲突；同一 storage_key 不可变语义不变），再进短事务查重+`ON CONFLICT` 插入/回读；④ 重复/冲突/DB 失败/取消：清理自己的已发布 key + staged（不碰赢家）；提交确认丢失沿用 `verify_artifacts_committed` 按 artifact id 核实——已提交保留文件，未提交清理；进程崩溃在发布后落行前可能留无行孤儿文件（与现有 task 路径同类，文档记录/沿用生命周期，不新增表）；⑤ `FinalMediaRegistrar` 的 `resolve_workspace_file` 进 `to_thread`；`deliver_artifact(path)` 已是 to_thread（不重复改）；⑥ 重复登记零读仅对已有 checksum 的 `OutputFile` 调用成立（`deliver_artifact(path)`/FinalMedia 仍需先算 checksum）；⑦ 流式后内存 O(chunk)，不新增并发锁/配置，除非实测 NFS 饱和 | P1（性能/内存/DB 事务时长）；FEAT-07 |
| P-28 | 共享 RWX PVC / 网络吞吐约束：生产 `WORKSPACE_ROOT=/mnt/muad-workspaces` 与 `ARTIFACT_ROOT=/mnt/muad-artifacts` 是**两块独立 RWX PVC**（`muad-workspaces-rwx`、`muad-artifacts-rwx`）；输出登记必然是一次 workspace NFS 读 + 一次 artifact NFS 写，不能跨 PVC `os.link`/`copy_file_range`/硬链接；多 Pod × 多大文件 Skill 共享 NFS 带宽/IOPS；Skill 网络数据面在子进程（egress IPC 只授予许可、不转发 HTTP），不占 Runtime 事件循环的数据面，但 TLS/解析 CPU 计入 Pod 配额 | 基础设施拓扑（两块网络卷 + 共享带宽）与沙箱边界决定；应用无法消除跨卷字节搬运，只能避免额外内存/CPU/中间副本 | 记录为部署/架构约束：① 按流式改造消除应用内额外内存/重复哈希/事件循环阻塞；② 用真实 16MiB×并发压测两块 PVC 的吞吐/IOPS 作为容量基线（不靠猜）；③ 大文件中间产物放节点本地临时盘（sandbox `/tmp` 有 tmpfs 上限，需按需）或减少中间拷贝；④ 只有实测共享卷成为瓶颈时，再评估同卷/对象存储/分池等部署方案；不在应用层加复杂调度（不过度设计）；⑤ 若未来 workspace 与 artifacts 合并到同一卷，才可评估硬链接零拷贝，需另做安全/租户边界评估 | P1/基础设施约束；压测列入 FEAT-06，应用优化列入 FEAT-07 |
| P-29 | Skill 自身 IO 放大：典型测试为 16MiB 下载 → 写 `SKILL_DATA_DIR` → 再写 8MiB 到 `SKILL_OUTPUT_DIR` → 收尾登记再读/校验/复制，整条链路多出一次落盘与一次拷贝；另外最终输出若先写临时文件不原子替换可能半文件 | Skill 脚本把最终产物先落 data 再复制到 output；平台收尾链再读 output/复制到 artifact | Skill 侧指引与回归：最终文件直接**流式写**到 `SKILL_OUTPUT_DIR`（同目录临时文件+`os.replace` 原子落位），不先写 data 再复制；data 只放中间/缓存；在 Skill 模板/`SKILL.md`/迁移文档中补充；配合 P-27 流式登记，端到端每文件最少「Skill 写 output 1 次 + 登记读/写 artifact 1 次」 | P1；FEAT-02/07（Skill 文档+回归） |
| P-30 | ~~有效执行预算来源未闭环~~ **已核实关闭（v0.6）**：`control.platform_setting` 的 `agent` 分组 rev16/17/18 均为 `max_turns=1500 / max_tool_calls=2000 / deadline_ms=4800000 / max_model_retries=3 / max_identical_failures=5`；两个 Agent `runtime_config={}`；最新 Run `e12e78cc`/`9e52a574`/`a64b2da8` 冻结 policy 字段逐项一致 | 有效预算本来由平台设置 `agent` 分组经 `execution_defaults_from_platform` 注入快照（非 Agent 覆盖、非 compaction 分组）；导出 `effective_budget` 只是聚合展示，前序核对未查该分组 | 已核对并写入 2.1 配置事实；与 compaction 结论无关、不阻塞；可选在 Agent 详情展示有效预算/覆盖来源（归入 P-22 UI 小改） | **已关闭**；FEAT-06 可选 |
| P-31 | `OutputArtifactWriter.save(bytes)` 与 `append_artifact`/`write_artifact`/archive 路径仍有同步整文件操作：`save` 在 async 方法里直接同步 `NfsArtifactStore.write`/`_row` SHA-256（大字节阻塞事件循环）；`append_artifact` 读整份当前全文再写新版本；`save_registered`/`register` 的调用方与 `resolve_workspace_file` 哈希路径已核对（`deliver_artifact` to_thread、FinalMedia 同步） | 同一 writer 多入口共用 bytes 接口与同步 I/O；`save` 不在事务内但仍在事件循环；`append_artifact` 整文本拼接 | 在 P-27 流式化时统一收口：`save_registered` 走流式；`save(bytes)` 的 `store.write`/哈希移入 `to_thread`；`append_artifact` 评估大小上限与 off-loop/流式拼接；保留不可变/去重/清理语义；FEAT-07 回归覆盖大文件写产物不阻塞事件循环 | P1；FEAT-07 |
| P-37 | 第二轮评审：基线/因果证据不足：Run outcome 实际为 **63 succeeded / 8 cancelled / 5 failed**（PRD 写 61/8/7 有误）；974 次同参数额外重复 **842 次集中 5 个 Run**（`10d13a36`247、`7aa2d2dd`168、`a24a37e9`163、`ad178d17`136、`4eba7489`128）；**427 次重复所在 Run 无任何 degraded_groups**；567 degraded 中 546 同时丢组；`a64b2da8` 23228 读 push_entry → 23234 读 run.py → 23240 再读 push_entry → 23246 再读 run.py → 23247 才首次记录 push_entry 降级（重读早于首次降级，无法确认丢哪条） | 统计把每请求重复事件当独立重读，且按相关性推断因果；部分重复来自老 Run 搜索/重复工具行为 | **归因降级**：`fit_history` older 先于 working 为已确认机制缺陷；保留 working 优先修复，但不宣称证实重复读主因；验收采集工作集保留率/实际重复读率/Token/完成率，用真实 Run A/B 或样本验证，固定轨迹回放只验结构不验调用次数；基线更新为 63/8/5 | P0（证据/验证）；FEAT-01/06 |
| P-38 | 第二轮评审：数据域混部/回滚与 JS 隔离：原设计把正式 Skill 数据放在 `<agent_root>/.muad/skills/...`；旧版 `bwrap.py:99` 挂整个 workspace 根 ⇒ 滚动部署旧实例/回滚旧镜像可访问新私有数据；最新 `harness-skill#RULE-020` 要求正式 JS 入口不得获得共享工作区数据，原设计未区分 Python/JS | 私有数据仍在旧挂载范围内；离线 JS 已用 temp isolated workspace/断网/无 platform，但设计需明确不得挂技能数据域 | ① 正式 Skill 数据域移到 **`WORKSPACE_ROOT` 内、`agent_root` 外** `<PRIVATE_ROOT>/<tenant>/<user>/<agent>/skills/<skill_key>/data`（`PRIVATE_ROOT=<WORKSPACE_ROOT>/.muad`），旧镜像只挂 agent_root 不可见；配额/TTL/用量扫描与清理覆盖 agent_root+私有根；② workspace shell 只需隐藏原位 `skill-drafts`/`draft-tests`；③ 发布迁移顺序为排空旧 Runtime/Worker→确认归属并备份→迁移校验（目标为空/不覆盖/幂等）→部署→冒烟→恢复业务；回滚排空新实例、保留旧 data 与新私有根，不自动双写；④ JS/offline 保持 temp isolated workspace/断网/无 platform/egress，不挂任何数据域；单测断言 JS 无共享数据挂载 | P0（发布阻塞）；FEAT-04/06 |
| P-39 | 第二轮评审：业务密钥策略冲突：移除平台 `_scan_secrets` 后，内置 `skills/self-skill-review/scripts/check.py:647-661` 的 **SS-R012** 仍把硬编码凭据（`CREDENTIAL_RE`）和内部 URL 一起报 error；平台通过但 Agent 自评仍报凭据问题并反复改配置；`references/rules.md`/`SKILL.md`/`tests/skills/self_skill_review` 依赖该规则 | 两条独立检查链路对 Skill 业务密钥口径不一致 | 统一策略：**保留内部地址/硬编码内部 URL 检查**，移除/放宽 SS-R012 的“硬编码业务凭据”报错（业务密钥允许），同步 `check.py`、`references/rules.md`、`SKILL.md`、`tests/skills/self_skill_review/test_check.py` 与 fixtures；平台 Owner 凭据保护仍按平台规范/canary（不做 Skill 包扫描） | P0；FEAT-05/06 |
| P-40 | 第二轮评审：输出登记提交不确定竞态与最终孤儿：`commit_verification.py:20` 通过新事务查 Artifact 行；若原 COMMIT 仍在处理/连接异常，新事务暂时查不到 → 若据此删已发布最终文件，原 COMMIT 随后成功 ⇒ **有行无文件**；`cleanup_staged` 只清 `.staging`，发布后落行前崩溃产生的最终孤儿无清理；`verify_artifacts_committed=absent` 不足以支持立即删最终文件 | 用“暂时查不到”当“确定未提交”不成立；文件先于行会留无行最终文件 | **提交结果不确定时不得立即删除已发布最终文件**：有限次幂等重试同一 artifact_id 插入/按 id 核实，仍未确定保留文件+孤儿告警；确定未提交/冲突 loser 才清理自己的 key/staged；新增/扩展最终孤儿清理（扫描 `outbound/` 宽限期后按 Artifact 行存在性清理，无新表，更新 `harness-skill#RULE-002` 清理范围）；补故障注入测试（COMMIT 在飞后成功、发布后落行前崩溃、重复/取消）；清理端并发安全另见 P-43（advisory lock/DB 不明跳过） | P0（输出可靠性，随第二批）；FEAT-07/06 |
| P-41 | 第二轮评审：FEAT-02 两分钟目标可行性：基线 813s，理想完全并行下 4/6/8 并发理论下限约 203/136/102s；8 并发到 120s 仅剩约 21s 给不可并行部分，未计限流/重试/鉴权 | 目标未实测即写死会形成不可达验收 | 保留 ≤2 分钟为期望目标，不作当前硬门槛；获取 Skill 源码后实测分阶段耗时（token/auth、单条、不可并行串行段、限流/重试），结合并发上限确认目标；并发/重试/12004 口径不变，不缓存结果 | P1（Skill 需求）；FEAT-02/06 |
| P-42 | 第二轮评审：验证/取消语义边界：固定轨迹回放无法验证实际调用次数下降（只验重建/压缩结构）；合成取消 TOOL 消息是模型可见提示，不能保证模型不再发起外部操作/不重复写 | 回归用错证据/对平台保证过度承诺 | FEAT-01/06 验收改为工作集保留率/实际重复读率/Token/完成率用真实场景 A/B 或人工统计；固定轨迹仅结构测试；FEAT-03 明确合成取消消息不构成外部幂等保证，未知副作用按 `snapshot#RULE-003` 保持未知，人工场景只验不自动重启与未知展示 | P0（验收口径）；FEAT-01/03/06 |
| P-43 | 第三轮复核：最终孤儿清理存在误删窗口——文件已发布但 DB 事务尚未提交（或 COMMIT 在飞），文件超过清理宽限期被扫描为无行并删除，随后原事务提交成功 ⇒ 有行无文件；宽限期只能降低概率；`save(bytes)`/`append_artifact` 也共用 `outbound/`，若绕过同一协议清理覆盖不全 | 清理端与登记端缺少跨进程在途协调；只在登记端“不删最终文件”不足以保护清理端；宽限期不构成并发保证 | ① `publish_staged` 前在专用连接取得按 `(tenant_id, storage_key)` 派生的 PostgreSQL session advisory lock，持有到提交确认/连接结束；② 清理候选先 `pg_try_advisory_lock` 同 key，锁忙（登记/提交/重试在途）跳过；DB 查询失败或提交状态无法确认跳过本轮/候选；持锁后新事务确认无行才删；③ `register`/`save(bytes)`/`append_artifact` 统一经 `OutputArtifactWriter` 共享 outbound 发布协议；④ 无新表/迁移；⑤ E-02 增加清理与 COMMIT 在飞并发、DB 失败跳过、真实孤儿清理 | P0；FEAT-07/06 |
| P-44 | 第三轮复核：迁移顺序与私有根表述矛盾——设计写“先部署新版本、冒烟，再人工迁移长期数据”，新 Skill 可能已写新私有根后旧数据迁移覆盖新数据；`PRIVATE_ROOT=<WORKSPACE_ROOT>/.muad` 实际位于 `WORKSPACE_ROOT` 内、`agent_root` 外，却被写作“workspace 根外” | 部署与迁移顺序未考虑写入竞争；目录术语把 `WORKSPACE_ROOT` 与 `agent_root` 混为一谈 | ① 全文统一为“位于 `WORKSPACE_ROOT` 内、`agent_root` 外（不在 agent_root 挂载内）”；② 生产顺序改为：排空旧 Runtime/Worker → 确认长期数据归属并备份 → 迁移并校验（先检查目标为空/不覆盖，幂等可重跑，旧 `data/` 保留作回滚备份）→ 部署新 Runtime/Worker → 冒烟验证 → 恢复业务执行；③ 回滚：排空新实例、恢复旧镜像、旧 `data/` 未动、新私有根保留；已恢复写入后的新数据需人工回拷或前向修复 | P0（发布阻塞）；FEAT-04/06 |
| P-45 | 第三轮复核：review 无进展状态未闭合——D-09 规定“新 revision 且改善才重置”，但设计失败矩阵仍写“修改草稿 revision 后重置”；且未区分最近一次检查结果与历史最佳进展；如第 1 次 rev6/errors3、第 2 次 rev7/errors3/findings 变化（允许继续）、第 3 次 rev7/errors3/findings 相同应停止，沿用现 `FailureState` 更新条件可能漏掉第 2 次相同 review；检查点恢复未测 | 仅以 `(revision, errors)` 更新基线，未持久化 findings/errors/warnings 摘要，也未区分 latest 与 best；恢复后状态可能回到旧语义 | ① `FailureState` 按 draft 区分最近一次结果 `last=(revision, errors, warnings, findings 摘要)` 与历史最佳进展 `best=(revision, errors)`，随既有检查点 payload 持久化（无 DB 迁移）；② errors=0 清理状态；同 draft+同 revision+同摘要且 errors>0 第二次直接特判 NO_PROGRESS（冻结 trigger/source）；③ 非相同结果仅在 revision 更新且 errors 严格低于 best 时重置 no-progress 计数并更新 best，否则不重置但更新 last 并按既有阈值计数；④ 明确第 2 次 rev7/errors3/findings 变化允许继续、第 3 次相同停止；⑤ 补检查点恢复测试（恢复后第三次仍停止）及 S-04 场景 | P0；FEAT-01/06 |
| P-46 | 第三轮复核：PRD NFR-REL-01 仍写“长任务取消/超时不产生重复外部写操作”，与 S-12/D-10 已明确的“合成 TOOL 消息仅提供模型可见取消事实、不保证外部幂等”冲突 | 验收口径把模型提示误写成平台保证，外部系统幂等责任归属不清 | 统一为：用户取消或执行中断后，平台不得因历史恢复自动重新调度已取消的执行；未确认的外部副作用保持未知；模型不得在用户未明确要求时自动恢复全量执行；外部系统的写入幂等由对应业务 Skill 负责；同步 PRD NFR/边缘表与设计 NFR/边界说明 | P0（口径）；FEAT-03/06 |
| P-47 | 第三轮复核：Q10 已提出四方向分批，但 PRD/设计功能清单优先级未同步（FEAT-02/05 仍 P0、FEAT-07 仍 P1、FEAT-06 仍固定 P1） | 计划/验收顺序与四方向分批冲突，P0 输出可靠性可能被排后 | 同步两处清单：FEAT-01/03/04/07 P0；FEAT-02/05 P1；FEAT-06 随对应功能交付；按“第一批 P0 执行效率（working/分页/review/取消事实/导出回归）→ 第二批 P0 数据隔离与可靠性（PRIVATE_ROOT/隔离/JS/配额 TTL 迁移/输出登记与孤儿清理）→ 第三批 P1 业务 Skill 性能 → 第四批 P1 业务密钥策略”分批独立验收，平台优化不等待 Skill 源码 | P0（计划同步）；FEAT-01~07 |
| P-48 | 第四轮性能复核：最终孤儿清理若每轮全量扫描 `outbound/`，生产百万文件会产生大量 NFS 元数据访问；若逐文件查询 DB 更严重；挂到高频维护循环或多副本重复扫描会放大开销；若清理占用业务连接池会拖慢正常执行 | 现有 `main.py:395` 仅清 `.staging` 规模很小；新增最终文件清理直接全量扫描会随历史产物增长，且缺少单轮预算、批量查询、单副本互斥与连接隔离 | 改为独立低频率 leader-only 维护节拍（复用现有 `LeaderElector`/`leader_lease` 互斥，单副本）：单轮最多 `ORPHAN_SCAN_MAX_FILES` 个条目 + `ORPHAN_SCAN_TIME_BUDGET_SEC` 秒预算（命名常量，非新配置），确定性 key 前缀分片轮转+leader 内存游标（重启从头仍有界），不缓存全目录；每批一次 `WHERE storage_key IN (...)` 批量查询 Artifact 行（批大小 `ORPHAN_DB_BATCH_SIZE`），禁止逐文件查询；仅对批量无行的疑似孤儿逐个 `pg_try_advisory_lock` + 持锁新事务二次核实后删除；每轮最多占一条连接，拿不到连接/池压力高跳过或退避；不挂高频维护循环/每 Run 路径；补 B-06 大规模历史产物清理测试 | P0（性能防退化）；FEAT-07/06 |
| P-49 | 第四轮性能复核：advisory lock 给小文件首次登记增加预查重+加锁+解锁数据库往返（理论 2ms/次时 1/10/100/1000 文件串行约 6/60/600/6000ms），大量小文件可能抵消流式登记收益；若锁与事务使用不同连接或加锁出现在复制前会放大占用 | 设计未明确锁的获取时点、连接复用与预查重命中路径的性能边界 | ① 仅在 `stage_stream` 完成且校验通过后才获取锁（不覆盖复制阶段）；② 加锁、短事务（查重/插入/提交）、`pg_advisory_unlock` 复用同一次 check-out 的同一物理连接，禁止同一登记同时占两条连接，异常丢弃连接不归还持锁连接；③ 预查重命中直接返回，不加锁/不读文件/不做写事务；④ 三类 outbound writer 同一协议；⑤ 100 小文件批量/高并发输出登记对比当前版本 P50/P95、连接池与锁泄漏，P95 退化 >5% 初步预警（最终门槛按基线波动确认） | P0（性能防退化）；FEAT-07/06 |
| P-50 | 第四轮性能复核：`refresh_usage`/`finish` 收尾已扫描 workspace 用量，扩到 PRIVATE_ROOT 后若两棵树分别全量遍历或每 Skill 单独扫描，40 个 Skill 历史数据积累会让每次执行越来越慢；迁移后旧 `<agent_root>/data` 保留可能形成双副本导致配额重复占用 | 现有 `scan_workspace_usage` 单目录遍历（`workspace.py:214`）与 `refresh_usage/finish` 单次 `to_thread` 调用；直接加第二次扫描会双倍 NFS 元数据开销且无跨树共享预算 | 扩展 `scan_workspace_usage` 支持 `extra_roots`：同一次遍历/同一 pending 栈/共享 file_count、size_bytes 与同一个 `file_limit` 预算（超限提前截断），`finish/refresh_usage` 一次调用一次 `record_usage`；禁止每 Skill 全量扫描、禁止两树各扫再相加、只扫当前 tenant/user/agent 私有前缀；配额按两棵物理树实际字节/文件一次计费（算法不重复计）；迁移后核验 usage 与两树字节和一致；旧数据保留形成第二份物理副本如实计入，需避免重复占用时按 B-05 在验证备份后清理旧源/外置备份；真实 RWX PVC + 40 Skill 大量小文件测试收尾扫描耗时 | P0（性能防退化）；FEAT-04/06 |
| P-51 | 第四轮性能复核：性能防退化缺少明确验收矩阵与预警线，正常 Run/压缩/小文件/大文件/高并发/40 Skill/大规模清理/重复登记八类场景未纳入任务验收 | 只靠设计估算无法发现回归 | 新增 NFR-PERF-08 八项同环境对比验收（短 Run、长会话压缩、100 小文件 P50/P95、16MiB 内存/事件循环、高并发连接池/锁泄漏、40 Skill 收尾扫描、大规模清理单轮有界+批量查询、重复登记零读）；同环境 P95 退化 >5% 为初步预警线，最终门槛按基线波动确认；新增人工/压测场景 B-06 与任务测试声明，未实测前不宣称性能结论 | P0（验收要求）；FEAT-04/06/07 |
| P-52 | 产品否决 FEAT-04 按 `skill_key` 强制隔离与 `PRIVATE_ROOT`（v0.11）：同用户同 Agent 下多 Skill 共享 `data/` 是业务能力；强行隔离会使“企业信息→威胁情报→事件分析→卡片”等既有流程失效，并引入数据迁移、双目录扫描、发布排空、回滚切换与额外复制/查询开销 | 前几轮把“40 Skill 共用 data 撞名”当成缺陷并扩大为路径迁移；未先确认用户数据共享是核心业务能力；跨 Agent 边界也未确认 | **撤回隔离方案，保留现有 `<tenant>/<user>/<agent>/data` 共享**（跨 Agent 仍隔离，用户级跨 Agent 共享另评）；取消 PRIVATE_ROOT/按 skill_key 目录/双目录配额与 TTL 扫描/历史迁移/排空发布/回滚切换；仅保留草稿目录隐藏与拒绝、JS 离线隔离、outputs/deliverables 隔离；用开发规范处理共享目录命名/缓存子目录/原子写/按需并发控制；新增 NFR-REG-01 与 B-07～B-16 回归 | P0（范围修正）；FEAT-04/06 |
| P-53 | 共享数据之外的未决边界：跨 Agent（同用户不同安全分析/情报/报告 Agent）是否共享；长期业务数据与 TTL 清理是否区分；草稿测试读取正式业务数据是否提供显式授权/快照；共享目录中业务密钥可见范围 | 这些决定数据归属、生命周期、权限和共享范围，不能由效率优化擅自改变；现有 TTL 可能清理长时未用 Agent 的工作区（含 data/），属现有风险 | 本轮按已确认口径保持 `tenant+user+agent` 共享、不改变数据生命周期/TTL、保留草稿隔离；跨 Agent 共享、长期数据持久化、草稿测试读取正式数据、共享密钥隔离全部列为后续独立评估（PRD Q13～Q15/P-52）；文档标注各风险与不宣称解决 | 后续评估（不阻塞本轮）；FEAT-04/05 |
| P-54 | 共享数据被其他 Skill/用户修改后的重读：若文件已更新，同参数再次读取是必要读取；若沿用强制去重会读旧内容 | 共享目录下文件版本变化是常态；需避免把合理重读算成无效重复 | 已撤销 RunReadLedger 强制短路；FEAT-01 只做 working 优先/分页/降级提示；验收将文件版本变化后的重读排除出无效重复统计（以版本/checksum/内容变化判定）；回归场景 B-08/B-09 | P0（验收口径）；FEAT-01/06 |
| P-55 | 共享底层组件回归范围被低估：`OutputArtifactWriter` 同时服务 Skill 输出、图片/附件交付、ZIP、Skill 包导出、执行记录导出、`append_artifact` 新版本；`WorkspaceStore`/`failure`/`context_builder` 也在多链路共享；修改可能影响下载/IM 发送/重复登记/历史版本读取等既有能力 | 只按 FEAT-07 自身用例验证会漏掉其他调用方；第一批执行效率与第二批输出可靠性若同时上线难定位回归 | 新增 NFR-REG-01 既有能力防回归原则：覆盖全部调用方相关回归（B-07～B-16），重点覆盖图片/附件/ZIP/导出/追加/下载/IM/重复登记/历史版本；第一批与第二批独立验收；共享文件修改后的合理重读不计无效重复 | P0（防回归）；FEAT-01/04/06/07 |
| P-56 | 取消事实可能误伤正常异步执行：仅凭缺少 TOOL_CALL 结果无法区分用户取消、进程异常中断、后台工具仍在执行、结果延迟到达、用户要求继续 | 若不区分状态，会把仍在执行的异步任务误标为已取消并阻止正常等待/续接或丢失真实迟到结果 | 明确状态矩阵：用户明确取消→不自动恢复；进程异常中断→保持结果未知；后台工具仍在执行→保留正常等待/续接；工具结果延迟到达→接收真实结果；用户明确要求继续→按正常流程执行；仅当存在 CANCEL/确认中断事实才合成未完成 TOOL 未知/取消提示，保持 RULE-003/005/008，补 S-12/E-05/B-13 回归 | P0；FEAT-03/06 |
| P-57 | Review 自动停止边界：同 revision 同摘要第二次停止可能误伤用户明确要求再次复核或不同检查规则/发现项变化；用户新消息/新 Run 与同一 Run 自动重试需区分 | 早期设计把“第二次相同即停”作为全局行为，未明确显式用户请求/不同检查规则/新 Run 的边界 | 停止只针对同一 Run 内自动重复 review 的同 draft+同 revision+同 findings/errors/warnings 摘要且 errors>0；用户新消息/新 Run/明确要求复核重新获得一次检查；findings/warnings/检查摘要变化不判相同；保留检查点恢复语义，补 S-04/B-14 回归 | P0；FEAT-01/06 |
| P-58 | 共享目录业务密钥可见范围与平台密钥边界：业务密钥写入共享 `data/` 后同 Agent 其他正式 Skill 可读取；平台自身 Owner 凭据必须严格隔离 | 密钥放宽 + 共享数据叠加可能让业务密钥跨 Skill 可见，或被误混入平台凭据 | 按产品口径业务密钥不拦截、不强制脱敏；明确同 Agent 共享可见范围，建议 Skill 自身密钥放独立子目录/明确共享范围；平台 Owner 凭据不得入共享目录/日志/导出，保留 redaction/canary；共享密钥隔离机制后续单独评估（Q15） | P1（边界说明）；FEAT-04/05 |

---

> **v0.11 撤回说明**：P-16/P-17/P-18/P-38/P-44/P-50 中关于按 `skill_key` 隔离、PRIVATE_ROOT、双目录配额/TTL 扫描、历史迁移与排空发布的建议/设计已由 P-52 撤回；当前以“保留现有 `tenant+user+agent` 共享 data、仅草稿保护/JS隔离/输出隔离”为准，保留这些行仅作历史记录。

## 3. 用户与场景

### 3.1 目标用户

| 维度 | 内容 |
|------|------|
| **用户画像** | MSS 值班/运营人员（如孟翔）：在企微对话中要求排查/统计安全事件、查询情报、生成响应计划；同时在平台上创建/维护自建 Skill 草稿。 |
| **使用场景** | 用 8 月真实事件快速验证 `incident-auto-response`；需要准确、可预期、可中止的长任务执行；回答“为什么慢”时只解释现状；创建/维护自建 Skill 草稿并在草稿与正式发布间保持一致语义。 |

### 3.2 用户故事

| 编号 | 用户故事 | 优先级 |
|------|---------|--------|
| US-01 | 作为安全运营人员，我希望提交一次“8 月事件 → 情报 → 计划”全量查询后能在可接受时间内拿到完整结果，并且运行前收到基于实时指标数的真实预计耗时 | P0 |
| US-02 | 作为安全运营人员，我希望 `/stop` 或“先别执行，只告诉我原因”能立即停止/不启动长任务并得到解释，以便不被反复启动的全量任务占用 | P0 |
| US-03 | 作为 Skill 作者/对话用户，我希望 Agent 不要在上下文丢失后反复读同一文件、反复 review 同一未修改草稿、反复搬运草稿沙箱文件，以便一次任务在少量轮次内收敛 | P0 |
| US-04 | 作为 Skill 作者/平台管理员，我希望每个 Skill/草稿的数据目录语义一致且真正隔离：正式 Skill 互不覆盖、草稿测试数据不被 workspace/其他 Skill 看到、并发执行不互相破坏，跨 Skill 交换走明确输出/产物 | P0 |
| US-05 | 作为 Skill 作者，我希望 Skill 自带的业务配置/密钥（如情报源 apikey）可以随 Skill 包、草稿或数据目录上传、保存并被脚本读取，平台不因此拦截或脱敏；同时平台自身的模型/Bot/MCP 凭据仍按既有安全规范保护 | P0 |
| US-06 | 作为平台运维/管理员，我希望用现有 Run 导出即可验证修改效果（含可核验冻结预算），不引入额外数据库写入或性能退化 | P1 |

---

## 4. 功能需求

### 4.1 功能清单

| 功能ID | 功能名称 | 功能描述 | 优先级 | 来源用户故事 |
|--------|---------|---------|--------|-------------|
| FEAT-01 | 上下文压缩与重复读治理 | 配置线已关闭；`fit_history` 先 `working` 后 `older`（保护当前 Run 工作集）、降级占位改写、`skill_draft read` 纯文本行分页与引用提示、review revision+findings 摘要第二次相同即停、导出脱敏与事件/去重统计口径修复；撤销 RunReadLedger 可见性短路 | P0 | US-03、US-06 |
| FEAT-02 | `incident-auto-response` 单 Skill 冷查询性能 | 在现有 `auto` 流程内对 85 条指标做受控并发查询并复用现有 token 缓存/重试/12004 处理；不缓存情报结果；输出完整结果（Skill 源码待 Console 草稿导出，独立需求承接） | P1 | US-01、US-03 |
| FEAT-03 | ETA 与指令遵循 | 长任务前说明依据实时指标数的预计耗时；用户明确“不执行/只解释/先停”时不调用执行工具；全量执行不得在解释类追问中自动重启；取消回执 + `context_builder` 为未完成工具调用合成“已取消/结果未知”事实；修改 `SKILL.md` 指引 | P0 | US-01、US-02 |
| FEAT-04 | 工作区与数据管理（保留共享，裁剪版） | 保留现有 `<tenant>/<user>/<agent>/data` 共享（同 Agent 所有正式 Python Skill/会话/定时任务共享，跨 Agent 隔离）；撤销 PRIVATE_ROOT/按 skill_key 隔离/双目录扫描/历史迁移/排空发布；草稿 `draft-tests`/`skill-drafts`/`.draft-activity` 原位隔离，workspace/宿主拒绝草稿前缀（正式 Skill 不暴露草稿）；JS/offline 不挂共享数据（RULE-020）；共享数据文件命名/独立缓存子目录/原子写/按需并发规范；outputs/deliverables 隔离不变；TTL/跨 Agent/草稿读正式数据/共享密钥边界另评 | P0 | US-03、US-04 |
| FEAT-05 | Skill 配置/密钥上传与支持（含移除扫描） | 移除 `skill_validator._scan_secrets`/`SECRET_SCAN`/`SECRET_DETECTED` 在导入/version/review/submit 的拒绝及 UI/测试/规范项；Skill 文件上传/保存/读取/执行原样不限制；平台全局日志/事件/导出仍按既有脱敏；修订 `secret` 两条规则与过时描述 | P1 | US-05 |
| FEAT-06 | 回归验证 | 复用现有 Run 导出与测试框架验证：working 优先/分页/review/取消事实、85 指标并发、数据域隔离与隐藏/宿主拒绝、Skill 密钥上传（Skill 包 validator 原 SECRET 用例转正；定时任务 Draft 扫描保持拒绝）、输出登记顺序/去重/清理/性能；不新增数据库表/迁移/审计写入 | 随对应功能交付 | US-06 |
| FEAT-07 | Skill 输出收尾登记链流式化与 IO 优化 | 复用 `open_file_no_follow` + `NfsArtifactStore.stage_stream/publish_staged`；文件先于行发布，短事务查重+插入；`stage_stream` 校验完成后才加锁，加锁/短事务/解锁同一物理连接（禁止双连接），预查重命中零读不加锁；孤儿清理独立低频 leader-only 有界分批+批量查询（仅疑似孤儿锁+二次核实、单连接不挤占业务池）；消除整文件内存/第三次哈希/事件循环同步写/事务内文件 IO；`FinalMediaRegistrar`/`save(bytes)`/append 移出事件循环并统一 outbound 发布/清理协议；共享 PVC 实测基线与八项性能防退化验收 | P0 | US-06 |

#### FEAT-01: 上下文压缩与重复读治理

- **描述**：配置已达上限且已生效（251904/32768），本 FEAT 不再调数值；修正 `fit_history` 填充优先级（先 `working` 当前 Run，再 `older` 历史），保留分页/占位/review/导出可观测的最小修复；**撤销 RunReadLedger 可见性短路**（runner `_compacted` 无接缝、降级/外置/预览状态无法按 call_id 判可见、主循环分支不命中）。
- **验收标准**：
  - [ ] 记录并关闭配置事实：冻结快照核验 `history_budget_tokens=251904 / persist_threshold_bytes=32768`；不新增/调整配置项，不改变压缩/外置核心实现、冻结/恢复机制。
  - [ ] **`fit_history` 填充优先级修复（已验证机制缺陷，不宣称重复读主因已证实）**：保护 prefix/pinned/head/锚点与最新完整工具轮后，**先按 newest-first 填 `working`（当前 Run 工具结果），再用剩余预算填 `older`（历史对话）**；仍不足时才降级/丢弃并保持 `snapshot/harness-snapshot#RULE-001` 可见记录；不新增表/配置/runner seam；`tests/agent_core/test_context_compactor.py` 增合成用例（older 超预算 + working 工具结果，断言 working 保留）；**重复读归因验证**：同时采集工作集保留率、实际重复读取率、Token 消耗、任务完成率（真实 Run A/B 或人工场景），不把固定轨迹回放/压缩事件数当作实际调用次数下降；`a64b2da8` 重复读早于首次降级记录、427 次重复在无降级 Run 等反证保留在 PRD 记录。
  - [ ] 修复导出脱敏与统计：`history_budget_tokens` 加入 `_DIAGNOSTIC_TOKEN_KEYS`；导出/指标拆分丢组、marker-only、degraded、summary，并区分 `degraded_occurrences`（每请求事件）与 `degraded_unique_results`（按 tool_call_id/资源版本去重，payload additive 增 `degraded_call_ids`）；**保留 `partial` 有意命名不改**。
  - [ ] 降级占位文案改写：不再无条件“用原参数重新读取”；说明内容因预算省略、可按分段/原文入口恢复（同时保持 `read_skill_resource` 有页可续）。
  - [ ] `skill_draft read` 支持 `offset_line/limit_lines`（与 `read_skill_resource` 同语义）：在 `muad_skill_sdk.skill_resources` 抽纯文本行分页 helper（`line_page` 复用，不写临时文件）；schema `additionalProperties:false` 补字段；Console read 响应 additive 返回 `revision`；**越界 `offset_line` 返回空页/`truncated=false`（不是参数错误），类型/范围非法才参数错误**；`reference_payload` 增加确定性 `read_hint`（`read_attachment(artifact_id, offset, limit)`、单页 20000 字符、cursor/offset 续读），同步外置约定 Spec Delta/机检。
  - [ ] review 修正：`ReviewSignal.review_progress` 扩展携带 findings/errors/warnings 摘要（review 报告已有 `summary.errors/warnings/fingerprint` 与 findings 列表）；`FailureState` 按 draft 区分最近一次检查结果 last=(revision, errors, warnings, findings 摘要) 与历史最佳进展 best=(revision, errors) 并随既有检查点持久化（无 DB 迁移）；`_review_progress` 对同 draft + 同 revision + 同摘要且 errors>0 的**第二次 review 直接特判触发 NO_PROGRESS 停止**（不再依赖 `_count_failure` 的 `MIN_IDENTICAL_FAILURES=2`/阈值 5 计数语义，当前实现第 6 次才触发）；errors=0 清理，非相同结果仅新 revision 且 errors 严格低于 best 才重置计数并更新 best，否则更新 last 按既有阈值计数；同步 RULE-04/S-04/检查点恢复测试。
  - [ ] 旧 Run 冻结配置与行为不受影响；`partial`、工具事件、结果契约不改；基线改为“本轮 working 保留、重复读/本轮 degraded 下降（不承诺 185+ 轮零降级，不声称 `1f9b13ab` 19 次事件消失）”；`a64b2da8`/`0446d3b4`/`1f9b13ab` 作为回归样本。

#### FEAT-02: `incident-auto-response` 单 Skill 冷查询性能

- **描述**：`incident-auto-response` 内嵌事件提取与情报查询（已是用户要求的唯一主流程）；复用既有请求/重试/token 逻辑，对独立指标做受控并发。
- **验收标准**：
  - [ ] 同一 `auto` 命令完成“事件 → 实体 → 情报 → 计划”，输出 JSON 与现有契约一致；不依赖其他草稿文件/数据目录，无手工 `cp`；
  - [ ] 85 条指标冷查询（不缓存情报结果，允许缓存 token、失败重取）不触发 900s 超时；**≤2 分钟保留为期望目标而非当前硬门槛**：先测鉴权/单条/不可并行的串行部分/限流/重试分阶段耗时，结合并发（理想 4/6/8 并发理论下限约 203/136/102s，8 并发到 120s 仅剩 ~21s 不可并行余量）确认后可接受门槛；并发度有上限并保留失败/12004 统计口径；
  - [ ] 先探测情报接口限流；并发度可配置/可降低；运行前按未缓存指标数 × 单条实测耗时给出真实 ETA；
  - [ ] 情报配置随单 Skill 的配置/密钥文件（包内、草稿或 `SKILL_DATA_DIR`）上传并由脚本读取，不要求脱敏/拦截，不依赖其他草稿文件；
  - [ ] 不新增平台通用进度/事件框架；若并发后冷跑时长仍不可接受，另开需求评估长任务进度机制。

#### FEAT-03: ETA 与指令遵循

- **描述**：约束 Agent 在长任务与“只解释”场景的行为，修正错误承诺和重复执行。
- **验收标准**：
  - [ ] 用户消息含“不执行/只解释/先别干活/不要跑”等语义时，Run 不发起 `execute`/draft 全量执行，只基于已有结果解释；
  - [ ] 发起全量前给出真实预计（实时查询指标数 × 单条实测耗时；不再用缓存命中值承诺冷跑时间）；
  - [ ] 同一会话内解释“为什么慢”时不得再次启动全量脚本；`/stop` 后不自动恢复同一全量执行；
  - [ ] 取消后给用户明确回执；在 `context_builder` 对未完成工具调用（按后续 `CANCEL` 事件区分用户取消/执行中断）生成合成 TOOL 事实：保持 `snapshot/harness-snapshot#RULE-003/008`（结果未知、不写成成功/失败）并附“用户已停止，未再次明确要求不得自动恢复全量执行”；补单测覆盖当前 `_paired_tool_results/_tool_exchange` 会丢弃未完成调用的缺口；**明确边界：合成消息是模型可见事实/提示，不构成平台对“外部操作不重复”的强制保证**（模型仍可能尝试；未知副作用须按 RULE-003 恢复/幂等口径处理）；沿用 killpg，不新增进度框架；
  - [ ] 修改 `incident-auto-response` 的 `SKILL.md` 指引承载这些规则；验收以人工场景 + 固定提示词回归记录为准，不把模型 100% 确定性写成机检门槛；Skill 源码（FEAT-02/03 的脚本部分）待 Q-03 确认后由独立需求承接，本需求先落地平台侧取消事实/回执。

#### FEAT-04: 工作区与数据管理（保留共享，裁剪版）

- **描述**：按产品确认，撤销按 `skill_key` 强制隔离数据目录与 `PRIVATE_ROOT` 方案，保留现有正式 Python Skill 共享 `<tenant>/<user>/<agent>/data`（同 Agent 所有正式 Skill、会话、定时任务共享；不同 Agent 隔离；跨 Agent 共享另立评估）。保留草稿隔离（`draft-tests/<draft_id>/data`、`skill-drafts/`、`.draft-activity` 原位）、JS/offline 隔离（`harness-skill#RULE-020`）与 outputs/deliverables 按执行隔离；草稿目录保护（workspace/宿主工具隐藏/拒绝）保留。用开发约定解决共享目录中的命名与并发问题，不在本轮改变用户数据 TTL/生命周期。
- **验收标准**：
  - [ ] **共享能力保持**：同用户、同 Agent 下所有正式 Python Skill/会话/定时任务继续共享 `<agent_root>/data`；跨 Agent 仍隔离；原业务流程（如企业信息 Skill 写 `data/companies.json`，事件分析/情报/卡片 Skill 直接读取）保持可用；不创建 PRIVATE_ROOT/`.muad`，不按 `skill_key` 切目录；无历史数据迁移、无排空发布、无双目录配额/TTL 扫描。
  - [ ] **草稿目录保护**：`skill-drafts/`、`draft-tests/<draft_id>/data`、`.draft-activity` 原位保留不迁移；workspace shell 用 bwrap 空挂载/tmpfs 隐藏 `skill-drafts`/`draft-tests`；宿主共享 `resolve_workspace_path/resolve_workspace_file` 拒绝这些前缀及 canonical symlink 目标；正式 Python Skill 保留共享 `data/` 访问但不暴露草稿目录（如经现有 bwrap 挂载隐藏）。
  - [ ] **文件管理规范**：统一更新 `self-skill-creator`/`self-skill-review` 与 docs：业务数据允许跨 Skill 在共享 `data/` 共享；Skill 自身缓存/临时状态建议放独立子目录（如 `cache/<skill_key>/`）；文件更新用同目录临时文件+`os.replace` 原子替换；涉及并发读改写的业务数据按需版本检查或互斥更新，平台不强制按 Skill 限制目录访问。
  - [ ] **隔离边界不变**：草稿测试数据按 `draft_id` 隔离；正式 JS/offline 保持断网 temp isolated workspace、不挂共享工作区/技能数据（`RULE-020`）；`outputs/` 与 `deliverables/` 各自按执行隔离保持现有契约；不统一物理根。
  - [ ] **未决项单列（不扩大本轮）**：跨 Agent 数据共享（当前保持 `tenant+user+agent`）、长期业务数据与 TTL 生命周期、草稿测试读取正式业务数据的显式授权/快照、共享数据中业务密钥可见范围，均记录开放问题单独评估；本轮不改变现有 TTL/清理策略。
  - [ ] **规范/文档同步**：`artifact/harness-skill` 数据域/草稿测试条款改为“正式共享 + 草稿保护 + JS 隔离 + 开发约定”，同步 `docs/operations/sandbox-solution.md`、`legacy-skill-migration.md` 与 Skill 指引；不做旧路径兼容/双路径。
  - [ ] **共享业务密钥边界**：Skill 自带业务密钥允许上传/保存/读取；若写入共享 `data/`，同 Agent 下正式 Skill 均可能读取（属于共享范围），建议 Skill 自身密钥放独立子目录或明确共享范围；平台 Owner 凭据不得进入共享目录，也不因此新增平台拦截/脱敏。

#### FEAT-05: Skill 配置/密钥上传与支持（含移除扫描）

- **描述**：按产品口径，Skill 自带业务配置/密钥支持随 Skill 包、草稿、`SKILL_DATA_DIR` 上传、保存、读取、执行，平台不要求脱敏、不拦截、不新增注入通道；同时移除现有代码拦截并修订规范边界；平台自身 Owner 凭据规范与全局日志/事件/导出脱敏不变。
- **验收标准**：
  - [ ] **代码改动面（不是只改 Spec）**：移除 `console-platform/.../skill_validator.py:_scan_secrets` 在 `validated_package`（导入/新版本）与 `review_package`（草稿 review/submit）中的拒绝；移除/调整平台 Skill 包 `SECRET_SCAN` 检查、`SECRET_DETECTED` 文案/错误码映射及对应测试/前端契约：`tests/console_skill/test_validator_boundaries.py:195-209`、`test_import_api.py:49-52`、`test_javascript_package.py:93`、`tests/frontend/test_skill_module_contract.py:60`；同步 `harness-skill.md:66` 导入失败原因清单（删除 Skill 包“命中密钥扫描”）。另保留定时任务 `schedule_drafts.scan_draft_secrets` 对 instruction/name/context/payload 的 `SCHEDULE_DRAFT_INVALID/SECRET_DETECTED` 拒绝（含 `tests/agent_worker/test_scheduled_v2_drafts.py:1043`），不属于 Skill 业务密钥放宽范围。
  - [ ] Skill 包导入、草稿 `skill_draft write`/`read`/review/submit、`SKILL_DATA_DIR` 读写、运行时脚本读取支持包含业务密钥的配置文件（如 `config/ti_source.json`），不因含密钥被拒绝、替换或打码；模型将配置/密钥写入命令参数/工具调用时不新增拦截或脱敏限制；不新增注入机制。
  - [ ] 修订 `secret/harness-secret` **两条规则**：`RULE-secret-001` 仅约束平台 Owner 凭据（模型 `api_key`、Bot `secret`、MCP `auth_secret`、用户/共享凭据）不得进日志/Snapshot/Prompt/API 响应；`RULE-001` 仅约束平台 Owner 密钥不得进 CanonicalEvent/tool_call_audit/egress_audit/model_invocation_audit/IM 出站；**Skill 自带业务配置/密钥不在禁令范围**，允许上传/保存/读取/执行；同步 canary 机检范围；修正 `harness-secret.md:33` 过时“无密钥扫描”描述。
  - [ ] S-08/PRD 措辞明确：**文件上传/保存/读取/执行原样不限制；平台全局日志、CanonicalEvent、审计、导出仍按既有 redaction 打码**（保留平台自身凭据保护）；接受“移除包扫描后平台 Owner 凭据误贴 Skill 包不再机检拦截，规范禁令仍保留”的安全取舍。
  - [ ] **同步内置 `self-skill-review` 的 SS-R012**：`skills/self-skill-review/scripts/check.py` 当前对硬编码凭据和内部 URL 一起报 error（`SS-R012`），会导致平台通过后 Agent 自评仍报凭据问题并反复改配置；修订为：**保留内部地址/硬编码内部 URL 检查**，移除/放宽业务凭据硬编码报错（统一业务密钥策略），同步 `skills/self-skill-review/references/rules.md`、`SKILL.md`、`tests/skills/self_skill_review/test_check.py` 与 fixtures；平台 Owner 凭据保护仍按平台规范/canary。
  - [ ] 情报配置由 `incident-auto-response` 自身配置或 `SKILL_DATA_DIR` 读取，单次配置即可，不再要求跨草稿复制；缺失/错误由 Skill 显式报错，不静默回退。
  - [ ] 明确共享数据中的密钥边界：Skill 自身业务密钥建议放独立子目录/明确共享范围；同 Agent 共享 `data/` 中已有业务密钥对所有正式 Skill 可见；平台 Owner 凭据禁止进入共享目录/日志/导出；平台不新增业务密钥拦截或脱敏，但保留全局平台凭据 redaction 与 canary。

#### FEAT-06: 回归验证

- **描述**：用现有工具与导出验证结果，不新增持久化。
- **验收标准**：
  - [ ] 自动化测试覆盖：`fit_history` working 优先（合成用例 + a64b2da8 形状序列回放）、降级占位改写、`skill_draft read` 纯文本分页/越界 offset 空页语义/`reference_payload` 提示、review findings 摘要第二次触发 NO_PROGRESS、取消事实合成 TOOL 消息；85 指标并发结果/失败统计；数据域隐藏/宿主解析器拒绝/并发隔离/配额 TTL；Skill 包 validator 原 `SECRET_DETECTED` 用例改为允许 Skill 密钥上传/读取，定时任务 Draft 原拒绝用例保持拒绝；指令遵循文本场景；
  - [ ] **性能防退化矩阵（同环境对比/留档，不将未压测估算当结论）**：普通短 Run 端到端耗时无明显退化；长会话压缩同预算耗时无明显退化；100 个小文件登记对比现有版本 P50/P95；16MiB 文件登记内存下降、事件循环不阻塞；高并发输出登记无连接池耗尽、无锁泄漏；40 个 Skill 数据域收尾扫描耗时可控（与单树基线对比，合并一次遍历）；大规模历史产物清理单轮工作量有界且 DB 批量查询；重复产物登记命中后零文件读取；同环境 P95 退化超过 5% 作为初步预警线，最终门槛结合实际基线波动确定。
  - [ ] **NFR-REG-01 既有能力防回归**：普通对话/短会话、长会话跨轮业务约束与历史附件、多 Skill 共享与历史数据、定时任务连续执行与状态恢复、Worker 后台执行/重试/续接、图片/附件/ZIP/导出/IM 交付、异步工具延迟返回与取消区分、self-skill-creator/self-skill-review 完整闭环、现有卡片 Skill 2.6.3 真实业务（若可得）、高并发 Run/连接池/维护任务互不挤占；全部输出登记调用方（Skill 输出、图片/附件、ZIP、导出、文件追加）需覆盖下载/IM/重复登记/历史版本读取回归（B-07～B-16）。
  - [ ] 使用本次问题 Run（`0446d3b4`、`1f9b13ab`、`a64b2da8`、`4eba7489`、`63a9f076`、`7639d374`、`d11e3d6b`、`bb045961`、`54bf2d9e`、`6b090e9e`、`9dfc7448`、`0098d508`，以及新导出 `e12e78cc`/`9e52a574` 如可获取）对应的场景做人工/导出验收；**固定轨迹回放只验证重建/压缩结构，不验证实际模型调用次数下降；实际重复调用率/Token/完成率用同一任务真实 Run A/B 或统计样本验证**；
  - [ ] 无新增表、迁移、审计写入或平台事件；对比总轮次、总 token、端到端耗时无退化；数据域路径解析不增加 DB IO；**输出登记新增一次既有索引预查重查询在 NFR 如实记录**；平台凭据 canary 既有用例不回归；
  - [ ] 导出统计回归区分 `degraded_occurrences` 与 `degraded_unique_results`（additive `degraded_call_ids`）；`partial` 有意命名保持并加测试；`history_budget_tokens` 可见；
  - [ ] 输出登记性能/内存回归：16MiB 文件登记峰值内存 O(chunk)（不再整文件 `bytes`）、同一文件最多 2 次 SHA-256（collect + 登记流式校验各一次）、文件复制在 `to_thread` 且不持 PG 事务/不阻塞事件循环、重复登记（已有 checksum 的 `OutputFile`）零读，路径交付仍先算 checksum；`open_file_no_follow` 打开；输出 artifact 校验和/不可变/提交失败清理语义不变；真实共享 PVC 16MiB×并发吞吐基线记录（容量评估，不作为 CI 硬门槛）。

#### FEAT-07: Skill 输出收尾登记链流式化与 IO 优化

- **描述**：在不改变输出可信校验、不可变发布、重复登记去重与交付契约的前提下，把 Runtime 收尾登记从“整文件 bytes + 重复哈希 + 事件循环/事务内同步写”改为复用既有流式原语；同时记录共享 RWX PVC 吞吐约束与 Skill 侧写入规范。
- **验收标准**：
  - [ ] 复用现有 `open_file_no_follow` + `NfsArtifactStore.stage_stream` / `publish_staged` / `discard_staged` / `cleanup_staged`（不新增第二套不可变发布原语、不新增表/配置）；`SkillOutputArtifactRegistrar.register` 以 `OutputFile.path/size/checksum` 为输入流式登记，不再调用 `_read_output_snapshot` 把整文件读入 `bytes`；从受信根 no-follow 打开。
  - [ ] 消除重复哈希：登记流式读取时计算并校验一次 SHA-256（与 `OutputFile.checksum`/size 比对，保留 TOCTOU 校验），`OutputArtifactWriter` 构造行时复用已校验的 `checksum/size`，不再对同一内容第三次哈希。
  - [ ] **定稿流程顺序、提交不确定与孤儿清理**：① 先做一次既有索引短查询查重（`relative_path + checksum` 命中即返回既有 artifact，不读文件；新增一次查询记录在 NFR）；② 未命中：`to_thread` 流式暂存校验（不持 PG 事务、不阻塞事件循环）；③ **文件先于行 + 在途锁（性能约束）**：**`stage_stream` 流式复制完成且校验通过后才获取锁**；`publish_staged` 发布前在同一次物理数据库连接上取得按 `(tenant_id, storage_key)` 派生的 PostgreSQL session advisory lock（固定 namespace，无新表；不持有行事务，锁持有到提交确认或该连接结束）；该同一物理连接继续完成短事务查重/插入/提交与锁释放（`finally pg_advisory_unlock`，异常丢弃连接），**一个登记操作不得同时占用两条数据库连接**；预查重命中直接返回，不加锁、不读文件、不做写事务；只有未命中才承担锁开销；`publish_staged` 发布唯一 storage_key（每个尝试唯一 artifact_id，不覆盖/不阻塞赢家），再进短事务查重 + `ON CONFLICT` 插入/回读；④ 重复/冲突/确定未提交失败/取消：清理自己的已发布 key + staged（不碰 winners）；**提交结果不确定（原 COMMIT 仍在飞/连接异常/new tx 暂时查不到）不得立即删除已发布最终文件**（避免“新事务看不到→删文件→原 COMMIT 最终成功→有行无文件”）：保持 advisory lock 下有限次幂等重试同一 artifact_id 插入/按 id 核实；仍未确定则保留文件并记录孤儿告警；需放弃时关闭该专用连接让服务端明确提交或回滚后再释放锁；⑤ **最终文件孤儿清理（与登记并发安全）**：现有 `cleanup_staged` 只清 `.staging`，需增加/扩展对 `outbound/...` 发布后落行前崩溃产生的无行最终文件做宽限期清理（无新表，更新 `harness-skill#RULE-002` 清理范围）；清理候选必须先 `pg_try_advisory_lock` 同一 key：锁被占用（登记/发布/提交/重试在途）跳过；DB 查询失败或提交状态无法确认时跳过本轮/候选不删除；持锁后以全新事务确认 Artifact 行不存在才删除；`register`/`save(bytes)`/`append_artifact` 等所有写 `outbound/` 的路径统一经 `OutputArtifactWriter` 共享发布协议（同一锁+文件先于行），不得绕过；补故障注入测试（COMMIT 在飞后成功、发布后落行前崩溃、清理与未提交 COMMIT 并发、DB 查询失败跳过、重复/取消）；⑥ `FinalMediaRegistrar` 的 `resolve_workspace_file` 进 `to_thread`；`deliver_artifact(path)` 已是 to_thread（不重复改）；⑦ 重复登记零读仅对已有 checksum 的 `OutputFile` 调用成立，路径交付仍需先算 checksum；⑧ 流式后内存 O(chunk)，不新增业务并发锁/配置（仅上述 PostgreSQL advisory lock 协调 outbound 发布与孤儿清理，跨 Pod 有效），除非压测证明 NFS 饱和再评估有界并发。
  - [ ] **孤儿清理并发安全验收**：清理任务与在途登记/未提交 COMMIT 并发时只跳过不误删；数据库查询失败或提交状态无法确认时整轮/该候选跳过并告警；确认真实孤儿在宽限期后删除；覆盖正常登记、`save(bytes)`、`append_artifact` 三类 outbound 写入方；E-02 场景与故障注入测试通过。
  - [ ] **孤儿清理有界执行（防 NFS/DB 性能倒退）**：清理不挂在现有高频维护循环或每 Run 路径，使用独立低频率 **leader-only** 维护节拍并复用现有 `LeaderElector`/`leader_lease` 互斥（多副本只有一个扫描者）；单轮最多扫描 `ORPHAN_SCAN_MAX_FILES` 个目录条目且受 `ORPHAN_SCAN_TIME_BUDGET_SEC` 时间预算约束（命名常量，非新配置），采用确定性 key 前缀分片轮转 + leader 内存游标，达上限立即让出，不缓存全目录清单；每批用一次 `WHERE storage_key IN (...)` 批量查询 Artifact 行（批大小 `ORPHAN_DB_BATCH_SIZE`，**禁止逐文件查询 DB**）；仅对批量查询无行的疑似孤儿逐个执行 `pg_try_advisory_lock` + 持锁全新事务二次核实后才删除；DB 查询失败或提交状态无法确认跳过本轮/候选；每轮最多占用一条数据库连接且拿不到连接/池压力高时跳过或退避，不挤占正常业务连接池；不得为清理新增表/配置/连接池。
  - [ ] **小文件批量/高并发登记性能验收**：100 个小文件登记对比当前版本 P50/P95（锁开销只发生在 `stage_stream` 完成后，加锁/短事务/释放同一物理连接）；高并发输出登记无连接池耗尽、无 advisory lock 泄漏（测试后 PG advisory locks 归零）、不阻塞事件循环；重复产物登记预查重命中零文件读取且不加锁；同环境 P95 退化超过 5% 作为初步预警线，最终门槛按实际基线波动确认。
  - [ ] **共享 OutputArtifactWriter 调用方回归（NFR-REG-01）**：覆盖 Skill 输出文件、图片/附件交付、ZIP 归档、Skill 包导出、执行记录导出、`append_artifact` 新版本生成；验证下载、IM 发送、重复登记、历史版本读取、同名不同内容/追加版本不被误去重，行为与原契约一致。
  - [ ] 部署约束落档：workspace 与 artifacts 为两块独立 RWX PVC，跨卷只能“一次读 + 一次写”流式搬运，不做跨卷硬链接/移动假设；记录两块 PVC 的 16MiB×并发吞吐基线；Skill 侧指引最终文件直接流式写 `SKILL_OUTPUT_DIR`（同目录临时文件+`os.replace`），不再 data→output 重复复制。
  - [ ] 同 writer 其他同步路径收口（P-31）：`OutputArtifactWriter.save(bytes)` 的文件哈希/写入移出事件循环（`to_thread` 或复用流式原语）；`append_artifact` 的整文件读写在事件循环外/有界；统一经 `OutputArtifactWriter` 的 outbound 发布协议（同一 advisory lock + 文件先于行 + 删行清理），保持不可变、去重、失败清理语义，不新增表/配置/新原语。

### 4.2 边缘情况

| 场景 | 预期行为 |
|------|----------|
| 用户中途 `/stop` 或发“别执行” | 现有取消机制终止当前 Run 并确认进程组回收；平台不得因历史恢复自动重新调度已取消执行；后续解释类消息不自动发起全量执行；已产出结果保留；下一 Run 带取消事实（模型可见提示，未确认外部副作用保持未知，外部写入幂等由 Skill 负责） |
| 85 条情报查询中部分 12004/401/超时 | 保持现有未知/失败与重试口径；token 失效时刷新，情报结果不缓存；并发不改变业务结论 |
| 并发触发情报接口限流 | 受控并发上限可配置/可降低；失败重试与统计完整，不静默丢记录 |
| 新会话上下文接近预算（已达上限） | `fit_history` 先填当前 Run `working` 再填历史 `older`，保留最新完整工具轮与当前阶段；本轮读取尽量保留；仍不足时按既有可见降级；零工具 Run 摘要成本可观测 |
| 多 Skill 共享 tenant+user+agent、并发执行 | 同 Agent 所有正式 Python Skill/会话/定时任务共享 `<agent_root>/data`；跨 Agent 隔离；共享业务数据可跨 Skill 读写；Skill 自身缓存/临时状态建议独立子目录；同目录临时文件+`os.replace` 原子写，并发读改写按需版本检查/互斥；平台不按 Skill 限制目录/不加分布式锁；共享文件修改后的重读有效 |
| 草稿测试与正式 Skill 切换 | 正式 Skill 保留共享 `<agent_root>/data`（无 skill_key 切分）；草稿按 `draft_id`（`draft-tests/<draft_id>/data` 原位隔离）；`skill-drafts/`、`draft-tests/`、`.draft-activity` 原位不迁移；workspace/skill/宿主工具隐藏或拒绝草稿前缀；草稿发布不迁移测试数据 |
| 旧 `<agent_root>/data` 升级 | **保持原位共享数据，无路径迁移、无归档/丢弃变化**；正式 Skill/会话/定时任务继续读取现有 `<tenant>/<user>/<agent>/data`；TTL/清理生命周期本轮不变（长期业务数据持久化与 TTL 分开评估另行记录）；草稿/测试数据/`.draft-activity` 原位不变；共享文件被其他 Skill 修改后的重新读取视为有效读取，不计入无效重复统计 |
| Skill 配置含 apikey | 允许随 Skill 包、草稿、`SKILL_DATA_DIR` 上传、保存、读取、执行；移除 `SECRET_DETECTED` 扫描拦截；平台全局日志/导出仍按既有 redaction 打码；不新增注入机制 |
| 多草稿历史遗留 | 只保留用户确认的 `incident-auto-response`；不自动删除用户其他 Skills |

---

## 5. 非功能需求

| 指标ID | 类型 | 要求 |
|--------|------|------|
| NFR-DBIO-01 | 数据库 IO | 本需求不新增表、列、迁移或写入路径；不新增进度/审计事件写库；上下文配置复用 Run 冻结与现有导出读取；工作区路径复用现有 `WorkspaceLayout`（同 Agent 共享 `data/`）为纯内存计算，不新增 workspace 查询/行；输出登记去掉事务内文件复制并缩短事务持有时间，查重沿用既有查询（**新增一次既有索引预查重查询 + 常数次 session advisory lock/unlock，如实计入**）；孤儿清理对超宽限期候选分批扫描并批量查询 Artifact 行（禁止逐文件查询），仅对疑似孤儿 try-lock+二次核实；DB 不可用/提交状态不明跳过，不复用业务连接池高峰 |
| NFR-PERF-01 | 性能 | 冷全量 85 指标：≤2 分钟为期望目标而非当前硬门槛（基线 813s；理想 4/6/8 并发理论下限约 203/136/102s，8 并发到 120s 仅约 21s 给不可并行部分；需先实测鉴权/单条/串行段/限流/重试后定验收门槛），不触发 900s 超时；总轮次/总 token/端到端耗时相对现状下降；保留共享数据不新增挂载/扫描；`fit_history` working 优先改善工作集保留（多指标验证，不承诺 185+ 零降级）；输出登记流式化：峰值内存 O(chunk)、≤2×SHA-256、不阻塞事件循环/不持 PG 行事务（同单连接仅持有 session advisory lock）、已有 checksum 重复登记零读（路径交付仍算 checksum）；共享 PVC 一次读+一次写并记录吞吐基线；孤儿清理按 NFR-PERF-09/10 有界执行 |
| NFR-PERF-08 | 性能防退化 | 同环境对比：普通短 Run 端到端、长会话压缩同预算耗时无明显退化；100 小文件登记 P50/P95 对比现有版本；16MiB 内存下降且事件循环不阻塞；高并发输出登记无连接池耗尽/无锁泄漏；同 Agent 共享数据目录大量文件收尾扫描耗时可控（与现有单树基线对比）；大规模历史产物清理单轮有界且批量查询；重复产物登记命中零读；**同环境 P95 退化超过 5% 作为初步预警线**，最终门槛按同环境基线波动实测确认（未压测前不把估算当结论） |
| NFR-PERF-09 | 后台清理资源 | 孤儿清理为独立低频率 leader-only 维护：单轮文件数/时间预算、确定性分片游标、批量 Artifact 查询（禁止逐文件查询）、仅疑似孤儿 try-lock+二次核实、最多一条连接且不挤占业务连接池、不挂高频维护循环；保留共享数据不新增双目录扫描/迁移 |
| NFR-PERF-10 | 小文件登记锁开销 | `stage_stream` 完成且校验通过后才加锁；加锁/短事务/解锁复用同一物理连接，禁止同时占两条；预查重命中直接返回（零读、不加锁）；100 小文件批量与高并发登记 P50/P95、连接池占用、锁泄漏纳入测试 |
| NFR-SEC-01 | 安全 | 平台自身 Owner 凭据（模型 `api_key`、Bot `secret`、MCP `auth_secret`、用户/共享凭据）不得进入 stdout/stderr、日志、Prompt、CanonicalEvent、tool_call_audit、egress_audit、model_invocation_audit、IM 出站消息及导出，遵循 `secret/harness-secret`（`RULE-secret-001`+`RULE-001`）并做 canary；**Skill 自带业务配置/密钥允许随 Skill 包、草稿、`SKILL_DATA_DIR` 上传、保存、读取、执行（移除平台 `_scan_secrets` 与内置 `self-skill-review` SS-R012 业务凭据报错，保留内部地址检查，不新增注入机制）；平台全局日志/事件/导出仍按既有 redaction 打码** |
| NFR-REL-01 | 可靠 | 用户明确取消或确认执行中断后，平台不得因历史恢复自动重新调度已取消执行；未确认的外部副作用保持未知（合成 TOOL 仅为模型可见提示，不写成成功/失败）；模型不得在用户未明确要求时自动恢复全量执行；外部系统写入幂等由对应业务 Skill 负责；**后台异步工具仍在执行/结果延迟到达/用户明确要求继续时必须保持等待、接收真实结果或按正常流程继续，不得误判已取消**；输出/结果文件不丢失（提交不确定不删最终文件；孤儿清理覆盖 staged+final，清理前确认无在途登记、DB 查询失败或提交状态无法确认时跳过）；压缩降级不得使主执行失败（保留可见告警与指标）；保留同 Agent 多 Skill 共享 `data/`，共享文件写入按原子写/业务并发约定，草稿/JS/输出隔离不变 |
| NFR-COMPAT-01 | 兼容/变更面 | 不做兼容层、双写、旧字段适配；新配置只影响新 Run，旧 Run 冻结行为与事件/调度/结果契约保持；**工作区保持现有 `<tenant>/<user>/<agent>/data` 共享路径，不做数据路径迁移/新旧双读；草稿/测试数据/`.draft-activity`/`outputs`/`deliverables` 原位不变**；除声明的草稿/JS/输出隔离、凭据/停止策略外不收缩既有业务能力 |
| NFR-REG-01 | 既有能力防回归 | 除需求明确声明的数据隔离（草稿/JS/输出）、凭据校验与停止策略变化外，普通对话、跨轮上下文、多 Skill 共享数据、定时任务、Worker、异步执行、附件、图片、产物交付、ZIP/导出、历史版本读取等既有能力保持原有契约；涉及共享底层组件（`OutputArtifactWriter`、`WorkspaceStore`、`failure`、`context_builder` 等）的修改必须覆盖全部调用方相关回归；共享文件版本变化后的重读有效，不计入无效重复；第一批执行效率与第二批输出可靠性独立验收（B-07～B-16） |
| NFR-OBS-01 | 可观测 | 压缩丢组/marker/degraded/summary、重复读、冻结预算均可从导出/指标读取；降级必须有 warning + metric |

---

## 6. 范围与边界

| 类别 | 内容 |
|------|------|
| **范围（In Scope）** | 上下文配置事实核实与导出脱敏/统计口径修复；**`fit_history` working 优先修复**；分页/降级文案/review findings 摘要第二次停止；`incident-auto-response` 单 Skill 的情报并发/ETA 文案/指令遵循与 `SKILL.md` 更新（Skill 源码待 Q-03）；取消回执与 `context_builder` 取消事实合成（区分取消/中断/异步在途/迟到结果）；**工作区保留现有 `tenant+user+agent` 共享 `data/`，草稿/JS/输出隔离不变，文件命名与原子写规范**；**移除 Skill 密钥扫描代码/测试/UI/规范并明确共享密钥边界**；Skill 输出收尾登记流式化（单连接 advisory lock/文件先于行/提交不确定安全）、有界 leader-only 孤儿清理、FinalMedia/save/append off-loop 及共享 PVC 吞吐基线；NFR-REG-01 既有能力防回归与 NFR-PERF-08~10 性能防退化 |
| **非范围（Out of Scope）** | 继续调整/新增上下文压缩或外置阈值、通用进度/监控框架、事件流或监控写入等平台大改（仅保留 FEAT-01/04/05/07 必要最小机制修复与规范修正）；`RunReadLedger` 可见性读取短路；**撤销按 `skill_key` 隔离/PRIVATE_ROOT/数据目录迁移/双目录扫描/排空发布**；迁移 `skill-drafts`/`draft-tests`/`.draft-activity`；统一 outputs/deliverables 物理根；修改现有用户数据 TTL/生命周期（长期持久化另行评估）；跨 Agent 数据共享改造（另立评估）；草稿测试读取正式业务数据的显式授权/快照改造；对 Skill 自带业务密钥做日志/导出外脱敏限制或注入限制；开启情报结果缓存；修改事件筛选、紧急联系、遏制/推送业务规则；自动删除用户未确认的草稿；重写其他 Skill；要求模型 100% 确定性的自然语言拦截；重构共享存储/统一 PVC 或对象存储迁移 |
| **前置假设** | 生产已确认 rev18 配置与无 Agent 覆盖；新 Run 立即冻结新配置；情报接口允许探测受控并发并可配置并发上限；`incident-auto-response` 草稿/源码可编辑并作为唯一主流程 Skill；用户要求情报结果不缓存、token 可缓存；**产品已确认保留同用户同 Agent 共享业务数据（`tenant+user+agent`），不按 skill_key 隔离；跨 Agent 共享/长期 TTL/草稿读正式数据后续单独评估**；旧 `<agent_root>/data` 不迁移、不删除；Skill 自带业务密钥允许上传/读取（产品已确认） |

---

## 7. 依赖与风险

### 7.1 项目依赖

| 依赖方 | 依赖内容 | 风险等级 |
|--------|----------|---------|
| 平台设置（已有 compaction 配置） | `history_budget_tokens`、`persist_threshold_bytes` 的冻结与生效（已核实） | 低（已关闭） |
| Agent Runtime 上下文/工具结果装配 | `fit_history` working 优先、降级占位、摘要、review findings 摘要、取消事实合成、导出脱敏 | 高 |
| Agent Core Sandbox / Workspace / Skill Executor | 保留现有共享 `<tenant>/<user>/<agent>/data` 与 `WorkspaceLayout`；草稿目录隐藏/宿主拒绝（`skill-drafts`/`draft-tests`）；正式 Python Skill 保留共享 data 访问且不暴露草稿目录；JS/offline 不挂共享数据（RULE-020）；Worker/Runtime 路径一致；无 PRIVATE_ROOT/无数据迁移/无排空发布 | 中 |
| Console 草稿与 Settings | **不迁移草稿/测试数据路径**；`SkillDraftService.read` additive `revision`、**移除 `_scan_secrets`/`SECRET_SCAN`/`SECRET_DETECTED` 与测试/前端契约**、审批不迁移测试数据 | 高 |
| 内置 `skills/self-skill-review` | SS-R012 保留内部 URL 检查、移除/放宽业务凭据硬编码报错；同步 `references/rules.md`/`SKILL.md`/`tests/skills/self_skill_review` | 中 |
| `incident-auto-response` Skill | `scripts/run.py`、`scripts/intel_query.py`、`scripts/mssw_events.py`、`SKILL.md`、配置/密钥文件 | 中 |
| 情报源接口 | 单条延迟、并发限流、12004/失败语义 | 中 |
| 规范体系 | `artifact/harness-skill` 共享数据/草稿测试/导入失败/外置引用、`secret/harness-secret` 平台凭据 vs Skill 业务密钥边界、`snapshot/harness-snapshot` 外置引用 | 中 |

### 7.2 风险识别

| 风险ID | 描述 | 影响 | 缓解方案 |
|--------|------|------|---------|
| RISK-01 | 配置已到上限且已生效，仅靠配置不能解决重复读、813s 冷查询和“只解释却执行”；`fit_history` 机制缺陷已确认但重复读因果未证实（842/974 集中 5 Run、427 无降级、a64b2da8 重读早先降级） | 用户仍遇长时间重复执行或误判修复效果 | 配置线关闭；working 优先保留 + 分页/读原文；验收用工作集保留率/实际重复读率/Token/完成率真实 A/B，固定轨迹只验结构 |
| RISK-02 | 工作区保留共享数据：既有 Skill 之间隐式依赖共享 `data/` 是业务能力，需确保不误隔离/不迁移；共享目录存在文件命名冲突、并发读改写覆盖、TTL 误删长期业务数据风险；草稿隔离/JS/outputs 边界不能误伤共享数据 | 既有业务流断裂、数据被清、并发覆盖 | 保留现有 `tenant+user+agent` 共享路径；不做 PRIVATE_ROOT/迁移/双目录扫描；草稿/JS/输出隔离与共享数据分开验证；文件命名/独立缓存子目录/原子写/按需并发控制写入开发规范；TTL 生命周期本轮不变并单列风险评估；共享业务密钥可见范围写明；B-07～B-16 回归 |
| RISK-03 | 草稿/测试数据/`.draft-activity` 原位保留但需隐藏与宿主拒绝；bwrap `--tmpfs`/空挂载行为需实测 | 隐藏失效或误删 | 保留 Console/Worker 既有路径与 marker 逻辑（不迁移）；真实 bwrap 验证隐藏；宿主 `resolve_workspace_path` 拒绝前缀+解析目标；测试覆盖 |
| RISK-04 | 情报接口并发限流或上游不稳定 | 并发后出现 429/更多失败 | 先实测允许并发；并发度保守可配置；失败重试与未知口径保留 |
| RISK-05 | 251904 上下文增大使单次模型调用 token 成本上升；输出孤儿清理与登记提交并发误删 | 单请求更慢/成本更高；有行无文件或错误清理 | 保留摘要压缩；以总轮次/总 token/端到端耗时验收；不再调高预算；孤儿清理用 advisory lock 协调、DB/提交状态不明跳过、outbound 所有 writer 统一协议 + E-02 并发故障注入 |
| RISK-06 | 进度协议改动触碰 Skill stdout/stderr 结果契约（如后续另开需求） | 结果判定/截断语义漂移 | 独立进度出口，不改 stdout 结果契约 |
| RISK-07 | 规范/规则修订（secret 两条规则、harness-skill 数据域/RULE-020/RULE-002 清理范围/导入失败清单/外置引用、harness-secret line33、self-skill-review SS-R012）与移除扫描/代码/测试/UI 若遗漏同步 | 机检失败、Skill 密钥仍被平台或自评拒绝、平台凭据漏检、孤儿未清理 | 同一 TASK 同步 §8 全部条目与测试清单；保留平台 Owner 凭据 canary 与全局日志脱敏；self-skill-review 保留内部 URL 检查；安全取舍记录在案 |
| RISK-08 | 模型指令遵循无法 100% 保证 | 验收争议 | 用人工场景 + 固定提示词回归衡量；平台提供取消事实与进度信息辅助 |
| RISK-09 | 允许 Skill 业务密钥上传/读取后，密钥可能随模型上下文/导出出现；移除平台扫描/放宽 SS-R012 凭据后平台 Owner 凭据误贴 Skill 包不再机检拦截 | 业务密钥可见范围扩大/平台凭据误入 Skill 包 | 按产品口径接受文件环节不限制；平台自身 Owner 凭据仍按规范/合规 canary，不混用平台密钥；规范禁令保留 |
| RISK-10 | 输出登记提交不确定误删最终文件（有行无文件）/最终孤儿未清理或被清理误删；固定轨迹回放被当实际调用次数下降；合成取消提示被当幂等保证 | 产物丢失/磁盘泄漏/验收失真/用户误解 | 提交不确定不删最终文件+幂等核实+保留告警；孤儿清理用同一 advisory lock 避让在途登记、DB/提交状态不明跳过、宽限期+故障注入；验收用真实 A/B 指标；取消边界按 NFR-REL-01（平台不自动重调度、未知保持未知、外部幂等归 Skill） |
| RISK-11 | 性能倒退：孤儿清理全量扫 1M outbound 文件产生大量 NFS 元数据访问/逐文件 DB 查询；advisory lock 给小文件登记增加预查重+加锁+解锁往返和双连接；共享数据目录大量文件收尾扫描随文件积累变慢（现有单树扫描不变） | 普通短 Run/压缩/小文件登记退化，清理拖慢业务或占满连接池 | ① 清理独立低频 leader-only 有界节拍：文件数/时间预算、确定性分片+内存游标、批量查询、仅疑似孤儿锁+二次核实、单连接、池忙跳过、不挂高频循环；② 登记 `stage_stream` 后才加锁、加锁/短事务/解锁同一物理连接、禁止双连接、预查重命中直接返回；③ 不新增双目录/每 Skill 扫描，保持现有单树合并复杂度；④ 执行 NFR-PERF-08 八项同环境基线与 P95 5% 初警线（见 B-06） | P0（防退化验收）；FEAT-04/06/07 |
| RISK-12 | 既有能力回归：修改共享底层组件（`OutputArtifactWriter` 服务图片/附件/ZIP/导出/追加/IM 交付；`context_builder` 异步取消；`failure` review；`WorkspaceStore` 共享数据/配额/TTL）可能影响未声明场景；长会话 working 优先可能挤掉早期用户业务约束；共享文件被修改后重读应有效 | 既有业务/交付异常、误停/误判取消、数据访问能力收缩 | 新增 NFR-REG-01 与 B-07～B-16 回归场景；覆盖全部共享调用方下载/IM/重复登记/历史版本读取；取消事实只依据 CANCEL/中断事实且区分异步在途/迟到结果；working 优先回归跨轮业务限制/附件；文件版本变化后的重读计入有效读取；第一批与第二批独立验收 | P0（防回归）；FEAT-01/04/06/07 |

**开放问题（进入 cf-task:plan 前请确认）：**

1. ~~FEAT-01 结果外置阈值是否调到 32768？251904 是否已生效？~~ **已关闭**：rev16/17 已 251904，rev18 已把阈值调到 32768；Agent `runtime_config={}`；冻结快照已核实；新 Run 即生效。
2. ~~旧 `<agent_root>/data` 迁移~~ **已关闭（v0.11 撤销）**：保留现有共享数据原位不变，不迁移、不删除、不清空；长期业务数据与 TTL 生命周期单列开放问题 Q14。
3. 情报接口允许的并发上限及可接受的 85 指标冷跑目标耗时是多少？（**评审建议接受：≤2 分钟作为期望目标，实测分阶段耗时候再确定验收门槛**；待最终确认）
4. `incident-auto-response` 修改需先提供 Console 草稿/导出包源码（本地无独立源码）；确认按默认拆分由独立 Skill 需求承接 FEAT-02/03 脚本与 `S-10/B-04`，平台侧先做取消事实/回执；是否允许更新 `SKILL.md`/脚本并发/配置密钥文件？
5. ~~密钥通道 A/B~~ **已关闭**：Skill 自带业务配置/密钥支持上传、保存、读取、执行，不要求脱敏/不限制；移除 `_scan_secrets`/`SECRET_SCAN` 拦截与测试/UI/规范；平台全局日志/事件/导出仍按既有 redaction 打码；修订 `secret/harness-secret` 两条规则及 line 33；内置 `skills/self-skill-review` 的 SS-R012 按同一口径移除/放宽业务凭据硬编码报错（保留内部地址/内部 URL 检查），同步规则文档与测试。
6. 长任务细粒度进度协议与超时策略：按最小范围仍在本次外；仅当并发后冷跑时长仍不可接受时另开需求。
7. 范围拆分 **已确认（默认）**：拆成 `agent-run-efficiency`（平台机制：working 优先/分页/review/输出登记流式化/共享数据保护与规范/密钥扫描移除/可观测/防回归）与 `incident-auto-response` Skill 改造（单 Skill、并发、ETA、提示词、配置/密钥文件）两个需求；Skill 源码未获取前平台与 Skill 验收分开、Skill 场景标 deferred。
8. 输出收尾登记流式化（FEAT-07）纳入本次（P1），按 §FEAT-07 定稿顺序/预查重查询/文件先于行；共享 RWX PVC 16MiB×并发吞吐基线纳入上线前实测检查。
9. 同 Agent 多 Skill 共享 `data/` 的并发写约定 **已确认（v0.11）**：保留共享；平台不加分布式锁，业务数据按需版本检查/互斥更新，文件完整写用同目录临时文件+`os.replace`；Skill 自身缓存建议独立子目录；开发规范写入 Skill 指引与 docs。
10. 四方向分批实施（已确认按默认）：第一批 P0 Agent 执行效率（working 优先、分页与降级提示、review 无进展、取消事实、导出统计与回归）；第二批 P0 工作区共享保护与输出可靠性（保留共享数据/草稿隐藏/JS 隔离、输出登记与有界孤儿清理）；第三批 P1 业务 Skill 性能（查询耗时基线、受控并发、ETA 与限流）；第四批 P1 业务密钥策略（平台扫描调整、self-skill-review 调整、脱敏与凭据保护回归）。每批独立验收，平台优化不等待 Skill 源码；共享底层变更覆盖全部调用方回归。
11. ~~PRIVATE_ROOT/数据迁移/排空发布~~ **已关闭（v0.11 撤回）**：正式 Skill 保留现有 `<agent_root>/data` 共享，不创建 `PRIVATE_ROOT`，不迁移、不排空旧执行实例、不做回滚数据切换；草稿/JS/输出隔离保留。
12. 性能防退化基线由运维/测试在目标 RWX PVC 环境执行并留档（NFR-PERF-08 八项）；同环境 P95 退化 >5% 作为初步预警线、最终门槛按基线波动确认；是否接受？
13. **已确认（问题答复）**：同用户同 Agent 下所有正式 Python Skill 共享 `data/`（当前 `tenant+user+agent` 作用域）；跨 Agent 数据共享（用户级 `tenant+user`）不在本轮改造，单独评估。
14. **后续单独评估**：跨 Agent 数据共享、长期业务数据持久化与 TTL 清理策略、草稿测试读取正式业务数据的显式授权/测试快照；本轮保持现有 TTL/数据生命周期不变。
15. **共享业务密钥边界**：业务密钥若写入共享 `data/` 则同 Agent 下所有正式 Skill 可读，建议放独立子目录或明确共享范围；平台 Owner 凭据不得入共享目录；平台不新增业务密钥拦截/脱敏，是否进一步提供共享密钥隔离机制后续单独评估。

---

## 8. Existing Spec Constraints

| Spec/Rule | 约束 | 对范围/验收的影响 | 状态 |
|-----------|------|------------------|------|
| `snapshot/harness-snapshot#RULE-001` | 压缩失败必须保留原历史并可见降级；工具结果外置失败整轮回滚 | FEAT-01 不绕过既有降级与审计；不新增实现框架 | applied |
| `snapshot/harness-snapshot#RULE-004` | 历史预算唯一来源为 Run 冻结的 `history_budget_tokens`；装配只读，请求边界有界裁剪；压缩配置只影响后续 Run | FEAT-01 只对新 Run 生效；不改变冻结/恢复机制；P-05 若改估算需 Delta | applied |
| `snapshot/harness-snapshot#RULE-003`、`RULE-005` | 工具完成/失败事实与检查点恢复使用同一控制判定；未完成调用保持未知并遵循幂等规则 | FEAT-03/06 不把取消/未知调用当成功；不改平台取消实现 | applied |
| `snapshot/harness-snapshot#RULE-009` | 工具事件 v2 契约：assistant.turn/tool prepared/completed 保存脱敏预览、来源、产物等 | 保持既有契约；不因 Skill 业务密钥新增脱敏限制 | applied |
| `artifact/harness-skill#RULE-skill-001` | Artifact Store RWX PVC、`storage_key` 相对、不可变（临时文件 + `os.link`，同 key 二次写抛 `FileExistsError`）、孤儿清理 | FEAT-07 复用 `stage_stream`/`publish_staged` 同一 `os.link` 不可变语义；`open_file_no_follow`；不新增发布原语；修正原设计误把 `RULE-001` 当不可变发布 | applied |
| `artifact/harness-skill#RULE-001` | 技能目录按 `MAX_CATALOG_ENTRIES/BYTES` 截断 | **与输出登记无关**（原设计矩阵误引，v0.7 已更正） | applied（N/A to FEAT-07） |
| `artifact/harness-skill#RULE-008` | Agent 按类型准备产物并核验覆盖范围；仅截断预览不得推断缺失内容；程序产物走既有工作区/产物入口、沿用归属与不可变版本 | FEAT-01 占位/外置预览不得误导推断；FEAT-07 登记保持归属/不可变；不是“输出完整性/校验和”的完整规则号引用修正 | applied |
| `artifact/harness-skill#RULE-015` | Skill 内容读取有界：`read_skill_resource` 按行分页；二进制不得按文本读取 | FEAT-01 `skill_draft read` 复用纯文本行分页（`RESOURCE_PAGE_LINES/BYTES/MAX`）；越界 offset 空页 semantics；二进制不按文本分页 | applied（Spec Delta 补分页） |
| `artifact/harness-skill#RULE-019` | stdout/stderr 输出边界与结果契约分类准确，截断不得冒充成功 | FEAT-02/06 保留结果完整性与错误口径；不加进度污染 | applied |
| `artifact/harness-skill#RULE-020` | 正式 JavaScript 入口必须在宿主强制隔离环境执行，子进程断网，不得获得平台会话、出口通道或共享工作区数据 | FEAT-04 保持 JS/offline 隔离 temp workspace、断网、无 platform/egress，不挂任何正式 Skill 数据域或共享工作区数据；单测断言无共享数据；现有 `SandboxedSkillExecutor` 非 `.py` 分支已隔离（v0.8 明确纳入设计/回归） | applied |
| `artifact/harness-skill#RULE-002` | 非 Skill 产物前缀与孤儿清理范围（现文：孤儿清理只扫 `skills/**`） | FEAT-07 新增最终孤儿清理需覆盖 `outbound/` 发布后落行前的无行最终文件（宽限期+按 Artifact 行存在性），同步修订清理范围规范；不新增表 | **需修订（Spec Delta）** |
| `artifact/harness-skill` 数据域/草稿测试/共享约定 | 现文：草稿测试使用真实草稿和独立持久测试数据，按租户/owner/草稿/Agent 隔离，不进入提交包、不迁移 | **v0.11 修订**：正式 Python Skill 保留现有 `<tenant>/<user>/<agent>/data` 共享（跨 Agent 隔离）；草稿 `draft-tests/<draft_id>/data`/`skill-drafts`/`.draft-activity` 原位隔离；workspace/宿主工具拒绝草稿前缀；JS 不挂共享数据（RULE-020）；共享数据命名/原子写/并发约定；无 PRIVATE_ROOT/迁移 | §3.2 D-03、§3.5 | S-05/S-06/S-13/E-06/B-02/B-07～B-16 | applied（v0.11 修订） |
| `artifact/harness-skill` 工具结果外置约定 | 阈值与回执裁剪同源、按回合批量判定、严格大于阈值；内容投递类工具不得误外置；外置引用固定四键 | FEAT-01 新增同级确定性 `read_hint`（artifact 四键不变），写/重建共用；同步约定与机检 | applied（需 Delta） |
| `artifact/harness-skill` 导入失败原因约定 | 导入拒绝须给出稳定 `reason`（含“命中密钥扫描”） | **FEAT-05 移除密钥扫描拒绝**：更新 `harness-skill.md:66` 失败原因清单、UI `SECRET_SCAN`/`SECRET_DETECTED` 与测试/前端契约 | **需修订（Spec Delta）** |
| `secret/harness-secret#RULE-secret-001` | 平台 Owner 凭据明文存 Owner 表；密钥不得进日志/config_audit_log/Snapshot/LLM Prompt/API 响应 | 仅约束平台 Owner 凭据（模型/Bot/MCP/用户共享凭据）；Skill 自带业务密钥不受此禁令；全局日志/导出 redaction 保留；同步 canary | **需修订（Spec Delta）** |
| `secret/harness-secret#RULE-001` | 密钥不得进入 CanonicalEvent、tool_call_audit、egress_audit、model_invocation_audit、IM 出站、Skill package 及其 `SKILL.md` | 修订为仅约束平台 Owner 密钥；**Skill 自带业务配置/密钥允许随 Skill 包、草稿、`SKILL_DATA_DIR` 上传/保存/读取/执行**；修正 `harness-secret.md:33` “无密钥扫描”过时描述 | **需修订（Spec Delta）** |
| `test/harness-test#RULE-test-001` | 跨 API/DB/Runtime 关键流程由自动化集成/契约测试覆盖并明确真实边界；浏览器流程人工场景验证 | FEAT-06 自动化回归 + 人工场景；Skill 包 validator 原 `SECRET_DETECTED` 测试改为允许路径（定时任务 Draft 扫描保持拒绝） | applied |

**规范修正结论**：
1. `artifact/harness-skill` 草稿测试数据/数据域条款 → 裁剪版统一数据域（FEAT-04，Spec Delta）；
2. `secret/harness-secret#RULE-secret-001` 与 `RULE-001` → 仅约束平台 Owner 凭据，Skill 业务密钥允许上传/读取/执行（FEAT-05，Spec Delta），修正 line 33；
3. `artifact/harness-skill#RULE-skill-001/RULE-008/RULE-015/RULE-019` 规则号与引用修正；**新增 `RULE-020`（JS 隔离不授共享数据）与 `RULE-002` 孤儿清理范围修订**；导入失败清单/外置引用小幅 Delta；
4. 不保留旧的 user+agent 共享 `data/` 口径与双路径兼容；不迁移草稿目录；正式 Skill 数据域在 `WORKSPACE_ROOT` 内、`agent_root` 之外的私有根（旧镜像不可见）；
5. 内置 `skills/self-skill-review` 的 `SS-R012`（`references/rules.md`、`SKILL.md`、`scripts/check.py`、`tests/skills/self_skill_review`）同步业务密钥策略：保留内部地址检查、业务凭据不报 error。

---

## 附录 A：问题事实证据摘要（v0.8 更新）

- 数据来源：用户提供的 76 份生产 Run 导出（`/Users/jahan/Downloads/run`，分析日期 2026-12-21/22）；生产数据库核对（2026-12-22，经 Console Pod 查询 `control`/`runtime` schema）；opencode 两轮设计评审核验（2026-12-22）。
- 第二轮基线复核：`execution.outcome` 实际为 **63 SUCCEEDED / 8 CANCELLED / 5 FAILED**；974 次同参数额外重复 **842 次集中 5 Run**（`10d13a36` 247、`7aa2d2dd` 168、`a24a37e9` 163、`ad178d17` 136、`4eba7489` 128）；**427 次在无 degraded_groups 的 Run**；567 degraded 事件中 **546 同时发生丢组**；`a64b2da8` seq 23228 读 push_entry → 23234 读 run.py → 23240 再读 push_entry → 23246 再读 run.py → **23247 才首次记录 push_entry 降级**（重读早于首次降级；期间丢组但无法确认具体丢哪条）。
- 全量工具 Top：`execute` 2369、`read_skill_resource` 446、`skill_draft` 414、`search_skill_resource` 160、`read_attachment` 138、`search_skills` 115、`read_workspace_file` 70、`search_attachment` 49、`current_time` 45、`load_skill` 24。
- 全局重复调用 Top（同一工具+完全相同参数，额外重复按工具）：`read_skill_resource` 340、`execute` 246、`skill_draft` 211、`read_workspace_file` 52、`read_attachment` 41、`current_time` 40、`search_skills` 28、`search_skill_resource` 13、`search_attachment` 2、`list_attachments` 1。典型：`read_skill_resource(config/api_config.json, daily-duty-report-mssp)` ×104+、`read_skill_resource(scripts/fetch.py, daily-duty-report-mssp)` ×54+、`skill_draft read(b6f5e8d0…/SKILL.md)` ×37+、`skill_draft read(cd79994e…/SKILL.md)` ×39、`read_workspace_file(probe_ev/mssw.py)` ×51、`current_time({})` ×38+、`read_skill_resource(references/rules.md, self-skill-review)` ×39。
- 压缩口径：`CONTEXT_COMPACTED` 3478；`budget` fired 3475 = 丢组 3192 + marker-only 262（`groups=0, bytes_saved=0`）+ 其余；含 degraded tool result 事件 567，degraded groups 632（**事件口径，含每请求重复降级同一组；不能直接当唯一结果数/重读次数**）；`summary` fired 64（64 个 Run 各 1 次），每次 19–51 组 / 89–229KB。
- `a64b2da8` 证据：`skill_draft read push_entry.py` 7 次、`run.py` 5 次；8 个含 degraded 的压缩事件/11 degraded groups；主要原因是 `compactor.py:445-450` 先填 `older` 再填 `working`，当前 Run 工作集被历史挤出。`1f9b13ab` 证据：`read_attachment` 共 6 次（`a8c9a180…` 5 次，offset/limit 各不相同），同一 label 被后续请求重复记 degraded 19 次（不是 19 次重读）；`0446d3b4` 185 次工具/31 degraded groups/24 重复。
- `fit_history` 代码证据：`packages/agent-core/src/muad_agent_core/context/compactor.py:445-450` 先 `_fill_groups(older...)` 后 `_fill_groups(working...)`；`working` 只保护最新完整工具轮（`_protected_working`），其余本轮工具结果在历史吃满预算后被降级/丢弃。`AgentRunner._compacted`（`runner.py:1782-1807`）为 Runtime/Worker 共用压缩入口，Runtime tool sets 不可见压缩后 messages（是撤销 RunReadLedger 的依据）。
- 工具结果外置：`read_skill_resource`/`read_attachment`/`load_skill`/`search_skills` 等为内容投递工具（`externalizable_result=False`，超过 256KB 内联上限才外置），不参与单条阈值外置；`skill_draft`/`execute` 走通用外置，预览头尾固定最多 2KB+2KB。外置发生量集中在 `skill_draft`/`execute`（如 4eba7489：141 次 skill_draft 中 11 次外置、86 次 execute 中 4 次外置），不是 974 次重复读的主因。
- rev18 前（8192）44 个 Run：压缩 3118 次、degraded groups 566、额外重复 937、工具 3517；rev18 后（32768）32 个 Run：压缩 360 次、degraded groups 66、额外重复 37、工具 334（后段样本量小，但长 Run 仍复现：`0446d3b4`/`1f9b13ab`/`a64b2da8`）。
- 生产配置证据：`control.agent_definition.runtime_config_json` 两 Agent 均 `{}`；`control.platform_setting` rev16/rev17 = 251904/8192/summary on，rev18（2026-12-21 10:21:31 UTC）= 251904/32768/summary on；`runtime.runtime_snapshot.policy_json.compaction` 中 `a64b2da8`(15:08 UTC)、`1f9b13ab`(14:44 UTC) 等 32 个 Run 冻结 251904/32768；`63a9f076`（保存时在飞）冻结 8192。导出中 `effective_budget.history_budget_tokens` 显示 `***`（脱敏误伤）。
- 数据域证据：`WorkspaceLayout` 正式数据目录 `<tenant>/<user>/<agent>/data` 按 user+agent；`draft_test_data_dir` 为 `<workspace>/draft-tests/<draft_id>/data`；`bwrap.py:99` 将 `workspace_dir` 整体 bind 到 `/workspace`（正式 Skill 与 workspace shell 均如此；**旧镜像只挂 agent_root ⇒ 新私有数据必须放 `WORKSPACE_ROOT` 内、`agent_root` 外 `<PRIVATE_ROOT>` 才对旧实例/回滚不可见**），导出中 `bd9308ff` 等可见 `/workspace/draft-tests/<other>/data` 并 `cp`；输出目录正式为 `outputs/{execution_id}`、workspace shell 为 `deliverables/{execution_id}`（有意契约不统一）。`SandboxedSkillExecutor` 非 `.py` 离线分支当前已 temp isolated workspace/断网/无 platform/egress（RULE-020），新设计必须保持不挂任何技能数据域。
- 业务密钥自评证据：`skills/self-skill-review/scripts/check.py:647-661` 的 `SS-R012` 对硬编码凭据和内部 URL 共同报 error；`skills/self-skill-review/references/rules.md:18`、`SKILL.md`、`tests/skills/self_skill_review/test_check.py` 依赖该规则；需按业务密钥允许策略拆分（保留内部地址检查）。
- 输出登记竞态证据：`commit_verification.py:20` 用新事务查询 Artifact 行，无法区分“未提交”与“原 COMMIT 仍在处理/尚未可见”；据此删除已发布最终文件存在“删后原 COMMIT 成功→有行无文件”窗口；`runtime/main.py:395` 只调用 `cleanup_staged`（仅 `.staging`），不能清理发布后落行前崩溃产生的最终孤儿文件。
- 密钥证据（按 v0.4 产品口径不是缺陷）：`a24a37e9` 多个 `execute` 命令含 `TI_API_KEY`；`assistant.turn` 落库路径 `executor.py` 原样保存工具参数；草稿包 `config/ti_source.json` 存密钥。Skill 自带业务密钥允许上传/保存/读取，不要求脱敏、不拦截；仅平台 Owner 凭据受既有 secret 规范约束。
- 6 次未完成 pending 工具调用中，近期 5 次为全量 `execute`：`54bf2d9e` 809s（模型 `timeout_sec=1800`）、`bb045961` 627s、`d11e3d6b` 581s、`7639d374` 358s、`bd9308ff` 318s；`9dfc7448` 900s 触发 `SANDBOX_TIMEOUT`（模型 `timeout_sec=900`）。
- 76 个 Run 中 8 个被用户取消：`ad178d17` 51.7m、`63a9f076` 66.8m、`0446d3b4` 18.9m、`bd9308ff` 7.9m、`7639d374` 6.4m、`d11e3d6b` 10.1m、`bb045961` 10.9m、`54bf2d9e` 13.9m。

---

*文档结束*
