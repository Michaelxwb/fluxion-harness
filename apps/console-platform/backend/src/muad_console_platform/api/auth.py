from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, Response
from muad_api import ApiResponse, ok
from sqlalchemy.ext.asyncio import AsyncSession

from ..application.audit_service import AuditActor, AuditService
from ..application.auth_service import AuthService
from ..application.dto import ConsoleAccountInfo, LoginRequest, PasswordChangeRequest
from ..infrastructure.db import get_session
from ..infrastructure.models.auth import ConsoleAccount
from .deps import AccountTenantId, CurrentAccount, get_source_ip
from .security import SESSION_COOKIE, clear_auth_cookies, new_csrf_token, set_auth_cookies

TenantId = AccountTenantId
Session = Annotated[AsyncSession, Depends(get_session)]

public_router = APIRouter(prefix="/api/v1/auth", tags=["auth"])
router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


def _account_payload(account: ConsoleAccount) -> dict[str, Any]:
    return ConsoleAccountInfo.model_validate(account).model_dump(mode="json")


@public_router.post("/login")
async def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    session: Session,
) -> ApiResponse[Any]:
    tenant_id = request.headers.get("X-Tenant-Id") or None
    account, token, session_ttl = await AuthService(session, tenant_id=tenant_id).login(
        payload.username,
        payload.password,
        get_source_ip(request),
    )
    # FEAT-08 / RULE-10：登录成功写审计，与 `last_login_at` 更新/会话插入同一事务；
    # actor 为账号自身（登录动作的发起者即该账号），载荷只含非敏感标识
    await AuditService(session).record_config_change(
        tenant_id=account.tenant_id,
        actor=AuditActor(account_id=account.id, source_ip=get_source_ip(request)),
        resource_type="CONSOLE_ACCOUNT",
        resource_id=account.id,
        action="LOGIN",
        before=None,
        after={"username": account.username, "role": account.role},
    )
    # Cookie `Max-Age` 与会话行 TTL 同源（都来自同一次平台设置读取）。
    # **先提交再下发 Cookie**：请求级 session 的 teardown 在响应发出之后才提交，若在此刻
    # 直接返回，客户端拿到令牌后的第一个请求可能查不到会话行（实测登录后立即建账号偶发
    # 401 UNAUTHORIZED）。会话令牌一旦交给客户端，就必须已经持久可见。
    default_locale = await AuthService(session, tenant_id=account.tenant_id).default_locale(
        account.tenant_id
    )
    await session.commit()
    set_auth_cookies(response, token, new_csrf_token(), int(session_ttl.total_seconds()))
    return ok(
        request.app.state.message_catalog,
        {**_account_payload(account), "default_locale": default_locale},
    )


@router.post("/logout")
async def logout(
    request: Request,
    response: Response,
    account: CurrentAccount,
    tenant_id: TenantId,
    session: Session,
) -> ApiResponse[Any]:
    token = request.cookies.get(SESSION_COOKIE, "")
    await AuthService(session, tenant_id=tenant_id).logout(token)
    # 会话撤销先落库，再清 Cookie：响应成功即代表服务端已经不认这个令牌。
    await session.commit()
    clear_auth_cookies(response)
    return ok(request.app.state.message_catalog, {"logged_out": True})


@router.get("/me")
async def me(request: Request, account: CurrentAccount, session: Session) -> ApiResponse[Any]:
    default_locale = await AuthService(session, tenant_id=account.tenant_id).default_locale(
        account.tenant_id
    )
    return ok(
        request.app.state.message_catalog,
        {**_account_payload(account), "default_locale": default_locale},
    )


@router.post("/password")
async def change_password(
    payload: PasswordChangeRequest,
    request: Request,
    account: CurrentAccount,
    tenant_id: TenantId,
    session: Session,
) -> ApiResponse[Any]:
    await AuthService(session, tenant_id=tenant_id).change_password(
        account.id,
        payload.current_password,
        payload.new_password,
    )
    return ok(request.app.state.message_catalog, {"changed": True})
