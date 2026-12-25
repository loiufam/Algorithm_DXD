"""Run one foreground command in a transient systemd user service."""
import argparse
import csv
import fcntl
import json
import os
from pathlib import Path
import resource
import select
import signal
import subprocess
import sys
import time

from profile import HOSTS, LIMIT, TIMEOUT, counters, inspect, layout, read, require

HERE = Path(__file__).resolve().parent
BOOT = Path('/proc/sys/kernel/random/boot_id')
BUSY = 75


def reserve(host, threads):
    # Share slot locks with the legacy profile, without its 96 GiB token pool.
    base = Path.home() / '.cache/dxd-7950x-slots'
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (base / 'dispatch').open('a') as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        require(threads == 1, 'stats requires 1T')
        for cpus in [(8,), (1,), (12,)]:
            lock = (base / str(cpus[0])).open('a')
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                lock.close()
                continue
            return cpus, lock
    sys.exit(BUSY)


def environment(cpus):
    n = str(len(cpus))
    env = os.environ.copy()
    for key in ('GOMP_CPU_AFFINITY', 'KMP_AFFINITY', 'KMP_HW_SUBSET'):
        env.pop(key, None)
    env.update(OMP_NUM_THREADS=n, OMP_THREAD_LIMIT=n, OMP_DYNAMIC='FALSE',
               OMP_PLACES=','.join('{%d}' % i for i in cpus), OMP_PROC_BIND='close',
               EXPERIMENT_CPUS=','.join(map(str, cpus)), OPENBLAS_NUM_THREADS='1',
               MKL_NUM_THREADS='1', BLIS_NUM_THREADS='1', NUMEXPR_NUM_THREADS='1')
    return env


def sample(cpus):
    return {i: (*counters(i), time.monotonic_ns()) for i in cpus}


def delta(old, new, tsc):
    ref, delivered, ns = (b - a for a, b in zip(old, new))
    if ref <= 0 or delivered < 0 or ns <= 0:
        return ns, ref, delivered, None, None
    return ns, ref, delivered, 100 * ref / (tsc * ns / 1000), tsc * delivered / ref


def cgroup():
    path = read(Path('/proc/self/cgroup')).split('0::')[-1]
    cg = Path('/sys/fs/cgroup') / path.lstrip('/')
    require(cg.name.startswith('em7950-') and cg.name.endswith('.service'), 'wrong service')
    require(read(cg / 'memory.max') == str(LIMIT), 'MemoryMax missing')
    require(read(cg / 'memory.swap.max') == '0', 'swap limit missing')
    require((cg / 'memory.peak').is_file(), 'memory.peak missing')
    return cg


def monitor(a, cpus, cg, profile, calibration):
    out = a.output.resolve()
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    tsc = calibration['tsc_mhz']
    cmd = a.command
    deadline = TIMEOUT
    if a.test:
        cmd = [str(HERE / 'probe'), {'normal': '0.45', 'hold': '2', 'timeout': '1'}[a.test]]
        if a.test == 'timeout':
            deadline = 0.15
    meta = dict(host=a.host, profile=HERE.name, threads=a.threads, cpus=cpus, command=cmd,
                cwd=os.getcwd(), memory_max_bytes=LIMIT, timeout_s=deadline, tsc_mhz=tsc,
                test=a.test, policy_ready=profile['ready'], started_ns=time.time_ns())
    (out / 'config.json').write_text(json.dumps(meta, indent=2))
    totals = {i: [0, 0] for i in cpus}
    timed_out = False
    with (out / 'samples.csv').open('w', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(['elapsed_s', 'cpu', 'interval_ns', 'ref', 'delivered', 'busy_pct', 'busy_mhz'])
        last = sample(cpus)
        start = time.monotonic()
        process = subprocess.Popen(cmd, env=environment(cpus), start_new_session=True)
        pidfd = None
        try:
            pidfd = os.pidfd_open(process.pid)
            while True:
                left = start + deadline - time.monotonic()
                if select.select([pidfd], [], [], max(0, min(1, left)))[0]:
                    process.wait()
                elif time.monotonic() >= start + deadline and process.poll() is None:
                    timed_out = True
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                elapsed = time.monotonic() - start
                current = sample(cpus)
                for i in cpus:
                    row = delta(last[i], current[i], tsc)
                    writer.writerow([elapsed, i, *row])
                    if row[-1] is not None:
                        totals[i][0] += row[1]
                        totals[i][1] += row[2]
                last = current
                f.flush()
                if process.returncode is not None:
                    break
        finally:
            if pidfd is not None:
                os.close(pidfd)
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    events = dict(line.split() for line in read(cg / 'memory.events').splitlines())
    oom = int(events['oom_kill'])
    status = 'timeout' if timed_out else 'mem_out' if oom else 'error' if process.returncode else 'success'
    ref = sum(v[0] for v in totals.values())
    delivered = sum(v[1] for v in totals.values())
    meta.update(ended_ns=time.time_ns(), elapsed_s=elapsed, exit_code=process.returncode,
                status=status, peak_rss_kib=usage.ru_maxrss, oom_kill=oom,
                cgroup_peak_bytes=int(read(cg / 'memory.peak')),
                busy_mhz=tsc * delivered / ref if ref else None,
                per_cpu_mhz={i: tsc*d/r if r else None for i, (r, d) in totals.items()},
                policy_ready_end=inspect(a.host, strict=False)['ready'])
    (out / 'metrics.tmp').write_text(json.dumps(meta, indent=2))
    (out / 'metrics.tmp').replace(out / 'metrics.json')
    if not a.test and not meta['policy_ready_end']:
        return 78
    return 124 if timed_out else 137 if oom else process.returncode if process.returncode >= 0 else 128-process.returncode


def main():
    import uuid
    p = argparse.ArgumentParser()
    p.add_argument('--service', action='store_true')
    p.add_argument('--test', choices=['normal', 'hold', 'timeout'])
    p.add_argument('host', choices=HOSTS.values())
    p.add_argument('threads', type=int)
    p.add_argument('output', type=Path)
    p.add_argument('command', nargs=argparse.REMAINDER)
    a = p.parse_args()
    if bool(a.test) == bool(a.command):
        p.error('supply a solver command OR a built-in test')
    layout(a.host, a.threads)
    if not a.service:
        unit = 'em7950-' + uuid.uuid4().hex
        args = ['systemd-run', '--user', '--pipe', '--wait', '--quiet', '--collect', '--same-dir',
                '--unit', unit, '-p', 'MemoryMax=32G', '-p', 'MemorySwapMax=0',
                '-p', 'OOMPolicy=continue', '-p', 'RuntimeMaxSec=1515', '-p', 'TimeoutStopSec=1',
                sys.executable, '-B', str(HERE / 'stats_slot.py'), '--service', *sys.argv[1:]]
        os.execvp(args[0], args)
    os.umask(0o077)
    cg = cgroup()
    profile = inspect(a.host, strict=not a.test)
    calibration = json.loads(read(HERE / 'calibration.json'))
    require(calibration['boot'] == read(BOOT), 'recalibration required after reboot')
    cpus, lock = reserve(a.host, a.threads)
    with lock:
        os.sched_setaffinity(0, cpus)
        resource.setrlimit(resource.RLIMIT_AS, (LIMIT, LIMIT))
        return monitor(a, cpus, cg, profile, calibration)


if __name__ == '__main__':
    sys.exit(main())
