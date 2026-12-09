# 审计修复设计（2026-12-06，2026-12-09 补充）

状态：复核稿，待用户确认后作为实施基线。  
日期：2026-12-06；复核 2026-12-08，补充 2026-12-09。

代码基线：原设计 `aa8ed42f`；本次复核 `9be595a8`（`aa8ed42f..9be595a8` 共 52 个提交）。

复核结论：11 个 TASK（TASK-004 已移除）仍是 `draft`，没有一项完全落地；7 项已有部分基础，4 项未实现，其中 TASK-012 按部署条件暂缓。逐项证据见 §13。

2026-12-09 补充生产沙箱事故修复，以及 Worker 槽位补位、队列深度采样和共享 PVC 产物登记三项吞吐改造。现场证据、实现边界和验收口径见 §16。

## 1. 背景与目标

2026-12-06 对全仓做了一次安全、正确性与容量审计，确认了 20 个主要问题，另有认证专项扫描的补充发现。用户已逐项确认范围：大部分修复，少数接受风险，一个条件项。

本设计的目标：

- 修掉会导致越权、凭据泄漏、数据丢失、Run/Task 卡死、重复投递、错误触发的缺陷；
- 不改变正常 Skill 和正常用户的使用方式；
- 不新增部署单元、不新增依赖、不新增数据表、不做兼容性双写；
- 所有“失败”显式可见：错误码、指标、日志至少有一处，不静默吞掉。

复核后补充约束：

- **最优实现优先**：直接改到正确形状，不保留旧签名、旧参数、旧分支或兼容 re-export；调用方和测试一起改。
- **性能不降**：新增校验只做必要的 `lstat`/`openat`，不增加热路径网络或逐条 DB 查询；批量缓存只活一个 tick。
- **规范跟随事实**：如果现有 Spec 与最优设计冲突，先修正 Spec；本设计 §14 列出必须新增/更新的规则。
- **不做超范围重构**：每个 TASK 只触达声明路径；发现同类问题先记录，不在本 TASK 顺手重写无关模块。

## 2. 范围与决策

### 2.1 纳入修复

| 批次 | 编号 | 主题 |
| --- | --- | --- |
| A 安全 | 1 | Skill 输出目录 symlink 逃逸 |
| A 安全 | 2 | Skill 草稿目录 symlink 写入 |
| A 安全 | 3 | Internal Channel 三个端点缺少服务身份 |
| A 安全 | 4 | 空 `platforms` 获得全部平台会话 |
| A 安全 | 认证-2 | 内部服务 token 非常量时间比较 |
| B 正确性 | 6 | 取消与 park 竞争导致 Run 卡死 |
| B 正确性 | 7 | 平台设置故障耗尽 outbox 重试 |
| B 正确性 | 8 | 迟到结果物化泄漏文件 |
| B 正确性 | 9 | 嵌套 BATCH 父任务不结算 |
| B 正确性 | 10 | 混合消息文字丢失 |
| B 正确性 | 11 | DST gap 跳过下一个真实触发点 |
| B 正确性 | 12 | 到期积压被误判 MISFIRE |
| B 正确性 | 14 | 投递监督器中途取消批次 |
| B 正确性 | 16 | late materialization 与 event batcher 锁序相反 |
| B 正确性 | 17 | 租约/迟到判定使用宿主时钟 |
| B 正确性 | 18 | 达到重试上限的投递永久 PENDING |
| B 正确性 | 19 | 长 Run 丢失 WeCom 回复目标 |
| C 上下文 | 20 | Skill 内容读取无上限；改为索引 + 分页 + 搜索 |
| 条件项 | 15 | Webhook 先读完整 body 再做大小检查 |

平台补充范围见 §16。沙箱范围包含 PID 限额、16 MiB tmpfs、启动状态与失败审计。吞吐范围包含 Worker 槽位补位、周期队列深度采样和共享 PVC 产物登记。

### 2.2 不纳入（接受风险）

| 编号 | 原因 | 残余风险 |
| --- | --- | --- |
| 5 | WeCom SDK 日志脱敏；用户决定不修，Connector 日志访问受控 | SDK debug 仍可能打印媒体 `url`/`aeskey`；依赖日志系统访问控制 |
| 13 | 改密码不撤销其他会话，用户接受 | 会话泄漏后最多 12 小时 TTL 内仍有效 |
| 认证-1 | BUILDER 通过 import 设置 `user_scope=ALL`；当前没有 BUILDER 用户 | 创建第一个 BUILDER 前必须补 3 行守卫 |
| 认证-3 | 登录 CSRF；内网部署 | 恶意内网页面可让受害者登录到攻击者账号 |
| 认证-4 | `ENV=dev` 导致 Cookie 无 `Secure`；只在 HTTPS 入口启用 prod | 纯 HTTP 内网下会话令牌可被同网段截获 |
| 认证-5 | 改密码失败不锁账号，用户接受 | 已偷到会话者可反复猜当前密码 |

### 2.3 条件项

| 编号 | 条件 | 决策 |
| --- | --- | --- |
| 15 | webhook 路由是否在内网之外可达 | 当前基础 ingress 没有 `/channels`，**暂缓**；任何部署把 `/channels` 暴露到不可信网络前必须实施，并加一条架构测试防止 ingress 悄悄放开 |

## 3. 总体原则

1. **最小修改**：不新增层、不新增服务、不新增依赖；优先删除重复逻辑和重复检查。
2. **默认拒绝**：安全边界上的缺失值、未知值、空集合一律按拒绝处理。
3. **失败可见**：新增的降级/拒绝路径必须有错误码、指标或 warning 日志之一。
4. **时钟唯一**：业务期限、租约、排队到期一律使用 PostgreSQL `now()`；宿主时钟只用于计时、退避和展示。
5. **租户谓词**：所有读写都带 `tenant_id`；不信任客户端可改写的 `X-Tenant-Id`。
6. **上下文有界**：进入模型 prompt 的内容必须有字节上限；大文件用索引、分页、搜索，不整包塞入。
7. **不保留兼容路径**：内部 API、工具 schema、测试夹具直接切到新形状；不增加“旧参数仍可用”的分支。
8. **性能预算**：每个 TASK 在设计里写清新增的 syscall/SQL/Redis 次数；不能把每请求成本变成每行成本。
9. **没有生产样本时不做“实测校准”前置**：安全上限用固定默认值 + 可配置覆盖；默认值是策略选择，不是生产统计结果。

## 4. A 批：安全

### 4.1 Skill 输出目录 symlink 逃逸（编号 1）

**当前代码（复核）**

- `packages/agent-core/src/muad_agent_core/skill/contracts.py` 的 `collect_outputs(output_dir, limits)` 先 `root.resolve(strict=True)`，再 `os.walk`；子项 symlink 会被跳过，但 **output 根自身** 被替换成 symlink 时，`resolved_root` 会指向宿主机任意目录。
- `apps/agent-worker/src/muad_agent_worker/worker/executor.py` 的 `_register_outputs` 又执行 `(workspace / "outputs" / task.id).resolve()`，没有从 workspace 根校验链路。
- `apps/agent-runtime/src/muad_agent_runtime/application/attachments/output_service.py` 直接按 `OutputFile.path` 打开文件；Runtime 的 `skill_tools._register_outputs` 也没有根校验。
- `SKILL_OUTPUT_PATH_INVALID` 不存在；`skill_output_path_invalid_total` 不存在。

**设计**

1. `collect_outputs` 增加**必填** keyword `workspace_root`（不设默认值，不保留旧签名）。生产调用方传入宿主机创建的 workspace；测试一起改。
2. `workspace_root` 先 `resolvestrict=True` 一次；之后只对子路径 `lstat`，避免 macOS `/tmp -> /private/tmp` 之类的根 symlink 误判。
3. 校验 `output_dir` 的规范形状：必须是 `workspace_root/outputs/<execution_id>` 两级；从 `outputs` 到目标逐级 `lstat`，任何一级是 symlink 即抛 `SkillExecutionError(code="SKILL_OUTPUT_PATH_INVALID")`。
4. 通过校验后 `os.walk(followlinks=False)`；遍历中继续跳过 symlink 子项。**移除每个文件的 `candidate.resolve()`**：根已校验、子项 symlink 已跳过，逐文件 resolve 只增加 syscall。
5. 输出登记不再重新 resolve 根：
   - Worker `_register_outputs` 直接使用 `output.path`（由 `collect_outputs` 产生），只检查 `is_file()`、大小与 checksum；
   - Runtime `SkillOutputArtifactRegistrar` 同样直接读 `output.path`；
   - 读取时若大小/checksum 变化，按现有 `ARTIFACT_WRITE_FAILED`/`ATTACHMENT_NOT_FOUND` 失败，不登记。
6. `SKILL_OUTPUT_PATH_INVALID` 作为 `SkillExecutionError`/工具错误码常量登记；若进入 API 响应，再在 `ErrorCode` 与 `config/api-messages.yaml` 登记。失败在调用方记 warning + `skill_output_path_invalid_total`，不登记任何 artifact。
7. `SandboxedSkillExecutor.collect_outputs` 若保留，必须同样接收 `workspace_root`；没有调用方就删除，避免第二套入口。

**测试**

- 在临时 workspace 建 `outputs/<id>`，把 `<id>` 替换为指向含 secret 文件的目录的 symlink；断言抛 `SKILL_OUTPUT_PATH_INVALID` 且没有 `OutputFile`。
- 子目录 symlink 仍被跳过（现有行为不回归）。
- 正常目录登记文件不回归。
- 新增 `tests/agent_core/test_skill_output_path.py`；TASK-001 的声明测试当前引用该文件但文件不存在。

