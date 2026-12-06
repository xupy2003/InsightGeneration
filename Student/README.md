# Student: one chain of thought, one submission

This is the student harness of InsightEngine. A **run** is a single generation by the student model:
- It reads one user message: the problem and the rules.
- It thinks, then answers with one C++ program.
- That program is the run's only submission, and it is judged once.

There are no tools, no sample runs, no verdicts and no second turn. A problem is evaluated with independent runs (10 by default) that differ only in their seed. Every run is saved as a complete record, ready to be used as a training sample.

The students are **Qwen3.6-35B-A3B** and **Gemma-4-31B-it**. Both run through **OpenRouter**, the default backend. Qwen can also run on local weights with vLLM.

Changes on 2026-12-03:
- Nemotron was dropped.
- Gemma 4 31B replaced Muse-Glimmer-30B the same day. Muse's only long-output provider on OpenRouter (Together) stops every generation at 32,768 tokens, whatever `max_tokens` says. 410 of 899 Muse baseline runs ended there; they are kept in `runs_archive/muse_together32k/`.

## The prompt (`student_prompt.py`)

There is no system message. The whole prompt is one user message:

| Part | Content |
|---|---|
| Opening | Role and task (solve the problem with a complete C++ program); says the rules follow the problem. |
| Problem | `# Problem: <title>`, the statement, the samples and the execution limits, exactly as the agentv3 solver harness showed them. |
| Guidance | Guided arms only (`# Solution write-up` or `# Hints`). The baseline message has no such block. |
| Rules | 1. Exactly one submission: no verdict, no revision, so check corner cases and bugs before answering.<br>2. All-or-nothing hidden tests, including the samples and inputs up to the constraint limits.<br>3. No compiler, interpreter or tools: all testing is done by reasoning. |
| How to solve | Five steps: understand, design the complete algorithm, verify it by hand, implement, review the code.<br>Code may not be written before steps 1 to 3 are done; a later mistake sends the model back. |
| Program requirements | C++, compiled with the judge's flags (`g++ -std=gnu++20 -O2`); stdin/stdout in the exact format; no extra output; fast I/O.<br>Interactive problems only: a flush rule. |
| Final answer format | A short description of the algorithm and its complexity, then exactly one `cpp` code block, which is the submission. |

The design follows released competitive-programming evaluations; the docstring of `student_prompt.py` gives the reasoning for each choice.
- **Role-and-task opening:** Open-R1 codeforces-cots, CodeElo and LiveCodeBench-Pro.
- **Instructions after the problem:** LiveCodeBench, NeMo-Skills LiveCodeBench-C++ and the Qwen model card.
- **Plan before code:** USACO-bench.
- **No system message:** reasoning-model practice (DeepSeek-R1, Qwen).
  - Qwen3.6 has no default system message.
  - Gemma 4's template adds no default text either. With thinking on, it opens a system turn holding only its `<|think|>` switch.

`PROMPT_VERSION` and `user_sha` are stored in every record. A job refuses to add runs to an arm whose records were made with a different prompt.

Print the prompt of a problem and, for OpenRouter, the exact request:
```bash
python generate.py --model gemma --show-prompt 2024/K
```

## Generation settings (`settings.py`)

