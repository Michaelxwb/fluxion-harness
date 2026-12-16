# 执行链路分析包说明

本包由 Console 的“导出链路”生成，用于单次执行失败/成功复盘。

- 诊断字段: raw
- 凭据字段: masked
- 对话正文: included
- 仅管理员: True

report.json 是完整结构化数据；report.md 是人读摘要；events.csv/failures.csv/calls.csv/tasks.csv 供表格分析。

## 事件口径

- `ASSISTANT_DELTA` 是流式增量，最终正文已包含在 `ASSISTANT_MESSAGE` 中；导出时排除，不计入 `event_count`。
- 因此包内事件数可能小于数据库原始 `canonical_event` 行数。

Secret、Authorization、Cookie、api_key、access_token、password、私钥和 DSN 不会以原文出现。
