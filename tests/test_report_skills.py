"""Adversarial and positive fixtures for the document-side review skills."""
from __future__ import annotations
from pathlib import Path
import sys
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"papercheck"))
from server.ai import aggregate_review,build_units,review_plain_text,validate_candidate,ParsedTable
from server.ai.proof_audit import check_proof_audit
from server.ai.report_audit import check_report_audit
from server.ai.cohort_audit import check_cohort_audit

def doc(*items):
    return build_units([{"text":s} if isinstance(s,str) else s for s in items])

def table(header,*rows,label="表 3 第8周应答情况",printed="3"):
    t=ParsedTable(label,1,"caption",header,list(rows),1,printed_label=printed)
    for i,row in enumerate([header,*rows]):
        for j,cell in enumerate(row):
            t.cell_ids[i,j]=f"cell-{i}-{j}"
    return t

def valid(data,report,*tables):
    text={u.unit_id:u.text for u in data.units}
    for t in tables:
        for row_index,row in enumerate([t.header,*t.rows]):
            for col_index,val in enumerate(row):
                text[t.cell_ids[row_index,col_index]]=val
    for item in report.findings:
        assert validate_candidate(item)==[]
        for s in [item["source"],*item["related"]]:
            assert s["excerpt"] and s["excerpt"] in text[s["unitId"]]
    return report.findings

@pytest.mark.parametrize("source,rule,tier",[
    ("详见错误！未找到引用源。","FIELD","relaxed"),
    ("详见错误! 未定义书签。","FIELD","relaxed"),
    ("详见错误！ 找不到引用源。","FIELD","relaxed"),
    ("See Error! Reference source not found.","FIELD","relaxed"),
    ("See Error! Bookmark not defined.","FIELD","relaxed"),
    ("试验编号为【待补充】。","PLACEHOLDER","standard"),
    ("报告日期：TBD。","PLACEHOLDER","standard"),
    ("组间差异见 [请插入表格]。","PLACEHOLDER","standard"),
    ("研究 {{protocol_id}} 的分析。","PLACEHOLDER","standard"),
    ("本研究计划入组 XX 名受试者。","PLACEHOLDER","standard"),
    ("FIXME: 本稿件需再次检查。","PLACEHOLDER","standard"),
    ("本研究共入组 例患者。","VALUE","standard"),
    ("稳态 Cmax 为 ng/mL。","VALUE","standard"),
    ("采用采用非房室法。","WORD","standard"),
    ("本研究纳入纳入 5 例。","WORD","standard"),
    ("本报告数据完整，无异常。"*3,"SENTENCE","standard"),
    ("虽然样本量较小，所以结果绝对可靠。","CONNECTIVE","strict"),
    ("由于报告存在缺失值，但是分析得以继续。","CONNECTIVE","strict"),
])
def test_proof(source,rule,tier):
    draft=doc(source)
    hit,=valid(draft,check_proof_audit(draft))
    assert hit["ruleId"]=="AI17-"+rule
    assert hit["minTier"]==tier
    assert hit["severity"]==("Error" if tier=="relaxed" else "Warning")
    if rule=="SENTENCE": assert "3 次" in hit["reason"]

@pytest.mark.parametrize("source",[
    "本期报告报告期内累计发生的事件。","数据库记录待补充资料的病例状态。",
    "若出现“错误！未找到引用源。”，请检查域。", "示例：【待填写】代表这里需要注明编号。",
    "数据在研究期间需要进一步分析。", "受试者 XXX 已脱敏。",
    "虽然样本量较小，但是研究已完成。", "若确认，则继续。",
    "由于初步试验延迟，因此推后了入组。","进行分析时考虑分析物的影响。",
    "对受试者的信息进行去标识化。", "P=0.01。P=0.01。", "本次共纳入13例受试者。", "生物利用度112.5%。",
])
def test_intentional_uses(source):
    assert not check_proof_audit(doc(source)).findings

