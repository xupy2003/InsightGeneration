"""Start mode (user decision 2026-12-04): the insight goes at the start of the prompt, as in GPTv4.

    cd Engine && source ../env.sh
    PY=python      # needs tokenizers and openai
    $PY start.py --student qwen --problems 2025/J-stacking-cups 2024/K-tower-of-noiha --pairs 2
    $PY start.py --student gemma --status

Why: in pilot 3 the students overrode passages inserted in the middle of their reasoning ("Actually, the
simplest approach ...", "this is from a different problem"), and the form of the passage did not change that
(experiments/contested_form). GPTv4's 2025/J insight placed in the prompt's hints block solved 2025/J in 5 of
8 runs for both students, while the same text inserted at the loop's save point gave Gemma 0/8 and Qwen 4/8
(experiments/gptv4_start). The user's rule: if the start does better, the setting changes to the start.

The chain, one per (student, problem), resumable:
- Grading (Settings.grade, user 2026-12-05): "best" grades one run, the one that passes the most tests
  (judge_count.py runs every test; ties: the lower run number), assumed the best run so far; when the API
  refuses that grading, the next run in that order. A round that stops the chain (stop_accepts accepted runs)
  grades its accepted runs until one reaches END, so that the tier of its AC is known; a round with fewer
  accepted runs grades its failed run that passes the most tests, for the next change. "all" grades every run
  (the pilot's rule). The passed-test count only picks the run: it never reaches the writer or the student.
- Targets (Settings.max_baseline_ac): a baseline with more accepted runs than this is not a target; 0 (the
  default) keeps the 0/10 pairs, 3 adds the pairs with 1-3 accepted baseline runs (user 2026-12-05).
- Profile: the failed baseline runs (Student/runs/<student>/baseline; a run accepted by its record or, under
  "best", when judged again is left out: user 2026-12-05, "the best of the fail cases") are graded as roots
  are in loop.py (same tags, so the probe cache answers the gradings pilot 3 already paid for): under "best"
  only the one that passes the most tests, under "all" all of them. A node is held by the student when it is
  held in at least 60% of the graded runs and committed wrong in at most 20% (GPTv4's thresholds).
- Route: the END route with the fewest nodes the student does not hold; ties: the shorter, then the earlier.
  Route switch (2026-12-04 pilot, Settings.switch_routes): when more of a round's first committed errors lie
  on nodes off the route than on it, the chain moves to the END route not used before that holds most of
  those errors (ties: the fewest nodes not held, the shorter, the earlier). Items off the new route are
  dropped; the next round adds a level-1 item for every node of the new route the student does not hold or just
  failed on (step mode: only the first of them, in graph order; the passed prefix of the new route is its
  leading nodes held by the profile or passed before, less the nodes just failed on). On 2019/C the cheapest
  route (route 5, its own approach) drew 3 of 4 first errors to the main approach's nodes in round 1, for both
  students.
- Mode (Settings.mode). "step", the default since 2026-12-19 (user: back to GPTv4's default step mode): round 1
  is a level-1 item for the first route node, in graph order, the student does not hold, and the insight grows
  one node at a time along the route (see the next change below). "cut" (GPTv4's cut mode, the setting from
  2026-12-04 to 2026-12-18, every chain of that period ran it): round 1 is a level-1 item for every route node
  the student does not hold, written in parallel. A chain keeps the mode it started in (a state without a
  mode is a cut chain). The insight is the items joined by blank lines, in graph order; it goes
  in the Student prompt's hints block (Student/student_prompt.py: "# Hints / Here are some key insights that
  can help you solve this problem."), the place and lead line of GPTv4's key-insight block.
- Each round: K runs with fresh seeds (run j of round r: seed_base + 100 r + j), each one request on the
  Student harness's chat path (pinned providers and sampling as in the baseline), judged once. A round with
  stop_accepts accepted runs stops the chain (status solved): 1 (the default) for the 0/10 pairs, where one
  accepted run counts (user 2026-12-04); 2 of the k runs for pairs whose baseline has accepted runs, where a
  single AC is likely by chance (user 2026-12-05; that batch first ran with all k, and --rewind took its chains
  back to their first round with 2). Otherwise the run (or runs, under "all") to grade are
  graded: the trace starts with the hints as inserted spans (the lead line, then one span per item), so a node
  an item states counts as held only where the student acts on it.
- The next change, one per round (GPTv4: one target per round; no blocking, every unsolved chain runs all
  its rounds). The target's item goes one level higher (at most 5; at 5 it is written again with the new
  mistakes), or a target without an item gets a level-1 item. When no graded run committed an error on the
  route and one reached END without an accepted program, nothing changes (both modes): the program itself is
  not graded (the END->CODE layer, its code items and running time were removed from the engine on
  2026-12-05), so the same items run again with fresh seeds. The target:
  - cut: the route node with the most first committed errors of the round (ties: graph order), else the route
    node held in the fewest graded runs.
  - step (GPTv4's diagnose.update, step mode): the route's passed prefix is extended first. A node passed before
    (the profile's leading held nodes, or passed in an earlier round) stays passed unless most graded runs
    commit it wrong; any other node passes when every graded run holds it (GPTv4's 3/3). The frontier, the
    first route node not passed, is the target, with two of GPTv4's refinements: when most graded runs hold
    the frontier, the next route node most of them lack is the target instead (user 2026-11-04); when the
    frontier's item is at move_on_level (4) or above and most failed graded runs stop later on the route
    (their first stop, else the grader's frontier), the frontier's item stays and the next route node most
    runs lack is the target (user 2026-11-04, 2023/J). With no frontier (the whole route passed), the cut
    rule picks the target. Jump (GPTv4, user 2026-11-05; jump_rounds 0 turns it off): a route node past the
    frontier that is committed wrong in at least half of the graded runs of each of the last jump_rounds (2)
    rounds gets a second change in the same round, the most wrong one (ties: graph order).
- The writer (InsightGen/writer.py, form "start") gets the node, the route with what the other items state and
  what the student reaches by itself, the student's mistakes on the node in its runs (latest rounds first,
  then the baseline) and, for a rewrite, the earlier versions with the mistakes made with each. Never tests,
  verdicts or failing inputs.

Files: <runs-dir>/<student>/<slug>/state.json (schema start-v2; a step chain also keeps "passed", the route's
passed prefix, and each of its round records the prefix and frontier after its decision); roots/grade_runNN.json (the baseline
gradings) and roots/count_runNN.json (the baseline programs judged on every test, under "best");
R<rr>/hints.json (the round's items, insight and user message), run_<j>.json (the run, its verdict and, under
"best", its passed-test count) and grade_<j>.json for a graded run; teacher/ (sessions; the probe cache is
Engine/runs/probe_cache); rewound/<time>/ (what --rewind moved out of the chain). A rerun reuses every file and
cached teacher answer. A chain that ran all its rounds (status rounds_done) goes on when run
again with a larger --rounds.
"""
import argparse
import json
import logging
import re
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
import loop as L                                             # noqa: E402
from Grader.cot import Insert, Trace                         # noqa: E402
from Grader.probes import ProbeError, Tally                  # noqa: E402
from InsightGen import writer as W                           # noqa: E402
import judging                                               # noqa: E402  (Student/)
import student_prompt as SP                                  # noqa: E402  (Student/)

