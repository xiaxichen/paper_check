"""Mac release check using a disposable Keychain, two embedded runtimes and fake HTTPS.

The original package creates the entry. The candidate sees a locked store,
then an upstream 500 and a successful retry. A fresh original process
checks rollback. No normal login-keychain item or provider is accessed.
"""
from __future__ import annotations

import argparse
import ctypes as ct
import hashlib
import http.client
import json
import os
from pathlib import Path
import platform
import secrets
import subprocess
import sys
import tempfile
from unittest.mock import patch

if not __debug__ or sys.platform != "darwin":
    raise SystemExit("Run on macOS with Python assertions enabled")

SCRIPT = Path(__file__).resolve()
sys.path.append(str(SCRIPT.parent))
from verify_keychain import api, confirm_path, ensure
from server import __version__, adapters, model_settings
from server.store import Store

MODEL = "deepseek-flash"


def exercise(folder, handle, sec, params):
    from server.model_settings import ApiError, Keychain, SavedModels

    phase = params["phase"]
    token = params["synthetic"]
    pwd = params["passphrase"].encode()
    index = SavedModels(Store(folder / "store"), Keychain(handle))
    calls = []
    fail_verb = None

    class Response:
        def __init__(self, status, data):
            self.status = status
            self.data = json.dumps(data).encode()
            self.length = len(self.data)

        def read(self, size):
            assert self.status == 200
            return self.data[:size]

    class Provider:
        def __init__(self, host, port, timeout):
            assert (host, port) == ("api.deepseek.com", None)

        def request(self, verb, path, *, headers, body=None):
            assert headers["Authorization"] == "Bearer " + token
            status = 500 if verb == fail_verb else 200
            if verb == "GET":
                assert path == "/v1/models" and body is None
                data = {"data": [{"id": MODEL}]}
            else:
                assert (verb, path) == ("POST", "/v1/chat/completions")
                sample = json.loads(body)
                assert sample["messages"] == [{"role": "user", "content": "Reply OK."}]
                assert sample["model"] == MODEL and sample["max_tokens"] == 8
                data = {"choices": [{"message": {"content": "OK"}}]}
            self.reply = Response(status, data)
            calls.append(status)

        def getresponse(self):
            return self.reply

        def close(self):
            pass

    def unlock():
        ensure(sec.SecKeychainUnlock(handle, len(pwd), pwd, True), "unlock test keychain")

    result = dict(phase=phase, service=__version__, arch=platform.machine(), simulatedHttp=calls)
    with patch.object(http.client, "HTTPSConnection", Provider):
        if phase == "save":
            unlock()
            assert not index.list()
            selected = index.configure(dict(model=MODEL, endpoint="https://api.deepseek.com",
                                            apiKey=token, remember=True))
        else:
            before = index.path.read_bytes()
            entry, = index.list()
            identifier = entry["modelConfigId"]
            assert entry["model"] == MODEL and adapters._resolve(identifier) is None
            body = {"modelConfigId": identifier, "verify": True}
            if phase == "upgrade":
                from server.diagnostic_log import DiagnosticLog
                log = DiagnosticLog(folder / "store", mode="desktop")

                def failure(status, step):
                    try:
                        with log.operation("model.session", method="POST") as op:
                            index.configure(body)
                    except ApiError as err:
                        assert err.http_status == status
                    else:
                        raise AssertionError("Expected a rejected verification")
                    records = log.recent(op["traceId"])["events"]
                    event, = [e for e in records if e["stage"] == step and e["outcome"] == "failed"]
                    assert adapters._resolve(identifier) is None and before == index.path.read_bytes()
                    return event

                assert index.has_saved() and not calls
                ensure(sec.SecKeychainLock(handle), "lock disposable keychain")
                locked = failure(409, "credential.read")
                assert not calls and locked["osStatus"] != 0 and locked["storage"] == "keychain"
                result.update(lockedOSStatus=locked["osStatus"], lockedProviderCalls=0, lockedStatus=409)
                unlock()
                fail_verb = "POST"
                failed = failure(400, "model.probe")
                assert failed["upstreamStatus"] == 500 and calls == [200, 500]
                fail_verb = None
                with log.operation("model.session", method="POST") as op:
                    selected = index.configure(body)
                assert calls == [200, 500, 200, 200]
                trace = log.recent(op["traceId"])
                assert not trace["writeFailures"] and not trace["unavailable"]
                assert {e["stage"] for e in trace["events"] if e["outcome"] == "ok"} >= {
                    "credential.read", "model.catalog", "model.probe", "profile.activate"}
                disk = (log.folder / "events.jsonl").read_text()
                assert all(value not in disk for value in (token, identifier, "Reply OK.", str(folder)))
                result.update(retried=True, diagnosticsRedacted=True, failedStage=failed["stage"],
                              providerStatus=failed["upstreamStatus"], validationStatus=400)
            else:
                # Reproduce both paths behind the same 1026 dialog and compare
                # them to an actual locked-Keychain failure in that same build.
                ensure(sec.SecKeychainLock(handle), "lock disposable keychain")
                try:
                    index.configure(body)
                except ApiError as err:
                    assert err.http_status == 409 and "HTTP 500" not in err.message and not calls
                else:
                    raise AssertionError("Old build accepted a locked credential")
                unlock()
                for fail_verb in ("GET", "POST"):
                    try:
                        index.configure(body)
                    except ApiError as err:
                        assert err.http_status == 400
                        assert err.message == ("模型服务暂时异常（HTTP 500）。请稍后重试。"
                                               "如持续出现，请核对服务运行状态。稿件尚未发送。")
                        assert adapters._resolve(identifier) is None and before == index.path.read_bytes()
                    else:
                        raise AssertionError("Old build accepted an upstream failure")
                assert calls == [500, 200, 500]
                result.update(lockedStatus=409, lockedProviderCalls=0, identical500Message=True,
                              validationStatus=400)
                fail_verb = None
                selected = index.configure(body)
            assert selected["modelConfigId"] == identifier and before == index.path.read_bytes()
            result["originalIndexUnchanged"] = True
        assert selected["configured"] and selected["model"] == MODEL
        assert adapters._resolve(selected["modelConfigId"]).key == token
        assert token not in index.path.read_text()
        assert calls[-2:] == [200, 200]
        result["credentialMatched"] = True
    ensure(sec.SecKeychainLock(handle), "lock before next process")
    return result


