---
{"description":"人工验收场景","requirement":"settings-page-simplification"}
---
# 系统设置页精简验收

> v0.10 · 2026-12-03 · 待评审

**真实用户场景验收在内网/UAT 执行**：接真实 MSSP/MSSW、真实模型、真实企微和真实用户数据。dev/local 只用 `tools/fake-business-platform` 做契约、初始化和 UI 回归，**不作为“真实感受”验收依据**。

每个场景使用独立测试租户；涉及初始化的场景在全新数据库执行。执行后记录租户、设置 revision、字段数、页面截图/字段清单、配置渲染结果、run id、平台请求 id 与关键日志；不得记录 Secret 明文。

口径：

- catalog：**14 个分组 / 59 个叶子**。
- 设置页实际渲染：**13 个分组 / 57 个叶子**；`egress` 2 项在独立 `/egress` 页面。
- 新增环境键：**35 个**；`SharedSettings` **181**（5 Secret / 176 非敏感）；base ConfigMap **176**。
- `learning`：删除 7 个无 consumer 字段，下沉 6 个。

## S-01 设置页只剩租户策略字段

- **负责**：管理员 + 功能验收人。
- **前置**：已完成本需求与 `conversation-context-retention` 的构建，使用全新数据库。
- **步骤**
  1. 以管理员登录 Console，打开「系统设置」。
  2. 逐个分组核对字段：上下文压缩 4、agent 5、task 4、memory 12、learning 1、artifact 1、auth 4、locale 2、im 2、capacity 3、model_pool 5、webchat 8、schedule 6。
  3. 确认不存在 `mcp` 分组。
  4. 确认 `egress` 不在设置页导航；打开 `/egress` 页面，确认 egress 规则编辑器仍有 2 个字段（enabled / rules_json）。
  5. 搜索页面中是否出现 `consolidation_*`、`retrieval_*`、`eval_*`、`reconnect_*`、`inbound_batch_quiet_ms`、`inbound_batch_max_wait_ms`、`max_snapshot_bytes`、`confirmation_ttl_sec`、`max_archive_files`、`cleanup_batch_size`、`max_tools_per_server`、`model_wait_timeout_sec`，以及被删除的 `experience_*`、`verification_max_attempts`、`signal_detection_enabled`。
- **期望**：设置页总字段数为 **57**；**13 个分组**；catalog（API 返回）为 **59** 叶 / 14 组；每个分组字段集与设计完全一致；上述内部调参字段均不出现；没有“高级设置”里藏着这些字段；`egress` 仅在 `/egress` 页面。
- **实际结果**：待执行。

## S-02 Agent 执行 5 项全部保留并可调

- **负责**：管理员 + 功能验收人。
- **步骤**
  1. 打开 `agent` 分组，确认 `max_turns`、`max_tool_calls`、`deadline_ms`、`max_model_retries`、`max_identical_failures` 5 项都在。
  2. 把 `max_turns` 与 `max_tool_calls` 调高到内网真实任务需要的值，并把 `task.execution_timeout_sec` 设为非默认值，保存。
  3. 新建一个交互式 Run，回读 `policy_json`。
  4. 再新建一个后台 Agentic 任务，回读任务 `execution_snapshot.budget`，确认包含 `execution_timeout_sec`。
  5. 修改租户 `task.execution_timeout_sec`，随后在该 Agentic 任务里触发一个 ASYNC Skill 子 Task，回读子 Task 的 `execution_snapshot.budget`。
  6. 把 `max_tool_calls` / `max_model_retries` 设为 0，保存后新建 Run 与后台 Agentic 任务。
- **期望**：5 项都可保存；新 Run 的 `policy_json` 冻结全部 5 项；新后台 Agentic 的 `budget` 与 Run 使用同一组值，并冻结 `execution_timeout_sec`；ASYNC 子 Task 只冻结 `execution_timeout_sec` / `deadline_at` / `retry_safety` / `egress_budget`，其中超时取父任务冻结值而不是修改后的租户值，且不新增 Console 请求；0 值被保留而不是回落到默认；同一快照版本内修改设置只影响新 Run/新任务；非目标版本的旧对象在版本校验处显式拒绝，不靠补默认继续。
- **实际结果**：待执行。

## S-03 后台任务与 Agent 执行共用预算

