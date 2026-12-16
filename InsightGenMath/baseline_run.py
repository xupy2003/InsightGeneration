import json
import os
import re
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from openai import OpenAI

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"


def prompt_model(router, system_prompt, input_prompt, model_id, reasoning_effort=None, max_tokens=None, provider=None):
    """Query a student model through a configured API router and return its answer and reasoning trace.

    Args:
        router (str): API backend to route through. Supports ``"openrouter"`` and
            ``"anthropic"``; ``"openai"`` is reserved for future support.
        system_prompt (str | None): Optional system-level instruction prepended to the prompt.
        input_prompt (str): User prompt sent to the student model.
        model_id (str): Model identifier for the chosen router (e.g. ``"qwen/qwen3.6-35b-a3b"``
            on OpenRouter).
        reasoning_effort (str | None): Standard reasoning effort level (e.g. ``"minimal"``,
            ``"low"``, ``"medium"``, ``"high"``, ``"xhigh"``, ``"max"``, ``"none"``), or
            ``None`` for the provider default.
        max_tokens (int | None): Optional maximum completion tokens (including reasoning tokens).

    Returns:
        dict: Response payload with keys:
            - ``"output"`` (str): Final assistant response text.
            - ``"reasoning"`` (str): Reasoning trace emitted by the model (empty string if none).
            - ``"finish_reason"`` (str | None): Completion stop reason from the provider.
            - ``"usage"`` (dict | None): Token counts (and cost metadata when returned).

    Raises:
        ValueError: If ``router`` is unrecognized or the required API key is not set.
        NotImplementedError: If ``router`` is ``"anthropic"`` or ``"openai"`` (not yet implemented).
    """
    router_name = router.strip().lower()

    if router_name == "openrouter":
        api_key = os.environ.get("OPENROUTER_API_KEY")
        if not api_key:
            raise ValueError("OPENROUTER_API_KEY environment variable is not set.")

        client = OpenAI(base_url=OPENROUTER_BASE_URL, api_key=api_key, timeout=3600)

        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": input_prompt})

        extra_body = {"usage": {"include": True}}
        if reasoning_effort:
            extra_body["reasoning"] = {"effort": reasoning_effort}
        if provider:
            extra_body["provider"] = provider

        req_kwargs = {
            "model": model_id,
            "messages": messages,
            "stream": True,
            "extra_body": extra_body,
        }
        if max_tokens is not None:
            req_kwargs["max_tokens"] = max_tokens

        stream = client.chat.completions.create(**req_kwargs)

        output_chunks = []
        reasoning_chunks = []
        finish_reason = None
        usage = None

        for chunk in stream:
            if chunk.usage is not None:
                usage = chunk.usage.model_dump()
            for choice in chunk.choices or []:
                delta = choice.delta
                if delta is not None:
                    reasoning_piece = getattr(delta, "reasoning", None)
                    if reasoning_piece:
                        reasoning_chunks.append(reasoning_piece)
                    if delta.content:
                        output_chunks.append(delta.content)
                if choice.finish_reason is not None:
                    finish_reason = choice.finish_reason

        if finish_reason == "error":
            raise RuntimeError(f"OpenRouter stream ended with finish_reason='error' for {model_id}.")

        return {
            "output": "".join(output_chunks),
            "reasoning": "".join(reasoning_chunks),
            "finish_reason": finish_reason,
            "usage": usage,
        }

    if router_name == "anthropic":
        from anthropic import Anthropic

        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            raise ValueError("ANTHROPIC_API_KEY environment variable is not set.")

        client = Anthropic(api_key=api_key, timeout=3600, max_retries=4)
        kwargs = {
            "model": model_id,
            "max_tokens": max_tokens or 128000,
            "messages": [{"role": "user", "content": input_prompt}],
        }
        if system_prompt:
            kwargs["system"] = system_prompt
        if reasoning_effort:
            kwargs["thinking"] = {"type": "adaptive"}
            kwargs["output_config"] = {"effort": reasoning_effort}

        with client.messages.stream(**kwargs) as stream:
            resp = stream.get_final_message()

        output_text = "".join(b.text for b in resp.content if b.type == "text")
        reasoning_text = "".join(
            getattr(b, "thinking", "") for b in resp.content if b.type == "thinking"
        )
        return {
            "output": output_text,
            "reasoning": reasoning_text,
            "finish_reason": resp.stop_reason,
            "usage": resp.usage.model_dump() if resp.usage is not None else None,
        }

    if router_name == "openai":
        raise NotImplementedError(f"Router '{router_name}' is not implemented yet.")

    raise ValueError(f"Unsupported router: {router!r}. Expected 'openrouter', 'anthropic', or 'openai'.")


