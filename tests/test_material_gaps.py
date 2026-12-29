"""A05. Real file import, checker receipts, merged findings, evidence and exports."""
from pathlib import Path
import sys

import pymupdf
import pytest
from docx import Document
from openpyxl import load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_material_review import intake, queue, await_idle, citation, inject, export_to_docx, export_to_xlsx
from material_cases import word, portable, workbook
from server.ai.material_gaps import BLQ, PARAM, PROMISE
from test_archive_integration import api, review, wire

INTRO = "本研究采用 PBPK 模型 V2。"
GROUP = "甲组共有86条BLQ记录。"
HANDLING = "甲组BLQ记录采用LLOQ/2替代。"
PARAMETER = "关键参数肝清除率为拟合最终值。"
SOURCE = "关键参数肝清除率取自文献 Smith。"
COMMITMENT = "将对关键参数肝清除率进行敏感性分析，报告参数变动对 AUC 的影响。"
RESULT = "敏感性分析结果显示，肝清除率增加20%，AUC下降1%。"
MAIN = "模型报告.docx"
OTHER = "佐证记录.docx"


def inspect_case(root, rule, line, entries, *, citation_text=None, pick=None, config="rules-only"):
    if citation_text is None:
        citation_text = f"相关说明详见附件《{OTHER}》。"
    intro = "本研究采用群体药代动力学模型 V2。" if rule == BLQ else INTRO
    report = word("模型分析报告", [intro, line, citation_text])
    files = {MAIN:report, **entries}
    s, (task,) = intake(root, files, [{"main":MAIN, "references":list(entries) if pick is None else pick}],
                        config=config)
    dispatcher = queue(s)
    dispatcher.invoke("pilot", task["taskId"])
    await_idle(dispatcher)
    t, = s.store.load_tasks("pilot")
    assert t["status"] in ("completed", "partial"), (t["status"], t.get("lastError"), t.get("restrictedNote"))
    relevant = [f for f in t["findings"] if f["ruleId"] == rule]
    assert len(relevant) == 1, [(i["ruleId"], i["reason"]) for i in t["findings"]]
    f, = relevant
    assert f["severity"] == "Warning" and f["checkedScope"]
    evidence = citation(s.store, t, f)
    assert evidence["source"]["found"] and all(r["found"] for r in evidence["related"])
    return s.store, t, f, [r for r in evidence["related"] if r.get("detail", {}).get("materialPosition")]


@pytest.mark.parametrize("rule,line,proof", [(BLQ,GROUP,HANDLING), (PARAM,PARAMETER,SOURCE),
                                              (PROMISE,COMMITMENT,RESULT)])
@pytest.mark.parametrize("same", [False,True])
def test_qa19_to_21_original_six(tmp_path, rule, line, proof, same):
    item = proof if same else proof.replace("肝","肾").replace("甲","乙")
    _,t,f,refs = inspect_case(tmp_path,rule,line,{OTHER:word("佐证记录", [item])})
    assert OTHER in str(f["checkedScope"])
    assert f["materialGap"] == ("attachmentExplained" if same else "notFound")
    assert t["coverage"]["materials"]["gapChecks"][f["materialGap"]] >= 1
    if same:
        assert "正文" in f["reason"] and "已说明" in f["reason"]
        assert len(refs) == 1 and proof in refs[0]["excerpt"] and OTHER in refs[0]["displayText"]
    else:
        assert "所选材料未见" in f["reason"] and not refs


def test_qa20_explicit_old_version_does_not_inherit(tmp_path):
    _,_,f,refs = inspect_case(tmp_path,PARAM,"V2 "+PARAMETER,{OTHER:word("V1 佐证记录", [SOURCE])})
    assert f["materialGap"] == "notFound" and not refs


