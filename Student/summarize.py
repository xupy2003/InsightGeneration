"""Pass rates of student runs.

    python summarize.py [--model qwen] [--arm baseline] [--problems LIST] [--per-problem] [--json OUT]

Per model and arm: runs, how many were accepted (pass@1 = accepted / runs, averaged over problems),
problems solved at least once, and how the failures split: judge verdicts (WA, TLE, RTE, CE),
no_code (an answer without a C++ block) and no_answer (the reasoning never ended, nearly always the
context window filling up). Unjudged answered runs are counted as pending, not as failures.
"""
import argparse
from collections import Counter, defaultdict
from pathlib import Path

import records as R
import settings as S


def outcome(rec: dict) -> str:
    if rec.get("status") != "answered":
        return rec.get("status") or "?"
    j = rec.get("judge")
    if j is None:
        return "pending"
    v = (j.get("verdict") or "VE").split()[0].split("(")[0]
    return v


def table(root, model=None, arm=None, problems=None):
    """{(model, arm): {problem: [records]}}"""
    keep = {R.problem_dirname(p) for p in problems} if problems else None
    out = defaultdict(lambda: defaultdict(list))
    for path, rec in R.iter_records(root, model, arm):
        if keep is not None and path.parent.name not in keep:
            continue
        out[(rec["model"], rec["arm"])][rec["problem"]].append(rec)
    return out


def stats(by_problem: dict) -> dict:
    runs = [r for recs in by_problem.values() for r in recs]
    outcomes = Counter(outcome(r) for r in runs)
    judged = [r for r in runs if outcome(r) != "pending"]
    per_problem = {p: sum(1 for r in recs if r.get("accepted")) / len(recs) for p, recs in by_problem.items()}
    toks = [r["output_tokens"] for r in runs if r.get("output_tokens") is not None]
    costs = [r["cost"] for r in runs if r.get("cost") is not None]
    return {
        "problems": len(by_problem), "runs": len(runs), "judged": len(judged),
        "accepted": sum(1 for r in runs if r.get("accepted")),
        "pass1": sum(per_problem.values()) / len(per_problem) if per_problem else 0.0,
        "solved_any": sum(1 for v in per_problem.values() if v > 0),
        "solved_all": sum(1 for p, v in per_problem.items() if v == 1.0),
        "outcomes": dict(outcomes),
        "mean_output_tokens": sum(toks) / len(toks) if toks else 0,
        "max_output_tokens": max(toks) if toks else 0,
        "cost_usd": round(sum(costs), 4) if costs else None,
        "providers": dict(Counter((r.get("openrouter") or {}).get("provider") for r in runs if r.get("openrouter"))),
        "per_problem": {p: {"accepted": sum(1 for r in recs if r.get("accepted")), "runs": len(recs),
                            "outcomes": dict(Counter(outcome(r) for r in recs))}
                        for p, recs in sorted(by_problem.items())},
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, default=S.RUNS_DIR)
    ap.add_argument("--model")
    ap.add_argument("--arm")
    ap.add_argument("--problems", help="restrict to the problems in this list")
    ap.add_argument("--per-problem", action="store_true")
    ap.add_argument("--json", type=Path, help="write the statistics here")
    args = ap.parse_args(argv)
    problems = R.read_problem_list(args.problems) if args.problems else None
    all_stats = {}
    for (model, arm), by_problem in sorted(table(args.out, args.model, args.arm, problems).items()):
        s = stats(by_problem)
        all_stats[f"{model}/{arm}"] = s
        out = " ".join(f"{k}={v}" for k, v in sorted(s["outcomes"].items()))
        print(f"{model}/{arm}: {s['problems']} problems, {s['runs']} runs, pass@1 {100 * s['pass1']:.1f}%, "
              f"solved>=1 {s['solved_any']}, solved all runs {s['solved_all']}, "
              f"output tokens mean {s['mean_output_tokens'] / 1000:.1f}k max {s['max_output_tokens'] / 1000:.1f}k"
              + (f", ${s['cost_usd']:.2f} {s['providers']}" if s["cost_usd"] is not None else "") + f" | {out}")
        if args.per_problem:
            for p, d in s["per_problem"].items():
                o = " ".join(f"{k}={v}" for k, v in sorted(d["outcomes"].items()))
                print(f"    {p:<45} {d['accepted']}/{d['runs']}  {o}")
    if args.json:
        R.write_json(args.json, all_stats)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
