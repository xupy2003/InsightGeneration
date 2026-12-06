"""Offline checks of the grader with a fake API (no network, no archive):

    cd Engine && python3 -m unittest discover -s Grader/tests -t . -v

The fake answers from markers in the student's text: "N2 wrong" (a node state; the last marker of a node in a
window is its state, the first its first passage), "slip" in a wrong passage's context (the confirmer clears
it), "SLOW(N3)" (a too-slow method), "OFFG" (an off-graph wrong claim), "GIVE UP" (a stall), "KEEP" in the final
answer (the claim is kept), "FROM(N1)" around an error (the cause probe names N1 as its source).
Inserted units are skipped, as the real probe is told to.
"""
import json
import random
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from Grader import checks, cot, fold, grade as G, params as Pm, probes as P
from Grader.cot import Insert, Trace

GRAPH = {
    "problem": "2099/Z-toy", "title": "Toy",
    "nodes": [{"id": "N1", "name": "model", "kind": "modeling", "statement": "s1", "accept": "a1", "routes": [[]]},
              {"id": "N2", "name": "property", "kind": "key_property", "statement": "s2", "accept": "a2", "routes": [["N1"]]},
              {"id": "N3", "name": "bound", "kind": "key_property", "statement": "s3", "accept": "a3", "routes": [["N1"]]},
              {"id": "N4", "name": "reform", "kind": "reformulation", "statement": "s4", "accept": "a4", "routes": [["N2"]]},
              {"id": "N5", "name": "algo", "kind": "algorithm", "statement": "s5", "accept": "a5",
               "routes": [["N2", "N3"], ["N4"]]}],
    "end": {"statement": "", "routes": [["N1", "N2", "N3", "N5"], ["N1", "N2", "N4", "N5"]], "keys": ["N5", "N5"]},
    "hazards": [{"id": "H1", "statement": "overflow", "check": "64-bit"}],
    "exploration": {"considered": ["Brute force over all orders is exponential."]},
}
NIDS = [n["id"] for n in GRAPH["nodes"]]
STATEMENT = "Toy statement. 1 <= n <= 100000. 1 second(s) CPU time."
MARK = re.compile(r"\b(N\d+) (established|wrong|working)\b")


def filler(chars: int, seed: int) -> str:
    """Prose that neither compresses like a loop nor contains a marker."""
    rnd = random.Random(seed)
    words, size = [], 0
    while size < chars:
        w = "".join(rnd.choices("abcdefghijklmnopqrstuvwxyz", k=rnd.randint(3, 9)))
        words.append(w)
        size += len(w) + 1
    return " ".join(words)[:chars]


def paragraphs(*parts, seed=0, pad=500) -> str:
    """Paragraphs separated by blank lines, each marker part padded by filler on both sides."""
    out = []
    for k, p in enumerate(parts):
        out.append(f"{filler(pad, seed * 100 + k)} {p} {filler(pad, seed * 100 + 50 + k)}")
    return "\n\n".join(out) + "\n\n"


def make_trace(parts, answer="FINAL answer.\n```cpp\nint main(){}\n```\n", accepted=False, seed=0, **kw) -> Trace:
    reasoning = paragraphs(*parts, seed=seed) + filler(2500, seed + 7) + "\n\n"
    return Trace(text=reasoning + answer, answer_start=len(reasoning), accepted=accepted,
                 code="int main(){}", label=f"toy{seed}", **kw)