SCHEMA = "start-v2"
RUNS = ENGINE / "runs" / "start"
TERMINAL = ("solved", "rounds_done", "not_target")
LEAD = SP.GUIDANCE_HEADS["hints"][1] + "\n\n"    # the hints block's lead line, the first inserted span
LOG = logging.getLogger("engine.start")
GO_ON = re.compile(r"go on: (\d+) of (\d+) accepted, (\d+) stop the chain; ")    # decide()'s text, too few ACs
SWITCH = re.compile(r"switch to route (\d+) \(from (\d+)\)")                     # switch_route()'s text


@dataclass
class StartSettings(L.Settings):
    form: str = "start"              # the writer's form (InsightGen/writer.py)
    rounds: int = 12                 # GPTv4's ROUNDS1
    seed_base: int = 1000            # run j of round r: seed_base + 100 r + j
    held_rate: float = 0.6           # GPTv4's profile: held in at least this share of the baseline runs ...
    wrong_rate: float = 0.2          # ... and committed wrong in at most this share
    switch_routes: bool = True       # follow the student to another route when most first errors lie off it
    stop_on_flagged: bool = True     # an accepted run without END stops the chain too (design §11-6, user 2026-12-03)
    grade: str = "best"              # "best": grade the run that passes the most tests (user 2026-12-05); "all": every run
    max_baseline_ac: int = 0         # a baseline with more accepted runs is not a target (0: the 0/10 pairs; 3: 2026-12-05)
    stop_accepts: int = 1            # a round with this many accepted runs stops the chain (1: the 0/10 pairs; 2: the 1-3/10 pairs, user 2026-12-05)
    mode: str = "step"               # "step": round 1 states the first route node not held, then one node at a time
                                     # (GPTv4's default, user 2026-12-19); "cut": every such node in round 1 (2026-12-04..18)
    move_on_level: int = 4           # step: a frontier item at this level or above that the failed runs work past
                                     # stays, and the next node is the target (GPTv4's MOVE_ON_LEVEL)
    jump_rounds: int = 2             # step: a route node past the frontier committed wrong in each of the last this
                                     # many rounds gets a second change (GPTv4's JUMP_ROUNDS; 0: off)
    jump_wrong_share: float = 0.5    # ... in at least this share of each round's graded runs (GPTv4's JUMP_WRONG_SHARE)


def chat_run(student: str, user: str, seed: int, count=None) -> dict:
    """One run as the Student harness makes it (Student/generate.py, backend openrouter): one user message,
    the student's pinned providers and sampling, output capped at the providers' maximum."""
    import extract as X                                      # Student/
    import openrouter as OR
    import settings as SS
    cfg = SS.MODELS[student]
    n = (count or CT.count_tokens)(student, CT.raw_prompt(student, user, ""))
    max_tokens = max(1, min(cfg["openrouter"]["max_tokens"], cfg["context"] - n - 64))
    body = OR.request_body(student, SP.messages(user), cfg["sampling"], max_tokens, seed)
    res = OR.chat(body, log=LOG)
    parsed = X.parse_api(res.get("reasoning"), res.get("content"))
    usage = res.get("usage") or {}
    return {"reasoning": parsed["reasoning"] or "", "answer": parsed["answer"], "code": parsed["code"],
            "status": parsed["status"], "n_code_blocks": parsed["n_code_blocks"], "seed": body.get("seed"),
            "sampling": dict(cfg["sampling"]), "max_tokens": max_tokens, "finish_reason": res.get("finish_reason"),
            "prompt_tokens": usage.get("prompt_tokens"), "output_tokens": usage.get("completion_tokens"),
            "cost": usage.get("cost"), "provider": res.get("provider"), "generation_id": res.get("id"),
            "attempts": res.get("attempts"), "elapsed_s": res.get("elapsed_s")}


COUNTS = threading.Semaphore(8)     # counting judgments (every test) at once in this process


def full_judge(problem: str, code: str) -> dict:
    """The official verdict and the number of tests passed (judge_count.py), in a fresh process."""
    import judge_count
    with COUNTS:
        return judge_count.judge_full(problem, code)


def blocked(exc: ProbeError) -> bool:
    """The API refused this request for its content ("Request blocked.", 2026-12-05 on one Qwen 2024/K run):
    asking again is refused again, and other requests are not affected, unlike a used-up quota."""
    return "Request blocked" in str(exc)


