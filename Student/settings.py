"""Fixed settings of the student harness: the students, their sampling and budgets, the backends, paths.

Students (2026-12-03): Qwen3.6-35B-A3B and Gemma-4-31B-it. Sampling follows each model card, and every
value here can be overridden on the command line of generate.py; each run record stores what it used.
Gemma 4 31B replaced Muse-Glimmer-30B on 2026-12-03: Muse's only long-output provider on OpenRouter
(Together) stops every generation at 32,768 tokens whatever max_tokens says, which truncated 410 of
899 baseline runs (kept in runs_archive/muse_together32k/).

  * Qwen3.6-35B-A3B: temperature 1.0, top_p 0.95, top_k 20, min_p 0, presence_penalty 0. The card's
    "thinking mode for precise coding tasks" preset (the same at temperature 0.6) fell into endless
    repetition loops in the code review: 4 of 5 smoke runs on 2011/E hit the budget without an answer,
    locally (bf16) and on OpenRouter (fp8). Temperature 1.0 ran 24 runs on 3 problems without a loop
    (runs_sampling/, 2026-12-03): 8/12 AC with presence_penalty 0 against 7/12 with the card's
    general-task presence_penalty 1.5, so presence_penalty stays 0 (the card warns it can cost some
    performance). Thinking has no effort levels; reasoning.effort changes nothing (checked 2026-12-03).
  * Gemma-4-31B-it: the card's sampling (temperature 1.0, top_p 0.95, top_k 64) with thinking on
    (enable_thinking; sent as reasoning.enabled). Thinking has no effort levels. The chat template adds
    no default system text: with thinking on it opens a system turn holding only <|think|>.

Budgets. The user's rule is "think up to the native context window". Locally (vLLM) that is exactly
max_tokens = context - prompt tokens. OpenRouter's providers cap the output at 90% of the window
(235,929 of 262,144 for both), so there the budget is that cap whenever the prompt
leaves more room than it, which is always the case for these prompts.

Backends:
  * openrouter -- both students; providers pinned per model (below) and recorded per run.
  * vllm       -- local weights on one H200 (Qwen only; Gemma's weights are not downloaded).
"""
import os
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent                          # the InsightEngine repository root
AGENTV3 = HERE / "agentv3"                  # the archive loader, problem message and judge: agentv3's, copied byte for byte
# The ICPC WF archive and the local weights: data/ICPC_WF and models/ in the repository (symlinks on della),
# unless WF_ARCHIVE or MODELS_DIR says otherwise (see env.example.sh at the repository root).
WF_ARCHIVE = Path(os.environ.get("WF_ARCHIVE") or REPO / "data" / "ICPC_WF")
MODELS_DIR = Path(os.environ.get("MODELS_DIR") or REPO / "models")
RUNS_DIR = HERE / "runs"
OPENROUTER_KEY_FILE = REPO / "apikey"       # InsightEngine/apikey; OPENROUTER_API_KEY overrides

RUNS = 10

MODELS = {
    "qwen": {
        "name": "Qwen3.6-35B-A3B",
        "hf": "Qwen/Qwen3.6-35B-A3B",
        "context": 262144,
        "path": MODELS_DIR / "Qwen3.6-35B-A3B",
        "env": "qwen",
        "sampling": {"temperature": 1.0, "top_p": 0.95, "top_k": 20, "min_p": 0.0,
                     "presence_penalty": 0.0, "repetition_penalty": 1.0},
        "sampling_source": "Qwen3.6 card's coding preset at temperature 1.0 (0.6 loops; runs_sampling/, 2026-12-03)",
        "openrouter": {
            "id": "qwen/qwen3.6-35b-a3b",
            "max_tokens": 235929,
            "reasoning": {"enabled": True},
            "seed": True,
            # the fp8 endpoints that allow 235,929 output tokens and support seed and top_k
            # (none serves bf16; Darkbloom is fp4, DeepInfra/PrimeIntellect/Venice cap the output at 65,536)
            "provider": {"only": ["ambient", "coreweave", "akashml"], "quantizations": ["fp8"],
                         "require_parameters": True},
        },
    },
    "gemma": {
        "name": "Gemma-4-31B-it",
        "hf": "google/gemma-4-31B-it",
        "context": 262144,
        "path": None,                       # weights not downloaded (Apache-2.0, not gated, ~62 GB bf16)
        "env": None,
        "sampling": {"temperature": 1.0, "top_p": 0.95, "top_k": 64},
        "sampling_source": "Gemma 4 model card: temperature 1.0, top_p 0.95, top_k 64; thinking on",
        "openrouter": {
            "id": "google/gemma-4-31b-it",
            "max_tokens": 235929,
            "reasoning": {"enabled": True},
            "seed": True,
            # the fp8 endpoints that allow 235,929 output tokens and support seed and top_k, both checked
            # past 32,768 output tokens on 2026-12-03 (none serves bf16 at that cap; CoreWeave and NextBit
            # are fp4; DeepInfra's plain fp8 and turbo endpoints cap the output at 16,384)
            "provider": {"only": ["parasail/fp8", "deepinfra/fp8/priority"], "quantizations": ["fp8"],
                         "require_parameters": True},
        },
    },
}

# vLLM engine settings (backend vllm). KV cache in the model dtype (not fp8): these runs define
# baseline numbers, so nothing is quantized beyond what the checkpoint ships.
ENGINE = {
    "dtype": "auto",
    "kv_cache_dtype": "auto",
    "mamba_ssm_cache_dtype": "float32",
    "gpu_memory_utilization": 0.9,
    "max_num_seqs": 128,
    "max_cudagraph_capture_size": 128,
    "enable_chunked_prefill": True,
    "async_scheduling": True,
}

JUDGE_WORKERS = 4       # judge processes (judging.py) working through finished runs while generation goes on
API_CONCURRENCY = 16    # OpenRouter requests in flight
