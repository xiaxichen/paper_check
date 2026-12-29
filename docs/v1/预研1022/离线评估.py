"""只读评估 1022 包内规则的重用成本。只产生合成文本，输出 JSON 到 stdout。
使用 1022 内置 Python，参数 -IB。无网络、无应用数据库、无用户材料。
"""
import json, sys, platform, statistics, time, gc, tracemalloc, sqlite3
from collections import defaultdict
from itertools import combinations
from server import __version__ as service
from server.ai import material_facts as existing

assert service=="1.0.0-rc.20"
def row(text, i=1):
    return {"text":text,"fields":[],"location":f"段落 {i}"}

def textpair(a,b,x="CL-101",y="CL-101"):
    left = [row("研究编号 "+x+"。"),row(a,2)]
    right = [row("研究编号 "+y+"。"),row(b,2)]
    result=existing.compare_rows(left,[dict(path="乙.docx",rows=right)])
    return {"A":left,"B":right,"result":result}

def facts(n, k, different):
    # Each manuscript describes k synthetic studies; all counts in a single
    # study use the same scope. Half the documents differ on every tenth fact.
    return [[row(f"研究编号 CL-{1000+j}。本研究共纳入{110+j+(int(different and i%2==1 and j%10==0)*10)}例受试者。",j+1)
             for j in range(k)] for i in range(n)]

def pairwise(group):
    items=[]
    for i,j in combinations(range(len(group)),2):
        matches=existing.compare_rows(group[i],[{"path":f"稿{j}.docx","rows":group[j]}])
        items.extend((h["sourceId"],i,j) for h in matches)
    return len(items),len({x[0] for x in items})

def one_read(group):
    # Benchmark control: group exact counts by study and scope, without any
    # product code change. Only valid for these unambiguous, integer inputs.
    data=defaultdict(lambda:defaultdict(list))
    for i,rows in enumerate(group):
        for f in existing._facts(rows):
            assert f.study and f.dimension=="count"
            data[f.study, f.key][f.amount].append((i,f.location))
    differences = [v for v in data.values() if len(v)>1]
    return sum(sum(len(a)*len(b) for a,b in combinations(v.values(),2))
               for v in differences),len(differences)

def series(fn, group, answer):
    assert fn(group)==answer
    samples=[]
    for _ in range(5):
        t=time.perf_counter()
        assert fn(group)==answer
        samples.append(round((time.perf_counter()-t)*1000,3))
    gc.collect()
    tracemalloc.start()
    try:
        assert fn(group)==answer
        peak=tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    return dict(ms=samples,medianMs=statistics.median(samples),peakPythonBytes=peak)

def run():
    p="本研究共纳入118例受试者。"
    q="本研究共纳入108例受试者。"
    checks=[
      ("同号不同值",textpair(p,q)),
      ("同号同值",textpair(p,p)),
      ("不同研究",textpair(p,q,y="CL-102")),
      ("不同阶段",textpair("第一阶段共纳入118例。","第二阶段共纳入108例。")),
      ("入组与分析集",textpair("本研究共入组118例。","PK分析集纳入108例。")),
      ("版本变化",textpair("V1"+p,"V2"+q)),
      ("版本变化，独立段落",None),
      ("截止日期变化",textpair("截至2025年3月1日，本研究共纳入118例受试者。","截至2025年1月1日，本研究共纳入108例受试者。")),
      ("不同队列",textpair("甲组共纳入118例。","乙组共纳入108例。")),
      ("同一队列",textpair("甲组共纳入118例。","甲组共纳入108例。")),
    ]
    l=[row("研究编号 CL-101。"),row("版本 V1。",2),row(p,3)]
    r=[row("研究编号 CL-101。"),row("版本 V2。",2),row(q,3)]
    checks[6]=(checks[6][0],{"A":l,"B":r,"result":existing.compare_rows(l,[{"path":"乙.docx","rows":r}])})
    bench=[]
    for n,k,dif in [(2,100,True),(3,100,True),(5,100,True),(10,100,True),
                    (10,100,False),(10,500,True)]:
        data=facts(n,k,dif)
        different=k//10 if dif else 0
        expected=(different*(n//2)*(n-n//2),different)
        a=series(pairwise,data,expected); b=series(one_read,data,expected)
        bench.append(dict(reports=n,rowsEach=k,mixed=dif,reportPairs=n*(n-1)//2,
            pairHits=expected[0],conflictGroups=different,existingPairwise=a,groupControl=b))
    sql_features={"sqlite":sqlite3.sqlite_version}
    with sqlite3.connect(":memory:") as con:
        try:
            con.execute("create virtual table corpus using fts5(txt,tokenize='trigram')")
            con.execute("insert into corpus values ('摘要记载实际入组人数')")
            sql_features.update(fts5Trigram=True,search={phrase:con.execute(
              "select count(*) from corpus where corpus match ?",(phrase,)).fetchone()[0] for phrase in ("入组","入组人","入组人数")})
        except sqlite3.Error as e:
            sql_features.update(fts5Trigram=False,detail=type(e).__name__)
    print(json.dumps(dict(product=service, build=1022, architecture=platform.machine(),
        python=platform.python_version(), data="synthetic", modelRequests=0, ruleProbes=dict(checks), benchmark=bench,sqlite=sql_features,
        scope="合成整数人数行。组内对照只分组和计数，原函数还生成意见。未测真实整稿解析、模型、导出、并发、跨版本准确率。"),
        ensure_ascii=False,indent=2))
if __name__=="__main__":run()
