import argparse
import html
import json
import re
import time
import xml.etree.ElementTree as ET
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from baseline_run import prompt_model, queue_proof_batch
from insight_generation_loop import (
    fetch_dep_graph,
    fetch_question,
    grade_student_reasoning,
    run_student,
)
from judge import judge_proof

LEVEL_LABELS = {
    1: "L1_1",
    2: "L2",
    3: "L3",
    4: "L4",
}
MAX_LEVEL = 4
MAX_ROUNDS = 12
DEFAULT_MODE = "step"
DEFAULT_MOVE_ON_LEVEL = 4
DEFAULT_JUMP_ROUNDS = 2
DEFAULT_JUMP_WRONG_SHARE = 0.5


def fetch_paper_text(question, papers_dir=None):
    """Read and return the source paper ``.txt`` for exactness at L2–L4 (empty string if missing)."""
    base_dir = Path(__file__).resolve().parent
    papers_root = Path(papers_dir) if papers_dir else base_dir / "papers"
    paper_code = question["paper"] if isinstance(question, dict) else str(question)
    slug = paper_code.strip().removeprefix("arXiv:").replace("/", "_")
    txt_path = papers_root / slug / f"{slug}.txt"
    return txt_path.read_text(encoding="utf-8") if txt_path.exists() else ""


def _parse_graph_index(dependency_graph_xml):
    """Parse node metadata and directed dependency edges from raw dependency graph XML."""
    def _tag(src, name):
        m = re.search(rf"<{name}>(.*?)</{name}>", src, flags=re.DOTALL | re.IGNORECASE)
        return html.unescape(m.group(1).strip()) if m else ""

    nodes = {}
    for m in re.finditer(r"<node>(.*?)</node>", dependency_graph_xml, flags=re.DOTALL | re.IGNORECASE):
        nb = m.group(1)
        nid = _tag(nb, "id")
        if nid:
            nodes[nid] = {
                "id": nid,
                "type": _tag(nb, "type"),
                "name": _tag(nb, "name"),
                "statement": _tag(nb, "statement"),
            }

    edges = []
    for m in re.finditer(r"<edge>(.*?)</edge>", dependency_graph_xml, flags=re.DOTALL | re.IGNORECASE):
        eb = m.group(1)
        frm, to = _tag(eb, "from"), _tag(eb, "to")
        if frm and to:
            edges.append((frm, to, _tag(eb, "role"), _tag(eb, "how")))

    return nodes, edges


def _topological_order_nodes(node_ids, edges):
    """Order ``node_ids`` topologically (prerequisites first), preserving original order on ties."""
    keep = set(node_ids)
    orig_pos = {nid: i for i, nid in enumerate(node_ids)}
    children = defaultdict(list)
    indeg = {nid: 0 for nid in node_ids}

    for frm, to, _role, _how in edges:
        if frm in keep and to in keep and frm != to:
            children[frm].append(to)
            indeg[to] += 1

    ready = sorted([nid for nid in node_ids if indeg[nid] == 0], key=lambda n: orig_pos[n])
    dq = deque(ready)
    ordered = []

    while dq:
        cur = dq.popleft()
        ordered.append(cur)
        newly_ready = []
        for nxt in children[cur]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                newly_ready.append(nxt)
        if newly_ready:
            merged = sorted(list(dq) + newly_ready, key=lambda n: orig_pos[n])
            dq = deque(merged)

    # Append any remaining nodes (in case of a cycle in the graph) in original order
    seen = set(ordered)
    for nid in node_ids:
        if nid not in seen:
            ordered.append(nid)
    return ordered


def _parse_item_xml(text):
    """Extract the ``<item>...</item>`` block from per-node writer output."""
    m = re.search(r"<item>(.*?)</item>", text, flags=re.DOTALL | re.IGNORECASE)
    return (m.group(1) if m else text).strip()


def _init_node_status(baseline_analysis, subgraph_order):
    """Initialize per-node status dict from the baseline reasoning diagnosis."""
    by_id = {n["id"]: n for n in (baseline_analysis.get("nodes") or []) if n.get("id")}
    status = {}
    for nid in subgraph_order:
        entry = by_id.get(nid, {})
        status[nid] = {
            "name": entry.get("name", ""),
            "type": entry.get("type", ""),
            "level": 0,
            "level_label": "self",
            "conjectured": bool(entry.get("conjectured")),
            "established": bool(entry.get("established")),
            "wrongly_committed": bool(entry.get("wrongly_committed")),
            "used": bool(entry.get("used")),
            "last_updated_round": 0,
        }
    return status


def _update_node_status_from_analysis(node_status, analysis, round_num):
    """Update per-node diagnostic flags from a round's reasoning analysis."""
    for entry in analysis.get("nodes") or []:
        nid = entry.get("id")
        if not nid:
            continue
        cur = node_status.setdefault(
            nid,
            {
                "name": entry.get("name", ""),
                "type": entry.get("type", ""),
                "level": 0,
                "level_label": "self",
            },
        )
        cur["conjectured"] = bool(entry.get("conjectured"))
        cur["established"] = bool(entry.get("established"))
        cur["wrongly_committed"] = bool(entry.get("wrongly_committed"))
        cur["used"] = bool(entry.get("used"))
        cur["last_updated_round"] = round_num


def _collect_node_mistakes(node_id, analyses_by_round, cap=6):
    """Collect per-node failure excerpts (latest rounds first, then baseline) plus latest off-graph errors."""
    node_mistakes = []
    seen_quotes = set()
    off_graph_errors = []

    for rnum, analysis in sorted(analyses_by_round, key=lambda x: x[0], reverse=True):
        for entry in analysis.get("nodes") or []:
            if entry.get("id") != node_id:
                continue
            if entry.get("wrongly_committed") or not entry.get("established"):
                key = (entry.get("quote", ""), entry.get("notes", ""))
                if key not in seen_quotes:
                    seen_quotes.add(key)
                    node_mistakes.append(
                        {
                            "round": rnum,
                            "conjectured": bool(entry.get("conjectured")),
                            "established": bool(entry.get("established")),
                            "wrongly_committed": bool(entry.get("wrongly_committed")),
                            "quote": entry.get("quote", ""),
                            "notes": entry.get("notes", ""),
                        }
                    )
        off = analysis.get("off_graph_analysis") or {}
        if off.get("errors") and len(off_graph_errors) < 2:
            off_graph_errors.append(
                {
                    "round": rnum,
                    "strategy": off.get("strategy", ""),
                    "errors": off.get("errors", ""),
                }
            )

    return {
        "node_mistakes": node_mistakes[:cap],
        "recent_off_graph": off_graph_errors,
    }


def _build_node_status_view(target_nid, subgraph_order, node_status, stated_ids, graph_nodes):
    """Build an ordered route view showing which nodes are established, stated by another item, or this item."""
    view = []
    for pos, nid in enumerate(subgraph_order, 1):
        st = node_status.get(nid, {})
        gnode = graph_nodes.get(nid, {})
        if nid == target_nid:
            role = "this item"
        elif nid in stated_ids:
            role = "stated by another item"
        elif st.get("established") and not st.get("wrongly_committed"):
            role = "established by student"
        else:
            role = "other"
        row = {
            "position": pos,
            "name": gnode.get("name") or st.get("name", ""),
            "type": gnode.get("type") or st.get("type", ""),
            "status": role,
        }
        if role in ("stated by another item", "established by student"):
            row["statement"] = gnode.get("statement", "")
        view.append(row)
    return view


