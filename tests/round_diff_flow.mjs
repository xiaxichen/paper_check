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
    await click("btn-pick-directory");await visible("archive-policy");
    for(const stage of ["first","second"]) {
      step=stage+" commit";
      const files=["临床试验报告.docx","附表.xlsx"].map(f=>join(root,stage,f));
      const [preview]=await Promise.all([ready("/materials/preview"),el("file-input").setInputFiles(files)]);
      assert.equal(preview.status(),200);
      await visible("btn-commit-materials");
      const [commit]=await Promise.all([ready("/materials/commit"),click("btn-commit-materials")]);
      const view=await commit.json();
      assert.equal(view.reports.length,1);
      assert.equal(view.materialCount,2);
      if(stage==="second") assert.equal(view.archive.versioned,1);
      await visible("material-roles");
      await click("btn-material-match");
      await page.waitForSelector("#material-list input:checked");
      if(stage==="first"){
    step="config";await click("btn-start-review");await visible("settings-overlay");
    await click("btn-new-model");
    await page.fill("#cfg-endpoint","http://127.0.0.1:"+model+"/v1");
    await page.fill("#cfg-model","case-check");
    assert.equal(await el("cfg-key").inputValue(),"");assert(!(await el("cfg-remember").isChecked()));
    const [profile]=await Promise.all([ready("/model/session"),click("btn-save-settings")]);
    assert.equal(profile.status(),201);
    await el("settings-overlay").waitFor({state:"hidden"});
      }
      step=stage+" review";
      const [started]=await Promise.all([ready("/reviews/materials"),click("btn-start-review")]);
      assert.equal(started.status(),201);
      await click("scope-confirm");
      await visible("results-panel");
      await page.waitForFunction(n=>document.querySelectorAll("#findings-body tr").length===n,
          stage==="first"?4:3);
      if(stage==="first") await click("btn-home");
    }
    step="open diff";
    await click("results-round-diff");
  }else{
    await page.waitForFunction(()=>document.getElementById("project-select").value!=="");
    await click("btn-history-home");
    const links=page.locator("#history-list .round-diff-link");
    await links.first().waitFor({state:"visible"});
    assert.equal(await links.count(),2);
    await links.first().click();
  }
  step="inspect five states";
  await visible("round-diff-dialog");
  const [request]=await Promise.all([ready("/round-diff"),click("round-diff-run")]);
  const data=await request.json();
  assert.equal(request.status(),200,data.error?.message);
  await visible("round-diff-results");
  assert.deepEqual(data.counts,{"新增":1,"两轮均有":1,"仅前轮列出":2,"记录变化":1,"本次未核实":0});
  const articles = page.locator("#round-diff-list article");
  assert.equal(await articles.count(),5);
  await shot("01-五种状态-"+phase);
  for(const key of ["仅前轮列出","两轮均有","新增","记录变化"]){
    step="verify "+key;
    await page.locator('#round-diff-filters [data-state="'+key+'"]').click();
    assert.equal(await articles.count(),data.counts[key]);
    assert.equal(await articles.first().getAttribute("data-state"),key);
    if(phase==="first")await shot("02-"+key);
  }
  const visits=[];
  for(const side of ["before","after"]) {
    for(const index of [0,1]){
      const link=page.locator('.round-diff-ref[data-side="'+side+'"][data-index="'+index+'"]');
      const [response]=await Promise.all([ready("/round-diff/evidence"),link.click()]);
      const ref=await response.json();
      assert.equal(response.status(),200,ref.error?.message);
      assert(ref.found);
      await visible("round-diff-evidence");
      const excerpt=await el("round-diff-original").innerText();
      assert(excerpt.includes(index===0?"126":side==="before"?"128":"129"));
      if(index===1) assert.equal(ref.detail.materialPosition,"入组统计!D2");
      visits.push(ref.displayText);
      if(phase==="first"&&index===1)await shot("03-单元格-"+side);
      await click("round-diff-evidence-close");
    }
  }
  assert.equal(calls.filter(x=>x.endsWith("/reviews/start")).length,phase==="first"?2:0);
  assert.equal(calls.filter(x=>x.endsWith("/reviews/materials")).length,phase==="first"?2:0);
  assert.deepEqual(errors,[]);
  console.log(JSON.stringify({counts:data.counts,visits}));
}catch(e){
   console.error("step",step,"errors",errors);
   console.error("last calls",calls.slice(-7));
   console.error("status",await el("message").innerText().catch(()=>""));
   await shot("debug-"+phase);
   throw e;
}finally{
   await browser.close();
}