def attempt_proof(claim, model_args, output_dir, output_tag):
    """Prompt a model to prove ``claim`` and save its reasoning and output to ``<output_dir>/<output_tag>.json``."""
    args = dict(model_args)
    system_prompt = args.pop("system_prompt", "You are an expert mathematician. You are given the following mathematical claim--")
    input_prompt = f"{claim.strip()}\n\nPlease provide a rigorous and detailed proof for the above statement."

    res = prompt_model(system_prompt=system_prompt, input_prompt=input_prompt, **args)

    record = {
        "claim": claim,
        "system_prompt": system_prompt,
        "input_prompt": input_prompt,
        "model_args": dict(model_args),
        "reasoning": res["reasoning"],
        "output": res["output"],
        "finish_reason": res["finish_reason"],
        "usage": res["usage"],
    }
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{output_tag}.json"
    out_path.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
    return record


def queue_proof_batch(
    questions_xml_path,
    output_dir,
    model_args=None,
    max_workers=4,
    skip_existing=True,
    limit=None,
    num_samples=1,
):
    """Parse ``questions_xml_path`` and run ``attempt_proof`` in parallel.

    When ``num_samples == 1``, saves ``<output_dir>/proofs/proof_<question_no>.json``.
    When ``num_samples > 1``, saves ``<output_dir>/run_<k>/proofs/proof_<question_no>.json`` for ``k`` in ``0..num_samples-1``.
    """
    model_args = dict(
        model_args
        or {
            "router": "openrouter",
            "model_id": "nvidia/nemotron-3-ultra-550b-a55b",
            "reasoning_effort": "high",
        }
    )
    questions = ET.parse(questions_xml_path).getroot().findall("question")
    if limit is not None:
        questions = questions[:limit]
    base_dir = Path(output_dir)
    n_samples = max(1, int(num_samples))

    def _run_one(pos, q, sample_idx):
        q_no = q.attrib.get("no", str(pos))
        qid = q.attrib.get("id", f"q{q_no}")
        paper_code = q.attrib.get("paper")
        idx = q.attrib.get("index")
        claim = (q.text or "").strip()
        proofs_dir = base_dir / "proofs" if n_samples == 1 else base_dir / f"run_{sample_idx}" / "proofs"
        output_tag = f"proof_{q_no}"
        out_path = proofs_dir / f"{output_tag}.json"
        label = f"#{q_no} ({qid})" if n_samples == 1 else f"#{q_no} ({qid}) [run {sample_idx}]"

        if skip_existing and out_path.exists():
            print(f"[skip] {label} -> {out_path}", flush=True)
            return {"no": q_no, "sample": sample_idx, "id": qid, "paper": paper_code, "index": idx, "output_path": out_path, "skipped": True, "error": None}

        print(f"[start] {label}", flush=True)
        attempt_proof(claim, model_args, proofs_dir, output_tag)
        print(f"[done]  {label} -> {out_path}", flush=True)
        return {"no": q_no, "sample": sample_idx, "id": qid, "paper": paper_code, "index": idx, "output_path": out_path, "skipped": False, "error": None}

    results = []
    with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
        futures = {
            pool.submit(_run_one, pos, q, s): (pos, q, s)
            for s in range(n_samples)
            for pos, q in enumerate(questions)
        }
        for fut in as_completed(futures):
            pos, q, s = futures[fut]
            try:
                results.append(fut.result())
            except Exception as e:
                q_no = q.attrib.get("no", str(pos))
                qid = q.attrib.get("id", f"q{q_no}")
                label = f"#{q_no} ({qid})" if n_samples == 1 else f"#{q_no} ({qid}) [run {s}]"
                print(f"[fail]  {label}: {e}", flush=True)
                results.append(
                    {
                        "no": q_no,
                        "sample": s,
                        "id": qid,
                        "paper": q.attrib.get("paper"),
                        "index": q.attrib.get("index"),
                        "output_path": None,
                        "skipped": False,
                        "error": str(e),
                    }
                )

    return results