def write_node_hint(
    question,
    dependency_graph_xml,
    graph_nodes,
    target_nid,
    level,
    subgraph_order,
    node_status,
    stated_ids,
    mistakes,
    earlier_versions=None,
    paper_text=None,
    model_args=None,
    prompt_path=None,
):
    """Write a single-node hint item at level 1 (L1_1) through 4 (L4) using ``prompt_insight_writer_node.txt``."""
    base_dir = Path(__file__).resolve().parent
    sys_path = Path(prompt_path) if prompt_path else base_dir / "prompt_insight_writer_node.txt"
    system_prompt = sys_path.read_text(encoding="utf-8").strip()

    level = max(1, min(int(level), MAX_LEVEL))
    label = LEVEL_LABELS[level]
    gnode = graph_nodes.get(target_nid, {"id": target_nid, "name": "", "type": "", "statement": ""})

    target_payload = {
        "id": target_nid,
        "name": gnode.get("name", ""),
        "type": gnode.get("type", ""),
        "statement": gnode.get("statement", ""),
        "level": label,
    }
    status_view = _build_node_status_view(
        target_nid=target_nid,
        subgraph_order=subgraph_order,
        node_status=node_status,
        stated_ids=stated_ids,
        graph_nodes=graph_nodes,
    )

    claim = (question["claim"] if isinstance(question, dict) else str(question)).strip()
    # Explicit prefix breakpoints: L1_1 caches (Problem + Graph); L2-L4 adds a second breakpoint after PaperSource.
    static_prefixes = [
        f"<ProblemStatement>\n{claim}\n</ProblemStatement>\n\n<GraphInformation>\n{dependency_graph_xml.strip()}\n</GraphInformation>"
    ]
    if level >= 2 and paper_text:
        static_prefixes.append(f"\n\n<PaperSource>\n{paper_text.strip()}\n</PaperSource>")

    dynamic_sections = [
        f"<TargetNode>\n{json.dumps(target_payload, indent=2, ensure_ascii=False)}\n</TargetNode>",
        f"<NodeStatus>\n{json.dumps(status_view, indent=2, ensure_ascii=False)}\n</NodeStatus>",
        f"<StudentMistakes>\n{json.dumps(mistakes, indent=2, ensure_ascii=False)}\n</StudentMistakes>",
    ]
    if earlier_versions:
        dynamic_sections.append(f"<EarlierVersions>\n{json.dumps(earlier_versions, indent=2, ensure_ascii=False)}\n</EarlierVersions>")

    args = dict(
        model_args
        or {
            "router": "openai",
            "model_id": "gpt-6.2-sol",
            "reasoning_effort": "high",
        }
    )

    if args.get("router", "").strip().lower() == "openai":
        res = prompt_model(
            system_prompt=system_prompt,
            cached_prefix=static_prefixes,
            input_prompt="\n\n" + "\n\n".join(dynamic_sections),
            **args,
        )
    else:
        res = prompt_model(
            system_prompt=system_prompt,
            input_prompt="".join(static_prefixes) + "\n\n" + "\n\n".join(dynamic_sections),
            **args,
        )
    item_text = _parse_item_xml(res["output"])
    return {
        "node": target_nid,
        "level": level,
        "label": label,
        "text": item_text,
        "model_args": args,
        "raw_output": res["output"],
        "finish_reason": res["finish_reason"],
        "usage": res["usage"],
    }


def compose_hint(items, subgraph_order):
    """Join active per-node hint items in topological order (without exposing node IDs)."""
    ordered_texts = [items[nid]["text"].strip() for nid in subgraph_order if nid in items and items[nid].get("text")]
    if not ordered_texts:
        return ""
    body = "\n\n".join(ordered_texts)
    return (
        "Here are some key insights that may help you prove the statement:\n\n"
        f"{body}\n\n"
        "If you use any intermediate claim, definition, or lemma suggested above, prove every claim rigorously in your final answer."
    )


def _node_max_level(node_type, max_level=MAX_LEVEL):
    """Cap escalation depth by node type: definitions stay at L1_1, external results at L2, internal/central up to L4."""
    nt = (node_type or "").lower()
    if "definition" in nt:
        return 1
    if nt == "external_result":
        return min(2, max_level)
    return max_level


def pick_next_target(analysis, subgraph_order, target_node_id, items, node_status=None, max_level=MAX_LEVEL):
    """Select one node to escalate after a failed round (topological order).

    Prioritizes unestablished nodes (wrongly_committed first, then other unestablished) below their
    per-type level cap (definitions <= L1_1, external results <= L2, internal/central <= L4), so
    already-established definitions cannot starve unestablished proof lemmas.
    """
    by_id = {n["id"]: n for n in (analysis.get("nodes") or []) if n.get("id")}
    prereqs = [nid for nid in subgraph_order if nid != target_node_id]

    def _level(nid):
        return items[nid]["level"] if nid in items else 0

    def _cap(nid):
        nt = by_id.get(nid, {}).get("type") or (node_status or {}).get(nid, {}).get("type", "")
        return _node_max_level(nt, max_level=max_level)

    def _is_result(nid):
        nt = (by_id.get(nid, {}).get("type") or (node_status or {}).get(nid, {}).get("type", "")).lower()
        return "definition" not in nt

    def _is_ext_def(nid):
        nt = (by_id.get(nid, {}).get("type") or (node_status or {}).get(nid, {}).get("type", "")).lower()
        return nt == "external_definition"

    unest_wrong = [
        nid for nid in prereqs
        if not by_id.get(nid, {}).get("established") and by_id.get(nid, {}).get("wrongly_committed")
    ]
    unest_any = [nid for nid in prereqs if not by_id.get(nid, {}).get("established") and not _is_ext_def(nid)]
    est_wrong = [
        nid for nid in prereqs
        if by_id.get(nid, {}).get("established") and by_id.get(nid, {}).get("wrongly_committed")
    ]

    for candidates, tag in (
        ([n for n in unest_wrong if _level(n) < _cap(n)], "not_established+wrongly_committed"),
        ([n for n in unest_any if _level(n) < _cap(n)], "not_established"),
        ([n for n in est_wrong if _level(n) < _cap(n)], "established+wrongly_committed"),
        ([n for n in unest_wrong if _is_result(n)], "not_established+wrongly_committed_at_cap"),
        ([n for n in unest_any if _is_result(n)], "not_established_at_cap"),
    ):
        if candidates:
            nid = candidates[0]
            cap = _cap(nid)
            nxt = min(_level(nid) + 1, cap)
            return nid, nxt, f"{tag} (prev L{_level(nid)} -> {LEVEL_LABELS[nxt]}, cap={LEVEL_LABELS[cap]})"

    # All prerequisite results established: target the central result itself (skip L1_1 since statement is in ProblemStatement)
    nxt = min(max(_level(target_node_id) + 1, 2), max_level)
    return target_node_id, nxt, f"all prerequisites established; escalating target_node -> {LEVEL_LABELS[nxt]}"


# ------------------------------------------------------------------ step mode (lazy propagation + per-level internal defs)


def _step_node_type(nid, node_status=None, graph_nodes=None, analysis_by_id=None):
    nt = (
        (analysis_by_id or {}).get(nid, {}).get("type")
        or (node_status or {}).get(nid, {}).get("type")
        or (graph_nodes or {}).get(nid, {}).get("type")
        or ""
    )
    return nt.lower()


def _step_is_def_auto_passed(nid, nt, items, wrong_count, n_grades):
    """Definition pass rules so L1_1-capped definitions never permanently stall the frontier.

    - external_definition: auto-passes unless wrongly_committed in >= half of graded runs AND not yet hinted.
    - internal_definition: auto-passes once it already has an L1_1 item in ``items`` (since defs cap at L1_1).
    """
    if nt == "external_definition":
        if nid in items:
            return True
        return not (n_grades > 0 and 2 * wrong_count >= n_grades)
    if nt == "internal_definition":
        return nid in items
    return False


def _init_step_passed(subgraph_order, node_status, graph_nodes=None):
    """Initial passed prefix in step mode from Round-0 baseline diagnosis."""
    passed = []
    for nid in subgraph_order:
        st = node_status.get(nid, {})
        nt = _step_node_type(nid, node_status=node_status, graph_nodes=graph_nodes)
        wrong = bool(st.get("wrongly_committed"))
        est = bool(st.get("established"))
        if nt == "external_definition":
            if wrong:
                break
            passed.append(nid)
            continue
        if est and not wrong:
            passed.append(nid)
        else:
            break
    return passed


def _node_parents_map(subgraph_order, edges):
    keep = set(subgraph_order)
    parents = {nid: [] for nid in subgraph_order}
    for frm, to, _role, _how in edges:
        if frm in keep and to in keep and frm != to:
            parents[to].append(frm)
    return parents


