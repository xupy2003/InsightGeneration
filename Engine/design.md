# InsightEngine Engine: design

Draft for review, 2026-12-03. Every design choice carries a tag:

- **[U]**: your decision.
- **[T]**: backed by a test run on 2026-12-03 (numbers given).
- **[P]**: my proposal, to review.

§11 lists the open decisions.

**Update 2026-12-05 [U]: the END→CODE layer and running time are removed.** Gone from the code:
- the graph's hazards, and every speed or complexity rule in the graph builder's instructions (nodes never state running time; the judge still enforces the time limits, and a path still needs an accepted program);
- the grader's program and speed probes, its too-slow items, and the classes `END+fail/hazard:…`, `END+fail/slow` and `END+fail/other`: a trace that reaches END without an accepted program is now `END+fail`;
- the code stage and code items of `loop.py` and `start.py`, and the writer's code items.

Where the engine used to aim at the program, it now does this:
- `start.py`: when no graded run committed an error on the route and one reached END without an accepted program, nothing changes, and the same items run again with fresh seeds.
- `loop.py`: a continuation that reaches END without an accepted program stops the chain (status `end_failed`), and so does a move to, or a root at, a save point that already holds a whole route.

**Update 2026-12-06 [U]:** also removed: the grader validation (`Grader/validate.py` and its test; §6.7 and the `runs/validation/` entry of §10 are history), and the writer's answer-leak checks with the matching rules in its instructions (no complete program, no code copied from the reference or route program, no answer table; §7.3). The writer keeps its other checks, the verdict words among them.

