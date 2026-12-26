---
design_template: full
---

# Agent 执行有效性、输出链路性能与 Runtime 长程 IO · 后端设计

> **文档编号**：MOD-ARE-001
> **文档版本**：v0.8
> **创建日期**：2026-12-23
> **文档状态**：设计评审中
> **需求**：[PRD v0.14](agent-run-effectiveness.prd.md) · **复核**：[代码复核](agent-run-effectiveness.review.md) · **基线**：[本地复现基线](agent-run-effectiveness.baseline.md)

**评审边界说明**：需求基线为 PRD v0.14（已移除 A04/A05/A06/A07/A11/A12、FEAT-13、FEAT-20/22、S01–S03）。本设计只覆盖保留交付项：A01–A03、A08–A10、A13、I01–I07、C01–C04、FEAT-15、FEAT-16、FEAT-17/18（并入 I 项）、FEAT-19、FEAT-21，以及 V01–V03 的验证口径。A11/FEAT-13 因 `fit_history` 仅在无 dropped/degraded 且 `earlier_records == 0` 时无裁剪，而 `compact_plan_layered` 已在该情形提前返回，“无损才跳过”在触发 summary 的场景不可达；按不引入功能损失/缺陷原则移出交付清单，转背景/后续独立需求。

**设计约束（对应 PRD v0.14）**：最简最优设计，优先封装与复用；不做兼容层/双写/过渡适配，被替代实现直接删除；改动不引发无关行为；降低数据库 IO 与往返且性能不降；规范阻塞最优设计时通过 Spec Delta 修订。

---

## 1. 文档控制

### 1.1 责任人

| 角色 | 姓名 | 职责范围 |
|------|------|---------|
| 产品经理 | 待定 | 需求边界、A08 文案/可见性与 OQ 确认 |
| 开发负责人 | 待定 | 方案与实现 |
| 测试负责人 | 待定 | 回归、容量基线、场景验证 |

### 1.2 修订历史

| 版本 | 日期 | 作者 | 变更描述 |
|------|------|------|---------|
| v0.1 | 2026-12-23 | — | 初始设计，覆盖 PRD v0.9 保留项 |
| v0.2 | 2026-12-23 | — | 按设计复核修订 FEAT-15/I02/A11/A08/A13/I05/I06/FEAT-19/A09/A10 与场景 |
| v0.3 | 2026-12-23 | — | 按最终确认修订：A09 Runtime/Worker 统一共享文档抽取与依赖；A11 增加无功能损失/缺陷门禁；同步场景与测试 |
| v0.4 | 2026-12-23 | — | A11/FEAT-13 移出交付清单（`fit_history` 无损跳过门禁与现有早返回路径冲突，转背景）；A09 明确依赖单一来源、函数内延迟导入、常量/归档/缓存 helper 迁移、`search_attachment` 共用及 Worker 解析并发/线程约束；同步场景与测试 |
| v0.5 | 2026-12-23 | — | 修正 RULE-08 场景引用为 S-14–S-16；A09 解析并发写死为共享包进程级专用有界线程池执行器（固定常量、不新增平台配置）并纳入测试锁定；同步 PRD v0.13 |
| v0.6 | 2026-12-23 | — | 任务拆分复核：A13 编辑读取锁定既有 `GET /api/v1/model-credentials/{credential_id}?include_secret=true`（不新增专用端点）；A09 指标经宿主回调记录；I01 补 Worker Task 产物登记路径；FEAT-16 预编译指标经宿主回调；同步 PRD v0.14 |
| v0.7 | 2026-12-25 | — | [联合整改](agent-run-effectiveness.remediation.md) R01–R12 与 PERF，补执行权、整轮恢复、资源上界和失败验收 |
| v0.8 | 2026-12-25 | — | V02 真实企微复测 F-01，补充首个媒体帧等待、取件期限与独立消息边界，待评审 |

---

## 2. 需求分析

### 2.1 需求概述

| 项目 | 内容 |
|------|------|
| 模块名称 | Agent 执行有效性与长程 IO 容量优化 |
| 需求类型 | Bug 修复 + 性能优化 + 契约/文档收敛 |
| 业务背景 | 生产 Run 暴露工具错误与草稿 revision 体验问题；长程 IO Skill 等待占槽、启动/登记开销大；自建 Skill 官方契约示例不一致且发布包漂移 |
| 核心目标 | 只在有实证的确定性问题上做最小修复，统一重复实现，降低输出/租约路径 CPU/IO/DB 成本，保持行为与安全边界不退化 |

### 2.2 痛点与价值

- 输出登记双读双哈希（16 MiB 基线 2.0× 哈希）、离线发布 1.0× 内存、append 2.0× 内存（见 baseline）。
- 同步长 IO Skill 占满 `ExecutionSupervisor` 槽（FEAT-15）；每次执行重复编译/启动（FEAT-16）；每 Run 独立取消 hint/续租与 Worker 心跳随 N 线性增长（FEAT-19）。
- A09 两套附件读取实现漂移；C01–C04 官方正例 `{"ok":false}` 无法被 Runtime 提取错误码；已发布 ZIP 与源码不一致。

### 2.3 功能方案

| ID | 功能/问题 | 设计落点 |
|---|---|---|
| A01 | 工具参数错误缺合法示例 | 3.3.1 `schema_problem` 统一补充合法范围/示例；不放宽 schema |
| A02 | 草稿 revision 缺失/非法报错误导 | 3.3.1 共用 `_resolve_expected_revision` 区分缺失与非法 |
| A03 | `SKILL_INVOCATION_INVALID` 缺 hint/责任归属 | 3.3.1 `failure_hint` 复用 schedule 特判模式 |
| A08 | 生效范围中英文文案 + Agent 详情配置可见性（后端补 `sanitize_payload`）+ partial 审计 | 3.3.5、前端设计；partial 不改名；API 响应脱敏为行为变更 |
| A09 | `read_attachment`/`view_image` 双实现 | 3.3.2 收敛到 `packages/agent-tools/.../shared/attachments.py`；Runtime/Worker 共用共享文档抽取器与依赖，能力一致 |
| A10 | 200 行固定分页拆碎中等文件 | 3.3.3 默认页由 `RESOURCE_PAGE_BYTES` 主导、默认 limit_lines 放宽到上限 |
| I01–I07 | 输出链路测量/去重哈希/复制/并发/内存/共享存储 | 3.3.4、3.4.3、3.7；I02 默认保留流式双检 |
| C01–C04 | 系统 Skill 契约、Review 规则、示例对齐、包重建 | 3.3.6 |
| FEAT-15 | 长执行 Sync Skill 等待释槽且同轮续跑（短 Sync 保持 inline） | 3.4.4、3.5.2；先评估 Worker JOIN 并说明拒绝理由 |
| FEAT-16 | 子进程启动成本与启动风暴 | 3.3.7 pyc 只读预编译 |
| FEAT-17/18 | 长 IO 流式/IO 放大 | 并入 I01–I06，不另造实现（PRD §4.2 主表） |
| FEAT-19 | 每槽取消探测/续租/Worker 心跳批量化 | 3.3.8 进程级 tick 批处理 |
| FEAT-21 | 容量 harness 与观测 | 3.7.3 |
| V01–V03 | 目标环境/渠道/发布验证 | 4.1、5.3；不新增代码，仅验证与记录 |
| A13 | 模型凭据编辑回显 | 3.3.10、前端设计；ADMIN 受控编辑出口 + Spec Delta |

#### 2.3.2 字段约束 [按需]

N/A：不新增对外 API 字段；持久化变更见 3.5.2；前端只读展示复用既有 `AgentDetail.runtime_config`。

### 2.4 范围与边界

| 类别 | 内容 |
|---|---|
| **范围** | 上表保留交付项（含 A13 模型编辑回显）；仅局部修改现有模块与系统 Skill 内容，不新建部署单元以外的服务 |
| **非范围** | A04/A05/A06/A07/A11/A12、FEAT-13、FEAT-20/22、S01–S03、agent-tools 整包搬迁、其它同名工具统一、存储架构迁移、模型池/DB 池调优、I02 单遍方案默认交付、全量 Sync 持久等待；`ContextPlan`/零工具 summary 跳过转后续独立需求 |
| **前置假设** | 保留 1C/2Gi 容量口径；本地基线为 APFS，目标 NFS 需 V01 复测；OQ-01/02/03/05 按 PRD 排期确认；OQ-04 已按 §3.4.4/§3.5.2 定案；OQ-06 随 A11 转后续独立需求，不阻塞本需求 |
| **有意妥协** | 若 I02 单遍方案无法同时证明“内容一致 + 收集后同大小改写仍拒绝 + 重复命中无新复制”，保留双检并记录指标（PRD I02 条件）；A09 共享文档抽取使 Worker 增加解析依赖/镜像体积，按现有读取/解析上限与线程/租约约束控制（两宿主功能一致） |

### 2.5 验收条件

#### 2.5.1 业务规则与约束

| ID | 类型 | 描述 | 验证场景 |
|---|---|---|---|
| RULE-01 | 工具契约 | 非法参数错误须含字段、范围与最小合法示例；有效输入不误拒 | S-01、E-01 |
| RULE-02 | 草稿 CAS | `expected_revision` 缺失与非法分开提示；合法写保留 CAS 拒绝陈旧版本 | S-02、E-02 |
| RULE-03 | 失败提示 | 契约缺失归包/契约责任，给出可执行下一步与 `action_owner` | S-03、E-03 |
| RULE-04 | 附件工具 | `read_attachment`/`view_image` 仅一套共享实现；文本/图片/文档抽取/错误一致，Runtime/Worker 共用共享抽取器与限额 | S-05、S-25、E-05、B-01 |
| RULE-05 | 分页 | 默认页由字节/行双上限约束，中等文件尽量单页，超长仍分页可续读 | S-06、E-06 |
| RULE-06 | 输出完整性 | 默认流式双检（1 MiB）并记录双哈希指标；单遍需另行证明后才议 | S-09、E-08 |
| RULE-07 | 内存有界 | 离线发布/append 内存不随文件大小线性增长（有界 chunk） | S-10、S-11 |
| RULE-08 | Skill 契约 | 失败信封须 `ok=false` + `error{code,message,retryable}`；系统 Skill 示例统一 | S-14–S-16、E-10/E-11 |
| RULE-09 | 版本不可变 | 两个系统包分别升版重建，不覆盖旧版本；旧 Run 冻结 | S-17、E-12 |
| RULE-10 | 等待释槽 | 短 Sync 保持 inline；长执行 Sync 等待不占槽，同一 Run 同一调用同轮恢复，不重复副作用 | S-18、S-27、E-13/E-14、B-02 |
| RULE-11 | 批量化 | 取消/续租/心跳按拍批量，语义与逐执行一致，降级有界 | S-20、E-16 |
| RULE-12 | 安全保持 | 隔离/nofollow/不可变/脱敏/跨 Pod 信任均不退化；A08 详情响应脱敏；A13 Key 仅 ADMIN 编辑回显且不落日志/审计 | S-04、S-09、S-10、S-18、S-26、E-08、E-14、E-18 |

#### 2.5.2 功能验收场景

完整人工场景见 [agent-run-effectiveness.scenarios.md](agent-run-effectiveness.scenarios.md)。

| 场景ID | 设计影响 |
|---|---|
| S-01/E-01 | `schema_problem` 输出示例；不执行非法调用 |
| S-02/E-02 | 草稿 write/submit 的 revision 解析 |
| S-03/E-03 | `failure_hint` 与消息目录 |
| S-04/E-04 | 设置生效范围文案与 Agent 详情配置只读展示（后端 sanitize；空态文案统一“未配置运行参数”） |
| S-05/E-05/B-01/S-25 | 共享附件工具文本/图片/文档抽取/错误一致；Runtime 与 Worker 同能力 |
| S-06/E-06 | 分页/续页边界 |
| S-08–S-13、E-08/E-09 | 输出分段基线、单遍/双检、复制/并发/内存/共享扫描 |
| S-14–S-17、E-10–E-12 | Creator/Review/模板对齐与系统包重建 |
| S-18、S-27、E-13/E-14、B-02 | 长执行等待释槽、短 Sync inline 快路径、取消/跨 Pod 恢复/期限 |
| S-19、E-15 | 预编译与缓存损坏降级 |
| S-20、E-16 | 批量取消/续租/心跳与 Redis 故障 |
| S-21、B-03 | 容量 harness 与回归护栏 |
| S-22–S-24 | V01/V02/V03 运维验收 |
| S-31、B-08、E-28 | V02 同发大附件、普通消息时延、取件失败与重投。见 §3.4.7 |
| S-26、E-18 | A13 模型凭据编辑回显（列表仍 configured、编辑回显、变更才提交、日志/审计无明文） |

