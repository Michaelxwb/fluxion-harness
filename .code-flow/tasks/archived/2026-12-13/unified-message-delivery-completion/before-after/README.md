# 改前/改后验证

## 功能等价

| 场景 | 改前（HEAD 7db95b2b） | 改后（当前构建） | 结论 |
|---|---|---|---|
| S-06 后台任务结果单次送达 | `test_s06_async_skill_completes_run_and_delivers_result_in_background` 通过 | 同用例通过 | 用户仍只收到 1 条结果帧 |
| S-06 会话内产物交付 | `test_s06_agent_writes_an_artifact_and_delivers_it_in_session` 通过 | 同用例通过 | 文件、媒体帧、审计行为一致 |
| S-10 同产物重放 | `test_s10_delivering_the_same_artifact_twice_lands_one_frame_and_one_audit_row` 通过 | 同用例通过 | 仍只 1 帧、1 条审计 |
| E-05 超时任务失败通知 | 旧用例真实送达通过 | 改写为 outbox `FINAL_ONLY` 单目标登记、`NONE` 零登记，通过 | 失败仍会通知；外部发送由 Runtime 泵接管 |

已删除的旧 e2e（行为已从规格移除）：

- `tests/acceptance/dfx/test_dfx_delivery.py`（4 条 Worker 直发）
- `tests/acceptance/im_gateway/test_worker_delivery.py`（断言旧 `task.task_delivery` + Worker 直发；新链路已由 `task_schedule/test_delivery.py` 与 Gateway 去重契约覆盖）
- S-07 `background_task_delivers_its_artifact_through_the_worker`
- B-130 `worker_process_consumes_and_persists_delivery_fact`
- E-19 旧 `channel_notification` 主动投递

保留并改写：

- E-05：断言 outbox 按 mode 登记，不再要求 Worker 直发。
- Redis 故障：断言 `200 + NOT_SENT + DELIVERY_STREAM_UNAVAILABLE`，不再断言 500。
- `waiting_resume`：修复纯文本成功多绑定扇出导致重复发送；现在只回原目标。

## 性能对照

- 同租户、同 3 场景（`outbox_success` / `outbox_retry` / `runtime_pump`）、同阈值、9 样本。
- 改前：HEAD 7db95b2b + 0068 库；改后：当前构建 + head 库。
- 脚本先做一次不计样预热，再采样；避免首样本冷启动污染 p95。
- `compare: ok`。

| 场景 | p50 改前→改后 | p95 改前→改后 | SQL/HTTP |
|---|---|---|---|
| outbox_success | 9.0 → 9.0ms | 30.2 → 10.7ms | 4/1 → 4/1 |
| outbox_retry | 17.3 → 17.4ms | 23.9 → 22.4ms | 8/2 → 8/2 |
| runtime_pump | 12.8 → 12.7ms | 17.2 → 13.2ms | 12/1 → 13/1 |

三场景均 planned=received、duplicates=0、missing=0。

`webchat_inbox` 未纳入对比：改前该场景 0 HTTP/0 SQL（未实际入箱），改后真实入箱；这是功能修复，不是同口径性能回归。

## 修复后复测

后续修复没有改投递热路径的 SQL/HTTP 次数：

- 草稿确认：少一个 `result_json->>'delivered'` 谓词，只可能更快。
- 任务类型文案：`get_task`/`list_tasks` 返回前做一次本地词条映射，不增加 SQL/HTTP。
- 部分失败汇总：只在批量终态首次准备时多查一次直接子任务 `item_key`，不在逐条发送循环内。
- 结构化结果无摘要：终态准备阶段统一生成本地化完成文案，避免空 outbox；不在发送循环内。
- 附件名：只改测试 Skill 的 `_safe_name`，不进入产品投递代码。

复跑 TASK-001/008/015 declared tests 分别 57/99/63 passed；`tests/acceptance/task_schedule` 24 passed、`test_dfx_recovery.py` 3 passed、`attachment_round_trip` 4 passed，`im_gateway` 相关文件逐个独立进程通过；`make lint`、`make typecheck`、i18n/error/agent-message 检查通过。
