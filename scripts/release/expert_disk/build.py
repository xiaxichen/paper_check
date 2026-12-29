"""Create two internal Mac disk images from a previously accepted pair of ZIPs."""
import argparse
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT / "tests/macos"))
import verify_expert_disk as qa

APP, GUIDE = qa.APP, qa.GUIDE
TARGETS = {"arm64": "Apple芯片", "x86_64": "Intel"}
LAYOUT = dict(width=720, height=480, size=90, positions={
    APP: [171, 198], "Applications": [549, 198], GUIDE: [100, 384],
})
BACKGROUND = ".background/install.tiff"
HDI = "/usr/bin/hdiutil"


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def call(*cmd, timeout=240):
    result = subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"{Path(cmd[0]).name} {cmd[1]} ({result.returncode}): " +
                           (result.stderr + result.stdout).decode(errors="replace")[-1800:])
    return result.stdout


def save(path, data, mode=0o644):
    with path.open("xb") as stream:
        stream.write(data)
    path.chmod(mode)


def as_json(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def hash_file(path):
    with path.open("rb") as stream:
        h = sha256()
        for block in iter(lambda: stream.read(1 << 20), b""):
            h.update(block)
        return h.hexdigest()


@contextmanager
def mounted(image, mount, *, read_only):
    """Attach only one freshly built volume, never open Finder on the build host."""
    mount.mkdir(mode=0o700)
    args = [HDI, "attach", image, "-noautoopen", "-nobrowse", "-mountpoint", mount, "-plist"]
    if read_only:
        args.append("-readonly")
    try:
        details = plistlib.loads(call(*args))
        entries = [entry for entry in details["system-entities"] if entry.get("mount-point")]
        check(len(entries) == 1 and Path(entries[0]["mount-point"]).resolve() == mount and
              mount.is_mount() and entries[0].get("content-hint") == "Apple_HFS", "Unexpected mount")
        check(bool(os.statvfs(mount).f_flag & os.ST_RDONLY) == read_only, "Unexpected mount mode")
        yield mount
    finally:
        if mount.is_mount():
            for attempt in range(4):
                try:
                    call(HDI, "detach", mount)
                    break
                except RuntimeError:
                    if not mount.is_mount():
                        break
                    if attempt == 3:
                        raise
                    time.sleep(attempt+1)
        check(not mount.is_mount(), "Disk still mounted")


def render_guide(arch, manifest):
    values = dict(CHIP=qa.CHIPS[arch], BUILD=manifest["build"], VERSION=manifest["runtime"]["service"],
                  MIN_OS=manifest["minOS"])
    text = (HERE/GUIDE).read_text(encoding="utf-8")
    for key, value in values.items():
        marker = "{{" + key + "}}"
        check(marker in text, "Missing guide field " + key)
        text = text.replace(marker, value)
    data = text.encode("utf-8")
    qa.check_guide(data, manifest)
    return data


def prepare_files(folder, arch, manifest, tool):
    layout = dict(LAYOUT, chip=qa.CHIPS[arch], version=manifest["runtime"]["service"],
                  system=manifest["minOS"], build=manifest["build"])
    save(folder/"layout.json", as_json(layout))
    save(folder/GUIDE, render_guide(arch, manifest))
    call(tool, folder/"layout.json", folder)
    call("/usr/bin/tiffutil", "-cathidpicheck", folder/"background-1x.tiff",
         folder/"background-2x.tiff", "-out", folder/"install.tiff")
    return layout


def write_layout(vol, title, layout):
    from ds_store import DSStore
    from mac_alias import Alias
    alias = Alias.for_file(str(vol/BACKGROUND))
    check(alias.volume.name == title.encode(), "Incorrect alias volume name")
    alias.volume.posix_path = ("/Volumes/" + title).encode()
    # The build mount is random. Only portable volume information is stored.
    view = dict(viewOptionsVersion=1, backgroundType=2, backgroundColorRed=1.0, backgroundColorGreen=1.0,
                backgroundColorBlue=1.0, backgroundImageAlias=alias.to_bytes(),
                gridOffsetX=0.0, gridOffsetY=0.0, gridSpacing=100.0, arrangeBy="none",
                showIconPreview=False, showItemInfo=False, labelOnBottom=True,
                textSize=13.0, iconSize=float(layout["size"]), scrollPositionX=0.0, scrollPositionY=0.0)
    bounds = "{{160, 140}, {%d, %d}}" % (layout["width"], layout["height"])
    window = dict(WindowBounds=bounds, ShowStatusBar=False, ShowSidebar=False, ShowPathbar=False,
                  ShowTabView=False, ShowToolbar=False, ContainerShowSidebar=False, SidebarWidth=0,
                  PreviewPaneVisibility=False)
    with DSStore.open(str(vol/".DS_Store"), "w+") as db:
        db["."]["vSrn"] = ("long", 1)
        db["."]["bwsp"] = window
        db["."]["icvp"] = view
        db["."]["icvl"] = ("type", b"icnv")
        for name, pair in layout["positions"].items():
            db[name]["Iloc"] = pair
    (vol/".DS_Store").chmod(0o644)


def check_layout(vol, title, layout, folder):
    from ds_store import DSStore
    from mac_alias import Alias
    raw = (vol/".DS_Store").read_bytes()
    for location in (str(folder.parent), str(ROOT), "/private/tmp/", "/Users/"):
        check(all(location.encode(enc) not in raw for enc in ("utf-8","utf-16-be","utf-16-le")),
              "Host path in Finder layout")
    with DSStore.open(str(vol/".DS_Store"), "r") as db:
        window, view = db["."]["bwsp"], db["."]["icvp"]
        check(db["."]["icvl"][1] == b"icnv" and view["arrangeBy"] == "none" and
              view["backgroundType"] == 2 and view["iconSize"] == layout["size"] and
              not window["ShowToolbar"] and not window["ShowSidebar"] and
              window["WindowBounds"] == "{{160, 140}, {%d, %d}}" % (layout["width"], layout["height"]),
              "Finder window mismatch")
        for name, pair in layout["positions"].items():
            check(list(db[name]["Iloc"]) == pair, "Incorrect icon position")
        alias = Alias.from_bytes(view["backgroundImageAlias"])
        check(alias.volume.name == title and alias.volume.posix_path == "/Volumes/" + title
              and alias.target.posix_path == "/" + BACKGROUND
              and alias.target.cnid == (vol/BACKGROUND).stat().st_ino, "Background alias mismatch")
    check(hash_file(vol/BACKGROUND) == hash_file(folder/"install.tiff"), "Different background")
    check(hash_file(vol/GUIDE) == hash_file(folder/GUIDE), "Different guide")
    check(hash_file(vol/".VolumeIcon.icns") == hash_file(vol/APP/"Contents/Resources/Papercheck.icns"),
          "Different volume icon")
    check("C" in call("/usr/bin/GetFileInfo", "-a", vol).decode(), "Volume icon not enabled")
    return dict(background=hash_file(vol/BACKGROUND), portableAlias=True, finder=layout)


def populate(vol, app, expected, folder, title, layout):
    # Copy the ZIP-approved regular files only. No personal extended attributes,
    # build paths, user database, configuration, API token or development cache.
    vol.chmod(0o755)
    (vol/APP).mkdir()
    for name, (mode, checksum) in expected.items():
        src = app/name
        check(src.resolve() == src and src.is_relative_to(app), "Unexpected source path")
        data = qa.read(src)
        check(qa.digest(data) == checksum, "Source changed since ZIP verification")
        target = vol/APP/name
        target.parent.mkdir(parents=True, exist_ok=True)
        save(target, data, stat.S_IMODE(mode))
    for path in [vol/APP, *(p for p in (vol/APP).rglob("*") if p.is_dir())]:
        path.chmod(0o755)
    (vol/"Applications").symlink_to("/Applications")
    save(vol/GUIDE, (folder/GUIDE).read_bytes())
    (vol/".background").mkdir()
    (vol/".background").chmod(0o755)
    save(vol/BACKGROUND, (folder/"install.tiff").read_bytes())
    save(vol/".VolumeIcon.icns", (app/"Contents/Resources/Papercheck.icns").read_bytes())
    call("/usr/bin/SetFile", "-a", "C", vol)
    write_layout(vol, title, layout)
    check(qa.snapshot(vol/APP, public=True) == expected, "Unexpected mounted app")
    call("/usr/bin/codesign", "--verify", "--deep", "--strict", "--all-architectures", vol/APP)
    check_layout(vol, title, layout, folder)


def make_image(root, receipt, folder, stage, arch, sources, tool):
    known, manifest, expected = sources
    build = manifest["build"]
    title = "文档自查 " + build + (" M" if arch == "arm64" else " Intel")
    filename = f"文档自查-{build}-{TARGETS[arch]}-{arch}.dmg"
    final = stage/filename
    folder.mkdir()
    layout = prepare_files(folder, arch, manifest, tool)
    app = root/arch/APP
    size = 64 + (sum((app/name).stat().st_size for name in expected) >> 20)
    raw = folder/"install-writable.dmg"
    print(arch, "creating", size, "MiB workspace", flush=True)
    call(HDI, "create", "-size", f"{size}m", "-fs", "HFS+", "-volname", title, raw)
    with mounted(raw, folder/"setup", read_only=False) as vol:
        populate(vol, app, expected, folder, title, layout)
    print(arch, "compressing verified application", flush=True)
    call(HDI, "convert", raw, "-format", "UDZO", "-imagekey", "zlib-level=9", "-o", final)
    call("/usr/bin/codesign", "--sign", "-", "--timestamp=none", "--identifier",
         "local.papercheck.installer." + arch, final)
    call("/usr/bin/codesign", "--verify", "--strict", final)
    call(HDI, "verify", final)
    print(arch, "verifying read-only mount and simulated drag to Applications", flush=True)
    with mounted(final, folder/"verify", read_only=True) as vol:
        appearance = check_layout(vol, title, layout, folder)
        evidence = qa.verify(root, arch, vol, receipt)
        check(evidence["ok"] and evidence["sha256"] == known["sha256"], "Unexpected receipt")
        check(evidence["guideSHA256"] == hash_file(folder/GUIDE), "Guide identity")
    evidence["sourceZipSHA256"] = evidence.pop("sha256")
    evidence.update(appearance)
    evidence.update(filename=filename,volume=title,format="UDZO",fileSystem="HFS+",bytes=final.stat().st_size,
                    sha256=hash_file(final),diskSigning="ad-hoc",notarized=False,diskChecksumVerified=True)
    print(arch, "passed", evidence["appFiles"], "files", evidence["sha256"], flush=True)
    return evidence


def publish(root, receipt, out):
    check(sys.platform == "darwin", "The packager needs macOS")
    from importlib.metadata import version
    check(version("ds-store") == "1.3.4" and version("mac-alias") == "2.2.4", "Use requirements.txt")
    check(not out.exists() and not out.is_symlink(), "Choose a new destination directory")
    sources = {arch:qa.accepted_release(root, arch, receipt) for arch in TARGETS}
    first = sources["arm64"][1]
    for field in ("build", "minOS", "version", "sourceSHA256"):
        check(sources["x86_64"][1][field] == first[field], "Release pair mismatch")
    check(re.fullmatch(r"\d+\.\d+(?:\.\d+)?", first["minOS"]), "Unexpected minimum macOS")
    check(first["runtime"]["service"] == sources["x86_64"][1]["runtime"]["service"], "Service mismatch")
    out.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="pc-disks-", dir="/private/tmp"))
    try:
        tool = work/"Artwork"
        call("/usr/bin/xcrun", "swiftc", "-O", "-module-cache-path",
             os.environ.get("SWIFT_MODULECACHE_PATH", str(work/"swift-cache")), HERE/"Artwork.swift", "-o", tool)
        with tempfile.TemporaryDirectory(prefix=".disk-pair-",dir=out.parent) as pending:
            stage = Path(pending)/"ready"
            stage.mkdir()
            targets = {arch:make_image(root, receipt, work/arch, stage, arch, sources[arch], tool)
                       for arch in TARGETS}
            check(targets["arm64"]["guideSHA256"] != targets["x86_64"]["guideSHA256"], "Incorrect chip labels")
            inputs = [HERE/n for n in ("Artwork.swift", "requirements.txt", GUIDE, "build.py")]
            inputs.append(Path(qa.__file__).resolve())
            info = dict(service=first["runtime"]["service"],build=first["build"],minOS=first["minOS"],
                        sourcePairSHA256=hash_file(receipt),targets=targets,
                        packagingSHA256={f.relative_to(ROOT).as_posix():hash_file(f) for f in inputs})
            save(stage/"release.json", as_json(info))
            sums = "".join(f"{hash_file(p)}  {p.name}\n" for p in sorted(stage.iterdir()))
            save(stage/"SHA256SUMS", sums.encode())
            check(not out.exists() and not out.is_symlink(), "Output appeared during packaging")
            stage.rename(out)
            print("Two verified images in", out, flush=True)
    finally:
        # Refuse to traverse or remove a mounted image if a system detach failed.
        if not any((work/arch/name).is_mount() for arch in TARGETS for name in ("setup","verify")):
            shutil.rmtree(work)
        else:
            print("A temporary disk is still attached:",work,file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("release", type=Path)
    parser.add_argument("receipt", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--helpers", type=Path, help="Isolated ds-store and mac-alias install directory")
    args = parser.parse_args()
    os.umask(0o077)
    if args.helpers:
        sys.path.append(str(args.helpers.resolve(strict=True)))
    destination = args.output.absolute()
    check(not destination.is_symlink(), "Output must not be a link")
    publish(args.release.resolve(strict=True), args.receipt.resolve(strict=True), destination)


if __name__ == "__main__":
    main()
