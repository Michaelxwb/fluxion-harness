# 审计修复（2026-12-06）· 场景验证记录

- 验证日期：2026-12-09
- 代码基线：`9ef2abd5`（含 TASK-019 与验收夹具修复）
- 本地环境：macOS，dev-unsafe 运行态 + Docker `linux/amd64` bwrap 探针；真实 PostgreSQL/Redis（Docker 探针内为真实 bwrap）
- 结论：**S-01..S-19 的代码路径均有本地证据；S-17、S-18 的生产形态仍缺环境条件；B-01 未做混部基线对比。**

## 结果总表

| 场景 | 状态 | 证据 / 缺口 |
| --- | --- | --- |
| S-01 输出目录 symlink | PASS | `tests/agent_core/test_skill_output_path.py`、`tests/console_platform/test_skill_draft_diagnostics.py`；Docker 探针 `test_s_47` 的相对路径/符号链接拒绝用例通过。canary 未登记、正常输出不回归。 |
| S-02 草稿目录 symlink | PASS | TASK-001 声明的草稿路径诊断/安全打开测试通过；`test_skill_draft_diagnostics.py` 覆盖祖先 symlink 写入拒绝。Docker 草稿 Shell 的旧验收夹具仍有本地 macOS `python` PATH 与 ToolError 形状漂移，未作为本场景判据。 |
| S-03 Internal Channel 服务身份 | PASS | 真实 Console `8000`：`resolve`/`bind` 无 token、错误 token 均 403；`skills` GET 无/错 token 均 403；正确 token `bots` 200、`resolve` 进入参数校验 422。真实 Gateway 聊天链路在本轮浏览器 E2E 已跑通；`tests/acceptance/im_gateway` 108 passed。 |
| S-04 空 platforms 只关闭平台会话 | PASS | TASK-003 声明的 `tests/agent_runtime/test_skill_tools.py`、`test_draft_shell_platform_identity.py`；`tests/platform_sdk` 同口径。 |
| S-06 取消与 park 竞争 | PASS | TASK-005 声明的取消/流中断/等待状态/DB 时钟测试；`tests/agent_runtime/test_cancellation.py`、`test_stream_cancel_midway.py`、`test_tool_wait_state_machine.py`、`test_capacity_webchat_clock_lease.py`。 |
| S-07 迟到结果物化与锁序 | PASS | `test_late_background_result.py`、`test_tool_result_materialization.py`、`test_late_materialization_concurrency.py`；并发双副本单赢家、无行文件清理、锁序断言通过。 |
| S-08 平台设置故障与投递 | PASS | `tests/agent_runtime/test_message_delivery.py`、`test_capacity_webchat_delivery_pump.py`；Worker outbox/投递测试。设置故障保留 attempts、耗尽结算 FAILED、慢批次监督语义由单测覆盖。 |
| S-09 DST 与 1,000 条积压 | PASS | `tests/agent_worker/test_scheduler_misfire.py`、`test_scheduled_v2_recurrence.py`；`test_scheduler.py::test_due_backlog_drains_at_one_moment_with_one_settings_fetch` 单跑通过（1,000 条同一时刻到期、一个 moment 清空）。全量同批跑时该用例曾受共享状态影响只跑到 516，单跑复现通过。 |
| S-10 嵌套 Batch 与混合消息 | PASS | `tests/agent_worker/test_batch_fanin.py::test_b119_partial_terminal_keeps_parent_waiting_and_releases_next_child` 单跑通过；`tests/im_core/test_inbound_batch.py`、`tests/gateway/test_inbound_batch_failure.py` 通过。全量同批跑时该用例曾因共享任务状态失败，单跑复现通过。 |
| S-11 大 Skill 与长 Run | PASS | `tests/console_skill/test_validator_boundaries.py`、`test_skill_context_window.py`；`tests/im_connector/test_outbound_frame_pacing.py`、`test_reply_store_ttl.py`；Docker `test_s_11` workspace shell 3 条通过。`test_s11_long_skill_run_reuses_the_original_stream[360]` 用真实 WeCom 栈和 SYNC 长 Skill 跑 **383.86s**，终态答案经 `aibot_respond_msg` 回到原 stream，`aibot_send_msg` 为空。 |
| S-12 Webhook 超大 body | DEFERRED | `tests/gateway/test_webhook_channel.py`、`tests/architecture/test_k8s_deploy_manifests.py` 通过；基础 ingress 无 `/channels`（架构断言）。按场景说明在未暴露时标记 deferred；暴露后的 413/chunked 实测未做。 |
| S-13 临时空间默认/覆盖 | PASS | `test_settings_tmpfs_limit_reaches_bwrap_size` 验证 16 MiB 进入 bwrap argv；`test_audit_sandbox_limits.py::test_s13_16mib_tmpfs_rejects_17mib_write` 在真实 Docker/bwrap 中写 17 MiB，确认失败可见。生产 Pod 多入口容量未复测。 |
| S-14 启动失败与业务失败诊断 | PASS | 父进程 spawn 结构化、bwrap 窄前置启动失败 `execution_started=false`、普通 `bwrap:` warning、主动失败/超时/取消单测通过；Docker `test_e_02` 真实 bwrap 超时/取消/父进程死亡回收通过。伪造 `bwrap:` 文本的窄模式误判是 TASK-019 已接受的启发式风险。 |
| S-15 进程上限 4096 | PASS（本地模拟） | `test_audit_sandbox_limits.py::test_s15_thread_baseline_4096_succeeds_and_1024_is_not_started`：容器内 1,022 个 UID 线程，4096 时 bwrap 成功，1024 时 bwrap 前置启动失败且 `execution_started=false`。生产 Pod 的 `pids.max` 未复测。 |
| S-16 Worker 空槽补位 | PASS | TASK-016 声明的 slot/claim 测试；真实双 Worker `tests/acceptance/task_schedule/test_recovery.py::test_b141_both_workers_share_same_authoritative_queue` 单跑通过。容量 soak 未做。 |
| S-17 队列深度采样 | PARTIAL | `test_scheduled_v2_claim.py`、`test_worker_metrics.py`、`test_capacity_webchat_worker_console_metrics.py` 通过；本地无 HPA，未验证 HPA 下一轮扩缩决策。 |
| S-18 共享 PVC 登记与下载 | PARTIAL | TASK-018 的元数据登记/重放/回滚/跨租户/版本下载测试；Docker `test_s_47` deliverable 通过。本地用两个临时根模拟共享 PVC，**未在真实两块 PVC 上复测**。 |
| S-19 沙箱启动失败安全重试 | PASS（功能层） | TASK-019 声明 177 passed；Docker `thread_baseline` 在真实 bwrap/1,024 限制下确认 `SANDBOX_START_FAILED`、`execution_started=false`；浏览器聊天已验证模型可见 `retryable` 与模型自行决定。真实 Linux Runtime + 浏览器全链路仍未组合跑。 |
| B-01 混部吞吐对照 | BLOCKED | 需要改前/改后同拓扑、同旧服务负载、同 Worker 槽位和真实混部节点；本地无该基线，未用本地数字冒充。 |

