"""What the windows' answers add up to (../design.md §2, §3, §6.3, §6.4). Pure Python, no model calls.

A row is one non-absent node state from one window, with positions in the text: pos and end of its quote,
first (where the student starts working on the node in that window; restating the statement is not work). An item is an off-graph claim, a too-slow
method or a stall. A confirmation decides whether a node judged wrong is a committed error (final wrong) or a
self-correction (the wrong rows are slips); a claim confirmation decides whether the final answer still relies
on a too-slow method or an off-graph wrong claim (kept).

A node is held over intervals of the text: from the end of a passage that establishes it until a wrong row
that is not a slip. Held at the end = an open interval and no committed error. END on a route: its key node
held at the end and no node of the route committed wrong. A save point is the first paragraph break in prose
after a node becomes held, before the first stop event. The cut is the latest save point before which no wrong
idea or too-slow plan about f or a later route node appears (dropped ones included).
"""
from .cot import Trace, breaks
from .rg import R
from . import params as Pm

SYMBOL = {"established": "+", "wrong": "x", "working": "~", "absent": "."}
INF = float("inf")


def rows_of(window: dict, answer: dict, where: str) -> tuple[list[dict], list[dict]]:
    """The window's node rows (non-absent) and items, with positions in the text."""
    units = {u["id"]: u for u in window["units"]}

    def at(uid, quote):
        unit = units.get(uid)
        if unit is None or not isinstance(quote, str) or not quote:
            return None
        i = unit["text"].find(quote)
        return None if i < 0 else unit["start"] + i

    rows = []
    for r in answer.get("nodes") or []:
        if r.get("state") == "absent":
            continue
        pos = at(r.get("unit_id"), r.get("quote"))
        if pos is None:
            continue
        first = at(r.get("first_unit_id"), r.get("first_quote"))
        rows.append({"node": r["node_id"], "state": r["state"], "pos": pos, "end": pos + len(r["quote"]),
                     "first": pos if first is None else min(first, pos), "where": where, "quote": r["quote"],
                     "claim": r.get("solver_claim"), "slip": False})
    items = []
    for key in ("off_graph", "too_slow", "stalls"):
        for x in answer.get(key) or []:
            pos = at(x.get("unit_id"), x.get("quote"))
            if pos is None:
                continue
            item = {"type": key, "pos": pos, "end": pos + len(x["quote"]), "where": where, "quote": x["quote"]}
            if key == "off_graph":
                item.update(claim=x.get("claim"), wrong=bool(x.get("wrong")))
            elif key == "too_slow":
                item.update(node=x.get("node_id"), claim=x.get("method"))
            else:
                item.update(kind=x.get("kind"))
            items.append(item)
    return rows, items


def context(trace: Trace, pos: int, end: int) -> str:
    return trace.text[max(0, pos - Pm.CONTEXT_BEFORE): end + Pm.CONTEXT_AFTER]


def trail(trace: Trace, rows: list[dict], nid: str) -> list[dict]:
    """The node's rows in time order, each with the student's text around its quote."""
    return [dict(r, context=context(trace, r["pos"], r["end"])) for r in rows if r["node"] == nid]


def item_key(item: dict) -> str:
    return f"{item['where']}:{item['type']}:{item['pos']}"


def mark_slips(rows: list[dict], nid: str, confirmation: dict, later: bool) -> None:
    """Apply a confirmation to the node's wrong rows: all of them are slips when the node's final version is
    not wrong; the listed ones when it is. later: every wrong row of the node after the confirmation is a
    slip too (early-stop reading: the node is cleared once)."""
    listed = {s.get("where") for s in confirmation.get("slips") or []}
    for r in rows:
        if r["node"] == nid and r["state"] == "wrong":
            if confirmation.get("final") != "wrong" or r["where"] in listed:
                r["slip"] = True
    if later and confirmation.get("final") != "wrong":
        confirmation["cleared"] = True


