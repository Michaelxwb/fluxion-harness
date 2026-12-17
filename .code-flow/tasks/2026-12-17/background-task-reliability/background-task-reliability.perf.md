# background-task-reliability 性能复测记录

- 基线：`7cd3e756`（独立 git worktree）
- 候选：当前工作树（含 BTR-C01..C10 修复）
- 环境：同一台机器、同一隔离 PostgreSQL（`tests.acceptance.datastores` 临时库，alembic head）
- 方法：同一脚本交替采样 2 轮；正常心跳 `renew_execution` 100 次/轮；正常终态 `_finalize_run`/`_finalize_failed` 各 25 次/轮（每次新会话/Run/提交）；SQL 数由 SQLAlchemy `before_cursor_execute` 计数；耗时墙钟由 `perf_counter` 统计。
- 说明：脚本不创建 RuntimeSnapshot，`_finalize_run` 的 memory enqueue 会记录 `memory_job_enqueue_failed` 告警，该告警两侧一致，不影响 SQL/耗时对比。

## 原始结果

```json
{
  "round": 1,
  "candidate": "baseline",
  "heartbeat_renew": {
    "samples": 100,
    "sql_per_call": "100 samples: 1..1",
    "median_ms": 1.949,
    "p95_ms": 2.592
  },
  "finalize_completed": {
    "samples": 25,
    "sql_per_call": "25 samples: 21..21",
    "median_ms": 9.595,
    "p95_ms": 12.823
  },
  "finalize_failed": {
    "samples": 25,
    "sql_per_call": "25 samples: 21..21",
    "median_ms": 7.869,
    "p95_ms": 8.6
  }
}
{
  "round": 2,
  "candidate": "baseline",
  "heartbeat_renew": {
    "samples": 100,
    "sql_per_call": "100 samples: 1..1",
    "median_ms": 1.883,
    "p95_ms": 2.516
  },
  "finalize_completed": {
    "samples": 25,
    "sql_per_call": "25 samples: 21..21",
    "median_ms": 8.377,
    "p95_ms": 9.709
  },
  "finalize_failed": {
    "samples": 25,
    "sql_per_call": "25 samples: 21..21",
    "median_ms": 8.173,
    "p95_ms": 9.229
  }
}
{
  "round": 1,
  "candidate": "current",
  "heartbeat_renew": {
    "samples": 100,
    "sql_per_call": "100 samples: 1..1",
    "median_ms": 1.876,
    "p95_ms": 2.347
  },
  "finalize_completed": {
    "samples": 25,
    "sql_per_call": "25 samples: 20..20",
    "median_ms": 8.426,
    "p95_ms": 10.815
  },
  "finalize_failed": {
    "samples": 25,
    "sql_per_call": "25 samples: 20..20",
    "median_ms": 8.486,
    "p95_ms": 9.732
  }
}
{
  "round": 2,
  "candidate": "current",
  "heartbeat_renew": {
    "samples": 100,
    "sql_per_call": "100 samples: 1..1",
    "median_ms": 1.809,
    "p95_ms": 2.635
  },
  "finalize_completed": {
    "samples": 25,
    "sql_per_call": "25 samples: 20..20",
    "median_ms": 9.011,
    "p95_ms": 12.245
  },
  "finalize_failed": {
    "samples": 25,
    "sql_per_call": "25 samples: 20..20",
    "median_ms": 7.924,
    "p95_ms": 8.639
  }
}
```

## 结论

- 心跳续租：SQL 次数保持 1 次/调用；中位/P95 落在基线同一量级（两轮中位数均约 1.8–1.9ms）。
- 正常 COMPLETED/FAILED 终态：SQL 次数从基线 21 降为 20（TASK-007 去掉终态不写 continuation 的多余锁）；耗时与基线同量级，未出现退化。
- 新增路径的 SQL/Redis/槽位/预算测试见 TASK-001/002/006/007 声明套件及本 TASK Review 修复回归（`test_configuration_inventory`、`test_logging_redaction`、Worker/Browser 等）；未新增表、队列、Redis 状态或后台任务。
