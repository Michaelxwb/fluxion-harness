---
design_template: full
---

# 聊天导出与 Skill 文件分离 · 后端设计

> v0.3 · 2026-12-08 · 审查修复
>
> 需求来源：[PRD](chat-export-and-skill-files.prd.md)
>
> 验收场景：[scenarios](chat-export-and-skill-files.scenarios.md)
>
> **实施顺序**：先做本需求的最小垂直切片。先建 `packages/agent-tools` 骨架，只放 `runtime/exports.py` 和导出所需 ports；现有工具不搬、C 删除不做。首期由 Runtime adapter 包装现有 `OutputArtifactWriter`/`AttachmentToolSet`，重构时替换为共享 port。FEAT-05（Skill 文件分离）不依赖工具包，可并行先做。

## 1. 范围与决策

本设计覆盖三件事：

1. 被授权的平台用户在聊天/企微里导出 Run/Task 执行记录；
2. 所有平台用户在聊天/企微里导出当前可用的 Skill 包和自己的草稿；
3. 基于当前 Run 已生效 Skill 直接建草稿，保留完整包字节；
4. Skill 过程文件与最终交付物分离，更新 `self-skill-creator` 和 `_templates`。

不在范围：新 Agent、新授权 API/UI、跨租户导出、按定时任务导出全部历史、任意历史 Skill 版本、Console 下载链接、外链降级、运行时 `outputs` 白名单、把 `read_skill_resource` 改成二进制读取器或整包写入工具。

| 决策 | 放弃的方案 | 理由 |
|---|---|---|
| 复用 `ExecutionExportService` | 在 Runtime 重新实现采集/诊断/渲染 | 现有服务已经覆盖 Run/Task 全链路、截断、诊断和 ZIP/JSON；重写会产生两套口径。 |
| Console 新增服务身份内部导出端点 | 让 Runtime 带管理员会话调公开端点 | Runtime 没有 Console 会话；内部端点与现有 `internal_runtime` 同一服务身份门控。 |
| `execution-export` Skill 的 grant 控制工具可见性 | 工具全局注册后在工具内查用户 | 未授权用户连工具都看不到；撤销 grant 后下一次 Run 立即失效；不写死用户/Agent。 |
| Skill 包读取原始 artifact 字节 | `read_skill_resource` 文本读取再写文件 | 文本读取会 decode/replace，zip 二进制必然损坏。 |
| `skill_draft import skill_key` 直接复制当前 Run 快照包 | 先 `export_skill_package` 再导入草稿 | 导出是面向聊天的文件交付路径，authoring 不应依赖它或额外 grant；直接复制保持字节、归属和草稿 CAS。 |
| `read_skill_resource` 严格 UTF-8，非文本显式拒绝 | `errors=replace` 静默替换 | 静默替换会让模型拿到损坏内容却以为读取成功；显式拒绝并指向整包导入。 |
| 只读查询 404 不单独硬停止 Run | 所有 `COMMON_NOT_FOUND` 都映射 STOP | 只读查询失败只是普通工具事实；同轮独立的导出仍可继续，符合 RULE-003/005。 |
| 导出工具只接受正式 Skill 身份 | 只按 `key=execution-export` | USER 同名草稿/技能不得继承租户级导出；要求 `ADMIN + SELECTED`、Agent 绑定和逐用户 grant。 |
| 正式包按冻结 artifact_id、草稿按实际 draft_id+revision 去重 | 按展示 key / 调用方寻址去重 | 同 key 新版本、同一草稿 key/ID 双路径都会产生旧包或重复 artifact。 |
| 导出要求 only-file 交付 | 由渠道任意降级为取件链接 | 用户收到链接后工具再报 FAILED 会自相矛盾；导出必须在发送前明确失败。 |
| 直接复用现有产物交付链路 | 返回 Console 下载链接或外链 | Runtime 在内网，外链不可用；企业微信支持文件消息。 |
| 过程文件靠约定 + 模板 + 自检 | 运行时 `outputs` 白名单 | 本次明确选方案 A；白名单会动运行时契约和存量 Skill，单独排期。 |

## 2. 调用链

```mermaid
flowchart LR
    U["平台用户（企微/聊天）"] --> G["IM Gateway"]
    G --> R["Agent Runtime / Run"]
    R --> S{"Run 快照包含 execution-export？"}
    S -->|是| T1["export_execution_record"]
    S -->|否| N["工具不注册"]
    R --> T2["export_skill_package（所有用户）"]
    T1 --> C["Console /internal/runtime/.../export"]
    C --> E["ExecutionExportService（复用）"]
    E --> B["ZIP/JSON 字节"]
    T2 --> A["NFS Skill artifact 原始 zip"]
    T2 --> D["Console 草稿 archive 原始 zip"]
    B --> W["ArtifactWritePort 登记 artifact（adapter: OutputArtifactWriter）"]
    A --> W
    D --> W
    W --> L["DeliveryPort（adapter: AttachmentToolSet.deliver_registered）"]
    L --> G2["Gateway /internal/deliveries"]
    G2 --> K["IM Connector"]
    K --> U
```

