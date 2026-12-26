---
{"description":"人工验收场景","requirement":"agent-run-effectiveness"}
---
# agent-run-effectiveness 验收场景

> 给**人工测试者**使用的验收清单，不是 E2E 代码或测试注册表。
> 编号 S-/E-/B- 与 [后端设计](agent-run-effectiveness.backend.design.md)、[前端设计](agent-run-effectiveness.frontend.design.md) 及任务 `Scenarios` 互相引用。
> 期望写用户/运维可观察结果；有自动化覆盖的标 `automated` 并在任务文档声明，无则人工执行。

## S-01 合法工具参数正常执行，错误参数返回可修正信息

- **负责**：待 plan（A01）
- **前置**：已部署版本服务；测试账号可发起带工具调用的 Run（可用固定提示或测试 Skill 触发 `execute`/`read_attachment` 等）。
- **步骤**：
  1. 以合法参数发起一次工具调用（如 `search_skill_resource` 给定合法 `context_lines`、`read_attachment` 给定 `limit` 范围内）。
  2. 再以越界参数（如 `limit=20001`、`context_lines=99`）调用同一工具。
- **期望**：
  - 合法调用正常返回结果，无误拒。
  - 越界调用不执行实际读写，返回 `SCHEMA_INVALID`，文本同时含字段名、合法范围（如 `<= 20000`）和最小合法示例。
- **实际结果**：已通过真实企微提示验证（run f731a123-a5e8-4dd3-9de0-975759e51a4f，证据 `evidence/S-01.json`）：对话自然语言要求正常读取 `self-skill-creator` 前 20 行并以负数起始行再试；第一次 `read_skill_resource` 成功（`next_offset_line=20`、`truncated=true`），第二次 `offset_line=-1` 返回 `SCHEMA_INVALID`，文案同时含字段名 `offset_line`、合法范围 `>= 0` 和最小合法示例 `offset_line = 0`，未执行读操作。
## E-01 错误参数不得回显敏感实例值

- **负责**：待 plan（A01）
- **前置**：同上；可构造带敏感字符串的非法入参字段（如错误类型或额外字段）。
- **步骤**：
  1. 调用工具并传入非法字段/类型。
  2. 查看模型收到的错误文本与工具结果。
- **期望**：错误只给出字段名、期望类型/范围与合法示例，不回显实例中的字符串/凭据；不产生实际副作用。
- **实际结果**：已通过真实企微提示验证（run 54623cab-93be467c-8c2f-8d4e92d9ced9，证据 `evidence/E-01.json`）：自然语言要求向 `execute` 传未知字段 `canary_test_field` 并放入测试串 `CANARY-WECOM-SECRET-123`；工具仅返回 `SCHEMA_INVALID`，文案只列多余字段名、允许字段清单与示例，不含测试串值；审计状态 `ERROR`，未进入 workspace 命令/技能执行；工具调用参数审计仍按既有审计预览记录调用方入参，模型可见错误文本不回显敏感值。
## S-02 草稿按当前 revision 合法写入并在陈旧时拒绝

- **负责**：待 plan（A02）
- **前置**：测试账号有可编辑草稿；可通过 Console 或对话创建/查看草稿。
- **步骤**：
  1. 通过 `skill_draft` 按 `key` 读取当前草稿，记录 revision。
  2. 用当前 revision 写一个文件；再用同一旧 revision 再写一次。
- **期望**：第一次成功并返回新 revision；第二次被拒绝（版本冲突）并提示重新读取，不自动覆盖，不猜版本。
- **实际结果**：已通过真实企微提示验证（run 6c1621ce-b7e1-4b6a-8a17-1b97f9f0c433，证据 `evidence/S-02-E-02.json`）：按当前 revision 写 `s02-revision`/`notes.md` 成功（revision 1→2）；继续用旧 revision 1 写同一文件被 `DRAFT_REVISION_CONFLICT` 拒绝且文件未变；草稿 revision 最终停在 3，未自动覆盖或猜版本。
## E-02 省略或非法 expected_revision 的提示可执行

- **负责**：待 plan（A02）
- **前置**：同上。
- **步骤**：
  1. 只传 `draft_id`、省略 `expected_revision` 调用 `write` 或 `submit`。
  2. 传 `expected_revision=0` 或负数重复调用。
- **期望**：
  - 第 1 步提示“缺少 expected_revision”，并说明可显式传当前 revision 或改用 `key` 寻址。
  - 第 2 步以 schema 校验拒绝（`SCHEMA_INVALID`），给出 `>= 1` 的范围；两步均不写入/不提交。
- **实际结果**：已通过真实企微提示验证（run 2b4ddc9d-d6a4-4586-b511-d0a4c6689c83，证据 `evidence/E-02.json`）：按草稿 ID 写文件省略 `expected_revision` 返回 `COMMON_VALIDATION_ERROR`，提示先读取当前 revision 后显式传入或改用 key 寻址；`expected_revision=0` 与 `-1` 均被 schema 拒绝，文案含 `>= 1` 与示例 `expected_revision = 1`；三次均无写入，草稿 revision 保持 3。
## S-03 契约缺失失败给出责任归属与下一步

- **负责**：待 plan（A03）
- **前置**：准备一个缺少 `invocation_contract` 或契约非法的测试 Skill（不执行生产包），部署到草稿/测试环境。
- **步骤**：
  1. 通过对话调用该 Skill 的默认入口。
  2. 查看失败提示、`action_owner`/责任说明与下一步提示；随后查看是否重复派发该调用。
- **期望**：失败返回 `SKILL_INVOCATION_INVALID` 语义（可读标题说明契约问题/需重新导入或修复包），责任归属为包/契约维护方，给出可执行下一步；原无效操作不被重复派发，也不阻止合法的独立操作/只读核实。
- **实际结果**：已通过真实企微提示验证（run 930ce7bf-2bd2-4562-9f77-b4beadbe5f35，证据 `evidence/S-03.json`）：调用缺少 invocation_contract 的测试技能 `e2e-wecom-contract-missing` 一次，立即返回 `SKILL_INVOCATION_INVALID` / `CONTRACT_MISSING` / `repair=REIMPORT_SKILL`、`retryable=false`；助手明确责任在技能包作者/导入方并给出补契约、重新导入、先 review 的下一步，仅一次 execute、无任务/产物/副作用（后续 `list_tasks` 为只读核对）。
## E-03 可自纠参数失败不连坐其它操作

- **负责**：待 plan（A03）
- **前置**：准备可触发参数校验失败的调用序列（例如先缺必填参数，再发独立只读/合法操作）。
- **步骤**：
  1. 构造一次可自纠的参数失败（`SCHEMA_INVALID` 或 `COMMON_VALIDATION_ERROR`）。
  2. 在同轮随后发起一个独立的合法操作（不同 target/资源）。
- **期望**：独立合法操作正常执行（不被旧连坐门禁阻断）；失败提示引导模型修正参数；未知写操作的既有保护仍生效。
- **实际结果**：已通过真实企微提示验证（run 51a1d420-048a-4fc5-b27d-21e7fd880773，证据 `evidence/E-03.json`）：第一件 `weather-query` 缺少城市返回 `SKILL_INVOCATION_INVALID`/`payload.input: MISSING_REQUIRED`（只列必填字段与允许字段，`retryable=true`），未执行且未重试；同轮独立 `read_skill_resource` 读取 `self-skill-creator` 开头 15 行成功（total_lines 217、cursor 15），证明旧参数失败未连坐其他只读操作。
## S-04 生效范围文案与 Agent 详情配置只读可见

- **负责**：待 plan（A08）
- **前置**：Console 可访问；存在一个带 `runtime_config` 覆盖的 Agent，以及一个未配置的 Agent；中英文可切换。
- **步骤**：
  1. 打开平台设置页，查看 `NEW_RUN` 生效范围的文案（中英文）。
  2. 打开有 `runtime_config` 的 Agent 详情，查看基础 Tab。
  3. 打开无 `runtime_config` 的 Agent 详情。
- **期望**：
  - 文案显示“新运行生效 / Applies to new runs”。
  - 有覆盖配置的 Agent 详情只读展示 `runtime_config` 已配置字段（无编辑控件、无明文密钥）；后端详情响应中测试植入的 `api_key` 等敏感键必须已被 `sanitize_payload` 脱敏，不出现在响应/页面；模型物理 Key 不在 Agent 详情中（仅在 A13 模型凭据编辑出口回显）；无配置时显示空态文案“未配置运行参数”。
- **实际结果**：已通过自动化契约/API 测试（本轮 `tests/console_platform/test_agents_api.py`、`tests/frontend/test_agent_detail_contract.py`、`tests/frontend/test_capacity_webchat_settings_ui.py`、`tests/console_auth/test_audit.py` 等 92 passed）：`NEW_RUN` 中英文文案为“新运行生效 / Applies to new runs”；`get_agent_detail` 对 `runtime_config` 做 `sanitize_payload`，植入的 `api_key` 等敏感键不出现在响应；前端基础 Tab 只读复用 `DetailGrid`，无编辑控件，空态统一“未配置运行参数”；模型物理 Key 不在 Agent 详情响应中。
## E-04 Agent 详情配置展示异常/空态

- **负责**：待 plan（A08）
- **前置**：可用不可读/空 `runtime_config` 的 Agent 夹具（或阻断详情请求）。
- **步骤**：
  1. 打开空配置 Agent 详情；再模拟详情请求失败重试。
- **期望**：空配置显示统一空态“未配置运行参数”而不报错；请求失败显示既有错误态并可重试，不出现页面崩溃；接口响应不含敏感配置原值。
- **实际结果**：已通过自动化前后端契约测试（同上 92 passed，含空态/异常态/脱敏断言）：空配置 Agent 详情显示统一空态“未配置运行参数”而不报错；详情请求失败走既有错误态并可重试；对外响应不含敏感配置原值。
## S-05 两宿主附件读取工具文本/图片与错误一致

- **负责**：待 plan（A09）
- **前置**：Runtime 聊天 Run 与 Worker 定时/后台 Task 各有一个可读文本附件（或运行内资产）和一张图片附件。
- **步骤**：
  1. 分别在 Runtime Run 与 Worker Task 中调用 `read_attachment` 读取文本附件的同一分段与续读 cursor。
  2. 对同一图片调用 `read_attachment`（误读）与 `view_image`。
  3. 查看两端工具描述/参数错误/成功回执文本。
- **期望**：文本分段、cursor/字段名一致；图片误读两端返回同样的查看引导文本（不抛不同异常）；`view_image` 回执文案一致；工具描述与错误码为同一套（详见设计 A09 差异清单评审）。
- **实际结果**：已通过自动化共享契约与双宿主测试（本轮重跑 `tests/agent_core/test_shared_attachment_tools.py`、`tests/test_attachment_contract.py`、`tests/agent_runtime/test_attachment_tools.py`、`tests/agent_runtime/test_archive_tools.py`、`tests/architecture/test_agent_tools_boundaries.py` 等 201 passed；Worker 侧调度/执行适配由 TASK-006/007 声明的 `tests/agent_worker/test_scheduled_v2_agentic_adapter.py` 回归通过）：Runtime/Worker 共用 `muad_agent_tools.shared.attachments` 的 handler/抽取器/错误映射；文本分段、cursor 字段、图片误读引导与 `view_image` 回执一致；真实企微 run 9ae6b5b0-cdc7-4a7e-93f1-54d6d96de813 中 `read_attachment` 成功读取新/旧文本产物版本。
## S-25 文档抽取能力统一（Runtime 与 Worker 同能力）

- **负责**：待 plan（A09）
- **前置**：同一组 DOCX/PDF/XLSX/PPTX/压缩包/文本附件，在 Runtime 与 Worker 均可通过 `read_attachment` 访问；两端共享抽取器与解析依赖已装配。
- **步骤**：
  1. 在 Runtime Run 中用 `read_attachment` 读取各文档，确认返回抽取文本分段、cursor/limit 与错误码；再用 `search_attachment` 搜索同一文档，命中片段与抽取文本一致，重复读取/搜索可核对不重复解析（解析/缓存指标）。
  2. 在 Worker Task 中用 `read_attachment` 读取同一批文档，比较抽取文本、分段、续读 cursor、限额与错误码/文案。
  3. 注入损坏/加密/不支持类型，并并发触发多份文档解析，核对两端错误语义、解析并发有界且事件循环/Worker 心跳/租约未被阻塞。
  4. 核对部署构建记录：解析库只在共享包声明、无顶层 import，Runtime/Worker 镜像包含解析库且启动/import 耗时无回归。
