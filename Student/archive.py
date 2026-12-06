"""The problems and the judge, taken unchanged from agentv3.

agentv3's problem message (statement, samples, execution limits) and its judge are used as they are:
the four modules in agentv3/ are copied byte for byte from codebase/Solver/agentv3 (sha256 in
agentv3/README.md), so a statement and a verdict here mean exactly what they meant in every earlier run: the same
pdftotext statement, the same sample blocks, g++ -O2 -std=gnu++20, all tests (samples first), stopping
at the first failure, CPU-time limits from the statement.

agentv3 is appended to sys.path, so no module of this directory may share a name with one of agentv3's
(run, tools, judge, problem, prompt, agent_prompt, store, trace_store, check_samples, report).
"""
import os
import sys
import tempfile
from pathlib import Path

import settings as S

os.environ.setdefault("WF_ARCHIVE", str(S.WF_ARCHIVE))
if str(S.AGENTV3) not in sys.path:
    sys.path.append(str(S.AGENTV3))

import agent_prompt as AP  # noqa: E402  build_problem_message (agentv3's prompt without its preamble)
import judge as J  # noqa: E402
import problem as PB  # noqa: E402
import prompt as P3  # noqa: E402  load_insight (an editorial write-up as text)


def problem_dir(ref: str) -> Path:
    """`2024/K-tower-of-noiha` (archive-relative) or a path to a problem directory."""
    p = Path(ref)
    return p if p.is_dir() else PB.ARCHIVE_ROOT / ref


def load(ref: str):
    """The loaded problem (agentv3's WFProblem); resolves `2024/K` as well as the full slug."""
    p = problem_dir(ref)
    return PB.load_problem(p if p.is_dir() else ref)


def key(problem) -> str:
    """The canonical reference of a loaded problem: `2024/K-tower-of-noiha`."""
    return f"{problem.year}/{problem.name}"


def problem_body(ref: str) -> tuple[str, dict]:
    """(body, meta): `# Problem: <title>`, the statement, the samples and the execution-limits block,
    byte for byte what agentv3 showed after its preamble. meta['problem'] is the loaded problem."""
    return AP.build_problem_message(problem_dir(ref))


def editorial(ref: str) -> str:
    """The problem's solution write-up (solution.tex) as text, or "" when it has none."""
    return P3.load_insight(problem_dir(ref))


def all_problems() -> list[str]:
    """Every problem in the archive with a statement and tests, as `<year>/<slug>`."""
    root = PB.ARCHIVE_ROOT
    out = []
    for year in sorted(p for p in root.iterdir() if p.is_dir() and p.name.isdigit()):
        for d in sorted(q for q in year.iterdir() if q.is_dir() and "-" in q.name):
            if (d / "statement.txt").is_file() and (d / "data").is_dir():
                out.append(f"{year.name}/{d.name}")
    return out


def judge_code(problem, code: str) -> dict:
    """Compile and judge one program on every test of the problem, as agentv3 judged a submission:
    includes patched in (bits/stdc++.h, using namespace std) when missing, samples first, then the
    secret tests, stopping at the first failure. A missing checker or interactor is an archive error
    and raises."""
    if problem.missing_judge:
        raise RuntimeError(f"{key(problem)}: its {problem.judging_mode} judge is missing")
    with tempfile.NamedTemporaryFile(suffix=".cpp", mode="w", delete=False) as f:
        f.write(J.patch_includes(code))
        src = f.name
    try:
        res = J.evaluate(problem, src, verbose=False, time_limit=problem.time_limit)
    except J.ValidatorError as e:
        res = {"verdict": "VE", "accepted": False, "failing_test": None, "n_tests": 0, "tests_run": 0,
               "max_time_s": 0.0, "compile_error": f"judge error: {e}"}
    finally:
        Path(src).unlink(missing_ok=True)
    keep = ("verdict", "accepted", "failing_test", "tests_run", "n_tests", "max_time_s", "compile_error",
            "time_limit_s", "mode")
    out = {k: res.get(k) for k in keep}
    if out.get("compile_error"):
        out["compile_error"] = out["compile_error"][:4000]
    return out
