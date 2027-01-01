#!/usr/bin/env python3
"""Scrub hint/insight references out of guided math proof traces for SFT.

Uses an LLM editor (default: `gpt-6-luna` via OpenAI Chat Completions) with 1-based
line-number range edits (`apply_edits`) and a 2-pass multi-turn verification loop
(leveraging prefix caching on Pass 2) to remove all references to hints/insights
while keeping mathematical formulas, LaTeX, notation, and unaffected sentences intact.

Where an edited passage references a definition, bijection, or construction that
originally came only from `hint`, the editor briefly states it inline so the scrubbed
trace reads as a self-contained solution derived from `problem` alone.

Supports both:
- Nested `InsightGenMath_100` JSONL rows:
    {"setting": ..., "id": ..., "student": ..., "problem": ..., "insight": ...,
     "traces": [{"reasoning": ..., "output": ...}, ...]}
- Flat JSONL rows:
    {"id": ..., "problem": ..., "insight": ..., "reasoning": ..., "output": ...}

Examples:
    # Dry run (count unique traces & hint-reference hits without API calls)
    python InsightGenMath/scrub_hints.py --input dataset/ --student gemma --dry-run

    # Scrub all Gemma traces in an InsightGenMath_100 directory
    python InsightGenMath/scrub_hints.py \\
        --input dataset/ \\
        --student gemma \\
        --output-dir scrubbed_gemma \\
        --workers 24

    # Scrub a single flat or nested JSONL file
    python InsightGenMath/scrub_hints.py \\
        --input path/to/traces.jsonl \\
        --output-dir scrubbed_out
"""

import argparse
import glob
import hashlib
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from openai import OpenAI

INSTRUCTIONS = """\
You are scrubbing references to a hint from a mathematical solution (`draft_notes` and `final_proof`).

The text was written using a `problem` along with a separate `hint`. Make minimal edits to `draft_notes` and `final_proof` so that every reference to the hint is removed and the text reads as a completely self-contained solution derived from `problem` alone.

Each line in `draft_notes` and `final_proof` is prefixed with a 1-based line number like `L12: ...`.

Find every passage in `draft_notes` or `final_proof` that mentions, quotes, consults, re-reads, defers to, or relies on `hint` (including cases where material from `hint` is attributed to "the prompt", "the text", "the provided ...", "as given", "the insight", "is suggested", or falsely attributed to "the problem"), and rephrase or delete only that hint reference so the mathematical idea is stated naturally as the author's own observation, definition, guess, or check.

Examples:
- "The prompt provides hints about decomposing $G$." -> "Let's try decomposing $G$."
- "Wait, the hint says: if $k \\ge 3$, then $f(n) \\le n^2$." -> "Wait: if $k \\ge 3$, does $f(n) \\le n^2$ hold?"
- "Let me re-read the key lemma hint:" -> "Let me carefully re-check the key lemma:"
- "As established in the provided hints, there exists a bijection $\\psi$." -> "There exists a bijection $\\psi$."
- "...where good sets are defined as above (as in the hints)." -> "...where good sets are defined as above."
- "Let's use the provided graph decomposition." -> "Let's use this graph decomposition."
- "The text says $\\psi$ is injective." (when $\\psi$ appears in `hint`, not `problem`) -> "We need to check whether $\\psi$ is injective."

Rules:
- Make the smallest possible edits. Only edit lines that need changing; keep every other line untouched.
- CRITICAL: When editing a multi-sentence line (especially in `final_proof`), keep EVERY unaffected sentence on that line completely verbatim — NEVER drop definitions, setup sentences, or formulas on the same line.
- Inside an edited line, keep all formulas, LaTeX, notation, bullet markers, and exact leading indentation intact (do not duplicate bullet markers like `* *`). Do not summarize, shorten, fix math errors, or add unrelated proof steps.
- Use `problem` vs. `hint` to tell what belongs: references to statements that genuinely appear in `problem` stay as-is; anything that came from `hint` must NOT be attributed to the hint, the prompt, the text, the problem, or any outside source.
- No words referring to the hint or an external source may remain ("hint", "insight", "provided", "supplied", "suggested by the prompt", "the text says", "re-read", "as we are told", etc.). Standard math phrasing ("Given $x > 0$" referring to an earlier assumption or equation, "by a standard argument") is fine.
- Keep natural grammar, capitalization, and punctuation (avoid stray spaces before punctuation) after every deletion or rephrasing.
- Where an edited passage points to a mathematical definition, bijection, construction, or decomposition from `hint` that is not stated anywhere else in that field, briefly state that specific definition or construction inline so there are no undefined objects or dangling references. Do not insert material that is already stated in the text.

Submit edits via `apply_edits`. Each edit replaces lines `line_start` through `line_end` (inclusive, 1-based) in `field` with `new` (WITHOUT the `L<n>: ` prefix; preserve exact leading spaces). Set `new` to `""` to delete the line(s) entirely. Edits in the same field must not overlap. If nothing needs changing, return an empty list."""

