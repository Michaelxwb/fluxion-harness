"""生产 Pod 内只读探针：Redis 模型控制面部署前置检查。

直接从 Pod 的环境变量读取连接配置（与 Runtime / Worker / Console 相同）：
    REDIS_URL, REDIS_MODE（standalone|cluster）, REDIS_CLUSTER_SEEDS（逗号分隔）

检查内容：
1) Redis 版本、拓扑（cluster 3M3R/槽位）、持久化（AOF/RDB）、淘汰策略 maxmemory_policy；
2) 账号 ACL：模型控制/Lua 所需命令与 key/channel 覆盖情况（绝不打印密码/hash）；
3) Lua 兼容性：redis.call('TIME')、replicate_commands、EVALSHA、同 slot 多 key；
4) WAIT 实测：同一条连接上 EVAL 写入后执行 WAIT，记录返回与耗时；
5) EVALSHA 小样本延迟（可选 --iterations）。

只做临时测试 key（`muad:modelctl:{probe:<uuid>}:...`，PX 60s，结束时清理）；
不执行 ACL SETUSER、CONFIG SET 或其他写配置操作。

用法（Pod 内，无需仓库路径）：
    python3 probe_runtime_redis_control.py
    python3 probe_runtime_redis_control.py --strict
    python3 probe_runtime_redis_control.py --url 'redis://...' --mode cluster --seeds host:port,...
"""
# ruff: noqa: E501

from __future__ import annotations

import argparse
import fnmatch
import os
import statistics
import sys
import time
import uuid
from urllib.parse import SplitResult, unquote, urlsplit

try:
    import redis
    from redis.cluster import ClusterNode, RedisCluster
except ImportError:
    print("缺少依赖 redis-py：Pod 镜像中应已安装 redis，请确认 python3 -c 'import redis'", file=sys.stderr)
    raise SystemExit(2) from None


REQUIRED_COMMANDS = [
    # 模型控制 Lua / 状态 key
    "+eval",
    "+evalsha",
    "+script|load",
    "+get",
    "+set",
    "+del",
    "+exists",
    "+pexpire",
    "+expire",
    "+hget",
    "+hset",
    "+hdel",
    "+hincrby",
    "+hmget",
    "+hgetall",
    "+zadd",
    "+zrem",
    "+zrangebyscore",
    "+zremrangebyscore",
    "+zcount",
    "+zcard",
    "+sadd",
    "+srem",
    "+sismember",
    "+scard",
    "+smembers",
    # Lua 内时间、阻塞等待
    "+time",
    "+wait",
    "+info",
    # leader / wake / cancel hint
    "+setex",
    "+publish",
    "+subscribe",
    "+lpush",
    "+rpop",
    "+brpop",
]

#: 设计中的 key 命名空间（用于 ACL key pattern 覆盖检查）。
KEY_SAMPLES = [
    "muad:modelctl:tenant-x:meta",
    "muad:modelctl:tenant-x:lease:00000000-0000-0000-0000-000000000000",
    "muad:modelctl:tenant-x:cap:KEY:00000000-0000-0000-0000-000000000000",
    "muad:modelctl:tenant-x:active:expiry",
    "muad:modelctl:tenant-x:unknown:index",
    "muad:workspace:tenant-x:draft-lease:owner:agent:draft",
    "muad:run:cancel:00000000-0000-0000-0000-000000000000",
]
CHANNEL_SAMPLES = [
    "muad:task:wakeup",
    "muad:webchat.notifications",
]

#: 临时测试 key 的 hash tag：同 slot，方便在 Cluster 上做多 key Lua。
_TAG_PREFIX = "muad:modelctl:{probe:"


def _norm(value: object) -> str:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    return str(value)


def _parse_url(url: str) -> tuple[SplitResult, int, str | None, str | None, bool]:
    parts = urlsplit(url)
    if parts.scheme not in ("redis", "rediss"):
        raise ValueError("REDIS_URL 必须使用 redis:// 或 rediss://")
    if not parts.hostname:
        raise ValueError("REDIS_URL 缺少 host")
    username = unquote(parts.username) if parts.username else None
    password = unquote(parts.password) if parts.password else None
    return parts, parts.port or 6379, username, password, parts.scheme == "rediss"


