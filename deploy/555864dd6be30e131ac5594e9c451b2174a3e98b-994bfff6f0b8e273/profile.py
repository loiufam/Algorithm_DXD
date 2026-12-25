"""Host-specific Linux policy checks. No firmware or system writes."""
from pathlib import Path
import socket

ROOT = Path('/sys/devices/system/cpu')
HOSTS = {'611-2': '611lab2', '611-3': '611lab3', '611-4': '611lab4'}
SLOTS = (8, 1, 12, 5)
THREADS = (1, 2, 4, 8, 16)
LIMIT = 32 << 30
TIMEOUT = 1500
TARGET = ('performance', '4500000', '4500000')
KEYS = ('scaling_governor', 'scaling_min_freq', 'scaling_max_freq')


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def layout(host, threads):
    require(host in HOSTS.values(), 'unknown host')
    if host == '611lab2':
        require(threads in THREADS, 'unsupported thread count')
        return [tuple(range(8, 8 + threads)) if threads <= 8 else tuple(range(16))]
    require(threads == 1, 'single-thread solvers only')
    return [(i,) for i in SLOTS]


def read(path):
    return path.read_text().strip()


def counters(cpu):
    fields = read(ROOT / f'cpu{cpu}/acpi_cppc/feedback_ctrs').split()
    ref, delivered = (int(s.split(':')[1]) for s in fields)
    require(fields[0].startswith('ref:') and fields[1].startswith('del:'), 'CPPC format')
    return ref, delivered


def inspect(host, strict=True):
    require(HOSTS.get(socket.gethostname()) == host, 'unexpected Linux host')
    require('AMD Ryzen 9 7950X ' in read(Path('/proc/cpuinfo')), 'unexpected processor')
    mem = int(read(Path('/proc/meminfo')).split()[1]) / 2**20
    require(120 <= mem <= 128, 'unexpected memory')
    require(read(ROOT / 'online') == '0-31', 'online CPUs')
    require(read(ROOT / 'amd_pstate/status') == 'active', 'amd_pstate mode')
    policies = {}
    for i in range(32):
        core = i % 16
        d = ROOT / f'cpu{i}'
        require(read(d / 'topology/thread_siblings_list') == f'{core},{core+16}', f'SMT cpu{i}')
        cache = ('0-7,16-23', '8-15,24-31')[core // 8]
        require(read(d / 'cache/index3/shared_cpu_list') == cache, f'L3 cpu{i}')
        freq = d / 'cpufreq'
        require(read(freq / 'scaling_driver') == 'amd-pstate-epp', f'driver cpu{i}')
        policies[i] = tuple(read(freq / k) for k in KEYS)
        if i < 16:
            counters(i)
    ready = all(v == TARGET for v in policies.values())
    require(ready or not strict, 'CPUFreq policy mismatch. Refusing solver launch')
    return dict(host=host, memory_gib=round(mem, 2), ready=ready, policies=policies,
                driver='amd-pstate-epp', limit_bytes=LIMIT, timeout_s=TIMEOUT,
                bindings={n: layout(host, n) for n in (THREADS if host == '611lab2' else [1])})
