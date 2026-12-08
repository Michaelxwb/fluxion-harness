# 聊天导出与 Skill 文件分离 · 验收场景

2026-12-08 · v0.3

> 人工验收按本文件在真实构建产物、真实企微机器人和真实 Console 上执行；自动化测试在任务文档声明。场景只记录步骤与可观察结果，不替代单元/集成测试。

## S-01 导出最近一次失败 Run（企微）

- **前置**：admin 已导入 `execution-export`，`user_scope=SELECTED`，绑定到测试 Agent，并 grant 测试 platform-user；该用户已通过企微绑定该 Agent。
- **步骤**：
  1. 在企微触发一次会失败的 Run，等它进入终态。
  2. 再发一条新消息：“把这之前那次失败的运行记录导给我”；Agent 应使用 `outcome=failed`（或显式 Run ID）。
  3. 等 Agent 回复并检查企微文件消息。
- **预期**：
  - 只收到一个 zip 文件，文件名形如 `run-<id>-failed.zip`。
  - 解压后包含 `report.json`、`report.md`、`events.csv`、`failures.csv` 等现有导出结构。
  - Agent 的正文说明导出的是哪次 Run，并说明是否截断/完整。
  - 没有 Console 链接，没有多个 zip。
- **边界/owner**：产品 + 研发；企微真实客户端。

## S-02 按 task execution ID 导出后台任务

- **前置**：同 S-01；准备一个已完成的 Task execution ID。
- **步骤**：
  1. 在企微发送：“导出 task execution `<id>` 的执行记录”。
  2. 检查文件。
- **预期**：
  - 收到一个任务记录 zip，文件名形如 `task-<id>-succeeded.zip`（或失败结论）。
  - 报告里的 `execution.kind=TASK`，任务时间线、attempt、子任务与来源 Run 上下文可见。
  - 不要求用户提供 Tenant/User/Agent。
- **边界/owner**：研发；真实 Console 数据。

## S-03 导出当前可用的 Skill 包

- **前置**：当前 Agent 已绑定一个含 `references/` 和二进制文件的测试 Skill。
- **步骤**：
  1. 在企微发送：“把这个 Skill 的包导给我：`<skill_key>`”。
  2. 下载 zip，解压。
- **预期**：
  - 收到一个 zip，文件名包含 skill key 和版本。
  - 解压后的目录与 Console 上该版本的包逐字节一致；二进制文件可正常打开。
  - Agent 没有使用 `read_skill_resource` 之类的文本读取；没有内容被替换成 `�`。
- **边界/owner**：研发；测试 Skill 需包含至少一个二进制文件。

## S-04 导出自己的 Skill 草稿

- **前置**：测试用户在 Console 有一个带 `SKILL.md`、`references/`、`scripts/` 和二进制附件的草稿。
- **步骤**：
  1. 在企微发送：“导出我的 `<draft_key>` 草稿”。
  2. 解压收到的 zip。
- **预期**：
  - 收到一个 zip，文件名包含 draft id 和 revision。
  - 草稿目录里的文件全部存在，二进制文件逐字节一致。
  - 草稿测试 data 不在包里（这是当前草稿 archive 的边界）。
- **边界/owner**：研发；草稿需属于当前用户 + 当前 Agent。

## S-05 Skill 过程文件不进入交付

- **前置**：更新后的 `self-skill-creator` 与 `business-skill-python` 模板；准备一个会写状态/缓存的测试 Skill。
- **步骤**：
  1. 用模板创建一个测试 Skill，让它写状态、缓存和一份最终报告。
  2. 执行该 Skill。
  3. 检查 Run 产物和聊天附件。
- **预期**：
  - `SKILL_DATA_DIR` 下出现状态/缓存文件。
  - `SKILL_OUTPUT_DIR` 下只有最终报告（例如 `result.json`），没有 `last_session.json`、原始响应、时间戳过程 JSON、`*.tmp`、`__pycache__`。
  - 聊天里只收到最终交付物，不收到过程文件。
- **边界/owner**：Skill 作者 + 研发；草稿和正式 Skill 各验一次。

## S-06 基于已生效 Skill 建草稿

- **前置**：当前 Run 生效一个带 `scripts/`、`references/` 和至少一个二进制成员的 Skill；用户可以使用 `self-skill-creator`，不需要 `execution-export` grant。
- **步骤**：
  1. 用户发：“基于 `<原 Skill key>` 建一个草稿，加一个 `<功能>`。”
  2. 观察工具调用和草稿文件。
- **预期**：
  - Agent 调用 `skill_draft action=import, key="<新 skill 名>", skill_key="<原 Skill key>"`。
  - 不调用 `export_skill_package`，也不靠 `read_skill_resource` 逐文件重建。
  - 草稿包含原包全部成员，脚本/二进制 SHA256 与原包一致。
  - 不发送 Console 链接，不需要额外执行导出授权。
- **边界/owner**：研发；二进制用真实 PNG/zip 或脚本文件对比。

## E-01 未授权用户看不到执行导出工具

