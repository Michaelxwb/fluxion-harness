# Agent Run Effectiveness 联合代码评审整改方案

2026-12-25 · 评审基线 `07753120` 与当日未提交工作区 · 状态 **评审结论已合并，整改与验收待执行**

[需求](agent-run-effectiveness.prd.md) · [后端设计](agent-run-effectiveness.backend.design.md) · [前期需求复核](agent-run-effectiveness.review.md) · [任务及 Spec Delta](agent-run-effectiveness.md) · [人工场景](agent-run-effectiveness.scenarios.md) · [本地基线](agent-run-effectiveness.baseline.md)

## 1. 合入判断与证据边界

**暂缓合入。** 优先解决续租请求无法结束、失效执行仍可提交产物、文档排队及错误提示内存放大、续跑丢失工具正文五类 P0 风险。P1 需补齐恢复、取消、审计及数据库成本验证。性能结论以同负载 A/B 原始测量为准。

本次整合 Codex 首轮 14 项发现与 OpenCode 的 6 项主要发现、4 项次要发现。下表 C 表示首轮编号，O 表示 OpenCode 编号，O次按原文次序排列。R01–R12 是本文件的整改编号，与任务文档已有 R-01 等历史编号独立。TASK 列标明关联实现及回归范围，任务执行与状态以原任务文档为准。

| 编号 | 优先级 | 整改目标 | 评审来源 | 关联 TASK |
|---|---|---|---|---|
| R01 | P0 | 续租到期必结束，统一调度与降级 | C1、C12 | 016、024、027 |
| R02 | P0 | 产物与结果提交受执行权保护，减少重复 SQL | C2、C7 | 008、017、018、023 |
| R03 | P0 | 文档读取前限流，解析卡死可观测 | C3、O次3 | 006 |
| R04 | P0 | 限制 Schema 示例生成成本并保证合法 | C4、C13 | 001 |
| R05 | P0 | 同轮恢复正文完整，整轮预算一致 | C5、O2 | 017、018、023 |
| R06 | P1 | 失约停止、取消传播及关闭有界 | C6、O6 | 016、018、023 |
| R07 | P1 | 缩小活跃索引，阻止过期恢复饥饿 | C8、O3 | 017、018、022 |
| R08 | P1 | 消除等待与领取的重复查询 | C9 | 017、018 |
| R09 | P1 | 隔离后台配额，恢复 Worker 取消检查节拍 | C10、C11 | 016、018、024、028 |
| R10 | P1 | 贯通契约错误、审计、收尾和导出 | O1 | 003、013 |
| R11 | P1 | 统一人机交互与本地等待的占位释放 | O4 | 018 |
| R12 | P2 | 修正静态误报及两项 P3 边界 | O5、O次1、O次2 | 012、014、025、026、029 |
| PERF | 验收 | 修复容量测量并证明单位 PG I/O 下降、性能无退化 | C14 | 010、019、020、022 |

**已知发布影响 O次4。** 失败信封按 `ok=false` 和嵌套 `error` 契约执行。存量业务包若仍发旧结构，可能归入 `SKILL_OUTPUT_CONTRACT_VIOLATION`。按[业务 Skill 整改计划](../../../../docs/规划/20-生产业务Skill整改计划.md)核对包版本和发布顺序，平台保持单一解析契约。

**证据口径。** 首轮对 180 个变更文件进行审查，分两批运行 190 和 289 项定向测试，均通过。OpenCode 报告另有 324 项通过，两组范围重叠，分别记录。下文“复现”指当时使用实际函数或受控协程得到的行为，“静态”指调用链或 SQL 推导。既有绿测、微实验和本地模拟均不能代替整改后验收。工作区可变，复测需记录候选版本和差异摘要。

## 2. 实施顺序与共用约束

