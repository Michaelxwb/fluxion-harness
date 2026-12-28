"""Deterministic advisory-lock identities shared by outbound writers and cleanup."""

from __future__ import annotations

import uuid

_OUTBOUND_LOCK_PREFIX = "artifact-outbound"


def output_artifact_lock_identity(tenant_id: str, storage_key: str) -> str:
    """PostgreSQL advisory-lock identity for one ``(tenant_id, storage_key)``."""
    return f"{_OUTBOUND_LOCK_PREFIX}:{tenant_id}:{storage_key}"


def logical_artifact_lock_identity(tenant_id: str, logical_file_id: uuid.UUID) -> str:
    """Serializes concurrent append versions of one Run artifact."""
    return f"run-artifact:{tenant_id}:{logical_file_id}"


__all__ = ["logical_artifact_lock_identity", "output_artifact_lock_identity"]
