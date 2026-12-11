---
{"version":1,"requirement":"mssw-login-sign-path"}
---

# MSSW 登录请求路径与签名路径分离任务

## TASK-001: 独立配置 MSSW HMAC 签名路径并验证网关与直连登录

- **Status**: done
- **Depends**:
- **Source**: mssw-login-sign-path.design.md#3-技术设计
- **Scenarios**: S-01, S-02, E-01, E-02, B-01, B-02
- **Spec-Refs**: platform/harness-project-platform#RULE-platform-001, platform/harness-project-platform#RULE-001, platform/harness-project-platform#RULE-002, secret/harness-secret#RULE-secret-001, secret/harness-secret#RULE-002, secret/harness-secret#RULE-003, test/harness-test#RULE-test-001
- **Paths**: packages/platform-sdk/src/muad_platform_sdk/adapter/mss_config.py, packages/platform-sdk/src/muad_platform_sdk/adapter/mss.py, packages/platform-sdk/src/muad_platform_sdk/adapter/mss_signing.py, tests/sdk/platform_server.py, tests/sdk/test_mss_signing.py, tests/sdk/test_mss_sessions.py, tests/sdk/test_platform_sliding_session.py, tests/console_platform/test_platforms_api.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "mssw-login-signing",
    "argv": [
      "uv", "run", "--extra", "dev", "python", "-m", "pytest", "-q", "--tb=short",
      "tests/sdk/test_mss_signing.py",
      "tests/sdk/test_mss_sessions.py",
      "tests/sdk/test_platform_sliding_session.py",
      "tests/console_platform/test_platforms_api.py"
    ],
    "env": {"MUAD_ACCEPTANCE_SHARED_DB":"0"},
    "timeout": 300
  }
]
```

### Description

在现有 MSS 平台配置模型中声明可省略的 `login_sign_path`，让 Console 和运行时共用字段校验。MSSW HMAC 登录使用显式签名路径计算 HMAC，实际 POST 由 Base URL 与 `session_endpoint` 组成。字段省略时沿用当前网关和 MSSW 直连的路径处理。查询参数取自实际登录 URL，其他签名要素、MSSP HMAC 与 JSON 登录协议沿用当前规则。

复用现有的真实 HTTP 测试服务，分别设置它接受的 POST 路径与独立验签时使用的路径。Redis 相关用例使用项目测试夹具为本次执行分配的隔离数据存储。真实 SIT 与生产网关按场景文档人工验收。

### Checklist

- [x] 配置 schema 接受合法签名路径和字段省略，拒绝无效显式值，并验证 Console 保存、读取与拒绝行为。
- [x] 实现显式路径原样签名，保留省略字段与共用适配器的当前行为。覆盖显式带前缀、请求查询参数及非空请求体。
- [x] 同一构建分别向网关路径和直连路径发送实际 HTTP POST，由独立验签逻辑校验后获取可用 Session。覆盖字段省略及错误签名。
- [x] 验证签名配置修改后，下一次获取 Session 拒绝复用旧配置的缓存，并按新配置重新发起登录。
- [x] 通过声明的定向测试，核对 PostgreSQL、Redis 集成用例的实际执行情况，并由 `code-flow task finish` 记录结果。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "platform/harness-project-platform",
    "rule": "MSSW HMAC 登录的实际请求路径由平台登录入口确定。显式配置签名路径时，适配器原样采用该路径计算 HMAC，签名查询参数来自实际请求 URL。省略签名路径时，适配器沿用根据登录 URL 推导签名路径的协议。",
    "evidence": "mssw-login-sign-path.design.md 第 2、3 节及 TASK-001 声明的签名与登录测试。"
  }
]
```

### Log

- [2026-12-11] 依据已确认的设计和人工验收场景建立实施任务。
- [2026-12-11T07:14:11.810Z] started tests=d9b13afceccc
- [2026-12-11T07:22:16.550Z] reopen: 在独立测试分支上重新执行声明测试
- [2026-12-11T07:37:34.491Z] reopen: 按用户要求移除额外的路径正则校验
- [2026-12-11T07:42:11.845Z] reopen: 按用户要求恢复原有格式及签名路径分支结构

### Verification

- 移除签名路径正则后复跑声明测试，54 项通过。Ruff 与配置模型 mypy 检查通过。
- 以 PR #42 前后的源码对比签名。旧网关、#42 直连分别在省略字段及显式配置短路径时与对应历史签名一致。
- 在基于 221792ec 的独立测试分支复跑声明测试，63 项通过。
- 定向 pytest 共 63 项通过，包含真实测试 HTTP、隔离 PostgreSQL 和 Redis。Ruff 与三处实现文件的 mypy 检查通过。
- 测试基于未提交工作区，声明测试未变更。真实 SIT 和生产只读联调待按 S-01、S-02 验收。
- 2026-12-11T07:17:28.237Z PASS commands=1/1 executed=1 deduped=0 elapsed=43916ms tests=d9b13afceccc head=a652752ca293 dirty=1
  - mssw-login-signing PASS exit=0
- 2026-12-11T07:23:11.281Z PASS commands=1/1 executed=1 deduped=0 elapsed=46263ms tests=d9b13afceccc head=221792ec229e dirty=1
  - mssw-login-signing PASS exit=0
- 2026-12-11T07:38:58.612Z PASS commands=1/1 executed=1 deduped=0 elapsed=37726ms tests=d9b13afceccc head=c2d7e1cb6afa dirty=1
  - mssw-login-signing PASS exit=0
- 2026-12-11T07:43:15.525Z PASS commands=1/1 executed=1 deduped=0 elapsed=36908ms tests=d9b13afceccc head=ab43ef3edf26 dirty=1
  - mssw-login-signing PASS exit=0