1. **固定基线。** 先修 PERF 的结果判定和采样口径，用相同测量端记录基线。每项先补能触发原问题的失败用例。
2. **执行生命周期。** R01 → R06，联动 R09 和 R11。统一到期、取消、释放责任，先验证单条故障对同批健康项的影响。
3. **持久化与恢复。** R02 → R05，联动 R07、R08。用真实 PG 验证并发、崩溃窗口和锁序，逐阶段记录 SQL 与事务成本。
4. **输入与诊断。** R03、R04、R10、R12 可独立实施。共享能力由一个模块维护，系统 Skill 规则改动需同步验证发布包。
5. **联验。** 复跑相关声明测试与人工场景，执行 PERF 对照及发布回滚验证，按第 5 节留证。

遵守租户隔离、参数化 SQL、明确类型和异常处理。新增或重写函数单一职责且不超过 50 行。首轮静态统计有 41 个新增 Python 函数超限，重点包括两套续租、交接、产物引用扫描、容量脚本和自检器。先合并重复算法、删除冗余分支，再按业务职责拆分。沿用已有接口和依赖，避免兼容分支、双写、独立轮询服务及无测量依据的新配置。

执行契约、历史和压缩预算取自冻结快照。数据库按租户和执行身份裁决，租约以锁后 PG 时间为准。保留审计、事件、输出双检、沙箱隔离与既有并发能力。涉及已接受规则的修订，通过原需求的 Spec Delta 记录实际契约，遵循项目规范格式，具体阈值由代码和配置持有。

## 3. 整改设计与回归要求

### R01 · 批量续租到期与调度复用

**复现。** Worker 过期请求连续处理 4 轮，每轮队列仍有 1 项，Future 未完成，PG 操作数为 0。批量失败后，未拿到信号量的请求携原 deadline 重排。下一轮等待预算已耗尽，任务尚未调度就再次延期。Worker 外层重试卡在 Future 上。Runtime 有相同重排逻辑，另有外层超时保护。

**整改。** 在取批前和重新入队前剔除已取消、已结束、已到期的等待方。过期者收到明确超时，每个等待方只结算一次。同键合并保留各自截止时间，早到期项不能拖垮健康项。保留健康结果即时交付、有界逐行降级和剩余预算内的公平排队。将两份 216/228 行的调度算法收敛到共享实现，复用 TickBatcher，宿主只提供执行身份、SQL、结果解释和指标。删除通过实例字典和方法身份选择测试路径的分支。

**验收。** 覆盖入队即过期、等待信号量过期、前批耗尽预算、同键不同期限、慢行与健康行混合、取消和关闭。断言等待方有界完成、无反复唤醒、无无效 SQL、失约执行停止。运行 S-20。

**定位。** Runtime `run_service.py::RunTickCoordinator`，Worker `worker/service.py::TaskHeartbeatBatcher`，`muad_common/tick_batcher.py`。回归 `test_process_tick_batcher.py`、`test_task_heartbeat_folding.py`。

### R02 · 执行权校验与产物提交

**静态。** 旧执行先校验并结束事务，随后在文件暂存期间可能失约。产物写事务仅持产物锁，独立提交后才在结果事务重新验证。若此时崩溃，补偿无法执行。现有用例已覆盖拒绝后删除，仍缺提交窗口崩溃验证。

正常带审计成功路径中，前置校验、保存 trust、提交结果三次调用 `_lock_fenced_operation`。每次读取 operation 和 Run、锁 conversation / Run / continuation、重锁 operation 并读 PG 时间，静态合计 3 × 7 条。成功后仍走 aborted audit，另有约 4 条。合计约 25 条相关 SQL，64 个集中完成约 1,600 条，尚未包含实际写入、探测和领取。该估算只用于定位，物理 I/O 见 PERF。

**整改。** 文件读取、校验、暂存放在事务外。复用 OutputArtifactWriter 及已有 session 写入入口，发布登记时在同一短事务检查租户、Run 等待状态、取消、期限、operation 身份、owner、epoch、租约和结果幂等性。按统一锁序取得必要锁。大文件复制期间不占连接。保留崩溃恢复所需 trust 和提交回执丢失后的核实，核实结果未知时保留可能已被引用的产物。

