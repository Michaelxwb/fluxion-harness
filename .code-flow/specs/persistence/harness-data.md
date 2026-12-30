---
{
  "description": "表设计、迁移与索引",
  "next_rule": 11
}
---

# harness-data

## Rules

- [RULE-data-001] 产品表统一 id/is_deleted/create_time/update_time，时间统一 timestamptz，JSON 配置使用 jsonb；普通软删除实体以未删除行建立部分唯一，稳定身份注册表及不可变历史、回执按身份完整唯一。业务归属在同 Owner Schema 内使用物理外键，跨 Owner Schema、操作者及需独立保留的审计来源使用逻辑 UUID；多态审计引用由写入方校验实体归属。同 Owner 的结果发件引用实际事件身份，不能依赖已经失效的任务与事件序号复合关系。关键查询字段、互斥 owner 和业务唯一性必须由共享契约对应的物理列、约束及索引承载。

- [RULE-001] 共享执行基础设施必须使用显式 owner 联合与互斥归属约束；调用方携带服务身份，由资源所有者复核租户、操作者和 Agent，不能把提交结果的 Task 标识复用为 operation owner。Runtime 持有其容量、异步操作、结果收件箱及产物的写入权，Worker 经所有者内部 API 使用 Task 能力；跨 Owner 引用为逻辑身份，禁止直接写入其它 Owner 表。本地长执行 Sync Skill 的等待操作在 `runtime.tool_operation` 上以显式物理列承载 `operation_kind/execution_owner/execution_epoch/execution_lease_until/result_event_id` 与过期扫描/唯一调用约束（不得将所有权隐藏于 JSON 或复用 task 身份），提交/恢复须校验 owner/epoch/lease fencing 与 Run 状态 CAS。

- [RULE-002] 稳定 key 不因软删除重置：`user_memory(tenant_id,user_id,memory_key)`、`memory_scope(tenant_id,user_id)` 使用完整唯一；历史/receipt/job 的 `is_deleted` 恒为 false；同族新注册表同样使用包含 tombstone 的完整唯一。

- [RULE-003] 产品表的 `id`/`is_deleted`/`create_time`/`update_time` 必须继承 `StandardColumnsMixin`；Console、Worker、Runtime 三份 `models/base.py` 与 `NAMING_CONVENTION` 保持同名同内容。

- [RULE-004] Schema 只允许 `control`/`runtime`/`task`，不得新建框架私有 schema，也不得放入无 ORM 模型的表。

- [RULE-data-002] **外部身份与入口授权分两表**：`external_identity` 为用户级，回答「这个外部标识对应哪个平台用户」，唯一键 `(tenant_id, platform_key, identity_hash)` WHERE `is_deleted=false`，并索引 `(tenant_id, platform_user_id)`；`entry_access_grant` 为入口授权，回答「这个身份能在哪个入口下使用」，唯一键 `(tenant_id, external_identity_id, bot_account_id)` WHERE `is_deleted=false`，并索引 `(tenant_id, bot_account_id, external_identity_id)` 以支撑入口停用时反查受影响身份。
  - **身份与授权分离**：解绑入口只软删 grant，身份保留，重绑后历史会话归属不变；编辑身份只重算 `identity_hash`，不改变历史归属。
  - **不改旧表**：既有 `channel_identity`（`channel:bot_id:external_user_id` 主动绑定模型）保持不变，新模型与之并存。
  - **按 hash 定位不扫用户表**：查询必须带 `tenant_id`，禁止全局扫描。
  - ✅ 一次查询 `(tenant, platform_key, identity_hash)` 直接命中身份，再按身份查 grant；❌ 把身份与入口塞进同一张表、用 `channel:bot_id:user` 拼接当身份键。

- [RULE-005] 系统设置回滚将目标版本的系统设置与当前版本的出站配置合成，按现有并发保护追加新版本并写入审计。成功回滚保留当前出站总开关及规则。

