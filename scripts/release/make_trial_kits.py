"""Add two matched trial bundles to an already verified Mac release.

Input contains the public guide and *synthetic* ZIP fixtures only. The app is
copied byte-for-byte from each verified installer. The two kits have separate
top-level directories so that neither extraction overwrites the other.
"""
from pathlib import Path
from hashlib import sha256
from html.parser import HTMLParser
import argparse
import json
import os
import stat
import tempfile
from zipfile import ZipFile, ZIP_DEFLATED

ARCHES = {"arm64":"Apple芯片","x86_64":"Intel"}
APP = "文档自查.app"
EXAMPLE_NAMES = ("A-附件核实.zip","B-主报告互查.zip","C-第一轮/修订练习.zip","C-第二轮/修订练习.zip")
REVIEW_CASE = "D-人工核实.zip"


def checksum(file):
    return sha256(file.read_bytes()).hexdigest()


def check(ok,note):
    if not ok:
        raise ValueError(note)


class LocalGuide(HTMLParser):
    def __init__(self):
        super().__init__()
        self.files=set()

    def handle_starttag(self,tag,attrs):
        for key,value in attrs:
            if key in ("href","src") and value and not value.startswith("#"):
                name=Path(value)
                check(not name.is_absolute() and ".." not in name.parts and
                      (value=="安装与回退.txt" or name.parts[:2]==("试用材料","界面") and name.suffix==".png"
                       or value in {"试用材料/"+f for f in (*EXAMPLE_NAMES,REVIEW_CASE)}),"指南含未批准的材料路径")
                self.files.add(value)


def lesson(folder,version,build):
    readme=folder/"快速试用.html"
    guide=LocalGuide()
    html=readme.read_text(encoding="utf-8")
    check(build in html and version in html,"版本与指南不一致")
    guide.feed(html)
    guide.close()
    allowed={"快速试用.html","安装与回退.txt",*guide.files}
    samples = (*EXAMPLE_NAMES,REVIEW_CASE) if int(build) >= 1026 else EXAMPLE_NAMES
    for name in samples:
        relative="试用材料/"+name
        check(relative in allowed,"缺少该版验收样稿")
        with ZipFile(folder/relative) as z:
            check(z.testzip() is None and all(Path(n).name==n and Path(n).suffix in (".docx",".xlsx")
                                               for n in z.namelist()),"样稿内容不匹配")
    return sorted(allowed)


def pack(dest,top,entries):
    names=set()
    with ZipFile(dest,"x",compression=ZIP_DEFLATED,compresslevel=6) as z:
        for name,source in entries:
            entry=top+"/"+name
            check(entry.casefold() not in names and source.resolve()==source and source.is_file(),
                  "发现重复名称、缺失文件或链接")
            names.add(entry.casefold())
            z.write(source,entry)
    with ZipFile(dest) as z:
        check(z.testzip() is None and len(z.namelist())==len(entries),"ZIP 完整性验证失败")
        for name,source in entries:
            key=top+"/"+name
            check(sha256(z.read(key)).hexdigest()==checksum(source),"ZIP 内容不一致")
            check(stat.S_IMODE(z.getinfo(key).external_attr>>16)==stat.S_IMODE(source.stat().st_mode),
                  "文件权限不一致")
    dest.with_suffix(".zip.sha256").write_text(checksum(dest)+"  "+dest.name+"\n")


def publish(root,verification):
    root=root.resolve()
    data=json.loads((root/"release.json").read_text())
    checks=json.loads(verification.read_text())
    targets=data["architectures"]
    build=data["build"]
    check(set(checks["targets"])==set(targets)==set(ARCHES) and checks["build"]==build
          and checks["service"]==data["service"],"需要同一版本的两份实际安装证据")
    common=lesson(root,data["service"],build)
    with tempfile.TemporaryDirectory(prefix=".kits-",dir=root) as stage:
        stage=Path(stage)
        for arch,label in ARCHES.items():
            prefix=f"文档自查-{build}-{label}-{arch}"
            entry=targets[arch]
            manifest=root/arch/"manifest.json"
            meta=json.loads(manifest.read_text())
            record=checks["targets"][arch]
            check(meta["architecture"]==record["targetArchitecture"]==arch
                  and meta["build"]==build and record["manifestSHA256"]==checksum(manifest)
                  and entry["sha256"]==record["sha256"]==checksum(root/entry["package"]),
                  f"{label} 安装包与验收记录不符")
            app=root/arch/APP
            entries=[(n,root/n) if n!="安装与回退.txt" else (n,root/arch/n) for n in common]
            entries.append(("manifest.json",manifest))
            app_entries=[(p.relative_to(root/arch).as_posix(),p)
                         for p in sorted(app.rglob("*")) if p.is_file()]
            with ZipFile(root/entry["package"]) as z:
                check(len(app_entries)+2==len(z.namelist()),"应用目录与安装 ZIP 文件数不符")
                for name,p in app_entries:
                    stored=meta["name"]+"/"+name
                    check(sha256(z.read(stored)).hexdigest()==checksum(p) and
                          stat.S_IMODE(z.getinfo(stored).external_attr>>16)==stat.S_IMODE(p.stat().st_mode),
                          f"{label} 应用与已验收 ZIP 内容不一致")
            pack(stage/(prefix+"-试用套件.zip"),prefix,entries+app_entries)
        pack(stage/f"文档自查-{build}-试用资料.zip",f"文档自查-{build}-试用资料",[(n,root/n) for n in common])
        paths=list(stage.iterdir())
        check(all(not (root/p.name).exists() and not (root/p.name).is_symlink() for p in paths),
              "发布目录中已有试用套件，保留现有文件")
        installed=[]
        try:
            for p in paths:
                os.link(p,root/p.name)
                installed.append(p)
        except BaseException:
            for p in installed:
                if p.samefile(root/p.name):
                    (root/p.name).unlink()
            raise
    print(f"{build} 两种 Mac 试用套件及公共练习材料均已验证。")


if __name__=="__main__":
    parser=argparse.ArgumentParser(description="按双包部署验收摘要生成两套 Mac 试用包")
    parser.add_argument("release",type=Path)
    parser.add_argument("verification",type=Path)
    args=parser.parse_args()
    os.umask(0o077)
    publish(args.release,args.verification)
