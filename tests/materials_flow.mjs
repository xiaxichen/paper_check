// Launched by materials_flow.py with a private loopback instance and temporary HOME.
import assert from "node:assert/strict";
import {createRequire} from "node:module";
import {readFileSync} from "node:fs";
import {join} from "node:path";
const {port,model,root,out,pw,shell,phase,session,archive}=JSON.parse(readFileSync(0,"utf8"));
const {chromium}=createRequire(import.meta.url)(pw);
const origin="http://127.0.0.1:"+port;
const browser=await chromium.launch({headless:true,executablePath:shell,args:["--disable-background-networking","--disable-sync","--no-proxy-server","--use-mock-keychain"]});
const context=await browser.newContext({viewport:{width:1280,height:887},acceptDownloads:true,serviceWorkers:"block",locale:"zh-CN"});
const page=await context.newPage();
if(archive) await page.addInitScript(directory=>{
  window.webkit={messageHandlers:{papercheckWorkspace:{postMessage:async q=>{
    if(q.action==="pick")return {directory};
    if(q.action==="use")return {available:q.directory===directory};
    return {opened:false};
  }}}};
},join(root,"合成试验项目"));
const errors=[], calls=[];
const el=id=>page.locator("#"+id);
const click=id=>el(id).click();
const visible=id=>el(id).waitFor({state:"visible"});
const ready=end=>page.waitForResponse(r=>new URL(r.url()).pathname.endsWith(end));
const shot=async name=>{await page.screenshot({path:join(out,name+".png")});};
async function addBatch(name,total) {
  const [preview]=await Promise.all([ready("/materials/preview"),
    el("zip-input").setInputFiles(join(root,"samples",name))]);
  assert.equal(preview.status(),200);
  await visible("btn-commit-materials");
  assert.ok(await el("btn-material-suggest").isHidden());
  await shot("批次预览-"+total);
  const [saved]=await Promise.all([ready("/materials/commit"),click("btn-commit-materials")]);
  const view=await saved.json();
  assert.equal(saved.status(),200,view.error?.message);
  assert.equal(view.catalog,true);
  assert.equal(view.materialCount,total);
  await page.waitForFunction(n=>!state.submitting && pendingFile?.materials?.catalog &&
    pendingFile.materials.files.length===n,total);
  await shot("提交完成-"+total+"-"+view.revision);
  return view;
}
const download=async stem=>{
  for (const [button,ext] of [["excel","xlsx"],["word","docx"]]){
    await click("btn-export-"+button);
    const [response,d]=await Promise.all([ready("/download"),page.waitForEvent("download"),click("btn-export-confirm")]);
    assert.equal(response.status(),200);
    await d.saveAs(join(out,stem+"."+ext));
    await el("export-panel").waitFor({state:"hidden"});
  }
};
page.on("pageerror",e=>errors.push(e.message));
page.on("response",r=>{if(r.status()>=400)errors.push([r.status(),new URL(r.url()).pathname]);});
page.setDefaultTimeout(11000);
await page.route("**/*",async route=>{
  const req=route.request(), url=new URL(req.url());
  if (url.origin!==origin){errors.push("external request");return route.abort();}
  calls.push(url.pathname);
  if (url.pathname==="/" && req.isNavigationRequest())
    return route.continue({headers:{...req.headers(),"X-Papercheck-Desktop":session}});
  return route.continue();
});
let step="open";
try {
  await page.goto(origin);
  if(phase==="first"){
    step="intro";
    await visible("tour-layer");await click("tour-close");
    await el("tour-layer").waitFor({state:"hidden"});
    await shot("01-首页");
    step="zip";
    let view;
    if(archive) {
      await click("btn-pick-directory");await visible("archive-policy");
      const first=await addBatch("01-首次报告.zip",2);
      assert.equal(first.archive.copied,2);
      assert.equal(first.reports.length,2);
      view=await addBatch("02-补交佐证.zip",5);
      assert.equal(view.archive.copied,3);
      assert.equal(calls.filter(p=>p.includes("/model/session")||p.endsWith("/reviews/start")).length,0);
    }else{
      const [prev]=await Promise.all([ready("/materials/preview"),
        el("zip-input").setInputFiles(join(root,"samples","双报告与佐证.zip"))]);
      assert.equal(prev.status(),200);
      view=await prev.json();
    }
    assert.equal(view.reports.length,3);assert.equal(view.files.length,5);
    assert(view.reports.every(row=>!row.references.length));
    await visible("material-roles");
    await shot("02-分类");
    await click("btn-material-match");
    const refs=()=>el("material-list").locator("input:checked").evaluateAll(all=>all.map(x=>x.value.replace(/^项目资料\/02-补交佐证\//,"")).sort());
    assert.deepEqual(await refs(),[]);
    assert.ok(await el("btn-material-reset").isHidden());
    assert.match(await el("material-warning").innerText(),/未勾选佐证/);
    await click("btn-material-back");
    step="recognition";
    await click("btn-material-suggest");
    assert.equal(await page.locator("#suggest-files input:checked").count(),0);
    assert.ok(await el("suggest-confirm").isDisabled());
    await click("suggest-all");
    await page.keyboard.press("Escape");
    assert.ok(await el("material-suggest-dialog").isHidden());
    assert(!calls.includes("/api/materials/suggest"));
    await click("btn-material-suggest");
    await click("suggest-all");
    step="config";await click("suggest-settings");await visible("settings-overlay");
    await click("btn-new-model");
    await page.fill("#cfg-endpoint","http://127.0.0.1:"+model+"/v1");
    await page.fill("#cfg-model","case-check");
    assert.ok(await el("cfg-thinking").isHidden());
    assert.match(await el("cfg-thinking-value").innerText(),/跟随服务设置/);
    assert.equal(await el("cfg-key").inputValue(),"");assert(!(await el("cfg-remember").isChecked()));
    const [profile]=await Promise.all([ready("/model/session"),click("btn-save-settings")]);
    assert.equal(profile.status(),201);
    await el("settings-overlay").waitFor({state:"hidden"});
    await el("suggest-target").filter({hasText:"case-check"}).waitFor();
    assert.match(await el("suggest-notice").innerText(),/1 次.*计费.*文件名.*600 字/);
    assert.equal(await page.locator("#suggest-files input:checked").count(),5);
    assert(!calls.includes("/api/materials/suggest"));
    await page.setViewportSize({width:740,height:468});
    await shot("02b-确认识别范围");
    step="suggest";
    const [suggested]=await Promise.all([ready("/api/materials/suggest"),click("suggest-confirm")]);
    const plans=await suggested.json();
    assert.equal(suggested.status(),200,plans.error?.message);
    assert.equal(plans.calls,1);
    assert.equal(plans.reports.length,2);
    assert.equal(plans.fingerprint,view.fingerprint);
    assert.equal(plans.previewId,view.previewId);
    assert.equal(plans.thinkingMode,"service");
    assert.equal(plans.usage.total_tokens,320);
    assert.equal(calls.filter(x=>x==="/api/materials/suggest").length,1);
    assert(!calls.includes("/api/reviews/materials") && !calls.includes("/api/reviews/start"));
    await visible("suggest-apply");
    assert.match(await el("suggest-usage").innerText(),/320 Token/);
    assert.equal(await el("material-roles").locator('select').evaluateAll(rows=>rows.filter(r=>r.value==="report").length),3);
    await shot("02c-识别建议");
    await click("suggest-apply");
    await visible("material-roles");
    assert.ok(await el("btn-start-review").isHidden());
    assert.equal(await el("material-roles").locator('select').evaluateAll(rows=>rows.filter(r=>r.value==="report").length),2);
    await page.setViewportSize({width:1280,height:887});
    await click("btn-material-match");
    assert.deepEqual(await refs(),["01-临床/附表.xlsx","共用/共用说明.docx"]);
    await shot("03-确认佐证");
    await click("btn-material-next");
    assert.deepEqual(await refs(),["02-药理/附表.xlsx","共用/共用说明.docx"]);
    step="begin";
    const [posted]=await Promise.all([ready("/reviews/materials"),click("btn-start-review")]);
    const info=await posted.json();
    assert.equal(posted.status(),201,info.error?.message);
    assert.equal(info.tasks.length,2);
    assert(info.tasks.every(t=>t.thinkingMode==="service" && t.materials.files.length===3));
    await el("scope-body").filter({hasText:"2 份主稿"}).waitFor();
    assert(!calls.includes("/api/reviews/start"));
    for (const task of info.tasks) {
      const main = task.materials.main;
      const links = await el("scope-body").locator("section").filter({hasText:"对应 "+main}).allTextContents();
      assert.equal(links.length,2);
      assert.ok(links.some(row=>row.includes(main.includes("01-临床")?"01-临床/附表.xlsx":"02-药理/附表.xlsx")));
      assert.ok(links.some(row=>row.includes("共用/共用说明.docx")));
    }
    assert.match(await el("scope-target").innerText(),/case-check.*跟随服务设置/);
    assert.match(await el("scope-notice").innerText(),/费用/);
    await shot("03b-送审范围");
    await click("scope-confirm");
    await page.waitForFunction(()=>document.querySelectorAll("#findings-body tr .loc-link").length>0,null,{timeout:29000});
    await visible("results-panel");
    assert.equal(await page.locator("#findings-body tr").count(),1);
    assert.match(await el("findings-body").innerText(),/118/);
    assert.match(await el("findings-body").innerText(),/入组统计!B2/);
    if(archive){
      await visible("results-archive");
      await el("results-archive").locator("summary").click();
      assert.match(await el("results-archive").innerText(),/审查结果\/.+\.xlsx/);
      assert.match(await el("results-archive").innerText(),/审查结果\/.+\.docx/);
      await shot("严格档自动归档");
    }
    await shot("04-清单");
    step="evidence";
    const [proof]=await Promise.all([ready("/evidence"),page.locator("#findings-body tr .loc-link").first().click()]);
    assert.equal(proof.status(),200);
    assert((await proof.json()).related[0].found);
    await page.locator("#evidence-body .is-related").first().waitFor();
    const detail=await el("evidence-body").innerText();
    assert.match(detail,/108/);assert.match(detail,/入组统计!B2/);
    await shot("05-证据");
    await click("btn-evidence-close");
    step="first export"; await download("临床");
    await page.waitForFunction(async pid=>{
      const response=await fetch("/api/projects/"+pid+"/history");
      return (await response.json()).history?.filter(t=>["completed","partial"].includes(t.status) && t.resultId).length===2;
    }, info.tasks[0].projectId);
    await click("btn-history-home");
    await page.waitForSelector("#history-list .history-item");
    assert.equal(await page.locator("#history-list .history-item").count(),2);
    await shot("06-批次历史");
    step="second export";
    const second=page.locator("#history-list .history-item").filter({hasText:"群体药代动力学报告.pdf"});
    await second.getByRole("button",{name:"回看结果",exact:true}).click();
    await page.waitForFunction(()=>document.getElementById("results-file").textContent.includes("群体药代动力学报告.pdf"));
    await visible("results-panel");
    assert.equal(await page.locator("#findings-body tr .loc-link").count(),0);
    await download("药理");
    assert.equal(calls.filter(x=>x.endsWith("/reviews/start")).length,1);
    assert.equal(calls.filter(x=>x.endsWith("/reviews/materials")).length,1);
    assert.deepEqual(errors,[]);
    console.log(JSON.stringify({ids:info.tasks.map(t=>t.taskId),reports:2,unassigned:view.skipped.length,
      autoStarted:true,files:view.files.length,matched:info.tasks.map(t=>t.materials.files.length-1)}));
  }else{
    step="reload";
    await page.waitForFunction(()=>document.getElementById("project-select").value!=="");
    const project=await el("project-select").inputValue();
    const history=await page.evaluate(async pid=>(await (await fetch("/api/projects/"+pid+"/history")).json()).history,project);
    assert.equal(history.length,2);
    assert(history.every(t=>t.thinkingMode==="service" && t.coverage?.modelReview?.calls===4));
    if(archive){
      assert(history.every(t=>t.archive?.results?.status==="saved"));
      await click("btn-current-materials");
      await visible("material-roles");
      const update=await addBatch("第三次提交（修订）/02-补交佐证.zip",5);
      assert.equal(update.archive.versioned,1);
      assert(update.files.some(r=>r.archivedPath.includes("修订版 2")));
      await click("btn-remove-file");
    }
    await click("btn-history-home");
    const first=page.locator("#history-list .history-item").filter({hasText:"临床试验报告.docx"});
    await first.getByRole("button",{name:"回看结果",exact:true}).click();
    await visible("results-panel");await page.waitForSelector("#findings-body tr .loc-link");
    assert.match(await el("findings-body").innerText(),/入组统计!B2/);
    assert.equal(calls.filter(x=>x.endsWith("/reviews/start") || x.endsWith("/reviews/materials") || x.endsWith("/materials/suggest")).length,0);
    assert.deepEqual(errors,[]);
    console.log(JSON.stringify({ids:history.sort((a,b)=>a.materials.index-b.materials.index).map(t=>t.taskId)}));
  }
}catch(e){
   console.error("step",step,"errors",errors);
   console.error("last calls",calls.slice(-7));
   console.error("status",await el("message").innerText().catch(()=>""));
   await shot("debug-"+phase);
   throw e;
}finally{
   await browser.close();
}
