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
- **Paths**: deploy/k8s/base/configmap.yaml, .env.example, tests/acceptance/**, tests/e2e/wecom_media_server.py, apps/agent-runtime/src/muad_agent_runtime/**, packages/common/src/muad_common/**, packages/agent-core/src/muad_agent_core/**, packages/api-kit/src/muad_api/error_codes.py, config/**, docs/**, tests/agent_runtime/test_model_images.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[{"id":"images","argv":[".venv/bin/python","-m","pytest","-q","--tb=short","tests/agent_runtime/test_model_images.py","tests/agent_core/test_openai_provider.py","tests/agent_core/test_failure_hints.py","tests/test_configuration_inventory.py"],"timeout":180,"parallel":false}]
```

### Description

发送前统一处理多模态请求，保留原始附件。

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

### Verification

- 本地隔离服务验收通过 12 项。企微和模型接口使用本地模拟端，未验证真实模型识别质量。
- 2026-12-24T12:51:48.440Z PASS commands=1/1 executed=1 deduped=0 elapsed=6904ms tests=a4491c1259eb head=05ae259925c9 dirty=1
  - images PASS exit=0
- 2026-12-24T12:59:45.573Z PASS commands=1/1 executed=1 deduped=0 elapsed=6127ms tests=a4491c1259eb head=05ae259925c9 dirty=1
  - images PASS exit=0
