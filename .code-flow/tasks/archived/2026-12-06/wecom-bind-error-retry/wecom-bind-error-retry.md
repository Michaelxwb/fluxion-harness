---
{"version":1,"requirement":"wecom-bind-error-retry"}
---
# Tasks: 企微绑定错误只提示一次

## TASK-001: 终结确定性的绑定拒绝并防止重复回执

- **Status**: done
- **Depends**:
- **Source**: wecom-bind-error-retry.design.md#3-技术设计
- **Scenarios**: E-01, E-02, B-01, B-02, S-01
- **Spec-Refs**: im/harness-im#RULE-009, im/harness-im#RULE-015, logging/harness-log#RULE-log-001, test/harness-test
- **Paths**: apps/im-gateway/src/muad_im_gateway/application/inbound.py, tests/gateway/test_inbound.py, tests/gateway/test_bind_command.py, tests/gateway/test_inbound_stream_binding.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "gateway-binding-regression",
    "argv": ["uv", "run", "pytest", "-q", "tests/gateway/test_inbound.py", "tests/gateway/test_bind_command.py", "tests/gateway/test_inbound_stream_binding.py"],
    "timeout": 300
  }
]
```

### Description

在 IM Gateway 的绑定命令路径区分确定性业务拒绝与临时故障。绑定码无效、过期或身份已绑定时，持有占位的 Gateway 实例先通过共享去重存储确认业务终态，再尝试发送一次原错误文案，随后确认消费。临时故障沿用原消息 ID 和有界重试，只记录本次重试，恢复后正常回复结果。

### Checklist

- [x] 三种终态错误分别返回原目录文案。同一消息在另一 Gateway 实例重投时，验证绑定调用和错误回执都只发生一次。
- [x] 消费层确认终态消息，该业务拒绝不增加重试次数，不进入死信。
- [x] 所有权丢失或终态写入未确认时不发送错误回执。已写入终态后若渠道发送失败，记录失败且重投不重新执行绑定或发送错误回执。
- [x] 临时故障使消息保持可重试。恢复后复用原请求幂等键，验证绑定成功回应及成功幂等语义；用户新消息可独立完成绑定。
- [x] 新日志使用 logging-kit 和结构化字段，记录消息 ID、错误码与处理决定，不记录绑定码和消息正文。
- [x] 通过声明测试。

真实企微人工验收按场景文档独立执行，当前待验。

### Spec Delta

```json
[]
```

### Log

- [2026-12-06] 创建任务，关联已确认的后端设计和验收场景。
- [2026-12-06T00:12:10.164Z] started tests=b80e847b7a40

### Verification

- 实现和声明测试待执行。
- 2026-12-06T00:14:03.713Z FAIL commands=0/1 executed=1 deduped=0 elapsed=661ms tests=b80e847b7a40 head=6d75a9b65559 dirty=1
  - gateway-binding-regression FAIL exit=4
- 2026-12-06T00:14:40.352Z FAIL commands=0/1 executed=1 deduped=0 elapsed=17840ms tests=b80e847b7a40 head=6d75a9b65559 dirty=1
  - gateway-binding-regression FAIL exit=1
- 2026-12-06T00:15:38.185Z PASS commands=1/1 executed=1 deduped=0 elapsed=19851ms tests=b80e847b7a40 head=6d75a9b65559 dirty=1
  - gateway-binding-regression PASS exit=0