#### 2.5.4 验证环境假设

| 维度 | 假设 | 验证方式 / 参数 | 不满足时 |
|---|---|---|---|
| 容量 | 本地隔离栈 1C/2Gi；目标 NFS 多节点待 V01；N 阶梯待 OQ-01 | FEAT-21 harness / K8s cgroup profile | 记录缺失项与 owner，分批次 |
| 硬件 | macOS 本地 / Linux K8s 1C/2Gi | 人工检查 | 同上 |
| 依赖 | PostgreSQL、Redis、真实 Runtime/Worker；企微测试通道 | 隔离库/测试栈 | 记录缺失项，不以 mock 代替 |
| 测试预算 | 定向 unit/integration + 人工场景；全量 CI 归档后运行 | 任务文档声明 | 留未覆盖风险 |

---

## 3. 技术设计

### 3.1 现状与边界

| 领域 | 现状证据（文件/函数） | 约束（Spec） |
|---|---|---|
| 工具校验/提示 | `packages/agent-core/src/muad_agent_core/tools/pipeline.py:schema_problem`；`agent-runtime/.../draft_tools.py:write/submit/_optional_int`；`packages/agent-core/.../failures.py:failure_hint/_schedule_or_gate`；`config/agent-messages.yaml`；`agent-runtime/.../skill_invocation_guard.py` | arch/harness-arch#RULE-003/005/012、artifact/harness-skill#RULE-004/005 |
| 附件工具 | Runtime `application/attachments/tools.py`（`AttachmentToolSet`）与 Worker 共用 `packages/agent-core/.../tools/attachments.py`（`AttachmentReadTools`）双套；`packages/agent-tools` 已有 `ports.py`/`shared/execute.py`/`runtime/exports.py`；`tests/architecture/test_agent_tools_boundaries.py` | artifact/harness-skill#RULE-010、arch#RULE-001 |
| 分页/上下文 | `packages/skill-sdk/src/muad_skill_sdk/skill_resources.py`（`RESOURCE_PAGE_LINES=200`、`line_page_text`/`line_page`）；`skill_tools.read_skill_resource`；`draft_tools.read`；`packages/agent-core/src/muad_agent_core/context/layers.py:compact_plan_layered`；`agent-runtime/.../context_compaction.py` | artifact/harness-skill#RULE-015、snapshot#RULE-001、arch#RULE-008 |
| 输出/存储 | `packages/agent-core/.../skill/contracts.py:collect_outputs/checksum_file`；`packages/artifact-store/.../immutable.py:copy_stream_to_temp`；`nfs.py`；`agent-runtime/.../attachments/output_service.py:save_registered_file/_stage_output_file/_prepare_append_row/_TRUST_REGISTRY/SkillOutputArtifactRegistrar`；`sandboxed.py:_publish_offline`；`orphan_outputs.py` | artifact/harness-skill#RULE-skill-001/RULE-002/014/017/018 |
| 运行/续跑 | `skill_tools.py:_execute/_submit_background`；`run_service.py:ExecutionSupervisor`、`CancelProbeCoordinator`、`_renew_lease_loop`；`async_tools/continuation_service.py:try_wait/claim_continuation/has_ready`；`async_tools/materialization.py:_append_result`（BACKGROUND_RESULT 含 task_id，context_builder 转 USER external_data）；`infrastructure/models/async_tools.py:ToolOperation` 无 owner/epoch/lease 列、`ToolResultInbox` task_id/task_event_seq 非空约束、`ToolResultRequest` 强制 task_id/seq；`worker/agentic_skills.py:_ensure_child_task` CompletionMode.JOIN；`worker/results/dispatcher.py`→`terminal_tasks._enqueue_result`；`worker/service.py:_heartbeat`；`worker/skill_outputs.py`→`TaskArtifactClient.write_from_workspace`→Runtime `task_artifacts.write_task_artifact_from_workspace` | arch#RULE-arch-001/003/006/014、snapshot#RULE-snapshot-001、worker#RULE-worker-001/001/005/009 |
| 系统 Skill | `skills/self-skill-creator/SKILL.md`、`references/session-manager.md`；`skills/_templates/business-skill-python/{SKILL.md,scripts/run.py}`；`skills/self-skill-review/{SKILL.md,references/rules.md,scripts/check.py}`；`skills/package.sh`；Runtime `finalization/render.py:_find_error_envelope` | artifact/harness-skill#RULE-004/006/011/012/015/019/020、secret#RULE-001 |
| 前端/导出/凭据 | `AgentDetailSideSheet.tsx`；`locales/{zh-CN,en-US}.json:1396`；`services/agents.ts:AgentDetail.runtime_config`；后端 `agent_service.py:86 get_agent_detail` 直接返回未脱敏 runtime_config（`agent_snapshot:29` 才用 `sanitize_payload`）；模型凭据 `api/model_resources.py::_item` 只返回 configured、`ModelCredentialPanel.tsx:113` 编辑空值、`services/modelCredentials.ts` 无 api_key；平台凭据 `api/credentials.py` include_secret 模式 | ui/harness-ui、i18n/harness-i18n、frontend/harness-frontend、secret#RULE-secret-001/001 |

### 3.2 方案选型

| 决策 | 放弃的方案 | 理由 |
|---|---|---|
| A09 共享实现落到 `packages/agent-tools/src/muad_agent_tools/shared/attachments.py`，包含唯一 handler、文档抽取、归档读取、文本窗口 helper 与按实例缓存；同步迁入 `archive_reader.py`/`member_paths.py` 及读取/抽取/归档常量（`MAX_READ_BYTES`、`MAX_TEXT_CHARS`、`MAX_TEXT_CACHE_ENTRIES`、压缩包上限等）与 `extract_document`/`render_archive_text`/抽取缓存 helper，Runtime 唯一保留的 `search_attachment` 也调用同一异步抽取/缓存 helper；窄 `AttachmentPort` 只解析归属/读取字节/文本段 | 保留两套、重复常量或做转发层 | 复用现有 agent-tools 边界（架构测试已存在）；删除重复与漂移；无兼容层 |
| A09 统一模型可见行为与能力：文档抽取（PDF/DOCX/XLSX/PPTX/压缩包/文本）、错误码、文案、图片引导由共享模块统一实现；解析库（`pypdf`/`python-docx`/`openpyxl`/`python-pptx`）**只在 `packages/agent-tools/pyproject.toml` 声明**，从 `apps/agent-runtime/pyproject.toml` 移除同名重复依赖，Worker/Runtime 经共享包依赖获得；只在解析函数内延迟 import（禁止模块顶层 import），同步更新旧的 agent-tools-package 依赖边界文档/架构测试；解析在共享包进程级专用有界线程池执行器（懒创建、固定最大工作线程常量，不新增平台设置/ConfigMap）上运行，等待响应工具取消/期限，Worker 持久等待仍受任务租约/期限约束 | 保留 Worker 不支持 DOCX/PDF 的能力边界或双实现；两处重复声明依赖、顶层 import；占默认线程池或引入未登记配置 | 单一依赖来源与能力一致；import/启动不因解析库变慢，Worker 镜像只增必要依赖；专用线程池与固定上限不占默认 `asyncio.to_thread` 池，避免拖慢心跳/IO；沿用现有读取/解析限额与错误映射、按实例缓存 |
| A01 在 `schema_problem` 统一生成合法范围/示例，只由 schema 安全 scalar 约束（enum/type/min/max/default）推导，不读 description、不回显实例值 | 每个工具手写文案、从 description 生成示例、放宽校验 | 一处封装覆盖所有工具；防文案膨胀/敏感内容泄漏 |
| A02 抽 `_resolve_expected_revision` 统一 write/submit/import_package 等需要 revision 的动作策略；delete 整份按 Console 既有契约不强加 revision | 继续 `or resolved` 吞掉缺省路径；逐个局部修 | 消除缺省/非法混淆；避免 import 多一次 `_current_revision` 请求；保留 CAS 与既有删除语义 |
| A03 `failures.py` 独立 `_invocation_hint`（在 `_schedule_or_gate` 的 `SCHEDULE_` 前缀早返回之前调用）处理 `SKILL_INVOCATION_INVALID` | 扩展 SCHEDULE 前缀分支或通用 SKILL_ 兜底 | 复用 CONTRACT_MISSING/REIMPORT + ADMIN 归属模式，不误伤其它 SKILL_* 提示 |
| A10 默认分页改为按 `RESOURCE_PAGE_BYTES` 字节上限主导（默认 `limit_lines = MAX_RESOURCE_PAGE_LINES`），显式 limit_limit 不变 | 固定调 200 行、去掉行上限 | 中等文件一页、超大文件仍受 24KiB+2000 行双上限；一个默认值双宿主共用；不改硬上限 |
| I02 **默认方案 B**：保留流式双检（1 MiB 分块、无整文件内存）+ I01 双哈希指标/限制记录 | 本轮把 staging 提前到 `collect_outputs`（方案 A） | `collect_outputs` 被 Runtime/Worker 共用，Worker 只向 Runtime 交元数据，提前 staging 会产生无法传递的本地暂存、早于 trust 判定、清理责任不清；NFS stat 指纹未证明同大小改写拒绝。方案 A 仅隔离 spike，不进入 collect/Worker 契约，目标 NFS 证明后另议 |
| I03/I04 先测再改：仅证明净收益才启用内核复制/限流；默认路径不变 | 直接替换复制实现或上全局信号量 | 无证据不改；保持校验语义与取消 |
| I05 在 `muad_skill_sdk.path_safety` 新增 `write_stream_at`/`copy_file_into_dir_no_follow` 有界流式 helper（同目录临时文件、fsync、os.replace、nofollow、失败清理），`_publish_offline` 调用 | 继续 `read_bytes()` 或逐块调 `write_bytes_at` | 现有 `write_bytes_at` 只收完整 bytes；共享 helper 复用且不改变隔离/路径校验 |
| I06 append 流式合并暂存并单遍哈希；**保留现有 pinned 连接/会话锁内的暂存阶段**（明确例外：append 暂存期间持有锁/连接，以换取不加 DB 往返）；先按 I04/I06 测量锁等待，若成为瓶颈再评估乐观两阶段（会增加一次锁获取/往返，需审批） | 在暂存前放弃锁（丢更新风险）或默认改两阶段增加往返 | CAS/旧版/锁语义不变；不引入新的 DB 往返；锁成本可测可回退 |
| FEAT-15 先评估复用 Worker `CompletionMode.JOIN` 路径；**结论：本期不采用**（结果经 `BACKGROUND_RESULT`→USER external_data 而非 ToolResult、Task artifact 归属与 Run 不同、需占 Worker 容量）。本地方案只对超过 inline grace 的长执行 Sync 启用；显式持久 owner/epoch/lease + fencing 列与 Spec Delta；结果走 canonical tool 完成事实按 `tool_call_id` 重建 TOOL 消息 | 全量 SYNC 持久等待；复用 ToolResultInbox/`LOCAL_EVENT`；新建 LocalSkillSupervisor 仅隐式存 JSON | 短 Sync 零新增 DB IO；满足 `harness-data#RULE-001/data-001` 的显式 ownership；不把 ToolResult 变成 USER 消息；不复用 task 身份 |
| FEAT-16 在 `SkillArtifactCache._prepare` 解包后只读预编译 pyc（cache 副本 `__pycache__`），READY 后写；失败 warning+指标后继续 | 预热进程池/复用执行器 | OQ-03 默认只做安全 pyc；沙箱 `-E -s -B` 读已有 pyc 不写只读包；失败降级可见 |
| FEAT-19 用一个共享的进程级 tick 批处理工具（`packages/common` 无 IO 回调注入，复用现有 `CancelProbeCoordinator` 模式）统一注册/tick；Runtime 取消 hint+续租，Worker 心跳用同一模式；活跃集合来自内存注册表，不按 tick 查 DB | 每 Run/每 Task 独立循环；三处各造新类 | O(N) 降为 O(chunk)，无新增活跃集合查询；保持 250ms 取消 cadence 与 PG 权威回退 |
| A08 后端 `get_agent_detail` 返回前用 `sanitize_payload`（与 `agent_snapshot` 一致），前端空态统一“未配置运行参数” | 假设已脱敏或前端自行脱敏 | 后端是信任边界；响应变化记为接口行为变更并测试 |
| A13 复用平台凭据 `include_secret=true` 模式：仅 ADMIN 编辑详情按需返回 `api_key`（`no-store`），列表/默认读取仍 `configured`；前端编辑回显，仅 Key 改变才提交 | 列表默认返回 Key/编辑空白不回显 | 符合 `secret#RULE-secret-001/001` 受控出口模式；需 Spec Delta 新增受控例外并 canary 测试 |
### 3.3 架构设计

