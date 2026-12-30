"""Release check for the two independently runnable Mac installers.

Always inspect both archives. Either start the isolated desktop checks or
revalidate their existing receipts against these exact packages.
"""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0,str(ROOT/"tests/macos"))
from qa_support import check_bundle
TARGETS = ("arm64","x86_64")
APP = "文档自查.app"


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def contents(path):
    require(path.is_file() and not path.is_symlink(),f"缺少普通文件 {path.name}")
    return json.loads(path.read_text())


def package_paths(folder,index,arch):
    release,build=index["service"],index["build"]
    require(isinstance(release,str) and re.fullmatch(r"\d+\.\d+\.\d+(?:-rc\.\d+)?",release)
            and re.fullmatch(r"[1-9][0-9]{0,3}",build),"版本或构建号无效")
    stem=f"Papercheck-{release}-{build}-macos-{arch}"
    entry=index["architectures"][arch]
    require(entry["package"]==f"{arch}/{stem}.zip" and
            entry["application"]==f"{arch}/{APP}" and entry["manifest"]==f"{arch}/manifest.json",
            f"{arch} 发布索引不符")
    directory=folder/arch
    require(directory.resolve()==directory and directory.is_dir(),"请选择展开的双架构构建目录")
    return directory/f"{stem}.zip", directory/APP, directory/"manifest.json"


def inspect(folder, *, check_sources=True):
    index=contents(folder/"release.json")
    require(set(index["architectures"])==set(TARGETS),"缺少 Intel 或 Apple 芯片版本")
    same=None
    digests={}
    for arch in TARGETS:
        entry=index["architectures"][arch]
        package,app,path=package_paths(folder,index,arch)
        manifest=contents(path)
        checks=Path(str(package)+".sha256")
        checksum=digest(package)
        require(not package.is_symlink() and checksum==entry["sha256"]
                and checks.read_text().split()==[checksum,package.name],f"{arch} 安装包校验失败")
        require(manifest["architecture"]==manifest["runtime"]["architecture"]==arch
                and manifest["runtime"]["service"]==index["service"]
                and manifest["build"]==index["build"] and manifest["name"]==package.stem
                and len(manifest["native"])==entry["nativeFiles"],f"{arch} 构建清单信息不符")
        info={k:manifest[k] for k in ("version","build","sourceSHA256","bundle","minOS","toolchain")}
        info["runtime"]={k:v for k,v in manifest["runtime"].items() if k!="architecture"}
        if same is None:
            same=info
        require(same==info,"两种架构间存在源码、版本、审查能力或依赖差异。")
        if check_sources:
            for name,value in manifest["sourceSHA256"].items():
                file=ROOT/name
                require(file.resolve()==file and file.is_relative_to(ROOT) and digest(file)==value,f"产品输入已变化 {name}")
        require(app.is_dir() and app.resolve()==app, "应用目录无效")
        with ZipFile(package) as z:
            expected={f"{package.stem}/{f.relative_to(app.parent).as_posix()}":f for f in app.rglob("*") if f.is_file()}
            expected[package.stem+"/manifest.json"]=path
            expected[package.stem+"/安装与回退.txt"]=app.parent/"安装与回退.txt"
            require(set(expected)==set(z.namelist()) and len(expected)==len(z.namelist()),"安装 ZIP 文件列表不一致")
            for name,source in expected.items():
                saved=z.getinfo(name).external_attr>>16
                require(stat.S_ISREG(saved) and stat.S_IMODE(saved)==stat.S_IMODE(source.stat().st_mode)
                        and sha256(z.read(name)).hexdigest()==digest(source),f"安装包解压内容或权限不符 {source.name}")
        with TemporaryDirectory(prefix="paired-mac-check-") as tmp:
            home=Path(tmp).resolve()
            env={"PATH":"/usr/bin:/bin:/usr/sbin:/sbin","HOME":str(home),
                 "TMPDIR":str(home)+"/","CFFIXED_USER_HOME":str(home),"LANG":"en_US.UTF-8"}
            runtime=check_bundle(app,manifest,home,env)
        require(runtime["manifestSHA256"]==digest(path),"内置构建清单与外层摘要不一致")
        digests[arch]={**runtime,"sha256":checksum,"archiveEntries":len(expected)}
    sums=(folder/"SHA256SUMS").read_text().splitlines()
    for arch in TARGETS:
        item=index["architectures"][arch]
        require(sums.count(f"{item['sha256']}  {item['package']}")==1,"总清单缺少对应安装包摘要。")
    return index,digests


def test_vision(app):
    """Check the real nested OCR call. A bare helper may run a different slice."""
    probe = """
import os,pymupdf,json
from server import ocr
with pymupdf.open() as pdf:
    page=pdf.new_page(width=630,height=150)
    page.insert_text((24,56),"本研究共纳入118例受试者。",fontsize=25,fontname="china-s")
    page.insert_text((24,104),"CL-101 enrollment 118, completed 105.",fontsize=22)
    pix=page.get_pixmap(matrix=pymupdf.Matrix(2,2))
    scan=ocr.read_image(pix,page.rect)
    text="".join("".join(x.text.split()) for x in scan.lines)
    assert scan.status=="ok" and not scan.uncertain,scan.detail
    assert "本研究共纳入118例受试者" in text and "118,completed105" in text,text
    print(json.dumps({"process":os.uname().machine,"revision":scan.revision,"chinese":True,"english":True,"uncertain":0}))
"""
    with TemporaryDirectory(prefix="mac-vision-pair-") as home:
        env={"PATH":"/usr/bin:/bin:/usr/sbin:/sbin","HOME":home,"TMPDIR":home+"/",
             "CFFIXED_USER_HOME":home,"LANG":"en_US.UTF-8",
             "PAPERCHECK_OCR_HELPER":str(app/"Contents/MacOS/PapercheckOCR")}
        return json.loads(subprocess.check_output([app/"Contents/Resources/python/bin/python3.12","-IB","-c",probe],
                                                  cwd=home,env=env,timeout=100))


