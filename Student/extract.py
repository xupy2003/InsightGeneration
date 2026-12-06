"""From a run's generated text to its one submission.

Local backend: the prompt ends with the template's `<think>\\n`, so the generated text starts inside
the reasoning. The first `</think>` ends it; everything after is the final answer. API backend: the
reasoning and the final answer come back as separate fields (parse_api). Either way the submission is
the last C++ code block of the final answer (preferring one that defines `main`). Code inside the
reasoning is never submitted: a run that did not finish its reasoning, or whose answer has no code
block, has no submission and counts as a failure.

status:
  answered    the answer has a C++ code block; it is the submission
  no_code     the reasoning ended but the answer has no complete C++ code block
  no_answer   the reasoning never ended (the context window filled up, or the turn ended inside it)

Gemma 4 continuations (parse_merged): a raw /completions continuation of a Gemma thought comes back as one
string. Gemma's thought ends with the special token <channel|>; CoreWeave keeps it, but Parasail (the
provider used for continuations) strips it, so the answer's first character follows the thought's last
one directly ("...is sufficient.```cpp"). The boundary is then the last C++ fence glued to the text
before it, or a closing fence glued to the answer's first sentence (a thought that ends with a code
block, "...}\n```The problem asks"). When the answer opens with prose after a prose thought (about 11% of
Gemma's baseline answers) there is no such mark: the submission is the last C++ block of the whole text and the record is flagged
boundary "unknown", because an answer without code would then submit a block from the thought.
Checked 2026-12-03 on 374 Gemma baseline records joined without a boundary: the submitted program
matched the judged one in all 374, and the boundary was exact for all 332 answers that open with code
(re-checked on 422 after the closing-fence rule was added: program 422/422, boundary exact 378, unknown 44).
"""
import re

THINK_END = "</think>"
END_MARKERS = ("<|im_end|>", "<|endoftext|>", "</s>")

CPP_TAGS = {"cpp", "c++", "cc", "cxx", "hpp", "c"}

# A fenced block: an opening fence at the start of a line with an optional info string, the body, and
# a closing fence at the start of a line. Fences may be indented (a block inside a list item).
_FENCE = re.compile(r"^[ \t]*```[ \t]*([^\n`]*)\n(.*?)^[ \t]*```[ \t]*$", re.M | re.S)


def strip_end(text: str) -> str:
    """Drop the end-of-turn token(s) the decoder may have kept at the end."""
    t = text
    changed = True
    while changed:
        changed = False
        s = t.rstrip()
        for m in END_MARKERS:
            if s.endswith(m):
                t, changed = s[: -len(m)], True
    return t


def split(text: str) -> tuple[str, str | None]:
    """(reasoning, answer); answer is None when the reasoning never ended."""
    text = strip_end(text)
    i = text.find(THINK_END)
    if i < 0:
        return text, None
    return text[:i], text[i + len(THINK_END):]


def _looks_like_cpp(body: str) -> bool:
    return "#include" in body or re.search(r"\bint\s+main\s*\(", body) is not None


def code_blocks(answer: str) -> list[tuple[str, str]]:
    """[(tag, body)] of every complete fenced block in the answer, in order."""
    out = []
    for m in _FENCE.finditer(answer):
        info = m.group(1).strip().split()
        tag = info[0].lower() if info else ""
        out.append((tag, m.group(2)))
    return out


def submission(answer: str) -> tuple[str | None, int]:
    """(code, number of C++ blocks in the answer). C++ blocks: tagged cpp/c++/cc/... or untagged
    blocks that look like C++. The last block defining main wins, else the last C++ block."""
    blocks = [(t, b) for t, b in code_blocks(answer)
              if t in CPP_TAGS or (t == "" and _looks_like_cpp(b))]
    if not blocks:
        return None, 0
    with_main = [b for _, b in blocks if re.search(r"\bmain\s*\(", b)]
    code = (with_main or [b for _, b in blocks])[-1]
    return code.strip("\n") + "\n", len(blocks)


def parse(text: str) -> dict:
    """{reasoning, answer, code, status, n_code_blocks} for one run's generated text (local backend:
    the raw continuation of the prompt, reasoning and answer in one string)."""
    reasoning, answer = split(text)
    if answer is None:
        return {"reasoning": reasoning, "answer": None, "code": None, "status": "no_answer",
                "n_code_blocks": 0}
    code, n = submission(answer)
    return {"reasoning": reasoning, "answer": answer, "code": code,
            "status": "answered" if code is not None else "no_code", "n_code_blocks": n}


