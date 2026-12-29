"""Build matched, independently signed Intel and Apple Silicon Mac applications."""
import argparse
import base64
from hashlib import sha256
from importlib import metadata
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PROJECT = ROOT / "papercheck"
TARGETS = ("arm64", "x86_64")
LABELS = {"arm64": "Apple 芯片", "x86_64": "Intel"}
LOCK = json.loads((HERE / "runtime.lock.json").read_text())
APP = "文档自查.app"
SYSTEM = ("/System/Library/", "/usr/lib/")


def require(ok, message):
    if not ok:
        raise SystemExit(message)


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def run(*args, **kwargs):
    return subprocess.run(args, check=True, text=True, stdout=subprocess.PIPE,
                          **kwargs).stdout.strip()


def copy(source, destination, executable=False):
    require(source.is_file() and not source.is_symlink(), f"只允许普通文件 {source.name}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)
    destination.chmod(0o700 if executable else 0o600)


def sources():
    """Allowlist product inputs. Never descend into project data, fixtures or model profiles."""
    for pattern in ("papercheck/server/*.py", "papercheck/server/ai/*.py",
                    "papercheck/frontend/*.js", "papercheck/frontend/*.css",
                    "papercheck/frontend/index.html", "scripts/ocr/VisionOCR.swift",
                    "scripts/macos/*.swift", "scripts/macos/Info.plist", "scripts/macos/build.sh",
                    "scripts/release/build.sh", "scripts/release/package.py",
                    "scripts/release/runtime_check.py", "scripts/release/runtime.lock.json",
                    "scripts/release/安装与回退.txt"):
        for path in sorted(ROOT.glob(pattern)):
            if path.name == "Smoke.swift":
                continue
            require(path.is_file() and path.resolve() == path, f"缺少常规源码文件 {path.name}")
            yield path


def select_file(p):
    package = p.parts[0]
    if p.name == "typing_extensions.py":
        return True
    if package == "pymupdf":
        # PyMuPDF's document/text/table/pixmap API is independent of its optional AI layout stack.
        return len(p.parts) == 2 and p.name not in {
            "__main__.py", "show_features.py", "features.py", "tgif.py", "_apply_pages.py",
        } and (p.suffix == ".py" or p.name in {
            "_mupdf.so", "_extra.so", "libmupdf.dylib", "libmupdfcpp.so"
        })
    if package == "lxml":
        return len(p.parts) == 2 and (p.name == "__init__.py" or
            (p.name.startswith(("etree.", "_elementpath.")) and p.suffix == ".so"))
    if package == "numpy":
        return (p.suffix in {".py", ".dylib", ".so"}
                and not {"tests", "f2py", "distutils", "_pyinstaller"} & set(p.parts)
                and "_tests." not in p.name)
    if package == "docx":
        return (p.suffix == ".py" or
                (p.parts[1:-1] == ("templates",) and p.suffix in {".docx", ".xml"}))
    return package in {"openpyxl", "et_xmlfile"} and p.suffix == ".py"


def install_distribution(dist, packages, notices):
    require(dist.version == LOCK["packages"][dist.name], f"{dist.name} 版本不符")
    dest = notices / dist.name
    for entry in dist.files:
        relative = Path(entry)
        if relative.is_absolute() or ".." in relative.parts or "__pycache__" in relative.parts:
            continue
        if relative.parts[0].endswith(".dist-info"):
            if relative.name in {"METADATA", "WHEEL"}:
                target = packages / relative
            elif ("licenses" in relative.parts or relative.name.startswith(("LICENCE", "COPYING", "AUTHORS"))):
                target = dest / Path(*relative.parts[1:])
            else:
                continue
        elif select_file(relative):
            target = packages / relative
        else:
            continue
        src = Path(entry.locate())
        require(src.resolve() == src and entry.hash and entry.hash.mode == "sha256",
                f"运行依赖缺少有效文件校验值 {entry}")
        actual = base64.urlsafe_b64encode(sha256(src.read_bytes()).digest()).rstrip(b"=").decode()
        require(actual == entry.hash.value, f"依赖文件与安装记录不符 {entry}")
        copy(src, target, relative.suffix in {".so", ".dylib"})
    require(dest.is_dir(), f"{dist.name} 缺少许可文件")


def prepare_inputs(cache, fetch=False, legacy=None):
    """Only use the exact releases in runtime.lock.json. No host packages leak in."""
    from urllib.parse import urlsplit, unquote
    require(set(LOCK["architectures"]) == set(TARGETS), "Mac 发布必须同时锁定 arm64 和 x86_64。")
    names = set(LOCK["common"])
    for spec in LOCK["architectures"].values():
        names.update([spec["pythonArchive"], *spec["wheels"]])
    require(set(LOCK["artifacts"]) == names, "运行时清单存在缺失或多余文件。")
    result = {}
    if fetch:
        cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    missing = []
    for name in sorted(names):
        pin = LOCK["artifacts"][name]
        url = urlsplit(pin["url"])
        require(url.scheme=="https" and url.netloc in ("github.com","files.pythonhosted.org")
                and Path(name).name==name and unquote(url.path.split("/")[-1])==name,
                f"依赖来源或名称不匹配 {name}")
        path = legacy if legacy and name==legacy.name else cache/name
        if not path.exists():
            if not fetch or path==legacy:
                missing.append(name)
                continue
            with tempfile.TemporaryDirectory(dir=cache) as tmp:
                download = Path(tmp)/name
                print(f"获取 {name}",flush=True)
                run("/usr/bin/curl","-q","--proto","=https","--proto-redir","=https",
                    "-fLsS","--max-time","240","--retry","2","-o",download,pin["url"])
                require(download.stat().st_size==pin["size"] and digest(download)==pin["sha256"],
                        f"下载内容未通过 SHA-256 校验 {name}")
                os.link(download, path)
        require(path.is_file() and not path.is_symlink() and path.stat().st_size == pin["size"]
                and digest(path)==pin["sha256"], f"缓存与发布锁定值不一致 {name}")
        result[name] = path
    require(not missing, "缺少已锁定的运行时文件。请先执行 scripts/release/build.sh --prepare-only --fetch "
            f'--cache "{cache}"\n' + "\n".join(missing))
    return result


def unpack_python(archive, directory):
    # Copy only regular files from the verified standalone archive. Omit all
    # interpreter alias symlinks. The private app always launches python3.12.
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar:
            if not member.isfile():
                continue
            path = Path(member.name)
            require(path.parts[:1] == ("python",) and ".." not in path.parts,
                    "Python 压缩包内路径无效")
            if not (path.parts[:3] == ("python","lib","python3.12") or
                    member.name in ("python/bin/python3.12","python/lib/libpython3.12.dylib")):
                continue
            dest = directory / path
            dest.parent.mkdir(parents=True,exist_ok=True)
            with tar.extractfile(member) as stream, dest.open("xb") as out:
                shutil.copyfileobj(stream,out)
    return directory/"python"


def install_python(app, base, wheels, inputs):
    resources = app / "Contents/Resources"
    runtime = resources / "python"
    stdlib = runtime / "lib/python3.12"
    packages = stdlib / "site-packages"
    notices = resources / "Licenses"
    copy(base / "bin/python3.12", runtime / "bin/python3.12", True)
    copy(base / "lib/libpython3.12.dylib", runtime / "lib/libpython3.12.dylib", True)
    copy(base / "lib/python3.12/LICENSE.txt", notices / "Python/LICENSE.txt")
    # This CPython build includes _ssl, _ctypes, pyexpat, zlib and the other used modules
    # in libpython itself. Keep a lib-dynload landmark for CPython path discovery.
    (stdlib / "lib-dynload").mkdir(parents=True)
    (stdlib / "lib-dynload/README.txt").write_text("Native modules are built into libpython.\n")
    excluded = {"__phello__", "__pycache__", "site-packages", "lib-dynload", "ensurepip",
                "venv", "idlelib", "tkinter", "turtle.py", "turtledemo", "lib2to3",
                "config-3.12-darwin", "pydoc_data", "test", "tests", "dbm", "curses"}
    std = base / "lib/python3.12"
    for current, directories, files in os.walk(std):
        directories[:] = [name for name in directories if name not in excluded]
        for name in files:
            if name.endswith(".py") and name not in excluded:
                path = Path(current) / name
                target = stdlib / path.relative_to(std)
                copy(path, target)
                if name.startswith("_sysconfigdata_"):
                    # The upstream archive records /install. Relocate that prefix
                    # at startup so moving the signed app keeps sysconfig valid.
                    data = target.read_text().replace("/install", "@PAPERCHECK_PREFIX@")
                    target.write_text(data + """
import sys as _sys
for _key, _value in build_time_vars.items():
    if isinstance(_value, str):
        build_time_vars[_key] = _value.replace('@PAPERCHECK_PREFIX@', _sys.base_prefix)
""")
    installed = set()
    for wheel in wheels:
        with tempfile.TemporaryDirectory(dir=app.parent) as unpacked:
            with zipfile.ZipFile(wheel) as archive:
                require(all(not Path(n).is_absolute() and ".." not in Path(n).parts
                            for n in archive.namelist()),"依赖包内路径无效")
                archive.extractall(unpacked)
            dist, = metadata.distributions(path=[unpacked])
            require(dist.name in LOCK["packages"] and dist.name not in installed,
                    f"非预期依赖或重复包 {dist.name}")
            install_distribution(dist, packages, notices)
            installed.add(dist.name)
    require(installed==set(LOCK["packages"]), "随包依赖不完整")
    for relative, expected in inputs.items():
        source = ROOT / relative
        if source.is_relative_to(PROJECT):
            target = packages / source.relative_to(PROJECT)
            copy(source, target)
            require(digest(target) == expected, f"构建期间源码变化 {relative}")
    return runtime


def macho(path, arch):
    text = run("otool", "-arch", arch, "-l", path)
    names = {}
    for section in re.split(r"Load command \d+\n", text)[1:]:
        command = re.search(r"\bcmd (LC_\w+)", section)[1]
        if command == "LC_BUILD_VERSION":
            require(re.search(r"\bplatform (1|MACOS)\b", section), f"平台不符 {path.name}")
            names["minOS"] = re.search(r"\bminos ([\d.]+)", section)[1]
        elif command == "LC_VERSION_MIN_MACOSX":
            names["minOS"] = re.search(r"\bversion ([\d.]+)", section)[1]
        elif command in ("LC_RPATH", "LC_ID_DYLIB", "LC_LOAD_DYLIB", "LC_LOAD_WEAK_DYLIB",
                         "LC_REEXPORT_DYLIB", "LC_LOAD_UPWARD_DYLIB"):
            value = re.search(r"(?:name|path) (.+?) \(offset", section)[1]
            names.setdefault(command, []).append(value)
    minimum = names.get("minOS")
    require(minimum and tuple(map(int, minimum.split("."))) <= (13, 0, 0),
            f"{path.name} 最低版本 {minimum} 超过 macOS 13.0")
    return names


def seal_native(app, arch):
    binaries = [p for p in sorted(app.rglob("*")) if p.is_file() and p.stat().st_mode & 0o111]
    audit = {}
    for path in binaries:
        arches = run("lipo", "-archs", path).split()
        require(arch in arches, f"{path.name} 缺少 {arch}")
        dual_ocr = arch=="x86_64" and path==app/"Contents/MacOS/PapercheckOCR"
        if dual_ocr:
            require(sorted(arches)==sorted(TARGETS),"Intel 的 OCR 组件须包含两种原生切片")
            other=macho(path,"arm64")
            require(not other.get("LC_ID_DYLIB") and all(
                link.startswith(SYSTEM) for k,links in other.items() if k not in {"minOS","LC_RPATH"}
                for link in links),"OCR 的 ARM 切片依赖不完整")
            require(all(p.startswith(("@loader_path","@executable_path",*SYSTEM))
                        for p in other.get("LC_RPATH",[])),"OCR 含构建机路径")
        elif len(arches) > 1:
            run("lipo", path, "-thin", arch, "-output", path)
            require(run("lipo","-archs",path)==arch, f"{path.name} 架构裁切失败")
        info = macho(path, arch)
        edits = []
        # Relocate library identifiers only. Never alter a deployment target or ABI.
        if info.get("LC_ID_DYLIB"):
            edits += ["-id", "@rpath/" + path.name]
        for search in info.get("LC_RPATH", []):
            if search.startswith("/opt/gfortran/"):
                edits += ["-delete_rpath", search]
        if edits:
            run("install_name_tool", *edits, path, stderr=subprocess.PIPE)
            info = macho(path, arch)
        rpaths = info.get("LC_RPATH", [])
        require(all(r.startswith(("@loader_path", "@executable_path", *SYSTEM))
                    for r in rpaths), f"{path.name} 含构建机搜索路径")
        local_dependencies = []
        for command, entries in info.items():
            if command in {"minOS", "LC_RPATH", "LC_ID_DYLIB"}:
                continue
            for link in entries:
                if link.startswith(SYSTEM):
                    continue
                choices = [link.replace("@rpath", r) for r in rpaths] if link.startswith("@rpath/") else [link]
                candidates = [Path(c.replace("@loader_path", str(path.parent))
                                   .replace("@executable_path", str(path.parent))).resolve()
                              for c in choices]
                dependencies = [c for c in candidates if c.is_relative_to(app) and c.is_file()]
                require(dependencies, f"{path.name} 依赖未打入应用 {link}")
                local_dependencies.append(dependencies[0].name)
        path.chmod(0o700)
        if path.name != "Papercheck":
            run("codesign", "--force", "--sign", "-", "--timestamp=none", path, stderr=subprocess.PIPE)
            run("codesign", "--verify", "--strict","--all-architectures", path)
        audit[str(path.relative_to(app))] = {"minOS": info["minOS"], "bundled": local_dependencies}
        if dual_ocr:
            audit[str(path.relative_to(app))]["slices"] = {arch:info["minOS"],"arm64":other["minOS"]}
    return audit


def archive(output, name, entries, epoch):
    # Keep POSIX modes, Unicode names and a common timestamp. Omit extended attributes
    # and Finder metadata; the signed resources are ordinary files.
    with zipfile.ZipFile(output, mode="x") as z:
        for source in entries:
            info = zipfile.ZipInfo(name + "/" + str(source.relative_to(output.parent)),
                                   time.gmtime(epoch)[:6])
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | stat.S_IMODE(source.stat().st_mode)) << 16
            z.writestr(info, source.read_bytes(), compress_type=zipfile.ZIP_DEFLATED, compresslevel=6)


