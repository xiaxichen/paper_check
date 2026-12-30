"""Offline, separate trial for each architecture. All variant changes stay in the temporary stage."""
import argparse
import json
import os
from pathlib import Path
import platform
import plistlib
import shutil
import subprocess
import sys
import tempfile

import package

ROOT = package.ROOT
HERE = Path(__file__).resolve().parent
NAME = "文档自查·覆盖引导试用"
BUNDLE, BUILD = "local.papercheck.coverageGuideTrial", "3035"
SUPPORT = "PapercheckCoverageGuideTrial"
KEYCHAIN = BUNDLE + ".review.v1"
ARCH = "arm64"
require = package.require


def native_inputs(cache):
    """Verify only the native artifacts. No downloader or installer."""
    spec = package.LOCK["architectures"][ARCH]
    names = [spec["pythonArchive"], *spec["wheels"], *package.LOCK["common"]]
    result = {}
    for name in names:
        pin = package.LOCK["artifacts"][name]
        path = cache / name
        require(Path(name).name == name and path.is_file() and not path.is_symlink()
                and path.stat().st_size == pin["size"] and package.digest(path) == pin["sha256"],
                f"缺少已锁定的离线依赖或校验失败 {name}")
        result[name] = path
    return result


def inputs():
    sources = [*package.sources(), Path(__file__).resolve(), HERE / "CoverageTrialCheck.swift"]
    return {str(path.relative_to(ROOT)): package.digest(path) for path in sources}


def git_commit(hashes):
    """Require exact Git blobs for every product input, including untracked additions."""
    from hashlib import sha256
    from io import BytesIO
    commit = package.run("git","rev-parse","--verify","HEAD^{commit}",cwd=ROOT).strip()
    require(len(commit) in (40,64) and all(c in "0123456789abcdef" for c in commit),
            "未找到可核验的 Git 提交")
    keys = list(hashes)
    require(all("\n" not in name for name in keys), "源码路径无效")
    payload = "".join(f"{commit}:{name}\n" for name in keys).encode()
    result = subprocess.run(["git","cat-file","--batch"],input=payload,cwd=ROOT,
                            stdout=subprocess.PIPE,check=True)
    stream = BytesIO(result.stdout)
    for key in keys:
        fields = stream.readline().split()
        require(len(fields)==3 and fields[1]==b"blob",f"构建输入尚未提交 {key}")
        content = stream.read(int(fields[2]))
        require(stream.read(1)==b"\n" and sha256(content).hexdigest()==hashes[key],
                f"构建输入与 Git 提交不一致 {key}")
    require(not stream.read(), "Git 校验未完整结束")
    return commit


def rewrite(path, edits):
    source = path.read_text()
    for before, after, count in edits:
        require(source.count(before) == count, f"{path.name} 已更新，请核对试用版配置")
        source = source.replace(before, after)
    path.write_text(source)


def stage(work, assets, hashes):
    native = work / "scripts/macos"
    for relative, expected in hashes.items():
        if relative.startswith(("scripts/macos/", "scripts/ocr/")):
            package.copy(ROOT / relative, work / relative, relative.endswith(".sh"))
            require(package.digest(work / relative) == expected, "构建时桌面端源码发生变化")
    rewrite(native / "Service.swift", [
        ('support.appendingPathComponent("Papercheck",', f'support.appendingPathComponent("{SUPPORT}",', 1),
        ("Application Support/Papercheck ", f"Application Support/{SUPPORT} ", 1),
        ("port: UInt16 = 8765", "port: UInt16 = 0", 2),
    ])
    rewrite(native / "Desktop.swift", [
        ('["local.papercheck.workbench", "local.papercheck.desktop"]', f'["{BUNDLE}"]', 1),
    ])
    for filename in ("ReviewPage.swift", "Desktop.swift", "Service.swift"):
        path = native / filename
        path.write_text(path.read_text().replace("文档自查", NAME))
    app = work / package.APP
    spec = package.LOCK["architectures"][ARCH]
    with tempfile.TemporaryDirectory(dir=work) as tmp:
        base = package.unpack_python(assets[spec["pythonArchive"]], Path(tmp))
        wheels = [assets[f] for f in package.LOCK["common"] + spec["wheels"]]
        # install_python requires a stage directory and checks every product
        # file against the captured digest. Build the Python tree separately.
        runtime = package.install_python(work / "payload", base, wheels, hashes)
    packages = runtime / "lib/python3.12/site-packages"
    rewrite(packages / "server/model_settings.py", [
        ('_SERVICE = b"local.papercheck.review.v1"', f'_SERVICE = b"{KEYCHAIN}"', 1),
    ])
    rewrite(packages / "frontend/index.html", [
        ("<title>文档自查</title>", f"<title>{NAME}</title>", 1),
        ("<strong>文档自查</strong>", f"<strong>文档自查<small>试用版 {BUILD}</small></strong>", 1),
    ])
    with (packages / "frontend/styles.css").open("a") as css:
        css.write("\n.brand strong small {display:block;font-size:11px;margin-top:3px;color:var(--accent)}\n")
    info = native / "Info.plist"
    metadata = plistlib.loads(info.read_bytes())
    metadata.update(CFBundleIdentifier=BUNDLE, CFBundleName=NAME, CFBundleDisplayName=NAME,
                    CFBundleVersion=BUILD, PapercheckRuntime="embedded")
    info.write_bytes(plistlib.dumps(metadata))
    changes = {str(p.relative_to(work if p.is_relative_to(native) else packages)): package.digest(p)
               for p in [*native.glob("*.swift"), info, packages / "server/model_settings.py",
                         packages / "frontend/index.html", packages / "frontend/styles.css"]}
    subprocess.run([native / "build.sh", "--stage", app, ARCH], check=True)
    for component in ("python", "Licenses"):
        (work / "payload/Contents/Resources" / component).rename(app / "Contents/Resources" / component)
    return app.rename(work / (NAME + ".app")), changes