def _load_answers(answers_source):
    """Load candidate proofs keyed by question number from an XML file or a directory of ``proof_<no>.json`` files."""
    path = Path(answers_source)
    answers = {}
    if path.is_dir():
        proofs_dir = path / "proofs" if (path / "proofs").is_dir() and not any(path.glob("proof_*.json")) else path
        for p in sorted(proofs_dir.glob("proof_*.json")):
            q_no = p.stem.removeprefix("proof_")
            rec = json.loads(p.read_text(encoding="utf-8"))
            answers[q_no] = rec.get("output") or ""
        return answers

    root = ET.parse(path).getroot()
    for pos, elem in enumerate(root):
        q_no = elem.attrib.get("no", str(pos))
        answers[q_no] = (elem.text or "").strip()
    return answers


def _parse_grading_xml(text):
    """Parse ``<grading>...</grading>`` XML output (regex-based so raw math '<'/'>' inside critiques don't break XML parsing)."""
    block_m = re.search(r"<grading>(.*?)</grading>", text, flags=re.DOTALL | re.IGNORECASE)
    body = block_m.group(1) if block_m else text

    def _tag(src, name, last=False):
        matches = re.findall(rf"<{name}>(.*?)</{name}>", src, flags=re.DOTALL | re.IGNORECASE)
        if not matches:
            return ""
        return (matches[-1] if last else matches[0]).strip()

    issues = []
    for issue_m in re.finditer(r"<issue>(.*?)</issue>", _tag(body, "issues"), flags=re.DOTALL | re.IGNORECASE):
        ib = issue_m.group(1)
        issues.append(
            {
                "severity": _tag(ib, "severity").lower(),
                "quote": _tag(ib, "quote"),
                "explanation": _tag(ib, "explanation"),
            }
        )

    return {
        "critique": _tag(body, "critique"),
        "issues": issues,
        "verdict": _tag(body, "verdict", last=True).lower(),
        "correctness": _tag(body, "correctness", last=True).lower(),
    }