**性能**

- 从“每个文件一次 `resolve`”改为“根链一次 `lstat` + 逐文件 stat/checksum”，正常输出更少 syscall。
- 失败路径在 sandbox 退出后执行，不在模型热路径。

### 4.2 Skill 草稿目录 symlink 写入（编号 2）

**当前代码（复核）**

- `apps/console-platform/backend/src/muad_console_platform/infrastructure/skill_draft_store.py` 已检查 `<key>` 叶子（`ensure`）和相对路径每一段（`_safe_target`），但 **没有检查 `draft_dir` 的祖先**；`base.resolve()` 会跟随祖先 symlink，containment 测试仍然通过。
- 写入使用 `tempfile.mkstemp` + `os.replace`，没有 `O_NOFOLLOW`/`dir_fd`；`restore_zip`、`export_zip`、`_entries` 同样只做检查后使用。

**设计**

1. 在 `muad_skill_sdk` 增加一个很小的路径安全原语（`path_safety.py`），供 agent-core/console 共用（两边都已依赖 skill-sdk，不新增依赖）：
   - `canonical_root(root)`：只 resolve 根一次；
   - `assert_no_symlink_chain(root, target)`：从根到目标逐级 `lstat`；
   - `open_dir_no_follow(root, relative_parts)` / `open_file_no_follow(...)`：用 `os.open(..., O_DIRECTORY|O_NOFOLLOW)` 逐级打开，返回 `dir_fd`/fd。
2. `SkillDraftStore` 的所有入口（`ensure`、`read`、`write_bytes`、`remove_file`、`remove_draft`、`existing_size`、`restore_zip`、`export_zip`、`_entries`）统一走这套原语；不再使用 `base.resolve()` 做安全判断。
3. 写入使用 `O_CREAT|O_EXCL|O_NOFOLLOW|O_WRONLY` 的临时文件（同目录随机名），`os.replace(..., src_dir_fd=..., dst_dir_fd=...)`；目录创建用 `O_DIRECTORY|O_NOFOLLOW`。
4. 失败复用 `DRAFT_PATH_INVALID`；不新增 code。失败记 warning + `skill_draft_path_invalid_total`。
5. 卷布局不变；把草稿移到独立卷是后续硬化项，不在本次范围。

**测试**

- `<key>` symlink、`skill-drafts/` symlink、`agent/` 祖先 symlink 三种都要返回 `DRAFT_PATH_INVALID`，目标文件不变。
- 正常读写、导出 zip、restore 不回归。
- 现有 `tests/console_platform/test_skill_draft_diagnostics.py` 没有 symlink 测试，需要新增。

**性能**

- `lstat`/`openat` 只增加 O(depth) 次 syscall；草稿读写本来就要 open/mkdir，成本同阶。
- 不在 Skill 执行热路径；不增加 DB/网络。

### 4.3 Internal Channel 三个端点缺少服务身份（编号 3）

**当前代码（复核）**

- `apps/console-platform/backend/src/muad_console_platform/api/internal_channel.py` 的 `resolve`、`bind`、`skills` 没有 `InternalServiceDep`；`targets`、`bots`、`audit` 等有。
- `api/router.py` 直接 `include_router(internal_channel_router)`，没有父级依赖。
- `application/runtime_credentials.py` 的 `require_service_identity` 仍是 `token != expected`。
- 这已经违反 `api/harness-api` 的现有约定：`/internal/*` 每个业务路由都必须有服务身份门控，“不能有例外”。

**设计**

1. 在 `internal_channel.py` 的 `APIRouter` 上挂**路由器级**依赖 `dependencies=[Depends(require_internal_service)]`；删除该文件内逐端点的 `internal_service: InternalServiceDep` 参数（包括 `targets`、`bots`、`audit` 等），避免重复检查。
2. `require_service_identity` 改为：缺失/空 token、缺失/空 expected 先拒绝；否则 `hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8"))`。不改变调用方和错误码。
3. Gateway 已经发送 `X-Internal-Service`（`im-gateway/application/console_client.py` 的 `_headers`），不需要改协议。
4. 测试去掉 `tests/console_channel/conftest.py` 的全局 header 注入；所有请求显式带 header。补 `resolve`/`bind`/`skills` 的无 header、错 token、正确 token 测试；`test_runtime_credentials.py` 补空 token/空 expected。
5. `auth/harness-auth` 新增规则：`/internal/channel/*` 与其他 `/internal/*` 业务路由一样必须挂服务身份门控；`require_service_identity` 使用常量时间比较。由 TASK-002 的 Spec Delta 落地。

**性能**

- 路由器级依赖每请求执行一次；`require_internal_service` 读启动缓存，`compare_digest` O(token length)，没有 I/O。
- 删除重复的逐端点检查，不会变慢。

**风险**

- 测试 conftest 的全局 header 被移除后，`targets`/`bots`/bind 幂等测试也要显式带 header；这是测试改动，不是兼容层。
- 若部署没有配置 `INTERNAL_SERVICE_TOKEN`，现有门控和新增门控都会拒绝；保持 fail-closed。

### 4.4 空 `platforms` 获得全部平台会话（编号 4）

**当前代码（复核）**

- `packages/platform-sdk/src/muad_platform_sdk/skill_access.py` 的 `SkillPlatformContext` 默认 `scope=AUTO`；只有 `platform_keys` 非空才改 `SELECTED`。空 keys + AUTO 会走 `_discover_keys()` / `list_platforms()` 拿全部平台。
- `skill_bridge._write_state` 在 `platform_key is None` 时，`legacy=True` 会 `list_platforms()` + `collect_batch(all keys)`；`legacy` 由沙箱 CLI 自己设置，不是受信宿主 opt-in。
- Runtime `executor.py` 先建一个 `platform_keys=()` 的 run-level context，`skill_tools` 再用 `dataclasses.replace(..., platform_keys=declared)`；如果只在 `__post_init__` 里改“空 + AUTO → NONE”，`replace()` 重跑时 scope 已经是 NONE，声明了平台的 Skill 会被误压成 NONE。
- `tests/platform_sdk/test_unified_session_contract.py` 当前明确断言空 keys → AUTO，是把旧行为固化成了测试。

**设计**

1. **删除 AUTO 发现全部平台的生产路径**。`PlatformScope` 只保留 `SELECTED`/`NONE`；`SkillPlatformContext.__post_init__` 只按 keys 归一到 `SELECTED if platform_keys else NONE`，不再看传入的 scope。这样 `dataclasses.replace` 带非空 keys 会自然变成 `SELECTED`，空 keys 永远是 `NONE`。
2. `SkillPlatformAccess.resolve()` 在 `NONE` 下直接 `PLATFORM_ACCESS_UNAVAILABLE`；`allowed_keys()` 在 `NONE` 下同样抛 `PLATFORM_ACCESS_UNAVAILABLE`（不是返回空 tuple 让调用方猜）。删除 `_discover_keys()`。
3. `skill_bridge._write_state` 不再用 `legacy` 做授权分支：
   - `scope=NONE` → `PLATFORM_ACCESS_UNAVAILABLE`，不 `list_platforms`；
   - `scope=SELECTED` → 只处理 `context.platform_keys`；
   - `legacy` 只影响响应 `version`/形状，不影响能拿哪些平台。
4. `SkillPlatformAccess.list_platforms()` 在 `SELECTED` 下把 Console 返回的候选目录过滤到声明 keys；`NONE` 返回空/拒绝。Skill 永远看不到未声明平台的名称和可用性。
5. 执行装配保持现有 `replace()` 用法即可，但测试要覆盖：
   - 空 `platforms` 的 Skill 仍能执行 `execute`/`workspace`/脚本；
   - `session-manager get-state` 返回 `PLATFORM_ACCESS_UNAVAILABLE`；
   - 声明一个平台 key（如 `platforms: ["<platform-key>"]`）的 Skill 只拿到该 key；
   - `execute(target=workspace, platforms=[...])` 显式选择仍可用；
   - 更新 `test_unified_session_contract.py` 的 AUTO 断言。
6. 发布前只审计“使用 `session-manager` 且未声明 `platforms`”的生产 Skill；仓库当前未声明 platforms 的 Skill 里没有运行期平台调用（模板和 self-skill-review 的引用是文档/静态检查）。

**不采用的方案**

- 不新增 `legacy_mode`/`allow_all_platforms` 配置：生产没有“发现全部平台”的合法需求，保留它只会留下第二个授权入口。
- 不在模型参数上开 opt-in：模型不能扩大自己的凭据范围。

**性能**

- 空声明和 `get-state` 不再先拉全平台目录；声明场景只处理声明的 keys。整体是减少 Console 调用。

**风险**

- `PlatformScope` 是内部 SDK 类型；删除 AUTO 会影响测试和调用方，但仓库内可一次改完，不做兼容分支。
- `list-platforms` 仍需要 Console 返回候选目录做 display name；过滤发生在 SDK 侧，不改变 Console API。

### 4.6 内部服务 token 非常量时间比较（认证-2）

**当前代码（复核）**

- `require_service_identity` 使用 `token != expected`。
- `api-kit` 的 `require_internal_service` 已使用 `hmac.compare_digest`；Console 的 `require_service_identity` 没有。

**设计**

- 改为 `hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8"))`；缺失/空值先拒绝。
- 不改变调用方、不改变错误码。
- 测试覆盖错误 token、空 token、未配置 expected、正确 token。

