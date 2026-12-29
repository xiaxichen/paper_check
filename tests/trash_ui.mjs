// node tests/trash_ui.mjs [playwright-package] [chromium-executable]
// 工作目录、项目、清单和删除操作全部由内存夹具提供。浏览器离线，截图只写入临时 HOME。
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
const home = mkdtempSync(join(tmpdir(),"papercheck-trash-ui-"));
process.env.HOME = process.env.TMPDIR = home;
const {chromium} = createRequire(import.meta.url)(process.argv[2] || (existsSync(cached) ? cached : "playwright"));
const root = fileURLToPath(new URL("../papercheck/frontend/",import.meta.url));
const origin = "https://trash.test";
const browser = await chromium.launch({headless:true,executablePath:process.argv[3] || shell || undefined,
  downloadsPath:home,env:{HOME:home,TMPDIR:home,PATH:"/usr/bin:/bin"},
  args:["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND","--disable-notifications",
    "--no-proxy-server","--use-mock-keychain","--password-store=basic"]});
const context = await browser.newContext({offline:true,serviceWorkers:"block",locale:"zh-CN",
  viewport:{width:1220,height:815},reducedMotion:"reduce"});
const page = await context.newPage();
page.setDefaultTimeout(5500);
const errors = [], requests = [], trash = new Map(), released = [];
const createdAt = "2026-12-27T01:02:03Z";
const projects = [{projectId:"p1",name:"项目甲",directory:"/模拟/项目甲",archiveEnabled:true,
  materialCount:2,revision:1,createdAt},{projectId:"p2",name:"项目乙",createdAt}];
const files = [{path:"项目资料/单稿.docx",size:11,role:"report"},
  {path:"项目资料/佐证.xlsx",archivedPath:"项目资料/佐证 (2).xlsx",size:6,role:"support"}];
const report = "主稿.docx", partner = "互查成员.docx";
function task(taskId,originalName,status = "completed",comparisonId) {
  return {taskId,originalName,format:"docx",status,comparisonId,documentVersion:"v-"+taskId,
    resultId:["completed","partial"].includes(status) ? "result-"+taskId : null,
    sourceSha256:"hash-"+originalName,projectId:"p1",createdAt,sequence:1,
    materials:{kind:"folder",main:originalName,files:[{path:originalName,size:11}],fingerprint:"fp-"+originalName,
      count:comparisonId ? 2 : 1,index:originalName === partner ? 2 : 1,groupId:comparisonId || taskId}};
}
const rows = [task("queued","批次未启动.docx","queued"),task("failed","批次失败.docx","failed"),
  task("paused","批次暂停.docx","interrupted"),task("partial","其他部分完成.docx","partial"),
  task("old",report),task("current",report,"completed","group"),task("partner",partner,"completed","group"),
  task("active","批次正在审查.docx","reviewing")];
const visible = list => list.filter(item => !item.deleted);
const one = id => rows.find(item => item.taskId === id);
const current = task => task.comparisonId && visible(rows).filter(r => r.comparisonId === task.comparisonId).length < 2 ?
  {...task,comparisonId:undefined,comparisonUnavailable:true} : task;
