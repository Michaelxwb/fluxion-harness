---
{"design_template": "full"}
---

# Agent 长任务效率、数据域与输出登记 后端设计

> **文档编号**: MOD-AGENT-RUN-EFFICIENCY-1.5
> **文档版本**: v1.5
> **创建日期**: 2026-12-22
> **文档状态**: 设计评审中
> **设计输入**: `.code-flow/tasks/2026-12-21/agent-run-efficiency/agent-run-efficiency.prd.md` v0.11 + 当前仓库代码（HEAD `293880e6`）+ 适用 Spec + 多轮评审/产品决策（v1.5 撤销 PRIVATE_ROOT 与 skill_key 隔离）

**评审边界说明**:
- **需求评审**: 第 2 章 → 锁定需求基线；
- **设计评审**: 第 3-4 章 → 锁定设计基线；
- **交接契约**: 2.5 验收条件；人工场景唯一源为 `agent-run-efficiency.scenarios.md`。

**本版关键结论（先读）**：

1. **配置线已关闭**：`history_budget_tokens=251904`（rev16 起）与 `persist_threshold_bytes=32768`（rev18 起）已对 32 个新 Run 生效，Agent `runtime_config={}`，`agent` 分组预算来源已核实；本设计**不再调压缩/外置数值**。
2. **FEAT-01 主机制改为 `fit_history` 填充优先级修复（已确认机制缺陷，重复读因果待验证）**：`compactor.py:445-450` 当前先填 `older`（历史）再填 `working`（当前 Run）；改为先填 `working` 再填 `older`（保 pinned/head/当前完整轮，无新表/配置/runner seam）。**但第二轮复核削弱因果**：974 次重复 842 次集中 5 Run、427 次在无 degraded Run、`a64b2da8` 重读早于首次降级记录；不宣称已证实主因，验收同时看工作集保留率/实际重复读率/Token/完成率，固定轨迹回放只验结构不验调用次数。**撤销 RunReadLedger 可见性短路**。
3. **工作区共享数据保留（v1.5 按产品决策撤销 PRIVATE_ROOT/skill_key 隔离）**：正式 Python Skill 继续共享现有 `<tenant>/<user>/<agent>/data`（同 Agent 所有正式 Skill、会话、定时任务共享；不同 Agent 仍隔离；用户级跨 Agent 共享另评）；**不创建 PRIVATE_ROOT/`.muad`、不按 `skill_key` 切目录、不迁移/不删除历史数据、不改变现有 TTL/数据生命周期**。草稿 `skill-drafts/`、`draft-tests/<draft_id>/data`、`.draft-activity` 原位隔离；workspace shell/宿主工具拒绝草稿前缀（含 symlink 解析目标），正式 Python Skill 保留共享 `data/` 且不暴露草稿目录；JS/offline 保持 temp isolated workspace/断网/无 platform/egress、不挂共享数据（RULE-020）；outputs/deliverables 按执行隔离不变；共享目录以开发规范（业务数据共享、Skill 自身缓存/临时状态独立子目录、同目录临时文件+`os.replace` 原子写、按需版本检查/互斥）处理命名冲突与并发写；跨 Agent 共享、长期业务数据/TTL、草稿读正式数据、共享业务密钥边界列 Q-09～Q-11 单独评估。
4. **工作区数据共享与并发**：同用户同 Agent 下所有正式 Python Skill/会话/定时任务共享现有 `<agent_root>/data`（产品确认业务能力）；跨 Agent 隔离；共享文件按开发规范（业务数据共享、Skill 自身缓存独立子目录、同目录临时文件+`os.replace`、并发读改写按需版本检查/互斥）协作，平台不加分布式锁（D-04）。
5. **输出登记定稿流程（提交不确定安全 + 性能约束）**：`open_file_no_follow` + `to_thread` 流式 `stage_stream`（单次 SHA-256，行复用 `OutputFile.checksum/size`，无整文件 bytes）→ **stage 校验完成后才加锁**：同一物理数据库连接取得按 `(tenant_id, storage_key)` 派生的 PostgreSQL session advisory lock → `publish_staged` 唯一 storage_key（文件先于行）→ 同连接短事务查重+插入/提交 → finally `pg_advisory_unlock` 或丢弃连接（禁止同时占两条连接/归还持锁连接）；预查重命中直接返回（零读/不加锁/不写事务）；**提交不确定不得按新事务查不到删除已发布最终文件**：保持锁下有限次幂等重试同一 artifact_id/按 id 核实，仍未确定保留文件+孤儿告警；确定未提交/冲突 loser 只清理自己的 key/staged；**最终孤儿清理独立低频率 leader-only 有界节拍**（单轮文件数/时间预算、分片+内存游标、批量 Artifact 查询、仅疑似孤儿 try-lock+二次核实、最多一连接不挤占业务池）；`register`/`save(bytes)`/`append_artifact` 统一走 `OutputArtifactWriter` 协议；`FinalMediaRegistrar`/`save(bytes)` 移出事件循环。
6. **密钥按产品口径不设限且是代码改动（v1.2 含 self-skill-review）**：移除 `skill_validator._scan_secrets` 拒绝及 `SECRET_SCAN`/`SECRET_DETECTED` 测试/UI/规范项；**同步内置 `skills/self-skill-review` 的 SS-R012**：保留内部地址/内部 URL 检查，移除/放宽业务凭据硬编码报错（更新 `check.py`/`references/rules.md`/`SKILL.md`/`tests/skills/self_skill_review`），避免平台通过后 Agent 自评反复报错；Skill 文件上传/保存/读取/执行原样；**平台全局日志/事件/导出仍按既有 redaction 打码**；修订 `secret/harness-secret` 两条规则与 line 33。
7. **FEAT-02/03 Skill 脚本**按默认拆分由 `incident-auto-response` Skill 需求承接（源码需从 Console 草稿导出）；**FEAT-02 ≤2 分钟仅为期望目标**（理想 4/6/8 并发理论下限 ~203/136/102s，8 并发到 120s 仅 ~21s 给不可并行部分；先实测分段耗时再定门槛）。**FEAT-03 合成取消 TOOL 消息仅为模型可见事实/提示，不保证外部操作不重复**；本设计给平台侧 `context_builder` 具体实现点与 `RULE-003` 未知语义。
8. **性能防退化与既有能力防回归作为硬约束（v1.5）**：① 孤儿清理不挂高频维护循环/每 Run，独立低频率 leader-only（复用现有 `LeaderElector`/`leader_lease`），单轮文件数/时间预算、分片轮转+内存游标、批量 Artifact 查询（禁止逐文件查询）、仅疑似孤儿 try-lock+持锁二次核实、最多一连接且池压力高跳过；② 登记锁在 stage 校验后获取，加锁/短事务/解锁同一物理连接，禁止同时占两条连接，预查重命中直接返回零读不加锁；③ 保留现有共享数据目录 `tenant+user+agent`，不新增双目录/每 Skill 扫描；④ NFR-PERF-08 八项同环境基线与 P95 退化 >5% 初步预警线；⑤ **NFR-REG-01**：除声明的草稿/JS/输出隔离、凭据/停止策略变化外，普通对话、长会话跨轮业务约束、多 Skill 共享、定时任务、Worker、异步执行、附件/图片/ZIP/导出/IM 交付、self-skill 闭环保持既有契约，共享底层组件覆盖全部调用方回归（B-07～B-16），第一/第二批独立验收。

---

## 1. 文档控制

### 1.1 责任人

| 角色 | 姓名 | 职责范围 |
|------|------|---------|
| 产品经理 | 待确认 | 需求定义、业务验收 |
| 开发负责人 | 待确认 | 技术方案、代码实现 |
| 测试负责人 | 待确认 | 测试策略、质量保证 |

### 1.2 修订历史

| 版本 | 日期 | 作者 | 变更描述 |
|------|------|------|---------|
| v1.0 | 2026-12-22 | Agent | 基于 PRD v0.6 与 HEAD 代码完成设计初稿 |
| v1.1 | 2026-12-22 | Agent | 吸收 opencode 评审：D-01 改 `fit_history` working 优先并撤销 RunReadLedger；D-02 纯文本分页/越界空页语义；D-03 裁剪版数据域（不迁移草稿）；D-05 输出登记定稿文件先于行/预查重/打开方式；D-06 保留 deliverables（放弃统一）；D-07 移除密钥扫描代码面+全局脱敏边界；新增取消事实/导出统计口径/规范规则号修正 |
| v1.2 | 2026-12-22 | Agent | 吸收第二轮深度评审：修正基线（63/8/5）与因果验证（重复 842 集中 5 Run、427 在无降级 Run、a64b2da8 重读早于首降级→root cause 降级为待验证，working 优先保留）；数据域正式 Skill 数据放 `WORKSPACE_ROOT` 内、`agent_root` 外 `<PRIVATE_ROOT>`（旧镜像/回滚不可见）+ 配额/TTL/清理覆盖 + 发布排空 + JS RULE-020 不挂数据域；FEAT-05 同步 self-skill-review SS-R012；FEAT-07 提交不确定不得删最终文件+幂等核实+最终孤儿清理+故障注入；FEAT-02 2 分钟目标实测；FEAT-06 固定轨迹不验调用次数 |
| v1.3 | 2026-12-22 | Agent | 吸收 GPT 第三轮静态复核：① 最终孤儿清理与登记提交并发安全（`publish_staged` 前取得按 `(tenant_id, storage_key)` 派生的 PostgreSQL session advisory lock，清理端 `pg_try_advisory_lock` 避让、DB 查询失败/提交状态无法确认跳过、`register`/`save(bytes)`/`append_artifact` 统一 outbound 发布协议与清理覆盖、E-02 增加清理与提交并发故障注入）；② PRIVATE_ROOT 统一为位于 `WORKSPACE_ROOT` 内、`agent_root` 外；发布迁移顺序改为排空→归属确认备份→迁移校验→部署→冒烟→恢复业务；③ review 无进展区分最近检查结果与历史最佳进展，明确 rev6/3→rev7/3+findings 变化→rev7/3+相同停止，补检查点恢复测试；④ NFR-REL-01 统一取消/中断保证边界；⑤ 优先级同步四方向分批（FEAT-02/05 P1、FEAT-07 P0、FEAT-06 随对应功能交付） |
| v1.4 | 2026-12-22 | Agent | 吸收 GPT 第四轮性能防退化复核：孤儿清理改独立低频率 leader-only 有界节拍（单轮文件数/时间预算、确定性分片+内存游标、批量 Artifact 查询禁止逐文件查询、仅疑似孤儿 try-lock+二次核实、复用 LeaderElector/leader_lease 互斥、最多一条连接且不挤占业务连接池）；登记锁约束（`stage_stream` 完成校验后才加锁、加锁/短事务/解锁同一物理连接禁止双连接、预查重命中直接返回零读不加锁）；用量统计扩展多根单次遍历（agent_root+PRIVATE_ROOT 共享 file_count/file_limit 预算，禁止每 Skill 扫描，配额双副本核验）；新增 NFR-PERF-08~10 八项性能防退化矩阵（P95 退化 >5% 初步预警）与 B-06 |
| v1.5 | 2026-12-22 | Agent | 按产品确认撤销 FEAT-04 按 `skill_key` 强制隔离与 `PRIVATE_ROOT`（v1.3/v1.4 相关设计撤回）：保留现有 `<tenant>/<user>/<agent>/data` 共享（同 Agent 所有正式 Python Skill/会话/定时任务共享，不同 Agent 隔离；用户级跨 Agent 共享另评）；取消私有根、双目录配额/TTL 扫描、历史迁移、排空发布、回滚数据切换；保留草稿目录保护、JS 离线隔离、outputs/deliverables 隔离；补共享数据文件命名/独立缓存子目录/原子写/按需并发规范、共享业务密钥可见范围、长期数据 TTL/跨 Agent/草稿读正式数据未决项；NFR-REG-01 与 B-07～B-16 回归；取消事实区分异步在途/迟到结果，review 自动停止仅限同 Run 自动重复；新增 D-14 共享数据治理并修订 D-03/D-04/D-09/D-10/D-13 与相关接口/失败矩阵/风险/问题清单 |
| v1.6 | 2026-12-22 | Agent | B-06 性能复测驱动的实现细化（TASK-011~014）：登记入口取消事务内重复预查重；同一次物理 `AsyncConnection` 完成入口 AUTOCOMMIT 批量/单键预查重、无锁无事务流式暂存、短事务 `pg_advisory_xact_lock` 后 `publish_staged`+`ON CONFLICT` 插入/提交（提交/回滚自动释放锁，重试重取锁并从保留 staged 补发最终 key；append 逻辑锁仍用 session lock）；按 Run 批量预加载已登记输出快照缓存（有界，超限回退，异常/不确定/取消失效），重复命中零连接/零读；保留 stage/publish/discard off-loop 与单连接/锁协调/孤儿清理约束。本地同环境 A/B 小文件 P95 +1.1%、并发 P95 -14.2%，目标 PVC/NFS 待人工复测 |

---

## 2. 需求分析

### 2.1 需求概述

| 项目 | 内容 |
|------|------|
| **模块名称** | Agent 长任务效率、工作区共享保护与输出收尾登记 |
| **模块ID** | MOD-AGENT-RUN-EFFICIENCY |
| **所属系统/产品线** | fluxion-harness（Agent Runtime / Agent Core / Console / Worker） |
| **需求类型** | 技术重构 + 性能优化 + Bug 修复 |
| **业务背景** | 76 份生产 Run 导出 + 生产库核对确认：上下文配置已到上限且生效，但 `fit_history` 先填历史再填当前 Run 导致本轮工作集被挤出→降级→重读；会话历史饱和；共享工作区需补草稿目录保护与文件管理规范（保留同 Agent 多 Skill 共享业务数据能力，不做 skill_key 隔离/私有根/迁移）；输出收尾登记重复哈希/整文件入内存/事件循环/事务阻塞；密钥扫描仍拒绝 Skill 密钥 |
| **核心目标** | 以最小机制修复 `fit_history` 优先级、分页/占位/review/取消事实、共享工作区草稿保护与文件规范、输出登记流式化、移除密钥扫描与规范修正、导出可观测；保持既有业务能力和共享数据访问不收缩；不新增表/迁移/事件写库 |

### 2.2 痛点与价值

| 维度 | 内容 |
|------|------|
| **目标用户** | MSS 值班/运营人员；Skill 作者/平台管理员/运维 |
| **当前问题** | rev18 后：`0446d3b4` 186 轮/31 degraded/24 重复；`1f9b13ab` 32 轮/21 degraded（同 label 被反复记 19 次事件、实际 read_attachment 6 次/对同一 artifact 5 次不同 offset）；`a64b2da8` 17 工具/11 degraded/10 重复（先 older 后 working）；零工具 `0098d508` 仍压 108KB 摘要；同 Agent 40 Skill 共享 `/workspace/data` 是既有业务能力需保留；workspace/skill/宿主可见 `skill-drafts`/`draft-tests` 需保护；输出登记重复哈希/整文件复制；密钥扫描拒绝合法业务密钥 |
| **业务影响** | 一次全量任务数十分钟~一小时；token 浪费（76 Run 3.1 亿输入）；共享目录缺少命名/并发写规范可能互相覆盖；草稿目录可见需隔离；大输出并发阻塞 Runtime 事件循环与 PG 连接；正常 Skill 密钥无法提交 |
| **预期价值** | 当前 Run 工作集保留、重复读/本轮 degraded 下降（不承诺 185+ 轮零降级）；**同 Agent 多 Skill 共享数据业务流保持可用**，跨 Agent 仍隔离，草稿/JS/输出隔离边界清晰；输出登记峰值内存 O(chunk)、事务短、事件循环不阻塞；Skill 密钥可上传/执行；既有能力无回归、导出可核验 |

**用户故事**

| 编号 | 用户故事 | 优先级 |
|------|---------|--------|
| US-01 | 作为安全运营人员，我希望提交一次“8 月事件 → 情报 → 计划”全量查询后能在可接受时间内拿到完整结果，运行前收到真实预计耗时 | P0 |
| US-02 | 作为安全运营人员，我希望 `/stop` 或“先别执行，只告诉我原因”能立即停止/不启动长任务并得到解释 | P0 |
| US-03 | 作为 Skill 作者/对话用户，我希望 Agent 不要在上下文丢失后反复读同一文件、反复 review 同一未修改草稿、反复搬运草稿沙箱文件 | P0 |
| US-04 | 作为 Skill 作者/平台管理员，我希望同一 Agent 下多个正式 Skill 继续共享业务数据空间、文件命名和并发写有明确约定，草稿目录对运行/宿主不可见，JS 不共享工作区数据 | P0 |
| US-05 | 作为 Skill 作者，我希望 Skill 自带业务配置/密钥可随 Skill 包、草稿或数据目录上传并被脚本读取，平台不设限；平台自身凭据仍按既有规范保护 | P0 |
| US-06 | 作为平台运维/管理员，我希望用现有 Run 导出即可验证效果（含冻结预算），不新增数据库写入/性能退化 | P1 |

### 2.3 功能方案

#### 2.3.1 功能清单

| 功能ID | 功能名称 | 功能描述 | 优先级 | 来源 |
|--------|---------|---------|--------|------|
| FEAT-01 | 上下文压缩与重复读治理 | 配置线关闭；`fit_history` 先 `working` 后 `older`（机制缺陷已确认，重复读因果待验证）；降级占位改写；`skill_draft read` 纯文本行分页+`reference_payload` 提示；review revision+findings 摘要第二次即停；导出脱敏与事件/去重统计口径；撤销 RunReadLedger；多指标验证 | P0 | US-03、US-06 |
| FEAT-02 | `incident-auto-response` 单 Skill 冷查询性能 | 85 指标受控并发+失败重试+ETA+不缓存情报结果（Skill 需求承接；≤2 分钟为期望目标，先实测分段耗时后定验收门槛） | P1 | US-01、US-03 |
| FEAT-03 | ETA 与指令遵循 | 长任务预计耗时、只解释不执行、取消回执 + `context_builder` 对已确认 CANCEL/中断的未完成调用合成未知事实；异步仍在执行/迟到结果/用户要求继续保持正常等待/接收/继续；`SKILL.md` 更新 | P0 | US-01、US-02 |
| FEAT-04 | 工作区与数据管理（保留共享，裁剪版） | 保留现有 `<tenant>/<user>/<agent>/data` 共享（同 Agent 所有正式 Python Skill/会话/定时任务共享，跨 Agent 隔离）；撤销 PRIVATE_ROOT/按 skill_key 隔离/双目录扫描/历史迁移/排空发布；草稿 `draft-tests`/`skill-drafts`/`.draft-activity` 原位隔离，workspace/宿主拒绝草稿前缀，正式 Skill 保留共享 data 且不暴露草稿；JS/offline 不挂共享数据（RULE-020）；outputs/deliverables 隔离不变；共享数据文件命名/独立缓存子目录/原子写/按需并发规范；TTL/跨 Agent/草稿读正式数据/共享密钥边界另评 | P0 | US-03、US-04 |
| FEAT-05 | Skill 配置/密钥上传与支持（含移除扫描与 self-skill-review） | 移除 `_scan_secrets`/`SECRET_SCAN`/`SECRET_DETECTED` 拒绝及 UI/测试/规范项；同步 `self-skill-review` SS-R012（保留内部 URL 检查、业务凭据不报 error）；Skill 文件原样；平台全局日志/导出仍脱敏；修订 secret 两条规则与过时描述 | P1 | US-05 |
| FEAT-06 | 回归验证与可观测 | working 保留/多指标验证（固定轨迹不验调用次数）/分页/review/取消事实边界/85 并发实测/共享数据保持+草稿保护+JS 隔离/密钥上传+SS-R012/输出登记提交不确定与孤儿故障注入/导出双口径；八项性能防退化矩阵（P50/P95、连接池/锁泄漏、大量小文件、有界清理）；NFR-REG-01 既有能力回归（B-07～B-16，含共享 OutputArtifactWriter 全调用方/定时任务/Worker/异步/卡片 Skill）；不新增表/迁移/审计写入 | 随对应功能交付 | US-06 |
| FEAT-07 | 输出收尾登记流式化与 IO 优化 | `open_file_no_follow`+`stage_stream`→文件先于行发布→短事务；**提交不确定不删最终文件/幂等核实/最终孤儿清理+故障注入**；advisory lock（stage 校验后加锁、同连接完成加锁/短事务/释放、预查重命中零读不加锁）协调在途登记与清理；孤儿清理独立低频 leader-only 有界分批+批量查询（仅疑似孤儿锁+核实、单连接不挤占业务池）；`register`/`save(bytes)`/`append_artifact` 统一 outbound 发布协议；消除整文件内存/第三次哈希/事件循环同步写/事务内文件 IO；FinalMedia/save(bytes)/append 收口；共享 PVC 吞吐基线 | P0 | US-06 |

