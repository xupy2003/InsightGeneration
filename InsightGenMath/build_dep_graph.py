import os
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from openai import OpenAI
from visualization import visualize_dep_graph


def build_dep_graph(
    input_txt,
    path_system_prompt,
    output_xml,
    api_provider="openai",
    model=None,
    reasoning_effort="xhigh",
    web_search=True,
    service_tier=None,
    **api_kwargs,
):
    system_prompt = Path(path_system_prompt).read_text(encoding="utf-8")
    paper_tex = Path(input_txt).read_text(encoding="utf-8")
    user_input = f"<paper>\n{paper_tex}\n</paper>"
    provider = api_provider.strip().lower()

    if provider == "openai":
        api_key = os.environ.get("OPENAI_API_KEY") or os.environ.get("OPEN_AI_API_KEY")
        client = OpenAI(api_key=api_key, timeout=3600)
        kwargs = dict(model=model or "gpt-6.3-astra", instructions=system_prompt, input=user_input)
        if reasoning_effort:
            kwargs["reasoning"] = {"effort": reasoning_effort}
        if web_search:
            kwargs["tools"] = [{"type": "web_search"}]
        if service_tier:
            kwargs["service_tier"] = service_tier
        kwargs.update(api_kwargs)
        resp = client.responses.create(**kwargs)
        output_text = resp.output_text
    elif provider == "anthropic":
        from anthropic import Anthropic

        api_key = os.environ.get("ANTHROPIC_API_KEY")
        client = Anthropic(api_key=api_key, timeout=3600)
        kwargs = dict(
            model=model or "claude-opus-5-5",
            max_tokens=api_kwargs.pop("max_tokens", 128000),
            cache_control={"type": "ephemeral"},
            system=system_prompt,
            messages=[{"role": "user", "content": user_input}],
        )
        if reasoning_effort:
            kwargs["thinking"] = {"type": "adaptive"}
            kwargs["output_config"] = {"effort": reasoning_effort}
        if web_search:
            kwargs["tools"] = [{"type": "web_search_20250305", "name": "web_search"}]
        if service_tier:
            kwargs["service_tier"] = service_tier
        kwargs.update(api_kwargs)
        with client.messages.stream(**kwargs) as stream:
            resp = stream.get_final_message()
        output_text = "".join(b.text for b in resp.content if b.type == "text")
    else:
        raise ValueError(f"Unsupported api_provider: {api_provider!r}. Expected 'openai' or 'anthropic'.")

    out_path = Path(output_xml)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(output_text, encoding="utf-8")
    print(f"Usage ({provider}/{kwargs['model']}): {resp.usage}")
    return resp


def build_dep_graph_batch(
    papers_dir=None,
    paper_codes=None,
    api_provider="anthropic",
    model_args=None,
    prompt_path=None,
    skip_existing=True,
    max_workers=1,
):
    """Build and visualize dependency graphs for already-downloaded papers in ``papers_dir``."""
    base_dir = Path(__file__).resolve().parent
    papers_dir = Path(papers_dir) if papers_dir else base_dir / "papers"
    prompt_path = Path(prompt_path) if prompt_path else base_dir / "prompt_gen_dependency_graph.txt"
    model_args = dict(model_args or {})
    api_provider = model_args.pop("api_provider", api_provider)

    if paper_codes is None:
        codes = sorted(
            d.name
            for d in papers_dir.iterdir()
            if d.is_dir() and (d / f"{d.name}.txt").is_file()
        )
    else:
        codes = [c.strip().removeprefix("arXiv:").replace("/", "_") for c in paper_codes]

    viz_lock = threading.Lock()

    def _run_one(slug):
        paper_dir = papers_dir / slug
        out_txt = paper_dir / f"{slug}.txt"
        out_xml = paper_dir / f"{slug}.xml"
        if not out_txt.is_file():
            raise FileNotFoundError(f"Missing downloaded TeX file: {out_txt}")

        if skip_existing and out_xml.is_file():
            print(f"[skip] {slug} -> {out_xml}", flush=True)
            return {
                "code": slug,
                "txt": out_txt,
                "xml": out_xml,
                "html": out_xml.with_suffix(".html"),
                "html_no_defs": out_xml.with_name(f"{out_xml.stem}_no_defs.html"),
                "skipped": True,
                "error": None,
            }

        print(f"[start] {slug}", flush=True)
        build_dep_graph(out_txt, prompt_path, out_xml, api_provider=api_provider, **model_args)
        with viz_lock:
            out_html, out_html_no_defs = visualize_dep_graph(out_xml)
        print(f"[done]  {slug} -> {out_xml} | {out_html} | {out_html_no_defs}", flush=True)
        return {
            "code": slug,
            "txt": out_txt,
            "xml": out_xml,
            "html": out_html,
            "html_no_defs": out_html_no_defs,
            "skipped": False,
            "error": None,
        }

    results = []
    if max_workers <= 1:
        for slug in codes:
            try:
                results.append(_run_one(slug))
            except Exception as e:
                print(f"[fail]  {slug}: {e}", flush=True)
                results.append({"code": slug, "txt": None, "xml": None, "html": None, "html_no_defs": None, "skipped": False, "error": str(e)})
        return results

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(_run_one, slug): slug for slug in codes}
        for fut in as_completed(futures):
            slug = futures[fut]
            try:
                results.append(fut.result())
            except Exception as e:
                print(f"[fail]  {slug}: {e}", flush=True)
                results.append({"code": slug, "txt": None, "xml": None, "html": None, "html_no_defs": None, "skipped": False, "error": str(e)})

    return results


def main():
    base_dir = Path(__file__).resolve().parent
    build_dep_graph_batch(
        papers_dir=base_dir / "papers",
        api_provider="openai",
        model_args={
            "model": "gpt-6.3-astra",
            "reasoning_effort": "xhigh",
            "web_search": True,
            "service_tier": None,
        },
        prompt_path=base_dir / "prompt_gen_dependency_graph.txt",
        skip_existing=True,
        max_workers=4,
    )


if __name__ == "__main__":
    main()