```mermaid
sequenceDiagram
    participant User as 用户
    participant RT as Runtime
    participant EX as 导出工具
    participant CO as Console
    participant GW as Gateway
    participant IM as 企微 Connector
    User->>RT: 导出刚才失败的运行
    RT->>EX: 调用 export_execution_record(kind=run)
    EX->>EX: 解析默认 Run（当前会话最近终态，排除本次）
    EX->>CO: GET /internal/runtime/runs/{id}/export?format=zip
    CO-->>EX: zip bytes + X-Export-*
    EX->>EX: 登记一个 OUTPUT artifact，记录 checksum
    EX->>GW: 交付 artifact（现有 deliver 链路）
    GW->>IM: 文件消息
    IM-->>User: 一个 zip 文件
    EX-->>RT: artifact_id / truncated / complete / delivery
```

## 3. 授权与工具注册

### 3.1 Skill 授权链路

`execution-export` 是说明型 Skill，放在 `skills/execution-export/`，只包含 `SKILL.md` 和 `muad.skill.json`，不设置 `entrypoint`，不需要 `invocation_contract`；用现有 `skills/package.sh` 打成 zip 后由 admin 在 Console 导入。admin 在 Console：

1. 将 `execution-export` 导入为 ADMIN Skill；
2. 设 `user_scope=SELECTED`；
3. 绑定到现有 Agent（不写死，不要求默认绑定）；
4. 给 2–3 个 platform-user 逐个加 `SkillUserGrant`。

现有 `SkillRepository._effective_conditions` 已经保证：

```text
tenant + enabled + 未软删 + artifact VALIDATION_READY
+ AgentSkillBinding 存活
+ source=ADMIN + user_scope=SELECTED
+ SkillUserGrant 命中当前 user
```

没有绑定、没有 grant、Skill 被禁用/软删时，Skill 不会进入 Run 快照。代码不新增授权模型，不新增用户列表，不新增 Console UI。

`SKILL.md` 只写模型需要的行为约束：

- 本 Skill 是纯指令 Skill，没有脚本；不要用 `execute(target=skill)` 执行它，直接调用 `export_execution_record`；
- 只在用户明确要求“导出执行记录”时调用 `export_execution_record`；
- 用户说“刚才那次失败的运行”时可省略 `execution_id`，传 `outcome=failed`；用户说“刚才那次运行”用默认 `any`；无法确定时问用户；
- 导出 Task 必须让用户提供 task execution ID；用户不知道时先用 `list_tasks`/`get_task` 找到，不按 schedule 猜；
- 不把 Console 链接或外链发给用户，工具会直接把文件发到当前会话；
- 工具返回 `truncated=true` / `complete=false` 时如实说明，不声称完整；
- 返回 `UNCONFIRMED` 时提示用户先确认，不自动重试；
- 导出 Skill 包用 `export_skill_package`，不要用 `read_skill_resource` 读 zip。

### 3.2 工具注册

`build_registry` 已经拿到本次 Run 冻结的 `request.skills`。新增一个导出工具集，在 `request.run_context` 存在且 `delivery_route` 存在时装配：

| 工具 | 注册条件 | 说明 |
|---|---|---|
| `export_execution_record` | `request.skills` 包含 `key == "execution-export"` 且 `source=ADMIN` | 只有被 grant 的用户才会命中；USER 同名技能即使获批也不生效 |
| `export_skill_package` | 始终注册（有 Run 上下文与交付路由） | 受“当前 Run 生效 Skill + 自己的草稿”限制；不是基于 Skill 建草稿的前置 |
| `skill_draft import` 的 `skill_key` | 草稿工具装配了当前 Run 的 `SkillCatalogPort` | 直接读快照原始包；不需要 `execution-export` grant，也不产生聊天文件 |

工具装配只消费 Console 解析后冻结到当前 Run 的正式 Skill。只有注册的工具会进入派发。

边界：撤销 grant 后，当前正在执行的 Run 使用冻结快照，仍可能保留工具；下一次 Run 立即失效。这与现有 Skill 授权口径一致，不额外做运行中撤销。

## 4. 执行记录导出

### 4.1 Console 内部端点

在 `apps/console-platform/backend/src/muad_console_platform/api/internal_runtime.py` 增加两个二进制端点：

```text
GET /internal/runtime/runs/{run_id}/export?format=zip|json
GET /internal/runtime/tasks/{task_id}/export?format=zip|json
Headers:
  X-Internal-Service: <service token>
  X-Tenant-Id: <tenant>
  X-Locale: <Run 冻结 locale，可选>
  X-Trace-Id: <current_trace_id，必带；缺失时为空串>
```

