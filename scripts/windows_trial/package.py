"""Assemble the Windows 1020 trial and a separate source/evidence bundle.
Run from the tree containing the frozen source index. No shell or network operations.
"""
from __future__ import annotations

import argparse
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

ROOT=Path(__file__).resolve().parents[2]
QA=ROOT/"验收记录"/"V1-Win-1020"
LOGS=QA/"构建"
# Frozen byte digests for the five synthetic Windows trial documents.
SAMPLE_SHA256={
    "01-长稿分批与暂停.docx": "5686517e786c90c9eb34690aaaa40e74f63158d02ef0bde0244466356b212a8b",
    "02-临床分组与体重来源.docx": "e66060b08ae10fdc95be16468a1cd5d0b31f5ac9006d748da1af503d795db507",
    "03-临床修正对照.docx": "6deff320ef8b63eb88436ed920cd84e1e2c199747d7b85b058474ac0e214f31c",
    "04-图文与数字.pdf": "bd23d86dade7c9eef4f62ebd4c9ae8acbf9cfd5dc2d78f608613734db72cd6ad",
    "05-图文修正对照.pdf": "f1dd6445298b7a387b1a28b21a955afab4c7e6a51924773d9eb79178606dd378"
}
CODE="Papercheck-1020-Source-QA.zip"
BUNDLE="Papercheck-1020-Windows-x64.zip"
TOKEN=re.compile(rb"\bsk-[a-zA-Z0-9]{26,}|-----BEGIN (?:RSA |EC )?PRIVATE KEY-----\s+[0-9A-Za-z+/]{20,}|/Users/[a-zA-Z0-9_][a-zA-Z0-9_]+/")
BLOCK={"__pycache__", ".git", ".env", "data", "data-user", ".venv", ".pytest_cache", "node_modules",
       ".DS_Store", "obj", "bin", "artifacts"}
def need(ok, message):
    if not ok:
        raise ValueError(message)
def sha(p):
    with p.open("rb") as f:
        return file_digest(f,"sha256").hexdigest()
def read(path):
    return json.loads(path.read_text(encoding="utf-8"))
def sums(paths,base):
    return "".join(sha(p)+"  "+p.relative_to(base).as_posix()+"\n" for p in sorted(paths))
def inspect(p):
    need(p.is_file() and p.resolve()==p, "unexpected path "+p.name)
    need(p.suffix.lower() not in {".pem",".key",".cer",".p12",".pfx",".sqlite",".db",".pyc"},p.name)
    if p.suffix.lower() not in {".exe",".zip"}:
        need(not TOKEN.search(p.read_bytes()),"inspect "+p.name)
    if p.suffix.lower() in {".docx",".xlsx"}:
        with ZipFile(p) as z:
            need(z.testzip() is None,"invalid Office file")
            for n in z.namelist():
                need(not TOKEN.search(z.read(n)), "inspect Office file "+p.name)
    elif p.suffix.lower()==".pdf":
        need(p.read_bytes().startswith(b"%PDF-"),"not PDF")
def archive(target,pairs):
    files=sorted(pairs,key=lambda t:t[1])
    seen=set()
    temp=target.with_suffix(".partial")
    with ZipFile(temp,"w",compression=ZIP_DEFLATED,compresslevel=6) as obj:
        for p,rel in files:
            inspect(p)
            need(not set(Path(rel).parts) & (BLOCK|{".."}),rel)
            n=target.stem+"/"+rel
            need(n.casefold() not in seen and not Path(rel).is_absolute(),"duplicate path "+n)
            seen.add(n.casefold())
            obj.write(p,n,compress_type=ZIP_STORED if p.suffix in {".exe",".zip"} else ZIP_DEFLATED)
    with ZipFile(temp) as z:
        need(len(z.namelist())==len(seen) and z.testzip() is None,"ZIP integrity")
        for p,rel in files:
            with z.open(target.stem+"/"+rel) as f:
                need(file_digest(f,"sha256").hexdigest()==sha(p),"ZIP mismatch "+p.name)
    os.replace(temp,target)
    print(target.name,len(files),target.stat().st_size,sha(target))
