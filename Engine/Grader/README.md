# Grader

The grader reads one student chain of thought (CoT) against the problem's reasoning graph. It reports:
- which nodes the student holds;
- where it first goes wrong for good (a committed error) or stalls;
- its save points;
- the cut, where the engine can continue it or insert guidance.

The design is in `../design.md` §6. The probes are blind: they never see a verdict, a test or the judge's output. The one exception is the speed probe, which is told that the program exceeded the time limit. Nothing from the grader reaches the student.

## How one grading runs

1. **Local checks**, with no model call: loops, the student writing the insertion header itself, and a context that is nearly full.
2. **Window probe** (effort medium). The text is read in order, in windows of up to 24k characters. For each node the probe gives the state at the window's end with a verbatim quote. It also lists off-graph claims, too-slow methods and stalls.
3. **Confirmation** (effort high). Wrong states are checked against the student's final version, in text order.
   - If a state is still wrong at the end, it is a committed error, and reading stops there.
   - An accepted program is read to the end instead: that is the END check.
4. **Program probe**, when the text reached END but the program failed: which hazards the program trips. **Speed probe**, on a time-limit failure: up to 3 slow steps, each with a fix.
5. **Fold** (`fold.py`): the node table, END, stop events, save points, the cut and the diagnosis class. Save points are paragraph breaks after a node is established.

An inserted node counts as held only once the student acts on it. Restating it is not enough.

## Files

| File | Role |
|---|---|
| `rg.py` | Access to `../ReasoningGraph`: graphs, statements, the API client |
| `params.py` | Model, efforts, window sizes, thresholds |
| `cot.py` | `Trace` (reasoning + answer) and `Insert` (an inserted span); units, windows, breaks |
| `checks.py` | Local stop checks |
| `probes.py` | The teacher calls, their instructions and answer checks; `Prober` caches and logs every request |
| `fold.py` | Turns probe answers into the result |
| `grade.py` | `grade()`, `carry()` (state carried into a continuation) and the command line |
| `validate.py` | Grader validation on the baseline traces: soundness on accepted runs, discrimination on failed ones |

## Use

```bash
cd Engine && source ../env.sh
python -m Grader.grade --model gemma --problem 2025/J-stacking-cups --runs 6 [--dry-run]
python -m unittest discover -s Grader/tests -t .        # offline tests, fake client
```

Main result fields:
- `class`: `END+AC`, `END+fail/...`, `noEND+AC` or `noEND+fail/...`;
- `held`, `committed`, `reached_end`, `frontier`, `first_stop`;
- `save_points`, `cut`, `pre_work`;
- `cost`.
