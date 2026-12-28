"""Compose the Run's tools, named context and complete-round confirmation port once."""

from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from muad_contracts.memory import MemoryResumeRef
from muad_contracts.platform_settings import MemoryPolicySettings

from ..infrastructure.db import SessionFactory
from .async_tools.continuation_service import ExecutionIdentity
from .memory_cache import MemoryCandidateCache
from .memory_commands import MemoryWriteContext
from .memory_confirmation import MemoryConfirmationService
from .memory_context import MemoryContextLoader
from .memory_injection_log import MemoryInjectionLog
from .memory_queries import MemoryQueries, MemoryReadScope
from .memory_service import MemoryService
from .memory_tools import MemoryToolSet
from .suspension_slot import SuspensionSlot


@dataclass(frozen=True, slots=True)
class RunMemory:
    loader: MemoryContextLoader
    tools: MemoryToolSet
    confirmation: MemoryConfirmationService | None


def create_run_memory(
    factory: SessionFactory,
    *,
    scope: MemoryReadScope,
    run_id: UUID,
    settings: MemoryPolicySettings,
    query: str,
    identity: ExecutionIdentity | None,
    submission_id: UUID | None,
    credential_canaries: tuple[str, ...],
    resume_ref: MemoryResumeRef | None,
    conversation_id: UUID | None = None,
    min_score: float = 0.35,
    preference_items: int = 3,
    preference_bytes: int = 512,
    learning_enabled: bool = True,
    initial_task_family: str | None = None,
    timezone: str = "UTC",
    locale: str = "zh-CN",
    recent_user_texts: tuple[str, ...] = (),
    suspension_slot: SuspensionSlot | None = None,
    reserve_human: Callable[[str], bool] | None = None,
    release_human: Callable[[str], None] | None = None,
) -> RunMemory:
    if identity is not None and (identity.tenant_id, identity.run_id) != (scope.tenant_id, run_id):
        raise ValueError("memory execution identity must match the Run")
    queries = MemoryQueries(factory)
    cache = MemoryCandidateCache(queries, scope=scope, run_id=run_id)
    attribution = (
        MemoryInjectionLog(
            factory,
            tenant_id=scope.tenant_id,
            conversation_id=conversation_id,
            run_id=run_id,
        )
        if conversation_id is not None
        else None
    )
    loader = MemoryContextLoader(
        cache,
        settings=settings,
        query=query,
        task_state_ref=resume_ref,
        on_attribution=attribution.record if attribution is not None else None,
        min_score=min_score,
        preference_items=preference_items,
        preference_bytes=preference_bytes,
        learning_enabled=learning_enabled,
        recent_user_texts=recent_user_texts,
    )
    if initial_task_family is not None:
        loader.set_task_family(initial_task_family)
    confirmation = None
    if identity is not None and submission_id is not None:
        confirmation = MemoryConfirmationService(
            factory,
            identity,
            submission_id=submission_id,
            settings=settings,
            credential_canaries=credential_canaries,
            timezone=timezone,
            locale=locale,
            suspension_slot=suspension_slot,
            reserve_human=reserve_human,
            release_human=release_human,
        )
    context = MemoryWriteContext(
        tenant_id=scope.tenant_id,
        user_id=scope.user_id,
        actor_type="USER",
        actor_id=str(scope.user_id),
        source_run_id=run_id,
        settings=settings,
        credential_canaries=credential_canaries,
    )
    tools = MemoryToolSet(
        service=MemoryService(factory),
        queries=queries,
        context=context,
        loader=loader,
        confirmation=confirmation,
    )
    return RunMemory(loader, tools, confirmation)