#### 2.3.2 字段约束

无新增持久化表/字段；仅以下内存/文件/接口契约：

| 对象 | 字段/形态 | 约束 |
|------|-----------|------|
| `fit_history` 填充顺序 | 保护 prefix/pinned/head/当前完整工具轮；先 `working` newest-first，再 `older` newest-first；不足才 degraded/drop | 纯函数；无新配置/状态/DB；降级仍可见记录 |
| `skill_draft read` 响应 | `path/type/encoding/size/revision/content/next_offset_line/truncated/total_lines` | 文本文件按 `RESOURCE_PAGE_LINES`/`RESOURCE_PAGE_BYTES`/`MAX_RESOURCE_PAGE_LINES` 经纯文本 helper 分页；越界 `offset_line` 返回空页/`truncated=false`（与 `read_skill_resource` 一致），类型/范围非法才参数错误；目录/二进制原结构+`revision` |
| 数据域路径 | 正式 Python Skill `<agent_root>/data`（同 Agent 所有正式 Skill/会话/定时任务共享，跨 Agent 隔离，保持现状）；草稿 `<agent_root>/draft-tests/<draft_id>/data`（原位隔离）；用户工作区 `<agent_root>/data`；`skill-drafts/`、`.draft-activity` 原位；JS/offline 无共享数据域 | 不新增 PRIVATE_ROOT/不按 skill_key 切分；WorkspaceLayout 校验；workspace/宿主拒绝 `skill-drafts`/`draft-tests` 及 canonical symlink 目标；共享数据命名/独立缓存子目录/原子写/按需并发规范；TTL 生命周期不变 |
| `reference_payload` | `{"artifact":{artifact_id,size,checksum,preview},"read_hint":"..."}` | `artifact` 四键不变；新增确定性 `read_hint`（`read_attachment(artifact_id, offset, limit)`、单页 20000 字符、cursor/offset 续读）；写/重建共用函数 |
| `degraded` 统计 | `degraded_occurrences`（每请求事件）与 `degraded_unique_results`（按 tool_call_id/资源版本去重） | `CONTEXT_COMPACTED` payload additive 增 `degraded_call_ids`；无 DB 字段 |

### 2.4 范围与边界

| 类别 | 内容 |
|------|------|
| **范围（In Scope）** | FEAT-01 `fit_history` working 优先/占位/分页/review/导出脱敏与口径（机制缺陷确认、重复读因果多指标验证）；FEAT-04 工作区保留共享（`<tenant>/<user>/<agent>/data`，同 Agent 所有正式 Python Skill/会话/定时任务共享，跨 Agent 隔离）+ 草稿目录隐藏/宿主拒绝 + JS RULE-020 + 文件命名/原子写/并发规范 + 规范/文档修订；FEAT-05 移除平台密钥扫描+self-skill-review SS-R012 同步+共享业务密钥边界说明；FEAT-06 回归与 NFR-REG-01/B-06/B-07～B-16；FEAT-07 输出登记流式化/单连接锁/提交不确定安全/有界 leader-only 孤儿清理；FEAT-03 平台取消回执+context_builder 取消事实（区分异步在途/迟到结果）；FEAT-02/03 Skill 脚本 deferred |
| **非范围（Out of Scope）** | 调整历史预算/外置阈值或压缩核心算法；新增通用进度/超时框架；`RunReadLedger` 可见性短路；**按 skill_key 隔离/PRIVATE_ROOT/数据目录迁移/双目录扫描/排空发布/回滚数据切换**；迁移 `skill-drafts`/`draft-tests`/`.draft-activity`/outputs/deliverables；修改现有用户数据 TTL/生命周期；跨 Agent 数据共享改造（另立评估）；草稿测试读取正式业务数据的显式授权/快照改造；统一 `outputs/` 与 `deliverables/` 物理根；对 Skill 业务密钥做文件读取限制或新增注入机制；开启情报结果缓存；修改事件筛选/遏制/推送业务规则；自动删除用户草稿；重构共享存储/统一 PVC/对象存储；共享数据目录分布式锁；重写其他 Skill；自然语言引擎级拦截 |
| **前置假设** | 生产 rev16/17/18 配置已生效且无 Agent 覆盖；`incident-auto-response` 源码从 Console 草稿/导出包获取（本地无独立源码，Q-03）；情报接口允许受控并发（默认 4–8；≤2 分钟为期望目标，需实测分段耗时后定门槛）；**产品已确认保留同用户同 Agent 共享数据（`tenant+user+agent`），不按 skill_key 隔离；旧 data 不迁移；TTL/跨 Agent/草稿读正式数据/共享密钥后续单独评估**；FEAT-07 纳入本次+上线前 PVC 吞吐实测 |
| **有意妥协 / 技术债** | ① 同 Agent 多 Skill 共享 `data/` 的并发写不加分布式锁，按原子写/业务版本检查约定，命名冲突用独立子目录规范；② `outputs/`（Skill）与 `deliverables/`（workspace shell/Worker Task）物理根保留，不统一；③ `fit_history` 修复后 185+ 轮仍可能超预算，需分页/原文指引恢复；④ 提交结果不确定保留文件时可能留无行最终孤儿，由新增宽限期清理处理；⑤ 保守字节估算换 tokenizer 估算不做；⑥ 长任务细粒度进度/超时不做；⑦ 合成取消消息不保证外部操作不重复（模型提示非平台幂等锁），且仅在 CANCEL/确认中断时生成；⑧ 移除 Skill 业务凭据检查后平台 Owner 凭据误贴 Skill 包不再机检拦截（规范仍禁）；⑨ 现有用户数据 TTL/生命周期不变，长期业务数据被清理风险单列评估；⑩ 跨 Agent 共享/草稿读正式数据/共享密钥隔离不在本轮 |

### 2.5 验收条件

#### 2.5.1 业务规则与约束

| ID | 类型 | 描述 | 验证场景 |
|----|------|------|---------|
| RULE-01 | 系统约束 | 配置冻结值不变（251904/32768/summary），不新增配置项/表/迁移/事件写库 | S-07 |
| RULE-02 | 业务规则 | `fit_history` 保护 prefix/pinned/head/最新完整轮后先填 `working` 当前 Run 再填 `older` 历史；仍不足才 degraded/drop 且可见记录；**重复读因果未证实，验收同时看工作集保留率/实际重复读率/Token/完成率（固定轨迹只验结构）** | S-02、E-03 |
| RULE-03 | 业务规则 | `skill_draft read` 文本文件支持 `offset_line/limit_lines` 纯文本分页；越界 offset 空页/`truncated=false`（与 `read_skill_resource` 一致），类型/范围非法才参数错误 | S-03、E-04 |
| RULE-04 | 系统约束 | 同 draft + 同 revision + 同 findings 摘要且 errors>0 的 `self-skill-review` 第二次直接特判触发 NO_PROGRESS 停止（不依赖 `_count_failure` 5 次/2 次计数语义）；区分最近检查结果与历史最佳进展：同 draft+同 revision+同摘要（errors/warnings/findings）且 errors>0 第二次直接停止并持久化于既有检查点；仅当 revision 更新且 errors 严格低于历史最佳才重置 no-progress 计数；**SS-R012 自评凭据报错已按 FEAT-05 移除/放宽，不阻碍合法业务密钥** | S-04、S-08 |
| RULE-05 | 系统约束 | 正式 Python Skill 保留现有 `<agent_root>/data` 共享（同 Agent 所有正式 Skill/会话/定时任务共享；跨 Agent 隔离）；草稿 `draft-tests/<draft_id>/data`、`skill-drafts`、`.draft-activity` 原位隔离；workspace shell/宿主工具拒绝 `skill-drafts`/`draft-tests` 前缀及 canonical symlink 目标；正式 Python Skill 保留共享 data 访问且不暴露草稿目录；JS/offline 不挂共享工作区数据（RULE-020）；不创建 PRIVATE_ROOT、不迁移 | S-05/S-06/S-13/E-06/B-02/B-09 |
| RULE-06 | 系统约束 | 同 Agent 多 Skill 共享 `data/`：业务数据允许跨 Skill 读写；Skill 自身缓存/临时状态建议独立子目录；文件更新用同目录临时文件+`os.replace` 原子替换，涉及并发读改写的业务数据按需版本检查/互斥更新；平台不按 Skill 强制限制目录/不加分布式锁；草稿测试 reset 只清本草稿；共享文件版本变化后的重读有效 | S-06/B-02/B-09/B-14 |
| RULE-07 | 业务规则 | Skill 自带业务配置/密钥可随 Skill 包/草稿/`SKILL_DATA_DIR` 上传、读取、执行；移除 `_scan_secrets`/`SECRET_SCAN`/`SECRET_DETECTED` 拒绝；**同步 self-skill-review SS-R012：保留内部地址检查、业务凭据不报 error**；平台全局日志/事件/导出仍按既有 redaction 打码；平台 Owner 凭据仍守 `secret` | S-08、E-07 |
| RULE-08 | 系统约束 | 输出登记：预查重一次 → `open_file_no_follow`+流式暂存校验（≤2×SHA-256、无整文件 bytes、to_thread 无事务）→**文件先于行**：`stage_stream` 完成且校验通过后、`publish_staged` 前取得按 `(tenant_id, storage_key)` 派生的 PostgreSQL session advisory lock；同一物理连接完成加锁 → 发布唯一 key → 短事务查重+插入/提交 → finally `pg_advisory_unlock` 或丢弃连接（禁止归还仍持锁连接、禁止同时占两条连接）；预查重命中直接返回（零读/不加锁）；**提交结果不确定不得立即删除已发布最终文件**（保持锁下有限次幂等重试/按 id 核实，仍未确定保留文件+孤儿告警）；确定未提交/冲突 loser 清理自己的 key/staged；**最终孤儿清理覆盖 `outbound/` 无行最终文件（宽限期）**：独立低频 leader-only 维护、单轮文件数/时间预算、分片+内存游标、批量 Artifact 查询（禁止逐文件查询）；仅批量无行的疑似孤儿逐个 `pg_try_advisory_lock` 同 key+持锁二次核实，锁忙/DB 查询失败/提交状态无法确认跳过本轮/候选；最多一条连接不挤占业务池；`register`/`save(bytes)`/`append_artifact` 统一经 `OutputArtifactWriter` 共享协议；重复登记（已有 checksum）零读，路径交付仍需算 checksum；`FinalMediaRegistrar`/`save(bytes)` 不在事件循环同步 | S-01、S-11、E-01、E-02 |
| RULE-09 | 系统约束 | 导出 `history_budget_tokens` 可核验（不再 `***`）；统计区分丢组/marker-only/degraded occurrences/unique/summary；保留 `partial` 有意命名；取消后下一 Run 仅对确认 CANCEL/中断的未完成调用合成未知/取消事实（不写成成功/失败，只是模型提示不保证外部操作不重复）；后台异步仍在执行/迟到结果/用户要求继续不误判取消 | S-07/S-12/E-05/B-13 |
| RULE-10 | 系统约束 | 性能防退化（NFR-PERF-08~10）：同环境基线执行八项测试（短 Run/长会话压缩/100 小文件 P50/P95/16MiB 内存与事件循环/高并发连接池与锁泄漏/40 Skill 收尾扫描/大规模清理有界批量查询/重复登记零读）；P95 退化 >5% 为初步预警线（最终门槛按基线波动确认）；清理/扫描资源上限使用命名常量，不新增配置/表/连接池 | B-06、S-06、S-11、E-02 |
| RULE-11 | 系统约束 | NFR-REG-01 既有能力防回归：除声明的草稿/JS/输出隔离、凭据/停止策略变化外，普通对话、跨轮业务约束/附件、多 Skill 共享、定时任务、Worker、异步执行、图片/附件/ZIP/导出/IM 交付、历史版本读取、self-skill 闭环保持既有契约；共享底层组件（`OutputArtifactWriter`/`WorkspaceStore`/`failure`/`context_builder`）修改覆盖全部调用方回归；共享文件版本变化后的合理重读不计无效重复；第一/第二批独立验收 | B-07～B-16、B-06 |

#### 2.5.2 功能验收场景

| 场景ID | 设计影响 / 备注 |
|--------|----------------|
| S-01 | 16MiB Skill 输出流式登记正确交付；期间另一并发请求不被阻塞 |
| S-02 | 长 Run/历史饱和下当前 Run 刚读文件保留在上下文，不被 `older` 历史挤出；同时记录工作集保留率/实际重复读率/Token/完成率，不把固定轨迹回放当调用次数下降 |
| S-03 | `skill_draft read` 纯文本行分页拼全 >32KB 文件；外置引用带 `read_attachment` 提示；越界 offset 空页 |
| S-04 | 同一 Run 内自动重复 review：同 draft+同 revision+同 findings/errors/warnings 摘要第二次触发 NO_PROGRESS；用户新消息/新 Run/明确要求复核重新获得一次；摘要变化不判相同 |
| S-05 | 同 Agent 多正式 Python Skill 共享 `<agent_root>/data`（A 写 companies.json，B/C 读取）；跨 Agent 隔离；workspace/宿主工具看不到/拒绝 `skill-drafts`/`draft-tests`；JS 不挂共享数据 |
| S-06 | 同 Agent 多 Skill 并发共享 data 按文件命名/原子写/按需并发约定工作；草稿 reset 只清本草稿；配额/TTL 保持现有单树逻辑 |
| S-07 | Run 导出含可核验 `history_budget_tokens=251904`、压缩统计双口径；`partial` 有意命名保留 |
| S-08 | 含 `config/ti_source.json` 的 Skill 包/草稿可导入、保存、读、review、submit、执行，不被 `SECRET_DETECTED` 拒；日志/导出仍脱敏 |
| S-09 | 正式 Skill `outputs/` 与 workspace shell/Worker Task `deliverables/` 各按原契约工作，`deliver_artifact`/FinalMedia 不被 Trust 误拒 |
| S-10 | `incident-auto-response` 85 指标并发、ETA、只解释不执行；≤2 分钟为期望目标，先记录分阶段耗时与可接受门槛（Skill 需求承接；人工） |
| S-11 | 重复登记返回同一 artifact id，不新增行/文件；staged/自己发布文件清理 |
| S-12 | `/stop` 取消后收到回执，下一 Run 对确认取消的未完成调用含“已取消/结果未知”合成 TOOL 事实且不自动恢复；异步仍在执行/迟到结果不误判取消（合成提示不保证外部操作不重复） |
| S-13 | 正式 JavaScript Skill 在隔离 temp workspace 断网执行，无 platform/egress/技能数据域/共享工作区挂载；仅登记本次产物（RULE-020） |
| E-01 | 登记前文件改动/超限 -> 明确错误，无 artifact 行/最终文件/staging 残留 |
| E-02 | 提交确认丢失/DB 失败/并发登记/清理与未提交 COMMIT 并发 -> 幂等复用或显式失败；清理锁忙/DB 不明跳过，只针对自己的 key/staged；已提交保留 |
| E-03 | 历史饱和（working 超预算时）仍保留最新完整轮与受保护内容，降级可见，模型可经分页/原文续读 |
| E-04 | 非法 `offset_line/limit_lines` 类型/范围拒绝；越界 offset 空页；二进制/目录不按文本分页 |
| E-05 | 取消/执行中断/后台异步在途/结果延迟到达/用户明确继续的状态区分：仅确认取消/中断合成未知事实，其余保持等待/接收真实结果/继续 |
| E-06 | 越权/路径穿越/符号链接（含 `skill-drafts`/`draft-tests` 前缀）被宿主解析器/沙箱拒绝；workspace/宿主不可见草稿；共享 data 仍可访问 |
| E-07 | Skill 配置文件缺失/错误由 Skill 显式报错；平台不拦截正常密钥上传 |
| B-01 | 文件大小阈值、8–32KB 内联与 >32KB 外置预览/分页指引、超单文件上限拒绝 |
| B-02 | 现有共享 `<agent_root>/data` 保持原位可读写；草稿/测试数据/`.draft-activity` 原位不迁移；无 PRIVATE_ROOT/无兼容双路径 |
| B-03 | 零工具 Run/长会话压缩统计双口径正确；冻结预算可见 |
| B-04 | 情报并发限流与 12004/401 结果口径完整（Skill 需求承接；人工） |
| B-05 | 共享数据发布/回滚与无迁移检查：保留现有 data 路径、无 PRIVATE_ROOT/无排空、草稿隐藏与 JS 隔离、回滚后共享数据仍可读 |
| B-06 | 八项性能防退化基线（短 Run/长会话压缩/100 小文件/16MiB/高并发/同 Agent 40 Skill 共享数据大量文件收尾扫描/大规模清理有界/重复零读）、leader-only 单副本、批量查询、单连接与 P95 5% 初警 |
| B-07 | R-01 普通对话/短会话保持既有行为（对应评审建议 R-01） |
| B-08 | R-02 长会话跨轮业务约束、用户限制条件与历史附件保留（共享文件修改后的重读有效） |
| B-09 | R-03 多 Skill 协同与历史数据兼容（同 Agent 共享 companies/incidents/intelligence；跨 Agent 仍隔离） |
| B-10 | R-04 定时任务连续执行与状态恢复（同 Agent 共享数据可复用） |
| B-11 | R-05 Worker 后台执行、重试与续接（与 Runtime 共享数据一致） |
| B-12 | R-06 图片、附件、ZIP、导出及 IM 交付（OutputArtifactWriter 全调用方） |
| B-13 | R-07 异步工具延迟返回与取消区分（在途等待/迟到结果/用户继续不误判） |
| B-14 | R-08 self-skill-creator 与 self-skill-review 完整开发闭环（含共享文件规范与新 Run 复查） |
| B-15 | R-09 现有卡片 Skill 2.6.3 真实业务回归（Pillow 图片生成、产物登记、实际消息发送） |
| B-16 | R-10 高并发 Run、数据库连接池与维护任务相互影响（无连接池耗尽/锁泄漏/业务拖慢） |