def _parse_seeds(raw: str) -> list[tuple[str, int]]:
    seeds: list[tuple[str, int]] = []
    for item in raw.split(","):
        value = item.strip()
        if not value:
            continue
        if value.startswith("["):
            host, sep, port_text = value.partition("]:")
            if not sep:
                raise ValueError(f"非法 Redis seed: {value!r}")
            host = host[1:]
        else:
            host, sep, port_text = value.rpartition(":")
            if not sep:
                raise ValueError(f"非法 Redis seed: {value!r}")
            if not host or ":" in host:
                raise ValueError(f"非法 Redis seed: {value!r}")
        if not port_text.isdigit() or not 1 <= int(port_text) <= 65535:
            raise ValueError(f"非法 Redis seed: {value!r}")
        seeds.append((host, int(port_text)))
    return seeds


def _connect(
    host: str,
    port: int,
    *,
    username: str | None,
    password: str | None,
    tls: bool,
    timeout: float,
    db: int = 0,
) -> redis.Redis:
    return redis.Redis(
        host=host,
        port=port,
        db=db,
        username=username,
        password=password,
        ssl=tls,
        socket_timeout=timeout,
        socket_connect_timeout=timeout,
        decode_responses=True,
    )


def _parse_acl_fields(raw: object) -> dict[str, object]:
    """`ACL GETUSER` 返回统一成 dict，忽略 passwords 段，不输出密码哈希。"""
    fields: dict[str, object] = {}
    if isinstance(raw, dict):
        for key, value in raw.items():
            fields[_norm(key).lower()] = value
    elif isinstance(raw, (list, tuple)):
        index = 0
        while index + 1 < len(raw):
            fields[_norm(raw[index]).lower()] = raw[index + 1]
            index += 2
    return fields


def _as_list(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (bytes, bytearray, str)):
        return [_norm(value)]
    if isinstance(value, dict):
        return [_norm(item) for item in value]
    try:
        return [_norm(item) for item in value]  # type: ignore[union-attr]
    except TypeError:
        return [_norm(value)]


def _command_string(fields: dict[str, object]) -> str:
    value = fields.get("commands")
    if isinstance(value, (bytes, bytearray, str)):
        return _norm(value)
    return " ".join(_as_list(value))


def _missing_commands(command_str: str) -> list[str]:
    if not command_str:
        return list(REQUIRED_COMMANDS)
    low = command_str.lower()
    if "+@all" in low or "allcommands" in low:
        return []
    missing: list[str] = []
    for required in REQUIRED_COMMANDS:
        name = required.lstrip("+")
        if required.lower() in low:
            continue
        if name in {"eval", "evalsha", "script|load"} and "+@scripting" in low:
            continue
        if name in {"get", "hget", "hmget", "hgetall", "exists", "zrangebyscore", "zcount", "zcard", "scard", "smembers", "sismember", "time"} and "+@read" in low:
            continue
        if name in {"set", "setex", "del", "pexpire", "expire", "hset", "hdel", "hincrby", "zadd", "zrem", "zremrangebyscore", "sadd", "srem"} and "+@write" in low:
            continue
        missing.append(required)
    return missing


def _pattern_covers(sample_key: str, patterns: list[str]) -> bool:
    for pattern in patterns:
        text = pattern.strip()
        if text in ("~*", "*"):
            return True
        if not text.startswith("~"):
            continue
        if fnmatch.fnmatchcase(sample_key, text[1:]):
            return True
        prefix = text[1:].rstrip("*")
        if prefix and sample_key.startswith(prefix):
            return True
    return False


def _channel_covers(channel: str, patterns: list[str]) -> bool:
    for pattern in patterns:
        text = pattern.strip()
        if text in ("&*", "*"):
            return True
        if not text.startswith("&"):
            continue
        if fnmatch.fnmatchcase(channel, text[1:]):
            return True
    return False


def _safe_error(exc: BaseException, password: str | None) -> str:
    message = f"{type(exc).__name__}: {exc}"
    if password:
        message = message.replace(password, "***")
    return message[:500]


def _node_lines(cluster_nodes: object) -> list[dict[str, object]]:
    nodes: list[dict[str, object]] = []
    for line in _norm(cluster_nodes).splitlines():
        parts = line.strip().split()
        if len(parts) < 8:
            continue
        address = parts[1].split("@", 1)[0]
        if ":" not in address:
            continue
        host, _, port_text = address.rpartition(":")
        if not port_text.isdigit():
            continue
        flags = set(parts[2].split(","))
        if "noaddr" in flags:
            continue
        slots: list[tuple[int, int]] = []
        for token in parts[8:]:
            if "-" in token:
                left, _, right = token.partition("-")
                if left.isdigit() and right.isdigit():
                    slots.append((int(left), int(right)))
            elif token.isdigit():
                slots.append((int(token), int(token)))
        nodes.append(
            {
                "id": parts[0],
                "host": host,
                "port": int(port_text),
                "master": "master" in flags,
                "replica": "slave" in flags,
                "failed": "fail" in flags,
                "slots": slots,
                "master_id": parts[3] if "master" not in flags else None,
            }
        )
    return nodes