行为：

- `require_service_identity(x_internal_service, service_token(request))`；
- 租户取 `HeaderTenantId`，不接受请求体或查询参数覆盖；
- **不使用 `AdminAccount`，也不校验目标 Run/Task 的 `user_id`/`agent_id`**；
- 调用 `ExecutionExportService(session).export_run/export_task(tenant_id, id, format, locale=current_locale())`；
- 返回现有 `execution_export_response(result)`；
- `ExecutionExportService` 的 `tenant_id` 谓词保证跨租户按 `COMMON_NOT_FOUND` 处理，不暴露存在性；
- 继续使用现有日志和 `EXECUTION_EXPORT_METRIC`，不新增数据表。

`execution_export_response` 增加 `X-Export-Filename`、`X-Export-Omitted-Events`、`X-Export-Total-Events`，值来自最终渲染结果；`X-Export-Truncated`/`X-Export-Complete`/`X-Export-Event-Count` 也必须从同一份渲染结果计算，不能读取裁剪前的报告。`Content-Disposition` 保持不变，浏览器下载不受影响。

### 4.2 Runtime 客户端

在 Runtime 的 Console 内部客户端中新增 `ConsoleExecutionExportClient`，复用现有 `ConsoleResolveClient` 的 HTTP 形态：

- 绝对 URL 拼 Console `base_url`；
- 带 `X-Internal-Service`、`X-Tenant-Id`、`X-Locale`、`X-Trace-Id`；
- 读取 `content`、`content-type`、`X-Export-Filename`、`X-Export-Truncated`、`X-Export-Complete`、`X-Export-Event-Count`、`X-Export-Omitted-Events`、`X-Export-Total-Events`；
- 超时是有界值，且不超过本次 Run 的剩余 deadline；导出是同步内存操作，不新增队列/任务；
- 非 2xx 时按响应封套的 `error.code` 转换；无法解析时回 `COMMON_INTERNAL_ERROR`；
- 只传 `kind`/`execution_id`/`format`/`locale`，不传用户或 Agent 身份。

### 4.3 工具契约

```json
{
  "kind": "run | task",
  "execution_id": "可选；run 省略时取默认，task 必填",
  "outcome": "any | failed | completed | cancelled（默认 any；仅 kind=run 且省略 execution_id 时生效）",
  "format": "zip | json（默认 zip）"
}
```

返回：

```json
{
  "artifact_id": "uuid",
  "filename": "run-...-failed.zip",
  "size": 12345,
  "format": "zip",
  "truncated": false,
  "complete": true,
  "event_count": 42,
  "omitted_events": 0,
  "total_events": 42,
  "deduplicated": false,
  "delivery": "DELIVERED | UNCONFIRMED | FAILED"
}
```

规则：

- `kind=task` 且缺 `execution_id`：返回校验错误，提示用户给 task execution ID；不按 schedule 猜。
- `kind=run` 且缺 `execution_id`：查询当前 `conversation_id` 下最近一次终态 Run：
  - `outcome=any`（默认）状态集合为 `COMPLETED/FAILED/CANCELLED`；`failed`/`completed`/`cancelled` 只取对应状态；
  - `tenant_id`、`conversation_id`、`is_deleted=false`；
  - 排除当前导出 Run 自身；
  - 按 `end_time desc nulls last, create_time desc` 取一条；
  - 没有匹配终态 Run 时返回 `EXPORT_TARGET_REQUIRED`，让用户提供 Run ID 或放宽 outcome。
