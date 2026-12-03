#!/usr/bin/env python3
"""Run serial exact-cover algorithm thread-scaling experiments.

Each input instance is executed with every requested algorithm and thread
count. Runs are strictly serial. By default HybridDXD is executed with
threads 1 and 8, and every configuration is repeated five times. Performance
measurements do not enable CC statistics.
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import shlex
import signal
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SOLVER = ROOT / "bin" / "main"
DEFAULT_LOG_DIR = ROOT / "logs"
DEFAULT_RESULTS_DIR = ROOT / "results"
DEFAULT_SPEEDUP_RESULTS_DIR = DEFAULT_RESULTS_DIR / "speedup"
SUPPORTED_INPUT_SUFFIXES = {".txt", ".ec"}

TIME_RE = re.compile(r"^Time:\s*([\d.eE+-]+)\s*s", re.MULTILINE)
SOLUTION_RE = re.compile(
    r"^Solutions(?: \(scientific\))?:\s*(\S+)", re.MULTILINE
)
BLOCKS_RE = re.compile(r"^Max Blocks:\s*(\d+)", re.MULTILINE)
ROWS_RE = re.compile(r"^rows:\s*(\d+)", re.MULTILINE)
COLS_RE = re.compile(r"^cols:\s*(\d+)", re.MULTILINE)
TIMEOUT_MARKERS = ("搜索超时", "Time bound", "timeout")


@dataclass(frozen=True)
class AlgorithmConfig:
    name: str
    solver_algorithm: str
    extra_args: tuple[str, ...] = ()


ALGORITHM_CONFIGS = {
    "hybrid": AlgorithmConfig("hybrid", "hybrid"),
    "dxd": AlgorithmConfig("dxd", "dxd"),
    "dxd-threshold": AlgorithmConfig(
        "dxd-threshold",
        "dxd",
        ("--dxd-threshold", "--threshold-ratio", "0.5"),
    ),
}
ALGORITHM_ALIASES = {
    "hybrid": "hybrid",
    "dxd": "dxd",
    "dxd-threshold": "dxd-threshold",
    "dxd-0.5": "dxd-threshold",
}


@dataclass(frozen=True)
class Case:
    instance: str
    path: Path


@dataclass(frozen=True)
class RunResult:
    status: str
    solve_time: str
    cols: str
    rows: str
    blocks: str
    solution: str
    exit_code: int | None


def parse_threads(value: str) -> list[int]:
    try:
        threads = [
            int(token)
            for token in re.split(r"[,\s]+", value.strip())
            if token
        ]
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "threads must be comma-separated positive integers"
        ) from exc
    if not threads or any(thread < 1 for thread in threads):
        raise argparse.ArgumentTypeError(
            "threads must be comma-separated positive integers"
        )
    return list(dict.fromkeys(threads))


def parse_algorithms(value: str) -> list[str]:
    algorithms = []
    for token in re.split(r"[,\s]+", value.strip()):
        if not token:
            continue
        normalized = token.lower()
        if normalized not in ALGORITHM_ALIASES:
            choices = ", ".join(sorted(ALGORITHM_ALIASES))
            raise argparse.ArgumentTypeError(
                f"unknown algorithm {token!r}; choose from {choices}"
            )
        algorithms.append(ALGORITHM_ALIASES[normalized])
    if not algorithms:
        raise argparse.ArgumentTypeError("at least one algorithm is required")
    return list(dict.fromkeys(algorithms))


def collect_cases(
    input_file: Path | None,
    input_dir: Path | None,
) -> list[Case]:
    if input_file is not None:
        path = input_file.resolve()
        if not path.is_file():
            raise ValueError(f"input file does not exist: {path}")
        return [Case(instance=path.stem, path=path)]

    if input_dir is None:
        raise ValueError("either --input or --directory is required")
    directory = input_dir.resolve()
    if not directory.is_dir():
        raise ValueError(f"input directory does not exist: {directory}")
    paths = sorted(
        path
        for path in directory.rglob("*")
        if path.is_file()
        and path.suffix.lower() in SUPPORTED_INPUT_SUFFIXES
    )
    if not paths:
        suffixes = ", ".join(sorted(SUPPORTED_INPUT_SUFFIXES))
        raise ValueError(
            f"no benchmark files ({suffixes}) found under {directory}"
        )

    cases = [Case(instance=path.stem, path=path.resolve()) for path in paths]
    by_name: dict[str, list[Path]] = {}
    for case in cases:
        by_name.setdefault(case.instance, []).append(case.path)
    duplicates = {
        name: paths
        for name, paths in by_name.items()
        if len(paths) > 1
    }
    if duplicates:
        details = "; ".join(
            f"{name}: {', '.join(str(path) for path in paths)}"
            for name, paths in sorted(duplicates.items())
        )
        raise ValueError(
            "input directory contains duplicate instance stems: " + details
        )
    return cases


def first(pattern: re.Pattern[str], text: str) -> str:
    matches = pattern.findall(text)
    return matches[-1] if matches else ""


def parse_output(output: str) -> dict[str, str]:
    return {
        "solve_time": first(TIME_RE, output),
        "cols": first(COLS_RE, output),
        "rows": first(ROWS_RE, output),
        "blocks": first(BLOCKS_RE, output),
        "solution": first(SOLUTION_RE, output),
    }


def run_once(
    case: Case,
    algorithm: str,
    threads: int,
    timeout: int,
    solver: Path,
) -> tuple[RunResult, str, list[str]]:
    config = ALGORITHM_CONFIGS[algorithm]
    command = [
        str(solver),
        "-a",
        config.solver_algorithm,
        "-i",
        str(case.path),
        "-t",
        str(threads),
        "--time-limit",
        str(timeout),
        "--skip-dnnf-size",
        *config.extra_args,
    ]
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
    try:
        output, _ = process.communicate(timeout=timeout + 30)
        exit_code: int | None = process.returncode
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        output, _ = process.communicate()
        exit_code = None
        output += f"\n[experiment] process timeout after {timeout + 30}s\n"

    parsed = parse_output(output)
    if exit_code is None or any(
        marker.lower() in output.lower() for marker in TIMEOUT_MARKERS
    ):
        status = "timeout"
    elif exit_code != 0:
        status = "error"
    elif parsed["solve_time"] and parsed["solution"]:
        status = "success"
    else:
        status = "incomplete"

    result = RunResult(
        status=status,
        solve_time=parsed["solve_time"],
        cols=parsed["cols"],
        rows=parsed["rows"],
        blocks=parsed["blocks"],
        solution=parsed["solution"],
        exit_code=exit_code,
    )
    return result, output, command


def aggregate_results(
    case: Case,
    algorithm: str,
    threads: int,
    results: list[RunResult],
) -> dict[str, str]:
    successful = [result for result in results if result.status == "success"]
    times = [
        float(result.solve_time)
        for result in successful
        if result.solve_time
    ]
    successful_solutions = {
        result.solution for result in successful if result.solution
    }
    if len(successful_solutions) > 1:
        status = "solution_mismatch"
    elif successful_solutions and len(successful) == len(results):
        status = "success"
    elif not successful:
        statuses = {result.status for result in results}
        status = statuses.pop() if len(statuses) == 1 else "error"
    else:
        status = "partial"

    def first_value(field: str) -> str:
        for result in successful:
            value = getattr(result, field)
            if value:
                return value
        return ""

    row: dict[str, str] = {
        "instance": case.instance,
        "cols": first_value("cols"),
        "rows": first_value("rows"),
        "alg_name": algorithm,
        "threads": str(threads),
        "avg_solve_time": (
            f"{sum(times) / len(times):.9f}" if times else ""
        ),
        "blocks": first_value("blocks"),
        "solution": first_value("solution"),
        "status": status,
        "speedup_8_vs_1": "",
    }
    for index, result in enumerate(results, start=1):
        row[f"solve_time_{index}"] = (
            result.solve_time if result.status == "success" else ""
        )
    return row


def apply_speedups(rows: list[dict[str, str]]) -> None:
    by_algorithm: dict[str, dict[str, dict[str, str]]] = {}
    for row in rows:
        by_algorithm.setdefault(row["alg_name"], {})[row["threads"]] = row

    for thread_rows in by_algorithm.values():
        single = thread_rows.get("1")
        parallel = thread_rows.get("8")
        if single is None or parallel is None:
            continue
        if single["status"] != "success" or parallel["status"] != "success":
            continue
        single_time = float(single["avg_solve_time"])
        parallel_time = float(parallel["avg_solve_time"])
        if single_time <= 0 or parallel_time <= 0:
            continue
        speedup = f"{single_time / parallel_time:.9f}"
        single["speedup_8_vs_1"] = speedup
        parallel["speedup_8_vs_1"] = speedup


def result_fields(run_count: int) -> tuple[str, ...]:
    return (
        "instance",
        "cols",
        "rows",
        "alg_name",
        "threads",
        *(f"solve_time_{index}" for index in range(1, run_count + 1)),
        "avg_solve_time",
        "blocks",
        "solution",
        "status",
        "speedup_8_vs_1",
    )


def safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", value)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("-i", "--input", type=Path, help="single instance")
    inputs.add_argument(
        "-d", "--directory", type=Path, help="directory of instances"
    )
    parser.add_argument(
        "--threads",
        type=parse_threads,
        default=parse_threads("1,8"),
        help="comma-separated thread counts, executed in this order",
    )
    parser.add_argument(
        "--algorithms",
        type=parse_algorithms,
        default=parse_algorithms("hybrid"),
        help=(
            "comma-separated configurations: hybrid, dxd (no threshold), "
            "dxd-threshold (threshold ratio 0.5)"
        ),
    )
    parser.add_argument(
        "--runs", type=int, default=5, help="solver runs per configuration"
    )
    parser.add_argument(
        "--timeout", type=int, default=1500, help="solver time limit in seconds"
    )
    parser.add_argument(
        "--solver",
        type=Path,
        default=DEFAULT_SOLVER,
        help="solver executable",
    )
    parser.add_argument(
        "--log-dir",
        type=Path,
        help=(
            "directory for raw solver logs; defaults to "
            "logs/<current_run_time>/"
        ),
    )
    parser.add_argument(
        "--csv",
        type=Path,
        help=(
            "output CSV path; defaults to "
            "results/speedup/<current_run_time>/thread_speedup.csv"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the execution order without running the solver",
    )
    args = parser.parse_args()

    if args.runs < 1:
        parser.error("--runs must be positive")
    if args.timeout < 1:
        parser.error("--timeout must be positive")
    solver = args.solver.resolve()
    if not solver.is_file():
        parser.error(f"solver executable not found: {solver}")
    try:
        cases = collect_cases(args.input, args.directory)
    except ValueError as exc:
        parser.error(str(exc))

    total_runs = (
        len(cases)
        * len(args.threads)
        * len(args.algorithms)
        * args.runs
    )
    print(
        f"cases={len(cases)} algorithms={','.join(args.algorithms)} "
        f"threads={','.join(map(str, args.threads))} runs={args.runs} "
        f"total_solver_runs={total_runs}",
        flush=True,
    )
    if args.dry_run:
        for case in cases:
            for threads in args.threads:
                for algorithm in args.algorithms:
                    print(
                        f"{case.instance}: {algorithm} T{threads} "
                        f"x{args.runs}"
                    )
        return 0

    run_id = datetime.now().strftime("%Y%m%d_%H%M%S")
    csv_path = (
        args.csv.resolve()
        if args.csv is not None
        else DEFAULT_SPEEDUP_RESULTS_DIR / run_id / "thread_speedup.csv"
    )
    log_dir = (
        args.log_dir.resolve()
        if args.log_dir is not None
        else DEFAULT_LOG_DIR / run_id
    )
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)

    fields = result_fields(args.runs)
    run_index = 0
    status_counts: dict[str, int] = {}
    with csv_path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        stream.flush()

        for case in cases:
            case_rows = []
            for threads in args.threads:
                for algorithm in args.algorithms:
                    results = []
                    for repeat in range(1, args.runs + 1):
                        run_index += 1
                        log_path = log_dir / (
                            f"{run_id}.{safe_name(case.instance)}."
                            f"{algorithm}.t{threads}.r{repeat}.log"
                        )
                        print(
                            f"[{run_index}/{total_runs}] "
                            f"{case.instance} {algorithm} T{threads} "
                            f"run={repeat}",
                            flush=True,
                        )
                        result, output, command = run_once(
                            case,
                            algorithm,
                            threads,
                            args.timeout,
                            solver,
                        )
                        results.append(result)
                        log_path.write_text(
                            "$ "
                            + " ".join(
                                shlex.quote(token) for token in command
                            )
                            + "\n\n"
                            + output
                            + f"\n[exit_code={result.exit_code}]\n"
                            + f"[status={result.status}]\n",
                            encoding="utf-8",
                        )

                    row = aggregate_results(
                        case, algorithm, threads, results
                    )
                    status_counts[row["status"]] = (
                        status_counts.get(row["status"], 0) + 1
                    )
                    case_rows.append(row)

            apply_speedups(case_rows)
            for row in case_rows:
                writer.writerow(row)
            stream.flush()

    print(f"csv={csv_path}")
    print(f"logs={log_dir}")
    print(
        "status="
        + ",".join(
            f"{status}:{count}"
            for status, count in sorted(status_counts.items())
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
