# 精简前后如何核对

在仓库根目录执行下面的只读命令。只需 Python 标准库，脚本不连接数据库。首次基线使用 C，最终按 C、D、D、C 顺序配对。工作区与对话用各自的独立数据库，固定脚本、输入与资源。不要混入上一需求的 AC 结果或预跑的失败窗口。

## 复查原始样本

```bash
python3 - <<'PY'
from pathlib import Path
import csv, gzip, hashlib, json, math

root = Path(".code-flow/tasks/2026-12-26/codebase-simplification")
def file(suffix):
    return root / f"{root.name}.{suffix}"
def read(suffix):
    return json.loads(file(suffix).read_bytes())
def digest(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()
def unpack(suffix):
    return json.loads(gzip.decompress(file(suffix).read_bytes()))

def pg(v):
    edge = v["pg"]
    assert edge["finished_at"] - edge["started_at"] == v["wall"] > 0
    a, b = edge["before"], edge["after"]
    for k in ("target_oid", "stats_reset_us", "server_started_us"):
        assert a[k] == b[k]
    for k, n in v["delta"]["counters"].items():
        assert b["counters"][k] - a["counters"][k] == n >= 0
    if "members" in v:
        assert len(v["members"]) == sum(len(m["processes"]) for m in v["members"].values()) == 18
    return sum(v["delta"]["counters"][k] for k in ("blks_read", "blks_hit"))

def check_ws(tag):
    meta = read(tag + "-manifest.json")
    assert meta["output"] == digest(file(tag + ".json.gz"))
    bundle = unpack(tag + ".json.gz")
    assert meta["archive"] == bundle["plan"]["archive"]
    windows = bundle["windows"]
    assert len({w["membership"] for w in windows.values()}) == 1
    ids = set()
    for name, rate, owners in bundle["plan"]["inputs"]:
        w = windows[name]
        rows = w["rows"]
        assert len(owners) == w["planned"] == len(rows) == w["ok"] == sum(w["progress"][-1][1])
        assert w["rate"] == rate and not w["model_calls"] and w["wall"] < 600
        for r in rows:
            assert r["ref"] not in ids and r["snapshot"]
            ids.add(r["ref"])
            assert r["events"] == ["CLAIMED", "COMPLETED"] and r["attempt"] == 1
            assert r["ok"] and r["echo"] and r["workspace"] and r["released"] and not r["leases"]
            assert r["status"] == "COMPLETED" and not r["error"]
            assert (r["files"], r["size"]) == ((0, 0) if name == "fresh" else (1, 4096))
        ms = sorted(r["ms"] for r in rows)
        n = len(ms)
        print(tag, name, n, round(n/w["wall"], 3), round(pg(w)/n, 2), ms[math.ceil(n*.95)-1])
    assert len(ids) == 448
    return meta, bundle["plan"], ids

def check_cd(release):
    for path, sha in release["outputs"].items():
        assert Path(path).name == path and digest(root / path) == sha
    tag = release["tag"]
    data = {}
    for extra in ("", "-extra"):
        stream = unpack(tag + extra + ".json.gz")
        assert not data.keys() & stream.keys()
        data.update(stream)
    windows = [v for k, v in data.items() if not k.endswith("plan.json")]
    assert len(windows) == 31 and len({v["membership"] for v in windows}) == 1
    print(tag, len(windows), "windows", sum(pg(v) for v in windows), "blocks")
    turns = [r for v in windows for r in v.get("rows", [])]
    assert len(turns) == 2538 and sum(bool(r.get("skip_reason")) for r in turns) == 6
    completed = sum(r.get("persisted_status") == "COMPLETED" for r in turns)
    losses = [r for v in windows if v.get("case", [None])[0] == "loss" for r in v["rows"]]
    assert completed == 2528 and len(losses) == 4
    assert all(r["persisted_status"] == "FAILED" for r in losses)
    print(tag, "completed", completed, "expected stream failures", len(losses))
    for v in windows:
        if v.get("case") == ["chat", 64, 8, None]:
            ok = [r for r in v["rows"] if r["persisted_status"] == "COMPLETED"]
            print(tag, "chat", len(ok), round(len(ok)/v["wall"], 3), round(pg(v)/len(ok), 2))

def check_size(label):
    manifest = read(label + "-inputs.json")
    path = file(label + "-files.csv")
    assert digest(path) == manifest["files"]
    with path.open() as stream:
        entries = list(csv.DictReader(stream))
    assert len({r["path"] for r in entries}) == len(entries)
    for scope, total in manifest["scopes"].items():
        rows = [r for r in entries if scope == "total" or r["scope"] == scope]
        assert (len(rows), sum(int(r["lines"]) for r in rows)) == (total["files"], total["lines"])
    if label == "C":
        revision = read("C-revision.json")
        hashes = {r["path"]: r["sha256"] for r in entries}
        assert manifest["files"] == revision["source_ledger"]
        assert revision["matching_code_files"] == len(hashes)
        with file("C-overlap.csv").open() as overlap:
            refs = list(csv.DictReader(overlap))
        assert len(refs) == len({r["path"] for r in refs}) == 200
        for row in refs:
            assert hashes[row["path"]] == row["c_sha256"]
            assert row["agent_loop_paths"] and row["simplification_paths"]
    print(label, manifest["scopes"])

if not __debug__:
    raise RuntimeError("Enable Python assertions")
full = file("CD-manifest.json").exists()
releases = read(("CD" if full else "CD-1") + "-manifest.json")["releases"]
assert len(releases) == (4 if full else 1)
for label in ("CD" if full else "C"):
    check_size(label)
baseline = None
for i, release in enumerate(releases, 1):
    ws, plan, ids = check_ws(f"WS-{i}")
    expected = plan, ids, {k: v for k, v in ws["inputs"].items() if k != "source.tar"}
    if baseline is None:
        baseline = expected
    assert expected == baseline
    assert ws["image"] == release["image"] and ws["inputs"]["source.tar"] == release["inputs"]["source.tar"]
    check_cd(release)
PY
```

