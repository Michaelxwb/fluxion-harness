# 审计修复设计（2026-12-06）

状态：设计稿，待评审。本文只描述设计与验收口径，不修改代码。  
日期：2026-12-06。  
代码基线：`aa8ed42f`。工作区存在其他未提交改动，本设计不修改这些文件。

## 1. 背景与目标

2026-12-06 对全仓做了一次安全、正确性与容量审计，确认了 20 个主要问题，另有认证专项扫描的补充发现。用户已逐项确认范围：大部分修复，少数接受风险，一个条件项。

本设计的目标：

- 修掉会导致越权、凭据泄漏、数据丢失、Run/Task 卡死、重复投递、错误触发的缺陷；
- 不改变正常 Skill 和正常用户的使用方式；
- 不新增部署单元、不新增依赖、不新增数据表、不做兼容性双写；
- 所有“失败”显式可见：错误码、指标、日志至少有一处，不静默吞掉。

假设负载与审计报告一致：约 1,000 个 WebChat 并发用户，Console 1 Pod、Gateway 2 副本、Runtime 8、Worker 4；单个 WeCom bot 服务 1,000 个私聊；任务结果可能带附件。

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
| 15 | webhook 路由是否在内网之外可达 | 对外则修；只在内网且未暴露可暂缓 |

## 3. 总体原则

1. **最小修改**：不新增层、不新增服务、不新增依赖；优先删除重复逻辑和重复检查。
2. **默认拒绝**：安全边界上的缺失值、未知值、空集合一律按拒绝处理。
3. **失败可见**：新增的降级/拒绝路径必须有错误码、指标或 warning 日志之一。
4. **时钟唯一**：业务期限、租约、排队到期一律使用 PostgreSQL `now()`；宿主时钟只用于计时、退避和展示。
5. **租户谓词**：所有读写都带 `tenant_id`；不信任客户端可改写的 `X-Tenant-Id`。
6. **上下文有界**：进入模型 prompt 的内容必须有字节上限；大文件用索引、分页、搜索，不整包塞入。

## 4. A 批：安全

### 4.1 Skill 输出目录 symlink 逃逸（编号 1）

**现状**

- `collect_outputs` 先 `root.resolve(strict=True)`，再 `os.walk`。
- `_register_outputs` 也先 `(workspace / "outputs" / execution_id).resolve()`，再按相对路径读文件。
- 输出目录在 Skill 的 `/workspace` 内，Skill 有读写权限。

**问题**

Skill 可以把 `SKILL_OUTPUT_DIR` 换成指向宿主机路径的 symlink。沙箱退出后，宿主进程按真实路径遍历，把 `/var/run/secrets/...` 或别的租户 workspace 登记为 Skill 输出并上传。

**设计**

1. 在共享的 `collect_outputs` 增加 `workspace_root` 参数；生产调用必须传入。
2. 新增 `assert_no_symlink_chain(workspace_root, output_dir)`：
   - 从 `workspace_root` 开始，对每一级使用 `os.lstat`；
   - 任何一级是 symlink 即抛 `SKILL_OUTPUT_PATH_INVALID`；
   - `output_dir` 必须是 `workspace_root/outputs/<execution_id>` 的规范形状。
3. 通过检查后再 `resolve(strict=True)` 并遍历；遍历本身继续 `followlinks=False`，继续跳过 symlink 子项。
4. `_register_outputs` 复用同一个已校验根，不再自行 `resolve` 出一个新根。
5. 失败时：Run/Task 标记失败或输出登记失败；写 warning + 指标 `skill_output_path_invalid_total`；不登记任何 artifact。

**接口与错误码**

- 新增工具/任务错误码 `SKILL_OUTPUT_PATH_INVALID`；若该错误会进入 API 响应，再在 `config/api-messages.yaml` 登记文案，避免前端出现未知 code。
- 不新增 HTTP 状态；按现有工具错误映射。

**测试**

- 在临时 workspace 创建 `outputs/<id>`，替换为指向含 secret 文件的目录的 symlink；调用 `collect_outputs` 断言抛错且没有 `OutputFile`。
- 正常目录仍能登记文件。
- 子目录里放 symlink 仍被跳过（现有行为不回归）。

### 4.2 Skill 草稿目录 symlink 写入（编号 2）

**现状**

- 草稿落在 `workspace_root/{tenant}/{user}/{agent}/skill-drafts/{key}`，与 Skill 的 `/workspace` 共用同一个 RWX 卷。
- `_safe_target` 检查 `relative` 的每一段，但没有检查 `base`；`ensure` 只检查最终目录。
- 写入发生在检查之后，存在检查与使用之间的窗口。

**问题**

Skill 可以把 `skill-drafts/<key>` 换成 symlink。Console 后续写草稿时，`base.resolve()` 跟随 symlink，写入落到草稿根目录之外，可能覆盖别的租户 workspace。