#### 2.5.3 非功能指标

| 指标ID | 类型 | 目标值 | 测量方法 |
|--------|------|-------|---------|
| NFR-PERF-01 | 冷 85 指标全量 | 不触发 900s 超时；≤2 分钟为期望目标（非当前硬门槛，理想 4/6/8 并发下限 ~203/136/102s），先实测鉴权/单条/串行段/限流/重试后定验收门槛 | Skill 耗时+导出 |
| NFR-PERF-02 | 16MiB 输出登记峰值内存 | O(1MiB chunk)，不随文件大小线性增长 | 单测/tracemalloc/RSS |
| NFR-PERF-03 | 单文件登记 SHA-256 次数 | ≤2（collect + 登记流式校验各一次） | 调用计数/单测 |
| NFR-PERF-04 | 输出登记复制 | 在 `to_thread`，不持 PG 行事务（仅在专用连接持有 session advisory lock；加锁/短事务/释放同一物理连接）、不阻塞事件循环；stage 复制阶段不加锁 | 单测（mock 慢 stage 仍调度；事务断言；advisory lock 持有/释放/单连接断言） |
| NFR-PERF-05 | 当前 Run 工作集保留/重复读验证 | `fit_history` working 优先；工作集保留率/实际重复读率/Token/完成率以真实 A/B 或样本验证（固定轨迹只验结构；不承诺 185+ 零降级） | compactor 单测+真实 Run A/B 或人工统计 |
| NFR-PERF-08 | 性能防退化（八项矩阵） | 同环境对比：普通短 Run 端到端、长会话压缩同预算耗时无明显退化；100 小文件登记 P50/P95 对比现有版本；16MiB 内存下降/事件循环不阻塞；高并发登记无连接池耗尽/无锁泄漏；同 Agent 共享数据目录大量文件收尾扫描耗时可控（既有单树复杂度）；大规模历史产物清理单轮有界且 DB 批量查询；重复产物登记命中零读；**同环境 P95 退化 >5% 为初步预警线**（最终门槛按基线波动实测确认） | 压测/性能测试留档；B-06 |
| NFR-PERF-09 | 孤儿清理有界执行 | 独立低频率 leader-only；单轮文件数/时间预算（命名常量）、分片轮转+leader 内存游标、批量 Artifact 查询（禁止逐文件查询）、仅疑似孤儿 try-lock+持锁二次核实、最多一条连接且不挤占业务连接池、不挂高频维护循环/每 Run 路径；保留共享数据不新增双目录扫描/迁移 | 大规模产物/查询计数/连接池测试；B-06 |
| NFR-PERF-10 | 小文件登记锁开销 | `stage_stream` 完成校验后才加锁；加锁/短事务/解锁复用同一物理连接且禁止同时占两条连接；预查重命中直接返回（零读/不加锁/不写事务）；100 小文件批量与高并发 P50/P95、连接池/锁泄漏 | 性能/连接/锁断言；B-06/S-11/E-02 |
| NFR-DBIO-01 | 数据库 IO | 无新增表/迁移/事件写库；数据域纯内存无新增查询/行；输出登记短事务不含文件复制（预查重命中直接返回；未命中新增一次既有索引预查重 + 同连接 advisory lock/短事务/unlock 常数次 roundtrip，不随文件大小增长）；孤儿清理每批一次批量 `IN` 查询（禁止逐文件查询），仅疑似孤儿 try-lock+二次核实；DB 不可用/连接池压力高跳过 | 代码审查+单测查询/连接计数 |
| NFR-REL-01 | 可靠性 | 用户明确取消或确认执行中断后平台不得因历史恢复自动重新调度已取消执行；**后台异步工具仍在执行/结果延迟到达/用户明确要求继续时保持等待、接收真实结果或按正常流程执行，不得误判取消**；未确认的外部副作用保持未知（合成 TOOL 仅为模型提示，不写成成功/失败）；模型不得在用户未明确要求时自动恢复全量执行；外部系统写入幂等由对应业务 Skill 负责；输出/结果不丢失（提交不确定不删最终文件；孤儿清理覆盖 staged+final，清理前确认无在途登记、DB 失败或提交状态不明时跳过）；降级可见；同 Agent 多 Skill 共享 data 的写入按原子写/业务并发约定，草稿/JS/输出隔离不变 | 现有语义+新增用例；S-12/E-05/B-13/E-02 |
| NFR-SEC-01 | 平台凭据 vs Skill 业务密钥 | 平台 Owner 凭据禁止面不变；Skill 业务密钥文件上传/保存/读取/执行原样；全局日志/事件/导出仍 redaction | 既有 canary+新用例 |
| NFR-SEC-02 | 沙箱/宿主路径隔离 | 正式 Python Skill 保留共享 `<agent_root>/data` 访问但不暴露 `skill-drafts`/`draft-tests`/`.draft-activity`；workspace shell/宿主工具看不到/拒绝 `skill-drafts`/`draft-tests` 与 canonical symlink 目标；JS/offline 不挂共享数据（RULE-020）；不创建 PRIVATE_ROOT/不隔离 skill_key 数据路径 | 单测+bwrap 真实沙箱；S-05/S-13/E-06 |
| NFR-REG-01 | 既有能力防回归 | 除需求明确声明的数据隔离（草稿/JS/输出）、凭据校验与停止策略变化外，普通对话/短会话、长会话跨轮业务约束与历史附件、多 Skill 共享与历史数据、定时任务连续执行与状态恢复、Worker 后台/重试/续接、图片/附件/ZIP/导出/IM 交付、异步工具延迟返回与取消区分、self-skill-creator/self-skill-review 闭环、现有卡片 Skill 2.6.3、高并发 Run/连接池/维护任务互不挤占保持原有契约；共享底层组件修改覆盖全部调用方相关回归；共享文件版本变化后的重读有效；第一/第二批独立验收 | B-07～B-16+既有自动化套件 |

#### 2.5.4 验证环境假设

| 维度 | 假设 | 验证方式 / 参数 | 不满足时 |
|------|------|----------------|---------|
| 容量 | 大文件输出默认单文件 16MiB、总 64MiB（以 `skill_output_max_*` 设置为准）；并发 2 Run/工具 | 本地 PG+Redis 集成、bwrap 沙箱、16MiB 样例 | 记录缺失与 owner，拆分批次 |
| 硬件 | 生产 workspace/artifacts 为两块独立 RWX PVC；吞吐/IOPS 待实测 | 生产/同构 NFS 16MiB×并发压测 | 记录基线缺失与 owner（运维），不承诺 MB/s |
| 依赖 | PG、Redis、bwrap（测试镜像）、Console 内部 API、情报接口（Skill 验收） | `make acceptance`/相关 pytest；人工 scenarios.md | Skill 源码未就绪时 FEAT-02/03 标 deferred，不伪装通过 |
| 测试预算 | runtime/core/console/worker 单测与集成（working 优先、分页、review、取消事实、共享数据保持/草稿隐藏/宿主拒绝、输出登记流式/顺序/去重/清理、密钥扫描移除、导出脱敏、NFR-REG-01 既有能力回归）；浏览器 E2E 不做；B-07～B-16 人工回归 | 任务文档声明 Tests | 未覆盖风险记录 owner |

---

## 3. 技术设计

### 3.1 现状与边界

| 维度 | 内容（带证据） |
|------|----------------|
| **受影响入口与调用链** | ① 压缩/占位：`packages/agent-core/src/muad_agent_core/context/compactor.py:fit_history`（**`:445-450` 先 `_fill_groups(older...)` 后 `_fill_groups(working...)`**）、`_omitted_result_text`、`layers.py`、`agent/runner.py:_compacted`（`:1782-1807`，Runtime/Worker 共用）；② 读取/取消：`agent-runtime/.../application/skill_tools.py:read_skill_resource/execute_skill`、`draft_tools.py:read/dispatch`（schema `additionalProperties:false`）、`attachments/tools.py:read_workspace_file/resolve_workspace_path/resolve_workspace_file`、`skill_draft_client.py:read`、`console-platform/.../skill_draft_service.py:read`（响应无 revision）、`skill_sdk/skill_resources.py:line_page`（Path 接口，越界返回空页）、`failure.py:_review_progress/_count_failure`、`skill/result_profiles.py`（review 报告含 errors/warnings/fingerprint/findings）、`context_builder.py:_paired_tool_results/_tool_exchange`（丢弃无结果 tool_calls）；③ 数据域/沙箱：`agent-core/sandbox/workspace.py:WorkspaceLayout/WorkspaceStore`、`sandbox/workspace_shell.py:WorkspaceShellRunner`（`deliverables` 根）、`sandbox/bwrap.py:build_bwrap_argv`（bind `workspace_dir` `/workspace`）、`skill/sandboxed.py:_prepare_workspace/_sandbox_spec`（bind agent 根，data=`workspace/data`，output=`outputs`）、`skill/draft_shell.py:_sandbox_spec`、`agent-runtime/infrastructure/draft_test_workspace.py`、`packages/common/draft_testing.py`、`console-platform/.../skill_draft_store.py`（`{root}/{tenant}/{user}/{agent}/skill-drafts/{key}`、`.draft-activity`、`_remove_test_data` 用 `draft-tests`）、`agent-worker/worker/workspace_maintenance.py:_draft_recently_active`、`agent-worker/worker/executor.py:361-410`、`agent-worker/worker/agentic_skills.py:153-174`（Worker 两 Skill 路径用 agent 根与 `/workspace/data`）、`api/artifacts.py:write_workspace_task_artifact_endpoint`（origin WORKSPACE→deliverables、SKILL→outputs）、`agent-worker/application/agentic/workspace.py`；④ 输出登记：`output_service.py:OutputArtifactWriter.save_registered/_register_in_transaction/_write_registration_file/_read_output_snapshot/_row`、`SkillOutputTrust.check`（`_MANAGED_SKILL_OUTPUT_PATH` 匹配 `skill-<32hex>`/UUID）、`skill_tools.py:_workspace_execution_id` 返回 `skill-<32hex>`、`attachments/tools.py:_register_workspace_path`（已 to_thread resolve_workspace_file）、`final_media.py:FinalMediaRegistrar.apply`（同步 resolve_workspace_file）、`artifact-store/nfs.py:stage_stream/publish_staged/cleanup_staged`、`immutable.py:copy_stream_to_temp`、`task_artifacts.py:write_task_artifact_from_workspace`（用 `open_file_no_follow`+`stage_stream`）、`commit_verification.py:verify_artifacts_committed`（只查行） |
| **受影响调用方、契约与测试** | `tests/agent_core/test_context_compactor.py`、`test_context_layers.py`、`test_failure_state.py`、`test_skill_output_path.py`、`test_sandboxed_skill_executor.py`、`test_sandbox_runner.py`；`tests/agent_runtime/test_skill_tools.py`、`test_artifact_output_registration.py`、`test_workspace_shell_tool.py`、`test_output_artifacts.py`、`test_skill_output_boundary.py`、`test_media_compat.py`、`test_context_*`；`tests/agent_worker/test_agentic_artifact_parity.py`、`test_workspace_assembly.py`；`tests/acceptance/user_skill_sandbox/test_s_02.py`、`test_s_11.py`、`test_draft_shell.py`、`workspace_probe.py`；Console `skill_draft_store`/`skill_draft_service`/`execution_export` 测试；**Skill 包密钥扫描移除改动面**：`tests/console_skill/test_validator_boundaries.py:195-209`、`test_import_api.py:49-52`、`test_javascript_package.py:93`、`tests/frontend/test_skill_module_contract.py:60`；`tests/agent_worker/test_scheduled_v2_drafts.py:1043` 属定时任务 Draft `SECRET_DETECTED` 检查，保持拒绝；`tests/console_platform/test_execution_export_api.py:224-243`（partial 有意命名保留）。改动会破坏的契约：`skill_draft read` 响应 additive 字段、`reference_payload` 新增 `read_hint`、Console draft read additive `revision`、`_scan_secrets`/SECRET code 移除、`SkillExecutionRequest` host/sandbox 分离、Worker 两路径；**不迁移草稿/测试数据路径、不统一 outputs/deliverables** |
| **可复用的既有机制** | `WorkspaceStore` 租约/配额/用量/TTL 与 `scan_workspace_usage`；`WorkspaceLayout` 路径校验；`SandboxMount/SandboxSpec`/bwrap argv（可加 tmpfs/空挂载隐藏）；`draft_shell` 的 temp workspace + bind data/output 模式；`muad_skill_sdk`（agent-core/Console/Runtime 共同依赖，可放共享纯路径 helper + `skill_resources` 分页）；`failure.py` 失败状态机；`NfsArtifactStore.stage_stream/publish_staged/discard_staged/cleanup_staged`；`task_artifacts` 的 `open_file_no_follow`+流式暂存模式；`OutputArtifactWriter.find_registered`/`verify_artifacts_committed`/错误码；`muad_logging.redaction` 唯一脱敏；`WorkspaceShellRunner._scan_deliverables` |
| **明确不改的部分** | 不改预算/阈值/压缩算法/摘要模型；不改工具事件 v2 契约与 stdout 结果契约；不改交付/投递协议；不改 Worker Task artifact `origin=WORKSPACE|SKILL` 根；不改平台 Owner 凭据存储/解析；不新增进度/超时框架；不改情报业务规则；不改 `SkillDraftStore`/`draft-tests`/`.draft-activity` 既有路径与删除/保活逻辑；不改 `partial` 有意命名 |
| **约束与未知项** | Spec 正确规则号：`artifact/harness-skill#RULE-skill-001`（不可变发布/缓存）、`RULE-002`（孤儿清理范围需扩展）、`RULE-008`（产物准备/截断预览）、`RULE-015`、`RULE-019`、`RULE-020`（JS 不得获得共享工作区数据）、`secret/harness-secret#RULE-secret-001`、`RULE-001`、`snapshot/harness-snapshot#RULE-001/003/004/005/009`、`test/harness-test#RULE-test-001`；新增证据：`skills/self-skill-review/scripts/check.py:647-661` SS-R012 与 `references/rules.md:18`/`tests/skills/self_skill_review`；`commit_verification.py:20` 新事务查询无法区分未提交与 COMMIT 在飞，`runtime/main.py:395` 只有 `cleanup_staged`；`sandboxed.py:345-360` 非 `.py` 已 temp isolated/断网/无 platform；未知：bwrap `--tmpfs`/空挂载隐藏原位 `skill-drafts`/`draft-tests` 需真实测试；生产 NFS 16MiB×并发吞吐待实测；`incident-auto-response` 源码不在仓库（Q-03）；旧 `data/` 归属需运维确认 |

### 3.2 方案选型

#### 备选方案对比

| 对比维度 | 权重 | 方案A（采用） | 得分 | 方案B（否决） | 得分 |
|---------|------|--------------|------|--------------|------|
| 功能完备性 | 30% | `fit_history` working 优先（多指标验证）+ 分页/review + **保留同 Agent 共享数据** + 草稿隐藏/宿主拒绝 + JS 隔离 + 流式登记提交不确定安全/有界孤儿清理 + 移除平台扫描与 SS-R012 业务凭据报错 + NFR-REG-01 既有能力回归 | 5 | RunReadLedger 短路/按 skill_key 隔离/PRIVATE_ROOT 迁移/统一 outputs/保留扫描/事务不确定删文件 | 2 |
| 性能预期 | 25% | 无新增表/行/查询（登记多一次既有索引预查重+advisory lock 常数次）；流式 O(chunk)；本轮工作集优先；无 runner seam；保留现有共享单树扫描/清理，无迁移/双目录扫描；性能防退化 NFR-PERF-08 | 5 | 读取全文缓存/新增表/长事务写文件/错删文件重做/全量扫描 outbound/双连接锁 | 2 |
| 实现复杂度 | 20% | 纯函数优先级/分页 helper/裁剪版原位隐藏/复用 stage_stream+open_file_no_follow | 4 | 跨宿主 seam/草稿大迁移/Trust 白名单冲突 | 1 |
| 维护成本 | 15% | 单一 helper 放共同依赖、单一不可变发布原语、原位目录 | 4 | 双路径兼容/双层契约 | 2 |
| 风险评估 | 10% | 无数据迁移/无排空/无 PRIVATE_ROOT；草稿隐藏/宿主拒绝与 JS 隔离保留；共享数据并发/密钥可见范围用规范与后续评估管理；提交不确定保留孤儿由有界清理处理；共享底层调用方回归 NFR-REG-01 | 4 | 伪短路无效/强制隔离破坏共享业务流/Trust 误拒/删文件有行无文件/未回归调用方 | 1 |
| **最终得分** | **100%** | | **4.5** | | **1.7** |

#### 关键决策记录

