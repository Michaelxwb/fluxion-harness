---
design_template: full
requirement: audit-list-performance
status: draft
---

# 审计列表性能优化 · 后端设计

## 1. 目标与依据

优化 Console 审计默认操作视图，保留用户看到的行、出网统计、筛选选项和分页总数。需求基线来自本轮代码分析和已归档的操作视图设计。[原设计](../../archived/2026-11-17/audit-operation-view/audit-operation-view.backend.design.md)

`GET /api/v1/audits` 串行执行 `count`、`page`，按需再执行 `filter_options`。默认操作视图在 `count` 和 `page` 中对 RUN、CONFIG、EGRESS 一起做窗口分组，再从同一个 `listed` CTE 取 RUN、出网统计并做关联。有类型筛选时跳过 RUN 合并，固定类型也让 PostgreSQL 剪掉无关投影分支。[当前实现](../../../../apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/audit_query_repository.py)

隔离 PostgreSQL 16 的初次合成投影实验复现了全列表自连接的超时。此次用仓库迁移后的真实表复验，确定了出网筛选和窗口计算的先后顺序。执行计划、测量边界及数据分布见 §4.2。

## 2. 接口与结果契约

| 路径或输入 | 处理口径 |
| --- | --- |
| 解析为 `operation`，且 `audit_type` 为空 | 使用新查询源。覆盖省略 `view` 的默认请求，以及带其他筛选条件的显式 `operation` 请求。 |
| `operation` 带具体类型，或解析为 `detail` | 走现有查询。显式 `EGRESS` 仍在操作视图归组，步骤明细仍逐条返回。 |
| 分页 | 先过滤、归组和吸收，再给出精确 `total`。按 `occurred_at DESC, audit_id DESC` 排序，使用当前页码和页大小。越过末页时 `items=[]`，`total` 仍为实际总数。 |
| `include_filter_options=true` | 在原始投影上按现有筛选范围计算。资源类型选项受当前执行结果约束，执行结果选项受当前资源类型约束，二者都取全匹配范围。 |
| 响应与下钻 | 沿用 API 封套、列表字段与空值口径、参数校验和授权。详情、出网逐条记录与全量明细导出继续使用现有投影。 |

`_where` 继续在归组前按投影字段过滤，包括关键词、投影后的执行结果、时间、Trace 和 Run/Task 条件。例如一次 Run 若被结果或关键词过滤，而它的出网仍命中，出网组要继续作为独立行。若同一个 Run 的部分出网命中，RUN 上只统计这些出网。资源类型和状态选项继续反映原始匹配行，列表使用现有归组后的展示规则。

## 3. 查询设计

### 3.1 分支与合并

在 `AuditQueryRepository` 的 `_list_source` 中只为默认操作路径选用新构形。`count` 与 `page` 复用这一个查询源。阶段如下。

| 阶段 | 输入与产出 |
| --- | --- |
| 过滤投影 | 从现有投影复用 CONFIG、RUN、EGRESS 的字段表达式，先取每种类型并应用同一份投影条件。每份来源保留租户与软删谓词，用户输入继续经绑定参数。输出列名、类型和时间表达式与统一投影对齐。 |
| CONFIG | 每条匹配记录直接产出一行，出网字段为空。 |
| RUN 计数 | 从匹配的 EGRESS 中取 `task_id IS NULL AND run_id IS NOT NULL`，按 `run_id` 聚合总次数与 `BLOCKED`、`DENIED` 次数。从匹配的 RUN 左关联该聚合结果，每个 RUN 至多关联一行。 |
| EGRESS 代表行 | 先按匹配 RUN 的 `run_id` 做反连接，排除已归入 RUN 的原始出网。对留下的行复用现有分组窗口，按组取最新记录，同时计算次数及最差状态。任务级组保留，RUN 缺失、已软删或被当前筛选排除时，对应出网独立成行。 |
| 最终结果 | `UNION ALL` 拼接三个输出。`count` 对该行集计数，`page` 给同一行集排序并分页。由既有服务层组装列表回包。 |

