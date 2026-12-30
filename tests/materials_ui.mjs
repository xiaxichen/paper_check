// Offline UI regression. node tests/materials_ui.mjs [playwright-package] [chromium-executable]
// Everything except the actual web UI is an in-memory fixture. No project, API key or provider is used.
import {scopeReply} from "../tests/coverage_fixture.mjs";
import assert from "node:assert/strict";
import {existsSync,mkdirSync,mkdtempSync,readdirSync,writeFileSync} from "node:fs";
import {createRequire} from "node:module";
import {homedir,tmpdir} from "node:os";
import {join} from "node:path";
import {fileURLToPath} from "node:url";

const [playwright,executable] = process.argv.slice(2);
const cached = join(homedir(),".cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright");
const cache = join(homedir(),"Library/Caches/ms-playwright");
const installed = existsSync(cache) && readdirSync(cache).filter(name => name.startsWith("chromium_headless_shell-"))
  .map(name => join(cache,name,"chrome-headless-shell-mac-arm64/chrome-headless-shell")).find(existsSync);
const temp = mkdtempSync(join(tmpdir(),"papercheck-material-ui-"));
process.env.HOME = process.env.TMPDIR = temp;
const {chromium} = createRequire(import.meta.url)(playwright || (existsSync(cached) ? cached : "playwright"));
const root = fileURLToPath(new URL("../papercheck/frontend/",import.meta.url));
const origin = "https://papercheck.test";
const browser = await chromium.launch({
  headless:true,executablePath:executable || installed || undefined,downloadsPath:temp,
  env:{HOME:temp,TMPDIR:temp,PATH:"/usr/bin:/bin"},
  args:["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND","--disable-notifications",
    "--no-proxy-server","--use-mock-keychain","--password-store=basic"]
});
const context = await browser.newContext({offline:true,serviceWorkers:"block",locale:"zh-CN",
  viewport:{width:1230,height:800}});
const page = await context.newPage();
page.setDefaultTimeout(6500);
const errors = [], posts = [], previews = [], releases = [], receipts = new Map(), history = [];
const model = {modelConfigId:"session-" + "a".repeat(32),model:"示例图文模型",host:"demo.test",
  remote:true,configured:true,imageSupported:true};
const projects = [{projectId:"p1",name:"工作区甲",directory:""},{projectId:"p2",name:"工作区乙",directory:""}];
let releaseSlow, failSubmission = true, active = [];
const delayPreview = new Promise(resolve => {releaseSlow = resolve;});
const mockRows = ["甲/报告.pdf","乙/报告.docx","甲/附件.xlsx","乙/附件.xlsx","未定.pdf"]
  .map(path => ({path,size:4}));
function preview(kind,rows,source) {
  const previewId = "preview-" + (receipts.size + 1);
  const files = rows.map(({path,size}) => ({path,size,
    role:path.includes("报告") ? "report" : path.includes("未定") ? "uncertain" : "support",
    reason:source === "甲报告.pdf" ? "本机示例 <b>内容</b>" : path.includes("未定") ?
      "仅检测到少量文字。" : path.includes("报告") ? "正文包含研究目的、方法和结论。" : "工作簿包含统计数据表。",
    limited:path.includes("未定") ? ["请核对身份"] : []}));
  const reports = files.filter(f => f.role === "report").map(f => ({
    path:f.path,references:files.filter(r => r.role === "support" && r.path[0] === f.path[0])
      .map(r => ({path:r.path,reason:"报告引用了此附件"}))}));
  const data = {kind,previewId,files,reports,skipped:kind === "zip" ? [{path:"说明.txt",reason:"格式"}] : [],
    fingerprint:previewId.repeat(8)};
  previews.push({kind,source,rows,previewId});
  receipts.set(previewId,data);
  return data;
}
function accept(data) {
  const saved = receipts.get(data.previewId);
  assert.equal(data.fingerprint,saved.fingerprint);
  const tasks = data.plans.map((plan,i) => ({
    taskId:"task-" + i,documentVersion:"doc-" + i,originalName:plan.main.split("/").pop(),
    format:plan.main.split(".").pop(),projectId:data.projectId,requestId:data.requestId,
    modelConfigId:model.modelConfigId,modelIdentity:model,sequence:1,status:"queued",
    sourceSha256:"doc-hash-" + i,pdfVision:plan.pdfVision,modelCallLimit:plan.modelCallLimit,
    materials:{kind:saved.kind,groupId:"g1",index:i+1,count:data.plans.length,main:plan.main,
      files:[plan.main,...plan.references].map(path => ({path,size:saved.files.find(f => f.path === path).size,
        sha256:"test-" + path})),fingerprint:"file-set-" + i},
    createdAt:"2026-12-27T08:00:00Z"
  }));
  history.push(...tasks);
  return {tasks,groupId:"g1"};
}
const finding = {id:"W1",category:"前后矛盾",severity:"Warning",ruleId:"MATERIAL-VALUE",directions:["AI31"],
  reason:"核对来源",source:{locationId:"L1",positionText:"第 1 页",excerpt:"报告记录纳入人数为 110 例"},
  related:[{locationId:"mat-1",locator:"material",materialPath:"甲/附件.xlsx",materialPosition:"入组统计!B2",
    positionText:"甲/附件.xlsx · 入组统计!B2",excerpt:"研究编号=CL-101 | 纳入人数（例）=108"}]};
