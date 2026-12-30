// node tests/triage_ui.mjs [playwright-package] [chromium-executable]
// 离线合成接口。只读前端资源，所有下载及可选截图保存在临时目录。
import assert from "node:assert/strict";
import {existsSync,mkdtempSync,readdirSync} from "node:fs";
import {createRequire} from "node:module";
import {homedir,tmpdir} from "node:os";
import {join} from "node:path";
import {fileURLToPath} from "node:url";

const cached = join(homedir(),".cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright");
const cache = join(homedir(),"Library/Caches/ms-playwright");
const shell = existsSync(cache) && readdirSync(cache).filter(n => n.startsWith("chromium_headless_shell-"))
  .map(n => join(cache,n,"chrome-headless-shell-mac-arm64/chrome-headless-shell")).find(existsSync);
const home = mkdtempSync(join(tmpdir(),"papercheck-triage-ui-"));
process.env.HOME = process.env.TMPDIR = home;
const {chromium} = createRequire(import.meta.url)(process.argv[2] || (existsSync(cached) ? cached : "playwright"));
const root = fileURLToPath(new URL("../papercheck/frontend/",import.meta.url));
const origin = "https://triage.test";
const browser = await chromium.launch({headless:true,executablePath:process.argv[3] || shell || undefined,
  downloadsPath:home,env:{HOME:home,TMPDIR:home,PATH:"/usr/bin:/bin"},
  args:["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND","--disable-notifications",
    "--no-proxy-server","--use-mock-keychain","--password-store=basic"]});
const context = await browser.newContext({offline:true,serviceWorkers:"block",locale:"zh-CN",
  viewport:{width:1280,height:820},reducedMotion:"reduce"});
const page = await context.newPage();
page.setDefaultTimeout(5000);
const errors = [], requests = [], downloads = [];
page.on("pageerror",error => errors.push(error.stack));
page.on("download",file => downloads.push(file.suggestedFilename()));
const ids = ({projectId,taskId,documentVersion,resultId}) => ({projectId,taskId,documentVersion,resultId});
const diagnosis = {code:"truncated",title:"模型回复达到长度上限，内容被截断。",advice:"请核对模型的输出长度设置后重试。"};
const exclusions = [{code:"column",reason:"表格引文未唯一定位到单元格",count:2}];
const summary = {planned:1,submittedBatches:1,returnedBatches:1,attempts:1,failedBatches:0,skippedBatches:0,
  submittedUnits:19,reviewedUnits:19,totalUnits:19,unitLabel:"章节",returned:23,admitted:16,pending:5,
  rejected:2,exclusions,formalAI:16,formalLocal:7,formalJoint:0,legacy:false,coverageLimited:false};
const cov = {locationMethod:"structural",structuralIndex:{sectionCount:19},modelReview:{status:"completed",calls:1},
  chapterReview:{text:{total:2,completed:2},semantic:{total:1,completed:1}}};
function task(taskId,patch) {
  return {taskId,projectId:"one",originalName:"群体药代动力学研究.docx",documentVersion:"version-"+taskId,
    resultId:"result-"+taskId,format:"docx",createdAt:"2026-12-29T00:48:53Z",status:"completed",
    modelIdentity:{model:"模拟复核模型",host:"local.test"},coverage:cov,reviewSummary:summary,
    progress:{phase:"finished",step:"done",elapsedMs:58400,stageMs:{reading:2100,local:10300,ai:41000,saving:5000}},
    ...patch};
}
const report = task("round1");
const semanticSkill = detail => ({skills:[{id:"semantic",name:"语义复核",scope:"本轮正文",example:"报告",limit:"核对引文",
  status:"limited",detail,directions:["semantic"]}]});
const prior = task("prior",{status:"partial",originalName:"历史稿件.docx",
  restrictedNote:"模型复核受限：已剔除 7 条未通过本机核对的候选",
  coverage:{...cov,modelReview:{status:"partial",calls:1},reviewSkills:semanticSkill("已剔除 7 条候选。"),
    chapterReview:{semantic:{total:1,completed:0,restricted:1}}},
  reviewSummary:{...summary,legacy:true,returned:null,admitted:null,pending:null,rejected:7,exclusions:[],
    submittedUnits:null,reviewedUnits:null}});
