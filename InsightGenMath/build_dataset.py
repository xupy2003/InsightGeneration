import argparse
import json
import shutil
import time
from collections import defaultdict, deque
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

from build_dep_graph import build_dep_graph_batch
from download_papers import _existing_slugs, _normalize_code, download_arxiv_paper, sample_papers
from visualization import _parse_dep_graph


def _topological_order(node_ids, edges):
    """Order ``node_ids`` topologically (prerequisites first), preserving original order on ties."""
    keep = set(node_ids)
    orig_pos = {nid: i for i, nid in enumerate(node_ids)}
    children = defaultdict(list)
    indeg = {nid: 0 for nid in node_ids}
    for e in edges:
        src, dst = e["from"], e["to"]
        if src in keep and dst in keep and src != dst:
            children[src].append(dst)
            indeg[dst] += 1

    dq = deque(sorted([nid for nid in node_ids if indeg[nid] == 0], key=lambda n: orig_pos[n]))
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
            dq = deque(sorted(list(dq) + newly_ready, key=lambda n: orig_pos[n]))

    seen = set(ordered)
    for nid in node_ids:
        if nid not in seen:
            ordered.append(nid)
    return ordered


def _render_dep_subgraph_xml(nodes_by_id, ordered_ids, sub_edges):
    """Serialize an induced subgraph into standard ``<dependency_graph>`` XML."""
    lines = ["<dependency_graph>", "<nodes>"]
    for nid in ordered_ids:
        n = nodes_by_id[nid]
        lines.append("<node>")
        lines.append(f"<id>{xml_escape(n['id'])}</id>")
        lines.append(f"<type>{xml_escape(n.get('type') or '')}</type>")
        lines.append(f"<name>{xml_escape(n.get('name') or '')}</name>")
        lines.append(f"<statement>{xml_escape(n.get('statement') or '')}</statement>")
        if n.get("source"):
            lines.append(f"<source>{xml_escape(n['source'])}</source>")
        lines.append("</node>")
    lines.append("</nodes>")
    lines.append("<edges>")
    for e in sub_edges:
        lines.append("<edge>")
        lines.append(f"<from>{xml_escape(e['from'])}</from>")
        lines.append(f"<to>{xml_escape(e['to'])}</to>")
        lines.append(f"<role>{xml_escape(e.get('role') or '')}</role>")
        lines.append(f"<how>{xml_escape(e.get('how') or '')}</how>")
        lines.append("</edge>")
    lines.append("</edges>")
    lines.append("</dependency_graph>")
    return "\n".join(lines)


def extract_paper_questions_and_subgraphs(xml_text, paper_id, subfield="", min_proof_ancestors=1):
    """Extract self-contained questions and induced proof subgraphs for every ``central_result`` in ``xml_text``."""
    data = _parse_dep_graph(xml_text, include_definitions=True)
    node_list = data["nodes"]
    edges = data["edges"]
    nodes = {n["id"]: n for n in node_list}

    stmt_preds = {nid: [] for nid in nodes}
    all_preds = {nid: [] for nid in nodes}
    proof_preds = {nid: [] for nid in nodes}
    for e in edges:
        src, dst = e["from"], e["to"]
        if src not in nodes or dst not in nodes or src == dst:
            continue
        all_preds[dst].append((src, e.get("role", "")))
        if e.get("role") == "statement":
            stmt_preds[dst].append(src)
        else:
            proof_preds[dst].append(src)

    def _collect_statement_defs(target_id):
        ordered, visited = [], set()

        def dfs(nid):
            for pred in stmt_preds[nid]:
                if pred in visited or "definition" not in nodes[pred]["type"].lower():
                    continue
                visited.add(pred)
                dfs(pred)
                ordered.append(nodes[pred])

        dfs(target_id)
        return ordered

    def _collect_proof_subgraph(target_id, stmt_def_ids):
        # Walk direct proof-side incoming edges of target_id, then all transitive ancestors of those proof nodes.
        # Statement-only definitions of target_id are excluded unless also needed by a proof ancestor/proof edge.
        direct_proof = list(proof_preds[target_id])
        sub_ids = {target_id}
        stack = list(direct_proof)
        while stack:
            cur = stack.pop()
            if cur in sub_ids:
                continue
            sub_ids.add(cur)
            for pred, _role in all_preds[cur]:
                if pred not in sub_ids:
                    stack.append(pred)

        # Preserve XML ordering before topological sort; exclude target-only statement defs if they slipped in via target
        raw_ids = [n["id"] for n in node_list if n["id"] in sub_ids]
        sub_edges = [
            e
            for e in edges
            if e["from"] in sub_ids
            and e["to"] in sub_ids
            and not (e["to"] == target_id and e.get("role") == "statement" and e["from"] in stmt_def_ids)
        ]
        ordered_ids = _topological_order(raw_ids, sub_edges)
        return ordered_ids, sub_edges

    records = []
    central_idx = 0
    for node in node_list:
        if node["type"] != "central_result":
            continue
        idx = central_idx
        central_idx += 1

        target_id = node["id"]
        defs = _collect_statement_defs(target_id)
        stmt_def_ids = {d["id"] for d in defs}
        def_lines = [
            f"- {d['name']}: {d['statement']}" if d["statement"] else f"- {d['name']}"
            for d in defs
        ]
        sections = []
        if def_lines:
            sections.append("Definitions:\n" + "\n".join(def_lines))
        sections.append(f"Central Result ({node['name']}):\n{node['statement']}")
        question_text = "\n\n".join(sections)

        ordered_ids, sub_edges = _collect_proof_subgraph(target_id, stmt_def_ids)
        n_proof_ancestors = len(ordered_ids) - 1
        if n_proof_ancestors < min_proof_ancestors:
            continue

        dep_subgraph_xml = _render_dep_subgraph_xml(nodes, ordered_ids, sub_edges)
        records.append(
            {
                "id": f"{paper_id}_{idx}",
                "paper_id": paper_id,
                "subfield": subfield,
                "question_index": idx,
                "target_node_id": target_id,
                "target_name": node["name"],
                "question": question_text,
                "dep_subgraph_xml": dep_subgraph_xml,
                "n_subgraph_nodes": len(ordered_ids),
                "n_subgraph_edges": len(sub_edges),
                "statement_def_ids": [d["id"] for d in defs],
                "subgraph_node_ids": ordered_ids,
            }
        )

    return records, len(node_list), len(edges)


