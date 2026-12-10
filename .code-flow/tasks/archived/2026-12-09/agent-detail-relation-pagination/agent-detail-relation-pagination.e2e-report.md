---
{"description":"Agent 详情关系分页与未绑定关系下拉 · 浏览器 E2E 验收记录","requirement":"agent-detail-relation-pagination","executed_at":"2026-12-09T16:17:00+08:00"}
---
# Agent 详情关系分页与未绑定关系下拉 · 浏览器 E2E 验收记录

- **执行时间**：2026-12-09 16:17–16:42（CST）
- **执行方式**：kimi-webbridge 控制真实 Chrome，Vite dev server + 真实 Console API + 真实 PostgreSQL/Redis
- **代码版本**：`ac923d2e`（四个 TASK 全部合入）+ 本报告同一提交的 footer 可视区修复（`.agent-relation-table` 内部滚动）
- **环境**：`http://localhost:5173`，Console `http://127.0.0.1:8000`，租户 `default`
- **截图目录**：`.data/e2e/agent-detail-relation-pagination/`（本地证据，不入库）

## 测试数据

| 对象 | 值 |
|------|-----|
| 关系 Agent | `E2E Relation Agent` / `e2e-rel-161706` / `7b630e02-bc18-4d87-a958-684363bd41c1` |
| 空 Agent | `E2E Empty Agent` / `e2e-empty-161706` / `3172cc82-2aee-4229-bd0d-898acc2e1580` |
| 普通账号 | `e2e-builder` / BUILDER，租户 `default` |
| 用户 | 270 个 `e2e-161706-u-0001..0270`；244 个初始授权，最终 246 个 |
| Skill | 16 个绑定，其中 6 个 `e2e-161706-skill-*`；SYSTEM Skill 3 个 |
| MCP | 18 个绑定（含 16 个 `e2e-161706-mcp-*`） |
| IM 通道 | 18 个 WEBCHAT 入口 |

## 结果总览

| 场景 | 结果 | 关键证据 |
|------|------|----------|
| S-01 四个 Tab 默认分页 | 通过 | Skill 1-15/16、MCP 1-15/18、用户 1-15/245、IM 1-15/18；用户页大小 30/50/100/15 均回第 1 页 |
| S-02 244 用户规模未绑定下拉 | 通过 | 下拉默认 15 条 + “共 28 个”；搜索 0270 添加后总数 245，再搜 0270 无匹配；剩余候选 27 |
| S-03 跨页已绑定对象不出现 | 通过 | 第 2 页已绑定 Skill/MCP 搜索均“无匹配结果”；第 16 个 Skill 解除后可重新出现 |
| S-04 增删后页码收敛 | 通过 | Skill 第 2 页 16-16/16 解除最后一条后自动回到 1-15/15、1/1 |
| E-01 空态、失败与重试 | 通过 | 空 Agent 四 Tab 均为 0-0/0 + 空态；阻断列表请求显示“加载失败/重试”；下拉失败显示“候选加载失败”且禁用 |
| E-02 权限与租户边界 | 通过 | BUILDER 无用户授权添加入口；Skill 下拉允许绑定；跨租户 Agent `AGENT_NOT_FOUND`，跨租户用户不出现 |
| B-01 1,000+ 关系请求量 | 通过 | 每个 Tab 只请求当前页 `page_size=15`；第 2 页请求 `page=2&page_size=15`；关键字搜索仅 1 条 |
| B-02 并发绑定与刷新 | 通过 | 窗口 A 绑定后窗口 B 总数 246 且候选无该用户；重复绑定幂等，总数不增加 |
| B-03 SYSTEM/软删/页大小边界 | 通过 | SYSTEM Skill、已绑定 Skill/MCP 均不出现；软删/解除对象可重新选择；15/16 条分页正确 |
| B-04 10k/9k 查询计划 | 通过 | 临时表实测 1.66ms / 3.39ms / 0.17ms / 0.15ms，Sort 全部 Memory |
| 视觉基准 1440×900 / 1280×800 | 通过（修复后） | 四 Tab footer 均可见；Semi 原生滚动 + 固定表头；无横向滚动条 |

## 明细

### S-01 四个关系 Tab 的默认分页

- Skill：默认 `1-15 / 16`、`1 / 2`；下一页 `16-16 / 16`、`2 / 2`；切到 MCP 再返回仍为第 2 页。
- MCP：默认 `1-15 / 18`、`1 / 2`；下一页 `16-18 / 18`、`2 / 2`。
- 用户授权：默认 `1-15 / 245`、`1 / 17`；下一页 `16-30 / 245`、`2 / 17`。
- IM 接入：默认 `1-15 / 18`、`1 / 2`；下一页 `16-18 / 18`、`2 / 2`。
- 用户授权页大小切换：30 → `1-30 / 245`、`1 / 9`；50 → `1-50 / 245`、`1 / 5`；100 → `1-100 / 245`、`1 / 3`；回到 15 → `1-15 / 245`、`1 / 17`。每次切换都回到第 1 页。
- 关闭抽屉重开回到第 1 页、15 条/页；打开期间切 Tab 保留页码。

