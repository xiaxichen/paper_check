"""Lifecycle regression for a disposable PC1020 CrossOver account, never a live user profile.
Place in C:/Trial, with signed Lite installer and an external QA runtime. Requires the
one-time profile guard file and an already installed 1020 application. No original documents.
"""
from contextlib import contextmanager
import ctypes as c
from ctypes import wintypes as w
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import winreg

def check(cond, info):
    if not cond:
        raise RuntimeError(info)

trial = Path("C:/Trial")
local = Path(os.environ["LOCALAPPDATA"])
product = local / "Programs" / "Papercheck"
profile = local / "Papercheck"
user = Path("C:/users/crossover")
links = [user / "Desktop" / "文档自查.lnk"]
programs = user / "AppData/Roaming/Microsoft/Windows/Start Menu/Programs"
links.extend(programs / name for name in ("文档自查.lnk", "文档自查 - 本机自检.lnk"))
check(local == user / "AppData/Local" and Path(__file__).parent == trial, "Test bottle only")
check((trial / "isolated-1020.marker").read_text().strip() == "PapercheckDisposable1020", "Missing QA flag")
kernel = c.WinDLL("kernel32", use_last_error=True)
kernel.SetErrorMode(3)
kernel.CreateFileW.argtypes=(w.LPCWSTR,w.DWORD,w.DWORD,w.LPVOID,w.DWORD,w.DWORD,w.HANDLE)
kernel.CreateFileW.restype=w.HANDLE
kernel.CloseHandle.argtypes=[w.HANDLE]
unkey = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\Local.Papercheck.Desktop"
protocol = r"Software\Classes\papercheck-review\shell\open\command"
result = {"kind":"isolated-compatibility", "platform":"win-x64", "build":"1020", "events":[]}

def reg(path, name=""):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,path,0,winreg.KEY_READ|winreg.KEY_WOW64_64KEY) as key:
            return winreg.QueryValueEx(key,name)[0]
    except FileNotFoundError:
        return None

def digest(path):
    with path.open("rb") as fp:
        return hashlib.file_digest(fp, "sha256").hexdigest()

def record(name, **values):
    result["events"].append({"event":name, **values})
    (trial / "lifecycle.json").write_text(json.dumps(result,indent=2),encoding="utf-8")
    print(name, values, flush=True)

def verify():
    check(reg(unkey,"Build") == 1020 and Path(reg(unkey,"InstallLocation")) == product,"registration")
    check(reg(protocol).lower() == ('"'+str(product/"Papercheck.exe")+'" --notice "%1"').lower(),"protocol")
    check(all(p.is_file() for p in links),"links")
    check((product/"Uninstall.exe").is_file(), "uninstaller")
    manifest = json.loads((product/"payload-files.json").read_text(encoding="utf-8"))
    for rel,(sha,size) in manifest["files"].items():
        p=product/rel
        check(p.is_file() and p.stat().st_size == size and digest(p)==sha,"content mismatch")
    record("registration, protocol, links and file integrity", links=len(links), files=len(manifest["files"]))

@contextmanager
def held(path, create=False):
    h=kernel.CreateFileW(str(path),0x80000000,0,None,4 if create else 3,0x80,None)
    check(h != c.c_void_p(-1).value,"acquiring fixture lock")
    try:
        yield
    finally:
        kernel.CloseHandle(h)

def command(name, args, expected):
    run=subprocess.run(args, timeout=210, cwd=trial, creationflags=subprocess.CREATE_NO_WINDOW,
                       stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    record(name,code=run.returncode)
    check(run.returncode==expected, "unexpected exit code for "+name)

def main():
    result["timeUtc"]=datetime.now(timezone.utc).isoformat(timespec="seconds")
    verify()
    marker=profile / "Data" / "qa-synthetic.marker"
    marker.parent.mkdir(exist_ok=True, parents=True)
    token=b"Disposable project marker 1020."
    if not marker.exists():
        with marker.open("xb") as fp: fp.write(token)
    check(marker.read_bytes()==token,"unexpected data")
    uncopy = trial/"UninstallerQA.exe"
    shutil.copyfile(product/"Uninstall.exe",uncopy)
    setup=[trial/"Papercheck-Lite.exe","/S"]
    uninstall=[uncopy,"/S","_?="+str(product)]
    with held(profile/".desktop.lock",create=True):
        command("busy workbench blocks installer",setup,12)
        command("busy workbench blocks uninstaller",uninstall,12)
    verify()
    # Change only the help page in this disposable installation, then repair it.
    page=product/"欢迎使用.html"
    original=page.read_bytes()
    reports=local/"PapercheckChecks"
    previous=set(reports.glob("Run-*/Papercheck-check.json"))
    try:
        with page.open("ab") as fp: fp.write(b"\n<!-- lifecycle test -->")
        command("self-check detects a changed help page",[product/"PapercheckCheck.exe","/S","/COREONLY"],1)
        rep,=set(reports.glob("Run-*/Papercheck-check.json"))-previous
        data=json.loads(rep.read_text(encoding="utf-8"))
        codes={row["test"]:row["code"] for row in data["tests"]}
        check(codes["W02"]=="FILE_MISMATCH" and codes["W04"]=="NOT_RUN","integrity stop")
        shutil.copyfile(rep,trial/"integrity-negative.json")
        record("module loading skipped when incomplete",codes=codes)
        command("same build repair, no WebView2 in bottle",setup,21)
    finally:
        if page.is_file() and page.read_bytes()!=original:
            page.write_bytes(original)
    verify()
    check(marker.read_bytes()==token,"project marker lost during repair")
    record("repair preserves synthetic project")
    shutil.copyfile(product/"Uninstall.exe",uncopy)
    extra=product/"unmanaged-lifecycle.txt"
    with extra.open("xb") as fp: fp.write(token)
    with held(page):
        command("occupied file blocks complete removal",uninstall,16)
        check(reg(unkey,"Build")==1020 and (product/"Uninstall.exe").is_file(),"repair entry missing")
        record("retry entry preserved")
    command("uninstall after unlock",uninstall,0)
    check(reg(unkey,"Build") is None and reg(protocol) is None,"stale registration")
    check(all(not p.exists() for p in links),"stale shortcuts")
    check(marker.read_bytes()==extra.read_bytes()==token,"unrelated file lost")
    check({p for p in product.rglob("*") if p.is_file()}=={extra},"managed files left")
    record("uninstall leaves only unrelated files, project and self-check reports",
           managedLeft=0, projectPreserved=True, reportsPreserved=rep.is_file(), unrelatedPreserved=True)
    check(rep.is_file(),"reports")
    result["passed"]=True
    record("complete")

if __name__=="__main__":
    main()