TOOL_CHAT = {
    "type": "function",
    "function": {
        "name": "apply_edits",
        "description": "Line-range edits that remove all references to the hint from draft_notes and final_proof.",
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["edits"],
            "properties": {
                "edits": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["field", "line_start", "line_end", "new"],
                        "properties": {
                            "field": {"type": "string", "enum": ["draft_notes", "final_proof"]},
                            "line_start": {"type": "integer"},
                            "line_end": {"type": "integer"},
                            "new": {"type": "string"},
                        },
                    },
                }
            },
        },
    },
}

RX_STRICT = re.compile(r"\b(hints?|insights?|provided|supplied)\b", re.I)
RX_EXPANDED = re.compile(
    r"\b(hints?|insights?|provided|supplied|prompt|suggested|told|re-?read(?:ing)?)\b"
    r"|\bthe\s+text\s+(?:says|states|gives|mentions|provides)\b"
    r"|\bthe\s+problem\s+(?:includes|provides|gives)\b",
    re.I,
)

# Default pricing per 1M tokens for cost tracking (gpt-6-luna short context)
DEFAULT_PRICING = {
    "gpt-6-luna": (0.10, 0.01, 0.50),  # (input, cached_input, output)
    "gpt-6.2-sol": (2.00, 0.10, 10.00),
}


def number_lines(text: str) -> str:
    return "\n".join(f"L{i}: {ln}" for i, ln in enumerate(text.splitlines(), 1))


def apply_line_edits(doc: dict, edits: list[dict]):
    """Apply non-overlapping 1-based inclusive line-range edits bottom-up."""
    lines_by_field = {f: doc[f].splitlines() for f in ("draft_notes", "final_proof")}
    applied, skipped = [], []
    by_field = {"draft_notes": [], "final_proof": []}

    for e in edits:
        f = e["field"]
        s, end = e["line_start"], e["line_end"]
        n_lines = len(lines_by_field[f])
        if s < 1 or end < s or end > n_lines:
            skipped.append({**e, "error": f"out of bounds (1..{n_lines})"})
            continue
        by_field[f].append(e)

    for f, flist in by_field.items():
        flist.sort(key=lambda x: (x["line_start"], x["line_end"]), reverse=True)
        prev_start = 10**9
        for e in flist:
            s, end = e["line_start"], e["line_end"]
            if end >= prev_start:
                skipped.append({**e, "error": "overlaps another edit"})
                continue
            prev_start = s
            old_slice = "\n".join(lines_by_field[f][s - 1 : end])
            new_clean = re.sub(r"(?m)^L\d+:\s?", "", e["new"])
            # Clean accidental duplicated bullet marker like "*   * "
            new_clean = re.sub(r"(?m)^([ \t]*\*\s+)\*\s+", r"\1", new_clean)
            if s == end and new_clean and "\n" not in new_clean:
                orig_indent = re.match(r"^[ \t]*", old_slice).group(0)
                new_clean = orig_indent + new_clean.lstrip(" \t")
            replacement = [] if new_clean == "" else new_clean.splitlines()
            lines_by_field[f][s - 1 : end] = replacement
            applied.append({**e, "old_actual": old_slice, "new_clean": new_clean})

    return {f: "\n".join(lines_by_field[f]) for f in ("draft_notes", "final_proof")}, applied, skipped