page.on("pageerror",error => errors.push(error.message));
await page.addInitScript(() => {
  window.nativeCalls = [];
  window.nextDir = "/示例/资料夹";
  window.webkit = {messageHandlers:{papercheckWorkspace:{postMessage:async message => {
    nativeCalls.push(message);
    if (message.action === "pick") {
      if (window.waitPick) return new Promise(resolve => {window.finishPick = resolve;});
      return window.nextDir ? {directory:window.nextDir} : {cancelled:true};
    }
    if (message.action === "use") return {available:!!message.directory && !message.directory.includes("失效")};
    return {opened:true};
  }}}};
});
await context.route("**/*",async route => {
  const req = route.request();
  const {origin:server,pathname:path,searchParams:q} = new URL(req.url());
  const reply = (json,status = 200) => route.fulfill({json,status});
  try {
    assert.equal(server,origin);
    if (path === "/" || /^\/[a-z-]+\.(css|js)$/.test(path))
      return route.fulfill({path:join(root,path === "/" ? "index.html" : path)});
    if (path === "/api/health") return reply({version:"test"});
    if (path === "/api/reviews/activity") return reply({active,unread:[],tourSeen:true});
    if (path === "/api/model/profiles") return reply({profiles:[model]});
    if (path === "/api/model/capability") return reply(model);
    if (path === "/api/projects" && req.method() === "GET") return reply({projects});
    if (path.endsWith("/history")) return reply({history:history.filter(t => path.split("/")[3] === t.projectId)});
    if (path === "/api/materials/preview") {
      assert.equal(req.headers()["content-type"],"application/octet-stream");
      const bytes = req.postDataBuffer();
      const n = bytes.readUInt32BE(0);
      const header = JSON.parse(bytes.subarray(4,4+n).toString("utf8"));
      assert.deepEqual(Object.keys(header).sort(),["files","kind"]);
      let offset = 4+n;
      for (const row of header.files) {
        assert.equal(row.path,row.path.normalize("NFC"));
        assert(!row.path.includes("\\"));
        assert.equal(bytes.subarray(offset,offset+row.size).toString("utf8"),"TEST");
        offset += row.size;
      }
      assert.equal(offset,bytes.length);
      const source = header.files[0].path;
      if (source === "损坏.zip") return reply({error:{message:"ZIP 无法解析"}},400);
      const data = preview(header.kind,header.kind === "zip" ? mockRows : header.files,source);
      if (source === "加密.doc") {
        data.files = data.reports = [];
        data.skipped.push({path:source,reason:"文件受密码保护，请另存为可读取的 DOCX 副本。"});
      } else {
        for (const row of data.files) if (/\.doc$/i.test(row.path)) {
          const report = data.reports.find(r => r.path === row.path);
          row.convertedFrom = {path:row.path,size:row.size};
          row.path += "（转换）.docx";
          row.size = 321;
          if (source === "回执异常.doc") row.convertedFrom.size++;
          if (report) report.path = row.path;
        }
      }
      if (source === "等待.zip") await delayPreview;
      return reply(data);
    }
    if (req.method() === "POST") {
      const data = req.postDataJSON();
      posts.push({path,data});
      if (path === "/api/projects") {
        const p = {...data,projectId:"new-" + projects.length};
        projects.push(p);
        return reply(p);
      }
      if (path.endsWith("/directory")) {
        const project = projects.find(p => p.projectId === path.split("/")[3]);
        project.directory = data.directory;
        return reply(project);
      }
      if (path.endsWith("/materials/preview")) {
        assert.deepEqual(data,{});
        return reply(preview("folder",mockRows,path));
      }
      if (path === "/api/model/session") return reply(model);
      if (path === "/api/materials/release") { releases.push(data.previewId); return reply({released:true}); }
      if (path === "/api/reviews/materials") {
        if (data.previewId === previews.find(p => p.source === "过期.zip")?.previewId)
          return reply({error:{message:"材料预览已过期，请重新导入。"}},409);
        if (failSubmission) { failSubmission = false; return reply({error:{message:"请重试"}},503); }
        return reply(accept(data),201);
      }
      if (["/api/reviews/scope","/api/reviews/authorize"].includes(path))
        return reply(scopeReply(history,data,path.split("/").at(-1)));
      if (path === "/api/reviews/start") {
        assert(history.every(t => t.fullReview));
        const task = history.find(t => t.taskId === data.taskId);
        active = history.slice(1);
        Object.assign(task,{status:"partial",sequence:9,resultId:"rs-1",coverage:{
          modelReview:{status:"completed",calls:2},materials:{checked:1,total:2,rows:5,pairs:1,modelExcerpts:3,
            files:[{path:"甲/附件.xlsx",rows:4,limited:false},{path:"乙/附件.xlsx",rows:1,limited:true}],
            limited:[{path:"乙/附件.xlsx",reason:"部分工作表受限"}]}}});
        return reply(task);
      }
    }
    const task = history.find(t => t.taskId === path.split("/")[3]);
    if (path.endsWith("/progress")) return reply(task);
    if (path.includes("/results/")) return reply({...task,findings:[finding],
      header:{tier:q.get("tier"),checkedScope:task.coverage,originalName:task.originalName}});
    if (path.endsWith("/evidence")) return reply({...task,source:{...finding.source,displayText:"第 1 页"},
      related:finding.related.map(r => ({kind:"material",detail:{materialPath:r.materialPath,
        materialPosition:r.materialPosition},displayText:r.positionText,found:true,
        excerpt:r.excerpt,reviewExcerpt:r.excerpt,locationId:r.locationId}))});
    throw new Error("意外请求 " + path);
  } catch (e) {
    errors.push(e.stack);
    return route.abort();
  }
});

