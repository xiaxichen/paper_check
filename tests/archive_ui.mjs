// node tests/archive_ui.mjs [playwright-package] [chromium-executable]
// 全部桌面操作和接口由内存夹具模拟。浏览器离线，配置、截图和下载写入临时目录。
import {scopeReply} from "../tests/coverage_fixture.mjs";
import assert from "node:assert/strict";
import {existsSync,mkdirSync,mkdtempSync,readdirSync,writeFileSync} from "node:fs";
import {createRequire} from "node:module";
import {homedir,tmpdir} from "node:os";
import {join} from "node:path";
import {fileURLToPath} from "node:url";
import {setTimeout as delay} from "node:timers/promises";

const [playwright,executable] = process.argv.slice(2);
const cached = join(homedir(),".cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright");
const cache = join(homedir(),"Library/Caches/ms-playwright");
const shell = existsSync(cache) && readdirSync(cache).filter(n => n.startsWith("chromium_headless_shell-"))
  .map(n => join(cache,n,"chrome-headless-shell-mac-arm64/chrome-headless-shell")).find(existsSync);
const home = mkdtempSync(join(tmpdir(),"papercheck-archive-ui-"));
process.env.HOME = process.env.TMPDIR = home;
const {chromium} = createRequire(import.meta.url)(playwright || (existsSync(cached) ? cached : "playwright"));
const root = fileURLToPath(new URL("../papercheck/frontend/",import.meta.url));
const origin = "https://archive.test";
const browser = await chromium.launch({headless:true,executablePath:executable || shell || undefined,
  downloadsPath:home,env:{HOME:home,TMPDIR:home,PATH:"/usr/bin:/bin"},
  args:["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND","--disable-notifications",
    "--no-proxy-server","--use-mock-keychain","--password-store=basic"]});
const context = await browser.newContext({offline:true,serviceWorkers:"block",locale:"zh-CN",
  viewport:{width:1230,height:800},reducedMotion:"reduce"});
const page = await context.newPage();
page.setDefaultTimeout(6000);
const errors = [], calls = [], history = [], previews = new Map();
const model = {modelConfigId:"session-" + "a".repeat(32),model:"示例模型",host:"demo.test",remote:true,
  configured:true,imageSupported:true};
const projects = ["甲","乙","丙"].map((name,i) => ({projectId:"p"+(i+1),name,directory:i?"/模拟/"+name:"",
  archiveEnabled:!!i,materialCount:0,revision:0}));