def verify(work, app, hashes, changes, *, commit=None):
    native = package.seal_native(app, ARCH)
    runtime = app / "Contents/Resources/python"
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "en_US.UTF-8",
           "HOME": str(work / "home"), "CFFIXED_USER_HOME": str(work / "home"),
           "TMPDIR": str(work / "tmp") + "/"}
    for key in ("HOME", "TMPDIR"):
        Path(env[key]).mkdir(mode=0o700)
    report = json.loads(package.run(runtime / "bin/python3.12", "-IB", HERE / "runtime_check.py",
                                    cwd=work, env=env))
    require(report["packages"] == package.LOCK["packages"] and report["architecture"] == ARCH
            and report["python"] == package.LOCK["python"], "内置运行时校验失败")
    info = app / "Contents/Info.plist"
    metadata = plistlib.loads(info.read_bytes())
    metadata["PapercheckRelease"] = report["service"]
    if commit:
        metadata["PapercheckCommit"] = commit
    info.write_bytes(plistlib.dumps(metadata))
    package.run("plutil", "-lint", info)
    manifest = {"name": NAME, "bundle": BUNDLE, "build": BUILD, "architecture": ARCH,
                "signing": "local ad-hoc", "support": SUPPORT, "credentialService": KEYCHAIN,
                "port": 0, "sourceSHA256": hashes, "variantSHA256": changes,
                "native": native, "runtime": report}
    if commit:
        manifest["gitCommit"] = commit
    (app / "Contents/Resources/build.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
    package.run("codesign", "--force", "--sign", "-", "--timestamp=none", app)
    package.run("codesign", "--verify", "--deep", "--strict", app)
    private = [os.fsencode(p) for p in (ROOT, Path.home(), work)]
    for path in app.rglob("*"):
        require(not path.is_symlink(), "应用内发现符号链接")
        if path.is_file():
            data = path.read_bytes()
            require(not any(prefix in data for prefix in private)
                    and path.suffix not in {".pyc", ".pth", ".env", ".key", ".pem"}
                    and not {"__pycache__", "data-user", ".venv"} & set(path.parts),
                    f"应用内发现非预期文件或构建机路径 {path.name}")
    swift = work / "scripts/macos"
    host = work / "TrialCheck"
    package.run("xcrun", "swiftc", "-target", f"{ARCH}-apple-macos13.0", "-parse-as-library",
                "-D", "EMBEDDED_RUNTIME", "-module-cache-path", work / "cache",
                swift / "Service.swift", swift / "ReviewPage.swift", HERE / "CoverageTrialCheck.swift", "-o", host)
    subprocess.run([host], cwd=work, env=env, check=True, timeout=70)
    require(not (work / "home/Library/Application Support/Papercheck").exists(), "试用数据目录校验失败")
    print(f"已核验 {len(native)} 个原生文件，内置服务 {report['service']}，本机临时签名有效")


def main():
    global ARCH
    parser = argparse.ArgumentParser(description="本机离线生成隔离版文档自查，无需安装或发布")
    parser.add_argument("--cache", type=Path, help="只读访问已锁定的离线依赖")
    parser.add_argument("--check", action="store_true", help="仅在临时目录构建并验证")
    parser.add_argument("--output", type=Path, default=ROOT / f"outputs/审查覆盖试用-{BUILD}")
    parser.add_argument("--arch", choices=package.TARGETS, default="arm64")
    parser.add_argument("--require-git", action="store_true",
                        help="核对 Git 提交中的全部构建输入，并将提交号写入应用清单")
    args = parser.parse_args()
    require(sys.platform == "darwin" and platform.machine() == ARCH, "请使用 Apple 芯片 Mac 构建")
    ARCH = args.arch
    os.umask(0o077)
    cache = args.cache or ROOT / ".macos-release-cache"
    if not args.cache and not cache.exists() and (ROOT / ".git").is_file():
        common = package.run("git", "rev-parse", "--path-format=absolute", "--git-common-dir", cwd=ROOT)
        cache = Path(common).parent / ".macos-release-cache"
    output = args.output.absolute() / (NAME + ".app")
    if not args.check:
        require(output.resolve() == output and output.is_relative_to(ROOT / "outputs")
                and not output.exists(), "请在工作树 outputs 内另选一个尚无同名试用包的目录")
    assets = native_inputs(cache)
    hashes = inputs()
    commit = git_commit(hashes) if args.require_git else None
    with tempfile.TemporaryDirectory(prefix="papercheck-release.", dir="/private/tmp") as tmp:
        work = Path(tmp)
        app, changes = stage(work, assets, hashes)
        verify(work, app, hashes, changes, commit=commit)
        if commit:
            require(git_commit(inputs())==commit, "构建期间 Git 版本发生变化，请使用同一提交重建")
        if not args.check:
            require(hashes == inputs(), "构建期间产品源码发生变化，请重新构建")
            output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".trial-", dir=output.parent) as dest:
                staged = shutil.copytree(app, Path(dest) / app.name)
                package.run("codesign", "--verify", "--deep", "--strict", staged)
                require(not output.exists() and not output.is_symlink(), "目标应用已存在")
                staged.rename(output)
            print(output)


if __name__ == "__main__":
    main()
