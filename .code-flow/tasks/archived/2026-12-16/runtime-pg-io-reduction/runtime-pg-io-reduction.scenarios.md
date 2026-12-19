# Runtime PG IO 优化与 Redis 控制面 · 人工验收场景

关联：[PRD](runtime-pg-io-reduction.prd.md) · [后端设计](runtime-pg-io-reduction.backend.design.md) · [基线实测](baseline/current-baseline.md) ·
生产实测：[Redis 环境](../../../../build/REDIS-ENVIRONMENT.md)、[PG 环境](../../../../build/PG-ENVIRONMENT.md)

每个场景由对应的验收负责人在隔离环境或批准的 staging/维护窗口执行，记录运行标记、时间、模型/工具样本、页面/日志/指标/数据库证据。除特别说明外，测试不连接生产数据与真实外部平台；故障注入由测试负责人在隔离环境调度并在结束后恢复。缺少真实 Redis Cluster/目标硬件时，记录缺失项与 owner，不把本地结果冒充满意结论。

**生产实测约束（2026-12-16，详见 `build/REDIS-ENVIRONMENT.md` / `build/PG-ENVIRONMENT.md`）**

- Redis：`6.2.20` Cluster **4 master + 2 replica**（206/207 有 replica；208/211 无 replica），`volatile-lfu`、无 AOF、`min-replicas-to-write=0`，**配置与拓扑不可修改**；ACL 全通过；同 slot multi-key EVAL、Lua `TIME`/`INFO server`、`SCRIPT LOAD`/`EVALSHA` 已实测通过（EVALSHA p99≈0.89ms）；`WAIT 1` 仅 206/207 可用（约 1.3–2.9ms），208/211 返回 0（约 300ms 超时）。设计使用 `INFO server/run_id` + 控制代际/cooldown，不做全局 `WAIT`，208/211 无副本 master 故障按控制面不可用记录 HA 边界。
- PG：`15.5` 主库 + streaming/quorum standby；**无 `pg_stat_statements`/`pg_stat_io`**、`track_io_timing=off`、`max_connections=2000`、`shared_buffers≈409MB`、`work_mem=4MB`、`idle_in_transaction_session_timeout=0`；生产 `alembic_version=0067`，仓库 head `0070`。生产 PG 统计计数在两次探针间发生过重置（`xact_commit`/`pg_stat_wal`/表 `n_tup_*` 归零或显著变小，`stats_reset=NULL`）；无后台日志权限，重启/主备切换/统计重置根因暂不可确认，无证据表明应用代码直接导致；行数/重复率类结论以直接 count 为准。
- 版本对齐：本地/CI Redis 已统一 `redis:6.2.20`；CI PostgreSQL service 已对齐 `postgres:15.5`；本地共享 `local_postgres` 暂保持 `postgres:15`（15.18），需精确复现生产计划时用独立 15.5 容器/数据目录。
- 只读探针：`scripts/probe_runtime_redis_control.py`、`scripts/probe_runtime_pg.py`（可在 Runtime Pod 内通过 stdin 执行，均不打印凭据；PG 探针强制只读）。

**用户可见行为、自动恢复与升级口径（v0.7，PRD/设计一致）**

- 纯代码改造维度：正常路径最终用户功能不变——聊天/企微/WebChat 的消息收发、流式顺序与首字、历史、取消、终态、断线重连，Run/Skill/工具执行与副作用、产物、记忆注入，定时任务调度/重试/等待/人工交互/checkpoint 恢复/结果与通知投递，Console 权限/租户隔离/错误码/提示文案均保持原语义；事件组批、审计微批、终态 SQL 合并、索引、快照共享、读路径优化只改变内部事务/SQL/Redis 形态，不改变用户结果。
- 故障行为单独定义但**无需用户找运维**：Redis 不可用/切主/重启/无副本节点故障/`run_id` 变化/控制态丢失/OOM/READONLY/CLUSTERDOWN、PG 事务失败、迁移中断等按 S-03/S-04/E-01/E-05..E-12 单独验收；Redis 不可用/自动重建期间模型调用 fail-closed 可重试、不丢事实/不超发/不乱序；恢复由 leader 用 **READ COMMITTED** 配置行 `FOR UPDATE` 恢复栅栏等待在途 reserve 事务结束，再以**新的 SQL 语句**读取两个 PG 集合（open ACTIVE/UNKNOWN + SETTLED retention_until>now UNION ALL，逻辑分窗口/重放）重建（仅初始 lease_until 有效 ACTIVE 恢复，过期保守 UNKNOWN；PG 终态提交前校验身份/状态/证据；SWEEP 覆盖 ACTIVE+UNKNOWN 对账；过期 ACTIVE 无 PG evidence 时触发既有恢复流程（栅栏后仍缺失按未提交绝不派发排除预占/释放容量，PG 失败/事务未结束/真实 UNKNOWN 不直接释放）；完成证据先 PG 后 Redis SETTLE）；**不承诺已续租长调用跨故障续期**，用户无需运维即可重试/继续新对话、询问失败原因并发起新任务（不通过 TTL 清空、无需人工 reset）。
- 升级口径：生产使用人数极少；发布前发维护通告；窗口内排空旧在途 Run/Task/模型调用并备份，直接升级（含 0067→0069→0070（合并迁移）：证据表/Draft 占用字段/Snapshot 共享等）；升级完成后用户通过 `/new` 开启新会话即可使用；已完成历史会话/消息/审计/产物按原权限可查可重放。不做 PG↔Redis 双写/双读兼容层，回滚走镜像+备份。
- 代码质量：所有改动有测试（真实 PG 15.5 / Redis 6.2.20 集成 + 故障/迁移/并发测试）、函数 ≤50 行、显式错误处理、无静默吞错、租户存在性检查按租户计数、无未参数化 SQL/硬编码凭据/无 tight-loop 网络调用；验收见 B-05/B-06 与自动化测试；**性能基线为强制完成门禁**（B-02）。

## S-01 对话 Skill 长循环与实时体验

**目标**：验证多轮模型 + 工具循环下回答、流式输出、取消/终态、历史与审计正确，并与优化前基线对照 PG/Redis 工作量。
**负责人**：聊天验收人员 + 性能验收人员。
**前提**：隔离栈/目标环境，预置可控模型探针（模拟 194 次主循环模型调用 + 193 次工具调用的脚本，或先跑 50 模型 + 50 工具版本），至少包含 Skill 资源读取、workspace shell、draft shell（含一次较长命令）；真实 PG/Redis 6.2.20 可用。

1. 从 WebChat 发起长循环 Skill 对话，观察首字、过程卡片/工具事件和最终回答；确认流式 delta/SSE 帧即时输出、不等待事件组批 flush；记录跨 Run 并发事件合并收益与单 Run 组不等待自身下一次提交，记录开始/结束时间。
2. 在运行中发起一次取消，再重跑一个相同标记的完整成功样本；检查最终会话历史、工具结果、产物和导出/审计详情。
3. 在同一环境用相同脚本记录：PG 提交事务/回滚/业务 SQL/WAL/blocks/长事务、Redis 命令数/CPU/memory/延迟、运行指标中的事件持久化/模型控制/checkpoint 耗时；同时记录 `pg_stat_user_tables` 的 seq_scan/seq_rows、`n_tup_hot_upd`、`temp_bytes` 与慢日志（生产 PG15.5 无 `pg_stat_statements`/`pg_stat_io`，本地/staging 另用 `pg_stat_statements`/`EXPLAIN`）。
4. 对照优化前 `baseline/current-baseline.md`（注意本地历史基线为 Redis 7.4，需在 6.2.20 复测并标明版本）与本次结果，确认无重复工具副作用、无事件缺失/重复、回答串流无断尾。

**预期**：成功样本完成且事件/seq 连续、历史与导出可重放，取消样本正确收尾且无残留流；**正常路径用户可见的消息内容、流式顺序、过程事件/工具卡片、历史/导出/权限与优化前一致（NFR-COMPAT-01）**；事件按模型/工具/终态边界成组提交且边界前 flush、delta 不进入延迟批，列表锁/读放大下降，`RuntimeSnapshot` 按需列读且同配置共享不产生重复写入；审计（工具回合批量 + model/egress 微批）完整、坏行不会连带其他请求失败；长循环过程中无 draft 级跨命令 PG 事务，`pool_pre_ping` 不再产生每次 checkout 的隐式事务/空查询；PG 写放大/长事务和空闲扫描较基线下降，Redis 控制延迟（含 `INFO server`）未成为首字瓶颈；相同逻辑模型/工具内容与授权一致。

## S-02 定时任务 50 模型 + 50 工具执行

**目标**：验证 Agent Worker 的模型容量预占/续租/结算、任务事件/checkpoint、结果投递与恢复链路正确。
**负责人**：定时任务验收人员。
**前提**：已创建可控 Agentic 定时任务（或测试专用脚本化模型 + 工具循环，约 50 次模型 + 50 次工具），目标推送入口与无推送任务中心入口各一份；可控制模型延迟超过一次续租周期。

1. 创建并确认定时任务，等待触发，记录执行开始/结束、模型调用次数、工具调用次数和任务结果。
2. 在一次模型调用超过续租周期的运行中打开任务详情/历史，确认等待与运行状态变化；完成后检查任务中心结果与（若有）推送收件。
3. 再触发一个任务并让其失败或重试一次，检查重试后同一执行的任务事件、checkpoint、结果/审计是否完整，是否只产生一次最终业务结果。
4. 查询优化前后 PG 中该任务容量控制/事件/checkpoint 相关操作量与 Redis 控制统计；确认 TaskEvent 在模型/工具/checkpoint/终态/人工等待边界前成组 flush，事件组提交失败整组回滚、无半批；Task reserve 证据含 actor/owner/资源/初始 lease/deadline，完成先 PG 终态证据+审计后再 Redis SETTLE；`_write_checkpoint` 将 `max(seq)` 折入写入且 checkpoint 不再更新 `TaskExecution.last_checkpoint_id`、不重复 `FOR UPDATE`；`TaskExecution`/`RunRecord` 心跳用单语句时钟折叠并命中 HOT（`n_tup_hot_upd`，不是新建窄租约表）。

**预期**：任务成功完成且工具/模型次数符合脚本；Task 阶段新建任务通过 Task 容量 API-29 reserve 一次 PG 归属/target 复核、renew/settle 只核 Redis lease 与 reservation 索引（不经 PG 控制表）；模型等待/续租/结算正常，无重复结算/计数；任务事件顺序/序号与 checkpoint 完整，边界前已提交、失败整组回滚，失败/重试不重复外部副作用，结果只交付一次；正常路径任务/通知/结果语义不变；PG 不再出现该任务逐模型/逐事件的短事务热行写放大；HOT 更新比例提升或至少无回归。

## S-03 Redis 主从/切主、无副本节点故障与恢复栅栏

**目标**：验证生产 Redis 拓扑（6.2.20 Cluster 4M2R、`volatile-lfu`、无 AOF、无全局 WAIT）故障下 fail-closed、`run_id` 检测、PG 恢复栅栏+三分类（两 PG 读取集合）自动重建、初始租约语义、完成顺序、用户无需运维继续新对话/新任务与无副本 shard HA 边界。
**负责人**：平台运维 + 故障验收人员。
**前提**：测试 Redis 6.2.20 Cluster（至少复现 4M2R：部分 master 有 replica、部分无；或注明差异），可重启/隔离主节点、触发切主/主从切换、模拟 slot 迁移/RDB 回退/清空 key、并可在 RESERVE 成功与 PG evidence COMMIT 之间设置确定性阻塞点；可查 PG `model_call_evidence`/审计/事件与 Redis 指标；Lua 显式 KEYS/routing 契约可验证。不能模拟无副本节点时记录未验证 owner。

1. 启动并发模型调用+工具循环 Run/Task，覆盖 reserve 已写 Redis、证据已提交/未提交（阻塞点）、上游等待续租、settle 等窗口；记录 PG evidence/Redis 状态与调用并发上限。
2. 在 **RESERVE 成功但 PG evidence 尚未提交** 时触发 Redis 控制态丢失/重建：leader 置 `AUTO_RECOVERING` 后在 **READ COMMITTED** 事务中对租户容量相关 PG 配置行 `FOR UPDATE` 取得恢复栅栏，等待在途 reserve 短事务提交/回滚；加锁完成后**另起新 SQL 语句**读取证据（不得用提前 REPEATABLE READ 快照或与加锁同语句 CTE）；验证在途 reserve 已提交证据对新 SQL 查询可见并计入容量、失败/回滚则拿不到 allocation 且绝不发上游；重建 READY 后实际获准调用数 ≤ max_inflight（E-05）。
3. 对**有 replica 的 master** 触发切主/重启覆盖 `run_id` 变化：验证 `AUTO_RECOVERING`→READ COMMITTED 新 SQL 两 PG 读取集合（逻辑三分类）重建：
   - 未结算 ACTIVE/UNKNOWN：**仅 PG 证据初始 lease_until 仍有效的 ACTIVE 恢复原 attempt/epoch/owner（可续租/结算）；初始租约已过期但 deadline 未到保守 UNKNOWN 保留容量，不错误释放、不承诺继续续租**（E-06）；
   - 仍在 RPM/TPM 窗口的 SETTLED 按实际 usage/保守预留回填窗口；NOT_SENT 不计窗口；
   - 仍在合法幂等保留期的 SETTLED（即使窗口已过）只恢复紧凑 tombstone/reservation 映射、不计容量，原 attempt 重放不当作新请求（E-08）；同一 attempt 不得用更晚 deadline 延长/超过原 deadline 再预占；
   - dispatch 历史统计允许重置；重建失败/leader 失约幂等重做；`REBUILD_FINISH` 原子 READY；不做 lease TTL 清空、无人工 reset。
4. 重建 READY 后验证无需运维：用户可重试/继续对话、询问上次失败原因（失败错误码/失败事件/审计持久化在 PG）、发起新任务；已过期续租调用按 UNKNOWN 保守处理后续真实完成证据可幂等结算；旧代际/空闲 key/证据保留期由 leader 按批清理；Lua 显式 KEYS/routing 往返符合预算（内部 1 次主要 Lua，API ≤2 Redis RTT）。
5. 对**无 replica 的 master** 模拟故障/隔离：控制面按不可用 fail-closed，恢复后若 `run_id` 变化同样恢复栅栏+三分类（两 PG 读取集合）重建不超发；无自动切主 HA/无 AOF 写入/重启行为按生产约束记录并明确边界。

**预期**：故障期间新调用 fail-closed 可重试、不静默超发；恢复栅栏关闭在途 reserve 与重建竞态，三分类（两 PG 读取集合）重建不丢证据、不错误恢复已续租长调用为 ACTIVE、不丢失 replay 期 SETTLED；完成证据先 PG 后 Redis，无永久占用/重复结算；无 TTL 清空/无人工 reset；用户可重试/新对话/新任务；无副本 shard 按不可用边界记录；不依赖 `WAIT`/AOF/被动 TTL。

## S-04 Redis 不可用、控制态清空、完成顺序与证据自动重建