const inventory = new Map(projects.map(p => [p.projectId,new Map()]));
const post = suffix => calls.filter(c => c.path.endsWith(suffix)).map(c => c.body);
const noReview = () => assert.deepEqual(calls.filter(c => c.path.startsWith("/api/reviews/")),[]);
const delayed = () => { let release; const done = new Promise(r => {release=r;}); return {release,done}; };
const slow = delayed(), commit = delayed(), retry = delayed();
const project = id => projects.find(p => p.projectId === id);
const row = (path,role) => ({path,role:role || (path.endsWith("xlsx") ? "support" : "report"),size:4});
const zip = [row("组一/主报告.pdf","uncertain"),row("组二/主报告.docx"),row("组一/佐证.xlsx"),row("说明.pdf")];
let serial = 0;
function preview(p,kind,files,extra={}) {
  const mains = files.filter(f => f.role==="report");
  const reports = mains.map(f => ({path:f.path, references:mains.length===1 ?
    files.filter(r=>r.role==="support" && r.path.endsWith(".xlsx")).map(r=>({path:r.path,reason:"单份报告的 Excel 候选"})) : []}));
  const previewId = "预览-"+(++serial);
  const result = {kind,previewId,files,reports,skipped:[],fingerprint:"指纹-"+serial,...extra};
  previews.set(previewId,{owner:p.projectId,...result});
  return result;
}
function current(p,archive) {
  const files = [...inventory.get(p.projectId).values()];
  const skipped = files.length===p.materialCount ? [] : [{path:"项目资料/原表.xlsx",reason:"文件内容已改变，需要重新导入。"}];
  return preview(p,"folder",files,{catalog:true,revision:p.revision,skipped,materialCount:p.materialCount,archive});
}
function store(p,source,included,roles={}) {
  assert.equal(source.owner,p.projectId);
  const table = inventory.get(p.projectId);
  const files = included.map(path => {
    const f = source.files.find(item => item.path===path);
    assert(f);
    const logical = source.catalog || source.kind==="folder" ? path :
      "项目资料/" + (source.kind==="zip"?"补交/":"") + path;
    if (!source.catalog && table.get(logical)?.archivedPath.includes(" (2).xlsx")) {
      return {path,size:4,archivedPath:logical,disposition:"reused",retainedLatest:true,sha256:"1".repeat(64)};
    }
    const disposition = source.catalog || source.kind==="folder" ? "existing" :
      table.has(logical) ? (path.includes("统计")?"versioned":"reused") : "copied";
    const archivedPath = disposition==="versioned" ? logical.replace(".xlsx"," (2).xlsx") : f.archivedPath || logical;
    if (!source.catalog) table.set(logical,{...f,path:logical,archivedPath,role:roles[path] || f.role});
    return {path,size:4,archivedPath,disposition,sha256:"1".repeat(64)};
  });
  if (!source.catalog) p.revision++;
  p.materialCount = table.size;
  const copied = files.filter(f => f.disposition==="copied").length;
  const versioned = files.filter(f => f.disposition==="versioned").length;
  return {files,copied,versioned,reused:files.length-copied-versioned};
}
function saved(id) {
  return {status:"saved",paths:["审查结果/"+id+"/严格档.docx","审查结果/"+id+"/严格档.xlsx"],message:""};
}
function accept(p,body,source) {
  const all = [...new Set(body.plans.flatMap(plan => [plan.main,...plan.references]))];
  const materials = store(p,source,all);
  const groupId = "组-"+serial;
  const tasks = body.plans.map((plan,i) => {
    const taskId = "t"+(history.length+i+1);
    const files = materials.files.filter(f => f.path===plan.main || plan.references.includes(f.path));
    return {taskId,projectId:p.projectId,documentVersion:"v"+taskId,originalName:plan.main.split("/").pop(),
      format:plan.main.split(".").pop(),modelConfigId:model.modelConfigId,modelIdentity:model,
      pdfVision:plan.pdfVision,modelCallLimit:plan.modelCallLimit,requestId:body.requestId,
      createdAt:"2026-12-27T08:00:00Z",status:"queued",sequence:1,
      materials:{kind:source.kind,groupId,index:i+1,count:body.plans.length,files,main:plan.main,fingerprint:"set-"+i},
      archive:{available:true,materials:{files},results:{status:"pending",paths:[],message:""}}};
  });
  history.push(...tasks);
  return {tasks,groupId,materialCount:p.materialCount,revision:p.revision};
}
page.on("pageerror",error => errors.push(error.stack));
await page.addInitScript(() => {
  window.bridgeCalls = [];
  window.chosenDirectory = "/模拟/甲";
  window.webkit = {messageHandlers:{papercheckWorkspace:{postMessage:async message => {
    bridgeCalls.push(message);
    if (message.action==="pick") return {directory:chosenDirectory};
    if (message.action==="use") return {available:Boolean(message.directory)};
    return {opened:true};
  }}}};
});
await context.route("**/*",async route => {
  const req = route.request();
  const {origin:server,pathname:path,searchParams:q} = new URL(req.url());
  const reply = (json,status=200) => route.fulfill({json,status});
  const fail = (message,status=409) => reply({error:{message}},status);
  try {
    assert.equal(server,origin);
    if (path==="/" || /^\/[a-z-]+\.(css|js)$/.test(path))
      return route.fulfill({path:join(root,path==="/"?"index.html":path)});
    const task = history.find(t => t.taskId===path.split("/")[3]);
    if (req.method()==="GET") {
      if (path==="/api/health") return reply({version:"1022"});
      if (path==="/api/reviews/activity") return reply({active:[],unread:[],tourSeen:true});
      if (path==="/api/model/profiles") return reply({profiles:[model]});
      if (path==="/api/model/capability") return reply(model);
      if (path==="/api/projects") return reply({projects});
      if (path.endsWith("/history")) return reply({history:history.filter(t => t.projectId===path.split("/")[3])});
      if (path.endsWith("/progress")) return reply(task);
      if (path.includes("/results/")) return reply({...task,findings:[],
        header:{tier:q.get("tier"),checkedScope:task.coverage,originalName:task.originalName,archive:task.archive}});
    }
    if (path==="/api/materials/preview") {
      const p = project(req.headers()["x-papercheck-project"]);
      const bytes = req.postDataBuffer();
      const header = JSON.parse(bytes.subarray(4,4+bytes.readUInt32BE(0)).toString());
      assert.deepEqual(Object.keys(header).sort(),["files","kind"]);
      const rows = header.kind==="zip" ? zip : header.files.map(({path}) => row(path,
        path==="初稿.pdf"?"uncertain":undefined));
      const data = preview(p,header.kind,rows);
      calls.push({path,body:{...header,previewId:data.previewId,projectId:p.projectId}});
      if (rows[0].path==="迟到.pdf") await slow.done;
      return reply(data);
    }
    assert.equal(req.method(),"POST");
    const body = req.postDataJSON();
    const p = project(body.projectId || path.split("/")[3]);
    calls.push({path,body});
    if (!path.endsWith("/directory")) assert(!JSON.stringify(body).includes("/模拟/"));
    if (path==="/api/model/session") return reply(model);
    if (path==="/api/materials/release") return reply({released:true});
    if (path.endsWith("/directory")) {
      if (p.directory && p.directory!==body.directory) {
        for (const t of history.filter(t => t.projectId===p.projectId)) t.archive.available=false;
        p.materialCount=p.revision=0;
        inventory.get(p.projectId).clear();
      }
      p.directory=body.directory;
      p.archiveEnabled=Boolean(body.directory);
      return reply(p);
    }
    if (path.endsWith("/materials/current")) {
      assert.deepEqual(body,{});
      return reply(current(p));
    }
    if (path.endsWith("/materials/preview")) {
      assert.deepEqual(body,{});
      return reply(preview(p,"folder",[row("原件/台账.xlsx")]));
    }
    if (path.endsWith("/materials/commit") || path==="/api/reviews/materials") {
      const source = previews.get(body.previewId);
      assert.equal(body.fingerprint,source.fingerprint);
      assert.equal(source.owner,p.projectId);
      if (source.files[0].path==="过期.docx") return fail("本批资料已过期，请重新选择。");
      if (path==="/api/reviews/materials") return reply(accept(p,body,source),201);
      assert(!source.catalog);
      if (post("/commit").length===1) await commit.done;
      const archive = store(p,source,body.included,body.roles);
      if (source.files[0].path==="延迟.xlsx") return fail("本批材料已归档。暂时无法合并预览，请打开「已提交材料」重试。");
      return reply(current(p,archive));
    }
    if (["/api/reviews/scope","/api/reviews/authorize"].includes(path))
      return reply(scopeReply(history,body,path.split("/").at(-1)));
    if (path==="/api/reviews/start") {
      const first = history.find(t => t.taskId===body.taskId);
      for (const t of history.filter(t => t.materials.groupId===first.materials.groupId)) {
        Object.assign(t,{status:"completed",resultId:"r"+t.taskId,sequence:7,coverage:{modelReview:{status:"completed",calls:2}}});
        t.archive.results = t.projectId==="p1" ?
          {status:"failed",message:"工作目录暂时无法写入。",paths:[]} : saved(t.taskId);
      }
      return reply(first);
    }
    if (path.endsWith("/archive")) {
      assert.deepEqual(body,{projectId:task.projectId,resultId:task.resultId});
      if (post("/archive").length===1) return fail("磁盘空间不足。",507);
      if (task.taskId==="t2") await retry.done;
      task.archive.results=saved(task.taskId);
      return reply({archive:task.archive});
    }
    if (path.endsWith("/download")) return route.fulfill({body:Buffer.from("fixture")});
    throw new Error("意外请求 " + path);
  } catch (err) {
    errors.push(err.stack);
    return route.abort();
  }
});