**设计**

1. `_safe_target` 先校验 `draft_dir` 及其每一级祖先不是 symlink（从 `workspace_root` 起 `lstat`），不通过即抛 `DRAFT_PATH_INVALID`。
2. 写文件使用 `os.open(path, O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW, 0o600)`；目录创建/遍历尽量使用 `dir_fd` + `O_DIRECTORY | O_NOFOLLOW`，避免“检查后替换”的窗口。
3. `ensure`、`_entries`、`export_zip`、`restore_zip` 共用同一套路径校验，不允许只有写路径检查。
4. 本次不改变卷布局；更强方案是把草稿移到只挂 Console 的独立卷，作为后续硬化项记录在风险中。

**接口与错误码**

- 复用 `DRAFT_PATH_INVALID`；不新增 code。

**测试**

- 把 `skill-drafts/<key>` 换成 symlink，断言 `ensure`/写文件失败，目标文件未变化。
- 正常草稿读写、导出 zip 不回归。

### 4.3 Internal Channel 三个端点缺少服务身份（编号 3）

**现状**

- `/internal/channel/resolve`、`/bind`、`/skills` 没有 `InternalServiceDep`。
- `/internal/channel/targets`、`/bots` 等已有。
- 租户来自 `X-Tenant-Id`；ingress 的 `/` 兜底会把 `/internal/*` 发给 Console。

**问题**

任何可达 Console 的调用方都能对任意租户读取绑定关系和 Skill 目录；`bind` 是未认证写路径，只受 12 位绑定码约束。

**设计**

1. 在三个 handler 增加 `internal_service: InternalServiceDep`，或把 `require_internal_service` 提到 router 级依赖。
2. 网关客户端已经发送 `X-Internal-Service`，不需要改调用方。
3. 补一条契约测试：不带 header → 403；带错误 token → 403；带正确 token → 现有行为。

**接口与错误码**

- 复用 `FORBIDDEN`；不新增 code。

**测试**

- 三个端点各一条无 header 测试；一条正确 token 测试。
- 现有 `tests/console_channel/*` 去掉全局 header 依赖后仍能显式传入。

### 4.4 空 `platforms` 获得全部平台会话（编号 4）

**现状**

- `SkillPlatformContext.scope` 默认 `AUTO`；只有 `platform_keys` 非空时才改成 `SELECTED`。
- `session-manager get-state` 不带平台时走 `list_platforms()` + `collect_batch(all keys)`，写入全部平台 cookie。
- 仓库现有 11 个 Skill 没有声明 `platforms`，需要逐个确认是否使用平台会话。

**问题**

没有声明 `platforms` 的 Skill 能拿到调用者所有平台的会话；这与导入提示“未声明 platforms 不会获得平台登录态”相反。对于授权给其他用户的 Skill，会收割每个调用者的凭据。

**设计**

先明确边界：**空 `platforms` 只表示“不要平台登录态”，不表示 Skill 不能执行。** `execute`、`workspace`、脚本、MCP 工具和普通文件读写都不依赖 `platforms`；只有 `session-manager` / 平台会话相关调用会受影响。

1. `SkillPlatformContext.__post_init__`：`platform_keys` 为空且 `scope=AUTO` 时，把 `scope` 设为 `NONE`。
2. `allowed_keys` / `resolve` 在 `NONE` 下直接返回 `PLATFORM_ACCESS_UNAVAILABLE`，不调用 `list_platforms`；这是**平台会话工具的错误**，不是 Skill 执行失败。
3. 显式 `legacy_mode` / 宿主 opt-in 才保留“发现全部”的行为；该 opt-in 不能由模型参数触发。
4. Draft shell、Runtime `execute(target=workspace)`、Worker agentic 路径统一从 Skill 声明构造 `platform_keys`；空声明不传 platform context，但执行装配照常进行。
5. 迁移只针对“未声明 `platforms` 且实际使用 `session-manager` / 平台会话”的 Skill：补上真实平台 key。**不使用平台会话的 Skill 不需要补**；仓库现有 11 个未声明 `platforms` 的 Skill 逐个确认即可，不能一概加 key。

**接口与错误码**

- 复用 `PLATFORM_ACCESS_UNAVAILABLE` / `PLATFORM_SESSION_REQUIRED`。
- 不新增 code。

**测试**

- 空 `platforms` 的 Skill **仍能正常执行** `execute` / `workspace`；调 `get-state` → `PLATFORM_ACCESS_UNAVAILABLE`。
- 不使用平台会话的空 `platforms` Skill 执行不受影响。
- 声明一个平台的 Skill 只拿到该平台；声明不存在/无权的平台返回明确错误。
- `legacy_mode` 显式开启时保持旧行为（仅测试/受控运维）。

### 4.5 WeCom SDK 日志脱敏（编号 5，不纳入）

