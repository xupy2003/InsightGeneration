"""The grader validation (../design.md §6.7; user decisions 2026-12-03), on both students' baseline traces:

- soundness: an accepted trace reaches END. 30 accepted traces per student, one per problem;
- discrimination: a failed trace does not reach END, or its program trips a hazard. 30 failed traces per
  student, one per target problem (0 of 10 accepted);
- early stop against a full read: on 10 of each student's failed traces, does the first stop event of the
  early-stop reading match the full read's, and do both agree on END?
- save points: 5 per student, from the accepted traces, shown with their text to be checked by hand.

The early-stop gradings are exactly the engine's root gradings (same tag, same defaults) and use the probe cache
the engine uses (runs/probe_cache), so the engine later gets the failed traces' requests from the cache.

    cd Engine && source ../env.sh
    PY=python      # needs tokenizers and openai
    $PY -m Grader.validate sample                # runs/validation/sample.json: seeded, no API; never redrawn
    $PY -m Grader.validate grade --limit 2       # a smoke test on the first two traces
    $PY -m Grader.validate grade --jobs 8        # resumable: a trace already graded is not graded again
    $PY -m Grader.validate grade --exclude ReasoningGraph/lists/rebuild_old_prompt_20261203.txt   # skip problems
    $PY -m Grader.validate report                # runs/validation/report.md and savepoints.md

Another teacher on the same sample (results in their own directory; the sample is always runs/validation's):

    $PY -m Grader.validate grade --out runs/validation_mini --model gpt-5.4-mini --repair-quotes
    $PY -m Grader.validate grade --out runs/validation_mix --role-model window=gpt-5.4-mini   # one role only
    $PY -m Grader.validate grade --out runs/validation_seq --offline      # from the probe cache only, no request
    $PY -m Grader.validate report --out runs/validation_mini
    $PY -m Grader.validate compare --out runs/validation_mini       # against runs/validation (--ref): compare.md
"""
import argparse
import json
import logging
import os
import random
import sys
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import cot, grade as G, rg
from .probes import Prober, ProbeError

ENGINE = Path(__file__).resolve().parents[1]
STUDENT_RUNS = ENGINE.parent / "Student" / "runs"
RUNS = ENGINE / "runs"
VAL = RUNS / "validation"
STUDENTS = ("qwen", "gemma")
SEED = 20261203
N_AC, N_FAIL, N_FULL, N_SAVE = 30, 30, 10, 5            # per student (user decision 2026-12-03)
CONTEXT = 600                                          # characters shown on each side of a save point
log = logging.getLogger("validate")