## 5. B 批：Run / Task 正确性

### 5.1 取消与 park 竞争（编号 6）

**当前代码（复核）**

- `_cancel` 已经把 `CREATED/WAITING_INPUT/WAITING_TOOL` 直接收尾为 `CANCELLED`；真正剩下的窗口是：`RUNNING` 收到取消只写 `cancel_requested`，随后 `try_wait` 行锁后不检查该标记，直接把 Run 改成 `WAITING_TOOL`。
- `continuation_service.try_wait` 行锁后没有 `run.cancel_requested` 检查。
- `memory_proposals.locked_confirmation_execution` 行锁后也没有取消检查；Human Question / memory confirmation 仍会写 `WAITING_INPUT`。
- 这些 `WAITING_*` 行不会被 `claim_continuation`、`expire_queued_runs` 或 `reap_abandoned_runs` 收尾，只能等绝对 deadline；`deadline_at` 可空时可能永久悬挂。

**设计**

1. 抽出模块级 `finalize_cancelled_run(session, run, now, reason)`（建议 `application/run_cancellation.py`），复用现有取消收尾的同一组写入：状态 `CANCELLED`、释放准入、`RUN_CANCELLED`/`RUN_COMPLETED(CANCELLED)` 事件、关闭等待中的 interrupt。`RunService._cancel_not_started` 改为调用它，避免两套逻辑。
2. `try_wait`：`lock_execution` 之后、写 checkpoint/等待之前检查 `run.cancel_requested`；为真则同事务调用 `finalize_cancelled_run`，返回 `WaitDecision.FINISH`。`_finalize_run` 对终态短路，不会再写第二遍。
3. `locked_confirmation_execution`：行锁后检查；为真则同事务收尾，并返回 `cancelled=True`（或在返回的 run 上让调用方看到 `CANCELLED`）。调用方 `human_question.suspend` / memory confirmation 看到 cancelled 就直接返回，不再写 `WAITING_INPUT`。
4. 不扩展 `WaitDecision` 枚举，不新增事件类型；复用现有终态。
5. 测试：在 checkpoint 之后、`try_wait` 之前设置 `cancel_requested`；Human Question/memory suspend 同理；断言 `CANCELLED`、没有 `WAITING_*`、会话可以立即接新消息。

**性能**

- 取消检查复用已有行锁事务，不新增查询；只在命中取消时多一次终态写入（本来就要写）。

### 5.2 平台设置故障耗尽 outbox 重试（编号 7）

**当前代码（复核）**

- `message_outbox._claim` 每次领取 `row.attempts += 1`；设置不可用时 `_schedule_retry` 只推后 `next_attempt_at`，不恢复 attempts。
- 设置恢复后 `claimed.attempts > delivery_max_attempts` 直接 `_mark_failed`，消息被错误判死；设置故障不应走到 `MESSAGE_OUTBOX_ATTEMPTS_EXHAUSTED`，真实发送失败耗尽仍可用该 code。

**设计**

1. `_ClaimedOutbox` 增加 `attempts_before`；`_claim` 在自增前记录。
2. 设置不可用时走独立 `_schedule_settings_retry`：CAS 条件 `id/status=PENDING/lease_owner=this_owner/attempts=claimed.attempts`，把 `attempts` 恢复为 `attempts_before`，清 lease，写 `next_attempt_at` 和 `PLATFORM_SETTINGS_UNAVAILABLE`。CAS 失败说明租约已丢，直接放弃本次，让新 owner 处理。
3. 真实发送失败继续走 `_retry_or_fail`，按 `claimed.attempts` 消耗预算。
4. 指标 `message_outbox_settings_failures` 每次设置失败 +1；连续失败达阈值时 warning（进程内 `tenant -> consecutive` 计数，成功即清零；不新增列、不跨进程持久化）。
5. 不把 `TaskDelivery` 旧取消逻辑改回；它保持现状。

**测试**

- 设置连续失败 10 次：attempts 不增长；恢复后成功投递。
- 真正发送失败仍消耗 attempts。
- 设置失败指标/ warning 可见；CAS 竞争不重复恢复。

**性能**

- 设置失败路径多一次 UPDATE；正常路径不变。
- 不新增轮询频率或网络调用。

### 5.3 迟到结果物化泄漏文件（编号 8）

**当前代码（复核）**

- `materialize_late_results` 只有 `except` 分支 `discard_prepared`；`_commit_late` 返回 0（run/conversation 已删、行已被另一个副本物化）时不丢弃，临时 artifact 留在 NFS。
- 没有 `background_result_late_discarded_total`。

**设计**

1. `_commit_late` 返回**已提交的 inbox id 集合**（不是裸 int），并在内部用 `lock_run_source` 固定 Conversation → Run 顺序；run 缺失/会话删除返回空集合。
2. `materialize_late_results` 计算 `uncommitted = group_inbox_ids - committed`；把 `prepared.rows`/`references` 中只属于 uncommitted 的部分 `discard_prepared`；正常提交的保留。
3. 异常路径仍丢弃整批；0 提交/部分提交同样走丢弃，记 warning + `background_result_late_discarded_total`。
4. 不新增表/列；不改 `_late_batch` 的批量大小。
5. 测试：两个并发副本同一批只提交一个，输家不留下无 artifact 行的文件；soft-deleted conversation 且 payload 超过外置阈值也不留文件；部分提交只丢未提交部分；无死锁。

**性能**

- 每个 late batch 多一次 Conversation 行锁；与 event batcher 同序，不增加锁数量。
- 丢弃只对未提交的临时文件执行，正常路径无额外 I/O。

### 5.4 嵌套 BATCH 父任务不结算（编号 9）

**当前代码（复核）**

- `batch_fanin._cas_parent` 在 `write_terminal` 成功后直接返回，不调用 `settle_child`；外层 BATCH 不会向上聚合。
- `settle_child` 已存在，并被 worker/scheduler/human-timeout 等终态写入方使用。

**设计**

1. `_cas_parent` 在 `write_terminal` 成功后 `await settle_child(session, parent, moment)`；`settle_child` 会对 `parent.parent` 继续聚合，递归到根或非 BATCH。
2. 保留 `settle_child` 对“父任务已终态”的短路，避免重复写。
3. 不新增事件类型；嵌套聚合的 payload 仍按现有 `_aggregate`。
4. 测试：外层 BATCH → 子 BATCH → 孙任务完成；断言外层 `COMPLETED`，不停在 `WAITING_EXTERNAL`；单层 BATCH 不回归。

**性能**

- 每个 BATCH 终态多一次父行锁和一次 `settle_child`；与现有 fan-in 同阶，深度通常 ≤ 2。

### 5.5 混合消息文字丢失（编号 10）

**当前代码（复核）**

- `packages/im-core/src/muad_im_core/inbound_batch.py` 的 `_merge` 仍 `text=primary.frame.text`；媒体帧的 caption 不会进入合并事件。
- `primary()` 继续用于 route/metadata 是对的；问题只在 text 投影。

**设计**

1. `_merge` 按 `batch.members.values()` 插入顺序拼接所有非空 `frame.text`，用 `"\n"` 分隔；不改变 attachments/reply_ref/route 的来源。
2. 保持现有“第二条文字触发 flush”的行为；媒体帧带文字不额外触发 flush。
3. 测试：纯文字、纯媒体、文字+媒体、多条媒体四种组合；重点覆盖“先 hello，再 look at this + 图片”合并后两段文字都在、附件完整。

**性能**

- 拼接只在 flush 时做一次，O(members)；没有额外网络/DB。

### 5.6 DST gap 跳过下一个真实触发点（编号 11）

**当前代码（复核）**

- `scheduler/recurrence.py` 的 `_next_fireable`/`_walk` 仍用 UTC 游标；GAP 时 `cursor = slot.utc`，纽约 2026-03-08 每小时会 01:00 → 04:00，03:00 被跳过。
- `occurrence_count`/`slots_consumed` 用同一游标，gap 场景会偏移。

**设计**

1. `_next_fireable`/`_walk`/`plan_occurrence` 的 following-slot 循环改用本地壁钟游标：
   - `cursor_local = after.astimezone(rule.timezone).replace(tzinfo=None)`；
   - `next_slot` 按本地游标前进；
   - GAP 时 `cursor_local = slot.local` 继续；
   - NORMAL/FOLD 返回 `slot.utc`。
2. `slot_for_pointer` 保持：已有 `next_fire_at` 是 UTC 指针，还原后仍按本地槽判定。
3. `occurrence_count`/`max_occurrences` 与 `slots_consumed` 使用同一循环，不另算。
4. 测试：纽约 2026-03-08 每小时 01:00 → 03:00 → 04:00；`0 2,3 * * *` 的 03:00 必须触发；`* * * * *` gap 窗口计数正确。

**性能**

- 纯计算，无额外 DB/网络；循环次数与现在相同。

### 5.7 到期积压被误判 MISFIRE（编号 12）

**当前代码（复核）**

- `run_due` 一个 tick 固定 `moment`，但只循环 `scheduler_batch_size` 条就返回；默认 100 条/轮、poll 10s、`misfire_grace_sec` 60s。1,000 条 09:00 due 的尾部在后续 tick 用新 `moment`，会被判 MISFIRE。
- 每条 due 都调用 `_task_settings` 重新取平台设置（真实 HTTP）。

**设计**

