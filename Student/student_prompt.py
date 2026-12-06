"""The student prompt: one user message, no system message.

Layout of the message:

    OPENING                         role and task, and where the rules are
    problem body                    statement + samples + execution limits
    [guidance block]                only in guided arms (an editorial or hints); absent in the baseline
    RULES                           one submission, all-or-nothing, no tools
    HOW_TO_SOLVE                    understand -> design the full algorithm -> verify -> code -> review
    PROGRAM_REQUIREMENTS            C++ with the judge's compiler flags, stdin/stdout, fast I/O, [flush]
    ANSWER_FORMAT                   short description + exactly one ```cpp block = the submission

Design choices, with the released prompts they follow or depart from:

* No system message. Qwen3.6 has no default system message. Gemma 4's chat template adds no default
  text either: with thinking on it opens a system turn that holds only its <|think|> switch, which a
  custom system message would follow. DeepSeek-R1 and the Qwen reasoning cards likewise put all
  instructions in the user message. (Muse Glimmer, the student until 2026-12-03, inserted its own
  default system block with its reasoning strength; no system message kept that block.)
* The rules come after the problem, immediately before generation starts, as in LiveCodeBench
  ("### Question ... ### Format ..."), NeMo-Skills' LiveCodeBench-C++ prompt (statement, then "Write a
  C++14 or C++17 code ... ```cpp") and Qwen's "append the format instruction" advice. A short opening
  sets the role and says that the rules follow, as Open-R1's codeforces-cots, CodeElo and
  LiveCodeBench-Pro open with the role and task ("You will be given a competitive programming
  problem...", "You are a coding expert...", "You are a competitive programmer...").
* Plan before code, as an ordered process. USACO-bench asks for restate -> plain-English solution ->
  pseudocode -> code. Here the order is stated as a hard rule (no code before the algorithm is
  designed and verified), because every run is a single, unchecked submission.
* One submission and no tools are stated as facts of the setting, with their consequence (check
  corner cases and bugs before answering), since the student cannot test anything: all testing is
  hand tracing in the reasoning.
* The compiler and flags are the judge's own (agentv3/judge.py: g++ -O2 -std=gnu++20), rather than a
  language level the judge does not use.
* The final answer is a short description plus exactly one ```cpp block, the format of Open-R1 ("Put
  your final solution within a single code block") and LiveCodeBench-Pro ("wrap the code in ```cpp").
  extract.py takes the last C++ block of the answer.

PROMPT_VERSION is stored in every run record; change it whenever any text below changes.
"""
import hashlib

PROMPT_VERSION = "v1"

OPENING = (
    "You are an expert competitive programmer. Solve the following competitive programming problem by "
    "writing a complete C++ program. The problem statement comes first, followed by the rules and "
    "requirements for your solution."
)

RULES = """\
# Rules

1. **You have exactly one submission.** The program in your final answer is judged once, exactly as \
written. You will not see the verdict, and you cannot revise or resubmit it. Before you give your final \
answer, make sure that your program is correct on every valid input, including all corner cases, and \
that it contains no bugs.
2. **Judging is all-or-nothing.** The judge runs your program on hidden tests: the samples plus many \
larger and trickier inputs, up to the largest the constraints allow. Your submission is accepted only \
if it produces correct output on every test within the time and memory limits. There is no partial \
credit.
3. **You cannot run code.** No compiler, interpreter or other tool is available. All analysis, testing \
and debugging must be done by careful reasoning, such as tracing your algorithm and your code by hand."""

HOW_TO_SOLVE = """\
# How to solve

Work through the following steps in your reasoning. Do not start writing code until steps 1 to 3 are \
complete. If a later step reveals a mistake, go back and fix it.

1. **Understand the problem.** Restate the task precisely: the input, the required output and every \
constraint. Check your understanding against the samples.
2. **Design the complete algorithm.** Find the key observations, specify every step of the method and \
justify why it is correct. Work out its time and memory complexity and confirm that it fits the limits \
at the largest input size. If it does not, find a better algorithm.
3. **Verify the algorithm.** Trace it by hand on the samples and on small tricky cases, such as minimum \
sizes, equal or extreme values, and degenerate structures. If it fails on any of them, correct the \
algorithm before you continue.
4. **Implement it.** Write the complete program according to the verified plan.
5. **Review the code.** Read it line by line and check for integer overflow, floating-point precision, \
off-by-one errors, uninitialized or stale state, unhandled edge cases, and mistakes in the input or \
output format. Trace it on the samples. Fix every problem you find."""

PROGRAM_REQUIREMENTS = """\
# Program requirements

- Language: C++, compiled with GNU g++ using `-std=gnu++20 -O2`.
- Read from standard input and write to standard output, exactly in the format the problem specifies. \
Print nothing else: no prompts and no debug output.
- Use fast input and output when the input or output is large."""

INTERACTIVE_REQUIREMENT = (
    "- This problem is interactive: flush standard output after every message you send to the judge "
    "(for example with `cout << endl` or `fflush(stdout)`), and read each reply before you continue."
)

ANSWER_FORMAT = """\
# Final answer format

After your reasoning, give your final answer in this form:
1. a short description of your algorithm and its time and memory complexity;
2. the complete program in a single ```cpp code block.

Your final answer must contain exactly one code block, and that code block is your submission."""

# Guided arms only. The baseline message has no guidance block at all.
GUIDANCE_HEADS = {
    "editorial": ("# Solution write-up",
                  "Here is a correct solution write-up for this problem: the key observations, the "
                  "algorithm, why it works and its complexity."),
    "hints": ("# Hints",
              "Here are some key insights that can help you solve this problem."),
}


def guidance_block(kind: str, text: str) -> str:
    if kind not in GUIDANCE_HEADS:
        raise ValueError(f"unknown guidance kind {kind!r}; expected one of {sorted(GUIDANCE_HEADS)}")
    head, lead = GUIDANCE_HEADS[kind]
    return f"{head}\n\n{lead}\n\n{text.strip()}"


def build_user_message(body: str, interactive: bool = False, guidance: dict | None = None) -> str:
    """The whole user message. `body` is archive.problem_body()'s text (it starts with `# Problem:`);
    `guidance` is None (baseline) or {"kind": "editorial"|"hints", "text": ...}."""
    requirements = PROGRAM_REQUIREMENTS + ("\n" + INTERACTIVE_REQUIREMENT if interactive else "")
    parts = [OPENING, body.strip()]
    if guidance and (guidance.get("text") or "").strip():
        parts.append(guidance_block(guidance["kind"], guidance["text"]))
    parts += [RULES, HOW_TO_SOLVE, requirements, ANSWER_FORMAT]
    return "\n\n".join(parts)    # no trailing newline: some templates keep it before the end-of-turn token


def messages(user: str) -> list[dict]:
    """The chat: a single user turn. No system message (see the module docstring)."""
    return [{"role": "user", "content": user}]


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def template_sha() -> str:
    """Fingerprint of the fixed instruction text (everything except the problem and the guidance)."""
    return sha("\n\n".join([OPENING, RULES, HOW_TO_SOLVE, PROGRAM_REQUIREMENTS, INTERACTIVE_REQUIREMENT,
                            ANSWER_FORMAT]))
