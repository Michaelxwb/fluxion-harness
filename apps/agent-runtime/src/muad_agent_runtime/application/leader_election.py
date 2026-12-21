"""Runtime/Worker 共用的 Redis leader 原语与循环级租约包装（re-export）。"""

from muad_common.leader_election import (
    LEADER_KEY_PREFIX,
    LeaderElector,
    LeaderLease,
    LeaderUnavailable,
    NullLeaderElector,
    RedisLeaderElector,
    build_leader_elector,
    default_owner,
    leader_lease,
    run_leader_only,
)

DEFAULT_LEADER_TTL_MS = 30_000

__all__ = [
    "DEFAULT_LEADER_TTL_MS",
    "LEADER_KEY_PREFIX",
    "LeaderElector",
    "LeaderLease",
    "LeaderUnavailable",
    "NullLeaderElector",
    "RedisLeaderElector",
    "build_leader_elector",
    "default_owner",
    "leader_lease",
    "run_leader_only",
]
