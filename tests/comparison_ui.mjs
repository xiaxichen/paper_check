// node tests/comparison_ui.mjs [playwright-package] [chromium-executable]
// Only in-memory documents and intercepted requests. No backend, desktop app or provider.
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
const home = mkdtempSync(join(tmpdir(),"papercheck-comparison-"));
const browser = await chromium.launch({headless:true,executablePath,downloadsPath:home,
  env:{HOME:home,TMPDIR:home,PATH:"/usr/bin:/bin"},
  args:["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND","--disable-notifications"]});
const root = fileURLToPath(new URL("../papercheck/frontend/",import.meta.url));
const origin = "https://comparison.test";
const model = {modelConfigId:"session-" + "a".repeat(32),configured:true,model:"模拟模型",host:"local.test"};
const files = Array.from({length:11},(_,i) => ({path:"主稿" + (i+1) + ".docx",role:"report",size:1,
  studyIds:i === 10 ? [] : ["CL-101"]}));
files.push({path:"专属.xlsx",role:"support",size:1});
const reports = files.slice(0,-1).map(({path}) => ({path,references:[]}));
const errors = [], submissions = [], downloads = [];
let tasks = [], group, invalid = false, page;
function makeGroup(selected) {
  const members = selected.map(({taskId,documentVersion,originalName:path,status}) =>
    ({taskId,documentVersion,path,reportPath:path,status}));
  const ref = (index,text) => ({...members[index],locationId:"loc"+index,
    positionText:members[index].reportPath+"、第 2 段",excerpt:text});
  const item = (id,name,a,b) => ({id,category:name,reason:"CL-101 "+name,severity:"Error",checkedScope:[],
    source:ref(0,name+a+"例"),related:[ref(1,name+b+"例")]});
  return {projectId:"p1",comparisonId:"cmp-1",members,status:"completed",resultId:"cross-1",
    findings:[item("F01","入组",118,108),item("F02","完成",101,99)],agreements:[item("A01","随访",21,21)],
    pending:[item("P01","筛选",6,7)],limitations:[],archive:{status:"failed",message:"归档失败"}};
}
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
  if (path === "/api/health" || path === "/api/materials/release") return reply({version:"mock"});
  if (path === "/api/model/capability") return reply(model);
  if (path === "/api/reviews/activity") return reply({active:[],unread:[],tourSeen:true});
  if (path.endsWith("/history")) return reply({history:path.includes("/p1/") ? tasks : []});
  if (path === "/api/materials/preview") return reply({kind:"files",previewId:"preview",fingerprint:"fp",files,skipped:[],reports});
  const body = req.method() === "POST" ? req.postDataJSON() : {};
  if (path === "/api/reviews/materials") {
    submissions.push(body);
    tasks = body.plans.map(({main,references,modelCallLimit},index) => ({
      originalName:main,format:"docx",projectId:"p1",taskId:"task-"+index,documentVersion:"v"+index,
      status:"completed",resultId:"result-"+index,modelConfigId:body.modelConfigId,modelCallLimit,
      comparisonId:body.comparison?.members.includes(main) ? "cmp-1" : undefined,
      materials:{main,kind:"files",fingerprint:"fp",index:index+1,count:body.plans.length,groupId:"group",
        files:[main,...references].map(path => ({path,size:1}))}}));
    if (body.comparison) group = makeGroup(tasks.filter(t => t.comparisonId));
    return reply({groupId:"group",tasks});
  }
  if (path.includes("/results/")) {
    const task = tasks.find(t => path.endsWith("/"+t.resultId));
    return reply({...task,header:{tier:q.get("tier"),checkedScope:{}},findingsCount:0,findings:[]});
  }
  assert.ok(path.startsWith("/api/comparisons/cmp-1"),path);
  assert.equal(body.projectId || q.get("projectId"),"p1");
  if (path.endsWith("/evidence")) {
    assert.equal(q.get("resultId"),group.resultId);
    const item = group.findings.find(f => f.id === q.get("findingId"));
    const index = Number(q.get("index"));
    const ref = [item.source,...item.related][index];
    return reply({...ref,found:!index,displayText:ref.positionText,reason:"位置失效，显示存档摘录。"});
  }
  if (path.endsWith("/download")) {
    downloads.push(body);
    return route.fulfill({contentType:"application/octet-stream",body:Buffer.from("synthetic")});
  }
  if (path.endsWith("/archive")) {
    assert.equal(body.resultId,group.resultId);
    group.archive = {status:"saved",folder:"审查结果/互查"};
  }
  if (path.endsWith("/pause")) group.status = "interrupted";
  if (path.endsWith("/resume")) group = makeGroup(tasks.filter(t => t.comparisonId));
  if (invalid) return reply({...group,projectId:"p2",message:"异项目标记"});
  return reply(group);
}

