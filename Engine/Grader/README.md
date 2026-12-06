# Grader

The grader reads one student chain of thought (CoT) against the problem's reasoning graph. It reports:
- which nodes the student holds;
- where the student first goes wrong for good (committed errors) or stops making progress (stalls);
- the save points;
- the cut, where the engine continues the student or inserts guidance.

The design is in `../design.md` §6. The probes reuse ReasoningGraph's node states, adjudication rule, END rule and program probe (`../ReasoningGraph/`).

The probes are blind. They never see a verdict, a test or the judge's output, and the student never sees anything from the grader. `Trace.accepted` is used only to decide how far to read.

## Files

| File | What it holds |
|---|---|
| `rg.py` | Access to `../ReasoningGraph`: problems, graphs (`load_graph`), statements, the API client |
| `params.py` | Every setting: model, efforts, window sizes, check thresholds, options |
| `cot.py` | `Trace` (one text: reasoning, then answer) and `Insert` (an inserted span). Units, windows, and the breaks where a save point may lie |
| `checks.py` | Local stop checks, no model call: loops, the student writing the insertion header itself, context nearly full |
| `probes.py` | The four teacher calls (window, node confirmation, claim confirmation, program), their instructions, tools and answer checks. `Prober` caches, logs and sends failing answers back; `Tally` counts tokens per role |
| `fold.py` | Turns probe answers into the node table, END, D and S events, save points, the cut and the diagnosis class |
| `grade.py` | `grade()`, `carry()` and the command line |
| `validate.py` | The validation of `../design.md` §6.7: the sample, the gradings and the report |
| `tests/` | Offline tests with a fake client |

## How one grading runs

1. **Local checks** (`checks.py`). A loop is an 8k-character stretch that zlib compresses to under 10% of its size. The other two checks are the exact insertion header outside an inserted span, and more than 200k tokens of context.
2. **Windows in order.** The text from `start` is cut into units of at most 6k characters and windows of at most 24k. Units end at a paragraph or line break. They never cross the reasoning/answer boundary or the edge of an inserted span, and their ids are local to the window, so requests that share a prefix share cache entries. One window probe per window runs at effort medium. For every node it gives the state at the window's end with a verbatim quote, and the first passage on the node. It also lists off-graph claims, too-slow methods and stalls. An answer that fails the checks goes back with the reasons, at most 3 times. If the last one still fails only on list entries (off-graph claims, too-slow methods, stalls) or on first passages, it is kept with those dropped; a row without its first passage starts at its state's quote. A failing state quote is never salvaged (2026-12-04: one validation window failed 3 times on a first passage).
3. **Not accepted:** reading stops at the first committed error.
   - The first wrong state of a node gets one confirmation call at effort high. That call reads the node's passages so far with their context, plus the end of the reasoning and the final answer.
   - If the final version is still wrong, the error is committed: a D event at its first wrong passage, and reading stops after this window.
   - Otherwise the student corrected itself, and later wrong states of that node are slips.
   - Too-slow methods and off-graph wrong claims get a claim confirmation (effort high). One the final answer still relies on (`kept`) is a D event, attributed to the frontier at that point.
   - A stall (giving up, or an unchecked guess) is an S event.
   - Wrong states and claims are confirmed in text order, `params.CONFIRM_BATCH` (1) at a time, and the first committed one ends the confirming: nothing after it, or after a stall or local stop in the window, is confirmed (sequential confirmation, 2026-12-04).
4. **Accepted:** every window is read. Every node the windows leave wrong gets the final review, which is the same confirmation over its whole trail. This is the END check.
5. **Program probe** (effort high), only when the text reached END and the program was not accepted. It reports each hazard as ok or tripped.
6. **Speed probe** (effort high; user decision 2026-12-04), when the program probe ran and the verdict was TLE (`Trace.verdict`).
   - It is told only that the time limit was exceeded, and reads the program against the statement's limits, with the accepted program of the reached END route as a reference (`route_programs`).
   - It reports up to 3 slow steps, each with a code quote, the step, why it is slow as a count at the largest inputs (never a time or the verdict), the fix, and the kind: constant or complexity.
   - The class becomes `END+fail/slow`, and the engine's code stage writes an item on the costliest step.
   - `speed=False` turns it off; the validation runs that way.