@pytest.mark.parametrize("reverse", [False,True])
def test_qa22_conflicting_policies_evidence_and_full_exports(tmp_path,reverse):
    proofs = ["甲组BLQ记录全部剔除。","甲组BLQ记录全部替代后纳入。"]
    items = [(f"处理记录{i}.docx",word("V2 佐证记录", [item])) for i,item in enumerate(proofs)]
    store,t,f,refs = inspect_case(tmp_path,BLQ,GROUP,dict(items[::-1] if reverse else items),citation_text="详见佐证。")
    assert f["materialGap"] == "conflict" and "冲突" in f["reason"]
    assert [x["excerpt"] for x in refs] == proofs
    args = store,"pilot",t["taskId"],t["resultId"],"strict"
    export_to_docx(*args,str(tmp_path/"result.docx"))
    export_to_xlsx(*args,str(tmp_path/"result.xlsx"))
    book = load_workbook(tmp_path/"result.xlsx", read_only=True)
    docs = ["".join(cell.text for tab in Document(tmp_path/"result.docx").tables for row in tab.rows for cell in row.cells),
            "".join(str(cell) for row in book.active.values for cell in row)]
    book.close()
    for text in docs:
        for token in [MAIN, *proofs, *(p for p,_ in items), "材料冲突"]:
            assert token in text


@pytest.mark.parametrize("complete", [False, True])
def test_qa24_cited_pdf_page(tmp_path, complete):
    with pymupdf.open(stream=portable(["V2"]),filetype="pdf") as pdf:
        page = pdf.new_page()
        if complete:
            page.insert_text((35,60),HANDLING,fontname="china-s",fontsize=12)
        else:
            page.draw_rect((36,40,390,550))
        data = pdf.tobytes()
    _,_,f,refs = inspect_case(tmp_path,BLQ,GROUP,{"附件.pdf":data},citation_text="详见《附件.pdf》第2页。")
    assert "第 1 页" in str(f["checkedScope"])
    if complete:
        assert f["materialGap"] == "attachmentExplained" and "第 2 页" in refs[0]["displayText"]
    else:
        assert f["materialGap"] == "limited" and not refs
        assert "第 2 页" in str(f["checkedScope"]) and "文本层" in str(f["checkedScope"])


@pytest.mark.parametrize("include", [False, True])
def test_qa25_excerpt_budget_does_not_limit_local_check(tmp_path,monkeypatch,include):
    requests = []
    inject(monkeypatch, lambda data: requests.append(data) or [])
    entries = {OTHER:word("V2 记录", ["乙组BLQ记录采用剔除处理。" + "乙"*270]*20),
               "其他记录.docx":word("V2 佐证记录",["专属标记",HANDLING])}
    _,_,f,refs = inspect_case(tmp_path,BLQ,GROUP,entries,pick=list(entries) if include else [OTHER],config="server-env")
    assert bool(refs) == include
    assert f["materialGap"] == ("attachmentExplained" if include else "notFound")
    assert requests
    for data in requests:
        parts = [r["text"] for r in data["context"] if r["id"].startswith("M")]
        assert len(parts) <= 12 and sum(map(len,parts)) <= 2800
        if not include:
            assert "专属标记" not in str(data) and "其他记录.docx" not in str(f)


@pytest.mark.parametrize("action", ["move", "replace", "frozen"])
def test_qa23_preflight_and_immutable_word_snapshot(api,action):
    api.bind()
    raw = {MAIN:word("模型分析报告", ["本研究采用群体药代动力学模型 V2。",GROUP,f"详见《{OTHER}》。"]),
           OTHER:word("V2 佐证记录", [HANDLING])}
    for name, data in raw.items():
        (api.work/name).write_bytes(data)
    view = api.commit(api.send(wire.WORKSPACE, {}), MAIN, OTHER)
    body = review(view, MAIN, OTHER)
    if action == "frozen":
        job, = api.send(wire.SUBMIT, body, status=201)["tasks"]
    annex = api.work/OTHER
    if action == "move":
        annex.rename(api.work/"移出测试.docx")
    else:
        annex.write_bytes(word("V2 佐证记录", [HANDLING.replace("甲","乙")]))
    if action != "frozen":
        api.reject(wire.SUBMIT, body)
        assert not api.store.load_tasks("alpha")
        return
    first = api.start(job)
    updated = api.commit(api.send(wire.WORKSPACE, {}), OTHER)
    next_job, = api.send(wire.SUBMIT, review(updated, MAIN, OTHER, request="revision"), status=201)["tasks"]
    second = api.start(next_job)
    api.restart()
    for task,state in ((first,"attachmentExplained"),(second,"notFound")):
        f, = [f for f in api.result(task)["findings"] if f["ruleId"] == BLQ]
        assert f["materialGap"] == state
    assert first["documentVersion"] != second["documentVersion"]