class StartChain(L.Chain):
    """One (student, problem) in start mode. generate(student, user, seed) -> a run dict (chat_run's keys);
    user_for(insight or None) -> the user message (None: the baseline's)."""

    def __init__(self, student: str, problem: str, settings: StartSettings | None = None, *, generate=None,
                 user_for=None, judge_full=None, **kw):
        super().__init__(student, problem, settings or StartSettings(), **kw)
        if self.settings.grade not in ("best", "all"):
            raise ValueError(f"grade must be best or all, not {self.settings.grade!r}")
        if not 1 <= self.settings.stop_accepts <= self.settings.k:
            raise ValueError(f"stop_accepts must be 1..k={self.settings.k}, not {self.settings.stop_accepts}")
        if self.settings.max_baseline_ac < 0:
            raise ValueError(f"max_baseline_ac must be at least 0, not {self.settings.max_baseline_ac}")
        if self.settings.mode not in ("step", "cut"):
            raise ValueError(f"mode must be step or cut, not {self.settings.mode!r}")
        if self.settings.jump_rounds < 0:
            raise ValueError(f"jump_rounds must be at least 0, not {self.settings.jump_rounds}")
        self.generate = generate or (lambda s, u, seed: chat_run(s, u, seed, count=self.count))
        self.judge_full = judge_full or full_judge      # (problem, code) -> {"verdict", "passed", "n_tests", ...}
        self._user_for = user_for
        self.order = {n["id"]: i for i, n in enumerate(self.graph["nodes"])}

    # ------------------------------------------------------------------ prompt

    def user_for(self, insight: str | None) -> str:
        if self._user_for is not None:
            return self._user_for(insight)
        import archive                                       # Student/
        prob = archive.load(self.problem)
        body, _ = archive.problem_body(archive.key(prob))
        guidance = {"kind": "hints", "text": insight} if insight else None
        return SP.build_user_message(body, interactive=prob.interactive, guidance=guidance)

    def graph_order(self, nodes) -> list:
        return sorted(nodes, key=lambda n: self.order.get(n, len(self.order)))

    def compose(self, items: dict) -> str:
        """The insight: the items in graph order, joined by blank lines."""
        return "\n\n".join(items[n]["text"] for n in self.graph_order(items))

    def hint_parts(self, items: dict) -> tuple[str, list]:
        """The hints as the grader reads them: the lead line and each item as inserted spans at the start."""
        text, ins = LEAD, [{"start": 0, "end": len(LEAD), "node": None, "level": None, "id": "lead"}]
        for node, level, body in [(n, items[n]["level"], items[n]["text"]) for n in self.graph_order(items)]:
            span = body.strip() + "\n\n"
            ins.append({"start": len(text), "end": len(text) + len(span), "node": node, "level": level,
                        "id": f"I-{node}"})
            text += span
        return text, ins

    # ------------------------------------------------------------------ state

    def load_state(self) -> dict:
        if self.state_path().exists():
            return L.load(self.state_path())
        return {"schema": SCHEMA, "student": self.student, "problem": self.problem, "status": "new",
                "settings": asdict(self.settings), "profile": None, "route": None, "items": {},
                "pending": None, "rounds": [], "products": [], "created": time.strftime("%Y-%m-%d %H:%M:%S")}

    # ------------------------------------------------------------------ profile and route

    def judged(self, c: dict) -> dict:
        """A program's official verdict and passed-test count (no program: its status, nothing passed)."""
        if not c.get("code"):
            return {"verdict": c["status"], "passed": 0, "n_tests": None}
        res = self.judge_full(self.problem, c["code"])
        return {"verdict": res.get("verdict") or "judge_error", "passed": res.get("passed") or 0,
                "n_tests": res.get("n_tests")}

    def count_baseline(self, recs: list) -> dict:
        """{run: {"verdict", "recorded", "passed", "n_tests"}}: these baseline programs judged on every test."""
        rdir = self.dir / "roots"

        def one(rec):
            f = rdir / f"count_run{rec['run']:02d}.json"
            if not f.exists():
                recorded = (rec.get("judge") or {}).get("verdict") or rec.get("status")
                L.save(f, dict(self.judged(rec), recorded=recorded))
            return rec["run"], L.load(f)

        if not recs:
            return {}
        with ThreadPoolExecutor(min(len(recs), 5)) as ex:
            counts = dict(ex.map(one, recs))
        for run, c in sorted(counts.items()):
            if c["verdict"] == "AC":        # the record says not accepted: the run is left out of the profile
                self.log.warning("baseline run %02d is accepted when judged again (recorded %s)", run, c["recorded"])
        return counts

    def grade_baseline(self, counts: dict | None = None, recs: list | None = None) -> list[tuple]:
        """[(record, grading)] of the baseline runs recs (default all) the grader can read (loop.py's root
        gradings): with counts (grade "best"), only the first run that can be graded in the order of the most
        tests passed."""
        rdir = self.dir / "roots"
        recs = self.records if recs is None else recs

        def one(rec):
            gf = rdir / f"grade_run{rec['run']:02d}.json"
            if not gf.exists():
                try:
                    g = self.grade_retry(Trace.from_record(rec), tag=f"R{rec['run']:02d}W")
                except ProbeError as exc:
                    if exc.fatal:
                        raise
                    self.log.warning("baseline run %02d not graded, left out of the profile: %s", rec["run"], exc)
                    return rec, None
                L.save(gf, g)
            return rec, L.load(gf)

        if not recs:
            raise L.ChainError("no failed baseline run to grade")
        if counts is not None:
            for rec in sorted(recs, key=lambda rec: (-counts[rec["run"]]["passed"], rec["run"])):
                rec, g = one(rec)
                if g is not None:
                    return [(rec, g)]
            raise L.ChainError("no baseline run could be graded")
        with ThreadPoolExecutor(min(len(recs), 5)) as ex:
            graded = [(rec, g) for rec, g in ex.map(one, recs) if g is not None]
        if not graded:
            raise L.ChainError("no baseline run could be graded")
        return graded

    def make_profile(self, st: dict) -> None:
        """The profile reads failed baseline runs only (user 2026-12-05, for baselines with accepted runs: "the
        best of the fail cases"): a run accepted by its record or, under "best", when judged again is left out."""
        s, recs = self.settings, self.records
        if not recs:
            raise L.ChainError(f"no finished baseline record for {self.student} {self.problem}")
        accepted = sorted(r["run"] for r in recs if r.get("accepted"))
        if len(accepted) > s.max_baseline_ac:
            st["status"] = "not_target"
            return
        fails = [r for r in recs if not r.get("accepted")]
        counts = self.count_baseline(fails) if s.grade == "best" else None
        if counts is not None:
            accepted = sorted(accepted + [run for run, c in counts.items() if c["verdict"] == "AC"])
            fails = [r for r in fails if counts[r["run"]]["verdict"] != "AC"]
        graded = self.grade_baseline(counts, fails)
        n = len(graded)
        nodes = {}
        for nd in self.graph["nodes"]:
            nid = nd["id"]
            held = sum(nid in g["held"] for _, g in graded)
            wrong = sum(nid in g["committed"] for _, g in graded)
            nodes[nid] = {"held": held, "wrong": wrong, "ok": held >= s.held_rate * n and wrong <= s.wrong_rate * n}
        ok = {nid for nid, v in nodes.items() if v["ok"]}
        route = min(self.routes, key=lambda e: (sum(x not in ok for x in e["nodes"]), len(e["nodes"]), e["route"]))
        st["profile"] = {"runs": [rec["run"] for rec, _ in graded], "nodes": nodes, "held": self.graph_order(ok),
                         "cost": [g["cost"].get("total", {}) for _, g in graded], "grade": s.grade,
                         "accepted_runs": accepted}
        if counts is not None:
            st["profile"]["passed"] = {f"{run:02d}": [c["passed"], c["n_tests"]] for run, c in sorted(counts.items())}
        st["route"] = {"route": route["route"], "nodes": list(route["nodes"]),
                       "missing": self.graph_order(x for x in route["nodes"] if x not in ok)}
        # the baseline prompt is this harness's prompt without hints: else the rounds would differ in more
        st["baseline_prompt_matches"] = self.user_for(None) == recs[0]["messages"][0]["content"]
        if not st["baseline_prompt_matches"]:
            self.log.warning("the baseline user message differs from this harness's prompt without hints")
        missing = st["route"]["missing"]
        if missing:     # cut: every node not held; step: the first one, in graph order
            st["pending"] = {"kind": "init", "nodes": missing if s.mode == "cut" else missing[:1]}
        else:       # the student holds the whole route, yet fails: the baseline's own errors pick the first item
            node, why = self.node_target([g for _, g in graded], st)
            st["pending"] = {"kind": "node", "node": node, "level": 1, "why": why}
        if s.mode == "step":
            st["passed"] = self.lead(route["nodes"], ok)
        st["status"] = "running"

    def lead(self, nodes, ok) -> list:
        """Step mode's passed prefix: the route's leading nodes, in graph order, that are in ok."""
        out = []
        for n in self.graph_order(nodes):
            if n not in ok:
                break
            out.append(n)
        return out

    def check_mode(self, st: dict) -> None:
        """A chain keeps the mode it started in. A state without a mode comes from before 2026-12-19, when every
        chain ran cut mode. A chain that has decided nothing yet takes the mode it is run with."""
        have = (st.get("settings") or {}).get("mode", "cut")
        if have == self.settings.mode:
            return
        if st.get("profile") is None and not st.get("rounds"):
            st.setdefault("settings", {})["mode"] = self.settings.mode
            return
        raise L.ChainError(f"this chain runs in {have} mode, not {self.settings.mode}: rerun it with --mode {have}, "
                           f"or start a new chain in another --runs-dir")

    # ------------------------------------------------------------------ the writer's inputs

    def round_files(self, rounds, pattern: str) -> list[Path]:
        return [f for q in sorted(rounds, reverse=True) for f in sorted((self.dir / f"R{q:02d}").glob(pattern))]

    def mistakes_on(self, node: str, rounds=(), baseline: bool = True, cap: int = 10) -> list[dict]:
        """The student's mistakes on node, latest rounds first, then the baseline: wrong states and off-graph
        errors the grader attributes to it, each a claim with a verbatim quote."""
        files = self.round_files(rounds, "grade_*.json")
        if baseline:
            files += sorted((self.dir / "roots").glob("grade_run*.json"))
        out, seen = [], set()

        def add(claim, quote):
            if quote and quote not in seen:
                seen.add(quote)
                out.append({"claim": claim, "quote": quote})

        for f in files:
            g = L.load(f)
            for r in g.get("rows") or []:
                if r["node"] == node and r["state"] == "wrong" and not r.get("slip"):
                    add(r.get("claim"), r.get("quote"))
            for e in g.get("events") or []:
                if e.get("type") == "D" and e.get("kind") == "off_graph" and e.get("node") == node:
                    add(e.get("claim"), e.get("quote"))
        return out[:cap]

    def versions(self, key: str, upto: int) -> list[dict]:
        """The texts an item had in rounds 1 .. upto-1, each with the rounds it was used in."""
        out = []
        for q in range(1, upto):
            hf = self.dir / f"R{q:02d}" / "hints.json"
            if not hf.exists():
                continue
            h = L.load(hf)
            it = h["items"].get(key)
            if not it:
                continue
            if out and out[-1]["text"] == it["text"]:
                out[-1]["rounds"].append(q)
            else:
                out.append({"level": it["level"], "text": it["text"], "rounds": [q]})
        return out

    def route_view(self, f: str, stated: set) -> list[dict]:
        """The route in graph order for the writer: this item, the steps other items state, the steps the
        student reaches by itself."""
        held = set(self.profile["held"])
        out, after = [], False
        for pos, nid in enumerate(self.graph_order(self.route["nodes"]), 1):
            if nid == f:
                out.append({"position": pos, "status": "this item"})
                after = True
            elif nid in stated:
                out.append({"position": pos, "statement": self.by_id[nid]["statement"],
                            "status": "stated by another item"})
            elif nid in held:
                out.append({"position": pos, "statement": self.by_id[nid]["statement"],
                            "status": "reached by the student itself"})
            else:
                out.append({"position": pos, "status": "later" if after else "earlier, not held by the student"})
        return out

    def write_node(self, f: str, level: int, stated: set, r: int, tally) -> dict:
        earlier = [{"level": v["level"], "text": v["text"],
                    "student_mistakes_with_it": self.mistakes_on(f, v["rounds"], baseline=False, cap=5)}
                   for v in self.versions(f, r)]
        mistakes = self.mistakes_on(f, range(1, r))
        program = self.route_programs.get(tuple(self.route["nodes"]))
        text = self.writer.node_item(self.by_id[f], level, self.route_view(f, stated - {f}), mistakes, "",
                                     earlier or None, program, label=f"{self.student} {self.problem} R{r:02d}",
                                     tally=tally)
        return {"node": f, "level": level, "text": text, "round": r}

    def written_or_none(self, write, what: str, *args):
        """write(*args), asked a second time when the writer found no checked answer (each ask sends the checks'
        reasons back up to Pm.ATTEMPTS times); None when the second ask fails too (pilot 2026-12-04: a level-5
        rewrite stayed over its cap three times and stopped the chain)."""
        for attempt in (1, 2):
            try:
                return write(*args)
            except ProbeError as exc:
                if exc.fatal:
                    raise
                self.log.warning("writer, %s (ask %d): %s", what, attempt, exc)
        return None

    def apply(self, st: dict, r: int, tally) -> tuple[dict, list]:
        """The items of round r: the state's items with the pending change written. (items, what was written:
        [node with its level]). An item the writer cannot write keeps its earlier version, and a new one is left
        out; the round runs either way. No pending change: the same items."""
        on_route = set(st["route"]["nodes"])
        items = {k: dict(v) for k, v in st["items"].items() if k in on_route}
        pend = st["pending"] or {}
        todo = ([(n, 1) for n in pend["nodes"]] if pend.get("kind") == "init"
                else [(pend["node"], pend["level"])] if pend.get("kind") == "node"
                else [(c["node"], c["level"]) for c in pend["changes"]] if pend.get("kind") == "nodes" else [])
        stated = set(items) | {n for n, _ in todo}
        with ThreadPoolExecutor(max(1, min(len(todo), 6))) as ex:
            written = list(ex.map(lambda t: self.written_or_none(self.write_node, f"node {t[0]} L{t[1]}", t[0], t[1],
                                                                 stated, r, tally), todo))
        notes = []
        for (node, level), it in zip(todo, written):
            if it is None:
                old = items.get(node)
                notes.append(f"{node} L{level} not written" + (f", kept L{old['level']}" if old else ""))
            else:
                items[it["node"]] = it
                notes.append(f"{node} L{level}")
        return items, notes

    # ------------------------------------------------------------------ one round

    def run_round(self, st: dict) -> dict:
        s = self.settings
        r = len(st["rounds"]) + 1
        rdir = self.dir / f"R{r:02d}"
        hf = rdir / "hints.json"
        if hf.exists():
            h = L.load(hf)
        else:
            tally = Tally()
            items, written = self.apply(st, r, tally)
            insight = self.compose(items)
            h = {"round": r, "items": items, "written": written, "insight": insight,
                 "tokens": self.count(self.student, insight), "user": self.user_for(insight),
                 "writer_cost": tally.as_dict()}
            L.save(hf, h)
        pre, ins = self.hint_parts(h["items"])

        def one(j):
            return self.start_run(rdir, j, h["user"], pre, ins, s.seed_base + 100 * r + j, f"T{r:02d}K{j}W",
                                  grade=s.grade == "all")

        with ThreadPoolExecutor(s.k) as ex:
            results = list(ex.map(one, range(1, s.k + 1)))
        if s.grade == "best":
            self.grade_best(results)
        graded = [x for x in results if x["g"] is not None]
        if not graded and not any(x["accepted"] for x in results):
            raise L.ChainError(f"no run of round {r} could be graded")
        rec = {"round": r, "written": h["written"], "insight_tokens": h["tokens"],
               "items": {n: it["level"] for n, it in h["items"].items()},
               "results": [self.brief(x) for x in results], "graded": [x["j"] for x in graded],
               "ungraded": [x["j"] for x in results if x.get("refused")],
               "decision": None, "cost": self.step_cost(graded, h.get("writer_cost") or {})}
        rec["cost"]["student_usd"] = round(sum(x["c"].get("cost") or 0 for x in results), 4)
        st["items"] = h["items"]
        self.decide(st, results, rec)
        st["rounds"].append(rec)
        self.log.info("R%02d %s (%d tok): %s -> %s", r, " ".join(h["written"]), h["tokens"],
                      " ".join(f"{b['verdict'].split(' (')[0]}" + (f":{b['passed']}" if b.get("passed") is not None else "")
                               + f"/{(b['class'] or '-').split('/')[0]}" for b in rec["results"]),
                      rec["decision"])
        return rec

    def start_run(self, rdir: Path, j: int, user: str, pre: str, ins: list, seed: int, tag: str,
                  grade: bool = True) -> dict:
        """Run j of a round: generated, judged (under "best" on every test) and, with grade, graded."""
        rf, gf = rdir / f"run_{j}.json", rdir / f"grade_{j}.json"
        c = L.load(rf) if rf.exists() else None
        if c is None:
            c = self.generate(self.student, user, seed)
            c["verdict"] = None
            L.save(rf, c)
        if c.get("verdict") is None:
            if self.settings.grade == "best":
                c.update(self.judged(c))
            else:
                c["verdict"] = self.judge(self.problem, c["code"]) if c.get("code") else c["status"]
            L.save(rf, c)
        accepted = c["verdict"] == "AC"
        reasoning, answer = c.get("reasoning") or "", c.get("answer") or ""
        trace = Trace(text=pre + reasoning + answer, answer_start=len(pre) + len(reasoning),
                      inserts=tuple(Insert(**i) for i in ins), code=c.get("code"), accepted=accepted,
                      prompt_tokens=c.get("prompt_tokens"),
                      output_tokens=c.get("output_tokens"), gen_start=len(pre), finish_reason=c.get("finish_reason"),
                      label=f"{self.student} {self.problem} {tag}")
        x = {"j": j, "seed": seed, "c": c, "g": L.load(gf) if gf.exists() else None, "trace": trace,
             "accepted": accepted, "tag": tag, "run_file": str(rf), "grade_file": str(gf)}
        if grade and x["g"] is None:
            self.grade_one(x)
        return x

    def grade_one(self, x: dict) -> None:
        """Grade one run into x["g"]; a run the API refuses to grade is left out (x["refused"])."""
        try:
            x["g"] = self.grade_retry(x["trace"], tag=x["tag"])
            L.save(Path(x["grade_file"]), x["g"])
        except ProbeError as exc:           # one run the grader cannot read does not stop the chain
            if exc.fatal and not blocked(exc):
                raise
            x["refused"] = True
            self.log.warning("%s not graded, left out of the decision: %s", x["tag"], exc)

    def grade_best(self, results: list) -> None:
        """Grade "best": the run that passes the most tests (ties: the lower j), the next one when the API refuses
        it; accepted runs (which pass every test, so they come first) until one reaches END. A round with fewer
        accepted runs than stop_accepts does not stop the chain: its failed run that passes the most tests is
        graded instead, for the next change (user 2026-12-05: "the best of the fail cases"), and its accepted
        runs are not graded."""
        order = sorted(results, key=lambda x: (-(x["c"].get("passed") or 0), x["j"]))
        if sum(x["accepted"] for x in results) < self.settings.stop_accepts:
            for x in order:
                if x["accepted"]:
                    continue
                if x["g"] is None:
                    self.grade_one(x)
                if x["g"] is not None:
                    return
            return
        for x in order:
            graded = [y for y in results if y["g"] is not None]
            gold = any(y["accepted"] and y["g"].get("reached_end") for y in graded)
            if graded and not (x["accepted"] and not gold):
                break
            if x["g"] is None:
                self.grade_one(x)

    @staticmethod
    def brief(x: dict) -> dict:
        c, g = x["c"], x["g"] or {}
        fs = g.get("first_stop")
        return {"j": x["j"], "seed": x["seed"], "verdict": c["verdict"], "status": c["status"],
                "passed": c.get("passed"), "n_tests": c.get("n_tests"),
                "output_tokens": c.get("output_tokens"), "class": g.get("class"), "reached_end": g.get("reached_end"),
                "held": g.get("held"), "first_stop": {k: fs.get(k) for k in ("type", "kind", "node", "pos")} if fs else None}

    # ------------------------------------------------------------------ the next change

    def node_target(self, grades: list, st: dict) -> tuple[str, str]:
        """The route node with the most first committed errors (ties: graph order), else the route node held in
        the fewest gradings: (node, why)."""
        route = self.graph_order(st["route"]["nodes"])
        counts = Counter(g["first_stop"]["node"] for g in grades
                         if g.get("first_stop") and g["first_stop"].get("type") == "D"
                         and g["first_stop"].get("node") in route)
        if counts:
            node = max(counts, key=lambda n: (counts[n], -self.order[n]))
            votes = ", ".join(f"{n} x{k}" for n, k in sorted(counts.items(), key=lambda kv: (-kv[1], self.order[kv[0]])))
            return node, f"first errors: {votes}"
        held = {n: sum(n in (g.get("held") or []) for g in grades) for n in route}
        node = min(route, key=lambda n: (held[n], self.order[n]))
        return node, f"no first error on the route; held least ({held[node]} of {len(grades)})"

    def decide(self, st: dict, results: list, rec: dict) -> None:
        """An accepted run is gold when its text reaches END, else flagged (design §9). Gold stops the chain;
        flagged stops it too unless stop_on_flagged is off (2026-12-05: Qwen 2011/G's flagged program was wrong
        on inputs the official data lacks; Gemma 2024/K's was right)."""
        acc = [x for x in results if x["accepted"]]
        for x in acc:
            g = x["g"] or {}
            tier = "ungraded" if x["g"] is None else "gold" if g.get("reached_end") else "flagged"
            st["products"].append({"round": rec["round"], "j": x["j"], "tier": tier,
                                   "class": g.get("class"), "reached_end": g.get("reached_end"),
                                   "insight_tokens": rec["insight_tokens"], "items": rec["items"],
                                   "run": x["run_file"], "grade": x["grade_file"],
                                   "hints": str(Path(x["run_file"]).parent / "hints.json")})
        gold = [x for x in acc if (x["g"] or {}).get("reached_end")]
        enough = len(acc) >= self.settings.stop_accepts
        if enough and (gold or self.settings.stop_on_flagged):
            st["status"] = "solved"
            tier = "" if gold else ", flagged" if any(x["g"] is not None for x in acc) else ", not graded"
            rec["decision"] = f"stop: solved ({len(acc)} of {len(results)} accepted{tier})"
            st["pending"] = None
            return
        self.next_change(st, results, rec)
        if enough:
            rec["flagged_ac"] = [x["j"] for x in acc]
            rec["decision"] = f"go on past {len(acc)} flagged AC; " + rec["decision"]
        elif acc:
            rec["decision"] = (f"go on: {len(acc)} of {len(results)} accepted, {self.settings.stop_accepts} stop "
                               f"the chain; " + rec["decision"])

    def next_change(self, st: dict, results: list, rec: dict) -> None:
        """The change for the next round (see the module docstring), from the round's gradings."""
        graded = [x for x in results if x["g"] is not None]
        grades = [x["g"] for x in graded]
        route = set(st["route"]["nodes"])
        counts = Counter(g["first_stop"]["node"] for g in grades
                         if g.get("first_stop") and g["first_stop"].get("type") == "D"
                         and g["first_stop"].get("node") in route)
        endf = [x for x in graded if x["g"]["reached_end"] and not x["accepted"]]
        rec["first_errors"], rec["end_fail"] = dict(counts), len(endf)
        ev = self.step_eval(st, grades) if self.settings.mode == "step" and grades else None
        if ev is not None:
            rec["passed"], rec["frontier"] = list(st["passed"]), ev["front"]
        if self.settings.switch_routes and self.switch_route(st, grades, rec):
            return
        if endf and not counts:             # nothing to aim at: the program itself is not graded (2026-12-05)
            st["pending"] = None
            rec["decision"] = (f"no change: {len(endf)} graded run(s) reached END without an accepted program and no "
                               f"graded run committed an error on the route; the same items run again")
            return
        if ev is not None and ev["front"] is not None:
            self.step_change(st, results, grades, ev, rec)
            return
        node, why = self.node_target(grades, st)
        verb, level = self.change_for(st, node)
        st["pending"] = {"kind": "node", "node": node, "level": level}
        rec["decision"] = (f"{verb} {node} to L{level}; " + ("whole route passed; " if ev is not None else "") + why
                           + (f"; {len(endf)} run(s) reached END" if endf else ""))

    def change_for(self, st: dict, node: str) -> tuple[str, int]:
        """(verb, level) of the next change to node: one level up (at 5 written again), or level 1 when it has no
        item."""
        have = st["items"].get(node)
        level = min(have["level"] + 1, self.settings.max_level) if have else 1
        return ("rewrite" if have and have["level"] == level else "escalate") if have else "add", level

    # ------------------------------------------------------------------ step mode

    def step_eval(self, st: dict, grades: list) -> dict:
        """Step mode, after a round (GPTv4's passed_depth): extends the route's passed prefix, in graph order, and
        returns it with the frontier, the first route node not passed (None: the whole route passed). A node passed
        before stays passed unless most graded runs commit it wrong (one run that does not restate a node the
        student has is noise, GPTv4 2024/G); any other node passes when every graded run holds it."""
        route = self.graph_order(st["route"]["nodes"])
        n = len(grades)
        held = {x: sum(x in (g.get("held") or []) for g in grades) for x in route}
        wrong = {x: sum(x in (g.get("committed") or []) for g in grades) for x in route}
        before = set(st.get("passed") or [])
        depth = 0
        for x in route:
            if (2 * wrong[x] > n) if x in before else (held[x] < n):
                break
            depth += 1
        st["passed"] = route[:depth]
        return {"route": route, "n": n, "held": held, "depth": depth,
                "front": route[depth] if depth < len(route) else None}

    @staticmethod
    def stop_node(g: dict) -> str | None:
        """Where a graded run stops: the node of its first stop event, else the grader's frontier."""
        fs = g.get("first_stop") or {}
        return fs.get("node") or g.get("frontier")

    def step_change(self, st: dict, results: list, grades: list, ev: dict, rec: dict) -> None:
        """Step mode's change (GPTv4's diagnose.update, step mode; see the module docstring): the frontier, or the
        next node most runs lack, one level up or added; and the jump, a second change, when its rule holds."""
        s = self.settings
        route, n, held, depth, front = ev["route"], ev["n"], ev["held"], ev["depth"], ev["front"]
        need = n // 2 + 1                   # a majority of the graded runs
        later = route[depth + 1:]
        maj = next((x for x in route[depth:] if held[x] < need), None)
        item = st["items"].get(front)
        target, why = front, f"frontier {front}: held in {held[front]} of {n} graded run(s), {depth} route node(s) passed"
        if maj is not None and maj != front:
            target, why = maj, (f"frontier {front} held in {held[front]} of {n} graded run(s); the next node most of "
                                f"them lack is {maj} ({held[maj]} of {n})")
        elif item and item["level"] >= s.move_on_level:
            fails = [x["g"] for x in results if x["g"] is not None and not x["accepted"]]
            stops = Counter(self.stop_node(g) for g in fails if self.stop_node(g) in later)
            k = sum(stops.values())
            if fails and 2 * k > len(fails):
                past = max(stops, key=lambda x: (stops[x], -self.order[x]))
                target = next((x for x in later if held[x] < need), past)
                why = (f"frontier {front} resists at L{item['level']} (held in {held[front]} of {n}) while {k} of "
                       f"{len(fails)} failed graded run(s) stop later, at {past}: its item stays; the next node most "
                       f"runs lack is {target}")
        verb, level = self.change_for(st, target)
        changes = [{"node": target, "level": level}]
        rec["decision"] = f"{verb} {target} to L{level}; {why}"
        jump = self.jump_node(st, grades, later, target, rec["round"])
        if jump:
            node, shares = jump
            verb, level = self.change_for(st, node)
            changes.append({"node": node, "level": level})
            rec["jump"] = node
            rec["decision"] += (f"; jump: {verb} {node} to L{level}, committed wrong in "
                                f"{'/'.join(f'{a} of {b}' for a, b in shares)} graded run(s) of the last "
                                f"{len(shares)} rounds")
        st["pending"] = ({"kind": "node", **changes[0]} if len(changes) == 1 else {"kind": "nodes", "changes": changes})

    def jump_node(self, st: dict, grades: list, later: list, target: str, r: int):
        """GPTv4's jump: the route node past the frontier (not the target) committed wrong in at least
        jump_wrong_share of the graded runs of each of the last jump_rounds rounds (this round r first; rounds
        without a graded run are skipped), the most wrong this round (ties: graph order). (node, [(wrong, graded)
        per round]) or None."""
        s = self.settings
        if s.jump_rounds <= 0:
            return None
        windows = [grades]
        for q in range(r - 1, 0, -1):
            if len(windows) >= s.jump_rounds:
                break
            gs = [x["g"] for x in self.reload(q) if x["g"] is not None]
            if gs:
                windows.append(gs)
        if len(windows) < s.jump_rounds:
            return None
        cands = {}
        for x in later:
            if x == target:
                continue
            shares = [(sum(x in (g.get("committed") or []) for g in gs), len(gs)) for gs in windows]
            if all(a >= s.jump_wrong_share * b for a, b in shares):
                cands[x] = shares
        if not cands:
            return None
        node = min(cands, key=lambda x: (-cands[x][0][0] / cands[x][0][1], self.order[x]))
        return node, cands[node]

    def switch_route(self, st: dict, grades: list, rec: dict) -> bool:
        """Move to another END route when more first committed errors lie off the route than on it (see the
        module docstring). True when the route changed; the pending change is then the new route's items."""
        stops = Counter(g["first_stop"]["node"] for g in grades
                        if g.get("first_stop") and g["first_stop"].get("type") == "D" and g["first_stop"].get("node"))
        route = set(st["route"]["nodes"])
        on = sum(k for n, k in stops.items() if n in route)
        off = {n: k for n, k in stops.items() if n not in route}
        if sum(off.values()) <= on:
            return False
        used = st.setdefault("routes_used", [st["route"]["route"]])
        held = set(st["profile"]["held"])
        cands = [e for e in self.routes if e["route"] not in used]
        if not cands:
            return False
        weight = lambda e: sum(k for n, k in off.items() if n in e["nodes"])           # noqa: E731
        best = max(cands, key=lambda e: (weight(e), -sum(x not in held for x in e["nodes"]), -len(e["nodes"]),
                                         -e["route"]))
        if weight(best) == 0:
            return False
        old = st["route"]["route"]
        nodes = self.graph_order(best["nodes"])
        st["route"] = {"route": best["route"], "nodes": list(best["nodes"]),
                       "missing": [n for n in nodes if n not in held], "switched_from": old, "at_round": rec["round"]}
        used.append(best["route"])
        st["items"] = {n: it for n, it in st["items"].items() if n in best["nodes"]}
        todo = [n for n in nodes if (n not in held or stops.get(n)) and n not in st["items"]]
        if self.settings.mode == "step":    # one node at a time on the new route too (GPTv4's switch_route)
            todo = todo[:1]
            st["passed"] = self.lead(best["nodes"], (held | set(st.get("passed") or [])) - set(stops))
            rec["passed"] = list(st["passed"])
            rec.pop("frontier", None)
        votes = ", ".join(f"{n} x{k}" for n, k in sorted(off.items(), key=lambda kv: (-kv[1], self.order[kv[0]])))
        rec["decision"] = f"switch to route {best['route']} (from {old}): first errors off the route {votes}, on it {on}"
        if todo:
            st["pending"] = {"kind": "init", "nodes": todo}
            rec["decision"] += f"; add {','.join(todo)} at L1"
        else:
            node, why = self.node_target(grades, st)
            have = st["items"].get(node)
            level = min(have["level"] + 1, self.settings.max_level) if have else 1
            st["pending"] = {"kind": "node", "node": node, "level": level}
            rec["decision"] += f"; {node} to L{level} ({why})"
        return True

    # ------------------------------------------------------------------ the chain

    @property
    def profile(self) -> dict:
        return self._st["profile"]

    @property
    def route(self) -> dict:
        return self._st["route"]

    @staticmethod
    def tier(p: dict) -> str:
        return p.get("tier") or ("gold" if p.get("reached_end") else "flagged")    # products before tiers: by END

    def reload(self, r: int) -> list[dict]:
        """Round r's runs from their files, as decide() reads them."""
        rdir, out = self.dir / f"R{r:02d}", []
        for rf in sorted(rdir.glob("run_*.json"), key=lambda f: int(f.stem.split("_")[1])):
            j = int(rf.stem.split("_")[1])
            c, gf = L.load(rf), rdir / f"grade_{j}.json"
            out.append({"j": j, "c": c, "g": L.load(gf) if gf.exists() else None, "accepted": c.get("verdict") == "AC",
                        "run_file": str(rf), "grade_file": str(gf)})
        return out

    def rewind(self, st: dict) -> str | None:
        """Apply a lowered stop_accepts to a chain that ran under a higher one (user 2026-12-05: 2 of 4 accepted
        runs stop the chain, not 4 of 4). Its first round that has stop_accepts accepted runs and went on is
        decided again by the next run(), from its files: run_round reuses its hints and runs, and grade_best
        grades its accepted runs for the tier. Moved to rewound/<time>/: the later rounds (an unfinished one
        too) and that round's gradings of failed runs, made for a next change the round no longer makes. The
        state goes back to the round's start: rounds, products, items and route (route switches decided at or
        after the round undone). Earlier rounds that went on with fewer accepted runs made the same decision
        under either value: their decision text states the new value. Returns what was done, None if nothing."""
        s = self.settings
        self.check_mode(st)
        old = (st.get("settings") or {}).get("stop_accepts", 1)
        if s.stop_accepts > old:
            raise L.ChainError(f"a rewind lowers stop_accepts, it cannot raise it ({old} -> {s.stop_accepts})")
        hit = next((rec["round"] for rec in st["rounds"] if (rec.get("decision") or "").startswith("go on:")
                    and sum(b["verdict"] == "AC" for b in rec["results"]) >= s.stop_accepts), None)
        restated = 0
        for rec in st["rounds"] if hit is None else st["rounds"][:hit - 1]:
            m = GO_ON.match(rec.get("decision") or "")
            if m and int(m.group(3)) != s.stop_accepts:
                rec["decision"] = (f"go on: {m.group(1)} of {m.group(2)} accepted, {s.stop_accepts} stop the chain; "
                                   + rec["decision"][m.end():])
                restated += 1
        if hit is None and not restated and old == s.stop_accepts:
            return None
        note = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "stop_accepts": [old, s.stop_accepts], "round": hit,
                "status_before": st["status"], "rounds_before": len(st["rounds"]), "restated": restated,
                "moved": [], "moved_to": None}
        if hit is not None:
            rdir = self.dir / f"R{hit:02d}"
            if not (rdir / "hints.json").exists():
                raise L.ChainError(f"round {hit} has no hints.json to decide it again from")
            dest = self.dir / "rewound" / time.strftime("%Y%m%d-%H%M%S")
            later = [d for d in self.dir.iterdir()
                     if d.is_dir() and re.fullmatch(r"R\d+", d.name) and int(d.name[1:]) > hit]
            fails = [f for f in rdir.glob("grade_*.json")
                     if L.load(rdir / f"run_{f.stem.split('_')[1]}.json").get("verdict") != "AC"]
            for src, to in ([(d, dest / d.name) for d in sorted(later, key=lambda d: int(d.name[1:]))]
                            + [(f, dest / rdir.name / f.name) for f in sorted(fails)]):
                to.parent.mkdir(parents=True, exist_ok=True)
                src.rename(to)
                note["moved"].append(str(to.relative_to(dest)))
            note["moved_to"] = str(dest.relative_to(self.dir))
            # the route of round hit: the switches decided before it; the later ones are undone
            switches = [(rec["round"], int(m.group(1)), int(m.group(2))) for rec in st["rounds"][:hit - 1]
                        for m in [SWITCH.search(rec.get("decision") or "")] if m]
            used = st.get("routes_used")
            if used is not None and len(used) > len(switches) + 1:
                if used[1:len(switches) + 1] != [to for _, to, _ in switches]:
                    raise L.ChainError(f"routes_used {used} does not match the switch decisions {switches}")
                held = set(st["profile"]["held"])
                rid = used[len(switches)]
                nodes = next(e["nodes"] for e in self.routes if e["route"] == rid)
                st["route"] = {"route": rid, "nodes": list(nodes),
                               "missing": [n for n in self.graph_order(nodes) if n not in held]}
                if switches:
                    st["route"].update(switched_from=switches[-1][2], at_round=switches[-1][0])
                    st["routes_used"] = used[:len(switches) + 1]
                else:
                    del st["routes_used"]
            if "passed" in st:              # step mode: the passed prefix as round hit started
                prev = st["rounds"][hit - 2] if hit > 1 else {}
                st["passed"] = (list(prev["passed"]) if "passed" in prev
                                else self.lead(st["route"]["nodes"], set(st["profile"]["held"])))
            h = L.load(rdir / "hints.json")
            st["items"] = h["items"]
            st["rounds"] = st["rounds"][:hit - 1]
            st["products"] = [p for p in st["products"] if p["round"] < hit]
            st["status"], st["pending"] = "running", None
        st["settings"]["stop_accepts"] = s.stop_accepts
        st.setdefault("rewinds", []).append(note)
        what = (f"back to R{hit:02d} ({note['status_before']} after {note['rounds_before']} rounds; moved "
                f"{len(note['moved'])} to {note['moved_to']})" if hit is not None else "no round to decide again")
        return f"stop_accepts {old} -> {s.stop_accepts}: {what}; {restated} decision text(s) restated"

    def run(self) -> dict:
        st = self._st = self.load_state()
        self.check_mode(st)
        if st["status"] == "rounds_done" and len(st["rounds"]) < self.settings.rounds:
            st["status"] = "running"            # a larger --rounds reopens the chain
        if (not self.settings.stop_on_flagged and st["status"] == "solved" and st["rounds"]
                and not any(self.tier(p) == "gold" for p in st["products"]) and len(st["rounds"]) < self.settings.rounds):
            rec = st["rounds"][-1]              # stopped on flagged ACs only: the change it would have made, then go on
            self.next_change(st, self.reload(rec["round"]), rec)
            rec["decision"] = "reopened past the flagged AC; " + rec["decision"]
            st["status"] = "running"
            self.save_state(st)
        if st["status"] in TERMINAL:
            return st
        if not st["profile"]:
            self.make_profile(st)
            self.save_state(st)
            if st["status"] in TERMINAL:
                return st
        while st["status"] not in TERMINAL:
            if len(st["rounds"]) >= self.settings.rounds:
                st["status"] = "rounds_done"
                break
            self.run_round(st)
            self.save_state(st)
        self.save_state(st)
        return st


