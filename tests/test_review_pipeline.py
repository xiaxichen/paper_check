"""Run the same task/locator/results chain as /api/reviews/start on synthetic files."""

from pathlib import Path
import sys

from docx import Document
import pymupdf
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "papercheck"))

sys.path.insert(0, str(ROOT / "tests"))
import chat_review_fixture as fixed
from server import adapters
from server.locator import LocatorQuery, load_locator_index, validate_anchors
from server.models import ApiError
from server.orchestrator import Orchestrator
from server.results import ResultService
from server.snapshot import SnapshotService
from server.store import Store


@pytest.fixture
def model(monkeypatch):
    """Only explicit scripted findings can be emitted, including on the old rule fixtures."""
    from types import SimpleNamespace
    monkeypatch.setattr(adapters, "_profiles", {})
    for name in ("PAPERCHECK_BASE_URL", "PAPERCHECK_MODEL", "PAPERCHECK_API_KEY"):
        monkeypatch.delenv(name,raising=False)
    model = SimpleNamespace(id=fixed.profile(), calls=[], proposals=[])
    def respond(gateway, identifier, payload):
        assert identifier == model.id
        packet = fixed.read_packet(payload)
        model.calls.append(packet)
        if packet["targets"][0]["kind"] != "main":
            return fixed.reply(packet)
        def ref(spec):
            text, quote, column = spec if isinstance(spec,tuple) else (spec,spec,None)
            matches = [r["id"] for r in packet["units"] if text in r["text"]]
            assert len(matches)==1, (spec, matches)
            return {"id":matches[0], "quote":quote, **({"column":column} if column else {})}
        rows = []
        for row in model.proposals:
            source = ref(row["source"])
            rows.append({**row,"targetId":source["id"],"source":source,
                         "related":[ref(r) for r in row.get("related",[])]})
        return fixed.reply(packet,findings=rows,issues=[row["targetId"] for row in rows])
    monkeypatch.setattr(adapters.LocalModelGateway,"complete",respond)
    return model


def opinion(category, source, *related, reason="请核对这处合成记录。",severity="Error",tier="standard",**extra):
    return dict(category=category, source=source, related=related, reason=reason,
                severity=severity,minTier=tier,**extra)


@pytest.fixture
def project(tmp_path,model):
    store = Store(tmp_path / "project")
    snapshots = SnapshotService(store)
    snapshots.create_project(project_id="local", name="本地合成稿")
    result_service = ResultService(store)
    snapshots.synthetic_model_id = model.id
    return store, snapshots, Orchestrator(store, result_service), result_service


def submit(project, path, model=None):
    _, snapshots, orch, _ = project
    task, _ = snapshots.create_review(
        "local", "req-" + str(len(snapshots.load_tasks("local"))),
        str(path), model_config_id=snapshots.synthetic_model_id if model is None else model)
    return orch.start_review("local", task["taskId"])


def saved(project, task):
    store, snapshots, _, service = project
    stored = next(t for t in snapshots.load_tasks("local") if t["taskId"] == task["taskId"])
    result = service.reload("local", task["resultId"])
    assert stored["status"] == task["status"] == result["status"]
    assert stored["resultId"] == result["resultId"]
    assert stored["findings"] == result["findings"]
    assert stored["restrictedNote"] == result["restrictedNote"]
    assert stored["coverage"] == result["coverage"]
    idx = load_locator_index(store, "local", result["documentVersion"])
    assert idx is not None
    assert result["reviewMode"]=="ai-only"
    assert [e["unitId"] for e in stored["executions"]]==["semantic"]
    assert all(f["directions"]==["semantic"] for f in result["findings"])
    assert not any(a["problems"] for a in validate_anchors(result["findings"], LocatorQuery(idx)))
    return result


def make_word(path, text="测试内容。。"):
    doc = Document()
    doc.add_paragraph(text)
    doc.save(path)
    return path


def test_original_and_corrected_report(project, tmp_path,model):
    # Generate a deterministic pair rather than depend on optional archived files.
    def sample(count):
        path = tmp_path/"园区照明跟踪报告.pdf"
        with pymupdf.open() as pdf:
            for line in ("摘要记录巡检灯具 105 盏。",f"正文记录巡检灯具 {count} 盏。"):
                page = pdf.new_page()
                page.insert_text((72,100),line,fontname="china-s")
            path.write_bytes(pdf.tobytes())
        return saved(project,submit(project,path))
    model.proposals=[opinion("前后矛盾","摘要记录巡检灯具","正文记录巡检灯具",reason="两处灯具计数不同。")]
    a=sample(104)
    model.proposals=[]
    b=sample(105)
    pair,=a["findings"]
    assert {ref["pageNo"] for ref in [pair["source"],*pair["related"]]}=={1,2}
    assert a["documentVersion"]!=b["documentVersion"] and b["findings"]==[]
    assert project[3].reload("local",a["resultId"])["findings"]==[pair]