| 决策点 | 选择 | 被否决项 | 理由 | 可逆性 |
|--------|------|---------|------|--------|
| D-01 上下文重复读 | **改 `fit_history` 填充顺序：先 `working` 当前 Run 再 `older` 历史**（保护 pinned/head/当前完整轮；仍不足才降级）；`skill_draft` 分页/引用提示/占位改写；**撤销 RunReadLedger 可见性短路**；**重复读因果未证实**：验收同时看工作集保留率/实际重复读率/Token/完成率（固定轨迹只验结构） | RunReadLedger 可见性短路；无条件 unchanged；不变更 compactor；以压缩事件数/固定回放宣称调用次数下降 | older 先于 working 是已确认机制缺陷，但 842/974 重复集中 5 Run、427 在无降级 Run、a64b2da8 重读早于首次降级记录，不能把降级当已证实主因；优先级修复无新表/配置/跨宿主接缝 | 易 |
| D-02 `skill_draft read` 分页 | `muad_skill_sdk.skill_resources` 抽纯文本行分页 helper（`line_page` 复用）；Runtime 按行分页 Console 返回 content 字符串，不落临时文件；Console read additive `revision`；越界 offset 空页/`truncated=false`（与 read_skill_resource 一致）；schema 补字段；`reference_payload` 加确定性 `read_hint` | 直接调 `line_page(Path)`（类型不符）；写临时文件；越界报参数错；修改 Console 存储/新分页 API | 复用既有常量与语义；分页只约束进入上下文；`_resolve_draft` 仅 key 会调 create，不承诺 0 HTTP | 易 |
| D-03 工作区共享保留 + 草稿目录保护（v1.5 纠正） | 正式 Python Skill 保留现有 `<tenant>/<user>/<agent>/data` 共享（同 Agent 所有正式 Skill/会话/定时任务共享；跨 Agent 隔离）；草稿 `draft-tests/<draft_id>/data`、`skill-drafts/`、`.draft-activity` 原位隔离；workspace shell/宿主工具拒绝 `skill-drafts`/`draft-tests` 前缀及 canonical symlink 目标；正式 Python Skill 保留共享 data 访问且不暴露草稿目录；JS/offline 维持 temp isolated/断网/无 platform/egress、不挂共享数据（RULE-020）；outputs/deliverables 按执行隔离不变；共享数据文件命名/独立缓存子目录/原子写/按需并发写入开发规范 | 撤销 v1.3/v1.4 的 PRIVATE_ROOT、按 `skill_key` 隔离、双目录配额/TTL 扫描、历史迁移、发布排空与回滚数据切换；草稿目录迁移；修改 TTL/生命周期；JS 挂共享数据 | 同 Agent 共享业务数据是产品核心能力，强制隔离破坏企业信息→威胁情报→事件分析→卡片流程并引入迁移/扫描/发布成本；冲突用开发规范而非路径隔离；草稿/JS/输出保护独立保留 | 中（代码仅草稿隐藏/拒绝，其余文档规范） |
| D-04 同 Agent 共享数据并发 | 同 Agent 多 Skill 共享 `data/`：业务数据允许跨 Skill 读写；Skill 自身缓存/临时状态建议独立子目录；文件完整写用同目录临时文件+`os.replace`；并发读改写按业务需要版本检查/互斥更新；平台不按 Skill 强制限制目录、不加分布式锁；草稿测试 reset 只清本草稿 | 按 skill_key 隔离数据目录；平台全局锁 | 共享是业务能力；原子写只保证文件完整，业务并发冲突由 Skill/规范处理；跨 Agent 共享另评 | 易（规范/文档） |
| D-05 输出登记（提交不确定安全） | 入口短查询查重（命中直接返回，零读/不加锁/不写事务）→ `open_file_no_follow` + `to_thread` `stage_stream`（单次 SHA-256 校验；行复用；**复制完成校验通过后才加锁**）→ **文件先于行**：同一物理连接 `pg_advisory_lock` → `publish_staged` 唯一 key → 短事务查重+`ON CONFLICT` 插入/提交 → finally `pg_advisory_unlock`（禁止同时占两条连接/禁止归还持锁连接）；**提交不确定不得因新事务查不到就删已发布最终文件**：有限次幂等重试同一 artifact_id 插入/按 id 核实，仍未确定保留文件+孤儿告警；确定未提交/冲突 loser 清理自己的 key/staged；**新增最终孤儿清理覆盖 `outbound/` 宽限期无行文件**+清理与提交并发故障注入；`publish_staged` 前取得按 `(tenant_id, storage_key)` 派生的 PostgreSQL session advisory lock（专用连接持有到提交确认/连接结束，不持行事务；finally `pg_advisory_unlock` 或丢弃连接，禁止归还仍持锁连接），最终孤儿清理独立低频率 leader-only 有界节拍：单轮文件数/时间预算、分片+内存游标、批量 Artifact 查询（禁止逐文件查询）、仅批量无行疑似孤儿逐个 `pg_try_advisory_lock` 同 key + 持锁新事务二次核实（锁忙/DB 失败/提交状态不明跳过）、最多一条连接不挤占业务池；`register`/`save(bytes)`/`append_artifact` 统一经 `OutputArtifactWriter` 共享 outbound 发布协议（同单连接锁协议）；预查重多一次既有索引查询 | 事务内写文件；先 commit 后 publish；仅去 `_row` 哈希仍整文件读入；只校验 size；不预查重；提交失败立即按 absent 删最终文件；只清 staged；清理不检查在途登记/DB 状态 | 新事务查询不到可能是原 COMMIT 仍在处理/未可见，删文件会形成“有行无文件”；宽限期不能替代在途协调，advisory lock 让清理看到锁忙即跳过；唯一 artifact_id 让并发 loser 互不覆盖；复用 task_artifacts 模式；所有 outbound writer 走同一协议避免绕过 | 易 |
| D-06 Runtime vs Task 输出根 | **保留现状**：正式 Skill `outputs/{execution_id}`；Workspace shell/Worker Task `deliverables/{execution_id}`（origin=WORKSPACE） | 统一到 `outputs/` | workspace shell 的 `skill-<32hex>` 撞 `SkillOutputTrust` 受管前缀且不调 `mark_skill_execution` 被拒为 `SKILL_OUTPUT_UNTRUSTED`；agentic Task 中 Skill/workspace shell 共用 `execution_id=task.id` 会覆写；两套根是契约区分，不是缺陷 | 易（不改） |
| D-07 密钥（含 self-skill-review） | 移除 `skill_validator._scan_secrets` 拒绝（导入/version/review/submit）、`SECRET_SCAN`/`SECRET_DETECTED` UI/测试/规范项；**同步 `skills/self-skill-review` SS-R012：保留内部地址/内部 URL 检查，移除/放宽业务凭据硬编码报错并改 `references/rules.md`/`SKILL.md`/`tests/skills/self_skill_review` fixtures**；Skill 文件上传/保存/读取/执行原样；平台全局日志/事件/导出仍按既有 redaction 打码；修订 `secret` 两条规则与 line 33 | 保留平台或自评扫描/只改 Spec/关闭全局脱敏 | 平台扫描与 self-skill-review 是两条独立链路，只改平台 Agent 自评仍会报凭据并反复改配置；内部地址检查仍保留；平台 Owner 凭据保护仍按规范/canary | 中（恢复扫描需还原两处测试/UI/规范） |
| D-08 导出脱敏/统计 | `history_budget_tokens` 加 `_DIAGNOSTIC_TOKEN_KEYS`；导出统计区分 `degraded_occurrences`/`degraded_unique_results`（payload additive `degraded_call_ids`）；保留 `partial` 有意命名；**基线 outcome 修正 63/8/5** | 只修 JSON/导出层白名单；把事件数当唯一结果；统一 partial 命名；用旧 61/8/7 基线 | 修全局白名单同时修 JSON/Markdown；事件口径会被重复计数；`export_filename_status` 有意 partial，测试覆盖；第二轮复核确认 63/8/5 | 易 |
| D-09 review | `FailureState` 按 draft 区分最近一次检查结果 `last=(revision, errors, warnings, findings 摘要)` 与历史最佳进展 `best=(revision, errors)`（随既有检查点 payload 持久化，无 DB 迁移）；`ReviewSignal.review_progress` 带 findings/errors/warnings 摘要；errors=0 清理；同一 Run 内同 draft+同 revision+同摘要且 errors>0 的自动重复 review 第二次直接特判 `no_progress`（冻结 trigger/source）；用户新消息/新 Run/明确要求复查重新获得一次检查；findings/warnings/检查摘要变化不判相同；非相同结果仅 revision 更新且 errors 严格低于 best 才重置计数并更新 best，否则更新 last 按既有阈值计数 | 只调 `max_identical_failures=2`；只比 errors 数；只按 revision 重置；跨用户新 Run 沿用旧失败状态；把不同检查摘要判相同 | 现有实现第 6 次才触发且 warnings/findings 变体漏判；rev6/errors3 → rev7/errors3+findings 变化允许继续 → rev7/errors3+相同应停止；用户明确要求再复核不应被同 Run 自动停止逻辑误伤；检查点恢复后仍应停止 | 易 |
| D-10 取消事实与状态区分 | `context_builder` 仅对存在 `CANCEL`/确认执行中断事实的未完成 tool_calls 生成合成 TOOL 消息（结果未知+不自动续跑说明），保留 RULE-003/005/008；状态矩阵：用户明确取消→不自动恢复；进程异常中断→结果未知；后台工具仍在执行→保持等待/续接；结果延迟到达→接收真实结果；用户明确要求继续→正常执行；**明确只是模型提示，不保证外部操作不重复** | 只改 prompt；仅凭缺少 TOOL_CALL 结果判取消；把取消写成失败/成功；宣称平台保证不重复外部写；阻塞异步在途/迟到结果 | 未完成调用当前整轮被丢弃，下一 Run 无事实；异步在途/迟到结果与取消必须区分；外部幂等靠 RULE-003 与 Skill 重试安全性 | 易 |
| D-11 FEAT-02 目标 | 保留 ≤2 分钟为期望目标，先实测鉴权/单条/不可并行串行段/限流/重试后定验收门槛（理想 4/6/8 并发理论下限 ~203/136/102s；8 并发到 120s 仅 ~21s 余量） | 把 2 分钟直接写死为验收门槛/未实测承诺 | Skill 源码未获取、限流/鉴权未测，硬门槛不可达风险高 | 易 |
| D-12 验证口径 | 自动化测结构与不变量（working 优先、分页、review、取消事实、工作区共享/草稿隐藏、登记顺序）；实际重复调用率/Token/完成率用真实 Run A/B 或人工统计；固定轨迹回放只验结构；共享文件版本变化后的重读不计无效重复；共享底层组件修改覆盖全部调用方回归（NFR-REG-01） | 用固定轨迹回放证明调用次数下降；把共享文件修改后的合理重读写死为无效重复；只验 FEAT-07 自身调用方 | 模型行为随机且重复读因果未证实；共享数据是业务能力；输出 writer 服务多调用方 | 易 |
| D-13 性能防退化与有界后台任务 | ① 孤儿清理独立低频率 leader-only 维护节拍（复用 `LeaderElector`/`leader_lease`，单副本），单轮文件数/时间常量预算、确定性 key 前缀分片轮转+leader 内存游标（重启从头仍有界），批量 `storage_key IN (...)` 查询，仅疑似孤儿 try-lock+二次核实，每轮最多一条连接、拿不到/池压力高跳过，不挂高频维护循环/每 Run；② 登记锁在 `stage_stream` 完成校验后获取，同一物理连接完成加锁/短事务/unlock，禁止双连接，预查重命中零读不加锁；③ 保留现有共享数据单树扫描，不新增双目录/每 Skill 扫描；④ NFR-PERF-08 八项同环境矩阵，P95 退化 >5% 初警线（最终门槛按基线波动） | 全量扫描 `outbound/` 挂高频维护循环；逐文件查 DB；多副本重复扫描；清理占业务连接池；复制前加锁/双连接；双目录/每 Skill 用量扫描；未压测宣称无退化 | 低风险/最小改动：复用现有 leader lease、`WorkspaceLayout`、单一不可变发布原语；不新增表/配置/连接池；历史产物全量扫会拖垮 NFS/DB | 易（常量/批大小可调） |
| D-14 既有能力防回归（NFR-REG-01）与分批验收 | 除声明的草稿/JS/输出隔离、凭据/停止策略变化外，既有对话/跨轮上下文/共享数据/定时任务/Worker/异步/附件/交付/导出契约保持；共享底层组件修改覆盖全部调用方回归（B-07～B-16）；第一批执行效率与第二批输出可靠性独立验收；共享文件修改后的重读有效；保留共享数据消除迁移/排空/回滚风险 | 扩大数据访问收缩；只验优化点不验调用方；把共享文件重读写死为无效重复；两批底层变更同时上线难定位 | 输出 writer 服务多调用方，WorkspaceStore/failure/context_builder 也在多链路共享；独立验收便于定位回归 | 易 |

#### 技术栈

| 类别 | 选型 | 版本 | 选型理由 |
|------|------|------|---------|
| 语言 | Python | 3.12+ | 现有 Runtime/Core/Worker/Console |
| 框架 | FastAPI/SQLAlchemy/现有 Sandbox runner | 现有 | 不新增框架/存储 |
| 数据库 | PostgreSQL（复用现有表，无新表/迁移） | 现有 | NFR-DBIO-01 |
| 中间件 | 现有 Redis / NFS RWX PVC / bwrap | 现有 | 不新增基础设施 |

### 3.3 架构设计

```mermaid
graph TB
    subgraph "Agent Runtime / Worker"
        SK["SkillTools (read/execute)"]
        DT["SkillDraftTools"]
        AT["AttachmentToolSet"]
        EX["SandboxedSkillExecutor (temp root + bind data/outputs)"]
        DS["DraftShellRunner"]
        WS["WorkspaceShellRunner (hide private dirs)"]
        OR["OutputArtifactWriter (open_no_follow + stage_stream)"]
        FM["FinalMediaRegistrar"]
        OC["cleanup_orphan_outputs (leader-only bounded batch)"]
    end
    subgraph "Agent Core"
        WL["muad_skill_sdk data-scope/line-page helpers"]
        BX["bwrap argv (workspace binds + tmpfs/empty hides)"]
        CM["fit_history (working before older) / 占位文案"]
        FR["failure._review_progress (findings digest)"]
        CB["context_builder (synthetic cancelled TOOL fact)"]
    end
    subgraph "Console"
        CD["SkillDraftService / Store (skill-drafts 原位)"]
        SV["skill_validator (移除 _scan_secrets)"]
        EXR["execution_export + redaction"]
    end
    subgraph "存储"
        WSV["workspace RWX PVC (agent_root: shared data/ outputs/ deliverables/ skill-drafts/ draft-tests/)"]
        ARTV["artifacts RWX PVC (.staging / outbound)"]
        DB[("PG (无新表)")]
    end
    SK --> EX --> WL
    DT --> DS --> WL
    SK --> WS --> WL
    EX --> BX
    DS --> BX
    WS --> BX
    EX --> OR --> ARTV
    FM --> OR
    OR --> DB
    OC --> ARTV
    OC --> DB
    WL --> WSV
    CD --> WSV
    SV --> CD
    EXR --> DB
```

#### 技术分层

```mermaid
graph LR
    T["Tool handlers (Runtime)"] --> C["Core: fit_history/compactor/context_builder"]
    T --> S["Sandbox executor (Core)"]
    S --> M["bwrap mounts + host resolver"]
    T --> R["OutputArtifactWriter (Runtime)"]
    R --> N["NfsArtifactStore stage/publish"]
    R --> P[("PG artifact row")]
    T --> L["muad_skill_sdk paths/paging"]
```

#### 外部依赖清单

| 外部系统 | 依赖类型 | 协议 | 超时 | 降级策略 |
|---------|---------|------|------|---------|
| Console 内部草稿 API | HTTP 内部 | GET/PUT/POST | 现有 `DEFAULT_TIMEOUT_SEC` | 沿用 `DRAFT_*` 错误；不加重试 |
| 情报源接口 | HTTPS | Skill 子进程请求 | Skill 自设 timeout | Skill 侧探测/重试/统计（FEAT-02） |
| 共享 NFS PVC | 文件 IO | 本地挂载 | 无 | 流式复制/暂存清理；吞吐基线按运维实测 |

### 3.4 模型与不变量

**核心对象与唯一事实源**

| 对象 | 唯一事实源 | 所有权 / 读写方 |
|------|-----------|----------------|
| 数据域路径 | 现有 `WorkspaceLayout`：正式 Python Skill 与 workspace 共享 `<agent_root>/data`（同 Agent 所有正式 Skill/会话/定时任务，跨 Agent 隔离）；草稿 `<agent_root>/draft-tests/<draft_id>/data` 原位隔离；JS/offline 无共享数据域 | Runtime/Worker/Console 统一经既有 WorkspaceLayout 校验，不新增 helper/不改路径；共享规范处理命名/并发 |
| Skill 数据占用/配额/TTL | 现有 `task.workspace` / `workspace_lease` 与 `scan_workspace_usage`（单树现有逻辑） | 不变；同 Agent 共享 `data/` 按现有 workspace 配额/TTL 计入，不新增双目录扫描/每 Skill 扫描/双副本配额；TTL/生命周期本轮不变（长期业务数据另评） |
| 输出产物事实 | `runtime.artifact` 行 + NFS 不可变文件（`storage_key`） | `OutputArtifactWriter` 唯一写入口；`publish_staged` 原子发布 |
| Draft 草稿文件 | Console `control.skill_draft` + `<agent_root>/skill-drafts/<key>`（原位） | Console 唯一；Runtime 仅经内部 API |
| 压缩/取消历史事实 | CanonicalEvent + `context_builder` 重建 + `fit_history` 每次请求纯函数结果 | 不新增持久化；未完成调用合成未知 TOOL 事实 |
| 密钥边界 | 平台 Owner 表 vs Skill 包/数据域文件 | 平台凭据按 `secret`；Skill 业务密钥自管、平台与 self-skill-review 不按凭据报错（SS-R012 保留内部 URL 检查）；全局日志/导出 redaction |

**状态迁移**

| 当前状态 | 触发 | 目标状态 | 守卫条件 |
|---------|------|---------|---------|
| 共享数据目录不存在 | 正式 Skill 首次执行 | 按现有 WorkspaceStore 创建 `<agent_root>/data` | 租约持有、路径校验通过；共享目录不按 skill_key 切分 |
| 草稿测试数据存在 | `reset_data=true` | 清空本 `draft-tests/<draft_id>/data` 后重建（原位） | 持有 Console 占用/草稿锁与 workspace 租约；不动其他域/正式数据 |
| 未完成工具调用（CANCEL/确认中断后） | 下一 Run 历史重建 | 合成未知 TOOL 事实 + 不自动续跑说明；仅在 CANCEL/确认中断事实存在时生成 | 按 CANCEL/确认中断事实；后台异步在途/迟到结果/用户要求继续不合成取消；保持 RULE-003/005/008 |
| Review 结果 | 同 Run 内同 revision+同 findings/errors/warnings 摘要第二次且 errors>0 | `no_progress`（SKILL_REVIEW_NO_PROGRESS） | errors=0 清理；仅新 revision 且 errors 严格低于历史最佳才重置计数；用户新消息/新 Run/明确复查重新获得一次；最近结果与历史最佳分别持久化于既有检查点（恢复不丢）；摘要变化不判相同 |
| 输出暂存/发布 | 登记成功/重复/冲突/确定未提交失败/取消/提交不确定 | 发布前取得 advisory lock；发布唯一 key + 落行；确定失败/冲突清理自己的 key/staged；提交不确定保持锁下有限次幂等重试/按 id 核实，仍未确定保留文件+孤儿告警，绝不误删最终文件 | 文件先于行；advisory lock 持有到提交确认/连接结束（finally `pg_advisory_unlock` 或丢弃连接）；幂等重试；不碰赢家；最终孤儿清理宽限期 + 同 key try-lock 避让 + DB/提交状态不明跳过 |

**不变量**

