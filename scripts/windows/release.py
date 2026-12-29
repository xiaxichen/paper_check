"""Cross-assemble a Windows trial from the pinned inputs. No system trust changes."""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

sys.path.insert(0,str(Path(__file__).resolve().parent))
from stage import APP, HERE, LOCK, ROOT, SOURCE, add_sources, check_pe, inspect_payload, python_files, require, sha, stage_wheels, stage_python

LABEL = "Papercheck-1.0.0-rc.18-1020-win-x64"


def run(*args,env=None):
    cmd=subprocess.run(args,env=env,cwd=ROOT,text=True,errors="replace",stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT)
    if cmd.returncode:
        print(cmd.stdout[-3200:])
        raise RuntimeError("Build command failed: "+Path(args[0]).name)
    return cmd.stdout


def write(path,body):
    path.write_text(json.dumps(body,ensure_ascii=False,indent=2,sort_keys=True)+"\n",encoding="utf-8")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def stage_inputs():
    files=list(python_files())+[SOURCE/"requirements.txt"]
    for base in (APP,HERE):
        for path in sorted(base.rglob("*")):
            if (path.is_file() and not set(path.relative_to(base).parts) &
                    {"obj","bin","artifacts","__pycache__",".vs","tests"} and
                    path.suffix.lower() in {".nsi",".nsh",".py",".json",".csproj",".cs",".manifest",".ico",".html",".txt",".rst",".python"}):
                files.append(path)
    return {str(p.relative_to(ROOT)):sha(p) for p in files}


def definitions(tree,listing,delete):
    """Use only known paths and reject reparse directories during removal."""
    def filename(path):
        value=str(path)
        require(not any(c in value for c in ('$', '"', "'", "\n","\r",chr(96))),f"NSIS path {path.name}")
        return value
    def windows(path):
        return filename(path.relative_to(tree)).replace("/","\\")
    add=[]
    remove=["!macro RemovePayload"]
    def descend(folder):
        rel="" if tree==folder else "\\"+windows(folder)
        src=sorted(folder.iterdir())
        add.extend(['SetOutPath "$Stage'+rel+'"','IfErrors rollbackStage'])
        remove.extend([f"System::Call 'kernel32::GetFileAttributesW(w \"$Owned{rel}\")i.r8'",
                       "${If} $8 != -1","IntOp $8 $8 & 0x410","${If} $8 == 16"])
        for p in src:
            require(not p.is_symlink(), "Unexpected symlink")
            if not p.is_file():
                continue
            dest=windows(p)
            add.extend([f'File "{filename(p)}"','IfErrors rollbackStage',
                        'IfFileExists "$Stage\\'+dest+'" 0 rollbackStage'])
            remove.extend(['Delete "$Owned\\'+dest+'"',
                           'IfFileExists "$Owned\\'+dest+'" 0 +2', 'StrCpy $RemoveFailed 1'])
        for p in src:
            if p.is_dir():
                descend(p)
        if not rel:
            remove.extend(['${If} $RemoveFailed == 0','Delete "$Owned\\Uninstall.exe"',
                           'IfFileExists "$Owned\\Uninstall.exe" 0 +2','StrCpy $RemoveFailed 1','${EndIf}'])
        remove.extend(['RMDir "$Owned'+rel+'"',"${Else}","StrCpy $RemoveFailed 1","${EndIf}","${EndIf}"])
    descend(tree)
    remove.append("!macroend")
    for target,lines in ((listing,add),(delete,remove)):
        target.write_text("\n".join(lines)+"\n",encoding="utf-8-sig")


