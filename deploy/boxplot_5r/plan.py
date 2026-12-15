"""Reproduce the frozen assignment from the December 4 pilot. Run in a new directory."""
import csv
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "bin"))
import batch_runner as br


def history(group, variant):
    path = br.DEFAULT_RESULTS_ROOT / f"20261204_dxd_{group}" / f"runs_{variant}.csv"
    with path.open(newline="") as stream:
        return {r["instance"]: r for r in csv.DictReader(stream)}


def seconds(t8, t1):
    if t8["status"] == "timeout":
        return 5 * 1500
    a, b = [max(0.001, float(r["wall_time_s"])) for r in (t8, t1)]
    return 5 * sum(min(1500, a * (b / a) ** (i / 3)) for i in range(4))


def main(out):
    cases = br.select_benchmarks(br.read_manifest(), "all", None)
    pairs = [(history("multi-thread", v), history("single-thread_retry", v))
             for v in br.THREAD_COMPARE_ALGORITHMS]
    costs = {c.instance: sum(seconds(a[c.instance], b[c.instance]) for a, b in pairs)
             for c in cases}
    # First 37 cases already complete at snapshot. Reserve through first kts21 locally.
    owner = {c.instance: 1 for c in cases[:44]}
    load = {1: 86400 + sum(costs[c.instance] for c in cases[37:44]), 2: 0, 3: 0, 4: 0}
    for c in sorted(cases[44:], key=lambda c: -costs[c.instance]):
        node = min(load, key=load.get)
        owner[c.instance] = node
        load[node] += costs[c.instance]
    out.mkdir(parents=True, exist_ok=True)
    with (out / "assignment.csv").open("x", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(["instance", "category", "node", "estimated_remaining_s"])
        for i, c in enumerate(cases):
            writer.writerow([c.instance, c.category, owner[c.instance],
                             0 if i < 37 else round(costs[c.instance], 3)])
    for node in load:
        names = [c.instance for c in cases if owner[c.instance] == node]
        with (out / f"node{node}.txt").open("x") as stream:
            stream.writelines(n + "\n" for n in names)
        print(node, len(names), len(names)*60, (load[node] / 86400) - (node == 1))


if __name__ == "__main__":
    main(Path(sys.argv[1]))
