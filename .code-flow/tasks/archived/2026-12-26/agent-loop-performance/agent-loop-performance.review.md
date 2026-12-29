# AgentLoop 性能与可靠性复核 · 2026-12-26

对应 [PRD v1.2](agent-loop-performance.prd.md)、[后端设计](agent-loop-performance.backend.design.md)、[前端设计](agent-loop-performance.frontend.design.md)、[任务](agent-loop-performance.md) 和 [人工场景](agent-loop-performance.scenarios.md)。

## 修正前基线

[本地多副本压测记录](agent-loop-performance.baseline.md)和[逐轮数据](agent-loop-performance.baseline.csv)保留了同一提交的 40 个窗口。64 并发短对话为 35.61 次成功/秒，192 条预置积压为 31.68 次成功/秒。两轮 32 条聊天与 32 条 Skill 混跑共出现 1 次终态写入超时后回收和 2 次工具业务超时，后续复测须保留两层结果校验。

**代码与局部实测已记录，正式性能基线 A 待测。** 2026-12-26 核对的提交为 `c51b7bd40b797084a1120cd6377b544a6c5d3dec`。当时工作区仅有本需求文档变动。已有的 Skill 让位、续跑调度、SSE 和工具包改动均计入起点。`03454706` 仅用于追溯。冻结 A 时若业务代码又有变化，单列差异并重测受影响场景，保留本次记录。

| 场景 | 修正前实测 | 修正后用同一输入核对 |
|---|---|---|
| 016 · 万条历史，冷启动，每页 200 条 | 尾端单游标、相邻双游标、首尾双游标分别读 1、1、50 页 | 前两组保持单页。首尾组核对尾端首条等待、读页和读块，另验低游标完整有序。首条延迟单独计时 |
| 020 · 同一 Task 有 101 项，分别取 1、30、100 项 | `list_operations` 分别执行 4、33、103 条 SQL | 核对归属、顺序、最新结果和总数，再对照每页 3 条 SQL 的设计目标，另测 PG 逻辑块和耗时 |
| 036 · 151 条可见通知，从 50 续读 | 只收 51–150，漏 151 | 51–151 共 101 条各一次，实时 152 不得越过 151。漏发那轮保留为失败样本，耗时不参与提速计算 |

下文保留各组复现条件与其他反例。007–008 的错误派发与恢复、017 的误取消、038 的不完整文件发布都应在修正后消失。正常路径仍须单独回归。

