---
design_template: frontend
---
# Agent 详情关系分页与未绑定关系下拉 · 前端设计

> **文档编号**: FE-AGENT-REL-001
> **文档版本**: v0.1
> **创建日期**: 2026-12-09
> **文档状态**: 设计评审中
> **需求来源**: `agent-detail-relation-pagination.prd.md`

## 1. 文档控制

| 版本 | 日期 | 作者 | 变更描述 |
|------|------|------|---------|
| v0.1 | 2026-12-09 | Codex | 初始前端设计 |

## 2. 需求分析

### 2.1 需求概述

| 项目 | 内容 |
|------|------|
| **模块名称** | Agent 详情关系 Tab |
| **需求类型** | 交互优化 + Bug 修复 |
| **业务背景** | 四个关系 Tab 当前全量加载；Skill/MCP/用户下拉用前端差集排除已绑定对象，244 规模下已绑定用户仍出现在未绑定下拉。 |
| **核心目标** | 四个 Tab 默认 15 条/页、按需请求；三个未绑定下拉改为服务端过滤、远程搜索。 |

### 2.2 功能方案

| 功能ID | 功能名称 | 功能描述 | 优先级 | 来源 |
|--------|---------|---------|--------|------|
| FEAT-01 | 四个 Tab 服务端分页 | `DataTable` + 统一 `PaginationFooter`，默认 15 条/页，可选 15/30/50/100；翻页/切换页大小按需请求。 | P0 | US-01, US-03 |
| FEAT-02 | 三个未绑定下拉远程搜索 | Skill/MCP/用户下拉消费服务端 available 查询，默认 15 条，输入关键字搜索；不再使用 `excludedValues` 做前端差集。 | P0 | US-02 |
| FEAT-03 | 增删后的页状态收敛 | 绑定/解除后刷新当前页；当前页超出总页数时回到最后一页；页大小切换回第 1 页。 | P0 | US-03 |

### 2.3 范围与边界

| 类别 | 内容 |
|------|------|
| **范围（In Scope）** | `AgentDetailSideSheet` 四个关系 Tab 的列表分页；Skill/MCP/用户三个未绑定下拉；相关 service、组件契约、测试。 |
| **非范围（Out of Scope）** | 全局模块列表默认每页 10；`RemoteTable`/`PaginationFooter` 重写；Agent 详情其他 Tab；Skill/MCP/IM 管理页自身的列表；跨页批量绑定。 |
| **有意妥协 / 技术债** | 未绑定下拉不做“无限滚动”；默认只展示 15 条，剩余通过关键字搜索缩小。用户量再大时仍可搜索，不新增弹窗表格。 |

### 2.4 验收条件

#### 2.4.1 功能验收场景

| 场景ID | 前端设计影响 / 备注 |
|--------|--------------------|
| S-01 | 四个 Tab 默认 15 条，翻页/页大小/区间显示正确。 |
| S-02 | 244 用户规模下，未绑定用户下拉不含已绑定用户；搜索/绑定/刷新正常。 |
| S-03 | Skill/MCP 在第 2 页及以后已绑定，未绑定下拉仍不出现。 |
| S-04 | 最后一页解除最后一条后自动回上一页；新增后当前页刷新。 |
| E-01 | 空列表/请求失败/下拉加载失败显示空态或错误态，可重试。 |
| E-02 | 非授权用户/跨租户对象不出现；用户授权下拉只对 ADMIN 展示。 |
| B-01 | 1,000+ 关系/用户只发当前页请求；打开详情不等待全量。 |
| B-02 | 并发绑定/刷新后，已绑定对象不会重新出现在下拉。 |

#### 2.4.2 验证环境假设

| 维度 | 假设 | 验证方式 |
|------|------|----------|
| 容量 | 单 Agent 244+ 用户、1,000+ 关系；浏览器桌面 1440×900/1280×800 | 手工验收 + Network |
| 依赖 | 真实 Console API、真实 PostgreSQL/Redis、ADMIN 与普通账号 | 隔离环境 |
| 测试预算 | 组件/契约测试覆盖分页与下拉状态；浏览器 E2E 只做关键旅程 | 任务文档声明 |

## 3. 前端技术设计

### 3.1 技术选型

| 类别 | 选型 | 说明 |
|------|------|------|
| 框架 | React 18 + TypeScript | 现有 Console |
| 组件库 | Semi Design | 现有 `DataTable` / `Select` |
| 分页 | 现有 `PaginationFooter` | 与 `SelectedUserTable` 一致；默认 15，选项 15/30/50/100 |
| 数据请求 | 现有 `services/agents.ts` + ApiClient | 不直接拼 URL |
| 状态 | 局部 state + 自定义 hook | 不引入新状态库 |

### 3.2 页面与路由结构

不新增页面或路由。改造 `apps/console-platform/frontend/src/modules/agent-management/AgentDetailSideSheet.tsx` 及其子组件；抽屉/Tab 顺序/列定义不变。

### 3.3 组件设计