def grade_batch(
    questions_xml,
    answers_xml,
    model=None,
    grade_prompt=None,
    output_dir=None,
    max_workers=4,
    skip_existing=True,
    limit=None,
):
    """Grade candidate proofs against ``questions_xml`` in parallel and save ``grade_<no>.json`` files.

    ``answers_xml`` may be either an XML file (``<answers><answer no="0">...</answer></answers>``)
    or a proofs directory containing ``proof_<no>.json`` files.
    ``model`` defaults to Claude Opus 5.5 (``xhigh``) on Anthropic; accepts ``None``, a model ID
    string, or a ``model_args`` dict.
    """
    if model is None:
        model_args = {
            "router": "anthropic",
            "model_id": "claude-opus-5-5",
            "reasoning_effort": "xhigh",
            "max_tokens": 128000,
        }
    elif isinstance(model, str):
        router = "anthropic" if model.startswith("claude-") else "openrouter"
        model_args = {
            "router": router,
            "model_id": model,
            "reasoning_effort": "xhigh",
            "max_tokens": 128000,
        }
    else:
        model_args = dict(model)

    prompt_path = Path(grade_prompt) if grade_prompt is not None else Path(__file__).resolve().parent / "prompt_grade_solutions.txt"
    system_prompt = prompt_path.read_text(encoding="utf-8") if prompt_path.exists() else str(grade_prompt)

    questions = ET.parse(questions_xml).getroot().findall("question")
    if limit is not None:
        questions = questions[:limit]
    answers = _load_answers(answers_xml)

    answers_path = Path(answers_xml)
    if output_dir is not None:
        grades_dir = Path(output_dir) / "grades"
    elif answers_path.is_dir() and answers_path.name == "proofs":
        grades_dir = answers_path.parent / "grades"
    elif answers_path.is_dir():
        grades_dir = answers_path / "grades"
    else:
        grades_dir = answers_path.parent / "grades"
    grades_dir.mkdir(parents=True, exist_ok=True)

    def _grade_one(pos, q):
        q_no = q.attrib.get("no", str(pos))
        qid = q.attrib.get("id", f"q{q_no}")
        problem = (q.text or "").strip()
        out_path = grades_dir / f"grade_{q_no}.json"

        if q_no not in answers:
            print(f"[missing] #{q_no} ({qid})", flush=True)
            return {"no": q_no, "id": qid, "output_path": None, "verdict": None, "correctness": None, "skipped": True, "error": "missing answer"}

        if skip_existing and out_path.exists():
            prev = json.loads(out_path.read_text(encoding="utf-8"))
            print(f"[skip] #{q_no} ({qid}) -> {prev.get('verdict')} ({out_path})", flush=True)
            return {"no": q_no, "id": qid, "output_path": out_path, "verdict": prev.get("verdict"), "correctness": prev.get("correctness"), "skipped": True, "error": None}

        candidate_proof = answers[q_no].strip()
        if not candidate_proof:
            record = {
                "no": q_no,
                "id": qid,
                "paper": q.attrib.get("paper"),
                "index": q.attrib.get("index"),
                "problem": problem,
                "candidate_proof": "",
                "model_args": dict(model_args),
                "critique": "Candidate proof is empty (likely truncated before producing a final proof).",
                "issues": [],
                "verdict": "incorrect",
                "correctness": "incorrect",
                "raw_output": "",
                "reasoning": "",
                "finish_reason": "short_circuit_empty",
                "usage": None,
            }
            out_path.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
            print(f"[empty] #{q_no} ({qid}) -> incorrect", flush=True)
            return {"no": q_no, "id": qid, "output_path": out_path, "verdict": "incorrect", "correctness": "incorrect", "skipped": False, "error": None}

        user_prompt = f"<problem>\n{problem}\n</problem>\n\n<candidate_proof>\n{candidate_proof}\n</candidate_proof>"
        print(f"[grade] #{q_no} ({qid})", flush=True)
        res = prompt_model(system_prompt=system_prompt, input_prompt=user_prompt, **model_args)
        parsed = _parse_grading_xml(res["output"])

        record = {
            "no": q_no,
            "id": qid,
            "paper": q.attrib.get("paper"),
            "index": q.attrib.get("index"),
            "problem": problem,
            "candidate_proof": candidate_proof,
            "model_args": dict(model_args),
            **parsed,
            "raw_output": res["output"],
            "reasoning": res["reasoning"],
            "finish_reason": res["finish_reason"],
            "usage": res["usage"],
        }
        out_path.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"[done]  #{q_no} ({qid}) -> {parsed['verdict']} ({parsed['correctness']})", flush=True)
        return {"no": q_no, "id": qid, "output_path": out_path, "verdict": parsed["verdict"], "correctness": parsed["correctness"], "skipped": False, "error": None}

    results = []
    with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
        futures = {pool.submit(_grade_one, pos, q): (pos, q) for pos, q in enumerate(questions)}
        for fut in as_completed(futures):
            pos, q = futures[fut]
            try:
                results.append(fut.result())
            except Exception as e:
                q_no = q.attrib.get("no", str(pos))
                qid = q.attrib.get("id", f"q{q_no}")
                print(f"[fail]  #{q_no} ({qid}): {e}", flush=True)
                results.append({"no": q_no, "id": qid, "output_path": None, "verdict": None, "correctness": None, "skipped": False, "error": str(e)})

    return results
def main():
    # res = prompt_model(
    #     router="openrouter",
    #     system_prompt="You are a careful mathematician. Be concise.",
    #     input_prompt="Prove that the sum of two odd integers is even.",
    #     model_id="qwen/qwen3.6-35b-a3b",
    #     reasoning_effort="low",
    # )
    # print("=== REASONING ===")
    # print(res["reasoning"])
    # print("\n=== OUTPUT ===")
    # print(res["output"])
    # print("\n=== USAGE ===")
    # print(res["usage"])

    base_dir = Path(__file__).resolve().parent
    questions_xml = base_dir / "questions" / "questions.xml"
    queue_proof_batch(
        questions_xml_path=questions_xml,
        output_dir=base_dir / "output" / "qwen3.6-35b-a3b",
        model_args={
            "router": "openrouter",
            "model_id": "qwen/qwen3.6-35b-a3b",
            "reasoning_effort": "max",
            "max_tokens": 235929,
        },
        max_workers=4,
    )
if __name__ == "__main__":
    main()