- [RULE-007] 摘要 coverage 只覆盖被摘要 older 的实际 seq 边界；摘要事件保存 protected_event_ids，重建时按 id 回载 pinned；连续摘要合并旧事实且水位单调；不得用会话最大 seq。

- [RULE-008] 模型调用压缩证据使用 runtime.model_call_evidence（StandardColumnsMixin，主键直接用 call_attempt_id；只建 open(tenant_id,id) WHERE state IN ('ACTIVE','UNKNOWN') 与 settled_retention(tenant_id,retention_until,id) WHERE state='SETTLED' 两个 partial index；不建 lease_until 轮询索引、重复 attempt/reservation 唯一索引或覆盖全部状态的无过滤 partial index）；不新建 Run/Task 窄租约表，续租靠不含 lease_until 的 running partial 索引与 fillfactor；Draft 测试占用使用 control.skill_draft 专用字段与同行短事务；旧 model_capacity/model_dispatch_state/model_call_lease 随直接升级删除；所有索引遵循 partial/表达式策略并以 EXPLAIN 验证。

- [RULE-009] 运行时工具审计表扩展审核字段：可空 adjudication_decision（allow/block/review/unavailable）、adjudicator_ref（<后端类型>:<标识>@<版本>，不含密钥）、final_command_hash（最终执行命令文本 hash）、risk_level（high/normal，可空=未审核）；control.mcp_server 增 capabilities 能力声明 JSONB（默认空数组，不含密钥）；新增列均兼容存量行、可回滚。

- [RULE-010] control.skill 增 risk_level（high/normal，缺省 normal，存量刷新 normal，写入仅接受这两个值）；runtime.run_record 增 effective_risk（high/normal，可空=尚未调用 skill，运行期只升不降）；审核相关迁移（含 mss-command-inspector-integration 的审核迁移与本需求迁移）必须始终位于 Alembic 迁移链最后一个节点（单 head），合并主线带入新迁移时须重排。

## Conventions

- **稳定 key 不因软删除而重置**：`user_memory` 的 `(tenant_id,user_id,memory_key)` 与 `memory_scope` 的 `(tenant_id,user_id)` 使用完整唯一。历史对稳定 `origin_id` 建同 Owner FK，执行对象/actor/command 是逻辑审计引用；history/receipt/job 的 `is_deleted` CHECK 恒 false。同族的新注册表同样使用完整唯一（含 tombstone）：`runtime.run_admission_policy`（0023，另有 `is_deleted=false` CHECK）、`runtime.channel_notification_feed`（0026）；旧 `runtime.model_capacity`（0022）随模型控制迁 Redis 删除。`runtime.model_call_evidence` 以 `call_attempt_id` 为主键，只建 open(tenant_id,id)/settled_retention(tenant_id,retention_until,id) 两 partial 索引，不建重复 reservation/attempt 唯一索引。
  - ✅ 删除后保留原 id，下一次合法修改续增 version，并在同事务写完整历史；❌ 用 partial key 唯一建立第二个 incarnation，再从 version=1 开始。
  - ✅ 证据只按 attempt PK 与状态/保留期 partial 索引恢复/清理；❌ 恢复旧 `runtime.model_capacity`/`model_dispatch_state`/`model_call_lease` 热表或给 evidence 加冗余 reservation 唯一索引。
  - ✅ 删除后保留原 id，下一次合法修改续增 version，并在同事务写完整历史；❌ 用 partial key 唯一建立第二个 incarnation，再从 version=1 开始。
