"""Migrate local data and audit or merge the four fixed 5-repeat shards."""
import argparse
import csv
import json
import math
import sys
import tempfile
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "bin"))
import batch_runner as br

BASE = br.DEFAULT_RESULTS_ROOT / "20261216_boxplot_5r"
OLD = br.DEFAULT_RESULTS_ROOT / "20261215_boxplot"
ALGS = br.THREAD_COMPARE_ALGORITHMS
THREADS = tuple(map(str, br.THREAD_COMPARE_THREADS))
REPS = tuple("12345")
FIELDS = (*br.FIELDS, "stdout_tail")
PARAMS = {"suite": "thread-compare", "rounds": 5, "timeout_s": 1500, "memory_gb": 24}


def require(ok, msg):
    if not ok:
        raise SystemExit(msg)


def read(path):
    with path.open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        for r in reader:
            require(None not in r and all(r.get(k) is not None for k in FIELDS),
                    f"{path}:{reader.line_num} incomplete row")
            yield r


def write(path, rows):
    with path.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def assignments():
    catalog = br.select_benchmarks(br.read_manifest(), "all", None)
    with (HERE / "assignment.csv").open(newline="") as stream:
        rows = list(csv.DictReader(stream))
    require(len(rows) == len(catalog) == 716, "expected 716 cases")
    require([r["instance"] for r in rows] == [c.instance for c in catalog],
            "assignment differs from manifest")
    nodes = {}
    for i in "1234":
        names = (HERE / f"node{i}.txt").read_text().splitlines()
        require(names == [r["instance"] for r in rows if r["node"] == i],
                f"node{i} case list changed")
        nodes[i] = set(names)
    require(sum(map(len, nodes.values())) == 716, "invalid partition")
    return nodes


def check_row(r, alg, names):
    n, v, t, rep = br.row_key(r)
    require(n in names and v == alg == r["solver"] and t in THREADS and rep in REPS
            and r["suite"] == "thread-compare" and r["stats_mode"] == "0",
            f"wrong shard or configuration: {br.row_key(r)}")
    if r["inherited_timeout"] == "1":
        require(r["status"] == "timeout", f"invalid inherited row: {br.row_key(r)}")
    else:
        require(r["inherited_timeout"] == "0" and r["memory_gb"] == "24",
                f"invalid memory/flags: {br.row_key(r)}")
    if r["status"] == "success":
        require(r["solutions"] and r["time_s"] and math.isfinite(float(r["time_s"]))
                and float(r["time_s"]) >= 0, f"invalid success: {br.row_key(r)}")


def seed(old, base, names):
    target = base / "node1"
    require(not target.exists(), f"{target} exists. Resume directly, do not reseed.")
    base.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=base) as tmp:
        for alg in ALGS:
            raw = f"runs_{alg}.csv"
            valid = {}
            for r in read(old / raw):
                if (r["instance"] not in names or r["repeat"] not in REPS
                        or r["inherited_timeout"] != "0"
                        or r["status"] not in ("success", "timeout")):
                    continue
                check_row(r, alg, names)
                require(br.row_key(r) not in valid, f"duplicate: {br.row_key(r)}")
                valid[br.row_key(r)] = r
            # Recreate the five-round timeout cascade on resume, even when
            # repeats 6..10 had successes and the old run tried smaller T.
            keep = []
            for n in sorted(names):
                for t in THREADS:
                    group = [valid[n, alg, t, p] for p in REPS if (n, alg, t, p) in valid]
                    keep.extend(group)
                    if len(group) == 5 and all(r["status"] == "timeout" for r in group):
                        break
            write(Path(tmp) / raw, keep)
            print(alg, len(keep), "actual rows retained")
        (Path(tmp) / "seeded").write_text(str(old.resolve()) + "\n")
        Path(tmp).rename(target)


def collect(base, nodes, merge):
    all_rows = {a: [] for a in ALGS}
    configs = {}
    for i, names in nodes.items():
        folder = base / f"node{i}"
        found = {}
        if merge:
            config = json.loads((folder / "config.json").read_text())
            require(all(config.get(k) == v for k, v in PARAMS.items())
                    and config["benchmarks"] == len(names), f"node{i}: wrong config")
            configs[i] = config
        for alg in ALGS:
            raw = folder / f"runs_{alg}.csv"
            if not raw.exists() and not merge:
                continue
            for r in read(raw):
                check_row(r, alg, names)
                key = br.row_key(r)
                require(key not in found or (not merge and found[key]["status"] == "memout"),
                        f"node{i}: duplicate {key}")
                found[key] = r
                if merge:
                    all_rows[alg].append(r)
        print(f"node{i}: {len(found)}/{len(names)*60}", Counter(r["status"] for r in found.values()))
        if not merge:
            continue
        for n in sorted(names):
            for alg in ALGS:
                cascade = False
                for t in THREADS:
                    keys = [(n, alg, t, p) for p in REPS]
                    for key in keys:
                        require(key in found, f"node{i}: missing {key}")
                        require((found[key]["inherited_timeout"] == "1") == cascade,
                                f"node{i}: invalid cascade {key}")
                    cascade = all(found[k]["status"] == "timeout" for k in keys)
    if not merge:
        return
    rows = [row for group in all_rows.values() for row in group]
    br.apply_solution_checks(rows)
    for r in rows:
        require(r["status"] in ("success", "timeout", "memout"),
                f"{br.row_key(r)}: {r['status']} {r['error']}")
    target = base / "merged"
    require(not target.exists(), f"{target} exists, archive it before merging again")
    with tempfile.TemporaryDirectory(dir=base) as tmp:
        paths = []
        for alg, group in all_rows.items():
            path = Path(tmp) / f"runs_{alg}.csv"
            write(path, group)
            paths.append(path)
        br.write_summary(paths, Path(tmp) / "summary.csv")
        br.write_combined_results(paths, Path(tmp) / "runs.csv")
        (Path(tmp) / "assignment.csv").write_bytes((HERE / "assignment.csv").read_bytes())
        (Path(tmp) / "config.json").write_text(json.dumps(
            dict(PARAMS, benchmarks=716, shards=configs), indent=2) + "\n")
        Path(tmp).rename(target)
    print(target, len(rows), Counter(r["status"] for r in rows))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["seed", "status", "merge"])
    parser.add_argument("--base", type=Path, default=BASE)
    parser.add_argument("--old", type=Path, default=OLD)
    args = parser.parse_args()
    shards = assignments()
    if args.action == "seed":
        seed(args.old, args.base, shards["1"])
    else:
        collect(args.base, shards, args.action == "merge")