1. `run_fire_forever` 负责“drain cycle”：取一次 `moment` 和一个 `settings_cache`，循环调用 `run_due(now=moment, settings_cache=cache)`；只要返回非 0 就**不 sleep**，用同一个 `moment` 继续下一批；返回 0 后再 sleep 并进入下一个 cycle。
2. `run_due` 保持“一批最多 `scheduler_batch_size` 条”的查询上限，不做长时间占用；每批持续处理到没有 due 或本批取空。这样 1,000 条积压由 10 个立即连续的小批次完成，`moment` 始终不变，不会把尾部推到新 tick。
3. `settings_cache: dict[tenant_id, TaskSettings]` 只活一个 drain cycle；`_process`/`_admit` 共用。
4. 单条失败仍只记日志，不影响同轮其他 Schedule。
5. 不新增配置，也不引入时间预算：drain cycle 的让出点就是每批 `run_due` 返回；其他 supervisor loop 仍可调度。
6. 测试：1,000 条 09:00 due + 慢 settings/admission，全部 FIRE、零 MISFIRE；settings 调用次数 = tenant 数而不是 due 数；单条失败隔离。

**性能**

- 减少每条 due 的设置读取（按 tenant 缓存）；drain 期间不 sleep，提前清空积压。
- 单 tick 可能变长，但仍在独立 supervisor loop；其他 loop 不受影响。

### 5.8 投递监督器中途取消批次（编号 14）

**当前代码（复核）**

- `DeliveryLoop.run_forever` / `TaskMessageOutboxLoop.run_forever` 都只在整批 `delivery_batch_size` 结束后 `record_loop_tick`；`network_stale_sec` 只覆盖一次网络调用（约 50s）。20 条慢投递可能 200s，监督器会杀掉正在发送的循环，造成重复/失败。

**设计**

1. 两个循环每完成一条 `run_once` 就 `record_loop_tick(..., "ok")`；无工作时 break，外层仍记录一次。
2. 异常仍 `record_loop_tick(..., "failed")`。
3. `network_stale_sec` 保持“单次调用预算”，不再按整批放大；逐条心跳已经足够。
4. 测试：20 条接近单次预算的慢投递，监督器不取消；没有重复发送/失败记录。

**性能**

- 每条多一次内存指标更新；不增加 DB/网络。

### 5.9 late materialization 与 event batcher 锁序相反（编号 16）

**当前代码（复核）**

- `_commit_late` 先 `SELECT Run FOR UPDATE`，随后 `EventWriter.append` 隐式更新 Conversation；即 Run → Conversation。
- `event_batcher` 是 Conversation → Run。并发时是真实死锁配对。

**设计**

- `_commit_late` 改用现有 `lock_run_source(session, tenant, run)`，固定 Conversation → Run（必要时 continuation）顺序；与 `lock_execution`/event writer 一致。
- `lock_run_source` 在 run 不存在时抛 `TOOL_RESULT_BINDING_MISMATCH`；`_commit_late` 捕获该 code 并返回空集合，保持“已删除 = 0 提交”的语义。
- 不新增锁、不改事务边界。
- 测试：并发终态事件 + late result，无死锁、批内其他 Run 不失败；单条 late 正常物化。

### 5.10 租约/迟到判定使用宿主时钟（编号 17）

**当前代码（复核）**

- `try_wait`、`claim_continuation`、`renew_execution`、`memory_proposals` 已使用 `database_now(session)`。
- `async_tools/materialization.py` 的 `_prepare` / `_commit` 仍把 `datetime.now(UTC)` 传给 `ensure_execution`/`lock_execution`。
- `tool_result_receipts.py` 的 `_is_late` 已接收 moment，但调用方 `receive_result` 仍传 `datetime.now(UTC)`。
- `async_tools/operations.py` 的 deadline 判断仍用 `datetime.now(UTC)`。
- `locked_confirmation_execution` 两次调用 `database_now`。

**设计**

1. 每个事务/批次取一次 `database_now(session)`，传给 `ensure_execution`/`lock_execution`/`_is_late`/deadline 判断和同一批的 `update_time`；不在函数内部重复取。
2. `_is_late(run, operation, now)` 保持调用方传时钟；`receive_result` 只取一次。
3. `locked_confirmation_execution` 复用同一个 `now`。
4. 不读取平台设置时区；时区只服务 schedule 本地槽和展示。
5. 测试：宿主时钟快/慢时，迟到判定和 materialization lease 仍以 PG 为准；正常时钟不回归。

**性能**

- 每个批次/事务最多多一次 `statement_timestamp()`；没有逐行查询、没有网络。

### 5.11 达到重试上限的投递永久 PENDING（编号 18）

**当前代码（复核）**

- `TaskDelivery._settle_stranded` 已存在，但只结算“有 lease 且过期”的耗尽行；无 lease 的耗尽 PENDING 仍永久悬挂。
- Runtime `message_delivery_due_statement` 只选 `attempt_count < max_attempts`；`claim_due` 没有耗尽结算。
- `tests/agent_runtime/test_capacity_webchat_delivery_pump.py` 当前还断言“耗尽仍 PENDING”的旧行为。

**设计**

1. `TaskDelivery._settle_stranded` 分两类：
   - `attempt_count >= max` 且 `lease_until IS NULL` → `FAILED`，`DELIVERY_ATTEMPTS_EXHAUSTED`；
   - `attempt_count >= max` 且 `lease_until < stale_before` → `FAILED`，`DELIVERY_ATTEMPT_ABANDONED`（保留现有崩溃语义）。
2. Runtime `MessageDeliveryPump.claim_due` 在选候选前执行一次 `settle_exhausted`：
   - `status=PENDING`、`attempt_count >= max`、`lease_until IS NULL OR lease_until < now` → `FAILED`，`DELIVERY_ATTEMPTS_EXHAUSTED`；
   - 记 `message_delivery_attempts_exhausted_total` 和 warning。
3. 不新增列；复用现有 `last_error_code`。
4. 测试：无 lease 耗尽 → FAILED；有 lease 崩溃 → 原 ABANDONED；更新旧的“仍 PENDING”断言。

**性能**

- 每个 claim 批次一次有界 UPDATE（命中索引/状态过滤）；正常无耗尽行时成本接近一次空更新。

### 5.12 长 Run 丢失 WeCom 回复目标（编号 19）

**当前代码（复核）**

- `ReplyStore` 的 `DEFAULT_MESSAGE_TTL_SEC=300`、`DEFAULT_STREAM_TTL_SEC=300`；`main.py` 构造 `ReplyStore(redis)` 用默认值。
- `_resolve_hash` 读取不刷新 TTL；message target 过期时 `outbound._usable_reply` 返回空 reason，只走 `send_active`，不 `mark_finished`。
- `test_reply_store_ttl.py` 不存在。

**设计**

1. 复用现有平台设置的执行期限，不新增 Connector 配置项：`ConnectorPlatformSettings` 在现有按租户缓存里增加 `reply_target_ttl_sec = max(agent.deadline_ms / 1000, task.execution_timeout_sec, task.default_deadline_hours * 3600) + 余量`；`ConnectorRuntime` 在入站 `remember_message`/`remember_route` 时把该值传给 `ReplyStore`。平台设置不可用时用契约默认值计算并 warning，不回退到 300s，也不加 `.env` 项。
2. `ReplyStore` 用每个目标自己的 `ttl_sec`（随 hash 保存）初始化 message/run/stream/ref，不再保留四个独立默认值；旧目标没有 `ttl_sec` 时用安全默认。
3. 每次成功 `resolve_message`/`resolve_ref`/`resolve_run`/`resolve_stream` 时用该目标保存的 TTL 刷新对应 key 的 TTL 和 `expires_at` 字段（Redis pipeline，一次往返）。
4. `resolve_message` 返回 `None` 时，`_usable_reply` 返回 `REPLY_REF_EXPIRED`；`_terminal` 走 `send_active` 兜底前，用已知 `message_id` 调 `mark_finished`（如果还能定位），避免迟到 delta 重开气泡。
5. 不改变 WebChat 语义；不新增回复目标类型。
6. 测试：6 分钟 Run 最终答案复用原 stream；原 stream 被 finish；无新气泡/悬挂；target 丢失时 `REPLY_REF_EXPIRED` 和兜底可见；TTL 来自现有平台设置并可通过 Redis TTL 断言；设置不可用走默认值。

**性能**

- 复用现有 `ConnectorPlatformSettings` 的按租户缓存；入站批次本来就要读同一份设置，命中缓存时不增加网络。
- 每次使用多一次 Redis `expire`/`hset` pipeline；相对一次发送可忽略。
- 长 TTL 的 key 只保留 reply_ref/epoch/expires_at/ttl_sec；按实际会话量估算内存，不缓存正文。

## 6. C 批：Skill 上下文（编号 20）

### 6.1 包大小与上下文大小分离

- Skill 包大小限制不变：zip 50 MB、解压后 200 MB。
- 本次限制的是“一次进入模型上下文的内容”，不是包大小。
- `scripts/`、`assets/` 不读进 prompt；沙箱执行时脚本自己读。
- `SKILL.md` 是每轮 instructions，必须有读取上限。
- `references/` 用索引 + 行分页 + 字面量搜索。

### 6.2 共享上限

在 `muad_skill_sdk` 定义并导出，Runtime / Worker / Console 共用：

