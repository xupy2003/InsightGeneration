"""Continuing a student's chain of thought from a prefix (design.md §8).

OpenRouter's chat API does not continue an assistant prefill: the model starts a new thought. So the raw
prompt, already put through the student's chat template and ending inside the thought, goes to
/api/v1/completions, on the providers checked on 2026-12-03 to continue it:

  qwen   CoreWeave fp8. The continued thought comes back in `reasoning` and the answer in `text`.
  gemma  Parasail fp8 (user decision). It strips <channel|>, the token that ends the thought, so thought
         and answer come back glued together in `text`; Student/extract.parse_merged splits them, and a
         split it cannot place exactly is marked boundary "unknown".

Other providers (Ambient, AkashML; DeepInfra for Gemma) wrap the raw prompt as a user message. Guard: the
billed prompt_tokens must equal the local token count of the raw prompt; if not, the result is discarded
(PromptMismatch). The local count needs the `tokenizers` package (the conda env qwen has it) and each
student's tokenizer.json under MODELS_DIR: Qwen3.6-35B-A3B/ and gemma-4-31B-it/.

Nothing here prints or logs the OpenRouter key.
"""
import json
import random
import socket
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field, asdict
from pathlib import Path

ENGINE = Path(__file__).resolve().parent
STUDENT = ENGINE.parent / "Student"
if str(STUDENT) not in sys.path:
    sys.path.insert(0, str(STUDENT))
import extract                                  # noqa: E402  (Student/)
import openrouter as OR                         # noqa: E402
import settings as SS                           # noqa: E402

URL = "https://openrouter.ai/api/v1/completions"
READ_TIMEOUT = 900          # seconds without a byte
RETRIES = 6
MARGIN = 64                 # tokens kept free below the context window
MIN_ROOM = 4096             # a prefix that leaves less room than this cannot be continued

STUDENTS = {
    "qwen": {
        "id": "qwen/qwen3.6-35b-a3b",
        "provider": {"only": ["coreweave"], "quantizations": ["fp8"], "require_parameters": True,
                     "allow_fallbacks": False},
        # Qwen3.6's template (rendered with its tokenizer, 2026-12-03): one user turn, thinking on
        "head": "<|im_start|>user\n{user}<|im_end|>\n<|im_start|>assistant\n<think>\n",
        "tokenizer": "Qwen3.6-35B-A3B/tokenizer.json",
    },
    "gemma": {
        "id": "google/gemma-4-31b-it",
        "provider": {"only": ["parasail/fp8"], "require_parameters": True, "allow_fallbacks": False},
        # Gemma 4's template with enable_thinking; the providers add no <bos>, so it is written out
        "head": "<bos><|turn>system\n<|think|>\n<turn|>\n<|turn>user\n{user}<turn|>\n<|turn>model\n<|channel>thought\n",
        "tokenizer": "gemma-4-31B-it/tokenizer.json",
    },
}


class ContinuationError(RuntimeError):
    pass


class PromptMismatch(ContinuationError):
    """The provider billed another prompt length than the raw prompt has: it did not continue the text."""


class PrefixTooLong(ContinuationError):
    pass


@dataclass
class Completion:
    """One continuation: `reasoning` is the continued thought only (the prefix is not repeated), `answer`
    the final answer (None if there is none), `code` the program submitted from it."""
    student: str
    seed: int | None
    reasoning: str
    answer: str | None
    code: str | None
    status: str                     # answered | no_code | no_answer
    boundary: str                   # fields (separate fields) | marker | glued_fence | unknown
    finish_reason: str | None
    prompt_tokens: int | None
    prompt_tokens_local: int
    output_tokens: int | None
    cost: float | None
    provider: str | None
    generation_id: str | None
    max_tokens: int
    elapsed_s: float
    attempts: int
    errors: list = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


_TOKENIZERS = {}


