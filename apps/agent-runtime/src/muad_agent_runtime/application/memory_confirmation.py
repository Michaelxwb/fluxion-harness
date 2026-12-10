"""Stage an unconfirmed candidate from a trusted submission; pause after the round."""

from __future__ import annotations

import asyncio
from typing import Literal, NoReturn
from uuid import UUID, uuid4

from muad_agent_core.agent.continuation import RunnerCheckpoint
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts.memory import RememberMemoryInput
from muad_contracts.platform_settings import MemoryPolicySettings
from muad_contracts.tasks import ContractModel
from muad_logging import get_logger
from sqlalchemy.exc import SQLAlchemyError

from ..infrastructure.db import SessionFactory
from .async_tools.continuation_service import ExecutionIdentity
from .checkpoint import suspend_memory_confirmation
from .memory_explicit_command import (
    MemorySavedReceipt,
    matches_user_command,
    save_user_command,
)
from .memory_observability import after_commit, observe
from .memory_proposals import (
    _existing_target,
    _prompt,
    _proposal,
    _scope_epoch,
    confirmation_source,
    ensure_no_memory_confirmation,
    locked_confirmation_execution,
)
from .memory_suspension import MEMORY_CONFIRMATION_REASON, MemorySuspendRequest
from .memory_write import validate_memory_input_v2
from .suspension_slot import SuspensionSlot

logger = get_logger(__name__)


class MemoryProposalReceipt(ContractModel):
    saved: Literal[False] = False
    confirmation_required: Literal[True] = True
    proposal_id: UUID


class MemoryConfirmationService:
    def __init__(
        self,
        factory: SessionFactory,
        identity: ExecutionIdentity,
        *,
        submission_id: UUID,
        settings: MemoryPolicySettings | None = None,
        credential_canaries: tuple[str, ...] = (),
        timezone: str = "UTC",
        locale: str = "zh-CN",
        suspension_slot: SuspensionSlot | None = None,
    ) -> None:
        self._factory, self._identity, self._submission_id = factory, identity, submission_id
        self._settings, self._canaries = settings or MemoryPolicySettings(), credential_canaries
        self._timezone = timezone
        self._locale = locale
        self._slot = suspension_slot
        self._pending: MemorySuspendRequest | None = None
        self._lock = asyncio.Lock()

    @property
    def suspend_request(self) -> MemorySuspendRequest | None:
        return self._pending

    async def propose(
        self, candidate: RememberMemoryInput, *, call_id: str
    ) -> MemoryProposalReceipt | MemorySavedReceipt:
        async with self._lock:
            if self._pending is not None:
                raise AppError(ErrorCode.MEMORY_CONFIRMATION_PENDING)
            if not self._settings.write_enabled:
                raise AppError(ErrorCode.FORBIDDEN)
            if not call_id.strip():
                raise AppError(ErrorCode.MEMORY_CONFIRMATION_INVALID)
            candidate = RememberMemoryInput.model_validate(candidate.model_dump(mode="json"))
            validate_memory_input_v2(candidate, credential_canaries=self._canaries)
            if self._slot is not None:
                await self._slot.claim("memory_confirmation")
            request: MemorySuspendRequest | None = None
            saved: MemorySavedReceipt | None = None
            cancelled = False
            try:
                async with self._factory.begin() as session:
                    await ensure_no_memory_confirmation(session, self._identity)
                    run, _, now, cancelled = await locked_confirmation_execution(session, self._identity)
                    if not cancelled:
                        event = await confirmation_source(session, run, self._submission_id)
                        if matches_user_command(event, candidate):
                            after_commit(
                                session, "memory_confirmation_total", labels={"outcome": "CONFIRMED"}
                            )
                            saved = await save_user_command(
                                self._factory,
                                session,
                                run,
                                event,
                                self._identity,
                                candidate,
                                self._settings,
                                self._canaries,
                            )
                        else:
                            epoch = await _scope_epoch(session, run)
                            expected_version, target = await _existing_target(session, run, candidate)
                            proposal = _proposal(candidate, run, event, epoch, now, expected_version)
                            proposal_id = uuid4()
                            request = MemorySuspendRequest(
                                interrupt_id=proposal_id,
                                reason=MEMORY_CONFIRMATION_REASON,
                                prompt=_prompt(
                                    proposal_id, proposal, now, target=target, timezone=self._timezone
                                ),
                                text_prompt=_prompt(
                                    proposal_id,
                                    proposal,
                                    now,
                                    target=target,
                                    timezone=self._timezone,
                                    for_text_channel=True,
                                    locale=self._locale,
                                ),
                                proposal=proposal,
                            )
                            after_commit(
                                session, "memory_confirmation_total", labels={"outcome": "PROPOSED"}
                            )
            except AppError:
                if self._slot is not None:
                    await self._slot.release("memory_confirmation")
                raise
            except SQLAlchemyError as exc:
                if self._slot is not None:
                    await self._slot.release("memory_confirmation")
                self._database_error(exc)
            if cancelled:
                if self._slot is not None:
                    await self._slot.release("memory_confirmation")
                raise AppError(ErrorCode.TASK_OPERATION_CANCELLED)
            if saved is not None:
                if self._slot is not None:
                    await self._slot.release("memory_confirmation")
                return saved
            if request is None:  # 正常路径不会发生；不留下一个占着槽位的幽灵
                if self._slot is not None:
                    await self._slot.release("memory_confirmation")
                raise AppError(ErrorCode.MEMORY_CONFIRMATION_INVALID)
            self._pending = request
            return MemoryProposalReceipt(proposal_id=request.interrupt_id)

    async def suspend(self, progress: RunnerCheckpoint) -> None:
        async with self._lock:
            request = self._pending
            if request is None:
                raise ValueError("no memory confirmation staged")
            try:
                await suspend_memory_confirmation(self._factory, self._identity, request, progress)
            except SQLAlchemyError as exc:
                self._database_error(exc)
            self._pending = None

    def _database_error(self, exc: SQLAlchemyError) -> NoReturn:
        observe("memory_confirmation_total", labels={"outcome": "ERROR"})
        logger.warning(
            "memory confirmation transaction failed",
            extra={
                "tenant_id": self._identity.tenant_id,
                "run_id": str(self._identity.run_id),
                "error_type": type(exc).__name__,
            },
        )
        raise AppError(ErrorCode.COMMON_INTERNAL_ERROR) from None
