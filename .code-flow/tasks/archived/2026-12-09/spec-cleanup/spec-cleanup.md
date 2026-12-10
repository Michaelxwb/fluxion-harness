---
{"version":1,"requirement":"spec-cleanup"}
---

# Tasks: spec-cleanup

<!--
全面整理 22 份 Spec：修正元数据、合并重复规则、清理实现值与过时引用。
只改规范文本，无运行时代码；规则变更通过 Spec Delta，Conventions 修正随 TASK 记录。
-->

## TASK-001: 元数据、重复规则与过时规则引用

- **Status**: done
- **Depends**:
- **Source**:
- **Scenarios**:
- **Spec-Refs**: arch/harness-arch, e2e/harness-e2e, im/harness-im, persistence/harness-data, secret/harness-secret, test/harness-test
- **Paths**: .code-flow/specs/**
- **E2E**:
- **Skip-Tests**: true
- **Skip-Reason**: 仅规范文本，无运行时代码；由 `code-flow spec learn --dry-run` 与 Spec 结构校验把关

### Tests

```json
[]
```

### Description

- 修正 `next_rule` 与实际最大编号不一致的 6 份 Spec：`memory` 2→7，`e2e`/`i18n`/`model`/`rel`/`ui-detail` 1→2。
- 合并 e2e 与 test 的重复策略：e2e 只保留浏览器设施约束，测试分层/CI 门禁归 test。
- 删除 3 条与既有规则完全重复的旧规则：persistence `RULE-006`、secret `RULE-004`、im `RULE-013`。
- arch 进程上限规则改为引用 `SharedSettings.sandbox_max_processes`，不再写死 4096。

### Checklist

- [x] 6 份 `next_rule` 修正。
- [x] e2e/test 重复策略合并。
- [x] 3 条重复旧规则删除。
- [x] arch 进程上限规则改为引用配置所有者。
- [x] `code-flow spec learn --dry-run --json` 通过，Applied Deltas 记录完整。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "update",
    "target": "e2e/harness-e2e",
    "ref": "RULE-e2e-001",
    "before": "浏览器 E2E 不再是 CI 门禁：后续需求只需输出可人工执行的场景（`S-*`/`E-*`/`B-*`），由人工在真实构建产物、真实浏览器和真实服务上验证并记录；CI 只运行 unit/integration/contract/component。现有 `e2e/` 套件保留用于本地或按需执行，不作为合并门禁；人工执行成功路径不得改写路由或 mock 业务 API。",
    "rule": "浏览器 E2E 是本地/按需验证设施，不是 CI 门禁：套件必须使用真实构建产物、真实后端与真实 DB，外部依赖只允许专用本地探针，不得 mock 业务 API；域配置、场景登记与 testid 必须从真实前端源码和注册表推导，不得写死已删除的页面/接口。测试分层与 CI 门禁口径归 `test/harness-test`，本 Spec 只约束 E2E 设施。",
    "evidence": "e2e RULE-e2e-001 与 test RULE-test-001 重复；e2e 的独立价值是浏览器 E2E 设施与域配置。test/harness-test 仍是测试分层与 CI 的唯一口径。"
  },
  {
    "id": "DELTA-002",
    "op": "update",
    "target": "arch/harness-arch",
    "ref": "RULE-013",
    "before": "沙箱启动的进程上限必须有安全默认值并可配置；当前生产使用 per-UID 上限 4096，不依赖 kubelet Pod PID 限额；Pod PID 限额作为后续可选硬化。",
    "rule": "沙箱启动的进程上限必须有安全默认值并可配置（`SharedSettings.sandbox_max_processes`，按 per-UID `RLIMIT_NPROC` 生效）；不得依赖 kubelet Pod PID 限额，Pod PID 限额只作为后续可选硬化。",
    "evidence": "`packages/common/src/muad_common/settings.py` 的 `sandbox_max_processes` 是唯一配置所有者；原规则写死 4096，违反 Spec 不写实现值的要求。"
  },
  {
    "id": "DELTA-003",
    "op": "remove",
    "target": "persistence/harness-data",
    "ref": "RULE-006",
    "before": "外部身份与入口授权分为两张表：external_identity 为用户级（唯一 (tenant_id, platform_key, identity_hash) WHERE is_deleted=false），entry_access_grant 为入口授权（唯一 (tenant_id, external_identity_id, bot_account_id) WHERE is_deleted=false）。解绑只删 grant 不删身份，编辑身份保留历史会话归属。旧 channel_identity 表不改动。",
    "evidence": "RULE-006 与 RULE-data-002 重复：RULE-data-002 的既有子条已覆盖身份/授权分表、解绑只删 grant、旧 channel_identity 不改动。"
  },
  {
    "id": "DELTA-004",
    "op": "remove",
    "target": "secret/harness-secret",
    "ref": "RULE-004",
    "before": "外部平台的验签因子（公钥、issuer、audience、salt）只存放于 Secret，不落库、不回显、不写日志。Secret 缺失或损坏只让该通道的认证返回不可用（503），不影响进程启动与其它通道；配置错误在启动期暴露为显式错误。",
    "evidence": "RULE-004 与 RULE-secret-002 重复：RULE-secret-002 的既有子条已覆盖只放 Secret、缺失只影响该通道（503）、启动期显式失败。"
  },
  {
    "id": "DELTA-005",
    "op": "remove",
    "target": "im/harness-im",
    "ref": "RULE-013",
    "before": "外部 JWT 平台接入以 ChatSurface(channel, auth_kind, entry_resolver) 抽象复用同一套 router/service：新平台只注册 surface 与适配器，不复制 handler。通道名必须参数化——任何以字面量硬编码通道名决定 Run 落库、能力分组或路由的位置都必须改为取当前 surface 的 channel。",
    "evidence": "RULE-013 与 RULE-im-006 重复定义 ChatSurface 复用；RULE-im-006 更完整（含漏改任一处的影响）。"
  }
]
```

### Log

- [2026-12-09] created
- [2026-12-09] TASK-001 finish（Skip-Tests）

## TASK-002: Conventions 实现值与过时引用清理

- **Status**: done
- **Depends**: TASK-001
- **Source**:
- **Scenarios**:
- **Spec-Refs**: arch/harness-arch, artifact/harness-skill, e2e/harness-e2e, frontend/harness-frontend, im/harness-im, mcp/harness-mcp, memory/harness-memory, model/harness-model, persistence/harness-data, test/harness-test, ui/harness-ui, ui-detail/harness-ui-detail
- **Paths**: .code-flow/specs/**
- **E2E**:
- **Skip-Tests**: true
- **Skip-Reason**: 仅规范文本，无运行时代码；由 `code-flow spec list --json` 零 diagnostics 校验

### Tests

```json
[]
```

### Description

- 移除 Conventions 中随代码/配置变化的当前值：E2E 域数量与旅程条数、验收注入值对照表、容量压测用户数、IM 会话/保留期与状态节拍默认值、Worker 投递默认值、MCP 工具数默认值、Arch 副本/共享库数量、前端“现网调用点”数量、Run 事件条数。
- 修复过时引用：`render_memory_block` → `memory_render.render_memory`；`OpenAIProvider` → `OpenAICompatibleProvider`；IM `NO_PERMISSION` → `NO_ENTRY_GRANT`/`NO_AGENT_GRANT`；附件错误码补 `ATTACHMENT_` 前缀；移除已不存在的 webchat `_draft_statuses` 跨 Schema 例；记忆测试改为现存测试文件。
- 保留 API 封套 `page_size` 上限与 UI 设计像素值：前者是接口契约本身，后者是设计基线，不是部署配置。

### Checklist

- [x] E2E/Test/IM/Worker/MCP/Arch/Frontend/UI/UI-detail 的实现值清理。
- [x] 7 处过时标识符/引用修复。
- [x] `code-flow spec list --json` 零 diagnostics，`next_rule` 无冲突。

### Log

- [2026-12-09T16:03:25.368Z] started tests=4f53cda18c2b

### Verification

- 2026-12-09T16:03:25.452Z SKIPPED commands=0/0 executed=0 deduped=0 tests=4f53cda18c2b head=9432ecef6071 dirty=0 reason=仅规范文本，无运行时代码；由 `code-flow spec list --json` 零 diagnostics 校验
