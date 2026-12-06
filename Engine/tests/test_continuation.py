"""Offline tests of continuation.py: a fake transport, no API call.

    cd Engine && python -m unittest discover -s tests -t .
"""
import json
import unittest

import continuation as C


def sse(chunks, usage, provider="CoreWeave", finish="stop"):
    lines = [": OPENROUTER PROCESSING"]
    for field, text in chunks:
        lines.append("data: " + json.dumps({"id": "gen-1", "provider": provider,
                                            "choices": [{field: text, "finish_reason": None}]}))
    lines.append("data: " + json.dumps({"id": "gen-1", "provider": provider, "usage": usage,
                                        "choices": [{"text": "", "finish_reason": finish}]}))
    lines.append("data: [DONE]")
    return [l.encode() for l in lines]


class Fake:
    def __init__(self, *streams):
        self.streams, self.bodies = list(streams), []

    def __call__(self, body, key, timeout):
        self.bodies.append(body)
        s = self.streams.pop(0)
        if isinstance(s, Exception):
            raise s
        return iter(s)


COUNT = lambda student, text: 1000
USAGE = {"prompt_tokens": 1000, "completion_tokens": 50, "cost": 0.001}


class ContinuationTest(unittest.TestCase):
    def test_qwen_fields(self):
        post = Fake(sse([("reasoning", "so the answer is 7.\n"), ("text", "Final:\n```cpp\nint main(){}\n```\n")], USAGE))
        c = C.complete("qwen", "USER", "prefix", seed=3, key="k", post=post, count=COUNT)
        self.assertEqual(c.reasoning, "so the answer is 7.\n")
        self.assertEqual(c.status, "answered")
        self.assertIn("int main", c.code)
        self.assertEqual(c.boundary, "fields")
        b = post.bodies[0]
        self.assertEqual(b["prompt"], "<|im_start|>user\nUSER<|im_end|>\n<|im_start|>assistant\n<think>\nprefix")
        self.assertEqual(b["provider"]["only"], ["coreweave"])
        self.assertEqual(b["seed"], 3)
        self.assertEqual(b["top_k"], 20)
        self.assertNotIn("presence_penalty", b)            # neutral values are not sent
        self.assertLessEqual(b["max_tokens"], 262144 - 1000)

    def test_qwen_no_answer_on_length(self):
        post = Fake(sse([("reasoning", "thinking...")], USAGE, finish="length"))
        c = C.complete("qwen", "U", "p", seed=1, key="k", post=post, count=COUNT)
        self.assertEqual(c.status, "no_answer")
        self.assertIsNone(c.code)

    def test_gemma_glued(self):
        text = "Thus the rule holds.```cpp\n#include <cstdio>\nint main(){}\n```"
        post = Fake(sse([("text", text)], USAGE, provider="Parasail"))
        c = C.complete("gemma", "U", "p", seed=1, key="k", post=post, count=COUNT)
        self.assertEqual(c.boundary, "glued_fence")
        self.assertEqual(c.reasoning, "Thus the rule holds.")
        self.assertIn("int main", c.code)
        self.assertTrue(post.bodies[0]["prompt"].startswith("<bos><|turn>system\n<|think|>"))
        self.assertTrue(post.bodies[0]["prompt"].endswith("<|channel>thought\np"))

    def test_guard(self):
        post = Fake(sse([("reasoning", "x"), ("text", "y")], dict(USAGE, prompt_tokens=1012)))
        with self.assertRaises(C.PromptMismatch):
            C.complete("qwen", "U", "p", seed=1, key="k", post=post, count=COUNT)

    def test_retry_then_success(self):
        post = Fake(C.OR.APIError("HTTP 502", retryable=True, status=502),
                    sse([("reasoning", "a"), ("text", "b")], USAGE))
        c = C.complete("qwen", "U", "p", seed=1, key="k", post=post, count=COUNT, sleep=lambda s: None)
        self.assertEqual(c.attempts, 2)
        self.assertEqual(len(c.errors), 1)

    def test_prefix_too_long(self):
        with self.assertRaises(C.PrefixTooLong):
            C.complete("qwen", "U", "p", seed=1, key="k", post=Fake(), count=lambda s, t: 260000)

    def test_real_tokenizers(self):
        try:
            import tokenizers  # noqa: F401
        except ImportError:
            self.skipTest("tokenizers is not installed (use the conda env qwen)")
        self.assertGreater(C.count_tokens("qwen", C.raw_prompt("qwen", "Hi", "ok")), 5)
        self.assertGreater(C.count_tokens("gemma", C.raw_prompt("gemma", "Hi", "ok")), 5)


if __name__ == "__main__":
    unittest.main()