- 显式 `execution_id` 可以是当前 Run；报告会带 `complete=false`，模型必须如实说明。
- `format` 只接受 `zip`/`json`，默认 `zip`。
- 导出结果只登记一个 artifact；媒体类型和文件名以 Console 返回为准。
- 包大小超过产物上限时明确失败，不截断、不拆包。
- TASK 导出：根 Task 事件只从 `task.task_event` 取一次；`task.task_event.children` 查询必须排除根 Task ID。`tasks[].events` 按 `entity_id` 归组，不得重复；`summary.event_count` 取最终 `timeline` 长度，必须与 `events.csv`、JSON timeline、artifact metadata 的 `event_count` 一致。
- 最终化顺序：先按 `max_events` 精确裁剪，再由最终报告统一生成 summary/CSV/metadata/响应头；`max_bytes` 是硬上限，无法收敛时返回 `ATTACHMENT_TOO_LARGE`。执行状态未终结或包被截断时 `data_quality.complete=false`；TASK 使用 `omitted_task_events/total_task_events`。
- 交付：Runtime 按已登记的导出产物来源确定仅直传约束，Gateway 随出站命令传给 Connector。渠道超限或不支持时在发送前失败；`FAILED/DEGRADED` 返回 typed `DELIVERY_FAILED`。
- 报告可读性：`report.md` 的 timing 渲染为 `总耗时/排队等待/距绝对截止/截止前结束` 等明确字段，不输出 Python dict 字面量；`execution.agent.name` / `execution.actor.name` 从 `agent_definition` / `platform_user` 补齐（ID 保留）；README 和 `report.md` 说明 `ASSISTANT_DELTA` 已排除、不计入 `event_count`。
- 只读查询失败（如 `get_task` 的 `COMMON_NOT_FOUND`）是普通工具失败，不单独触发 Run 硬停止；同轮独立的 `export_execution_record` 仍应执行。该失败的 `get_task` 专用文案说明“当前用户任务列表中没有该任务”，不把通用“目标不存在或当前不可见”当成唯一解释。
- 以最终时间线生成根 Task 事件和事件关联，独立子任务保留各自的事件口径。以所请求格式的成品大小检查预算，先丢可选 supplemental，再有界裁剪事件。计数查询失败时用明确的遗漏下界，精确总量标未知。
- 同一 Run 内以 `(kind, execution_id, format)` 生成逻辑 `relative_path` + `source`。调用 Console 前先 `ArtifactWritePort.find`；命中直接交付 artifact 并按 artifact 里保存的 manifest 返回计数，不重渲染、不重写文件。未命中才导出并 `save`。工具是 WRITE/SERIAL，planner 已串行化同 Run 调用，不需要进程内 singleflight；执行所有权保证一个 Run 只在一个 Runtime 进程执行。交付仍走现有 `run:{run_id}:{artifact_id}` 交付键和 `source_event_id` 幂等，checkpoint 恢复后重复调用也不会产生第二个文件。
- `UNCONFIRMED` 不自动重发；返回 artifact_id，让用户确认后再决定。用户明确要求重试时才再次调用交付。
- 交付失败时 artifact 保留，可显式重试；不得回退成 Console 链接。

### 4.4 默认 Run 查询落点

新增一个小的只读查询函数，放在不会被 `executor` 反向依赖的模块（与 `RunStatus` 终态集合一起），使用现有 `SessionFactoryProvider`：

```text
SELECT id FROM runtime.run_record
 WHERE tenant_id = :tenant
   AND conversation_id = :conversation
   AND is_deleted = false
   AND status IN (:outcome_statuses)   -- any: COMPLETED/FAILED/CANCELLED
   AND id <> :current_run
 ORDER BY end_time DESC NULLS LAST, create_time DESC
 LIMIT 1
```

`outcome` 只影响默认选择；显式 `execution_id` 不再按 outcome 过滤。不复用 Console 的导出仓储，也不在 Runtime 重读 Console 配置。

## 5. Skill 包导出

### 5.1 工具契约

```json
{
  "source": "skill | draft（默认 skill）",
  "skill_key": "source=skill 时必填",
  "draft_id": "source=draft 时可选",
  "key": "source=draft 时可选；与 draft_id 二选一"
}
```

返回与执行导出相同的 artifact 字段，另加：

```json
{
  "source": "skill | draft",
  "skill_key": "可选",
  "draft_id": "可选",
  "revision": "草稿 revision，可选"
}
```

### 5.2 已批准 Skill

- 只在本次 Run 的 `request.skills` 中查找 `skill_key`；找不到返回现有 `SKILL_NOT_EFFECTIVE`。
- 用 `NfsArtifactStore.resolve(skill.storage_key)` 读取**原始 zip 字节**，不读 `SkillArtifactCache` 的解包目录，不走 `read_skill_resource`。
- 用 `skill.checksum` 校验 SHA256；不一致返回现有 `SKILL_ARTIFACT_INTEGRITY_ERROR`，不发送。
- 去重路径用冻结的 `skill.artifact_id`（`exports/skill/{artifact_id}.zip`），命中查找后直接交付；未命中才读取并校验原包。
- 文件名用 `"{safe_key}-{safe_version}.zip"`；`version` 可能由用户提供，必须替换路径分隔符/控制字符，非法或为空时回退到 `artifact_id`；媒体类型 `application/zip`；版本只取当前 Run 快照中的冻结版本。
- 不支持任意 `artifact_id` 或历史版本；需要历史版本继续走 Console。

本设计按安全默认理解“所有用户都能导出 Skill”：**工具对所有用户开放，但只能导出当前 Run 生效的 Skill 和自己的草稿**，不是 tenant 内任意 Skill。若确实要允许任意平台 Skill，需要额外放开并补审计，不能只靠工具描述。


### 5.3 草稿

