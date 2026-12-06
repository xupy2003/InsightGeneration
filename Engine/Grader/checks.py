"""Local stop checks, no model calls (../design.md §6.5): a loop, the insertion header written by the student
itself, and the context nearly full. Each returns S events, {kind, pos, detail}, from position start on.
Giving up and unchecked guesses come from the window probe instead."""
import re
import zlib

from . import params as Pm
from .cot import Trace


def loops(trace: Trace, start: int = 0) -> list[dict]:
    """The first stretch of LOOP_CHARS characters from start on (stepping LOOP_STEP) that zlib compresses to
    under LOOP_RATIO of its size."""
    text = trace.text
    for a in range(start, max(start + 1, len(text) - Pm.LOOP_CHARS + 1), Pm.LOOP_STEP):
        chunk = text[a:a + Pm.LOOP_CHARS].encode()
        if len(chunk) < Pm.LOOP_CHARS // 2:
            break
        ratio = len(zlib.compress(chunk, 6)) / len(chunk)
        if ratio < Pm.LOOP_RATIO:
            return [{"kind": "loop", "pos": a,
                     "detail": f"{Pm.LOOP_CHARS} characters compress to {ratio:.1%} of their size"}]
    return []


HEADERS = [re.compile(r"\s+".join(map(re.escape, h.split())), re.IGNORECASE) for h in Pm.INSERT_HEADERS]


def own_header(trace: Trace, start: int = 0) -> list[dict]:
    """The first insertion header (form (a)) in the student's own text: outside the inserted spans."""
    hits = [m.start() for rx in HEADERS for m in rx.finditer(trace.text, start) if not trace.insert_at(m.start())]
    if not hits:
        return []
    pos = min(hits)
    return [{"kind": "insert_header", "pos": pos, "detail": trace.text[pos:pos + 80]}]


def context_full(trace: Trace, start: int = 0) -> list[dict]:
    """Where prompt plus output tokens pass CONTEXT_FULL_TOKENS, estimated from the generated text's characters
    per token. [] when the counts are unknown or stay under the limit."""
    if not trace.output_tokens or trace.prompt_tokens is None:
        return []
    total = trace.prompt_tokens + trace.output_tokens
    if total <= Pm.CONTEXT_FULL_TOKENS:
        return []
    generated = len(trace.text) - trace.gen_start
    pos = trace.gen_start + int((Pm.CONTEXT_FULL_TOKENS - trace.prompt_tokens) * generated / trace.output_tokens)
    pos = min(max(pos, trace.gen_start, start), len(trace.text))
    return [{"kind": "context_full", "pos": pos, "detail": f"{total:,} tokens in all"}]


def local_events(trace: Trace, start: int = 0) -> list[dict]:
    """Every local S event from start on, in text order."""
    return sorted(loops(trace, start) + own_header(trace, start) + context_full(trace, start), key=lambda e: e["pos"])