try {
  const context = await browser.newContext({viewport:{width:1060,height:760},serviceWorkers:"block"});
  page = await context.newPage();
  await context.route("**/*",route => respond(route).catch(error => { errors.push(error.message); return route.abort(); }));
  page.setDefaultTimeout(5000);
  page.on("pageerror",e => errors.push(e.message));
  await page.addInitScript(id => sessionStorage.setItem("papercheck.profile",id),model.modelConfigId);
  const el = id => page.locator("#"+id);
  const click = id => el(id).click();
  const has = (id,text) => el(id).filter({hasText:text}).waitFor();
  const capture = name => process.env.PAPERCHECK_UI_SHOTS ?
    page.screenshot({path:join(home,name+".png")}) : undefined;
  const options = page.locator("#comparison-options input");
  const main = async () => {
    await page.goto(origin);
    await has("model-state-text","模拟模型");
    await el("file-input").setInputFiles(files.map(({path:name}) => ({name,mimeType:"application/octet-stream",buffer:Buffer.from("X")})));
    await click("btn-material-match");
    assert.equal(await el("comparison-enable").isChecked(),false);
  };
  await main();
  await click("btn-start-review");
  await el("results-panel").waitFor();
  assert.equal("comparison" in submissions[0],false);
  assert.equal(await el("results-comparison").isVisible(),false);
  await main();
  await click("btn-material-next");
  assert.equal(await el("material-main").inputValue(),"主稿2.docx");
  assert.equal(await el("material-all").isChecked(),false);
  await el("material-all").check();
  await click("btn-material-prev");
  await el("comparison-enable").check();
  assert.equal(await options.count(),11);
  assert.equal(await page.locator("#comparison-options :checked").count(),0);
  await has("comparison-options","请按相对路径核对互查范围");
  for (let i=0;i<11;i++) {
    await options.nth(i).check();
    assert.equal(await el("btn-start-review").isDisabled(),[0,10].includes(i));
    if (i === 1 || i === 9) await has("comparison-count",i === 1 ? "最多 1 对" : "最多 45 对");
  }
  await has("comparison-hint","分组");
  await click("comparison-disable");
  assert.equal(await el("btn-start-review").isEnabled(),true);
  await el("comparison-enable").check();
  await options.nth(0).check();
  await options.nth(1).check();
  await click("btn-material-back");
  const role = page.locator("#material-roles select").first();
  await role.selectOption("support");
  await role.selectOption("report");
  await click("btn-material-match");
  assert.equal(await options.first().isChecked(),false);
  await options.first().check();
  await has("material-warning","仍可参与主报告互查");
  await capture("members");
  await click("btn-start-review");
  await el("results-comparison").waitFor();
  const {plans,comparison} = submissions[1];
  assert.deepEqual(comparison,{mode:"ai",members:reports.slice(0,2).map(r => r.path)});
  assert.deepEqual(plans[1].references,["专属.xlsx"]);
  assert.equal(plans.some(p => p.references.some(r => plans.some(other => other.main === r))),false);
  await click("results-comparison");
  await has("comparison-status","已完成");
  const cards = page.locator("#comparison-list article");
  assert.equal(await cards.count(),2);
  assert.equal(await el("comparison-members").evaluate(e => e.open),false);
  assert.equal(await page.locator(".comparison-ref small").first().textContent(),"第 2 段 · 查看原文");
  await capture("overview");
  await el("comparison-search").fill("入组");
  assert.equal(await cards.count(),1);
  await capture("filtered");
  await page.locator(".comparison-ref").first().click();
  await has("comparison-original","118");
  await has("comparison-fallback","已核对");
  assert.equal(await el("comparison-location").textContent(),"第 2 段");
  assert.equal(await el("comparison-version").evaluate(e => e.open),false);
  await click("comparison-next");
  await has("comparison-original","108");
  await has("comparison-fallback","位置失效");
  await capture("evidence");
  await page.keyboard.press("Escape");
  await el("comparison-evidence").waitFor({state:"hidden"});
  assert.ok(await el("comparison-dialog").isVisible());
  await has("comparison-export-note","全部 2 条");
  for (const format of ["xlsx","docx"]) {
    const [download] = await Promise.all([page.waitForEvent("download"),click("comparison-"+format)]);
    assert.ok(download.suggestedFilename().endsWith("."+format));
    assert.deepEqual(downloads.at(-1),{projectId:"p1",resultId:group.resultId,format});
  }
  await click("comparison-retry");
  await has("comparison-archive","已归档");
  assert.equal(await cards.count(),1);
  await el("comparison-search").fill("");
  await page.locator('[data-list="agreements"]').click();
  await has("comparison-list","随访");
  await page.locator('[data-list="pending"]').click();
  await has("comparison-list","筛选");
  for (const width of [1060,540,390]) {
    await page.setViewportSize({width,height:680});
    assert.ok(await el("comparison-scroll").evaluate(e => e.scrollWidth <= e.clientWidth));
  }
  await page.setViewportSize({width:1060,height:760});
  await click("comparison-close");
  await click("btn-back-to-status");
  await click("status-comparison");
  await has("comparison-status","已完成");
  await click("comparison-close");
  await click("btn-history-home");
  const open = page.locator(".history-item .comparison-link");
  await open.first().waitFor();
  assert.equal(await open.count(),2);
  Object.assign(group,{resultId:"",status:"running",total:2,done:1});
  await open.first().click();
  await has("comparison-status","正在互查");
  await click("comparison-control");
  await has("comparison-status","已暂停");
  await click("comparison-control");
  await has("comparison-status","已完成");
  await click("comparison-close");
  invalid = true;
  await open.last().click();
  await el("comparison-error").waitFor();
  assert.doesNotMatch(await el("comparison-dialog").textContent(),/异项目标记/);
  invalid = false;
  await click("comparison-refresh");
  await has("comparison-status","已完成");
  await click("comparison-close");
  // Simulate a transport that ignores cancellation, then reopen the same group.
  await page.evaluate(() => {
    const original = Api.getComparison;
    Api.getComparison = async (...args) => {
      Api.getComparison = original;
      const result = await original(...args);
      return new Promise(resolve => { window.releaseReply = () => resolve({...result,data:{...result.data,message:"旧回执标记"}}); });
    };
  });
  await open.first().click();
  await page.waitForFunction(() => Boolean(window.releaseReply));
  await click("comparison-close");
  group.findings = [];
  await open.last().click();
  await has("comparison-export-note","全部 0 条");
  await page.evaluate(() => window.releaseReply());
  assert.doesNotMatch(await el("comparison-dialog").textContent(),/旧回执标记/);
  await click("comparison-close");
  Object.assign(group,{status:"unverified",agreements:[],pending:[],limitations:["仅有一份有效原文"]});
  await open.first().click();
  await has("comparison-status","本次未核实");
  await has("comparison-limits","仅有一份有效原文");
  await has("comparison-export-note","全部 0 条");
  await click("comparison-close");
  Object.assign(group,{status:"partial",archive:{status:"pending",message:"正在保存两份互查清单。"}});
  await open.last().click();
  await has("comparison-status","部分完成");
  await has("comparison-archive","正在保存");
  group.archive = {status:"saved",folder:"归档目录"};
  await has("comparison-archive","归档目录");
  await click("comparison-close");
  await el("project-select").selectOption("p2");
  await click("btn-history-home");
  await has("history-source-note","共 0 条");
  assert.equal(await open.count(),0);
  assert.equal(await el("comparison-list").textContent(),"");
  assert.deepEqual(errors,[]);
  if (process.env.PAPERCHECK_UI_SHOTS) console.log(home);
  console.log("PASS 旧请求、授权范围、角色撤销、双入口、筛选、双导出、证据、归档、暂停恢复、迟到回执和项目隔离");
} catch (error) {
  console.error(errors,await page?.evaluate(() => [document.body.dataset.page,
    ...["message","comparison-status","comparison-error"].map(id => document.getElementById(id)?.textContent)]));
  throw error;
} finally { await browser.close(); }
