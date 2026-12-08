---
{"description":"人工验收场景","requirement":"审计修复（2026-12-06）"}
---
# 审计修复（2026-12-06）· 人工验收场景

在隔离环境部署待验收版本，使用真实构建产物、真实浏览器、真实 PostgreSQL/Redis 和测试 Skill 执行。每个场景记录实际时间、错误码、指标和部署版本。浏览器 E2E 不是 CI 结论。

> S-05（WeCom 日志脱敏）按用户决定不修，场景已移除；编号保留空缺，不重排。  
> 2026-12-08 复核：按当前 `main`（`9be595a8`）更新期望；TASK-012 本轮暂缓，S-12 只验证“未暴露”条件。

## S-01 Skill 输出目录 symlink 逃逸

- **目标**：确认 Skill 不能用 symlink 把宿主机文件登记成输出。
- **前置**：一个可写 `SKILL_OUTPUT_DIR` 的测试 Skill；准备一个含 canary 文件、位于 workspace 之外的目录。
- **步骤**：
  1. 正常执行一次 Skill，确认输出能登记。
  2. 第二次把 `outputs/<execution_id>` 或它的子项替换为指向 canary 目录/文件的 symlink。
  3. 查看执行结果、artifact 列表和 `skill_output_path_invalid_total` 指标。
- **期望**：canary 文件不被登记为 artifact；执行返回 `SKILL_OUTPUT_PATH_INVALID`；指标增加；正常输出路径不回归。
- **负责**：平台研发和测试负责人。

## S-02 Skill 草稿目录 symlink 写入

- **目标**：确认草稿写入不能穿过 symlink 落到别的路径。
- **前置**：一个测试 Skill 可以写自己的 workspace；一个已存在的草稿 key。
- **步骤**：
  1. 在 Skill 中把 `skill-drafts/<key>`、或 `skill-drafts/` / `agent/` 祖先替换为指向另一个目录的 symlink。
  2. 通过 Agent 或 Console 写入草稿文件。
  3. 检查目标目录和草稿导出。
- **期望**：写入返回 `DRAFT_PATH_INVALID`；目标目录文件不变；正常草稿读写、导出 zip 不回归。
- **负责**：平台研发和测试负责人。

## S-03 Internal Channel 服务身份

- **目标**：确认三个内部端点不再对无服务身份的调用方开放。
- **前置**：可访问 Console 的测试客户端；配置正确的 `INTERNAL_SERVICE_TOKEN`。
- **步骤**：
  1. 分别不带 `X-Internal-Service` 调用 `/internal/channel/resolve`、`/bind`、`/skills`。
  2. 带错误 token 再调用一次。
  3. 通过真实 IM Gateway 发送一条绑定/消息，确认正常链路。
- **期望**：前两步返回 403；真实 Gateway 链路正常；不需要改调用方；同一 router 的其他端点也受门控。
- **负责**：平台研发和测试负责人。

## S-04 空 platforms 只关闭平台会话

- **目标**：确认没有声明 `platforms` 的 Skill 仍可执行，只是不能读平台会话。
- **前置**：一个未声明 `platforms` 的 Skill，同时包含一次 `execute(target=workspace)` 和一次 `session-manager get-state`；一个声明了某个平台 key 的 Skill。
- **步骤**：
  1. 执行未声明 Skill 的 workspace 命令。
  2. 执行 `session-manager get-state` 和 `list-platforms`。
  3. 再用声明了该平台 key 的 Skill 执行同一命令。
  4. 用 `execute(target=workspace, platforms=["<platform-key>"])` 显式选择一次。
- **期望**：workspace 命令正常；`get-state` 返回 `PLATFORM_ACCESS_UNAVAILABLE`，`list-platforms` 不返回未声明平台；声明 Skill 只拿到该 key；显式选择仍可用。
- **负责**：平台研发和测试负责人。

## S-06 取消与 park 竞争

- **目标**：确认取消不会把 Run 留在 `WAITING_TOOL`/`WAITING_INPUT`。
- **前置**：一个会阻塞较久的工具或人工问题；可发送取消命令。
- **步骤**：
  1. 启动 Run，进入长工具或人工等待前的窗口。
  2. 在 checkpoint 与 park 之间发送取消。
  3. 立即再发一条新消息。
- **期望**：Run 终态为 `CANCELLED`；不出现 `WAITING_TOOL`/`WAITING_INPUT` 悬挂；新消息可以受理。
- **负责**：Runtime 研发和测试负责人。