def _sample_and_download_valid(
    num_papers,
    subfield,
    cutoff_date,
    raw_dir,
    exclude_dirs=None,
    seed=None,
    max_tex_chars=250000,
    max_rounds=4,
):
    """Sample and download up to ``num_papers`` valid TeX papers into ``raw_dir``, skipping PDF-only or oversized papers."""
    raw_dir = Path(raw_dir)
    raw_dir.mkdir(parents=True, exist_ok=True)
    skipped_path = raw_dir / "_skipped.json"
    skipped_meta = json.loads(skipped_path.read_text(encoding="utf-8")) if skipped_path.exists() else {}

    existing_in_raw = sorted(
        d.name for d in raw_dir.iterdir() if d.is_dir() and (d / f"{d.name}.txt").is_file()
    )
    valid_slugs = list(existing_in_raw)
    excluded = _existing_slugs(raw_dir, exclude_dirs=exclude_dirs) | set(skipped_meta.keys())

    fetched = 0
    attempt_seed = seed
    for draw_round in range(1, max_rounds + 1):
        needed = num_papers - len(valid_slugs)
        if needed <= 0:
            break

        # Slightly oversample to absorb PDF-only or oversized TeX papers without extra arXiv queries
        ask = max(needed + 2, int(needed * 1.4)) if draw_round == 1 else max(needed * 2, needed + 3)
        codes = sample_papers(ask, subfield, cutoff_date, seed=attempt_seed, exclude_codes=excluded)
        if attempt_seed is not None:
            attempt_seed += 1
        if not codes:
            print(f"[sample] No more candidate papers returned for {subfield} >= {cutoff_date}.", flush=True)
            break

        print(f"[sample round {draw_round}] Need {needed} more papers; trying {len(codes)} candidates: {codes}", flush=True)
        for code in codes:
            if len(valid_slugs) >= num_papers:
                break
            slug = _normalize_code(code).replace("/", "_")
            excluded.add(slug)
            if fetched > 0:
                time.sleep(3)
            try:
                out_txt = download_arxiv_paper(code, out_dir=raw_dir, skip_existing=True)
                fetched += 1
                size = out_txt.stat().st_size
                if max_tex_chars and size > max_tex_chars:
                    print(f"  [skip oversized] {slug}: {size:,} chars > {max_tex_chars:,}", flush=True)
                    skipped_meta[slug] = f"oversized ({size} chars)"
                    shutil.rmtree(raw_dir / slug, ignore_errors=True)
                    continue
                print(f"  [ok] {slug}: {out_txt} ({size:,} chars)", flush=True)
                valid_slugs.append(slug)
            except Exception as exc:
                print(f"  [skip failed] {slug}: {exc}", flush=True)
                skipped_meta[slug] = str(exc)
                shutil.rmtree(raw_dir / slug, ignore_errors=True)

        skipped_path.write_text(json.dumps(skipped_meta, indent=2, sort_keys=True), encoding="utf-8")

    return sorted(set(valid_slugs))[:num_papers]