class FakeClient:
    def __init__(self):
        self.responses = self
        self.calls = []
        self.models = []
        self.speed_bodies = []
        self.cause_bodies = []

    def create(self, **kw):
        message = kw["input"][0]["content"]
        name = kw["tools"][0]["name"]
        body, _ = json.JSONDecoder().raw_decode(message, message.index("{"))
        self.calls.append((name, kw.get("reasoning", {}).get("effort")))
        self.models.append((name, kw["model"]))
        if name == "submit_states":
            result = self.window(body)
        elif name == "submit_adjudication":
            trail = body["trail"]
            wrong = [r for r in trail if r["state"] == "wrong"]
            est = [r for r in trail if r["state"] == "established"]
            if any("slip" in (r.get("context") or "") for r in wrong):
                result = {"final": "established" if est else "working", "basis": (est or trail)[0]["where"],
                          "slips": [{"where": r["where"], "why": "Corrected later."} for r in wrong],
                          "reason": "Self-correction."}
            else:
                result = {"final": "wrong", "basis": wrong[-1]["where"], "slips": [], "reason": "It stands."}
        elif name == "submit_speed":
            self.speed_bodies.append(body)
            code = body["program"]["code"]
            result = {"spots": [{"quote": "for(slow)", "step": "The scan over all pairs.",
                                 "reason": "It runs n^2 = 10^10 times at n = 100000.",
                                 "fix": "Keep a running minimum instead of rescanning.", "kind": "constant"}]
                      if "for(slow)" in code else []}
        elif name == "submit_causes":
            self.cause_bodies.append(body)
            held = {e["id"] for e in body["established"]}
            rows = []
            for e in body["errors"]:
                m = re.search(r"FROM\((N\d+)\)", e["passage"]["context"] or "")
                src = m.group(1) if m and m.group(1) in held else "none"
                rows.append({"error_id": e["id"], "source": src, "reason": "It reuses that rule." if m else "New."})
            result = {"errors": rows}
        elif name == "submit_confirmation":
            ans = body["end_of_output"]["answer"]
            result = ({"verdict": "kept", "basis": "KEEP", "reason": "The program uses it."} if "KEEP" in ans
                      else {"verdict": "dropped", "basis": "FINAL", "reason": "The final answer does not use it."})
        else:
            code = body["program"]["code"]
            result = {"nodes": [{"node_id": n, "status": "holds" if f"// {n}" in code else "not_needed",
                                 "quote": f"// {n}" if f"// {n}" in code else "", "reason": "r"} for n in NIDS],
                      "hazards": [{"hazard_id": "H1", "status": "tripped" if "int32" in code else "ok",
                                   "quote": "int32" if "int32" in code else "", "reason": "r"}]}
        return SimpleNamespace(status="completed", id="resp",
                               output=[SimpleNamespace(type="function_call", arguments=json.dumps(result))],
                               usage=SimpleNamespace(input_tokens=1000, output_tokens=100,
                                                     input_tokens_details=None, output_tokens_details=None))

    @staticmethod
    def window(body):
        units = [u for u in body["window"]["units"] if u["kind"] != "inserted"]
        first, last = {}, {}
        for u in units:
            for m in MARK.finditer(u["text"]):
                nid, state = m.group(1), m.group(2)
                first.setdefault(nid, (u["id"], m.group(0)))
                last[nid] = (u["id"], m.group(0), state)
        rows = []
        bad_first = any("BADFIRST" in u["text"] for u in units)    # the reader never copies a first passage right
        for nid in NIDS:
            if nid in last:
                uid, quote, state = last[nid]
                rows.append({"node_id": nid, "state": state, "unit_id": uid, "quote": quote,
                             "first_unit_id": first[nid][0],
                             "first_quote": "Let " + first[nid][1] if bad_first else first[nid][1],
                             "solver_claim": f"belief about {nid}"})
            else:
                rows.append({"node_id": nid, "state": "absent", "unit_id": None, "quote": None,
                             "first_unit_id": None, "first_quote": None, "solver_claim": None})
        slow, stalls, offg = [], [], []
        for u in units:
            if "OFFG" in u["text"]:
                offg.append({"claim": "A claim no node covers.", "unit_id": u["id"], "quote": "OFFG", "wrong": True})
            for m in re.finditer(r"SLOW\((N\d+|-)\)", u["text"]):
                slow.append({"node_id": None if m.group(1) == "-" else m.group(1), "unit_id": u["id"],
                             "quote": m.group(0), "method": "Enumerate everything, exponential."})
            if "GIVE UP" in u["text"]:
                stalls.append({"kind": "gave_up", "unit_id": u["id"], "quote": "GIVE UP"})
        return {"focus": "Working.", "nodes": rows, "off_graph": offg, "too_slow": slow, "stalls": stalls}


SMALL = {"UNIT_CHARS": 1200, "WINDOW_CHARS": 2400}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.multiple(Pm, **SMALL)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = FakeClient()
        self.prober = P.Prober(Path(self.tmp.name), client=self.client)

    def grade(self, trace, **kw):
        return G.grade(trace, GRAPH, STATEMENT, self.prober, **kw)

    def names(self):
        return [c[0] for c in self.client.calls]


