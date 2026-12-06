"""Judging, one fresh process per submission.

The judge sets CPU and output limits in a preexec_fn, which is unsafe to fork from a process with other
threads (the OpenRouter request threads, vLLM's). So every judgment runs in its own short-lived Python
process: `python3 judging.py` reads {"ref", "code"} on stdin and writes the result as the last line of
its stdout. Callers run judge() from a small thread pool (pool()); starting a process from a thread is
safe because no preexec_fn runs in the caller.

A judgment that crashes, is killed or hangs costs only itself. judge() retries it once and then raises
JudgeError with the exit status and the end of stderr; the caller leaves that run unjudged
(judge_error) and grade.py can judge it again. Generation never stops over a judge failure. This
replaced a ProcessPoolExecutor on 2026-12-03: one of its workers died on the login node (cause unknown,
no OOM or crash in the kernel log), which broke the pool and with it the generate process.
"""
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
JUDGE_TIMEOUT = 3 * 3600    # seconds for one whole judgment (compile and every test); a safety net only
RETRIES = 1                 # one more try after a crashed, killed or hung judgment


class JudgeError(RuntimeError):
    pass


def judge_one(ref: str, code: str) -> dict:
    """Judge `code` on problem `ref` in this process (archive.judge_code's result). Single-threaded
    callers only: the CLI below and the tests."""
    import archive
    return archive.judge_code(archive.load(ref), code)


def judge(ref: str, code: str, timeout: float = JUDGE_TIMEOUT, retries: int = RETRIES) -> dict:
    """Judge `code` on problem `ref` in a fresh process. Raises JudgeError if every attempt fails."""
    payload = json.dumps({"ref": ref, "code": code})
    errors = []
    for _ in range(retries + 1):
        try:
            p = subprocess.run([sys.executable, str(HERE / "judging.py")], input=payload, capture_output=True,
                               text=True, timeout=timeout, cwd=HERE)
        except subprocess.TimeoutExpired:
            errors.append(f"judge process timed out after {timeout:.0f} s")
            continue
        if p.returncode == 0:
            lines = p.stdout.strip().splitlines()
            try:
                return json.loads(lines[-1])
            except (IndexError, json.JSONDecodeError):
                errors.append(f"unreadable judge output: {p.stdout[-300:]!r}")
                continue
        status = f"killed by signal {-p.returncode}" if p.returncode < 0 else f"exit {p.returncode}"
        errors.append(f"judge process {status}: {p.stderr.strip()[-600:]}")
    raise JudgeError(" | ".join(errors))


def pool(workers: int) -> ThreadPoolExecutor:
    """Threads that each run judge(): at most `workers` judgments at once."""
    return ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="judge")


def apply(rec: dict, result: dict | None, error: str | None = None) -> dict:
    """Put a judge result (or a judge error, leaving the run unjudged) into a record."""
    if error is not None:
        rec["judge"], rec["accepted"], rec["judge_error"] = None, None, error
        return rec
    rec["judge"] = result
    rec["accepted"] = bool(result.get("accepted"))
    rec.pop("judge_error", None)
    return rec


if __name__ == "__main__":
    req = json.load(sys.stdin)
    res = judge_one(req["ref"], req["code"])
    sys.stdout.write("\n" + json.dumps(res) + "\n")
