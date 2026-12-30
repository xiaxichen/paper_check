// Driven by doc_import_flow.py. Only the temporary service origin is reachable.
import assert from "node:assert/strict";
import {createRequire} from "node:module";
import {readFileSync} from "node:fs";
import {join} from "node:path";
const {port,model,folder,out,pw,shell,session}=JSON.parse(readFileSync(0,"utf8"));
const {chromium}=createRequire(import.meta.url)(pw);
const origin="http://127.0.0.1:"+port;
const browser=await chromium.launch({headless:true,executablePath:shell,args:["--disable-background-networking","--disable-sync","--no-proxy-server","--use-mock-keychain","--password-store=basic","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-notifications"]});
const context=await browser.newContext({viewport:{width:1160,height:817},acceptDownloads:true,serviceWorkers:"block",locale:"zh-CN"});
const page=await context.newPage();
const errors=[], calls=[];
const el=id=>page.locator("#"+id);
const click=id=>el(id).click();
const ready=end=>page.waitForResponse(r=>new URL(r.url()).pathname.endsWith(end));
const shot=name=>page.screenshot({path:join(out,name + ".png")});
const has=(id,t)=>el(id).filter({hasText:t}).waitFor({state:"visible"});
page.on("pageerror",e=>errors.push(e.message));
page.on("response",r=>{if(r.status()>=400)errors.push([r.status(),new URL(r.url()).pathname]);});
page.setDefaultTimeout(9000);
await page.route("**/*",async route=>{
  const req=route.request(), url=new URL(req.url());
  if (url.origin!==origin){errors.push("external request");return route.abort();}
  calls.push(url.pathname);
  if (url.pathname==="/" && req.isNavigationRequest())
    return route.continue({headers:{...req.headers(),"X-Papercheck-Desktop":session}});
  return route.continue();
});
try {
  await page.goto(origin);await click("tour-close");
  await el("file-input").setInputFiles([join(folder,"合成药代报告.doc")]);
  await has("pending-name","合成药代报告.doc（转换）.docx");
  assert.equal(calls.filter(p=>p.endsWith("/materials/preview")).length,1);
  await has("doc-conversion-note","DOCX");
  await has("pending-note","已暂存");
  assert.equal(calls.filter(p=>p.endsWith("/reviews/start")).length,0);
  await shot("01-DOC");
  await click("btn-start-review");await click("btn-new-model");
  await el("cfg-endpoint").fill("http://127.0.0.1:"+model+"/v1");await el("cfg-model").fill("doc-import-fixture");
  assert.equal(await el("cfg-key").inputValue(),"");assert.equal(await el("cfg-remember").isChecked(),false);
  await click("btn-save-settings");await el("settings-overlay").waitFor({state:"hidden"});
  const [response]=await Promise.all([ready("/reviews/materials"),click("btn-start-review")]);
  assert.equal(response.status(),201);
  const {tasks:[task]}=await response.json();assert.equal(task.format,"docx");assert.equal(task.originalName,"合成药代报告.doc（转换）.docx");
  if(await el("scope-dialog").count()){await el("scope-confirm").waitFor();await click("scope-confirm")}
  await el("results-panel").waitFor(); await el("results-office").waitFor();
  const expected = await page.evaluate(() => state.currentTask?.resultId);
  assert.ok(expected);
  await shot("02-results");await click("results-office");
  for(const t of ["中文 Results","108","118","12.5","13.7","THETA(1)","Last paragraph."])await has("office-dialog",t);
  await shot("03-office");await click("office-close");
  for(const ext of ["excel","word"]){
    await click("btn-export-"+ext);const [d]=await Promise.all([page.waitForEvent("download"),click("btn-export-confirm")]);
    await d.saveAs(join(out,"合成清单."+(ext==="excel"?"xlsx":"docx")));
    await el("export-panel").waitFor({state:"hidden"});
  }
  await click("btn-review-another");await click("btn-history-home");
  await has("history-list","合成药代报告.doc（转换）.docx");await shot("04-history");
  await page.locator("#history-list .history-item > button").first().click();
  await el("results-panel").waitFor();await click("results-office");await has("office-dialog","THETA(1)");
  assert.equal(await page.evaluate(() => state.currentTask?.resultId),expected);
  assert.equal(calls.filter(p=>p==="/api/reviews/start").length,1);
  assert.equal(calls.filter(p=>p==="/api/office/preview").length,2);
  assert.deepEqual(errors,[]);
  console.log(JSON.stringify({starts:1,officeOpens:2,exports:2,tableValues:["108","118","12.5","13.7"],reviewFormat:task.format,history:true,externalRequests:0}))
} catch(error){await shot("failed");throw error}
finally{await browser.close()}
