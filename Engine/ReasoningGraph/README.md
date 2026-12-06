# ReasoningGraph: building a problem's reasoning graph

A reasoning graph maps the solutions of one problem as routes of checkable claims (nodes). The engine uses it in three ways:
- to find where the student is stuck;
- to decide when a trace has reached a solution;
- to write the insight for the node the student is stuck on.

See `../design.md` for the engine. This directory builds the graphs. The graphs themselves (`graph/graphs/`) are not in this repository: build them with `bash explore_list.sh problems.txt`.

## What a graph is (`graph.json`)

A **node** is a claim about this problem's objects that can be judged true or false. It is at most 50 words and does not depend on how a program implements it. Its fields:

| Field | Meaning |
|---|---|
| `id`, `name`, `kind` | `N1..Nk` in topological order; a name of at most 8 words; one of modeling, reformulation, key_property, algorithm, construction |
| `statement` | the claim itself |
| `routes` | an OR of ANDs. `[["N2","N3"], ["N5"]]` means "follows from N2 and N3, or from N5"; `[[]]` means it follows from the statement |
| `accept` | how a reader of a trace or a program tells that the claim is held, and which other proofs or formulations count |
| `anchors`, `source` | names of the statement's objects; where the claim came from |
| `traps` | unused (empty in every graph) |

The other parts of the graph:

- **`end`.**
  - `routes` lists the solution families. Holding every node of one route leaves only routine coding.
  - `keys` gives each route's **key node**: its output rule, an algorithm or a construction, never a complexity or feasibility claim.
  - A trace reaches END when it holds a key node and states no node of that route wrong.
- **`hazards`.** Implementation constraints every correct program must meet, such as overflow or degenerate cases. They sit on the END→CODE edge, not on nodes.
- **`paths`.** One entry per accepted approach: `approach`, `end_route`, `key_node`, `new_nodes` and `source`, plus its program in `paths/P<k>.cpp`.
- **`exploration`.** The explorer's dropped ideas with the reason for each (`considered`), and its submissions.
- **`provenance`.** The model, efforts, caps, token usage, and the hashes of the statement, editorial and reference solution it was built from.

`graph/rules.py` checks the structure without any model call:
- routes point only to earlier nodes;
- every node lies on a derivation of END, and at least one node follows from the statement;
- no route is a duplicate or a subset of another;
- the word caps are respected;
- the key-node rules hold.

## How a graph is built (`graph/explore.py`)

1. **Explorer** (gpt-6-astra, one session; it sees the statement only):
   - It works out an approach, writes the claims the approach rests on as nodes, and submits a C++ program.
   - The judge runs every test, samples first. Only an accepted program adds the approach as a path.
   - A failed submission comes back with the verdict, the failing input and a correct answer. An approach is dropped after 4 failed submissions.
   - It goes on until it says no genuinely different approach is left, or until 20 paths or 60 submissions.
   - The judge decides whether an approach is fast enough. A slower approach must be submitted unless it is astronomically beyond the limits.
2. **Reviewer.** It sees the editorial and the reference solution, and checks every node: specific, correct, judgeable, independent of the route. The explorer's session may then change only the texts: the ids, routes and END routes were verified by the judge.
3. **Editorial path** (`--editorial missing`, the default). When the reviewer finds the editorial's approach missing, an integrator adds it as a path, reusing nodes where it can. The reference solution is that path's program.

The explorer sees failing tests while it builds. That stays on the teacher's side: nothing from the tests reaches the student or the insight writer (`../design.md` §1).

`graph/build.py` is the earlier builder, based on the editorial. `explore.py` reuses its reviewer calls and its file writing.

## Running

```bash
source ../../env.sh       # OPENAI_API_KEY and WF_ARCHIVE; copy env.example.sh at the repository root to make it
python3 -m unittest discover -s tests -t .    # 19 offline tests: no API, no archive
python3 graph/explore.py --list               # the problems in problems.txt and their status
python3 graph/explore.py --problems 2019/J-miniature-golf      # build one graph
bash explore_list.sh LIST [N] [flags]         # build every problem in a list file, N at a time (default 4)
python3 graph/explore.py --render-only --problems P            # rewrite graph.md, graph.dot, graph.png (needs graphviz)
python3 graph/judge.py 2024/K-tower-of-noiha graph/graphs/2024_K-tower-of-noiha/paths/P1.cpp
# rebuild graphs beside the ones in use, then swap the accepted rebuilds in (old ones to an archive)
bash explore_list.sh LIST 6 --graphs-dir graph/rebuild_DATE
python3 swap_graphs.py LIST graph/rebuild_DATE archive/DATE_reason [--apply]
```

Building runs on a login node: it calls the API and compiles and runs programs. `explore.py` skips a problem that already has `graph.json` unless `--force` is given. A graph costs a median of 203k input and 54k output tokens (`provenance.usage`).

