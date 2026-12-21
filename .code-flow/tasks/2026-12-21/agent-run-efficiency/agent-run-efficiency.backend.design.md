---
{"design_template": "full"}
---

# Agent 长任务效率、数据域与输出登记 后端设计

> **文档编号**: MOD-AGENT-RUN-EFFICIENCY-1.0
> **文档版本**: v1.0
> **创建日期**: 2026-12-22
> **文档状态**: 设计评审中
> **设计输入**: `.code-flow/tasks/2026-12-21/agent-run-efficiency/agent-run-efficiency.prd.md` v0.6 + 当前仓库代码（HEAD `293880e6`）+ 适用 Spec

**评审边界说明**:
- **需求评审**: 第 2 章 → 锁定需求基线；
- **设计评审**: 第 3-4 章 → 锁定设计基线；
- **交接契约**: 2.5 验收条件；人工场景唯一源为 `agent-run-efficiency.scenarios.md`。

**本版关键结论（先读）**：

1. **配置线已关闭**：`history_budget_tokens=251904`（rev16 起）与 `persist_threshold_bytes=32768`（rev18 起）已对 32 个新 Run 生效，Agent `runtime_config={}`，`agent` 分组预算来源已核实；本设计**不再调整压缩/外置数值**，只修“驱逐/降级→重读”闭环与可读性。
2. **读取短路是 Run 内内存账本**：新增 `RunReadLedger`（无 DB/新表），按资源版本判重；只有上一次相同读取的结果仍在本次请求上下文中时才返回紧凑 `unchanged`，被上下文裁掉时仍返回内容（避免“告诉模型没变但模型看不到内容”的死循环），并带 `unchanged` 标记。
3. **数据域统一到隐藏的 `.muad` 私有根**：正式 Skill 按 `skill_key`、草稿测试按 `draft_id`、工作区用户文件保持原 `/workspace` 视图；`Workspace Shell` 通过 bwrap `--tmpfs /workspace/.muad` 看不到私有域；正式 Skill/草稿沙箱只挂自身 data 与本次 outputs，**不挂整个 workspace 根**；路径为纯函数、复用现有 `WorkspaceStore` 租约/配额/TTL，不新增表/行/查询。
4. **同 Skill 并发数据域共享**：跨 Skill 完全隔离；同 `skill_key` 并发执行共享该 Skill 数据域并按既有原子写约定（临时文件 + `os.replace`）协作，本次不引入分布式锁（避免长时占用 Redis/PG 与吞吐下降）——见 §3.2 决策 D-05 与未决问题。
5. **输出登记流式化复用既有原语**：`OutputArtifactWriter.save_registered` 改用 `NfsArtifactStore.stage_stream/publish_staged`，每文件最多 2 次 SHA-256（collect + 流式登记校验）、无整文件 `bytes`、复制在 `to_thread` 且不持 PG 事务；重复登记零文件读取；`FinalMediaRegistrar`/`save(bytes)` 同步哈希与写盘移出事件循环。
6. **密钥按产品口径不设限**：Skill 自带业务配置/密钥允许上传/保存/读取，不做脱敏/拦截；仅修订 `secret/harness-secret` 范围（只管平台 Owner 凭据），不需要新的注入机制。
7. **FEAT-02/03 的 Skill 脚本改造（并发/ETA/提示词）**按默认拆分建议由 `incident-auto-response` Skill 需求承接；本设计给出其接口/验收边界，实际脚本源码在 Console 草稿（本地无独立源码，需先导出）。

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
| v1.0 | 2026-12-22 | Agent | 基于 PRD v0.6 与 HEAD 代码完成设计初稿：FEAT-01/04/05/06/07 平台机制 + FEAT-02/03 Skill 边界 |

---

## 2. 需求分析

### 2.1 需求概述

| 项目 | 内容 |
|------|------|
| **模块名称** | Agent 长任务效率、数据域与输出收尾登记 |
| **模块ID** | MOD-AGENT-RUN-EFFICIENCY |
| **所属系统/产品线** | fluxion-harness（Agent Runtime / Agent Core / Console / Worker） |
| **需求类型** | 技术重构 + 性能优化 + Bug 修复 |
| **业务背景** | 76 份生产 Run 导出确认：上下文配置已到上限且生效，但长 Run 仍因“驱逐/降级占位→重读”闭环、会话历史饱和、草稿/技能数据域作用域不一致与伪隔离、输出收尾登记重复哈希/整文件入内存/事件循环阻塞导致重复执行、长时间静默与性能风险 |
| **核心目标** | 以最小必要机制打断重复读循环、统一数据域并最小挂载、流式化输出收尾登记、修复导出可观测与规范边界，不新增数据库表/迁移/事件写库 |

### 2.2 痛点与价值

| 维度 | 内容 |
|------|------|
| **目标用户** | MSS 值班/运营人员；Skill 作者/平台管理员/运维 |
| **当前问题** | rev18 后 32 个 Run 仍复现：`0446d3b4` 186 轮/31 degraded/24 重复、`1f9b13ab` 32 轮/21 degraded（同 artifact degraded 19 次）、`a64b2da8` 17 工具/11 degraded/10 重复；零工具 `0098d508` 仍压 108KB 摘要；正式 40 个 Skill 共享 `/workspace/data`；workspace/skill 可见 `draft-tests` 并跨草稿复制；16MiB 输出登记 3×SHA-256 + 整文件入内存 + 事务内同步写 |
| **业务影响** | 一次全量任务数十分钟~一小时；token 浪费（76 Run 3.1 亿输入）；Skill 数据互相覆盖/泄露；大输出并发时 Runtime 事件循环与 PG 连接被阻塞 |
| **预期价值** | 重复读与 degraded 基线下降；不同 Skill/草稿数据真实隔离；输出登记峰值内存 O(chunk)、事务时长缩短、事件循环不阻塞；导出可核验冻结预算 |

**用户故事**

| 编号 | 用户故事 | 优先级 |
|------|---------|--------|
| US-01 | 作为安全运营人员，我希望提交一次“8 月事件 → 情报 → 计划”全量查询后能在可接受时间内拿到完整结果，并且运行前收到基于实时指标数的真实预计耗时 | P0 |
| US-02 | 作为安全运营人员，我希望 `/stop` 或“先别执行，只告诉我原因”能立即停止/不启动长任务并得到解释 | P0 |
| US-03 | 作为 Skill 作者/对话用户，我希望 Agent 不要在上下文丢失后反复读同一文件、反复 review 同一未修改草稿、反复搬运草稿沙箱文件 | P0 |
| US-04 | 作为 Skill 作者/平台管理员，我希望每个 Skill/草稿的数据目录语义一致且真正隔离、并发不覆盖、跨 Skill 走 outputs/产物 | P0 |
| US-05 | 作为 Skill 作者，我希望 Skill 自带的业务配置/密钥可随 Skill 包、草稿或数据目录上传并被脚本读取，平台不限制/不脱敏；平台自身凭据仍按既有规范保护 | P0 |
| US-06 | 作为平台运维/管理员，我希望用现有 Run 导出即可验证效果（含冻结预算），不新增数据库写入/性能退化 | P1 |

### 2.3 功能方案

#### 2.3.1 功能清单

| 功能ID | 功能名称 | 功能描述 | 优先级 | 来源 |
|--------|---------|---------|--------|------|
| FEAT-01 | 上下文压缩与重复读治理 | 关闭配置线；Run 内资源版本读取短路（可见性感知）、降级占位改写、`skill_draft read` 分段与引用提示、review 2 次无进展即停、导出脱敏/统计修复 | P0 | US-03、US-06 |
| FEAT-02 | `incident-auto-response` 单 Skill 冷查询性能 | 85 指标受控并发 + 失败重试 + ETA + 不缓存情报结果（Skill 需求承接，本设计给契约/边界） | P0 | US-01、US-03 |
| FEAT-03 | ETA 与指令遵循 | 长任务预计耗时、只解释不执行、取消回执与下一 Run 取消事实、`SKILL.md` 更新 | P0 | US-01、US-02 |
| FEAT-04 | Skill/草稿数据域契约与最小挂载 | `.muad` 私有根 + 统一数据域解析（skill_key / draft_id / workspace）、最小挂载、隐藏 `.muad`、旧数据迁移与规范修订；正式 outputs 与 Runtime workspace shell 输出统一 | P0 | US-03、US-04 |
| FEAT-05 | Skill 配置/密钥上传与支持 | 确认并固化 Skill 自带业务密钥上传/保存/读取不限制；修订 `secret/harness-secret` 范围，仅管平台 Owner 凭据 | P0 | US-05 |
| FEAT-06 | 回归验证与可观测 | 重复读/降级基线、85 指标并发、数据域隔离/并发/配额 TTL、导出脱敏与统计、输出登记性能内存；不新增表/迁移/审计写入 | P1 | US-06 |
| FEAT-07 | 输出收尾登记流式化与 IO 优化 | 复用 `NfsArtifactStore.stage_stream/publish_staged`；消除整文件内存/第三次哈希/事件循环同步写/事务内文件 IO；同 writer 其他同步路径收口；共享 PVC 吞吐基线 | P1 | US-06 |