def test_identical_sentence_and_clean_counterpart():
    repeated="本报告数据完整，无异常。"*3
    hit,=aggregate_review(review_plain_text(repeated))["findings"]
    assert hit["ruleId"]=="AI17-SENTENCE" and hit["minTier"]=="standard"
    assert aggregate_review(review_plain_text("本报告数据完整，无异常。"))["findings"]==[]

def test_cell_anchors_and_code_literals():
    t=table(["栏目","读数"],["甲","#REF!"],["乙","【待补充】"],["说明","1.3"])
    d=doc({"kind":"table_row","text":"甲  #REF!"})
    hits=valid(d,check_proof_audit(d,[t]),t)
    assert [h["source"]["unitId"] for h in hits]==["cell-1-1","cell-2-1"]
    assert [h["ruleId"] for h in hits]==["AI17-FORMULA","AI17-PLACEHOLDER"]
    assert not check_proof_audit(doc("术语表中的 #REF! 表示错误引用。")).findings

def test_scope_limit():
    hits=check_proof_audit(doc(*["用药方案【待补充】。"]*122))
    assert len(hits.findings)==120 and len(hits.restricted_gaps)==1

@pytest.mark.parametrize("text,rule",[
    ("采样日期为2025-02-29。","INVALID-DATE"),
    ("末次访视日期为 2025 年2 月29 日。","INVALID-DATE"),
    ("本研究最后访视日期为2024/11/31。","INVALID-DATE"),
    ("给药时间为2026年13月3日。","INVALID-DATE"),
    ("研究时间为2023年5月3日至2023年4月9日。","TIME-ORDER"),
    ("入组期间为2024-05-08至2024-03-20。","TIME-ORDER"),
    ("首例受试者入组日期为2024年5月8日，末例受试者入组日期为2024年3月20日。","TIME-ORDER"),
    ("首次给药时间为2024/5/8，末次给药时间为2024/3/20。","TIME-ORDER"),
    ("共入组 100 人，完成 92 人，退出 7 人。","DISPOSITION"),
    ("本试验入组 19 例，其中 18 例完成研究，其余 2 例中途退出。","DISPOSITION"),
])
def test_chronology(text,rule):
    d=doc(text)
    found,=valid(d,check_report_audit(d))
    assert found["ruleId"]=="AI18-"+rule
    assert found["severity"]==("Warning" if rule=="DISPOSITION" else "Error")

@pytest.mark.parametrize("text",[
    "入组日期 2024-02-29。","样本 A-2025-13-01 需要调查。","研究编号为 2025-13-01-A。",
    "本研究的伦理批件号为 2023-00-12。","试验 ID 为 2023-00-12。","2025-13-33 是错误日期的示例。",
    "已将入组日期从2024年5月3日更正为2024年4月9日。",
    "完成随访的日期为2024-12-01。首例入组为2023-05-03。","共入组19例，其中18例完成研究，其余1例退出。",
    "期中报告共入组100例，完成研究90例，退出5例。","入组100例，其中完成研究90例，退出5例，另有5例正在治疗。",
    "入组100例，完成研究90例，退出5例。另有5例失访。",
    "甲组今天完成 5 人。乙组另有 9 人退出。","给药日期未知。文件版本为2024-08-90。",
])
def test_identifier_is_not_calendar_date(text):
    assert not check_report_audit(doc(text)).findings

def test_table_chronology():
    t=table(["编号","入组日期","退出日期"],["P01","2024-06-05","2024-05-30"],
            ["P02","2025-02-29","2025-04-30"],["P03","2024-02-29","2025-02-28"])
    d=doc("流程")
    hits=valid(d,check_report_audit(d,[t]),t)
    assert len(hits)==2
    pair,=filter(lambda f:f['related'],hits)
    assert pair["source"]["unitId"]=="cell-1-1" and pair["related"][0]["unitId"]=="cell-1-2"
    t.merged_cells={(1,1),(2,1)}
    assert not check_report_audit(d,[t]).findings

def _clinical(*after, title="临床试验总结报告",primary="PFS"):
    return doc({"kind":"heading","text":title},"方案预设主要终点为 "+primary+"。",
               {"kind":"heading","text":"3 研究结果"},*after)