def test_docx_first_paragraph_and_table(project, tmp_path,model):
    path = tmp_path / "word.docx"
    doc = Document()
    doc.add_paragraph("这是无标题报告的第一段。。")
    doc.add_paragraph("表 1 纳入人数")
    table = doc.add_table(rows=4, cols=2)
    for n, row in enumerate([("组", "人数"), ("甲", "4"), ("乙", "5"), ("合计", "12")]):
        for i, value in enumerate(row):
            table.cell(n, i).text = value
    doc.save(path)
    model.proposals=[opinion("标点","这是无标题报告的第一段。。"),
                     opinion("计算错误",("合计","12",2),reason="合计为 12，请核对分组数值。")]
    result=saved(project,submit(project,path))
    findings={f["category"]:f for f in result["findings"]}
    assert findings["标点"]["source"]["paragraphNo"]==1
    assert "12" in findings["计算错误"]["reason"]
    assert findings["计算错误"]["source"]["locationId"]=="loc-docx-cell-1-3-1"
    assert result["coverage"]["modelReview"]["calls"] == len(model.calls) == 2


def test_pdf_multi_page_only_runs_each_check_once(project, tmp_path,model):
    path = tmp_path / "pages.pdf"
    with pymupdf.open() as pdf:
        for n in range(3):
            page = pdf.new_page()
            if n != 1:
                page.insert_text((72, 100), f"第{n+1}份记录。。", fontname="china-s")
        pdf.save(path)
    model.proposals=[opinion("标点","第1份记录"),opinion("标点","第3份记录")]
    result=saved(project,submit(project,path))
    assert [p["targets"][0]["kind"] for p in model.calls]==["main","synthesis"]
    assert result["status"] == "partial"
    assert "第 2 页" in result["restrictedNote"]
    assert result["coverage"]["totalPageCount"] == 3
    assert {f["source"]["pageNo"] for f in result["findings"]} == {1, 3}


def test_unreadable_pdf_fails(project, tmp_path):
    path = tmp_path / "blank.pdf"
    with pymupdf.open() as pdf:
        pdf.new_page()
        pdf.save(path)
    with pytest.raises(ApiError):
        submit(project, path)
    record = project[1].load_tasks("local")[0]
    assert record["status"] == "failed" and not record.get("resultId")


def test_save_failure_is_terminal_without_completed_event(project, tmp_path, monkeypatch):
    def fail(**kwargs):
        raise OSError("synthetic failure")
    monkeypatch.setattr(project[3], "finalize", fail)
    task = submit(project, make_word(tmp_path / "f.docx"))
    stored = project[1].load_tasks("local")[0]
    assert task["status"] == stored["status"] == "failed"
    assert not stored.get("resultId")
    assert all(e["data"].get("to") != "completed" for e in stored["events"])


@pytest.mark.parametrize("config", ["", "old-config", "rules-only", "server-env", "session-mock"])
def test_missing_model_refuses_to_queue_a_manuscript(project, tmp_path,model,config):
    with pytest.raises(ApiError):
        submit(project,make_word(tmp_path/"f.docx"),config)
    assert not model.calls and not project[1].load_tasks("local")


def test_gateway_unavailability_has_no_fallback_opinion(project,tmp_path,monkeypatch):
    def failure(gateway, config, payload):
        fixed.read_packet(payload)
        raise adapters.ModelRequestError("模型服务返回 HTTP 401。")
    monkeypatch.setattr(adapters.LocalModelGateway,"complete",failure)
    result=submit(project,make_word(tmp_path/"f.docx"))
    assert result["status"]=="failed" and not result.get("resultId") and not result.get("findings")
    assert result["coverage"]["modelReview"]["calls"]==1


def test_semantic_decision_exclusively_controls_formal_list(project,tmp_path,model):
    path=make_word(tmp_path/"f.docx")
    model.proposals=[opinion("疑似遗漏","测试内容",severity="Warning",tier="relaxed")]
    result=saved(project,submit(project,path))
    hit,=result["findings"]
    assert hit["source"]["locationId"]=="loc-docx-para-1" and hit["category"]=="疑似遗漏"
    assert hit["minTier"]=="relaxed" and hit["ruleId"]=="MODEL-REVIEW"
    model.proposals=[]
    assert saved(project,submit(project,path))["findings"]==[]


