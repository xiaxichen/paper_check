"""Verify a mounted Mac trial disk against its accepted ZIP, without launching the app.

Usage: verify_expert_disk.py RELEASE_ROOT ARCH MOUNT [--receipt /absolute/path/to/pair.json]
"""
import hashlib
from html import unescape
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import plistlib
import re
import stat
import subprocess
import sys
import tempfile
from unicodedata import normalize
from urllib.parse import unquote
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[2]
RECEIPT = ROOT / "验收记录/V1-RC24/配对核验.json"
APP = "文档自查.app"
GUIDE = "试用说明.html"
PYTHON = "Contents/Resources/python/bin/python3.12"
CHIPS = {"arm64": "Apple 芯片", "x86_64": "Intel 处理器"}
IMPORTS = ["server", "docx", "openpyxl", "pymupdf", "numpy"]


class Rejected(Exception):
    """Only fixed, non-sensitive error codes may be returned to the caller."""


def require(condition, code):
    if not condition:
        raise Rejected(code)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read(path):
    require(stat.S_ISREG(path.lstat().st_mode), "expected-regular-file")
    return path.read_bytes()


class OfflineGuide(HTMLParser):
    def __init__(self):
        super().__init__()
        self.text = []
        self.in_body = False

    def handle_starttag(self, tag, attrs):
        if tag == "body":
            self.in_body = True
        require(tag not in {"script", "iframe", "object", "embed", "base", "form", "link",
                            "frame", "frameset", "foreignobject", "animate", "set"}, "active-html")
        for name, value in attrs:
            require(not name.startswith("on") and name not in {
                "src", "srcset", "srcdoc", "action", "formaction", "poster", "ping", "background"
            }, "active-html")
            if name in {"href", "xlink:href"}:
                require(value and value.startswith("#"), "external-link")
            if name == "http-equiv":
                require((value or "").lower() == "content-security-policy", "active-html")

    def handle_endtag(self, tag):
        if tag == "body":
            self.in_body = False

    def handle_data(self, data):
        if self.in_body:
            self.text.append(data)


def check_guide(data, manifest):
    html = data.decode("utf-8")
    parsed = OfflineGuide()
    parsed.feed(html)
    parsed.close()
    text = " ".join("".join(parsed.text).split())
    require("{{" not in html and "文档自查" in text and CHIPS[manifest["architecture"]] in text,
            "guide-identity")
    minimum = re.escape(manifest["minOS"].removesuffix(".0"))
    require(re.search(r"macOS\s*" + minimum + r"(?:\.0)?(?![\d.])", text)
            and re.search(r"构建\s*" + re.escape(manifest["build"]) + r"(?!\d)", text)
            and any("版本 " + v + " " in text for v in (manifest["version"], manifest["runtime"]["service"])),
            "guide-version")
    # Check decoded text too, including paths or keys split across inline tags.
    decoded = unquote(unescape(html + "\n" + text))
    require(not re.search(r"(?i)@import|url\s*\((?!\s*['\"]?#)|(?:javascript|file):/{0,2}(?=\S)"
                          r"|https?://(?!www\.w3\.org/(?:2000/svg|1999/xlink)\b)"
                          r"|/(?:Users|private|home|opt/homebrew|Volumes)/|[a-z]:[\\/]Users[\\/]"
                          r"|(?<![a-z0-9])sk-[a-z0-9_-]{10,}|Bearer\s+[a-z0-9_.~-]{8,}|BEGIN [ A-Z]*PRIVATE KEY"
                          r"|(?:api[ _-]?key|password|access[ _-]?token|secret)\s*['\"]?\s*[:=]\s*['\"]?[a-z0-9_.-]{8,}",
                          decoded), "guide-private-or-external-content")


def check_volume(volume):
    require(volume.is_mount() and os.statvfs(volume).f_flag & os.ST_RDONLY, "expected-read-only-mount")
    visible = {normalize("NFC", p.name) for p in volume.iterdir() if not p.name.startswith(".")
               and not getattr(p.lstat(), "st_flags", 0) & stat.UF_HIDDEN}
    require(visible == {APP, "Applications", GUIDE}, "visible-items")
    link = volume / "Applications"
    require(link.is_symlink() and os.readlink(link) == "/Applications", "applications-link")
    return read(volume / GUIDE)


