#!/usr/bin/env python3
"""Offline/online retrieval evaluation for Fluxion knowledge bases using SAG2.

Run with the SAG-Benchmark SAG2 virtualenv, which provides jieba/regex/pyuca/etc:

  /Users/jahan/workspace/SAG-Benchmark/sag2/.venv/bin/python run_eval.py \
      --modes bm25 expansion

`bm25` and `expansion` are offline baselines. `sag2` calls the real JEV
decision service. Defaults target OpenCode Go (`jev-1.16`); set
OPENCODE_API_KEY (or use JEV_BASE_URL / JEV_MODEL / OPENROUTER_API_KEY for
OpenRouter).
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import hashlib
import json
import os
import sys
import tempfile
import time
from pathlib import Path

EVAL_DIR = Path(__file__).resolve().parent
DEFAULT_SAG2_SCRIPTS = EVAL_DIR.parents[2] / "SAG-Benchmark" / "sag2" / "scripts"
K_VALUES = (1, 3, 5, 10)


def load_sag2(scripts: Path):
    if not (scripts / "sag2.py").is_file():
        raise SystemExit(
            f"SAG2 scripts not found at {scripts}; pass --sag2-scripts or set SAG2_SCRIPTS"
        )
    sys.path.insert(0, str(scripts))
    import sag2  # type: ignore

    return sag2


class ConstantScorer:
    """SAG2-shaped pipeline with uniform evidence scores (no JEV calls).

    This is the lexical-expansion baseline: BM25 + term expansion + DPP,
    without the necessary-evidence model. It is NOT real SAG2.
    """

    async def score(self, query, candidates, evidence, *, context=None):
        del query, evidence, context
        scored = [
            {**candidate, "jev_score": 1.0, "jev_model": "offline-constant"}
            for candidate in candidates
        ]
        usage = {
            "requests": 1,
            "judgments": len(candidates),
            "batches": [],
            "input_tokens": 0,
            "output_tokens": 0,
        }
        return scored, usage


def apply_phase(base_docs: list[dict], updates: list[dict], phase: str) -> list[dict]:
    docs = copy.deepcopy(base_docs)
    if phase == "after_update":
        by_id = {doc["id"]: doc for doc in docs}
        for change in updates:
            if "replace" in change:
                doc = change["replace"]
                by_id[doc["id"]] = doc
            elif "add" in change:
                doc = change["add"]
                by_id[doc["id"]] = doc
            else:
                raise ValueError(f"Unknown update entry: {change}")
        docs = list(by_id.values())
    return docs


def make_corpus(docs: list[dict]) -> list[dict]:
    return [
        {
            "idx": f"{doc['id']}_0",
            "title": doc["title"],
            "text": doc["text"],
            "path": doc.get("source_path", "doc.md"),
        }
        for doc in docs
    ]


def unique_documents(candidates: list[dict]) -> list[dict]:
    seen: set[str] = set()
    result = []
    for candidate in candidates:
        doc_id = candidate["source_id"]
        if doc_id in seen:
            continue
        seen.add(doc_id)
        result.append(candidate)
    return result


async def retrieve(sag2, index, query: str, mode: str, args, jev_client=None):
    if mode == "bm25":
        hits = index.retrieve(index.match_query(query), set(), args.candidate_k)
        return [dict(hit, score=hit.get("score", 0.0)) for hit in hits], 0.0
    scorer = jev_client if mode == "sag2" else ConstantScorer()
    started = time.perf_counter()
    result = await sag2.search_sag2(
        index,
        scorer,
        query,
        candidate_k=args.candidate_k,
        seed_k=args.seed_k,
        max_hops=args.max_hops,
        expansion_term_limit=args.expansion_term_limit,
    )
    elapsed = (time.perf_counter() - started) * 1000
    return result["candidates"], elapsed


async def evaluate_dataset(sag2, dataset: dict, mode: str, args, jev_client=None) -> dict:
    phases = ["initial", "after_update"] if dataset.get("updates") else ["initial"]
    report = {"dataset": dataset["name"], "mode": mode, "phases": {}}
    for phase in phases:
        docs = apply_phase(dataset["documents"], dataset.get("updates", []), phase)
        corpus = make_corpus(docs)
        fingerprint = hashlib.sha256(
            json.dumps(corpus, ensure_ascii=False, sort_keys=True).encode()
        ).hexdigest()
        with tempfile.TemporaryDirectory(prefix="sag2-eval-") as tmp:
            index = sag2.CorpusIndex(
                Path(tmp) / "index.sqlite",
                corpus,
                fingerprint,
                index_workers=1,
            )
            try:
                rows = []
                for question in dataset["questions"]:
                    started = time.perf_counter()
                    candidates, internal_ms = await retrieve(
                        sag2, index, question["query"], mode, args, jev_client
                    )
                    elapsed_ms = (time.perf_counter() - started) * 1000
                    ranked_docs = unique_documents(candidates)
                    doc_ids = [doc["source_id"] for doc in ranked_docs]
                    gold = set(question["gold_docs"])
                    metrics = {}
                    for k in K_VALUES:
                        top = set(doc_ids[:k])
                        metrics[f"Recall@{k}"] = len(gold & top) / len(gold)
                        metrics[f"AllEvidence@{k}"] = int(gold <= top)
                    if "must_include" in question:
                        content = " ".join(c["content"] for c in candidates[: max(10, args.top_k)]).casefold()
                        terms = [term.casefold() for term in question["must_include"]]
                        metrics[f"FactHit@{args.top_k}"] = sum(term in content for term in terms) / len(terms)
                    rows.append(
                        {
                            "id": question["id"],
                            "category": question.get("category", "unknown"),
                            "question_phase": question.get("phase", "initial"),
                            "query": question["query"],
                            "gold_docs": question["gold_docs"],
                            "retrieved_docs": doc_ids[: args.top_k],
                            "metrics": metrics,
                            "elapsed_ms": round(elapsed_ms, 2),
                            "internal_ms": round(internal_ms, 2),
                        }
                    )
            finally:
                index.close()

        def aggregate(items: list[dict]) -> dict:
            if not items:
                return {}
            keys = sorted({key for row in items for key in row["metrics"]})
            result = {
                "n": len(items),
                "mean_ms": round(sum(row["elapsed_ms"] for row in items) / len(items), 2),
            }
            for key in keys:
                values = [row["metrics"][key] for row in items if key in row["metrics"]]
                result[key] = round(sum(values) / len(values), 4)
                result[f"{key}_n"] = len(values)
            return result

        by_phase = {}
        for question_phase in sorted({row["question_phase"] for row in rows}):
            subset = [row for row in rows if row["question_phase"] == question_phase]
            by_phase[question_phase] = aggregate(subset)
        by_category = {}
        for category in sorted({row["category"] for row in rows}):
            subset = [row for row in rows if row["category"] == category]
            by_category[category] = aggregate(subset)
        report["phases"][phase] = {
            "overall": aggregate(rows),
            "by_question_phase": by_phase,
            "by_category": by_category,
            "rows": rows if args.details else None,
        }
    return report


def metric_keys(stats: dict) -> list[str]:
    return [k for k in stats if k not in ("n", "mean_ms") and not k.endswith("_n")]


def print_report(report: dict) -> None:
    print(f"\n=== {report['dataset']} | {report['mode']} ===")
    for corpus_phase, phase_data in report["phases"].items():
        overall = phase_data["overall"]
        print(
            f"  corpus={corpus_phase} n={overall['n']} mean_ms={overall['mean_ms']} "
            + " ".join(f"{key}={overall[key]}" for key in metric_keys(overall))
        )
        for q_phase, stats in phase_data["by_question_phase"].items():
            print(
                f"    question_phase={q_phase} n={stats['n']}: "
                + " ".join(f"{key}={stats[key]}" for key in metric_keys(stats))
            )
        for category, stats in phase_data["by_category"].items():
            print(
                f"    category={category} n={stats['n']}: "
                + " ".join(f"{key}={stats[key]}" for key in metric_keys(stats))
            )


async def main_async(args) -> None:
    sag2 = load_sag2(Path(args.sag2_scripts))
    datasets = []
    for name in args.datasets:
        path = Path(name)
        if not path.is_file():
            path = EVAL_DIR / "datasets" / f"{name}.json"
        datasets.append(json.loads(path.read_text(encoding="utf-8")))

    jev_client = None
    session = None
    if "sag2" in args.modes:
        if args.env_file:
            try:
                from dotenv import load_dotenv

                load_dotenv(args.env_file)
            except ImportError:
                pass
        api_key = (
            os.getenv("OPENCODE_API_KEY")
            or os.getenv("OPENROUTER_API_KEY")
            or os.getenv("JEV_API_KEY", "")
        )
        if not api_key:
            raise SystemExit(
                "mode 'sag2' needs a JEV key: set OPENCODE_API_KEY (OpenCode Go), "
                "OPENROUTER_API_KEY, or JEV_API_KEY (optionally via --env-file). "
                "Use --modes bm25 expansion for offline baselines."
            )
        using_opencode = bool(os.getenv("OPENCODE_API_KEY"))
        default_base_url = (
            "https://opencode.ai/inference/go/systemone/v1/systemone"
            if using_opencode
            else "https://openrouter.ai/api/alpha/decisions"
        )
        default_model = "jev-1.16" if using_opencode else "typesafe/jev-1.13"
        import aiohttp

        session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=args.timeout), trust_env=True
        )
        jev_options = {}
        if using_opencode or "opencode.ai" in (args.jev_base_url or os.getenv("JEV_BASE_URL", "")):
            # Jev 1.16 rejects batches close to its 64K context with max_tokens_exceeded.
            jev_options = {"max_request_tokens": 48000, "max_candidate_tokens": 24000}
        class RetryingJevClient(sag2.JevClient):
            async def request(self, payload):
                for attempt in range(4):
                    try:
                        return await super().request(payload)
                    except aiohttp.ClientResponseError as error:
                        if error.status == 403 and attempt < 3:
                            await asyncio.sleep(1.5 * (attempt + 1))
                            continue
                        raise

        jev_client = RetryingJevClient(
            session,
            args.jev_base_url or os.getenv("JEV_BASE_URL", default_base_url),
            args.jev_model or os.getenv("JEV_MODEL", default_model),
            api_key,
            **jev_options,
        )
    try:
        reports = []
        for dataset in datasets:
            for mode in args.modes:
                report = await evaluate_dataset(sag2, dataset, mode, args, jev_client)
                reports.append(report)
                print_report(report)
        if args.output:
            output = Path(args.output)
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(json.dumps(reports, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(f"\nwrote {output}")
    finally:
        if session is not None:
            await session.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--modes", nargs="+", choices=["bm25", "expansion", "sag2"], default=["bm25", "expansion"]
    )
    parser.add_argument("--datasets", nargs="+", default=["platform_docs", "customer_kb"])
    parser.add_argument("--sag2-scripts", default=os.getenv("SAG2_SCRIPTS", str(DEFAULT_SAG2_SCRIPTS)))
    parser.add_argument("--candidate-k", type=int, default=100)
    parser.add_argument("--seed-k", type=int, default=10)
    parser.add_argument("--max-hops", type=int, default=2)
    parser.add_argument("--expansion-term-limit", type=int, default=20)
    parser.add_argument("--top-k", type=int, default=10)
    parser.add_argument("--timeout", type=float, default=300)
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--jev-base-url")
    parser.add_argument("--jev-model")
    parser.add_argument("--output")
    parser.add_argument("--details", action="store_true")
    args = parser.parse_args()
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
