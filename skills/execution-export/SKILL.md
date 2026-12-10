---
name: execution-export
description: "导出当前会话的 Run/Task 执行记录，或把平台 Skill 包/个人草稿作为文件发回聊天。Trigger on: 导出运行记录/Run 记录/任务执行记录/失败运行分析包/export run/task execution record；导出 Skill 包/草稿/skill package/draft zip。只用于导出，不执行 Skill，也不返回 Console 下载链接。"
---

# execution-export

这个 Skill 本身没有脚本，只负责告诉模型何时调用内置导出工具。

## 执行记录导出

用户说“导出刚才那次失败的运行”“把这次运行记录导给我”“导出 task execution `<id>`”时：

1. 调用 `export_execution_record`。
2. Run 可省略 `execution_id`；用户说“失败的那次”时传 `outcome=failed`，说“刚才那次运行”时用默认 `any`。
3. Task 必须让用户提供 task execution ID；用户不知道时先用 `list_tasks`/`get_task` 找到，不按 schedule 猜。用户已经给出 ID 时直接调用 `export_execution_record`，不要用 `get_task` 预检——任务中心只显示当前用户的任务，导出按 tenant 解析。
4. 不要发送 Console 链接；工具会把 zip/json 直接发到当前会话。
5. 工具返回 `truncated=true` 或 `complete=false` 时如实说明不完整；返回 `delivery=UNCONFIRMED` 时提示用户先确认，不自动重试。

## Skill 包导出

用户说“把某个 Skill 的包导给我”“导出我的草稿”时：

1. 调用 `export_skill_package`。
2. 当前 Run 生效的 Skill 用 `source=skill` + `skill_key`；自己的草稿用 `source=draft` + `draft_id` 或 `key`。
3. 不要用 `read_skill_resource` 读 zip；它只读文本，二进制会损坏。
4. 不要发送 Console 链接；工具会直接发文件。

## 边界

- 只导出当前 tenant 内的数据；Run 默认只取当前会话的最近终态，只有用户明确给出 ID 时才按 ID 导出，不要主动跨会话查找或猜测。
- 不把导出内容打印到正文；工具负责交付。
- 结果被截断、`complete=false`、`delivery=FAILED` 或 `delivery=UNCONFIRMED` 时，必须告诉用户真实状态；`FAILED` 就是未送达。