- **跨 Owner Schema 的只读聚合**：允许直接读取其它 Owner 的表（如 `task.*`、`runtime.*`）做**只读聚合投影**，条件是：① 只读、不写任何表；② 每条查询都带 `tenant_id` 与 `is_deleted = false`（或该表的软删等价条件）；③ 名称类字段在同一 SQL 内 JOIN 批量补齐，不做逐行关联（N+1）。既有两例：`audit_query_repository`（11-audit-observability）与 `overview_query_repository`（12-overview-dashboard）。**不建宽表、不建物化视图**，跨 Schema 一律逻辑引用（UUID）、不建物理 FK。
  - **读别人的表要复刻对方的可见性谓词**：除 `tenant_id` 与软删外，被读表若有归属列（如 `owner_user_id`）必须一并带上，不得只按主键取；读不到或读取失败降级为"该事实不可知"，由投影层把它渲染成**不可操作**（如卡片不可确认），不得失败整页，也不得回落成某个默认值（把未知状态当 `PENDING` 就是伪造事实）。
  - ✅ `SELECT id, status FROM task.task_schedule_draft WHERE id IN (...) AND tenant_id = ? AND owner_user_id = ? AND is_deleted = false`，一页一次批量；缺失/失败 → 字段为空、客户端按不可操作渲染
  - ❌ 只按 `id` 读（跨用户泄露他人 Draft 状态）、逐条查（N+1）、读失败当默认 `PENDING`（历史卡片会把已确认的再次放开）
- **四列口径的唯一载体是 `StandardColumnsMixin`**：`id`/`is_deleted`/`create_time`/`update_time` 四个声明集中在各 app 的 `infrastructure/models/base.py`，产品 ORM 统一继承该 mixin。三个 app 各持一份**同名同内容的副本**：`apps/console-platform/backend/src/muad_console_platform/infrastructure/models/base.py`、`apps/agent-worker/src/muad_agent_worker/infrastructure/models/base.py`、`apps/agent-runtime/src/muad_agent_runtime/infrastructure/models/base.py`（三份 `NAMING_CONVENTION` 也一致）。
  - ✅ `class X(StandardColumnsMixin, Base):` —— 四列自动齐全且口径一致。
  - ❌ 直接 `class X(Base):` 自己写四列 ⇒ 极易漏 `is_deleted`（软删条件失效）或写成裸 `datetime` 而非 `DateTime(timezone=True)`。
  - 注：三份副本无单一来源，改四列口径时必须同时改三处。
- **partial 索引不限于「软删唯一」**：状态谓词索引同样是 partial，用于把「活跃/运行中」这一小集合隔离出来。既有状态谓词只建查询真正需要的列：`ix_model_call_evidence_open(tenant_id,id) WHERE state IN ('ACTIVE','UNKNOWN')`、`ix_model_call_evidence_settled_retention(tenant_id,retention_until,id) WHERE state='SETTLED'`、`ix_canonical_event_stream_retention(tenant_id,create_time,id)`、`ix_canonical_event_visible_retention(tenant_id,create_time,id)`、`ix_channel_upload_expiry`、`ix_tool_result_inbox_late_unmaterialized`；Run/Task 续租使用不含 `lease_until` 的 `ix_run_record_running(id) WHERE status='RUNNING'`/`ix_task_execution_running(id) WHERE status='RUNNING'` 配合 fillfactor（旧 `*_running_lease_until` 随直接升级删除）；Draft 测试占用使用 `control.skill_draft` 专用字段 + 同行短事务，不使用 Redis draft lease。v2 不再用 `delivery_mode` 列表达投递，投递是独立的 `task_delivery`。
  - ✅ 按「查询只关心某个状态子集」建 partial 索引，且索引列匹配查询谓词；❌ 给状态列建全量索引（写放大且选择性差）、给 evidence 建 lease_until 轮询索引/无效全状态 partial 索引，或继续查询 `runtime.model_call_lease` 做排空/预占。
  - ✅ 按「查询只关心某个状态子集」建 partial 索引；❌ 给状态列建全量索引（写放大且选择性差）。
- **list 与 count 必须共用同一条件列表**：把过滤条件抽成一个私有 helper，`list()` 与 `count()` 同时引用，避免 `total` 与 `items` 漂移（既有范式：`ConsoleAccountRepository._active_conditions(tenant_id)` 被 `list()` 与 `count()` 复用，`apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/console_account_repository.py`）。
  - ✅ 两处 `where(*self._active_conditions(tenant_id))`。
  - ❌ 在 `count()` 里重写一遍过滤条件 ⇒ 后续只改一处时前端看到「总数 10 / 实际 8 条」。
