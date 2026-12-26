"""Frontier-Solve: the frontier model solves the problem from the plain prompt.

The API returns the answer but not the reasoning, so the trace is the visible reply with an empty reasoning. An
attempt that is not accepted is run again from scratch, 3 attempts at most.

    python frontier_solve.py --problems LIST          # -> data/frontier_solve.jsonl
"""
import common as C

MAX_OUTPUT_TOKENS = 128000


def make_trace(p: dict) -> dict | None:
    for _ in range(C.ATTEMPTS):
        resp = C.teacher(input=[{"role": "user", "content": p["prompt"]}], max_output_tokens=MAX_OUTPUT_TOKENS)
        trace = {"reasoning": "", "answer": resp.output_text}
        code = C.accepted_code(p["problem"], trace)
        if code:
            return {**trace, "code": code}
    return None


if __name__ == "__main__":
    C.main("frontier_solve", make_trace)