用户决定不修：Connector 日志访问受控，当前接受 SDK debug 打印媒体 `url`/`aeskey` 的风险。本设计不修改 `LocalTimeSdkLogger`，也不新增脱敏测试。该风险记录在 §2.2 与 §11；如果未来日志访问面扩大，再按原方案处理。

### 4.6 内部服务 token 非常量时间比较（认证-2）

**现状**

- `require_service_identity` 使用 `token != expected`。
- `api-kit` 的同类原语已经使用 `hmac.compare_digest`。

**设计**

- 改为 `hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8"))`；缺失/空值先拒绝。
- 不改变调用方、不改变错误码。

**测试**

- 现有 accept/reject 测试；补错误 token、空 token、未配置 expected 的用例。

## 5. B 批：Run / Task 正确性

### 5.1 取消与 park 竞争（编号 6）

**现状**

- `_cancel` 对 `RUNNING` 只设置 `cancel_requested`，不直接终态。
- `try_wait` 在 `lock_execution` 后不检查 `cancel_requested`，直接把 Run 改成 `WAITING_TOOL` 并释放租约。
- `claim_continuation` 排除带 `cancel_requested` 的 Run；`expire_queued_runs` 只看 `CREATED`；reaper 只看 `RUNNING`。
- 因此 `WAITING_TOOL`/`WAITING_INPUT` 只能等绝对 deadline 收尾。

**设计**

1. 在 `try_wait` 的行锁之后检查 `run.cancel_requested`；有标记则调用统一的“取消终态”收尾：
   - 状态 `CANCELLED`，释放准入份额；
   - 写 `RUN_CANCELLED` 事件；
   - 返回一个明确的 `CANCELLED` 结果，让 runner 停止。
2. `locked_confirmation_execution`（Human Question / memory confirmation）同样检查。
3. 不改变 `claim_continuation` 的排除逻辑；它仍然是“已取消不再续跑”的第二道保险。
4. 复用现有取消最终化代码，不复制两套状态写入。

**接口与错误码**

- 不新增 code；使用现有 `CANCELLED` 状态与取消事件。

**测试**

- 在 checkpoint 之后、`try_wait` 之前设置 `cancel_requested`；断言 Run 终态 `CANCELLED`，不进入 `WAITING_TOOL`，会话不被占用。
- Human Question suspend 同样覆盖。

### 5.2 平台设置故障耗尽 outbox 重试（编号 7）

**现状**

- `message_outbox._claim` 每次领取都把 `attempts` 加一。
- 设置读取失败时 `_platform_for` 返回 `None`，`_schedule_retry` 只把 `next_attempt_at` 推后 30 秒，不退还 attempts。
- `attempts > delivery_max_attempts` 时 `_mark_failed`，并且旧的 `TaskDelivery` 行已被 outbox 取消，没有兜底。

**设计**

1. 明确区分“配置不可用”和“投递失败”：`SETTINGS_UNAVAILABLE` 不消耗投递 attempts。
2. 领取时记录本次 `claim_attempts`；`_schedule_retry` 在 settings 错误下用 CAS 把 `attempts` 恢复到领取前的值，并设置 `next_attempt_at`。
3. 新增独立计数/指标 `message_outbox_settings_failures`（按 tenant/连续次数）；连续失败超过阈值时 warning/告警，但不把消息判死。
4. 设置恢复后按正常重试继续投递；旧的 `TaskDelivery` 取消逻辑不变。
5. 如果未来需要“设置长期不可用也要可见失败”，再加独立的 `settings_failures` 列；本次不新增迁移。

**接口与错误码**

- 复用 `CODE_SETTINGS_UNAVAILABLE`；不新增 API code。

**测试**

- 设置连续失败 10 次：`attempts` 不增长；设置恢复后成功投递。
- 真正的发送失败仍按原预算消耗 attempts。

### 5.3 迟到结果物化泄漏文件（编号 8）

**现状**

- `materialize_late_results` 先 `_prepare` 写文件，再 `_commit_late`。
- 两个副本并发时，赢家提交；输家的 `_commit_late` 看到行已物化，返回 0，不抛异常。
- 只有 `except` 分支会 `discard_prepared`，返回 0 的路径不会。

**设计**

1. `materialize_late_results` 使用 `committed = False`：
   - `_prepare` 后调用 `_commit_late`；
   - 返回 0 或抛异常时，在 `finally` 中 `discard_prepared`；
   - 返回 >0 时保留文件。
2. 对 soft-deleted conversation / missing run 的 0 返回同样处理。
3. 增加 warning + 指标 `background_result_late_discarded_total`，让泄漏/丢弃可见。

**接口与错误码**

- 不新增 code。

**测试**

- 两个并发 `materialize_late_results`；断言只有一个提交，输家不留下文件。
- soft-deleted 会话路径同样不留下文件。

