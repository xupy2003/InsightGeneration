"""Offline tests of the student harness: prompt, chat template, extraction, records/resume, both
backends (scripted), the real judge.

    cd InsightEngine/Student
    python -m unittest discover -s tests -v
    python3 -m unittest discover -s tests -v          # without transformers: the template test is skipped

Nothing here calls OpenRouter: the API backend is exercised with a scripted stream. The template test
loads Qwen's tokenizer from its weights directory. The judge test compiles and runs real programs (a few
seconds of CPU).
"""
import json
import os
import sys
import tempfile
import unittest
from concurrent.futures import Future
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

import archive  # noqa: E402
import extract as X  # noqa: E402
import generate as G  # noqa: E402
import judging as JG  # noqa: E402
import openrouter as OR  # noqa: E402
import records as R  # noqa: E402
import settings as S  # noqa: E402
import student_prompt as SP  # noqa: E402

BATCH = "2024/K-tower-of-noiha"
INTERACTIVE = "2025/I-slot-machine"


class TestPrompt(unittest.TestCase):
    def test_layout_baseline(self):
        body, meta = archive.problem_body(BATCH)
        msg = SP.build_user_message(body, interactive=False)
        self.assertTrue(msg.startswith(SP.OPENING + "\n\n# Problem: "))
        self.assertIn(body.strip(), msg)              # the problem exactly as agentv3 showed it
        order = [msg.index(s) for s in (SP.OPENING, body.strip(), SP.RULES, SP.HOW_TO_SOLVE,
                                        SP.PROGRAM_REQUIREMENTS, SP.ANSWER_FORMAT)]
        self.assertEqual(order, sorted(order))
        self.assertTrue(msg.endswith(SP.ANSWER_FORMAT))
        self.assertNotIn(SP.INTERACTIVE_REQUIREMENT, msg)
        for head, _ in SP.GUIDANCE_HEADS.values():
            self.assertNotIn("\n" + head + "\n", msg)
        self.assertNotIn("\n\n\n", msg.split("# Rules")[1])

    def test_interactive_requirement(self):
        prob = archive.load(INTERACTIVE)
        self.assertTrue(prob.interactive)
        body, _ = archive.problem_body(archive.key(prob))
        msg = SP.build_user_message(body, interactive=True)
        self.assertIn(SP.PROGRAM_REQUIREMENTS + "\n" + SP.INTERACTIVE_REQUIREMENT, msg)

    def test_guidance_between_problem_and_rules(self):
        body, _ = archive.problem_body(BATCH)
        g = {"kind": "hints", "text": "  Think about the largest disk first.  "}
        msg = SP.build_user_message(body, guidance=g)
        i_body, i_g, i_rules = msg.index(body.strip()), msg.index("# Hints"), msg.index(SP.RULES)
        self.assertLess(i_body, i_g)
        self.assertLess(i_g, i_rules)
        self.assertIn("Here are some key insights that can help you solve this problem.\n\n"
                      "Think about the largest disk first.\n\n# Rules", msg)
        with self.assertRaises(ValueError):
            SP.build_user_message(body, guidance={"kind": "nope", "text": "x"})

    def test_editorial_guidance_text(self):
        g = G.guidance_for(BATCH, "editorial", None)
        self.assertEqual(g["kind"], "editorial")
        self.assertGreater(len(g["text"]), 500)
        self.assertIsNone(G.guidance_for(BATCH, "none", None))
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(ValueError):          # no hints file: the problem is skipped, never baseline
                G.guidance_for(BATCH, "hints", Path(d))


class TestTemplates(unittest.TestCase):
    """The rendered prompt is the model's own template over one user turn, opening <think>."""

    def _tok(self, model):
        try:
            return G.load_tokenizer(S.MODELS[model]["path"])
        except Exception as e:  # pragma: no cover - depends on the environment
            self.skipTest(f"{model} tokenizer not loadable here: {e}")

    def _check(self, model, system_prefix):
        tok = self._tok(model)
        body, _ = archive.problem_body(BATCH)
        user = SP.build_user_message(body)
        text, ids = G.render(tok, user)
        self.assertTrue(text.startswith(system_prefix), text[:200])
        self.assertIn("<|im_start|>user\n" + user + "<|im_end|>\n", text)
        self.assertTrue(text.endswith("<|im_start|>assistant\n<think>\n"), repr(text[-60:]))
        self.assertEqual(tok.decode(ids, skip_special_tokens=False), text)
        self.assertLess(len(ids), 8000)
        stops = G.stop_ids(tok, S.MODELS[model]["path"])
        self.assertIn(tok.convert_tokens_to_ids("<|im_end|>"), stops)
        tid = tok.convert_tokens_to_ids("</think>")
        self.assertIsInstance(tid, int)
        self.assertEqual(tok.encode("</think>", add_special_tokens=False), [tid])

    def test_qwen(self):
        self._check("qwen", "<|im_start|>user\n")            # no default system message


