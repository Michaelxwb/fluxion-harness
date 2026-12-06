---
{
  "description": "前端服务层与拦截器",
  "next_rule": 6
}
---

# harness-frontend

## Rules

- [RULE-front-001] 前端 HTTP 调用只经服务层：共享 axios 实例与拦截器在 `src/api/client.ts`（`src/api/` 只承载共享客户端与鉴权），各模块的 service 位于 `modules/<module>/services/*.ts` 并 import 该实例；组件与 hooks 禁止裸用 axios/fetch，也禁止拿 `api` 实例自建请求。**HTTP 调用面**之外的 `api/client` 导出不在此禁令内——`apiErrorBody`/`newRequestId` 是无副作用的纯工具，组件可直接 import（现网多处，均为纯函数引用）。文案与词条规则见 RULE-i18n-001；列表/详情见 RULE-ui-001 与 RULE-ui-detail-001。

- [RULE-front-002] 前端展示与文件选择器使用的「允许上传格式」必须来自客户端配置投影，禁止在前端硬编码格式清单；投影字段缺失或非法时按配置非法显式失败，不回落猜测值。

- [RULE-front-003] 长等待必须有可见占位：Run 受理后、首个正文增量到达前，消息流里给出「正在思考」与已等待时长；首字到达即撤占位、不再显示耗时。计时锚点取服务端时间戳，走秒只发生在专用时钟钩子（清理时清除定时器），展示组件保持无状态、不自带定时器，流式输出期间不得有周期性重渲染。

- [RULE-004] 聊天工作区切换到任务中心时必须保留当前对话控制器及流式执行，任务中心请求以身份与查询 generation 隔离，旧响应不得覆盖新视图。调度 Draft 的预览是普通助手消息，确认/拒绝由后续 Run 的受门禁工具执行，用户只回复文本，不使用独立确认事件、卡片动作或 Run resume。任务中心只主动读取列表、详情与待处理，隐藏时停止刷新；所有 HTTP 与认证仍走共享客户端和模块服务层，成功操作后刷新服务端真相，不伪造最终状态。

- [RULE-005] 完成消息与历史同源合并：聊天完成消息（题干/预览/回执）经 `message.completed` 追加到消息列表，与历史消息按 `(run_id, seq)` 去重；刷新、重连与重放都不得重复渲染；收到完成消息后当前流式正文重置，后续增量从新气泡开始。

## Conventions

Semi `Upload` 选择的文件用**组件 state** 保存，不放入 Semi Form 字段：`onFileChange` 签名是 `(files: Array<File>) => void`（不是 FileItem，无 `fileInstance`）；未注册的 Form 字段用 `formApi.setValue` 不会进入 `onSubmit` values，导致提交时文件恒为空（05 导入 Modal 真实事故）。

✅：

```tsx
const [file, setFile] = useState<File | null>(null);
<Upload onFileChange={(files) => setFile(files[0] ?? null)} customRequest={() => undefined} />
```

❌：

```tsx
<Upload onFileChange={(files) => formApi.current?.setValue('file', files[0]?.fileInstance)} />
// files[0] 是 File 而非 FileItem；且 'file' 未注册为 Form 字段，submit values 不含它
```

`api/client.ts` 的拦截器契约（机器钉死在 `tests/frontend/test_api_client_contract.py`，改动拦截器前先读它）：

- **请求头固定三件**：`X-Locale`（当前语言，`currentLocale()`）、`X-Request-Id`（每次请求新生成）、`X-CSRF-Token`（读 `muad_csrf` cookie，缺失则不带头）。三件都由请求拦截器统一设置，业务代码不得自行添加或覆盖。机检：`tests/frontend/test_api_client_contract.py::test_e07_client_injects_locale_header`（`X-Locale` 注入）；三头同时发出另由 e2e `e2e/tests/console-auth.spec.ts` 的 S-09 断言。
- **`newRequestId()` 必须保留三级兜底**：`crypto.randomUUID` → `crypto.getRandomValues`（手搓 UUIDv4）→ `Date.now()+Math.random`。`crypto.randomUUID` 只在 secure context（https / localhost）存在，内网 `http://<IP>` 打开 Console 时它是 `undefined`。机检：`tests/frontend/test_api_client_contract.py::test_e07_request_id_has_fallback_when_random_uuid_is_unavailable`。