#### 3.3.1 执行有效性（A01–A03）
- **A01**：`schema_problem(error)` 保留字段路径、validator、范围；从 `error.schema` 的安全 scalar 约束推导最小合法示例：`enum` 首项、`default`、`minimum`/`maximum` 内边界值；不读取 `description`、不回显实例值（含嵌套/`oneOf`/`required` 场景）；`pipeline.py` 所有工具共用。仅改错误文本，不改 schema 校验。
- **A02**：新增 `_resolve_expected_revision(arguments, resolved, *, action)` 供 `write`/`submit`/`import_package` 共用：按 `key` 寻址且省略时取当前 revision（一次 create/metadata 结果，不额外请求）；按 `draft_id` 且省略时返回 `COMMON_VALIDATION_ERROR` 明确“缺少 expected_revision，可显式传当前 revision 或改用 key”；非法值（非整数/<=0）保持 `SCHEMA_INVALID` 或同一校验错误；`import_package` 去掉单独的 `_current_revision` 额外请求，改用该统一策略；整份 `delete` 按现有 Console 契约确认是否需要 revision，不强行新增。
- **A03**：在 `failures.py` 新增 `_invocation_hint(code, detail)`，并在 `failure_hint` 调用 `_schedule_or_gate` 之前处理 `SKILL_INVOCATION_INVALID`：`detail.reason ∈ {CONTRACT_MISSING, CONTRACT_INVALID}` → `failure.SKILL_INVOCATION_INVALID.CONTRACT_*` + next `REIMPORT`/`UNDETERMINED`，`action_owner="ADMIN"`；缺 detail 返回通用 SKILL 提示，不猜原因。`config/agent-messages.yaml` 增 zh/en 词条（与 `SCHEDULE_INVOCATION_CONTRACT_MISSING` 结构一致）。

#### 3.3.2 附件读取工具统一（A09）
- **共享实现与迁移清单**：`packages/agent-tools/src/muad_agent_tools/shared/attachments.py` 提供一套 `read_attachment`/`view_image` 定义与 handler；同步迁入游标/分页/文本窗口 helper（`TextCursor`、`encode_cursor`/`decode_cursor`、`ResolvedAttachment`、`read_text_segment`、`validate_text_window`/`slice_text`）、Runtime 现有抽取/归档/路径与常量实现（`extract_document`、`_extract`/按实例文本缓存、`MAX_READ_BYTES`、`MAX_TEXT_CHARS`、`MAX_TEXT_CACHE_ENTRIES`、`ATTACHMENT_*` 错误码/文案、`archive_reader.py` 的 `render_archive_text` 与压缩包上限常量、`member_paths.py` 的 `normalize_member_path`）到共享包（`shared/attachments.py`、`shared/archive_reader.py`、`shared/member_paths.py`），保证常量与实现只有一份。Runtime `draft_import.py`/`archive_tools.py` 改从共享模块引用压缩包常量与路径 helper；Runtime `attachments/tools.py` 仅保留 `list_attachments`/`search_attachment`/`read_workspace_file`/`write_artifact`/`append_artifact`/`deliver_artifact` 等独有工具，并从共享模块引用抽取/常量/分段 helper；Runtime 的 `search_attachment` 也通过同一共享异步抽取/缓存 helper（提交到共享包进程级专用有界解析执行器，不阻塞事件循环、不占默认线程池）取文本，不再自持抽取逻辑或第二份缓存。删除 Runtime `archive_reader.py`/`member_paths.py` 副本、`packages/agent-core/.../tools/attachments.py` 及 `tools/__init__.py` 导出；相关测试改 import/常量补丁目标，不做转发或兼容层。
- **依赖单一来源与启动成本**：`pypdf`/`python-docx`/`openpyxl`/`python-pptx` 只在 `packages/agent-tools/pyproject.toml` 声明，同步从 `apps/agent-runtime/pyproject.toml` 删除同名重复声明；Runtime/Worker 均已有 `muad-agent-tools` 依赖，经 workspace 依赖传递获得并更新 `uv.lock`，不在两处 app 再声明。解析库必须在解析函数内部延迟 import（禁止模块顶层 import），保持 `import muad_agent_tools`/宿主启动不加载解析库；同步修订 [agent-tools-package PRD](../../2026-12-07/agent-tools-package/agent-tools-package.prd.md) 与后端设计中“不 import 抽取库/只依赖基础包”的依赖边界例外，并在架构测试中允许共享附件/归档模块的函数级 parser import、禁止顶层 parser import。V01/FEAT-21 记录 `uv.lock` 变化、Runtime/Worker 镜像体积与进程启动/import 耗时，确认无回归；`pillow` 等其它现有依赖归属不变。
- **端口与两宿主装配**：`AttachmentPort`（`muad_agent_tools/ports.py`）签名保持 `resolve(artifact_id, offset, limit, cursor) -> ResolvedAttachment`，仅承担宿主存储、tenant/task 归属校验、文本分段或按需读取有界字节（不承担 MIME 抽取）；Runtime adapter 使用现有 DB 核属查询 + `NfsArtifactStore`，Worker adapter 使用 `TaskArtifactClient.read` + `NfsArtifactStore`；文档解析、分页切片、错误映射与实例缓存由共享 handler/helper 执行，不再保留“Worker 无抽取器”分支。共享 handler 按实例持有有界文本缓存（Runtime 按 Run、Worker 按 Task 执行实例，不做模块级租户/内容缓存）；Runtime 注册共享 `read_attachment`/`view_image` 定义并与其独有工具共用同一抽取/缓存 helper。
- **解析限额与 Worker 并发/线程约束**：沿用现有 `MAX_READ_BYTES`、`MAX_TEXT_CHARS`、`MAX_TEXT_CACHE_ENTRIES` 与压缩包成员/单成员/累计解压/压缩比上限及 `ATTACHMENT_EXTRACT_FAILED`/`ATTACHMENT_TOO_LARGE`/`ATTACHMENT_TYPE_UNSUPPORTED` 语义；共享异步抽取不在模块顶层 import 解析库，解析统一提交到共享包内**进程级专用有界线程池执行器**（懒创建、固定最大工作线程常量，如 `MAX_DOCUMENT_PARSE_WORKERS`；不新增平台设置/ConfigMap 键，常量值由 FEAT-21/V01 基准标定），不占用默认 `asyncio.to_thread` 池；大量文档解析排队时不阻塞事件循环/心跳，也不挤占其它 `to_thread` IO。等待执行器与解析过程响应工具调用取消/Run 截止，Worker 仍受任务租约/计费期限约束（取消后迟到的线程结果不写缓存/不返回），并通过宿主注入的指标回调记录解析排队/耗时/失败与等待数低基数指标（共享包不直接依赖 Runtime/Worker `metrics.py`）。Worker 心跳批处理仍在事件循环异步执行；专用执行器隔离与固定并发上限由单元/集成测试锁定（默认线程池不被占用、并发不超过常量），解析并发/CPU/RSS 纳入 FEAT-21 与 V01 混合负载验证。未来若需运行期可调，须按配置清单/ConfigMap 评审另行提出，不在任务内临时决定。
- **模型可见契约统一**：一套描述；图片误读返回引导文本（Runtime 现行）；`view_image` 回执采用单一文案；handler 级校验统一 `ATTACHMENT_LIMIT_INVALID`/`ATTACHMENT_OFFSET_INVALID`（正常调用仍先由 schema `SCHEMA_INVALID`）；压缩包/文档/损坏/加密/不支持类型以及分页/cursor 在两宿主返回同一抽取结果与错误码/文案。只覆盖附件读取工具及其共享 helper，不把 `list_attachments`/`search_attachment`/`read_workspace_file` 等工具本身迁入共享包。

#### 3.3.3 分页（A10）
- **A10**：`skill_resources` 以 `RESOURCE_PAGE_BYTES` 为默认主导：`skill_tools.read_skill_resource`、`draft_tools.read`、Worker 同名工具默认 `limit_lines = MAX_RESOURCE_PAGE_LINES`，由 `_line_page` 的字节上限截断，返回既有 `next_offset_line`/`truncated`/`total_lines` 等字段；显式 `limit_lines` 语义与 1..MAX 校验不变，24KiB 字节上限不放宽；同步更新旧默认常量引用/测试，不留兼容参数。
- **A11/FEAT-13 已移出**：`ContextPlan`/`compact_plan_layered`/`fit_history` 现有摘要协议与降级行为保持不变，不新增零工具跳过字段或分支；背景与后续门禁见 PRD §4.1/§6 与 OQ-06。

#### 3.3.4 输出与共享存储（I01–I07 / FEAT-17/18）
- **I01 观测**：在现有输出登记边界埋低基数计数/耗时：Runtime `OutputArtifactWriter` 与 Worker Task 产物登记路径（`runtime/attachments/task_artifacts.py` + `worker/skill_outputs.py`）记录 `collect_outputs`、trust 检查、precheck、stage、publish、commit（Runtime/Worker 各自 catalog），并记录实际哈希字节、逻辑读、缓存命中、暂存/发布字节；生成/排队/投递沿用现有事件时间戳，不新增表/逐调用 DB 往返。
- **I02 默认方案 B**：保持 `collect_outputs`（`checksum_file` 1 MiB 流式）与 `copy_stream_to_temp` 的流式双检（无整文件内存），在 I01 指标中记录双哈希字节/耗时与已知限制；不信任旧 checksum、不提前 staging、不改 Worker 产物协议。方案 A（单遍+指纹）仅做隔离 spike；只有目标 NFS 证明内容一致、收集后同大小改写仍拒绝、重复命中无新增复制三条同时成立并经评审后才另立变更。
- **I03 复制**：保留 `copy_stream_to_temp` 默认；仅目标平台验证 `copy_file_range`/`sendfile` 与校验语义等价且有净收益时按能力启用；禁止硬链接可写源或移动用户文件。
- **I04 并发**：登记已走 `asyncio.to_thread` 且暂存不占 DB 连接（append 例外见 I06）；先由 I01 指标测多 Run/Worker/慢盘/大小文件混合是否争抢；仅实测争抢时引入受控线程池/信号量（可配置上限与背压、取消不持锁），否则维持现状。
- **I05 离线发布**：在 `muad_skill_sdk.path_safety` 新增 `write_stream_at(parent_fd, name, source_stream, *, chunk_bytes, mode)` 与 `copy_file_into_dir_no_follow(destination, relative_parts, source_path)`：同目录临时文件、逐块读→写、fsync、`os.replace`、nofollow 打开、失败清理；`_publish_offline` 改为调用该 helper（保持 `open_dir_no_follow`/路径校验/配额/取消清理）；不改变正式 Python/Review 路径。
- **I06 append**：`NfsArtifactStore` 新增流式合并暂存：校验 `latest.size + len(content) <= max_bytes`，流式读旧文件（nofollow fd）+ 追加内容写入 staging 并单遍 sha256，不构造 `existing + content` 大对象；失败丢弃 staging、旧版本不变。**保留现有 pinned 连接 + 会话 advisory lock 覆盖暂存阶段**（明确例外：append 暂存期间持有锁/连接以避免丢更新与新增 DB 往返）；在 I04/I06 测量锁等待/尾延迟，若实测成瓶颈再由设计评审决定乐观两阶段（额外往返需审批）。其他 bytes/zip/图片/路径登记先用 I01 测量，复用同一 helper，不把内存输入算流式收益。
- **I07**：仅测量共享目录单树扫描/租约成本（复用 workspace layout/maintenance/scan），核对 TTL/并发覆盖/凭据可见性，不改策略；结果入 V01/FEAT-21 报告。

