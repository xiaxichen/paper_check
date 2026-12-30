// node tests/inspection_ui.mjs [playwright-package] [chromium-executable]
// Production UI, isolated profile, only synthetic records. Unlisted requests fail the test.
import assert from "node:assert/strict";
import {existsSync,mkdtempSync,readdirSync,rmSync} from "node:fs";
import {createRequire} from "node:module";
import {homedir,tmpdir} from "node:os";
import {join} from "node:path";
import {fileURLToPath} from "node:url";

const cached = join(homedir(),".cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright");
const cache = join(homedir(),"Library/Caches/ms-playwright");
const shell = existsSync(cache) && readdirSync(cache).filter(n => n.startsWith("chromium_headless_shell-"))
  .map(n => join(cache,n,"chrome-headless-shell-mac-arm64/chrome-headless-shell")).find(existsSync);
const {chromium} = createRequire(import.meta.url)(process.argv[2] || (existsSync(cached) ? cached : "playwright"));
const root = fileURLToPath(new URL("../papercheck/frontend/",import.meta.url));
const origin = "https://inspection.test";
const ids = {projectId:"one", taskId:"current", documentVersion:"v2", resultId:"list-2"};
const task = {...ids,originalName:"合成统计报告.docx",format:"docx",status:"completed",createdAt:"2026-12-29T00:59:00Z"};
const legacy = {...task,taskId:"older",documentVersion:"v1",resultId:"list-1",originalName:"早期报告.docx"};
const multi = {...task,taskId:"parallel",documentVersion:"v3",resultId:"list-3",originalName:"合并报告.docx"};
const source = (i,excerpt) => ({locationId:"loc-"+i,positionText:"第 "+i+" 章 · 第 1 段",excerpt});
const issue = {id:"01",category:"计算错误",severity:"Error",reason:"分子与分母计算所得为 75%。",
  directions:["AI04"],ruleIds:["AI04-CALC-PCT"],originalIds:["AI04-P0001"],mergedCount:1,
  source:source(1,"合格率为 18/24（80%）。"),related:[source(2,"原文 <em data-sentinel>合格率</em> 75%。")]};
const candidate = {id:"candidate-1-1",category:"报告遗漏",decision:"pending",checkCode:"omission",
  reason:"设备检查方案未交代分组依据。",checkReason:"请核实方法部分的适用范围。",
  source:source(3,"按本月巡检记录分组。"),related:[]};
const reviewWindows = {
  AI04:{unitId:"AI04",startedAt:"2026-12-29T01:02:03Z",completedAt:"2026-12-29T01:02:05Z",attempt:1},
  semantic:{unitId:"semantic",startedAt:"2026-12-29T01:03:06Z",completedAt:"2026-12-29T01:03:09Z",attempt:1},
};
const summary = {planned:1,submittedBatches:1,returnedBatches:1,attempts:1,failedBatches:0,skippedBatches:0,
  returned:1,admitted:0,pending:1,rejected:0,exclusions:[],formalAI:0,formalLocal:1,formalJoint:0};