工作区行依次给出轮次、窗口、唯一成功数、每秒成功数、每成功逻辑块和端到端 P95 毫秒。对话行单列 64 并发两窗。合并轮次时先分别求和再相除，分位数合并原始样本按最近秩复算。首尾配对分别比较第 1 对第 2 轮、第 4 对第 3 轮，保留失败与按计划放行的分母。

## 复现实验的输入

- 行数按后端设计 §3.7 对 Git 已跟踪与未忽略的未跟踪文件并集去重。用 UTF-8-sig 解码再按 splitlines 计算，以每文件 SHA-256 核对。C 的行数在本需求任何测试与业务变动前冻结。前置任务补充的测试也计入 D。
- 生产 Python 函数按 AST 扫描，排除函数首个文档字符串，函数体至少 4 行且结构展开长度至少 200。跨两个以上应用或包的同形函数按结构哈希记录，签名、装饰器、外部引用需另核。分组按哈希与路径追踪，序号不作跨版匹配。
- 工作区沿用测试中 policy_check 回显程序和冻结技能包，逐条构建快照，PG 时间预排放行。每次换隔离租户，用户与执行身份按清单一一对应。已有目录含 data/sample.bin 一个 4 KiB 全零文件，共享组共用一份，首次组不预建。令牌、原始租户和业务报文不随证据分发。样本引用取散列前 20 位。
- 每轮克隆同一迁移模板，在隔离测试命名空间按设计副本部署，核对镜像和 Nginx。按清单执行 64 条预热、每秒 8 条共 48 条、两组各 160 条同时放行、8 条共用、8 条首次。普通配额、四个真实 Worker 和实际沙箱。预热、注入与事后核账分开。每窗从首条可领到四副本合计终态计数达到输入数或 600 秒截止，业务时间按 PG 可领至终态，吞吐分母保留轮询尾差，PG 包络含刷新和后台。
- 对话沿用[第一阶段复核方法](../agent-loop-performance/agent-loop-performance.replay.md)的输入计划、计数和额外窗口。浏览器每轮五个入口，首轮预热保留，后十轮计时。缺仓外通道、生产主备及人工结论的部分不能由这些命令补证。

## 核对第一需求的实际提交

下面的独立检查使用项目 Python 3.12 环境，需要本地保留第一需求 Git 对象。它按基线清单只读提交中的文件，可在第二需求已有未提交改动时复算。若某个文件不符，断言会标明路径。最后用两次 Git 提交的 Python 语法树复核 F17 历史归属。

