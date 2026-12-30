// Offline end-to-end UI checks. No service or native application is launched.
// node scripts/check_review_activity.mjs [playwright-package] [chromium-executable]
// Set PAPERCHECK_QA_ONLY to a case prefix for a focused run in a temporary directory.
import {scopeReply} from "../tests/coverage_fixture.mjs";
import { strict as assert } from "node:assert";
import { existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { homedir, tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { createHash } from "node:crypto";

const [playwright, executable] = process.argv.slice(2);
const cached = join(homedir(), ".cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright");
const { chromium } = createRequire(import.meta.url)(playwright || (existsSync(cached) ? cached : "playwright"));
const cache = join(homedir(), "Library/Caches/ms-playwright");
const installed = existsSync(cache) && readdirSync(cache).filter(n => n.startsWith("chromium_headless_shell-"))
  .map(n => join(cache, n, "chrome-headless-shell-mac-arm64/chrome-headless-shell")).find(existsSync);
const root = fileURLToPath(new URL("../", import.meta.url));
const home = mkdtempSync(join(tmpdir(), "papercheck-review-ui-"));
const only = process.env.PAPERCHECK_QA_ONLY;
const out = process.env.PAPERCHECK_QA_OUTPUT ? join(process.env.PAPERCHECK_QA_OUTPUT, "进度回归") : home;
mkdirSync(out, {recursive:true});
const origin = "https://review-ui.test";
const files = ["index.html","app.js","inspection.js","inspection.css","review-chat.js","diagnostics.js","styles.css","models.js","skills.js","api.js","progress-view.js","review-tracker.js","activity.js","onboarding.js","onboarding.css","review-terms.js","review-terms.css"];
const assets = new Map(files.map(name => [name,readFileSync(join(root,"papercheck/frontend",name))]));
const source = Object.fromEntries([...assets].map(([name,bytes]) => [name,createHash("sha256").update(bytes).digest("hex")]));
const browser = await chromium.launch({
  headless:true, executablePath:executable || installed || undefined,
  env:{HOME:home,PATH:"/usr/bin:/bin",TMPDIR:home}, downloadsPath:home,
  args:["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND","--disable-notifications"]
});
const report = {generatedAt:new Date().toISOString(),browser:"Chromium " + browser.version(),source,
  isolation:"临时 HOME、离线浏览器、内存稿件与模拟接口、模拟桌面桥。未启动本机服务、真实模型或系统授权。",
  time:"Playwright 时钟按测试步骤推进。终态、耗时、调用数与故障由模拟接口提供。", cases:[]};
const A = "project-a", B = "project-b";
const model = {modelConfigId:"session-" + "a".repeat(32),configured:true,remote:true,
  model:"示例模型",host:"model.test",imageSupported:true};
const epoch = Date.parse("2026-12-27T08:00:00Z");
const stamp = seconds => new Date(epoch + seconds * 1000).toISOString();
const idFields = ({projectId,taskId,documentVersion}) => ({projectId,taskId,documentVersion});
const active = t => ["queued","indexing","reviewing","aggregating"].includes(t.status);
const find = n => ({id:"W" + (n+1),severity:n % 2 ? "Warning" : "Error",category:n % 2 ? "格式" : "编号",
  source:{locationId:"L" + n,pageNo:n+1,excerpt:"示例行 " + (n+1)},reason:"请核对样稿编号。",related:[]});
async function until(test, label) {
  const end = Date.now() + 4000;
  while (Date.now() < end) {
    if (await test()) return;
    await delay(15);
  }
  throw new Error("等待超时 " + label);
}
function gate() {
  let open;
  const wait = new Promise(resolve => { open = resolve; });
  return {open,wait};
}

// A request is frozen before entering its gate, like a delayed network reply.
// Separate queues let a fresh foreground read overtake an old background read.
class Fixture {
  constructor(record) {
    this.record = record;
    this.tasks = [];
    this.events = [];
    this.gates = [];
    this.prefs = {notifyOnFinish:true,detailsOpen:false,guideDismissed:false};
    this.seconds = 0;
  }
  make(name, projectId=A, status="reviewing") {
    const index = this.tasks.length + 1;
    const pdfVision = name.endsWith(".pdf");
    const task = {projectId,reviewMode:"ai-only",taskId:"task-" + index,originalName:name,format:pdfVision?"pdf":"docx",
      modelConfigId:model.modelConfigId, modelIdentity:{host:model.host,model:model.model,remote:true},
      modelCallLimit:pdfVision?96:24,pdfVision,documentVersion:"version-" + index,sourceSha256:"sample-" + index,
      status,sequence:1,createdAt:stamp(index),resultId:null,requestId:"req-" + index,
      coverage:{modelReview:{calls:0,status:"running"},totalPageCount:48},
      progress:{phase:"ai",step:"semantic",processed:0,total:4,unit:"batches",revision:1,
        timingAvailable:true,elapsedMs:50000,stageMs:{reading:18000,local:32000,ai:0,saving:0},
        lastProgressAt:stamp(this.seconds),pauseRequested:false,inFlight:1,skipped:0,restricted:0}};
    if (status === "queued") Object.assign(task.progress,{phase:"queued",step:"preparing",waitingMs:0,elapsedMs:0});
    this.tasks.push(task);
    return task;
  }
  step(t, progress, status="reviewing") {
    t.status = status;
    t.sequence++;
    Object.assign(t.progress,{revision:t.progress.revision+1,lastProgressAt:stamp(this.seconds)},progress);
    return t;
  }
  finish(t, status="completed", publish=true) {
    const ready = ["completed","partial"].includes(status);
    this.step(t,{phase:ready?"finished":t.progress.phase,step:ready?"done":t.progress.step,
      pauseRequested:false,inFlight:0,elapsedMs:267000,stageMs:{reading:18000,local:32000,ai:216000,saving:1000}},status);
    t.resultId = ready ? "result-" + t.taskId : null;
    t.coverage.modelReview.status = status;
    if (status === "partial") t.coverage.restricted = [{page:55,reason:"示例图表需要核实"}];
    if (status === "failed") t.failureReason = "结果未保存，写入失败。";
    if (publish) {
      const eventId = "notice-" + (this.events.length+1).toString(16).padStart(32,"0");
      this.events.push({...idFields(t),status,originalName:t.originalName,resultId:t.resultId,eventId,read:false,claimed:false});
    }
    return t;
  }
  activity() {
    return {...this.prefs,active:this.tasks.filter(active).map(t => ({...idFields(t),originalName:t.originalName,
      status:t.status,sequence:t.sequence,progress:t.progress})),
      unread:this.events.filter(e => !e.read).map(({read,...e}) => e).reverse()};
  }
  hold(op, override) {
    const g = {...gate(),op,override};
    this.gates.push(g);
    return g;
  }
  count(op) {return this.record.calls.filter(c => c.op === op).length;}
  last(op) {return this.record.calls.findLast(c => c.op === op);}
  async route(route) {
    const req = route.request();
    const {origin:host,pathname:path,searchParams:q} = new URL(req.url());
    assert.equal(host,origin,"应用尝试访问意外来源");
    const asset = path === "/" ? "index.html" : path.slice(1);
    if (assets.has(asset)) return route.fulfill({body:assets.get(asset),
      contentType:asset.endsWith(".js")?"text/javascript":asset.endsWith(".css")?"text/css":"text/html"});
    const op = path.includes("/results/") ? "results" : path.endsWith("/activity") && q.has("eventId") ?
      "event" : path.split("/").at(-1);
    const post = req.method() === "POST";
    const body = post && op !== "upload" ? req.postDataJSON() : {};
    const entry = {second:this.seconds,op,...body,...Object.fromEntries(q)};
    this.record.calls.push(entry);
    const reply = async (data,status=200) => {
      const g = this.gates.find(candidate => candidate.op === op && !candidate.entered);
      let json = structuredClone(data);
      if (g) {
        g.entered = true;
        await g.wait;
        if (g.override) ({json,status=200} = g.override);
      }
      entry.http = status;
      if (json?.status) Object.assign(entry,{status:json.status,sequence:json.sequence,processed:json.progress?.processed});
      if (op === "activity") entry.unread = json.unread?.length;
      if (op === "download" && status === 200)
        return route.fulfill({contentType:"application/octet-stream",body:Buffer.from("synthetic export")});
      return route.fulfill({status,json});
    };
    if (path === "/api/projects" && !post)
      return reply({projects:[{projectId:A,name:"演示项目甲"},{projectId:B,name:"演示项目乙"}]});
    if (path === "/api/health") return reply({version:"mock"});
    if (path === "/api/model/profiles") return reply({profiles:[model]});
    if (path === "/api/model/capability") {assert.equal(q.get("modelConfigId"),model.modelConfigId);return reply(model);}
    if (path.endsWith("/history")) {
      const id = path.split("/")[3];
      entry.projectId = id;
      return reply({history:this.tasks.filter(t => t.projectId === id).map(({projectId,...t}) => t)});
    }
    if (path === "/api/reviews/activity") {
      if (op === "event") return reply({event:this.events.find(e => e.eventId === q.get("eventId"))});
      return reply(this.activity());
    }
    if (path.startsWith("/api/reviews/activity/") && post) {
      if (op === "preferences") return reply(Object.assign(this.prefs,body));
      const e = this.events.find(e => e.eventId === body.eventId);
      assert(e,"提醒标识应对应已知事件");
      if (op === "claim") {
        assert.equal(body.channel,"app");
        const claimed = !e.claimed && !e.read;
        e.claimed = true;
        return reply({claimed});
      }
      if (op === "read") {e.read = e.claimed = true; return reply({read:true});}
    }
    if (path === "/api/reviews/upload" && post) {
      const headers = req.headers();
      assert.equal(headers["x-papercheck-model"],model.modelConfigId);
      const t = this.make(decodeURIComponent(headers["x-papercheck-name"]),headers["x-papercheck-project"],"queued");
      assert.equal(headers["x-papercheck-call-limit"],"all");
      t.modelCallLimit="all";
      assert.equal(headers["x-papercheck-pdf-vision"] === "1",t.pdfVision);
      Object.assign(entry,idFields(t));
      return reply(t);
    }
    const task = this.tasks.find(t => t.taskId === (body.taskId || path.split("/")[3]));
    assert(task, "意外接口 " + path);
    assert.equal(body.projectId || q.get("projectId"),task.projectId);
    entry.taskId = task.taskId;
    if (op === "scope" || op === "authorize") return reply(scopeReply(this.tasks,body,op));
    if (op === "start" || op === "resume") {
      assert.equal(task.status,op === "start" ? "queued" : "interrupted");
      if (op === "resume") assert.equal(body.modelConfigId,model.modelConfigId);
      this.step(task,{phase:"ai",step:"semantic",pauseRequested:false,interruptKind:null,
        elapsedMs:op === "start"?50000:task.progress.elapsedMs});
      return reply(task);
    }
    if (op === "interrupt") {
      task.progress.pauseRequested = true;
      return reply({...idFields(task),accepted:true});
    }
    if (op === "progress") {
      const {originalName,createdAt,sourceSha256,format,...snapshot} = task;
      return reply(snapshot);
    }
    if (op === "results") {
      const tier = q.get("tier");
      assert.equal(path.split("/").at(-1),task.resultId);
      const n = task.rows ?? (tier === "strict" ? 4 : tier === "standard" ? 2 : 0);
      return reply({...idFields(task),resultId:task.resultId,status:task.status,findingsCount:n,
        header:{tier,originalName:task.originalName,checkedScope:task.coverage,restrictedNote:task.restrictedNote || ""},
        findings:Array.from({length:n},(_,i) => find(i))});
    }
    if (op === "download") {
      assert.equal(body.resultId,task.resultId);
      assert.equal(body.documentVersion,task.documentVersion);
      return reply({});
    }
    throw new Error("意外接口 " + path);
  }
}
const failure = {status:503,json:{error:{code:"unavailable",message:"模拟读取失败，请重试。"}}};
function writeReport() {
  const cases = report.cases;
  const calls = cases.flatMap(record=>record.calls);
  const count = (list,op) => list.filter(c=>c.op===op).length;
  const screenshots = cases.flatMap(record=>record.screens);
  const passed = cases.filter(c=>c.passed).length;
  report.passed = cases.length>0 && passed===cases.length;
  report.summary = {cases:cases.length,passed,screenshots:screenshots.length,
    counts:Object.fromEntries([...new Set(calls.map(c=>c.op))].sort().map(op=>[op,count(calls,op)]))};
  const lines = [
    "# 审查进度与提醒 · 离线交互验收","",
    "**" + passed + " / " + cases.length + " 项通过**　共 " + screenshots.length + " 张场景截图。","",
    report.browser + "，视口 1120 × 760。运行时间 " + report.generatedAt + "。", "",
    report.isolation + report.time,"",
    "所有页面资源均从当前工作区读取并在运行开始时固定。应用内接口通过 Playwright 拦截。下载使用合成字节。原生通知投递、导出文件内容与后端计时另行验收。","",
    "本轮模拟上传 " + count(calls,"upload") + " 次，启动 " + count(calls,"start") + " 次，用户恢复 " +
      count(calls,"resume") + " 次，自动重试审查或复审 " + (count(calls,"retry")+count(calls,"recheck")) + " 次。","",
    "各场景的完整请求顺序、模拟接口状态、桌面桥消息与前端文件指纹见 [report.json](report.json)。","",
    "| 编号 | 场景 | 结果 | 启动 / 恢复 | 通知认领 / 已读 | 清单读取 / 导出 | 截图 |",
    "| --- | --- | --- | --- | --- | --- | --- |"
  ];
  for (const c of cases) {
    const pair = (a,b) => count(c.calls,a) + " / " + count(c.calls,b);
    lines.push("| " + [c.id,c.title,c.passed?"通过":"失败",pair("start","resume"),pair("claim","read"),pair("results","download"),
      c.screens.map((name,i)=>"["+(i+1)+"]("+name+")").join(" ")].join(" | ") + " |");
  }
  const fixes = [
    ["P-01b","启动请求迟到并失败时，已保存的暂停任务恢复继续按钮。","P-01b-继续按钮未恢复.png"],
    ["P-06e","同一任务在编辑模型时完成，关闭设置后可进入清单。","P-06e-关闭模型设置后等待.png"],
    ["P-07","重开后顶部、最近记录和历史对意外中断统一显示待恢复。","P-07-重开后状态不一致.png"],
    ["P-08e","清单超时后成功重读，旧错误提示随之清除。","P-08e-超时信息残留.png"]
  ].filter(([id,,file])=>cases.some(c=>c.id===id && c.passed) && existsSync(join(out,"修复前",file)));
  if (fixes.length) {
    lines.push("","## 已复验的修复","");
    for (const [id,text,file] of fixes) lines.push("- " + id + "　" + text + " [修复前截图](修复前/" + file + ")");
  }
  lines.push("","## 检查项","");
  for (const c of cases) {
    lines.push("### " + c.id + "　" + c.title,"");
    for (const text of c.checks) lines.push("- " + text);
    for (const err of c.errors) lines.push("- 失败　" + err);
    lines.push("");
  }
  writeFileSync(join(out,"report.json"),JSON.stringify(report,null,2) + "\n");
  writeFileSync(join(out,"验收报告.md"),lines.join("\n") + "\n");
}
async function run(id,title,test) {
  if (only && !id.startsWith(only)) return;
  const record = {id,title,passed:false,checks:[],screens:[],calls:[],errors:[]};
  report.cases.push(record);
  const f = new Fixture(record);
  const context = await browser.newContext({viewport:{width:1120,height:760},offline:true,serviceWorkers:"block",
    locale:"zh-CN",timezoneId:"Asia/Shanghai",permissions:[],acceptDownloads:true});
  const page = await context.newPage();
  page.setDefaultTimeout(4000);
  page.on("pageerror",e => record.errors.push(e.message));
  await context.route("**/*", async route => {
    try {await f.route(route);}
    catch (e) {
      if (!page.isClosed()) record.errors.push(e.message);
      await route.abort().catch(()=>{});
    }
  });
  await page.clock.install({time:new Date(epoch-10000)});
  await page.clock.pauseAt(new Date(epoch));
  await page.addInitScript(profile => {
    sessionStorage.setItem("papercheck.profile",profile);
    window.bridgeMessages = [];
    window.webkit = {messageHandlers:{papercheckProgress:{postMessage:m => window.bridgeMessages.push(m)}}};
  },model.modelConfigId);
  const el = id => page.locator("#" + id);
  const click = id => el(id).click();
  const visible = id => el(id).waitFor({state:"visible"});
  const hidden = id => el(id).waitFor({state:"hidden"});
  const has = (id,text) => el(id).filter({hasText:text}).waitFor();
  const check = (ok,description) => {
    if (!ok) record.errors.push(description);
    else record.checks.push(description);
  };
  const snap = async suffix => {
    const name = id + "-" + suffix + ".png";
    await page.screenshot({path:join(out,name),animations:"disabled"});
    record.screens.push(name);
  };
  const native = (front,permission="denied") => page.evaluate(data=>PapercheckActivity.native(data),{front,permission});
  const refresh = () => page.evaluate(()=>PapercheckActivity.refresh());
  const advance = async n => {
    f.seconds += n;
    await page.clock.runFor(n*1000);
  };
  const file = name => el("file-input").setInputFiles({name,mimeType:"application/octet-stream",buffer:Buffer.from("UI-only")});
  const load = async () => {
    await page.goto(origin);
    await has("service-state","已连接");
    await native(true);
  };
  const start = async (name="审查样例.pdf") => {
    await file(name);
    await has("pending-note",model.host);
    await click("btn-start-review");
    await click("scope-confirm");
    await has("progress-text","0 / 4 批");
    return f.tasks.at(-1);
  };
  const row = t => page.locator('.history-item[data-task="' + t.taskId + '"]');
  const openHistory = async t => {
    await click("btn-history-home");
    await row(t).locator("button").click();
  };
  const target = e => page.evaluate(id => PapercheckActivity.open(id), e.eventId);
  const received = (op,n) => until(()=> f.count(op) >= n && !!f.last(op)?.http,op + " 第 " + n + " 次回执");
  const result = async t => {
    await has("results-file",t.originalName);
    await visible("result-notice");
    assert.equal(await el("round-select").inputValue(),t.taskId);
    assert.equal(await el("project-select").inputValue(),t.projectId);
    assert.equal(await el("results-version").getAttribute("title"),t.documentVersion);
  };
  try {
    await test({page,f,el,click,has,visible,hidden,check,snap,native,refresh,advance,file,load,start,row,openHistory,target,received,result});
    assert.equal(f.count("upload"),f.count("start"),"模拟上传与首次启动一一对应");
    assert.equal(f.count("retry")+f.count("recheck"),0,"没有自动重试审查或复审");
    const messages = await page.evaluate(() => window.bridgeMessages);
    assert(messages.every(m => Object.keys(m).every(k => ["action","eventId"].includes(k)) &&
      (!m.eventId || /^notice-[0-9a-f]{32}$/.test(m.eventId))),"发往模拟桌面桥的消息仅包含动作与提醒编号");
    record.bridge = messages;
  } catch (e) {
    record.errors.push(e.message);
    await snap("failure").catch(()=>{});
  } finally {
    for (const g of f.gates) g.open();
    await context.close();
    record.passed = !record.errors.length;
    console.log(id,record.passed ? "PASS" : "FAIL",record.errors.join(" | "));
  }
}
try {
  await run("P-01","启动、暂停确认、继续与双终态",async ({f,el,click,has,hidden,check,snap,load,start,refresh,advance,received,result})=>{
    await load();
    const t = await start();
    await snap("01-start");
    f.step(t,{processed:3,elapsedMs:70000,stageMs:{reading:18000,local:32000,ai:20000,saving:0}});
    await refresh();
    await has("progress-text","3 / 4 批");
    await click("btn-pause");
    await has("status-badge","正在暂停");
    await received("interrupt",1);
    check(await el("btn-pause").isDisabled() && await el("btn-resume").isHidden(),"收到受理回执后等待保存确认");
    await snap("02-pausing");
    f.step(t,{pauseRequested:false,interruptKind:"manual",inFlight:0},"interrupted");
    await refresh();
    await has("status-badge","已暂停");
    await has("btn-resume","继续剩余 1 批");
    await has("interrupted-reason","已保存 3 / 4 批");
    await snap("03-paused");
    const elapsed = await el("progress-elapsed").innerText();
    await advance(120);
    check(await el("progress-elapsed").innerText() === elapsed,"主动暂停 120 秒后计时冻结");
    check(!f.count("read") && !f.count("claim"),"主动暂停无通知");
    const resume = f.hold("resume");
    await click("btn-resume");
    await until(()=>resume.entered,"等待恢复响应");
    await refresh();
    await has("status-badge","审查中");
    f.finish(t);
    await refresh();
    await result(t);
    resume.open();
    await received("resume",1);
    await received("read",1);
    await refresh();
    await received("activity",2);
    await hidden("activity-count");
    await snap("04-complete");
    check(f.count("upload")===1 && f.count("start")===1 && f.count("interrupt")===1 && f.count("resume")===1,
      "同一轮启动、暂停与恢复各一次");
    check(f.count("results")===1 && f.count("read")===1 && !f.count("claim"),"迟到的恢复回执未重复打开或提醒");
  });
  await run("P-01b","已保存暂停，启动应答随后失败",async ({f,el,click,has,check,snap,load,file,refresh,received,advance})=>{
    await load();
    const startRequest=f.hold("start",failure);
    await file("延迟启动回执.pdf");
    await click("btn-start-review");
    await click("scope-confirm");
    await until(()=>startRequest.entered,"启动请求在途");
    const t=f.tasks.at(-1);
    f.step(t,{processed:3});
    await refresh();
    await has("progress-text","3 / 4 批");
    await click("btn-pause");
    await received("interrupt",1);
    f.step(t,{interruptKind:"manual",pauseRequested:false,inFlight:0},"interrupted");
    await refresh();
    await has("status-badge","已暂停");
    check(await el("btn-resume").isEnabled(),"已保存暂停回执到达后无需继续等待启动请求");
    startRequest.open();
    await received("start",1);
    await advance(2);
    await snap("01-persisted");
    check(await el("btn-resume").isEnabled() && !f.count("resume") && f.count("start")===1,
      "启动应答迟到并失败后，已保存暂停仍提供可用的继续按钮");
  });
  await run("P-02","PDF 读图等待 64 秒，持续收到成功回执",async ({page,f,el,has,check,snap,load,start,refresh,advance,received})=>{
    await load();
    const t = await start("示例图表.pdf");
    f.step(t,{step:"vision",total:30,processed:12});
    await refresh();
    await has("progress-action","AI 正在读取图表");
    await page.evaluate(()=>{
      window.slowNoticeCount=0;
      let slow=false;
      const el=document.getElementById("status-detail");
      new MutationObserver(()=>{
        const now=el.textContent.includes("本机连接正常");
        if (now && !slow) window.slowNoticeCount++;
        slow=now;
      }).observe(el,{subtree:true,childList:true,characterData:true});
    });
    for (let sec=1;sec<=64;sec++) {
      t.progress.elapsedMs = (50+sec)*1000;
      t.progress.stageMs.ai=sec*1000;
      await advance(1);
      if (sec % 3 === 0) {
        await received("progress",1+sec/3);
        await has("progress-sync","刚刚");
      }
      if (sec === 29) check(!(await el("status-detail").innerText()).includes("本机连接正常"),"29 秒时仍为常规说明");
      if (sec === 30) {
        await has("status-detail","已等待 30 秒");
        await snap("01-wait");
      }
    }
    await has("status-detail","01:04");
    await has("progress-text","12 / 30 批");
    await has("progress-elapsed","01:54");
    check(await page.evaluate(()=>window.slowNoticeCount)===1 && await el("progress-refresh").isHidden() &&
      !f.count("claim") && !f.count("read"),"64 秒内轻提示只出现一次，耗时更新，回执计数稳定");
    await snap("02-slow");
    f.step(t,{processed:13});
    await refresh();
    await has("progress-text","13 / 30 批");
    check(!(await el("status-detail").innerText()).includes("本机连接正常"),"有效进展自动收起等待提示");
    await snap("03-recovered");
  });
  await run("P-02b","收起慢等待说明，重开后保留选择",async ({page,f,el,click,has,hidden,check,snap,load,start,refresh,received})=>{
    await load();
    const t=await start("等待说明样例.pdf");
    f.step(t,{step:"vision",processed:3,total:30,lastProgressAt:stamp(-33),elapsedMs:83000,
      stageMs:{reading:18000,local:32000,ai:33000,saving:0}});
    await refresh();
    await has("status-detail","已等待 33 秒");
    await has("status-detail","可以最小化窗口");
    await click("progress-tip-dismiss");
    await received("preferences",1);
    await hidden("progress-tip-dismiss");
    check(f.last("preferences").guideDismissed===true && f.prefs.notifyOnFinish &&
      !(await el("status-detail").innerText()).includes("可以最小化"),"只收起操作建议，保留通知偏好");
    await has("status-detail","本机连接正常");
    await has("status-detail","已等待 33 秒");
    await snap("01-dismissed");
    await page.reload();
    await has("service-state","已连接");
    await has("activity-name",t.originalName);
    await click("activity-open");
    await has("status-detail","已等待 33 秒");
    check(await el("progress-tip-dismiss").isHidden() && !(await el("status-detail").innerText()).includes("可以最小化") &&
      f.count("preferences")===1 && f.count("start")===1,"重开后仍显示等待时长，已收起的建议与按钮未重复出现");
    await snap("02-reopened");
  });
  await run("P-03","三次失败、断连恢复和迟到旧快照",async ({f,el,click,has,hidden,check,snap,load,start,refresh,advance,received})=>{
    await load();
    const t = await start("同步示例.pdf");
    f.step(t,{processed:2});
    await refresh();
    await has("progress-text","2 / 4 批");
    const stale = structuredClone(t);
    for (let i=1;i<=3;i++) {
      const failed = f.hold("progress",failure);
      failed.open();
      await advance(3);
      await received("progress",i+1);
      await has("progress-text","2 / 4 批");
      if (i===1) check(await el("progress-refresh").isHidden(),"一次同步失败仍保留可信进度并静默重试");
    }
    await has("progress-action","进度暂未同步");
    await has("progress-sync","上次同步");
    await snap("01-stale");
    f.step(t,{processed:3});
    await click("progress-refresh");
    await has("progress-text","3 / 4 批");
    await hidden("progress-refresh");
    check(f.last("progress").afterSequence==="0","立即刷新只取完整状态");
    const lowerRevision={...stale,sequence:t.sequence};
    for (const older of [stale,lowerRevision,{...t,documentVersion:"stale",progress:{...t.progress,processed:0}}]) {
      const before=f.count("progress");
      const g=f.hold("progress",{json:older});
      g.open();
      await advance(3);
      await received("progress",before+1);
      await has("progress-text","3 / 4 批");
    }
    await snap("02-reconnected");
    check(await el("progress-bar").getAttribute("aria-valuenow")==="3" && f.count("upload")===1 && f.count("start")===1,
      "序号较小、同序号旧修订及异版快照均未使计数倒退或触发重发");
  });
  await run("P-03b","前台十五秒没有有效回执，进行中请求去重",async ({f,el,click,has,check,snap,load,start,refresh,advance})=>{
    await load();
    const t=await start("前台等待示例.pdf");
    f.step(t,{processed:1});
    await refresh();
    await has("progress-text","1 / 4 批");
    const before=f.count("progress");
    const hanging=f.hold("progress");
    await advance(3);
    await until(()=>hanging.entered,"进度请求挂起");
    await advance(9);
    check(f.count("progress")===before+1 && await el("progress-refresh").isHidden(),"同一任务的进度请求挂起时轮询合并");
    await advance(3);
    await has("progress-action","进度暂未同步");
    await has("progress-sync","15 秒前");
    await snap("01-lost");
    f.step(t,{processed:2});
    await click("progress-refresh");
    await has("progress-text","2 / 4 批");
    hanging.open();
    await advance(1);
    check(await el("progress-text").innerText()==="2 / 4 批" && f.count("start")===1,"重连恢复可信计数，超时响应未覆盖");
  });
  for (const [code,budget] of [["P-04",24],["P-05",96]]) {
    await run(code,"134 页模拟回执，预算 " + budget + " 次",async ({f,el,click,has,check,snap,load,openHistory,result})=>{
      const t=f.finish(f.make("图文长稿样例.pdf"),"partial",false);
      t.modelCallLimit=budget;
      const limited=budget===24;
      const plannedPages=Array.from({length:60},(_,i)=>i+1);
      const reviewedPages=plannedPages.slice(0,limited?16:60);
      t.coverage={totalPageCount:134,restrictedPageCount:limited?0:1,
        restrictedPages:limited?[]:[{pageNo:55,reasons:[{reason:"本机读取受限"}]}],
        modelReview:{status:limited?"partial":"completed",calls:limited?24:78},
        pdfVision:{enabled:true,status:limited?"partial":"completed",limit:budget,totalPages:134,plannedPages,reviewedPages,
          unreviewedPages:plannedPages.slice(reviewedPages.length),unreviewedTextPages:limited?Array.from({length:86},(_,i)=>i+49):[],
          estimatedCalls:78,calls:limited?8:30,textBatches:48,coveredTextBatches:limited?16:48}};
      t.restrictedNote=limited?"模型复核受限，44 个图页和部分正文待核实。":"第 55 页受限，本机读取未完成。";
      await load();
      await openHistory(t);
      await result(t);
      await has("result-notice-title","部分内容待核实");
      await el("tier-select").selectOption("relaxed");
      await has("results-count","宽松档 0 条");
      await has("coverage-note",limited?"44 个图页":"第 55 页");
      await has("results-vision",limited?"16/60 页":"60/60 页");
      await click("result-notice-coverage");
      await has("results-vision",limited?"本轮已计 24 次":"本轮已计 78 次");
      check(await el("results-vision").evaluate(e=>e.open) && await el("coverage-note").evaluate(e=>document.activeElement===e),
        "零条档位仍显示部分完成，点击未核实范围可展开详情并定位");
      if (limited) {
        await has("results-vision","文字未查全 · 第 49–134 页");
        await has("results-vision","图页未查全 · 第 17–60 页");
        check(await el("coverage-note").isVisible(),"正文与图页分别列出模拟缺口");
      } else {
        check(!(await el("results-vision").innerText()).includes("图页未查全") &&
          await el("coverage-note").isVisible(),"图文复核完成后仍显示第 55 页本机限制");
      }
      await snap("01-limits");
      check(f.count("results")===2 && !f.count("start") && !f.count("claim") && !f.count("read"),
        "回看历史仅查询已有结果，无启动或通知");
    });
  }
  await run("P-06a","历史页完成、稍后查看、未读入口与重开",async ({page,f,el,click,has,hidden,check,snap,load,start,refresh,received,result,row})=>{
    await load();
    const t = await start("甲项目示例.pdf");
    await click("btn-history-home");
    await has("activity-progress","0 / 4 批");
    await el("history-search").fill("甲项目");
    f.finish(t);
    await refresh();
    await has("activity-state","未读");
    await received("claim",1);
    await has("history-unread","1");
    await row(t).filter({hasText:"已完成"}).waitFor();
    check(await row(t).evaluate(r => r.classList.contains("unread")),"历史列表带未读标记");
    check(await el("history-search").inputValue() === "甲项目","刷新历史保留查询词");
    await snap("01-history");
    await click("activity-later");
    await hidden("activity-strip");
    const activityBefore = f.count("activity");
    await refresh();
    await received("activity",activityBefore+1);
    await has("history-unread","1");
    check(!f.count("read") && f.count("claim")===1 && await el("activity-strip").isHidden(),"稍后查看保留未读，重复同步保持横幅收起");
    await snap("02-later");
    await click("history-unread");
    await result(t);
    await received("read",1);
    await hidden("activity-count");
    await click("btn-history-home");
    await row(t).waitFor();
    check(await el("history-unread").isHidden() && !await row(t).evaluate(r => r.classList.contains("unread")),"打开原报告后未读与历史标记同步清除");
    await snap("03-read");
    await page.reload();
    await has("service-state","已连接");
    await click("btn-history-home");
    await row(t).locator("button").click();
    await result(t);
    check(f.count("upload")===1 && f.count("start")===1 && f.count("claim")===1 && f.count("read")===1,
      "页面重开和回看历史未新增投递或审查");
  });
  await run("P-06b","跨项目选稿、编辑中点击通知、保留后查看",async ({page,f,el,click,has,hidden,check,snap,load,start,refresh,advance,received,result,file,target})=>{
    await load();
    const t = await start("演示报告甲.pdf");
    await el("project-select").selectOption(B);
    await has("activity-name",t.originalName);
    await file("乙项目待提交.docx");
    await click("btn-open-settings");
    await click("btn-new-model");
    await el("cfg-model").fill("未保存示例");
    f.finish(t);
    await refresh();
    await has("activity-state","未读");
    await target(f.events[0]);
    check(await el("settings-overlay").isVisible() && await el("cfg-model").inputValue()==="未保存示例" &&
      await el("cfg-model").evaluate(e=>document.activeElement===e),"编辑中的模型名称、焦点和面板保留");
    check(!f.count("read") && !f.count("claim"),"编辑时保留未读");
    await snap("01-editing");
    await click("btn-close-settings");
    await advance(1);
    await received("claim",1);
    await click("activity-open");
    await has("activity-choice-note","乙项目待提交");
    await snap("02-draft");
    await click("activity-stay");
    await hidden("activity-choice");
    check(await el("project-select").inputValue()===B && await el("pending-name").innerText()==="乙项目待提交.docx" &&
      f.count("upload")===1,"暂缓查看保留乙项目选稿");
    await click("activity-open");
    await click("activity-switch");
    await result(t);
    await received("read",1);
    await hidden("activity-count");
    await el("project-select").selectOption(B);
    await has("pending-name","乙项目待提交.docx");
    await snap("03-restored");
    check(f.count("claim")===1 && f.count("read")===1 && f.count("upload")===1 && f.count("start")===1,
      "只打开原版本一次，切回乙项目选稿未提交");
    check(await page.evaluate(()=>document.body.dataset.page==="home"),"回到乙项目仍在选稿页");
  });
  await run("P-06c","双终态与其他稿件的结果、档位、筛选和滚动位置",async ({page,f,el,click,has,hidden,check,snap,load,start,refresh,received,result,openHistory})=>{
    const old = f.finish(f.make("正在核对的旧稿.docx"),"completed",false);
    old.rows = 50;
    await load();
    const startGate = f.hold("start");
    await el("file-input").setInputFiles({name:"后台审查.pdf",mimeType:"application/pdf",buffer:Buffer.from("UI")});
    await click("btn-start-review");
    await click("scope-confirm");
    await until(()=>startGate.entered,"后台任务已启动");
    const t = f.tasks.at(-1);
    await refresh();
    await has("progress-text","0 / 4 批");
    await openHistory(old);
    await result(old);
    await el("tier-select").selectOption("standard");
    await has("results-count","标准档");
    await click("filter-warning");
    await has("filter-status","当前显示 25 条");
    const scroll = await page.evaluate(()=>{
      const region = [document.querySelector(".table-wrap"),document.getElementById("workspace")].find(e=>e.scrollHeight>e.clientHeight+50);
      if (!region) return 0;
      region.scrollTop=120;
      return region.scrollTop;
    });
    f.finish(t);
    startGate.override = {json:structuredClone(t)};
    await refresh();
    await has("activity-state","未读");
    startGate.open();
    await received("start",1);
    await received("claim",1);
    await refresh();
    await result(old);
    check(await el("tier-select").inputValue()==="standard" && await el("filter-warning").getAttribute("aria-pressed")==="true" &&
      await page.locator("#findings-body tr").count()===25,"旧稿档位、筛选和列表保留");
    check(scroll>0 && await page.evaluate(s=>[document.querySelector(".table-wrap"),document.getElementById("workspace")].some(e=>e.scrollTop===s),scroll),"旧稿滚动位置保留");
    check(!f.count("read") && f.count("claim")===1 && f.count("results")===2,"启动回执与进度终态只触发一次未读");
    await snap("01-filter");
    await click("activity-dismiss");
    await received("read",1);
    await hidden("activity-count");
    await hidden("activity-strip");
    await result(old);
    check(f.count("results")===2 && f.count("start")===1,"标为已读原地消除提醒");
  });
  await run("P-06d","迟到的通知查询与新选稿",async ({f,el,click,has,check,snap,load,start,refresh,file,received})=>{
    await load();
    const t=await start("原始样例.pdf");
    await click("btn-cancel");
    f.finish(t);
    await refresh();
    await has("activity-state","未读");
    const lookup=f.hold("event");
    await click("activity-open");
    await until(()=>lookup.entered,"等待通知查询");
    await file("查询时新选.docx");
    lookup.open();
    await received("event",1);
    await has("message","已保留当前工作");
    await has("pending-name","查询时新选.docx");
    await snap("01-late");
    check(await el("activity-open").isVisible() && !f.count("read") && f.count("upload")===1 && !f.count("results"),"迟到的通知查询保留新选稿与未读入口");
  });
  await run("P-06e","当前任务页编辑模型，收到同轮系统通知后关闭面板",async ({f,el,click,has,check,snap,load,start,refresh,advance,native,target,received,result})=>{
    await load();
    const t=await start("同轮编辑示例.pdf");
    await click("btn-open-settings");
    await click("btn-new-model");
    await el("cfg-model").fill("编辑中");
    await native(false,"granted");
    f.finish(t);
    const e=f.events[0];
    e.claimed=true;
    await refresh();
    await has("activity-count","1");
    await native(true,"granted");
    await target(e);
    check(await el("cfg-model").inputValue()==="编辑中" && !f.count("read"),"同轮通知到达时编辑中内容仍可操作");
    await click("btn-close-settings");
    await advance(2);
    if (await el("btn-view-results").isVisible()) await click("btn-view-results");
    await result(t);
    await received("read",1);
    check(f.count("results")===1 && !f.count("claim"),"结束编辑后自动打开或可点击打开，避免停在确认中");
    check(await el("message").isHidden(),"报告打开后收起稍后查看的旧提示");
    await snap("01-after-edit");
  });
  await run("P-06f","上一轮已完成，下一轮排队、运行和跨项目查看",async ({page,f,el,click,has,hidden,check,snap,load,start,refresh,received,result})=>{
    await load();
    const earlier=await start("上一轮示例.pdf");
    await click("btn-cancel");
    // A different window enrolled the second review. Opening its status must be read-only.
    const next=f.make("后续排队示例.docx",B,"queued");
    f.finish(earlier);
    await refresh();
    await has("activity-name",earlier.originalName);
    await has("activity-state","未读");
    await has("paired-name",next.originalName);
    await has("paired-info","排队中");
    await received("claim",1);
    check(await el("paired-bar").getAttribute("aria-valuenow")===null && !f.count("read"),
      "上一轮未读与下一轮排队信息同时可见，排队阶段无虚构计数");
    await snap("01-queued");
    await click("paired-open");
    await has("status-task-name",next.originalName);
    await has("progress-action","等待本机开始");
    await hidden("activity-paired");
    check(await el("project-select").inputValue()===B && await el("activity-name").innerText()===earlier.originalName &&
      f.count("start")===1,"查看另一项目的排队稿只查状态，上一轮通知仍在");
    await click("btn-cancel");
    f.step(next,{phase:"ai",step:"semantic",processed:18,total:48,elapsedMs:266000,
      stageMs:{reading:18000,local:32000,ai:216000,saving:0}});
    await refresh();
    await has("paired-info","18 / 48 批");
    await has("paired-info","04:26");
    check(await el("paired-bar").getAttribute("aria-valuenow")==="18" &&
      await page.evaluate(()=>{
        const a=document.getElementById("activity-paired"),b=document.getElementById("activity-strip");
        return a.getBoundingClientRect().bottom<=b.getBoundingClientRect().top &&
          [a,b].every(region=>region.scrollWidth<=region.clientWidth+1);
      }),"双行进度、用时与通知独立显示，布局无重叠或横向裁切");
    await snap("02-running");
    await click("activity-open");
    await result(earlier);
    await received("read",1);
    await hidden("activity-paired");
    await has("activity-name",next.originalName);
    await has("activity-progress","18 / 48 批");
    await snap("03-result");
    await click("activity-open");
    await has("status-task-name",next.originalName);
    await has("progress-text","18 / 48 批");
    check(await el("project-select").inputValue()===B && f.count("claim")===1 && f.count("read")===1 &&
      f.count("start")===1 && f.count("results")===1,"查看上一轮后自动恢复单行进度，可准确回到当前稿件");
  });
  await run("P-07","重新打开时区分手动暂停、退出前暂停与意外中断",async ({f,el,click,has,check,snap,load,openHistory,row,received,advance})=>{
    const paused=f.make("手动暂停.docx"),exit=f.make("退出前暂停.pdf"),unexpected=f.make("意外中断.pdf");
    for (const [t,kind] of [[paused,"manual"],[exit,"exit"],[unexpected,"unexpected"]]) {
      f.step(t,{interruptKind:kind,processed:3,inFlight:0},"interrupted");
    }
    f.finish(unexpected,"interrupted");
    const old=f.finish(f.make("已回看旧版.pdf"),"completed",false);
    await load();
    await has("activity-name",unexpected.originalName);
    await has("activity-action","上次审查中断");
    await received("claim",1);
    await click("btn-history-home");
    await row(old).waitFor();
    await snap("01-history");
    check(await row(unexpected).locator(".badge").innerText()==="待恢复" &&
      await row(paused).locator(".badge").innerText()==="已暂停","历史状态文字区分意外中断与手动暂停");
    await row(unexpected).locator("button").click();
    await has("progress-action","上次审查中断");
    await has("interrupted-reason","已保存 3 / 4 批");
    await has("resume-target","96 次");
    await has("resume-target",model.host);
    await advance(1);
    await received("read",1);
    await snap("02-interrupted");
    await openHistory(exit);
    await has("progress-action","退出前已暂停");
    await snap("03-exit");
    await openHistory(paused);
    await has("progress-action","已保存本轮进度");
    await has("status-badge","已暂停");
    check(!f.count("start") && !f.count("resume") && f.count("claim")===1 && f.count("read")===1,
      "仅意外中断提醒一次，回看三种状态未自动启动或恢复");
    check(await el("btn-resume").isEnabled(),"用户可以选择手动继续");
  });
  await run("P-08a","汇总、清单延迟、读取失败和手动重读",async ({f,el,click,has,hidden,check,snap,load,start,refresh,received,result})=>{
    await load();
    const t = await start();
    f.step(t,{phase:"saving",step:"aggregating",processed:4},"aggregating");
    await refresh();
    await has("progress-action","正在生成清单");
    check(await el("progress-bar").getAttribute("aria-valuenow") === null,"汇总阶段改用活动指示");
    await snap("01-saving");
    const hold = f.hold("results",failure);
    f.finish(t);
    await refresh();
    await until(()=>hold.entered,"等待延迟清单接口");
    await snap("02-loading");
    check(await el("btn-export-excel").isDisabled() && await el("btn-export-word").isDisabled(),"清单未取到时导出禁用");
    check(await el("result-notice").isHidden() && !f.count("read"),"尚未读到清单时无成功提示与已读回执");
    check(await el("progress-action").isVisible() && (await el("progress-action").innerText()).includes("正在确认清单"),
      "清单请求挂起时可见「正在确认清单」");
    hold.open();
    await has("btn-view-results","重新读取清单");
    await has("progress-action","暂未读取到清单");
    await snap("03-read-error");
    check(!f.count("read") && !f.count("claim"),"读取失败后保留未读");
    await click("btn-view-results");
    await result(t);
    await received("read",1);
    await hidden("activity-count");
    check(f.count("results")===2 && f.count("upload")===1 && f.count("start")===1,"只重试失败的清单读取");
    check(await el("message").isHidden(),"重读成功后清除上一次的读取错误");
    await snap("04-read-ok");
  });
  await run("P-08b","结果写入失败和引导",async ({f,el,click,has,check,snap,load,start,refresh,received})=>{
    await load();
    const t=await start("保存失败样例.pdf");
    f.step(t,{phase:"saving",step:"aggregating"},"aggregating");
    await refresh();
    await has("progress-action","正在生成清单");
    f.finish(t,"failed");
    await refresh();
    await has("progress-action","本轮未生成清单");
    await has("failed-reason","目录权限");
    await received("read",1);
    await snap("01-failed");
    check(await el("btn-view-results").isHidden() && await el("result-notice").isHidden() &&
      await el("results-panel").isHidden(),"写入失败显示保存条件，未显示完成或零条");
    await click("btn-history-home");
    await has("history-list","失败");
    check(f.count("start")===1 && !f.count("results") && !f.count("claim"),"历史保留失败记录，未自动重查");
  });
  await run("P-08c","切档缓存、导出期间点击提醒与单格式重试",async ({page,f,el,click,has,hidden,check,snap,load,start,refresh,received,result,openHistory,target})=>{
    const old=f.finish(f.make("已审查示例.docx"),"completed",false);
    await load();
    const t=await start("新审查示例.pdf");
    await openHistory(old);
    await result(old);
    const delayed=f.hold("results");
    await el("tier-select").selectOption("relaxed");
    await until(()=>delayed.entered,"等待宽松档");
    check(await el("btn-export-word").isDisabled(),"切档期间导出禁用");
    await el("tier-select").selectOption("standard");
    await has("results-count","标准档 2 条");
    delayed.open();
    await el("tier-select").selectOption("strict");
    await has("results-count","严格档 4 条");
    await el("tier-select").selectOption("standard");
    await has("results-count","标准档 2 条");
    check(f.count("results")===3,"迟到的宽松档未覆盖标准档，已读取档位复用缓存");
    await click("filter-warning");
    await has("filter-status","当前显示 1 条");
    await click("btn-export-word");
    await has("export-tier-note","标准档全部 2 条");
    await el("export-path").fill("演示导出.docx");
    const saving=f.hold("download",failure);
    await click("btn-export-confirm");
    await until(()=>saving.entered,"等待导出");
    await has("export-status","正在生成文件");
    f.finish(t);
    await refresh();
    await has("activity-state","未读");
    await target(f.events[0]);
    check(await page.evaluate(()=>PapercheckActivity.busy().exporting) && await el("btn-export-confirm").isDisabled() &&
      await el("export-path").inputValue()==="演示导出.docx" && !f.count("read"),"导出中点击提醒保留原稿、文件名和忙碌状态");
    await snap("01-export");
    saving.open();
    await has("btn-export-confirm","重试下载");
    await has("export-status","清单仍可使用");
    await snap("02-retry");
    const download=page.waitForEvent("download");
    await click("btn-export-confirm");
    const file=await download;
    assert.equal(file.suggestedFilename(),"演示导出.docx");
    assert.equal(await file.failure(),null);
    await hidden("export-panel");
    await result(old);
    const requests=f.record.calls.filter(c=>c.op==="download");
    check(requests.length===2 && requests.every(c=>c.format==="docx" && c.tier==="standard" && c.taskId===old.taskId &&
      c.resultId===old.resultId && c.documentVersion===old.documentVersion),"失败后仅重试原任务原版本标准档 Word 导出");
    await click("activity-open");
    await result(t);
    await received("read",1);
    check(f.count("start")===1 && f.count("results")===4 && f.count("read")===1,"导出完成后可打开新报告，未重复审稿");
  });
  await run("P-08d","等待清单时切换项目，迟到结果保持隔离",async ({f,el,click,has,check,snap,load,start,refresh,advance,received,result,openHistory})=>{
    const other=f.finish(f.make("已选清单.docx",B),"completed",false);
    await load();
    const t=await start("原项目结果.pdf");
    const late=f.hold("results");
    f.finish(t);
    await refresh();
    await until(()=>late.entered,"原项目清单读取挂起");
    await has("progress-action","正在确认清单");
    await el("project-select").selectOption(B);
    await openHistory(other);
    await result(other);
    await click("filter-error");
    late.open();
    await advance(1);
    await result(other);
    check(await el("filter-error").getAttribute("aria-pressed")==="true" && !f.count("read"),
      "甲项目迟到清单未覆盖乙项目结果或筛选，甲项目仍未读");
    await snap("01-isolation");
    await click("activity-open");
    await result(t);
    await received("read",1);
    check(f.count("results")===3 && f.count("start")===1,"主动查看时可重新读取原项目的正确清单");
  });
  await run("P-08e","清单读取十五秒超时与迟到响应",async ({f,el,click,has,hidden,check,snap,load,start,refresh,advance,received,result})=>{
    await load();
    const t=await start("清单读取超时样例.pdf");
    const hanging=f.hold("results");
    f.finish(t);
    await refresh();
    await until(()=>hanging.entered,"等待清单读取");
    await advance(14);
    await has("progress-action","正在确认清单");
    check(await el("btn-view-results").isHidden() && await el("result-notice").isHidden() &&
      !f.count("read"),"第 14 秒保持确认中，未提前显示成功或消费未读");
    await advance(1);
    await has("message","清单读取超时");
    await has("btn-view-results","重新读取清单");
    await has("progress-action","暂未读取到清单");
    check(f.count("results")===1 && !f.count("read") && await el("btn-export-excel").isDisabled(),
      "第 15 秒提供手动重读，导出保持禁用");
    await snap("01-timeout");
    await click("btn-view-results");
    await result(t);
    await received("read",1);
    await hidden("activity-count");
    hanging.open();
    await advance(1);
    await result(t);
    check(f.count("results")===2 && f.count("start")===1 && f.count("read")===1 && !f.count("claim"),
      "超时只重试读取一次，迟到回执未重新投递或提交");
    check(await el("message").isHidden(),"重读成功后清除先前的超时提示");
    await snap("02-recovered");
  });
  await run("P-09a","模拟权限拒绝、离开应用和未读重开",async ({page,f,el,click,has,hidden,check,snap,load,file,refresh,native,received,result})=>{
    await load();
    await native(true,"unknown");
    await file("授权拒绝样例.pdf");
    await has("notify-intro","首次开始时会请求通知权限");
    await snap("00-intro");
    await click("btn-start-review");
    await click("scope-confirm");
    await has("progress-text","0 / 4 批");
    const t=f.tasks.at(-1);
    check(await page.evaluate(()=>window.bridgeMessages.filter(m=>m.action==="started").length===1),
      "首次主动启动审查只向模拟桌面桥发送一次开始消息");
    await native(true,"denied");
    await has("progress-notify-text","已保留应用内提醒");
    check(await el("progress-notify-settings").isVisible(),"权限拒绝后显示系统设置入口");
    await click("btn-open-settings");
    await has("notify-explanation","权限未开启");
    await snap("01-denied");
    await el("notify-enabled").uncheck();
    await received("preferences",1);
    await click("btn-close-settings");
    await has("progress-notify-text","结束时在应用内提醒");
    await click("btn-cancel");
    await native(false);
    f.finish(t);
    await refresh();
    await has("activity-state","未读");
    check(!f.count("claim") && !f.count("read"),"应用失焦时未抢先认领或清除未读");
    await native(true);
    await received("claim",1);
    await has("activity-count","1");
    check(await page.evaluate(()=>!window.bridgeMessages.some(m=>["settings","requestPermission"].includes(m.action))),
      "拒绝后界面未再次显式申请权限或触发系统设置");
    await snap("02-inbox");
    await page.reload();
    await has("service-state","已连接");
    await native(true);
    await has("activity-count","1");
    await click("btn-open-settings");
    await has("notify-explanation","权限未开启");
    check(!await el("notify-enabled").isChecked(),"重新打开保留仅应用内提醒偏好");
    await click("btn-close-settings");
    await click("activity-open");
    await result(t);
    await received("read",1);
    await hidden("activity-count");
    check(f.count("claim")===1 && f.count("read")===1 && f.count("start")===1,"跨页面重开保留未读，查看后只产生一次已读");
  });
  await run("P-09b","模拟系统已投递、应用内点击与回执去重",async ({page,f,el,click,has,hidden,check,snap,load,start,refresh,native,received,result,target})=>{
    await load();
    await native(true,"granted");
    const t=await start("模拟后台结果.pdf");
    await click("btn-cancel");
    await native(false,"granted");
    f.finish(t,"partial");
    const e=f.events[0];
    e.claimed=true;
    await refresh();
    await has("activity-state","未读");
    await native(true,"granted");
    await has("activity-action","部分内容待核实");
    await snap("01-return");
    await target(e);
    await result(t);
    await received("read",1);
    await hidden("activity-count");
    await target(e);
    await refresh();
    await has("result-notice-title","部分内容待核实");
    check(!f.count("claim") && f.count("read")===1 && f.count("results")===1 && f.count("start")===1,
      "系统已认领的未读消息可打开，重复点击未重新取数或投递");
    check(await page.evaluate(()=>window.bridgeMessages.filter(m=>m.action==="read").length===1) &&
      await el("activity-strip").isHidden(),"向模拟系统桥发送一次已读回执");
  });
  await run("P-10","应用切回首帧、跨项目紧凑进度与延迟响应",async ({page,f,el,click,has,check,snap,load,start,refresh,advance,native,received,result})=>{
    await load();
    const t=await start("长稿示例.pdf");
    f.step(t,{processed:18,total:48,elapsedMs:266000,stageMs:{reading:18000,local:32000,ai:216000,saving:0}});
    await refresh();
    await has("progress-text","18 / 48 批");
    await el("project-select").selectOption(B);
    await has("activity-progress","18 / 48 批");
    await native(false);
    const background=f.hold("progress");
    await advance(3);
    await until(()=>background.entered,"后台查询");
    f.step(t,{processed:24,elapsedMs:286000,stageMs:{reading:18000,local:32000,ai:236000,saving:0}});
    const newer=f.hold("progress");
    const frame=await page.evaluate(()=>{
      PapercheckActivity.native({front:true,permission:"denied"});
      return document.getElementById("activity-strip").innerText;
    });
    check(frame.includes("18 / 48 批") && frame.includes("04:26") && frame.includes("正在同步"),"前台第一帧保留 18 / 48 批、上次耗时与同步说明");
    await until(()=>newer.entered,"切回自动取最新快照");
    await snap("01-return");
    newer.open();
    await has("activity-progress","24 / 48 批");
    background.open();
    await received("progress",3);
    await advance(1);
    await has("activity-progress","24 / 48 批");
    await snap("02-fresh");
    check(await el("project-select").inputValue()===B && f.last("progress").afterSequence==="0","迟到的后台回执未覆盖前台新快照，保留当前项目");
    await click("activity-open");
    await has("progress-text","24 / 48 批");
    check(await el("project-select").inputValue()===A && await el("status-task-name").innerText()===t.originalName,
      "紧凑进度可直接返回原项目和原稿");
    await snap("03-detail");
    await native(false);
    f.finish(t);
    await advance(4);
    check(!f.count("read") && !f.count("claim"),"处于后台期间未消费提醒");
    await native(true);
    await result(t);
    await received("read",1);
    check(f.count("results")===1 && f.count("upload")===1 && f.count("start")===1,"离开时已完成，切回后直接显示本轮清单一次");
    await snap("04-completed");
  });
  await run("P-11","三批并行计时、暂停两分钟和恢复",async ({page,f,el,click,has,check,snap,load,start,refresh,advance,received})=>{
    await load();
    const t=await start("并行计时示例.pdf");
    const times=()=>page.locator("#progress-stages small").allTextContents();
    f.step(t,{inFlight:3});
    await refresh();
    await page.locator("#progress-details summary").first().click();
    await has("progress-facts","正在处理3 批");
    await received("preferences",1);
    for (let i=1;i<=20;i++) {
      t.progress.stageMs.ai=i*1000;
      t.progress.elapsedMs=50000+i*1000;
      await advance(1);
      if (i%3===0) await has("progress-sync","刚刚");
    }
    await has("progress-elapsed","01:10");
    check((await times()).join()==="00:18,00:32,00:20,待开始","三批并行时 AI 阶段只累计 20 秒，已完成阶段保留");
    await snap("01-parallel");
    await click("btn-pause");
    await received("interrupt",1);
    f.step(t,{interruptKind:"manual",processed:3,pauseRequested:false,inFlight:0},"interrupted");
    await refresh();
    await has("status-badge","已暂停");
    await advance(120);
    check((await times())[2]==="00:20" && (await el("progress-elapsed").innerText()).includes("01:10"),
      "两分钟暂停期间 AI 耗时和全程计时均冻结");
    await click("btn-resume");
    await has("status-badge","审查中");
    t.progress.stageMs.ai=21000;
    t.progress.elapsedMs=71000;
    await advance(1);
    await has("progress-elapsed","01:11");
    check((await times()).join()==="00:18,00:32,00:21,待开始","恢复后一秒从已保存耗时继续累计");
    await snap("02-resumed");
  });
} finally {
  await browser.close();
  writeReport();
  console.log("Report",out);
  if (!report.passed) process.exitCode = 1;
}