- `MAX_INSTRUCTION_BYTES`：`SKILL.md` 读取硬上限，默认 1 MiB；这是固定安全网（当前 32 KiB 内联上限的 32 倍，远低于 200 MB 解压包上限），不是生产实测值。`SkillPackage.load` 超过时只保留前缀并标 `instructions_truncated`；调用方可通过 `max_instruction_bytes` 覆盖。
- `WARN_INSTRUCTION_BYTES`：64 KiB；导入时超过只 warning，不阻断。
- `MAX_INLINE_SKILL_BYTES`：32 KiB；`load_skill` 返回给模型的 instructions 内联上限，超过用 `instructions_ref` 指向 `SKILL.md`。
- `MAX_RESOURCE_BYTES`：256 KiB；单次 `read_skill_resource` 返回正文的字节上限（行分页仍受行数限制）。
- `RESOURCE_PAGE_LINES`：默认 200，最大 2000；`search_skill_resource` 默认 `max_hits=20`、最大 50，`context_lines=2`。

### 6.3 `load_skill` 返回资源索引

`load_skill` 输出：

```json
{
  "manifest": {"key": "...", "name": "..."},
  "instructions": "...",
  "instructions_truncated": false,
  "resources": [
    {
      "path": "references/pricing.md",
      "size": 10485760,
      "kind": "text",
      "headings": ["定价规则", "折扣"],
      "preview": "前 200 字..."
    }
  ],
  "resource_index_truncated": false
}
```

- 索引来源：`SkillPackage.read_resource_index()` 首次 `load_skill` 时生成，进程内按 artifact checksum 缓存（有界 LRU，避免无限增长）；不新增表/列。
- 只读每个文件前 4 KiB 和 Markdown 标题；文本文件给 200 字 preview，二进制只给 `path/size/kind`。
- 最多 100 个条目、总 preview 32 KiB；超出 `resource_index_truncated=true`。
- `scripts/`、`assets/` 不进索引正文；`assets/` 二进制只列 path/size/kind；`scripts/` 完全跳过。
- 现有 Skill 没有索引时即时生成，不阻塞。

### 6.4 `read_skill_resource` 按行分页

- 参数：`offset_line`（0-based，默认 0）、`limit_lines`（默认 200，最大 2000）。**删除 `offset_bytes`**，不做兼容参数。
- 返回：

```json
{
  "path": "references/pricing.md",
  "offset_line": 0,
  "content": "...",
  "next_offset_line": 200,
  "truncated": true,
  "total_lines": 12000
}
```

- 小文件（总行数 ≤ limit）一次返回全文，`truncated=false`，`next_offset_line` 省略或等于 `total_lines`。
- 逐行流式读取；UTF-8 解码只在完整行边界；单次正文不超过 `MAX_RESOURCE_BYTES`（如果 200 行超过 256 KiB，`limit_lines` 实际生效为更小值并在 `truncated=true` 说明）。
- `total_lines` 在首次读取时扫描一次并按 artifact checksum + path 缓存（有界 LRU）；后续分页复用，不重复全文件扫描。
- 二进制资源仍返回 `SKILL_RESOURCE_NOT_TEXT`；缺失/越界 `SKILL_RESOURCE_NOT_FOUND`；参数非法 `COMMON_VALIDATION_ERROR`。

### 6.5 `search_skill_resource`

- 新工具：`skill_key`、`path`、`query`、`max_hits`（默认 20，最大 50）、`context_lines`（默认 2）。
- 大小写不敏感的字面量子串搜索；不启用正则。
- 逐行扫描，命中收集；不整包读入内存。
- 返回 `matches: [{line, text}]`、`truncated`、`total_lines`。
- 工具描述明确：先 `load_skill` 看 `resources`，不确定用 `search_skill_resource`，再按 `offset_line` 读页。
- 该工具属于 Runtime 交互工具集；Worker 的 `agentic_skills` 只提供 `load_skill` / `read_skill_resource` 分页，不注册资源搜索。定时任务如确需资源检索，另立需求。

### 6.6 `SKILL.md` 上限与历史兼容

- `SkillPackage.load` 增加 `max_instruction_bytes=MAX_INSTRUCTION_BYTES`，读取 `cap+1`；超过时返回前缀 + `instructions_truncated=true`，不 OOM。
- 新导入：`skill_validator` **先 `stat` `SKILL.md` 判断原始字节数**（不要依赖 `SkillPackage.load` 的截断结果），超过硬上限直接 `SKILL_PACKAGE_INVALID`，reason `SKILL_INSTRUCTIONS_TOO_LARGE`，提示把细节移到 `references/`；超过 64 KiB 只 warning。
- 历史 artifact：Runtime/Worker `load_skill` 返回 32 KiB 内联 + `instructions_truncated=true` + warning；作者需要拆分或通过 `read_skill_resource("SKILL.md", offset_line=...)` 继续读。
- 没有生产样本时直接采用固定默认值（1 MiB 硬上限、64 KiB 告警），不把“统计现网最大/P95”作为发布前置；如果确有更大的合法 Skill，通过 `max_instruction_bytes` 覆盖或拆分到 `references/`。

### 6.7 不做 `always_load`

`always_load` 不是本次必需项；不引入行范围合并、RAG 或额外缓存。需要每轮看到的小规则直接留在 `SKILL.md` 的 32 KiB 内联区，长知识放 `references/`。

### 6.8 测试

- 小 Skill：`load_skill` 多一个 `resources` 字段；`read_skill_resource` 不传分页返回全文。
- 10 MB reference：索引在有限时间返回；`search_skill_resource` 命中；`read_skill_resource` 按页读完整；内存不随文件大小线性增长。
- 超大 `SKILL.md`：新导入拒绝；历史只返回前缀 + `truncated=true`。
- 二进制 asset 不被当文本读。
- 索引条目/预览超限时 `resource_index_truncated=true`。
- Worker `agentic_skills` 与 Runtime 共用 `skill_resources` 的分页/上限行为；`search_skill_resource` 是 Runtime 工具能力，Worker 不提供资源搜索；新增 `tests/agent_core/test_skill_context_window.py`。

### 6.9 性能

- 索引最多读 100 × 4 KiB = 400 KiB，不读 10 MB 正文。
- 分页/搜索逐行，命中数有上限；不整包读入。
- `total_lines` 首次扫描后按 artifact checksum + path 缓存（有界 LRU）；后续分页不重复扫描全文件。
- 进程内索引缓存按 artifact checksum，使用有界 LRU，避免重复 load 重复扫描和无限增长。

## 7. 条件项：Webhook body（编号 15）

**当前代码（复核）**

- `apps/im-gateway/src/muad_im_gateway/api/webhook.py` 仍 `raw = await request.body()`，然后 `len(raw) > MAX_EVENT_BODY_BYTES`；超大 body 会先完整缓冲。
- `/channels` 路由在 `main.py` 无条件挂载；基础 ingress 没有 `/channels` 路径，所以当前“未对外暴露”的条件成立。
- 没有 Content-Length/chunked 超限测试。

**决策**

- **暂缓（deferred）**，不进入本轮发布。触发条件：任何部署把 `/channels` 暴露到不可信网络，或 ingress 增加 `/channels` 路由。
- 在架构测试中断言基础 ingress 不包含 `/channels`；有人放开时测试直接红，逼着先实现。
- 实施时的形状（不在本轮）：先读 `Content-Length`，超限不读 body；无 Content-Length/chunked 用 `request.stream()` 逐块累加，达到 `MAX_EVENT_BODY_BYTES` 立即中止并返回 `COMMON_VALIDATION_ERROR`/413；正常签名请求不变；保持 1 MB 上限。

## 8. 兼容性、性能与可观测性

### 8.1 兼容性

| 变更 | 处理 |
| --- | --- |
| `collect_outputs` 新增必填 `workspace_root` | 直接改所有调用方/测试；不保留旧参数 |
| `read_skill_resource` 删除 `offset_bytes`，改 `offset_line/limit_lines` | 工具 schema 和模型描述一起换；不保留双参数 |
| `PlatformScope` 删除 AUTO | 内部 SDK/测试一起改；无外部 Skill 依赖 Python enum |
| `load_skill` 增加 `resources` | 增量字段；旧模型忽略 |
| `SKILL.md` 上限 | 新导入硬拒绝；历史前缀 + 标记 |
| Internal Channel 路由器级门控 | Gateway 已带 header；测试显式 header |
| 投递 attempts 语义 | 真实失败仍消耗；设置失败不消耗；旧测试改断言 |
| 调度 drain | 单 tick 可能变长；不改变最终结果 |
| ReplyStore TTL | 来源改为现有平台设置的执行期限；旧 5 分钟行为删除；不新增 env |

### 8.2 性能

- 路径安全：O(depth) `lstat`/`openat`；移除逐文件 `resolve`，正常输出更快。
- DB 时钟：每事务/批次一次 `statement_timestamp()`，不在热路径逐行。
- 调度：tenant settings 缓存 + 同一 moment drain，减少重复 HTTP 和误判。
- Skill 索引：只读文件头/标题；分页/搜索逐行且命中上限。
- 死锁修复：不新增锁，只改顺序；每 late batch 多一次 Conversation 锁。
- 投递：逐条心跳是内存操作；设置失败多一次 UPDATE；耗尽结算每批一次有界 UPDATE。
- ReplyStore：每次使用多一次 Redis pipeline；TTL 延长只影响少量小 key。

### 8.3 可观测性

新增指标/日志：

- `skill_output_path_invalid_total`
- `skill_draft_path_invalid_total`
- `background_result_late_discarded_total`
- `message_outbox_settings_failures`
- `message_delivery_attempts_exhausted_total`
- `schedule_drain_rows` / `schedule_misfire_total`
- `reply_target_refresh_total` / `reply_ref_expired_total`
- `skill_instructions_truncated_total`
- `skill_resource_read_bytes` / `skill_resource_search_hits`

