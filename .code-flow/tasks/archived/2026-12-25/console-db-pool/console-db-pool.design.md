---
design_template: lite
---
# Console 数据库连接池独立配置设计

## 1. 文档控制

2026-12-25 · v0.1 · 设计评审中。范围见同目录 PRD。

## 2. 需求与验收

| 需求 | 参数约束与验收 | 场景 |
|---|---|---|
| FEAT-01 | Console 独立，Runtime 与 Worker 共用参数，各进程持有自己的池 | S-01、S-02 |
| FEAT-02 | 池大小为正整数，额外连接为非负整数，等待秒数为有限正数。未配置的字段按本组默认值补全 | S-02、E-01 |
| FEAT-03、NFR-01 | 按服务核算 PostgreSQL 及每进程文件描述符预算。对比真实引擎和预检输出，超预算阻止发布 | B-01、E-02 |

验收使用独立环境、真实 SQLAlchemy 引擎和隔离 PostgreSQL。人工步骤见同目录 scenarios。无新页面、存储字段或 HTTP 契约。

## 3. 技术设计

### 3.1 现状和调用关系

三个服务的 infrastructure/db.py 中 get_engine() 均从 packages/common/src/muad_common/settings.py 的 SharedSettings 读取相同字段并逐进程缓存。Runtime 的 application/run_service.py 还按池容量计算并发限制。Worker 的 worker/leader_fallback.py 有独立的降级连接。本次不改变这些机制。

### 3.2 配置与接口

| 服务 | 常规连接 | 额外连接 | 等待秒数 |
|---|---|---|---|
| Runtime、Worker | DB_POOL_SIZE=50 | DB_MAX_OVERFLOW=0 | DB_POOL_TIMEOUT_SEC=5 |
| Console | CONSOLE_DB_POOL_SIZE=10 | CONSOLE_DB_MAX_OVERFLOW=10 | CONSOLE_DB_POOL_TIMEOUT_SEC=5 |

SharedSettings 定义默认值和校验。Console 引擎仅使用 console_db_*，不用 DB_* 作回退。保留两组环境变量方便本地和部署端独立覆盖。同步 .env.example、基础 ConfigMap、发布说明和配置清单，Helm 沿用 muad-common。开发机现有 .env 显式写了 DB_POOL_SIZE=10，保持用户配置，需移除该覆盖或显式改值才会应用 50。

### 3.3 容量核算与验证

scripts/check_agent_capacity_deployment.py 的 _effective_pool 和 check_db_pools 相关检查按角色识别配置，Deployment 显式值优先，再读取引用的 ConfigMap，缺省字段回到同组定义。避免预检误用开发机 .env。tests/acceptance/capacity 中的预算、Console 覆盖键和测试夹具同步区分服务。预检按服务线性求和，无每请求额外开销。

默认拓扑见 tests/capacity/profiles/agent-capacity-webchat*.example.yml。Console 1×4×(10+10)=80，Runtime 8×1×50=400，Worker 4×1×50=200，业务池合计 680。Worker 降级连接另计 4×3=12，叠加后 692。另留维护、其他应用和发布重叠余量。连接上限不代表实际占用。

建议将两份示例 profile 的评估场景设为 800，保留 300 预算下应失败的回归用例。800 仅为示例，不能据此认定真实环境可用。已有本地容量场景按实际预算显式设置较小池，保留其资源边界。不得自动修改 PostgreSQL 服务端上限。

### 3.4 失败、并发与恢复

| 阶段 | 可观察结果和处理 | 验收 |
|---|---|---|
| 参数校验 | 非法配置导致启动失败，记录字段名，修正后重启，不输出 DSN | E-01 |
| 发布检查 | 预算不足或无法确认实际值时提供分项和缺口，先核实资源或调低池，重试不写库 | E-02 |
| 滚动更新 | 旧进程持有旧池，新进程使用新值。监测新旧进程总连接，容量不足暂停或恢复原配置，退出时沿用 dispose_engine 释放池 | B-01 |
| 取连接 | 池满延续原超时行为，沿用会话回滚和关闭逻辑。隔离测试验证释放后可再次取连接 | 自动化 |

### 3.5 演进与测试

不改变凭据、数据库表、进程数、HPA 或 Redis。无需数据迁移。旧版 Console 仅读 DB_*，回滚时恢复原公共参数并重启。建议验证 tests/contracts/test_capacity_webchat_startup_schema.py、tests/architecture/test_capacity_webchat_deployment_preflight.py、tests/test_configuration_inventory.py 和隔离服务引擎测试。

## 4. 评审风险

1. 用户提供的线上实例上限为 1500。业务池含额外连接共 680，另有 Worker 降级专用连接至多 12。运维发布前核实其他服务、运维和新旧进程并存的连接余量。
2. 保留超额拒绝测试；示例预检预算与线上 PostgreSQL 实例上限、CI 数据库上限各自独立。
3. Runtime 的并发限制随池变大，发布前由压测负责人核对等待时间和数据库峰值。旧配置仍可能覆盖默认值。

## Spec Compliance Matrix

| 规则 | 设计落点 |
|---|---|
| arch/harness-arch#RULE-002 | Gateway 不创建数据库池，不计入 PostgreSQL 连接总量 |
| test/harness-test#RULE-test-001 | 真实引擎与隔离 PostgreSQL 验证连接获取、超时和释放 |
