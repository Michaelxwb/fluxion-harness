---
{
  "description": "API 封套、错误码与幂等",
  "next_rule": 8
}
---

# harness-api

## Rules

- [RULE-api-002] 创建/上传类 POST（导入、可重试提交）支持 `Idempotency-Key` Header。幂等表以 `(tenant_id, idempotency_key, endpoint)` 的部分唯一约束记录首次提交。指纹取规范化 JSON（`sort_keys`、紧凑分隔符）的 SHA256，必须含 `endpoint`、`tenant_id`、actor、资源与关键参数，Runtime 另含 run_id/message_id。Console 的 agent_service、mcp_service、skill_service 的 _fingerprint 遵循同一口径。同键同指纹重放首次持久化结果，SSE 按 submission 重放已落库事件，禁止重新执行。同键异指纹返回 `IDEMPOTENCY_MISMATCH`。普通 Runtime 会话、Run 和 Worker Task 创建依靠部分唯一约束，业务变更与回执在同一事务提交。目标唯一冲突覆盖回执写入刷新及提交，落败方回滚本次变更，再核实原身份、归属与指纹，只有证据一致才返回原结果。不得用当前状态替代原回执或重复唤醒。需要裁决目标或更改存量状态的命令（含停止、人工续跑及现有 Worker 变更命令）和 Console 幂等路径保留由提交身份派生的 `pg_advisory_xact_lock`、锁后复核与原锁序，部分唯一约束兜底。

- [RULE-api-001] Console 与内部 API 使用统一封套：外部 `{code,msg,data,trace_id,request_id,timestamp}`；列表统一 `{items,page,page_size,total}`，`page>=1`、`1<=page_size<=100`；业务只抛 error code，`msg`/`http_status` 只来自 `config/api-messages.yaml`。

- [RULE-001] 自然语言调度的创建与关键更新必须先生成完整 Draft，再由真实用户经鉴权 surface 明确确认；模型工具上下文不能确认自身提案。确认事实绑定 owner、完整载荷 hash、目标与配置版本、有效期及唯一用户动作引用，确认与配置生效、首次幂等响应同事务提交。幂等重放先于已消费或过期 Draft 检查；更新以 Draft 冻结版本 CAS，冲突不得覆盖配置或消耗确认。

- [RULE-002] SKILL_PLAN 必须按 invocation_contract.invocation 校验调用通道与参数：argv 只支持长选项（boolean 为存在型开关），argv 与 stdin 只能使用声明的通道，未知/重复/--help/--version/缺必填必须拒绝；能否为空由 schema.required 决定；SKILL:<uuid>:* 必须返回 allowed_values，裸 tools_allow=* 保持合法。

- [RULE-003] Draft 创建/更新必须同步执行调度预检（依赖、通道、渲染后 schema、Snapshot）；预检不得执行 Skill、不得创建 Execution/Fire/Revision/投递，失败不得落 Draft。

- [RULE-004] Draft Confirm 必须用当前依赖与下一次触发重跑调度预检；失败不得创建或更新 Schedule；REMINDER 不参与 Skill 契约预检；并发 confirm 仍只允许一次成功。

- [RULE-005] Authoring 必须按 Skill invocation_contract 生成 SKILL_PLAN 并选择 argv/stdin 通道；缺必填业务值只向用户提一个业务问题，禁止静默降级为 AGENT_TURN；技术参数错误必须作为结构化字段错误返回给 agent。

- [RULE-006] Operation owner 恢复视图按 tenant + execution + call_id 返回冻结 arguments/input_hash/status/task_id；只对受信内部调用方开放；缺失/越权 404；用于幂等补齐执行载体。

- [RULE-007] 二进制执行导出必须先完成最终裁剪，并由同一份最终报告生成 summary、CSV 与响应头；事件预算和所请求格式的成品字节预算以导出设置为准。精确总量不可得时显式标未知，已观察到的遗漏只能作为下界。执行未终结或包被截断时标记不完整。

## Conventions

