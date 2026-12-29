"""Offline branch fixture, using a temporary *registration only* in an isolated PC1020.
The separate installer_lifecycle module enforces the scratch profile and marker.
Do not use this on a personal Windows profile. This test never runs the bundled Edge installer.
"""
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).parent))
from installer_lifecycle import (trial,product,profile,local,links,unkey,protocol,record,result,
                                 verify,check,command,reg,winreg)
from time import monotonic, sleep

def main():
    check(not product.exists(),"empty install location required")
    marker=profile/"Data/qa-synthetic.marker"
    check(marker.read_bytes()==b"Disposable project marker 1020.","dedicated trial marker required")
    key=r"Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,key,0,winreg.KEY_READ|winreg.KEY_WOW64_64KEY):
            raise RuntimeError("existing WebView registration; skipping fixture")
    except FileNotFoundError:
        pass
    result["scenario"]="Offline installer with a temporary WebView2 registration. No WebView2 installed in this environment."
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER,key,0,winreg.KEY_SET_VALUE|winreg.KEY_WOW64_64KEY) as item:
        winreg.SetValueEx(item,"pv",0,winreg.REG_SZ,"140.0.0.1")
    try:
        reports=local / "PapercheckChecks"
        before=set(reports.glob("Run-*/Papercheck-check.txt"))
        command("standalone detects registration, no product",[trial/"VerifiedCheck.exe","/S"],2)
        report,=set(reports.glob("Run-*/Papercheck-check.txt"))-before
        check("[通过] 检出 WebView2 运行时注册。" in report.read_text(encoding="utf-16"),"unexpected detection")
        command("Offline /S with registered component",[trial/"Papercheck-Offline.exe","/S"],0)
        verify()
    finally:
        winreg.DeleteKeyEx(winreg.HKEY_CURRENT_USER,key,winreg.KEY_WOW64_64KEY,0)
    check(reg(key,"pv") is None,"fixture cleanup")
    # Ordinary NSIS uninstaller delegates to a temporary copy. Wait for that process's effects.
    command("normal uninstaller launcher /S",[product/"Uninstall.exe","/S"],0)
    until=monotonic()+120
    while (reg(unkey,"Build") or product.exists()) and monotonic()<until:
        sleep(.25)
    check(not product.exists() and not reg(unkey,"Build") and not reg(protocol),"incomplete uninstall")
    check(not any(p.exists() for p in links),"leftover links")
    check(marker.read_bytes()==b"Disposable project marker 1020.","data preservation")
    result["passed"]=True
    record("uninstall completed and profile preserved")

if __name__=="__main__":
    main()
