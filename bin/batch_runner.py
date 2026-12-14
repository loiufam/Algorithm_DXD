#!/usr/bin/env python3
"""Run exact-cover, DXD-variant, and repeatable thread experiments."""

from __future__ import annotations

import argparse
import atexit
import contextlib
import csv
import json
import os
import re
import shutil
import signal
import statistics
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
MAIN_EXECUTABLE = ROOT / "bin" / "main"
MANIFEST_PATH = ROOT / "data" / "benchmarks" / "benchmark_manifest.csv"
DEFAULT_RESULTS_ROOT = ROOT / "results" / "runs"

TIME_RE = re.compile(r"^Time:\s*([\d.eE+-]+)\s*s\s*$", re.MULTILINE)
SOL_RE = re.compile(r"^Solutions:\s*(\S+)\s*$", re.MULTILINE)
SOL_SCI_RE = re.compile(r"^Solutions \(scientific\):\s*(\S+)\s*$", re.MULTILINE)
BLOCKS_RE = re.compile(r"^Max Blocks:\s*(\d+)\s*$", re.MULTILINE)
ROWS_RE = re.compile(r"^rows:\s*(\d+)\s*$", re.MULTILINE)
COLS_RE = re.compile(r"^cols:\s*(\d+)\s*$", re.MULTILINE)
DNNF_RE = re.compile(r"^DNNF Size:\s*(\d+)\s*$", re.MULTILINE)
DXZ_CACHE_READS_RE = re.compile(
    r"^dxz cache_reads\s*:\s*([\d.eE+-]+)\s*$", re.MULTILINE
)
DXZ_CACHE_HITS_RE = re.compile(
    r"^dxz cache_hits\s*:\s*([\d.eE+-]+)\s*$", re.MULTILINE
)
DXZ_CACHE_HIT_RATE_RE = re.compile(
    r"^dxz cache_hit_rate\s*:\s*([\d.eE+-]+)\s*$", re.MULTILINE
)
INTERNAL_TIMEOUT_MARKERS = ("搜索超时", "Time bound", "timeout")
# The solver also prints the configured memory limit on successful runs.
MEMORY_MARKERS = (
    "bad_alloc",
    "status: memory_limit",
    "out of memory",
    "cannot allocate memory",
    "not enough memory",
    "memory limit exceeded",
    "内存不足",
    "内存超限",
)
THREAD_COMPARE_ALGORITHMS = ("Hybrid", "DXD-Threshold", "DXD")
THREAD_COMPARE_THREADS = (8, 4, 2, 1)
DEFAULT_THREAD_COMPARE_ROUNDS = 5
DEFAULT_DXZ_MEMORY_GB = 24
DEFAULT_SINGLE_THREAD_MEMORY_GB = 24
RESUME_RETRY_STATUSES = frozenset({"memout"})
THRESHOLD_RATIO = "0.5"

STOP_REQUESTED = threading.Event()
ACTIVE_LOCK = threading.Lock()
ACTIVE_PROCESSES: dict[int, subprocess.Popen] = {}

FIELDS = (
    "run_id",
    "suite",
    "dataset",
    "category",
    "instance",
    "input",
    "solver",
    "variant",
    "threads",
    "repeat",
    "stats_mode",
    "inherited_timeout",
    "memory_gb",
    "status",
    "time_s",
    "wall_time_s",
    "solutions",
    "solutions_match",
    "max_blocks",
    "dnnf_size",
    "cache_reads",
    "cache_hits",
    "cache_hit_rate",
    "rows",
    "cols",
    "exit_code",
    "error",
    "started_at",
)


@dataclass(frozen=True)
class Benchmark:
    dataset: str
    category: str
    instance: str
    path: Path

    @property
    def result_input(self) -> str:
        if self.path.is_relative_to(ROOT):
            return str(self.path.relative_to(ROOT))
        return str(self.path)


@dataclass(frozen=True)
class Variant:
    solver: str
    variant: str
    algorithm: str
    threads: int | None
    extra_args: tuple[str, ...] = ()
    performance_mode: bool = False
    stats_mode: bool = False
    memory_gb: int | None = None


def read_manifest() -> list[Benchmark]:
    if not MANIFEST_PATH.is_file():
        raise FileNotFoundError(
            f"missing {MANIFEST_PATH}; run bin/benchmark_catalog.py --write"
        )
    entries: list[Benchmark] = []
    with MANIFEST_PATH.open(encoding="utf-8", newline="") as stream:
        for row in csv.DictReader(stream):
            entries.append(
                Benchmark(
                    dataset=row["dataset"],
                    category=row["category"],
                    instance=row["instance"],
                    path=(ROOT / row["path"]).resolve(),
                )
            )
    return entries


def read_input_dir(directory: Path) -> list[Benchmark]:
    if not directory.is_dir():
        raise ValueError(f"not an input directory: {directory}")
    entries = [
        Benchmark("custom", directory.name, path.stem, path)
        for path in directory.iterdir()
        if path.suffix == ".txt" and path.is_file()
    ]
    if not entries:
        raise ValueError(f"no .txt inputs found in {directory}")
    return entries


def read_case_names(path: Path) -> set[str]:
    names = {
        name.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        for name in re.split(r"[,\s]+", line)
        if name.strip()
    }
    if not names:
        raise ValueError(f"case list is empty: {path}")
    return names


