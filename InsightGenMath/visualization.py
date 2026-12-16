import html
import math
import re
from pathlib import Path

from bokeh.embed import file_html
from bokeh.models import ColumnDataSource, CustomJS, HoverTool, Label, LabelSet
from bokeh.plotting import figure
from bokeh.resources import INLINE


def _tag(text, name):
    m = re.search(rf"<{name}>(.*?)</{name}>", text, re.S | re.I)
    return m.group(1).strip() if m else ""


def _tags(text, name):
    return [m.strip() for m in re.findall(rf"<{name}>(.*?)</{name}>", text, re.S | re.I)]


def _parse_dep_graph(xml_text, include_definitions=True):
    ext_defs = [html.unescape(x) for x in _tags(_tag(xml_text, "ext_definitions"), "def")]
    ext_results = [html.unescape(x) for x in _tags(_tag(xml_text, "ext_results"), "result")]
    int_defs = [html.unescape(x) for x in _tags(_tag(xml_text, "int_definitions"), "def")]
    central = [html.unescape(x) for x in _tags(_tag(xml_text, "central_results"), "result")]
    graph_block = _tag(xml_text, "dependency_graph") or xml_text

    nodes = {}
    for block in _tags(_tag(graph_block, "nodes") or graph_block, "node"):
        nid = html.unescape(_tag(block, "id"))
        if not nid:
            continue
        nodes[nid] = {
            "id": nid,
            "type": html.unescape(_tag(block, "type")) or "internal_result",
            "name": html.unescape(_tag(block, "name")) or nid,
            "statement": html.unescape(_tag(block, "statement")),
            "source": html.unescape(_tag(block, "source")),
        }

    edges = []
    for block in _tags(_tag(graph_block, "edges") or graph_block, "edge"):
        src, dst = html.unescape(_tag(block, "from")), html.unescape(_tag(block, "to"))
        if not src or not dst:
            continue
        for nid in (src, dst):
            if nid not in nodes:
                nodes[nid] = {"id": nid, "type": "external_result", "name": nid, "statement": "", "source": ""}
        edges.append({
            "from": src,
            "to": dst,
            "role": html.unescape(_tag(block, "role")).lower(),
            "how": html.unescape(_tag(block, "how")),
        })

    if not include_definitions:
        nodes = {nid: n for nid, n in nodes.items() if "definition" not in n["type"].lower()}
        edges = [e for e in edges if e["from"] in nodes and e["to"] in nodes]

    # Separate connected proof DAG from isolated background nodes
    in_edges = {nid: [] for nid in nodes}
    out_edges = {nid: [] for nid in nodes}
    for e in edges:
        in_edges[e["to"]].append(e["from"])
        out_edges[e["from"]].append(e["to"])

    conn = [nid for nid in nodes if in_edges[nid] or out_edges[nid]]
    isolated = [nid for nid in nodes if not in_edges[nid] and not out_edges[nid]]

    # 1. Longest-path layers, then pull nodes down close to their earliest child
    layers = {nid: 0 for nid in conn}
    for _ in range(len(conn)):
        changed = False
        for e in edges:
            if layers[e["to"]] <= layers[e["from"]]:
                layers[e["to"]] = layers[e["from"]] + 1
                changed = True
        if not changed:
            break
    for _ in range(len(conn)):
        changed = False
        for nid in conn:
            if out_edges[nid]:
                target = min(layers[c] for c in out_edges[nid]) - 1
                if target > layers[nid]:
                    layers[nid] = target
                    changed = True
        if not changed:
            break

    rows = []
    for nid, lv in layers.items():
        while len(rows) <= lv:
            rows.append([])
        rows[lv].append(nid)

    # 2. Bidirectional barycenter sweeps to reduce crossings
    order = {nid: float(idx) for row in rows for idx, nid in enumerate(row)}
    for _ in range(8):
        for lv in range(1, len(rows)):
            rows[lv].sort(
                key=lambda nid: (
                    sum(order[p] for p in in_edges[nid]) / len(in_edges[nid])
                    if in_edges[nid]
                    else order[nid]
                )
            )
            for idx, nid in enumerate(rows[lv]):
                order[nid] = float(idx)
        for lv in range(len(rows) - 2, -1, -1):
            rows[lv].sort(
                key=lambda nid: (
                    sum(order[c] for c in out_edges[nid]) / len(out_edges[nid])
                    if out_edges[nid]
                    else order[nid]
                )
            )
            for idx, nid in enumerate(rows[lv]):
                order[nid] = float(idx)

    # 3. Assign well-spaced x-coordinates aligned with neighbor medians
    dx, dy = 2.5, 3.0
    xs = {}
    for row in rows:
        off = (len(row) - 1) / 2.0
        for idx, nid in enumerate(row):
            xs[nid] = (idx - off) * dx

    for _ in range(16):
        for row in rows:
            desired = []
            for nid in row:
                nbrs = in_edges[nid] + out_edges[nid]
                target = sum(xs[u] for u in nbrs) / len(nbrs) if nbrs else xs[nid]
                desired.append(0.55 * xs[nid] + 0.45 * target)
            # Enforce minimum horizontal spacing while keeping row centered
            for i in range(1, len(desired)):
                if desired[i] < desired[i - 1] + dx:
                    desired[i] = desired[i - 1] + dx
            for i in range(len(desired) - 2, -1, -1):
                if desired[i] > desired[i + 1] - dx:
                    desired[i] = desired[i + 1] - dx
            if desired:
                shift = sum(xs[nid] for nid in row) / len(row) - sum(desired) / len(desired)
                for nid, val in zip(row, desired):
                    xs[nid] = val + shift * 0.2

    if xs:
        mid_x = (min(xs.values()) + max(xs.values())) / 2.0
        for nid in xs:
            xs[nid] -= mid_x

    for lv, row in enumerate(rows):
        for nid in row:
            nodes[nid]["x"] = float(xs[nid])
            nodes[nid]["y"] = float(-lv * dy)

    # Place isolated background nodes in a neat separate row at the bottom
    iso_y = float(-(len(rows) + 0.7) * dy) if rows else 0.0
    if isolated:
        off = (len(isolated) - 1) / 2.0
        for idx, nid in enumerate(isolated):
            nodes[nid]["x"] = float((idx - off) * dx)
            nodes[nid]["y"] = iso_y

    if not ext_results:
        ext_results = [
            f"{n['name']}: {n['statement']}" if n["statement"] else n["name"]
            for n in nodes.values()
            if n["type"] == "external_result"
        ]

    return {
        "nodes": list(nodes.values()),
        "edges": edges,
        "ext_definitions": ext_defs,
        "ext_results": ext_results,
        "int_definitions": int_defs,
        "central_results": central,
        "isolated_y": iso_y if isolated else None,
    }