- 草稿取包按当前 Run 的 `tenant + owner_user_id + agent_id` 核属，按 ID 或 key 都通过同一加锁读取路径获得一致的 revision 和 ZIP。
- `draft_id` 或 `key` 二选一。重复导出使用上次登记的草稿版本 ETag，未编辑时返回 304 并交付现有产物。
- `SkillDraftService.archive` 已经用 `export_zip` 读取草稿目录下所有文件（`SKILL.md`、`references/`、`scripts/`、二进制文件），逐字节打包；不包含草稿测试 data。
- 去重路径用实际 `draft_id + revision`；`draft_id` 直接走 `/{draft_id}/archive`，不先取 key。文件名 `draft-{draft_id}-r{revision}.zip`，响应头里的 revision/agent 继续由现有客户端校验。
- 草稿不存在、不属于当前用户/Agent、revision 缺失或 zip 无效时，按现有草稿错误码返回，不泄漏其他用户的草稿存在性。

### 5.4 交付

首期最小 ports：

```text
ConsoleExportPort      # 调 Console 内部导出端点，返回 bytes + headers
ExecutionLookupPort    # 默认 Run：tenant + conversation + outcome -> run_id
ArtifactWritePort      # find(relative_path, source) / save
DeliveryPort           # deliver_registered(row) -> DeliveryReceipt
SkillCatalogPort       # 当前生效 Skill 的原始 zip + checksum
DraftPort              # 草稿 archive
```

两个导出工具都通过 `DeliveryPort`/`ArtifactWritePort` 交付和登记；首期 Runtime adapter 包装现有 `AttachmentToolSet.deliver_registered` 和 `OutputArtifactWriter`，`build_registry` 注入同一个 adapter 实例，不构造第二个交付器。导出字节直接登记，不使用 `deliver_artifact(path=...)`、不落 workspace 文件，因此不存在路径模式的部分文件或重复打包。重构时只替换 adapter，不搬导出工具。

- 站内入口（WebChat 等）：写目标会话的 `ARTIFACT_CREATED` 发布事实，视为已交付；
- 外部推送通道（WeCom）：走 `GatewayDeliveryClient`，只认网关返回的真实结果；
- `DEGRADED`（当前渠道不支持直发文件）：本次明确失败，保留 artifact，不把取件链接当作成功；
- `UNCONFIRMED`：保留 artifact，返回未确认，不自动重发；
- `FAILED`：保留 artifact，返回失败原因，可显式重试。

现有 `deliver_artifact` 的工具结果文案和 `ToolResult.outcome` 必须保持不变；抽取 `deliver_registered` 只是把同一段逻辑给两个调用方复用，不改变既有语义。

### 5.5 基于当前 Run 生效 Skill 建草稿

- `skill_draft` 的 `import` 动作接受 `artifact_id` 或 `skill_key`，两者互斥；`artifact_id` 用于上传/导出的归档，`skill_key` 用于当前 Run 快照中的生效 Skill。
- `skill_key` 走 `SkillCatalogPort.raw_package` 读取**原始包字节**并校验 checksum，按成员字节级写入草稿；不经过 `export_skill_package`、不产生聊天文件、不依赖 `execution-export` grant。
- Skill 不在当前 Run 或包不可读 → `SKILL_NOT_EFFECTIVE` / `SKILL_ARTIFACT_UNAVAILABLE` / `SKILL_ARTIFACT_INTEGRITY_ERROR`；`artifact_id` 与 `skill_key` 同时给出 → `COMMON_VALIDATION_ERROR`。
- 导入前按 Skill 包根归一化单层包装目录（`sample/SKILL.md` → `SKILL.md`），与 `SkillPackage` 的根定位同一规则；混合根/包装布局保持原样并交给现有校验。
- `read_skill_resource` 保持文本读取契约；遇到非 UTF-8 成员必须返回 `SKILL_RESOURCE_NOT_TEXT`，不再用替换字符伪装成功。整包复制走 draft import，不能靠逐文件读取重建。
- `self-skill-creator` 的 Step 2c 使用 `skill_draft import skill_key=<原 Skill key>`，导入后再改 `muad.skill.json` / `SKILL.md`。

## 6. Skill 过程文件与交付物分离

### 6.1 规则

```text
SKILL_DATA_DIR/<skill-name>/   跨调用状态、缓存、锁、原始响应、过程 JSON
SKILL_OUTPUT_DIR/              本次要交付给用户的最终文件
/tmp/                          当前沙箱内可丢弃的临时文件
```

`SKILL_OUTPUT_DIR` 不是工作目录：里面每个文件都会被登记成附件。`last_session.json`、`*_raw.json`、时间戳过程 JSON、`*.tmp`、`__pycache__` 一律不得留在输出目录。

### 6.2 仓库内改动

