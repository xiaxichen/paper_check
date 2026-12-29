"""Run the same task/locator/results chain as /api/reviews/start on synthetic files."""

from pathlib import Path
import sys

from docx import Document
import pymupdf
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "papercheck"))

from server.ai import CheckResult
from server.ai.pipeline import DIRECTIONS, ReviewPipeline
from server.ai import semantic
from server.locator import LocatorQuery, load_locator_index, validate_anchors
from server.models import ApiError
from server.orchestrator import Orchestrator
from server.results import ResultService
from server.snapshot import SnapshotService
from server.store import Store


@pytest.fixture
def project(tmp_path):
    store = Store(tmp_path / "project")
    snapshots = SnapshotService(store)
    snapshots.create_project(project_id="local", name="本地合成稿")
    result_service = ResultService(store)
    return store, snapshots, Orchestrator(store, result_service), result_service


def submit(project, path, model=""):
    _, snapshots, orch, _ = project
    task, _ = snapshots.create_review(
        "local", "req-" + str(len(snapshots.load_tasks("local"))),
        str(path), model_config_id=model)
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
    assert not any(a["problems"] for a in validate_anchors(result["findings"], LocatorQuery(idx)))
    return result


def make_word(path, text="测试内容。。"):
    doc = Document()
    doc.add_paragraph(text)
    doc.save(path)
    return path


def test_original_and_corrected_report(project):
    def sample(letter):
        path = ROOT / "tests/fixtures/lighting" / f"园区照明跟踪报告-{letter}.pdf"
        if not path.exists():
            pytest.skip("可选 QA02 样稿未随代码分发")
        return saved(project, submit(project, path))
    a, b = sample("A"), sample("B")
    by_rule = {f["ruleId"]: f for f in a["findings"]}
    assert {"AI02-PUNCT-DUP", "AI04-CALC-SUM", "AI04-CROSS-VALUE", "AI05-CAPTION-OBJECT",
            "AI06-MUTUALLY-EXCLUSIVE", "AI06-UNIVERSAL-COUNTEREXAMPLE"} <= by_rule.keys()
    pair = by_rule["AI04-CROSS-VALUE"]
    assert {ref["pageNo"] for ref in [pair["source"], *pair["related"]]} == {1, 2}
    assert all(f["category"] != "计算错误" for f in b["findings"])
    assert len(b["findings"]) < len(a["findings"])


def test_docx_first_paragraph_and_table(project, tmp_path):
    path = tmp_path / "word.docx"
    doc = Document()
    doc.add_paragraph("这是无标题报告的第一段。。")
    doc.add_paragraph("表 1 纳入人数")
    table = doc.add_table(rows=4, cols=2)
    for n, row in enumerate([("组", "人数"), ("甲", "4"), ("乙", "5"), ("合计", "12")]):
        for i, value in enumerate(row):
            table.cell(n, i).text = value
    doc.save(path)
    result = saved(project, submit(project, path))
    findings = {f["ruleId"]: f for f in result["findings"]}
    assert findings["AI02-PUNCT-DUP"]["source"]["paragraphNo"] == 1
    assert "12" in findings["AI04-CALC-SUM"]["reason"]
    assert findings["AI04-CALC-SUM"]["source"]["locationId"] == "loc-docx-cell-1-3-1"
    assert result["coverage"]["modelReview"]["calls"] == 0


def test_pdf_multi_page_only_runs_each_check_once(project, tmp_path, monkeypatch):
    path = tmp_path / "pages.pdf"
    with pymupdf.open() as pdf:
        for n in range(3):
            page = pdf.new_page()
            if n != 1:
                page.insert_text((72, 100), f"第{n+1}份记录。。", fontname="china-s")
        pdf.save(path)
    calls = []
    original = ReviewPipeline.run
    def traced(self, direction, previous):
        calls.append(direction)
        return original(self, direction, previous)
    monkeypatch.setattr(ReviewPipeline, "run", traced)
    result = saved(project, submit(project, path))
    assert calls == list(DIRECTIONS)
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