def find_rem(doc: dict, rx) -> dict:
    return {
        f: [f"L{idx}: {ln}" for idx, ln in enumerate(doc[f].splitlines(), 1) if rx.search(ln)]
        for f in ("draft_notes", "final_proof")
    }


def trace_key(problem_id: str, reasoning: str, output: str) -> str:
    return hashlib.sha256(f"{problem_id}\0{reasoning}\0{output}".encode("utf-8")).hexdigest()[:16]


def call_with_retry(client: OpenAI, model: str, reasoning_effort: str, messages: list, retries: int = 4):
    req_kwargs = dict(
        model=model,
        messages=messages,
        tools=[TOOL_CHAT],
        tool_choice={"type": "function", "function": {"name": "apply_edits"}},
    )
    if reasoning_effort:
        req_kwargs["reasoning_effort"] = reasoning_effort

    for att in range(retries):
        try:
            return client.chat.completions.create(**req_kwargs)
        except Exception as exc:
            msg = str(exc)
            if "400" in msg and ("usage policy" in msg.lower() or "invalid prompt" in msg.lower()):
                raise
            if att == retries - 1:
                raise
            time.sleep(1.5 * (2**att))


def scrub_trace(
    client: OpenAI,
    key_id: str,
    item: dict,
    model: str = "gpt-6-luna",
    reasoning_effort: str = "none",
) -> dict:
    orig_doc = {"draft_notes": item["reasoning"], "final_proof": item["output"]}
    # Fast-path: no insight or no regex matches anywhere in reasoning/output
    if not item.get("insight") or not (
        RX_EXPANDED.search(orig_doc["draft_notes"]) or RX_EXPANDED.search(orig_doc["final_proof"])
    ):
        return {
            "key_id": key_id,
            "status": "clean_no_call",
            "reasoning": orig_doc["draft_notes"],
            "output": orig_doc["final_proof"],
            "cost": 0.0,
            "edits": 0,
            "rem_strict": 0,
        }

    body = {
        "problem": item["problem"],
        "hint": item["insight"],
        "solution_numbered": {
            "draft_notes": number_lines(orig_doc["draft_notes"]),
            "final_proof": number_lines(orig_doc["final_proof"]),
        },
    }
    user_msg = (
        "Below are the `problem`, the `hint`, and the line-numbered mathematical solution "
        "(`draft_notes` and `final_proof`), as JSON:\n"
        + json.dumps(body, ensure_ascii=False)
    )
    messages = [
        {"role": "system", "content": INSTRUCTIONS},
        {"role": "user", "content": user_msg},
    ]

    try:
        resp1 = call_with_retry(client, model, reasoning_effort, messages)
        tc1 = resp1.choices[0].message.tool_calls[0]
        edits1 = json.loads(tc1.function.arguments)["edits"]
        edited, applied1, skipped1 = apply_line_edits(orig_doc, edits1)
        rem1 = find_rem(edited, RX_EXPANDED)

        applied2, skipped2 = [], []
        resp2 = None
        if skipped1 or rem1["draft_notes"] or rem1["final_proof"]:
            messages.append(resp1.choices[0].message)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc1.id,
                    "content": json.dumps(
                        {
                            "applied_count": len(applied1),
                            "not_applied": skipped1,
                            "remaining_flagged_lines_with_current_line_numbers": rem1,
                            "note": (
                                "Line numbers above reflect the updated document after Pass 1. "
                                "Fix any remaining lines that still refer to `hint`, `the text`, `re-read`, "
                                "or falsely attribute `hint` material to `the problem`. Keep lines that "
                                "genuinely only refer to `problem`, and never drop unaffected sentences "
                                "on a multi-sentence line. Return an empty list if none remain."
                            ),
                        },
                        ensure_ascii=False,
                    ),
                }
            )
            try:
                resp2 = call_with_retry(client, model, reasoning_effort, messages)
                tc2 = resp2.choices[0].message.tool_calls[0]
                edits2 = json.loads(tc2.function.arguments)["edits"]
                edited, applied2, skipped2 = apply_line_edits(edited, edits2)
            except Exception:
                pass

        u1, u2 = resp1.usage, (resp2.usage if resp2 else None)
        p1_in = u1.prompt_tokens
        p1_c = getattr(getattr(u1, "prompt_tokens_details", None), "cached_tokens", 0) or 0
        p2_in = u2.prompt_tokens if u2 else 0
        p2_c = (getattr(getattr(u2, "prompt_tokens_details", None), "cached_tokens", 0) or 0) if u2 else 0
        tot_in, tot_c = p1_in + p2_in, p1_c + p2_c
        tot_out = u1.completion_tokens + (u2.completion_tokens if u2 else 0)
        in_rate, cached_rate, out_rate = DEFAULT_PRICING.get(model, (0.0, 0.0, 0.0))
        cost = ((tot_in - tot_c) * in_rate + tot_c * cached_rate + tot_out * out_rate) / 1e6

        rem_s = find_rem(edited, RX_STRICT)
        return {
            "key_id": key_id,
            "status": "scrubbed",
            "reasoning": edited["draft_notes"],
            "output": edited["final_proof"],
            "cost": cost,
            "edits": len(applied1) + len(applied2),
            "rem_strict": len(rem_s["draft_notes"]) + len(rem_s["final_proof"]),
        }
    except Exception as exc:
        rem_orig = find_rem(orig_doc, RX_STRICT)
        return {
            "key_id": key_id,
            "status": f"error: {type(exc).__name__}: {str(exc)[:120]}",
            "reasoning": orig_doc["draft_notes"],
            "output": orig_doc["final_proof"],
            "cost": 0.0,
            "edits": 0,
            "rem_strict": len(rem_orig["draft_notes"]) + len(rem_orig["final_proof"]),
        }