截图：`S-01-skill-default.png`、`S-01-skill-page2.png`、`S-01-mcp-default.png`、`S-01-channels-default.png`、`S-01-users-size-15.png`。

### S-02 244 用户规模下的未绑定用户下拉

- 初始绑定 244；`available-users` 总数 28（26 个 E2E 未绑定 + 2 个既有用户）。
- 下拉首屏 15 个真实候选，尾部显示禁用提示“共 28 个，输入关键字缩小范围”。
- 搜索 `e2e-161706-u-0270` → 选中 → 添加；列表总数变为 245，首行为该用户；再次搜索该编码显示“无匹配结果”；清空后提示变为“共 27 个”。

截图：`S-02-user-added.png`。

### S-03 Skill/MCP 跨页已绑定对象不在未绑定下拉

- Skill 第 2 页为 `uat-self-correct`；解除前，搜索已绑定 Skill `daily-duty-report-mssp-local` → “无匹配结果”。
- 搜索 SYSTEM Skill 前缀 `self-skill` → “无匹配结果”。
- 解除 `uat-self-correct` 后搜索该 key → 重新出现，可直接选择（软删关系可复活）。
- MCP 第 2 页存在 `e2e-161706-mcp-15`；在 MCP 下拉搜索该 key → “无匹配结果”。

### S-04 增删后的页码收敛

- Skill 总数 16，第 2 页只有 `uat-self-correct` 一条。
- 点击“解除”并确认后：总数 16 → 15，页码自动从 `2 / 2` 回落到 `1 / 1`，区间 `1-15 / 15`，未停留在空页。

截图：`S-04-skill-collapse.png`。

### E-01 空态、加载失败与重试

- `E2E Empty Agent` 四个 Tab：均 0 行，`暂无数据`（IM 附加“尚未配置 IM 通道”），footer `0-0 / 0`、`1 / 1`。
- 列表失败：CDP 阻断 `*agents/*/skills*` 后重开 Skill Tab，显示“加载失败”“重试”，不显示旧数据；解除阻断后点重试恢复 `1-15 / 15`。
- 下拉失败：阻断 `*available-skills*` 后重开抽屉，Skill 下拉显示“候选加载失败”，`aria-disabled=true`，添加按钮禁用；解除阻断重开后恢复为 15 条候选。

截图：`E-01-empty-agent-channels.png`、`E-01-skill-list-error.png`、`E-01-skill-options-error.png`。

### E-02 权限与租户边界

- BUILDER `/auth/me` 返回 `role=BUILDER`；用户授权 Tab 无 `grant-user-select`、无“添加”按钮，列表仍可读（245 条）。
- BUILDER 的 Skill 下拉可正常加载与绑定：绑定 `weather-query` 后总数 15 → 16；随后解除恢复 15。
- 跨租户：default 会话访问 `e2e-other` 的同 key Agent 返回 `AGENT_NOT_FOUND`；带 `X-Tenant-Id: e2e-other` 也不能越权访问。
- 跨租户用户：`e2e-161706-other-only` 在 default Agent 的 available-users 中总数 0；default/e2e-other 同名 `0269` 只返回 default 用户（显示 `E2E User 0269`，不是 `E2E Other Duplicate`）。

截图：`E-02-builder-users-no-add.png`、`E-02-builder-skill-bind.png`。

### B-01 1,000+ 关系/用户下的请求量

打开详情后逐 Tab 激活，抓到的 Agent 相关请求：

```text
打开详情:
  GET /agents/7b630e02...            (无 page_size)
  GET /audits?resource_id=...&page_size=6
Skill 激活:
  GET /agents/7b630e02.../available-skills?page=1&page_size=15
  GET /agents/7b630e02.../skills?page=1&page_size=15
MCP 激活:
  GET /agents/7b630e02.../available-mcps?page=1&page_size=15
  GET /agents/7b630e02.../mcp-servers?page=1&page_size=15
用户授权激活:
  GET /agents/7b630e02.../available-users?page=1&page_size=15
  GET /agents/7b630e02.../users?page=1&page_size=15
IM 接入激活:
  GET /agents/7b630e02.../channels?page=1&page_size=15
翻页:
  GET /agents/7b630e02.../users?page=2&page_size=15  → items=15, total=245
搜索未绑定用户:
  GET /agents/7b630e02.../available-users?keyword=e2e-161706-u-0268&page=1&page_size=15 → items=1, total=1
```

