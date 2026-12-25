# Console 数据库连接池独立配置

## 1. 文档控制

PRD-20261225-01 · v0.2 · 2026-12-25 · 已按用户指定的每进程默认值更新

## 2. 背景与目标

Console、Agent Runtime 和 Agent Worker 的业务连接池已按进程独立创建，但都读取同一组 DB_*。调整公共参数会同时改变 Console 的连接上限和等待时间。目标是让运维可独立调整 Console，保留 Runtime 与 Worker 共用的一组参数。

## 3. 用户与场景

- US-01 运维需要根据后台与 Agent 各自负载调整连接池，并在发布前确认 PostgreSQL 连接预算。
- US-02 开发人员需要在本地与 K8s 使用一致的配置规则。

## 4. 功能与验收

- FEAT-01（US-01、US-02）Runtime 与 Worker 继续读取 DB_POOL_SIZE、DB_MAX_OVERFLOW、DB_POOL_TIMEOUT_SEC。Console 只读取对应的 CONSOLE_DB_POOL_SIZE、CONSOLE_DB_MAX_OVERFLOW、CONSOLE_DB_POOL_TIMEOUT_SEC。独立配置池大小、额外连接上限与获取连接的等待超时。
- FEAT-02（US-02）Console 每进程默认 10 条常规连接和 10 条额外连接，Runtime 和 Worker 每进程各默认 50 条常规连接和 0 条额外连接。两组均默认等待 5 秒。只设一组或只设一个字段时，其余字段取各自默认值。非法值在配置加载时明确报错。
- FEAT-03（US-01）验证两组参数独立生效。仅将 Console 池大小改为 5 时，按当前仓库默认部署，Console 4 进程合计上限为 60，Runtime 和 Worker 分别为 400 和 200，业务池（含额外连接）总上限为 660。只改公共池大小时 Console 保持自身配置。预检与实际进程使用的参数一致，维护预留单独核算。

## 5. 非功能要求

NFR-01 默认部署的业务池（含额外连接）连接上限由 160 调整为 680。回归测试检查真实引擎的连接池参数和容量核算，使用隔离数据库验证服务取用连接。

## 6. 范围与边界

覆盖本地配置示例、K8s 配置与发布说明、容量预检和相关测试。保留现有数据库地址、凭据、进程数、副本数及 Worker 降级专用连接。Gateway 和 Connector 不增加数据库连接。无需变更数据库结构。

## 7. 发布风险与待确认项

原 DB_* 仍覆盖 Agent 组默认值，Console 独立读取 CONSOLE_DB_*。发布前核对两组实际配置和 PostgreSQL 可分配连接预算。用户确认线上 PostgreSQL 的 max_connections 为 1500。该值是整个数据库实例的上限，业务池按 680 单独核算，发布时还应考虑其他应用及滚动更新。

## 8. 已有规范约束

- arch/harness-arch#RULE-002 限定 Gateway 不持库，对应第 6 节。
- test/harness-test#RULE-test-001 要求以真实依赖验证跨服务数据库行为，对应 NFR-01。