- **创建重试与停止重试**（RULE-api-002）
  - ✅ 并发创建遇到目标唯一冲突时，回滚本次变更，核实归属和指纹后重放首次回执。重试停止命令时，先锁定提交身份再复查首次决定。
  - ❌ 用任务现态重建创建回执，或在重试停止命令时重新选择当前运行。

记忆命令按永久命令身份重放。✅ `UNIQUE(tenant_id, command_id)` + Scope→command advisory 锁 + 同事务 history/receipt，跨 endpoint 碰撞明确拒绝；❌ 记忆回执按 endpoint 分配新身份、允许软删重开，或事实提交后再写回执。

列表封套适用于**所有**列表端点，包括子资源列表（`/{parent}/{id}/items`）；返回裸数组会导致前端 Page 解析失败（`page.items` 为 undefined、表格恒空——05 指定用户 Tab 真实事故）。

✅ 子资源列表分页：

```python
items, total = await service.list_grants(tenant_id, skill_id, page, page_size)
return ok(catalog, paginate(items=[...], page=page, page_size=page_size, total=total))
```

❌ 裸数组：

```python
return ok(catalog, [item.model_dump() for item in items])   # 前端 Page<T> 解析为 undefined
```

服务底座统一复用 api-kit 原语，业务代码不得自建同类机制：

| 原语 | 用途 |
|---|---|
| `install_api_foundation(app, ...)` | 上下文中间件 + 统一异常/Envelope + `MessageCatalog` |
| `install_console_security(app, session_verifier, role_resolver)` | 会话校验（401 `UNAUTHORIZED`）与角色依赖（403 `FORBIDDEN`）|
| `install_health_probes(app, readiness_checks)` | `/healthz` 与 `/readyz`（依赖缺失返回 503）|
| `validate_startup(settings, engine, artifact_store)` | 配置/迁移到 head/存储挂载校验，失败快速退出 |
| `write_config_audit(session, ...)` | 业务同事务写 `control.config_audit_log`，Secret 键值不落盘 |

✅ 正确（装配共享底座，由 api-kit 统一行为）：

```python
install_api_foundation(app)
install_console_security(app, session_verifier, role_resolver)
install_health_probes(app, {"db": engine_probe})
await validate_startup(settings, engine, artifact_store, migrations_dir=...)
```

❌ 错误（自建探针/校验/审计，绕过 api-kit）：

```python
@app.get("/healthz")
async def healthz():          # 自建探针，缺少依赖态 503 与统一实现
    return {"ok": True}
```

- `message_args` 只有在 YAML 模板包含对应 `{placeholder}` 时才会渲染；通用错误码（如 `COMMON_CONFLICT`）不得承载需要展示给用户的细节。需要展示细节（引用数、字段名等）时必须登记专用错误码与中英文模板。

✅ 专用错误码 + 占位符：

```yaml
MODEL_IN_USE:
  http_status: 409
  messages:
    zh-CN: "模型被 {agent_count} 个 Agent 引用，无法删除"
    en-US: "Model is referenced by {agent_count} agent(s)"
```

❌ 用通用码携带细节，前端只能看到通用文案：

```python
raise AppError(ErrorCode.COMMON_CONFLICT, message_args={"agent_count": 3})
```

SSE 流式接口（Runtime `/v1/runs`）契约（等待中的 Run 由普通 `POST /v1/runs` 消息作为答案续跑）：

- 事件先写入 `canonical_event` 再输出，SSE 帧沿用已持久化的 `seq`/`timestamp`（禁止按连接自增）；`run.created` 同样先落库。
- 按 submission 重放：同 `Idempotency-Key` 命中时按已落库事件重放，不分配新序号、不重新执行；未结束的流可续订，重放结束于持久化终态事件。
- 心跳注释帧 `: heartbeat` 不带 event/seq、不计入序号；断流不写伪造终态，Run 交由 Reaper 按租约回收。

✅ 先落库再输出（沿用持久 seq）：

```python
seq = await EventWriter(session).append(..., stream_type="message.delta", payload={"delta": chunk})
yield ExecutorEvent(type="message.delta", data={"delta": chunk}, seq=seq, timestamp=ts)
```