错误码：

- `SKILL_OUTPUT_PATH_INVALID`
- `SKILL_INSTRUCTIONS_TOO_LARGE`
- `DELIVERY_ATTEMPTS_EXHAUSTED`（投递错误码；可在 worker/runtime 各自的 delivery 模块定义，不要求进入 API catalog）
- 复用 `DRAFT_PATH_INVALID`、`PLATFORM_ACCESS_UNAVAILABLE`、`FORBIDDEN`、`COMMON_VALIDATION_ERROR`

## 9. 测试与验收

### 9.1 每批测试

| 批次 | 重点测试 |
| --- | --- |
| A | symlink 输出/草稿、internal 403、空 platforms、compare_digest |
| B | 取消/park、outbox 设置重试、late 物化并发、嵌套 batch、混合消息、DST、调度积压、投递监督器、锁序、DB 时钟、耗尽投递、长 Run 回复 |
| C | 索引、分页、搜索、超大 `SKILL.md`、10 MB reference、二进制 asset |
| 条件 | Content-Length / chunked webhook（暂缓，暴露前补） |

### 9.2 验收命令

- `uv run ruff check .`
- `uv run mypy apps packages`
- 对应 `pytest` 子集（按文件/域）。
- 全量 `make acceptance`（A/B/C 全部合入后）。
- 浏览器 E2E 按 `scenarios.md` 人工执行，不进 CI。

### 9.3 手工场景

1. 10 MB reference Skill：`load_skill` 返回索引；问一个只在第 8 MB 出现的问题；模型用 search 找到并回答；进程内存不随文件大小线性增长。
2. 6 分钟长 Run：WeCom 最终答案复用原 stream；没有新气泡/卡住的流。
3. 1,000 条 09:00 定时任务：全部产生 Fire，没有 MISFIRE。
4. 平台设置停机 3 分钟：带附件的结果不丢失；恢复后送达。
5. 取消一个正在跑长工具的 Run：状态 `CANCELLED`，会话可以立即接收新消息。

## 10. 发布顺序与回滚

1. **A 批先发**：TASK-002（当前 Spec 违规，最小）→ TASK-001（输出逃逸优先，草稿祖先链）→ TASK-003（需要 context 归一化）。
2. **B 批再发**：TASK-005/006（Run 卡死/泄漏）→ TASK-007/008/009（投递/调度/Batch）。
3. **C 批最后发**：TASK-011（工具契约变化，同步模型描述）。
4. **TASK-010** 随 IM 批次；**TASK-012** 暂缓，暴露前单独发。

回滚：

- 每个 TASK 保持小提交，可单独 revert；无数据库迁移，无新表。
- `load_skill` 的 `resources` 是增量字段；`read_skill_resource` 分页是新 schema，回滚后旧调用不可用（不保留兼容参数）。
- 调度 drain 回滚后恢复逐批处理；观察 misfire 指标。
- ReplyStore TTL 回滚后恢复 300s；只影响回复目标复用。

## 11. 风险与未决

1. **TASK-003 context 归一化**：必须按 keys 归一，而不是只看传入 scope；否则 `replace()` 会把声明平台的 Skill 压成 NONE。测试要覆盖 Runtime 声明平台和 workspace 显式 platforms。
2. **`SKILL.md` 上限值**：没有生产样本时使用固定默认（1 MiB 硬上限、64 KiB 告警），不依赖统计；硬上限可通过 `max_instruction_bytes` 覆盖。默认值的作用是防 OOM，不是强迫现有 Skill 重写；如果误伤合法大文件，调整配置而不是取消上限。
3. **10 MB reference**：分页/搜索增加工具调用次数；特别大的文档后续可加 embedding/RAG，不属于本次。
4. **调度 drain**：单 tick 可能变长；用同一 moment + 时间预算，必要时拆独立任务。
5. **Outbox 设置长期故障**：消息会一直重试并告警；需要运维在设置恢复后确认积压清零。
6. **ReplyStore TTL**：长 TTL 的小 key 在现有会话量级可接受；如果消息量级大幅上升，再按实际估算调整，不缓存正文。
7. **TASK-012 暂缓**：基础 ingress 当前不暴露 `/channels`；任何自定义 ingress 暴露前必须实现 bounded body。
8. **未修项**：13、认证-1/3/4/5 的风险仍在；创建第一个 BUILDER 前必须补认证-1 的守卫。
9. **WeCom SDK 日志（不修）**：SDK debug 仍可能打印媒体 `url`/`aeskey`；依赖 Connector 日志访问控制。

## 12. 追溯矩阵

| 编号 | 代码落点 | 测试 | 当前状态 |
| --- | --- | --- | --- |
| 1 | `skill-sdk/path_safety.py`；`agent-core/skill/contracts.py` `collect_outputs`；worker `_register_outputs`；runtime `output_service` | `test_skill_output_path.py` | 部分 |
| 2 | `console-platform/infrastructure/skill_draft_store.py` | 草稿 symlink 测试 | 部分 |
| 3 | `console-platform/api/internal_channel.py` router 级门控；`runtime_credentials.py` | channel 403 测试 | 未实现 |
| 4 | `platform-sdk/skill_access.py`；`skill_bridge.py` | 空 platforms/get-state | 部分 |
| 5 | 不修 | — | 接受风险 |
| 6 | `run_service.py`、`continuation_service.py`、`human_question.py`、`run_cancellation.py` | 取消/park、Human suspend | 部分 |
| 7 | `agent-worker/delivery/message_outbox.py` | 设置失败不耗 attempts、逐条心跳 | 部分 |
| 8 | `agent-runtime/async_tools/materialization.py` | 并发 late 物化、0 提交丢弃 | 部分 |
| 9 | `agent-worker/application/batch_fanin.py` `_cas_parent` | 嵌套 batch | 未实现 |
| 10 | `im-core/inbound_batch.py` `_merge` | 混合消息 | 未实现 |
| 11 | `agent-worker/scheduler/recurrence.py` | DST 相邻槽 | 部分 |
| 12 | `agent-worker/scheduler/service.py` `run_due` | 1,000 条积压 | 部分 |
| 14 | `agent-worker/delivery/service.py`/`message_outbox.py`/`main.py` | 慢批次不取消 | 部分 |
| 15 | `im-gateway/api/webhook.py` | 暂缓；暴露前补 | 条件暂缓 |
| 16 | `materialization.py`；`event_batcher.py` | 锁序/并发 | 部分 |
| 17 | `materialization.py`；`tool_result_receipts.py`；`operations.py` | DB 时钟 | 部分 |
| 18 | `message_delivery.py`/`message_delivery_pump.py`；worker delivery | 耗尽 FAILED | 部分 |
| 19 | `im-connector/platform_settings.py`；`runtime.py`；`reply_store.py`；`outbound.py` | 6 分钟 Run/TTL | 未实现 |
| 20 | `skill-sdk/skill_package.py`；`agent-core/skill`；worker `agentic_skills.py`；`skill_validator.py` | 索引/分行/搜索/上限 | 部分 |
| 认证-2 | `console-platform/application/runtime_credentials.py` | compare_digest | 未实现 |

## 13. 当前代码复核（2026-12-08）

| TASK | 状态 | 当前事实 |
| --- | --- | --- |
| 001 | 部分 | 输出侧无 workspace 根链校验；草稿只查叶子和相对路径；无错误码/指标；`test_skill_output_path.py` 不存在 |
| 002 | 未实现 | `resolve`/`bind`/`skills` 无门控；`require_service_identity` 非 compare_digest；测试全局注入 header |
| 003 | 部分 | `NONE` 原语存在但空 keys 仍 AUTO；`legacy` 可触发发现全部；run-level 空 context 被 `replace()` 复用 |
| 005 | 部分 | `try_wait`/`locked_confirmation_execution` 不检查取消；materialization/receipts/operations 仍有宿主时钟 |
| 006 | 部分 | 异常路径丢弃已有；0 提交不丢弃；Run→Conversation 锁序仍反；并发测试文件不存在 |
| 007 | 部分 | 设置失败仍消耗 attempts；整批结束才心跳；有 lease 耗尽才结算；无 lease 耗尽仍悬挂 |
| 008 | 部分 | DST 仍 UTC 游标；`run_due` 仍 100 条/轮 + 10s poll；每条 due 重取 settings；失败隔离已有 |
| 009 | 未实现 | `_cas_parent` 不 `settle_child`；`_merge` 只取 primary text |
| 010 | 未实现 | message/stream TTL 300s；不刷新；message target 过期无 `REPLY_REF_EXPIRED`；`test_reply_store_ttl.py` 不存在 |
| 011 | 部分 | Runtime 已有 32 KiB inline + 256 KiB 字节分页 + 二进制拒绝；但 `SkillPackage.load` 整份读，无索引/行分页/搜索/导入上限；Worker 无界 |
| 012 | 条件暂缓 | `request.body()` 先读后查；`/channels` 已挂载；基础 ingress 未暴露；无超限测试 |

## 14. Spec 影响

本设计的实施需要以下 Spec 变更（由相应 TASK 的 Spec Delta 落地）：

- `artifact/harness-skill`
  - 新增路径安全规则：输出/草稿从受信 workspace 根逐级校验，拒绝 symlink；登记复用已校验路径。
  - 新增 Skill 内容有界规则：`SKILL.md` 硬上限/告警、资源索引、按行分页、字面量搜索、二进制不按文本读。