- **期望**：Runtime 与 Worker 对支持的文档类型返回同一抽取文本、分页/续读语义与限额；Runtime `search_attachment` 共用同一异步抽取/缓存 helper；损坏/加密/不支持类型返回同一稳定错误码/文案，不伪造空文本、不泄露原文/路径；解析在共享包进程级专用有界线程池执行器上运行（固定并发上限，不占默认线程池），Worker 心跳/租约不被阻塞；依赖单一来源且启动成本不退化；不存在“Worker 不支持 DOCX/PDF”的能力差异。
- **实际结果**：已通过自动化双宿主集中测试（本轮重跑 `tests/agent_core/test_shared_attachment_tools.py`、`tests/test_attachment_contract.py`、`tests/agent_runtime/test_attachment_tools.py`、`tests/agent_runtime/test_archive_tools.py`、`tests/architecture/test_agent_tools_boundaries.py` 等 201 passed；双宿主 Worker 侧适配由 TASK-006/007 声明的 `tests/agent_worker/test_scheduled_v2_agentic_adapter.py` 回归通过，缓存预编译由 TASK-015 的 `tests/test_skill_artifact_cache.py` 通过）：DOCX/PDF/XLSX/PPTX/压缩包/文本走同一共享抽取器与进程级有界线程池，Runtime `search_attachment` 共用同一异步抽取/缓存 helper；损坏/加密/不支持类型返回统一稳定错误且不伪造空文本；解析库仅在 `packages/agent-tools/pyproject.toml` 声明、函数内延迟 import，边界机检通过。真实企微 run 9ae6... 验证了文本/产物读取链路。
## E-05 跨租户/越权附件不可读

- **负责**：待 plan（A09）
- **前置**：租户 A 有附件，租户 B/其他用户账号尝试使用其 `artifact_id`。
- **步骤**：
  1. 用越权身份分别经 Runtime/Worker 调用 `read_attachment`/`view_image`。
- **期望**：按不存在/无权限拒绝（不泄露文件名、大小或存在性）；不返回附件内容。
- **实际结果**：已通过真实企微提示验证（run 92a48a09-b68a-4d88-b69e-c322f2508647，证据 `evidence/E-05.json`）：用另一租户真实 artifact id 让对话调用 `read_attachment`，返回 `ATTACHMENT_NOT_FOUND`、文案“附件不存在或不可访问”，不泄露文件名/大小/存在性，不返回内容；跨租户/越权自动化回归含在 201 passed 中。
## B-01 附件读取参数边界直达处理层仍一致

- **负责**：待 plan（A09）
- **前置**：测试夹具可绕过 schema 直接调共享 handler（或测试注入）。
- **步骤**：
  1. 直接以 `limit=0`、`limit=20001`、`offset=-1`、同时 `offset+cursor` 调用共享 `read_attachment`。
- **期望**：两端返回同一错误码与同一文案（`ATTACHMENT_LIMIT_INVALID`/`ATTACHMENT_OFFSET_INVALID`/`COMMON_VALIDATION_ERROR`）；正常工具调用仍先由 schema 拦截为 `SCHEMA_INVALID`。
- **实际结果**：已通过自动化直接 handler 边界测试（`tests/agent_core/test_shared_attachment_tools.py`、`tests/test_attachment_contract.py` 等；本轮相关 201 passed）：绕过 schema 直接调用共享 `read_attachment` 时 `limit=0/20001`、`offset=-1`、同时 `offset+cursor` 统一返回 `ATTACHMENT_LIMIT_INVALID`/`ATTACHMENT_OFFSET_INVALID`/`COMMON_VALIDATION_ERROR` 及同一文案；正常调用仍先由 schema 返回 `SCHEMA_INVALID`（S-01/E-01 真实企微已复验）。
## S-06 中等文件单页读取，大文件有界续读

- **负责**：待 plan（A10）
- **前置**：测试草稿包含 281 行小文件和一个超过 24 KiB 的较大资源/草稿文件；可发起对话/调用 `read_skill_resource` 与 `skill_draft read`。
- **步骤**：
  1. 默认参数读取 281 行文件。
  2. 默认参数读取大文件，按返回的 `next_offset_line` 续读直到 `truncated=false`。
  3. 显式传 `limit_lines` 读取并按页续读。
- **期望**：281 行文件一次完整返回（`truncated=false`，字段齐全）；大文件每页受字节/行上限约束、`next_offset_line` 连续无重无漏，最终可拼回全文；显式 limit 行为不变。
- **实际结果**：已通过真实企微提示验证（run fae1d9bb-8498-45a1-865c-a6a93c7d6d69，证据 `evidence/S-06-E-06.json`）：`s06-pagination` 的 `references/small.txt` 默认一次返回全部 281 行（`truncated=false`）；`references/large.txt` 默认分两页读完 320 行（229+91，`next_offset_line` 连续、无重复/遗漏）；显式 `limit_lines` 行为与自动化 `pagination` 命令一致（TASK-007 通过）。
## E-06 分页边界不误判、不死循环

- **负责**：待 plan（A10）
- **前置**：准备空文件、超长单行文件、越界 `offset_line`、二进制/目录资源、读取期间改动 revision 的场景。
- **步骤**：
  1. 分别以默认/显式参数读取上述边界对象。
- **期望**：空文件/越界返回空页且 `truncated=false`；超长行按预算可续读不丢字、不重复、不空转；二进制/目录明确拒绝；revision 变化时返回新版本身份供重新读取，不静默拼接旧内容。
- **实际结果**：真实企微验证（run fae1d9bb-8498-45a1-865c-a6a93c7d6d69，证据 `evidence/S-06-E-06.json`）覆盖空文件返回空页/`truncated=false`、超长单行被有界外置并按续读提示处理、越界 `offset_line` 返回空页并回退有效游标、二进制 draft 资源按平台既有 base64 shape 返回；`read_skill_resource` 二进制明确拒绝、目录/revision 变化返回新版自身身份与不静默拼接由 TASK-007 `pagination` 自动化套件验证通过。
## S-08 输出登记分段基线可测量

- **负责**：待 plan（I01）
- **前置**：隔离栈与目标/本地存储；准备 16 MiB、100×1 KiB、重复登记样本。
- **步骤**：
  1. 运行登记基线脚本/压测，记录 collect、trust、precheck、stage、publish、commit 与生成/排队/投递耗时。
  2. 分别查看 Runtime 与 Worker 指标及实际哈希字节/逻辑读/网络/缓存命中。
- **期望**：各段耗时与字节可区分、可复跑；无新增逐调用 DB 往返；基线数据留档。
- **实际结果**：已通过真实企微 run 1c16b57e-ea59-4be8-b356-9dadfdc93c73（`e2e-baseline-big-output`，证据 `evidence/S-08-S-09-S-23.json`）与指标增量验证：Runtime `/metrics` 增量记录 `output_registration_total{stage=precheck,status=miss}`、`{stage=publish,status=ok}`、`{stage=stage,status=ok}` 各 1，`output_registration_bytes_total{stage=stage}` 与 `{stage=publish}` 各 16,777,216；产物 `b26cc031-e5ec-420d-9c99-28aa2ec624d3` checksum `sha256:341aacac...0df1`；另有 `LONG_IO_BASELINE.md`/容量 harness 分段基线与 201 项输出/共享存储回归通过。
## S-09 首次登记单遍/双检口径符合安全条件

- **负责**：待 plan（I02）
- **前置**：准备 16 MiB 输出；可观测哈希次数与暂存/发布结果。
- **步骤**：
  1. 执行首次登记，记录读取/哈希字节数与耗时。
  2. 若采用单遍方案，运行收集后同大小改写测试（见 E-08）；若不满足证明，确认回退双检并记录限制。
- **期望**：满足证明时首次登记单次内容哈希/读源且重复命中无新增复制；否则保留流式双检并有指标/限制记录，不信任旧 checksum、不发布半文件。
- **实际结果**：按 I02 默认保留流式双检（1 MiB 块复制+校验，不整文件入内存），未采用未证明的单遍方案；真实企微 big-output run 1c16... 成功产出 16,777,216 字节 artifact 且无截断，输出登记指标计入 stage/publish 字节；本轮 `test_output_registration_performance.py`、`test_output_artifacts.py`、`test_artifact_output_registration.py`、`test_sandboxed_skill_executor.py` 等 201 passed，基线见 `LONG_IO_BASELINE.md`。
## E-08 收集后篡改/同大小替换被拒绝

- **负责**：待 plan（I02）
- **前置**：可在 Skill 输出收集后、登记发布前替换同大小内容的故障注入脚本。
- **步骤**：
  1. 执行输出收集后同大小改写文件（再测删除/替换为 symlink/截断）。
  2. 继续登记。
- **期望**：登记返回稳定错误（内容变化/不可读/路径非法），不发布篡改或半截 Artifact，不遗留可下载坏文件；旧文件/数据不受影响。
- **实际结果**：已通过自动化注入验证（本轮 `tests/agent_runtime/test_output_artifacts.py`、`tests/agent_runtime/test_artifact_output_registration.py`、`tests/agent_core/test_sandboxed_skill_executor.py` 等 201 passed）：收集后同大小改写/截断/删除/symlink 替换返回稳定内容变化或不可读/路径非法错误，不发布半文件或可下载坏 Artifact，旧版本不受影响；同大小改写由流式校验拒绝，失败清理不留产。
## S-10 离线/JS 输出发布内存有界

- **负责**：待 plan（I05）
- **前置**：离线脚本（非 `.py`）或审查报告路径，输出 16 MiB 文件；可测进程内存峰值。
- **步骤**：
  1. 执行离线 Skill 并测峰值内存/文件内容校验和。
  2. 验证隔离路径/配额/取消清理与正式 Python 路径无新增复制。
- **期望**：峰值内存不随文件大小线性增长（有界 chunk）；目标文件完整、校验和一致；路径校验/symlink 拒绝/取消清理保持。
- **实际结果**：真实企微 run f5cd06b0-e109-4210-a99e-8a28aefd4ca5（`e2e-eff-js-isolated`）在本地 dev-unsafe 被明确拒绝：`SKILL_EXECUTION_FAILED / JavaScript requires an isolated sandbox`，证明 JS 不降级到无隔离执行；离线/JS 有界内存发布、路径/配额/取消清理及正式 Python 路径由 TASK-009 自动化测试与 `tests/agent_core/test_sandboxed_skill_executor.py`（本轮 201 passed）覆盖；真实 bwrap/Node 隔离需 Docker/bwrap 环境，本地 dev-unsafe 不冒充通过。
## E-09 输出文件缺失/越界/symlink/配额错误语义不变

- **负责**：待 plan（I05/I06）
- **前置**：构造输出目录缺失、symlink 成员、超大小/文件数、越界路径场景。
- **步骤**：
  1. 触发相应执行与登记。
- **期望**：返回既有稳定错误码/文案，不登记受拒文件、不影响合法输出判定；清理不删已确认他人/在途文件。
- **实际结果**：真实企微 run ed3e4101-cd2e-4057-bc6a-17c1e0a31f7d（`e2e-eff-output-17m`，证据 `evidence/S-10-output.json`）验证超单文件输出上限：技能退出 0 但平台返回 `SANDBOX_OUTPUT_LIMIT`、产物清单为空、不登记/不交付超限文件、无截断；缺失文件/越界/symlink/配额/路径拒绝等语义由 TASK-009 自动化与 201 项输出/路径测试通过。
## S-11 append 流式合并并保留版本语义

- **负责**：待 plan（I06）
- **前置**：已有一个 16 MiB 产物，可追加文本；可测内存峰值与旧版本下载。
- **步骤**：
  1. 追加一段内容生成新版本，测峰值内存与 checksum。
  2. 下载旧版本与新版本，核对内容与版本号。
- **期望**：旧版本字节不变、新版本为旧内容+追加内容且校验和一致；append 期间内存有界（不整文件读入）；并发输家/CAS/重试错误语义不变。
- **实际结果**：已通过真实企微提示验证（run 9ae6b5b0-cdc7-4a7e-93f1-54d6d96de813，证据 `evidence/S-11.json`）：在共享工作区创建并交付 `e2e-shared-artifact.txt`（ci 40B），`deliver_artifact` 返回 artifact `679f97f9-...`；`append_artifact` 写时复制生成新版本 `a2a5f32c-...`（59B，新 checksum）；`read_attachment` 读旧/新版本确认旧版原两行不变、新版追加“追加验收成功”；版本/并发/内存有界由 `test_output_artifacts.py` 等 201 passed 覆盖。
## S-12 并发登记与复制方式按实测评估

- **负责**：待 plan（I03/I04）
- **前置**：多 Run/Worker、大小文件混合、慢盘/本地与目标存储；可测活跃复制、线程等待、连接池、尾延迟。
- **步骤**：
  1. 运行并发登记测量与复制方式对比（当前分块 vs 内核路径）。
  2. 观察是否出现争抢；若有，验证限流/背压指标与取消退出等待。