| 不变量ID | 约束 | 违反时的行为 / 处理 | 验证方式 |
|---------|------|-------------------|---------|
| INV-01 | 正式 Python Skill 保留现有 `<agent_root>/data` 共享（同 Agent 所有正式 Skill/会话/定时任务；跨 Agent 隔离）；不创建 PRIVATE_ROOT/不按 skill_key 切数据目录；workspace shell/宿主工具不暴露/拒绝 `skill-drafts`/`draft-tests` 及 canonical symlink 目标；正式 Skill 不暴露草稿目录；**JS/offline 不挂共享数据/共享工作区（RULE-020）** | 拒绝构建 spec/路径校验失败（`ATTACHMENT_PATH_INVALID`/`WorkspaceUnavailable`/`SANDBOX_*\`）；真实 bwrap fail closed | 单测+bwrap 真实测试；S-05/S-13/E-06/B-02 |
| INV-02 | `fit_history` 保护 prefix/pinned/head/最新完整轮后先填 `working` 再填 `older`；仅预算不足才 degraded/drop 且可见记录；**重复读因果未证实**，对照指标验证 | 回归测试失败；降级仍走既有审计/metric；固定轨迹只验结构 | `test_context_compactor.py` 合成用例；真实 A/B 指标；S-02/E-03 |
| INV-03 | 输出登记 checksum/size 与 `OutputFile` 一致且流式校验通过才发布；文件先于行；确定未提交/冲突 loser 只清理自己的 key/staged；**提交结果不确定不得删除已发布最终文件**（保持锁下有限次幂等重试/按 id 核实，仍未确定保留+孤儿告警）；outbound 发布前取得 advisory lock，清理端持同 key 锁/锁忙跳过/DB 不明跳过 | 不一致抛既有错误码，不发布/不落行；不确定时保留文件不造成有行无文件；最终孤儿由宽限期清理 | `test_artifact_output_registration.py` 故障注入（提交在飞/落行前崩溃/并发 loser/取消）；E-01/E-02/S-11 |
| INV-04 | 不可变发布一致使用 `stage_stream→publish_staged`/`publish_if_absent` 的 `os.link`；同 storage_key 二次写失败 | `FileExistsError` 视为冲突/复用，绝不覆盖 | 单测 + `test_artifact_store_immutable.py` |
| INV-05 | 同 Agent 多 Skill 共享 `data/` 可用（业务数据跨 Skill 直读）；草稿 `draft-tests/<draft_id>/data` 原位隔离；共享写入按开发规范（独立缓存子目录/原子写/按需并发检查）；配额/TTL 保持现有单树逻辑；共享文件版本变化后的重读有效 | 路径越界/草稿前缀拒绝；不迁移数据；并发冲突按业务约定处理 | 共享数据回归/草稿隐藏/B-09/B-14 |
| INV-06 | 不新增表/迁移/配置项；数据域解析零 DB 查询/行；输出登记事务不含文件复制（新增一次既有索引预查重查询 + 常数次 advisory lock/unlock 已记录）；孤儿清理复用现有维护循环无新表（仅超宽限期候选 try-lock） | 代码审查门禁 + 查询计数测试 | NFR-DBIO-01 |
| INV-07 | Platform Owner 凭据禁止面不变；Skill 自带业务密钥不被平台文件环节拦截/改写；全局日志/导出继续脱敏；移除平台 `_scan_secrets` 拒绝；**self-skill-review SS-R012 保留内部 URL 检查、业务凭据不报 error** | 既有 canary 通过；原 Skill 包 validator SECRET/SS-R012 凭据用例改为允许；定时任务 Draft 凭据拒绝用例保持；新用例验证文件原样读写执行与内部 URL 仍报错 | FEAT-05/06 测试；S-08 |
| INV-08 | 未完成工具调用仅在确认 CANCEL/执行中断后重建为“结果未知”合成 TOOL 事实，不写成成功/失败，不自动恢复全量（**只是模型提示，不保证外部操作不重复**）；后台异步在途/迟到结果/用户要求继续不误判取消 | 违反时 `snapshot#RULE-003/005/008` 回归失败 | `test_context_builder` 新用例；S-12/E-05/B-13 |
| INV-09 | 最终孤儿清理不得删除在途登记/提交中的文件：独立低频 leader-only 维护，单轮文件数/时间预算、分片+内存游标、批量 `storage_key IN (...)` 查询（禁止逐文件查询）；仅批量无行的疑似孤儿逐个 `pg_try_advisory_lock` 同 `(tenant_id, storage_key)` + 持锁新事务二次核实；DB 失败/提交状态不明跳过；最多一条连接；`register`/`save(bytes)`/`append_artifact` 全部走同一 outbound 发布协议 | 锁忙/DB 失败不删除只告警；单轮严格有界；真正无行孤儿超宽限期清理；误删/越界扫描即测试失败 | 故障注入：清理与 COMMIT 在飞并发、发布后落行前崩溃、DB 查询失败、三类 writer；大规模历史产物有界/批量查询断言；E-02/B-06/S-11 |
| INV-10 | 性能与资源不变量：登记锁仅 `stage_stream` 完成校验后获取，加锁/短事务/unlock 同一物理连接且不得同时占两条连接；预查重命中零读不加锁；孤儿清理 leader-only 单轮有界批量查询且单连接；保留现有共享数据单树扫描（不新增双目录/每 Skill 扫描） | 违反即性能/连接断言失败；清理/扫描超预算或逐文件查询阻断合并；连接池耗尽/锁泄漏测试失败 | NFR-PERF-08/09/10；查询/连接计数、PG advisory locks 归零、B-06 |
| INV-11 | 既有能力防回归（NFR-REG-01）：除声明的草稿/JS/输出隔离、凭据/停止策略变化外，既有对话/共享数据/定时任务/Worker/异步/交付/导出契约保持；共享底层组件修改覆盖全部调用方；共享文件修改后重读有效 | 共享调用方回归失败阻断合并；第一批与第二批独立验收 | B-07～B-16；现有自动化套件 |

### 3.5 数据设计

**新增表**：无。不新增表、列、索引、迁移；复用 `task.workspace` / `workspace_lease` / `runtime.artifact` / `control.skill_draft`。

**目录布局（文件存储，非 DB，v1.5 保留现有共享结构）**

```text
<WORKSPACE_ROOT>/<tenant>/<user>/<agent>/          # agent_root（现有 workspace_dir，挂到 /workspace）
├── data/                                          # 同 Agent 所有正式 Python Skill/会话/定时任务共享（保持现状）
│   ├── companies/ incidents/ intelligence/ cache/ ...  # 业务数据共享；Skill 自身缓存建议独立子目录
├── outputs/{execution_id}[/attempt-N]/            # 正式 Skill SKILL_OUTPUT_DIR（按执行隔离，不变）
├── deliverables/...                               # Workspace shell / Worker Task origin=WORKSPACE 输出（按执行隔离，不变）
├── skill-drafts/<key>/                            # Console 草稿存储（原位，隔离；workspace/skill/宿主隐藏+拒绝）
├── draft-tests/<draft_id>/data/                   # 草稿测试 SKILL_DATA_DIR（原位，按 draft_id 隔离；隐藏+拒绝）
├── .draft-activity                                # 草稿活动标记（原位，Console 写/Worker 读；不迁移）
└── <用户可见文件...>                               # 原 /workspace 内容保持不变
```

> **JS/offline 正式入口**：不挂载 agent_root/共享工作区数据；继续使用 `SandboxedSkillExecutor` 的 temp isolated workspace（断网、无 platform/egress），仅发布本次登记产物（`harness-skill#RULE-020`）。不创建 `PRIVATE_ROOT`/`.muad`，不按 `skill_key` 切正式数据目录。

**数据演进**

| 项 | 方案 |
|----|------|
| 旧数据兼容 | 保留现有 `<agent_root>/data` 原位共享与草稿路径，不做任何数据路径迁移/兼容层；同 Agent 既有多 Skill 业务流程（companies/incidents/intelligence/cache 等）继续可用 |
| 迁移 / 回填 | **无数据迁移**：不移动/不删除/不清空 `<agent_root>/data`；草稿/测试数据/`outputs`/`deliverables` 原位不变；TTL/数据生命周期本轮不变（长期业务数据持久化、跨 Agent 共享、草稿读取正式数据、共享密钥边界列 Q-09～Q-11 单独评估） |
| 回滚路径 | 无 schema/数据路径变更，回退镜像即可；共享数据始终未被修改/迁移；草稿/JS/输出隔离与共享数据互不影响；无需因数据目录变更排空旧执行实例 |

**容量预估/清理**：继续使用现有 `WorkspaceStore` 单树 `scan_workspace_usage` / TTL 清理/配额（`agent_root` 含共享 `data/`、草稿、outputs 等），保持既有复杂度与 `file_limit` 早停；不新增双目录扫描/每 Skill 扫描/迁移；大批共享文件场景纳入 B-06 回归；长期业务数据与 TTL 清理的区分作为独立产品评估（P-53/Q-10）。

### 3.6 接口设计

#### 形态 C：函数 / 库接口

| 函数签名 | 入参 | 返回 | 错误处理 |
|---------|------|------|---------|
| `fit_history(plan, *, budget_tokens)`（行为调整） | 现有 plan/budget | 同签名；保护 prefix/pinned/head/latest complete round 后**先 `working` newest-first，再 `older` newest-first**；仍不足才 degraded/drop；降级 outcome 字段保持 | 仍抛 `ValueError` 预算非法；压缩失败外层退原历史（RULE-001） |
| `line_page_text(text, *, offset_line, limit_lines, byte_limit)`（`muad_skill_sdk.skill_resources` 新增纯文本 helper，`line_page` 复用之） | 文本字符串+偏移+行数+字节上限 | `(content, next_offset_line, truncated, total_lines)`；越界 offset 返回空页 `truncated=false` | `ValueError` 仅参数类型/范围非法（offset<0、limit<1）；非 UTF-8 由读文件路径抛 `ResourceNotTextError` |
| `SkillDraftTools.read` 新参数 | `offset_line: int ≥0`（缺省 0）、`limit_lines: int 1..MAX_RESOURCE_PAGE_LINES`（缺省 RESOURCE_PAGE_LINES）；schema `additionalProperties:false` 补两字段 | 文本文件（`encoding=="utf-8"`）：`content` 分页 + `next_offset_line`/`truncated`/`total_lines`/`revision`/`path`/`encoding`/`size`；目录/二进制：原结构+`revision` | 非法类型/范围沿用 `COMMON_VALIDATION_ERROR`；越界 offset 空页（与 read_skill_resource 一致）；`revision` 由 Console read 响应 additive 提供 |
| `SkillDraftService.read`（Console 内部） | 既有参数 | 增加 `revision`（`draft.revision`）；无 DB 字段变化 | 既有 `DRAFT_*` 不变 |
| `reference_payload(reference)` | 现有 reference | `{"artifact":{artifact_id,size,checksum,preview},"read_hint":"需要原文/完整内容时调用 read_attachment(artifact_id, offset, limit)；每页最多 20000 字符，可用 cursor/offset 分段续读"}` | 确定性字符串；写/重建共用；无异常变化 |
| `failure._review_progress` / `FailureState.reviews`（契约扩展） | `ReviewSignal.review_progress` 由 `(draft, revision, errors)` 扩展为含 findings/errors/warnings 摘要；`FailureState` 按 draft 保存最近结果 last 与历史最佳 best（既有检查点 payload 字段扩展，无 DB 迁移） | errors=0 清理；同 revision+同摘要第二次直接 NO_PROGRESS（不入 `_count_failure` 阈值）；非相同结果仅 revision 更新且 errors 严格低于 best 时重置计数并更新 best，否则更新 last；已有检查点缺摘要时安全初始化不误停 | 既有错误码/失败证据格式不变；检查点 to_payload/from_payload 往返与恢复测试 |
| 共享数据路径（既有 `WorkspaceLayout`，无新增 helper） | `(tenant,user,agent)` | 正式 Python Skill 与 workspace 共享 `<agent_root>/data`；草稿 `draft-tests/<draft_id>/data` 原位；JS/offline 无共享数据域 | 不新增 `muad_skill_sdk` 私有根 helper；路径校验沿用 `WorkspaceLayout`；共享规范文档化 |
| `scan_workspace_usage` / `WorkspaceStore.finish/refresh_usage`（保持现状） | 现有 `directory`/`file_limit`；不新增 `extra_roots` | 现有单树用量扫描与一次 `to_thread`/`record_usage` 保持 | 不新增双目录/每 Skill 扫描；共享数据按现有单树计入；失败沿用 `WorkspaceUnavailable`/旧 usage 保留语义 |
| `SkillExecutionRequest`（保持现状） | 现有字段；不新增 `skill_key`/私有域挂载 | Python Skill 保持现有共享 `/workspace`（含共享 `data/`），草稿目录经 bwrap 隐藏；JS/offline 保持 temp isolated workspace/断网/无 platform/egress、不挂共享数据 | 现有校验/错误码不变；不再需要 Worker 两路径传 `skill_key`；JS 隔离失败拒绝执行（RULE-020） |
| `ContextBuilder` 取消事实合成（`_paired_tool_results/_tool_exchange` 扩展） | 未完成 assistant tool_calls + 后续确认 `CANCEL`/中断事实；后台异步仍在执行/迟到结果/用户要求继续不进入取消合成 | 合成 `ModelMessage(role=TOOL, tool_call_id, content="[工具调用未完成：结果未知（用户已取消/执行中断）；不要自动恢复全量执行]")`；保持 assistant tool_calls 与 TOOL 成对 | 不改变已完成调用配对；`RULE-003/005/008` 未知语义保持；仅模型提示，不保证外部操作不重复 |
| `SkillOutputArtifactRegistrar.register` / `OutputArtifactWriter.save_registered_file` | `OutputFile(path,size,checksum)` + relative_path/media_type/kind/metadata | artifact_id | 流程：预查重短查询（**命中直接返回：零文件读取、不加锁、不写事务**）→ 未命中：`to_thread` `open_file_no_follow` + `stage_stream` 校验（size/checksum）→ **校验通过后才获取锁**：同一次 check-out 的同一物理连接取得 `pg_advisory_lock(lock_key(tenant_id, storage_key))` → `to_thread` `publish_staged` 唯一 key（文件先于行）→ 同一物理连接短事务查重+`ON CONFLICT` 插入/提交 → finally 同连接 `pg_advisory_unlock` 或丢弃连接（不持行事务跨复制；**禁止同时占用两条连接/禁止归还仍持锁连接**）→ **提交结果不确定（COMMIT 在飞/连接异常/new tx 查不到）→ 保持锁下有限次幂等重试同一 artifact_id 插入/按 id 核实，仍未确定保留文件+孤儿告警，禁止据此删除最终文件**；确定未提交/冲突 loser 清理自己的 key+staged；确定提交保留文件；错误码沿用；新增最终孤儿清理 `cleanup_orphan_outputs`（无新表） |
| `FinalMediaRegistrar.apply` | 不变 | `resolve_workspace_file` 移入 `asyncio.to_thread`；`deliver_artifact(path)` 已是 to_thread 不重复改 | 既有错误/提示文案不变 |
| `OutputArtifactWriter.save(bytes)` / `append_artifact`（收口） | 文件写入/哈希移出事件循环；统一走 `OutputArtifactWriter` 共享 outbound 发布协议（与 register 相同：准备/写入暂存→校验完成后取得锁→同一物理连接加锁+短事务+解锁→文件先于行；预查重命中原样返回） | 覆盖原同步写路径；与 register 共用单连接协议；清理任务扫描 `outbound/` 时同样受锁/批量查询保护 | 不新增表/配置/原语；保持不可变/去重/失败清理语义；禁止同时占两条连接；故障注入覆盖 |
| `SkillDraftService.review/submit` 与 `skill_validator` | 移除 `_scan_secrets` 调用、`SECRET_SCAN` 检查、`SECRET_DETECTED` 错误映射 | 含业务密钥的包/草稿正常 review/submit；平台 Owner 凭据 canary 不变 | 其余校验（路径/扩展/manifest/嵌套压缩/大小）保持 |
| `skills/self-skill-review/scripts/check.py` SS-R012 | 拆分检查：保留 `INTERNAL_URL_RE` 内部地址检查（仍报 error）；移除/放宽 `CREDENTIAL_RE` 业务凭据硬编码报错 | 自评 `--format json` 对含 `config/ti_source.json` 业务密钥的草稿不再报 SS-R012 凭据错；内部 URL 仍报错；同步 `references/rules.md`、`SKILL.md`、`tests/skills/self_skill_review` fixtures | 保留其余规则与报告格式；平台凭据保护走平台 canary |
| 最终孤儿清理维护（`cleanup_orphan_outputs`，独立低频率 leader-only 维护节拍） | 复用现有 `LeaderElector`/`leader_lease` 互斥保证单副本；流式 `os.scandir` 按确定性 key 前缀分片轮转 + leader 内存游标，单轮最多 `ORPHAN_SCAN_MAX_FILES` 条目且受 `ORPHAN_SCAN_TIME_BUDGET_SEC` 时间预算，达限立即让出，不缓存全目录清单；每批收集 `ORPHAN_DB_BATCH_SIZE` 个候选 storage_key 用一次 `WHERE storage_key IN (...)` 批量查询 Artifact 行（禁止逐文件查询）；仅对批量查询无行的疑似孤儿逐个 `pg_try_advisory_lock(lock_key(tenant_id, storage_key))`（专用单连接，锁忙=登记/提交/重试在途跳过）→ 持锁后全新事务二次核实行仍不存在 → 删除 → finally `pg_advisory_unlock`（异常丢弃连接）；DB 查询失败或提交状态无法确认跳过本轮/候选；每轮最多占一条连接，拿不到连接/池压力高跳过或退避；只扫 `outbound/` 不扫 `.staging`/`skills/**` | 仅清理无行真实孤儿；单轮工作量严格有界；锁忙/DB 失败跳过并告警/metric；覆盖 `register`/`save(bytes)`/`append_artifact` 全部 outbound 写入方 | 命名常量非新配置；无新表；与现有 `cleanup_staged`（`runtime/main.py:395`）分离节拍、不挂高频维护循环；更新 `harness-skill#RULE-002` 清理范围 |

#### 形态 A：HTTP API（无新增/变更对外 API）

- `GET /internal/skills/drafts/{id}/files`（Console 内部）响应增加 `revision` 字段（additive；内部调用方同步使用）。
- 其余 HTTP API（Run/交付/导出/Task artifact）契约不变；导出包 `report.json` 新增压缩统计字段（additive `degraded_call_ids` 在事件 payload）为 additive。

#### 契约兼容与演进

| 契约 | 变化 | 旧调用方 / 旧版本如何兼容 | 迁移 / 回滚路径 |
|------|------|------------------------|----------------|
| `skill_draft read` 工具返回 | 新增分页与 `revision` 字段（分页字段按请求出现；目录/二进制仅加 revision） | JSON 读取不依赖固定键；既有键保留 | 回退代码即可 |
| `reference_payload` | 新增同级 `read_hint` | 写/重建共用函数同步发布；旧快照重建按原 JSON 文本反序列化不解析字段 | 恢复四键；同步 Spec |
| Console 草稿存储路径 | **不变**（`skill-drafts/` 原位） | 无迁移/无兼容层 | 无 |
| 草稿测试数据/`.draft-activity` | **不变**（`draft-tests/`、agent 根原位） | 无迁移；Worker `.draft-activity` 逻辑不变 | 无 |
| 正式 Skill 数据域 | **不变**（继续 `<agent_root>/data` 共享；无 PRIVATE_ROOT/无按 skill_key 切分/无迁移） | 同 Agent 所有正式 Skill/会话/定时任务共享；跨 Agent 隔离；既有业务流无需改 | 无迁移；回退镜像即可 |
| `SkillExecutionRequest` | **保持现有契约**（不再新增 `skill_key`/私有域挂载/双 root 切换） | 无调用方改动；仅草稿目录隐藏/拒绝与 JS 隔离保持 | 回退代码即可；无数据迁移 |
| 密钥扫描 | 删除平台 `_scan_secrets`/`SECRET_SCAN`/`SECRET_DETECTED` 拒绝 + self-skill-review SS-R012 业务凭据报错（保留内部 URL） | 原被拒包/自评凭据错变为通过；UI/测试/前端/skill 自评测试同步改 | 回退代码+规范（需同步恢复两处测试） |
| outputs/deliverables | **不变** | 保留 Skill `outputs/` 与 workspace shell/Worker Task `deliverables/` | 无 |

### 3.7 质量实现方案

#### 失败与副作用