✅：走带兜底的生成器

```ts
config.headers['X-Request-Id'] = newRequestId();
```

❌：无条件直接 `crypto.randomUUID()`——非 secure context 下请求拦截器抛错，**全部 API 调用失败**

```ts
config.headers['X-Request-Id'] = crypto.randomUUID();
```

- **业务错误按展示责任提示并继续 reject 原始错误**：页面 GET 加载失败由内联错误态负责，依赖全局提示的 GET 动作显式传 `errorTip: 'always'`；写操作自动提示，已有内联错误的操作传 `errorTip: 'never'`。提示统一使用 `Tips` 与后端本地化 `msg`，会话探测避免启动期噪音。**`Tips` 是全站唯一的一次性动作反馈组件，位置固定为顶部居中**（`Tips.ts` 的 `top` 偏移 + Semi 默认居中容器），任何模块不得再写页面私有的 Toast 定位或提示条。✅ 打开编辑或范围弹窗失败有提示，页面错误不重复弹出；❌ 按 GET 一律静默却仍在调用方吞掉错误，或把错误码当文案展示，或按页面改 Tips 位置。机检：`tests/frontend/test_api_client_contract.py`、`tests/frontend/test_common_tips_contract.py`、`tests/frontend/test_capacity_webchat_chat_transport.py`、`tests/frontend/test_list_object_actions_contract.py`。
- **401 统一跳登录**：`/login?returnUrl=<encodeURIComponent(pathname + search)>`；**已在 `/login` 时不跳**（防重定向循环）。机检：`tests/frontend/test_api_client_contract.py::test_e09_unauthorized_redirects_to_login_with_return_url`。
- **组件层取错误码只走纯函数 `apiErrorBody(error)`**：先读 `error.response.data.code`，再回退 `error.code`，两者皆无返回 `null`。不要在组件里手工拼 `error.response?.data?.code`（`src/api/client.ts` 的 `apiErrorBody`，现网 18 个调用点）。
- **模块骨架是两件套**：`modules/<module>/services/<x>.ts`（该模块唯一的 HTTP 出口）+ `tests/frontend/test_<module>_contract.py`（**源码契约测试**：正则读源码断言结构与拦截器约定，而非渲染单测——本仓 `tests/frontend/` 现有 `*_contract.py`）。

**凭据入口仅 ADMIN（2026-09-28 落地）**：`ProjectPlatform` 的平台详情与用户详情的 `credentials` TabPane 都包在 `isAdmin && (`（`account?.role === 'ADMIN'`）门控内，非 ADMIN 不渲染该页签，自动切换到凭据 Tab 也受同一门控约束。这是「前端隐藏 + 后端 403 兜底」的前端一半；后端门控见 auth spec。

✅：页签在门控内

```tsx
{isAdmin && (
  <Tabs.TabPane itemKey="credentials" tab={t('platform.detail.credentials')}>
    <PlatformCredentialTab platform={platform} onChanged={props.onChanged} />
  </Tabs.TabPane>
)}
```

❌：页签无条件渲染，靠后端 403 兜底——非 ADMIN 会看到入口并点到报错

机检：`tests/frontend/test_platform_detail_contract.py::test_credentials_pane_is_admin_only`、`tests/frontend/test_user_credential_tab_contract.py::test_credentials_tab_is_admin_only`。