class TextTests(Base):
    def test_units_respect_boundaries_and_locate(self):
        t = make_trace(["N1 established", "N2 wrong"])
        a = t.text.index("N2 wrong") - 50
        ins = "Here is a key insight that can help you solve this problem: N2 established, as follows.\n\n"
        t2 = Trace(text=t.text[:a] + ins + t.text[a:], answer_start=t.answer_start + len(ins),
                   inserts=[Insert(a, a + len(ins), node="N2", level=1, id="I1")])
        us = cot.units(t2)
        for u in us:
            self.assertLessEqual(len(u["text"]), Pm.UNIT_CHARS)
            self.assertEqual(u["text"], t2.text[u["start"]:u["end"]])
            kinds = {t2.kind_at(p) for p in (u["start"], u["end"] - 1)}
            self.assertEqual(kinds, {u["kind"]})
        self.assertEqual([u["kind"] for u in us].count("inserted"), 1)
        wins = cot.windows(t2)
        self.assertTrue(all(w["chars"] <= Pm.WINDOW_CHARS for w in wins))
        self.assertTrue(all(w["units"][0]["id"] == "U1" for w in wins))
        w = next(w for w in wins if any("N1 established" in u["text"] for u in w["units"]))
        uid = next(u["id"] for u in w["units"] if "N1 established" in u["text"])
        pos = cot.locate(w, uid, "N1 established")
        self.assertEqual(t2.text[pos:pos + 14], "N1 established")

    def test_breaks(self):
        body = (filler(300, 1) + "\n\n" + "```cpp\nint x;\n\nint y;\n```\n\n" + filler(300, 2) + "\n\n"
                + "```\ncode\n```\n" + filler(3000, 3) + "\n\n")
        t = Trace(text=body + "answer", answer_start=len(body))
        bs = cot.breaks(t)
        inside = body.index("int x;")
        self.assertNotIn(body.index("int y;"), bs)               # inside a code block
        self.assertNotIn(body.index("```\ncode"), bs)            # right before a code block
        self.assertIn(body.index(filler(300, 2)), bs)
        self.assertTrue(all(b <= t.answer_start - Pm.MIN_TAIL_CHARS for b in bs))
        self.assertGreater(len(bs), 0)
        self.assertNotIn(inside, bs)

    def test_breaks_at_sentence_ends(self):
        body = ("Intro line one.\n- item a: value\n- item b ends here.\n  continued without a stop\n"
                "Next sentence?\n$x$ formula\n" + filler(3000, 8) + "\n\n")
        t = Trace(text=body + "answer", answer_start=len(body))
        got = {body[p:p + 12] for p in cot.breaks(t)}
        self.assertEqual(got, {"- item a: va", "  continued ", "$x$ formula\n"})

    def test_breaks_and_inserts(self):
        t = make_trace(["N1 established", "N2 working", "N3 working"])
        bs = cot.breaks(t)
        a = bs[1]
        ins = "Inserted guidance.\n\nMore guidance.\n\n"
        t2 = Trace(text=t.text[:a] + ins + t.text[a:], answer_start=t.answer_start + len(ins),
                   inserts=[Insert(a, a + len(ins), node="N2", id="I1")])
        b2 = cot.breaks(t2)
        self.assertIn(a, b2)                                     # the cut the insertion was put at
        self.assertNotIn(a + ins.index("More"), b2)              # inside the insertion
        self.assertNotIn(a + len(ins), b2)                       # right after it

    def test_local_checks(self):
        loop = "    Wait, `map_grid` access in `dr`.\n    Safe.\n\n" * 600
        body = filler(20000, 4) + "\n\n" + loop + filler(3000, 5) + "\n\n"
        t = Trace(text=body + "ans", answer_start=len(body))
        ev = checks.loops(t)
        self.assertEqual(len(ev), 1)
        self.assertLessEqual(abs(ev[0]["pos"] - 20002), Pm.LOOP_STEP)
        self.assertEqual(checks.loops(make_trace(["N1 established"])), [])
        head = "Here is a key insight that can help you solve this problem: x."
        b = filler(500, 6) + "\n\n" + head + "\n\n" + filler(500, 7) + " here is a KEY insight   that can help you solve this problem\n\n"
        t = Trace(text=b, answer_start=len(b), inserts=[Insert(502, 502 + len(head), id="I1")])
        ev = checks.own_header(t)
        self.assertEqual(len(ev), 1)
        self.assertGreater(ev[0]["pos"], 502 + len(head))         # the inserted one does not count
        t = Trace(text="x" * 300000, answer_start=300000, prompt_tokens=1000, output_tokens=100000)
        self.assertEqual(checks.context_full(t), [])
        t = Trace(text="x" * 300000, answer_start=300000, prompt_tokens=1000, output_tokens=249000)
        ev = checks.context_full(t)
        self.assertEqual(ev[0]["pos"], int(199000 * 300000 / 249000))

    def test_requires_and_strict_passes(self):
        self.assertTrue(fold.requires(GRAPH, "N5", "N2"))
        self.assertTrue(fold.requires(GRAPH, "N4", "N2"))
        self.assertFalse(fold.requires(GRAPH, "N5", "N3"))
        table = {n: {"held": False, "committed": False, "intervals": []} for n in NIDS}
        # strict (2026-12-04): a held node that needs f no longer passes it; f itself must be held
        self.assertFalse(fold.passes(GRAPH, table, "N2", held={"N4"}))
        self.assertTrue(fold.passes(GRAPH, table, "N2", held={"N2", "N4"}))
        table["N2"]["committed"] = True
        self.assertFalse(fold.passes(GRAPH, table, "N2", held={"N2"}))

    def test_next_step(self):
        def table(**intervals):
            return {n: {"intervals": intervals.get(n, [])} for n in NIDS}
        # N2 held last: its next steps are N4 (derivable now) and N5 (needs N3 too); the derivable one first
        self.assertEqual(fold.next_step(GRAPH, table(N1=[[10, None]], N2=[[50, None]]), 100), ("N4", "N2"))
        # N3 held last, N2 not: N5 is its only next step, though it cannot be derived yet
        self.assertEqual(fold.next_step(GRAPH, table(N1=[[10, None]], N3=[[60, None]]), 100), ("N5", "N3"))
        # N5 has no next step: the node held before it is the anchor
        self.assertEqual(fold.next_step(GRAPH, table(N1=[[10, None]], N2=[[20, None]], N5=[[60, None]]), 100),
                         ("N4", "N2"))
        # N2's interval closed before the position; nothing held: the frontier, as before
        self.assertEqual(fold.next_step(GRAPH, table(N1=[[10, None]], N2=[[50, 80]]), 100), ("N2", "N1"))
        self.assertEqual(fold.next_step(GRAPH, table(), 100), ("N1", None))

    def test_window_checker(self):
        t = Trace(text="A N1 established here.\n\nInserted N2 established.\n\n", answer_start=48,
                  inserts=[Insert(24, 48, node="N2", id="I1")])
        w = cot.windows(t)[0]
        ans = FakeClient.window(P.window_payload(GRAPH, STATEMENT, t, w))
        self.assertEqual(P.check_window(ans, w, NIDS), [])
        n2 = next(r for r in ans["nodes"] if r["node_id"] == "N2")
        self.assertEqual(n2["state"], "absent")                  # inserted text is not the student's
        bad = json.loads(json.dumps(ans))
        bad["nodes"][1] = {"node_id": "N2", "state": "established", "unit_id": "U2", "quote": "N2 established",
                           "first_unit_id": "U2", "first_quote": "N2 established", "solver_claim": "c"}
        self.assertTrue(any("inserted text" in e for e in P.check_window(bad, w, NIDS)))
        bad = dict(ans, too_slow=[{"node_id": "N9", "unit_id": "U1", "quote": "not there", "method": "m"}])
        self.assertTrue(P.check_window(bad, w, NIDS))
        fixed = P.salvage_window(bad, w, NIDS)
        self.assertEqual(fixed["too_slow"], [])
        bad["nodes"] = bad["nodes"][1:]
        self.assertIsNone(P.salvage_window(bad, w, NIDS))
        # a first passage that is not copied exactly is dropped; the row's state and quote stand
        bad = json.loads(json.dumps(ans))
        bad["nodes"][0]["first_quote"] = "Let N1 established"
        self.assertTrue(any(e.startswith("N1 first_quote") for e in P.check_window(bad, w, NIDS)))
        fixed = P.salvage_window(bad, w, NIDS)
        self.assertEqual((fixed["nodes"][0]["first_quote"], fixed["nodes"][0]["quote"]), (None, "N1 established"))
        self.assertEqual(fixed["first_dropped"], ["N1"])
        rows, _ = fold.rows_of(w, fixed, "W01")
        self.assertEqual(rows[0]["first"], rows[0]["pos"])
        bad["nodes"][0]["quote"] = "not there"                   # a failing state quote is never salvaged
        self.assertIsNone(P.salvage_window(bad, w, NIDS))

    def test_confirm_salvage(self):
        # Gemma 2011/G run02 and run10 (pilot, 2026-12-04): one window, its passage judged wrong, none established
        trail = [{"where": "R02W01", "state": "wrong"}, {"where": "R02W02", "state": "working"}]
        slip = [{"where": "R02W01", "why": "The final program corrects it."}]
        est = {"final": "established", "basis": "R02W01", "slips": slip, "reason": "r"}
        self.assertTrue(P.check_confirm(est, trail))
        fixed = P.salvage_confirm(est, trail)                     # no standing error, nothing to point to
        self.assertEqual((fixed["final"], fixed["basis"], fixed["salvaged"]), ("working", "R02W01", True))  # its basis fits
        self.assertEqual(P.check_confirm(fixed, trail), [])
        long = dict(est, final="working", basis="R02W02", reason="word " * 100)
        self.assertEqual(P.check_confirm(long, trail), ["reason must be one sentence of at most 300 characters"])
        self.assertLessEqual(len(P.salvage_confirm(long, trail)["reason"]), Pm.CLAIM_CHARS)
        wrong = {"final": "wrong", "basis": "the final program", "slips": [], "reason": "r"}
        self.assertEqual(P.salvage_confirm(wrong, trail)["basis"], "R02W01")
        self.assertIsNone(P.salvage_confirm(dict(wrong, slips=slip), trail))      # wrong, yet every wrong is a slip
        self.assertIsNone(P.salvage_confirm(dict(est, slips=[]), trail))         # not wrong, yet one stands
        trail.append({"where": "R02W03", "state": "established"})
        self.assertEqual(P.salvage_confirm(est, trail)["final"], "established")
        self.assertEqual(P.salvage_confirm(est, trail)["basis"], "R02W03")

    def test_quota_is_waited_out(self):
        class Quota(Exception):
            code = "insufficient_quota"

        class Client:
            def __init__(self, fails):
                self.fails, self.calls = fails, 0
                self.responses = self

            def create(self, **kw):
                self.calls += 1
                if self.calls <= self.fails:
                    raise Quota("insufficient_quota")
                return "ok"

        events = []
        with mock.patch.object(P.A.time, "sleep") as sleep:
            self.assertEqual(P.A.create(Client(2), None, events.append, model="m"), "ok")
            self.assertEqual(sleep.call_count, 2)
            self.assertEqual([e["error"] for e in events], ["insufficient_quota"] * 2)
            cl = Client(99)
            with self.assertRaises(P.A.ApiError) as err:
                P.A.create(cl, None, None, model="m")
            self.assertTrue(err.exception.fatal)
            self.assertEqual(cl.calls, P.A.C.QUOTA_RETRIES + 1)


