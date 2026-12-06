"""OpenRouter chat completions for the student: one streamed request is one run.

The request carries the same single user message as the local backend (no system message), the model
card's sampling, the reasoning setting of settings.MODELS[...]["openrouter"], the output budget, the
run's seed where the pinned providers support one, and the provider pinning. Streaming keeps a
generation of a hundred thousand tokens or more on one open connection; the reasoning and the final
answer arrive in separate fields (delta.reasoning, delta.content), as does the usage with the cost.
The number of stream chunks that carried each field is kept too, because the usage's reasoning_tokens is
not reliable for every provider: Together undercounted Muse Glimmer's reasoning (the student until
2026-12-03) by about a quarter and booked the rest as answer tokens. Chunks are not tokens either:
CoreWeave sends about one token per chunk for Qwen, AkashML and Ambient about three, and Together's Muse
sent one to 1.4. The usage total (completion_tokens) is the exact output length.

A transport failure, a rate limit, a 5xx or an error inside the stream is retried with backoff, and the
partial output is discarded: the retry is a fresh sample. Anything else (a 4xx such as a rejected
parameter) raises at once.

The key is read from settings.OPENROUTER_KEY_FILE (or OPENROUTER_API_KEY) and is never logged.
"""
import json
import os
import random
import socket
import time
import urllib.error
import urllib.request

import settings as S

URL = "https://openrouter.ai/api/v1/chat/completions"
READ_TIMEOUT = 900          # seconds without a byte (OpenRouter streams keep-alive comments while queued)
RETRIES = 6
RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 520, 522, 524, 529}

# neutral values the providers' defaults already have; not sent, so that require_parameters does not
# drop a provider over a parameter that would change nothing
NEUTRAL = {"min_p": 0.0, "presence_penalty": 0.0, "frequency_penalty": 0.0, "repetition_penalty": 1.0}


IN_FLIGHT_WAITS = 120       # 402 "in-flight budget exhausted": wait for running requests (and the top-up)
IN_FLIGHT_WAIT_S = 60       # seconds per wait unless Retry-After says more


class APIError(RuntimeError):
    def __init__(self, msg, retryable=False, status=None, retry_after=None, in_flight=False):
        super().__init__(msg)
        self.retryable, self.status = retryable, status
        self.retry_after, self.in_flight = retry_after, in_flight


def api_key() -> str:
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key:
        key = S.OPENROUTER_KEY_FILE.read_text().strip()
    if not key:
        raise APIError(f"no OpenRouter key in {S.OPENROUTER_KEY_FILE} or OPENROUTER_API_KEY")
    return key


def api_sampling(sampling: dict) -> dict:
    return {k: v for k, v in sampling.items() if not (k in NEUTRAL and v == NEUTRAL[k])}


def request_body(model: str, messages: list, sampling: dict, max_tokens: int, seed: int | None) -> dict:
    """The request of one run. `model` is a key of settings.MODELS."""
    cfg = S.MODELS[model]["openrouter"]
    body = {"model": cfg["id"], "messages": messages, "max_tokens": int(max_tokens),
            "reasoning": dict(cfg["reasoning"]), "provider": dict(cfg["provider"]),
            "stream": True, "usage": {"include": True}, **api_sampling(sampling)}
    if cfg.get("seed") and seed is not None:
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
        # 402 while other requests are in flight: OpenRouter reserves each running request's maximum cost,
        # so new ones are refused until those settle (or the account tops up). Not a real lack of credit.
        in_flight = e.code == 402 and "in_flight" in detail
        raise APIError(f"HTTP {e.code}: {detail}", retryable=e.code in RETRY_STATUS or in_flight, status=e.code,
                       retry_after=retry_after, in_flight=in_flight) from None
    except (urllib.error.URLError, socket.timeout, ConnectionError, OSError) as e:
        raise APIError(f"{type(e).__name__}: {e}", retryable=True) from None


def read_stream(lines) -> dict:
    """Accumulate an SSE stream (an iterable of byte or str lines) into one completion."""
    out = {"content": [], "reasoning": [], "finish_reason": None, "native_finish_reason": None,
           "provider": None, "model": None, "id": None, "usage": None,
           "chunks": {"reasoning": 0, "content": 0}}
    done = False
    for raw in lines:
        line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
        line = line.strip()
        if not line or line.startswith(":"):          # blank separators, keep-alive comments
            continue
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            done = True
            break
        try:
            chunk = json.loads(data)
        except json.JSONDecodeError:
            continue
        if chunk.get("error"):
            err = chunk["error"]
            raise APIError(f"stream error: {json.dumps(err)[:600]}", retryable=True)
        for k in ("provider", "model", "id"):
            if chunk.get(k) and not out[k]:
                out[k] = chunk[k]
        if chunk.get("usage"):
            out["usage"] = chunk["usage"]
        for ch in chunk.get("choices") or []:
            delta = ch.get("delta") or {}
            if delta.get("reasoning"):
                out["reasoning"].append(delta["reasoning"])
                out["chunks"]["reasoning"] += 1
            if delta.get("content"):
                out["content"].append(delta["content"])
                out["chunks"]["content"] += 1
            if ch.get("finish_reason"):
                out["finish_reason"] = ch["finish_reason"]
            if ch.get("native_finish_reason"):
                out["native_finish_reason"] = ch["native_finish_reason"]
            if ch.get("finish_reason") == "error":
                raise APIError("stream ended with finish_reason=error", retryable=True)
    if not done and out["finish_reason"] is None:
        raise APIError("stream closed before the completion finished", retryable=True)
    out["content"] = "".join(out["content"])
    out["reasoning"] = "".join(out["reasoning"])
    return out


def chat(body: dict, key: str | None = None, retries: int = RETRIES, timeout: float = READ_TIMEOUT,
         post=_post, sleep=time.sleep, log=None, in_flight_waits: int = IN_FLIGHT_WAITS) -> dict:
    """One completion, retried on transient failures. Returns read_stream's dict plus `attempts`,
    `errors` (the messages of the failed attempts) and `elapsed_s` (of the successful attempt).
    A 402 refused for the in-flight budget is not a failed attempt: the request waits (Retry-After, at
    least IN_FLIGHT_WAIT_S) and is sent again, up to `in_flight_waits` times."""
    key = key or api_key()
    errors = []
    attempt = waits = 0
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
            out.update(attempts=attempt, errors=errors, elapsed_s=round(time.time() - t0, 1))
            return out
        except APIError as e:
            if e.in_flight and waits < in_flight_waits:
                waits += 1
                attempt -= 1                       # nothing was generated: not a failed attempt
                wait = max(IN_FLIGHT_WAIT_S, e.retry_after or 0) * (0.75 + 0.5 * random.random())
                if log and waits in (1, 10, 30, 60):
                    log.warning("OpenRouter in-flight budget full (wait %d); retrying in %.0f s", waits, wait)
                sleep(wait)
                continue
            errors.append(str(e)[:300])
            if not e.retryable or attempt > retries:
                raise APIError(f"{e} (after {attempt} attempt(s))", retryable=False, status=e.status) from None
        except (socket.timeout, ConnectionError, OSError) as e:     # a read that broke mid-stream
            errors.append(f"{type(e).__name__}: {e}"[:300])
            if attempt > retries:
                raise APIError(f"{type(e).__name__}: {e} (after {attempt} attempt(s))") from None
        wait = min(300.0, 10.0 * 2 ** (attempt - 1)) * (0.5 + random.random())
        if log:
            log.warning("OpenRouter attempt %d failed (%s); retrying in %.0f s", attempt, errors[-1][:160], wait)
        sleep(wait)