- **前置**：一个没有 `execution-export` grant 的平台用户，绑定到同一 Agent。
- **步骤**：
  1. 该用户发：“导出最近的运行记录”。
  2. 观察 Agent 是否提及/调用 `export_execution_record`。
- **预期**：
  - 工具不在该用户 Run 的快照/工具列表中。
  - Agent 不能导出，最多说明没有该能力；不能返回其他用户的执行记录。
  - 直接构造工具调用也不会成功。
- **边界/owner**：研发；用两个不同平台用户验证。

## E-02 没有终态 Run 时要求提供 Run ID

- **前置**：新会话里还没有任何终态 Run。
- **步骤**：
  1. 被授权用户发：“导出刚才那次运行记录”。
- **预期**：
  - 工具返回 `EXPORT_TARGET_REQUIRED`。
  - Agent 请用户提供 Run ID，不猜测、不导出当前导出 Run。
- **边界/owner**：研发。

## E-03 只有成功 Run 时要求失败导出

- **前置**：当前会话最近一次终态 Run 是成功，没有失败 Run。
- **步骤**：
  1. 被授权用户发：“把最近一次失败的运行导给我”。
- **预期**：
  - 工具用 `outcome=failed` 找不到目标，返回 `EXPORT_TARGET_REQUIRED`。
  - Agent 说明最近一次是成功，请用户给失败 Run ID 或确认导出成功那次；不能把成功 Run 当成失败导出。
- **边界/owner**：研发。

## E-04 跨租户目标按不存在处理

- **前置**：准备另一个 tenant 的 Run/Task ID。
- **步骤**：
  1. 被授权用户显式提供该 ID 让 Agent 导出。
- **预期**：
  - 返回 not found，不暴露该 ID 是否存在。
  - 不生成文件，不发送任何跨租户内容。
- **边界/owner**：研发；需要两个租户的测试数据。

## E-05 交付未确认不自动重发

- **前置**：模拟 Gateway/Connector 超时或返回 `UNCONFIRMED`。
- **步骤**：
  1. 触发一次执行导出。
  2. 观察 Agent 回复和企微消息。
- **预期**：
  - 工具结果 `delivery=UNCONFIRMED`，带 artifact_id。
  - Agent 说明“暂无法确认是否送达，请先确认，不要重复发送”。
  - 系统没有自动再发一个文件。
- **边界/owner**：研发；故障注入或单元测试覆盖，人工确认文案。

## E-06 get_task 预检失败不阻断导出

- **前置**：一个属于其他平台用户的 Task execution ID；当前用户有 `execution-export` grant。
- **步骤**：
  1. 用户发：“导出后台任务 `<task execution id>` 执行记录。”
  2. 如果模型先调用 `get_task`，观察后续是否仍执行导出。
- **预期**：
  - `get_task` 的 `COMMON_NOT_FOUND` 只作为普通工具失败，不单独硬停止 Run。
  - 同轮 `export_execution_record` 仍执行并交付文件。
  - 若展示原因，文案说明“当前用户的任务列表中没有这个任务”，并说明其他用户的执行记录可按 ID 直接导出；不把“目标不存在或当前不可见”当成唯一解释。
- **边界/owner**：研发。

## E-07 导出最终包超字节上限

- **前置**：把导出字节上限设为极小值（测试配置），构造多事件 Run。
- **步骤**：导出该 Run。
- **预期**：
  - 返回明确的 `ATTACHMENT_TOO_LARGE`，不返回超限文件。
  - 不出现 summary/CSV/响应头计数互相矛盾。
- **边界/owner**：研发；单元/集成测试覆盖。

## E-08 企微仅文件交付不降级

- **前置**：构造超过企微直传上限的导出包。
- **步骤**：在企业微信导出该 Run/Task。
- **预期**：
  - 渠道不签发、不发送取件链接。
  - 工具返回类型化 `DELIVERY_FAILED`，artifact 保留；正文不得声称已送达。
- **边界/owner**：研发；企微真机或渠道替身。

## E-09 未知写只阻断重叠目标

- **前置**：工具第一次写目标 `a` 结果为未知。
- **步骤**：模型接着调用同目标 `a` 写、再调用独立目标 `b` 写。
- **预期**：
  - 同目标 `a` 在 handler 前被 `TOOL_RETRY_UNSAFE` 拦住。
  - 独立目标 `b` 正常执行；Run 按未解决失败收尾，不伪造成功。
- **边界/owner**：研发。

## E-10 argv 数值边界

- **前置**：Skill 契约声明 integer/number。
- **步骤**：传入超长十进制整数、`1e999`。
- **预期**：
  - 均返回 `SKILL_INVOCATION_INVALID`。
  - 不抛裸 `ValueError`，不接受 `inf`。
- **边界/owner**：研发。

## B-01 截断的导出包

- **前置**：构造一个事件数超过导出上限的 Run。
- **步骤**：
  1. 导出该 Run。
  2. 检查响应头/工具结果和报告。
