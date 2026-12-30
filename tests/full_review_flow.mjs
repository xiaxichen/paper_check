// Started by full_review_flow.py with ephemeral loopback service and synthetic files.
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {createRequire} from "node:module";
import {join} from "node:path";
const {port,model,out,pw,shell,session,main,ref}=JSON.parse(readFileSync(0,"utf8"));
const {chromium}=createRequire(import.meta.url)(pw);
const origin = "http://127.0.0.1:"+port;
const browser = await chromium.launch({headless:true,executablePath:shell,
  args:["--disable-background-networking","--disable-sync","--no-proxy-server","--use-mock-keychain",
    "--password-store=basic","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-notifications"]});
const context = await browser.newContext({viewport:{width:1420,height:940},acceptDownloads:true,
  serviceWorkers:"block",locale:"zh-CN",reducedMotion:"reduce"});
const page = await context.newPage();
page.setDefaultTimeout(14000);
const errors = [], requests = [], cases = [];
const el = id => page.locator("#"+id);
const click = id => el(id).click();
const has = (id,hasText) => el(id).filter({hasText}).waitFor();
const shot = name => page.screenshot({path:join(out,name+".png")});
page.on("pageerror",e=>errors.push(e.message));
page.on("response",r=>{if(r.status()>=400)errors.push([r.status(),new URL(r.url()).pathname]);});
await context.route("**/*",route=>{
  const request=route.request(), url=new URL(request.url());
  if(url.origin!==origin) {errors.push("external request");return route.abort();}
  requests.push(url.pathname);
  if(url.pathname==="/" && request.isNavigationRequest())
    return route.continue({headers:{...request.headers(),"X-Papercheck-Desktop":session}});
  return route.continue();
});
const count = name => requests.filter(path=>path.endsWith("/reviews/"+name)).length;
async function walk(topic, required, prefix) {
  const before = ["scope","authorize","coverage","start"].map(count);
  const visited = new Set();
  await click("btn-tour-"+topic);
  await el("tour-layer").waitFor({state:"visible"});
  assert.equal(await el("tour-layer").getAttribute("data-context"),topic);
  while(await el("tour-layer").isVisible()) {
    const key=await el("tour-layer").getAttribute("data-target");
    assert.ok(!visited.has(key),key);
    visited.add(key);
    assert.equal(await el("tour-layer").getAttribute("data-direct"),"false",key);
    if (required.includes(key)) await shot(prefix+"-"+key);
    await el("tour-next").press("Enter");
  }
  for (const key of required) assert.ok(visited.has(key),key);
  assert.deepEqual(["scope","authorize","coverage","start"].map(count),before);
  assert.equal(await page.evaluate(()=>document.activeElement.id),"btn-tour-"+topic);
}

async function intake(folder,first) {
  await el("file-input").setInputFiles([join(out,folder,main),join(out,folder,ref)]);
  await page.getByLabel(main+" 的分类").selectOption("report");
  await page.getByLabel(ref+" 的分类").selectOption("support");
  await click("btn-material-match");
  await el("material-all").check();
  if(first) {
    await click("btn-start-review");
    await click("btn-new-model");
    await el("cfg-endpoint").fill("http://127.0.0.1:"+model+"/v1");
    await el("cfg-model").fill("coverage-fixture");
    assert.equal(await el("cfg-key").inputValue(),"");
    assert.equal(await el("cfg-remember").isChecked(),false);
    await click("btn-save-settings");
    await el("settings-overlay").waitFor({state:"hidden"});
  }
  await click("btn-start-review");
  await has("scope-body","15 行");
  await has("scope-body","16 处");
  assert.equal(count("start"),first ? 0 : 2);
  if(first) {
    await shot("01-本机清点与授权");
    await walk("scope",["scope-target","scope-notice","scope-files","scope-hidden-option","scope-cancel","scope-confirm"],"06");
    assert.equal(await el("scope-hidden").isChecked(),false);
  }
  await click("scope-confirm");
}
async function record(name,complete,changed) {
  await has("coverage-results",complete ? "自动核查完成" : "待补查 1 项");
  await has("coverage-results","主稿 16/16");
  await has("coverage-results","佐证 15/15");
  await has("coverage-results",complete ? "对照关系 15/15" : "对照关系 14/15");
  if(changed) await has("findings-body","E13");
  assert.equal(await el("findings-body").locator("tr").count(),changed ? 1 : 0);
  await shot((name==="缺少回执"?"02":changed?"04":"05")+"-"+name);
  cases.push(await page.evaluate(()=>{
    const {taskId,status,coverage} = state.currentTask;
    const {groups,calls,items} = coverage.fullReview;
    const row = items.find(r=>r.id==="R1_12");
    return {taskId,status,groups,calls,position:row.location,pair:row.status,attempts:row.attempts};
  }));
  for(const [button,ext] of [["word","docx"],["excel","xlsx"]]) {
    await click("btn-export-"+button);
    const [file] = await Promise.all([page.waitForEvent("download"),click("btn-export-confirm")]);
    await file.saveAs(join(out,name+"."+ext));
    await el("export-panel").waitFor({state:"hidden"});
  }
}
try {
  await page.goto(origin);
  await click("tour-close");
  await intake("数字改动",true);
  await record("缺少回执",false,false);
  await click("coverage-results-open");
  await has("coverage-items","重试 2 次");
  await has("coverage-items","A13:G13");
  await el("coverage-items").locator("summary").first().click();
  await has("coverage-items","299");
  assert.equal(await el("coverage-items").locator(".coverage-source").count(),1);
  await el("coverage-items").locator("summary").nth(1).click();
  await has("coverage-items","缺少回执");
  await shot("03-待补查位置与佐证原文");
  await walk("coverage",["coverage-counts","coverage-kind","coverage-query","coverage-source","coverage-receipts","coverage-item-repair","coverage-item-manual","coverage-repair","coverage-range"],"08");
  assert.equal(await el("coverage-items").locator("details[open]").count(),2);
  await el("coverage-items").getByRole("button",{name:"只补查这一项"}).click();
  await walk("coverage",["coverage-action-note","coverage-cancel-action"],"09");
  await click("coverage-do-action");
  await record("补查完成",true,true);
  await el("findings-body").locator(".inspect-open").first().click();
  await has("inspect-origin","213");
  await has("inspect-selection","coverage-fixture");
  await walk("inspect",["inspect-chat","inspect-model","inspect-trace","inspect-evidence","inspect-jump","inspect-why","inspect-scope","inspect-menu","inspect-input","inspect-submit"],"07");
  await el("inspect-input").fill("/evidence");
  await el("inspect-query").locator("button[type=submit]").click();
  await has("inspect-content","299");
  await has("inspect-content","213");
  await shot("07-两处原文");
  await el("inspect-content").locator('[data-inspect-source="1"]').click();
  await has("inspect-reader-body","299");
  await has("inspect-reader-file","E13");
  await click("inspect-reader-return");
  await click("inspect-close");
  assert.equal(requests.filter(path=>path.startsWith("/api/chat/send")).length,0);
  await click("btn-review-another");
  await intake("数字还原",false);
  await record("数字还原",true,false);
  assert.equal(count("authorize"),2);
  assert.equal(count("coverage"),1);
  assert.equal(count("start"),3);
  assert.deepEqual(errors,[]);
  console.log(JSON.stringify(cases));
} catch(error) {
  console.error(errors,requests.slice(-6),await el("message").textContent(),await el("coverage-action-note").textContent());
  console.error((await page.locator("body").innerText()).slice(-1300),cases);
  await shot("failure");
  throw error;
} finally {await browser.close();}