class Builder:
    def __init__(self, cache, workspace):
        self.cache=cache
        self.build=workspace
        self.bin=Path(os.environ.get("PAPERCHECK_MAKENSIS",cache/"tools/makensis/3.13/bin/makensis"))
        self.auth=Path(os.environ.get("PAPERCHECK_OSSLSIGNCODE",cache/"tools/osslsigncode/2.16/bin/osslsigncode"))
        self.certs=cache/"certs"
        self.env=dict(os.environ,NSISDIR=os.environ.get("NSISDIR",str(self.bin.parents[1]/"share/nsis")))
        self.signenv=dict(self.env)
        if os.environ.get("PC_SIGN_LIB"):
            self.signenv["DYLD_LIBRARY_PATH"]=os.environ["PC_SIGN_LIB"]
        self.name="Papercheck Internal Evaluation 1020"
        self.cert=self.certs/"trial.pem"
        self.key=self.certs/"trial.key"
        require(self.key.is_file() and self.cert.is_file(),"Supply an isolated test certificate and key")
        require(self.key.stat().st_mode & 0o077 == 0, "Signing key permissions")
        self.signer=self.build/"sign-helper"
        self.fingerprint=run("openssl","x509","-in",self.cert,"-sha256","-fingerprint","-noout").split("=")[1].strip()
        require(run(self.bin,"-VERSION",env=self.env).strip().endswith(LOCK["nsis"]), "NSIS version")
        self.tree=self.build/"payload"
        self.signer.write_text(
            "#!/bin/sh\nset -eu\numask 077\n"+
            "export DYLD_LIBRARY_PATH="+shlex.quote(self.signenv.get("DYLD_LIBRARY_PATH",""))+"\n"+
            shlex.join([str(self.auth),"sign","-certs",str(self.cert),"-key",str(self.key),
                        "-n",self.name,"-h","sha256"])+
            ' -in "$1" -out "$1.signed"\n'+
            shlex.join([str(self.auth),"verify","-CAfile",str(self.cert)])+
            ' -in "$1.signed" >/dev/null\nmv -f -- "$1.signed" "$1"\n')
        self.signer.chmod(0o700)

    def sign(self,p):
        run(self.signer,p)
        text=run(self.auth,"verify","-CAfile",self.cert,"-in",p,env=self.signenv)
        require("Signature verification: ok" in text and "Succeeded" in text,"Authenticode failure")
        (self.build/(p.name+".verify.log")).write_text(text)


    def licenses(self):
        root=self.tree/"licenses"
        shutil.copyfile(Path(self.env["NSISDIR"])/"COPYING",root/"NSIS.txt")
        for pkg in ("microsoft.netcore.app.runtime.win-x64","microsoft.windowsdesktop.app.runtime.win-x64"):
            d=self.cache/"nuget"/pkg/"10.0.16"
            for f in sorted(d.iterdir()):
                if f.name.lower().startswith(("license","third-party-notices")):
                    dest=root/pkg/f.name
                    dest.parent.mkdir(exist_ok=True)
                    shutil.copyfile(f,dest)
        for sub in ("openpyxl","et_xmlfile"):
            shutil.copytree(HERE/"licenses"/sub,root/sub)
        shutil.copyfile(HERE/"licenses/README.txt",root/"README.txt")
        require((root/"WebView2/LICENSE.txt").is_file(),"Missing WebView2 notices")
        require((root/"microsoft.netcore.app.runtime.win-x64/LICENSE.TXT").is_file(),"Missing .NET notice")
        shutil.copyfile(HERE/"欢迎使用.html",self.tree/"欢迎使用.html")

    def assemble(self):
        self.tree.mkdir(exist_ok=False)
        stage_python(self.cache,self.tree)
        stage_wheels(self.cache,self.tree)
        add_sources(self.tree)
        win=self.cache/"desktop/frozen"
        require((win/"Papercheck.exe").is_file(),"Publish the desktop application first")
        shutil.copytree(win,self.tree,dirs_exist_ok=True)
        self.licenses()
        helper=self.tree/"PapercheckCheck.exe"
        run(self.bin,"-INPUTCHARSET","UTF8","-WX","-V2","-DOUTFILE="+str(helper),HERE/"checkhost.nsi",env=self.env)
        for p in (helper,self.tree/"Papercheck.exe"):
            self.sign(p)
        for name in ("Papercheck.dll","WebView2Loader.dll","Microsoft.Web.WebView2.Wpf.dll",
                     "Microsoft.Web.WebView2.Core.dll","Microsoft.Windows.SDK.NET.dll",
                     "python/python312._pth","python/python.exe","python/Lib/site-packages/papercheck_diagnostics.py"):
            require((self.tree/name).is_file(),f"missing {name}")
        files=inspect_payload(self.tree)
        manifest={"build":LOCK["build"],"service":LOCK["version"],"architecture":"win-x64",
                  "certificateSHA256":self.fingerprint,"files":files}
        write(self.tree/"payload-files.json",manifest)
        print("payload",len(files),"files",sum(a[1] for a in files.values()),"bytes",flush=True)

    def compile(self,kind):
        manifest=read(self.tree/"payload-files.json")
        require(manifest["certificateSHA256"]==self.fingerprint,"Certificate changed")
        require(manifest["files"]==inspect_payload(self.tree),"Payload drift")
        add=self.build/"add.nsh"
        remove=self.build/"remove.nsh"
        definitions(self.tree,add,remove)
        sizes=(sum(a[1]for a in manifest["files"].values())+(self.tree/"payload-files.json").stat().st_size)//1024
        path=self.build/(LABEL+"-"+kind+".exe")
        require(not path.exists(),f"File exists: {path}")
        args=["-INPUTCHARSET","UTF8","-WX","-V3",f"-DOUTFILE={path}",
              f"-DINSTALL_LIST={add}",f"-DDELETE_LIST={remove}",f"-DINSTALL_KB={sizes}",
              f"-DSIGN_HOOK={self.signer}"]
        if kind=="Offline":
            edge=self.cache/"prereq"/LOCK["webview"]["file"]
            require(sha(edge)==LOCK["webview"]["sha256"],"WebView2 checksum")
            text=run(self.auth,"verify","-CAfile",self.certs/"msbundle.pem","-TSA-CAfile",self.certs/"msbundle.pem",
                     "-in",edge,env=self.signenv)
            require("CN=Microsoft Corporation" in text and "Signature verification: ok" in text.split("Signature Index: 1")[0],
                    "Microsoft WebView2 signature")
            args.extend(["-DWITH_WEBVIEW=1",f"-DEDGE_FILE={edge}"])
        log=run(self.bin,*args,HERE/"setup.nsi",env=self.env)
        (self.build/("nsis-"+kind+".log")).write_text(log)
        self.sign(path)
        check_pe(path,0x14c)
        print(kind,path.name,sha(path),path.stat().st_size,flush=True)


def main():
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("cache",type=Path)
    cli.add_argument("build",type=Path)
    cli.add_argument("steps",nargs="+",choices=["stage","Lite","Offline"])
    args=cli.parse_args()
    args.build.mkdir(parents=True,exist_ok=True)
    builder=Builder(args.cache.resolve(),args.build.resolve())
    info=stage_inputs()
    freeze=builder.build/"source-index.json"
    if "stage" in args.steps:
        require(not freeze.exists(),"Use a fresh directory")
        write(freeze,info)
    require(info==read(freeze),"Source changed since staging")
    for step in args.steps:
        if step=="stage":
            builder.assemble()
        else:
            builder.compile(step)
        require(info==stage_inputs(),"Source changed while building")
    builder.signer.unlink(missing_ok=True)


if __name__=="__main__":
    os.umask(0o077)
    main()