def test_no_primary_result():
    d=_clinical("以下仅列出次要指标及安全性参数。")
    hit,=valid(d,check_report_audit(d))
    assert hit["ruleId"]=="AI18-ENDPOINT-GAP" and "PFS" in hit["reason"]
    assert hit["checkedScope"] and hit["severity"]=="Warning"
    restricted=check_report_audit(d,restricted=True)
    assert not restricted.findings and restricted.restricted_gaps

@pytest.mark.parametrize("text",["无进展生存期中位数为25个月。","PFS 结果尚待数据成熟。","主要终点结果另见随附子报告。","本次结果为期中分析。"])
def test_endpoint_alias_or_deferred(text):
    assert not check_report_audit(_clinical(text)).findings

def test_incomplete_report_cannot_prove_missing():
    assert not check_report_audit(_clinical("结果包括全部可分析对象及基线特征。",title="报告节选")).findings
    assert not check_report_audit(_clinical("结果包括全部可分析对象及基线特征。",primary="PFS、OS")).findings

def test_sensitivity_evidence():
    d=doc("本次 PBPK 模型用于吸收情景分析。","敏感性分析结果表明模型稳健。")
    hit,=valid(d,check_report_audit(d))
    assert hit["ruleId"]=="AI18-SENSITIVITY-SCOPE" and hit["checkedScope"]
    assert not check_report_audit(d,restricted=True).findings
    assert not check_report_audit(doc("本次 PBPK 模型用于吸收情景分析。","敏感性分析结果表明模型稳健。",
            "肠道渗透参数在基准值的0.5至2倍范围变化时，AUC波动8%。")).findings

def test_numbered_reference_only():
    d=doc("同类研究支持这种观点[3]。","参考文献","[1] Liu. Article.","[2] Sun. Methods.")
    hit,=valid(d,check_report_audit(d))
    assert hit["ruleId"]=="AI18-CITATION-GAP" and hit["checkedScope"]
    assert not check_report_audit(d,restricted=True).findings
    for title in ("同类研究支持这种观点[1,2]。","该研究的95% CI [3,8]。","实验数组[4]。"):
        assert not check_report_audit(doc(title,"参考文献","[1] Liu. Article.","[2] Sun. Methods.")).findings
    d=doc("参考文献","[1] Liu. Article. doi:10.99999/a","[1] Sun. Methods. doi:10.99999/b")
    clash,=valid(d,check_report_audit(d))
    assert clash["ruleId"]=="AI18-CITATION-CLASH" and len(clash["related"])==1

@pytest.mark.parametrize("content,expected",[
    (["共随机分组108例受试者，采用平行设计。","其中试验组55例，对照组51例。"],"ARM-SUM"),
    (["本研究共入组50人，仅分为两组，甲组23人，乙组29人。"],"ARM-SUM"),
    (["分析期内完成访视者为51/48（106.3%）。"],"SUBSET"),
    (["截至5月1日，全分析集（FAS）共纳入102例。","截至5月1日，FAS共纳入120例。"],"ANALYSIS-SET"),
    (["共收集血药浓度记录712条，其中剔除58条。","最终纳入建模的血药浓度记录为665条。"],"OBSERVATION-FLOW"),
    (["共采集浓度观测值112条，排除8条，最终用于建模104条。"],None),
    (["共采集浓度观测值112条，排除8条，最终用于建模105条。"],"OBSERVATION-FLOW"),
    (["共收集血药浓度记录712条，其中剔除58条。","另有30条复测记录，用于建模684条。"],None),
    (["共随机分组108例受试者，采用交叉设计。","其中试验组55例，对照组51例。"],None),
    (["FAS共纳入20人。","PPS共纳入17人。"],None),
    (["截至5月1日，全分析集共纳入102例。","截至5月8日，全分析集共纳入120例。"],None),
    (["本研究中的相对生物利用度为132%。"],None),
    (["单个受试者可能重复计数，报告42/40（105%）。"],None),
    (["研究甲FAS纳入100人。","研究乙FAS纳入102人。"],None),
])
def test_cohort_counts(content,expected):
    d=doc(*content)
    findings=valid(d,check_cohort_audit(d))
    assert [f["ruleId"] for f in findings]==(["AI20-"+expected] if expected else [])