- `platform/harness-project-platform`
  - 新增平台会话范围规则：只由 manifest `platforms` 决定；空声明不获得任何平台会话；禁止 legacy/发现接口扩大到未声明平台；`list-platforms` 只返回声明范围。
- `worker/harness-worker`
  - 新增投递预算规则：attempts 只由真实发送失败消耗；设置不可用不消耗并单独计量；耗尽 PENDING 必须 FAILED；逐条心跳。
  - 更新 fan-in 规则：嵌套 BATCH 父任务终态后继续向上 `settle_child`。
- `im/harness-im`
  - 新增回复目标规则：WeCom reply target TTL 覆盖 Run/Task 最大期限并刷新；丢失显式 `REPLY_REF_EXPIRED`/收尾原 stream。
- `time/harness-time`
  - 新增 DB 时钟规则：租约、迟到、排队期限、取消判定统一 PostgreSQL `now()`；宿主时钟只用于计时/退避/展示。
- `snapshot/harness-snapshot`
  - 新增迟到物化规则：未提交/失败必须丢弃临时产物并显式计量；锁序 Conversation → Run 与 event batcher 一致。
- `auth/harness-auth`
  - 新增规则：`/internal/channel/*` 与其他 `/internal/*` 业务路由一样必须挂服务身份门控；`require_service_identity` 使用常量时间比较。
- `api/harness-api`
  - 无需新增规则；TASK-002 是现有“每个 `/internal/*` 业务路由必须门控”的落实。

## 15. 参考实现顺序

1. TASK-002：router 级门控 + `compare_digest` + 测试显式 header。
2. TASK-001：`collect_outputs` 根链校验 + 草稿 secure open；共享 path helper。
3. TASK-003：`PlatformScope` 归一化 + bridge/list 过滤 + 测试。
4. TASK-005/006：取消 finalizer + DB 时钟 + late 物化提交集合/锁序。
5. TASK-007/008/009：outbox 预算/心跳/耗尽 + 调度 drain/DST + 嵌套 batch/混合消息。
6. TASK-011/010：Skill 索引/分行/搜索/上限 + ReplyStore TTL/刷新。
7. TASK-012：继续观察；暴露 `/channels` 前实施。

## 16. 生产沙箱可靠性与执行吞吐

### 16.1 事故证据与范围

- 北京时间 2026-12-08 22:30:47.545，[生产事故记录](production-bwrap-fork-incident.md)中的首次启动失败定位到节点 `xos-539d890a`、Runtime Pod `muad-agent-runtime-547946bb47-sng64`。Trace ID 为 `510c23d9-8101-47b0-9c68-7739e769bc62`，Run ID 为 `ebd90f4f-e7ce-4834-804e-77555c02ba09`。执行耗时 70 ms、退出码 1。重试保护随后发生在 22:30:49。以日志时间为准。
- 同一容器从事故前一直运行，容器、Pod 和各祖先 PID cgroup 的 `pids.events` 均为 `max 0`，唯一有限额的祖先当下占用 18,178 / 4,194,304。宿主真实 UID `10001` 事后采样有 1,022 个线程。旧记录中的 `ps -eLf -u 10001` 选中了全节点进程，真实 UID 计数以 `ps -L -U 10001 -o lwp=` 为准。
- 同一 Pod 串行执行同一 bwrap `/bin/true` 探针。继承无限额成功，施加 `RLIMIT_NPROC=1024` 后在创建 namespace 的 `clone()` 处得到 `EAGAIN`。原事故的 bwrap 报错出现在下一阶段的 `fork()`。对照支持 UID 限额触顶的高置信度归因，事故当秒的 UID 线程数缺少历史样本。
- 本轮复用现有 Run/Task 执行槽。沙箱独立并发闸门、单沙箱进程树硬内存配额、Redis 候选队列、工作区增量计量暂缓。业务 Skill 路径、同步/异步选择、临时文件用法留待统一约束。现有审计范围与原条件项沿用 §2。
- 沙箱修复顺序为 TASK-013 → TASK-014 → TASK-015。当前生产 kubelet `podPidsLimit=-1` 且不能修改，因此 TASK-015 采用 **4096 + `SANDBOX_MAX_PROCESSES` 配置**，保留 `RLIMIT_NPROC`；Pod PID 限额作为后续可选硬化，不作为本次发布前置。

### 16.2 PID 限额和 tmpfs

1. **Pod PID 限额作为后续硬化，不作为本轮前置。** kubelet `podPidsLimit` 是更完整的 Pod 进程预算，但当前全部节点为 `-1`，生产不能修改。TASK-015 不依赖它；后续具备节点配置窗口时，再按服务常驻线程、真实沙箱进程树峰值和运维余量定额，并用隔离 Pod 验证 `pids.events` 拒绝。
2. **保留 `RLIMIT_NPROC`，把默认值从 1024 调整为 4096，并接入 `SANDBOX_MAX_PROCESSES` 配置。** 当前事故 Pod 的 UID 10001 为 1,022 线程，1024 只差 2 个余量；4096 给当前 8 节点和未来缩到 3 节点留出余量。`RLIMIT_NPROC` 仍按真实 UID 统计，不是单沙箱进程树配额；CPU、最大文件、文件描述符沿用现有策略并标明定义来源。`RLIMIT_AS` 保持未设置，Pod 内存 cgroup 继续承担总量兜底。
3. **在共享 bwrap 装配读取 `SharedSettings.sandbox_tmpfs_bytes`。** 把同一个生效值传到 bwrap 的 `--size`，统一 Runtime、Worker、草稿和工作区入口。更新 Python 默认和 `.env.example`，标称默认 **16 MiB**。清点生产 profile 是否仍显式覆盖为 64 MiB。单测断言默认值和自定义值都进入 argv。灰度跑代表性大文件输出，核对 tmpfs 用量、inode、`ENOSPC` 以及既有产物字节和下载。

代码落点为 `packages/common/src/muad_common/settings.py` 和 `packages/agent-core/src/muad_agent_core/sandbox/{spec,factory,runner,bwrap}.py`。节点侧证据记录实际配置、Pod 父级 `pids.max` 和灰度观察窗口。4096 是当前过渡值，不是最终 Pod 进程预算；如果未来 3 节点实测 UID 线程数 + Skill 进程峰值接近 4096，再评估 8192 或 Pod 级限额。

### 16.3 启动事实、重试与诊断

**验证结论。** 生产同版镜像 `python-node:3.12.13-node24-bwrap-20261106` 内的 bwrap 为 **0.13.1**。实测 `--json-status-fd`：

- 正常执行：先写 `child-pid` + namespaces，结束时写 `exit-code`；
- namespace clone 失败：status 为空；
- 内部 fork 失败、exec 失败、超时、取消：都只写 `child-pid` + namespaces，**没有 `exit-code`**，彼此无法区分。

bwrap 源码内部的 `setup_finished_pipe` 能区分 exec 前/后，但 0.13.1 不把这部分写进公开 status。因此本轮**不使用 `--json-status-fd`，不构建基础镜像，也不加 entry wrapper**；纯内网部署不为诊断引入额外进程层。

**最小判定。**

| 宿主确认的事实 | `execution_started` | 对外处理 |
| --- | --- | --- |
| 父进程 `create_subprocess_exec` 失败，bwrap 都未起来 | `False` | `SANDBOX_START_FAILED`，`reason=spawn` |
| bwrap 非零退出且自身 stderr 以 `bwrap:` 开头 | `None` | 普通失败；记 warning `sandbox_start_unconfirmed`，不改重试判定 |
| 已正常结束、普通脚本失败、超时或取消 | 按现有结果规则 | 沿用现有执行、业务结果和副作用规则 |

`clone`、内部 `fork`、`exec`、超时和取消无法从现有公开信号区分，统一保持未知。未知状态沿用既有重试保护，不授予“未启动”许可。stdout、stderr 和退出码只作诊断佐证；脚本自己打印 `bwrap:` 只会产生一条可能误报的 warning，不影响执行事实或重试判定。

**观测。** 本轮不新增 `sandbox_start_failed_total`，也不扩展审计字段或诊断 JSON。`sandbox_start_unconfirmed` warning 带受限长度的 stderr 首行和退出码；`trace_id`、`run_id`/`task_id`、`tool_call_id` 由现有日志上下文携带。Runtime/Worker 的现有工具结果仍保留 stderr 证据。后续若需要独立指标或审计列，再单独加；不以猜测 bwrap 阶段为前置。

### 16.4 Worker 槽位释放后立即补位

- **现状。** `TaskSlotSupervisor._finished()` 移除本地任务。`WorkerService.run_forever()` 在本轮未领到任务时等待 Redis `muad:task:wakeup` 或下个轮询周期。提交事件会触发 Redis 通知，已入库的积压不会因为本地槽位释放而再发通知。
- **改法。** 任务完成、失败或取消，且现有监督片段已收尾并实际释放槽位后，设置本地唤醒信号。领取循环同时等待本地信号、已有 Redis 通知或现有轮询兜底。本地信号允许多个释放合并，先消费既有信号再尝试领取，本轮检查期间新到的信号保留至下一轮。满槽或暂无可领任务时进入等待，关闭时取消等待并沿用现有收尾。
- **正确性。** 只改变何时再次调用现有 PG 领取，保留顺序、租户范围、取消和期限检查、等待续接、锁序与租约 CAS。Redis 继续传递唤醒通知，PG 持有任务状态。验证一批任务提交完成后停止发 Redis 通知，持续积压期间每次释放都能继续补位。附测 Redis 中断、通知重复、关闭竞态，以及两个 Worker 争同一任务。
- **收益与边界。** 测量「仍有可领积压时槽空闲的时间」、领取到执行的时间和每秒完成数。如果改后仍存在空槽且 PG 领取耗时高，再用执行计划核对候选扫描与锁争用。Redis 候选队列留待该证据出现后另议。