```text
AgentDetailSideSheet (shell)
├─ BasicTab / RecentActivity（现有）
├─ AgentSkillsTab
│  ├─ RemoteRelationPicker
│  └─ DataTable + PaginationFooter
├─ AgentMcpTab
│  ├─ RemoteRelationPicker
│  └─ DataTable + PaginationFooter
├─ AgentUsersTab
│  ├─ RemoteRelationPicker
│  └─ DataTable + PaginationFooter
└─ AgentChannelsTab
   └─ DataTable + PaginationFooter
```

| 组件ID | 组件名 | 类型 | 复用来源/去向 | 职责 |
|--------|--------|------|--------------|------|
| CMP-01 | `AgentDetailSideSheet` | 容器 | 现有 | 详情、Tab 切换、基础信息 |
| CMP-02 | `AgentSkillsTab` / `AgentMcpTab` / `AgentUsersTab` / `AgentChannelsTab` | 容器 | 新文件 `AgentRelationTabs.tsx` | 每个 Tab 独立分页、下拉、列与操作 |
| CMP-03 | `RemoteRelationPicker` | 展示/交互 | 新文件 `relation/RemoteRelationPicker.tsx` | 远程搜索、默认 15、失败/空态 |
| CMP-04 | `usePagedRelation` | Hook | 新文件 `relation/usePagedRelation.ts` | 页码/页大小/总数/加载/错误/请求序号 |
| CMP-05 | `DataTable` + `PaginationFooter` | 现有 | 复用 | 紧凑表格 + 统一分页 |

**分层纪律**：四个 Tab 保留各自列定义和操作；不做一个“万能 RelationTab”配置组件。共用部分只有分页 hook 和远程下拉。

### 3.4 组件接口契约

**CMP-03 `RemoteRelationPicker`**

| Props | 类型 | 必填 | 默认 | 说明 |
|-------|------|------|------|------|
| `loadPage` | `(input: { keyword: string; page: number; page_size: number }) => Promise<Page<Option>>` | 是 | — | 服务端 available 查询；`Option={value,label}` |
| `onSelect` | `(value: string) => Promise<void>` | 是 | — | 绑定成功后才移除候选；失败保留 |
| `refreshToken` | `number` | 是 | — | 父级增删后触发重新加载 |
| `disabled` | `boolean` | 是 | — | 加载/错误时禁用 |
| `testId` | `string` | 是 | — | 现有 `bind-skill-select` / `bind-mcp-select` / `grant-user-select` |
| `placeholder` | `string` | 是 | — | 空/失败提示 |
| `pageSize` | `number` | 否 | 15 | 下拉首屏候选数 |

行为：

- 首次挂载 / `refreshToken` 变化：请求第 1 页、空关键字。
- 输入关键字：300ms 防抖后请求第 1 页；`Select remote filter onSearch`。
- 请求序号/取消：只应用最新响应；旧响应不覆盖新结果。
- 选项总数大于 `pageSize` 时显示“共 N 个，输入关键字缩小范围”，不做无限滚动。
- 选中并绑定成功后：立即从当前 `options` 移除该值；`onSelect` 抛错时重新加载并保留候选。
- 不再接收 `excludedValues`；排除由服务端完成。

**CMP-04 `usePagedRelation`**

| 输入 | 类型 | 默认 | 说明 |
|------|------|------|------|
| `loadPage` | `(page: number, pageSize: number) => Promise<Page<T>>` | — | 稳定回调（`useCallback`） |
| `pageSize` | `number` | 15 | 初始页大小 |
| `enabled` | `boolean` | `true` | Tab 未激活时可延迟加载 |

| 输出 | 类型 | 说明 |
|------|------|------|
| `items` / `total` / `page` / `pageSize` / `loading` / `failed` | — | 列表状态 |
| `reload()` | `() => Promise<void>` | 刷新当前页 |
| `setPage(page)` | — | 翻页 |
| `setPageSize(size)` | — | 改变页大小并回第 1 页 |
| `reset()` | — | 关闭抽屉/切换 Agent 时清空 |

行为：

- 每个 Tab 独立实例；`requestSeq` 只应用最新响应。
- `total` 更新后若 `page > pageCount`，自动收敛到最后一页并重取。
- 页大小变化：`page=1` 后重取。
- 失败：`failed=true`，保留当前 items 或空列表，由 Tab 渲染 `ErrorState` 并提供重试。

**CMP-01 `AgentDetailSideSheet`**

- 挂载/切换 Agent 时只加载 `getAgent`，不再一次加载四个关系全量。
- Tab 激活时才加载对应页；各 Tab 页码/页大小在抽屉打开期间保留，关闭重开重置。
- `onMutated` 继续通知父级刷新 Agent 列表的计数。
- 移除 `relationFailed` 全局状态；错误按 Tab 展示。

### 3.5 状态与数据流

```text
打开抽屉
  -> getAgent(detail)
  -> 激活 Tab
     -> usePagedRelation.loadPage(page=1, pageSize=15)
     -> DataTable + PaginationFooter
  绑定/解除
     -> 调现有 bind/unbind API
     -> 当前 Tab reload()
     -> 若当前页超界，收敛到最后一页
     -> RemoteRelationPicker refreshToken + 1
     -> onMutated() 刷新父级计数
```