def _parse_colon_lines(raw: object) -> dict[str, str]:
    if isinstance(raw, dict):
        return {_norm(key): _norm(value) for key, value in raw.items()}
    text = _norm(raw)
    parsed: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep:
            parsed[key.strip()] = value.strip()
    return parsed


def _key_for_master(
    seed_connection: redis.Redis,
    master: dict[str, object],
    *,
    label: str,
) -> str:
    """为指定 master 选一个实际落在其槽位范围内的临时 key（Cluster KEYSLOT 验证）。"""
    ranges = master.get("slots") or []
    if not ranges:
        return f"{_TAG_PREFIX}{uuid.uuid4().hex}}}:{label}"
    for _ in range(256):
        key = f"{_TAG_PREFIX}{uuid.uuid4().hex}}}:{label}"
        slot = int(seed_connection.execute_command("CLUSTER", "KEYSLOT", key))
        if any(int(start) <= slot <= int(end) for start, end in ranges):  # type: ignore[union-attr]
            return key
    raise RuntimeError(f"未能为 {master.get('host')}:{master.get('port')} 找到本节点槽位的 key")


def _summarize_info(
    host: str,
    port: int,
    connection: redis.Redis,
) -> dict[str, object]:
    result: dict[str, object] = {"label": f"{host}:{port}"}
    for section in ("server", "memory", "persistence", "replication", "cluster", "stats"):
        try:
            info = connection.info(section)
            result[section] = info
        except Exception as exc:  # noqa: BLE001
            result[section] = {"error": _safe_error(exc, None)}
    result["config"] = {}
    for name in (
        "appendonly",
        "appendfsync",
        "maxmemory-policy",
        "min-replicas-to-write",
        "min-replicas-max-lag",
    ):
        try:
            value = connection.execute_command("CONFIG", "GET", name)
            if isinstance(value, dict):
                result["config"][name] = value.get(name)  # type: ignore[index]
            elif isinstance(value, (list, tuple)) and len(value) >= 2:
                result["config"][name] = _norm(value[1])  # type: ignore[index]
        except Exception as exc:  # noqa: BLE001
            result["config"][name] = f"unavailable ({_safe_error(exc, None)[:80]})"
    return result


def _lua_time_probe(
    connection: redis.Redis,
    key: str,
) -> dict[str, object]:
    plain = (
        "local t = redis.call('TIME')\n"
        "redis.call('SET', KEYS[1], t[1], 'PX', 60000)\n"
        "return t[1]\n"
    )
    replicated = (
        "if redis.replicate_commands then redis.replicate_commands() end\n"
        "local t = redis.call('TIME')\n"
        "redis.call('SET', KEYS[1], t[1], 'PX', 60000)\n"
        "return t[1]\n"
    )
    results: dict[str, object] = {}
    for name, script in (("plain", plain), ("replicate_commands", replicated)):
        try:
            value = connection.execute_command("EVAL", script, 1, key)
            results[name] = {"ok": True, "value": _norm(value)}
        except Exception as exc:  # noqa: BLE001
            results[name] = {"ok": False, "error": _safe_error(exc, None)}
        finally:
            try:
                connection.execute_command("DEL", key)
            except Exception:  # noqa: BLE001
                pass
    return results


