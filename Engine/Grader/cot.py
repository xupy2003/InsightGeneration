"""A chain of thought as the grader reads it (../design.md §6.1, §6.4). Text work only, no model calls.

One text holds the student's output: its reasoning, then its final answer (from `answer_start`). Inserted
spans, the engine's guidance, lie inside the reasoning. Positions everywhere are character offsets into this
text, so a continuation, whose text starts with its prefix unchanged, keeps the positions of the prefix.

A unit is a piece of at most UNIT_CHARS characters that ends at a paragraph or line break and never crosses
the reasoning/answer boundary or the edge of an inserted span; its kind is reasoning, answer or inserted. A
window holds consecutive units, at most WINDOW_CHARS characters. Unit ids are local to their window (U1, U2,
...), so a window probe's request depends only on the window's text.
"""
import re
from dataclasses import dataclass, field

from . import params as Pm

KINDS = ("reasoning", "answer", "inserted")


@dataclass(frozen=True)
class Insert:
    """The inserted span text[start:end]: the guidance on `node` at `level`, from writer call `id`."""
    start: int
    end: int
    node: str | None = None
    level: int | None = None
    id: str = ""


@dataclass
class Trace:
    """What the grader knows of one chain of thought. accepted is the judge's verdict on the program, for the
    engine's own decisions. verdict is its type (AC, WA, TLE, ...); a probe learns only that a program exceeded
    the time limit (the speed probe, user decision 2026-12-04), and the writer and the student never see a
    verdict. prompt_tokens and output_tokens describe the call that wrote text[gen_start:] (a continuation's
    prefix ends at gen_start)."""
    text: str
    answer_start: int
    inserts: tuple = ()
    code: str | None = None
    accepted: bool | None = None
    verdict: str | None = None
    prompt_tokens: int | None = None
    output_tokens: int | None = None
    gen_start: int = 0
    finish_reason: str | None = None
    label: str = ""
    meta: dict = field(default_factory=dict)

    def __post_init__(self):
        if not 0 <= self.answer_start <= len(self.text):
            raise ValueError("answer_start lies outside the text")
        if not 0 <= self.gen_start <= len(self.text):
            raise ValueError("gen_start lies outside the text")
        self.inserts = tuple(sorted(self.inserts, key=lambda i: i.start))
        last = 0
        for ins in self.inserts:
            if not last <= ins.start < ins.end <= self.answer_start:
                raise ValueError(f"insert {ins.id or ins.start}: spans must be disjoint, non-empty and inside the reasoning")
            last = ins.end

    @property
    def reasoning(self) -> str:
        return self.text[:self.answer_start]

    @property
    def answer(self) -> str:
        return self.text[self.answer_start:]

    def insert_at(self, pos: int) -> Insert | None:
        return next((i for i in self.inserts if i.start <= pos < i.end), None)

    def kind_at(self, pos: int) -> str:
        if pos >= self.answer_start:
            return "answer"
        return "inserted" if self.insert_at(pos) else "reasoning"

    @classmethod
    def from_record(cls, rec: dict, label: str | None = None) -> "Trace":
        """A Student record (Student/records.py): reasoning, answer, code, accepted, the verdict (`judge`) and
        token counts. A continuation record adds `inserts` ([{start, end, node, level, id}]) and `gen_start`."""
        reasoning, answer = rec.get("reasoning") or "", rec.get("answer") or ""
        run = rec.get("run")
        if label is None:
            label = f"{rec.get('model')} {rec.get('problem')}" + (f" run{run:02d}" if isinstance(run, int) else "")
        return cls(text=reasoning + answer, answer_start=len(reasoning),
                   inserts=tuple(Insert(**i) for i in rec.get("inserts") or []),
                   code=rec.get("code"), accepted=rec.get("accepted"),
                   verdict=rec.get("verdict") or (rec.get("judge") or {}).get("verdict"),
                   prompt_tokens=rec.get("prompt_tokens"), output_tokens=rec.get("output_tokens"),
                   gen_start=rec.get("gen_start") or 0, finish_reason=rec.get("finish_reason"), label=label,
                   meta={k: rec.get(k) for k in ("problem", "model", "arm", "run", "seed") if k in rec})


def pieces(text: str, limit: int, start: int = 0, end: int | None = None):
    """Bounds of consecutive pieces of text[start:end], each at most limit characters, ending at a paragraph
    or line break when one is in the second half."""
    end = len(text) if end is None else end
    while start < end:
        stop = min(start + limit, end)
        if stop < end:
            floor = start + limit // 2
            for sep in ("\n\n", "\n"):
                found = text.rfind(sep, floor, stop)
                if found >= 0:
                    stop = found + len(sep)
                    break
        yield start, stop
        start = stop