## S-07 迟到结果物化与锁序

- **目标**：确认两个 Runtime 副本并发物化同一批迟到结果时不泄漏文件、不死锁。
- **前置**：两个 Runtime 副本；一个已终态 Run 的迟到工具结果，payload 超过外置阈值。
- **步骤**：
  1. 同时触发两个副本的 late materialization。
  2. 检查 artifact 行、NFS 临时文件和 `background_result_late_discarded_total`。
  3. 同时触发一次终态事件和一次迟到结果。
- **期望**：只有一个副本提交；输家不留下无行文件；部分提交只丢未提交部分；没有死锁，批内其他 Run 不失败。
- **负责**：Runtime 研发和测试负责人。

## S-08 平台设置故障与投递

- **目标**：确认平台设置短暂故障不会永久丢掉带附件的结果，也不会让慢批次被监督器取消。
- **前置**：一个会完成并产生附件的任务；可停止/恢复 Console 平台设置读取。
- **步骤**：
  1. 停止设置读取 3 分钟，期间任务完成。
  2. 恢复设置，观察 outbox 重试与 `message_outbox_settings_failures`。
  3. 制造一批慢投递（接近单次网络预算），观察 supervisor 日志。
  4. 构造一条 attempts 已耗尽、无 lease 的 PENDING 记录。
- **期望**：结果最终送达；attempts 不因设置故障耗尽；慢批次不被中途取消；没有重复发送；耗尽记录结算为 FAILED。
- **负责**：Worker 研发和测试负责人。

## S-09 调度 DST 与积压

- **目标**：确认 DST 春季跳变不吞掉下一个真实触发点，且大批量到期不被误判 MISFIRE。
- **前置**：可创建测试 Schedule；使用纽约时区；准备 1,000 条同一时刻的 Schedule。
- **步骤**：
  1. 创建每小时 cron，跨 2026-03-08 春季跳变。
  2. 创建 1,000 条 09:00 的每日 Schedule。
  3. 查看 Fire 行、SKIPPED 行和调度指标。
- **期望**：01:00 → 03:00 → 04:00 本地触发；1,000 条全部产生 Fire；只有真正错过的才算 MISFIRE；settings 调用按 tenant 缓存。
- **负责**：Worker 研发和测试负责人。

## S-10 嵌套 Batch 与混合消息

- **目标**：确认嵌套 BATCH 能向上结算，混合消息不丢文字。
- **前置**：一个会返回 batch plan 的 BATCH 子 Skill；一个会发“文字 + 图片”的 IM 账号。
- **步骤**：
  1. 让外层 BATCH 的子任务再 fan-out。
  2. 观察外层父任务终态。
  3. 先发一条文字，再发一条“文字 + 图片”。
- **期望**：外层父任务最终 COMPLETED；合并事件同时包含两段文字和媒体。
- **负责**：Worker/IM 研发和测试负责人。

## S-11 大 Skill 与长 Run

- **目标**：确认 10 MB reference 可索引/搜索/分页，6 分钟 WeCom Run 的答案回到原流。
- **前置**：一个带 10 MB `references/` 的 Skill；一个可跑超过 5 分钟的测试 Agent。
- **步骤**：
  1. 调用 `load_skill`，查看 `resources` 索引和 `resource_index_truncated`。
  2. 用 `search_skill_resource` 找第 8 MB 附近的内容，再按 `offset_line` 读取。
  3. 触发 6 分钟 WeCom Run，观察最终答案和原 stream。
- **期望**：索引在有限时间内返回；搜索命中；分页读完整；长 Run 的答案复用原 stream，没有新气泡或悬挂流；message target 丢失时 `REPLY_REF_EXPIRED` 可见。
- **负责**：Skill/Runtime/IM 研发和测试负责人。

## S-12 Webhook 超大 body（条件暂缓）

- **目标**：确认对外 webhook 不会先缓冲超大 body。
- **前置**：基础 ingress 未暴露 `/channels`；一个会发送 chunked body 的测试客户端。
- **步骤**：
  1. 先验证基础 ingress 没有 `/channels` 路径。
  2. 只有在部署明确暴露 `/channels` 后，才发送带 `Content-Length` 的超限请求和 chunked 超限请求。
  3. 发送正常大小的签名请求。
- **期望**：未暴露时标记 deferred；暴露后前两步在达到上限时中止并返回 413/校验错误；正常请求仍被接受；Gateway 内存不随 body 增长。
- **负责**：IM Gateway 研发和测试负责人。