**共享壳层组件不得假定 `children` 非空**：props 声明为可选（`children?: ReactNode`）就必须容忍空值 —— 尤其**把 children 交给 Semi `Tabs` 之前必须判空**。`Tabs.getPanes()` 对 `null` children 返回 `null`，`TabBar.renderTabComponents` 随即 `list.map(...)` 抛 TypeError，**React 卸载整棵树**（2026-10-02 真实事故：`b2ea46e` 把 `<Modal>`（容忍 null children）换成 `DetailSideSheet`（无条件 `<Tabs>{children}</Tabs>`）后，关闭 mcp 内层「工具详情」面板即崩整页；全仓 `<Tabs>` 容器只有这一处，故这是共享组件的合约问题，不是某个调用方的写法问题）。

✅：仅在确有内容时才渲染容器

```tsx
const tabs =
  props.children === null || props.children === undefined ? null : (
    <Tabs type="line" activeKey={props.activeTab}>{props.children}</Tabs>
  );
```

❌：无条件渲染

```tsx
<Tabs type="line" activeKey={props.activeTab}>{props.children}</Tabs>
```

判空用**严格** `null`/`undefined`，不要用 falsy：实测 `React.Children.map` 对 `null`/`undefined` 返回 `null`/`undefined`（会崩），对 `false`/`''`/`0` 返回数组（不崩）—— 用 falsy 判定反而会顺手改掉 `{cond && <TabPane/>}` 今天**不崩**的行为，属多余语义变更。回归守卫：`e2e/tests/mcp-management/mcp-management.spec.ts` 的 S-06 在关闭内层面板后断言外层列表仍在（整树未被卸载）。机检：`tests/frontend/test_detail_sidesheet_contract.py` 钉住 props 与结构，但**判不出**这条语义（无法用模式判定 children 是否判空）。

> 机检覆盖边界：`scripts/check_frontend_api_usage.py` 目前只扫 `axios`/`fetch` 的裸用，**不覆盖**「import `api` 实例」这一类——RULE-front-001 的调用面禁令靠评审把关。若要机器兜底，可在该脚本补一条：除 `src/api/` 与 `services/` 外不得出现 `api.` 调用。

## Avoid

- 违反上述任一规则的实现必须修复；与此 Spec 冲突的文档以本 Spec 与 `docs/` V1.4 为准。

## Applied Deltas

- {"source":"2026-11-12/webchat-conversation-delete-and-attachment-formats/webchat-conversation-delete-and-attachment-formats.md#TASK-004#DELTA-001","op":"add","rule":"RULE-001","payload_sha256":"5d9972be3ef82291b5657546829895f7f55a211f128c63e39c7492d9ff3b12d0","at":"2026-11-12T16:21:37.941Z"}

- {"source":"2026-11-12/webchat-conversation-delete-and-attachment-formats/webchat-conversation-delete-and-attachment-formats.md#TASK-010#DELTA-001","op":"add","rule":"RULE-002","payload_sha256":"20a858aebf5fdca6adf167f444f0d842e681b728243c90237805ba60d3c30271","at":"2026-11-12T16:21:37.942Z"}

- {"source":"2026-11-15/scheduled-task-v2/scheduled-task-v2.md#TASK-026#DELTA-001","op":"add","rule":"RULE-004","payload_sha256":"a672b7a4c95e9decd1bbf79dac8bab2561db9544cf284cb31676bd7a48ef0493","at":"2026-11-16T05:09:15.752Z"}

- {"source":"2026-12-05/human-input-text-unification/human-input-text-unification.md#TASK-005#DELTA-001","op":"update","rule":"RULE-004","payload_sha256":"fbc2d0c12f84310059fba167db945d8b43fe4b96ad5810ad3b6113000569130c","at":"2026-12-06T05:54:12.484Z"}

- {"source":"2026-12-05/human-input-text-unification/human-input-text-unification.md#TASK-005#DELTA-002","op":"add","rule":"RULE-005","payload_sha256":"f24b51920607de261079933c1394694fff4af0fb05ffd8a18049d64b52c6193c","at":"2026-12-06T05:54:12.484Z"}
