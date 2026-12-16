import gzip
import io
import random
import re
import tarfile
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from pathlib import Path


def _normalize_code(code):
    return re.sub(r"v\d+$", "", code.strip().removeprefix("arXiv:"))


def _existing_slugs(out_dir, exclude_dirs=None):
    slugs = set()
    out_path = Path(out_dir)
    if out_path.is_dir():
        for d in out_path.iterdir():
            if d.is_dir() and ((d / f"{d.name}.txt").is_file() or (d / f"{d.name}.xml").is_file()):
                slugs.add(d.name)
    for extra in exclude_dirs or []:
        p = Path(extra)
        if p.is_dir():
            for d in p.iterdir():
                if d.is_dir() and not d.name.startswith("."):
                    slugs.add(d.name)
    return slugs


def download_arxiv_paper(code, out_dir="papers", skip_existing=True):
    """Download arXiv TeX source given a code (e.g. 2612.17329) and combine all .tex files into a single .txt file."""
    code = _normalize_code(code)
    slug = code.replace("/", "_")
    paper_dir = Path(out_dir) / slug
    out_txt = paper_dir / f"{slug}.txt"

    if skip_existing and out_txt.is_file() and out_txt.stat().st_size > 0:
        return out_txt

    req = urllib.request.Request(
        f"https://arxiv.org/e-print/{code}",
        headers={"User-Agent": "arxiv-tex-fetcher/1.0"},
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = resp.read()

    extracted = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tar:
            for member in tar.getmembers():
                if member.isfile() and member.name.lower().endswith(".tex"):
                    rel = Path(member.name.lstrip("/"))
                    if ".." in rel.parts:
                        continue
                    extracted[rel] = tar.extractfile(member).read()
    except tarfile.TarError:
        try:
            raw = gzip.decompress(data)
        except OSError:
            raw = data
        if raw.startswith(b"%PDF-"):
            raise ValueError(f"arXiv:{code} has no TeX source (PDF only)")
        extracted[Path("main.tex")] = raw

    if not extracted:
        raise ValueError(f"No .tex files found for arXiv:{code}")

    tex_dir = paper_dir / "tex"
    tex_dir.mkdir(parents=True, exist_ok=True)
    for rel, content in extracted.items():
        dest = tex_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)

    tex_files = sorted(tex_dir.rglob("*.tex"))

    def _read(p):
        return p.read_text(encoding="utf-8", errors="replace")

    tex_files.sort(key=lambda p: (r"\documentclass" not in _read(p), str(p.relative_to(tex_dir))))
    combined = "\n\n".join(
        f"% === {p.relative_to(tex_dir)} ===\n{_read(p).strip()}" for p in tex_files
    )
    out_txt.write_text(combined + "\n", encoding="utf-8")
    return out_txt