PROGRAM = "#include <bits/stdc++.h>\nint main() { return 0; }\n"


class TestExtract(unittest.TestCase):
    def test_normal(self):
        text = f"Let me think.\n</think>\n\nIdea: nothing.\n\n```cpp\n{PROGRAM}```\n<|im_end|>"
        p = X.parse(text)
        self.assertEqual(p["status"], "answered")
        self.assertEqual(p["code"], PROGRAM)
        self.assertEqual(p["reasoning"], "Let me think.\n")
        self.assertEqual(p["n_code_blocks"], 1)

    def test_last_block_with_main_wins(self):
        snippet = "long long f(int x) { return x; }\n"
        text = (f"r</think>\n```cpp\n{PROGRAM}```\nand later a note:\n```cpp\n{snippet}```\n")
        p = X.parse(text)
        self.assertEqual(p["code"], PROGRAM)
        self.assertEqual(p["n_code_blocks"], 2)
        text2 = f"r</think>\n```cpp\nint main(){{return 1;}}\n```\n```c++\n{PROGRAM}```"
        self.assertEqual(X.parse(text2)["code"], PROGRAM)

    def test_code_only_in_reasoning(self):
        text = f"```cpp\n{PROGRAM}```\nok</think>\n\nThe answer is above."
        p = X.parse(text)
        self.assertEqual(p["status"], "no_code")
        self.assertIsNone(p["code"])

    def test_reasoning_never_ended(self):
        p = X.parse(f"thinking ... ```cpp\n{PROGRAM}```")
        self.assertEqual(p["status"], "no_answer")
        self.assertIsNone(p["answer"])

    def test_untagged_cpp_and_other_languages(self):
        self.assertEqual(X.parse(f"r</think>\n```\n{PROGRAM}```")["status"], "answered")
        self.assertEqual(X.parse("r</think>\n```python\nprint(1)\n```")["status"], "no_code")
        self.assertEqual(X.parse("r</think>\n```\n3 4\n```")["status"], "no_code")

    def test_truncated_block(self):
        p = X.parse(f"r</think>\n```cpp\n{PROGRAM[:20]}")
        self.assertEqual(p["status"], "no_code")

    def test_indented_fence_and_end_tokens(self):
        text = f"r</think>\n1. code:\n   ```cpp\n{PROGRAM}   ```\n<|im_end|><|endoftext|>"
        self.assertEqual(X.parse(text)["status"], "answered")


class TestParseMerged(unittest.TestCase):
    """Gemma 4 raw continuations: thought and answer in one string, <channel|> kept or stripped."""

    def test_glued_fence(self):
        text = f"think.\n```cpp\nint f();\n```\nSo it is sufficient.```cpp\n{PROGRAM}```"
        p = X.parse_merged(text, "stop")
        self.assertEqual((p["boundary"], p["status"], p["code"], p["n_code_blocks"]), ("glued_fence", "answered", PROGRAM, 1))
        self.assertTrue(p["reasoning"].endswith("So it is sufficient."))

    def test_glued_closing_fence(self):
        """The thought ends with a code block and the answer opens with prose: '```The problem asks'."""
        text = (f"draft:\n```cpp\nint main(){{return 1;}}\n```The problem asks for X.\n\n```cpp\n{PROGRAM}```\n")
        p = X.parse_merged(text, "stop")
        self.assertEqual((p["boundary"], p["status"], p["code"], p["n_code_blocks"]), ("glued_fence", "answered", PROGRAM, 1))
        self.assertTrue(p["reasoning"].endswith("return 1;}\n```"))
        self.assertTrue(p["answer"].startswith("The problem asks"))

    def test_marker_and_end_token(self):
        p = X.parse_merged(f"thought.<channel|>```cpp\n{PROGRAM}```<turn|>", "stop")
        self.assertEqual((p["boundary"], p["reasoning"], p["code"]), ("marker", "thought.", PROGRAM))

    def test_prose_first_answer(self):
        text = (f"draft:\n```cpp\nint main(){{return 1;}}\n```\nmore.The problem asks for X.\n\n"
                f"```cpp\n{PROGRAM}```\n")
        p = X.parse_merged(text, "stop")
        self.assertEqual((p["boundary"], p["status"], p["code"]), ("unknown", "answered", PROGRAM))
        self.assertTrue(p["reasoning"].endswith("The problem asks for X.\n\n"))

    def test_budget_hit_and_no_code(self):
        p = X.parse_merged("still thinking, no code yet", "length")
        self.assertEqual((p["status"], p["code"]), ("no_answer", None))
        p = X.parse_merged("thought.The answer is 3.", "stop")
        self.assertEqual((p["status"], p["boundary"]), ("no_code", "unknown"))
        p = X.parse_merged(f"thought.<channel|>```cpp\n{PROGRAM[:20]}", "length")      # cut inside the answer's block
        self.assertEqual((p["status"], p["boundary"]), ("no_code", "marker"))


