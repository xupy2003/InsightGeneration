"""Judge run records on the CPU: the unjudged ones, or all of them again.

    python grade.py [--model qwen] [--arm baseline] [--workers 8]          # answered runs without a verdict
    python grade.py --model qwen --arm baseline --rejudge                  # every answered run again

generate.py judges as it goes; this is for runs generated with --no-judge, runs whose judging was cut
off with the job, and re-judging after a judge fix. A judge error leaves the run unjudged (judge_error
says why) so that the next call tries again.
"""
import argparse
import logging
from pathlib import Path

import judging as JG
import records as R
import settings as S

log = logging.getLogger("student.grade")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, default=S.RUNS_DIR)
    ap.add_argument("--model")
    ap.add_argument("--arm")
    ap.add_argument("--rejudge", action="store_true")
    ap.add_argument("--workers", type=int, default=S.JUDGE_WORKERS)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    todo = [(p, r) for p, r in R.iter_records(args.out, args.model, args.arm)
            if r.get("status") == "answered" and r.get("code") and (args.rejudge or r.get("judge") is None)]
    log.info("%d runs to judge", len(todo))
    if not todo:
        return 0
    changed = 0
    with JG.pool(args.workers) as pool:
        futs = {pool.submit(JG.judge, r["problem"], r["code"]): (p, r) for p, r in todo}
        for fut, (path, rec) in futs.items():
            before = (rec.get("judge") or {}).get("verdict")
            try:
                JG.apply(rec, fut.result())
            except Exception as e:
                JG.apply(rec, None, f"{type(e).__name__}: {e}")
                log.error("%s: judge error %s", path, e)
            R.write_json(path, rec)
            after = (rec.get("judge") or {}).get("verdict")
            if before is not None and before != after:
                changed += 1
                log.info("%s: %s -> %s", path, before, after)
    if args.rejudge:
        log.info("%d verdicts changed", changed)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
