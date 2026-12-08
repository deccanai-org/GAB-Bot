"""Retrieval hit rates over tests/eval/*.yaml, keyword-only versus hybrid (vectors + reranker).

    python scripts/eval_hybrid.py --mode keyword
    python scripts/eval_hybrid.py --mode hybrid --model-dir models

No answer is generated and nothing leaves the machine: only which FAQ entries retrieval returns.
  hit@1 / hit@6: a gold entry (paraphrases.yaml `ok`) or, for the other files, an entry containing the
    case's `must_include` phrases, is first / among the retrieved entries.
  no-evidence: a question the FAQ should not answer (a negative case, or an expected outcome that
    never says `answered`) got no entries at all.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gab_faq.knowledge import KnowledgeBase  # noqa: E402
from gab_faq.rag import models  # noqa: E402
from gab_faq.retrieval import LocalRetriever  # noqa: E402

FIXTURE = ROOT / "tests/fixtures/knowledge-phase6"
CURRENT = ROOT / "knowledge/current"
SUITES = (
    ("paraphrases", "tests/eval/paraphrases.yaml", FIXTURE),
    ("phase62", "tests/eval/phase62-questions.yaml", FIXTURE),
    ("phase5", "tests/eval/phase5-questions.yaml", FIXTURE),
    ("questions", "tests/eval/questions.yaml", CURRENT),
)


def evaluate(name, cases_path, directory, limit):
    knowledge = KnowledgeBase(directory)
    retriever = LocalRetriever(knowledge)
    rows = []
    for case in yaml.safe_load((ROOT / cases_path).read_text(encoding="utf-8")):
        question = case.get("q") or case.get("question")
        role = case.get("role", "unknown")
        entries = [c.entry for c in retriever.retrieve(question, role, limit=limit).candidates]
        if "ok" in case or "must_include" in case or "must_include_any" in case:
            if "ok" in case:
                ids = [e.id for e in entries]
                hit1 = bool(ids) and ids[0] in case["ok"]
                hit = any(i in case["ok"] for i in ids)
            else:
                every = [str(p).lower() for p in case.get("must_include", [])]
                anyof = [str(p).lower() for p in case.get("must_include_any", [])]
                texts = [f"{e.title}\n{e.body}".lower() for e in entries]

                def ok(chunk):
                    return all(p in " ".join(chunk) for p in every) and (
                        not anyof or any(p in " ".join(chunk) for p in anyof)
                    )

                hit1, hit = ok(texts[:1]), ok(texts)
            rows.append(
                {
                    "id": case["id"],
                    "kind": "positive",
                    "hit1": hit1,
                    "hit": hit,
                    "empty": not entries,
                    "ids": [e.id for e in entries],
                }
            )
            continue
        allowed = case.get("allow") or case.get("outcome") or []
        if case.get("neg") or (allowed and "answered" not in allowed):
            if "answered" in allowed:
                continue
            rows.append(
                {
                    "id": case["id"],
                    "kind": "negative",
                    "empty": not entries,
                    "ids": [e.id for e in entries],
                }
            )
    positives = [r for r in rows if r["kind"] == "positive"]
    negatives = [r for r in rows if r["kind"] == "negative"]
    return {
        "suite": name,
        "positives": len(positives),
        "hit@1": sum(r["hit1"] for r in positives),
        "hit@limit": sum(r["hit"] for r in positives),
        "positives_without_evidence": sum(r["empty"] for r in positives),
        "negatives": len(negatives),
        "negatives_no_evidence": sum(r["empty"] for r in negatives),
        "rows": rows,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("keyword", "hybrid"), default="hybrid")
    parser.add_argument("--model-dir", type=Path, default=ROOT / "models")
    parser.add_argument("--limit", type=int, default=6)
    parser.add_argument("--json", type=Path, help="write every row here")
    args = parser.parse_args()
    if args.mode == "keyword":
        models.reset(disabled=True)
    else:
        models.configure("BAAI/bge-small-en-v1.5", args.model_dir)
        if models.embedder() is None or models.reranker() is None:
            raise SystemExit(f"Models not found in {args.model_dir}: hybrid mode needs them")
    results = [evaluate(name, path, directory, args.limit) for name, path, directory in SUITES]
    print(f"mode={args.mode} limit={args.limit}")
    print(
        f"{'suite':12} {'pos':>4} {'hit@1':>6} {'hit@N':>6} {'miss-empty':>10} {'neg':>4} {'neg-empty':>9}"
    )
    totals = [0] * 6
    for r in results:
        row = (
            r["positives"],
            r["hit@1"],
            r["hit@limit"],
            r["positives_without_evidence"],
            r["negatives"],
            r["negatives_no_evidence"],
        )
        totals = [a + b for a, b in zip(totals, row)]
        print(
            f"{r['suite']:12} {row[0]:>4} {row[1]:>6} {row[2]:>6} {row[3]:>10} {row[4]:>4} {row[5]:>9}"
        )
    p, h1, hn, me, n, ne = totals
    print(f"{'TOTAL':12} {p:>4} {h1:>6} {hn:>6} {me:>10} {n:>4} {ne:>9}")
    print(
        f"hit@1 {h1 / p:.1%}  hit@{args.limit} {hn / p:.1%}  no-evidence on negatives {ne / n:.1%}"
    )
    if args.json:
        args.json.write_text(json.dumps(results, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
