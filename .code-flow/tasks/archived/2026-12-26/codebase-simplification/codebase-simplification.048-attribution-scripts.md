# 固定放行复算和实验脚本

[回到归因报告](codebase-simplification.048-attribution.md) · [离线复算输出](codebase-simplification.048-attribution-replay.json.gz) · [只读实验样本](codebase-simplification.048-attribution-probe.json.gz)

## 离线复算历史工作区窗口

在仓库根目录使用项目 Python 3.12 环境。此段只读需求目录，导入 Worker 和共享包以编译 SQL，不连接服务。SQL 表达式应与 `690bc2d2d` 对应版本一致。脚本核对 8 个窗口的构建输出摘要、任务终态和事件，匹配 19 枚语句指纹，并将复算结果与附件逐项比较。指纹规范化只覆盖本次匹配的语句形态。

输出中 `windows` 的 `progress` 数组依次记录各副本完成数、达到 40 条的时刻、其后至排空的耗时、最后一台单独收尾耗时和最后完成的观测时刻，时间均以秒计。每窗 `envelope` 为外围数据库块数及顶层语句块数。`timing_ms` 保存均值和最近秩 P95。`fixed_CD`、`fixed_GA` 的指标顺序见 `order`，`scope_full_cycle` 只用于全程指纹统计，其中多项是汇总或子集，不可相加。