| 文件 | 改动 |
|---|---|
| `skills/self-skill-creator/SKILL.md` | Step 5 明确 `data_dir` / `output_dir` 两套路径；Step 6 自检增加“列出 `SKILL_OUTPUT_DIR`，只允许最终交付物”，出现过程文件判失败 |
| `skills/self-skill-creator/references/skill-output-dir.md` | 增加“交付前自检”段和禁止文件示例；明确输出目录不是工作目录 |
| `skills/_templates/business-skill-python/scripts/run.py` | 增加 `SKILL_DATA_DIR/<skill-name>/last-run.json` 示例；`SKILL_OUTPUT_DIR` 仍只写 `result.json` |
| `skills/_templates/business-skill-python/README.md`、`SKILL.md` | 补充“OUTPUT 只放最终交付物；状态/缓存/原始响应放 DATA” |
| `skills/_templates/README.md` | 补充交付前 OUTPUT 自检 |
| `skills/README.md` | 增加 `execution-export.zip` 的用途说明和源目录条目 |
| `skills/self-skill-review/references/rules.md`、`scripts/check.py` | SS-R010 从“只能写 OUTPUT”改为“交付物写 OUTPUT，状态/缓存写 DATA；`/tmp` 只允许临时文件”；同步正反例与 AST 检查 |
| `tests/skills/self_skill_review/test_check.py` | 覆盖 DATA 写入通过、`/tmp` 仅警告、其他绝对路径/未使用目录报错 |

不新增 `outputs` 声明，不改 `collect_outputs`，不加运行时白名单。存量 Skill 如果仍把过程文件写到 OUTPUT，本次不强制拦截；由作者按新模板和自检修正。

### 6.3 `asset-discovery`

该 Skill 不在本仓库，无法在代码中修改。处理方式：在平台草稿里把 `last_session.json`、原始响应、时间戳过程 JSON 移到 `SKILL_DATA_DIR/asset-discovery/`，`SKILL_OUTPUT_DIR` 只留最终结果；用场景 S-05 验收。`self-skill-creator` 的自检用于防止后续生成的草稿再出现同类问题。

## 7. 数据与接口清单

### 7.1 数据

不新增表、不新增迁移。执行导出和 Skill 导出都登记为现有 `runtime.artifact` 的 `OUTPUT` 行：

| 字段 | 内容 |
|---|---|
| `artifact_type` | `OUTPUT` |
| `run_id` / `conversation_id` / `agent_id` / `user_id` | 当前 Run 的归属 |
| `media_type` | Console 返回的 zip/json；Skill 包固定 `application/zip` |
| `storage_key` | 沿用 `OutputArtifactWriter` 的 `outbound/` 用户产物前缀，不复用 `skills/`，不新增 `exports/` 写入路径 |
| `metadata_json` | `kind`、`filename`、`source=execution-export/skill-export`、`relative_path`（`find(relative_path, source)` 幂等键）、目标 id、format、truncated/complete/event_count/omitted_events/total_events、skill_key/draft_id/revision |

`ExecutionExportService` 继续使用 `execution_export_settings` 的预算；本设计不新增配置叶子。

### 7.2 接口

| ID | 方法/路径 | 调用方 | 鉴权 |
|---|---|---|---|
| API-01 | `GET /internal/runtime/runs/{run_id}/export` | Runtime | `X-Internal-Service` + `X-Tenant-Id` |
| API-02 | `GET /internal/runtime/tasks/{task_id}/export` | Runtime | 同上 |
| API-03 | `export_execution_record` 工具 | 模型 | Run 快照包含 `execution-export` |
| API-04 | `export_skill_package` 工具 | 模型 | 当前 Run 生效 Skill / 自己的草稿 |

API-01/02 返回二进制，沿用现有导出的二进制响应例外，不套 JSON 封套；错误仍走统一错误封套。

### 7.3 错误与结果

