"""Build the isolated Windows AMD64 tree from pinned, data-only archives."""
from __future__ import annotations
import argparse
from email.parser import BytesParser
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import struct
import tarfile
from zipfile import ZipFile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SOURCE = ROOT / "papercheck"
LOCK = json.loads((HERE / "runtime.json").read_text())
APP = ROOT / "desktop/windows"
PLATFORM = LOCK["rid"]


def require(ok, text):
    if not ok:
        raise SystemExit(text)


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f,"sha256").hexdigest()


def pure_managed(binary):
    """AnyCPU DLLs use a PE32 header. Allow only verified CLR IL, never native x86."""
    if binary.suffix.lower() != ".dll":
        return False
    blob=binary.read_bytes()
    read=lambda fmt,offset:struct.unpack_from("<"+fmt,blob,offset)
    pe=read("I",60)[0]
    header=pe+24
    if read("H",header)[0]!=0x10b or read("I",header+92)[0]<15:
        return False
    cli,n=read("II",header+96+8*14)
    if not cli or n<72:
        return False
    def rva_to_offset(addr,size):
        for i in range(read("H",pe+6)[0]):
            section=header+read("H",pe+20)[0]+i*40
            rva,rawsize,raw=read("III",section+12)
            if rva<=addr and addr+size<=rva+rawsize:
                return raw+addr-rva
        return None
    start=rva_to_offset(cli,72)
    if start is None or read("I",start)[0]<72:
        return False
    md=read("I",start+8)[0]
    offset=rva_to_offset(md,4)
    flags=read("I",start+16)[0]
    return offset is not None and blob[offset:offset+4]==b"BSJB" and (flags & 3)==1 and not (flags & 0x10)


def check_pe(binary, machine=0x8664, allow_il=False):
    with binary.open("rb") as stream:
        start = stream.read(64)
        require(start[:2] == b"MZ", f"Invalid PE: {binary.name}")
        stream.seek(struct.unpack_from("<I", start, 0x3c)[0])
        data = stream.read(6)
        require(data[:4] == b"PE\x00\x00", f"Invalid PE: {binary.name}")
        actual=struct.unpack_from("<H",data,4)[0]
        require(actual==machine or (actual==0x14c and allow_il and pure_managed(binary)),
                f"Wrong architecture: {binary.name}")


def safe_rel(raw):
    path = PurePosixPath(raw)
    require(raw and path.parts and not path.is_absolute() and ".." not in path.parts and
            all(not re.search(r'[\\<>|:"?*\x00-\x1F]|[. ]$', item) and
                not re.fullmatch(r"(?i)(?:con|prn|aux|nul|com\d|lpt\d)(?:\..*)?",item)
                for item in path.parts), f"Unsafe distribution path {raw}")
    return Path(path)


def unpack(target, rel, reader):
    p = target / safe_rel(rel)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("xb") as out:
        shutil.copyfileobj(reader, out)
    if p.suffix.lower() in (".exe", ".dll", ".pyd"):
        check_pe(p)


def library(payload):
    return payload / "python/Lib/site-packages"


def stage_python(source, payload):
    tar = source / LOCK["python"]["file"]
    require(sha(tar) == LOCK["python"]["sha256"], "Python checksum mismatch")
    keep_root = {"python.exe", "pythonw.exe", "python312.dll", "python3.dll", "vcruntime140.dll",
                 "vcruntime140_1.dll", "LICENSE.txt"}
    with tarfile.open(tar, "r:gz") as bundle:
        for obj in bundle:
            if not obj.isfile():
                continue
            parts = safe_rel(obj.name).parts
            if len(parts) < 2 or parts[0] != "python":
                continue
            if len(parts) == 2:
                if parts[1] not in keep_root:
                    continue
            elif parts[1] == "Lib":
                if parts[2] in {"site-packages", "tkinter", "idlelib", "turtledemo",
                                "test", "ensurepip", "venv", "lib2to3"}:
                    continue
                if "__pycache__" in parts or not obj.name.endswith((".py", ".txt", ".cfg")):
                    continue
            elif parts[1] == "DLLs":
                if (not obj.name.endswith((".pyd", ".dll")) or parts[-1].startswith(("_test", "_ctypes_test"))
                        or parts[-1] in {"_tkinter.pyd", "tcl86t.dll", "tk86t.dll"}):
                    continue
            else:
                continue
            with bundle.extractfile(obj) as data:
                unpack(payload, obj.name, data)
    # Disable all implicit user, registry, cwd, .pth and environment import paths.
    # Numpy, cv2 and other extension packages still load their own dll directories.
    (payload / "python/python312._pth").write_bytes(b"Lib\r\nDLLs\r\n.\r\nLib\\site-packages\r\n")
    (payload / "licenses").mkdir(exist_ok=True)
    shutil.copyfile(payload/"python/LICENSE.txt",payload/"licenses/CPython.txt")


