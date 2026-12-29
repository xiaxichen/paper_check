"""Optional macOS smoke test. Uses only a fresh, temporary, non-login keychain.

No model traffic, manual prompts, production credentials or default-keychain
writes. A second process proves that an application-owned entry can be
reopened and deleted. Only opaque, newly created test accounts are addressed.
"""
from __future__ import annotations

import ctypes as ct
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
from unittest.mock import patch

if Path(sys.executable).resolve().parents[1].parts[-3:] != ("Contents", "Resources", "python"):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server import adapters, model_settings
from server.model_settings import Keychain, SavedModels
from server.store import Store


def api():
    sec, cf = Keychain()._load()
    ref = ct.c_void_p
    string = ct.c_char_p
    uint = ct.c_uint32
    boolean = ct.c_ubyte
    sec.SecKeychainCreate.argtypes = [string,uint,string,boolean,ref,ct.POINTER(ref)]
    sec.SecKeychainOpen.argtypes = [string,ct.POINTER(ref)]
    sec.SecKeychainUnlock.argtypes = [ref,uint,string,boolean]
    sec.SecKeychainLock.argtypes = [ref]
    sec.SecKeychainDelete.argtypes = [ref]
    sec.SecKeychainGetPath.argtypes = [ref,ct.POINTER(uint),string]
    sec.SecKeychainSetUserInteractionAllowed.argtypes = [boolean]
    ensure(sec.SecKeychainSetUserInteractionAllowed(False), "disable interactive prompts")
    return sec,cf


def ensure(result, stage):
    if result:
        raise RuntimeError(f"{stage} failed with macOS status {result}")


def confirm_path(sec, keychain, folder):
    if not keychain.value:
        raise RuntimeError("A dedicated keychain reference is required")
    buffer = ct.create_string_buffer(4096)
    size = ct.c_uint32(len(buffer))
    ensure(sec.SecKeychainGetPath(keychain,ct.byref(size),buffer),"inspect temporary keychain path")
    actual=Path(os.fsdecode(buffer.value)).resolve()
    if actual.parent != folder.resolve() or actual.name not in ("review-check.keychain","review-check.keychain-db"):
        raise RuntimeError("unexpected keychain reference")


def reopen(folder, params):
    sec,cf=api()
    handle = ct.c_void_p()
    ensure(sec.SecKeychainOpen(os.fsencode(folder/"review-check.keychain"),ct.byref(handle)),"open fresh keychain")
    try:
        confirm_path(sec,handle,folder)
        pwd=params["temporaryPassphrase"].encode()
        ensure(sec.SecKeychainUnlock(handle,len(pwd),pwd,True),"unlock temporary keychain")
        index=SavedModels(Store(folder/"store"), Keychain(handle))
        names=index.list()
        assert len(names)==2
        for item in names:
            identity=item["modelConfigId"]
            assert adapters._resolve(identity) is None
            with patch.object(model_settings,"check_profile") as probe:
                info=index.configure({"modelConfigId":identity, "endpoint":"https://other.invalid"})
                selected=probe.call_args[0][0]
            assert info["configured"] and info["model"]==item["model"]
            assert selected.endpoint=="https://provider.invalid/qa/"+item["model"]+"/chat/completions"
            assert hashlib.sha256(selected.key.encode()).hexdigest()==params["digests"][identity]
            assert selected.key not in repr(info)
            index.forget(identity)
            assert adapters._resolve(identity) is None
            try:
                index.keychain.read(identity)
            except model_settings.ApiError:
                pass
            else:
                raise RuntimeError("test account still present")
        assert index.list()==[]
    finally:
        cf.CFRelease(handle)


def test():
    if sys.platform != "darwin":
        raise RuntimeError("macOS required")
    with tempfile.TemporaryDirectory(prefix="pc-vault-") as tmp:
        folder=Path(tmp).resolve()
        sec,cf=api()
        handle=ct.c_void_p()
        pwd=secrets.token_hex(24).encode()
        ensure(sec.SecKeychainCreate(os.fsencode(folder/"review-check.keychain"), len(pwd), pwd,
                                     False,None,ct.byref(handle)),"create disposable keychain")
        try:
            confirm_path(sec,handle,folder)
            index=SavedModels(Store(folder/"store"), Keychain(handle))
            digests = {}
            for model in ("review-a","review-b"):
                value=secrets.token_hex(32)
                config={"model":model,"endpoint":"https://provider.invalid/qa/"+model,"apiKey":value,"remember":True}
                with patch.object(model_settings,"check_profile"):
                    response=index.configure(config)
                assert value not in str(response)+index.path.read_text()
                assert "/qa/" not in index.path.read_text()
                identifier=response["modelConfigId"]
                assert index._select(identifier).key==value
                digests[identifier]=hashlib.sha256(value.encode()).hexdigest()
            ensure(sec.SecKeychainLock(handle),"lock disposable keychain")
            process=subprocess.run([sys.executable,"-IB",str(Path(__file__).resolve()),"--child",str(folder)],
                                   input=json.dumps({"temporaryPassphrase":pwd.decode(),"digests":digests}),
                                   text=True,capture_output=True,timeout=30)
            if process.returncode:
                # Never propagate an assertion's source data or local secret.
                last=process.stderr.splitlines()[-1] if process.stderr else ""
                if "failed with macOS status" in last or "ApiError:" in last:
                    print(last[:160],file=sys.stderr)
                raise RuntimeError("reopen disposable keychain in second process failed")
            assert index.list()==[]
        finally:
            # Check the path again before removing only our fresh test database.
            confirm_path(sec,handle,folder)
            ensure(sec.SecKeychainDelete(handle),"remove disposable keychain")
            cf.CFRelease(handle)
    print(json.dumps({"platform":"macOS","keychain":"temporary","accounts":2,"processes":2,
                      "write":True,"lockReopenRead":True,"removed":True,
                      "prompt":False,"realCredential":False,"networkCalls":0,
                      "plaintextInProfileIndex":False}))


if __name__=="__main__":
    if len(sys.argv)==3 and sys.argv[1]=="--child":
        reopen(Path(sys.argv[2]),json.load(sys.stdin))
    elif sys.argv[1:]==["--disposable"]:
        test()
    else:
        raise SystemExit("Usage: python -IB scripts/verify_keychain.py --disposable")