**目标**：验证 Redis 超时/不可用/OOM/控制态清空/重启、证据写失败、完成 PG 提交与 Redis SETTLE 间崩溃、重建失败时 fail-closed、PG 恢复栅栏/三分类（两 PG 读取集合）/完成顺序/证据对账正确，无人工 reset 且不破坏 PG 事实。
**负责人**：平台运维 + 故障验收人员。
**前提**：可注入 Redis 连接失败/超时/READONLY/CLUSTERDOWN/OOM、删除/回退控制 key、`meta` 缺失/`run_id` 变化，可在 reserve 证据提交/完成 PG 提交与 Redis SETTLE 之间制造阻塞或崩溃；已有成功/失败/UNKNOWN/续租后初始租约过期样本与 PG 审计/事件；可查 `control_state`/证据/指标/日志。

1. 在模型调用、追尾 SSE、取消、后台投递期间让 Redis 不可用：确认模型调用 fail-closed 可重试、不回退 PG 控制表、不静默放行；历史/失败错误码/事件/审计仍落 PG，用户看到可重试错误而非数据错误。
2. 注入证据写失败（RESERVE 成功、返回 allocation/发上游前 PG evidence 提交失败）：确认释放未发送（`release_unsent`）并显式报错，**上游模型未收到请求**；证据提交成功后才允许返回 grant/发上游；模拟完成证据 PG 提交失败：保守保留容量、不宣告成功；Redis SETTLE 失败：caller 可重试、进程崩溃后 SWEEP 按批查询 PG 终态证据幂等对账释放，不永久占用（E-07）。
3. 控制态清空/`run_id` 变化：leader 用 READ COMMITTED 配置行 `FOR UPDATE` 恢复栅栏等待在途 reserve 事务结束，**另起新 SQL 语句**读两个 PG 集合（open ACTIVE/UNKNOWN UNION ALL SETTLED retention_until>now；一条 SQL 同语句快照，逻辑分窗口/重放）重建；仅初始 lease_until 有效的 ACTIVE 恢复，过期/状态不明保守 UNKNOWN（PG evidence UNKNOWN 标记先于 Redis UNKNOWN），dispatch 重置；重建中/失败 fail-closed 可重试，leader 失约下一 leader 幂等重做；无需人工 reset；用户重试/新对话/新任务正常。
4. 模拟已续租数次后初始 PG 租约过期再重启：验证重建把该调用保守恢复为 UNKNOWN、不释放容量、不错误当成 ACTIVE；原调用迟到完成并持久提交终态证据后可由 SWEEP/重试幂等结算释放；无法证明远端结束保留占用；同时验证 replay 期内 SETTLED 在窗口过期后仍恢复紧凑幂等标记，NOT_SENT 不计窗口（E-06/E-08）；SWEEP 在初始状态 ACTIVE/UNKNOWN/重建后 UNKNOWN 下均自动对账释放（E-07）。
5. 注入自动重建失败/栅栏等待超时/leader 切换：不出现半 READY/漏算；证据对账重复幂等；Redis 持续不可用或重建未完成期间新模型调用拒绝；检查 PG 历史/模型与工具审计/事件/最终结果/失败原因可查；Redis key 无凭据/正文；Lua 显式 KEYS/routing。

**预期**：Redis 不可用时模型调用明确失败可重试，事实/失败原因始终在 PG；证据失败绝不发上游；完成顺序 PG 先提交再 Redis 释放，SETTLE 失败/crash 不永久占用；恢复栅栏/三分类（两 PG 读取集合）/初始租约/dispatch 重置正确，无 TTL 清空、无需用户找运维；已有历史/审计完整不可变。

## S-05 Console 模型配置变更、行锁串行与既有排空范围

**目标**：验证配置变更行锁串行关闭排空竞态，同时保持既有 `requires_drain` 差异化业务规则（扩容/同目标轮换/紧急停用不阻塞在途）。
**负责人**：平台管理员验收人员。
**前提**：模型池含共享额度组和独立 Key，可制造活跃/UNKNOWN 模型调用；可观察 Console 操作响应/请求错误；Redis live 索引/控制 meta/配置行锁可观测。

1. 在存在进行中模型调用时，尝试降低 `max_inflight`、收紧 RPM/TPM、换额度组归属、换 provider/endpoint：按既有 `requires_drain` 规则确认被拒绝/要求排空（`MODEL_CAPACITY_DRAIN_REQUIRED`），锁内查询 Redis live/UNKNOWN 并校验 meta/control_state=READY。
2. 同等在途调用期间尝试扩容、同目标密钥纯值轮换/更新、紧急停用：确认按既有业务语义实时生效不被在途阻塞（不新增排空限制/不等待在途排空）；停用按现有语义停止新准入；确认行锁仍串行配置变更与 reserve，不产生旧配置预占（E-11）。
3. 等待在途结束或处理 UNKNOWN 后再执行降额/换归属等，确认排空完成后变更成功；轮换/停用/限流后下一次预占按当前 PG 配置生效，API-09 revision/key_resource 校验不被旧 revision 绕过。
4. 断开 Redis（或使 `meta` 缺失/`run_id` 不匹配/`AUTO_RECOVERING`）后执行需要排空的敏感变更：确认 fail-closed 拒绝且不误报排空成功；扩容/同目标轮换/停用的行锁/实时语义不被错误扩大为排空等待；恢复后正确。
5. 并发竞态：无 live 时同时发起 reserve 与 Console 降额/停用/轮换（受控阻塞点）：reserve 配置 `FOR SHARE` 与 Console `FOR UPDATE` 串行，结果只能是排空检查看见预占而拒绝，或 Console 先提交后 reserve 读新配置；绝不旧配置在排空后成功预占；锁等待超时/失败显式可重试。

**预期**：行锁与排空范围分离准确；所有影响 reserve 的变更与 reserve 串行、无旧配置预占；降额/收紧限流/换归属/换 endpoint 按既有排空规则执行；扩容/同目标轮换/紧急停用实时生效不被新增逻辑阻塞；Redis 不可用/重建中敏感排空 fail-closed。

## S-06 直接升级、排空与回滚演练

**目标**：验证无兼容层的维护窗口升级步骤可执行、历史可追溯、失败可回滚。
**负责人**：发布负责人 + 运维 + 测试负责人。
**前提**：目标环境已有旧版本数据（含已完成 Run/Task、审计、快照、历史事件；当前生产为迁移版本 0067，仓库 head 0070）及旧镜像/数据库备份；允许维护窗口；准备升级迁移包与回滚手册。

1. 发布维护通告（告知窗口内暂停新会话/新任务，升级完成后通过 `/new` 开启新会话即可使用、历史可查）；按 runbook 停止新受理并排空在途 Run/Task/模型调用，保存旧镜像 tag、配置、数据库备份与排空清单；确认无活跃执行/租约；确认生产 0067 到仓库 0069 及本需求迁移（含证据表/草稿占用字段/快照共享）按顺序纳入。
2. 执行迁移与升级部署，检查迁移日志/preflight：旧模型实时控制表中无在途占用；`runtime.model_call_evidence` 与恢复/保留索引、`control.skill_draft` 测试占用字段创建；HOT 索引替换与 `fillfactor`、`TaskExecution.last_checkpoint_id` 删列、`runtime_snapshot` 存量去重（逐列内容预检→规范行→三类引用重指向/引用锁→删重复行→去 `run_id`/建 `(tenant_id, content_hash) WHERE is_deleted=false` 唯一→**删除冗余 `ix_runtime_snapshot_content_hash`**，生产 1,649→112 行）、新增 `artifact` 输出登记唯一表达式索引、其余索引补齐、删旧模型 live 表完成；不新建 Run/Task 窄租约表；启动新服务并确认健康/就绪、控制面 READY。
3. 执行 S-01/S-02 冒烟（短样本）；**按通告让用户通过 `/new` 开启新会话发起对话/任务并确认可用**；查询升级前已完成的历史 Run/Task、旧模型审计、历史消息、产物与导出，确认按原权限全部可查、可重放且数量/内容一致；核对 Snapshot 共享行引用仍有效；启动性能硬门禁基线采集（B-02）。
4. 另在隔离演练环境执行回滚：恢复备份 + 上一版本镜像，确认旧服务可用；记录维护窗口、备份点和回滚期间新写入风险；核对 Redis 新控制面命名空间/代际不与回滚旧版本冲突。

**预期**：维护通告已发送且排空后升级成功，无旧模型 live 表/无 PG-Redis 双写兼容路径；新服务可处理新会话/新 Run/Task，升级前历史会话/消息/审计/产物/快照按既有权限完整可查可重放；回滚步骤可恢复到旧版本且明确数据恢复边界；未排空或不满足前提时升级被阻止而不是带在途执行删除数据；正常路径用户功能不变（同 B-05）。

## S-07 多副本协调、SSE 断线、取消与空闲扫描

**目标**：验证 Runtime/Worker 多副本下事件/追尾/取消/后台循环正确、leader 故障切换、HPA 每 Pod 指标与空闲低扫描。
**负责人**：运行时/平台验收人员。
**前提**：多 Runtime、多 Worker 实例（隔离栈副本或 staging），可观察数据库查询/指标与 Redis；可重启/暂停 leader 实例；可断开 SSE 客户端连接；本地/CI Redis 为 6.2.20，CI PG 为 15.5。

1. 发起长对话并制造 SSE 断线、重连、取消，同时让另一 Run 在运行；观察事件无缺口/重复、追尾停止、取消是否及时生效。
2. 终止当前维护循环 leader 实例，观察 leader 切换与其他副本行为：不清重复清理/无残留锁；维护工作恢复；记录切换时间与指标；确认工作领取（continuation/memory job/worker claim 等）不是 leader-only，仍多 Pod 竞争。
3. 在无用户流量但有多个副本的窗口观察 PG 空闲查询/连接活动：确认 `pool_pre_ping` 不再每个 checkout 产生 `BEGIN/空查询/ROLLBACK`；纯维护循环 leader-only、工作循环由 Pub/Sub/本地 hint + 慢兜底；确认 HPA 指标（`runtime_queue_depth`、`runtime_oldest_queue_age_seconds`、`task_queue_depth`）仍由**每个 Pod** 发布，不因 leader-only 丢失 series；观察 `_tail_stop` 按共享追尾通道/活跃 Run 集合批量查终态（单进程一次）而非每订阅者每空批各查 Run，取消探测按进程活跃集合批量查询，`NotificationPublisher` 在单次往返顺序 SET 水位→PUBLISH，`MessageDeliveryPump`/`ControlDispatcher` 无独立 `database_now` 往返且 ControlDispatcher 空 cursor 无二次扫描。
4. 在 Redis wake/Pub/Sub 不可用/延迟时观察领取、投递、取消是否由 PG 慢兜底继续，且不超出延迟上限；取消由每进程批量查询兜底。

**预期**：SSE 断线重连按游标完整恢复、终态不丢、帧顺序不变；取消及时且不会修改其他 Run；维护 leader 唯一且切换后旧 leader 停止；空闲 PG 扫描与只读回滚明显下降（`_tail_stop`/取消批量、控制/投递时钟折叠与 cursor 修复生效），HPA 每 Pod 指标完整；通知水位先于发布且失败显式告警；wake 丢失只增加延迟不丢事实/权限。

## S-08 长草稿 Shell、Console PG 短事务占用与工作区并发

**目标**：验证 Draft Shell 长命令/并发测试/崩溃恢复无跨 Shell PG 事务，互斥/删除共享 Console PG 权威边界；workspace 生命周期/配额/产物正确；不使用 Redis draft lease。
**负责人**：Skill/工具验收人员 + 性能验收人员。
**前提**：可执行命令的真实草稿与 workspace，能构造 60–100s 命令/超时、并发两个草稿测试、删除/归档/修订竞争、进程崩溃；可查 PG 事务年龄、`control.skill_draft` 占用字段、Console 内部 acquire/release 响应与 Workspace/产物事实；Redis 6.2.20 可用但 Draft 互斥不得依赖它。

1. 在草稿上启动长命令（可控 sleep/长脚本）：期间观察 PG 会话无跨执行 long transaction/idle-in-tx、无 advisory xact/session lock 长期持有；确认 acquire 短事务锁 `control.skill_draft` 行并写入专用占用字段（owner token/execution/run/`test_lease_until` 覆盖获取归档/解包/workspace/命令/差异/回写/释放的绝对操作期限+裕量）后提交，同一事务返回归档快照；Shell 执行期间不持 DB 事务/连接；记录占用截止与剩余预算。
2. 期间从第二实例同一草稿发起测试：返回 `DRAFT_TEST_BUSY`；同时 Console 删除/归档该草稿：同草稿行锁见活跃占用返回 `DRAFT_TEST_BUSY`（不误删/不产生陈旧副本）；release 按 token compare-then-clear；revision CAS 冲突显式。
3. 注入命令进程崩溃、超时或故意让准备/回写阶段耗时变长：验证占用按完整绝对操作期限管理，命令启动前检查剩余时间并将 timeout 收紧到剩余预算，超时/预算耗尽必须停止执行并禁止回写；占用按 PG `now()` 在到期后可被回收，下次 acquire/delete/archive 正常；旧 release/stale token 不得清除新 owner 占用；无高频 PG 续租；workspace 目录失败/清理失败有界补偿与告警，不残留锁/临时目录；断开 Redis 不影响 Draft 占用互斥/删除（无 Redis draft key/依赖）。
4. 记录同一工具执行期间 Workspace 生命周期事务数相对基线：acquire+quota 1 事务、finish(usage+release) 1 事务；usage 未变化不做无效 UPDATE；配额超限返回可见错误；草稿 Shell 不触碰正式数据。
5. 触发 Skill 产物输出并并发/重复登记：`SkillOutputArtifactRegistrar.register` 在单事务按唯一表达式索引查重/插入，同 Run 同路径同 checksum 只产生一行同一 artifact id，不产生重复卡片；并发冲突/DB 失败回读已有行或清理本次多余文件并显式报错，无孤儿文件。

**预期**：长命令期间无 PG 长事务/连接被事务持有、无跨 Shell advisory lock；草稿测试互斥、Console 删除/归档与 revision CAS 共享 PG 权威且 busy 明确；崩溃/过期可恢复、无 Redis 依赖/淘汰风险；workspace 2 事务/配额正确；产物单事务并发幂等交付面不变。

## S-09 快照共享、读路径与保留清理

**目标**：验证同配置多 Run 共享不可变完整快照、读路径不加载冗余列、清理不误删引用；并以生产重复率（1,649 行 / 112 个 hash，93.2% 重复，平均约 24KB/行，TOAST 37.1MB）视角核验收益。
**负责人**：Runtime/数据验收人员。
**前提**：可创建同 Agent/模型/技能/策略的多 Run 和不同配置的 Run；可运行保留清理/构造超期快照与引用关系；可模拟内容 hash 冲突/损坏与并发创建/清理；可查 PG 快照 row/TOAST 大小与读查询列。