const gap = task("gap",{status:"partial",originalName:"部分复核.docx",
  coverage:{...cov,modelReview:{status:"partial",calls:3,diagnostic:diagnosis},reviewSkills:semanticSkill("部分正文未获得结果。"),
    chapterReview:{semantic:{receipts:[{status:"completed",start:1,end:12},
      {status:"failed",start:13,end:16},{status:"skipped",start:17,end:19}]}}},
  reviewSummary:{...summary,planned:3,submittedBatches:2,attempts:3,submittedUnits:16,reviewedUnits:12,
    skippedBatches:1,failedBatches:1,coverageLimited:true}});
const failed = task("failed",{status:"failed",originalName:"输出截断.docx",resultId:null,
  failureReason:"HTTP 401 sk-hidden-raw-provider-body",
  coverage:{failedAt:"reviewing",completedUnits:19,modelReview:{diagnostic:diagnosis,calls:3,allRequestsFailed:true}},
  progress:{phase:"ai",step:"semantic",elapsedMs:37000,stageMs:{reading:2000,local:4000,ai:31000}},
  reviewSummary:{planned:1,attempts:3,returnedBatches:0,submittedBatches:1,failedBatches:1}});
const none = task("none",{originalName:"空意见.docx",reviewSummary:{...summary,returned:0,rejected:0,pending:0,
  admitted:0,formalAI:0,formalLocal:0,formalJoint:0,exclusions:[]}});
