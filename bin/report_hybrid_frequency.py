"""Reconcile full counts from solver logs and compute active-cycle weighted frequencies."""
import csv,json,math,re,sys
from collections import defaultdict,Counter
from pathlib import Path
from functools import lru_cache
from hybrid_frequency import names,order
out=Path(sys.argv[1])
logs=out/'logs' if (out/'logs').is_dir() else out
tsc=float((out/'tsc_mhz.txt').read_text()) if (out/'tsc_mhz.txt').exists() else 4492
def read(name):
    with (out/name).open() as f: return list(csv.DictReader(f))
def save(name,rows):
    if rows:
        with (out/name).open('w') as f:
            w=csv.DictWriter(f,fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
def mhz(data):
    ref=sum(int(r['ref']) for r in data)
    return tsc*sum(int(r['delivered']) for r in data)/ref if ref else None
def busy(data):
    return [r for r in data if float(r['busy_pct'])>=90 and int(r['ns'])>=50000000]
def counts(row):
    path=logs/(row['key']+'.log')
    if not path.is_file(): return None
    text=path.read_text(errors='replace')
    if re.findall(r'^Time: (\S+) s$',text,re.M)!=[row['time_s']]: return None
    sol=re.findall(r'^Solutions: (\d+)\s*$',text,re.M)
    if row['exit']=='0' and row['time_s'] and sol==[row['solutions']]: return sol[0]
@lru_cache(None)
def formula(name):
    if name.startswith('doublefact-'): return math.prod(range(int(name.split('-')[1]),0,-2))
    if name.startswith('bell-'):
        b=[1]
        for i in range(int(name.split('-')[1])):
            b.append(sum(math.comb(i,k)*x for k,x in enumerate(b)))
        return b[-1]
    if name.startswith('dominoes_'):
        # Row-major profile DP, bit 0 marks the next cell already filled.
        h,w=map(int,name.split('_')[1].split('x'))
        states={0:1}
        for i in range(h*w):
            new=defaultdict(int)
            for mask,v in states.items():
                if mask&1: new[mask>>1]+=v
                else:
                    if i%w<w-1 and not mask&2: new[(mask>>1)|1]+=v
                    if i+w<h*w: new[(mask>>1)|(1<<(w-1))]+=v
            states=new
        return states.get(0,0)
samples=defaultdict(list)
for r in read('samples.csv'): samples[r['key']].append(r)
runs=read('runs.csv')
refs={r['instance']:counts(r) for r in runs if r['solver']=='dxd'}
comparison=out/'comparison.json'
pair_only=comparison.exists() and json.loads(comparison.read_text()).get('hybrid_pair',False)
threads=(8,16) if pair_only else (1,2,4,8,16)
configs=[] if pair_only else [('dxd',16)]
configs.extend(('hybrid',n) for n in threads)
if pair_only:
    refs={r['instance']:r['solutions'] for r in read('reference.csv')}
    if len(refs)!=25: raise ValueError('Expected 25 reference counts')
    names=list(refs)
independent={x['instance']:int(x['solutions']) for x in read('independent.csv')} if (out/'independent.csv').exists() else {}
# Audit new runs strictly. Older flat directories have known recorder status errors.
if logs != out:
    by_key=defaultdict(list)
    for row in runs: by_key[row['key']].append(row)
    checks=[]
    for name in names:
        other=independent.get(name,formula(name))
        for solver,n in configs:
            key=f'{name}-{solver}-{n}'
            rows=by_key.pop(key,[])
            path=logs/(key+'.log')
            errors=[]
            if len(rows)!=1: errors.append(f'rows={len(rows)}')
            if not path.is_file(): errors.append('missing_log')
            if not errors:
                row=rows[0]
                text=path.read_text(errors='replace')
                if (row['instance'],row['solver'],row['threads'])!=(name,solver,str(n)):
                    errors.append('identity')
                if f'Instance: {name}' not in text.splitlines(): errors.append('instance')
                if row['status']!='ok' or row['exit']!='0': errors.append('status')
                if re.findall(r'^Time: (\S+) s$',text,re.M)!=[row['time_s']]: errors.append('time_s')
                if re.findall(r'^Solutions: (\d+)$',text,re.M)!=[row['solutions']]: errors.append('solutions')
                if other is None:
                    if not pair_only: errors.append('independent')
                elif row['solutions']!=str(other): errors.append('independent')
                if solver=='hybrid' and row['reference']!=refs.get(name): errors.append('reference')
                if pair_only and row['solutions']!=refs[name]: errors.append('solutions_vs_reference')
            checks.append(dict(key=key,check=','.join(errors) or 'ok'))
    checks.extend(dict(key=k,check='unexpected') for k in by_key)
    save('runs_check.csv',checks)
    bad=[c for c in checks if c['check']!='ok']
    print(f"runs.csv: {len(checks)-len(bad)}/{len(checks)} OK")
    if bad:
        for c in bad: print('REVIEW',c['key'],c['check'])
        if json.loads((out/'current.json').read_text()).get('finished'): sys.exit(1)
results=[]
groups=defaultdict(list)
for r in runs:
    if r['solver']!='hybrid': continue
    k=r['key']
    n=int(r['threads'])
    a=samples[k]
    ref=refs.get(r['instance'])
    other=independent.get(r['instance'],formula(r['instance']))
    text=(logs/(k+'.log')).read_text()
    pins=sorted((int(x),int(y)) for x,y in re.findall(r'Pinned (\d+) (\d+)',text))
    valid=pins==list(enumerate(order[:n])) and 'Hybrid Engine: runtime' in text
    ok=bool(ref and counts(r)==ref and (other is None or str(other)==ref))
    if set(int(x['cpu']) for x in a)!=set(order[:n]): raise ValueError(k)
    groups[n].extend(a)
    f=mhz(a)
    results.append(dict(instance=r['instance'],category=r['category'],threads=n,correct=ok,
                        affinity=valid,time_s=r['time_s'],MHz=f,delta_pct=(f-4500)/45 if f else None,
                        busy_MHz=mhz(busy(a)),busy_samples=len(busy(a)),solutions=r['solutions'],
                        DXD=ref,independent=other))
save('verified.csv',results)
summary=[]
for n,a in sorted(groups.items()):
    g=[x for x in results if x['threads']==n]
    f=mhz(a)
    b=busy(a)
    fs=sorted(abs(float(x['MHz'])-4500) for x in b)
    summary.append(dict(threads=n,runs=len(g),correct=sum(x['correct'] for x in g),
        pinned=sum(x['affinity'] for x in g),MHz=round(f,4),delta_pct=round((f-4500)/45,5),
        min_run_MHz=round(min(x['MHz'] for x in g),3),max_run_MHz=round(max(x['MHz'] for x in g),3),
        busy_samples=len(b),busy_MHz=round(mhz(b),4) if b else '',
        p95_busy_abs_MHz=round(fs[math.ceil(.95*len(b))-1],3) if b else '',
        covered_runs=sum(bool(x['busy_samples']) for x in g)))
save('summary.csv',summary)
pairs=[]
for name in names:
    freqs={r['threads']:r['MHz'] for r in results if r['instance']==name}
    if pair_only and len(freqs)==2:
        times={r['threads']:float(r['time_s']) for r in results if r['instance']==name}
        if min(times.values())<=0: raise ValueError(f'Invalid timing for {name}')
        pairs.append(dict(instance=name,T8_s=times[8],T16_s=times[16],
                          speedup_16_vs_8=times[8]/times[16],
                          faster='16T' if times[16]<times[8] else '8T' if times[8]<times[16] else 'tie',
                          T8_MHz=freqs[8],T16_MHz=freqs[16]))
    elif len(freqs)==5:
        pairs.append(dict(instance=name,**{f'T{n}_MHz':round(freqs[n],4) for n in sorted(freqs)},
                          gap_1_8_MHz=round(abs(freqs[1]-freqs[8]),4),
                          gap_1_16_MHz=round(abs(freqs[1]-freqs[16]),4),
                          range_pct=round((max(freqs.values())-min(freqs.values()))/45,5)))
save('paired.csv',pairs)
expected={(i,n) for i in names for n in threads}
actual=Counter((r['instance'],r['threads']) for r in results)
status=dict(total=len(expected),completed=len(results),passed=sum(r['correct'] and r['affinity'] for r in results),
            matrix_complete=actual==Counter(expected),current=json.loads((out/'current.json').read_text()))
(out/'progress.json').write_text(json.dumps(status,indent=2))
print(status)
if summary: print((out/'summary.csv').read_text())
for r in results:
    if not r['correct'] or not r['affinity']: print('REVIEW',r['instance'],r['threads'])

if status['current'].get('finished') and (not status['matrix_complete'] or status['passed']!=len(expected)):
    sys.exit(1)
if pair_only and pairs:
    wins=Counter(p['faster'] for p in pairs)
    ratio=sum(p['T8_s'] for p in pairs)/sum(p['T16_s'] for p in pairs)
    print(f"16T wins {wins['16T']}, 8T wins {wins['8T']}, ties {wins['tie']}, total T8/T16 = {ratio:.4f}x")