def worker():
    params = json.load(sys.stdin)
    root = Path.cwd().resolve()
    assert root.parent == Path("/private/tmp") and root.name.startswith("pc-vault-upgrade-")
    assert (root / "fixture-only").is_file() and params["phase"] in {"save", "upgrade", "rollback"}
    runtime = Path(sys.executable).resolve().parents[1]
    assert runtime.parts[-3:] == ("Contents", "Resources", "python")
    assert Path(model_settings.__file__).resolve().is_relative_to(runtime)
    sec, cf = api()
    handle = ct.c_void_p()
    ensure(sec.SecKeychainOpen(os.fsencode(root / "review-check.keychain"), ct.byref(handle)), "open test keychain")
    try:
        confirm_path(sec, handle, root)
        print(json.dumps(exercise(root, handle, sec, params)))
    finally:
        cf.CFRelease(handle)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("original", type=Path)
    parser.add_argument("candidate", type=Path)
    args = parser.parse_args()
    sec, cf = api()
    handle = ct.c_void_p()
    pwd = secrets.token_hex(24).encode()
    token = "synthetic-" + secrets.token_hex(16)
    rows = []
    with tempfile.TemporaryDirectory(prefix="pc-vault-upgrade-", dir="/private/tmp") as name:
        folder = Path(name).resolve()
        (folder / "fixture-only").touch()
        ensure(sec.SecKeychainCreate(os.fsencode(folder / "review-check.keychain"), len(pwd),
                                     pwd, False, None, ct.byref(handle)), "create disposable keychain")
        try:
            confirm_path(sec, handle, folder)
            ensure(sec.SecKeychainLock(handle), "lock disposable keychain")
            for phase, app in (("save", args.original), ("upgrade", args.candidate), ("rollback", args.original)):
                binary = app.resolve() / "Contents/Resources/python/bin/python3.12"
                opts = dict(phase=phase, synthetic=token, passphrase=pwd.decode())
                proc = subprocess.run([str(binary), "-IB", str(SCRIPT), "--child"], cwd=folder, timeout=45,
                                      env=dict(PATH="/usr/bin:/bin", HOME=name, TMPDIR=name, LANG="en_US.UTF-8"),
                                      input=json.dumps(opts), text=True, capture_output=True)
                if proc.returncode:
                    for line in proc.stderr.splitlines():
                        if line.startswith('  File "') or line.startswith(("KeyError:", "AssertionError", "RuntimeError:")):
                            print(line.replace(token, "[redacted]").replace(pwd.decode(), "[redacted]"), file=sys.stderr)
                    raise RuntimeError(phase + " verification failed")
                rows.append(json.loads(proc.stdout))
                rows[-1]["interpreterSHA256"] = hashlib.sha256(binary.read_bytes()).hexdigest()
        finally:
            confirm_path(sec, handle, folder)
            ensure(sec.SecKeychainDelete(handle), "delete disposable keychain")
            cf.CFRelease(handle)
    assert rows[0]["service"] == rows[2]["service"] != rows[1]["service"]
    print(json.dumps(dict(synthetic=True, keychain="temporary macOS", deleted=True, networkRequests=0,
                          checks=rows), indent=2))


if __name__ == "__main__":
    os.umask(0o077)
    def offline(event, args):
        if event in {"socket.connect", "socket.getaddrinfo"}:
            raise AssertionError("Network blocked during local test")
    sys.addaudithook(offline)
    worker() if sys.argv[1:] == ["--child"] else main()