def select_benchmarks(
    entries: list[Benchmark],
    benchmark_set: str,
    case_list: Path | None,
) -> list[Benchmark]:
    selected = entries if benchmark_set == "all" else [
        entry for entry in entries if entry.dataset == benchmark_set
    ]
    if case_list is not None:
        names = read_case_names(case_list)
        selected = [entry for entry in selected if entry.instance in names]
        found = {entry.instance for entry in selected}
        missing = sorted(names - found)
        if missing:
            raise ValueError(
                "case list contains names outside the selected benchmark set: "
                + ", ".join(missing[:20])
            )
    if not selected:
        raise ValueError("no benchmarks selected")
    selected_names = [entry.instance for entry in selected]
    if len(selected_names) != len(set(selected_names)):
        raise ValueError("selected benchmarks contain duplicate instance names")
    return sorted(selected, key=lambda entry: (entry.category, entry.instance))


def dxd_version_variants(
    threads: int,
    stats_mode: bool,
) -> list[Variant]:
    return [
        Variant(
            "DXD",
            "DXD",
            "dxd",
            threads,
            performance_mode=True,
            stats_mode=stats_mode,
        ),
        Variant(
            "DXD-Threshold",
            "DXD-Threshold",
            "dxd",
            threads,
            ("--dxd-threshold", "--threshold-ratio", THRESHOLD_RATIO),
            True,
            stats_mode,
        ),
        Variant(
            "Hybrid",
            "Hybrid",
            "hybrid",
            threads,
            ("--hybrid-engine", "runtime"),
            True,
            stats_mode,
        ),
    ]


def variants_for(
    suite: str,
    dxd_group: str = "all",
    stats_mode: bool = True,
) -> list[Variant]:
    if suite == "exact":
        return [
            Variant("DLX", "DLX", "dlx", None),
            Variant("DXZ", "DXZ", "dxz", None),
        ]
    if suite == "dxd-versions":
        thread_groups = {
            "single-thread": (1,),
            "multi-thread": (8,),
            "all": (1, 8),
        }
        variants = []
        for threads in thread_groups[dxd_group]:
            variants.extend(
                dxd_version_variants(
                    threads,
                    stats_mode=stats_mode and threads == 1,
                )
            )
        return variants
    if suite == "thread-compare":
        variants: list[Variant] = []
        for solver in THREAD_COMPARE_ALGORITHMS:
            if solver == "Hybrid":
                algorithm = "hybrid"
                extra_args = ("--hybrid-engine", "runtime")
            elif solver == "DXD-Threshold":
                algorithm = "dxd"
                extra_args = (
                    "--dxd-threshold",
                    "--threshold-ratio",
                    THRESHOLD_RATIO,
                )
            else:
                algorithm = "dxd"
                extra_args = ()
            variants.extend(
                Variant(
                    solver,
                    solver,
                    algorithm,
                    threads,
                    extra_args,
                    performance_mode=True,
                    stats_mode=False,
                )
                for threads in THREAD_COMPARE_THREADS
            )
        return variants
    raise ValueError(f"unknown suite: {suite}")


def parse_output(output: str) -> dict[str, object]:
    result: dict[str, object] = {
        "time_s": "",
        "solutions": "",
        "max_blocks": "",
        "dnnf_size": "",
        "cache_reads": "",
        "cache_hits": "",
        "cache_hit_rate": "",
        "rows": "",
        "cols": "",
    }
    matches = TIME_RE.findall(output)
    if matches:
        result["time_s"] = matches[-1]
    matches = SOL_RE.findall(output)
    if matches:
        result["solutions"] = matches[-1]
    else:
        matches = SOL_SCI_RE.findall(output)
        if matches:
            result["solutions"] = matches[-1]
    for field, pattern in (
        ("max_blocks", BLOCKS_RE),
        ("dnnf_size", DNNF_RE),
        ("cache_reads", DXZ_CACHE_READS_RE),
        ("cache_hits", DXZ_CACHE_HITS_RE),
        ("cache_hit_rate", DXZ_CACHE_HIT_RATE_RE),
        ("rows", ROWS_RE),
        ("cols", COLS_RE),
    ):
        matches = pattern.findall(output)
        if matches:
            result[field] = matches[-1]
    return result


def child_pids(pid: int) -> list[int]:
    path = Path(f"/proc/{pid}/task/{pid}/children")
    try:
        return [int(token) for token in path.read_text().split()]
    except (OSError, ValueError):
        return []


def descendant_pids(root_pid: int) -> list[int]:
    descendants: list[int] = []
    pending = [root_pid]
    seen = {root_pid}
    while pending:
        parent = pending.pop()
        for child in child_pids(parent):
            if child in seen:
                continue
            seen.add(child)
            descendants.append(child)
            pending.append(child)
    return descendants


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def signal_process_tree(
    process: subprocess.Popen,
    signum: int,
    descendants: list[int] | None = None,
) -> None:
    children = (
        descendants
        if descendants is not None
        else descendant_pids(process.pid)
    )
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signum)
    for pid in reversed(children):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signum)
    if process.poll() is None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(process.pid, signum)


def terminate_process_tree(
    process: subprocess.Popen,
    grace_s: float = 5.0,
) -> None:
    descendants = descendant_pids(process.pid)
    signal_process_tree(process, signal.SIGTERM, descendants)
    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline:
        if process.poll() is not None and not any(
            pid_alive(pid) for pid in descendants
        ):
            return
        time.sleep(0.1)
    signal_process_tree(process, signal.SIGKILL, descendants)
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(timeout=2)


def register_process(process: subprocess.Popen) -> None:
    with ACTIVE_LOCK:
        ACTIVE_PROCESSES[process.pid] = process