1. 连续创建多个同配置 Run 与一个修改配置后的 Run，查询 PG 快照行/内容：同配置共享同一 `(tenant_id, content_hash) WHERE is_deleted=false` 完整内容行，修改配置产生新内容；分别恢复/执行并核对上下文、工具、策略一致；核对写路径 `ON CONFLICT` 冲突后逐列校验内容，异常时显式失败。
2. 在取消/查看历史/导出/记忆任务等读路径观察查询的列与查询计划，确认按 `(tenant_id, snapshot_id)` 校验且只取所需列（`execution_checkpoint` 仅 `policy_json` 等），不再依赖 `snapshot.run_id` 或整行加载 24KB TOAST；确认 `content_hash` 覆盖全部冻结列（schema_version/agent_revision/model_revision/agent_json/model_json/skill_catalog_json/mcp_catalog_json/policy_json/prompt_template_version），且冗余 `ix_runtime_snapshot_content_hash` 已删除、由唯一索引覆盖。
3. 将部分共享快照 Run/任务设为超期但保留一条引用（Run/Continuation/MemoryJob 任一类，含软删引用保守计入），执行保留清理；确认有引用的共享快照不被删除（物理删除仅无引用超期行），历史读取仍正确；模拟并发 Run 创建/记忆入队持 `FOR KEY SHARE` 与清理 `FOR UPDATE` 竞争：不得删除被引用/正在引用的共享行，清理已删时创建按 `(tenant_id, content_hash)` 重试/重建，无悬空引用。
4. 在隔离迁移演练中检查 `content_hash` 相同但内容列不一致的预检：必须中止迁移并告警，不得静默合并；核对 1,649→112 场景的引用重指向行数与受影响行核对（见 S-06/B-04）。

**预期**：同配置多 Run 只保留一份不可变完整快照并可正常恢复/执行，hash 覆盖全部列且不替代内容；读路径所需列/往返减少且无 `snapshot.run_id` 残留依赖、无冗余 hash 索引；保留清理通过行锁+三类引用保护不破坏引用历史，并发创建/清理安全；迁移去重预检不一致中止而非静默合并。

## S-10 渠道回归（企微 + WebChat 必覆盖；MSSWWeb 等外部入口不单独回归）

**目标**：验证共享 Runtime/Worker 优化不改变企微与 WebChat 两条必用入口的接入、回复流、任务与投递语义；外部 IM 入口（MSSWWeb）共用渠道中立路径且无专属改动，不单独做本需求人工回归。
**负责人**：IM/WebChat 验收人员。
**前提**：真实构建产物与隔离四单元栈；可控模型/工具探针；已接通的企微/WeCom 协议探针或测试账号（覆盖 Connector、入站去重、流式回复、持久出站确认与外发投递分支）与 WebChat 浏览器/会话；可断线/重启/取消；Redis 6.2.20（本地/CI 测试为 3M3R 或 standalone；生产实测为 4M2R，需按 S-03/S-04 单独覆盖）。

1. 经企微发送普通文本消息与 Skill/工具执行请求，观察入站身份/入口归属、流式回复与最终答案；断开后重连；在运行中执行一次取消，并验证重复入站消息去重、入口回复目标保持；触发一次后台任务/通知与有结果投递的消息，检查企微回复、任务中心结果与历史一致。
2. 经 WebChat 发起普通对话、Skill/工具执行和后台任务，验证流式/SSE、断线重连补读、运行中取消、页面历史与任务中心/通知结果一致；核对工具/产物交付与主动推送分流符合原行为。
3. 对企微和 WebChat 分别比较优化前后应用日志/业务事实（Run、canonical 事件、message_delivery/channel_notification 记录、WebChat SSE/历史、回复流内容/状态），确认没有新增/缺少消息、重复发送、错误入口归属或协议字段变化。
4. 运行渠道中立机检与共享层自动化测试（Runtime/Worker 事件、任务、投递、取消）；确认本需求不改 `im-gateway`/`im-connector`/`im-core` 通道适配与 `im/harness-im` 规则，Redis 模型控制 key 与 `muad:connector`/`muad:im` 命名空间互不干扰，契约 key 同 slot 测试通过。

**预期**：企微与 WebChat 的受理、去重/重连、流式回复/首字、取消、终态通知与后台任务结果投递均与优化前语义一致（**正常路径用户可见功能不变，delta 流式帧不进入事件组延迟**）；无重复发送/错误入口归属/串租户；模型/egress 审计批坏行隔离不影响其他请求正常收发。由于共享层是渠道中立的且本需求不修改外部入口专属桥接，MSSWWeb 等外部 IM 入口按同一共享路径等价覆盖，不纳入本需求单独人工回归。

## E-01 Redis 超时/响应丢失、证据失败、凭据轮换与 attempt 期限

**目标**：验证模型控制失败/竞争下无超发、无重复结算/副作用、显式可重试；覆盖显式 KEYS/routing 预算、无 WAIT/无 AOF/volatile-lfu、精简证据写失败、完成顺序、恢复栅栏/三分类（两 PG 读取集合）、attempt 原期限与配置行锁/既有排空范围。
**负责人**：故障验收人员。
**前提**：可注入 Redis 超时/丢响应/OOM/READONLY/CLUSTERDOWN/控制态清空/`run_id` 变化；可注入 reserve 后 PG 证据写失败、完成 PG 提交 ack 丢失/SETTLE 失败；可控制 Console 凭据轮换/降额与 reserve 并发；观察 PG evidence/审计/事件与 Redis 状态；不修改 Redis 配置。

1. `reserve` 响应前注入丢包/超时：业务收到显式可重试错误，上游未收到请求；不执行 `WAIT`；重试同 attempt 幂等复用或新 attempt；`AUTO_RECOVERING` 返回可重试；若控制态不确定由恢复栅栏/三分类（两 PG 读取集合）处理；同 attempt 不得提交更晚 deadline/超过原 deadline 再预占。
2. Redis reserve 成功后、返回 allocation/发上游前注入 `model_call_evidence` 提交失败：调用 `release_unsent` 并显式报错，**上游未收到请求**；证据提交成功后才允许返回 grant/发上游；证据只写精简字段（Task actor/初始 lease/deadline/资源），不写 dispatch 历史/续租；renew 不写 PG evidence。
3. 并发 Console 降额/停用/轮换：reserve 配置 `FOR SHARE` 与 Console `FOR UPDATE` 串行；扩容/同目标轮换/紧急停用按既有语义实时生效不被在途阻塞；降额/收紧限流/换归属/换 endpoint 按既有排空规则拒绝旧配置预占；不会用新 Key 消费旧槽位。
4. renew/上游等待期间注入超时/续租失败/节点重启（`run_id` 变化）：本地在安全期限停手；恢复只把初始 PG lease_until 仍有效的 ACTIVE 恢复，已续租但初始租约过期的长调用保守 UNKNOWN/不释放容量（E-06）；后续完成证据幂等结算；重复 settle/迟到结算不二次扣减。
5. `settle` 完成顺序：结果确定后先在 PG 短事务提交终态证据+模型审计/完成边界事实，再 Redis SETTLE；模拟 PG 提交失败保守保留；模拟 PG 已提交但 Redis SETTLE 失败/响应丢失/进程崩溃：caller 重试同 attempt 幂等，或 SWEEP 按 PG 终态证据批量对账释放，不永久占用；验证 `SETTLED` 保留至 max(settled_at+最小保留期, deadline+结算宽限)，清理后 renew/settle 显式 `MODEL_CALL_LEASE_LOST`；控制态清空后自动恢复不 TTL 清空/无人工 reset。
6. 核对 Lua 全部访问 key 显式传 KEYS 且同 slot；API-17/29 renew/settle reservation routing 映射 1 次读取+主要 Lua（≤2 Redis RTT），内部上下文 1 次主要 Lua；sweep/recovery 按批非逐 attempt；脚本仍校验真实 lease/epoch/owner/actor；日志/错误不含密钥/正文。

**预期**：reserve/证据失败不触发上游；凭据/排空规则无竞态且不扩大阻塞；续租失败/初始租约过期按 UNKNOWN 保守处理；完成证据先 PG 后 Redis，SETTLE 失败可对账不永久占用；attempt 期限/显式 KEYS/往返预算可验证；控制错误显式可重试且审计/证据可追溯。

## E-02 Worker 租约丢失、事件/checkpoint 崩溃恢复

**目标**：验证 Agent Worker 执行中断/失约后同一 Task 恢复、事件/checkpoint 完整、无重复外部副作用；验证不新建窄租约表后的 HOT 续租与事件批写。
**负责人**：Worker/任务验收人员。
**前提**：可注入 Worker 进程重启、心跳丢失、Task 事件/checkpoint 提交失败；任务脚本含外部只读/写操作标记与延迟；可观察 `n_tup_hot_upd`/PG 锁等待与事件顺序。

1. 在任务完成模型回合或工具调用前后分别重启 Worker/杀执行进程，等待新 Worker 接管；检查同一 TaskExecution 是否续接、工具调用是否重复。
2. 注入 Task 事件批或 checkpoint 提交失败：验证 TaskEvent 在模型/工具派发/结算/checkpoint/终态/人工等待边界前 flush；**副作用前意图/前置事件已提交；副作用后崩溃不能假定无副作用，按既有 ToolOperation/result inbox/lease recovery 恢复，不盲目重放未知非幂等副作用**；失败整组回滚、恢复后 seq/内容连续；校验 checkpoint 不读写 `last_checkpoint_id`、`max(seq)`/时钟折入、按 `(execution_id, checkpoint_no DESC)` 读取最新行且不重复 `FOR UPDATE`。
3. 检查 TaskExecution 租约字段仍为原有表（未新建 `task_execution_lease`），心跳更新只更新未索引列并通过 `ix_task_execution_running`(不含 lease_until)+fillfactor 争取 HOT；检查新窄 Task 租约表不存在/旧租约语义正确；确认失败/重试不重做未知外部副作用、不产生重复交付。
4. 对比优化前后该任务事件/checkpoint PG 事务计数与宽行写入；确认 Task 容量 API-29 renew/settle 不再查 PG 控制租约表（走 Redis reservation 索引）。

**预期**：同一 Task 在失约/崩溃后由新 worker 按持久 lease/checkpoint 恢复，不复活已终态；事件/checkpoint 按边界协议要么完整提交要么整体不提交，无重复/缺口，边界前副作用有已提交前置事件；外部未知结果按安全语义保留/核实，不自动重复副作用；续租不写宽任务行且 HOT 指标改善。

## E-03 Workspace/Draft 失败补偿与 Console 占用边界

**目标**：验证目录/命令/回写失败时不留 PG 锁/僵死占用/脏草稿写回，Draft 使用 Console PG 短事务占用，workspace 2 事务与配额正确。
**负责人**：工具/Skill 验收人员。
**前提**：可令目录准备失败、命令崩溃/超时、usage 刷新失败、Console 写回 revision 冲突、两个并发草稿测试、删除/归档竞争；可查 PG 占用/租约/文件系统；Redis 可注不可用但 Draft 互斥不依赖 Redis。

1. acquire 占用短事务提交后令 workspace 目录准备失败/创建失败：返回可见错误，占用被释放或到期回收（不得长期阻塞草稿），无残留长事务；验证占用期限覆盖获取归档/解包/workspace/准备/命令/差异/回写/释放的绝对操作期限、准备/回写耗时也计入预算，acquire+quota 合并 1 PG 事务、FS 失败有界补偿。
2. 命令失败、进程被强杀或接近预算耗尽：启动前剩余时间检查生效、timeout 收紧/超时停止执行且不回写；检查草稿测试数据/临时目录、`control.skill_draft` 占用字段、workspace lease、任务事件/结果；占用按 `test_lease_until`（PG 时钟）回收，旧 token release 不能清除新占用；随后同用户重跑可继续；无高频 PG 续租；finish(usage+release) 合并 1 短事务、usage 未变化不无效 UPDATE。
3. 令草稿写回 revision 已被推进或草稿被删除：确认不覆盖新内容、不复活删除草稿；删除/归档期间有未过期测试占用返回 `DRAFT_TEST_BUSY`，无占用/已过期才执行；完成时 usage 更新失败只告警不覆盖成功结果。
4. 并发两个 Draft Shell acquire 同草稿：只一个成功，另一个显式 `DRAFT_TEST_BUSY`；release compare-token 幂等；确认不存在跨 Shell PG 事务/连接/advisory lock，不使用 Redis draft lease；Redis 不可用不改变互斥正确性。

**预期**：失败后无未释放/不可回收的 PG 锁或草稿数据损坏；占用/互斥/删除共享 Console PG 权威短事务，过期可恢复、无 Redis 依赖；成功结果不因统计刷新失败被改写；revision CAS/删除竞争守住；workspace acquire+quota 与 finish 两段事务。

## E-04 事件批/审计批失败、事务归属与唤醒/追尾补查

**目标**：验证 canonical/Task 事件组原子性、副作用前后崩溃语义、AuditBatcher session 事务归属/坏行隔离、模型完成证据顺序、唤醒失败降级与 SSE/续跑恢复；同步工具不新增 ToolOperation。
**负责人**：Runtime/故障验收人员。
**前提**：可在 EventBatcher/审计批/完成证据 PG 提交/Redis SETTLE 注入失败或阻塞；可断 SSE 并观察 PG `canonical_event`/continuation/evidence；可注入 Redis 控制节点变化；覆盖同步工具与已有 ToolOperation 异步工具。

1. 在有事件组待提交时注入 PG 提交失败/瞬断：失败组无半批事件/seq 空洞，调用按错误策略处理/继续；验证组边界前（工具派发/结算/checkpoint/终态前）flush；同步工具不产生额外 ToolOperation 行，已有异步工具既有 intent 保持；delta/SSE 不延迟。
2. 提交成功后令 Redis 唤醒发布/订阅失败/丢失：订阅者由 PG 慢补查追平、无丢重；确认唤醒轻量 Pub/Sub/本地 hint+有界慢轮询（不建持久 token 队列）；重连按最后 seq 重放。
3. 多 Run/多订阅者共用会话：锁序 conversation→run_record→continuation（不引入 run_lease）、源锁只读 fence 列、seq 连续、终态/取消/工具边界先持久化；`_create_run` 不在 202 前等待 Redis wake RTT；比较事件批次/追尾查询；EventBatcher 微批只合并已就绪并发请求、串行组不自等、低并发直接 flush。
4. 审计/事务归属与坏行：工具回合多 ToolCallAudit 通过调用方 session 批插工具结果事务；有完成事务的 model 审计用该事务且模型完成证据优先同事务先 PG COMMIT 再 Redis SETTLE（PG 失败保守保留）；独立/Probe 审计由 AuditBatcher 按表合并已就绪请求（跨 Run 可合并，不混表）；主事务持锁时不调用 AuditBatcher；entry 入队前稳定 ID、重试/不确定复用 ID 幂等、低并发直接 flush、有界背压、caller 等待提交；注入坏行确认回退单条后健康请求成功/坏行仅自身失败不扩散不重复；关闭 drain、无 Redis 审计队列/双写/补偿链、移除未接线 EgressAuditSpool。
5. 注入事件/TaskEvent 边界失败或副作用后崩溃：不暴露半批、恢复后可幂等补写；副作用前意图已提交、结果/审计/完成事件完成边界原子提交；副作用后崩溃按既有 ToolOperation/result inbox/lease recovery，不盲目重放未知非幂等副作用；不把维护补偿当唯一完成协议（E-10）。

