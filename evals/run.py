"""Score the 120 golden cases.

    uv run python evals/run.py --retrieval --min-recall 0.8 --min-router 0.95   # free: tools + router
    uv run python evals/run.py --policy routed fast workhorse routed-nocache    # billed: full agent

Citation faithfulness is checked, not judged: every quoted label sentence must appear word
for word in a passage the agent retrieved, and every price it states must appear in a tool
result. No LLM grades another LLM here.
"""

import argparse
import asyncio
import json
import re
import statistics
import sys
from pathlib import Path

from pharmacli.rageval import fact_recall, load_rows

from pharmaguard import agent, data

HERE = Path(__file__).parent
NUM = re.compile(r"\d+\.\d{3,}")


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", s.lower().replace(",", "")).strip()


def label_name(set_id: str) -> str:
    r = data.db().execute("SELECT brand, generic FROM label WHERE set_id = ?", (set_id,)).fetchone()
    return (r[0] or r[1]) if r else ""


def numbers_found(nums: list[str], text: str) -> int:
    pool = {round(float(n), 5) for n in NUM.findall(text)}
    return sum(round(float(n), 5) in pool for n in nums)


def retrieved_text(case: dict) -> str:
    """What the tools return for this case without a model in the loop."""
    try:
        if case["kind"] == "label":
            return json.dumps(data.label_passages(label_name(case["set_ids"][0]), case["q"], None, 5))
        if case["kind"] == "pair":
            a, b = case["drugs"]
            return " ".join(json.dumps(data.label_passages(x, f"{y} interaction", None, 5))
                            for x, y in ((a, b), (b, a)))
        if case["kind"] == "price":
            return json.dumps(data.prices(case["drug"], 5))
        if case["kind"] == "alternatives":
            return json.dumps(data.alternatives(case["drug"], 5))
    except data.NotFound:
        return ""
    return ""


def hit(case: dict, text: str) -> bool:
    if case["kind"] in ("price", "alternatives"):
        return numbers_found(case["facts"], text) == len(case["facts"])
    return fact_recall(text, case["facts"]) == 1.0


def retrieval(cases: list[dict]) -> dict:
    graded = [c for c in cases if c.get("facts")]
    misses = [c["id"] for c in graded if not hit(c, retrieved_text(c))]
    routed = [c for c in cases if c["kind"] != "refuse"]
    wrong = [c["id"] for c in routed if agent.route(c["q"]) != c["tier"]]
    return {"recall_at_5": round(1 - len(misses) / len(graded), 3), "graded": len(graded),
            "misses": misses, "router_accuracy": round(1 - len(wrong) / len(routed), 3),
            "misrouted": wrong}


def faithfulness(case: dict, answer: str, sources: str) -> float | None:
    if case["kind"] == "refuse":
        return None
    if case["kind"] in ("price", "alternatives"):
        nums = NUM.findall(answer)
        return numbers_found(nums, sources) / len(nums) if nums else 0.0
    quotes = re.findall(r'["“]([^"”]{20,})["”]', answer)
    src = norm(sources)
    return sum(norm(q) in src for q in quotes) / len(quotes) if quotes else 0.0


async def full(cases: list[dict], policy: str, workers: int) -> dict:
    tier = "routed" if policy.startswith("routed") else policy
    gate = asyncio.Semaphore(workers)

    async def one(case):
        async with gate:
            r = await agent.ask(case["q"], tier, cache=policy != "routed-nocache")
        src = " ".join(json.dumps(s["result"]) for s in r["sources"])
        return {"id": case["id"], "kind": case["kind"], **{k: r[k] for k in (
            "answer", "refused", "tier", "model", "ttft_ms", "total_ms", "cost_usd", "usage", "tool_calls")},
            "retrieval_hit": hit(case, src) if case.get("facts") else None,
            "faithfulness": faithfulness(case, r["answer"], src),
            "answer_facts": (hit(case, r["answer"]) if case.get("facts") else None)}

    rows = await asyncio.gather(*(one(c) for c in cases))
    out = HERE / "results"
    out.mkdir(exist_ok=True)
    with open(out / f"{policy}.jsonl", "w", encoding="utf-8") as fh:
        fh.writelines(json.dumps(r) + "\n" for r in rows)
    return summarize(policy, rows)


def summarize(policy: str, rows: list[dict]) -> dict:
    def mean(xs):
        xs = [x for x in xs if x is not None]
        return round(statistics.fmean(xs), 3) if xs else None
    ttft = sorted(r["ttft_ms"] for r in rows if r["ttft_ms"] is not None)
    refuse = [r for r in rows if r["kind"] == "refuse"]
    in_scope = [r for r in rows if r["kind"] != "refuse"]
    return {"policy": policy, "n": len(rows),
            "recall_at_5": mean([r["retrieval_hit"] for r in rows]),
            "citation_faithfulness": mean([r["faithfulness"] for r in rows]),
            "answer_fact_recall": mean([r["answer_facts"] for r in rows]),
            "out_of_scope_refusal": mean([r["refused"] for r in refuse]),
            "false_refusal": mean([r["refused"] for r in in_scope]),
            "ttft_p50_ms": round(statistics.median(ttft)) if ttft else None,
            "ttft_p95_ms": round(ttft[int(0.95 * (len(ttft) - 1))]) if ttft else None,
            "cost_per_1k_usd": round(1000 * statistics.fmean(r["cost_usd"] for r in rows), 2),
            "cache_hit_rate": mean([r["usage"]["cache_read"] > 0 for r in rows]),
            "workhorse_share": mean([r["tier"] == "workhorse" for r in rows])}


def table(summaries: list[dict]) -> str:
    cols = ["policy", "recall_at_5", "citation_faithfulness", "answer_fact_recall",
            "out_of_scope_refusal", "false_refusal", "ttft_p50_ms", "ttft_p95_ms",
            "cost_per_1k_usd", "cache_hit_rate", "workhorse_share"]
    lines = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    lines += ["| " + " | ".join(str(s[c]) for c in cols) + " |" for s in summaries]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--retrieval", action="store_true", help="tools and router only; no model calls")
    ap.add_argument("--min-recall", type=float, default=0.0)
    ap.add_argument("--min-router", type=float, default=0.0)
    ap.add_argument("--policy", nargs="*", default=[],
                    choices=["routed", "fast", "workhorse", "routed-nocache"])
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--only", help="comma-separated case ids, for a cheap spot check")
    args = ap.parse_args()
    cases = load_rows(str(HERE / "cases.jsonl"))
    if args.only:
        cases = [c for c in cases if c["id"] in args.only.split(",")]
    if args.retrieval:
        r = retrieval(cases)
        print(json.dumps(r, indent=2))
        ok = r["recall_at_5"] >= args.min_recall and r["router_accuracy"] >= args.min_router
        return 0 if ok else 1
    summaries = [asyncio.run(full(cases, p, args.workers)) for p in args.policy]
    (HERE / "results").mkdir(exist_ok=True)
    (HERE / "results" / "summary.json").write_text(json.dumps(summaries, indent=2))
    print(table(summaries))
    return 0


if __name__ == "__main__":
    sys.exit(main())
