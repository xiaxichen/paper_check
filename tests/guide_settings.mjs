// node tests/guide_settings.mjs [playwright-package] [chromium-executable]
// Real frontend, synthetic local records. No servers, provider calls or user profiles.
import assert from "node:assert/strict";
import {mkdtempSync, rmSync} from "node:fs";
import {createRequire} from "node:module";
import {tmpdir} from "node:os";
import {join} from "node:path";
import {fileURLToPath} from "node:url";

const {chromium} = createRequire(import.meta.url)(process.argv[2] || "playwright");
const root = fileURLToPath(new URL("../papercheck/frontend/", import.meta.url));
const origin = "https://guide-settings.test";
const saved = {modelConfigId:"session-"+"a".repeat(32), model:"mock-Q7", host:"provider-Q7.invalid",
  hasKey:true, remote:true, imageSupported:true};
const other = {...saved, modelConfigId:"session-"+"b".repeat(32), model:"other-Q7", imageSupported:false};
const skills = ["AI03","AI04"].map((id,i) => ({id, directions:[id], name:i ? "数字-Q7" : "结构-Q7",
  scope:"测试范围-Q7", example:"测试样例-Q7", limit:"适用条件-Q7", status:"screened"}));
const issue = {id:"01", directions:["AI04"], severity:"Warning", category:"数值", reason:"测试说明-Q7",
  source:{locationId:"first", positionText:"第 1 章", excerpt:"测试摘录-Q7"}, related:[]};
const trace = "f".repeat(16);
const events = ["model.profiles","review.start"].map((action,i) => ({
  action, traceId:i ? "e".repeat(16) : trace, stage:i ? "review.task" : "profile.index",
  timestamp:"2026-12-29T01:03:00Z", durationMs:21, outcome:"failed", code:i ? "timeout" : "index_invalid"
}));
function record(taskId, status, interruptKind) {
  return {taskId, status, projectId:"p", originalName:taskId+"-Q7.docx", format:"docx",
    documentVersion:"v-"+taskId, resultId:status==="completed" ? "stored" : null, sequence:3,
    createdAt:"2026-12-29T01:03:00Z", modelIdentity:saved, modelConfigId:saved.modelConfigId,
    modelCallLimit:taskId==="unexpected" ? "all" : 24,
    coverage:{modelReview:{calls:3,status}, reviewSkills:{skills}, okPageCount:19,
      structuralIndex:{sectionCount:19}, fixedPreviewPageCount:3},
    failureReason:status==="failed" ? "模型鉴权失败 401" : "",
    progress:{phase:"ai", step:"semantic", unit:"batches", processed:2, total:6, revision:3,
      elapsedMs:7000, stageMs:{reading:1000,local:2000,ai:4000,saving:0}, interruptKind,
      inFlight:status==="reviewing" ? 1 : 0, restricted:1, skipped:0, timingAvailable:true}};
}
const tasks = [record("ready","completed"),record("failed","failed"),record("paused","interrupted","manual"),
  record("unexpected","interrupted","unexpected"),record("active","reviewing")];
const errors = [], reads = [], layoutErrors = [];
let brokenProfiles = false, noLogs = false, lost = false;
async function serve(route) {
  const req = route.request(), {origin:host,pathname:path,searchParams:q} = new URL(req.url());
  assert.equal(host,origin);
  assert.equal(req.method(),"GET","Unexpected "+req.method()+" "+path);
  assert.doesNotMatch(decodeURIComponent(req.url()),/-Q7/);
  const reply = json => route.fulfill({json});
  if (path === "/" || /^\/[\w-]+\.(css|js)$/.test(path))
    return route.fulfill({path:join(root,path === "/" ? "index.html" : path.slice(1))});
  if (path === "/api/health") return reply({version:"mock"});
  if (path === "/api/reviews/activity") return reply({active:[],unread:[],tourSeen:true});
  if (path === "/api/projects") return reply({projects:[{projectId:"p",name:"项目-Q7"}],hasSavedModels:true});
  if (path === "/api/projects/p/history") return reply({history:tasks});
  const task = tasks.find(t => path === "/api/reviews/"+t.taskId+"/progress");
  if (task) {
    assert.equal(q.get("projectId"),"p");
    if (lost && task.taskId==="active") return route.fulfill({status:503,json:{error:{code:"io_error"}}});
    return reply(task);
  }
  reads.push(path);
  if (path === "/api/model/capability") {
    assert.equal(q.get("modelConfigId"),saved.modelConfigId);
    return reply({modelConfigId:saved.modelConfigId, configured:false});
  }
  if (path === "/api/model/profiles") return brokenProfiles ?
    route.fulfill({status:409,headers:{"X-Papercheck-Trace":trace},json:{error:{code:"io_error",message:"测试异常"}}}) :
    reply({profiles:[saved,other]});
  if (path === "/api/diagnostics") {
    const id = q.get("traceId");
    assert.ok(!id || id === trace);
    return reply({events:noLogs ? [] : events.filter(e => !id || e.traceId===id),fileCount:2,fileBytes:1048576});
  }
  if (path === "/api/review-skills") return reply({skills});
  assert.equal(path,"/api/reviews/ready/results/stored");
  assert.equal(q.get("projectId"),"p");
  assert.equal(q.get("tier"),"strict");
  return reply({...tasks[0], findings:[issue], header:{originalName:tasks[0].originalName,
    checkedScope:tasks[0].coverage, tier:"strict"}});
}

