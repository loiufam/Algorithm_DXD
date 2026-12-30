#!/usr/bin/env python3
"""Small correctness tests for runtime Hybrid, DXD BFS, and ETT lifecycle."""

from __future__ import annotations

import csv
import math
import re
import subprocess
import tempfile
from itertools import combinations
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
EXECUTABLE = ROOT / "bin" / "main"
SOLUTIONS = re.compile(
    r"^Solutions(?: \(scientific\))?:\s*(\S+)", re.MULTILINE
)
ETT_BUILDS = re.compile(r"^Hybrid ETT Build Calls:\s*(\d+)", re.MULTILINE)
DXD_BFS_CALLS = re.compile(r"^DXD BFS Calls:\s*(\d+)", re.MULTILINE)
HYBRID_BFS_CALLS = re.compile(r"^Hybrid BFS Calls:\s*(\d+)", re.MULTILINE)
HYBRID_ETT_CALLS = re.compile(r"^Hybrid ETT Calls:\s*(\d+)", re.MULTILINE)
HYBRID_DYN_QUERIES = re.compile(
    r"^Hybrid Dyn Query Calls:\s*(\d+)", re.MULTILINE
)
HYBRID_COMPONENT_QUERIES = re.compile(
    r"^Hybrid Component Query Calls:\s*(\d+)", re.MULTILINE
)
DYN_DECREMENTS = re.compile(
    r"^Hybrid Dyn Decrement Calls:\s*(\d+)", re.MULTILINE
)
DYN_INCREMENTS = re.compile(
    r"^Hybrid Dyn Increment Calls:\s*(\d+)", re.MULTILINE
)
MAX_BLOCKS = re.compile(r"^Max Blocks:\s*(\d+)", re.MULTILINE)
INITIAL_BFS_COMPONENTS = re.compile(
    r"^Hybrid Initial BFS Components:\s*(\d+)", re.MULTILINE
)
HYBRID_REPLACEMENT_SCANS = re.compile(
    r"^Hybrid Er Sum:\s*(\d+)", re.MULTILINE
)
HYBRID_TREE_CUTS = re.compile(
    r"^Hybrid Tree Edge Cuts:\s*(\d+)", re.MULTILINE
)
HYBRID_TREE_LINKS = re.compile(
    r"^Hybrid Tree Edge Links:\s*(\d+)", re.MULTILINE
)
CACHE_HITS = re.compile(
    r"^CC Stats Cache Hits:\s*(\d+)", re.MULTILINE
)
CACHE_QUERIES = re.compile(
    r"^CC Stats Cache Queries:\s*(\d+)", re.MULTILINE
)
CACHE_HIT_RATE = re.compile(
    r"^CC Stats Cache Hit Rate:\s*([\d.eE+-]+)", re.MULTILINE
)
ROWS = re.compile(r"^rows:\s*(\d+)", re.MULTILINE)
COLS = re.compile(r"^cols:\s*(\d+)", re.MULTILINE)
DXD_INITIAL_BLOCKS = re.compile(
    r"^DXD Initial Blocks:\s*(\d+)", re.MULTILINE
)
DXD_STOP_THRESHOLD = re.compile(
    r"^DXD Stop Threshold:\s*(\d+)", re.MULTILINE
)
HYBRID_INITIAL_BLOCKS = re.compile(
    r"^Hybrid Initial Blocks:\s*(\d+)", re.MULTILINE
)
HYBRID_STOP_THRESHOLD = re.compile(
    r"^Hybrid Stop Threshold:\s*(\d+)", re.MULTILINE
)
CASES = (
    "data/benchmarks/graphs_set/AttMpls.txt",
    "data/benchmarks/graphs_set/Chinanet.txt",
    "data/benchmarks/dominoes_set/dominoes_8x8.txt",
    "test/parallel_components.ec",
    "test/dyn_path.ec",
    "data/benchmarks/set_partition_set/sppnw36.txt",
)


def run(
    algorithm: str,
    case: str,
    extra: list[str],
    threads: int | None = 1,
) -> str:
    command = [
        str(EXECUTABLE),
        "-a",
        algorithm,
        "-i",
        str(ROOT / case),
        *(["-t", str(threads)] if threads is not None else []),
        "--time-limit",
        "60",
        "--skip-dnnf-size",
        *extra,
    ]
    completed = subprocess.run(
        command,
        cwd=ROOT,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=90,
    )
    output = completed.stdout + completed.stderr
    if completed.returncode != 0:
        raise AssertionError(
            f"{algorithm} failed on {case}:\n{output[-2000:]}"
        )
    match = SOLUTIONS.search(output)
    if not match:
        raise AssertionError(
            f"{algorithm} produced no solution count on {case}:\n"
            f"{output[-2000:]}"
        )
    return output


