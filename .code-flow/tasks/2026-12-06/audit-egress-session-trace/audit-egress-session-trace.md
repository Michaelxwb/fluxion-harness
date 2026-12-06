---
{"version":1,"requirement":"audit-egress-session-trace"}
---
# Tasks: 出站目标分页与 Session 请求追踪

## TASK-001: Session 请求向业务平台注入 TraceId

- **Status**: done
- **Depends**:
- **Source**: audit-egress-session-trace.backend.design.md#3.1-方案选型、#3.4-接口设计、#3.5-质量实现方案
- **Scenarios**: S-04, E-02
- **Spec-Refs**: logging/harness-log, api/harness-api, artifact/harness-skill
- **Paths**: packages/platform-sdk/src/muad_platform_sdk/adapter/mss.py, packages/platform-sdk/src/muad_platform_sdk/shared_http_transport.py, packages/platform-sdk/src/muad_platform_sdk/egress_attempt_audit.py, tests/sdk/platform_server.py, tests/sdk/test_mss_sessions.py, tests/sdk/test_platform_budget_http.py, tests/sdk/test_shared_host_transport.py, tests/sdk/test_shared_http_transport.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "mss-session-regression",
    "argv": ["uv", "run", "pytest", "-q", "tests/sdk/test_mss_sessions.py", "tests/sdk/test_platform_budget_http.py", "tests/sdk/test_shared_host_transport.py", "tests/sdk/test_shared_http_transport.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

在 `MSSAdapter._send` 的统一边界为每次实际 Session 请求生成新的 UUID v4，并通过 `TraceId` 请求头发送给业务平台。执行日志记录发送使用的值。经共用出网传输层发送时，出网审计记录同一个值。覆盖登录、CSRF 获取和健康校验，保留现有签名、Cookie、CSRF、平台预算、响应解析、错误脱敏和重试语义。补充测试验证业务平台测试服务收到 TraceId，独立请求和重试请求不复用同一值。

### Checklist

- [x] 登录、CSRF、健康校验请求均携带 `TraceId`，请求内容和认证字段保持现有协议。
- [x] 每次实际发送生成独立 TraceId，异常和重试路径不出现无 TraceId 请求。
- [x] 现有 session 登录、校验、预算和失败回归测试通过。

### Spec Delta

```json
[]
```

### Log

- [2026-12-06] created
- [2026-12-06T03:46:07.425Z] started tests=2871baad7d0d

### Verification

- 尚未执行
- 2026-12-06T03:59:00.836Z FAIL commands=0/1 executed=1 deduped=0 elapsed=635ms tests=2871baad7d0d head=24618dce6c61 dirty=1
  - mss-session-regression FAIL exit=4
- 2026-12-06T04:07:44.171Z PASS commands=1/1 executed=1 deduped=0 elapsed=31485ms tests=2871baad7d0d head=24618dce6c61 dirty=1
  - mss-session-regression PASS exit=0
## TASK-003: 出站目标完整分页

- **Status**: done
- **Depends**: TASK-001
- **Source**: audit-egress-session-trace.backend.design.md#2.3-功能方案、#3.3-数据设计、#3.4-接口设计; audit-egress-session-trace.frontend.design.md#2-功能方案、#4-技术设计
- **Scenarios**: S-02, B-01
- **Spec-Refs**: api/harness-api, ui/harness-ui, persistence/harness-data
- **Paths**: apps/console-platform/backend/src/muad_console_platform/api, apps/console-platform/backend/src/muad_console_platform/application, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/overview_sql.py, apps/console-platform/frontend/src/modules/overview-dashboard/pages/EgressPage.tsx, apps/console-platform/frontend/src/modules/overview-dashboard/components/EgressSummary.tsx, e2e/tests/overview-dashboard-ui.spec.ts, tests/console_platform/test_overview_api.py, tests/frontend/test_overview_services_contract.py, tests/frontend/test_audit_detail_contract.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "egress-pagination-regression",
    "argv": ["uv", "run", "pytest", "-q", "tests/console_platform/test_overview_api.py", "tests/frontend/test_overview_services_contract.py", "tests/frontend/test_audit_detail_contract.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

增加出站目标服务端分页查询，解除 Overview `top_targets` 的固定 Top 10 限制。前端出站管理使用独立分页数据源，默认每页 10，支持 20、50、100，并使用公共 `RemoteTable`/`PaginationFooter`。

### Checklist

- [x] 出站目标列表返回完整聚合总数并支持 10、20、50、100 页大小。
- [x] 前端翻页、刷新和切换页大小不会显示旧过滤条件或超范围页码。
- [x] 现有 Overview KPI 和 Top 摘要行为不被破坏。

### Spec Delta

```json
[]
```

### Log

- [2026-12-06] created
- [2026-12-06T05:05:30.165Z] started tests=e6e52b664aa5

### Verification

- 尚未执行
- 2026-12-06T05:06:16.994Z PASS commands=1/1 executed=1 deduped=0 elapsed=20973ms tests=e6e52b664aa5 head=24618dce6c61 dirty=1
  - egress-pagination-regression PASS exit=0

## 补充验证

- 保留功能及既有审计定向回归共 129 项通过。HTTP 测试平台收到的 TraceId 与共用传输层审计一致，失败登录日志可按请求阶段检索该值。
- 出站和 Overview 聚合、前端契约 58 项通过。
- 生产前端构建通过。本地 Chrome 使用实际 Docker API 验证出站分页。
- 待使用实际 MSS 业务平台和部署环境执行人工验收场景。
