"""Shared by the three baselines: the problems, the teacher's calls, the edits of a trace, the judge, the output.

The prompt, the code extraction, the judge and the API clients are the repository's own (Student/, Engine/).
"""
import argparse
import functools
import json
import logging
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path[:0] = [str(REPO / "Student"), str(REPO / "Engine" / "ReasoningGraph"), str(REPO / "Engine")]

import api                        # noqa: E402  (ReasoningGraph: the OpenAI client, with retries)
import archive                    # noqa: E402  (Student: the problems)
import config                     # noqa: E402  (ReasoningGraph: the teacher model)
import extract                    # noqa: E402  (Student: the submission of an answer)
import judge_count                # noqa: E402  (Engine: the judge)
import records                    # noqa: E402  (Student: problem lists, run paths)
import student_prompt as SP       # noqa: E402  (Student: the prompt)

DATA = HERE / "data"              # git-ignored
ATTEMPTS = 3                      # judged attempts per problem; the first accepted trace is kept
JUDGES = threading.Semaphore(6)   # judgments at once
LOG = logging.getLogger("SFTDataGen")

# API errors about the account or the service, not about one request: they stop the run
GLOBAL_ERRORS = ("insufficient_quota", "AuthenticationError", "PermissionDeniedError", "kept failing")


def is_global(exc: Exception) -> bool:
    return any(s in str(exc) for s in GLOBAL_ERRORS)


# ---------------------------------------------------------------------------------------------- teacher

client = functools.cache(api.client)


def teacher(**kw):
    """One call of the frontier model."""
    return api.create(client(), LOG, model=config.API_MODEL, reasoning={"effort": "high"}, **kw)


def edit_tool(description: str, **texts: str) -> dict:
    """The apply_edits tool. An edit names a field of the trace and has the given text arguments."""
    props = {"field": {"type": "string", "enum": ["reasoning", "answer"]},
             **{k: {"type": "string", "description": d} for k, d in texts.items()}}
    return api.fn("apply_edits", description, edits={"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": list(props), "properties": props}})


def ask_edits(instructions: str, tool: dict, lead: str, body: dict) -> list[dict]:
    """The edits of one apply_edits call (asked again, 3 times at most, when the call is not valid)."""
    message = lead + "\n" + json.dumps(body, ensure_ascii=False)
    for _ in range(3):
        resp = teacher(instructions=instructions, input=[{"role": "user", "content": message}], tools=[tool],
                       tool_choice={"type": "function", "name": tool["name"]})
        call = api.function_call(resp)
        if resp.status == "completed" and call is not None:
            try:
                return json.loads(call.arguments)["edits"]
            except (json.JSONDecodeError, KeyError, TypeError):
                pass
    raise api.ApiError("no valid apply_edits call in 3 tries")


def apply_edits(trace: dict, edits: list[dict]) -> tuple[dict, list[dict]]:
    """(the edited trace, the edits that could not be applied, with the reason). Edits are applied in order. One
    replaces `old`, or the span from `start` to the first `end` after it (`start` alone when `end` is empty), by
    `new`; `old` or `start` must occur exactly once in its field."""
    trace, skipped = dict(trace), []
    for e in edits:
        text, key, end = trace[e["field"]], "old" if "old" in e else "start", e.get("end")
        n = text.count(e[key]) if e[key] else 0
        if n != 1:
            skipped.append({**e, "error": f"`{key}` occurs {n} times in {e['field']}"})
            continue
        begin = text.index(e[key])
        stop = begin + len(e[key])
        if end:
            at = text.find(end, stop)
            if at < 0:
                skipped.append({**e, "error": f"`end` does not occur after `start` in {e['field']}"})
                continue
            stop = at + len(end)
        trace[e["field"]] = text[:begin] + e["new"] + text[stop:]
    return trace, skipped


# ---------------------------------------------------------------------------------------------- judge

def accepted_code(problem: str, trace: dict, blocks: int | None = None) -> str | None:
    """The trace's program (the last C++ block of its answer) if it passes every test, else None. `blocks`: the
    number of C++ blocks the answer must have. The verdict is never shown to a model."""
    parsed = extract.parse_api(trace["reasoning"], trace["answer"])
    if parsed["status"] != "answered" or blocks not in (None, parsed["n_code_blocks"]):
        return None
    with JUDGES:
        verdict = judge_count.judge_full(problem, parsed["code"])["verdict"]
    return parsed["code"] if verdict == "AC" else None


# ---------------------------------------------------------------------------------------------- run

def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.open(encoding="utf-8")] if path.exists() else []


def load_problems(path: Path) -> list[dict]:
    """The rows of a .jsonl file (`problem`, `prompt`, ...), or the problems of a list file (one reference per line,
    as in Student/problems/) with the Student's baseline prompt."""
    if path.suffix == ".jsonl":
        return read_jsonl(path)
    rows = []
    for ref in records.read_problem_list(path):
        problem = archive.load(ref)
        key = archive.key(problem)
        prompt = SP.build_user_message(archive.problem_body(key)[0], interactive=problem.interactive)
        rows.append({"problem": key, "prompt": prompt})
    return rows


def main(name: str, make_trace):
    """make_trace(row) -> {reasoning, answer, code}, or None when every attempt failed. Accepted traces go to
    data/<name>.jsonl, the other problems to data/<name>_failed.jsonl; a rerun skips the problems in either file."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--problems", type=Path, required=True, help="a problem list, or a .jsonl file with prompts")
    ap.add_argument("--workers", type=int, default=16)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    DATA.mkdir(exist_ok=True)
    out, failed, lock = DATA / f"{name}.jsonl", DATA / f"{name}_failed.jsonl", threading.Lock()
    done = {r["problem"] for f in (out, failed) for r in read_jsonl(f)}
    todo = [p for p in load_problems(args.problems) if p["problem"] not in done]

    def work(p):
        trace = make_trace(p)
        row = {"problem": p["problem"], **({"prompt": p["prompt"], **trace} if trace else {})}
        with lock, (out if trace else failed).open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        LOG.info("%s: %s", p["problem"], "ok" if trace else "failed")

    with ThreadPoolExecutor(args.workers) as ex:
        futures = {ex.submit(work, p): p["problem"] for p in todo}
        for f in as_completed(futures):
            try:
                f.result()
            except Exception as exc:          # this problem stays open: a rerun tries it again
                LOG.error("%s: %s: %s", futures[f], type(exc).__name__, exc)
                if is_global(exc):
                    ex.shutdown(cancel_futures=True)
                    break