合并重复前置读取，复用可信 run_id 并校验关联，按需锁 continuation。成功或已核实提交后跳过 aborted audit。失败清理按当前执行精确定位，避免每次遍历所有 writer 或反复全文扫描 JSON。删除补偿分支前证明所有失败窗口均有替代保护。

**验收。** 在暂存后、发布前、登记提交后、结果提交回执丢失时分别注入取消、失约、进程中断。断言旧执行无法新增有效登记，合法已提交产物不被误删，重试只有一条结果和审计。核对同路径重复登记、同大小改写、跨租户及共享引用。记录 SQL、锁等待和连接占用。运行 S-08、S-09、S-18、S-27。

**定位。** `local_skill_supervisor.py::_complete_and_commit/_finish_entry`、`async_tools/local_skill_wait.py`、`attachments/output_service.py`、`attachments/tool_results.py`。回归 `test_local_skill_wait.py`、`test_artifact_output_registration.py`、`test_output_registration_performance.py`。

### R03 · 文档加载前背压

**复现。** 阻塞两个解析线程后并发发起 20 个请求，20 个 loader 均已运行，18 个任务在队列中持有正文。按单件 50 MiB 估算，40 件约占 1.95 GiB，尚未计入解析对象和解压结果。

**整改。** 在共享 AttachmentExtractor 缓存未命中后、调用 loader 前取得进程级解析许可。排队仅保留元数据，复用现有解析容量。区分排队、读取和实际解析耗时。调用者超时或取消后，已运行的线程须在真正返回后归还许可，尚未开始的任务可撤销。所有解析线程卡死时快速失败，暴露卡死数、持续时间和恢复操作，明确持续不返回时需重启受影响进程。

**验收。** 阻塞解析器并发请求，断言读取数受许可约束、排队取消不读文件、超时不提前放行、线程返回后恢复服务。验证缓存命中、读取失败、图片和纯文本路径，测 Runtime/Worker 峰值 RSS 与短请求延迟。运行 S-25。

**定位。** `muad_agent_tools/shared/attachments.py::AttachmentExtractor.extract`。回归 `test_shared_attachment_tools.py`、`test_attachment_tools.py`、`test_attachment_resolver.py`。

### R04 · Schema 错误提示的成本与正确性

**复现。** minItems 为 10,000 时生成 30,066 字符错误，minLength 为 100,000 时生成 100,068 字符。正则重复先完整分配再截断。整数 minimum=1 且 multipleOf=5 时提示示例 1，违反原 Schema。

**整改。** 保留严格入参校验。优先使用可公开的合法示例和简单候选，分配前限制字符串、集合、深度、候选数量与总输出字节。复用已有 JSON Schema 校验语义验证候选，复杂或无法安全验证时只描述约束。删除依赖私有正则解析器的反向生成和重复推导。错误消息禁止泄漏实例值、凭据或原始第三方响应。

**验收。** 覆盖大长度、嵌套数组、正则重复、组合约束、无效默认值、multipleOf 及敏感值。逐个校验展示的例子，检查错误正文上界、分配峰值和事件循环延迟。回归 `muad_agent_core/tools/pipeline.py::schema_problem` 与 `test_tool_execution_pipeline.py`。

### R05 · 续跑正文完整性与整轮预算

**复现。** 默认单条阈值和整轮预算均为 8,192 B，预览头尾合计 4,096 B。6,006 B 的结果在 canonical content 中完整，恢复函数只读到 4,115 字符预览，丢失中间内容。4,096 B 完整，4,097 B 和 8,192 B 已有损。另以 4 条各 7,000 B 的结果验证，整轮算法选出 3 条外置，当前逐条计算选出 0 条。两项分别影响内容正确性和内联成本。

