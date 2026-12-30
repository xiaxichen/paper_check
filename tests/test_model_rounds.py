"""One immutable snapshot per selected AI round. Synthetic drafts and local fixtures only."""
from io import BytesIO
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from xml.etree import ElementTree
from zipfile import ZipFile

from docx import Document
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server import adapters, model_settings, snapshot
from server.models import ApiError
from server.orchestrator import Orchestrator
from server.results import ResultService, finalize_results
from server.snapshot import SnapshotService
from server.store import Store, atomic_write_json, read_json
from test_http_review_flow import PROJECT, SECRET, request_local, review
import chat_review_fixture as fixed


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(adapters, "_profiles", {})
    for name in ("PAPERCHECK_BASE_URL", "PAPERCHECK_API_KEY", "PAPERCHECK_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(model_settings.Keychain, "_load", lambda *_: pytest.fail("personal keychain"))
    monkeypatch.setattr(model_settings, "check_profile", lambda profile: None)
    calls = []

    def complete(gateway, config, payload):
        profile = adapters._resolve(config)
        packet = fixed.read_packet(payload)
        stage = packet["targets"][0]["kind"]
        calls.append((config, profile.model, stage))
        if stage == "main":
            return fixed.scripted(packet, [fixed.issue("词语误用", "代谢样本",
                reason=f"{profile.model} 建议核对样本类型。")])
        assert stage == "synthesis"
        assert len(packet["priorFindings"]) == 1
        return fixed.reply(packet)

    monkeypatch.setattr(adapters.LocalModelGateway, "complete", complete)
    return calls


def test_http_two_models_replay_delete_and_offline_exports(request_local, isolated, tmp_path, capsys):
    send = request_local
    host = "127.0.0.1:48123"

    def configure(model, remember):
        profile = send("/api/model/session", {"endpoint": f"http://{host}/private-route/v1",
            "apiKey": "" if remember else SECRET, "model": model, "remember": remember}, expect=201)
        assert profile["host"] == host
        assert send("/api/model/capability?modelConfigId=" + profile["modelConfigId"]) == profile
        return profile["modelConfigId"]

    first = configure("model-alpha", True)
    second = configure("model-beta", False)
    send("/api/model/session", {"modelConfigId": first}, expect=201)
    _, a = review(send, "本次计划采集代谢样本。", "first", first)
    assert send("/api/model/test", {"modelConfigId": second})["ok"]
    assert send("/api/model/session", {"modelConfigId": second}, expect=201)["modelConfigId"] == second
    assert [p["modelConfigId"] for p in send("/api/model/profiles")["profiles"]] == [first]
    source = {k: a[k] for k in ("projectId", "taskId", "resultId", "documentVersion")}
    request = {**source, "requestId": "new-round", "modelConfigId": second, "modelCallLimit": 96}
    route = "/api/reviews/recheck"
    for bad in ({"projectId": "../cross"}, {"taskId": "different"}, {"resultId": "different"},
                {"documentVersion": "other"}, {"modelCallLimit": 1}, {"modelConfigId": "rules-only"},
                {"modelConfigId": "server-env"}, {"modelConfigId": "session-gone"},
                {"modelConfigId": None}, {"file": "unrelated.docx"}):
        send(route, {**request, **bad}, expect=400)
    b = send(route, request, expect=201)
    assert b["modelCallLimit"] == 96 and b["status"] == "queued" and b["sourcePath"] == ""
    assert b["documentVersion"] != a["documentVersion"] and b["taskId"] != a["taskId"]
    assert send(route, request)["taskId"] == b["taskId"]
    for bad in ({"requestId": "first"}, {"modelConfigId": first}, {"modelCallLimit": 24}):
        send(route, {**request, **bad}, expect=409)
    assert isolated == [(first, "model-alpha", stage) for stage in ("main","synthesis")]
    b = send("/api/reviews/start", {"projectId": PROJECT, "taskId": b["taskId"]})
    assert b["resultId"] and b["resultId"] != a["resultId"]
    assert send(route, request)["resultId"] == b["resultId"]
    assert send("/api/model/forget", {"modelConfigId": first})["ok"]
    assert send("/api/model/release", {"modelConfigId": second})["ok"]
    assert not adapters._profiles
    for endpoint in ("/api/model/test", "/api/model/session"):
        send(endpoint, {"modelConfigId": second}, expect=400)
    history = send(f"/api/projects/{PROJECT}/history")["history"]
    assert len(history) == 2 and history[0]["sourceSha256"] == history[1]["sourceSha256"]
    for item, record, identifier, model in zip(history, [a, b], [first, second], ["model-alpha", "model-beta"]):
        prefix = "/api/reviews/" + item["taskId"]
        result = send(f"{prefix}/results/{item['resultId']}?projectId={PROJECT}&tier=strict")
        progress = send(f"{prefix}/progress?projectId={PROJECT}")
        assert item["resultId"] == result["resultId"] == record["resultId"]
        for observed in (item, record, progress, result, result["header"]):
            assert observed["modelIdentity"] == {"model": model, "host": host, "remote": False}
            assert observed["modelConfigId"] == identifier
            assert observed["thinkingMode"] == "service"
            assert "/private-route" not in repr(observed)
        finding, = result["findings"]
        assert finding["reason"] == f"{model} 建议核对样本类型。"
        assert finding["source"]["excerpt"] == "代谢样本"
        assert progress["coverage"]["modelReview"]["calls"] == 2
        assert item["coverage"]["modelReview"]["calls"] == 2
        for fmt in ("docx", "xlsx"):
            _, data = send(prefix + "/download", {"projectId": PROJECT, "resultId": item["resultId"],
                           "tier": "strict", "format": fmt}, download=True)
            with ZipFile(BytesIO(data)) as archive:
                text = " ".join("".join(ElementTree.fromstring(archive.read(n)).itertext())
                                for n in archive.namelist() if n.endswith(".xml"))
            assert f"模型 {model}" in text and item["documentVersion"] in text
            assert "跟随服务设置" in text and finding["reason"] in text
            assert all(value not in text for value in ("127.0.0.1", ":48123", "/private-route", identifier, SECRET))
    assert isolated == [(key, model, stage) for key,model in ((first,"model-alpha"),(second,"model-beta"))
                        for stage in ("main","synthesis")]
    assert SECRET not in str(capsys.readouterr())
    assert all(SECRET.encode() not in p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())


def test_temporary_selection_scoped_to_service_and_no_reactivation_after_release(tmp_path, monkeypatch):
    store = Store(tmp_path / "service")
    current = model_settings.SavedModels(store)
    another = model_settings.SavedModels(store)
    profile = current.configure({"endpoint": "http://127.0.0.1:47101/v1", "model": "short", "apiKey": SECRET})
    key = profile["modelConfigId"]
    assert not current.list() and not current.path.exists()
    for identifier in (key, "session-bad", "invalid"):
        with pytest.raises(ApiError):
            another.configure({"modelConfigId": identifier})
    another.release(key)
    assert adapters._resolve(key)
    probes = []
    def check(selected):
        probes.append(selected.model)
        assert selected.key == SECRET and selected.host == "127.0.0.1:47101"
    monkeypatch.setattr(model_settings, "check_profile", check)
    choice = {"modelConfigId": key, "endpoint": "http://127.0.0.1:47000", "apiKey": "ignored", "remember": True}
    assert current.configure(choice, activate=False)["ok"]
    assert current.configure(choice) == profile
    assert probes == ["short", "short"] and not current.path.exists()
    monkeypatch.setattr(model_settings, "check_profile", lambda profile: current.release(key))
    with pytest.raises(ApiError):
        current.configure(choice)
    assert not adapters._resolve(key) and not current.list()


def test_forgotten_saved_configuration_stays_removed_after_probe(tmp_path, monkeypatch):
    models = model_settings.SavedModels(Store(tmp_path))
    key = models.configure({"endpoint": "http://127.0.0.1:47101/v1", "model": "short",
                            "remember": True})["modelConfigId"]
    monkeypatch.setattr(model_settings, "check_profile", lambda profile: models.forget(key))
    with pytest.raises(ApiError):
        models.configure({"modelConfigId": key})
    assert not adapters._resolve(key) and not models.list()


@pytest.fixture
def round_source(tmp_path):
    store = Store(tmp_path / "storage")
    service = SnapshotService(store)
    service.create_project("local")
    service.create_project("other")
    doc = Document()
    doc.add_paragraph("代谢样本。")
    src = tmp_path / "draft.docx"
    doc.save(src)
    # Simulate a previously issued legacy record. No execution of a removed
    # reviewer and no model request is needed to reopen this immutable snapshot.
    with pytest.raises(ApiError):
        service.create_review("local","blocked",str(src),"rules-only")
    profile = fixed.profile()
    old, _ = service.create_review("local", "old", str(src), profile)
    adapters._forget_profile(profile)
    for field in ("fullReview","reviewMode","scopeConfirmedAt","includeHidden","scopeGrant",
                  "modelCallLimit","modelBinding","modelIdentity","thinkingMode"):
        old.pop(field,None)
    old.update(status="completed",modelConfigId="rules-only",coverage={"modelReview":{"status":"disabled","calls":0}})
    store.replace_task("local",old)
    finalize_results(store,"local",old["documentVersion"],old["taskId"],"legacy-result",[])
    old = service.get_task("local",old["taskId"])
    service.record_doc_history(old)
    assert old["status"] == "completed" and "modelIdentity" not in old
    config = model_settings.SavedModels(store).configure({"model": "test", "endpoint": "http://localhost:4321/v1"})
    params = dict(project_id="local", task_id=old["taskId"], result_id=old["resultId"],
                  document_version=old["documentVersion"], request_id="again", model_config_id=config["modelConfigId"])
    return service, old, params


def test_recheck_from_old_snapshot_keeps_offline_history_and_submits_only_the_new_round(round_source, isolated):
    service, old, params = round_source
    store = service.store
    prior = store.results_dir("local") / "legacy-result.json"
    original = prior.read_bytes()
    record, created = service.recheck_review(**params)
    assert created and not isolated
    assert record["recheckOf"] == {key:old[key] for key in ("taskId","documentVersion","resultId")}
    assert record["sourceSha256"] == old["sourceSha256"]
    task = Orchestrator(store).start_review("local", record["taskId"])
    assert task["status"] == "completed" and task["reviewMode"] == "ai-only"
    assert [f["direction"] for f in task["findings"]] == ["semantic"]
    assert isolated == [(params["model_config_id"],"test",s) for s in ("main","synthesis")]
    assert prior.read_bytes() == original and service.get_task("local",old["taskId"]) == old
    reopened = ResultService(Store(store.root)).reload("local",old["resultId"])
    assert reopened["modelConfigId"] == "rules-only" and "thinkingMode" not in reopened
    assert not reopened["findings"] and len(isolated) == 2


def test_partial_same_host_and_name_different_configuration(round_source, isolated):
    service, old, params = round_source
    store = service.store
    path = store.results_dir("local") / (old["resultId"] + ".json")
    old["status"] = "partial"
    store.replace_task("local", old)
    atomic_write_json(path, {**read_json(path), "status": "partial"})
    before = path.read_bytes()
    config = model_settings.SavedModels(store).configure({"model": "test", "endpoint": "http://localhost:4321/other"})
    a, created = service.recheck_review(**params)
    assert created
    other = {**params, "model_config_id": config["modelConfigId"]}
    with pytest.raises(ApiError) as conflict:
        service.recheck_review(**other)
    assert conflict.value.http_status == 409
    b, created = service.recheck_review(**{**other, "request_id": "third"})
    assert created and a["modelIdentity"] == b["modelIdentity"] and a["modelConfigId"] != b["modelConfigId"]
    assert a["modelBinding"] != b["modelBinding"]
    assert a["sourceSha256"] == b["sourceSha256"] == old["sourceSha256"]
    assert path.read_bytes() == before and service.get_task("local", old["taskId"]) == old
    assert not isolated


def test_idempotent_replay_repairs_missing_history_entry(round_source, monkeypatch):
    service, old, params = round_source
    original = service.store.save_doc_history
    def fail(*_):
        raise OSError("synthetic interrupted index write")
    monkeypatch.setattr(service.store, "save_doc_history", fail)
    with pytest.raises(ApiError, match="历史索引"):
        service.recheck_review(**params)
    parent, child = service.list_tasks("local")
    assert parent == old
    monkeypatch.setattr(service.store, "save_doc_history", original)
    for _ in range(2):
        record, created = service.recheck_review(**params)
        assert not created and record == child
    assert [item["taskId"] for item in service.get_doc_history("local")] == [old["taskId"], child["taskId"]]
    assert len(list(service.store.snapshots_dir("local").iterdir())) == 2


def test_simultaneous_rechecks_create_one_round_and_expired_model_does_not_start(round_source, isolated):
    service, old, params = round_source
    with ThreadPoolExecutor(max_workers=3) as workers:
        replies = list(workers.map(lambda _: service.recheck_review(**params), range(3)))
    assert sum(created for _, created in replies) == 1
    assert len({task["taskId"] for task, _ in replies}) == 1
    assert len(service.list_tasks("local")) == len(service.get_doc_history("local")) == 2
    assert len(list(service.store.snapshots_dir("local").iterdir())) == 2
    adapters._forget_profile(params["model_config_id"])
    with pytest.raises(ApiError, match="失效"):
        Orchestrator(service.store).start_review("local", replies[0][0]["taskId"])
    assert not isolated and old == service.get_task("local", old["taskId"])


@pytest.mark.parametrize("change", ["cross", "unfinished", "result", "missing", "link", "altered",
                                    "during_copy", "after_copy", "replaced", "expired", "unverified"])
def test_recheck_rejects_stale_snapshot_and_wrong_scope(round_source, isolated, monkeypatch, change):
    service, old, params = round_source
    store = service.store
    snap = Path(old["snapshotPath"])
    result = store.results_dir("local") / (old["resultId"] + ".json")
    if change == "cross":
        params["project_id"] = "other"
    elif change == "unfinished":
        store.replace_task("local", {**old, "status": "interrupted"})
    elif change == "result":
        atomic_write_json(result, {**read_json(result), "taskId": "wrong"})
    elif change == "missing":
        result.unlink()
    elif change == "link":
        snap.unlink()
        snap.symlink_to(old["sourcePath"])
    elif change == "altered":
        snap.chmod(0o600)
        snap.write_bytes(snap.read_bytes()[:-1] + b"x")
    elif change == "unverified":
        params["model_config_id"] = adapters.register_session_model("http://localhost:4321/v1", "test", "")
    else:
        original = snapshot._copy_snapshot
        def changed(src, dst):
            if change == "during_copy":
                src.chmod(0o600)
                src.write_bytes(src.read_bytes()[:-1] + b"x")
            digest = original(src, dst)
            if change == "expired":
                adapters._forget_profile(params["model_config_id"])
            if change == "after_copy":
                dst.chmod(0o600)
                dst.write_bytes(dst.read_bytes()[:-1] + b"x")
            if change == "replaced":
                new = src.with_suffix(".replacement")
                new.write_bytes(src.read_bytes()[:-1] + b"x")
                new.replace(src)
            return digest
        monkeypatch.setattr(snapshot, "_copy_snapshot", changed)
    with pytest.raises(ApiError):
        service.recheck_review(**params)
    assert len(service.list_tasks("local")) == len(service.get_doc_history("local")) == 1
    assert not service.list_tasks("other") and not isolated
    assert list(store.snapshots_dir("local").iterdir()) == [snap.parent]