def assert_cache_statistics(output: str, label: str) -> None:
    hits_match = CACHE_HITS.search(output)
    queries_match = CACHE_QUERIES.search(output)
    rate_match = CACHE_HIT_RATE.search(output)
    assert hits_match is not None, label
    assert queries_match is not None, label
    assert rate_match is not None, label
    hits = int(hits_match.group(1))
    queries = int(queries_match.group(1))
    expected_rate = hits / queries if queries else 0.0
    assert hits <= queries, label
    assert abs(float(rate_match.group(1)) - expected_rate) <= 1e-6, label
    assert output.rfind("CC Stats Cache Hit Rate:") > output.find("Time:"), label


def check_shared_threshold() -> None:
    # Two 2x2 components. At ratio 1/4 each area equals the cutoff.
    with tempfile.TemporaryDirectory() as temp_dir:
        case = Path(temp_dir) / "split.txt"
        case.write_text("4 4\n1 1\n2 1 2\n1 3\n2 3 4\n")
        for algorithm in ("dxd", "ddxd", "hybrid"):
            for ratio, expected in ((None, 1), ("0", 0), ("0.25", 4), ("0.26", 5)):
                extra = ["--enable-cc-stats"]
                if ratio is not None:
                    extra.extend(["--threshold-ratio", ratio])
                output = run(algorithm, str(case), extra)
                assert int(re.search(r"Stop Threshold: (\d+)", output)[1]) == expected
                assert SOLUTIONS.search(output)[1] == "1"
                if algorithm == "dxd" and ratio in ("0.25", "0.26"):
                    calls = int(DXD_BFS_CALLS.search(output)[1])
                    assert calls == (3 if expected == 4 else 1), output
    for threads in (1, 2, 8, 16):
        output = run("ddxd", "data/benchmarks/dominoes_set/dominoes_8x8.txt",
                     ["--pure-dyndxd", "--dyndxd-projected", "--enable-cc-stats"], threads)
        assert SOLUTIONS.search(output)[1] == "12988816"
        assert "DynDXD Stop Threshold: 11" in output
    # An incomplete ETT partition must not contribute a product of counts.
    output = run("ddxd", "data/benchmarks/dominoes_set/dominoes_10x10.txt",
                 ["--pure-dyndxd", "--dyndxd-projected"], threads=2)
    assert SOLUTIONS.search(output)[1] == "258584046368"
    print("PASS shared initial area threshold and parallel DynDXD rollback")


def check_dxz_pool_growth() -> None:
    # Partitions of 15 columns into sets of size 1, 2 or 3. The original DXZ
    # search builds 106,095 decisions, crossing the 65,536-node chunk boundary.
    rows = [
        row for width in (1, 2, 3) for row in combinations(range(1, 16), width)
    ]
    with tempfile.TemporaryDirectory() as temp_dir:
        case = Path(temp_dir) / "dxz_pool_growth.txt"
        case.write_text(
            f"15 {len(rows)}\n"
            + "".join(f"{len(row)} {' '.join(map(str, row))}\n" for row in rows),
            encoding="utf-8",
        )
        for flags in ([], ["-t", "16"], ["--threads", "8"], ["--threads=4"]):
            output = run("dxz", str(case), ["--enable-cc-stats", *flags], threads=None)
            assert re.search(r"^Parallel threads: 1$", output, re.MULTILINE), output
            assert SOLUTIONS.search(output).group(1) == "341185496", output
            assert re.search(r"^ZDD Size: 106095$", output, re.MULTILINE), output
            assert "nodes_allocated=106095 " in output, output
            assert_cache_statistics(output, "dxz_pool_growth")