**整改。** 当前未消费回合优先复用已持久化的完整正文或有效外置引用。按 assistant 回合和 tool_call_id 聚合短工具、本地长 Skill 的结果，使用快照预算与共享 `select_round_persists` 一次决策，保持顺序、去重、跟随消息及必须内联工具语义。保留普通历史的有界加载，避免为了修复预览直接下调外置阈值或逐条回查。若外置失败，整批回滚并保留完整内联正文，记录 warning 和失败指标，Run 继续。

**验收。** 测 4,095/4,096/4,097、6,006、8,191/8,192/8,193 B 及多字节字符，另测非默认冻结预算。在中间放唯一标记，断言恢复后下一次真实模型请求可获取完整结果。覆盖同轮长短混合、乱序完成、既有引用、第二条外置失败及重复恢复。核对单条和整轮预算、结果仅消费一次。运行 S-18、S-27。

**定位。** `agent/runner.py`、`skill_tools.py::_finalize_local_completion`、`local_skill_wait.py::local_skill_result_payload`、`context_builder.py::_tool_message_content`、`executor.py::ToolCallRecorder.finish_round`。回归 `test_runner.py`、`test_local_skill_wait.py`、`test_artifact_results.py`。

### R06 · 失约、取消传播与关闭

**静态与复现。** 探测、续租持续失败时仅安排下一轮重试，旧进程可能越过租约继续产生外部副作用。取消等待子任务的 supervisor 时，`_collect_task` 将外层取消作为普通返回值交付。忽略取消的协程在 10 ms 超时后的 50 ms 仍未结束等待。`wait_for` 会等待取消清理，`close` 后续 gather 也缺总预算。已确认关闭可能超时，尚未证实活进程必然被提前释放资源。

**整改。** 以最近一次成功领取或续租建立保守的单调时钟停止边界，计入请求往返和停止余量。失败不得延长本地执行权。复用 SourceSegmentSupervisor 的停止机制和已有进程组终止路径。区分父任务取消与子任务取消，父取消清理后向上传播。停止、强制终止、确认退出和资源清理共用绝对截止时间。无法确认退出时保留资源隔离、记录失败并交给已有回收机制，禁止旧执行继续写入或重放未知副作用。

**验收。** 注入 PG 持续不可用、短暂恢复、跨 Pod 取消、父子任务分别取消、子进程忽略终止和关闭期间重复取消。验证进程树停止时间、无越权提交、workspace/egress 释放顺序及恰好一次释放。运行 S-18、S-20、S-24。

**定位。** `local_skill_supervisor.py::_probe/_renew_due/_collect_task/_finish_entry/close`、`egress_segment_supervisor.py`。回归 `test_local_skill_wait.py`、`test_egress_segment_supervisor.py`、`test_configured_egress.py`。

### R07 · 过期扫描索引与逐行恢复

**静态。** 0071 的部分索引只要求租约非空且未删除，终态 operation 保留租约时间，历史行继续占索引。恢复按租约时间和 id 取首批，单行异常会中断循环。缺失或软删除 Run 时原样返回，若首批 64 条均为孤儿，后续正常记录持续饥饿。多实例重复选取的竞争成本待测。

**整改。** 让 ORM 和迁移索引与活跃 LOCAL_SKILL、RUNNING、租约非空、未删除的筛选及排序匹配。验证真实参数化查询的执行计划。按迁移实际部署状态选择变更方式，已部署环境通过后续迁移更新。扫描只取必要身份字段。复用 `expire_runs` 的逐候选隔离，回滚单条异常并记录原因。重新检查租户、源 Run 和锁后租约，已确认孤儿按既有终态语义收口。持续异常需保证后续批次能越过坏行。保持既有锁序，避免扫描时先锁 operation 再反向等待 Run。

**验收。** 构造首行异常、整批孤儿、超过一批的持续坏行、扫描后已续租、多实例争抢和结果已存在等场景。健康记录有界推进，已有结果不重复，未知执行不自动重放。用大量终态和少量活跃行运行 `EXPLAIN (ANALYZE, BUFFERS)`，记录扫描行数、过滤行数、页访问和索引尺寸。运行 S-18、S-24。

