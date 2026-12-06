"""The grader's settings (../design.md §6). Standard library only, apart from ReasoningGraph's config."""
from .rg import RC

# --- the teacher calls (user decision 2026-12-03: the window probe at medium, confirmation and adjudication at high)
MODEL = RC.API_MODEL                # gpt-6-astra
EFFORTS = {"window": "medium",      # one call per window
           "confirm": "high",       # a node judged wrong: the adjudication rule (also the final review of accepted traces)
           "claim": "high",         # a too-slow method or an off-graph wrong claim: does the final answer rely on it?
           "program": "high",       # the program probe of the code stage
           "speed": "high",         # where a program that exceeded the time limit spends its time (code stage)
           "cause": "high"}         # which earlier result of the student's own the step's first errors reuse (loop)
ATTEMPTS = 3                        # answers sent back for failing the checks, per request

# --- units and windows (§6.1)
UNIT_CHARS = 6000                   # a unit ends at a paragraph or line break near this size
WINDOW_CHARS = 24000                # one window probe reads at most this much
QUOTE_CHARS = RC.QUOTE_CHARS        # 300
CLAIM_CHARS = RC.CLAIM_CHARS        # 300
STATEMENT_CHARS = 12000             # of the statement shown to the probes (the longest graphed one has 7.4k)
OFF_GRAPH_PER_WINDOW = 5
TOO_SLOW_PER_WINDOW = 3
SPEED_SPOTS = 3                     # slow steps the speed probe may report for one program
STALLS_PER_WINDOW = 3

# --- what the confirmer sees (§6.3)
CONTEXT_BEFORE = 1200               # characters of the student's text before a passage
CONTEXT_AFTER = 2000                # and after it
END_REASONING_CHARS = 4000          # the end of the reasoning
END_ANSWER_CHARS = 16000            # the end of the final answer, which holds the program
CONFIRM_BATCH = 1                   # wrong states and claims confirmed at once, in text order; the first committed
                                    # one ends the confirming (sequential confirmation, user decision 2026-12-04)
REPAIR_QUOTES = False               # replace a quote that copies the text with slips by the exact passage (small
REPAIR_RATIO = 0.9                  # models write "then" into a copied sentence); difflib similarity needed

# --- local stop checks (§6.5), calibrated on the Qwen baseline on 2026-12-03: a ratio under 0.10 flags 34 of
# the 38 runs cut at the length limit and 6 of 1,466 answered runs, 5 of them visibly looping
LOOP_CHARS = 8000                   # a loop: a stretch this long that zlib compresses to under LOOP_RATIO of its size
LOOP_STEP = 4000
LOOP_RATIO = 0.10
CONTEXT_FULL_TOKENS = 200000        # prompt plus output tokens
# the insertion header of form (a) (design §7.4); the exact phrase is in none of the 2,336 baseline traces,
# while "key insight:" is in 150, so only the exact header counts
INSERT_HEADERS = ("Here is a key insight that can help you solve this problem",
                  "Here are some key insights that can help you solve this problem")

# --- save points (§6.4)
MIN_TAIL_CHARS = 2000               # a save point lies at least this far before the end of the reasoning

# --- options
MAX_IDLE_WINDOWS = None             # cost cap, off: stop reading after this many windows without a newly established node
INSERTED_COUNT_TOWARD_END = True    # design §11-3 (open): an inserted node the student acted on counts toward END