def unregister_process(process: subprocess.Popen) -> None:
    with ACTIVE_LOCK:
        ACTIVE_PROCESSES.pop(process.pid, None)


def active_processes() -> list[subprocess.Popen]:
    with ACTIVE_LOCK:
        return list(ACTIVE_PROCESSES.values())


def interrupt_active_processes(grace_s: float = 5.0) -> None:
    for process in active_processes():
        terminate_process_tree(process, grace_s)


def handle_stop_signal(_signum: int, _frame) -> None:
    STOP_REQUESTED.set()
    for process in active_processes():
        with contextlib.suppress(ProcessLookupError, PermissionError):
            signal_process_tree(process, signal.SIGTERM)
    raise KeyboardInterrupt


def run_variant(
    benchmark: Benchmark,
    variant: Variant,
    timeout: int,
    memory_gb: int,
) -> tuple[dict[str, object], str]:
    effective_memory_gb = (
        variant.memory_gb
        if variant.memory_gb is not None
        else memory_gb
    )
    command = [
        str(MAIN_EXECUTABLE),
        "-a",
        variant.algorithm,
        "-i",
        str(benchmark.path),
    ]
    if variant.threads is not None:
        command.extend(["-t", str(variant.threads)])
    command.extend(["--time-limit", str(timeout)])
    if variant.performance_mode:
        command.append("--skip-dnnf-size")
    if variant.stats_mode:
        command.append("--enable-cc-stats")
    command.extend(variant.extra_args)
    if effective_memory_gb > 0:
        prlimit = shutil.which("prlimit")
        if prlimit is None:
            raise RuntimeError("prlimit is required when --memory-gb is positive")
        command = [
            prlimit,
            f"--as={effective_memory_gb * 1024 * 1024 * 1024}",
            "--",
            *command,
        ]

    started_wall = time.perf_counter()
    started_at = datetime.now().isoformat(timespec="seconds")
    process = subprocess.Popen(
        command,
        cwd=str(ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )
    register_process(process)
    try:
        try:
            output, _ = process.communicate(timeout=timeout + 30)
            exit_code: int | None = process.returncode
        except subprocess.TimeoutExpired:
            terminate_process_tree(process, grace_s=2.0)
            output, _ = process.communicate()
            exit_code = None
            output += (
                f"\n[experiment] process timeout after {timeout + 30}s\n"
            )
        if STOP_REQUESTED.is_set():
            terminate_process_tree(process, grace_s=2.0)
            raise KeyboardInterrupt
    except BaseException:
        terminate_process_tree(process, grace_s=2.0)
        raise
    finally:
        unregister_process(process)

    wall_time = time.perf_counter() - started_wall
    parsed = parse_output(output)
    lower_output = output.lower()
    if exit_code is None or any(marker.lower() in lower_output for marker in INTERNAL_TIMEOUT_MARKERS):
        status = "timeout"
    elif any(marker.lower() in lower_output for marker in MEMORY_MARKERS):
        status = "memout"
    elif exit_code != 0:
        status = "error"
    elif parsed["time_s"] and parsed["solutions"]:
        status = "success"
    else:
        status = "incomplete"

    row: dict[str, object] = {
        "dataset": benchmark.dataset,
        "category": benchmark.category,
        "instance": benchmark.instance,
        "input": benchmark.result_input,
        "solver": variant.solver,
        "variant": variant.variant,
        "threads": variant.threads if variant.threads is not None else "",
        "stats_mode": int(variant.stats_mode),
        "inherited_timeout": 0,
        "memory_gb": effective_memory_gb,
        "status": status,
        "wall_time_s": f"{wall_time:.6f}",
        "exit_code": "" if exit_code is None else exit_code,
        "stdout_tail": output[-4000:],
        "started_at": started_at,
        **parsed,
    }
    if status != "success" and not row.get("error"):
        row["error"] = (
            f"exit={exit_code}; "
            f"tail={' '.join(output.strip().splitlines()[-3:])[:800]}"
        )
    return row, output


def variant_result_path(output_dir: Path, variant: Variant) -> Path:
    return output_dir / f"runs_{variant.variant}.csv"


def run_variant_benchmarks(
    benchmarks: list[Benchmark],
    variant: Variant,
    output_dir: Path,
    run_id: str,
    suite: str,
    rounds: int,
    timeout: int,
    memory_gb: int,
    resume: bool,
    save_logs: bool,
    raw_path: Path,
    truncate_file: bool,
) -> Path:
    jobs_per_variant = len(benchmarks) * rounds
    if resume and raw_path.is_file():
        completed = read_existing_keys(raw_path, RESUME_RETRY_STATUSES)
        file_mode = "a"
    elif truncate_file or not raw_path.is_file():
        completed = set()
        file_mode = "w"
    else:
        completed = set()
        file_mode = "a"

    fieldnames = (*FIELDS, "stdout_tail")
    with raw_path.open(file_mode, encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(
            stream,
            fieldnames=fieldnames,
            extrasaction="ignore",
        )
        if file_mode == "w":
            writer.writeheader()
        stream.flush()

        job_index = 0
        for benchmark in benchmarks:
            for repeat in range(1, rounds + 1):
                if STOP_REQUESTED.is_set():
                    raise KeyboardInterrupt
                job_index += 1
                key = (
                    benchmark.instance,
                    variant.variant,
                    str(variant.threads or ""),
                    str(repeat),
                )
                if key in completed:
                    continue
                print(
                    f"[{variant.variant} T{variant.threads or '-'} "
                    f"{job_index}/{jobs_per_variant}] {benchmark.instance} "
                    f"repeat={repeat}",
                    flush=True,
                )
                row, output = run_variant(
                    benchmark,
                    variant,
                    timeout,
                    memory_gb,
                )
                row.update(
                    {
                        "run_id": run_id,
                        "suite": suite,
                        "repeat": repeat,
                    }
                )
                if save_logs:
                    log_path = output_dir / "logs" / (
                        f"{benchmark.instance}.{variant.variant}."
                        f"t{variant.threads or '-'}.r{repeat}.log"
                    )
                    log_path.write_text(output, encoding="utf-8")
                writer.writerow(row)
                stream.flush()
    return raw_path


def finalize_result_files(raw_paths: list[Path], summary_path: Path) -> None:
    raw_paths = list(dict.fromkeys(raw_paths))
    rows_by_path: dict[Path, list[dict[str, object]]] = {}
    all_rows: list[dict[str, object]] = []
    for raw_path in raw_paths:
        with raw_path.open(encoding="utf-8", newline="") as stream:
            rows = deduplicate_rows(list(csv.DictReader(stream)))
        rows_by_path[raw_path] = rows
        all_rows.extend(rows)

    apply_solution_checks(all_rows)
    fieldnames = (*FIELDS, "stdout_tail")
    for raw_path, rows in rows_by_path.items():
        with raw_path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(
                stream,
                fieldnames=fieldnames,
                extrasaction="ignore",
            )
            writer.writeheader()
            writer.writerows(rows)
    write_summary(raw_paths, summary_path)


def write_combined_results(raw_paths: list[Path], output_path: Path) -> None:
    raw_paths = list(dict.fromkeys(raw_paths))
    fieldnames = (*FIELDS, "stdout_tail")
    with output_path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(
            stream,
            fieldnames=fieldnames,
            extrasaction="ignore",
        )
        writer.writeheader()
        for raw_path in raw_paths:
            with raw_path.open(encoding="utf-8", newline="") as raw_stream:
                writer.writerows(csv.DictReader(raw_stream))


def migrate_legacy_exact_results(
    output_dir: Path,
    variants: list[Variant],
) -> None:
    legacy_path = output_dir / "runs.csv"
    if not legacy_path.is_file():
        return

    fieldnames = (*FIELDS, "stdout_tail")
    with legacy_path.open(encoding="utf-8", newline="") as stream:
        legacy_rows = list(csv.DictReader(stream))
    for variant in variants:
        target_path = variant_result_path(output_dir, variant)
        existing_rows: list[dict[str, str]] = []
        if target_path.is_file():
            with target_path.open(encoding="utf-8", newline="") as stream:
                existing_rows = list(csv.DictReader(stream))
        existing_keys = {
            row_key(row)
            for row in existing_rows
            if row.get("status") not in RESUME_RETRY_STATUSES
        }
        matching_rows: list[dict[str, str]] = []
        for row in legacy_rows:
            if (
                row.get("solver") != variant.solver
                or row.get("variant") != variant.variant
            ):
                continue
            key = row_key(row)
            if key in existing_keys:
                continue
            existing_keys.add(key)
            matching_rows.append(row)
        if not matching_rows:
            continue
        with target_path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(
                stream,
                fieldnames=fieldnames,
                extrasaction="ignore",
            )
            writer.writeheader()
            writer.writerows([*existing_rows, *matching_rows])


def run_variant_group(
    benchmarks: list[Benchmark],
    variants: list[Variant],
    output_dir: Path,
    run_id: str,
    suite: str,
    rounds: int,
    timeout: int,
    memory_gb: int,
    resume: bool,
    save_logs: bool,
    serial: bool,
) -> list[Path]:
    raw_paths = [
        variant_result_path(output_dir, variant) for variant in variants
    ]
    with ThreadPoolExecutor(max_workers=1 if serial else len(variants)) as executor:
        futures = {
            executor.submit(
                run_variant_benchmarks,
                benchmarks,
                variant,
                output_dir,
                run_id,
                suite,
                rounds,
                timeout,
                memory_gb,
                resume,
                save_logs,
                variant_result_path(output_dir, variant),
                True,
            ): variant
            for variant in variants
        }
        failures: list[BaseException] = []
        for future in as_completed(futures):
            variant = futures[future]
            try:
                future.result()
            except BaseException as error:
                if STOP_REQUESTED.is_set() or isinstance(
                    error, KeyboardInterrupt
                ):
                    raise KeyboardInterrupt
                failures.append(error)
                print(
                    f"[error] {variant.variant} "
                    f"T{variant.threads or '-'} worker failed: {error}",
                    file=sys.stderr,
                    flush=True,
                )
    if failures:
        raise RuntimeError(
            f"{len(failures)} variant worker(s) failed"
        ) from failures[0]
    return raw_paths


def run_exact(
    benchmarks: list[Benchmark],
    variants: list[Variant],
    output_dir: Path,
    run_id: str,
    args: argparse.Namespace,
) -> list[Path]:
    if args.resume:
        migrate_legacy_exact_results(output_dir, variants)
    return run_variant_group(
        benchmarks,
        variants,
        output_dir,
        run_id,
        args.suite,
        args.rounds,
        args.timeout,
        args.memory_gb,
        args.resume,
        args.save_logs,
        args.serial,
    )


def run_dxd_versions(
    benchmarks: list[Benchmark],
    variants: list[Variant],
    output_dir: Path,
    run_id: str,
    args: argparse.Namespace,
) -> list[Path]:
    thread_1_variants = [variant for variant in variants if variant.threads == 1]
    thread_8_variants = [variant for variant in variants if variant.threads == 8]

    if thread_1_variants:
        run_variant_group(
            benchmarks,
            thread_1_variants,
            output_dir,
            run_id,
            args.suite,
            args.rounds,
            args.timeout,
            args.memory_gb,
            args.resume,
            args.save_logs,
            args.serial,
        )

    truncate_thread_8_files = not thread_1_variants
    for variant in thread_8_variants:
        run_variant_benchmarks(
            benchmarks,
            variant,
            output_dir,
            run_id,
            args.suite,
            args.rounds,
            args.timeout,
            args.memory_gb,
            args.resume,
            args.save_logs,
            variant_result_path(output_dir, variant),
            truncate_thread_8_files,
        )

    return list(
        dict.fromkeys(
            variant_result_path(output_dir, variant) for variant in variants
        )
    )


def row_key(row: dict[str, object]) -> tuple[str, str, str, str]:
    return (
        str(row["instance"]),
        str(row["variant"]),
        str(row["threads"]),
        str(row["repeat"]),
    )


def read_existing_keys(
    path: Path,
    retry_statuses: frozenset[str] = frozenset(),
) -> set[tuple[str, str, str, str]]:
    if not path.is_file():
        return set()
    with path.open(encoding="utf-8", newline="") as stream:
        return {
            row_key(row)
            for row in csv.DictReader(stream)
            if row.get("status") not in retry_statuses
        }


def read_existing_row_map(
    path: Path,
    retry_statuses: frozenset[str] = frozenset(),
) -> dict[tuple[str, str, str, str], dict[str, str]]:
    if not path.is_file():
        return {}
    with path.open(encoding="utf-8", newline="") as stream:
        return {
            row_key(row): row
            for row in csv.DictReader(stream)
            if row.get("status") not in retry_statuses
        }


def deduplicate_rows(
    rows: list[dict[str, object]],
) -> list[dict[str, object]]:
    by_key: dict[tuple[str, str, str, str], dict[str, object]] = {}
    for row in rows:
        by_key[row_key(row)] = row
    return list(by_key.values())


def append_result_row(path: Path, row: dict[str, object]) -> None:
    fieldnames = (*FIELDS, "stdout_tail")
    needs_header = not path.is_file() or path.stat().st_size == 0
    with path.open("a", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(
            stream,
            fieldnames=fieldnames,
            extrasaction="ignore",
        )
        if needs_header:
            writer.writeheader()
        writer.writerow(row)
        stream.flush()


def initialize_result_file(path: Path, resume: bool) -> None:
    if resume and path.is_file():
        return
    fieldnames = (*FIELDS, "stdout_tail")
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(
            stream,
            fieldnames=fieldnames,
            extrasaction="ignore",
        )
        writer.writeheader()


def inherited_timeout_row(
    benchmark: Benchmark,
    variant: Variant,
    suite: str,
    run_id: str,
    repeat: int,
    source_threads: int,
    rounds: int,
) -> dict[str, object]:
    return {
        "run_id": run_id,
        "suite": suite,
        "dataset": benchmark.dataset,
        "category": benchmark.category,
        "instance": benchmark.instance,
        "input": benchmark.result_input,
        "solver": variant.solver,
        "variant": variant.variant,
        "threads": variant.threads if variant.threads is not None else "",
        "repeat": repeat,
        "stats_mode": 0,
        "inherited_timeout": 1,
        "memory_gb": variant.memory_gb if variant.memory_gb is not None else "",
        "status": "timeout",
        "time_s": "",
        "wall_time_s": "",
        "solutions": "",
        "solutions_match": "",
        "max_blocks": "",
        "dnnf_size": "",
        "cache_reads": "",
        "cache_hits": "",
        "cache_hit_rate": "",
        "rows": "",
        "cols": "",
        "exit_code": "",
        "error": (
            f"inherited_timeout: all {rounds} runs for "
            f"{variant.solver} T{source_threads} timed out"
        ),
        "started_at": "",
        "stdout_tail": "",
    }


def run_thread_compare(
    benchmarks: list[Benchmark],
    variants: list[Variant],
    output_dir: Path,
    run_id: str,
    args: argparse.Namespace,
) -> list[Path]:
    by_solver: dict[str, list[Variant]] = {}
    for variant in variants:
        by_solver.setdefault(variant.variant, []).append(variant)
    for solver in by_solver:
        by_solver[solver].sort(
            key=lambda variant: (
                THREAD_COMPARE_THREADS.index(variant.threads)
                if variant.threads in THREAD_COMPARE_THREADS
                else len(THREAD_COMPARE_THREADS)
            )
        )

    paths = {
        solver: variant_result_path(output_dir, solver_variants[0])
        for solver, solver_variants in by_solver.items()
    }
    existing: dict[str, dict[tuple[str, str, str, str], dict[str, str]]] = {}
    for solver, path in paths.items():
        initialize_result_file(path, args.resume)
        existing[solver] = (
            read_existing_row_map(path, RESUME_RETRY_STATUSES)
            if args.resume
            else {}
        )

    for benchmark in benchmarks:
        if STOP_REQUESTED.is_set():
            raise KeyboardInterrupt
        for solver in THREAD_COMPARE_ALGORITHMS:
            if STOP_REQUESTED.is_set():
                raise KeyboardInterrupt
            solver_variants = by_solver.get(solver, [])
            inherited_from: int | None = None
            for variant in solver_variants:
                path = paths[solver]
                if inherited_from is not None:
                    for repeat in range(1, args.rounds + 1):
                        key = (
                            benchmark.instance,
                            variant.variant,
                            str(variant.threads or ""),
                            str(repeat),
                        )
                        if key in existing[solver]:
                            continue
                        row = inherited_timeout_row(
                            benchmark,
                            variant,
                            args.suite,
                            run_id,
                            repeat,
                            inherited_from,
                            args.rounds,
                        )
                        append_result_row(path, row)
                        existing[solver][key] = {
                            str(field): str(row.get(field, ""))
                            for field in FIELDS
                        }
                    continue

                for repeat in range(1, args.rounds + 1):
                    if STOP_REQUESTED.is_set():
                        raise KeyboardInterrupt
                    key = (
                        benchmark.instance,
                        variant.variant,
                        str(variant.threads or ""),
                        str(repeat),
                    )
                    if key in existing[solver]:
                        continue
                    print(
                        f"[thread-compare {benchmark.instance} "
                        f"{variant.variant} T{variant.threads} "
                        f"repeat={repeat}/{args.rounds}]",
                        flush=True,
                    )
                    row, output = run_variant(
                        benchmark,
                        variant,
                        args.timeout,
                        args.memory_gb,
                    )
                    row.update(
                        {
                            "run_id": run_id,
                            "suite": args.suite,
                            "repeat": repeat,
                        }
                    )
                    if args.save_logs:
                        log_path = output_dir / "logs" / (
                            f"{benchmark.instance}.{variant.variant}."
                            f"t{variant.threads}.r{repeat}.log"
                        )
                        log_path.write_text(output, encoding="utf-8")
                    append_result_row(path, row)
                    existing[solver][key] = {
                        str(field): str(row.get(field, ""))
                        for field in FIELDS
                    }

                current_rows = [
                    existing[solver].get(
                        (
                            benchmark.instance,
                            variant.variant,
                            str(variant.threads or ""),
                            str(repeat),
                        )
                    )
                    for repeat in range(1, args.rounds + 1)
                ]
                if (
                    len(current_rows) == args.rounds
                    and all(
                        row is not None and row.get("status") == "timeout"
                        for row in current_rows
                    )
                ):
                    inherited_from = int(variant.threads)
                    print(
                        f"[thread-compare {benchmark.instance} "
                        f"{variant.variant} T{variant.threads}] "
                        f"{args.rounds}/{args.rounds} timeout; "
                        "smaller thread counts recorded as inherited timeout",
                        flush=True,
                    )
    return list(paths.values())


def apply_solution_checks(rows: list[dict[str, object]]) -> None:
    by_instance: dict[str, list[dict[str, object]]] = {}
    for row in rows:
        by_instance.setdefault(str(row["instance"]), []).append(row)
    for group in by_instance.values():
        successful = [
            row
            for row in group
            if row.get("status") == "success" and row.get("solutions")
        ]
        if not successful:
            for row in group:
                row["solutions_match"] = ""
            continue
        reference = next(
            (
                row
                for row in successful
                if row.get("variant") == "DXD" and str(row.get("threads")) == "1"
            ),
            successful[0],
        )
        reference_count = str(reference["solutions"])
        for row in group:
            if row.get("status") != "success" or not row.get("solutions"):
                row["solutions_match"] = ""
                continue
            matches = str(row["solutions"]) == reference_count
            row["solutions_match"] = str(matches)
            if not matches:
                row["status"] = "solution_mismatch"
                row["error"] = (
                    f"reference solutions={reference_count}; "
                    f"observed={row['solutions']}"
                )


def write_summary(raw_paths: list[Path], summary_path: Path) -> None:
    grouped: dict[tuple[str, str, str], list[dict[str, str]]] = {}
    for raw_path in raw_paths:
        with raw_path.open(encoding="utf-8", newline="") as stream:
            for row in csv.DictReader(stream):
                grouped.setdefault(
                    (row["solver"], row["variant"], row["threads"]), []
                ).append(row)

    with summary_path.open("w", encoding="utf-8", newline="") as stream:
        fields = (
            "solver",
            "variant",
            "threads",
            "runs",
            "success",
            "timeout",
            "inherited_timeouts",
            "errors",
            "min_time_s",
            "median_time_s",
            "max_time_s",
        )
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for (solver, variant, threads), rows in sorted(grouped.items()):
            times = [
                float(row["time_s"])
                for row in rows
                if row["status"] == "success" and row["time_s"]
            ]
            writer.writerow(
                {
                    "solver": solver,
                    "variant": variant,
                    "threads": threads,
                    "runs": len(rows),
                    "success": sum(row["status"] == "success" for row in rows),
                    "timeout": sum(row["status"] == "timeout" for row in rows),
                    "inherited_timeouts": sum(
                        int(row.get("inherited_timeout") or 0)
                        for row in rows
                    ),
                    "errors": sum(
                        row["status"] not in ("success", "timeout") for row in rows
                    ),
                    "min_time_s": f"{min(times):.6f}" if times else "",
                    "median_time_s": (
                        f"{statistics.median(times):.6f}" if times else ""
                    ),
                    "max_time_s": f"{max(times):.6f}" if times else "",
                }
            )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--suite",
        required=True,
        choices=("exact", "dxd-versions", "thread-compare"),
    )
    parser.add_argument(
        "--benchmark-set",
        choices=("old", "new", "all"),
        default="all",
    )
    parser.add_argument(
        "--input-dir",
        type=Path,
        help="Use .txt files directly in this directory instead of the benchmark manifest.",
    )
    parser.add_argument(
        "--serial",
        action="store_true",
        help="Run one solver process at a time without changing solver thread counts.",
    )
    parser.add_argument(
        "--group",
        choices=("single-thread", "multi-thread", "all"),
        default="all",
        help=(
            "DXD thread group; all runs T1 first (concurrent by default), "
            "then T8 (serial)"
        ),
    )
    parser.add_argument("--case-list", type=Path)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--timeout", type=int, default=1500)
    parser.add_argument(
        "--rounds",
        type=int,
        help="repeat count; defaults to 5 for thread-compare and 1 otherwise",
    )
    parser.add_argument("--memory-gb", type=int, default=12)
    parser.add_argument(
        "--dxz-memory-gb",
        type=int,
        default=DEFAULT_DXZ_MEMORY_GB,
        help=(
            "per-process memory limit for DXZ in the exact suite; "
            "other variants use --memory-gb"
        ),
    )
    parser.add_argument(
        "--single-thread-memory-gb",
        type=int,
        default=DEFAULT_SINGLE_THREAD_MEMORY_GB,
        help=(
            "per-process memory limit for the three DXD variants at T1; "
            "T8 and other variants use --memory-gb"
        ),
    )
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--resume",
        action="store_true",
        help=(
            "resume using --output-dir; skip terminal rows except memout, "
            "which is retried"
        ),
    )
    parser.add_argument(
        "--save-logs",
        action="store_true",
        help="store every solver stdout under the run directory",
    )
    parser.add_argument(
        "--no-stats",
        action="store_true",
        help=(
            "disable --enable-cc-stats in the default single-thread "
            "DXD-versions group"
        ),
    )
    parser.add_argument(
        "--dxz-stats",
        action="store_true",
        help=(
            "enable DXZ cache statistics for the exact suite and record "
            "cache_reads/cache_hits/cache_hit_rate"
        ),
    )
    args = parser.parse_args()

    if args.timeout < 1:
        parser.error("--timeout must be >= 1")
    if args.memory_gb < 0:
        parser.error("--memory-gb must be >= 0")
    if args.dxz_memory_gb < 0:
        parser.error("--dxz-memory-gb must be >= 0")
    if args.single_thread_memory_gb < 0:
        parser.error("--single-thread-memory-gb must be >= 0")
    if args.rounds is None:
        args.rounds = (
            DEFAULT_THREAD_COMPARE_ROUNDS
            if args.suite == "thread-compare"
            else 1
        )
    if args.rounds < 1:
        parser.error("--rounds must be >= 1")
    if args.input_dir is not None and args.benchmark_set != "all":
        parser.error("--benchmark-set old/new applies only to the manifest, not --input-dir")
    if args.suite == "exact" and args.benchmark_set == "old":
        parser.error("the exact suite is intentionally limited to the new ROME set")
    if args.group != "all" and args.suite != "dxd-versions":
        parser.error("--group single-thread/multi-thread requires --suite dxd-versions")
    if args.dxz_stats and args.suite != "exact":
        parser.error("--dxz-stats requires --suite exact")
    if not MAIN_EXECUTABLE.is_file():
        parser.error(f"solver executable not found: {MAIN_EXECUTABLE}")

    try:
        if args.input_dir is not None:
            args.input_dir = args.input_dir.expanduser().resolve()
            entries = read_input_dir(args.input_dir)
        else:
            entries = read_manifest()
        benchmarks = select_benchmarks(
            entries, args.benchmark_set, args.case_list
        )
    except (OSError, ValueError) as error:
        parser.error(str(error))
    if args.suite == "exact" and args.input_dir is None:
        benchmarks = [entry for entry in benchmarks if entry.dataset == "new"]
        if not benchmarks:
            parser.error("the exact suite requires at least one new ROME instance")
    if args.limit:
        benchmarks = benchmarks[: args.limit]
    variants = variants_for(
        args.suite,
        args.group,
        stats_mode=not args.no_stats,
    )
    if args.suite == "exact":
        variants = [
            replace(variant, memory_gb=args.dxz_memory_gb)
            if variant.algorithm == "dxz"
            else variant
            for variant in variants
        ]
    elif args.suite == "dxd-versions":
        variants = [
            replace(variant, memory_gb=args.single_thread_memory_gb)
            if variant.threads == 1
            else variant
            for variant in variants
        ]
    if args.dxz_stats:
        variants = [
            replace(variant, stats_mode=True)
            if variant.algorithm == "dxz"
            else variant
            for variant in variants
        ]

    run_id = datetime.now().strftime("%Y%m%d_%H%M%S")
    dataset_label = args.input_dir.name if args.input_dir else args.benchmark_set
    if args.output_dir is None:
        output_dir = DEFAULT_RESULTS_ROOT / (
            f"{run_id}_{args.suite}_{dataset_label}"
        )
    else:
        output_dir = args.output_dir.resolve()
    summary_path = output_dir / "summary.csv"
    log_dir = output_dir / "logs"

    planned = len(benchmarks) * len(variants) * args.rounds
    execution = "serial" if args.serial else "concurrent"
    print(
        f"suite={args.suite} benchmarks={len(benchmarks)} "
        f"variants={len(variants)} rounds={args.rounds} planned_runs={planned}"
    )
    if args.suite == "exact":
        print(
            f"memory_gb=DLX:{args.memory_gb} "
            f"DXZ:{args.dxz_memory_gb}"
        )
        print(f"schedule=DLX_and_DXZ_{execution}")
    elif args.suite == "dxd-versions":
        print(
            f"memory_gb=T1:{args.single_thread_memory_gb} "
            f"T8:{args.memory_gb}"
        )
    if args.suite == "dxd-versions":
        schedules = []
        if args.group in ("single-thread", "all"):
            schedules.append(
                "threads_1_serial" if args.serial else "threads_1_three_workers_concurrent"
            )
        if args.group in ("multi-thread", "all"):
            schedules.append("threads_8_three_workers_serial")
        print(f"schedule={';'.join(schedules)}")
    elif args.suite == "thread-compare":
        print(
            "schedule=per_case_algorithms_Hybrid,DXD-Threshold,DXD;"
            "threads_8,4,2,1;timeout_cascade=same_algorithm"
        )
    elif args.suite == "exact":
        print(
            "schedule=DLX_DXZ_two_workers_concurrent;"
            "outputs=runs_DLX.csv,runs_DXZ.csv"
        )
    if args.dry_run:
        for benchmark in benchmarks:
            print(
                f"{benchmark.dataset}/{benchmark.category}/"
                f"{benchmark.instance} -> {benchmark.path}"
            )
        for variant in variants:
            print(
                f"variant={variant.variant} solver={variant.solver} "
                f"threads={variant.threads or '-'} "
                f"stats_mode={int(variant.stats_mode)} "
                f"memory_gb="
                f"{variant.memory_gb if variant.memory_gb is not None else args.memory_gb}"
            )
        return 0
    if args.resume and not args.output_dir:
        parser.error("--resume requires --output-dir")

    output_dir.mkdir(parents=True, exist_ok=True)
    if args.save_logs:
        log_dir.mkdir(parents=True, exist_ok=True)

    STOP_REQUESTED.clear()
    previous_handlers = {
        signal.SIGINT: signal.getsignal(signal.SIGINT),
        signal.SIGTERM: signal.getsignal(signal.SIGTERM),
    }
    signal.signal(signal.SIGINT, handle_stop_signal)
    signal.signal(signal.SIGTERM, handle_stop_signal)
    atexit.register(interrupt_active_processes, 2.0)
    try:
        if args.suite == "exact":
            raw_paths = run_exact(
                benchmarks,
                variants,
                output_dir,
                run_id,
                args,
            )
        elif args.suite == "dxd-versions":
            raw_paths = run_dxd_versions(
                benchmarks,
                variants,
                output_dir,
                run_id,
                args,
            )
        else:
            raw_paths = run_thread_compare(
                benchmarks,
                variants,
                output_dir,
                run_id,
                args,
            )
    except KeyboardInterrupt:
        STOP_REQUESTED.set()
        interrupt_active_processes(5.0)
        print(
            "[experiment] interrupted; all active solver process trees stopped",
            file=sys.stderr,
            flush=True,
        )
        return 130
    finally:
        atexit.unregister(interrupt_active_processes)
        signal.signal(signal.SIGINT, previous_handlers[signal.SIGINT])
        signal.signal(signal.SIGTERM, previous_handlers[signal.SIGTERM])

    finalize_result_files(raw_paths, summary_path)
    write_combined_results(raw_paths, output_dir / "runs.csv")
    config = {
        "run_id": run_id,
        "suite": args.suite,
        "benchmark_set": "custom" if args.input_dir else args.benchmark_set,
        "input_dir": str(args.input_dir) if args.input_dir else None,
        "serial": args.serial,
        "group": args.group,
        "benchmarks": len(benchmarks),
        "variants": [variant.__dict__ for variant in variants],
        "rounds": args.rounds,
        "timeout_s": args.timeout,
        "memory_gb": args.memory_gb,
        "dxz_memory_gb": (
            args.dxz_memory_gb if args.suite == "exact" else None
        ),
        "single_thread_memory_gb": (
            args.single_thread_memory_gb
            if args.suite == "dxd-versions"
            else None
        ),
        "dxz_stats": args.dxz_stats,
        "stats_mode": any(variant.stats_mode for variant in variants),
        "solver": str(MAIN_EXECUTABLE),
        "result_files": [str(path) for path in raw_paths],
    }
    if args.suite == "exact":
        config["schedule"] = {
            "execution": f"DLX_and_DXZ_{execution}",
            "result_files": "one_csv_per_algorithm",
        }
    elif args.suite == "dxd-versions":
        config["schedule"] = {
            "selected_group": args.group,
            "threads_1": (
                f"DXD,DXD-Threshold,Hybrid_workers_{execution};"
                "cc_stats="
                + ("enabled" if not args.no_stats else "disabled")
                if args.group in ("single-thread", "all")
                else "not_selected"
            ),
            "threads_8": (
                "DXD,DXD-Threshold,Hybrid_workers_serial;"
                "normal_mode"
                if args.group in ("multi-thread", "all")
                else "not_selected"
            ),
            "dxd_threshold_ratio": float(THRESHOLD_RATIO),
            "hybrid_engine": "runtime",
        }
    elif args.suite == "thread-compare":
        config["schedule"] = {
            "execution": "per_case_algorithm_then_thread",
            "algorithms": list(THREAD_COMPARE_ALGORITHMS),
            "threads": list(THREAD_COMPARE_THREADS),
            "rounds": args.rounds,
            "timeout_cascade": (
                "If all repeats for one algorithm and thread count time out, "
                "all smaller thread counts for that algorithm and case are "
                "recorded as inherited timeouts."
            ),
        }
    (output_dir / "config.json").write_text(
        json.dumps(config, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    for raw_path in raw_paths:
        print(f"raw results: {raw_path}")
    print(f"summary: {summary_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
