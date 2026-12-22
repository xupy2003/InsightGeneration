import json
import os
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from openai import OpenAI

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"


def prompt_model(
    router,
    system_prompt,
    input_prompt,
    model_id,
    reasoning_effort=None,
    max_tokens=None,
    provider=None,
    prompt_cache_key=None,
    prompt_cache_retention=None,
    cached_prefix=None,
    prompt_cache_ttl="30m",
):
    """Query a student model through a configured API router and return its answer and reasoning trace.

    Args:
        router (str): API backend to route through. Supports ``"openrouter"``,
            ``"anthropic"``, and ``"openai"``.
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

        client = OpenAI(
            base_url=OPENROUTER_BASE_URL,
            api_key=api_key,
            timeout=180.0,
        )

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

        last_err = None
        for attempt in range(1, 4):
            try:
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
            except Exception as exc:
                last_err = exc
                if attempt == 3:
                    raise
                print(f"[openrouter retry {attempt}/3] {type(exc).__name__}: {exc}", flush=True)
                time.sleep(5 * attempt)
        raise last_err

    if router_name == "anthropic":
        from anthropic import Anthropic

        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            raise ValueError("ANTHROPIC_API_KEY environment variable is not set.")

        client = Anthropic(api_key=api_key, timeout=600, max_retries=4)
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
        api_key = os.environ.get("OPENAI_API_KEY") or os.environ.get("OPEN_AI_API_KEY")
        if not api_key:
            raise ValueError("OPENAI_API_KEY environment variable is not set.")

        client = OpenAI(api_key=api_key, timeout=3600, max_retries=4)
        if cached_prefix:
            prefixes = [cached_prefix] if isinstance(cached_prefix, str) else [p for p in cached_prefix if p]
            content_blocks = [
                {
                    "type": "input_text",
                    "text": p,
                    "prompt_cache_breakpoint": {"mode": "explicit", "ttl": prompt_cache_ttl},
                }
                for p in prefixes
            ]
            if input_prompt:
                content_blocks.append({"type": "input_text", "text": input_prompt})
            kwargs = {
                "model": model_id,
                "input": [{"role": "user", "content": content_blocks}],
                "prompt_cache_options": {"mode": "explicit"},
            }
        else:
            kwargs = {"model": model_id, "input": input_prompt}
        if system_prompt:
            kwargs["instructions"] = system_prompt
        if reasoning_effort:
            kwargs["reasoning"] = {"effort": reasoning_effort}
        if max_tokens is not None:
            kwargs["max_output_tokens"] = max_tokens
        if prompt_cache_key:
            kwargs["prompt_cache_key"] = prompt_cache_key
        if prompt_cache_retention:
            kwargs["prompt_cache_retention"] = prompt_cache_retention

        resp = client.responses.create(**kwargs)
        reasoning_chunks = []
        for item in getattr(resp, "output", None) or []:
            if getattr(item, "type", None) == "reasoning":
                for s in getattr(item, "summary", None) or []:
                    if getattr(s, "text", None):
                        reasoning_chunks.append(s.text)
        return {
            "output": resp.output_text or "",
            "reasoning": "\n".join(reasoning_chunks),
            "finish_reason": getattr(resp, "status", None),
            "usage": resp.usage.model_dump() if getattr(resp, "usage", None) is not None else None,
        }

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
