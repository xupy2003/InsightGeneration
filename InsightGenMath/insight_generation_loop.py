import json
import re
import sys
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from baseline_run import prompt_model, queue_proof_batch
from judge import grade_batch, judge_proof


def fetch_question(question_no=0, questions_xml=None):
    """Fetch a single question dict from ``questions/questions.xml`` by ``no`` (or ``id``)."""
    base_dir = Path(__file__).resolve().parent
    xml_path = Path(questions_xml) if questions_xml else base_dir / "questions" / "questions.xml"
    target = str(question_no)

    for q in ET.parse(xml_path).getroot().findall("question"):
        if q.attrib.get("no") == target or q.attrib.get("id") == target:
            return {
                "no": q.attrib.get("no"),
                "id": q.attrib.get("id"),
                "paper": q.attrib.get("paper"),
                "index": int(q.attrib["index"]) if "index" in q.attrib else None,
                "claim": (q.text or "").strip(),
            }

    raise KeyError(f"Question {question_no!r} not found in {xml_path}")


def fetch_dep_graph(question, papers_dir=None):
    """Read and return the raw dependency graph XML for ``question``'s paper."""
    base_dir = Path(__file__).resolve().parent
    papers_root = Path(papers_dir) if papers_dir else base_dir / "papers"
    paper_code = question["paper"] if isinstance(question, dict) else str(question)
    slug = paper_code.strip().removeprefix("arXiv:").replace("/", "_")
    xml_path = papers_root / slug / f"{slug}.xml"
    return xml_path.read_text(encoding="utf-8")