// Candidate IDs and page order disagree with call times. Only the two unambiguous,
// matching receipts should contribute; real chapter receipts predate the result ID.
function mergedResult(tier) {
  const attempt = (second,status = "completed") => {
    const start = Date.parse("2026-12-29T01:04:00Z") + second*1000;
    return {startedNs:start*1e6,finishedNs:(start+2000)*1e6,status};
  };
  const receipt = (n,fields) => ({projectId:multi.projectId,taskId:multi.taskId,documentVersion:multi.documentVersion,
    agentId:"semantic-"+String(n).padStart(5,"0"),start:n,end:n,status:"completed",attempts:[attempt(50)],
    input:"private-prompt",reason:"private-reason",unrecognized:"private-payload",...fields});
  const receipts = [
    receipt(7,{status:"failed"}), // report-level gap, deliberately out of array order
    receipt(1,{attempts:[attempt(1,"failed"),attempt(30)]}),
    receipt(2,{attempts:[attempt(10)],reused:true}),
    receipt(3,{projectId:"two",status:"partial",start:903,end:904}),
    receipt(4,{taskId:task.taskId}),receipt(5,{documentVersion:legacy.documentVersion}),
    receipt(6,{resultId:ids.resultId}),receipt(8),receipt(8),receipt(9),
    receipt(10,{status:"skipped",agentId:"text-00010",start:990,end:991})
  ];
  const originalIds = Array.from({length:8},(_,i) => "semantic-"+(i+1)+"-1");
  const merged = {...issue,directions:["semantic","AI04","AI14"],mergedCount:10,
    originalIds:[...originalIds,"AI04-P0001","AI14-001"],checkedScope:["本月设备统计表"]};
  return {...multi,reviewWindows:{...reviewWindows,AI14:reviewWindows.AI04},findings:[merged],
    header:{originalName:multi.originalName,tier,checkedScope:{chapterReview:{semantic:{receipts}}}}};
}
const calls = [], errors = [], conversations = [], citations = [];
let wrongFinding = false;
async function fixture(route) {
  const req = route.request(), {origin:host,pathname:path,searchParams:q} = new URL(req.url());
  assert.equal(host,origin);
  const reply = json => route.fulfill({json});
  if (path === "/api/chat/list" || path === "/api/chat/source") {
    assert.equal(req.method(),"POST");
    const body = req.postDataJSON(), t = [task,multi,legacy].find(row => row.taskId === body.taskId);
    const item = [issue,candidate].find(row => row.id === body.findingId);
    assert.ok(t && item);
    const owner = Object.fromEntries(Object.keys(ids).map(k=>[k,t[k]]));
    owner.findingId = item.id;
    if (path.endsWith("/list")) {
      assert.deepEqual(body,{...owner,modelConfigId:""});
      conversations.push(t.taskId+"/"+item.id);
      return reply({...owner,turns:[],plan:{ready:false,confirm:true,legacy:true,
        files:[t.originalName],reason:"请先在模型设置中选用已验证的模型。",reviewCalls:0,chatCalls:0,maxCalls:6}});
    }
    assert.deepEqual(body,{...owner,requestId:"",citationId:body.citationId});
    const row = [item.source,...item.related][body.citationId-1];
    assert.ok(row);
    citations.push(item.id+"/"+row.locationId);
    return reply({...body,...(wrongFinding ? {findingId:"02"} : {}),source:{
      found:true,fileName:t.originalName,file:0,position:row.positionText,locationId:row.locationId,
      excerpt:wrongFinding ? "另一条意见的原文" : row.excerpt,context:[]}});
  }
  if (path === "/api/triage/list") {
    assert.equal(req.method(),"POST");
    assert.deepEqual(req.postDataJSON(),ids);
    calls.push("triage");
    return reply({...ids,revision:0,items:[candidate],exclusions:[]});
  }
  assert.equal(req.method(),"GET",path);
  if (path === "/" || /^\/[\w-]+\.(css|js)$/.test(path))
    return route.fulfill({path:join(root,path === "/" ? "index.html" : path.slice(1))});
  if (path === "/api/health") return reply({version:"mock"});
  if (path === "/api/projects") return reply({projects:[{projectId:"one",name:"项目甲"},{projectId:"two",name:"项目乙"}]});
  if (path === "/api/model/profiles") return reply({profiles:[]});
  if (path === "/api/reviews/activity") return reply({active:[],unread:[],tourSeen:true});
  if (path === "/api/projects/one/history") return reply({history:[task,multi,legacy]});
  if (path === "/api/projects/two/history") return reply({history:[]});
  for (const t of [task,multi,legacy]) {
    if (path !== "/api/reviews/"+t.taskId+"/results/"+t.resultId) continue;
    assert.equal(q.get("projectId"),t.projectId);
    const tier = q.get("tier");
    calls.push(t.taskId+"-"+tier);
    if (t === multi) return reply(mergedResult(tier));
    return reply({...t,header:{originalName:t.originalName,tier,checkedScope:{}},findings:[issue],
      ...(t === task ? {reviewWindows,reviewSummary:summary} : {})});
  }
  assert.equal(path,"/api/reviews/current/evidence");
  for (const [key,value] of Object.entries(ids)) assert.equal(q.get(key),value);
  const item = [issue,candidate].find(f => f.id === q.get("findingId"));
  assert.ok(item);
  const loc = q.get("locationId");
  assert.ok([item.source,...item.related].some(r => r.locationId === loc));
  calls.push(item.id+"/"+loc);
  const located = r => ({...r,found:true,kind:"paragraph",displayText:r.positionText,detail:r});
  if (wrongFinding) return reply({...ids,findingId:"02",source:located(source(1,"另一条意见的原文")),related:[]});
  return reply({...ids,findingId:item.id,source:located(item.source),related:item.related.map(located)});
}

const home = mkdtempSync(join(tmpdir(),"papercheck-inspection-"));
const browser = await chromium.launch({executablePath:process.argv[3] || shell || undefined,headless:true,
  env:{HOME:home,TMPDIR:home,PATH:"/usr/bin:/bin"},downloadsPath:home,
  args:["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND","--no-proxy-server"]});