@pytest.mark.parametrize("group,explained", [("甲",True),("乙",False)])
def test_workbook_rows_retain_literal_addresses_and_excerpts(tmp_path,group,explained):
    data = workbook([["组别","BLQ处理方法"],[group,"全部剔除"]],sheet="操作记录")
    _,_,f,refs = inspect_case(tmp_path,BLQ,GROUP,{"方法.xlsx":data},citation_text="详见《方法.xlsx》。")
    assert bool(refs) == explained
    if explained:
        assert refs[0]["detail"]["materialPosition"] == "操作记录!A2:B2"
        assert "组别=甲" in refs[0]["excerpt"]


def test_unrelated_page_limitation_only_in_overall_coverage(tmp_path):
    with pymupdf.open(stream=portable(["V2", "乙组BLQ记录全部替代。"]),filetype="pdf") as pdf:
        pdf.new_page()
        data = pdf.tobytes()
    _,t,f,refs = inspect_case(tmp_path,BLQ,GROUP,{"附件.pdf":data},citation_text="详见《附件.pdf》第1页。")
    assert f["materialGap"] == "notFound" and not refs
    assert "第 2 页" in str(t["coverage"]["materials"]["limited"])


def test_other_objects_missing_file_does_not_block_found_range(tmp_path):
    _,t,f,refs = inspect_case(tmp_path,BLQ,GROUP,{OTHER:word("V2",["乙组BLQ记录全部剔除。"])},
                              citation_text="乙组详见《其他附件.pdf》。")
    assert f["materialGap"] == "notFound" and not refs


def test_join_source_and_method_only_for_target_parameter(tmp_path):
    _,_,f,refs = inspect_case(tmp_path,PARAM,"V2 "+PARAMETER,
                              {OTHER:word("V2",["肝清除率取自数据集A。","肝清除率采用最小二乘法估计。"])})
    assert f["materialGap"] == "attachmentExplained" and len(refs) == 2


def test_main_already_explains_but_conflicts_with_assigned_attachment(tmp_path):
    _,_,f,refs = inspect_case(tmp_path,"MATERIAL-POLICY",GROUP+"甲组BLQ记录全部剔除。",
                              {OTHER:word("V2 佐证记录",[HANDLING])})
    assert f["materialGap"] == "conflict" and "剔除" in f["source"]["excerpt"]
    assert len(refs) == 1 and HANDLING in refs[0]["excerpt"]


@pytest.mark.parametrize("rule,line,proof", [(BLQ,GROUP,HANDLING), (PARAM,PARAMETER,SOURCE),
                                              (PROMISE,COMMITMENT,RESULT)])
def test_docx_pipeline_initial_nine_regressions(tmp_path,rule,line,proof):
    actual = []
    for i,tail in enumerate(("其余记录见表。",proof.replace("甲","乙").replace("肝","肾"),proof)):
        intro = "本研究采用群体药代动力学模型 V2。" if rule == BLQ else INTRO
        s,(task,) = intake(tmp_path/str(i),{MAIN:word("模型分析报告",[intro,line,tail])},
                          [{"main":MAIN,"references":[]}])
        runner = queue(s)
        runner.invoke("pilot",task["taskId"])
        await_idle(runner)
        t, = s.store.load_tasks("pilot")
        assert t["status"] == "completed"
        rows = [f for f in t["findings"] if f["ruleId"] == rule]
        for row in rows:
            assert row["checkedScope"] and citation(s.store,t,row)["source"]["found"]
        actual.append(len(rows))
    assert actual == [1,1,0]