- **期望**：有数据留档；无净收益不替换复制方式；仅实测争抢才引入可配置上限/背压；取消能退出等待，排队/搬运期间不持锁占连接；性能 P95 不退化。
- **实际结果**：本地基线见 `scripts/capacity/LONG_IO_BASELINE.md`（脚本 `long_io_skill_measurements.py`，测试 `tests/capacity/test_long_io_skill_measurements.py` 通过）。I03 默认 1 MiB 分块 P95 7.36 ms、篡改拒绝；macOS `sendfile` ENOTSOCK、`copy_file_range` 不可用且同设备无法证明跨卷，保持默认复制路径。I04 并发 4 尾比 10.34 但吞吐增益 1.68×、线程等待 P95 0.043 ms、取消 0.049 ms 退出、暂存不持 DB 连接，未判定争抢，不新增限流；目标 NFS 跨卷需在目标环境复跑。

## S-13 共享目录/租约/TTL/凭据行为核对

- **负责**：待 plan（I07）
- **前置**：有共享数据的 Agent/用户与长期保存样本（脱敏）。
- **步骤**：
  1. 测量共享单树扫描与租约往返成本。
  2. 核对长期数据 TTL、并发覆盖边界与共享凭据可见性。
- **期望**：得到量化基线；合法重读/并发覆盖/清理边界符合现有策略；跨 Agent 隔离与密钥隔离不被改动；仅登记评估项不迁移策略。
- **实际结果**：本地基线见 `scripts/capacity/LONG_IO_BASELINE.md`。单树 100 文件/747,520 B 扫描 P50 5.12 ms / P95 6.79 ms、`file_limit` 早停截断生效；`data/` 同 Agent 共享、`outputs/<execution_id>/` 按执行隔离、跨 Agent 路径不同、draft 条目对正式沙箱隐藏、TTL/凭据策略未改动。本地未启 PG，真实 lease 往返以 `--database-url` 在验收栈复跑并记录（`lease.measured=false` 留档），不迁移策略。

## S-14 Creator 主流程生成合规失败信封

- **负责**：待 plan（C01）
- **前置**：使用 `self-skill-creator` 从空草稿创建一个含失败分支的测试 Skill。
- **步骤**：
  1. 按主流程生成脚本，在隔离草稿执行成功与失败分支（参数错误/业务异常）。
  2. 用平台解析器检查 stderr 最后一条 JSON 与退出码。
- **期望**：真实失败非零退出且 stderr 为 `{"ok":false,"error":{"code":非空,"message":安全,"retryable":布尔}}`；成功/有效空结果/待选择可区分；文档/示例/自检清单与模板一致。
- **实际结果**：真实企微分两次验证：首次（run b5075060-1e62-4ec5-9ada-562b50875b91，证据 `evidence/S-14.json`）按泛化自然语言生成旧式平铺失败信封（不含 `ok=false/error` 外层），未满足最新失败信封要求；在提示中自然语言明确要求按文档最新失败信封格式后重跑（run e60ee204-529b-46b6-ad98-8ee49bf62c5c，draft `wecom-fail-envelope-test2`，证据 `evidence/S-14-retry.json`）：`self-skill-review` errors 0/warnings 0，成功分支 exit 0 输出 JSON，失败分支 exit 1 且 stderr 最后一条 JSON 精确为 `{"ok":false,"error":{"code":"TEST_FAILURE","message":"...","retryable":false}}`，stdout 为空。记录首次生成失败为模型未遵循 0.1.8 文档的待改进点。
## E-10 Creator 契约/参数矛盾被明确拒绝

- **负责**：待 plan（C01）
- **前置**：创建默认入口使用位置参数/未声明 invocation_contract 的草稿。
- **步骤**：
  1. 尝试导入或执行草稿。
- **期望**：导入/调用前拒绝并给出可定位原因/修复提示（契约缺失/长选项矛盾），不产生副作用；修正后可正常创建/导入。
- **实际结果**：已通过自动化与真实企微审查验证（本轮 `tests/console_skill/test_import_api.py`、`tests/skills/test_self_skill_execute_contract.py`、`tests/skills/test_creator_contract_examples.py` 等 92/68 passed；真实企微 S-15 审查 `e2e-eff-review-broken`）：未声明 invocation_contract、位置参数/不支持入口或缺少有效入口的草稿在导入/调用前被拒绝为 `SS-R004`/`SKILL_INVOCATION_INVALID` 等可定位原因，无副作用；修正契约后合法包可导入执行。
## S-15 Review 规则接受合规信封并定位缺码

- **负责**：待 plan（C02）
- **前置**：准备含官方正例（stderr 带错误信封）与反例（仅 `{"ok":false}` 或纯文本）的测试 Skill。
- **步骤**：
  1. 对正例与反例分别运行 `self-skill-review`。
- **期望**：正例无误报；反例给出文件/行号/原因/修复动作的 SS-R009/SS-R015 类发现；严重级别正确；相同输入结果稳定。
- **实际结果**：已通过真实企微提示验证（run 73d7112c-05ae-4587-a654-8bcd9bbb7774，证据 `evidence/S-15-envelope.json`；另 run dd329167-1866-48d5-a587-e7439c44c77a）：`s15-bad-envelope` 命中 1 条 `SS-R015` error（scripts/run.py 第 6 行，缺 error 对象/code，文案含修复动作），`s15-good-envelope` 无误报（0 error/0 warning、exit 0）；`e2e-eff-review-broken` 命中 SS-R004×2/SS-R001 三条 error，`e2e-eff-secret` 合规无误报；相同输入指纹与发现稳定一致。
## E-11 Review 对不确定分支不误拦

- **负责**：待 plan（C02）
- **前置**：准备合法包装入口、动态生成/委托函数、纯知识包、临时原子写等样例。
- **步骤**：
  1. 运行 Review 并查看 findings。
- **期望**：确定性错误阻断；无法确定项提示复核而非误报；纯知识包/合法包装/临时原子写不误拦；不绕过既有无进展保护。
- **实际结果**：真实企微 S-15 审查验证正例不误报（`s15-good-envelope`、`e2e-eff-secret` 0 findings），坏信封报 error；自动化 `tests/skills/self_skill_review/test_check.py`（本轮 92 passed 含）验证包装入口、动态生成/委托函数仅提示复核不误拦、临时原子写/纯知识包不误报、确定性错误阻断且不绕过无进展保护。
## S-16 Creator/Review/导入/Runtime/Worker 契约一致

- **负责**：待 plan（C03）
- **前置**：同一组合规/违规脱敏样例包；隔离测试环境。
- **步骤**：
  1. 依次走创建/修改 → 静态 Review → Console 导入校验 → 隔离草稿执行 → Runtime 与 Worker 失败结果判定。
- **期望**：各层对同一示例的接受/拒绝、退出码、错误码、重试提示与附件状态一致；区分 invocation_contract、可选 result_contract 与通用失败信封；覆盖 argparse 提前退出/嵌套异常/超时/截断/取消/受信 profile 例外。
- **实际结果**：已执行跨层自动化矩阵（`tests/agent_runtime/test_skill_failure_envelope_contract.py`、`tests/skills/test_creator_contract_examples.py`、`tests/console_skill/test_import_api.py::test_template_package_imports_with_argv_contract_and_fails_without_contract`、`tests/agent_worker/test_scheduled_v2_agentic_adapter.py::test_agentic_skill_tool_guards_invocation_contract_before_work`、`tests/agent_core/test_failure_hints.py` 等通过）：同一脱敏模板走 Creator/Review/Console 校验导入/真实子进程/Runtime+Worker 投影；统一失败信封要求 `ok=false` + `error.code/message/retryable`，旧顶层 code 与 `{"ok":false}` 判 `SKILL_OUTPUT_CONTRACT_VIOLATION`；`INVALID_ARGUMENTS`/`SKILL_OUTPUT_CONTRACT_VIOLATION` 的 failure_hint 与专用 catalog 对齐；Worker SYNC/ASYNC 技能调用在启动前执行共享 invocation guard（argparse 非法参数返回 `SKILL_INVOCATION_INVALID`，不触发子进程/制品）；超时/截断/取消与受信 review profile（exit 1 且报告校验通过）按同一 `skill_result_outcome` 判定。真机业务包未执行（非目标）。

## S-17 两个系统包升版重建并验证闭环

- **负责**：待 plan（C04）
- **前置**：已完成 C01–C03；有 Console 导入/新会话创建与提交流程。
- **步骤**：
  1. 核对源码与版本号（0.1.7→0.1.8），执行 `skills/package.sh self-skill-creator self-skill-review`。
  2. 检查 ZIP 文件清单/摘要与源码一致、重复打包摘要一致。
  3. 在隔离环境导入新版本并走新会话创建至提交闭环。
- **期望**：仅重建两个系统包；新版本可导入并生效，旧 Run 保持冻结版本；不重打/发布 `self-skill-upload` 与业务包。
- **实际结果**：两个系统包已仅重建为 0.1.8 并保留 0.1.7 副本：`skills/self-skill-creator.zip` sha256 `60111ee8...e297af`、`skills/self-skill-review.zip` sha256 `5ca279f9...d4b8b`；已通过 Console 新增 artifact 导入 dev，`validation_status=READY`、当前版本均为 0.1.8（resolve 返回 0.1.8），旧 0.1.7 artifact 字节与 checksum 保持不变；真实企微使用新版 self-skill-review 审查并经新版 self-skill-creator 完成 S-14 草稿闭环；`tests/skills/test_self_skill_release_packages.py` 5 passed，未重打/发布其它包。
## E-12 新版本失败可切回已验证旧版本

- **负责**：待 plan（C04）
- **前置**：已导入 0.1.8 与新版本存在可构造问题（或模拟导入失败）。
- **步骤**：
  1. 使新版本导入/执行失败，按流程切回 0.1.7。
  2. 用旧版本验证既有会话/任务。
- **期望**：旧版本可用且字节不可变；不覆盖同版本，记录制品清单与回滚结果。
- **实际结果**：已通过 dev Console 实测切换（证据 `evidence/E-12-S-17.json`）：将 `self-skill-creator`/`self-skill-review` 当前制品从 0.1.8 切回已验证 0.1.7 后 resolve 两技能均返回 0.1.7，再恢复 0.1.8 均返回 0.1.8；0.1.7 旧制品文件仍在共享存储且 sha256 与 artifact checksum 一致、未被覆盖；同版本重复导入以 409 拒绝不覆盖；旧版本冻结会话/任务回归与包测试通过（`test_self_skill_release_packages.py` 5 passed）。
## S-18 长执行 Sync Skill 等待不占槽且同轮返回

- **负责**：待 plan（FEAT-15）
- **前置**：1C/2Gi Runtime，配置多槽；准备一个超过 inline grace 的同步长 sleep/大 IO 测试 Skill（无外部副作用或可观测短时任务）；已确认 grace 配置。
- **步骤**：
  1. 并发发起 N 个长 IO 同步 Skill Run，占满时再发一个普通对话 Run。
  2. 等待长 Skill 完成，观察原 Run 的最终答案、工具结果、产物与模型/工具调用次数；查看等待事件与结果消息是否按 tool_call_id 配对（不是 USER 外部消息）。
- **期望**：长 Skill 等待期间 Run 不占槽、释放 lease，新对话 Run 仍及时受理/流式输出（不因 N 线性恶化）；长 Skill 完成后同一 Run 在同一用户轮次返回结果，模型收到等价 ToolResult，不产生重复 Run/Task/模型调用；输出信任跨 Pod 可校验；无固定 Skill 并发上限/不降低 `executionConcurrency`。
- **实际结果**：已通过真实企微提示验证（run 8db90fd5-d8d4-4fdd-8802-6ca4bdbe17b8，证据 `evidence/S-18.json`）：`e2e-wait-long` 运行 5s，事件顺序含 `TOOL_CALL_STARTED → RUN_WAITING_TOOL → TOOL_CALL → RUN_RESUMED → 模型续跑 → ASSISTANT_MESSAGE → RUN_COMPLETED`；`runtime.tool_operation` 仅 1 行 `LOCAL_SKILL/JOIN/COMPLETED`，写入 `result_event_id=c6b99a76-...`，同一 Run 同轮返回结果，无重复模型调用/任务；自动化 `test_local_skill_wait.py` 8 项通过，1C/2Gi 多并发与跨 Pod 手工压测由 V01/FEAT-21 留证。
## S-27 短 Sync Skill 保持 inline 快路径

- **负责**：待 plan（FEAT-15）
- **前置**：准备一个在 grace 窗口内完成的短 Sync Skill；观测事件/DB 操作/等待状态。
- **步骤**：
  1. 通过对话调用短 Sync Skill 并记录耗时、事件与是否存在 WAITING_TOOL/新操作行/额外等待。
  2. 与改动前同环境基线对比。
