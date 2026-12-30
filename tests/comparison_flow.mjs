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
    step="commit";
    const [prev]=await Promise.all([ready("/materials/preview"),el("zip-input").setInputFiles(join(root,"两份报告.zip"))]);
    assert.equal(prev.status(),200);
    await visible("btn-commit-materials");
    const [commit]=await Promise.all([ready("/materials/commit"),click("btn-commit-materials")]);
    const view=await commit.json();
    assert.equal(view.reports.length,2);
    await visible("material-roles");
    await click("btn-material-match");
    step="opt-in";
    await visible("comparison-enable");
    assert.equal(await el("comparison-enable").isChecked(),false);
    await el("comparison-enable").check();
    const choices=page.locator("#comparison-options input");
    assert.equal(await choices.count(),2);
    await choices.first().check();
    assert(await el("btn-start-review").isDisabled());
    await choices.last().check();
    await shot("01-互查范围");
    if(await el("btn-material-next").isVisible() && await el("btn-material-next").isEnabled())
      await click("btn-material-next");
    step="config";await click("btn-start-review");await visible("settings-overlay");
    await click("btn-new-model");
    await page.fill("#cfg-endpoint","http://127.0.0.1:"+model+"/v1");
    await page.fill("#cfg-model","case-check");
    assert.equal(await el("cfg-key").inputValue(),"");assert(!(await el("cfg-remember").isChecked()));
    const [profile]=await Promise.all([ready("/model/session"),click("btn-save-settings")]);
    assert.equal(profile.status(),201);
    await el("settings-overlay").waitFor({state:"hidden"});
    step="begin";
    const [posted]=await Promise.all([ready("/reviews/materials"),click("btn-start-review")]);
    const info=await posted.json();
    assert.equal(posted.status(),201,info.error?.message);
    assert.equal(info.tasks.length,2);
    assert(info.tasks[0].comparisonId && info.tasks[1].comparisonId===info.tasks[0].comparisonId);
    await click("scope-confirm");
    step="open results";
    await visible("results-panel");
    await click("results-comparison");
    await visible("comparison-results");
    await page.waitForFunction(()=>document.querySelectorAll("#comparison-list article").length===2);
    await shot("02-互查清单");
    step="evidence";
    await page.locator(".comparison-ref").first().click();
    const approved=()=>page.waitForFunction(()=>document.querySelector("#comparison-fallback").textContent.includes("已核对"));
    await approved();
    const a=await el("comparison-evidence-path").innerText();
    await click("comparison-next");
    await approved();
    const b=await el("comparison-evidence-path").innerText();
    assert.notEqual(a,b);
    await shot("03-跨稿原文");
    await click("comparison-evidence-close");
    step="export";
    await el("comparison-search").fill("118");
    assert.equal(await page.locator("#comparison-list article").count(),1);
    for(const fmt of ["xlsx","docx"]) {
      const [d]=await Promise.all([page.waitForEvent("download"),click("comparison-"+fmt)]);
      await d.saveAs(join(out,"互查."+fmt));
    }
    await shot("04-筛选导出");
    await el("comparison-tier").selectOption("standard");
    assert.match(await el("comparison-export-note").innerText(),/标准档全部 2 条/);
    for (const fmt of ["xlsx","docx"]) {
      const [d]=await Promise.all([page.waitForEvent("download"),click("comparison-"+fmt)]);
      assert(d.suggestedFilename().includes("标准档"));
      await d.saveAs(join(out,"手动标准."+fmt));
    }
    await click("comparison-close");
    console.log(JSON.stringify({group:info.tasks[0].comparisonId,source:a,related:b}));
  }else{
    step="reload";
    await page.waitForFunction(()=>document.getElementById("project-select").value!=="");
    const project=await el("project-select").inputValue();
    const history=await page.evaluate(async pid=>(await (await fetch("/api/projects/"+pid+"/history")).json()).history,project);
    assert.equal(history.length,2);
    await click("btn-history-home");
    await page.waitForSelector("#history-list .comparison-link");
    assert.equal(await page.locator("#history-list .comparison-link").count(),2);
    await page.locator("#history-list .comparison-link").last().click();
    await visible("comparison-results");
    assert.equal(await page.locator("#comparison-list article").count(),2);
    await shot("05-重启回看");
    assert.equal(calls.filter(x=>x.endsWith("/reviews/start") || x.endsWith("/reviews/materials")).length,0);
    console.log(JSON.stringify({group:history[0].comparisonId}));
  }
  assert.deepEqual(errors,[]);
}catch(e){
   console.error("step",step,"errors",errors);
   console.error("last calls",calls.slice(-7));
   console.error("status",await el("message").innerText().catch(()=>""));
   await shot("debug-"+phase);
   throw e;
}finally{
   await browser.close();
}