const el = id => page.locator("#"+id);
const click = id => el(id).click();
const has = (id,text) => el(id).filter({hasText:text}).waitFor();
const hidden = id => el(id).waitFor({state:"hidden"});
const files = (...names) => el("file-input").setInputFiles(names.map(name => ({
  name,mimeType:"application/octet-stream",buffer:Buffer.from("TEST")})));
const setProject = id => el("project-select").selectOption(id);
const screen = name => page.screenshot({path:join(home,name+".png")});
const reveals = () => page.evaluate(() => bridgeCalls.filter(c => c.action==="reveal"));
async function until(condition) {
  for (let i=0;i<120;i++) { if (condition()) return; await delay(20); }
  assert.fail("等待模拟请求超时");
}
async function layout(name) {
  for (const [width,height] of [[850,630],[740,500],[520,660],[1230,800]]) {
    await page.setViewportSize({width,height});
    const overflow = await page.evaluate(() => ["workspace","dropzone","file-drop","materials-panel","project-directory",
      "sidebar","results-panel","results-archive","archive-receipt","archive-submission","history-list"].filter(id => {
      const node=document.getElementById(id);
      return node.clientWidth && node.scrollWidth>node.clientWidth+1;
    }));
    assert.deepEqual(overflow,[],name+" / "+width+"px 横向溢出 "+overflow);
    if (width===850 || width===1230) await screen(name+"-"+width);
  }
}