def tokenizer(student: str):
    if student not in _TOKENIZERS:
        from tokenizers import Tokenizer
        path = SS.MODELS_DIR / STUDENTS[student]["tokenizer"]
        if not path.exists():
            raise ContinuationError(f"{path} is missing: the prompt-token guard needs the student's tokenizer.json")
        _TOKENIZERS[student] = Tokenizer.from_file(str(path))
    return _TOKENIZERS[student]


def count_tokens(student: str, text: str) -> int:
    return len(tokenizer(student).encode(text, add_special_tokens=False).ids)


def raw_prompt(student: str, user: str, prefix: str) -> str:
    """The raw prompt: the chat template's text up to the start of the thought, then the prefix."""
    return STUDENTS[student]["head"].format(user=user) + prefix


def sampling(student: str) -> dict:
    """The student's sampling (Student/settings.py), without values that change nothing."""
    return OR.api_sampling(SS.MODELS[student]["sampling"])


def request_body(student: str, raw: str, max_tokens: int, seed: int | None) -> dict:
    cfg = STUDENTS[student]
    body = {"model": cfg["id"], "prompt": raw, "max_tokens": int(max_tokens), "provider": dict(cfg["provider"]),
            "stream": True, "usage": {"include": True}, **sampling(student)}
    if seed is not None:
        body["seed"] = int(seed)
    return body


def _post(body: dict, key: str, timeout: float):
    req = urllib.request.Request(URL, data=json.dumps(body).encode("utf-8"), method="POST", headers={
        "Authorization": f"Bearer {key}", "Content-Type": "application/json", "Accept": "text/event-stream"})
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        detail = e.read()[:600].decode("utf-8", "replace")
        try:
            retry_after = float(e.headers.get("Retry-After")) if e.headers.get("Retry-After") else None
        except (TypeError, ValueError):
            retry_after = None
        in_flight = e.code == 402 and "in_flight" in detail
        raise OR.APIError(f"HTTP {e.code}: {detail}", retryable=e.code in OR.RETRY_STATUS or in_flight,
                          status=e.code, retry_after=retry_after, in_flight=in_flight) from None
    except (urllib.error.URLError, socket.timeout, ConnectionError, OSError) as e:
        raise OR.APIError(f"{type(e).__name__}: {e}", retryable=True) from None


def read_stream(lines) -> dict:
    """Accumulate a /completions SSE stream: choices[].text and choices[].reasoning."""
    out = {"text": [], "reasoning": [], "finish_reason": None, "provider": None, "id": None, "usage": None}
    done = False
    for raw in lines:
        line = (raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw).strip()
        if not line.startswith("data:"):
            continue                                  # blank separators, keep-alive comments
        data = line[5:].strip()
        if data == "[DONE]":
            done = True
            break
        try:
            chunk = json.loads(data)
        except json.JSONDecodeError:
            continue
        if chunk.get("error"):
            raise OR.APIError(f"stream error: {json.dumps(chunk['error'])[:600]}", retryable=True)
        for k in ("provider", "id"):
            if chunk.get(k) and not out[k]:
                out[k] = chunk[k]
        if chunk.get("usage"):
            out["usage"] = chunk["usage"]
        for ch in chunk.get("choices") or []:
            for k in ("text", "reasoning"):
                if ch.get(k):
                    out[k].append(ch[k])
            if ch.get("finish_reason"):
                out["finish_reason"] = ch["finish_reason"]
            if ch.get("finish_reason") == "error":
                raise OR.APIError("stream ended with finish_reason=error", retryable=True)
    if not done and out["finish_reason"] is None:
        raise OR.APIError("stream closed before the completion finished", retryable=True)
    out["text"], out["reasoning"] = "".join(out["text"]), "".join(out["reasoning"])
    return out