def check_dense_residual() -> None:
    # Choosing column 1 disconnects two interleaved sets of five columns.
    # Duplicate rows are distinct decisions, including the two bridge rows.
    rows = [(1,), (1, 2, 11), (1, 2, 11)]
    for group in (range(2, 12, 2), range(3, 12, 2)):
        for width in (1, 2, 3):
            rows.extend(combinations(group, width))
    rows.extend([(2,), (3,)] * 6)
    with tempfile.TemporaryDirectory() as temp_dir:
        case = Path(temp_dir) / "dense_bridge.txt"
        case.write_text(
            f"11 {len(rows)}\n"
            + "".join(f"{len(row)} {' '.join(map(str, row))}\n" for row in rows),
            encoding="utf-8",
        )
        reference = run("dxd", str(case), ["--dxd-threshold"])
        assert SOLUTIONS.search(reference).group(1) == "18132"
        for threads in (1, 4):
            for ratio in ("0", "0.5", "1"):
                output = run(
                    "hybrid", str(case),
                    ["--enable-cc-stats", "--threshold-ratio", ratio],
                    threads=threads,
                )
                assert SOLUTIONS.search(output).group(1) == "18132"
                assert (int(HYBRID_DYN_QUERIES.search(output).group(1)) > 0) == (ratio != "1")
                assert int(HYBRID_INITIAL_BLOCKS.search(output).group(1)) == 1
                assert (int(re.search(r"Hybrid Split Events: (\d+)", output)[1]) > 0) == (ratio != "1")
                states = int(re.search(r"Hybrid Residual Mask States: (\d+)", output)[1])
                assert (states > 0) == (ratio != "0")
                assert_cache_statistics(output, str(case))
    print("PASS dynamic splits and dense residuals")


