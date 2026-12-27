"""执行主场景的原始轮次复算。业务、环境和入口专项仍须各自验收。"""

from __future__ import annotations

import math
import random
from collections import Counter
from collections.abc import Callable, Sequence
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
