"""Bind a workspace command to a single host-owned egress invocation."""
from dataclasses import replace

from muad_contracts.egress_identity import egress_operation_key

from .egress_ipc import InvocationEgressBroker, PlatformBaseURLLoader
from .host_egress_execution import HostEgressExecution
from .skill_access import SkillPlatformContext


async def workspace_scope(
    platform: SkillPlatformContext, host: HostEgressExecution, call_id: str,
    timeout_sec: float, loader: PlatformBaseURLLoader | None,
) -> tuple[SkillPlatformContext, InvocationEgressBroker]:
    invocation = await host.host_invocation(
        operation_key=egress_operation_key("TOOL_CALL", call_id), skill_key="workspace_shell",
    )
    broker = host.broker(invocation, deadline_seconds=timeout_sec, load_platform_base_urls=loader)
    return replace(platform, transport_factory=lambda verify: host.transport(
        invocation, verify=verify, on_limit=broker.note_limit,
    )), broker