```sh
.venv/bin/python - <<'PY'
from pathlib import Path
import ast, hashlib, json, csv, subprocess

folder = Path(".code-flow/tasks/2026-12-26/codebase-simplification")
stem = folder / folder.name
revision = json.loads(stem.with_suffix(".C-revision.json").read_bytes())
ledger = stem.with_suffix(".C-files.csv")
assert hashlib.sha256(ledger.read_bytes()).hexdigest() == revision["source_ledger"]
commit = revision["commit"]
with ledger.open() as stream:
    rows = list(csv.DictReader(stream))
with subprocess.Popen(["git", "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as git:
    for row in rows:
        git.stdin.write(f'{commit}:{row["path"]}\n'.encode())
        git.stdin.flush()
        _, kind, size = git.stdout.readline().split()
        assert kind == b"blob"
        data = git.stdout.read(int(size))
        assert git.stdout.read(1) == b"\n"
        assert hashlib.sha256(data).hexdigest() == row["sha256"], row["path"]
    git.stdin.close()
assert git.returncode == 0 and len(rows) == revision["matching_code_files"]
print(commit[:12], len(rows), "matches")

audit = json.loads(stem.with_suffix(".C-F17.json").read_bytes())
assert audit["baseline"] == commit and audit["input_parent"] == revision["measurement_head"]
assert len(audit["definitions"]) == 8
for row in audit["definitions"]:
    for field, ref in (("parent", audit["input_parent"]), ("C", commit)):
        code = subprocess.check_output(["git", "show", ref + ":" + row["path"]])
        names = [n for n in ast.walk(ast.parse(code))
                 if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == row["name"]]
        assert len(names) == int(row[field] is not None)
        if names:
            assert hashlib.sha256(ast.dump(names[0]).encode()).hexdigest() == row[field]["ast_sha256"]
assert sum(item["C"] is None for item in audit["definitions"]) == 4
print("F17", 4, "absent at baseline")
PY
```

## 核对本期实际交集和净减量

以下命令只读需求目录。它逐文件检查 C、D 的改动范围与净减汇总，保留初查时的交集口径。CSV 中新增、删除均为正数，净减按删除减新增计算。每个文件的净减最多计入该文件去除空白和整行注释后的正净减，新增文件和净增行全额扣除。该算法只能筛掉部分纯排版差异，不能证明每一行都代表独立功能。

```sh
.venv/bin/python - <<'PY'
import csv, hashlib, json
from pathlib import Path

root = Path(".code-flow/tasks/2026-12-26/codebase-simplification")
def rows(label):
    with (root / f"{root.name}.{label}.csv").open() as stream:
        return list(csv.DictReader(stream))

def manifest(version):
    key = root / f"{root.name}.{version}-files.csv"
    data = json.loads((root / f"{root.name}.{version}-inputs.json").read_bytes())
    assert hashlib.sha256(key.read_bytes()).hexdigest() == data["files"]
    return {x["path"]: x for x in rows(version + "-files")}

c, d = manifest("C"), manifest("D")
initial = {x["path"] for x in rows("C-overlap")}
final = {x["path"] for x in rows("CD-scope") if x["in_first"] == "1"}
overlap = rows("CD-overlap")
assert {x["path"] for x in overlap} == initial | final
for x in overlap:
    name = x["path"]
    assert (x["in_early_check"] == "yes") == (name in initial)
    assert (x["actually_changed"] == "yes") == (name in final)
    assert x["c_sha256"] == c[name]["sha256"]
    assert x["d_sha256"] == d.get(name, {}).get("sha256", "")
    assert x["first_tasks"] and (name not in final or x["final_tasks"])
print("first check, final, common, added", len(initial), len(final), len(initial & final), len(final - initial))

changes = rows("D-diff-C")
assert len(changes) == len({r["path"] for r in changes})
assert {r["path"] for r in changes} == {
    k for k in c.keys() | d.keys() if c.get(k, {}).get("sha256") != d.get(k, {}).get("sha256")
}
for item in changes:
    name = item["path"]
    delta = int(c.get(name, {}).get("lines", 0)) - int(d.get(name, {}).get("lines", 0))
    assert delta == int(item["removed"]) - int(item["added"]) == int(item["net"])
    assert 0 <= int(item["excluded"]) <= max(0, delta)
for item in rows("D-size-C"):
    scope = item["scope"]
    relevant = [r for r in changes if scope in ("total", r["scope"])]
    for label, files in (("original", c), ("candidate", d)):
        assert int(item[label]) == sum(int(r["lines"]) for r in files.values() if scope in ("total", r["scope"]))
    for key in ("added", "removed", "net", "excluded"):
        assert int(item[key]) == sum(int(r[key]) for r in relevant)
    credited = int(item["net"]) - int(item["excluded"])
    assert credited == int(item["eligible"])
    assert int(item["gap"]) == max(0, (int(item["original"]) + 1) // 2 - credited)
    print(scope, item["net"], credited, item["gap"])
PY
```

## 复算 16 并发尾延迟

取四轮中每轮两次 16 并发窗口，按用户索引核对耗时超过两秒的样本。两秒仅为定位长尾的筛选条件，所有样本都进入分位数和吞吐。在 `tests/capacity/driver.py` 中，`_run_turn` 记录回合起点，首个增量和流结束耗时都含准备时间。`_submit_turn` 完成请求参数构造后才开始计受理耗时。将受理耗时加到回合起点只能估算受理结束时刻，结果略早或相同，因此下方间隔是共同等待时间的上界。