def source(dest,index):
    files={ROOT/f for f in index}
    files.update(ROOT/path for path in ("scripts/windows/README.md","desktop/windows/README.md",
                 "docs/v1/Windows试装实施台账.md","tests/fixtures/lighting/A-extracted.txt","tests/fixtures/lighting/B-extracted.txt",
                 "tests/fixtures/lighting/园区照明跟踪报告-A.pdf","tests/fixtures/lighting/园区照明跟踪报告-B.pdf"))
    # Include only the two platform trees and the relevant synthetic tests.
    for sub in ("scripts/windows_trial", "desktop/windows/tests","tests/windows"):
        files.update(p for p in (ROOT/sub).rglob("*") if p.is_file()
                     and not set(p.relative_to(ROOT).parts)&BLOCK and p.suffix in {".csproj",".py",".cs",".mjs",".html",".md"})
    files.update((ROOT/"tests").glob("*.py"))
    files.update((ROOT/"scripts").glob("check_*.mjs"))
    for p in QA.rglob("*"):
        if p.is_file() and p.suffix.lower() in {".html",".md",".txt",".json",".csv",".log",".auth",
                                                 ".png",".xlsx",".docx",".pdf"}:
            files.add(p)
    for rel,expected in index.items():
        need(sha(ROOT/rel)==expected,"source changed "+rel)
    archive(dest/CODE,[(f,f.relative_to(ROOT).as_posix()) for f in files])
def main(dest):
    index=read(LOGS/"source-index.json")
    audit=read(LOGS/"installer-audit.json")
    manifest=read(LOGS/"payload-files.json")
    need(len(index)==audit["sourceInputs"] and len(manifest["files"])==audit["stage"]["files"],"invalid input")
    need(all(audit[k]["allMatch"] for k in ("stage","Lite","Offline","installed")),"incomplete audit")
    installers={}
    for kind in ("Offline","Lite"):
        exe,=dest.glob("*-"+kind+".exe")
        need(audit[kind]["installer"]==[sha(exe),exe.stat().st_size],"installer mismatch")
        installers[kind]=exe
    checker=dest/"PapercheckCheck.exe"
    need(manifest["files"][checker.name]==[sha(checker),checker.stat().st_size],"wrong checker")
    need(manifest["files"]["欢迎使用.html"][0]==sha(dest/"欢迎使用.html"),"wrong welcome file")
    # The source tree keeps the installer welcome page beside the NSIS script.
    # The end-user kit puts both pages together so Explorer opens them offline.
    guide=(ROOT/"scripts/windows_trial/试装与反馈.html").read_bytes()
    link='href="../windows/欢迎使用.html"'.encode()
    need(guide.count(link)==1,"trial welcome link")
    (dest/"试装与反馈.html").write_bytes(guide.replace(link,'href="欢迎使用.html"'.encode()))
    samples=sorted(p for p in (dest/"试用材料").iterdir() if p.suffix.lower() in {".docx",".pdf"})
    need(len(samples)==5,"trial samples")
    for p in samples:
        need(sha(p)==SAMPLE_SHA256.get(p.name),"trial sample drift")
    source(dest,index)
    base=[dest/"试装与反馈.html",dest/"欢迎使用.html",checker,dest/"使用前请读.txt",*samples]
    internal=[installers["Offline"],*base]
    note=dest/"SHA256-Offline.txt"
    note.write_text(sums(internal,dest),encoding="utf-8")
    pairs=[(p,p.relative_to(dest).as_posix()) for p in [*internal,note]]
    pairs.append((dest/CODE,"配套资料/"+CODE))
    pairs.append((QA/"实机验收清单.csv","配套资料/实机验收清单.csv"))
    archive(dest/BUNDLE,pairs)
    for target in (dest/BUNDLE,dest/CODE):
        target.with_suffix(".zip.sha256").write_text(sums([target],dest),encoding="utf-8")
    summary=dict(build=manifest["build"],version=manifest["service"],platform=manifest["architecture"],
                 intendedFor="Windows 11 x64",trial=True,nativeWindowsValidation="pending",
                 signing="internal self-signed test certificate, no trusted timestamp",
                 certificateSHA256=manifest["certificateSHA256"],installerAudit=audit,
                 vcRuntime="Microsoft Visual C++ x64 prerequisite installed separately",
                 files={p.name:{"bytes":p.stat().st_size,"sha256":sha(p)}
                        for p in [dest/BUNDLE,dest/CODE,checker,*installers.values()]})
    (dest/"manifest.json").write_text(json.dumps(summary,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    all_files=[p for p in dest.rglob("*") if p.is_file() and p.name not in {"SHA256SUMS",".DS_Store"}]
    for p in all_files:
        inspect(p)
    (dest/"SHA256SUMS").write_text(sums(all_files,dest),encoding="utf-8")
if __name__=="__main__":
    os.umask(0o077)
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("destination",type=Path)
    main(cli.parse_args().destination.resolve())
