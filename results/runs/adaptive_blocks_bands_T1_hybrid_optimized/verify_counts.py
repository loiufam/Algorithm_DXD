"""Independent exact counts from the generator's partition and a fixed column order."""
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re

HERE = Path(__file__).resolve().parent


def count_block(width, rows):
    # The lowest uncovered column can only be covered by a row whose
    # lowest column is that column. No DLX, component queries or heuristics.
    choices = [[] for _ in range(width)]
    for mask in rows:
        choices[(mask & -mask).bit_length() - 1].append(mask)

    @lru_cache(None)
    def count(left):
        if not left:
            return 1
        i = (left & -left).bit_length() - 1
        return sum(count(left ^ row) for row in choices[i] if left & row == row)

    total = count((1 << width) - 1)
    count.cache_clear()
    return total


def exact(path, case):
    lines = path.read_text().splitlines()
    n, m = map(int, lines[0].split())
    blocks = case['block_reports']
    assert (n, m) == (case['cols'], case['rows']) and len(lines) == m + 1
    assignment = {}
    rows = [[] for _ in blocks]
    for i, b in enumerate(blocks):
        for c in range(b['cols']):
            assignment[b['column_offset'] + c + 1] = i
    assert set(assignment) == set(range(1, n + 1))
    for line in lines[1:]:
        size, *cols = map(int, line.split())
        assert size == len(set(cols)) == len(cols)
        i = assignment[cols[0]]
        assert all(assignment[c] == i for c in cols)
        rows[i].append(sum(1 << (c - blocks[i]['column_offset'] - 1) for c in cols))
    result = 1
    for b, rs in zip(blocks, rows):
        assert len(rs) == b['rows']
        result *= count_block(b['cols'], rs)
    return result


if __name__ == '__main__':
    config = json.loads((HERE / 'config.json').read_text())
    data = Path(config['input_dir'])
    cases = json.loads((data / 'batch_manifest.json').read_text())['cases']
    manifest = {Path(case['output']).stem: case for case in cases}
    for name, digest in config['inputs_sha256'].items():
        path = data / (name + '.txt')
        assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
        expected = exact(path, manifest[name])
        log = (HERE / 'logs' / f'{name}.Hybrid.t1.r1.log').read_text()
        actual = int(re.search(r'^Hybrid Exact Solutions: (\d+)$', log, re.M)[1])
        assert actual == expected, (name, actual, expected)
        print(name, 'OK', expected, flush=True)