# ---------------------------------------------------------------- generator with a scripted engine

class FakeTok:
    """Characters as tokens; </think> is not a single token here."""
    eos_token_id = 0
    unk_token_id = -1

    def apply_chat_template(self, messages, tokenize=False, add_generation_prompt=True, enable_thinking=True):
        return f"<|im_start|>user\n{messages[0]['content']}<|im_end|>\n<|im_start|>assistant\n<think>\n"

    def encode(self, text, add_special_tokens=False):
        return [ord(c) for c in text]

    def decode(self, ids, skip_special_tokens=False):
        return "".join(chr(i) for i in ids)

    def convert_tokens_to_ids(self, t):
        return self.unk_token_id


class _Out:
    def __init__(self, rid, ids, finish):
        self.request_id, self.finished = rid, True
        self.outputs = [type("O", (), {"token_ids": ids, "finish_reason": finish})()]


class FakeEngine:
    """Finishes one request per step, with the scripted text for its run number."""

    def __init__(self, script):
        self.script, self.waiting, self.added = script, [], []

    def add_request(self, rid, prompt, params):
        self.waiting.append(rid)
        self.added.append((rid, params))

    def has_unfinished_requests(self):
        return bool(self.waiting)

    def step(self):
        rid = self.waiting.pop(0)
        run = int(rid.rsplit("#", 1)[1])
        text, finish = self.script[run]
        return [_Out(rid, [ord(c) for c in text], finish)]


class FakePool:
    """Judges nothing: every program gets the verdict the test scripted for its problem."""

    def __init__(self, verdicts):
        self.verdicts, self.calls = verdicts, []

    def submit(self, fn, ref, code):
        self.calls.append((ref, code))
        f = Future()
        v = self.verdicts(code)
        f.set_result({"verdict": v, "accepted": v == "AC", "failing_test": None, "tests_run": 1,
                      "n_tests": 1, "max_time_s": 0.0, "compile_error": None})
        return f