class GradeTests(Base):
    def test_committed_error_stops_reading(self):
        t = make_trace(["N1 established", "N2 wrong", "N3 established", "N5 established"])
        r = self.grade(t)
        self.assertEqual(r["stopped"]["reason"], "D")
        self.assertLess(r["windows_new"], r["windows_available"])
        self.assertEqual(self.names().count("submit_adjudication"), 1)
        self.assertEqual(r["committed"], ["N2"])
        self.assertEqual(r["held"], ["N1"])
        self.assertEqual(r["first_stop"]["kind"], "node_wrong")
        self.assertEqual(r["first_stop"]["pos"], t.text.index("N2 wrong"))
        self.assertEqual(r["class"], "noEND+fail/D:node_wrong:N2")
        cut = r["cut"]
        self.assertTrue(t.text.index("N1 established") < cut["pos"] < t.text.index("N2 wrong"))
        self.assertEqual((cut["held"], cut["frontier"], cut["progress"]), (["N1"], "N2", 1))
        self.assertEqual(set(r["cost"]), {"window", "confirm", "total"})
        efforts = {n: e for n, e in self.client.calls}
        self.assertEqual(efforts, {"submit_states": "medium", "submit_adjudication": "high"})

    def test_self_correction_reads_on(self):
        t = make_trace(["N1 established", "N2 wrong, a slip", "N2 established", "N3 established"], seed=1)
        r = self.grade(t)
        self.assertIsNone(r["stopped"])
        self.assertEqual(r["windows_new"], r["windows_available"])
        self.assertEqual(r["committed"], [])
        self.assertEqual(r["held"], ["N1", "N2", "N3"])
        self.assertTrue(r["confirmations"]["N2"].get("cleared"))
        self.assertTrue(all(c["slip"] for c in r["nodes"]["N2"]["claims"]))
        self.assertEqual(r["nodes"]["N2"]["first_wrong"], t.text.index("N2 wrong"))
        self.assertEqual([sp["nodes"] for sp in r["save_points"]], [["N1"], ["N2"], ["N3"]])
        # the cut: the wrong idea about N2 lies before N2's save point, but N2 is held there, so it qualifies
        self.assertEqual(r["cut"]["held"], ["N1", "N2", "N3"])
        self.assertEqual(r["cut"]["frontier"], "N5")

    def test_accepted_trace_is_read_whole(self):
        t = make_trace(["N1 established", "N2 wrong", "N2 established", "N3 established", "N5 established"],
                       accepted=True, seed=2)
        r = self.grade(t)
        self.assertTrue(r["full"])
        self.assertIsNone(r["stopped"])
        self.assertEqual(r["windows_new"], r["windows_available"])
        self.assertEqual(r["nodes"]["N2"]["final"], "established")   # the last state; no review needed
        self.assertNotIn("submit_adjudication", self.names())
        self.assertTrue(r["reached_end"])
        self.assertEqual(r["class"], "END+AC")

    def test_accepted_trace_review_of_nodes_left_wrong(self):
        t = make_trace(["N1 established", "N2 established", "N3 established", "N5 established", "N3 wrong"],
                       accepted=True, seed=3)
        r = self.grade(t)
        self.assertEqual(self.names().count("submit_adjudication"), 1)
        self.assertEqual(r["committed"], ["N3"])
        # N3 is on route 1 only; route 2 (N1 N2 N4 N5) is reached: its key N5 is held and skipping N4 is fine
        self.assertEqual([e["reached"] for e in r["end_routes"]], [False, True])
        self.assertEqual(r["class"], "END+AC")

    def test_too_slow_kept_and_dropped(self):
        t = make_trace(["N1 established", "SLOW(N3) enumerate", "N3 established"], seed=4,
                       answer="KEEP FINAL\n```cpp\nint main(){}\n```\n")
        r = self.grade(t)
        self.assertEqual(r["first_stop"]["kind"], "too_slow")
        self.assertEqual(r["first_stop"]["node"], "N3")
        self.assertEqual(r["stopped"]["reason"], "D")
        self.assertEqual(self.client.calls[-1], ("submit_confirmation", "high"))
        t = make_trace(["N1 established", "SLOW(-) enumerate", "N3 established"], seed=5)
        r = self.grade(t)
        self.assertIsNone(r["stopped"])
        self.assertEqual(r["held"], ["N1", "N3"])
        # a dropped too-slow plan with no node still blocks later cuts (it is a plan about the frontier)
        self.assertLess(r["cut"]["pos"], t.text.index("SLOW(-)"))

    def test_off_graph_next_step(self):
        # a whole trace: the next step after the node held last before the claim (N2 -> N4), not the frontier N3
        t = make_trace(["N1 established", "N2 established", "OFFG claim"], seed=14,
                       answer="KEEP FINAL\n```cpp\nint main(){}\n```\n")
        r = self.grade(t)
        stop = r["first_stop"]
        self.assertEqual((stop["kind"], stop["node"], stop["anchor"], stop["quote"]), ("off_graph", "N4", "N2", "OFFG"))
        self.assertEqual(r["class"], "noEND+fail/D:off_graph:N4")
        self.assertLess(r["cut"]["pos"], t.text.index("OFFG"))
        # a continuation: the anchor is the node held last at its save point (N1), so the K continuations of a step
        # vote for one node; N3, established in this continuation only, does not count
        root = make_trace(["N1 established", "N2 working"], seed=15)
        r0 = self.grade(root, tag="R")
        x = r0["cut"]["pos"]
        cont = paragraphs("N3 established", "OFFG claim", seed=16) + filler(2500, 97) + "\n\n"
        answer = "KEEP FINAL\n```cpp\nint main(){}\n```\n"
        c = Trace(text=root.text[:x] + cont + answer, answer_start=x + len(cont), gen_start=x, accepted=False,
                  label="cont")
        r1 = self.grade(c, tag="C", start=x, carried=G.carry(r0, x))
        self.assertEqual((r1["first_stop"]["node"], r1["first_stop"]["anchor"]), ("N2", "N1"))

    def test_stall_stops_without_confirmation(self):
        t = make_trace(["N1 established", "GIVE UP and print zero", "N2 established"], seed=6)
        r = self.grade(t)
        self.assertEqual(r["stopped"]["reason"], "S")
        self.assertEqual(r["first_stop"]["kind"], "gave_up")
        self.assertNotIn("submit_adjudication", self.names())
        self.assertEqual(r["class"], "noEND+fail/S:gave_up")

    def test_local_stop(self):
        loop = "    Wait, `map_grid` access in `dr`.\n    Safe.\n\n" * 300
        t = make_trace(["N1 established", "N2 working", loop, "N2 established"], seed=7)
        r = self.grade(t)
        self.assertEqual(r["stopped"]["reason"], "S:loop")
        self.assertEqual(r["local_events"][0]["kind"], "loop")
        self.assertNotIn("N2", r["held"])

    def test_continuation_from_cut_with_insertion(self):
        root = make_trace(["N1 established", "N2 working", "N2 wrong"], seed=8)
        r0 = self.grade(root, tag="R")
        x = r0["cut"]["pos"]
        self.assertEqual(r0["cut"]["held"], ["N1"])
        ins = "Key point: N2 established holds because of the structure.\n\n"
        cont = (paragraphs("N2 established", "N3 established", "N5 established", seed=9)
                + filler(2500, 99) + "\n\n")
        text = root.text[:x] + ins + cont
        answer = "FINAL\n```cpp\nint main(){}\n```\n"
        t = Trace(text=text + answer, answer_start=len(text), inserts=[Insert(x, x + len(ins), node="N2", level=1, id="I1")],
                  gen_start=x + len(ins), accepted=False, label="cont")
        calls_before = len(self.client.calls)
        r1 = self.grade(t, tag="C1", start=x, carried=G.carry(r0, x))
        new_windows = [w for w in r1["windows"] if w["where"].startswith("C1")]
        self.assertEqual(len(new_windows), r1["windows_new"])
        self.assertTrue(all(w["start"] >= x for w in new_windows))
        self.assertEqual(r1["held"], ["N1", "N2", "N3", "N5"])
        self.assertTrue(r1["reached_end"])
        self.assertGreater(r1["cut"]["pos"], x)
        self.assertEqual(len(self.client.calls) - calls_before, r1["windows_new"])   # no confirmation needed
        self.assertTrue(fold.passes(GRAPH, r1["nodes"], "N2"))
        # the inserted text alone does not establish N2
        t2 = Trace(text=root.text[:x] + ins + paragraphs("nothing here", seed=10) + filler(2500, 98) + "\n\n" + answer,
                   answer_start=len(root.text[:x] + ins + paragraphs("nothing here", seed=10) + filler(2500, 98) + "\n\n"),
                   inserts=[Insert(x, x + len(ins), node="N2", level=1, id="I1")], accepted=False, label="cont2")
        r2 = self.grade(t2, tag="C2", start=x, carried=G.carry(r0, x))
        self.assertNotIn("N2", r2["held"])
        self.assertFalse(fold.passes(GRAPH, r2["nodes"], "N2"))

    def test_inserted_nodes_and_end(self):
        t = make_trace(["N1 established", "N2 established", "N3 established", "N5 established"], seed=11)
        a = t.text.index("N2 established") - 20
        t = Trace(text=t.text, answer_start=t.answer_start, inserts=[Insert(a - 10, a, node="N5", id="I1")],
                  accepted=False, label="x")
        r = self.grade(t)
        self.assertTrue(r["reached_end"])
        s = fold.summarize(t, GRAPH, r["rows"], r["items"], r["windows"], r["confirmations"], r["claims"],
                           r["local_events"], inserted_count_toward_end=False)
        self.assertFalse(s["reached_end"])

    def test_salvaged_first_passage(self):
        t = make_trace(["BADFIRST N1 established", "N2 established"], accepted=False)
        prober = P.Prober(Path(self.tmp.name), client=self.client)
        r = G.grade(t, GRAPH, STATEMENT, prober)
        self.assertTrue(r["windows"][0]["salvaged"])
        self.assertEqual(set(r["held"]), {"N1", "N2"})
        self.assertTrue(all(x["first"] == x["pos"] for x in r["rows"]))
        n = len(self.client.calls)
        G.grade(t, GRAPH, STATEMENT, P.Prober(Path(self.tmp.name), client=self.client))
        self.assertEqual(len(self.client.calls), n)                  # the salvaged answer is served from the cache

    def test_pre_work_point(self):
        t = make_trace(["reading the statement", "N1 wrong", "N2 established"], seed=13)
        r = self.grade(t)
        self.assertEqual(r["cut"]["pos"], 0)                          # nothing held before the wrong N1
        self.assertEqual(r["pre_work"], t.text.index("\n\n") + 2)     # after the student's own reading
        self.assertLess(r["pre_work"], t.text.index("N1 wrong"))

    def test_cache_and_program_probe(self):
        t = make_trace(["N1 established", "N2 established", "N3 established", "N5 established"], seed=12)
        t.code = "int32 x; // N5"
        r = self.grade(t)
        self.assertTrue(r["reached_end"])
        self.assertEqual(r["class"], "END+fail/hazard:H1")
        self.assertEqual(r["program"]["nodes"][4]["status"], "holds")
        n = len(self.client.calls)
        again = P.Prober(Path(self.tmp.name), client=self.client)
        r2 = G.grade(t, GRAPH, STATEMENT, again)
        self.assertEqual(len(self.client.calls), n)                   # every answer from the cache
        self.assertEqual(r2["cost"]["total"].get("cache_hits"), r2["windows_new"] + 1)
        self.assertEqual(r2["held"], r["held"])