**Uptake rule.** A node that an inserted span states is held only once the student acts on it: computes, decides or writes code with it, or derives a later node from it. Restating it does not count. Quotes must come from the student's own units.

**Save points and the cut** (`fold.py`):
- **Save point:** for each held node, the first break after it is established. A break is a blank line, or a line break after a sentence end. It is never inside a code block or an inserted span, never right before a code block, and at least 2k characters before the end of the reasoning. Only breaks before the first stop event count, except on accepted traces.
- **Cut:** the latest save point before which no wrong idea, too-slow plan or off-graph wrong claim about the frontier f or a later node of the route appears. Ideas the student later dropped count too. With no such point the cut is 0, the start of the reasoning.

## Running it

Run it from `InsightEngine/Engine` on the login node. The OpenAI key comes from `InsightEngine/env.sh`. Records come from `InsightEngine/Student/runs/<model>/<arm>/<slug>/runNN.json`.

```bash
source ../env.sh
python3 -m Grader.grade --model gemma --problem 2025/J-stacking-cups --runs 6 --dry-run   # windows and local stops only, no calls
python3 -m Grader.grade --model gemma --problem 2025/J-stacking-cups --runs 6
```

Options:
- `--arm` (default `baseline`);
- `--full` reads every window even when the program was not accepted;
- `--jobs` sets how many records are graded at once;
- `--lookahead` sets how many windows are asked at once. With 1, nothing after a stop is paid for.
- `--out` changes the output folder, by default `runs/<model>/<slug>/grade/`.

The output folder holds:
- `runNN.json`, the grading (schema `grader-v1`);
- `sessions.jsonl`, every request, answer, retry and usage;
- `cache/`, answers keyed by the request's hash. A rerun of the same text costs nothing.

## Validation

`validate.py` runs the validation of `../design.md` §6.7 on both students' baseline traces (sample chosen by the user on 2026-12-03):
- soundness: 30 accepted traces per student, one per problem;
- discrimination: 30 failed traces per student, one per target problem (0 of 10 accepted);
- early stop against a full read, on 10 of each student's failed traces;
- 5 save points per student, written out to be checked by hand.

Its early-stop gradings are the engine's root gradings: the same tag (`RNNW`), the same defaults, and the probe cache the engine uses (`Engine/runs/probe_cache/`). The engine then finds these requests in the cache.

```bash
source ../env.sh; PY=python   # needs tokenizers and openai
$PY -m Grader.validate sample          # runs/validation/sample.json, seeded; never redrawn
$PY -m Grader.validate grade --jobs 8  # resumable; --exclude LIST skips problems, --limit N grades the first N
$PY -m Grader.validate report         # runs/validation/report.md and savepoints.md
```

Another teacher on the same sample writes to its own directory, and `compare` checks it against `runs/validation` (or `--ref`) trace by trace: END, class, first stop, cut, held nodes, and calls and tokens per role.

```bash
$PY -m Grader.validate grade --out runs/validation_seq --offline        # from the probe cache only, no request
$PY -m Grader.validate grade --out runs/validation_conf_mini --role-model confirm=gpt-5.4-mini \
    --role-model claim=gpt-5.4-mini --repair-quotes                        # one role on another model
$PY -m Grader.validate compare --out runs/validation_conf_mini --ref runs/validation_seq
```