def _curve_edge(a, b, all_nodes, radius, fan_offset=0.0):
    """Build a smooth quadratic Bezier edge that avoids intermediate circles and ends cleanly at the rim."""
    ax, ay = a["x"], a["y"]
    bx, by = b["x"], b["y"]
    dx, dy = bx - ax, by - ay
    dist = math.hypot(dx, dy) or 1.0
    nx, ny = -dy / dist, dx / dist  # unit normal

    # Candidate lateral bows: prefer smallest bow that clears all other circles
    mx, my = (ax + bx) / 2.0, (ay + by) / 2.0
    others = [
        (n["x"], n["y"])
        for n in all_nodes
        if n["id"] not in (a["id"], b["id"])
        and min(ay, by) - radius <= n["y"] <= max(ay, by) + radius
    ]

    def sample(bend):
        cx, cy = mx + nx * bend, my + ny * bend
        pts = []
        steps = 24
        for i in range(steps + 1):
            t = i / steps
            u = 1.0 - t
            px = u * u * ax + 2 * u * t * cx + t * t * bx
            py = u * u * ay + 2 * u * t * cy + t * t * by
            pts.append((px, py))
        return pts

    def min_clearance(pts):
        if not others:
            return 999.0
        best = 999.0
        for px, py in pts[2:-2]:
            for ox, oy in others:
                d = math.hypot(px - ox, py - oy)
                if d < best:
                    best = d
        return best

    clear_thresh = radius * 1.85
    base_bends = [fan_offset] if abs(fan_offset) > 1e-6 else [0.0]
    for mag in (0.9, 1.7, 2.6, 3.6, 4.8, 6.2):
        base_bends.extend([fan_offset + mag, fan_offset - mag])

    chosen = sample(base_bends[0])
    best_clear = min_clearance(chosen)
    if best_clear < clear_thresh:
        for bend in base_bends[1:]:
            pts = sample(bend)
            clr = min_clearance(pts)
            if clr > best_clear:
                best_clear = clr
                chosen = pts
            if clr >= clear_thresh:
                break

    # Trim start at circle a's rim and end at circle b's rim (leaving room for arrowhead)
    ah_len, ah_half_w = 0.32, 0.15
    start_idx = 0
    while start_idx < len(chosen) - 2 and math.hypot(chosen[start_idx][0] - ax, chosen[start_idx][1] - ay) < radius:
        start_idx += 1
    # Interpolate exact rim exit point on circle a
    if start_idx > 0:
        p0, p1 = chosen[start_idx - 1], chosen[start_idx]
        d0 = math.hypot(p0[0] - ax, p0[1] - ay)
        d1 = math.hypot(p1[0] - ax, p1[1] - ay)
        frac = (radius - d0) / max(d1 - d0, 1e-9)
        start_pt = (p0[0] + frac * (p1[0] - p0[0]), p0[1] + frac * (p1[1] - p0[1]))
    else:
        start_pt = chosen[0]

    end_idx = len(chosen) - 1
    while end_idx > start_idx + 1 and math.hypot(chosen[end_idx][0] - bx, chosen[end_idx][1] - by) < radius:
        end_idx -= 1
    if end_idx < len(chosen) - 1:
        p0, p1 = chosen[end_idx], chosen[end_idx + 1]
        d0 = math.hypot(p0[0] - bx, p0[1] - by)
        d1 = math.hypot(p1[0] - bx, p1[1] - by)
        frac = (d0 - radius) / max(d0 - d1, 1e-9)
        tip = (p0[0] + frac * (p1[0] - p0[0]), p0[1] + frac * (p1[1] - p0[1]))
    else:
        tip = chosen[-1]

    # Tangent at tip pointing into circle b
    prev_pt = chosen[max(start_idx, end_idx - 1)]
    tdx, tdy = tip[0] - prev_pt[0], tip[1] - prev_pt[1]
    tlen = math.hypot(tdx, tdy) or 1.0
    tx, ty = tdx / tlen, tdy / tlen
    base = (tip[0] - tx * ah_len, tip[1] - ty * ah_len)
    left = (base[0] - ty * ah_half_w, base[1] + tx * ah_half_w)
    right = (base[0] + ty * ah_half_w, base[1] - tx * ah_half_w)

    # Trim polyline to stop at arrowhead base
    line_pts = [start_pt]
    for pt in chosen[start_idx : end_idx + 1]:
        if math.hypot(pt[0] - bx, pt[1] - by) > radius + ah_len * 0.85:
            line_pts.append(pt)
    line_pts.append(base)

    xs_line = [p[0] for p in line_pts]
    ys_line = [p[1] for p in line_pts]
    ax_tri = [tip[0], left[0], right[0]]
    ay_tri = [tip[1], left[1], right[1]]
    return xs_line, ys_line, ax_tri, ay_tri