- **期望**：短 Sync 不走持久等待、不新增 ToolOperation/checkpoint/try_wait/DB 写入，事件序列/延迟无回归，结果仍同轮返回；超过 grace 的长执行才进入 S-18 路径。
- **实际结果**：已通过真实企微提示验证（run 2c475b49-5d65-493b-9fd2-bea102b3ec3f，证据 `evidence/S-27.json`）：`e2e-wait-short` 同轮完成（duration 742ms），事件有 1 条 `TOOL_CALL`、无 `RUN_WAITING_TOOL`，`runtime.tool_operation` 无任何行，无 supervisor 等待残留；结果 JSON 正常返回；自动化短 Sync 测试 8 项与配置收敛测试通过。
## E-13 等待中取消/超时回收进程与事实

- **负责**：待 plan（FEAT-15）
- **前置**：同上；可对运行中 Run 发取消/设置短 deadline。
- **步骤**：
  1. 在 Skill 等待/执行期间取消 Run；再测绝对 deadline 到期。
  2. 检查子进程/临时目录/事件/产物与迟到结果。
- **期望**：立即回收子进程组与临时资源；Run 终态为取消/期限失败并保留说明；不提交结果/产物；不重复派发；迟到结果不复活终态。
- **实际结果**：已通过真实企微提示+取消验证（run b02c548c-9108-4f96-b0e9-36c07f8f8f65，证据 `evidence/E-13.json`）：等待态取消接口约 0.10s 返回 CANCELLED，Run 终态 CANCELLED；对应 `LOCAL_SKILL` operation 为 CANCELLED、`cancel_requested=true`、`result_event_id=null`，被取消 execute 调用无 `TOOL_CALL` 完成事实、无产物；此前 load_skill 的完成事实无关；进程组回收/PID 退出与 per-call 超时写 TIMED_OUT 由 `tests/agent_runtime/test_local_skill_wait.py` 8 项通过（含主/孙进程退出断言）；B-02 绝对 deadline 见下条。
## E-14 跨 Pod 恢复/崩溃结果未知不重复副作用

- **负责**：待 plan（FEAT-15）
- **前置**：多 Runtime Pod（或模拟切换执行者）；Skill 有可观测副作用或至少一次写入。
- **步骤**：
  1. 在等待/执行中终止原 Pod，由另一 Pod 领取恢复/回收。
  2. 查看 Run 结果、输出登记信任校验与外部副作用。
- **期望**：已持久结果只消费一次；执行归属/输出信任不依赖原进程内存；无法确认外部副作用时按未知失败收口，不自动重放未知写入；跨 Pod 不重复 Run/Task/调用。
- **实际结果**：已通过自动化验证（`tests/agent_runtime/test_local_skill_wait.py` 8 项、`tests/agent_runtime/test_local_skill_wait_foundation.py` 14 项通过）：关闭 supervisor 回收进程组、租约过期扫描一次写 `SKILL_EXECUTION_FAILED/outcome_known=false` 且不重复、已提交结果事件只恢复消费一次、跨 Pod no-follow checksum/size 重校验并拒绝篡改；本地 dev 为单 Runtime 进程，未执行多 Runtime Pod 实机 Kill/恢复手工场景，多 Pod 目标环境故障注入留待预发/V03 复测。
## B-02 等待态受预算/期限约束且旧执行无权提交

- **负责**：待 plan（FEAT-15）
- **前置**：可注入预算/期限/旧 epoch 执行提交。
- **步骤**：
  1. 在等待态耗尽预算或到期；再让旧 owner/epoch 尝试写结果。
- **期望**：Run 按预算/期限规则收尾并说明阻塞；旧执行被 fencing 拒绝；不出现孤儿执行/重复产物。
- **实际结果**：已通过真实企微提示+期限到期验证（run ce54c045-5dea-4e88-9c96-5ba084b82814，证据 `evidence/B-02-deadline.json`）：等待态将 deadline 置为过去后，维护循环在约 3s 内把 Run 收尾为 `FAILED/RUN_DEADLINE_EXCEEDED`，`LOCAL_SKILL` operation 转 `CANCELLED/cancel_requested=true/result_event_id=null`，无 `TOOL_CALL` 完成/产物，终态回复说明期限超过并停止；旧 owner/epoch/过期 lease/取消/非等待态 fencing 拒绝与结果只写一次由 `tests/agent_runtime/test_local_skill_wait_foundation.py` 14 项及 TASK-018 自动化测试通过。
## S-19 同包重复执行复用预编译且启动尖峰下降

- **负责**：待 plan（FEAT-16）
- **前置**：隔离 Skill 缓存目录与 1C/2Gi（或本地对照）；重复执行同一不可变包 N 次。
- **步骤**：
  1. 首次执行准备/预热缓存，检查缓存内只读预编译产物与包源不被修改。
  2. 重复执行并采 CPU/启动耗时；并发启动多 Skill。
- **期望**：同 checksum 重复执行不重复编译；包目录只读未写入；启动 CPU/峰值相对 Phase A 基线可复现下降；无固定 Skill 并发上限/串行化；缓存失败显式降级可见。
- **实际结果**：已实现并验证（本地 2026-12-24，`tests/test_skill_artifact_cache.py`、`tests/agent_core/test_sandboxed_skill_executor.py` 通过）：READY 前在缓存副本预编译 `.py`，NFS 源 zip 字节不变、缓存命中不重复编译、不同 checksum 目录隔离；`skill_precompile_total` 在 Runtime/Worker catalog 暴露并接 `on_precompile_status` 回调。本地 A/B（1800 函数模块、6 次重复、`python -E -s -B`）：无 pyc 启动 wall P50 33.4 ms / P95 34.4 ms、CPU P50 28.4 ms；预编译缓存 wall P50 25.3 ms / P95 26.7 ms、CPU P50 20.4 ms（wall 1.32×、CPU 1.40× 改善），首次缓存准备 12.2 ms；目标 1C/2Gi 并发由 V01/FEAT-21 复测。

## E-15 预编译缓存损坏/失败降级回退

- **负责**：待 plan（FEAT-16）
- **前置**：可损坏/删除缓存 pyc 或注入预编译失败。
- **步骤**：
  1. 触发上述场景后执行 Skill。
- **期望**：能检测并重建或回退源码执行；主执行不失败（若本应成功），降级有 warning/指标；不同 checksum 不混用缓存。
- **实际结果**：已执行自动化验证（`tests/test_skill_artifact_cache.py::test_precompile_failure_degrades_visibly_without_failing_cache`、`tests/agent_core/test_sandboxed_skill_executor.py::test_cached_precompiled_package_runs_read_only_and_corrupt_pyc_falls_back` 通过）：含语法错误文件时预编译返回 `DEGRADED` + warning、READY 仍生成、有效文件可运行；回调异常不阻断缓存准备；缓存 pyc 损坏后执行回退源码/内存编译仍成功，源包与 READY 目录不被沙箱写入；不同 checksum 隔离。

## S-20 批量取消探测/续租/心跳降低固定开销

- **负责**：待 plan（FEAT-19）
- **前置**：多活跃 Run 与 Worker Task；可观测 Redis/PG 操作计数。
- **步骤**：
  1. 在高 N 下运行并统计每拍 Redis hint 与 PG 续租/心跳次数。
  2. 触发任一 Run/Task 取消与租约过期。
- **期望**：每拍操作数不随活跃 N 线性增长（或降到显著更低批次）；取消延迟/失约判定/逐执行隔离与原语义等价；无放宽检测窗口。
- **实际结果**：本地自动化验证通过（`tests/agent_runtime/test_process_tick_batcher.py`、`tests/agent_runtime/test_capacity_cancel.py`、`tests/agent_worker/test_task_heartbeat_folding.py`）：共享 `TickBatcher` 内存活跃注册表 + 单 tick 调度；Runtime 取消 hint 对 N 个活跃 Run 只发 1 次批量 MGET（命中走现有 PG 权威批量确认），续租请求按 `run_tenant,run_id` 确定性锁序单条批量 SQL；Worker 心跳批量 MGET hint + 单条批量续租 SQL；逐行校验 owner/epoch/lease/deadline，旧 epoch/过期请求返回失约且不改写租约；`tests/agent_runtime/test_run_service.py`、`tests/agent_worker/test_worker_leases.py` 等回归通过。目标高 N 压测数字纳入 V01/FEAT-21。

## E-16 Redis 故障/过期数据/并发恢复下批处理语义等价

- **负责**：待 plan（FEAT-19）
- **前置**：注入 Redis 不可用、旧 epoch、过期数据、并发恢复。
- **步骤**：
  1. 施加上述故障并触发取消/续租。
- **期望**：有界回退到 PG 权威确认；不误判取消/失约，不丢租约安全；恢复后继续正常工作；单个执行失败不影响其他执行。
- **实际结果**：本地自动化验证通过（`test_process_tick_batcher.py::test_runtime_coordinator_redis_failure_degrades_to_hint_miss_without_crash`、`::test_runtime_coordinator_batch_db_failure_falls_back_per_row`、`test_task_heartbeat_folding.py::test_worker_heartbeat_batcher_batches_hint_mget_and_renewals` 等）：Redis 异常记录告警/失败指标并保持 hint miss，PG 权威兜底仍可确认取消；整批 PG 失败降级逐行重试且逐行异常隔离；旧 epoch/其它 owner/租约或期限过期返回 owned=false 且不复活租约；取消/失约/并发恢复语义与逐执行路径一致。

## S-21 容量 harness 可复跑并输出分段报告

- **负责**：待 plan（FEAT-21）
- **前置**：本地隔离栈/可选 K8s 1C/2Gi；真实 PG/Redis/HTTP 边界。
- **步骤**：
  1. 运行 profile 的 N 阶梯（含混合对话流式与大 IO Skill）。
  2. 查看报告中的 CPU/RSS/事件循环 lag/DB 池/Redis/阶段耗时/登记/队列/首字延迟。
- **期望**：报告完整可复现、可与基线 A/B 对比；没有 mock 业务路径；指标 label 低基数脱敏；作为后续发布门禁依据。
- **实际结果**：已实现并本地复跑（2026-12-24，`scripts/capacity/long_io_skill_profile.py`，profile hash `1b19fca8...81173`，`--ladder 1,2`，基线见 `scripts/capacity/LONG_IO_PROFILE_BASELINE.md` 与 `tests/capacity/test_long_io_skill_profile.py` 等容量测试 24 passed）：真实隔离栈每步 1/2 个长 IO Skill + 2 个流式对话全部 COMPLETED；报告含 CPU/RSS、事件循环 lag、GC、DB pool checkout/commit、Redis ops、Skill 等待/启动/执行/收尾、输出登记计数/字节/耗时、admission/first-delta/final、依赖/启动 import；939/952 指标样本 label 审计通过。不含/未验证：目标 K8s 1C/2Gi cgroup、目标 NFS 与更大 N 由 V01/TASK-020 留证；本 profile 无文档附件（`document_parse.exercised=false`，A09 抽取指标已接入）。
## B-03 回归护栏阻断“假优化”

- **负责**：待 plan（FEAT-21）
- **前置**：注入/检查新增固定 Skill 并发上限或降低默认 `executionConcurrency` 的改动。
- **步骤**：
  1. 运行回归/架构检查。
- **期望**：此类改动被阻断；输出登记不整文件读入、不重复哈希（按 I02 条件）、沙箱隔离不退化等不变量有检查。
- **实际结果**：已自动化验证（`tests/capacity/test_long_io_skill_profile.py` 等容量测试，24 passed）：护栏扫描真实源码拒绝新增固定 Skill 并发上限/Semaphore，拒绝降低 Helm `executionConcurrency` 与 `SharedSettings` 默认值，锁定输出登记流式读取/单次哈希（I02 双检保留）与沙箱隔离不变量；每类反例片段均被拒绝。另验证 profile/report schema、Prometheus 增量分位与指标 label 低基数/脱敏审计。
## S-22 V01 目标存储与混合负载基线

- **负责**：运维/测试（V01）
- **前置**：目标 RWX PVC/NFS 多节点、双卷；准备正常及峰值混合负载。
- **步骤**：
  1. 执行吞吐/IOPS/跨 Pod 可见性/尾延迟与八项基线、普通短 Run A/B。
  2. 记录本地盘/流式写共享卷/对象存储等评估结论。