GEMMA_THOUGHT_END = "<channel|>"
GEMMA_END_MARKERS = ("<turn|>", "<eos>")
# where the answer began, once <channel|> was stripped: an opening C++ fence glued to the character before
# it (the answer opens with code), or a closing fence at the start of a line glued to a capitalised word and
# a space (the thought ends with a code block, the answer opens with prose; no info string looks like that)
_GLUED_CPP = re.compile(r"(?<=\S)```[ \t]*(?:cpp|c\+\+|cc|cxx)\b", re.I)
_GLUED_CLOSE = re.compile(r"^[ \t]*```(?=[A-Z][a-z]* )", re.M)


def _cpp_fences(text: str) -> list:
    """Match objects of the complete C++ blocks of `text` (as submission() counts them), in order."""
    out = []
    for m in _FENCE.finditer(text):
        info = m.group(1).strip().split()
        tag = info[0].lower() if info else ""
        if tag in CPP_TAGS or (tag == "" and _looks_like_cpp(m.group(2))):
            out.append(m)
    return out


def parse_merged(text: str, finish_reason: str | None = None) -> dict:
    """{reasoning, answer, code, status, n_code_blocks, boundary} for a raw continuation of a Gemma 4 thought
    (the prompt ends inside the thought, after `<|channel>thought\\n`). `reasoning` is the continued
    thought only. boundary:
      marker       the text kept <channel|> (CoreWeave)
      glued_fence  <channel|> was stripped (Parasail); the answer starts at the last glued fence: an
                   opening C++ fence glued to the text before it, or right after a closing fence glued
                   to the answer's first sentence
      unknown      no marker and no glued fence: the answer starts at the submitted block at the latest,
                   so `reasoning` may end with the answer's opening prose; with no C++ block at all the run
                   is no_code (stop) or no_answer (length)
    """
    t = text
    changed = True
    while changed:
        changed = False
        s = t.rstrip()
        for m in GEMMA_END_MARKERS:
            if s.endswith(m):
                t, changed = s[: -len(m)], True
    if GEMMA_THOUGHT_END in t:
        i = t.index(GEMMA_THOUGHT_END)
        reasoning, answer, boundary = t[:i], t[i + len(GEMMA_THOUGHT_END):], "marker"
    else:
        glued = [m.start() for m in _GLUED_CPP.finditer(t)] + [m.end() for m in _GLUED_CLOSE.finditer(t)]
        if glued:
            i = max(glued)
            reasoning, answer, boundary = t[:i], t[i:], "glued_fence"
        else:
            blocks = _cpp_fences(t)
            if not blocks:
                status = "no_answer" if finish_reason == "length" else "no_code"
                return {"reasoning": t, "answer": None, "code": None, "status": status, "n_code_blocks": 0,
                        "boundary": "unknown"}
            with_main = [m for m in blocks if re.search(r"\bmain\s*\(", m.group(2))]
            i = (with_main or blocks)[-1].start()
            reasoning, answer, boundary = t[:i], t[i:], "unknown"
    code, n = submission(answer)
    return {"reasoning": reasoning, "answer": answer, "code": code,
            "status": "answered" if code is not None else "no_code", "n_code_blocks": n, "boundary": boundary}


def parse_api(reasoning: str | None, content: str | None) -> dict:
    """The same for the API backend, which returns the reasoning and the final answer separately. A
    provider that leaves the reasoning inline (`...</think>answer`) is split as the local text is. An
    empty answer is no_answer: the reasoning used the whole budget, or the turn ended without one (the
    record's finish_reason tells which)."""
    reasoning = reasoning or ""
    content = strip_end(content or "")
    if THINK_END in content:
        inline, content = split(content)
        reasoning += inline
    if not content.strip():
        return {"reasoning": reasoning, "answer": None, "code": None, "status": "no_answer",
                "n_code_blocks": 0}
    code, n = submission(content)
    return {"reasoning": reasoning, "answer": content, "code": code,
            "status": "answered" if code is not None else "no_code", "n_code_blocks": n}