#### 2.3.2 字段约束

无新增持久化表/字段；仅以下**内存/文件结构契约**：

| 对象 | 字段/形态 | 约束 |
|------|-----------|------|
| `RunReadLedger` 条目 | `key`（scope+资源身份+参数摘要）、`version`（checksum/revision/stat）、`call_id` | Run 内 LRU 有界（只存元数据，不缓存文件正文）；无 DB |
| `skill_draft read` 响应 | `path/type/encoding/size/revision/content/next_offset_line/truncated/total_lines` | 文本文件按 `RESOURCE_PAGE_LINES`/`RESOURCE_PAGE_BYTES` 分页；目录/二进制保持既有形态 + `revision` |
| 数据域路径 | `<agent_root>/.muad/{skill-drafts/<key>, drafts/<draft_id>/data, skills/<skill_key>/data, .draft-activity}` | 所有 key/draft_id/skill_key 经受信校验（禁止路径穿越/symlink）；仅当前 user+agent 目录内 |
| `reference_payload` | `{"artifact":{artifact_id,size,checksum,preview},"read_hint":"..."}` | `artifact` 四键不变（兼容重建侧）；新增确定性 `read_hint`，写/重建共用同一函数 |

### 2.4 范围与边界

| 类别 | 内容 |
|------|------|
| **范围（In Scope）** | FEAT-01 读取版本短路/降级文案/分段/review 短路/导出脱敏与统计；FEAT-04 `.muad` 数据域、最小挂载、workspace shell 隐藏、Console 草稿存储路径迁移、workspace shell Runtime 输出路径统一、规范/文档修订；FEAT-05 密钥口径确认与 Secret 规范范围修订；FEAT-06 回归；FEAT-07 输出登记流式化与同 writer 同步路径收口；FEAT-02/03 的 Skill 接口边界与验收 |
| **非范围（Out of Scope）** | 调整历史预算/外置阈值或压缩核心算法；新增通用进度/超时框架（Q6 确认后如需另开需求）；对 Skill 业务密钥做脱敏/拦截/新增注入机制；开启情报结果缓存；修改事件筛选/遏制/推送业务规则；统一 Worker Task 的 `origin=WORKSPACE` 输出根（保留 Task artifact 契约区分）；自动删除用户草稿；重构共享存储/对象存储；统一物理 PVC；同 Skill 并发分布式锁；重写其他 Skill；自然语言引擎级拦截 |
| **前置假设** | 生产 rev16/17/18 配置已生效且无 Agent 覆盖（§2.1 已核实）；`incident-auto-response` 源码以 Console 草稿/导出包为准（本地无独立源码，Q4 默认）；情报接口允许探测受控并发，默认 4–8、目标 ≤2 分钟（待实测，Q3 默认）；旧 `data/` 只人工迁移长期价值数据（如 `companies`）或接受重置，cache/logs 丢弃，跨 Skill 走 outputs/产物（Q2 默认）；FEAT-07 纳入本次并在上线前做 PVC 吞吐实测（Q8 默认）；按 Q7 默认拆成平台需求与 `incident-auto-response` Skill 需求 |
| **有意妥协 / 技术债** | ① 同 `skill_key` 并发执行共享数据域，依赖 Skill 原子写约定，不加分布式锁（免长时 DB/Redis 占用；如出现真实冲突再独立设计）；② 物理输出根对 Worker Task 仍保留 `deliverables`（Task artifact `origin` 契约），Runtime 交互式 workspace shell 统一到 `outputs`；③ 保守字节估算换 tokenizer 估算（P-05）不做；④ 长任务细粒度进度/超时（Q6）本次不做 |

### 2.5 验收条件

#### 2.5.1 业务规则与约束

| ID | 类型 | 描述 | 验证场景 |
|----|------|------|---------|
| RULE-01 | 系统约束 | 配置冻结值不变（251904/32768/summary），不新增配置项/表/迁移/事件写库 | S-07 |
| RULE-02 | 业务规则 | 同资源版本、同参数且上次结果仍在当前请求上下文的重复读取返回 `unchanged`（不重发全文）；上次结果已被裁剪移除时仍返回内容并带 `unchanged` 标记 | S-02、E-03 |
| RULE-03 | 业务规则 | `skill_draft read` 文本文件支持 `offset_line/limit_lines` 分页，边界与 `read_skill_resource` 同口径 | S-03、E-04 |
| RULE-04 | 系统约束 | 同 revision 且发现项不变的 `self-skill-review` 连续第二次即触发 NO_PROGRESS 停止（复用 `_review_progress`），不再等 5 次 | S-04 |
| RULE-05 | 系统约束 | 正式 Skill 数据域按 `skill_key`；草稿测试按 `draft_id`；workspace shell 仅用户工作区；沙箱只挂自身 data+outputs；workspace/skill 看不到 `.muad` 私有域 | S-05、E-06 |
| RULE-06 | 系统约束 | 跨 Skill 并发同名文件互不覆盖；同 Skill 并发共享其数据域，写入用原子替换；草稿测试数据 reset 只清本草稿 | S-06、B-02 |
| RULE-07 | 业务规则 | Skill 自带业务配置/密钥可随 Skill 包/草稿/`SKILL_DATA_DIR` 上传、读取、执行，平台不拦截/不脱敏；平台 Owner 凭据仍按 `secret` 规范 | S-08、E-07 |
| RULE-08 | 系统约束 | 输出登记不整文件入内存、每文件最多 2 次 SHA-256、复制在 `to_thread` 且不持 PG 事务、重复登记零文件读取；校验和/不可变/失败清理语义不变 | S-01、E-01、E-02 |
| RULE-09 | 系统约束 | 导出 `history_budget_tokens` 可核验（不再 `***`），压缩统计区分丢组/marker-only/degraded/summary | S-07 |

#### 2.5.2 功能验收场景

| 场景ID | 设计影响 / 备注 |
|--------|----------------|
| S-01 | 16MiB Skill 输出流式登记正确交付；期间另一并发请求不被阻塞；验证 FEAT-07/§3.7 |
| S-02 | 同 revision 同 path 重复 `skill_draft read` 第二次返回 `unchanged` 紧凑体；上下文裁剪后再读能拿到内容 |
| S-03 | `skill_draft read` 按行分页拼出完整 >32KB 文件；外置引用带 `read_attachment` 提示 |
| S-04 | 未修改草稿连续第二次 review 触发停止（NO_PROGRESS），不等待第 5 次 |
| S-05 | 两个 Skill 同名 `cache.json` 各自独立；`target=workspace` 与 Skill 看不到 `.muad`/其他 Skill 数据/草稿数据 |
| S-06 | 跨 Skill 并发执行不互相覆盖；同 Skill 并发按原子写协作；配额/TTL 继续生效 |
| S-07 | Run 导出含可核验 `history_budget_tokens=251904` 与压缩拆分统计；冻结配置与事件契约不变 |
| S-08 | 草稿/包导入含 `config/ti_source.json` 的密钥文件可保存、读取、执行，不被拦截/脱敏 |
| S-09 | Runtime 交互式 `SKILL_OUTPUT_DIR` 统一为 `outputs/{execution_id}`，Task 输出 origin 契约不回归 |
| S-10 | `incident-auto-response` 85 指标冷查询受控并发完成、ETA 基于实时指标数、只解释不执行（Skill 需求承接；人工） |
| S-11 | 输出登记重复调用返回同一 artifact id，不新增行/文件；stage 残留被清理 |
| S-12 | `/stop` 取消后收到回执，下一 Run 含取消事实且不自动恢复全量执行 |
| E-01 | 登记前文件被改动/超限 -> 明确错误且不留下 artifact 行/最终文件/staging 残留 |
| E-02 | 提交确认丢失/数据库失败/重复并发登记 -> 幂等复用或显式失败，清理正确，已提交不被误删 |
| E-03 | 同资源读取结果被上下文裁剪 -> 仍返回内容（带 unchanged 标记），不陷入“只说不给内容”死循环 |
| E-04 | 无效 `offset_line/limit_lines`、二进制、越界路径被明确拒绝（沿用既有错误码） |
| E-05 | 取消回执/下一 Run 取消事实/不自动重启（FEAT-03 轻量项） |
| E-06 | 越权/路径穿越/符号链接到 `.muad` 或草稿数据被拒绝；workspace 内看不到私有域 |
| E-07 | Skill 配置文件缺失/错误由 Skill 显式报错，不静默回退 |
| B-01 | 文件大小恰好等于阈值、8–32KB 内联与 >32KB 外置预览/分页指引、超单文件上限拒绝 |
| B-02 | 新数据域从空目录创建；旧 `skill-drafts`/`draft-tests`/`.draft-activity` 迁移幂等；无兼容双路径 |
| B-03 | 零工具 Run 摘要/预算统计导出正确拆分；长会话预算已满行为可见 |
| B-04 | 情报并发触发限流、部分 12004/401 结果口径完整（Skill 需求承接；人工） |

#### 2.5.3 非功能指标

**性能指标**