#### 3.3.5 A08 生效范围与配置可见性
- 前端 `settings.appliesTo.new_run` 改“新运行生效 / Applies to new runs”，空态统一“未配置运行参数”；`AgentDetailSideSheet` 只读展示 `runtime_config`（复用 `DetailGrid`/`EmptyState`，无新 API 请求/无编辑）。
- 后端 `agent_service.get_agent_detail` 返回前调用 `sanitize_payload(agent.runtime_config)`（与 `agent_snapshot` 同口径）；这是**API 响应行为变更**：敏感键（如测试中的 `api_key`）响应中脱敏，需补 API/组件测试断言原值不出现；不新增字段、不改变写入校验。
- 12 个 partial 导出复核按运维记录逐条留档，保留 `partial` 命名。

#### 3.3.6 系统 Skill 契约（C01–C04）
- **C01**：`skills/self-skill-creator/SKILL.md` Step 5/6 与自检清单统一失败信封：真实失败最后一条 stderr JSON = `{"ok":false,"error":{"code":"...","message":"...","retryable":false}}` 并非零退出；明确 argv 长选项、stdin、必填/布尔、CLI 解析失败；`references/session-manager.md`、模板 `scripts/run.py`、大结果摘要+附件、必要交付失败不得报已交付、共享状态原子替换/并发版本检查示例同步。
- **C02（规则表在设计冻结）**：`rules.md` 修正 SS-R009 正例（含 error 对象）与严重级别说明；`check.py` 规则固定如下：
  | 规则 | 级别/触发 | 处置边界 |
  |---|---|---|
  | SS-R015 | error：可证明的真实失败分支缺少可解析 stderr 错误信封（最后一条 JSON 无 `ok=false` 或 `error.code` 缺失/非法）；warning/语义：委托函数、动态生成无法确定 | 只对确定模式 error；不确定项提示复核；不误报合法包装/受信 profile |
  | SS-R016 | error：默认入口与声明的 invocation_contract 通道/长选项/必填参数确定矛盾；缺契约沿用 SS-R004 | 合法包装/纯知识包不拦截 |
  | SS-R017 | warning：大结果同时写文件并完整打印 stdout | 提示验证输出上限，保留小结果 |
  | SS-R018 | warning：共享状态直接覆盖或读改写无并发保护迹象 | 区分普通交付/原子替换，启发式不阻断 |
  | SS-R019 | warning：指令体积达到告警线 | 复用平台体积口径，导入硬上限不变 |
  | SS-R020 | warning：疑似同一最终文件跨目录重复搬运 | 排除格式转换/缓存/防误交付 |
  规则编号/表/测试在本设计冻结；存量包只读盘点，本轮不批量阻断；每条发现给文件/行号/原因/修复动作；相同输入结果稳定，不绕过既有无进展保护。
- **C03**：对齐 Creator、模板 `business-skill-python`、Review 规则/check、Console `skill_validator` 导入校验、Runtime/Worker `outcome._failure_envelope` 与 `failure_hint`；同一脱敏示例组跑创建→静态检查→导入→隔离草稿执行，覆盖参数/鉴权/业务失败、argparse 提前退出、嵌套异常、超时、截断、取消、受信 profile 例外；不执行生产包、不复制生产凭据。
- **C04**：C01–C03 后两个系统包分别升版 0.1.7→0.1.8（A14 门禁后最终发布版本为 0.1.12，0.1.7 回滚夹具保留）；`skills/package.sh self-skill-creator self-skill-review` 重建（注意脚本按 skill 名覆盖 `skills/<name>.zip`，重建前保留 0.1.7 可回滚副本/依赖 git 历史，且旧不可变 artifact 不覆盖）；核对清单/摘要一致；验证导入、生效快照、新会话创建至提交闭环；旧 Run 冻结，失败切回验证过版本；不重打 `self-skill-upload`/业务包。

#### 3.3.7 启动优化（FEAT-16）
- `SkillArtifactCache._prepare` 解包后、写 `READY` 前对缓存副本内 `.py` 执行只读预编译（`compileall.compile_file(..., quiet=2, force=True)` 写副本 `__pycache__`）；不写只读挂载/Artifact Store，不执行包代码；沙箱 `selection.py:script_command` 的 `-E -s -B` 会读取已有 pyc、不写只读包；Python 版本不匹配/损坏时 Python 自动忽略并由下次缓存重建，预编译失败 warning+`skill_precompile_total{status="DEGRADED"}` 后继续，主执行不失败；`artifact-store` 不依赖服务 metrics，`SkillArtifactCache` 通过可选预编译状态回调交给 Runtime/Worker 装配处在各自 `metrics.py` 记录该低基数指标（接口/装配与断言在 TASK-015 锁定）；不同 checksum 隔离；保留 A/B 测启动 CPU/耗时与首次编译成本。不做 warm runner（OQ-03）。

#### 3.3.8 批量化探测/续租/心跳（FEAT-19）
- 复用 `packages/common` 的进程内 `TickBatcher`（由宿主注入 I/O 回调），统一内存活跃注册表（register/unregister，无按 tick DB 查询）与单 tick 调度；Runtime 与 Worker 各实例复用，不为三处各造类。
- **取消 hint**：每 tick 对注册表活跃 Run 做 Redis pipeline/MGET 批量读取（替代每 Run 250ms 独立 Redis 调用）；tick 周期不超过现有 250ms 感知 cadence，逐项保留上次探测时间；命中者走现有 `CancelProbeCoordinator` PG 批量权威确认；Redis 不可用/失败退化为 PG fallback（不吞错、不误判取消）。
- **Run 续租**：进程级 tick 对活跃 Run 分批（chunk 大小/时间预算有界）执行批量续租；单条 SQL 以 `ORDER BY tenant_id,id FOR UPDATE` 锁定/更新多行（确定性锁序防批间死锁；不调用 `lock_run_source`，只锁 run 行且不等待 conversation 锁，避免与 conversation→run 锁序成环）；逐行校验 owner/epoch/lease_until/deadline/PG 时钟并返回每行 verdict；单行失约/错误只收尾该执行，其余继续；整批 DB 瞬时错误沿用有界重试/告警并降级为逐行重试，不静默跳过；事务时长受 chunk/时间预算限制。
- **Worker 心跳/租约**：使用同一 TickBatcher：批量 MGET cancel hint + 批量 PG 续租/期限校验，逐任务校验 lease_epoch/owner/deadline，单个任务失约/异常不影响其它；Worker 容量配置不动。
- 指标/测试：健康路径每拍按到期项分组，N 项、批宽 B 的 PG 请求数为 O(⌈N/B⌉)，Redis 按存储实例和分片计数，逐行降级另计；失败隔离/Redis 故障/旧 epoch/并发恢复覆盖；指标低基数（batch size/status/failures），先测后改。

#### 3.3.9 容量与护栏（FEAT-21）
- 在 `scripts/capacity/`（或 `tests/capacity/`）新增可复跑长 IO Skill profile/harness：真实 PG/Redis/Runtime/Worker + 受控 HTTP/磁盘大文件，N 阶梯可配；采集父/子 CPU/RSS/事件循环 lag/DB 池等待/Redis 操作/阶段耗时/登记字节/并发/排队/回退/admission/first-delta；输出 JSON+报告。本地隔离栈可跑，K8s 1C/2Gi 可选；回归/架构检查锁定不得新增固定 Skill 并发上限/不得降默认 `executionConcurrency` 等不变量。

#### 3.3.10 模型凭据编辑回显（A13）
- 后端沿用 `api/credentials.py` 受控模式：在既有 ADMIN `GET /api/v1/model-credentials/{credential_id}` 增加 `include_secret: bool = Query(default=False)` 查询参数；默认/列表读取仍只 `configured` 且无 `api_key`；仅 `include_secret=true` 返回当前 `api_key`，响应头 `no-store`，不进入列表/默认响应；不新增专用编辑端点或路由。服务层 `credential_snapshot`/`sanitize_audit_payload` 保持排除明文；日志/请求体不得打印 Key；错误信息不回显 Key。需 Spec Delta 修订 `secret/harness-secret` 新增受控出口并补 canary 测试（响应/日志/审计/ConfigMap 口径）。
- 前端 `ModelCredentialPanel` 编辑时按编辑读取加载当前 Key 回显；保存仅当用户实际修改 Key（dirty）才提交 `api_key`，未修改保持现有“留空保留原值”语义；列表读取仍不展示 Key；更新原“读取不得包含 api_key / 编辑从空值开始”的 API/UI 测试为分接口断言；不新增路由/表单字段。

#### 3.3.11 Skill 创作门禁与模型调用总超时（2026-12-25 生产回归补齐）
- **A14（Skill 创作门禁）**：在 `skills/self-skill-creator/SKILL.md` 增加提示词层“开始前门禁”，并在 frontmatter description 前移提示“先只加载本 Skill、不要同时加载或读取其他业务 Skill”：确认作者、skill 名、平台、数据来源/业务规则、输出文件与入口；缺失先用 `ask_user` 一次问完；当前会话无 `ask_user`（如 Worker 定时任务）时列出缺失项停止。未明确要求基于现有 Skill 修改/对接平台时，不得读取/搜索其他业务 Skill 源码/配置/脚本、不得探测平台；明确要求时优先 `skill_draft action=import skill_key=<原 Skill>` 整包复制。**不变量为提示词可约束范围**：不读取其他业务 Skill 源码/配置/脚本、不探测平台；不将并行 `load_skill` 其他 Skill 说明或先建空草稿后询问视为已硬拦截（已知残余，严格禁止需运行时硬门禁）。系统 Skill 版本不可变：`self-skill-creator` 与 `self-skill-review` 统一升版为 `0.1.12`、重建 ZIP（仍不提交忽略文件）并同步发布包测试；0.1.7 回滚夹具保留不变。
- **A15（模型调用总超时）**：`packages/agent-core/src/muad_agent_core/model/budget.py` 将 `MAX_MODEL_REQUEST_MS` 收紧为 `60_000`；`openai_provider.py` 的 `complete`/`stream` 用 `asyncio.timeout` 约束整次 attempt 总时长，`_total_timeout_sec = min(request.timeout_sec or provider 默认, MAX_MODEL_REQUEST_MS/1000)`，覆盖记忆整合等显式传入更长 timeout 的调用方；超时统一映射 `ModelUnavailableError`，保留已收到的流式增量与现有重试/退避/取消/deadline 语义。不新增平台设置、ConfigMap、事件或前端交互。

### 3.4 模型与不变量

#### 3.4.1 核心对象与单一事实源
- 工具定义：`muad_agent_core.tools.registry.ToolDefinition` 是模型可见契约唯一源；`schema_problem` 是校验错误文案唯一生成点；`failure_hint` + `config/agent-messages.yaml` 是失败提示唯一源。
- 附件读取：`AttachmentPort`（窄端口）为宿主存储/归属边界；共享 handler、文档抽取、归档读取、分段与缓存唯一实现；`ResolvedAttachment`/`TextCursor` 共用；Runtime/Worker 注入同一抽取器；`SkillOutputTrust` 仍是输出信任源（FEAT-15 持久化事实另见 3.4.4）。
- 输出：`OutputFile`（path/size/checksum）+ `Artifact` 行 + Artifact Store 不可变 key 是唯一事实；`NfsArtifactStore` 的 `stage/publish/discard` 唯一写入协议。
- 上下文：`ContextPlan` 是压缩边界唯一源；`fit_history`/`summary` 不得绕过；本需求不改变现有摘要触发、覆盖边界与降级协议（A11 已移出）。
- 等待：`RunContinuation`/`ToolResultInbox` 仍是 Worker Task 等待/恢复路径；本地长 Sync Skill 使用带显式 `operation_kind/execution_owner/execution_epoch/execution_lease_until/result_event_id` 的 `ToolOperation` 与 canonical 工具完成事实为唯一持久源，不复用 BACKGROUND_RESULT；A08/A13 的后端响应脱敏与受控编辑出口是 Key/配置返回唯一信任边界。

