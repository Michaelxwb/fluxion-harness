# 管理台审计与运行详情

2026-12-30 · [需求 FEAT-01、04、05](baseline-regression-fixes.prd.md) · [验收 S-01、S-04、B-02、E-03](baseline-regression-fixes.scenarios.md)

## 审计筛选与导出

`AuditFilterBar` 复用 DateRangeFilter。用所选本地日的起点及末日最后一微秒生成带时区的精确时间，兼顾跨时区及夏令时日期。列表与导出都走 `auditService`，沿用后端闭区间，保持非日历调用的原始精度。默认操作视图仍导出所有命中明细。显式选择运行时，`AuditExportButton` 保留权限判定，禁用提交并显示中英文原因，清除筛选后恢复。后端拒绝聚合行的约束保持，禁止忽略用户条件。

## 追踪分页

`AuditTraceSideSheet` 的普通追踪和出网下钻共用页脚和 `useAuditList`，查询由追踪身份和侧栏页码决定，切换身份从第一页开始，独立于主列表。沿用公共侧栏、键盘操作和加载、失败、空状态，不新增路由或样式。详情复制使用当前显示的安全文本。

|步骤|失败与并发处理|验证|
|---|---|---|
|筛选、翻页、重试|迟到请求不能覆盖新条件，失败保留当前结果与重试入口。关闭或切换后清除原页状态。|S-04、E-03 和行为测试|
|导出与下载|沿用幂等提交与原筛选，禁止在不支持的条件下重试旧提交。下载按独立明细清单核对。|B-02、E-03|
|日期边界 R3|本地日界按日历确定，不固定加一天的毫秒数。精确时间进入同一服务参数。|B-02 的前后各一微秒以及数据库回归|

分页只请求目标页，复用现有接口，无全量前端缓存或数据迁移。按页面构建回退。验收人另核真实浏览器下载及小租户，无阻塞性未决问题。

## Spec Compliance Matrix

|规则|落点|
|---|---|
|`ui/harness-ui#RULE-001`、`ui/harness-ui#RULE-002`、`ui-detail/harness-ui-detail#RULE-ui-detail-001`|筛选、明细粒度与追踪侧栏|
|`frontend/harness-frontend#RULE-front-001`、`api/harness-api#RULE-api-001`、`time/harness-time#RULE-time-001`|复用服务、分页与带时区时间|
|`logging/harness-log#RULE-002`、`i18n/harness-i18n#RULE-i18n-001`、`test/harness-test#RULE-test-001`|历史追踪有据可查，双语提示与真实服务验收|