@pytest.mark.parametrize("config", ["", "old-config", "server-env", "session-mock"])
def test_semantic_opt_in_and_unavailability(project, tmp_path, monkeypatch, config):
    calls = []
    def mock_model(doc, model_config_id):
        calls.append(model_config_id)
        return None, {"status": "failed", "calls": 1, "reason": "模型连接中断"}
    monkeypatch.setattr(semantic, "review_semantic", mock_model)
    result = saved(project, submit(project, make_word(tmp_path / "f.docx"), config))
    assert any(f["ruleId"] == "AI02-PUNCT-DUP" for f in result["findings"])
    if config in ("server-env", "session-mock"):
        assert calls == [config]
        assert result["status"] == "partial" and "模型连接中断" in result["restrictedNote"]
        assert result["coverage"]["modelReview"]["calls"] == 1
    else:
        assert not calls
        assert result["coverage"]["modelReview"]["status"] == "disabled"


def test_semantic_finding_joins_rule_findings(project, tmp_path, monkeypatch):
    def mock_model(doc, model_config_id):
        finding = {
            "direction": "semantic", "ruleId": "semantic-synthetic", "localId": "s1",
            "source": doc.units[0].to_source(), "related": [], "severity": "Warning",
            "category": "疑似遗漏", "minTier": "standard", "reason": "合成模型意见",
            "references": [], "checkedScope": [],
        }
        return CheckResult("semantic", [finding]), {"status": "completed", "calls": 1, "reason": ""}
    monkeypatch.setattr(semantic, "review_semantic", mock_model)
    result = saved(project, submit(project, make_word(tmp_path / "f.docx"), "session-mock"))
    assert result["status"] == "completed"
    assert {f["ruleId"] for f in result["findings"]} == {"semantic-synthetic", "AI02-PUNCT-DUP"}
    assert {f["source"]["locationId"] for f in result["findings"]} == {"loc-docx-para-1"}


@pytest.mark.parametrize("stage", ["reviewing", "aggregating"])
def test_reopen_orphan_checkpoint_skips_completed_directions(project, tmp_path, monkeypatch, stage):
    store, snapshots, orch, result = project
    real_save = store.save_tasks

    class ProcessExit(BaseException):
        pass

    def stop_after_save(project_id, tasks):
        real_save(project_id, tasks)
        task = tasks[-1]
        if task["status"] == stage and (
                stage == "aggregating" or task["coverage"]["completedUnits"] == 2):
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
            if e["eventType"] == "unit_complete"] == list(DIRECTIONS)
    assert sum(e["eventType"] == "results_finalized" for e in resumed["events"]) == 1
    assert saved(project, resumed)["findingsCount"] == 1


@pytest.mark.parametrize("text,rule,count", [
    ("第一项记录。。第二项记录。。", "AI02-PUNCT-DUP", 2),
    ("甲组通过率为 75%（18/24），乙组通过率为 50%（2/4）。", "AI04-CALC-PCT", 0),
    ("甲组通过率为 80%（18/24），乙组通过率为 40%（2/4）。", "AI04-CALC-PCT", 2),
    ("入组 120 人，排除 12 人，最终分析集 108 人。", "AI04-CROSS-VALUE", 0),
])
def test_same_paragraph_keeps_distinct_issues(project, tmp_path, text, rule, count):
    result = saved(project, submit(project, make_word(tmp_path / "local.docx", text)))
    assert sum(f["ruleId"] == rule for f in result["findings"]) == count


@pytest.mark.parametrize("prefix,expected", [("入组", 0), ("最终分析集纳入", 1)])
def test_distinguish_clinical_populations(project, tmp_path, prefix, expected):
    path = tmp_path / "case.docx"
    doc = Document()
    doc.add_paragraph(f"{prefix} 118 名受试者。")
    doc.add_paragraph("最终分析集纳入 108 名受试者。")
    doc.save(path)
    findings = saved(project, submit(project, path))["findings"]
    assert sum(f["ruleId"] == "AI04-CROSS-VALUE" for f in findings) == expected


