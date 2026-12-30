// node tests/round_diff_ui.mjs [playwright-package] [chromium-executable]
// Local UI only. Every response is intercepted, with no service or provider.
import assert from "node:assert/strict";
import {existsSync,mkdtempSync,readFileSync,readdirSync} from "node:fs";
import {createRequire} from "node:module";
import {homedir,tmpdir} from "node:os";
import {join} from "node:path";
import {fileURLToPath} from "node:url";

const cached = join(homedir(),".cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright");
const {chromium} = createRequire(import.meta.url)(process.argv[2] || (existsSync(cached) ? cached : "playwright"));
const cache = join(homedir(),"Library/Caches/ms-playwright");
const executablePath = process.argv[3] || (existsSync(cache) && readdirSync(cache)
  .filter(x => x.startsWith("chromium_headless_shell-"))
  .map(x => join(cache,x,"chrome-headless-shell-mac-arm64/chrome-headless-shell")).find(existsSync)) || undefined;
const home = mkdtempSync(join(tmpdir(),"papercheck-diff-"));
const browser = await chromium.launch({headless:true,executablePath,downloadsPath:home,
  env:{HOME:home,TMPDIR:home,PATH:"/usr/bin:/bin"},
  args:["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND","--disable-notifications"]});
const origin = "https://rounds.test";
const root = fileURLToPath(new URL("../papercheck/frontend/",import.meta.url));
const errors = [], posts = [], history = [];
const report = "研究甲/统计报告.docx", table = "研究甲/入组统计.xlsx", other = "研究甲/总结报告.docx";
const states = ["新增","两轮均有","仅前轮列出","记录变化","本次未核实"];
function task(taskId,main,comparisonId,status = "completed") {
  const files = [main,...(main === report && status === "completed" ? [table] : [])].map(path => ({path,size:10}));
  history.push({taskId,projectId:"p1",format:"docx",originalName:main.split("/").at(-1),
    resultId:status === "failed" ? null : "r-"+taskId,documentVersion:"v-"+taskId,sourceSha256:"hash-"+taskId,
    modelIdentity:{model:"模拟模型",host:"local.test",remote:false},createdAt:"2026-01-01T10:00:03Z",
    status,comparisonId,materials:{main,files,kind:"files",groupId:comparisonId || taskId,
      index:1,count:comparisonId ? 2 : 1,fingerprint:"batch-"+taskId}});
}
task("a1",report,"one");
task("b1",other,"one");
task("z1","研究乙/统计报告.docx","different");
task("b2",other,"different");
task("b3",other,"two");
task("a2",report,"two");
task("a3",report,null,"partial");
task("a4",report,null,"failed");
const members = id => history.filter(t => (t.comparisonId === id || t.taskId === id))
  .sort((a,b) => Number(b.materials.main === report)-Number(a.materials.main === report));