❌ 生产路径每连接自增序号（resume 会从 1 重排，重放无法对齐；`SseEmitter` 的连接内递增只服务无 `event.seq` 的合成/测试事件，见 `apps/agent-runtime/src/muad_agent_runtime/application/sse.py`）：

```python
self._seq += 1          # 生产路径的连接内计数器，不来自 canonical_event
yield ExecutorEvent(type="message.delta", data={"delta": chunk})
```

成功码是**字符串 `"0"`**，且 `config/api-messages.yaml` 的码集合与 `ErrorCode` 枚举**双向一致**（`packages/api-kit/src/muad_api/response.py`、`tests/test_error_catalog.py`）：`ErrorCode` 里有的码必须在 catalog 登记，catalog 里的码（除 `"0"`）也必须在 `ErrorCode` 里存在。

- **catalog 硬校验**：每个码必须有 `zh-CN` 与 `en-US` 文案、`http_status ∈ [100,599]`，且 `COMMON_INTERNAL_ERROR` 必须存在（`packages/api-kit/src/muad_api/catalog.py`、`tests/test_error_catalog.py`）。
- **未登记 code 的兜底语义**：HTTP 500 + `code` 原样回显 + `msg` 回退「系统内部错误」（`tests/acceptance/test_foundation_api_envelope.py`）。

✅ 成功封套：

```python
return ok(catalog, data)          # code == "0"
```

❌ 任一侧多/少一个 code：`catalog.codes() - {'0'}` 与 `ErrorCode` 对不上即测试红。

关联头口径（`packages/api-kit/src/muad_api/middleware.py` 的中间件；前端发送侧 `apps/console-platform/frontend/src/api/client.ts` 的请求拦截器）：

- **入站**：`X-Request-Id`（缺失则生成）、`X-Trace-Id`（缺失时可由 `traceparent` 推导，再缺失回落 request_id）、`X-Locale`（或 `Accept-Language`）。
- **出站回写**：`X-Request-Id`、`X-Trace-Id`、`Content-Language`、`Vary`。

错误文案硬编码三禁（机检 `scripts/check_error_message_hardcode.py`，扫描 `apps/` 与 `packages/` 下全部 `*.py`）：

- 禁 `HTTPException(detail="字面量")`；
- 禁 `{"msg": "字面量"}`；
- `AppError("CODE")` 传入裸字符串时，该 CODE 必须在 catalog 登记，否则即红。

✅ `raise AppError(ErrorCode.MODEL_IN_USE)`　❌ `raise AppError("MODEL_IN_USE")`（该码未登记即红）。

分页常量在 contracts **二次声明**：`packages/contracts/src/muad_contracts/channel.py` 复刻 `DEFAULT_PAGE_SIZE=20` / `MAX_PAGE_SIZE=100`（注释说明 contracts 是独立包，不反向依赖 api-kit）。

✅ 两处同值；❌ 只改 api-kit 一处会让走 contracts 校验的内部渠道列表越界。

api-kit 原语清单（上表之外的其余共享原语，同样禁止业务代码自建）：`require_internal_service` / `INTERNAL_SERVICE_HEADER`、`require_session` / `require_roles`（`packages/api-kit/src/muad_api/security.py`）、`install_metrics` / `declare_metric` / `inc_counter`（`packages/api-kit/src/muad_api/metrics.py`）、`database_readiness` / `ReadinessDetail`（`packages/api-kit/src/muad_api/probes.py`）。

`/internal/*` 的**每个业务路由**都要有服务身份门控（2026-10-06 评审 #1）：这些端点的租户与 actor 都从请求头取，只有先确认调用方是受信服务（Runtime / Console / 网关）之后，那些头才谈得上「可信上下文」。门控在连线上有两份实现——api-kit 的 `require_internal_service`（Runtime/Worker/Gateway 侧）与 Console 的 `require_service_identity`（`application/runtime_credentials.py`，由 Console 的全部 `/internal/runtime/*` 与 `/internal/v1/platform-settings` 使用）；二者只做同一件事（校验 `X-Internal-Service`），新增路由必须挂其中之一。路由可以按路由器挂（`APIRouter(dependencies=[Depends(require_internal_service)])`）或按端点挂（`InternalServiceDep`），但**不能有例外**——只给 `/internal/admin/*` 加门控、把业务路由留在外面，等于任何能连上内网端口、知道目标租户/资源 id 的人都能读、建、取消别人的东西。