def snapshot(app, *, public=False):
    """Reject links and special files before copying or executing anything."""
    directory_mode = stat.S_IFDIR | (0o755 if public else 0o700)
    require(app.lstat().st_mode == directory_mode, "application-directory")
    files = {}
    for path in app.rglob("*"):
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            require(mode == directory_mode, "directory-permissions")
            require(any(path.iterdir()), "unexpected-empty-directory")
            continue
        require(stat.S_ISREG(mode), "unexpected-file-type")
        key = normalize("NFC", path.relative_to(app).as_posix())
        require(key not in files, "ambiguous-filename")
        files[key] = (mode, digest(path.read_bytes()))
    return files


def accepted_release(root, arch, receipt=RECEIPT):
    proof = json.loads(read(receipt))
    known = proof["targets"][arch]
    index = json.loads(read(root / "release.json"))
    entry = index["architectures"][arch]
    build, service = proof["build"], proof["service"]
    require(re.fullmatch(r"[1-9][0-9]*", build)
            and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:-rc\.[0-9]+)?", service),
            "receipt-version")
    stem = f"Papercheck-{service}-{build}-macos-{arch}"
    require(index["build"] == known["buildNumber"] == build
            and index["service"] == known["release"] == service
            and known["targetArchitecture"] == known["architecture"] == arch
            and entry["application"] == f"{arch}/{APP}"
            and entry["package"] == f"{arch}/{stem}.zip"
            and entry["manifest"] == f"{arch}/manifest.json", "release-identity")
    source = root / arch
    require(stat.S_ISDIR(source.lstat().st_mode), "release-directory")
    package = source / (stem + ".zip")
    require(digest(read(package)) == entry["sha256"] == known["sha256"], "accepted-zip")
    manifest_data = read(source / "manifest.json")
    require(digest(manifest_data) == known["manifestSHA256"], "accepted-manifest")
    manifest = json.loads(manifest_data)
    require(manifest["architecture"] == manifest["runtime"]["architecture"] == arch
            and manifest["build"] == build and manifest["runtime"]["service"] == service
            and manifest["version"] == service.partition("-")[0]
            and re.fullmatch(r"\d+\.\d+\.\d+", manifest["runtime"]["python"])
            and len(manifest["native"]) == known["nativeFilesVerified"] == entry["nativeFiles"],
            "manifest-identity")
    files = snapshot(source / APP)
    require({"Contents/MacOS/Papercheck", "Contents/MacOS/PapercheckOCR", PYTHON}
            <= set(manifest["native"]) == {name for name, (mode, _) in files.items() if mode & 0o111},
            "native-file-list")
    require(files["Contents/Resources/build.json"][1] == known["manifestSHA256"], "embedded-manifest")
    expected = {f"{stem}/{APP}/{name}": value for name, value in files.items()}
    for name in ("manifest.json", "安装与回退.txt"):
        path = source / name
        expected[f"{stem}/{name}"] = (path.lstat().st_mode, digest(read(path)))
    with ZipFile(package) as archive:
        require(len(archive.infolist()) == len(expected) == known["archiveEntries"]
                and set(archive.namelist()) == set(expected), "zip-file-list")
        for item in archive.infolist():
            require((item.external_attr >> 16, digest(archive.read(item))) == expected[item.filename],
                    "zip-file-content-or-mode")
    # The ZIP is owner-only. A disk copy must retain executable bits and allow
    # other users of the Mac to read the app, with no group or world writes.
    public = {name: (stat.S_IFREG | (0o755 if mode & 0o111 else 0o644), checksum)
              for name, (mode, checksum) in files.items()}
    return known, manifest, public


def run(work, *args):
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "en_US.UTF-8",
           "HOME": str(work), "CFFIXED_USER_HOME": str(work), "TMPDIR": str(work) + "/"}
    result = subprocess.run(args, cwd=work, env=env, capture_output=True, timeout=120,
                            stdin=subprocess.DEVNULL)
    require(result.returncode == 0, "failed-" + Path(args[0]).name)
    return result.stdout


def codesign(work, path):
    run(work, "/usr/bin/codesign", "--verify", "--strict", "--deep", "--all-architectures", path)


