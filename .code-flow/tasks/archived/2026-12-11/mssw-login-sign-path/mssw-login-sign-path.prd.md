# MSSW 登录请求路径与签名路径分离 PRD

> PRD-2026-12-11-01 · v0.6 · 补录现场登录配置

## 1. 文档控制

| 版本 | 日期 | 变更描述 |
| --- | --- | --- |
| v0.1 | 2026-12-11 | 核对原改动，拟定开关、缺省行为和验收条件 |
| v0.2 | 2026-12-11 | 按最新讨论调整为可选的鉴权入口路径 |
| v0.3 | 2026-12-11 | 分开配置实际登录路径和 HMAC 签名路径，补充 PR #42 前后入口的验收 |
| v0.4 | 2026-12-11 | 将签名路径校验简化为可省略的非空字符串 |
| v0.5 | 2026-12-11 | 升级时同步补齐 MSSW HMAC 的签名路径，删除隐式去前缀规则 |
| v0.6 | 2026-12-12 | 记录现场验证的生产 Host 和签名路径 |

## 2. 背景与目标

当前 Fluxion 使用项目平台的 Base URL 和 `session_endpoint` 组成登录 POST 的 URL。HMAC 签名从该 URL 推导签名路径，现有规则覆盖网关路径和 PR #42 增加的 MSSW 直连路径。Session 健康检查使用 `health_endpoint`，Skill 的业务路径由 Skill 自身选择。

目标是让管理员按项目平台独立配置实际登录路径和参与签名的路径。同一版本应支持 PR #42 前的生产网关入口和 PR #42 后的 SIT 直连入口，现有 MSSW HMAC 平台在升级时同步补齐签名路径。

## 3. 用户与场景

| 编号 | 用户故事 | 优先级 |
| --- | --- | --- |
| US-01 | 作为项目平台管理员，我希望在 Console「项目平台 → 编辑 → 配置 JSON」独立设置 MSSW 登录请求路径和签名路径，以便同一版本连接生产网关和 SIT 直连入口并获取 Session。 | P0 |

## 4. 功能需求

### FEAT-01 MSSW HMAC 登录签名路径配置

MSSW HMAC 登录必须配置 `login_sign_path`。实际登录 POST 由平台 Base URL 和 `session_endpoint` 决定，HMAC 原样使用签名路径。查询参数和请求体沿用当前签名规则。MSSP HMAC 沿用原有网关签名规则。

| 环境 | `session_endpoint` | `login_sign_path` | `host_header` |
| --- | --- | --- | --- |
| 当前生产网关 | `/gateway/mss-auth-acl-service/v1/certification/login_agent` | `/v1/certification/login_agent` | `inner.sangfor.com.cn` |
| SIT 直连，PR #42 补充支持 | `/mss-auth-acl-service/v1/certification/login_agent` | `/v1/certification/login_agent` | 可省略 |

验收条件

- [ ] Console 校验签名路径字段的字符串类型和非空约束。MSSW HMAC 缺少字段时，执行期报告配置错误，且没有登录请求。
- [ ] 同一构建验证网关和直连两种请求路径。测试服务独立校验所配置的 HMAC 路径并返回登录 Cookie，客户端取得可用 Session。
- [ ] 两个 MSSW 入口使用显式签名路径登录。填写带前缀的签名路径时，HMAC 按所填路径计算，POST 地址取 `session_endpoint`。
- [ ] 添加、修改或移除签名配置后，下次获取登录态使用当前配置，旧配置生成的缓存 Session 失效。
- [ ] MSSP 现有 HMAC 登录及 MSSW 现有 JSON 登录通过回归。签名失败沿用现有错误契约。
- [ ] 分别在生产网关和 SIT 直连的目标环境获取新 Session，并各完成一次只读业务请求。

## 6. 范围与边界

范围覆盖 Console 项目平台配置 JSON、MSSW HMAC 签名和登录态获取。AK/SK 由现有凭据提供。健康检查取 `health_endpoint`，登录前启用 CSRF 时取 `csrf_endpoint`，业务路径由 Skill 指定。

## 7. 依赖与评审项

现场验收需要可访问的生产网关与 SIT 直连入口、具备只读权限的有效凭据，以及各入口对应的 Host 和签名路径。上表记录已验证的登录配置，Base URL 见对应环境的设计示例。

## 8. Existing Spec Constraints

| Spec/Rule | 约束 | 对范围或验收的影响 | 状态 |
| --- | --- | --- | --- |
| `platform/harness-project-platform#RULE-platform-001` | 适配器负责认证与 Session，Redis 缓存可重建。 | FEAT-01 应通过实际 Session 获取验证配置生效。 | applied |
| `secret/harness-secret#RULE-secret-001` | AK/SK 由平台凭据管理，禁止进入日志或审计快照。 | FEAT-01 新增的公共配置承载签名路径。 | applied |
| `secret/harness-secret#RULE-002`、`secret/harness-secret#RULE-003` | 适配器鉴权错误沿用凭据与会话材料脱敏规则。 | FEAT-01 的登录失败沿用现有错误契约。 | applied |
| `test/harness-test#RULE-test-001` | 单测覆盖规则，集成测试覆盖关键流程，人工验收使用真实构建及目标服务。 | FEAT-01 分别验证签名、配置到 Session 的链路及真实 MSSW 只读请求。 | applied |
