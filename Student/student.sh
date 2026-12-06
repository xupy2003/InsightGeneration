#!/bin/bash
#SBATCH --job-name=ie_student
#SBATCH --output=logs/%x_%j.out
#SBATCH --error=logs/%x_%j.out
#SBATCH --nodes=1
#SBATCH --ntasks-per-node=1
#SBATCH --gres=gpu:1
#SBATCH --cpus-per-task=8
#SBATCH --mem=96G
#SBATCH --time=2-00:00:00
#SBATCH --partition=ailab
# One local (vLLM) student job on one GPU: every run of every problem in $PROBLEMS (generate.py
# resumes, so the same job can simply be submitted again after a timeout). Submitted by launch.sh with
#   MODEL=qwen PROBLEMS=<list file> ARM=<label> RUNS=<n> [GEN_ARGS="--guidance editorial ..."]
# Only models with local weights run here (Qwen); Gemma runs through OpenRouter (generate.py, login node).
set -eo pipefail
cd "${STUDENT_DIR:-${SLURM_SUBMIT_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}}" || exit 1
[ -f generate.py ] || { echo "no generate.py in $PWD"; exit 1; }
: "${MODEL:?set MODEL}" "${PROBLEMS:?set PROBLEMS}"
case "$MODEL" in
  qwen) ENV=qwen ;;
  *) echo "MODEL $MODEL has no local weights; run it with generate.py --backend openrouter"; exit 1 ;;
esac
source "${CONDA_SH:?set CONDA_SH to the conda profile script (etc/profile.d/conda.sh)}"
conda activate "${CONDA_ENV:-$ENV}"
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
export VLLM_USE_FLASHINFER_SAMPLER=0   # ailab nodes lack curand.h for FlashInfer's JIT sampler
ulimit -s unlimited || true            # judged programs inherit it: deep recursion behaves as on the login node
echo "job ${SLURM_JOB_ID:-local} on $(hostname): $MODEL ${ARM:-baseline} $PROBLEMS runs=${RUNS:-10} ${GEN_ARGS:-}"
# GEN_ARGS is split on spaces on purpose (extra generate.py flags)
# shellcheck disable=SC2086
python3 generate.py --backend vllm --model "$MODEL" --problems "$PROBLEMS" --runs "${RUNS:-10}" --arm "${ARM:-baseline_local}" ${GEN_ARGS:-}
