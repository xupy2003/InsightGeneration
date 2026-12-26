"""Frontier-Editorial: the student writes its own trace with the frontier model's solution in its prompt.

1. The student gets the baseline prompt with the answer of frontier_solve.py as a solution write-up, and writes its
   own reasoning and answer. The program must be accepted.
2. The training prompt has no write-up, so the teacher rewrites every passage that refers to it in the student's own
   voice, with exact-substring edits, until a pass finds nothing left (3 passes at most). The program of the edited
   trace must be accepted again.
An attempt that fails in either step is run again with the next seed, 3 attempts at most.

    python frontier_editorial.py --problems data/frontier_solve.jsonl      # -> data/frontier_editorial.jsonl
"""
import re

import common as C
import openrouter                 # Student/
import settings as S              # Student/

STUDENT = "gemma"
MAX_PASSES = 3
REF_WORDS = re.compile(r"\b(write[- ]?ups?|editorials?|(?:provided|given|reference|supplied|official|intended)\s+"
                       r"(?:solutions?|codes?|programs?|implementations?|approach(?:es)?|algorithms?))\b", re.I)

INSTRUCTIONS = """\
You edit the solution trace of a student model for a competitive programming problem.

The student solved the problem with a solution write-up in its prompt: a correct solution by another solver (its \
key observations, algorithm, complexity and program). The trace will become training data whose prompt has no \
write-up, only the problem. So the trace must read as if the student worked from the problem alone: nothing in it \
may refer to, quote as given, consult, re-read, trust, follow or argue with the write-up, its program, a provided \
solution, approach or code, or any other outside source.

Find every such passage in the reasoning and in the answer (comments inside the program included) and rewrite it \
in the student's own voice, so that the same idea appears as the student's own observation, guess, plan or check. \
Examples:
- "The write-up says: X" -> "Maybe X"; "According to the solution, X" -> "Observation: X"
- "Let's re-read the write-up." -> "Let me rethink this."; "Let's follow the provided algorithm." -> "Let me use \
this algorithm: X." (X written out if the algorithm was not yet written in the trace)
- "The provided code uses a segment tree." -> "The code should use a segment tree."
- "Let me check the given solution on sample 1." -> "Let me check this approach on sample 1."
- "This matches the write-up." -> "This matches the plan."
- "// as in the write-up, ..." -> "// ..."

Rules:
- Change as little as possible. Keep every idea, claim, formula, mistake, check and step of the reasoning, and the \
student's wording, notation, language and formatting everywhere else. Do not add derivations, proofs or new \
ideas, do not fix errors, do not shorten or summarize.
- Do not attribute the idea to another source either: no editorial, official, known or reference solution, no \
"I recall", no problem setter, no hint.
- Where the student doubts, tests or argues with the write-up, keep the doubt and the test, aimed at the idea \
itself ("Is X really true? Let me check").
- Where the student defers to the write-up against its own analysis ("but the write-up says X, so trust it"), make \
it the student's own decision ("but X seems more promising; let me go with X") without adding a justification.
- Edit only what depends on the write-up. The student's own appeals to general knowledge ("this is a classic \
problem", "the standard way", "a known technique") and its re-reading of the problem statement stay as they are; \
but write-up text quoted or attributed as if it came from the problem statement is a reference to the write-up.
- Keep the program exactly as it is, apart from the text of comments that mention the write-up.
- The words "write-up" and "editorial" must not remain anywhere in the trace, in any sense, nor a "provided", \
"given", "reference", "official" or "intended" solution, code, program, approach or algorithm.

Each edit replaces `old`, an exact verbatim copy of a passage of one field (reasoning or answer; copy the \
characters exactly, including spaces, line breaks, LaTeX and markdown), with `new`. `old` must occur exactly once \
in its field, so include enough surrounding text to make it unique, and keep it short otherwise (a sentence or a \
line is typical). Edits must not overlap; they are applied in the order given. Cover every passage. When nothing \
needs to change, call the tool with an empty list."""

TOOL = C.edit_tool("The edits that remove every reference to the solution write-up from the trace.",
                   old="exact verbatim text of the field",
                   new="its replacement")

LEAD_FIRST = ("The student's prompt without the write-up, the write-up it had, and its trace (reasoning, then the "
              "final answer), as JSON:")
LEAD_AGAIN = ("This is the trace after the earlier edits. Read it again from start to end and find every passage "
              "that still refers to the write-up (or to any outside source), or that reads oddly because of an "
              "earlier edit (for example a quote whose source is gone). `remaining` lists the write-up words still "
              "in the trace and `not_applied` the earlier edits that could not be applied. Call apply_edits with the "
              "edits still needed (an empty list if none). As JSON:")


def student_trace(prompt: str, write_up: str, seed: int) -> dict:
    """One run of the student with the write-up right after the problem, where the Student puts any guidance."""
    problem, rules = prompt.split("\n\n" + C.SP.RULES)
    user = "\n\n".join([problem, C.SP.guidance_block("editorial", write_up), C.SP.RULES + rules])
    cfg = S.MODELS[STUDENT]
    res = openrouter.chat(openrouter.request_body(STUDENT, C.SP.messages(user), cfg["sampling"],
                                                  cfg["openrouter"]["max_tokens"], seed), log=C.LOG)
    return C.extract.parse_api(res["reasoning"], res["content"])


def references(trace: dict, width: int = 120) -> list[str]:
    """The places where the trace still names the write-up."""
    return [f"{name}: ...{text[max(0, m.start() - width):m.end() + width]}..."
            for name, text in trace.items() for m in REF_WORDS.finditer(text)]


def remove_references(prompt: str, write_up: str, trace: dict) -> dict | None:
    skipped = []
    for k in range(MAX_PASSES):
        body = {"prompt": prompt, "write_up": write_up, "trace": trace}
        if k:
            body.update(remaining=references(trace), not_applied=skipped)
        edits = C.ask_edits(INSTRUCTIONS, TOOL, LEAD_AGAIN if k else LEAD_FIRST, body)
        trace, skipped = C.apply_edits(trace, edits)
        if k and not edits and not references(trace):
            return trace
    return None


def make_trace(p: dict) -> dict | None:
    for seed in range(1, C.ATTEMPTS + 1):
        run = student_trace(p["prompt"], p["answer"], seed)
        trace = {"reasoning": run["reasoning"], "answer": run["answer"]}
        if not C.accepted_code(p["problem"], trace):
            continue
        try:
            trace = remove_references(p["prompt"], p["answer"], trace)
        except C.api.ApiError as exc:
            if "Request blocked" not in str(exc):
                raise
            continue                           # the content filter rejected the request: the next seed
        code = trace and C.accepted_code(p["problem"], trace, blocks=run["n_code_blocks"])
        if code:
            return {**trace, "code": code}
    return None


if __name__ == "__main__":
    C.main("frontier_editorial", make_trace)