# ---------------------------------------------------------------------- command line

def status_line(st: dict) -> str:
    tokens = Counter()
    for c in (st.get("profile") or {}).get("cost") or []:
        tokens.update(c)
    for rec in st.get("rounds", []):
        for v in rec["cost"]["teacher"].values():
            tokens.update(v)
    usd = sum(rec["cost"]["student_usd"] for rec in st.get("rounds", []))
    last = st["rounds"][-1] if st.get("rounds") else {}
    items = " ".join(f"{n}:L{lv}" for n, lv in sorted((last.get("items") or {}).items(), key=lambda kv: kv[0]))
    acc = sum(b["verdict"] == "AC" for rec in st.get("rounds", []) for b in rec["results"])
    tiers = sorted({StartChain.tier(p) for p in st.get("products", [])})
    runs = sum(len(rec["results"]) for rec in st.get("rounds", []))
    route = (st.get("route") or {}).get("route")
    mode = (st.get("settings") or {}).get("mode", "cut")
    peak = ""
    if (st.get("settings") or {}).get("stop_accepts", 1) > 1 and acc:   # the first round with an AC, the best round
        per = [sum(b["verdict"] == "AC" for b in rec["results"]) for rec in st["rounds"]]
        top = max(per)
        peak = (f"  first AC R{next(i for i, a in enumerate(per, 1) if a)}, best {top}/{len(st['rounds'][0]['results'])}"
                f" R{per.index(top) + 1}")
    return (f"{st['problem']:<36} {st['status']:<11} rounds {len(st.get('rounds', [])):>2}  AC {acc}/{runs}"
            f"{(' (' + ','.join(tiers) + ')') if tiers else ''}{peak}  "
            f"{mode} route {route}  insight {last.get('insight_tokens', 0):>4} tok [{items}]  "
            f"teacher {tokens.get('input_tokens', 0):,} in  student ${usd:.2f}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Run start-mode chains (the insight at the start of the prompt).")
    ap.add_argument("--student", required=True, choices=sorted(CT.STUDENTS))
    ap.add_argument("--problems", nargs="*", default=[])
    ap.add_argument("--problems-file", type=Path)
    ap.add_argument("--pairs", type=int, default=4, help="chains run at once")
    ap.add_argument("--status", action="store_true", help="print the state of every chain of this student")
    ap.add_argument("--k", type=int, default=StartSettings.k, help="runs per round")
    ap.add_argument("--rounds", type=int, default=StartSettings.rounds)
    ap.add_argument("--fixed-route", action="store_true", help="never switch routes (the first pilot's rule)")
    ap.add_argument("--mode", choices=("step", "cut"), default=StartSettings.mode,
                    help="step (default): round 1 states the first route node the student does not hold, then one "
                         "node at a time; cut: every such node in round 1 (the setting of 2026-12-04..18). A chain "
                         "keeps the mode it started in")
    ap.add_argument("--jump-rounds", type=int, default=StartSettings.jump_rounds,
                    help="step mode: a route node past the frontier committed wrong in each of the last this many "
                         "rounds is hinted at once (default 2; 0 turns the jump off)")
    ap.add_argument("--grade", choices=("best", "all"), default=StartSettings.grade,
                    help="best: grade only the run that passes the most tests (default); all: every run")
    ap.add_argument("--continue-flagged", action="store_true",
                    help="an accepted run without END does not stop the chain; reopens chains stopped on such runs only")
    ap.add_argument("--max-baseline-ac", type=int, default=StartSettings.max_baseline_ac,
                    help="a baseline with more accepted runs is not a target (default 0: the 0/10 pairs)")
    ap.add_argument("--stop-accepts", type=int, default=None,
                    help="a round with this many accepted runs stops the chain (default 1: the first AC, for the 0/10 "
                         "pairs; 2 for the 1-3/10 pairs)")
    ap.add_argument("--rewind", action="store_true",
                    help="with a lower --stop-accepts than the chains on the list ran with: take each back to its "
                         "first round that stops it under the new value (StartChain.rewind), then exit; the next run "
                         "decides that round again from its files")
    ap.add_argument("--runs-dir", type=Path, default=RUNS,
                    help="where the chains live (default Engine/runs/start); the probe cache stays Engine/runs/probe_cache")
    args = ap.parse_args(argv)
    if args.status:
        for p in sorted((args.runs_dir / args.student).glob("*/state.json")):
            print(status_line(L.load(p)))
        return 0
    problems = list(args.problems)
    if args.problems_file:
        problems += [ln.strip() for ln in args.problems_file.read_text().splitlines()
                     if ln.strip() and not ln.lstrip().startswith("#")]
    if not problems:
        ap.error("no problems given")
    if args.rewind and args.stop_accepts is None:
        ap.error("--rewind needs the new --stop-accepts")
    settings = StartSettings(k=args.k, rounds=args.rounds, switch_routes=not args.fixed_route, mode=args.mode,
                             jump_rounds=args.jump_rounds,
                             stop_on_flagged=not args.continue_flagged, grade=args.grade,
                             max_baseline_ac=args.max_baseline_ac,
                             stop_accepts=StartSettings.stop_accepts if args.stop_accepts is None else args.stop_accepts)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", stream=sys.stderr)

    def one(problem):
        try:
            chain = StartChain(args.student, problem, settings, runs_dir=args.runs_dir,
                               cache_dir=L.RUNS / "probe_cache")
        except L.ChainError as exc:
            return f"{problem}: not run: {exc}"
        if args.rewind and not chain.state_path().exists():
            return f"{problem}: no state to rewind"
        chain.dir.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(chain.dir / "start.log")
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        chain.log.addHandler(handler)
        try:
            if args.rewind:
                st = chain.load_state()
                note = chain.rewind(st)
                if note:
                    chain.save_state(st)
                    chain.log.info("rewind: %s", note)
                return f"{problem}: {note or 'unchanged'}"
            return status_line(chain.run())
        except (L.ChainError, ProbeError, judging.JudgeError) as exc:
            chain.log.error("stopped: %s", exc)
            return f"{problem}: stopped with an error (rerun to resume): {exc}"
        except Exception as exc:        # an API failure or a bug in one chain does not stop the others
            chain.log.exception("stopped: %r", exc)
            return f"{problem}: stopped (rerun to resume): {exc!r}"
        finally:
            chain.log.removeHandler(handler)
            handler.close()

    with ThreadPoolExecutor(max(1, args.pairs)) as ex:
        for line in ex.map(one, problems):
            print(line, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