| | Qwen3.6-35B-A3B | Gemma-4-31B-it |
|---|---|---|
| Sampling | temperature 1.0, top_p 0.95, top_k 20, min_p 0, presence_penalty 0 (the card's coding preset, but at temperature 1.0; see below) | temperature 1.0, top_p 0.95, top_k 64 (model card) |
| Reasoning | thinking on (`reasoning.enabled`); no effort levels | thinking on (`reasoning.enabled`, the template's `enable_thinking`); no effort levels |
| Native context | 262,144 | 262,144 |
| OpenRouter model | `qwen/qwen3.6-35b-a3b` | `google/gemma-4-31b-it` |
| Providers (pinned) | Ambient, CoreWeave, AkashML (fp8; no provider serves bf16) | Parasail fp8, DeepInfra fp8/priority (no bf16 endpoint has the full cap) |
| OpenRouter budget | 235,929 output tokens (the providers' cap, 90% of the window) | 235,929 output tokens (same rule) |
| Seed | run k → seed k | run k → seed k |
| Local (vLLM) | bf16 weights, budget 262,144 − prompt tokens | weights not downloaded |

- **Gemma's providers (checked 2026-12-03):**
  - A listed output cap is not always the real one; Together's Muse stopped at 32,768 despite listing 117,964.
  - Each pinned Gemma endpoint was therefore asked for an answer of about 50k tokens (the integers 1 to 9000). Parasail fp8 and DeepInfra fp8/priority both streamed past 34,000 chunks, which is more than 32,768 tokens, without stopping.
  - CoreWeave (fp4) wrote the whole list in 45,580 tokens. It is about twice as fast (87 to 98 tok/s against about 40), but it is fp4, so it is not used.
  - On 2025/J and 2024/K, Gemma thought for 15k to 21k tokens and stopped by itself.
- **Parameters not sent:** neutral sampling values (min_p 0, presence_penalty 0, repetition_penalty 1). This way `require_parameters` does not drop a provider over a parameter that changes nothing.
- **Recorded per run:** the provider that served it, the generation id, usage and cost, and how many stream chunks carried reasoning and answer text.
- **Token counts:** `output_tokens` (the usage's completion tokens) includes the whole chain of thought for both models. Checked on 2026-12-03:
  - Qwen: re-tokenizing the returned reasoning and answer gives 57,716 against 57,720 billed.
  - Gemma: on all 6 smoke runs (Parasail), re-tokenizing the returned reasoning and answer with Gemma's tokenizer gives exactly 5 tokens less than billed: the thought-channel markers and the end-of-turn token. The usage's reasoning/answer split is exact too, within the 2 marker tokens.
  - Chunks are not tokens: for Qwen, CoreWeave sends about one token per chunk, AkashML and Ambient about three. So chunks give only a rough split. The usage total (`output_tokens`) is the exact output length.
  - Muse (archived): Together's `reasoning_tokens` undercounted the reasoning by about a quarter and booked the rest as answer tokens.
- **Qwen sampling (2026-12-03):**
  - At the card's coding preset (temperature 0.6), 4 of 5 smoke runs on 2011/E fell into an endless repetition loop during the code review and hit the budget without an answer. This happened 3/3 local (bf16) and 1/2 on OpenRouter (fp8).
  - At temperature 1.0, 24 runs on 3 problems (`problems/sampling_test.txt`, `runs_sampling/`) never looped.
  - | arm | 2011/E | 2015/L | 2020/D | AC | mean output |
    |---|---|---|---|---|---|
    | `samp_t10`: presence_penalty 0 | 4/4 | 3/4 | 1/4 | 8/12 | 68.7k |
    | `samp_t10_pp15`: presence_penalty 1.5 | 4/4 | 3/4 | 0/4 | 7/12 | 62.4k |
  - The user asked for one of the two, and presence_penalty 0 was kept. Its pass rate is no worse, and the card warns that the penalty can cost performance.
- **vLLM (local Qwen):** KV cache in the model dtype, with Mamba SSM state in float32.

## What counts as the submission (`extract.py`)

The final answer is obtained differently per backend:
- **OpenRouter:** returns the reasoning and the final answer in separate fields.
- **Local:** the generation prompt opens `<think>`, the first `</think>` closes it, and the final answer is the text after it.

The submission is the last C++ code block of the final answer, preferring a block that defines `main`.

| status | meaning | counts as |
|---|---|---|
| `answered` | the answer has a C++ block | its verdict |
| `no_code` | reasoning ended, the answer has no complete C++ block | failure |
| `no_answer` | no final answer: the reasoning used the whole budget (`finish_reason` length) or the turn ended without one | failure |

Code written inside the reasoning is never submitted.

**Gemma continuations (`parse_merged`, for the engine).** A raw `/completions` continuation of a Gemma thought comes back as one string. The engine continues Gemma on Parasail fp8 (user decision, 2026-12-03).
- Parasail strips `<channel|>`, the special token that ends Gemma's thought, so the answer is glued to the thought (`...is sufficient.```cpp`). CoreWeave keeps the token (`boundary: marker`).
- `glued_fence`: the answer starts at the last glued fence. That is either an opening C++ fence glued to the text before it (the answer opens with code), or a closing fence glued to the answer's first sentence (the thought ends with a code block: ``...}\n```The problem asks``).
- `unknown`: a prose thought followed by a prose answer leaves no mark. The submission is then the last C++ block of the whole text, and the thought may end with the answer's opening prose.
  - If such an answer had no code, a block from the thought would be submitted.
  - The flag lets the engine keep these runs out of the clean data.
- A run with `finish_reason` length and no boundary is `no_answer`.
- Checked on 422 Gemma baseline records, with thought and answer joined without a boundary:
  - the extracted program equals the judged one in 422/422;
  - the boundary is exact in 378 (`glued_fence`); the other 44 are `unknown`;
  - the 4 real long-prefix continuations (2 Parasail, 2 CoreWeave) split as expected.

## Judging (`archive.py`, `judging.py`)

The problems and the judge are agentv3's, unchanged: its four modules are copied byte for byte into `agentv3/` (hashes in `agentv3/README.md`):
- every test is run, samples first, stopping at the first failure;
- time limits are in CPU time and come from the statement;
- floating-point tolerances, custom checkers and interactors are handled as before.

Each judgment runs in its own fresh Python process (`judging.py`), because the judge's `preexec_fn` must not fork from a threaded process (the OpenRouter request threads, vLLM's). A judgment that crashes, is killed or hangs is retried once; after that, the run stays unjudged with `judge_error`, and generation goes on. On 2026-12-03 a worker of the previous process pool died on the login node (cause unknown) and took the generate process down with it. The judge's result (including the first failing test's name) is kept in the record for the engine only. The student never sees anything from a judge.

## Records (`records.py`)

```
runs/<model>/<arm>/<year>_<slug>/run01.json       record
runs/<model>/<arm>/<year>_<slug>/run01.ids.json   prompt_ids + output_ids (local backend only)
```

A record holds:
- **identity:** problem, model, arm, run, seed, backend;
- **prompt:** prompt version and hashes, guidance source, the messages and the rendered prompt;
- **generation:** sampling, max_tokens, token counts (prompt, output, reasoning) and finish_reason;
  - OpenRouter runs also keep the served provider, the generation id, attempts, usage, cost and stream chunk counts.
- **result:** status, reasoning, answer, code, the judge result and `accepted`.

A record is written as soon as its run finishes, and again once judged. Rerunning resumes:
- finished runs are skipped;
- unjudged answered runs are judged;
- a request that failed for good left no record, so it is tried again.

An arm never mixes prompts, backends or sampling settings: a job that would do so stops. Sampling overrides (`--temperature`, `--top-p`, `--top-k`, `--presence-penalty`) therefore need their own `--arm`.

## Running

```bash
cd InsightEngine/Student
# offline tests (prompt, Qwen's chat template, extraction, resume, both backends scripted, the real judge);
# the chat-template test needs transformers and the local Qwen weights, and is skipped without them
python3 -m unittest discover -s tests -v

# OpenRouter (default backend): all 157 WF problems x 10 runs, on the login node in tmux
python3 generate.py --model qwen --problems problems/wf_all.txt --concurrency 32
python3 generate.py --model gemma --problems problems/wf_all.txt --concurrency 32
# a guided arm: the problem's editorial in the prompt
python3 generate.py --model gemma --problems problems/wf_all.txt --guidance editorial

# local Qwen (vLLM): split over 8 one-GPU jobs, arm baseline_local by default
MODEL=qwen PROBLEMS=problems/wf_all.txt bash launch.sh

python3 summarize.py --model qwen --arm baseline --per-problem
python3 grade.py --model qwen --arm baseline          # judge anything left unjudged (CPU)
```

**Paths** (`settings.py`; set them in `env.sh`, see `env.example.sh` at the repository root):
- `WF_ARCHIVE`: the ICPC WF archive. Default: `data/ICPC_WF` in the repository.
- `MODELS_DIR`: local weights, one directory per model. Default: `models/` in the repository. The local backend needs `Qwen3.6-35B-A3B/`; the OpenRouter backend uses its tokenizer for exact prompt lengths when present, and estimates them otherwise.

**OpenRouter backend:**
- The key is read from `InsightEngine/apikey` (or `OPENROUTER_API_KEY`) and is never logged.
- The code is stdlib-only, so system `python3` works.
- Requests are streamed: a long generation stays on one connection, and the reasoning and the answer arrive separately.
- Transient failures (rate limits, 5xx, a broken stream) are retried as fresh samples.

**Local backend:** `launch.sh` deals the problems out round-robin and keeps the chunk files under `runs/<model>/<arm>/_jobs/`. Each job is `student.sh`:
- 1 H200, 8 CPUs, 2 days, partition `ailab`;
- account `$SBATCH_ACCOUNT` (required);
- the `qwen` conda env (vLLM 0.31), or `CONDA_ENV`, with conda's profile script at `CONDA_SH`;
- `ulimit -s unlimited` for the judged programs.

## Files

| File | Role |
|---|---|
| `student_prompt.py` | the prompt text and `build_user_message` |
| `generate.py` | driver for both backends: prompts, OpenRouter worker threads or the vLLM engine loop, records, judging pool, resume |
| `openrouter.py` | streamed OpenRouter requests, retries, request body per model |
| `extract.py` | reasoning / answer split, submission extraction, run status |
| `settings.py` | paths, models, providers and sampling |
| `agentv3/` | agentv3's problem loader, problem message and judge, copied byte for byte; do not edit |
| `archive.py` | agentv3's problem message, editorial loader and judge |
| `judging.py` | the judge, one fresh process per submission |
| `records.py` | record paths, atomic writes, problem lists |
| `grade.py`, `summarize.py` | CPU judging; pass rates |
| `student.sh`, `launch.sh` | local backend: Slurm job; split-and-submit |
| `problems/wf_all.txt` | the 157 ICPC WF problems (4 interactive) |
| `tests/test_student.py` | offline tests |


## Prompt

```
You are an expert competitive programmer. Solve the following competitive programming problem by writing a complete C++ program. The problem statement comes first, followed by the rules and requirements for your solution.

# Problem: <title>
<statement + samples + ## Execution limits>   

# Rules
1. **You have exactly one submission.** The program in your final answer is judged once, exactly as written. You will not see the verdict, and you cannot revise or resubmit it. Before you give your final answer, make sure that your program is correct on every valid input, including all corner cases, and that it contains no bugs.
2. **Judging is all-or-nothing.** The judge runs your program on hidden tests: the samples plus many larger and trickier inputs, up to the largest the constraints allow. ... There is no partial credit.
3. **You cannot run code.** No compiler, interpreter or other tool is available. All analysis, testing and debugging must be done by careful reasoning, such as tracing your algorithm and your code by hand.

# How to solve
Work through the following steps in your reasoning. Do not start writing code until steps 1 to 3 are complete. If a later step reveals a mistake, go back and fix it.
1. **Understand the problem.** Restate the task precisely ... Check your understanding against the samples.
2. **Design the complete algorithm.** Find the key observations, specify every step of the method and justify why it is correct. Work out its time and memory complexity and confirm that it fits the limits ...
3. **Verify the algorithm.** Trace it by hand on the samples and on small tricky cases ...
4. **Implement it.** Write the complete program according to the verified plan.
5. **Review the code.** ... integer overflow, floating-point precision, off-by-one errors, uninitialized or stale state, unhandled edge cases, and mistakes in the input or output format ...

# Program requirements
- Language: C++, compiled with GNU g++ using `-std=gnu++20 -O2`.
- Read from standard input and write to standard output ... Print nothing else ...
- Use fast input and output when the input or output is large.
- flush standard output after every message ...

# Final answer format
1. a short description of your algorithm and its time and memory complexity;
2. the complete program in a single ```cpp code block.
Your final answer must contain exactly one code block, and that code block is your submission.
```