- **负责**：开发/运维 + 功能验收人。
- **前置**：同一租户下 Agent `runtime_config` 可在顶层覆盖部分 Agent 叶子。
- **步骤**
  1. 设置租户级 Agent 5 项，并在 Agent 配置顶层覆盖其中一项（如 `max_turns`）。
  2. 触发一个后台 Agentic 任务。
  3. 对比交互式 Run 的 `policy_json` 与后台任务 `execution_snapshot.budget`。
  4. 在后台 Agentic 任务中执行一个 Skill 工具，观察超时；把 Agent `deadline_ms` 设小，确认工具不会超过有效绝对期限。
  5. 触发一个直接 Skill 任务，确认仍按 `task.execution_timeout_sec`。
  6. 设置父任务可重试、所选 Skill 工具不可重试，触发 ASYNC 子 Task，回读子 Task `budget.retry_safety`。
  7. 分别以 JOIN / DETACH 提交任务，核对 JOIN 受父 Run 截止约束、DETACH 使用独立 Task 期限。
  8. 构造一条 `budget.deadline_ms` 损坏的 Agentic Task，排在一条合法任务前；观察 claim 与后续领取。
  9. 用同一租户的 `deadline_ms=10**18` 分别创建交互式 Run 和定时 AGENTIC 任务；确认两条准入路径都不溢出、不回滚，交互式 Run 的截止不超过 contracts 可表示上界，定时 claim 保留原 `TaskExecution.deadline_at`。
- **期望**：两边 5 项完全一致，Agent 顶层覆盖优先于平台设置；后台任务没有第二套默认；首次 claim 在同一事务收紧 `TaskExecution.deadline_at`，第二次 claim/续接/租约回收不放宽；Agentic Skill 工具超时不超过该列；剩余时间 ≤0 时显式失败，不授予最小超时；`max_tool_calls=0` / `max_model_retries=0` 保持 0；ASYNC 子 Task 的 `retry_safety` 取所选工具声明而不是父任务；JOIN / DETACH 期限语义正确；直接 Skill 任务仍按 `task.execution_timeout_sec`；坏快照被 claim 后走确定性失败，不卡队头，后一条合法任务继续领取；同一合法超大 `deadline_ms` 在交互式 Run 与定时任务上都不触发溢出或事务回滚；claim SQL 次数/p95 不新增。
- **实际结果**：待执行。

## S-04 完整部署配置与内网/生产取值

- **负责**：运维 + 功能验收人。
- **步骤**
  1. 运行生成脚本 `--check`，确认 `.env.example`、`configmap.overrides.yaml`、base ConfigMap、`docs/configuration-profiles.md` 与 `SharedSettings` 一致。
  2. 检查当前 base 的 `configmap.overrides.yaml` 只包含 10 个有意偏离代码默认的语义键（10 是当前 base 的核对结果，不是各环境固定要求）：`LOG_DIR`、`ARTIFACT_ROOT`、`WORKSPACE_ROOT`、`SKILL_CACHE_ROOT`、`API_MESSAGES_FILE`、4 个服务地址、`GATEWAY_ROUTED_CHANNELS`；`15.0`/`15` 这类 typed 等值不算偏离，不得复制未偏离默认值的键。
  3. 用现有 `build/helm-build` values 分别 `helm template` 内网与生产（按环境启用/关闭 `muad-im-connector` chart），不使用 Kustomize overlay；确认五个 Deployment 都 `envFrom` 引用 `muad-common`，且没有 chart 生成该 ConfigMap。
  4. 用生成的 ConfigMap 数据叠加各 Pod 的显式 env，得到每个 Pod 的最终环境；比对 176 个非敏感键、服务地址不是 `127.0.0.1`。
  5. 按服务核对挂载：Runtime/Worker 为 artifacts/workspaces/skill-cache，Console 为 artifacts/workspaces，Gateway/Connector 仅 artifacts；存储路径 env 与 `volumeMounts` 一致。启用 Connector 时确认 `GATEWAY_ROUTED_CHANNELS=WECOM`。
  6. 内网 Cluster 环境叠加现有 Helm values/部署 patch 的 Redis 配置，确认最终 `REDIS_MODE=cluster`、`REDIS_CLUSTER_SEEDS` 与环境一致、`REDIS_URL` 使用 db 0；运行 `probe_redis_cluster.py` 与 `probe_redis_cluster_commands.py`。
  7. 用两套最终值分别构造 `SharedSettings`，检查启动校验（含 memory lease/timeout、IM quiet<max wait、WebChat reconnect base≤cap）。
  8. 对照 `docs/configuration-profiles.md`，抽查 5 个新增键的默认/内网/生产值。
  9. 检查 5 个 Secret 键（`DATABASE_URL`、`REDIS_URL`、`INTERNAL_SERVICE_TOKEN`、`GATEWAY_WEBHOOK_CHANNELS`、`EXTERNAL_ASSERTION_PLATFORMS_JSON`）只出现在 Secret 模板与 `.env.example` 占位值；Gateway Deployment 必须以 `secretKeyRef` 注入可选 `GATEWAY_WEBHOOK_CHANNELS`，不能只验模板存在。
  10. 检查 Helm values 中副本/资源/HPA 是否与锁定 capacity profile 一致。