| 指标ID | 指标名称 | 目标值 | 测量方法 |
|--------|---------|-------|---------|
| NFR-PERF-01 | 冷 85 指标全量 | 不触发 900s 超时且显著低于 813s（目标 ≤2 分钟，待实测） | Skill 脚本耗时 + 导出事件 |
| NFR-PERF-02 | 16MiB 输出登记峰值内存 | O(1MiB chunk)，不随文件大小线性增长 | 单测/tracemalloc 或 RSS 对比 |
| NFR-PERF-03 | 单文件登记 SHA-256 次数 | ≤2（collect + 流式登记校验） | 调用计数/单测 |
| NFR-PERF-04 | 输出登记复制不阻塞事件循环/不持 PG 事务 | 复制在 `to_thread`；事务仅查重+插入 | 单测（mock 慢 stage 时并发任务仍调度；事务前后断言） |

**可靠性指标**

| 指标ID | 指标名称 | 目标值 |
|--------|---------|-------|
| NFR-REL-01 | 取消/超时不产生重复外部写；输出/结果不丢失；降级可见 | 现有语义保持 + 新增用例 |
| NFR-DBIO-01 | 无新增表/迁移/事件写库；数据域路径纯内存；输出登记事务时长不含文件复制 | 代码审查 + 单测 |

**安全性要求**

| 指标ID | 安全域 | 验收标准 |
|--------|--------|---------|
| NFR-SEC-01 | 平台凭据 vs Skill 业务密钥 | 平台 Owner 凭据禁止面不变；Skill 自带业务配置/密钥允许上传/保存/读取、不拦截/不脱敏 |
| NFR-SEC-02 | 沙箱路径隔离 | 沙箱只挂自身 data+outputs；`.muad` 对 workspace/skill 不可见；拒绝 symlink/穿越（沿用 `resolve_workspace_path`/`_validated_output_root`） |

#### 2.5.4 验证环境假设

| 维度 | 假设 | 验证方式 / 参数 | 不满足时 |
|------|------|----------------|---------|
| 容量 | 大文件输出默认单文件上限 16MiB、总 64MiB（以现有 `skill_output_max_*` 设置为准）；并发场景 2 个 Run/工具 | 本地/PG+Redis 集成测试、bwrap 沙箱测试；16MiB 样例 | 记录缺失项与 owner，拆分批次 |
| 硬件 | 生产 workspace/artifacts 为两块独立 RWX PVC；共享卷吞吐/IOPS 待实测 | 上线前在生产或同构 NFS 上跑 16MiB×并发压测 | 记录基线缺失与 owner（运维），容量评估前不承诺具体 MB/s |
| 依赖 | PG、Redis、bwrap（测试镜像支持）、Console 内部 API（草稿读写/元数据）、情报接口（Skill 验收） | `make acceptance`/相关 pytest；人工场景 | Skill 源码未就绪时 FEAT-02/03 场景标记 deferred，不伪装通过 |
| 测试预算 | 本次自动化覆盖：runtime/core 单测与集成（读取短路、分页、数据域挂载、输出登记流式/去重/清理、导出脱敏）；浏览器 E2E 不做，人工场景按 scenarios.md | 任务文档声明 Tests | 未覆盖风险记录 owner |

---

## 3. 技术设计

### 3.1 现状与边界

| 维度 | 内容（带证据） |
|------|----------------|
| **受影响入口与调用链** | ① 读取：`packages/agent-core/.../skill/contracts.py:collect_outputs`、`apps/agent-runtime/.../application/skill_tools.py:read_skill_resource/execute_skill`、`draft_tools.py:read/dispatch`、`attachments/tools.py:read_workspace_file/resolve_workspace_file`、`failure.py:_review_progress`；② 压缩/占位：`agent-core/context/compactor.py:_omitted_result_text/fit_history`、`layers.py`、`context_builder.py`；③ 数据域：`agent-core/sandbox/workspace.py:WorkspaceLayout/WorkspaceStore`、`sandbox/workspace_shell.py:WorkspaceShellRunner`、`sandbox/bwrap.py:build_bwrap_argv`、`skill/sandboxed.py:_prepare_workspace/_sandbox_spec`、`skill/draft_shell.py:_sandbox_spec`、`agent-runtime/infrastructure/draft_test_workspace.py:open`、`packages/common/draft_testing.py`、`apps/console-platform/backend/.../skill_draft_store.py:draft_dir/touch_activity`、`agent-worker/worker/workspace_maintenance.py:_draft_recently_active`、`api/artifacts.py` 与 `agent-worker/application/agentic/workspace.py`（Task origin 输出根）；④ 输出登记：`agent-runtime/application/attachments/output_service.py:OutputArtifactWriter.save_registered/_register_in_transaction/_write_registration_file/_read_output_snapshot/_row`、`final_media.py:FinalMediaRegistrar.apply`、`artifact-store/src/muad_artifact_store/nfs.py:stage_stream/publish_staged/cleanup_staged`、`immutable.py:copy_stream_to_temp/publish_if_absent`、`task_artifacts.py:write_task_artifact_from_workspace`；⑤ 导出：`console-platform/.../execution_export_view.py`、`execution_export_render.py`、`logging-kit/.../redaction.py:_DIAGNOSTIC_TOKEN_KEYS/is_sensitive_key` |
| **受影响调用方、契约与测试** | 既有测试锚点：`tests/agent_core/test_context_layers.py`、`test_context_compactor.py`、`test_failure_state.py`、`test_skill_output_path.py`、`test_sandboxed_skill_executor.py`、`test_sandbox_runner.py`；`tests/agent_runtime/test_skill_tools.py`、`test_artifact_output_registration.py`、`test_workspace_shell_tool.py`、`test_output_artifacts.py`、`test_skill_output_boundary.py`、`test_media_compat.py`、`test_context_*`；`tests/agent_worker/test_agentic_artifact_parity.py`、`test_workspace_assembly.py`；`tests/acceptance/user_skill_sandbox/test_s_02.py`、`test_s_11.py`、`test_draft_shell.py`、`workspace_probe.py`；Console `skill_draft_store`/`skill_draft_service`/`execution_export` 测试。改动会破坏的契约：`skill_draft read` 响应新增分页字段（additive）、`reference_payload` 新增 `read_hint`（重建侧需同步）、`WorkspaceLayout` 数据路径与 Console 草稿存储路径（需迁移）、Runtime workspace shell 输出根从 `deliverables` 改为 `outputs`（Worker Task 保持 `deliverables`） |
| **可复用的既有机制** | `WorkspaceStore` 租约/配额/用量/TTL 与 `scan_workspace_usage`；`WorkspaceLayout` 路径组件校验；`SandboxMount/SandboxSpec` 与 bwrap argv 构造；`draft_shell` 的“临时 workspace + 绑定 data/output”模式；`muad_skill_sdk.skill_resources` 的 `line_page`/上限；`failure.py:_review_progress`；`NfsArtifactStore.stage_stream/publish_staged/discard_staged/cleanup_staged` 与 `task_artifacts.write_task_artifact_from_workspace` 的“暂存→提交”模式；`OutputArtifactWriter` 的 `find_registered`/`verify_artifacts_committed`/错误码；`muad_logging.redaction` 唯一脱敏实现；`WorkspaceShellRunner` 的 `_scan_deliverables` |
| **明确不改的部分** | 不改历史预算/阈值/压缩算法/摘要模型；不改工具事件 v2 契约（`assistant.turn`/`tool.started/completed`）与工具 stdout 结果契约；不改交付/投递协议与 `reconcile/publish` 语义；不改 Worker Task artifact 的 `origin=WORKSPACE|SKILL` API 路径；不改平台 Owner 凭据存储/解析；不新增进度事件/超时框架；不改情报业务规则 |
| **约束与未知项** | Spec：`harness-skill#RULE-001/008/015/019`、`harness-snapshot#RULE-001/003/004/005/009`、`harness-secret#RULE-001`（需范围修订）、`harness-test#RULE-test-001`。未知：生产 NFS 16MiB×并发吞吐（需实测）；`incident-auto-response` 源码当前不在仓库（从 Console 草稿导出后实施）；旧 `data/` 中哪些文件归属哪个 Skill 需运维确认（默认人工迁移/重置） |

### 3.2 方案选型

#### 备选方案对比

| 对比维度 | 权重 | 方案A（采用） | 得分 | 方案B（否决） | 得分 |
|---------|------|--------------|------|--------------|------|
| 功能完备性 | 30% | 统一数据域 `.muad` + 最小挂载 + Run 读取账本 + 流式登记复用 | 5 | 仅改配置/文案或单 Skill 迁移（不修数据域/登记） | 2 |
| 性能预期 | 25% | 无新 DB 行/查询；流式 O(chunk)；无块拷贝；读短路仅元数据 | 5 | 读取全文缓存/新增锁/新表追踪数据域（DB IO 与内存放大） | 2 |
| 实现复杂度 | 20% | 集中 3 个纯函数/账本 + 复用现有 SandboxMount/stage_stream | 4 | 新服务/新表/双路径兼容 | 1 |
| 维护成本 | 15% | 单一数据域解析、单一不可变发布原语 | 4 | 两套路径并存 | 2 |
| 风险评估 | 10% | 需迁移草稿目录/数据域目录、测试面较广但可控 | 3 | 旧路径暴露/覆盖风险持续 | 2 |
| **最终得分** | **100%** | | **4.35** | | **2.0** |