- **`update_time` 没有 `onupdate`，由应用层显式赋值**：`StandardColumnsMixin` 只设 `server_default=now()`，`update_time` **不会**随 UPDATE 自动刷新（三份 `base.py` 同）。写入方须自己 `row.update_time = datetime.now(UTC)`（既有：`application/auth_service.py` 在失败计数递增与改密两处显式赋值）。
  - ✅ 任何 UPDATE 路径都显式赋 `update_time`。
  - ❌ 只改业务列 ⇒ `update_time` 停在上一次写库时刻，审计/增量同步据此判断会漏行。
- **Schema 名单固定**：`control`/`runtime`/`task`；三者均为本产品的 Owner Schema，**不得**新建框架私有 schema 或放入无 ORM 模型的表。
- **`migrations/` 下的脚本不得读取环境变量**：连接串与配置一律来自 `migrations/alembic.ini`（`migrations/_config.py` 的 `load_dsn` 明确**不做 env 回落**，缺失或空值直接 `SystemExit`）。理由不是洁癖：env 回落会造成「以为在升 A 库、实际升了 B 库」——CI、验收建库与本地 dev 各有各的 `DATABASE_URL`，一旦脚本自己去读，升级目标就取决于调用者的环境而不是显式传入的 ini。
  - ✅ `load_dsn(resolve_ini(given, root), "sqlalchemy.url", purpose=...)`；`migrations/db_migrate.py` / `env.py` / `bootstrap_db.py` 都走它
  - ❌ `os.environ["DATABASE_URL"]` / `os.getenv(...)` 出现在 `migrations/**`（全仓现为 **0 命中**，改动后必须仍是 0）
  - 来源：用户 2026-10-01 明确要求（「migrations/中的脚本不要读取环境变量，直接改成读取 `migrations/alembic.ini` 中的配置」）；本条**无机检**，靠评审把关
- **租户内存在性判断（规则正文在根 `CLAUDE.md` Core Principles；本 spec 已移除机检）**：任何「是否存在」判断（如启动自检）必须把 `count` 限定在目标租户内，不得用全库计数——全库判定会让任一租户有账号就掩盖「默认租户无账号 ⇒ 无法登录」的静默故障。**此处原先的 `no-global-count-in-tenant-check` 已删除**：它的 `pattern: 'count_all\('` 指向 13-console-auth 已移除的旧实现（全仓 0 命中），只防该法复活；而「无租户过滤的 count」这类通用形态正则在多行 SQL 上判不准、误报率高，留着是假防线。故本条**靠评审把关，不要以为有机检兜底**。
  - ✅ `await self._accounts.count(self._require_tenant()) > 0`；❌ `count_all() > 0`，或 `select(func.count())` 未带 `tenant_id` 条件
- **摘要文本是权威历史（落库），transcript 是逐字存档（落共享产物）——二者不得互换**：`CONTEXT_SUMMARY` 事件把五字段摘要落 `runtime.canonical_event`，重建时取 `seq` 最大的一份作前缀、其后再按 seq 重放后续事件，因此换 Pod 得到的历史逐字节相同（`packages/agent-core/src/muad_agent_core/context/summary.py` 的 `summary_message` / `parse_summary`；`apps/agent-runtime/src/muad_agent_runtime/application/context_events.py` 的 `covered_up_to` 与重建路径）。被摘要覆盖掉的**逐字原文**另落共享产物（类型 `TRANSCRIPT`，DB 只留相对 `storage_key`），且**只写不读**——本需求不新增任何对外读取/下载/明文导出端点（`apps/agent-runtime/src/muad_agent_runtime/application/attachments/transcripts.py` 的模块说明与写入器）。**互换的后果**：产物过了保留期会被清理（文件与行一起删，`apps/console-platform/backend/src/muad_console_platform/application/artifact_cleanup_service.py` 的清理事务），若把摘要只存成文件，被压缩掉的那段历史就净丢了；若把 transcript 存进库，等于把逐字原文塞进事件表。
  - ✅ 摘要在 `canonical_event`、逐字原文在产物存储（`CONTEXT_SUMMARY.payload.transcript_artifact_id` 只作引用字段）
  - ❌ 摘要只写文件（保留期一过即失）／把 transcript 塞进 `canonical_event` 的 payload