- **期望**：生成规则是“默认值补齐 + 精简 overrides”；ConfigMap 覆盖全部 **176** 个非敏感键且没有未知键；服务地址为集群 Service DNS，Pod 最终 env 无 `127.0.0.1`；按服务挂载正确；内网 Redis 为 cluster/seeds/DB 0 且探针通过；Gateway 能拿到可选 webhook Secret 键；5 个 Secret 键不在 ConfigMap 且都在 Secret 模板；两套值都通过跨字段校验；生产容量键与锁定 capacity profile 一致；配置档案与最终值一致；可选非敏感键以空串表示；不新增 raw Deployment/HPA overlay。
- **实际结果**：待执行。

## S-05 IM 进度只作用于 IM 渠道

- **负责**：功能验收人。
- **步骤**
  1. 打开 `im` 分组，确认只有「IM 回复进度节拍」与「单批附件上限」。
  2. 阅读进度节拍说明，确认写明“仅 IM 渠道；WebChat 不受影响”。
  3. 把进度节拍改为 1 秒，分别用企微和 WebChat 发起一次对话。
  4. 观察企微状态帧节拍与 WebChat SSE 流式输出。
- **期望**：企微状态帧按 1 秒节拍；WebChat 的流式输出/心跳不因该设置变化；设置页没有暗示 WebChat 受此字段控制。
- **实际结果**：待执行。

## S-06 压缩分组只剩 4 项

- **负责**：功能验收人。
- **前置**：`conversation-context-retention` 已落地。
- **步骤**
  1. 打开「上下文压缩」分组。
  2. 核对字段。
- **期望**：只有 `history_budget_tokens`、`summary.enabled`、`summary.model_ref`、`tool_result.persist_threshold_bytes`；不再出现 snip/micro/条数/回合数/摘要阈值/单轮预算/预览头尾。
- **实际结果**：待执行。

## E-01 全新数据库首轮读取与首次保存

- **负责**：开发/运维 + 管理员。
- **前置**：全新数据库，无 `control.platform_setting` 行；Alembic 已到目标 schema。
- **步骤**
  1. 调设置读取 API，记录 `revision` 与字段值。
  2. 直接查库，确认没有 `platform_setting` 行。
  3. 打开设置页，保存一个保留字段。
  4. 回读设置与版本历史，查 `config_audit_log`。
  5. 读取该 revision 并恢复一次。
- **期望**：首次读取 `revision=0` + schema 默认且不落库；首次保存 `revision=1`，`changed_keys` 只含目标字段并写审计；历史读取/恢复成功；设置页 13 组 / 57 叶；没有旧字段或旧 revision。
- **实际结果**：待执行。

## E-02 已删除字段与非目标版本显式拒绝

- **负责**：开发/运维。
- **前置**：本版本目标 schema。
- **步骤**
  1. 用 API 工具向设置保存接口提交一个已删除字段（如 `task.misfire_grace_sec` 或已删除的 `learning.experience_trial_runs`）。
  2. 用测试夹具构造一份含已废弃字段的历史 revision，尝试恢复。
  3. 提交版本列与 JSON `schema_version` 不一致的 v6 快照，以及非目标立即/定时快照；确认当前 v6 定时快照仍可加载。