**预期**：事件组原子提交、无半批/重复 seq、边界与崩溃语义正确；唤醒丢失只增延迟；审计事务归属与完成事件不冲突、坏行隔离/稳定 ID/无补偿链；模型完成证据先 PG 后 Redis；SSE 重连无缺口；失败显式不产生错误成功收据。

## E-05 READ COMMITTED 恢复栅栏与缺失 PG 证据的预占恢复

**目标**：验证恢复事务使用 READ COMMITTED、配置行 `FOR UPDATE` 锁等待后**另起新 SQL 语句**读取证据，确认此前已提交证据对恢复查询可见，不漏算、不超发。
**负责人**：Runtime/故障验收人员。
**前提**：可在 reserve 的 Redis Lua 返回后、PG evidence COMMIT 前设置确定性阻塞；双连接/真实 PG 15.x（或同一真实栈）可复现 REPEATABLE READ 与 READ COMMITTED 快照差异；max_inflight=1；真实 Redis 6.2.20 Cluster。

1. Runtime A 持有配置行 `FOR SHARE`，RESERVE 成功占用 1，PG evidence 插入阻塞在 COMMIT 前。
2. 触发 Redis 控制态丢失/重启，leader 进入 `AUTO_RECOVERING`，在 **READ COMMITTED** 事务先按固定顺序对配置行 `FOR UPDATE`：确认被 A 阻塞，等待 A 提交/回滚。
3. A 证据最终提交成功后，leader 已完成加锁后**用一条新的 SQL 语句**查询两个 PG 读取集合（open ACTIVE/UNKNOWN UNION ALL SETTLED retention_until>now）；断言 A 的证据对该查询可见（不得用等待锁前已建立快照的 REPEATABLE READ，也不得把加锁和查询合并同一条 CTE/语句），重建容量占用包含 A；A 获准发送但总并发不超过 max_inflight。
4. 另跑 A 证据失败/回滚分支：A 得不到 allocation/绝不发上游，该 lease 无证据不恢复占用；READY 后新请求 B 按重建容量判定；实际获准调用数始终 ≤ max_inflight，无半 READY/漏证据。
5. **缺失证据 + Redis 健康分支（不触发控制态丢失）**：RESERVE 成功后制造 PG 事务回滚/进程崩溃（无法执行 release_unsent），Redis 保持健康；租约过期后 SWEEP 发现过期 ACTIVE 按 PK 查无 PG evidence：验证 SWEEP 不直接释放/不标 UNKNOWN，而是触发现有租户恢复流程（AUTO_RECOVERING+READ COMMITTED 配置行恢复栅栏）；栅栏等待在途 reserve 事务结束并重查确认仍无证据后，在重建中排除该预占并释放容量；后续请求可正常准入、无永久泄漏（max_inflight=1 验证）。
6. **缺失证据 + PG 延迟提交分支**：RESERVE 成功后 PG evidence 事务仍持有配置 `FOR SHARE` 并延迟提交（阻塞在提交前）；触发 SWEEP/恢复：验证恢复栅栏等待该事务结束，不得在事务未结束时直接释放；事务提交后重查能看到有效证据并保留该已提交占用；若 PG 查询失败/事务尚未结束/证据存在（含真实 UNKNOWN）都不得直接释放。
7. 核对恢复查询复用 open/settled_retention 两 partial index、无额外 issued_at 索引/不重复窗口扫描；PG 锁在种子 Redis 前释放；不新增表/索引/后台任务/正常路径 IO。

**预期**：READ COMMITTED 新语句快照在锁等待后可见此前已提交证据；恢复栅栏关闭在途 reserve 与重建竞态；无漏算/超发，不依赖 REPEATABLE READ 提前快照或同语句 CTE。

## E-06 已续租数次、初始 PG 租约过期后 Redis 重启与迟到完成结算

**目标**：验证 Redis-only renew 不写 PG 时的恢复语义，不错误释放容量、不承诺已续租长调用必然继续；覆盖恢复 UNKNOWN 后原调用迟到完成并持久结算。
**负责人**：故障验收人员。
**前提**：模型调用可保持长于初始 lease_ttl；可让 Redis renew 成功多次而 PG evidence 保持初始 lease_until；可重启/清空 Redis；可让原调用完成证据迟到。

1. 发起模型调用，PG evidence 记录初始 lease_until=T0；Redis 多次 renew 到 T1>T0 后，让时间/lease 过 T0（初始 PG 租约过期、deadline 未到）。
2. 重启/清空 Redis 触发 READ COMMITTED 恢复栅栏+两 PG 读取集合重建：断言该 attempt 保守恢复为 UNKNOWN/保留容量，不恢复为 ACTIVE；PG evidence state 标 UNKNOWN 先于 Redis UNKNOWN（失败保持 AUTO_RECOVERING 不 READY）；新请求按重建后真实容量决定（max_inflight=1 时被拒/等待）。
3. 原调用随后返回真实成功结果：Runtime 先在 PG 条件校验/更新 evidence 终态（UNKNOWN→SETTLED 需真实完成证据，单调不可逆）并提交，再 Redis SETTLE 幂等释放；验证释放使用已提交 outcome/usage；无法证明远端结束则保持 UNKNOWN 不被自动清零。
4. 验证 renew 全程零 PG evidence 写；PG 证据 UNKNOWN 状态/迟到完成结算可在重建后正确恢复容量；不按未完成 UNKNOWN 年龄自动释放。

**预期**：只恢复初始 PG 租约仍有效的 ACTIVE；过期长调用保守 UNKNOWN 不超发；迟到真实完成证据持久提交后可幂等释放；用户无需运维，但 PRD 不承诺跨故障续租。

## E-07 PG 终态已提交、Redis 未 SETTLE 时进程崩溃（ACTIVE / UNKNOWN / 重建后 UNKNOWN）

**目标**：验证 PG 完成事实优先与 SWEEP 对账覆盖所有初始 Redis 状态，避免 Redis 成功前/进程崩溃导致永久占用。
**负责人**：Runtime/故障验收人员。
**前提**：可让模型真实完成并在 PG 完成事务 COMMIT 后、Redis SETTLE 前杀进程；参数化初始 Redis 状态：ACTIVE（lease 未过期）、UNKNOWN（冻结/租约到期后 mark 或已 expired）、重建过程中恢复为 UNKNOWN；max_inflight=1；真实 PG+Redis 6.2.20 Cluster。

1. 参数化场景 A：PG evidence SETTLED/outcome/usage/retention_until+模型审计已 COMMIT，Redis 状态初始为 **ACTIVE** 且 active:expiry 仍含/已过期；在调用 Redis SETTLE 前强杀进程。
2. 参数化场景 B：Redis 状态为 **UNKNOWN**（不在 active:expiry，存在 unknown:index），PG evidence 已 SETTLED；进程崩溃/未重试。
3. 参数化场景 C：重建过程中该 attempt 恢复为 UNKNOWN 后 PG 终态证据提交但 Redis 未释放；进程崩溃。
4. 等待/触发 leader SWEEP（复用同一 SWEEP+unknown:index，无新后台服务）：对每个参数化场景确认 SWEEP 合并过期 ACTIVE 与 `unknown:index` 有界轮转 UNKNOWN 批次，批量按 PK 查 PG 终态证据→按已提交 outcome/usage 幂等内部对账释放（NOT_SENT 仅内部受信；公共 API 仍拒 UNKNOWN+NOT_SENT），max_inflight 释放后可新预占；验证本批无过期 ACTIVE 且无待核对 UNKNOWN 时不查 PG evidence、未完成 UNKNOWN 不重复 UPDATE、不因 UNKNOWN 年龄长自动释放容量；evidence 清理在必要对账后且 Redis 无待释放占用/可用时才删除，完成证据不会先于对账被删。
5. 模拟 PG 完成 COMMIT 响应丢失/同 attempt 重试复用原终态，不重复审计/不二次扣减；模拟 Redis SETTLE 已成功响应丢失，对账幂等 released=false；验证非法/矛盾状态不污染 PG（见 E-10）。

**预期**：ACTIVE/UNKNOWN/重建后 UNKNOWN 三种初始状态在 PG 已完成、Redis 未释放后崩溃均可被 SWEEP 自动对账释放；UNKNOWN 轮转不饿死、无过期 ACTIVE 且无待核对 UNKNOWN 时不查 PG、未完成不重复写、不按年龄释放、清理不早于必要核对；无永久占用。

## E-08 两 PG 读取集合（UNION ALL）、幂等保留期与窗口/NOT_SENT 语义

**目标**：验证恢复逻辑三分类通过两个 PG 读取集合一条 UNION ALL 获取，窗口/重放分类、NOT_SENT 不计窗口、attempt 原 deadline 不可延长。
**负责人**：故障验收人员。
**前提**：可配置短 RPM/TPM 窗口与较长最小保留期；可触发重建/重放/超期 reserve；可观测 SQL 语句/查询计划。

1. 准备四类 evidence：open ACTIVE/UNKNOWN；SETTLED 仍在 RPM/TPM 窗口内（retention_until>now）；SETTLED 已过窗口但仍 retention_until>now；SETTLED 已过 retention_until；另含 NOT_SENT 终态。
2. 清空/重启 Redis 触发重建，核对 leader 在 READ COMMITTED 加锁后以**一条新 SQL 语句** `open ACTIVE/UNKNOWN UNION ALL SETTLED AND retention_until > recovery_time` 读取（复用 open(tenant,id) 与 settled_retention(tenant,retention_until,id) 两 partial index；不建 issued_at 索引/不单独重复查询窗口内 SETTLED）；断言恢复只取两集合，内存再分窗口影响/仅重放。
3. 窗口内 SETTLED 按实际 usage/保守预留回填 req/tokens；窗口外但 retention_until>now 的 SETTLED 只恢复紧凑 tombstone+reservation 映射、不计容量/窗口；NOT_SENT 不计窗口请求/token；原 attempt 重放幂等/显式 LEASE_LOST，不当作新请求再预占。
4. 构造更晚 deadline 的同 attempt reserve 与超过原 deadline 的 reserve：均拒绝（不得延长合法重放期/不得进入新预占）；retention 过期/窗口外不得复用 attempt id。

**预期**：两 PG 读取集合通过一条 UNION ALL 同语句快照取得全部恢复事实；逻辑窗口/重放分类正确；NOT_SENT 不计窗口；attempt 原期限不可延长；无额外索引/重复窗口扫描。

## E-09 Task 租约重建前后 actor/owner/tenant/epoch 与软删/终态语义

**目标**：验证 Task evidence 含 actor/execution/owner，重建后权限一致；非法请求被拒后 PG evidence 不变；明确 Task 软删/终态后的 renew/settle 行为。
**负责人**：Worker/Runtime/故障验收人员。
**前提**：真实 PG+Redis；可创建 Task 执行并发起 API-29 reserve/renew/settle；可模拟任务软删/终态与 Redis 重建；可构造错误 actor/tenant/owner/epoch。

1. Task reserve：证据落 task_actor_user_id/execution/owner/资源/初始 lease/deadline；验证请求 actor 与冻结 actor 不符、tenant/owner 不符被拒且 PG evidence 不产生/不改变。
2. 清空/重启 Redis 触发 READ COMMITTED 恢复：验证重建保留 Task actor/execution/owner；原 Task renew/settle 仅用冻结 actor 校验且权限一致，不因 Redis 无 Task 行丢失授权；错误 actor/tenant/owner/epoch 请求被拒，并核对 PG evidence 行内容/状态保持原值不变（拒绝发生在 PG 条件更新前/不匹配不写）。
3. Task 软删或进入终态后再 reserve：拒绝新预占；已存在租约的 renew/settle 按冻结 actor 允许收口/释放（settle 先 PG 条件校验后 Redis SETTLE），不泄露/不误释放其他 Task。
4. 验证 API-29 renew/settle reservation routing 1 次读取+1 次主要 Lua（≤2 Redis RTT），renew 零 PG evidence；sweep/recovery 批量不逐 attempt。

**预期**：重建后 Task actor/tenant/owner/epoch 授权一致；非法请求拒绝且 PG evidence 零变化；reserve 与存量收口区分清晰；无 PG 重查 Task 热点。

## E-10 模型完成证据/审计/事件提交中断、矛盾结果重放与同步工具边界

**目标**：验证完成证据+模型审计+完成边界事务顺序与 AuditBatcher 事务归属，不出现错误成功/重复审计/额外 ToolOperation/已持久结果被覆盖。
**负责人**：Runtime/验收人员。
**前提**：可注入 PG 完成事务失败、提交确认丢失、矛盾结果重放、模型审计批失败/坏行、事件边界失败、主事务持锁阻塞；覆盖同步工具与已有 ToolOperation 异步工具。

1. 模型结果已完成：注入 PG 完成事务（evidence 条件更新+模型审计/完成事实）失败——不得先 Redis SETTLE/宣告成功，容量保守保留；重试同 attempt 幂等成功后再 Redis SETTLE。
2. **矛盾结果/确认丢失**：同一 attempt 已持久 SETTLED（outcome/usage 已提交）后，重放不同 outcome/usage（例如成功改为 NOT_SENT/不同 tokens）：PG 条件校验拒绝矛盾结算、已持久结果不被覆盖、Redis 不按矛盾输入释放；重放相同结果幂等成功；模拟 PG COMMIT 确认丢失，同 attempt 重试读取/复用原终态与 usage，不重复审计/不二次扣减；Redis SETTLE 严格使用 PG 已提交 outcome/usage。
3. 有完成事务的模型审计通过调用方 session 与 evidence 同事务写入；独立/Probe 审计经 AuditBatcher 合批（跨 Run 已就绪同表合并、稳定 ID/不确定重试复用、低并发直接 flush、背压、关闭 drain）；注入坏行确认回退单条后健康请求成功/坏行显式不重复不扩散；主事务持锁时不调用 AuditBatcher（无连接/锁等待死锁）。
4. 同步工具执行确认沿用既有事件/结果边界与审计，不新增 ToolOperation；异步工具既有 ToolOperation intent 保持；结果/审计/完成事件完成边界原子提交，副作用后崩溃恢复不重放未知非幂等副作用；事件边界失败不暴露半批，恢复幂等补写；EgressAudit 保持请求前后独立批处理；无 Redis 审计队列/双写/补偿链、移除未接线 EgressAuditSpool。

**预期**：模型完成证据与审计先 PG 后 Redis 顺序不可绕过；非法/矛盾结果不污染 PG、不覆盖已持久结果；审计事务属于正确 owner/坏行隔离；同步工具无额外 PG 操作；无错误成功或重复。

## E-11 在途调用时的扩容、轮换、降额与紧急停用

**目标**：验证配置行锁不扩大既有排空范围，保持差异化 `requires_drain` 业务规则。
**负责人**：Console/模型管理验收人员。
**前提**：有活跃模型调用；可执行凭据/额度组更新、扩容、同目标轮换、降额、收紧 RPM/TPM、换归属/provider/endpoint、紧急停用；可观察响应与 Redis live/UNKNOWN。