#### 3.4.2 不变量与违反行为
| 不变量 | 违反时行为 | 验证 |
|---|---|---|
| 工具输入不合法不进入 handler/不产生副作用 | `SCHEMA_INVALID` 带字段/范围/示例，调用不执行 | S-01/E-01 |
| 草稿写 CAS 不可绕过 | 陈旧/非法 revision 拒绝，不覆盖、不猜版本 | S-02/E-02 |
| 契约缺失归包/契约责任，不重试不可自修操作 | `failure_hint` 给 ADMIN/下一步；不重新派发原操作 | S-03/E-03/S-03 |
| 附件读取 owner scope 与 tenant 边界不破 | 越权按不存在 404/拒绝；无跨租户缓存 | S-05/E-05 |
| 分页有界且可续读无重漏 | 超限截断带 next_offset_line；空页/超长行不循环 | S-06/E-06 |
| 输出内容一致性与不可变性 | 篡改/大小不一致/越界/symlink 拒绝，不发布半文件 | S-09/E-08/E-09 |
| 兼容路径不留双检/双写 | 被替代的旧实现删除；接口只保留新口径 | S-05/E-05/C04 |
| 等待释槽不重复副作用/不复活终态 | 取消/超时/崩溃后旧执行不能提交；恢复同一调用仅一次 | S-18/E-13/E-14 |
| 预编译失败不使主执行失败且可见 | 降级回退原执行 + warning/metric | S-19/E-15 |
| 短 Sync 不新增等待/DB 写入；长执行 Sync 有显式 owner/lease/fencing | 超 grace 才转持久等待；旧 owner/epoch 提交被拒；崩溃无结果判未知不重放 | S-18/S-27/E-13/E-14/B-02 |
| A08 详情响应脱敏、A13 Key 仅 ADMIN 编辑出口且不落日志/审计 | 敏感键响应脱敏；默认列表无 Key；响应 no-store；canary 测试 | S-04/E-04、S-26/E-18 |
| 批量探测语义与逐执行等价 | Redis 故障走 PG 兜底，失约逐行隔离 | S-20/E-16 |

#### 3.4.3 失败与副作用矩阵
| 步骤 | 失败/中断后已发生 | 可观察结果 | 重试/幂等 | 证据/清理 |
|---|---|---|---|---|
| `collect_outputs` 读/哈希/暂存 | 无持久副作用；部分暂存 | 返回拒绝/限制错误 | 幂等重读；暂存由清理/宽限处理 | 不删源；清理 staging |
| `stage_stream` 复制+校验 | 半截暂存 | `ARTIFACT_WRITE_FAILED`/内容不匹配 | 丢弃暂存后重试 | 调用方 `discard_staged` |
| `publish_staged`/commit | 可能已发布最终键、行未提交 | 提交不确定走既有核实/保留 | 同 storage_key 幂等；不删未知文件 | 保留文件+孤儿清理宽限/告警 |
| `_publish_offline` 复制 | 目标部分文件 | 失败清理临时/目标 | 重新执行产生新 execution | nofollow，删除半文件 |
| `append` 合并 | 无旧版变动 | 失败旧版本保留 | 新版本 key；幂等/CAS | 清理 staging |
| 长 Sync Skill 转等待/恢复（短 Sync 无此路径） | 子进程可能外部副作用 | 结果未知按失败收口，不伪报成功；有结果按 tool_call_id 重建 TOOL 消息 | 仅 `retry_safety` 允许重试；owner/epoch/lease fencing + 唯一身份；同一调用只消费一次 | 回收进程组/临时目录；持久 operation 显式列 + canonical 结果事件 + trust 事实 |
| 取消/超时/崩溃回收 | 执行中断 | 终态 CANCELLED/失败/未知 | 不自动重放未知写入 | 释放 lease/槽；旧执行 fencing 拒写 |
| summary 调用失败 | 无摘要 | 保留原历史 + warning/metric | 下次请求可再试 | 不丢消息 |
| 预编译失败 | 无副作用 | 回退源码执行 | 下次缓存重建 | warning + metric |
| 批量续租/取消 DB/Redis 失败 | 可能未续上 | 有界退避/告警；逐行隔离不连坐；Redis 故障走 PG fallback | 有界重试/逐行降级 | 原有取消/租约权威不变；无新增活跃集合 DB 查询 |
| 系统包重建/导入 | 旧 0.1.7 仍在（repo ZIP 同名会被覆盖，需保留旧副本/git 历史；已部署 artifact 不可变） | 新包导入失败可按旧版回滚 | 版本/不可变 artifact | 记录清单摘要 |

#### 3.4.4 FEAT-15 长执行 Sync Skill 等待释槽状态机
- **方案对比与 Worker JOIN 结论**：先评估复用现有 Worker JOIN 链路（`worker/agentic_skills.py::_ensure_child_task CompletionMode.JOIN` → `terminal_tasks._enqueue_result` → RuntimeResultOutbox/`results/dispatcher.py` → `/internal/tool-results` → Runtime `ToolResultInbox`/ContinuationPump）。**本期不采用**：① `materialization._append_result` 写 `BACKGROUND_RESULT` 并把 task_id 序列化，`context_builder.py:884-892` 将其转成 USER `external_data` 消息，不是按 `tool_call_id` 的 TOOL 结果；② Task artifact 归属与 Run 产物/同轮交付不同；③ 需占用 Worker 容量，改变 SYNC 语义。若未来要求复用，需先补齐 ToolResult 级 JOIN 消费语义与 Worker 容量结论。
- **长执行判定（短 Sync 零新增持久化）**：Sync Skill 先走现有 inline 路径在本进程启动；若在 grace 窗口内完成，按现状返回，**不写 ToolOperation/checkpoint/try_wait/DB**。超过 grace 仍在运行时（用新增配置项登记配置清单/ConfigMap，spec 不写死数值），在同一进程保持子进程不重启，转入持久等待：一个短事务写 `ToolOperation`（`operation_kind=LOCAL_SKILL`、`completion_mode=JOIN`、`owner_type=RUN`、唯一 `(tenant,run,source_tool_call_id)`）、execution owner/epoch/lease、trust 事实、以及 `submission_json` 冻结的调用参数与 Skill 身份（版本、摘要、Skill 和产物 ID）。完整 Skill 定义由 Run 快照持有，幂等指纹仍覆盖完整请求；随后片段以 `WAITING_TOOL` 收尾（`try_wait` 走既有路径）并释放 `ExecutionSupervisor` 槽与 Run lease。短 Sync 不进入任何新表/列/等待事件。
- **持久所有权与 fencing**：遵守 `persistence/harness-data#RULE-data-001/RULE-001`，在 `ToolOperation` 新增显式物理列：`operation_kind`（TASK/LOCAL_SKILL，默认 TASK）、`execution_owner`（实例 id）、`execution_epoch`、`execution_lease_until`、`result_event_id`，加对应索引/约束；启动/转等待时 CAS 领取 owner/epoch/lease；续租由 FEAT-19 批处理；任何结果/产物提交必须在一个短事务内校验 owner/epoch/lease 未失效、Run 仍等待该调用且未终态，否则拒绝（旧执行 fencing，不写结果/产物）。不得把所有权藏在 `submission_json`，不复用 task 身份。
- **结果路径**：不复用 `ToolResultInbox`/`BACKGROUND_RESULT`。完成时短事务写与 inline 工具完成同形的 canonical `TOOL_CALL` 完成事实（tool_call_id、tool_name、result/outcome、artifacts 引用，经既有脱敏/外置预算）+ 更新 operation `result_event_id/status=COMPLETED`；`ContinuationPump` 恢复同一 Run 时由上下文重建按同一 `tool_call_id` 产出 TOOL 消息与 assistant tool_call 配对，等价 inline ToolResult；若 `context_builder` 当前重建不能直接表达该完成事实，则扩展其单一重建函数并补契约测试（不允许注入 USER external 消息冒充）。
- **输出信任与登记**：转等待时持久化执行身份与目录，待子进程返回后在有效租约下补齐相对路径、checksum 与 registerable；完成时若持有 lease 的当前 Pod 仍可登记，直接复用 `OutputArtifactWriter`/registrar（幂等/锁不变）；若由恢复 Pod 处理，重新按受信根 no-follow 校验文件内容/checksum 后才登记，事实缺失/不一致拒绝；`_TRUST_REGISTRY` 缺失不得成为信任绕过。
- **取消/超时**：Run 取消仍由 `cancel_operations` 标记 operation `cancel_requested/status=CANCELLED`；LOCAL_SKILL 不写 Worker ControlOutbox，扩展 `cancel_operations` 跳过 Worker 命令并由 FEAT-19 进程级批量取消探测（内存活跃注册表 + PG 取消标记）通知原 Pod LocalSkillSupervisor 杀整棵进程组；跨 Pod 取消通过 PG 标记在 250ms 级批量探测 cadence 感知；原 Pod 不在则按 lease 过期恢复处理。绝对 deadline/`timeout_sec` 到期回收子进程并写对应失败结果/终态，迟到结果不得复活终态。
- **崩溃/重启/关闭**：维护扫描（复用现有回收/维护循环，按 PG 时钟）处理 `execution_lease_until < now` 且未终态的 LOCAL_SKILL：有 `result_event_id` 则走恢复物化；无结果判“执行中断、结果未知”，按 `retry_safety` 收口（未知副作用不重放），不无限等待。Pod 优雅关闭纳入 lifespan/`ExecutionSupervisor.close` 同层：停止领取→取消/杀本地子进程组并等待有界→写中断/未知结果或交租约过期回收，确保无孤儿 LocalSkillSupervisor/子进程。
- **资源约束**：脱离 Run 槽不等于脱离 Pod 资源；子进程仍受现有 `SandboxLimits`/RLIMIT_NPROC/tmpfs/配额与 Pod cgroup 约束，不新增固定 Skill 并发常量；监控 active local skills/启动 wave/CPU/事件循环 lag；目标环境饱和由 FEAT-21 报告驱动扩 Pod/执行方式另议。
- **幂等/恢复**：同一 tool_call_id 唯一索引 + 状态 CAS 只恢复/消费一次，不产生重复 Run/Task/模型调用/产物；续跑泵 claim 任意 Pod。失败/取消/超时与既有工具失败控制规则一致。

#### 3.4.5 联合整改的执行与恢复契约

[评审证据和原问题复现](agent-run-effectiveness.remediation.md)以 07753120 与本轮工作区为基线。下表定义 §3.3 各能力在并发和失败时的具体行为。范围限于现有宿主、共享包、系统 Skill 和测量端。业务包迁移沿用独立计划。短 Sync、既有调用身份、冻结预算、安全双检及人工授权继续生效。

