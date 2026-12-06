"""Grading one chain of thought, or the part of it after a save point (../design.md §6.3).

grade() runs the local checks, then reads the windows from `start` in order:
- an accepted trace is read whole, and every node the windows leave wrong is adjudicated (the final review);
- any other trace stops after the window of its first committed error or stall: the first wrong state of a
  node is confirmed (the adjudication rule, effort high), and so are too-slow methods and off-graph wrong
  claims; a self-correction lets reading go on. They are confirmed in text order, and the first committed one
  ends the confirming: nothing after it is read (sequential confirmation, params.CONFIRM_BATCH).
A continuation from save point x is graded with start=x and carried=carry(result_of_the_prefix, x): the
prefix's rows keep their positions, since the continuation's text begins with the prefix unchanged.

The command line grades Student records (the baseline) and writes Engine/runs/<model>/<slug>/grade/:

    cd Engine
    python3 -m Grader.grade --model qwen --problem 2025/J-stacking-cups --runs 1 2 --dry-run
    python3 -m Grader.grade --model qwen --problem 2025/J-stacking-cups --runs 1 2

--dry-run makes no model call: it shows each trace's windows and local stop events. The real run needs
OPENAI_API_KEY (source ../env.sh) and runs on the login node.
"""
import argparse
import json
import logging
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import checks, cot, fold
from . import params as Pm
from .probes import Prober, ProbeError, Tally
from .rg import load_graph, problems, statement as load_statement

ENGINE = Path(__file__).resolve().parents[1]
STUDENT_RUNS = ENGINE.parent / "Student" / "runs"
RUNS = ENGINE / "runs"
SCHEMA = "grader-v1"
log = logging.getLogger("grader")


def carry(result: dict, x: int) -> dict:
    """The part of a grading that lies before position x, for grading a continuation that starts at x."""
    return {"x": x, "rows": [dict(r) for r in result["rows"] if r["pos"] < x],
            "items": [dict(i) for i in result["items"] if i["pos"] < x],
            "windows": [dict(w) for w in result["windows"] if w["start"] < x]}


