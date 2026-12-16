import xml.etree.ElementTree as ET
from pathlib import Path

from visualization import _parse_dep_graph


def sample_central_claims(paper_code, papers_dir=None):
    """Build a list of self-contained claim strings (statement definitions + central result) for a paper."""
    print("Building central claims")
    slug = paper_code.strip().removeprefix("arXiv:").replace("/", "_")
    base_dir = Path(papers_dir) if papers_dir else Path(__file__).resolve().parent / "papers"
    xml_path = base_dir / slug / f"{slug}.xml"
    data = _parse_dep_graph(xml_path.read_text(encoding="utf-8"), include_definitions=True)

    nodes = {n["id"]: n for n in data["nodes"]}
    stmt_preds = {nid: [] for nid in nodes}
    for e in data["edges"]:
        if e.get("role") == "statement" and e["from"] in nodes and e["to"] in nodes:
            stmt_preds[e["to"]].append(e["from"])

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

    claims = []
    for node in data["nodes"]:
        if node["type"] != "central_result":
            continue
        defs = _collect_statement_defs(node["id"])
        def_lines = [
            f"- {d['name']}: {d['statement']}" if d["statement"] else f"- {d['name']}"
            for d in defs
        ]
        sections = []
        if def_lines:
            sections.append("Definitions:\n" + "\n".join(def_lines))
        sections.append(f"Central Result ({node['name']}):\n{node['statement']}")
        claims.append("\n\n".join(sections))

    return claims


def find_paper_codes(base_dir=None):
    """Return sorted paper codes in ``base_dir`` (default ``./papers``) that have a dependency graph XML."""
    papers_dir = Path(base_dir) if base_dir else Path(__file__).resolve().parent / "papers"
    if not papers_dir.exists():
        return []
    return sorted(
        d.name
        for d in papers_dir.iterdir()
        if d.is_dir() and (d / f"{d.name}.xml").is_file()
    )


def build_input_prompts_papers_dir(base_dir=None, output_xml=None):
    """Build a single XML file of ``<question>`` entries (statement definitions + central result) for all papers in ``base_dir``."""
    root_dir = Path(__file__).resolve().parent
    papers_dir = Path(base_dir) if base_dir else root_dir / "papers"
    out_path = Path(output_xml) if output_xml else root_dir / "questions" / "questions.xml"

    root = ET.Element("questions")
    q_no = 0
    for code in find_paper_codes(papers_dir):
        for idx, claim in enumerate(sample_central_claims(code, papers_dir=papers_dir)):
            q = ET.SubElement(root, "question", no=str(q_no), id=f"{code}_{idx}", paper=code, index=str(idx))
            q.text = claim
            q_no += 1

    ET.indent(root, space="  ")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(ET.tostring(root, encoding="unicode", xml_declaration=True) + "\n", encoding="utf-8")
    return out_path


def main():
    out_path = build_input_prompts_papers_dir()
    print(f"Saved questions XML to: {out_path}")


if __name__ == "__main__":
    main()