#### 关键决策记录

| 决策点 | 选择 | 被否决项 | 理由 | 可逆性 |
|--------|------|---------|------|--------|
| D-01 读取短路语义 | Run 内 `RunReadLedger` 仅存元数据；上次结果仍在当前请求上下文时返回紧凑 `unchanged`；不在上下文时重新读并带 `unchanged` 标记 | 无条件返回 `unchanged` 不给内容 | 无条件下模型丢失内容后无法继续编辑，会形成新的死循环；可见性由 executor 每次渲染请求的 `ModelRole.TOOL` 消息 tool_call_id 提供（不新增 DB） | 易（可去掉短路） |
| D-02 `skill_draft read` 分页 | Runtime 侧按行分页，Console 内部 read 响应补 `revision`（不加 DB 字段）；复用 `RESOURCE_PAGE_LINES/BYTES/MAX` | 修改 Console 存储/新增分页 API | 读取内容本来整文件返回；分页只约束进入模型上下文；复用 skill_sdk 既有上限 | 易 |
| D-03 数据域布局 | `<agent_root>/.muad/{skill-drafts,drafts/<draft_id>/data,skills/<skill_key>/data}`；workspace shell bwrap `--tmpfs /workspace/.muad`；Skill/Draft 沙箱 temp root + 仅挂自身 data/outputs | 把私有域放在 workspace 外另建根/新表；取消草稿隔离 | 复用现有 agent 目录的配额/TTL/租约，无新 DB 行；`--tmpfs` 隐藏最直接；Skill/Draft 不挂根彻底消除伪隔离 | 较易（文件移动迁移） |
| D-04 同 Skill 并发 | 同 `skill_key` 并发共享其数据域，按原子写约定协作；跨 Skill 完全隔离；不加分布式锁 | Redis/PG 长时锁、每执行独立 data 目录 | 分布式锁需要跨 Pod 租约/续租并占连接或限制吞吐；每执行独立目录破坏跨执行持久（token/logs/companies）与现有规范；跨 Skill 才是 40 Skill 的主要冲突面 | 中（如出问题可独立加锁） |
| D-05 输出登记 | `stage_stream` + `publish_staged` + 短事务；复用 `OutputFile.checksum/size` 校验；先查重后读文件 | 保留 bytes 接口、只去一次哈希不流式、整文件只校验 size | 流式同时解决内存/事件循环/事务阻塞；只校验 size 无法保 TOCTOU 完整性；复用已有 Task artifact 模式和 staged 清理 | 易 |
| D-06 Runtime vs Task 输出根 | Runtime 交互式 workspace shell 统一用 `outputs/{execution_id}`；Worker Task 保持 `deliverables` 对应 `origin=WORKSPACE` | 全量合并为同一根 | agentic Task 的 Skill 与 workspace shell 共用 `execution_id=task.id`，合并物理根会互相覆盖且破坏 Task origin 契约；本次只统一交互式语义并记录差异 | 易 |
| D-07 密钥 | 固化 Skill 自带业务密钥无限制；仅修订 `secret` 规范范围 | 平台密钥注入/脱敏 Skill 包 | 产品已明确不限制并支持上传；平台 Owner 凭据规范不变 | 易 |
| D-08 导出脱敏 | `history_budget_tokens` 加入 `_DIAGNOSTIC_TOKEN_KEYS` | 导出层单独白名单 | 它是诊断计数非凭据，放全局诊断白名单让日志/导出/脱敏一致；有单测覆盖 | 易 |

#### 技术栈

| 类别 | 选型 | 版本 | 选型理由 |
|------|------|------|---------|
| 语言 | Python | 3.12+ | 现有 Runtime/Core/Worker/Console |
| 框架 | FastAPI/SQLAlchemy/现有 Sandbox runner | 现有 | 不新增框架或存储 |
| 数据库 | PostgreSQL（复用现有表，无新表/迁移） | 现有 | 遵循 NFR-DBIO-01 |
| 中间件 | 现有 Redis / NFS RWX PVC / bwrap | 现有 | 不新增基础设施 |

### 3.3 架构设计

```mermaid
graph TB
    subgraph "Agent Runtime / Worker"
        SK["SkillTools (read/execute)"]
        DT["SkillDraftTools"]
        AT["AttachmentToolSet"]
        RL["RunReadLedger (内存, Run 级)"]
        EX["SandboxedSkillExecutor"]
        DS["DraftShellRunner"]
        WS["WorkspaceShellRunner"]
        OR["OutputArtifactWriter (stream)"]
        FM["FinalMediaRegistrar"]
    end
    subgraph "Agent Core"
        WL["WorkspaceLayout / DataScope resolver"]
        BX["bwrap argv (workspace + tmpfs .muad)"]
        CM["fit_history / 占位文案"]
        FR["failure._review_progress"]
    end
    subgraph "Console"
        CD["SkillDraftService / Store (.muad/skill-drafts)"]
        EXR["execution_export + redaction"]
    end
    subgraph "存储"
        WSV["workspace RWX PVC (agent_root / .muad / outputs)"]
        ARTV["artifacts RWX PVC (.staging / outbound)"]
        DB[("PG (无新表)")]
    end
    SK --> RL
    DT --> RL
    AT --> RL
    SK --> EX --> WL
    DT --> DS --> WL
    SK --> WS --> WL
    EX --> BX
    DS --> BX
    WS --> BX
    EX --> OR --> ARTV
    FM --> OR
    OR --> DB
    WL --> WSV
    CD --> WSV
    EXR --> DB
```

#### 技术分层

```mermaid
graph LR
    T["Tool handlers (Runtime)"] --> L["RunReadLedger / DataScope resolver (Core)"]
    T --> S["Sandbox executor (Core)"]
    S --> M["bwrap mounts"]
    T --> R["OutputArtifactWriter (Runtime)"]
    R --> N["NfsArtifactStore stage/publish"]
    R --> P[("PG artifact row")]
```

#### 外部依赖清单

| 外部系统 | 依赖类型 | 协议 | 超时 | 降级策略 |
|---------|---------|------|------|---------|
| Console 内部草稿 API | HTTP 内部 | GET/PUT/POST | 现有 `DEFAULT_TIMEOUT_SEC` | 沿用现有 `DRAFT_*` 错误；本轮不加重试 |
| 情报源接口 | HTTPS | 请求（Skill 子进程） | Skill 自设 timeout | Skill 侧探测/重试/统计（FEAT-02） |
| 共享 NFS PVC | 文件 IO | 本地挂载 | 无 | 流式复制/暂存清理；吞吐基线按运维实测 |

### 3.4 模型与不变量

**核心对象与唯一事实源**

| 对象 | 唯一事实源 | 所有权 / 读写方 |
|------|-----------|----------------|
| Run 读取版本账本 | 进程内 `RunReadLedger`（每 Run 一个，LRU 有界） | Runtime executor/tool sets；不落库 |
| 数据域路径 | `WorkspaceLayout` + 纯函数 `data_scope_dir` | Runtime/Worker/Console 共用 `muad_common.workspaces` 路径 helper（禁止各自拼接） |
| Skill 数据占用/配额/TTL | 现有 `task.workspace` / `workspace_lease` 与 `scan_workspace_usage` | 不变；数据域位于 agent 目录内自动计入 |
| 输出产物事实 | `runtime.artifact` 行 + NFS 不可变文件（`storage_key`） | `OutputArtifactWriter` 唯一写入口；`publish_staged` 原子发布 |
| Draft 草稿文件 | Console `control.skill_draft` 元数据 + `.muad/skill-drafts/<key>` 文件 | Console 内存/磁盘唯一；Runtime 仅经内部 API 访问 |
| 密钥边界 | 平台 Owner 表 vs Skill 包/数据域文件 | 平台凭据按 `secret`；Skill 业务密钥由 Skill 自管、平台不限制 |

**状态迁移**

| 当前状态 | 触发 | 目标状态 | 守卫条件 |
|---------|------|---------|---------|
| 无数据域目录 | Skill/草稿首次执行 | 创建 `.muad/skills/<key>/data` 或 `.muad/drafts/<draft_id>/data` | 租约持有、路径校验通过、父目录无 symlink |
| 无读取记录 | 首次成功读取资源 | ledger 记录 `(key, version, call_id)` | 仅记录元数据；成功后才记录 |
| ledger 记录旧版本 | 资源版本变化（revision/checksum/stat） | 覆盖为新版本，正常返回内容 | 版本来自权威响应；不一致不得短路 |
| 草稿测试数据存在 | `reset_data=true` | 清空本草稿 `drafts/<draft_id>/data` 后重建 | 持有 Console 占用/草稿锁与 workspace 租约；不动其他域 |
| 输出暂存文件 | 登记成功/重复/失败/取消 | 删除 staged 或保留已发布并落行 | 保留既有 `verify_artifacts_committed` 与清理语义 |

**不变量**

