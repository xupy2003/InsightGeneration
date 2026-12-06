#!/usr/bin/env bash
# Run start mode (start.py) over a list of problems for one student, and rerun it until every chain on the
# list has finished: a chain stopped by an API error or a bug resumes where it stopped on the next pass.
# Stops when every chain is terminal (solved, rounds_done, not_target), or after STALLS passes in a row
# that changed no chain's files.
#
#   cd Engine && bash start_batch.sh qwen runs/start/lists/qwen_baseline0.txt 12 [more start.py options]
#
# Environment: RUNS_DIR (default runs/start), PASSES (30), STALLS (3), WAIT (seconds between passes, 600), PY.
# Output in RUNS_DIR: <student>.batch.log (one line per pass), <student>.batch.out (start.py's status
# lines), <student>.batch.err (start.py's log); every chain also logs to its own start.log.
set -u
cd "$(dirname "$0")"
if [ $# -lt 2 ]; then
    echo "usage: bash start_batch.sh <student> <problem list> [pairs] [start.py options]" >&2
    exit 2
fi
student=$1; list=$2; pairs=${3:-4}
shift $(( $# < 3 ? $# : 3 ))
RUNS_DIR=${RUNS_DIR:-runs/start}
PASSES=${PASSES:-30}; STALLS=${STALLS:-3}; WAIT=${WAIT:-600}
PY=${PY:-python3}   # a Python with tokenizers and openai
source ../env.sh >/dev/null 2>&1
mkdir -p "$RUNS_DIR"
log=$RUNS_DIR/$student.batch.log

# "<chains not finished> <hash of every chain file except logs>"
fingerprint() {
    "$PY" - "$RUNS_DIR/$student" "$list" <<'EOF'
import hashlib, json, sys
from pathlib import Path
root, lst = Path(sys.argv[1]), Path(sys.argv[2])
slugs = [s.strip() for s in lst.read_text().splitlines() if s.strip() and not s.lstrip().startswith("#")]
h, left = hashlib.sha1(), 0
for slug in slugs:
    d = root / slug.replace("/", "_")
    st = d / "state.json"
    try:
        done = json.loads(st.read_text())["status"] in ("solved", "rounds_done", "not_target")
    except (OSError, ValueError, KeyError):
        done = False
    left += not done
    for f in sorted(d.rglob("*")) if d.is_dir() else []:
        if f.is_file() and f.suffix != ".log":
            h.update(f"{f.relative_to(root)} {f.stat().st_size}\n".encode())
print(left, h.hexdigest()[:12])
EOF
}

total=$(grep -cv '^[[:space:]]*\(#\|$\)' "$list")
read -r left prev < <(fingerprint)
echo "$(date '+%F %T %Z') $student: $total chains in $list, $left not finished, pairs $pairs, options: $*" >> "$log"
stall=0
for pass in $(seq 1 "$PASSES"); do
    echo "$(date '+%F %T %Z') pass $pass: start" >> "$log"
    "$PY" start.py --student "$student" --problems-file "$list" --pairs "$pairs" --runs-dir "$RUNS_DIR" "$@" \
        >> "$RUNS_DIR/$student.batch.out" 2>> "$RUNS_DIR/$student.batch.err"
    read -r left fp < <(fingerprint)
    echo "$(date '+%F %T %Z') pass $pass: done, $left of $total chains not finished" >> "$log"
    if [ "$left" -eq 0 ]; then
        echo "$(date '+%F %T %Z') all chains finished" >> "$log"
        exit 0
    fi
    if [ "$fp" = "$prev" ]; then stall=$((stall + 1)); else stall=0; fi
    prev=$fp
    if [ "$stall" -ge "$STALLS" ]; then
        echo "$(date '+%F %T %Z') no chain changed in $STALLS passes: stopped (see $student.batch.err)" >> "$log"
        exit 1
    fi
    sleep "$WAIT"
done
echo "$(date '+%F %T %Z') $PASSES passes done, $left chains not finished" >> "$log"
exit 1
