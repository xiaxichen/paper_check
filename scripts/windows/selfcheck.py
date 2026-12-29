"""Papercheck Windows offline self-check. Use synthetic data only and fixed, non-identifying output."""
from __future__ import annotations
import ctypes
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import html
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
import re
import secrets
import struct
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import quote, urlencode, urlsplit
from zipfile import ZipFile


def ensure(test, step):
    if not test:
        raise CheckError(step)


class CheckError(Exception):
    pass


def hash_file(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


class Checks:
    def __init__(self):
        self.items = []

    def run(self, key, name, remedy, function, *, warning=False):
        start = time.monotonic()
        try:
            text = function()
            ensure(isinstance(text, str), "CHECK")
            state, code = "pass", ""
        except Exception as exc:
            # Neither exception messages nor paths enter the shareable report.
            text, state = remedy, "warning" if warning else "fail"
            code = str(exc) if isinstance(exc, CheckError) else type(exc).__name__
            if getattr(exc, "winerror", None):
                code += "-W" + str(exc.winerror)
            if not re.fullmatch(r"[-A-Za-z0-9_.]{1,54}", code):
                code = "CHECK"
        self.items.append(dict(test=key, name=name, status=state, code=code, detail=text,
                               ms=round((time.monotonic()-start)*1000)))
        return state == "pass"

    def skipped(self, key, name, note):
        self.items.append(dict(test=key,name=name,status="skipped",code="NOT_RUN",detail=note,ms=0))


@contextmanager
def temporary_server(server):
    with server:
        worker = threading.Thread(target=server.serve_forever,kwargs={"poll_interval":0.05},daemon=True)
        worker.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            worker.join(5)


class OfflineModel(BaseHTTPRequestHandler):
    """A throwaway loopback responder. Accept only the self-check endpoint."""
    def log_message(self,*_):
        pass

    def reply(self,data):
        b=json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type","application/json")
        self.send_header("Content-Length",str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.path != "/v1/models" or self.headers.get("Authorization"):
            self.send_error(403)
            return
        self.reply({"data":[{"id":"papercheck-local-check"}]})

    def do_POST(self):
        size=int(self.headers.get("Content-Length","0"))
        if (self.path != "/v1/chat/completions" or not 0 < size < 1000000
                or self.headers.get("Authorization")):
            self.send_error(403)
            return
        messages=json.loads(self.rfile.read(size))["messages"]
        if messages==[{"role":"user","content":"Reply OK."}]:
            payload="OK"
        else:
            request=json.loads(messages[-1]["content"])
            quote_units = [row for row in request["units"] if "分配" in row["text"]]
            rows = []
            if len(quote_units)==2:
                anchors=[{"id":u["id"],"quote":u["text"]} for u in quote_units]
                rows.append({"source":anchors[0],"related":[anchors[1]],"reason":"分配方法不一致，请核对。","category":"前后矛盾"})
            payload=json.dumps({"findings":rows}, ensure_ascii=False)
            self.server.review_count+=1
        self.reply({"choices":[{"message":{"content":payload}}]})


def local_request(port,session,url,body=None, *,file_headers=None,expected=(200,201),download=False,bootstrap=False):
    headers={"Origin":"http://127.0.0.1:"+str(port)}
    if session:
        if bootstrap:
            headers["X-Papercheck-Desktop"]=session
        else:
            headers["Cookie"]="pc_session="+session
    if file_headers:
        headers.update(file_headers)
        headers["Content-Type"]="application/octet-stream"
    elif body is not None:
        body=json.dumps(body, ensure_ascii=False).encode()
        headers["Content-Type"]="application/json"
    conn=http.client.HTTPConnection("127.0.0.1",port,timeout=75)
    try:
        conn.request("GET" if body is None else "POST",url,body,headers)
        res=conn.getresponse()
        data=res.read()
        if res.status not in expected:
            try: tag=json.loads(data)["error"]["code"]
            except Exception: tag="response"
            raise CheckError("H%d-%s"%(res.status,tag))
        if bootstrap:
            ensure(session in (res.getheader("Set-Cookie") or ""),"COOKIE")
            ensure(b"onboarding.js" in data and session.encode() not in data,"HOME")
            return
        return data if download else json.loads(data)
    finally:
        conn.close()


def samples():
    from docx import Document
    import pymupdf
    stream=BytesIO()
    doc=Document()
    doc.add_heading("文档自查 · 本机合成稿",level=1)
    doc.add_paragraph("本研究只有两组，每人只分组一次。")
    doc.add_paragraph("所有受试者的分配均由中心计算机产生的随机序列决定。")
    doc.add_paragraph("全部受试者均按出生月份的奇偶分配，未使用任何随机序列。")
    doc.add_paragraph("报告已复核。。")
    doc.save(stream)
    with pymupdf.open() as draft:
        p=draft.new_page(width=500,height=480)
        p.insert_text((45,65),"A sample has 30 observations.",fontsize=16)
        p.insert_text((45,110),"汇总已复核。。",fontsize=16,fontname="china-s")
        pdf=draft.tobytes()
    return {"docx":stream.getvalue(),"pdf":pdf}


def roundtrip_exports(api,task,count):
    from openpyxl import load_workbook
    from docx import Document
    ids={k:task[k] for k in ("projectId","taskId","documentVersion","resultId")}
    outputs={}
    for ext in ("docx","xlsx"):
        raw=api("/api/reviews/"+task["taskId"]+"/download",{**ids,"format":ext,"tier":"strict"},download=True)
        with ZipFile(BytesIO(raw)) as z:
            ensure(z.testzip() is None,"OOXML")
        if ext=="xlsx":
            wb=load_workbook(BytesIO(raw),read_only=True,data_only=False)
            try: rows=[list(r) for r in wb.active.iter_rows(values_only=True)]
            finally: wb.close()
            ensure(any(sum(v is not None for v in r)>=7 for r in rows),"XLSX_HEADER")
        else:
            word=Document(BytesIO(raw))
            rows=[[c.text for c in r.cells] for tab in word.tables for r in tab.rows]
            ensure(any(len(r)>=7 for r in rows),"DOCX_HEADER")
        detail=[[str(v or "").strip().replace("\r\n","\n") for v in row[:7]]
                for row in rows if len(row)>=7 and str(row[1]).strip() in {"Error","Warning"}]
        outputs[ext]=detail
        ensure(len(detail)==count,ext.upper()+"_COUNT")
    ensure(outputs["xlsx"]==outputs["docx"],"SEVEN_COLUMNS")


def review_test(root, checks):
    from server.store import Store
    from server.snapshot import SnapshotService
    from server.results import ResultService
    from server.orchestrator import Orchestrator
    from server.app import make_handler
    import server.app as app
    from server import __version__
    session=secrets.token_hex(32)
    materials=samples()
    db=root/"私有临时" / "Data"
    host=app.WindowsHTTPServer if sys.platform=="win32" else ThreadingHTTPServer
    provider=host(("127.0.0.1",0),OfflineModel)
    provider.review_count=0
    with temporary_server(provider) as model_port:
        store=Store(db)
        service=SnapshotService(store)
        results=ResultService(store)
        orch=Orchestrator(store,results)
        handler=make_handler(service,orch,Path(__file__).resolve().parent/"frontend",results,
                             desktop_session=session)
        httpd=host(("127.0.0.1",0),handler)
        with temporary_server(httpd) as port:
            def api(url,*args,**kw):
                return local_request(port,session,url,*args,**kw)
            def bootstrap():
                ensure(api("/api/health")["version"]==__version__,"VERSION")
                api("/",bootstrap=True)
                local_request(port,None,"/api/projects",expected=(403,401))
                api("/api/projects",{"projectId":"check","name":"自检项目"})
                back=api("/api/reviews/activity/preferences",{"tourSeen":True})
                ensure(back["tourSeen"] and api("/api/reviews/activity")["tourSeen"],"TOUR")
                return "已验证本机端口、窗口会话、拒绝无会话读写及引导偏好。"
            ensure(checks.run("S01","本机服务和会话","请检查本机回环和数据目录权限。",bootstrap),"SERVICE")
            model=api("/api/model/session",{"model":"papercheck-local-check",
                       "endpoint":"http://127.0.0.1:%d/v1"%model_port,"apiKey":"","remember":False})
            ensure(model["configured"] and not model["remote"],"MODEL")
            for ext,raw in materials.items():
                def check_report():
                    source=root/("中文 测试,标点;样本."+ext)
                    source.write_bytes(raw)
                    task=api("/api/reviews/upload",source.read_bytes(),file_headers={
                        "X-Papercheck-Name":quote(source.name),"X-Papercheck-Project":"check",
                        "X-Papercheck-Model":model["modelConfigId"],"X-Papercheck-Request":"verify-"+ext,
                        "X-Papercheck-Call-Limit":"24"})
                    task=api("/api/reviews/start",{"taskId":task["taskId"],"projectId":"check"})
                    ensure(task["status"]=="completed", "INCOMPLETE-"+ext)
                    ensure(source.read_bytes()==raw and task["sourceSha256"]==hashlib.sha256(raw).hexdigest(),"SOURCE")
                    meta=task["coverage"]["modelReview"]
                    ensure(meta["calls"]==1 and meta["status"]=="completed","INFERENCE")
                    path="/api/reviews/"+task["taskId"]+"/results/"+task["resultId"]+"?projectId=check&tier=strict"
                    saved=api(path)
                    n=saved["findingsCount"]
                    ensure(n==len(saved["findings"]) and n>0,"FINDINGS")
                    ensure(any(r["severity"]=="Error" for r in saved["findings"]),"RULE")
                    if ext=="docx":
                        found=next((r for r in saved["findings"] if r["ruleId"]=="MODEL-SEMANTIC"),None)
                        ensure(found and found["related"],"LINKS")
                        params=dict(projectId="check",documentVersion=task["documentVersion"],resultId=task["resultId"],
                                    findingId=found["id"],locationId=found["source"]["locationId"])
                        evidence=api("/api/reviews/"+task["taskId"]+"/evidence?"+urlencode(params))
                        ensure(evidence["source"]["found"] and evidence["related"][0]["found"],"LOCATOR")
                    notices=[e for e in api("/api/reviews/activity")["unread"] if e["taskId"]==task["taskId"]]
                    ensure(len(notices)==1 and notices[0]["resultId"]==task["resultId"],"NOTICE")
                    api("/api/reviews/activity/read",{"eventId":notices[0]["eventId"]})
                    before=provider.review_count
                    roundtrip_exports(api,task,n)
                    ensure(api(path)["findings"]==saved["findings"] and before==provider.review_count,"REPLAY")
                    return "合成稿审查、提醒、重开和七列 Word / Excel 导出一致。"
                checks.run("S02" if ext=="docx" else "S03","Word 审查与证据" if ext=="docx" else "PDF 审查与双导出",
                           "请核对组件完整性、临时目录和本机服务。",check_report)
            ensure(provider.review_count==2 and len(api("/api/projects/check/history")["history"])==2,"HISTORY")
    return "两份合成稿各审查一次。模拟模型只监听本机随机端口。"

def verify_install(root):
    import importlib.metadata as metadata
    checksum=root/"payload-files.json"
    doc=json.loads(checksum.read_text(encoding="utf-8"))
    ensure(doc["build"]=="1020" and doc["architecture"]=="win-x64","BUILD")
    for path,(digest,size) in doc["files"].items():
        parts=path.split("/")
        ensure(not any(item in ("","..",".") or ":" in item or "\\" in item for item in parts),"PATH")
        file=root.joinpath(*parts)
        ensure(file.is_file() and file.resolve()==file and file.stat().st_size==size and
               hash_file(file)==digest,"FILE_MISMATCH")
    packages=json.loads((root/"licenses/python-wheels.json").read_text(encoding="utf-8"))
    ensure(len(packages)==32,"WHEEL_COUNT")
    for name,data in packages.items():
        ensure(metadata.version(name)==data["version"],"VERSION")
    return f"安装清单内 {len(doc['files'])} 个文件与 32 个 Python 组件版本已复核。"


def runtime_check():
    ensure(sys.platform=="win32" and struct.calcsize("P")==8 and sys.version_info[:3]==(3,12,16),"PYTHON_X64")
    ensure(sys.flags.isolated and sys.flags.dont_write_bytecode,"ISOLATION")
    import ssl
    ssl.create_default_context()
    import numpy, pymupdf, docx, openpyxl
    ensure(float(numpy.dot(numpy.array([3,4]),numpy.array([3,4])))==25,"NUMPY")
    return "已加载 Windows x64 Python、TLS、PDF、Word、Excel 和数值运算组件。"


def vc_check():
    # Query DLLs using the system directory and the bundled interpreter directory.
    for name in ("msvcp140.dll","msvcp140_1.dll","vcruntime140.dll","vcruntime140_1.dll"):
        try:
            ctypes.WinDLL(name,winmode=0x00000800 | 0x00000200)
        except OSError:
            raise CheckError(name.upper()) from None
    return "已找到并加载 VC++ 运行库。"


def credential_check():
    from server.win_credentials import transform
    token=secrets.token_bytes(64)
    account=secrets.token_bytes(24)
    data=transform(token,account)
    ensure(data!=token and transform(data,account,decrypt=True)==token,"DPAPI")
    try:
        transform(data,account+b"x",decrypt=True)
    except OSError:
        return "当前 Windows 账户可加密并取回一次性测试值，错误标识被拒绝。"
    raise CheckError("DPAPI_SCOPE")


def check_webview(code):
    reasons={"41":"WEBVIEW_MISSING","42":"WEBVIEW_INIT","43":"WEBVIEW_BRIDGE","44":"WEBVIEW_TIMEOUT",
             "45":"WEBVIEW_RUNTIME","unverified":"UNVERIFIED"}
    ensure(str(code)=="0",reasons.get(str(code),"WEBVIEW_FAILED"))
    return "桌面程序已创建临时 WebView2 环境，并完成本地页面与窗口的消息往返。"


def check_table():
    import pymupdf
    with pymupdf.open() as draft:
        page=draft.new_page(width=360,height=240)
        for x in (30,170,300):
            page.draw_line((x,50),(x,170))
        for y in (50,90,130,170):
            page.draw_line((30,y),(300,y))
        for row,values in enumerate((("Group","Count"),("A","118"),("B","108"))):
            for x,value in zip((48,190),values):
                page.insert_text((x,75+row*40),value,fontsize=13)
        table=page.find_tables(use_layout=False).tables
        ensure(table and table[0].extract()[2][1]=="108","TABLE")
    return "PDF 原生表格已定位，指定行列读数与合成原稿一致。"


ENGLISH = [
    "Clinical safety set 46 participants","Clinical satety set 46 participants",
    "Clinical saftey set 74 participants","Unexpected typoo safty 61 participants",
    "Preliminary safety cohort 83 adults","Local satety revievv 97 records",
    "Fine print affects 54.36% of cases","PPK PRED IPRED 125/100 AUC",
]


def read_synthetic(line,ocr):
    import pymupdf
    with pymupdf.open() as doc:
        page=doc.new_page(width=650,height=125)
        page.insert_text((28,74),line,fontsize=31)
        rev,words=ocr._recognize(page.get_pixmap(dpi=144).tobytes(),page.rect)
        return len(words)==1 and words[0].text==line and not words[0].uncertain and rev>0


def word_ocr(ocr):
    import pymupdf
    with pymupdf.open() as doc:
        p=doc.new_page(width=650,height=180)
        p.insert_text((28,65),"累计抽检 37 份记录。",fontsize=24,fontname="china-s")
        p.insert_text((28,134),"Transfer profile 112 records",fontsize=26)
        rev,words=ocr._recognize(p.get_pixmap(dpi=170).tobytes(),p.rect)
        t="".join("".join(w.text.split()) for w in words if not w.uncertain)
        ensure("抽检37" in t and "112" in t and rev>0,"BILINGUAL")
    successes=sum(read_synthetic(text,ocr) for text in ENGLISH)
    ensure(successes==len(ENGLISH),f"ENGLISH_{successes}_OF_8")
    ensure(read_synthetic("Preliminary safety cohort 833 adults",ocr),"DIGIT_REPEAT")
    return "中英混排、8 句英文及 83 和 833 的重叠数字回读通过。"


def number_ocr(ocr):
    import pymupdf
    with pymupdf.open() as doc:
        p=doc.new_page(width=470,height=590)
        targets={}
        for i in range(67):
            x,y=24+(i%4)*115,35+(i//4)*32
            t=f"{i+23}.{(i*3+16)%97:02d}"
            p.insert_text((x,y),t,fontsize=14)
            targets[(i//4,i%4)]=t
        _,words=ocr._recognize(p.get_pixmap(dpi=200).tobytes(),p.rect)
    observed={}
    for w in words:
        x=(w.bbox.x0+w.bbox.x1)/2
        y=(w.bbox.y0+w.bbox.y1)/2
        cell=(round((y-30)/32),round((x-42)/115))
        if cell in targets and not w.uncertain:
            observed.setdefault(cell,[]).append((x,w.text.strip()))
    hits=sum("".join(s for _,s in sorted(observed.get(k,[])))==v for k,v in targets.items())
    ensure(hits==len(targets),f"GRID_{hits}_OF_67")
    return "67 个合成数字在 200 DPI 图中逐格复核通过，含小数点和所在行列。"


def check_storage(folder):
    from server.local_files import publish_file
    path=folder/"自查 只读,样本;复核.xlsx"
    publish_file(path,lambda f:f.write(b"original"))
    ensure(path.read_bytes()==b"original","NEW_FILE")
    initial={p.name for p in folder.iterdir()}
    try:
        publish_file(path,lambda f:f.write(b"new"))
    except FileExistsError:
        pass
    else:
        raise CheckError("DUPLICATE_ALLOWED")
    ensure({p.name for p in folder.iterdir()}==initial,"STAGING_LEFT")
    ensure(path.read_bytes()==b"original","REPLACED")
    return "中文与标点文件名可读写。目标已存在时保留了原文件。"


def evaluate(root,scratch,webview):
    checks=Checks()
    if webview=="unverified":
        checks.skipped("W01","桌面显示与消息通信","本轮仅检查审稿内核，桌面显示请在 Windows 实机另测。")
    else:
        checks.run("W01","桌面显示与消息通信","请核对 WebView2 和应用安装。若单位有策略限制，请联系 IT。",lambda:check_webview(webview))
    complete=checks.run("W02","安装文件完整性","请使用原试装包重新安装，并核对安装包的 SHA-256。",lambda:verify_install(root))
    checks.run("W03","Visual C++ 运行库","请安装或修复微软 VC++ x64 运行库，若无权限，请由 IT 协助。",vc_check)
    if not complete:
        checks.skipped("W04","业务模块","发现安装文件不一致，已停止加载业务模块。")
        return checks
    checks.run("W04","Python 与文档组件","请核对 VC++ x64 运行库及安装文件，重新运行自检。",runtime_check)
    checks.run("W05","凭据加密","请核对当前用户的加密服务。临时模型可另行验证。",credential_check)
    checks.run("W06","本地写入与重名保护","请检查本机应用数据目录的写入权限和磁盘空间。",lambda:check_storage(scratch))
    if webview=="unverified":
        checks.skipped("W08","原生保存与取消","请运行完整自检，验证桌面端独立的安全保存路径。")
    else:
        def native_file():
            result=subprocess.run([str(root/"Papercheck.exe"),"--probe-save"],cwd=root,timeout=30,
                                stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                                creationflags=subprocess.CREATE_NO_WINDOW)
            ensure(result.returncode==0,"NATIVE_SAVE")
            return "已按桌面保存流程验证两种格式、新建、取消和已有文件保护。"
        checks.run("W08","原生保存与取消","请确认安装位置和用户数据位于本地 NTFS 或 ReFS 目录。",native_file)
    checks.run("W07","PDF 表格与坐标","请检查 PDF 组件或重新安装应用。",check_table)
    checks.run("S04","本机模拟审查","请核对回环服务、临时目录及文档组件。",lambda:review_test(scratch,checks))
    def check_images():
        from server import ocr
        with ocr.document_session():
            checks.run("O02","本机文字和数字重读","识别未完全符合预期，请核对运行库、处理器及离线模型文件。",lambda:word_ocr(ocr))
            checks.run("O03","数字表格定位","个别合成数字未准确复现。请把自检结果提供给维护人员。",lambda:number_ocr(ocr),warning=True)
        return "本轮识别会话已结束。"
    checks.run("O01","离线识别会话","请复核本机离线 OCR 组件。",check_images)
    return checks



def write_report(folder, checks, build="1020"):
    rows=checks.items
    labels={"pass":"通过","fail":"需处理","warning":"待核实","skipped":"未执行"}
    counts={s:sum(r["status"]==s for r in rows) for s in labels}
    code=1 if counts["fail"] else 2 if counts["warning"] or counts["skipped"] else 0
    overall=("本机自检通过","有项目需要处理","请查看待核实项目")[code]
    data=dict(schema=1,build=build,platform="win-x64",timeUtc=datetime.now(timezone.utc).isoformat(timespec="seconds"),
              osBuild=sys.getwindowsversion().build if sys.platform=="win32" else None,
              python=".".join(str(i) for i in sys.version_info[:3]),
              result=code,counts=counts,tests=rows)
    with (folder/"Papercheck-check.json").open("x",encoding="utf-8") as handle:
        json.dump(data,handle,ensure_ascii=False,indent=2)
    body=[]
    for state in ("fail","warning","skipped","pass"):
        for test in rows:
            if test["status"]!=state:
                continue
            reason=(" · "+test["code"]) if test["code"] else ""
            body.append(f'<tr><td><span class="{state}">{labels[state]}</span></td>'
                        f'<td><b>{html.escape(test["name"])}</b><small>{test["test"]}{html.escape(reason)}</small></td>'
                        f'<td>{html.escape(test["detail"])}</td><td>{test["ms"]/1000:.1f} 秒</td></tr>')
    page="""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'">
<title>文档自查 · Windows 本机自检</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#f2f6fa;color:#243852;font:15px/1.65 'Microsoft YaHei UI','Microsoft YaHei','Segoe UI',sans-serif}
main{max-width:1010px;margin:32px auto;padding:30px 34px;border:1px solid #dae2ed;border-radius:16px;background:white}
h1{font-size:27px;margin:9px 0}h2{font-size:18px;margin:25px 0 8px}p{margin:8px 0}
header{font-size:14px;letter-spacing:.03em;color:#2655ce;font-weight:600}
.note{margin:18px 0 20px;background:#eef4ff;border-radius:9px;padding:12px 15px}
table{border-collapse:collapse;width:100%;font-size:14px}td,th{text-align:left;padding:10px 8px;border-bottom:1px solid #e2e9f2;overflow-wrap:anywhere}
td:first-child{width:88px}td:nth-child(2){width:26%}td:last-child{text-align:right;white-space:nowrap;width:79px}
small{display:block;color:#536b8c}th{background:#f1f5fa;color:#445976;font-weight:500}
span{display:inline-block;font-size:13px;padding:3px 9px;border-radius:5px;white-space:nowrap}
.pass{background:#e3f5ee;color:#08684b}.fail{background:#ffeded;color:#9d2128}.warning{background:#fff0d5;color:#824512}.skipped{background:#e9eff5;color:#516179}
@media(max-width:650px){main{margin:0;padding:16px 10px}td,th{padding:8px 4px;font-size:12px}td:first-child{width:54px}td:last-child{width:48px}span{padding:2px 4px}}
@media print{main{border:0;padding:0;margin:0}tr{break-inside:avoid}}
</style></head><body><main>"""
    page+=f"""<header>文档自查 · WINDOWS 本机自检　/　构建 {build}</header>
<h1>{overall}</h1><small>Windows 内部版本 {data['osBuild']}　·　Python {data['python']}　·　{data['timeUtc']}</small>
<div class="note">通过 {counts['pass']} 项　　需处理 {counts['fail']} 项　　待核实 {counts['warning']} 项　　未执行 {counts['skipped']} 项</div>
<table><thead><tr><th>状态</th><th>检查项目</th><th>结果与处理方法</th><th>用时</th></tr></thead><tbody>{''.join(body)}</tbody></table>
<h2>如何使用这份结果</h2>
<p>本次使用临时合成稿与本机模拟答复。实际模型服务、系统通知显示和业务稿件质量需另行试用。</p>
<p>如需反馈，请提供同目录的 <b>Papercheck-check.json</b>，可先用记事本查看。报告仅列版本、时间、检查项及固定错误代码，详情留在本机。请保留个人 API 密钥与真实稿件在获准的环境中。</p>
</main></body></html>"""
    with (folder/"Papercheck-check.html").open("x",encoding="utf-8") as handle:
        handle.write(page)
    return code


def _offline(event,args):
    if event in {"socket.connect","socket.bind","socket.getaddrinfo","socket.sendto"}:
        address=args[0] if event=="socket.getaddrinfo" else args[1]
        if isinstance(address,tuple):
            address=address[0]
        if address!="127.0.0.1":
            raise PermissionError("Local diagnostic only")


def main(argv):
    # Diagnostics are context-free. Do not accept input files, profiles, API URLs or arbitrary output paths.
    if len(argv)!=2 or not re.fullmatch(r"Run-[A-Za-z0-9_{}-]{4,75}",argv[0]):
        return 3
    root=Path(__file__).resolve().parents[3]
    base=Path(os.environ["LOCALAPPDATA"])/"PapercheckChecks"
    folder=base/argv[0]
    if not base.is_absolute() or not folder.is_dir() or folder.resolve()!=folder:
        return 3
    if (folder/"Papercheck-check.json").exists() or (folder/"Papercheck-check.html").exists():
        return 3
    # Clamp the child process and temporary work to the diagnostic's own fresh directory.
    for name in tuple(os.environ):
        if name.upper() not in {"SYSTEMROOT","SYSTEMDRIVE","WINDIR","PROCESSOR_ARCHITECTURE","NUMBER_OF_PROCESSORS"}:
            os.environ.pop(name,None)
    os.environ["ORT_DISABLE_TELEMETRY"]="1"
    # Includes no inherited document-library logging destinations or model profiles.
    os.environ["PATH"]=os.pathsep.join((str(Path(sys.executable).parent),str(Path(os.environ["SystemRoot"])/"System32"),os.environ["SystemRoot"]))
    os.environ.update(TEMP=str(folder),TMP=str(folder),TMPDIR=str(folder))
    tempfile.tempdir=str(folder)
    sys.addaudithook(_offline)
    checks=Checks()
    try:
        with tempfile.TemporaryDirectory(prefix="work-",dir=folder) as path:
            scratch=Path(path)
            os.environ.update(LOCALAPPDATA=path,APPDATA=path,HOME=path,USERPROFILE=path)
            checks=evaluate(root,scratch,argv[1])
    except Exception:
        checks.items.append(dict(test="X01",name="自检临时文件",status="fail",code="TEMP",
                                 detail="请关闭仍在使用自检临时文件的程序，再重新运行自检。",ms=0))
    return write_report(folder,checks)


if __name__=="__main__":
    sys.exit(main(sys.argv[1:]))