## Files

| Path | Content |
|---|---|
| `config.py` | Paths (repository root, `Student/agentv3/`, `WF_ARCHIVE`), model, efforts, caps, word limits. Its grading block is kept for the grader |
| `api.py` | OpenAI Responses client (`OPENAI_API_KEY`), strict tools, usage, retries, JSONL recorder |
| `problems.py` | Problem names and slugs. `ProblemContext` gives the statement (agentv3's problem message), the editorial, the reference solution and their hashes |
| `graph/explore.py` | Explorer, reviewer and editorial integrator; the command line |
| `graph/build.py` | The earlier editorial-based builder; shared reviewer calls and file writing |
| `graph/prompts.py` | Instructions of the explorer, integrator, reviewer and revisers |
| `graph/rules.py` | Structural rules, depths, reachability, version hash, graph text |
| `graph/judge.py` | Judges a program with `Student/agentv3/judge.py`: samples, then the secret tests |
| `graph/render.py` | `graph.md`, `graph.dot`, `graph.png` |
| `graph/graphs/<slug>/` | One graph per problem (built locally; not in the repository) |
| `problems.txt` | The 102 problems that have a graph; the default list of `explore.py` |
| `explore_list.sh` | Builds a list of problems, N at a time |
| `swap_graphs.py` | Moves accepted rebuilds into `graph/graphs/` and the replaced graphs into an archive |
| `lists/` | Problem lists of the builds made here (not in the repository) |
| `tests/` | Offline tests with a fake API |

## The graphs built so far (not in this repository)

- **Coverage.** 102 ICPC WF problems, all `accepted`.
  - 97 were built from 2026-11-02 to 2026-11-17 and copied here. 12 of them have since been replaced by rebuilds (see "Older explorer prompt" below).
  - 5 were built here on 2026-12-03 for target problems of the engine that had no graph: 2011/B, 2012/A, 2012/K, 2014/H and 2019/J (`lists/missing_0ac_20261203.txt`).
- **Size.** Per graph, a median of 18 nodes (4 to 34), 6 END routes and 3 hazards.
- **Editorial paths.** 14 graphs carry a path added from the editorial. 2024/G has only that path: the explorer did not solve it, in the first build or in the rebuild.
- **Files.**
  - Copied for each graph: `graph.json`, `graph.md`, `review.json`, `graph.dot`, `judged.jsonl` and `paths/`.
  - Left in `codebase/ReasoningGraph`:
    - `graph.png` (regenerate it with `--render-only`);
    - `sessions.jsonl`, the full API transcripts (74 MB in all);
    - `judged/`, every submitted program;
    - `history/`.
- **Older explorer prompt.**
  - 29 graphs had `provenance.max_paths` 12. They were built before the 2026-11-03 prompt that lets the judge decide speed, and they may lack simpler, slower routes that the judge would accept.
  - 27 of them were built with the older prompt itself. 2021/L and 2025/L were built with the new prompt under the old cap.
  - The 12 of the 27 whose problems are engine targets were rebuilt with the current prompt (user decision, `../design.md` §11-11; `lists/rebuild_old_prompt_20261203.txt`). All 12 were accepted and swapped in on 2026-12-04.
  - Together the rebuilds have 217 nodes and 61 paths; the replaced graphs had 176 and 40. The replaced graphs are in `archive/2026-12-03_old_prompt/`.
  - The rebuilds cost 274k input and 75k output tokens per graph.
  - 17 graphs with `max_paths` 12 remain. None is a target of either student.
- **Validation.**
  - On agent transcripts (in `codebase/ReasoningGraph`): soundness 188/195, discrimination 113/114.
  - On the Student's single-CoT baseline traces (2026-12-04, `../Grader`): soundness Qwen 26/30, Gemma 28/30; discrimination 30/30 for each. 3 of the 6 misses are accepted programs with real bugs that the official tests miss (`../design.md` §6.7).

## Differences from `codebase/ReasoningGraph` (copied 2026-12-03)

**Unchanged:**
- `graph/explore.py`, `build.py`, `prompts.py`, `rules.py` and `render.py`;
- the three test files;
- every copied graph file. Checked: all 97 hashes of statement, editorial and reference match `provenance.inputs` under this repository's loader, and every graph passes `rules.check_graph`.

**Changed:** `config.py`, `api.py`, `problems.py`, `graph/judge.py` and `explore_list.sh` are the self-contained versions made for the GitHub repository on 2026-11-14:
- paths inside this repository;
- the key from `OPENAI_API_KEY` only;
- the problem message and the judge from `Student/agentv3/` (agentv3's, byte for byte) instead of agentv2 and CategoryEval;
- no AtCoder.

**Not here:**
- `grade/` and `validate/`: the grader moves to `Engine/Grader`. Help texts of `explore.py` still mention them;
- the viewer, the pilot runs and the logs.