def _expand_internal_defs_at_depth(
    target_nid,
    candidate_route,
    node_depths,
    items,
    node_status=None,
    graph_nodes=None,
    held_counts=None,
    n_grades=1,
    parents_map=None,
    ready_nodes=None,
):
    """When targeting an unstated internal_definition, collect all ready, unstated, unheld internal_definitions at the same DAG depth."""
    target_depth = node_depths.get(target_nid, 0)
    ready = set(ready_nodes or ()) | set(items.keys())
    batch = []
    for x in candidate_route:
        nt = _step_node_type(x, node_status=node_status, graph_nodes=graph_nodes)
        if nt != "internal_definition" or x in items:
            continue
        if node_depths.get(x, 0) != target_depth:
            continue
        if held_counts is not None and held_counts.get(x, 0) >= n_grades:
            continue
        if parents_map is not None and x != target_nid:
            if not all(
                p in ready
                or _step_node_type(p, node_status=node_status, graph_nodes=graph_nodes) == "external_definition"
                for p in parents_map.get(x, ())
            ):
                continue
        batch.append(x)
    return batch or [target_nid]


def _step_initial_pending(
    subgraph_order,
    passed,
    target_node_id,
    node_status,
    node_depths,
    graph_nodes=None,
    parents_map=None,
    max_level=MAX_LEVEL,
):
    """Build Round-1 pending work for step mode: single frontier node (or all ready internal_definitions at frontier depth)."""
    depth = len(passed)
    if depth >= len(subgraph_order):
        if target_node_id:
            return {"kind": "node", "node": target_node_id, "level": min(2, max_level)}
        return {"kind": "init", "nodes": []}
    front = subgraph_order[depth]
    nt = _step_node_type(front, node_status=node_status, graph_nodes=graph_nodes)
    if nt == "internal_definition":
        held_r0 = {
            nid: (1 if node_status.get(nid, {}).get("established") and not node_status.get(nid, {}).get("wrongly_committed") else 0)
            for nid in subgraph_order[depth:]
        }
        ready_r0 = set(passed) | {nid for nid, h in held_r0.items() if h >= 1}
        batch = _expand_internal_defs_at_depth(
            front,
            subgraph_order[depth:],
            node_depths,
            items={},
            node_status=node_status,
            graph_nodes=graph_nodes,
            held_counts=held_r0,
            n_grades=1,
            parents_map=parents_map,
            ready_nodes=ready_r0,
        )
        return {"kind": "init", "nodes": batch}
    if front == target_node_id:
        return {"kind": "node", "node": target_node_id, "level": min(2, max_level)}
    return {"kind": "node", "node": front, "level": 1}


def _step_eval(subgraph_order, prev_passed, items, analyses, node_status=None, graph_nodes=None):
    """Extend the passed prefix in graph order and return the new frontier (None if whole route passed)."""
    n = len(analyses)
    by_ids = [{e["id"]: e for e in (a.get("nodes") or []) if e.get("id")} for a in analyses]
    held = {}
    wrong = {}
    for x in subgraph_order:
        held[x] = sum(
            1 for m in by_ids if m.get(x, {}).get("established") and not m.get(x, {}).get("wrongly_committed")
        )
        wrong[x] = sum(1 for m in by_ids if m.get(x, {}).get("wrongly_committed"))

    before = set(prev_passed or [])
    depth = 0
    for x in subgraph_order:
        nt = _step_node_type(x, node_status=node_status, graph_nodes=graph_nodes, analysis_by_id=by_ids[0] if by_ids else None)
        if _step_is_def_auto_passed(x, nt, items, wrong[x], n):
            depth += 1
            continue
        if x in before:
            if 2 * wrong[x] > n:
                break
        else:
            if held[x] < n:
                break
        depth += 1

    passed = subgraph_order[:depth]
    front = subgraph_order[depth] if depth < len(subgraph_order) else None
    return {
        "route": subgraph_order,
        "n": n,
        "held": held,
        "wrong": wrong,
        "depth": depth,
        "passed": passed,
        "front": front,
        "by_ids": by_ids,
    }


def _step_later_stop(by_id, later, items, node_status=None, graph_nodes=None):
    """Return the first later node where a failed run commits an error or stalls after making progress past the frontier."""
    engaged = False
    first_wrong = None
    first_unheld = None
    for x in later:
        nt = _step_node_type(x, node_status=node_status, graph_nodes=graph_nodes, analysis_by_id=by_id)
        entry = by_id.get(x, {})
        w = bool(entry.get("wrongly_committed"))
        est = bool(entry.get("established"))
        if _step_is_def_auto_passed(x, nt, items, 1 if w else 0, 1):
            continue
        if w or est or entry.get("conjectured") or entry.get("used"):
            engaged = True
        if w and first_wrong is None:
            first_wrong = x
        if (not est or w) and first_unheld is None:
            first_unheld = x
    if first_wrong is not None:
        return first_wrong
    return first_unheld if engaged else None


def _step_jump_node(
    later,
    excluded_nodes,
    windows,
    items,
    node_status=None,
    graph_nodes=None,
    jump_rounds=DEFAULT_JUMP_ROUNDS,
    jump_wrong_share=DEFAULT_JUMP_WRONG_SHARE,
):
    """Find a route node past the frontier committed wrong in >= jump_wrong_share of graded runs across the last jump_rounds rounds."""
    if jump_rounds <= 0 or len(windows) < jump_rounds:
        return None
    recent = windows[:jump_rounds]
    win_maps = [[{e["id"]: e for e in (a.get("nodes") or []) if e.get("id")} for a in gs] for gs in recent]
    order_idx = {nid: i for i, nid in enumerate(later)}
    cands = {}
    for x in later:
        if x in excluded_nodes:
            continue
        nt = _step_node_type(x, node_status=node_status, graph_nodes=graph_nodes)
        if "definition" in nt and x in items:
            continue
        shares = [(sum(1 for m in maps if m.get(x, {}).get("wrongly_committed")), len(maps)) for maps in win_maps]
        if all(b > 0 and a >= jump_wrong_share * b for a, b in shares):
            cands[x] = shares
    if not cands:
        return None
    node = min(cands, key=lambda x: (-cands[x][0][0] / cands[x][0][1], order_idx[x]))
    return node, cands[node]


def _step_change_level(nid, target_node_id, items, node_status=None, graph_nodes=None, max_level=MAX_LEVEL):
    nt = _step_node_type(nid, node_status=node_status, graph_nodes=graph_nodes)
    cap = _node_max_level(nt, max_level=max_level)
    cur = items[nid]["level"] if nid in items else 0
    if nid == target_node_id:
        nxt = min(max(cur + 1, 2), cap)
    else:
        nxt = min(cur + 1, cap)
    verb = ("rewrite" if cur == nxt else "escalate") if cur > 0 else "add"
    return verb, nxt, cap


