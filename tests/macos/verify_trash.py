"""Drive the desktop recycle bin with temporary material, history and archives.

papercheck/.venv/bin/python -IB tests/macos/verify_trash.py [--app PATH] [--proof] [--proof-dir NEW]
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import pymupdf

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from qa_support import compile_host, options, qa_app, save_proof
from verify_abc import ROOT, digest, seed, sources as abc_sources


def sources():
    hashes = abc_sources()
    del hashes["tests/macos/VerifyABC.swift"]
    for path in (HERE / "Trash.swift", Path(__file__).resolve()):
        hashes[path.relative_to(ROOT).as_posix()] = digest(path)
    return hashes


def fingerprint(work, project):
    """Protect external originals, all material revisions and every Word / Excel export."""
    files = {}
    for folder in (work / "first", work / "second", project / "项目资料", project / "审查结果"):
        assert folder.is_dir() and not folder.is_symlink()
        for path in folder.rglob("*"):
            assert not path.is_symlink()
            if path.is_file():
                stat = path.stat()
                files[path] = digest(path), stat.st_mtime_ns, stat.st_mode, stat.st_ino
    return files


def verify(work, keep, app, proof_dir=None):
    initial = sources()
    for name in ("home", "tmp", "proof"):
        (work / name).mkdir(mode=0o700)
    home = str(work / "home")
    env = dict(HOME=home, CFFIXED_USER_HOME=home, TMPDIR=str(work / "tmp") + "/",
               PATH="/usr/bin:/bin:/usr/sbin:/sbin", LANG="en_US.UTF-8")
    args = [work / "Trash", work]
    installed, runtime = qa_app(app, work, env, initial)
    if app:
        args.append(installed)
        storage = work / "support/Papercheck"
    else:
        storage = work / "papercheck/data-user"
        storage.parent.mkdir()
        for name in ("server", "frontend", ".venv"):
            (storage.parent / name).symlink_to(ROOT / "papercheck" / name)
    storage.mkdir(mode=0o700, parents=True)
    project, _ = seed(work, storage, installed)
    private = storage / "projects/abc"
    assert set(json.loads((storage / "projects.json").read_text())) == {"abc"}
    assert len(json.loads((private / "tasks.json").read_text())) == 6
    frozen = fingerprint(work, project)
    index_path = project / ".papercheck/index.json"
    index = json.loads(index_path.read_text())
    assert len(index["materials"]) == 4 and len(index["results"]) == 8
    assert len([p for p in frozen if p.is_relative_to(project / "审查结果")]) == 16
    assert len([p for p in frozen if p.is_relative_to(project / "项目资料")]) >= 5
    assert len([p for p in frozen if not p.is_relative_to(project)]) == 4
    print("PASS 临时项目已归档六份逐稿清单和两份互查清单，预置服务已退出", flush=True)
    compile_host(args[0], runtime["targetArchitecture"], env)
    run = subprocess.run(args, text=True, cwd=work, env=env, timeout=135,
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
    print(run.stdout, end="", flush=True)
    run.check_returncode()
    checks = [line[5:] for line in run.stdout.splitlines() if line.startswith("PASS ")]
    assert len(checks) == 8 and all("/private/" not in line and "/Users/" not in line for line in checks)
    assert frozen == fingerprint(work, project), "An original, archived revision or published result changed."
    final = json.loads(index_path.read_text())
    assert final["results"] == index["results"] and final["revision"] > index["revision"]
    # A purged catalog entry no longer carries a restoration token. All of its
    # archived revisions remain mapped, so a later import cannot revive an old copy.
    index["materials"]["项目资料/附表.xlsx"]["removed"] = None
    assert final["materials"] == index["materials"]
    assert json.loads((storage / "projects.json").read_text()) == {} and not private.exists()
    assert not any(storage.glob(".trash-purge-*"))
    assert not (storage / "model-profiles.json").exists()
    screenshots = sorted((work / "proof").glob("*.png"))
    assert len(screenshots) == 10
    for png in screenshots:
        image = pymupdf.Pixmap(str(png))
        assert image.width >= 740 and image.height >= 500, png.name
        pixels = image.samples[::113]
        assert min(pixels) < 125 and max(pixels) > 225, png.name
    if app:
        subprocess.run(["codesign", "--verify", "--strict", "--deep", installed], check=True, env=env)
    current = sources()
    changed = sorted(k for k in set(initial) | set(current) if initial.get(k) != current.get(k))
    assert not changed, ("Source changed during test, rerun against a stable revision.", changed)
    if keep:
        info = {
            **runtime,
            "isolatedHome": True, "hiddenWKWebView": True, "privateLoopbackServices": 2,
            "seed": "rules-only HTTP, 6 reports and 2 comparisons", "checks": checks,
            "modelRequests": 0, "newReviewsDuringCleanup": 0, "unchangedFiles": len(frozen),
            "archivedExports": {"docx": 8, "xlsx": 8}, "privateProjectRemoved": True,
            "rightClick": "AppKit NSEvent in hidden window with trusted WebKit contextmenu",
            "nativeRightClicks": 5, "purgedReviews": 2, "purgedMaterials": 1,
            "archiveIndexResultsUnchanged": True,
            "viewports": [[1280, 900], [740, 500]],
            "screenshots": {p.name: digest(p) for p in screenshots}, "sourceSHA256": initial,
        }
        save_proof(work, "trash", info, proof_dir)
    print(f"PASS 隔离项目和清空暂存目录已移除，{len(frozen)} 份样例原稿、各版材料与导出文件保持原样")


if __name__ == "__main__":
    os.umask(0o077)
    cli = options()
    with tempfile.TemporaryDirectory(prefix="papercheck-trash.", dir="/private/tmp") as tmp:
        verify(Path(tmp), cli.proof, cli.app, cli.proof_dir)