提前排除的单位是完整的 Run 级出网组。同一组的每一行都满足 `task_id IS NULL` 且具有同一个 `run_id`，所以它们会一起通过或一起被排除。每一条 Task 级记录的反连接键都是 SQL `NULL`，即使其 Task UUID 等于某个 Run UUID，它也会进入窗口。RUN 的计数取自**排除之前**的匹配出网，否则被吸收的条数会被算成零。

### 3.2 出网分组规则

| 记录形状 | 分组身份与归属 |
| --- | --- |
| `task_id` 有值，包括同时带 `run_id` | 按 Task 身份分组，独立于 RUN 吸收。 |
| 只有 `run_id` 有值 | 按 Run 身份分组，仅在同一筛选下有匹配 RUN 时被吸收。 |
| `task_id IS NULL AND run_id IS NULL` | 窗口按 `audit_id` 逐条保留。当前 EGRESS 数据库约束要求至少一个关联键，该形状只涉及投影的防御性处理。 |

Task UUID 和 Run UUID 可以相同。分组保留两套身份，`coalesce(task_id, run_id)` 作为单独分组键会把这两组混在一起。

组的代表记录由 `occurred_at DESC, audit_id DESC` 决定。状态优先级为 `BLOCKED`、`DENIED`、`FAILED`，计数范围是该组内命中筛选的记录。RUN 行只接收计数，展示状态仍由 RUN 自己决定。服务层沿用当前展示规则，EGRESS 单记录使用原字段，多记录组可显示聚合状态与计数，RUN 有一条匹配出网时也展示计数。[现有列表投影规则](../../../../apps/console-platform/backend/src/muad_console_platform/application/audit_query_service.py)

### 3.3 SQL 组装与字段边界

保留 `_list_source` 的签名和 `count`、`page` 两个调用点。明细路径先返回；具体类型的操作视图继续调用 `_group_egress(filtered)`。剩余的默认操作路径用下列 SQL 替换 `_attach_run_egress`。尖括号表示仓库内的固定 SQL 片段，`<where>` 是同一份 `_where` 输出，包含 `WHERE` 关键字。所有绑定值由现有调用点传入。

```sql
WITH matched_runs AS (
    SELECT * FROM (<_RUN_PROJECTION_SQL>) p <where>
), matched_egress AS (
    SELECT * FROM (<_EVENT_PROJECTION_SQL>) p <where> AND p.audit_type = 'EGRESS'
), run_counts AS (
    SELECT run_id, count(*) AS egress_count,
           count(*) FILTER (WHERE result_status IN ('BLOCKED', 'DENIED')) AS egress_blocked_count
      FROM matched_egress
     WHERE task_id IS NULL AND run_id IS NOT NULL
     GROUP BY run_id
), visible_egress AS (
    SELECT g.* FROM matched_egress g
     WHERE NOT EXISTS (
         SELECT 1 FROM matched_runs r
          WHERE r.run_id = CASE WHEN g.task_id IS NULL THEN g.run_id END
     )
)
SELECT <c 的 LIST_COLUMNS>, NULL::bigint AS egress_count, NULL::text AS egress_status,
       NULL::bigint AS egress_blocked_count
  FROM (<_EVENT_PROJECTION_SQL>) c <where> AND c.audit_type = 'CONFIG'
UNION ALL
SELECT <r 的 LIST_COLUMNS>, n.egress_count, NULL::text, n.egress_blocked_count
  FROM matched_runs r LEFT JOIN run_counts n ON n.run_id = r.run_id
UNION ALL
SELECT <e 的 LIST_COLUMNS>, e.egress_count, e.egress_status, e.egress_blocked_count
  FROM (<_group_egress('SELECT * FROM visible_egress')>) e
```