def split_output(student: str, reasoning_field: str, text_field: str, finish_reason: str | None) -> dict:
    """{reasoning, answer, code, status, boundary} of one continuation's output."""
    if reasoning_field and text_field is not None and (text_field.strip() or student == "qwen"):
        r = extract.parse_api(reasoning_field, text_field)
        return dict(r, boundary="fields")
    if student == "qwen":
        # everything in one field: the thought ends at </think>, as in the local backend
        r = extract.parse(text_field or reasoning_field)
        return dict(r, boundary="marker" if extract.THINK_END in (text_field or reasoning_field) else "unknown")
    r = extract.parse_merged(text_field or reasoning_field, finish_reason)
    return {k: r.get(k) for k in ("reasoning", "answer", "code", "status", "boundary")}


def complete(student: str, user: str, prefix: str, seed: int | None, max_tokens: int | None = None,
             key: str | None = None, retries: int = RETRIES, timeout: float = READ_TIMEOUT, post=_post,
             sleep=time.sleep, log=None, count=None) -> Completion:
    """Continue `prefix` (the thought so far, insertions included) to the end of the student's answer.
    Retries transient failures; raises PromptMismatch if the provider did not continue the raw text."""
    raw = raw_prompt(student, user, prefix)
    n_local = (count or count_tokens)(student, raw)
    room = SS.MODELS[student]["context"] - n_local - MARGIN
    cap = min(SS.MODELS[student]["openrouter"]["max_tokens"], room)
    if cap < MIN_ROOM:
        raise PrefixTooLong(f"{student}: a {n_local}-token raw prompt leaves {room} tokens of the context")
    max_tokens = min(max_tokens, cap) if max_tokens else cap
    body = request_body(student, raw, max_tokens, seed)
    key = key or OR.api_key()
    errors, attempt, waits = [], 0, 0
    while True:
        attempt += 1
        t0 = time.time()
        try:
            resp = post(body, key, timeout)
            try:
                out = read_stream(resp)
            finally:
                close = getattr(resp, "close", None)
                if close:
                    close()
            break
        except OR.APIError as e:
            if e.in_flight and waits < OR.IN_FLIGHT_WAITS:
                waits += 1
                attempt -= 1
                sleep(max(OR.IN_FLIGHT_WAIT_S, e.retry_after or 0) * (0.75 + 0.5 * random.random()))
                continue
            errors.append(str(e)[:300])
            if not e.retryable or attempt > retries:
                raise ContinuationError(f"{e} (after {attempt} attempt(s))") from None
        except (socket.timeout, ConnectionError, OSError) as e:
            errors.append(f"{type(e).__name__}: {e}"[:300])
            if attempt > retries:
                raise ContinuationError(f"{errors[-1]} (after {attempt} attempt(s))") from None
        wait = min(300.0, 10.0 * 2 ** (attempt - 1)) * (0.5 + random.random())
        if log:
            log.warning("%s continuation attempt %d failed (%s); retrying in %.0f s", student, attempt,
                        errors[-1][:160], wait)
        sleep(wait)
    usage = out["usage"] or {}
    billed = usage.get("prompt_tokens")
    if billed != n_local:
        raise PromptMismatch(f"{student}: billed {billed} prompt tokens for a raw prompt of {n_local} "
                             f"(provider {out['provider']}): the text was not continued")
    parts = split_output(student, out["reasoning"], out["text"], out["finish_reason"])
    if out["finish_reason"] == "length" and parts["status"] != "answered":
        parts["status"] = "no_answer"
    return Completion(student=student, seed=seed, reasoning=parts["reasoning"] or "", answer=parts["answer"],
                      code=parts["code"], status=parts["status"], boundary=parts["boundary"],
                      finish_reason=out["finish_reason"], prompt_tokens=billed, prompt_tokens_local=n_local,
                      output_tokens=usage.get("completion_tokens"), cost=usage.get("cost"),
                      provider=out["provider"], generation_id=out["id"], max_tokens=max_tokens,
                      elapsed_s=round(time.time() - t0, 1), attempts=attempt, errors=errors)