| 不变量ID | 约束 | 违反时的行为 / 处理 | 验证方式 |
|---------|------|-------------------|---------|
| INV-01 | 沙箱绝不挂载整个 agent 根（Skill/Draft）；workspace shell 不暴露 `.muad` | 拒绝构建 spec/路径校验失败；测试断言 bwrap argv/挂载 | 单测 `test_sandbox_runner/test_sandboxed_skill_executor`；场景 S-05/E-06 |
| INV-02 | 同资源同版本同参数短路只能在同一 Run 且上次结果仍在渲染上下文时发生 | 不在可见集合 -> 正常读取并返回内容+unchanged 标记 | 单测（可见/不可见两分支）；场景 S-02/E-03 |
| INV-03 | 输出登记的 checksum/size 必须与 `OutputFile` 一致且流式校验通过才发布 | 不一致抛既有错误码（`ARTIFACT_WRITE_FAILED` / 超限码），不发布、不留行/文件 | `test_artifact_output_registration.py`；场景 E-01 |
| INV-04 | 不可变发布只有一条路径（`stage_stream`→`publish_staged`/`publish_if_absent`），同 storage_key 二次写失败 | `FileExistsError` 视为冲突/复用既有行，绝不覆盖 | 单测 + `test_artifact_store_immutable.py` |
| INV-05 | 数据域路径必须解析在 `<agent_root>/.muad` 内，无 symlink/穿越；不同 scope 互不可见 | `ValueError`/`WorkspaceUnavailable` 拒绝；不创建目录 | 单测与验收 `test_s_02` 更新；场景 S-05/E-06 |
| INV-06 | 不新增表/迁移/配置项；数据域解析不产生额外 DB 查询/行 | 代码审查门禁 + 测试计数/mock 会话查询数 | NFR-DBIO-01；单测断言无 session 调用 |
| INV-07 | Platform Owner 凭据禁止面不变；Skill 自带业务密钥不被平台拦截/改写 | 既有 canary 通过；新用例验证 Skill 密钥文件原样读写执行 | FEAT-05/06 测试；场景 S-08 |

### 3.5 数据设计

**新增表**：无。本次不新增表、列、索引、迁移；复用 `task.workspace` / `workspace_lease` / `runtime.artifact` / `control.skill_draft`。

**目录布局（文件存储，非 DB）**

```text
<WORKSPACE_ROOT>/<tenant>/<user>/<agent>/          # agent_root（现有 workspace_dir）
├── data/                                          # 现有用户工作区数据；workspace shell 仍见 /workspace/data
├── outputs/{execution_id}[/attempt-N]/            # SKILL 输出（现正式 Skill 与 Runtime workspace shell 统一）
├── deliverables/...                               # Worker Task origin=WORKSPACE 输出（保留 Task 契约）
├── <用户可见文件...>                               # 原 /workspace 内容保持不变
└── .muad/                                         # 私有根（workspace shell 用 bwrap --tmpfs 隐藏）
    ├── skill-drafts/<key>/                        # Console 草稿存储（从 skill-drafts/ 迁移）
    ├── drafts/<draft_id>/data/                    # 草稿测试 SKILL_DATA_DIR（从 draft-tests/<id>/data 迁移）
    ├── skills/<skill_key>/data/                   # 正式 Skill SKILL_DATA_DIR（新）
    └── .draft-activity                            # 草稿活动标记（从根迁移）
```

**数据演进**

| 项 | 方案 |
|----|------|
| 旧数据兼容 | 不做 dual-path/fallback：代码只认 `.muad` 新路径与 Runtime `outputs/`；旧路径不再被读取为 Skill/草稿数据 |
| 迁移 / 回填 | 上线前一次性文件迁移（幂等、可预检）：① `<agent_root>/skill-drafts` → `.muad/skill-drafts`（同文件系统 `os.rename`；两边都非空则拒绝并报告）；② `<agent_root>/draft-tests/<draft_id>/data` → `.muad/drafts/<draft_id>/data`；③ `.draft-activity` → `.muad/.draft-activity`；④ 旧 `<agent_root>/data` 保持为用户工作区数据，不自动拆分；确认归属的长期数据（如 `companies`）人工迁入 `.muad/skills/<skill_key>/data`，cache/logs/临时文件丢弃 |
| 回滚路径 | 停止 Console/Runtime/Worker；把 `.muad/skill-drafts`、`.muad/drafts`（结构和 marker）移回原位；新版本期间产生的 `.muad/skills` 数据备份后保留/清理；无 schema 回滚 |

**容量预估**：数据域位于原 agent 目录，仍由 `scan_workspace_usage` 按原 workspace/用户配额统计；新增 `.muad/skills` 与 `.muad/drafts` 只改变归类不改变总量；TTL 仍按 agent 目录 `last_access_time` + `.muad/.draft-activity` 保护。

### 3.6 接口设计

#### 形态 C：函数 / 库接口

| 函数签名 | 入参 | 返回 | 错误处理 |
|---------|------|------|---------|
| `RunReadLedger.lookup(key: ReadKey) -> ReadRecord \| None` / `remember(key, version, call_id)` / `mark_visible(call_ids: frozenset[str])` | 资源身份+版本+参数摘要；可见 tool_call_id 集合 | 元数据记录（不含正文） | 无异常；LRU 有界；进程内 |
| `ToolResult` 语义变化（无类型变更） | `read_skill_resource` / `skill_draft read` / `read_workspace_file` | 命中且可见：紧凑 JSON `{path, unchanged:true, same_as_call_id, version}`；不可见：原内容 + `unchanged:true`；版本变化：原内容 | 沿用 `SKILL_RESOURCE_*`/`DRAFT_*`/`COMMON_VALIDATION_ERROR`；不改错误码 |
| `SkillDraftTools.read` 新参数 | `offset_line: int ≥0`（缺省 0）、`limit_lines: int 1..MAX_RESOURCE_PAGE_LINES`（缺省 RESOURCE_PAGE_LINES） | 文本文件：`content` 为分页内容 + `next_offset_line`/`truncated`/`total_lines`/`revision`/`path`/`encoding`/`size`；目录/二进制：原结构 + `revision` | 非法类型/范围沿用 `COMMON_VALIDATION_ERROR`；非文本不强行分页 |
| `SkillDraftService.read`（Console 内部）响应 | 既有参数 | 增加 `revision`（`draft.revision`）与 `type` 原字段；无 DB 字段变化 | 既有 `DRAFT_*` 错误不变 |
| `WorkspaceLayout` 扩展（纯函数） | `private_root(tenant,user,agent)`、`skill_data_dir(...,skill_key)`、`draft_data_dir(...,draft_id)`、`workspace_shell_output_dir(...,execution_id)` | 路径对象（校验 safe component） | 非法组件抛 `ValueError`；不触碰 DB |
| `OutputArtifactWriter.save_registered_file(OutputFile, *, relative_path, media_type, kind, metadata)`（替代表达，内部可保留名字） | `OutputFile.path/size/checksum` + 身份 metadata | artifact_id | `ARTIFACT_WRITE_FAILED`/超限/冲突沿用既有码；不读全文件入内存 |

#### 形态 A：HTTP API（无新增/变更对外 API）

内部/既有契约变化仅：

- `GET /internal/skills/drafts/{id}/files`（Console 内部）响应增加 `revision` 字段（additive；旧调用方忽略未知字段；本次无兼容层设计，内部调用方同步使用）。
- 其余 HTTP API（Run/交付/导出/Task artifact）契约不变；导出包 `report.json` 新增压缩统计字段为 additive。

#### 契约兼容与演进

| 契约 | 变化 | 旧调用方 / 旧版本如何兼容 | 迁移 / 回滚路径 |
|------|------|------------------------|----------------|
| `skill_draft read` 工具返回 | 新增分页与 `revision`/`unchanged` 字段 | 模型/调用方读取 JSON，不依赖固定键；新增字段不破坏既有键 | 可逆（去掉字段/回退代码） |
| `reference_payload` | 新增 `read_hint` 同级键 | 写侧/重建侧共用函数同步发布；旧快照重建按原 JSON 文本反序列化无需解析字段 | 同步改 Spec 机检；回滚恢复四键 |
| Console 草稿存储路径 | `skill-drafts/` → `.muad/skill-drafts/` | 无兼容读；部署前一次性迁移 | 反向 `os.rename` 回滚 |
| Skill 数据域 | `data/` → `.muad/skills/<skill_key>/data/` | 无兼容读；旧 `data/` 留给用户工作区，人工迁移长期数据 | 保留旧目录（不删除）便于人工恢复 |
| Runtime workspace shell 输出根 | `deliverables/{execution_id}` → `outputs/{execution_id}` | 仅 Runtime 交互式 runner；Worker Task 传入 `deliverables` 保持 Task artifact API `origin=WORKSPACE` 契约；同步改测试/探针 | 恢复常量参数即可 |

### 3.7 质量实现方案

#### 失败与副作用