@pytest.mark.parametrize("explanation,expected", [
    ("BLQ 处理方法未说明。", 1),
    ("这些 BLOQ 记录以 LLOQ/2 替代。", 0),
])
def test_blq_count_needs_actual_explanation(project, tmp_path, explanation, expected):
    path = tmp_path / "blq.docx"
    doc = Document()
    doc.add_heading("群体药代动力学分析", 1)
    doc.add_paragraph("本研究采用 PPK 模型，共 2160 条记录，其中 BLQ 86 条。")
    doc.add_heading("附录 A", 1)
    doc.add_paragraph(explanation)
    doc.save(path)
    result = saved(project, submit(project, path))
    assert sum("GAP-BLQ" in f["ruleId"] for f in result["findings"]) == expected


def test_bibliography_does_not_trigger_guideline_gap(project, tmp_path):
    path = tmp_path / "refs.docx"
    doc = Document()
    doc.add_paragraph("本稿讨论道路工程设计。")
    doc.add_heading("参考文献", 1)
    doc.add_paragraph("[1] PBPK 虚拟人群研究。")
    doc.save(path)
    assert not any(f["category"] == "专业缺项" for f in saved(project, submit(project, path))["findings"])


@pytest.mark.parametrize("day,applicable", [(7, False), (8, True)])
def test_study_start_date_and_caption_reference(project, tmp_path, day, applicable):
    path = tmp_path / "date.docx"
    doc = Document()
    doc.add_heading("PBPK 完整分析报告", 1)
    doc.add_paragraph(f"研究开始于 2027 年 6 月 {day} 日。")
    doc.add_paragraph("本分析拟用于支持药物注册上市。")
    doc.add_paragraph("表 1 中关键参数拟合得到最终值。")
    doc.add_paragraph("表 1 关键参数")
    doc.save(path)
    findings = saved(project, submit(project, path))["findings"]
    assert not any(f["ruleId"].startswith("AI03-CAPTION") for f in findings)
    gap = next(f for f in findings if "GAP-PARAM" in f["ruleId"])
    assert any("M15" in ref["title"] for ref in gap["references"]) == applicable


def test_recover_after_result_pointer_written(project, tmp_path, monkeypatch):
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
    assert resumed["resultId"] == previous["resultId"]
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
def test_measurement_conversion_matches_dimensions(project, tmp_path, sentence, conflict):
    path = docx_table(tmp_path / "energy.docx", sentence, "表 1 用电量",
                      [["区域", "月份", "用电量"], ["北区", "7月", "2.4 MWh"]])
    hits = [f for f in saved(project, submit(project, path))["findings"]
            if f["ruleId"] == "AI04-UNIT-MISMATCH"]
    assert len(hits) == int(conflict)
    if hits:
        assert "2400 kWh" in hits[0]["reason"]
        assert hits[0]["related"][0]["locationId"] == "loc-docx-cell-1-1-2"


@pytest.mark.parametrize("sentence,conflict", [
    ("所有组的指标均下降。", True),
    ("全部组的合计指标下降。", False),
    ("并非所有组的指标均下降。", False),
])
def test_universal_counterexample_compares_members_not_aggregate(project, tmp_path, sentence, conflict):
    path = docx_table(tmp_path / "trend.docx", sentence, "表 1 各组指标",
                      [["组别", "2 月", "10 月"], ["甲组", "8", "5"], ["乙组", "2", "3"]])
    hits = [f for f in saved(project, submit(project, path))["findings"]
            if f["ruleId"] == "AI06-UNIVERSAL-COUNTEREXAMPLE"]
    assert len(hits) == int(conflict)
    if hits:
        assert hits[0]["severity"] == "Error"
        assert {r["locationId"] for r in hits[0]["related"]} == {
            "loc-docx-cell-1-2-1", "loc-docx-cell-1-2-2"}