@pytest.mark.parametrize("stage", ["reviewing", "aggregating"])
def test_reopen_orphan_checkpoint_skips_completed_directions(project, tmp_path, monkeypatch, stage,model):
    model.proposals=[opinion("标点","测试内容")]
    store, snapshots, orch, result = project
    real_save = store.save_tasks

    class ProcessExit(BaseException):
        pass

    def stop_after_save(project_id, tasks):
        real_save(project_id, tasks)
        task = tasks[-1]
        if task["status"] == stage and (
                stage == "aggregating" or task["coverage"].get("completedUnits") == 1):
            # A second kernel opened during review must not mark an active task stale.
            Orchestrator(Store(store.root))
            assert snapshots.load_tasks("local")[-1]["status"] == stage
            raise ProcessExit

    monkeypatch.setattr(store, "save_tasks", stop_after_save)
    with pytest.raises(ProcessExit):
        submit(project, make_word(tmp_path / "exit.docx"))
    fresh = Orchestrator(Store(store.root), result)
    stale = snapshots.load_tasks("local")[-1]
    assert stale["status"] == "interrupted"
    assert stale["interruptedAtPhase"] == stage
    resumed = fresh.resume_review("local", stale["taskId"])
    assert [e["data"]["unitId"] for e in resumed["events"]
            if e["eventType"] == "unit_complete"] == ["semantic"]
    assert len(model.calls)==2
    assert sum(e["eventType"] == "results_finalized" for e in resumed["events"]) == 1
    assert saved(project, resumed)["findingsCount"] == 1


@pytest.mark.parametrize("text,category,count", [
    ("第一项记录。。第二项记录。。", "标点", 2),
    ("甲组通过率为 75%（18/24），乙组通过率为 50%（2/4）。", "百分比", 0),
    ("甲组通过率为 80%（18/24），乙组通过率为 40%（2/4）。", "百分比", 2),
    ("入组 120 人，排除 12 人，最终分析集 108 人。", "人数", 0),
])
def test_same_paragraph_keeps_distinct_issues(project, tmp_path, text, category, count,model):
    model.proposals=[opinion(category,text,reason=f"请核对第 {n} 处。") for n in range(1,count+1)]
    result = saved(project, submit(project, make_word(tmp_path / "local.docx", text)))
    assert len(result["findings"]) == len({f["reason"] for f in result["findings"]}) == count


@pytest.mark.parametrize("prefix,expected", [("入组", 0), ("最终分析集纳入", 1)])
def test_distinguish_clinical_populations(project, tmp_path, prefix, expected,model):
    model.proposals=[opinion("人数","118 名受试者","108 名受试者")]*expected
    path = tmp_path / "case.docx"
    doc = Document()
    doc.add_paragraph(f"{prefix} 118 名受试者。")
    doc.add_paragraph("最终分析集纳入 108 名受试者。")
    doc.save(path)
    findings = saved(project, submit(project, path))["findings"]
    assert len(findings)==expected and all(len(f["related"])==1 for f in findings)


@pytest.mark.parametrize("explanation,expected", [
    ("BLQ 处理方法未说明。", 1),
    ("这些 BLOQ 记录以 LLOQ/2 替代。", 0),
])
def test_blq_explanation_and_model_decision(project, tmp_path, explanation, expected,model):
    model.proposals=[opinion("专业缺项","BLQ 86 条",explanation)]*expected
    path = tmp_path / "blq.docx"
    doc = Document()
    doc.add_heading("群体药代动力学分析", 1)
    doc.add_paragraph("本研究采用 PPK 模型，共 2160 条记录，其中 BLQ 86 条。")
    doc.add_heading("附录 A", 1)
    doc.add_paragraph(explanation)
    doc.save(path)
    result = saved(project, submit(project, path))
    assert len(result["findings"]) == expected
    assert any(explanation in row["text"] for row in model.calls[0]["units"])


def test_bibliography_does_not_trigger_guideline_gap(project, tmp_path):
    path = tmp_path / "refs.docx"
    doc = Document()
    doc.add_paragraph("本稿讨论道路工程设计。")
    doc.add_heading("参考文献", 1)
    doc.add_paragraph("[1] PBPK 虚拟人群研究。")
    doc.save(path)
    assert not any(f["category"] == "专业缺项" for f in saved(project, submit(project, path))["findings"])


