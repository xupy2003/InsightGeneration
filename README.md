# InsightGeneration: InsightEngine

InsightEngine guides a small student model through ICPC World Finals problems that it cannot solve by itself. The student writes one chain of thought and submits one C++ program. It gets no tools, no sample runs and no verdict. When the student fails, a teacher model takes three steps:
1. It reads the student's reasoning against a **reasoning graph** of the problem: the solution routes as checkable claims (nodes).
2. It finds where the student goes wrong.
3. It writes a short, step-level **insight** for that node, and the student tries again with it.

Two products come out of this: correct chains of thought obtained through guidance, and a diagnosis of where each student gets stuck.

- Students: Qwen3.6-35B-A3B and Gemma-4-31B-it, through OpenRouter. Qwen can also run on local weights with vLLM.
- Teacher: an OpenAI model, used by the graph builder, the grader and the insight writer.

This repository holds the code only. Run outputs, graphs, logs, experiment results, the problem archive and model weights are not included.

## Layout

| Path | Content |
|---|---|
| `Student/` | The student harness: prompt, generation (OpenRouter or vLLM), answer extraction, judging, run records. `Student/agentv3/` is the problem loader and judge, copied unchanged from the earlier agent harness. See `Student/README.md` |
| `Engine/ReasoningGraph/` | Builds a problem's reasoning graph: an explorer that solves the problem with judge-verified programs, a reviewer, and an editorial integrator. See its README |
| `Engine/Grader/` | Reads one chain of thought against the graph: held nodes, committed errors, stalls, save points, and the program and speed probes. See its README |
| `Engine/InsightGen/` | `writer.py`: insight items for a node (levels 1 to 5) and for the code stage |
| `Engine/start.py` | The current setting, start mode. The insight sits in the prompt's hints block. Each round makes K fresh runs, grades the best one, and changes one item |
| `Engine/loop.py` | The earlier setting: insights inserted mid-CoT at a save point, with the student continuing its own prefix. `start.py` builds on its chain code |
| `Engine/continuation.py` | OpenRouter `/completions` client for raw-prompt continuations, used by `loop.py` |
| `Engine/judge_count.py` | Judges a program on every test and counts the passed tests. The engine uses the count to choose which run to grade; it is never shown to the writer or the student |
| `Engine/start_batch.sh` | Supervisor that reruns `start.py` over a problem list until every chain is finished |
| `Engine/design.md` | The engine's design: loop, grader, writer, data products and start mode |

## Setup

```bash
pip install -r requirements.txt        # Python >= 3.10; the judge also needs g++ (C++20)
cp env.example.sh env.sh               # fill in the keys and paths; env.sh is git-ignored
source env.sh
```

`env.example.sh` lists every variable:
- `OPENAI_API_KEY`: the teacher model.
- `OPENROUTER_API_KEY`: the students; a file named `apikey` at the repository root also works.
- `WF_ARCHIVE`: the ICPC WF archive. It has one directory per problem, `<year>/<L>-<slug>/`, with `statement.txt`, `data/sample`, `data/secret`, `solution.tex` and `solution.cpp`, plus `_verify/judging.json`.
- `MODELS_DIR`: each student's `tokenizer.json`, and the local weights if Qwen runs on vLLM.
- The Slurm settings, needed only for the local backend.

## Running

The engine needs the students' baseline runs and the problems' graphs first.

```bash
# offline tests (no API calls)
(cd Student && python3 -m unittest discover -s tests -v)
(cd Engine && python -m unittest discover -s tests -t .)
(cd Engine && python -m unittest discover -s Grader/tests -t .)
(cd Engine/ReasoningGraph && python3 -m unittest discover -s tests -t .)

# 1. student baselines: 10 runs per problem
cd Student && python3 generate.py --model qwen --problems problems/wf_all.txt --concurrency 32

# 2. reasoning graphs (login node: calls the API, compiles and runs programs)
cd Engine/ReasoningGraph && bash explore_list.sh problems.txt 4

# 3. the engine, start mode: one chain per (student, problem)
cd Engine && python start.py --student qwen --problems 2025/J-stacking-cups --pairs 1
python start.py --student qwen --status
```

`Engine/` needs a Python with `openai` and `tokenizers`. The Student's OpenRouter backend uses only the standard library.

Earlier code stays in git: the previous `main` (ReasoningGraph, the GPTv4 engine and the agentv3 solver) in this branch's history, and older code on the `legacy` branch.