1. 在有 live 调用时扩容 `max_inflight`、同目标纯值密钥轮换、紧急停用：按既有业务规则应实时生效，不被新增行锁/排空校验阻塞；停用后新预占立即按现有语义拒绝/停止新准入；在途调用继续按既有租约完成/收口。
2. 有 live/UNKNOWN 时降 `max_inflight`、收紧 RPM/TPM、换额度组归属、换 provider/endpoint：按既有 `requires_drain` 返回 `MODEL_CAPACITY_DRAIN_REQUIRED`；排空后成功。
3. 并发 reserve 与上述变更：配置 `FOR SHARE`/`FOR UPDATE` 串行，无旧配置排空后预占；扩容/轮换不被在途阻塞，降额/换归属按规则排空。
4. 对比改造前后行为断言正常业务语义不变；锁超时/Redis 排空检查失败显式可重试。

**预期**：扩容/同目标轮换/紧急停用保持实时生效；降额/收紧限流/换归属/换 endpoint 按既有规则排空；行锁关闭竞态但不扩大阻塞范围。

## E-12 管理结算顺序、action_id 绑定与 Console 异常退出

**目标**：验证 API-30 统一执行顺序、授权审计持久不丢、action_id 内容绑定与幂等结果审计，非法重复请求被拒。
**负责人**：Console/Runtime/安全验收人员。
**前提**：可制造 UNKNOWN；Console 管理员与受信内部服务可用；可在授权审计前/后、PG evidence 终态前/后、Redis SETTLE 前/后、结果审计前注入失败/崩溃；可构造同一 action_id 不同 attempt/actor/内容请求。

1. 管理员发起 API-30：验证顺序为 **Console 鉴权→授权审计 COMMIT**（`control.config_audit_log` 确定性 PK=uuid5(tenant+action_id)，绑定 tenant/actor/attempt/操作类型/证据摘要/override 原因）→**Runtime PG evidence 条件终态更新 COMMIT**（校验授权事实/action_id/身份/UNKNOWN 状态/证据合法→SETTLED）→**Redis SETTLE**（按已提交 outcome/usage）→**Console 结果审计**（确定性 PK=uuid5(tenant+action_id+result)）；授权审计写失败不得释放。
2. 授权审计提交后模拟 Console 在 PG 更新前/后或 Redis SETTLE 前崩溃：重试同 action_id 按上述顺序幂等继续；Runtime PG 条件更新/Redis SETTLE 幂等、证据终态单调；不重复释放；授权审计永久存在。
3. 释放成功后模拟结果审计写失败：状态可幂等补写，重试同 action_id 写结果审计不重复；不宣告未授权成功。
4. **action_id 内容绑定**：同一 action_id 换 attempt、换 actor、换操作类型、换证据摘要或 override 原因，必须在授权审计检查处拒绝（不能仅凭确定性主键冲突就继续执行），且不触发 PG 更新/Redis 释放；未授权/跨租户/非 UNKNOWN/无证据且无显式 admin_override+reason 拒绝；普通 API 仍拒 UNKNOWN+NOT_SENT；管理操作低频写审计成本可接受，无后台队列。

**预期**：统一顺序授权审计→PG 证据终态→Redis SETTLE→结果审计；不可逆释放前授权事实已持久；异常退出不永久丢授权/不重复释放；同 action_id 内容不一致全部拒绝；结果审计可幂等补写；权限/状态校验严格。

## B-01 UNKNOWN 上限、三分类（两 PG 读取集合）自动重建、attempt 原期限、管理结算先审计与主动清理/保留量上限

**目标**：验证 UNKNOWN/控制态丢失三分类（两 PG 读取集合）恢复（栅栏/初始租约/replay 期 SETTLED）、settled 保留期/attempt 原期限、API-30 先授权审计、显式 KEYS/routing 预算与 key/资源/证据边界，以及主动清理吞吐/保留量硬上限/大量 tombstone 有界恢复/清理负载对在线调用的影响；适配 volatile-lfu/无 AOF/无副本，无需人工 reset。
**负责人**：平台/故障验收人员。
**前提**：可制造 UNKNOWN/控制态清空/run_id 变化/in-flight reserve 阻塞点；可配置 UNKNOWN 上限/最小 tombstone 保留期/结算宽限；可查 Redis key/内存/index/命令、PG evidence/管理审计/日志指标；测试 Redis 6.2.20；具备 Console 管理员身份+受信内部调用 API-30。

1. 超过 UNKNOWN 上限：新调用 fail-closed+告警并保留占用；正常完成证据结算后恢复；不以 TTL 到期清零 UNKNOWN。
2. 两 PG 读取集合自动重建：清空/`run_id` 变化后 leader 在 READ COMMITTED 配置行 `FOR UPDATE` 恢复栅栏等待在途 reserve 事务结束，另起新 SQL 语句一条 `UNION ALL` 读取 open ACTIVE/UNKNOWN 与 SETTLED retention_until>now（复用 open/settled_retention 两 partial index；逻辑分窗口/重放）；仅初始 lease_until 有效的 ACTIVE 恢复（续租后初始过期保守 UNKNOWN 不释放容量），replay-only 仅紧凑墓碑/reservation 映射不计容量；dispatch 重置；SWEEP 覆盖过期 ACTIVE+unknown:index 轮转 UNKNOWN 批量 PG 证据对账（无过期 ACTIVE 且无待核对 UNKNOWN 时不查 PG、未完成不重复 UPDATE、不按年龄释放、evidence 清理不早于必要核对）；失败/leader 失约幂等重做；无 TTL 清空/无人工 reset；用户继续对话/新任务。
3. API-30 管理结算：Console 管理员鉴权+租户正确+受信内部调用；统一顺序 **授权审计 COMMIT**（确定性 PK=uuid5(tenant+action_id)，绑定 tenant/actor/attempt/操作/证据摘要/override；授权失败不释放）→**Runtime PG evidence 条件终态更新 COMMIT**→**Redis SETTLE（按已提交 outcome/usage）**→结果审计（确定 PK 可幂等补写）；同 action_id 不同 attempt/actor/操作/证据内容必须拒绝；覆盖带完成证据、显式 `admin_override`+reason、未授权/跨租户/非 UNKNOWN/无证据拒绝；普通 API 仍拒 UNKNOWN+NOT_SENT；Redis/Console 异常退出重试同 action_id 不重复释放、不永久丢授权（E-12）。
4. settled:index 与 attempt 原期限：SETTLED 持久无 TTL 保留至 max(settled_at+最小保留期, deadline+结算宽限)；`NOT_SENT` 不计窗口；窗口内同 attempt 幂等、清理后 renew/settle 显式 LEASE_LOST；同一 attempt 不得通过更晚 deadline 延长或超过原 deadline 再进入新预占；窗口外不得复用 attempt ID；旧 gen/空闲 cap/dispatch/workload/终态证据按 retention_until 清理（bounded SCAN/index，无 KEYS/扫描全表），活跃/tombstone/evidence open 不被 volatile-lfu 被动淘汰。
5. 大并发短调用+长命令混合：Redis 内存/key/PG evidence 稳态符合 `SETTLED≈完成率×保留时间`、`evidence≈ACTIVE+UNKNOWN+保留期 SETTLED`；控制值无密钥/正文；OOM/READONLY/CLUSTERDOWN fail-closed；Lua 显式 KEYS 同 slot；内部 reserve/renew/settle 1 次主要 Lua、API renew/settle ≤2 Redis RTT、sweep/重建按批；记录 Redis CPU/memory/latencystats/完整脚本 P50/P95/P99 与 `INFO server`。
6. 保留量硬上限与持续到期清理：按保留期构造 127/128/129、8192/8193 边界与混入受保护 ACTIVE/UNKNOWN 的到期记录，验证到期筛选使用 Redis 服务端时间、空载无到期项零 lease 读/零正常 PG 清理、可删除 evidence 不被受保护记录长期饿死；持续 50/s 与 122/s（500 槽位口径）到期流量下 backlog 收敛；快速失败风暴达到 `model_control_max_retained_attempts` 后新 reserve 返回可重试拒绝、已有 ACTIVE 仍可 renew/settle、清理释放后自动恢复；记录实测吞吐/积压/P95/P99/Redis CPU/PG WAL，校准 500k 候选上限与批次数（非仅按估算宣称安全）。
7. 清理中断/恢复与在线影响：模拟 PG 删除失败、PG 提交成功但 Redis 清理失败、Redis 状态丢失后无 tombstone 的历史过期 evidence，验证 PG-first 顺序无永久残留、幂等重试与低频 PG 兜底清理；对接近 10 万/50 万条 SETTLED 记录执行真实恢复，记录峰值 RSS、恢复耗时、PG 配置锁持有时间及恢复期间恢复 leader 切换/失权（旧 leader 不得继续删除/种子、新 leader 可完成）；清理负载期间在线调用 P95/P99/Redis CPU/PG WAL 无不可接受退化；重跑包含主动清理/上限代码的真实候选 A/B 与性能门禁（不改历史基线）。

**预期**：UNKNOWN 超限 fail-closed 不自动丢弃；三分类（两 PG 读取集合）恢复无漏算/不错误恢复续租长调用/不丢 replay 标记、无人工 reset；管理结算先授权审计不永久丢失/不重复；attempt 原期限/清理/显式 KEYS/routing 预算/内存证据边界可验证。

## B-02 性能基线强制硬门禁（修订原则/全场景/RPC 预算/证据成本）

**目标**：以同环境重复 A/B 证明单位成功请求的 PG 总 IO 明显下降且整体性能不退化；完整呈现原始数据/分项与噪声，性能验收为强制完成条件。
**负责人**：性能验收人员 + 运维 + 测试负责人。
**前提**：同硬件、数据量、执行 profile、副本数、软件版本；基线脚本与 400/600/800 profile；本地/CI Redis 6.2.20、CI/生产 PG15.5（无 `pg_stat_statements`/`pg_stat_io`、`track_io_timing=off`）；隔离环境可注入 Redis/PG 故障；历史 Redis 7.4 数据仅参考，最终在 6.2.20 环境补齐对照。

1. 准备优化前/后同环境，重复运行覆盖：195 模型/193 工具单 Run 基线、单任务 50×50、真实长 Draft Shell（60–100s，覆盖准备/回写完整期限）、真实 Egress 审计+Skill 产物登记、空闲多副本、400/600/800 并发、Redis 重启/切主/不可用/恢复栅栏重建、PG 断连恢复；记录重复方差。
2. 同时采集逻辑 IO 与物理 IO：PG `pg_stat_database`（xact_commit/net、xact_rollback、blks_read/hit、temp_bytes）、`pg_stat_user_tables`（seq_scan/seq_rows/n_tup_hot_upd/dead_tup）、`pg_stat_user_indexes`、`pg_stat_wal`、`pg_stat_activity`、慢日志、WAL/块/磁盘 iostat/cgroup；本地/staging 加 `pg_stat_statements` 与 `EXPLAIN (ANALYZE, BUFFERS)`。对比基线（net commit≈3,305、总 BEGIN≈15.4k、rollback≈12,004、总 SQL≈50.5k net、业务 SQL≈20.9k net、shared blocks hit≈1,120,062、WAL≈3.06MB）时完整呈现原始数据/分项：**单位成功请求的 PG 总 IO 必须明显下降**；Workspace 5→2、Draft 跨 Shell 长事务 0、旧模型热行写消除、Snapshot 重复写消除；**单独计量精简 evidence INSERT/终态 UPDATE/清理周期 WAL、索引体积、HOT 比率以及完成证据+模型审计同事务合并后成本**；必要证据/配置锁造成某项局部上升计入总成本，不机械要求每项下降。
3. 采集 Runtime/Redis 并核对正常 IO 预算：单 Run 服务侧固定耗时、首字、模型前置调度、单工具开销、事件持久化、审计提交、任务受理、取消生效、历史查询、CPU/内存/连接池等待/事件循环延迟；正常 IO 预算——配置+evidence INSERT 1 PG 短事务+1 Redis Lua、renew 0 PG+1 Lua、完成 evidence UPDATE+模型审计/完成事实 1 PG 短事务+1 Lua、API-17/29 续租 0 PG ≤2 Redis 往返、结算 1 必要完成事务 ≤2 RTT、空闲且无过期/待对账不查 evidence 业务行；195 次调用相关 SQL 优化前约 2,535→理想约 780（-69.2% 仅估算，不代表物理 IO 同幅，必须实测）。Redis 每调用往返、完整 `RESERVE/RENEW/SETTLE` Lua P50/P95/P99（含 `INFO server`）、每 master CPU/内存/请求分布、同租户 400/600/800 最热 master、UNKNOWN/SETTLED/reservation/evidence 稳态内存、SWEEP unknown 轮转批/零查询、对现有服务影响；确认事件/审计数量完整（禁止少写审计/事件/功能/并发或提前失败降 IO）。
4. 采集验收判断：**成功率/吞吐/关键延迟在主要场景不得出现可重复退化**；低并发与高并发延迟预算分别设定/解释；接近零或受采样噪声影响的指标（如基线已为 0 的物理读）单独解释、不机械要求再下降；Redis 故障（恢复栅栏/初始租约/对账/无人工 reset）与正常性能场景分别评价；出现可重复退化必须定位修复后重测；原始数据/分项/环境差异/owner 完整归档，未通过不得判定完成。

**预期**：全部场景同环境重复 A/B 达标；单位成功请求 PG 总 IO 明显下降，PG/证据/Runtime/Redis 分项与原始数据完整呈现，成功率/吞吐/关键延迟无重复退化；Redis 往返预算/完整脚本/最热 master/稳态内存/证据清理周期可接受；无审计/事件缺漏或提前失败；性能报告作为 Task 完成强制证据。

## B-03 空闲扫描、索引命中、长事务与连接恢复边界

**目标**：验证空闲/长会话/连接断开下没有空转扫描、错误索引、长事务和预检查询回归；覆盖生产实测缺索引与统计口径限制。
**负责人**：性能/DBA 验收人员。
**前提**：隔离库含足够历史事件/通知/记忆/任务数据并运行多个 Runtime/Worker 副本，可断开/重启 PG 连接；可观察慢查询/查询计划/连接池指标；生产 PG15.5 无 `pg_stat_statements`/`pg_stat_io`、`track_io_timing=off`。