| 整改 | 现状与设计决策 | 验证 |
|---|---|---|
| R01 | Runtime 与 Worker 的 `_renew_chunk` 重复排队和降级。共享 TickBatcher 的到期过滤、分批、有限并发回退和逐等待方结算，宿主注入数据库操作。按租户归属、执行身份、owner、epoch 合并相同续租要求。入队、出队、重排均移除取消项和到期项，健康结果即时交付，同键早到期者独立超时。宿主直接使用统一入口，测试替换 I/O 边界。 | S-20、E-20 |
| R06 | LocalSkillSupervisor 以成功领取或续租的请求起点和已授予时长计算保守本地停止时间，取业务期限与租约安全余量的较早值。探测或续租失败不延长窗口。用单调时钟主动停工，最终权属仍由锁后 PG 时间裁决。父任务取消必须传播，子任务取消才作为结果处理。 | E-13、E-21 |
| R09 | `_capacity` 只计同租户同 Run 的活跃 TASK。Worker 按取消检查配置对到期任务分组读取 hint，强制唤醒只推动到期工作。Redis 不可用走既有 PG 权威路径。 | S-20、B-04 |
| R11 | 复用 SuspensionSlot 统一协调 Human、Memory 与本地等待。同轮允许多个本地调用，人工占位与本地互斥。成功申请后立即进入受保护作用域，申请失败或未暂存时按持有人逆序释放，暂存成功后由 suspend 接管，重复清理幂等。 | E-22 |
| R02 | 文件读取、双检及暂存在事务外完成。登记时复用 OutputArtifactWriter 的短事务，按 Conversation → Run → 必需的 continuation → operation → 产物锁顺序取得必要锁，复核租户、调用、等待状态、取消、期限、owner、epoch 与租约。复用可信 run_id 定位并校验关联。保留恢复所需 trust，合并重复校验，成功后跳过 aborted audit。 | S-09、E-23 |
| R05 | 当前未消费回合用 assistant 声明、Run 和 call_id 归组。单条完成保留受信 outcome、完整内联正文或有效引用。含延迟项的回合由续跑领取者在模型调用前完成整轮物化，纯即时回合沿用 finish_round。共享 select_round_persists 与冻结预算，区分正文引用和业务附件。 | S-29、B-05、E-24 |
| R07 | `recover_expired_local_skills` 复用 expire_runs 的逐项隔离，候选选择见 §3.5.3。锁后复核租户、归属和租约，已续租或终态直接跳过。确认源缺失或已删除后以原身份及状态 CAS 关闭孤儿。恢复时先验证可信文件事实，按恢复权属提交，禁止使用过期执行身份补写。 | E-14、E-25 |
| R08 | `try_wait` 在已锁依赖集合中一次提取 JOIN 与本地等待状态，只取必要列及实际事件水位。扫描与领取共享就绪谓词，领取事务保留锁后复核。存在未完成本地调用时屏蔽其他唤醒，全部完成后按水位消费一次。 | S-29、E-25 |
| R03 | 共享 AttachmentExtractor 在核属、缓存未命中后、调用延迟 loader 前取得进程级许可。许可覆盖读取与真实解析任务，容量来自专用线程池。排队仅持元数据，取消后丢弃迟到结果。卡死数、排队、读取和解析耗时分开记录。 | S-25、E-26 |
| R04 | `schema_problem` 仅从可公开的约束选候选，分配前限制长度、元素数、深度和总字节。复用原 Schema 校验候选，复杂模式或无法证实时只提示约束。移除私有正则反向推导。 | S-01、B-06 |
| R10 | 共享 SkillContractError 转换只投影允许的 reason、repair，Runtime 同步、异步及 Worker 走同一诊断约定。ToolError.outcome、审计、恢复、导出和收尾复用诊断。责任人由可信原因派生，重试和停止按统一失败控制裁决，禁止任意 detail 进入审计。 | S-03、S-30 |
| R12 | SS-R016 检查全部长短别名，动态名称、required、action 逐项标记未知，仍报告可证明的矛盾。行号取当前字段，SS-R019 按 UTF-8 字节达到告警线触发。按系统包发布流程验证源码与 ZIP 一致性。 | S-15、S-17、B-07 |
| PERF | 先修测量口径再留基线，结果按成功业务请求归一化，分别记录测量端开销与故障降级。 | S-21、S-22、E-27 |

**R08 等待与回合收尾。** 等待、恢复各按同一会话一次分配连续事件序号。等待检查点的上下文水位指向 `RUN_WAITING_TOOL`，阶段投影排在其后。产物登记前单独持久化恢复所需的信任事实，最终信任信息与操作完成同次更新。空收件箱仍需核对租户、快照存在性、执行权和 PG 时间，有待处理结果时再加载冻结预算。

模型无工具调用时，内核先保留已消费水位，再读取本次新增事件。有新事件就持久化已完成回合并继续调用模型，新增水位在模型消费后推进。没有新事件时由双宿主 `try_wait` 在决定等待或结束的事务中持久化当前回合。工具挂起仍使用独立的原子挂起事务。

**R05 的写入和读取边界。** 延迟回合的即时结果也保留完整可恢复事实，避免在同轮各自选取外置项。最后一个依赖到齐后，由已领取的 Run 在只读历史装配前，按当前 assistant 回合批量读取缺少引用的正文，按声明顺序去重，保留必须内联工具和跟随消息。复用 `ArtifactResultWriter.prepare_round` 和 `async_tools/materialization.py` 的事务外准备、锁后核对和批量登记模式。以租户、Run、回合水位和调用身份核对已提交结果，复用已核实的 TOOL_RESULT 引用。新引用沿用 Artifact 元数据中的调用身份并记录来源完成事件 ID，按租户、Run、类型及本轮事件集合批查，核对校验和；仅有调用名或业务附件无法证明正文已外置。写事务持 Run 锁复核 epoch 与水位，已登记的整批直接复用。检查点只推进已有消费水位，避免 runner_state_json 被下一次快照整体覆盖时丢失映射。规范完成事件只追加一次，历史读取保持只读，旧回合按历史预算读取。已消费或已外置的正文不重复载入。单条过阈值与合计过预算使用同一批次，避免把预览长度当作外置阈值。历史事实仅有预览且无完整来源时显式标明省略，禁止推断缺失内容。

#### 3.4.6 整改失败与副作用矩阵

| 已发生的步骤 / 中断点 | 权威判定、重试与清理 | 证据与验证 |
|---|---|---|
| 续租批 SQL 失败或结果迟到 | 逐身份按剩余预算退化，已过期等待方只结算一次。失约后停止执行，迟到回执不能复活旧 owner | 超时、回退、失约分别计量，E-20、E-21 |
| 人工占位后发生取消，或等待提交失联 | 未移交的本地占位必释放。提交未知时按持久问题与检查点核实，已有问题只恢复一次 | 问题记录与退出原因，E-22 |
| 子进程忽略取消或数据库隔离 | 停派发、终止进程组、确认退出和清理共享单一截止点。未确认退出时隔离 workspace、停止出口授权，向既有回收机制移交并上报关闭失败。保留未知副作用事实 | 进程树、资源归属、关闭用时，E-21 |
| 已暂存但登记前失约 | 拒绝登记，清理本次未提交文件。登记已提交而结果未提交时，恢复者仅复用核实过的登记，结果未知按原重试安全性收口 | 过期写拒绝、孤儿与引用核对，E-23 |
| 登记或结果事务提交回执丢失 | 按稳定身份核实结果、审计和引用。已提交复用，明确未提交才清理无引用文件，仍未知保留证据交原恢复流程 | 结果和审计唯一性，E-23 |
| 整轮外置中途失败 | 回滚本批新写入，保留既有有效引用及所有原始内联正文。记录 warning 和失败指标并继续 Run。失约与取消仍由执行权路径处理 | 对照下一次模型请求，E-24 |
| 单条恢复失败或运行已删除 | 逐条回滚、告警、继续推进，游标绕回后重新核实。孤儿保留终态原因，已完成记录跳过 | 故障计数、健康项进度，E-25 |
| 附件排队取消、读失败或解析卡死 | 未读取者退出队列，读取失败归还许可，已运行者由真实完成回调释放。全部线程卡死时快速失败并告警，运维确认持续无进展后重启受影响实例 | 等待、卡死及恢复时间，E-26 |
| 参数拒绝、诊断缺失或自检信息不足 | 派发前拒绝记录安全原因，未知原因用通用提示，静态检查仅对确认矛盾报错。系统包验证失败回滚到已验版本 | 审计与导出脱敏，S-30、B-06、B-07、E-12 |
| 压测断流、少样本或业务失败 | 保留失败样本并落报告，退出码非零。修复测量问题后以同数据集重跑两侧 | E-27 |

#### 3.4.7 V02 · F-01 企微文字先到、文件晚到（OQ-07 采用定向等待）

**现状与约束。** 2026-12-25 的 [TASK-021](agent-run-effectiveness.md) 留存四次文字与 16 MiB 文件同发失败。首个文件帧晚 1.278–1.784 秒，其中一次下载又用时 3.823 秒。按记录在 `_AibotClientPort` → `ConnectorRuntime` → `InboundBatchCoordinator` 回放，模拟取件、使用临时目录实际落盘，四次均产生两个独立事件。文字先封批启动 Run，文件单独提交遇到 `RUN_BUSY`。Gateway 的 `RECEIVED` 表示已收到文件，拒绝回执入队后才确认消费。现有拒绝重放路径见 `InboundPipeline` 与 `InboundStreamConsumer._process`。

2026-12-26 在 macOS 企微单聊补测。SDK 分发前的 8 条回调各有独立的 `msgid`、`headers.req_id` 和 `response_url`。同发与分开发送的字段结构相同，下载地址和解密信息只随文件到达。操作文件卡引用的样本仅有文字，运行时通过历史附件找到原文件。第五组 16 MiB 同发的文件晚到 1.982 秒，取件再耗时 0.926 秒，再次触发 F-01。证据见本地 `.data/acceptance/agent-run-effectiveness/evidence/task-035-wecom-protocol-20261226-000515/`。

全局静默改为 2 秒的回放使普通文字多等约 1.7 秒，仍有一组取件超时，并误合并了问候后 1.5 秒发送的独立文件。调整 Runtime 等待或补投最多能让文件成为下一条消息。已封批事件和执行中的 Run 输入必须固定。

对照本机 OpenClaw 的腾讯企微插件 `@wecom/wecom-openclaw-plugin@2026.6.23`，WebSocket 逐帧解析、取件，再按账号和会话串行处理。回放中先到的文字立即执行，晚到文件排到下一轮。串行队列能避免并发回复冲突，S-31 要求首轮就能读取文件，因此在 Connector 发布前合批。

**产品边界（OQ-07，2026-12-26 实施）。** 仅将明确要求处理随附文件的文字作为延长等待的提示。企微适配器在解析单独文字帧时判定一次，向批次登记入口传递布尔提示。判定要求同一指令有直接读取、提取或核对动作，以及指向本次随附文件的对象或具体文件属性。覆盖“请读取本条消息附件的前 64 个字符”和“请确认附件文件名和大小”。单独出现“文件”“附件”、历史引用、否定、生成或发送文件、工具说明、普通问候走原静默窗口。命令和不支持的载荷先走既有分流。保留原文，判定只影响计时。现有租户、通道、机器人、用户、会话组成的 route 和成员去重共同约束合批。命中指令却只发文字时会等待首帧至上限，同一路由上紧随的独立文件可能被合入。

**计时与一致性。** 批次沿用创建时冻结的 `im.inbound_batch_*`。复用 `inbound_batch_max_wait_ms` 作为每阶段上限 M，`inbound_batch_quiet_ms` 作为静默时间 Q。设置页按每阶段解释该值，并说明两阶段的总上界。执行顺序如下。

1. 只有新建、首帧为上述明确指令的批次等待首个媒体帧，最晚在建批后 M 封口。文字登记时直接记为就绪，帧保存原接收时间。普通文字按 Q 封口。文件先到、单帧图文、已有媒体的批次沿用已有的取件期限。
2. 首个媒体帧在期限内登记时，在批次锁内一次性把取件截止点设为登记时刻加 M，随登记保存对应的 UTC 截止时间。入队、等待下载名额和物化共用这一期限。后续帧、重投、重试均不能延长，两个阶段合计至多 2M。全部成员就绪后按 Q 与剩余期限较小值封口。
3. 登记、完成和定时器共用单调时钟，在锁内复核截止点和封口状态。恰好到点时先封原批，晚到的新消息独立登记，已登记成员的迟到完成按取件超时结算。复用原批次定时器唤醒及发布，释放批次锁后再等待或登记下一批。第二条文字、命令等待前批首次发布尝试结束。直接发布命令时再次校验持有的机器人租约。取件引用与任务按机器人和消息标识定位，提前封口时取消未完成的取件。
4. 首帧提示只用于当前持有者计时。恢复沿用 `_restore` 对已存成员的封口策略。已登记的媒体参与完整性校验，未见媒体时按原文字处理。沿用现有 journal、事件、回执和去重身份，部署与回滚均按已保存的实际成员恢复，无需数据库迁移或回填。

