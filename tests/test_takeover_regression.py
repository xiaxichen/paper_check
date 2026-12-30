"""Regression cases for evidence, history transactions and cross-checking."""
from pathlib import Path
import json
import sys
from threading import Event, Thread

from docx import Document
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server import adapters, snapshot
from server.ai import CheckResult, aggregate_review, review_decisions
sys.path.insert(0, str(Path(__file__).resolve().parent))
import chat_review_fixture as fixed
from server.ai.findings import make_finding
from server.models import ApiError
from server.orchestrator import Orchestrator
from server.results import ResultService
from server.snapshot import SnapshotService
from server.store import Store


@pytest.fixture
def setup(tmp_path,monkeypatch):
    monkeypatch.setattr(adapters,"_profiles",{})
    monkeypatch.setattr(adapters.LocalModelGateway,"complete",fixed.clear)
    doc = Document()
    doc.add_paragraph("可判定的标点问题。。")
    path = tmp_path / "synthetic.docx"
    doc.save(path)
    store = Store(tmp_path/"data")
    service = SnapshotService(store)
    service.create_project("demo")
    service.synthetic_model_id=fixed.profile()
    return path, service, Orchestrator(store, ResultService(store))


def test_project_append_during_review_preserves_previous_result(monkeypatch, setup):
    path, service, orch = setup
    row, _ = service.create_review("demo","a",str(path),service.synthetic_model_id)
    gate, finished = Event(), Event()
    original = snapshot._copy_snapshot

    def pause(src, dst):
        gate.set()
        assert finished.wait(10)
        return original(src, dst)

    monkeypatch.setattr(snapshot, "_copy_snapshot", pause)
    thread = Thread(target=service.create_review,args=("demo","b",str(path),service.synthetic_model_id))
    thread.start()
    try:
        assert gate.wait(5)
        done = orch.start_review("demo", row["taskId"])
    finally:
        finished.set()
        thread.join(5)
    a, b = service.load_tasks("demo")
    assert a["resultId"] == done["resultId"] and a["status"] == "completed"
    assert b["status"] == "queued"


def test_changed_environment_binding_stops_before_disclosure(monkeypatch, setup):
    path, service, orch = setup
    monkeypatch.setenv("PAPERCHECK_BASE_URL", "http://127.0.0.1:50999")
    monkeypatch.setenv("PAPERCHECK_MODEL", "synthetic")
    monkeypatch.delenv("PAPERCHECK_API_KEY",raising=False)
    row, _ = service.create_review("demo", "a", str(path),"server-env")
    monkeypatch.setenv("PAPERCHECK_BASE_URL", "http://127.0.0.1:51000")
    def block(*args, **kwargs):
        pytest.fail("No calls should reach the new model endpoint.")
    monkeypatch.setattr(adapters.LocalModelGateway, "complete", block)
    with pytest.raises(ApiError) as error:
        orch.start_review("demo",row["taskId"])
    assert "原模型" in str(error.value)
    saved,=service.load_tasks("demo")
    assert saved["status"]=="queued" and not saved.get("resultId")
    assert "50999" not in json.dumps(saved)


def test_commit_before_result_pointer_does_not_rewrite(tmp_path, setup, monkeypatch):
    path, service, orch = setup
    old_save = service.store.save_tasks
    class Exited(BaseException):
        pass
    task, _ = service.create_review("demo","a",str(path),service.synthetic_model_id)
    def stop_before_pointer(project, tasks):
        if tasks[0].get("resultId"):
            raise Exited
        old_save(project,tasks)
    monkeypatch.setattr(service.store, "save_tasks",stop_before_pointer)
    with pytest.raises(Exited):
        orch.start_review("demo",task["taskId"])
    result_file, = list(service.store.results_dir("demo").glob("*.json"))
    before = result_file.stat().st_ino, result_file.read_bytes()
    fresh = Store(service.store.root)
    results = ResultService(fresh)
    def no_write(**kwargs):
        pytest.fail("Recovered result already committed")
    monkeypatch.setattr(results, "finalize", no_write)
    task = Orchestrator(fresh, results).resume_review("demo", task["taskId"])
    assert task["status"] == "completed" and task["resultId"] == result_file.stem
    assert (result_file.stat().st_ino, result_file.read_bytes()) == before


def test_only_model_requested_merges_combine_the_original_anchors():
    a = dict(page=1,line=1,unitId="a",excerpt="观察组以早餐前为准。")
    b = dict(page=2,line=4,unitId="b",excerpt="观察组均在早餐后采集。")
    c = dict(page=3,line=4,unitId="c",excerpt="晚间采集另一组样本。")
    def row(src,other,n,severity="Warning"):
        item=make_finding(direction="semantic",local_id=str(n),rule_id="MODEL-REVIEW",
                          category="前后矛盾",severity=severity,min_tier="standard",
                          source=src,related=[other],reason="核对采集时间")
        item.update(originalIds=[str(n)],mergedCount=1,directions=["semantic"])
        return item
    first,second,third=row(a,b,1,"Error"),row(b,a,2),row(a,c,3)
    active={}
    review_decisions.apply(active,{"findings":[first,second,third]})
    assert len(aggregate_review([CheckResult("semantic",findings=list(active.values()))])["findings"])==3
    updated={**row(b,a,4),"mergeIds":["1","2"]}
    review_decisions.apply(active,{"findings":[updated]})
    assert list(active)==["3","4"]
    assert active["4"]["severity"]=="Warning" and active["4"]["minTier"]=="standard"
    assert active["4"]["originalIds"]==["4","1","2"] and len(active["4"]["related"])==1
    assert first["severity"]=="Error" and second["originalIds"]==["2"]
    with pytest.raises(ValueError):
        aggregate_review([CheckResult("AI06",findings=[first])])
