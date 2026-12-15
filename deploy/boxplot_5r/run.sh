#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."
p=deploy/boxplot_5r
base=results/runs/20261216_boxplot_5r
case "${1:-}" in 1|2|3|4) node="node$1";; *) echo "usage: $0 {1|2|3|4} [--dry-run]" >&2; exit 2;; esac
if (( $# > 2 )) || [[ $# == 2 && $2 != --dry-run ]]; then exit 2; fi
out="$base/$node"
sha256sum --quiet -c "$p/checksums.sha256"
command -v prlimit >/dev/null
test -x bin/main
# This solver prints usage with exit code 1, even for --help.
usage=$(bin/main --help 2>&1 || true)
[[ "$usage" == *Usage:* ]] || { echo "$usage" >&2; exit 1; }
args=(python3 -B bin/batch_runner.py --suite thread-compare --benchmark-set all
      --case-list "$p/$node.txt" --rounds 5 --timeout 1500 --memory-gb 24
      --output-dir "$out" --resume)
if [[ ${2:-} == --dry-run ]]; then exec "${args[@]}" --dry-run; fi
if [[ $node == node1 && ! -f $out/seeded ]]; then
    echo "Run python3 $p/manage.py seed after stopping the old boxplot first" >&2
    exit 1
fi
mkdir -p "$out"
exec 9>"$base/$node.lock"
flock -n 9 || { echo "$node already running" >&2; exit 1; }
{
    date -Is
    hostname
    LC_ALL=C lscpu
    free -h
    python3 --version
    sha256sum bin/main bin/batch_runner.py "$p/$node.txt"
} >> "$out/host.txt"
echo "$$" > "$base/$node.pid"
exec "${args[@]}"