`Prober(models={role: model}, offline=..., repair_quotes=...)` does the same in code. `repair_quotes` (default `params.REPAIR_QUOTES`, off) replaces a quote copied with slips (other whitespace, a changed word; difflib similarity at least 0.9) by the exact passage. On 2026-12-04, gpt-5.4-mini copied 130 of 166 window quotes exactly and 8 more within that similarity. The other 28 were stitched from separate lines or reworded, so its window answers kept failing the checks.

Confirmation on a small model, with gpt-6-astra windows from the cache (2026-12-04, `runs/validation_conf_{mini,nano}` against `runs/validation_seq`, sequential confirmation):

| | gpt-5.4-mini | gpt-5.4-nano |
|---|---|---|
| confirm answers accepted at the first attempt | 39 of 113 | 36 of 112 |
| early readings not graded (3 failed attempts) | 7 of 120 | 4 of 120 |
| failed traces with another first-stop node | 8 of 56 | 4 of 56 |
| soundness, astra / this (graded traces) | Qwen 26/26, Gemma 26/26 | Qwen 26/27, Gemma 28/27 |
| discrimination, astra / this | Qwen 26/25, Gemma 30/30 | Qwen 28/28, Gemma 28/28 |
| confirm and claim cost (astra on the same items: $21.40) | $6.03 | $1.34 |

Most failed checks are formal: a basis or slip that is not one of the listed passages, final established with a wrong passage left standing, or (nano) a reason longer than one sentence. Where the verdicts differ, astra was right in every case that could be checked. The small models judged the approach and missed concrete bugs in the submitted code: mini on qwen 2017/B run09, and nano on qwen 2012/F run03 and on qwen 2020/I run08, a real bug that the official tests miss. nano also flagged a correct representation as wrong (gemma 2019/E run03). On qwen 2015/L run04, both small models accepted a true claim that the student rejected, because the code was accepted anyway. The other disagreements are attribution calls that either reading supports. Prices are $ per 1M input/output tokens: gpt-6-astra 10/50, mini 0.75/4.50, nano 0.20/1.25. On this sample the windows cost about $127, so a small confirmer would save 10–14% of the grader.

## Using it from the engine

```python
from Grader import cot, grade as G
from Grader.probes import Prober
from Grader.rg import load_graph, statement

graph, stmt = load_graph(problem), statement(problem)
prober = Prober(out_dir)
root = G.grade(cot.Trace.from_record(record), graph, stmt, prober, tag="R")
x = root["cut"]["pos"]
# a continuation: its text is root.text[:x] + inserted span + new text;
# the record gives inserts=[{start, end, node, level, id}] and gen_start
cont = G.grade(cot.Trace.from_record(cont_record), graph, stmt, prober,
               tag="C1", start=x, carried=G.carry(root, x))
```

`load_graph` refuses a graph whose status is not `accepted` (a build in progress writes drafts with status `exploring`); `accepted_only=False` reads it anyway.

Every grading of one chain needs its own `tag`, which prefixes its window labels. The prefix's rows keep their positions, because a continuation's text begins with the prefix unchanged.

Main result fields:
- `class`, the diagnosis. It is one of `END+AC`, `END+fail/hazard:H`, `END+fail/other`, `noEND+AC` (flagged), `noEND+fail/D:<kind>:<node>`, `noEND+fail/S:<kind>` or `noEND+fail/none`;
- `stopped`, `events` and `first_stop`;
- `held`, `committed`, `reached_end` and `end_routes`;
- `route`, `frontier` and `progress`;
- `save_points` and `cut` (`pos`, `held`, `route`, `frontier`, `progress`);
- `pre_work`, the pre-work point: where the engine inserts when nothing is held (`../design.md` §3);
- `nodes`, the per-node trajectory, intervals, first work (restating the statement is not work) and first wrong;
- `confirmations`, `claims`, `program` and `hazards_tripped`;
- `cost`, the teacher tokens per role.

`held` is the state at the end of what was read. The cut uses only what lies before the first stop.

## Decisions (2026-12-03)