@pytest.mark.parametrize("row,caption,expected",[
    (["试验组","40","22","55%"],"表3 第8周应答情况","TEXT-TABLE"),
    (["试验组","40","22","55%"],"表3 第4周应答情况",None),
    (["试验组","40","24","60%"],"表3 第8周应答情况",None),
    (["试验组","40","23","55%"],"表3 第8周应答情况","TABLE-RATE"),
    (["试验组","40","41","102.5%"],"表3 第8周应答情况","TABLE-SUBSET"),
    (["试验组","40","23","55%"],"表3 第8周调整后应答情况",None),
])
def test_trial_response(row,caption,expected):
    d=doc("第8周试验组应答率为60%（24/40），见表3。")
    t=table(["组别","总例数","应答例数","应答率"],row,label=caption)
    hits=valid(d,check_cohort_audit(d,[t]),t)
    assert [h["ruleId"] for h in hits]==(["AI20-"+expected] if expected else [])
    if expected=="TEXT-TABLE":
        assert [s["excerpt"] for s in hits[0]["related"]]==["22","40","55%"]
        t.printed_label=""
        assert not check_cohort_audit(d,[t]).findings


@pytest.mark.parametrize("items",[
    ["共入组100人，随机分为两组，出现不良事件者中试验组3人，对照组5人。"],
    ["共随机分配100例受试者，采用平行设计。","其中男性试验组30人、对照组25人。"],
    ["约入组100人，随机分为两组，试验组52人，对照组49人。"],
    ["约收集浓度观测值1000条，剔除82条，最终用于建模900条。"],
    ["试验组中，FAS 50例；对照组中，FAS 45例。"],
    ["FAS 50例（截至2025-01-01）。FAS 60例（截至2025-02-01）。"],
    [{"section":"研究 A","text":"试验组 FAS 50例。"},{"section":"研究 B","text":"试验组 FAS 45例。"}],
    [{"section":"成人队列","text":"全分析集50例。"},{"section":"儿童队列","text":"全分析集45例。"}],
    ["患者服药依从性为110/100（110%）。"],["受试者访视时间为2025/12/01（80%）。"],
])
def test_different_populations_not_new_errors(items):
    assert not check_cohort_audit(doc(*items)).findings

@pytest.mark.parametrize("headings,row,note",[
    (["组别","总人数","可评价人数","应答人数","应答率（%）"],["试验组","100","80","40","50"],"应答率按可评价人数计算。"),
    (["组别","总例数","应答例数","应答率"],["试验组","100","40","50%"],"应答率按可评价人数计算。"),
    (["组别","总例数","应答例数","应答率"],["试验组","100","50","50%"],"与表 1 中成人组比较，儿童试验组应答率为40%（40/100）。"),
])
def test_do_not_assume_rate_scope(headings,row,note):
    t=table(headings,row,label="表 1 成人组应答率",printed="1")
    assert not check_cohort_audit(doc(note),[t]).findings

@pytest.mark.parametrize("body",[
    "试验组FAS 50例，对照组FAS 45例。",
    "截至2025-01-01，FAS 50例，截至2025-02-01，FAS 60例。",
    "FAS 50例（截至2025-01-01），FAS 60例（截至2025-02-01）。",
    "收集成人浓度观测值1000条，剔除82条。儿童最终用于建模900条。",
    "收集浓度观测值1000条，剔除82条。仅用于建模900条，其余留作内部评价。"
])
def test_nearby_qualifier_pair(body):
    assert not check_cohort_audit(doc(body)).findings

@pytest.mark.parametrize("body", ["经校正的应答率见表1。","表1报告经加权后的应答率。"])
def test_adjusted_before_name(body):
    t=table(["组别","总人数","应答人数","应答率"],["对照组","70","36","56.5%"],label="表 1 分组应答情况",printed="1")
    assert not check_cohort_audit(doc(body),[t]).findings