def grade(trace: cot.Trace, graph: dict, statement: str, prober: Prober, *, tag: str = "W", start: int = 0,
          carried: dict | None = None, full: bool | None = None, program: bool | None = None,
          speed: bool | None = None, route_programs: dict | None = None,
          lookahead: int = 1, max_idle: int | None = Pm.MAX_IDLE_WINDOWS, workers: int = 4) -> dict:
    """The grading of trace.text[start:] (see the module docstring).

    tag: the prefix of this grading's window labels (W01, W02, ...); every grading of one chain needs its own.
    full: read every window (default: when the trace is accepted). program: run the program probe (default:
    when the text reached END and the program was not accepted). speed: run the speed probe, which is told that
    the program exceeded the time limit (default: when the program probe ran and the verdict is TLE; user
    decision 2026-12-04). route_programs: {tuple(END route nodes): accepted program}, the speed probe's reference
    for the route the text reached. lookahead: windows asked at once; with 1,
    nothing after a stop is paid for. max_idle: stop after this many windows without a newly established node."""
    full = bool(trace.accepted) if full is None else full
    carried = carried or {}
    if carried and carried.get("x") != start:
        raise ValueError(f"the carried state ends at {carried.get('x')}, not at start {start}")
    by_id = {n["id"]: n for n in graph["nodes"]}
    tally = Tally()
    rows = [dict(r) for r in carried.get("rows", [])]
    items = [dict(i) for i in carried.get("items", [])]
    read = [dict(w) for w in carried.get("windows", [])]
    local = checks.local_events(trace, start)
    local_stop = local[0]["pos"] if local else None
    wins = cot.windows(trace, start)
    for w in wins:
        w["where"] = f"{tag}{w['index']:02d}"
    confirmations, claims, stop = {}, {}, None
    established = {r["node"] for r in rows if r["state"] == "established"}
    idle = 0

    def confirm(pool, new_rows, new_items) -> str | None:
        """Confirm the window's first wrong states and claims in text order, Pm.CONFIRM_BATCH at a time, until one
        is committed (sequential confirmation, user decision 2026-12-04). Reading stops at the first stop event,
        so nothing after a committed error, a stall or a local stop event is confirmed: the first stop is the
        same as when every candidate is confirmed. "D" for a committed error, "S" for a stall."""
        stalls = [it["pos"] for it in new_items if it["type"] == "stalls"]
        limit = min(stalls + ([local_stop] if local_stop is not None else []), default=None)
        # ties: a node's error before a claim, the order in which summarize() sorts its stop events
        todo = sorted([(r["pos"], 0, r) for r in new_rows if r["state"] == "wrong" and r["node"] not in confirmations]
                      + [(it["pos"], 1, it) for it in new_items
                         if it["type"] == "too_slow" or (it["type"] == "off_graph" and it["wrong"])],
                      key=lambda c: (c[0], c[1]))
        if limit is not None:
            todo = [c for c in todo if c[0] <= limit]
        size = max(1, Pm.CONFIRM_BATCH)
        for i in range(0, len(todo), size):
            chunk = todo[i:i + size]
            jobs = [pool.submit(prober.confirm_node, graph, statement, trace, by_id[x["node"]],
                                fold.trail(trace, rows, x["node"]), read, trace.label, tally) if kind == 0 else
                    pool.submit(prober.confirm_claim, graph, statement, trace, x, fold.context(trace, x["pos"], x["end"]),
                                by_id.get(x.get("node")), trace.label, tally)
                    for _, kind, x in chunk]
            committed = False
            for (_, kind, x), job in zip(chunk, jobs):
                if kind == 0:
                    conf = dict(job.result(), trigger=x["where"], pos=x["pos"])
                    fold.mark_slips(rows, x["node"], conf, later=True)
                    confirmations[x["node"]] = conf
                    committed |= conf["final"] == "wrong"
                else:
                    claims[fold.item_key(x)] = job.result()
                    committed |= claims[fold.item_key(x)]["verdict"] == "kept"
            if committed:
                return "D"
        return "S" if stalls else None

    with ThreadPoolExecutor(max_workers=max(workers, lookahead)) as pool:
        i = 0
        while i < len(wins) and stop is None:
            batch = wins[i:i + max(1, lookahead)]
            if not full and local_stop is not None:
                batch = [w for w in batch if w["start"] < local_stop]
                if not batch:
                    stop = {"reason": f"S:{local[0]['kind']}", "pos": local_stop, "where": None}
                    break
            answers = list(pool.map(lambda w: prober.window(graph, statement, trace, w, trace.label, tally), batch))
            for w, ans in zip(batch, answers):
                new_rows, new_items = fold.rows_of(w, ans, w["where"])
                rows += new_rows
                items += new_items
                read.append({"where": w["where"], "start": w["start"], "end": w["end"], "focus": ans.get("focus"),
                             "salvaged": bool(ans.get("salvaged")), "repaired": ans.get("repaired", 0)})
                if not full:
                    kind = confirm(pool, new_rows, new_items)
                    if kind:
                        stop = {"reason": kind, "pos": w["end"], "where": w["where"]}
                        break
                    if local_stop is not None and local_stop < w["end"]:
                        stop = {"reason": f"S:{local[0]['kind']}", "pos": local_stop, "where": w["where"]}
                        break
                new = {r["node"] for r in new_rows if r["state"] == "established"} - established
                established |= new
                idle = 0 if new else idle + 1
                if max_idle and idle >= max_idle and not full:
                    stop = {"reason": "idle", "pos": w["end"], "where": w["where"]}
                    break
            i += len(batch)

        if full:        # the final review: every node the windows leave wrong, over its whole trail
            raw = fold.node_table(graph, [dict(r) for r in rows], read, {}, start)
            targets = [nid for nid, e in raw.items() if e["final"] == "wrong"]
            jobs = {nid: pool.submit(prober.confirm_node, graph, statement, trace, by_id[nid],
                                     fold.trail(trace, rows, nid), read, trace.label, tally) for nid in targets}
            for nid, job in jobs.items():
                last = [r for r in rows if r["node"] == nid and r["state"] == "wrong"][-1]
                conf = dict(job.result(), trigger=last["where"], pos=last["pos"])
                fold.mark_slips(rows, nid, conf, later=False)
                confirmations[nid] = conf

    summary = fold.summarize(trace, graph, rows, items, read, confirmations, claims, local, start,
                             limit_at_stop=not full)
    prog = None
    if program or (program is None and summary["reached_end"] and trace.accepted is False and trace.code):
        prog = prober.program(graph, statement, trace.code, trace.label, tally)
    slow = None
    if trace.code and (speed or (speed is None and prog is not None and trace.verdict == "TLE")):
        ref = next((route_programs[tuple(e["nodes"])] for e in summary["end_routes"]
                    if e["reached"] and tuple(e["nodes"]) in (route_programs or {})), None)
        slow = prober.speed(graph, statement, trace.code, ref, trace.label, tally)
    tripped = [h["hazard_id"] for h in (prog or {}).get("hazards", []) if h.get("status") == "tripped"]
    return {"schema": SCHEMA, "label": trace.label, "problem": graph.get("problem"), "tag": tag, "start": start,
            "full": full, "accepted": trace.accepted, "chars": len(trace.text), "answer_start": trace.answer_start,
            "windows": read, "windows_new": len(read) - len(carried.get("windows", [])), "windows_available": len(wins),
            "stopped": stop, "local_events": local, "rows": rows, "items": items,
            "confirmations": confirmations, "claims": claims, **summary,
            "program": prog, "speed": slow, "hazards_tripped": tripped,
            "class": fold.classify(summary, trace.accepted, tripped, bool((slow or {}).get("spots"))),
            "cost": tally.as_dict()}