try {
  const context = await browser.newContext({offline:true,serviceWorkers:"block",timezoneId:"Asia/Shanghai",locale:"zh-CN",
    reducedMotion:"reduce",viewport:{width:1240,height:820}});
  await context.route("**/*",route => fixture(route).catch(err => {errors.push(err.stack);return route.abort();}));
  const page = await context.newPage();
  page.setDefaultTimeout(5000);
  page.on("pageerror",err => errors.push(err.stack));
  const el = id => page.locator("#"+id), click = id => el(id).click();
  const dialog = el("inspect-dialog"), content = el("inspect-content"), input = el("inspect-input");
  const inspect = page.locator("#findings-body .inspect-open");
  const command = name => dialog.locator('[data-inspect-command="'+name+'"][aria-pressed]');
  const active = async name => assert.equal(await command(name).getAttribute("aria-pressed"),"true",name);
  const submit = async text => { await input.fill(text); await input.press("Enter"); };
  const cleared = async () => {
    await dialog.waitFor({state:"hidden"});
    assert.equal(await content.textContent(),"");
    assert.equal(await input.inputValue(),"");
  };
  async function open(t) {
    await click("btn-history-home");
    await page.locator('.history-item[data-task="'+t.taskId+'"] > button').click();
    await el("results-file").filter({hasText:t.originalName}).waitFor();
    await inspect.click();
    await dialog.waitFor();
    assert.equal(await el("inspect-title").innerText(),"查证对话");
    await el("inspect-selection").filter({hasText:"查证模型待选用"}).waitFor();
    await active("chat");
    assert.ok((await el("inspect-origin").innerText()).includes(issue.reason));
    assert.ok((await el("inspect-origin").innerText()).includes(issue.source.excerpt));
  }

  await page.goto(origin);
  await open(task);
  await command("trace").click();
  await active("trace");
  assert.match(await content.innerText(),/09:02:03/);
  assert.doesNotMatch(await content.innerText(),/09:03:06/);
  // With no selected model, natural language remains a draft. Only explicit commands switch tabs.
  await submit("判断依据是什么？");
  await active("trace");
  assert.equal(await input.inputValue(),"判断依据是什么？");
  assert.match(await el("inspect-status").innerText(),/模型设置/);
  await command("why").click();
  await active("why");
  assert.ok((await content.innerText()).includes(issue.reason));
  await submit("/trace");
  await active("trace");
  await input.fill("/");
  const menu = el("inspect-commands");
  await menu.waitFor();
  assert.deepEqual((await menu.innerText()).match(/\/[a-z]+/g),["/trace","/evidence","/why","/scope"]);
  await input.press("Escape");
  await menu.waitFor({state:"hidden"});
  assert.ok(await dialog.isVisible());
  await click("inspect-menu"); await menu.waitFor();
  await input.press("ArrowUp");
  assert.match(await menu.locator('[aria-selected="true"]').innerText(),/\/scope/);
  await input.press("ArrowDown"); await input.press("ArrowDown"); await input.press("Enter");
  await active("evidence");
  assert.ok((await content.innerText()).includes(issue.related[0].excerpt));
  assert.equal(await dialog.locator("[data-sentinel]").count(),0);
  await submit("/scope"); await active("scope");
  const earlier = await el("inspect-status").innerText();
  await submit("/schedule");
  const message = (await el("inspect-status").innerText()).trim();
  assert.ok(message && message !== earlier);
  await active("scope");
  await submit("/原文");
  await active("scope");
  await submit("原文在哪一页？");
  await active("scope");
  await command("evidence").click();
  assert.equal(await input.inputValue(),"原文在哪一页？");
  await submit("哪些范围还没查？");
  await active("evidence");
  await command("scope").click();
  await active("scope");
  await input.fill("未发出的问题");
  await click("inspect-close"); await cleared();
  assert.ok(await inspect.evaluate(button => button === document.activeElement));
  await el("tier-select").selectOption("standard");
  await el("results-count").filter({hasText:"标准档 1 条"}).waitFor();
  await el("tier-select").selectOption("strict");
  await el("results-count").filter({hasText:"严格档 1 条"}).waitFor();
  await inspect.click();
  await command("evidence").click();
  await input.fill("回看时保留草稿");
  await dialog.locator('[data-inspect-source="0"]').click();
  await el("inspect-reader-body").filter({hasText:issue.source.excerpt}).waitFor();
  await click("inspect-reader-return");
  await active("evidence");
  assert.equal(await input.inputValue(),"回看时保留草稿");
  await click("inspect-close"); await cleared();
  await page.locator("#findings-body .col-source .loc-link").click();
  await el("evidence-body").filter({hasText:issue.source.excerpt}).waitFor();
  await click("btn-inspect-evidence"); await active("chat");
  await submit("/why"); await active("why");
  await page.keyboard.press("Escape"); await cleared();
  assert.ok(await el("evidence-panel").isVisible());
  await click("btn-inspect-evidence"); await submit("/evidence");
  await dialog.locator('[data-inspect-source="1"]').click();
  await el("inspect-reader-body").filter({hasText:issue.related[0].excerpt}).waitFor();
  assert.equal(await el("inspect-reader-body").locator("[data-sentinel]").count(),0);
  await click("inspect-reader-return");
  await click("inspect-close"); await cleared();
  await click("btn-evidence-close");
  await page.locator("#findings-body .col-related .loc-link").click();
  await page.locator('#evidence-body .is-related[aria-current="location"]').waitFor();
  await click("btn-evidence-close");
  wrongFinding = true;
  await inspect.click();
  await submit("/evidence");
  await dialog.locator('[data-inspect-source="0"]').click();
  await el("inspect-reader-body").filter({hasText:"暂时无法核对"}).waitFor();
  assert.doesNotMatch(await el("inspect-reader").innerText(),/另一条意见的原文/);
  await click("inspect-reader-close");
  await click("inspect-close"); await cleared();
  await page.locator("#findings-body .col-source .loc-link").click();
  await el("evidence-gap-note").filter({hasText:"已保存的摘录"}).waitFor();
  assert.ok((await el("evidence-body").innerText()).includes(issue.source.excerpt));
  assert.doesNotMatch(await el("evidence-body").innerText(),/另一条意见的原文/);
  await click("btn-evidence-close");
  wrongFinding = false;

  await click("triage-open");
  await el("triage-reason").filter({hasText:candidate.reason}).waitFor();
  await click("triage-inspect");
  await active("chat"); await submit("/trace");
  await active("trace");
  assert.match(await content.innerText(),/09:03:06/);
  assert.doesNotMatch(await content.innerText(),/09:02:03/);
  await submit("/why");
  assert.ok((await content.innerText()).includes(candidate.reason));
  await page.setViewportSize({width:375,height:560});
  for (const name of ["trace","scope","evidence"]) {
    await submit("/"+name); await active(name);
    assert.ok(await dialog.evaluate(d => [d,...d.querySelectorAll("#inspect-content")].every(
      e => e.scrollWidth <= e.clientWidth+1)),name+" overflow");
  }
  await dialog.locator('[data-inspect-source="0"]').click();
  await el("inspect-reader-body").filter({hasText:candidate.source.excerpt}).waitFor();
  await click("inspect-reader-return");
  await click("inspect-close"); await cleared();
  await page.locator("#triage-refs .triage-ref").first().click();
  await el("triage-evidence-status").filter({hasText:"已核对"}).waitFor();
  assert.ok((await el("triage-evidence-body").innerText()).includes(candidate.source.excerpt));
  await click("triage-return"); await click("triage-close");
  await page.setViewportSize({width:1240,height:820});
  await open(multi); await command("trace").click();
  const steps = await content.locator(".inspect-timeline li").allInnerTexts();
  assert.equal(steps.length,4);
  assert.match(steps[0],/AI04.*09:02:03/s);
  assert.match(steps[1],/第 2 批.*09:04:10.*复用/s);
  assert.match(steps[2],/第 1 批.*09:04:30.*尝试 2 次/s);
  assert.match(steps[3],/合并.*10 条/);
  assert.doesNotMatch(await content.innerText(),/private-|09:04:50|09:03:06|903/);
  await submit("/scope");
  assert.match(await content.innerText(),/本月设备统计表/);
  assert.match(await content.innerText(),/正文第 7 批/);
  assert.doesNotMatch(await content.innerText(),/private-|903|990/);
  await click("inspect-close");
  await open(legacy); await command("trace").click();
  await active("trace");
  assert.match(await content.innerText(),/未保存/);
  assert.doesNotMatch(await content.innerText(),/09:02:03|08:59:00|1970|Invalid Date/);
  await input.fill("项目甲的未发出问题");
  await page.evaluate(() => switchProject("two"));
  await cleared();
  assert.equal(await el("project-select").inputValue(),"two");
  assert.deepEqual(calls,["current-strict","current-standard","01/loc-1","01/loc-2","01/loc-1","triage","candidate-1-1/loc-3",
    "parallel-strict","older-strict"]);
  assert.deepEqual(conversations,["current/01","current/01","current/01","current/01","current/01",
    "current/candidate-1-1","parallel/01","older/01"]);
  assert.deepEqual(citations,["01/loc-1","01/loc-2","01/loc-1","candidate-1-1/loc-3"]);
  assert.deepEqual(errors,[]);
  console.log("PASS inspection UI",calls);
} catch (err) {
  console.error(errors);
  throw err;
} finally {
  await browser.close();
  rmSync(home,{recursive:true,force:true});
}