def verify(folder,proof,*,reuse=False,base=False):
    data,report=inspect(folder,check_sources=not reuse)
    for arch in TARGETS:
        package,app,_=package_paths(folder,data,arch)
        out=proof/arch
        tc=out/"TC45"
        if not reuse:
            out.mkdir(mode=0o700,parents=True,exist_ok=False)
            subprocess.run([HERE/"verify.sh",package,tc,"--headless"],cwd=ROOT,check=True)
        record=contents(tc/"verification.json")
        require(record["sha256"]==report[arch]["sha256"] and record["targetArchitecture"]==arch
                and record["manifestSHA256"]==report[arch]["manifestSHA256"]
                and record["reopenRequests"]==0,"安装验收与发布包不符")
        totals={"TC45":len(record["checks"])}
        phases=["materials","abc","office"] + ([] if base else ["trash"])
        if int(data["build"]) >= 1026:
            phases.append("triage")
        if int(data["build"]) >= 1028:
            phases.append("workbench")
        for name in phases:
            dest=out/name
            if not reuse:
                subprocess.run([sys.executable,"-IB",ROOT/"tests/macos"/f"verify_{name}.py",
                    "--app",app,"--proof-dir",dest],cwd=ROOT,check=True)
            row=contents(dest/(name+".json"))
            require(row["runtime"]=="embedded" and row["architecture"]==arch
                    and row["executionMode"]==report[arch]["executionMode"]
                    and row["manifestSHA256"]==report[arch]["manifestSHA256"]
                    and row["build"]==data["build"] and row["checks"],f"{arch} 的 {name} 验收记录不完整")
            if name=="trash":
                require(row["nativeRightClicks"]>=5 and row["unchangedFiles"]>0
                        and row["archiveIndexResultsUnchanged"] and row["privateProjectRemoved"]
                        and row["modelRequests"]==0,"回收站验收未通过")
            if name=="workbench":
                shots = row["screenshots"]
                require(row["isolatedHome"] and row["hiddenWKWebView"] and not row["persistedModel"]
                        and not row["permissionPrompts"] and row["tourLayoutChecks"]>0
                        and row["opaqueCardsWithDimmedMask"]==row["tourLayoutChecks"]
                        and all(f"tour-{mode}-{n}.png" in shots for mode in ("inspect","inspect-small")
                                for n in range(1,9)), "引导、查证详情或运行隔离验证未通过")
            if name=="triage":
                counts=row["reviewSummary"]
                require([counts[k] for k in ("submittedUnits","reviewedUnits","planned","returnedBatches",
                        "returned","admitted","pending","rejected","formalAI","formalLocal","formalJoint")]
                        ==[19,19,1,1,23,16,6,1,16,7,0]
                        and not counts["coverageLimited"] and not counts["legacy"]
                        and row["syntheticModel"]["reviewRequests"]==2
                        and row["syntheticModel"]["valid"]==row["syntheticModel"]["failed"]==1
                        and row["syntheticModel"]["failureCode"]=="invalid_json"
                        and row["syntheticModel"]["externalRequests"]==0
                        and row["afterRestart"]["accepted"]==1 and row["savedRevision"]==5
                        and row["exports"]["matchesAutomaticArchive"]
                        and row["exports"]["defaultRows"]==23
                        and row["exports"]["candidateRows"]==6 and row["exports"]["filteredRows"]==1,
                        "候选分流、重开或独立导出验收未通过")
            shots=row.get("screenshots",[])
            for f in shots:
                image=dest/f
                require(image.resolve()==image and image.is_relative_to(dest) and image.is_file(),
                        "验收截图缺失")
                if isinstance(shots,dict):
                    expected=shots[f]["sha256"] if isinstance(shots[f],dict) else shots[f]
                    require(digest(image)==expected,"验收截图内容与记录不符")
            totals[name]=len(row["checks"])
        if not base:
            vision=test_vision(app)
            require(vision["process"]==arch,"OCR 主调进程架构不符")
            report[arch]["vision"]=vision
        report[arch]["checks"]=totals
    return {"build":data["build"],"service":data["service"],"targets":report}


def main():
    parser=argparse.ArgumentParser(description="对两个 Mac 包进行隔离验证或复核已有证据")
    parser.add_argument("release",type=Path)
    parser.add_argument("proof",type=Path)
    parser.add_argument("--reuse-proof",action="store_true")
    parser.add_argument("--summary",type=Path,help="新 JSON 文件，省略时打印摘要")
    args=parser.parse_args()
    if not args.reuse_proof:
        require(not args.proof.exists(),"请使用新的验收输出目录")
    os.umask(0o077)
    require(__debug__,"验收请使用未关闭断言的 Python。")
    root=args.release.resolve()
    base=contents(root/"release.json").get("build")=="1024"
    result=verify(root,args.proof.resolve(),reuse=args.reuse_proof,base=base)
    raw=json.dumps(result,indent=2,ensure_ascii=False)+"\n"
    if args.summary:
        with args.summary.open("x",encoding="utf-8") as output:
            output.write(raw)
    print(raw,end="")


if __name__=="__main__":
    main()
