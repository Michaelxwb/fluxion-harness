---
design_template: lite
---
# Agent 详情关系分页与未绑定关系下拉 · 后端设计

> **文档编号**: MOD-AGENT-REL-001
> **文档版本**: v0.1
> **创建日期**: 2026-12-09
> **文档状态**: 设计评审中
> **需求来源**: `agent-detail-relation-pagination.prd.md`

## 1. 文档控制

| 版本 | 日期 | 作者 | 变更描述 |
|------|------|------|---------|
| v0.1 | 2026-12-09 | Codex | 初始后端设计 |

## 2. 需求分析

### 2.1 需求概述

| 项目 | 内容 |
|------|------|
| **模块名称** | Console Agent 关系读取 |
| **需求类型** | 功能优化 + Bug 修复 |
| **业务背景** | Agent 详情四个关系列表已支持 `page/page_size`，但前端全量加载；未绑定下拉由前端差集推导，244 规模下漏排除。 |
| **核心目标** | 四个列表稳定分页；新增 Skill/MCP/用户三个服务端 available 查询，只返回未绑定对象。 |

### 2.2 功能方案

| 功能ID | 功能名称 | 功能描述 | 优先级 | 来源 |
|--------|---------|---------|--------|------|
| FEAT-01 | 四个列表稳定分页 | 现有四个列表接口保持封套；补稳定 tie-breaker，避免相同时间跨页重复/漏行。 | P0 | US-01 |
| FEAT-02 | 三个 available 查询 | 新增 `available-skills` / `available-mcps` / `available-users`，按租户、Agent、active binding/grant 做 `NOT EXISTS`，支持 keyword/page/page_size，默认 15。 | P0 | US-02 |
| FEAT-03 | 权限与过滤一致 | Skill/MCP 查询与各自绑定点同权限；用户授权查询与 grant 同权限（ADMIN）；SYSTEM Skill 不进候选；软删关系视为未绑定。 | P0 | US-02 |

### 2.3 范围与边界

| 类别 | 内容 |
|------|------|
| **范围（In Scope）** | 三个 available 查询；四个现有列表的稳定排序；相关测试。 |
| **非范围（Out of Scope）** | 修改四个列表的分页封套/默认值；新增数据表；改写绑定/解除语义；跨页批量绑定；技能/MCP/IM 管理页。 |
| **有意妥协 / 技术债** | available 查询按类型拆三个端点，不做带 `type` 的通用端点；查询差异（SYSTEM Skill、用户权限）比抽象复用更重要。 |

### 2.4 验收条件

#### 2.4.1 功能验收场景

| 场景ID | 后端设计影响 / 备注 |
|--------|--------------------|
| S-01 | 四个列表 `page/page_size/total` 稳定；15 条分页。 |
| S-02 | 244 用户规模下 `available-users` 不返回已绑定用户。 |
| S-03 | `available-skills`/`available-mcps` 不返回已绑定对象；SYSTEM Skill 不出现。 |
| E-01 | 空结果/非法分页/越权返回明确空页或 4xx。 |
| E-02 | 跨租户 Agent/用户/对象返回 404/403，不泄露存在性。 |
| B-01 | 1,000+ 关系/用户只查当前页，不因全量加载拖慢打开。 |
| B-02 | 并发绑定后 available 查询以最新未绑定状态为准；软删关系可重新出现。 |
| B-04 | 隔离库/`pg_temp` 生成 10k 用户/9k 已绑定/1,000 关系，`EXPLAIN` 成本可接受、Sort 不落盘；允许 hash anti-join/seq scan，不强制索引，不写 dev 库。 |

#### 2.4.2 验证环境假设

| 维度 | 假设 | 验证方式 |
|------|------|----------|
| 容量 | 单 Agent 244+ 用户、1,000+ 关系；租户 10k 用户 | 查询计划 + 手工验收 |
| 依赖 | PostgreSQL、现有 Console API、ADMIN/普通账号 | 隔离环境 |
| 测试预算 | API contract + 集成测试；浏览器 E2E 只做关键旅程 | 任务文档声明 |

## 3. 技术设计

### 3.1 技术选型

| 类别 | 选型 | 说明 |
|------|------|------|
| 框架 | FastAPI + SQLAlchemy 2 async | 现有 Console |
| 数据库 | PostgreSQL | 现有 `control` schema |
| 分页 | 现有 `paginate` + `{items,page,page_size,total}` | 不新增分页协议 |
| 权限 | 现有 `CurrentAccount` / `AdminAccount` | 与绑定点一致 |

### 3.2 架构设计

```text
Console API
  ├─ GET /agents/{id}/available-skills  -> SkillService.list_available_for_agent
  ├─ GET /agents/{id}/available-mcps    -> AgentMcpService.list_available_for_agent
  └─ GET /agents/{id}/available-users   -> GrantService.list_available_for_agent
        ├─ Agent tenant/存在性检查
        ├─ NOT EXISTS active binding/grant
        └─ keyword + page/page_size
```

- 复用现有 application service，不新增独立模块。
- 四个现有列表接口只补排序 tie-breaker，不改请求/响应字段。
- 前端不传 `excludedIds`；排除完全在 SQL 内完成。

### 3.3 接口设计

#### 3.3.1 `GET /api/v1/agents/{agent_id}/available-skills`

- 权限：`CurrentAccount`（与 `POST /agents/{id}/skills/{skill_id}` 一致）。
- 查询：`page` 默认 1，`page_size` 默认 15、最大 100，`keyword` 最大 128。
- 候选：当前租户、未删除、`source != SYSTEM`、未绑定到该 Agent 的 active `AgentSkillBinding`。
- 排序：`Skill.create_time DESC, Skill.id`。
- 返回项：`{skill_id, key, name}`。
- 错误：Agent 不存在/跨租户 → `AGENT_NOT_FOUND` 或 `COMMON_NOT_FOUND`；不泄露对象存在性。