def _write_jsonl(path, rows):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _write_hf_readme(dataset_dir, n_papers, n_questions, subfield, cutoff_date, model_name):
    content = f"""---
configs:
  - config_name: questions
    default: true
    data_files:
      - split: train
        path: data/questions/train.jsonl
  - config_name: papers
    data_files:
      - split: train
        path: data/papers/train.jsonl
---

# InsightGenMath Dataset

Research-math theorem-proving dataset with paper TeX sources, per-paper dependency graphs built by `{model_name}`, self-contained theorem questions, and induced proof dependency subgraphs.

- **Subfield:** `{subfield}` (cutoff `{cutoff_date}`)
- **Papers:** `{n_papers}` (`data/papers/train.jsonl`)
- **Questions:** `{n_questions}` (`data/questions/train.jsonl`)

## Loading with HuggingFace `datasets`

```python
from datasets import load_dataset

questions = load_dataset("./dataset", "questions", split="train")
papers = load_dataset("./dataset", "papers", split="train")
```

*(Resumable raw artifacts—TeX files, full-paper XMLs, and HTML graph visualizations—live in `raw/` outside `data/`.)*
"""
    (Path(dataset_dir) / "README.md").write_text(content, encoding="utf-8")


def export_hf_dataset(
    raw_dir,
    dataset_dir,
    subfield="",
    cutoff_date="",
    model_name="claude-opus-5-5",
    min_proof_ancestors=1,
):
    """Export all built papers in ``raw_dir`` into a 2-config HuggingFace JSONL dataset under ``dataset_dir``."""
    raw_dir = Path(raw_dir)
    dataset_dir = Path(dataset_dir)

    paper_rows = []
    question_rows = []
    skipped_xml = []

    slugs = sorted(
        d.name
        for d in raw_dir.iterdir()
        if d.is_dir() and (d / f"{d.name}.txt").is_file() and (d / f"{d.name}.xml").is_file()
    )

    for slug in slugs:
        pdir = raw_dir / slug
        tex_source = (pdir / f"{slug}.txt").read_text(encoding="utf-8")
        xml_text = (pdir / f"{slug}.xml").read_text(encoding="utf-8")
        try:
            q_rows, n_nodes, n_edges = extract_paper_questions_and_subgraphs(
                xml_text,
                paper_id=slug,
                subfield=subfield,
                min_proof_ancestors=min_proof_ancestors,
            )
        except Exception as exc:
            print(f"[export skip] {slug}: failed to parse XML ({exc})", flush=True)
            skipped_xml.append((slug, str(exc)))
            continue

        if not q_rows:
            print(f"[export skip] {slug}: 0 valid central_result questions (>= {min_proof_ancestors} proof ancestors)", flush=True)
            continue

        paper_rows.append(
            {
                "paper_id": slug,
                "subfield": subfield,
                "cutoff_date": cutoff_date,
                "tex_source": tex_source,
                "full_dep_graph_xml": xml_text,
                "n_total_nodes": n_nodes,
                "n_total_edges": n_edges,
                "n_questions": len(q_rows),
            }
        )
        question_rows.extend(q_rows)

    papers_jsonl = dataset_dir / "data" / "papers" / "train.jsonl"
    questions_jsonl = dataset_dir / "data" / "questions" / "train.jsonl"
    _write_jsonl(papers_jsonl, paper_rows)
    _write_jsonl(questions_jsonl, question_rows)
    _write_hf_readme(dataset_dir, len(paper_rows), len(question_rows), subfield, cutoff_date, model_name)

    print(
        f"[export done] {len(paper_rows)} papers -> {papers_jsonl} | "
        f"{len(question_rows)} questions -> {questions_jsonl}",
        flush=True,
    )
    return {
        "papers_jsonl": papers_jsonl,
        "questions_jsonl": questions_jsonl,
        "n_papers": len(paper_rows),
        "n_questions": len(question_rows),
        "skipped_xml": skipped_xml,
    }


