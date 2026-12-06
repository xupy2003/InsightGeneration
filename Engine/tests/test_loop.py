"""Offline tests of the engine loop: a fake student, a fake judge and a fake teacher (no API, no archive).

    cd Engine && python -m unittest discover -s tests -t .

The fake teacher is the grader tests' FakeClient (node states from markers such as "N2 established" in the
student's own text), which also writes passages: "Wait, the <node name> fact holds here (passage L<level>)." The
fake student reads the passages in its prefix and continues as each test's scenario says. The fake judge accepts a
program containing "// AC".
"""
import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import continuation as CT
import loop as L
from Grader import params as Pm
from Grader.tests.test_grader import GRAPH, SMALL, STATEMENT, FakeClient, filler, paragraphs

ANSWER_OK = "FINAL answer.\n```cpp\nint main(){} // AC\n```\n"
ANSWER_WA = "FINAL answer.\n```cpp\nint main(){}\n```\n"
ANSWER_INT32 = "FINAL answer.\n```cpp\nint32 x; int main(){} // N5\n```\n"
ANSWER_SLOW = "FINAL answer.\n```cpp\nfor(slow) x++; int main(){} // N5\n```\n"


class Teacher(FakeClient):
    def create(self, **kw):
        if kw["tools"][0]["name"] == "passage":
            level = re.search(r"Level (\d)", kw["instructions"]).group(1)
            message = kw["input"][0]["content"]
            body, _ = json.JSONDecoder().raw_decode(message, message.index("{"))
            name = (body.get("node") or body.get("constraint") or {}).get("name") or "code"
            self.calls.append(("passage", level))
            self.bodies.append(body)
            text = f"Wait, the {name} fact holds here (passage L{level})."
            return SimpleNamespace(status="completed", id="resp",
                                   output=[SimpleNamespace(type="function_call", arguments=json.dumps({"text": text}))],
                                   usage=SimpleNamespace(input_tokens=500, output_tokens=50, input_tokens_details=None,
                                                         output_tokens_details=None))
        return super().create(**kw)


    def __init__(self):
        super().__init__()
        self.bodies = []


def code_of(answer):
    m = re.search(r"```cpp\n(.*?)```", answer, re.S)
    return m.group(1) if m else None


class Student:
    """complete(student, user, prefix, seed) -> a Completion; scenario(prefix, seed) -> (parts, answer)."""

    def __init__(self, scenario):
        self.scenario, self.calls, self.fail_after = scenario, [], None

    def __call__(self, student, user, prefix, seed=None, **kw):
        if self.fail_after is not None and len(self.calls) >= self.fail_after:
            raise CT.ContinuationError("provider down")
        self.calls.append((seed, prefix[-80:]))
        parts, answer = self.scenario(prefix, seed)
        reasoning = paragraphs(*parts, seed=seed % 97) + filler(2500, seed) + "\n\n"
        return CT.Completion(student=student, seed=seed, reasoning=reasoning, answer=answer, code=code_of(answer),
                             status="answered", boundary="fields", finish_reason="stop", prompt_tokens=10,
                             prompt_tokens_local=10, output_tokens=len(reasoning) // 4, cost=0.01, provider="fake",
                             generation_id="g", max_tokens=1000, elapsed_s=0.1, attempts=1)


def levels(prefix):
    return [int(x) for x in re.findall(r"passage L(\d)", prefix)]


def last_passage(prefix):
    """The node name of the last passage in the prefix (GRAPH: N2 property, N3 bound, N4 reform), or None."""
    found = re.findall(r"Wait, the (\w+) fact holds here", prefix)
    return found[-1] if found else None


def record(run, parts, answer=ANSWER_WA):
    reasoning = paragraphs(*parts, seed=run) + filler(2500, run + 50) + "\n\n"
    return {"run": run, "reasoning": reasoning, "answer": answer, "accepted": False, "status": "answered",
            "messages": [{"role": "user", "content": "USER"}], "model": "fake", "problem": "2099/Z-toy",
            "code": code_of(answer), "prompt_tokens": 10, "output_tokens": 100}