def run_student(question, model_args, provider=None, hint=None, output_path=None):
    """Run the student model on ``question`` using ``prompt_student_answer.txt`` and return ``(answer, cot)``."""
    base_dir = Path(__file__).resolve().parent
    system_prompt = (base_dir / "prompt_student_answer.txt").read_text(encoding="utf-8").strip()
    claim = (question["claim"] if isinstance(question, dict) else str(question)).strip()
    input_prompt = f"<ProblemStatement>\n{claim}\n</ProblemStatement>"
    if hint:
        input_prompt = f"{input_prompt}\n\n{hint.strip()}"

    args = dict(model_args)
    if provider is not None:
        if isinstance(provider, dict):
            args["provider"] = provider
        elif isinstance(provider, str) and provider.strip().lower() in ("openrouter", "anthropic", "openai") and "router" not in args:
            args["router"] = provider.strip().lower()
        else:
            args.setdefault("router", "openrouter")
            args["provider"] = {"only": [str(provider)], "allow_fallbacks": False}

    res = prompt_model(system_prompt=system_prompt, input_prompt=input_prompt, **args)

    if output_path is not None:
        record = {
            "claim": claim,
            "hint": hint,
            "system_prompt": system_prompt,
            "input_prompt": input_prompt,
            "model_args": args,
            "reasoning": res["reasoning"],
            "output": res["output"],
            "finish_reason": res["finish_reason"],
            "usage": res["usage"],
        }
        out_path = Path(output_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")

    return res["output"], res["reasoning"]


def _parse_reasoning_analysis_xml(text):
    """Parse ``<analysis>...</analysis>`` XML output (regex-based to tolerate raw math '<'/'>')."""
    block_m = re.search(r"<analysis>(.*?)</analysis>", text, flags=re.DOTALL | re.IGNORECASE)
    body = block_m.group(1) if block_m else text

    def _tag(src, name):
        m = re.search(rf"<{name}>(.*?)</{name}>", src, flags=re.DOTALL | re.IGNORECASE)
        return m.group(1).strip() if m else ""

    def _yes(src, name):
        return _tag(src, name).lower() in ("yes", "true")

    nodes = []
    nodes_block = _tag(body, "nodes") or body
    for node_m in re.finditer(r"<node>(.*?)</node>", nodes_block, flags=re.DOTALL | re.IGNORECASE):
        nb = node_m.group(1)
        nodes.append(
            {
                "id": _tag(nb, "id"),
                "name": _tag(nb, "name"),
                "type": _tag(nb, "type"),
                "quote": _tag(nb, "quote"),
                "notes": _tag(nb, "notes"),
                "conjectured": _yes(nb, "conjectured"),
                "established": _yes(nb, "established"),
                "wrongly_committed": _yes(nb, "wrongly_committed"),
                "used": _yes(nb, "used"),
            }
        )

    off_block = _tag(body, "off_graph_analysis")
    return {
        "target_node_id": _tag(body, "target_node_id"),
        "nodes": nodes,
        "off_graph_analysis": {
            "strategy": _tag(off_block, "strategy"),
            "errors": _tag(off_block, "errors"),
        },
    }


def grade_student_reasoning(
    dependency_graph_xml,
    student_reasoning,
    student_output,
    question=None,
    hints_given=None,
    model_args=None,
    prompt_path=None,
):
    """Diagnose a student's CoT and final proof against ``dependency_graph_xml`` using ``prompt_reasoning_analysis.txt``."""
    base_dir = Path(__file__).resolve().parent
    sys_path = Path(prompt_path) if prompt_path else base_dir / "prompt_reasoning_analysis.txt"
    system_prompt = sys_path.read_text(encoding="utf-8").strip()

    args = dict(
        model_args
        or {
            "router": "anthropic",
            "model_id": "claude-opus-5-5",
            "reasoning_effort": "xhigh",
            "max_tokens": 128000,
        }
    )

    static_sections = []
    if question is not None:
        claim = (question["claim"] if isinstance(question, dict) else str(question)).strip()
        static_sections.append(f"<ProblemStatement>\n{claim}\n</ProblemStatement>")
    static_sections.append(f"<GraphInformation>\n{dependency_graph_xml.strip()}\n</GraphInformation>")

    dynamic_sections = [
        f"<Reasoning>\n{(student_reasoning or '').strip()}\n</Reasoning>",
        f"<FinalProof>\n{(student_output or '').strip()}\n</FinalProof>",
    ]
    if hints_given:
        hints_text = "\n\n".join(hints_given) if isinstance(hints_given, (list, tuple)) else str(hints_given)
        dynamic_sections.append(f"<HintsGiven>\n{hints_text.strip()}\n</HintsGiven>")

    if args.get("router", "").strip().lower() == "openai":
        res = prompt_model(
            system_prompt=system_prompt,
            cached_prefix="\n\n".join(static_sections),
            input_prompt="\n\n" + "\n\n".join(dynamic_sections),
            **args,
        )
    else:
        user_prompt = "\n\n".join(static_sections + dynamic_sections)
        res = prompt_model(system_prompt=system_prompt, input_prompt=user_prompt, **args)
    parsed = _parse_reasoning_analysis_xml(res["output"])
    return {
        **parsed,
        "model_args": args,
        "raw_output": res["output"],
        "reasoning": res["reasoning"],
        "finish_reason": res["finish_reason"],
        "usage": res["usage"],
    }

def _parse_roadmap_xml(text):
    """Extract the ``<roadmap>...</roadmap>`` block from L1 writer output."""
    m = re.search(r"<roadmap>(.*?)</roadmap>", text, flags=re.DOTALL | re.IGNORECASE)
    return (m.group(1) if m else text).strip()


def level_one_hint_create(
    question,
    dependency_graph_xml,
    reasoning_analysis,
    model_args=None,
    prompt_path=None,
):
    """Generate a concise L1 mathematical roadmap hint via ``prompt_insight_writer_l1.txt``."""
    base_dir = Path(__file__).resolve().parent
    sys_path = Path(prompt_path) if prompt_path else base_dir / "prompt_insight_writer_l1.txt"
    system_prompt = sys_path.read_text(encoding="utf-8").strip()

    if isinstance(reasoning_analysis, (str, Path)):
        analysis = json.loads(Path(reasoning_analysis).read_text(encoding="utf-8"))
    else:
        analysis = reasoning_analysis

    compact_analysis = {
        "target_node_id": analysis.get("target_node_id"),
        "nodes": analysis.get("nodes") or [],
        "off_graph_analysis": analysis.get("off_graph_analysis") or {},
    }

    claim = (question["claim"] if isinstance(question, dict) else str(question)).strip()
    user_prompt = "\n\n".join(
        [
            f"<ProblemStatement>\n{claim}\n</ProblemStatement>",
            f"<GraphInformation>\n{dependency_graph_xml.strip()}\n</GraphInformation>",
            f"<ReasoningAnalysis>\n{json.dumps(compact_analysis, indent=2, ensure_ascii=False)}\n</ReasoningAnalysis>",
        ]
    )

    args = dict(
        model_args
        or {
            "router": "openai",
            "model_id": "gpt-6-astra",
            "reasoning_effort": "high",
        }
    )

    res = prompt_model(system_prompt=system_prompt, input_prompt=user_prompt, **args)
    roadmap = _parse_roadmap_xml(res["output"])
    hint = (
        "Here is a high-level roadmap that may help you prove the statement:\n\n"
        f"{roadmap}\n\n"
        "If you use any intermediate claim or lemma suggested above, prove it rigorously in your final answer."
    )
    return {
        "roadmap": roadmap,
        "hint": hint,
        "model_args": args,
        "raw_output": res["output"],
        "reasoning": res["reasoning"],
        "finish_reason": res["finish_reason"],
        "usage": res["usage"],
    }


def run_l1_pipeline(question_no, baseline_proofs_dir=None):
    """Run baseline load/diagnose -> L1 hint -> hinted Qwen 27B -> Opus judge for one question."""
    question = fetch_question(question_no=question_no)
    tag = f"[q{question['no']} {question['id']}]"
    # Using the full raw paper XML first instead of pruning to this question's subgraph.
    dep_graph_xml = fetch_dep_graph(question)
    print(f"{tag} Dep graph XML ({question['paper']}): {len(dep_graph_xml)} chars", flush=True)

    base_dir = Path(__file__).resolve().parent
    output_dir = base_dir / "output" / "insight_loop" / f"q{question['no']}"
    output_dir.mkdir(parents=True, exist_ok=True)

    model_args = {
        "router": "openrouter",
        "model_id": "qwen/qwen3.8-27b",
        "reasoning_effort": "max",
        "max_tokens": 256000,
        "provider": {"only": ["nebius"], "allow_fallbacks": False},
    }
    astra_args = {
        "router": "openai",
        "model_id": "gpt-6-astra",
        "reasoning_effort": "high",
    }

    # Fetch previous student attempt (local q dir -> optional baseline dir -> run fresh if missing)
    proof_path = output_dir / "proofs" / f"proof_{question['no']}.json"
    if not proof_path.exists() and baseline_proofs_dir is not None:
        candidate = Path(baseline_proofs_dir) / f"proof_{question['no']}.json"
        if candidate.exists():
            proof_path = candidate

    if not proof_path.exists():
        run_questions_xml = output_dir / "questions.xml"
        q_root = ET.Element("questions")
        q_elem = ET.SubElement(
            q_root,
            "question",
            no=str(question["no"]),
            id=str(question["id"]),
            paper=str(question["paper"]),
            index=str(question["index"]),
        )
        q_elem.text = question["claim"]
        ET.indent(q_root, space="  ")
        run_questions_xml.write_text(ET.tostring(q_root, encoding="unicode", xml_declaration=True) + "\n", encoding="utf-8")
        queue_proof_batch(
            questions_xml_path=run_questions_xml,
            output_dir=output_dir,
            model_args=model_args,
            max_workers=4,
            num_samples=1,
        )
    proof_rec = json.loads(proof_path.read_text(encoding="utf-8"))
    print(f"{tag} Loaded previous attempt: {proof_path}", flush=True)

    # Fetch previous reasoning analysis (or run diagnoser if missing)
    analysis_path = output_dir / f"reasoning_analysis_{question['no']}.json"
    if analysis_path.exists():
        analysis = json.loads(analysis_path.read_text(encoding="utf-8"))
        print(f"{tag} Loaded previous reasoning analysis: {analysis_path}", flush=True)
    else:
        print(f"{tag} Running reasoning diagnoser ({astra_args['model_id']})...", flush=True)
        analysis = grade_student_reasoning(
            dependency_graph_xml=dep_graph_xml,
            student_reasoning=proof_rec.get("reasoning", ""),
            student_output=proof_rec.get("output", ""),
            question=question,
            model_args=astra_args,
        )
        analysis_path.write_text(json.dumps(analysis, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"{tag} Saved reasoning analysis to: {analysis_path}", flush=True)

    # Generate L1 hint from the previous attempt's reasoning analysis
    print(f"{tag} Generating L1 hint ({astra_args['model_id']})...", flush=True)
    l1_result = level_one_hint_create(
        question=question,
        dependency_graph_xml=dep_graph_xml,
        reasoning_analysis=analysis,
        model_args=astra_args,
    )
    l1_hint_path = output_dir / f"l1_hint_{question['no']}.json"
    l1_hint_path.write_text(json.dumps(l1_result, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"{tag} Saved L1 hint to: {l1_hint_path} ({len(l1_result['roadmap'].split())} words)", flush=True)

    # Re-run Qwen 3.8 27B dense with the L1 hint
    l1_proof_path = output_dir / "l1" / "proofs" / f"proof_{question['no']}.json"
    print(f"{tag} Running {model_args['model_id']} with L1 hint -> {l1_proof_path}", flush=True)
    answer, cot = run_student(
        question=question,
        model_args=model_args,
        hint=l1_result["hint"],
        output_path=l1_proof_path,
    )
    print(f"{tag} Saved L1 proof to: {l1_proof_path} (output={len(answer)} chars, reasoning={len(cot)} chars)", flush=True)

    # Judge the L1-hinted proof (defaults to Claude Opus 5.5 xhigh)
    l1_grade_path = output_dir / "l1" / "grades" / f"grade_{question['no']}.json"
    print(f"{tag} Judging L1 proof -> {l1_grade_path}", flush=True)
    judged = judge_proof(problem=question["claim"], candidate_proof=answer)
    grade_rec = {
        "no": question["no"],
        "id": question["id"],
        "paper": question["paper"],
        "index": question["index"],
        **judged,
    }
    l1_grade_path.parent.mkdir(parents=True, exist_ok=True)
    l1_grade_path.write_text(json.dumps(grade_rec, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"{tag} Saved L1 grade to: {l1_grade_path} -> {grade_rec['verdict']} ({grade_rec['correctness']})", flush=True)
    return grade_rec


def main():
    base_dir = Path(__file__).resolve().parent
    baseline_proofs_dir = base_dir / "output" / "qwen3.8-27b-256k-50" / "proofs"
    question_nos = [int(a) for a in sys.argv[1:]] if len(sys.argv) > 1 else [30]

    with ThreadPoolExecutor(max_workers=len(question_nos)) as pool:
        futs = {pool.submit(run_l1_pipeline, qno, baseline_proofs_dir): qno for qno in question_nos}
        for fut in as_completed(futs):
            qno = futs[fut]
            res = fut.result()
            print(f"[DONE q{qno}] {res['verdict']} ({res['correctness']})", flush=True)

    

if __name__ == "__main__":
    main()