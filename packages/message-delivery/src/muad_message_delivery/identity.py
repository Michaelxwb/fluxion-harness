"""Stable delivery identities shared by every delivery caller.

Wire formats are frozen: changing any of these strings changes persisted idempotency
keys. `muad_contracts.delivery` owns the regex validation; this module owns construction
and the human-question parse.
"""

from __future__ import annotations

import uuid

HUMAN_KEY_PREFIX = "human:"


def run_terminal_key(run_id: uuid.UUID) -> str:
    """One Run has one terminal delivery key."""
    return f"run:{run_id}:terminal"


def run_message_key(run_id: uuid.UUID, message_id: uuid.UUID | str) -> str:
    """One independently addressable Run message; a new id allows a new send."""
    return f"run:{run_id}:message:{message_id}"


def run_waiting_message_key(run_id: uuid.UUID, interrupt_id: uuid.UUID) -> str:
    """Waiting-input message key: one interrupt, one message."""
    return run_message_key(run_id, interrupt_id)


def run_waiting_delivery_key(run_id: uuid.UUID, interrupt_id: uuid.UUID) -> str:
    """Channel-notification delivery key for a waiting interrupt."""
    return f"run:{run_id}:waiting-input:{interrupt_id}"


def run_artifact_key(run_id: uuid.UUID, artifact_id: uuid.UUID) -> str:
    """One artifact explicitly delivered inside a Run."""
    return f"run:{run_id}:{artifact_id}"


def execution_final_key(task_id: uuid.UUID) -> str:
    """One Task execution has one final result."""
    return f"execution:{task_id}:final"


def execution_message_key(task_id: uuid.UUID, message_id: uuid.UUID | str) -> str:
    """One independently addressable Task message."""
    return f"execution:{task_id}:message:{message_id}"


def human_question_key(interaction_id: uuid.UUID) -> str:
    """One human interaction has one question delivery."""
    return f"{HUMAN_KEY_PREFIX}{interaction_id}"


def interaction_id_from_key(delivery_key: str) -> uuid.UUID | None:
    """Parse a human-question key; return None for every other identity."""
    if not delivery_key.startswith(HUMAN_KEY_PREFIX):
        return None
    try:
        return uuid.UUID(delivery_key.removeprefix(HUMAN_KEY_PREFIX))
    except ValueError:
        return None


def task_result_key(task_id: uuid.UUID) -> str:
    """Task-result inbox key (channel_notification.delivery_key)."""
    return f"task:{task_id}:final"


__all__ = [
    "HUMAN_KEY_PREFIX",
    "execution_final_key",
    "execution_message_key",
    "human_question_key",
    "interaction_id_from_key",
    "run_artifact_key",
    "run_message_key",
    "run_terminal_key",
    "run_waiting_delivery_key",
    "run_waiting_message_key",
    "task_result_key",
]
