# agentv3: problems and judge

These four modules are copied byte for byte from the agentv3 solver harness. Every Student run and every graph path was made with them, so a statement or a verdict here means exactly what it meant there. **Do not edit these files.**

| File | Role | sha256 |
|---|---|---|
| `problem.py` | `load_problem`: statement, tests, time limit and judging mode (checker, interactor) from the archive | `541f9d9d0ceeb2a2…` |
| `judge.py` | `evaluate`: `g++ -O2 -std=gnu++20`, samples first, then the secret tests, stopping at the first failure | `693b4860458988c8…` |
| `agent_prompt.py` | `build_problem_message`: `# Problem: <title>`, statement, samples, execution limits | `8d1b786de9af2b75…` |
| `prompt.py` | `load_insight`: the editorial (`solution.tex`) as text | `fb4360cb2f147e15…` |

**Notes:**
- `problem.py` reads `WF_ARCHIVE` when it is imported. `Student/archive.py` and `Engine/ReasoningGraph/problems.py` set it before importing.
- Both put this directory on `sys.path`, so no module next to them may be named `problem`, `judge`, `agent_prompt` or `prompt`.