let serial = 0, fault = "", previewId = "", releaseMove;
const holdMove = new Promise(resolve => {releaseMove = resolve;});
const moves = () => requests.filter(({path}) => path === "/api/trash/move");
function store(kind,item,projectId) {
  assert(!item.deleted);
  item.deleted = true;
  const id = "deleted-" + (++serial);
  const entry = {id,kind,projectId,name:item.name || item.path || item.originalName,
    deletedAt:createdAt,description:"离线记录",restorable:true};
  trash.set(id,{entry,item});
  return entry;
}
function updateCount() {
  projects[0].revision++;
  projects[0].materialCount = visible(files).length;
}
page.on("pageerror",err => errors.push(err.stack));
await page.addInitScript(() => {
  window.webkit = {messageHandlers:{papercheckWorkspace:{postMessage:async m => {
    if (m.action === "use") return {available:Boolean(m.directory)};
    throw Error("意外工作目录操作");
  }}}};
});
await context.route("**/*",async route => {
  const request = route.request(), {origin:host,pathname:path,searchParams:q} = new URL(request.url());
  const reply = (json,status=200) => route.fulfill({json,status});
  try {
    assert.equal(host,origin);
    if (path === "/" || /^\/[\w-]+\.(css|js)$/.test(path))
      return route.fulfill({path:join(root,path === "/" ? "index.html" : path)});
    if (path === "/api/health") return reply({version:"1025"});
    if (path === "/api/projects") return reply({projects:visible(projects),
      trashedProjectCount:[...trash.values()].filter(t => t.entry.kind === "project").length});
    if (path === "/api/reviews/activity") return reply({active:[],tourSeen:true,
      unread:one("partner").deleted || projects[0].deleted ? [] :
        [{...one("partner"),claimed:true,eventId:"notice-"+"a".repeat(32)}]});
    if (path.endsWith("/history")) return reply({history:path.includes("/p1/") ? visible(rows).map(current) : []});
    if (path.includes("/results/")) {
      const task = current(one(path.split("/")[3]));
      assert(!task.deleted);
      return reply({...task,findings:[],header:{tier:q.get("tier"),originalName:task.originalName,checkedScope:{}}});
    }
    if (path === "/api/trash") {
      const projectId = q.get("projectId") || "";
      if (fault === "read") return reply({error:{message:"读取异常"}},503);
      return reply({projectId,items:[...trash.values()].map(t => t.entry)
        .filter(t => t.kind === "project" || t.projectId === projectId)});
    }
    assert.equal(request.method(),"POST");
    const body = request.postDataJSON();
    requests.push({path,body});
    if (path === "/api/materials/release") {
      released.push(body.previewId);
      return reply({released:true});
    }
    if (path === "/api/projects/p1/materials/current") {
      assert(visible(files).length);
      previewId = "preview-"+(++serial);
      return reply({previewId,fingerprint:"fp-"+previewId,files:visible(files),catalog:true,kind:"folder",reports:[],
        skipped:[],revision:projects[0].revision,materialCount:visible(files).length});
    }
    const projectId = body.projectId;
    assert(!JSON.stringify(body).includes("/模拟/"));
    if (path === "/api/trash/move") {
      if (fault === "conflict") return reply({error:{message:"本轮正在运行，请稍后再试。"}},409);
      if (fault === "hold") await holdMove;
      let items;
      if (body.kind === "review") {
        assert.equal(projectId,"p1");
        items = body.reviews.map(r => {
          const t = one(r.taskId);
          assert.deepEqual(r,{taskId:t.taskId,documentVersion:t.documentVersion});
          assert.notEqual(t.status,"reviewing");
          return store("review",t,projectId);
        });
      } else if (body.kind === "material") {
        assert.deepEqual(body,{kind:"material",projectId:"p1",previewId,fingerprint:"fp-"+previewId,paths:body.paths});
        items = body.paths.map(path => store("material",files.find(f => f.path === path),projectId));
        updateCount();
      } else {
        const p = projects.find(p => p.projectId === projectId);
        assert.deepEqual(body,{projectId,kind:"project",createdAt:p.createdAt});
        items = [store("project",p,projectId)];
      }
      return reply({changed:items.length,items,projectId});
    }
    assert(["/api/trash/restore","/api/trash/purge"].includes(path),path);
    const purge = path.endsWith("/purge");
    assert.deepEqual(body,{projectId,ids:body.ids,...(purge ? {confirm:true} : {})});
    const items = body.ids.map(id => {
      const {entry,item} = trash.get(id);
      assert(entry.kind === "project" || entry.projectId === projectId);
      if (!purge) item.deleted = false;
      if (entry.kind === "material") updateCount();
      trash.delete(id);
      return entry;
    });
    return reply({changed:items.length,items,projectId});
  } catch (err) {
    errors.push(err.stack);
    return route.abort();
  }
});

