// Called by triage_flow.py. Only the private loopback desktop origin is allowed.
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {createRequire} from "node:module";
import {join} from "node:path";

const {port,model,sample,out,pw,shell,phase,session} = JSON.parse(readFileSync(0,"utf8"));
const {chromium} = createRequire(import.meta.url)(pw);
const origin = "http://127.0.0.1:"+port;
const browser = await chromium.launch({headless:true,executablePath:shell,
  args:["--disable-background-networking","--disable-sync","--no-proxy-server","--use-mock-keychain",
    "--password-store=basic","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-notifications"]});
const context = await browser.newContext({viewport:{width:1280,height:886},acceptDownloads:true,
  serviceWorkers:"block",locale:"zh-CN",reducedMotion:"reduce"});
const page = await context.newPage();
const errors = [], calls = [];
const el = id => page.locator("#"+id);
const click = id => el(id).click();
const visible = id => el(id).waitFor();
const hidden = id => el(id).waitFor({state:"hidden"});
const ready = end => page.waitForResponse(r => new URL(r.url()).pathname.endsWith(end));
const shot = name => page.screenshot({path:join(out,name+".png")});
page.setDefaultTimeout(12000);
page.on("pageerror",e => errors.push(e.message));
page.on("response",r => {if (r.status()>=400) errors.push([r.status(),new URL(r.url()).pathname]);});
await context.route("**/*",route => {
  const req = route.request(), url = new URL(req.url());
  if (url.origin !== origin) { errors.push("external request"); return route.abort(); }
  calls.push(url.pathname);
  if (url.pathname === "/" && req.isNavigationRequest())
    return route.continue({headers:{...req.headers(),"X-Papercheck-Desktop":session}});
  return route.continue();
});

async function download(name,count,formal=false) {
  for (const [fmt,button] of [["xlsx","excel"],["docx","word"]]) {
    if (formal) await click("btn-export-"+button);
    const [result,file] = await Promise.all([ready("/download"),page.waitForEvent("download"),
      click(formal ? "btn-export-confirm" : "triage-"+fmt)]);
    assert.equal(result.status(),200);
    assert.equal(Number(result.headers()["x-papercheck-count"]),count);
    assert.equal(new URL(result.url()).pathname.startsWith("/api/triage/"),!formal);
    await file.saveAs(join(out,name+"."+fmt));
    if (formal) await hidden("export-panel");
  }
}

async function decide(index,value) {
  await el("triage-list").locator("button").nth(index).click();
  const [res] = await Promise.all([ready("/triage/decide"),page.locator('[data-decision="'+value+'"]').click()]);
  assert.equal(res.status(),200);
  const view = await res.json();
  assert.equal(view.items[index].decision,value);
  await el("triage-status").filter({hasText:"已保存"}).waitFor();
  return view;
}

async function evidence(item,index) {
  const ref = [item.source,...item.related][index];
  const [response] = await Promise.all([ready("/evidence"),el("triage-refs").locator(".triage-ref").nth(index).click()]);
  assert.equal(response.status(),200);
  const detail = await response.json();
  assert.equal(detail.findingId,item.id);
  const source = [detail.source,...detail.related][index];
  assert.ok(source.found);
  assert.equal(source.locationId,ref.locationId);
  assert.equal(source.reviewExcerpt,ref.excerpt);
  await el("triage-evidence-status").filter({hasText:"已核对"}).waitFor();
  await el("triage-evidence-body").filter({hasText:ref.excerpt}).waitFor();
  return source.displayText;
}

