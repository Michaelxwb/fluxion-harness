---
{
  "description": "模型定义与模型池",
  "next_rule": 4
}
---

# harness-model

## Rules

- [RULE-model-001] `model_definition` 不设 `is_default`；每个 Agent 必须显式保存 `model_id`，不存在平台默认模型回退；模型调用只允许 OPENAI 兼容协议。

- [RULE-002] 模型实时容量/调度/租约由 Runtime 的 Redis 同租户 hash tag Lua 原子实现；所有脚本访问的 key 必须由 contracts 显式列入 KEYS 且同 slot，脚本内不得动态拼 key；PG 保留模型配置、凭据、不可变审计与精简 model_call_evidence，renew 不写 PG；attempt 幂等只保证至 max(settled_at+最小保留期, deadline+结算宽限)，不得用更晚 deadline 延长或超原 deadline 新预占；Redis 控制态丢失必须按 READ COMMITTED 配置行恢复栅栏与两个 PG 读取集合重建，PG 终态提交前必须校验身份/状态/证据合法，不能依赖提交后的 Lua 拒绝来阻止污染。

- [RULE-003] 模型执行快照中的凭据版本必须来自实际凭据记录（model_credential.revision）；模型池成员关系版本（model_deployment.revision）不得替代凭据版本。凭据冻结引用解析与 API-09 版本校验必须使用同一凭据版本事实源。

## Conventions

- 模型批量测试为 Console 侧 OpenAI 兼容探测：`GET {base_url}/models`（Bearer `api_key`），404/405 回退最小 chat（`max_tokens=1`）；超时与并发由探测配置定义，禁止接入 Runtime 的模型调用实现（`ModelGateway` 只被 `tests/agent_runtime/test_model_recovery.py` 导入、不在生产链路；Runtime 真实调用链是 `apps/agent-runtime/src/muad_agent_runtime/application/executor.py` 的 `AuditedModelProvider` 包 `OpenAICompatibleProvider`）。
- `enabled=false` 短路为 `FAILED + MODEL_DISABLED` 且不发请求；401/403 → `CREDENTIAL_MISSING`；超时/连接失败/5xx → `MODEL_UNAVAILABLE`；其它 → `COMMON_INTERNAL_ERROR`；单项失败不改变整体 HTTP 200。
- 批量测试只更新 `last_test_status/last_test_at`，不递增 `revision`、不写 `model_invocation_audit`、不产生计费/上下文语义。
- **`protocol` 创建后不可变更**：`PUT /api/v1/models/{id}` 带 `protocol` 或改 `key` 均返回 422 `COMMON_VALIDATION_ERROR`（`tests/console_platform/test_models_api.py` 的 PUT 用例）。✅ 只更新 `name/model_id/provider_key/params/enabled` 等可变字段；❌ 让 `protocol` 可改（同一模型的存量大面积调用语义会无声切换）。`base_url`/`api_key` 已不在 `model_definition` 上（0027 物理删除），连接与密钥只能经成员凭据改。
- **429 走有界重试而非直接失败**：provider 遇限流抛 `ModelRateLimitedError(retry_after=...)`（`packages/agent-core/src/muad_agent_core/model/openai_provider.py` 的流式与完整调用两处 raise），`ModelGateway` 按 `retry_after` 或 `base_delay * 2**attempt` 指数退避，超过 `max_retries` 或逼近 deadline 才抛 `MODEL_UNAVAILABLE`（`apps/agent-runtime/src/muad_agent_runtime/application/model_gateway.py`）。✅ 退避有上界（重试次数 + deadline 双约束）；❌ 无界重试或把 429 当终态失败。
- **4xx 归一化前留下安全原因**：上游拒绝请求时用户只看到 `MODEL_UNAVAILABLE`，执行链必须在归一化前记录 status 与 `type/code/param` 级原因（不透传 message/正文）。✅ 能定位请求形状错误；❌ 只留归一化错误码，事后无法判断是消息序列、参数还是鉴权问题。
- **池化预占的输出预算是模型配置事实，不是用户请求参数**：`params.max_tokens` 必须是正整数；缺失/非法时 `reserved_tokens_for` 抛 `MODEL_OUTPUT_BUDGET_INVALID`（Runtime 带模型/Run 日志），不落 `COMMON_VALIDATION_ERROR`。✅ 用户看到「联系管理员补齐输出预算」并能定位到模型定义；❌ 让 IM 用户看到「请求参数校验失败」——用户的消息没问题，要改的是模型配置（`apps/agent-runtime/src/muad_agent_runtime/application/executor.py`）。