const el = id => page.locator("#"+id);
const click = id => el(id).click();
const visible = id => el(id).waitFor();
const hidden = id => el(id).waitFor({state:"hidden"});
const has = (id,text) => el(id).filter({hasText:text}).waitFor();
const calls = path => posts.filter(p => p.path === path).map(p => p.data);
const blob = name => ({name,mimeType:"application/octet-stream",buffer:Buffer.from("TEST")});
const files = (...names) => el("file-input").setInputFiles(names.map(blob));
const zip = name => el("zip-input").setInputFiles(blob(name));
const screen = name => page.screenshot({path:join(temp,name + ".png")});
async function layout(width,height,shot) {
  await page.setViewportSize({width,height});
  const overflow = await page.evaluate(() => ["workspace","dropzone","file-drop","materials-panel","project-directory","sidebar"]
    .filter(id => {const node = document.getElementById(id); return node.clientWidth && node.scrollWidth > node.clientWidth + 1;}));
  assert.deepEqual(overflow,[],width + "px 横向溢出 " + overflow);
  if (shot) await screen(shot);
}
async function wait(test) {
  for (let i=0;i<120;i++) {
    if (test()) return;
    await new Promise(resolve => setTimeout(resolve,20));
  }
  assert.fail("未收到预期响应");
}