async function inspectSavedRecord(candidate) {
  assert.equal(await el("inspect-dialog").count(),1);
  const localReads = calls.filter(p=>p==="/api/chat/list").length;
  const before = calls.filter(p => /\/(evidence|results|model|triage|recheck)(\/|$)/.test(p));
  if (candidate) await click("triage-inspect");
  else await el("findings-body").locator(".inspect-open").first().click();
  await visible("inspect-dialog");
  const body = el("inspect-content");
  await visible("inspect-origin");
  assert.equal(await page.locator('[data-inspect-command="chat"]').getAttribute("aria-pressed"),"true");
  await page.locator('[data-inspect-command="trace"]').click();
  const trace = await body.innerText();
  assert.match(trace,/本轮清单保存/);
  assert.match(trace,/本机时段|已保存|清单保存/);
  if (candidate) {
    assert.match(trace,/第 1 批第 17 条/);
    assert.ok(trace.includes(candidate.checkReason));
  }
  if (phase === "first") await shot(candidate ? "02a-待核过程" : "01a-正式意见过程");
  if (!candidate && phase === "first") {
    await el("inspect-input").fill("/");
    await visible("inspect-commands");
    await el("inspect-dialog").screenshot({path:join(out,"01b-查询命令.png")});
    await el("inspect-input").press("Escape");
    await hidden("inspect-commands");
    await visible("inspect-dialog");
  }
  for (const cmd of ["why","evidence","scope"]) {
    await el("inspect-input").fill("/" + cmd);
    await el("inspect-input").press("Enter");
    assert.equal(await page.locator('[data-inspect-command="'+cmd+'"]').getAttribute("aria-pressed"),"true");
    const answer = await body.innerText();
    assert.ok(!answer.includes("本条仅用于检查过滤后的隔离"));
    if (cmd === "why" && candidate) assert.ok(answer.includes(candidate.reason));
    if (cmd === "evidence" && candidate) assert.ok(answer.includes(candidate.source.excerpt));
    if (cmd === "scope") assert.match(answer,/19 个章节/);
    if (candidate && phase === "first") await shot("02b-" + cmd);
  }
  assert.equal(calls.filter(p=>p==="/api/chat/list").length,localReads+1);
  assert.equal(calls.filter(p=>p==="/api/chat/send").length,0);
  await click("inspect-close");
  assert.equal(await body.textContent(),"");
  assert.deepEqual(calls.filter(p => /\/(evidence|results|model|triage|recheck)(\/|$)/.test(p)),before);
}

async function testConcurrentEdit() {
  const other = await context.newPage();
  other.setDefaultTimeout(9000);
  other.on("pageerror",e => errors.push(e.message));
  try {
    await other.goto(origin);
    await other.locator("#btn-history-home").click();
    await other.locator(".history-item").getByRole("button",{name:"回看结果",exact:true}).click();
    await other.locator("#triage-open").click();
    await other.locator("#triage-state").filter({hasText:"待核实"}).waitFor();
    await decide(0,"accepted");
    const [stale] = await Promise.all([other.waitForResponse(r => r.url().endsWith("/triage/decide")),
      other.locator('[data-decision="ignored"]').click()]);
    assert.equal(stale.status(),409);
    await other.locator("#triage-status").filter({hasText:"另一窗口"}).waitFor();
    assert.equal(await other.locator("#triage-state").innerText(),"已采纳");
    await other.screenshot({path:join(out,"05a-并发反馈保护.png")});
  } finally {
    await other.close();
  }
}

async function restoreReview(view) {
  await click("btn-history-home");
  const row = page.locator(".history-item").filter({hasText:"合成研究报告.docx"});
  await row.locator(".trash-more").click();
  await click("trash-move");
  const [moved] = await Promise.all([ready("/trash/move"),click("trash-confirm")]);
  assert.equal(moved.status(),200);
  await row.waitFor({state:"hidden"});
  assert.equal(await el("triage-refs").textContent(),"");
  assert.equal(await el("triage-reason").textContent(),"");
  assert.equal(await page.evaluate(() => state.currentTask),null);
  await click("btn-trash");
  await el("trash-list").locator(".trash-restore").click();
  await el("trash-status").filter({hasText:"已恢复"}).waitFor();
  await click("trash-close");
  await row.getByRole("button",{name:"回看结果",exact:true}).click();
  const [restored] = await Promise.all([ready("/triage/list"),click("triage-open")]);
  assert.equal(restored.status(),200);
  assert.deepEqual(await restored.json(),view);
  await visible("triage-content");
  await evidence(view.items[0],0);
  await shot("09-回收站恢复后核对");
  await click("triage-return");
  await click("triage-close");
}