```bash
.venv/bin/python - <<'PY'
"""Replay the historical fixed-window attribution from the repository root. No DB needed."""

import gzip
import json
import math
import re
import statistics as stats
from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import sqlalchemy as sa
from muad_agent_core.sandbox import workspace_sql
from muad_agent_worker.worker import claimer
from sqlalchemy.dialects.postgresql import asyncpg

SOURCE = Path(".code-flow/tasks/2026-12-26/codebase-simplification")
GROUPS = {"C": (1, 4), "D": (2, 3), "Guard": (5, 8), "Acquire": (6, 7)}


def inputs(n):
    stem = SOURCE / f"{SOURCE.name}.WS-{n}"
    blob = Path(f"{stem}.json.gz").read_bytes()
    manifest = json.loads(Path(f"{stem}-manifest.json").read_bytes())
    assert sha256(blob).hexdigest() == manifest["output"]
    statements = json.loads(Path(f"{stem}-statements.json").read_bytes())
    assert statements["coverage"] == "clone_start_through_teardown_start"
    win = json.loads(gzip.decompress(blob))["windows"]["fixed"]
    assert win["planned"] == win["ok"] == len(win["rows"]) == 48
    assert all(r["attempt"] == 1 and r["events"] == ["CLAIMED", "COMPLETED"] for r in win["rows"])
    assert all(r["ok"] and r["status"] == "COMPLETED" for r in win["rows"])
    assert sum(r["claim_ms"] < 1000 for r in win["rows"]) == 32
    return win, statements["statements"]


def statements():
    for name in ("ACQUIRE", "ISSUE_LEASE", "USER_USAGE", "RELEASE", "RESERVE_SCAN"):
        yield name, sa.text(getattr(workspace_sql, name))
    for name in ("_FIRST_CLAIM", "_LOCK_EXECUTION", "_RECHECK_IMMEDIATE"):
        yield name, getattr(claimer, name)
    yield (
        "depth",
        (
            sa.select(sa.func.count())
            .select_from(claimer.TaskExecution)
            .where(*claimer._claimable_conditions(sa.func.statement_timestamp()), claimer._slot_available())
        ),
    )
    for n in range(1, claimer.MAX_CLAIM_CANDIDATES):
        ids = [UUID(int=i) for i in range(n)]
        q = claimer._PREFILTER.where(claimer._CANDIDATE.id.not_in(ids))
        yield f"skip-{n}", claimer._with_idle_delay(q)


def fingerprint(stmt):
    params = {k: None for k, v in stmt.compile().params.items() if v is None}
    compiled = stmt.params(**params).compile(
        dialect=asyncpg.dialect(), compile_kwargs={"render_postcompile": True}
    )
    query = str(compiled).strip()
    numbers = (int(x) for x in re.findall(r"\$(\d+)", query))
    next_param = iter(range(max(numbers, default=0) + 1, 1000))
    # Limited to expression constants used by the specific statements above.
    pattern = r"(?<!\$)\b\d+\b|\bepoch\b|\btrue\b|(?<!IS )\bfalse\b|\bALL\b|'[^']+'"
    norm = re.sub(pattern, lambda _: "$" + str(next(next_param)), query)
    return sha256(norm.encode()).hexdigest()[:16]


def sql_groups(rows, mapper):
    counts = defaultdict(Counter)
    for row in rows:
        labels = ["total"]
        tables = set(row["tables"])
        if tables.intersection({"task.workspace", "task.workspace_lease"}):
            labels.append("workspace")
        if "runtime.tool_result_inbox" in tables:
            labels.append("inbox")
        name = mapper.get(row["fingerprint"])
        if name:
            labels.append(name)
            if name.startswith("skip-"):
                labels.append("skips")
                name = "skips"
            if name in ("_FIRST_CLAIM", "_LOCK_EXECUTION", "depth", "skips"):
                labels.append("claim_and_depth")
            if name in ("BEGIN", "COMMIT", "ROLLBACK"):
                labels.append("tx")
        for label in labels:
            counts[label].update({k: row[k] for k in ("calls", "blocks", "database_ms")})
    return {k: dict(v) for k, v in sorted(counts.items())}


def fixed(w):
    progress = w["progress"]
    counts = progress[-1][1]
    t40 = next(t for t, s in progress if sum(s) >= 40)
    t48 = progress[-1][0]
    finished = [next(t for t, s in progress if s[j] == x) for j, x in enumerate(counts)]
    env = w["pg_envelope"]
    delta = {k: env[k][1] - env[k][0] for k in ("blks_hit", "blks_read", "sql_blocks")}
    pg = w["delta"]["counters"]
    return {
        "progress": [counts, t40, t48 - t40, max(finished) - sorted(finished)[-2], t48],
        "envelope": [delta["blks_hit"] + delta["blks_read"], delta["sql_blocks"]],
        "totals": {
            "wall": w["wall"],
            "blocks": pg["blks_hit"] + pg["blks_read"],
            "hit": pg["blks_hit"],
            "read": pg["blks_read"],
            "calls": w["delta"]["statement_calls"],
            "exec_ms": w["delta"]["server_exec_ms"],
            "redis": w["redis"],
            "tx": pg["xact_commit"] + pg["xact_rollback"],
            "cpu": sum(w["cpu_ms"].values()),
            "throttle": sum(w["throttle_ms"].values()),
            **w["cpu_ms"],
        },
    }


def compare(before, after):
    def split(key):
        c = before[key] / 96
        d = after[key] / 96
        wc, wd = before["wall"], after["wall"]
        return [c, d, before[key] / wc, after[key] / wd, c * (wd / wc - 1), d - c * wd / wc, d - c]

    return {k: split(k) for k in before if k != "wall"}


def waits(rows):
    measures = {
        "admission": [r["claim_ms"] for r in rows],
        "execution": [r["ms"] - r["claim_ms"] for r in rows],
        "total": [r["ms"] for r in rows],
    }
    return {k: [stats.mean(v), sorted(v)[math.ceil(len(v) * 0.95) - 1]] for k, v in measures.items()}


def main():
    data = {n: inputs(n) for n in range(1, 9)}
    measures = {n: fixed(w) for n, (w, _) in data.items()}
    mapper = {fingerprint(q): key for key, q in statements()}
    mapper.update({sha256(k.encode()).hexdigest()[:16]: k for k in ("BEGIN", "COMMIT", "ROLLBACK")})
    assert len(mapper) == 19
    assert set(mapper) <= {s["fingerprint"] for _, rows in data.values() for s in rows}
    sql, sums, timing = {}, {}, {}
    for label, order in GROUPS.items():
        sql[label] = sql_groups([s for i in order for s in data[i][1]], mapper)
        sums[label] = sum((Counter(measures[i]["totals"]) for i in order), Counter())
        timing[label] = waits([r for i in order for r in data[i][0]["rows"]])
    payload = json.dumps(
        {
            "fingerprints": mapper,
            "windows": measures,
            "timing_ms": timing,
            "scope_full_cycle": sql,
            "order": ["before", "after", "before_rate", "after_rate", "duration", "rate", "delta"],
            "fixed_CD": compare(sums["C"], sums["D"]),
            "fixed_GA": compare(sums["Guard"], sums["Acquire"]),
        },
        indent=2,
    )
    expected = SOURCE / f"{SOURCE.name}.048-attribution-replay.json.gz"
    assert json.loads(payload) == json.loads(gzip.decompress(expected.read_bytes()))
    print("Matched", len(mapper), "fingerprints and", len(measures), "windows")
    print(payload)


if __name__ == "__main__":
    main()
PY
```

## 离线核对只读实验样本

本段只使用标准库校验附件。三个查询各以三种模式正反各测一轮，模式计数包含每轮前八次预热，分布统计只使用其后的二十次。断言仅适用于留存的同一份样本。

