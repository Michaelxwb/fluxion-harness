import hashlib
import json
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from argon2 import PasswordHasher
from argon2.exceptions import Argon2Error, InvalidHashError
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts.platform_settings import AuthSettings
from muad_logging import get_logger
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.models.auth import ROLE_ADMIN, ROLE_BUILDER, ConsoleAccount, ConsoleSession
from ..infrastructure.models.control import SkillImportIdempotency
from ..infrastructure.repositories.console_account_repository import ConsoleAccountRepository
from ..infrastructure.repositories.console_session_repository import ConsoleSessionRepository
from .platform_settings_service import PlatformSettingsService

ROLES = (ROLE_ADMIN, ROLE_BUILDER)

_PASSWORD_HASHER = PasswordHasher()
_logger = get_logger(__name__)
_DUMMY_HASH = _PASSWORD_HASHER.hash("muad-console-timing-equalizer")


def hash_password(password: str) -> str:
    return _PASSWORD_HASHER.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _PASSWORD_HASHER.verify(password_hash, password)
    except (Argon2Error, InvalidHashError):
        return False


def hash_session_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class ResolvedConsoleSession:
    account: ConsoleAccount
    renewed_ttl: timedelta | None = None


class AuthService:
    def __init__(self, session: AsyncSession, tenant_id: str | None) -> None:
        self._session = session
        self._tenant_id = tenant_id
        self._accounts = ConsoleAccountRepository(session)
        self._sessions = ConsoleSessionRepository(session)

    async def login(
        self,
        username: str,
        password: str,
        source_ip: str | None,
    ) -> tuple[ConsoleAccount, str, timedelta]:
        """登录成功返回 `(账号, 会话令牌, 会话时长)`：时长供 Cookie `Max-Age` **同源**使用。"""
        account = await self._find_login_account(username)
        if account is None:
            verify_password(_DUMMY_HASH, password)
            raise AppError(ErrorCode.INVALID_CREDENTIALS)
        now = datetime.now(UTC)
        if not account.enabled:
            verify_password(_DUMMY_HASH, password)
            raise AppError(ErrorCode.INVALID_CREDENTIALS)
        if account.locked_until is not None and account.locked_until > now:
            raise AppError(ErrorCode.ACCOUNT_LOCKED)
        # 租户取自**账号**（不信任请求头）：认证策略是安全策略操作，按当前生效值走。
        policy = await self._auth_policy(account.tenant_id)
        if not verify_password(account.password_hash, password):
            await self._register_failure(account, now, policy)
            raise AppError(ErrorCode.INVALID_CREDENTIALS)
        account.failed_attempts = 0
        account.locked_until = None
        account.last_login_at = now
        account.update_time = now
        token = secrets.token_urlsafe(32)
        ttl = timedelta(hours=policy.session_ttl_hours)
        session_row = ConsoleSession(
            account_id=account.id,
            token_hash=hash_session_token(token),
            issued_at=now,
            expires_at=now + ttl,
            last_seen_at=now,
            source_ip=source_ip,
        )
        await self._sessions.add(session_row)
        return account, token, ttl

    async def _auth_policy(self, tenant_id: str) -> AuthSettings:
        """当前生效的认证策略（`auth` 分组），直接读平台设置——不引入新缓存或 TTL。"""
        snapshot = await PlatformSettingsService(self._session).read_current(tenant_id)
        return snapshot.settings.auth

    async def default_locale(self, tenant_id: str) -> str:
        """平台组装消息/接口 msg 的默认语言；读取失败回落目录默认，不阻断会话。"""
        try:
            snapshot = await PlatformSettingsService(self._session).read_current(tenant_id)
        except Exception as exc:  # noqa: BLE001 - 语言读取失败不能阻断登录/恢复
            _logger.warning(
                "console_default_locale_unavailable tenant=%s error=%s",
                tenant_id,
                type(exc).__name__,
            )
            return "zh-CN"
        return snapshot.settings.locale.default_locale

    def _require_tenant(self) -> str:
        if not self._tenant_id:
            raise RuntimeError("tenant is required for this operation")
        return self._tenant_id

    async def _find_login_account(self, username: str) -> ConsoleAccount | None:
        if self._tenant_id:
            account = await self._accounts.find_by_username(self._require_tenant(), username)
        else:
            candidates = await self._accounts.find_by_username_global(username)
            account = candidates[0] if len(candidates) == 1 else None
            if len(candidates) > 1:
                _logger.warning("console_login_ambiguous_username candidates=%s", len(candidates))
        if account is None:
            return None
        return await self._accounts.get_for_update(account.tenant_id, account.id)

    async def _register_failure(self, account: ConsoleAccount, now: datetime, policy: AuthSettings) -> None:
        account.failed_attempts += 1
        if account.failed_attempts >= policy.max_failed_attempts:
            account.failed_attempts = 0
            account.locked_until = now + timedelta(minutes=policy.lock_duration_minutes)
        account.update_time = now
        await self._session.commit()

    async def resolve_session(self, token: str) -> ResolvedConsoleSession:
        now = datetime.now(UTC)
        row = await self._sessions.find_by_token_hash(hash_session_token(token))
        if row is None or row.revoked_at is not None or row.expires_at <= now:
            raise AppError(ErrorCode.UNAUTHORIZED)
        account = await self._accounts.get(row.account_id)
        if account is None or not account.enabled:
            raise AppError(ErrorCode.UNAUTHORIZED)
        # 滑动阈值是**派生值**（本会话签发时的 TTL/2，即 `expires_at - issued_at`），不是独立设置项。
        # 只有真要续期时才读当前平台设置：改会话时长只影响之后**签发/续期**的会话，
        # 不追改已签发会话的到期时间；普通请求（未到续期点）不引入任何设置读。
        issued_ttl = row.expires_at - row.issued_at
        renewed_ttl = None
        if row.expires_at - now < issued_ttl / 2:
            policy = await self._auth_policy(account.tenant_id)
            renewed_ttl = timedelta(hours=policy.session_ttl_hours)
            row.issued_at = now
            row.expires_at = now + renewed_ttl
        row.last_seen_at = now
        row.update_time = now
        await self._session.flush()
        return ResolvedConsoleSession(account, renewed_ttl)

    async def logout(self, token: str) -> None:
        row = await self._sessions.find_by_token_hash(hash_session_token(token))
        if row is None or row.revoked_at is not None:
            return
        row.revoked_at = datetime.now(UTC)
        row.update_time = row.revoked_at
        await self._session.flush()

    async def create_account(
        self,
        *,
        username: str,
        password: str,
        display_name: str,
        role: str = ROLE_BUILDER,
        idempotency_key: str | None = None,
    ) -> tuple[ConsoleAccount, bool]:
        """创建账号；带 `idempotency_key` 时按 RULE-api-002 幂等（同 key 同指纹重放**不重复建号**）。

        返回 `(account, replayed)`：调用方据此决定是否写审计——重放没有产生新变更，故不写新审计。
        """
        if role not in ROLES:
            raise AppError(ErrorCode.COMMON_BAD_REQUEST)
        tenant_id = self._require_tenant()
        policy = await self._auth_policy(tenant_id)
        # 密码短于平台策略（`auth.min_password_length`）属**输入校验**：与 `change_password`
        # 同码 `COMMON_VALIDATION_ERROR`（422）。DTO 只守绝对下界 `MIN_PASSWORD_LENGTH_FLOOR`（8），
        # 故两桶（<8 由 DTO、8..策略-1 由服务层）都收敛到 422。
        if len(password) < policy.min_password_length:
            raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
        fingerprint = account_fingerprint(tenant_id, username, display_name, role)
        if idempotency_key:
            await _lock_account_idempotency(self._session, tenant_id, idempotency_key)
            replay = await self._replay_account(tenant_id, idempotency_key, fingerprint)
            if replay is not None:
                return replay, True
        if await self._accounts.find_by_username(tenant_id, username) is not None:
            raise AppError(ErrorCode.ACCOUNT_USERNAME_EXISTS, message_args={"username": username})
        account = ConsoleAccount(
            tenant_id=tenant_id,
            username=username,
            display_name=display_name,
            password_hash=hash_password(password),
            role=role,
        )
        try:
            created = await self._accounts.add(account)
        except IntegrityError as exc:
            raise AppError(ErrorCode.ACCOUNT_USERNAME_EXISTS, message_args={"username": username}) from exc
        if idempotency_key:
            await self._record_account(tenant_id, idempotency_key, fingerprint, created)
        return created, False

    async def _replay_account(
        self, tenant_id: str, idempotency_key: str, fingerprint: str
    ) -> ConsoleAccount | None:
        """同 key 同指纹 → 返回首次创建的账号；同 key 异指纹 → `IDEMPOTENCY_MISMATCH`。"""
        record = await self._session.scalar(
            select(SkillImportIdempotency).where(
                SkillImportIdempotency.tenant_id == tenant_id,
                SkillImportIdempotency.idempotency_key == idempotency_key,
                SkillImportIdempotency.endpoint == ACCOUNT_IDEMPOTENCY_ENDPOINT,
                SkillImportIdempotency.is_deleted.is_(False),
            )
        )
        if record is None:
            return None
        if record.request_fingerprint != fingerprint:
            raise AppError(ErrorCode.IDEMPOTENCY_MISMATCH)
        return await self._accounts.get(uuid.UUID(str(record.response_json["id"])))

    async def _record_account(
        self, tenant_id: str, idempotency_key: str, fingerprint: str, account: ConsoleAccount
    ) -> None:
        self._session.add(
            SkillImportIdempotency(
                tenant_id=tenant_id,
                idempotency_key=idempotency_key,
                endpoint=ACCOUNT_IDEMPOTENCY_ENDPOINT,
                request_fingerprint=fingerprint,
                response_json={
                    "id": str(account.id),
                    "username": account.username,
                    "display_name": account.display_name,
                    "role": account.role,
                },
            )
        )
        await self._session.flush()

    async def change_password(
        self,
        account_id: uuid.UUID,
        current_password: str,
        new_password: str,
    ) -> None:
        # 按 id 在本 session 内重新加载：调用方持有的可能是会话校验器（另一个 session）返回的对象
        account = await self._accounts.get(account_id)
        if account is None or not account.enabled:
            raise AppError(ErrorCode.UNAUTHORIZED)
        if not verify_password(account.password_hash, current_password):
            raise AppError(ErrorCode.INVALID_CREDENTIALS)
        policy = await self._auth_policy(account.tenant_id)
        if len(new_password) < policy.min_password_length:
            raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
        account.password_hash = hash_password(new_password)
        account.failed_attempts = 0
        account.locked_until = None
        account.update_time = datetime.now(UTC)
        await self._session.flush()

    async def list_accounts(self, *, page: int, page_size: int) -> tuple[list[ConsoleAccount], int]:
        tenant_id = self._require_tenant()
        accounts = await self._accounts.list(
            tenant_id, limit=page_size, offset=(page - 1) * page_size
        )
        total = await self._accounts.count(tenant_id)
        return accounts, total

    async def has_any_account(self) -> bool:
        """本租户（`self._tenant_id`）是否存在账号：启动自检按默认租户判定，而非全库。

        全库判定会让任一租户有账号就掩盖掉「默认租户无账号 ⇒ 无法登录」的静默故障。
        """
        return await self._accounts.count(self._require_tenant()) > 0

ACCOUNT_IDEMPOTENCY_ENDPOINT = "/api/v1/accounts"
FINGERPRINT_PREFIX = "sha256:"


def account_fingerprint(tenant_id: str, username: str, display_name: str, role: str) -> str:
    """创建账号请求的规范化指纹（口径同 channel_service：sort_keys + 紧凑分隔符）。"""
    canonical = json.dumps(
        {
            "endpoint": ACCOUNT_IDEMPOTENCY_ENDPOINT,
            "tenant_id": tenant_id,
            "username": username,
            "display_name": display_name,
            "role": role,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return FINGERPRINT_PREFIX + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def _lock_account_idempotency(session: AsyncSession, tenant_id: str, key: str) -> None:
    """同一 (tenant, key, endpoint) 串行化，避免并发重复建号。"""
    digest = hashlib.sha256(
        f"{tenant_id}|{key}|{ACCOUNT_IDEMPOTENCY_ENDPOINT}".encode()
    ).digest()
    lock_key = int.from_bytes(digest[:8], "big", signed=True)
    await session.execute(select(func.pg_advisory_xact_lock(lock_key)))