def build_one(out, arch, assets, build, inputs, source_base):
    spec = LOCK["architectures"][arch]
    app = out/APP
    subprocess.run([ROOT / "scripts/macos/build.sh", "--stage", app, arch], check=True)
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        base = unpack_python(assets[spec["pythonArchive"]], Path(tmp))
        wheels = [assets[f] for f in LOCK["common"]+spec["wheels"]]
        runtime = install_python(app,base,wheels,inputs)
    native = seal_native(app, arch)
    with tempfile.TemporaryDirectory(dir=out) as scratch:
        env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": scratch,
               "TMPDIR": scratch + "/", "LANG": "en_US.UTF-8"}
        report = json.loads(run(runtime / "bin/python3.12", "-IB", HERE / "runtime_check.py",
                                env=env, cwd=scratch))
    require(report["packages"] == LOCK["packages"], "内置依赖版本与锁定清单不符")
    require(report["python"]==LOCK["python"] and report["architecture"]==arch,
            "内置解释器未在目标架构上运行")
    version = report["service"]
    require(re.fullmatch(r"\d+\.\d+\.\d+(?:-rc\.\d+)?", version), "请核对服务版本")
    numeric = version.partition("-")[0]
    name = f"Papercheck-{version}-{build}-macos-{arch}"
    info_path = app / "Contents/Info.plist"
    info = plistlib.loads(info_path.read_bytes())
    info.update(CFBundleIdentifier="local.papercheck.desktop", CFBundleShortVersionString=numeric,
                CFBundleVersion=build, PapercheckRelease=version, PapercheckRuntime="embedded")
    info_path.write_bytes(plistlib.dumps(info))
    run("plutil", "-lint", info_path)
    require({str(p.relative_to(ROOT)): digest(p) for p in sources()} == inputs,
            "打包过程中产品代码已更新，请使用新构建号重试")
    manifest = {
        "name": name, "bundle": info["CFBundleIdentifier"], "version": numeric,
        "build": build, "architecture": arch, "minOS": info["LSMinimumSystemVersion"],
        "signing": "local ad-hoc; no Developer ID or notarization",
        "contract": "0.2", "compiledWith": run("xcrun", "swiftc", "--version"),
        "sdk": run("xcrun", "--show-sdk-version"), "toolchain": LOCK, "runtime": report,
        "sourceBase": source_base,
        "sourceSHA256": inputs, "native": native,
        "licenseDirectory": "Contents/Resources/Licenses",
    }
    encoded = (json.dumps(manifest, sort_keys=True, indent=2, ensure_ascii=False) + "\n").encode()
    (app / "Contents/Resources/build.json").write_bytes(encoded)
    (out / "manifest.json").write_bytes(encoded)
    text = (HERE / "安装与回退.txt").read_text()
    title = f"文档自查　Mac {LABELS[arch]} 版（{arch}）　{version}　构建 {build}"
    (out / "安装与回退.txt").write_text(title + "\n\n" + text)
    run("codesign", "--force", "--sign", "-", "--timestamp=none", app)
    run("codesign", "--verify", "--strict", "--deep", app)
    entries = []
    for path in sorted(out.rglob("*")):
        require(not path.is_symlink(), "安装包包含符号链接")
        if path.is_file():
            data = path.read_bytes()
            require(os.fsencode(ROOT) not in data and os.fsencode(Path(sys.base_prefix)) not in data
                    and os.fsencode(Path.home()) not in data, f"含有构建机个人路径 {path.name}")
            require(path.suffix not in {".pyc", ".pth", ".env", ".key", ".pem"}
                    and not {"__pycache__", "data-user", ".venv"} & set(path.parts),
                    f"发现运行目录外文件 {path.name}")
            entries.append(path)
    package = out / (name + ".zip")
    archive(package, name, entries, max((ROOT / part).stat().st_mtime for part in inputs))
    checksum = digest(package) + "  " + package.name
    (out / (package.name + ".sha256")).write_text(checksum + "\n")
    print(f"已验证 {len(native)} 个 {arch} 原生文件和 {len(entries)} 个归档文件")
    print(checksum)


    return manifest