@pytest.mark.parametrize("day,applicable", [(7, False), (8, True)])
def test_study_start_date_and_caption_reference(project, tmp_path, day, applicable,model):
    refs = [{"kind":"international","title":"合成依据 M15"}] if applicable else []
    model.proposals=[opinion("专业缺项","关键参数拟合得到最终值",references=refs)]
    path = tmp_path / "date.docx"
    doc = Document()
    doc.add_heading("PBPK 完整分析报告", 1)
    doc.add_paragraph(f"研究开始于 2027 年 6 月 {day} 日。")
    doc.add_paragraph("本分析拟用于支持药物注册上市。")
    doc.add_paragraph("表 1 中关键参数拟合得到最终值。")
    doc.add_paragraph("表 1 关键参数")
    doc.save(path)
    findings = saved(project, submit(project, path))["findings"]
    gap, = findings
    assert any("M15" in ref["title"] for ref in gap["references"]) == applicable


def test_recover_after_result_pointer_written(project, tmp_path, monkeypatch,model):
    model.proposals=[opinion("标点","测试内容")]
    store, snapshots, _, result = project
    real_save = store.save_tasks

    class ProcessExit(BaseException):
        pass

    def stop_after_save(project_id, tasks):
        real_save(project_id, tasks)
        if tasks[-1]["status"] == "aggregating" and tasks[-1].get("resultId"):
            raise ProcessExit

    monkeypatch.setattr(store, "save_tasks", stop_after_save)
    with pytest.raises(ProcessExit):
        submit(project, make_word(tmp_path / "saved.docx"))
    previous = snapshots.load_tasks("local")[-1]
    resumed = Orchestrator(Store(store.root)).resume_review("local", previous["taskId"])
    assert resumed["resultId"] == previous["resultId"] and len(model.calls)==2
    assert len(list(store.results_dir("local").glob("*.json"))) == 1
    assert saved(project, resumed)["findingsCount"] == 1


def docx_table(path, sentence, caption, rows):
    doc = Document()
    doc.add_heading("摘要", 1)
    doc.add_paragraph(sentence)
    doc.add_heading("结果", 1)
    doc.add_paragraph("各项数据详见表 1。")
    doc.add_paragraph(caption)
    table = doc.add_table(rows=len(rows), cols=len(rows[0]))
    for r, row in enumerate(rows):
        for col, value in enumerate(row):
            table.cell(r, col).text = value
    doc.save(path)
    return path


@pytest.mark.parametrize("sentence,conflict", [
    ("北区 7 月用电量为 240 kWh。", True),
    ("北区 7 月用电量为 2400 kWh。", False),
    ("北区 17 月用电量为 240 kWh。", False),
    ("南区 7 月用电量为 240 kWh。", False),
])
def test_measurement_conversion_matches_dimensions(project, tmp_path, sentence, conflict,model):
    model.proposals=[opinion("量纲",sentence,("2.4 MWh","2.4 MWh",3),reason="换算为 2400 kWh。")] if conflict else []
    path = docx_table(tmp_path / "energy.docx", sentence, "表 1 用电量",
                      [["区域", "月份", "用电量"], ["北区", "7月", "2.4 MWh"]])
    hits = saved(project,submit(project,path))["findings"]
    assert len(hits) == int(conflict)
    if hits:
        assert "2400 kWh" in hits[0]["reason"]
        assert hits[0]["related"][0]["locationId"] == "loc-docx-cell-1-1-2"


@pytest.mark.parametrize("sentence,conflict", [
    ("所有组的指标均下降。", True),
    ("全部组的合计指标下降。", False),
    ("并非所有组的指标均下降。", False),
])
def test_universal_counterexample_compares_members_not_aggregate(project, tmp_path, sentence, conflict,model):
    model.proposals=[opinion("组别趋势",sentence,("乙组","2",2),("乙组","3",3))] if conflict else []
    path = docx_table(tmp_path / "trend.docx", sentence, "表 1 各组指标",
                      [["组别", "2 月", "10 月"], ["甲组", "8", "5"], ["乙组", "2", "3"]])
    hits = saved(project,submit(project,path))["findings"]
    assert len(hits) == int(conflict)
    if hits:
        assert hits[0]["severity"] == "Error"
        assert {r["locationId"] for r in hits[0]["related"]} == {
            "loc-docx-cell-1-2-1", "loc-docx-cell-1-2-2"}
