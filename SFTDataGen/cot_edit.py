"""CoT-Edit: the frontier model corrects a failed trace of the student with minimal edits.

The teacher gets the prompt and one failed baseline trace (reasoning and answer), and is told only that the solution
is incorrect: no verdict, no test, no reference solution. It returns span edits; edits that cannot be applied are
sent back, 2 times at most. The edited trace's program must be accepted, 3 judged attempts per problem at most. When
the API rejects a request (its content filter), the next failed trace of the problem is used.

Needs the student's baseline runs (Student/generate.py --model gemma).

    python cot_edit.py --problems LIST                # -> data/cot_edit.jsonl
"""
import random

import common as C
import settings as S              # Student/

STUDENT = "gemma"
SEED = 20261210
REPAIR_PASSES = 2

INSTRUCTIONS = """\
You make a minimal edit to the solution trace of a student model for a competitive programming problem.

The trace has the student's reasoning and its final answer (an algorithm description and one C++ program). The \
solution is incorrect: the program does not solve the problem correctly within the limits. You are not told why.

This is a minimal edit, not a rewrite. Make the smallest change that turns the trace into a correct solution:
- Prefer several small local edits (a wrong claim, formula, case, bound or conclusion) over replacing long \
passages.
- Keep every correct part verbatim. Keep the student's later reasoning, checks and examples wherever they stay \
valid after the fix. Text after an error may be changed only where it really depends on the error, and then \
locally (a number, a conclusion, a sentence) rather than by replacing it.
- Replace a long passage only when a whole line of approach is wrong and cannot be repaired locally. Even then \
keep the trace's structure (the order of its steps, its headings and its style) and keep the replacement no longer \
than needed.
- The corrected reasoning must lead to the corrected program, in the student's own voice, notation and style.
- Fix the program in place: keep its structure, names and correct functions, and change only the lines that are \
wrong or too slow.
- The final answer must keep its form: a short description of the algorithm and its time and memory complexity, \
then the complete program in exactly one ```cpp code block. The program must be correct and fast enough for the \
largest inputs of the statement.
- The edited trace must read as the student's own work: no mention of edits, corrections, a reviewer, another \
solution, tests or verdicts.

Each edit has a field (reasoning or answer) and replaces the text from the beginning of `start` to the end of \
`end`. `start` is an exact verbatim copy of a passage of the field (copy the characters exactly, including \
spaces, line breaks, LaTeX and markdown) and must occur exactly once in the field, so include enough text to make \
it unique. `end` is an exact verbatim copy of the passage where the replaced text ends: its first occurrence after \
`start` is used. Leave `end` empty to replace `start` alone. `new` is the replacement. Edits must not overlap and \
are applied in the order given."""

TOOL = C.edit_tool("The minimal edits that turn the trace into a correct solution.",
                   start="exact text where the replaced span begins",
                   end="exact text where it ends, or empty",
                   new="the replacement")

LEAD = "The problem as the student saw it, and the student's incorrect trace, as JSON:"
LEAD_REPAIR = ("Some of your edits could not be applied (listed in `not_applied`); `trace` is the trace with the "
               "others applied. Call apply_edits with the edits still needed on this trace. As JSON:")


def failed_traces(problem: str) -> list[dict]:
    """The student's failed baseline runs that ended with a program, in a random order fixed by the problem."""
    folder = S.RUNS_DIR / STUDENT / "baseline" / C.records.problem_dirname(problem)
    runs = [r for r in map(C.records.load, sorted(folder.glob("run*.json")))
            if r and r.get("status") == "answered" and r.get("finish_reason") == "stop" and not r.get("accepted")]
    if not runs:
        return []
    first = random.Random(f"{SEED}:{problem}").choice(runs)
    rest = [r for r in runs if r is not first]
    random.Random(f"{SEED}:{problem}:rest").shuffle(rest)
    return [{"reasoning": r["reasoning"] or "", "answer": r["answer"]} for r in [first] + rest]


def edit(prompt: str, trace: dict) -> dict:
    lead, body = LEAD, {"problem": prompt, "trace": trace}
    for _ in range(1 + REPAIR_PASSES):
        trace, skipped = C.apply_edits(trace, C.ask_edits(INSTRUCTIONS, TOOL, lead, body))
        if not skipped:
            break
        lead, body = LEAD_REPAIR, {"problem": prompt, "trace": trace, "not_applied": [
            {k: e[k] for k in ("field", "start", "end", "error")} for e in skipped]}
    return trace


def make_trace(p: dict) -> dict | None:
    judged = 0
    for failed in failed_traces(p["problem"]):
        while judged < C.ATTEMPTS:
            try:
                trace = edit(p["prompt"], failed)
            except C.api.ApiError as exc:
                if C.is_global(exc):
                    raise
                break                          # this request was rejected: the next trace
            judged += 1
            code = C.accepted_code(p["problem"], trace, blocks=1)
            if code:
                return {**trace, "code": code}
    return None


if __name__ == "__main__":
    C.main("cot_edit", make_trace)
