"""执行主场景的原始轮次复算。业务、环境和入口专项仍须各自验收。"""

from __future__ import annotations

import math
import random
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from scripts.probe_runtime_pg import PgWindow
from tests.capacity.metrics import percentile


@dataclass(frozen=True, slots=True)
class Observation:
    tenant: str
    ref: str | None
    visible: str | None
    persisted: str | None
    terminals: int
    matched: bool
    latency_ms: float | None
    failure: str | None = None
    backpressure: bool = False


@dataclass(frozen=True, slots=True)
class Round:
    planned: int
    seconds: float
    logical_blocks: int
    samples: tuple[float, ...]
    first_ms: tuple[float, ...] = ()

    @property
    def succeeded(self) -> int:
        return len(self.samples)


def completed_once(ref: str | None, occurrences: int, visible: str | None, persisted: str | None,
                   terminals: int) -> bool:
    return bool(ref) and occurrences == terminals == 1 and visible == persisted == "COMPLETED"


def evaluate_round(
    pg: PgWindow, results: Sequence[Observation], planned: int, membership: str,
) -> Round:
    if not membership or planned < 1 or len(results) != planned:
        raise ValueError("进程证据或计划输入不完整")
    blocks = pg.delta().counters.logical_blocks
    seen = Counter((row.tenant, row.ref) for row in results)
    samples = []
    for row in results:
        if not row.tenant or row.backpressure:
            raise ValueError("缺少归属或驱动发生背压")
        if row.failure or not row.matched or not completed_once(
            row.ref, seen[row.tenant, row.ref], row.visible, row.persisted, row.terminals,
        ):
            continue
        if row.latency_ms is None or not math.isfinite(row.latency_ms) or row.latency_ms < 0:
            raise ValueError("成功执行缺少有效时延")
        samples.append(row.latency_ms)
    return Round(planned, pg.finished_at - pg.started_at, blocks, tuple(samples))


@dataclass(frozen=True, slots=True)
class Summary:
    rate: float
    blocks: float
    success_rate: float
    p95: float


def summarize(rounds: Sequence[Round]) -> Summary:
    if not rounds or any(
        not (0 < r.succeeded <= r.planned) or not math.isfinite(r.seconds) or r.seconds <= 0
        or r.logical_blocks < 0 for r in rounds
    ):
        raise ValueError("缺轮次、成功样本、墙钟或有效差值")
    samples = [x for r in rounds for x in r.samples]
    return Summary(len(samples) / sum(r.seconds for r in rounds),
                   sum(r.logical_blocks for r in rounds) / len(samples),
                   len(samples) / sum(r.planned for r in rounds), percentile(samples, .95))


@dataclass(frozen=True, slots=True)
class Gain:
    rate: float
    io: float
    p95: float

    @property
    def stable(self) -> bool:
        return self.rate > 0 and self.io > 0 and self.p95 >= 0


Pair = tuple[Round, Round, bool]


def _difference(pairs: Sequence[Pair]) -> Gain:
    left = summarize([pair[0] for pair in pairs])
    right = summarize([pair[1] for pair in pairs])
    return Gain(right.rate - left.rate, left.blocks - right.blocks, left.p95 - right.p95)


def paired_gain(pairs: Sequence[Pair]) -> Gain:
    """返回两种运行顺序与整轮配对复采样单侧 95% 下界中更保守的差值。"""
    if {order for _, _, order in pairs} != {True, False}:
        raise ValueError("需要正反顺序的整轮配对")
    if any(a.planned != b.planned or a.planned != a.succeeded or b.planned != b.succeeded
           for a, b, _ in pairs):
        raise ValueError("计划不匹配或正确性未通过")
    orders = [_difference([p for p in pairs if p[2] == order]) for order in (True, False)]
    rng = random.Random(0)
    draws = [_difference(rng.choices(pairs, k=len(pairs))) for _ in range(1000)]

    def lower(value: Callable[[Gain], float]) -> float:
        bound = percentile([value(item) for item in draws], .05)
        return min(bound, *(value(item) for item in orders))

    return Gain(lower(lambda g: g.rate), lower(lambda g: g.io), lower(lambda g: g.p95))


