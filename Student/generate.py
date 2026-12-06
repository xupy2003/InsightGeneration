"""Generate student runs: pure chain of thought, one submission, judged once.

    python generate.py --model qwen --problems problems/wf_all.txt              # OpenRouter (default)
    python generate.py --model gemma --problems LIST --guidance editorial        # arm "editorial"
    python generate.py --model qwen --problems LIST --backend vllm               # local weights, on a GPU node
    python generate.py --model gemma --show-prompt 2024/K-tower-of-noiha         # print the prompt, no requests

A run is one request: the single user message of student_prompt.py and the model's own reasoning and
answer, with no tools, nothing appended and no feedback. Runs of a problem differ only in their seed
(run k: seed seed_base + k - 1, where the backend supports seeds) and are otherwise independent. The
last C++ block of the final answer is the submission (extract.py); it is judged in a fresh CPU
process (judging.py) while generation goes on.

Backends (settings.py):
  openrouter  both students; pinned providers, output capped at the providers' maximum (90% of the
              window), reasoning and answer returned separately. Runs on the login node (tmux):
              compute nodes are not used for API calls.
  vllm        Qwen only, local weights on one H200, max_tokens = context - prompt tokens, token ids
              kept. Submit with student.sh / launch.sh.

Records (records.py) are written as each run finishes. Rerunning the same command resumes: runs with a
record are not generated again, and answered runs without a verdict are judged. A record of the same
arm made with a different prompt (user_sha) or backend stops the job: start a new arm instead.
"""
import argparse
import json
import logging
import os
import socket
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

import extract as X
import judging as JG
import records as R
import settings as S
import student_prompt as SP

log = logging.getLogger("student")
BACKENDS = ("openrouter", "vllm")


# ---------------------------------------------------------------- prompts

def load_tokenizer(model_path):
    from transformers import AutoTokenizer
    return AutoTokenizer.from_pretrained(str(model_path), trust_remote_code=True)


def optional_tokenizer(model: str):
    """The local tokenizer when there is one and transformers is importable, else None (the API
    backend then estimates prompt lengths)."""
    path = S.MODELS[model].get("path")
    if not path or not Path(path).is_dir():
        return None
    try:
        return load_tokenizer(path)
    except Exception as e:      # no transformers in this interpreter, or an unreadable tokenizer
        log.info("no local tokenizer for %s (%s); prompt lengths are estimated", model, type(e).__name__)
        return None


def render(tok, user: str) -> tuple[str, list]:
    """The model's own chat template over the single user turn, with the generation prompt (which
    opens <think>). Returns (text, ids)."""
    text = tok.apply_chat_template(SP.messages(user), tokenize=False, add_generation_prompt=True,
                                   enable_thinking=True)
    return text, tok.encode(text, add_special_tokens=False)


def estimate_tokens(user: str) -> int:
    """A generous prompt length when no tokenizer is at hand: 3 characters per token plus the
    template's own lines (a few tokens for Qwen and Gemma; generous for any template)."""
    return len(user) // 3 + 400


def guidance_for(ref: str, kind: str | None, hints_dir: Path | None) -> dict | None:
    """None for the baseline. For a guided arm the guidance text, or a ValueError when the problem has
    none (the caller skips the problem: a guided arm never falls back to the baseline prompt)."""
    import archive
    if not kind or kind == "none":
        return None
    if kind == "editorial":
        text = archive.editorial(ref)
        source = str(archive.problem_dir(ref) / "solution.tex")
    elif kind == "hints":
        cands = [hints_dir / f"{R.problem_dirname(ref)}{ext}" for ext in (".txt", ".md")]
        path = next((p for p in cands if p.is_file()), None)
        text = path.read_text(encoding="utf-8") if path else ""
        source = str(path) if path else None
    else:
        raise ValueError(f"unknown guidance kind {kind!r}")
    if not text.strip():
        raise ValueError(f"{ref}: no {kind} text")
    return {"kind": kind, "text": text.strip(), "source": source}


class Job:
    """One run to generate."""

    def __init__(self, ref, run, seed, path, user, prompt_text, prompt_ids, guidance):
        self.ref, self.run, self.seed, self.path = ref, run, seed, Path(path)
        self.user, self.prompt_text, self.prompt_ids = user, prompt_text, prompt_ids
        self.guidance = guidance
        self.prompt_tokens_est = len(prompt_ids) if prompt_ids is not None else estimate_tokens(user)
        self.added = None

    @property
    def rid(self) -> str:
        return f"{self.ref}#{self.run}"


