#!/bin/bash
# Local (vLLM) backend: split a problem list over JOBS one-GPU jobs and submit them (student.sh).
# Qwen only; the OpenRouter backend needs no jobs (python generate.py --backend openrouter ..., in tmux).
#
#   MODEL=qwen PROBLEMS=problems/wf_all.txt ARM=baseline_local bash launch.sh
#   MODEL=qwen PROBLEMS=problems/wf_all.txt ARM=editorial_local GEN_ARGS="--guidance editorial" JOBS=8 bash launch.sh
#
# Problems are dealt round-robin, so each job gets every year and a mix of difficulty. The chunk files
# are kept under runs/<model>/<arm>/_jobs/<stamp>/. Resubmitting a chunk resumes it.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
: "${MODEL:?set MODEL=qwen}" "${PROBLEMS:?set PROBLEMS=<list file>}"
ARM=${ARM:-baseline_local}   # local runs get their own arm: an arm never mixes backends
RUNS=${RUNS:-10}
JOBS=${JOBS:-8}
STAMP=$(date +%Y%m%d_%H%M%S)
CHUNKS=runs/$MODEL/$ARM/_jobs/$STAMP
mkdir -p "$CHUNKS" logs
grep -v '^[[:space:]]*#' "$PROBLEMS" | sed '/^[[:space:]]*$/d' \
  | awk -v n="$JOBS" -v d="$CHUNKS" '{ printf "%s\n", $1 > sprintf("%s/chunk%02d.txt", d, (NR - 1) % n) }'
for f in "$CHUNKS"/chunk*.txt; do
  id=$(env MODEL="$MODEL" PROBLEMS="$PWD/$f" ARM="$ARM" RUNS="$RUNS" GEN_ARGS="${GEN_ARGS:-}" STUDENT_DIR="$PWD" \
       sbatch --parsable --export=ALL --account="${SBATCH_ACCOUNT:?set SBATCH_ACCOUNT}" \
              --job-name="ie_${MODEL}_${ARM}" student.sh)
  echo "$id $f ($(wc -l < "$f") problems)"
done
