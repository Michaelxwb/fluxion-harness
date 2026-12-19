---
{"description":"MSSW 登录请求路径与签名路径人工验收场景","requirement":"mssw-login-sign-path"}
---

# MSSW 登录请求路径与签名路径验收场景

现场使用同一版本的 Console、Runtime 和 Worker，并准备相应平台的只读凭据。选择已声明对应平台的只读 Skill。在 Skill 执行环境中使用实际平台标识运行 `session-manager`。验收记录保留构建版本、环境、登录请求路径、TraceId 和操作结果。

## S-01 SIT 直连获取新 Session

**负责** MSSW SIT 联调人员与 Fluxion 测试人员。

**前置** SIT 直连入口可访问。Console 有可编辑的 MSSW 平台和只读凭据。

1. 打开 Console 中 SIT 的 MSSW 项目平台，核对 Base URL，合并[直连配置](mssw-login-sign-path.design.md#sit-直连)并保存。
2. 在新执行中运行 `session-manager refresh --platform <平台标识>`，再用 `session-manager get-state --platform <平台标识>` 获取登录态。
3. 执行该 Skill 的一次只读业务查询，按 TraceId 核对 SIT 新登录记录。

**预期** 登录 POST 到达 `/mss-auth-acl-service/v1/certification/login_agent`，服务端验签通过，登录态可用且查询返回业务结果。

**现场确认（2026-12-12）** 测试环境省略 `host_header` 可以获取登录态。

## S-02 生产网关获取新 Session

**负责** 生产环境验证人员与 Fluxion 测试人员。

**前置** 生产网关可访问。验证人员具备编辑目标验收平台及执行只读查询的权限。

1. 核对生产 Base URL，合并[网关配置](mssw-login-sign-path.design.md#生产网关)并保存。确认配置 JSON 包含 `"host_header": "inner.sangfor.com.cn"`。
2. 在新执行中运行 `session-manager refresh --platform <平台标识>`，再用 `session-manager get-state --platform <平台标识>` 获取登录态。
3. 执行该 Skill 的一次只读业务查询，按 TraceId 核对生产网关的新登录记录。

**预期** 登录 POST 到达 `/gateway/mss-auth-acl-service/v1/certification/login_agent`，服务端验签通过，登录态可用且查询返回业务结果。

**现场确认（2026-12-12）** 生产缺少 `host_header` 时返回 HTTP 302。保持签名路径和请求路径，补齐 Host 后获得登录态。只读业务查询结果本次未记录。

## E-01 拒绝显式空值或非字符串

**负责** Fluxion 测试人员。

**前置** Console 有一条可编辑的测试平台，已保存合法配置。

1. 在「配置 JSON」中将 `login_sign_path` 分别改成空字符串、`null` 和数字。每次单独尝试保存。
2. 重新打开平台，查看已保存的配置。

**预期** 各次保存均返回配置校验错误，重新打开时可见最近一次保存成功的配置。

## E-02 签名路径与服务端验签口径不一致

**负责** Fluxion 测试人员与 SIT 联调人员。

**前置** 使用独立 SIT 验收平台。按 S-01 取得了一份有效 Session，服务端按短路径验签。

1. 保持 `session_endpoint`，把 `login_sign_path` 改成同一路由的带前缀路径并保存。
2. 启动新执行，直接运行 `session-manager get-state --platform <平台标识>`。
3. 恢复 S-01 的签名路径，在新执行中再次获取登录态并跑一次只读查询。

**预期** 步骤 2 发起新的登录 POST，请求仍到达原入口。服务端拒绝错误签名，用户收到登录失败结果。恢复配置后登录与只读查询成功。

## B-01 MSSW HMAC 缺少签名路径

**负责** Fluxion 测试人员。

**前置** 准备独立 MSSW HMAC 验收平台，已按 S-01 验证登录。

1. 从验收平台的配置 JSON 删除 `login_sign_path` 并保存。
2. 在新执行中获取 Session，核对返回结果和测试平台登录记录。
3. 恢复 S-01 的配置并刷新 Session。

**预期** 缺少字段时，获取 Session 返回配置错误，测试平台未收到新的登录请求。恢复配置后刷新成功。

## B-02 共用适配器的认证回归

**负责** Fluxion 测试人员。

**前置** 准备已有 MSSP HMAC 测试平台和已有 MSSW JSON 认证测试平台，配有有效只读测试凭据。

1. 在两个平台上分别以原有配置启动一次新执行，刷新 Session。
2. 分别执行一次已知的只读查询。

**预期** 两个现有认证模式均取得可用 Session，并返回预期业务结果。
