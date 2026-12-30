// True local service + sealed Word/Excel snapshots. Scripted model responses.
// --focus also replays the original local source response without focus fields.
// node tests/p0_service_ui.mjs <playwright> <chromium> [new output] [python] [--focus | Vision helper [--unlabelled]]
import assert from "node:assert/strict";
import {spawn} from "node:child_process";
import {existsSync,mkdirSync,mkdtempSync,writeFileSync} from "node:fs";
import {createRequire} from "node:module";
import {tmpdir} from "node:os";
import {join,resolve} from "node:path";
import {createInterface} from "node:readline";
import {fileURLToPath} from "node:url";

const {chromium}=createRequire(import.meta.url)(process.argv[2] || "playwright");
const root=fileURLToPath(new URL("..",import.meta.url));
const home=mkdtempSync(join(tmpdir(),"papercheck-proof-"));
const env={HOME:home,CFFIXED_USER_HOME:home,TMPDIR:home,PATH:"/usr/bin:/bin",LANG:"en_US.UTF-8"};
if (process.argv[6] === "--focus") env.PC_FOCUS="1";
else if (process.argv[6]) env.PAPERCHECK_OCR_HELPER=resolve(process.argv[6]);
if (process.argv[7] === "--unlabelled") env.PC_NO_LABEL="1";
const out=process.argv[4] ? resolve(process.argv[4]) : home;
if(process.argv[4])mkdirSync(out);
const venv=join(root,"papercheck/.venv/bin/python");
const fixture=String.raw`
import json,os,sys
from http.server import ThreadingHTTPServer
from pathlib import Path
from pytest import MonkeyPatch
sys.path.insert(0,str(Path("tests").resolve()))
from test_3035_tools import MAIN, REF, answer, prepare, model, issue, ref, start, report, book
from server.activity import ReviewActivity
from server.app import make_handler
from server.orchestrator import Orchestrator
from server.results import ResultService
figures=bool(os.environ.get("PAPERCHECK_OCR_HELPER"))
focus=bool(os.environ.get("PC_FOCUS"))
phrase="完成 🧾 8 人"
repeated="首轮📖："+phrase+"。末轮🔎："+phrase+"，待核。"
def focus_inputs():
    from io import BytesIO
    from docx import Document
    from openpyxl import Workbook
    doc=Document()
    doc.add_heading("两次随访",level=1)
    doc.add_paragraph(repeated)
    sheet=Workbook()
    sheet.active.title="统计"
    sheet.active.append(["试验组","季度","入组人数","完成人数","备注","随访摘要"])
    sheet.active.append(["甲","二",9,8,"末期","长期记录。"*152+repeated])
    stream,book_stream=BytesIO(),BytesIO()
    doc.save(stream)
    sheet.save(book_stream)
    return {MAIN:stream.getvalue(),REF:book_stream.getvalue()}
def respond(packet):
    result=answer(packet)
    if packet["targets"][0]["kind"]=="main":
        if focus:
            if not packet.get("lookupResults"):
                result["lookups"]=[{"targetId":"U2","file":1,"position":"统计!F2"}]
            else:
                issue(result,"U2",ref("U2",phrase,occurrence=2),"核实末轮与首轮的人数。",
                      refs=[ref("M1R2",phrase,column=6,occurrence=2)],severity="Warning")
            return result
        if figures:
            unit=next(u for u in packet["units"] if u.get("figureBlock") and "118" in u["text"])
            issue(result,unit["id"],ref(unit["id"],unit["text"]),"请对照原图及题注核对流程人数。",
                  category="图内文字待核",severity="Warning")
            return result
        if not packet.get("lookupResults"):
            result["skillRequests"]=[{"targetId":"U2","skills":["clinical"]}]
            result["lookups"]=[{"targetId":"U2","file":1,"position":"统计!B2","query":"7"},
                               {"targetId":"U2","file":0,"section":2,"query":"可供分析"}]
        elif not packet.get("calculationResults"):
            assert packet["skillResults"][0]["cards"][0]["id"]=="clinical"
            result["calculations"]=[{"targetId":"U2","operation":"percent","id":"rate","digits":2,
                "operands":[ref("M1R2","7",column=2),ref("U4","该组可供分析为 8 人。",value="8")]}]
        else:
            assert packet["calculationResults"][0]["value"]=="87.50"
            result["assessment"]={"clinicalSkills":["clinical"]}
            issue(result,"U2",ref("U2","90%"),"需核对该组比例的分母和原始计数。",
                  reviewBasis={"criterion":"按同一组别的可供分析人数核算比例。","alternative":"先核对分母是否一致。"},
                  skillIds=["clinical"],referenceIds=["NMPA-2019-88"],
                  references=[{"kind":"domestic","title":"未核实的合成文献","referenceId":"NMPA-2019-88"}],
                  calculationIds=["rate"])
    return result
with MonkeyPatch.context() as mp:
    fake=model.__wrapped__(mp)
    fake.respond=respond
    if figures:
        from test_3035_word_images import example
        def remove_caption(doc,inline,caption):
            caption._p.getparent().remove(caption._p)
        manuscript=example(remove_caption if os.environ.get("PC_NO_LABEL") else None)
        service,task,scope=prepare(Path(sys.argv[1]),{MAIN:manuscript})
        assert scope["wordImageText"] and scope["files"][0]["imageTextParagraphs"]==[3]
    else:
        service,task,_=prepare(Path(sys.argv[1]),focus_inputs() if focus else {MAIN:report(),REF:book()})
    reviewed=start(service,task)
    assert len(reviewed["findings"])==1
    if figures:
        assert reviewed["coverage"]["wordImageRecords"][0]["blocks"]>0
    else:
        assert reviewed["status"]=="completed"
    results=ResultService(service.store)
    runner=Orchestrator(service.store,results)
    runner.activity=ReviewActivity(service.store)
    runner.activity.preferences["tourSeen"]=True
    handler=make_handler(service,runner,Path("papercheck/frontend").resolve(),results)
    with ThreadingHTTPServer(("127.0.0.1",0),handler) as http:
        print(json.dumps({"url":f"http://127.0.0.1:{http.server_port}","task":task["taskId"],
                          "requests":len(fake.requests)}),flush=True)
        http.serve_forever()
`;
const service=spawn(process.argv[5] || (existsSync(venv)?venv:"python3"),["-IB","-c",fixture,home],{cwd:root,env});
const lines=createInterface({input:service.stdout}),errors=[],log=[];
service.stderr.on("data",s=>log.push(s.toString()));
let browser,page;
try {
  const info=await new Promise((resolve,reject)=>{
    lines.once("line",s=>{try{resolve(JSON.parse(s))}catch(e){reject(e)}});
    service.once("exit",()=>reject(new Error(log.join(""))));
  });
  browser=await chromium.launch({executablePath:process.argv[3],headless:true,env,
    args:["--disable-background-networking","--no-proxy-server","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"]});
  const context=await browser.newContext({locale:"zh-CN",serviceWorkers:"block",viewport:{width:1270,height:920},reducedMotion:"reduce"});
  await context.route("**/*",async route=>{
    const url=new URL(route.request().url());
    if(url.origin!==info.url || url.pathname==="/api/chat/send"){errors.push(url.pathname);return route.abort()}
    return route.continue();
  });
  page=await context.newPage();
  page.setDefaultTimeout(5500);
  page.on("pageerror",e=>errors.push(e.stack));
  const el=id=>page.locator("#"+id), click=id=>el(id).click();
  const visible=(id,hasText)=>el(id).filter({hasText}).waitFor();
  const shot=name=>page.screenshot({path:join(out,name+".png")});
  await page.goto(info.url);
  await click("btn-history-home");
  await page.locator('.history-item[data-task="'+info.task+'"] > button').click();
  if (env.PC_FOCUS) {
    const phrase="完成 🧾 8 人", role=el("inspect-reader-body");
    await el("findings-body").locator(".inspect-open").click();
    await page.locator('[data-inspect-command="evidence"]').click();
    const open=async i=>{
      const [reply]=await Promise.all([page.waitForResponse(r=>new URL(r.url()).pathname==="/api/chat/source"),
        page.locator('[data-inspect-source="'+i+'"]').click()]);
      await role.locator(".chat-quote").waitFor();
      assert.equal(await role.locator(".chat-quote").textContent(),phrase);
      return (await reply.json()).source;
    };
    const windows=[];
    const outside=()=>page.evaluate(()=>[document.scrollingElement,...document.querySelectorAll(
      "#workspace,.table-wrap,#inspect-dialog,#inspect-content,#inspect-conversation")].map(n=>[n.scrollTop,n.scrollLeft]));
    const inView=()=>page.waitForFunction(()=>{
      const m=document.querySelector("#inspect-reader-body .is-target mark");
      if (!m) return false;
      const r=m.getBoundingClientRect();
      return [m.closest(".chat-cells"),m.closest("#inspect-reader-body")].filter(Boolean).every(container=>{
        const v=container.getBoundingClientRect();
        return r.top>=v.top-1 && r.bottom<=v.bottom+1 && r.left>=v.left-1 && r.right<=v.right+1;
      });
    },null,{timeout:1800});
    for(const i of [0,1]){
      const before=await outside();
      const data=await open(i);
      const rows=data.context.filter(r=>r.focused);
      assert.equal(rows.length,1);
      const entry=i ? rows[0].cells.find(c=>c.focused) : rows[0];
      const text=i ? entry.text : entry.excerpt;
      if(i) {
        assert.equal(entry.position,"统计!F2");
        assert.ok(text.startsWith("…") && Array.from(text).length<=700,"Long cells must be windowed.");
      }
      assert.equal(text.split(phrase).length,3);
      const left=text.slice(0,text.lastIndexOf(phrase));
      assert.ok(left.endsWith("末轮🔎：") && left.length>Array.from(left).length);
      assert.equal(entry.focusStart,Array.from(left).length);
      assert.equal(entry.focusEnd,entry.focusStart+Array.from(phrase).length);
      assert.equal(await role.locator("mark").count(),1);
      const mark=role.locator(i ? ".chat-cells > .is-target span mark" : ".chat-context > .is-target p mark");
      assert.equal(await mark.textContent(),phrase);
      assert.equal(await mark.evaluate(m=>m.previousSibling.textContent),left);
      assert.equal(await mark.evaluate(m=>m.parentNode.textContent),text);
      await inView();
      assert.deepEqual(await outside(),before,"Only the evidence reader should scroll.");
      windows.push({start:entry.focusStart,end:entry.focusEnd});
      await shot(i?"02-cell":"01-text");
      if (i) {
        await page.setViewportSize({width:390,height:590});
        await inView();
        await role.evaluate(e=>{e.style.zoom="1.25"});
        await inView();
        await shot("02-cell-compact");
        await role.evaluate(e=>{e.style.zoom=""});
        await page.setViewportSize({width:1270,height:920});
        await inView();
      }
      await click("inspect-reader-return");
    }
    // Replay the exact same sealed records without spans, as in earlier releases.
    await page.route(info.url+"/api/chat/source",async route=>{
      const response=await route.fetch(), record=await response.json();
      for(const row of record.source.context)for(const item of [row,...(row.cells || [])]){
        delete item.focusStart;
        delete item.focusEnd;
      }
      await route.fulfill({response,json:record});
    });
    for(const i of [0,1]){
      await open(i);
      assert.equal(await role.locator("mark").count(),0);
      assert.match(await role.locator(".chat-context > .is-target").innerText(),/末轮🔎：完成 🧾 8 人/);
      if(i===0)await shot("03-legacy");
      await click("inspect-reader-return");
    }
    assert.deepEqual(errors,[]);
    writeFileSync(join(out,"checks.json"),JSON.stringify({passed:true,scriptedModelCalls:info.requests,windows,legacy:2},null,2));
    console.log("PASS · Unicode second occurrence, Word paragraph, long Excel cell, legacy records without spans");
  } else if (env.PAPERCHECK_OCR_HELPER) {
    await visible("findings-body","图内文字块");
    assert.doesNotMatch(await el("findings-body").innerText(),/纵轴/);
    await click("review-breakdown");
    await visible("review-details",env.PC_NO_LABEL ? "按图片所在段落定位" : "题注第 4 段");
    if(env.PC_NO_LABEL) assert.doesNotMatch(await el("review-details").innerText(),/图 0|题注第 0/);
    await shot("01-figures");
    await click("review-breakdown");
    await el("findings-body").locator(".col-source .loc-link").click();
    await visible("evidence-body","本机识别图中文字");
    await visible("evidence-body","图内文字块");
    assert.doesNotMatch(await el("evidence-body").innerText(),/loc-docx-|纵轴/);
    const region=el("evidence-body").locator(".page-view[open]");
    await region.locator("img").waitFor();
    await region.locator("span").waitFor();
    assert.ok(await region.locator("img").evaluate(img=>img.naturalWidth>0));
    const located=await region.locator("span").evaluate(mark=>{
      const r=mark.getBoundingClientRect(), box=mark.parentNode.querySelector("img").getBoundingClientRect();
      return r.width>0 && r.height>0 && r.left>=box.left-2 && r.top>=box.top-2 && r.right<=box.right+2 && r.bottom<=box.bottom+2;
    });
    assert.ok(located,"OCR focus must be inside the verified figure");
    await shot("02-figure-block");
    await el("evidence-body").locator(".office-open").click();
    await visible("office-document",env.PC_NO_LABEL ? "插图" : "受试者流程图");
    if (env.PC_NO_LABEL) {
      assert.doesNotMatch(await el("office-document").innerText(),/受试者流程图/);
      await visible("office-location","第 3 段");
    }
    await visible("office-location","图内文字块");
    await shot("03-figure-position");
    await click("office-close");
    assert.deepEqual(errors,[]);
    writeFileSync(join(out,"checks.json"),JSON.stringify({passed:true,scriptedModelCalls:info.requests,wordFigure:true},null,2));
    console.log("PASS · macOS Vision, Word figure and block marker in the original image");
  } else {
    await visible("findings-body","未核实的合成文献");
    assert.deepEqual(await el("findings-body").locator(".ref-tag").allTextContents(),["国内依据","模型提及，出处待核"]);
    await click("review-breakdown");
    await el("review-details").locator(".investigation summary").click();
    for(const name of ["查阅原文","统计!B2","第 4 段","调阅专业资料","已随请求发出","87.50%"])await visible("review-details",name);
    const steps=el("review-details").locator(".investigation-step");
    assert.equal(await steps.count(),4);
    assert.doesNotMatch(await el("review-details").innerText(),/HIDDEN_|\b(U2|M1R2|S1)\b/);
    await shot("01-investigation");await click("review-breakdown");
    await click("btn-result-skills");await visible("skill-state","本轮已选用");
    await visible("btn-skill-filter","1 条");await click("btn-skill-filter");
    await el("findings-body").locator(".inspect-open").click();
    await page.locator('[data-inspect-command="why"]').click();
    await visible("inspect-content","先核对分母");await visible("inspect-content","87.50%");
    await shot("02-calculation");
    const jumps=el("inspect-content").locator(".calculation-card button");
    assert.equal(await jumps.count(),2);
    for(const [i,where,text] of [[0,"统计!B2","7"],[1,"第4段","8"]]) {
      await jumps.nth(i).click();
      await visible("inspect-reader-body",text);
      await el("inspect-reader-body").locator(".chat-quote").waitFor();
      const mark=el("inspect-reader-body").locator(".chat-context mark");
      assert.equal(await mark.count(),1);
      assert.equal(await mark.textContent(),i ? "该组可供分析为 8 人。" : "7");
      if (i===1) assert.equal(await el("inspect-reader-body").getByText("附录",{exact:true}).count(),1);
      assert.ok((await el("inspect-reader-file").innerText()).replace(/\s/g,"").includes(where));
      if (i===0) assert.doesNotMatch(await el("inspect-reader-body").innerText(),/OTHER_TAB|第二组|HIDDEN_/);
      await shot("0"+(3+i)+"-source");await click("inspect-reader-return");
    }
    assert.deepEqual(errors,[]);
    writeFileSync(join(out,"checks.json"),JSON.stringify({passed:true,scriptedModelCalls:info.requests,tools:4,inputs:2},null,2));
    console.log("PASS · production API, reopened clinical method, calculation and Word/Excel sources");
  }
} catch(e) {
  if(page)await page.screenshot({path:join(out,"failure.png")});
  if(errors.length)console.error(errors);
  throw e;
} finally {
  try{await browser?.close()}finally{service.kill();lines.close()}
}