- 四个 Tab 的列、操作、二次确认保留。
- `AgentChannelsTab` 没有未绑定下拉，只接入分页；创建/编辑仍走现有 `ChannelFormModal`。
- 用户授权 Tab 的下拉只在 ADMIN 下渲染；Skill/MCP 下拉沿用现有可见性。

### 3.6 UI 状态

| 状态 | 表现 |
|------|------|
| 首次加载 | 表格 `loading`；分页 footer 显示 `0-0 / 0` 或等待 total |
| 空列表 | `EmptyState`，分页不显示无效页码 |
| 列表失败 | `ErrorState` + 重试；不静默显示旧数据 |
| 下拉加载 | Select loading / 禁用；失败显示 `optionsFailed` 占位 |
| 下拉无匹配 | 空选项 + “无匹配结果”提示 |
| 页大小切换 | 回第 1 页，footer 区间更新 |
| 最后一页删空 | 自动回上一页；全空显示空态 |

### 3.7 样式方案

- 复用 `.app-pagination`、`.detail-section-title`、现有 `DataTable` 紧凑样式；不新增布局。
- 抽屉宽度、Tab 顺序、列定义不变；`PaginationFooter` 位于表格下方，随抽屉内容滚动。
- 1440×900 / 1280×800 下不出现横向溢出；表格沿用现有 `scroll`/列宽。

### 3.8 可访问性与兼容性

- 分页按钮沿用 `PaginationFooter` 的 `aria-label`；下拉保留 `data-testid`。
- 键盘可操作：Tab、Select、分页按钮。
- 不改变现有浏览器支持范围；不新增依赖。

### 3.9 视觉基准与验证切片

**不新画高保真视觉稿。** 本需求没有新页面、新组件或新布局；分页和远程下拉都有现成视觉：

- `SelectedUserTable`：15 条/页、`PaginationFooter`、远程搜索 Select、最贴近本次四个 Tab 的形态。
- `PlatformPage`：`PaginationFooter` 的区间/页大小/翻页视觉基准。

四个 Tab 沿用这两处的表格密度、footer 位置和下拉交互；不改变抽屉宽度、Tab 顺序和列定义。新画一套视觉反而可能与真实组件漂移，增加返工。

**任务拆分时先做 Skill Tab 纵向切片**：

1. `usePagedRelation` + `DataTable` + `PaginationFooter` 接入 Skill Tab；
2. `RemoteRelationPicker` 接入 `available-skills`；
3. 空态、错误态、翻页、页大小、绑定后刷新；
4. 在真实构建里人工确认视觉和交互；
5. 确认后再复制到 MCP、用户、IM 三个 Tab。

这是比静态视觉稿更可靠的“视觉验证”：用的是真实组件和真实数据边界。

**必须确认的视觉状态**

| 状态 | 看什么 |
|------|--------|
| 默认 | 表格密度、footer 是否在表格下方、`1-15 / total` 文案 |
| 翻页/页大小 | 页码/区间变化，页大小切换回第 1 页 |
| 空态 | 空列表时 footer 是否显示 `0-0 / 0` 或合理空态 |
| 错误态 | 错误占位不压住 footer，重试后恢复 |
| 下拉打开 | 默认 15 条、搜索框、滚动高度 |
| 下拉搜索/无结果 | 搜索后候选收敛，空结果有提示 |
| 最后一页删空 | 自动回上一页，不停在空页 |
| 抽屉高度 | 1440×900 / 1280×800 下 footer 可见、表格可滚动 |

## 4. 风险与依赖

| 风险 | 影响 | 缓解 |
|------|------|------|
| 抽屉高度 + footer 溢出 | 可用性 | 1440×900/1280×800 手工验收；表格滚动区自适应 |
| 旧请求覆盖新页 | 页码错乱 | hook/下拉请求序号；只应用最新响应 |
| 下拉候选过大 | 渲染慢 | 默认 15 + 关键字搜索；不做无限滚动 |
| 四个 Tab 代码复制 | 维护成本 | 共用 `usePagedRelation`/`RemoteRelationPicker`，列定义保留在各 Tab |

**依赖**：三个 available API 的契约（见 backend design）；现有 `PaginationFooter`/`DataTable`；现有 bind/unbind API。

## 5. 测试建议

- 契约测试：`tests/frontend/test_agent_detail_contract.py` 更新；新增 `tests/frontend/test_agent_detail_relation_pagination_contract.py`，断言四个 Tab 使用 `PaginationFooter`、默认 15、无 `loadAllRelationItems`、三个下拉使用 `available-*` service、`remote` 搜索。
- 组件/逻辑测试：`usePagedRelation` 的翻页、页大小、空页收敛、请求序号；`RemoteRelationPicker` 的防抖、搜索、失败、绑定后移除。
- 手工场景：见 `agent-detail-relation-pagination.scenarios.md`。
- 浏览器 E2E 只保留打开 Agent 详情、翻页、绑定用户的关键旅程；其余由契约/组件测试覆盖。
