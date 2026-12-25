#!/usr/bin/env python3
"""One foreground job per invocation. Busy slots return 75 for the controller to retry."""
import argparse,fcntl,os,sys,subprocess,resource
from pathlib import Path
p=argparse.ArgumentParser()
p.add_argument('role',choices=['multi','single-a','single-b'])
p.add_argument('threads',type=int,choices=[1,2,4,8,16])
p.add_argument('gib',type=int,choices=[12,24,32,40,48,64,96])
p.add_argument('cmd',nargs=argparse.REMAINDER)
a=p.parse_args()
if not a.cmd or (a.role!='multi' and a.threads!=1): p.error('command and valid thread count required')
subprocess.run([sys.executable,str(Path(__file__).with_name('profile.py')),a.role],check=True,stdout=subprocess.DEVNULL)
root=Path(os.getenv('XDG_CACHE_HOME',Path.home()/'.cache'))/'dxd-7950x-slots'
root.mkdir(parents=True,exist_ok=True,mode=0o700)
def reserve(pool,count):
    held=[]
    for i in pool:
        f=(root/str(i)).open('a')
        try: fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            f.close()
            continue
        os.set_inheritable(f.fileno(),True)
        held.append(f)
        if len(held)==count: return held
    sys.exit(75)
with (root/'dispatch').open('a') as guard:
    fcntl.flock(guard,fcntl.LOCK_EX)
    if int(Path('/proc/meminfo').read_text().split('MemAvailable:')[1].split()[0])<(a.gib+12)*2**20:
        sys.exit(75)
    multi=a.role=='multi'
    slots=reserve([8,1,12,5],4 if multi else 1)
    tokens=reserve([f'mem{i}' for i in range(24)],a.gib//4)
    cpus=(list(range(8,16))+list(range(8)))[:a.threads] if multi else [int(Path(slots[0].name).name)]
    os.sched_setaffinity(0,cpus)
    os.environ.update(OMP_NUM_THREADS=str(a.threads),OMP_DYNAMIC='FALSE',OPENBLAS_NUM_THREADS='1',MKL_NUM_THREADS='1',
                      OMP_PLACES=','.join('{%d}'%i for i in cpus),OMP_PROC_BIND='true')
    resource.setrlimit(resource.RLIMIT_AS,(a.gib<<30,a.gib<<30))
os.execvp(a.cmd[0],a.cmd)