**定位。** `migrations/versions/0073_local_skill_wait_foundation.py`、`infrastructure/models/async_tools.py`、`async_tools/local_skill_wait.py::recover_expired_local_skills`。回归 `test_local_skill_wait_foundation.py`、`test_local_skill_wait.py`。

### R08 · 等待判定与领取查询

**静态。** 普通 JOIN 无可消费结果时，`try_wait`、`has_ready`、`_has_local_skill_result` 可连续三次判断同一 pending local 状态。`_has_dependency` 已加载并锁定整批 operation，随后又单查本地等待，另有整行 checkpoint refresh。

**整改。** 在同一事务内只取必要列，一次得到 JOIN 依赖与本地等待状态。复用 readiness 谓词表达 inbox、事件、结果水位和待完成依赖，扫描与锁后领取使用一致语义。保留跨事务的权威复核及数据库计算的实际水位，仅消除同一锁定范围的重复读。

**验收。** 对无依赖、普通 JOIN、部分本地完成、全部完成、其它事件提前到达、过期与重复领取分别断言状态和 SQL 次数。普通 JOIN 往返不高于基线，任一本地依赖未完成时不得提前唤醒。回归 `async_tools/continuation_service.py`、`test_local_skill_wait.py` 及已有 continuation 测试。

### R09 · 后台配额与 Worker 探测节拍

**静态。** `operations.py::_capacity` 按活跃状态统计，LOCAL_SKILL 的 RUNNING 行也消耗后台 Task 配额。默认配额下，同轮 4 个本地长 Skill 可挡住首个后台提交。Worker 默认每 2 秒消费一次 hint，批处理却每 250 ms 读取，用单 Store、单活跃任务估算，Redis 请求由每秒 0.5 次增至约 4 次。高并发批量收益需单独测量。

**整改。** 后台配额查询限定租户、Run、TASK 类型和有效活跃状态。Worker 的 Redis 到期节拍取现有任务取消检查配置，调度唤醒与实际 MGET 分开，保留 PG 权威确认及断 Redis 降级。Runtime 的本地取消时限独立验证。

**验收。** 混合本地长 Skill 与后台任务，测试配额下界、恰好满额、超额和跨租户隔离。以 1、2、8、64 个活跃任务验证正常、频繁 wake、Redis 慢响应和不可用时的实际命令数、取消 P95 与续租成功率。低负载请求量不增加，高负载保留合批收益。运行 S-20。

**定位。** `async_tools/operations.py::_capacity`、Worker `worker/service.py::_on_tick/_heartbeat`。回归 `test_task_heartbeat_folding.py`、`test_task_cancel.py`、`test_local_skill_wait.py`。

### R10 · 契约错误诊断与责任归属

**复现。** 缺失契约时异常 detail 有 CONTRACT_MISSING、REIMPORT_SKILL，`_audit_diagnostic(exc.outcome())` 返回空。failure_hint 缺 detail 时责任人为空，传入该事实后为 ADMIN。模型可见的错误正文和结构化审计走不同路径，直接测试提示函数无法覆盖传递缺口。

**整改。** 在 agent-core 统一投影受信 SkillContractError 的 reason、repair 等允许字段，复用现有 diagnostic 和审计字段。Runtime、异步提交、Worker 的异常转换保留同一事实。包缺失或无效归管理员修复，输入错误保留可修正语义。核对 action_owner 对停止、重试和后续交互的影响。禁止把任意工具 detail、入参或第三方原文透传到审计。无需新增查库。

**验收。** 通过真实 pipeline → audit → finalization → 导出验证缺失、非法、可修正输入和未知原因，覆盖中英文、检查点恢复、重试归属以及敏感值反查。运行 S-16。

**定位。** `skill/invocation.py`、`tools/result.py::ToolError.outcome`、`failures.py`、Runtime `executor.py::_audit_diagnostic`、`finalization/render.py`、Worker `application/agentic/tools.py`。回归 `test_failure_hints.py`、`test_tool_execution_pipeline.py`、`test_skill_failure_envelope_contract.py`。