def _step_pick_changes(
    ev,
    target_node_id,
    items,
    node_depths,
    windows,
    node_status=None,
    graph_nodes=None,
    parents_map=None,
    max_level=MAX_LEVEL,
    move_on_level=DEFAULT_MOVE_ON_LEVEL,
    jump_rounds=DEFAULT_JUMP_ROUNDS,
    jump_wrong_share=DEFAULT_JUMP_WRONG_SHARE,
):
    """Choose next-round node change(s) under step mode: frontier + majority/move-on refinements + per-level internal_def batch + jump."""
    route = ev["route"]
    n, held, wrong, depth, front, by_ids = ev["n"], ev["held"], ev["wrong"], ev["depth"], ev["front"], ev["by_ids"]
    need = n // 2 + 1
    later = route[depth + 1:]

    def _is_auto(x):
        nt = _step_node_type(x, node_status=node_status, graph_nodes=graph_nodes, analysis_by_id=by_ids[0] if by_ids else None)
        return _step_is_def_auto_passed(x, nt, items, wrong[x], n)

    maj = next((x for x in route[depth:] if not _is_auto(x) and held[x] < need), None)
    front_item = items.get(front)
    front_cap = _node_max_level(_step_node_type(front, node_status=node_status, graph_nodes=graph_nodes), max_level=max_level)
    target = front
    why = f"frontier {front}: held in {held[front]}/{n} graded run(s), {depth} node(s) passed"

    if maj is not None and maj != front:
        target = maj
        why = f"frontier {front} held in {held[front]}/{n}; next node most lack is {maj} ({held[maj]}/{n})"
    elif front_item and front_item["level"] >= min(move_on_level, front_cap):
        later_stops = [
            s for m in by_ids if (s := _step_later_stop(m, later, items, node_status=node_status, graph_nodes=graph_nodes)) is not None
        ]
        if by_ids and 2 * len(later_stops) > len(by_ids):
            stop_counts = defaultdict(int)
            for s in later_stops:
                stop_counts[s] += 1
            order_idx = {nid: i for i, nid in enumerate(later)}
            past = max(stop_counts, key=lambda x: (stop_counts[x], -order_idx[x]))
            target = next((x for x in later if not _is_auto(x) and held[x] < need), past)
            why = (
                f"frontier {front} resists at {LEVEL_LABELS[front_item['level']]} while "
                f"{len(later_stops)}/{len(by_ids)} failed run(s) reach later ({past}); moving on to {target}"
            )

    target_nt = _step_node_type(target, node_status=node_status, graph_nodes=graph_nodes)
    if target_nt == "internal_definition" and target not in items:
        ready_now = set(ev["passed"]) | {x for x, h in held.items() if h >= n}
        batch = _expand_internal_defs_at_depth(
            target,
            route[depth:],
            node_depths,
            items=items,
            node_status=node_status,
            graph_nodes=graph_nodes,
            held_counts=held,
            n_grades=n,
            parents_map=parents_map,
            ready_nodes=ready_now,
        )
        changes = [{"node": x, "level": 1} for x in batch]
        desc = ", ".join(f"{x}:L1_1" for x in batch)
        decision = f"add depth-{node_depths.get(target, 0)} internal_definition(s) [{desc}]; {why}"
    else:
        verb, lvl, cap = _step_change_level(
            target, target_node_id, items, node_status=node_status, graph_nodes=graph_nodes, max_level=max_level
        )
        changes = [{"node": target, "level": lvl}]
        decision = f"{verb} {target} to {LEVEL_LABELS[lvl]} (cap={LEVEL_LABELS[cap]}); {why}"

    jump_node_id = None
    jump = _step_jump_node(
        later,
        excluded_nodes={c["node"] for c in changes},
        windows=windows,
        items=items,
        node_status=node_status,
        graph_nodes=graph_nodes,
        jump_rounds=jump_rounds,
        jump_wrong_share=jump_wrong_share,
    )
    if jump:
        jnode, shares = jump
        jverb, jlvl, _jcap = _step_change_level(
            jnode, target_node_id, items, node_status=node_status, graph_nodes=graph_nodes, max_level=max_level
        )
        changes.append({"node": jnode, "level": jlvl})
        jump_node_id = jnode
        share_str = "/".join(f"{a} of {b}" for a, b in shares)
        decision += f"; jump: {jverb} {jnode} to {LEVEL_LABELS[jlvl]} (wrong in {share_str} across last {len(shares)} rounds)"

    pending = {"kind": "node", **changes[0]} if len(changes) == 1 else {"kind": "nodes", "changes": changes}
    return pending, changes, decision, jump_node_id


def _save_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def _empty_proof_grade():
    return {
        "verdict": "incorrect",
        "correctness": "incorrect",
        "summary": "Empty final proof output (student exhausted max_tokens during reasoning).",
        "issues": [],
        "skipped_judge": True,
    }


def _grade_reasoning_safe(
    dependency_graph_xml,
    student_reasoning,
    student_output,
    question,
    hints_given=None,
    model_args=None,
    tag="",
):
    """Run ``grade_student_reasoning`` with retry + head/tail truncation + Opus fallback on OpenAI 400 'Request blocked'."""
    cot = student_reasoning or ""
    attempts = [("full", cot, model_args), ("retry", cot, model_args)]
    if len(cot) > 520_000:
        trimmed = (
            cot[:250_000]
            + "\n\n[... middle of reasoning trace omitted due to API request block ...]\n\n"
            + cot[-250_000:]
        )
        attempts.append(("head+tail_500k", trimmed, model_args))
    attempts.append(
        (
            "opus_fallback",
            cot if len(cot) <= 520_000 else cot[:250_000] + "\n\n[... omitted ...]\n\n" + cot[-250_000:],
            {"router": "anthropic", "model_id": "claude-opus-5-5", "reasoning_effort": "high", "max_tokens": 64000},
        )
    )

    last_exc = None
    for idx, (label, trace_text, m_args) in enumerate(attempts):
        try:
            if idx > 0:
                print(f"{tag} [diag fallback {label}] retrying diagnosis...", flush=True)
            return grade_student_reasoning(
                dependency_graph_xml=dependency_graph_xml,
                student_reasoning=trace_text,
                student_output=student_output,
                question=question,
                hints_given=hints_given,
                model_args=m_args,
            )
        except Exception as exc:
            last_exc = exc
            msg = str(exc).lower()
            if "request blocked" not in msg and "400" not in msg:
                raise
            print(f"{tag} [diag {label} blocked] {type(exc).__name__}: {exc}", flush=True)
            time.sleep(3)
    raise last_exc


def _compute_node_depths(subgraph_order, edges):
    """Longest directed path length from subgraph roots for each node in ``subgraph_order``."""
    keep = set(subgraph_order)
    parents = defaultdict(list)
    for frm, to, _role, _how in edges:
        if frm in keep and to in keep and frm != to:
            parents[to].append(frm)
    depths = {}
    for nid in subgraph_order:
        ps = [depths[p] for p in parents[nid] if p in depths]
        depths[nid] = (max(ps) + 1) if ps else 0
    return depths


def _select_best_analyzed_sample(sample_analyses, subgraph_order, node_depths):
    """Deterministically pick the attempt with the furthest cleanly established node.

    Tie-break: most useful conjectured nodes (proof-subgraph nodes with ``conjectured`` and not
    ``wrongly_committed``); beyond that, break ties arbitrarily (lowest sample index).
    """
    scored = []
    for item in sample_analyses:
        by_id = {n["id"]: n for n in (item["analysis"].get("nodes") or []) if n.get("id")}
        est_clean = [
            nid
            for nid in subgraph_order
            if by_id.get(nid, {}).get("established") and not by_id.get(nid, {}).get("wrongly_committed")
        ]
        max_est_depth = max((node_depths[nid] for nid in est_clean), default=-1)
        furthest_nodes = [nid for nid in est_clean if node_depths[nid] == max_est_depth]
        useful_conj = [
            nid
            for nid in subgraph_order
            if by_id.get(nid, {}).get("conjectured") and not by_id.get(nid, {}).get("wrongly_committed")
        ]
        scored.append(
            {
                "sample": item["sample"],
                "max_est_depth": max_est_depth,
                "furthest_established_nodes": furthest_nodes,
                "useful_conjectured_count": len(useful_conj),
                "useful_conjectured_nodes": useful_conj,
                "analysis_path": item["analysis_path"],
            }
        )

    best_entry = max(
        scored,
        key=lambda x: (x["max_est_depth"], x["useful_conjectured_count"], -x["sample"]),
    )
    return {
        "best_index": best_entry["sample"],
        "rule": "(max_clean_established_depth, useful_conjectured_count, arbitrary_tie_break)",
        "node_depths": {nid: node_depths[nid] for nid in subgraph_order},
        "candidates": scored,
    }