| 场景 | 结果 |
|---|---|
| 未授权用户 | 工具不注册；模型看不到 |
| 目标 Run/Task 不存在或跨租户 | `COMMON_NOT_FOUND`，不暴露存在性 |
| 没有默认终态 Run | `EXPORT_TARGET_REQUIRED`，提示提供 Run ID |
| Task 缺 execution ID | `COMMON_VALIDATION_ERROR`，提示提供 task execution ID |
| 格式非法 | `COMMON_VALIDATION_ERROR` |
| 导出包超过上限 | `ATTACHMENT_TOO_LARGE` / 导出错误，不截断 |
| Skill 不在当前快照 | `SKILL_NOT_EFFECTIVE`（导出与 `skill_draft import skill_key` 同口径） |
| `get_task` 查不到当前用户可见的任务 | `COMMON_NOT_FOUND` + `TASK_NOT_VISIBLE` 文案；普通工具失败，不单独硬停止；导出可继续 |
| `read_skill_resource` 读到非 UTF-8 成员 | `SKILL_RESOURCE_NOT_TEXT`，提示按整包复制，不返回替换字符 |
| 导出最终包超出 `max_bytes` | `ATTACHMENT_TOO_LARGE`，不返回超限包 |
| 渠道仅文件交付失败/超限 | typed `DELIVERY_FAILED`；artifact 保留，不签发链接 |
| USER 同名 `execution-export` 技能 | 不注册执行导出工具，即使该 Skill 被 grant |
| 单层包装 Skill 包导入 | 按包根写入草稿，不保留 `sample/` 前缀 |
| Skill artifact 缺失/校验失败 | `SKILL_ARTIFACT_UNAVAILABLE` / `SKILL_ARTIFACT_INTEGRITY_ERROR` |
| 草稿不存在/不属于当前用户 | 现有草稿 not found/forbidden，不泄漏存在性 |
| 渠道不支持直发文件 | `DELIVERY_UNSUPPORTED`，保留 artifact，不返回链接 |
| 交付结果未知 | `UNCONFIRMED`，保留 artifact，不自动重发 |

## 8. 测试

### 8.1 Console

新增 `tests/console_internal/test_internal_execution_export.py`：

- 无 `X-Internal-Service` → 拒绝；
- 有服务身份、无管理员会话 → 成功；
- `tenant_id` 只来自 `X-Tenant-Id`，跨租户 Run/Task → `COMMON_NOT_FOUND`；
- zip/json 的 `Content-Type`、`Content-Disposition`、`X-Export-Filename`、`X-Export-Truncated`、`X-Export-Complete`、`X-Export-Event-Count`、`X-Export-Omitted-Events`、`X-Export-Total-Events` 与最终渲染结果一致；
- 非法格式 → 校验错误；
- 不查询目标 Run/Task 的 `user_id`/`agent_id`（构造同租户其他用户的数据也能导出，证明这是有意边界）。

### 8.2 Runtime 工具

新增 `tests/agent_runtime/test_export_tools.py`：

- `execution-export` 不在快照 → `export_execution_record` 未注册；在快照 → 注册；
- 派发入口：没有解析到受授权的正式 Skill 时工具未注册，按未知工具拒绝调用；
- 默认 Run：排除当前 Run，只选终态，按最近结束时间；`outcome=failed/completed/cancelled` 只选对应状态；没有匹配 → `EXPORT_TARGET_REQUIRED`；
- Task 缺 ID → 校验错误；显式 Run/Task ID → 调对端点；
- 导出成功 → 一个 artifact、文件名/媒体类型/截断字段正确；
- 同一 Run 重复调用 → 同一 artifact，不重复交付；
- 交付 `UNCONFIRMED` / `FAILED` / `DEGRADED` → 返回正确状态且保留 artifact；
- 产物超限 → 不登记、不交付。

### 8.3 Skill 包导出

- 已批准 Skill：读取的字节 checksum 与 `ResolvedSkill.checksum` 一致；zip 二进制可完整解开；未生效 key → `SKILL_NOT_EFFECTIVE`；版本含 `/`、控制字符或为空时文件名安全回退；
- 草稿：archive 字节与 Console 返回逐字节一致，包含 `references/` 和二进制文件；其他用户草稿不可见；`draft_id` 与 `key` 指向不同草稿时拒绝；
- 基于生效 Skill 建草稿：`skill_draft import skill_key` 的字节与当前 Run 快照包逐字节一致（含二进制）；不需要 `execution-export` grant；`skill_key` 缺失 → `SKILL_NOT_EFFECTIVE`；与 `artifact_id` 同给 → 校验错误；单层包装包导入后根目录必须是 `SKILL.md`；
- 正式 Skill 去重：同 key 新 artifact 生成新路径；草稿 key/ID 寻址同一 revision 复用同一路径；
- 导出最终化：max_events 精确裁剪、TASK 计数一致、非终态 complete=false、字节超限报错；
- `read_skill_resource` 对二进制成员返回 `SKILL_RESOURCE_NOT_TEXT`，不回退到替换字符；
- 重复调用 → 同一 artifact，不重复交付；
- 交付失败 → artifact 保留，不发送损坏/半个文件。

### 8.4 Skill 内容

- 扩展 `tests/skills/test_self_skill_creator_guidance.py`：断言 `SKILL.md` 包含 DATA/OUTPUT 分离和输出目录自检；
- 扩展 `tests/skills/self_skill_review/test_check.py`：DATA 写入通过，`/tmp` 只产生 warning，其他绝对路径和“既不用 OUTPUT 也不用 DATA”的写入报 error；
- `tests/skills/test_smoke_platform.py` 继续验证模板包可加载；
- 为模板脚本增加一个小测试：设置临时 `SKILL_DATA_DIR` 和 `SKILL_OUTPUT_DIR`，运行后 DATA 有状态文件、OUTPUT 只有 `result.json`；
- 人工场景覆盖 `asset-discovery` 草稿。