| 步骤 | 失败/中断后已发生什么 | 可观察结果 | 能否重试（幂等） | 证据是否保留 | 补偿 / 恢复 |
|------|----------------------|-----------|----------------|-------------|------------|
| 读取短路判定 | 仅内存记录，无副作用 | 无异常影响 | 是 | 无 | 无 |
| 草稿读/分页 | 只读 GET 草稿 API | 既有 `DRAFT_*` 错误/参数错误 | 是（只读） | 无写入 | 无 |
| review 无进展计数 | `FailureState` 内存检查点由 Run 持久化（既有） | 第 2 次同 revision 同发现触发 `SKILL_REVIEW_NO_PROGRESS`/NO_PROGRESS | 既有检查点语义 | 既有 failure evidence | 修改草稿 revision 后计数清零（既有逻辑） |
| 数据域目录创建 | 在 agent 目录内 `mkdir`；失败可能留下空目录 | `WORKSPACE_UNAVAILABLE`/`ValueError` | 是（幂等 mkdir） | 无业务数据 | 重试或租约释放 |
| 草稿测试数据 reset | 删除本草稿 `drafts/<draft_id>/data` 后重建；中途失败可能删了一半 | `DRAFT_*`/`WORKSPACE_UNAVAILABLE` | 重试幂等（清空重建） | 测试数据非审计证据 | 重新 `reset_data=true`；不影响正式数据/其他草稿 |
| 输出登记流式暂存 | `.staging/.tmp-*` 可能残留（复制中断/超限/校验失败） | 既有 `OutputArtifactError` 错误码；不产生 artifact 行/最终键 | 是（重新登记） | 失败错误日志/指标 | 本次立刻 `discard_staged`；进程崩溃由既有 `cleanup_staged` 定期清理（`main.py:395`） |
| 输出发布（`os.link` to storage_key） | 目标键已存在：若内容一致复用；否则冲突 | `FileExistsError`/`ARTIFACT_VERSION_CONFLICT` 语义保持 | 是（幂等键） | 已有文件不可变 | 删除本次临时；不覆盖已有 |
| 输出落行提交 | 提交确认丢失/取消：文件已发布、行可能已提交或未提交 | 沿用 `verify_artifacts_committed` 判定；未提交则清理已发布文件，已提交保留 | 是（重复登记查重复用原行） | `output_artifact_commit_unverified` 告警/证据 | 既有 `_resolve_registration_commit_failure` 逻辑迁移到新流程，保持单测不变量 |
| `save(bytes)` / `append_artifact` 文件 IO | 移入 `to_thread`；失败不落行（save 先写文件再提 row；失败清理既有） | 既有 `ARTIFACT_WRITE_FAILED` | 是（新 artifact/追加版本） | 既有 | 既有清理逻辑 |
| 文件迁移 | 逐 agent 目录 `os.rename`；中断可能部分完成 | 迁移脚本输出逐目录状态；冲突报错不覆盖 | 幂等（已迁跳过、两边都存在则报错） | 脚本日志 | 反向 rename；迁移前备份/预检 |

#### 并发与一致性

| 边界（await / 事务 / 锁） | 期间什么可能变化 | 防护方式（版本校验 / 所有权 / 防重 / 旧 owner 失效） |
|--------------------------|----------------|---------------------------------------------------|
| 读取短路判定与工具执行之间 | 草稿 revision 可能被其他调用推进；文件可能被改 | 短路前用上次记录版本；若可见性/版本不确定（如 revision 已变）走正常读取；`skill_draft read` 响应带当前 revision，版本变化重置记录 |
| `RunReadLedger` 多工具并发读取 | 同 Run 工具可能并行（PARALLEL_READ 仅读工具；execute 默认 SERIAL） | Ledger 只做原子 dict 更新（单事件循环）或 `asyncio.Lock`；记录以最新版本为准 |
| 输出登记同路径同 checksum 并发 | 两个工具/入口同时登记同一文件 | 先查重（既有 `find_registered`/`_registered_id_in`）+ 短事务唯一表达式索引 `ON CONFLICT` 回读胜者；重复方清理自己的 staged/已发布文件；保留既有 `attempt.duplicate` 语义 |
| 输出登记查重与文件复制之间 | 文件被 Skill/用户改写（TOCTOU） | 流式 `stage_stream` 按 `OutputFile.size/checksum` 校验，不一致即失败，不发布 |
| 草稿读与写入/应用变更 | 读取期间草稿 revision 变化 | Console `read` 返回 `revision`；分页响应携带该次 revision；下一页重新读取时版本变化自然显示新内容（不做跨请求快照） |
| 同 Skill 并发写入数据域 | 两个执行写同名文件 | 跨 Skill 由目录隔离；同 Skill 按 Skill 原子写约定（临时文件 + `os.replace`）；平台不提供长时锁（D-04，已知限制/技术债） |
| 数据域目录与 workspace TTL 清理 | Worker maintenance 删除 agent 目录时新执行正在启动 | 既有 `WorkspaceStore.acquire` 租约 + `_active_lease` 防删；数据域在租约下创建；`.muad/.draft-activity` 保活草稿 |
| Console 草稿存储与 Runtime 草稿测试 | 测试占用/删除并发 | 既有 Console 占用 token + revision CAS + draft test occupancy 不变；路径迁移不改变锁语义 |
| `cleanup_staged` 与正在复制的 staged 文件 | 清理可能删除 mtime 过期文件 | 既有宽限期（`older_than_sec`）只删非活跃；新增登记流程写 `.staging` 与既有清理一致 |

#### 性能设计

| 指标ID | 热点路径 | 目标值 | 实现方案（含被放弃的较慢方案） |
|--------|---------|-------|------------------------------|
| NFR-PERF-02/03/04 | `SkillOutputArtifactRegistrar.register` 16MiB 输出 | 峰值内存 O(1MiB chunk)、≤2×SHA-256、复制 off-loop、事务不含复制 | `stage_stream` 流式暂存（1 读+1 hash+1 写临时）→ `publish_staged` 硬链接；行复用 `OutputFile.checksum/size`；先前查重避免重复读；对比现状 3×hash+整文件 bytes+事件循环同步写+事务内写文件；放弃：仅去 `_row` 哈希但仍整文件读入、或只校验 size（破坏 TOCTOU） |
| NFR-PERF-05 | 重复读取（同资源同版本） | 可见时 0 文件 IO/HTTP；不可见时仅正常读取 | `RunReadLedger` 内存查找 O(1)，无 DB/磁盘；对比现状每次重新取/读并占上下文 |
| NFR-PERF-06 | 数据域解析与挂载 | 无额外 DB IO；每次执行挂载项 O(1) | 纯函数路径计算；复用现有 workspace 租约/配额/TTL；SandboxSpec 增加 tmpfs 目标不增加文件读写；对比方案新表 scope 会多写 DB |
| NFR-PERF-07 | 冷 85 指标（Skill 需求） | ≤2 分钟（待实测） | Skill 脚本受控并发 4–8 + 重试，不缓存情报结果；对比串行 813s；需先探测限流 |

#### 可靠性设计

| 风险ID | 失效模式 | 影响 | 应对措施 | 验证场景 |
|--------|---------|------|---------|---------|
| RISK-01 | 读取短路在结果已被裁剪时不给内容导致模型无法继续 | 任务失败/循环 | 可见性判断 + 不可见返回内容；单测覆盖两分支 | E-03、S-02 |
| RISK-02 | `.muad` 隐藏失败或路径逃逸导致数据泄露 | 跨 Skill/草稿数据泄露 | bwrap `--tmpfs` + 仅精确 bind 自身目录 + 路径校验；测试 bwrap argv/真实沙箱 | S-05、E-06 |
| RISK-03 | 草稿存储目录迁移错误导致用户草稿不可见/丢失 | 用户草稿数据丢失 | 迁移预检、幂等 `os.rename`、冲突不覆盖、停服窗口、回滚 rename；迁移日志 | B-02（人工/运维脚本） |
| RISK-04 | 同 Skill 并发共享数据域互相覆盖 | Skill 数据损坏 | 文档/提示约定原子写；跨 Skill 隔离；如发生真实冲突再立分布式锁需求 | S-06（跨 Skill）、未决问题 Q-01 |
| RISK-05 | 输出登记流式改造破坏提交/去重/清理语义 | 重复 artifact 行或丢文件 | 复用现有 `verify_artifacts_committed` 逻辑与 `test_artifact_output_registration.py` 全部场景迁移验证；新增 staged 清理用例 | E-01/E-02/S-11 |
| RISK-06 | 共享 RWX PVC 吞吐/IOPS 饱和 | 大输出登记慢/超时 | 流式消除应用内放大；上线前实测 16MiB×并发基线；容量方案另评估 | 人工压测（验证环境假设） |
| RISK-07 | Spec 修订遗漏导致机检失败/口径漂移 | 门禁阻塞或旧规范误判 | 同一 TASK 更新 `harness-skill`、`harness-secret`、相关 docs 与机检测试 | Spec Compliance Matrix / 回归测试 |

#### 安全性设计

