# TASK-020 · MSSWWEB 共享契约静态核对

2026-12-29 核对 018 `master.json` 选定的 Git tree A `be7adde51` 与 B `59de187e1`。两树的 `apps/im-gateway` 同为 `3adaeac641`，`packages` 同为 `74fd90d6c2`，`docs/operations/bff-agent-integration.md` 同为 `b30650606a`。应用差异限于 Runtime 四处、Worker 两处、Console 审计查询一处。以下为静态依据，正式复核由主流程记录。浏览器主验 WebChat，不推定外部断言签发、BFF 转发、客户端或真实交付通过。

| 核对点 | A 与 B 共同约定及符号 | 测试依据 |
|---|---|---|
| 入口 | Gateway `main.py:mount_webchat_surfaces` 为内置 `/api/v1/webchat` 与启用后的 `/api/v1/msswweb` 挂同一聊天路由。通知中心三条路由仅挂 WebChat。 | `test_msswweb_surface.py` 的 `test_both_surfaces_mount_chat_routes`、`test_notifications_only_on_webchat_surface` |
| 身份和错误 | `api/deps.py:get_chat_credentials` 对外仅认平台配置的断言头，默认 `soc-token`。Cookie、Authorization 不替代断言。内置面用 Cookie 与 `X-Chat-Context`。缺断言 401，跨部署租户 403。可信断言下的权限查询 `describe_identity` 可返回 200 和 `allowed=false`。 | `test_msswweb_chat_auth.py` 的 `test_assertion_surface_ignores_session_cookie_and_authorization`、`test_gate_rejects_cross_tenant_assertion_principal`、`test_identity_returns_200_with_allowed_false_instead_of_raising` |
| 提交与取消 | `WebchatService` 建会话 201、发消息 202。各操作分别保留原 `Idempotency-Key`。重试消息保留 `message_id`、显式会话与上传引用。`webchat_core._run_request` 传实际通道和入口。停止绑定原 Run，非本人隐藏为 404。 | `test_msswweb_surface.py` 的 `test_run_request_carries_surface_channel`、`test_msswweb_cancel_foreign_run_is_hidden_as_not_found`，Runtime 的 `test_msswweb_cross_entry_conversation.py` |
| SSE | `_resume_cursor` 取 `after_seq` 与 `Last-Event-ID` 的较大值。坏头 422、游标过期 410、超前 400。`PUBLIC_STREAM_EVENT_TYPES` 映射正文、阶段、工具、文件、终态和错误，过滤后可发 checkpoint。`ChatStreamGuard` 复核原凭据，过期停流。 | `test_msswweb_chat_auth.py` 的 `test_stream_guard_stops_assertion_stream_at_expires_at`。补充查 `test_capacity_webchat_gateway_sse.py` 的 B-261 游标用例 |
| 任务 | `build_task_center_router` 共用 11 条路由，含待回答、计划、执行、动作、下载与草稿确认。授权来自 `TaskCenterService._scope`，确认记录各自来源。仅内置面支持用 `include_agents=1` 附带筛选选项。 | `test_async_task_center.py`。补充查 `test_scheduled_v2_surface_contract.py` 的 `test_handler_sets_differ_only_by_prefix`、`test_both_surfaces_share_agent_scope` |
| 文件和持库边界 | `WebchatArtifactService.open_download` 按会话与 checksum，`TaskCenterService.open_artifact` 按执行归属、version 与 checksum。Runtime 核权并解析引用后由 Gateway 读取共享文件，`download_response` 返回 no-store、nosniff，隐藏存储键。两树 Gateway 源码和依赖声明均未检出 SQLAlchemy、asyncpg、psycopg、Alembic 或 DATABASE_URL。Gateway 仍使用 Redis 与共享存储。 | `test_capacity_webchat_artifact_download.py` 的 B-255 核权、跨用户、坏字节及无持库用例，`tests/architecture/test_im_gateway_boundaries.py::test_gateway_does_not_hold_a_database` |

**E-05 建议补验的共同边界**　甲创建应答丢失，乙先在该会话发送，再由甲用原键重试。Runtime `RunService._find_conversation_replay` 读取当前会话，`api/runs.py:create_conversation` 返回 `conversation_view`。若此时 `last_seq > 0`，Gateway `WebchatService.create_conversation` 的零序号检查会报 `COMMON_INTERNAL_ERROR`。直接向 Runtime 重放只核对会话身份不足以覆盖此路径。未实测，不能归因为 B 引入。
