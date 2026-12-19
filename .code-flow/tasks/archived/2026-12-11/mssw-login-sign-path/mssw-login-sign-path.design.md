---
{"description":"MSSW 登录请求路径与 HMAC 签名路径分离设计","design_template":"lite"}
---

# MSSW 登录请求路径与签名路径分离设计

> MOD-MSSW-LOGIN-SIGN-PATH-v0.5 · 2026-12-12 · 补录现场登录配置

## 1. 需求与范围

依据 [PRD v0.6](mssw-login-sign-path.prd.md) 的 US-01、FEAT-01。同一版本的 `mss-session` Adapter 支持生产网关和 SIT 直连。配置入口是 Console「项目平台 → 编辑 → 配置 JSON」，沿用项目平台现有的配置 API 和存储。

## 2. 配置契约

| 字段 | 适用范围 | 行为 |
| --- | --- | --- |
| Base URL 与 `session_endpoint` | 登录 POST | 按现有 URL 校验及拼接规则构造请求地址。 |
| `host_header` | 平台 HTTP 路由 | 指定 HTTP Host。连接地址仍取 Base URL。当前生产网关需要显式配置该字段。 |
| `login_sign_path` | MSSW HMAC 登录 | 必填。原样作为 HMAC 的路径部分。 |
| 省略 `login_sign_path` | MSSW HMAC 登录 | 执行期返回配置错误。 |

显式值必须是非空字符串。管理员填写服务端验签所用的路径。Console 校验字段值的类型和长度，运行时还检查 MSSW HMAC 是否填写。MSSP HMAC 继续走自身原有的路径规则，JSON 认证继续按当前请求头及请求体认证。

### SIT 直连

Base URL 填该环境的直连地址。已验证的 SIT 入口可以省略 `host_header`。把下面字段合并进现有平台配置，保留环境使用的 CSRF 和健康检查配置。

```json
{
  "branch_tag": "MSSW-ADAPTER",
  "auth_mode": "hmac",
  "session_endpoint": "/mss-auth-acl-service/v1/certification/login_agent",
  "login_sign_path": "/v1/certification/login_agent"
}
```

### 生产网关

Base URL 填 `http://mssp-nginx.mss-pro:8200`，在配置 JSON 中合并以下字段。2026-12-12 现场验证使用短签名路径，缺少 `host_header` 时 Session 获取返回 HTTP 302，补齐后登录成功。

```json
{
  "branch_tag": "MSSW-ADAPTER",
  "auth_mode": "hmac",
  "host_header": "inner.sangfor.com.cn",
  "session_endpoint": "/gateway/mss-auth-acl-service/v1/certification/login_agent",
  "login_sign_path": "/v1/certification/login_agent"
}
```

其他网关入口的 `login_sign_path` 以该入口的验签口径为准。2026-11-23 联调材料中带服务名的验签路径保留为历史案例。

## 3. 技术设计

| 位置 | 设计 |
| --- | --- |
| `adapter/mss_config.py` | 共享模型声明非空字符串字段。MSSP 和 JSON 模式可以省略，MSSW HMAC 省略时由 `settings` 返回配置错误。字段默认工厂避免 Console 示例填入无效空值。 |
| `adapter/mss.py` | `authenticate` 继续用 `session_endpoint` 构造登录 URL。HMAC 模式且 `branch_tag` 为 `MSSW-ADAPTER` 时，把显式路径传入签名函数。发送 POST 时使用已构造的登录 URL。 |
| `adapter/mss_signing.py` | `login_authorization` 使用显式路径签名。未传签名路径时沿用 MSSP 的网关处理。查询参数始终取自登录 URL，时间戳、请求体摘要及 Authorization 格式沿用当前规则。 |
| Console 配置与 Resolver | Console 用 Adapter schema 校验并保存 `adapter_config`。Resolver 将保存的配置交给 Runtime 和 Worker 共用的执行期平台访问层。现有 JSON 编辑器可输入新属性，默认配置示例仍可直接保存。 |
| Session 生命周期 | Session 保存整份平台配置。读取缓存时，现有 Adapter 校验会拒绝使用与当前配置不匹配的 Session，Session 管理器随即按当前配置登录。验收使用新的执行，因为同一执行复用已解析的平台配置。 |

登录失败沿用现有错误映射和脱敏规则。选择的签名路径用于该次登录，失败按原错误契约返回。AK/SK 由现有凭据解析流程提供。

## 4. 验证与验收

| 验证层 | 建议覆盖 |
| --- | --- |
| 签名单测 | 扩展 `tests/sdk/test_mss_signing.py`。覆盖保留原样的显式路径、MSSP 签名、查询参数和非空请求体。让某个显式路径带有原算法会剥离的前缀，验证显式路径优先。 |
| 配置契约 | 在 `tests/sdk/test_mss_sessions.py` 验证字段类型与非空约束，覆盖 MSSW HMAC 缺项时执行期报告配置错误。用 `tests/console_platform/test_platforms_api.py` 的项目平台创建与更新入口覆盖保存、读取及拒绝。 |
| HTTP 与缓存 | 复用 `tests/sdk/platform_server.py` 的真实测试 HTTP 服务，分别指定它接收的 POST 路径和独立验签使用的路径。覆盖旧网关验签保留服务名前缀、SIT 服务端验签使用短路径、缺项、错误签名与 JSON 模式。用 `tests/sdk/test_platform_sliding_session.py` 的 Redis 隔离设施验证配置变更后以新签名重新登录。 |
| 人工验收 | [场景文档](mssw-login-sign-path.scenarios.md) 的 S-01、S-02 验证真实 SIT 和生产入口，E-01、E-02 验证输入和验签失败，B-01、B-02 验证必填配置和共用 Adapter 回归。 |

## 5. 发布依赖与规范

保存显式字段前，Console 后端、Runtime 和 Worker 需要已加载支持该字段的 Adapter 版本。旧版本会按现有 schema 拒绝未知字段。升级时同步在 SIT 和生产 MSSW 平台补齐签名路径。缺少字段期间，MSSW HMAC 获取 Session 会返回配置错误。

适用 `platform/harness-project-platform#RULE-platform-001`、`#RULE-001`、`#RULE-002`，`secret/harness-secret#RULE-secret-001`、`#RULE-002`、`#RULE-003`，以及 `test/harness-test#RULE-test-001`。真实验收需要对应入口的有效只读账号和可观察的登录请求记录。SIT 与生产的路由和验签口径以现场结果为准。