1. 无用户/任务流量观察一段窗口：按副本/循环记录 PG 语句/连接 checkout/`SELECT 1`/空查询事务/业务表 seq scan/rows examined/`temp_bytes`；确认只有低频索引兜底/本地统计，`pool_pre_ping` 不再每个 checkout 开启隐式事务（空闲 `xact_rollback` 显著下降）。
2. 构造长会话/历史分页、迟到结果、记忆过期/确认过期、通知/事件/上传保留清理、Workspace 维护、恢复/清理 evidence，检查查询计划命中新增 partial/表达式索引（`canonical_event` retention+USER_MESSAGE recency、`run_record`/`run_continuation` claim 改写、`channel_notification` INCLUDE 快照+retention partial、`tool_result_inbox` late、memory globals、`artifact` 输出唯一表达式索引、`model_call_evidence` open(tenant,id) 与 settled_retention(tenant,retention_until,id) 两 partial），确认没有 lease_until 索引/重复 reservation 唯一索引/覆盖全部状态的无效 partial index，无全表/全索引空扫/outerjoin 扫整表；核验生产长窗曾见 seq_rows 高值已消除/下降。
3. 断开/终止空闲 PG 连接或短暂重启 PG，观察连接池恢复/下一次请求成功；核对正常热 checkout 不再每次执行 `SELECT 1/额外事务`；写操作中途失败不被静默重放；验证 `runtime_snapshot` 读路径只取必要列（不加载 24KB TOAST 整行）；验证 `memory_cache` scope version 读取保持实时、未引入无失效 TTL 缓存（记忆变更下一次请求立即可见）；会话最近活动排序仍按 `USER_MESSAGE.create_time` 语义（未被误改为 `last_message_at`）且命中 recency 索引。
4. 采样 `pg_stat_activity` 长事务/idle-in-tx 与 `pg_stat_user_tables.n_tup_hot_upd`：执行长 draft/workspace/工具并发，确认无跨执行命令长事务；确认 `run_record`/`task_execution`/`conversation` 心跳/事件更新在替换索引+fillfactor 后 HOT 比例改善（或至少无回归），未新建 `run_lease`/`task_execution_lease` 窄表；`TaskExecution.last_checkpoint_id` 不再更新；确认 `runtime_snapshot` 旧 `ix_runtime_snapshot_content_hash` 不存在；检查 `egress_audit`/`model_invocation_audit`/`tool_call_audit` 体积/索引增长与 seq scan 已被监控归因，未无策略删除审计。

**预期**：空闲副本不重复扫描业务表；历史/清理/迟到/过期/产物/通知等查询走匹配索引且无 outerjoin 整表扫描；连接失效可恢复且无普遍 pre_ping 额外查询；长命令期间无 PG 长事务/宽行续租写放大；正常路径会话排序/记忆可见性等语义不变；异常只影响对应事务且显式失败；审计膨胀纳入监控而不盲删；统计计数重置/无后台日志边界按 B-02/B-04 记录。

## B-04 存量迁移边界（UNKNOWN/历史审计/回滚）

**目标**：验证直接升级前旧 UNKNOWN/在途数据、历史审计与旧快照迁移边界符合定义；覆盖生产 0067→0069→0070 顺序与 Snapshot 共享 93.2% 重复场景。
**负责人**：发布负责人 + 数据/DBA 验收人员。
**前提**：隔离环境旧版本库中有历史 Run/Task/事件/模型审计/旧快照（含重复 `content_hash`；可用生产比例 1,649→112 造数）、旧模型实时控制表 ACTIVE/UNKNOWN 行、进行中 Run/Task；准备备份/旧镜像与迁移脚本；可用只读 PG 探针 `scripts/probe_runtime_pg.py` 采样。

1. 在旧版本制造在途 Run/Task 与 ACTIVE/UNKNOWN 模型租约，按 runbook 尝试直接升级：确认排空检查会阻止带在途执行切换，按操作排空/取消后继续；核对生产当前 0067 到仓库 0069 及新增迁移按顺序完成。
2. 在排空前导出旧模型审计/历史摘要并记录；执行迁移/快照去重/删旧表演练：新增精简 `model_call_evidence`（PK=call_attempt_id；open/settled_retention 两 partial 索引；不建 lease_until/重复 reservation/无效全状态 partial）、`control.skill_draft` 专用测试占用字段；快照按 `(tenant_id,content_hash)` 逐列严格内容预检（hash 冲突/内容不一致中止告警），保留最早规范行，持引用锁批量重指向三类 snapshot_id 并校验行数，删重复行、去 `run_id`/建 `(tenant_id,content_hash)` 唯一；确认历史 Run/Task/事件/审计/快照可读、`snapshot.run_id` 改 `(tenant_id,snapshot_id)` 无越权；旧 UNKNOWN 在备份可追溯；新控制面维护窗空状态启动或运行期从证据自动重建；确认未新建 Run/Task 窄租约表、HOT/fillfactor 与 `last_checkpoint_id` 删除符合设计。
3. 在迁移/启动失败注入点分别验证：迁移停止不留下半可用 schema，恢复备份+旧镜像成功；新版本停机不污染旧控制表；记录恢复点/维护窗口内新数据风险；验证生产 Redis 4M2R（含无副本节点）启动/自动证据重建/回滚行为按 S-03/S-04。
4. 用旧版本镜像尝试连接迁移后 schema，确认 readiness/启动检查显式失败而不是带缺表/缺列运行（禁止混跑）。

**预期**：排空检查阻止带在途执行删除数据；历史审计/事件/快照完整可查，重复快照去重内容一致且引用保护正确；旧 live/UNKNOWN 行有备份可追溯、新控制面维护窗空状态或运行期证据自动重建不超发；回滚脚本恢复到旧镜像+备份，混跑旧版本不静默成功；生产 PG 统计重置/无日志风险与 Redis 无副本/无 AOF 边界记录并明确 owner。

## B-05 正常路径用户可见功能不变、`/new` 升级与无运维自动恢复对话

**目标**：验证正常路径最终用户功能/API 语义/错误码不变；验收维护通告→排空→直接升级→`/new` 新会话→历史可查；验证 Redis 控制态丢失自动恢复后用户无需运维即可继续对话、询问失败原因并发起新任务。
**负责人**：产品/聊天/任务/Console 验收人员 + 发布负责人。
**前提**：真实构建产物、真实浏览器与真实服务（隔离或批准的 staging/维护窗口）；覆盖 WebChat、企微、定时任务、Console 管理、产物/通知；准备升级前已完成历史会话/任务/审计/产物样本；隔离环境可注入一次 Redis 控制态丢失。

1. **升级前通告与排空**：确认维护通告明确窗口、暂停新会话/任务、升级完成后通过 `/new` 开启新会话、历史可查；按通告窗口停止新受理并排空旧在途 Run/Task/模型调用；记录旧版本历史会话/任务/审计/产物样本。
2. **升级与 `/new`**：完成 0067→0069→0070（合并迁移：证据表/草稿占用字段/快照共享）、部署新版本；用户通过 `/new` 新建会话/任务发起对话、Skill 工具、定时任务、产物交付与通知，验证正常可用；不要求跨升级续跑在途会话，不要求故障期零失败。
3. **正常路径功能回归**：对比升级/优化前后用户可见结果——消息内容、首字与流式顺序、过程事件/工具卡片、取消与终态、断线重连、历史分页、任务重试/等待/人工交互/结果、通知与主动推送、产物下载、记忆注入、权限/租户隔离/错误码/文案；确认无功能差异/重复缺失消息/错误入口归属。
4. **历史可查**：按原权限查询升级前历史会话/消息、Run/Task、模型/工具/egress 审计、产物下载/导出、Snapshot 关联历史；确认可查可重放、数量内容一致，内部 snapshot_id 共享不改变外部结果。
5. **Redis 控制态丢失后的用户体验（无运维，不承诺在途长调用必续期）**：在隔离窗口注入 Redis 控制态清空/`run_id` 变化；等待恢复栅栏/三分类（两 PG 读取集合）自动重建（leader 自动 READY，无人工 reset）；在途已续租且初始 PG 租约过期的长调用按 UNKNOWN 保守处理而非错误恢复 ACTIVE；用户无需联系运维即可重试/继续新对话、询问 agent“上次为什么失败”（失败错误码/失败事件/审计持久化可读）、发起新任务成功；无需人工清理 UNKNOWN/窗口。
6. **故障/正常边界与质量**：验收报告把故障/降级（Redis 不可用/切主/重启/自动重建、PG 失败、迁移失败）单列到 S-03/S-04/E-01/E-04；确认测试/代码质量符合 NFR-QUAL-01（自动化测试、函数规模、显式错误、无静默吞错）。

**预期**：正常路径最终用户功能、API 语义与错误码不变；维护通告、排空、直接升级、`/new` 新会话、历史/审计/产物可查闭环通过；Redis 控制态丢失后自动证据重建无需运维，用户可继续对话/询问失败原因/新任务；无 PG↔Redis 双写/双读兼容层；故障行为单独记录且 fail-closed/可恢复；代码质量可核验。

## B-06 遗漏项与设计纠偏专项（第二轮 Review 对齐）

**目标**：验证 v0.7 补齐/纠偏全部落地且不改变正常路径用户结果：READ COMMITTED 恢复栅栏/两 PG 读取集合/初始租约、完成证据+审计先 PG 后 Redis SETTLE、AuditBatcher session 事务归属与同步工具不新增 ToolOperation、配置行锁与既有 requires_drain 分离、Lua 显式 KEYS/routing 往返预算、精简 evidence 字段/索引/写成本、Draft 完整绝对操作期限、Snapshot 物理删除/含软删引用保护、管理结算先授权审计、缺失 PG 证据预占恢复、性能门禁修订。
**负责人**：Runtime/Worker/数据库/Console/安全验收人员。
**前提**：真实 PG 15.5（或 CI/本地 15.x）+ Redis 6.2.20；可控模型/工具/草稿脚本；可注入事件/审计/产物/证据/完成顺序/恢复栅栏/配置竞态/管理审计失败并观察 SQL/Redis 往返/指标；本地/staging 可做 `EXPLAIN (ANALYZE, BUFFERS)`。

1. **READ COMMITTED 恢复栅栏/两 PG 读取集合/续租语义/attempt 期限**：注入 RESERVE 成功到 PG evidence 提交之间阻塞并触发 Redis 重建，在真实 PG 验证 **READ COMMITTED** 配置行 `FOR UPDATE` 锁等待后**另起新 SQL 语句**可见此前提交证据（不得 REPEATABLE READ 提前快照/同语句 CTE），交付/不超发；两 PG 读取集合（open + SETTLED retention_until>now UNION ALL）复用两 partial index/逻辑分窗口重放；已续租后初始 lease 过期恢复 UNKNOWN 不释放容量、迟到完成证据持久结算；replay 期 SETTLED 紧凑墓碑；attempt 原 deadline 不可延长；dispatch 重置；无 TTL 清空/无人工 reset（E-05..E-08）；E-05 另覆盖 Redis 健康但 RESERVE 成功、PG 事务回滚/崩溃（SWEEP 触发既有恢复流程、栅栏后仍无证据排除预占/释放容量、后续可准入）与 PG 延迟提交（栅栏等待事务结束、已提交有效占用保留）两分支。
2. **完成顺序、PG 终态前置校验与 UNKNOWN 对账**：PG 终态提交前用条件 UPDATE/RETURNING 校验 tenant/attempt/owner/actor/epoch/state/证据合法（SUCCEEDED/FAILED 需完成证据；NOT_SENT 仅 ACTIVE+可信未派发且不得覆盖 PG/Redis UNKNOWN；相同结果幂等、不同结果/矛盾拒绝且 PG 不变；UNKNOWN→SETTLED 单调）；PG evidence+审计先 COMMIT 再 Redis SETTLE 按已提交 outcome/usage；PG 失败保守保留；Redis SETTLE 失败/caller 崩溃由 SWEEP 合并过期 ACTIVE+unknown:index 轮转 UNKNOWN 批量对账释放（覆盖初始 ACTIVE/UNKNOWN/重建后 UNKNOWN；无过期 ACTIVE 且无待核对 UNKNOWN 时不查 PG/未完成不重复 UPDATE/不按年龄释放/evidence 清理不早于必要核对）；PG ack 丢失同 attempt 复用原终态（E-07/E-10）。
3. **AuditBatcher 事务归属/事件边界/同步工具**：工具回合多 ToolCallAudit 通过调用方 session 批插工具结果事务；有完成事务的 model 审计用该事务且完成证据优先同事务；独立/Probe 无事件事务审计由 AuditBatcher 跨 Run 已就绪同表合批；EgressAudit 按请求前后独立批；主事务持锁时不调用 AuditBatcher；entry 入队前稳定 ID/不确定重试复用、低并发直接 flush、有界背压、caller 等待提交、坏行回退单条隔离、关闭 drain、无 Redis 队列/双写/补偿链、移除未接线 EgressAuditSpool；同步工具不新增 ToolOperation（E-10）。
4. **配置行锁/排空范围/routing 预算**：并发 reserve 与 Console 变更 `FOR SHARE`/`FOR UPDATE` 串行无旧配置预占；扩容/同目标密钥轮换/紧急停用按既有语义实时生效不被在途阻塞；降额/收紧 RPM/TPM/换额度归属/provider/endpoint 按既有 requires_drain 排空；Task 软删/终态 reserve 拒绝、存量 renew/settle 按冻结 actor 收口；reservation routing 最小身份满足 API renew/settle ≤2 Redis RTT、内部 1 次主要 Lua、sweep/恢复批量非逐 attempt；Lua 仍校验真实 lease/actor（E-09/E-11）。
5. **精简 evidence/Draft/Snapshot/管理审计**：evidence 仅最小字段（无 dispatch 历史/实时计数/续租），renew 零 PG IO，PK=call_attempt_id、open/settled_retention 两 partial 索引、无 lease_until/重复 reservation/无效全状态 partial，测 INSERT/UPDATE/清理 WAL/索引/HOT；Draft 专用占用字段覆盖获取归档/解包/workspace/命令/差异/回写/释放绝对操作期限，启动前查剩余/超时停止/无高频 PG 续租、无跨 Shell 事务/连接/Redis lease；Snapshot 引用创建 `FOR KEY SHARE`/清理 `FOR UPDATE`+三类引用含软删保守计入 `NOT EXISTS` 后物理删除；API-30 统一顺序 **授权审计 COMMIT→PG evidence 终态 COMMIT→Redis SETTLE→结果审计**，确定性 PK 绑定 tenant/actor/attempt/操作/证据摘要/override，同 action_id 内容不一致拒绝；授权失败不释放、结果审计可幂等补写（E-12）。
6. **性能门禁/质量证据**：提交同环境重复 A/B 原始数据/分项（单位成功请求 PG 总 IO 下降、吞吐/成功率/关键延迟无重复退化、证据写入/清理 WAL/索引/HOT、Redis 完整脚本 P50/P95/P99/最热 master/往返预算、低/高并发预算分别解释、Redis 故障与正常性能分开、近零/噪声项解释、无少审计/事件/功能/并发掩盖）；核对测试与代码质量（函数 ≤50 行、显式错误、无静默异常、租户作用域 count、无未参数化 SQL/硬编码凭据/tight-loop 网络调用）。

**预期**：v0.7 所有补齐项与纠偏均有可复现真实 PG/Redis 故障注入/查询计划/指标/审计证据且不改变正常路径用户可见结果；READ COMMITTED 恢复栅栏/两 PG 读取集合/初始租约/缺失证据预占恢复/完成顺序/审计归属/排空范围/routing 预算/证据成本闭合；性能硬门禁与代码质量通过后才可完成。

## B-07 后台任务结果通知与父 Run 终态通知的数据库加锁顺序

