"""Common checks for the installed ZIP and hidden WebKit tests on macOS."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
MAC = HERE.parents[1] / "scripts/macos"
PYTHON = "Contents/Resources/python/bin/python3.12"
ARCHES = {"arm64", "x86_64"}
MACH_MAGIC = {value.to_bytes(4, order)
              for value in (0xFEEDFACE, 0xFEEDFACF, 0xCAFEBABE, 0xCAFEBABF)
              for order in ("big", "little")}


def machine_info(python, work, env, expected, prefix=()):
    # Query sysctl inside the tested process. A separate sysctl executable could
    # run in a different architecture than the embedded interpreter.
    probe = """
import ctypes, errno, json, platform
libc = ctypes.CDLL(None, use_errno=True)
def flag(name):
    value = ctypes.c_int()
    size = ctypes.c_size_t(ctypes.sizeof(value))
    if libc.sysctlbyname(name, ctypes.byref(value), ctypes.byref(size), None, 0):
        err = ctypes.get_errno()
        if err == errno.ENOENT:  # Intel Macs may lack these keys.
            return False
        raise OSError(err, name)
    assert value.value in (0, 1)
    return bool(value.value)
print(json.dumps([platform.machine(), flag(b"hw.optional.arm64"), flag(b"sysctl.proc_translated")]))
"""
    result = subprocess.check_output([*prefix, python, "-IB", "-c", probe], env=env, cwd=work, timeout=30)
    actual, arm_host, translated = json.loads(result)
    host = "arm64" if arm_host else "x86_64"
    assert actual == expected and actual in ARCHES, (actual, expected)
    assert host == actual and not translated or (host, actual, translated) == ("arm64", "x86_64", True)
    mode = "rosetta" if translated else "native"
    print(f"macOS host={host} target={expected} execution={mode}", flush=True)
    return {"architecture": actual, "targetArchitecture": expected, "hostArchitecture": host,
            "executionMode": mode}


def native_files(app):
    """Scan the copy independently of manifest paths and executable bits."""
    for path in app.rglob("*"):
        assert not path.is_symlink(), path
        if path.is_file():
            with path.open("rb") as source:
                magic = source.read(4)
            if magic in MACH_MAGIC or path.stat().st_mode & 0o111 or path.suffix in {".so", ".dylib"}:
                yield path.relative_to(app).as_posix()


def check_arch(path, target):
    arches = subprocess.check_output(["/usr/bin/lipo", "-archs", path], text=True).split()
    assert arches == [target], (path.name, arches, target)


def check_native(app, manifest):
    target = manifest["architecture"]
    files = set(native_files(app))
    assert {"Contents/MacOS/Papercheck", "Contents/MacOS/PapercheckOCR", PYTHON} <= files
    assert files == set(manifest["native"]), files.symmetric_difference(manifest["native"])
    for name in sorted(files):
        path = app / name
        entry=manifest["native"][name]
        slices=entry.get("slices",{target:entry["minOS"]})
        if "slices" in entry:
            assert name=="Contents/MacOS/PapercheckOCR" and target=="x86_64"
            assert set(slices)==ARCHES and slices[target]==entry["minOS"]
            actual = subprocess.check_output(["/usr/bin/lipo","-archs",path],text=True).split()
            assert sorted(actual)==sorted(ARCHES)
        else:
            check_arch(path,target)
        for cpu,declared in slices.items():
            commands = subprocess.check_output(["/usr/bin/otool", "-arch", cpu, "-l", path], text=True)
            minimums = []
            for section in re.split(r"Load command \d+\n", commands)[1:]:
                if re.search(r"\bcmd LC_BUILD_VERSION\b", section):
                    assert re.search(r"\bplatform (?:1|MACOS)\b", section), name
                    minimums.append(re.search(r"\bminos ([\d.]+)", section)[1])
                elif re.search(r"\bcmd LC_VERSION_MIN_MACOSX\b", section):
                    minimums.append(re.search(r"\bversion ([\d.]+)", section)[1])
            assert minimums == [declared], (name, minimums)
            assert tuple(map(int, minimums[0].split("."))) <= (13, 0, 0), (name, minimums)
        subprocess.run(["/usr/bin/codesign","--verify","--strict","--all-architectures",path],check=True)
    return len(files)


def check_bundle(app, manifest, work, env, prefix=()):
    assert not sys.flags.optimize
    target, build = manifest["architecture"], manifest["build"]
    release = manifest["runtime"]["service"]
    assert target in ARCHES and re.fullmatch(r"[1-9]\d*", build)
    assert re.fullmatch(r"\d+\.\d+\.\d+(?:-rc\.\d+)?", release)
    assert manifest["name"] == f"Papercheck-{release}-{build}-macos-{target}"
    assert manifest["runtime"].get("architecture", "arm64") == target
    plist = plistlib.loads((app / "Contents/Info.plist").read_bytes())
    assert plist["CFBundleShortVersionString"] == manifest["version"] == release.partition("-")[0]
    assert plist["CFBundleVersion"] == build and plist["PapercheckRelease"] == release
    assert plist["CFBundleIdentifier"] == manifest["bundle"]
    assert plist["LSMinimumSystemVersion"] == manifest["minOS"] == "13.0"
    assert plist["PapercheckRuntime"] == "embedded"
    subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", app], check=True, env=env)
    count = check_native(app, manifest)
    info = machine_info(app / PYTHON, work, env, target, prefix)
    return {**info, "release": release, "buildNumber": build, "nativeFilesVerified": count,
            "minOS": manifest["minOS"], "manifestSHA256": hashlib.sha256(
                (app / "Contents/Resources/build.json").read_bytes()).hexdigest()}


def qa_app(app, work, env, sources):
    if app:
        installed = work / "Trial.app"
        subprocess.run(["/usr/bin/ditto", app.resolve(), installed], check=True, env=env, timeout=120)
        manifest = json.loads((installed / "Contents/Resources/build.json").read_text())
        assert all(manifest["sourceSHA256"][k] == v for k, v in sources.items() if not k.startswith("tests/"))
        info = check_bundle(installed, manifest, work, env)
        info.update(runtime="embedded", build=manifest["build"])
    else:
        installed = None
        info = machine_info(sys.executable, work, env, platform.machine())
        info.update(runtime="workspace", build=None)
    info["macOS"] = platform.mac_ver()[0]
    return installed, info


def compile_host(binary, target, env):
    work = binary.parent
    command = ["xcrun", "swiftc", "-target", target + "-apple-macos13.0",
               "-warnings-as-errors", "-strict-concurrency=complete", "-parse-as-library",
               "-module-cache-path", work / "swift-cache", MAC / "Service.swift", MAC / "ReviewPage.swift",
               HERE / (binary.name + ".swift"), "-o", binary]
    subprocess.run(command, check=True, cwd=work, env=env, timeout=160)
    check_arch(binary, target)


def options():
    if sys.platform != "darwin" or sys.flags.optimize:
        raise SystemExit("请在 macOS 使用启用断言的 Python 运行验收。")
    parser = argparse.ArgumentParser()
    parser.add_argument("--app", type=Path)
    parser.add_argument("--proof", action="store_true", help="保存到独立的临时目录")
    parser.add_argument("--proof-dir", type=Path, help="保存到指定的新目录，隐含 --proof")
    args = parser.parse_args()
    if args.proof_dir is not None:
        if os.path.lexists(args.proof_dir):
            parser.error("--proof-dir 必须指定新目录")
        args.proof = True
    return args


def save_proof(work, name, info, proof_dir):
    identity = f"{info['release']}-{info['build']}" if info["build"] else "workspace"
    command = f"papercheck/.venv/bin/python -IB tests/macos/verify_{name}.py --proof"
    if info["build"]:
        command += f" --app <{identity}-{info['targetArchitecture']} application>"
    info["command"] = command
    proof = work / "proof"
    (proof / f"{name}.json").write_text(json.dumps(info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if proof_dir is None:
        prefix = f"papercheck-{identity}-{info['targetArchitecture']}-{name}."
        proof_dir = Path(tempfile.mkdtemp(prefix=prefix, dir="/private/tmp"))
    else:
        proof_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
    for path in proof.iterdir():
        shutil.copyfile(path, proof_dir / path.name)
    print(f"验收记录 {proof_dir.resolve()}")