# ---------------------------------------------------------------- command line

def _write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def records(model: str, arm: str, slug: str, runs) -> list[Path]:
    files = sorted((STUDENT_RUNS / model / arm / slug).glob("run*.json"))
    if runs:
        files = [f for f in files if f.stem in {f"run{r:02d}" for r in runs}]
    return files


def line(result: dict) -> str:
    stop = result["stopped"] or {}
    cut = result["cut"]
    total = result["cost"].get("total", {})
    return (f"{result['label']:<40} {'AC' if result['accepted'] else 'fail':<4} {result['class']:<34} "
            f"windows {result['windows_new']}/{result['windows_available']}  stop {stop.get('reason', '-'):<14} "
            f"held {','.join(result['held']) or '-':<20} cut {cut['pos']:>7} ({cut['progress']} on route {cut['route']}, "
            f"f={cut['frontier']})  teacher {total.get('input_tokens', 0):,} in / {total.get('output_tokens', 0):,} out")


def main(argv=None, client=None) -> int:
    ap = argparse.ArgumentParser(description="Grade Student records against the problem's reasoning graph.")
    ap.add_argument("--model", required=True, help="the student: qwen or gemma")
    ap.add_argument("--problem", required=True, help="e.g. 2025/J-stacking-cups")
    ap.add_argument("--runs", nargs="+", type=int, help="run numbers (default: every finished record)")
    ap.add_argument("--arm", default="baseline")
    ap.add_argument("--full", action="store_true", help="read every window even when the program was not accepted")
    ap.add_argument("--dry-run", action="store_true", help="no model calls: windows and local stop events only")
    ap.add_argument("--out", type=Path, help="default: Engine/runs/<model>/<slug>/grade")
    ap.add_argument("--jobs", type=int, default=4, help="records graded at once")
    ap.add_argument("--lookahead", type=int, default=1)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)

    P = problems()
    problem = P.normalize(args.problem)
    slug = P.slug_of(problem)
    graph = load_graph(problem)
    stmt = load_statement(problem)
    out = args.out or RUNS / args.model / slug / "grade"
    traces = []
    for f in records(args.model, args.arm, slug, args.runs):
        rec = json.loads(f.read_text(encoding="utf-8"))
        if rec.get("status") is None:
            continue                                    # not finished yet
        traces.append((f, cot.Trace.from_record(rec)))
    if not traces:
        print(f"no finished records under {STUDENT_RUNS / args.model / args.arm / slug}")
        return 1
    if args.dry_run:
        for f, t in traces:
            wins = cot.windows(t)
            local = checks.local_events(t)
            print(f"{t.label:<40} {'AC' if t.accepted else 'fail':<4} {len(t.text):>9,} chars  {len(wins):>2} windows  "
                  f"breaks {len(cot.breaks(t)):>4}  local stops: "
                  + (", ".join(f"{e['kind']}@{e['pos']}" for e in local) or "none"))
        return 0

    prober = Prober(out, client=client)

    def one(item):
        f, t = item
        result = grade(t, graph, stmt, prober, full=args.full or None, lookahead=args.lookahead)
        _write(out / f.name, result)
        return result

    failed = 0
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        for (f, t), job in zip(traces, [pool.submit(one, x) for x in traces]):
            try:
                print(line(job.result()), flush=True)
            except ProbeError as exc:
                failed += 1
                print(f"{t.label}: not graded: {exc}", flush=True)
                if exc.fatal:
                    break
    cost = prober.cost()["total"]
    print(f"teacher: {cost.get('requests', 0)} requests, {cost.get('cache_hits', 0)} cached, "
          f"{cost.get('input_tokens', 0):,} input and {cost.get('output_tokens', 0):,} output tokens; results in {out}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
