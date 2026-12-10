---
{"version":1,"requirement":"agent-detail-relation-pagination"}
---
# Tasks: Agent 详情关系分页与未绑定关系下拉

> 设计：`agent-detail-relation-pagination.frontend.design.md`、`agent-detail-relation-pagination.backend.design.md`。场景：`agent-detail-relation-pagination.scenarios.md`。  
> 任务按“后端能力 → Skill Tab 纵向切片 → MCP/用户 Tab → IM/收尾”推进；先做 Skill Tab 验证视觉，再复制到其余三个。

## TASK-001: 后端 available 查询与稳定分页

- **Status**: done
- **Depends**:
- **Source**: agent-detail-relation-pagination.backend.design.md#3.3-接口设计、#3.4-数据设计、#3.5-性能与容量
- **Scenarios**: S-02, S-03, E-02, B-01, B-04
- **Spec-Refs**: api/harness-api, auth/harness-auth, rel/harness-rel, artifact/harness-skill
- **Paths**: apps/console-platform/backend/src/muad_console_platform/api/agents.py, apps/console-platform/backend/src/muad_console_platform/application/skill_service.py, apps/console-platform/backend/src/muad_console_platform/application/agent_mcp_service.py, apps/console-platform/backend/src/muad_console_platform/application/grant_service.py, apps/console-platform/backend/src/muad_console_platform/application/channel_admin_service.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/agent_skill_binding_repository.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/agent_mcp_binding_repository.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/agent_access_grant_repository.py, tests/console_platform/test_agent_available_relations_api.py, tests/console_platform/test_agent_skill_bindings.py, tests/console_platform/test_agent_mcp_bindings.py, tests/console_platform/test_agent_user_grants_api.py, tests/console_platform/test_agent_channels_api.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "available-relations-api",
    "argv": ["uv", "run", "pytest", "-q", "tests/console_platform/test_agent_available_relations_api.py", "tests/console_platform/test_agent_skill_bindings.py", "tests/console_platform/test_agent_mcp_bindings.py", "tests/console_platform/test_agent_user_grants_api.py", "tests/console_platform/test_agent_channels_api.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

新增 `GET /agents/{agent_id}/available-skills`、`available-mcps`、`available-users` 三个查询，使用 `NOT EXISTS` 排除 active binding/grant，支持 `keyword`、`page`、`page_size`（默认 15、最大 100）。Skill/MCP 使用 `CurrentAccount`，用户授权使用 `AdminAccount`；SYSTEM Skill 不进入候选；软删关系视为未绑定。四个现有列表补稳定 tie-breaker（MCP、用户授权、IM 通道；Skills 已稳定）。

### Checklist

- [x] 三个 available 查询返回统一 `{items,page,page_size,total}`，默认 15。
- [x] 已绑定对象、SYSTEM Skill、跨租户对象不出现；软删关系对象可以重新出现。
- [x] 权限与各自绑定点一致；无权限/跨租户返回明确 403/404。
- [x] MCP/用户授权/IM 通道列表排序增加稳定 tie-breaker；Skills 不改。
- [x] 10k 用户/9k 已绑定/1,000 关系的 `EXPLAIN` 在 `pg_temp` 完成：available-users 1.55ms（空关键字）/3.32ms（关键字），available-skills 0.17ms，available-mcps 0.16ms；Sort 未落盘；未写 dev 库。

### Spec Delta

```json
[]
```

### Log

- [2026-12-09] created
- [2026-12-09T07:41:10.388Z] started tests=681a75a12fdf

### Verification

- 尚未执行
- 2026-12-09T07:47:14.690Z PASS commands=1/1 executed=1 deduped=0 elapsed=16486ms tests=681a75a12fdf head=debd35e9636b dirty=1
  - available-relations-api PASS exit=0
## TASK-002: Skill Tab 纵向切片（共享分页与远程下拉）

- **Status**: done
- **Depends**: TASK-001
- **Source**: agent-detail-relation-pagination.frontend.design.md#3.3-组件设计、#3.4-组件接口契约、#3.9-视觉基准与验证切片
- **Scenarios**: S-01, S-03, S-04, E-01, B-01, B-03
- **Spec-Refs**: ui/harness-ui, frontend/harness-frontend, artifact/harness-skill
- **Paths**: apps/console-platform/frontend/src/modules/agent-management/AgentDetailSideSheet.tsx, apps/console-platform/frontend/src/modules/agent-management/relation/usePagedRelation.ts, apps/console-platform/frontend/src/modules/agent-management/relation/RemoteRelationPicker.tsx, apps/console-platform/frontend/src/modules/agent-management/relation/AgentRelationTabs.tsx, apps/console-platform/frontend/src/modules/agent-management/services/agents.ts, tests/frontend/test_agent_detail_relation_pagination_contract.py, tests/frontend/test_agent_detail_contract.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "skill-tab-slice",
    "argv": ["uv", "run", "pytest", "-q", "tests/frontend/test_agent_detail_relation_pagination_contract.py", "tests/frontend/test_agent_detail_contract.py"],
    "timeout": 300,
    "parallel": false
  },
  {
    "id": "frontend-typecheck",
    "argv": ["npm", "--prefix", "apps/console-platform/frontend", "run", "typecheck"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

新增 `usePagedRelation`（页码/页大小/总数/加载/错误/请求序号/空页收敛）、`RemoteRelationPicker`（远程搜索、默认 15、300ms 防抖）和 `AgentRelationTabs` 骨架。先把 **Skill Tab** 接到 `DataTable + PaginationFooter` 和 `available-skills`；默认 15、可选 15/30/50/100；移除 Skill 列表的 `loadAllRelationItems` 和 Skill 下拉的 `excludedValues`。MCP/用户/IM 三个 Tab 暂保持现状，避免一次改动过大；Skill Tab 作为视觉验证切片。

### Checklist

- [x] Skill Tab 默认 15 条，翻页/切换页大小按需请求，footer 区间正确。
- [x] Skill 未绑定下拉默认 15、可搜索、已绑定/SYSTEM Skill 不出现；绑定后立即移除。
- [x] 空态、错误态、绑定/解除后的当前页刷新和空页收敛正确。
- [x] MCP/用户/IM 三个 Tab 仍能正常工作（暂保持原实现）。
- [x] `npm run typecheck` 通过；契约测试覆盖默认 15、`PaginationFooter`、`RemoteRelationPicker`、无 `loadAllRelationItems(listAgentSkills)`。

### Spec Delta

```json
[]
```

### Log

- [2026-12-09] created
- [2026-12-09T08:00:01.638Z] started tests=c4f22e738de2

### Verification

- 尚未执行
- 2026-12-09T08:00:25.166Z PASS commands=2/2 executed=2 deduped=0 elapsed=8407ms tests=c4f22e738de2 head=2508874ae282 dirty=1
  - skill-tab-slice PASS exit=0
  - frontend-typecheck PASS exit=0
## TASK-003: MCP 与用户授权 Tab

- **Status**: done
- **Depends**: TASK-001, TASK-002
- **Source**: agent-detail-relation-pagination.frontend.design.md#3.3-组件设计、#3.5-状态与数据流；backend design #3.3.2、#3.3.3
- **Scenarios**: S-01, S-02, S-03, S-04, E-01, E-02, B-02, B-03
- **Spec-Refs**: ui/harness-ui, frontend/harness-frontend, auth/harness-auth, rel/harness-rel
- **Paths**: apps/console-platform/frontend/src/modules/agent-management/relation/AgentRelationTabs.tsx, apps/console-platform/frontend/src/modules/agent-management/AgentDetailSideSheet.tsx, apps/console-platform/frontend/src/modules/agent-management/services/agents.ts, tests/frontend/test_agent_detail_relation_pagination_contract.py, tests/frontend/test_agent_detail_contract.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "mcp-user-tabs",
    "argv": ["uv", "run", "pytest", "-q", "tests/frontend/test_agent_detail_relation_pagination_contract.py", "tests/frontend/test_agent_detail_contract.py"],
    "timeout": 300,
    "parallel": false
  },
  {
    "id": "frontend-typecheck",
    "argv": ["npm", "--prefix", "apps/console-platform/frontend", "run", "typecheck"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

把 MCP 和用户授权两个 Tab 接到同一套 `usePagedRelation` + `RemoteRelationPicker`；分别消费 `available-mcps` / `available-users`。用户授权下拉只在 ADMIN 下渲染，默认 15、支持关键字搜索，已绑定用户不再出现；MCP 下拉同理。移除这两个列表的 `loadAllRelationItems` 和 `excludedValues`。保留现有列、操作、二次确认和权限。

### Checklist

- [x] MCP Tab 默认 15 条，翻页/页大小/空页收敛正确；已绑定 MCP 不在下拉。
- [x] 用户授权 Tab 默认 15 条；ADMIN 下拉只显示未绑定用户，搜索可用，绑定后立即移除。
- [x] 非 ADMIN 不显示用户授权添加入口；跨租户/无权限返回明确结果。
- [x] 并发绑定/刷新后已绑定对象不会重新出现在下拉。
- [x] 类型检查与契约测试通过；MCP/用户列表不再全量加载。

### Spec Delta

```json
[]
```

### Log

- [2026-12-09] created
- [2026-12-09T08:00:54.877Z] started tests=f4821e581ead

### Verification

- 尚未执行
- 2026-12-09T08:03:22.568Z PASS commands=2/2 executed=2 deduped=0 elapsed=8647ms tests=f4821e581ead head=1f4929199857 dirty=1
  - mcp-user-tabs PASS exit=0
  - frontend-typecheck PASS exit=0
## TASK-004: IM 接入 Tab、Shell 收尾与完整回归

- **Status**: done
- **Depends**: TASK-001, TASK-003
- **Source**: agent-detail-relation-pagination.frontend.design.md#3.3-组件设计、#3.5-状态与数据流、#3.9-视觉基准与验证切片
- **Scenarios**: S-01, S-04, E-01, B-01
- **Spec-Refs**: ui/harness-ui, frontend/harness-frontend, im/harness-im
- **Paths**: apps/console-platform/frontend/src/modules/agent-management/AgentDetailSideSheet.tsx, apps/console-platform/frontend/src/modules/agent-management/relation/AgentRelationTabs.tsx, apps/console-platform/frontend/src/modules/agent-management/services/agents.ts, apps/console-platform/frontend/src/modules/agent-management/ChannelFormModal.tsx, tests/frontend/test_agent_detail_relation_pagination_contract.py, tests/frontend/test_agent_detail_contract.py
- **E2E**: agent-detail-relation-pagination.e2e-report.md
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "agent-relation-final",
    "argv": ["uv", "run", "pytest", "-q", "tests/frontend/test_agent_detail_relation_pagination_contract.py", "tests/frontend/test_agent_detail_contract.py"],
    "timeout": 300,
    "parallel": false
  },
  {
    "id": "frontend-build",
    "argv": ["npm", "--prefix", "apps/console-platform/frontend", "run", "build"],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

把 IM 接入 Tab 接到 `DataTable + PaginationFooter`，默认 15；创建/编辑通道仍走现有 `ChannelFormModal`。清理 `AgentDetailSideSheet` 中剩余的全量关系加载：四个列表和三个下拉都不再调用 `loadAllRelationItems`；Tab 激活才加载当前页，关闭重开重置，打开期间保留页码。完成四 Tab 的视觉/性能/空态/错误态回归。

### Checklist

- [x] IM 接入 Tab 默认 15 条，翻页/页大小/空页收敛正确；创建/编辑通道不回归。
- [x] 四个 Tab 和三个下拉不再全量加载；打开详情只拉当前激活 Tab 的当前页。
- [x] 关闭重开回到第 1 页，打开期间切 Tab 保留页码。
- [x] 四个 Tab 的空态/错误态/footer 位置/抽屉高度通过 1440×900 与 1280×800 人工验收。
- [x] `npm run build` 通过；契约测试覆盖四 Tab 和三个 available service。

### Spec Delta

```json
[]
```

### Log

- [2026-12-09] created
- [2026-12-09T08:03:48.180Z] started tests=730837c0e064
- [2026-12-09] 浏览器 E2E 全部场景通过；1440×900/1280×800 检查发现关系 Tab footer 被表格推出可视区，已改为表格内部滚动（`.agent-relation-table`）；证据见 `agent-detail-relation-pagination.e2e-report.md`。
- [2026-12-09] 按字段调整四个关系列表列宽（名称/标识/时间/操作等），并补列宽契约断言；四个表格适配抽屉内容宽度。
- [2026-12-09] `DataTable` 在竖向滚动条出现时按 body 可用宽度分配列宽，消除详情表的 8px 横向滚动条。
- [2026-12-09] 用户授权/IM 操作列加宽到 110/130，关系表 body 使用 `scrollbar-gutter: stable`，四 Tab 残余横向滚动条清零。

### Verification

- 尚未执行
- 2026-12-09T08:12:11.994Z PASS commands=2/2 executed=2 deduped=0 elapsed=14003ms tests=730837c0e064 head=bb236f2e7703 dirty=1
  - agent-relation-final PASS exit=0
  - frontend-build PASS exit=0

## TASK-005: 关系 Tab 改用 Semi 原生滚动与固定表头

- **Status**: done
- **Depends**: TASK-004
- **Source**: agent-detail-relation-pagination.frontend.design.md#3.3-组件设计、#3.9-视觉基准与验证切片；2026-12-09 review #8/#9
- **Scenarios**: S-01, E-01, B-01
- **Spec-Refs**: ui/harness-ui, frontend/harness-frontend
- **Paths**: apps/console-platform/frontend/src/modules/agent-management/relation/AgentRelationTabs.tsx, apps/console-platform/frontend/src/components/common/DataTable.tsx, apps/console-platform/frontend/src/styles/app.css, tests/frontend/test_agent_detail_relation_pagination_contract.py, tests/frontend/test_common_components_contract.py, .code-flow/tasks/2026-12-09/agent-detail-relation-pagination/agent-detail-relation-pagination.e2e-report.md
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "scroll-y-contract",
    "argv": ["uv", "run", "pytest", "-q", "tests/frontend/test_agent_detail_relation_pagination_contract.py", "tests/frontend/test_common_components_contract.py"],
    "timeout": 300,
    "parallel": false
  },
  {
    "id": "frontend-typecheck",
    "argv": ["npm", "--prefix", "apps/console-platform/frontend", "run", "typecheck"],
    "timeout": 300,
    "parallel": false
  },
  {
    "id": "frontend-build",
    "argv": ["npm", "--prefix", "apps/console-platform/frontend", "run", "build"],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

关系 Tab 当前用 CSS `max-height` 给 `.semi-table-body` 造竖向滚动，导致 `<thead>` 进入滚动容器、表头随内容滚走，并需要 `DataTable` 全局扣减滚动条宽度。改为四个 `DataTable` 直接传 Semi `scroll={{ y: 'calc(100vh - 380px)' }}`：恢复固定表头与原生滚动条布局，删除 `app.css` 的 `.agent-relation-table .semi-table-body` max-height/overflow/gutter，撤销 `DataTable` 的无依赖滚动条测量；保留四个 Tab 的字段列宽/操作列宽与 `scrollbar-gutter` 之外的现有视觉。

### Checklist

- [x] 四个关系 Tab 表头在 body 滚动时保持固定，footer 仍可见。
- [x] 1920×1080、1800×952、1440×900、1280×800 下无横向滚动条（`body scrollWidth == clientWidth`）。
- [x] `DataTable` 不再全局测量/扣减滚动条；关系表列宽保持字段化。
- [x] 契约测试、typecheck、build 通过。

### Spec Delta

```json
[]
```

### Log

- [2026-12-09] created
- [2026-12-09T11:12:28.071Z] started tests=5faf38304236

### Verification

- 尚未执行
- 2026-12-09T11:18:34.378Z PASS commands=3/3 executed=3 deduped=0 elapsed=19760ms tests=5faf38304236 head=172aecba576e dirty=1
  - scroll-y-contract PASS exit=0
  - frontend-typecheck PASS exit=0
  - frontend-build PASS exit=0