def judge(problem, code):
    return "AC" if "// AC" in (code or "") else "TLE" if "for(slow)" in (code or "") else "WA"


class LoopTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.multiple(Pm, **SMALL)
        patcher.start()
        self.addCleanup(patcher.stop)

    def chain(self, records, scenario, **settings):
        self.teacher, self.student = Teacher(), Student(scenario)
        return L.Chain("qwen", "2099/Z-toy", L.Settings(**settings), runs_dir=Path(self.tmp.name), graph=GRAPH,
                       statement=STATEMENT, records=records, codes=[], complete=self.student, judge=judge,
                       client=self.teacher, count=lambda s, t: len(t) // 4)

    def test_escalate_then_solved(self):
        recs = [record(1, ["N1 established", "N2 wrong here"]), record(2, ["N1 wrong here"])]

        def scenario(prefix, seed):
            lv = levels(prefix)
            if not lv:
                return ["N2 wrong again"], ANSWER_WA
            if max(lv) < 2:
                return ["N2 working on it"], ANSWER_WA
            return ["N2 established", "N3 established", "N5 established"], ANSWER_OK

        ch = self.chain(recs, scenario)
        st = ch.run()
        self.assertEqual(st["status"], "solved")
        self.assertEqual([s["kind"] for s in st["steps"]], ["self", "insert", "insert"])
        self.assertEqual([s["level"] for s in st["steps"]], [0, 1, 2])
        self.assertEqual(st["roots"][0]["run"], 1)                      # the root that reaches farthest
        self.assertEqual(st["roots"][0]["kind"], "cut")
        self.assertEqual({p["tier"] for p in st["products"]}, {"gold"})
        self.assertEqual(len(st["products"]), 4)                        # every accepted continuation of the step
        self.assertEqual([c for c in self.teacher.calls if c[0] == "passage"], [("passage", "1"), ("passage", "2")])
        # the level-2 writer saw the level-1 passage, what the student did after it, and its mistakes on N2
        s3 = json.loads((ch.dir / "steps" / "S03" / "prefix.json").read_text())
        self.assertEqual(s3["inserts"][0]["node"], "N2")
        self.assertEqual(len({s[0] for s in self.student.calls}), 12)  # distinct seeds
        cost = st["steps"][1]["cost"]["teacher"]
        self.assertIn("write", cost)
        self.assertIn("window", cost)

    def test_writer_input(self):
        recs = [record(1, ["N1 established", "N2 wrong here"])]
        ch = self.chain(recs, lambda p, s: (["N2 wrong again"], ANSWER_WA), max_steps=2)
        st = ch.run()
        self.assertEqual(st["status"], "budget")
        sent = [c for c in self.teacher.calls if c[0] == "passage"]
        self.assertEqual(sent, [("passage", "1")])
        cur = st["cursor"]
        self.assertEqual(cur["steps_here"], [1, 2])
        mistakes, earlier = ch.failures(cur, "N2")
        self.assertTrue(any("N2 wrong" in m["quote"] for m in mistakes))
        self.assertEqual(earlier[0]["level"], 1)
        self.assertEqual(len(earlier[0]["what_the_student_did"]), 4)
        self.assertEqual({p["tier"] for p in st["products"]}, {"silver"})

    def test_larger_budget_reopens(self):
        recs = [record(1, ["N1 established", "N2 wrong here"])]
        scenario = lambda p, s: (["N2 wrong again"], ANSWER_WA)                          # noqa: E731
        st = self.chain(recs, scenario, max_steps=2).run()
        self.assertEqual((st["status"], len(st["steps"])), ("budget", 2))
        st = self.chain(recs, scenario, max_steps=2).run()                               # same budget: stays stopped
        self.assertEqual((len(st["steps"]), self.student.calls), (2, []))
        st = self.chain(recs, scenario, max_steps=3).run()
        self.assertEqual((st["status"], len(st["steps"])), ("budget", 3))
        self.assertEqual([s["level"] for s in st["steps"]], [0, 1, 2])
        self.assertEqual([p["tier"] for p in st["products"]], ["silver"])                # one, from the last stop

    def test_pre_work_root_skips_self(self):
        recs = [record(1, ["reading the statement", "N1 wrong here"]), record(2, ["reading it", "N1 wrong too"])]

        def scenario(prefix, seed):
            if levels(prefix):
                return ["N1 established", "N2 established", "N4 established", "N5 established"], ANSWER_OK
            return ["N1 wrong again"], ANSWER_WA

        st = self.chain(recs, scenario).run()
        self.assertEqual(st["roots"][0]["kind"], "pre_work")
        self.assertEqual(st["steps"][0]["kind"], "insert")              # the baseline runs were the self step
        self.assertEqual(st["steps"][0]["frontier"], "N1")
        self.assertEqual(st["status"], "solved")

    def test_advance_then_self(self):
        recs = [record(1, ["N1 established", "N2 wrong here"])]

        def scenario(prefix, seed):
            lv = levels(prefix)
            if not lv:
                return ["N2 wrong again"], ANSWER_WA
            if "N3 established" in prefix.split("(passage L1)")[-1]:
                return ["N5 established"], ANSWER_OK             # continuing from the new save point
            return ["N2 established", "N3 established", "N5 wrong for now"], ANSWER_WA

        st = self.chain(recs, scenario).run()
        self.assertEqual(st["steps"][0]["kind"], "self")
        self.assertTrue(st["steps"][0]["decision"].startswith("insert L1 on N2; first errors: N2 x4"))
        self.assertTrue(st["steps"][1]["decision"].startswith("advance"))
        self.assertEqual(st["steps"][2]["kind"], "self")               # self first at the new save point
        self.assertEqual(st["status"], "solved")
        self.assertEqual(st["history"][-1]["frontier"], "N2")

    def test_error_driven_target(self):
        # the frontier is N2, but the student first goes wrong on N3: the passage is about N3 (2026-12-04)
        recs = [record(1, ["N1 established", "N2 working on it"])]

        def scenario(prefix, seed):
            if last_passage(prefix) == "bound":
                return ["N2 established", "N3 established", "N5 established"], ANSWER_OK
            return ["N3 wrong now"], ANSWER_WA

        st = self.chain(recs, scenario).run()
        self.assertEqual(st["steps"][0]["first_errors"], {"N3": 4})
        self.assertTrue(st["steps"][0]["decision"].startswith("insert L1 on N3 (was N2)"))
        self.assertEqual((st["steps"][1]["frontier"], st["steps"][1]["item"]["node"]), ("N3", "N3"))
        self.assertEqual(st["status"], "solved")
        # the writer was told that N2, before N3 on the route, is not held yet
        route = self.teacher.bodies[0]["route"]
        self.assertEqual([r["status"] for r in route],
                         ["held by the student", "earlier, not held by the student", "this passage", "later"])

    def test_target_switch_keeps_levels(self):
        # after the passage on N3 the student goes wrong on N2: the next passage is N2 at its own level 1
        recs = [record(1, ["N1 established", "N2 working on it"])]

        def scenario(prefix, seed):
            name = last_passage(prefix)
            if name == "property":
                return ["N2 established", "N3 established", "N5 established"], ANSWER_OK
            if name == "bound":
                return ["N2 wrong here"], ANSWER_WA
            return ["N3 wrong now"], ANSWER_WA

        st = self.chain(recs, scenario).run()
        self.assertEqual([(s["frontier"], s["level"]) for s in st["steps"]], [("N2", 0), ("N3", 1), ("N2", 1)])
        self.assertTrue(st["steps"][1]["decision"].startswith("insert L1 on N2 (was N3)"))
        self.assertEqual(st["status"], "solved")

    def test_strict_passing(self):
        # N4 needs N2, but holding N4 without N2 no longer moves x after a passage on N2
        recs = [record(1, ["N1 established", "N2 wrong here"])]

        def scenario(prefix, seed):
            lv = levels(prefix)
            if not lv:
                return ["N2 wrong again"], ANSWER_WA
            if max(lv) < 2:
                return ["N4 established"], ANSWER_WA
            return ["N2 established", "N3 established", "N5 established"], ANSWER_OK

        st = self.chain(recs, scenario).run()
        self.assertTrue(st["steps"][1]["decision"].startswith("insert L2 on N2; first errors: none"))
        self.assertEqual(len({s["x"] for s in st["steps"]}), 1)
        self.assertEqual(st["status"], "solved")

    def test_cause_groups_errors(self):
        # one error on N4 and one on N5, both reusing the held N2 (pilot-2 item 2): no node has 2 votes, but the
        # cause group does, so the passage is about N4 and scopes N2
        recs = [record(1, ["N1 established", "N2 established", "N3 working on it"])]

        def scenario(prefix, seed):
            if last_passage(prefix) == "reform":
                return ["N4 established", "N5 established"], ANSWER_OK
            return {1: ["N4 wrong FROM(N2)"], 2: ["N5 wrong FROM(N2)"]}.get(seed % 10, ["N3 working on it"]), ANSWER_WA

        st = self.chain(recs, scenario).run()
        self.assertEqual(st["steps"][0]["first_errors"], {"N4": 1, "N5": 1})
        self.assertTrue(st["steps"][0]["decision"].startswith("insert L1 on N4 (was N3) (cause N2: 2 errors on N4,N5)"),
                        st["steps"][0]["decision"])
        self.assertEqual([e["source"] for e in st["steps"][0]["errors"]], ["N2", "N2"])
        body = self.teacher.cause_bodies[0]
        self.assertEqual([e["id"] for e in body["established"]], ["N1", "N2"])
        self.assertEqual(body["established"][1]["student_wording"], ["N2 established"])
        writer = next(b for b in self.teacher.bodies if "cause" in b)
        self.assertEqual(writer["cause"]["result"], "s2")
        self.assertEqual({m["quote"] for m in writer["cause"]["mistakes"]}, {"N4 wrong", "N5 wrong"})
        self.assertEqual(st["status"], "solved")

    def test_cause_aim_kept_when_errors_vanish(self):
        # pilot 3 (2024/K Gemma S15): the cause group aimed at gets no error in the next step, so the target stays
        # by the fallback; the decision text read the group's count from this step's groups (KeyError)
        recs = [record(1, ["N1 established", "N2 established", "N3 working on it"])]

        def scenario(prefix, seed):
            if levels(prefix):
                return (["N4 established", "N5 established"], ANSWER_OK) if max(levels(prefix)) >= 2 \
                    else (["N3 working on it"], ANSWER_WA)
            return {1: ["N4 wrong FROM(N2)"], 2: ["N5 wrong FROM(N2)"]}.get(seed % 10, ["N3 working on it"]), ANSWER_WA

        st = self.chain(recs, scenario).run()
        self.assertTrue(st["steps"][0]["decision"].startswith("insert L1 on N4 (was N3) (cause N2: 2 errors"),
                        st["steps"][0]["decision"])
        self.assertTrue(st["steps"][1]["decision"].startswith("insert L2 on N4 (cause N2: 0 errors on N4,N5)"),
                        st["steps"][1]["decision"])
        self.assertEqual(st["status"], "solved")

    def test_keep_effective_passage(self):
        # the passage on N2 removes the N2 errors, which move to N3: it stays when the target switches to N3, so
        # the student gets both (pilot-2 item 3); without it the N2 errors would come back
        recs = [record(1, ["N1 established", "N2 wrong here"])]

        def scenario(prefix, seed):
            names = re.findall(r"Wait, the (\w+) fact holds here", prefix)
            if "property" in names and "bound" in names:
                return ["N2 established", "N3 established", "N5 established"], ANSWER_OK
            if "property" in names:
                return ["N2 working on it", "N3 wrong now"], ANSWER_WA
            return ["N2 wrong again"], ANSWER_WA

        ch = self.chain(recs, scenario)
        st = ch.run()
        self.assertEqual([(s["kind"], s["frontier"]) for s in st["steps"]],
                         [("self", "N2"), ("insert", "N2"), ("insert", "N3")])
        self.assertEqual(st["steps"][1]["keeps"], "N2")
        self.assertEqual(st["steps"][2]["with_kept"], ["N2"])
        pre = json.loads((ch.dir / "steps" / "S03" / "prefix.json").read_text())
        self.assertEqual([i["node"] for i in pre["inserts"]], ["N2", "N3"])
        self.assertLess(pre["prefix"].index("property fact"), pre["prefix"].index("bound fact"))
        self.assertEqual(st["status"], "solved")

    def test_blocked_route_stays_excluded_after_a_move(self):
        # N3 fails every level, the engine moves to route 2 and the student advances there; route 1 holds more
        # nodes after the move, but N3 stays blocked (pilot-2 item 4): the student's errors on N3 are not votes,
        # the next passage is N5 on route 2, and the writer is told to lead the student away from route 1
        graph = {**GRAPH,
                 "nodes": [{"id": "N1", "name": "model", "kind": "modeling", "statement": "s1", "accept": "a1",
                            "routes": [[]]},
                           {"id": "N2", "name": "property", "kind": "key_property", "statement": "s2", "accept": "a2",
                            "routes": [["N1"]]},
                           {"id": "N3", "name": "hard", "kind": "key_property", "statement": "s3", "accept": "a3",
                            "routes": [["N1"]]},
                           {"id": "N4", "name": "side", "kind": "key_property", "statement": "s4", "accept": "a4",
                            "routes": [["N1"]]},
                           {"id": "N5", "name": "algo", "kind": "algorithm", "statement": "s5", "accept": "a5",
                            "routes": [["N3", "N4"], ["N4"]]}],
                 "end": {"statement": "", "routes": [["N1", "N2", "N4", "N3", "N5"], ["N1", "N4", "N5"]],
                         "keys": ["N5", "N5"]}}
        recs = [record(1, ["N1 established", "N2 established", "N3 wrong here"])]

        def scenario(prefix, seed):
            names = re.findall(r"Wait, the (\w+) fact holds here", prefix)
            if "algo" in names:
                return ["N5 established"], ANSWER_OK
            if names and names[-1] == "side" and "N4 established" not in prefix:
                return ["N4 established", "N5 working on it"], ANSWER_WA
            return ["N3 wrong again"], ANSWER_WA

        self.teacher, self.student = Teacher(), Student(scenario)
        ch = L.Chain("qwen", "2099/Z-toy", L.Settings(), runs_dir=Path(self.tmp.name), graph=graph,
                     statement=STATEMENT, records=recs, codes=[], complete=self.student, judge=judge,
                     client=self.teacher, count=lambda s, t: len(t) // 4)
        st = ch.run()
        targets = [(s["kind"], s["frontier"], s["level"]) for s in st["steps"]]
        self.assertEqual(targets[:7], [("self", "N3", 0)] + [("insert", "N3", n) for n in range(1, 6)]
                         + [("insert", "N4", 1)])
        self.assertTrue(st["steps"][6]["decision"].startswith("advance"))
        self.assertEqual(targets[7:], [("self", "N5", 0), ("insert", "N5", 1)])
        self.assertEqual(st["steps"][7]["first_errors"], {})            # N3 is off the allowed routes
        switch = [b["switch"] for b in self.teacher.bodies if "switch" in b]
        self.assertEqual([s["stuck_on"] for s in switch], [["s3"], ["s3"]])   # the N4 and the N5 passage
        self.assertEqual(st["status"], "solved")

    def test_another_route_without_f(self):
        # N3 is on route 1 only: after level 5 on N3 the engine tries route 2 at the same x
        recs = [record(1, ["N1 established", "N2 established", "N3 wrong here"])]

        def scenario(prefix, seed):
            if last_passage(prefix) == "reform":
                return ["N4 established", "N5 established"], ANSWER_OK
            return ["N3 wrong again"], ANSWER_WA

        st = self.chain(recs, scenario).run()
        self.assertEqual([s["level"] for s in st["steps"]], [0, 1, 2, 3, 4, 5, 1])
        self.assertTrue(st["steps"][5]["decision"].startswith("backtrack 1 on N3: route 2 at x (f=N4, L1)"))
        self.assertEqual((st["steps"][6]["frontier"], st["steps"][6]["route"]), ("N4", 2))
        self.assertEqual(st["status"], "solved")

    def test_pre_work_root_votes(self):
        # nothing held: the baseline runs' first errors pick the first target (N2, not the frontier N1)
        recs = [record(1, ["reading the statement", "N2 wrong here"]), record(2, ["reading it", "N2 wrong too"])]

        def scenario(prefix, seed):
            if levels(prefix):
                return ["N1 established", "N2 established", "N4 established", "N5 established"], ANSWER_OK
            return ["N2 wrong again"], ANSWER_WA

        st = self.chain(recs, scenario).run()
        self.assertEqual((st["steps"][0]["kind"], st["steps"][0]["frontier"]), ("insert", "N2"))
        self.assertEqual(st["status"], "solved")

    def test_off_graph_mistakes_reach_the_writer(self):
        # a kept off-graph claim counts for the next step after N1 (N2) and is among the writer's mistakes on N2
        recs = [record(1, ["N1 established", "N2 working on it"])]
        keep = "KEEP FINAL answer.\n```cpp\nint main(){}\n```\n"
        ch = self.chain(recs, lambda p, s: (["OFFG claim"], keep), max_steps=2)
        st = ch.run()
        self.assertEqual(st["steps"][0]["first_errors"], {"N2": 4})
        mistakes, _ = ch.failures(st["cursor"], "N2")
        self.assertTrue(any(m["quote"] == "OFFG" for m in mistakes))
        self.assertTrue(any(m["quote"] == "OFFG" for m in self.teacher.bodies[-1]["student_mistakes"]))

    def test_code_stage(self):
        recs = [record(1, ["N1 established", "N2 wrong here"])]

        def scenario(prefix, seed):
            if "passage L" not in prefix:
                return ["N2 wrong again"], ANSWER_WA
            if "N5 established" in prefix:                          # the code stage: after the END save point
                return (["rewriting"], ANSWER_OK) if prefix.count("passage L") >= 2 else (["rewriting"], ANSWER_INT32)
            return ["N2 established", "N3 established", "N5 established"], ANSWER_INT32

        st = self.chain(recs, scenario).run()
        kinds = [s["kind"] for s in st["steps"]]
        self.assertEqual(kinds, ["self", "insert", "code_self", "code_insert"])
        self.assertIn("code stage", st["steps"][1]["decision"])
        self.assertEqual(st["steps"][3]["item"]["node"], "H1")
        self.assertEqual(st["status"], "solved")

    def test_root_at_end_starts_code_stage(self):
        # every baseline trace already holds a whole route, its program not accepted: the code stage from the root
        recs = [record(1, ["N1 established", "N2 established", "N3 established", "N5 established"], ANSWER_INT32)]

        def scenario(prefix, seed):
            return (["rewriting"], ANSWER_OK) if "passage L" in prefix else (["rewriting"], ANSWER_INT32)

        st = self.chain(recs, scenario).run()
        self.assertEqual([s["kind"] for s in st["steps"]], ["code_self", "code_insert"])
        self.assertEqual(st["steps"][1]["item"]["node"], "H1")
        self.assertEqual(st["status"], "solved")

    def test_code_stage_on_a_slow_program(self):
        # the root holds a whole route and its program exceeded the time limit: the speed probe names the slow
        # step, and the code item on it goes to the writer without the verdict (user decision 2026-12-04)
        rec = record(1, ["N1 established", "N2 established", "N3 established", "N5 established"], ANSWER_SLOW)
        rec["judge"] = {"verdict": "TLE"}

        def scenario(prefix, seed):
            return (["rewriting"], ANSWER_OK) if "passage L" in prefix else (["rewriting"], ANSWER_SLOW)

        st = self.chain([rec], scenario).run()
        self.assertEqual([s["kind"] for s in st["steps"]], ["code_self", "code_insert"])
        self.assertEqual(st["steps"][1]["item"]["node"], "speed")
        self.assertEqual(st["status"], "solved")
        body = next(b for b in self.teacher.bodies if b.get("constraint", {}).get("id") == "speed")
        self.assertEqual(body["student_program"][0]["fix"], "Keep a running minimum instead of rescanning.")
        self.assertNotIn("TLE", json.dumps(body))

    def test_code_stage_correctness_before_speed(self):
        # a slow program that also trips H1: the code item is on H1 first, speed only after (user decision
        # 2026-12-04: a TLE verdict can hide wrong answers)
        slow_int32 = "FINAL answer.\n```cpp\nfor(slow) int32 x; int main(){} // N5\n```\n"
        rec = record(1, ["N1 established", "N2 established", "N3 established", "N5 established"], slow_int32)
        rec["judge"] = {"verdict": "TLE"}

        def scenario(prefix, seed):
            n = prefix.count("passage L")
            if n == 0:
                return ["rewriting"], slow_int32
            return (["rewriting"], ANSWER_SLOW) if n == 1 else (["rewriting"], ANSWER_OK)

        st = self.chain([rec], scenario).run()
        self.assertEqual([s["kind"] for s in st["steps"]], ["code_self", "code_insert", "code_insert"])
        self.assertEqual([s["item"]["node"] for s in st["steps"][1:]], ["H1", "speed"])
        self.assertEqual(st["status"], "solved")

    def test_exhausted_and_backtracks(self):
        recs = [record(1, ["N1 established", "N2 wrong here"])]
        st = self.chain(recs, lambda p, s: (["N2 wrong again"], ANSWER_WA), max_roots=1).run()
        self.assertEqual(st["status"], "exhausted")
        self.assertEqual([s["level"] for s in st["steps"]], [0, 1, 2, 3, 4, 5])
        self.assertTrue(st["steps"][-1]["decision"].startswith("exhausted"))

    def test_resume_after_a_failure(self):
        recs = [record(1, ["N1 established", "N2 wrong here"])]

        def scenario(prefix, seed):
            return (["N2 established", "N3 established", "N5 established"], ANSWER_OK) if levels(prefix) \
                else (["N2 wrong again"], ANSWER_WA)

        ch = self.chain(recs, scenario)
        fake = self.student
        fake.fail_after = 6                                         # the provider fails during step 2
        with self.assertRaises(CT.ContinuationError):
            ch.run()
        made = len(fake.calls)
        self.assertEqual(made, 6)
        fake.fail_after = None
        st = ch.run()
        self.assertEqual(st["status"], "solved")
        self.assertEqual(len(fake.calls) - made, 2)                # only the two missing continuations
        again = self.chain(recs, scenario)
        self.assertEqual(again.run()["status"], "solved")          # a finished chain is not run again
        self.assertEqual(len(self.student.calls), 0)


class WriterCheckTest(unittest.TestCase):
    def test_no_verdict_words(self):
        from InsightGen import writer as W
        count = lambda t: len(t) // 4
        ok = "Hmm, before coding: each block needs its own root solve, so the solve must take a few steps."
        self.assertEqual(W.check_text(ok, 100, count, STATEMENT), [])
        for bad in ("Hmm, my program got TLE, so the solve must be faster.",
                    "Wait, it exceeded the time limit on the failing tests."):
            self.assertTrue(any("verdict" in e for e in W.check_text(bad, 100, count, STATEMENT)), bad)


if __name__ == "__main__":
    unittest.main()