def sample_papers(num_papers, sub_field, cutoff_date, seed=None, exclude_codes=None):
    """Sample arXiv paper IDs from a subfield submitted on or after ``cutoff_date``.

    Args:
        num_papers (int): Number of arXiv paper IDs to randomly sample.
        sub_field (str): arXiv category code (e.g. ``"math.CO"``, ``"math.PR"``, ``"cs.DS"``).
        cutoff_date (str | date | datetime): Earliest submission date (inclusive), e.g.
            ``"2026-11-01"`` or a ``date``/``datetime`` object (UTC).
        seed (int | None): Optional RNG seed for reproducible sampling.
        exclude_codes (Iterable[str] | None): Optional arXiv IDs or slugs to exclude.

    Returns:
        list[str]: Sampled canonical arXiv IDs (e.g. ``["2612.17338", ...]``).
    """
    if num_papers <= 0:
        return []

    if isinstance(cutoff_date, datetime):
        start_dt = cutoff_date.astimezone(timezone.utc) if cutoff_date.tzinfo else cutoff_date.replace(tzinfo=timezone.utc)
    elif isinstance(cutoff_date, date):
        start_dt = datetime(cutoff_date.year, cutoff_date.month, cutoff_date.day, tzinfo=timezone.utc)
    else:
        dt = datetime.fromisoformat(str(cutoff_date).strip())
        start_dt = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

    now_utc = datetime.now(timezone.utc)
    start_ts = start_dt.strftime("%Y%m%d%H%M")
    end_ts = now_utc.strftime("%Y%m%d%H%M")
    query = f"cat:{sub_field.strip()} AND submittedDate:[{start_ts} TO {end_ts}]"

    ns = {"atom": "http://www.w3.org/2005/Atom", "os": "http://a9.com/-/spec/opensearch/1.1/"}

    def _fetch(start, max_results):
        params = urllib.parse.urlencode(
            {
                "search_query": query,
                "start": start,
                "max_results": max_results,
                "sortBy": "submittedDate",
                "sortOrder": "descending",
            }
        )
        req = urllib.request.Request(
            f"https://export.arxiv.org/api/query?{params}",
            headers={"User-Agent": "arxiv-tex-fetcher/1.0"},
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            root = ET.fromstring(resp.read())
        total = int(root.findtext("os:totalResults", default="0", namespaces=ns))
        ids = []
        for entry in root.findall("atom:entry", ns):
            raw_id = (entry.findtext("atom:id", default="", namespaces=ns) or "").strip()
            if "/abs/" in raw_id:
                aid = raw_id.split("/abs/", 1)[1]
                ids.append(re.sub(r"v\d+$", "", aid))
        return total, ids

    excluded = {_normalize_code(c).replace("/", "_") for c in (exclude_codes or [])}
    rng = random.Random(seed)
    total, _ = _fetch(start=0, max_results=1)
    if total == 0:
        return []

    # arXiv API reliably paginates up to 10,000 results
    pool_size = min(total, 10000)
    k = min(num_papers, pool_size)

    # Small pool: fetch once and sample uniformly
    if pool_size <= 500:
        time.sleep(3)
        _, all_ids = _fetch(start=0, max_results=pool_size)
        candidates = [aid for aid in all_ids if aid.replace("/", "_") not in excluded]
        return rng.sample(candidates, min(k, len(candidates)))

    # Larger pool: pick random offsets and batch nearby offsets into <=100-item windows
    sampled = []
    seen = set(excluded)
    tried_offsets = set()

    for _ in range(5):
        needed = k - len(sampled)
        if needed <= 0:
            break
        remaining = [i for i in range(pool_size) if i not in tried_offsets]
        if not remaining:
            break
        draw_n = min(len(remaining), needed)
        drawn = rng.sample(remaining, draw_n)
        tried_offsets.update(drawn)

        targets = sorted(drawn)
        windows = []
        for idx in targets:
            if not windows or idx - windows[-1][0] >= 100:
                windows.append([idx, [idx]])
            else:
                windows[-1][1].append(idx)

        for win_start, idxs in windows:
            time.sleep(3)
            win_len = idxs[-1] - win_start + 1
            _, batch = _fetch(start=win_start, max_results=win_len)
            for idx in idxs:
                pos = idx - win_start
                if pos < len(batch):
                    aid = batch[pos]
                    slug = aid.replace("/", "_")
                    if slug not in seen:
                        seen.add(slug)
                        sampled.append(aid)

    rng.shuffle(sampled)
    return sampled[:k]


def download_batch(
    subfield,
    num_papers,
    cutoff_date="2026-01-01",
    out_dir=None,
    seed=None,
    skip_existing=True,
    exclude_existing=True,
):
    """Sample papers in ``subfield`` after ``cutoff_date`` and download their TeX sources."""
    base_dir = Path(__file__).resolve().parent
    out_dir = Path(out_dir) if out_dir else base_dir / "papers"

    exclude_codes = None
    if exclude_existing:
        old_papers = base_dir / "old_papers"
        exclude_dirs = [old_papers] if old_papers.is_dir() else []
        exclude_codes = _existing_slugs(out_dir, exclude_dirs=exclude_dirs)

    paper_codes = sample_papers(num_papers, subfield, cutoff_date, seed=seed, exclude_codes=exclude_codes)
    print(f"Sampled {len(paper_codes)} papers in {subfield}: {paper_codes}")

    results = []
    fetched = 0
    for idx, code in enumerate(paper_codes, 1):
        slug = _normalize_code(code).replace("/", "_")
        existing_txt = out_dir / slug / f"{slug}.txt"
        will_skip = skip_existing and existing_txt.is_file() and existing_txt.stat().st_size > 0
        print(f"\n[{idx}/{len(paper_codes)}] {'Skipping' if will_skip else 'Downloading'} {code}...")
        if not will_skip and fetched > 0:
            time.sleep(3)
        try:
            out_txt = download_arxiv_paper(code, out_dir=out_dir, skip_existing=skip_existing)
            if not will_skip:
                fetched += 1
            print(f"  Saved: {out_txt}")
            results.append({"code": code, "txt": out_txt, "skipped": will_skip, "error": None})
        except Exception as e:
            print(f"  Failed {code}: {e}")
            results.append({"code": code, "txt": None, "skipped": False, "error": str(e)})

    return results


def main():
    base_dir = Path(__file__).resolve().parent
    download_batch(
        subfield="math.CO",
        num_papers=10,
        cutoff_date="2026-09-01",
        out_dir=base_dir / "papers",
    )


if __name__ == "__main__":
    main()