模型池与容量（model-pool-control，0021/0022/0027）：

- **逻辑模型、成员与凭据是三层，密钥只存凭据表**：`model_definition` 只声明 `provider_key`/型号/参数，`model_deployment` 是「逻辑模型 ↔ 物理凭据」的成员行，明文密钥只在 `control.model_credential.api_key`（`api_key_digest` 仅用于去重）。同一凭据在**同一模型下**只能挂一次；成员、模型、凭据必须同租户（复合 FK）。✅ 新增成员走 `model_deployment`；❌ 把 `base_url`/`api_key` 写回 `model_definition`（列已删除）。
- **模型实时容量/调度/租约只在 Redis 同租户 hash tag Lua 中原子执行**：所有 key 由 contracts 显式构造并列 `KEYS` 且同 slot，禁止脚本动态拼 key；`reserve` 的 PG 短事务只对容量相关配置行 `FOR SHARE` 复核并提交最小 `model_call_evidence` 后才返回 allocation；`renew` 只读 Redis（零 PG evidence 写）；调度选择/dispatch 计数在 Redis Lua 中完成，PG 不再有 `model_capacity`/`model_dispatch_state`/`model_call_lease` 热行。✅ 通过 `muad_contracts.model_control` 构造显式 KEYS + 同 slot 校验、reserve 证据提交后才发上游；❌ 继续用 `ModelCapacityService` 两个 PG 短事务/锁内联网、手拼 key、在脚本里动态派生 key 或把实时计数落回 PG。
- **共享额度组/凭据的降额或新开限流维度必须先排空（Redis live/UNKNOWN）**：Console 在 PG 配置行 `FOR UPDATE` 事务内仅按既有 `requires_drain` 规则检查 Redis `live:cred`/`live:group` 与 `unknown:index` 并校验 `meta.control_state=READY`；Redis 不可用/缺失/`AUTO_RECOVERING` 时 fail-closed；扩容、同目标密钥轮换、紧急停用不因在途调用阻塞；`rpm`/`tpm` 为 `None` 表示该维度不设应用内限流（不是零额度）。删除是软删，仍被活跃凭据引用时显式冲突。✅ Console `FOR UPDATE` 后读取 Redis live 索引，控制态非 READY 时拒绝排空判断；❌ 查询 `runtime.model_call_lease` 行数/用 Redis 读不到当作无占用继续降额。

❌ 错误（越层：批量测试探测不得复用 Runtime 的模型调用实现，`ModelGateway`/`AuditedModelProvider` 均由 Runtime 持有）：

```python
await runtime_model_gateway.probe(model)  # Runtime 侧实现，Console 批量测试不得调用
```

## Avoid

- 违反上述任一规则的实现必须修复；与此 Spec 冲突的文档以本 Spec 与 `docs/` V1.4 为准。

## Applied Deltas

- {"source":"2026-12-16/runtime-pg-io-reduction/runtime-pg-io-reduction.md#TASK-002#DELTA-001","op":"add","rule":"RULE-002","payload_sha256":"d3fc4ea115fee63282ed77765ba6c5f08fb4d97d8a46ce7169c720ba92c5e9e7","at":"2026-12-18T17:59:03.847Z"}

- {"source":"2026-12-19/scheduled-task-hardening/scheduled-task-hardening.md#TASK-002#DELTA-001","op":"add","rule":"RULE-003","payload_sha256":"0125b07021802f8d7a4fdebf754c651fc2390e72f684f577023f3caf9fd8ef7d","at":"2026-12-19T13:15:15.523Z"}
