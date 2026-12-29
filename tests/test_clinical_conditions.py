"""Additional counterexamples for report-specific assumptions, scope and provenance."""
from collections import Counter
from pathlib import Path
import sys
import threading

from docx import Document
import pymupdf
import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"papercheck"))
from server.ai import build_units
from server.ai.ai10_ppk import identify_report_type
from server.ai.ai11_pbpk import _check_b02_version_params
from server.ai.ai12_guideline import GuidelineGapChecker,build_report_context
from server.ai.chapters import Assignment,ChapterReview
from server.ai.units import KIND_HEADING
from server.ocr import Observation
from server.ocr_figures import _monthly_scale
from server.orchestrator import Orchestrator
from server.snapshot import SnapshotService
from server.store import Store


def run(tmp_path,rows):
    word=Document()
    for part in rows:
        if isinstance(part,list):
            t=word.add_table(rows=len(part),cols=len(part[0]))
            t.style="Table Grid"
            for i,row in enumerate(part):
                for j,value in enumerate(row):
                    t.cell(i,j).text=value
        elif part.startswith("#"):
            word.add_heading(part[1:],1)
        else:
            word.add_paragraph(part)
    path=tmp_path/"review.docx"
    word.save(path)
    store=Store(tmp_path/"data")
    svc=SnapshotService(store)
    svc.create_project("scope")
    t,_=svc.create_review("scope","one",str(path.resolve()))
    result=Orchestrator(store).start_review("scope",t["taskId"])
    assert result["status"]=="completed"
    return result


def find(result,rule):
    return [r for r in result["findings"] if rule in r["ruleId"]]


@pytest.mark.parametrize("second,conflict", [("甲",True),("乙",False)])
def test_same_cohort_counts_in_abstract_and_appendix(tmp_path,second,conflict):
    t=run(tmp_path,["#摘要","本研究为群体药代动力学（PPK）分析。队列甲的最终分析集 135 人。",
                    "#附录 A",f"队列{second}的最终分析集 119 人。"])
    assert t["coverage"]["discipline"]["kind"]=="ppk"
    rows=[f for f in t["findings"] if "135" in f["reason"] and "119" in f["reason"]]
    assert len(rows)==int(conflict)
    if rows:
        assert rows[0]["severity"]=="Error" and "135" in rows[0]["source"]["excerpt"]


@pytest.mark.parametrize("desc,following,expected",[
    ("最终模型 CL = 6 L/h。","CL = 100 mL/min。",False),
    ("最终模型 CL = 6 L/h。","CL = 6 mL/min。",True),
    ("CL/F = 6 L/h。","F = 0.7。",False),
    ("模型 V1 中，CL = 6 L/h。","模型 V2 中，CL = 7 L/h。",False),
    ("成人队列 CL = 6 L/h。","儿童队列 CL = 7 L/h。",False),
    ("初始值 CL = 6 L/h。","最终值 CL = 7 L/h。",False),
    ("最终值 CL = 6 L/h。","最终值 CL = 7 L/h。",True),
    ("半衰期为 2 h。","半衰期为 120 min。",False),
    ("V = 2 L。","V = 2000 mL。",False),
    ("Cmax = 2.5 μg/mL。","Cmax = 2500 ng/mL。",False),
    ("Cmax = 2.5 µg/mL。","Cmax = 4500 ng/mL。",True),
    ("Cmax = 1.67 ng/mL。","Cmax = 1.7 ng/mL（按一位小数显示）。",False),
    ("Cmax = 1.67 ng/mL。","Cmax = 1.9 ng/mL（按一位小数显示）。",True),
    ("AUC = 1 mg·h/L。","AUC = 1000 ng·h/mL。",False),
])
def test_parameter_dimensions_and_scope(desc,following,expected):
    doc=build_units([{"text":desc},{"text":following,"page":2}])
    found=_check_b02_version_params(doc,[0])
    assert len(found)==int(expected)
    if found:
        assert found[0]["severity"]=="Error" and found[0]["related"][0]["page"]==2


@pytest.mark.parametrize("hint,area,agency",[
    ("申报地区未注明。","CN","CDE"),
    ("申报地区为中国。","CN","CDE"),
    ("拟向 EMA 申报。","EU","EMA"),
    ("本次不向 FDA 申报。申报地区为欧盟。","EU","EMA"),
    ("向美国 FDA 提交注册申请。","US","FDA"),
    ("本项目在美国注册。","US","FDA"),
])
def test_region_selection_and_reference_limits(tmp_path,hint,area,agency):
    t=run(tmp_path,["#PBPK 报告",hint,"研究开始于 2027 年 6 月 9 日。","关键参数均通过拟合估计。"])
    f,=find(t,"GAP-PARAM-SOURCE")
    refs=f["references"]
    assert agency in refs[0]["organization"]
    assert f["severity"]=="Warning" and f["minTier"]=="standard"
    if area!="CN":
        assert [r["organization"] for r in refs]==[agency]
    else:
        assert "ICH" in [r["organization"] for r in refs]
    assert all(r["version"] and r["section"] for r in refs)


