"""Retrieval evaluation on the golden set: recall@5 and MRR for full-text and hybrid.

  python tests/retrieval/evaluate.py --vault <vault> [--mode fts|hybrid|both] [--embedder ollama|fake]

Decision rule from the spec: leave hybrid off unless it beats full-text by at least 10 points of recall@5.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ENGINE = Path(__file__).resolve().parents[2] / "engine"
sys.path.insert(0, str(ENGINE))

from shmem.api import Engine  # noqa: E402
from shmem.search import search  # noqa: E402

GOLDEN = Path(__file__).with_name("golden.json")


def score(results: dict, golden: list, k: int = 5) -> dict:
    hit = rr = 0.0
    misses = []
    for g in golden:
        ranked = results[g["id"]]
        pos = next((i for i, nid in enumerate(ranked, 1) if nid in g["answers"]), None)
        if pos is not None and pos <= k:
            hit += 1
        if pos is not None:
            rr += 1.0 / pos
        else:
            misses.append(g["id"])
    n = len(golden)
    return {"recall@5": round(100 * hit / n, 1), "mrr": round(rr / n, 3), "questions": n, "never_found": misses}


def run_fts(eng, golden):
    out, t0 = {}, time.perf_counter()
    for g in golden:
        out[g["id"]] = [h.id for h in search(eng.index, g["question"], status="accepted", limit=10)]
    return out, (time.perf_counter() - t0) * 1000 / len(golden)


def run_hybrid(eng, golden, embedder):
    from shmem_vector import hybrid
    out, t0 = {}, time.perf_counter()
    for g in golden:
        out[g["id"]] = [h.id for h in hybrid.search(eng, g["question"], embedder=embedder, status="accepted", limit=10, expand=False)]
    return out, (time.perf_counter() - t0) * 1000 / len(golden)


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--vault", required=True)
    p.add_argument("--mode", default="both", choices=["fts", "hybrid", "both"])
    p.add_argument("--embedder", default="ollama", choices=["ollama", "fake"])
    p.add_argument("--model")
    p.add_argument("--build", action="store_true", help="(re)build vectors first")
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))["questions"]
    report = {}
    with Engine(args.vault) as eng:
        eng.ensure_index()
        ids = {r[0] for r in eng.index.conn.execute("SELECT id FROM notes")}
        absent = [a for g in golden for a in g["answers"] if a not in ids]
        if absent:
            print("golden answers missing from this vault:", absent, file=sys.stderr)
            return 2
        if args.mode in ("fts", "both"):
            res, ms = run_fts(eng, golden)
            report["fts"] = {**score(res, golden), "avg_ms_per_query": round(ms, 1)}
        if args.mode in ("hybrid", "both"):
            from shmem_vector import hybrid
            from shmem_vector.embed import FakeEmbedder, OllamaEmbedder
            emb = FakeEmbedder() if args.embedder == "fake" else OllamaEmbedder(args.model or hybrid.settings(eng).get("embed_model", hybrid.DEFAULT_MODEL))
            if args.build:
                report["build"] = hybrid.build(eng, emb, progress=lambda a, b: print(f"  embedded {a}/{b}", file=sys.stderr))
            res, ms = run_hybrid(eng, golden, emb)
            report["hybrid"] = {**score(res, golden), "avg_ms_per_query": round(ms, 1), "model": emb.model}
    if "fts" in report and "hybrid" in report:
        gain = report["hybrid"]["recall@5"] - report["fts"]["recall@5"]
        report["decision"] = {"recall@5_gain_points": round(gain, 1), "threshold": 10.0,
                              "hybrid_on": gain >= 10.0}
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
