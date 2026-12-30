// Offline UI regression. Every request, including the document and the images,
// is fulfilled from source files or synthetic typesetting fixtures in memory.
// node scripts/check_pdf_vision_ui.mjs [path-to-playwright] [path-to-chromium]
import {scopeReply} from "../tests/coverage_fixture.mjs";
import { strict as assert } from "node:assert";
import { existsSync, mkdtempSync, readdirSync } from "node:fs";
import { createRequire } from "node:module";
import { homedir, tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const [playwright, executable] = process.argv.slice(2);
const cached = join(homedir(), ".cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright");
const { chromium } = createRequire(import.meta.url)(playwright || (existsSync(cached) ? cached : "playwright"));
const cache = join(homedir(), "Library/Caches/ms-playwright");
const installed = existsSync(cache) && readdirSync(cache).filter(n => n.startsWith("chromium_headless_shell-"))
  .map(n => join(cache, n, "chrome-headless-shell-mac-arm64/chrome-headless-shell")).find(existsSync);
const out = mkdtempSync(join(tmpdir(), "papercheck-pdf-ui-"));
const frontend = fileURLToPath(new URL("../papercheck/frontend/", import.meta.url));
const browser = await chromium.launch({headless:true, executablePath:executable || installed || undefined});
const context = await browser.newContext({viewport:{width:1376,height:850}, offline:true, serviceWorkers:"block", locale:"zh-CN"});
const page = await context.newPage();
page.setDefaultTimeout(10000);
const origin = "https://papercheck.test";
const projectId = "mock-project";
const errors = [], posts = [], pagesRead = [], previews = [];
const profiles = ["a","b","c","d"].map((key,i) => ({
  modelConfigId:"session-" + key.repeat(32), configured:true, remote:true,
  model:i === 1 ? "example-text" : "deepseek-flash", host:i === 1 || i === 3 ? "example.test" : "api.deepseek.com",
  thinkingMode:i===1 || i===3 ? "service":"enabled",thinkingSupported:i!==1 && i!==3,
  ...(i === 1 ? {} : {imageSupported:i !== 3})
}));
const [flash, textOnly, oldFlash, otherHost] = profiles;
const profileFor = id => profiles.find(p => p.modelConfigId === id);
const history = [];
const create = (name, status, model, modelCallLimit = 24, vision = false) => {
  const id = String(history.length + 1);
  const task = {projectId,reviewMode:"ai-only", taskId:"task-" + id, originalName:name, format:name.split(".").pop().toLowerCase(),
    modelIdentity:{host:model.host,model:model.model,remote:model.remote}, modelConfigId:model.modelConfigId,
    thinkingMode:model.thinkingMode,modelCallLimit, ...(vision ? {pdfVision:true} : {}),
    documentVersion:"version-" + id, sourceSha256:name, status, sequence:1, createdAt:"2026-12-27T04:30:00Z",
    coverage:{modelReview:{calls:0,status:"pending"}}};
  history.push(task);
  return task;
};
const byId = id => history.find(t => t.taskId === id);
const coverage = (status, limit, covered = 8) => ({
  modelReview:{status, calls:covered + 2},
  pdfVision:{enabled:true, status, totalPages:134, plannedPages:[3,4,6,12], reviewedPages:[3], unreviewedPages:[12,4,6],
    readBatches:2, plannedReadBatches:3, transcribedPages:[3,4],
    failedPages:[6], textBatches:41, coveredTextBatches:covered,
    unreviewedTextPages:Array.from({length:57},(_,i)=>78+i), estimatedCalls:103, calls:2, limit,
    reason:status === "partial" ? "部分图表需手动核对。" : "",
    details:[{page:3,kinds:["table"],status:"completed",blocks:1,rows:2},
      {page:4,kinds:["table","figure"],status:"partial",blocks:2,rows:3,reason:"局部文字模糊。"},
      {page:6,kinds:["scan"],status:"failed",reason:"读图失败。"},
      {page:12,kinds:["restricted","layout"],status:"skipped",reason:"超过上限。"}]}
});
function finish(task) {
  task.sequence = 50;
  task.status = task.pdfVision ? "partial" : "completed";
  task.coverage = task.pdfVision ? coverage("partial",task.modelCallLimit,22) : {modelReview:{status:"completed",calls:1}};
  task.resultId = "result-" + task.taskId;
  return task;
}
const failed = create("待重试.pdf","failed",textOnly);
const paused = create("暂停图文.pdf","interrupted",flash,96,true);
paused.coverage = coverage("running",96);
const old = create("暂停旧稿.pdf","interrupted",flash);
const queued = create("排队稿.pdf","queued",flash,240,true);
const unavailable = finish(create("无读图记录.pdf","queued",flash,96,true));
unavailable.coverage.pdfVision = {enabled:false,status:"unavailable",reason:"原页暂不可用。",limit:96};
const finding = {id:"W1", category:"排版样例", severity:"Warning", ruleId:"MODEL-PDF-VISION",
  source:{locationId:"L3", pageNo:3, extractedBy:"vision", excerpt:"样稿甲"},
  related:[{locationId:"L4", pageNo:4, extractedBy:"vision", excerpt:"样稿乙"}], reason:"检查页码样式。"};
const located = ref => ({found:true,isFallback:true,locationId:ref.locationId,previewDpi:72,reviewExcerpt:ref.excerpt,
  displayText:"第 " + ref.pageNo + " 页 · AI 读图（请对照原页）",
  detail:{pageNo:ref.pageNo,source:"vision",bbox:{x0:40,y0:110,x1:140,y1:165}}});
const sheet = '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="550"><rect width="100%" height="100%" fill="white"/><rect x="40" y="110" width="100" height="55" fill="#bed2f3"/></svg>';
let lead, running = 8, mismatched = false, upgrade = false;
page.on("pageerror", error => errors.push(error.message));
await context.route("**/*", async route => {
  const req = route.request();
  const {origin:host,pathname:path,searchParams:query} = new URL(req.url());
  const json = data => route.fulfill({json:data});
  const png = () => route.fulfill({contentType:"image/svg+xml",body:sheet});
  if (host !== origin) { errors.push("Unexpected origin"); return route.abort(); }
  if (["/","/app.js","/inspection.js","/inspection.css","/review-chat.js","/diagnostics.js","/models.js","/api.js","/styles.css","/skills.js","/progress-view.js","/review-tracker.js","/activity.js","/onboarding.js","/onboarding.css","/review-terms.js","/review-terms.css"].includes(path))
    return route.fulfill({path:join(frontend,path === "/" ? "index.html" : path)});
  if (path === "/api/reviews/activity") return json({active:[],unread:[],notifyOnFinish:true,detailsOpen:false});
  if (path === "/api/projects") return json({projects:[{projectId,name:"离线界面测试"}]});
  if (path === "/api/health") return json({version:"mock"});
  if (path === "/api/model/profiles") return json({profiles:profiles.map(p => {
    const item = {...p};
    if (p === oldFlash && !upgrade) delete item.imageSupported;
    return item;
  })});
  if (path === "/api/model/capability") return json(profileFor(query.get("modelConfigId")));
  if (path.endsWith("/history")) return json({history:history.map(task => {
    const {coverage:cov,...rest} = task;
    if (!cov.pdfVision) return rest;
    const {details,...pdfVision} = cov.pdfVision;
    return {...rest,coverage:{pdfVision,modelReview:{calls:cov.modelReview.calls}}};
  })});
  if (path.endsWith("/pdf-vision")) {
    const number = Number(query.get("page"));
    const task = byId(query.get("taskId"));
    if (query.get("resultId") !== task.resultId || query.get("documentVersion") !== task.documentVersion ||
        path !== "/api/projects/" + projectId + "/pdf-vision") errors.push("Wrong binding");
    if (query.get("preview") === "page") { previews.push(number); return png(); }
    pagesRead.push(number);
    const block = {kind:"table",label:"样式 <b>保留原文</b>", columns:["栏目","样例"],
      rows:[["甲","<img src=x>"],["乙","00.010"]]};
    return json({projectId,taskId:task.taskId,resultId:task.resultId,page:number,documentVersion:mismatched ? "old" : task.documentVersion,
      status:number === 4 ? "unclear" : "ok",blocks:number === 4 ? [{...block,continuesFrom:3,continuationLabel:"表二",continuedRow:"乙"},
        {kind:"figure",label:"示意",columns:["项目","图例"],rows:[["线形","实线"]]}] : [block]});
  }
  if (req.method() === "POST") {
    const data = path.endsWith("/upload") ? req.headers() : req.postDataJSON();
    posts.push({path,data});
    if (path === "/api/model/session") {
      if (data.modelConfigId === oldFlash.modelConfigId) upgrade = true;
      return json(profileFor(data.modelConfigId));
    }
    if (path.endsWith("/upload")) {
      const name = decodeURIComponent(data["x-papercheck-name"]);
      const task = create(name,"queued",profileFor(data["x-papercheck-model"]),data["x-papercheck-call-limit"],
        data["x-papercheck-pdf-vision"] === "1");
      if (name === "长稿.PDF") lead = task;
      return json(name === "范围错配.pdf" ? {...task,pdfVision:true} : task);
    }
    const task = byId(data.taskId);
    if (path.endsWith("/recheck") || path.endsWith("/retry"))
      return json(create(task.originalName,"queued",profileFor(data.modelConfigId),data.modelCallLimit,data.pdfVision));
    if (path.endsWith("/scope") || path.endsWith("/authorize")) return json(scopeReply(history,data,path.split("/").at(-1)));
    if (path.endsWith("/resume") || path.endsWith("/start")) {
      if (task === lead) return json({...task,status:"reviewing",coverage:coverage("running",96,running)});
      return json(finish(task));
    }
  }
  const task = byId(path.split("/")[3]);
  if (path.endsWith("/progress")) {
    if (task === lead) return json(running ? {...task,status:"reviewing",coverage:coverage("running",96,running)} : finish(task));
    return json(task);
  }
  if (path.includes("/results/")) return json({...task,header:{originalName:task.originalName,tier:query.get("tier"),
    checkedScope:task.coverage,restrictedNote:task === lead ? "样例 · 部分页受限" : ""},findings:task === lead ? [finding] : []});
  if (path.endsWith("/evidence")) return query.get("preview") ? png() :
    json({...task,source:located(finding.source),related:finding.related.map(located)});
  errors.push("Unexpected URL " + path);
  return route.abort();
});

const el = id => page.locator("#" + id);
const click = id => el(id).click();
const visible = id => el(id).waitFor();
const waitText = (id,word) => el(id).filter({hasText:word}).waitFor();
const shots = name => page.screenshot({path:join(out,name + ".png")});
const calls = endpoint => posts.filter(p => p.path.endsWith("/" + endpoint)).map(p => p.data);
const historyButton = task => page.locator(".history-item").filter({hasText:task.originalName})
  .filter({hasText:task.documentVersion.slice(-8)}).locator("button");
const file = name => el("file-input").setInputFiles({name,mimeType:"application/octet-stream",buffer:Buffer.from("UI-only")});
async function use(model,limit) {
  await click("btn-open-settings");
  await page.locator("[data-saved='" + model.modelConfigId + "'] .entry-info").click();
  if (limit) {
    await el("review-budget").locator("summary").click();
    await waitText("review-budget","可能增加费用");
    assert.equal(await el("cfg-call-limit").count(),0);
    await page.evaluate(value=>sessionStorage.setItem("papercheck.modelCallLimit",value),limit);
  }
  await click("btn-save-settings");
  await el("settings-overlay").waitFor({state:"hidden"});
}
async function notice(id, vision, limit, model = flash) {
  const usage = limit === "all" ? "按实际内容安排请求" : limit + " 次";
  await waitText(id,usage);
  if (vision) await waitText(id,"各页图像");
  const text = await el(id).innerText();
  assert(text.includes(model.host) && text.includes(usage) && text.includes("费用"),text);
  assert.equal(text.includes("各页图像"), vision, text);
  assert(text.includes("思考") || text.includes("原设置未记录"), text);
}
async function result(expected) {
  await el("recheck-overlay").waitFor({state:"hidden"});
  await el("scope-dialog").waitFor({state:"hidden"});
  if (expected) await page.waitForFunction(id => state.currentResultId === "result-" + id,expected.taskId);
  await visible("results-panel");
  await waitText("results-count","严格档");
}
async function upload(name, vision, limit, model) {
  await file(name);
  await notice("pending-note",vision,limit,model);
  await click("btn-start-review");
  await click("scope-confirm");
  await result(history.at(-1));
  const req = calls("upload").at(-1);
  assert.equal(req["x-papercheck-pdf-vision"],vision ? "1" : undefined);
  assert.equal(req["x-papercheck-call-limit"],String(limit));
  assert.equal(await el("vision-report").isVisible(),vision);
  assert.equal(await el("btn-vision-records").isVisible(),vision);
}
async function historyEntry(task) {
  await click("btn-history-home");
  await historyButton(task).click();
}

try {
  await page.goto(origin);
  await waitText("service-state","已连接");
  await file("长稿.PDF");
  await click("btn-start-review");
  await page.locator("[data-saved='" + flash.modelConfigId + "'] .use-model").click();
  await el("settings-overlay").waitFor({state:"hidden"});
  await notice("pending-note",true,"all");
  assert.equal(calls("upload").length,0);
  assert.equal(await page.evaluate(() => sessionStorage.getItem("papercheck.modelCallLimit")),null);
  assert(await page.evaluate(() => $("pending-note").getBoundingClientRect().bottom <= $("btn-start-review").getBoundingClientRect().top));
  await shots("01-staged");
  await click("btn-start-review");
  await click("scope-confirm");
  await waitText("status-vision","8/41 批");
  await waitText("status-vision","转录 2/3 批");
  assert.equal(calls("upload")[0]["x-papercheck-pdf-vision"],"1");
  assert.equal(calls("upload")[0]["x-papercheck-call-limit"],"all");
  await el("status-vision").locator("summary").click();
  running = 15;
  await waitText("status-vision","15/41 批");
  assert(await el("status-vision").locator("div").isVisible());
  await shots("02-progress");
  running = 0;
  await result();
  await waitText("results-vision","1/4 页");
  await shots("03-results");
  await page.setViewportSize({width:390,height:844});
  await shots("03-mobile-results");
  assert(await el("workspace").evaluate(e => e.scrollWidth <= e.clientWidth));
  assert(await el("btn-recheck").evaluate(e => e.getBoundingClientRect().right <= $("tier-select").getBoundingClientRect().left));
  await page.setViewportSize({width:1376,height:850});
  await el("results-vision").locator("summary").click();
  const scope = await el("results-vision").innerText();
  assert(!scope.includes("上限 all 次"));
  for (const s of ["预计 103 次","57 页未查全","文字未查全 · 第 78–134 页","图页未查全 · 第 4、6、12 页",
                   "图页复核失败 · 第 6 页","已返回转录记录 · 第 3–4 页","局部文字模糊","本轮已计 24 次","其中图文 2 次"]) assert(scope.includes(s),s);
  await shots("04-coverage");
  assert.equal(pagesRead.length,0);
  await waitText("findings-body","AI 读图");
  for (const role of ["source","related"]) {
    await page.locator(".col-" + role + " .loc-link").click();
    const panel = page.locator(".is-" + role);
    await panel.filter({hasText:"AI 读图 · 请对照原图"}).waitFor();
    await panel.locator(".page-view span").waitFor();
    assert.deepEqual(await panel.locator(".page-view span").evaluate(e =>
      [e.style.left,e.style.top,e.style.width,e.style.height]),["10%","20%","25%","10%"]);
    if (role === "source") await shots("05-location");
    await click("btn-evidence-close");
  }
  await click("btn-vision-records");
  await waitText("evidence-body","00.010");
  assert.deepEqual(pagesRead,[3]);
  assert.equal(await el("vision-page").locator("option").count(),2);
  assert.equal(await page.locator(".vision-blocks b,.vision-blocks img").count(),0);
  await page.locator(".vision-original img").waitFor();
  await el("vision-page").selectOption("4");
  await waitText("evidence-body","首行接“乙”");
  await waitText("evidence-body","续自第 3 页 · 表二");
  await waitText("evidence-body","局部文字模糊");
  await page.waitForFunction(() => document.querySelector(".vision-original img")?.naturalWidth > 0);
  assert.equal(await page.locator(".vision-blocks table").count(),2);
  await shots("06-records");
  await page.locator(".vision-original").click();
  assert.equal(await page.locator(".vision-original").getAttribute("aria-pressed"),"true");
  await page.setViewportSize({width:390,height:844});
  assert(await el("evidence-panel").evaluate(e => e.scrollWidth <= e.clientWidth));
  await shots("07-mobile-records");
  await page.setViewportSize({width:1060,height:680});
  mismatched = true;
  await el("vision-page").selectOption("3");
  await waitText("evidence-body","版本不符");
  assert.equal(await page.locator(".vision-blocks").count(),0);
  assert.deepEqual(previews,[3,4]);
  mismatched = false;
  await click("btn-evidence-close");
  assert.equal(await page.evaluate(()=>document.activeElement.id),"btn-vision-records");
  await click("btn-history-home");
  await waitText("history-list","1/4 页");
  await waitText("history-list","最多请求 240 次");
  await shots("08-history");
  const starts = calls("start").length;
  await historyButton(lead).click();
  await result();
  assert.equal(calls("start").length,starts);
  assert.equal(pagesRead.length,3);
  await click("btn-recheck");
  await el("recheck-model").selectOption(oldFlash.modelConfigId);
  await notice("recheck-note",false,"all");
  await click("btn-recheck-confirm");
  await notice("recheck-note",true,"all");
  await waitText("recheck-error","尚未发送稿件");
  assert.equal(calls("recheck").length,0);
  await shots("09-recheck");
  await click("btn-recheck-confirm");
  await click("scope-confirm");
  await result(history.at(-1));
  assert.equal(calls("recheck")[0].pdfVision,true);
  assert.equal(calls("recheck")[0].modelCallLimit,"all");
  assert.equal(calls("session").filter(p => p.modelConfigId === oldFlash.modelConfigId).length,1);
  assert.equal(await el("findings-body").locator("tr").count(),0);
  await click("btn-vision-records");
  await waitText("evidence-body","00.010");
  await click("btn-evidence-close");
  await click("btn-recheck");
  await el("recheck-model").selectOption(textOnly.modelConfigId);
  await notice("recheck-note",false,"all",textOnly);
  await click("btn-recheck-confirm");
  await click("scope-confirm");
  await result(history.at(-1));
  assert.equal("pdfVision" in calls("recheck")[1],false);
  assert.equal(calls("recheck")[1].modelCallLimit,"all");
  assert(await el("vision-report").isHidden());
  await click("btn-review-another");
  await upload("旧接口.pdf",false,"all",textOnly);
  await click("btn-review-another");
  await use(otherHost);
  await upload("同名模型.pdf",false,"all",otherHost);
  await click("btn-review-another");
  await use(flash);
  await upload("排版稿.docx",false,"all",flash);
  await click("btn-review-another");
  await file("切换.pdf");
  await notice("pending-note",true,"all");
  await file("切换.docx");
  await notice("pending-note",false,"all");
  await use(flash,"24");
  await page.reload();
  await waitText("model-state-text","deepseek-flash");
  await upload("用户上限.pdf",true,"all",flash);
  await historyEntry(unavailable);
  await result();
  await waitText("results-vision","读图不可用");
  assert(await el("btn-vision-records").isHidden());
  await historyEntry(failed);
  await notice("retry-target",true,"all");
  await click("btn-retry");
  await visible("btn-cancel-retry");
  assert.equal(calls("retry").length,0);
  await click("btn-cancel-retry");
  await click("btn-retry");
  await shots("10-retry");
  await click("btn-retry");
  await click("scope-confirm");
  await result(history.at(-1));
  assert.equal(calls("retry")[0].pdfVision,true);
  assert.equal(calls("retry")[0].modelCallLimit,"all");
  await historyEntry(paused);
  await notice("resume-target",true,96);
  await waitText("status-vision","已暂停");
  await shots("11-resume");
  await click("btn-resume");
  await result();
  await historyEntry(old);
  await notice("resume-target",false,24);
  await click("btn-resume");
  await result();
  assert.equal(calls("resume").length,2);
  assert(calls("resume").every(p => !("pdfVision" in p) && !("modelCallLimit" in p)));
  await historyEntry(queued);
  await result();
  assert(calls("start").every(p => !("pdfVision" in p) && !("modelCallLimit" in p)));
  await click("btn-review-another");
  await use(flash,"240");
  await upload("长稿二.pdf",true,"all",flash);
  await click("btn-review-another");
  await use(textOnly,"auto");
  await historyEntry(failed);
  await notice("retry-target",false,"all",textOnly);
  await click("btn-retry");
  await click("scope-confirm");
  await result(history.at(-1));
  assert.equal("pdfVision" in calls("retry")[1],false);
  await click("btn-review-another");
  await file("范围错配.pdf");
  await notice("pending-note",false,"all",textOnly);
  const confirmed = calls("start").length;
  await click("btn-start-review");
  await waitText("message","发送范围");
  assert.equal(calls("start").length,confirmed);
  assert.deepEqual(errors,[]);
  console.log(JSON.stringify({passed:true,externalRequests:0,uploads:calls("upload").length,
    retries:calls("retry").length,rechecks:calls("recheck").length,resumes:calls("resume").length,
    pagesRead,previews,output:out}));
} catch (error) {
  await shots("failure");
  console.error({out,errors});
  throw error;
} finally {
  await browser.close();
}