| 指标ID | 验收标准 | 实现方案 |
|--------|---------|---------|
| NFR-SEC-01 | 平台凭据禁止面不变；Skill 业务密钥上传/读取不限制 | 不改凭据解析/审计脱敏；修订 `secret/harness-secret#RULE-001` 范围；测试验证 Skill 配置文件原样保存/读取/执行 |
| NFR-SEC-02 | 沙箱只挂自身数据域；拒绝 symlink/穿越 | `SandboxSpec` 严格路径校验；`_safe_component` 校验 skill_key/draft_id；`bwrap --tmpfs /workspace/.muad`；调用既有 `resolve_workspace_path`/`_validated_output_root`/`assert_no_symlink_chain` 校验 |

#### 可观测性设计

| 场景 | 实现方案 |
|------|---------|
| 导出脱敏与统计 | `_DIAGNOSTIC_TOKEN_KEYS` 增加 `history_budget_tokens`；`execution_export_view` 汇总 `compaction_budget_with_groups/marker_only/degraded_events/summary_fired`（从既有 timeline 事件派生，不新增 DB 写） |
| 输出登记 | 复用现有 `ARTIFACT_BYTES_METRIC`/日志；新增 warning 记录 staged 清理/校验失败（不记正文）；不新增表/事件 |
| 数据域 | 复用 workspace quota/usage 指标；错误日志带 scope kind/key（非用户敏感内容）；不新增 DB 写入 |
| 读取短路 | 可选进程内计数/日志 `read_short_circuited`（日志级别 debug/info，不落 DB）用于验证效果；不作为新指标框架 |

### 3.8 Skill 侧改造边界（FEAT-02/03，`incident-auto-response` Skill 需求承接）

> 本地无该 Skill 独立源码（仅历史 Run 导出中的内容），按 Q4 默认从 Console 草稿/导出包获取源码后作为独立需求/TASK 实施；本设计的平台侧只约定边界与不变量，不改 Skill 业务筛选/遏制/推送规则。

| 项 | 设计落点（Skill 源码） | 约束 / 验证 |
|----|------------------------|-------------|
| 85 指标受控并发（FEAT-02） | `scripts/intel_query.py`：保留现有 token 获取/复用、重试、12004 与失败统计；对独立指标使用有界线程池并发（默认 4–8，可配置环境变量，先探测接口限流），单条失败重试不改变结果 JSON 契约；**不缓存情报结果** | 场景 S-10/B-04；不新增平台事件/表；并发度/目标耗时以实测确认 |
| ETA 与配置读取 | `scripts/run.py` / `intel_query.py`：按“未缓存指标数 × 单条实测耗时”输出 ETA 依据；配置从 Skill 自带 `config/ti_source.json`（包/草稿/`SKILL_DATA_DIR`）读取，缺失/错误显式报错 | 场景 S-08/S-10/E-07；平台 FEAT-05 允许密钥上传/读取不拦截 |
| 指令遵循（FEAT-03） | `SKILL.md` 增加明确规则：用户问“为什么/先别执行/只解释”时不得调用 `execute`/全量脚本；`/stop` 后不自动恢复全量；长任务先报 ETA 依据；批量编辑并给出阶段结果 | 场景 S-10/S-12/E-05；人工场景 + 固定提示词回归，不做平台 NL 引擎拦截 |
| 取消事实 | 平台在下一 Run 上下文写入 `CANCELLED` 工具事实与“用户已停止，未明确要求不自动恢复”说明（FEAT-03 轻量项，Runtime 侧实现） | 场景 S-12/E-05；不新增进度框架/表 |

**对齐方案（本设计不包含，仅在 Skill 需求中实施）**：`incident-auto-response` 单 Skill 内嵌事件→情报→计划脚本；不依赖其他草稿文件；清理无用 probe/草稿需用户确认（P-26）。

---

## 4. 部署与运维

### 4.1 部署架构

| 环境 | 配置 | 实例数 | 用途 |
|------|------|--------|------|
| dev | 现有 docker-compose/bwrap 测试镜像；`WORKSPACE_ROOT` 临时目录 | 1 | 开发/单测；dev-unsafe 仅开发显式模式 |
| prod | 现有四个部署单元；无新组件/新 PVC/新表 | 现有副本数 | 滚动发布需配合文件迁移窗口 |

**迁移顺序（生产）**：
1. 停止或排空 Console（写草稿）、Agent Runtime、Agent Worker（确认无活跃草稿测试/任务）或进入维护窗口；
2. 运行一次性幂等迁移脚本（`muad-console-admin`/独立运维脚本，调用 `muad_common.workspaces` 同一个路径 helper）：预检每个 `<tenant>/<user>/<agent>` 的 `skill-drafts`/`draft-tests`/`.draft-activity`，执行 rename 到 `.muad/...`，输出逐目录报告；冲突（源与目标同时存在）默认 fail 不覆盖；
3. 部署新版本（Console/Runtime/Worker 同版本，避免旧进程写旧路径）；
4. 冒烟：创建/测试草稿数据、执行正式 Skill、检查 workspace shell 看不到 `.muad`、导出含可核验预算；
5. 旧 `data/` 保留为用户工作区数据；运维按确认清单人工迁移长期数据（如 `companies`）到 `.muad/skills/<skill_key>/data`。

### 4.2 发布与回滚

| 阶段 | 范围 | 持续 | 进入条件 | 回滚条件 |
|------|------|------|---------|---------|
| 迁移预检 | 全部 agent 目录 | 一次性 | 停写/维护窗口 | 预检冲突未解决不进下一阶段 |
| 灰度 | 单租户/测试 workspace | 验证通过 | 迁移脚本通过 + 单测/验收 | 任一数据域隔离/输出登记/草稿读取失败即回滚 |
| 全量 | 全部 | — | 灰度通过 + PVC 吞吐基线记录 | 同回滚 |

**回滚步骤**：停服务；反向 rename `.muad/skill-drafts`→`skill-drafts`、`.muad/drafts/<id>/data`→`draft-tests/<id>/data`、`.muad/.draft-activity`→根；新版本期间写入的 `.muad/skills` 数据备份后保留；回退镜像与配置；验证草稿可读。

### 4.3 监控告警

| 指标 | 阈值 | 级别 | 处理 SLA |
|------|------|------|---------|
| 输出登记失败/校验冲突（新增日志计数按既有指标口径） | 突增（由现有日志/指标观察，不新增表） | P2 | 下一个工作日 |
| staged 清理残留超过宽限期 | 由 `cleanup_staged` 计数（既有）观察 | P2 | 下一个工作日 |
| NFS 吞吐/IOPS 基线 | 上线前实测记录，不设固定阈值（无实测不编造） | 运维评估 | 发布前 |

### 4.4 数据迁移

| 阶段 | 操作 | 验证方法 |
|------|------|---------|
| 1 | 预检旧路径/目标路径、符号链接、冲突、权限 | 脚本 dry-run 报告 |
| 2 | rename `skill-drafts`、`draft-tests/*/data`、`.draft-activity` 到 `.muad` | `ls`/迁移报告；Console 读草稿、草稿测试数据保留 |
| 3 | 旧 `data/` 保留；人工迁移约定文件（如 `companies`）到技能域 | 抽样 Skill 读取其数据；旧文件不参与新路径 |
| 4 | 清理/保留策略记录 | 发布 checklist |

---

## 5. 风险与依赖

### 5.1 项目依赖

| 依赖模块/团队 | 依赖内容 | 状态 | 风险等级 |
|-------------|---------|------|---------|
| Console 草稿 API/Store | `revision` additive 字段、`.muad/skill-drafts` 路径迁移 | 待实现 | 高 |
| Agent Core Workspace/Sandbox | `WorkspaceLayout` 路径 helper、`SandboxSpec.tmpfs_targets`、bwrap | 待实现 | 高 |
| Agent Runtime 输出链 | `OutputArtifactWriter` 流式方法、`FinalMediaRegistrar`、导出脱敏 | 待实现 | 中 |
| Console 导出 | `history_budget_tokens` 白名单与 summary 统计 | 待实现 | 低 |
| `incident-auto-response` 源码 | 从 Console 草稿/导出包获取后实施 Skill 并发/ETA/提示词 | 未获取 | 中 |
| 运维/基础设施 | 生产两块 RWX PVC 吞吐实测与迁移窗口 | 待安排 | 中 |

### 5.2 风险识别

| 风险ID | 类型 | 描述 | 概率 | 影响 | 应对措施 | 验证场景 |
|--------|------|------|------|------|---------|---------|
| RISK-01 | 功能 | 读取可见性判断错误导致丢内容或短路失效 | 中 | 高 | Ledger 可见集合来自 executor 渲染消息；不可见分支必返内容；单测两分支 | E-03/S-02 |
| RISK-02 | 安全/隔离 | `.muad` 暴露或 symlink 逃逸 | 低 | 高 | tmpfs 隐藏 + 仅 bind 自身目录 + 路径校验；真实沙箱测试 | S-05/E-06 |
| RISK-03 | 数据 | 草稿目录迁移失败/旧数据不可见 | 中 | 高 | 幂等 rename + 预检冲突 fail + 停写窗口 + 回滚步骤 | B-02 |
| RISK-04 | 一致性 | 同 Skill 并发覆盖数据 | 中 | 中 | 文档原子写约定；如发生真实冲突再加锁独立需求 | S-06/未决 Q-01 |
| RISK-05 | 可靠性 | 输出登记流式化改变提交/去重/清理行为 | 中 | 高 | 复用既有 verify/清理语义 + 迁移全部现有测试 + 新增 staged/取消用例 | E-01/E-02/S-11 |
| RISK-06 | 性能 | 共享 PVC 吞吐成为真瓶颈 | 中 | 中 | 上线前实测；流式消除应用内放大；部署方案另评估 | 压测基线 |
| RISK-07 | 合规/规范 | 规范范围修订遗漏/机检误伤 | 中 | 中 | 同步修改 Spec 与机检测试；`harness-skill`/`harness-secret` Delta | 回归/Code review |
| RISK-08 | 行为 | 模型指令遵循无法 100% 保证（FEAT-03） | 高 | 中 | 人工场景 + 固定提示词回归，不做引擎级拦截 | S-10/S-12 人工 |