const unknown = task("legacy",{originalName:"旧版文档.docx",reviewSummary:undefined,coverage:{}});
const history = [unknown,failed,gap,none,prior,report];
const source = (i,text) => ({locationId:"loc-"+i,positionText:"第 "+i+" 章 · 第 3 段",excerpt:text});
const rows = [
  {category:"报告遗漏",reason:"报告列出协变量筛选结果，未见筛选标准的说明。请核对方法部分是否需要补充阈值。",
    checkCode:"omission",checkReason:"原文涉及相关方法，未见明确列项要求。请核实适用范围和其他章节说明。",
    source:source(3,"根据逐步法筛选协变量，最终纳入体重与年龄。"),
    related:[source(6,"体重作为清除率的协变量进入最终模型。"),source(8,"最终模型的协变量效应见表 12。")]},
  {category:"实测数列来源",reason:"两组重复出现相同的浓度变化趋势，请核对记录来源。",checkCode:"series_source",
    checkReason:"附近另有预测说明，请区分实测与模拟数据。",source:source(4,"组别 A 实测值 4.2、3.6、2.4。"),related:[]},
  {category:"引文关系",reason:"两处提到的研究人群是否一致，仍需结合入组条件判断。",checkCode:"relation",
    checkReason:"统计口径待确认。",source:source(5,"纳入主要分析集。"),related:[source(7,"安全性集包括所有受试者。")]},
  {category:"专业缺项",reason:"模型评价是否需要补充缺失数据处理方法。",checkCode:"professional_rule",
    checkReason:"同处已有本地专业提示，请核对适用范围。",source:source(9,"按方案开展模型评价。"),related:[]},
  {category:"特殊字符",reason:"核对 <img src=x onerror=alert(1)> 字样。",checkCode:"relation",checkReason:"按原文确认。",
    source:source(10,"<script>window.foreign=true</script>"),related:[]},
].map((item,i) => ({...item,id:"candidate-1-"+(i+1),decision:"pending"}));
let revision = 0, fault = "", trashed = false;
const record = {id:"removed",kind:"review",projectId:"one",name:report.originalName,restorable:true};
const result = (t,tier) => {
  const strict = tier === "strict";
  const reviewSummary = t.reviewSummary && t !== none && !strict ?
    {...t.reviewSummary,formalAI:2,formalLocal:1,formalJoint:1} : t.reviewSummary;
  const findings = Array.from({length:[none,unknown].includes(t) ? 0 : strict ? 23 : 4},(_,i) =>
    ({id:"F"+i,category:i<3 ? "前后矛盾" : "用词",severity:i<3 ? "Error" : "Warning",reason:"两处记录的分析人数不同，请核对。",
      source:source(i+1,"共纳入 135 例受试者。"),directions:i<16 ? ["semantic"] : ["AI03"],related:[source(5,"纳入 130 例。")]}));
  return {...t,reviewSummary,header:{originalName:t.originalName,tier,checkedScope:t.coverage,restrictedNote:t.restrictedNote},findings};
};
async function respond(route) {
  const req = route.request(), {origin:host,pathname:path,searchParams:q} = new URL(req.url());
  assert.equal(host,origin);
  if (path === "/" || /^\/[\w-]+\.(css|js)$/.test(path))
    return route.fulfill({path:join(root,path === "/" ? "index.html" : path.slice(1))});
  const reply = (json,status=200) => route.fulfill({status,json});
  if (path === "/api/projects") return reply({projects:[{projectId:"one",name:"模拟研究"},{projectId:"two",name:"项目乙"}]});
  if (path === "/api/health") return reply({version:"mock"});
  if (path === "/api/reviews/activity") return reply({active:[],unread:[],tourSeen:true});
  if (path.endsWith("/history")) return reply({history:path.includes("/one/") ? history.filter(t => !trashed || t !== report) : []});
  if (path.includes("/results/")) return reply(result(history.find(t => path.endsWith("/"+t.resultId)),q.get("tier")));
  if (path === "/api/model/profiles") return reply({profiles:[]});
  if (path === "/api/trash") return reply({projectId:"one",items:trashed ? [record] : []});
  if (path.endsWith("/evidence")) {
    const item = rows.find(r => r.id === q.get("findingId"));
    assert.deepEqual(ids(Object.fromEntries(q)),ids(report));
    assert.ok([item.source,...item.related].some(r => r.locationId === q.get("locationId")));
    const located = r => ({...r,kind:"paragraph",found:true,displayText:r.positionText,detail:r});
    return reply({...ids(report),findingId:item.id,source:located(item.source),related:item.related.map(located),
      ...(fault === "foreignEvidence" ? {resultId:"other",source:located(source(3,"跨版文字"))} : {})});
  }
  assert.equal(req.method(),"POST",path);
  const body = req.postDataJSON();
  requests.push({path,body});
  if (path === "/api/trash/move" || path === "/api/trash/restore") {
    trashed = path.endsWith("/move");
    return reply({changed:1,items:[record],projectId:"one"});
  }
  assert.deepEqual(ids(body),ids(report));
  if (path === "/api/office/preview") return reply({...ids(report),locationId:body.locationId,
    fileIndex:0,fileName:report.originalName,fileType:"docx",document:{page:1,pageCount:1,paragraphCount:1,
    blocks:[{kind:"paragraph",paragraphNo:1,text:"候选原文预览",focus:true}]}});
  if (path === "/api/triage/decide") {
    assert.equal(body.revision,revision);
    const row = rows.find(item => item.id === body.candidateId);
    revision++;
    if (fault === "conflict") {
      row.decision = "ignored";
      return reply({error:{message:"sk-hidden-conflict"}},409);
    }
    row.decision = body.decision;
  } else if (path === "/api/triage/download" || path === "/api/reviews/round1/download") {
    if (path.includes("triage")) assert.equal(body.revision,revision);
    if (fault === "mime") return reply({untrusted:"sk-hidden-download"});
    return route.fulfill({body:"fixture",contentType:"application/vnd.openxmlformats-officedocument."+
      (body.format === "xlsx" ? "spreadsheetml.sheet" : "wordprocessingml.document")});
  } else {
    assert.equal(path,"/api/triage/list");
    assert.deepEqual(body,ids(report));
  }
  const data = {...ids(report),revision,items:structuredClone(rows),exclusions};
  if (fault === "version") data.documentVersion = "foreign";
  if (fault === "duplicate") data.items[1].id = data.items[0].id;
  if (fault === "location") data.items[0].source.locationId = "";
  return reply(data);
}
await context.route("**/*",route => respond(route).catch(error => {errors.push(error.stack);return route.abort();}));
const el = name => page.locator("#"+name);
const click = name => el(name).click();
const has = (name,text) => el(name).filter({hasText:text}).waitFor();
const hidden = name => el(name).waitFor({state:"hidden"});
const shot = name => process.env.PAPERCHECK_UI_SHOTS ? page.screenshot({path:join(home,name+".png")}) : undefined;
const row = t => page.locator('.history-item[data-task="'+t.taskId+'"]');
const open = async t => {
  await click("btn-history-home");
  await row(t).locator("> button").click();
  await has(t.status === "failed" ? "status-task-name" : "results-file",t.originalName);
};
const filter = key => page.locator('[data-filter="'+key+'"]').click();
const choose = key => page.locator('[data-decision="'+key+'"]').click();
const focus = () => page.evaluate(() => document.activeElement.id);
const delay = key => page.evaluate(method => {
  const original = Api[method];
  window.reply = null;
  Api[method] = async (...args) => {
    Api[method] = original;
    const result = await original(...args);
    return new Promise(resolve => {window.reply = () => resolve(result);});
  };
},key);
const modal = async () => { await click("triage-open"); await el("triage-content").waitFor(); };
async function layout(width,height,name) {
  await page.setViewportSize({width,height});
  await shot(name + "-" + width);
  const wide = await page.evaluate(() => [...document.querySelectorAll(
    "#workspace,#results-header,#review-summary,#triage-dialog,#triage-content,#triage-toolbar,#triage-actions,"+
    "#triage-item,#triage-scroll,#triage-evidence,#triage-evidence-body,#failed-section"
  )].filter(e => e.clientWidth > 0 && e.scrollWidth > e.clientWidth+1).map(e => e.id));
  assert.deepEqual(wide,[],name+" overflow at "+width);
}
async function compactWindow(width,height) {
  await page.setViewportSize({width,height});
  const issues = await page.evaluate(() => {
    const dialog = document.getElementById("triage-dialog");
    const area = dialog.getBoundingClientRect();
    const bad = [];
    if (dialog.scrollTop || dialog.scrollHeight > dialog.clientHeight + 1) bad.push("dialog scroll");
    for (const button of dialog.querySelectorAll("#triage-actions button:not([hidden]),#triage-export button")) {
      const rect = button.getBoundingClientRect();
      const atBottom = document.elementFromPoint(rect.x + rect.width/2,rect.bottom-2);
      if (rect.top < area.top || rect.bottom > area.bottom || !button.contains(atBottom)) bad.push(button.innerText);
    }
    return bad;
  });
  await shot("06-short-"+width+"-"+height);
  assert.deepEqual(issues,[],"小窗口操作按钮 "+width+"×"+height);
}
try {
  await page.goto(origin);
  await open(report);
  assert.equal(await el("tier-select").inputValue(),"strict");
  await has("result-notice-title","审查完成");
  await has("review-mode","AI 已复核");
  await has("review-range","已发起 19 / 19 个章节");
  await has("review-range","有效返回 1 / 1 批");
  await has("review-candidates","返回 23 条 · 初核通过 16 条 · 转人工 5 条 · 过滤 2 条");
  await has("formal-sources","AI 16 条 · 本地规则 7 条 · 共同命中 0 条");
  await hidden("coverage-note");
  await shot("01-results");
  await click("review-breakdown");
  await has("review-details","未唯一定位到单元格");
  await click("review-breakdown");
  await el("tier-select").selectOption("standard");
  await has("formal-sources","共同命中 1 条");
  await click("filter-error");
  await has("formal-sources","AI 2 条 · 本地规则 1 条");
  await el("tier-select").selectOption("strict");
  await has("formal-sources","AI 16 条");
  await click("filter-clear");
  await modal();
  await shot("02-triage");
  await has("triage-reason","协变量");
  await has("triage-check","明确列项要求");
  assert.equal(await el("triage-refs").locator("button").count(),3);
  await el("triage-refs").locator("button").first().click();
  await has("triage-evidence-status","已核对");
  await click("triage-next");
  await has("triage-evidence-status","已核对");
  await has("triage-evidence-body","体重作为清除率");
  await el("triage-evidence-body").locator(".office-open").click();
  await has("office-viewer","候选原文预览");
  await page.keyboard.press("Escape");
  await hidden("office-dialog");
  await shot("03-evidence");
  fault = "foreignEvidence";
  await click("triage-previous");
  await has("triage-evidence-status","本轮保存的摘录");
  assert.ok(!(await el("triage-evidence-body").innerText()).includes("跨版文字"));
  fault = "";
  await page.keyboard.press("Escape");
  await hidden("triage-evidence");
  await el("triage-list").locator("button").first().press("End");
  await has("triage-reason","<img");
  assert.equal(await el("triage-dialog").locator("img,script").count(),0);
  await page.keyboard.press("Home");
  await has("triage-reason","协变量");
  await choose("accepted");
  await has("triage-state","已采纳");
  await filter("accepted");
  await has("triage-export-note","已采纳候选 1 条");
  const download = page.waitForEvent("download");
  await click("triage-xlsx");
  assert.match((await download).suggestedFilename(),/^人工核实-已采纳-.+\.xlsx$/);
  assert.equal(requests.at(-1).body.filter,"accepted");
  await choose("pending");
  await has("triage-empty","已采纳");
  assert.ok(await el("triage-xlsx").isDisabled());
  await filter("pending");
  await choose("falsePositive");
  await has("triage-heading","实测数列");
  assert.doesNotMatch(await el("triage-status").innerText(),/候选 01/);
  await choose("ignored");
  await has("triage-heading","引文关系");
  await filter("all");
  await has("triage-state","误判");
  fault = "conflict";
  await choose("accepted");
  await has("triage-status","另一窗口");
  await has("triage-state","已忽略");
  fault = "mime";
  await click("triage-docx");
  await has("triage-status","导出失败");
  assert.equal(downloads.length,1);
  fault = "";
  const documentDownload = page.waitForEvent("download");
  await click("triage-docx");
  assert.match((await documentDownload).suggestedFilename(),/^人工核实-全部-.+\.docx$/);
  await shot("04-decisions");
  await page.keyboard.press("Escape");
  await hidden("triage-dialog");
  assert.equal(await focus(),"triage-open");
  assert.equal(await el("findings-body").locator("tr").count(),23);
  await click("btn-export-excel");
  await has("export-tier-note","严格档全部 23 条");
  const ordinaryDownload = page.waitForEvent("download");
  await click("btn-export-confirm");
  await ordinaryDownload;
  assert.equal(requests.at(-1).path,"/api/reviews/round1/download");
  assert.deepEqual(requests.at(-1).body,{...ids(report),tier:"strict",format:"xlsx"});
  await page.keyboard.press("Escape");
  await layout(850,630,"05-results");
  await layout(520,680,"05-results");
  await modal();
  await layout(520,680,"06-narrow");
  await el("triage-select").selectOption(rows[2].id);
  await has("triage-heading","引文关系");
  await page.evaluate(() => document.documentElement.style.setProperty("--window-inset","32px"));
  await page.setViewportSize({width:740,height:500});
  await choose("falsePositive");
  await has("triage-status","候选 03 已保存");
  for (const height of [500,460,400,360]) await compactWindow(740,height);
  await el("triage-list").locator("button").nth(2).press("ArrowUp");
  await has("triage-heading","实测数列");
  assert.equal(await el("triage-status").innerText(),"");
  await el("triage-list").locator("button").nth(2).click();
  await choose("pending");
  await has("triage-status","候选 03 已保存");
  await compactWindow(390,500);
  await el("triage-select").selectOption(rows[1].id);
  await has("triage-heading","实测数列");
  assert.equal(await el("triage-status").innerText(),"");
  await compactWindow(390,780);
  await page.evaluate(() => document.documentElement.style.removeProperty("--window-inset"));
  await layout(375,610,"06-narrow");
  await layout(860,540,"06-narrow");
  await layout(1280,820,"06-narrow");
  await click("triage-close");
  await open(prior);
  await hidden("result-notice-coverage");
  await hidden("coverage-note");
  await hidden("triage-open");
  await has("review-range","共 19 个章节");
  await has("review-range","有效返回 1 / 1 批");
  await has("review-candidates","旧版未保存候选明细");
  await has("review-candidates","过滤 7 条");
  await has("result-notice-title","审查完成");
  assert.doesNotMatch(await el("results-panel").innerText(),/AI 语义 0\/1|部分完成|模型复核受限|返回 0 条/);
  await shot("07-prior");
  await click("btn-result-skills");
  await has("skill-state","已筛查");
  await has("skill-note","过滤 7 条");
  assert.doesNotMatch(await el("skills-footnote").innerText(),/本轮有受限内容/);
  assert.equal(await page.evaluate(() => state.resultHeader.checkedScope.reviewSkills.skills[0].status),"limited");
  await shot("07a-prior-skills");
  await click("btn-close-skills");
  await click("btn-back-to-status");
  await has("status-badge","已完成");
  await hidden("partial-section");
  await click("btn-history-home");
  await row(prior).locator(".badge").filter({hasText:"已完成"}).waitFor();
  await row(gap).locator(".badge").filter({hasText:"部分完成"}).waitFor();
  await row(gap).locator("> button").click();
  await has("review-range","已发起 16 / 19");
  await has("review-range","已确认 12 / 19");
  await has("review-range","失败 1 批");
  await has("review-range","跳过 1 批");
  await has("coverage-note","长度");
  await click("result-notice-coverage");
  assert.equal(await focus(),"coverage-note");
  await click("review-breakdown");
  await has("review-details","第 13–16 章");
  await has("review-details","第 17–19 章");
  await shot("08-gap");
  await click("btn-result-skills");
  await has("skill-state","部分受限");
  await has("skill-note","部分正文未获得结果");
  await has("skills-footnote","本轮有受限内容");
  await click("btn-close-skills");
  await open(none);
  await has("review-candidates","返回 0 条");
  await hidden("triage-open");
  await hidden("coverage-note");
  await has("findings-empty","零条");
  await open(unknown);
  await hidden("review-summary");
  await hidden("formal-sources");
  await open(failed);
  await has("failed-reason","截断");
  await has("failed-progress","3 次");
  await el("failed-details").locator("summary").click();
  await el("failed-details").locator("div").filter({hasText:"truncated"}).waitFor();
  assert.doesNotMatch(await el("failed-section").innerText(),/sk-hidden|密钥|HTTP 401/);
  await shot("09-failed");
  await click("btn-check-config");
  await el("settings-overlay").waitFor();
  await click("btn-close-settings");
  await hidden("settings-overlay");
  await el("btn-retry").waitFor();
  await layout(535,640,"09-failed");
  await page.setViewportSize({width:1180,height:800});
  for (const [raw,pattern] of [["HTTP 401","鉴权"],["HTTP 403 鉴权失败","权限"],
    ["HTTP 402","余额"],["HTTP 429","频率"],["模型超时","超时"],["模型服务连接失败","网络"],
    ["模型正文为空","为空"],["JSON 结构异常","JSON"],["模型回复被截断","输出长度"]]) {
    const message = await page.evaluate(reason => {
      renderFailure({...state.currentTask,coverage:{failedAt:"reviewing"},
        failureReason:reason+" sk-hidden-legacy-response"});
      return document.getElementById("failed-section").innerText;
    },raw);
    assert.ok(message.includes(pattern),raw);
    assert.doesNotMatch(message,/sk-hidden/);
    if (raw !== "HTTP 401") assert.doesNotMatch(message,/密钥/);
  }
  await open(report);
  for (const type of ["version","duplicate","location"]) {
    fault = type;
    await click("triage-open");
    await has("triage-error","读取失败");
    assert.equal(await el("triage-list").textContent(),"");
    await hidden("triage-export");
    fault = "";
    await click("triage-retry");
    await has("triage-state","已忽略");
    await click("triage-close");
  }
  await delay("listTriage");
  await click("triage-open");
  await page.waitForFunction(() => !!window.reply);
  await click("triage-close");
  await modal();
  await choose("accepted");
  await has("triage-state","已采纳");
  await page.evaluate(() => window.reply());
  await has("triage-state","已采纳");
  await delay("getEvidence");
  await el("triage-refs").locator("button").first().click();
  await page.waitForFunction(() => !!window.reply);
  await click("triage-next");
  await has("triage-evidence-status","已核对");
  await page.evaluate(() => window.reply());
  await has("triage-evidence-body","体重作为清除率");
  await click("triage-return");
  await delay("downloadTriage");
  await click("triage-xlsx");
  await page.waitForFunction(() => !!window.reply);
  assert.equal(await page.evaluate(() => PapercheckActivity.busy().exporting),true);
  await page.evaluate(() => { switchProject("two"); window.reply(); });
  await hidden("triage-dialog");
  assert.equal(await el("triage-list").textContent(),"");
  assert.equal(downloads.length,3);
  await el("project-select").selectOption("one");
  await open(report);
  await modal();
  await has("triage-state","已采纳");
  await delay("decideTriage");
  await choose("ignored");
  await page.waitForFunction(() => !!window.reply);
  assert.equal(await page.evaluate(() => PapercheckActivity.busy().submitting),true);
  assert.ok(await el("triage-xlsx").isDisabled());
  await click("triage-close");
  await click("btn-history-home");
  await row(report).locator(".trash-more").click();
  await click("trash-move");
  await click("trash-confirm");
  await row(report).waitFor({state:"hidden"});
  await page.evaluate(() => window.reply());
  assert.equal(await page.evaluate(() => state.currentTask),null);
  assert.equal(await el("triage-refs").textContent(),"");
  await click("btn-trash");
  await el("trash-list").locator(".trash-restore").click();
  await has("trash-status","已恢复");
  await click("trash-close");
  await page.reload();
  await open(report);
  await modal();
  await has("triage-state","已忽略");
  assert.ok(!requests.some(({path}) => /recheck|retry|upload|start|session/.test(path)));
  assert.deepEqual(errors,[]);
  console.log("PASS triage UI",home);
} catch (error) {
  await shot("failed");
  console.error(home,errors);
  throw error;
} finally { await browser.close(); }