**目标**：验证后台任务结果通知注册与父 Run 终态收尾/通知使用一致的数据库加锁顺序，避免循环等待导致父 Run 终态写入超时并被回收为 `RUN_ABANDONED`；验证修复不增加 SQL 往返、不放宽终态恢复预算。来源：2026-12-18 浏览器 UAT BUG-2 修复。
**负责人**：Runtime/数据库/企微验收人员。
**前提**：真实 PostgreSQL；父 Run 处于 RUNNING 且已注册一个已完成后台任务结果（`WebchatTaskResultRegistration`）；可控制父 Run 终态通知与任务结果通知并发执行；消费端具备企微/WebChat 逻辑等价通道或浏览器环境。

1. 准备父 Run 与后台任务结果注册。用事务 A 按父 Run 收尾顺序先持有 `Conversation`、再持有 `RunRecord` 行锁（`FOR UPDATE`），随后发起任务结果注册请求，确认真实 PG 中注册在等待父 Run 锁而不是先分配 `channel_notification_feed` 序号。
2. 在父 Run 持有锁期间执行终态通知写入（设置明确 `lock_timeout` 确认没有死锁/循环等待），释放锁后完成任务结果注册；断言父 Run 终态写入成功、任务结果通知的 feed 序号在父 Run 终态通知之后且唯一。
3. 并发跑通完整后台任务路径（可用基线 P-02/BL-DEL-05/11/41 的逻辑等价渠道）：确认父 Run 为 `COMPLETED`（非 `RUN_ABANDONED`），汇总正文与成功文件各送达一次，任务结果通知与终态通知无重复/丢失，页面/渠道不出现「执行未完成/失去连接」。
4. 检查 SQL/预算：确认任务结果注册与父 Run 终态收尾只使用既有锁顺序（Conversation → Run）与既有查询，不新增数据库往返、不放宽 `run_terminal_once_with_fast_retry` 超时预算；复核回归测试 `tests/agent_runtime/test_capacity_webchat_activity_read.py::test_task_result_waits_for_parent_before_allocating_feed_seq`。

**预期**：任务结果注册与父 Run 终态通知按统一锁顺序串行，无循环等待；父 Run 终态在既有预算内提交为真实终态，后台任务汇总与文件只交付一次；不新增 SQL 往返或预算放宽。

## 本次企微真机验证记录（2026-12-18，dev 0070）

- 环境：本机 dev 五服务栈、真实 PostgreSQL 15.18（`alembic_version=0070`）、Redis 6.2.20、fake business platform `:18080`；真实 macOS「企业微信」客户端，会话 `fluxion测试 BOT`（投递目标 `WECOM:df51...`），AppleScript/System Events 操作，未使用企微 API 或密码。
- 完整记录：[runtime-pg-io-reduction.wecom-uat-report.md](runtime-pg-io-reduction.wecom-uat-report.md)｜证据：[evidence/wecom-uat/](evidence/wecom-uat/)

| 场景 | 关联基线/Prompt | 实际结果 | 证据摘要 |
|---|---|---|---|
| S-10 渠道回归（企微侧）；BUG-1 复验 | P-09 / BL-DEL-42 | **通过** | Run `f5e49543-...` 同一 Run `resumed=true`，`HUMAN_INPUT_RESOLVED` 后 `COMPLETED`；提问与最终 4 条资产结果各一次；71 条 canonical 事件 seq 连续；`HUMAN_QUESTION`/`TERMINAL` 均 `DELIVERED`/attempt=1 |
| S-10 渠道回归（企微侧）；BUG-2 主路径复验 | P-02 / BL-DEL-05、BL-DEL-11 | **通过（主路径）** | 父 Run `6cc8248e-...` `COMPLETED`（非 `RUN_ABANDONED`）；Task `d4f8c57a-...` 3 项成功 2/失败 1；企微收到一次汇总与 4 个成功文件，无华南文件、无“失去连接”文案；`TASK_RESULT` `DEGRADED`/attempt=1，`task.message_outbox` 1 行 `APPLIED`，无重复 |
| B-05 / 公共基线补充（企微失败通知） | P-08 / BL-DEL-40 | **通过（中文）** | Run `83612b59-...` `COMPLETED`；失败通知含 `FAILED`/`exit_code=1`/`UAT_ALWAYS_FAIL`/`retryable=true`，`TERMINAL` `DELIVERED`/attempt=1 |
| 新建会话 | `/new` | **通过** | 客户端回复「已创建新会话」，后续 P-09/P-02/P-08 使用各自新会话 |
| S-10 渠道回归（企微侧）/ 公共基线补充 | P-01 / BL-DEL-01、10 | **通过** | Run `e2ca181a-...` `COMPLETED`；日报正文 + xlsx（6,700 B）各一次，`ARTIFACT`/`TERMINAL` `DELIVERED`/attempt=1；观察超 2 分钟无补发 |
| S-10 渠道回归（企微侧）/ 公共基线补充 | P-05 / BL-DEL-30 | **通过** | Run `22661f6c-...` `COMPLETED`；zip `run-83612b59-...-partial.zip`（21,588 B）一次送达 |
| S-10 渠道回归（企微侧）/ 公共基线补充 | P-06、P-07 / BL-DEL-32 | **通过** | P-06 纯文本无附件；P-07 返回可见目标名称「你的企业微信｜WECOM」，无内部 ID |
| S-10 渠道回归（企微侧）/ 公共基线补充 | P-10 / BL-DEL-22 | **通过** | Run `db15bfd8-...` `COMPLETED`；进度气泡原位收尾 `STREAM-P-10 完成`，`TERMINAL` `DELIVERED`/attempt=1 |
| S-10 / B-05 / 公共基线补充 | 一次性定时任务草稿确认/拒绝/到点 PUSH（BL-DEL-12/43） | **通过（主路径）** | Draft `32c44106-...` `CONFIRMED` → Schedule `b572b4af-...` 10:14 触发 `ENDED/COMPLETED` → 绑定目标 `fluxion测试 02 BOT` 收到 CSV（679 B）一次；`TASK_RESULT` `DELIVERED`/attempt=1，outbox `APPLIED`；拒绝分支未创建 Schedule（草稿行 `PENDING` 待过期清理） |
| S-10 渠道回归（企微侧）/ 公共基线补充 | 自由文本取消确认（BL-DEL-06） | **通过** | Run `b6a603ad-...` 同一 Run `HUMAN_INPUT_RESOLVED` → `COMPLETED`；未创建任务/文件，`HUMAN_QUESTION`/`TERMINAL` 各 `DELIVERED`/attempt=1 |
| S-01 / S-07 取消态 / 公共基线补充 | P-13 / BL-DEL-24（BUG-3 WebChat 复验） | **通过** | 浏览器会话 `923774ef-...`，Run `672d4ffb-...` `CANCELLED`；取消后 2 秒页面只留用户消息并显示「已停止」，无残缺流式正文/无「处理中/已断开」；刷新后历史一致；事件 seq 1..16 连续；证据 `evidence/wecom-uat/p13-bldel24-*` |
| S-10 渠道回归（企微侧）/ 公共基线补充 | P-11 / BL-DEL-23（Connector 单进程重启） | **通过（结果一次；有观察）** | Run `13550f85-...` `COMPLETED`；只收到一条 `STREAM-P-11 完成`，`TERMINAL` `DEGRADED`/attempt=1；旧“执行中”气泡残留，待确认是否需清理；证据 `evidence/wecom-uat/p11-*`、`db-evidence-round3.txt` |
| S-10 渠道回归（企微侧）/ 公共基线补充 | P-12 / BL-DEL-41（40 子任务批次取消） | **通过** | 父任务 `25b0447b-...` `CANCELLED`（19 完成/21 取消）；取消 Run `c083ac0d-...` `COMPLETED` 并回执取消；`TASK_RESULT` 文本「后台任务已取消：后台任务」一次、attachments=[]；outbox 1 行 `APPLIED`；无文件卡；证据 `evidence/wecom-uat/p12-*` |
| S-10 渠道回归（企微侧）/ 公共基线补充 | P-09 人工提问 `/stop` 取消分支 | **通过** | Run `e868b104-...` `CANCELLED`，interrupt `CANCELLED`；`HUMAN_QUESTION`/`TERMINAL` 各 `DELIVERED`/attempt=1；企微显示「当前任务已停止」；证据 `evidence/wecom-uat/p09-stop-*` |
| S-10 / 公共基线补充 | BUG-6 复验：P-09 提问无旁白、独立草稿预览单卡 | **通过** | P-09 Run `51955023-...` 提问仅正文、回答 1001 后 `COMPLETED`；预览 Run `24d08c58-...` `MODEL_CALL_STARTED=2`、仅 1 条 `ASSISTANT_MESSAGE`（`final_text=""`）、仅 1 条预卡片消息；证据 `bug6-p09-question.png`、`bug6-draft-preview.png` |
| S-10 / 公共基线补充 | BUG-4 复验：草稿确认/拒绝宿主直执 | **通过** | 拒绝 Run `8085715d-...`、确认 Run `bcc0009f-...` 均 0.18s、无 `MODEL_CALL_STARTED`；Draft `75037e9a-...` `REJECTED`、Draft `8e9fb53c-...` `CONFIRMED` 并创建 Schedule `f089a51b-...`；回执各 `DELIVERED`/attempt=1；确认后取消任务成功 `CANCELLED/USER_CANCELLED`；证据 `bug4-*` |
| S-10 / 公共基线补充 | BL-DEL-13 定时任务 NONE 到点静默 | **通过** | Schedule `f0dadb88-...` 11:17 触发 `ENDED/COMPLETED`，Task `05096ccc-...` `COMPLETED` 产出 679B CSV 仅任务中心；触发后 `message_delivery`/`task.message_outbox`/`task.task_delivery`/`channel_notification` 均 0；证据 `p03-none-after.png`、`db-evidence-round4.txt` |
| S-10 / 公共基线补充 | BL-DEL-40 英文失败通知 | **通过** | locale rev40 `en-US`（测后 rev41 `zh-CN`）；Run `6cb75717-...` `COMPLETED`；`TERMINAL` `DELIVERED`/attempt=1，企微全英文含 `FAILED (exit code 1)`/`UAT_ALWAYS_FAIL`/`retryable=true`；证据 `p08-bldel40-en-0070.png`、`db-evidence-round5.txt` |
| S-10 / 公共基线补充 | BL-DEL-42 P-09 提问过期分支 | **修复后通过** | 修复前失败记录见报告 §9；修复后真实企微会话 `55df4865-...` Run `681311bf-...`：问题只出现一次，过期后 Run `FAILED/RUN_DEADLINE_EXCEEDED`、Interrupt `CANCELLED/EXPIRED`；终态 `TERMINAL` `DEGRADED`/attempt=1、`REPLY_REF_EXPIRED`，企微收到独立终止气泡一次；回归测试 `test_expired_run_after_question_delivers_terminal_once` passed；证据 `p09-expiry-fixed-0070.png`、`db-evidence-p09-expiry-fixed-0070.txt` |
| S-10 / 公共基线补充 | BL-DEL-13 `no_change` 无文件 PUSH | **通过** | Schedule `b6bea551-...` 11:42 到点 `ENDED/COMPLETED`，Task `93c38a19-...` `COMPLETED` `result_status=no_change/text=""`；`task.message_outbox=0`、`runtime.message_delivery=0`、触发后 `channel_notification=0`；企微无消息 |
| S-10 / 公共基线补充 | BL-DEL-13 `no_change` 有文件 PUSH | **通过** | Schedule `4ec66274-...` 11:52 到点 `ENDED/COMPLETED`，Task `979b08dc-...` `COMPLETED` `result_status=no_change/text=""`；`OUTPUT` 文件 `no-change-20261218.txt`（22B）；outbox `APPLIED` 仅附件无文字，`TASK_RESULT` `DELIVERED`/attempt=1；企微只显示文件卡无完成提示；证据 `no-change-file-0070.png`、`db-evidence-round5.txt` |
| S-10 / 公共基线补充 | P-04 / BL-DEL-21 WebChat 文件下载与旧卡片 | **通过** | 会话 `1638df32-...`：Run `b8c19df6-...` 产 1200 行 CSV（1201 行含表头，175,975 B，sha256 `41a5747c...` 与 artifact 一致）；关键字版 Run `604ce063-...` 产 111 行 CSV（16,420 B，sha256 `fa1fdb50...`）；新版后旧卡片再下载仍为旧版 175,975 B/1201 行/旧 checksum，新卡片 16,420 B；刷新后仍 2 张卡/2 下载按钮；证据 `p04-webchat-csv-0070.png`、`db-evidence-round5.txt` |
| S-10 / 公共基线补充 | BL-DEL-20 企微真机桌面手工多附件 | **通过（2 附件）** | 真实 macOS 企业微信客户端「文件」暂存 `beta.csv`(19B)+`alpha.txt`(17B) 与固定 Prompt 一次性发送：单一 Run `34672302-...` `COMPLETED`；`im_inbound_audit` 仅 1 条 `RECEIVED`/attachment_count=2/accepted=2/total_bytes=36；`USER_MESSAGE` 附件顺序 `beta.csv`,`alpha.txt` 与气泡一致；仅 1 条助手回复（`TERMINAL DELIVERED`/attempt=1）逐一说明 CSV/纯文本，未读历史文件；截图 `bldel20-multi-attachments-0070.png`、`db-evidence-bldel20-desktop-0070.txt`。3 文件首轮 14:03:00 的完整三附件批次为用户手动补发（非客户端重试/非产品重复），2 文件单次发送稳定通过 |
| S-10 / 公共基线补充 | BL-DEL-02 重放同一 P-01 投递并重启 Runtime/Worker | **通过** | 按原 xlsx 交付键/指纹重放返回 `duplicate=true`；重启 Runtime/Worker 后再重放仍 `duplicate=true`；DB 该 Run 始终 2 条投递（ARTIFACT/TERMINAL 各 `DELIVERED`/attempt=1，delivered_at 未变），Run `COMPLETED`；证据 `db-evidence-bldel02-replay-0070.txt` |
| S-10 / 公共基线补充 | BL-DEL-03 发送前失败恢复后补齐 | **通过** | 代理不可达期间 P-01 Run `6afbe50a-...` `COMPLETED`，投递 `PENDING`/attempt=2/`NOT_SENT/ConnectError`；恢复后自动重试至 attempt=5 `DELIVERED`，只生成 1 个 xlsx，企微只收到一套日报+文件卡；证据 `db-evidence-bldel03-0070.txt`、`bldel03-recovered-0070.png` |
| S-10 / 公共基线补充 | BL-DEL-04 回执异常保持 UNKNOWN 不重发 | **通过（真实注入）** | `delivery_rewriter` 强制 `delivered=false`，P-01 Run `33879a2c-...` `COMPLETED`；ARTIFACT/TERMINAL 均 `UNKNOWN`/attempt=1、无 `delivered_at`；超 60 秒仍 attempt=1、仅 1 个 xlsx 产物、企微仅 1 个文件卡；正文说明状态待核实；证据 `db-evidence-bldel04-unknown-0070.txt`、`bldel04-unknown-0070.png` |
| S-10 / 公共基线补充 | BL-DEL-44 Console 任务详情/导出样本 | **修复后通过** | 成功+文件 `38fc287f-...`、部分失败 `d4f8c57a-...`、取消 `25b0447b-...`、失败子任务 `6561d4db-...`、静默无文件 `93c38a19-...`、无变化有文件 `979b08dc-...` 的详情/导出文件名与交付事实一致，导出无内部 `WECOM:` 键；中英文标签切换通过；修复后取消 BATCH `25b0447b-...` 详情 API `counts={total:40,succeeded:19,failed:0,cancelled:21}`、`partial_failure=false`，部分失败 `d4f8c57a-...` 仍 `{3,2,1}`；回归 `test_cancelled_batch_detail_counts_actual_children` passed；证据 `fix-bldel44-counts-0070.json`、`fix-regression-unit-0070.txt` |
| S-10 / 公共基线补充 | BL-DEL-45 概览失败数对账 | **通过** | API `/api/v1/overview?days=1/7/30` 与 DB 独立 SQL 对账：`failed_runs` 5/12/86、`failed_tasks` 0/5/14、`failed_deliveries` 0/0/35 全一致；UNKNOWN/DEGRADED/静默不计，失败目标按任务+消息键+目标去重；证据 `bldel45-overview-0070.txt` |
| S-10/公共基线补充（自动化） | BL-DEL-51 慢附件下载中重启 Connector | **修复后通过** | 修复前两次失败 38.48s/39.85s（见报告 §10）；修复后 `test_connector_attachment_integrity.py` 整文件 **4 passed in 16.61s**，目标用例单独复跑 **1 passed in 14.82s**，保留 15s 验收限制；证据 `bldel51-acceptance-0070-fixed.txt`、`bldel51-acceptance-0070-fixed-target.txt` |