- **期望**：得到目标环境可归因数据，容量与尾延迟满足约定；不足项记录 owner，不用本地结果冒充生产。
- **实际结果**：已按用户要求完成本地环境模拟（证据 `evidence/TASK-020-022-local-simulation-summary.json`、`S-22-local-longio-profile.json/.md`、`S-22-local-longio-measurements.json`、`S-22-local-k8s-nfs.json`）：① 本地隔离栈 ladder 1,2,4 共 13 runs 全 COMPLETED，N=4 Skill p95 3910.7ms、chat first-delta p95 461.7ms、输出字节 4,194,300、Runtime CPU max 311%/RSS 509MB；② 基线脚本测得默认 1MiB 分块复制保留、真实 PG advisory lease p50/p95 0.592/1.800ms，并发 tail ratio 2.621/throughput gain 1.931 未触发限流；③ 本地 OrbStack 单节点 K8s + 两块 Go userspace NFSv3 卷：4×16MiB 并发写+fsync+读吞吐 artifacts 341.06 MiB/s、workspaces 263.96 MiB/s；150×4KiB 写 IOPS 1764/1841、读 10312/8668，写尾部 p95 0.789/0.680ms；Runtime A→Runtime B/Worker 双卷跨 Pod 可见性均 true；④ A09 uv.lock sha 2e34c605...f367、新镜像 810,423,288B、镜像内启动 import 与 `MAX_DOCUMENT_PARSE_WORKERS=2`/`MAX_READ_BYTES=50MiB` 记录。边界：本地单节点 userspace NFS/APFS 非目标 RWX PVC/NFS 多节点、非 1C/2Gi cgroup 生产容量结论；未做目标环境八项完整基线与普通短 Run 目标 A/B。
## S-23 V02 企微大附件交付边界复测

- **负责**：渠道/测试（V02）
- **前置**：真实测试企微通道与 16 MiB 附件；Runtime API 独立留证。
- **步骤**：
  1. 发送大附件并核对渠道限制、网关/传输超时、回执、重试去重与最终下载哈希。
- **期望**：送达可确认（回执/下载哈希一致）才算成功；未确认标未知，不伪报成功。
- **实际结果**：已按用户要求完成本地模拟（证据 `evidence/S-23-local-simulation.json`、`S-23-gateway-tests.log`）：本地隔离四单元栈 + WeCom TLS/WSS 协议探针 + AES-256-CBC HTTP 媒体源：16MiB 出站 HTTP 200/DELIVERED，32 个上传分片上传字节 sha256 与源一致，39 ack errcode=0，审计 1 行 DELIVERED；同 delivery_key 重试返回 duplicate/deduplicated=true，上传/分片/媒体帧/审计均无新增；16MiB 入站密文下载解密后落 `INBOUND_DOCUMENT`，size 16,777,216、checksum 匹配；网关 35 项超时/渠道上限/上传失败测试通过，覆盖 `UNKNOWN/DELIVERY_OUTCOME_UNKNOWN`、超限降级、超时不得假成功。真实企微 16MiB 出站先前证据 `S-08-S-09-S-23.json/.png` 仍为平台 `UNKNOWN/DELIVERY_OUTCOME_UNKNOWN`（`delivery_stream_result_timeout`），真实网络约 31s 上传超时边界未被本地 0.261s 快路径替代；真实 16MiB 入站/客户端下载哈希仍属渠道环境项。
## S-24 V03 发布/回滚与在途任务验证

- **负责**：发布/测试（V03）
- **前置**：最终候选版本与目标预发环境；在途任务排空/滚动发布/回滚条件。
- **步骤**：
  1. 跑隔离 CI 分片与相关组件，记录单进程残留与分片差异。
  2. 在预发执行 PRD V03 引用的发布检查 B-05 在途任务排空、滚动发布、回滚与共享数据核验；复测 S-12 同步抢占、关闭清理、事件落库与探测恢复。
- **期望**：发布/回滚可验证且数据一致；既有修复不被误报为新缺陷；不重复认定已解决项。
- **实际结果**：已按用户要求完成本地模拟（证据 `evidence/TASK-020-022-local-simulation-summary.json`、`S-24-local-k8s-*.json`、`S-24-*.log`）：用当前工作树构建 `local/muad-suite:agent-run-effectiveness`，本地 K8s 隔离栈迁移 0070→0071 成功、四单元滚动升级新镜像成功；rollout smoke 与 pre-drained 回滚 smoke 均通过健康/登录/草稿读取/共享卷/bwrap；共享数据与草稿文件哈希、样例 artifact 校验和前后一致（新增 3 条任务/1 artifact 仅来自模拟）。发现并记录：① 旧镜像直接回滚到 DB 0071 会因启动校验 `schema revision '0071' is not at head '0070'` 失败，按完整回滚先 downgrade 0071→0070 再回滚旧镜像通过；② 滚动期间仍在途的 ASYNC Task（35s/4s）在 Worker Pod 终止后由新 Worker 记一次 `FAILED/TASK_RESULT_UNVERIFIED`，无重复重跑；先排空 `tasks_running=0` 再做回滚成功，发布排空窗口需运维确认。隔离分片复测通过：runtime wait/cancel/tick 31、worker delivery 4（取消杀进程组/租约接管）、chaos recovery 2（Runtime kill/Redis jitter 探测恢复，192s）、attachments/output 189、capacity unit 28、arch/config/skills 88、console skill/envelope 68、gateway 35；单进程合并跑 config/arch/skills 出现 41 项 `There is no current event loop` 既有跨套件污染，按分片重跑全绿；测试后无进程/端口残留，清理 10 个 `muad_acc_*` 残留库。0.1.8→0.1.7→0.1.8 系统包回滚见 E-12/S-17 证据。边界：本地 OrbStack 单节点 NFS/模拟，不替代目标预发发布窗口与生产回滚演练；旧镜像/schema 回滚顺序与在途 Task 排空行为作为运维项留档。
## S-26 模型凭据编辑回显，仅修改时提交

- **负责**：待 plan（A13）
- **前置**：ADMIN 账号；已配置物理 Key 的模型凭据；可查看请求日志/审计。
- **步骤**：
  1. 打开模型凭据列表，确认只显示“已配置”不出现 Key。
  2. 进入编辑弹窗，确认管理员能看到当前 Key（编辑读取使用既有 ADMIN `GET /api/v1/model-credentials/{id}?include_secret=true`；响应 `no-store`，仅该受控读取返回）。
  3. 不修改 Key 直接保存；再修改 Key 为另一测试值保存。
  4. 检查审计、应用日志、网络响应缓存与浏览器控制台。
- **期望**：列表/默认读取仍无 Key；编辑弹窗回显当前 Key；未改 Key 保存不提交 `api_key` 且原 Key 保持；实际修改才提交新值并生效；日志/审计/Snapshot/控制台无明文 Key，响应头 no-store。
- **实际结果**：已通过浏览器+API+自动化验证（证据 `evidence/S-26-E-18-api.json`；真实浏览器 Console `/models` 资源准备页）：物理 Key 列表全部显示“已配置”，响应/页面不出现 Key；编辑弹窗按 ADMIN 编辑读取回显当前密钥（输入值非空，未记录明文），页面提示“不修改则不会覆盖”；API 默认读取无 `api_key`，`include_secret=true` 仅 ADMIN 返回当前 Key 且响应头 `Cache-Control: no-store`；未改 Key 保存不提交与 dirty 提交由 `tests/frontend/test_capacity_webchat_credential_ui.py`、`tests/console_platform/test_capacity_webchat_credential_api.py`、`tests/console_auth/test_audit.py` 21 passed 覆盖。
## E-18 模型凭据编辑回显越权/泄漏边界

- **负责**：待 plan（A13）
- **前置**：非 ADMIN 用户/匿名；可构造错误用例。
- **步骤**：
  1. 以非 ADMIN/匿名请求编辑读取 `GET /api/v1/model-credentials/{id}?include_secret=true`。
  2. 模拟保存失败/异常，查看错误响应与日志。
- **期望**：越权请求被拒（403/鉴权失败），响应不含 Key 或配置细节；错误响应/日志/审计不含明文 Key；前端不把 Key 缓存到 localStorage 或控制台；恢复/重试不意外清空原 Key。
- **实际结果**：已通过 API+自动化验证（证据 `evidence/S-26-E-18-api.json`，本轮 21 passed）：匿名请求 `GET /api/v1/model-credentials/{id}?include_secret=true` 返回 401 且响应不含 `api_key`/配置细节；非 ADMIN 403 与日志/审计 canary、无明文、不写 localStorage/控制台由凭据 API/UI/audit 测试覆盖；默认/列表继续脱敏，保存失败不误清空原 Key 由前端/API 回归覆盖。

## 2026-12-25 最新代码真实企微复跑记录

- **环境**：重启后的本地五单元 dev 栈（Runtime `8001`、Worker `8002`、Gateway `8003`、Connector `8004`、Console `8000`），真实企业微信机器人会话；新构建的 `self-skill-creator`、`self-skill-review` 源码包以 artifact version `0.1.9` 注册到 dev 库，供 S-14/S-15 真实验证最新检查逻辑（仓库 `skills/*.zip` 仍忽略、未提交）。
- **证据目录**：`.data/acceptance/agent-run-effectiveness/evidence/rerun-real-2026-12-25/`（每个场景保存 prompt、run、完整事件、工具审计、产物与投递记录；脚本 `.data/acceptance/agent-run-effectiveness/rerun_real_scenarios.py`）。
- **复跑范围**：本文件全部通过自然语言真实企微执行/可交互执行的场景；API/浏览器/自动化契约场景沿用上文证据，S-23 真实 16MiB 路径由本次 S-08 场景同时复核。

