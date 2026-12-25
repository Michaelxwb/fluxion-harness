---
{"version":1,"requirement":"model-image-preprocessing"}
---
# Tasks: model-image-preprocessing

## TASK-001: 可配置的模型图片预处理

- **Status**: done
- **Depends**:
- **Source**: 用户确认第一阶段直接实施，model-image-preprocessing.prd.md
- **Scenarios**: 原图、缩放、切片、预算、异常、重读
- **Spec-Refs**: model/harness-model, artifact/harness-skill, test/harness-test, i18n/harness-i18n
- **Paths**: tests/architecture/test_capacity_webchat_runtime_gateway_metrics.py, deploy/k8s/base/configmap.yaml, .env.example, tests/acceptance/**, tests/e2e/wecom_media_server.py, apps/agent-runtime/src/muad_agent_runtime/**, packages/common/src/muad_common/**, packages/agent-core/src/muad_agent_core/**, packages/api-kit/src/muad_api/error_codes.py, config/**, docs/**, tests/agent_runtime/test_model_images.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[{"id":"images","argv":[".venv/bin/python","-m","pytest","-q","--tb=short","tests/agent_runtime/test_model_images.py","tests/agent_core/test_openai_provider.py","tests/agent_core/test_failure_hints.py","tests/test_configuration_inventory.py","tests/architecture/test_capacity_webchat_runtime_gateway_metrics.py","tests/acceptance/user_skill_sandbox/test_s_45.py"],"timeout":180,"parallel":false}]
```

### Description

发送前统一处理多模态请求，保留原始附件。

S-45 模型协议复核：`openai_provider.py` 将请求构造提取为 `request_payload`，供模型发送和图片字节预算复用。模型 ID 和端点仍来自原 provider，消息、工具和输出预算字段转换规则保持不变，没有新增默认模型或回退路径。仅更新此文件在 `non_interference_baseline.json` 中的指纹。回归覆盖模型参数和工具，以及流式、非流式图片预算与实际 HTTP 请求体长度一致性。

### Checklist

- [x] 配置解析、默认值和模型覆盖
- [x] 切片、缩放、预算、并发和错误提示
- [x] 回归测试、配置文档与清单

### Spec Delta

```json
[]
```

### Log

- [2026-12-24] created
- [2026-12-24T12:33:22.474Z] started tests=a4491c1259eb
- [2026-12-24T12:59:39.204Z] reopen: 补充 K8s ConfigMap 图片参数和注入验证
- [2026-12-25T03:18:01.507Z] reopen: 修复图片监控标签并核实模型协议基线

### Verification

- 本地隔离服务验收通过 12 项。企微和模型接口使用本地模拟端，未验证真实模型识别质量。
- 2026-12-24T12:51:48.440Z PASS commands=1/1 executed=1 deduped=0 elapsed=6904ms tests=a4491c1259eb head=05ae259925c9 dirty=1
  - images PASS exit=0
- 2026-12-24T12:59:45.573Z PASS commands=1/1 executed=1 deduped=0 elapsed=6127ms tests=a4491c1259eb head=05ae259925c9 dirty=1
  - images PASS exit=0
- 2026-12-25T03:19:33.603Z FAIL commands=0/1 executed=1 deduped=0 elapsed=11058ms tests=a9bafc4b871e head=4cd79c260e2c dirty=1 tests-changed
  - images FAIL exit=1
- 2026-12-25T03:19:56.090Z PASS commands=1/1 executed=1 deduped=0 elapsed=10715ms tests=a9bafc4b871e head=4cd79c260e2c dirty=1 tests-changed
  - images PASS exit=0

## TASK-002: Runtime 与 Worker 共享模型图片预处理及单次请求预算

- **Status**: done
- **Depends**: TASK-001
- **Source**: model-image-preprocessing.prd.md §4 FEAT-01–06、§5、§6；PR #77 合入后双宿主调用链复核（本节设计与验证矩阵）
- **Scenarios**: S-01, S-02, S-03
- **Spec-Refs**: arch/harness-arch, model/harness-model, artifact/harness-skill, worker/harness-worker, logging/harness-log, i18n/harness-i18n, test/harness-test
- **Paths**: packages/agent-core/src/muad_agent_core/agent/runner.py, packages/agent-core/src/muad_agent_core/model/**, packages/agent-core/pyproject.toml, packages/common/src/muad_common/model_images.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/image_preprocessor.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/model_images.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/model_capacity_service.py, apps/agent-runtime/src/muad_agent_runtime/metrics.py, apps/agent-runtime/pyproject.toml, apps/agent-worker/src/muad_agent_worker/application/agentic/model.py, apps/agent-worker/src/muad_agent_worker/metrics.py, apps/agent-worker/pyproject.toml, uv.lock, requirements.txt, docs/operations/model-images.md, docs/configuration-inventory.*, tests/agent_core/test_model_images.py, tests/agent_core/test_openai_provider.py, tests/agent_runtime/test_model_images.py, tests/agent_runtime/test_model_budget_layers.py, tests/agent_runtime/test_capacity_webchat_provider_pool.py, tests/agent_runtime/test_capacity_cancel.py, tests/agent_runtime/test_model_control_service.py, tests/agent_runtime/test_model_capacity_reserve_settle.py, tests/agent_runtime/test_model_control_renew_loop.py, tests/agent_runtime/test_model_control_reserve_drain_concurrency.py, tests/agent_worker/test_model_images.py, tests/agent_worker/test_task_model_renew.py, tests/architecture/test_import_direction.py, tests/architecture/test_capacity_webchat_runtime_gateway_metrics.py, tests/acceptance/user_skill_sandbox/fixtures/non_interference_baseline.json, tests/acceptance/conftest.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "model-images-both-hosts",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "--tb=short", "tests/agent_core/test_model_images.py", "tests/agent_core/test_runner.py", "tests/agent_runtime/test_attachment_tools.py", "tests/agent_runtime/test_artifact_read_scope.py", "tests/agent_runtime/test_model_images.py", "tests/agent_worker/test_model_images.py", "tests/agent_core/test_shared_attachment_tools.py", "tests/agent_core/test_openai_provider.py", "tests/agent_core/test_failure_hints.py", "tests/agent_runtime/test_model_budget_layers.py", "tests/agent_runtime/test_capacity_webchat_provider_pool.py", "tests/agent_runtime/test_capacity_cancel.py", "tests/agent_runtime/test_model_control_service.py", "tests/agent_runtime/test_model_capacity_reserve_settle.py", "tests/agent_runtime/test_model_control_renew_loop.py", "tests/agent_runtime/test_model_control_reserve_drain_concurrency.py", "tests/agent_worker/test_task_model_renew.py", "tests/architecture/test_import_direction.py", "tests/architecture/test_capacity_webchat_runtime_gateway_metrics.py", "tests/test_configuration_inventory.py", "tests/agent_runtime/test_memory_redesign_confirmation.py::test_proposal_failure_releases_human_and_local_slots", "tests/console_platform/test_agents_api.py::test_agent_detail_sanitizes_runtime_config_secrets"],
    "timeout": 300,
    "parallel": false
  },
  {
    "id": "s45",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "--tb=short", "tests/acceptance/user_skill_sandbox/test_s_45.py"],
    "timeout": 180,
    "parallel": false
  }
]
```

### Description

**现状与目标。** 在 3cc7ea45，两个宿主均可经共享工具 view_image 生成 ImagePart。Runtime 在 executor 中包装 ImageProvider，Worker 的 CapacityModelPool 直接创建 OpenAICompatibleProvider。图片排队与处理发生在 HTTP provider 的总超时计时之前。目标是使相同模型、策略、输入和剩余预算在两个宿主产生相同的图片块或拒绝结果，并将处理耗时计入单次请求预算。

**设计与调用边界**

- 将原有校验、分配、切片、缩放、编码及整包复核和 ImageProvider 移至 agent-core.model。保留 common 的 MODEL_IMAGES 策略解析，复用 request_payload 和现有模型预算。按实际模型、端点和流式模式计算请求体。删除 Runtime 重复实现和旧导入，Pillow 归直接使用方声明，核对依赖图与锁文件。
- Runtime 主模型和 Worker Agentic 主模型复用同一实现。宿主提供策略和指标回调，核心复用上下文估算，映射核心错误到已有 MODEL_IMAGE_* 语义。共享代码不得导入 app、muad_api、数据库或宿主指标。附件授权、原件读取及 ImagePart 生成仍由现有附件链负责。
- **Invariants / Failure cases**: 每次模型请求用同一单调时钟截止时间约束排队、预处理和 HTTP 全过程，服从更短的调用方或执行剩余预算。请求预处理一次，传输重试沿用已准备请求和剩余时间。完成首个流式增量后遵循既有重试规则。优先在容量预占前完成图片准备，按实际发送请求预占。已取得租约时，确认未发按 NOT_SENT 结算，发送结果不明按 UNKNOWN 结算，禁止重复结算或遗留租约。
- 并发处理沿用配置限制，等待者受宿主执行槽和单次请求截止时间约束，获取额度后才向线程池提交。超时和取消立即停止后续派发，仍运行的解码任务占用额度直到退出，迟到结果丢弃。诊断仅含脱敏、低基数信息。纯文本直通，禁止额外序列化、解码、线程池提交、附件读取或数据库往返。
- 含图调用从 Runner 进入重试循环前开始计时，状态限定在当前调用，释放时清理原图与送模副本。HTTP 层在审计内执行传输超时，响应结算与审计写入按完成证据收尾。容量服务仅对本次新建且尚未进入 COMMIT 的预占直接归还 Redis 额度，提交状态不明和复用中的预占保留原有对账语义。
- 输入估算和包体长度随准备结果复用。端点切换只检查协议字段的长度差，超限时用同一份原图、切片策略和容量租约在线程内重算。
- **Non-goals / Compatibility**: 沿用 FEAT-01–06 的几何、格式、字节与降级规则。范围限于送模副本，不增加 OCR、跨请求缓存、配置开关、兼容转发层、数据库迁移或新部署单元。

**Verification — 场景与验收步骤**

- **S-01（FEAT-01–05）** 在相同策略下以脱敏长截图、横图和普通图分别走 Runtime 当前消息、双宿主工具重读和可恢复历史。通过真实 HTTP 测试端捕获请求，比较图片顺序、片数、重叠区、编码字节、整包长度与原件哈希。覆盖流式和非流式、模型覆盖配置和多图预算。重放继续使用已有授权引用，跨租户读取拒绝。核心测试验证 PRD §5 边界，宿主测试经真实装配入口验证。
- **S-02（FEAT-05–06）** 注入损坏图、不支持模型、超限、排队超时、慢解码和慢响应。核对本地拒绝零 HTTP 请求、错误码与脱敏指标。让预处理与 HTTP 分别低于上限、合计超过上限，验证同一预算生效。覆盖取消、上游拒绝和重试，检查请求次数、租约续期和结算结果。
- **S-03（§5）** 并发提交超过配置容量的图片请求并取消部分调用，检查实际解码并发、队列、峰值内存和迟到结果。与 3cc7ea45 同环境交替复测纯文本和含图请求，记录样本、每请求 SQL 次数、吞吐及 P95。要求无新增数据库 IO，纯文本无新增图片处理工作，性能无可重复退化。真实模型识别效果按 PRD §5 单独留证。

### Checklist

- [x] 共享实现、Pillow 声明、双宿主接入与错误映射通过依赖边界检查。
- [x] S-01 对照通过，原件、访问控制、工具和模型请求契约均有回归断言。
- [x] S-02 覆盖共用截止时间、取消、重试、发送状态和容量结算，审查日志脱敏。
- [x] S-03 附上并发、内存、SQL 与性能对照，记录测试环境和未验证项。
- [x] 更新配置清单和运维说明，复核 S-45 受保护差异，执行声明测试并记录结果。

### Spec Delta

```json
[]
```

### Log

- [2026-12-25] created
- [2026-12-25T10:20:05.434Z] started tests=f1d32a2ee13a
- [2026-12-25T11:37:54.785Z] reopen: 修复复审发现的并发重试放大、截止与取消、预占和结算、流式审计及多端点预算，补齐性能回归

### Verification

- S-45 初版将重试状态放在 ModelRequest。复审后状态收拢到单次含图调用，provider.py 已恢复基线。
- S-03 初版串行对照。本机 Python 3.12，基线 3cc7ea45 和工作区各起 3 个进程交替测试，Runtime 图片入口接内存回显，每进程预热 5 次，纯文本 100000 次、834×8688 PNG 100 次。各组中位数为纯文本 209.2 万 → 220.6 万次/秒、P95 0.54 → 0.54 微秒，长图 67.71 → 82.70 次/秒、P95 15.21 → 12.93 毫秒。进程峰值 RSS 最大值 156.64 → 156.73 MiB。SQLAlchemy before_cursor_execute 计数均为零。该测量覆盖预处理，端到端吞吐与真实模型识别效果待目标环境验收。
- 2026-12-25T10:30:52.385Z FAIL commands=0/1 executed=1 deduped=0 elapsed=37148ms tests=38503af68197 head=3cc7ea459d5d dirty=1 tests-changed
  - model-images-both-hosts FAIL exit=1
- 首轮混收集时 tests/acceptance 的 own_datastore 标记误覆盖普通用例。已按目录限定钩子，Worker 续租测试检查标记、按租户查询。已按测试身份清理误入本地 dev 的 5 行夹具及对应容量键。
- S-45 逐文件核对 3cc7ea45 与父提交，memory_runtime / memory_confirmation 传递并释放人机互斥占位，agent_service 对 runtime_config 脱敏，budget / openai_provider 收紧单次请求上限并覆盖流式总耗时。五处更新指纹，追加确认占位释放与配置脱敏回归。
- 2026-12-25T10:35:27.438Z PASS commands=2/2 executed=2 deduped=0 elapsed=102759ms tests=36f56ed8102b head=3cc7ea459d5d dirty=1 tests-changed
  - model-images-both-hosts PASS exit=0
  - s45 PASS exit=0
- 复审后 S-45 复核。openai_provider.py 将输出预算字段选择与包体估算共用，model_capacity_service.py 修复预占中断时的资源回收。覆盖新授权、重复授权、事务回滚和提交回执不确定的分支，复核对应指纹。
- S-02 本地 HTTP 模拟端复现。100 ms 预算的成功响应在结算耗时约 190 ms 后正常返回，预占迟到按 NOT_SENT 结算一次。启动事件或首次凭据解析超时、解码中取消均为零模型 HTTP。端点切换样例的预算 2156 B，切换后原包 2167 B，重算后 1771 B。
- S-03 修复后对照。基线 3cc7ea45 与工作区在同一台机器交替启动各 3 个进程，沿用上述串行样本。中位吞吐纯文本 215.08 万 → 230.10 万次/秒，长图 66.63 → 85.30 次/秒。P95 纯文本 0.54 → 0.50 微秒，长图 15.73 → 11.99 毫秒。峰值 RSS 最大值 157.20 → 156.59 MiB，图片入口 SQL 均为零。
- S-03 并发对照。单线程，834×8688 白底 PNG，Runtime AgentRunner 与内存回显端。两轮 8 个并发耗时 321.3–321.6 → 239.5–241.5 ms，12 个并发 488.8–488.9 → 360.8–362.1 ms。每轮完成全部请求，每个请求只有一次启动和完成。
- S-03 Worker 8 个并发调用，真实 TaskEventSink、TaskEventBatcher 和模拟会话。每批事务 / SELECT / 事件，基线 16 / 32 / 16，修复前 28 / 56 / 40，修复后 16 / 32 / 16。基线 Worker 直接透传图片，内存回显约 6 ms，新增校验切片后约 249 ms。实际模型端到端耗时与识别质量待目标环境实测。
- 隔离 PG / Redis 验证。共享 view_image 读取一次，8 个 Worker 并发请求分别发送 5 片，各有一次预占、一次结算和一对启动 / 完成事件。真实事件库 SELECT 总数不超过 32。另以真实容量服务验证迟到的新授权释放、复用授权保留、回滚释放、提交状态不明保留，以及流式首段后超时对应的 UNKNOWN 证据、审计与回复分代。
- 声明回归 364 项、S-45 3 项全部通过。Ruff、uv lock --check、git diff --check 通过。定向 mypy 中 runner.py 与 executor.py 的 5 项报错在 3cc7ea45 同样可复现，涉及审核重放的批次结果、异步清理与可空类型。
- 2026-12-25T12:00:37.157Z PASS commands=2/2 executed=2 deduped=0 elapsed=132350ms tests=2609e6b548e8 head=3cc7ea459d5d dirty=1 tests-changed
  - model-images-both-hosts PASS exit=0
  - s45 PASS exit=0