def _lua_info_probe(connection: redis.Redis, key: str) -> dict[str, object]:
    """验证 Lua 内可读取 INFO server（用于 run_id 变化检测），并返回 run_id。"""
    script = (
        "local info = redis.call('INFO', 'server')\n"
        "redis.call('SET', KEYS[1], '1', 'PX', 60000)\n"
        "local run_id = string.match(info, 'run_id:([0-9a-f]+)')\n"
        "if not run_id then return redis.error_reply('run_id not found') end\n"
        "return run_id\n"
    )
    try:
        value = connection.execute_command("EVAL", script, 1, key)
        return {"ok": True, "run_id": _norm(value)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": _safe_error(exc, None)}
    finally:
        try:
            connection.execute_command("DEL", key)
        except Exception:  # noqa: BLE001
            pass


def _same_slot_eval_probe(
    client: redis.Redis | RedisCluster,
    tag: str,
) -> dict[str, object]:
    first = f"{_TAG_PREFIX}{tag}}}:a"
    second = f"{_TAG_PREFIX}{tag}}}:b"
    script = (
        "redis.call('SET', KEYS[1], '1', 'PX', 60000)\n"
        "redis.call('SET', KEYS[2], '2', 'PX', 60000)\n"
        "return redis.call('GET', KEYS[1]) .. redis.call('GET', KEYS[2])\n"
    )
    try:
        value = client.execute_command("EVAL", script, 2, first, second)
        return {"ok": True, "value": _norm(value)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": _safe_error(exc, None)}
    finally:
        for key in (first, second):
            try:
                client.execute_command("DEL", key)
            except Exception:  # noqa: BLE001
                pass


def _cross_slot_probe(client: RedisCluster) -> dict[str, object]:
    script = "return 1"
    key_a = f"{_TAG_PREFIX}a}}:a"
    key_b = f"{_TAG_PREFIX}b}}:b"
    try:
        client.execute_command("EVAL", script, 2, key_a, key_b)
        return {"ok": False, "detail": "cross-slot EVAL 意外成功（拓扑可能不是 Cluster）"}
    except Exception as exc:  # noqa: BLE001
        text = _safe_error(exc, None)
        low = text.lower()
        rejected = "crossslot" in low or "cross slot" in low or "same key slot" in low or "same slot" in low
        return {"ok": rejected, "detail": text}


def _wait_probe(
    connection: redis.Redis,
    key: str,
    *,
    timeout_ms: int,
) -> dict[str, object]:
    script = (
        "redis.call('SET', KEYS[1], '1', 'PX', 60000)\n"
        "return 1\n"
    )
    started = time.perf_counter()
    try:
        connection.execute_command("EVAL", script, 1, key)
        replicas = connection.execute_command("WAIT", 1, timeout_ms)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return {"ok": True, "replicas": int(replicas or 0), "elapsed_ms": round(elapsed_ms, 3)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": _safe_error(exc, None)}
    finally:
        try:
            connection.execute_command("DEL", key)
        except Exception:  # noqa: BLE001
            pass


def _evalsha_probe(
    client: redis.Redis | RedisCluster,
    key: str,
    *,
    iterations: int,
) -> dict[str, object]:
    script = "return redis.call('GET', KEYS[1])\n"
    try:
        client.execute_command("SET", key, "1", "PX", 60000)
        sha = _norm(client.script_load(script))
        # 首次调用确保脚本已加载，并覆盖 NOSCRIPT fallback 路径。
        _norm(client.evalsha(sha, 1, key))
        timings: list[float] = []
        for _ in range(max(0, iterations)):
            started = time.perf_counter()
            client.evalsha(sha, 1, key)
            timings.append((time.perf_counter() - started) * 1000.0)
        result: dict[str, object] = {"ok": True, "sha": sha, "samples": len(timings)}
        if timings:
            result["p50_ms"] = round(statistics.median(timings), 4)
            result["p99_ms"] = round(
                sorted(timings)[min(len(timings) - 1, int(len(timings) * 0.99))], 4
            )
        return result
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": _safe_error(exc, None)}
    finally:
        try:
            client.execute_command("DEL", key)
        except Exception:  # noqa: BLE001
            pass


def _print_node_summary(summary: dict[str, object], password: str | None) -> None:
    label = summary["label"]
    server = summary.get("server") or {}
    memory = summary.get("memory") or {}
    persistence = summary.get("persistence") or {}
    replication = summary.get("replication") or {}
    cluster = summary.get("cluster") or {}
    stats = summary.get("stats") or {}
    config = summary.get("config") or {}
    print(f"  [{label}]")
    if isinstance(server, dict) and server.get("error"):
        print(f"    server info unavailable: {server['error']}")
        return
    print(
        "    version={version} mode={mode} role={role} connected_slaves={slaves} "
        "min_good_slaves={good}".format(
            version=(server or {}).get("redis_version"),
            mode=(server or {}).get("redis_mode"),
            role=(replication or {}).get("role"),
            slaves=(replication or {}).get("connected_slaves"),
            good=(replication or {}).get("min_slaves_good_slaves", "n/a"),
        )
    )
    print(
        "    maxmemory={maxmemory} policy={policy} used_memory={used} "
        "appendonly={appendonly} aof_enabled={aof_enabled} appendfsync={fsync}".format(
            maxmemory=(memory or {}).get("maxmemory"),
            policy=(memory or {}).get("maxmemory_policy"),
            used=(memory or {}).get("used_memory_human"),
            appendonly=(config or {}).get("appendonly"),
            aof_enabled=(persistence or {}).get("aof_enabled"),
            fsync=(config or {}).get("appendfsync"),
        )
    )
    print(
        "    rdb_last_status={rdb} aof_last_bgrewrite={aof_bg} aof_last_write={aof_w} "
        "evicted_keys={evicted} rejected_connections={rejected}".format(
            rdb=(persistence or {}).get("rdb_last_bgsave_status"),
            aof_bg=(persistence or {}).get("aof_last_bgrewrite_status"),
            aof_w=(persistence or {}).get("aof_last_write_status"),
            evicted=(stats or {}).get("evicted_keys"),
            rejected=(stats or {}).get("rejected_connections"),
        )
    )
    if cluster and not cluster.get("error"):
        print(
            "    cluster_state={state} slots_assigned={slots} known_nodes={known}".format(
                state=cluster.get("cluster_state"),
                slots=cluster.get("cluster_slots_assigned"),
                known=cluster.get("cluster_known_nodes"),
            )
        )
    if replication and replication.get("role") == "slave":
        print(
            "    master={master_host}:{master_port} link={link}".format(
                master_host=replication.get("master_host"),
                master_port=replication.get("master_port"),
                link=replication.get("master_link_status"),
            )
        )
    if config:
        print(
            "    config: min-replicas-to-write={mrw} min-replicas-max-lag={mrl} "
            "(CONFIG GET 不可用时显示 unavailable)".format(
                mrw=(config or {}).get("min-replicas-to-write"),
                mrl=(config or {}).get("min-replicas-max-lag"),
            )
        )


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="只读探测 Pod 内 Redis 模型控制面部署前置条件")
    parser.add_argument("--url", default=None, help="覆盖 REDIS_URL")
    parser.add_argument("--mode", default=None, choices=["standalone", "cluster"], help="覆盖 REDIS_MODE")
    parser.add_argument("--seeds", default=None, help="覆盖 REDIS_CLUSTER_SEEDS")
    parser.add_argument("--timeout", type=float, default=3.0, help="连接/命令超时秒数")
    parser.add_argument("--wait-timeout-ms", type=int, default=300, help="WAIT 超时毫秒数")
    parser.add_argument("--iterations", type=int, default=100, help="EVALSHA 延迟采样次数（0 关闭）")
    parser.add_argument("--strict", action="store_true", help="把 WARN 也视为失败退出")
    args = parser.parse_args(argv)

    url = args.url or os.environ.get("REDIS_URL", "")
    mode = (args.mode or os.environ.get("REDIS_MODE", "standalone") or "standalone").strip().lower()
    seeds_raw = args.seeds or os.environ.get("REDIS_CLUSTER_SEEDS", "")
    if not url:
        print("缺少 REDIS_URL（也可用 --url 指定）", file=sys.stderr)
        return 2
    try:
        parts, port, username, password, tls = _parse_url(url)
        host = parts.hostname or ""
        seeds = _parse_seeds(seeds_raw) if seeds_raw.strip() else [(host, port)]
        path_db = parts.path.strip("/")
        url_db = int(path_db) if path_db.isdigit() else 0
    except ValueError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 2
    if mode not in ("standalone", "cluster"):
        print(f"非法 REDIS_MODE={mode!r}，应为 standalone 或 cluster", file=sys.stderr)
        return 2

    failures: list[str] = []
    warnings: list[str] = []

    def check(name: str, ok: bool, detail: str = "", *, warn_only: bool = False) -> None:
        if ok:
            print(f"[PASS] {name}{(' - ' + detail) if detail else ''}")
            return
        tag = "WARN" if warn_only else "FAIL"
        print(f"[{tag}] {name}{(' - ' + detail) if detail else ''}")
        (warnings if warn_only else failures).append(name)

    print(f"模式：{mode}  DB={parts.path or '/0'}  目标={host}:{port}  (密码/凭据不输出)")
    print()

    seed_conn: redis.Redis | None = None
    client: redis.Redis | RedisCluster | None = None
    try:
        # 先用 direct seed 做连通性和拓扑发现，ACL 可能禁止 RedisCluster 的某些元命令。
        seed_conn = _connect(
            seeds[0][0], seeds[0][1], username=username, password=password, tls=tls,
            timeout=args.timeout, db=0 if mode == "cluster" else url_db,
        )
        ping_ok = bool(seed_conn.ping())
        check("redis ping", ping_ok, f"seed={seeds[0][0]}:{seeds[0][1]}")

        server = seed_conn.info("server")
        actual_mode = str(server.get("redis_mode") or "").lower()
        version = str(server.get("redis_version") or "")
        check("redis 模式与 REDIS_MODE 一致", actual_mode == mode, f"REDIS_MODE={mode} redis_mode={actual_mode}")
        print(f"  redis_version={version}  redis_mode={actual_mode}")

        nodes: list[dict[str, object]] = []
        if mode == "cluster":
            if parts.path.strip("/") not in ("", "0"):
                check("cluster 模式 DB 必须为 0", False, f"REDIS_URL path={parts.path}")
            cluster_raw = seed_conn.execute_command("CLUSTER", "INFO")
            cluster_info = _parse_colon_lines(cluster_raw)
            nodes = _node_lines(seed_conn.execute_command("CLUSTER", "NODES"))
            cluster_state = cluster_info.get("cluster_state", "")
            slots_assigned = int(cluster_info.get("cluster_slots_assigned") or 0)
            if not cluster_info:
                slots_assigned = sum(
                    int(end) - int(start) + 1
                    for node in nodes
                    if node.get("master")
                    for start, end in node.get("slots", [])  # type: ignore[union-attr]
                )
            check("cluster_state=ok", cluster_state == "ok", f"state={cluster_state or 'unknown'}")
            check("cluster 槽位全覆盖", slots_assigned == 16384, f"{slots_assigned}/16384")
            primaries = [node for node in nodes if node.get("master")]
            replicas = [node for node in nodes if node.get("replica")]
            print(f"  cluster 节点：{len(primaries)} masters + {len(replicas)} replicas")
            master_hosts = {node["id"]: f"{node['host']}:{node['port']}" for node in primaries}
            print(
                "  masters: "
                + ", ".join(
                    f"{node['host']}:{node['port']}(slots={sum(int(end) - int(start) + 1 for start, end in node.get('slots', []))})"
                    for node in primaries
                )
            )
            print(
                "  replicas: "
                + (
                    ", ".join(
                        f"{node['host']}:{node['port']}->{master_hosts.get(str(node.get('master_id')), node.get('master_id'))}"
                        for node in replicas
                    )
                    or "(none)"
                )
            )
            check("存在 master 节点", len(primaries) >= 1, f"masters={len(primaries)}")
            check(
                "每个 master 至少配置一个 replica",
                all(any(node.get("master_id") == master["id"] for node in replicas) for master in primaries),
                f"masters={len(primaries)} replicas={len(replicas)}",
                warn_only=True,
            )
        else:
            nodes = [{"id": "standalone", "host": host, "port": port, "master": True, "replica": False, "failed": False, "slots": []}]

        # 逐节点信息
        print()
        print("=== 节点信息 ===")
        node_summaries: list[dict[str, object]] = []
        for node in nodes:
            node_host = str(node["host"])
            node_port = int(node["port"])
            conn = None
            try:
                conn = _connect(
                    node_host, node_port, username=username, password=password, tls=tls,
                    timeout=args.timeout, db=0 if mode == "cluster" else url_db,
                )
                conn.ping()
                summary = _summarize_info(node_host, node_port, conn)
                summary["role_flags"] = node
                node_summaries.append(summary)
                _print_node_summary(summary, password)
            except Exception as exc:  # noqa: BLE001
                detail = _safe_error(exc, password)
                if node.get("failed"):
                    print(f"  [{node_host}:{node_port}] failed 节点不可达：{detail}")
                else:
                    print(f"  [{node_host}:{node_port}] 不可达：{detail}")
                    failures.append(f"node reachable {node_host}:{node_port}")
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:  # noqa: BLE001
                        pass

        # 汇总关键配置检查
        print()
        print("=== 部署前置检查 ===")
        for summary in node_summaries:
            label = summary["label"]
            server_info = summary.get("server") or {}
            memory = summary.get("memory") or {}
            persistence = summary.get("persistence") or {}
            config = summary.get("config") or {}
            replication = summary.get("replication") or {}
            if not isinstance(server_info, dict):
                continue
            policy = str((memory or {}).get("maxmemory_policy") or "")
            check(f"{label} maxmemory_policy=noeviction", policy == "noeviction", f"policy={policy or 'unknown'}", warn_only=True)
            appendonly = str((config or {}).get("appendonly") or (persistence or {}).get("aof_enabled") or "")
            check(
                f"{label} appendonly 开启",
                appendonly in ("yes", "1", "True", "true"),
                f"appendonly={appendonly or 'unknown'}",
                warn_only=True,
            )
            if mode == "cluster" and (replication or {}).get("role") == "master":
                slaves = int((replication or {}).get("connected_slaves") or 0)
                check(f"{label} 有已连接 replica", slaves >= 1, f"connected_slaves={slaves}")

        # 版本判断：仅提示，实际以 TIME/WAIT 实测为准
        major = 0
        if version:
            try:
                major = int(version.split(".")[0])
            except ValueError:
                major = 0
        check(
            "redis 版本 >= 7（老版本需 Lua replicate_commands，见 TIME 实测）",
            major >= 7,
            f"version={version or 'unknown'}",
            warn_only=True,
        )

        # ACL / 命令面
        print()
        print("=== ACL / 命令与 key 覆盖 ===")
        for summary in node_summaries:
            label = summary["label"]
            node = summary.get("role_flags") or {}
            if not isinstance(node, dict):
                continue
            conn = None
            try:
                conn = _connect(
                    str(node["host"]), int(node["port"]), username=username, password=password, tls=tls,
                    timeout=args.timeout, db=0 if mode == "cluster" else url_db,
                )
                whoami = _norm(conn.execute_command("ACL", "WHOAMI"))
                raw = conn.execute_command("ACL", "GETUSER", whoami)
                fields = _parse_acl_fields(raw)
                commands = _command_string(fields)
                key_patterns = _as_list(fields.get("keys"))
                channel_patterns = _as_list(fields.get("channels"))
                missing = _missing_commands(commands)
                missing_keys = [sample for sample in KEY_SAMPLES if not _pattern_covers(sample, key_patterns)]
                missing_channels = [sample for sample in CHANNEL_SAMPLES if not _channel_covers(sample, channel_patterns)]
                check(f"{label} ACL 命令面", not missing, f"缺失={','.join(missing) if missing else '无'}")
                check(
                    f"{label} ACL key 覆盖",
                    not missing_keys,
                    f"缺失 key={len(missing_keys)}（如 {missing_keys[0] if missing_keys else '-'}）" if missing_keys else f"patterns={','.join(key_patterns) or '(空)'}",
                )
                if missing_channels:
                    check(f"{label} ACL channel 覆盖", False, f"缺失={','.join(missing_channels)}", warn_only=True)
                if missing or missing_keys:
                    print(f"    当前 ACL commands={commands or '(空)'} keys={','.join(key_patterns) or '(空)'}")
                    print(
                        "    建议（需管理员确认后增量执行，脚本不会自动改权限）：\n"
                        f"      ACL SETUSER {whoami} {' '.join(REQUIRED_COMMANDS)} ~muad:modelctl:* ~muad:workspace:* ~muad:run:cancel:*"
                    )
            except Exception as exc:  # noqa: BLE001
                check(f"{label} ACL 查询", False, _safe_error(exc, password), warn_only=True)
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:  # noqa: BLE001
                        pass

        # Lua / Cluster / WAIT / EVALSHA 实测
        print()
        print("=== Lua / Cluster / WAIT / EVALSHA 实测 ===")
        if mode == "cluster":
            try:
                client = RedisCluster(
                    startup_nodes=[ClusterNode(item[0], item[1]) for item in seeds],
                    require_full_coverage=True,
                    decode_responses=True,
                    username=username,
                    password=password,
                    ssl=tls,
                    socket_timeout=args.timeout,
                    socket_connect_timeout=args.timeout,
                )
                client.ping()
            except Exception as exc:  # noqa: BLE001
                check("RedisCluster 客户端连接", False, _safe_error(exc, password))
                client = None
        else:
            client = seed_conn

        if client is not None:
            tag = uuid.uuid4().hex
            key = f"{_TAG_PREFIX}{tag}}}:same-slot-a"
            same_slot = _same_slot_eval_probe(client, tag)
            check("同 slot multi-key EVAL", bool(same_slot.get("ok")), str(same_slot.get("value") or same_slot.get("error") or ""))
            if mode == "cluster" and isinstance(client, RedisCluster):
                cross = _cross_slot_probe(client)
                check("跨 slot EVAL 被拒绝（CROSSSLOT）", bool(cross.get("ok")), str(cross.get("detail") or ""))

            if args.iterations > 0:
                evalsha = _evalsha_probe(client, key, iterations=args.iterations)
                check(
                    "SCRIPT LOAD + EVALSHA",
                    bool(evalsha.get("ok")),
                    (
                        f"samples={evalsha.get('samples')} p50={evalsha.get('p50_ms')}ms p99={evalsha.get('p99_ms')}ms"
                        if evalsha.get("ok")
                        else str(evalsha.get("error") or "")
                    ),
                )
            else:
                evalsha = _evalsha_probe(client, key, iterations=0)
                check("SCRIPT LOAD + EVALSHA", bool(evalsha.get("ok")), str(evalsha.get("sha") or evalsha.get("error") or ""))

        # TIME / WAIT 必须用直连 master，避免 cluster 默认路由到 replica/错误节点。
        masters = [node for node in nodes if node.get("master")]
        for master in masters:
            conn = None
            try:
                conn = _connect(
                    str(master["host"]), int(master["port"]), username=username, password=password, tls=tls,
                    timeout=args.timeout, db=0 if mode == "cluster" else url_db,
                )
                conn.ping()
                label = f"{master['host']}:{master['port']}"
                time_key = _key_for_master(seed_conn, master, label="time") if mode == "cluster" else f"{_TAG_PREFIX}{uuid.uuid4().hex}}}:time"
                time_result = _lua_time_probe(conn, time_key)
                plain_ok = bool(time_result["plain"].get("ok"))  # type: ignore[index]
                rep_ok = bool(time_result["replicate_commands"].get("ok"))  # type: ignore[index]
                check(
                    f"{label} Lua TIME+写",
                    plain_ok or rep_ok,
                    (
                        "plain 通过"
                        if plain_ok
                        else "plain 失败，replicate_commands 通过" if rep_ok else f"plain={time_result['plain']} replicate={time_result['replicate_commands']}"
                    ),
                )
                if not plain_ok and rep_ok:
                    warnings.append(f"{label} Lua 需调用 replicate_commands()")
                    print(f"    注意：{label} 的 Lua 写脚本需要 `redis.replicate_commands()`（Redis 6.x 兼容）")

                info_key = _key_for_master(seed_conn, master, label="info") if mode == "cluster" else f"{_TAG_PREFIX}{uuid.uuid4().hex}}}:info"
                info_result = _lua_info_probe(conn, info_key)
                check(
                    f"{label} Lua INFO server/run_id",
                    bool(info_result.get("ok")),
                    (
                        f"run_id={str(info_result.get('run_id', ''))[:16]}..."
                        if info_result.get("ok")
                        else str(info_result.get("error") or "")
                    ),
                )

                wait_key = _key_for_master(seed_conn, master, label="wait") if mode == "cluster" else f"{_TAG_PREFIX}{uuid.uuid4().hex}}}:wait"
                wait_result = _wait_probe(conn, wait_key, timeout_ms=args.wait_timeout_ms)
                has_replica = any(node.get("master_id") == master.get("id") for node in nodes)
                wait_ok = bool(wait_result.get("ok")) and int(wait_result.get("replicas") or 0) >= 1
                check(
                    f"{label} 同连接 WAIT 1",
                    wait_ok,
                    (
                        f"replicas={wait_result.get('replicas')} elapsed={wait_result.get('elapsed_ms')}ms"
                        if wait_result.get("ok")
                        else str(wait_result.get("error") or "")
                    ) + ("" if has_replica or mode != "cluster" else "（该 master 无 replica，WAIT 无法确认）"),
                    warn_only=(mode != "cluster" or not has_replica),
                )
            except Exception as exc:  # noqa: BLE001
                check(f"{master['host']}:{master['port']} 直连探测", False, _safe_error(exc, password))
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:  # noqa: BLE001
                        pass

        print()
        print("=== 汇总 ===")
        if warnings:
            print(f"WARN {len(warnings)} 项：{', '.join(warnings)}")
        if failures:
            print(f"FAIL {len(failures)} 项：{', '.join(failures)}")
            return 1
        if args.strict and warnings:
            print("strict 模式：存在 WARN，按失败返回")
            return 1
        if warnings:
            print("未发现硬性失败（WARN 项需按设计/运维口径确认）。")
        else:
            print("全部检查通过。")
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"[FAIL] 探针执行异常：{_safe_error(exc, password)}")
        return 1
    finally:
        for connection in (client, seed_conn):
            if connection is not None:
                try:
                    connection.close()
                except Exception:  # noqa: BLE001
                    pass


if __name__ == "__main__":
    raise SystemExit(run())