class TestGenerator(unittest.TestCase):
    def test_records_and_resume(self):
        tok = FakeTok()
        script = {
            1: (f"plan</think>\nIdea.\n```cpp\n{PROGRAM}```\n", "stop"),
            2: ("still thinking", "length"),
            3: ("plan</think>\nNo code here.", "stop"),
            4: ("plan</think>\n```cpp\n#include <x>\nint main(){wrong();}\n```", "stop"),
        }
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            jobs, to_judge, skipped = G.plan([BATCH], "qwen", "baseline", 4, 1, out, tok)
            self.assertEqual((len(jobs), len(to_judge), skipped), (4, 0, []))
            self.assertEqual([j.seed for j in jobs], [1, 2, 3, 4])
            eng = FakeEngine(script)
            pool = FakePool(lambda code: "AC" if code == PROGRAM else "WA")
            gen = G.Generator(eng, tok, "qwen", "baseline", {"temperature": 0.6}, [0], judge_pool=pool,
                              params_fn=lambda s, seed, mt, st: {"seed": seed, "max_tokens": mt, **s})
            gen.run(jobs)
            # every request asks for the whole remaining window
            for (rid, params), job in zip(eng.added, jobs):
                self.assertEqual(params["max_tokens"], S.MODELS["qwen"]["context"] - len(job.prompt_ids))
            recs = {r["run"]: r for _, r in R.iter_records(out, "qwen", "baseline")}
            self.assertEqual(sorted(recs), [1, 2, 3, 4])
            self.assertEqual([recs[k]["status"] for k in (1, 2, 3, 4)],
                             ["answered", "no_answer", "no_code", "answered"])
            self.assertEqual([recs[k]["accepted"] for k in (1, 2, 3, 4)], [True, False, False, False])
            self.assertEqual(recs[1]["judge"]["verdict"], "AC")
            self.assertEqual(recs[4]["judge"]["verdict"], "WA")
            self.assertIsNone(recs[2]["judge"])
            self.assertEqual(recs[2]["reasoning_tokens"], recs[2]["output_tokens"])
            self.assertEqual(recs[1]["messages"][0]["role"], "user")
            self.assertEqual(recs[1]["backend"], "vllm")
            self.assertEqual(recs[1]["prompt_version"], SP.PROMPT_VERSION)
            ids = json.loads(R.ids_path(R.run_path(out, "qwen", "baseline", BATCH, 1)).read_text())
            self.assertEqual(tok.decode(ids["output_ids"]), script[1][0])
            self.assertEqual(len(pool.calls), 2)
            # resume: nothing left to generate or judge
            jobs2, to_judge2, _ = G.plan([BATCH], "qwen", "baseline", 4, 1, out, tok)
            self.assertEqual((len(jobs2), len(to_judge2)), (0, 0))
            # a run that was answered but never judged is judged on resume, not regenerated
            p1 = R.run_path(out, "qwen", "baseline", BATCH, 1)
            r1 = R.load(p1)
            r1["judge"], r1["accepted"] = None, None
            R.write_json(p1, r1)
            jobs3, to_judge3, _ = G.plan([BATCH], "qwen", "baseline", 5, 1, out, tok)
            self.assertEqual([j.run for j in jobs3], [5])
            self.assertEqual([r["run"] for _, r in to_judge3], [1])
            # a different prompt in the same arm stops the job
            r1["user_sha"] = "0" * 16
            R.write_json(p1, r1)
            with self.assertRaises(SystemExit):
                G.plan([BATCH], "qwen", "baseline", 4, 1, out, tok)


# ---------------------------------------------------------------- the OpenRouter backend, scripted

def sse(*chunks, done=True, comments=True):
    """Byte lines of an OpenRouter stream: keep-alive comments, data chunks, [DONE]."""
    lines = [b": OPENROUTER PROCESSING\n", b"\n"] if comments else []
    for c in chunks:
        lines += [("data: " + json.dumps(c) + "\n").encode(), b"\n"]
    if done:
        lines.append(b"data: [DONE]\n")
    return lines


def delta(reasoning=None, content=None, finish=None, usage=None, provider="Ambient"):
    d = {}
    if reasoning is not None:
        d["reasoning"] = reasoning
    if content is not None:
        d["content"] = content
    c = {"id": "gen-1", "provider": provider, "model": "qwen/qwen3.6-35b-a3b",
         "choices": [{"index": 0, "delta": d, "finish_reason": finish, "native_finish_reason": finish}]}
    if usage is not None:
        c["usage"] = usage
    return c


USAGE = {"prompt_tokens": 1600, "completion_tokens": 900, "cost": 0.0012,
         "completion_tokens_details": {"reasoning_tokens": 700}}


