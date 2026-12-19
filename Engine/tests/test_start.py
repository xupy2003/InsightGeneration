"""Offline tests of start mode (start.py): a fake student that reads the hints in its prompt, the fake judge
and the fake teacher of test_loop (no API, no archive).

    cd Engine && python -m unittest discover -s tests -t .
"""
import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import start as S
from Grader import params as Pm
from Grader.tests.test_grader import GRAPH, SMALL, STATEMENT, filler, paragraphs
from tests.test_loop import ANSWER_OK, ANSWER_WA, Teacher, code_of, judge, record


def user_for(insight):
    return "USER" if not insight else "USER\n\n# Hints\n\n" + insight


class StartStudent:
    """generate(student, user, seed) -> a run dict; scenario(user, seed) -> (parts, answer)."""

    def __init__(self, scenario):
        self.scenario, self.calls = scenario, []

    def __call__(self, student, user, seed):
        self.calls.append((seed, user))
        parts, answer = self.scenario(user, seed)
        reasoning = paragraphs(*parts, seed=seed % 97) + filler(2500, seed) + "\n\n"
        return {"reasoning": reasoning, "answer": answer, "code": code_of(answer), "status": "answered",
                "n_code_blocks": 1, "seed": seed, "finish_reason": "stop", "prompt_tokens": 10,
                "output_tokens": len(reasoning) // 4, "cost": 0.01, "provider": "fake"}


def count_judge(problem, code):
    """The fake judge with a passed-test count, of 10 tests: AC passes all, "// P<k>" passes k, else none."""
    v = judge(problem, code)
    m = re.search(r"// P(\d+)", code or "")
    return {"verdict": v, "passed": 10 if v == "AC" else int(m.group(1)) if m else 0, "n_tests": 10}


def passing(k):
    """A wrong answer whose program passes k tests."""
    return f"FINAL answer.\n```cpp\nint main(){{}} // P{k}\n```\n"


def hint_levels(user, name):
    """The levels of the hint on the node named `name` (GRAPH: N2 property, N3 bound, N4 reform, N5 algo)."""
    return [int(x) for x in re.findall(rf"the {name} fact holds here \(passage L(\d)\)", user)]


class StartTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.multiple(Pm, **SMALL)
        patcher.start()
        self.addCleanup(patcher.stop)

    def chain(self, records, scenario, teacher=None, sub="", **settings):
        """The tests before 2026-12-05 run the pilot's rule (every run graded); the grade-best tests say so. The
        tests before 2026-12-19 run cut mode; the step-mode tests say so."""
        settings.setdefault("grade", "all")
        settings.setdefault("mode", "cut")
        self.teacher, self.student = teacher or Teacher(), StartStudent(scenario)
        return S.StartChain("qwen", "2099/Z-toy", S.StartSettings(**settings), runs_dir=Path(self.tmp.name) / sub,
                            graph=GRAPH, statement=STATEMENT, records=records, generate=self.student,
                            user_for=user_for, judge=judge, judge_full=count_judge, client=self.teacher,
                            count=lambda s, t: len(t) // 4)

    def passages(self):
        return [b for b in self.teacher.bodies if "node" in b]

    def test_round1_missing_nodes_then_escalate_then_solved(self):
        recs = [record(1, ["N1 established", "N2 wrong here"]), record(2, ["N1 established", "N3 wrong here"]),
                record(3, ["N1 established", "N2 established"])]

        def scenario(user, seed):
            if 2 in hint_levels(user, "algo"):
                return ["N1 established", "N2 established", "N3 established", "N5 established"], ANSWER_OK
            return ["N1 established", "N2 established", "N3 established", "N5 wrong here"], ANSWER_WA

        ch = self.chain(recs, scenario)
        st = ch.run()
        self.assertEqual(st["status"], "solved")
        # profile: N1 held 3/3; N2 held 1/3 (< 60%) and committed wrong 1/3 (> 20%); route 1 (ties: the earlier)
        self.assertEqual(st["profile"]["held"], ["N1"])
        self.assertEqual(st["route"], {"route": 1, "nodes": ["N1", "N2", "N3", "N5"], "missing": ["N2", "N3", "N5"]})
        self.assertTrue(st["baseline_prompt_matches"])
        self.assertEqual([r["written"] for r in st["rounds"]], [["N2 L1", "N3 L1", "N5 L1"], ["N5 L2"]])
        self.assertTrue(st["rounds"][0]["decision"].startswith("escalate N5 to L2; first errors: N5 x4"))
        self.assertEqual(st["rounds"][1]["decision"], "stop: solved (4 of 4 accepted)")
        self.assertEqual(len(st["products"]), 4)
        self.assertEqual(st["products"][0]["items"], {"N2": 1, "N3": 1, "N5": 2})
        # fresh seeds every round: seed_base + 100 r + j
        self.assertEqual(sorted(s for s, _ in self.student.calls), [1101, 1102, 1103, 1104, 1201, 1202, 1203, 1204])
        # the hints are in the prompt, node items in graph order
        u = self.student.calls[-1][1]
        self.assertLess(u.index("property fact"), u.index("bound fact"))
        self.assertLess(u.index("bound fact"), u.index("algo fact"))
        # the writer: start form, no student text; the route with what other items state and what the student holds
        bodies = self.passages()
        self.assertEqual(len(bodies), 4)
        self.assertTrue(all("student_text_so_far" not in b for b in bodies))
        first = next(b for b in bodies if b["node"]["statement"] == "s2")
        self.assertEqual([r["status"] for r in first["route"]],
                         ["reached by the student itself", "this item", "stated by another item",
                          "stated by another item"])
        self.assertTrue(any("N2 wrong" in m["quote"] for m in first["student_mistakes"]))   # from the baseline
        last = bodies[-1]
        self.assertEqual(last["node"]["statement"], "s5")
        self.assertEqual(last["earlier_versions"][0]["level"], 1)
        self.assertTrue(any("N5 wrong" in m["quote"] for m in last["earlier_versions"][0]["student_mistakes_with_it"]))
        self.assertTrue(any("N5 wrong" in m["quote"] for m in last["student_mistakes"]))
        # the grader read the hints as inserted spans before the student's own text
        h = json.loads((ch.dir / "R01" / "hints.json").read_text())
        self.assertEqual(sorted(h["items"]), ["N2", "N3", "N5"])
        cost = st["rounds"][0]["cost"]["teacher"]
        self.assertIn("write", cost)
        self.assertIn("window", cost)

    def test_inserted_items_do_not_count_as_held(self):
        recs = [record(1, ["N1 established", "N5 wrong here"])]
        ch = self.chain(recs, lambda u, s: (["N1 established", "N2 established", "N3 established"], ANSWER_WA))
        items = {"N5": {"node": "N5", "level": 1, "text": "Here N5 established as a fact."},
                 "N2": {"node": "N2", "level": 2, "text": "A second item."}}
        pre, ins = ch.hint_parts(items)
        self.assertTrue(pre.startswith(S.LEAD))
        self.assertEqual([i["node"] for i in ins], [None, "N2", "N5"])                # graph order
        self.assertEqual(ins[-1]["end"], len(pre))
        self.assertEqual([a["end"] for a in ins[:-1]], [b["start"] for b in ins[1:]])  # nothing outside a span
        hinted = ch.start_run(ch.dir / "X1", 1, "USER", pre, ins, 7, "X1W")
        self.assertEqual(hinted["trace"].gen_start, len(pre))
        self.assertNotIn("N5", hinted["g"]["held"])
        # control: the items' text as the student's own (without the lead line, which would be a stop event)
        plain = ch.start_run(ch.dir / "X2", 1, "USER", pre[len(S.LEAD):], [], 7, "X2W")
        self.assertIn("N5", plain["g"]["held"])

    def test_fallback_least_held(self):
        recs = [record(1, ["N1 established", "N5 wrong here"])]
        scenario = lambda u, s: (["N1 established", "N2 established", "N3 established"], ANSWER_WA)  # noqa: E731
        st = self.chain(recs, scenario, rounds=1).run()
        self.assertEqual(st["status"], "rounds_done")
        self.assertEqual(st["rounds"][0]["first_errors"], {})
        # nothing failed on the route: the route node held in the fewest runs gets the next change
        self.assertTrue(st["rounds"][0]["decision"].startswith("escalate N5 to L2; no first error on the route; "
                                                               "held least (0 of 4)"), st["rounds"][0]["decision"])

    def test_no_change_after_end_fail(self):
        # every graded run reaches END with a program that is not accepted and commits no error on the route: the
        # program itself is not graded (the END->CODE layer was removed on 2026-12-05), so the items stay as they are
        recs = [record(1, ["N1 established", "N2 wrong here"])]

        def scenario(user, seed):
            parts = ["N1 established", "N2 established", "N3 established", "N5 established"]
            return parts, (ANSWER_OK if seed >= 1200 else ANSWER_WA)          # round 2 (seeds 12xx) is accepted

        ch = self.chain(recs, scenario)
        st = ch.run()
        self.assertEqual(st["status"], "solved")
        self.assertEqual(st["rounds"][0]["end_fail"], 4)
        self.assertEqual([b["class"] for b in st["rounds"][0]["results"]], ["END+fail"] * 4)
        self.assertTrue(st["rounds"][0]["decision"].startswith("no change: 4 graded run(s) reached END"),
                        st["rounds"][0]["decision"])
        self.assertIsNone(st["pending"])
        self.assertEqual(st["rounds"][1]["written"], [])
        h1, h2 = (json.loads((ch.dir / f"R0{r}" / "hints.json").read_text()) for r in (1, 2))
        self.assertEqual(h2["insight"], h1["insight"])
        self.assertEqual(len(self.passages()), 3)                            # round 1's items only

    def test_resume_and_more_rounds(self):
        recs = [record(1, ["N1 established", "N2 wrong here"])]
        scenario = lambda u, s: (["N1 established", "N2 wrong again"], ANSWER_WA)          # noqa: E731
        st = self.chain(recs, scenario, rounds=2).run()
        self.assertEqual((st["status"], len(st["rounds"])), ("rounds_done", 2))
        st = self.chain(recs, scenario, rounds=2).run()
        self.assertEqual(self.student.calls, [])                                         # nothing new
        st = self.chain(recs, scenario, rounds=7).run()
        self.assertEqual((st["status"], len(st["rounds"])), ("rounds_done", 7))
        self.assertEqual([r["written"] for r in st["rounds"]],
                         [["N2 L1", "N3 L1", "N5 L1"], ["N2 L2"], ["N2 L3"], ["N2 L4"], ["N2 L5"], ["N2 L5"],
                          ["N2 L5"]])
        self.assertTrue(st["rounds"][4]["decision"].startswith("rewrite N2 to L5"))
        self.assertEqual(len({s for s, _ in self.student.calls}), 20)                    # rounds 3-7, fresh seeds

    def test_resume_inside_a_round(self):
        recs = [record(1, ["N1 established", "N2 wrong here"])]
        scenario = lambda u, s: (["N1 established", "N2 wrong again"], ANSWER_WA)          # noqa: E731
        ch = self.chain(recs, scenario, rounds=1)
        ch.run()
        # drop the round from the state and one run's grading: the rerun regrades it and reuses the rest
        st = json.loads(ch.state_path().read_text())
        st["rounds"], st["status"], st["items"], st["pending"] = [], "running", {}, {"kind": "init",
                                                                                      "nodes": ["N2", "N3", "N5"]}
        ch.state_path().write_text(json.dumps(st))
        (ch.dir / "R01" / "grade_2.json").unlink()
        n_write = len(self.passages())
        st = self.chain(recs, scenario, rounds=1).run()
        self.assertEqual(self.student.calls, [])
        self.assertEqual(len(self.passages()), 0)          # hints.json kept: nothing written again
        self.assertEqual(n_write, 3)
        self.assertEqual(len(st["rounds"]), 1)

    def test_route_switch_follows_the_errors(self):
        # route 1 (N1 N2 N3 N5) is chosen, but the student works on route 2 and fails on N4
        recs = [record(1, ["N1 established", "N2 wrong here"])]

        def scenario(user, seed):
            if hint_levels(user, "reform"):
                return ["N1 established", "N2 established", "N4 established", "N5 established"], ANSWER_OK
            return ["N1 established", "N2 established", "N4 wrong here"], ANSWER_WA

        st = self.chain(recs, scenario).run()
        self.assertEqual(st["status"], "solved")
        self.assertEqual(st["rounds"][0]["decision"],
                         "switch to route 2 (from 1): first errors off the route N4 x4, on it 0; add N4 at L1")
        self.assertEqual(st["rounds"][1]["written"], ["N4 L1"])
        self.assertEqual(st["rounds"][1]["items"], {"N2": 1, "N4": 1, "N5": 1})       # N3 (route 1 only) dropped
        self.assertEqual((st["route"]["route"], st["routes_used"]), (2, [1, 2]))
        # the N4 writer saw route 2, with N2 and N5 stated by the other items
        body = self.passages()[-1]
        self.assertEqual(body["node"]["statement"], "s4")
        self.assertEqual([r["status"] for r in body["route"]],
                         ["reached by the student itself", "stated by another item", "this item",
                          "stated by another item"])

    def test_fixed_route(self):
        recs = [record(1, ["N1 established", "N2 wrong here"])]
        scenario = lambda u, s: (["N1 established", "N2 established", "N4 wrong here"], ANSWER_WA)  # noqa: E731
        st = self.chain(recs, scenario, rounds=1, switch_routes=False).run()
        self.assertEqual(st["route"]["route"], 1)
        self.assertTrue(st["rounds"][0]["decision"].startswith("escalate N3 to L2; no first error on the route"),
                        st["rounds"][0]["decision"])

    def test_writer_failure_keeps_the_earlier_item(self):
        class LongAtL3(Teacher):            # every level-3 answer is over the cap, so the writer never accepts it
            def create(self, **kw):
                out = super().create(**kw)
                if kw["tools"][0]["name"] == "passage" and "Level 3" in kw["instructions"]:
                    out.output[0] = SimpleNamespace(type="function_call", arguments=json.dumps({"text": "x " * 900}))
                return out

        recs = [record(1, ["N1 established", "N2 wrong here"])]
        scenario = lambda u, s: (["N1 established", "N2 wrong again"], ANSWER_WA)          # noqa: E731
        st = self.chain(recs, scenario, teacher=LongAtL3(), rounds=3).run()
        self.assertEqual(st["status"], "rounds_done")
        self.assertEqual(st["rounds"][2]["written"], ["N2 L3 not written, kept L2"])
        self.assertEqual(st["rounds"][2]["items"]["N2"], 2)
        self.assertEqual(sum(c == ("passage", "3") for c in self.teacher.calls), 2 * Pm.ATTEMPTS)  # asked twice

    def test_blocked_grading_leaves_the_run_out(self):
        from Grader.probes import ProbeError
        recs = [record(1, ["N1 established", "N2 wrong here"])]
        scenario = lambda u, s: (["N1 established", "N2 wrong again"], ANSWER_WA)          # noqa: E731
        ch = self.chain(recs, scenario, rounds=1)
        real, refuse = ch.grade_retry, {"T01K2W"}

        def grade_retry(trace, **kw):
            if kw.get("tag") in refuse:
                raise ProbeError("W01: the API rejected the request: BadRequestError: Error code: 400 - "
                                 "{'error': {'message': 'Request blocked.'}}", fatal=True)
            return real(trace, **kw)

        ch.grade_retry = grade_retry
        st = ch.run()
        self.assertEqual(st["rounds"][0]["ungraded"], [2])
        self.assertEqual(len(st["rounds"][0]["results"]), 4)
        self.assertTrue(st["rounds"][0]["decision"].startswith("escalate N2 to L2; first errors: N2 x3"))
        # every run refused: the chain stops; any other fatal error stops it too
        ch2 = self.chain(recs, scenario, rounds=2)
        ch2.grade_retry, refuse = grade_retry, {"T02K1W", "T02K2W", "T02K3W", "T02K4W"}
        with self.assertRaises(S.L.ChainError):
            ch2.run()

        def quota(trace, **kw):
            raise ProbeError("insufficient_quota", fatal=True)

        ch3 = self.chain(recs, scenario, sub="quota", rounds=1)
        ch3.grade_retry = quota
        with self.assertRaises(ProbeError):
            ch3.run()

    @staticmethod
    def flagged_then_gold(user, seed):
        """Accepted without END (only N1 established) until any level-2 item is in the hints, then with END."""
        if "passage L2" in user:
            return ["N1 established", "N2 established", "N3 established", "N5 established"], ANSWER_OK
        return ["N1 established"], ANSWER_OK

    def test_flagged_stops_by_default(self):
        recs = [record(1, ["N1 established", "N2 wrong here"])]
        st = self.chain(recs, self.flagged_then_gold).run()
        self.assertEqual(st["status"], "solved")
        self.assertEqual(st["rounds"][0]["decision"], "stop: solved (4 of 4 accepted, flagged)")
        self.assertEqual({p["tier"] for p in st["products"]}, {"flagged"})
        self.assertIn("(flagged)", S.status_line(st))

    def test_continue_flagged(self):
        recs = [record(1, ["N1 established", "N2 wrong here"])]
        st = self.chain(recs, self.flagged_then_gold, stop_on_flagged=False).run()
        self.assertEqual(st["status"], "solved")
        self.assertTrue(st["rounds"][0]["decision"].startswith("go on past 4 flagged AC; escalate N2 to L2"),
                        st["rounds"][0]["decision"])
        self.assertEqual(st["rounds"][0]["flagged_ac"], [1, 2, 3, 4])
        self.assertEqual(st["rounds"][1]["decision"], "stop: solved (4 of 4 accepted)")
        self.assertEqual([p["tier"] for p in st["products"]], ["flagged"] * 4 + ["gold"] * 4)

    def test_reopen_after_flagged_stop(self):
        recs = [record(1, ["N1 established", "N2 wrong here"])]
        st = self.chain(recs, self.flagged_then_gold).run()                          # stops on the flagged AC
        self.assertEqual((st["status"], len(st["rounds"])), ("solved", 1))
        st = self.chain(recs, self.flagged_then_gold, stop_on_flagged=False).run()   # reopened, goes on to gold
        self.assertTrue(st["rounds"][0]["decision"].startswith("reopened past the flagged AC; escalate N2 to L2"),
                        st["rounds"][0]["decision"])
        self.assertEqual(st["status"], "solved")
        self.assertEqual(len(st["rounds"]), 2)
        self.assertEqual(st["products"][-1]["tier"], "gold")
        self.assertEqual(len(self.student.calls), 4)                                 # only round 2 is new
        # a chain with a gold product is not reopened
        st = self.chain(recs, self.flagged_then_gold, stop_on_flagged=False).run()
        self.assertEqual((len(st["rounds"]), self.student.calls), (2, []))

    # ---------------------------------------------------------------- grade "best" (user 2026-12-05)

    @staticmethod
    def four_runs(user, seed):
        """Round 1's runs: j=2 and j=3 pass the most tests (7); j=1 and j=4 fail on N5, j=2 on N3, j=3 on N2."""
        return {1: (["N1 established", "N2 established", "N3 established", "N5 wrong here"], passing(1)),
                2: (["N1 established", "N2 established", "N3 wrong here"], passing(7)),
                3: (["N1 established", "N2 wrong here"], passing(7)),
                4: (["N1 established", "N2 established", "N3 established", "N5 wrong here"], passing(3))}[seed % 100]

    def test_best_grades_the_run_that_passes_most_tests(self):
        recs = [record(1, ["N1 established", "N2 established", "N3 established"], passing(2)),
                record(2, ["N1 established", "N2 wrong here"], passing(5)),
                record(3, ["N1 established", "N2 established"], passing(5))]
        ch = self.chain(recs, self.four_runs, grade="best", rounds=1)
        st = ch.run()
        # the baseline: every program judged on every test, only run 2 graded (5 passed; ties: the lower run)
        self.assertEqual(sorted(f.name for f in (ch.dir / "roots").glob("*.json")),
                         ["count_run01.json", "count_run02.json", "count_run03.json", "grade_run02.json"])
        self.assertEqual(st["profile"]["runs"], [2])
        self.assertEqual(st["profile"]["passed"], {"01": [2, 10], "02": [5, 10], "03": [5, 10]})
        self.assertEqual(st["profile"]["held"], ["N1"])                 # N2 committed wrong in the one graded run
        self.assertEqual(st["route"]["missing"], ["N2", "N3", "N5"])
        # round 1: four runs judged with counts, only j=2 graded (7 passed; ties: the lower j)
        rec = st["rounds"][0]
        self.assertEqual([b["passed"] for b in rec["results"]], [1, 7, 7, 3])
        self.assertEqual((rec["graded"], rec["ungraded"]), ([2], []))
        self.assertEqual(sorted(f.name for f in (ch.dir / "R01").glob("grade_*.json")), ["grade_2.json"])
        self.assertTrue(rec["decision"].startswith("escalate N3 to L2; first errors: N3 x1"), rec["decision"])
        self.assertEqual([b["class"] is not None for b in rec["results"]], [False, True, False, False])
        # the count stays in the engine: no writer request carries it
        self.assertTrue(all("passed" not in json.dumps(b) for b in self.passages()))
        # resumed with one more round: round 1 is neither judged nor graded again
        ch2 = self.chain(recs, self.four_runs, grade="best", rounds=2)
        st2 = ch2.run()
        self.assertEqual(len(st2["rounds"]), 2)
        self.assertEqual(sorted(s for s, _ in self.student.calls), [1201, 1202, 1203, 1204])
        self.assertEqual(sorted(f.name for f in (ch.dir / "R01").glob("grade_*.json")), ["grade_2.json"])
        self.assertEqual(st2["rounds"][1]["graded"], [2])
        # the same runs under "all": every run graded, so N5's two first errors win
        st3 = self.chain(recs, self.four_runs, sub="all", rounds=1).run()
        self.assertEqual(st3["rounds"][0]["graded"], [1, 2, 3, 4])
        self.assertTrue(st3["rounds"][0]["decision"].startswith("escalate N5 to L2; first errors: N5 x2"))

    def test_best_refused_grading_takes_the_next_run(self):
        from Grader.probes import ProbeError
        recs = [record(1, ["N1 established", "N2 wrong here"], passing(2))]
        ch = self.chain(recs, self.four_runs, grade="best", rounds=1)
        real = ch.grade_retry

        def grade_retry(trace, **kw):
            if kw.get("tag") == "T01K2W":
                raise ProbeError("W01: the API rejected the request: BadRequestError: Error code: 400 - "
                                 "{'error': {'message': 'Request blocked.'}}", fatal=True)
            return real(trace, **kw)

        ch.grade_retry = grade_retry
        rec = ch.run()["rounds"][0]
        self.assertEqual((rec["ungraded"], rec["graded"]), ([2], [3]))
        self.assertTrue(rec["decision"].startswith("escalate N2 to L2; first errors: N2 x1"), rec["decision"])

    def test_best_grades_accepted_runs_until_one_reaches_end(self):
        recs = [record(1, ["N1 established", "N2 wrong here"], passing(2))]

        def scenario(user, seed):
            return {1: (["N1 established"], ANSWER_OK),
                    2: (["N1 established", "N2 established", "N3 established", "N5 established"], ANSWER_OK),
                    3: (["N1 established", "N2 wrong here"], passing(9)),
                    4: (["N1 established"], ANSWER_OK)}[seed % 100]

        st = self.chain(recs, scenario, grade="best").run()
        rec = st["rounds"][0]
        self.assertEqual(st["status"], "solved")
        self.assertEqual(rec["graded"], [1, 2])                          # j=1 has no END, j=2 has: j=4 is not read
        self.assertEqual(rec["decision"], "stop: solved (3 of 4 accepted)")
        self.assertEqual([(p["j"], p["tier"]) for p in st["products"]], [(1, "flagged"), (2, "gold"), (4, "ungraded")])

    def test_not_target(self):
        recs = [dict(record(1, ["N1 established"]), accepted=True)]
        st = self.chain(recs, lambda u, s: ([], ANSWER_WA)).run()
        self.assertEqual(st["status"], "not_target")
        self.assertEqual(self.student.calls, [])

    # ---------------------------------------------------------------- baselines with accepted runs (user 2026-12-05)

    def test_baseline_with_accepted_runs_profiles_the_best_failed_run(self):
        recs = [dict(record(1, ["N1 established", "N2 established", "N3 established", "N5 established"],
                            ANSWER_OK), accepted=True),
                record(2, ["N1 established", "N2 wrong here"], passing(5)),
                record(3, ["N1 established", "N2 established", "N3 wrong here"], passing(8)),
                record(4, ["N1 established", "N2 established", "N3 established"], ANSWER_OK)]   # stale record
        # one accepted run: no target under the 0/10 rule
        st = self.chain(recs, self.four_runs, grade="best", rounds=1).run()
        self.assertEqual(st["status"], "not_target")
        ch = self.chain(recs, self.four_runs, sub="ac", grade="best", rounds=1, max_baseline_ac=3)
        st = ch.run()
        self.assertEqual(st["status"], "rounds_done")
        # the recorded AC is not judged again; run 4, accepted when judged again, is left out too; of the failed
        # runs only run 3 (8 tests passed) is graded, never an accepted run
        self.assertEqual(sorted(f.name for f in (ch.dir / "roots").glob("*.json")),
                         ["count_run02.json", "count_run03.json", "count_run04.json", "grade_run03.json"])
        self.assertEqual((st["profile"]["runs"], st["profile"]["accepted_runs"]), ([3], [1, 4]))
        self.assertEqual(st["profile"]["held"], ["N1", "N2"])
        self.assertEqual(st["route"]["missing"], ["N3", "N5"])
        # the same baseline under "all": the failed runs by their records (2, 3 and the stale 4) are graded
        st = self.chain(recs, self.four_runs, sub="all", rounds=1, max_baseline_ac=3).run()
        self.assertEqual((st["profile"]["runs"], st["profile"]["accepted_runs"]), ([2, 3, 4], [1]))

    @staticmethod
    def two_then_four(user, seed):
        """Two accepted runs until a level-2 item is in the hints (j=3 passes 7 tests and fails on N3, j=4 passes
        3 and fails on N5), then all four accepted; j=1 reaches END, j=2 does not."""
        end = ["N1 established", "N2 established", "N3 established", "N5 established"]
        if "passage L2" in user:
            return {1: (end, ANSWER_OK), 2: (["N1 established"], ANSWER_OK), 3: (end, ANSWER_OK),
                    4: (end, ANSWER_OK)}[seed % 100]
        return {1: (end, ANSWER_OK), 2: (["N1 established"], ANSWER_OK),
                3: (["N1 established", "N2 established", "N3 wrong here"], passing(7)),
                4: (["N1 established", "N2 established", "N3 established", "N5 wrong here"], passing(3))}[seed % 100]

    def test_stop_accepts_all_runs(self):
        recs = [record(1, ["N1 established", "N2 wrong here"], passing(2))]
        ch = self.chain(recs, self.two_then_four, grade="best", stop_accepts=4)
        st = ch.run()
        self.assertEqual((st["status"], len(st["rounds"])), ("solved", 2))
        r1, r2 = st["rounds"]
        # round 1: 2 of 4 accepted, the chain goes on; only the failed run that passes the most tests is graded
        self.assertEqual((r1["graded"], r1["ungraded"]), ([3], []))
        self.assertEqual(sorted(f.name for f in (ch.dir / "R01").glob("grade_*.json")), ["grade_3.json"])
        self.assertTrue(r1["decision"].startswith("go on: 2 of 4 accepted, 4 stop the chain; escalate N3 to L2; "
                                                  "first errors: N3 x1"), r1["decision"])
        # round 2: 4 of 4 accepted stops the chain; the accepted runs are graded until one reaches END
        self.assertEqual(r2["graded"], [1])
        self.assertEqual(r2["decision"], "stop: solved (4 of 4 accepted)")
        self.assertEqual([(p["round"], p["tier"]) for p in st["products"]],
                         [(1, "ungraded"), (1, "ungraded"), (2, "gold"), (2, "ungraded"), (2, "ungraded"),
                          (2, "ungraded")])
        self.assertIn("first AC R1, best 4/4 R2", S.status_line(st))
        # the default rule stops at round 1's first accepted runs, and its line has no first-AC part
        st = self.chain(recs, self.two_then_four, sub="one", grade="best").run()
        self.assertEqual(len(st["rounds"]), 1)
        self.assertEqual(st["rounds"][0]["decision"], "stop: solved (2 of 4 accepted)")
        self.assertNotIn("first AC", S.status_line(st))
        with self.assertRaises(ValueError):
            self.chain(recs, self.two_then_four, sub="bad", stop_accepts=5)

    def test_rewind_to_a_lower_stop_accepts(self):
        recs = [record(1, ["N1 established", "N2 wrong here"], passing(2))]
        ch = self.chain(recs, self.two_then_four, grade="best", stop_accepts=4)
        self.assertEqual(len(ch.run()["rounds"]), 2)               # round 1 (2 of 4 accepted) went on
        # 2 of 4 stop the chain (user 2026-12-05): round 1 is decided again from its files
        ch = self.chain(recs, self.two_then_four, grade="best", stop_accepts=2)
        st = ch.load_state()
        note = ch.rewind(st)
        ch.save_state(st)
        self.assertTrue(note.startswith("stop_accepts 4 -> 2: back to R01 (solved after 2 rounds; moved 2 to rewound/"),
                        note)
        self.assertEqual((st["status"], st["rounds"], st["products"], st["pending"]), ("running", [], [], None))
        self.assertEqual(st["settings"]["stop_accepts"], 2)
        dest = ch.dir / st["rewinds"][0]["moved_to"]
        self.assertEqual(st["rewinds"][0]["moved"], ["R02", "R01/grade_3.json"])
        self.assertTrue((dest / "R02" / "hints.json").exists() and (dest / "R01" / "grade_3.json").exists())
        self.assertFalse((ch.dir / "R02").exists())
        st = ch.run()
        self.assertEqual((self.student.calls, len(self.passages())), ([], 0))      # same runs, same hints
        self.assertEqual((st["status"], len(st["rounds"])), ("solved", 1))
        rec = st["rounds"][0]
        self.assertEqual((rec["graded"], rec["decision"]), ([1], "stop: solved (2 of 4 accepted)"))
        self.assertEqual([(p["j"], p["tier"]) for p in st["products"]], [(1, "gold"), (2, "ungraded")])
        self.assertIn("first AC R1, best 2/4 R1", S.status_line(st))
        # a second rewind changes nothing; a higher value is refused
        self.assertIsNone(ch.rewind(ch.load_state()))
        with self.assertRaises(S.L.ChainError):
            self.chain(recs, self.two_then_four, grade="best", stop_accepts=3).rewind(ch.load_state())

    def test_rewind_restores_the_route(self):
        recs = [record(1, ["N1 established", "N2 wrong here"], passing(2))]
        end1 = ["N1 established", "N2 established", "N3 established", "N5 established"]       # route 1
        end2 = ["N1 established", "N2 established", "N4 established", "N5 established"]       # route 2
        off = (["N1 established", "N2 established", "N4 wrong here"], passing(7))   # the failed run graded

        def before(user, seed):
            """Round 1: one AC and a first error off route 1 (switch to route 2); round 2: 2 of 4 accepted, j=3
            fails on N5; round 3 (N5 at level 2): 4 of 4."""
            if "passage L2" in user:
                return end2, ANSWER_OK
            if hint_levels(user, "reform"):
                return {1: (end2, ANSWER_OK), 2: (end2, ANSWER_OK),
                        3: (["N1 established", "N2 established", "N4 established", "N5 wrong here"], passing(7)),
                        4: (["N1 established"], passing(3))}[seed % 100]
            return {1: (end1, ANSWER_OK), 2: (["N1 established"], passing(1)), 3: off,
                    4: (["N1 established"], passing(3))}[seed % 100]

        st = self.chain(recs, before, sub="before", grade="best", stop_accepts=4).run()
        self.assertEqual([sum(b["verdict"] == "AC" for b in r["results"]) for r in st["rounds"]], [1, 2, 4])
        ch = self.chain(recs, before, sub="before", grade="best", stop_accepts=2)
        st = ch.load_state()
        ch.rewind(st)
        ch.save_state(st)
        # the switch decided in round 1 stays; round 1's text states the new value
        self.assertEqual((st["route"]["route"], st["routes_used"]), (2, [1, 2]))
        self.assertTrue(st["rounds"][0]["decision"].startswith("go on: 1 of 4 accepted, 2 stop the chain; switch to "
                                                               "route 2 (from 1)"), st["rounds"][0]["decision"])
        st = ch.run()
        self.assertEqual(self.student.calls, [])
        self.assertEqual([r["decision"][:30] for r in st["rounds"]][1], "stop: solved (2 of 4 accepted)")
        self.assertEqual([(p["round"], p["tier"]) for p in st["products"]], [(1, "ungraded"), (2, "gold"),
                                                                             (2, "ungraded")])

        def at_hit(user, seed):
            """Round 1: 2 of 4 accepted and a first error off route 1 (switch to route 2); round 2: 4 of 4."""
            if hint_levels(user, "reform"):
                return end2, ANSWER_OK
            return {1: (end1, ANSWER_OK), 2: (["N1 established"], ANSWER_OK), 3: off,
                    4: (["N1 established"], passing(3))}[seed % 100]

        st = self.chain(recs, at_hit, sub="at", grade="best", stop_accepts=4).run()
        self.assertEqual((st["route"]["route"], st["routes_used"], len(st["rounds"])), (2, [1, 2], 2))
        ch = self.chain(recs, at_hit, sub="at", grade="best", stop_accepts=2)
        st = ch.load_state()
        ch.rewind(st)
        ch.save_state(st)
        # the switch decided in round 1 itself is undone: round 1 ran on route 1, and stops there
        self.assertEqual(st["route"], {"route": 1, "nodes": ["N1", "N2", "N3", "N5"], "missing": ["N2", "N3", "N5"]})
        self.assertNotIn("routes_used", st)
        st = ch.run()
        self.assertEqual((st["status"], st["rounds"][0]["decision"]), ("solved", "stop: solved (2 of 4 accepted)"))
        self.assertEqual(st["route"]["route"], 1)

    def test_stop_accepts_refused_ac_grading_is_not_graded(self):
        from Grader.probes import ProbeError
        recs = [record(1, ["N1 established", "N2 wrong here"], passing(2))]
        ch = self.chain(recs, lambda u, s: (["N1 established"], ANSWER_OK), grade="best", rounds=1)
        real = ch.grade_retry

        def grade_retry(trace, **kw):
            if kw.get("tag", "").startswith("T01"):
                raise ProbeError("W01: the API rejected the request: BadRequestError: Error code: 400 - "
                                 "{'error': {'message': 'Request blocked.'}}", fatal=True)
            return real(trace, **kw)

        ch.grade_retry = grade_retry
        st = ch.run()
        self.assertEqual(st["rounds"][0]["decision"], "stop: solved (4 of 4 accepted, not graded)")
        self.assertEqual({p["tier"] for p in st["products"]}, {"ungraded"})

    # ------------------------------------------------------------------ step mode (2026-12-19)

    @staticmethod
    def along_the_route(user, seed):
        """Each hint carries the student one node further on route 1 (N1 N2 N3 N5): it fails on the next node."""
        if hint_levels(user, "algo"):
            return ["N1 established", "N2 established", "N3 established", "N5 established"], ANSWER_OK
        if hint_levels(user, "bound"):
            return ["N1 established", "N2 established", "N3 established", "N5 wrong here"], ANSWER_WA
        if hint_levels(user, "property"):
            return ["N1 established", "N2 established", "N3 wrong here"], ANSWER_WA
        return ["N1 established", "N2 wrong here"], ANSWER_WA

    def test_step_round1_first_missing_node_then_the_frontier(self):
        recs = [record(1, ["N1 established", "N2 wrong here"])]
        ch = self.chain(recs, self.along_the_route, mode="step", grade="best")
        st = ch.run()
        self.assertEqual((st["status"], len(st["rounds"])), ("solved", 3))
        self.assertEqual(st["route"]["missing"], ["N2", "N3", "N5"])
        # round 1 states only the first missing node; then each round adds the frontier
        self.assertEqual([r["written"] for r in st["rounds"]], [["N2 L1"], ["N3 L1"], ["N5 L1"]])
        self.assertEqual(sorted(json.loads((ch.dir / "R01" / "hints.json").read_text())["items"]), ["N2"])
        self.assertEqual(st["rounds"][0]["decision"],
                         "add N3 to L1; frontier N3: held in 0 of 1 graded run(s), 2 route node(s) passed")
        self.assertEqual([(r.get("passed"), r.get("frontier")) for r in st["rounds"][:2]],
                         [(["N1", "N2"], "N3"), (["N1", "N2", "N3"], "N5")])
        self.assertEqual(st["products"][0]["items"], {"N2": 1, "N3": 1, "N5": 1})
        self.assertEqual(st["settings"]["mode"], "step")
        self.assertIn(" step route 1 ", S.status_line(st))

    def test_cut_mode_states_every_missing_node(self):
        recs = [record(1, ["N1 established", "N2 wrong here"])]
        st = self.chain(recs, self.along_the_route, mode="cut", grade="best").run()
        self.assertEqual((st["status"], len(st["rounds"])), ("solved", 1))
        self.assertEqual(st["rounds"][0]["written"], ["N2 L1", "N3 L1", "N5 L1"])
        self.assertNotIn("passed", st)

    @staticmethod
    def stuck_past_n2(user, seed):
        """N2 is never taken up and the runs fail later, on N3, until N3 is hinted."""
        if hint_levels(user, "bound"):
            return ["N1 established", "N2 established", "N3 established", "N5 established"], ANSWER_OK
        return ["N1 established", "N3 wrong here"], ANSWER_WA

    def test_step_escalates_the_frontier_then_moves_on(self):
        recs = [record(1, ["N1 established", "N2 wrong here"])]
        st = self.chain(recs, self.stuck_past_n2, mode="step", jump_rounds=0).run()
        self.assertEqual(st["status"], "solved")
        self.assertEqual([r["written"] for r in st["rounds"]],
                         [["N2 L1"], ["N2 L2"], ["N2 L3"], ["N2 L4"], ["N3 L1"]])
        self.assertTrue(st["rounds"][0]["decision"].startswith("escalate N2 to L2; frontier N2: held in 0 of 4"),
                        st["rounds"][0]["decision"])
        # at move_on_level the frontier's item stays: the failed runs stop later, at N3
        self.assertEqual(st["rounds"][3]["decision"],
                         "add N3 to L1; frontier N2 resists at L4 (held in 0 of 4) while 4 of 4 failed graded run(s) "
                         "stop later, at N3: its item stays; the next node most runs lack is N3")
        self.assertEqual(st["products"][0]["items"], {"N2": 4, "N3": 1})

    def test_step_jump(self):
        recs = [record(1, ["N1 established", "N2 wrong here"])]
        st = self.chain(recs, self.stuck_past_n2, mode="step").run()
        self.assertEqual(st["status"], "solved")
        # N3 is committed wrong in every graded run of rounds 1 and 2: it is hinted with the frontier's change
        self.assertEqual([r["written"] for r in st["rounds"]], [["N2 L1"], ["N2 L2"], ["N2 L3", "N3 L1"]])
        self.assertNotIn("jump", st["rounds"][0])
        self.assertEqual(st["rounds"][1]["jump"], "N3")
        self.assertTrue(st["rounds"][1]["decision"].endswith(
            "; jump: add N3 to L1, committed wrong in 4 of 4/4 of 4 graded run(s) of the last 2 rounds"),
            st["rounds"][1]["decision"])

    def test_step_route_switch_adds_one_node(self):
        recs = [record(1, ["N1 established", "N2 wrong here"])]

        def scenario(user, seed):
            if hint_levels(user, "reform"):
                return ["N1 established", "N2 established", "N4 established", "N5 established"], ANSWER_OK
            return ["N1 established", "N2 established", "N4 wrong here"], ANSWER_WA

        st = self.chain(recs, scenario, mode="step").run()
        self.assertEqual(st["status"], "solved")
        self.assertEqual(st["rounds"][0]["decision"],
                         "switch to route 2 (from 1): first errors off the route N4 x4, on it 0; add N4 at L1")
        self.assertEqual(st["rounds"][0]["passed"], ["N1", "N2"])          # N2 passed in round 1, on both routes
        self.assertEqual(st["rounds"][1]["items"], {"N2": 1, "N4": 1})     # cut mode: N5 as well

    def test_a_chain_keeps_its_mode(self):
        recs = [record(1, ["N1 established", "N2 wrong here"])]
        scenario = lambda u, s: (["N1 established", "N2 wrong again"], ANSWER_WA)          # noqa: E731
        ch = self.chain(recs, scenario, mode="cut", rounds=1)
        ch.run()
        with self.assertRaises(S.L.ChainError):
            self.chain(recs, scenario, mode="step", rounds=2).run()
        # a state from before 2026-12-19 has no mode: it ran cut mode
        st = json.loads(ch.state_path().read_text())
        del st["settings"]["mode"]
        ch.state_path().write_text(json.dumps(st))
        with self.assertRaises(S.L.ChainError):
            self.chain(recs, scenario, mode="step", rounds=2).run()
        self.assertEqual(len(self.chain(recs, scenario, mode="cut", rounds=2).run()["rounds"]), 2)

    def test_step_rewind_restores_the_passed_prefix(self):
        recs = [record(1, ["N1 established", "N2 wrong here"], passing(2))]
        end = ["N1 established", "N2 established", "N3 established", "N5 established"]

        def scenario(user, seed):
            """Accepted runs: 1 in round 1, 2 in round 2, 4 in round 3; the failed runs stop at N3."""
            r, j = (seed - 1000) // 100, seed % 100
            if j <= {1: 1, 2: 2}.get(r, 4):
                return end, ANSWER_OK
            return ["N1 established", "N2 established", "N3 wrong here"], passing(5)

        st = self.chain(recs, scenario, mode="step", grade="best", stop_accepts=4).run()
        self.assertEqual([sum(b["verdict"] == "AC" for b in r["results"]) for r in st["rounds"]], [1, 2, 4])
        self.assertEqual(st["rounds"][0]["passed"], ["N1", "N2"])
        ch = self.chain(recs, scenario, mode="step", grade="best", stop_accepts=2)
        st = ch.load_state()
        ch.rewind(st)
        ch.save_state(st)
        # back to round 2: the passed prefix is round 1's
        self.assertEqual((len(st["rounds"]), st["passed"]), (1, ["N1", "N2"]))
        st = ch.run()
        self.assertEqual(self.student.calls, [])
        self.assertEqual((st["status"], st["rounds"][1]["decision"]), ("solved", "stop: solved (2 of 4 accepted)"))


if __name__ == "__main__":
    unittest.main()