- **期望**：已删除字段与非目标版本返回明确的校验/版本不支持错误（统一封套）；不会静默忽略，也不会部分保存；`TaskService` 拒绝非目标版本而不是重盖 `schema_version`；当前 v6 不被误拒；不出现“schema 过旧”专用分类器或 removed-key 清单；设置页仍正常。
- **实际结果**：待执行。

## E-03 记忆总开关与调度历史保留期按目标 schema 生效

- **负责**：管理员 + 功能验收人。
- **前置**：全新租户。
- **步骤**
  1. 打开 memory 分组，确认新增 `injection_enabled` 默认开启，`max_injected_memories` / `max_injected_bytes` 仍保留。
  2. 关闭 `injection_enabled` 保存，触发一次自动注入与一次显式召回。
  3. 打开 schedule 分组，确认只有 `history_retention_days`（默认 90）；保存后触发一次历史清理。
- **期望**：关闭后自动注入停止、显式召回仍可用；注入上限保留但暂不生效；`history_retention_days` 同时约束 Fire 与执行历史，清理不提前删除；设置页不再出现 10 个 memory 调参项与两个旧保留期字段。
- **实际结果**：待执行。

## E-04 首次保存事务与版本追加

- **负责**：开发/运维。
- **前置**：全新库无设置行。
- **步骤**
  1. 并发发起两次首次保存（都携带 `revision=0`）。
  2. 检查 revision、审计与数据库行。
  3. 再打开设置页并新建 Run/任务。
- **期望**：只有一次写入 `revision=1` 并写审计，另一次返回版本冲突；失败请求不留下半写文档或空 revision；设置页与新 Run/任务正常。
- **实际结果**：待执行。

## E-05 压缩分组在目标 schema 中保持 4 项

- **负责**：功能验收人。
- **前置**：`conversation-context-retention` 已落地；全新环境。
- **步骤**
  1. 打开压缩分组。
  2. 首次保存一个保留字段。
  3. 回读 `settings_json`，新建 Run 与后台任务。
- **期望**：`compaction` 4 字段与值保持不变；非压缩字段符合目标 schema；新 Run/任务正常准入；压缩预算语义仍由原需求测试覆盖。
- **实际结果**：待执行。

## E-06 全新环境发布与首轮读写

- **负责**：运维 + 开发。
- **前置**：全新 namespace/数据库；已生成带集群 overrides 的 ConfigMap；无旧业务数据。
- **步骤**
  1. 按 `deploy/k8s/README.md` 建 namespace、Secret 与 PVC。
  2. 生成并 apply `muad-common` 到目标 namespace；内网 Cluster 环境按现有步骤 patch `REDIS_MODE` / `REDIS_CLUSTER_SEEDS`；运行 `muad-migrate` Job 到目标 schema。
  3. 更新 Helm values 并发布五个 chart；确认 Deployment 都引用该 ConfigMap。
  4. 检查各 Pod 最终 env：服务地址为集群 DNS、无 `127.0.0.1`；按服务核对挂载（Runtime/Worker 三卷、Console 两卷、Gateway/Connector 仅 artifacts）；内网 Cluster 的 `REDIS_MODE`/seeds/DB 0 生效；启用 Connector 时 `GATEWAY_ROUTED_CHANNELS` 生效。
  5. 按 README 执行 `uv run muad-console-admin create-admin …` 建首个管理员并登录；打开设置页保存一个字段。
  6. 创建交互式 Run、REMINDER/SKILL/AGENTIC 定时任务与 Skill 子任务。
  7. 在同一 Gateway 进程内刷新 client-config（测试夹具更新 transport 参数，不重启承载流的 Pod），确认现有 SSE 继续、刷新后新建的流绑定新值；不为每次建连新增配置请求。
  8. 滚动重启 Gateway，确认断线后客户端按重连策略恢复。
  9. 打开 `/egress`。
- **期望**：空 namespace 能按“先 apply ConfigMap、再发布 chart”顺序启动，无缺失配置；设置 revision 0→1；三种定时模式均可准入；首次 claim 收紧期限且合法大值不溢出；ConfigMap 176 键、无 `127.0.0.1`、存储路径与挂载一致；配置刷新不强制活跃流重连，Pod 重启断线可恢复；egress 编辑器可用。
- **实际结果**：待执行。

## E-07 预检在草稿/恢复边界拒绝超限或坏结构