def check_native(work, app, manifest):
    plist = plistlib.loads(read(app / "Contents/Info.plist"))
    require(plist["CFBundleVersion"] == manifest["build"]
            and plist["CFBundleShortVersionString"] == manifest["version"]
            and plist["PapercheckRelease"] == manifest["runtime"]["service"]
            and plist["PapercheckRuntime"] == "embedded", "bundle-identity")
    codesign(work, app)
    arch = manifest["architecture"]
    for name, info in manifest["native"].items():
        slices = run(work, "/usr/bin/lipo", "-archs", app / name).decode().split()
        expected = list(info.get("slices", {arch: None}))
        require(arch in slices and sorted(slices) == sorted(expected), "macho-architecture")
        codesign(work, app / name)


# Only probe the verified, relocated Python runtime. It receives no environment
# from the invoking shell and has no network or access to the checkout or real home.
PROFILE = """
(version 1)
(allow default)
(deny network*)
(deny file-read* (subpath "/Users") (subpath (param "PROJECT")) (subpath "/Volumes"))
(deny file-write* (require-not (subpath (param "WORK"))))
"""
PROBE = """
import ctypes, errno, importlib.metadata, json, os, sys
from pathlib import Path
import server, docx, openpyxl, pymupdf, numpy
base = Path(sys.executable).resolve().parents[1]
assert sys.flags.isolated and sys.dont_write_bytecode and Path(sys.prefix).resolve() == base
assert all(Path(p).resolve().is_relative_to(base) for p in sys.path)
assert all(Path(m.__file__).resolve().is_relative_to(base)
           for m in list(sys.modules.values()) if getattr(m, "__file__", None))
translated = ctypes.c_int()
size = ctypes.c_size_t(ctypes.sizeof(translated))
if ctypes.CDLL(None, use_errno=True).sysctlbyname(
        b"sysctl.proc_translated", ctypes.byref(translated), ctypes.byref(size), None, 0):
    assert ctypes.get_errno() == errno.ENOENT
print(json.dumps({"architecture": os.uname().machine, "service": server.__version__,
                  "python": sys.version.split()[0], "translated": bool(translated.value),
                  "packages": {d.name: d.version for d in importlib.metadata.distributions()}}))
"""


def verify(root, arch, volume, receipt=RECEIPT):
    guide = check_volume(volume)
    known, manifest, expected = accepted_release(root, arch, receipt)
    check_guide(guide, manifest)
    app = volume / APP
    require(snapshot(app, public=True) == expected, "mounted-application")
    with tempfile.TemporaryDirectory(prefix="expert-disk-", dir="/private/tmp") as tmp:
        work = Path(tmp)
        check_native(work, app, manifest)
        copy = work / "Applications" / APP
        copy.parent.mkdir()
        run(work, "/usr/bin/ditto", app, copy)
        require(snapshot(copy, public=True) == expected, "copied-application")
        codesign(work, copy)
        info = json.loads(run(work, "/usr/bin/sandbox-exec", "-D", f"PROJECT={ROOT}", "-D",
                              f"WORK={work}", "-p", PROFILE, copy / PYTHON, "-IB", "-c", PROBE))
        require(all(info[k] == manifest["runtime"][k] for k in
                    ("architecture", "service", "python", "packages")), "embedded-runtime")
        require(snapshot(copy, public=True) == expected, "application-changed-after-import")
    return {"ok": True, "architecture": arch, "build": manifest["build"], "service": info["service"],
            "sha256": known["sha256"], "manifestSHA256": known["manifestSHA256"],
            "guideSHA256": digest(guide), "appFiles": len(expected), "readOnly": True,
            "nativeFilesVerified": len(manifest["native"]), "signatureVerified": True,
            "copyVerified": True, "executionMode": "rosetta" if info["translated"] else "native",
            "python": info["python"], "imports": IMPORTS, "networkDenied": True}


def main(args):
    try:
        require(len(args) in (3, 5) and args[1] in CHIPS, "usage-release-root-arch-mounted-volume")
        receipt = RECEIPT
        if len(args) == 5:
            require(args[3] == "--receipt" and Path(args[4]).is_absolute(), "expected-absolute-receipt")
            receipt = Path(args[4])
        require(sys.platform == "darwin", "requires-macos")
        result = verify(Path(args[0]).resolve(strict=True), args[1], Path(args[2]).resolve(strict=True), receipt)
    except Exception as error:
        result = {"ok": False, "error": str(error) if isinstance(error, Rejected) else type(error).__name__}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