```bash
.venv/bin/python - <<'PY'
import gzip
import json
from pathlib import Path
from statistics import median

root = Path(".code-flow/tasks/2026-12-26/codebase-simplification")
samples = root / f"{root.name}.048-attribution-probe.json.gz"
data = json.loads(gzip.decompress(samples.read_bytes()))
queries = ("initial", "skipped", "depth")
modes = ("auto", "force_custom_plan", "force_generic_plan")
keys = {(q, m, p) for q in queries for m in modes for p in range(2)}
assert len(data) == 18
assert {(x["query"], x["mode"], x["pass"]) for x in data} == keys
for row in data:
    mode, query, reps = row["mode"], row["query"], row["reps"]
    assert len(reps) == 20
    assert (row["generic"], row["custom"]) == {
        "auto": (23, 5),
        "force_custom_plan": (0, 28),
        "force_generic_plan": (28, 0),
    }[mode]
    expected = (34, 3) if query == "depth" else (47, 2)
    if mode != "force_custom_plan":
        expected = (0, 4) if query == "depth" else (0, 2)
    actual = tuple(median(x[k] for x in reps) for k in ("planning_blocks", "execution_blocks"))
    assert actual == expected, (query, mode, actual)
    print(query, mode, row["pass"], actual)
print("Verified", sum(len(x["reps"]) for x in data), "samples")
PY
```

## 可选的独立空库计划实验

本段会连接数据库，不属于前两段离线复算。在已完成项目迁移且任务表为空的本地隔离 PostgreSQL 测试库中运行，使用测试环境提供的 `DATABASE_URL`。各轮为独立只读事务，计划缓存模式仅在事务内生效。脚本将新样本打印到标准输出，不会覆盖留存附件。PostgreSQL 版本、统计状态和缓存可能改变观测值，不要将空库计划结果直接用于固定窗归因。

```bash
.venv/bin/python - <<'PY'
"""Read-only PG15 planner probe. Run against empty isolated PostgreSQL test database only."""

import json
import os
from ipaddress import ip_address
from uuid import UUID

import psycopg
import sqlalchemy as sa
from muad_agent_worker.worker import claimer
from psycopg import sql
from sqlalchemy.dialects.postgresql import asyncpg


def statements():
    yield "initial", claimer._FIRST_CLAIM
    skipped = claimer._PREFILTER.where(claimer._CANDIDATE.id.not_in([UUID(int=1)]))
    yield "skipped", claimer._with_idle_delay(skipped)
    yield (
        "depth",
        (
            sa.select(sa.func.count())
            .select_from(claimer.TaskExecution)
            .where(*claimer._claimable_conditions(sa.func.statement_timestamp()), claimer._slot_available())
        ),
    )


def sample(query, mode):
    url = sa.make_url(os.environ["DATABASE_URL"]).set(drivername="postgresql")
    if not url.host or (url.host != "localhost" and not ip_address(url.host).is_loopback):
        raise ValueError("An isolated local PostgreSQL test database is required")
    with psycopg.connect(
        url.render_as_string(hide_password=False), cursor_factory=psycopg.ClientCursor
    ) as con:
        con.execute("SET TRANSACTION READ ONLY")
        assert con.execute("SHOW transaction_read_only").fetchone()[0] == "on"
        if con.execute("SELECT EXISTS (SELECT 1 FROM task.task_execution)").fetchone()[0]:
            raise ValueError("The task table must be empty")
        con.execute("SELECT set_config('plan_cache_mode', %s, true)", (mode,))
        stmt = query.params(claim_time=None).compile(
            dialect=asyncpg.dialect(), compile_kwargs={"render_postcompile": True}
        )
        params = tuple(stmt.params[k] for k in stmt.positiontup)
        con.execute(sql.SQL("PREPARE probe AS ") + sql.SQL(str(stmt)))
        args = sql.SQL(",").join(sql.Placeholder() for _ in params)
        explain = sql.SQL("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) EXECUTE probe ({})").format(args)
        reps = []
        for i in range(28):
            raw = con.execute(explain, params).fetchone()[0][0]
            if i >= 8:
                reps.append(
                    {
                        "planning_blocks": blocks(raw.get("Planning", {})),
                        "execution_blocks": blocks(raw["Plan"]),
                        "planning_ms": raw["Planning Time"],
                        "execution_ms": raw["Execution Time"],
                    }
                )
        generic, custom = con.execute(
            "SELECT generic_plans, custom_plans FROM pg_prepared_statements WHERE name = %s", ("probe",)
        ).fetchone()
        con.rollback()
        return {"generic": generic, "custom": custom, "reps": reps}


def blocks(part):
    return part.get("Shared Hit Blocks", 0) + part.get("Shared Read Blocks", 0)


def main():
    results = []
    modes = ("auto", "force_custom_plan", "force_generic_plan")
    for name, query in statements():
        for p, order in enumerate((modes, modes[::-1])):
            for mode in order:
                data = sample(query, mode)
                results.append({"query": name, "mode": mode, "pass": p, **data})
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
PY
```