**Update 2026-12-19 [U]: `start.py` runs step mode by default; cut mode is an option (`--mode cut`).** The user: back to step mode, round 1 states only the first node the student does not hold, keep the current cut mode as an option. Every chain from 2026-12-04 to 2026-12-18 ran cut mode, including all the chains of the CompetitiveCoding dataset. Cut mode was my proposal of 2026-12-04, taken from GPTv4's cut arm; it was not the user's decision, and GPTv4's own default was step mode. The step rules follow GPTv4's `diagnose.py` (step mode):
- Round 1: a level-1 item for the first route node, in graph order, the student does not hold (cut: every such node).
- After each round, the passed prefix of the route is extended. A node passed before (the profile's leading held nodes, or a node passed in an earlier round) stays passed unless most graded runs commit it wrong. Any other node passes when every graded run holds it (GPTv4's 3/3; under grade "best", the one graded run).
- The target is the frontier, the first route node not passed: its item goes one level up, or it gets a level-1 item. When most graded runs hold the frontier, the next route node most of them lack is the target instead. When the frontier's item is at level 4 or above and most failed graded runs stop later on the route, the frontier's item stays and the next node most runs lack is the target (GPTv4's move-on rule, user 2026-11-04).
- Jump (GPTv4, user 2026-11-05; `--jump-rounds 0` turns it off): a route node past the frontier that is committed wrong in at least half of the graded runs of each of the last 2 rounds gets a second change in the same round.
- When the whole route has passed, the cut rule picks the target. The END-without-AC rule (no change) applies in both modes.
- Route switch: only the first node of the new route that needs an item is added.
- A chain keeps the mode it started in; a state without a mode is a cut chain, and running it with another mode is refused.
- Not ported from GPTv4: its hazard, behavior and code-gap items, the restating of items the grader did not find, blocking, and phase 2 (compaction). `start.py` has none of these in either mode.

The sections below still describe the removed parts (§1–3, §5, §6.2–6.7, §7, §10–12); read those passages as history.

## 1. What the engine produces

The student, Qwen3.6-35B-A3B or Gemma-4-31B-it (see `../Student/`), writes one chain of thought (CoT) and one C++ answer. It has no tools and gets no verdict. On a problem it fails, the engine turns its attempts into three products:

1. **Correct traces:** the student's own CoT, ending in an accepted program and reaching END on the graph. It contains a few inserted insights, each labeled with its node and level.
2. **Verified pieces:** on a problem that is never solved, the chain up to its last verified save point.
3. **Diagnosis:**
   - where the student got stuck;
   - which nodes it reached by itself;
   - how much guidance it needed. This is the insight distance: the number of insertions and their levels.

Rules for everything below:

- **[U]** Guidance is never in the prompt. It is inserted into the CoT where the student is stuck, and the student continues from its own prefix plus the insight.
- **[U]** One submission per trace: no multi-round loop, and no verdict to the student.
- **[U]** No test leak. Nothing from the hidden tests reaches the insight writer or the student: no input, no expected output, no verdict type, no failing test. The engine may use "accepted or not" for its own decisions.
  - One exception **[U] 2026-12-04**: the grader's speed probe is told that a program exceeded the time limit, so it can find the slow step (§6.6). The writer gets the probe's diagnosis, never the verdict, and no passage may mention a verdict. (Removed with the speed probe on 2026-12-05: there is no exception now.)
- The PI's metric is usable data per unit of teacher API cost (graph, grader and writer tokens). Every teacher call is logged with its role and with the step it served.

## 2. Terms

| Term | Meaning |
|---|---|
| Graph | The problem's ReasoningGraph: nodes (claims), routes (AND-OR), END, a key node per route (its output rule), hazards on END→CODE |
| Prefix x | The prompt plus a cut of the student's CoT. It may contain inserted spans |
| Held node | A route node that the student's own text establishes and that no committed error contradicts later. An inserted node counts once the student's own text acts on it (§6.2) |
| Frontier f | The first route node that is not held: the current subtask |
| Save point | A cut position: after the last held node is established and before the student starts on f, at a paragraph break in prose (§6.4) |
| Continuation | The student writes on from x to its final answer. It never sees a subtask instruction |
| Stop events | **D**: committed error, confirmed by a second reading (§6.3): a node stated wrong and still wrong in the student's final version, a held node contradicted, a method clearly too slow, or a wrong claim no node covers.<br>**S**: stall: a loop, the insertion header written by the student itself, giving up or an unchecked guess, or the context nearly full (§6.5).<br>**F**: final answer |
| Clean extension | The part of a continuation before its first D or S event, ending at its last save point |
| Progress | The number of route nodes held at the end of a prefix, on the route where it holds the most |

## 3. The engine loop

**Since 2026-12-04 the setting is start mode (§12) [U]:** the insight goes at the start of the prompt. The mid-CoT loop below stays for comparison and ablations.

A subtask is the engine's **checking unit**, not a prompt to the student **[P]**. The student always continues the whole problem. The engine checks the continuation node by node and ignores everything after the first committed error. Save points work like save points in a game: the engine never stops the student at one, it only returns to the last one after an error.

```
Root:   grade the 10 baseline traces; x <- the save point that reaches farthest (ties: fewer tokens)
        no trace holds a node -> x <- the pre-work point of the shortest one, and step 1 is skipped:
                                 the 10 baseline traces are its self step
Step at save point x, frontier f (the first route node not held):
  1. Self    K continuations from x, nothing inserted
             any accepted               -> stop (tiers in §9)
             one passes f               -> x <- its last save point; repeat 1
  2. Insert  target t <- the group where >= 2 of the last step's K continuations first stop with a
             committed error (an off-graph error counts for the next step after the node held last);
             errors that carry the same held result too far form one group (cause probe, 2026-12-04),
             else a group is one node; else f; f <- t; write I(t, l) at t's next level at x (1..5);
             K continuations from x + kept passages + I
             any accepted               -> stop
             one passes f               -> x <- its last save point; go to 1
             none passes f              -> repeat 2 (I stays as a kept passage if it took its own
                                           group below 2 and the target switches)
  3. Back    no target has a level left -> f is blocked; another route at x (one without a blocked
                                           node, also after later moves), then the previous save
                                           point, then another root
Code stage (the text reached END, the program was not accepted; also a root whose cut already
            holds a whole route, since 2026-12-04):
             K re-implementations from the END save point (its self step);
             then items on what the latest programs show (§6.6, §7): correctness first, speed last;
             an item that removed its target stays; still not accepted -> stop the chain
```

Decided on 2026-12-03 [U]: the root rule and the pre-work point; self first; stop at the first accepted continuation; escalation one level at a time with no rewrite at the same level, then the backtracking order above; all K continuations graded; the code stage (§6.6); inserted nodes count toward END once taken up.

How the loop is meant to behave:

- **One rule covers both of your cases.** If the student lacks one node, one insertion is enough and the continuation runs to AC. If every node is hard, each continuation stops at the next node, and the engine ends up inserting node by node. The engine does not need to know beforehand which case it is in.
- **Self first [U].** This step defines where an insight is really needed. "Grader selection only, nothing inserted" is also a baseline the paper must report.
- **Selection [U].** All K continuations are graded [U]. Among those that pass f, keep the one with the most progress, and on a tie the shortest. This is the PI's "self-rollouts with quality selection". The others are kept as branches and right/wrong pairs (§9).
- **Passing f [U], strict since 2026-12-04.** A continuation passes f when f itself is held at its last save point (after an insertion: the student's own text acts on f, the uptake rule of §6.2), there is no committed error on f, and no S event comes before it. This holds for self steps too. Until 2026-12-04 a held later node that needs f also passed f; in the pilot that moved x on while f stayed unheld (Gemma 2024/K: N8 held, N4 not, x from 11.5k to 21.5k characters), and every move restarted the levels at 1.
- **Target [U], 2026-12-04.** After a step that moves nothing, the next passage is about the node where at least 2 of that step's K continuations first stop with a committed error, not held at x (the most such; ties: the current target, then graph order); with no such node, about the current target. Each target has its own level at x, so the engine can switch to another node and come back to the first one at its next level. In the pilot the frontier rule (the first unheld node) mostly missed where the student failed: Gemma 2019/C first stopped on N5 in 45 of 80 continuations while every passage was about N4, and 2025/J was given 19 passages on N3, which 47 of the 52 continuations after them never touched.
- **Off-graph errors [U], 2026-12-04.** An off-graph error counts for the next step after the node the student held last: the node whose held interval began last at the save point the continuation starts from (in a whole baseline trace, before the claim); its next step is a node of an END route, not held, with that node among its prerequisites, preferring one the student can derive now, then graph order (`Grader/fold.next_step`). Anchoring at x makes the K continuations of a step vote for one node. On the pilot's 2025/J gradings at x = 18,222 (N1, N2, N6 held), the three off-graph construction claims all go to N8 (S increasingly, then n, then the rest decreasingly), where the old rule gave N3.
- **Inserted nodes count toward END once taken up [U].** The inserted text is part of the training trace. This changes the 2026-11-02 rule ("given does not count toward END"), for this engine only. The uptake check covers the case that rule was made for: a hint stating the key node in a run that later states it wrong. The diagnosis still records which nodes came from insertions.
- **Root [U].** The baseline trace whose clean extension reaches farthest. If no baseline trace holds a node, the insertion goes at the **pre-work point** [U]: the last break before the student's first work on a route node (or its first wrong idea, too-slow plan or off-graph wrong claim), in the shortest such trace. It follows the student's own reading of the statement, so the insertion is never at the very start of the CoT, where it would act like a hint in the prompt.
- **Stop [U].** The first accepted continuation stops the chain. Every accepted continuation of that step is kept: gold if it reaches END, flagged if not (§9).
- **Escalation and backtracking [U].** When none of the K continuations passes f, the target's level goes up by one (no second item at the same level); the writer sees every failure on that node so far. When no target has a level left: another route at x that does not contain f (since 2026-12-04; before, only the current route was excluded), then the previous save point (the prefix since then may hold the student's own plan), then another root.
- **Route [P].** Re-chosen at each save point: the route where the prefix holds the most nodes. Ties go first to the route most baseline traces work on, then to the shorter route.
- **Pilot-2 decisions [U] 2026-12-04** (the user: "follow the recommendations"):
  - **Cause groups.** In pilot 2 one misconception of Gemma's on 2024/K showed up as first errors on six nodes (N4, N5, N6, N10, N11, N12: the ordinary recurrence N3 applied to the inverted state), so no node got 2 votes and the target switched between N10 and N12. Now, when at least 2 continuations stop at an error, one probe call (`Grader.probes` cause, effort high) gets the results the student holds at x, each with its own wording (the last two passages judged established), and the errors with their context. For each error it names the held result that the error carries beyond where that result holds, or none. Errors with the same source vote together. The group's passage is about the current target while the cause stays (or when the current target is among the group's nodes), else about its first node in graph order. The writer gets `cause` and scopes the student's own result (§7.2). This is also the answer to the strong prior (§11-16): option 2 with a location.
  - **Kept passages.** When the target switches at a save point and the passage just inserted took its own group from at least 2 first errors to fewer than 2, that passage stays in front of the next passages at x. Before, x held one passage at a time, so the errors a passage removed came back with the next one (2024/K, N10 and N12). Code items follow the same rule.
  - **Blocked nodes and route switches.** A node whose levels all failed blocks every route through it until the student holds it. Before, a move cleared the excluded routes, and the most-held rule chose the route through the failed node again (2019/C: N5, five more steps). When the student's own best route (by held nodes) goes through a blocked node, the writer gets `switch`: the passage first leaves that approach in one clause, in the student's terms, then states its node (2019/C: the student kept its route 2 after the engine moved to route 5).

## 4. Known failure modes and the rule against each

The causes come from DD2 (DirectDiag v2) and GPTv5, where most inserted insights were ignored: Qwen contradicted 50 of 80, Nemotron 74 of 80.

| Cause in DD2 / GPTv5 traces | Rule here |
|---|---|
| The wrong idea was already in the prefix (verbatim in 15/20 Qwen steps). The student copies its own text | Cut before its first appearance (§6.4) |
| The cut was inside a code block (11/20 Qwen steps) or just before `</think>` | Cut only at prose paragraph breaks |
| The student's own plan had formed just before the cut | Cut early. If all K continuations go back to that plan, move the cut before it |
| Giving up, guessing or loops in the prefix | Treat them as S events and cut before them |
| The student wrote fake insight headers (0 → 9 as insertions piled up) | Fewer insertions (self first). A self-written header is an S event. See also the insertion form, §7.4 |
| Context nearly full (47/80 Qwen continuations filled it) | Keep only clean extensions and prefer the shorter one on a tie. Change root when little room is left |
| A capability gap: the student cannot act on a vague insight | Raise the level. What still fails is the real signal (insight distance) |

**[T] Early-cut test** (Qwen, 2024/K, three DD2 insights, K = 4; OpenRouter `/completions` on CoreWeave; uptake judged by gpt-6-astra without knowing the arm):

| Insight | Original mid-code cut (212–220k-token prefix) | Early prose cut (37k-token prefix) |
|---|---|---|
| Two concrete level-3 insights | taken up 0/8, the old mistake in 8/8 | taken up 7/8, the old mistake in 0/8 |
| One vague level-2 insight | taken up 1/4 | taken up 2/4 |

- At the original cut the student copied its old enumeration code again, and different seeds gave identical text.
- The vague level-2 insight failed at both cuts: it needs a higher level, not a better cut.

## 5. Reasoning graph generation (`ReasoningGraph/`)

**Reuse [U].** The graph builder of `codebase/ReasoningGraph`, copied into `Engine/ReasoningGraph` on 2026-12-03 with its core code unchanged (see its README):

- The explorer sees only the statement. Each path is a program the judge accepted.
- An editorial path is added when the graph lacks it, and a reviewer checks the nodes.
- The key node is the route's output rule. Hazards sit on END→CODE.
- 97 accepted graphs exist; the rest are built on demand for the target set (§11).

**What the engine uses from a graph:**

- routes and key nodes, for the END test;
- node statements and `accept`, for grading and writing;
- hazards, for the code stage;
- path programs, for the writer, as a check on exactness only.

**Model-specific wrong claims ("traps") stay out of `graph.json` [P].** The graph stays the same for every student. Each student's wrong claims per node live in the engine state, collected from its baseline traces and from every failed continuation. They feed the cut rule (§6.4) and the writer (§7.2).

**Check before use [P].** Measure soundness and discrimination on this student's 10 baseline traces. The current 188/195 and 113/114 come from agent transcripts, not from pure CoT.

**Known gaps:**

- A correct route can be missing from the graph, for example the 2025/L Qwen DP. Such a trace is accepted without reaching END, so it is flagged, not lost (§9).
- 2024/G has only an editorial path: the explorer failed on it.
- 29 graphs were built with the explorer prompt from before 2026-11-03. That prompt dropped some slower approaches without submitting them, so these graphs may lack simpler routes the judge would accept.
- Too-slow approaches were not "wrong" for the old probe, so the cut rule could not find them. Example: enumerating every move on 2024/K, the main contamination in DD2. The probe now reports methods clearly beyond the limits (§6.2).

## 6. Grader (`Grader/`)

**Reused [U].** From ReasoningGraph's grader:
- the window probe's node states (established / wrong / working / absent), with verbatim quotes; "wrong" only for substantive errors;
- the adjudication rule: what counts is the student's final operative version, and passages its own text defeats are slips;
- the END rule: a key node held and no node of its route left wrong;
- the program probe.

The probes are blind: a pure CoT has no tool results, and no verdict is ever shown to them. The one exception is the code stage's speed probe, which learns that the time limit was exceeded (§6.6).

**What changes:**

| | Old grader (agent transcripts) | Here (one CoT) |
|---|---|---|
| Text read | The last substantive round: an agent restates its approach in every round | The whole CoT in time order, since a CoT never restates. Qwen: median 177k characters, 8 windows (p90 14, max 60). Gemma: median 25k characters, 2 windows |
| When | Once, offline, after the run | Online, in the loop: only the text after the save point; the states of the prefix are carried over |
| How far | Every window | A continuation that is not accepted is read up to its first committed error |
| Guidance | A hint in the prompt, probed once as `given` | Inserted spans inside the CoT, marked; only the student's own text counts |
| Positions | One quote per node per window | Also the first passage per node per window: where work on a node starts and where a wrong idea first appears |
| Programs | Up to 3 submissions | One final program. Draft code inside the reasoning is judged as text (93% of Qwen traces have drafts, median 4) |
| Dropped | | Round selection, tool results, the sighted mode, the hint probe |

### 6.1 Adapter

A Student record or a continuation becomes one text: the reasoning, then the answer.
- Units of at most 6k characters end at a paragraph or line break. A unit never crosses the reasoning/answer boundary or the edge of an insertion, and is tagged `reasoning`, `answer` or `inserted`.
- A window holds consecutive units, at most 24k characters.
- Unit ids are local to the window, so a request depends only on the window's text: continuations that share a prefix share cached answers.

### 6.2 Window probe [U]

One call per window, gpt-6-astra at effort **medium** [U]. Its input:
- the statement the student saw, with its limits;
- the nodes;
- the graph's dropped ideas (`exploration.considered`, about 1k characters) as background [U, §11-12];
- the texts inserted so far;
- the window.

For every node it returns the state at the end of the window, a quote, the student's claim, and the first passage in the window where the student starts working on the node (restating or summarizing the statement does not count, so that the pre-work point of §3 falls after the student's reading of the statement). It also lists:
- off-graph claims, as before;
- **too slow [U]:** methods the student commits to whose running time is clearly beyond the limits, about 100 times or more at the largest inputs. A method only considered and dropped in the window is not listed;
- **stalls [U]:** giving up, or committing to a guessed rule, formula or answer without checking it. A conjecture the student then checks is not a guess.

**Uptake rule [U].** For a node an inserted text states, restating or agreeing with it is not "established". The student's own text must act on it: compute, decide or write code with it, or derive a later node from it.

### 6.3 Reading order and committed errors [U]

1. Local checks first (§6.5).
2. **Accepted continuation:** read every window, then adjudicate every node the windows leave wrong (the old final review, effort high). This is the END check.
3. **Not accepted:** read the windows in order.
   - At the first wrong state of a node, one confirmation call (effort **high**) applies the adjudication rule. It reads the node's passages so far with their context, plus the end of the output: the last ~4k characters of the reasoning and the final answer with its program.
   - If the final version is still wrong, the error is committed: a D event at its first wrong passage, and reading stops after this window.
   - Otherwise it was a self-correction, which stays in the trace. Reading goes on, and later wrong states of that node count as slips.
   - Too-slow methods and off-graph wrong claims get the same kind of confirmation: committed when the final answer or program still relies on them. A committed one is a D event. A too-slow method that names no node is attributed to the frontier at that point; an off-graph claim to the next step after the node the student held last (§3, 2026-12-04; before, to the frontier). The writer gets it as the student's mistake on that node.
   - **Sequential confirmation [U] 2026-12-04.** A window's wrong states and claims are confirmed in text order, one at a time (`params.CONFIRM_BATCH`), and the first committed one ends the confirming; nothing after a stall or a local stop event in the window is confirmed either. Reading stops there anyway, so the first stop does not change. On the validation sample (cache replay, no request): the same windows, END, cut and first stop on all 120 traces, and 116 instead of 167 confirmations; replayed on pilot 2's 215 gradings, 231 instead of 830 (72% fewer), about half of pilot 2's teacher input.
   - **Small-model confirmation, tested 2026-12-04.** Confirmation and claims ran on gpt-5.4-mini or gpt-5.4-nano, with astra's windows from the cache.
     - Formal checks: only about a third of their adjudications passed at the first attempt. 7 (mini) and 4 (nano) of the 120 readings failed outright.
     - First stops: 8 and 4 of 56 failed traces got another first-stop node.
     - Where the verdicts differ and can be checked, astra was right. The small models missed concrete bugs in the final code, including a real bug the official tests miss, and judged by the verdict instead of the student's version.
     - Cost: they cut the confirm and claim cost from $21 to $6 (mini) or $1.3 (nano). Windows ($127 on this sample) dominate the grader, so the saving is 10–14%.
     - Window probe: on these models it fails the exact-quote checks: gpt-5.4-mini copied 130 of 166 window quotes exactly; most of the rest were stitched from separate lines or reworded.
     - Status: every role stays on gpt-6-astra.
4. Windows are read one at a time, so nothing after a stop is paid for. Throughput comes from grading many continuations at once.
5. Optional cost cap, off by default: stop reading after N windows in a row without a new held node. It saves grader calls but can shorten a clean extension.

### 6.4 Save points and the cut

The probe's quotes give, for every node, where it is first established and stays held, where work on it first starts, and where a wrong idea about it first appears.
- **Save points** (labels of the data): for each held node, the first line break in prose after it is established, after a blank line or after a line that ends a sentence. Blank lines alone are too rare: Qwen and Gemma write nested lists with single line breaks (Qwen 2025/J run01: 660 line breaks, 2 blank lines). Never inside a code block or an inserted span, never right before a code block, and at least 2k characters before the end of the reasoning.
- **Cut** (where the next continuation or insertion starts): the latest save point before the first D or S event such that no wrong idea or too-slow plan about f or a later route node appears before it, even one the student dropped later (§4: students copy their own earlier plans). If none qualifies, the cut is the start of the reasoning.
- If all K continuations after an insertion go back to the same earlier plan, the cut moves before that plan.

### 6.5 Stop events and local checks [U]

S events in v1:
- **Loops.** An 8k-character stretch that zlib compresses to under 10% of its size. On Qwen's baseline this flags 34 of the 38 runs that hit the length limit, and 6 of 1,466 answered runs (5 of them visibly looping).
- **The insertion header written by the student itself.** Only for insertion form (a). The exact header never occurs in the 2,336 baseline traces, while "key insight:" occurs in 150, so only the exact header counts.
- **Giving up or an unchecked guess**, from the probe.
- **Context nearly full:** more than 200k tokens.

A long stretch without a new node is not an S event: a clean extension ends at its last save point anyway.

### 6.6 Code stage

The program probe (effort high) reads the final program when the text reached END but the program was not accepted. For each node it says holds or contradicts, and for each hazard ok or tripped, with code quotes. It picks the hazard to insert and never sees the verdict.

**Speed probe [U] 2026-12-04.** A constant-factor TLE needs an implementation item, not a reasoning insight. The user ruled (translated): the grader can see the TLE, so it should find where the implementation is slow and tell the student, as an insight, what to watch for when implementing that step.
- **When it runs.** The program probe ran and the verdict was TLE.
- **What it is told.** Only that the time limit was exceeded. It reads the program against the statement's limits, together with the accepted program of the END route the text reached, when the graph has one.
- **What it reports.** Up to `params.SPEED_SPOTS` slow steps, the most costly first. For each: a code quote, the step, why it is slow (a count at the largest inputs, never a time or the verdict), the fix (keeping the student's method), and the kind (constant or complexity).
- **Class.** The trace is classed `END+fail/slow`.
- **Code stage.** The costliest slow step of each program counts toward the code-stage target `speed`. The writer states, in the student's voice and before the program, that when implementing that step it must take care of it, and what to do.
- **Correctness first [U] 2026-12-04.** A TLE can hide wrong answers: 2011/G has one test file, and of 32 programs that exceeded its limit (pilot 2 and the uptake test below), only 11 give right answers when run without a limit. So a tripped hazard or a contradicted node goes before `speed`, whatever the counts; `speed` comes only when nothing else is left. The targets come from the latest round's programs (all programs so far when none of the latest was probed), and an item whose target no new program shows stays in front of the next one.
- **Uptake on 2011/G (Gemma), 2026-12-04.** 0 of 24 continuations used the fix: the engine's two pruning items (8), a hand-written Newton item at the END save point and right before the code (8), and one with the full count and the Newton procedure (8). After every passage the student re-estimated the cost itself: 9 of 16 dropped the per-block factor (125,000 x 60 = 7.5e6, "fine"); with the full count, it cut bisection to 40 steps and judged that fast enough. Recorded as code_failed; the speed probe stays as it is.
- **Leak check.** Every passage is checked for verdict words (TLE, time limit exceeded, the judge, failing tests, ...).
- **Validation.** It runs with `speed=False`, so the 2026-12-04 validation protocol is unchanged.
- **Motivating case.** Pilot 2's 2011/G. Its four programs ran 60–160 bisection steps per block. The same DP with a few Newton steps fits the limit: 1.9 s on the test file against 10 s.

**[U]** Reaching END without AC means the code is wrong. With one submission the student may make a low-level slip, which a very simple item may fix. This is not the main purpose of the insights:
- first the self step: K re-implementations from the END save point;
- then hazard items on what the program probe finds (a tripped hazard, or a node the code contradicts), and only then on the slow step the speed probe finds, two levels, at most 3 insertions;
- if the program is still not accepted, the chain stops. With nothing tripped and no node contradicted there is nothing to insert, and the chain stops too.

### 6.7 Validation [U]

After all the code is written and both baselines are done [U]. On both students' baseline traces:
- soundness: accepted ⇒ END;
- discrimination: failed ⇒ no END, or a tripped hazard;
- whether the early-stop first error agrees with a full read;
- where the save points fall.

The agent-transcript numbers (188/195, 113/114) do not carry over: the text is different and the probe has changed.

Sample **[U]** (2026-12-03):
- soundness on 30 accepted traces per student;
- discrimination on 30 failed traces per student, from target problems. The engine grades these anyway when it chooses roots, so with a shared probe cache that work is not repeated;
- early stop against a full read on 20 failed traces;
- save points checked by hand on 10.

Qwen's baseline traces are long: the median is 156k characters for accepted traces and 227k for failed ones, about 7 and 10 windows. Gemma's are 24k and 29k, about 1 and 2 windows. The sample is roughly 500 to 650 window probes, plus the confirmations.

An accepted trace without END is not always a grader error. When the confirmation names an input, the student's program and the reference are run on it; a different output means the accepted program has a real bug that the official tests miss. The smoke test found one: Qwen 2011/A run07, input 10 2 1 1 31 44, reference `3A`, student `2A 1M`.

**Results** (2026-12-04, on the graphs in use after the §11-11 rebuild; `runs/validation/report.md`):

| | Qwen | Gemma |
|---|---|---|
| soundness (accepted ⇒ END) | 26/30 | 28/30 |
| discrimination (failed ⇒ no END or a tripped hazard) | 30/30 | 30/30 |

- **The 6 accepted traces without END.**
  - 3 are real bugs that the official tests miss. On the confirmer's input, the student's program and the reference give different outputs: Qwen 2011/A run07, Qwen 2020/I run08 and Gemma 2025/H run10.
  - 1 is a grader false positive: Gemma 2025/E run07. Its program leaves stale entries in a map, and they cancel out. The grader read N8's accept text ("removes A−B") literally. The graph is an older-prompt one, and the problem is not a target.
  - 2 are unresolved: Qwen 2014/E run01 and 2016/A run02. Random stress tests found no input where the program and the reference differ (3,000 cases each, plus 400 large cases for 2016/A).
- **Discrimination.** One failed Qwen trace reaches END and trips hazard H3. The other 59 have no END.
- **Early stop against a full read** (20 failed traces).
  - The first stop agrees on 15/20. The node of the early committed error is committed in the full read too on 16/19. END agrees on 20/20.
  - Qwen 2023/B and 2025/A: the student came back to the node after the early stop and never established it. The full read leaves the node in progress and stops first at gave_up. In 2023/B the full read commits N6 for the same final decision (output 4 whenever w ≥ 4).
  - Qwen 2011/C: the full read's last window takes a composite node as established, and the program's mapping contradicts that.
  - Qwen 2019/J and Gemma 2016/H: the full read stops first at another node. The early node is committed there too.
- **Save points** (10, checked by hand).
  - Each falls at the line break right after the passage that establishes its node.
  - The node is truly held in all 10.
  - In 3, the rest of the node's content comes within the next three lines or was stated just before.
- **Teacher cost:** 838 requests, 87 of them cache hits; 9.5M input and 1.1M output tokens.

## 7. Insight writer (`InsightGen/`)

### 7.1 When and what

**When.** Only after K continuations from x, without any insertion, all fail to pass f.

**What.** One item, about the target node only (§3: where the continuations first go wrong, else f), at the target's level l. The levels are GPTv4's:

1. the conclusion;
2. the conclusion plus one clause ruling out the misreading the student showed;
3. an executable rule or case list;
4. level 3 plus a small worked example on which the student's version gives a different result;
5. the full procedure, traced on the example, and why the student's approach fails there.

Hazard items for the code stage have two levels, as in GPTv4.

### 7.2 Writer input [U]

As written in `InsightGen/writer.py` and `loop.py` (`node_item`, `failures`):
- the statement;
- node f: its statement and `accept`;
- the route in order. Each step is marked "held by the student", "stated by an earlier passage", "this passage", "earlier, not held by the student" (since 2026-12-04 the target need not be the first node the student lacks) or "later". Steps the student does not hold are not stated;
- the student's mistakes on f in the failed continuations at this save point: the grader's wrong rows on f, plus too-slow plans, stalls and the committed off-graph claims attributed to f, as claims with verbatim quotes, at most 10. This makes the item specific to the model;
- at a higher level, the earlier passages on f at this point, each with the first 400 characters the student wrote after it and its first stop event;
- the last 3,000 characters before x, so that the item uses the student's own names and notation;
- from level 3 on, the route's accepted program, for exactness only (the copy check of §7.3 applies);
- never tests, verdicts or failing inputs (a code item on a slow step gets the speed probe's diagnosis, not the verdict);
- since 2026-12-04 [U]: the passages kept at x come before the new one and are part of the last 3,000 characters; their steps are marked "stated by a passage just before this one";
- `cause` (a target picked by a cause group): the held result the errors carry too far, in the student's own words, and those errors with quotes. The passage points at that result in a few of the student's words, says where it stops holding and what holds there, which is the node's conclusion;
- `switch` (the student's own best route goes through a blocked node): what the student holds only on that route and the blocked step. The passage first leaves that approach in one short clause, naming it as the student wrote it, without stating the blocked step. A passage with `cause` or `switch` gets 40 more student tokens.

A code-stage item gets the hazard (statement and check) or the node the program contradicts, the program probe's quotes and reasons, the last 3,000 characters and the earlier code items.

The writer is gpt-6-astra at effort high, through the grader's Prober (cache, session log, teacher tokens under the role `write`). A text that fails a check goes back with the reasons, at most 3 times. After that the chain stops with an error and resumes on a rerun.

A rule added on 2026-12-04 after the loop's smoke test: every letter or name in the passage must mean the same in the student's last 3,000 characters, or be defined in the passage in a few words. The node's letters are the graph's own. In the smoke test (Gemma 2024/K, N4, level 1), the passage began "until d moves". It used the graph's d, the largest disk of the moved stack, but the student had used d only once, for the disk moved at step k. With the rule, the same request gives "let d be the largest original R1 disk. Until d moves ...". The input is unchanged (§11-14).

### 7.3 Checks on the text [U]

- ASCII only, one block without blank lines;
- a cap per level in the student's tokens, GPTv4's: L1 70, L2 130, L3 220, L4 320, L5 450. The writer is told 90% of it, because it misjudges the student's tokens. Code items: 60 at level 1, 120 at level 2;
- no complete program, and no run of 16 code tokens shared with the reference or the route program;
- no node or hazard ids, and no answer table (8 or more integers the statement does not contain);
- form (b): no mention of a hint, an insight, a teacher, a tutor or an editorial;
- nothing derived from the tests.

### 7.4 Form of the inserted text

- **(a) GPTv5's header**, "Here is a key insight that can help you solve this problem:", then the item.
  - **[T]** Long-prefix test (2012/L, Qwen, insertion after a 30k-token prefix): the student continued naturally, never mentioned "insight", and the continuation was accepted. One sample, no control.
  - In long DD2 chains, Qwen began writing such headers itself.
- **(b) The student's own voice, without a header**, for example "Wait, the key point is …". The trace then reads as one CoT.
- In both forms the span is labeled. Whether the loss covers it is a training choice.
- **[U] (b)**, adopted after the A/B of 2026-12-03 (`experiments/insert_form_ab/README.md`). The setup: 2024/K, each student's shortest baseline trace cut at its pre-work point, 4 seeds per arm, uptake labeled blind to the form.
  - A concrete item (the rods after k moves, N1) was taken up 4/4 in both forms by both students. Without an insertion: Gemma 4/4 (it already knows N1), Qwen 1/4.
  - A vague item (the goal is the real state after the bulk move): Qwen 0/4 in both forms, contradicting it every time; Gemma 3/4 (a) and 2/4 (b), one sample apart.
  - No continuation wrote a header of its own. None was accepted.

## 8. Student continuation interface

- **[T]** OpenRouter `/api/v1/completions`, with the raw prompt already put through the chat template. A chat-API prefill does not continue: the model starts a new think.
  - **Qwen:** CoreWeave only, because Ambient and AkashML wrap the raw prompt as a user message. Guard: the billed `prompt_tokens` must equal the local count, otherwise the call is discarded.
  - **Gemma:** Parasail fp8 (user decision, 2026-12-03). Parasail strips `<channel|>`, the token that ends the thought, so `parse_merged` (`../Student/`) splits thought from answer; a continuation whose boundary is `unknown` stays out of the clean data.
- **[T] Cost.** Re-sending a prefix is cheap: 31k tokens ≈ $0.003, and 212k ≈ $0.02 per call (about $0.007 when the provider caches it).
- **Output cap.** Gemma's Parasail and DeepInfra endpoints streamed past 32,768 tokens when checked (asked for an answer of about 50k tokens on 2026-12-03); Muse, whose provider stops at 32,768, was replaced by Gemma on 2026-12-03.
- **Seeds and context.**
  - Both students accept a seed.
  - Context is 262k for both.
  - Prefer short clean extensions, and change root when a save point leaves too little room.

## 9. Data products

| Product | Source | Tier |
|---|---|---|
| Full trace | Every accepted continuation at the last step: the student's text plus labeled insertions | **gold** if it reaches END; **flagged** [U] if accepted without END (a graph gap or wrong reasoning, for review; not gold) |
| Verified prefix | An unsolved chain, up to its last save point | **silver**: grader only; its soundness on CoT is measured in the validation (§6.7) |
| Branch | Another continuation at a save point that passed f, cut at its last save point | silver |
| Right/wrong pair | A continuation that passed f against one that failed it, from the same save point | for preference learning or RL |
| Subtask start | A save point plus node f; reward = f established | the PI's "subtask as its own END" |

- A gold trace is used once, as it is: SFT needs no cutting.
- Save points are the node boundaries. The engine computes them anyway, and every other row of the table needs them.
- Each record stores:
  - problem, student and chain;
  - save points with their node ids;
  - insertion spans (node, level, writer call);
  - branch id and tier;
  - the teacher tokens spent.

## 10. Layout

The repository is self-contained: code imports only from inside it, and the archive and the weights come in through `WF_ARCHIVE` and `MODELS_DIR` (defaults `data/ICPC_WF` and `models/`; on della both are symlinks).

The published repository holds the code only: `data/`, `models/`, `runs/`, `experiments/` and the graphs under `ReasoningGraph/graph/graphs/` are left out.

```
InsightEngine/
  env.example.sh     OPENAI_API_KEY, WF_ARCHIVE, MODELS_DIR, OPENROUTER_API_KEY; env.sh is local and not shared   (done)
  data/, models/     the ICPC WF archive and the local weights; not shared   (done)
  Student/           the student harness (another agent's)
    agentv3/         problem loader, problem message and judge, copied byte for byte from agentv3   (done)
  Engine/
    design.md
    ReasoningGraph/  graph building and the 102 graphs (97 copied from codebase/ReasoningGraph, 12 of them since rebuilt; 5 built here); judges with Student/agentv3   (done)
    loop.py          engine loop (§3): one resumable chain per (student, problem); roots, steps, backtracking, code stage   (v1 written, offline tests pass)
    start.py         start mode (§12): profile, route, rounds of K runs with the insight in the prompt's hints block   (v1 written, offline tests pass; pilot from 2026-12-04)
    continuation.py  OpenRouter /completions client: raw templates, prompt-token guard, Gemma's split   (v1, checked on the real API)
    Grader/          adapter, window probe, ordered reading with confirmation, save points, pre-work point, local checks, program probe   (v1 written, offline tests pass; validated 2026-12-04, §6.7)
    InsightGen/      writer.py: node passages (levels 1-5) and code-stage passages (2 levels), forms a/b, text checks   (v1 written)
    experiments/     insert_form_ab/: the insertion-form A/B (§7.4); contested_form/, gptv4_start/: the experiments behind §12
    tests/           offline tests of continuation.py and loop.py (fake student, judge and teacher)
    runs/<student>/<slug>/   state.json, roots/, steps/SNN/{prefix,cont_j,grade_j}.json, teacher/ (sessions), loop.log
    runs/start/<student>/<slug>/   start mode: state.json, roots/, R<rr>/{hints,run_j,grade_j}.json, teacher/, start.log
    runs/probe_cache/        the teacher's answers keyed by request, shared by every chain and the grader validation
    runs/validation/         the grader validation (Grader/validate.py, removed 2026-12-06): sample, early/, full/, report.md, savepoints.md

The engine runs in a Python with `tokenizers` and `openai` (on della the conda env qwen): the prompt-token guard counts the raw prompt with each student's tokenizer.json under MODELS_DIR (Qwen3.6-35B-A3B/, gemma-4-31B-it/).
```

## 11. Open decisions (please mark)

1. ~~Insertion form~~ **[U]**: (b) the student's voice; the A/B found its uptake not lower than (a)'s (§7.4).
2. ~~Self first~~ **[U]**: kept; at a root with nothing held, the 10 baseline traces are its self step.
3. ~~Inserted nodes toward END~~ **[U]**: they count once taken up (a change to the 2026-11-02 rule, for this engine only).
4. ~~Target set~~ **[U]**: every problem at 0 AC in a student's baseline, for that student; problems without a graph get one.
5. ~~Root~~ **[U]**: the baseline save point that reaches farthest; with nothing held, the pre-work point (§3).
6. ~~Accepted without END~~ **[U]**: stops the chain, flagged, not gold. **[U] 2026-12-05:** a flagged AC counts as AC (§12, Products).
7. Defaults **[U, tentative]**:
   - K = 4, all graded;
   - levels 1–5, starting at 1, one level at a time;
   - at most 2 backtracks per node and 3 roots;
   - at most 20 steps per (student, problem), about 80 continuations;
   - a prefix over about 150k tokens moves to an earlier point (the context is 262k);
   - code stage: at most 3 hazard insertions;
   - teacher tokens are logged per role; no hard cap until the pilot.
   - Order: the code with offline tests; the grader validation once both baselines are done (§6.7, done 2026-12-04); a pilot on 2025/J, 2024/K, 2019/C and 2011/G with both students; then the full run.
8. ~~Graph code location~~ **[U]**: copied into `Engine/ReasoningGraph` (2026-12-03).
9. ~~Muse relay~~: moot, Gemma replaced Muse (2026-12-03).
10. ~~New graphs~~ **[U]**: built for every target problem that lacks one. On 2026-12-03: Qwen 2011/B, 2012/K, 2014/H, 2019/J; Gemma 2012/A. Both baselines are complete (157 problems × 10 runs each). The targets are 65 problems for Qwen and 49 for Gemma, 114 pairs, all with an accepted graph (the 5 builds were accepted on 2026-12-03). The four pilot problems are at 0/10 for both students.
11. ~~Rebuild the older-prompt graphs~~ **[U]**: rebuild them before the grader validation (2026-12-03). The 12 target problems whose graphs were built on 2026-11-02 and 03, before the explorer prompt left speed to the judge. The problems: 2022/U, 2023/B, 2023/F, 2023/J, 2024/G, 2024/I, 2024/J, 2024/K, 2025/A, 2025/B, 2025/C and 2025/J. All are Qwen targets; Gemma's are the same less 2024/I and 2025/C. The other graphs are rebuilt only when a student's accepted trace misses END. The new graphs are built into `ReasoningGraph/graph/rebuild_20261203/` and swapped in once accepted; the old ones go to `ReasoningGraph/archive/2026-12-03_old_prompt/`, and a problem whose rebuild is not accepted keeps its old graph.
   - **Done 2026-12-04:** all 12 rebuilds were accepted and swapped in.
   - Together they have 217 nodes and 61 paths; the old graphs had 176 and 40. 9 graphs grew. 2024/G (5 → 4 nodes), 2025/B (26 → 22) and 2025/J (25 → 21) shrank.
   - 2024/G again has only the editorial path: the explorer did not solve it.
   - Cost: 3.29M input and 0.90M output tokens, 274k and 75k per graph. That is about twice the estimate of 150k and 35k.
   - 17 graphs of the older prompt or cap remain, none of them a target.
12. ~~Dead ends per node~~ **[U]**: the graph's dropped ideas (`exploration.considered`) go into every window request as background, with no per-node post-pass. A committed too-slow method is a stop event (§6.2–6.3).
13. ~~Paths from the student's own accepted traces~~: not needed, the target set has no problem at 1–3/10.
14. ~~Writer input and caps~~ **[U]** (§7.2, §7.3): kept as written (2026-12-03): GPTv4's level caps (70/130/220/320/450 student tokens, code items 60/120); the student's mistakes on f with quotes; the earlier passages with what the student did after them; 3,000 characters of the student's text; the route's accepted program only from level 3; gpt-6-astra at effort high.

15. ~~Pilot 1~~ (2026-12-03 22:33 PT to 12-04 00:17 PT, `runs/pilot/`): Qwen's four chains stopped in root grading on an 8-second burst of OpenAI `insufficient_quota` (now waited out, `ReasoningGraph/api.py`); Gemma 2011/G stopped on a confirmation that failed its checks 3 times (now repaired by `probes.salvage_confirm`). Gemma 2025/J, 2024/K and 2019/C used all 20 steps: 0 solved, 0 of 240 continuations accepted, and f was never established after any of 168 insertions (absent 48, working 78, wrong 42, at levels 1 to 5). Teacher input 13.7M tokens, 57% of it confirmations; student $0.95. **Decided [U] 2026-12-04:** the target by first errors, strict passing and the off-graph next step (§3). Pilot 2 (Gemma, `runs/pilot2/`, from 2026-12-04 11:00 PT) also found that a root can already be at END: Gemma 2011/G's three roots hold all of route 2 and fail by TLE (the student precomputes every block's area by bisection with a scan per iteration, about 100 n^3). Such a root now starts the code stage; before, it ran a self step with no frontier, and the old code would have stopped on it. Its program probe found no tripped hazard and no contradicted node, so the code stage has nothing to say there.
16. ~~Open: a strong prior~~ **[U] 2026-12-04: cause groups (§3), the passage scopes the student's own result.** (Gemma 2024/K.) The target is right there (N4 is the most common first error: 25 of 80 continuations first stop on it), but N4 was never established after 14 passages on it (56 continuations: wrong 26, working 29, absent 1). The student applies the standard Hanoi step "to move disk i, first gather all smaller disks on the third rod", which is N3 for legal states and which it holds, to the illegal state after the big move, where disks buried under d cannot move first. The level-5 passage traced the right moves and named the rule as wrong; two of its four continuations wrote "Move all j < d to rod X" 6 to 7k characters later. The rule comes back far from the passage: a median of about 13k characters after it, 1 of 26 within 1k. Possible rules: a second insertion right before the student's first work on f in the continuation; passages phrased inside the student's own recurrence; or nothing (the backtracking gives up on the pair).

17. ~~Pilot 2's open items~~ **[U] 2026-12-04** ("follow the recommendations"): (1) verify the 2025/J solve with 16 more continuations from each of the two prefixes (`experiments/verify_2025j`); (2) cause groups; (3) kept passages; (4) blocked nodes and route switches (§3); (5) the code stage with the speed probe and correctness first (§6.6).

18. ~~Pilot 3 and the student overriding passages~~ **[U] 2026-12-04: the insight goes at the start of the prompt (§12).** Pilot 3 (both students, `runs/pilot3/`) solved 2025/J for both, but neither solve is the passages' doing: Gemma's passage prefix and the prefix without it each gave 1/16 in 16 more continuations (`experiments/verify_solve`), and Qwen's came at a self step. 2011/G ended code_failed for both, and Gemma's 2019/C and 2024/K used all 20 steps. The students wrote past the passages: "Actually, the simplest approach ...", "Wait, this is from a different problem's solution. Let's ignore this", and Qwen asked whether it had hallucinated the text. §12 has the experiments that followed.

Decided for the grader on 2026-12-03 [U]: confirmation of committed errors (§6.3); too-slow methods and off-graph wrong claims as errors (§6.2–6.3); the four S events (§6.5); the uptake rule (§6.2); window probe at effort medium, confirmation and adjudication at high; validation after all the code and both baselines (§6.7).

Not in v1:

- the student's self-reflection (a PI item);
- the Kimi-style iterative baseline;
- the one-shot (DD-style) baseline in this harness;
- training;
- pruned traces.

## 12. Start mode: the insight at the start of the prompt

**[U] 2026-12-04.** The user (translated): "In our current setting one success is enough, so no re-scoring is needed. But the student overruling the teacher, as in GPTv5, seems to be back. GPTv4's way of putting the insight right at the start seemed to work better, and GPTv4's insights for these 4 problems are all available. Look again when your control experiment is in. If it still does not work, take GPTv4's insights as they are and run each problem 8 times. If that does better, change the current setting and put the insight at the start."

What led to it **[T]**:

- **The form does not decide it** (`experiments/contested_form`). Six contested pilot-3 steps, 8 continuations per arm, the passage's content fixed:
  - form b, the student's own voice: target held 2 of 48, ended wrong 32 of 48;
  - form a, addressed to the student under the header: the same, 2 and 32.
- **GPTv4's insights at the start** (`experiments/gptv4_start`). Its converged insights in the Student prompt's hints block, 8 pure-CoT runs per problem:
  - 2025/J: 5/8 for both students;
  - 2024/K, 2011/G and 2019/C: 0/8 for both. GPTv4's agentv3 successes there (tools, several submissions) do not carry over to one pure-CoT submission.
- **Placement control** (`experiments/gptv4_start/midcot.py`). The same 2025/J text inserted at the loop's save point (pilot-3 prefix, form a header): Gemma 0/8, Qwen 4/8.
  - Placement matters for Gemma.
  - The whole-route content matters for both: the loop's single-node passages gave about 1 in 16 on 2025/J.

The chain (`start.py`; offline tests in `tests/test_start.py`):

```
Profile: judge the 10 baseline programs on every test; grade the one that passes the most tests
         (grade "best"; "all": all 10) with the root gradings of loop.py and the same probe cache;
         a node is held if held in >= 60% of the graded runs and committed wrong in <= 20% (GPTv4's thresholds)
Route:   the END route with the fewest nodes not held (ties: the shorter, then the earlier);
         it changes only by the route switch below
Round 1: a level-1 item for every route node not held (GPTv4's cut mode; since 2026-12-19 only with --mode cut, see the update at the top)
Round r: insight <- node items in graph order, then code items, a blank line between items
         prompt  <- the Student prompt with the insight in its hints block
         K = 4 runs, seeds seed_base + 100 r + j, each judged once (on every test: the passed count)
           any accepted -> stop: solved (gold with END, flagged without; flagged stops too by default)
         grade the run that passes the most tests (ties: the lower j); accepted runs until one reaches END
           (the hints are inserted spans at the start of the trace)
         one change for round r + 1:
           runs reaching END with a program not accepted: >= 1, and >= the top node's first errors
             -> a code item from the program probe (correctness first, 2 levels; as in §6.6)
           else the route node with the most first committed errors (ties: graph order),
                else the route node held in the fewest runs
             -> its item one level up (at most 5; at 5 it is written again), or a level-1 item
At most 12 rounds (GPTv4's ROUNDS1). No blocking and no early stop: an unsolved chain runs every round.
```

- **Route switch [P], 2026-12-04** (`Settings.switch_routes`, on by default; `--fixed-route` turns it off):
  - The rule: when more of a round's first committed errors lie off the route than on it, the chain moves to the END route not used before that holds most of those errors (ties: the fewest nodes not held, the shorter, the earlier).
  - Items off the new route and all code items are dropped. The next round adds a level-1 item for each node of the new route that the student does not hold or just failed on.
  - Why: on 2019/C the cheapest route is route 5, an approach of its own (N16-N19). In round 1, 3 of the 4 first errors were on the main approach's nodes (N4, N5, N6), for both students. In Gemma's next two rounds on route 5, 6 of its 7 first committed errors were off it (the 8th run stopped at a stall).
  - The first pilot ran with a fixed route. Its 2019/C chains continue that way, and forks after round 1 run with the switch (`runs/start_switch/`).
- **Generation [P].** Each run is one request on the Student harness's chat path: the pinned providers, the sampling and the output cap of the baseline and of the GPTv4-start runs. It does not use the /completions path of §8, since nothing is continued.
- **Grading [P].** The trace starts with the hints as inserted spans: the lead line ("Here are some key insights that can help you solve this problem."), then one span per item.
  - The uptake rule (§6.2) applies: a node an item states counts as held only where the student's own text acts on it.
  - The lead line in the student's own text would be a local stop event (§6.5). None of the 64 GPTv4-start runs quotes it.
- **Writer [P].** Form "start" (§7.4): one item of the hint list, addressed to the student, in the statement's own terms. Its input:
  - no student text, since nothing comes before the prompt;
  - the route, each node "stated by another item", "reached by the student itself" or "this item";
  - the student's mistakes on the node in its runs: the latest rounds first, then the baseline;
  - for a rewrite, the earlier versions, each with the mistakes made with it.

  The level caps and the text checks are those of §7.3. The own-voice rule of form b does not apply.
- **Writer failure [P], 2026-12-05.** An item the writer cannot write within its checks is asked for a second time (each ask sends the checks' reasons back up to 3 times). If that fails too, the item keeps its earlier version (a new item is left out), and the round runs anyway. Before this, Gemma 2019/C stopped at round 12: its level-5 rewrite of N17 stayed over the 450-token cap (533 tokens) in all 3 attempts.
- **Blocked gradings [P], 2026-12-05.** A run whose grading request the API refuses for its content ("Request blocked.") is left out of the round's decision instead of stopping the chain. A round with no graded run and no accepted one still stops the chain, and every other fatal error (a used-up quota) stops it as before. The refusal that stopped Qwen 2024/K at round 9 did not recur when the chain was resumed.
- **Grading only the run that passes the most tests [U], 2026-12-05** (`Settings.grade`, "best" by default; `--grade all` restores the pilot's rule). The user (translated): "To save the grader's cost, grade only the rollout that passes the most test cases each time, to save API resources. Here, assume the rollout that passes the most test cases is the best rollout so far."
  - The count: `judge_count.py` judges a program exactly as agentv3's judge does (the same compile, tests, order, runners and limits) and keeps the first failure's verdict as the official one. It also runs the tests after the first failure and counts the tests passed. The count only picks the run to grade; the writer and the student never see it (§4, no test leak).
  - Why not the tests before the first failure: in the 114 targets' baselines, that count names a single best run in only 49 of 114 pairs. In 20 pairs every run fails the first sample. Qwen's 2025/J baseline runs fail at test 1 to 3, yet pass 54 to 79 of the 136 tests.
  - Checked on 24 baseline programs (6 problems, 2 interactive, 2 with a checker): the verdict and first failure agree with the recorded judge on 23. The 24th, on the interactive 2024/L, agrees with the official judge run again today (4 of 4 times).
  - Order: the most tests passed, then the lower run number. When the API refuses that grading, the next run in the order is graded. In a round with accepted runs (they pass every test, so they come first), the accepted runs are graded until one reaches END, so that the round's tier is known. Each chain grades at most 1 baseline run + 1 run per round (+ up to 3 accepted runs once), against 10 + 4 per round before.
  - The profile then comes from one baseline run: a node is held when that run holds it and does not commit it wrong.
- **Products [P], 2026-12-05.** Every accepted run is a product with a tier:
  - gold, if its grading reaches END;
  - flagged, if it does not;
  - ungraded, if it was not graded.

  Gold stops the chain, and so does flagged (§11-6).
  - **[U] 2026-12-05.** The user (translated): "Flagged ACs count as AC too." A pair solved by a flagged run counts as solved. Gold and flagged are still reported separately.
  - The user was shown the pilot's two flagged solves before deciding. Gemma 2024/K's program agrees with the reference on every n <= 12. Qwen 2011/G's program is wrong on inputs the official data lacks.
  - `--continue-flagged` (off by default) runs on past a flagged AC instead. It also reopens a chain that stopped on flagged runs only, with the change that round would have made.
- **Offline check [T], 2026-12-04.** For all 8 pilot pairs, the profiles came from the probe cache alone, and the prompt without hints reproduces the baseline prompt. Items in round 1:

  | Student | 2025/J | 2024/K | 2019/C | 2011/G |
  |---|---|---|---|---|
  | Gemma | 6 | 4 | 4 | 1 |
  | Qwen | 7 | 7 | 5 | 2 |
- **Pilot.** The four pilot problems with both students, from 2026-12-04 18:34 PT (`runs/start/`, tmux `ie_start_gemma` and `ie_start_qwen`), every run graded. Results:

  | Student | 2025/J | 2011/G | 2024/K | 2019/C |
  |---|---|---|---|---|
  | Gemma | R1, 1/4, gold | R3, 1/12, gold | R9, 1/36, flagged (program correct) | 0/48; 0/48 with the switch |
  | Qwen | R1, 4/4, gold | R2, 1/8, flagged (program wrong) | 0/48 | 0/48; 0/48 with the switch |

  The baseline is 0/10 on every pair.
- **Full run [P], 2026-12-05.** All 114 baseline-0/10 pairs (Qwen 65, Gemma 49; the 8 pilot pairs among them, run again) under grade "best", in `runs/start_best/`. Each student has a supervisor, `start_batch.sh`, which reruns `start.py` until every chain is finished. Both finished in one pass (Gemma 2026-12-05 03:00 PT, Qwen 08:04 PT), no failed chain.
  - Solved (an accepted run in some round, flagged included): Qwen 53/65 (gold 49, flagged 3, ungraded 1: its accepted run's grading was refused), Gemma 41/49 (gold 35, flagged 6). Solved in round 1: Qwen 25, Gemma 23; with at least 2 of the solving round's 4 runs accepted: Qwen 22, Gemma 20. Median insight of a solved pair: 265 tokens (Qwen), 242 (Gemma).
  - Not solved in 12 rounds: Qwen 2012/I, 2013/G, 2014/J, 2016/H, 2016/J, 2018/J, 2019/C, 2019/F, 2021/D, 2024/E, 2024/K, 2025/G; Gemma 2016/H, 2016/I, 2018/I, 2018/J, 2019/C, 2024/G, 2024/K, 2025/G. Of the 42 problems on both lists: both solved 28, Qwen only 2, Gemma only 7, neither 5.
  - Chance check (null: the insight has no effect): a beta-binomial fitted to each student's baseline counts (157 problems x 10 runs) gives a 0/10 pair a 34% (Qwen) / 36% (Gemma) chance of at least one accepted run in 48 runs, i.e. 22.3 / 17.5 chance solves expected against 53 / 41 observed; in round 1 (4 runs) 5.0 / 4.0 expected against 25 / 23; solved with at least 2 of the solving round's 4 runs accepted, 1.9 / 1.6 expected against 22 / 20. The solved count therefore overstates the effect; fresh-seed runs of each final insight measure it.
  - Cost: 25% of the runs graded (Qwen 326 of 1300, Gemma 228 of 896); teacher input 38.6M tokens (Qwen, median 357k a pair) and 9.1M (Gemma, median 97k), profiles included; students $93.47 (Qwen) and $5.03 (Gemma).
- **Pairs with accepted baseline runs [U], 2026-12-05** (`Settings.max_baseline_ac`, `Settings.stop_accepts`; `--max-baseline-ac 3 --stop-accepts 2`). The user (translated): "Also run the ones with at most 3 ACs, and just use the best of the fail cases." Targets: the pairs whose baseline has 1-3 accepted runs of 10, Qwen 26 and Gemma 29 (43 problems, 12 on both lists).
  - Profile: only failed baseline runs are read. A run accepted by its record is not judged again; a run accepted when judged again is left out too (`profile.accepted_runs`). Under "best" the failed run that passes the most tests is graded.
  - Stop rule [U] (user, 2026-12-05 12:50 PT, translated): "No need to stop at 4/4; stop when 2 of the 4 runs are AC." A round with at least 2 accepted runs of 4 stops the chain (`--stop-accepts 2`); its accepted runs are graded until one reaches END, for the tier. A round with 1 accepted run goes on: its failed run that passes the most tests is graded for the next change, and the accepted run is a product left ungraded. The batch first ran with my choice of 4/4 ([P], from GPTv4's medium rule 3/3). Under 4/4, 20 of the 29 Gemma chains and 12 of the 17 Qwen chains had gone on past a round with 2-3 accepted runs. `start.py --rewind --stop-accepts 2` takes such a chain back to that round: the later rounds and the round's grading of a failed run move to `<chain>/rewound/<time>/`. The next run decides the round again from its files: same hints, same runs, only the accepted runs graded, with no student or writer request. Status line: "first AC R<r>, best a/4 R<r>".
  - Graphs: 10 of the 43 problems had none (2011/H, 2012/G, 2013/A, 2013/B, 2013/D, 2015/B, 2016/M, 2018/E, 2019/H, 2024/D). They are built by `ReasoningGraph/explore_list.sh lists/missing_ac13_20261205.txt 5` (tmux `ie_graphs_ac13`, from 09:22 PT); their chains start on the supervisor's next pass once a graph is accepted. All 10 builds ended by 10:17 PT. 8 graphs were accepted. 2016/M and 2024/D were flagged, because their remaining findings were structural and the reviser may only change wording. At the user's request I fixed both by hand (13:22 PT; `provenance.edited_by_hand`, old versions in `history/`). 2016/M: batching compute runs is an optional speed-up, since the unbatched program ran in 0.08 s of 2 s. So the batching node and the literal-simulation node are removed, every simulation node allows either time advance, and P4 moves to `merged_paths`. 2024/D: the three rounding constructions become one node, reachable through any of the three matching algorithms. The exploration reviewer found no blocking issue in either graph, so both are accepted, and all 9 waiting Qwen chains can run.
  - Launched 2026-12-05 09:25 PT in `runs/start_ac13/` (tmux `ie_ac13_qwen` with 16 pairs at once, `ie_ac13_gemma` with 12), lists in `runs/start_ac13/lists/`. Gemma finished all 29 chains under 4/4 at 11:33 PT. Qwen was stopped at 12:56 PT for the new rule: 16 of its chains had finished, 2021/L was in R11, and 9 had not started (no graph yet). The user then paused all jobs (13:01 PT). The rewind is built and tested but not yet applied to these runs. At 13:26 PT, at the user's request (translated: "Just run the 9 Qwen chains that have not run"), only those 9 were launched, with the 2-of-4 rule (`lists/qwen_ac13_rest9.txt`, tmux `ie_ac13_qwen9`, all 9 at once). The other 37 chains are left as they are and are not rewound.
