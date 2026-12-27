# 如何从原始数据复核本机对照

各组按基线、候选、候选、基线独立测量。AB 是第一版执行改动，AB2 是修正后的新一组，B2C 只切后续入口和读取，AC 对照最初版本和完整候选。每一组都有自己的原始文件。单独的 A、calibration-A 与 015 数据供定位，不混入任何配对。

## 复核顺序

1. 对照 `*-sources.csv` 的逐文件差异及 `*-manifest.json` 中的镜像、工作树打包、输入与输出摘要。同一版本的两次运行使用同一镜像，四次输入相同。PG 目标库须各自独立，库内前后采样与业务窗必须吻合。业务入口的五种操作保存全体进程指纹，其他 26 个窗口另保存成员清单。
2. 每轮主表及补充包合计 31 个窗口。计时的对话与任务有 2,538 个逻辑输入。正常预期为 2,528 个成功、6 个同用户配额跳过，以及 4 个主动断流失败。AB 第四轮、AB2 第二轮与第四轮各有一次 HTTP 502，AC 第二轮有一次 HTTP 500，均为聊天受理失败，对应轮成功为 2,527，保留计划分母。该场景不计算通过所需的可信下界。每个断流只允许一个失败终态。排空时数据库另含两个入口的预热对话和 13 条为通知操作准备的对话。每轮 `*-drain.json` 独立核对，禁止把这 15 条算进吞吐。入口读取的成功数单独计数。
3. 两种顺序分别配对，第一轮对第二轮、第四轮对第三轮。每轮 64 会话和 192 条积压各有两个独立计时窗口。固定到达、不同并发、同用户与不同用户单列。合并只对同一场景用成功数与墙钟之和。每成功逻辑块包含后台、对端和登录等同窗活动。使用所有成功时延取最近秩，不能平均各窗口的分位。故障与同用户样本单列，不能删去失败再做达标判定。
4. `*-paired.csv` 为逐场景合计和收益下界，`*-metrics.csv` 为各阶段、物理读写及 CPU 等逐组数据，`*-windows.csv` 为逐窗对账。收益为吞吐增量、每成功块的减少量和 P95 的减少量，下界取整对复采样单侧 95% 及两种运行顺序中的最小值。空闲与固定到达还要核对每秒压力。容器读写不代表独享物理卷，结束内存不代表峰值，故障窗口分母不能改成成功数。任何一项不完整均不签发正式通过。

## 独立复算主表

在仓库根目录执行。将 AB 改为同目录已有的配对前缀，可重新计算该组。下面只核对主场景的原始读数和输出摘要，全部场景的正确性与硬件仍需另验。

```bash
.venv/bin/python - AB <<'PY'
import csv, gzip, hashlib, json, math, sys
from pathlib import Path

base = Path('.code-flow/tasks/2026-12-26/agent-loop-performance')
prefix = base.name + '.' + sys.argv[1]
manifest = json.loads((base / (prefix + '-manifest.json')).read_text())
for run in manifest['releases']:
    for name, checksum in run['outputs'].items():
        assert Path(name).name == name
        assert hashlib.sha256((base / name).read_bytes()).hexdigest() == checksum

def window(n, case):
    with gzip.open(base / f'{prefix}-{n}.json.gz') as src:
        data = json.load(src)
    cells = [v for k, v in data.items() if k.startswith('main2/') and isinstance(v, dict)
             and v['case'] == case]
    assert len(cells) == 2
    for v in cells:
        edges = v['pg']
        assert edges['finished_at'] - edges['started_at'] == v['wall'] > 0
        assert len(v['members']) == 18 and v['membership']
        assert v['planned'] == len(v['rows']) == case[1] * case[2]
        for k in ('blks_read', 'blks_hit'):
            assert (edges['after']['counters'][k] - edges['before']['counters'][k]
                    == v['delta']['counters'][k] >= 0)
    failed = [(r['http_status'],v['model_calls']) for v in cells for r in v['rows'] if r.get('failure')]
    if failed:
        assert case == ['chat', 64, 8, None]
        assert failed == [(500 if sys.argv[1] == 'AC' and n == 2 else 502,511)]
        report = json.loads((base / f'{prefix}-{n}-drain.json').read_bytes())
        assert report['result']=='REJECTED' and report['strict_completeness'] is False
        assert failed==[(x['status'],x['model_calls']) for x in report['rejections']]
    return cells

def summarize(cells):
    rows = [r for v in cells for r in v['rows']]
    rejected = [r for r in rows if r.get('failure')]
    assert all(r['failure'] == 'ADMISSION_REJECTED' and r['http_status'] in (500, 502)
               and not r['ref'] and not r['completion_events'] for r in rejected)
    rows = [r for r in rows if not r.get('failure')]
    assert len({r['ref'] for r in rows if r['ref']}) == len(rows)
    assert all(r['terminal_status'] == r['persisted_status'] == 'COMPLETED'
               and r['completion_events'] == 1 and r['matched'] and not r.get('failure')
               and not r.get('backpressure') for r in rows)
    blocks = sum(v['delta']['counters'][k] for v in cells for k in ('blks_hit', 'blks_read'))
    latency = sorted(r['stream_ms'] for r in rows)
    return (len(rows) / sum(v['planned'] for v in cells),
            len(rows) / sum(v['wall'] for v in cells), blocks / len(rows),
            *(latency[math.ceil(q * len(rows)) - 1] for q in (.50, .95, .99)))

with (base / (prefix + '-paired.csv')).open() as handle:
    table = {row['case']: row for row in csv.DictReader(handle)}
for case in (['chat', 64, 8, None], ['backlog', 192, 1, None], ['scheduled', 8, 1, None]):
    key = 'main2-' + '-'.join(map(str, case[:3]))
    for label, order in [('before', (1, 4)), ('after', (2, 3))]:
        values = summarize([v for n in order for v in window(n, case)])
        for field, actual in zip(('success_rate', 'rate', 'blocks', 'p50', 'p95', 'p99'), values, strict=True):
            assert abs(actual - float(table[key][f'{label}_{field}'])) < .0001
        print(key, label, *(round(v, 3) for v in values))
PY
```

