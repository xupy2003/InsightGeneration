"""Run records on disk.

    runs/<model>/<arm>/<year>_<slug>/run01.json       the record (prompt, reasoning, answer, code, verdict)
    runs/<model>/<arm>/<year>_<slug>/run01.ids.json   prompt and output token ids (exact continuation later)

A record is written as soon as its generation finishes (judge: null) and rewritten once judged, so an
interrupted job loses neither: a rerun skips every run with a record and judges those still unjudged.
"""
import json
import os
from pathlib import Path


def problem_dirname(ref: str) -> str:
    """`2024/K-tower-of-noiha` -> `2024_K-tower-of-noiha`."""
    return ref.strip("/").replace("/", "_")


def run_name(run: int) -> str:
    return f"run{run:02d}"


def run_path(root: Path, model: str, arm: str, ref: str, run: int) -> Path:
    return Path(root) / model / arm / problem_dirname(ref) / f"{run_name(run)}.json"


def ids_path(record_path: Path) -> Path:
    p = Path(record_path)
    return p.with_name(p.stem + ".ids.json")


def write_json(path: Path, obj, indent: int | None = 1) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=indent), encoding="utf-8")
    tmp.replace(path)


def load(path: Path) -> dict | None:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def iter_records(root: Path, model: str | None = None, arm: str | None = None):
    """Every record under root (optionally one model / arm), as (path, record)."""
    root = Path(root)
    pattern = f"{model or '*'}/{arm or '*'}/*/run*.json"
    for p in sorted(root.glob(pattern)):
        if p.name.endswith(".ids.json") or ".tmp" in p.name:
            continue
        rec = load(p)
        if rec is not None:
            yield p, rec


def read_problem_list(path) -> list[str]:
    """One problem reference per line; blank lines and #-comments ignored."""
    out = []
    for line in Path(path).read_text().splitlines():
        s = line.split("#", 1)[0].strip()
        if s:
            out.append(s)
    return out
