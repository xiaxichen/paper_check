"""Model authorization and lifecycle without host credentials or provider traffic."""
import json
from pathlib import Path
import secrets
import sys
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server import adapters, model_settings
from server.model_settings import SavedModels
from server.models import ApiError
from server.store import Store


class DisconnectedKeychain:
    """API double that records reads and persists across independent controllers."""
    def __init__(self):
        self.private = {}
        self.reads = []

    def add(self, key, data):
        assert key not in self.private
        self.private[key] = data

    def read(self, key):
        self.reads.append(key)
        return self.private[key]

    def delete(self, key):
        self.private.pop(key, None)


@pytest.fixture
def models(tmp_path,monkeypatch):
    monkeypatch.setattr(adapters,"_profiles",{})
    return SavedModels(Store(tmp_path),DisconnectedKeychain())


@pytest.fixture
def credentials():
    return {"model":"clinical-test", "endpoint":"https://service.invalid/private/v1",
            "apiKey":secrets.token_hex(16), "remember":True}


@pytest.fixture
def mock_connection(monkeypatch):
    connections=[]
    def factory(status=200,reply=None):
        c=MagicMock()
        response = c.getresponse.return_value
        response.status=status
        response.read.return_value=json.dumps(reply).encode()
        connections.append(c)
        return c

    def setup(*args,**kwargs):
        return connections.pop(0)
    monkeypatch.setattr(model_settings.http.client,"HTTPSConnection",setup)
    monkeypatch.setattr(model_settings.http.client,"HTTPConnection",setup)
    return factory


def permit(fake):
    catalog=fake(200, {"data":[{"id":"clinical-test"}]})
    inference=fake(200, {"choices":[{"message":{"content":"OK"}}]})
    return catalog,inference


def test_no_draft_model_probe_then_explicit_restore_and_delete(models,credentials,mock_connection):
    catalog,inference=permit(mock_connection)
    check=models.configure(credentials,activate=False)
    assert check["ok"] and check["remote"]
    assert models.list()==[] and not models.path.exists() and not models.keychain.private
    assert catalog.request.call_args.args==("GET","/private/v1/models")
    call=inference.request.call_args
    assert call.args==("POST","/private/v1/chat/completions")
    assert json.loads(call.kwargs["body"])["messages"]==[{"role":"user","content":"Reply OK."}]
    assert call.kwargs["headers"]["Authorization"]=="Bearer "+credentials["apiKey"]
    assert credentials["apiKey"] not in repr(check)
    permit(mock_connection)
    active=models.configure(credentials)
    key=active["modelConfigId"]
    saved=models.path.read_text()
    assert credentials["apiKey"] not in saved+repr(active)
    assert "/private/v1" not in saved
    assert (models.path.stat().st_mode & 0o077)==0
    assert adapters._resolve(key).key==credentials["apiKey"]
    adapters._profiles.clear()
    again=SavedModels(Store(models.path.parent),models.keychain)
    assert again.list()==[{"modelConfigId":key,"model":credentials["model"],"host":"service.invalid",
                          "hasKey":True,"remote":True}]
    assert not again.keychain.reads
    assert adapters._resolve(key) is None
    permit(mock_connection)
    again.configure({"modelConfigId":key, "endpoint":"https://other.invalid", "apiKey":"ignored"})
    assert again.keychain.reads==[key]
    assert adapters._resolve(key).endpoint=="https://service.invalid/private/v1/chat/completions"
    assert again.forget(key)=={"ok":True}
    assert adapters._resolve(key) is None and not again.keychain.private and not again.list()
    with pytest.raises(ApiError):
        again.configure({"modelConfigId":key})
    with pytest.raises(ApiError):
        again.forget(key)


@pytest.mark.parametrize("status,probes,word",[
    (401,1,"鉴权失败"),(403,1,"鉴权失败"),(301,1,"301"),(429,1,"429"),(500,1,"500"),
    (401,2,"鉴权失败"),(403,2,"鉴权失败"),(302,2,"302"),(503,2,"503")])
def test_refused_profile_never_registered_or_saved(models,credentials,mock_connection,status,probes,word):
    if probes==2:
        mock_connection(200,{"data":[{"id":credentials["model"]}]})
    failure=mock_connection(status,{"error":credentials["apiKey"]})
    with pytest.raises(ApiError,match=word) as exc:
        models.configure(credentials)
    assert "稿件尚未发送" in str(exc.value)
    assert credentials["apiKey"] not in repr(exc.value)
    assert not models.list() and not models.keychain.private and not adapters._profiles
    assert failure.close.call_count==1
    failure.getresponse.return_value.read.assert_not_called()


@pytest.mark.parametrize("code",[404,405,501])
def test_catalog_optional(models,credentials,mock_connection,code):
    mock_connection(code,{})
    probe=mock_connection(200,{"choices":[{"message":{"content":"OK"}}]})
    saved=models.configure({**credentials,"remember":False})
    assert saved["configured"] and not models.list()
    assert "Reply OK." in probe.request.call_args.kwargs["body"].decode()


def test_unkeyed_loopback_and_keyed_remote_remain_separate(models,credentials,mock_connection):
    mock_connection(200,{"data":[{"id":"internal"}]})
    local=models.configure({"model":"internal","endpoint":"http://localhost:4000/api",
                            "remember":True})
    permit(mock_connection)
    public=models.configure(credentials)
    assert [p["hasKey"] for p in models.list()]==[False,True]
    adapters._profiles.clear()
    mock_connection(200,{"data":[{"id":"internal"}]})
    models.configure({"modelConfigId":local["modelConfigId"]})
    assert not models.keychain.reads
    assert not adapters._resolve(local["modelConfigId"]).key
    permit(mock_connection)
    models.configure({"modelConfigId":public["modelConfigId"]})
    models.forget(local["modelConfigId"])
    assert len(models.list())==1 and len(models.keychain.private)==1
    assert adapters._resolve(public["modelConfigId"]).key==credentials["apiKey"]


def test_index_write_failure_removes_new_keychain_item(models,credentials,mock_connection,monkeypatch):
    permit(mock_connection)
    def cannot_write(*args):
        raise PermissionError()
    monkeypatch.setattr(model_settings,"atomic_write_json",cannot_write)
    with pytest.raises(ApiError):
        models.configure(credentials)
    assert not models.keychain.private and not adapters._profiles and not models.list()


@pytest.mark.parametrize("payload",[{},None,{"choices":1},{"choices":[]},{"choices":["bad"]}])
def test_invalid_probe_output_never_enables_profile(models,credentials,mock_connection,payload):
    mock_connection(200,{"data":[{"id":credentials["model"]}]})
    mock_connection(200,payload)
    with pytest.raises(ApiError):
        models.configure(credentials)
    assert not models.list() and not models.keychain.private and not adapters._profiles


def test_only_operates_on_appropriate_ephemeral_accounts():
    keychain = model_settings.Keychain()
    for value in ("unknown","server-env","session-0", "file:///tmp"):
        with pytest.raises(ApiError):
            keychain._args(value)


def test_release_erases_only_unpersisted_profile(models,credentials,mock_connection):
    permit(mock_connection)
    temporary=models.configure({**credentials,"remember":False})["modelConfigId"]
    permit(mock_connection)
    saved=models.configure(credentials)["modelConfigId"]
    for identifier in (saved, "server-env", None, "/unexpected"):
        with pytest.raises(ApiError):
            models.release(identifier)
    for _ in range(2):
        assert models.release(temporary)=={"ok":True}
    assert adapters._resolve(temporary) is None
    assert adapters._resolve(saved) is not None and saved in models.keychain.private