- **操作者/审计引用即使同 Owner Schema 也用逻辑引用，不建物理 FK**：`actor_user_id` 一类字段记录「谁做的」，指向 `console_account.id`，但**不建物理 FK**——版本行/审计行不可变且永不清理，物理 FK 会把操作过的账号永久钉住（账号删不掉），而记录本身只需保留 UUID 形状。先例两处：`ConfigAuditLog.actor_user_id`、`PlatformSetting.actor_user_id`（`apps/console-platform/backend/src/muad_console_platform/infrastructure/models/control.py`）。
  - 与 `RULE-data-001`「同 Owner Schema 用物理 FK」的字面口径有张力：那条规则管的是**业务实体间**的归属关系（可级联、需一致性）；**操作者/审计引用**是显式例外，按「逻辑 UUID + 不建 FK」处理。
  - ✅ `actor_user_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid())`（无 `ForeignKey`）
  - ❌ 给审计/版本表的 `actor_user_id` 加 `ForeignKey("control.console_account.id")` ⇒ 账号一旦被清理，历史行要么被级联删、要么外键报错，审计链断裂。
- **平台设置版本表是 append-only**：`control.platform_setting` 每次保存**插入**一行新 `revision`（从 1 起），当前版本 = 该租户 `max(revision)`；租户无任何版本行时按 `revision=0` + schema 默认语义处理。`is_deleted` **恒为 `false`**（版本行不软删、不物理删）；**乐观并发不用行锁**——落败的 `INSERT (tenant_id, revision=expected+1)` 撞 partial unique `uq_platform_setting_tenant_revision`（`WHERE is_deleted = false`）即归一为版本冲突；**回滚也是插入新版本**（系统设置取目标版本，出站配置取当前版本，写 RESTORE 审计），历史行全部保留（`apps/console-platform/backend/src/muad_console_platform/infrastructure/models/control.py` 的 `PlatformSetting`；`application/platform_settings_service.py`）。
  - ✅ 保存/回滚都 `INSERT` 新 `revision`；读当前取 `max(revision)`；并发落败者靠 partial unique 报 `PLATFORM_SETTINGS_VERSION_CONFLICT`。系统设置回滚保留当前出站总开关和规则
  - ❌ `UPDATE ... SET revision = revision + 1` 或 `UPDATE settings_json`（改写历史、丢 before/after）；回滚时覆盖当前出站总开关或规则；把 `is_deleted` 置 `true`（使「当前 = `max(revision) WHERE is_deleted = false`」的谓词失去意义）

## Avoid

- 违反上述任一规则的实现必须修复；与此 Spec 冲突的文档以本 Spec 与 `docs/` V1.4 为准。

## Applied Deltas

- {"source":"2026-11-15/scheduled-task-v2/scheduled-task-v2.md#TASK-002#DELTA-001","op":"update","rule":"RULE-data-001","payload_sha256":"4a0883fb27b107d8bd969e55e87cd49a8f5b53a8f4adacd475f638844d212f37","at":"2026-11-16T05:09:15.750Z"}

- {"source":"2026-11-15/scheduled-task-v2/scheduled-task-v2.md#TASK-006#DELTA-001","op":"add","rule":"RULE-001","payload_sha256":"3324be6789e606aadefc5bd7856ea79d50a5ca83c61fe479213e35dd55a7f910","at":"2026-11-16T05:09:15.750Z"}

- {"source":"2026-11-18/spec-rule-promotion/spec-rule-promotion.md#TASK-002#DELTA-003","op":"add","rule":"RULE-002","payload_sha256":"f4aea447e1f661ad88a3ba724b06e90d1b5b681dfa6275ff2bef4b60422a45ba","at":"2026-11-18T14:06:44.263Z"}