| 步骤 | 失败/中断后已发生什么 | 可观察结果 | 能否重试（幂等） | 证据是否保留 | 补偿 / 恢复 |
|------|----------------------|-----------|----------------|-------------|------------|
| `fit_history` 重排（纯函数） | 无副作用 | 无异常 | 是 | 无 | 无 |
| 草稿读/分页 | 只读 GET 草稿 API | 既有 `DRAFT_*`/`COMMON_VALIDATION_ERROR`；越界空页 | 是（只读） | 无写入 | 无 |
| review 同 Run 内同 revision 第二次触发 | `FailureState` 检查点由 Run 持久化（既有；v1.5 字段扩展保存最近结果与历史最佳） | `SKILL_REVIEW_NO_PROGRESS`/NO_PROGRESS；同一 Run 自动重复且摘要相同第二次立即停止 | 既有检查点语义（恢复后仍有效） | 既有 failure evidence | errors=0 清理；仅新 revision 且 errors 严格低于历史最佳才重置计数；用户新消息/新 Run/明确要求复查重新获得一次；findings/warnings 摘要变化不判相同；检查点恢复测试 |
| 合成取消事实（context rebuild） | 纯读事件重建，无写入；仅当确认 CANCEL/执行中断事实存在时生成；后台异步在途/迟到结果/用户要求继续不合成取消 | 下一 Run 模型仅在取消/中断场景收到 TOOL 未知说明；异步在途/迟到保持等待/真实结果 | 是 | canonical 既有 CANCEL/TOOL/CALL 事件 | 无 |
| 共享数据目录创建 | 按既有 WorkspaceStore 创建 `<agent_root>/data`；失败可能留空目录 | `WorkspaceUnavailable`/`ValueError` | 是（幂等） | 无业务数据 | 重试/租约释放；共享目录不按 skill_key 切分 |
| 草稿测试数据 reset | 清空原位 `draft-tests/<draft_id>/data` 重建；中途失败可能删一半 | `DRAFT_*`/`WORKSPACE_UNAVAILABLE` | 重试幂等（清空重建） | 测试数据非审计证据 | 重试 `reset_data=true`；不动正式数据/其他草稿 |
| workspace/skill 隐藏草稿目录 | bwrap 启动/挂载失败：`SANDBOX_UNAVAILABLE`/`SANDBOX_START_FAILED` | fail closed，不执行命令 | 是（start_failed 可重试） | 既有 | 重试；真实 bwrap 测试验证 `--tmpfs`/空挂载隐藏 `skill-drafts`/`draft-tests`；共享 data 仍可见 |
| 草稿路径/宿主解析拒绝 | 只读校验抛错，不创建目录 | `ATTACHMENT_PATH_INVALID`/`WorkspaceUnavailable` | 是 | 既有日志 | 拒绝 `skill-drafts`/`draft-tests` 及 canonical symlink 目标；共享 data 正常访问 |
| 工作区用量统计（保留共享单树） | 扫描中目录不可读/根异常：`WorkspaceUnavailable`；`finish` 保留既有告警并仍释放租约；文件数超 `file_limit` 提前 truncated 返回 | 统计失败保留旧 usage（既有语义）；租约正常释放；不阻塞执行 | 是（下一次扫描） | 既有 warning（不记内容） | 保持现有单树 `scan_workspace_usage`；不新增双目录/每 Skill 扫描；共享 data 按现有单树计入 |
| 输出预查重 | 只读查询；命中返回既有 id | 无副作用 | 是 | 无 | 无 |
| 输出流式暂存 | `.staging/.tmp-*` 可能残留（复制中断/超限/校验失败） | 既有 `OutputArtifactError`（`ARTIFACT_WRITE_FAILED`/超限码），不发布/不落行 | 是（重新登记） | warning 日志（不记正文） | 本次立即 `discard_staged`；崩溃由既有 `cleanup_staged`（`main.py:395`）宽限期清理 |
| 输出发布（`publish_staged` 唯一 storage_key） | 发布成功但后续崩溃/失败可能留下无行最终文件（孤儿）；目标 key 冲突时复用/冲突语义；发布前已持 advisory lock（stage 完成校验后获取，同连接） | 未落行则不可见；同 key 二次写抛 `FileExistsError`；清理端无法借锁删除在途文件 | 是（幂等键；重试 new artifact id 或查重） | 既有不可变文件 | 本次失败路径清理自己的 key（仅确定未提交/冲突 loser）；崩溃孤儿由 `cleanup_orphan_outputs` 宽限期 + 同 key lock 扫描清理；无新表；测试故障注入 |
| 输出短事务插入/提交 | 提交确认丢失/取消：文件已发布、行可能已提交或未提交；**原 COMMIT 可能在处理中而新事务暂时查不到**；advisory lock 与短事务/解锁同一物理连接，仍持有直到确认/连接结束 | **不得据此删除已发布最终文件**：保持锁下有限次幂等重试同一 artifact_id 插入/按 id 核实；row 存在/重试成功 → 保留文件；仍无法确定 → 保留文件+孤儿告警（不产生有行无文件）；确定未提交（非歧义路径）才清理自己的 key+staged；需放弃时关闭专用连接让服务端明确提交或回滚后释放锁 | 是（重复登记查重复用；冲突清理自己的） | `output_artifact_commit_unverified` 告警/指标 | 幂等重试/保守保留；释放锁后清理器仍以新事务查询行：已提交有行则保留，真正无行且超宽限期才清理；故障注入测试：COMMIT 在飞后成功、发布后落行前崩溃、清理与提交并发 |
| 最终孤儿清理与登记/提交并发 | 清理扫描发现无行且超宽限期的候选文件，但登记发布/短事务/重试仍在途；或 DB 查询/提交状态无法确认；大规模历史目录扫描超预算 | 清理为独立低频 leader-only；单轮文件数/时间预算+分片游标，达限让出；每批一次批量 `IN` 查询（禁止逐文件），仅批量无行疑似孤儿 `pg_try_advisory_lock` 同 key 失败/DB 失败/状态不明跳过并告警；不会删除在途文件；每轮最多一条连接；释放锁后若行已提交则行存在保留 | 是（下一节拍从游标继续） | warning 日志/metric（记 storage_key，不记正文；记录预算/批量大小/跳过原因） | 持锁后全新事务二次核实无 Artifact 行才删除；真实孤儿超宽限期清理；测试注入清理与未提交 COMMIT 并发、DB 失败跳过、百万级历史产物单轮有界/批量查询 |
| 输出重复/冲突（并发 loser） | loser 已发布自己的唯一 key，事务 `ON CONFLICT` 返回 None 并回读赢家 | 返回赢家 artifact id；清理 loser 自己的 key+staged（不碰赢家） | 是 | 无额外行 | 不碰赢家文件/行 |
| 密钥扫描移除后的导入/review/self-skill-review | 无平台扫描拒绝；其余校验（路径/大小/manifest/嵌套压缩）仍在；自评 SS-R012 保留内部 URL 检查、业务凭据不报 error | 旧 Skill 包 validator SECRET / SS-R012 凭据用例变为通过；定时任务 Draft `SECRET_DETECTED` 仍拒绝；内部 URL 仍报错；其他非法包错误不变 | 是 | 既有审计/自评输出 | 无 |
| `save(bytes)`/`append_artifact` off-loop + 统一协议 | 文件写入/哈希/发布移入 `to_thread`；统一经 `OutputArtifactWriter` 共享 outbound 发布协议（stage 校验后加锁 + 同一物理连接加锁/短事务/解锁 + 文件先于行 + row）；失败不落行并清理自己的 key/staged | 既有 `ARTIFACT_WRITE_FAILED`；清理扫描覆盖三类 writer | 是 | 既有 | 既有清理逻辑 + 新协议；不得绕过锁直接写 `outbound/` |

#### 并发与一致性

| 边界（await / 事务 / 锁） | 期间什么可能变化 | 防护方式（版本校验 / 所有权 / 防重 / 旧 owner 失效） |
|--------------------------|----------------|---------------------------------------------------|
| `fit_history` 每次请求重算 | canonical 事件追加、预算固定 | 纯函数按本次消息顺序重算；保护前缀/pinned/head/latest round；working 优先；无共享状态 |
| 取消事实重建 | CANCEL/中断/异步结果事件追加 | 仅读取截止 seq 的事实；只有确认 CANCEL/执行中断的未完成调用标注未知/取消；后台异步仍在执行/迟到结果/用户继续不合成取消；不写新事件 |
| review 进度 | draft revision/findings/warnings 被外部改；Run 检查点恢复；用户新消息/新 Run | 以 draft 为键保存最近结果 last=(revision, errors, warnings, findings 摘要) 与历史最佳 best=(revision, errors)；同 Run 内同 revision+同摘要+errors>0 第二次直接 no_progress；用户新消息/新 Run/明确复查重新获得一次；非相同结果仅 revision 更新且 errors 严格低于 best 才重置计数并更新 best，否则更新 last 按既有阈值计数；状态随既有检查点持久化，恢复后继续生效 |
| 输出登记同路径同 checksum 并发 | 两个工具/入口同时登记、发布、提交 | 预查重命中直接返回；未命中才 stage 校验后各自在同一物理连接取得独立 advisory lock（**每登记最多一条连接，禁止双连接**）；唯一表达式索引 `ON CONFLICT` 回读赢家；loser 只清理自己的 key+staged，不碰赢家；清理端同 key try-lock 发现锁忙跳过；高并发不得耗尽连接池/泄漏锁 |
| outbound 多写入方并发 | `register`/`save(bytes)`/`append_artifact` 同时写/清理 `outbound/` | 全部经 `OutputArtifactWriter` 共享发布协议（stage 校验后同单连接 advisory lock + 文件先于行 + row + unlock），不允许绕过；清理统一扫描所有 outbound 文件 |
| 输出登记查重/暂存/发布之间 | 源文件被 Skill/用户改写（TOCTOU）；输出被删 | `open_file_no_follow` 从受信根打开；`stage_stream` 按 `OutputFile.size/checksum` 边读边校验，不一致失败不发布；`OutputFile` 形状校验沿用 `collect_outputs`/`resolve_workspace_file` |
| 草稿读与写入/应用变更 | 读取期间 revision 变化 | Console read 返回 revision；分页响应携带该次 revision；下一页重新读取自然看到新内容（不做跨请求快照） |
| 同 Agent 多 Skill 共享 data 并发写入 | 多个正式 Skill/会话/定时任务写同名文件或并发读改写 | 同 Agent 共享业务数据；Skill 自身缓存/临时状态独立子目录；文件完整写用同目录临时文件+`os.replace`；并发读改写按业务需要版本检查/互斥；平台不按 Skill 限制目录/不加锁（D-04）；共享文件版本变化后的重读有效 |
| 共享数据目录与 workspace TTL 清理 | Worker maintenance 删除过期 agent 目录时新执行启动/长期业务数据可能被清 | 既有 `WorkspaceStore.acquire` 租约 + `_active_lease` 防删；TTL/数据生命周期本轮不变；长期业务数据持久化与 TTL 区分单列 Q-10；草稿 `.draft-activity` 保活不变 |
| 共享数据用量统计与执行收尾 | 执行收尾扫描共享 `agent_root`；大量共享文件/草稿/输出 | 保持现有单树 `scan_workspace_usage` 与一次 `to_thread`/`record_usage`；共享 data 按现有单树计入；不新增双目录/每 Skill 扫描/额外预算改动；性能回归 B-06 |
| 输出提交不确定与新事务查询 | 原 COMMIT 未提交但稍后成功 vs 新事务暂时查不到；清理任务并发扫描 | 不删除最终文件；同一物理连接保持 advisory lock 下幂等重试插入同 artifact_id/按 id 核实；保留文件+告警；需放弃时关闭该连接让服务端明确提交/回滚后释放锁；孤儿清理先批量查询后仅疑似孤儿 `pg_try_advisory_lock` 同 key（锁忙跳过）并在持锁后新事务二次核实无行才删，finally `pg_advisory_unlock`；DB 失败/状态不明跳过 |
| 最终孤儿清理 vs 在途登记/提交 | 文件已发布但 DB 事务尚未提交且宽限期已过；或清理与 COMMIT 交错；历史产物百万级 | 登记 stage 校验后在同一物理连接持 session advisory lock 直到提交确认/连接结束（finally unlock/丢弃连接）；清理独立低频 leader-only（现有 LeaderElector/leader_lease 互斥，单副本），单轮文件数/时间预算+分片游标，每批一次 `IN` 批量查询（禁止逐文件），仅疑似孤儿 `pg_try_advisory_lock` 锁忙/DB 失败/状态不明跳过；持锁后全新事务二次核实无行才删；每轮最多一条连接，池压力高跳过/退避；覆盖 `register`/`save(bytes)`/`append_artifact` |
| 新旧版本混部/回滚 | 共享数据路径/草稿/outputs 均未迁移；回退镜像 | 无数据路径变更，无需因数据目录排空旧实例；回退镜像即可，共享 data 保持原位可读；草稿/JS/输出隔离与共享数据边界保持；长期 TTL 风险单列 Q-10 |
| JS/offline 执行与数据域 | Python 改造可能误传共享数据给 JS | JS 分支保持 temp isolated workspace、断网、无 platform/egress，不挂共享工作区/技能数据；单测断言（RULE-020） |
| Console 草稿存储与 Runtime 草稿测试 | 测试占用/删除并发 | 既有 Console 占用 token + revision CAS + draft test occupancy 不变（路径未迁移） |
| `cleanup_staged` 与正在复制的 staged 文件；`cleanup_orphan_outputs` 与登记 | 清理可能删 mtime 过期 staging；最终孤儿清理可能撞在途发布/提交 | `.staging` 沿用既有宽限期只删非活跃；最终孤儿清理按 `outbound/` 宽限期 + advisory lock 协调（锁忙/DB 不明跳过）+ 持锁新事务查行；所有 outbound writer 走同一发布协议 |
| 宿主解析器拒绝 vs bwrap 隐藏 | 符号链接/点路径绕过草稿保护 | 解析 canonical target 后按相对 root 首段拒绝 `skill-drafts`/`draft-tests`；workspace shell cwd 同校验；bwrap 隐藏草稿目录；共享 `data/` 允许访问；不涉及 PRIVATE_ROOT |

#### 性能设计

| 指标ID | 热点路径 | 目标值 | 实现方案（含被放弃的较慢方案） |
|--------|---------|-------|------------------------------|
| NFR-PERF-05 | 长会话 `fit_history` | 当前 Run 工作集优先保留；工作集保留率/重复读改善以真实 A/B 或样本验证，固定轨迹只验结构（不承诺 185+ 零降级） | 先 `working` newest-first 再 `older` newest-first；零新表/配置/runner 接缝；对比现状先 `older` 占满预算导致 working 降级；放弃 RunReadLedger（需共享受缝+可见性不可靠） |
| NFR-PERF-02/03/04/10 | `SkillOutputArtifactRegistrar.register` 16MiB/小文件输出 | 峰值内存 O(1MiB chunk)、≤2×SHA-256、复制 off-loop 无行事务、文件先于行；**stage 校验后才加锁，锁+短事务+unlock 同一物理连接，禁止双连接**；预查重命中直接返回零读不加锁；复制期间占用专用连接一个（与并发登记数同阶），不阻塞事件循环/其他查询；100 小文件批量/高并发 P50/P95 对比旧版，P95 退化 >5% 初警 | `open_file_no_follow`+`stage_stream`（1 读+1 hash+1 写 temp）→ `publish_staged` 硬链接；行复用 checksum/size；预查重命中零读；对比现状 3×hash+整文件 bytes+事件循环同步写+事务内写文件；放弃仅去 `_row` 哈希仍整文件读入、或只校验 size（破坏 TOCTOU） |
| NFR-PERF-06 | 工作区共享数据/用量统计 | 无额外 DB IO；保持现有单树 `scan_workspace_usage` 复杂度与 `file_limit` 早停；不新增双目录/每 Skill 扫描；40 Skill 共享数据大量文件真实 RWX PVC 扫描耗时可对照现有基线 | 复用现有 `WorkspaceLayout`/`WorkspaceStore`/`scan_workspace_usage`；不新增 helper/extra_roots；收尾一次 `to_thread` 一次 `record_usage`；性能回归 B-06 |
| NFR-PERF-07 | 冷 85 指标（Skill 需求） | ≤2 分钟保留为期望目标（理想 4/6/8 并发下限 ~203/136/102s，8 并发到 120s 仅 ~21s 给不可并行部分；先实测鉴权/单条/串行段/限流/重试后定验收门槛） | Skill 脚本受控并发 4–8+重试，不缓存情报结果；对比串行 813s；先探测限流 |
| NFR-PERF-08 | 全链路性能防退化矩阵 | 同环境对比八项：短 Run 端到端、长会话压缩、100 小文件登记 P50/P95、16MiB 内存/事件循环、高并发连接池/锁泄漏、同 Agent 40 Skill 共享数据大量文件收尾扫描、大规模清理单轮有界+批量查询、重复登记零读；**P95 退化 >5% 初步预警线**（基准脚本常量，最终门槛按基线波动确认）；未实测前不宣称无退化 | 每项留档基线/复测；B-06 人工/压测 + 自动化性能用例；查询/连接/锁计数断言 |
| NFR-PERF-09 | 大规模 outbound 孤儿清理 | 独立低频率 leader-only，单轮 `ORPHAN_SCAN_MAX_FILES` + `ORPHAN_SCAN_TIME_BUDGET_SEC` 预算，分片轮转+leader 内存游标，每批 `ORPHAN_DB_BATCH_SIZE` 一次 `IN` 批量查询（禁止逐文件），仅疑似孤儿 try-lock+二次核实，最多一条连接、池忙/DB 失败跳过/退避 | 复用 `LeaderElector`/`leader_lease`（单副本）；流式 `os.scandir` 不缓存全目录；批查询次数/连接数/预算断言；百万级 fixture 单轮有界测试；B-06 |
| NFR-PERF-10 | 小文件 advisory lock 开销与单连接 | 对比现状估算：预查重命中零额外；未命中仅在 stage 校验后加锁，同一物理连接完成 lock+短事务+unlock（1 次连接 check-out、无第二连接），不覆盖复制阶段；100 小文件批量/高并发输出登记对比现有 P50/P95/连接池/锁泄漏 | 同环境基准脚本；mock DB 延迟计数往返；连接池 occupancy/advisory locks 归零断言；P95 5% 初警；B-06/S-11/E-02 |

#### 可靠性设计