### R11 · Memory、Human 与本地 Skill 的互斥占位

**静态。** `MemoryConfirmationService.propose` 先后持有 SuspensionSlot 与 human reservation，多条分支手动释放。取消、非预期异常或第二次申请中断可能遗留占位，影响同轮后续提问和长 Skill 交接。

**整改。** 复用已有 SuspensionSlot 和本地等待协调逻辑，集中管理申请、成功移交、异常释放。在第一次申请成功后立即进入受保护范围。仅成功暂存的请求转交 suspend 释放，其余退出路径清理已取得的资源并传播原异常。保留同轮多个本地 Skill 共存与人机交互互斥。

**验收。** 分别在两次申请之间、事务内、提交失败、暂存成功及 suspend 期间注入异常和取消。断言已取得资源按所有者释放、未取得资源不误释放、同轮后续工具可继续，已暂存请求不会提前失去占位。回归 `memory_confirmation.py`、`human_question.py`、`local_skill_supervisor.py` 及 `test_local_skill_wait.py`。

### R12 · 系统 Skill 自检器准确性

**复现。** SS-R016 对动态长选项误报缺失；对 `add_argument("-c", "--company-id", required=True)` 同时报位置参数和缺少长选项。静态检查还发现动态 required 被当作 False、required_line 误用外层行号、SS-R019 在恰好 64 KiB 时漏报。

**整改。** 读取全部选项别名，区分位置参数、短名与长名。动态名称、required 或 action 无法确定时仅跳过受影响的判断，保留可证实的矛盾。避免执行被检代码或扩展通用 AST 解释器。行号取当前匹配行，确无消费方则删除冗余字段。告警采用达到阈值即触发，导入硬上限保持原契约。

**验收。** 覆盖动态循环、短长别名顺序、真实位置参数、混合动态和静态矛盾、布尔开关、合法包装和纯知识包。按 UTF-8 文件字节测告警线前 1 B、等于及后 1 B。同步检查发布包内容、版本、可复现构建与回滚。运行 S-15、S-16、S-17。

**定位。** `skills/self-skill-review/scripts/check.py`、`references/rules.md`。回归 `tests/skills/self_skill_review/test_check.py`、`tests/skills/test_self_skill_release_packages.py`。

## 4. PERF · 数据库 I/O 与性能验收

### 4.1 先校正采样

入口见[容量脚本](../../../../scripts/capacity/long_io_skill_profile.py)、[测量说明](../../../../scripts/capacity/README.md)和[历史报告](../../../../scripts/capacity/LONG_IO_PROFILE_BASELINE.md)。

- 将每个 Run 独立建连查询改为参数化批量查询，核对预期 ID 集合、唯一性、数量、终态和错误码。按受控数据集核验租户归属。将测量端开销从业务统计中分离。
- SSE 必须观察到终态才能记成功完成耗时。提前 EOF、超时、缺失首增量、错误终态分别计数，保留失败样本。对话按流式契约检查首增量。
- 逐个核实工具业务结果、受控 HTTP 实际传输、预期输出字节与登记、长调用等待和恢复。Run 完成但 Skill 失败应判 workload 失败。输出字节按成功发布或已提交产物核算，禁止把多个阶段的处理量相加冒充有效产出。
- 报告结构合法与负载成功分别判断。先落报告，未达成功条件或关键证据缺失时进程返回非零。补断流、缺行、重复 ID、工具失败、零输出及 CLI 退出码回归。
- 历史脚本报告记录本地 N=1、2，TASK-020 另有本地模拟 N=1、2、4。目标 NFS、多节点与 1C/2Gi 的容量仍待实测。未执行的文档负载另跑 S-25。

### 4.2 同口径 A/B