def segments(trace: Trace, start: int = 0) -> list[tuple]:
    """(a, b, kind, insert): the stretches of text[start:] that each have one kind."""
    cuts = {start, len(trace.text)}
    if start < trace.answer_start:
        cuts.add(trace.answer_start)
    for ins in trace.inserts:
        cuts.update(x for x in (ins.start, ins.end) if x > start)
    cuts = sorted(cuts)
    out = []
    for a, b in zip(cuts, cuts[1:]):
        ins = None if a >= trace.answer_start else trace.insert_at(a)
        out.append((a, b, "answer" if a >= trace.answer_start else "inserted" if ins else "reasoning", ins))
    return out


def units(trace: Trace, start: int = 0, unit_chars: int | None = None) -> list[dict]:
    """The units of text[start:], in order: {start, end, kind, insert, node, text}."""
    unit_chars = unit_chars or Pm.UNIT_CHARS
    out = []
    for a, b, kind, ins in segments(trace, start):
        for s, e in pieces(trace.text, unit_chars, a, b):
            if trace.text[s:e].strip():
                out.append({"start": s, "end": e, "kind": kind, "insert": ins.id if ins else None,
                            "node": ins.node if ins else None, "text": trace.text[s:e]})
    return out


def windows(trace: Trace, start: int = 0, unit_chars: int | None = None,
            window_chars: int | None = None) -> list[dict]:
    """The windows of text[start:], in order: {index (from 1), start, end, chars, units}; unit ids U1, U2, ...
    restart in every window."""
    unit_chars, window_chars = unit_chars or Pm.UNIT_CHARS, window_chars or Pm.WINDOW_CHARS
    if window_chars < unit_chars:
        raise ValueError("window_chars must be at least unit_chars")
    groups, current, size = [], [], 0
    for unit in units(trace, start, unit_chars):
        if current and size + len(unit["text"]) > window_chars:
            groups.append(current)
            current, size = [], 0
        current.append(unit)
        size += len(unit["text"])
    if current:
        groups.append(current)
    return [{"index": i, "start": g[0]["start"], "end": g[-1]["end"], "chars": sum(len(u["text"]) for u in g),
             "units": [dict(u, id=f"U{k}") for k, u in enumerate(g, 1)]}
            for i, g in enumerate(groups, 1)]


def locate(window: dict, unit_id, quote) -> int | None:
    """The position of quote in the text: where it starts in the unit, plus the unit's start."""
    unit = next((u for u in window["units"] if u["id"] == unit_id), None)
    if unit is None or not isinstance(quote, str) or not quote:
        return None
    i = unit["text"].find(quote)
    return None if i < 0 else unit["start"] + i


FENCE = re.compile(r"```")
# a save point lies at the start of a line: after a blank line, or after a line that ends a sentence (closing
# backticks, dollars, brackets or quotes may follow the full stop). Qwen and Gemma often write nested bullet
# lists with single newlines (Qwen 2025/J run01: 660 line breaks, 2 blank lines), so blank lines alone are too few.
BREAK = re.compile(r"(?:\n[ \t]*\n|[.?!][)\]`'\"$*_]*[ \t]*\n)")


def code_spans(text: str, end: int | None = None) -> list[tuple[int, int]]:
    """[(a, b)]: the stretches of text[:end] inside ``` fences; an unclosed fence runs to end."""
    end = len(text) if end is None else end
    spans, open_at = [], None
    for m in FENCE.finditer(text, 0, end):
        if open_at is None:
            open_at = m.start()
        else:
            spans.append((open_at, m.end()))
            open_at = None
    if open_at is not None:
        spans.append((open_at, end))
    return spans


def breaks(trace: Trace, lo: int = 0, hi: int | None = None) -> list[int]:
    """Where a save point may lie (§6.4): the start of a line of the reasoning that follows a blank line or a
    line ending a sentence; outside code blocks and inserted spans (an insertion's start, the cut it was put
    at, is allowed); not followed by a code fence; at least MIN_TAIL_CHARS before the end of the reasoning;
    within [lo, hi]."""
    limit = trace.answer_start - Pm.MIN_TAIL_CHARS
    hi = limit if hi is None else min(hi, limit)
    if hi <= 0 or hi < lo:
        return []
    code = code_spans(trace.text, trace.answer_start)
    out, k = [], 0
    for m in BREAK.finditer(trace.text, max(0, lo - 8), trace.answer_start):
        p = m.end()
        if p < lo or p <= 0:
            continue
        if p > hi:
            break
        while k < len(code) and code[k][1] <= p:
            k += 1
        if k < len(code) and code[k][0] < p:
            continue                                   # inside a code block
        if any(i.start < p <= i.end for i in trace.inserts):
            continue                                   # inside an inserted span or right after it
        if trace.text[p:p + 200].lstrip().startswith("```"):
            continue                                   # right before a code block
        if out and out[-1] == p:
            continue
        out.append(p)
    return out
