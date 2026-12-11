---
{"description":"MSSW 登录请求路径与 HMAC 签名路径分离设计","design_template":"lite"}
---

# MSSW 登录请求路径与签名路径分离设计

> MOD-MSSW-LOGIN-SIGN-PATH-v0.1 · 2026-12-11 · 设计已确认

## 1. 需求与范围

依据 [PRD v0.3](mssw-login-sign-path.prd.md) 的 US-01、FEAT-01。同一版本的 `mss-session` Adapter 支持生产网关和 SIT 直连。配置入口是 Console「项目平台 → 编辑 → 配置 JSON」，沿用项目平台现有的配置 API 和存储。

## 2. 配置契约

| 字段 | 适用范围 | 行为 |
| --- | --- | --- |
| Base URL 与 `session_endpoint` | 登录 POST | 按现有 URL 校验及拼接规则构造请求地址。 |
| `login_sign_path` | MSSW HMAC 登录 | 可省略。配置时将原样字符串用作 HMAC 的路径部分。 |
| 省略 `login_sign_path` | 既有配置 | 从登录请求 URL 按当前规则计算签名路径。 |

显式值必须是以单个 `/` 开头的路径字符串。空字符串、`null`、非字符串、完整 URL、`//` 前缀、查询参数、片段、空白、控制字符和反斜杠均由配置校验拒绝。运行时与 Console 使用同一字段约束。MSSP HMAC 继续走自身原有的路径规则，JSON 认证继续按当前请求头及请求体认证。

### SIT 直连

Base URL 填该环境的直连地址。把下面字段合并进现有平台配置，保留环境使用的 Host、CSRF 和健康检查配置。

```json
{
  "branch_tag": "MSSW-ADAPTER",
  "auth_mode": "hmac",
  "session_endpoint": "/mss-auth-acl-service/v1/certification/login_agent",
  "login_sign_path": "/v1/certification/login_agent"
}
```

### 生产网关

Base URL 填生产网关地址，其他环境字段按现有配置填写。

```json
{
  "branch_tag": "MSSW-ADAPTER",
  "auth_mode": "hmac",
  "session_endpoint": "/gateway/mss-auth-acl-service/v1/certification/login_agent",
  "login_sign_path": "/v1/certification/login_agent"
}
```

## 3. 技术设计

| 位置 | 设计 |
| --- | --- |
| `adapter/mss_config.py` | 在 `MSSSettings` 声明可省略的字符串字段。模型和其生成的 JSON Schema 应接受省略并拒绝显式空串或 `null`。使用字段默认工厂表达内部的省略值，避免 JSON Schema 生成会被 Console 自动填入的无效 `default`。 |
| `adapter/mss.py` | `authenticate` 继续用 `session_endpoint` 构造登录 URL。HMAC 模式且 `branch_tag` 为 `MSSW-ADAPTER` 时，把显式路径传入签名函数。发送 POST 时使用已构造的登录 URL。 |
| `adapter/mss_signing.py` | `login_authorization` 接收可省略的签名路径。传入时直接使用该路径，省略时保留已有的 `/gateway/<service>/` 与 MSSW `/mss-auth-acl-service/` 处理。查询参数始终取自登录 URL，时间戳、请求体摘要及 Authorization 格式沿用当前规则。 |
| Console 配置与 Resolver | Console 用 Adapter schema 校验并保存 `adapter_config`。Resolver 将保存的配置交给 Runtime 和 Worker 共用的执行期平台访问层。现有 JSON 编辑器可输入新属性，默认配置示例仍可直接保存。 |
| Session 生命周期 | Session 保存整份平台配置。读取缓存时，现有 Adapter 校验会拒绝使用与当前配置不匹配的 Session，Session 管理器随即按当前配置登录。验收使用新的执行，因为同一执行复用已解析的平台配置。 |

登录失败沿用现有错误映射和脱敏规则。选择的签名路径用于该次登录，失败按原错误契约返回。AK/SK 由现有凭据解析流程提供。

## 4. 验证与验收

| 验证层 | 建议覆盖 |
| --- | --- |
| 签名单测 | 扩展 `tests/sdk/test_mss_signing.py`。覆盖保存原样的显式路径、两个省略字段的签名结果、查询参数和非空请求体。让某个显式路径带有原算法会剥离的前缀，验证显式路径优先。 |
| 配置契约 | 在 `tests/sdk/test_mss_sessions.py` 验证同一输入在生成的 JSON Schema 与运行时校验中结果一致，覆盖省略、合法路径及非法输入。用 `tests/console_platform/test_platforms_api.py` 的项目平台创建与更新入口覆盖保存、读取及拒绝。 |
| HTTP 与缓存 | 复用 `tests/sdk/platform_server.py` 的真实测试 HTTP 服务，分别指定它接收的 POST 路径和独立验签使用的路径。覆盖网关与直连、显式配置与省略、错误签名与 JSON 模式。用 `tests/sdk/test_platform_sliding_session.py` 的 Redis 隔离设施验证配置变更后以新签名重新登录。 |
| 人工验收 | [场景文档](mssw-login-sign-path.scenarios.md) 的 S-01、S-02 验证真实 SIT 和生产入口，E-01、E-02 验证输入和验签失败，B-01、B-02 验证已有配置和共用 Adapter 回归。 |

## 5. 发布依赖与规范

保存显式字段前，Console 后端、Runtime 和 Worker 需要已加载支持该字段的 Adapter 版本。旧版本会按现有 schema 拒绝未知字段。既有平台可先保留原配置，在新版本通过验收后按环境加入显式字段。

适用 `platform/harness-project-platform#RULE-platform-001`、`#RULE-001`、`#RULE-002`，`secret/harness-secret#RULE-secret-001`、`#RULE-002`、`#RULE-003`，以及 `test/harness-test#RULE-test-001`。真实验收需要对应入口的有效只读账号和可观察的登录请求记录。SIT 与生产的路由和验签口径以现场结果为准。