✅ 路由器级门控，一处生效全部端点：

```python
router = APIRouter(
    prefix="/internal/tasks",
    tags=["tasks"],
    dependencies=[Depends(require_internal_service)],
)
```

❌ 只在 Admin 面做门控，业务路由裸奔：

```python
admin = APIRouter(prefix="/internal/admin/tasks", dependencies=[Depends(require_internal_service)])
tasks = APIRouter(prefix="/internal/tasks")     # 同样的租户/actor 头，却没有门控
```

`write_config_audit` 的**租户归属不得取自请求头**（2026-09-28 收口）：`tenant_id` 缺省时只回落部署默认租户，**不再**回落 `current_tenant_id()`——后者是中间件从 `X-Tenant-Id` 写入 contextvar 的值（客户端可任意改写）。读数据还能靠租户谓词兜，而审计归属被污染是合规问题：会产出「调用方自选租户」的审计行。

**规范化 JSON 只认严格 JSON，且语义 ↔ 文本必须一一对应**（2026-10-07）。指纹/确定性键的口径唯一实现是 `muad_contracts.canonical.canonical_json`（`sort_keys` + 紧凑分隔符 + `ensure_ascii=False` + **`allow_nan=False`**），**不接受** `default=str` 之类的兜底。这条规矩有两面，两面都会出血：

- **漏**（键少了决定性输入）⇒ 复用别人的结果：`RULE-api-002` 要求判别键含 `endpoint`/`tenant_id`；
- **多**（键含了良性变化的输入）⇒ 把良性重试判成 `IDEMPOTENCY_MISMATCH`：投递指纹**不含正文文案**，因为 Worker 每次尝试都按当前 locale 重渲染它（`apps/im-gateway/src/muad_im_gateway/api/delivery.py` 的 `_fingerprint`）。

Python 的三个陷阱要一起堵：`sort_keys`（键序）、`allow_nan=False`（`json` 默认既接受也生成 `NaN`/`Infinity`——不同的 NaN 会序列化成同一个 `"NaN"`，两份语义不同的载荷拿到同一个键；这串文本写进 `jsonb` 还会被 PostgreSQL 直接拒 ⇒ **用户拿 500 而不是 422**）、**不用** `default=str`（`date(2026,1,1)` 与 `"2026-01-01"` 会撞成同一个键）。自由形态字段（`input`/`execution_snapshot`/`input_template`）在**契约 DTO** 上用 `ensure_strict_json` 拒一次，别指望持久层兜底。

✅ 边界即拒（契约里的 `field_validator`，非有限数 → 422 `COMMON_VALIDATION_ERROR`）：

```python
@field_validator("input", "execution_snapshot")
@classmethod
def _strict_json(cls, value: dict[str, Any]) -> dict[str, Any]:
    return ensure_strict_json(value)
```

❌ 让 `NaN` 穿过 DTO 与指纹，直到 `INSERT ... input_json::jsonb` 才炸（`invalid input syntax for type json`）⇒ 调用方的错报成 500。

✅ 调用方显式传 `tenant_id=`（用户态路由请传**账号租户**）；❌ 省略 `tenant_id` 并依赖 `current_tenant_id()` 兜底。

密码策略违规的错误码**统一为 `COMMON_VALIDATION_ERROR`（422）**，不因"被哪一层拦住"而分叉（2026-10-05 收口，实例：platform-settings 的收口期修正）。密码长度其实有**两个下界**：DTO 的绝对下界（`MIN_PASSWORD_LENGTH_FLOOR=8`，低于它 pydantic 直接 422）与平台策略下界（`auth.min_password_length`，`[8, 策略)` 由服务层判定）。两者必须返回**同一个码**，且 `create_account` 与 `change_password` 一致。

✅ 服务层策略校验抛校验错，与 DTO 的 422 同码：