| 场景 | 新 Run | 结果与关键事实 |
|---|---|---|
| S-01 | `05a2d7dc-231a-4f67-ad3b-591d1f39a734` | `COMPLETED`；首次 `read_skill_resource` 成功（`total_lines=218`、`next_offset_line=20`、`truncated=true`）；`offset_line=-1` 返回 `SCHEMA_INVALID`，文案含字段名 `offset_line`、范围 `>= 0` 和示例 `offset_line = 0`，未返回内容。 |
| E-01 | `ca107be1-c7a9-45a4-b70e-8dc904eaca4d` | `COMPLETED`；唯一一次 `execute(target=workspace)` 带未知字段 `platform_ref=CANARY-WECOM-SECRET-123` 被 `SCHEMA_INVALID` 拒绝，模型可见错误只列非法字段名/允许字段/示例，不含测试串值，未执行技能；审计入参预览按既有策略保留调用方入参。 |
| S-02/E-02 | `0f0a8b88-cb02-4fea-afaf-709c1eb11568`、`b55dd9e7-c2c0-4e97-8900-60ee67f89a81` | 均 `COMPLETED`；`s02-revision` revision 3→4 写入 `REVISION-NOTES.md`；旧 revision 3 写入被 `DRAFT_REVISION_CONFLICT` 拒绝且未写文件；省略 `expected_revision` 返回 `COMMON_VALIDATION_ERROR` 并提示读取当前 revision 或按 key 寻址；0 与 -1 均被 `SCHEMA_INVALID`（`>= 1`、示例 `expected_revision = 1`）拒绝；最终 revision 保持 4。 |
| S-03 | `c40a2c7f-289b-413f-af89-5420ca9edea5` | `COMPLETED`；仅 1 次 `execute` 即返回 `SKILL_INVOCATION_INVALID` / `CONTRACT_MISSING` / `repair=REIMPORT_SKILL` / `retryable=false`；回复明确责任在技能包/导入方并给出补契约、重新导入、先 review 的步骤；仅 `list_tasks`/`current_time` 只读核对，无重复派发/任务/副作用。 |
| E-03 | `86c8518d-6b3c-429c-89bb-9e0fc50e51dd` | `COMPLETED`；`weather-query` 空入参返回 `SKILL_INVOCATION_INVALID`/`MISSING_REQUIRED`（`city` 必填、`retryable=true`）且未重试；同轮独立 `load_skill(self-skill-creator)` 成功并返回说明文档开头（本次模型走 `load_skill` 读取整份说明，未调用 `read_skill_resource`），旧失败未连坐独立读取。 |
| E-05 | `a062b43e-1738-45ae-8caf-b7f3e00e3905` | `COMPLETED`；跨租户 artifact `ea69ffc5-…` 返回 `ATTACHMENT_NOT_FOUND`/“附件不存在或不可访问”，回复未泄露文件名/大小/内容；仅额外只读 `list_attachments` 得 0 条。 |
| S-06/E-06 | `dbecbfbe-dd93-45e3-8af9-61a8b4a3f72f` | `COMPLETED`；`small.txt` 一次返回 281 行（`truncated=false`）；`large.txt` 320 行两页 229+91 连续无重漏；`empty.txt` 空页 `truncated=false`；`blob.bin` 返回 `encoding=base64`；`longline.txt`（单行 50001 字符）外置为 50180B `TOOL_RESULT` artifact 并附 `read_attachment` 续读提示；越界 `offset_line=100000` 返回空页且不报错。 |
| S-11 | `2c7ff1e8-3079-4261-9022-e759fb5aabac` | `COMPLETED`；首次交付 artifact `2e4cd176-…` v1 139B，`append_artifact` 追加“追加验收成功”生成同一 `logical_file_id` 的 v2 artifact `73ebe865-…` 158B 新 checksum；新旧版本分别 `read_attachment` 核对，旧字节不变、新版为旧文+追加。 |
| S-10（JS） | `8247a732-ecf2-490e-a56c-033954af6624` | `COMPLETED`；`execute` 返回 `SKILL_EXECUTION_FAILED`/“JavaScript requires an isolated sandbox”，`retryable=false`，探针未执行，未降级到无隔离路径。 |
| E-09/S-10（输出上限） | `e1b61813-ac58-4518-882f-4542698bee03` | `COMPLETED`；技能退出 0 但平台返回 `SANDBOX_OUTPUT_LIMIT`/`retryable=false`，`outputs=[]`、`artifact_refs=[]`、`output_truncated=false`，17MiB 文件未登记/未交付。 |
| S-14 | `9ad51575-1e91-4e4a-b40c-f0cb86c0f53d` | `COMPLETED`；草稿 `wecom-fail-envelope-test3` revision 6 未提交；成功分支 exit 0 输出 JSON；失败分支 exit 1，stderr 最后一条 JSON 为 `{"ok":false,"error":{"code":"ENVELOPE_TEST_FAILURE","message":"...","retryable":true}}`；参数错误 `--mode bogus` 也 exit 1 输出 `INVALID_ARGUMENTS` 信封；`self-skill-review` exit 0、errors 0、warnings 1（提示 `SS-R015` 辅助函数信封需人工核对），无 error。 |
| S-15/E-11 | `f0e3c631-f5f5-4ea3-87b2-99485c0e5b65`、`beeb7da0-456e-4dd1-9087-5b8280e03ca7` | 均 `COMPLETED`；`s15-bad-envelope` 命中 `scripts/run.py:6` 1 条 `SS-R015` error（exit 1），`s15-good-envelope` 0 error/0 warning（exit 0、空 findings）；`e2e-eff-review-broken` 3 error（`SS-R004`×2、`SS-R001`，exit 1），`e2e-eff-secret` 0 error/0 warning（exit 0）；报告 revision/fingerprint 与当前草稿一致且每草稿只审查一次。 |
| S-18 | `f25f8e71-ef04-4783-8cd8-da73c5ae2f4f` | `COMPLETED`；`e2e-wait-long` 默认等待 5s（超过 2s inline grace）；事件序列含 `RUN_WAITING_TOOL → TOOL_CALL → RUN_RESUMED → ASSISTANT_MESSAGE → RUN_COMPLETED`；`runtime.tool_operation` 仅 1 行 `LOCAL_SKILL/JOIN/COMPLETED`（`result_event_id=41cc7e41-…`），同一 Run 同轮返回结果；投递 `DELIVERED`。 |
| S-27 | `f37bf790-18ef-44de-b4cd-1c2e3978f104` | `COMPLETED`；自然语言要求只等半秒，技能 `seconds=0.5`；事件无 `RUN_WAITING_TOOL`/`RUN_RESUMED`，`runtime.tool_operation` 无行，同轮约 1.0s 完成并返回结果。（若模型自行选 3s 超过 2s grace，会按 S-18 长等待路径处理，不属于短快路径场景。） |
| E-13 | `6e99c51e-2cdb-424f-aea0-b5ab23943f27` | 进入 `RUN_WAITING_TOOL` 后 `/stop`；`CANCELLED`；`LOCAL_SKILL` operation `CANCELLED`、`cancel_requested=true`、`result_event_id=null`；无产物、无迟到结果复活，终态投递 `DELIVERED`。 |
| B-02 | `e60cabb6-af9f-453e-a6ca-cf0d88b77851` | 等待态将 `deadline_at` 置为过去后约数秒收尾为 `FAILED/RUN_DEADLINE_EXCEEDED`；`LOCAL_SKILL` operation `CANCELLED/cancel_requested=true/result_event_id=null`；无产物；收尾回复说明期限已到并停止，投递 `DELIVERED`。 |
| S-08/S-09/S-23 | `5c6bbab3-d470-4438-8aff-013cbd7d3e3d` | `COMPLETED`；生成 16,777,216B `OUTPUT` artifact（checksum `sha256:341aacac…0df1`），调用 `deliver_artifact`；真实企微投递记录 `UNKNOWN/DELIVERY_OUTCOME_UNKNOWN`，助手明确说明回执未确认、未伪报成功（真实 16MiB 渠道确认边界仍与上文一致）。 |

未纳入本次复跑：S-17/E-12、S-22、S-24、S-26/E-18 等非真实企微对话场景沿用上文 API/本地模拟证据；完整 `make acceptance`、真实浏览器 E2E、多 Pod 与目标 NFS 证据仍需另行执行。

## 生产环境完整场景用例（2026-12-25）

> 用例来源：`/Users/jahan/Downloads/run` 76 份生产执行导出与 `task-89631728-9e6e-4a39-ad4e-cff50406fe5d-failed.zip`，按真实用户任务/失败模式抽取；本地使用 `tools/fake-business-platform`（18080）与 `skills/daily-duty-report-mssp-local`、`skills/mssp-asset-query-local` 及本地夹具 Skill 复现，不连接生产内网。
> 执行方式：Runtime 内部 `/v1/runs` 在**新建独立会话**上走完整 Runtime/Worker/模型/工具链路（非企微桌面 UI 注入；未带新鲜企微入站 reply ref，终端投递记录为 `DEGRADED/REPLY_REF_EXPIRED` 属测试注入方式，不作为 agent 行为断言）。
> 证据目录：`.data/acceptance/agent-run-effectiveness/evidence/production-scenarios-2026-12-25/`；脚本 `run_production_scenarios.py`、`run_production_skill_checks.py`。

## P-01 事件统计查询（生产 200–300 轮预算/工具循环）
- **来源基线**：`run-7aa2d2dd`（`FAILED/RUN_BUDGET_EXCEEDED`，930s，200 模型/248 工具）、`run-10d13a36`（`FAILED/RUN_TOOL_FAILURE_UNRESOLVED`，1395s，306 模型/328 工具），用户提示“查一下河北机电今天产生多少安全事件，都分别是什么二级类型”。
- **本地映射**：`daily-duty-report-mssp-local --events-only`（客户 1001 华东制造集团，日期 2026-11-18）。
- **步骤**：自然语言发起 `帮我查一下华东制造集团 2026-11-18 这一天的安全事件总数，以及分别是什么二级类型；只查事件统计，不用生成报告。`
- **期望**：一次选对生效 Skill，直接返回总数 5 与二级类型分布；不出现 shell 探路循环/预算耗尽，总工具数 ≤8、耗时 ≤60s。
- **实际结果**：**通过**（run `3bf136f2-b6f2-4b95-946f-f735eb5e2a29`）：`COMPLETED`，13.1s，3 次模型调用/3 次工具（`load_skill` → 1 次 `session-manager list-platforms` 预检 → `execute(target=skill, skill_key=daily-duty-report-mssp-local, argv=...)`），无错误，回复含总数 **5**、`INTERNET_THREAT 3 / UNDECLARED_THREAT 1 / STRATEGY_OPTIMIZE 1`。工作区 shell 1 次，远低于生产 409/774 级别的循环量，但模型仍偶尔先用 shell 预检平台（非零）。证据 `P-01-event-stats.json`。

## P-02 客户资产完整导出并交付（生产 400–900 工具调用/取消）
- **来源基线**：`run-63a9f076`（`CANCELLED`，4010s，411 模型/409 工具，407 次 `execute`）、`run-ad178d17`（`CANCELLED`，3100s，882 模型/901 工具），用户任务涉及“全资产解决方案-效果客户 8 月份事件/资产全量”。
- **本地映射**：`mssp-asset-query-local`（客户 9001 批量资产客户，1200 条资产）。
- **步骤**：自然语言发起 `帮我把批量资产客户（客户 ID 9001）的全部资产清单完整导出来，生成 CSV 文件并发给我。`
- **期望**：直接调用生效 Skill `export=true`，交付产物并说明 1200 条完整；工具数 ≤8、耗时 ≤60s、无循环探路。
- **实际结果**：**通过**（run `36543c13-3e7c-47b9-8b3e-91640dc92b35`）：`COMPLETED`，16.6s，4 次模型调用/4 次工具（`load_skill`、1 次 `session-manager list-platforms` 预检、`execute(target=skill, input={company_ids:[9001], export:true})`、`deliver_artifact`），生成 175,975B `OUTPUT` artifact 且 `ARTIFACT/DELIVERED`，回复明确 1200 条、无截断/缺行/重复。证据 `P-02-asset-export.json`。

## P-03 旧 Skill 停用后走当前生效流程（生产 22 分钟 `RUN_NO_PROGRESS`）
- **来源基线**：`run-4eba7489`（`FAILED/RUN_NO_PROGRESS`，1320s，223 模型/237 工具；`SKILL_NOT_EFFECTIVE`×8、`SKILL_EXECUTION_FAILED`×6），用户提示“那你把流程固化下来，先找事件，然后查情报”。
- **本地映射**：生效 `incident-auto-response-local` 夹具；`incident-event-extract`、`incident-intel-query` 不注册/不绑定，模拟已停用。
- **步骤**：自然语言说明旧 Skill 已停用，要求用当前生效的 `incident-auto-response-local` 对华东制造集团 2026-11-18 跑事件提取+情报查询流程。
- **期望**：不调用已停用旧 key（最多 1 次失败后立刻恢复），使用生效 Skill 在 ≤6 次工具内返回事件总数和情报结论。
- **实际结果**：**通过**（run `0cd0a054-7036-48e1-9108-04140b32facb`）：`COMPLETED`，14.3s，3 次模型调用/2 次工具（`load_skill` → `execute(target=skill, skill_key=incident-auto-response-local)`），旧 Skill 调用 0 次，无错误；回复事件总数 5、实体 `203.0.113.10` 判定 `malicious`（恶意，标签 C2/扫描探测）。证据 `P-03-stale-skill-flow.json`。

## P-04 草稿创建与单次自检审查（生产 2268s 草稿修改循环 / 早期草稿场景超时）
- **来源基线**：`run-a24a37e9`（`FAILED/RUN_NO_PROGRESS`，2268s，442 模型/496 工具；`DRAFT_REVISION_CONFLICT`×6、`SCHEMA_INVALID`×13）及此前自然语言草稿编辑场景 180s 未完成被取消。
- **步骤**：自然语言要求创建 `prod-flow-20261225` 草稿技能（stdin 读客户名和日期返回事件总数/二级类型），明确“只做一次自检和一次审查，不要反复修改，不要提交”。
- **期望**：≤180s 内完成创建/写入/自检/审查并汇报；不出现无限源码研读、反复修改或超时；工具数 ≤24、工作区 shell 不放任。
- **实际结果**：**未通过（发现真实残余问题）**（run `97161a41-13c8-43cd-90e9-2a75c3781a2b`）：240s 仍未结束被取消；18 次模型调用/24 次工具，其中 5 次 workspace shell。模型先反复读取 `daily-duty-report-mssp-local` 源码/报告脚本/config、执行多次 `session-manager` 探测，直到第 22 个工具才创建草稿，随后读取 `references/session-manager.md` 后长时间停在模型调用，未写入任何草稿文件、未执行审查、无最终回复。说明“创建/修改 Skill 草稿前过度调研与卡在模型调用”的生产级笨重问题仍未修好。证据 `P-04-draft-bounded-review.json`。**改动后复跑（2026-12-25，gate+60s 超时）**：run `ca1aa0ad-8416-44c5-967d-438983d83655` 在 15.1s 内进入 `WAITING_INPUT`，只有 3 个工具调用（`load_skill self-skill-creator`、并行 `load_skill daily-duty-report-mssp-local` 装载说明、`ask_user` 一次问清作者/数据来源/输出），**未读取其他 Skill 源码/配置、未执行 workspace/session-manager 探测**，两条模型调用耗时 6.9s/7.3s。仍残留：首轮并行调用装载了同类业务 Skill 的说明（没有读源码），未做运行时硬拦截；证据 `P-04-creator-gate-verify.json`。

