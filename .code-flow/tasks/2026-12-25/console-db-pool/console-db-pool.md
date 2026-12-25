---
{"version":1,"requirement":"console-db-pool"}
---
# Console 独立数据库连接池配置

## TASK-001: 独立配置 Console 并按服务核算连接池

- **Status**: done
- **Depends**:
- **Source**: console-db-pool.design.md#3.2、3.3、3.4、3.5、4
- **Scenarios**: S-01, S-02, E-01, E-02, B-01
- **Spec-Refs**: arch/harness-arch, test/harness-test
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/infrastructure/db.py, apps/agent-worker/src/muad_agent_worker/infrastructure/db.py, tests/capacity/test_capacity_webchat_load_profile.py, packages/common/src/muad_common/settings.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/db.py, .env.example, deploy/k8s/base/configmap.yaml, deploy/k8s/README.md, build/INTRANET-K8S-DEPLOY.md, scripts/check_agent_capacity_deployment.py, docs/configuration-inventory.csv, tests/capacity/profiles/**, tests/acceptance/capacity/**, tests/architecture/**, tests/contracts/test_capacity_webchat_startup_schema.py, tests/test_settings.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[{"id":"pool","argv":[".venv/bin/python","-m","pytest","-q","--tb=short","tests/test_settings.py","tests/contracts/test_capacity_webchat_startup_schema.py","tests/architecture/test_capacity_webchat_deployment_preflight.py","tests/architecture/test_capacity_webchat_runtime_worker_deploy.py","tests/architecture/test_capacity_webchat_hpa_budget.py","tests/architecture/test_capacity_webchat_configmap_ingress.py","tests/capacity/test_capacity_webchat_load_profile.py","tests/test_configuration_inventory.py","tests/acceptance/capacity/test_db_pool_isolation.py"],"timeout":240,"parallel":false}]
```

### Description

FEAT-01 至 FEAT-03、NFR-01 一起交付。Runtime 和 Worker 沿用 DB_*，每进程默认 50 条，额外连接为 0。Console 独立使用 CONSOLE_DB_*，每进程默认 10 条，额外连接为 10。两组默认取连接超时均为 5 秒。

- **Invariants / Failure cases**: 各进程独立管理连接池。未设置时使用本组默认值，非法配置明确报错。预检按生效配置核算，未知或超预算不得静默通过。池满超时后释放可重新取用，退出时清理引擎。
- **Verification**: S-01/S-02 对照引擎与预检，验证业务池含额外连接上限 680、单组覆盖、部分覆盖和重启。E-01/E-02 验证非法值和 300 预算拒绝。隔离 PostgreSQL 实测取连接、等待和释放。B-01 由运维在隔离发布环境核实滚动更新及回退，保留部署前的容量检查。
- **Non-goals / Compatibility**: 不改线上 PostgreSQL 的 1500 上限、CI 的 300 上限、凭据、表结构、部署副本、Worker 降级池和无数据库服务。原公共变量不再控制 Console，升级前核对旧覆盖，回退恢复原配置并重启。无数据迁移，不修改已有规范。

### Checklist

- [x] 配置、引擎及本地和 K8s 示例同步，确认三服务配置隔离。
- [x] 容量预检、配置清单和测试夹具同步。两份 WebChat 示例使用 800 评估预算，保留不足预算失败分支。
- [x] 运行声明测试，验证不依赖开发库且无跳过的关键用例，记录结果。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created
- [2026-12-25T07:44:38.235Z] started tests=19e3a9530995
- [2026-12-25T08:01:50.278Z] reopen: Console 默认常规连接 10，额外连接 10

### Verification

- 扩展回归 1045 项通过，含隔离 PostgreSQL 实测和容量报告。Ruff 和定向 mypy 通过。滚动升级与回退待部署环境人工验证。
- 2026-12-25T07:56:45.928Z PASS commands=1/1 executed=1 deduped=0 elapsed=24751ms tests=648d2b502c2d head=c24cb39b6c5f dirty=1 tests-changed
  - pool PASS exit=0
- 2026-12-25T08:02:50.606Z PASS commands=1/1 executed=1 deduped=0 elapsed=27361ms tests=648d2b502c2d head=c24cb39b6c5f dirty=1 tests-changed
  - pool PASS exit=0
