# agentv3: problems and judge

These four modules come from the agentv3 solver harness. They were copied byte for byte from `codebase/Solver/agentv3` on 2026-12-03, so that this repository is self-contained.

They do three things for an ICPC WF problem:
- load it from the archive;
- build the problem message the models see: statement, samples and execution limits;
- judge a C++ program on every test.

Every agentv3 run, every Student baseline run and every path of the graphs in `Engine/ReasoningGraph` was made with this code. A statement or a verdict produced here therefore means exactly what it meant there. **Do not edit these files.**

| File | Role | sha256 |
|---|---|---|
| `problem.py` | `load_problem`: statement, tests, time limit and judging mode (checker, interactor) from the archive | `541f9d9d0ceeb2a2…` |
| `judge.py` | `evaluate`: compiles with `g++ -O2 -std=gnu++20 -w`, then runs the samples first and the secret tests after, stopping at the first failure. Handles checkers and interactors. `patch_includes` adds missing standard includes | `693b4860458988c8…` |
| `agent_prompt.py` | `build_problem_message`: the problem message (`# Problem: <title>`, statement, samples, limits) | `8d1b786de9af2b75…` |
| `prompt.py` | `load_insight`: the editorial (`solution.tex`) as text; statement and sample formatting | `fb4360cb2f147e15…` |

**Settings:**
- `problem.py` reads `WF_ARCHIVE` when it is imported, so set it first. `Student/archive.py` and `Engine/ReasoningGraph/problems.py` do this for you, with `data/ICPC_WF` in the repository as the default. See `env.example.sh` at the repository root.
- `CXXFLAGS` and `CFLAGS` in the environment override the judge's compiler flags. Leave them unset.

**Used by:**
- `Student/archive.py`, via `AGENTV3` in `Student/settings.py`: the student's problem message, the editorial and the judge.
- `Engine/ReasoningGraph`, via `SOLVER` in `config.py`: `problems.py` and `graph/judge.py`.

Both put this directory on `sys.path`, so no module next to them may be named `problem`, `judge`, `agent_prompt` or `prompt`.