const el = id => page.locator("#"+id);
const click = id => el(id).click();
const has = (id,text) => el(id).filter({hasText:text}).waitFor();
const hidden = id => el(id).waitFor({state:"hidden"});
const recent = id => page.locator('.recent-item[data-task="'+id+'"]');
const history = id => page.locator('.history-item[data-task="'+id+'"]');
const right = row => row.click({button:"right"});
const shot = name => page.screenshot({path:join(home,name+".png")});
const trashItem = text => el("trash-list").locator(".trash-item").filter({hasText:text});
const restore = async text => {
  await trashItem(text).locator(".trash-restore").click();
  await has("trash-status","已恢复");
};
async function confirm() {
  await click("trash-confirm");
  await hidden("trash-confirm-dialog");
}
async function move() {
  await click("trash-move");
  await confirm();
}
async function layout(name) {
  for (const [width,height] of [[850,630],[520,610],[1220,815]]) {
    await page.setViewportSize({width,height});
    const overflow = await page.evaluate(() => [...document.querySelectorAll(
      "#sidebar,#workspace,#history-panel,#history-list,.history-item,.history-tools,#history-selection,"+
      "#file-drop,#material-roles,.catalog-row,dialog[open],#trash-list,.trash-item,#trash-targets"
    )].filter(node => node.clientWidth && node.scrollWidth > node.clientWidth+1).map(n => n.id || n.className));
    assert.deepEqual(overflow,[],name+" 横向溢出 "+width+"px "+overflow);
    await shot(name+"-"+width);
  }
}
try {
  await page.goto(origin);
  await has("recent-list",partner);
  await recent("current").click();
  await el("results-comparison").waitFor();
  await el("results-round-diff").waitFor();
  assert.equal(await el("round-select").locator("option").count(),2);
  await right(recent("active"));
  assert(await el("trash-move").isDisabled());
  await has("trash-blocked","正在运行");
  await page.keyboard.press("Escape");
  await right(recent("partner"));
  await has("trash-move","删除审查记录");
  await shot("右键");
  await click("trash-move");
  await has("trash-info","互查");
  await has("trash-protection","原稿");
  await has("trash-targets",partner);
  assert.equal(await page.evaluate(() => document.activeElement.id),"trash-cancel");
  await click("trash-cancel");
  assert.equal(moves().length,0);
  fault = "conflict";
  await recent("partner").locator("..").locator(".trash-more").click();
  await click("trash-move");
  await click("trash-confirm");
  await has("trash-error","正在运行");
  assert(await recent("partner").isVisible());
  // 两份旧读取回执跨过删除提交才抵达，均应被丢弃。
  await page.evaluate(() => {
    for (const key of ["getProjectHistory","getActivity"]) {
      const previous = Api[key];
      Api[key] = async (...args) => {
        Api[key] = previous;
        const result = await previous(...args);
        return new Promise(resolve => {window["stale_"+key] = () => resolve(result);});
      };
    }
    refreshHistory();
    PapercheckActivity.refresh();
  });
  await page.waitForFunction(() => !!window.stale_getProjectHistory && !!window.stale_getActivity);
  fault = "hold";
  const moveStarted = page.waitForRequest(origin + "/api/trash/move");
  await click("trash-confirm");
  await moveStarted;
  await page.keyboard.press("Escape");
  assert(await el("trash-confirm").isDisabled());
  assert(await el("trash-cancel").isDisabled());
  assert.equal(moves().length,2);
  fault = "";
  releaseMove();
  await hidden("trash-confirm-dialog");
  await page.evaluate(() => {window.stale_getProjectHistory(); window.stale_getActivity();});
  await hidden("results-comparison");
  await hidden("activity-strip");
  await has("results-materials","本组成员已删除");
  assert.equal(await recent("partner").count(),0);
  assert.equal(await page.evaluate(() => state.currentTask.taskId),"current");
  console.log("PASS 右键与可见菜单、运行保护、二次确认、取消、冲突及防重复提交、未读提醒和互查联动");

  await click("btn-history-home");
  await has("history-source-note","7 条");
  await click("btn-project-more");
  assert(await el("trash-move").isDisabled());
  await page.keyboard.press("Escape");
  await click("btn-history-select");
  await history("partial").locator(".history-check").check();
  await has("history-selected","1 条");
  await page.keyboard.press("Escape");
  await hidden("history-selection");
  await el("history-panel").waitFor();
  await click("btn-history-select");
  await click("history-select-all");
  await has("history-selected","6 条");
  assert(await history("active").locator(".history-check").isDisabled());
  await el("history-search").fill("批次");
  await has("history-selected","3 条");
  await layout("历史多选");
  await click("btn-history-trash");
  await has("trash-confirm-title","3 条");
  await layout("删除确认");
  await confirm();
  assert.deepEqual(moves().at(-1).body.reviews.map(r => r.taskId).sort(),["failed","paused","queued"]);
  await has("history-source-note","1 条");
  await el("history-search").fill("");
  await has("history-source-note","4 条");
  fault = "read";
  await click("btn-trash");
  await has("trash-status","读取异常");
  fault = "";
  await click("trash-reload");
  await has("trash-status","共 4 项");
  await layout("回收站");
  await restore(partner);
  await has("trash-status","共 3 项");
  await trashItem("批次失败").locator(".trash-purge").click();
  await has("trash-info","永久清除");
  await page.keyboard.press("Escape");
  assert.equal(trash.size,3);
  await trashItem("批次失败").locator(".trash-purge").click();
  await confirm();
  await has("trash-status","共 2 项");
  await click("trash-close");
  await history("current").locator(".comparison-link").waitFor();
  await click("btn-history-back");
  await el("results-comparison").waitFor();
  await right(recent("old"));
  await move();
  await hidden("results-round-diff");
  assert.equal(await el("round-select").locator("option").count(),1);
  await click("btn-history-home");
  await history("current").locator(".trash-more").click();
  await move();
  await click("btn-history-back");
  await el("dropzone").waitFor();
  assert(await page.evaluate(() => !state.currentTask && !state.resultHeader && !roundRows.length));
  console.log("PASS 过滤后批量整理、恢复、彻底删除、当前任务和跨轮链接清理、窄窗口");

  await click("btn-current-materials");
  const attachment = el("material-roles").locator("label").filter({hasText:"佐证.xlsx"});
  await attachment.waitFor();
  const original = previewId;
  await right(attachment);
  await click("trash-move");
  await has("trash-info","已有审查记录");
  await has("trash-targets","佐证 (2).xlsx");
  await confirm();
  await has("pending-name","单稿.docx");
  assert.deepEqual(moves().at(-1).body.paths,["项目资料/佐证.xlsx"]);
  assert(released.includes(original));
  await click("btn-material-more");
  await move();
  await hidden("drop-pending");
  await has("btn-current-materials","0 份");
  assert(await el("btn-current-materials").isDisabled());
  await click("btn-project-more");
  await click("trash-open");
  await restore("单稿.docx");
  await has("pending-name","单稿.docx");
  await restore("佐证.xlsx");
  await click("trash-close");
  await attachment.waitFor();
  await layout("材料清单");
  await attachment.locator("..").locator(".trash-more").click();
  await move();
  await has("pending-name","单稿.docx");
  const beforePurge = previewId;
  await right(el("pending-name"));
  await click("trash-open");
  await trashItem("佐证.xlsx").locator(".trash-purge").click();
  await confirm();
  await has("trash-status","已彻底删除");
  await click("trash-close");
  assert.notEqual(previewId,beforePurge);
  assert(released.includes(beforePurge));
  console.log("PASS 材料逻辑路径与摘要、单稿、零材料、恢复及彻底删除后刷新预览");

  one("active").status = "completed";
  one("active").resultId = "done";
  await el("project-select").selectOption("p2");
  await el("file-input").setInputFiles({name:"未交草稿.docx",mimeType:"application/octet-stream",buffer:Buffer.from("TEST")});
  await has("pending-name","未交草稿");
  await el("project-select").selectOption("p1");
  await has("recent-list","部分完成");
  await right(el("project-select"));
  await click("trash-move");
  await has("trash-info","全部审查记录");
  await confirm();
  assert.equal(await el("project-select").inputValue(),"p2");
  await has("pending-name","未交草稿");
  await hidden("recent");
  await click("btn-project-more");
  await click("trash-open");
  await restore("项目甲");
  await click("trash-close");
  assert.equal(await el("project-select").inputValue(),"p2");
  await has("pending-name","未交草稿");
  await el("project-select").selectOption("p1");
  await has("recent-list","部分完成");
  await click("btn-project-more");
  await move();
  await has("pending-name","未交草稿");
  await click("btn-project-more");
  await move();
  await has("project-select","暂无项目");
  await hidden("btn-project-more");
  await hidden("drop-pending");
  await click("btn-restore-project");
  await has("trash-status","共 2 项");
  await restore("项目甲");
  await click("trash-close");
  await has("recent-list","部分完成");
  assert.equal(await el("project-select").inputValue(),"p1");
  await click("btn-history-home");
  await click("btn-trash");
  await has("trash-scope","项目甲");
  const before = trash.size;
  await click("trash-purge-all");
  await has("trash-targets","项目乙");
  await has("trash-info","无法恢复");
  await click("trash-cancel");
  assert.equal(trash.size,before);
  await click("trash-purge-all");
  await confirm();
  await has("trash-status","回收站为空");
  assert.equal(trash.size,0);
  await click("trash-close");
  assert.deepEqual(errors,[]);
  console.log("PASS 切换项目、草稿隔离、空列表恢复、批量永久删除及确认范围");
  console.log("截图目录",home);
} catch (err) {
  console.error("页面错误",errors,"截图目录",home);
  await shot("failure").catch(()=>{});
  throw err;
} finally {
  await browser.close();
}
