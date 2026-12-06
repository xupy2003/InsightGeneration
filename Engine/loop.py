"""The engine loop (design.md §3): one chain per (student, problem), resumable.

    cd Engine && source ../env.sh
    PY=python      # needs tokenizers and openai
    $PY loop.py --student qwen --problems 2025/J-stacking-cups 2024/K-tower-of-noiha --pairs 2
    $PY loop.py --student gemma --problems-file lists/pilot.txt --roots-only
    $PY loop.py --student qwen --status

The chain (user decisions of 2026-12-03 in design.md §3, §6.6, §11):
- Root: the 10 baseline traces are graded; x is the save point that reaches farthest (ties: fewer prompt
  tokens). If no trace holds a node, x is the pre-work point of the shortest trace and the self step is
  skipped there (the baseline runs were it).
- At save point x with frontier f (the first route node not held): K continuations with nothing inserted.
  A continuation advances when its clean extension ends at a later save point holding more route nodes and
  holding f itself (strict, user decision 2026-12-04); the best one (most progress, then the shorter prefix)
  becomes the new x.
- Otherwise the next passage is about the target: the node where at least min_votes of the K continuations
  of the last step first stop with a committed error (not held at x; ties: the current target, then graph
  order), else the current target (user decision 2026-12-04). An off-graph error counts for the next step
  after the node the student established last (Grader/fold.next_step). Each target has its own level at x,
  1, 2, ... 5, one level per step; the target becomes f. When no target has a level left: another route
  at x (one without f), then the previous save point (at most 2 per node), then another root (at most 3).
- Pilot-2 items, user decision 2026-12-04 ("follow the recommendations"):
  - Cause groups: when at least min_votes continuations stop at an error, one probe call (Grader.probes
    cause) names for each error the held result it carries too far, or none. Errors with the same source
    vote together; such a group's passage is about one of its nodes (the current target while the cause
    stays) and scopes the student's own result (writer input `cause`).
  - Kept passages: when the target switches at a save point and the passage just inserted took its group
    below min_votes, that passage stays in front of the next ones there (also for code items).
  - Blocked nodes: a node whose levels all failed blocks its routes until the student holds it, also after a
    move. When the student's own best route goes through a blocked node, the passage first leads it away from
    that approach (writer input `switch`).
- The first accepted continuation stops the chain: gold if it reaches END, flagged if not.
- A continuation that reaches END with a program that is not accepted starts the code stage: K
  re-implementations from the END save point, then up to 3 code items on what the latest round's programs
  show: a tripped hazard or a node the program contradicts (2 levels), and only when none is left the step the
  speed probe found too slow when the verdict was TLE (user decisions 2026-12-04: a TLE can hide wrong
  answers, so correctness first); then the chain stops.

Files: runs/<student>/<slug>/state.json; roots/grade_runNN.json (the baseline gradings); steps/SNN/
prefix.json (the prefix with the inserted passage), cont_<j>.json (the continuation's new text, program
and verdict) and grade_<j>.json; teacher/ (the grader's and writer's sessions and cache). A rerun reuses
every file and every cached teacher answer; a continuation is generated again only if its file is missing. A chain
stopped by the step budget (status budget) goes on when it is run again with a larger --max-steps.
Nothing from the judge but the verdict is kept, and no verdict ever reaches the writer or the student. Only the
speed probe learns that a program exceeded the time limit; its diagnosis (the slow step, why, the fix) reaches
the writer, never the verdict.
"""
import argparse
import json
import logging
import os
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path

ENGINE = Path(__file__).resolve().parent
if str(ENGINE) not in sys.path:
    sys.path.insert(0, str(ENGINE))
import continuation as CT                                    # noqa: E402  (puts Student/ on sys.path)
from Grader import fold, rg                                  # noqa: E402
from Grader.cot import Insert, Trace                         # noqa: E402
from Grader.grade import carry, grade                        # noqa: E402
from Grader.probes import Prober, ProbeError, Tally          # noqa: E402
from InsightGen import writer as W                           # noqa: E402
import judging                                               # noqa: E402  (Student/)

RUNS = ENGINE / "runs"
STUDENT_RUNS = ENGINE.parent / "Student" / "runs"
SCHEMA = "engine-v1"
TERMINAL = ("solved", "flagged", "exhausted", "code_failed", "budget", "not_target")
SPEED = "speed"     # the code-stage target "a step the speed probe found too slow" (user decision 2026-12-04)
SPEED_CONSTRAINT = ("Every step of the program runs fast enough at the largest inputs the statement allows, all "
                    "test cases of one input together within the time limit.")
JUDGES = threading.Semaphore(4)               # judge processes at once, over every chain


@dataclass
class Settings:
    """design.md §11-7 (tentative defaults, user 2026-12-03)."""
    k: int = 4                       # continuations per step, all graded
    max_level: int = 5               # node levels 1..max_level, one at a time, per target at a save point
    min_votes: int = 2               # first stops on one node that make it the target (design §3, 2026-12-04)
    max_backtracks: int = 2          # per frontier node: another route, the previous save point
    max_roots: int = 3
    max_steps: int = 20              # steps (K continuations each) per chain, code stage included
    prefix_token_cap: int = 150000   # a save point whose raw prompt is longer is not moved to
    code_items: int = 3              # code-stage items before the chain stops
    form: str = "b"                  # the passage's form (design §7.4)
    seed_base: int = 1000            # seed of continuation j in step k: seed_base + 10 k + j
    grade_workers: int = 4
    # pilot-2 items, user decision 2026-12-04 ("follow the recommendations"); off only for ablations
    causes: bool = True              # first errors are grouped by the earlier result of the student's they reuse
    keep: bool = True                # a passage that removed its target's errors stays when the target switches


class ChainError(RuntimeError):
    pass