### 5.4 嵌套 BATCH 父任务不结算（编号 9）

**现状**

- `batch_fanin._cas_parent` 写完父任务终态后直接返回，没有调用 `settle_child`。
- 其他终态写入方（worker、human timeout、schedule lifecycle）都会调用。
- 没有地方禁止 BATCH 子任务再返回 batch plan。

**设计**

1. `_cas_parent` 在 `write_terminal` 成功后调用 `await settle_child(session, parent, moment)`；对根任务是 no-op。
2. 递归向上传播；`settle_child` 内部的 `_cas_parent` 也会继续调用，直到根或非 BATCH。
3. 保留现有“父任务终态不再聚合”的短路，避免重复。

**接口与错误码**

- 不新增 code。

**测试**

- 外层 BATCH P → 子 C1 自身 fan-out → 所有孙任务完成；断言 P 最终 COMPLETED，不停在 `WAITING_EXTERNAL`。
- 单层 BATCH 不回归。

### 5.5 混合消息文字丢失（编号 10）

**现状**

- `_merge` 使用 `primary.frame.text`；`primary()` 只优先 `FRAME_TEXT`。
- 混合消息（文字 + 图片）在 connector 侧是 `FRAME_MEDIA`；它的文字不会进入合并事件。
- `register` 只在“新帧是 FRAME_TEXT 且批次已有文字”时 flush；媒体帧带文字不会触发。

**设计**

1. `_merge` 把批次内所有成员的非空 `text` 按插入顺序拼接（用换行分隔），不再只取 primary。
2. `primary` 仍用于 route/metadata，不改变来源语义。
3. 保持现有“第二条文字消息触发 flush”的行为；媒体帧带文字时也可以选择 flush，但拼接是更小的改动。
4. 对纯媒体、纯文字、文字+媒体、多条媒体四种组合补测试。

**接口与错误码**

- 不新增 code。

**测试**

- 先发“hello”，再发“look at this”+图片；断言合并事件的 `text` 同时包含两段，媒体引用完整。

### 5.6 DST gap 跳过下一个真实触发点（编号 11）

**现状**

- `_next_fireable` 遇到 GAP 时 `cursor = slot.utc`。
- GAP 的 UTC 对应“跳变后的本地时刻”（纽约 02:00 → 03:00），下一次 `next_slot` 从 03:00 开始，直接返回 04:00。
- 复现：纽约 2026-03-08 每小时 cron，01:00 之后是 04:00，03:00 永不触发。

**设计**

1. `_next_fireable` 改为本地壁钟游标：
   - 从 `after.astimezone(rule.timezone).replace(tzinfo=None)` 开始；
   - 用 `_next_local(rule, cursor_local)` 逐槽前进；
   - GAP 时 `cursor_local = slot.local`，继续；
   - NORMAL/FOLD 时返回 `slot.utc`。
2. `_walk` 同样用本地游标，避免 misfire 聚合时重复跳过。
3. `slot_for_pointer` 保持不变：已有 `next_fire_at` 是 UTC 指针，还原后仍按本地槽判定。
4. `occurrence_count` 的 gap 计数与 `slots_consumed` 用同一个游标循环，确保 `max_occurrences` 不偏移。

**接口与错误码**

- 不新增 code。

**测试**

- 纽约 2026-03-08 每小时：01:00 → 03:00 → 04:00。
- `0 2,3 * * *`：03:00 必须触发。
- `* * * * *` 在 gap 窗口的 `occurrence_count` 正确。

### 5.7 到期积压被误判 MISFIRE（编号 12）

**现状**

- `run_due` 每个 tick 取一个 `moment`，最多处理 `scheduler_batch_size` 条，然后 sleep。
- 下一 tick 用新的 `moment`；当 09:00 的积压超过 `misfire_grace_sec` 时，尾部被标成 `SKIPPED(MISFIRE)`。
- 每条 due schedule 还会做一次 settings 读取和 admission，成本不低。

**设计**

1. 一个 tick 内固定 `moment`，持续 drain 直到没有 due；不要每 100 条换新 `moment`。
2. 用一个时间预算（小于 `misfire_grace_sec`）在极端积压时让出，但下一 tick 仍在 grace 内；正常情况下 1,000 条在一个 tick 内完成。
3. 本轮按 tenant 缓存 `TaskSettings`，避免每条 due schedule 重复读平台设置；缓存只活一个 tick。
4. 保留单条失败不影响同轮其他 schedule 的语义。
5. 如果未来积压超过一个 grace 窗口，再考虑持久化 `due_since`；本次不新增列。

**接口与错误码**

- 不新增 code；现有 `SKIPPED(MISFIRE)` 保留给真正错过的场景。

**测试**

