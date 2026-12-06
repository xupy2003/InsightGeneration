"""Offline test of the grader validation (Grader/validate.py): fake Student records, the toy graph and the fake
teacher of test_grader. No API calls.

    cd Engine && python3 -m unittest discover -s Grader/tests -t .
"""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from Grader import params as Pm, rg, validate as V
from Grader.tests.test_grader import GRAPH, SMALL, STATEMENT, FakeClient, filler, paragraphs

ANSWER = "FINAL answer.\n```cpp\nint main(){}\n```\n"


def write_runs(root: Path, student: str, problem: str, parts: list[str], accepted: set[int]) -> None:
    d = root / student / "baseline" / problem.replace("/", "_")
    d.mkdir(parents=True)
    for run in range(1, 11):
        reasoning = paragraphs(*parts, seed=run) + filler(2500, run + 50) + "\n\n"
        rec = {"run": run, "problem": problem, "model": student, "status": "answered", "reasoning": reasoning,
               "answer": ANSWER, "code": "int main(){}", "accepted": run in accepted}
        (d / f"run{run:02d}.json").write_text(json.dumps(rec))


def fake_graph(problem, accepted_only=True):
    if "nograph" in problem:
        raise rg.GraphNotAccepted(f"{problem}: no graph.json")
    return dict(GRAPH, problem=problem, version="v-test")


class ValidateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root, runs = Path(tmp.name) / "Student", Path(tmp.name) / "runs"
        for student in V.STUDENTS:
            write_runs(root, student, "2099/A-solved", ["N1 established", "N2 established", "N3 established",
                                                         "N5 established"], accepted={3, 7})
            write_runs(root, student, "2099/B-target", ["N1 established", "N2 wrong here"], accepted=set())
            write_runs(root, student, "2099/C-nograph", ["N1 established"], accepted=set())
        patches = [mock.patch.multiple(Pm, **SMALL),
                   mock.patch.multiple(V, STUDENT_RUNS=root, RUNS=runs, VAL=runs / "validation", N_AC=1, N_FAIL=2,
                                       N_FULL=1, N_SAVE=1),
                   mock.patch.object(rg, "load_graph", fake_graph),
                   mock.patch.object(rg, "statement", lambda problem: STATEMENT)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.runs = runs

    def test_sample_grade_report(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(V.main(["sample"]), 0)
        sample = json.loads((self.runs / "validation" / "sample.json").read_text())
        for student in V.STUDENTS:
            mine = [e for e in sample if e["student"] == student]
            self.assertEqual([(e["set"], e["slug"], e["full"]) for e in mine],
                             [("ac", "2099_A-solved", False), ("fail", "2099_B-target", True)])
            self.assertIn(mine[0]["run"], (3, 7))                    # an accepted run of the problem
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(V.main(["sample"]), 1)                   # never redrawn

        client = FakeClient()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(V.main(["grade", "--jobs", "2"], client=client), 0)
        made = len(client.calls)
        self.assertTrue(made > 0)
        for e in sample:
            self.assertTrue(V.result_path(e, "early").exists())
            self.assertEqual(V.result_path(e, "full").exists(), e["full"])
        early = json.loads(V.result_path(sample[1], "early").read_text())
        self.assertEqual(early["tag"], f"R{sample[1]['run']:02d}W")       # the engine's root grading
        self.assertEqual(early["graph_version"], "v-test")
        self.assertTrue((self.runs / "probe_cache").is_dir())               # the cache the engine shares
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(V.main(["grade"], client=client), 0)
        self.assertEqual(len(client.calls), made)                    # a graded trace is not graded again

        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(V.main(["report"]), 0)
        rep = (self.runs / "validation" / "report.md").read_text()
        self.assertEqual(rep.count("soundness 1/1"), 2)
        self.assertEqual(rep.count("discrimination 1/1"), 2)
        self.assertIn("First stop agrees on 2/2; the early committed node is committed in the full read on 2/2; "
                      "END agrees on 2/2.", rep)
        sp = (self.runs / "validation" / "savepoints.md").read_text()
        self.assertEqual(sp.count("\n## "), 2)                             # one save point per student
        self.assertEqual(sp.count("```\n"), 4)


    def test_other_teacher_and_compare(self):
        client = FakeClient()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(V.main(["sample"]), 0)
            self.assertEqual(V.main(["grade"], client=client), 0)
            made = len(client.calls)
            seq = self.runs / "validation_seq"                         # from the probe cache only: no request
            self.assertEqual(V.main(["grade", "--out", str(seq), "--offline"], client=client), 0)
            self.assertEqual(len(client.calls), made)
            self.assertEqual(V.main(["compare", "--out", str(seq)]), 0)
        text = (seq / "compare.md").read_text()
        self.assertIn("| qwen | fail | 1 | 1 / 1 | 1 | 1 | 1 | 1 | 1 | 1 |", text)
        self.assertIn("None.", text)
        sample = json.loads((self.runs / "validation" / "sample.json").read_text())
        mini = self.runs / "validation_mini"                           # another model, one role overridden
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(V.main(["grade", "--out", str(mini), "--model", "mini", "--role-model", "confirm=big"],
                                    client=client), 0)
        new = client.models[made:]
        self.assertEqual({m for n, m in new if n == "submit_states"}, {"mini"})
        self.assertEqual({m for n, m in new if n == "submit_adjudication"}, {"big"})
        self.assertTrue(all(V.result_path(e, "early", mini).exists() for e in sample))
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                V.main(["grade", "--role-model", "confirm"])

if __name__ == "__main__":
    unittest.main()