- **负责**：开发/运维。
- **前置**：将部署配置 `SCHEDULE_MAX_SNAPSHOT_BYTES` 调到较小值并重启；准备一个接近上限的合法 Draft 和一个会超限/结构不兼容的 Draft；另准备一条待恢复的定时任务。
- **步骤**
  1. 将 `SCHEDULE_MAX_SNAPSHOT_BYTES` 调到较小值并重启；对合法边界 Draft 运行 preflight，记录 `snapshot_bytes`/hash。
  2. 对超限 Draft 运行 preflight。
  3. 对结构不兼容的恢复调度运行 preflight。
  4. 确认两次失败都没有创建 Execution，也没有等到首次 Fire 才报错。
- **期望**：超限在 Draft/恢复边界返回 `SNAPSHOT_TOO_LARGE`，结构错误返回 `SCHEMA_INCOMPATIBLE`；合法边界仍通过；诊断包含 `snapshot_bytes`/hash；没有 Execution 落库。
- **实际结果**：待执行。

## E-08 定时 v6 三种执行模式版本校验

- **负责**：开发/运维。
- **前置**：准备 REMINDER、SKILL、AGENTIC 三种合法 v6 定时任务，以及对应的旧 v4 任务。
- **步骤**
  1. 分别触发三种合法 v6 任务，确认各自执行器正常执行。
  2. 分别触发三种旧 v4 任务，确认在分派前拒绝。
  3. 构造版本列为 v6 但 JSON `schema_version` 为 v4 的任务，确认在执行入口拒绝。
  4. 观察提醒执行器没有加载完整 Agentic 快照。
- **期望**：三种合法 v6 均执行；旧 v4 与列/JSON 版本不一致的任务都在产生副作用前失败；提醒执行器不承担 Agentic 快照解析/哈希成本；错误统一为版本不支持。
- **实际结果**：待执行。

## B-01 learning 关闭时只显示总开关

- **负责**：管理员 + 功能验收人。
- **步骤**
  1. 关闭 `learning_enabled` 并保存。
  2. 查看 learning 分组。
  3. 开启 `learning_enabled`，再查看。
- **期望**：无论开关状态，分组都只有 `learning_enabled`；不再出现检索/试验/评估/验证调参；关闭时后台仍按部署配置默认值安全工作；代码不变量（经验激活阈值、验证重试、评估单用例条目上限）继续按代码默认值生效。
- **实际结果**：待执行。

## B-02 WebChat 分页/轮询/重连仍正常

- **负责**：功能验收人。
- **前置**：设置页已不再显示 `history_page_size`、`notification_poll_sec`、`reconnect_*`。
- **步骤**
  1. 打开 WebChat，加载一个有 60 条以上消息的会话，确认历史分页正常。
  2. 在弱网/断网后恢复，确认自动重连按配置工作。
  3. 停留一段时间，确认通知轮询正常。
  4. 在单进程内刷新 client-config（测试夹具更新 transport 参数，不重启承载流的 Pod），确认现有 SSE 继续、刷新后新建的流绑定新值；不为每次建连新增配置请求。
  5. 滚动重启 Gateway，确认断线后客户端按重连策略恢复，恢复后的新流使用当前配置。
- **期望**：client-config 仍返回这些字段（分页/轮询来自部署配置，租户 TTL/大小仍来自平台设置）；前端历史分页、通知轮询、重连行为与精简前一致；设置页不显示它们；`transport_revision` 随 reconnect/SSE 值变化，但配置刷新不强制活跃流重连，新连接才使用新值；Pod 重启断线可恢复。
- **实际结果**：待执行。

## B-03A 超过部署上限的批次并发设置在保存时被拒

- **负责**：管理员 + 开发。
- **前置**：部署 `BATCH_PLATFORM_LIMIT` 设为 N。
- **步骤**
  1. 把租户 `task.batch_max_concurrency` 设为 N+1，保存。
  2. 再设为 N，保存。
- **期望**：N+1 保存返回字段级错误“不得超过 `batch_platform_limit`”，不落库、不产生 revision/审计；N 保存成功；设置页仍显示租户级批次并发。
- **实际结果**：待执行。

## B-03B 合法设置下实际并发受限且部署上限调整后生效

