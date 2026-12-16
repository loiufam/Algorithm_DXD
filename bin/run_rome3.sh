#!/usr/bin/env bash
set -euo pipefail

usage() {
    echo "Usage: $0 {DXD|DXD-Threshold|Hybrid} [--dry-run]" >&2
    exit 2
}

[[ $# == 1 || ( $# == 2 && $2 == --dry-run ) ]] || usage
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."

case "${1,,}" in
    dxd)
        algorithm=dxd
        options=(--dxd-threads 16)
        ;;
    dxd-threshold|dxd_threshold)
        algorithm=dxd_threshold
        options=(--dxd-threshold-threads 16 --threshold-ratio 0.5)
        ;;
    hybrid)
        algorithm=hybrid
        options=(--hybrid-threads 16 --hybrid-engine runtime --threshold-ratio 0.5)
        command -v prlimit >/dev/null || { echo "Hybrid requires prlimit" >&2; exit 1; }
        ;;
    *) usage ;;
esac

command -v python3 >/dev/null || { echo "python3 required" >&2; exit 1; }
[[ -x bin/main && -r bin/run_ec_solver_experiment.py ]] || {
    echo "Check bin/main and bin/run_ec_solver_experiment.py" >&2
    exit 1
}
compgen -G 'data/benchmarks/rome3/*.txt' >/dev/null || {
    echo "No .txt cases in data/benchmarks/rome3" >&2
    exit 1
}

export OMP_NUM_THREADS=16 OMP_THREAD_LIMIT=16 OMP_DYNAMIC=FALSE
export OMP_PROC_BIND=FALSE OMP_MAX_ACTIVE_LEVELS=1

name="rome3_${algorithm}_t16"
cmd=(python3 -u bin/run_ec_solver_experiment.py
    --input-dir data/benchmarks/rome3
    --algorithms "$algorithm" "${options[@]}"
    --workers 1 --solver-time-limit 1500 --memory-limit-mib 40960
    --skip-model-size --result-dir "results/$name")

if [[ ${2:-} == --dry-run ]]; then
    printf '%q ' "${cmd[@]}"
    printf '\n'
    exit 0
fi

mkdir -p logs
log="$PWD/logs/${name}_$(date +%Y%m%d_%H%M%S)_$$.log"
nohup "${cmd[@]}" </dev/null >"$log" 2>&1 &
printf 'PID: %s\nLog: %s\nResults: %s\n' "$!" "$log" "$PWD/results/$name"
