import json
import re
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from baseline_run import prompt_model


def _resolve_model_args(model):
    if model is None:
        return {
            "router": "anthropic",
            "model_id": "claude-opus-5-5",
            "reasoning_effort": "xhigh",
            "max_tokens": 128000,
        }
    if isinstance(model, str):
        router = "anthropic" if model.startswith("claude-") else "openrouter"
        return {
            "router": router,
            "model_id": model,
            "reasoning_effort": "xhigh",
            "max_tokens": 128000,
        }
    return dict(model)


def _load_answers(answers_source):
    """Load candidate proofs keyed by question number from an XML file or a directory of ``proof_<no>.json`` files."""
    path = Path(answers_source)
    answers = {}
    if path.is_dir():
        proofs_dir = path / "proofs" if (path / "proofs").is_dir() and not any(path.glob("proof_*.json")) else path
        for p in sorted(proofs_dir.glob("proof_*.json")):
            q_no = p.stem.removeprefix("proof_")
            rec = json.loads(p.read_text(encoding="utf-8"))
            answers[q_no] = rec.get("output") or ""
        return answers

    root = ET.parse(path).getroot()
    for pos, elem in enumerate(root):
        q_no = elem.attrib.get("no", str(pos))
        answers[q_no] = (elem.text or "").strip()
    return answers


def _parse_grading_xml(text):
    """Parse ``<grading>...</grading>`` XML output (regex-based so raw math '<'/'>' inside critiques don't break XML parsing)."""
    block_m = re.search(r"<grading>(.*?)</grading>", text, flags=re.DOTALL | re.IGNORECASE)
    body = block_m.group(1) if block_m else text

    def _tag(src, name, last=False):
        matches = re.findall(rf"<{name}>(.*?)</{name}>", src, flags=re.DOTALL | re.IGNORECASE)
        if not matches:
            return ""
        return (matches[-1] if last else matches[0]).strip()

    issues = []
    for issue_m in re.finditer(r"<issue>(.*?)</issue>", _tag(body, "issues"), flags=re.DOTALL | re.IGNORECASE):
        ib = issue_m.group(1)
        issues.append(
            {
                "severity": _tag(ib, "severity").lower(),
                "quote": _tag(ib, "quote"),
                "explanation": _tag(ib, "explanation"),
            }
        )

    return {
        "critique": _tag(body, "critique"),
        "issues": issues,
        "verdict": _tag(body, "verdict", last=True).lower(),
        "correctness": _tag(body, "correctness", last=True).lower(),
    }


def judge_proof(problem, candidate_proof, model=None, grade_prompt=None, reference_proof=None):
    """Judge a single candidate proof against ``problem`` and return the parsed grading record."""
    model_args = _resolve_model_args(model)
    prompt_path = Path(grade_prompt) if grade_prompt is not None else Path(__file__).resolve().parent / "prompt_grade_solutions.txt"
    system_prompt = prompt_path.read_text(encoding="utf-8") if prompt_path.exists() else str(grade_prompt)

    problem = (problem or "").strip()
    candidate_proof = (candidate_proof or "").strip()
    if not candidate_proof:
        return {
            "problem": problem,
            "candidate_proof": "",
            "model_args": dict(model_args),
            "critique": "Candidate proof is empty (likely truncated before producing a final proof).",
            "issues": [],
            "verdict": "incorrect",
            "correctness": "incorrect",
            "raw_output": "",
            "reasoning": "",
            "finish_reason": "short_circuit_empty",
            "usage": None,
        }

    user_prompt = f"<problem>\n{problem}\n</problem>\n\n<candidate_proof>\n{candidate_proof}\n</candidate_proof>"
    if reference_proof:
        user_prompt += f"\n\n<reference_proof>\n{reference_proof.strip()}\n</reference_proof>"

    res = prompt_model(system_prompt=system_prompt, input_prompt=user_prompt, **model_args)
    parsed = _parse_grading_xml(res["output"])
    return {
        "problem": problem,
        "candidate_proof": candidate_proof,
        "model_args": dict(model_args),
        **parsed,
        "raw_output": res["output"],
        "reasoning": res["reasoning"],
        "finish_reason": res["finish_reason"],
        "usage": res["usage"],
    }