- 没有出现 `page_size=100` 或全量列表请求；没有一次取多页。
- 打开详情时 `GET /agents/{id}` 与 `/audits` 各出现两次，是 Vite dev 下 React StrictMode 的双调用；生产构建不会重复。

### B-02 并发绑定与刷新

- 窗口 A 在用户授权 Tab 绑定 `e2e-161706-u-0247`，总数 245 → 246。
- 窗口 B（同一 Agent、独立标签页）打开后列表总数 246；搜索 `0247` 显示“无匹配结果”，候选提示总数 26。
- 对 `0247` 重复调用 `POST /agents/{id}/users/{user_id}` 返回成功（幂等），用户列表总数仍为 246，`available-users` 搜索总数 0。

截图：`B-02-window-A-bound.png`、`B-02-window-B-search-bound.png`。

### B-03 SYSTEM Skill、软删关系与页大小切换

- SYSTEM Skill（`self-skill-upload` / `self-skill-creator` / `self-skill-review`）在 Skill 下拉中不出现。
- 解除后的 `uat-self-correct` 可重新选择；已绑定 Skill/MCP 不出现。
- Skill 16 条时为 `1-15 / 16` + `16-16 / 16` 两页；解除一条后 15 条为 `1-15 / 15` 单页。
- 用户授权 15 条单页、16/245 等多页边界与页大小切换均正确（见 S-01）。

### B-04 10k/9k 查询计划验收

基于 `pg_temp` 临时表（10,000 用户 / 9,000 active grant / 1,000 Skill / 900 Skill 绑定 / 1,000 MCP / 900 MCP 绑定），`EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)`：

| 查询 | 总耗时 | Sort 方式 / 空间 |
|------|--------|------------------|
| available-users 空关键字 | 1.656 ms | top-N heapsort / Memory 26 KB |
| available-users 带关键字 | 3.389 ms | quicksort / Memory 25 KB |
| available-skills | 0.166 ms | top-N heapsort / Memory 26 KB |
| available-mcps | 0.151 ms | top-N heapsort / Memory 26 KB |

- Sort 全部在内存，无落盘；未新增索引；临时表随事务回滚，未写 dev 库。

### 视觉基准 1440×900 / 1280×800

首次检查发现四个关系 Tab 的 footer 在两种分辨率下都被表格推到抽屉可视区之外（1440×900 时 footer 底部 917/925，1280×800 时 925；表格没有内部滚动），不满足“footer 可见、表格可滚动”。

最终实现：四个 `DataTable` 直接使用 Semi `scroll={{ y: 'calc(100vh - 380px)' }}`，由 Semi 渲染固定表头与原生滚动条；删除 `app.css` 的 `.agent-relation-table .semi-table-body` max-height/overflow/gutter，以及 `DataTable` 的全局滚动条测量。列宽按 872px 内容宽度精确分配，不再使用 `columnGrowth`。

修复后实测：

| 分辨率 | 固定表头 | 表格横向溢出 | footer |
|--------|----------|----------------|--------|
| 1920×1080 | 是（header top 228） | 0（body scrollWidth=clientWidth=880） | 可见 |
| 1800×952 | 是（header top 228） | 0（body scrollWidth=clientWidth=872） | 可见 |
| 1280×800 | 是（header top 228） | 0（body scrollWidth=clientWidth=872） | 可见 |

截图：`scroll-y-1920x1080-channels.png`、`scroll-y-1800x952-skill.png`、`scroll-y-1280x800-channels.png`。

### 后续列宽调整

四个关系列表按字段精确分配列宽（`AgentRelationTabs.tsx`）：

- Skill：名称 286、标识 286、当前版本 110、启用状态 100、操作 90
- MCP：名称 301、标识 301、工具数 80、启用状态 100、操作 90
- 用户授权：用户标识 255、用户名称 337、授权时间 170、操作 110
- IM 接入：通道名称 140、Bot ID 190、渠道 90、聊天地址 175、密钥 70、启用状态 77、操作 130

四张表内容宽度合计 872，与 Semi 原生滚动布局一致；不再使用 `columnGrowth`，也不再依赖 `DataTable` 的滚动条测量或 CSS `scrollbar-gutter`。1920×1080、1800×952、1280×800 实测四 Tab `body scrollWidth == clientWidth`，表头固定。

截图：`scroll-y-1920x1080-channels.png`、`scroll-y-1800x952-skill.png`、`scroll-y-1280x800-channels.png`。

## 说明

- 测试数据保留在本地 dev 库，便于复核；四个 Tab 的截图在 `.data/e2e/agent-detail-relation-pagination/`。
- 未覆盖：真实 1,000+ 用户 Agent 的浏览器长列表滚动性能（当前用 246 用户验证请求量）；B-04 为独立临时表测量，不是浏览器场景。