事件投影由同一份 `_EVENT_PROJECTION_SQL` 按固定类型选择。现有 UNION 的首个 SELECT 定义列别名，EGRESS 分支按位置继承；直接截取该分支的 SQL 文本会失去这组列名。原型使用完整投影作派生表，实际计划将 TOOL、MODEL 分支剪除。每个输出按 `LIST_COLUMNS` 的既定顺序展开，再附三个统计字段，把窗口内部的 `grouped` 和 `row_rank` 留在查询内部。RUN 无匹配出网时，左连接产生空值；存在匹配出网但无拦截时，`egress_blocked_count` 是数值 0。全局排序和分页仅在 `page` 的外层发生。

## 4. 验证与发布

### 4.1 自动化回归

在 `test_audit_query_api.py` 使用隔离 PostgreSQL 和现有 API、会话夹具。以下是拟新增的确定性数据，行标识代表不同的固定 UUID，时间从早到晚。将测试限定到该租户和这批数据，另放一行其他租户记录和一行已软删 EGRESS 验证隔离。

| 顺序 | 记录与标识 | 关联与字段 |
| --- | --- | --- |
| 1 | 配置 C | 普通配置变更 |
| 2 | 运行 R | 状态成功，动作 `WEBCHAT` |
| 3、4 | 出网 U1、U2 | 只有 `run_id=R`。U1 被拒绝，动作含 `/r-only`；U2 成功，动作 `WEBCHAT`。 |
| 5（同一时间） | 出网 T1、T2 | 两条都带 `task_id=R`、`run_id=R`。T1 被拦截，T2 成功，T2 的审计 ID 较大。 |
| 6 | 出网 O | 只有 `run_id=Q`，Q 已软删，O 可见。 |

| 调用 | 应断言的有序输出或字段 |
| --- | --- |
| 默认操作视图，每页两行 | 三页依次为 `[O,T2]`、`[R,C]`、`[]`，每页 `total=4`。T2 保留自己的标识和动作，展示状态 `BLOCKED`，总次数 2、拦截次数 1。R 展示 `SUCCESS`，总次数 2、拦截次数 1。 |
| `keyword=/r-only` | 仅 U1，`total=1`，状态 `DENIED`。单条 EGRESS 回包省略聚合计数字段。 |
| `action=WEBCHAT` | 仅 R，吸收 U2，`egress_count=1`、`egress_blocked_count=0`。 |
| `result_status=BLOCKED` | 仅 T1，以 T1 的标识和动作返回；筛选发生在选择代表行之前。 |
| `view=detail&audit_type=EGRESS&run_id=R` | 两条 Run 级原始记录 U2、U1。改按 `task_id=R` 查询得到 T2、T1。两种下钻范围与列表的次数分别相符。 |

对拍旧查询用于设计和改造验收。长期回归按以上预期行和字段断言，无需在仓库保存两套列表实现。现有筛选选项、详情、导出与脱敏回归继续覆盖相应契约。[现有查询回归](../../../../tests/console_platform/test_audit_query_api.py) · [人工边界场景 B-01、B-02](audit-list-performance.scenarios.md)

建议相关回归使用一次框架调用。

```sh
uv run python -m pytest -q tests/console_platform/test_audit_query_api.py tests/console_platform/test_audit_detail_api.py tests/console_platform/test_audit_export_api.py tests/test_audit_redaction.py
```

### 4.2 真实表上的设计验证

使用仓库 `a652752c`、Alembic `0066`、独立 PostgreSQL 16.15 容器。生成两个租户，令 N 分别为 5,000 和 250。每个租户各写入 4N 条 CONFIG、N 条 RUN、N 条 EGRESS、N 条 TOOL 和 N 条 MODEL，软删其中一个 RUN。出网按序号循环引用前 N/2 个 RUN，每第三条出网同时携带与该 RUN UUID 相等的 Task UUID，每四条轮换拒绝、拦截、成功与失败。名称、任务事件等关联表使用迁移后的初始数据量。

执行 `ANALYZE` 后，以默认规划参数执行 `EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON)`。分页取完整列表字段，每页 15 行。每条完成的查询预热一次，表内为随后三次的数据库执行时间中位数。超时时间为 3 秒。