| S-10 / 公共基线补充 | BL-DEL-05 部分文件成功/未知取消组合 | **通过** | 真机 P-02 主路径（round2）+ 自动化 `task_message_outbox/scheduled_v2_delivery/batch` **37 passed**；20:38 真机注入 Run `5cf0811d-...` / Task `a82421c6-...`（2 成功/1 失败）：回程代理把华北附件分项 ordinal 3/4 改写为 `UNKNOWN`，`runtime.message_delivery` 仅 1 行 `TASK_RESULT` `UNKNOWN`/attempt=1 保留 TEXT+华东 `DELIVERED`/华北 `UNKNOWN`，outbox 1 行文本含成功 2/失败 1/失败项 2-华南，企微仅收汇总+4 文件各一次，65 秒无整条重发；证据 `db-evidence-bldel05-unknown-0070.txt`、`bldel05-unknown-0070.png` |
| S-10 / 公共基线补充 | BL-DEL-30 可降级链接 / 只能直传失败（超限注入） | **通过（渠道硬上限注入）** | 52.5MB 合成真实产物走 Gateway→Connector→真企微：非 `file_only` 降级发送取件直链（`DEGRADED`），链接实际 GET 200/52,500,000B/checksum 一致；并发重复投递同 delivery_key 一次 `duplicate=true`、仅一条链接；`file_only=true` 返回 `FAILED/ATTACHMENT_TOO_LARGE`、无链接、企微只收到「单个附件过大，请重新分包。」、原 artifact 行/文件保留且 checksum 一致；自动化 adapter 降级/重放/失败覆盖通过；证据 `bldel30-degrade-dup-0070.txt`、`bldel30-fileonly-0070.txt`、`bldel30-*.png`（token 已遮盖、合成行/文件已清理） |
| S-10 / 公共基线补充 | BL-DEL-31 同名文件两版本与旧版失效（WebChat） | **通过** | 真实 Chrome 同会话两 Run `fd1f6377`/`a530cd5c` 产出同名 `安全事件及威胁实体封堵列表-20261118.xlsx`（6,698/6,817 B，checksum 不同）→ 两张卡片分别下载 200 且 SHA-256 对版本；刷新仍在；旧 artifact 软删后旧卡「附件已失效」无下载按钮、新卡下载仍匹配新 checksum；证据 `db-evidence-bldel31-0070.txt`、`bldel31-*.png` |
| S-10 / 公共基线补充 | BL-DEL-32 多绑定 P-07 目标列表 | **通过（多绑定真机；未知通道自动化）** | 企微真机 Run `d0b510a3` `COMPLETED`，回复 2 个目标「你的企业微信 1/2」无哈希/外部用户 ID；两真实 bot 同外部用户去重为 1 + 1 临时假绑定，测后清理；`OUTBOUND_CHANNELS=WECOM` 过滤其他通道，未知通道兜底 16 passed；证据 `db-evidence-bldel32-0070.txt`、`bldel32-multi-binding-0070.png` |
| S-10 / 公共基线补充 | BL-DEL-50 双用户越权与撤权 | **通过（同租户双用户/撤权；跨租户自动化）** | A 产物 200/6698B/checksum 匹配；临时同租户 B 下载 A 产物/会话均 404 `COMMON_NOT_FOUND` 无文件名/大小；撤 A Agent 授权后 A 403 `FORBIDDEN`，恢复后 200 校验一致；B 数据已清理；跨租户由自动化覆盖；证据 `db-evidence-bldel50-0070.txt` |
| S-10 / 公共基线补充 | BL-DEL-06 投递重试耗尽可见 | **通过** | 临时故障代理 503 + Runtime 测试覆盖 `MAX_ATTEMPTS=3/retry=1s`；一次性 SKILL PUSH 任务 `f863d1b6-...` `COMPLETED` 保留业务结果 CSV 679B，`TASK_RESULT` 3 次后 `FAILED`/`DELIVERY_ATTEMPTS_EXHAUSTED`、无 `delivered_at`，Console 详情/导出 `delivery_summary.status=FAILED`，企微无消息；证据 `db-evidence-bldel06-0070.txt`、`bldel06-exhausted-0070.png` |
| S-10 / 公共基线补充 | BL-DEL-12 后来新增绑定不收到推送副本 | **通过** | Schedule `e4bc7994-...` 15:16 触发 → Task `7ee43498-...` `COMPLETED`；确认后 15:11 新增假 WECOM 绑定 + 既有另一 bot 绑定，唯一 outbox/投递目标仍为原始 `WECOM:da4b...`（`delivery_non_original=0`/`outbox_non_original=0`），企微当前会话仅收到汇总+CSV 一次；证据 `db-evidence-bldel12-0070.txt`、`bldel12-result-0070.png` |
| S-10 / 公共基线补充 | BL-DEL-43 固定 P-03 每日 9:00 提示词 | **通过（修复后；首次触发提前指针实跑，自然 09:00 墙钟未等待）** | 修复后真实企微 Run `55d9b4bb` 首个 `draft_schedule` 使用 `payload.argv=["--company-id","1001","--date","{{previous_day}}"]`/无 input，预览一次，文本确认只创建 1 个任务 `2597c584`，取消正常（证据 `db-evidence-bldel43-fixed-0070.txt`、`bldel43-fixed-*.png`）；WebChat 拒绝 Draft `REJECTED` 无任务/投递，再次确认 Schedule `78cdafab`，将 `next_fire_at` 提前后真实调度器首次触发 Execution `96a87510` 完成并交付日报+xlsx 各一次（`bldel43-webchat-first-trigger-wecom-0070.png`）；184 passed + Ruff + DB IO/延迟 A/B 见报告 §20；此前失败 `fd7d0fcf` 保留为修复前记录 |

未覆盖：S-01 194/193 全量长循环、S-02 50×50 定时任务、S-03 Redis 主从/切主/无副本节点生产拓扑、S-05/S-06/S-08、S-09 迁移清理、E-01..E-12、B-01..B-04、B-06、B-07 的真实人工/生产故障注入（本地自动化/组件大量通过，详见末尾自动化复跑记录）；公共基线其余 0070 场景（BL-DEL-52 升级副本存量任务；BL-DEL-43 修复后已复验（见报告 §20，自然 09:00 墙钟未等待）；BL-DEL-53 发送前停进程/企微已收到确认丢失/迟到确认/双副本抢同条已在真实企微补跑通过，见报告 §19）；`background-task-reliability` 生产维护窗口与部分人工注入场景仍待执行。P-09 提问过期终态通知、BL-DEL-44 取消批次计数、BL-DEL-51 验收复跑、BL-DEL-05 单区域 UNKNOWN、BL-DEL-30 超限降级/直传失败、BL-DEL-31 同名版本/旧版失效、BL-DEL-32 多绑定、BL-DEL-50 双用户/撤权已复验通过（报告 §11、§13–§17）。

**2026-12-19 端到端补跑（报告 §21）**：S-07 WebChat 运行中刷新页面重连通过（Run `496d9535` 事件 11 条 seq 26..36 连续、答案一次）；S-04 dev standalone Redis 中断观察（中断期间 WebChat CHAT 会话 fail-closed 需重新输入 token，无 Run 产生；若已创建 Run `08f57c57` 在 Redis 中断/恢复后继续完成、无丢失事件；恢复后新 Run `ecd2be9c` 正常完成；生产 4M2R/自动重建未测）；S-09 三个新同配置 Run 共享同一 snapshot 行（34 个 Run 共享），保留清理/迁移/读列自动化覆盖。剩余项（含生产 Redis 拓扑、维护窗口、全量性能 A/B）仍按上述未覆盖。

**2026-12-19 继续端到端补跑（报告 §23）**：S-03 本地 3M3R Redis Cluster 定向测试——`test_cluster_degradation.py` 2 passed；`test_e01_local_failover_and_reshard` 首次整批运行出现 `ClusterDownError` 并遗留 slot 迁移标记，清理恢复 Cluster 后单跑 **1 passed in 23.72s**（首轮失败记录保留，生产 4M2R 仍未测）；S-04/S-07 `test_redis_unavailable.py`+`test_multipod_recovery.py`+`test_run_lifecycle.py` **9 passed**；`test_stream_delivery.py::test_s03_sse_disconnect...` **1 passed in 33.10s**；S-05 `test_model_control_drain_concurrency.py`+`test_model_capacity_reserve_settle.py` **19 passed**；S-04 `test_model_control_service.py`+`test_model_control_missing_evidence.py` **10 passed**；S-08 `draft_shell_occupancy/workspace_lifecycle_transactions/workspace_shell_tool` **25 passed** + `test_s_03.py` real draft-shell **4 passed**（首跑因宿主 macOS 无 `python` symlink 返回 127，加入 PATH python→venv python 别名后通过）；S-09 `snapshot_sharing/snapshot_freeze/memory_redesign_snapshot` **24 passed**、`retention/read_path_query_rewrites` **15 passed**、`runtime_snapshot_sharing` migration+Console queries **5 passed**。S-01/S-02 194/193 与 50×50 仍需可控模型探针/专用负载脚本；生产 4M2R、维护窗口、全量性能 A/B 仍阻塞。

## 自动化/本地复跑记录（2026-12-18 13:06–13:26）

详见 [evidence/acceptance-0070/README.md](evidence/acceptance-0070/README.md) 与同目录下原始日志。本轮在本地 dev 栈（PG 15.18 / 0070、Redis 6.2.20 standalone + Cluster 6391–6396、Docker `fx-sandbox-test:local` 真实 bwrap）补跑了自动化/组件测试约 870+ passed：

- **性能门禁**：`scripts/verify_runtime_pg_io_perf_gate.py --manifest .../baseline/perf-gate-manifest.json` 通过（exit 0，基于既有 `651ff0c8` manifest/raw artifacts；未在当前未提交修复工作区上重跑全量压测 A/B）。
- **模型控制/恢复/容量**：model_control lua/cluster/service、capacity API/reserve-settle、renew loop、reserve-drain concurrency、recovery、sweep、missing evidence、admin settle、completion/call evidence、cleanup capacity 共 **108 passed**；Console drain concurrency/credential/quota/admin audit 与 task model renew/scheduled capacity 等 **102 passed**。
- **事件/审计/定时/副本后台循环**：audit batcher/execution/tool/egress audit、event group boundaries、run/task events、background read batching、notification publisher、settle interval、leader election、event tail、runtime/worker wakeup、heartbeat folding、scheduled agentic/human 等 **190 passed**。
- **Draft/Workspace/Snapshot/读路径**：draft shell occupancy、workspace lifecycle transactions、draft test occupancy、snapshot sharing/freeze/memory、read path rewrites、artifact output registration、memory expiry indexes **54 passed**；`test_capability_snapshot.py`、artifact 权限/跨租户、B-07 deterministic lock test **5 passed**。
- **迁移/升级单侧**：runtime_pg_io migration/schema parity、checkpoint hot migration、runtime pool schema、runtime snapshot sharing、delivery completion（含旧 schema 混合矩阵）、scheduled v2 migration **31 passed**。
- **Redis Cluster 验收**：首轮 12 passed + 2 setup error（`test_cluster_failover_drill::test_e01_local_failover_and_reshard`、`test_cluster_inbound::test_s02_cluster_inbound`，`prepare_model_control` 单机客户端遇 `MovedError(5082 -> 127.0.0.1:6394)`）；测试基座按 `REDIS_MODE` 选择 Cluster 客户端并用单键 Lua 初始化后复测 **2 passed in 118.37s**，单机 Redis 回归 `test_standalone_regression.py` + BL-DEL-51 目标 **2 passed in 18.97s**（日志 `cluster-fixed-0070.txt`、`standalone-redis-regression-after-cluster-fix-0070.txt`）。
- **Runtime 验收/多副本/Redis 不可用**：`test_redis_unavailable.py`、`test_background_result_delivery.py`、`test_run_lifecycle.py`、`test_multipod_recovery.py` 首轮 9 passed + 1 failed：`test_run_lifecycle.py::test_e02_cancel_requested_waiting_input_writes_events` 因种子直接插重复 `runtime_snapshot.content_hash` 冲突；测试种子改为复用 `RuntimeSnapshotStore.insert_shared()` 后完整模块复测 **7 passed in 12.87s**（日志 `run-lifecycle-fixed-0070.txt`）。
- **交付/渠道**：IM 附件三附件验收、Connector failover/lease **9 passed**；message_delivery receipts/baseline/summary、attachment/export delivery、dispatch、artifact delivery、wecom upload **157 passed**；task_schedule delivery **2 passed**、schedules **4 passed**；delivery integration/recovery/stream **21 passed**；config inventory/perf comparator **36 passed**。
- **BTR 沙箱/Worker/Console**：真实 Docker bwrap `test_e_02.py` + sandbox runner **25 passed**；execution outcomes、worker leases、task events、Console diagnosis/export、workspace assembly/shell、outcome parser **127 passed**。

**仍未完成/环境阻塞**：生产维护窗口 S-05/E-03/S-06/B-04 的真实生产 0067→0070 切换、cutover 盘点/apply 与回滚演练；真实生产 PG 15.5/Redis 4M2R 无 AOF/无副本 HA 边界与 RPO；全量性能 A/B 在当前未提交工作区上的重新生成；企微桌面手工输入多附件等人工场景；MSSWWeb 外部宿主按口径不验证。详见 `evidence/acceptance-0070/README.md`。