class SequentialConfirmTests(Base):
    """Sequential confirmation (user decision 2026-12-04): a window's wrong states and claims are confirmed in text
    order, and the first committed one ends the confirming."""

    KEEP = "KEEP FINAL\n```cpp\nint main(){}\n```\n"

    def test_later_wrong_states_are_not_confirmed(self):
        t = make_trace(["N1 established", "N2 wrong and N3 wrong"], seed=30)
        r = self.grade(t)
        self.assertEqual(self.names().count("submit_adjudication"), 1)
        self.assertEqual(list(r["confirmations"]), ["N2"])
        self.assertEqual((r["first_stop"]["node"], r["committed"]), ("N2", ["N2"]))
        self.assertEqual(r["class"], "noEND+fail/D:node_wrong:N2")
        with mock.patch.object(Pm, "CONFIRM_BATCH", 2):             # two at once: both asked, same first stop
            r2 = G.grade(t, GRAPH, STATEMENT, P.Prober(Path(self.tmp.name) / "b", client=self.client))
        self.assertEqual(self.names().count("submit_adjudication"), 3)
        self.assertEqual(set(r2["confirmations"]), {"N2", "N3"})
        self.assertEqual(r2["first_stop"], r["first_stop"])

    def test_a_cleared_slip_goes_on_to_the_next(self):
        with mock.patch.multiple(Pm, CONTEXT_BEFORE=40, CONTEXT_AFTER=40):
            t = make_trace(["N1 established. N2 wrong, a slip. " + filler(300, 31) + " N3 wrong"], seed=31)
            r = self.grade(t)
        self.assertEqual(self.names().count("submit_adjudication"), 2)
        self.assertTrue(r["confirmations"]["N2"].get("cleared"))
        self.assertEqual(r["first_stop"]["node"], "N3")

    def test_claims_and_states_in_text_order(self):
        t = make_trace(["N1 established", "OFFG claim, then N2 wrong"], seed=32, answer=self.KEEP)
        r = self.grade(t)
        self.assertEqual(self.names().count("submit_confirmation"), 1)
        self.assertNotIn("submit_adjudication", self.names())
        self.assertEqual(r["first_stop"]["kind"], "off_graph")
        self.client.calls.clear()
        t = make_trace(["N1 established", "N2 wrong, then OFFG claim"], seed=33, answer=self.KEEP)
        r = self.grade(t)
        self.assertEqual(self.names().count("submit_adjudication"), 1)
        self.assertNotIn("submit_confirmation", self.names())
        self.assertEqual(r["first_stop"]["node"], "N2")

    def test_nothing_after_a_stall_is_confirmed(self):
        t = make_trace(["N1 established", "GIVE UP and then N2 wrong"], seed=34)
        r = self.grade(t)
        self.assertNotIn("submit_adjudication", self.names())
        self.assertEqual((r["stopped"]["reason"], r["first_stop"]["kind"]), ("S", "gave_up"))
        t = make_trace(["N1 established", "N2 wrong and then GIVE UP"], seed=35)
        r = self.grade(t)
        self.assertEqual(self.names().count("submit_adjudication"), 1)
        self.assertEqual((r["stopped"]["reason"], r["first_stop"]["node"]), ("D", "N2"))


