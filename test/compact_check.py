import itertools, os, random, re, subprocess, sys, tempfile
from pathlib import Path
main, check = sys.argv[1:]
rng = random.Random(20261223)
env = dict(os.environ, DXD_MAC_RSS_MONITOR="1")
def run(cmd):
    r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=12)
    assert r.returncode == 0, (cmd, r.stdout[-500:], r.stderr[-500:])
    return r.stdout
def case(n, rows, expected, fallback=False):
    f.write_text(f"{n} {len(rows)}\n" + "".join(
        f"{len(r)} " + " ".join(map(str,r)) + "\n" for r in rows))
    for t in ("1","8"):
        if not fallback: run([check, str(f), t])
        for opts in (["dxd"],["dxd","--dxd-threshold"],["hybrid"]):
            out=run([main,"-a",*opts,"--threshold-ratio","0.025","--compact-blocks",
                     "-i",str(f),"-t",t,"--time-limit","5","--memory-limit-mib","1024"])
            assert ("Compact Blocks: fallback" in out)==fallback
            assert re.findall(r"^Exact Solutions: (\d+)$",out,re.M)==[str(expected)],out

with tempfile.TemporaryDirectory() as folder:
    f=Path(folder)/"case.txt"
    case(4,[(1,), (1,), (2,3), (4,)],2)
    case(4,[(1,2),(2,3),(4,)],0)
    case(3,[(1,),(3,)],0)
    case(65,[tuple(range(1,65)),(65,)],1)
    case(66,[tuple(range(1,66)),(66,)],1,True)
    case(3,[(1,2),(2,3),(3,)],1,True)
    case(80,[(j,) for j in range(1,81)]*2,2**80)
    # A connected chain whose residual can split above the Hybrid cutoff.
    case(30,[(j,) for j in range(1,31)]+[(1,16)]+[(j,j+1) for j in range(2,29)],514229+610*377)
    for trial in range(15):
        rows=[tuple(j for j in range(1,7) if rng.randrange(3)==0) for _ in range(10)]
        rows=[r for r in rows if r]+[(7,)]
        count=sum(sorted(itertools.chain.from_iterable(r for r,b in zip(rows,mask) if b))==list(range(1,8))
                  for mask in itertools.product([0,1], repeat=len(rows)))
        case(7,rows,count)
print("Compact search and circuit checks passed")