### 5.3 未决问题

| 问题 | 是否阻塞实现 | Owner | 确认方式 |
|------|------------|-------|---------|
| Q-01 同 Skill 并发共享数据域、以原子写约定约束而不加分布式锁（D-04）是否接受？ | 否（按 D-04 默认实现，PRD 验收已注明协作约定） | 产品/架构 | 设计评审确认；如需强串行另立需求 |
| Q-02 旧 `<agent_root>/data` 中哪些文件需人工迁入技能域（默认只迁 `companies` 类长期数据，cache/logs 丢弃）？ | 否（迁移前人工确认） | 运维/用户 | 发布 checklist |
| Q-03 `incident-auto-response` 草稿源码如何导出交付（Console 导出包/草稿复制）？ | 是（仅阻塞 FEAT-02/03 Skill 实施） | 用户/产品 | 提供草稿导出包或确认从 Console 拉取 |
| Q-04 16MiB×并发共享 PVC 吞吐基线由谁在何环境实测？ | 否（不阻塞代码，阻塞容量承诺） | 运维 | 上线前压测记录 |
| Q-05 是否需要在“新 Run 生效”设置页文案与 Agent 详情展示 effective budget（P-22 UI 小改）一并做？ | 否 | 产品 | 可另开前端小任务 |

---

## 6. 需求追溯矩阵

| 用户故事 | 功能ID | 接口ID | 场景ID | 测试层级 | 执行方式 | 负责 TASK | 状态 |
|---------|--------|--------|--------|---------|---------|----------|------|
| US-03 | FEAT-01 | 函数库接口 / `skill_draft read` 工具 | S-02、S-03、S-04 | integration | automated + manual | 待 plan | 待实现 |
| US-03 | FEAT-01 | `reference_payload` | S-03、B-01 | unit/contract | automated | 待 plan | 待实现 |
| US-04 | FEAT-04 | `WorkspaceLayout` 纯函数 / bwrap agents | S-05、S-06、E-06、B-02 | integration + acceptance | automated + manual | 待 plan | 待实现 |
| US-05 | FEAT-05 | `skill_draft write/read` 工具 | S-08、E-07 | integration | automated + manual | 待 plan | 待实现 |
| US-06 | FEAT-06 | 导出报告字段 | S-07、S-11、B-03 | contract/integration | automated | 待 plan | 待实现 |
| US-06 | FEAT-07 | `OutputArtifactWriter` 流式方法 | S-01、S-11、E-01、E-02 | unit/integration | automated | 待 plan | 待实现 |
| US-01 | FEAT-02 | Skill 脚本（外部草稿） | S-10、B-04 | manual | manual（Skill 需求） | 待 Skill 需求 | 待实现 |
| US-01/02 | FEAT-03 | Skill `SKILL.md` + 取消事实 | S-10、S-12、E-05 | manual + integration | manual/automated | 待 plan/Skill 需求 | 待实现 |
| US-02 | FEAT-01/03 | 既有取消链路 | S-12、E-05 | integration | automated + manual | 待 plan | 待实现 |
| US-04 | FEAT-04 | Runtime workspace shell 输出根 | S-09 | integration | automated | 待 plan | 待实现 |

**不变量/失败分支落点补充**：INV-01→S-05/E-06；INV-02→S-02/E-03；INV-03→E-01；INV-04→S-11/E-02；INV-05→S-05/E-06；INV-06→NFR-DBIO-01 单测/代码审查；INV-07→S-08；失败副作用 §3.7 各步骤→E-01/E-02/E-03/E-04/E-05/E-07/B-02。

---

## Spec Compliance Matrix

| Spec/Rule | 设计影响 | 设计落点 | 验收场景 | 状态/N/A 理由 |
|-----------|---------|---------|---------|----------------|
| `artifact/harness-skill#RULE-001` | 输出登记仍走不可变 `os.link` 发布；复用 `stage_stream/publish_staged`（既有 `.staging` 清理），不新增第二套发布原语 | §3.2 D-05、§3.7 失败矩阵 | E-01/E-02/S-11 | applied |
| `artifact/harness-skill#RULE-004` | 不改 Skill 包与 invocation contract；Skill 数据域与包分离 | §3.5 目录布局 | S-05 | applied |
| `artifact/harness-skill#RULE-008` | 输出完整性/校验和/截断预览语义保持；登记仍校验 checksum/size | §3.2 D-05、INV-03 | E-01/S-01 | applied |
| `artifact/harness-skill#RULE-015` | `skill_draft read` 分页复用 `RESOURCE_PAGE_LINES/BYTES/MAX_RESOURCE_PAGE_LINES`；二进制不按文本分页 | §3.6 函数接口 | S-03/E-04 | applied（新增分页需 Spec Delta） |
| `artifact/harness-skill#RULE-019` | 不改 stdout/stderr 结果契约；Skill 侧改造不加进度污染 | §2.4 非范围、FEAT-02/03 边界 | S-10/B-04 | applied |
| `artifact/harness-skill` 草稿测试数据隔离约定 | 路径迁入 `.muad/drafts/<draft_id>/data`，草稿测试只挂自身数据；workspace/skill 不暴露私有域；规范需按统一数据域修订 | §3.5 目录布局、D-03 | S-05/S-06/E-06/B-02 | applied（Spec Delta 见任务） |
| `artifact/harness-skill` 工具结果外置约定 | `reference_payload` 四键 artifact 不变，新增确定性 `read_hint`；写/重建共用函数；需同步该约定与机检 | §3.6 契约演进、D-02 | S-03/B-01 | applied（Spec Delta） |
| `snapshot/harness-snapshot#RULE-001` | 压缩降级仍可见记录；不改外置失败回滚语义 | §3.7 失败矩阵 | S-07/B-03 | applied |
| `snapshot/harness-snapshot#RULE-003`、`RULE-005` | 不改工具完成/失败/检查点恢复控制判定；输出登记不改变工具 outcome；review 复用失败状态机 | §3.7 并发/失败表、FEAT-01 review | S-04/E-01/E-02 | applied |
| `snapshot/harness-snapshot#RULE-004` | 不改预算冻结/装配/裁剪；导出仅修脱敏与统计展示；不调整预算值 | §2.4、D-08 | S-07/B-03 | applied |
| `snapshot/harness-snapshot#RULE-009` | 不改工具事件 v2 契约；assistant.turn 保持既有参数存储（Skill 业务密钥不新增限制） | §2.4、D-07 | S-08 | applied |
| `secret/harness-secret#RULE-001` | 范围修订：仅平台 Owner 凭据（模型/Bot/MCP/用户共享凭据）；Skill 自带业务配置/密钥允许上传/保存/读取，不拦截/不脱敏；同步 canary 范围 | §3.2 D-07、§3.7 安全 | S-08/E-07 | applied（Spec Delta 见任务） |
| `test/harness-test#RULE-test-001` | 关键流程用自动化 unit/integration/契约覆盖；人工场景按 scenarios.md，不写 E2E 代码 | §2.5.4、§6 追溯矩阵 | 全部 | applied |
| `api/harness-api#RULE-001`、错误码封套 | 无新增/变更对外 HTTP API；Console 内部 draft read 仅 additive `revision` 字段，错误码沿用 | §3.6 接口 | S-02/S-03/E-04 | applied |

---

## 附录：术语表

| 术语 | 定义 |
|------|------|
| DataScope / 数据域 | 一次执行可读写的持久数据目录作用域：正式 Skill 按 `skill_key`、草稿测试按 `draft_id`、workspace shell 为用户工作区 |
| `.muad` | agent workspace 根下的隐藏私有根，承载 skill-drafts、草稿测试数据、技能数据与草稿活动标记 |
| RunReadLedger | Run 级内存读取版本账本，只存资源身份/版本/tool_call_id，不缓存正文、不落库 |
| `stage_stream` / `publish_staged` | 现有 Artifact Store 的流式暂存与原子硬链接发布原语（`.staging` 目录） |
| `SKILL_DATA_DIR` / `SKILL_OUTPUT_DIR` | Skill 运行数据目录 / 本次执行输出目录 |
| FEAT / US / RULE / RISK | 功能项 / 用户故事 / 规则约束 / 风险项 |

---

*文档结束*