def resolve_input_files(inputs: list[str], student: str | None) -> list[tuple[Path, str]]:
    """Resolve CLI --input files/dirs/globs into (path, relative_export_path) tuples."""
    found: list[tuple[Path, str]] = []
    seen = set()
    for raw in inputs:
        p = Path(raw)
        if p.is_dir():
            pattern = f"**/{student}.jsonl" if student else "**/*.jsonl"
            for f in sorted(p.glob(pattern)):
                rp = f.resolve()
                if rp not in seen:
                    seen.add(rp)
                    found.append((f, str(f.relative_to(p))))
        elif p.is_file():
            rp = p.resolve()
            if rp not in seen:
                seen.add(rp)
                found.append((p, p.name))
        else:
            for m in sorted(glob.glob(raw, recursive=True)):
                mp = Path(m)
                if mp.is_file():
                    if student and mp.stem != student:
                        continue
                    rp = mp.resolve()
                    if rp not in seen:
                        seen.add(rp)
                        found.append((mp, mp.name))
    return found


def iter_row_traces(row: dict):
    """Yield (reasoning, output) pairs from either nested (`traces: [...]`) or flat rows."""
    if "traces" in row and isinstance(row["traces"], list):
        for t in row["traces"]:
            yield t.get("reasoning", ""), t.get("output", "")
    else:
        yield row.get("reasoning", ""), row.get("output", "")


