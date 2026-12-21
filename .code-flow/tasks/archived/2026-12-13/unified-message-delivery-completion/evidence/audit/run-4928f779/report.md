# 执行链路分析包

- 类型: RUN
- ID: `4928f779-7c98-438a-ae6a-d1f121fbb065`
- 状态: FAILED / FAILED
- 错误码: RUN_DEADLINE_EXCEEDED
- 错误信息: RUN_DEADLINE_EXCEEDED
- Trace: bb7af3e9-8ad0-40dc-909d-f6123095902b
- 开始: 2026-12-14 02:40:49+00:00
- 结束: 2026-12-14 03:40:53+00:00

## 失败定位

- 首个失败节点: RUN / seq=-
- 服务: muad-agent-runtime
- 错误码: RUN_DEADLINE_EXCEEDED
- 依据: RUN_ERROR_CODE

## 失败候选

| 节点 | seq | 状态 | 错误码 | 服务 |
|---|---|---|---|---|
| RUN | - | FAILED | RUN_DEADLINE_EXCEEDED | muad-agent-runtime |
| EVENT | 56 | FAILED | RUN_DEADLINE_EXCEEDED | muad-agent-runtime |

## 耗时

- 总耗时: 3604.789s
- 排队等待: 0ms
- 距绝对截止: -4.789s
- 截止前结束: 否
- 慢步骤 MODEL_CALL: openai-compatible/deepseek-flash / 4312ms
- 慢步骤 MODEL_CALL: openai-compatible/deepseek-flash / 1520ms
- 慢步骤 MODEL_CALL: openai-compatible/deepseek-flash / 1517ms
- 慢步骤 MODEL_CALL: openai-compatible/deepseek-flash / 1008ms
- 慢步骤 TOOL_CALL: load_skill / 3ms

## 日志定位

- run_id: `4928f779-7c98-438a-ae6a-d1f121fbb065`
- trace_id: `bb7af3e9-8ad0-40dc-909d-f6123095902b`
```bash
grep -R -F "4928f779-7c98-438a-ae6a-d1f121fbb065" "$LOG_DIR/muad-agent-runtime"
```
```bash
kubectl -n muad logs deploy/muad-agent-runtime --since=2h | grep -F "4928f779-7c98-438a-ae6a-d1f121fbb065"
```

## 数据范围

- 数据库完整: True
- 导出包截断: False
- 证据可能不完整: False
- 事件口径: ASSISTANT_DELTA 流式增量已排除，不计入 event_count