class ProberOptionTests(Base):
    def test_a_model_per_role_and_offline(self):
        t = make_trace(["N1 established", "N2 wrong"], seed=36)
        small = P.Prober(Path(self.tmp.name) / "s", client=self.client, models={"window": "small-model"})
        r = G.grade(t, GRAPH, STATEMENT, small)
        self.assertEqual({m for n, m in self.client.models if n == "submit_states"}, {"small-model"})
        self.assertEqual({m for n, m in self.client.models if n == "submit_adjudication"}, {Pm.MODEL})
        n = len(self.client.calls)
        cached = P.Prober(Path(self.tmp.name) / "o", client=self.client, cache_dir=Path(self.tmp.name) / "s" / "cache",
                          models={"window": "small-model"}, offline=True)
        self.assertEqual(G.grade(t, GRAPH, STATEMENT, cached)["class"], r["class"])
        self.assertEqual(len(self.client.calls), n)                    # all from the cache
        other = P.Prober(Path(self.tmp.name) / "o2", client=self.client, cache_dir=Path(self.tmp.name) / "s" / "cache",
                         offline=True)                                 # the default model's answers are not cached
        with self.assertRaises(P.ProbeError):
            G.grade(t, GRAPH, STATEMENT, other)
        self.assertEqual(len(self.client.calls), n)
        with self.assertRaises(ValueError):
            P.Prober(Path(self.tmp.name), client=self.client, models={"windows": "x"})