def publish_pair(assets, build, target):
    """Publish one directory only after both archives pass the same checks."""
    require(not target.exists() and not target.is_symlink(), "请使用新的发布目录，保留旧版和原有文件。")
    target.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    inputs = {str(path.relative_to(ROOT)):digest(path) for path in sources()}
    source_base = run("git","rev-parse","HEAD",cwd=ROOT) if (ROOT/".git").exists() else "source-archive"
    reports = {}
    with tempfile.TemporaryDirectory(prefix=".papercheck-pair-",dir=target.parent) as stage:
        release = Path(stage)/"publish"
        release.mkdir()
        for arch in TARGETS:
            print(f"开始构建 {LABELS[arch]} ({arch})",flush=True)
            with tempfile.TemporaryDirectory(prefix="papercheck-release.",dir="/private/tmp") as work:
                output=Path(work)
                manifest=build_one(output,arch,assets,build,inputs,source_base)
                package=output/(manifest["name"]+".zip")
                check=digest(package)
                require((output/(package.name+".sha256")).read_text().split()==[check,package.name],
                        "归档摘要不符")
                with zipfile.ZipFile(package) as z:
                    require(z.testzip() is None and json.loads(z.read(manifest["name"]+"/manifest.json"))==manifest,
                            "归档内容核验失败")
                dest=release/arch
                shutil.copytree(output,dest)
                require(digest(dest/package.name)==check,"归档复制后发生变化")
                run("codesign","--verify","--deep","--strict",dest/APP)
                reports[arch]=(manifest,package.name,check)
        validate_pair(reports,inputs,build)
        require({str(p.relative_to(ROOT)):digest(p) for p in sources()}==inputs,"两版构建期间源码被改动，请重试。")
        index={"build":build,"service":reports[TARGETS[0]][0]["runtime"]["service"],
               "architectures":{arch:{"package":f"{arch}/{name}","sha256":check,
                 "manifest":f"{arch}/manifest.json","application":f"{arch}/{APP}",
                 "nativeFiles":len(m["native"])} for arch,(m,name,check) in reports.items()}}
        (release/"release.json").write_text(json.dumps(index,ensure_ascii=False,indent=2)+"\n")
        (release/"SHA256SUMS").write_text("".join(
            f"{x['sha256']}  {x['package']}\n" for x in index["architectures"].values()))
        require(not target.exists() and not target.is_symlink(),"发布目录已经存在，已停止。")
        release.rename(target)
    print(f"两种架构已完成并校验，发布目录 {target}",flush=True)