**正式对照。** 用三个不同 Run 各构造一条 `COMPLETED`、`FAILED`、`CANCELLED` 记录，[LoadReport.completed()](../../../../../tests/capacity/driver.py#L459) 返回 3 条，失败计数为 2，成功仅 1 条。该合成检查说明终态数不能直接用作成功吞吐的分子。TASK-001–005 校准后、首项业务修正前，按 [PRD §5](agent-loop-performance.prd.md) 和[后端设计 §4.2](agent-loop-performance.backend.design.md) 锁定构建、采集器、配置、配额、数据种子和负载，保存脱敏逐轮样本、失败轮及复跑命令。

TASK-030 比较 A 与执行优化版 B。TASK-048 另测 B 与完整版 C、A 与 C。逐场景并列改前值、改后值、差值、样本量和判定。分别记录唯一成功吞吐、成功率与错误率、关键延迟 P50/P95/P99、每次成功的 PG 逻辑块及 CPU、WAL 和积压。短聊天与 Skill 混跑时分开报告。正式数据缺失的项目保持待测。

## 实施建议

**保留 16 项功能目标和 10 个批次。先校准计量，冻结含已有改动的 A，再优先处理工具派发与恢复。** TASK-001 已开始，其余 47 个任务仍为草稿。当前证据足以缩小几个任务的实现范围，不足以将某个任务整项判为通过。

- 最值得先修的是 007–008。准备记录写失败后还能执行后续工具，已经开始的同步调用在恢复时又可能被判成只有声明。两者合在一起有重复执行外部写入的风险。先用 006 固定声明身份，再验证准备失败时的停止边界和中断后的恢复。
- 002、026、027、029 原任务已经约定先验证。连接池取还、受理写入、历史装配与 Schema 校验均有现成实现。逐项验证通过即可保留，只有确认仍有重复成本或漏样才改代码。旧版本到当前版本的节省全部归入 A。
- 016 只针对远距离混合游标、空洞和终态交接的剩余问题。017–018 保留已有压力让位和按页跳过被锁会话的路径，重点解决跨代误取消、Run 行锁、续跑行锁和队首回访。
- 031、045 分开核对 IM 流式受理与 WebChat 的空响应。040 必须先处理现有回归与新可见性要求冲突的问题。041 的撤权核验应独立于列表降耗验证。

## 代码与证据范围

`git diff 03454706 c51b7bd4` 共涉及 204 个文件，其中 `apps/`、`packages/`、`tests/`、`scripts/` 共 169 个。逐段展开任务的 `Paths`，按现存文件去重得到 397 个，交集为 70 个，涉及 34 个任务。交集中应用 31 个、公共包 10 个、测试 28 个、脚本 1 个。文件命中只用于定位，实际结论按调用路径与反例判断。此次前端变更仅涉及学习模块词条。

[上一个需求的最终对照](../../2026-12-23/agent-run-effectiveness/agent-run-effectiveness.md#L1423) 使用本地双节点、双 NFS、每版 16 槽，比较的是 `07753120` 与当时工作区。主测吞吐提高 78.85%，每请求 PG 调用减少 14.74%，逻辑块增加 0.21%，WAL 增加 15.09%。短 Skill 混聊补测中聊天首段 P95 从 395 ms 增至 620 ms。该需求已按实测收尾，这些数据不能代替本需求的 A 或证明本轮零回退。005 和 030 应保留这一混合负载，分开看短聊天与 Skill 的尾延迟。

## 当前版本的定向复核

下表来自隔离环境或受控替身。SQL 计数仅覆盖所列函数，读页数来自 `EventTailHub`，均不代表集群吞吐、数据库读块或真实用户等待时间。

| TASK | 复核方式与观察 | 对实现和验收的影响 |
|---|---|---|
| 002 | 用 [现有单连接夹具](../../../../../tests/agent_runtime/test_db_counters.py) 在 PG 顺序取还 8 次，再独立并发 8 次。两组各记录 8 次成功取连接、8 次持有时长 | 原漏计在这两组中未复现。仍需核对独立时钟、池重建、取消、事件组分段和 Gateway 等池成功采样 |
| 007 | 用 [Runner 夹具](../../../../../tests/agent_core/test_runner.py) 让首个 `on_tool_prepared` 抛错。单轮两工具仍有一个 handler 执行。再将第二个工具置于下一轮，只有第二个 handler 执行，模型被调用 3 次，最终为 `COMPLETED` | [Runner](../../../../../packages/agent-core/src/muad_agent_core/agent/runner.py#L1529) 把回调异常转为普通工具结果。该探针没有让失败的首个 handler 执行，也未注入真实提交丢确认。还需分别验证两个宿主的提交前失败、提交未决和仅通知失败 |
| 008 | 将相同同步调用的声明与准备记录按 [Runtime 事件映射](../../../../../apps/agent-runtime/src/muad_agent_runtime/application/run_service.py#L789) 写入隔离 PG。`_replay_rows` 只读回 `ASSISTANT_TURN`，折叠为 `DECLARED_ONLY`。对照夹具的 `TOOL_CALL` 加 `STARTED` 折叠为 `SYNC_UNKNOWN` | [恢复读取](../../../../../apps/agent-runtime/src/muad_agent_runtime/application/execution_checkpoint.py#L243) 和 [共享折叠](../../../../../packages/agent-core/src/muad_agent_core/agent/recovery.py#L259) 都需要核对。同步覆盖跨 Run 继承、审批占位、已有完成事实和重复 ID，不重写旧事件 |
| 011 | 给 `WorkerLoop.run_pending` 一个连续 64 次可领、随后为空的替身，模拟单槽立即释放。一次调用领取 64 次才返回 | 证明循环以领空为边界。仍须用真实监督器分别核对持续有进展和实际阻塞，不能据此推断真实重启率 |
| 017 | 暂停 [监督查询](../../../../../apps/agent-runtime/src/muad_agent_runtime/application/async_tools/supervisor.py#L248)，让旧任务退出并用同一 Run ID 启动新任务，再返回旧查询的空归属集。回收数为 1，新任务被取消 | 现有集合只保存 Run ID。查询前记录实际任务对象与 epoch，取消及完成回调都只作用于原对象。分别验证同一实例换代和真正失租 |
| 018 | 隔离 PG 两条可领记录，用另一事务只锁第一条 Run。通过 `pg_blocking_pids` 观察到一个等待者，第二条在解锁前未启动，解锁后先启动第一条 | [现有会话锁](../../../../../apps/agent-runtime/src/muad_agent_runtime/application/async_tools/continuation_service.py#L835) 已跳锁，外层 Run 行和 [续跑行](../../../../../apps/agent-runtime/src/muad_agent_runtime/application/tool_result_receipts.py#L85) 仍会等待。本次实测只锁了 Run。单独验证续跑行锁，避免把暂时取不到的检查点当成不存在 |
| 020 | 一个 Task 拥有 101 个已提交的 operation。在干净会话内只计 [list_operations](../../../../../apps/agent-runtime/src/muad_agent_runtime/application/async_tools/task_operations.py#L284) 查询。取 1、30、100 项分别为 4、33、103 条 SQL，三次总数均为 101 | 归属、计数、页查询后逐项读 inbox。保留单项成本约束和最新结果归属核验。022 另验 Worker 第 101 项，不能用列表 SQL 达标替代消费验证 |
| 031、045 | 对 [RuntimeClient](../../../../../apps/im-gateway/src/muad_im_gateway/application/runtime_client.py) 注入等池超时、POST 读头超时、合法受理头后首帧超时。IM 三组均报 `RUN_CAPACITY_EXCEEDED` 且标为 egress。WebChat 的空 202 与完整响应头能返回正确 Run | 分开记录未发、可能已发、已受理。用受理事实和原幂等键恢复，保留空 202 的连接归还路径。替身只验证客户端分类，需真实池与双网关再验 |
| 036 | 使用 [通知流夹具](../../../../../tests/gateway/test_notification_sse.py)，可见序号 1–151，已消费至 50。只请求了一页，发送 51–150 后进入心跳，缺第 151 条 | [回填循环](../../../../../apps/im-gateway/src/muad_im_gateway/api/webchat.py#L554) 先改游标再判断 `next_seq`，会把正常页尾当成无进展。另验实时第 152 条、同水位已读与删除、发布失败及重连 |
| 038 | 本地临时目录内给 [暂存写入器](../../../../../apps/im-gateway/src/muad_im_gateway/application/webchat_uploads.py#L255) 注入短写和关闭异常。传入 3 字节，短写时目标文件只有 2 字节但已发布。关闭抛出 `OSError` 时也生成目标 | 校验实际写入长度和正常关闭，失败不得发布或登记。临时文件清理与发布成功判据分开。此次未请求 Runtime、未测 NFS 或登记丢响应 |

### 016 的对照结果

在隔离 PG 用 `EventWriter.append_many` 写入同一会话的连续事件。每组重建冷频道，同时请求每个订阅者的首个批次，核对首行序号并读取 `hub.stats().pages_read`。采用仓库默认每页 200 条，低游标拿到首批就暂停。表中 N 为历史条数。

| 历史条数 | 单游标 N−1 | 相邻游标 N−1、N−2 | 首尾游标 N−1、0 |
|---:|---:|---:|---:|
| 200 | 1 | 1 | 1 |
| 2,000 | 1 | 1 | 10 |
| 10,000 | 1 | 1 | 50 |

[冷读](../../../../../apps/agent-runtime/src/muad_agent_runtime/application/event_tail_hub.py#L732) 从同轮最小游标开始。只缺最后一条时已有单页路径。远距离混合订阅仍须等待其余页。建议把原设计“优先最高合法游标”限定到确实不能共享当前页的情形，并以实际页数验证取舍，防止邻近游标从一次查询变成两次。保留 [相邻游标回归](../../../../../tests/agent_runtime/test_event_tail_batching.py#L275)。

[终态核对](../../../../../apps/agent-runtime/src/muad_agent_runtime/application/run_service.py#L6104) 已在同一语句读取 Run 与可见事件序号。剩余风险在 `_read_round`、`_drain`、`_rebuild` 对空页的推进。必须区分已确认淘汰与尚不能确认的缺口，保留已读终态直接关闭、缺终态时先补正文、慢订阅者跨窗口重建及同水位再查。万条历史的十倍挑战仍按单独测得的首条延迟计算。

## 逐批核对 48 个任务

“保留”表示目标仍成立，需按任务验证。“缩小”表示只处理剩余问题。“验证优先”表示可以在证据充分后保留现有实现。以下为评审意见，不更改依赖或完成状态。

| TASK | 建议 | 现有事实与后续验证 |
|---|---|---|
| 001 | 保留 | [profile 校验](../../../../../tests/capacity/profile.py#L640) 与 [部署预检](../../../../../scripts/check_agent_capacity_deployment.py#L346) 都限制 Console 单副本。按目标 profile 区分并核对实际 Pod 与进程，保留旧 profile 校验 |
| 002 | 验证优先 | 取还计数见上。复用现有 [批提交后确认和唤醒计时](../../../../../apps/agent-runtime/src/muad_agent_runtime/application/event_batcher.py#L335)，把组提交与发出通知分开验证 |
| 003–004 | 保留 | [采集器](../../../../../tests/capacity/metrics.py#L482) 仍在取业务行并按当前连接库过滤。[驱动](../../../../../tests/capacity/driver.py#L459) 的 completed 包括失败和取消，整体超时仍生成轮次 −1。先校准目标库、统计窗口和唯一成功分母 |
| 005 | 补充基线清单 | 保存当前业务改动以及正式冻结时的差异。记录模型探针监听队列、普通与压力下的 Skill 内联窗口、SDK 按需加载、流式与空响应入口、模型配额、冷热状态和子进程 CPU。仅当采样、生产副本与输入均可复跑才冻结 A |
| 006–008 | 保留 | [模型解析](../../../../../packages/agent-core/src/muad_agent_core/model/openai_provider.py#L252) 的缺省 ID 仍按位置生成。Runtime 消费队列在 finally 确认，[Worker](../../../../../apps/agent-worker/src/muad_agent_worker/application/agentic/events.py#L67) 提交前清空缓冲。验证提交失败、确认丢失、通知丢失、同 ID 重用和旧审批占位，保护普通失败可继续 |
| 009–010 | 缩小 | 复用 [共享执行定义](../../../../../packages/agent-tools/src/muad_agent_tools/shared/execute.py)、[工具管线](../../../../../packages/agent-core/src/muad_agent_core/tools/pipeline.py#L426) 与已归档的工具包抽取。门禁须使用 Hook 后与执行相同的有效目标。[附件定义](../../../../../packages/agent-tools/src/muad_agent_tools/runtime/attachments.py#L106) 中的路径或产物键不能独立证明 [实际发送](../../../../../apps/agent-runtime/src/muad_agent_runtime/application/attachments/tools.py#L722) 可重入 |
| 011–013 | 保留 | 领取、心跳和监督按真实进展核对。区分 [终态回传](../../../../../apps/agent-worker/src/muad_agent_worker/application/terminal_tasks.py) 与用户消息投递。[回传器](../../../../../apps/agent-worker/src/muad_agent_worker/results/dispatcher.py#L155) 仍逐件等待，须测队首重试、JOIN 取消、旧租约确认和启动后恢复 |
| 014–015 | 保留 | [领取预筛](../../../../../apps/agent-worker/src/muad_agent_worker/worker/claimer.py#L255) 只取一项，[调度](../../../../../apps/agent-worker/src/muad_agent_worker/scheduler/service.py#L357) 按固定间隔休眠。分别验证锁后时钟、过期不得派发、漏提示兜底和同计划时刻唯一触发 |
| 016 | 缩小 | 保留单游标、相邻游标和已提交增量直达。按上述矩阵加远距离、先低后高、非法游标与迟到事实的反例 |
| 017–018 | 缩小 | [续跑泵](../../../../../apps/agent-runtime/src/muad_agent_runtime/application/async_tools/continuation_pump.py) 已有分页游标、活跃排除和释放提示。[监督器](../../../../../apps/agent-runtime/src/muad_agent_runtime/application/async_tools/supervisor.py) 已有预留槽与压力让位。复用现有机制，补原任务和代次比对、各层锁冲突、持续新请求下的公平性和轮初上界回绕 |
| 019–020 | 保留 | [首次回传](../../../../../apps/agent-runtime/src/muad_agent_runtime/application/tool_result_receipts.py#L175) 分两次核对终态事件和冻结快照。与列表逐项查询分开处理。先核对存量归属，再对比单项、小页、满页与越界页 |
| 021–022 | 保留 | [Worker 读取](../../../../../apps/agent-worker/src/muad_agent_worker/application/agentic/async_results.py#L185) 只取第一页，[补扫](../../../../../apps/agent-worker/src/muad_agent_worker/worker/async_sweep.py) 还会更新轮转时间。保留取消与创建交错、跨页恢复、无进展不重复写、终态不复活 |
| 023–025 | 保留 | [Worker 模型](../../../../../apps/agent-worker/src/muad_agent_worker/application/agentic/model.py#L138) 的图片路径已复用估算，纯文本只保留工具名，预占时另生成尝试 ID。核实完整输入、原尝试、凭据版本、取消和外发不明时的接管 |
| 026–027 | 验证优先 | [受理](../../../../../apps/agent-runtime/src/muad_agent_runtime/application/run_service.py#L3210) 已先插入共享快照，成功收尾按同次分序更新活动时间。[历史读取](../../../../../apps/agent-runtime/src/muad_agent_runtime/application/context_builder.py#L379)、凭据并读、空 drain 已有优化。核对每段读取次数、迟到结果、记忆归属、取消清理与压缩失败整轮降级 |
| 028–029 | 分开判定 | Worker 仍须核对受锁行、回合事件与检查点提交边界。Core 已按 Schema 快照复用校验器，保留 Hook 前后两次校验。只有整轮 CPU 实测有收益才扩大复用 |
| 030 | 保留 | 固定入口与采集器测 A/B，分别报告短对话、混合负载、Worker 积压和空闲后小批任务。单项页数或 SQL 对照不折算为吞吐收益 |
| 031–032 | 适配入口 | Runtime `_run_response` 支持 SSE 和空 202。IM 的 `_consume_run` 还在等首帧。Connector [合批日志](../../../../../packages/im-core/src/muad_im_core/inbound_batch_journal.py) 已核对租约，但 [网关重试](../../../../../apps/im-gateway/src/muad_im_gateway/application/inbound_streams.py#L221) 仍按条目号记次。重验同源顺序、双副本重领、停止原目标和长流占满 |
| 033–035 | 保留 | Runtime 已有交付行冲突核对，Connector 已更新回复路由。Gateway 的 [去重存储](../../../../../apps/im-gateway/src/muad_im_gateway/infrastructure/dedupe.py#L256) 启动探测失败仍返回空实现。独立验证原序指纹、明确未发、送达未知、换序拒绝和逐项审计 |
| 036–037 | 保留 | 终态推送组装变更没有修复订阅交接。分别覆盖前述缺页、未读基数、重连时另一窗口已读或删除、实际可见会话的已读范围 |
| 038–039 | 保留 | 修复短写及关闭失败的发布边界。另测进度回执延迟对正文的影响，回复窗口和终态确认不能省略 |
| 040–042 | 适配现有查询 | Worker 已有授权集合和窄列投影，[列表](../../../../../apps/agent-worker/src/muad_agent_worker/application/schedule_read.py#L381) 仍先计计划再按 ID 外联修订。按租户、所属计划、当前修订和未删除共同过滤，再在同一快照计数和分页。核对 [回答入口](../../../../../apps/im-gateway/src/muad_im_gateway/application/task_center.py#L379) 与 [Worker 归属检查](../../../../../apps/agent-worker/src/muad_agent_worker/application/human_interactions.py#L143) 在授权集合变化时的一致性，保留触发历史授权和单轮刷新去重 |
| 043–044 | 保留 | 产物按精确版本和授权集合解析。会话直达和主动选择共用详情与历史流程。保留撤权、软删、校验失败和旧请求迟到的隔离 |
| 045–047 | 适配调用点 | 当前使用流池的是 `create_run`、`open_events`、`open_event_stream`、`submit_run`。前三条异常仍标 egress，第四条已标 stream。分开核验客户端预算、机器人版本与分页一致性、空闲渠道和 Webhook 连接释放 |
| 048 | 保留 | 验证 A/B 证据是否可复用，B/C、A/C 分别实测。计量漂移时重测受影响的对照。真实浏览器、真实收件和共享卷证据独立记录 |

## 需要对齐的测试与规范

1. **016 的近距离重连。** `test_new_tail_shares_one_page_from_earliest_concurrent_cursor` 保护同页共享。新增远距离用例，不能删掉同页查询上限来满足新算法。
2. **018 的锁等待语义。** [现有测试](../../../../../tests/agent_runtime/test_tool_wait_state_machine.py#L146) 人为锁住首条 Run，让另一事务改变队尾，依赖当前阻塞时序。将会话、Run、Continuation 三层锁分开准备。要求锁释放前可领取其他合格记录，解锁后回访原队首。保留预取失效后的锁内资格复核和普通收件路径的锁顺序。
3. **040 的缺修订计划。** [test_list_projection_and_missing_revision_pagination](../../../../../tests/agent_worker/test_scheduled_v2_last_fires.py#L333) 目前要求三条计划缺一份修订时总数仍为 3，每页容量 2，前两页各返回 1 条。FEAT-14 要求总数为 2，第一页返回两条，第二页为空且总数仍为 2。建议将该文件纳入 040 的 Paths 与 Tests，和业务改动一起调整断言。保留空授权零 SQL、窄列、顺序和最近触发归属，补错绑、软删、混合授权及并发变更。
4. **工具等待和租约。** 上一需求已归档，[arch/harness-arch 的 RULE-015](../../../../specs/arch/harness-arch.md#L42) 已生效，[persistence/harness-data 的 RULE-001](../../../../specs/persistence/harness-data.md) 已更新。建议 006、008、017、018、027 按涉及的等待路径引用，复用 [本地 Skill 归属测试](../../../../../tests/agent_runtime/test_local_skill_wait_foundation.py) 和 [工具历史测试](../../../../../tests/agent_runtime/test_tool_result_history.py)。Run 的执行代次和本地 Skill 的操作代次各自校验。结果按原调用还原为 TOOL，短调用不新增等待写入。无需重复声明这两条规则的 Spec Delta。
5. **005 的冻结条件。** 对照清单需记录 `LOCAL_SKILL_INLINE_GRACE_MS` 与 `LOCAL_SKILL_PRESSURE_GRACE_MS` 的实际配置和占槽状态。用普通短调用、满槽时新增聊天、等待后恢复三组分开核对 [让位机制](../../../../../apps/agent-runtime/src/muad_agent_runtime/application/local_skill_supervisor.py#L113)。沿用已有采集版本，固定监听队列与模型响应分布，单独记录失败样本。

## 回归记录与限制

使用 Python 3.12、临时 PostgreSQL 15.18（迁移至 0073）、Redis 6.2.20 及独立三主 Redis Cluster。数据库仅用于功能和查询计数，未启用生产同步复制，临时库关闭了落盘同步。结果不用于判定提交耗时、WAL 或故障持久性。

将 48 个任务 `Tests` 中的 pytest 文件去重后共 184 个，补充 15 个关联文件。通过 `scripts/run_required_pytest.py --forbid-skips` 执行。重跑时另核数据库与迁移。共收集 2,827 例，零跳过。以下复跑包含同一用例，不能相加。

| 执行 | 结果与处理 |
|---|---|
| 199 个文件合并执行 | 2,826 通过，1 失败。[Worker 调用身份用例](../../../../../tests/agent_worker/test_task_operation_identity.py#L32) 单跑仍失败。夹具未声明风险级别，宿主按高风险处理，本机 dev-unsafe 配置在调用前触发隔离保护 |
| 按仓库默认隔离配置复跑 006 | 仅对测试进程设 `SANDBOX_MODE=bwrap`，8 个文件 217 例通过。该身份测试使用 CaptureExecutor，没有验证真实沙箱启动 |
| 同配置分三组复核 | 第一组 902 例通过。另两组并行共用临时服务时出现 PG 连接和 Redis 测试库号耗尽，共记录 2 个失败、401 个错误，包含模型并发预占断言失败。保留该轮为失败 |
| 分离测试服务重跑 | 给后两组分别建立独立 PG 与 Redis，重跑上轮所有失败或报错所在的 18 和 21 个文件。分别 251 和 295 例通过，零跳过。全部受影响文件已复跑通过，未取得 199 个文件单次全绿记录 |

补充文件按 `tests/` 下的目录列出，表内省略 `test_` 前缀和 `.py` 后缀。

| 目录 | 文件 | 复核目的 |
|---|---|---|
| agent_runtime | admission_conversation_active_merge、capacity_webchat_admission_create、run_service、read_path_query_rewrites | 受理与读写次数 |
| agent_runtime | context_events、local_skill_wait_foundation、memory_injection_attribution、tool_result_history、message_delivery | 等待、记忆、工具事实与交付 |
| agent_worker、architecture | scheduled_v2_last_fires、agent_tools_boundaries | 缺修订分页与工具包边界 |
| im_connector、im_core | reply_store_ttl、runtime_inbound、inbound_batch、inbound_batch_redis | 路由、租约与合批恢复 |

`code-flow task status` 与文档检查确认 48 个任务均为 draft，依赖无环，21 个人工场景、27 个不同设计锚点、85 个不同规则引用可定位。此次只补充复核证据并同步失效的归档路径和调用点。没有改变验收阈值、任务依赖、声明测试或已接受的 Spec。

定向复核为本次临时实验，未加入任务的自动化用例。正式实施时先把反例写进对应测试，独立保留正常路径。尚未执行生产等价 A/B/C、真实模型、浏览器人工场景、真实企微收件和共享卷故障验收。现有结果无法判定吞吐提升、PG 降幅、逐场景零回退或十倍目标。