def _load_dataset_items(dataset_dir):
    """Load per-question items from a 2-config HuggingFace JSONL dataset directory."""
    ds_dir = Path(dataset_dir)
    papers = {}
    for line in (ds_dir / "data" / "papers" / "train.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            rec = json.loads(line)
            papers[rec["paper_id"]] = rec

    items = {}
    for line in (ds_dir / "data" / "questions" / "train.jsonl").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        q = json.loads(line)
        pid = q["paper_id"]
        items[q["id"]] = {
            "question": {
                "no": q["id"],
                "id": q["id"],
                "paper": pid,
                "index": q["question_index"],
                "claim": q["question"],
            },
            "dep_graph_xml": q["dep_subgraph_xml"],
            "paper_text": (papers.get(pid) or {}).get("tex_source", ""),
            "target_node_id": q.get("target_node_id", ""),
            "n_subgraph_nodes": q.get("n_subgraph_nodes", 0),
        }
    return items


def run_node_escalation_loop(
    question_no,
    baseline_proofs_dir=None,
    baseline_analyses_dir=None,
    max_rounds=MAX_ROUNDS,
    max_level=MAX_LEVEL,
    num_samples=1,
    student_args=None,
    teacher_args=None,
    dataset_item=None,
    judge_baseline=False,
    mode=DEFAULT_MODE,
    move_on_level=DEFAULT_MOVE_ON_LEVEL,
    jump_rounds=DEFAULT_JUMP_ROUNDS,
    jump_wrong_share=DEFAULT_JUMP_WRONG_SHARE,
    baseline_dir=None,
):
    """Run the per-node L1_1 -> L4 escalation loop (``step`` or ``cut`` mode, best-of-``num_samples``) for one question."""
    if mode not in ("step", "cut"):
        raise ValueError(f"mode must be 'step' or 'cut', not {mode!r}")
    if jump_rounds < 0:
        raise ValueError(f"jump_rounds must be >= 0, not {jump_rounds}")

    k = max(1, int(num_samples))
    mode_suffix = "" if mode == "cut" else f"_{mode}"
    k_suffix = "" if k == 1 else f"_k{k}"
    base_dir = Path(__file__).resolve().parent
    if dataset_item is not None:
        question = dataset_item["question"]
        qno = str(question["no"])
        tag = f"[{question['id']} {mode}]" if k == 1 else f"[{question['id']} {mode} K={k}]"
        dep_graph_xml = dataset_item["dep_graph_xml"]
        paper_text = dataset_item["paper_text"]
        loop_folder = f"insight_loop_1_dataset{mode_suffix}{k_suffix}"
        output_dir = base_dir / "output" / loop_folder / qno
    else:
        question = fetch_question(question_no=question_no)
        qno = str(question["no"])
        tag = f"[q{qno} {question['id']} {mode}]" if k == 1 else f"[q{qno} {question['id']} {mode} K={k}]"
        dep_graph_xml = fetch_dep_graph(question)
        paper_text = fetch_paper_text(question)
        loop_folder = f"insight_loop_1{mode_suffix}{k_suffix}"
        output_dir = base_dir / "output" / loop_folder / f"q{qno}"

    graph_nodes, graph_edges = _parse_graph_index(dep_graph_xml)
    print(f"{tag} Dep graph XML ({question['paper']}): {len(dep_graph_xml)} chars | paper_txt: {len(paper_text)} chars", flush=True)

    output_dir.mkdir(parents=True, exist_ok=True)
    state_path = output_dir / "state.json"

    s_args = dict(
        student_args
        or {
            "router": "openrouter",
            "model_id": "qwen/qwen3.8-27b",
            "reasoning_effort": "max",
            "max_tokens": 256000,
            "provider": {"only": ["nebius"], "allow_fallbacks": False},
        }
    )
    t_args = dict(
        teacher_args
        or {
            "router": "openai",
            "model_id": "gpt-6.2-sol",
            "reasoning_effort": "high",
        }
    )

    diag_args = {**t_args, "prompt_cache_key": f"diag_{question['paper']}_q{qno}"}
    writer_args = {**t_args, "prompt_cache_key": f"writer_{question['paper']}_q{qno}"}
    # 1. Load (or generate) baseline student attempt
    base_proof_path = output_dir / "baseline" / "proofs" / f"proof_{qno}.json"
    if not base_proof_path.exists() and baseline_dir is not None:
        cand = Path(baseline_dir) / "proofs" / f"proof_{qno}.json"
        if cand.exists():
            base_proof_path = cand
    if not base_proof_path.exists() and baseline_proofs_dir is not None:
        cand = Path(baseline_proofs_dir) / f"proof_{qno}.json"
        if cand.exists():
            base_proof_path = cand
    if not base_proof_path.exists():
        if dataset_item is not None:
            print(f"{tag} [Baseline] Running unhinted {s_args['model_id']}...", flush=True)
            run_student(question=question, model_args=s_args, hint=None, output_path=base_proof_path)
        else:
            run_q_xml = output_dir / "baseline" / "questions.xml"
            run_q_xml.parent.mkdir(parents=True, exist_ok=True)
            q_root = ET.Element("questions")
            q_elem = ET.SubElement(
                q_root,
                "question",
                no=qno,
                id=str(question["id"]),
                paper=str(question["paper"]),
                index=str(question["index"]),
            )
            q_elem.text = question["claim"]
            ET.indent(q_root, space="  ")
            run_q_xml.write_text(ET.tostring(q_root, encoding="unicode", xml_declaration=True) + "\n", encoding="utf-8")
            queue_proof_batch(
                questions_xml_path=run_q_xml,
                output_dir=output_dir / "baseline",
                model_args=s_args,
                max_workers=1,
                num_samples=1,
            )
    base_proof = json.loads(base_proof_path.read_text(encoding="utf-8"))
    print(f"{tag} Baseline proof: {base_proof_path}", flush=True)

    # 1b. Optionally judge unhinted baseline with Opus so already-solved fresh questions stop at round 0
    if judge_baseline:
        base_grade_path = output_dir / "baseline" / "grades" / f"grade_{qno}.json"
        if not base_grade_path.exists() and baseline_dir is not None:
            cand = Path(baseline_dir) / "grades" / f"grade_{qno}.json"
            if cand.exists():
                base_grade_path = cand
        if base_grade_path.exists():
            base_grade = json.loads(base_grade_path.read_text(encoding="utf-8"))
            print(f"{tag} [Baseline] Loaded cached grade: {base_grade['verdict']} ({base_grade['correctness']})", flush=True)
        else:
            print(f"{tag} [Baseline] Judging unhinted proof with Claude Opus 5.5...", flush=True)
            judged = judge_proof(problem=question["claim"], candidate_proof=base_proof.get("output", ""))
            base_grade = {
                "no": qno,
                "id": question["id"],
                "paper": question["paper"],
                "index": question["index"],
                **judged,
            }
            _save_json(base_grade_path, base_grade)
            print(
                f"{tag} [Baseline] Verdict: {base_grade['verdict']} ({base_grade['correctness']}, issues={len(base_grade.get('issues') or [])})",
                flush=True,
            )
        if base_grade.get("correctness") == "correct":
            state = {
                "question_no": qno,
                "question_id": question["id"],
                "paper": question["paper"],
                "status": "baseline_solved",
                "baseline_verdict": base_grade["verdict"],
                "baseline_proof_path": str(base_proof_path),
                "baseline_grade_path": str(base_grade_path),
                "rounds": [],
            }
            _save_json(state_path, state)
            print(f"{tag} BASELINE SOLVED unhinted! Stopping without escalation ({state_path})", flush=True)
            return state

    # 2. Load (or run) baseline reasoning analysis
    base_analysis_path = output_dir / "baseline" / f"reasoning_analysis_{qno}.json"
    if not base_analysis_path.exists() and baseline_dir is not None:
        cand = Path(baseline_dir) / f"reasoning_analysis_{qno}.json"
        if cand.exists():
            base_analysis_path = cand
    if not base_analysis_path.exists() and baseline_analyses_dir is not None:
        cand = Path(baseline_analyses_dir) / f"q{qno}" / f"reasoning_analysis_{qno}.json"
        if cand.exists():
            base_analysis_path = cand
    if base_analysis_path.exists():
        base_analysis = json.loads(base_analysis_path.read_text(encoding="utf-8"))
        print(f"{tag} Baseline reasoning analysis: {base_analysis_path}", flush=True)
    else:
        print(f"{tag} Running baseline reasoning diagnoser ({t_args['model_id']})...", flush=True)
        base_analysis = grade_student_reasoning(
            dependency_graph_xml=dep_graph_xml,
            student_reasoning=base_proof.get("reasoning", ""),
            student_output=base_proof.get("output", ""),
            question=question,
            model_args=diag_args,
        )
        _save_json(base_analysis_path, base_analysis)
        print(f"{tag} Saved baseline reasoning analysis: {base_analysis_path}", flush=True)

    # 3. Load or initialize resumable loop state
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="utf-8"))
        saved_mode = state.get("mode", "cut")
        if saved_mode != mode:
            raise ValueError(
                f"Chain at {state_path} runs in {saved_mode!r} mode, not {mode!r}; rerun with --mode {saved_mode}"
            )
        node_depths = _compute_node_depths(state["subgraph_order"], graph_edges)
        parents_map = _node_parents_map(state["subgraph_order"], graph_edges)
        print(f"{tag} Resuming state from {state_path} (mode={saved_mode}, status={state['status']}, completed_rounds={len(state['rounds'])})", flush=True)
    else:
        raw_node_ids = [n["id"] for n in (base_analysis.get("nodes") or []) if n.get("id")]
        subgraph_order = _topological_order_nodes(raw_node_ids, graph_edges)
        node_depths = _compute_node_depths(subgraph_order, graph_edges)
        parents_map = _node_parents_map(subgraph_order, graph_edges)
        target_node_id = base_analysis.get("target_node_id") or (subgraph_order[-1] if subgraph_order else "")
        node_status = _init_node_status(base_analysis, subgraph_order)

        if mode == "step":
            initial_passed = _init_step_passed(subgraph_order, node_status, graph_nodes=graph_nodes)
            initial_pending = _step_initial_pending(
                subgraph_order,
                initial_passed,
                target_node_id,
                node_status,
                node_depths,
                graph_nodes=graph_nodes,
                parents_map=parents_map,
                max_level=max_level,
            )
        else:
            initial_passed = None
            # Round 1 pending (cut mode): all unestablished/wrongly_committed prereqs start at L1_1
            # (skip routine external_definition nodes unless wrongly_committed; add on demand if misused later)
            initial_missing = [
                nid
                for nid in subgraph_order
                if nid != target_node_id
                and (not node_status[nid]["established"] or node_status[nid]["wrongly_committed"])
                and (
                    (node_status[nid].get("type") or "").lower() != "external_definition"
                    or node_status[nid]["wrongly_committed"]
                )
            ]
            if initial_missing:
                initial_pending = {"kind": "init", "nodes": initial_missing}
            elif target_node_id:
                initial_pending = {"kind": "node", "node": target_node_id, "level": min(2, max_level)}
            else:
                initial_pending = {"kind": "init", "nodes": []}

        state = {
            "question_no": qno,
            "question_id": question["id"],
            "paper": question["paper"],
            "mode": mode,
            "move_on_level": move_on_level,
            "jump_rounds": jump_rounds,
            "jump_wrong_share": jump_wrong_share,
            "target_node_id": target_node_id,
            "max_rounds": max_rounds,
            "max_level": max_level,
            "num_samples": k,
            "status": "running",
            "subgraph_order": subgraph_order,
            "node_status": node_status,
            "items": {},
            "item_history": {},
            "pending": initial_pending,
            "rounds": [],
        }
        if mode == "step":
            state["passed"] = initial_passed
        _save_json(state_path, state)
        init_desc = (
            initial_pending.get("nodes")
            if initial_pending.get("kind") == "init"
            else [f"{initial_pending['node']}:{LEVEL_LABELS[initial_pending['level']]}"]
            if initial_pending.get("kind") == "node"
            else []
        )
        print(
            f"{tag} Initialized state (mode={mode}): {len(subgraph_order)} subgraph nodes, "
            f"{len(initial_passed) if initial_passed is not None else 0} baseline passed, R01 pending={init_desc}",
            flush=True,
        )

    # Gather analyses from baseline + any previously finished rounds (for resumable mistake history & step jump windows)
    analyses_by_round = [(0, base_analysis)]
    round_analysis_windows = []
    for rd in state["rounds"]:
        ap = rd.get("analysis_path")
        if ap and Path(ap).exists():
            analyses_by_round.append((rd["round"], json.loads(Path(ap).read_text(encoding="utf-8"))))
        aps = rd.get("analysis_paths") or ([ap] if ap else [])
        loaded_win = [json.loads(Path(p).read_text(encoding="utf-8")) for p in aps if p and Path(p).exists()]
        if loaded_win:
            round_analysis_windows.append(loaded_win)

    # 4. Run rounds 1 .. max_rounds
    while state["status"] == "running" and len(state["rounds"]) < max_rounds:
        r = len(state["rounds"]) + 1
        rdir = output_dir / f"R{r:02d}"
        rdir.mkdir(parents=True, exist_ok=True)
        hints_path = rdir / "hints.json"

        # 4a. Write new/escalated node item(s)
        if hints_path.exists():
            hint_rec = json.loads(hints_path.read_text(encoding="utf-8"))
            state["items"] = hint_rec["items"]
            for nid, it in hint_rec["items"].items():
                if nid in state["node_status"]:
                    state["node_status"][nid]["level"] = it["level"]
                    state["node_status"][nid]["level_label"] = it["label"]
                hist = state["item_history"].setdefault(nid, [])
                if not any(h["round"] == it["round"] and h["level"] == it["level"] for h in hist):
                    hist.append({"round": it["round"], "level": it["level"], "label": it["label"], "text": it["text"]})
            print(f"{tag} [R{r:02d}] Loaded cached hints: {hints_path}", flush=True)
        else:
            pend = state.get("pending") or {}
            if pend.get("kind") == "init":
                todo = [(nid, 1) for nid in pend["nodes"]]
            elif pend.get("kind") == "node":
                todo = [(pend["node"], pend["level"])]
            elif pend.get("kind") == "nodes":
                todo = [(c["node"], c["level"]) for c in pend["changes"]]
            else:
                todo = []

            items = {k: dict(v) for k, v in state["items"].items()}
            stated_ids = set(items.keys()) | {nid for nid, _ in todo}

            def _write_one(pair):
                nid, lvl = pair
                mistakes = _collect_node_mistakes(nid, analyses_by_round)
                earlier = state["item_history"].get(nid) or []
                return write_node_hint(
                    question=question,
                    dependency_graph_xml=dep_graph_xml,
                    graph_nodes=graph_nodes,
                    target_nid=nid,
                    level=lvl,
                    subgraph_order=state["subgraph_order"],
                    node_status=state["node_status"],
                    stated_ids=stated_ids - {nid},
                    mistakes=mistakes,
                    earlier_versions=earlier,
                    paper_text=paper_text if lvl >= 2 else None,
                    model_args=writer_args,
                )

            written_meta = []
            if todo:
                desc = ", ".join(f"{n}:{LEVEL_LABELS[l]}" for n, l in todo)
                print(f"{tag} [R{r:02d}] Writing node hints ({desc})...", flush=True)
                # Prime the prefix cache with the first call before fanning out remaining parallel calls.
                first_res = _write_one(todo[0])
                results = [first_res]
                if len(todo) > 1:
                    with ThreadPoolExecutor(max_workers=max(1, min(len(todo) - 1, 6))) as pool:
                        results.extend(pool.map(_write_one, todo[1:]))
                for res in results:
                    nid, lvl, lbl = res["node"], res["level"], res["label"]
                    items[nid] = {
                        "node": nid,
                        "level": lvl,
                        "label": lbl,
                        "text": res["text"],
                        "round": r,
                        "usage": res["usage"],
                    }
                    state["item_history"].setdefault(nid, []).append(
                        {"round": r, "level": lvl, "label": lbl, "text": res["text"]}
                    )
                    if nid in state["node_status"]:
                        state["node_status"][nid]["level"] = lvl
                        state["node_status"][nid]["level_label"] = lbl
                    written_meta.append({"node": nid, "level": lvl, "label": lbl})
                    u = res.get("usage") or {}
                    det = u.get("input_tokens_details") or {}
                    print(
                        f"{tag} [R{r:02d}]   wrote {nid} ({lbl}, {len(res['text'].split())}w / {len(res['text'])}ch, "
                        f"in={u.get('input_tokens')}, cached={det.get('cached_tokens')}, cw={det.get('cache_write_tokens')})",
                        flush=True,
                    )

            composed = compose_hint(items, state["subgraph_order"])
            hint_rec = {
                "round": r,
                "written": written_meta,
                "items": items,
                "hint": composed,
                "hint_chars": len(composed),
                "hint_words": len(composed.split()),
            }
            _save_json(hints_path, hint_rec)
            state["items"] = items
            _save_json(state_path, state)

        composed_hint = hint_rec["hint"]

        # 4b & 4c. Run K parallel student rollouts + Opus judges (overlapping judge with slower streams)
        def _run_and_judge_one(sample_idx):
            suffix = "" if k == 1 else f"_s{sample_idx}"
            s_lbl = "" if k == 1 else f" s{sample_idx}"
            p_path = rdir / "proofs" / f"proof_{qno}{suffix}.json"
            g_path = rdir / "grades" / f"grade_{qno}{suffix}.json"

            if p_path.exists():
                p_rec = json.loads(p_path.read_text(encoding="utf-8"))
                ans, trace = p_rec.get("output", ""), p_rec.get("reasoning", "")
                print(f"{tag} [R{r:02d}{s_lbl}] Loaded cached proof: {p_path}", flush=True)
            else:
                print(
                    f"{tag} [R{r:02d}{s_lbl}] Running {s_args['model_id']} (hint={hint_rec['hint_words']}w / {hint_rec['hint_chars']}ch)...",
                    flush=True,
                )
                ans, trace = run_student(
                    question=question,
                    model_args=s_args,
                    hint=composed_hint,
                    output_path=p_path,
                )
                p_rec = json.loads(p_path.read_text(encoding="utf-8"))
                ctok = (p_rec.get("usage") or {}).get("completion_tokens")
                print(f"{tag} [R{r:02d}{s_lbl}] Saved proof: {p_path} (comp_tok={ctok}, out={len(ans)}ch)", flush=True)

            if g_path.exists():
                g_rec = json.loads(g_path.read_text(encoding="utf-8"))
                print(f"{tag} [R{r:02d}{s_lbl}] Loaded cached grade: {g_rec['verdict']} ({g_rec['correctness']})", flush=True)
            elif not (ans or "").strip():
                judged = _empty_proof_grade()
                g_rec = {
                    "no": qno,
                    "id": question["id"],
                    "paper": question["paper"],
                    "index": question["index"],
                    "sample": sample_idx,
                    **judged,
                }
                _save_json(g_path, g_rec)
                print(f"{tag} [R{r:02d}{s_lbl}] Empty proof output -> skipped Opus judge (incorrect)", flush=True)
            else:
                print(f"{tag} [R{r:02d}{s_lbl}] Judging with Claude Opus 5.5...", flush=True)
                judged = judge_proof(problem=question["claim"], candidate_proof=ans)
                g_rec = {
                    "no": qno,
                    "id": question["id"],
                    "paper": question["paper"],
                    "index": question["index"],
                    "sample": sample_idx,
                    **judged,
                }
                _save_json(g_path, g_rec)
                n_iss = len(g_rec.get("issues") or [])
                print(f"{tag} [R{r:02d}{s_lbl}] Verdict: {g_rec['verdict']} ({g_rec['correctness']}, issues={n_iss})", flush=True)

            return {
                "sample": sample_idx,
                "proof_path": str(p_path),
                "grade_path": str(g_path),
                "answer": ans,
                "cot": trace,
                "grade": g_rec,
            }

        if k == 1:
            sample_results = [_run_and_judge_one(0)]
        else:
            with ThreadPoolExecutor(max_workers=k) as pool:
                sample_results = list(pool.map(_run_and_judge_one, range(k)))

        sample_briefs = [
            {
                "sample": s["sample"],
                "verdict": s["grade"].get("verdict"),
                "correctness": s["grade"].get("correctness"),
                "n_issues": len(s["grade"].get("issues") or []),
                "n_critical": sum(
                    1 for i in (s["grade"].get("issues") or []) if (i.get("severity") or "").lower() == "critical_error"
                ),
                "proof_path": s["proof_path"],
                "grade_path": s["grade_path"],
            }
            for s in sample_results
        ]
        accepted = [s for s in sample_results if s["grade"].get("correctness") == "correct"]

        # 4d. Stop immediately if any of the K samples solved it!
        if accepted:
            winner = accepted[0]
            round_summary = {
                "round": r,
                "written": hint_rec["written"],
                "hint_path": str(hints_path),
                "num_samples": k,
                "n_accepted": len(accepted),
                "selected_sample": winner["sample"],
                "proof_path": winner["proof_path"],
                "grade_path": winner["grade_path"],
                "samples": sample_briefs,
                "analysis_path": None,
                "verdict": winner["grade"]["verdict"],
                "correctness": winner["grade"]["correctness"],
                "next_target": None,
                "node_levels": {nid: st["level_label"] for nid, st in state["node_status"].items()},
            }
            state["rounds"].append(round_summary)
            state["pending"] = None
            state["status"] = "solved"
            _save_json(state_path, state)
            print(
                f"{tag} [R{r:02d}] SOLVED in round {r} ({len(accepted)}/{k} accepted, winner=s{winner['sample']})! State saved to {state_path}",
                flush=True,
            )
            return state

        # 4e. Otherwise diagnose all K failed samples with Sol and deterministically pick the furthest along the graph
        def _diag_path(sample_idx):
            if k == 1:
                return rdir / f"reasoning_analysis_{qno}.json"
            return rdir / "analyses" / f"reasoning_analysis_{qno}_s{sample_idx}.json"

        def _diag_one(s):
            a_path = _diag_path(s["sample"])
            s_lbl = "" if k == 1 else f" s{s['sample']}"
            if a_path.exists():
                ra = json.loads(a_path.read_text(encoding="utf-8"))
                print(f"{tag} [R{r:02d}{s_lbl}] Loaded cached reasoning analysis: {a_path}", flush=True)
            else:
                print(f"{tag} [R{r:02d}{s_lbl}] Diagnosing failed sample ({t_args['model_id']})...", flush=True)
                ra = _grade_reasoning_safe(
                    dependency_graph_xml=dep_graph_xml,
                    student_reasoning=s["cot"],
                    student_output=s["answer"],
                    question=question,
                    hints_given=composed_hint,
                    model_args=diag_args,
                    tag=f"{tag} [R{r:02d}{s_lbl}]",
                )
                _save_json(a_path, ra)
                du = ra.get("usage") or {}
                ddet = du.get("input_tokens_details") or {}
                print(
                    f"{tag} [R{r:02d}{s_lbl}] Saved reasoning analysis: {a_path} "
                    f"(in={du.get('input_tokens')}, cached={ddet.get('cached_tokens')}, cw={ddet.get('cache_write_tokens')})",
                    flush=True,
                )
            return {"sample": s["sample"], "analysis_path": str(a_path), "analysis": ra}

        if k == 1:
            diag_items = [_diag_one(sample_results[0])]
            best = sample_results[0]
            analysis_path = Path(diag_items[0]["analysis_path"])
            round_analysis = diag_items[0]["analysis"]
            selection_path = None
        else:
            uncached = [s for s in sample_results if not _diag_path(s["sample"]).exists()]
            cached_s = [s for s in sample_results if _diag_path(s["sample"]).exists()]
            diag_items = [_diag_one(s) for s in cached_s]
            if uncached:
                # On R01 with cold prefix cache, prime the cache with the first call before parallelizing the rest.
                if r == 1 and not cached_s and len(uncached) > 1:
                    diag_items.append(_diag_one(uncached[0]))
                    rem = uncached[1:]
                else:
                    rem = uncached
                if rem:
                    with ThreadPoolExecutor(max_workers=len(rem)) as pool:
                        diag_items.extend(pool.map(_diag_one, rem))
            diag_items.sort(key=lambda x: x["sample"])

            sel_rec = _select_best_analyzed_sample(diag_items, state["subgraph_order"], node_depths)
            selection_path = rdir / f"selection_{qno}.json"
            _save_json(selection_path, sel_rec)
            by_sample = {s["sample"]: s for s in sample_results}
            by_diag = {d["sample"]: d for d in diag_items}
            best = by_sample[sel_rec["best_index"]]
            best_diag = by_diag[sel_rec["best_index"]]
            analysis_path = Path(best_diag["analysis_path"])
            round_analysis = best_diag["analysis"]
            summary_str = ", ".join(
                f"s{c['sample']}(d={c['max_est_depth']},conj={c['useful_conjectured_count']})"
                for c in sel_rec["candidates"]
            )
            print(f"{tag} [R{r:02d}] Deterministic graph selection -> s{best['sample']} [{summary_str}]", flush=True)

        analyses_by_round.append((r, round_analysis))
        round_analyses_all = [d["analysis"] for d in diag_items]
        round_analysis_windows.append(round_analyses_all)
        _update_node_status_from_analysis(state["node_status"], round_analysis, round_num=r)

        passed_after = None
        frontier_after = None
        jump_after = None
        if mode == "step":
            ev = _step_eval(
                state["subgraph_order"],
                state.get("passed") or [],
                state["items"],
                round_analyses_all,
                node_status=state["node_status"],
                graph_nodes=graph_nodes,
            )
            state["passed"] = ev["passed"]
            passed_after = list(ev["passed"])
            frontier_after = ev["front"]
            if ev["front"] is not None:
                next_pending, changes, decision, jump_after = _step_pick_changes(
                    ev=ev,
                    target_node_id=state["target_node_id"],
                    items=state["items"],
                    node_depths=node_depths,
                    windows=list(reversed(round_analysis_windows)),
                    node_status=state["node_status"],
                    graph_nodes=graph_nodes,
                    parents_map=parents_map,
                    max_level=max_level,
                    move_on_level=move_on_level,
                    jump_rounds=jump_rounds,
                    jump_wrong_share=jump_wrong_share,
                )
                next_target = {
                    "changes": [{"node": c["node"], "level": c["level"], "label": LEVEL_LABELS[c["level"]]} for c in changes],
                    "node": changes[0]["node"],
                    "level": changes[0]["level"],
                    "label": LEVEL_LABELS[changes[0]["level"]],
                    "reason": decision,
                }
                print(f"{tag} [R{r:02d}] Step decision -> {decision}", flush=True)
            else:
                nxt_node, nxt_level, reason = pick_next_target(
                    analysis=round_analysis,
                    subgraph_order=state["subgraph_order"],
                    target_node_id=state["target_node_id"],
                    items=state["items"],
                    node_status=state["node_status"],
                    max_level=max_level,
                )
                next_pending = {"kind": "node", "node": nxt_node, "level": nxt_level}
                next_target = {
                    "changes": [{"node": nxt_node, "level": nxt_level, "label": LEVEL_LABELS[nxt_level]}],
                    "node": nxt_node,
                    "level": nxt_level,
                    "label": LEVEL_LABELS[nxt_level],
                    "reason": f"whole route passed; {reason}",
                }
                print(f"{tag} [R{r:02d}] Step fallback (all passed) -> {nxt_node} to {LEVEL_LABELS[nxt_level]} ({reason})", flush=True)
        else:
            nxt_node, nxt_level, reason = pick_next_target(
                analysis=round_analysis,
                subgraph_order=state["subgraph_order"],
                target_node_id=state["target_node_id"],
                items=state["items"],
                node_status=state["node_status"],
                max_level=max_level,
            )
            next_pending = {"kind": "node", "node": nxt_node, "level": nxt_level}
            next_target = {"node": nxt_node, "level": nxt_level, "label": LEVEL_LABELS[nxt_level], "reason": reason}
            print(f"{tag} [R{r:02d}] Next escalation -> {nxt_node} to {LEVEL_LABELS[nxt_level]} ({reason})", flush=True)

        round_summary = {
            "round": r,
            "written": hint_rec["written"],
            "hint_path": str(hints_path),
            "num_samples": k,
            "n_accepted": 0,
            "selected_sample": best["sample"],
            "proof_path": best["proof_path"],
            "grade_path": best["grade_path"],
            "selection_path": str(selection_path) if selection_path else None,
            "samples": sample_briefs,
            "analysis_path": str(analysis_path),
            "analysis_paths": [d["analysis_path"] for d in diag_items],
            "verdict": best["grade"]["verdict"],
            "correctness": best["grade"]["correctness"],
            "next_target": next_target,
            "node_levels": {nid: st["level_label"] for nid, st in state["node_status"].items()},
        }
        if mode == "step":
            round_summary["passed"] = passed_after
            round_summary["frontier"] = frontier_after
            if jump_after:
                round_summary["jump"] = jump_after
        state["rounds"].append(round_summary)
        state["pending"] = next_pending
        if len(state["rounds"]) >= max_rounds:
            state["status"] = "rounds_done"
        _save_json(state_path, state)

    print(f"{tag} Loop ended: status={state['status']} after {len(state['rounds'])} rounds ({state_path})", flush=True)
    return state