| 风险ID | 失效模式 | 影响 | 应对措施 | 验证场景 |
|--------|---------|------|---------|---------|
| RISK-01 | `fit_history` 优先级改动破坏既有压缩/摘要/降级语义或仍未减少重读 | 任务内容丢失/重复读仍在 | 保留保护集合与可见降级；合成用例+真实形状序列回放；不承诺 185+ 轮零降级 | S-02/E-03、`test_context_compactor` |
| RISK-02 | 草稿目录隐藏/宿主拒绝失效（symlink/点路径/bwrap tmpfs 行为）；共享 data 误被拒绝/隔离或迁移；TTL 误删长期业务数据；共享密钥可见范围扩大 | 草稿泄露/共享业务流断裂/长期数据丢失 | 仅拒绝 `skill-drafts`/`draft-tests` 前缀及 canonical 解析目标；bwrap 隐藏草稿目录（真实验证）；保留共享 `<agent_root>/data` 不迁移/不隔离；TTL/生命周期本轮不变并单列 Q-10；共享密钥规范说明；B-07～B-16 回归 | S-05/S-06/S-13/E-06/B-02/B-09/B-15 |
| RISK-03 | 草稿隐藏/宿主拒绝遗漏或误伤共享 data；Worker/Runtime 路径不一致 | 草稿泄露或既有共享业务流/输出失败 | 明确只拒绝草稿前缀及解析目标，共享 data 可访问；契约/单测覆盖 formal Skill/workspace shell/host；Worker/Runtime 共用 WorkspaceLayout；B-09 回归 | S-05/S-06/S-09/E-06/B-09 |
| RISK-04 | 同 Agent 多 Skill 共享 data 并发覆盖/定时任务与手动执行交错覆盖；共享业务密钥被其他 Skill 读取 | 业务数据损坏/越权可见 | 开发规范：独立缓存子目录/同目录临时文件+`os.replace`/按需版本检查或互斥；平台不加分布式锁；共享密钥范围说明；B-09/B-10/B-14 | S-06/B-09/B-10/B-14 |
| RISK-05 | 输出登记提交不确定误删最终文件/最终孤儿未清理或清理误删在途登记/顺序清理语义回归 | 产物丢失/有行无文件/磁盘泄漏 | 不确定不删最终文件+保持锁下幂等重试/按 id 核实+保留告警；新增最终孤儿清理（`outbound/` 宽限期无行文件）且清理前 `pg_try_advisory_lock` 同 key 避让在途登记、DB 失败/提交状态不明跳过；`register`/`save(bytes)`/`append_artifact` 统一 outbound 发布协议；确定未提交/loser 只清理自己的；迁移现有登记测试+新增故障注入（COMMIT 在飞后成功、落行前崩溃、清理与提交并发、DB 失败跳过、并发 loser、取消） | E-01/E-02/S-11 |
| RISK-06 | 共享 RWX PVC 吞吐/IOPS 饱和 | 大输出登记慢/超时 | 流式消除应用内放大；上线前实测 16MiB×并发基线；容量方案另评估 | 人工压测（验证环境假设） |
| RISK-07 | 规范/Spec 修订遗漏（规则号、两条 secret 规则、line33、导入失败清单、RULE-020、RULE-002 清理范围、self-skill-review 自评规则测试/前端契约） | 门禁阻塞/旧误判 | 同一 TASK 更新 `harness-skill`、`harness-secret`、skills/self-skill-review、对应测试/UI/前端契约；不保留旧口径 | Spec Compliance Matrix/回归 |
| RISK-08 | 模型指令遵循无法 100% 保证；Skill 源码未获取 | 验收争议/FEAT-02/03 延后 | 人工场景+固定提示词回归；Skill 需求分离并标 deferred；FEAT-02 目标待实测 | S-10/S-12 人工 |
| RISK-09 | 平台扫描移除/SS-R012 放宽后平台凭据误贴 Skill 包不再机检；共享数据中业务密钥可见；长期业务数据 TTL 未改革 | 平台凭据泄漏/业务密钥范围/长期数据误清 | 平台凭据规范/共享目录禁令/canary 保留；self-skill-review 内部 URL 仍报错；业务密钥不拦截但明确共享范围/独立子目录建议；TTL/生命周期本轮不变，跨 Agent/长期持久化/草稿读正式数据单列 Q-09～Q-11 | S-08/E-07/B-07～B-16 |
| RISK-10 | 合成取消事实被误当“外部操作不会重复”的保证；固定轨迹回放被当实际调用次数下降 | 用户/测试误解 | 设计/PRD/NFR-REL-01 统一：平台不因历史恢复自动重调度、未知副作用按 RULE-003/008 保持未知、外部写入幂等归对应 Skill；固定轨迹只验结构，实际调用率用真实 A/B 或样本 | S-12/E-05/S-02 |
| RISK-11 | 孤儿清理全量扫 `outbound/` 拖垮 NFS/DB；小文件登记锁往返/双连接退化；共享数据目录大量文件既有单树扫描耗时增长；未压测前仅估算 | 正常 Run/小文件 P95 退化、清理挤占连接池 | 清理独立低频 leader-only 有界节拍（单轮文件数/时间预算、分片游标、批量查询、仅疑似孤儿 try-lock+二次核实、最多一连接、池忙跳过、不挂高频循环）；登记 stage 后加锁/同单连接/预查重命中零读；保持现有单树用量扫描，不新增双目录/每 Skill 扫描；NFR-PERF-08 八项基线与 P95 5% 初警 | B-06/S-06/S-11/E-02 |
| RISK-12 | 既有能力回归：共享底层组件（OutputArtifactWriter 服务图片/附件/ZIP/导出/追加/IM；WorkspaceStore 共享数据/配额/TTL；failure review；context_builder 异步取消）影响未声明场景；长会话 working 优先挤掉早期业务约束；共享文件修改后重读被误算无效；异步在途/迟到结果误判取消 | 既有业务/交付异常、误判取消或数据访问收缩 | NFR-REG-01 与 B-07～B-16 回归；覆盖全部调用方下载/IM/重复登记/历史版本；取消状态区分异步在途/迟到结果/用户继续；working 优先回归跨轮限制/附件；共享文件版本变化后的重读有效；第一/第二批独立验收 | B-06/B-07～B-16/S-12/E-05 |

#### 安全性设计

| 指标ID | 验收标准 | 实现方案 |
|--------|---------|---------|
| NFR-SEC-01 | 平台 Owner 凭据禁止面不变；Skill 业务密钥文件上传/保存/读取/执行不限制；全局日志/导出仍脱敏；self-skill-review 业务凭据不报错、内部地址仍检查 | 移除平台 `_scan_secrets`/`SECRET_SCAN`/`SECRET_DETECTED` 拒绝；同步 self-skill-review SS-R012（拆凭据/内部 URL，保留后者）；不改凭据解析与 `muad_logging.redaction`；修订 `secret` 两条规则；测试验证 Skill 文件原样、平台 canary 与内部 URL 仍报错 |
| NFR-SEC-02 | 正式 Python Skill 保留共享 `<agent_root>/data` 访问但不暴露 `skill-drafts`/`draft-tests`/`.draft-activity`；workspace/宿主工具看不到/拒绝草稿前缀与 canonical symlink 目标；JS/offline 不挂共享数据（RULE-020） | 共享解析器拒绝草稿前缀+canonical target；`SandboxSpec`/bwrap 隐藏草稿目录（保留共享 data）；JS 分支 temp isolated；不创建 PRIVATE_ROOT/不按 skill_key 切分 |

#### 可观测性设计

| 场景 | 实现方案 |
|------|---------|
| 导出脱敏/统计 | `history_budget_tokens` 加入 `_DIAGNOSTIC_TOKEN_KEYS`；`execution_export_view` 汇总丢组/marker-only/degraded occurrences/unique/summary（从既有 timeline 派生，不新增 DB 写）；`degraded_call_ids` additive payload；`partial` 有意命名保持+测试；基线 outcome 63/8/5 |
| 输出登记/孤儿 | 复用现有 `ARTIFACT_BYTES_METRIC`/日志；warning 记录 staged 清理/校验失败/提交不确定/孤儿清理及清理跳过（锁忙/DB 失败/提交状态不明/预算耗尽/池压力高跳过；记录每轮扫描数、批量查询数、耗时、删除数，不记正文）；不新增表/事件 |
| 数据域/共享 | 复用现有 workspace quota/usage 指标（单树，不新增双目录）；拒绝日志带前缀类型（不含敏感内容）；记录共享数据扫描耗时/文件数/是否 truncated、草稿拒绝次数；不新增 DB 写入 |
| 压缩效果 | 进程/导出统计按事件+唯一结果双口径；不新增 DB 写入；可选 debug 日志 |

### 3.8 Skill 侧改造边界（FEAT-02/03，`incident-auto-response` Skill 需求承接）

> 本地无该 Skill 独立源码（仅历史 Run 导出内容），按 Q-03 从 Console 草稿/导出包获取源码后作为独立需求/TASK 实施；本设计只给平台侧契约/不变量与取消事实实现，不改 Skill 业务筛选/遏制/推送规则。

| 项 | 设计落点 | 约束 / 验证 |
|----|---------|-------------|
| 85 指标受控并发（FEAT-02） | Skill 源码 `scripts/intel_query.py`：保留 token 获取/复用、重试、12004/失败统计；独立指标有界线程池并发（默认 4–8，可配置，先探测限流）；不缓存情报结果；JSON 契约不变；**≤2 分钟仅为期望目标**（理想 4/6/8 并发下限 ~203/136/102s，8 并发到 120s 仅 ~21s 给不可并行部分），需先实测鉴权/单条/串行段/限流/重试后定验收门槛 | S-10/B-04（Skill 需求 deferred）；不新增平台事件/表 |
| ETA 与配置 | `scripts/run.py`/`intel_query.py`：按未缓存指标数×单条实测耗时输出 ETA 依据；配置从 `config/ti_source.json`（包/草稿/`SKILL_DATA_DIR`）读取，缺失/错误显式报错 | S-08/S-10/E-07；FEAT-05 文件环节不限制 |
| 指令遵循（FEAT-03） | `SKILL.md`：用户问“为什么/先别执行/只解释”不调用 `execute`/全量；`/stop` 后不自动恢复；长任务先报 ETA 依据；批量编辑给阶段结果 | S-10/S-12/E-05 人工+固定提示词回归 |
| 共享数据文件规范（平台/Skill 开发指引） | 更新 `self-skill-creator`/`self-skill-review` 指引与 docs：业务数据允许共享 `<agent_root>/data`；Skill 自身缓存/临时状态建议独立子目录；同目录临时文件+`os.replace` 原子写；并发读改写按需版本检查/互斥；共享业务密钥可见范围说明 | B-09/B-14/B-15；不按 Skill 限制数据访问 |
| 取消事实（平台侧，本需求实现） | `context_builder` 对未完成 tool_calls（按 `CANCEL` 事件区分用户取消/执行中断）合成未知 TOOL 消息 +“用户已停止，未再次明确要求不得自动恢复全量执行”；保持 `RULE-003/008`；覆盖 `_paired_tool_results/_tool_exchange` 当前丢弃缺口；**明确只是模型提示，不保证外部操作不重复** | S-12/E-05；单测 `test_context_builder` 新用例 |
| 自评凭据规则（平台内置 Skill） | `skills/self-skill-review/scripts/check.py` SS-R012：保留内部地址/内部 URL 检查，移除/放宽业务凭据硬编码报错；同步 `references/rules.md`、`SKILL.md`、`tests/skills/self_skill_review` fixtures | S-08/E-07；与平台移除 `_scan_secrets` 同步；平台 Owner 凭据 canary 不变 |

**对齐方案（本设计不包含，仅在 Skill 需求实施）**：`incident-auto-response` 单 Skill 内嵌事件→情报→计划脚本；清理无用 probe/草稿需用户确认（P-26）；Skill 场景 S-10/B-04 在源码获取前标 deferred。

---

## 4. 部署与运维

### 4.1 部署架构

| 环境 | 配置 | 实例数 | 用途 |
|------|------|--------|------|
| dev | 现有 docker-compose/bwrap 测试镜像；`WORKSPACE_ROOT` 临时目录 | 1 | 开发/单测；dev-unsafe 仅开发显式模式 |
| prod | 现有四个部署单元；无新组件/新 PVC/新表；孤儿清理为 Runtime 内现有 leader `LeaderElector` 机制下的独立低频率 leader-only 维护节拍（单副本，复用现有 leader lease，不挂 worker 高频维护/每 Run 路径） | 现有副本数 | **无数据路径迁移/无 PRIVATE_ROOT，无需因数据目录排空旧执行实例**；按正常滚动发布；草稿隐藏/宿主拒绝/JS 隔离/输出登记与性能基线验证；长期数据生命周期不变；B-06 性能基线留档 |

**发布顺序（生产，无数据目录迁移/无数据域排空要求）**：
1. 滚动部署 Console（`revision` additive、移除平台扫描/密钥拒绝、更新前端契约）；按正常发布检查草稿读写/审批路径不变。
2. 滚动部署 Agent Core/Runtime/Worker 新版本：共享 `<agent_root>/data` 保持原位；workspace/正式 Skill 隐藏/拒绝草稿目录、JS/offline 保持隔离；`SkillExecutionRequest`/Worker 路径契约不变，无需因数据目录排空旧实例。
3. 冒烟：多 Skill 共享数据回归（A 写 `companies.json`，B/C 读取）、跨 Agent 仍隔离、草稿目录不可见/宿主解析拒绝、JS 无共享数据挂载（RULE-020）、业务密钥上传/review/submit 与 self-skill-review SS-R012、共享 OutputArtifactWriter 调用方回归（附件/图片/ZIP/导出/IM）、输出登记提交不确定/孤儿清理有界/性能基线。
4. 全量发布后按正常业务监控观察；建议第一批执行效率与第二批工作区/输出可靠性按独立批次验收与回滚，避免共享底层变更叠加难定位回归；无 `PRIVATE_ROOT`、无历史迁移、无数据回滚切换。

### 4.2 发布与回滚

| 阶段 | 范围 | 持续 | 进入条件 | 回滚条件 |
|------|------|------|---------|---------|
| 灰度 | 单租户/测试 workspace | 验证通过 | 单测/验收、共享数据/草稿隐藏/JS 隔离与输出登记回归通过 | 共享数据回归/草稿保护/输出登记/密钥上传任一失败即回滚镜像（无数据迁移） |
| 全量 | 全部 | — | 灰度通过 + PVC 吞吐基线记录 | 回退镜像 |

**回滚步骤**：本需求无 schema/数据路径/数据迁移变更，直接回退四个部署单元镜像即可；共享 `<agent_root>/data`、草稿/测试数据/`outputs`/`deliverables` 始终原位不动；无需数据域排空或回滚数据切换；草稿/JS/输出隔离与共享数据边界保持；长期数据 TTL/生命周期未改动（后续独立评估 Q-10）；回滚后验证多 Skill 共享数据可读、草稿可读、输出交付正常。

### 4.3 监控告警

| 指标 | 阈值 | 级别 | 处理 SLA |
|------|------|------|---------|
| 输出登记失败/校验冲突（既有日志/指标口径） | 突增 | P2 | 下一个工作日 |
| staged 清理残留超过宽限期 | 由 `cleanup_staged`（既有）观察 | P2 | 下一个工作日 |
| 最终孤儿文件清理（`outbound/` 无行）/提交不确定告警 | 新增 `cleanup_orphan_outputs` 日志/指标（既有告警口径，不新增表）；含单轮扫描预算命中/跳过/批量查询/耗时，异常持续或扫描长期落后告警 | P2 | 下一个工作日 |
| 共享数据用量/草稿保护回归 | 复用现有 workspace usage 日志/指标（单树，不新增双目录）；记录共享数据扫描耗时/是否截断、草稿拒绝次数；耗时异常增长告警（阈值按 B-06 基线） | P2 | 下一个工作日 |
| 小文件登记/连接池/锁 | 记录 advisory lock 等待/持有、连接占用；P95 退化 >5% 预警（B-06） | P2 | 下一个工作日 |
| NFS 吞吐/IOPS 基线 | 上线前实测记录，不设固定阈值（无实测不编造） | 运维评估 | 发布前 |

### 4.4 数据迁移

| 阶段 | 操作 | 验证方法 |
|------|------|---------|
| 1 | **无数据迁移**：保留现有共享 `<agent_root>/data`、草稿 `skill-drafts/`/`draft-tests/`/`.draft-activity`、`outputs/`/`deliverables/` 原位；不创建 `PRIVATE_ROOT`/`.muad`、不按 skill_key 切分、不删除/清空 | 目录检查：路径/内容与发布前一致；无 `.muad` |
| 2 | **共享数据兼容回归**：同 Agent 多 Skill 读写共享 `data/`（A 写 companies.json，B/C 读取）；跨 Agent 隔离；草稿目录隐藏/宿主拒绝；JS 不挂共享数据 | S-05/S-06/B-02/B-05/B-07～B-16 |
| 3 | **生命周期不变确认**：TTL/配额/清理保持现有单树逻辑；长期业务数据与 TTL 的区分、跨 Agent 共享、草稿读正式数据、共享密钥边界记录 Q-09～Q-11 | 现有工作区 TTL/配额测试；B-06 大量共享文件扫描基线 |
| 4 | 上线前记录 16MiB×并发共享 PVC 吞吐基线；执行 NFR-PERF-08 八项性能基线；第一/第二批独立验收 | 运维压测报告/发布 checklist；B-06 |

**回滚**：无数据迁移/无路径切换，回退镜像即可；共享数据和草稿保持原位；不需要排空旧执行实例或人工回拷。

---

## 5. 风险与依赖

### 5.1 项目依赖

| 依赖模块/团队 | 依赖内容 | 状态 | 风险等级 |
|-------------|---------|------|---------|
| Console 草稿 API/Store | `SkillDraftService.read` additive `revision`；**不迁移路径**；移除 `_scan_secrets`/SECRET code 与测试/前端契约 | 待实现 | 高 |
| 内置 `skills/self-skill-review` | SS-R012 保留内部 URL、移除/放宽业务凭据硬编码报错；`references/rules.md`/`SKILL.md`/`tests/skills/self_skill_review` 同步 | 待实现 | 中 |
| Agent Core Workspace/Sandbox | 保留现有共享 `<tenant>/<user>/<agent>/data` 与 `WorkspaceLayout`；草稿目录隐藏/宿主拒绝（`skill-drafts`/`draft-tests`）；正式 Python Skill 保留共享 data 且不暴露草稿；JS RULE-020；无 `SkillExecutionRequest.skill_key`/无 PRIVATE_ROOT/无迁移 | 待实现 | 中 |
| Agent Core 上下文 | `fit_history` working 优先、占位文案、`false/review` findings 摘要、`context_builder` 取消事实、分页 helper/reference_payload | 待实现 | 高 |
| Agent Runtime/Worker | 共享数据路径保持现有契约（不再传 skill_key）；JS offline 隔离不挂共享数据；输出登记流式/单连接锁/提交不确定安全/有界孤儿清理；FinalMedia/save off-loop；导出统计 | 待实现 | 中 |
| Console 导出 | `history_budget_tokens` 白名单、双口径统计、partial 保留 | 待实现 | 低 |
| `incident-auto-response` 源码 | 从 Console 草稿/导出包获取后实施 Skill 并发/ETA/提示词（Skill 需求） | 未获取 | 中 |
| 运维/基础设施 | 生产两块 RWX PVC 吞吐实测、NFR-PERF-08 性能基线留档、孤儿清理节拍；无数据迁移/无排空/无 PRIVATE_ROOT | 待安排 | 中 |

### 5.2 风险识别