function ref(task,value,where) {
  const {taskId,documentVersion,materials:{main}} = task;
  const path = where ? {materialPath:table,positionText:table+" · 入组!"+where} :
    {reportPath:main,positionText:main+"、第2段"};
  return {taskId,documentVersion,locationId:"loc-"+taskId+(where || ""),...path,excerpt:"入组 "+value+" 例"};
}
function diff({projectId,kind,beforeId,afterId}) {
  function meta(id) {
    const {documentVersion,resultId,createdAt,status,originalName} = members(id)[0];
    return {id,originalName,createdAt,status,documentVersion:kind === "report" ? documentVersion : id,
      resultId:kind === "report" ? resultId : "cmp-"+id};
  }
  function issue(id,value = 108,where = "B2") {
    const [a,b] = members(id);
    return {id:value === 118 ? undefined : "08",category:"入组人数",severity:"Error",ruleId:"MATERIAL-VALUE",
      reason:value === 118 ? "主稿与对照数值一致。" : "主稿和对照统计人数有差异。",
      source:ref(a,118),related:[b ? ref(b,value) : ref(a,value,where)]};
  }
  const before = meta(beforeId), after = meta(afterId), limited = after.status !== "completed";
  const items = (limited ? ["本次未核实"] : kind === "report" ? states : ["记录变化"]).map((state,i) => {
    const old = state === "新增" ? null : issue(beforeId);
    const current = state === "本次未核实" ? null : state === "仅前轮列出" ? null :
      state === "记录变化" ? issue(afterId,109,"B3") : issue(afterId);
    if (state === "本次未核实") delete old.related[0].locationId;
    return {id:"D0"+(i+1),state,reason:state === "记录变化" ? "原冲突仍在，数值或原始位置已变化。" :
      state === "仅前轮列出" ? "本轮没有相同记录。" : "核实状态 · "+state,before:old,after:current};
  });
  if (invalid === "bulk") {
    const entry = items.find(x => x.state === "新增");
    items.push(...Array.from({length:17},(_,i) => ({...entry,id:"E"+i,after:{...entry.after}})));
    entry.after.related = Array.from({length:22},(_,i) => ref(members(afterId)[0],108,"B"+(i+2)));
  }
  if (invalid === "empty") items.length = 0;
  const counts = Object.fromEntries(states.map(key => [key,items.filter(i => i.state === key).length]));
  const limitations = limited ? ["后轮未选入原有佐证 · "+table] : [];
  return {projectId,kind,beforeId,afterId,before,after,items,counts,limitations};
}
let invalid = "", page;
async function respond(route) {
  const req = route.request();
  const {origin:host,pathname:path,searchParams:q} = new URL(req.url());
  assert.equal(host,origin);
  const reply = json => route.fulfill({json});
  if (path === "/" || /^\/[\w-]+\.(css|js)$/.test(path)) {
    const name = path === "/" ? "index.html" : path.slice(1);
    return route.fulfill({body:readFileSync(join(root,name)),contentType:name.endsWith(".js") ?
      "text/javascript" : name.endsWith(".css") ? "text/css" : "text/html"});
  }
  if (path === "/api/projects") return reply({projects:[{projectId:"p1",name:"甲"},{projectId:"p2",name:"乙"}]});
  if (path === "/api/health") return reply({version:"mock"});
  if (path === "/api/reviews/activity") return reply({active:[],unread:[],tourSeen:true});
  if (path.endsWith("/history")) return reply({history:path.includes("/p1/") ?
    [...history,{...history[0],taskId:"foreign",projectId:"p2"}] : []});
  if (path.includes("/results/")) {
    const t = history.find(t => path.endsWith("/"+t.resultId));
    return reply({...t,header:{tier:q.get("tier"),checkedScope:{}},findingsCount:0,findings:[]});
  }
  if (path === "/api/comparisons/two") {
    const rows = members("two").map(({taskId,documentVersion,status,materials:{main}}) =>
      ({path:main,reportPath:main,taskId,documentVersion,status}));
    return reply({projectId:"p1",comparisonId:"two",resultId:"cmp-two",members:rows,status:"completed",
      findings:[],pending:[],agreements:[],limitations:[]});
  }
  assert.ok(["/api/round-diff","/api/round-diff/evidence"].includes(path),path);
  assert.equal(req.method(),"POST");
  const body = req.postDataJSON();
  posts.push(body);
  const data = diff(body);
  if (path.endsWith("/evidence")) {
    const entry = data.items.find(x => x.id === body.itemId)[body.side];
    const source = [entry.source,...entry.related][body.index];
    if (invalid === "evidence") return reply({...source,documentVersion:"v-z1",found:true,excerpt:"异稿原文"});
    return reply({...source,found:invalid !== "missing",reason:"无法定位，显示已存摘录。",
      displayText:source.positionText,reportPath:source.materialPath || source.reportPath});
  }
  if (invalid === "project") return reply({...data,projectId:"p2",limitations:["跨项目回执"]});
  if (invalid === "version") data.items[0].after.source = ref(members("z1")[0],"异稿意见");
  if (invalid === "unverified") data.items.find(x => x.state === "两轮均有").after = null;
  return reply(data);
}