#### 3.3.2 `GET /api/v1/agents/{agent_id}/available-mcps`

- 权限：`CurrentAccount`（与 MCP 绑定点一致）。
- 候选：当前租户、未删除、未绑定到该 Agent 的 active `AgentMcpBinding`。
- 排序：`McpServer.create_time DESC, McpServer.id`。
- 返回项：`{mcp_id, key, name}`。
- 其余同上。

#### 3.3.3 `GET /api/v1/agents/{agent_id}/available-users`

- 权限：`AdminAccount`（与 `POST /agents/{id}/users/{user_id}` 一致）。
- 候选：当前租户、未删除、没有 active `AgentAccessGrant`。
- 排序：`PlatformUser.create_time DESC, PlatformUser.id`。
- 返回项：`{user_id, user_code, display_name, status}`。
- 关键词：`user_code` / `display_name` 的 ILIKE。
- 其余同上。

#### 3.3.4 四个现有列表的排序

| 列表 | 当前排序 | 调整 |
|------|----------|------|
| Agent Skills | `sort_order, Skill.key` | 已稳定（`Skill.key` 租户唯一），不改 |
| Agent MCP | `AgentMcpBinding.create_time` | 增加 `AgentMcpBinding.id`（或 `mcp_id`）tie-breaker |
| Agent Users | `AgentAccessGrant.create_time DESC` | 增加 `AgentAccessGrant.user_id` tie-breaker |
| Agent Channels | `BotAccount.create_time` | 增加 `BotAccount.id` tie-breaker |

排序只影响分页稳定性，不改变业务顺序语义；不需要迁移。

#### 3.3.5 响应封套

沿用 `api/harness-api#RULE-api-001`：

```json
{
  "code": "0",
  "msg": "成功",
  "data": {"items": [], "page": 1, "page_size": 15, "total": 0},
  "trace_id": "...",
  "request_id": "...",
  "timestamp": "..."
}
```

### 3.4 数据设计

- 不新增表/列/迁移。
- 查询依赖现有索引：
  - `control.agent_skill_binding` partial unique `(agent_id, skill_id) WHERE is_deleted=false`；
  - `control.agent_mcp_binding` partial unique `(agent_id, mcp_id) WHERE is_deleted=false`；
  - `control.agent_access_grant` partial unique `(user_id, agent_id) WHERE is_deleted=false` + `(agent_id, user_id)`；
  - `control.platform_user` 租户/删除谓词。
- `NOT EXISTS` 查询先按 Agent 缩小，再按 active 关系排除；`keyword` 只在前置过滤后应用。
- 发布前用 10k 用户/9k 已绑定/1,000 关系跑 `EXPLAIN (ANALYZE, BUFFERS)`；数据只在隔离验收库或 `pg_temp` 临时表生成，跑完删除/回滚，不写 dev 库；10k 下允许 hash anti-join/seq scan，只要总成本可接受、Sort 不落盘；只有成本超预算才补针对性索引，不预先加。

### 3.5 性能与容量

- 每页查询 = 1 次 count + 1 次 page（与现有列表一致）；不做 per-item 查询。
- `page_size` 最大 100；默认 15；前端只请求当前页。
- `available-*` 不返回已绑定对象，前端不再加载全量做差集；244/1,000 规模下请求量从 O(n) 降到 O(page)。
- 排序 tie-breaker 不改变索引使用；`create_time` 与主键组合排序可能增加一次小排序，数据量在页级可接受；必要时按实际 `EXPLAIN` 调整。

## 4. 风险与依赖

| 风险 | 影响 | 缓解 |
|------|------|------|
| `NOT EXISTS` 在 10k 用户下变慢 | 下拉搜索慢 | 现有关系索引 + 按 Agent 前置过滤；EXPLAIN 验证；必要时补索引 |
| 排序 tie-breaker 改变既有顺序 | 列表顺序轻微变化 | 只作为相同时间下的稳定次序；业务不依赖具体顺序 |
| 三个端点重复查询逻辑 | 维护成本 | 按类型保留差异（SYSTEM Skill/用户权限）；不强行抽象通用端点 |
| 权限与列表不一致 | 越权读取 | Skill/MCP 用 CurrentAccount、用户用 AdminAccount；与绑定点一致；补 403/404 测试 |

**依赖**：现有四个列表接口；现有 `agent_skill_binding`/`agent_mcp_binding`/`agent_access_grant`/`platform_user`；现有 `paginate` 封套。

## 5. 测试建议

- `tests/console_platform/test_agent_skill_bindings.py`：available-skills 分页、SYSTEM 排除、已绑定排除、软删恢复。
- `tests/console_platform/test_agent_mcp_bindings.py`：available-mcps 同上。
- `tests/console_platform/test_agent_user_grants_api.py`：available-users 分页、keyword、ADMIN 权限、跨租户 404、已绑定排除。
- `tests/console_platform/test_agent_channels_api.py`：channel 列表 tie-breaker/分页稳定性。
- 新增 `tests/console_platform/test_agent_available_relations_api.py`：三个端点契约、权限、空页、稳定排序。
- 查询计划：在隔离验收库或 `pg_temp` 临时表生成 10k 用户/9k 已绑定/1,000 关系，`EXPLAIN` 后删除/回滚；记录计划形态、总耗时、Sort 是否落盘，不写 dev 库。