## 本轮新增/修复的验证夹具

- Docker Skill 探针补齐 `jsonschema`、`muad_logging` 等 workspace 路径；`test_e_01`、`test_e_02`、`test_e_05`、`test_s_11`、`test_s_47` 通过。
- 草稿提交夹具补 `invocation_contract`；`test_s_04` 提交用例通过。
- `test_s_47` 的 ToolCall 身份迁移；交付路径通过。
- `docs/configuration-inventory.csv` 重新生成；`test_configuration_inventory.py` 4 passed。
- 修复后提交：`9ef2abd5`。

## 未覆盖/仍红项（不属于审计场景的本地套件）

- 全量 `make acceptance` 在本轮修复前为 80 failed / 485 passed / 11 errors；未在修复后重跑。已知类别：Redis Cluster 未启动（可用 `scripts/ci/start_redis_cluster.sh`）、MSSW 会话 404、部分 Runtime 提交/投递长用例、`user_skill_sandbox` 的 S-45/S-48 非干扰基线与 Pillow 模块名漂移。
- 这些不影响上面的场景结论，但**不能把本轮报告当成全量 CI 绿**。

## 复跑命令（场景相关）

```bash
# S-01/S-02/S-04/S-06..S-10/S-12/S-14..S-19 声明测试（674 条）
uv run pytest -q tests/agent_core/test_skill_output_path.py ...
# S-03
uv run pytest -q tests/acceptance/im_gateway
# S-16 真实双 Worker
uv run pytest -q tests/acceptance/task_schedule/test_recovery.py::test_b141_both_workers_share_same_authoritative_queue
# S-13/S-14 真实 bwrap Docker 探针
uv run pytest -q tests/acceptance/user_skill_sandbox/test_e_01.py tests/acceptance/user_skill_sandbox/test_e_02.py
# S-11 六分钟长 Skill Run（默认 acceptance/容量命令均跳过；显式开启）
MUAD_RUN_S11_SIX_MINUTE=1 uv run pytest -q 'tests/acceptance/capacity/test_stream_delivery.py::test_s11_long_skill_run_reuses_the_original_stream[360]'
```