- 1,000 条 09:00 due + 慢 settings/admission；断言全部产生 Fire，没有 MISFIRE。
- 单条失败仍不影响其他条。

### 5.8 投递监督器中途取消批次（编号 14）

**现状**

- `delivery.run_forever` / `message_outbox.run_forever` 每个 tick 连续处理 `delivery_batch_size` 条，整批结束才 `record_loop_tick`。
- `network_stale_sec` 只覆盖一次网络调用（约 50 秒）；20 条慢调用可能 200 秒，监督器会取消正在发送的循环。
- attempt 已经提交，消息可能已经到 Connector，重试会重复或失败。

**设计**

1. 每完成一条投递就 `record_loop_tick`，让监督器看到循环仍在推进；整批结束再记录一次也可以。
2. `stale_after_sec` 至少覆盖“单次调用预算”，不作为整批预算；如果保留整批语义，就设成 `batch_size × 单次预算`。
3. 不改变发送串行/并发的现有语义；本次只修监督器误判。
4. 对 `delivery` 和 `message_outbox` 两条循环同时生效。

**接口与错误码**

- 不新增 code。

**测试**

- 20 条慢投递（每条接近单次预算）；断言监督器不取消，没有重复发送/失败记录。

### 5.9 late materialization 与 event batcher 锁序相反（编号 16）

**现状**

- `_commit_late` 先 `SELECT Run FOR UPDATE`，再 `EventWriter.append` 更新 Conversation（隐式锁 Conversation）。
- `event_batcher` 先按 conversation 排序 `FOR UPDATE`，再锁 Run。
- 并发时可能死锁；batcher 成为牺牲者时整批 Run 失败。

**设计**

1. `_commit_late` 改用 `lock_run_source(session, tenant, run)`，固定 Conversation → Run 的顺序；与 `lock_execution`、其他 event writer 一致。
2. 不新增锁、不改变事务边界；只是改变获取顺序。
3. 如果 `_commit_late` 不需要 Conversation 锁，也可以在释放 Run 锁后再 append；但 `lock_run_source` 更简单、与现有代码一致。

**接口与错误码**

- 不新增 code。

**测试**

- 并发终态事件 + late result；断言无死锁、批内其他 Run 不失败。
- 单条 late result 正常物化。

### 5.10 租约/迟到判定使用宿主时钟（编号 17）

**现状**

- `materialization._read_batch` / `_commit` 把 `datetime.now(UTC)` 传给 `ensure_execution` / `lock_execution`。
- `tool_result_receipts._is_late` 用 `datetime.now(UTC)` 和 `run.deadline_at` 比较。
- 项目规则是 PostgreSQL `now()`；宿主时钟偏差会把及时结果判成迟到，Run 不唤醒。

**设计**

1. 在这些路径使用现有 `database_now(session)`（`statement_timestamp()`），每个事务/批次取一次，传给批内所有判定。
2. `_is_late` 增加 `now` 参数，由调用方传入 DB 时钟；不要在函数内部再取一次。
3. 不读取平台设置，不使用设置页的时区/语言；时区只服务 schedule 本地槽和展示。
4. 如果某个事务已经取了 `now`，复用同一个值，避免重复 SQL。

**接口与错误码**

- 不新增 code。

**测试**

- 模拟宿主时钟快/慢；断言迟到判定以 DB 时钟为准。
- 正常时钟下行为不回归。

### 5.11 达到重试上限的投递永久 PENDING（编号 18）

**现状**

- `message_delivery_due_statement` 只选 `attempt_count < max_attempts`。
- 最后一次尝试后如果仍是 `PENDING`（例如 Gateway 一直返回占位结果），没有查询会领取，也没有路径标 `FAILED`。

**设计**

1. `claim_due` 在选候选前，先结算“耗尽的 PENDING”：
   - `status=PENDING`、`attempt_count >= max_attempts`、`lease_until IS NULL` 或已过期；
   - 更新为 `FAILED`，`last_error_code=DELIVERY_ATTEMPTS_EXHAUSTED`；
   - 记录指标/日志。
2. `TaskDelivery` 的 `_settle_stranded` 同样去掉“必须有 lease”的限制：耗尽的 PENDING 无论有没有 lease 都要终态；没有 lease 的用 `DELIVERY_ATTEMPTS_EXHAUSTED`，有 lease 的保留 `DELIVERY_ATTEMPT_ABANDONED`。
3. 不新增列。

**接口与错误码**

- 复用 `DELIVERY_ATTEMPTS_EXHAUSTED` / `DELIVERY_ATTEMPT_ABANDONED`。

**测试**

- 行到上限且无 lease → `FAILED`，不再永久 PENDING。
- 有 lease 的崩溃预留仍按原逻辑结算。

### 5.12 长 Run 丢失 WeCom 回复目标（编号 19）

**现状**