const home = mkdtempSync(join(tmpdir(),"papercheck-guide-settings-"));
const wide = {width:1240,height:820}, narrow = {width:375,height:560};
const dialogs = {settings:"settings-overlay",diagnostics:"diagnostics-dialog",skills:"skills-overlay",recheck:"recheck-overlay"};
const guarded = new Set(["remember-model","cfg-call-limit","btn-test-settings","btn-save-settings","notify-options",
  "diagnostics-copy","diagnostics-refresh","btn-recheck-confirm","btn-pause","btn-resume","btn-retry",
  "progress-refresh"]);
let browser, page, checked = 0;
try {
  process.env.TMPDIR = home;
  browser = await chromium.launch({executablePath:process.argv[3] || undefined,headless:true,
    env:{HOME:home,TMPDIR:home,PATH:"/usr/bin:/bin"},downloadsPath:home,
    args:["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND","--no-proxy-server",
      "--disable-notifications","--use-mock-keychain","--password-store=basic"]});
  const context = await browser.newContext({offline:true,serviceWorkers:"block",locale:"zh-CN",
    timezoneId:"Asia/Shanghai",reducedMotion:"reduce",viewport:wide});
  await context.route("**/*",route => serve(route).catch(err => {errors.push(err.stack); return route.abort();}));
  page = await context.newPage();
  await page.clock.install();
  page.setDefaultTimeout(5000);
  page.on("pageerror",err => errors.push(err.stack));
  page.on("dialog",async d => {errors.push(d.type()); await d.dismiss();});
  for (const name of ["filechooser","popup","download","websocket"]) page.on(name,() => errors.push(name));
  await page.addInitScript(id => {
    sessionStorage.setItem("papercheck.profile",id);
    window.copyAttempts = 0;
    window.nativeActions = [];
    window.webkit = {messageHandlers:{papercheckProgress:{postMessage({action}) {
      window.nativeActions.push(action);
      if (action==="ready") queueMicrotask(() => window.PapercheckActivity.native({front:true,permission:"unknown"}));
    }}}};
    Object.defineProperty(navigator,"clipboard",{value:{writeText:async () => {window.copyAttempts++;}}});
  },saved.modelConfigId);
  const el = id => page.locator("#"+id);
  const click = id => el(id).click();
  const has = (id,text) => el(id).filter({hasText:text}).waitFor();
  const hidden = id => el(id).waitFor({state:"hidden"});
  const layer = el("tour-layer");
  const snapshot = () => page.evaluate(() => {
    const fields = ["cfg-model","cfg-endpoint","cfg-key","cfg-call-limit","recheck-model",
      "tier-select","category-select","cfg-remember","cfg-thinking","notify-enabled"];
    if (document.getElementById("diagnostics-dialog").open) fields.push("diagnostics-select","diagnostics-filter");
    return {page:document.body.dataset.page,dialogs:[...document.querySelectorAll("dialog[open]")].map(d => d.id),
      task:state.currentTask?.taskId,status:state.currentTask?.status,model:state.modelConfigId,
      fields:fields.map(id => {const e = document.getElementById(id); return [id,e?.value,e?.checked];}),
      open:[...document.querySelectorAll("details[open]")].map(e => e.id),
      selected:document.querySelector("#model-list .selected")?.dataset.saved,
      skill:document.querySelector("#skills-list [aria-pressed=true]")?.dataset.skill,
      filters:[...document.querySelectorAll("#results-filter-bar [aria-pressed=true]")].map(e => e.id),
      copies:window.copyAttempts, native:window.nativeActions};
  });

  // Check the live node under the opening, not just the tour's label or an element with a matching ID.
  async function step(scope) {
    const s = await layer.evaluate(async host => {
      await new Promise(requestAnimationFrame);
      const el = id => document.getElementById(id);
      const target = Onboarding.target(), card = el("tour-card"), copy = el("tour-copy");
      if (!target || host.hidden) throw Error("Guide disappeared before reaching its final step");
      const ring = el("tour-focus").getBoundingClientRect(), box = card.getBoundingClientRect();
      const r = target.getBoundingClientRect(), direct = host.dataset.direct === "true";
      const inside = a => a.width>0 && a.height>0 && a.left>=-1 && a.top>=31 &&
        a.right <= innerWidth+1 && a.bottom <= innerHeight+1;
      const overlap = (a,b) => Math.min(a.right,b.right)>Math.max(a.left,b.left)+1 &&
        Math.min(a.bottom,b.bottom)>Math.max(a.top,b.top)+1;
      const center = [ring.x+ring.width/2,ring.y+ring.height/2], hit = document.elementFromPoint(...center);
      const buttons = [...card.querySelectorAll("button:not([hidden])")].every(b => {
        const br = b.getBoundingClientRect();
        return inside(br) && b.contains(document.elementFromPoint(br.x+br.width/2,br.y+br.height/2));
      });
      const name = host.dataset.target;
      const selector = {"diagnostics-step":"#diagnostics-detail .diagnosis h3",
        "remember-model":"#cfg-remember-label","notify-options":"#notify-options label",
        "review-budget":"#review-budget > summary","failed-details":"#failed-details > summary",
        "progress-details":"#progress-details > summary"}[name] || "#"+name;
      return {name,scope:host.dataset.context,owner:host.closest("dialog")?.id,
        direct,center,copy:copy.innerText,last:el("tour-next").dataset.last==="true",
        control:target.id || target.parentElement.id,hit:hit?.id,tag:target.tagName,
        checks:{ring:inside(ring),card:inside(box),highlight:overlap(ring,r),clear:!overlap(ring,box),
          enabled:!target.disabled,visible:getComputedStyle(target).visibility==="visible",buttons,
          node:target.matches(selector),expanded:!target.closest("details:not([open])") || target.tagName==="SUMMARY",
          hit:direct ? target.contains(hit) : hit === el("tour-focus"),
          focus:card.contains(document.activeElement),fit:copy.scrollWidth<=copy.clientWidth+1}};
    });
    assert.equal(s.scope,scope);
    assert.equal(s.owner,dialogs[scope]);
    if (!Object.values(s.checks).every(Boolean)) layoutErrors.push(s);
    assert.doesNotMatch(s.copy,/-Q7|session-|\b[ef]{16}\b/);
    if (guarded.has(s.name)) {
      assert.equal(s.direct,false,s.name);
      await page.mouse.click(...s.center);
      assert.equal(await layer.getAttribute("data-target"),s.name);
    }
    checked++;
    return s;
  }

  async function tour(scope, required, {absent=[],escape=false}={}) {
    const start = scope === "status" ? "btn-tour" : "btn-tour-"+scope;
    const before = await snapshot(), count = reads.length;
    await click(start);
    await layer.waitFor();
    const seen = new Map();
    for (let i=0;i<25;i++) {
      const s = await step(scope);
      assert.ok(!seen.has(s.name),"Repeated target "+s.name);
      seen.set(s.name,s.copy);
      if (escape && s.last) await page.keyboard.press("Escape");
      else await el("tour-next").press("Enter");
      if (s.last) break;
    }
    await hidden("tour-layer");
    assert.deepEqual(await snapshot(),before,scope+" changed the underlying screen");
    assert.equal(await page.evaluate(() => document.activeElement.id),start);
    assert.equal(reads.length,count,scope+" made an unexpected request");
    assert.deepEqual(errors,[]);
    for (const name of absent) assert.ok(!seen.has(name),scope+" included "+name);
    for (const [name,match] of Object.entries(required)) {
      assert.ok(seen.has(name),scope+" missing "+name+" in "+[...seen.keys()]);
      assert.match(seen.get(name).replace(/\s+/g," "),match,name);
    }
    return seen;
  }

  await page.goto(origin);
  await has("service-state","已连接");
  await has("model-state-text","已保存，待选用");
  assert.equal((await snapshot()).model,null);
  assert.deepEqual(reads,["/api/model/capability"]);
  await page.evaluate(() => document.documentElement.style.setProperty("--window-inset","32px"));
  const limited = !!await el("cfg-call-limit").count();
  const base = {"cfg-thinking-row":/默认开启.*单独关闭.*补查.*追问.*跟随服务设置/,
    "review-budget":limited ? /96.*24.*补查/ : /分批.*补查/,
    "model-notice":/超时.*限流.*两次/,"btn-test-settings":/计费.*格式/,
    "btn-diagnostics":/诊断日志/,"notify-options":/通知/};
  await click("btn-open-settings");
  await has("saved-title",saved.model);
  await page.locator("#model-list .entry-info").nth(1).click();
  await has("saved-title",other.model);
  await tour("settings",{...base,"btn-new-model":/移除.*确认/,"btn-same-api":/凭据/,
    "btn-save-settings":/验证并选用/},{absent:["cfg-endpoint","cfg-model","remember-model","cfg-call-limit"]});
  await click("btn-same-api");
  await el("cfg-model").fill("sibling-Q7");
  await tour("settings",{"cfg-source":/沿用/,"cfg-model":/读取模型列表/,"remember-model":/保管/},
    {absent:["cfg-endpoint","btn-same-api"],escape:true});
  await click("btn-new-model");
  await el("cfg-endpoint").fill("https://custom-Q7.invalid/v1");
  await el("cfg-key").fill("mock-secret-Q7");
  await el("cfg-model").fill("draft-Q7");
  await el("cfg-remember").check();
  await page.locator("#review-budget > summary").click();
  if (limited) {
    assert.deepEqual(await el("cfg-call-limit").locator("option").evaluateAll(opts => opts.map(o=>o.value)),
      ["auto","24","96","240"]);
    await el("cfg-call-limit").selectOption("240");
  }
  await page.setViewportSize(narrow);
  await tour("settings",{...base,...(limited ? {"cfg-call-limit":/240.*12,000.*100/} : {}),
    "cfg-endpoint":/HTTPS.*密钥/,"cfg-model":/联系服务/,
    "remember-model":/验证并选用/,"btn-save-settings":/验证并使用.*不含报告/},{absent:["btn-same-api"]});
  const draft = await snapshot();
  await click("btn-diagnostics");
  await has("diagnostics-detail",trace);
  await el("diagnostics-filter").selectOption("failed");
  await el("diagnostics-select").selectOption(events[1].traceId);
  await has("diagnostics-detail",events[1].traceId);
  const logs = {"diagnostics-filter":/异常/,"diagnostics-copy":/密钥.*稿件/,"diagnostics-refresh":/日志/,
    "diagnostics-step":/步骤.*耗时/};
  await tour("diagnostics",logs,{absent:["diagnostics-all"],escape:true});
  await click("diagnostics-close");
  assert.deepEqual(await snapshot(),draft);
  noLogs = true;
  await click("btn-diagnostics");
  await has("diagnostics-status","暂无诊断记录");
  await tour("diagnostics",{"diagnostics-status":/更换筛选/},{absent:["diagnostics-step","diagnostics-copy"]});
  await click("diagnostics-close");
  noLogs = false;
  await click("btn-close-settings");
  await page.setViewportSize(wide);
  brokenProfiles = true;
  await click("btn-open-settings");
  await has("settings-trace",trace);
  brokenProfiles = false;
  await tour("settings",{"settings-trace":/步骤.*异常/});
  await click("settings-trace");
  await has("diagnostics-detail",trace);
  await tour("diagnostics",{"diagnostics-all":/全部记录/,"diagnostics-copy":/复制/,"diagnostics-step":/步骤/},
    {absent:["diagnostics-filter"]});
  await click("diagnostics-close");
  await has("settings-trace",trace);
  await click("btn-close-settings");

  const skillGuide = {"skills-title":/示例/,"skill-scope":/适用/,"skill-limit":/相关前文.*跨章/};
  await click("btn-review-skills");
  await page.locator('#skills-list [data-skill="AI04"]').click();
  await has("skill-name",skills[1].name);
  await tour("skills",skillGuide,{absent:["btn-skill-filter"]});
  await click("btn-close-skills");
  async function history(taskId) {
    await click("btn-history-home");
    await page.locator('.history-item[data-task="'+taskId+'"] > button').click();
    await el(taskId==="ready" ? "results-panel" : "status-panel").waitFor();
  }
  await history("ready");
  await has("results-count","1 条");
  await click("filter-warning");
  await click("btn-result-skills");
  await has("btn-skill-filter","1 条");
  await page.setViewportSize(narrow);
  await tour("skills",{...skillGuide,"btn-skill-filter":/清空筛选/},{escape:true});
  await click("btn-close-skills");
  await click("btn-recheck");
  await el("recheck-model").selectOption(saved.modelConfigId);
  const recheck = {"recheck-file":/快照.*修订/,"recheck-model":/沿用.*其他/,"btn-recheck-confirm":/费用.*保留/};
  await tour("recheck",recheck);
  await page.setViewportSize(wide);
  await el("recheck-model").selectOption(other.modelConfigId);
  await tour("recheck",recheck,{escape:true});
  await click("btn-recheck-close");
  assert.equal(await el("filter-warning").getAttribute("aria-pressed"),"true");

  await history("failed");
  await has("failed-reason","鉴权");
  await has("failed-progress","已读取 19 个章节");
  await has("failed-progress","固定预览 3 页");
  assert.doesNotMatch(await el("failed-progress").innerText(),/已读取 19 页/);
  await tour("status",{"failed-details":/停止阶段/,"btn-failure-diagnostics":/诊断/,
    "btn-check-config":/密钥/,"btn-retry":/快照.*另开.*重新选稿/},{absent:["btn-pause","btn-resume"]});
  await click("btn-failure-diagnostics");
  await has("diagnostics-detail",events[1].traceId);
  assert.equal(await el("diagnostics-filter").inputValue(),"review");
  await tour("diagnostics",logs);
  await click("diagnostics-close");
  for (const id of ["paused","unexpected"]) {
    await history(id);
    await has("btn-resume","继续剩余 4 批");
    await tour("status",{"interrupted-reason":/保留/,"btn-resume":/原服务.*复用.*原轮次/,
      "progress-details":id==="paused" ? /上限/ : /补查.*计费/},{absent:["btn-pause","btn-retry"]});
  }
  await history("active");
  await has("progress-text","2 / 6 批");
  await tour("status",{"progress-stages":/定位原文.*AI 审稿.*暂停/,"progress-section":/受限.*读图/,
    "btn-cancel":/唤醒/,"btn-pause":/停止.*保存/},{absent:["btn-resume","btn-retry"]});
  // Advance the real tracker through three missed polls, then recover by reading the same task.
  const current = tasks.find(t => t.taskId==="active");
  async function poll() {
    const response = page.waitForResponse(res => new URL(res.url()).pathname==="/api/reviews/active/progress");
    await page.clock.fastForward(4500);
    await (await response).finished();
    await page.evaluate(() => new Promise(requestAnimationFrame));
  }
  lost = true;
  for (let i=0;i<3;i++) await poll();
  await has("status-badge","正在重连");
  await tour("status",{"progress-refresh":/重连.*立即刷新.*重复提交/},{absent:["btn-pause","btn-retry"]});
  lost = false;
  current.progress.pauseRequested = true;
  current.progress.revision++;
  await click("progress-refresh");
  await has("status-badge","正在暂停");
  assert.equal(await el("btn-pause").isDisabled(),true);
  await tour("status",{"progress-details":/上限.*24.*6.*18/},{absent:["btn-pause","progress-refresh","btn-resume"]});
  current.status = "interrupted";
  current.sequence++;
  Object.assign(current.progress,{interruptKind:"manual",pauseRequested:false,inFlight:0});
  await click("btn-tour");
  await layer.waitFor();
  await poll();
  await hidden("tour-layer");
  await has("status-badge","已暂停");
  await tour("status",{"btn-resume":/复用.*已完成/},{absent:["btn-pause","progress-refresh"]});
  assert.equal((await snapshot()).copies,0);
  assert.deepEqual((await snapshot()).native,["ready"]);
  assert.deepEqual(layoutErrors,[]);
  assert.deepEqual(errors,[]);
  console.log("Offline guides passed ("+checked+" steps). No writes or model calls.");
} finally {
  await browser?.close();
  rmSync(home,{recursive:true,force:true});
}