def test_reference_section_cannot_change_region_or_effective_date():
    doc=build_units([{"text":"研究开始于 2027 年 6 月。"},
                     {"text":"参考文献","kind":KIND_HEADING},{"text":"申报地区为美国。研究开始于 2028 年 1 月 1 日。","section":"参考文献"}])
    ctx=build_report_context(doc)
    assert ctx.region=="CN" and not ctx.region_explicit
    assert ctx.study_start=="2027-06"


@pytest.mark.parametrize("text",["The observations comprise 3 groups.","本次模型进行了气温情景模拟。","模型采用 bootstrap 抽样。"])
def test_nonspecific_statistical_terms_are_not_a_discipline(text):
    assert identify_report_type(build_units([{"text":text}])).report_types==["general"]


@pytest.mark.parametrize("count,use,expected",[("0","参与拟合",False),("83","未参与拟合",False),
                                              ("83","原始数据",False),("83","最终参与拟合",True)])
def test_blq_contradiction_requires_positive_use(tmp_path,count,use,expected):
    t=run(tmp_path,["#群体药代动力学报告","#方法","最终分析全部排除低于定量下限（BLQ）的记录。",
                    "#结果","记录见表 1。","表 1 观测记录用途",
                    [["记录类型","条数","用途"],["BLQ",count,use]]])
    assert len(find(t,"P02-BLQ-CONFLICT"))==int(expected)


@pytest.mark.parametrize("body,expected",[("术语 BLQ 表示低于定量下限。",False),("BLQ 0 条。",False),
    ("全程未出现低于定量下限的观测。",False),("BLQ 39 条，尚未明确是否排除。",True),
    ("BLQ 39 条，均采用 LLOQ/2 替代。",False),("BLQ 共 39 条。",True)])
def test_blq_observed_and_explained(body,expected):
    doc=build_units([{"text":body}])
    findings=GuidelineGapChecker(report_types=("ppk",)).check(doc).findings
    assert len([f for f in findings if "BLQ-HANDLING" in f["ruleId"]])==int(expected)


@pytest.mark.parametrize("n,percentage,expected",[("96","10.0%",True),("96","12.5%",False),("120","10.0%",False)])
def test_explicit_people_and_denominator_in_table(tmp_path,n,percentage,expected):
    t=run(tmp_path,["#临床试验报告","各事件详见表 1。","表 1 同一分析集不良事件",
                    [["事件类别","分母（人）","发生人数（人）","发生率"],["事件甲",n,"12",percentage]]])
    hits=find(t,"C02-EVENT-RATE")
    assert len(hits)==int(expected)
    if expected:
        assert hits[0]["source"]["col"]==3 and [e["col"] for e in hits[0]["related"]]==[2,1]
        assert "12.5%" in hits[0]["reason"]


@pytest.mark.parametrize("claim,caption,expected",[
    ("所有队列的 Cmax 均升高。","各队列 Cmax",True),
    ("合并人群的 Cmax 均值升高。","各队列 Cmax",False),
    ("低剂量组所有队列的 Cmax 均升高。","高剂量组各队列 Cmax",False),
    ("稳态给药时所有队列的 Cmax 均升高。","单次给药时各队列 Cmax",False),
    ("除乙队列外，其余所有队列的 Cmax 均升高。","各队列 Cmax",False),
])
def test_per_cohort_counterexample_requires_matching_scope(tmp_path,claim,caption,expected):
    t=run(tmp_path,["#临床试验报告","#结论",claim,"#结果","数据详见表 1。",f"表 1 {caption}（ng/mL）",
                    [["队列","给药前","给药后"],["甲","11","21"],["乙","15","12"]]])
    assert len(find(t,"C04-COHORT-TREND"))==int(expected)