try {
  const context = await browser.newContext({viewport:{width:1060,height:760},offline:true,serviceWorkers:"block",locale:"zh-CN"});
  page = await context.newPage();
  page.setDefaultTimeout(4700);
  page.on("pageerror",e => errors.push(e.message));
  await context.route("**/*",route => respond(route).catch(e => {errors.push(e.message); return route.abort();}));
  const id = key => page.locator("#round-diff-"+key);
  const click = key => id(key).click();
  const has = (key,text) => id(key).filter({hasText:text}).waitFor();
  const row = task => page.locator('.history-item[data-task="'+task+'"]');
  const byState = state => page.locator('#round-diff-filters [data-state="'+state+'"]');
  const card = state => page.locator('#round-diff-list article[data-state="'+state+'"]');
  const source = (state,side,index) => card(state).locator('.round-diff-ref[data-side="'+side+'"][data-index="'+index+'"]');
  const shot = name => process.env.PAPERCHECK_UI_SHOTS ? page.screenshot({path:join(home,name+".png")}) : undefined;
  const open = task => row(task).locator(".round-diff-link").click();
  // A pending transport may complete successfully after cancellation or a project change.
  const delay = (name = "roundDiff") => page.evaluate(name => {
    const original = Api[name];
    window.releaseReply = null;
    Api[name] = async (...args) => {
      Api[name] = original;
      const result = await original(...args);
      return new Promise(resolve => { window.releaseReply = () => resolve({...result,
        data:{...result.data,excerpt:"上一处原文",limitations:["上次回执"]}}); });
    };
  },name);
  await page.goto(origin);
  await page.click("#btn-history-home");
  await row("a2").waitFor();
  assert.equal(await row("foreign").count(),0);
  assert.equal(await row("z1").locator(".round-diff-link").count(),0);
  await open("a2");
  assert.equal(await id("before").inputValue(),"a1");
  assert.equal(await id("after").inputValue(),"a2");
  assert.equal(await id("after").locator("option").count(),4);
  assert.equal(posts.length,0);
  await click("run");
  await has("visible","5 / 5");
  assert.deepEqual(posts,[{projectId:"p1",kind:"report",beforeId:"a1",afterId:"a2"}]);
  for (const state of states) assert.equal(await byState(state).textContent(),state+" 1");
  await byState("记录变化").click();
  await has("list","原冲突仍在");
  await has("list","B3");
  await has("list","109");
  await id("search").fill("zzz");
  await has("visible","没有符合");
  await id("search").fill("B2");
  await byState("仅前轮列出").click();
  assert.equal(await id("list").locator("article").count(),1);
  await has("list","108");
  await has("list","118");
  await has("list","意见 08");
  await has("list","缺少可比记录");
  assert.equal(posts.length,1);
  await shot("resolved");
  for (const width of [900,690,540,390]) {
    await page.setViewportSize({width,height:710});
    assert.ok(await id("scroll").evaluate(e => e.scrollWidth <= e.clientWidth));
  }
  await shot("compact");
  await page.setViewportSize({width:1060,height:760});
  await delay("roundDiffEvidence");
  await source("仅前轮列出","before",0).click();
  await page.waitForFunction(() => !!window.releaseReply);
  await click("next");
  await has("fallback","已核对前轮");
  await page.evaluate(() => window.releaseReply());
  assert.doesNotMatch(await id("original").textContent(),/上一处原文/);
  await click("evidence-close");
  await source("仅前轮列出","before",1).click();
  await has("fallback","已核对前轮");
  await has("version","v-a1");
  await has("original","108");
  assert(await id("next").isDisabled());
  await click("evidence-close");
  await byState("两轮均有").click();
  await source("两轮均有","before",1).click();
  await has("fallback","已核对前轮");
  await click("next");
  await has("fallback","已核对后轮");
  await has("path",report);
  await click("next");
  await has("fallback","已核对后轮");
  await has("location","B2");
  await has("original","108");
  assert.deepEqual(posts.at(-1),{...posts[0],itemId:"D02",side:"after",index:1});
  await shot("source");
  invalid = "missing";
  await click("previous");
  await has("fallback","无法定位");
  invalid = "evidence";
  await click("previous");
  await has("fallback","已存摘录");
  assert.doesNotMatch(await id("evidence").textContent(),/异稿原文/);
  await page.keyboard.press("Escape");
  await id("evidence").waitFor({state:"hidden"});
  assert.ok(await id("dialog").isVisible());
  invalid = "";
  await id("after").selectOption("a4");
  assert.equal(await id("list").textContent(),"");
  await click("run");
  await has("limits",table);
  await has("visible","1 / 1");
  assert.equal((await id("limits").textContent()).split(table).length,2);
  assert.equal(await byState("仅前轮列出").textContent(),"仅前轮列出 0");
  await source("本次未核实","before",1).click();
  await has("fallback","旧记录");
  await has("original","108");
  await click("evidence-close");
  await id("before").selectOption("a3");
  await id("after").selectOption("a2");
  assert.equal(await id("before").inputValue(),"a1");
  for (invalid of ["project","version","unverified"]) {
    await click("run");
    await id("error").waitFor();
    assert.doesNotMatch(await id("dialog").textContent(),/跨项目回执|异稿意见/);
  }
  invalid = "bulk";
  await click("run");
  await has("visible","20 / 22");
  await click("more");
  await has("visible","22 / 22");
  const first = id("list").locator("article").first();
  await first.getByRole("button",{name:/查看更多出处/}).click();
  await first.locator(".round-diff-ref").last().click();
  await has("fallback","已核对后轮");
  await has("location","B23");
  await click("evidence-close");
  await byState("仅前轮列出").click();
  await has("visible","1 / 1");
  invalid = "empty";
  await click("run");
  await has("visible","两轮没有可列出的问题");
  for (const state of states) assert.equal(await byState(state).textContent(),state+" 0");
  invalid = "";
  await delay();
  await click("run");
  await page.waitForFunction(() => !!window.releaseReply);
  await id("after").selectOption("a3");
  await click("run");
  await has("visible","1 / 1");
  await page.evaluate(() => window.releaseReply());
  assert.doesNotMatch(await id("dialog").textContent(),/上次回执/);
  await click("close");
  await row("a2").locator(":scope > button").click();
  await page.locator("#results-round-diff").waitFor();
  assert.equal(await page.locator("#round-select").isDisabled(),true);
  await page.selectOption("#tier-select","standard");
  await page.waitForFunction(() => state.currentTier === "standard");
  await page.click("#results-round-diff");
  await click("run");
  await has("visible","5 / 5");
  await click("close");
  assert.equal(await page.locator("#tier-select").inputValue(),"standard");
  await page.click("#results-comparison");
  await page.click("#comparison-round-diff");
  assert.equal(await id("after").locator("option").count(),2);
  await click("run");
  await has("visible","1 / 1");
  assert.deepEqual(posts.at(-1),{projectId:"p1",kind:"comparison",beforeId:"one",afterId:"two"});
  await source("记录变化","after",1).click();
  await has("fallback","已核对后轮");
  await has("path",other);
  await has("version","v-b3");
  await click("evidence-close");
  await click("close");
  assert.ok(await page.locator("#comparison-dialog").isVisible());
  await page.click("#comparison-close");
  await page.click("#btn-history-home");
  await open("a1");
  await delay();
  await click("run");
  await page.waitForFunction(() => !!window.releaseReply);
  await page.evaluate(() => {switchProject("p2"); window.releaseReply();});
  await page.click("#btn-history-home");
  await page.locator("#history-source-note").filter({hasText:"共 0 条"}).waitFor();
  assert.equal(await id("dialog").isVisible(),false);
  assert.equal(await id("list").textContent(),"");
  assert.doesNotMatch(await id("dialog").textContent(),/上次回执|研究甲/);
  assert.deepEqual(errors,[]);
  if (process.env.PAPERCHECK_UI_SHOTS) console.log(home);
  console.log("PASS 单稿、同组互查、五态、双版出处、分页、空态、解析失败、旧版回退、窄屏、迟到回执、项目隔离及本机请求范围");
} catch (error) {
  console.error(errors,await page?.evaluate(() => [document.body.dataset.page,
    ...["message","round-diff-error","round-diff-visible","round-diff-fallback"].map(id => document.getElementById(id)?.textContent)]));
  throw error;
} finally { await browser.close(); }
