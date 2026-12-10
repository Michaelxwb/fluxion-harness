---
{"version":1,"requirement":"wecom-processing-indicator"}
---
# 企微流式回复原位收尾任务

依据 [PRD](wecom-processing-indicator.prd.md)、[技术设计](wecom-processing-indicator.design.md) 和 [人工验收场景](wecom-processing-indicator.scenarios.md) 实施。先修复原回复窗口，再保证终态交付，最后接入到期提示。线上 30 秒进度节拍由用户在现有平台设置中调整。本任务的生产代码范围为企微出站路径与该路径所用的内部契约。WebChat 与其他 Web 入口参加隔离回归。

## TASK-001: 按企微首帧保留原回调与回复窗口

- **Status**: done
- **Depends**:
- **Source**: wecom-processing-indicator.design.md#31-组件职责与时间来源, wecom-processing-indicator.design.md#32-截止调度与恢复
- **Scenarios**: S-01, S-02, E-01
- **Spec-Refs**: im/harness-im, arch/harness-arch, test/harness-test, time/harness-time, logging/harness-log
- **Paths**: apps/im-connector/src/muad_im_connector/**, packages/contracts/src/muad_contracts/im.py, tests/im_connector/test_outbound_frame_pacing.py, tests/acceptance/im_gateway/test_connector_primitives.py
- **E2E**:
- **Skip-Tests**: false
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "wecom-stream-window",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/im_connector/test_outbound_frame_pacing.py", "tests/acceptance/im_gateway/test_connector_primitives.py"],
    "timeout": 240
  }
]
```

### Description

在企微适配器的流式发送路径记录保守首帧起点，按企微窗口保留原消息回调。Redis 保留时限、企微可写时限及租约权限分别裁决。沿用确定性的流身份和原消息、原会话匹配。

### Checklist

- [x] 首帧时间以共享时钟持久化，后续帧、重复入站和重连沿用记录。首帧回执丢失时继续保留保守起点，直到确认流可用才具备到期提示资格。
- [x] 延长有效原消息回调的保留期。跨过原先的 5 分钟仍可刷新，达到实际窗口边界之后停止写原流。单键续期与同槽状态更新遵守 Redis Cluster 约束。
- [x] 覆盖 Bot 接管、epoch 冲突、同会话后续请求以及不同租户的回调隔离。期限和回调测试使用真实隔离 Redis、可控时钟和可记录的协议端口。
- [x] 未开流回执、普通状态与正文节拍、其他通道沿用各自原有发送路径。

### Spec Delta

```json
[]
```

### Log

- [2026-12-09] created
- [2026-12-10T01:47:08.796Z] started tests=deb8f5a594c4
- [2026-12-10T01:51:41.910Z] reopen: 补足回执前窗口回归并收紧 Redis Lua 参数类型

### Verification

- 2026-12-10T01:51:13.594Z PASS commands=1/1 executed=1 deduped=0 elapsed=19724ms tests=deb8f5a594c4 head=9be595a82002 dirty=1
  - wecom-stream-window PASS exit=0
- 2026-12-10T01:52:04.705Z PASS commands=1/1 executed=1 deduped=0 elapsed=14801ms tests=deb8f5a594c4 head=9be595a82002 dirty=1
  - wecom-stream-window PASS exit=0
## TASK-002: 独立裁决原气泡关闭与最终结果投递

- **Status**: done
- **Depends**: TASK-001
- **Source**: wecom-processing-indicator.design.md#33-原气泡收尾与最终交付
- **Scenarios**: S-01, S-02, E-01, S-04
- **Spec-Refs**: im/harness-im, api/harness-api, test/harness-test, logging/harness-log
- **Paths**: apps/im-connector/src/muad_im_connector/**, apps/im-gateway/src/muad_im_gateway/api/delivery.py, apps/im-gateway/src/muad_im_gateway/application/channel_delivery.py, packages/contracts/src/muad_contracts/im.py, tests/im_connector/test_outbound_frame_pacing.py, tests/acceptance/im_gateway/test_connector_primitives.py, tests/acceptance/im_gateway/test_connector_failover.py, tests/gateway/test_capacity_webchat_gateway_delivery.py
- **E2E**:
- **Skip-Tests**: false
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "wecom-terminal-delivery",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/im_connector/test_outbound_frame_pacing.py", "tests/acceptance/im_gateway/test_connector_primitives.py", "tests/acceptance/im_gateway/test_connector_failover.py::test_e04_expired_reply_ref_degrades_to_active_without_wrong_callback", "tests/gateway/test_capacity_webchat_gateway_delivery.py"],
    "timeout": 300
  }
]
```

### Description

区分原气泡由继续执行提示关闭、原流已失效、终态已经送达三个事实。Runtime 投递泵仍是最终结果的单一发送者，沿用稳定交付身份和原始会话路由。

### Checklist

- [x] 原流可用时终态原位收尾。原流已确认关闭或确定失效时，首次最终结果以主动消息发到原私聊或群聊。迟到的增量与计时帧停止更新原气泡。
- [x] 提示关闭原流只更新展示状态。最终正文、附件和题干按实际渠道确认逐项记录。空正文终态、已有受理回执、待输入、失败、停止等路径按当前契约验收。
- [x] 规范化企微明确拒收与发送结果未知。普通终态超时、断连或回执丢失保留核实状态，重放同一交付身份时遵守既有去重和重试语义。
- [x] 使用真实隔离 Redis、持久投递 HTTP 路径与协议探针验证过期、回执和接管分支，核对最终结果仅送达原会话一次。

### Spec Delta

```json
[]
```

### Log

- [2026-12-09] created
- [2026-12-10T01:52:29.770Z] started tests=eb2630b1d21c

### Verification

- 2026-12-10T01:55:55.690Z PASS commands=1/1 executed=1 deduped=0 elapsed=26542ms tests=eb2630b1d21c head=9be595a82002 dirty=1
  - wecom-terminal-delivery PASS exit=0
## TASK-003: 发送企微到期提示并验证 WebChat 隔离

- **Status**: done
- **Depends**: TASK-002
- **Source**: wecom-processing-indicator.design.md#31-组件职责与时间来源, wecom-processing-indicator.design.md#32-截止调度与恢复, wecom-processing-indicator.design.md#33-原气泡收尾与最终交付, wecom-processing-indicator.design.md#4-验证
- **Scenarios**: S-03, B-01, E-01, S-04, B-02
- **Spec-Refs**: im/harness-im, i18n/harness-i18n, arch/harness-arch, api/harness-api, test/harness-test, logging/harness-log
- **Paths**: apps/im-connector/src/muad_im_connector/**, apps/im-gateway/src/muad_im_gateway/channels/routed.py, apps/im-gateway/src/muad_im_gateway/application/inbound.py, apps/im-gateway/src/muad_im_gateway/application/connector_outbound.py, apps/im-gateway/src/muad_im_gateway/main.py, packages/contracts/src/muad_contracts/im.py, config/api-messages.yaml, tests/acceptance/im_gateway/test_connector_primitives.py, tests/gateway/test_execution_progress.py, tests/gateway/test_progress_settings.py, tests/gateway/test_capacity_webchat_gateway_sse.py, tests/architecture/test_channel_neutrality.py, tests/contracts/test_im_contracts.py
- **E2E**:
- **Skip-Tests**: false
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "wecom-handoff-and-webchat-isolation",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/acceptance/im_gateway/test_connector_primitives.py", "tests/gateway/test_execution_progress.py", "tests/gateway/test_progress_settings.py", "tests/gateway/test_capacity_webchat_gateway_sse.py", "tests/architecture/test_channel_neutrality.py", "tests/contracts/test_im_contracts.py"],
    "timeout": 300
  }
]
```

### Description

通过企微出站会话登记原 Run 和本地化提示，Connector 根据首帧窗口独立唤醒。提示收尾与终态发送按同一消息的发送权限裁决。正常链路以首帧后约 `09:55` 为调度目标，以实际发送和企微确认为准。

### Checklist

- [x] 只有企微窗口能力登记到期状态和提示。通过活动文案目录按原回复 locale 取词。首次 Run 绑定可独立传达，30 秒或更长的纯计时节拍均不延后提示。
- [x] 当前 owner 以有界方式读取本 Bot 的到期记录。发送前查询 Runtime 运行事实并重核租约。已完成或等待用户输入的 Run 遵循原语义。逐条检查已收尾、错过时限、失权和待核实记录的清理。
- [x] 给仍在执行的 Run 发一次同流收尾提示，保留已展示正文。终态先可交付则优先原位显示。可控时钟和协议回执用例覆盖提前触发、近同时完成、结果未知、重启与旧 owner。
- [x] WebChat 自动回归覆盖正文增量、完成事件和重连补齐，并验证跨过 10 分钟无企微提示、额外气泡或企微相关通知。生产实现沿用 Web 入口的公开事件和历史路径。
- [x] 评审 Spec Delta 与原「Run 终态单一发送者」约定。归档核对 `Conventions` 的 ✅/❌ 示例与新规则一致，重点区分提示关闭展示流和已确认的终态送达。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "im/harness-im",
    "rule": "具备有界流式回复窗口的企微适配器以首次发送为期限起点，原回复在窗口内可用时沿用原消息身份原位收尾。继续执行提示独立于普通进度节拍，在 Connector 的原回复上关闭展示流。展示流关闭与 Run 终态送达必须分别记录。终态仍由持久投递链按稳定交付身份发送，原流确定关闭或失效后按源会话主动交付，发送结果未知沿用 RULE-015 的核实语义。企微窗口提示只进入企微出站路径，Web 入口继续使用原有的公开事件、正文与历史契约。",
    "evidence": "PRD FEAT-03 至 FEAT-06、设计 §3、S-02、S-03、B-01、B-02 与 E-01。"
  }
]
```

### Log

- [2026-12-09] created
- [2026-12-10T01:56:35.352Z] started tests=ef52a2dbf044

### Verification

- 2026-12-10T02:02:25.844Z FAIL commands=0/1 executed=1 deduped=0 elapsed=36084ms tests=ef52a2dbf044 head=9be595a82002 dirty=1
  - wecom-handoff-and-webchat-isolation FAIL exit=1
- 2026-12-10T02:04:50.395Z PASS commands=1/1 executed=1 deduped=0 elapsed=36061ms tests=3969a54f9113 head=9be595a82002 dirty=1 tests-changed
  - wecom-handoff-and-webchat-isolation PASS exit=0
- 2026-12-10 本机真实企微私聊实测，原进度气泡显示企微窗口上限与后台继续说明，最终回复回到同一私聊。详见 [S-03 的实际结果](wecom-processing-indicator.scenarios.md#s-03-30-秒计时节拍下提前提示并在原会话交付)。
