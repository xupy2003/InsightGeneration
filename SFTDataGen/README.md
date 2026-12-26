# SFT data generation baselines

Three ways to use a frontier model to write training traces for problems the student fails, as baselines for the
engine's guided traces. The student is Gemma-4-31B-it and the frontier model is the engine's teacher.

| Script | Trace |
|---|---|
| `frontier_solve.py` | **Frontier-Solve**: the frontier model solves the problem. Its API hides the reasoning, so the trace is the visible answer with an empty reasoning |
| `cot_edit.py` | **CoT-Edit**: the frontier model corrects one of the student's failed traces with minimal span edits. It is told only that the solution is incorrect |
| `frontier_editorial.py` | **Frontier-Editorial**: the student sees the Frontier-Solve answer as a solution write-up and writes its own reasoning and answer. The frontier model then rewrites the passages that mention the write-up |

In all three, the program must pass every test, a problem gets at most 3 judged attempts, and no model ever sees a
verdict or a test. `common.py` holds what they share.

## Running

Set up the repository first (see the main README).

```bash
# the student's failed traces, for cot_edit.py only
(cd ../Student && python generate.py --model gemma --problems problems/wf_all.txt)

# LIST: one problem per line, as in Student/problems/
python frontier_solve.py --problems LIST
python cot_edit.py --problems LIST
python frontier_editorial.py --problems data/frontier_solve.jsonl
```

Each script writes `data/<name>.jsonl`, one accepted trace per line: `problem`, `prompt` (the baseline prompt, with
no write-up), `reasoning`, `answer` and `code`. Problems without an accepted trace go to `data/<name>_failed.jsonl`.
A rerun continues with the problems in neither file.