- **负责**：开发/运维。
- **前置**：租户 `task.batch_max_concurrency=2`，部署 `BATCH_PLATFORM_LIMIT=4`。
- **步骤**
  1. 触发一次包含 6 个子任务的批次（或 fan-out），观察实际并发。
  2. 把部署上限降到 1 并重启，不改租户设置；重新读取设置页，确认仍显示 2 且不返回 `COMMON_INTERNAL_ERROR`。
  3. 再触发一次批次，观察实际并发。
  4. 再次尝试保存 `batch_max_concurrency=2`，确认被当前部署上限拒绝。
- **期望**：首次实际并发为 2；部署上限降到 1 后实际并发为 1（取租户与部署上限的较小值）；读取已保存设置只校验结构/自身值域，不因新部署上限失败；保存/恢复仍严格拒绝超限值；既有执行不被改写；读取路径不新增查询。
- **实际结果**：待执行。

## B-04 新增环境键在启动期生效并可排障

- **负责**：运维 + 开发。
- **步骤**
  1. 在测试部署中把 `MEMORY_CONSOLIDATION_TIMEOUT_SEC`、`TASK_DELIVERY_MAX_ATTEMPTS`、`WEBCHAT_HISTORY_PAGE_SIZE` 改为非默认值，滚动重启。
  2. 分别触发记忆提炼、Task 投递、WebChat 历史分页。
  3. 查看启动日志与生效值。
  4. 删除一个非敏感键，重启，确认缺失键汇总 warning；再恢复。
  5. 临时停掉 Console 设置接口，触发一条任务结果消息；确认消息 outbox 仍能入队，且不调用 Console 设置接口。
- **期望**：新值在重启后生效；日志打印非敏感值/分组计数与缺失键汇总；未配置时使用 `SharedSettings` 默认并记录 warning；不读取平台设置旧字段；35 个新键中没有死键；outbox 不依赖 Console 设置接口，设置不可用时仍可入队。
- **实际结果**：待执行。

## B-05 learning 删除字段不再产生假配置

- **负责**：开发/运维。
- **步骤**
  1. 在 `.env.example`、base ConfigMap、`SharedSettings` 中搜索 `verification_max_attempts`、`experience_*`、`eval_max_items_per_case`、`signal_detection_enabled`。
  2. 在 Console catalog 和设置页搜索同样的字段。
  3. 触发一次带输出契约的 Agentic 任务，确认验证重试次数仍为 1；触发一次 golden set 提取，确认单用例条目上限仍为 10。
- **期望**：上述字段不在任何配置载体、catalog、页面或 i18n 中出现；代码默认值行为不变；配置清单/所有权矩阵将这些默认值标为 `code invariant`。
- **实际结果**：待执行。

## B-06 WebChat 下沉值变化不依赖设置 revision

- **负责**：开发/运维。
- **步骤**
  1. 记录当前 client-config 的 `settings_revision`、`transport_revision`、`history_page_size`、`notification_poll_sec`。
  2. 只修改 `WEBCHAT_RECONNECT_CAP_MS` 并重启 Gateway。
  3. 重新拉取 client-config，比较三个字段。
  4. 只修改 `WEBCHAT_HISTORY_PAGE_SIZE` 并重启 Gateway，重新拉取 client-config。
- **期望**：reconnect 值变化导致 `transport_revision` 变化，`settings_revision` 不变；分页值变化只影响 `history_page_size`，不改变传输绑定；活跃连接保持原绑定，新连接才拿新值；前端不需要因平台设置 revision 变化才拿到新值。
- **实际结果**：待执行。

## P-01 性能不降同负载对比