def _render_dep_graph(data, out_html, title_prefix):
    radius = 0.65
    colors = {
        "central_result": ("#fde68a", "#d97706"),
        "internal_result": ("#bfdbfe", "#2563eb"),
        "external_result": ("#e2e8f0", "#64748b"),
        "internal_definition": ("#bbf7d0", "#16a34a"),
        "external_definition": ("#e9d5ff", "#9333ea"),
    }
    by_id = {n["id"]: n for n in data["nodes"]}
    uses_map = {n["id"]: [] for n in data["nodes"]}
    used_in_map = {n["id"]: [] for n in data["nodes"]}
    for e in data["edges"]:
        uses_map[e["to"]].append(f"{e['from']} ({by_id[e['from']]['name']})")
        used_in_map[e["from"]].append(f"{e['to']} ({by_id[e['to']]['name']})")

    node_source = ColumnDataSource(
        dict(
            x=[n["x"] for n in data["nodes"]],
            y=[n["y"] for n in data["nodes"]],
            id=[n["id"] for n in data["nodes"]],
            name=[n["name"] for n in data["nodes"]],
            type=[n["type"] for n in data["nodes"]],
            source=[n["source"] for n in data["nodes"]],
            statement=[n["statement"] for n in data["nodes"]],
            uses=[", ".join(uses_map[n["id"]]) or "None" for n in data["nodes"]],
            used_in=[", ".join(used_in_map[n["id"]]) or "None" for n in data["nodes"]],
            color=[colors.get(n["type"], colors["internal_result"])[0] for n in data["nodes"]],
            border=[colors.get(n["type"], colors["internal_result"])[1] for n in data["nodes"]],
            alpha=[1.0 for _ in data["nodes"]],
        )
    )

    # Slight fan offset for edges sharing the same source or target
    in_groups = {}
    for idx, e in enumerate(data["edges"]):
        in_groups.setdefault(e["to"], []).append(idx)
    fan_by_idx = {}
    for idxs in in_groups.values():
        k = len(idxs)
        for pos, idx in enumerate(idxs):
            fan_by_idx[idx] = (pos - (k - 1) / 2.0) * 0.22 if k > 1 else 0.0

    edge_xs, edge_ys, tri_xs, tri_ys = [], [], [], []
    edge_from, edge_to, edge_how = [], [], []
    for idx, e in enumerate(data["edges"]):
        lx, ly, tx, ty = _curve_edge(by_id[e["from"]], by_id[e["to"]], data["nodes"], radius, fan_by_idx[idx])
        edge_xs.append(lx)
        edge_ys.append(ly)
        tri_xs.append(tx)
        tri_ys.append(ty)
        edge_from.append(e["from"])
        edge_to.append(e["to"])
        edge_how.append(e["how"])

    edge_source = ColumnDataSource(
        dict(
            xs=edge_xs,
            ys=edge_ys,
            tx=tri_xs,
            ty=tri_ys,
            src=edge_from,
            dst=edge_to,
            how=edge_how,
            color=["#94a3b8" for _ in edge_xs],
            alpha=[0.55 for _ in edge_xs],
            width=[1.4 for _ in edge_xs],
        )
    )

    p = figure(
        title=f"{title_prefix} ({len(data['nodes'])} nodes, {len(data['edges'])} edges) · Click a node to highlight",
        sizing_mode="stretch_both",
        min_height=700,
        match_aspect=True,
        tools="pan,wheel_zoom,box_zoom,tap,reset,save",
        active_scroll="wheel_zoom",
        background_fill_color="#f8fafc",
    )
    p.axis.visible = False
    p.grid.visible = False
    p.outline_line_color = None

    p.multi_line(
        xs="xs",
        ys="ys",
        source=edge_source,
        line_color="color",
        line_alpha="alpha",
        line_width="width",
    )
    p.patches(
        xs="tx",
        ys="ty",
        source=edge_source,
        fill_color="color",
        fill_alpha="alpha",
        line_color=None,
    )

    nodes_renderer = p.circle(
        "x",
        "y",
        radius=radius,
        source=node_source,
        fill_color="color",
        line_color="border",
        line_width=2,
        fill_alpha="alpha",
        line_alpha="alpha",
        legend_field="type",
        nonselection_fill_alpha=0.25,
        nonselection_line_alpha=0.25,
    )
    p.add_layout(
        LabelSet(
            x="x",
            y="y",
            text="id",
            source=node_source,
            text_align="center",
            text_baseline="middle",
            text_font_size="7.5pt",
            text_font_style="bold",
            text_color="#0f172a",
        )
    )

    if data.get("isolated_y") is not None:
        iso_nodes = [n for n in data["nodes"] if abs(n["y"] - data["isolated_y"]) < 1e-6]
        if iso_nodes:
            left_x = min(n["x"] for n in iso_nodes) - 0.5
            p.add_layout(
                Label(
                    x=left_x,
                    y=data["isolated_y"] + 1.05,
                    text="Background / uncited in proofs (no dependency edges):",
                    text_font_size="9pt",
                    text_font_style="italic",
                    text_color="#64748b",
                )
            )

    # Click a node to highlight its direct incoming (blue) and outgoing (amber) edges
    node_source.selected.js_on_change(
        "indices",
        CustomJS(
            args=dict(ns=node_source, es=edge_source),
            code="""
            const sel = ns.selected.indices;
            const n = ns.data.id.length;
            const m = es.data.src.length;
            if (!sel.length) {
              ns.data.alpha = Array(n).fill(1.0);
              es.data.color = Array(m).fill("#94a3b8");
              es.data.alpha = Array(m).fill(0.55);
              es.data.width = Array(m).fill(1.4);
            } else {
              const chosen = ns.data.id[sel[0]];
              const active = new Set([chosen]);
              const colors = [], alphas = [], widths = [];
              for (let i = 0; i < m; i++) {
                if (es.data.dst[i] === chosen) {
                  active.add(es.data.src[i]);
                  colors.push("#2563eb"); alphas.push(0.95); widths.push(2.6);
                } else if (es.data.src[i] === chosen) {
                  active.add(es.data.dst[i]);
                  colors.push("#d97706"); alphas.push(0.95); widths.push(2.6);
                } else {
                  colors.push("#94a3b8"); alphas.push(0.08); widths.push(1.0);
                }
              }
              ns.data.alpha = ns.data.id.map(id => active.has(id) ? 1.0 : 0.18);
              es.data.color = colors;
              es.data.alpha = alphas;
              es.data.width = widths;
            }
            ns.change.emit();
            es.change.emit();
            """,
        ),
    )

    p.add_tools(
        HoverTool(
            renderers=[nodes_renderer],
            tooltips="""
            <div style="max-width:420px; white-space:normal; font-size:12px; line-height:1.4;">
              <div><strong>@id</strong> — @name</div>
              <div style="color:#475569; margin:2px 0;">@type · @source</div>
              <div style="margin:6px 0; padding:6px; background:#f1f5f9; border-radius:4px; font-family:monospace; font-size:11px;">@statement</div>
              <div><strong>Uses:</strong> @uses</div>
              <div><strong>Used in:</strong> @used_in</div>
            </div>
            """,
        )
    )
    p.legend.location = "top_right"
    p.legend.click_policy = "mute"

    out_html.write_text(file_html(p, INLINE, title=title_prefix), encoding="utf-8")
    return out_html


def visualize_dep_graph(output_xml, output_html=None):
    xml_path = Path(output_xml)
    xml_text = xml_path.read_text(encoding="utf-8")
    out_html = Path(output_html) if output_html else xml_path.with_suffix(".html")
    out_html_no_defs = out_html.with_name(f"{out_html.stem}_no_defs{out_html.suffix}")

    _render_dep_graph(
        _parse_dep_graph(xml_text, include_definitions=True),
        out_html,
        f"{xml_path.stem} — Proof Dependency Graph (with definitions)",
    )
    _render_dep_graph(
        _parse_dep_graph(xml_text, include_definitions=False),
        out_html_no_defs,
        f"{xml_path.stem} — Proof Dependency Graph (without definitions)",
    )
    return out_html, out_html_no_defs