def verify_build_pairs(
    frozen: tuple[str, str, str], comparisons: Sequence[Sequence[str]]
) -> None:
    """核对三个独立冻结的构建指纹，顺序为 AB、BC、AC，每组按正反轮次交替。"""
    if not all(frozen) or len(set(frozen)) != 3 or len(comparisons) != 3:
        raise ValueError("必须提供三个不同的构建和全部三组对照")
    a, b, c = frozen
    for runs, (left, right) in zip(comparisons, ((a, b), (b, c), (a, c)), strict=True):
        if not runs or tuple(runs) != (left, right, right, left) * (len(runs) // 4):
            raise ValueError("实测版本与冻结版本或配对顺序不符")


def verify_operations(planned: Sequence[str], observed: Sequence[str]) -> None:
    """使用包含阶段、逻辑身份和分项的脱敏标记，允许乱序，不允许缺失、错领或重复。"""
    expected = set(planned)
    if not expected or "" in expected or len(expected) != len(planned):
        raise ValueError("操作计划缺失或身份不唯一")
    if len(observed) != len(planned) or set(observed) != expected:
        raise ValueError("操作未逐项完成或收到重复结果")


def entry_regressions(pairs: Sequence[Pair]) -> set[str]:
    """逐场景诊断。复用整对下界，另查两个顺序及汇总的 P50、P99。"""
    if any(not math.isfinite(t) or t < 0 for a, b, _ in pairs for r in (a, b) for t in r.samples):
        raise ValueError("操作时延无效")
    lower = paired_gain(pairs)
    changes = {"rate": lower.rate, "blocks": lower.io, "p95": lower.p95}
    failures = {key for key, delta in changes.items() if not math.isfinite(delta) or delta < 0}
    for order in (True, False, None):
        subset = [item for item in pairs if order is None or item[2] == order]
        before = [v for a, _, _ in subset for v in a.samples]
        after = [v for _, b, _ in subset for v in b.samples]
        for rank in (50, 99):
            if percentile(after, rank / 100) > percentile(before, rank / 100):
                failures.add(f"p{rank}")
    return failures


# SQL 专项按顺序分层，用相对改善和 A/A 噪声判读。旧版绝对差仍用于复算历史报告。
SQL_DRAWS = 10_000
SQL_MINIMUM = {50: 100, 95: 400, 99: 2_000}


@dataclass(frozen=True, slots=True)
class SqlNoise:
    p95: float
    relative: bool
    samples: int


@dataclass(frozen=True, slots=True)
class SqlChange:
    baseline: float
    candidate: float
    improvement: float
    ab: float
    ba: float
    lower: float
    noise: SqlNoise
    samples: int
    sufficient: bool
    accepted: bool


@dataclass(frozen=True, slots=True)
class SqlComparison:
    seed: int
    draws: int
    metrics: Mapping[str, SqlChange]


def _validate_sql_pairs(pairs: Sequence[Pair]) -> None:
    if len(pairs) < 6:
        raise ValueError("至少需要六对独立计量窗")
    first = bool(pairs[0][0].first_ms)
    for a, b, order in pairs:
        if type(order) is not bool or a.planned != b.planned:
            raise ValueError("配对顺序或计划不符")
        for row in (a, b):
            if not row.planned or row.succeeded != row.planned or row.logical_blocks < 0:
                raise ValueError("配对计划、正确数或逻辑块无效")
            if not math.isfinite(row.seconds) or row.seconds <= 0:
                raise ValueError("计量窗时长无效")
            if len(row.first_ms) != (row.succeeded if first else 0):
                raise ValueError("首段样本不完整")
            if any(not math.isfinite(t) or t < 0 for t in (*row.samples, *row.first_ms)):
                raise ValueError("操作时延无效")
            if any(t > end for t, end in zip(row.first_ms, row.samples, strict=False)):
                raise ValueError("首段晚于完成")


def _sql_values(rounds: Sequence[Round], background: bool) -> dict[str, float]:
    count = sum(row.succeeded for row in rounds)
    seconds = sum(row.seconds for row in rounds)
    blocks = sum(row.logical_blocks for row in rounds)
    values = {"blocks": blocks / count, "rate": count / seconds}
    if background:
        return {**values, "blocks_per_second": blocks / seconds}
    for prefix, samples in (
        ("", [t for row in rounds for t in row.samples]),
        ("first_", [t for row in rounds for t in row.first_ms]),
    ):
        if samples:
            for rank in SQL_MINIMUM:
                values[f"{prefix}p{rank}"] = percentile(samples, rank / 100)
    return values


def _improvement(metric: str, baseline: float, candidate: float) -> float:
    delta = candidate - baseline if metric == "rate" else baseline - candidate
    return delta / baseline if baseline else delta


def sql_noise(pairs: Sequence[Pair], *, background: bool = False) -> dict[str, SqlNoise]:
    """同版独立轮对的差值绝对值 P95。原单位和相对差不混算。"""
    _validate_sql_pairs(pairs)
    samples = sum(a.succeeded for a, _, _ in pairs)
    differences: dict[str, list[float]] = {}
    units: dict[str, bool] = {}
    for a, b, _ in pairs:
        candidate = _sql_values((b,), background)
        for key, value in _sql_values((a,), background).items():
            if units.setdefault(key, bool(value)) != bool(value):
                raise ValueError("同版噪声混有零基数与非零基数")
            differences.setdefault(key, []).append(abs(_improvement(key, value, candidate[key])))
    return {k: SqlNoise(percentile(v, .95), units[k], samples) for k, v in differences.items()}


def _sql_gain(
    pairs: Sequence[Pair], noise: Mapping[str, SqlNoise], background: bool,
) -> dict[str, float]:
    before = _sql_values([a for a, _, _ in pairs], background)
    after = _sql_values([b for _, b, _ in pairs], background)
    if noise.keys() != before.keys() or any(bool(v) != noise[k].relative for k, v in before.items()):
        raise ValueError("噪声与配对指标或基数单位不一致")
    return {k: _improvement(k, v, after[k]) for k, v in before.items()}


def _sql_bounds(
    pairs: Sequence[Pair], groups: Sequence[Sequence[int]], noise: Mapping[str, SqlNoise],
    background: bool, seed: int,
) -> dict[str, float]:
    rng = random.Random(seed)
    # 合并相同索引多重集的重复计算，每次抽样仍完整保留轮对、顺序分层和抽中次数。
    draws = Counter(
        tuple(sorted(i for group in groups for i in rng.choices(group, k=len(group))))
        for _ in range(SQL_DRAWS)
    )
    values: dict[str, list[float]] = {k: [] for k in noise}
    for indices, repeats in draws.items():
        gain = _sql_gain([pairs[i] for i in indices], noise, background)
        for k, value in gain.items():
            values[k].extend([value] * repeats)
    return {k: percentile(v, .05) for k, v in values.items()}


def compare_sql_pairs(
    pairs: Sequence[Pair], noise: Mapping[str, SqlNoise], *, must_reduce: bool,
    background: bool = False, seed: int = 20261228,
) -> SqlComparison:
    """基准、候选顺序固定。第三项 True 为 AB，False 为 BA。样本不足仅提供观测值。"""
    _validate_sql_pairs(pairs)
    groups = [[i for i, p in enumerate(pairs) if p[2] == order] for order in (True, False)]
    if any(len(group) < 3 for group in groups):
        raise ValueError("AB 和 BA 每序至少三对")
    if any(not math.isfinite(n.p95) or n.p95 < 0 or n.samples <= 0 for n in noise.values()):
        raise ValueError("同版噪声无效")
    before = _sql_values([a for a, _, _ in pairs], background)
    after = _sql_values([b for _, b, _ in pairs], background)
    overall = _sql_gain(pairs, noise, background)
    ab, ba = (_sql_gain([pairs[i] for i in g], noise, background) for g in groups)
    bounds = _sql_bounds(pairs, groups, noise, background, seed)
    count = sum(a.succeeded for a, _, _ in pairs)
    minimum = {f"{prefix}p{rank}": n for rank, n in SQL_MINIMUM.items() for prefix in ("", "first_")}
    changes = {}
    for k, gain in overall.items():
        enough = min(count, noise[k].samples) >= minimum.get(k, 1)
        if must_reduce and k in ("blocks", "blocks_per_second"):
            accepted = min(ab[k], ba[k]) > 0 and bounds[k] > noise[k].p95
        else:
            accepted = min(ab[k], ba[k], bounds[k]) >= -noise[k].p95
        changes[k] = SqlChange(before[k], after[k], gain, ab[k], ba[k], bounds[k],
                               noise[k], count, enough, enough and accepted)
    return SqlComparison(seed, SQL_DRAWS, changes)
