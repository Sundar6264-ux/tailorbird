#!/usr/bin/env python3
"""Compare the canonical fit verdict (Job Portal's engine, stored per job by
app/intelligence/tailor.py) with the fast-model fit_verdict every tailoring run
already produces. Read only. This is the check to run before retiring either:
see docs/fit-intelligence.md, "Parity before deprecation".

    ./venv/bin/python scripts/fit_parity.py [--account SLUG] [--json]

Agreement is judged loosely on purpose, because the two vocabularies differ:
canonical good_fit ~ the fast model strong/good fit, stretch ~ stretch, not_fit ~ poor
fit. needs_clarification is reported on its own: it means the rules declined to
decide, not a disagreement.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app  # noqa: E402,F401 - runs the sys.path bootstrap for app/legacy/
from app import runs  # noqa: E402

AGREE = {("good_fit", "strong fit"), ("good_fit", "good fit"), ("stretch", "stretch"), ("not_fit", "poor fit")}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--account")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    report = runs.fit_parity(args.account)
    pairs = report["pairs"]
    decided = {k: v for k, v in pairs.items() if k[0] != "needs_clarification"}
    agree = sum(v for k, v in decided.items() if k in AGREE)
    summary = {
        "jobs_with_both": report["total"],
        "canonical_undecided": sum(v for k, v in pairs.items() if k[0] == "needs_clarification"),
        "decided": sum(decided.values()),
        "agree": agree,
        "agreement_rate": round(agree / sum(decided.values()), 3) if decided else None,
        "matrix": [{"canonical": c, "fast": h, "jobs": n} for (c, h), n in sorted(pairs.items(), key=lambda kv: -kv[1])],
    }
    if args.json:
        print(json.dumps(summary, indent=2))
        return 0
    print(f"jobs with both verdicts: {summary['jobs_with_both']}")
    print(f"canonical needs_clarification (rules declined to decide): {summary['canonical_undecided']}")
    rate = "n/a" if summary["agreement_rate"] is None else f"{summary['agreement_rate']:.0%}"
    print(f"decided by both: {summary['decided']}, agreeing: {agree} ({rate})")
    for row in summary["matrix"]:
        print(f"  {row['canonical']:<20} vs {row['fast'] or '-':<12} {row['jobs']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
