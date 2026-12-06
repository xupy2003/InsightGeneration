"""The judge with a count of the tests a program passes: which run of a round start.py grades (grade "best").

The verdict is agentv3's, unchanged: the same includes patch, compile command, tests in the same order (samples
first, then the secret tests), the same per-test runners and limits (Student/agentv3/judge.py), and the verdict of
the first failing test, as Student/archive.judge_code reports it. The one difference: the tests after the first
failure are run as well, and the result adds "passed", the number of the n_tests tests the program passes. The
count stays in the engine. It only picks the run to grade, and it is never shown to the writer or the student
(no test leak).

A judgment runs in a fresh process, as Student/judging.py's do: the judge sets its limits in a preexec_fn,
which is unsafe to fork from a process with other threads.

    judge_full("2024/K-tower-of-noiha", code) -> {"verdict", "accepted", "passed", "n_tests", "tests_run",
                                                  "compile_error", "time_limit_s"}
"""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
STUDENT = HERE.parent / "Student"
TIMEOUT = 3 * 3600          # seconds for one judgment (compile and every test); a safety net only
RETRIES = 1                 # one more try after a crashed, killed or hung judgment


def count_one(ref: str, code: str) -> dict:
    """Judge `code` on every test of problem `ref` in this process. Single-threaded callers only."""
    import archive                                  # Student/ (appends agentv3 to sys.path)
    import judge as J                               # agentv3's judge
    problem = archive.load(ref)
    if problem.missing_judge:
        raise RuntimeError(f"{archive.key(problem)}: its {problem.judging_mode} judge is missing")
    tl = problem.time_limit
    if not tl:
        raise ValueError(f"{problem.name}: no time limit")
    tests = problem.tests("all")
    out = {"verdict": None, "accepted": False, "passed": 0, "n_tests": len(tests), "tests_run": 0,
           "compile_error": None, "time_limit_s": tl}
    if not tests:
        return dict(out, verdict=J.VE, compile_error="no tests found")
    workdir = Path(tempfile.mkdtemp(prefix=f"count_{problem.contest}_{problem.name}_"))
    try:
        src = workdir / "sol.cpp"
        src.write_text(J.patch_includes(code))
        try:
            argv = J.compile_source(src, workdir / "sol", extra_include=getattr(problem, "include_dir", None))
        except J.CompileError as e:
            return dict(out, verdict=J.CE, compile_error=str(e)[:4000])
        try:
            validator = J.build_validator(problem, workdir) if (problem.custom or problem.interactive) else None
            runner = J.run_interactive_test if problem.interactive else J.run_batch_test
            for i, (tin, ans) in enumerate(tests, 1):
                ok, verdict, _ = runner(argv, tin, ans, problem, tl, workdir, validator, strict_mem=False)
                if ok:
                    out["passed"] += 1
                elif out["verdict"] is None:            # the official verdict: the first failure's
                    out["verdict"], out["tests_run"] = verdict, i
        except J.ValidatorError as e:
            return dict(out, verdict=J.VE, passed=0, compile_error=f"judge error: {e}")
        if out["verdict"] is None:
            out.update(verdict=J.AC, accepted=True, tests_run=len(tests))
        return out
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def judge_full(ref: str, code: str, timeout: float = TIMEOUT, retries: int = RETRIES) -> dict:
    """count_one in a fresh process. Raises Student/judging.JudgeError if every attempt fails."""
    import judging                                  # Student/ (on sys.path in the engine)
    payload = json.dumps({"ref": ref, "code": code})
    errors = []
    for _ in range(retries + 1):
        try:
            p = subprocess.run([sys.executable, str(Path(__file__).resolve())], input=payload, capture_output=True,
                               text=True, timeout=timeout, cwd=STUDENT)
        except subprocess.TimeoutExpired:
            errors.append(f"judge process timed out after {timeout:.0f} s")
            continue
        if p.returncode == 0:
            try:
                return json.loads(p.stdout.strip().splitlines()[-1])
            except (IndexError, json.JSONDecodeError):
                errors.append(f"unreadable judge output: {p.stdout[-300:]!r}")
                continue
        status = f"killed by signal {-p.returncode}" if p.returncode < 0 else f"exit {p.returncode}"
        errors.append(f"judge process {status}: {p.stderr.strip()[-600:]}")
    raise judging.JudgeError(" | ".join(errors))


if __name__ == "__main__":
    sys.path[0] = str(STUDENT)                      # import as Student/judging.py's process does
    req = json.load(sys.stdin)
    res = count_one(req["ref"], req["code"])
    sys.stdout.write("\n" + json.dumps(res) + "\n")