def main() -> int:
    check_shared_threshold()
    check_dense_residual()
    check_dxz_pool_growth()
    for case in CASES:
        dxd_output = run("dxd", case, [])
        dxd_parallel_output = run("dxd", case, [], threads=8)
        dxd_threshold_output = run(
            "dxd",
            case,
            ["--dxd-threshold", "--threshold-ratio", "0.5"],
        )
        dxd_threshold_parallel_output = run(
            "dxd",
            case,
            ["--dxd-threshold", "--threshold-ratio", "0.5"],
            threads=8,
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            decision_log = Path(temp_dir) / "decisions.log"
            legacy_decision_log = Path(temp_dir) / "legacy_decisions.log"
            hybrid_output = run(
                "hybrid",
                case,
                [
                    "--hybrid-runtime-policy",
                    "--threshold-ratio",
                    "0.5",
                    "--enable-cc-stats",
                    "--hybrid-decision-log",
                    str(decision_log),
                ],
            )
            with decision_log.open(encoding="utf-8", newline="") as stream:
                decisions = list(csv.DictReader(stream))
            legacy_output = run(
                "hybrid",
                case,
                [
                    "--hybrid-engine",
                    "legacy",
                    "--threshold-ratio",
                    "0.5",
                    "--enable-cc-stats",
                    "--hybrid-decision-log",
                    str(legacy_decision_log),
                ],
            )
            with legacy_decision_log.open(
                encoding="utf-8", newline=""
            ) as stream:
                legacy_decisions = list(csv.DictReader(stream))
        counts = [
            SOLUTIONS.search(output).group(1)
            for output in (
                dxd_output,
                dxd_parallel_output,
                dxd_threshold_output,
                dxd_threshold_parallel_output,
                hybrid_output,
                legacy_output,
            )
        ]
        assert len(set(counts)) == 1, (case, counts)
        for normal_output in (
            dxd_output,
            dxd_parallel_output,
            dxd_threshold_output,
            dxd_threshold_parallel_output,
        ):
            assert "Max Blocks:" not in normal_output, case
            assert "DXD BFS Calls:" not in normal_output, case
            assert "DXD Multi Splits:" not in normal_output, case
            assert "DXD Threshold Stops:" not in normal_output, case
        assert "Hybrid Runtime Policy: 1" in hybrid_output
        assert (
            "Hybrid Decomposition Strategy: "
            "per-block-incidence-bfs-dyn-cost"
        ) in hybrid_output, case
        build_match = ETT_BUILDS.search(hybrid_output)
        assert build_match is not None, case
        max_blocks_match = MAX_BLOCKS.search(hybrid_output)
        initial_bfs_match = INITIAL_BFS_COMPONENTS.search(hybrid_output)
        bfs_match = HYBRID_BFS_CALLS.search(hybrid_output)
        assert max_blocks_match is not None, case
        assert initial_bfs_match is not None, case
        assert bfs_match is not None, case
        assert int(max_blocks_match.group(1)) >= int(
            initial_bfs_match.group(1)
        ), case
        # The single-thread policy reuses the parent incidence-BFS snapshot
        # to seed every split block, so one parent BFS can serve many blocks.
        assert int(bfs_match.group(1)) >= 1, case
        cost_decisions = [
            decision for decision in decisions
            if decision["decision_kind"] == "cost"
        ]
        # Initial blocks below the new global stop threshold go directly to
        # ordinary DXD, so no per-cover Hybrid cost decision is emitted.
        assert cost_decisions or int(HYBRID_INITIAL_BLOCKS.search(hybrid_output)[1]) > 1, case
        decrement_match = DYN_DECREMENTS.search(hybrid_output)
        assert decrement_match is not None, case
        if any(
            decision["choice"] == "Dyn"
            for decision in cost_decisions
        ):
            assert int(build_match.group(1)) >= 1, case
        for decision in decisions:
            assert decision["choice"] in {"Dyn", "BFS"}, case
            assert decision["operative_mode"] == decision["choice"], case
            if decision["decision_kind"] in {"locked_dyn", "final_dyn"}:
                assert decision["choice"] == "Dyn", case
                assert decision["dyn_locked"] == "1", case
                assert decision["C_dyn"] == "", case
                assert decision["C_bfs"] == "", case
                assert decision["Er"] != "", case
                continue
            assert decision["decision_kind"] == "cost", case
            if decision["dyn_locked"] == "1":
                assert decision["choice"] == "Dyn", case
            assert decision["C_dyn"], case
            assert decision["C_bfs"], case
            expected_dyn_cost = (
                int(decision["ETd"])
                * float(decision["log2_V_after"])
                + int(decision["ENd"])
                + int(decision["Vd"])
            )
            assert abs(
                float(decision["C_dyn"]) - expected_dyn_cost
            ) <= 1e-3 * max(expected_dyn_cost, 1.0), case
            assert float(decision["C_bfs"]) == (
                float(decision["V_after"])
                + float(decision["E_after"])
            ), case
        central_decisions = [
            {
                "output": hybrid_output,
                "rows": decisions,
            },
            {
                "output": legacy_output,
                "rows": legacy_decisions,
            },
        ]
        for variant in central_decisions:
            output = variant["output"]
            rows = variant["rows"]
            bfs_match = HYBRID_BFS_CALLS.search(output)
            ett_match = HYBRID_ETT_CALLS.search(output)
            component_match = HYBRID_COMPONENT_QUERIES.search(output)
            assert bfs_match is not None, case
            assert ett_match is not None, case
            assert component_match is not None, case
            assert int(component_match.group(1)) == (
                int(bfs_match.group(1)) + int(ett_match.group(1))
            ), case
            for decision in rows:
                assert decision["choice"] in {"Dyn", "BFS"}, case
                assert decision["Er"] != "", case
        if legacy_decisions:
            expected_legacy_dyn_cost = (
                int(legacy_decisions[0]["ETd"])
                * (
                    float(legacy_decisions[0]["log2_V_after"])
                    + 0.1 * int(legacy_decisions[0]["EN_after"])
                )
                + int(legacy_decisions[0]["Vd"])
            )
            assert abs(
                float(legacy_decisions[0]["C_dyn"])
                - expected_legacy_dyn_cost
            ) <= 1e-3 * max(expected_legacy_dyn_cost, 1.0), case
            for decision in legacy_decisions:
                assert decision["C_dyn"], case
                assert decision["C_bfs"], case
                assert decision["operative_mode"] == "Dyn", case
        bfs_match = HYBRID_BFS_CALLS.search(hybrid_output)
        ett_match = HYBRID_ETT_CALLS.search(hybrid_output)
        dyn_query_match = HYBRID_DYN_QUERIES.search(hybrid_output)
        assert dyn_query_match is not None, case
        if case == "test/dyn_path.ec":
            dyn_match = DYN_DECREMENTS.search(hybrid_output)
            inc_match = DYN_INCREMENTS.search(hybrid_output)
            assert int(initial_bfs_match.group(1)) == 1, case
            assert len(cost_decisions) >= 1, case
            assert cost_decisions[0]["choice"] == "Dyn", case
            assert dyn_match is not None and int(dyn_match.group(1)) >= 2, case
            assert inc_match is not None, case
            assert int(inc_match.group(1)) == 0, case
            assert int(build_match.group(1)) >= 1, case
            replacement_scans = HYBRID_REPLACEMENT_SCANS.search(
                hybrid_output
            )
            tree_cuts = HYBRID_TREE_CUTS.search(hybrid_output)
            tree_links = HYBRID_TREE_LINKS.search(hybrid_output)
            assert replacement_scans is not None, case
            assert tree_cuts is not None, case
            assert tree_links is not None, case
            assert int(replacement_scans.group(1)) != int(
                tree_cuts.group(1)
            ), case
            choices = {row["choice"] for row in legacy_decisions}
            assert choices == {"Dyn", "BFS"}, case
        if case == "test/parallel_components.ec":
            dxd_stats_serial_output = run(
                "dxd",
                case,
                ["--enable-cc-stats"],
            )
            dxd_stats_parallel_output = run(
                "dxd",
                case,
                ["--enable-cc-stats"],
                threads=8,
            )
            threshold_stats_serial_output = run(
                "dxd",
                case,
                [
                    "--dxd-threshold",
                    "--threshold-ratio",
                    "0.5",
                    "--enable-cc-stats",
                ],
            )
            threshold_stats_parallel_output = run(
                "dxd",
                case,
                [
                    "--dxd-threshold",
                    "--threshold-ratio",
                    "0.5",
                    "--enable-cc-stats",
                ],
                threads=8,
            )
            dxd_normal_parallel_output = run(
                "dxd",
                case,
                [
                    "--dxd-threshold",
                    "--threshold-ratio",
                    "0.5",
                    "--debug",
                ],
                threads=8,
            )
            assert (
                {
                    SOLUTIONS.search(output).group(1)
                    for output in (
                        dxd_stats_serial_output,
                        dxd_stats_parallel_output,
                        threshold_stats_serial_output,
                        threshold_stats_parallel_output,
                        dxd_normal_parallel_output,
                    )
                }
                == {counts[0]}
            ), case
            serial_calls = int(
                DXD_BFS_CALLS.search(dxd_stats_serial_output).group(1)
            )
            stats_parallel_calls = int(
                DXD_BFS_CALLS.search(dxd_stats_parallel_output).group(1)
            )
            assert stats_parallel_calls == serial_calls, case
            threshold_serial_calls = int(
                DXD_BFS_CALLS.search(
                    threshold_stats_serial_output).group(1)
            )
            threshold_parallel_calls = int(
                DXD_BFS_CALLS.search(
                    threshold_stats_parallel_output).group(1)
            )
            assert threshold_parallel_calls == threshold_serial_calls, case
            normal_parallel_calls = int(
                DXD_BFS_CALLS.search(
                    dxd_normal_parallel_output
                ).group(1)
            )
            assert normal_parallel_calls == threshold_serial_calls, case
            for output in (
                threshold_stats_serial_output,
                threshold_stats_parallel_output,
                dxd_normal_parallel_output,
            ):
                initial_blocks = int(
                    DXD_INITIAL_BLOCKS.search(output).group(1)
                )
                assert initial_blocks == 8 and normal_parallel_calls == 1
                area = int(ROWS.search(output)[1]) * int(COLS.search(output)[1])
                assert int(DXD_STOP_THRESHOLD.search(output)[1]) == math.ceil(area * 0.5)
            hybrid_initial_blocks = int(
                HYBRID_INITIAL_BLOCKS.search(hybrid_output).group(1)
            )
            hybrid_stop_threshold = int(
                HYBRID_STOP_THRESHOLD.search(hybrid_output).group(1)
            )
            assert hybrid_initial_blocks == 8
            assert hybrid_stop_threshold == math.ceil(area * 0.5)
            if decisions:
                assert {
                    int(decision["stop_area"])
                    for decision in decisions
                } == {hybrid_stop_threshold}, case
            else:
                assert case == "test/parallel_components.ec", case
            with tempfile.TemporaryDirectory() as temp_dir:
                reference = None
                for threads, stats in ((1, False), (8, False), (8, True)):
                    log = Path(temp_dir) / f"decisions-{threads}-{stats}.csv"
                    extra = [
                        "--threshold-ratio", "0.001953125",
                        "--hybrid-decision-log", str(log),
                    ]
                    if stats:
                        extra.append("--enable-cc-stats")
                    output = run("hybrid", case, extra, threads=threads)
                    assert SOLUTIONS.search(output).group(1) == "256", case
                    with log.open(encoding="utf-8", newline="") as stream:
                        rows = list(csv.DictReader(stream))
                    # All eight 4x4 blocks decide independently. Area 2 is
                    # exactly the threshold and must still be considered.
                    assert sum(row["depth"] == "2" for row in rows) == 8, case
                    assert any(row["area_before_cover"] == "2" for row in rows), case
                    # Task ordering and decision IDs can differ across threads.
                    decisions_by_cost = sorted(
                        (row["depth"], row["area_before_cover"], row["area_after_cover"],
                         row["stop_area"], row["C_dyn"], row["C_bfs"], row["choice"])
                        for row in rows
                    )
                    if reference is None:
                        reference = decisions_by_cost
                    assert decisions_by_cost == reference, (case, threads, stats)
        if case == "data/benchmarks/dominoes_set/dominoes_8x8.txt":
            no_threshold_stats = run(
                "dxd",
                case,
                ["--enable-cc-stats", "--threshold-ratio", "0"],
            )
            threshold_stats = run(
                "dxd",
                case,
                [
                    "--dxd-threshold",
                    "--threshold-ratio",
                    "0.5",
                    "--enable-cc-stats",
                ],
            )
            threshold_stats_parallel = run(
                "dxd",
                case,
                [
                    "--dxd-threshold",
                    "--threshold-ratio",
                    "0.5",
                    "--enable-cc-stats",
                ],
                threads=8,
            )
            assert (
                {
                    SOLUTIONS.search(output).group(1)
                    for output in (
                        no_threshold_stats,
                        threshold_stats,
                        threshold_stats_parallel,
                    )
                }
                == {counts[0]}
            ), case
            no_threshold_calls = int(
                DXD_BFS_CALLS.search(no_threshold_stats).group(1)
            )
            threshold_calls = int(
                DXD_BFS_CALLS.search(threshold_stats).group(1)
            )
            threshold_parallel_calls = int(
                DXD_BFS_CALLS.search(
                    threshold_stats_parallel).group(1)
            )
            assert threshold_calls < no_threshold_calls, case
            assert threshold_parallel_calls == threshold_calls, case
        assert "[thread-task]" not in dxd_parallel_output, case
        assert "[thread-task]" not in dxd_threshold_parallel_output, case
        print(f"PASS {case} solutions={counts[0]}")

    switching_case = (
        "../GMLToMat/experiments/test/"
        "hybrid_range_20261120/case01.txt"
    )
    with tempfile.TemporaryDirectory() as temp_dir:
        decision_log = Path(temp_dir) / "switching_decisions.log"
        output = run(
            "hybrid",
            switching_case,
            [
                "--hybrid-runtime-policy",
                "--threshold-ratio",
                "0.75",
                "--enable-cc-stats",
                "--hybrid-decision-log",
                str(decision_log),
            ],
        )
        with decision_log.open(encoding="utf-8", newline="") as stream:
            decisions = list(csv.DictReader(stream))
    choices = {decision["choice"] for decision in decisions}
    assert choices == {"Dyn", "BFS"}, switching_case
    bfs_match = HYBRID_BFS_CALLS.search(output)
    dyn_match = HYBRID_DYN_QUERIES.search(output)
    component_match = HYBRID_COMPONENT_QUERIES.search(output)
    assert bfs_match is not None, switching_case
    assert dyn_match is not None, switching_case
    assert component_match is not None, switching_case
    assert int(component_match.group(1)) == (
        int(bfs_match.group(1)) + int(dyn_match.group(1))
    ), switching_case
    print(f"PASS dynamic switching {switching_case}")

    cache_stats_case = "test/dyn_path.ec"
    for algorithm in ("dxz", "dxd", "hybrid"):
        output = run(
            algorithm,
            cache_stats_case,
            ["--enable-cc-stats"],
            threads=8,
        )
        assert_cache_statistics(output, algorithm)
    legacy_output = run(
        "hybrid",
        cache_stats_case,
        ["--enable-cc-stats", "--hybrid-engine", "legacy"],
        threads=8,
    )
    assert_cache_statistics(legacy_output, "hybrid-legacy")
    dxd_single_output = run(
        "dxd",
        cache_stats_case,
        [
            "--dxd-threshold",
            "--threshold-ratio",
            "0.8",
            "--enable-cc-stats",
        ],
    )
    hybrid_single_output = run(
        "hybrid",
        cache_stats_case,
        ["--threshold-ratio", "0.8", "--enable-cc-stats"],
    )
    rows = int(ROWS.search(dxd_single_output).group(1))
    cols = int(COLS.search(dxd_single_output).group(1))
    single_threshold = math.ceil(rows * cols * 0.8)
    assert int(
        DXD_STOP_THRESHOLD.search(dxd_single_output).group(1)
    ) == single_threshold
    assert int(
        HYBRID_STOP_THRESHOLD.search(hybrid_single_output).group(1)
    ) == single_threshold
    print(f"PASS singleton threshold {cache_stats_case}")
    print(f"PASS cache statistics {cache_stats_case}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