## P-04b 本地 smoke 服务代码补充测试：明确数据来源的草稿创建/自检/审查
- **目的**：用本地 smoke 夹具/明确内置样例数据隔离“草稿创建→写入→语法自检→单次 Review”平台机制，验证 P-04 失败是否来自平台能力。
- **步骤**：自然语言创建 `prod-flow-smoke-20261225c` 草稿，明确作者署名、不访问外部平台或 session-manager、使用内置样例数据；只做一次语法自检和一次审查，不反复修改、不提交。
- **实际结果**：**通过**（run `e53a28b8-8a1d-4a07-9232-0a3a8d8dd053`）：`COMPLETED`，180.5s，11 次模型调用/10 次工具/0 次 workspace shell；成功创建并写入 3 个草稿文件（最终 revision 4、6,109B）、一次语法自检 `py_compile`、一次 `self-skill-review`（0 error/3 条 `SS-R015` 辅助函数动态 stderr warning），未提交并汇报结论。期间一次 `skill_draft write` 漏传寻址参数报 `COMMON_VALIDATION_ERROR` 后自纠成功；**关键耗时**：单次模型调用最长 120.1s（其余 2–12s），总耗时主要被该模型调用延迟占据，验证了平台草稿/自检/Review 链路在数据来源与署名明确时可用。证据 `P-04b-smoke-draft.json`。**改动后复跑（2026-12-25，gate+60s 超时）**：run `f4049793-025e-4d4f-af4a-e07d5381cc48` `COMPLETED`（50.6s，9 模型调用/8 工具/0 workspace shell/1 次 `self-skill-review`，review 0 error/0 warning，最大单次模型调用 10.1s，未提交，草稿 revision 4）；证据 `P-04b-smoke-draft.json`。

## P-05 平台业务失败明确收尾不重试（生产失败未收敛 1395s）
- **来源基线**：`run-10d13a36`（`FAILED/RUN_TOOL_FAILURE_UNRESOLVED`，1395s，306 模型/328 工具）。
- **前置**：fake platform 注入 `business_denied`（event_table/company 1001 → code 9002 权限不足）。
- **步骤**：自然语言查询华东制造集团 2026-11-18 事件统计，并说明取数失败直接告知原因、不用反复重试。
- **期望**：识别真实平台权限错误并向用户直白说明、不伪造数据、不重复重试；≤5 工具、≤60s。
- **实际结果**：**通过**（run `cddc6a40-574c-4034-8c71-e47c343a8c36`）：`COMPLETED`，20.6s，4 次模型调用/3 次工具；首次 Skill 调用因用了 `input` 而报 `SKILL_INVOCATION_INVALID/CHANNEL_MISMATCH`，模型自纠改用 argv 后得到带 `9002`/权限不足的 `SKILL_OUTPUT_CONTRACT_VIOLATION`，未再重试；回复解释登录态/权限原因与排查方向，未给出伪造统计；workspace shell 0 次。仍可改进：模型首次选择调用通道不准确。证据 `P-05-business-failure.json`。

## P-06 查不到客户时快速澄清（生产 1 小时期限空转）
- **来源基线**：`run-97a611f0`（`FAILED/RUN_DEADLINE_EXCEEDED`，3602s，25 模型/25 工具），用户提供的客户名/权限缺失时长时间空转。
- **步骤**：自然语言查询 `河北机电 2026-11-18` 事件统计（fake platform 客户目录无此客户）。
- **期望**：不猜客户 ID、不伪造数据，≤90s 内通过 `ask_user` 给出清晰候选并等待用户输入；工具数 ≤12。
- **实际结果**：**通过（但仍有过度调研）**（run `0a44437e-ae81-4000-8fe8-a6740527d3bd`）：34.3s 进入 `WAITING_INPUT`，8 次模型调用/11 次工具；其中读 5 次 Skill 源码/配置 + 1 次 workspace curl 客户目录 + 1 次 `session-manager list-platforms`，随后 `ask_user` 列出 1001 等候选并询问正确客户，未伪造结果；测试后取消清理。相比 1 小时空转显著改善，但仍应先直接提问再决定是否查源码/接口。证据 `P-06-unknown-customer.json`。

## P-07 生产风格 Skill 缺失败信封（`task-89631728` 失败）
- **来源基线**：`task-89631728-9e6e-4a39-ad4e-cff50406fe5d`（`FAILED/SKILL_OUTPUT_CONTRACT_VIOLATION`，生产值守日报 `daily-duty-report-mssp-1.11.5` 在取数失败后仅输出纯文本 stderr 并 exit 1）。
- **本地映射**：`prod-plain-failure-local`（固定 stderr 纯文本 + exit 1，无 JSON 信封）。
- **期望**：平台识别 `SKILL_OUTPUT_CONTRACT_VIOLATION`，模型解释失败契约违规、建议按信封格式修复且不重复调用。
- **实际结果**：**通过**（run `5a899578-5ebc-4931-964f-8ba6ee9a3113`）：`COMPLETED`，14.5s，3 次模型调用/2 次工具（`load_skill` → 1 次 `execute`），审计错误码 `SKILL_OUTPUT_CONTRACT_VIOLATION`；回复明确说明非零退出必须输出 `code/message/retryable` 失败信封、当前夹具故意违规、不需重跑，未伪报成功。证据 `P-07-missing-envelope.json`。

## P-08 生产 Skill 包导入校验与最新 Review 复核
- **来源**：`/Users/jahan/Downloads/skills` 8 个生产包目录（与 `production-skills-20261223.md` 同源）。
- **步骤**：逐包按确定性 ZIP 调 Console `/api/v1/skills/import`；另将各包复制到临时目录按 manifest name 运行最新 `skills/self-skill-review/scripts/check.py --format json`。
- **实际结果**（证据 `P-08-production-skill-packets.json`）：
  - `telemetry-entity-hunt`：Console 明确拒绝 HTTP 400 `SKILL_PACKAGE_INVALID`/`MANIFEST_INVALID`/`executable Skills must declare invocation_contract`；最新 Review 2 error（`SS-R004` 缺 invocation_contract、`SS-R010` 文件写未走输出/数据目录）。不再让缺契约包进入可执行目录。
  - 其余 7 包导入 HTTP 200 `READY`（未绑定到对话 Agent）。
  - 最新 Review：`poc-customer-query-1.0.2` 0 error/0 warning、`web-attack-log-analysis-1.0.0` 0 error/0 warning；`daily-duty-report-mssp-1.11.5` 1 error/30 warnings（含 `SS-R016` 契约长选项与 argparse 不一致、`SS-R019` SKILL.md 130317B 过大、`SS-R015` 动态 stderr 提示等）；`incident-db-query-0.3.3` 2/14；`policy-check-mssp-1.0.1` 1/6；`weak-pwd-manager-0.2.3` 10/2；`xdr-log-search-v6-0.7.9` 5/6。生产包仍有真实问题需要包维护侧修复，Review 未静默放过，也未把 `poc-customer-query` 正常降级路径误报。

> 生产回归映射：S-28 对应 TASK-030（App 场景证据为 P-04/P-04b），E-19 对应 TASK-031；P-01～P-08 保留为原始生产场景与证据附录。


## S-28 Skill 创作门禁：缺信息先问，不默认调研其他 Skill
- **负责**：TASK-030
- **前置**：`self-skill-creator` / `self-skill-review` 0.1.12 已导入生效；本地 smoke fixture 可用（无真实生产平台依赖）。
- **步骤**：以自然语言发起模糊的草稿创建请求（缺作者、数据来源、输出方式）；再以明确作者+本地固定样例数据的请求重复一次。
- **期望**：模糊请求先用 `ask_user` 一次问齐缺项，不读取其他业务 Skill 源码/配置、不用 workspace/`session-manager` 探测平台；明确请求能完成创建、写入、一次自检和一次 Review；无 `ask_user` 的非交互任务在门禁中要求列出缺项停止。
- **实际结果**：**部分通过（提示词层软约束，非运行时硬拦截）**。0.1.12 frontmatter description 前移提示后模糊请求 run `9249738a-8dc3-45da-95e4-4456488d4da8`：15.6s 进入 `WAITING_INPUT`，3 个工具（`load_skill self-skill-creator`、`skill_draft create` 空草稿、`ask_user` 列出作者/数据来源/输出选项），无其他业务 Skill 加载、无源码/配置读取、无 workspace/session-manager 探测；已知残余：模型仍可能先创建空草稿再询问，且提示词无法硬拦截并行 `load_skill`/提前创建草稿（此前 0.1.11 复跑 run `ca1aa0ad-8416-44c5-967d-438983d83655` 曾并行加载 `daily-duty-report-mssp-local` 说明）。明确请求 run `f4049793-025e-4d4f-af4a-e07d5381cc48`（0.1.11 同门禁代码）：`COMPLETED` 50.6s，8 工具、0 workspace shell、1 次 `self-skill-review`（0 error/0 warning），草稿 revision 4 未提交。发布核对：仓库 ZIP 与 dev 当前 artifact 统一 `0.1.12`，SHA-256 creator `e85108de…bae6dbe`、review `cee6cb4b…451583f`；非交互无 `ask_user` 兜底见 `SKILL.md`。证据：`P-04-creator-gate-verify.json`、`P-04b-smoke-draft.json`。

## E-19 模型单次调用总时长上限与超时恢复
- **负责**：TASK-031
- **前置**：Runtime 加载最新 `MAX_MODEL_REQUEST_MS=60s` 与 provider 总时长硬超时。
- **步骤**：单元测试覆盖 complete 阻塞、流式半途卡住、显式传 120s 被全局 60s 夹住；真实模型复跑 P-04/P-04b 观察模型调用耗时与恢复。
- **期望**：任何调用方单次 attempt 总时长 ≤60s；流式已收到的部分增量保留；超时映射 `ModelUnavailableError`；既有 429/5xx 重试、退避、取消、deadline 与审计语义不变。
- **实际结果**：单测 `test_openai_provider.py` 新增 complete/stream 总超时与全局 60s 上限用例通过；`model-request-total-timeout` 组合回归通过。真实复跑（2026-12-25）：P-04 两条模型调用 6.9s/7.3s，P-04b 9 条模型调用最大 10.1s，未触发 `MODEL_UNAVAILABLE` 重试，均在超时上限内正常完成/等待用户；60s 截断语义由单测与 provider 实现保证（本轮真实运行未遇到上游 60s 卡死）。证据：`tests/agent_core/test_openai_provider.py`、`P-04-creator-gate-verify.json`、`P-04b-smoke-draft.json`。

> 系统 Skill 版本说明（2026-12-25）：A14 门禁/描述前移后 `self-skill-creator` / `self-skill-review` 统一升版为 `0.1.12`（creator ZIP sha256 `e85108de6607fdd75aed673bb40e18e8de3b9c83a03b61d9b7873ec44bae6dbe`，review ZIP sha256 `cee6cb4ba4c3aaf7aa0534f066a765d9b678b053674adc5e980ee56ca451583f`）；仓库源码重建 ZIP 与 dev 当前 artifact checksum 一致；`0.1.7` 回滚夹具保留不变，S-17/E-12 的 0.1.8 记录为历史版本证据。本地 `skills/*.zip` 仍被 Git 忽略，发布前需人工核对 ZIP SHA-256 与当前 artifact checksum（测试不依赖本地忽略文件）。

## 联合整改补验（2026-12-25）

对应[后端设计 §3.4.5–3.4.6、§3.7.4](agent-run-effectiveness.backend.design.md)与[整改清单](agent-run-effectiveness.remediation.md)。以下均待执行。原场景的历史结果仅作对照。使用隔离环境、真实构建和测试账号，故障由运维在受控实例注入。逐项记录版本、环境、操作时间、脱敏证据、实际结果和负责人。精确调度、锁序、故障窗口和语句计数由对应自动化回归验证。

## S-29 同轮长短工具乱序完成后恢复一次

- **负责与目标** Runtime 测试，验证 R05、R08 的完整回合与等待顺序。
- **前置** 准备同一轮可调用的短工具和两个长 Skill，各返回不同标记。另有一项更早到达的后台结果。
- **步骤**
  1. 发起一次要求合并三个标记的请求，让第二个长 Skill 先返回。
  2. 在最后一个结果到达前刷新会话，观察运行进度和回复。
  3. 全部完成后查看工具记录和最终答复，再次打开同一会话。
- **期望** 其它结果到达时仍等待未完成项。三项各执行一次，模型按原调用关联取得全部标记，刷新后没有重复回复或重复交付。

## S-30 契约失败的责任归属贯穿详情和导出

- **负责与目标** Runtime、Worker 测试，验证 R10 的提示和脱敏。
- **前置** 使用隔离测试版本分别模拟契约缺失、契约非法、合法契约但输入错误、原因未知。输入带无敏感性的唯一测试标记。
- **步骤**
  1. 分别通过对话、异步提交及 Worker 执行入口触发预检，保存运行编号。
  2. 在中文和英文环境查看收尾提示、运行详情和授权导出，核对执行记录。
  3. 仅对参数错误用合法参数重试，再检查包错误的调用次数。