### 16.5 队列深度移出领取热路径

- `TaskClaimer.claim_one()` 当前每次先执行 `_claimable_depth()` 再选候选。将深度读到独立的周期观察路径，复用 Worker 现有监测循环的节拍和 PG 时钟。领取数据库事务只执行必要的候选、复检、状态和事件操作。
- 复用 `_claimable_conditions()` 和 `_slot_available()` 的业务谓词，并保留 `task_queue_depth` 的跨 Pod 采样口径、指标名及现有 HPA 适配。启动后尽快取得首份样本，PG 读取失败记录独立告警，保留上次成功值并让样本过期可见。监测失败与任务领取独立。
- 验证命令计数证明 `claim_one()` 无队列深度查询，周期采样仍覆盖过期、取消、外部等待、调度槽位等筛选。对照副本数与 HPA 的采样/扩缩节奏，记录观测滞后。

### 16.6 共享 PVC 产物登记

**数据流。** Runtime 与 Worker 在现有 Helm 中均挂载工作区及产物两块 RWX PVC。Skill 将产物写到自己的 `SKILL_OUTPUT_DIR`，Worker 提交登记元数据，Runtime 从 workspace PVC 安全读取一次，在产物 PVC 中发布不可变文件并返回现有附件引用。HTTP 不传该文件正文。MCP、Agentic 输出工具等只持有字节的现有调用仍经原有上传接口，两者共用归属、版本和发布原语。

1. **接口与身份。** 增加明确的内部工作区文件登记操作。请求包括 Task 执行 ID、规范化的相对输出名、当前执行凭据（现有 attempt/lease epoch）和必要的媒体类型、版本及幂等元数据。禁止绝对路径、外部指定的 `storage_key` 和业务提供的宿主根路径。服务间鉴权沿用 Internal Service 门禁。Runtime 从 PG 的可信 Task 行推导 tenant、actor、agent 和该次 output 根，使用现有 workspace 布局。
2. **文件边界。** 与 §4.1 路径安全共用原语。对可信根以下每一级做无符号链接打开，拒绝越界、非常规文件、根或子路径被替换。通过已打开的文件描述符读取和校验，避免先校验路径再用路径重开。在产物 PVC 按块写入独占临时文件，同时按实际字节计算 size/checksum 和执行现有上限。调用方摘要只用于对照。该路径完成一次受控的跨 PVC 复制，产物字节不与可变 workspace 共用 inode。
3. **发布与重放。** 大文件复制阶段不持有 PG 事务或产物标识锁。提交阶段在短事务内锁定 Task 行，用 PG 时间复检 attempt、lease epoch、期限和取消状态，再取现有逻辑文件/版本锁。涉及同一批锁的路径统一按 Task → 产物顺序。按同 attempt、同 purpose、同路径的原有语义比对内容摘要，重放返回同一个附件，冲突显式失败。使用产物 PVC 内的原子不覆盖发布，落库成功后才返回可下载引用。取消、回收或身份失效后，只能解析已经提交的版本，不能再次发布。Worker 在登记响应后按现有顺序完成结算与释放 workspace 租约。
4. **回滚与清理。** 超限、摘要不符、复制失败或明确事务回滚时清理本次临时文件及本次占有的未引用发布字节。提交结果未知时先核对已提交版本再做清理。进程退出留下的暂存文件按受控前缀和宽限期收敛，清理前校验无活跃登记或版本引用，沿用现有维护轮询。失败沿用现有产物登记诊断和 Task 结果控制，交付仅引用已提交的有效产物。
5. **部署与兼容。** 先发布支持登记操作的 Runtime，再发布使用元数据登记的 Worker。回滚先回 Worker，再回 Runtime。已有产物的 storage key、附件 ID、版本、授权和下载契约保持一致。需要候选节点同时具备两块 PVC 的挂载与权限，使用现有 PVC 布局，无需迁移旧数据。

正常输出、并发登记、超限、断开重试、租约被回收、路径替换、部分复制失败、提交结果不明确和 workspace 清理后仍可下载都要有覆盖。验证 Worker 请求只含元数据，Runtime 内存峰值随受控缓冲而非报告体积增长，并分别记录工作区读取、产物写盘和短事务耗时。

### 16.7 验收、混部验证与上线顺序

| 验收项 | 建议复用的测试或验收入口 | 合格证据 |
| --- | --- | --- |
| 16 MiB 与进程上限 | `tests/agent_core/test_sandbox_runner.py`、`tests/agent_core/test_sandboxed_skill_executor.py`，生产同版镜像的隔离验证 | 默认和覆盖值均进入 bwrap argv。`RLIMIT_NPROC` 默认 4096、可配置，事故 Pod 的 1,022 UID 线程下 bwrap 可启动；代表性大产物可交付。Pod PID 限额只作为后续可选硬化 |
| 启动判定与失败可定位 | `tests/agent_core/test_sandbox_runner.py`、`tests/agent_core/test_sandboxed_skill_executor.py` | 父进程 spawn 失败有结构化码；bwrap 自身 fork/clone/namespace 前置失败按未启动处理并授予安全重试；其他 `bwrap:` 失败保持 `sandbox_start_unconfirmed` warning，不授予重试 |
| 槽位补位与周期采样 | `tests/agent_worker/test_capacity_webchat_worker_slots.py`、`tests/agent_worker/test_scheduled_v2_claim.py`、`tests/agent_worker/test_worker_metrics.py` | 无新 Redis 通知时继续补位；无重复领取；取消、超期和续接照常；领取热路径 SQL 数下降，指标仍可扩缩容 |
| PVC 登记与产物交付 | `tests/agent_runtime/test_scheduled_v2_task_artifacts.py`、`tests/agent_runtime/test_webchat_task_artifact_delivery.py` 与 Worker 登记测试 | 元数据请求、同版本重放、失败与取消收尾、隔离、回滚及附件下载通过 |

- **上线顺序。** 先灰度 16 MiB、启动诊断和 `RLIMIT_NPROC=4096` 配置；Pod PID 限额作为后续可选硬化，不阻塞本轮。槽位补位和周期采样可独立验证。共享 PVC 登记以 §4.1 的文件边界为前置，按 Runtime 再 Worker 的顺序发布。
- **同机对照。** 在同一混部节点、相同旧服务负载、同样的 Runtime/Worker 副本和任务槽位下，使用同一报告样本做改前改后对照。记录队列有积压时槽位空档、领取 P95 与 PG 查询量、槽位完整占用时长、共享盘 I/O、CPU/内存/PID 峰值、每秒实际交付份数，以及旧服务延迟与错误率。单独拆分 MSSP、渲染、产物登记和工作区计量耗时。
- **容量口径。** 用现有容量驱动验证 500 用户持续交互叠加 300 份报告突发提交的压力模型，同时报告聊天首帧、报告受理、排队与实际交付。300 份在 120 秒内全部完成对应 2.5 份/秒，仅用于换算，报告时延门槛需结合实测确定。分别记录受控探针和真实上游额度，保留实际副本数、配置和旧服务负载，按实测余量估算节点需求。浏览器与真实交付场景按项目规则人工核验。

### 16.8 沙箱启动失败的安全重试

**事实。** 父进程 spawn 失败已有 `SandboxStartFailed`；bwrap 自身在创建/派生命令前失败（如 `Can't fork for pid`、clone/namespace 创建失败）由 `BwrapRunner` 标记 `start_failed`。两者都表示命令没有进入执行阶段，`execution_started=false`，可以安全重试。其他 `bwrap:` stderr 仍只记 `sandbox_start_unconfirmed` warning，不改变未启动事实。

**裁决。**

- 模型宿主：Runtime `execute(target=skill)` 与 Worker 内 Agentic tool 把原始 stderr、`output_notice=SANDBOX_START_FAILED`、`retryable=true`、`retry_disposition=ALLOW` 交给模型；不自动重发，模型结合失败信息决定是否重试。同参数写重试门禁不拦。
- 非模型宿主：Worker scheduled/async Skill 的 `classify_failure` 在看到 `execution_started=false` 时先于冻结 `retry_safety` 判为可重试，使用既有 `max_attempts`/退避；普通执行后失败仍按冻结 `retry_safety` 分流，`NON_RETRYABLE` 仍落 `TASK_RESULT_UNVERIFIED`。
- 观测：`BwrapRunner` 记录 `sandbox_start_failed` warning；工具审计和执行结果保留 `retryable`/`retry_disposition` 与 `output_notice`，第一次失败不静默。

**边界与风险。** 窄模式命中是启发式：Skill 自己打印同样文本再非零退出会被误判为未启动，自动重试可能重复外部副作用；父进程 spawn 失败没有这个风险。零误判只能依赖 wrapper/status FD，本轮不引入。只对确认未启动的失败放宽；已进入命令后的失败、超时、取消仍保持原来的未知/安全性判定。

**影响面。** 只涉及 Skill 执行路径；workspace shell、MCP、draft、产物登记和投递保持不变。工作区输出登记仍要求任务处于 RUNNING/有效租约，不作为本节的启动事实来源。