def main():
    parser = argparse.ArgumentParser(description="Run per-node L1_1->L4 insight escalation loop (step or cut mode).")
    parser.add_argument("questions", nargs="*", default=[], help="Question numbers (questions.xml) or question IDs (--dataset-dir)")
    parser.add_argument("--dataset-dir", default=None, help="Load questions/subgraphs/TeX from HF dataset dir (e.g. ./dataset)")
    parser.add_argument(
        "--mode",
        choices=("step", "cut"),
        default=DEFAULT_MODE,
        help="step (default): lazy frontier stepping + per-level internal_definition emit; cut: all missing prereqs in R01",
    )
    parser.add_argument(
        "--move-on-level",
        type=int,
        default=DEFAULT_MOVE_ON_LEVEL,
        help="step mode: freeze frontier at this level (or its cap) when failed runs reach later nodes (default 4)",
    )
    parser.add_argument(
        "--jump-rounds",
        type=int,
        default=DEFAULT_JUMP_ROUNDS,
        help="step mode: add a second change for a later node committed wrong in each of the last N rounds (default 2; 0 disables)",
    )
    parser.add_argument(
        "--reuse-baseline",
        action="store_true",
        help="Reuse cached baseline proof/grade/analysis from the corresponding cut-mode output folder when available",
    )
    parser.add_argument("--k", type=int, default=1, help="Parallel student samples per round (best-of-K)")
    parser.add_argument("--max-rounds", type=int, default=MAX_ROUNDS, help="Maximum escalation rounds")
    parser.add_argument("--workers", type=int, default=0, help="Max concurrent questions (0 = auto: 5 for K=1, 2 for K>1)")
    args = parser.parse_args()

    base_dir = Path(__file__).resolve().parent
    if args.dataset_dir:
        ds_items = _load_dataset_items(args.dataset_dir)
        if args.questions:
            targets = [qid for qid in args.questions]
        else:
            # Default: 1 main theorem per paper (prefer 'main' in target_node_id, else first with >=10 nodes)
            by_paper = {}
            for qid, it in ds_items.items():
                by_paper.setdefault(it["question"]["paper"], []).append((qid, it))
            targets = []
            for _pid, plist in sorted(by_paper.items()):
                pick = next((qid for qid, it in plist if "main" in it["target_node_id"].lower()), None)
                if pick is None:
                    pick = next((qid for qid, it in plist if it["n_subgraph_nodes"] >= 10), plist[0][0])
                targets.append(pick)
        max_workers = args.workers if args.workers > 0 else min(len(targets), 10 if args.k == 1 else 2)
        with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
            futs = {
                pool.submit(
                    run_node_escalation_loop,
                    qid,
                    None,
                    None,
                    args.max_rounds,
                    MAX_LEVEL,
                    args.k,
                    None,
                    None,
                    ds_items[qid],
                    True,
                    args.mode,
                    args.move_on_level,
                    args.jump_rounds,
                    DEFAULT_JUMP_WRONG_SHARE,
                    (base_dir / "output" / "insight_loop_1_dataset" / qid / "baseline") if args.reuse_baseline else None,
                ): qid
                for qid in targets
            }
            for fut in as_completed(futs):
                qid = futs[fut]
                try:
                    st = fut.result()
                    print(f"[DONE {qid} {args.mode} K={args.k}] status={st['status']} rounds={len(st['rounds'])}", flush=True)
                except Exception as exc:
                    print(f"[ERROR {qid} {args.mode} K={args.k}] {type(exc).__name__}: {exc}", flush=True)
        return

    baseline_proofs_dir = base_dir / "output" / "qwen3.8-27b-256k-50" / "proofs"
    baseline_analyses_dir = base_dir / "output" / "insight_loop"
    question_nos = [int(x) for x in args.questions] if args.questions else [32]
    max_workers = args.workers if args.workers > 0 else min(len(question_nos), 5 if args.k == 1 else 2)

    with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
        futs = {
            pool.submit(
                run_node_escalation_loop,
                qno,
                baseline_proofs_dir,
                baseline_analyses_dir,
                args.max_rounds,
                MAX_LEVEL,
                args.k,
                None,
                None,
                None,
                False,
                args.mode,
                args.move_on_level,
                args.jump_rounds,
                DEFAULT_JUMP_WRONG_SHARE,
                (base_dir / "output" / "insight_loop_1" / f"q{qno}" / "baseline") if args.reuse_baseline else None,
            ): qno
            for qno in question_nos
        }
        for fut in as_completed(futs):
            qno = futs[fut]
            try:
                st = fut.result()
                print(f"[DONE q{qno} {args.mode} K={args.k}] status={st['status']} rounds={len(st['rounds'])}", flush=True)
            except Exception as exc:
                print(f"[ERROR q{qno} {args.mode} K={args.k}] {type(exc).__name__}: {exc}", flush=True)


if __name__ == "__main__":
    main()