def plan(problems, model, arm, runs, seed_base, out_root, tok, guidance_kind=None, hints_dir=None,
         backend="vllm", sampling=None):
    """(jobs to generate, (path, record) pairs to judge, skipped problems with reasons).

    Stops with an error if a record of this arm was made with a different prompt, backend or sampling
    (sampling is checked only when given)."""
    import archive
    jobs, to_judge, skipped = [], [], []
    for ref in problems:
        prob = archive.load(ref)
        key = archive.key(prob)
        try:
            guidance = guidance_for(key, guidance_kind, hints_dir)
        except ValueError as e:
            skipped.append((key, str(e)))
            continue
        body, _ = archive.problem_body(key)
        user = SP.build_user_message(body, interactive=prob.interactive, guidance=guidance)
        user_sha = SP.sha(user)
        prompt_text, prompt_ids = render(tok, user) if tok is not None else (None, None)
        for run in range(1, runs + 1):
            path = R.run_path(out_root, model, arm, key, run)
            rec = R.load(path)
            if rec is None:
                jobs.append(Job(key, run, seed_base + run - 1, path, user, prompt_text, prompt_ids, guidance))
                continue
            if rec.get("user_sha") != user_sha:
                raise SystemExit(
                    f"{path} was generated with a different prompt (user_sha {rec.get('user_sha')} != "
                    f"{user_sha}, prompt {rec.get('prompt_version')} vs {SP.PROMPT_VERSION}). Use a new --arm.")
            if rec.get("backend", "vllm") != backend:
                raise SystemExit(f"{path} was generated with backend {rec.get('backend', 'vllm')}, not "
                                 f"{backend}. Use a new --arm.")
            if sampling is not None and rec.get("sampling") != dict(sampling):
                raise SystemExit(f"{path} was generated with sampling {rec.get('sampling')}, not "
                                 f"{dict(sampling)}. Use a new --arm.")
            if rec.get("status") == "answered" and rec.get("judge") is None:
                to_judge.append((path, rec))
    return jobs, to_judge, skipped