| 中断点 | 对外结果、重试和清理 | 验证 |
|---|---|---|
| 等待首帧期间无媒体、第二段文字、命令或接管 | 只有等待提示，按原文封口一次。晚到文件独立处理。命令无需等满窗口 | B-08、E-28 |
| 媒体已登记，下载失败、超限、排队超时或接管时尚未完成 | 复用整批失败回执，禁止纯文字或部分附件启动业务。释放取件名额，迟到完成不能重开。已写文件沿用不可变存储和既有清理 | E-28 |
| 事件循环延迟，计时器尚未执行 | 可控时钟复现旧逻辑在 301 ms 仍并入新文件、5.001 秒仍接受迟到完成。按锁内时刻决定归属与成败，测试覆盖截止点前、恰好到点和超时，验证发布一次 | B-08、E-28，自动化 |
| 发布确认中断或重复推送任一成员 | 重放原事件和成员身份，重复帧不触发二次下载或延长等待。发布确认后清理批次与索引 | S-31、E-28 |
| 独立文件到达时同会话仍忙 | 复用拒绝裁决与稳定回执键，入队失败保留补回执机会 | B-08 |

**性能、验证与回滚。** 只在适配器做有界的本地文本检查，批次保留常量级计时状态，沿用单计时器、现有容量和租户设置缓存。禁止新增模型调用、数据库往返、Redis 轮询及额外 journal 保存。回放基线每次拆批保存 8 次，修复后两成员合批保存 5 次。单条文字从 4 次降至 3 次，分别为登记、发布中和发布确认。自动化用可控时钟验证两阶段边界和同路由竞态，再用隔离 Redis、PG、HTTP 媒体源与企微协议探针验证单 Run、登记归属、可读内容与重复回调。覆盖 `tests/im_core/test_inbound_batch*.py`、`tests/im_connector/test_runtime_*.py`、`tests/gateway/test_wecom_sdk_wiring.py`、`tests/acceptance/im_gateway/test_connector_attachment_integrity.py`。对照相同负载下的普通文字封批、首回复、吞吐、批次驻留量与 journal 次数。复用已脱敏的批次原因和成员数。重点复核误匹配、窗口上界及接管时的完整性。异常时回退 Connector 构建并核对未完成批次。真实企微复测见 S-23、S-31，归 TASK-021。

### 3.5 数据设计

#### 3.5.1 存储与表
不新增业务表。复用 `runtime.tool_operation`、`runtime.run_continuation`、`runtime.tool_result_inbox`（仅 Worker Task 路径）、`runtime.canonical_event`、`control.artifact` 与 Artifact Store 不可变 key（`outbound/`）。

#### 3.5.2 迁移
- **FEAT-15 唯一迁移**（新 migration）：
  - `runtime.tool_operation` 新增显式物理列：`operation_kind`（枚举 TASK/LOCAL_SKILL，默认 TASK，带索引）、`execution_owner`（nullable）、`execution_epoch`（nullable int）、`execution_lease_until`（nullable timestamptz）、`result_event_id`（nullable UUID，按既有可空外键/逻辑引用约定）；过期扫描按 §3.5.3 使用活跃行部分索引，以及 `(tenant_id, run_id, source_tool_call_id)` 现有唯一约束继续生效。不修改 `ToolResultInbox` 约束/字段，不用 task_id 造假。
  - 迁移幂等、可预检：新列均有回退路径（drop column/constraint），历史行回填默认 `TASK`，不需要数据迁移。需通过 Spec Delta 记录执行归属/租约口径（arch/harness-arch、persistence/harness-data 相关规则）。
- 其他项不改 schema；A08 仅响应脱敏与前端文案；A13 仅受控读取出口/响应头，不改表；C04 更新 Skill ZIP 资产（A14 门禁后 creator/review 最终版本为 0.1.12，保留 0.1.7 回滚副本）。

#### 3.5.3 数据消费
- R07 过期扫描索引键为 `(execution_lease_until, id)`，谓词限定 LOCAL_SKILL、RUNNING、租约非空且未软删除。操作归属查询带 tenant_id、run_id，单次调用唯一性还包含 source_tool_call_id。用实际绑定参数和大量终态数据检查执行计划。扫描只投影必要身份，按租约和 id 作键集分页，处理有界批次后保留本轮扫描位置，到尾部再从头检查。游标仅调度，重启丢失允许重扫。
- 0070 经主干审核 0071、风险 0072 升至本地等待 0073，直接创建与 ORM 一致的活跃租约索引。降至 0072 前先停新领取、排空在途执行并执行降级预检。历史本地 0071 与主干审核 0071 结构不同，须单独核对。
- 批量续租/取消使用内存活跃注册表 + 一次批量查询/更新，避免 N 次往返。

### 3.6 接口设计

- **A08 API 行为变更**：`getAgent` 返回的 `runtime_config` 经后端 `sanitize_payload` 脱敏（与 `agent_snapshot` 同口径），敏感键原值不再出现在详情响应；前端只读展示/空态统一“未配置运行参数”；不新增字段/不改路由。
- **A13 受控接口**：模型凭据默认读取/列表投影仍只有 `configured`（无 `api_key`）；仅 ADMIN 既有 `GET /api/v1/model-credentials/{credential_id}?include_secret=true` 按需返回当前 `api_key`，响应 `Cache-Control: no-store`；不新增专用编辑端点；其他角色/默认读取返回不含 Key；审计/日志不落明文；需 Spec Delta 记录该受控出口。
- 模型可见工具接口：A09 两宿主描述/错误/回执及 DOCX/PDF/XLSX/PPTX/压缩包/文本抽取能力统一；A01 错误文本带最小示例；A10 默认页变化但字段不变；FEAT-15 不新增对外 API，等待态通过既有 RUN_WAITING_TOOL 事件可见。
- 内部端口：`AttachmentPort`（`muad_agent_tools.ports`）；FEAT-15 复用 `ContinuationPump`/`ToolOperation` 内部接口但新增显式 ownership 列与 canonical 完成事件；其他内部接口不暴露 HTTP。
- 系统 Skill CLI/协议：失败信封 stderr 最后一条 JSON + 非零退出；Review 退出码 0/1/2 不变；`skills/package.sh` 用法不变。

### 3.7 质量实现方案

#### 3.7.1 测试与回归
- A01–A03：pipeline/schema_problem 测试含嵌套/oneOf/required/无实例泄漏；draft_tools 覆盖 write/submit/import/delete 矩阵（缺省/0/负/合法/陈旧的语义）；`tests/agent_core/test_failure_state.py`/runtime failure_hint 覆盖 `SKILL_INVOCATION_INVALID` 与 zh/en 文案。
- A08/A13：后端 `test_audit.py`/agent API 测试断言详情响应不含 `runtime_config` 敏感原值；前端 component 测文案/空态/只读展示；A13 API 鉴权矩阵（匿名/非 ADMIN/ADMIN 编辑/列表无 Key）、`no-store`、日志/审计 canary 不含明文；前端编辑回显/仅修改时提交/留空保留原值测试更新旧断言。
- A09：共享工具单测 + 双宿主契约矩阵（定义/schema/错误/文案/图片引导/limit/cursor/owner scope；DOCX/PDF/XLSX/PPTX/压缩包/文本在 Runtime 与 Worker 同结果、同错误码/文案/限额，解析不阻塞事件循环、取消不返回迟到结果、实例缓存隔离、Runtime `search_attachment` 共用异步抽取与缓存；测试锁定解析仅经共享包进程级专用有界线程池执行（固定并发常量、不占用默认执行器/线程池，并发上限不被突破）；常量/归档 helper 单一来源与引用迁移（Runtime 删除重复 pyproject 依赖与副本，架构测试断言解析库只在共享包声明且无顶层 import，`uv.lock` 同步）；Worker 依赖/镜像包含解析库、启动 import/镜像体积基线；`tests/architecture/test_agent_tools_boundaries.py` 通过；import 迁移全量编译/测试。
- A10：分页默认/显式/空页/超长行/字节截断边界测试；真实模型 A/B 留档（A11 已移出，不新增摘要跳过测试/字段）。
- I：输出登记/append/离线发布/孤儿清理回归 + 内存峰值/篡改/失败清理/symlink/取消测试；I04 并发测量、I07 共享树测量；复制内核路径仅净收益时加性能对照。
- C：`tests/skills/self_skill_review/test_check.py` 按冻结规则补齐正反例（error vs warning/启发式；合法包装/动态/纯知识包不误报）；模板/Creator/Import/Runtime 端到端契约测试；重打包摘要一致、保留 0.1.7 副本、导入闭环。
- A14/A15：门禁文案稳定关键词回归、发布包 0.1.12 确定性构建与回滚夹具回归；provider complete/stream 总超时、全局 60s 上限、模型预算层级、runner 与配置盘点回归。
- FEAT-15：单测短 Sync 无新 DB/等待事件；长 Sync 转等待/CAS/owner-epoch fencing/取消跨 Pod/崩溃过期/关闭清理/结果按 tool_call_id 重建 TOOL 消息/不重复产物；真实 PG/Redis/多 Runtime 故障注入；资源/并发测试。FEAT-16 pyc 生成/缓存版本不匹配/损坏降级/只读不写；FEAT-19 批量操作计数/250ms cadence/Redis 故障/锁序与死锁/失败隔离；FEAT-21 harness 可复跑。

#### 3.7.2 性能与资源
- 对照本地基线（I02 hash 2.0×、I05 1.0×、I06 2.0×、100 小文件、16 MiB）：I02 默认保持流式双检并记录指标，不新增内存；I05/I06 峰值与文件大小解耦；A10 仍 24KiB 上限；A09 依赖单一来源、函数内延迟 import，不增加模块导入/启动成本，文档解析并发有界且不挤占默认线程池/心跳（记录解析排队/耗时/CPU/RSS/镜像大小）；FEAT-15 短 Sync 无新增 DB IO，长 Sync 增加一次转等待短事务与恢复所需事实；FEAT-19 每 tick 正常路径的 Redis/PG 调用按到期项分批，单组往返为 O(⌈N / chunk_size⌉)；任何改动不得增加正常路径逐调用 DB 往返或降低默认并发。
- 规范阻塞最优设计时提 Spec Delta（FEAT-15 ownership、A13 受控出口、必要时 I02 单遍证明口径），不保留双套实现。

#### 3.7.3 可观测性
- 复用 `metrics.py` catalog，新增低基数指标：输出分段/双哈希/内存、文档解析排队/耗时/失败与并发等待、预编译状态、批量 tick/batch size/失败、本地长等待 state/退出原因、模型凭据单次编辑回显审计（只记事件不记 Key）；禁止 UUID/路径/正文/密钥进 label/日志；导出视图增加分页/阶段统计；warning 可见降级。

---

#### 3.7.4 PERF 验收口径与决策

`long_io_skill_profile.py` 按受控租户及预期 Run 集合参数化批查状态，核对数量、唯一性、SSE 终态、流式首增量、工具业务结论、HTTP 收发、有效提交字节及预期等待恢复。输出按成功提交去重。提前 EOF 不计成功耗时。报告分别给出结构完整、业务通过、采样缺失与失败原因。异常退出也停止采样并释放资源。用 `test_long_io_skill_profile.py` 覆盖失败退出码和原始报告。

用相同测量端对 07753120 和候选版本交替重复测试，记录提交、差异、profile、数据量、预热、样本、镜像、资源和存储。先测空载噪声，再比较短 Sync、普通 JOIN、长 IO 混合聊天、集中完成、大附件和历史积压。故障负载单列。预览截断和高并发样本缺失均不能计成功。R02 评审估算的 25 条相关 SQL 用于定位，实际采集每成功请求 SQL、事务、缓存命中、块读取与写脏、临时页、WAL、锁和连接池等待。分开呈现物理与逻辑 I/O、总量及归一化数据。验收要求单位 PG 总 I/O 明显下降，普通 JOIN 往返和低负载 Redis 请求不增加，短 Sync 无新增等待写入。比较吞吐、成功率、首增量及完成 P95/P99、RSS、CPU、事件循环与 NFS，按目标 SLO 及重复测量排除退化。目标环境或样本不足时结论待验证。

## 4. 部署与运维

### 4.1 部署架构
无新部署单元/服务；Runtime/Worker 现有镜像内代码变更与一次迁移（3.5.2）；C04 更新两个系统 Skill ZIP 资产并随发布包/导入流程生效。