def load(path: Path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def save(path: Path, obj) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------- the sample

def has_graph(problem: str) -> bool:
    try:
        rg.load_graph(problem)
        return True
    except rg.GraphNotAccepted:
        return False


def pools(student: str) -> tuple[dict, dict, dict]:
    """({slug: accepted runs}, {slug: failed runs} of the target problems, {slug: problem}), over the
    problems with all 10 runs finished and an accepted graph."""
    ac, fail, names = {}, {}, {}
    for d in sorted((STUDENT_RUNS / student / "baseline").iterdir()):
        recs = [load(f) for f in sorted(d.glob("run*.json"))]
        recs = [r for r in recs if r.get("status") is not None]
        if len(recs) < 10 or not has_graph(recs[0]["problem"]):
            continue
        names[d.name] = recs[0]["problem"]
        accepted = [r["run"] for r in recs if r.get("accepted")]
        if accepted:
            ac[d.name] = accepted
        else:
            fail[d.name] = [r["run"] for r in recs]
    return ac, fail, names


def draw(pool: dict, n: int, rng: random.Random) -> list[tuple[str, int]]:
    """n problems of the pool (all when fewer), one run each."""
    slugs = rng.sample(sorted(pool), min(n, len(pool)))
    return [(s, rng.choice(sorted(pool[s]))) for s in slugs]


def make_sample() -> list[dict]:
    out = []
    for student in STUDENTS:
        ac, fail, names = pools(student)
        for kind, pool, n in (("ac", ac, N_AC), ("fail", fail, N_FAIL)):
            rng = random.Random(f"{SEED}-{student}-{kind}")
            for k, (slug, run) in enumerate(draw(pool, n, rng)):
                out.append({"student": student, "set": kind, "problem": names[slug], "slug": slug, "run": run,
                            "full": kind == "fail" and k < N_FULL,
                            "record": str(STUDENT_RUNS / student / "baseline" / slug / f"run{run:02d}.json")})
        log.info("%s: %d problems with an accepted trace, %d target problems", student, len(ac), len(fail))
    return out


# ---------------------------------------------------------------- grading

def result_path(entry: dict, mode: str, out: Path | None = None) -> Path:
    return (out or VAL) / mode / entry["student"] / f"{entry['slug']}_run{entry['run']:02d}.json"


class Grader:
    """Grades sample entries with one Prober; a graph and a statement are loaded once per problem."""

    def __init__(self, client=None, out: Path | None = None, model: str | None = None, models: dict | None = None,
                 offline: bool = False, repair_quotes: bool | None = None):
        self.out = out or VAL
        kw = {"model": model} if model else {}
        self.prober = Prober(self.out / "teacher", client=client, cache_dir=RUNS / "probe_cache", models=models,
                             offline=offline, repair_quotes=repair_quotes, **kw)
        self.lock, self.problems = threading.Lock(), {}

    def problem(self, name: str):
        with self.lock:
            if name not in self.problems:
                self.problems[name] = (rg.load_graph(name), rg.statement(name))
            return self.problems[name]

    def one(self, entry: dict, mode: str) -> dict:
        path = result_path(entry, mode, self.out)
        if path.exists():
            return load(path)
        graph, statement = self.problem(entry["problem"])
        trace = cot.Trace.from_record(load(entry["record"]))
        # the engine's root grading (loop.Chain.choose_roots): this tag and the defaults, so the requests match
        result = G.grade(trace, graph, statement, self.prober, tag=f"R{entry['run']:02d}W",
                         full=True if mode == "full" else None, speed=False)     # the 2026-12-04 protocol
        result.update(student=entry["student"], set=entry["set"], run=entry["run"], mode=mode,
                      graph_version=graph.get("version"))
        save(path, result)
        return result

    def entry(self, entry: dict) -> str:
        r = self.one(entry, "early")
        out = f"{entry['student']:<5} {entry['set']:<4} " + G.line(r)
        if entry["full"]:
            f = self.one(entry, "full")
            out += f"\n{'':<11}full read: {f['class']}, {f['windows_new']}/{f['windows_available']} windows"
        return out


def run_grading(sample: list[dict], jobs: int, limit: int | None, client=None, exclude=(), out: Path | None = None,
                model: str | None = None, models: dict | None = None, offline: bool = False,
                repair_quotes: bool | None = None) -> int:
    todo = [e for e in sample if e["problem"] not in set(exclude)]
    todo = todo[:limit] if limit else todo
    grader, failed, fatal = Grader(client, out, model, models, offline, repair_quotes), 0, threading.Event()

    def job(entry):
        if fatal.is_set():
            return f"{entry['student']} {entry['problem']} run{entry['run']:02d}: skipped (an earlier fatal error)"
        try:
            return grader.entry(entry)
        except ProbeError as exc:
            if exc.fatal:
                fatal.set()
            return f"{entry['student']} {entry['problem']} run{entry['run']:02d}: not graded: {exc}"

    with ThreadPoolExecutor(max(1, jobs)) as pool:
        for text in pool.map(job, todo):
            failed += "not graded" in text or "skipped" in text
            print(text, flush=True)
    cost = grader.prober.cost()
    total = cost["total"]
    print(f"teacher: {total.get('requests', 0)} requests, {total.get('cache_hits', 0)} cached, "
          f"{total.get('input_tokens', 0):,} input and {total.get('output_tokens', 0):,} output tokens", flush=True)
    return 1 if failed else 0


# ---------------------------------------------------------------- the report

def missing_keys(result: dict) -> dict:
    """The student's route (the END route with the most held nodes, as the grader picks it): its missing key
    nodes and its committed nodes."""
    held = set(result["held"])
    e = next((x for x in result["end_routes"] if x["route"] == result.get("route")), None)
    if e is None:
        return {"route": None, "missing": [], "wrong": []}
    return {"route": e["route"], "missing": [k for k in e["keys"] if k not in held], "wrong": e["wrong"]}


def stop_of(result: dict) -> dict | None:
    s = result.get("first_stop")
    return None if s is None else {k: s.get(k) for k in ("type", "kind", "node", "pos")}


CLAIM_KINDS = ("too_slow", "off_graph")


def full_stop(early: dict, full: dict) -> dict | None:
    """The full read's first stop event. A full read confirms no too-slow method or off-graph claim, and their
    confirmation reads only the passage and the end of the output, never the trail, so the early reading's
    verdicts on them hold for the full read as well: they are added here."""
    events = [e for e in full.get("events") or []] + [
        e for e in early.get("events") or [] if e.get("type") == "D" and e.get("kind") in CLAIM_KINDS]
    if not events:
        return None
    s = min(events, key=lambda e: e["pos"])
    return {k: s.get(k) for k in ("type", "kind", "node", "pos")}


def agree(early: dict, full: dict) -> tuple[bool, bool]:
    """(the first stop events match, END matches). Stops match when both readings have none, or both have one of
    the same type and kind, about the same node for a D event."""
    a, b = stop_of(early), full_stop(early, full)
    if a is None or b is None:
        first = a is None and b is None
    else:
        first = a["type"] == b["type"] and a["kind"] == b["kind"] and (a["type"] != "D" or a["node"] == b["node"])
    return first, early["reached_end"] == full["reached_end"]


def node_line(result: dict, nid: str) -> str:
    e = result["nodes"].get(nid, {})
    claims = "; ".join(f"{c['where']}{' (slip)' if c['slip'] else ''}: {c['claim']}" for c in e.get("claims", []))
    return f"{nid}: trajectory {e.get('trajectory')}, final {e.get('final')}" + (f"; wrong claims: {claims}" if claims else "")


def report(sample: list[dict], out: Path | None = None) -> str:
    lines = ["# Grader validation", "", f"Sample: `runs/validation/sample.json` (seed {SEED}). Results: `{out or VAL}`.", ""]
    graded = []
    for e in sample:
        p, f = result_path(e, "early", out), result_path(e, "full", out)
        if p.exists():
            graded.append((e, load(p), load(f) if e["full"] and f.exists() else None))
    lines += ["## Results", "",
              "| student | set | graded | END | rate | classes |", "|---|---|---|---|---|---|"]
    for student in STUDENTS:
        for kind in ("ac", "fail"):
            rs = [r for e, r, _ in graded if e["student"] == student and e["set"] == kind]
            if not rs:
                continue
            if kind == "ac":
                good, label = sum(r["reached_end"] for r in rs), "soundness"
            else:
                good, label = sum((not r["reached_end"]) or bool(r["hazards_tripped"]) for r in rs), "discrimination"
            classes = Counter(":".join(r["class"].split(":")[:2]) for r in rs)     # without the node
            lines.append(f"| {student} | {kind} | {len(rs)}/{sum(1 for e in sample if e['student'] == student and e['set'] == kind)} "
                         f"| {sum(r['reached_end'] for r in rs)} | {label} {good}/{len(rs)} | "
                         + ", ".join(f"{k} {v}" for k, v in classes.most_common()) + " |")
    lines += ["", "## Accepted traces without END (soundness misses)", ""]
    for e, r, _ in graded:
        if e["set"] == "ac" and not r["reached_end"]:
            m = missing_keys(r)
            lines.append(f"- {e['student']} {e['problem']} run{e['run']:02d}: route {m['route']}, missing keys "
                         f"{', '.join(m['missing']) or '-'}, committed {', '.join(m['wrong']) or '-'}; stop {stop_of(r)}")
            for nid in dict.fromkeys(m["missing"] + m["wrong"]):
                lines.append(f"  - {node_line(r, nid)}")
                conf = r["confirmations"].get(nid)
                if conf:
                    lines.append(f"    - confirmation: {conf.get('final')}: {conf.get('reason')}")
    lines += ["", "## Failed traces with END and no tripped hazard (discrimination misses)", ""]
    for e, r, _ in graded:
        if e["set"] == "fail" and r["reached_end"] and not r["hazards_tripped"]:
            lines.append(f"- {e['student']} {e['problem']} run{e['run']:02d}: {r['class']}, held {', '.join(r['held'])}")
    lines += ["", "## Early stop against a full read", "",
              "Node committed in both: the node of the early reading's committed error is committed in the full read "
              "too (a too-slow method or an off-graph claim always is: its confirmation is the same).", "",
              "| trace | early stop | full-read first stop | END early / full | first stop agrees | node committed in both | windows early / full |",
              "|---|---|---|---|---|---|---|"]
    n_first = n_end = n = n_node = n_d = 0
    for e, r, f in graded:
        if f is None:
            continue
        first, end = agree(r, f)
        n, n_first, n_end = n + 1, n_first + first, n_end + end
        s = stop_of(r)
        both = "-"
        if s and s["type"] == "D":
            ok = s["kind"] in CLAIM_KINDS or s["node"] in f["committed"]
            both, n_d, n_node = ("yes" if ok else "NO"), n_d + 1, n_node + ok
        fmt = lambda s: "-" if s is None else f"{s['type']} {s['kind']} {s['node'] or ''} @{s['pos']}"
        lines.append(f"| {e['student']} {e['problem']} run{e['run']:02d} | {fmt(stop_of(r))} | {fmt(full_stop(r, f))} | "
                     f"{r['reached_end']} / {f['reached_end']} | {'yes' if first else 'NO'} | {both} | "
                     f"{r['windows_new']} / {f['windows_new']} |")
    lines += ["", f"First stop agrees on {n_first}/{n}; the early committed node is committed in the full read on "
              f"{n_node}/{n_d}; END agrees on {n_end}/{n}.", "", "## Teacher cost", ""]
    roles = Counter()
    for _, r, f in graded:
        for res in (r, f):
            if res:
                for role, c in res["cost"].items():
                    for k in ("requests", "cache_hits", "input_tokens", "output_tokens"):
                        roles[(role, k)] += c.get(k, 0)
    for role in sorted({k[0] for k in roles}):
        lines.append(f"- {role}: {roles[(role, 'requests')]} requests, {roles[(role, 'cache_hits')]} cached, "
                     f"{roles[(role, 'input_tokens')]:,} input and {roles[(role, 'output_tokens')]:,} output tokens")
    return "\n".join(lines) + "\n"


def savepoints(sample: list[dict], results: Path | None = None) -> str:
    """N_SAVE save points per student, from the accepted traces, one per trace, with the text around them."""
    out = ["# Save points to check by hand", "",
           "Each: the held nodes at the point, the passages that established them, and the text around the point "
           "(`<<<SAVE POINT>>>` marks it).", ""]
    for student in STUDENTS:
        rng = random.Random(f"{SEED}-{student}-savepoints")
        cands = []
        for e in sample:
            p = result_path(e, "early", results)
            if e["student"] == student and e["set"] == "ac" and p.exists():
                r = load(p)
                if r["save_points"]:
                    cands.append((e, r))
        for e, r in rng.sample(cands, min(N_SAVE, len(cands))):
            sp = rng.choice(r["save_points"])
            text = cot.Trace.from_record(load(e["record"])).text
            pos = sp["pos"]
            est = [x for x in r["rows"] if x["state"] == "established" and x["node"] in sp["nodes"] and x["end"] <= pos]
            out += [f"## {student} {e['problem']} run{e['run']:02d}, position {pos}", "",
                    f"Becoming held here: {', '.join(sp['nodes'])}. Held: {', '.join(sp['held'])}.", ""]
            for x in est:
                out.append(f"- {x['node']} established at {x['pos']}: \"{x['quote'][:300]}\"")
            out += ["", "```", text[max(0, pos - CONTEXT):pos] + "<<<SAVE POINT>>>" + text[pos:pos + CONTEXT], "```", ""]
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- comparing two teachers

def stop_key(result: dict) -> tuple | None:
    """The first stop event without its position: type, kind and, for a committed error, the node."""
    s = result.get("first_stop")
    return None if s is None else (s["type"], s["kind"], s.get("node") if s["type"] == "D" else None)


def cut_key(result: dict) -> tuple:
    c = result.get("cut") or {}
    return tuple(sorted(c.get("held") or [])), c.get("frontier")


def calls(result: dict) -> Counter:
    """{(role, calls | input_tokens | output_tokens)}: probe calls (requests and cache hits) and the tokens of the
    requests."""
    out = Counter()
    for role, c in result["cost"].items():
        if role != "total":
            out[(role, "calls")] += c.get("requests", 0) + c.get("cache_hits", 0)
            out[(role, "input_tokens")] += c.get("input_tokens", 0)
            out[(role, "output_tokens")] += c.get("output_tokens", 0)
    return out


def compare(sample: list[dict], ref: Path, out: Path) -> str:
    """How the early-stop gradings in `out` agree with those in `ref`, trace by trace: END, the class, the first
    stop event (type, kind, node; and its position), the cut (held nodes and frontier) and the nodes held at the
    end; then each disagreement, and the teacher calls and tokens of both."""
    pairs = []
    for e in sample:
        a, b = result_path(e, "early", ref), result_path(e, "early", out)
        if a.exists() and b.exists():
            pairs.append((e, load(a), load(b)))
    lines = ["# Grader comparison", "", f"This: `{out}`. Reference: `{ref}`. Early-stop readings of the sample "
             "(`runs/validation/sample.json`); a count is the number of traces that agree.", "",
             "| student | set | traces | soundness or discrimination, ref / this | END | class | first stop | "
             "same stop position | cut | held at the end |", "|---|---|---|---|---|---|---|---|---|---|"]
    for student in STUDENTS:
        for kind in ("ac", "fail"):
            rs = [(r, s) for e, r, s in pairs if e["student"] == student and e["set"] == kind]
            if not rs:
                continue
            good = (lambda x: x["reached_end"]) if kind == "ac" else \
                (lambda x: (not x["reached_end"]) or bool(x["hazards_tripped"]))
            cnt = lambda f: sum(1 for r, s in rs if f(r, s))
            pos = lambda x: (x.get("first_stop") or {}).get("pos")
            lines.append(f"| {student} | {kind} | {len(rs)} | {cnt(lambda r, s: good(r))} / {cnt(lambda r, s: good(s))} | "
                         f"{cnt(lambda r, s: r['reached_end'] == s['reached_end'])} | {cnt(lambda r, s: r['class'] == s['class'])} | "
                         f"{cnt(lambda r, s: stop_key(r) == stop_key(s))} | {cnt(lambda r, s: pos(r) == pos(s))} | "
                         f"{cnt(lambda r, s: cut_key(r) == cut_key(s))} | {cnt(lambda r, s: set(r['held']) == set(s['held']))} |")
    lines += ["", "## Disagreements (reference / this)", ""]
    for e, r, s in pairs:
        diffs = []
        if r["class"] != s["class"]:
            diffs.append(f"class {r['class']} / {s['class']}")
        if stop_key(r) != stop_key(s):
            diffs.append(f"first stop {stop_key(r)} / {stop_key(s)}")
        if cut_key(r) != cut_key(s):
            diffs.append(f"cut {cut_key(r)} / {cut_key(s)}")
        if diffs:
            lines.append(f"- {e['student']} {e['set']} {e['problem']} run{e['run']:02d}: " + "; ".join(diffs))
    if lines[-1] == "":
        lines.append("None.")
    tot = [sum((calls(r) for _, r, _ in pairs), Counter()), sum((calls(s) for _, _, s in pairs), Counter())]
    lines += ["", "## Teacher calls and tokens on these traces", "",
              "Calls count cache hits too; tokens count requests only.", "",
              "| role | ref calls | ref input | ref output | this calls | this input | this output |",
              "|---|---|---|---|---|---|---|"]
    for role in sorted({role for t in tot for role, _ in t}):
        lines.append(f"| {role} | " + " | ".join(f"{t[(role, k)]:,}" for t in tot
                                                 for k in ("calls", "input_tokens", "output_tokens")) + " |")
    return "\n".join(lines) + "\n"


def main(argv=None, client=None) -> int:
    ap = argparse.ArgumentParser(description="The grader validation (design.md §6.7).")
    ap.add_argument("command", choices=("sample", "grade", "report", "compare"))
    ap.add_argument("--jobs", type=int, default=8, help="traces graded at once")
    ap.add_argument("--limit", type=int, help="grade only the first N entries of the sample")
    ap.add_argument("--exclude", type=Path, help="a problem list (one per line, # comments): skip these problems, "
                    "e.g. while their graphs are being rebuilt")
    ap.add_argument("--out", type=Path, help="the results directory (default runs/validation); the sample is "
                    "always runs/validation/sample.json")
    ap.add_argument("--model", help="grade: the teacher model of every probe role (default: params.MODEL)")
    ap.add_argument("--role-model", action="append", default=[], metavar="ROLE=MODEL",
                    help="grade: the model of one probe role (window, confirm, claim, program); repeatable")
    ap.add_argument("--offline", action="store_true",
                    help="grade: answers from the probe cache only; a trace that needs a request is not graded")
    ap.add_argument("--repair-quotes", action="store_true",
                    help="grade: replace quotes copied with slips by the exact passages (params.REPAIR_QUOTES)")
    ap.add_argument("--ref", type=Path, help="compare: the reference results (default runs/validation)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)
    out = args.out or VAL
    path = VAL / "sample.json"
    if args.command == "sample":
        if path.exists():
            print(f"{path} exists: the sample is never redrawn (delete it by hand to draw again)")
            return 1
        sample = make_sample()
        save(path, sample)
        for student in STUDENTS:
            c = Counter(e["set"] for e in sample if e["student"] == student)
            print(f"{student}: {c['ac']} accepted, {c['fail']} failed ({sum(e['full'] for e in sample if e['student'] == student)} also read in full)")
        return 0
    sample = load(path)
    if args.command == "grade":
        exclude = [] if args.exclude is None else [
            x.strip() for x in args.exclude.read_text().splitlines() if x.strip() and not x.lstrip().startswith("#")]
        bad = [x for x in args.role_model if "=" not in x]
        if bad:
            ap.error(f"--role-model takes ROLE=MODEL, not {bad[0]}")
        models = dict(x.split("=", 1) for x in args.role_model)
        return run_grading(sample, args.jobs, args.limit, client, exclude, out, args.model, models, args.offline,
                           True if args.repair_quotes else None)
    if args.command == "compare":
        text = compare(sample, args.ref or VAL, out)
        (out / "compare.md").write_text(text, encoding="utf-8")
        print(text)
        return 0
    (out / "report.md").write_text(report(sample, out), encoding="utf-8")
    (out / "savepoints.md").write_text(savepoints(sample, out), encoding="utf-8")
    print((out / "report.md").read_text(encoding="utf-8"))
    print(f"save points to check: {out / 'savepoints.md'}")
    return 0

if __name__ == "__main__":
    sys.exit(main())