def node_table(graph: dict, rows: list[dict], windows: list[dict], confirmations: dict, start: int = 0) -> dict:
    """{node: {trajectory, final, held, intervals, first_work, first_wrong, committed, committed_at, claims}}.
    rows in time order; a row of a cleared node (confirmed not committed) that is wrong counts as a slip."""
    order = [n["id"] for n in graph["nodes"]]
    table = {}
    for nid in order:
        mine = [r for r in rows if r["node"] == nid]
        conf = confirmations.get(nid) or {}
        for r in mine:
            if r["state"] == "wrong" and conf.get("cleared"):
                r["slip"] = True
        intervals, open_at, final = [], None, "absent"
        for r in mine:
            state = "working" if (r["state"] == "wrong" and r["slip"]) else r["state"]
            if state == "established" and open_at is None:
                open_at = r["end"]
            elif state == "wrong":
                if open_at is not None:
                    intervals.append([open_at, r["pos"]])
                    open_at = None
            final = state
        committed = conf.get("final") == "wrong"
        committed_at = None
        if committed:
            standing = [r["pos"] for r in mine if r["state"] == "wrong" and not r["slip"]]
            committed_at = max(start, min(standing)) if standing else conf.get("pos")
            final = "wrong"
            if open_at is not None:     # established again after the standing wrong passage: not held at the end
                if committed_at is not None and committed_at > open_at:
                    intervals.append([open_at, committed_at])
                open_at = None
        if open_at is not None:
            intervals.append([open_at, None])
        by_window = {}
        for r in mine:
            by_window[r["where"]] = r["state"] if not (r["state"] == "wrong" and r["slip"]) else "working"
        table[nid] = {
            "trajectory": "".join(SYMBOL[by_window.get(w["where"], "absent")] for w in windows),
            "final": final, "held": bool(intervals and intervals[-1][1] is None) and not committed,
            "intervals": intervals,
            "first_work": min((r["first"] for r in mine), default=None),
            "first_wrong": min((r["pos"] for r in mine if r["state"] == "wrong"), default=None),
            "committed": committed, "committed_at": committed_at,
            "claims": [{k: r[k] for k in ("where", "pos", "quote", "claim", "slip")} for r in mine if r["state"] == "wrong"],
        }
    return table


def held_at(table: dict, pos: int) -> set[str]:
    """The nodes held at a position: inside one of their held intervals."""
    return {nid for nid, e in table.items()
            if any(a <= pos and (b is None or pos < b) for a, b in e["intervals"])}


def requires(graph: dict, nid: str, f: str, _memo=None) -> bool:
    """Whether nid cannot be derived without f: every route of nid contains f or a node that requires f."""
    memo = {} if _memo is None else _memo
    if (nid, f) in memo:
        return memo[(nid, f)]
    memo[(nid, f)] = False
    node = next((n for n in graph["nodes"] if n["id"] == nid), None)
    routes = [r for r in (node or {}).get("routes") or [] if isinstance(r, list)]
    out = bool(routes) and all(r and any(x == f or requires(graph, x, f, memo) for x in r) for r in routes)
    memo[(nid, f)] = out
    return out


def end_routes(graph: dict) -> list[dict]:
    """[{route (from 1), nodes, keys}] of END."""
    routes = (graph.get("end") or {}).get("routes") or []
    return [{"route": i, "nodes": list(r), "keys": keys}
            for i, (r, keys) in enumerate(zip(routes, R.end_key_routes(graph)), 1)]


def best_route(graph: dict, held: set[str]) -> dict | None:
    """The END route where the held nodes are most; ties: the shorter route, then the earlier one."""
    routes = end_routes(graph)
    if not routes:
        return None
    return max(routes, key=lambda e: (len(held & set(e["nodes"])), -len(e["nodes"]), -e["route"]))


def frontier(graph: dict, route: dict | None, held: set[str]) -> str | None:
    """The first node of the route, in graph order, that is not held."""
    if route is None:
        return None
    members = set(route["nodes"])
    return next((n["id"] for n in graph["nodes"] if n["id"] in members and n["id"] not in held), None)


def passes(graph: dict, table: dict, f: str, held: set[str] | None = None) -> bool:
    """f is passed (§3): f itself is held and has no committed error (strict, user decision 2026-12-04). Until
    then a held node that cannot be derived without f counted too; in the pilot that moved x on while f stayed
    unheld (2024/K: N8 held, N4 not). `graph` is kept for the callers."""
    held = {nid for nid, e in table.items() if e["held"]} if held is None else held
    return f in held and not table.get(f, {}).get("committed")