基线采用 `07753120`，候选采用整改后可追溯版本。相同测量端、工作负载和成功定义，分别使用匹配版本的数据库结构。记录 profile 哈希、镜像、依赖、PG/Redis 版本、CPU/内存限制、连接池、并发配置、存储、网络和数据规模。只对两侧均支持的链路比较性能，新增等待状态单独验证。用相同预热、样本量和并发阶梯重复交替运行，报告各轮原始结果和波动范围。

覆盖短 Sync、长 IO 与聊天混合、普通 Worker JOIN、并发集中完成、大附件、历史终态堆积、慢盘和连接池竞争。正常负载、Redis 故障、PG 故障分开报告。目标并发与 SLO 沿用 PRD 和目标 profile，未确定项明确留待 V01 判定。

| 验收维度 | 证据与通过条件 |
|---|---|
| 单位成功请求 PG 总成本 | 同负载窗口统计业务 SQL 调用、事务、shared blocks 命中/读取/写脏/写入、临时页与 WAL，按成功请求归一化并保留总量、失败率和空载噪声。单位 PG 总 I/O 明显下降，分项增加须解释；近零项据实说明 |
| 数据库竞争 | 提交、连接池等待、锁等待、普通 JOIN 往返、集中收尾 SQL 及扫描计划。普通 JOIN 往返不增加，短 Sync 无新增等待写入，长 Skill 无重复成功收尾查询 |
| 用户体验与吞吐 | 对话首增量 P95/P99、长 Skill 完成 P95/P99、吞吐、成功率、超时、队列与取消延迟。满足既有 SLO，无可重复退化，样本不足则标待验证 |
| 资源与隔离 | Runtime/Worker 及子进程 CPU、峰值 RSS、事件循环延迟、GC、Redis 实际命令、NFS 读写与哈希量。内存有界，无孤儿进程，保留并发与交付能力 |
| 正确性 | 无失约写入、重复工具事实或审计、错误提前唤醒、无界等待和恢复正文丢失。压缩失败可见且保留原结果，未确认副作用不自动重放 |

禁止通过降低并发、减少审计事件、缩小负载、忽略失败样本或取消安全校验获得性能收益。SQL 次数只能解释往返成本，物理读写及缓存访问需单列实测。

## 5. 验收记录与关闭条件

按[测试规范](../../../specs/test/harness-test.md)使用隔离数据库和 Redis。存储和租约并发用真实 PostgreSQL、Redis，跨服务契约用真实 HTTP。按任务文档执行声明测试并记录实际结果；全量验收使用 `make acceptance`，执行前停 dev 服务并检查残留进程。浏览器场景按 scenarios 在真实构建产物和真实服务上人工留证。最终按项目流程完成用户功能验收与代码审查。

| 待核验项 | 必需记录 | 当前状态 |
|---|---|---|
| R01–R12 | 每项原问题复现、修复版本、对应测试、失败及复跑记录 | 16 个开发任务的声明测试通过，真实恢复、导出及进程隔离仍需联验 |
| PERF 测量端 | 失败样本判定、脚本退出码、报告字段、测量端查库成本 | 失败样本已验证，见 TASK-019 和 TASK-020 |
| S-20、S-21、S-22 | 续租与取消、混合负载原始 JSON、PG 分项与执行计划、目标 NFS 及多节点 A/B | 本地 A/B 成本上升，TASK-020 阻塞 |
| S-18、S-27、S-25 | 长短 Skill、完整模型请求证据、附件并发与超时 | 本地回归通过，目标环境待验 |
| S-15 至 S-17、S-23、S-24 | 系统包、实际交付、迁移、在途任务、排空与回滚 | 0.1.13 本地校验通过，TASK-021、022 阻塞 |
| 规范与验收 | 关联 Spec Delta、遗留风险、人工复核结论和证据路径 | 待复核 |

每项记录至少给出版本、环境、执行命令或场景、观察值、结论和可复核的证据位置。出现可重复性能退化、执行权失效后仍可写入、恢复丢失结果或关键证据欠缺时，保持对应项开放。目标环境结论以 V01 实测回填。