try {
  await page.goto(origin);
  await has("project-select","甲");
  await files("初稿.pdf");
  assert.equal(post("/preview").length,0);
  await click("btn-pick-directory");
  await has("archive-policy","提交时保留原件");
  await has("pending-size","本机预览");
  await has("btn-commit-materials","提交材料");
  await hidden("materials-panel");
  assert.equal(post("/commit").length,0);
  await click("btn-remove-file");
  const rootFolder=join(home,"甲");
  for (const path of ["原稿","审查结果","项目资料/小组",".papercheck"]) {
    mkdirSync(join(rootFolder,path),{recursive:true});
    writeFileSync(join(rootFolder,path,"测试.docx"),"TEST");
  }
  await el("folder-input").setInputFiles(rootFolder);
  await has("material-skipped","已跳过 2 项");
  assert.deepEqual(post("/preview").at(-1).files.map(f=>f.path).sort(),["甲/原稿/测试.docx","甲/项目资料/小组/测试.docx"]);
  await click("btn-remove-file");
  await page.evaluate(() => {
    const files = [{name:"资料.pdf",isFile:true,file:ok=>ok(new File(["TEST"],"资料.pdf"))},
      ...["审查结果",".papercheck"].map(name=>({name,isDirectory:true,createReader(){throw Error("读取了保留目录");}}))];
    const dir = {name:"甲",isDirectory:true,createReader:()=>({readEntries:ok=>ok(files.splice(0))})};
    const event = new Event("drop",{bubbles:true,cancelable:true});
    Object.defineProperty(event,"dataTransfer",{value:{items:[{kind:"file",webkitGetAsEntry:()=>dir}]}});
    $("file-drop").dispatchEvent(event);
  });
  await has("material-skipped","已跳过 2 项");
  assert.deepEqual(post("/preview").at(-1).files.map(f=>f.path),["甲/资料.pdf"]);
  await click("btn-remove-file");
  assert.equal(post("/commit").length,0);
  console.log("PASS 选择和拖入整项目文件夹时，跳过隐藏索引与审查结果");
  await files("统计.xlsx");
  await has("material-warning","佐证可单独提交");
  await hidden("btn-start-review");
  await layout("先交附件");
  await click("btn-commit-materials");
  await until(() => post("/commit").length===1);
  assert(await el("project-select").isDisabled());
  assert(await el("btn-configure-model").isDisabled());
  commit.release();
  await has("btn-current-materials","1 份");
  await has("archive-paths","已归档 1 份");
  await has("archive-receipt","移除本次选择不会删除已归档文件");
  await hidden("btn-commit-materials");
  await click("btn-remove-file");
  await has("import-heading","已提交 1 份材料");
  await click("btn-view-materials");
  await has("material-roles","项目资料/统计.xlsx");
  assert.equal(post("/commit").length,1);
  noReview();
  assert.equal(post("/session").length,0);
  console.log("PASS 设置目录、单稿预览、单独提交 XLSX、移除再取回、提交期间防重入");

  const [picker] = await Promise.all([page.waitForEvent("filechooser"),click("btn-append-zip")]);
  await picker.setFiles({name:"补交.zip",mimeType:"application/zip",buffer:Buffer.from("TEST")});
  await has("archive-batch-note","已提交 1 份");
  await hidden("btn-material-match");
  await hidden("btn-start-review");
  const role = text => el("material-roles").locator("label").filter({hasText:text}).locator("select");
  await role("组一/主报告.pdf").selectOption("report");
  await role("说明.pdf").selectOption("ignore");
  await has("btn-commit-materials","提交本批 · 3 份");
  await layout("补交核对");
  await click("btn-commit-materials");
  await has("btn-current-materials","4 份");
  assert.deepEqual(post("/commit")[1].roles,{"组一/主报告.pdf":"report"});
  assert.deepEqual(post("/commit")[1].included,zip.slice(0,3).map(r => r.path));
  await has("material-roles","项目资料/补交/组一/主报告.pdf");
  await has("material-count","报告 2");
  await files("统计.xlsx");
  await has("btn-commit-materials","提交本批");
  await click("btn-commit-materials");
  await has("archive-paths","新版 1 份");
  await el("archive-paths").locator("summary").click();
  await has("archive-paths","项目资料/统计 (2).xlsx");
  await has("material-roles","本版位置");
  await files("统计.xlsx");
  await has("btn-commit-materials","提交本批");
  await click("btn-commit-materials");
  await has("archive-history-note","1 份历史材料已归档，当前仍使用较新的版本");
  await has("material-roles","项目资料/统计 (2).xlsx");
  await click("btn-import-directory");
  await has("material-roles","原件/台账.xlsx");
  await click("btn-commit-materials");
  await has("archive-paths","复用 1 份");
  await has("archive-paths","原位置 · 原件/台账.xlsx");
  await has("btn-current-materials","5 份");
  await layout("已提交材料");
  noReview();
  await click("btn-material-match");
  const shared = () => page.getByLabel("项目资料/统计.xlsx 作为本份报告的佐证",{exact:true});
  assert.equal(await el("material-list").locator("input:checked").count(),0);
  await shared().check();
  await click("btn-material-next");
  assert.equal(await el("material-list").locator("input:checked").count(),0);
  await shared().check();
  assert.equal(await el("material-list").locator("input:checked").count(),1);
  await setProject("p2");
  await hidden("archive-receipt");
  await setProject("p1");
  await has("material-count","第 2 / 2 份");
  await click("btn-start-review");
  await click("btn-save-settings");
  await has("btn-start-review","开始审查 2 份");
  noReview();
  await layout("逐份确认");
  await click("btn-start-review");
  await click("scope-confirm");
  await has("results-archive","结果归档失败");
  const plans = post("/reviews/materials")[0].plans;
  assert.deepEqual(plans.map(p => p.references),[["项目资料/统计.xlsx"],["项目资料/统计.xlsx"]]);
  assert.deepEqual(plans.map(p => p.modelCallLimit),["all","all"]);
  assert.equal(post("/commit").length,5);
  console.log("PASS 多次补交、忽略过滤、改判、新版与原位置、两份报告共用佐证、项目草稿隔离");

  const result = el("results-archive");
  const retryResult = result.getByRole("button",{name:"重试归档"});
  await layout("失败可恢复");
  await retryResult.click();
  await has("message","磁盘空间不足");
  await retryResult.click();
  await has("results-archive","已保存到");
  await hidden("message");
  await result.locator("summary").click();
  await has("results-archive","审查结果/t1/严格档.xlsx");
  await has("results-archive","项目资料/统计 (2).xlsx");
  await result.getByRole("button",{name:"在 Finder 显示"}).click();
  assert.deepEqual(await reveals(),[{action:"reveal",path:"审查结果/t1/严格档.docx"}]);
  await layout("归档结果");
  await el("tier-select").selectOption("standard");
  await has("results-count","标准档");
  await has("results-archive","严格档");
  await click("btn-export-excel");
  await click("btn-export-confirm");
  await hidden("export-panel");
  assert.equal(post("/download")[0].tier,"standard");
  await el("tier-select").selectOption("strict");
  await has("results-archive","已保存到");
  await click("btn-history-home");
  await has("history-list","严格档 Word、Excel 已归档");
  await el("history-search").fill("统计 (2)");
  await has("history-source-note","2 条");
  await layout("归档历史");
  await el("history-list").getByRole("button",{name:"重试归档"}).click();
  await until(() => post("/archive").length===3);
  await setProject("p2");
  retry.release();
  await has("btn-current-materials","0 份");
  assert.equal(post("/start").length,1);
  assert.equal(post("/reviews/materials").length,1);
  await hidden("results-archive");
  console.log("PASS 结果与历史重试、相对路径定位、切档缓存、手动导出、跨项目迟到回执");

  await files("初稿.pdf");
  await has("pending-note","开始审查时将同时提交本稿");
  await has("pending-note","各页图像");
  await hidden("materials-panel");
  await layout("单稿");
  await click("btn-start-review");
  await click("scope-confirm");
  await has("results-archive","已保存到");
  await has("btn-current-materials","1 份");
  assert.deepEqual(post("/reviews/materials")[1].plans,[{main:"初稿.pdf",references:[],pdfVision:true,modelCallLimit:"all"}]);
  assert.equal(post("/commit").length,5);
  await setProject("p3");
  await files("过期.docx");
  await has("pending-note","按实际内容安排请求");
  await click("btn-commit-materials");
  await has("material-expired","已过期");
  await hidden("btn-start-review");
  await hidden("btn-commit-materials");
  await files("保留.docx");
  await has("pending-name","保留.docx");
  await files("迟到.pdf");
  await until(() => post("/preview").at(-1).files[0].path==="迟到.pdf");
  const stale = post("/preview").at(-1).previewId;
  await click("btn-cancel-import");
  slow.release();
  await until(() => post("/release").some(r => r.previewId===stale));
  await has("pending-name","保留.docx");
  await page.evaluate(() => {window.chosenDirectory="/模拟/替换";});
  await click("btn-change-directory");
  await has("material-expired","工作目录已变更");
  await hidden("btn-start-review");
  await hidden("btn-commit-materials");
  await files("先交.docx");
  await has("btn-commit-materials","提交材料");
  await click("btn-commit-materials");
  await has("btn-current-materials","1 份");
  await has("pending-name","项目资料/先交.docx");
  await hidden("materials-panel");
  await has("pending-note","按实际内容安排请求");
  await layout("提交单稿");
  const [next] = await Promise.all([page.waitForEvent("filechooser"),click("btn-replace-file")]);
  await next.setFiles({name:"原表.xlsx",mimeType:"application/octet-stream",buffer:Buffer.from("TEST")});
  await has("archive-batch-note","已提交 1 份");
  await click("btn-commit-materials");
  await has("btn-current-materials","2 份");
  await has("material-roles","项目资料/先交.docx");
  await has("material-roles","项目资料/原表.xlsx");
  await files("延迟.xlsx");
  await has("archive-batch-note","已提交 2 份");
  await click("btn-commit-materials");
  await has("material-expired","本批材料已归档");
  await has("btn-current-materials","3 份");
  await hidden("btn-commit-materials");
  inventory.get("p3").delete("项目资料/原表.xlsx");
  await click("btn-current-materials");
  await has("pending-size","已提交 3 份 · 可用 2 份");
  await has("material-skipped","文件内容已改变");
  await has("material-roles","项目资料/延迟.xlsx");
  assert.equal(post("/start").length,2);
  await page.evaluate(() => {window.chosenDirectory="/模拟/甲切换";});
  await setProject("p1");
  await click("btn-history-home");
  await has("history-list","已归档");
  await click("btn-change-directory");
  await has("project-hint","/模拟/甲切换");
  await el("history-list").getByRole("button",{name:"在 Finder 显示"}).first().waitFor({state:"hidden"});
  assert.equal((await reveals()).length,1);
  assert.equal(post("/upload").length,0);
  assert.deepEqual(errors,[]);
  console.log("PASS 单稿快捷提交、预览过期、取消、目录更换和旧记录隔离");
  console.log("截图目录",home);
} catch (err) {
  console.error("页面错误",errors,"截图目录",home);
  await screen("failure").catch(()=>{});
  throw err;
} finally {
  await browser.close();
}