- **预期**：
  - `truncated=true`，`complete=false`（或按实际分段的完整度）。
  - 报告里有 `truncation` 事实和省略数量。
  - Agent 正文明确告知用户“导出被截断”，不声称完整。
- **边界/owner**：研发。

## B-02 同一 Run 内重复导出不重复发文件

- **前置**：同 S-01。
- **步骤**：
  1. 让 Agent 连续两次执行同一 Run 的导出（例如用户说“再发一次”）。
- **预期**：
  - 第二次返回同一 artifact_id，`deduplicated=true`。
  - 企微只收到一个文件，或第二次明确提示“已发送，不重复发送”。
- **边界/owner**：研发。

## B-03 草稿里的二进制文件不丢失

- **前置**：草稿包含一张 PNG、一个 zip 或一个二进制脚本。
- **步骤**：
  1. 导出草稿。
  2. 比较导出 zip 中二进制文件的 SHA256 与草稿原文件。
- **预期**：
  - checksum 一致，文件可打开。
  - 不出现 UTF-8 替换字符或截断。
- **边界/owner**：研发。

## B-04 `self-skill-review` 接受 DATA 写入

- **前置**：一个同时写 `SKILL_DATA_DIR/state.json` 和 `SKILL_OUTPUT_DIR/result.json` 的测试 Skill。
- **步骤**：
  1. 运行 `self-skill-review`。
  2. 检查 SS-R010 结果。
- **预期**：
  - DATA 写入不再报错。
  - 只写 DATA 不写 OUTPUT 的 Skill 不被误判为“文件写入位置不安全”。
  - 写任意绝对路径（`/etc/...` 等）仍然报错；`/tmp` 只提示临时文件，不作为持久状态。
- **边界/owner**：研发。

## B-05 输出目录出现过程文件时自检失败

- **前置**：故意在一个测试 Skill 里把 `last_session.json` 写到 `SKILL_OUTPUT_DIR`。
- **步骤**：
  1. 按 `self-skill-creator` 的 Step 6 自检执行。
  2. 观察自检结论。
- **预期**：
  - 自检明确判失败，指出 `last_session.json` 应写 `SKILL_DATA_DIR`。
  - 修正后重新执行，OUTPUT 只剩最终交付物。
- **边界/owner**：Skill 作者。

## B-06 Task 导出不重复根事件

- **前置**：一个无子任务、恰好 3 条 task_event 的 Task（如 QUEUED/CLAIMED/COMPLETED）。
- **步骤**：
  1. 导出该 Task。
  2. 检查 `tasks.csv`、`report.json` 的 `tasks[0].events`、`events.csv` 和 artifact metadata。
- **预期**：
  - `tasks[].events` 恰好 3 条，seq 1/2/3 不重复。
  - `summary.event_count=3`，与 `timeline`、`events.csv`、artifact `event_count/total_events` 一致。
  - 无截断时 `omitted=0`。
- **边界/owner**：研发。

## B-07 导出报告可读性与事件口径

- **前置**：一个包含 Agent/用户名称、且带 `ASSISTANT_DELTA` 的 Run。
- **步骤**：
  1. 导出该 Run 的 zip。
  2. 检查 `report.md`、`report.json` 和 `README.md`。
- **预期**：
  - `report.md` 的耗时行是“总耗时/排队等待/距绝对截止/截止前结束”等可读字段，不出现 `{'elapsed_seconds'` 之类的 Python 字面量。
  - `execution.agent.name` / `execution.actor.name` 显示对应名称，不再只有 UUID。
  - `README.md` 和 `report.md` 说明 `ASSISTANT_DELTA` 流式增量已排除、不计入 `event_count`。
- **边界/owner**：研发；用真实导出包检查。

## B-08 Skill 包按冻结身份去重

- **前置**：同一 Skill key 从版本 A 升级到版本 B；另一个 Skill key 与 A 清洗后文件名相同。
- **步骤**：分别导出 A、B 和另一个 Skill。
- **预期**：
  - 三个包按冻结 artifact_id 生成不同路径，不返回旧包。
  - 草稿同一 revision 通过 key 与 draft_id 导出时只产生一个 artifact，重复取包返回已登记版本的条件响应。编辑后再次导出得到新 revision 和对应字节。
- **边界/owner**：研发。

## B-09 单层包装 Skill 包导入

- **前置**：zip 包含根目录 `README.md`，Skill 内容位于 `sample/SKILL.md`、`sample/scripts/run.py`。
- **步骤**：基于该包导入草稿。
- **预期**：
  - 草稿根是 `SKILL.md` 和 `scripts/run.py`，不保留 `sample/` 前缀。
  - 二进制成员逐字节一致，提交/审查继续认新文件。
- **边界/owner**：研发。

## B-10 非终态 Run 不标完整

- **前置**：一个仍在 RUNNING/WAITING 的 Run。
- **步骤**：导出该 Run。
- **预期**：
  - 包内容可读，但 `data_quality.complete=false`、`execution_terminal=false`。
  - 不把执行未终结误报成完整成功。
- **边界/owner**：研发。