| Decision | Where |
|---|---|
| A committed error is the first wrong state, confirmed by one adjudication call. Reading stops only if the final version is still wrong; candidates are confirmed in text order up to the first committed one | `grade.grade` (`confirm`), `probes.CONFIRM_INSTRUCTIONS`, `params.CONFIRM_BATCH` |
| Too-slow methods (about 100 times over the limits) and off-graph wrong claims are D events once confirmed, attributed to the current f | `probes.WINDOW_INSTRUCTIONS`, `probes.CLAIM_INSTRUCTIONS`, `fold.summarize` |
| The graph's dropped ideas (`exploration.considered`) go into every window request as background | `probes.window_payload` |
| S events: loops, own header, giving up or an unchecked guess, context over 200k. A long stretch without a new node is not one | `checks.py`, probe `stalls`; `params.MAX_IDLE_WINDOWS` is a cost cap, off |
| Uptake rule for inserted nodes | `probes.WINDOW_INSTRUCTIONS`, `probes.check_window` |
| Window probe at effort medium; confirmation, final review, program and speed probes at high | `params.EFFORTS` |
| A TLE program at END gets the speed probe, told only the time limit was exceeded; no verdict word reaches a passage (2026-12-04) | `probes.SPEED_INSTRUCTIONS`, `probes.VERDICT_WORDS`, `grade.grade(speed=)` |
| Inserted nodes the student acted on count toward END (`../design.md` §11-3, decided 2026-12-03) | `params.INSERTED_COUNT_TOWARD_END` |
| The pre-work point: the last allowed break before the first work on any node, first wrong row, too-slow plan, off-graph wrong claim or stall. Restating or summarizing the statement is not work on a node | `fold.pre_work_point`, `probes.WINDOW_INSTRUCTIONS` (`first_quote`) |
| Validation after all the code is written and both baselines are done | `../design.md` §6.7 |

## Tests

```bash
cd Engine && python3 -m unittest discover -s Grader/tests -t .
```

The 21 tests make no API calls. A fake client answers from markers in the text (`N2 wrong`, `slip`, `SLOW(N3)`, `GIVE UP`, `KEEP`). They cover:
- the early stop with confirmation, and self-correction;
- the full read with the final review;
- too-slow methods kept and dropped, and stalls;
- the local loop stop;
- continuation from the cut with an insertion and carried state, and the uptake rule;
- the inserted-toward-END option;
- the cache and the program probe;
- the pre-work point;
- `rg.load_graph` refusing a graph that is not accepted;
- a salvaged first passage, served again from the cache;
- the validation run end to end (`test_validate.py`).

## Status

Version 1 was written on 2026-12-03.

One real-API smoke test was run on Gemma, 2025/J run06:
- 4 requests, 35.7k input and 3.2k output tokens, and no answer sent back;
- N1 committed: an adjacent-cup recurrence, which the confirmation refutes with the order (2,1,3);
- cut 0, f = N1.

On 2026-12-03 the window probe's `first_quote` was redefined: restating or summarizing the statement is not work on a node. Before, Gemma's 2024/K run10 had its pre-work point at character 379, inside its restatement of the problem. A check on the first windows of all 20 baseline traces of 2024/K (both students; 20 requests, 263k input and 31k output tokens) found every pre-work point after the student's restatement. Gemma run10's point moved to 905, just before its first work on N1.

Validated on 2026-12-04 (`../design.md` §6.7; the report is `runs/validation/report.md`):
- soundness: Qwen 26/30, Gemma 28/30. Of the 6 misses, 3 accepted programs have real bugs that the official tests miss, 1 is a grader false positive, and 2 are unresolved;
- discrimination: 30/30 for each student;
- early stop against a full read (20 traces): the first stop agrees on 15, the early committed node is committed in the full read on 16/19, and END agrees on 20;
- the 10 save points, checked by hand, all fall right after the passage that establishes their node;
- the teacher used 9.5M input and 1.1M output tokens in 838 requests.