def load(path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def save(path, obj) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def default_judge(problem: str, code: str) -> str:
    """The verdict only: nothing else of the judge's result is kept."""
    with JUDGES:
        return judging.judge(problem, code).get("verdict") or "judge_error"


def baseline_records(student: str, slug: str) -> list[dict]:
    out = []
    for f in sorted((STUDENT_RUNS / student / "baseline" / slug).glob("run*.json")):
        rec = load(f)
        if rec.get("status") is not None:
            out.append(dict(rec, _file=str(f)))
    return out


class Chain:
    """One (student, problem): its state, its baseline, the grader, the writer and the student's API."""

    def __init__(self, student: str, problem: str, settings: Settings | None = None, *, runs_dir: Path = RUNS,
                 graph: dict | None = None, statement: str | None = None, records: list | None = None,
                 codes: list | None = None, complete=None, judge=None, client=None, count=None,
                 cache_dir: Path | None = None):
        self.student, self.settings = student, settings or Settings()
        if graph is None:
            P = rg.problems()
            self.problem = P.normalize(problem)
            self.slug = P.slug_of(self.problem)
            try:
                self.graph = rg.load_graph(self.problem)
            except rg.GraphNotAccepted as exc:
                raise ChainError(str(exc)) from None
            self.statement = rg.statement(self.problem)
            gdir = P.graph_dir(self.problem)
            codes = [P.ProblemContext(self.problem).reference] + [
                (gdir / p["program"]).read_text() for p in self.graph.get("paths") or [] if (gdir / p["program"]).exists()]
            self.route_programs = {tuple(p["end_route"]): (gdir / p["program"]).read_text()
                                   for p in self.graph.get("paths") or [] if (gdir / p["program"]).exists()}
        else:
            self.problem, self.slug = problem, problem.replace("/", "_")
            self.graph, self.statement, self.route_programs = graph, statement or "", {}
        self.records = records if records is not None else baseline_records(student, self.slug)
        self.dir = Path(runs_dir) / student / self.slug
        self.complete = complete or CT.complete
        self.judge = judge or default_judge
        self.count = count or CT.count_tokens
        # one probe cache for every chain and for the grader validation (Grader/validate.py): a request is keyed
        # by its content, so the baseline traces the validation graded cost nothing here
        self.prober = Prober(self.dir / "teacher", client=client, cache_dir=cache_dir or Path(runs_dir) / "probe_cache")
        self.writer = W.Writer(self.prober, lambda text: self.count(student, text), self.statement, codes or [],
                               self.settings.form)
        self.by_id = {n["id"]: n for n in self.graph["nodes"]}
        self.routes = fold.end_routes(self.graph)
        self.log = logging.getLogger(f"engine.{student}.{self.slug}")

    # ------------------------------------------------------------------ state

    def state_path(self) -> Path:
        return self.dir / "state.json"

    def load_state(self) -> dict:
        if self.state_path().exists():
            return load(self.state_path())
        return {"schema": SCHEMA, "student": self.student, "problem": self.problem, "status": "new",
                "settings": asdict(self.settings), "roots": [], "root_index": 0, "cursor": None, "steps": [],
                "backtracks": {}, "products": [], "history": [], "created": time.strftime("%Y-%m-%d %H:%M:%S")}

    def save_state(self, st: dict) -> None:
        st["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
        save(self.state_path(), st)

    # ------------------------------------------------------------------ routes

    def route_frontier(self, held: set, excluded=()) -> tuple:
        """(route index, frontier) on the route holding the most nodes; ties: the shorter, then the earlier."""
        routes = [r for r in self.routes if r["route"] not in excluded]
        if not routes:
            return None, None
        best = max(routes, key=lambda e: (len(held & set(e["nodes"])), -len(e["nodes"]), -e["route"]))
        return best["route"], fold.frontier(self.graph, best, held)

    def progress(self, held: set, route) -> int:
        r = next((e for e in self.routes if e["route"] == route), None)
        return len(held & set(r["nodes"])) if r else 0

    def route_for(self, held: set, node: str, excluded=()):
        """The route of a target: among the routes not excluded that contain it, the one holding the most
        nodes; ties: the shorter, then the earlier. None when every route with it is excluded."""
        routes = [e for e in self.routes if node in e["nodes"] and e["route"] not in excluded]
        if not routes:
            return None
        return max(routes, key=lambda e: (len(held & set(e["nodes"])), -len(e["nodes"]), -e["route"]))["route"]

    def excluded_for(self, blocked) -> list:
        """The routes through a blocked node: one whose levels all failed at some save point (2026-12-04)."""
        return sorted({e["route"] for e in self.routes if set(e["nodes"]) & set(blocked)})

    def first_errors(self, grades: list, held: set, excluded=()) -> list[dict]:
        """The gradings that first stop at a committed error (a D event) on a node not held at x, on a route not
        excluded: the stop event and k, the grading's index. An off-graph error carries the grader's next-step
        node (fold.next_step)."""
        allowed = {n for e in self.routes if e["route"] not in excluded for n in e["nodes"]}
        return [dict(g["first_stop"], k=k) for k, g in enumerate(grades)
                if g.get("first_stop") and g["first_stop"].get("type") == "D"
                and g["first_stop"].get("node") in allowed and g["first_stop"]["node"] not in held]

    def error_counts(self, grades: list, held: set, excluded=()) -> Counter:
        """How many gradings first stop at a committed error on each node (see first_errors)."""
        return Counter(e["node"] for e in self.first_errors(grades, held, excluded))

    def established_view(self, cur: dict) -> list[dict]:
        """The results the student holds at x, each with the student's own wording (the last two passages the
        grader judged established before x), for the cause probe."""
        rows = load(cur["source"]).get("rows") or []
        out = []
        for nid in cur["held"]:
            quotes = [r["quote"] for r in rows if r["node"] == nid and r["state"] == "established"
                      and r["pos"] < cur["x"] and r.get("quote")]
            out.append({"id": nid, "statement": self.by_id[nid]["statement"], "student_wording": quotes[-2:]})
        return out

    @staticmethod
    def error_view(r: dict, stop: dict) -> dict:
        """One first error for the cause probe and the writer: its node, the claim, a quote and its context."""
        g, trace = r["g"], r["trace"]
        quote, end = stop.get("quote"), None
        if stop.get("kind") == "node_wrong":
            rows = [x for x in g["rows"] if x["node"] == stop["node"] and x["state"] == "wrong" and not x.get("slip")
                    and x["pos"] >= g["start"]]
            row = next((x for x in rows if x["pos"] == stop["pos"]), rows[0] if rows else None)
            if row:
                quote, end = row.get("quote"), row.get("end")
        pos = stop["pos"]
        end = end or pos + len(quote or "")
        return {"node": stop["node"], "kind": stop.get("kind"), "claim": stop.get("claim"), "quote": quote,
                "context": fold.context(trace, pos, end)}

    def causes(self, cur: dict, results: list, errs: list, rec: dict) -> dict:
        """{k: source}: for each first error, the result held at x that it carries too far, or None (pilot-2
        item 2, user 2026-12-04). One probe call per step, when at least min_votes gradings stop at an error."""
        if not self.settings.causes or len(errs) < self.settings.min_votes or not cur["held"]:
            return {}
        views = {e["k"]: self.error_view(results[e["k"]], e) for e in errs}
        errors = [{"id": f"E{i}", "step": ({"id": v["node"], "statement": self.by_id[v["node"]]["statement"]}
                                           if v["kind"] == "node_wrong" else None),
                   "claim": v["claim"], "passage": {"quote": v["quote"], "context": v["context"]}}
                  for i, v in enumerate(views.values(), 1)]
        tally = Tally()
        answer = self.prober.cause(self.graph, self.statement, self.established_view(cur), errors,
                                   label=f"{self.student} {self.problem} S{rec['step']:02d}", tally=tally)
        teacher = rec["cost"]["teacher"]
        for role, v in tally.as_dict().items():
            if role != "total":
                t = teacher.setdefault(role, {})
                for kk, n in v.items():
                    t[kk] = t.get(kk, 0) + n
        out = {}
        for i, (k, v) in enumerate(views.items(), 1):
            out[k] = answer.get(f"E{i}")
            v["source"] = out[k]
        rec["errors"] = [dict({kk: v[kk] for kk in ("node", "kind", "claim", "quote", "source")}, j=results[k]["j"])
                         for k, v in views.items()]
        return out

    def choose_target(self, cur: dict, grades: list, causes: dict | None = None) -> tuple:
        """(target, info): the next passage's node (user decisions 2026-12-04).

        The step's first errors are grouped: by the held result they carry too far when the cause probe named
        one (causes: {k: source}), else by their node. A group of at least min_votes is a target: the most
        errors; ties: the one with the current target, then graph order. A cause group's passage is about its
        node: the current target while the cause stays or the current target is among its nodes, else its first
        node in graph order. With no such group the current target stays. A node already inserted at max_level
        at this save point is skipped. None when nothing is left: the caller backtracks.
        info: counts (errors per node), groups ({key: errors}), key (the target's group or None), cause ({source,
        errors} for a cause group, else None)."""
        held, excluded = set(cur["held"]), set(cur.get("excluded_routes") or [])
        errs = self.first_errors(grades, held, excluded)
        counts = Counter(e["node"] for e in errs)
        causes = causes or {}
        groups: dict = {}
        for e in errs:
            src = causes.get(e["k"])
            groups.setdefault(f"cause:{src}" if src else f"node:{e['node']}", []).append(e)
        levels, current = cur.get("levels") or {}, cur.get("frontier")
        current_ok = bool(current) and current not in held and self.route_for(held, current, excluded) is not None
        current_cause = (cur.get("cause") or {}).get("source")
        order = {n["id"]: i for i, n in enumerate(self.graph["nodes"])}

        def node_of(key, members):
            if key.startswith("node:"):
                return key[5:]
            nodes = {e["node"] for e in members}
            if current_ok and (key[6:] == current_cause or current in nodes):
                return current
            return min(nodes, key=lambda n: order.get(n, 0))

        ranked = sorted(((key, node_of(key, m), m) for key, m in groups.items() if len(m) >= self.settings.min_votes),
                        key=lambda c: (-len(c[2]), c[1] != current, order.get(c[1], 0)))
        info = {"counts": dict(counts), "groups": {key: len(m) for key, m in groups.items()}, "key": None, "cause": None}
        for key, node, members in ranked:
            if levels.get(node, 0) < self.settings.max_level:
                info["key"] = key
                if key.startswith("cause:"):
                    info["cause"] = {"source": key[6:], "nodes": sorted({e["node"] for e in members},
                                                                        key=lambda n: order.get(n, 0))}
                return node, info
        if current_ok and levels.get(current, 0) < self.settings.max_level:
            info["key"], info["cause"] = cur.get("target_key"), cur.get("cause")    # nothing new: keep aiming
            return current, info
        return None, info

    def aim(self, cur: dict, target: str, info: dict | None = None) -> None:
        """Make target the cursor's frontier at its next level at this save point; info (choose_target's)
        records why: the target's group and, for a cause group, the cause the passage scopes."""
        held = set(cur["held"])
        route = self.route_for(held, target, cur.get("excluded_routes") or [])
        levels = cur.setdefault("levels", {})
        levels[target] = levels.get(target, 0) + 1
        cur.update(frontier=target, route=route, level=levels[target], progress=self.progress(held, route))
        if info is not None:
            cur["target_key"], cur["cause"], cur["votes"] = info["key"], info["cause"], info["groups"]

    def keep_effective(self, cur: dict, rec: dict, target: str | None, info: dict) -> None:
        """Keep the passage just inserted at this save point when the target switches and the passage removed
        its own errors: its group had at least min_votes first errors when it was aimed at and has fewer now
        (pilot-2 item 3, user 2026-12-04)."""
        prev, key = rec.get("item"), cur.get("target_key")
        if not self.settings.keep or rec["kind"] != "insert" or not prev or target == prev["node"] or not key:
            return
        before = (cur.get("votes") or {}).get(key, 0)
        if key.startswith("node:"):
            now = info["counts"].get(key[5:], 0)
        else:
            now = info["groups"].get(key, 0)
        if before >= self.settings.min_votes and now < self.settings.min_votes:
            kept = [p for p in cur.get("kept") or [] if p["node"] != prev["node"]]
            cur["kept"] = kept + [{"node": prev["node"], "level": prev["level"], "text": prev["text"],
                                   "id": f"I{rec['step']:02d}"}]
            rec["keeps"] = prev["node"]

    def prompt_tokens(self, user: str, prefix: str) -> int:
        return self.count(self.student, CT.raw_prompt(self.student, user, prefix))

    # ------------------------------------------------------------------ roots

    def choose_roots(self, st: dict) -> None:
        recs = self.records
        if not recs:
            raise ChainError(f"no finished baseline record for {self.student} {self.problem}")
        if any(r.get("accepted") for r in recs):
            st["status"] = "not_target"
            return
        rdir = self.dir / "roots"

        def one(rec):
            gf = rdir / f"grade_run{rec['run']:02d}.json"
            if not gf.exists():
                try:
                    g = self.grade_retry(Trace.from_record(rec), tag=f"R{rec['run']:02d}W")
                except ProbeError as exc:       # one baseline run the grader cannot read is not a root
                    if exc.fatal:
                        raise
                    self.log.warning("baseline run %02d not graded, not a root: %s", rec["run"], exc)
                    return rec, None
                save(gf, g)
            return rec, load(gf)

        with ThreadPoolExecutor(min(len(recs), 5)) as ex:
            graded = [(rec, g) for rec, g in ex.map(one, recs) if g is not None]
        if not graded:
            raise ChainError("no baseline run could be graded")
        user = recs[0]["messages"][0]["content"]
        cands = []
        for rec, g in graded:
            cut = g["cut"]
            if cut["progress"] > 0 and cut["pos"] > 0:
                x, kind, level = cut["pos"], "cut", 0
            else:
                x, kind, level = g["pre_work"], "pre_work", 1
            prefix = rec["reasoning"][:x]
            tokens = self.prompt_tokens(user, prefix)
            if tokens > self.settings.prefix_token_cap:
                continue
            held = cut["held"] if kind == "cut" else []
            cands.append({"run": rec["run"], "record": rec["_file"] if "_file" in rec else None,
                          "grade": str(rdir / f"grade_run{rec['run']:02d}.json"), "kind": kind, "x": x,
                          "held": held, "progress": cut["progress"] if kind == "cut" else 0, "tokens": tokens,
                          "level": level, "reasoning_chars": len(rec["reasoning"]), "class": g["class"]})
        if not cands:
            raise ChainError("no root: every baseline save point is over the prefix token cap")
        cands.sort(key=lambda c: (-c["progress"], c["tokens"] if c["progress"] > 0 else c["reasoning_chars"]))
        st["roots"] = cands[: self.settings.max_roots]
        st["root_grades"] = [{"run": rec["run"], "class": g["class"], "cut": g["cut"], "pre_work": g["pre_work"],
                              "cost": g["cost"].get("total", {})} for rec, g in graded]
        st["user"] = user
        st["root_index"] = 0
        st["cursor"] = self.cursor_from_root(st["roots"][0])
        st["status"] = "running"

    def record_text(self, root: dict) -> str:
        rec = next((r for r in self.records if r["run"] == root["run"]), None)
        if rec is None:
            raise ChainError(f"baseline run {root['run']} is gone")
        return rec["reasoning"]

    def cursor_from_root(self, root: dict) -> dict:
        held = set(root["held"])
        route, f = self.route_frontier(held)
        cur = {"source": root["grade"], "kind": f"root run{root['run']:02d} ({root['kind']})",
               "prefix": self.record_text(root)[:root["x"]], "inserts": [], "x": root["x"], "held": sorted(held),
               "route": route, "frontier": f, "progress": self.progress(held, route), "level": 0, "levels": {},
               "excluded_routes": [], "blocked": [], "kept": [], "steps_here": [], "code": None}
        if root["kind"] == "pre_work":      # the baseline runs were the self step: their first errors pick the target
            grades = [load(p) for p in sorted((self.dir / "roots").glob("grade_run*.json"))]
            target, info = self.choose_target(cur, grades)
            self.aim(cur, target or f, info)
            cur["root_errors"] = info["counts"]
        elif f is None:     # the root already holds a whole route: END without AC, so the code stage (decision 3)
            g = load(root["grade"])
            xe = self.end_point(g, 0)
            text = self.record_text(root)
            programs = [self.evidence({"g": g})] if g.get("program") else []
            cur["code"] = {"source": root["grade"], "x": xe, "prefix": text[:xe], "inserts": [], "round": 0,
                           "items": [], "kept": [], "target": None, "programs": programs, "latest": programs}
        return cur

    def compose(self, prefix: str, inserts: list, passages: list, k: int) -> tuple[str, list]:
        """prefix followed by the passages, each a paragraph of its own; the inserts for them appended."""
        out, ins = prefix, [dict(i) for i in inserts]
        for p in passages:
            sp = W.span(p["text"], out, self.settings.form)
            ins.append({"start": len(out), "end": len(out) + len(sp), "node": p["node"], "level": p["level"],
                        "id": p.get("id") or f"I{k:02d}"})
            out += sp
        return out, ins

    @staticmethod
    def kept_for(base: dict, node: str | None) -> list:
        """The passages kept at this insertion point, but the one on the node about to get a new passage."""
        return [p for p in base.get("kept") or [] if p["node"] != node]

    # ------------------------------------------------------------------ one step

    def run_step(self, st: dict) -> dict:
        cur, s = st["cursor"], self.settings
        k = len(st["steps"]) + 1
        sdir = self.dir / "steps" / f"S{k:02d}"
        code = cur.get("code")
        if code:
            kind, base = ("code_self" if code["round"] == 0 else "code_insert"), code
        else:
            kind, base = ("self" if cur["level"] == 0 else "insert"), cur
        x, prefix, inserts = base["x"], base["prefix"], [dict(i) for i in base["inserts"]]
        tally = Tally()
        pf = sdir / "prefix.json"
        if pf.exists():
            saved = load(pf)
            prefix2, inserts2, item = saved["prefix"], saved["inserts"], saved.get("item")
        else:
            item = None
            # the passages kept at this point (pilot-2 item 3) come first, then the new one; a self step has none
            node = (cur["frontier"] if kind == "insert" else (code.get("target") or {}).get("id")
                    if kind == "code_insert" else None)
            kept = self.kept_for(base, node) if kind in ("insert", "code_insert") else []
            before, ins_before = self.compose(prefix, inserts, kept, k)
            if kind == "insert":
                item = self.node_item(st, cur, k, tally, before)
            elif kind == "code_insert":
                item = self.code_item(st, code, k, tally, before)
            prefix2, inserts2 = (self.compose(before, ins_before, [item], k) if item else (prefix, inserts))
            save(pf, {"kind": kind, "x": x, "prefix": prefix2, "inserts": inserts2, "item": item,
                      "kept": [p["node"] for p in kept], "writer_cost": tally.as_dict()})
        carried = carry(load(base["source"]), x)
        results = []

        def one(j):
            return self.continuation(sdir, j, st["user"], prefix2, inserts2, s.seed_base + 10 * k + j, x, carried,
                                     f"S{k:02d}K{j}W")

        with ThreadPoolExecutor(s.k) as ex:
            results = list(ex.map(one, range(1, s.k + 1)))
        rec = {"step": k, "kind": kind, "x": x, "frontier": cur["frontier"] if not code else None,
               "level": cur["level"] if kind == "insert" else (code["round"] if code else 0),
               "route": cur["route"], "item": {kk: item[kk] for kk in ("node", "level", "text")} if item else None,
               "with_kept": load(pf).get("kept") or [],
               "results": [self.brief(r) for r in results], "decision": None,
               "cost": self.step_cost(results, load(pf).get("writer_cost") or tally.as_dict())}
        if not code:
            cur.setdefault("steps_here", []).append(k)     # the writer reads the failures at this save point
        self.decide(st, kind, results, rec)                # moving the cursor starts a new list
        st["steps"].append(rec)
        self.log.info("S%02d %s x=%d f=%s L%s: %s -> %s", k, kind, x, rec["frontier"], rec["level"],
                      " ".join(f"{b['verdict']}/{b['class'].split('/')[0]}/p{b['progress']}" for b in rec["results"]),
                      rec["decision"])
        return rec

    def grade_retry(self, trace, **kw) -> dict:
        """grade(), asked again once when one probe found no checked answer: the probe cache keeps every other
        probe's answer, so only the failed request is sent again (pilot 3: one confirm stopped a whole problem)."""
        for attempt in (1, 2):
            try:
                return grade(trace, self.graph, self.statement, self.prober, route_programs=self.route_programs,
                             workers=self.settings.grade_workers, **kw)
            except ProbeError as exc:
                if exc.fatal or attempt == 2:
                    raise
                self.log.warning("grading %s again: %s", kw.get("tag"), exc)

    def continuation(self, sdir, j, user, prefix, inserts, seed, x, carried, tag) -> dict:
        cf, gf = sdir / f"cont_{j}.json", sdir / f"grade_{j}.json"
        c = load(cf) if cf.exists() else None
        if c is None:
            c = self.complete(self.student, user, prefix, seed=seed).as_dict()
            c["verdict"] = None
            save(cf, c)
        if c.get("verdict") is None:
            c["verdict"] = self.judge(self.problem, c["code"]) if c.get("code") else c["status"]
            save(cf, c)
        accepted = c["verdict"] == "AC"
        text = prefix + c["reasoning"] + (c.get("answer") or "")
        trace = Trace(text=text, answer_start=len(prefix) + len(c["reasoning"]),
                      inserts=tuple(Insert(**i) for i in inserts), code=c.get("code"), accepted=accepted,
                      verdict=c["verdict"],
                      prompt_tokens=c.get("prompt_tokens"), output_tokens=c.get("output_tokens"), gen_start=len(prefix),
                      finish_reason=c.get("finish_reason"), label=f"{self.student} {self.problem} {tag}")
        if gf.exists():
            g = load(gf)
        else:
            g = self.grade_retry(trace, tag=tag, start=x, carried=carried)
            save(gf, g)
        return {"j": j, "seed": seed, "c": c, "g": g, "trace": trace, "grade_file": str(gf), "cont_file": str(cf),
                "accepted": accepted}

    @staticmethod
    def brief(r: dict) -> dict:
        g, c = r["g"], r["c"]
        return {"j": r["j"], "seed": r["seed"], "verdict": c["verdict"], "status": c["status"], "boundary": c["boundary"],
                "output_tokens": c.get("output_tokens"), "class": g["class"], "reached_end": g["reached_end"],
                "held": g["held"], "cut": g["cut"]["pos"], "progress": g["cut"]["progress"],
                "first_stop": {k: (g["first_stop"] or {}).get(k) for k in ("type", "kind", "node", "pos")}
                if g["first_stop"] else None}

    @staticmethod
    def step_cost(results, writer_cost: dict) -> dict:
        teacher = {}
        for r in results:
            for role, v in r["g"]["cost"].items():
                if role != "total":
                    t = teacher.setdefault(role, {})
                    for kk, n in v.items():
                        t[kk] = t.get(kk, 0) + n
        for role, v in (writer_cost or {}).items():
            if role != "total":
                t = teacher.setdefault(role, {})
                for kk, n in v.items():
                    t[kk] = t.get(kk, 0) + n
        return {"student_usd": round(sum(r["c"].get("cost") or 0 for r in results), 4),
                "student_output_tokens": sum(r["c"].get("output_tokens") or 0 for r in results), "teacher": teacher}

    # ------------------------------------------------------------------ decisions

    def decide(self, st: dict, kind: str, results: list, rec: dict) -> None:
        cur = st["cursor"]
        acc = [r for r in results if r["accepted"]]
        if acc:
            tiers = []
            for r in acc:
                tier = "gold" if r["g"]["reached_end"] and r["c"]["boundary"] != "unknown" else "flagged"
                tiers.append(tier)
                st["products"].append({"tier": tier, "step": rec["step"], "j": r["j"], "class": r["g"]["class"],
                                       "cont": r["cont_file"], "grade": r["grade_file"],
                                       "prefix": str(Path(r["cont_file"]).parent / "prefix.json")})
            st["status"] = "solved" if "gold" in tiers else "flagged"
            rec["decision"] = f"stop: {st['status']}"
            return
        if cur.get("code"):
            self.code_next(st, cur["code"], results, rec)
            return
        endf = [r for r in results if r["g"]["reached_end"] and r["c"].get("code")]
        if endf:
            self.enter_code(cur, endf, rec)
            return
        cands = [r for r in results if self.advances(st, r, kind, cur)]
        if cands:
            self.move(st, cands, rec)
            return
        grades = [r["g"] for r in results]
        held, excluded = set(cur["held"]), cur.get("excluded_routes") or []
        causes = self.causes(cur, results, self.first_errors(grades, held, excluded), rec)
        target, info = self.choose_target(cur, grades, causes)
        rec["first_errors"] = info["counts"]
        self.keep_effective(cur, rec, target, info)
        if target is None:
            self.backtrack(st, rec)
            return
        before = cur["frontier"]
        self.aim(cur, target, info)
        votes = ", ".join(f"{n} x{c}" for n, c in sorted(info["counts"].items(), key=lambda kv: -kv[1])) or "none"
        why = ""
        if info["cause"]:
            why = (f" (cause {info['cause']['source']}: {info['groups'].get(info['key'], 0)} errors on "
                   f"{','.join(info['cause']['nodes'])})")
        rec["decision"] = (f"insert L{cur['level']} on {target}" + ("" if target == before else f" (was {before})")
                           + why + f"; first errors: {votes}" + (f"; kept the passage on {rec['keeps']}"
                                                                if rec.get("keeps") else ""))

    def advances(self, st: dict, r: dict, kind: str, cur: dict) -> bool:
        """A later save point that holds more route nodes and f itself, f not committed wrong (strict for every
        step since 2026-12-04), within the prefix token cap."""
        g = r["g"]
        cut = g["cut"]
        if cut["pos"] <= cur["x"] or cut["progress"] <= cur["progress"]:
            return False
        if not fold.passes(self.graph, g["nodes"], cur["frontier"], set(cut["held"])):
            return False
        return self.prompt_tokens(st["user"], r["trace"].text[:cut["pos"]]) <= self.settings.prefix_token_cap

    def move(self, st: dict, cands: list, rec: dict) -> None:
        cur = st["cursor"]
        best = max(cands, key=lambda r: (r["g"]["cut"]["progress"], -r["g"]["cut"]["pos"]))
        cut = best["g"]["cut"]
        held = set(cut["held"])
        # a node whose levels all failed stays blocked after a move until the student holds it (pilot-2 item 4,
        # user 2026-12-04): the move no longer brings back the routes through it
        blocked = [b for b in cur.get("blocked") or [] if b not in held]
        excluded = self.excluded_for(blocked)
        route, f = self.route_frontier(held, excluded)
        if route is None:
            blocked, excluded = [], []
            route, f = self.route_frontier(held)
        st["history"].append({k: cur[k] for k in ("kind", "x", "held", "route", "frontier", "level", "progress")})
        st["cursor"] = {"source": best["grade_file"], "kind": f"step {rec['step']} K{best['j']}",
                        "prefix": best["trace"].text[:cut["pos"]],
                        "inserts": [{"start": i.start, "end": i.end, "node": i.node, "level": i.level, "id": i.id}
                                    for i in best["trace"].inserts if i.end <= cut["pos"]],
                        "x": cut["pos"], "held": sorted(held), "route": route, "frontier": f,
                        "progress": self.progress(held, route), "level": 0, "levels": {}, "excluded_routes": excluded,
                        "blocked": blocked, "kept": [], "steps_here": [], "code": None}
        if f is None:                   # the clean extension holds a whole route without reaching END
            self.enter_code(st["cursor"], [best], rec)
            return
        rec["decision"] = (f"advance to x={cut['pos']} with K{best['j']}: held {','.join(sorted(held))}, f={f}"
                           f" ({len(cands)} of {len(rec['results'])} advanced)")

    def backtrack(self, st: dict, rec: dict) -> None:
        cur, s = st["cursor"], self.settings
        f = cur["frontier"]
        n = st["backtracks"].get(f, 0)
        if n < s.max_backtracks:
            held = set(cur["held"])
            # another route at x: one without f, since every route with f needs the node that was not taken up
            blocked = sorted(set(cur.get("blocked") or []) | {f})
            excluded = sorted(set(cur.get("excluded_routes") or []) | set(self.excluded_for(blocked)))
            route, f2 = self.route_frontier(held, excluded)
            if route is not None and f2 is not None and (cur.get("levels") or {}).get(f2, 0) < s.max_level:
                st["backtracks"][f] = n + 1
                cur["excluded_routes"], cur["blocked"] = excluded, blocked
                nodes = next(e for e in self.routes if e["route"] == route)["nodes"]
                cur["kept"] = [p for p in cur.get("kept") or [] if p["node"] in nodes]
                self.aim(cur, f2, {"key": None, "cause": None, "groups": {}})
                rec["decision"] = f"backtrack {n + 1} on {f}: route {cur['route']} at x (f={f2}, L{cur['level']})"
                return
            src = load(cur["source"])
            points = [sp for sp in src["save_points"] if sp["pos"] < cur["x"]]
            prev = fold.cut_of(self.graph, src["nodes"], src["items"], points) if points else None
            if prev and prev["progress"] > 0 and 0 < prev["pos"] < cur["x"]:
                st["backtracks"][f] = n + 1
                held = set(prev["held"])
                route, f2 = self.route_frontier(held)
                st["history"].append({k: cur[k] for k in ("kind", "x", "held", "route", "frontier", "level", "progress")})
                st["cursor"] = dict(cur, kind=f"backtrack from x={cur['x']}", prefix=cur["prefix"][:prev["pos"]],
                                    inserts=[i for i in cur["inserts"] if i["end"] <= prev["pos"]], x=prev["pos"],
                                    held=sorted(held), route=route, frontier=f2, progress=self.progress(held, route),
                                    level=0, levels={}, excluded_routes=[], blocked=[], kept=[], steps_here=[],
                                    code=None, cause=None, target_key=None, votes={})
                rec["decision"] = f"backtrack {n + 1} on {f}: previous save point x={prev['pos']} (f={f2})"
                return
        i = st["root_index"] + 1
        if i < len(st["roots"]):
            st["root_index"] = i
            st["history"].append({k: cur[k] for k in ("kind", "x", "held", "route", "frontier", "level", "progress")})
            st["cursor"] = self.cursor_from_root(st["roots"][i])
            rec["decision"] = f"backtrack: root {i + 1} (run{st['roots'][i]['run']:02d})"
            return
        st["status"] = "exhausted"
        rec["decision"] = "exhausted: no route, save point or root left"

    # ------------------------------------------------------------------ code stage

    def end_point(self, g: dict, x: int) -> int:
        """The first save point after x where the text reaches END, else the clean extension's end."""
        reached = [e for e in g["end_routes"] if e["reached"]]
        for sp in g["save_points"]:
            if sp["pos"] > x and any(set(e["keys"]) <= set(sp["held"]) for e in reached):
                return sp["pos"]
        return max(x, g["cut"]["pos"])

    @staticmethod
    def evidence(r: dict) -> dict:
        prog = r["g"].get("program") or {}
        return {"hazards": [h for h in prog.get("hazards", []) if h.get("status") == "tripped"],
                "nodes": [n for n in prog.get("nodes", []) if n.get("status") == "contradicts"],
                "speed": (r["g"].get("speed") or {}).get("spots") or []}

    def enter_code(self, cur: dict, endf: list, rec: dict) -> None:
        best = min(endf, key=lambda r: len(r["trace"].text))
        xe = self.end_point(best["g"], cur["x"])
        programs = [self.evidence(r) for r in endf]
        cur["code"] = {"source": best["grade_file"], "x": xe, "prefix": best["trace"].text[:xe],
                       "inserts": [{"start": i.start, "end": i.end, "node": i.node, "level": i.level, "id": i.id}
                                   for i in best["trace"].inserts if i.end <= xe],
                       "round": 0, "items": [], "kept": [], "target": None, "programs": programs, "latest": programs}
        rec["decision"] = f"code stage: END reached, program not accepted; re-implement from x={xe}"

    @staticmethod
    def found(p: dict) -> set:
        """The code-stage targets one program's evidence shows."""
        return ({h["hazard_id"] for h in p["hazards"]} | {n["node_id"] for n in p["nodes"]}
                | ({SPEED} if p.get("speed") else set()))

    def code_next(self, st: dict, code: dict, results: list, rec: dict) -> None:
        latest = [self.evidence(r) for r in results if r["g"].get("program")]
        code["programs"] += latest
        if latest:
            code["latest"] = latest
        if code["round"] >= self.settings.code_items:
            st["status"] = "code_failed"
            rec["decision"] = f"code stage: {code['round']} item(s) inserted, still not accepted; stop"
            return
        target = self.code_target(code)
        prev = code.get("target")
        if self.settings.keep and prev and latest and (target is None or target["id"] != prev["id"]) \
                and not any(prev["id"] in self.found(p) for p in latest):
            # the item removed what it was about from every new program: it stays (pilot-2 item 3, 2026-12-04)
            item = next(it for it in reversed(code["items"]) if it["id"] == prev["id"])
            code["kept"] = [p for p in code.get("kept") or [] if p["node"] != prev["id"]] + [
                {"node": prev["id"], "level": item["level"], "text": item["text"], "id": f"I{rec['step']:02d}"}]
            rec["keeps"] = prev["id"]
        if target is None:
            st["status"] = "code_failed"
            rec["decision"] = "code stage: nothing tripped and no node contradicted; stop"
            return
        code["round"] += 1
        code["target"] = target
        rec["decision"] = f"code item on {target['id']} L{target['level']}" + (
            f"; kept the item on {rec['keeps']}" if rec.get("keeps") else "")

    def code_target(self, code: dict) -> dict | None:
        """The next code item: what the latest round's programs show (all programs so far when none of the
        latest was probed), correctness first; see the comment below."""
        counts, evidence = {}, {}
        for p in code.get("latest") or code["programs"]:
            for h in p["hazards"]:
                counts[h["hazard_id"]] = counts.get(h["hazard_id"], 0) + 1
                evidence.setdefault(h["hazard_id"], []).append({"quote": h.get("quote"), "reason": h.get("reason")})
            for n in p["nodes"]:
                counts[n["node_id"]] = counts.get(n["node_id"], 0) + 1
                evidence.setdefault(n["node_id"], []).append({"quote": n.get("quote"), "reason": n.get("reason")})
            if p.get("speed"):              # the costliest slow step of a program that exceeded the time limit
                top = p["speed"][0]
                counts[SPEED] = counts.get(SPEED, 0) + 1
                evidence.setdefault(SPEED, []).append({k: top.get(k) for k in ("quote", "step", "reason", "fix")})
        used = {}
        for it in code["items"]:
            used[it["id"]] = max(used.get(it["id"], 0), it["level"])
        # correctness first (user decision 2026-12-04): a TLE verdict can hide wrong answers, so a tripped hazard or
        # a contradicted node goes before speed whatever the counts; then the most programs, hazards before nodes
        rank = lambda t: 0 if t.startswith("H") else 1
        for tid in sorted(counts, key=lambda t: (t == SPEED, -counts[t], rank(t), t)):
            level = used.get(tid, 0) + 1
            if level <= 2:
                return {"id": tid, "level": level, "evidence": evidence[tid][:3]}
        return None

    # ------------------------------------------------------------------ writer inputs

    def node_item(self, st: dict, cur: dict, k: int, tally, text_so_far: str | None = None) -> dict:
        """text_so_far: the prefix with the passages kept at this save point (default: the prefix)."""
        f, level = cur["frontier"], cur["level"]
        node = self.by_id[f]
        route_nodes = next(e for e in self.routes if e["route"] == cur["route"])["nodes"]
        order = [n["id"] for n in self.graph["nodes"] if n["id"] in route_nodes]
        held, inserted = set(cur["held"]), {i["node"] for i in cur["inserts"]}
        kept = {p["node"] for p in self.kept_for(cur, f)}
        route, after = [], False
        for pos, nid in enumerate(order, 1):
            if nid == f:
                route.append({"position": pos, "status": "this passage"})
                after = True
            elif nid in held:
                route.append({"position": pos, "statement": self.by_id[nid]["statement"],
                              "status": "stated by an earlier passage" if nid in inserted else "held by the student"})
            elif nid in kept:   # pilot-2 item 3: a passage kept at this save point, just before this one
                route.append({"position": pos, "statement": self.by_id[nid]["statement"],
                              "status": "stated by a passage just before this one"})
            else:       # since 2026-12-04 the target need not be the first node the student lacks
                route.append({"position": pos, "status": "later" if after else "earlier, not held by the student"})
        mistakes, earlier = self.failures(cur, f)
        program = self.route_programs.get(tuple(route_nodes))
        text = self.writer.node_item(node, level, route, mistakes, cur["prefix"] if text_so_far is None else text_so_far,
                                     earlier, program, label=f"{self.student} {self.problem} S{k:02d}", tally=tally,
                                     cause=self.cause_input(st, cur), switch=self.switch_input(cur))
        return {"node": f, "level": level, "text": text, "kind": "node"}

    def cause_input(self, st: dict, cur: dict) -> dict | None:
        """For a target picked by a cause group (pilot-2 item 2): the held result the errors carry too far, in
        the student's own words, and those errors (the steps at this save point, latest first)."""
        cause = cur.get("cause")
        if not cause:
            return None
        src = cause["source"]
        view = next((e for e in self.established_view(cur) if e["id"] == src), None)
        here = set(cur.get("steps_here") or [])
        mistakes, seen = [], set()
        for rec in reversed(st["steps"]):
            if rec["step"] not in here:
                continue
            for e in rec.get("errors") or []:
                if e.get("source") == src and e.get("quote") and e["quote"] not in seen:
                    seen.add(e["quote"])
                    mistakes.append({"claim": e.get("claim"), "quote": e["quote"]})
        return {"result": self.by_id[src]["statement"], "student_wording": (view or {}).get("student_wording") or [],
                "mistakes": mistakes[:8]}

    def switch_input(self, cur: dict) -> dict | None:
        """When the engine aims at a route the student is not following (pilot-2 item 4): the student's best
        route by held nodes goes through a blocked node. What the passage must lead the student away from."""
        blocked = cur.get("blocked") or []
        if not blocked:
            return None
        held = set(cur["held"])
        own, _ = self.route_frontier(held)
        if own is None or own == cur["route"]:
            return None
        own_nodes = next(e for e in self.routes if e["route"] == own)["nodes"]
        stuck = [b for b in blocked if b in own_nodes and b not in held]
        if not stuck:
            return None
        new_nodes = set(next(e for e in self.routes if e["route"] == cur["route"])["nodes"])
        return {"approach_held": [self.by_id[n]["statement"] for n in own_nodes if n in held and n not in new_nodes],
                "stuck_on": [self.by_id[n]["statement"] for n in stuck]}

    def code_item(self, st: dict, code: dict, k: int, tally, text_so_far: str | None = None) -> dict:
        t = code["target"]
        if t["id"] == SPEED:
            constraint = {"id": SPEED, "statement": SPEED_CONSTRAINT}
        elif t["id"].startswith("H"):
            hz = next(h for h in self.graph.get("hazards") or [] if h["id"] == t["id"])
            constraint = {"id": t["id"], "statement": hz.get("statement"), "check": hz.get("check")}
        else:
            constraint = {"id": t["id"], "statement": self.by_id[t["id"]]["statement"]}
        earlier = [{"level": it["level"], "text": it["text"]} for it in code["items"] if it["id"] == t["id"]]
        text = self.writer.code_item(constraint, t["level"], t["evidence"],
                                     code["prefix"] if text_so_far is None else text_so_far, earlier,
                                     label=f"{self.student} {self.problem} S{k:02d}", tally=tally)
        code["items"].append({"id": t["id"], "level": t["level"], "text": text})
        return {"node": t["id"], "level": t["level"], "text": text, "kind": "code"}

    def failures(self, cur: dict, f: str) -> tuple[list, list]:
        """The student's mistakes on f in the continuations at this save point, and the earlier passages on f
        with what the student wrote after each."""
        mistakes, seen, earlier = [], set(), []
        for k in cur.get("steps_here", []):
            sdir = self.dir / "steps" / f"S{k:02d}"
            pre = load(sdir / "prefix.json")
            reactions = []
            for gf in sorted(sdir.glob("grade_*.json")):
                g = load(gf)
                for r in g["rows"]:
                    if r["node"] == f and r["state"] == "wrong" and r["pos"] >= cur["x"] and r["quote"] not in seen:
                        seen.add(r["quote"])
                        mistakes.append({"claim": r.get("claim"), "quote": r["quote"]})
                for it in g["items"]:
                    if it["pos"] >= cur["x"] and it["type"] in ("too_slow", "stalls") and it["quote"] not in seen \
                            and it.get("node") in (None, f):
                        seen.add(it["quote"])
                        what = "a method far too slow for the limits" if it["type"] == "too_slow" else "gave up or guessed"
                        mistakes.append({"claim": it.get("claim") or what, "quote": it["quote"]})
                for e in g.get("events") or []:     # committed off-graph claims the grader attributes to f
                    if e.get("type") == "D" and e.get("kind") == "off_graph" and e.get("node") == f \
                            and e["pos"] >= cur["x"] and e.get("quote") and e["quote"] not in seen:
                        seen.add(e["quote"])
                        mistakes.append({"claim": e.get("claim"), "quote": e["quote"]})
                stop = g.get("first_stop")
                if pre.get("item"):
                    end = pre["inserts"][-1]["end"]
                    c = load(sdir / gf.name.replace("grade_", "cont_"))
                    reactions.append({"text_after": c["reasoning"][:400],
                                      "first_error": {k2: stop.get(k2) for k2 in ("kind", "node", "claim")} if stop else None,
                                      "end": end})
            if pre.get("item") and pre["item"].get("node") == f:
                earlier.append({"level": pre["item"]["level"], "text": pre["item"]["text"],
                                "what_the_student_did": [{k2: v for k2, v in r.items() if k2 != "end"} for r in reactions]})
        return mistakes[:10], earlier

    # ------------------------------------------------------------------ the chain

    def run(self) -> dict:
        st = self.load_state()
        if st["status"] == "budget" and len(st["steps"]) < self.settings.max_steps:
            # a larger step budget reopens a chain the old one stopped; its silver product waits for the next stop
            st["status"] = "running"
            st["products"] = [p for p in st["products"] if p.get("tier") != "silver"]
        if st["status"] in TERMINAL:
            return st
        if not st["roots"]:
            self.choose_roots(st)
            self.save_state(st)
            if st["status"] in TERMINAL:
                return st
        while st["status"] not in TERMINAL:
            if len(st["steps"]) >= self.settings.max_steps:
                st["status"] = "budget"
                break
            self.run_step(st)
            self.save_state(st)
        if st["status"] in ("exhausted", "budget", "code_failed") and st.get("cursor"):
            cur = st["cursor"]
            st["products"].append({"tier": "silver", "source": cur["source"], "x": cur["x"], "held": cur["held"],
                                   "inserts": cur["inserts"]})
        self.save_state(st)
        return st

    def roots_only(self) -> dict:
        st = self.load_state()
        if not st["roots"]:
            self.choose_roots(st)
            self.save_state(st)
        return st


# ---------------------------------------------------------------------- command line

def status_line(st: dict) -> str:
    cur = st.get("cursor") or {}
    cost = {}
    for g in st.get("root_grades", []):
        for k, n in g["cost"].items():
            cost[k] = cost.get(k, 0) + n
    for rec in st.get("steps", []):
        for role, v in rec["cost"]["teacher"].items():
            for k, n in v.items():
                cost[k] = cost.get(k, 0) + n
    usd = sum(rec["cost"]["student_usd"] for rec in st.get("steps", []))
    tiers = ",".join(p["tier"] for p in st.get("products", [])) or "-"
    return (f"{st['problem']:<36} {st['status']:<11} steps {len(st.get('steps', [])):>2}  root {st.get('root_index', 0) + 1}/"
            f"{len(st.get('roots', []))}  x {cur.get('x', 0):>7}  held {len(cur.get('held', [])):>2}  f {cur.get('frontier')}"
            f" L{cur.get('level')}  products {tiers}  teacher {cost.get('input_tokens', 0):,} in  student ${usd:.2f}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Run the engine loop on (student, problem) chains.")
    ap.add_argument("--student", required=True, choices=sorted(CT.STUDENTS))
    ap.add_argument("--problems", nargs="*", default=[])
    ap.add_argument("--problems-file", type=Path)
    ap.add_argument("--pairs", type=int, default=4, help="chains run at once")
    ap.add_argument("--roots-only", action="store_true", help="grade the baseline traces and pick the roots only")
    ap.add_argument("--status", action="store_true", help="print the state of every chain of this student")
    ap.add_argument("--form", choices=W.FORMS, default=Settings.form)
    ap.add_argument("--k", type=int, default=Settings.k)
    ap.add_argument("--max-steps", type=int, default=Settings.max_steps)
    ap.add_argument("--runs-dir", type=Path, default=RUNS,
                    help="where the chains live (default Engine/runs); the probe cache stays Engine/runs/probe_cache")
    args = ap.parse_args(argv)
    if args.status:
        for p in sorted((args.runs_dir / args.student).glob("*/state.json")):
            print(status_line(load(p)))
        return 0
    problems = list(args.problems)
    if args.problems_file:
        problems += [ln.strip() for ln in args.problems_file.read_text().splitlines()
                     if ln.strip() and not ln.lstrip().startswith("#")]
    if not problems:
        ap.error("no problems given")
    settings = Settings(k=args.k, max_steps=args.max_steps, form=args.form)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", stream=sys.stderr)

    def one(problem):
        try:
            chain = Chain(args.student, problem, settings, runs_dir=args.runs_dir, cache_dir=RUNS / "probe_cache")
        except ChainError as exc:
            return f"{problem}: not run: {exc}"
        chain.dir.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(chain.dir / "loop.log")
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        chain.log.addHandler(handler)
        try:
            st = chain.roots_only() if args.roots_only else chain.run()
            return status_line(st)
        except (ChainError, CT.ContinuationError, ProbeError, judging.JudgeError) as exc:
            chain.log.error("stopped: %s", exc)
            return f"{problem}: stopped with an error (rerun to resume): {exc}"
        except Exception as exc:        # a bug in one problem's chain does not stop the others
            chain.log.exception("stopped by a bug: %r", exc)
            return f"{problem}: stopped by a bug (fix, then rerun to resume): {exc!r}"
        finally:
            chain.log.removeHandler(handler)
            handler.close()

    with ThreadPoolExecutor(max(1, args.pairs)) as ex:
        for line in ex.map(one, problems):
            print(line, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