def next_step(graph: dict, table: dict, pos: int) -> tuple[str | None, str | None]:
    """(node, anchor): where an off-graph error is attributed (user decision 2026-12-04: find the node the
    student held most recently, then give it the next step). The anchor is the node, among those held at pos,
    whose held interval began last. The node is the next step after it: a node on an END route, not held at
    pos, with the anchor in one of its routes; one the student can derive now (one of its routes held entirely)
    comes first, then graph order. An anchor with no such node gives way to the one held before it. With
    nothing held, or no anchor with a next step, the frontier of the best route at pos (the rule before)."""
    starts = {}
    for nid, e in table.items():
        for a, b in e["intervals"]:
            if a <= pos and (b is None or pos < b):
                starts[nid] = a
    held = set(starts)
    order = {n["id"]: i for i, n in enumerate(graph["nodes"])}
    on_routes = {x for e in end_routes(graph) for x in e["nodes"]}
    for h in sorted(starts, key=lambda n: (-starts[n], -order.get(n, -1))):
        kids = []
        for n in graph["nodes"]:
            if n["id"] in held or n["id"] not in on_routes:
                continue
            routes = [r for r in n.get("routes") or [] if isinstance(r, list)]
            if any(h in r for r in routes):
                ready = any(all(x in held for x in r) for r in routes)
                kids.append((not ready, order[n["id"]], n["id"]))
        if kids:
            return min(kids)[2], h
    return frontier(graph, best_route(graph, held), held), None


def save_points(trace: Trace, graph: dict, table: dict, stop: int | None) -> list[dict]:
    """[{pos, nodes, held}]: for each node that becomes held, the first allowed break after that point (and
    while it is still held), before the first stop event. Several nodes may share one save point."""
    limit = len(trace.text) if stop is None else stop
    found = {}
    for nid, e in table.items():
        for a, b in e["intervals"]:
            end = limit if b is None else min(limit, b)
            spots = breaks(trace, a, end - 1) if end > a else []
            if spots:
                found.setdefault(spots[0], []).append(nid)
    order = {n["id"]: i for i, n in enumerate(graph["nodes"])}
    return [{"pos": p, "nodes": sorted(found[p], key=order.get),
             "held": sorted(held_at(table, p), key=order.get)} for p in sorted(found)]


def cut_of(graph: dict, table: dict, items: list[dict], points: list[dict]) -> dict:
    """The latest save point before which no wrong idea or too-slow plan about f or a later node of the route
    appears, dropped ones included (§6.4); off-graph wrong claims count as wrong ideas about f. The start of
    the reasoning (pos 0, nothing held) when none qualifies."""
    best = {"pos": 0, "held": [], "route": None, "frontier": None, "progress": 0}
    route0 = best_route(graph, set())
    if route0:
        best.update(route=route0["route"], frontier=frontier(graph, route0, set()))
    for sp in points:
        held = set(sp["held"])
        route = best_route(graph, held)
        pending = [n for n in (route["nodes"] if route else []) if n not in held]
        wrong_before = any((table[n]["first_wrong"] if table[n]["first_wrong"] is not None else INF) < sp["pos"]
                           for n in pending if n in table)
        slow_before = any(it["type"] == "too_slow" and it["pos"] < sp["pos"]
                          and (it.get("node") is None or it.get("node") in pending) for it in items)
        offg_before = any(it["type"] == "off_graph" and it.get("wrong") and it["pos"] < sp["pos"] for it in items)
        if not (wrong_before or slow_before or offg_before):
            best = {"pos": sp["pos"], "held": sp["held"], "route": route["route"] if route else None,
                    "frontier": frontier(graph, route, held), "progress": len(held & set(route["nodes"])) if route else 0}
    return best


def pre_work_point(trace: Trace, rows: list[dict], items: list[dict], start: int = 0) -> int:
    """Where to insert when nothing is held (design §3, user decision 2026-12-03): the last allowed break
    before the student's first work on any node, first wrong idea, too-slow plan, off-graph wrong claim or
    stall, so that the insertion follows the student's own reading of the statement. `start` when there is
    no such break (or nothing was found)."""
    firsts = [r["first"] for r in rows if r["state"] != "absent" and r["first"] >= start]
    firsts += [r["pos"] for r in rows if r["state"] == "wrong" and r["pos"] >= start]
    firsts += [it["pos"] for it in items if it["pos"] >= start and
               (it["type"] in ("too_slow", "stalls") or (it["type"] == "off_graph" and it.get("wrong")))]
    if not firsts:
        return start
    spots = breaks(trace, start, min(firsts))
    return spots[-1] if spots else start