def main():
    ap = argparse.ArgumentParser(description="Scrub hint/insight references out of guided math proof traces.")
    ap.add_argument(
        "--input",
        nargs="+",
        required=True,
        help="Input JSONL file(s), glob pattern(s), or directory (e.g. InsightGenMath_100 checkout).",
    )
    ap.add_argument(
        "--student",
        default=None,
        help="Optional student filename filter when --input is a directory/glob (e.g. gemma or qwen).",
    )
    ap.add_argument("--output-dir", default="scrubbed_output", help="Output directory for scrubbed JSONL files.")
    ap.add_argument(
        "--flat-output",
        default=None,
        help="Path for deduplicated flat SFT JSONL (default: <output-dir>/dedup_sft.jsonl).",
    )
    ap.add_argument(
        "--cache",
        default=None,
        help="Incremental JSONL cache path for resume (default: <output-dir>/scrub_cache.jsonl).",
    )
    ap.add_argument("--model", default="gpt-6-luna", help="OpenAI editor model ID (default: gpt-6-luna).")
    ap.add_argument(
        "--reasoning-effort",
        default="none",
        help="reasoning_effort passed to Chat Completions (default: none; empty string to omit).",
    )
    ap.add_argument("--workers", type=int, default=24, help="Concurrent API workers (default: 24).")
    ap.add_argument(
        "--drop-errors",
        action="store_true",
        help="Exclude rows that errored with remaining strict hint references from the flat SFT export.",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="Count unique traces and regex hits without calling the OpenAI API.",
    )
    args = ap.parse_args()

    input_files = resolve_input_files(args.input, args.student)
    if not input_files:
        raise SystemExit(f"No input JSONL files found for --input={args.input} --student={args.student}")

    unique_items: dict[str, dict] = {}
    ordered_keys: list[str] = []
    raw_trace_count = 0

    for fpath, rel_name in input_files:
        with fpath.open(encoding="utf-8") as fp:
            for line in fp:
                if not line.strip():
                    continue
                r = json.loads(line)
                pid = str(r.get("id", ""))
                setting = r.get("setting") or Path(rel_name).parent.name or Path(rel_name).stem
                insight = r.get("insight") or r.get("hint") or ""
                for reasoning, output in iter_row_traces(r):
                    raw_trace_count += 1
                    h = trace_key(pid, reasoning, output)
                    if h not in unique_items:
                        unique_items[h] = {
                            "id": pid,
                            "setting": setting,
                            "student": r.get("student") or args.student or "",
                            "problem": r["problem"],
                            "insight": insight,
                            "reasoning": reasoning,
                            "output": output,
                        }
                        ordered_keys.append(h)

    n_need_scrub = sum(
        1
        for k in ordered_keys
        if unique_items[k]["insight"]
        and (
            RX_EXPANDED.search(unique_items[k]["reasoning"])
            or RX_EXPANDED.search(unique_items[k]["output"])
        )
    )
    n_strict = sum(
        1
        for k in ordered_keys
        if RX_STRICT.search(unique_items[k]["reasoning"]) or RX_STRICT.search(unique_items[k]["output"])
    )
    print(
        f"Loaded {len(input_files)} file(s): {raw_trace_count} raw traces -> {len(ordered_keys)} unique | "
        f"strict_hits={n_strict} ({100 * n_strict / max(len(ordered_keys), 1):.1f}%) | "
        f"to_scrub(expanded)={n_need_scrub} ({100 * n_need_scrub / max(len(ordered_keys), 1):.1f}%)",
        flush=True,
    )
    if args.dry_run:
        return

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    cache_path = Path(args.cache) if args.cache else out_dir / "scrub_cache.jsonl"
    flat_path = Path(args.flat_output) if args.flat_output else out_dir / "dedup_sft.jsonl"

    done: dict[str, dict] = {}
    if cache_path.exists():
        with cache_path.open(encoding="utf-8") as fp:
            for line in fp:
                if line.strip():
                    rec = json.loads(line)
                    done[rec["key_id"]] = rec

    todo = [k for k in ordered_keys if k not in done]
    print(
        f"Total unique traces: {len(ordered_keys)} | Cached: {len(done)} | To process: {len(todo)} | model={args.model}",
        flush=True,
    )

    client = OpenAI()
    t0 = time.time()
    lock = threading.Lock()
    tot_cost = sum(r.get("cost", 0.0) for r in done.values())
    n_err = sum(1 for r in done.values() if str(r.get("status", "")).startswith("error"))
    n_done = len(done)

    if todo:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        with cache_path.open("a", encoding="utf-8") as cache_fp:
            with ThreadPoolExecutor(max_workers=args.workers) as ex:
                futs = {
                    ex.submit(scrub_trace, client, k, unique_items[k], args.model, args.reasoning_effort): k
                    for k in todo
                }
                for f in as_completed(futs):
                    rec = f.result()
                    with lock:
                        done[rec["key_id"]] = rec
                        cache_fp.write(json.dumps(rec, ensure_ascii=False) + "\n")
                        cache_fp.flush()
                        tot_cost += rec["cost"]
                        n_done += 1
                        if str(rec["status"]).startswith("error"):
                            n_err += 1
                        if n_done % 50 == 0 or n_done == len(ordered_keys):
                            el = time.time() - t0
                            rem_strict_tot = sum(r["rem_strict"] for r in done.values())
                            print(
                                f"[{n_done}/{len(ordered_keys)}] elapsed={el:.1f}s | cost=${tot_cost:.3f} | "
                                f"errors={n_err} | total_rem_strict_lines={rem_strict_tot}",
                                flush=True,
                            )

    # Export deduplicated flat SFT JSONL
    flat_path.parent.mkdir(parents=True, exist_ok=True)
    exported_flat = 0
    with flat_path.open("w", encoding="utf-8") as out_fp:
        for k in ordered_keys:
            orig = unique_items[k]
            res = done[k]
            if args.drop_errors and str(res["status"]).startswith("error") and res["rem_strict"] > 0:
                continue
            out_fp.write(
                json.dumps(
                    {
                        "id": orig["id"],
                        "setting": orig["setting"],
                        "student": orig["student"],
                        "problem": orig["problem"],
                        "reasoning": res["reasoning"],
                        "output": res["output"],
                        "scrub_status": res["status"],
                        "scrub_edits": res["edits"],
                        "rem_strict": res["rem_strict"],
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
            exported_flat += 1

    # Also mirror per-file scrubbed JSONLs (without the `insight`/`hint` field)
    for fpath, rel_name in input_files:
        dst = out_dir / rel_name
        dst.parent.mkdir(parents=True, exist_ok=True)
        with fpath.open(encoding="utf-8") as in_fp, dst.open("w", encoding="utf-8") as out_fp:
            for line in in_fp:
                if not line.strip():
                    continue
                r = json.loads(line)
                pid = str(r.get("id", ""))
                if "traces" in r and isinstance(r["traces"], list):
                    new_traces = []
                    for t in r["traces"]:
                        h = trace_key(pid, t.get("reasoning", ""), t.get("output", ""))
                        res = done[h]
                        new_traces.append({"reasoning": res["reasoning"], "output": res["output"]})
                    out_row = {k: v for k, v in r.items() if k not in ("insight", "hint", "traces")}
                    out_row["traces"] = new_traces
                else:
                    h = trace_key(pid, r.get("reasoning", ""), r.get("output", ""))
                    res = done[h]
                    out_row = {k: v for k, v in r.items() if k not in ("insight", "hint")}
                    out_row["reasoning"] = res["reasoning"]
                    out_row["output"] = res["output"]
                out_fp.write(json.dumps(out_row, ensure_ascii=False) + "\n")

    print(
        f"DONE! Saved {flat_path} ({exported_flat} unique traces) + {len(input_files)} mirrored file(s) in {out_dir}. "
        f"Total cost: ${tot_cost:.3f}, errors: {n_err}",
        flush=True,
    )


if __name__ == "__main__":
    main()
