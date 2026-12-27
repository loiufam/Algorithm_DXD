"""Check block-local residual memoization against a small partition recurrence."""
from itertools import combinations
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import re
import subprocess
import sys


def solve(exe, path, threads):
    env = os.environ.copy()
    env.pop('DXD_HYBRID_NODE_POOL', None)
    result = subprocess.run(
        [exe, '-a', 'hybrid', '--hybrid-engine', 'runtime', '-t', str(threads),
         '-i', str(path), '--enable-cc-stats', '--threshold-ratio', '1'],
        env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        timeout=40, check=True)
    def metric(name):
        match = re.search(r'^' + name + r': (\d+)$', result.stdout, re.M)
        if not match:
            raise AssertionError(result.stdout[-3000:])
        return int(match[1])
    return tuple(metric(label) for label in (
        '(?:Hybrid Exact )?Solutions', 'DNNF Size', 'Hybrid Residual Mask States',
        'CC Stats Cache Queries', 'CC Stats Cache Hits'))


def check(exe):
    # Distinct copies of every singleton exercise repeated child masks.
    n = 18
    rows = [row for offset in (0, n) for size in (1, 1, 2, 3)
            for row in combinations(range(offset + 1, offset + n + 1), size)]
    counts = [1, 2, 5]
    for k in range(3, n + 1):
        counts.append(2 * counts[-1] + (k - 1) * counts[-2]
                      + (k - 1) * (k - 2) // 2 * counts[-3])
    with TemporaryDirectory() as temp:
        path = Path(temp) / 'dense.txt'
        path.write_text(f'{2*n} {len(rows)}\n' + ''.join(
            f"{len(row)} {' '.join(map(str, row))}\n" for row in rows))
        reference = solve(exe, path, 1)
        assert reference[0] == counts[n] ** 2 and reference[2] > 0 and reference[4] > 0, reference
        for threads in (2, 4):
            actual = solve(exe, path, threads)
            assert actual == reference, (reference, actual)
            print(threads, actual)


if __name__ == '__main__':
    check(sys.argv[1])