let step = "startup";
try {
  await page.goto(origin);
  if (phase === "first") {
    await visible("tour-layer");
    await click("tour-close");
    await hidden("tour-layer");
    step = "local model";
    await el("file-input").setInputFiles(sample);
    await click("btn-start-review");
    await visible("settings-overlay");
    await click("btn-new-model");
    await el("cfg-endpoint").fill("http://127.0.0.1:"+model+"/v1");
    await el("cfg-model").fill("case-check");
    assert.equal(await el("cfg-key").inputValue(),"");
    assert.equal(await el("cfg-remember").isChecked(),false);
    const [profile] = await Promise.all([ready("/model/session"),click("btn-save-settings")]);
    assert.equal(profile.status(),201);
    await hidden("settings-overlay");
    step = "start";
    await click("btn-start-review");
    await click("scope-confirm");
  } else {
    step = "open saved round";
    await click("btn-history-home");
    await page.locator(".history-item").filter({hasText:"合成研究报告.docx"})
      .getByRole("button",{name:"回看结果",exact:true}).click();
    assert.ok(!calls.some(p => /\/(upload|start|retry|recheck|session)$/.test(p)));
  }
  await el("results-panel").waitFor({timeout:35000});
  step = "review summary";
  assert.equal(await el("tier-select").inputValue(),"strict");
  const {identity,summary,count} = await page.evaluate(() => {
    const {projectId,taskId,documentVersion,resultId,reviewSummary} = state.currentTask;
    return {identity:{projectId,taskId,documentVersion,resultId},summary:reviewSummary,count:state.allFindings.length};
  });
  await shot(phase === "first" ? "01-审查概况" : "06-重启后清单");
  assert.deepEqual([summary.totalUnits,summary.planned,summary.submittedBatches,summary.returnedBatches],[44,3,3,3]);
  assert.deepEqual([summary.submittedUnits,summary.reviewedUnits],[44,38]);
  assert.deepEqual([summary.returned,summary.admitted,summary.pending,summary.rejected],[23,16,6,0]);
  assert.deepEqual([summary.formalAI,summary.formalLocal,summary.formalJoint,count],[16,0,0,16]);
  assert.equal(await page.evaluate(() => state.currentTask.reviewMode),"ai-only");
  assert.equal(summary.coverageLimited,true);
  assert.equal(await el("coverage-note").isVisible(),true);
  assert.match(await el("result-notice-title").innerText(),/部分内容待核实/);
  assert.equal(calls.filter(p => p.includes("/triage/")).length,0);
  step = "formal inspection";
  await inspectSavedRecord();
  step = "read candidates";
  const [response] = await Promise.all([ready("/triage/list"),click("triage-open")]);
  assert.equal(response.status(),200);
  let view = await response.json();
  assert.equal(view.items.length,6);
  assert.ok(!JSON.stringify(view).includes("本条仅用于检查过滤后的隔离"));
  await visible("triage-content");
  const item = view.items[0];
  assert.equal(item.source.excerpt,"分析采用 PBPK 模型。");
  assert.equal(await el("triage-origin").innerText(),"模型返回 · 第 1 批第 17 条");
  await shot(phase === "first" ? "02-人工核实" : "07-重启后反馈");
  step = "candidate inspection";
  await inspectSavedRecord(item);
  step = "source";
  const position = await evidence(item,0);
  if (phase === "first") {
    await shot("03-候选证据");
    const [office] = await Promise.all([ready("/office/preview"),el("triage-evidence-body").locator(".office-open").click()]);
    assert.equal(office.status(),200);
    await el("office-viewer").filter({hasText:item.source.excerpt}).waitFor();
    await shot("04-定位到本轮原稿");
    await click("office-close");
    await click("triage-return");
    step = "related evidence";
    const pair = view.items.findIndex(row => row.checkCode === "uncertain" && row.related.length === 1);
    assert.ok(pair >= 0);
    await el("triage-list").locator("button").nth(pair).click();
    const related = await evidence(view.items[pair],1);
    assert.notEqual(related,position);
    await click("triage-return");
    step = "concurrent feedback";
    assert.equal(view.revision,0);
    await testConcurrentEdit();
    step = "record decisions";
    await decide(1,"ignored");
    await decide(2,"falsePositive");
    await decide(3,"accepted");
    view = await decide(3,"pending");
    await shot("05-反馈记录");
    await download("全部候选",6);
  } else {
    await click("triage-return");
    step = "export accepted";
    await page.locator('[data-filter="accepted"]').click();
    await el("triage-export-note").filter({hasText:"已采纳候选 1 条"}).waitFor();
    await download("已采纳",1);
    await shot("08-已采纳导出");
  }
  assert.deepEqual(view.items.map(i => i.decision),["accepted","ignored","falsePositive","pending","pending","pending"]);
  assert.equal(view.revision,5);
  await click("triage-close");
  assert.equal(await el("findings-body").locator("tr").count(),count);
  if (phase === "first") {
    step = "formal exports";
    await download("正式清单",count,true);
    assert.equal(calls.filter(p => p.endsWith("/reviews/start")).length,1);
  } else {
    step = "trash restore";
    await restoreReview(view);
    assert.ok(!calls.some(p => /\/(upload|start|retry|recheck|session)$/.test(p)));
  }
  assert.deepEqual(errors,[]);
  console.log(JSON.stringify({identity,summary,position,revision:view.revision,formalCount:count,
    ...(phase === "first" ? {staleEditRejected:true} : {trashRestored:true})}));
} catch (error) {
  console.error("Step",step,"errors",errors,"last requests",calls.slice(-7));
  console.error("Status",await page.evaluate(() => ["failed-reason","review-range","review-candidates","triage-status","triage-error"]
    .map(id => document.getElementById(id)?.textContent).join(" / ")).catch(() => "unavailable"));
  console.error(await page.evaluate(()=>state.currentTask?.reviewSummary));
  await shot("debug-"+phase).catch(() => {});
  throw error;
} finally { await browser.close(); }