def grade_batch(
    questions_xml,
    answers_xml,
    model=None,
    grade_prompt=None,
    output_dir=None,
    max_workers=4,
    skip_existing=True,
    limit=None,
):
    """Grade candidate proofs against ``questions_xml`` in parallel and save ``grade_<no>.json`` files.

    ``answers_xml`` may be either an XML file (``<answers><answer no="0">...</answer></answers>``)
    or a proofs directory containing ``proof_<no>.json`` files.
    ``model`` defaults to Claude Opus 5.5 (``xhigh``) on Anthropic; accepts ``None``, a model ID
    string, or a ``model_args`` dict.
    """
    model_args = _resolve_model_args(model)

    questions = ET.parse(questions_xml).getroot().findall("question")
    if limit is not None:
        questions = questions[:limit]
    answers = _load_answers(answers_xml)

    answers_path = Path(answers_xml)
    if output_dir is not None:
        grades_dir = Path(output_dir) / "grades"
    elif answers_path.is_dir() and answers_path.name == "proofs":
        grades_dir = answers_path.parent / "grades"
    elif answers_path.is_dir():
        grades_dir = answers_path / "grades"
    else:
        grades_dir = answers_path.parent / "grades"
    grades_dir.mkdir(parents=True, exist_ok=True)

    def _grade_one(pos, q):
        q_no = q.attrib.get("no", str(pos))
        qid = q.attrib.get("id", f"q{q_no}")
        problem = (q.text or "").strip()
        out_path = grades_dir / f"grade_{q_no}.json"

        if q_no not in answers:
            print(f"[missing] #{q_no} ({qid})", flush=True)
            return {"no": q_no, "id": qid, "output_path": None, "verdict": None, "correctness": None, "skipped": True, "error": "missing answer"}

        if skip_existing and out_path.exists():
            prev = json.loads(out_path.read_text(encoding="utf-8"))
            print(f"[skip] #{q_no} ({qid}) -> {prev.get('verdict')} ({out_path})", flush=True)
            return {"no": q_no, "id": qid, "output_path": out_path, "verdict": prev.get("verdict"), "correctness": prev.get("correctness"), "skipped": True, "error": None}

        candidate_proof = answers[q_no].strip()
        if candidate_proof:
            print(f"[grade] #{q_no} ({qid})", flush=True)
        judged = judge_proof(problem, candidate_proof, model=model_args, grade_prompt=grade_prompt)

        record = {
            "no": q_no,
            "id": qid,
            "paper": q.attrib.get("paper"),
            "index": q.attrib.get("index"),
            **judged,
        }
        out_path.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
        tag = "[empty]" if not candidate_proof else "[done] "
        print(f"{tag} #{q_no} ({qid}) -> {record['verdict']} ({record['correctness']})", flush=True)
        return {"no": q_no, "id": qid, "output_path": out_path, "verdict": record["verdict"], "correctness": record["correctness"], "skipped": False, "error": None}

    results = []
    with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
        futures = {pool.submit(_grade_one, pos, q): (pos, q) for pos, q in enumerate(questions)}
        for fut in as_completed(futures):
            pos, q = futures[fut]
            try:
                results.append(fut.result())
            except Exception as e:
                q_no = q.attrib.get("no", str(pos))
                qid = q.attrib.get("id", f"q{q_no}")
                print(f"[fail]  #{q_no} ({qid}): {e}", flush=True)
                results.append({"no": q_no, "id": qid, "output_path": None, "verdict": None, "correctness": None, "skipped": False, "error": str(e)})

    return results
