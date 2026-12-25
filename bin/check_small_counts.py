"""Independent exact-cover counts for graphs, set_partition and ROME using integer bit masks."""
import csv,sys
from functools import lru_cache
from pathlib import Path
from hybrid_frequency import names,manifest

def solve(name):
    src=manifest[name]
    with open(src['path']) as f:
        n,m=map(int,next(f).split())
        by_first=[[] for _ in range(n)]
        for _ in range(m):
            a=list(map(int,next(f).split()))
            if src['category']=='set_partition': a=a[1:]
            if a[0]!=len(set(a[1:])) or not 1<=min(a[1:])<=max(a[1:])<=n: raise ValueError(name)
            mask=sum(1<<(i-1) for i in a[1:])
            by_first[min(a[1:])-1].append(mask)
    @lru_cache(None)
    def visit(free):
        if not free: return 1
        i=(free&-free).bit_length()-1
        return sum(visit(free^x) for x in by_first[i] if free&x==x)
    # Distinct connected components must be covered independently.
    components=[1<<i for i in range(n)]
    for bucket in by_first:
        for row in bucket:
            union=row
            while row:
                bit=row & -row
                union |= components[bit.bit_length()-1]
                row ^= bit
            rest=union
            while rest:
                bit=rest & -rest
                components[bit.bit_length()-1]=union
                rest ^= bit
    result=1
    for component in set(components):
        result*=visit(component)
        visit.cache_clear()
    visit.cache_clear()
    return result
if __name__=='__main__':
    out=Path(sys.argv[1])
    with (out/'independent.csv').open('w') as f:
        w=csv.writer(f)
        w.writerow(['instance','solutions'])
        for name in names[10:]:
            v=solve(name)
            print(name,v,flush=True)
            w.writerow([name,v])
            f.flush()