| 租户 / 查询形状 | 精确 count | 首页 | 第 101 页 | 每个出网窗口的输入行数 |
| --- | ---: | ---: | ---: | ---: |
| 大租户，现有查询 | 超时 | 超时 | 未采样 | 未取得实际值 |
| 大租户，先窗口再排除已吸收组 | 23.3 ms | 25.9 ms | 26.3 ms | 5,000 |
| 大租户，先排除已吸收组再窗口（选用） | 18.0 ms | 20.6 ms | 21.4 ms | 1,668 |
| 小租户，现有查询 | 3.9 ms | 4.1 ms | 未采样 | 1,499（含 RUN、CONFIG） |
| 小租户，选用方案 | 1.9 ms | 2.0 ms | 2.2 ms（空页） | 84 |

大租户旧计划的顶层 `Nested Loop Left Join` 估计输出 150 行。选用方案的操作查询未执行 TOOL、MODEL 底表扫描。另经现有服务层单独测得大租户筛选选项的两轮中位数为 13.7 ms、14.6 ms，含应用到本机数据库的往返。该项继续随主列表返回。

等价性分两层核对。

- **SQL 的全量行和字段**。对默认大租户 26,666 行、小租户 1,333 行，及仅命中出网的关键词、拦截结果、单个 Trace、无匹配共六种输入，比较现有查询和两种分支方案。对全部列表字段及三列统计做双向 `EXCEPT ALL`，每组差异均为零。这一步单独关闭 Nested Loop，让旧查询能在有界时间内输出完整行集。
- **列表项及顺序**。把 §3.3 SQL 中的占位符用仓库实际片段展开，经 `AuditQueryService.list_audits`、SQLAlchemy 和 asyncpg 绑定参数，在小租户上与现有实现逐组比较有序的 `items` 和 `total`。16 组均一致，含第一页、第二页及越界页、资源类型和 ID、Actor、Agent、动作、执行结果、Trace、Run、Task、时间范围、关键词及组合条件。

### 4.3 实现后的复验与发布

把 §4.1 的确定性断言和原有 API 回归跑过，再用最终实现复测 §4.2 两种租户。核对代表行、排序、空页和选项，以及窗口实际输入、连接循环次数、读缓冲与排序溢写。默认路径的 `count`、完整首页都应在同一超时预算内完成并消除对全列表分组结果的反复扫描。若计划偏离，分别检查共享 CTE 的估计与实际行数，以及归组前实际保留了哪些出网行。

接口层另采样默认操作视图、显式 RUN 和 TOOL 明细，默认视图分别带与不带筛选选项，使用同一租户与页大小。浏览器首屏耗时按 S-01 记录。该层同时覆盖认证、序列化、网络和页面渲染，与上表数据库执行时间分别记录。

发布沿用 Console 后端的常规应用版本，回滚粒度为应用镜像。若实测仍由底表读取或时间排序主导，按 `BUFFERS` 和租户选择性另评估具体表的索引。RUN 的 `occurred_at` 由 `COALESCE(start_time, create_time)` 得出，不能用 `create_time` 索引的存在来推断全局排序能被省掉。人工场景按 [S-01、S-03、B-01](audit-list-performance.scenarios.md) 执行。

## Spec Compliance Matrix

| Spec | 设计落点 | 验证 |
| --- | --- | --- |
| `api/harness-api#RULE-api-001` | §2 分页封套与查询参数 | S-01、B-01、B-02、API 回归 |
| `persistence/harness-data` 跨 Owner 只读聚合 | §3.1 租户和软删过滤、复用现有列与关联 | B-01、真实 PostgreSQL 回归 |
| `ui/harness-ui#RULE-002` | §2 操作、明细和导出粒度 | S-01、S-03、导出回归 |
| `secret/harness-secret#RULE-001` | §2 复用白名单投影，验证记录仅保留结果摘要与执行统计 | 脱敏回归 |
| `test/harness-test#RULE-test-001` | §4 隔离真实数据库、人工浏览器场景 | S-01、S-03、B-01、API 回归 |
