# ReasoningGraph: a problem's reasoning graph

A reasoning graph maps the solutions of one problem as routes of checkable claims (nodes). The engine uses it:
- to find where a student is stuck;
- to decide when a trace has reached a solution;
- to write the insight for the stuck node.

The graphs themselves (`graph/graphs/<slug>/`) are not in this repository. Build them with `explore_list.sh`.

## What a graph is (`graph.json`)

- **Nodes** `N1..Nk` are claims about the problem's objects that can be judged true or false. Each is at most 50 words and does not depend on the implementation.
  - `routes` is an OR of ANDs over earlier nodes: `[["N2","N3"], ["N5"]]` means "from N2 and N3, or from N5". `[[]]` means the claim follows from the statement.
  - `accept` says how a reader tells that the claim is held.
- **END.** `routes` lists the solution families, and `keys` gives each route's key node (its output rule). A trace reaches END when it holds a key node and states no node of that route wrong.
- **Hazards** are the implementation constraints every correct program must meet (overflow, degenerate cases). They sit on the END→CODE edge.
- **Paths**: one per accepted approach, each with its program in `paths/P<k>.cpp`.

## How a graph is built (`graph/explore.py`)

1. **Explorer** (one teacher session; it sees the statement only).
   - It writes an approach's claims as nodes and submits a C++ program. Only an accepted program adds the approach as a path.
   - It goes on until no genuinely different approach is left, or until 20 paths or 60 submissions.
2. **Reviewer.** With the editorial and the reference solution, it checks every node. Afterwards only node texts may change.
3. **Editorial path.** If the editorial's approach is missing, an integrator adds it.

The explorer sees failing tests while it builds. Nothing from the tests reaches the student or the insight writer. `graph/rules.py` checks the structure without any model call.

## Running

```bash
source ../../env.sh                                        # OPENAI_API_KEY, WF_ARCHIVE
python -m unittest discover -s tests -t .                  # offline tests, fake API
python graph/explore.py --problems 2019/J-miniature-golf   # build one graph
bash explore_list.sh problems.txt 4                        # build a list, 4 at a time
python graph/explore.py --render-only --problems P         # graph.md, graph.dot, graph.png (needs graphviz)
```

A graph costs a median of about 200k input and 55k output tokens.

| Path | Role |
|---|---|
| `config.py`, `api.py` | Paths, model, caps; the OpenAI client with retries and logging |
| `problems.py` | A problem's statement, editorial and reference solution (via `Student/agentv3/`) |
| `graph/explore.py` | Explorer, reviewer, integrator; the command line |
| `graph/build.py` | The earlier editorial-based builder; shared reviewer calls and file writing |
| `graph/prompts.py`, `graph/rules.py` | Instructions; structural rules |
| `graph/judge.py`, `graph/render.py` | Judging a program; rendering a graph |
| `swap_graphs.py`, `problems.txt` | Swapping accepted rebuilds in; the default problem list |
