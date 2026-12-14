#!/usr/bin/env python3
"""Compare 8-thread DXD with adaptive Hybrid DynDXD.

DXD always decomposes connected components with BFS. Hybrid DynDXD keeps the
minimum-block probe on BFS and switches that probe to ETT decremental updates
when its configured residual-area condition is met. Results and per-run logs
are flushed after every instance under ``results/ec_solver_experiments``.
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import statistics
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parent
DEFAULT_SOLVER = ROOT / "main"
DEFAULT_INPUT_DIR = (
    ROOT / "experiments" / "rome_graphs_to_matrices_1108" / "matrices"
)
DEFAULT_RESULT_DIR = ROOT / "results" / "ec_solver_experiments"

TIME_RE = re.compile(r"^Time:\s*([0-9.eE+-]+)\s*s\s*$", re.MULTILINE)
PEAK_RSS_RE = re.compile(r"^Peak RSS \(KiB\):\s*(\d+)\s*$", re.MULTILINE)
SOLUTIONS_RE = re.compile(r"^Solutions(?: \(scientific\))?:\s*(\S+)\s*$", re.MULTILINE)
ROWS_RE = re.compile(r"^rows:\s*(\d+)\s*$", re.MULTILINE)
COLS_RE = re.compile(r"^cols:\s*(\d+)\s*$", re.MULTILINE)
MAX_BLOCKS_RE = re.compile(r"^Max Blocks:\s*(\d+)\s*$", re.MULTILINE)
DNNF_SIZE_RE = re.compile(r"^DNNF Size:\s*(\d+)\s*$", re.MULTILINE)
ZDD_SIZE_RE = re.compile(r"^ZDD Size:\s*(\d+)\s*$", re.MULTILINE)
CC_STAT_RE = re.compile(
    r"^CC Stats\s+([^:]+):\s*"
    r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?|nan|inf)\s*$",
    re.MULTILINE | re.IGNORECASE,
)
CC_CACHE_STAT_RE = re.compile(
    r"^CC Stats\s+Cache\s+"
    r"(?P<metric>Hits|Queries|Hit\s+Rate):\s*"
    r"(?P<value>[+-]?(?:\d+(?:\.\d*)?|\.\d+)"
    r"(?:[eE][+-]?\d+)?|nan|inf)\s*$",
    re.MULTILINE | re.IGNORECASE,
)
HYBRID_METRIC_RE = re.compile(
    r"^Hybrid ([^:]+):\s*([0-9.eE+-]+)(?:\s*s)?\s*$", re.MULTILINE
)

ALGORITHM_ALIASES = {
    "dxd_threhold": "dxd_threshold",
}

ALGORITHM_ORDER = (
    "dxz",
    "dxd",
    "dxd_threshold",
    "ddxd",
    "pure_dyndxd",
    "hybrid",
)

DISPLAY_NAMES = {
    "dxz": "DXZ",
    "dxd": "DXD",
    "dxd_threshold": "DXD-threshold",
    "ddxd": "DynDXD",
    "pure_dyndxd": "DynDXD",
    "hybrid": "HybridDXD",
}

DECISION_FIELDS = [
    "experiment_id",
    "instance",
    "decision_id",
    "decision_kind",
    "depth",
    "area_before_cover",
    "area_after_cover",
    "stop_area",
    "V_before",
    "E_before",
    "ET_before",
    "EN_before",
    "V_after",
    "E_after",
    "ET_after",
    "EN_after",
    "Vd",
    "Ed",
    "ETd",
    "ENd",
    "log2_V_after",
    "C_dyn",
    "C_bfs",
    "Er",
    "tree_links",
    "can_use_dyn",
    "dyn_locked",
    "choice",
    "operative_mode",
    "threshold_stop",
]

HYBRID_SUM_FIELDS = [
    "component_query_calls",
    "component_query_time_s",
    "component_query_cpu_s",
    "bfs_calls",
    "bfs_time_s",
    "bfs_cpu_s",
    "dyn_query_calls",
    "dyn_decrement_calls",
    "dyn_increment_calls",
    "dyn_time_s",
    "dyn_cpu_s",
    "bfs_dyn_cpu_s",
    "ett_build_calls",
    "ett_build_time_s",
    "V_before_sum",
    "E_before_sum",
    "ET_before_sum",
    "EN_before_sum",
    "Vd_sum",
    "Ed_sum",
    "ETd_sum",
    "ENd_sum",
    "Er_sum",
    "tree_edge_cuts",
    "tree_edge_links",
]

HYBRID_STATS_FIELDS = [
    "experiment_id",
    "instance",
    "threads",
    "status",
    "solver_time_sec",
    "wall_time_sec",
    "solutions",
    "max_blocks",
    "model_size",
    "runtime_policy",
    "cache_hits",
    "cache_queries",
    "cache_hit_rate",
    *HYBRID_SUM_FIELDS,
    "decision_log",
]


@dataclass
class RunResult:
    algorithm: str
    status: str
    exit_code: int | None
    solver_time_sec: float | None
    wall_time_sec: float
    solutions: str
    rows: int | None
    cols: int | None
    max_blocks: int | None
    graph_size: int | None
    log_path: str
    output: str
    thread_stats: list[dict[str, str]]
    search_stats: list[dict[str, str]]
    cc_stats: dict[str, str]
    hybrid_stats: dict[str, str]
    peak_rss_mib: float | None = None


class DisjointSet:
    def __init__(self, size: int) -> None:
        self.parent = list(range(size))
        self.rank = [0] * size

    def find(self, value: int) -> int:
        parent = self.parent
        while parent[value] != value:
            parent[value] = parent[parent[value]]
            value = parent[value]
        return value

    def union(self, left: int, right: int) -> None:
        root_left = self.find(left)
        root_right = self.find(right)
        if root_left == root_right:
            return
        if self.rank[root_left] < self.rank[root_right]:
            root_left, root_right = root_right, root_left
        self.parent[root_right] = root_left
        if self.rank[root_left] == self.rank[root_right]:
            self.rank[root_left] += 1


def parse_number(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:
        return None


def safe_float(text: str | None) -> float | None:
    if text is None or text == "":
        return None
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def safe_int(text: str | None) -> int | None:
    if text is None or text == "":
        return None
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return None


def parse_first_int(pattern: re.Pattern[str], output: str) -> int | None:
    match = pattern.search(output)
    return int(match.group(1)) if match else None


def parse_cc_statistics(output: str) -> dict[str, str]:
    statistics = {
        name.strip(): value.strip()
        for name, value in CC_STAT_RE.findall(output)
    }
    canonical_cache_names = {
        "hits": "Cache Hits",
        "queries": "Cache Queries",
        "hit rate": "Cache Hit Rate",
    }
    for match in CC_CACHE_STAT_RE.finditer(output):
        metric = re.sub(
            r"\s+", " ", match.group("metric").strip().lower()
        )
        key = canonical_cache_names.get(metric)
        if key is not None:
            statistics[key] = match.group("value").strip()
    return statistics


def parse_output(
    algorithm: str,
    output: str,
    wall_time_sec: float,
    exit_code: int | None,
    log_path: Path,
) -> RunResult:
    time_match = TIME_RE.search(output)
    peak_kib = parse_first_int(PEAK_RSS_RE, output)
    peak_rss_mib = round(peak_kib / 1024, 3) if peak_kib is not None else None
    solutions_match = SOLUTIONS_RE.search(output)
    internal_timeout = (
        "Time bound broken" in output
        or "搜索超时" in output
        or "time out" in output.lower()
    )
    process_timeout = exit_code is None
    completed = any(
        marker in output
        for marker in (
            "DXZ算法求解结束",
            "DXD算法求解结束",
            "DynDXD算法求解结束",
            "HybridDXD算法求解结束",
        )
    )

    if "Status: memory_limit" in output.splitlines():
        status = "memory_limit"
    elif process_timeout or (exit_code == 0 and internal_timeout):
        status = "timeout"
    elif exit_code not in (None, 0):
        status = "crashed"
    elif solutions_match and completed:
        status = "success"
    elif solutions_match:
        status = "incomplete"
    else:
        status = "unknown"

    graph_size_pattern = ZDD_SIZE_RE if algorithm == "DXZ" else DNNF_SIZE_RE
    thread_stats = []
    search_stats = []
    cc_stats: dict[str, str] = {}
    if algorithm == "DynDXD":
        for line in output.splitlines():
            if not line.startswith("[thread-task] "):
                continue
            values = dict(re.findall(r"(\w+)=([^\s]+)", line))
            if values:
                values["task_index"] = values.pop("task", "")
                thread_stats.append(values)
    for line in output.splitlines():
        if line.startswith("[search-summary] "):
            values = dict(re.findall(r"(\w+)=([^\s]+)", line))
            if values:
                values["status"] = status
                if peak_rss_mib is not None:
                    values["peak_rss_mib"] = str(peak_rss_mib)
                search_stats.append(values)
    cc_stats = parse_cc_statistics(output)
    hybrid_stats = {
        name.strip(): value.strip()
        for name, value in HYBRID_METRIC_RE.findall(output)
    }

    return RunResult(
        algorithm=algorithm,
        status=status,
        exit_code=exit_code,
        solver_time_sec=parse_number(time_match.group(1)) if time_match else None,
        wall_time_sec=wall_time_sec,
        solutions=solutions_match.group(1) if solutions_match else "",
        rows=parse_first_int(ROWS_RE, output),
        cols=parse_first_int(COLS_RE, output),
        max_blocks=parse_first_int(MAX_BLOCKS_RE, output),
        graph_size=parse_first_int(graph_size_pattern, output),
        log_path=str(log_path),
        output=output,
        thread_stats=thread_stats,
        search_stats=search_stats,
        cc_stats=cc_stats,
        hybrid_stats=hybrid_stats,
        peak_rss_mib=peak_rss_mib,
    )


def read_matrix_components(path: Path) -> tuple[int, int, list[int], list[int], list[int]]:
    """Return matrix dimensions and initial row-projection components.

    Generated matrices use: first line ``cols rows``, then one line per row as
    ``count col1 col2 ...``.
    """
    with path.open("r", encoding="utf-8") as stream:
        header = stream.readline().split()
        if len(header) < 2:
            raise ValueError(f"{path}: invalid matrix header")
        cols, rows = int(header[0]), int(header[1])

        row_cols: list[list[int]] = []
        column_rows: dict[int, list[int]] = {}
        for row_id, line in enumerate(stream):
            tokens = [int(token) for token in line.split()]
            if not tokens:
                row_cols.append([])
                continue
            count = tokens[0]
            values = tokens[1:]
            if len(values) != count:
                raise ValueError(
                    f"{path}:{row_id + 2}: expected {count} columns, got {len(values)}"
                )
            row_cols.append(values)
            for col in values:
                column_rows.setdefault(col, []).append(row_id)

    if len(row_cols) < rows:
        row_cols.extend([] for _ in range(rows - len(row_cols)))
    row_cols = row_cols[:rows]

    dsu = DisjointSet(rows)
    for row_ids in column_rows.values():
        if len(row_ids) < 2:
            continue
        first = row_ids[0]
        for row_id in row_ids[1:]:
            dsu.union(first, row_id)

    component_rows: dict[int, int] = {}
    component_cols: dict[int, set[int]] = {}
    for row_id, values in enumerate(row_cols):
        if not values:
            continue
        root = dsu.find(row_id)
        component_rows[root] = component_rows.get(root, 0) + 1
        component_cols.setdefault(root, set()).update(values)

    rows_per_component = sorted(component_rows.values(), reverse=True)
    cols_per_component = sorted(
        (len(values) for values in component_cols.values()), reverse=True
    )
    areas = sorted(
        (
            component_rows[root] * len(values)
            for root, values in component_cols.items()
        ),
        reverse=True,
    )
    return rows, cols, rows_per_component, cols_per_component, areas


def read_graph_size(path: Path) -> tuple[int, int]:
    """Return the vertex and edge counts from a normalized graph ``.in`` file."""
    with path.open("r", encoding="utf-8") as stream:
        header = stream.readline().split()
    if len(header) < 2:
        raise ValueError(f"{path}: invalid graph header")
    vertices, edges = int(header[0]), int(header[1])
    if vertices < 0 or edges < 0:
        raise ValueError(f"{path}: negative graph size")
    return vertices, edges


def run_solver(
    solver: Path,
    instance: Path,
    algorithm: str,
    threads: int,
    cc_ett_max_calls: int,
    cc_bfs_max_calls: int,
    solver_time_limit: int,
    process_timeout: int,
    log_path: Path,
    debug: bool = False,
    pure_dyndxd: bool = False,
    report_dnnf_size: bool = False,
    collect_cc_stats: bool = False,
    hybrid_ett_area_divisor: int = 10,
    threshold_ratio: float = 0.5,
    hybrid_runtime_policy: bool = True,
    hybrid_engine: str = "runtime",
    hybrid_decision_log: Path | None = None,
    memory_limit_mib: int = 32768,
) -> RunResult:
    solver_algorithm = {
        "dxz": "dxz",
        "dxd": "dxd",
        "dxd_threshold": "dxd",
        "ddxd": "ddxd",
        "pure_dyndxd": "ddxd",
        "hybrid": "hybrid",
    }[algorithm]
    command = [
        str(solver),
        "-a",
        solver_algorithm,
        "-i",
        str(instance),
        "-t",
        str(threads),
        "--time-limit",
        str(solver_time_limit),
    ]
    if solver_algorithm in ("dxz", "dxd"):
        command.extend(["--memory-limit-mib", str(memory_limit_mib)])
    if algorithm in (
        "dxd",
        "dxd_threshold",
        "ddxd",
        "pure_dyndxd",
        "hybrid",
    ) and not report_dnnf_size:
        command.append("--skip-dnnf-size")
    if algorithm in ("ddxd", "pure_dyndxd"):
        command.extend(
            [
                "--cc-ett-max-calls",
                str(cc_ett_max_calls),
                "--cc-bfs-max-calls",
                str(cc_bfs_max_calls),
            ]
        )
        if debug:
            command.append("--debug")
        if pure_dyndxd or algorithm == "pure_dyndxd":
            command.append("--pure-dyndxd")
    if algorithm == "dxd_threshold":
        command.extend(
            [
                "--dxd-threshold",
                "--threshold-ratio",
                f"{threshold_ratio:g}",
            ]
        )
    if debug and algorithm in ("dxd", "dxd_threshold"):
        command.append("--debug")
    if algorithm == "hybrid" and debug:
        command.append("--debug")
    if algorithm == "hybrid":
        command.extend(
            [
                "--hybrid-engine",
                hybrid_engine,
                "--hybrid-ett-area-divisor",
                str(hybrid_ett_area_divisor),
            ]
        )
        command.extend(
            ["--threshold-ratio", f"{threshold_ratio:g}"]
        )
        if hybrid_runtime_policy:
            command.append("--hybrid-runtime-policy")
        if hybrid_decision_log is not None:
            command.extend(
                ["--hybrid-decision-log", str(hybrid_decision_log)]
            )
    if collect_cc_stats and algorithm in (
        "dxz",
        "dxd",
        "dxd_threshold",
        "ddxd",
        "pure_dyndxd",
        "hybrid",
    ):
        command.append("--enable-cc-stats")

    environment = os.environ.copy()
    environment.setdefault("ASAN_OPTIONS", "detect_leaks=0")

    started = time.perf_counter()
    exit_code: int | None = None
    try:
        with subprocess.Popen(
            command,
            cwd=solver.parent,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        ) as process:
            try:
                output, _ = process.communicate(timeout=process_timeout)
                exit_code = process.returncode
            except subprocess.TimeoutExpired:
                # A forced stop may precede the solver's own peak report.
                try:
                    status = Path(f"/proc/{process.pid}/status").read_text()
                    peak = re.search(r"^VmHWM:\s*(\d+)", status, re.MULTILINE)
                except OSError:
                    peak = None
                process.kill()
                output, _ = process.communicate()
                if peak and not PEAK_RSS_RE.search(output):
                    output += f"\nPeak RSS (KiB): {peak.group(1)}\n"
                output += f"\n[experiment] process timeout after {process_timeout}s\n"
                exit_code = None
    except OSError as exc:
        output = f"[experiment] failed to launch solver: {exc}\n"
        exit_code = -1

    wall_time_sec = time.perf_counter() - started
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(output, encoding="utf-8")

    display_name = DISPLAY_NAMES[algorithm]
    return parse_output(display_name, output, wall_time_sec, exit_code, log_path)


CSV_FIELDS = [
    "experiment_id",
    "instance",
    "rows",
    "cols",
    "graph_vertices",
    "graph_edges",
    "dxz_status",
    "dxz_peak_rss_mib",
    "dxz_solver_time_sec",
    "dxz_solutions",
    "dxz_max_blocks",
    "dxz_model_size",
    "dxz_cache_hits",
    "dxz_cache_queries",
    "dxz_cache_hit_rate",
    "dxz_cache_query_sec",
    "dxz_column_select_sec",
    "dxz_cover_sec",
    "dxz_uncover_sec",
    "dxz_column_select_calls",
    "dxz_cover_calls",
    "dxz_uncover_calls",
    "dxd_threads",
    "dxd_status",
    "dxd_peak_rss_mib",
    "dxd_solver_time_sec",
    "dxd_solutions",
    "dxd_max_blocks",
    "dxd_model_size",
    "dxd_bfs_vertex_sum",
    "dxd_bfs_edge_sum",
    "dxd_bfs_cpu_sec",
    "dxd_cache_hits",
    "dxd_cache_queries",
    "dxd_cache_hit_rate",
    "dxd_cache_query_sec",
    "dxd_column_select_sec",
    "dxd_cover_sec",
    "dxd_uncover_sec",
    "dxd_column_select_calls",
    "dxd_cover_calls",
    "dxd_uncover_calls",
    "dxd_threshold_threads",
    "dxd_threshold_status",
    "dxd_threshold_peak_rss_mib",
    "dxd_threshold_solver_time_sec",
    "dxd_threshold_solutions",
    "dxd_threshold_max_blocks",
    "dxd_threshold_model_size",
    "dxd_threshold_bfs_vertex_sum",
    "dxd_threshold_bfs_edge_sum",
    "dxd_threshold_bfs_cpu_sec",
    "dxd_threshold_cache_hits",
    "dxd_threshold_cache_queries",
    "dxd_threshold_cache_hit_rate",
    "dxd_threshold_cache_query_sec",
    "dxd_threshold_column_select_sec",
    "dxd_threshold_cover_sec",
    "dxd_threshold_uncover_sec",
    "dxd_threshold_column_select_calls",
    "dxd_threshold_cover_calls",
    "dxd_threshold_uncover_calls",
    "dyndxd_threads",
    "dyndxd_status",
    "dyndxd_solver_time_sec",
    "dyndxd_solutions",
    "dyndxd_max_blocks",
    "dyndxd_model_size",
    "pure_dyndxd_threads",
    "pure_dyndxd_status",
    "pure_dyndxd_solver_time_sec",
    "pure_dyndxd_solutions",
    "pure_dyndxd_max_blocks",
    "pure_dyndxd_model_size",
    "hybrid_threads",
    "hybrid_engine",
    "hybrid_status",
    "hybrid_solver_time_sec",
    "hybrid_solutions",
    "hybrid_max_blocks",
    "hybrid_model_size",
    "hybrid_runtime_policy",
    "hybrid_cc_stats_enabled",
    "hybrid_decrement_calls_N",
    "hybrid_deleted_edges_Ed",
    "hybrid_deleted_vertices_Vd",
    "hybrid_replacement_scan_steps_Er",
    "hybrid_pre_update_vertices_V",
    "hybrid_pre_update_edges_E",
    "hybrid_ett_builds",
    "hybrid_bfs_queries",
    "hybrid_cache_hits",
    "hybrid_cache_queries",
    "hybrid_cache_hit_rate",
    "pure_dyndxd_solutions_match",
    "hybrid_solutions_match",
    "all_solutions_match",
    "target",
]

ALGORITHM_CSV_FIELDS = [
    "experiment_id",
    "instance",
    "algorithm",
    "threads",
    "status",
    "peak_rss_mib",
    "solver_time_sec",
    "wall_time_sec",
    "solutions",
    "rows",
    "cols",
    "graph_vertices",
    "graph_edges",
    "max_blocks",
    "model_size",
    "cache_hits",
    "cache_queries",
    "cache_hit_rate",
    "cache_query_sec",
    "cache_write_sec",
    "state_hash_sec",
    "column_select_sec",
    "cover_sec",
    "uncover_sec",
    "column_select_calls",
    "cover_calls",
    "uncover_calls",
    "hybrid_engine",
    "log_path",
]

THREAD_STATS_FIELDS = [
    "experiment_id",
    "instance",
    "task_index",
    "omp_thread",
    "rows",
    "cols",
    "area",
    "solve_sec",
    "cache_reads",
    "cache_hits",
    "cache_hit_rate",
    "cache_writes",
    "nodes_allocated",
    "cache_read_sec",
    "cache_write_sec",
    "node_lookup_sec",
    "node_insert_sec",
    "state_hash_sec",
    "choose_col_sec",
    "probe_sec",
    "state_hash_calls",
    "choose_col_calls",
    "probe_calls",
    "cache_key_columns",
    "cover_sec",
    "uncover_sec",
    "cover_set_sec",
    "uncover_set_sec",
    "removed_rows_clear_sec",
    "cover_calls",
    "uncover_calls",
    "cover_set_ops",
    "uncover_set_ops",
    "removed_rows_clear_calls",
    "lock_wait_sec",
]

SEARCH_STATS_FIELDS = [
    "experiment_id",
    "instance",
    "label",
    "status",
    "peak_rss_mib",
    "cache_reads",
    "cache_hits",
    "cache_hit_rate",
    "cache_writes",
    "cache_key_columns",
    "avg_cache_key_columns",
    "state_hash_calls",
    "choose_col_calls",
    "probe_calls",
    "nodes_allocated",
    "state_hash_sec",
    "choose_col_sec",
    "probe_sec",
    "cache_read_sec",
    "cache_write_sec",
    "node_lookup_sec",
    "node_insert_sec",
    "cover_sec",
    "uncover_sec",
    "cover_calls",
    "uncover_calls",
    "cover_set_sec",
    "uncover_set_sec",
    "removed_rows_clear_sec",
]


def compact(values: list[int]) -> str:
    return "|".join(str(value) for value in values)


def result_cc_stat(result: RunResult | None, key: str) -> str:
    if result is None:
        return ""
    if key in result.cc_stats:
        return result.cc_stats[key]
    normalized = key.strip().lower()
    for name, value in result.cc_stats.items():
        if name.strip().lower() == normalized:
            return value
    return ""


def result_hybrid_or_cc_stat(result: RunResult | None, key: str) -> str:
    if result is None:
        return ""
    if key in result.hybrid_stats:
        return result.hybrid_stats[key]
    normalized = key.strip().lower()
    for name, value in result.hybrid_stats.items():
        if name.strip().lower() == normalized:
            return value
    return result_cc_stat(result, key)


def statistic_field_name(prefix: str, name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    return f"{prefix}_{slug}" if prefix else slug


def make_algorithm_output_row(
    result: RunResult,
    experiment_id: str,
    instance: str,
    rows: int | None,
    cols: int | None,
    graph_vertices: int | None,
    graph_edges: int | None,
    threads: int,
    hybrid_engine: str = "",
) -> dict[str, object]:
    row: dict[str, object] = {
        "experiment_id": experiment_id,
        "instance": instance,
        "algorithm": result.algorithm,
        "threads": threads,
        "status": result.status,
        "peak_rss_mib": result.peak_rss_mib,
        "solver_time_sec": result.solver_time_sec,
        "wall_time_sec": f"{result.wall_time_sec:.6f}",
        "solutions": result.solutions,
        "rows": rows if rows is not None else result.rows,
        "cols": cols if cols is not None else result.cols,
        "graph_vertices": graph_vertices,
        "graph_edges": graph_edges,
        "max_blocks": result.max_blocks,
        "model_size": result.graph_size,
        "cache_hits": result.cc_stats.get("Cache Hits", ""),
        "cache_queries": result.cc_stats.get("Cache Queries", ""),
        "cache_hit_rate": result.cc_stats.get("Cache Hit Rate", ""),
        "cache_query_sec": result_cc_stat(
            result, "Cache Query Time (s)"
        ),
        "cache_write_sec": result_cc_stat(
            result, "Cache Write Time (s)"
        ),
        "state_hash_sec": result_cc_stat(
            result, "State Hash Time (s)"
        ),
        "column_select_sec": result_cc_stat(
            result, "Column Selection Time (s)"
        ),
        "cover_sec": result_cc_stat(result, "Cover Time (s)"),
        "uncover_sec": result_cc_stat(result, "Uncover Time (s)"),
        "column_select_calls": result_cc_stat(
            result, "Column Selection Calls"
        ),
        "cover_calls": result_cc_stat(result, "Cover Calls"),
        "uncover_calls": result_cc_stat(result, "Uncover Calls"),
        "hybrid_engine": hybrid_engine,
        "log_path": result.log_path,
    }
    for name, value in result.cc_stats.items():
        if name.lower().startswith("cache "):
            continue
        row[statistic_field_name("cc", name)] = value
    for name, value in result.hybrid_stats.items():
        row[statistic_field_name("hybrid", name)] = value
    return {
        name: value
        for name, value in row.items()
        if value not in (None, "")
    }


def write_sparse_csv(
    path: Path,
    rows: list[dict[str, object]],
    preferred_fields: list[str] | tuple[str, ...] = (),
) -> None:
    if not rows:
        return
    present = {
        key
        for row in rows
        for key, value in row.items()
        if value not in (None, "")
    }
    fields = [
        field for field in preferred_fields if field in present
    ]
    fields.extend(sorted(present.difference(fields)))
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(
            stream,
            fieldnames=fields,
            extrasaction="ignore",
            restval="",
        )
        writer.writeheader()
        writer.writerows(
            {
                key: value
                for key, value in row.items()
                if value not in (None, "")
            }
            for row in rows
        )


def sparsify_csv(
    path: Path,
    preferred_fields: list[str] | tuple[str, ...] = (),
) -> None:
    if not path.is_file():
        return
    with path.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    write_sparse_csv(path, rows, preferred_fields)


def read_decision_rows(path: Path | None) -> list[dict[str, str]]:
    if path is None or not path.is_file():
        return []
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def write_algorithm_summary(
    path: Path,
    result_rows: list[dict[str, object]],
    algorithms: tuple[str, ...],
    thread_counts: dict[str, int],
) -> None:
    fields = [
        "algorithm",
        "threads",
        "cases",
        "success",
        "timeout",
        "memory_limit",
        "max_peak_rss_mib",
        "crashed",
        "incomplete",
        "unknown",
        "total_solver_time_sec",
        "mean_solver_time_sec",
        "median_solver_time_sec",
        "mean_max_blocks",
        "max_max_blocks",
        "mean_model_size",
    ]
    summary_rows = []
    for algorithm in algorithms:
        prefix = algorithm
        statuses = [
            str(row.get(f"{prefix}_status", ""))
            for row in result_rows
        ]
        peaks = [
            float(value)
            for row in result_rows
            if (value := row.get(f"{prefix}_peak_rss_mib")) not in (None, "")
        ]
        times = [
            float(value)
            for row in result_rows
            if (
                row.get(f"{prefix}_status") == "success"
                and (value := row.get(f"{prefix}_solver_time_sec"))
                not in (None, "")
            )
        ]
        max_blocks = [
            int(value)
            for row in result_rows
            if (value := row.get(f"{prefix}_max_blocks")) not in (None, "")
        ]
        model_sizes = [
            int(value)
            for row in result_rows
            if (value := row.get(f"{prefix}_model_size")) not in (None, "")
        ]
        summary_rows.append(
            {
                "algorithm": algorithm,
                "threads": thread_counts[algorithm],
                "cases": len(result_rows),
                "success": statuses.count("success"),
                "timeout": statuses.count("timeout"),
                "memory_limit": statuses.count("memory_limit"),
                "max_peak_rss_mib": max(peaks, default=""),
                "crashed": statuses.count("crashed"),
                "incomplete": statuses.count("incomplete"),
                "unknown": statuses.count("unknown"),
                "total_solver_time_sec": (
                    f"{sum(times):.6f}" if times else ""
                ),
                "mean_solver_time_sec": (
                    f"{statistics.mean(times):.6f}" if times else ""
                ),
                "median_solver_time_sec": (
                    f"{statistics.median(times):.6f}" if times else ""
                ),
                "mean_max_blocks": (
                    f"{statistics.mean(max_blocks):.3f}"
                    if max_blocks
                    else ""
                ),
                "max_max_blocks": max(max_blocks) if max_blocks else "",
                "mean_model_size": (
                    f"{statistics.mean(model_sizes):.3f}"
                    if model_sizes
                    else ""
                ),
            }
        )
    write_sparse_csv(path, summary_rows, fields)


def append_csv_rows(
    path: Path,
    fields: list[str],
    rows: list[dict[str, object]],
) -> None:
    if not rows:
        return
    write_header = not path.exists()
    with path.open("a", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(
            stream, fieldnames=fields, extrasaction="raise"
        )
        if write_header:
            writer.writeheader()
        writer.writerows(rows)


def write_hybrid_totals(path: Path, rows: list[dict[str, str]]) -> None:
    totals: dict[str, object] = {
        "cases": len(rows),
        "success": sum(row.get("status") == "success" for row in rows),
    }
    for field in HYBRID_SUM_FIELDS:
        values = [
            value
            for row in rows
            if (value := safe_float(row.get(field))) is not None
        ]
        totals[field] = f"{sum(values):.6f}" if values else ""

    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(totals))
        writer.writeheader()
        writer.writerow(totals)


def find_latest_experiment_dir(result_dir: Path) -> Path:
    if (result_dir / "results.csv").is_file():
        return result_dir

    candidates = [
        path
        for path in result_dir.iterdir()
        if path.is_dir() and (path / "results.csv").is_file()
    ]
    if not candidates:
        raise FileNotFoundError(
            f"no experiment containing results.csv under {result_dir}"
        )

    def sort_key(path: Path) -> tuple[int, str, int]:
        timestamp = re.fullmatch(r"\d{8}_\d{6}_\d{6}", path.name)
        return (
            int(timestamp is not None),
            path.name if timestamp is not None else "",
            path.stat().st_mtime_ns,
        )

    return max(candidates, key=sort_key)


def read_csv_rows(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        return []
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def algorithm_jobs(
    args: argparse.Namespace,
    instance: Path,
    log_dir: Path,
    decision_log_dir: Path,
    algorithms: tuple[str, ...],
) -> list[tuple[str, str, dict[str, object]]]:
    dxz_log = log_dir / f"{instance.stem}.dxz.log"
    dxd_log = log_dir / f"{instance.stem}.dxd.log"
    dxd_threshold_log = log_dir / f"{instance.stem}.dxd_threshold.log"
    ddxd_log = log_dir / f"{instance.stem}.dyndxd.log"
    pure_dyndxd_log = log_dir / f"{instance.stem}.pure_dyndxd.log"
    hybrid_log = log_dir / f"{instance.stem}.hybrid.log"
    hybrid_decision_log = (
        decision_log_dir / f"{instance.stem}.decisions.csv"
    )

    jobs: list[tuple[str, str, dict[str, object]]] = []
    if "dxz" in algorithms:
        jobs.append(
            (
                "dxz",
                f"  DXZ ({args.dxz_threads} thread)",
                {
                    "algorithm": "dxz",
                    "threads": args.dxz_threads,
                    "process_timeout": args.dxz_process_timeout,
                    "log_path": dxz_log,
                },
            )
        )
    if "dxd" in algorithms:
        jobs.append(
            (
                "dxd",
                f"  DXD ({args.dxd_threads} threads)",
                {
                    "algorithm": "dxd",
                    "threads": args.dxd_threads,
                    "process_timeout": args.dxd_process_timeout,
                    "log_path": dxd_log,
                },
            )
        )
    if "dxd_threshold" in algorithms:
        jobs.append(
            (
                "dxd_threshold",
                "  DXD-threshold "
                f"({args.dxd_threshold_threads} threads, "
                f"ratio={args.threshold_ratio:g})",
                {
                    "algorithm": "dxd_threshold",
                    "threads": args.dxd_threshold_threads,
                    "process_timeout": args.dxd_process_timeout,
                    "log_path": dxd_threshold_log,
                    "threshold_ratio": args.threshold_ratio,
                },
            )
        )
    if "ddxd" in algorithms:
        dyndxd_mode = "pure" if args.pure_dyndxd else "adaptive"
        jobs.append(
            (
                "ddxd",
                f"  DynDXD ({args.dyndxd_threads} threads, "
                f"{dyndxd_mode})",
                {
                    "algorithm": "ddxd",
                    "threads": args.dyndxd_threads,
                    "process_timeout": args.dyndxd_process_timeout,
                    "log_path": ddxd_log,
                    "debug": args.debug,
                    "pure_dyndxd": args.pure_dyndxd,
                },
            )
        )
    if "pure_dyndxd" in algorithms:
        jobs.append(
            (
                "pure_dyndxd",
                f"  DynDXD-pure ({args.dyndxd_threads} threads)",
                {
                    "algorithm": "pure_dyndxd",
                    "threads": args.dyndxd_threads,
                    "cc_ett_max_calls": 0,
                    "cc_bfs_max_calls": 0,
                    "process_timeout": args.dyndxd_process_timeout,
                    "log_path": pure_dyndxd_log,
                    "debug": args.debug,
                },
            )
        )
    if "hybrid" in algorithms:
        jobs.append(
            (
                "hybrid",
                f"  Hybrid-{args.hybrid_engine} "
                f"({args.hybrid_threads} threads)",
                {
                    "algorithm": "hybrid",
                    "threads": args.hybrid_threads,
                    "process_timeout": args.hybrid_process_timeout,
                    "log_path": hybrid_log,
                    "debug": args.debug,
                    "hybrid_ett_area_divisor":
                        args.hybrid_ett_area_divisor,
                    "threshold_ratio": args.threshold_ratio,
                    "hybrid_runtime_policy": True,
                    "hybrid_engine": args.hybrid_engine,
                    "hybrid_decision_log": (
                        hybrid_decision_log
                        if args.stats_mode
                        else None
                    ),
                },
            )
        )
    return jobs


def execute_algorithm_jobs(
    args: argparse.Namespace,
    solver: Path,
    instance: Path,
    jobs: list[tuple[str, str, dict[str, object]]],
) -> dict[str, RunResult]:
    def execute_job(options: dict[str, object]) -> RunResult:
        merged: dict[str, object] = {
            "cc_ett_max_calls": args.cc_ett_max_calls,
            "cc_bfs_max_calls": args.cc_bfs_max_calls,
            "solver_time_limit": args.solver_time_limit,
            "memory_limit_mib": args.memory_limit_mib,
            "report_dnnf_size": args.report_dnnf_size,
            "collect_cc_stats": args.collect_cc_stats,
        }
        merged.update(options)
        return run_solver(
            solver=solver,
            instance=instance,
            **merged,
        )

    algorithm_results: dict[str, RunResult] = {}
    worker_count = min(args.workers, len(jobs))
    if worker_count <= 1:
        for algorithm, _, options in jobs:
            algorithm_results[algorithm] = execute_job(options)
    else:
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            futures = {
                executor.submit(execute_job, options): algorithm
                for algorithm, _, options in jobs
            }
            for future in as_completed(futures):
                algorithm_results[futures[future]] = future.result()
    return algorithm_results


def clear_algorithm_result_fields(
    row: dict[str, object],
    algorithm: str,
) -> None:
    prefix = f"{algorithm}_"
    for key in list(row):
        if not key.startswith(prefix):
            continue
        if algorithm == "dxd" and key.startswith("dxd_threshold_"):
            continue
        row[key] = ""


def apply_algorithm_result(
    row: dict[str, object],
    algorithm: str,
    result: RunResult,
    args: argparse.Namespace,
) -> None:
    clear_algorithm_result_fields(row, algorithm)
    row[f"{algorithm}_status"] = result.status
    if result.peak_rss_mib is not None:
        row[f"{algorithm}_peak_rss_mib"] = result.peak_rss_mib
    row[f"{algorithm}_solver_time_sec"] = (
        result.solver_time_sec
        if result.solver_time_sec is not None
        else ""
    )
    row[f"{algorithm}_solutions"] = result.solutions
    row[f"{algorithm}_max_blocks"] = (
        result.max_blocks if result.max_blocks is not None else ""
    )
    row[f"{algorithm}_model_size"] = (
        result.graph_size if result.graph_size is not None else ""
    )

    thread_counts = {
        "dxz": args.dxz_threads,
        "dxd": args.dxd_threads,
        "dxd_threshold": args.dxd_threshold_threads,
        "ddxd": args.dyndxd_threads,
        "pure_dyndxd": args.dyndxd_threads,
        "hybrid": args.hybrid_threads,
    }
    row[f"{algorithm}_threads"] = thread_counts[algorithm]

    if algorithm in ("dxz", "dxd", "dxd_threshold", "hybrid"):
        row[f"{algorithm}_cache_hits"] = result_cc_stat(
            result, "Cache Hits"
        )
        row[f"{algorithm}_cache_queries"] = result_cc_stat(
            result, "Cache Queries"
        )
        row[f"{algorithm}_cache_hit_rate"] = result_cc_stat(
            result, "Cache Hit Rate"
        )
        row[f"{algorithm}_cache_query_sec"] = result_cc_stat(
            result, "Cache Query Time (s)"
        )
        row[f"{algorithm}_column_select_sec"] = result_cc_stat(
            result, "Column Selection Time (s)"
        )
        row[f"{algorithm}_cover_sec"] = result_cc_stat(
            result, "Cover Time (s)"
        )
        row[f"{algorithm}_uncover_sec"] = result_cc_stat(
            result, "Uncover Time (s)"
        )
        row[f"{algorithm}_column_select_calls"] = result_cc_stat(
            result, "Column Selection Calls"
        )
        row[f"{algorithm}_cover_calls"] = result_cc_stat(
            result, "Cover Calls"
        )
        row[f"{algorithm}_uncover_calls"] = result_cc_stat(
            result, "Uncover Calls"
        )
    if algorithm in ("dxd", "dxd_threshold"):
        row[f"{algorithm}_bfs_vertex_sum"] = result_cc_stat(
            result, "DXD Vertex Sum"
        )
        row[f"{algorithm}_bfs_edge_sum"] = result_cc_stat(
            result, "DXD Edge Sum"
        )
        row[f"{algorithm}_bfs_cpu_sec"] = result_cc_stat(
            result, "DXD BFS CPU"
        )
    if algorithm == "hybrid":
        row["hybrid_engine"] = args.hybrid_engine
        row["hybrid_runtime_policy"] = result_hybrid_or_cc_stat(
            result, "Runtime Policy"
        )
        row["hybrid_cc_stats_enabled"] = int(args.collect_cc_stats)
        row["hybrid_decrement_calls_N"] = result_hybrid_or_cc_stat(
            result, "Dyn Decrement Calls"
        )
        row["hybrid_deleted_edges_Ed"] = result_hybrid_or_cc_stat(
            result, "Ed Sum"
        )
        row["hybrid_deleted_vertices_Vd"] = result_hybrid_or_cc_stat(
            result, "Vd Sum"
        )
        row["hybrid_replacement_scan_steps_Er"] = (
            result_hybrid_or_cc_stat(result, "Er Sum")
        )
        row["hybrid_pre_update_vertices_V"] = result_hybrid_or_cc_stat(
            result, "V Before Sum"
        )
        row["hybrid_pre_update_edges_E"] = result_hybrid_or_cc_stat(
            result, "E Before Sum"
        )
        row["hybrid_ett_builds"] = (
            result_hybrid_or_cc_stat(result, "ETT Build Calls")
            or result_hybrid_or_cc_stat(result, "ETT Builds")
        )
        row["hybrid_bfs_queries"] = (
            result_hybrid_or_cc_stat(result, "BFS Calls")
            or result_hybrid_or_cc_stat(result, "BFS Queries")
        )


def recompute_solution_matches(row: dict[str, object]) -> None:
    solutions = {
        algorithm: str(row.get(f"{algorithm}_solutions", "") or "")
        for algorithm in ALGORITHM_ORDER
        if row.get(f"{algorithm}_solutions")
    }
    reference = next(iter(solutions.values()), "")
    for algorithm in ("pure_dyndxd", "hybrid"):
        value = solutions.get(algorithm)
        row[f"{algorithm}_solutions_match"] = (
            str(value == reference)
            if reference and value
            else ""
        )
    row["all_solutions_match"] = (
        str(len(set(solutions.values())) <= 1)
        if solutions
        else ""
    )

    dxz_status = str(row.get("dxz_status", "") or "")
    dyndxd_status = str(row.get("dyndxd_status", "") or "")
    if dxz_status and dyndxd_status:
        row["target"] = (
            dxz_status == "timeout" and dyndxd_status == "success"
        )


def merge_rows_by_instance(
    existing: list[dict[str, str]],
    replacements: dict[str, dict[str, object]],
) -> list[dict[str, object]]:
    merged: list[dict[str, object]] = []
    emitted: set[str] = set()
    for row in existing:
        instance = row.get("instance", "")
        if instance in replacements:
            if instance not in emitted:
                merged.append(dict(replacements[instance]))
                emitted.add(instance)
            continue
        merged.append(dict(row))
    for instance, row in replacements.items():
        if instance not in emitted:
            merged.append(dict(row))
    return merged


def make_hybrid_stats_row(
    result: RunResult,
    experiment_id: str,
    instance: str,
    threads: int,
    decision_log: Path,
) -> dict[str, object]:
    return {
        "experiment_id": experiment_id,
        "instance": instance,
        "threads": threads,
        "status": result.status,
        "solver_time_sec": result.solver_time_sec,
        "wall_time_sec": f"{result.wall_time_sec:.6f}",
        "solutions": result.solutions,
        "max_blocks": result.max_blocks,
        "model_size": result.graph_size,
        "runtime_policy": result_hybrid_or_cc_stat(
            result, "Runtime Policy"
        ),
        "cache_hits": result_cc_stat(result, "Cache Hits"),
        "cache_queries": result_cc_stat(result, "Cache Queries"),
        "cache_hit_rate": result_cc_stat(result, "Cache Hit Rate"),
        "component_query_calls": result_hybrid_or_cc_stat(
            result, "Component Query Calls"
        ),
        "component_query_time_s": result_hybrid_or_cc_stat(
            result, "Component Query Time"
        ),
        "component_query_cpu_s": result_hybrid_or_cc_stat(
            result, "Component Query CPU"
        ),
        "bfs_calls": result_hybrid_or_cc_stat(result, "BFS Calls"),
        "bfs_time_s": result_hybrid_or_cc_stat(result, "BFS Time"),
        "bfs_cpu_s": result_hybrid_or_cc_stat(result, "BFS CPU"),
        "dyn_decrement_calls": result_hybrid_or_cc_stat(
            result, "Dyn Decrement Calls"
        ),
        "dyn_increment_calls": result_hybrid_or_cc_stat(
            result, "Dyn Increment Calls"
        ),
        "dyn_query_calls": (
            result_hybrid_or_cc_stat(result, "Dyn Query Calls")
            or result_hybrid_or_cc_stat(result, "ETT Calls")
        ),
        "dyn_time_s": result_hybrid_or_cc_stat(result, "Dyn Time"),
        "dyn_cpu_s": result_hybrid_or_cc_stat(result, "Dyn CPU"),
        "bfs_dyn_cpu_s": result_hybrid_or_cc_stat(
            result, "BFS+Dyn CPU"
        ),
        "ett_build_calls": result_hybrid_or_cc_stat(
            result, "ETT Build Calls"
        ),
        "ett_build_time_s": result_hybrid_or_cc_stat(
            result, "ETT Build Time"
        ),
        "V_before_sum": result_hybrid_or_cc_stat(
            result, "V Before Sum"
        ),
        "E_before_sum": result_hybrid_or_cc_stat(
            result, "E Before Sum"
        ),
        "ET_before_sum": result_hybrid_or_cc_stat(
            result, "ET Before Sum"
        ),
        "EN_before_sum": result_hybrid_or_cc_stat(
            result, "EN Before Sum"
        ),
        "Vd_sum": result_hybrid_or_cc_stat(result, "Vd Sum"),
        "Ed_sum": result_hybrid_or_cc_stat(result, "Ed Sum"),
        "ETd_sum": result_hybrid_or_cc_stat(result, "ETd Sum"),
        "ENd_sum": result_hybrid_or_cc_stat(result, "ENd Sum"),
        "Er_sum": result_hybrid_or_cc_stat(result, "Er Sum"),
        "tree_edge_cuts": result_hybrid_or_cc_stat(
            result, "Tree Edge Cuts"
        ),
        "tree_edge_links": result_hybrid_or_cc_stat(
            result, "Tree Edge Links"
        ),
        "decision_log": str(decision_log),
    }


def algorithms_in_result_rows(
    rows: list[dict[str, object]],
) -> tuple[str, ...]:
    found = {
        algorithm
        for row in rows
        for algorithm in ALGORITHM_ORDER
        if row.get(f"{algorithm}_status") not in (None, "")
    }
    return tuple(
        algorithm for algorithm in ALGORITHM_ORDER if algorithm in found
    )


def resume_timeout_experiment(
    args: argparse.Namespace,
    solver: Path,
    graph_dir: Path | None,
    instances: list[Path],
) -> int:
    try:
        run_dir = find_latest_experiment_dir(args.result_dir.resolve())
    except FileNotFoundError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 2

    experiment_id = run_dir.name
    log_dir = run_dir / "logs"
    csv_path = run_dir / "results.csv"
    summary_path = run_dir / "summary.csv"
    hybrid_stats_path = run_dir / "hybrid_stats.csv"
    hybrid_totals_path = run_dir / "hybrid_stats_summary.csv"
    hybrid_decisions_path = run_dir / "hybrid_decisions.csv"
    thread_stats_path = run_dir / "thread_stats.csv"
    search_stats_path = run_dir / "search_stats.csv"
    decision_log_dir = (
        args.hybrid_decision_log_dir.resolve()
        if args.hybrid_decision_log_dir is not None
        else run_dir / "hybrid_decisions"
    )

    result_rows = read_csv_rows(csv_path)
    if not result_rows:
        print(f"[error] no result rows found in {csv_path}", file=sys.stderr)
        return 2
    instances_by_name = {path.name: path for path in instances}
    pending: list[
        tuple[dict[str, str], Path, tuple[str, ...]]
    ] = []
    for row in result_rows:
        timeout_algorithms = tuple(
            algorithm
            for algorithm in args.algorithms
            if row.get(f"{algorithm}_status") == "timeout"
        )
        if not timeout_algorithms:
            continue
        instance = instances_by_name.get(row.get("instance", ""))
        if instance is None:
            print(
                f"[warning] instance not found: {row.get('instance', '')}",
                file=sys.stderr,
            )
            continue
        pending.append((row, instance, timeout_algorithms))

    if args.limit > 0:
        pending = pending[: args.limit]
    if not pending:
        print(
            f"No selected timeout cases to resume in {run_dir}",
            flush=True,
        )
        return 0

    print(f"Resume experiment: {run_dir}")
    print(f"Experiment:       {experiment_id}")
    print(f"Solver:           {solver}")
    print(f"Instances:        {len(pending)}")
    print(
        "Algorithms:       "
        + " ".join(args.algorithms)
    )
    print(f"Workers:          {args.workers}")
    print("CC stats:         enabled")
    print(f"CSV:              {csv_path}")
    decision_log_dir.mkdir(parents=True, exist_ok=True)

    replacement_rows: dict[str, dict[str, object]] = {}
    rerun_algorithm_rows: dict[
        str, dict[str, dict[str, object]]
    ] = {algorithm: {} for algorithm in args.algorithms}
    rerun_hybrid_stats: dict[str, dict[str, object]] = {}
    rerun_hybrid_decisions: dict[str, list[dict[str, str]]] = {}
    rerun_search_rows: dict[tuple[str, str], list[dict[str, str]]] = {}
    rerun_search_keys: set[tuple[str, str]] = set()
    rerun_thread_rows: dict[str, list[dict[str, str]]] = {}

    for index, (existing_row, instance, timeout_algorithms) in enumerate(
        pending, start=1
    ):
        print(
            f"[{index}/{len(pending)}] {instance.name}: "
            f"{', '.join(timeout_algorithms)}",
            flush=True,
        )
        try:
            (
                matrix_rows,
                matrix_cols,
                _component_rows,
                _component_cols,
                _areas,
            ) = read_matrix_components(instance)
        except (OSError, ValueError) as exc:
            print(
                f"  component scan failed: {exc}",
                file=sys.stderr,
                flush=True,
            )
            matrix_rows = matrix_cols = None

        graph_vertices = graph_edges = None
        if graph_dir is not None:
            graph_path = graph_dir / f"{instance.stem}.in"
            if graph_path.is_file():
                try:
                    graph_vertices, graph_edges = read_graph_size(graph_path)
                except (OSError, ValueError) as exc:
                    print(
                        f"  graph scan failed: {exc}",
                        file=sys.stderr,
                        flush=True,
                    )

        jobs = algorithm_jobs(
            args,
            instance,
            log_dir,
            decision_log_dir,
            timeout_algorithms,
        )
        for _, message, _ in jobs:
            print(message, flush=True)
        algorithm_results = execute_algorithm_jobs(
            args, solver, instance, jobs
        )

        updated_row = dict(existing_row)
        if matrix_rows is not None:
            updated_row["rows"] = matrix_rows
        if matrix_cols is not None:
            updated_row["cols"] = matrix_cols
        if graph_vertices is not None:
            updated_row["graph_vertices"] = graph_vertices
        if graph_edges is not None:
            updated_row["graph_edges"] = graph_edges

        search_labels = {
            "dxz": "DXZ",
            "dxd": "DXD",
            "ddxd": "DynDXD",
            "pure_dyndxd": "DynDXD-pure",
            "hybrid": "Hybrid",
        }
        for algorithm in timeout_algorithms:
            result = algorithm_results[algorithm]
            apply_algorithm_result(updated_row, algorithm, result, args)
            rerun_algorithm_rows[algorithm][instance.name] = (
                make_algorithm_output_row(
                    result=result,
                    experiment_id=experiment_id,
                    instance=instance.name,
                    rows=matrix_rows,
                    cols=matrix_cols,
                    graph_vertices=graph_vertices,
                    graph_edges=graph_edges,
                    threads={
                        "dxz": args.dxz_threads,
                        "dxd": args.dxd_threads,
                        "dxd_threshold": args.dxd_threshold_threads,
                        "ddxd": args.dyndxd_threads,
                        "pure_dyndxd": args.dyndxd_threads,
                        "hybrid": args.hybrid_threads,
                    }[algorithm],
                    hybrid_engine=(
                        args.hybrid_engine
                        if algorithm == "hybrid"
                        else ""
                    ),
                )
            )

            cache_rate = result_cc_stat(result, "Cache Hit Rate")
            solver_time = (
                f"{result.solver_time_sec}s"
                if result.solver_time_sec is not None
                else "n/a"
            )
            print(
                f"  {DISPLAY_NAMES[algorithm]}="
                f"{result.status}/{solver_time}, "
                f"cache_hit_rate={cache_rate or 'n/a'}",
                flush=True,
            )

            if algorithm in search_labels:
                search_key = (
                    instance.name,
                    search_labels[algorithm],
                )
                rerun_search_keys.add(search_key)
                if result.search_stats:
                    rerun_search_rows[(instance.name, algorithm)] = [
                        {
                            "experiment_id": experiment_id,
                            "instance": instance.name,
                            "algorithm": search_labels[algorithm],
                            **stats,
                        }
                        for stats in result.search_stats
                    ]
            if result.thread_stats:
                rerun_thread_rows[instance.name] = [
                    {
                        "experiment_id": experiment_id,
                        "instance": instance.name,
                        **stats,
                    }
                    for stats in result.thread_stats
                ]

            if algorithm == "hybrid":
                hybrid_decision_log = (
                    decision_log_dir / f"{instance.stem}.decisions.csv"
                )
                rerun_hybrid_stats[instance.name] = make_hybrid_stats_row(
                    result=result,
                    experiment_id=experiment_id,
                    instance=instance.name,
                    threads=args.hybrid_threads,
                    decision_log=hybrid_decision_log,
                )
                if args.stats_mode:
                    rerun_hybrid_decisions[instance.name] = [
                        {
                            "experiment_id": experiment_id,
                            "instance": instance.name,
                            **decision,
                        }
                        for decision in read_decision_rows(
                            hybrid_decision_log
                        )
                    ]

        recompute_solution_matches(updated_row)
        replacement_rows[instance.name] = updated_row

    merged_results = merge_rows_by_instance(
        result_rows, replacement_rows
    )
    write_sparse_csv(csv_path, merged_results, CSV_FIELDS)

    for algorithm, replacements in rerun_algorithm_rows.items():
        if not replacements:
            continue
        algorithm_path = run_dir / f"{algorithm}.csv"
        existing = read_csv_rows(algorithm_path)
        merged = merge_rows_by_instance(existing, replacements)
        write_sparse_csv(algorithm_path, merged, ALGORITHM_CSV_FIELDS)

    if rerun_hybrid_stats:
        merged_hybrid_stats = merge_rows_by_instance(
            read_csv_rows(hybrid_stats_path),
            rerun_hybrid_stats,
        )
        write_sparse_csv(
            hybrid_stats_path,
            merged_hybrid_stats,
            HYBRID_STATS_FIELDS,
        )
        write_hybrid_totals(
            hybrid_totals_path,
            [
                {
                    key: str(value)
                    for key, value in row.items()
                }
                for row in merged_hybrid_stats
            ],
        )

    if rerun_hybrid_decisions:
        existing_decisions = [
            row
            for row in read_csv_rows(hybrid_decisions_path)
            if row.get("instance") not in rerun_hybrid_decisions
        ]
        updated_decisions = existing_decisions + [
            row
            for rows in rerun_hybrid_decisions.values()
            for row in rows
        ]
        if updated_decisions:
            write_sparse_csv(
                hybrid_decisions_path,
                updated_decisions,
                DECISION_FIELDS,
            )
        else:
            with hybrid_decisions_path.open(
                "w", newline="", encoding="utf-8"
            ) as stream:
                csv.DictWriter(
                    stream, fieldnames=DECISION_FIELDS
                ).writeheader()

    if rerun_search_keys:
        existing_search = [
            row
            for row in read_csv_rows(search_stats_path)
            if (row.get("instance"), row.get("algorithm"))
            not in rerun_search_keys
        ]
        updated_search = existing_search + [
            row
            for rows in rerun_search_rows.values()
            for row in rows
        ]
        if updated_search:
            write_sparse_csv(
                search_stats_path,
                updated_search,
                ["algorithm", *SEARCH_STATS_FIELDS],
            )
        else:
            with search_stats_path.open(
                "w", newline="", encoding="utf-8"
            ) as stream:
                csv.DictWriter(
                    stream,
                    fieldnames=["algorithm", *SEARCH_STATS_FIELDS],
                ).writeheader()

    if rerun_thread_rows:
        existing_threads = [
            row
            for row in read_csv_rows(thread_stats_path)
            if row.get("instance") not in rerun_thread_rows
        ]
        updated_threads = existing_threads + [
            row
            for rows in rerun_thread_rows.values()
            for row in rows
        ]
        write_sparse_csv(
            thread_stats_path,
            updated_threads,
            THREAD_STATS_FIELDS,
        )

    summary_algorithms = algorithms_in_result_rows(merged_results)
    existing_summary = {
        row.get("algorithm", ""): row
        for row in read_csv_rows(summary_path)
    }
    default_threads = {
        "dxz": args.dxz_threads,
        "dxd": args.dxd_threads,
        "dxd_threshold": args.dxd_threshold_threads,
        "ddxd": args.dyndxd_threads,
        "pure_dyndxd": args.dyndxd_threads,
        "hybrid": args.hybrid_threads,
    }
    thread_counts = {}
    for algorithm in summary_algorithms:
        existing_value = existing_summary.get(algorithm, {}).get(
            "threads", ""
        )
        thread_counts[algorithm] = (
            int(float(existing_value))
            if existing_value not in (None, "")
            else default_threads[algorithm]
        )
    write_algorithm_summary(
        summary_path,
        merged_results,
        summary_algorithms,
        thread_counts,
    )

    print(f"Updated. CSV: {csv_path}")
    print(f"Algorithm summary: {summary_path}")
    if hybrid_stats_path.exists():
        print(f"Hybrid statistics: {hybrid_stats_path}")
        print(f"Hybrid totals:     {hybrid_totals_path}")
        print(f"Hybrid decisions:  {hybrid_decisions_path}")
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Compare 8-thread DXD (BFS decomposition) with adaptive "
            "Hybrid DynDXD (conditional ETT decremental updates)."
        )
    )
    parser.add_argument("--solver", type=Path, default=DEFAULT_SOLVER)
    parser.add_argument("--input-dir", type=Path, default=DEFAULT_INPUT_DIR)
    parser.add_argument(
        "--graph-dir",
        type=Path,
        default=None,
        help=(
            "Directory containing normalized <instance>.in graph files. "
            "Defaults to <input-dir>/../inputs when it exists."
        ),
    )
    parser.add_argument("--pattern", default="*.txt")
    parser.add_argument("--result-dir", type=Path, default=DEFAULT_RESULT_DIR)
    parser.add_argument(
        "--algorithms",
        nargs="+",
        choices=(
            "dxz",
            "dxd",
            "dxd_threshold",
            "dxd_threhold",
            "ddxd",
            "pure_dyndxd",
            "hybrid",
        ),
        default=("dxd", "hybrid"),
        help=(
            "Solvers to run. Default: dxd hybrid. "
            "dxd_threhold is accepted as a compatibility alias for "
            "dxd_threshold. "
            "Use pure_dyndxd for pure DynDXD and hybrid for the unified "
            "lock-free Hybrid scheduler."
        ),
    )
    parser.add_argument(
        "--dxd-threads",
        type=int,
        default=8,
        help="OpenMP threads passed to DXD (default: 8).",
    )
    parser.add_argument(
        "--dxd-threshold-threads",
        "--dxd_threhold-threads",
        dest="dxd_threshold_threads",
        type=int,
        default=8,
        help=(
            "OpenMP threads passed to DXD with BFS thresholds "
            "(default: 8). The misspelled alias is accepted for "
            "compatibility."
        ),
    )
    parser.add_argument(
        "--dyndxd-threads",
        type=int,
        default=8,
        help="OpenMP threads passed to DynDXD (default: 8).",
    )
    parser.add_argument(
        "--hybrid-threads",
        type=int,
        default=8,
        help="Maximum Hybrid scheduler threads (default: 8).",
    )
    parser.add_argument(
        "--hybrid-engine",
        choices=("runtime", "legacy"),
        default="runtime",
        help="Hybrid implementation passed to --alg hybrid.",
    )
    parser.add_argument(
        "--dxz-threads",
        type=int,
        default=1,
        help="Threads passed to DXZ; its current search is not block-parallel (default: 1).",
    )
    parser.add_argument("--cc-ett-max-calls", type=int, default=1)
    parser.add_argument(
        "--cc-bfs-max-calls",
        type=int,
        default=10,
        help="Stop DynDXD BFS decomposition after N BFS queries (0: unlimited).",
    )
    size_group = parser.add_mutually_exclusive_group()
    size_group.add_argument(
        "--report-dnnf-size",
        dest="report_dnnf_size",
        action="store_true",
        help="Ask DXD/DynDXD to print DNNF Size.",
    )
    size_group.add_argument(
        "--skip-model-size",
        dest="report_dnnf_size",
        action="store_false",
        help="Skip DNNF Size output when it is not needed.",
    )
    parser.set_defaults(report_dnnf_size=True)
    parser.add_argument(
        "--enable-cc-stats",
        action="store_true",
        help=(
            "Collect CC metrics and cache hits/queries/hit-rate for all "
            "supported selected algorithms. Single-thread DXZ/DXD also "
            "records cumulative cache-query, column-selection, cover, and "
            "uncover time. Disabled by default."
        ),
    )
    parser.add_argument(
        "--hybrid-ett-area-divisor",
        type=int,
        default=10,
        help=(
            "Hybrid starts the minimum-block ETT path when residual area "
            "is below initial area divided by this value (default: 10)."
        ),
    )
    parser.add_argument(
        "--threshold-ratio",
        type=float,
        default=0.5,
        help="Shared Hybrid/DXD-threshold ratio (default: 0.5).",
    )
    parser.add_argument(
        "--stats-mode",
        "--hybrid-stats",
        dest="stats_mode",
        action="store_true",
        help=(
            "Enable statistics for every selected algorithm. Single-thread "
            "DXZ/DXD record detailed cumulative operation timings, and a "
            "decision log is written when Hybrid is selected."
        ),
    )
    parser.add_argument(
        "--resume-timeout",
        action="store_true",
        help=(
            "Re-run only timed-out algorithm/instance pairs in the latest "
            "experiment under --result-dir and update that experiment in "
            "place. CC cache statistics are enabled automatically."
        ),
    )
    parser.add_argument(
        "--hybrid-decision-log-dir",
        type=Path,
        default=None,
        help=(
            "Directory for per-instance Hybrid decision CSVs. Defaults to "
            "<run-dir>/hybrid_decisions in stats mode."
        ),
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help=(
            "Number of selected algorithms to run concurrently for each "
            "instance (default: 1). Use 4 for the four-algorithm statistics "
            "sweep."
        ),
    )
    parser.add_argument("--solver-time-limit", type=int, default=1500)
    parser.add_argument(
        "--memory-limit-mib", type=int, default=32768,
        help="Address-space limit per DXZ/DXD process in MiB (default: 32768).",
    )
    parser.add_argument(
        "--process-timeout",
        type=int,
        default=1800,
        help=(
            "Fallback hard wall-clock timeout for a solver run. Prefer the "
            "per-algorithm timeout options during screening."
        ),
    )
    parser.add_argument(
        "--dxz-process-timeout",
        type=int,
        default=1500,
        help="Hard wall-clock timeout for DXZ, including startup and cleanup.",
    )
    parser.add_argument(
        "--dxd-process-timeout",
        type=int,
        default=1500,
        help="Hard wall-clock timeout for DXD.",
    )
    parser.add_argument(
        "--dyndxd-process-timeout",
        type=int,
        default=None,
        help=(
            "Hard wall-clock timeout for DynDXD. Leave a small grace period "
            "over --solver-time-limit for cleanup."
        ),
    )
    parser.add_argument(
        "--hybrid-process-timeout",
        type=int,
        default=1500,
        help="Hard wall-clock timeout for each Hybrid variant.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Run only the first N sorted instances; 0 means all.",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Pass -d so DynDXD emits per-task cache and timing diagnostics.",
    )
    parser.add_argument(
        "--pure-dyndxd",
        action="store_true",
        help=(
            "Pass --pure-dyndxd so DynDXD keeps ETT enabled after root "
            "initialization without BFS fallback or an ETT call limit."
        ),
    )
    parser.add_argument(
        "--target-policy",
        choices=("none", "any", "all"),
        default="none",
        help=(
            "Exit non-zero unless the target (DXZ timeout and DynDXD success) "
            "is met by any or all instances (default: none)."
        ),
    )
    args = parser.parse_args()
    if not 1 <= args.memory_limit_mib <= 2147483647:
        parser.error("--memory-limit-mib must be a positive 32-bit integer")
    args.algorithms = tuple(
        dict.fromkeys(
            ALGORITHM_ALIASES.get(algorithm, algorithm)
            for algorithm in args.algorithms
        )
    )
    if args.resume_timeout:
        args.enable_cc_stats = True
    if args.stats_mode:
        args.enable_cc_stats = True
        args.report_dnnf_size = True
    args.collect_cc_stats = args.enable_cc_stats
    if args.pure_dyndxd and "ddxd" not in args.algorithms:
        parser.error("--pure-dyndxd requires ddxd in --algorithms")
    if (
        args.target_policy != "none"
        and not {"dxz", "ddxd"}.issubset(args.algorithms)
    ):
        parser.error(
            "target policies require both dxz and ddxd in --algorithms"
        )
    args.dxz_process_timeout = (
        args.dxz_process_timeout
        if args.dxz_process_timeout is not None
        else args.process_timeout
    )
    args.dxd_process_timeout = (
        args.dxd_process_timeout
        if args.dxd_process_timeout is not None
        else args.process_timeout
    )
    args.dyndxd_process_timeout = (
        args.dyndxd_process_timeout
        if args.dyndxd_process_timeout is not None
        else args.process_timeout
    )
    args.hybrid_process_timeout = (
        args.hybrid_process_timeout
        if args.hybrid_process_timeout is not None
        else args.process_timeout
    )
    if (
        args.dxz_process_timeout < 1
        or args.dxd_process_timeout < 1
        or args.dyndxd_process_timeout < 1
        or args.hybrid_process_timeout < 1
    ):
        parser.error("process timeouts must be >= 1 second")
    if args.hybrid_ett_area_divisor < 1:
        parser.error("--hybrid-ett-area-divisor must be >= 1")
    if not 0.0 <= args.threshold_ratio <= 1.0:
        parser.error("--threshold-ratio must be in [0,1]")
    for option, value in (
        ("--workers", args.workers),
        ("--dxz-threads", args.dxz_threads),
        ("--dxd-threads", args.dxd_threads),
        ("--dxd-threshold-threads", args.dxd_threshold_threads),
        ("--dyndxd-threads", args.dyndxd_threads),
        ("--hybrid-threads", args.hybrid_threads),
    ):
        if value < 1:
            parser.error(f"{option} must be >= 1")
    return args


def main() -> int:
    args = parse_args()
    selected_algorithms = set(args.algorithms)
    solver = args.solver.resolve()
    input_dir = args.input_dir.resolve()
    if not solver.is_file():
        print(f"[error] solver not found: {solver}", file=sys.stderr)
        return 2
    if not input_dir.is_dir():
        print(f"[error] input directory not found: {input_dir}", file=sys.stderr)
        return 2

    inferred_graph_dir = input_dir.parent / "inputs"
    graph_dir = (
        args.graph_dir.resolve()
        if args.graph_dir is not None
        else None
    )
    if graph_dir is not None and not graph_dir.is_dir():
        print(f"[error] graph directory not found: {graph_dir}", file=sys.stderr)
        return 2

    instances = sorted(input_dir.glob(args.pattern))
    if args.limit > 0 and not args.resume_timeout:
        instances = instances[: args.limit]
    if not instances:
        print(f"[error] no instances matched {input_dir / args.pattern}", file=sys.stderr)
        return 2
    if graph_dir is None and inferred_graph_dir.is_dir():
        inferred_matches = sum(
            (inferred_graph_dir / f"{instance.stem}.in").is_file()
            for instance in instances
        )
        if inferred_matches == len(instances):
            graph_dir = inferred_graph_dir.resolve()
    graph_matches = 0
    if graph_dir is not None:
        graph_matches = sum(
            (graph_dir / f"{instance.stem}.in").is_file()
            for instance in instances
        )
        if graph_matches != len(instances):
            print(
                "[warning] graph-dir stem matching: "
                f"{graph_matches}/{len(instances)} instances found; "
                "unmatched graph_vertices/graph_edges will be empty",
                file=sys.stderr,
                flush=True,
            )

    if args.resume_timeout:
        return resume_timeout_experiment(
            args,
            solver,
            graph_dir,
            instances,
        )

    experiment_id = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    run_dir = args.result_dir.resolve() / experiment_id
    log_dir = run_dir / "logs"
    run_dir.mkdir(parents=True, exist_ok=True)
    csv_path = run_dir / "results.csv"
    summary_path = run_dir / "summary.csv"
    hybrid_stats_path = run_dir / "hybrid_stats.csv"
    hybrid_totals_path = run_dir / "hybrid_stats_summary.csv"
    hybrid_decisions_path = run_dir / "hybrid_decisions.csv"
    thread_stats_path = run_dir / "thread_stats.csv"
    search_stats_path = run_dir / "search_stats.csv"
    decision_log_dir = (
        args.hybrid_decision_log_dir.resolve()
        if args.hybrid_decision_log_dir is not None
        else run_dir / "hybrid_decisions"
    )
    algorithm_csv_paths = {
        algorithm: run_dir / f"{algorithm}.csv"
        for algorithm in args.algorithms
    }
    if args.stats_mode:
        decision_log_dir.mkdir(parents=True, exist_ok=True)

    print(f"Experiment: {experiment_id}")
    print(f"Solver:     {solver}")
    print(f"Instances:  {len(instances)} from {input_dir}")
    print(f"Graphs:     {graph_dir if graph_dir is not None else 'not found'}")
    print(f"Algorithms: {' '.join(args.algorithms)}")
    print(f"Workers:    {args.workers}")
    print(f"Mode:       {'statistics' if args.stats_mode else 'normal'}")
    print(f"CC stats:   {'enabled' if args.collect_cc_stats else 'disabled'}")
    print(
        f"Model size: {'enabled' if args.report_dnnf_size else 'disabled'}"
    )
    print(f"CSV:        {csv_path}")

    target_results: list[bool] = []
    result_rows: list[dict[str, object]] = []
    algorithm_result_rows: dict[
        str, list[dict[str, object]]
    ] = {
        algorithm: [] for algorithm in args.algorithms
    }
    with csv_path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=CSV_FIELDS)
        writer.writeheader()
        stream.flush()

        for index, instance in enumerate(instances, start=1):
            print(f"[{index}/{len(instances)}] {instance.name}", flush=True)
            try:
                matrix_rows, matrix_cols, component_rows, component_cols, areas = (
                    read_matrix_components(instance)
                )
            except (OSError, ValueError) as exc:
                print(f"  component scan failed: {exc}", file=sys.stderr, flush=True)
                matrix_rows = matrix_cols = None
                component_rows = component_cols = areas = []

            graph_vertices = graph_edges = None
            if graph_dir is not None:
                graph_path = graph_dir / f"{instance.stem}.in"
                if graph_path.is_file():
                    try:
                        graph_vertices, graph_edges = read_graph_size(
                            graph_path
                        )
                    except (OSError, ValueError) as exc:
                        print(
                            f"  graph scan failed: {exc}",
                            file=sys.stderr,
                            flush=True,
                        )

            dxz_log = log_dir / f"{instance.stem}.dxz.log"
            dxd_log = log_dir / f"{instance.stem}.dxd.log"
            dxd_threshold_log = (
                log_dir / f"{instance.stem}.dxd_threshold.log"
            )
            ddxd_log = log_dir / f"{instance.stem}.dyndxd.log"
            pure_dyndxd_log = log_dir / f"{instance.stem}.pure_dyndxd.log"
            hybrid_log = log_dir / f"{instance.stem}.hybrid.log"
            hybrid_decision_log = (
                decision_log_dir / f"{instance.stem}.decisions.csv"
            )

            jobs: list[
                tuple[str, str, dict[str, object]]
            ] = []
            if "dxz" in selected_algorithms:
                jobs.append(
                    (
                        "dxz",
                        f"  DXZ ({args.dxz_threads} thread)",
                        {
                            "algorithm": "dxz",
                            "threads": args.dxz_threads,
                            "process_timeout": args.dxz_process_timeout,
                            "log_path": dxz_log,
                        },
                    )
                )

            if "dxd" in selected_algorithms:
                jobs.append(
                    (
                        "dxd",
                        f"  DXD ({args.dxd_threads} threads)",
                        {
                            "algorithm": "dxd",
                            "threads": args.dxd_threads,
                            "process_timeout": args.dxd_process_timeout,
                            "log_path": dxd_log,
                        },
                    )
                )

            if "dxd_threshold" in selected_algorithms:
                jobs.append(
                    (
                        "dxd_threshold",
                        "  DXD-threshold "
                        f"({args.dxd_threshold_threads} threads, "
                        f"ratio={args.threshold_ratio:g})",
                        {
                            "algorithm": "dxd_threshold",
                            "threads": args.dxd_threshold_threads,
                            "process_timeout": args.dxd_process_timeout,
                            "log_path": dxd_threshold_log,
                            "threshold_ratio": args.threshold_ratio,
                        },
                    )
                )

            if "ddxd" in selected_algorithms:
                dyndxd_mode = (
                    "pure" if args.pure_dyndxd else "adaptive"
                )
                jobs.append(
                    (
                        "ddxd",
                        f"  DynDXD ({args.dyndxd_threads} threads, "
                        f"{dyndxd_mode})",
                        {
                            "algorithm": "ddxd",
                            "threads": args.dyndxd_threads,
                            "process_timeout": args.dyndxd_process_timeout,
                            "log_path": ddxd_log,
                            "debug": args.debug,
                            "pure_dyndxd": args.pure_dyndxd,
                        },
                    )
                )

            if "pure_dyndxd" in selected_algorithms:
                jobs.append(
                    (
                        "pure_dyndxd",
                        f"  DynDXD-pure ({args.dyndxd_threads} threads)",
                        {
                            "algorithm": "pure_dyndxd",
                            "threads": args.dyndxd_threads,
                            "cc_ett_max_calls": 0,
                            "cc_bfs_max_calls": 0,
                            "process_timeout": args.dyndxd_process_timeout,
                            "log_path": pure_dyndxd_log,
                            "debug": args.debug,
                        },
                    )
                )

            if "hybrid" in selected_algorithms:
                jobs.append(
                    (
                        "hybrid",
                        f"  Hybrid-{args.hybrid_engine} "
                        f"({args.hybrid_threads} threads)",
                        {
                            "algorithm": "hybrid",
                            "threads": args.hybrid_threads,
                            "process_timeout": args.hybrid_process_timeout,
                            "log_path": hybrid_log,
                            "debug": args.debug,
                            "hybrid_ett_area_divisor":
                                args.hybrid_ett_area_divisor,
                            "threshold_ratio": args.threshold_ratio,
                            "hybrid_runtime_policy": True,
                            "hybrid_engine": args.hybrid_engine,
                            "hybrid_decision_log": (
                                hybrid_decision_log
                                if args.stats_mode
                                else None
                            ),
                        },
                    )
                )

            for _, message, _ in jobs:
                print(message, flush=True)

            algorithm_results = execute_algorithm_jobs(args, solver, instance, jobs)

            dxz = algorithm_results.get("dxz")
            dxd = algorithm_results.get("dxd")
            dxd_threshold = algorithm_results.get("dxd_threshold")
            dyndxd = algorithm_results.get("ddxd")
            pure_dyndxd = algorithm_results.get("pure_dyndxd")
            hybrid = algorithm_results.get("hybrid")

            for algorithm, result, threads in (
                ("dxz", dxz, args.dxz_threads),
                ("dxd", dxd, args.dxd_threads),
                (
                    "dxd_threshold",
                    dxd_threshold,
                    args.dxd_threshold_threads,
                ),
                ("ddxd", dyndxd, args.dyndxd_threads),
                (
                    "pure_dyndxd",
                    pure_dyndxd,
                    args.dyndxd_threads,
                ),
                ("hybrid", hybrid, args.hybrid_threads),
            ):
                if result is None:
                    continue
                algorithm_result_rows[algorithm].append(
                    make_algorithm_output_row(
                        result=result,
                        experiment_id=experiment_id,
                        instance=instance.name,
                        rows=matrix_rows,
                        cols=matrix_cols,
                        graph_vertices=graph_vertices,
                        graph_edges=graph_edges,
                        threads=threads,
                        hybrid_engine=(
                            args.hybrid_engine
                            if algorithm == "hybrid"
                            else ""
                        ),
                    )
                )

            speedup = None
            if (
                dxz is not None
                and dyndxd is not None
                and dxz.status == "success"
                and dyndxd.status == "success"
                and dxz.solver_time_sec
                and dyndxd.solver_time_sec
            ):
                speedup = dxz.solver_time_sec / dyndxd.solver_time_sec

            solutions_match = ""
            if dxz is not None and dyndxd is not None and dxz.solutions and dyndxd.solutions:
                solutions_match = str(dxz.solutions == dyndxd.solutions)
            dxd_solutions_match = ""
            if dxz is not None and dxd is not None and dxz.solutions and dxd.solutions:
                dxd_solutions_match = str(dxz.solutions == dxd.solutions)
            dyndxd_solutions_match = ""
            if dxz is not None and dyndxd is not None and dxz.solutions and dyndxd.solutions:
                dyndxd_solutions_match = str(dxz.solutions == dyndxd.solutions)
            reference_result = next(
                (
                    result
                    for result in (
                        dxz,
                        dxd,
                        dxd_threshold,
                        dyndxd,
                        pure_dyndxd,
                        hybrid,
                    )
                    if result is not None and result.solutions
                ),
                None,
            )

            def matches_reference(result: RunResult | None) -> str:
                if (
                    reference_result is None
                    or result is None
                    or not result.solutions
                ):
                    return ""
                return str(result.solutions == reference_result.solutions)

            pure_dyndxd_solutions_match = matches_reference(pure_dyndxd)
            hybrid_solutions_match = matches_reference(hybrid)
            all_solutions_match = ""
            solution_results = [
                result
                for result in (
                    dxz,
                    dxd,
                    dxd_threshold,
                    dyndxd,
                    pure_dyndxd,
                    hybrid,
                )
                if result is not None and result.solutions
            ]
            if solution_results:
                all_solutions_match = str(
                    all(
                        result.solutions
                        == solution_results[0].solutions
                        for result in solution_results[1:]
                    )
                )

            target_evaluated = dxz is not None and dyndxd is not None
            if target_evaluated:
                target_met = (
                    dxz.status == "timeout" and dyndxd.status == "success"
                )
                target_results.append(target_met)
                if target_met:
                    target_reason = "DXZ timeout; DynDXD success"
                elif dxz.status != "timeout":
                    target_reason = f"DXZ status is {dxz.status}, not timeout"
                else:
                    target_reason = (
                        f"DynDXD status is {dyndxd.status}, not success"
                    )
            else:
                target_met = ""
                target_reason = "requires DXZ and DynDXD"

            fallback_result = next(
                (
                    result
                    for result in (
                        hybrid,
                        pure_dyndxd,
                        dyndxd,
                        dxd_threshold,
                        dxd,
                        dxz,
                    )
                    if result is not None
                ),
                None,
            )
            result_row = {
                    "experiment_id": experiment_id,
                    "instance": instance.name,
                    "rows": (
                        matrix_rows
                        if matrix_rows is not None
                        else fallback_result.rows
                        if fallback_result is not None
                        else ""
                    ),
                    "cols": (
                        matrix_cols
                        if matrix_cols is not None
                        else fallback_result.cols
                        if fallback_result is not None
                        else ""
                    ),
                    "graph_vertices": graph_vertices,
                    "graph_edges": graph_edges,
                    "dxz_status": dxz.status if dxz is not None else "",
                    "dxz_solver_time_sec": (
                        dxz.solver_time_sec if dxz is not None else ""
                    ),
                    "dxz_solutions": (
                        dxz.solutions if dxz is not None else ""
                    ),
                    "dxz_max_blocks": (
                        dxz.max_blocks if dxz is not None else ""
                    ),
                    "dxz_model_size": (
                        dxz.graph_size if dxz is not None else ""
                    ),
                    "dxz_cache_hits": result_cc_stat(
                        dxz, "Cache Hits"
                    ),
                    "dxz_cache_queries": result_cc_stat(
                        dxz, "Cache Queries"
                    ),
                    "dxz_cache_hit_rate": result_cc_stat(
                        dxz, "Cache Hit Rate"
                    ),
                    "dxz_cache_query_sec": result_cc_stat(
                        dxz, "Cache Query Time (s)"
                    ),
                    "dxz_column_select_sec": result_cc_stat(
                        dxz, "Column Selection Time (s)"
                    ),
                    "dxz_cover_sec": result_cc_stat(
                        dxz, "Cover Time (s)"
                    ),
                    "dxz_uncover_sec": result_cc_stat(
                        dxz, "Uncover Time (s)"
                    ),
                    "dxz_column_select_calls": result_cc_stat(
                        dxz, "Column Selection Calls"
                    ),
                    "dxz_cover_calls": result_cc_stat(
                        dxz, "Cover Calls"
                    ),
                    "dxz_uncover_calls": result_cc_stat(
                        dxz, "Uncover Calls"
                    ),
                    "dxd_threads": args.dxd_threads if dxd is not None else "",
                    "dxd_status": dxd.status if dxd is not None else "",
                    "dxd_solver_time_sec": (
                        dxd.solver_time_sec if dxd is not None else ""
                    ),
                    "dxd_solutions": dxd.solutions if dxd is not None else "",
                    "dxd_max_blocks": dxd.max_blocks if dxd is not None else "",
                    "dxd_model_size": (
                        dxd.graph_size if dxd is not None else ""
                    ),
                    "dxd_bfs_vertex_sum": result_cc_stat(
                        dxd, "DXD Vertex Sum"
                    ),
                    "dxd_bfs_edge_sum": result_cc_stat(
                        dxd, "DXD Edge Sum"
                    ),
                    "dxd_bfs_cpu_sec": result_cc_stat(
                        dxd, "DXD BFS CPU"
                    ),
                    "dxd_cache_hits": result_cc_stat(
                        dxd, "Cache Hits"
                    ),
                    "dxd_cache_queries": result_cc_stat(
                        dxd, "Cache Queries"
                    ),
                    "dxd_cache_hit_rate": result_cc_stat(
                        dxd, "Cache Hit Rate"
                    ),
                    "dxd_cache_query_sec": result_cc_stat(
                        dxd, "Cache Query Time (s)"
                    ),
                    "dxd_column_select_sec": result_cc_stat(
                        dxd, "Column Selection Time (s)"
                    ),
                    "dxd_cover_sec": result_cc_stat(
                        dxd, "Cover Time (s)"
                    ),
                    "dxd_uncover_sec": result_cc_stat(
                        dxd, "Uncover Time (s)"
                    ),
                    "dxd_column_select_calls": result_cc_stat(
                        dxd, "Column Selection Calls"
                    ),
                    "dxd_cover_calls": result_cc_stat(
                        dxd, "Cover Calls"
                    ),
                    "dxd_uncover_calls": result_cc_stat(
                        dxd, "Uncover Calls"
                    ),
                    "dxd_threshold_threads": (
                        args.dxd_threshold_threads
                        if dxd_threshold is not None
                        else ""
                    ),
                    "dxd_threshold_status": (
                        dxd_threshold.status
                        if dxd_threshold is not None
                        else ""
                    ),
                    "dxd_threshold_solver_time_sec": (
                        dxd_threshold.solver_time_sec
                        if dxd_threshold is not None
                        else ""
                    ),
                    "dxd_threshold_solutions": (
                        dxd_threshold.solutions
                        if dxd_threshold is not None
                        else ""
                    ),
                    "dxd_threshold_max_blocks": (
                        dxd_threshold.max_blocks
                        if dxd_threshold is not None
                        else ""
                    ),
                    "dxd_threshold_model_size": (
                        dxd_threshold.graph_size
                        if dxd_threshold is not None
                        else ""
                    ),
                    "dxd_threshold_bfs_vertex_sum": result_cc_stat(
                        dxd_threshold, "DXD Vertex Sum"
                    ),
                    "dxd_threshold_bfs_edge_sum": result_cc_stat(
                        dxd_threshold, "DXD Edge Sum"
                    ),
                    "dxd_threshold_bfs_cpu_sec": result_cc_stat(
                        dxd_threshold, "DXD BFS CPU"
                    ),
                    "dxd_threshold_cache_hits": result_cc_stat(
                        dxd_threshold, "Cache Hits"
                    ),
                    "dxd_threshold_cache_queries": result_cc_stat(
                        dxd_threshold, "Cache Queries"
                    ),
                    "dxd_threshold_cache_hit_rate": result_cc_stat(
                        dxd_threshold, "Cache Hit Rate"
                    ),
                    "dxd_threshold_cache_query_sec": result_cc_stat(
                        dxd_threshold, "Cache Query Time (s)"
                    ),
                    "dxd_threshold_column_select_sec": result_cc_stat(
                        dxd_threshold, "Column Selection Time (s)"
                    ),
                    "dxd_threshold_cover_sec": result_cc_stat(
                        dxd_threshold, "Cover Time (s)"
                    ),
                    "dxd_threshold_uncover_sec": result_cc_stat(
                        dxd_threshold, "Uncover Time (s)"
                    ),
                    "dxd_threshold_column_select_calls": result_cc_stat(
                        dxd_threshold, "Column Selection Calls"
                    ),
                    "dxd_threshold_cover_calls": result_cc_stat(
                        dxd_threshold, "Cover Calls"
                    ),
                    "dxd_threshold_uncover_calls": result_cc_stat(
                        dxd_threshold, "Uncover Calls"
                    ),
                    "dyndxd_threads": (
                        args.dyndxd_threads if dyndxd is not None else ""
                    ),
                    "dyndxd_status": (
                        dyndxd.status if dyndxd is not None else ""
                    ),
                    "dyndxd_solver_time_sec": (
                        dyndxd.solver_time_sec if dyndxd is not None else ""
                    ),
                    "dyndxd_solutions": (
                        dyndxd.solutions if dyndxd is not None else ""
                    ),
                    "dyndxd_max_blocks": (
                        dyndxd.max_blocks if dyndxd is not None else ""
                    ),
                    "dyndxd_model_size": (
                        dyndxd.graph_size if dyndxd is not None else ""
                    ),
                    "pure_dyndxd_threads": (
                        args.dyndxd_threads
                        if pure_dyndxd is not None
                        else ""
                    ),
                    "pure_dyndxd_status": (
                        pure_dyndxd.status
                        if pure_dyndxd is not None
                        else ""
                    ),
                    "pure_dyndxd_solver_time_sec": (
                        pure_dyndxd.solver_time_sec
                        if pure_dyndxd is not None
                        else ""
                    ),
                    "pure_dyndxd_solutions": (
                        pure_dyndxd.solutions
                        if pure_dyndxd is not None
                        else ""
                    ),
                    "pure_dyndxd_max_blocks": (
                        pure_dyndxd.max_blocks
                        if pure_dyndxd is not None
                        else ""
                    ),
                    "pure_dyndxd_model_size": (
                        pure_dyndxd.graph_size
                        if pure_dyndxd is not None
                        else ""
                    ),
                    "hybrid_threads": (
                        args.hybrid_threads
                        if hybrid is not None
                        else ""
                    ),
                    "hybrid_status": (
                        hybrid.status
                        if hybrid is not None
                        else ""
                    ),
                    "hybrid_solver_time_sec": (
                        hybrid.solver_time_sec
                        if hybrid is not None
                        else ""
                    ),
                    "hybrid_solutions": (
                        hybrid.solutions
                        if hybrid is not None
                        else ""
                    ),
                    "hybrid_max_blocks": (
                        hybrid.max_blocks
                        if hybrid is not None
                        else ""
                    ),
                    "hybrid_model_size": (
                        hybrid.graph_size
                        if hybrid is not None
                        else ""
                    ),
                    "hybrid_engine": (
                        args.hybrid_engine
                        if hybrid is not None
                        else ""
                    ),
                    "hybrid_runtime_policy": (
                        result_hybrid_or_cc_stat(
                            hybrid, "Runtime Policy"
                        )
                    ),
                    "hybrid_cc_stats_enabled": (
                        int(args.collect_cc_stats)
                        if hybrid is not None
                        else ""
                    ),
                    "hybrid_decrement_calls_N": result_hybrid_or_cc_stat(
                        hybrid, "Dyn Decrement Calls"
                    ),
                    "hybrid_deleted_edges_Ed": result_hybrid_or_cc_stat(
                        hybrid, "Ed Sum"
                    ),
                    "hybrid_deleted_vertices_Vd": result_hybrid_or_cc_stat(
                        hybrid, "Vd Sum"
                    ),
                    "hybrid_replacement_scan_steps_Er": (
                        result_hybrid_or_cc_stat(hybrid, "Er Sum")
                    ),
                    "hybrid_pre_update_vertices_V": (
                        result_hybrid_or_cc_stat(hybrid, "V Before Sum")
                    ),
                    "hybrid_pre_update_edges_E": (
                        result_hybrid_or_cc_stat(hybrid, "E Before Sum")
                    ),
                    "hybrid_ett_builds": (
                        result_hybrid_or_cc_stat(
                            hybrid, "ETT Build Calls"
                        )
                        or result_hybrid_or_cc_stat(
                            hybrid, "ETT Builds"
                        )
                    ),
                    "hybrid_bfs_queries": (
                        result_hybrid_or_cc_stat(hybrid, "BFS Calls")
                        or result_hybrid_or_cc_stat(
                            hybrid, "BFS Queries"
                        )
                    ),
                    "hybrid_cache_hits": result_cc_stat(
                        hybrid, "Cache Hits"
                    ),
                    "hybrid_cache_queries": result_cc_stat(
                        hybrid, "Cache Queries"
                    ),
                    "hybrid_cache_hit_rate": result_cc_stat(
                        hybrid, "Cache Hit Rate"
                    ),
                    "pure_dyndxd_solutions_match": pure_dyndxd_solutions_match,
                    "hybrid_solutions_match": hybrid_solutions_match,
                    "all_solutions_match": all_solutions_match,
                    "target": target_met,
            }
            for algorithm in ("dxz", "dxd", "dxd_threshold"):
                result = algorithm_results.get(algorithm)
                if result is not None:
                    result_row[f"{algorithm}_peak_rss_mib"] = result.peak_rss_mib
            writer.writerow(result_row)
            result_rows.append(result_row)
            stream.flush()

            if args.stats_mode and hybrid is not None:
                decision_rows = read_decision_rows(hybrid_decision_log)
                append_csv_rows(
                    hybrid_decisions_path,
                    DECISION_FIELDS,
                    [
                        {
                            "experiment_id": experiment_id,
                            "instance": instance.name,
                            **decision,
                        }
                        for decision in decision_rows
                    ],
                )
                hybrid_stats_row = {
                    "experiment_id": experiment_id,
                    "instance": instance.name,
                    "threads": args.hybrid_threads,
                    "status": hybrid.status,
                    "solver_time_sec": hybrid.solver_time_sec,
                    "wall_time_sec": f"{hybrid.wall_time_sec:.6f}",
                    "solutions": hybrid.solutions,
                    "max_blocks": hybrid.max_blocks,
                    "model_size": hybrid.graph_size,
                    "runtime_policy": result_hybrid_or_cc_stat(
                        hybrid, "Runtime Policy"
                    ),
                    "cache_hits": result_cc_stat(
                        hybrid, "Cache Hits"
                    ),
                    "cache_queries": result_cc_stat(
                        hybrid, "Cache Queries"
                    ),
                    "cache_hit_rate": result_cc_stat(
                        hybrid, "Cache Hit Rate"
                    ),
                    "component_query_calls": result_hybrid_or_cc_stat(
                        hybrid, "Component Query Calls"
                    ),
                    "component_query_time_s": result_hybrid_or_cc_stat(
                        hybrid, "Component Query Time"
                    ),
                    "component_query_cpu_s": result_hybrid_or_cc_stat(
                        hybrid, "Component Query CPU"
                    ),
                    "bfs_calls": result_hybrid_or_cc_stat(
                        hybrid, "BFS Calls"
                    ),
                    "bfs_time_s": result_hybrid_or_cc_stat(
                        hybrid, "BFS Time"
                    ),
                    "bfs_cpu_s": result_hybrid_or_cc_stat(
                        hybrid, "BFS CPU"
                    ),
                    "dyn_decrement_calls": result_hybrid_or_cc_stat(
                        hybrid, "Dyn Decrement Calls"
                    ),
                    "dyn_increment_calls": result_hybrid_or_cc_stat(
                        hybrid, "Dyn Increment Calls"
                    ),
                    "dyn_query_calls": result_hybrid_or_cc_stat(
                        hybrid, "Dyn Query Calls"
                    ) or result_hybrid_or_cc_stat(
                        hybrid, "ETT Calls"
                    ),
                    "dyn_time_s": result_hybrid_or_cc_stat(
                        hybrid, "Dyn Time"
                    ),
                    "dyn_cpu_s": result_hybrid_or_cc_stat(
                        hybrid, "Dyn CPU"
                    ),
                    "bfs_dyn_cpu_s": result_hybrid_or_cc_stat(
                        hybrid, "BFS+Dyn CPU"
                    ),
                    "ett_build_calls": result_hybrid_or_cc_stat(
                        hybrid, "ETT Build Calls"
                    ),
                    "ett_build_time_s": result_hybrid_or_cc_stat(
                        hybrid, "ETT Build Time"
                    ),
                    "V_before_sum": result_hybrid_or_cc_stat(
                        hybrid, "V Before Sum"
                    ),
                    "E_before_sum": result_hybrid_or_cc_stat(
                        hybrid, "E Before Sum"
                    ),
                    "ET_before_sum": result_hybrid_or_cc_stat(
                        hybrid, "ET Before Sum"
                    ),
                    "EN_before_sum": result_hybrid_or_cc_stat(
                        hybrid, "EN Before Sum"
                    ),
                    "Vd_sum": result_hybrid_or_cc_stat(
                        hybrid, "Vd Sum"
                    ),
                    "Ed_sum": result_hybrid_or_cc_stat(
                        hybrid, "Ed Sum"
                    ),
                    "ETd_sum": result_hybrid_or_cc_stat(
                        hybrid, "ETd Sum"
                    ),
                    "ENd_sum": result_hybrid_or_cc_stat(
                        hybrid, "ENd Sum"
                    ),
                    "Er_sum": result_hybrid_or_cc_stat(
                        hybrid, "Er Sum"
                    ),
                    "tree_edge_cuts": result_hybrid_or_cc_stat(
                        hybrid, "Tree Edge Cuts"
                    ),
                    "tree_edge_links": result_hybrid_or_cc_stat(
                        hybrid, "Tree Edge Links"
                    ),
                    "decision_log": str(hybrid_decision_log),
                }
                append_csv_rows(
                    hybrid_stats_path,
                    HYBRID_STATS_FIELDS,
                    [hybrid_stats_row],
                )

            if dyndxd is not None and dyndxd.thread_stats:
                write_header = not thread_stats_path.exists()
                with thread_stats_path.open(
                    "a", newline="", encoding="utf-8"
                ) as thread_stream:
                    thread_writer = csv.DictWriter(
                        thread_stream, fieldnames=THREAD_STATS_FIELDS
                    )
                    if write_header:
                        thread_writer.writeheader()
                    for stats in dyndxd.thread_stats:
                        thread_writer.writerow(
                            {
                                "experiment_id": experiment_id,
                                "instance": instance.name,
                                **stats,
                            }
                        )
                    thread_stream.flush()

            search_rows = []
            if dxz is not None:
                search_rows.extend(
                    {
                        "experiment_id": experiment_id,
                        "instance": instance.name,
                        "algorithm": "DXZ",
                        **stats,
                    }
                    for stats in dxz.search_stats
                )
            if dxd is not None:
                search_rows.extend(
                    {
                        "experiment_id": experiment_id,
                        "instance": instance.name,
                        "algorithm": "DXD",
                        **stats,
                    }
                    for stats in dxd.search_stats
                )
            if dyndxd is not None:
                search_rows.extend(
                    {
                        "experiment_id": experiment_id,
                        "instance": instance.name,
                        "algorithm": "DynDXD",
                        **stats,
                    }
                    for stats in dyndxd.search_stats
                )
            if pure_dyndxd is not None:
                search_rows.extend(
                    {
                        "experiment_id": experiment_id,
                        "instance": instance.name,
                        "algorithm": "DynDXD-pure",
                        **stats,
                    }
                    for stats in pure_dyndxd.search_stats
                )
            if hybrid is not None:
                search_rows.extend(
                    {
                        "experiment_id": experiment_id,
                        "instance": instance.name,
                        "algorithm": "Hybrid",
                        **stats,
                    }
                    for stats in hybrid.search_stats
                )
            if search_rows:
                write_header = not search_stats_path.exists()
                with search_stats_path.open(
                    "a", newline="", encoding="utf-8"
                ) as search_stream:
                    search_writer = csv.DictWriter(
                        search_stream,
                        fieldnames=["algorithm", *SEARCH_STATS_FIELDS],
                        extrasaction="ignore",
                    )
                    if write_header:
                        search_writer.writeheader()
                    search_writer.writerows(search_rows)
                    search_stream.flush()

            summary_parts = []
            if dxz is not None:
                summary_parts.append(
                    f"DXZ={dxz.status}/{dxz.solver_time_sec}s"
                )
            if dxd is not None:
                summary_parts.append(
                    f"DXD={dxd.status}/{dxd.solver_time_sec}s"
                )
            if dxd_threshold is not None:
                summary_parts.append(
                    "DXD-threshold="
                    f"{dxd_threshold.status}/"
                    f"{dxd_threshold.solver_time_sec}s"
                )
            if dyndxd is not None:
                summary_parts.append(
                    f"DynDXD={dyndxd.status}/{dyndxd.solver_time_sec}s"
                )
            if pure_dyndxd is not None:
                summary_parts.append(
                    f"pureDynDXD={pure_dyndxd.status}/"
                    f"{pure_dyndxd.solver_time_sec}s"
                )
            if hybrid is not None:
                summary_parts.append(
                    f"Hybrid={hybrid.status}/"
                    f"{hybrid.solver_time_sec}s"
                )
                if hybrid.cc_stats or hybrid.hybrid_stats:
                    summary_parts.append(
                        "N={N},Ed={Ed},Vd={Vd},Er={Er},"
                        "BFSCalls={BFSCalls},DynTime={DynTime}".format(
                            N=result_hybrid_or_cc_stat(
                                hybrid, "Dyn Decrement Calls"
                            ) or "n/a",
                            Ed=result_hybrid_or_cc_stat(
                                hybrid, "Ed Sum"
                            ) or "n/a",
                            Vd=result_hybrid_or_cc_stat(
                                hybrid, "Vd Sum"
                            ) or "n/a",
                            Er=result_hybrid_or_cc_stat(
                                hybrid, "Er Sum"
                            ) or "n/a",
                            BFSCalls=result_hybrid_or_cc_stat(
                                hybrid, "BFS Calls"
                            ) or "n/a",
                            DynTime=result_hybrid_or_cc_stat(
                                hybrid, "Dyn Time"
                            ) or "n/a",
                        )
                    )
            if target_evaluated:
                summary_parts.append(
                    f"speedup={speedup if speedup is not None else 'n/a'}"
                )
                summary_parts.append(
                    f"target={'yes' if target_met else 'no'}"
                )
            print("  " + ", ".join(summary_parts), flush=True)

    write_sparse_csv(csv_path, result_rows, CSV_FIELDS)
    for algorithm, path in algorithm_csv_paths.items():
        write_sparse_csv(
            path,
            algorithm_result_rows[algorithm],
            ALGORITHM_CSV_FIELDS,
        )
    sparsify_csv(hybrid_stats_path, HYBRID_STATS_FIELDS)
    sparsify_csv(hybrid_decisions_path, DECISION_FIELDS)
    sparsify_csv(thread_stats_path, THREAD_STATS_FIELDS)
    sparsify_csv(
        search_stats_path,
        ["algorithm", *SEARCH_STATS_FIELDS],
    )

    write_algorithm_summary(
        summary_path,
        result_rows,
        args.algorithms,
        {
            "dxz": args.dxz_threads,
            "dxd": args.dxd_threads,
            "dxd_threshold": args.dxd_threshold_threads,
            "ddxd": args.dyndxd_threads,
            "pure_dyndxd": args.dyndxd_threads,
            "hybrid": args.hybrid_threads,
        },
    )
    if args.stats_mode and hybrid_stats_path.exists():
        with hybrid_stats_path.open(
            encoding="utf-8", newline=""
        ) as hybrid_stream:
            write_hybrid_totals(
                hybrid_totals_path,
                list(csv.DictReader(hybrid_stream)),
            )
    print(f"Completed. CSV: {csv_path}")
    for algorithm, path in algorithm_csv_paths.items():
        print(f"{DISPLAY_NAMES[algorithm]} CSV: {path}")
    print(f"Algorithm summary: {summary_path}")
    if target_results:
        print(f"Target instances: {sum(target_results)}/{len(target_results)}")
    else:
        print("Target instances: not evaluated")
    if thread_stats_path.exists():
        print(f"Thread diagnostics: {thread_stats_path}")
    if search_stats_path.exists():
        print(f"Search diagnostics: {search_stats_path}")
    if hybrid_stats_path.exists():
        print(f"Hybrid statistics: {hybrid_stats_path}")
        print(f"Hybrid totals:     {hybrid_totals_path}")
        print(f"Hybrid decisions:  {hybrid_decisions_path}")
    if args.target_policy == "any" and not any(target_results):
        print("[error] no instance met the DXZ-timeout/DynDXD-success target", file=sys.stderr)
        return 3
    if args.target_policy == "all" and not all(target_results):
        print(
            "[error] at least one instance did not meet the target",
            file=sys.stderr,
        )
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
