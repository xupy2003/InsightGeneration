"""Swap rebuilt graphs into graph/graphs/, keeping the old ones in an archive. A dry run unless --apply.

    bash explore_list.sh LIST 6 --graphs-dir graph/rebuild_DATE          # rebuild beside the graphs in use
    python3 swap_graphs.py LIST graph/rebuild_DATE archive/DATE_reason    # what would move
    python3 swap_graphs.py LIST graph/rebuild_DATE archive/DATE_reason --apply

For each problem of the list: when REBUILD/<slug>/graph.json is accepted and passes rules.check_graph, the
graph in use moves to ARCHIVE/<slug> and the rebuilt one takes its place. Otherwise the graph in use stays.
Used on 2026-12-03 for the 12 older-prompt graphs of the engine's targets (../design.md §11-11).
"""
import argparse
import json
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import config as C                     # noqa: E402
import problems as P                   # noqa: E402
from graph import rules as R           # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Swap rebuilt graphs into the graph directory.")
    ap.add_argument("list", type=Path, help="problem list (one per line, # comments)")
    ap.add_argument("rebuild", type=Path, help="the --graphs-dir the rebuild wrote")
    ap.add_argument("archive", type=Path, help="where the replaced graphs go")
    ap.add_argument("--apply", action="store_true", help="move the files (default: only report)")
    args = ap.parse_args(argv)
    current = Path(C.GRAPHS_DIR)
    rebuild, archive = (HERE / args.rebuild).resolve(), (HERE / args.archive).resolve()
    names = [x.strip() for x in (HERE / args.list).read_text().splitlines() if x.strip() and not x.lstrip().startswith("#")]
    swapped = 0
    for name in names:
        prob = P.normalize(name)
        slug = P.slug_of(prob)
        new, cur, old = rebuild / slug, current / slug, archive / slug
        if not (new / "graph.json").exists():
            print(f"{prob}: no rebuilt graph.json; the graph in use stays")
            continue
        doc = json.loads((new / "graph.json").read_text(encoding="utf-8"))
        errors = R.check_graph(doc, P.ProblemContext(prob).statement) if doc.get("status") == "accepted" else []
        line = f"{prob}: rebuilt {doc.get('status')}, {len(doc.get('nodes') or [])} nodes, {len(doc.get('paths') or [])} paths"
        if (cur / "graph.json").exists():
            cur_doc = json.loads((cur / "graph.json").read_text(encoding="utf-8"))
            line += f" (in use: {len(cur_doc.get('nodes') or [])} nodes, {len(cur_doc.get('paths') or [])} paths)"
        if doc.get("status") != "accepted" or errors:
            print(f"{line}; the graph in use stays" + (f": {'; '.join(errors[:3])}" if errors else ""))
            continue
        if old.exists():
            print(f"{line}; {old} exists already: not swapped")
            continue
        print(f"{line}; {'swapped' if args.apply else 'would swap'}")
        if args.apply:
            old.parent.mkdir(parents=True, exist_ok=True)
            if cur.exists():
                shutil.move(str(cur), str(old))
            shutil.move(str(new), str(cur))
            swapped += 1
    if args.apply:
        print(f"{swapped} swapped; replaced graphs in {archive}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