def validate_pair(reports, inputs, build):
    require(set(reports)==set(TARGETS), "缺少配套的 Mac 架构，发布中止。")
    service=None
    for arch,(manifest,package,checksum) in reports.items():
        runtime=manifest["runtime"]
        version=runtime["service"]
        require(manifest["architecture"]==runtime["architecture"]==arch and
                manifest["build"]==build and manifest["sourceSHA256"]==inputs and
                manifest.get("version")==version.partition("-")[0] and
                manifest["name"]==f"Papercheck-{version}-{build}-macos-{arch}" and
                package==manifest["name"]+".zip" and re.fullmatch("[0-9a-f]{64}",checksum),
                f"构建身份不匹配 {arch}")
        comparable={k:v for k,v in runtime.items() if k not in {"architecture"}}
        if service is None:
            service=comparable
        require(service==comparable,"两种架构的运行时版本或审查能力不一致。")


def main():
    parser=argparse.ArgumentParser(description="构建成对的 Apple 芯片与 Intel Mac 独立应用")
    parser.add_argument("build",nargs="?",help="构建号，默认读取 Info.plist")
    parser.add_argument("legacy_build",nargs="?",help=argparse.SUPPRESS)
    parser.add_argument("--cache",type=Path,default=ROOT/".macos-release-cache")
    parser.add_argument("--fetch",action="store_true",help="从锁定的官方来源获取尚未缓存的文件")
    parser.add_argument("--prepare-only",action="store_true",help="仅准备并校验离线依赖")
    parser.add_argument("--output",type=Path,help="新的发布目录，默认在 /private/tmp 下建立")
    args=parser.parse_args()
    os.umask(0o077)
    build=args.build
    cache=args.cache.expanduser().resolve()
    legacy=None
    if args.legacy_build:
        legacy=Path(args.build).expanduser().resolve()
        require(legacy.name in LOCK["artifacts"] and legacy.name.startswith("numpy-"),
                "旧入口需要指定锁定的 NumPy wheel")
        build=args.legacy_build
        if "--cache" not in sys.argv and cache==ROOT/".macos-release-cache" and not cache.exists():
            cache=legacy.parent
    default=plistlib.loads((ROOT/"scripts/macos/Info.plist").read_bytes())["CFBundleVersion"]
    if build is None:
        build=default
    require(re.fullmatch(r"[1-9][0-9]{0,3}",build),"构建号应为 1 到 9999")
    assets=prepare_inputs(cache,args.fetch,legacy)
    if args.prepare_only:
        print(f"双架构依赖校验通过，共 {len(assets)} 项")
        return
    require(sys.platform=="darwin" and platform.machine()=="arm64","双架构构建机需要 Apple 芯片 Mac 和 Rosetta。")
    target = (args.output.expanduser().absolute() if args.output else
              Path(tempfile.mkdtemp(prefix="papercheck-mac.",dir="/private/tmp"))/f"release-{build}")
    print(f"构建目录 {target}",flush=True)
    publish_pair(assets,build,target)


if __name__=="__main__":
    main()
