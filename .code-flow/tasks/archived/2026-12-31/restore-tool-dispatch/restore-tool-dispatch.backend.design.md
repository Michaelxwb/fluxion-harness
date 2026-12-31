---
{"design_template":"full","requirement":"restore-tool-dispatch"}
---
# restore-tool-dispatch 后端设计

> 文档版本：v0.1 · 2026-12-31 · 草稿，随 PRD v0.3 直接进入实现

## 1. 文档控制

| 角色 | 责任 |
|---|---|
| 开发负责人 | 共享 Agent Core、Console backend、测试 |
| 测试负责人 | 单元与集成回归，人工场景由验收人员执行 |

## 2. 需求分析

### 2.1 需求概述

目标是恢复 PR #59 的新调用派发规则，修复 PR #80 在 `b69a5b2a5` 中重新引入的“未确认写入按目标拦截”问题，并阻止两个租户级导出 Skill 保存无效的 `ALL` 配置。

### 2.2 功能方案

| 功能 | 方案 |
|---|---|
| FEAT-01/02 | `AgentRunner._dispatch_gate` 只保留安全读拒绝和宿主拥有的 `ask_user` 门禁。未确认写仍记录到 `FailureState`，但不作为新调用的派发拒绝条件。|
| FEAT-03 | 保留 `retryable=false` 原调用不可自动重试、停止未确认/执行权丢失/预算耗尽等硬停止，以及 `max_identical_failures` 收口。|
| FEAT-04 | `execution-export`、`usage-data-export` 仅允许 `ADMIN + SELECTED`。导入和修改范围在 Service 层拒绝 `ALL`/`SYSTEM`，新增独立错误码和中英文消息。|

### 2.3 范围与边界

| 类别 | 内容 |
|---|---|
| In Scope | Agent Core 派发 gate、导出 Skill 导入/范围更新校验、错误码、现有回归测试。 |
| Out of Scope | 删除未知写证据、改变自动重试条件、改变交付去重、数据库迁移、修改普通 Skill 的 ALL 语义。 |
| 前置假设 | 既有 `SkillUserGrant`、Agent binding、审计和冻结快照可复用。 |
| 有意妥协 | 存量错误 `ALL` 不自动改库，管理员显式切换，避免旧名单静默恢复权限。 |

### 2.4 验收条件

| 规则 | 设计落点 | 场景 |
|---|---|---|
| 新调用不因历史未知投递目标重叠而被拒绝 | §3.2、§3.4 | S-01、S-02 |
| 安全读拒绝仍按范围拦截 | §3.4 | E-01 |
| 未知写记录继续保留，原调用不自动重试 | §3.4、§3.7 | S-01、E-02 |
| 同类失败达到阈值后停止 | §3.4 | B-01 |
| 两个导出 Skill 只能 ADMIN+SELECTED | §3.2、§3.6 | S-03、E-03、B-02、B-03 |

### 2.5 验证环境假设

| 维度 | 假设 | 验证方式 |
|---|---|---|
| 依赖 | Python 3.12、仓库现有依赖、测试 PostgreSQL/Redis fixture | Task 声明的 pytest 命令 |
| 测试预算 | 先跑 Agent Core、Console Skill 和错误目录相关回归，完整回归留 CI | `code-flow task finish` |
| 外部渠道 | 企微真实回执不在本地自动测试范围 | S-01/S-02 人工验收 |

## 3. 技术设计

### 3.1 修复前的行为与边界

| 维度 | 证据 |
|---|---|
| 派发入口 | `packages/agent-core/src/muad_agent_core/agent/runner.py` 的 `_dispatch_gate`，由准备执行和恢复/继续执行共用。|
| 误拦根因 | `runner.py` 的 `_blocked_attempt` 调用 `unverified_write_sources`，`b69a5b2a5` 将导出交付目标设置为 `delivery:<recipient>`，导致同收件人新文件命中旧未知写。|
| 既有安全事实 | `failure.py` 和 `recovery.py` 保存 `unknown_write_*`，`_run_prepared` 仅在写入结果已知时才评估原调用的自动重试。|
| 导出权限 | `skill_repository.py:_effective_conditions` 已要求两个特殊 key 为 `ADMIN + SELECTED`，但 `SkillService.import_skill` 和 `set_user_scope` 当前可写入 `ALL`。|
| 既有测试 | `tests/agent_core/test_runner.py` 含未知写阻断断言，`tests/console_skill/test_resolve_skills.py` 已验证特殊 key 的生效条件。|
| 不修改 | `failure.py`、`recovery.py` 的证据持久化，普通 Skill ALL，交付事务和数据库 schema。|

### 3.2 方案选型

| 方案 | 结论 | 理由 |
|---|---|---|
| 只改导出工具的写目标 | 否 | 仍保留共享 Agent Core 的错误门禁，其他 Skill/Workspace/MCP 会继续误拦。 |
| 删除全部未知写记录 | 否 | 破坏恢复、审计和安全收尾事实。 |
| 恢复 9bd67b4b9 的 gate 语义 | 采用 | 最小改动，保留读拒绝、宿主交互和失败阈值，未知写只记录不阻断。 |

### 3.3 架构设计

```mermaid
flowchart LR
  M[模型新工具调用] --> R[AgentRunner._dispatch_gate]
  R -->|读权限拒绝或宿主专属交互| D[返回 TOOL_RETRY_UNSAFE]
  R -->|未知写/其他合法调用| P[进入既有准备与派发]
  P --> H[真实工具 Handler]
  H --> F[FailureState / checkpoint / audit]
  C[Console SkillService] --> V[特殊导出范围校验]
  V --> A[(skill / artifact / grant / audit)]
```