| 风险ID | 类型 | 描述 | 概率 | 影响 | 应对措施 | 验证场景 |
|--------|------|------|------|------|---------|---------|
| RISK-01 | 功能 | `fit_history` 顺序修复仍不够/回归旧语义 | 中 | 高 | 保留保护集合+可见降级；合成/序列回放测试；不承诺 185+ 零降级 | S-02/E-03 |
| RISK-02 | 安全/数据共享 | 草稿目录 `skill-drafts`/`draft-tests` 隐藏或宿主拒绝失效/symlink 绕过；保留共享数据被误改隔离/迁移；TTL 误删长期业务数据；共享业务密钥可见范围扩大 | 中 | 高 | 保留现有 `<agent_root>/data` 共享，不按 skill_key 隔离/不迁移；bwrap 隐藏草稿目录（真实验证）+宿主共享解析器拒绝 canonical target；JS 不挂共享数据（RULE-020）；TTL/生命周期本轮不变并单列 Q-10；共享业务密钥边界文档化；B-07～B-16 回归 | S-05/S-06/S-13/E-06/B-02/B-09/B-15 |
| RISK-03 | 草稿保护/共享数据 | 草稿目录隐藏或宿主拒绝遗漏（漏文件/点路径/symlink）；或误把共享 data 当成草稿目录拒绝 | 草稿泄露或既有共享业务流被破坏 | 明确仅拒绝 `skill-drafts`/`draft-tests` 前缀及解析目标，`data/` 共享可访问；契约/单测覆盖 formal Skill/workspace shell/host；真实 bwrap 验证；B-09 回归 | S-05/S-06/E-06/B-09 |
| RISK-04 | 一致性/共享数据 | 同 Agent 多 Skill 共享 data 并发写冲突/覆盖、定时任务与手动执行交错覆盖；业务密钥放共享目录被其他 Skill 读取 | 业务数据损坏/越权可见 | 开发规范：业务数据共享、Skill 自身缓存/临时状态独立子目录、同目录临时文件+`os.replace`、并发读改写按需版本检查/互斥；平台不加分布式锁；共享密钥范围说明；B-09/B-10/B-14 | S-06/B-09/B-10/B-14 |
| RISK-05 | 可靠性 | 输出登记提交不确定误删最终文件（有行无文件）/最终孤儿未清理/清理误删在途登记/清理改变语义 | 中 | 高 | 提交不确定不删最终文件+保持锁下幂等重试/按 id 核实+保留告警；新增 `cleanup_orphan_outputs` 宽限期清理 `outbound/` 无行文件，清理前 `pg_try_advisory_lock` 同 key 避让在途登记、DB 失败/提交状态不明跳过；`register`/`save(bytes)`/`append_artifact` 统一 outbound 发布协议；确定未提交/loser 只清理自己的；迁移现有登记测试+故障注入（COMMIT 在飞后成功、落行前崩溃、清理与提交并发、DB 失败跳过、并发 loser、取消） | E-01/E-02/S-11 |
| RISK-06 | 性能 | 共享 PVC 吞吐真瓶颈 | 中 | 中 | 上线前实测；流式消除应用内放大；部署方案另评估 | 压测基线 |
| RISK-07 | 合规/规范 | 规范/规则号/两条 secret 规则/line33/RULE-020/RULE-002 清理范围/导入失败清单/测试/UI/self-skill-review 同步遗漏 | 中 | 中 | 同一 TASK 全量更新；不保留旧口径 | 矩阵/回归/Code review |
| RISK-08 | 行为 | 模型指令遵循无法 100%；Skill 源码未获取；FEAT-02 目标未实测 | 高 | 中 | 人工场景+固定提示词；Skill 需求拆分 deferred；2 分钟仅期望目标待实测 | S-10/S-12 人工 |
| RISK-09 | 安全取舍/生命周期 | 移除平台扫描/放宽 SS-R012 凭据检查后平台 Owner 凭据误贴 Skill 包不再机检拦截；共享数据目录中业务密钥对其他 Skill 可见；长期业务数据与 TTL 生命周期未改革 | 平台凭据泄漏风险/业务密钥可见范围/长期数据误清 | 规范仍禁平台 Owner 凭据入 Skill 包/共享目录/日志/导出，平台凭据 canary 保留；self-skill-review 内部 URL 仍报错；业务密钥允许但明确共享范围与独立子目录建议；TTL/生命周期本轮不变，长期持久化/跨 Agent/草稿读正式数据单列 Q-09～Q-11 | S-08/E-07/B-07～B-16 |
| RISK-10 | 行为/验收 | 把合成取消提示当外部操作幂等保证；用固定轨迹回放当实际调用次数下降 | 中 | 中 | 设计/PRD/NFR-REL-01 统一边界；未知副作用按 RULE-003/008；实际重复率用真实 A/B/样本验证 | S-12/E-05/S-02 |
| RISK-11 | 性能/容量 | 孤儿清理全量扫 `outbound/` 导致 NFS/DB 压力或拖慢业务；小文件登记 advisory lock/双连接导致 P95 退化；共享数据目录大量文件既有单树扫描耗时增长；未压测前仅估算 | 中 | 高 | 清理独立低频 leader-only 有界节拍（文件数/时间预算、分片游标、批量查询、仅疑似孤儿锁+核实、最多一连接、池忙跳过、不挂高频循环）；登记 stage 后加锁/同单连接/预查重命中零读；保持现有单树用量扫描、不新增双目录/每 Skill 扫描；NFR-PERF-08 八项同环境基线与 P95 5% 初警（B-06） | B-06/S-06/S-11/E-02 |
| RISK-12 | 既有能力回归 | 共享底层组件（`OutputArtifactWriter` 服务图片/附件/ZIP/导出/追加/IM；`WorkspaceStore` 共享数据/配额/TTL；`failure` review；`context_builder` 异步取消）修改影响未声明场景；长会话 working 优先挤掉早期业务约束；共享文件修改后重读被误算无效；共享文件修改后重读/取消状态 | 中 | 高 | NFR-REG-01 与 B-07～B-16 回归；覆盖全部调用方下载/IM/重复登记/历史版本；取消状态区分异步在途/迟到结果/用户继续；working 优先回归跨轮限制/附件；共享文件版本变化后的重读有效；第一/第二批次独立验收 | B-06/B-07～B-16/S-12/E-05 |

### 5.3 未决问题

| 问题 | 是否阻塞实现 | Owner | 确认方式 |
|------|------------|-------|---------|
| Q-01 同 Agent 多 Skill 共享 `data/`、以文件规范/原子写/按需并发约束而不加分布式锁（D-04）是否接受？ | 否（v0.11 已确认保留共享、按 D-04 默认） | 产品/架构 | 设计评审确认；真实并发冲突再另立需求 |
| Q-02 ~~旧 `<agent_root>/data` 人工迁移~~ **已关闭（v1.5 撤销）**：保留现有共享 `<agent_root>/data` 原位不迁移、不删除；长期业务数据与 TTL 生命周期单列 Q-10 | 否 | 运维/用户 | 发布 checklist 确认无迁移/无 PRIVATE_ROOT |
| Q-03 `incident-auto-response` 草稿源码如何导出交付（Console 导出包/草稿复制）？ | 是（仅阻塞 FEAT-02/03 Skill 实施） | 用户/产品 | 提供导出包或确认从 Console 拉取；平台需求可先做 |
| Q-04 16MiB×并发共享 PVC 吞吐基线由谁在何环境实测？ | 否（不阻塞代码，阻塞容量承诺） | 运维 | 上线前压测记录 |
| Q-05 是否需要在“新 Run 生效”设置页文案与 Agent 详情展示 effective budget（P-22 UI 小改）一并做？ | 否 | 产品 | 可另开前端小任务 |
| Q-06 Skill 密钥扫描移除与“全局日志/导出仍脱敏”取舍是否确认？ | 否（按 D-07 默认） | 产品/安全 | 设计评审确认；平台 Owner 凭据 canary 保留 |
| Q-07 同步修订 `skills/self-skill-review` SS-R012（保留内部 URL 检查、移除/放宽业务凭据报错）是否确认？ | 否（D-07 已按评审建议采用；待最终确认） | 产品/安全 | 设计评审确认；同步 references/rules.md/SKILL.md/测试 fixtures |
| Q-08 ~~PRIVATE_ROOT/发布迁移排空~~ **已关闭（v1.5 撤回）**：不创建 PRIVATE_ROOT、不迁移数据、不因数据目录排空旧实例；保留现有共享数据与草稿/JS/输出隔离 | 否 | 产品/运维 | 发布 checklist 检查无 `.muad`/共享数据原位可读 |
| Q-09 跨 Agent 数据共享（当前保持 `tenant+user+agent`，同用户不同 Agent 隔离；用户级 `tenant+user` 共享需重设目录/配额/迁移/回滚）？ | 否（本轮保持现状，后续单独评估） | 产品/架构 | 独立需求评估；本轮不改造 |
| Q-10 长期业务数据与 TTL 生命周期：现有 `workspace_maintenance` 可能清理过期 Agent 工作区（含 `data/`），是否区分长期业务数据与缓存？ | 否（本轮不改变现有 TTL/清理策略） | 产品/运维 | 后续独立评估；记录风险 P-53 |
| Q-11 草稿测试读取正式业务数据的显式授权/测试快照；共享 `data/` 中业务密钥对同 Agent Skill 可见的边界与独立子目录建议？ | 否（本轮保持草稿隔离与业务密钥不设限，规范说明共享范围） | 产品/安全 | 后续单独评估；共享密钥边界已写入 Q15/P-58 |

---

## 6. 需求追溯矩阵

| 用户故事 | 功能ID | 接口ID | 场景ID | 测试层级 | 执行方式 | 负责 TASK | 状态 |
|---------|--------|--------|--------|---------|---------|----------|------|
| US-03 | FEAT-01 | `fit_history`/compactor、`skill_draft read`、`reference_payload`、failure | S-02、S-03、S-04、E-03、E-04、B-01 | unit/integration | automated + manual | 待 plan | 待实现 |
| US-02 | FEAT-03 | `context_builder` 取消事实/回执、提示词 | S-12、E-05 | integration + manual | automated + manual | 待 plan/Skill 需求 | 待实现 |
| US-04 | FEAT-04 | 现有 WorkspaceLayout 共享 `<agent_root>/data` 保持、草稿目录隐藏/宿主拒绝、JS offline 隔离、共享数据文件管理规范、无 PRIVATE_ROOT/迁移 | S-05、S-06、S-09、S-13、E-06、B-02、B-05、B-09、B-10、B-11、B-14、B-15、B-16 | integration + acceptance | automated + manual | 待 plan | 待实现 |
| US-05 | FEAT-05 | `skill_validator`/`skill_draft_service`/`self-skill-review`/测试/脚本 | S-08、E-07 | integration/contract | automated + manual | 待 plan | 待实现 |
| US-06 | FEAT-06 | 导出报告字段/统计双口径、性能防退化矩阵、NFR-REG-01 既有能力回归 | S-07、S-11、B-03、B-06、B-07～B-16 | contract/integration + manual | automated + manual | 待 plan | 待实现 |
| US-06 | FEAT-07 | `OutputArtifactWriter` 流式/顺序/清理、有界孤儿清理、全部调用方回归（图片/附件/ZIP/导出/追加/IM/历史版本） | S-01、S-09、S-11、E-01、E-02、B-06、B-12、B-15、B-16 | unit/integration + manual | automated + manual | 待 plan | 待实现 |
| US-01 | FEAT-02 | Skill 脚本（外部草稿） | S-10、B-04 | manual | manual（Skill 需求） | 待 Skill 需求 | 待实现（deferred） |
| US-01/02 | FEAT-03 | Skill `SKILL.md` | S-10、S-12 | manual | manual（Skill 需求） | 待 Skill 需求 | 待实现（deferred） |

**不变量/失败分支落点补充**：INV-01→S-05/E-06；INV-02→S-02/E-03；INV-03/04→S-01/S-11/E-01/E-02；INV-05→S-05/E-06；INV-06→NFR-DBIO-01 单测/代码审查；INV-07→S-08/E-07；INV-08→S-12/E-05；失败副作用 §3.7 各步骤→E-01/E-02/E-03/E-04/E-05/E-07/B-02。

---

## Spec Compliance Matrix

| Spec/Rule | 设计影响 | 设计落点 | 验收场景 | 状态/N/A 理由 |
|-----------|---------|---------|---------|----------------|
| `artifact/harness-skill#RULE-skill-001` | Artifact Store RWX PVC、不可变（临时文件+`os.link`，同 key 二次写失败）、`.staging` 清理；FEAT-07 复用 `stage_stream/publish_staged` 同一不可变语义；新增最终孤儿清理不改不可变语义 | §3.2 D-05、§3.7 失败矩阵 | E-01/E-02/S-11 | applied（原矩阵误引 RULE-001 已更正） |
| `artifact/harness-skill#RULE-002` | 非 Skill 产物前缀与孤儿清理范围（现文只扫 `skills/**`） | FEAT-07 新增 `cleanup_orphan_outputs` 扫描 `outbound/` 宽限期无行最终文件；更新清理范围规范；不新增表 | §3.6 接口、§3.7 失败表 | E-01/E-02/S-11 | **需修订（Spec Delta）** |
| `artifact/harness-skill#RULE-020` | 正式 JavaScript 入口断网隔离、不得获得平台会话/出口通道/共享工作区数据 | FEAT-04 保持 `SandboxedSkillExecutor` 非 `.py` 分支 temp isolated workspace/断网/无 platform/egress，不挂 PRIVATE_ROOT/agent_root/数据域；仅 `_publish_offline` 复制产物；单测断言 | §3.5 目录布局、D-03、INV-01 | S-13 | applied |
| `artifact/harness-skill#RULE-001` | 技能目录截断规则与 FEAT-07 输出登记无关（更正引用） | — | — | confirmed N/A（不用于不可变发布） |
| `artifact/harness-skill#RULE-004` | 不改 Skill 包与 invocation contract；Skill 数据域与包分离 | §3.5 目录布局 | S-05 | applied |
| `artifact/harness-skill#RULE-008` | 产物准备/核验覆盖范围；仅截断预览不得推断缺失内容；程序产物沿用归属与不可变版本（非“输出完整性/校验和”条款） | §3.1/§3.2 D-05、§3.6/INV-03 | E-01/S-01/E-03 | applied |
| `artifact/harness-skill#RULE-015` | `skill_draft read` 纯文本分页复用 `RESOURCE_PAGE_LINES/BYTES/MAX_RESOURCE_PAGE_LINES`；越界 offset 空页与 read_skill_resource 一致；二进制不按文本分页 | §3.6 函数接口 | S-03/E-04/B-01 | applied（Spec Delta 补分页） |
| `artifact/harness-skill#RULE-019` | 不改 stdout/stderr 结果契约；Skill 侧改造不加进度污染 | §2.4、§3.8 | S-10/B-04 | applied |
| `artifact/harness-skill` 工作区共享/草稿数据/共享约定 | 草稿 `draft-tests`/`skill-drafts`/`.draft-activity` 原位隔离；正式 Python Skill 保留现有 `<agent_root>/data` 共享（同 Agent，跨 Agent 隔离）；workspace/宿主拒绝草稿前缀；JS 不挂共享数据（RULE-020）；共享文件命名/独立缓存/原子写/并发约定；无 PRIVATE_ROOT/迁移 | §3.2 D-03/D-04/D-14、§3.5 目录布局 | S-05/S-06/S-13/E-06/B-02/B-09/B-10/B-14/B-15 | applied（v1.5 修订） |
| `artifact/harness-skill` 导入失败原因约定（`harness-skill.md:66`） | 删除“命中密钥扫描”失败原因；移除 `SECRET_SCAN`/`SECRET_DETECTED` 拒绝与 UI/测试/前端契约 | §3.6 接口、§3.7 失败表 | S-08/E-07 | applied（Spec Delta） |
| `artifact/harness-skill` 工具结果外置约定 | `reference_payload` artifact 四键不变，新增确定性 `read_hint`；写/重建共用；同步约定/机检 | §3.6 契约、D-02 | S-03/B-01 | applied（Spec Delta） |
| `snapshot/harness-snapshot#RULE-001` | 压缩失败退回原历史与可见降级不变；不改外置失败回滚；`fit_history` 优先级调整不改失败降级语义 | §3.2 D-01、§3.7 | S-02/E-03/B-03 | applied |
| `snapshot/harness-snapshot#RULE-003`、`RULE-005` | 未完成工具调用保持未知；取消事实合成不写成成功/失败；输出登记不改变工具 outcome；review 复用失败状态机 | §3.6 ContextBuilder、§3.7、INV-08 | S-04/S-12/E-05/E-01 | applied |
| `snapshot/harness-snapshot#RULE-004` | 不改预算冻结/装配/裁剪；`fit_history` 只调填充顺序；导出修脱敏/统计；不调预算值 | §2.4、D-01/D-08 | S-07/B-03 | applied |
| `snapshot/harness-snapshot#RULE-009` | 不改工具事件 v2 契约；assistant.turn 保持既有参数存储；导出 additive `degraded_call_ids` 只加字段 | §2.4、D-08 | S-07/S-08 | applied |
| `secret/harness-secret#RULE-secret-001` | 仅约束平台 Owner 凭据（模型/Bot/MCP/用户共享凭据）不得进日志/Snapshot/Prompt/API 响应；Skill 业务密钥允许上传/读取/执行；全局 redaction 保留；同步 canary | §3.2 D-07、§3.7 安全 | S-08/E-07 | applied（Spec Delta） |
| `secret/harness-secret#RULE-001` | 仅约束平台 Owner 密钥不得进 CanonicalEvent/审计/egress/model audit/IM 出站；**Skill 自带业务配置/密钥允许随 Skill 包/草稿/`SKILL_DATA_DIR` 上传/保存/读取/执行**；修正 `harness-secret.md:33` 过时描述；同步 self-skill-review SS-R012 业务凭据不报错/内部 URL 仍检 | §3.2 D-07、§3.6 | S-08/E-07 | applied（Spec Delta） |
| `test/harness-test#RULE-test-001` | 关键流程自动化 unit/integration/契约；人工场景按 scenarios.md，不写 E2E 代码；Skill 包 validator 原 SECRET 测试改为允许路径（定时任务 Draft 扫描保持拒绝）；NFR-REG-01 覆盖既有调用方回归（B-07～B-16） | §2.5.4、§6、INV-11 | 全部 | applied |
| `api/harness-api#RULE-001`、错误码封套 | 无新增/变更对外 HTTP API；Console 内部 draft read 仅 additive `revision`；错误码沿用/移除 SECRET_DETECTED | §3.6 接口 | S-02/S-03/E-04 | applied |

---

## 附录：术语表

| 术语 | 定义 |
|------|------|
| 共享数据域（DataScope） | 一次执行可读写的持久目录作用域：正式 Python Skill 使用 `<agent_root>/data`（同用户同 Agent 所有正式 Skill/会话/定时任务共享，跨 Agent 隔离）；草稿测试按 `draft_id`（`draft-tests/<id>/data` 原位隔离）；workspace shell 为用户工作区；JS/offline 无共享数据域 |
| 共享数据文件管理规范 | 业务数据可跨 Skill 共享；Skill 自身缓存/临时状态建议独立子目录；文件完整写用同目录临时文件+`os.replace`；并发读改写按需版本检查/互斥；平台不按 Skill 限制目录、不加分布式锁；共享业务密钥建议独立子目录并明确可见范围 |
| SS-R012 | 内置 self-skill-review 规则：保留内部地址/内部 URL 检查；业务凭据硬编码按产品口径不再报 error |
| `.draft-activity` | 原位的草稿活动标记，Console 写/Worker 清理读取（不迁移） |
| `fit_history` 填充顺序 | 保护 prefix/pinned/head/最新完整轮后先 `working` 再 `older` 的预算分配顺序 |
| `stage_stream` / `publish_staged` | 现有 Artifact Store 的流式暂存与原子硬链接发布原语（`.staging` 目录） |
| `SKILL_DATA_DIR` / `SKILL_OUTPUT_DIR` | Skill 运行数据目录 / 本次执行输出目录（正式 Skill `outputs/`，workspace shell/Worker Task `deliverables/`） |
| FEAT / US / RULE / RISK | 功能项 / 用户故事 / 规则约束 / 风险项 |

---

*文档结束*
