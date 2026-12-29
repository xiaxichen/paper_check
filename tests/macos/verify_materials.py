"""Hidden macOS intake test with production bridge, private service, and synthetic files.

Run papercheck/.venv/bin/python -IB tests/macos/verify_materials.py [--app PATH] [--proof] [--proof-dir NEW].
No Desktop.swift, system panels, Finder, notification centre, or model session.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile

from docx import Document
from openpyxl import Workbook
import pymupdf

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
MAC = ROOT / "scripts/macos"
sys.path.insert(0, str(HERE))
from qa_support import compile_host, options, qa_app, save_proof


def hashes():
    web = ROOT / "papercheck/frontend"
    server = ROOT / "papercheck/server"
    files = [MAC / "Service.swift", MAC / "ReviewPage.swift", HERE / "Materials.swift", Path(__file__),
             HERE / "qa_support.py",
             *sorted(web.glob("*.js")), *sorted(web.glob("*.css")), web / "index.html",
             *(server / name for name in ("app.py", "workspace.py", "material_batches.py",
                                         "materials.py", "material_read.py", "store.py","workspace_archive.py",
                                         "project_library.py","project_outputs.py"))]
    return {str(p.resolve().relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}


def sample(work):
    for name in ("home", "tmp", "papercheck", "proof", "合成资料", "备用目录"):
        (work / name).mkdir(mode=0o700)
    for name in ("server", "frontend", ".venv"):
        (work / "papercheck" / name).symlink_to(ROOT / "papercheck" / name)
    source = work / "合成资料"
    for label, code, n in (("甲", "ALP-101", 31), ("乙", "BET-202", 47)):
        group = source / label
        group.mkdir()
        doc = Document()
        doc.add_heading(f"{code} 研究报告", level=1)
        doc.add_paragraph(f"研究编号 {code}。本研究共纳入 {n} 人，详见 {code} 附表.xlsx。")
        doc.save(group / f"{code} 报告.docx")
        book = Workbook()
        book.active.append(["研究编号", "入组人数"])
        book.active.append([code, n])
        book.save(group / f"{code} 附表.xlsx")
        book.close()
    (source / "说明.txt").write_text("工作目录与文件夹导入验证，仅使用合成样例。", encoding="utf-8")
    with zipfile.ZipFile(work / "合成资料.zip", "w", compression=zipfile.ZIP_DEFLATED) as package:
        for p in sorted(source.rglob("*")):
            if p.is_file():
                package.write(p, "压缩材料/" + p.relative_to(source).as_posix())
    return {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in source.rglob("*") if p.is_file()}


def verify(work, keep, app=None, proof_dir=None):
    initial = hashes()
    files = sample(work)
    home = str(work / "home")
    env = dict(HOME=home, CFFIXED_USER_HOME=home, TMPDIR=str(work / "tmp") + "/",
               LANG="en_US.UTF-8", PATH="/usr/bin:/bin:/usr/sbin:/sbin")
    installed, runtime = qa_app(app, work, env, initial)
    args = [work / "Materials", work]
    compile_host(args[0], runtime["targetArchitecture"], env)
    if app:
        args.append(installed)
    run = subprocess.run(args, cwd=work, env=env, timeout=95, text=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
    print(run.stdout, end="", flush=True)
    run.check_returncode()
    checks = [line[5:] for line in run.stdout.splitlines() if line.startswith("PASS ")]
    assert len(checks) == 10 and not any("/private/" in line or "/Users/" in line for line in checks)
    storage = work / ("support/Papercheck" if app else "papercheck/data-user")
    registry = json.loads((storage / "projects.json").read_text())
    projects = {p["name"]: p["directory"] for p in registry.values()}
    assert projects == {"合成项目甲": "", "合成项目乙": str(work / "备用目录")}
    copies = work / "备用目录/项目资料"
    original = work / "合成资料/甲"
    assert sorted(p.name for p in copies.iterdir())==sorted(p.name for p in original.iterdir())
    assert all(p.read_bytes()==(original/p.name).read_bytes() for p in copies.iterdir())
    assert not (storage / "model-profiles.json").exists()
    assert not any(p.name == "tasks.json" or p.suffix in {".docx", ".xlsx", ".pdf", ".zip"}
                   for p in storage.rglob("*"))
    assert not list((work / "tmp").glob("papercheck-materials-*"))
    assert all(hashlib.sha256(p.read_bytes()).hexdigest() == digest for p, digest in files.items())
    # Check the save-panel wiring in addition to the live per-project workFolder
    # assertion. No NSSavePanel is ever displayed and no export is triggered.
    bridge = (MAC / "ReviewPage.swift").read_text()
    for method in ("pickWorkspace", "selectMaterials", "selectDestination"):
        body = bridge.split("func " + method + "(", 1)[1].split("\n    }", 1)[0]
        assert "workFolder" in body and "panel.directoryURL" in body, method
    screenshots = sorted((work / "proof").glob("*.png"))
    assert len(screenshots) == 7
    for path in screenshots:
        bitmap = pymupdf.Pixmap(str(path))
        assert bitmap.width > 400 and bitmap.height > 180
        assert min(bitmap.samples[::107]) < 155 and max(bitmap.samples[::107]) > 225, path.name
    assert hashes() == initial, "Source changed while testing. Rerun against a stable revision."
    report = {**runtime,
              "service": "private child on random loopback port", "isolatedHome": True,
              "hiddenWKWebView": True, "nativePanelAnswers": "synthetic URLs and cancellation",
              "documentVisibility": "simulated when necessary for offscreen first-use tour",
              "previewEntries": ["工作目录", "ZIP", "多选", "webkitdirectory"],
              "reportsPerPreview": 2, "referencesPerReport": 1, "releasedPreviews": 5,
              "submittedReviews": 0, "configuredModels": 0, "modelRequests": 0,
              "submissions":2,"submittedMaterials":2,"beforeReview":True,
              "saveDirectoryCheck": "live workFolder state and static panel wiring only",
              "checks": checks, "screenshots": [p.name for p in screenshots], "sourceSHA256": initial}
    if app:
        subprocess.run(["codesign","--verify","--strict","--deep",installed],check=True)
    if keep:
        save_proof(work, "materials", report, proof_dir)
    print("PASS 仅合成文件与隔离项目，无审查任务、预览残留或模型记录")


if __name__ == "__main__":
    os.umask(0o077)
    opts = options()
    with tempfile.TemporaryDirectory(prefix="papercheck-materials.", dir="/private/tmp") as tmp:
        verify(Path(tmp), opts.proof, opts.app, opts.proof_dir)