- `ReplyStore` 的 message target TTL 是 300 秒。
- 超过 5 分钟的 Run，终端命令找不到 target，退回 `send_active`，最终答案变成新消息；原 stream 不 finish。

**设计**

1. `ReplyStore` TTL 至少覆盖最大 run/task 期限，并留一点余量；用现有 settings 的 run/task deadline 计算，不新增独立配置（或新增一个 `reply_target_ttl_sec`，默认等于最大 run 窗口）。
2. 每次使用 target 发送 delta/terminal 时刷新 TTL；长 Run 不会因为闲置而过期。
3. 如果 target 已经丢失，仍保留 `send_active` 兜底，但要显式记录 `REPLY_REF_EXPIRED` 指标，并尝试 finish 原 stream（如果还能定位）。
4. 不改变 WebChat 的回复目标语义。

**接口与错误码**

- 复用 `REPLY_REF_EXPIRED`；不新增 API code。

**测试**

- 6 分钟长 Run：最终答案复用同一回复目标，原 stream 被 finish；没有新气泡或卡住的流。

## 6. C 批：Skill 上下文（编号 20）

### 6.1 包大小与上下文大小分离

- Skill 包大小限制不变：zip 50 MB、解压后 200 MB。
- 本次限制的是“一次进入模型上下文的内容”，不是包大小。
- `scripts/`、`assets/` 不读进 prompt；沙箱执行时脚本自己读。
- `SKILL.md` 是每轮 instructions，必须有上限。
- `references/` 是可选资料，用索引 + 分页 + 搜索。

### 6.2 共享上限

在 `muad_skill_sdk`（或 `muad_contracts`）定义并导出：

- `MAX_INSTRUCTION_BYTES`：`SKILL.md` 硬安全上限，**默认 1 MiB，可配置**；具体值按生产最大 `SKILL.md` 实测设定。
- `WARN_INSTRUCTION_BYTES`：告警线，默认 **64 KiB**；超过只 warning，不阻断。
- `MAX_RESOURCE_BYTES`：单次 resource 读取上限，复用 Runtime 现有的 256 KiB。
- `RESOURCE_PAGE_BYTES`：默认页大小，建议 64 KiB。

为什么不再拍 64 KiB：仓库样本最大只有 14 KiB，不能代表生产。生产如果本来就有几百 KB 的 `SKILL.md`，64 KiB 会直接挡掉现有 Skill。硬上限的作用是防 OOM 和防 10 MB 级异常，不是强迫现有 Skill 重写；因此默认给 1 MiB 的安全网，64 KiB 只做告警。生产实测后，把硬上限设为 `max(实测最大 × 2, 256 KiB)`，并保持 64 KiB 告警，再逐步把长知识迁到 `references/`。

Console 导入、Runtime、Worker 共用这几个常量，不各自复制。

### 6.3 `load_skill` 返回资源索引

`load_skill` 输出增加 `resources`：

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

- 索引来源：导入时写入 artifact `manifest_json.resource_index`，或 legacy artifact 首次加载时生成。
- 生成索引只读每个文件的前 4 KiB 和 Markdown 标题，不读整份 10 MB。
- 最多 100 个条目、总 preview 32 KiB；超出时 `resource_index_truncated=true`。
- 二进制文件只列 `path`/`size`/`kind`，不读内容。
- 现有 Skill 没有 `resource_index` 时，至少列出文件路径和大小；不阻塞。

### 6.4 `read_skill_resource` 分页

新增可选参数：

- `offset_line`：0-based 行号，默认 0。
- `limit_lines`：默认 200，最大 2000。

返回：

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

- 小文件（总行数 ≤ limit）一次返回全文，`truncated=false`，行为与现在一致。
- 按行读取，避免 UTF-8 多字节被截断；流式逐行，不把整份文件读进内存。
- 文件不存在/越界仍返回 `SKILL_RESOURCE_NOT_FOUND`；参数非法返回 `COMMON_VALIDATION_ERROR` 或 `SKILL_RESOURCE_ARGUMENT_INVALID`。

### 6.5 `search_skill_resource` 搜索

新增工具：

- 输入：`skill_key`、`path`、`query`、可选 `max_hits`（默认 20，最大 50）、`context_lines`（默认 2）。
- 语义：大小写不敏感的**字面量**子串搜索；不启用正则，避免 ReDoS。
- 返回：`matches: [{line, text}]`、`truncated`（是否因 max_hits 截断）、`total_lines`。
- 实现：逐行扫描，命中即收集；不整包读入内存。

工具描述要明确告诉模型：先用 `load_skill` 看 `resources`，不确定内容时用 `search_skill_resource`，再按 `offset_line` 读需要的页。

### 6.6 `SKILL.md` 上限与历史兼容

