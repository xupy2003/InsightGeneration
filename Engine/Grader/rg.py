"""ReasoningGraph's modules, used as they are from ../ReasoningGraph: config (the teacher model and the quote
and claim limits), api (the OpenAI Responses client, usage, the JSONL recorder) and the graph rules (END
routes and key nodes, the probe's view of a node). Importing this module puts ../ReasoningGraph on sys.path.
problems (the statement the student saw) is imported only when asked for, since it loads the archive."""
import sys
from pathlib import Path

RG_DIR = Path(__file__).resolve().parents[1] / "ReasoningGraph"
if str(RG_DIR) not in sys.path:
    sys.path.insert(0, str(RG_DIR))

import config as RC  # noqa: E402
import api as A  # noqa: E402
from graph import rules as R  # noqa: E402


def problems():
    """ReasoningGraph's problems module: names, slugs, graph directories and ProblemContext."""
    import problems as P
    return P


class GraphNotAccepted(RuntimeError):
    """The problem's graph is missing, or not (yet) accepted by its review: a build in progress writes drafts."""


def load_graph(problem: str, accepted_only: bool = True) -> dict:
    """The problem's graph.json, with depths and defaults filled in (rules.derive). accepted_only: refuse a
    graph whose status is not "accepted" (a draft of a build in progress, or a rejected one)."""
    import json
    path = problems().graph_dir(problem) / "graph.json"
    if not path.exists():
        raise GraphNotAccepted(f"{problem}: no graph.json")
    graph = json.loads(path.read_text(encoding="utf-8"))
    if accepted_only and graph.get("status") != "accepted":
        raise GraphNotAccepted(f"{problem}: the graph's status is {graph.get('status')!r}, not accepted")
    return R.derive(graph)


def statement(problem: str) -> str:
    """The problem message the student saw: statement, samples and execution limits."""
    return problems().ProblemContext(problem).statement