```python
if len(password) < policy.min_password_length:
    raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)   # 与 DTO 下界同码
```

❌ 服务层抛 `COMMON_BAD_REQUEST`（400）：

```python
if len(password) < policy.min_password_length:
    raise AppError(ErrorCode.COMMON_BAD_REQUEST)        # 同一违规两个码
```

**为什么这条值得写下来**：平台策略可配之后下界可以下调，拦截点会悄悄从 DTO 挪到服务层——同一个输入从 422 变成 400，而没人决策过；下游最省事的处置恰好是改验收迁就实现。两个桶同码让这种漂移发生不了。

- Agent 更新的 `name/instructions/model_id/runtime_config/enabled` 可省略但不可显式 null；`description` 可清空为 null。创建与更新的 `runtime_config` 在 DTO 用 `ensure_strict_json` 递归拒绝非有限数，创建指纹复用 `canonical_json`。
  - ✅ `{"expected_revision": 1, "description": null}`；❌ 必填字段 null 或嵌套 NaN/Infinity 穿过请求边界，直到 JSONB 写入才返回 500。
  - 机检：`tests/console_platform/test_agent_input_validation.py`。

## Avoid

- 违反上述任一规则的实现必须修复；与此 Spec 冲突的文档以本 Spec 与 `docs/` V1.4 为准。

## Applied Deltas

- {"source":"2026-11-15/scheduled-task-v2/scheduled-task-v2.md#TASK-012#DELTA-001","op":"add","rule":"RULE-001","payload_sha256":"6814a17bac83f67dc716b4b7efcf523951c33515e4d4b64a0bf465a51c1e18da","at":"2026-11-16T05:09:15.751Z"}

- {"source":"2026-11-20/scheduled-skill-invocation/scheduled-skill-invocation.md#TASK-002#DELTA-002","op":"add","rule":"RULE-002","payload_sha256":"fe4614e8a49371a80988fc871416025d7011f82ef58dcb57032df4308e8da884","at":"2026-11-20T13:18:06.407Z"}

- {"source":"2026-11-20/scheduled-skill-invocation/scheduled-skill-invocation.md#TASK-003#DELTA-003","op":"add","rule":"RULE-003","payload_sha256":"b5d600bb632ae5957a8b72084c3768293dea1782ef11e9b21787f8330781cb96","at":"2026-11-20T13:18:06.407Z"}

- {"source":"2026-11-20/scheduled-skill-invocation/scheduled-skill-invocation.md#TASK-004#DELTA-004","op":"add","rule":"RULE-004","payload_sha256":"e885270e62abd6bb7e3925bb928cb00c36c632ebd0dcd05e9c9a8a9336a03c86","at":"2026-11-20T13:18:06.407Z"}

- {"source":"2026-11-20/scheduled-skill-invocation/scheduled-skill-invocation.md#TASK-006#DELTA-006","op":"add","rule":"RULE-005","payload_sha256":"acc7708c02737f260b09d8b9ea3a57422cee78f00e55935845eabe9125fa8a6c","at":"2026-11-20T13:18:06.407Z"}

- {"source":"2026-11-21/agent-execution-contracts/agent-execution-contracts.md#TASK-004#DELTA-001","op":"add","rule":"RULE-006","payload_sha256":"e3df33851fea6eed5d4f5fef3ee82fb4d1977d1014b23b1ba6777598f4affcf5","at":"2026-11-28T01:04:28.947Z"}

- {"source":"2026-12-07/chat-export-and-skill-files/chat-export-and-skill-files.md#TASK-009#binary-export-finalization","op":"add","rule":"RULE-007","payload_sha256":"13173b291506004a70634c1ae2eb7f32cbd4dcaf08a73e82663873d586affe65","at":"2026-12-08T13:14:28.201Z"}

- {"source":"2026-12-27/database-sql-performance/database-sql-performance.md#TASK-004#DELTA-001","op":"update","rule":"RULE-api-002","payload_sha256":"112ca3f2b85844eb7920371c82f691070d89ef5ebb309120c217c285cb0b4605","at":"2026-12-29T02:03:17.409Z"}
