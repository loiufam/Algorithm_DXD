#!/usr/bin/env python3
"""Check local topology. --apply sets only the Linux CPUFreq policy."""
import argparse, json, os, sys
from pathlib import Path
from socket import gethostname
p=argparse.ArgumentParser()
p.add_argument('role',choices=['multi','single-a','single-b'])
p.add_argument('--apply',action='store_true')
a=p.parse_args()
root=Path('/sys/devices/system/cpu')
def check(cond,msg):
    if not cond: sys.exit(msg)
check('AMD Ryzen 9 7950X ' in Path('/proc/cpuinfo').read_text(),'unexpected CPU')
check((root/'online').read_text().strip()=='0-31','expected 32 online CPUs')
check((root/'amd_pstate/status').read_text().strip()=='active','expected active amd-pstate')
mem=int(Path('/proc/meminfo').read_text().split()[1])/2**20
check(mem>=120,'expected 128 GiB installed')
policies=set()
for i in range(32):
    d=root/f'cpu{i}'
    for key,v in [('topology/thread_siblings_list',f'{i%16},{16+i%16}'),
                  ('cache/index3/shared_cpu_list',['0-7,16-23','8-15,24-31'][i%16//8]),
                  ('cpufreq/scaling_driver','amd-pstate-epp')]:
        check((d/key).read_text().strip()==v,f'{d/key} differs')
    policies.add((d/'cpufreq').resolve())
def read(d,k): return (d/k).read_text().strip()
target=4500000
for d in policies:
    check(int(read(d,'cpuinfo_min_freq'))<=target<=int(read(d,'cpuinfo_max_freq')),str(d))
    check('performance' in read(d,'scaling_available_governors').split(),str(d))
def setpolicy(d,gov,lo,hi):
    (d/'scaling_governor').write_text(gov)
    if int(read(d,'scaling_max_freq'))<int(lo):
        (d/'scaling_max_freq').write_text(hi)
    (d/'scaling_min_freq').write_text(lo)
    (d/'scaling_max_freq').write_text(hi)
keys=['scaling_governor','scaling_min_freq','scaling_max_freq']
before={d:[read(d,k) for k in keys] for d in policies}
desired=['performance',str(target),str(target)]
changed=[]
try:
    for d,old in before.items():
        if old!=desired and a.apply:
            check(os.geteuid()==0,'run --apply with sudo')
            changed.append(d)
            setpolicy(d,*desired)
    for d in policies:
        if [read(d,k) for k in keys]!=desired: raise RuntimeError(f'{d}: check governor and limits, use --apply')
except BaseException:
    for d in reversed(changed):
        try: setpolicy(d,*before[d])
        except OSError as e: print(e,file=sys.stderr)
    raise
print(json.dumps(dict(host=gethostname(),role=a.role,mem_GiB=round(mem,1),changed=len(changed),
                      policy=desired,cpu_order=list(range(8,16))+list(range(8)),
                      budget_GiB=96,slots=1 if a.role=='multi' else 4,
                      default_job_GiB=96 if a.role=='multi' else 24)))