def test_chart_axis_order_is_proved_independently_of_the_caption():
    box=pymupdf.Rect(10,10,110,110)
    vertical=[Observation(str(k),pymupdf.Rect(2,y,8,y+4),1) for k,y in zip([30,20,10],[10,58,106])]
    horizontal=[Observation(f"{i+1}月",pymupdf.Rect(x,111,x+4,118),1) for i,x in enumerate([11,58,105])]
    assert _monthly_scale(horizontal+vertical,box)["months"]==[1,2,3]
    assert not _monthly_scale(horizontal[1:]+vertical,box)
    vertical[0].text="0"
    assert not _monthly_scale(horizontal+vertical,box)


def test_pause_preserves_failure_cost_and_limits_retries(tmp_path,monkeypatch):
    monkeypatch.setenv("PAPERCHECK_PARALLELISM","1")
    task={"projectId":"a","taskId":"r","documentVersion":"v","coverage":{}}
    pause=threading.Event()
    jobs=[Assignment(i,i,i,"x",str(i)) for i in (1,2,3)]
    visits=Counter()
    def worker(job):
        visits[job.number]+=1
        if job.number==2:
            if visits[job.number]==1:
                pause.set()
            raise TimeoutError()
        return {"findings":[]}
    from server.ai.chapters import ReviewPaused
    with pytest.raises(ReviewPaused):
        ChapterReview(task,tmp_path,lambda *_:None,pause.is_set).execute("semantic",jobs,worker,5)
    results=ChapterReview(task,tmp_path,lambda *_:None).execute("semantic",jobs,worker,5)
    assert visits=={1:1,2:3,3:1}
    assert sum(r["calls"] for r in results)==5
    assert task["coverage"]["chapterReview"]["semantic"]["attempts"]==5
    assert task["coverage"]["chapterReview"]["semantic"]["reused"]==1


def test_duplicate_scenario_claims_across_two_reviewers_are_one_row(tmp_path):
    draft=run(tmp_path,["#PBPK 评价报告","#摘要","场景 S3 通过验收。","#结果","分析情况见表 1。",
                        "表 1 各场景执行信息",[["场景","执行情况"],["S3","未执行"]]])
    hits=[r for r in draft["findings"] if "B01-SCENARIO" in r["ruleId"]]
    assert len(hits)==1 and hits[0]["severity"]=="Error"
    assert "S3" in hits[0]["reason"] and "未执行" in hits[0]["related"][0]["excerpt"]


def test_equal_numbers_in_separate_cohorts_do_not_merge(tmp_path):
    draft=run(tmp_path,["#PPK 评价报告","#摘要","队列甲的最终分析集 135 人。","队列乙的最终分析集 135 人。",
                        "#附录","队列甲的最终分析集 119 人。","队列乙的最终分析集 119 人。"])
    hits=find(draft,"CROSS-VALUE")
    assert len(hits)==2
    for row in hits:
        label=row["source"]["excerpt"][:3]
        assert all(link["excerpt"].startswith(label) for link in row["related"])
        assert len(row["related"])==1


def test_nonregistration_report_does_not_assert_registration_use(tmp_path):
    draft=run(tmp_path,["#PBPK 评价报告","项目仅用于内部方法探索，未计划用于支持药物注册申请。","关键参数通过拟合获得最终值。"])
    assert all("注册支持用途=是" not in s for s in draft["coverage"]["directions"]["AI12"]["notes"])
    for note in draft["findings"]:
        assert all("第 59 号" not in r["version"] for r in note.get("references",[]))


@pytest.mark.parametrize("headings,expected",[
    (["1. 研究目的","2. 方法","2.1 受试者与样本","2.2 数据分析集","2.3 模型方法",
      "2.4 PBPK 方法","3. 结果","3.1 人口学与数据构成","3.2 PPK 模型","3.3 PBPK 验证","4. 结论"],[]),
    (["2.1 研究概述","2.1.1 对象","2.1.2 方法","2.2 结果","3.1 结论"],[]),
    (["2.1 人口学数据","2.2 研究方法","2.2 采样安排","2.4 结论"],["编号重复","编号缺项"]),
    (["2.9 研究方法","2.10 结果","2.11 结论"],[]),
    (["2．1 研究方法","2．2 研究方法","2.3 研究结果"],[]),
    (["01 方法","02 观察结果","04 总结"],["编号缺项"]),
    (["01 方法","02 观察结果","04 总结","附录 A","01 方法","02 结果"],["编号缺项"]),
])
def test_heading_numbers_are_compared_only_between_siblings(tmp_path,headings,expected):
    t=run(tmp_path,["#"+title for title in headings]+["本报告为编号合成稿。"])
    hits=find(t,"AI03-HEADING-")
    assert [r["category"] for r in hits]==expected
    if "编号重复" in expected:
        assert "2.2" in hits[0]["reason"] and "2.3" in hits[1]["reason"]