def base_record(job, model, arm, backend, sampling, max_tokens, parsed) -> dict:
    """The fields every record has, whatever the backend."""
    g = job.guidance
    cfg = S.MODELS.get(model, {})
    return {
        "problem": job.ref, "model": model, "model_name": cfg.get("name", model), "arm": arm,
        "run": job.run, "seed": job.seed, "backend": backend,
        "prompt_version": SP.PROMPT_VERSION, "template_sha": SP.template_sha(), "user_sha": SP.sha(job.user),
        "guidance": None if g is None else {"kind": g["kind"], "source": g.get("source"), "sha": SP.sha(g["text"])},
        "sampling": dict(sampling), "context": cfg.get("context"), "max_tokens": max_tokens,
        "status": parsed["status"], "n_code_blocks": parsed["n_code_blocks"],
        "accepted": False if parsed["status"] != "answered" else None, "judge": None,
        "messages": SP.messages(job.user), "prompt_text": job.prompt_text,
        "reasoning": parsed["reasoning"], "answer": parsed["answer"], "code": parsed["code"],
        "gen_wall_s": round(time.time() - job.added, 1) if job.added else None,
        "finished": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


# ---------------------------------------------------------------- judging, shared by both backends

class JudgeQueue:
    """Hands answered runs to the judge pool and writes each record again once judged."""

    def __init__(self, judge_pool=None):
        self.pool, self.futures = judge_pool, {}

    def judge(self, path, rec):
        if self.pool is None:
            return
        fut = self.pool.submit(JG.judge, rec["problem"], rec["code"])
        self.futures[fut] = (Path(path), rec)

    def collect(self, block=False):
        """Write the records of finished judgings (all of them if block)."""
        if not self.futures:
            return
        if block:
            wait(list(self.futures))
        for fut in [f for f in list(self.futures) if f.done()]:
            path, rec = self.futures.pop(fut)
            try:
                JG.apply(rec, fut.result())
                log.info("%s run%02d: %s", rec["problem"], rec["run"], rec["judge"]["verdict"])
            except Exception as e:     # an archive or harness error: the run stays unjudged
                JG.apply(rec, None, f"{type(e).__name__}: {e}")
                log.error("%s run%02d: judge error %s", rec["problem"], rec["run"], e)
            R.write_json(path, rec)


# ---------------------------------------------------------------- backend: vllm

def stop_ids(tok, model_path) -> list:
    ids = set()
    if tok.eos_token_id is not None:
        ids.add(int(tok.eos_token_id))
    gc = Path(model_path) / "generation_config.json"
    if gc.is_file():
        eos = json.loads(gc.read_text()).get("eos_token_id")
        ids.update(int(e) for e in (eos if isinstance(eos, list) else [eos] if eos is not None else []))
    return sorted(ids)


def sampling_params(sampling: dict, seed: int, max_tokens: int, stop_token_ids: list):
    from vllm import SamplingParams
    sp = SamplingParams(n=1, seed=seed, max_tokens=max_tokens, stop_token_ids=list(stop_token_ids),
                        skip_special_tokens=False, detokenize=False, **sampling)
    try:
        from vllm.sampling_params import RequestOutputKind
        sp.output_kind = RequestOutputKind.FINAL_ONLY
    except Exception:
        pass
    return sp


def load_engine(model_path, context: int, tp: int, engine_kw: dict):
    from vllm import LLM
    llm = LLM(model=str(model_path), trust_remote_code=True, tensor_parallel_size=tp,
              max_model_len=context, **engine_kw)
    return llm.llm_engine


class Generator(JudgeQueue):
    """Local backend: feeds jobs to a vLLM engine (add_request / step / has_unfinished_requests),
    writes each finished run's record (and its token ids), and queues answered runs for judging."""

    backend = "vllm"

    def __init__(self, engine, tok, model, arm, sampling, stop_token_ids, max_tokens_cap=None,
                 judge_pool=None, params_fn=sampling_params, meta=None):
        super().__init__(judge_pool)
        self.engine, self.tok, self.model, self.arm = engine, tok, model, arm
        self.context = S.MODELS[model]["context"]
        self.sampling, self.stop_token_ids = dict(sampling), list(stop_token_ids)
        self.max_tokens_cap = max_tokens_cap
        self.params_fn = params_fn
        self.meta = dict(meta or {})
        self.jobs = {}
        self.n_done = self.n_answered = 0
        try:
            tid = tok.convert_tokens_to_ids(X.THINK_END)
            self.think_end_id = tid if isinstance(tid, int) and tid != tok.unk_token_id else None
        except Exception:
            self.think_end_id = None

    def max_tokens(self, job) -> int:
        room = self.context - len(job.prompt_ids)
        return min(room, self.max_tokens_cap) if self.max_tokens_cap else room

    def add(self, jobs):
        for job in jobs:
            job.added = time.time()
            self.jobs[job.rid] = job
            self.engine.add_request(job.rid, {"prompt_token_ids": list(job.prompt_ids)},
                                    self.params_fn(self.sampling, job.seed, self.max_tokens(job),
                                                   self.stop_token_ids))

    def record(self, job, out) -> tuple[dict, list]:
        o = out.outputs[0]
        ids = list(o.token_ids)
        parsed = X.parse(self.tok.decode(ids, skip_special_tokens=False))
        if self.think_end_id is not None and self.think_end_id in ids:
            reasoning_tokens = ids.index(self.think_end_id)
        elif parsed["answer"] is None:
            reasoning_tokens = len(ids)
        else:
            reasoning_tokens = None
        rec = base_record(job, self.model, self.arm, self.backend, self.sampling, self.max_tokens(job), parsed)
        rec.update(prompt_tokens=len(job.prompt_ids), output_tokens=len(ids), reasoning_tokens=reasoning_tokens,
                   finish_reason=o.finish_reason, **self.meta)
        return rec, ids

    def finished(self, out):
        job = self.jobs.pop(out.request_id)
        rec, ids = self.record(job, out)
        R.write_json(R.ids_path(job.path), {"prompt_ids": list(job.prompt_ids), "output_ids": ids}, indent=None)
        R.write_json(job.path, rec)
        self.n_done += 1
        log.info("%s run%02d: %s, %d tokens (reasoning %s), finish=%s", job.ref, job.run, rec["status"],
                 rec["output_tokens"], rec["reasoning_tokens"], rec["finish_reason"])
        if rec["status"] == "answered":
            self.n_answered += 1
            self.judge(job.path, rec)

    def run(self, jobs, report_every=600):
        self.add(jobs)
        t0 = last = time.time()
        while self.engine.has_unfinished_requests():
            for out in self.engine.step():
                if getattr(out, "finished", False):
                    try:
                        self.finished(out)
                    except Exception:   # never let one run's bookkeeping stop the others
                        log.exception("could not record or judge request %s", getattr(out, "request_id", "?"))
            try:
                self.collect()
            except Exception:
                log.exception("collecting judge results failed")
            if time.time() - last > report_every:
                last = time.time()
                log.info("progress: %d/%d generated (%d answered), %d judging, %.0f min",
                         self.n_done, len(jobs), self.n_answered, len(self.futures), (last - t0) / 60)
        self.collect(block=True)


# ---------------------------------------------------------------- backend: openrouter

class BudgetReached(RuntimeError):
    pass


class ApiGenerator(JudgeQueue):
    """OpenRouter backend: `concurrency` requests in flight, each one run; records written as runs
    finish, answered runs queued for judging. A run whose request fails for good writes no record (a
    rerun tries it again) and is counted in n_failed. With budget_usd, no new request starts once the
    cost of the finished runs reaches it; the runs in flight (at most `concurrency`) still finish, and
    the runs not started are left for a rerun (n_skipped)."""

    backend = "openrouter"

    def __init__(self, model, arm, sampling, concurrency=S.API_CONCURRENCY, judge_pool=None, chat_fn=None,
                 max_tokens_cap=None, meta=None, budget_usd=None):
        super().__init__(judge_pool)
        import openrouter as OR
        self.OR = OR
        self.model, self.arm, self.sampling = model, arm, dict(sampling)
        self.cfg = S.MODELS[model]
        self.concurrency = max(1, int(concurrency))
        self.chat_fn = chat_fn or (lambda body: OR.chat(body, log=log))
        self.max_tokens_cap = max_tokens_cap
        self.meta = dict(meta or {})
        self.n_done = self.n_answered = self.n_failed = self.n_skipped = 0
        self.cost = 0.0
        self.budget_usd = budget_usd
        self._spent, self._spent_lock = 0.0, threading.Lock()   # counted by the request threads themselves

    def max_tokens(self, job) -> int:
        cap = self.cfg["openrouter"]["max_tokens"]
        if self.max_tokens_cap:
            cap = min(cap, self.max_tokens_cap)
        return max(1, min(cap, self.cfg["context"] - job.prompt_tokens_est - 64))

    def body(self, job) -> dict:
        return self.OR.request_body(self.model, SP.messages(job.user), self.sampling, self.max_tokens(job), job.seed)

    def call(self, job):
        with self._spent_lock:
            if self.budget_usd is not None and self._spent >= self.budget_usd:
                raise BudgetReached(f"budget ${self.budget_usd:.2f} reached (${self._spent:.2f} spent)")
        job.added = time.time()
        body = self.body(job)
        res = self.chat_fn(body)
        with self._spent_lock:
            self._spent += float((res.get("usage") or {}).get("cost") or 0.0)
        return body, res

    def record(self, job, body, res) -> dict:
        parsed = X.parse_api(res.get("reasoning"), res.get("content"))
        rec = base_record(job, self.model, self.arm, self.backend, self.sampling, body["max_tokens"], parsed)
        usage = res.get("usage") or {}
        details = usage.get("completion_tokens_details") or {}
        rec.update(
            seed=body.get("seed"),
            prompt_tokens=usage.get("prompt_tokens"), output_tokens=usage.get("completion_tokens"),
            reasoning_tokens=details.get("reasoning_tokens"), finish_reason=res.get("finish_reason"),
            openrouter={"model": body["model"], "provider_prefs": body.get("provider"),
                        "reasoning": body.get("reasoning"), "provider": res.get("provider"),
                        "served_model": res.get("model"), "generation_id": res.get("id"),
                        "native_finish_reason": res.get("native_finish_reason"),
                        "attempts": res.get("attempts"), "errors": res.get("errors"),
                        "elapsed_s": res.get("elapsed_s"), "stream_chunks": res.get("chunks")},
            usage=usage, cost=usage.get("cost"), **self.meta)
        return rec

    def finished(self, job, body, res):
        rec = self.record(job, body, res)
        R.write_json(job.path, rec)
        self.n_done += 1
        self.cost += rec.get("cost") or 0.0
        chunks = rec["openrouter"].get("stream_chunks") or {}
        log.info("%s run%02d: %s, %s tokens (reasoning %s; stream chunks %s reasoning + %s answer), finish=%s, "
                 "%s, $%.4f", job.ref, job.run, rec["status"], rec["output_tokens"], rec["reasoning_tokens"],
                 chunks.get("reasoning"), chunks.get("content"), rec["finish_reason"],
                 rec["openrouter"]["provider"], rec.get("cost") or 0.0)
        if rec["status"] == "answered":
            self.n_answered += 1
            self.judge(job.path, rec)

    def run(self, jobs, report_every=600):
        t0 = last = time.time()
        with ThreadPoolExecutor(max_workers=self.concurrency) as ex:
            futs = {ex.submit(self.call, job): job for job in jobs}
            while futs:
                done, _ = wait(list(futs), timeout=30, return_when=FIRST_COMPLETED)
                for fut in done:
                    job = futs.pop(fut)
                    try:
                        body, res = fut.result()
                    except BudgetReached as e:
                        if not self.n_skipped:
                            log.warning("%s; runs not started yet are left for a rerun", e)
                        self.n_skipped += 1
                        continue
                    except Exception as e:
                        self.n_failed += 1
                        log.error("%s run%02d: request failed, no record written: %s", job.ref, job.run, e)
                        continue
                    try:
                        self.finished(job, body, res)
                    except Exception:   # never let one run's bookkeeping stop the others (or lose them)
                        log.exception("%s run%02d: could not record or judge the run", job.ref, job.run)
                try:
                    self.collect()
                except Exception:
                    log.exception("collecting judge results failed")
                if time.time() - last > report_every:
                    last = time.time()
                    log.info("progress: %d/%d generated (%d answered, %d failed), %d judging, $%.2f, %.0f min",
                             self.n_done, len(jobs), self.n_answered, self.n_failed, len(self.futures),
                             self.cost, (last - t0) / 60)
        self.collect(block=True)


# ---------------------------------------------------------------- main

def summary_lines(out_root, model, arm, problems, skip=()) -> list[str]:
    import archive
    lines = []
    for ref in problems:
        key = archive.key(archive.load(ref))
        if key in skip:
            continue
        d = Path(out_root) / model / arm / R.problem_dirname(key)
        recs = [r for _, r in ((p, R.load(p)) for p in sorted(d.glob("run[0-9][0-9].json"))) if r]
        acc = sum(1 for r in recs if r.get("accepted"))
        lines.append(f"{key:<45} {acc}/{len(recs)} AC  "
                     + " ".join((r.get("judge") or {}).get("verdict") or r.get("status") for r in recs))
    return lines


def show_prompt(args, tok, model, sampling=None):
    import archive
    prob = archive.load(args.show_prompt)
    g = guidance_for(archive.key(prob), args.guidance, args.hints_dir)
    body, _ = archive.problem_body(archive.key(prob))
    user = SP.build_user_message(body, interactive=prob.interactive, guidance=g)
    ids = None
    if tok is not None:
        text, ids = render(tok, user)
        print(text)
        print(f"\n[{len(ids)} prompt tokens with the local template]")
    else:
        print(json.dumps(SP.messages(user), ensure_ascii=False, indent=1))
        print(f"\n[no local tokenizer for {model}: the messages above are what is sent; the provider applies "
              f"the model's chat template; about {estimate_tokens(user)} prompt tokens (estimate)]")
    if args.backend == "openrouter":
        job = Job(archive.key(prob), 1, args.seed_base, Path("/dev/null"), user, None, ids, g)
        b = ApiGenerator(model, "show", sampling or S.MODELS[model]["sampling"]).body(job)
        b["messages"] = f"<{len(b['messages'])} message(s), above>"
        print("[request]", json.dumps(b))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", required=True, choices=sorted(S.MODELS))
    ap.add_argument("--backend", choices=BACKENDS, default="openrouter")
    ap.add_argument("--problems", help="file with one problem per line (e.g. 2024/K-tower-of-noiha)")
    ap.add_argument("--problem", action="append", default=[], help="a problem (repeatable)")
    ap.add_argument("--runs", type=int, default=S.RUNS)
    ap.add_argument("--seed-base", type=int, default=1)
    ap.add_argument("--arm", default=None, help="output label (default: baseline, or the guidance kind)")
    ap.add_argument("--guidance", choices=["none", "editorial", "hints"], default="none")
    ap.add_argument("--hints-dir", type=Path, help="for --guidance hints: <year>_<slug>.txt|.md per problem")
    ap.add_argument("--out", type=Path, default=S.RUNS_DIR)
    ap.add_argument("--max-tokens", type=int, default=None, help="cap below the budget (tests only)")
    ap.add_argument("--temperature", type=float)
    ap.add_argument("--top-p", type=float)
    ap.add_argument("--top-k", type=int)
    ap.add_argument("--presence-penalty", type=float)
    ap.add_argument("--concurrency", type=int, default=S.API_CONCURRENCY, help="openrouter: requests in flight")
    ap.add_argument("--budget-usd", type=float, default=None,
                    help="openrouter: start no new request once the finished runs cost this much (in-flight ones finish)")
    ap.add_argument("--model-path", type=Path, default=None, help="vllm: weights directory")
    ap.add_argument("--tp", type=int, default=1, help="vllm: tensor parallel size")
    ap.add_argument("--max-num-seqs", type=int, default=S.ENGINE["max_num_seqs"])
    ap.add_argument("--kv-cache-dtype", default=S.ENGINE["kv_cache_dtype"])
    ap.add_argument("--judge-workers", type=int, default=S.JUDGE_WORKERS)
    ap.add_argument("--no-judge", action="store_true", help="generate only; judge later with grade.py")
    ap.add_argument("--show-prompt", metavar="PROBLEM", help="print the prompt (and request) of one problem and exit")
    ap.add_argument("--dry-run", action="store_true", help="plan and report, send nothing")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    cfg = S.MODELS[args.model]
    if args.guidance == "hints" and not args.hints_dir:
        ap.error("--guidance hints needs --hints-dir")
    arm = args.arm or ("baseline" if args.guidance == "none" else args.guidance)
    sampling = dict(cfg["sampling"])
    for k, v in (("temperature", args.temperature), ("top_p", args.top_p), ("top_k", args.top_k),
                 ("presence_penalty", args.presence_penalty)):
        if v is not None:
            sampling[k] = v
    model_path = args.model_path or cfg.get("path")
    if args.backend == "vllm":
        if not model_path or not Path(model_path).is_dir():
            ap.error(f"--backend vllm needs local weights for {args.model} (--model-path)")
        tok = load_tokenizer(model_path)
    else:
        tok = optional_tokenizer(args.model)

    if args.show_prompt:
        show_prompt(args, tok, args.model, sampling)
        return 0

    problems = list(args.problem)
    if args.problems:
        problems += R.read_problem_list(args.problems)
    if not problems:
        ap.error("no problems: give --problems FILE or --problem P")
    jobs, to_judge, skipped = plan(problems, args.model, arm, args.runs, args.seed_base, args.out, tok,
                                   args.guidance, args.hints_dir, backend=args.backend, sampling=sampling)
    if args.backend == "openrouter":
        # run-major order: every problem's run 1, then every problem's run 2, ... so that a run cut short
        # (budget, credit) leaves each problem with some runs instead of whole problems untouched
        jobs.sort(key=lambda j: j.run)
    for key, why in skipped:
        log.warning("skipped %s: %s", key, why)
    log.info("%s / %s / %s: %d problems, %d runs to generate, %d to judge, %d problems skipped",
             args.model, arm, args.backend, len(problems), len(jobs), len(to_judge), len(skipped))
    if args.dry_run:
        return 0

    pool = None if args.no_judge else JG.pool(args.judge_workers)
    meta = {"job": os.environ.get("SLURM_JOB_ID"), "host": socket.gethostname()}
    try:
        if args.backend == "vllm":
            meta["model_path"] = str(model_path)
            engine = None
            if jobs:
                engine_kw = {k: v for k, v in S.ENGINE.items() if k not in ("max_num_seqs", "kv_cache_dtype")}
                engine_kw.update(max_num_seqs=args.max_num_seqs, kv_cache_dtype=args.kv_cache_dtype)
                engine = load_engine(model_path, cfg["context"], args.tp, engine_kw)
                try:
                    import vllm
                    meta["vllm"] = vllm.__version__
                except Exception:
                    pass
            gen = Generator(engine, tok, args.model, arm, sampling, stop_ids(tok, model_path),
                            args.max_tokens, pool, meta=meta)
        else:
            gen = ApiGenerator(args.model, arm, sampling, args.concurrency, pool,
                               max_tokens_cap=args.max_tokens, meta=meta, budget_usd=args.budget_usd)
        for path, rec in to_judge:
            gen.judge(path, rec)
        if jobs:
            gen.run(jobs)
        gen.collect(block=True)
        if args.backend == "openrouter":
            log.info("openrouter: %d runs written, %d failed, %d not started (budget), $%.4f",
                     gen.n_done, gen.n_failed, gen.n_skipped, gen.cost)
    finally:
        if pool is not None:
            pool.shutdown(wait=True)
    for line in summary_lines(args.out, args.model, arm, problems, {k for k, _ in skipped}):
        log.info(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