```sh
.venv/bin/python - <<'PY'
from pathlib import Path
import gzip, json, math
root = Path(".code-flow/tasks/2026-12-26/codebase-simplification")
for version, order in (("C", (1, 4)), ("D", (2, 3))):
    durations = []
    for n in order:
        path = root / f"{root.name}.CD-{n}.json.gz"
        data = json.loads(gzip.decompress(path.read_bytes()))
        for name, w in data.items():
            if not name.startswith("low/") or not isinstance(w, dict) or w["case"] != ["chat", 16, 8, None]:
                continue
            assert w["model_calls"] == len(w["rows"]) == 128
            durations.extend(r["stream_ms"] for r in w["rows"])
            slow = [r for r in w["rows"] if r["stream_ms"] > 2000]
            print(version, n, name, len(slow))
            if slow:
                start = min(r["started_at"] for r in slow)
                last_admission = max((r["started_at"] - start) * 1000 + r["admission_ms"] for r in slow)
                first_frame = min((r["started_at"] - start) * 1000 + r["first_delta_ms"] for r in slow)
                print("users, overlap upper bound ms", len({r["user_index"] for r in slow}), first_frame - last_admission)
    assert len(durations) == 512
    print(version, "P99", sorted(durations)[math.ceil(len(durations) * 0.99) - 1])
PY
```

## 复核切换、回退与声明测试

仅对本需求保留的脱敏事实做一致性检查。第一、第二次失败各自有一段完整的 C 版记录，均在第一次切到 D 后停止。最后一轮按 C、D、C 顺序在同一隔离数据库读写。这里核对已记录的业务结果、附件内容摘要、未结工作、模型调用和入口探测。实际发布仍须独立验收。

```sh
.venv/bin/python - <<'PY'
import csv, hashlib, json
from pathlib import Path

root = Path(".code-flow/tasks/2026-12-26/codebase-simplification")
def file(suffix):
    return root / f"{root.name}.{suffix}"
def read(suffix):
    return json.loads(file(suffix).read_bytes())
def table(suffix):
    with file(suffix).open() as stream:
        return list(csv.DictReader(stream))

images = read("CD-manifest.json")["releases"]
for i in (1, 2):
    failed = read(f"036-rollback-failure{i}.json")
    completed = read(f"036-rollback-attempt{i}.json")
    assert failed["final_status"] == "failed" and not failed["finished_rollback"]
    assert len(completed) == 1 and completed[0]["image"] == images[0]["image"]
    assert completed[0]["saved"]["rows"] == 2 and completed[0]["calls"] == 1

result = read("CD-rollback.json")
assert [x["src"] for x in result] == list("CDC")
assert len({x["run"] for x in result}) == 3
for index, stage in enumerate(result):
    assert stage["image"] == images[(0, 1, 3)[index]]["image"]
    assert stage["runs"] == 3 + index and stage["calls"] == 1
    assert stage["replays"] == index and stage["extra_calls"] == 0
    assert all(not any(stage[key].values()) for key in ("drain", "remaining"))
    assert stage["previous"] == (result[index-1]["saved"] if index else {"rows": 0, "files": []})
    assert stage["saved"]["rows"] == 2 * (1 + index)
    assert len(set(stage["saved"]["files"])) == 1 + index
    gate = stage["readiness"]
    assert gate["via_nginx"] == [200, 200] and sum(gate["members"].values()) == 16
    checks = gate["console_checks"]
    assert len(checks) >= 2
    for check in checks[-2:]:
        assert sorted(c for codes in check["probes"].values() for c in codes) == ["200"] * 12
    print(stage["src"], "probes", len(checks), "messages", stage["saved"]["rows"])
restored = read("036-restored.json")
assert restored["restored"] == "C" and restored["database_from_original_secret"]
assert sum(restored["services"].values()) == 18 and restored["default_tenant_from_config"]
assert set(restored["ingress"]["status"].values()) == {200}

tasks = table("verified.csv")
counts = table("test-counts.csv")
assert len(tasks) == 36 and all(x["status"] == "done" and "PASS" in x["verification"] for x in tasks)
assert {r["task_id"] for r in tasks} == {"TASK-" + x["task"] for x in counts}
print("tasks, commands, executions", len(tasks), len(counts), sum(int(x["tests"]) for x in counts))
for row in table("evidence.csv"):
    path = root / row["file"]
    assert path.parent == root and path.stat().st_size == int(row["bytes"])
    assert hashlib.sha256(path.read_bytes()).hexdigest() == row["sha256"], path.name
PY
```
