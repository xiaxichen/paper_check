"""Verify read-only evidence navigation in the production Mac web view.

papercheck/.venv/bin/python -IB tests/macos/verify_office.py [--app PATH] [--proof] [--proof-dir NEW]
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
    for path in (HERE / "OfficePreview.swift", Path(__file__).resolve()):
        hashes[path.relative_to(ROOT).as_posix()] = digest(path)
    return hashes


def fingerprint(project, storage):
    """Include all snapshots, saved results, supplied materials and published files."""
    data = storage / "projects/abc"
    result = {}
    for folder in (project / "项目资料", project / "审查结果", data / "snapshots", data / "results"):
        files = [p for p in folder.rglob("*") if p.is_file()]
        assert files, folder.name
        for path in files:
            stat = path.stat()
            result[path] = digest(path), stat.st_mtime_ns, stat.st_mode, stat.st_ino
    return result


def check_highlight(png, box):
    """Check the actual screenshot inside the selected paragraph or cell."""
    image = pymupdf.Pixmap(str(png))
    assert image.width >= 1150 and image.height >= 800
    x, y, width, height = box
    assert 0 <= x < x + width <= 1 and 0 <= y < y + height <= 1
    assert width * image.width > 65 and height * image.height > 15
    samples = []
    for i in range(1, 20):
        for j in range(1, 10):
            r, g, b = image.pixel(int((x + width * i / 20) * image.width),
                                  int((y + height * j / 10) * image.height))[:3]
            samples.append(r > 228 and g > 205 and g - b > 27)
    assert sum(samples) > len(samples) / 2, (png.name, "missing visible yellow highlight")


def verify(work, keep, app, proof_dir=None):
    initial = sources()
    for name in ("home", "tmp", "proof"):
        (work / name).mkdir(mode=0o700)
    home = str(work / "home")
    env = dict(HOME=home, CFFIXED_USER_HOME=home, TMPDIR=str(work / "tmp") + "/",
               PATH="/usr/bin:/bin:/usr/sbin:/sbin", LANG="en_US.UTF-8")
    args = [work / "OfficePreview", work]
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
    frozen = fingerprint(project, storage)
    print("PASS 隔离服务已用本地规则生成六份单稿、两组互查和两版附表，预置进程已退出", flush=True)
    compile_host(args[0], runtime["targetArchitecture"], env)
    run = subprocess.run(args, text=True, cwd=work, env=env, timeout=110,
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
    print(run.stdout, end="", flush=True)
    run.check_returncode()
    lines = run.stdout.splitlines()
    checks = [line[5:] for line in lines if line.startswith("PASS ")]
    assert len(checks) == 6 and all("/private/" not in line and "/Users/" not in line for line in checks)
    assert frozen == fingerprint(project, storage), "A snapshot, original or archived result changed"
    assert not (storage / "model-profiles.json").exists()
    screenshots = sorted((work / "proof").glob("*.png"))
    boxes = {line.split()[1]: json.loads(line.split(maxsplit=2)[2]) for line in lines if line.startswith("BOX ")}
    assert len(screenshots) == len(boxes) == 6
    for png in screenshots:
        check_highlight(png, boxes[png.stem])
    if app:
        subprocess.run(["codesign", "--verify", "--strict", "--deep", installed], check=True, env=env)
    assert sources() == initial, "Source changed during test, rerun against a stable revision."
    if keep:
        info = {
            **runtime,
            "isolatedHome": True, "hiddenWKWebView": True, "privateLoopbackServices": 2,
            "seed": "rules-only HTTP, 6 reports and 2 comparisons", "checks": checks,
            "duringPreview": {"modelRequests": 0, "uploads": 0, "newReviews": 0,
                              "unchangedFiles": len(frozen), "highlightColorsVerified": True},
            "screenshots": {p.name: digest(p) for p in screenshots}, "sourceSHA256": initial,
        }
        save_proof(work, "office", info, proof_dir)
    print(f"PASS 六张原生截图均可见目标高亮，{len(frozen)} 份原稿、快照和归档文件保持原样")


if __name__ == "__main__":
    os.umask(0o077)
    cli = options()
    with tempfile.TemporaryDirectory(prefix="papercheck-office.", dir="/private/tmp") as tmp:
        verify(Path(tmp), cli.proof, cli.app, cli.proof_dir)