- **负责**：开发/运维 + 性能验收人。
- **前置**：基线与候选都从全新 schema 初始化并灌入同一规模数据；使用实际 Helm 渲染配置、同一部署资源与并发；记录 Console、Runtime/Worker、Gateway/Connector 版本。
- **步骤**
  1. Console 读取/保存/历史：同请求比较 HTTP/SQL 次数、响应字节、服务端 p95/p99、设置页可交互时间；保存分别覆盖幂等与非幂等请求。
  2. Run 创建、Fire 准入、Task 续跑：比较 Console 调用、SQL、序列化字节、队列等待、执行吞吐；**claim 的 SQL 次数/p95/p99 不新增**；立即 Skill 快照 v5 与定时 Agentic 快照 v6 分别计量实际序列化字节，并加入“基线恰好通过 `SCHEDULE_MAX_SNAPSHOT_BYTES`”的样本，确认候选不会因预算/格式变化被拒。
  3. 验证配置解析在创建/准入边界只发生一次，Agentic 每次执行只加载/哈希一次完整快照；覆盖零重试、子任务超时、等待恢复、首次 claim 收紧期限。
  4. WebChat/IM/记忆/清理：同负载比较 WebChat 首帧/重连 p95/p99、IM 首次响应、轮询请求率、关闭自动注入后的查询数、大保留窗口下清理耗时与积压；关闭自动注入时，Console 的定时记忆候选查询必须在该租户 `injection_enabled=false` 时**查询前短路**。消息 outbox 每条投递对 Console 设置接口调用必须为 **0**；设置接口不可用时仍能入队；普通投递循环仍读取租户 `locale`。
  5. 先锁定成功完成率与超时率，再比较成功请求的吞吐、p95/p99、CPU；用现有容量脚本固定负载、样本量、预热与波动判定规则，产出可复核的基线与候选报告。
  6. CI 采集确定性指标：请求次数、SQL 次数、`SharedSettings` 构造次数、快照字节、完整快照加载次数、outbox 设置调用次数；延迟/CPU/吞吐多轮同负载对比。
- **期望**：成功完成率与超时率不退化；确定性指标与基线持平或更优；outbox 设置调用为 0；快照字节按执行类型不超上限；完整快照加载次数不高于基线；延迟/CPU/吞吐无稳定退化；任何稳定退化阻止发布；不以字段数下降或 SQL 条数相同替代端到端结论。
- **实际结果**：待执行。

## R-01 真实 MSSP/MSSW 用户旅程

- **负责**：功能验收人 + 业务平台联调人 + 运维。
- **前置**
  - 内网/UAT 已按 `docs/operations/mssw-channel-deploy.md` 写入真实 MSSP/MSSW 的 `EXTERNAL_ASSERTION_PLATFORMS_JSON`（Secret），并重启 Console / Gateway / Runtime；Runtime 的历史查询通道白名单也在启动期读取。`/api/v1/external-platforms` 显示 `mssp`、`mssw` 且 `configured=true`。
  - Console 已创建 MSSP/MSSW 入口，管理员已绑定真实用户并授权 Agent。
  - 真实模型、真实企微 Connector 可用；用户面配置与生产一致。
- **步骤**
  1. 从 MSSP/MSSW 业务页面打开对话入口，完成一次流式问答。
  2. 执行停止、上传附件、下载产物、查看历史与未读通知。
  3. 触发一次后台 Agentic 任务和一次直接 Skill 任务，确认结果与产物。
  4. 把 `agent.max_turns` / `max_tool_calls` 调高，分别新建 Run 与后台任务，确认新值生效。
  5. 观察企微回复进度与 WebChat/MSSP/MSSW 的 SSE 流式输出。
- **期望**：真实平台登录/入口/流式/停止/上传/下载/历史/通知全部正常；后台任务与交互式 Run 使用同一套 Agent 预算；企微进度受 `im.progress_interval_sec` 影响，WebChat/MSSP/MSSW 的 SSE 不受影响；记录 run id、平台请求 id 与截图。
- **实际结果**：待执行。

## R-02 内网/UAT 与生产用户面配置一致性

- **负责**：运维 + 开发。
- **前置**：`build/helm-build` 内网/生产 values 已 `helm template` 渲染；配置档案已标注 `user-facing` / `infrastructure`。
- **步骤**
  1. 比对两套渲染结果的 `user-facing` 键。
  2. 比对内网/UAT 与生产的租户平台设置（`agent`、`memory`、`learning`、`im`、`webchat`、`capacity`、`schedule`）与 `platform-settings.production-like.json` 基线。
  3. 故意修改一个 `user-facing` 键（如 `WEBCHAT_NOTIFICATION_POLL_SEC`）只改内网，运行配置契约测试。
  4. 恢复后再次运行测试。
- **期望**：`user-facing` 键逐键相等；租户平台设置与基线一致，差异有原因记录；故意制造的差异被 parity 测试指出；恢复后通过。`infrastructure` 键允许不同，但必须在档案中写明依据。
- **实际结果**：待执行。