- `SkillPackage.load` 增加 `max_instruction_bytes`（默认 1 MiB，可配置），读取 `cap+1`；超过时返回 `instructions_truncated=true` 和前缀（或抛 `SkillInstructionsTooLarge`，由调用方决定）。
- 新导入：`skill_validator` 检查 `instructions_truncated`；超过硬安全上限直接 `SKILL_PACKAGE_INVALID`，提示把细节移到 `references/`；超过 **64 KiB** 只 warning，不阻断。
- 历史 artifact：Runtime/Worker 返回前缀 + `instructions_truncated=true` + warning/指标，不 OOM；作者需要拆分后才能恢复完整 instructions。
- 生产发布前先统计现网 `SKILL.md` 的最大值和 P95；硬上限取 `max(实测最大 × 2, 256 KiB)`，确保现有 Skill 不被挡。仓库样本最大 14 KB，不代表生产。

### 6.7 可选 `always_load`

如果某个 Skill 有必须每轮看到的小段规则，可在 manifest 声明 `always_load`（文件 + 行范围），导入时校验总预算；`load_skill` 把这些片段并入 instructions。不是本次必需项，先留接口，不做大而全的 RAG。

### 6.8 测试

- 小 Skill：`load_skill` 输出与现在一致（多一个 `resources` 字段）；`read_skill_resource` 不带分页参数时返回全文。
- 10 MB reference：`load_skill` 在有限时间内返回索引；`search_skill_resource` 找到关键词；`read_skill_resource` 分页读到完整内容；内存不随文件大小线性增长。
- 超大 `SKILL.md`：新导入拒绝；历史只返回前缀 + `truncated=true`。
- 二进制 asset 不被当文本读。
- 索引条目/预览超限时 `resource_index_truncated=true`。

## 7. 条件项：Webhook body（编号 15）

**现状**

- `api/webhook.py` 先 `await request.body()`，再检查 `MAX_EVENT_BODY_BYTES`。
- 基础 ingress 没有 `/channels` 路由；若部署方另外暴露 webhook，未认证调用者可以先打满内存。

**设计**

1. 先读 `Content-Length`：超过上限直接 413/校验错误，不读 body。
2. 无 `Content-Length` 或 chunked：用 `request.stream()` 逐块累加，超过上限立即中止并返回 413/校验错误。
3. 保持 1 MB 上限；如果真实提供方有更大文本，把它做成配置，不要取消上限。
4. 只在内网且未暴露时可暂缓；对外必须修。

**测试**

- `Content-Length` 超限：不读 body，直接拒绝。
- chunked 超限：读到上限即中止，内存不增长。
- 正常 payload 不变。

## 8. 兼容性、性能与可观测性

### 8.1 兼容性

| 变更 | 兼容性 |
| --- | --- |
| `load_skill` 增加 `resources` | 向后兼容；旧模型忽略新字段 |
| `read_skill_resource` 增加可选分页 | 不传参数时保持全文/现有行为 |
| 新增 `search_skill_resource` | 新工具；模型按描述使用 |
| 空 `platforms` = 无平台会话 | **只影响平台会话**；Skill 仍可执行。发布前只审计“使用 `session-manager` 且未声明 platforms”的 Skill |
| `SKILL.md` 上限 | 硬上限按生产实测配置（默认 1 MiB）；64 KiB 告警；历史前缀 + 标记 |
| Internal Channel 加服务身份 | 网关已带 header；外部自定义客户端需补 |
| 调度 drain | 单个 tick 可能变长；不改变最终结果 |
| 投递 outbox 设置重试 | 设置故障期间消息延迟，但不丢失 |

### 8.2 性能

- DB 时钟：每个 late batch 一次 `statement_timestamp()`，不在热路径。
- 调度：本轮缓存 tenant settings，减少每条 due 的 HTTP/设置读取；drain 增加单 tick 时长，但减少 misfire。
- Skill 索引：导入时只读文件头/标题；10 MB reference 不整包进内存。
- 搜索：逐行扫描，命中数有上限。
- 死锁修复：不新增锁，只改顺序；可能多一次 Conversation 的 `SELECT ... FOR UPDATE`，每 late batch 一次。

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
- `SKILL_RESOURCE_TOO_LARGE`
- `SKILL_RESOURCE_ARGUMENT_INVALID`
- 复用 `DRAFT_PATH_INVALID`、`DELIVERY_ATTEMPTS_EXHAUSTED`、`PLATFORM_ACCESS_UNAVAILABLE`、`FORBIDDEN`

## 9. 测试与验收

### 9.1 每批测试

| 批次 | 重点测试 |
| --- | --- |
| A | symlink 输出/草稿、internal 403、空 platforms、compare_digest |
| B | 取消/park、outbox 设置重试、late 物化并发、嵌套 batch、混合消息、DST、调度积压、投递监督器、锁序、DB 时钟、耗尽投递、长 Run 回复 |
| C | 索引、分页、搜索、超大 `SKILL.md`、10 MB reference、二进制 asset |
| 条件 | Content-Length / chunked webhook |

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

