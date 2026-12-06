# Student: one chain of thought, one submission

The student harness. A **run** is one generation: the model reads one user message (the problem and the rules), thinks, and answers with one C++ program, which is judged once. There are no tools, no sample runs, no verdicts and no second turn. Each problem gets independent runs (10 by default) that differ only in their seed, and every run is saved as a complete record.

Students: **Qwen3.6-35B-A3B** and **Gemma-4-31B-it**, through OpenRouter (the default backend). Qwen can also run on local weights with vLLM.

## Files

| File | Role |
|---|---|
| `student_prompt.py` | The prompt: one user message, no system message. Problem, rules (one submission, hidden all-or-nothing tests, no tools), a five-step method (understand, design, verify, implement, review), program requirements, answer format |
| `settings.py` | Paths, models, pinned providers, sampling (T 1.0, top_p 0.95, top_k 20 for Qwen and 64 for Gemma; 235,929 output tokens) |
| `generate.py` | Driver for both backends: prompts, requests, records, judging, resume |
| `openrouter.py` | Streamed OpenRouter requests with retries |
| `extract.py` | Splits reasoning and answer; the submission is the last C++ block of the final answer. `parse_merged` splits a raw Gemma continuation for the engine |
| `archive.py`, `judging.py` | agentv3's problem message and judge (`agentv3/`); each judgment runs in a fresh process |
| `records.py` | Record paths, atomic writes, problem lists |
| `grade.py`, `summarize.py` | Judging of leftover runs; pass rates |
| `student.sh`, `launch.sh` | Local backend on Slurm |
| `problems/wf_all.txt` | The 157 ICPC WF problems |

**Rules of a run:**
- A run ends `answered` (judged), `no_code` or `no_answer`; the last two count as failures.
- Code written inside the reasoning is never submitted.
- The student never sees anything from the judge.

**Records and arms:**
- Records go to `runs/<model>/<arm>/<year>_<slug>/runNN.json`: prompt, sampling, reasoning, answer, code, token counts, provider, cost and the judge result.
- An arm never mixes prompts (`PROMPT_VERSION`), backends or sampling settings.
- Rerunning a command resumes it.

## Running

```bash
source ../env.sh
python3 -m unittest discover -s tests -v                                        # offline tests
python3 generate.py --model qwen --problems problems/wf_all.txt --concurrency 32
python3 generate.py --model gemma --problems problems/wf_all.txt --guidance editorial   # a guided arm
python3 generate.py --model gemma --show-prompt 2024/K-tower-of-noiha          # print the prompt and request
MODEL=qwen PROBLEMS=problems/wf_all.txt bash launch.sh                          # local vLLM jobs on Slurm
python3 summarize.py --model qwen --arm baseline --per-problem
```

Settings (see `../env.example.sh`):
- `WF_ARCHIVE` and `MODELS_DIR`: where the problems and the weights are.
- `OPENROUTER_API_KEY`, or a file named `apikey` at the repository root.

The OpenRouter backend uses only the standard library.
