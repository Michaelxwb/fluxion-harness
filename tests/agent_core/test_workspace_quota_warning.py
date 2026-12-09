"""80% warning is a pure comparison over the usage already read for admission."""

from __future__ import annotations

import pytest
from muad_agent_core.sandbox.workspace import (
    WorkspaceQuotaExceeded,
    WorkspaceQuotaPolicy,
    WorkspaceQuotaWarning,
    WorkspaceUsage,
)

pytestmark = pytest.mark.unit


def _policy() -> WorkspaceQuotaPolicy:
    return WorkspaceQuotaPolicy(workspace_bytes=1000, user_bytes=2000, file_limit=100)


def test_workspace_size_warning_starts_at_80_percent() -> None:
    policy = _policy()

    assert policy.warning(WorkspaceUsage(799, 10), WorkspaceUsage(799, 10)) is None

    warning = policy.warning(WorkspaceUsage(800, 10), WorkspaceUsage(800, 10))

    assert isinstance(warning, WorkspaceQuotaWarning)
    assert warning.reason == "workspace_size"
    assert warning.ratio == pytest.approx(0.8)
    assert warning.workspace.size_bytes == 800
    assert warning.limits is policy


def test_file_and_user_dimensions_are_reported() -> None:
    policy = _policy()

    files = policy.warning(WorkspaceUsage(1, 80), WorkspaceUsage(1, 80))
    user_size = policy.warning(WorkspaceUsage(1, 1), WorkspaceUsage(1600, 1))
    user_files = policy.warning(WorkspaceUsage(1, 1), WorkspaceUsage(1, 80))

    assert files is not None and files.reason == "workspace_files"
    assert user_size is not None and user_size.reason == "user_size"
    assert user_files is not None and user_files.reason == "user_files"


def test_most_constrained_dimension_wins() -> None:
    policy = _policy()

    warning = policy.warning(WorkspaceUsage(900, 10), WorkspaceUsage(100, 90))

    assert warning is not None
    assert warning.reason == "workspace_size"
    assert warning.ratio == pytest.approx(0.9)


def test_warning_never_exceeds_a_limit() -> None:
    policy = _policy()

    # The blocking path is still ensure_allowed; warning only describes a legal usage.
    with pytest.raises(WorkspaceQuotaExceeded):
        policy.ensure_allowed(WorkspaceUsage(1001, 0), WorkspaceUsage(1001, 0))