class RepairTests(Base):
    TEXT = ("    *   If $m=1$, then $M$ does nothing (multiply by 1).\n        If $m=1$, $x \\to x$.\n"
            "    *   So the state is defined by $(C, D)$.\n        We start at $(1, 0)$.\n")

    def test_repair_quote(self):
        exact = "If $m=1$, $x \\to x$."
        self.assertIsNone(P.repair_quote(exact, self.TEXT))                       # exact: nothing to repair
        dropped = "So the state is defined by $(C, D)$.\nWe start at $(1, 0)$."    # indentation dropped
        fixed = P.repair_quote(dropped, self.TEXT)
        self.assertIn(fixed, self.TEXT)
        self.assertEqual(" ".join(fixed.split()), " ".join(dropped.split()))
        word = "If $m=1$, then $M$ does nothing (multiply by one)."               # a changed word
        self.assertEqual(P.repair_quote(word, self.TEXT), "If $m=1$, then $M$ does nothing (multiply by 1).")
        self.assertIsNone(P.repair_quote("When m equals one, M changes nothing at all.", self.TEXT))   # a paraphrase
        self.assertIsNone(P.repair_quote("We begin at (1,0)", self.TEXT))          # short: whitespace only

    def test_prober_repairs_only_when_asked(self):
        class Sloppy(FakeClient):
            @staticmethod
            def window(body):
                ans = FakeClient.window(body)
                for r in ans["nodes"]:
                    if r["quote"]:
                        r["quote"] = r["quote"].replace(" ", "  ")                  # a doubled space
                return ans
        t = make_trace(["N1 established", "N2 working"], seed=40)
        client = Sloppy()
        strict = P.Prober(Path(self.tmp.name) / "strict", client=client)
        with self.assertRaises(P.ProbeError):
            G.grade(t, GRAPH, STATEMENT, strict)
        loose = P.Prober(Path(self.tmp.name) / "loose", client=client, repair_quotes=True)
        r = G.grade(t, GRAPH, STATEMENT, loose)
        self.assertEqual(r["held"], ["N1"])
        self.assertGreater(sum(w["repaired"] for w in r["windows"]), 0)
        self.assertEqual(r["nodes"]["N1"]["claims"], [])
        n1 = next(x for x in r["rows"] if x["node"] == "N1")
        self.assertEqual(t.text[n1["pos"]:n1["pos"] + len("N1 established")], "N1 established")