def build_dataset(
    num_papers=10,
    subfield="math.CO",
    cutoff_date="2026-09-01",
    dataset_dir=None,
    raw_dir=None,
    seed=None,
    max_tex_chars=250000,
    min_proof_ancestors=1,
    api_provider="anthropic",
    model="claude-opus-5-5",
    reasoning_effort="high",
    web_search=False,
    max_workers=2,
    exclude_existing=True,
    export_only=False,
):
    """End-to-end wrapper: sample papers -> build Opus dep graphs -> extract questions & subgraphs -> HF dataset."""
    base_dir = Path(__file__).resolve().parent
    dataset_dir = Path(dataset_dir) if dataset_dir else base_dir / "dataset"
    raw_dir = Path(raw_dir) if raw_dir else dataset_dir / "raw"

    if not export_only:
        exclude_dirs = []
        if exclude_existing:
            for name in ("papers", "old_papers"):
                cand = base_dir / name
                if cand.is_dir():
                    exclude_dirs.append(cand)

        slugs = _sample_and_download_valid(
            num_papers=num_papers,
            subfield=subfield,
            cutoff_date=cutoff_date,
            raw_dir=raw_dir,
            exclude_dirs=exclude_dirs,
            seed=seed,
            max_tex_chars=max_tex_chars,
        )
        print(f"[stage 1] Ready for graph building ({len(slugs)} papers): {slugs}", flush=True)

        if slugs:
            build_dep_graph_batch(
                papers_dir=raw_dir,
                paper_codes=slugs,
                api_provider=api_provider,
                model_args={
                    "model": model,
                    "reasoning_effort": reasoning_effort,
                    "web_search": web_search,
                },
                prompt_path=base_dir / "prompt_gen_dependency_graph.txt",
                skip_existing=True,
                max_workers=max_workers,
            )

    return export_hf_dataset(
        raw_dir=raw_dir,
        dataset_dir=dataset_dir,
        subfield=subfield,
        cutoff_date=cutoff_date,
        model_name=model,
        min_proof_ancestors=min_proof_ancestors,
    )


def main():
    parser = argparse.ArgumentParser(
        description="Sample arXiv papers, build Opus dependency graphs, and export a 2-config HuggingFace dataset."
    )
    parser.add_argument("--num-papers", type=int, default=10, help="Target number of valid TeX papers to sample")
    parser.add_argument("--subfield", default="math.CO", help="arXiv category (e.g. math.CO, math.PR, math.NT)")
    parser.add_argument("--cutoff-date", default="2026-09-01", help="Earliest submission date YYYY-MM-DD (UTC)")
    parser.add_argument("--dataset-dir", default=None, help="Output dataset directory (default: ./dataset)")
    parser.add_argument("--raw-dir", default=None, help="Raw papers/XML dir (default: <dataset-dir>/raw)")
    parser.add_argument("--seed", type=int, default=None, help="Optional RNG seed for paper sampling")
    parser.add_argument("--max-tex-chars", type=int, default=250000, help="Skip papers with TeX larger than this (0=no limit)")
    parser.add_argument("--min-proof-ancestors", type=int, default=1, help="Min proof-ancestor nodes to keep a question")
    parser.add_argument("--api-provider", default="anthropic", choices=["anthropic", "openai"], help="Graph builder API provider")
    parser.add_argument("--model", default="claude-opus-5-5", help="Graph builder model ID")
    parser.add_argument("--reasoning-effort", default="high", help="Thinking effort for graph builder (e.g. high, xhigh)")
    parser.add_argument("--web-search", action="store_true", help="Enable web search tool during graph building (default: off)")
    parser.add_argument("--max-workers", type=int, default=2, help="Parallel graph-building workers")
    parser.add_argument("--no-exclude-existing", action="store_true", help="Do not exclude slugs already in ./papers or ./old_papers")
    parser.add_argument("--export-only", action="store_true", help="Skip downloading/graph building and only export raw-dir to HF JSONL")
    args = parser.parse_args()

    build_dataset(
        num_papers=args.num_papers,
        subfield=args.subfield,
        cutoff_date=args.cutoff_date,
        dataset_dir=args.dataset_dir,
        raw_dir=args.raw_dir,
        seed=args.seed,
        max_tex_chars=args.max_tex_chars,
        min_proof_ancestors=args.min_proof_ancestors,
        api_provider=args.api_provider,
        model=args.model,
        reasoning_effort=args.reasoning_effort,
        web_search=args.web_search,
        max_workers=args.max_workers,
        exclude_existing=not args.no_exclude_existing,
        export_only=args.export_only,
    )


if __name__ == "__main__":
    main()