def staging_lock():
    out = {}
    for line in (HERE/"requirements-win-x64.txt").read_text().splitlines():
        if line.strip():
            m = re.fullmatch(r"([a-zA-Z0-9_\-.]+)==(\S+) --hash=sha256:([0-9a-f]{64})", line)
            require(m is not None, "Malformed wheel hash lock")
            name,version,digest = m.groups()
            out[digest] = (name,version)
    return out


def stage_wheels(source, payload):
    locked = staging_lock()
    packages = {}
    lib = library(payload)
    for wheel in sorted((source/"winwheels").glob("*.whl")):
        checksum = sha(wheel)
        require(checksum in locked, f"Unexpected dependency {wheel.name}")
        name,version = locked.pop(checksum)
        require(wheel.name.endswith(("-win_amd64.whl", "-any.whl")), "Not x64/any")
        with ZipFile(wheel) as z:
            info, = (s for s in z.namelist() if s.endswith(".dist-info/METADATA"))
            meta = BytesParser().parsebytes(z.read(info))
            norm = lambda text: re.sub(r"[-_.]+", "-", text.lower())
            require((norm(meta['Name']),meta['Version']) == (norm(name),version), "Wheel metadata mismatch")
            packages[name] = {"version":version,"wheel":wheel.name,"sha256":checksum}
            for rec in z.infolist():
                if rec.is_dir():
                    continue
                path = safe_rel(rec.filename)
                require(not (rec.external_attr >> 16 & 0o170000) == 0o120000, "Unexpected wheel symlink")
                require(".data/" not in rec.filename, "Unimplemented wheel data path")
                # Preserve package resource files and all notices. No tests or build tools are needed.
                if path.suffix in {".pyc", ".pyo"} or "__pycache__" in path.parts:
                    continue
                if ({"tests","testing_docs","__MACOSX"} & set(path.parts) and
                        not any(s in path.name.lower() for s in ("license","copyright","notice","copying"))):
                    continue
                if path.name == ".gitkeep":
                    continue
                require(path.suffix.lower() not in {".pth",".bat",".ps1",".exe"}, "Active wheel content")
                with z.open(rec) as r:
                    unpack(lib,rec.filename,r)
    require(not locked, f"Missing packages: {list(locked.values())}")
    for must in ("rapidocr/config.yaml","rapidocr/default_models.yaml","rapidocr/models/PP-OCRv6_rec_small.onnx","rapidocr/models/PP-OCRv6_det_small.onnx",
                 "rapidocr/models/ch_ppocr_mobile_v2.0_cls_mobile.onnx","pymupdf/mupdfcpp64.dll",
                 "onnxruntime/capi/onnxruntime.dll","docx/templates/default.docx","cv2/cv2.pyd",
                 "certifi/cacert.pem"):
        require((lib/must).is_file(), f"Missing resource: {must}")
    (payload/"licenses/python-wheels.json").write_text(json.dumps(packages,indent=2,sort_keys=True)+"\n")
    return packages


def python_files():
    for pattern in ("server/*.py","server/ai/*.py","frontend/*.js","frontend/*.css","frontend/index.html"):
        yield from sorted(SOURCE.glob(pattern))


def add_sources(payload):
    lib = library(payload)
    for f in python_files():
        rel = f.relative_to(SOURCE)
        require(f.resolve()==f and f.is_file(), f"Unsafe source {rel}")
        (lib/rel).parent.mkdir(exist_ok=True,parents=True)
        shutil.copyfile(f,lib/rel)
    shutil.copyfile(HERE/"selfcheck.py",lib/"papercheck_diagnostics.py")


def inspect_payload(payload):
    entries = {}
    casefolded = set()
    for f in sorted(payload.rglob("*")):
        require(not f.is_symlink(),"Unexpected symlink")
        if f.is_dir():
            continue
        name = f.relative_to(payload).as_posix()
        safe_rel(name)
        require(f.is_file() and name.casefold() not in casefolded, f"Windows path alias {name}")
        require(not set(f.parts) & {".git",".venv","__pycache__","data-user",".env",".aws","node_modules"},name)
        require(f.suffix.lower() not in {".key",".pfx",".p12",".pyc",".pdb",".tmp",".log"}, name)
        if f.suffix.lower() in {".pyd",".dll",".exe"}:
            check_pe(f,0x14c if name=="PapercheckCheck.exe" else 0x8664,
                     allow_il=not name.startswith("python/"))
        if name.endswith(".py"):
            compile(f.read_bytes(),name,"exec")
        casefolded.add(name.casefold())
        if name!="payload-files.json":
            entries[name] = [sha(f),f.stat().st_size]
    return entries


def main():
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("cache",type=Path)
    cli.add_argument("target",type=Path)
    args=cli.parse_args()
    args.target.mkdir(parents=True,exist_ok=False)
    stage_python(args.cache,args.target)
    packages=stage_wheels(args.cache,args.target)
    print("verified wheels",len(packages))


if __name__ == "__main__":
    main()