- {"source":"2026-11-18/spec-rule-promotion/spec-rule-promotion.md#TASK-002#DELTA-004","op":"add","rule":"RULE-003","payload_sha256":"ce154e3dcab3401bbdf189f9a75d433c8a17fbf77793e1e3ca830c34c73eff36","at":"2026-11-18T14:06:44.263Z"}

- {"source":"2026-11-18/spec-rule-promotion/spec-rule-promotion.md#TASK-002#DELTA-005","op":"add","rule":"RULE-004","payload_sha256":"ba02c3e8ef86aa917728eda81e6f9d8925886ab8ba13ef932df056ec9742e250","at":"2026-11-18T14:06:44.263Z"}

- {"source":"2026-11-23/egress-management-ui/egress-management-ui.md#TASK-001#DELTA-001","op":"add","rule":"RULE-005","payload_sha256":"8d6383439a32ca8fc9c830fc7a671c74dc15adc7b9f560ea5ad87e5795acefab","at":"2026-11-23T07:47:21.008Z"}

- {"source":"2026-11-13/mssw-external-im-channel/mssw-external-im-channel.md#TASK-002#DELTA-004","op":"add","rule":"RULE-006","payload_sha256":"3197005e5b53c4424af0e75b3ebef868736ccb611a8cee76453e9c9120f917ad","at":"2026-11-24T03:55:12.848Z"}

- {"source":"2026-11-21/agent-execution-contracts/agent-execution-contracts.md#TASK-006#DELTA-001","op":"add","rule":"RULE-007","payload_sha256":"df0f499fa1feb458e02bd749fadec76c26d6b289a045d1bd61506d8eb8327d2e","at":"2026-11-28T01:04:28.948Z"}

- {"source":"2026-12-09/spec-cleanup/spec-cleanup.md#TASK-001#DELTA-003","op":"remove","rule":"RULE-006","payload_sha256":"c3e55dad751c2fb2e3af971f15a54cbfa404d82c8a5c614d7589249a81388e20","at":"2026-12-09T16:00:36.491Z"}

- {"source":"2026-11-25/mss-command-inspector-integration/mss-command-inspector-integration.md#TASK-002#DELTA-001","op":"add","rule":"RULE-009","payload_sha256":"241ff899103112aaed69a0d0b7b33bdecd1f5e4f0852736d03869a770972d584","at":"2026-12-12T14:57:03.216Z"}

- {"source":"2026-12-16/runtime-pg-io-reduction/runtime-pg-io-reduction.md#TASK-003#DELTA-001","op":"add","rule":"RULE-008","payload_sha256":"376d8b94338f29d96412319b61320d9cda8d9289ff5d381d4a717076c2e6345b","at":"2026-12-18T17:59:03.848Z"}

- {"source":"2026-12-14/high-risk-skill-scoped-adjudication/high-risk-skill-scoped-adjudication.md#TASK-003#DELTA-001","op":"update","rule":"RULE-009","payload_sha256":"0a46577304f84724165c78791ea935f9549f19efed7a7c4a188e02e39e86a51b","at":"2026-12-23T07:40:04.944Z"}

- {"source":"2026-12-14/high-risk-skill-scoped-adjudication/high-risk-skill-scoped-adjudication.md#TASK-003#DELTA-002","op":"add","rule":"RULE-010","payload_sha256":"5301a89978a45c14e7282ca8d2a086f9f06537adab4020f300eb907370204e85","at":"2026-12-23T07:40:04.945Z"}

- {"source":"2026-12-23/agent-run-effectiveness/agent-run-effectiveness.md#TASK-017#DELTA-002","op":"update","rule":"RULE-001","payload_sha256":"2ad470d2a719db366365024f29a5c716d2d4b036e33e169b0db1c02453069930","at":"2026-12-26T13:49:28.845Z"}