### 3.4 模型与不变量

| 不变量 | 违反时行为 | 验证 |
|---|---|---|
| 未知写事实不得被删除 | 保留 `unknown_write_targets/operations` 及来源 | `test_failure_state.py`、恢复测试 |
| 未知写不得触发宿主自动重试 | `_run_prepared` 对结果未知的写操作跳过 `_wait_for_tool_retry` | `test_runner.py`、`test_capacity_webchat_retry_safety.py` |
| 合法新调用不得因历史目标重叠被 gate | 继续准备/派发，失败由阈值收口 | `test_runner.py`、`test_export_dispatch.py`、`test_scheduled_v2_async_resume.py` |
| 特殊导出必须 ADMIN+SELECTED | 导入/范围更新返回 `SKILL_EXPORT_SCOPE_INVALID`，事务不提交 | Console API 测试 |
| 存量 ALL 不自动转换 | 读取和撤销授权可用，改范围需管理员显式操作 | `test_resolve_skills.py` |

### 3.5 数据设计

不新增表、字段、索引或迁移。错误码注册和 `config/api-messages.yaml` 属于静态配置变更。存量数据保持原值，管理员显式修改范围并沿用现有审计。

### 3.6 接口设计

#### 函数/库接口

| 函数 | 变化 |
|---|---|
| `AgentRunner._dispatch_gate` | gate 只调用 `_blocked_read`，再处理宿主拥有的 `ask_user`，不调用 `unverified_write_sources`。|
| `SkillService.import_skill` | 解析最终 skill key 后校验特殊导出范围。|
| `SkillService.set_user_scope` | 修改前校验导出技能满足 `ADMIN + SELECTED`。|
| `SkillService.add_grant` | 同样校验来源和范围。存量 ALL 可列出和撤销旧授权，不能新增。|

#### HTTP 行为

现有 Skill 导入和范围更新接口保持路径与封套不变。特殊 key 提交 `ALL` 或非 `ADMIN` 时返回统一封套中的 `SKILL_EXPORT_SCOPE_INVALID`，中英文消息说明“执行记录/用量导出必须使用管理员来源和指定用户范围”。原 Skill、授权和审计不发生部分写入。

### 3.7 质量实现方案

| 步骤 | 失败后事实 | 可重试 | 证据 | 恢复 |
|---|---|---|---|---|
| 新工具 gate | 未进入 handler，不写外部副作用 | 可由模型继续新调用 | 现有 blocked event | 继续既有回合 |
| 未知写工具结果 | 可能已产生外部副作用 | 原调用不可自动重试，新调用按权限/预算派发 | FailureState/checkpoint/audit | 由后续结果或人工核实 |
| 导出 Skill 导入/改范围 | 校验发生在事务提交前 | 修正输入后重试 | API trace，原数据不变 | 重新提交 |

### 3.8 并发与一致性

Skill 范围修改沿用当前事务和审计写入。导出 Skill 的新校验在最终 key 与 scope 确定后、提交前执行，避免导入空 key 或中间对象绕过。Runner 只读本轮冻结 FailureState，不新增数据库访问。

## 4. 部署与运维

无数据库迁移。发布包含 Agent Core、Console backend、前端和错误消息配置。回滚为回退代码版本，存量 `ALL` 数据不被自动转换。

## 5. 风险与依赖

| 风险 | 应对 |
|---|---|
| 未知写的新调用可能重复外部副作用 | 保留原调用不可自动重试、稳定交付身份和失败阈值；人工验收确认风险。|
| 存量 ALL 切回 SELECTED 后旧名单恢复权限 | UI 明示并允许先查看/撤销 grant，不自动切换。|

未决问题：无阻塞实现的问题。`usage-data-export` 与 `execution-export` 同步修复。

## 6. 需求追溯矩阵

| 用户故事 | 功能 | 场景 | 测试 |
|---|---|---|---|
| US-01/03 | FEAT-01/02/03 | S-01、S-02、E-01、E-02 | `test_export_dispatch.py`、`test_runner.py`、`test_failure_state.py` |
| US-02 | FEAT-02/03 | S-02、E-02、B-01 | `test_runner.py`、`test_scheduled_v2_async_resume.py` |
| US-04 | FEAT-04 | S-03、E-03、B-02、B-03 | `tests/console_skill/*`、错误目录测试 |

## Spec Compliance Matrix

| Spec/Rule | 设计落点 | 场景 |
|---|---|---|
| `arch/harness-arch#RULE-003/005/006/010` | §3.4、§3.7，区分新调用、原调用重试和硬停止 | E-01、E-02、B-01 |
| `snapshot/harness-snapshot#RULE-003/005/006/007/009` | §3.1、§3.4，保留冻结证据与操作身份 | S-01、S-02、E-02 |
| `artifact/harness-skill#RULE-013` | §3.4、§3.6，特殊导出仅显式用户 grant | S-03、E-03、B-02 |
| `auth/harness-auth#RULE-auth-001` | §3.4，沿用 User→Agent→Skill→Grant 三层授权 | E-03、B-02、B-03 |
| `rel/harness-rel#RULE-rel-001` | §3.8，不用全量关系覆盖 | B-02 |
| `api/harness-api#RULE-api-001` | §3.6，统一错误封套 | E-03 |
| `test/harness-test#RULE-test-001` | §2.5、任务测试，真实边界留集成/人工验收 | 全部 |