## 9. 风险与依赖

| 风险 | 影响 | 处理 |
|---|---|---|
| `execution-export` 被绑到错误 Agent | 工具出现在不该出现的 Agent | Console 核对当前 Agent 绑定和用户 grant；Runtime 使用冻结的授权结果 |
| `execution-export` 配置为全员或系统 Skill | 租户级导出范围扩大 | Console 解析时只接受正式来源、逐用户授权和当前 Agent 绑定同时成立的 Skill |
| 撤销 grant 后当前 Run 仍可用 | 当前 Run 可能还能导出 | 与现有 Skill 冻结口径一致；下一次 Run 失效 |
| 同租户任意 Run/Task 可导出 | 被授权用户可以看同事的执行记录 | 这是需求明确边界；只给 2–3 个研发 grant；跨租户仍禁止 |
| 系统 Skill 对所有用户生效 | 所有用户都能导出系统 Skill 包 | 与现有 `read_skill_resource` 的可见性一致；若系统 Skill 含敏感实现，改为 ADMIN + grant，不放进 SYSTEM |
| 存量 Skill 继续把过程文件写 OUTPUT | 用户仍会收到额外附件 | 方案 A 接受；模板/自检/新草稿修正；后续再评估白名单 |
| 导出包很大 | 内存/交付延迟 | 读快照后释放 DB 连接，渲染转线程，Console 导出客户端复用 egress 非控制池；按同输出量 P95 验收；`max_bytes` 硬上限，超限失败 |
| 交付结果未知 | 用户可能没收到或重复收到 | 返回 `UNCONFIRMED`，不自动重发；artifact 保留供确认后重试 |
| `outbound/` 与审计 `exports/` 前缀不同 | 规范读者可能疑问 | 执行导出包是用户可见 OUTPUT 产物，沿用现有 `OutputArtifactWriter`；审计导出仍用 `exports/`，两者生命周期不同 |

## 10. 追溯

| 需求 | 设计 | 测试 |
|---|---|---|
| FEAT-01 | §4 执行记录导出 | 8.1 / 8.2 |
| FEAT-02 | §3 授权与工具注册 | 8.2 |
| FEAT-03 | §5 Skill 包导出 | 8.3 |
| FEAT-04 | §4.3 / §5.4 去重与交付 | 8.2 / 8.3 |
| FEAT-05 | §6 文件分离 | 8.4 + S-05 |
| FEAT-06 | §5.4 交付 | 8.2 / 8.3 |

## 11. Spec 影响

- TASK-009 的 Spec Delta 记录执行导出授权、成品预算与计数、仅直传约束；其余沿用 `arch/harness-arch#RULE-003/005`（工具失败与硬停止边界）、`artifact/harness-skill#RULE-008/010`（产物登记与 owner scope）、`snapshot/harness-snapshot#RULE-snapshot-001`（快照冻结）。
- `read_skill_resource` 的非文本显式拒绝和 `skill_draft import skill_key` 是既有文本读取/草稿导入契约的落地，不改变外部契约；若后续要支持任意历史 Skill 版本，另开需求并补规则。

实现不改变现有 Spec 的硬规则。建议在 archive 时给 `artifact/harness-skill` 补一条 convention：

- Skill 过程状态、缓存、原始响应和临时文件不得写入 `SKILL_OUTPUT_DIR`；输出目录只放本次交付物。
- 导出 Skill 包必须读取原始 artifact / 草稿 archive 字节，禁止经文本读取或模型转写。

该 convention 只固化本次约定，不引入运行时白名单；如果评审认为不需要，可不在本次 archive 中应用。

## 12. 待确认

1. “所有用户可导出 Skill”按本文的安全默认实现：工具对所有用户开放，但只能导出**当前 Run 生效的 Skill 和自己的草稿**，不是 tenant 内任意 Skill。若要做 tenant 内任意 Skill，需要明确放开并补审计。
2. 执行导出和 Skill 导出包按现有用户产物 `outbound/` 前缀登记；如果评审要求严格套用审计导出的 `exports/` 前缀，需要给 `OutputArtifactWriter` 增加可选前缀，属于额外改动。
3. `self-skill-review` 的 SS-R010 当前要求“写文件必须使用 `SKILL_OUTPUT_DIR`”，与本次 DATA/OUTPUT 分离直接冲突；本文把它纳入范围，改为允许 DATA（状态/缓存）和 OUTPUT（交付物）。如果不想动 review 工具，新规则只能停留在 `self-skill-creator` 说明层。
4. `asset-discovery` 不在本仓库，平台草稿的路径修正需要单独执行并验收。