1. A 批先发：安全修复不依赖其他批次；注意 internal channel 的客户端已带 header。
2. B 批再发：先发调度/投递/取消（影响面大），再发锁序/时钟。
3. C 批最后发：工具契约变化需要同步更新模型工具描述和前端/文档。
4. 条件项 15 按暴露情况单独发。

回滚：

- 每个修复保持小提交，可单独 revert；无数据库迁移，无新表。
- `load_skill` 的 `resources` 是增量字段，回滚不影响旧客户端。
- `read_skill_resource` 分页是可选参数，回滚后旧调用仍可用。
- 调度 drain 回滚后恢复逐批处理；需要观察 misfire 指标。

## 11. 风险与未决

1. **空 platforms 行为变更**：当前 11 个仓库 Skill 未声明 `platforms`；空声明只关闭平台会话，不影响 `execute` / `workspace` / 脚本 / MCP。发布前只审计“使用 `session-manager` 且未声明 platforms”的 Skill，补真实 key；不使用平台会话的 Skill 不需要改。误配时的表现是平台工具返回 `PLATFORM_ACCESS_UNAVAILABLE`，不是 Skill 不能执行。
2. **`SKILL.md` 上限值**：不能按仓库样本拍 64 KiB。生产 Skill 可能更大；发布前统计现网 `SKILL.md` 最大值和 P95，硬上限取 `max(实测最大 × 2, 256 KiB)`，默认安全网 1 MiB；64 KiB 只做告警。目标是防 10 MB 级 OOM，不挡现有 Skill。
3. **10 MB reference**：分页/搜索会增加工具调用次数；对特别大的文档，关键词搜索可能不如语义检索，后续可加 embedding/RAG，但不属于本次。
4. **调度 drain**：单个 tick 变长可能延迟同一 worker 的其他维护循环；需要观察 tick 时长指标，必要时把 drain 拆到独立任务。
5. **Outbox 设置长期故障**：修复后消息会一直重试并告警；需要运维在设置恢复后确认积压清零。
6. **未修项**：13、认证-1/3/4/5 的风险仍在；创建第一个 BUILDER 前必须补认证-1 的守卫。
7. **WeCom SDK 日志（不修）**：SDK debug 仍可能打印媒体 `url`/`aeskey`；依赖 Connector 日志访问控制，日志面扩大时需重新评估。

## 12. 追溯矩阵

| 编号 | 代码落点 | 测试 |
| --- | --- | --- |
| 1 | `agent-core/skill/contracts.py` `collect_outputs`；worker `_register_outputs`；runtime `output_service` | symlink 输出根 |
| 2 | `console-platform/infrastructure/skill_draft_store.py` `_safe_target` / 写路径 | symlink 草稿目录 |
| 3 | `console-platform/api/internal_channel.py` 三个 handler | 无 header 403 |
| 4 | `platform-sdk/skill_access.py` `SkillPlatformContext`；`skill_bridge` | 空 platforms 仅禁平台会话，执行不回归 |
| 5 | `im-connector/channels/wecom/sdk_logging.py` | 不纳入（用户决定不修） |
| 6 | `agent-runtime/application/run_service.py` `_cancel`；`async_tools/continuation_service.py` `try_wait`；`human_question.py` | 取消/park 竞争 |
| 7 | `agent-worker/delivery/message_outbox.py` | 设置故障不耗 attempts |
| 8 | `agent-runtime/application/async_tools/materialization.py` | 并发 late 物化 |
| 9 | `agent-worker/application/batch_fanin.py` `_cas_parent` | 嵌套 batch |
| 10 | `im-core/inbound_batch.py` `_merge` | 混合消息 |
| 11 | `agent-worker/scheduler/recurrence.py` `_next_fireable` / `_walk` | DST 相邻槽 |
| 12 | `agent-worker/scheduler/service.py` `run_due` | 1,000 条积压 |
| 14 | `agent-worker/delivery/service.py` / `message_outbox.py` `run_forever`；`main.py` 监督器 | 慢批次不取消 |
| 15 | `im-gateway/api/webhook.py` | chunked 超限 |
| 16 | `materialization.py` `_commit_late`；`event_batcher.py` | 锁序/并发 |
| 17 | `materialization.py`；`tool_result_receipts.py` | DB 时钟 |
| 18 | `agent-runtime/application/message_delivery.py` / `message_delivery_pump.py` | 耗尽转 FAILED |
| 19 | `im-connector/reply_store.py`；`outbound.py` | 6 分钟长 Run |
| 20 | `agent-core/skill` / `skill-sdk` / worker `agentic_skills.py` | 索引/分页/搜索/上限 |
| 认证-2 | `console-platform/application/runtime_credentials.py` | compare_digest |