## 定位数据

原始文件中 `main2` 是主要执行窗口，`low` 含低并发及超槽，`authorized` 为入口操作，`-extra.json.gz` 含空闲、慢模型、长流、混合和断流。每轮 `-idle.json` 的 prior 是从该克隆建立至额外空闲采样前的累计语句统计，含准备和核查；idle 是随后单独观察的差值。两者均仅保留语句摘要及关联表，不用于代替主窗口 PG 读数。压力前后的 CPU、限流、容器读写、连接与锁采样从原始包复核。未经独立存储设备、真实渠道和人工浏览器验收，不得据此上线。

从 AB2 起，主压测和补充包同时保留 `pg_envelope`。在每个窗口外侧读两次同实例统计，`datid` 必须不变并与计时样本的 `target_oid` 相等，`dealloc` 不得变化。每列用第二个数减第一个数，`sessions` 是新建数，`numbackends` 是连接净变化，`sql_blocks` 和 `sql_reads` 是同库顶层语句执行累计量。总块是 `blks_read` 和 `blks_hit` 两个差值之和，核对 `*-envelope.csv`。空闲用自身 `seconds`，其余诊断用输入数折算。该外侧区间覆盖容器采样和统计等待，不能用于替代主结果的业务时钟或 PG 边界。

## 三组复核与入口数据

`048-builds.json` 保存三个独立冻结的服务构建与入口摘要。`048-replay.json` 记录构建、
固定输入、六类逐轮输出和配置核对结果。AB2 的入口在首轮采样后追加核查，未逐轮抓取入口摘要。
该缺口保留，不将本机校准作为正式生产验收。

将下面命令在仓库根目录执行，返回值列出各组每项需复查的指标。矩阵顺序由独立冻结的指纹核实，
每条用户操作都计入前后读取。此处核对请求数量，不能从聚合值推出逐个收件身份。
按组分开读 `*-paired.csv`、`*-metrics.csv`、`*-audit.md` 和 `*-indicators.md`。

```bash
PYTHONPATH=. .venv/bin/python - .code-flow/tasks/2026-12-26/agent-loop-performance/agent-loop-performance <<'PY'
from __future__ import annotations

import gzip
import hashlib
import json
import sys
from pathlib import Path

from tests.capacity.loop_comparison import Round, entry_regressions, verify_build_pairs, verify_operations


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fingerprint(image: str, source: str, ingress: str) -> str:
    return hashlib.sha256(f"{image}/{source}/{ingress}".encode()).hexdigest()


def operations(label: str, window: dict) -> Round:
    rows = window["values"]
    assert len(rows) == (5 if label == "plans" else 1)
    for row in rows:
        assert row["ok"] and row["ms"] > 0 and window["membership"]
        if label.startswith("read"):
            assert row["posts"] == int(label[4:]) and row["reads"] == 2
        elif label == "plans":
            assert (row["total"], row["size"], row["status"]) == (1000, 15, [200, 200])
        elif label == "reconnect":
            assert row["streams"] == 2 and row["frames"] == 13
    counters = window["delta"]["counters"]
    blocks = counters["blks_hit"] + counters["blks_read"]
    return Round(len(rows), window["wall"], blocks, tuple(row["ms"] for row in rows))


def group(stem: str, name: str, labels: tuple[str, ...]) -> dict[str, list[str]]:
    raw = []
    for number in range(1, 5):
        with gzip.open(f"{stem}.{name}-{number}.json.gz") as fp:
            windows = json.load(fp)
        values = {Path(k).stem: v for k, v in windows.items() if k.startswith("authorized/")}
        verify_operations(labels, tuple(values))
        raw.append({k: operations(k, v) for k, v in values.items()})
    failures = {}
    for label in labels:
        a, b, c, d = [r[label] for r in raw]
        failures[label] = sorted(entry_regressions([(a, b, True), (d, c, False)]))
    return failures


def audit(stem: str) -> dict:
    proof = json.loads(Path(f"{stem}.048-replay.json").read_bytes())
    versions = json.loads(Path(f"{stem}.048-builds.json").read_bytes())
    names = ["AB2", "B2C", "AC"]
    batches = []
    for key, group_proof in zip(names, proof["reports"], strict=True):
        path = Path(f"{stem}.{key}-manifest.json")
        assert key == group_proof["pair"] and digest(path) == group_proof["manifest"]
        rows = []
        for release, record in zip(json.loads(path.read_bytes())["releases"], group_proof["proof"], strict=True):
            assert record["tag"] == release["tag"] and release["image"] == record["image"]
            assert release["inputs"] == {**proof["fixed_inputs"], "source.tar": record["source_sha256"]}
            for filename, expected in release["outputs"].items():
                assert Path(filename).name == filename and digest(path.parent / filename) == expected
            rows.append(fingerprint(record["image"], record["source_sha256"], record["nginx_sha256"]))
        batches.append(rows)
    verify_build_pairs(tuple(versions[x]["fingerprint"] for x in ("A", "B2", "C")), batches)
    labels = ("plans", "read1", "read2", "read10", "reconnect")
    return {key: group(stem, key, labels) for key in names}


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Run with assertions enabled")
    print(json.dumps(audit(sys.argv[1]), indent=2))
PY
```