def summarize(trace: Trace, graph: dict, rows: list[dict], items: list[dict], windows: list[dict],
              confirmations: dict, claims: dict, local: list[dict], start: int = 0,
              inserted_count_toward_end: bool | None = None, limit_at_stop: bool = True) -> dict:
    """Node states, END, the best route and its frontier, the stop events, the save points and the cut.
    limit_at_stop: save points only before the first stop event (an accepted trace, read whole, is labeled
    throughout)."""
    if inserted_count_toward_end is None:
        inserted_count_toward_end = Pm.INSERTED_COUNT_TOWARD_END
    table = node_table(graph, rows, windows, confirmations, start)
    held = {nid for nid, e in table.items() if e["held"]}
    inserted = {i.node for i in trace.inserts if i.node}
    held_for_end = held if inserted_count_toward_end else held - inserted
    committed = {nid for nid, e in table.items() if e["committed"]}
    ends = []
    for e in end_routes(graph):
        bad = [x for x in e["nodes"] if x in committed]
        ends.append(dict(e, reached=set(e["keys"]) <= held_for_end and not bad,
                         derived=set(e["nodes"]) <= held_for_end, wrong=bad))
    route = best_route(graph, held)
    f = frontier(graph, route, held)

    d_events = [{"kind": "node_wrong", "node": nid, "pos": e["committed_at"],
                 "where": (confirmations.get(nid) or {}).get("trigger"),
                 "claim": next((c["claim"] for c in e["claims"] if not c["slip"]), None)}
                for nid, e in table.items() if e["committed"] and e["committed_at"] is not None]
    for it in items:
        c = claims.get(item_key(it))
        if c and c.get("verdict") == "kept":
            anchor = None
            if it["type"] == "off_graph":
                # the next step after the node held last: at the save point a continuation starts from (where the
                # engine inserts, so the K continuations of a step vote for one node), else before the claim
                node, anchor = next_step(graph, table, start if start > 0 else it["pos"])
            else:                               # a too-slow method that names no node: the frontier at that point
                at = held_at(table, it["pos"])
                node = it.get("node") or frontier(graph, best_route(graph, at), at)
            d_events.append({"kind": "too_slow" if it["type"] == "too_slow" else "off_graph", "node": node,
                             "anchor": anchor, "pos": max(start, it["pos"]), "where": it["where"],
                             "claim": it.get("claim"), "quote": it.get("quote")})
    s_events = [dict(e) for e in local] + [
        {"kind": it["kind"], "pos": it["pos"], "where": it["where"], "detail": it["quote"]}
        for it in items if it["type"] == "stalls" and it["pos"] >= start]
    events = sorted([dict(e, type="D") for e in d_events] + [dict(e, type="S") for e in s_events], key=lambda e: e["pos"])
    first_stop = events[0] if events else None

    points = save_points(trace, graph, table, first_stop["pos"] if (first_stop and limit_at_stop) else None)
    cut = cut_of(graph, table, items, points)
    return {"nodes": table, "held": sorted(held, key=_order(graph)), "committed": sorted(committed, key=_order(graph)),
            "end_routes": ends, "reached_end": any(e["reached"] for e in ends),
            "route": route["route"] if route else None, "frontier": f,
            "progress": len(held & set(route["nodes"])) if route else 0,
            "events": events, "first_stop": first_stop,
            "save_points": points, "last_save_point": points[-1] if points else None, "cut": cut,
            "pre_work": pre_work_point(trace, rows, items, start)}


def _order(graph):
    order = {n["id"]: i for i, n in enumerate(graph["nodes"])}
    return lambda x: order.get(x, len(order))


def classify(summary: dict, accepted, tripped: list[str], slow: bool = False) -> str:
    """The diagnosis class: END+AC, END+fail/hazard:H, END+fail/slow (the speed probe found a slow step),
    END+fail/other, noEND+AC (flagged), noEND+fail/D:<kind>:<node>, noEND+fail/S:<kind>, noEND+fail/none."""
    if summary["reached_end"]:
        if accepted:
            return "END+AC"
        if tripped:
            return f"END+fail/hazard:{','.join(tripped)}"
        return "END+fail/slow" if slow else "END+fail/other"
    if accepted:
        return "noEND+AC"
    stop = summary["first_stop"]
    if stop and stop["type"] == "D":
        return f"noEND+fail/D:{stop['kind']}:{stop.get('node')}"
    if stop:
        return f"noEND+fail/S:{stop['kind']}"
    return "noEND+fail/none"
