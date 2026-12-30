"""Display only verified, version-bound check intervals in the result view."""
from copy import deepcopy
import json
from pathlib import Path
import sys

from docx import Document
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))

from server import results, adapters
sys.path.insert(0, str(Path(__file__).resolve().parent))
import chat_review_fixture as fixed
from server.models import ApiError
from server.orchestrator import Orchestrator, UnitExecution
from server.snapshot import SnapshotService
from server.store import Store, atomic_write_json


IDS = dict(projectId="project", taskId="task", documentVersion="version", resultId="result")
START = "2026-12-29T10:10:11+08:00"
END = "2026-12-29T02:10:12Z"
SAVED = "2026-12-29T02:10:13Z"
PRIVATE = "private-candidate-only"


def execution(unit="AI04", **fields):
    row = UnitExecution(unit, IDS["taskId"], IDS["documentVersion"], attempt=2, status="completed",
                        started_at=START, completed_at=END, error=PRIVATE,
                        result={"direction": unit, "findings": [], "notes": [PRIVATE]}).to_dict()
    return {**row, **fields}


@pytest.fixture
def store(tmp_path):
    store = Store(tmp_path / "store")
    SnapshotService(store).create_project(project_id="project", name="合成测试")
    return store


@pytest.fixture
def issued(store):
    task = dict(IDS, status="partial", executions=[execution(), execution("semantic")])
    task["executions"][0]["result"]["additionalChecks"] = [
        {"direction": "AI14", "findings": [], "notes": [PRIVATE]},
        {"direction": "AI22", "findings": [], "failed": True},
        {"direction": "AI15", "findings": []},  # child of a different unit
        {"direction": "AI20", "findings": []}, {"direction": "AI20", "findings": []},  # ambiguous
        {"direction": "AI29", "findings": [], "documentVersion": "another"},
        None, {"direction": [PRIVATE]}, {"direction": PRIVATE},
    ]
    store.save_tasks("project", [task])
    saved = dict(IDS, status="partial", savedAt=SAVED, findings=[], findingsCount=0,
                 errorCount=0, warningCount=0, coverage={})
    atomic_write_json(store.results_dir("project") / "result.json", saved)
    return store


def test_partial_result_has_only_public_check_times_and_valid_subchecks(issued):
    paths = (issued.tasks_path("project"), issued.results_dir("project") / "result.json")
    before = [path.read_bytes() for path in paths]
    window = dict(unitId="AI04", startedAt=START, completedAt=END, attempt=2)
    for tier in (None, "relaxed", "standard", "strict"):
        view = results.ResultService(issued).query("project", "task", "result", tier)
        assert view["reviewWindows"] == {
            "AI04": window, "AI14": window, "semantic": dict(window, unitId="semantic"),
        }
        assert PRIVATE not in json.dumps(view)
    assert [path.read_bytes() for path in paths] == before
    saved = results.load_result(issued, "project", "result")
    assert "reviewWindows" not in saved
    assert "reviewWindows" not in results.display_result(saved, issued.load_tasks("project")[0], "strict")


def test_ai_review_and_history_with_no_timestamps(store, tmp_path, monkeypatch):
    monkeypatch.setattr(adapters, "_profiles", {})
    monkeypatch.setattr(adapters.LocalModelGateway, "complete", fixed.clear)
    doc = Document()
    doc.add_paragraph("本月设备合格率为 18/24（80%）。")
    path = tmp_path / "check.docx"
    doc.save(path)
    task, _ = SnapshotService(store).create_review("project", "req", str(path), model_config_id=fixed.profile())
    service = results.ResultService(store)
    task = Orchestrator(store, service).start_review("project", task["taskId"])
    ids = ("project", task["taskId"], task["resultId"])
    view = service.query(*ids, "strict")
    windows = view["reviewWindows"]
    assert set(windows) == {"semantic"}
    assert windows["semantic"]["unitId"] == "semantic" and windows["semantic"]["attempt"] == 1
    assert view["findings"] == [] and view["reviewMode"] == "ai-only"
    assert task["coverage"]["modelReview"]["calls"] == 2
    with store.edit_tasks("project") as rows:
        next(item for item in rows if item["taskId"] == ids[1]).pop("executions")
    old = service.query(*ids, "strict")
    assert "reviewWindows" not in old and old["findings"] == view["findings"]


@pytest.mark.parametrize("key", ["documentVersion", "resultId"])
def test_wrong_owner_cannot_read_private_windows(issued, key):
    with issued.edit_tasks("project") as rows:
        rows[0][key] = "another"
    with pytest.raises(ApiError):
        results.query_results(issued, "project", "task", "result")


@pytest.mark.parametrize("bad", [
    None, {}, [None, [], 3], [execution(), execution(status="failed")],
    [execution(unitId=[])], [execution("AI14")], [execution(PRIVATE)],
    [execution(status="running")], [execution(result={"direction": "AI03"})],
    [execution(result={"direction": "AI04", "failed": True})],
    [execution(result={"direction": "AI04", "status": "failed"})],
    [execution(result=None)], [execution(taskId=None)], [execution(documentVersion=None)],
    *[[execution(**{key: "other"})] for key in IDS],
    *[[execution(attempt=a)] for a in (0, 4, True, 1.2, None, PRIVATE)],
    *[[execution(startedAt=t)] for t in (None, False, [], PRIVATE, END + PRIVATE, SAVED,
       "2026-12-29T02:10:11", "2026-12-29T02:10:11+08:89", "2026-02-29T02:10:11Z")],
    [execution(completedAt="2026-12-29T02:10:14Z")], [execution(completedAt=None)],
])
def test_bad_or_ambiguous_records_never_project(bad):
    task = dict(IDS, status="completed", executions=bad)
    before = deepcopy(task)
    assert results._review_windows(task, dict(IDS, status="completed", savedAt=SAVED)) == {}
    assert task == before


def test_interval_must_fit_review_and_subchecks_need_receipts():
    task = dict(IDS, status="completed", createdAt=END, executions=[execution()])
    result = dict(IDS, status="completed", savedAt=SAVED)
    assert not results._review_windows(task, result)
    task["createdAt"] = START
    task["executions"][0]["result"]["additionalChecks"] = [
        {"direction": "AI14"}, {"direction": "AI22", "findings": [], "status": "failed"},
    ]
    assert list(results._review_windows(task, result)) == ["AI04"]
    assert not results._review_windows(task, dict(result, savedAt=PRIVATE))