### 4.2 发布与回滚
- 先发布代码/迁移（向后兼容旧行），再重建并发布系统 Skill（A14 门禁后最终为 0.1.12，保留 0.1.7 供导入/回滚）；I02/关键性能改动以指标验证，若同环境 P95 退化 >5% 复测/回滚开关到原路径（不保留双写）。
- V03 在目标预发执行在途任务排空、滚动发布、回滚和共享数据核验。

### 4.3 监控告警
阶段指标、文档解析排队/耗时/失败、预编译降级、批量续租失败、等待态数量/时长、输出登记排队/背压/零拷贝回退；Grafana/日志沿用现有 catalog。

### 4.4 数据迁移
执行 §3.5.2 归属列迁移与 §3.5.3 索引演进，分别记录升级、重试与降级验证。

---

## 5. 风险与依赖

- 依赖：真实 NFS/RWX 与 1C/2Gi cgroup（V01）；Redis/PG 隔离栈；企微回执（V02）；FEAT-21 harness 先建。
- 风险与控制：见 PRD RISK-01–RISK-12 保留项与 DESIGN-RISK-01 I02 默认流式双检，单遍仅 spike；DESIGN-RISK-02 FEAT-15 长执行本地等待的显式 ownership/fencing/取消/崩溃/关闭与 trust 持久化；DESIGN-RISK-03 A09 共享抽取器使 Worker 领取解析依赖，镜像体积/启动 import 与不可信文档解析资源开销需实测；依赖只在共享包声明、函数内延迟 import、读取/解析限额不变、解析仅经共享包进程级专用有界线程池（固定常量、不新增平台配置）、取消/期限/租约与双宿主契约测试；DESIGN-RISK-04 A13 编辑回显的受控出口/日志审计 canary 与 Spec Delta。

**评审最值得挑战的 2 个假设**：
1. **FEAT-15 的 Worker JOIN 拒绝理由与本地长执行路径**：若评审要求复用 Worker JOIN，需补齐 ToolResult 级消费语义、Task artifact 归属与 Worker 容量评估；本地路径的 grace 阈值、显式 ownership 列迁移与 canonical 工具完成事件重建需确认最小且不违反 `harness-data#RULE-001/data-001`。
2. **A09 共享抽取器依赖与资源边界**：依赖只在 `packages/agent-tools/pyproject.toml` 声明、Runtime 删除重复声明、解析库函数内延迟 import；解析在共享包进程级专用有界线程池执行器（固定常量、不新增平台配置）上运行，共用读取/解析上限、错误映射、按实例缓存与取消/期限/租约约束，并验证 Worker 镜像体积/启动 import 与混合负载下心跳不受影响。

### 5.3 未决问题

| 编号 | 问题 | 阻塞 | Owner |
|---|---|---|---|
| OQ-01 | 生产长 IO 画像/目标 N | 否（先相对 A/B） | 产品/容量 |
| OQ-02 | Sync vs 异步交付语义（ASYNC 已移出本需求） | 否（默认 Sync） | 产品 |
| OQ-03 | 是否接受 warm runner | 否（默认只做 pyc） | 安全/架构 |
| OQ-04 | 输出信任持久形态 | 否（已按 §3.4.4/§3.5.2 定案：显式 ownership 列 + trust 事实随转等待事务持久化、恢复时按受信根重新校验） | 后端 |
| OQ-05 | Worker 容量优化另立 | 否 | 产品/容量 |
| OQ-06 | 零工具摘要跳过门槛（不能有功能损失/缺陷，仅接受无损方案；A11/FEAT-13 已移出，转后续独立需求） | 否（后续独立需求） | 产品 |
| OQ-07 | 2026-12-26 真实回调验证后按开始编码指令采用 §3.4.7 定向等待，每阶段 M、合计至多 2M | 否，已按该方案实施 | 通过 S-31、B-08、E-28 复核同路由误合并和延迟 |

---

### 5.4 联合整改优先复核的三个风险

| 风险与取舍 | 责任与阻塞范围 |
|---|---|
| R02/R05 以来源完成事件关联整轮引用，避免改写完成事件。需证明跨 Pod 重领不会重复外置，且不放大历史读量 | Runtime 负责人，设计确认后实施，故障注入通过前阻塞合入 |
| R06 本地截止只触发保守停止。进程树未退出时的资源隔离需真实沙箱验证 | Runtime 与平台运维，阻塞关闭与失约验收 |
| R07/PERF 索引实际选择和目标 NFS 容量受部署状态影响。核对 Alembic head、参数化计划和目标并发 | 数据库与容量负责人，部署状态阻塞迁移执行，目标环境阻塞 V01 结论 |

## 6. 需求追溯矩阵

| 需求 | 设计章节 | 关键不变量/验证 |
|---|---|---|
| A01 | 3.3.1 | RULE-01 / S-01、E-01 |
| A02 | 3.3.1 | RULE-02 / S-02、E-02 |
| A03 | 3.3.1 | RULE-03 / S-03、E-03 |
| A08 | 3.3.5 + 前端设计 | RULE-12 / S-04、E-04（API 脱敏行为变更） |
| A09 | 3.3.2 | RULE-04 / S-05、S-25、E-05、B-01 |
| A10 | 3.3.3 | RULE-05 / S-06、E-06 |
| I01–I07 | 3.3.4、3.4.3、3.5 | RULE-06/07/12 / S-08–S-13、E-08/E-09 |
| C01–C04 | 3.3.6 | RULE-08/09 / S-14–S-17、E-10–E-12 |
| FEAT-15 | 3.3.4、3.4.4、3.5.2 | RULE-10/12 / S-18、S-27、E-13/E-14、B-02 |
| A13 | 3.3.10、前端设计 | RULE-12 / S-26、E-18 |
| FEAT-16 | 3.3.7 | S-19、E-15 |
| FEAT-19 | 3.3.8 | RULE-11 / S-20、E-16 |
| FEAT-21 | 3.3.9、3.7.3 | S-21、B-03 |
| V01–V03 | 4.1、4.2、5 | S-22–S-24 |

### 6.1 Spec 合规矩阵

| Spec / Rule | 设计落点 | 验证 |
|---|---|---|
| arch/harness-arch#RULE-arch-001 / RULE-001 | A09 包收敛 `packages/agent-tools`、不依赖 app/IO；FEAT-15 任意 Pod claim/恢复 | 架构测试、S-18/E-14 |
| arch/harness-arch#RULE-003/005/006/007/010/011/012 | A01–A03 结构化失败/提示；FEAT-15/19 等待/失败/批处理语义 | S-01–S-03、S-18–S-20、E-13/E-16 |
| arch/harness-arch#RULE-008 | 现有上下文压缩边界与 `ContextPlan`/`fit_history` 不退化（A11 已移出，不新增跳过） | S-06/E-06、A10 回归 |
| arch/harness-arch#RULE-014 | FEAT-19 批处理不改变 PG 权威/Redis hint 定位 | S-20/E-16 |
| arch/harness-arch Conventions（执行归属/断流/工具并发） | FEAT-15 释槽续跑绑定 PG claim/continuation；不绑 SSE | S-18/E-14 |
| artifact/harness-skill#RULE-skill-001/RULE-002 | I01–I07 不可变发布、staging/outbound 清理不变 | S-09/E-08/E-09 |
| artifact/harness-skill#RULE-004/005/006/007/011/012/014/015/019/020 | C01–C04 契约/信封/输出边界；A10 分页语义；A09 owner scope | S-05/S-14–S-17/E-10/E-11 |
| artifact/harness-skill#RULE-010 | A09 共享附件工具与 tenant + task execution 限定 | S-05/E-05 |
| snapshot/harness-snapshot#RULE-snapshot-001 / RULE-001/005/007 | FEAT-15 持久检查点/恢复不复用当前定义、不重做未知外部操作 | S-18/E-14/B-02 |
| worker/harness-worker#RULE-worker-001/001/005/009 | FEAT-15/19 与既有 PG 权威/租约/Worker 语义一致（不修改 Worker ASYNC 功能） | S-20/E-16 |
| logging/harness-log#RULE-log-001 | 新指标/日志低基数脱敏；降级 warning 可见 | 3.7.3、S-21 |
| test/harness-test#RULE-test-001 | 真实 PG/Redis/HTTP 边界集成 + 容量回归 | 3.7.1、S-21/B-03 |
| secret/harness-secret#RULE-secret-001/001 | C01–C03 业务配置/密钥不按平台凭据拒绝；日志/导出脱敏；A13 模型 Key 仅 ADMIN 编辑受控出口并需 Spec Delta | S-14–S-16/E-10、S-26/E-18 |
| persistence/harness-data#RULE-data-001/RULE-001 | FEAT-15 显式物理 ownership/lease/fencing 列与唯一约束，不复用 task 身份 | S-18/E-14 |
| ui/harness-ui、i18n/harness-i18n、frontend/harness-frontend | 前端设计 A08/A13 文案/只读展示/编辑回显/无新路由 | S-04/E-04、S-26/E-18 |

---

### 6.2 联合整改补充规范映射

执行边界见[任务文档](agent-run-effectiveness.md)。R07 的索引迁移与逐行恢复分别由 TASK-017、033 验证。TASK-032 负责 R11，TASK-034 负责 R08。

| 执行阶段 | TASK 顺序 | 验收重点 |
|---|---|---|
| 测量 | 019 | PERF 校正失败判定，业务改动前留基线 |
| 生命周期 | 016 → 017 → 018 → 024 → 028 → 032 | R01 调度、R07 索引前置、R06 停止、R09 配额与节拍、R11 占位 |
| 持久化与恢复 | 008 → 023 → 033 → 034 | R02 执行权、R05 整轮正文、R07 恢复、R08 等待查询 |
| 输入与诊断 | 006 → 001 → 003 → 012 → 014 | R03、R04、R10、R12 源码与发布包 |
| 企微入站 | 035 → 021 | §3.4.7 F-01 修复与自动化回归，V02 真实企微复测 |
| 联验 | 020、021 → 022 | V01 目标性能和 V02 企微均通过后执行 V03 发布回滚 |


| Spec / Rule | 落点 | 验证 |
|---|---|---|
| time/harness-time#RULE-002 | R01、R02、R06、R07 锁后 PG 裁决 | E-20、E-21、E-23、E-25 |
| snapshot/harness-snapshot#RULE-003/004/006/008/009/011 | R02、R05、R06、R08、R10 事实、预算、异常与清理 | S-29、S-30、B-05、E-23、E-24 |
| artifact/harness-skill#RULE-003/008/018 | R02、R03、R05 核属、完整正文、不可变登记 | E-23、E-26、B-05 |
| worker/harness-worker#RULE-002/007/008/010/015 | R06、R09、R10、R11 交互、契约与重放边界 | B-04、S-30、E-21、E-22 |
| test/harness-test#RULE-test-001 / RULE-002 | PERF 与故障场景真实边界，异步收口有界等待 | S-21、S-22、E-27 |
| arch/harness-arch#RULE-001/002、im/harness-im#RULE-im-002 | §3.4.7 渠道文本判定在适配器，共享包只认计时提示 | S-31、B-08、架构测试 |
| im/harness-im#RULE-010/017、logging/harness-log#RULE-log-001 | §3.4.7 同路由有界聚合、完整性、拒绝回执与日志脱敏 | S-31、E-28 |
| test/harness-test#RULE-test-001/002 | §3.4.7 隔离数据存储、真实 HTTP 与有界等待发布确认 | S-31、B-08、E-28 |

## 附录：术语表

| 术语 | 定义 |
|---|---|
| AttachmentPort | `muad_agent_tools.ports` 中附件读取窄端口，屏蔽宿主存储/归属差异；文档抽取由共享 handler/抽取器统一实现 |
| LocalSkillSupervisor | Runtime 内管理超过 grace 的长执行 Sync Skill 子进程、显式 owner/epoch/lease fencing、取消/崩溃/关闭与结果落库的后台监督器；短 Sync 不经过它 |
| Cell/Plan | `ContextPlan`、`fit_history`、summary/material 的既有压缩模型 |
| Trust fact | Skill 输出可登记性的持久事实（路径/checksum/执行归属），替代进程内 `_TRUST_REGISTRY` 跨 Pod 依赖 |

*文档结束*