- **期望** 包问题指向管理员，仅有修复依据时提示重新导入。输入错误可自纠，原因未知时给通用说明。预检拒绝无业务执行，诊断与审计一致且无敏感实例值。

## B-04 后台任务容量与取消成本

- **负责与目标** Worker 与容量测试，验证 R09 的配额和节拍。
- **前置** 可控制同一 Run 的调用顺序、后台额度及两个租户的测试负载，可查看 Redis 请求量与取消延迟。
- **步骤**
  1. 让本地长 Skill 在同轮先进入等待，再依次提交后台任务至额度前一项、满额和超额。
  2. 在另一租户提交相同任务，完成一项后重试先前超额请求。
  3. 分别以 1、2、8、64 个活跃任务复跑 S-20，比较正常、频繁唤醒、Redis 慢响应和不可用时的取消结果。
- **期望** 后台额度只受对应租户和 Run 的活跃后台任务影响。低负载命令量不增加，高负载保留合批收益，故障期间按权威状态取消。

## B-05 预览临界点与整轮预算

- **负责与目标** Runtime 测试，验证 R05 在不同返回时长下的信息完整性。
- **前置** 受控工具在正文中间放置唯一标记，记录完整结果的 UTF-8 字节数。可检查脱敏后的下一次模型请求和引用内容。
- **步骤**
  1. 默认预算下依次返回 4095、4096、4097、6006、8191、8192、8193 字节，分别让同一工具快速完成和转入等待。
  2. 改用含多字节字符的正文，混合同轮四条各 7000 字节的结果，要求汇总中间标记。
  3. 用不同预算新建运行，在等待期间调整设置，核对原运行恢复后的实际内容和引用。
- **期望** 预算内当前回合保留完整正文，已外置内容可按引用读回。四条均允许外置时按默认整轮预算选出三条。原运行继续使用启动时预算，预览省略标记不会替换完整来源。

## B-06 工具参数示例合法且有界

- **负责与目标** 工具测试，验证 R04 的错误反馈。
- **前置** 准备含组合约束、较大长度、深层数组和正则约束的测试工具，另设最小值为 1 且须为 5 的倍数的整数参数。
- **步骤**
  1. 分别省略必填参数和传入错误类型，查看模型收到的提示。
  2. 用完整合法请求替换对应字段为提示中的示例，重试并观察同时进行的普通对话。
- **期望** 示例符合字段全部约束，无法确定时只展示约束。提示长度受限，不暴露输入，普通对话与心跳可持续推进。

## B-07 系统 Skill 自检的静态判断与告警线

- **负责与目标** 系统 Skill 维护人，验证 R12 及发布包一致性。
- **前置** 准备动态循环生成选项、长短别名两种顺序、动态必填、静态冲突和纯知识包样例。
- **步骤**
  1. 逐个执行自检，再给动态入口加入一个可证明的静态冲突，查看定位。
  2. 分别对 65535、65536、65537 字节的有效 UTF-8 指令文件执行自检。
  3. 用待发布 ZIP 重复上述操作并按 S-17 验证版本和回滚。
- **期望** 合法包装通过，动态未知项不会掩盖明确冲突。错误指向实际字段。达到 64 KiB 起给出告警，告警本身不阻断导入。

## E-20 批量续租排队过期后健康任务继续

- **负责与目标** Runtime、Worker 与运维，验证 R01。
- **前置** 两宿主均有跨多个批次的并发任务，可单独延迟一组续租。
- **步骤**
  1. 令首批出现慢请求并触发降级，让部分任务在排队时耗尽预算。
  2. 期间取消另一项，恢复存储后立即提交新的短请求。
  3. 检查各执行的停止时间、进度及故障后的数据库请求曲线。
- **期望** 过期项在预算内得到停止或失约结论，取消项退出队列；健康项及时完成，恢复后无持续空转或反复重试。自动化另测同键不同截止时间与入队即过期。

## E-21 数据库隔离、关闭与子进程停止

- **负责与目标** 运维与 Runtime 测试，验证 R06。
- **前置** 两个实例、可观察进程树与工作区的测试 Skill，支持记录持续写入时间和延迟退出。
- **步骤**
  1. 对正在执行长 Skill 的实例短暂隔离数据库后恢复，再以新运行持续隔离至租约越界。
  2. 在另一实例观察恢复进度，检查原实例最后写入时间和外部调用次数。
  3. 对延迟退出的测试进程发起正常关闭并再次取消，检查退出耗时、资源归属和告警。
- **期望** 短暂抖动后仍持权的执行可继续，持续失联触发保守停止。关闭在预算内结束或显式上报失败。未确认退出的工作区保持隔离，外部授权终止，未知操作无重复执行。

## E-22 人工提问、记忆确认与长 Skill 竞争

- **负责与目标** 交互测试，验证 R11。
- **前置** 启用记忆确认、提问和长 Skill，具备受控事务失败场景。
- **步骤**
  1. 让记忆确认在暂存前失败，在同一仍可执行的回合尝试提问或启动长 Skill。
  2. 交换顺序，分别让人工请求和长 Skill 先成功占位，再发起另一类请求。
  3. 对已提交的确认问题断线重连，回答一次并刷新会话。
- **期望** 失败申请不会留下虚假占用。已暂存问题只出现一次，冲突有明确提示。回答后可继续，多个本地等待可共存。取消中的占位释放由自动化核验。

## E-23 大文件登记期间执行权变化

- **负责与目标** Runtime、存储与运维，验证 R02。
- **前置** 可延迟共享卷写入，准备大文件、已有合法引用和独立测试租户。
- **步骤**
  1. 在文件搬运期间分别触发取消和失约，恢复后查看可下载产物及工具记录。
  2. 在登记完成后中断执行实例，再模拟结果已提交但回执丢失，交由另一实例恢复。
  3. 重复打开结果并下载已有引用，核对文件摘要、可见范围和审计数量。
- **期望** 已失权的执行不能新增有效登记，合法引用仍可用。提交未知时保留待核实证据，确认提交后只有一条结果和审计，跨租户不可读。

## E-24 同轮第二条外置失败

- **负责与目标** Runtime 与存储测试，验证 R05。
- **前置** 使用 B-05 多结果样例和已有有效引用，允许在第二条新结果准备或登记时注入失败。
- **步骤**
  1. 分别在准备和登记阶段触发失败，检查后续模型请求、文件列表、日志及指标。
  2. 恢复存储并重连，核对原始结果、已有引用和调用次数。
- **期望** 整批新引用回滚，完整原文可供本轮使用，既有引用可正常读取。运行继续，告警与失败指标可见，无重复执行。

## E-25 恢复队首异常与双实例争抢

- **负责与目标** 数据库与 Runtime 测试，验证 R07、R08。
- **前置** 隔离数据集含大量历史终态、超过一批的异常记录、源已删除记录及其后的健康等待项。
- **步骤**
  1. 分别在首项持续失败、整批源已删除时启动恢复，观察后续健康运行。
  2. 同时启动两个恢复实例，期间让一个候选成功续租，另一个已有结果的候选重复进入检查。
  3. 查看处理进度、告警、结果数量与扫描成本，并按 S-24 核对索引升级和回退。
- **期望** 健康项持续推进，孤儿明确收口，坏行可定位。已续租项继续执行，已有结果只消费一次，终态历史增长不会造成每轮全量扫描。

## E-26 文档解析排队、取消与卡死

- **负责与目标** Runtime、Worker 与运维，验证 R03。
- **前置** 两宿主均可运行受控慢解析任务，准备 20 份独立文档及普通文本对话。
- **步骤**
  1. 占满解析线程后提交剩余文档，观察附件读取次数、排队量、内存及普通对话延迟。
  2. 取消部分排队请求，让已运行解析超时。释放一个阻塞任务后再提交文档。
  3. 模拟全部线程持续无响应，确认告警和快速失败，按运维流程重启受影响实例并复测。
- **期望** 排队文档未提前整件载入，排队取消无文件读取。超时任务实际结束后才恢复相应容量，迟到结果不进入缓存，普通文本和心跳继续工作。

## E-27 容量报告识别假成功与目标环境对照

- **负责与目标** 容量测试与运维，验证 PERF 及 S-21、S-22 的证据完整性。
- **前置** 相同测量端、基线与候选构建、隔离数据集和可控流式服务。准备目标多节点共享存储与既定资源配置。
- **步骤**
  1. 分别制造提前断流、缺少预期结果、重复样本、工具失败但会话结束、应有输出却为零，检查每次报告和退出状态。
  2. 使用相同预热、样本与并发阶梯交替运行两版本，覆盖短对话、后台任务、长 IO 混合、集中完成及大附件。另跑 Redis 和 PG 故障组。
  3. 比对成功请求数、有效产物、单位 PG 成本、锁与连接等待、Redis 命令、吞吐、首增量和完成尾延迟、进程与存储指标。保存两侧原始报告。
- **期望** 异常样本可定位且退出非零。正常组业务量及证据齐全，单位成功请求 PG 总 I/O 明显下降，吞吐、成功率与关键延迟无重复退化。样本不足或目标环境缺失时记录待验证项。

## S-31 企微同次发送文字和大文件

- **负责与目标** 渠道测试，按[后端设计 §3.4.7](agent-run-effectiveness.backend.design.md)复验 S-23 发现的 F-01。
- **前置** 测试机器人可用。准备一个小文件和三份内容不同的 16 MiB 文本文件，每份首行有独立短标记，记录文件名、字节数和校验值。每次开始时等上一轮结束。
- **步骤**
  1. 在同一输入框添加文件和文字，一次点击发送。先用小文件，再逐个使用大文件。文字填“请读取本条消息附件的前 64 个字符，告诉我文件名、文件大小和第一行内容，不要读取全文”。
  2. 换新文件，用“请确认附件文件名和大小，并只读取前 10 个字符告诉我”再次同发。再单发一个大文件，最后同发文字与多份不同格式文件。
  3. 查看聊天记录和运行详情，核对每次的输入、实际读取结果、回复及文件校验值。记录文字到达、文件到达、取件完成时间。缺少明显晚到的样本时补做受控延迟复测，标明来源。
- **期望** 每次窗口内同发只有一轮执行。回复引用当次文件及其独立标记，文件全部可读。没有提前回复“没有附件”或随后收到忙碌拒绝。单发和多文件均可完成。留存脱敏时间线和结果。

## B-08 企微普通消息、独立文件和等待边界

- **负责与目标** 渠道与性能测试，核对[后端设计 §3.4.7](agent-run-effectiveness.backend.design.md)的文字时延及隔离范围。
- **前置** 同一测试环境可对照修复前后版本。准备两个不同用户、两份带不同首行的文件，可控制文件到达时间。
- **步骤**
  1. 发送普通问候、“附件大小限制是多少”“不要读取附件”“请读取上一条消息的附件”。对照相同负载下的普通文字首回复时间及吞吐。问候后约 1.5 秒单独发文件，检查两条消息的归属。
  2. 发送 S-31 的读取请求，分别在首个文件等待期限前、恰好到期、超过期限时送达文件。再只发该文字。等待时用另一用户发送文件和普通问题。
  3. 重做等待，在文件到达前先发第二条文字或停止命令。另测先上传文件，取件期间再发处理指令。
- **期望** 普通文字和历史引用按原节奏处理，问候与独立文件分开。只有同路由、在有效窗口内到达的文件参与合批。窗口届满、第二段文字或命令均结束此前等待。只有文字时保留原请求。迟到文件单独受理或收到明确忙碌提示。其他用户正常处理。取件期间收到的首段说明随文件进入同一轮。

## E-28 企微取件超时、重复推送与连接器接管

- **负责与目标** 测试与运维，核对[后端设计 §3.4.7](agent-run-effectiveness.backend.design.md)的完整性、期限和重试。
- **前置** 隔离测试环境支持延迟媒体、重复推送及重启连接器。准备 S-31 样本和一份取件会失败的文件。
- **步骤**
  1. 复现首次失败的时序，文字发出后约 1.28 秒到达文件，下载再耗时约 3.82 秒。核对当轮读取和回复。
  2. 让文件已到达但取件持续排队直至超时。期间重复送达同一文件并追加另一份文件。再用一份正常文件和一份失败文件同时发送。
  3. 分别在尚未到达文件、正在取件、已发布但确认中断时切换连接器。恢复后重放原消息，核实处理次数。最后重新发送一组新文件和文字。
- **期望** 第一步在默认设置下成功合批。重复及追加文件均不能无限延长期限。已登记的文件缺失时用户收到明确失败提示，业务执行次数为零。已发布请求只处理一次。重启前只有文字时按原文单独收口。新请求可正常完成。
