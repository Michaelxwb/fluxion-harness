---
design_template: full
---
# 出站目标分页与 Session 请求追踪 · 后端设计

> 2026-12-06 · 设计评审中

## 1. 文档控制

| 版本 | 日期 | 作者 | 变更描述 |
|------|------|------|---------|
| v0.1 | 2026-12-06 | Codex | 基于用户确认补齐后端设计 |

## 2. 需求分析

### 2.1 需求概述

| 项目 | 内容 |
|------|------|
| **模块名称** | 出站监控与平台 Session 获取 |
| **模块ID** | MOD-AUDIT-EGRESS-SESSION |
| **所属系统/产品线** | Fluxion Console / Runtime / Worker / Platform SDK |
| **需求类型** | 功能优化与可观测性增强 |
| **核心目标** | 提供完整出站聚合分页，并把 Session 登录/校验请求的 TraceId 发给业务平台。 |

### 2.2 痛点与价值

Overview 查询中的 `egress_top` 固定 `LIMIT 10`，出站管理复用该结果，因此只能看到 Top 10。Fluxion 的 `MSSAdapter` 使用 httpx 发起登录、CSRF 与健康校验，当前请求没有把 TraceId 发给业务平台。

### 2.3 功能方案

| 功能ID | 功能名称 | 技术方案 | 来源 |
|--------|---------|---------|------|
| FEAT-02 | 出站完整分页 | 从 Overview 快照中拆出租户范围的 EGRESS 目标分页查询。按时间窗、平台、方法和 URL 聚合，返回统一 `{items,page,page_size,total}`，去除 SQL 固定 Top 10。 | US-02 |
| FEAT-03 | Session 请求 TraceId | 在 `MSSAdapter._send` 统一入口为登录、CSRF、健康校验请求生成新的 UUID v4 TraceId，并将 TraceId 写入发往业务平台的 `TraceId` 头。发送沿用现有出网路径。经共用出网传输层发送时，审计记录同一 TraceId。 | US-03 |

### 2.4 范围与边界

| 类别 | 内容 |
|------|------|
| **范围** | 出站目标分页读 API、MSSAdapter Session 请求 TraceId、对应单元/集成测试。 |
| **非范围** | 新增 Session HTTP 服务、修改 Unix socket CLI 成功响应结构、改变 Redis Session key/TTL、改变 MSSP/MSSW 登录协议、历史审计回填。 |
| **前置假设** | 业务平台接收并记录 `TraceId` 请求头。 |
| **有意妥协 / 技术债** | Session 请求的 CLI/broker `request_id` 与发给业务平台的 TraceId 是两层关联字段，本次不强行合并成同一个值。业务平台排查以 TraceId 为主，执行期协议排查继续使用 request_id。 |

### 2.5 验收条件

#### 2.5.1 业务规则与约束

| ID | 类型 | 描述 | 验证场景 |
|----|------|------|---------|
| RULE-02 | 系统约束 | EGRESS 明细和出站聚合分页均按租户、软删除和稳定时间/ID 顺序查询。 | S-02、B-01 |
| RULE-03 | 可观测性 | 每次 Session 登录/校验请求发往业务平台时有新的 TraceId，失败不回退到无 TraceId 请求。 | S-04、E-02 |

#### 2.5.2 功能验收场景

| 场景ID | 设计影响 / 备注 |
|--------|----------------|
| S-02 | 出站聚合 API 返回超过十条目标并支持分页，数据不受 Overview Top 结果影响。 |
| S-04 | Session 成功获取时平台服务能看到 TraceId，Fluxion 执行日志提供同一 TraceId，经共用出网传输层发送时亦可查审计。 |
| E-02 | Session 登录/健康校验返回失败时，错误仍脱敏且不产生无 TraceId 重试。 |
| B-01 | 总数跨页或切换页大小时，分页 total、offset 和稳定排序一致。 |

### 2.5.4 验证环境假设

| 维度 | 假设 | 验证方式 / 参数 | 不满足时 |
|------|------|----------------|---------|
| 容量 | 测试夹具包含超过十条不同的 EGRESS 聚合目标。 | Console integration fixture。 | 记录未覆盖长列表风险。 |
| 依赖 | PostgreSQL 中可读 `runtime.egress_audit`。 | 现有 Console 平台测试夹具。 | 由测试负责人补齐 fixture。 |
| 外部平台 | 使用可记录 TraceId 的 HTTP 测试平台验证请求头。 | SDK adapter test server。 | 只能完成 contract，不宣称真实业务平台验收。 |
| 测试预算 | 后端 unit/integration 纳入 TASK 声明，真实 MSS 和浏览器 E2E 独立人工执行。 | 任务文档与项目验收规则。 | 记录缺失证据。 |