class TestOpenRouter(unittest.TestCase):
    def test_budget_stops_new_requests(self):
        """With budget_usd, no request starts once the finished runs cost that much; the rest write nothing."""
        sent = []

        def fake_chat(body):
            sent.append(body)
            return {"content": "```cpp\nint main(){}\n```", "reasoning": "r", "finish_reason": "stop",
                    "native_finish_reason": "stop", "provider": "X", "model": "m", "id": "g",
                    "usage": {"completion_tokens": 10, "cost": 0.5}, "attempts": 1, "errors": [], "elapsed_s": 0.1,
                    "chunks": {"reasoning": 1, "content": 1}}
        with tempfile.TemporaryDirectory() as d:
            sampling = S.MODELS["gemma"]["sampling"]
            jobs, _, _ = G.plan([BATCH], "gemma", "t", 6, 1, Path(d), None, backend="openrouter", sampling=sampling)
            gen = G.ApiGenerator("gemma", "t", sampling, concurrency=2, chat_fn=fake_chat, budget_usd=1.0)
            gen.run(jobs)
            self.assertLessEqual(len(sent), 3)            # at most one more than the budget, in flight
            self.assertEqual(gen.n_done + gen.n_skipped, 6)
            self.assertEqual(len(list(Path(d).rglob("run*.json"))), gen.n_done)

    def test_request_body(self):
        q = OR.request_body("qwen", [{"role": "user", "content": "u"}], S.MODELS["qwen"]["sampling"], 1000, 3)
        self.assertEqual(q["model"], "qwen/qwen3.6-35b-a3b")
        self.assertEqual(q["seed"], 3)
        self.assertTrue(q["stream"])
        self.assertEqual(q["reasoning"], {"enabled": True})
        self.assertEqual({k: q[k] for k in ("temperature", "top_p", "top_k")}, {"temperature": 1.0, "top_p": 0.95, "top_k": 20})
        for neutral in ("min_p", "presence_penalty", "repetition_penalty"):   # not sent: they change nothing
            self.assertNotIn(neutral, q)
        self.assertEqual(q["provider"]["only"], ["ambient", "coreweave", "akashml"])
        self.assertEqual([m["role"] for m in q["messages"]], ["user"])
        g = OR.request_body("gemma", [{"role": "user", "content": "u"}], S.MODELS["gemma"]["sampling"], 1000, 3)
        self.assertEqual(g["model"], "google/gemma-4-31b-it")
        self.assertEqual(g["seed"], 3)
        self.assertEqual(g["reasoning"], {"enabled": True})
        self.assertEqual({k: g[k] for k in ("temperature", "top_p", "top_k")}, {"temperature": 1.0, "top_p": 0.95, "top_k": 64})
        self.assertEqual(g["provider"]["only"], ["parasail/fp8", "deepinfra/fp8/priority"])

    def test_read_stream(self):
        lines = sse(delta(reasoning="think "), delta(reasoning="more"), delta(content="Answer:\n```cpp\n"),
                    delta(content=PROGRAM + "```"), delta(finish="stop", usage=USAGE))
        out = OR.read_stream(lines)
        self.assertEqual(out["reasoning"], "think more")
        self.assertEqual(out["content"], f"Answer:\n```cpp\n{PROGRAM}```")
        self.assertEqual(out["finish_reason"], "stop")
        self.assertEqual(out["provider"], "Ambient")
        self.assertEqual(out["usage"]["cost"], 0.0012)

    def test_stream_errors_are_retryable(self):
        with self.assertRaises(OR.APIError) as cm:
            OR.read_stream(sse(delta(reasoning="x"), {"error": {"code": 502, "message": "upstream"}}))
        self.assertTrue(cm.exception.retryable)
        with self.assertRaises(OR.APIError) as cm:                         # cut off: no finish, no [DONE]
            OR.read_stream(sse(delta(reasoning="x"), done=False))
        self.assertTrue(cm.exception.retryable)

    def test_chat_retries_then_succeeds(self):
        calls = []

        def post(body, key, timeout):
            calls.append(1)
            if len(calls) == 1:
                raise OR.APIError("HTTP 429: slow down", retryable=True, status=429)
            if len(calls) == 2:
                return sse(delta(reasoning="partial"), done=False)          # broken stream: discarded
            return sse(delta(reasoning="r"), delta(content="c"), delta(finish="stop", usage=USAGE))

        out = OR.chat({"model": "m"}, key="k", post=post, sleep=lambda s: None)
        self.assertEqual((out["attempts"], out["reasoning"], out["content"]), (3, "r", "c"))
        self.assertEqual(len(out["errors"]), 2)

        def bad(body, key, timeout):
            raise OR.APIError("HTTP 400: bad parameter", retryable=False, status=400)
        with self.assertRaises(OR.APIError):
            OR.chat({"model": "m"}, key="k", post=bad, sleep=lambda s: None)

    def test_parse_api(self):
        p = X.parse_api("reasoning", f"Idea.\n```cpp\n{PROGRAM}```")
        self.assertEqual((p["status"], p["code"], p["reasoning"]), ("answered", PROGRAM, "reasoning"))
        self.assertEqual(X.parse_api("long reasoning", "")["status"], "no_answer")
        self.assertEqual(X.parse_api("r", "  \n")["status"], "no_answer")
        self.assertEqual(X.parse_api("r", "I could not solve it.")["status"], "no_code")
        inline = X.parse_api("", f"<think>\nr\n</think>\n```cpp\n{PROGRAM}```")   # provider left it inline
        self.assertEqual((inline["status"], inline["reasoning"]), ("answered", "<think>\nr\n"))

    def test_api_generator_records(self):
        script = {
            1: {"reasoning": "plan", "content": f"Idea.\n```cpp\n{PROGRAM}```", "finish_reason": "stop"},
            2: {"reasoning": "x" * 50, "content": "", "finish_reason": "length"},
            3: "fail",
        }
        sent = []

        def chat_fn(body):
            sent.append(body)
            # which run is this? the body carries the seed (qwen) = run number here
            res = script[body["seed"]]
            if res == "fail":
                raise OR.APIError("HTTP 400: rejected")
            return dict(res, provider="Ambient", model=body["model"], id="g", native_finish_reason=res["finish_reason"],
                        usage=USAGE, attempts=1, errors=[], elapsed_s=1.0)

        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            jobs, _, _ = G.plan([BATCH], "qwen", "baseline", 3, 1, out, None, backend="openrouter")
            self.assertTrue(all(j.prompt_ids is None and j.prompt_tokens_est > 1000 for j in jobs))
            pool = FakePool(lambda code: "AC" if code == PROGRAM else "WA")
            gen = G.ApiGenerator("qwen", "baseline", S.MODELS["qwen"]["sampling"], concurrency=2,
                                 judge_pool=pool, chat_fn=chat_fn)
            gen.run(jobs)
            self.assertEqual((gen.n_done, gen.n_failed), (2, 1))
            for body in sent:
                self.assertEqual(body["max_tokens"], S.MODELS["qwen"]["openrouter"]["max_tokens"])
            recs = {r["run"]: r for _, r in R.iter_records(out, "qwen", "baseline")}
            self.assertEqual(sorted(recs), [1, 2])                          # the failed run left no record
            self.assertEqual((recs[1]["status"], recs[1]["accepted"], recs[1]["judge"]["verdict"]),
                             ("answered", True, "AC"))
            self.assertEqual((recs[2]["status"], recs[2]["accepted"], recs[2]["finish_reason"]),
                             ("no_answer", False, "length"))
            r1 = recs[1]
            self.assertEqual((r1["backend"], r1["openrouter"]["provider"], r1["cost"], r1["reasoning_tokens"]),
                             ("openrouter", "Ambient", 0.0012, 700))
            self.assertIsNone(r1["prompt_text"])
            self.assertFalse(R.ids_path(R.run_path(out, "qwen", "baseline", BATCH, 1)).exists())
            # resume: only the failed run is left; a vllm job may not join this arm
            jobs2, _, _ = G.plan([BATCH], "qwen", "baseline", 3, 1, out, None, backend="openrouter")
            self.assertEqual([j.run for j in jobs2], [3])
            with self.assertRaises(SystemExit):
                G.plan([BATCH], "qwen", "baseline", 3, 1, out, None, backend="vllm")

    def test_gemma_budget(self):
        body, _ = archive.problem_body(BATCH)
        user = SP.build_user_message(body)
        job = G.Job(BATCH, 1, 1, Path("/dev/null"), user, None, None, None)
        gen = G.ApiGenerator("gemma", "baseline", S.MODELS["gemma"]["sampling"])
        self.assertEqual(gen.max_tokens(job), 235929)                       # the providers' cap binds
        long_user = user + "x" * 90000                                      # a very long prompt: the window binds
        job2 = G.Job(BATCH, 1, 1, Path("/dev/null"), long_user, None, None, None)
        self.assertEqual(gen.max_tokens(job2), 262144 - G.estimate_tokens(long_user) - 64)


class TestJudge(unittest.TestCase):
    """The real judge, one fresh process per submission: the reference solution passes, a wrong one fails."""

    def test_reference_wrong_and_broken(self):
        prob = archive.load(BATCH)
        ref_code = prob.reference().read_text()
        wrong = "#include <bits/stdc++.h>\nint main(){ puts(\"0\"); }\n"
        broken = "int main( { }\n"
        with JG.pool(3) as pool:
            futs = [pool.submit(JG.judge, BATCH, c) for c in (ref_code, wrong, broken)]
            res = [f.result(timeout=900) for f in futs]
        self.assertEqual(res[0]["verdict"], "AC", res[0])
        self.assertTrue(res[0]["accepted"])
        self.assertTrue(res[1]["verdict"].startswith("WA"), res[1])
        self.assertEqual(res[2]["verdict"], "CE")
        self.assertTrue(res[2]["compile_error"])


if __name__ == "__main__":
    unittest.main()
