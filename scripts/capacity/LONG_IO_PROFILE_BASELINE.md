# Long-IO Skill mixed capacity baseline (TASK-019 / FEAT-21)

可复跑命令（真实四单元隔离栈，真实 PostgreSQL/Redis/uvicorn + 真实 HTTP 模型协议探针；
Skill 真实下载/上传 HTTP、写读 workspace 大文件、登记大输出，混合流式对话）：

```bash
uv run python scripts/capacity/long_io_skill_profile.py \
  --profile tests/capacity/profiles/long-io-skill-mixed.example.yml \
  --ladder 1,2 \
  --json-out /tmp/longio-profile.json \
  --report-out /tmp/longio-profile.md
```

Profile hash：`1b19fca8a266c7cbcc074a49d2fe1330b43760e5e59dbe1c3a99b4cf90e81173`
（`long-io-skill-mixed`：Sync Skill inline grace 2000ms 后转等待，sleep 2.5s，
download/upload/output 各 1 MiB，workspace 文件 4 MiB；每步 `N` 个 Skill Run + 2 个流式聊天 Run）。

## 本地基线（2026-12-24，macOS 本地隔离栈，非生产容量结论）

命令使用默认示例 profile、`--ladder 1,2`；历史基线由修复前脚本生成（`all_completed` 口径已改为
按每条 Run 的真实 DB `status=COMPLETED` 且数量齐全校验；目标环境复测由 V01/TASK-020 回填）。

| N | Skill runs | Chat runs | Skill final P95 ms | Chat first-delta P95 ms | 输出登记 bytes | Redis ops | Runtime CPU max % | Runtime RSS max MB |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 1 | 2 | 3500.3 | 356.0 | 1,048,580 | 380 | 113.2 | 241.6 |
| 2 | 2 | 2 | 3582.9 | 374.6 | 2,097,150 | 484 | 174.6 | 332.4 |

分段观测（N=2）：inline grace P50 2026.5ms、等待态 P50 1028.2ms、Skill 总执行 P50
3060.8ms、收尾 P50 180.1ms；event loop lag P95 100ms（桶粒度），GC pause P50 0.5ms；
DB pool checkout P50 0.5ms/P95 1ms，commit 调用 P50 1ms/P95 5ms；受控 HTTP
download/upload 每 Skill 各 1,048,576 B；持久 `TOOL_CALL` 状态与输出登记均由真实
PG/共享卷完成；`local_skill_wait_total` 记录 WAITING/ENTERED 与 EXITED/COMPLETED。
依赖/启动 import 记录：`uv.lock` sha256 `2e34c605...f367`，Runtime 主模块 import ~699ms /
RSS ~133MB，Worker 主模块 import ~540ms / RSS ~111MB；本地隔离栈无容器镜像，镜像体积由
V01/TASK-020 在目标环境记录。指标 label 审计检查 939/952 个样本，无高基数/路径/凭据违规。

JSON 报告（`/tmp/longio-profile.json` 的 schema 由 `tests/capacity/test_long_io_skill_profile.py`
锁定）含每步：
- `runs`（admission/first-delta/final P50/P95、完成/失败/错误）
- `skill_stages_ms`（startup / inline_grace / wait / execution / finalize）与 `skill_execution_ms`
- `local_skill_wait`、`output_registration`（stage/status 计数、字节、耗时、失败计数）
- `document_parse`（共享 A09 抽取器 observer 的 status/queue/run/inflight 指标；本 profile 无文档附件，
  `available=false`、`exercised=false` 诚实标注）
- `runtime`（admission、queue timeout、slots/inflight/queue、DB pool checkout/commit、Redis commands、
  event loop lag、GC pause、单元/子进程 CPU/RSS）
- `controlled_http`、`runs_detail`、`label_audit`；environment 记录依赖/启动 import/cgroup 缺失原因。

## 边界与用途

- 本结果只证明本地隔离栈 harness 可复跑、字段完整、真实组件链路无 mock；**不冒充**目标 NFS/1C/2Gi
  容量结论（V01/TASK-020 复测并回填目标 N/镜像体积/cgroup）。
- 回归/架构护栏由 `tests/capacity/test_long_io_skill_profile.py` 锁定：阻断新增固定 Skill 并发上限、
  降低 `executionConcurrency` 默认值；锁定输出登记流式读取/单次哈希（I02 默认双检保留）与沙箱隔离不退化。