try {
  await page.goto(origin);
  await has("project-select","工作区甲");
  for (const [button,input,multiple] of [["btn-choose-file","file-input",true],
    ["btn-choose-zip","zip-input",false],["btn-choose-folder","folder-input",true]]) {
    const [picker] = await Promise.all([page.waitForEvent("filechooser"),el(button).press("Enter")]);
    assert.equal(await picker.element().getAttribute("id"),input);
    assert.equal(picker.isMultiple(),multiple);
  }
  assert(await el("folder-input").evaluate(node => node.webkitdirectory));
  await layout(1230,800,"home");
  await layout(850,620,"compact");
  await layout(520,650);
  await layout(1230,800);
  await click("btn-pick-directory");
  await has("project-hint","/示例/资料夹");
  assert.equal(previews.length,0,"绑定工作目录应等到用户点击导入");
  await click("btn-open-directory");
  assert(await page.evaluate(() => nativeCalls.some(c => c.action === "open")));
  await layout(740,500,"workspace-small");
  await layout(1230,800);
  await click("btn-import-directory");
  await visible("material-roles");
  assert.equal(previews.at(-1).source,"/api/projects/p1/materials/preview");
  await page.evaluate(() => {window.nextDir = "/示例/失效";});
  await click("btn-change-directory");
  await visible("directory-status");
  await has("material-expired","工作目录已变更");
  await hidden("btn-start-review");
  await click("btn-remove-file");
  await wait(() => releases.length === 1);
  assert(await el("btn-import-directory").isDisabled());
  await click("btn-clear-directory");
  await visible("btn-pick-directory");
  await page.evaluate(() => {window.waitPick = true;});
  await click("btn-pick-directory");
  await el("project-select").selectOption("p2");
  await page.evaluate(() => { window.waitPick = false; finishPick({directory:"/迟到/旧项目"}); });
  assert.equal(calls("/api/projects/p2/directory").length,0);
  await page.evaluate(() => { window.nextDir = "/新项目/资料"; });
  await click("btn-new-project");
  await el("new-project-name").fill("工作区丙");
  await click("btn-new-directory");
  assert.equal(await el("new-project-directory").inputValue(),"/新项目/资料");
  await el("new-project-form").locator("button[type=submit]").click();
  await has("project-hint","/新项目/资料");
  assert.deepEqual(calls("/api/projects/new-2/directory"),[{directory:"/新项目/资料"}]);
  await el("project-select").selectOption("p1");
  await hidden("directory-bound");
  console.log("PASS 项目工作目录、切换隔离、手动导入和键盘文件选择");

  await files("单稿.docx");
  await has("pending-name","单稿.docx");
  await has("btn-start-review","先配置模型");
  assert.equal(previews.length,1);
  await zip("损坏.zip");
  await has("message","ZIP 无法解析");
  await has("pending-name","单稿.docx");
  await zip("等待.zip");
  await visible("material-loading");
  await wait(() => previews.at(-1).source === "等待.zip");
  const old = previews.at(-1).previewId;
  await files("新稿.pdf");
  releaseSlow();
  await wait(() => releases.includes(old));
  await has("pending-name","新稿.pdf");
  await click("btn-remove-file");
  await files("报告.pdf","样本.zip");
  await has("message","一次导入一个 ZIP");
  await files("样本.xlsx");
  await has("message","XLSX 用作佐证");
  const count = previews.length;
  for (const [n,size,word] of [[3001,1,"3000"],[201,4,"200 份"],[2,201,"200 MiB"],[3,180,"500 MiB"]]) {
    await page.evaluate(({n,size}) => {
      const event = new Event("drop",{bubbles:true,cancelable:true});
      const files = Array.from({length:n},(_,i) => ({name:i+".pdf",size:size*1024*1024}));
      Object.defineProperty(event,"dataTransfer",{value:{files}});
      $("file-drop").dispatchEvent(event);
    },{n,size});
    await has("message",word);
  }
  assert.equal(previews.length,count);
  assert.ok((await el("file-input").getAttribute("accept")).split(",").includes(".doc"));
  await files("早期报告.DOC");
  await has("pending-name","早期报告.DOC（转换）.docx");
  await has("doc-conversion-note","原件保留");
  await has("pending-note","本机已暂存转换副本");
  await has("pending-format","DOCX");
  assert.equal(calls("/api/reviews/start").length,0);
  await layout(740,500,"legacy-doc");
  await layout(375,560,"legacy-narrow");
  await layout(1230,800);
  await files("加密.doc");
  await has("message","密码保护");
  await has("pending-name","早期报告.DOC（转换）.docx");
  await files("回执异常.doc");
  await has("message","不匹配");
  await has("pending-name","早期报告.DOC（转换）.docx");
  await click("btn-remove-file");
  await hidden("doc-conversion-note");
  await page.evaluate(() => {
    const dt = new DataTransfer();
    dt.items.add(new File(["TEST"],"拖放报告.doc",{type:"application/msword"}));
    $("file-drop").dispatchEvent(new DragEvent("drop",{dataTransfer:dt,bubbles:true,cancelable:true}));
  });
  await has("pending-name","拖放报告.doc（转换）.docx");
  await click("btn-remove-file");
  console.log("PASS DOC 选择、拖放、转换提示、密码保护、回执不符和原草稿保留");
  await files("甲报告.pdf","甲附件.xlsx","未定.docx","说明.txt",".DS_Store","~$临时.docx");
  await has("material-count","报告 1");
  assert.equal(previews.at(-1).kind,"files");
  assert.equal(previews.at(-1).rows.length,3);
  await has("material-skipped","已跳过 3 项");
  assert.equal(await el("material-roles").locator("b").count(),0);
  const role = path => el("material-roles").locator("label").filter({hasText:path}).locator("select");
  assert.equal(await role("甲附件.xlsx").locator("option[value=report]").count(),0);
  await role("甲报告.pdf").selectOption("support");
  await visible("material-warning");
  assert(await el("btn-material-match").isDisabled());
  await role("未定.docx").selectOption("report");
  await click("btn-material-match");
  await has("material-main","未定.docx");
  assert.equal(await el("material-main").locator("option").count(),1);
  await click("btn-material-back");
  await click("btn-remove-file");
  const dir = join(temp,"临时材料");
  mkdirSync(join(dir,"一层"),{recursive:true});
  writeFileSync(join(dir,"报告.docx"),"TEST");
  writeFileSync(join(dir,"一层/附件.xlsx"),"TEST");
  await el("folder-input").setInputFiles(dir);
  await has("material-roles","临时材料/一层/附件.xlsx");
  await click("btn-remove-file");
  await page.evaluate(() => {
    const file = name => ({name,isFile:true,file:ok => ok(new File(["TEST"],name))});
    const folder = (name,...batches) => ({name,isDirectory:true,createReader:() => ({
      readEntries:ok => ok(batches.shift() || [])})});
    const dir = folder("Cafe\u0301",[folder("甲",[file("报告.pdf")],[file("数据.xlsx")])],
      [folder("乙",[file("数据.xlsx"),file(".hidden")])],[file("说明.txt")]);
    const event = new Event("drop",{bubbles:true,cancelable:true});
    Object.defineProperty(event,"dataTransfer",{value:{items:[{kind:"file",webkitGetAsEntry:() => dir}]}});
    $("file-drop").dispatchEvent(event);
  });
  await has("material-roles","Café/乙/数据.xlsx");
  await has("material-skipped","已跳过 2 项");
  assert.deepEqual(previews.at(-1).rows.map(row => row.path),["Café/甲/报告.pdf","Café/甲/数据.xlsx","Café/乙/数据.xlsx"]);
  await click("btn-remove-file");
  console.log("PASS 单稿、预检清理、格式限制、手动改判、真实文件夹和多批拖放");

  await files("示例.zip");
  await has("material-count","报告 2");
  await has("material-count","佐证 2");
  await has("material-count","待确认 1");
  await layout(1230,800,"classify");
  await layout(850,630);
  await layout(520,660);
  await layout(1230,800);
  await click("btn-material-match");
  const checks = () => el("material-list").locator("input:checked").evaluateAll(nodes => nodes.map(n => n.value));
  assert.deepEqual(await checks(),[]);
  assert(await el("btn-material-reset").isHidden());
  await has("material-warning","未勾选佐证");
  await el("material-list").locator('input[value="甲/附件.xlsx"]').check();
  assert.deepEqual(await checks(),["甲/附件.xlsx"]);
  await click("material-all");
  assert.equal((await checks()).length,2);
  await click("btn-material-next");
  assert.deepEqual(await checks(),[]);
  assert(await el("btn-material-reset").isHidden());
  await el("material-list").locator('input[value="乙/附件.xlsx"]').check();
  assert.deepEqual(await checks(),["乙/附件.xlsx"]);
  await click("material-all");
  await el("material-list").locator('input[value="甲/附件.xlsx"]').uncheck();
  assert.deepEqual(await checks(),["乙/附件.xlsx"]);
  await el("material-overview").locator("summary").click();
  await has("material-overview","乙/报告.docx");
  assert.equal((await el("material-overview").innerText()).split("乙/附件.xlsx").length,3);
  await el("material-overview").locator("summary").click();
  const retained = previews.at(-1).previewId;
  await el("project-select").selectOption("p2");
  await visible("drop-empty");
  await el("project-select").selectOption("p1");
  assert(!releases.includes(retained));
  assert.equal(await el("material-main").inputValue(),"乙/报告.docx");
  await click("btn-material-prev");
  assert.equal((await checks()).length,2);
  await click("btn-start-review");
  await visible("settings-overlay");
  await click("btn-save-settings");
  await hidden("settings-overlay");
  await has("pending-note","demo.test");
  await has("pending-note","各页图像");
  await has("pending-note","按实际内容安排请求");
  await has("btn-start-review","开始审查 2 份");
  await layout(1230,800,"references");
  await layout(850,630,"references-small");
  await layout(740,500);
  await layout(520,660);
  await layout(1230,800);
  assert.deepEqual(posts.filter(p => p.path.startsWith("/api/reviews/")),[]);
  await click("btn-start-review");
  await has("message","请重试");
  await click("btn-start-review");
  await click("scope-confirm");
  await visible("results-panel");
  const jobs = calls("/api/reviews/materials");
  assert.equal(jobs.length,2);
  assert.deepEqual(jobs[0],jobs[1],"重试复用同一提交标识");
  assert.equal(jobs[0].previewId,retained);
  assert.equal(jobs[0].projectId,"p1");
  assert.equal(jobs[0].modelConfigId,model.modelConfigId);
  assert.deepEqual(jobs[0].plans,[
    {main:"甲/报告.pdf",references:["甲/附件.xlsx","乙/附件.xlsx"],pdfVision:true,modelCallLimit:"all"},
    {main:"乙/报告.docx",references:["乙/附件.xlsx"],pdfVision:false,modelCallLimit:"all"}
  ]);
  assert.deepEqual(calls("/api/reviews/start"),[{projectId:"p1",taskId:"task-0"}]);
  await has("results-materials","已核对 1 / 2 份");
  await click("result-notice-coverage");
  assert(await el("results-materials").evaluate(node => node.open));
  await has("results-materials","部分工作表受限");
  await has("results-materials","乙/报告.docx");
  await has("results-materials","甲/附件.xlsx · 读取 4 行");
  await has("results-materials","计划选用 3 条佐证摘录，逐行送审情况未知");
  await has("findings-body","跨文件核对 · 本机");
  assert(!(await el("findings-body").innerText()).includes("AI31"));
  await screen("results");
  await el("findings-body").locator(".col-related button").click();
  await has("evidence-body","甲/报告.pdf · 第 1 页");
  await has("evidence-body","甲/附件.xlsx · 入组统计!B2");
  await has("evidence-body","纳入人数（例）=108");
  await has("evidence-body","本轮佐证快照");
  await screen("evidence");
  await click("btn-evidence-close");
  await click("btn-history-home");
  await el("history-search").fill("乙/附件.xlsx");
  await has("history-source-note","2 条");
  await el("history-list").locator("[data-task='task-1'] button").filter({hasText:"查看状态"}).click();
  await has("status-materials","本组第 2 / 2 份报告");
  await click("btn-history-home");
  await el("history-search").fill("甲/附件.xlsx");
  await has("history-source-note","1 条");
  assert.equal(calls("/api/reviews/start").length,1);
  await click("btn-home");
  await zip("过期.zip");
  await visible("material-roles");
  await click("btn-material-match");
  await click("btn-start-review");
  await has("material-expired","已过期");
  await hidden("btn-start-review");
  await click("btn-remove-file");
  assert.equal(calls("/api/reviews/start").length,1);
  projects.length = 0;
  active = [];
  await page.reload();
  await visible("btn-pick-directory");
  await files("首次选稿.docx");
  await click("btn-pick-directory");
  await has("project-hint","/示例/资料夹");
  await has("pending-name","首次选稿.docx");
  assert.deepEqual(calls("/api/projects/new-0/directory"),[{directory:"/示例/资料夹"}]);
  assert.equal(calls("/api/reviews/start").length,1);
  assert.deepEqual(errors,[]);
  console.log("PASS 多份报告独立分配、草稿、范围确认、提交重试、证据与历史");
  console.log("截图目录",temp);
} catch (error) {
  console.error("页面错误",errors,"截图目录",temp);
  await screen("failure").catch(() => {});
  throw error;
} finally {
  await browser.close();
}
