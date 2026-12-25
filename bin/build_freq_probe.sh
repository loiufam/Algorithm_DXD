#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
d="$PWD/build/freq_probe"
mkdir -p "$d/tree"
cp -r src include test CMakeLists.txt "$d/tree/"
python3 - "$d/tree" <<'PY'
from pathlib import Path
import sys
tree=Path(sys.argv[1])
p=tree/'include/ParallelTaskQueue.h'
s=p.read_text()
assert s.count('[this] { workerLoop(); }')==1
s=s.replace('#include <algorithm>',r'''#include <algorithm>
#include <sched.h>
#include <cstdio>
#include <cstdlib>
inline void pinProbeWorker(int i) {
    int cpu=(8+i)%16;
    cpu_set_t mask;
    CPU_ZERO(&mask);
    CPU_SET(cpu,&mask);
    if(i>=16 || sched_setaffinity(0,sizeof(mask),&mask) || sched_getcpu()!=cpu) std::abort();
    std::fprintf(stderr,"Pinned %d %d\n",i,cpu);
}''').replace('workers_.reserve(', 'pinProbeWorker(0); workers_.reserve(').replace('[this] { workerLoop(); }','[this,i] { pinProbeWorker(i+1); workerLoop(); }')
p.write_text(s)
for name in ['HybridDXD','DXDSolver']:
    p=tree/'src'/(name+'.cpp')
    s=p.read_text()
    assert 'if (solutionCount.size() > 12)' in s
    p.write_text(s.replace('if (solutionCount.size() > 12)','if (false)'))
PY
cmake -S "$d/tree" -B "$d/out" -DCMAKE_BUILD_TYPE=Release -DALGORITHM_DXD_BIN_DIR="$d/bin"
cmake --build "$d/out" --target main -j 8
