"""Serial Hybrid validation. Build first with bash bin/build_freq_probe.sh."""
import argparse, csv, os, re, subprocess, sys, time, resource, json, hashlib
from pathlib import Path
from datetime import datetime
ROOT=Path(__file__).resolve().parents[1]
os.chdir(ROOT)
TSC=float(os.environ.get('TSC_MHZ','4492'))
if not 4000<TSC<5000: raise ValueError('Check TSC_MHZ calibration')
RATIO='0.0015'
PAIR_REFERENCE=Path('deploy/7950x/freq_hybrid_20261225_120320/reference.csv')
solver=Path('build/freq_probe/bin/main')
names="""dominoes_10x10 dominoes_10x12 dominoes_12x12 dominoes_8x10 dominoes_8x8
bell-11 bell-12 doublefact-19 doublefact-21 doublefact-23
sppnw20 sppnw21 sppnw22 sppnw23 sppnw24
AsnetAm AttMpls Bellcanada Bellsouth BeyondTheNetwork
grafo9497.85 grafo11367.92 grafo6654.87 grafo8543.87 grafo9346.91""".split()
manifest={r['instance']:r for r in csv.DictReader(open('data/benchmarks/benchmark_manifest.csv'))}
order=list(range(8,16))+list(range(8))
base=Path('/sys/devices/system/cpu')
def verify():
    for i in range(32):
        d=base/f'cpu{i}'
        for k,v in [('scaling_min_freq','4500000'),('scaling_max_freq','4500000'),('scaling_governor','performance')]:
            if (d/'cpufreq'/k).read_text().strip()!=v: raise RuntimeError((i,k))
        if (d/'topology/thread_siblings_list').read_text().strip()!=f'{i%16},{16+i%16}': raise RuntimeError(i)
        if (d/'cache/index3/shared_cpu_list').read_text().strip()!=['0-7,16-23','8-15,24-31'][i%16//8]: raise RuntimeError(i)
def snap(cpus):
    values={}
    for c in cpus:
        a,b=(base/f'cpu{c}/acpi_cppc/feedback_ctrs').read_text().split()
        values[c]=(time.monotonic_ns(),int(a[4:]),int(b[4:]))
    return values
def limit():
    resource.setrlimit(resource.RLIMIT_AS,(96<<30,96<<30))
CC_FIELDS = {
    'dxd': ('conn_queries', 'vertex_sum', 'edge_sum', 'cc_computation_cpu_s'),
    'ddxd': ('conn_queries', 'ed_sum', 'vd_sum', 'er_sum', 'cc_computation_cpu_s'),
    'hybrid': ('conn_queries', 'dyn_selections', 'dyn_vertex_sum', 'dyn_edge_sum',
               'ed_sum', 'vd_sum', 'er_sum', 'bfs_selections', 'bfs_queries',
               'bfs_vertex_sum', 'bfs_edge_sum', 'cc_computation_cpu_s'),
}
CC_COLUMNS = ['cc_stats_complete', *dict.fromkeys(
    field for fields in CC_FIELDS.values() for field in fields)]

def run(name,n,algo,expected):
    verify()
    cpus=order[:n]
    key=f'{name}-{algo}-{n}'
    cmd=['taskset','-c',','.join(map(str,cpus)),str(solver),'-i',manifest[name]['path'],'-a',algo,'--hybrid-engine','runtime','--skip-dnnf-size','-t',str(n),'--time-limit','1500','--memory-limit-mib','98304']
    env=dict(os.environ,OMP_NUM_THREADS=str(n),OMP_PROC_BIND='false')
    if args.compare_from:
        cmd.extend(['--threshold-ratio',RATIO])
        if args.hybrid_pair:
            env['DXD_HYBRID_NODE_POOL']='1'
        if algo=='ddxd':
            env.update(OMP_DYNAMIC='FALSE',OMP_PROC_BIND='true',
                       OMP_PLACES=','.join('{%d}'%c for c in cpus))
    if args.cc_stats:
        cmd.append('--enable-cc-stats')
    log=out/'logs'/(key+'.log')
    print(datetime.now(),key,flush=True)
    (out/'current.json').write_text(json.dumps(dict(key=key,cmd=cmd,started=datetime.now().isoformat())))
    with log.open('w') as f:
        prev=snap(cpus)
        start=time.monotonic()
        watchdog_timeout = False
        with subprocess.Popen(cmd,env=env,stdout=f,stderr=subprocess.STDOUT,preexec_fn=limit) as p:
            while True:
                try: p.wait(timeout=.5)
                except subprocess.TimeoutExpired:
                    if time.monotonic()-start>1530:
                        watchdog_timeout = True
                        p.kill()
                        p.wait()
                now=snap(cpus)
                for c in cpus:
                    ns,ref,deliv=[x-y for x,y in zip(now[c],prev[c])]
                    samples.writerow([key,c,ns,ref,deliv,100*ref/(TSC*ns/1000),TSC*deliv/ref if ref else ''])
                prev=now
                if p.returncode is not None: break
        wall=time.monotonic()-start
    sf.flush()
    text=log.read_text(errors='replace')
    pins=sorted((int(a),int(b)) for a,b in re.findall(r'Pinned (\d+) (\d+)',text))
    count=re.findall(r'^(?:(?:Hybrid )?Exact )?Solutions: (\d+)\s*$',text,re.M)
    secs=re.findall(r'^Time: ([\d.eE+-]+) s',text,re.M)
    value=count[0] if len(count)==1 else ''
    status='ok'
    if 'Time bound broken' in text or watchdog_timeout: status='timeout'
    elif p.returncode or not value or len(secs)!=1: status='failed'
    elif (algo=='hybrid' or (algo=='dxd' and pins)) and pins!=list(enumerate(cpus)): status='pin_error'
    elif algo=='hybrid' and not expected: status='no_reference'
    elif expected and value!=expected: status='mismatch'
    metrics = {}
    if args.cc_stats:
        metrics = dict(re.findall(r'^CC Stats ([a-z_]+): ([\d.eE+-]+)$', text, re.M))
        complete = re.search(r'^CC Stats Complete: ([01])$', text, re.M)
        if complete:
            metrics['cc_stats_complete'] = complete[1]
        if status == 'ok' and (metrics.get('cc_stats_complete') != '1' or
                               not all(field in metrics for field in CC_FIELDS[algo])):
            status = 'missing_stats'
    row = [key,manifest[name]['category'],name,algo,n,status,p.returncode,wall,
           secs[0] if secs else '',value,expected]
    if args.cc_stats:
        row.extend(metrics.get(column, '') for column in CC_COLUMNS)
    writer.writerow(row)
    rf.flush()
    print(status,round(wall,3),flush=True)
    verify()
    return value if status=='ok' else ''
if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out',type=Path,help='New output directory relative to Algorithm_DXD or absolute')
    parser.add_argument('--compare-from',type=Path,metavar='RUNS_CSV',
                        help='Run DXD, DynDXD and runtime HybridDXD serially')
    parser.add_argument('--hybrid-pair',action='store_true',
                        help='Only runtime Hybrid 8T and 16T on the 25 cases from 20261225_120320')
    parser.add_argument('--plan',action='store_true',help='Validate comparison inputs only')
    parser.add_argument('--smoke',action='store_true',help='Compare only dominoes_8x8')
    parser.add_argument('--cc-stats', action='store_true',
                        help='Compare the three solvers at one thread with CC statistics')
    args=parser.parse_args()
    if args.hybrid_pair:
        if args.compare_from or args.cc_stats or args.smoke:
            parser.error('--hybrid-pair uses a fixed reference and thread matrix')
        args.compare_from=PAIR_REFERENCE
    if (args.plan or args.smoke or args.cc_stats) and not args.compare_from:
        parser.error('--plan, --smoke and --cc-stats require --compare-from')
    if args.compare_from:
        references={}
        with args.compare_from.open(newline='') as source:
            for row in csv.DictReader(source):
                name=row['instance']
                if row['status']!='ok' or not row['solutions'].isdigit():
                    raise ValueError(f'Invalid reference for {name}')
                if references.setdefault(name,row['solutions'])!=row['solutions']:
                    raise ValueError(f'Conflicting references for {name}')
                if manifest[name]['category']!=row['category']:
                    raise ValueError(f'Category mismatch for {name}')
        if not references:
            parser.error('Empty comparison input')
        names=['dominoes_8x8'] if args.smoke else list(references)
        if args.hybrid_pair:
            if len(names)!=25:
                parser.error('Expected 25 Hybrid pair references')
            threads=(8,16)
            jobs=[(name,n,'hybrid',references[name]) for name in names for n in threads]
            prefix='hybrid_pool_only'
        else:
            threads = (1,) if args.cc_stats else (16,8,2,1)
            jobs=[(name,n,algo,references[name]) for algo in ('dxd','ddxd','hybrid')
                  for n in threads for name in names]
            prefix='smoke_threshold' if args.smoke else 'compare_threshold'
            if args.cc_stats:
                prefix = 'cc_stats_smoke' if args.smoke else 'cc_stats_t1'
        hashes=args.compare_from.with_name('inputs.sha256')
        original={path:digest for digest,path in
                  (line.split('  ',1) for line in hashes.read_text().splitlines())}
        for name in names:
            path=manifest[name]['path']
            if hashlib.sha256(Path(path).read_bytes()).hexdigest()!=original[path]:
                raise ValueError(f'Input changed: {path}')
        print(f'{len(names)} cases, {len(jobs)} serial runs, ratio={RATIO}')
        if args.plan:
            verify()
            if not os.access(solver,os.X_OK): raise FileNotFoundError(solver)
            raise SystemExit(0)
    else:
        prefix='freq_hybrid'
    verify()
    for name in names:
        if not Path(manifest[name]['path']).is_file(): raise FileNotFoundError(name)
    out=args.out or Path('results')/datetime.now().strftime(prefix+'_%Y%m%d_%H%M%S')
    out.mkdir(parents=True)
    (out/'logs').mkdir()
    print(out,flush=True)
    if args.compare_from:
        if args.hybrid_pair:
            (out/'reference.csv').write_bytes(args.compare_from.read_bytes())
        (out/'comparison.json').write_text(json.dumps(dict(
            source=str(args.compare_from),threshold_ratio=RATIO,
            algorithms=['hybrid --hybrid-engine runtime'] if args.hybrid_pair else
                       ['dxd','ddxd','hybrid --hybrid-engine runtime'],
            dyndxd_backend=None if args.hybrid_pair else 'incidence',
            hybrid_pair=args.hybrid_pair,
            threads=threads,cc_stats=args.cc_stats,total=len(jobs)),indent=2))
    (out/'tsc_mhz.txt').write_text(str(TSC))
    (out/'inputs.sha256').write_text(''.join(hashlib.sha256(Path(manifest[name]['path']).read_bytes()).hexdigest()+'  '+manifest[name]['path']+'\n' for name in names))
    (out/'binary.sha256').write_text(hashlib.sha256(solver.read_bytes()).hexdigest())
    with (out/'samples.csv').open('w') as sf,(out/'runs.csv').open('w') as rf:
        samples=csv.writer(sf)
        samples.writerow('key cpu ns ref delivered busy_pct MHz'.split())
        writer=csv.writer(rf)
        columns = 'key category instance solver threads status exit wall_s time_s solutions reference'.split()
        writer.writerow(columns + (CC_COLUMNS if args.cc_stats else []))
        completed=passed=0
        if args.compare_from:
            total=len(jobs)
            for name,n,algo,expected in jobs:
                passed+=bool(run(name,n,algo,expected))
                completed+=1
                tmp=out/'progress.tmp'
                tmp.write_text(json.dumps(dict(total=total,completed=completed,passed=passed)))
                tmp.replace(out/'progress.json')
        else:
            for name in names:
                expected=run(name,16,'dxd','')
                for n in (1,2,4,8,16):
                    passed+=bool(run(name,n,'hybrid',expected))
                    completed+=1
                    tmp=out/'progress.tmp'
                    tmp.write_text(json.dumps(dict(total=len(names)*5,completed=completed,passed=passed)))
                    tmp.replace(out/'progress.json')
    (out/'current.json').write_text('{"finished":true}')

    if args.compare_from:
        print(f'{passed}/{total} verified in {out}')
        if args.hybrid_pair:
            subprocess.run([sys.executable,'bin/report_hybrid_frequency.py',str(out)],check=True)
        raise SystemExit(int(passed!=total))
    subprocess.run(['python3','bin/check_small_counts.py',str(out)],check=True)
    subprocess.run(['python3','bin/report_hybrid_frequency.py',str(out)],check=True)