## 3. 技术设计

### 3.1 方案选型

| 决策点 | 选择 | 被否决项 | 理由 | 可逆性 |
|--------|------|---------|------|--------|
| 出站完整列表 | 新增分页查询服务，Overview 保留摘要 | 将 Top 10 上限调大或返回无界数组 | 无界响应仍不能支持完整浏览，且会放大 Overview 查询。 | 易 |
| Session TraceId | MSSAdapter 统一发送边界注入 | 仅修改 Skill requests hook | hook 不覆盖 httpx Session 登录/校验请求。 | 易 |

### 3.2 架构设计

```mermaid
flowchart LR
    F[MSSAdapter._send] --> G[PlatformBudgetScope]
    G --> H[TraceId + business platform request]
    F --> L[执行日志]
    G -->|使用共用出网传输层| D[runtime.egress_audit]
    I[Console egress API] --> J[分页聚合查询]
    J --> D
```

EGRESS 明细继续从 `runtime.egress_audit` 投影。Session 请求的 TraceId 进入业务平台的请求头、执行日志和共用出网传输层中已发送请求的审计事件。

### 3.3 数据设计

- 不新增表，不新增迁移。
- 出站分页的聚合键为租户范围内的目标 URL、请求方法和平台标识。`total` 对聚合行计数，不对原始请求计数。原始请求次数和阻断次数保留在 item。
- Session TraceId 为每次平台登录、CSRF 获取和健康校验请求各生成一个新的 UUID v4。相同 session acquire 中的多次请求不复用同一个业务 TraceId。

### 3.4 接口设计

#### 出站分页接口

```text
GET /api/v1/egress/targets?page=1&page_size=10&days=7
```

响应数据使用项目统一分页封套，`items` 包含 `platform_name`、`method`、`url`、`request_count`、`blocked_count`，并返回 `page`、`page_size`、`total`。服务端校验页大小范围，页面提供 10、20、50、100 四档。

#### Session 请求

平台登录/校验请求不新增对外接口。`MSSAdapter._send` 负责统一生成 TraceId 并写入发往业务平台的 `TraceId` 请求头，失败沿用现有 `PlatformAuthError` 脱敏 detail。`session-manager` CLI/broker 的 stdout/stderr 契约不改变。

### 3.5 质量实现方案

- 查询参数全部绑定，分页 count 与 page 使用同一过滤片段和同一聚合键。
- Session TraceId 生成放在发送边界，重试每次发送重新生成。任何请求异常都保留现有失败码和可重试属性。
- 测试覆盖跨租户隔离、Top 10 以上分页、TraceId 每次唯一、平台请求失败时无凭据泄露。

## 4. 部署与运维

### 4.1 部署架构

沿用现有 Console、Agent Runtime、Agent Worker 和 Platform SDK 部署单元。不新增服务、端口或配置项。

### 4.2 发布与回滚

代码发布可独立回滚。出站分页不改变已落库数据。MSSAdapter TraceId 变更回滚后只影响新 Session 请求的可追踪性，不修改 Redis Session 内容。

### 4.3 监控告警

沿用现有 EGRESS audit、平台请求失败日志和 TraceId 查询能力。新增 `mss_session_request` 日志记录平台 key、请求阶段和业务 TraceId。错误码和脱敏诊断使用原有路径。

### 4.4 数据迁移

无数据库迁移。历史数据按现有 `task_event`、`run_record` 和 `egress_audit` 查询即时投影，缺少关联事实时按空状态展示。

## 5. 风险与依赖

| 风险/依赖 | 影响 | 应对 |
|-----------|------|------|
| 业务平台不回显 TraceId | 只能在业务平台日志中检索发送的 TraceId。 | 记录请求发送的 TraceId，人工验收以业务平台日志检索结果为准。 |
| EGRESS 聚合目标数量较大 | count 与聚合查询成本上升。 | 复用时间窗过滤、聚合字段索引和服务端分页。 |

## 6. 需求追溯矩阵

| 需求 | 设计落点 | 场景 |
|------|----------|------|
| FEAT-02 | `/egress/targets` 服务端聚合分页 | S-02、B-01 |
| FEAT-03 | `MSSAdapter._send` 统一注入 TraceId | S-04、E-02 |
| NFR-OBS-01 | 平台请求 TraceId + EGRESS audit business trace | S-04 |
| NFR-SEC-01 | 租户条件、软删除、脱敏错误 | E-02 |