class LoadGraphTest(unittest.TestCase):
    def test_only_accepted_graphs(self):
        from Grader import rg
        with tempfile.TemporaryDirectory() as tmp:
            fake = SimpleNamespace(graph_dir=lambda problem: Path(tmp))
            with mock.patch.object(rg, "problems", lambda: fake):
                with self.assertRaises(rg.GraphNotAccepted):
                    rg.load_graph("2099/Z-toy")                         # no graph.json yet
                (Path(tmp) / "graph.json").write_text(json.dumps(dict(GRAPH, status="exploring")))
                with self.assertRaises(rg.GraphNotAccepted):
                    rg.load_graph("2099/Z-toy")                         # a draft of a build in progress
                self.assertEqual(rg.load_graph("2099/Z-toy", accepted_only=False)["status"], "exploring")
                (Path(tmp) / "graph.json").write_text(json.dumps(dict(GRAPH, status="accepted")))
                self.assertEqual(len(rg.load_graph("2099/Z-toy")["nodes"]), len(GRAPH["nodes"]))


class SpeedProbeTests(Base):
    """User decision 2026-12-04: a program that exceeded the time limit gets the speed probe."""
    END = ["N1 established", "N2 established", "N3 established", "N5 established"]

    def test_runs_only_on_a_time_limit_verdict(self):
        t = make_trace(self.END, seed=31, verdict="TLE")
        t.code = "for(slow) x++; // N5"
        r = self.grade(t, route_programs={("N1", "N2", "N3", "N5"): "int fast(){} // REF"})
        self.assertEqual(r["class"], "END+fail/slow")
        self.assertEqual(r["speed"]["spots"][0]["quote"], "for(slow)")
        self.assertEqual(self.client.speed_bodies[-1]["reference"]["code"], "int fast(){} // REF")
        self.assertIn("exceeded the", P.SPEED_INSTRUCTIONS.replace("\n", " "))
        for verdict in ("WA", None):
            n = len(self.client.speed_bodies)
            r = self.grade(make_trace(self.END, seed=32 if verdict else 33, verdict=verdict))
            self.assertIsNone(r["speed"])
            self.assertEqual(len(self.client.speed_bodies), n)
        r = self.grade(make_trace(self.END, seed=34, verdict="TLE"), speed=False)
        self.assertIsNone(r["speed"])
        self.assertEqual(r["class"], "END+fail/other")

    def test_not_before_end_and_no_spot(self):
        r = self.grade(make_trace(["N1 established", "N2 wrong here"], seed=35, verdict="TLE"))
        self.assertIsNone(r["speed"])                                 # no END: no program probe, no speed probe
        r = self.grade(make_trace(self.END, seed=36, verdict="TLE"))
        self.assertEqual(r["speed"]["spots"], [])
        self.assertEqual(r["class"], "END+fail/other")

    def test_check_speed(self):
        code = "for (int it = 0; it < 60; ++it) lo = mid;"
        spot = {"quote": "for (int it = 0; it < 60; ++it)", "step": "The root search.",
                "reason": "60 iterations for each of n^2/2 blocks.", "fix": "Use Newton's method.", "kind": "constant"}
        self.assertEqual(P.check_speed({"spots": [spot]}, code), [])
        self.assertEqual(P.check_speed({"spots": []}, code), [])
        bad = [dict(spot, quote="for (int it = 0; it < 80; ++it)"), dict(spot, reason="It got TLE on the tests."),
               dict(spot, kind="fast"), dict(spot, fix="")]
        for row in bad:
            self.assertTrue(P.check_speed({"spots": [row]}, code), row)
        self.assertTrue(P.check_speed({"spots": [spot] * (Pm.SPEED_SPOTS + 1)}, code))
        fixed = P.repair_speed({"spots": [dict(spot, quote="for (int it=0; it < 60; ++it)")]}, code)
        self.assertEqual(fixed["spots"][0]["quote"], "for (int it = 0; it < 60; ++it)")

    def test_verdict_from_a_record(self):
        rec = {"reasoning": "r", "answer": "a", "code": "c", "accepted": False, "judge": {"verdict": "TLE"}}
        self.assertEqual(cot.Trace.from_record(rec).verdict, "TLE")
        self.assertEqual(cot.Trace.from_record(dict(rec, verdict="WA")).verdict, "WA")


class CauseProbeTests(unittest.TestCase):
    """Pilot-2 item 2 (user 2026-12-04): the loop asks which held result each first error carries too far."""

    def test_check_cause(self):
        ok = {"errors": [{"error_id": "E1", "source": "N2", "reason": "It reuses the rule."},
                         {"error_id": "E2", "source": "none", "reason": "A new mistake."}]}
        self.assertEqual(P.check_cause(ok, ["E1", "E2"], ["N1", "N2"]), [])
        bad = {"errors": [{"error_id": "E1", "source": "N4", "reason": "r"},
                          {"error_id": "E1", "source": "none", "reason": "r"}]}
        errs = P.check_cause(bad, ["E1", "E2"], ["N1", "N2"])
        self.assertTrue(any("source must be one of" in e for e in errs))
        self.assertTrue(any("listed twice" in e for e in errs))
        self.assertTrue(any("missing: E2" in e for e in errs))

    def test_prober_cause(self):
        with tempfile.TemporaryDirectory() as d:
            fake = FakeClient()
            prober = P.Prober(Path(d), client=fake)
            est = [{"id": "N2", "statement": "s2", "student_wording": ["N2 established"]}]
            errors = [{"id": "E1", "step": {"id": "N4", "statement": "s4"}, "claim": "c",
                       "passage": {"quote": "N4 wrong", "context": "x N4 wrong FROM(N2) y"}},
                      {"id": "E2", "step": None, "claim": "c", "passage": {"quote": "OFFG", "context": "OFFG"}}]
            self.assertEqual(prober.cause(GRAPH, STATEMENT, est, errors), {"E1": "N2", "E2": None})
            self.assertEqual(fake.calls[-1], ("submit_causes", "high"))


if __name__ == "__main__":
    unittest.main()
