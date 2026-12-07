---
design_template: full
---
# 出站目标分页与 Session 请求追踪 · 前端设计

> 2026-12-06 · 设计评审中

## 1. 需求分析

| 项目 | 内容 |
|------|------|
| **模块名称** | Console 出站管理 |
| **模块ID** | MOD-AUDIT-EGRESS-SESSION-FE |
| **核心目标** | 让出站目标完整分页。 |

## 2. 功能方案

| 功能ID | 功能名称 | 技术方案 | 来源 |
|--------|---------|---------|------|
| FEAT-02 | 出站管理完整分页 | `EgressMonitor` 改为调用独立 egress service，使用 `RemoteTable` + `PaginationFooter`，默认 10，选项 20/50/100。 | US-02 |

### 2.1 页面行为

- Egress 管理页保留 KPI 区，目标列表从独立分页接口读取。时间范围继续使用已有 `OverviewToolbar` 的范围控制，分页筛选变更后回到第 1 页。

## 3. 范围与边界

| 类别 | 内容 |
|------|------|
| **范围** | EgressMonitor 分页列表、i18n、组件契约测试。 |
| **非范围** | 新增独立出站详情路由、改动普通用户消息时间线、改变后台任务创建/调度行为。 |
| **前置假设** | 后端保持统一分页封套和安全事件类型枚举。 |

## 4. 技术设计

### 4.1 组件与数据流

```mermaid
flowchart LR
    C[EgressManagementPage] --> D[EgressMonitor]
    D --> E[EgressService]
    E --> F[/egress/targets]
```

### 4.2 前端契约

- 新增 `getEgressTargets({days,page,pageSize}, signal)`，service 层完成 snake_case 到 camelCase 映射。
- Egress 列表使用 `RemoteTable`，列包括平台、方法、目标、请求次数、阻断次数。
- `PaginationFooter` 的页大小选项扩展为 10、20、50、100。默认值由出站分页状态初始化，不使用本地固定 Top 10 数据。
- 出站列表通过 AbortController 丢弃旧查询。筛选、时间范围和页大小变化时回到第一页。

### 4.3 i18n 与可访问性

- 分页、刷新、关闭和详情入口沿用公共按钮、Tooltip 与 `PaginationFooter`，不引入第二套分页控件。

## 5. 验收条件

| 场景ID | 设计影响 / 备注 |
|--------|----------------|
| S-02 | 出站管理显示总数、当前区间，翻页和切换 10/20/50/100 生效。 |
| E-02 | 接口失败保留已有行并显示可重试错误状态，分页状态不被错误响应污染。 |
| B-01 | 目标总数不足一页、跨页排序和页大小切换保持稳定。 |

## 6. 质量实现方案

- 组件契约测试覆盖 RemoteTable、分页选项、服务层字段映射、事件枚举和 i18n key。
- 使用真实 API contract fixture 验证 `total`、`page`、`page_size` 和空页行为。
- 不用截图或手工观察替代数据契约测试。浏览器人工验收按 scenarios 执行。
