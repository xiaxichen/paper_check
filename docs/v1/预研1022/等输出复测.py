"""开发前对照。只用合成行，比较逐对解析与单次提取。两路输出同一份全量证据表。
用 1022 包内 Python -IB 执行，输出为 JSON，未修改任何产品文件。
"""
from collections import defaultdict
from itertools import combinations
import gc, itertools, json, time, statistics, tracemalloc, platform
from server import __version__
from server.ai.material_facts import _facts
assert __version__=="1.0.0-rc.20"

def inputs(n,k):
    return [[{"location":f"第 {j+1} 段","fields":[],
              "text":f"研究编号 CL-{1000+j}。本研究共纳入{110+j+(10 if i%2 and j%10==0 else 0)}例受试者。"}
             for j in range(k)] for i in range(n)]

def factmap(i,rows):
    values={}
    for fact in _facts(rows):
        key=(fact.study, fact.key)
        assert key not in values and fact.dimension=="count" and fact.study
        values[key]=(int(fact.amount),i,fact.location)
    assert len(values)==len(rows)
    return values

def normalize(rows):
    return sorted([(key,sorted(group)) for key,group in rows.items() if len({v[0] for v in group})>1])

def repeated(group):
    issues=defaultdict(set)
    for i,j in combinations(range(len(group)),2):
        a,b=factmap(i,group[i]),factmap(j,group[j])
        for key in a.keys() & b.keys():
            if a[key][0]!=b[key][0]:
                issues[key].update([a[key],b[key]])
    return normalize(issues)

def one_pass(group):
    issues=defaultdict(set)
    for i,rows in enumerate(group):
        for key,entry in factmap(i,rows).items():
            issues[key].add(entry)
    return normalize(issues)

def measure(fn, group, gold):
    assert fn(group)==gold
    ms=[]
    for _ in range(5):
        t=time.perf_counter()
        actual=fn(group)
        ms.append(round((time.perf_counter()-t)*1000,3))
        assert actual==gold
    gc.collect()
    tracemalloc.start()
    try:
        assert fn(group)==gold
        peak=tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    return dict(medianMs=statistics.median(ms),samplesMs=ms,peakPythonBytes=peak)

checks=[]
for n,k in [(2,100),(3,100),(5,100),(10,100),(10,500)]:
    group=inputs(n,k)
    gold=sorted([((f"CL-{1000+j}",("入组人数",(),"count")),
                  sorted([(110+j+10*(i%2),i,f"第 {j+1} 段") for i in range(n)])) for j in range(0,k,10)])
    left=measure(repeated,group,gold)
    right=measure(one_pass,group,gold)
    checks.append(dict(reports=n,rowsEach=k,issues=len(gold),evidencePositions=sum(len(x[1]) for x in gold),
       equalToExpected=True,perPair=left,oneRead=right))
print(json.dumps(dict(build="1022",python=platform.python_version(),machine=platform.machine(),
    checks=checks,modelRequests=0,note="人工构造无歧义、同口径整数。两种方案均输出按研究聚合的问题与证据位置，逐值逐坐标核对。仅测内存中的抽取与匹配。"),
    indent=2,ensure_ascii=False))
