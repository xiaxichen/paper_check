// node scripts/check_tour_edges.mjs [playwright-package] [chromium-executable]
// Exercise actual pointer events against the shipped DOM. All traffic is intercepted.
import { strict as assert } from "node:assert";
import { createHash } from "node:crypto";
import { existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { homedir, tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";

const [playwright, executable] = process.argv.slice(2);
const cached = join(homedir(), ".cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright");
const cache = join(homedir(), "Library/Caches/ms-playwright");
const installed = existsSync(cache) && readdirSync(cache).filter(n => n.startsWith("chromium_headless_shell-"))
  .map(n => join(cache,n,"chrome-headless-shell-mac-arm64/chrome-headless-shell")).find(existsSync);
const home = mkdtempSync(join(tmpdir(),"papercheck-tour-edges-"));
process.env.HOME = process.env.TMPDIR = home;
const { chromium } = createRequire(import.meta.url)(playwright || (existsSync(cached) ? cached : "playwright"));
const root = fileURLToPath(new URL("../",import.meta.url));
const out = process.env.PAPERCHECK_QA_OUTPUT ? join(process.env.PAPERCHECK_QA_OUTPUT, "防误触") : home;
const origin = "https://tour-edges.test";
const assets = new Map(["index.html","app.js","inspection.js","inspection.css","review-chat.js","diagnostics.js","styles.css","api.js","activity.js","models.js","skills.js",
  "progress-view.js","review-tracker.js","onboarding.js","onboarding.css","review-terms.js","review-terms.css"].map(file =>
  [file,readFileSync(join(root,"papercheck/frontend",file))]));
const digest = data => createHash("sha256").update(data).digest("hex");
const browser = await chromium.launch({
  headless:true, executablePath:executable || installed || undefined, downloadsPath:home,
  env:{HOME:home,TMPDIR:home,PATH:"/usr/bin:/bin"},
  args:["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND",
    "--disable-notifications","--no-proxy-server","--use-mock-keychain","--password-store=basic"]
});
const profile = {configured:true,modelConfigId:"session-"+"1".repeat(32),model:"model1",host:"example.test",remote:true};
const completed = {projectId:"p1",taskId:"t1",documentVersion:"v1",resultId:"r1",
  status:"completed",originalName:"示例.pdf"};
const unread = {...completed,eventId:"notice-"+"1".repeat(32),claimed:true};
const report = {generatedAt:new Date().toISOString(),browser:"Chromium "+browser.version(),
  source:Object.fromEntries([...assets].map(([name,data])=>[name,digest(data)])),
  script:digest(readFileSync(fileURLToPath(import.meta.url))),cases:[]};

function gate() {
  let release;
  const pending = new Promise(resolve=>{release=resolve;});
  return {pending,release};
}

async function run(title,options,test) {
  const {width=1120,height=760,model=false,fresh=false} = options;
  const record = {title,viewport:[width,height],requests:[],blocked:[],passed:false};
  report.cases.push(record);
  const context = await browser.newContext({viewport:{width,height},offline:true,serviceWorkers:"block",
    acceptDownloads:false,reducedMotion:"reduce",permissions:[],locale:"zh-CN"});
  const page = await context.newPage();
  page.setDefaultTimeout(4500);
  const f = {record,page,unread:[],modelGate:options.delayed ? gate() : null};
  page.on("pageerror",e=>record.blocked.push(e.message));
  page.on("filechooser",()=>record.blocked.push("filechooser"));
  page.on("dialog",d=>{record.blocked.push(d.type());return d.dismiss();});
  page.on("popup",p=>{record.blocked.push("popup");return p.close();});
  await context.route("**/*",async route=>{
    const req=route.request(),url=new URL(req.url()),path=url.pathname;
    const file=path==="/" ? "index.html" : path.slice(1);
    if (url.origin===origin && req.method()==="GET") {
      if (assets.has(file)) return route.fulfill({body:assets.get(file),
        contentType:file.endsWith(".js")?"text/javascript":file.endsWith(".css")?"text/css":"text/html"});
      record.requests.push(path);
      if (path==="/api/projects") return route.fulfill({json:{projects:[{projectId:"p1",name:"示例项目"}]}});
      if (path==="/api/projects/p1/history") {
        const history = f.rows || [];
        if (f.historyGate) await f.historyGate.pending;
        return route.fulfill({json:{history}});
      }
      if (path==="/api/health") return route.fulfill({json:{version:"test"}});
      if (path==="/api/model/profiles") return route.fulfill({json:{profiles:[profile]}});
      if (path==="/api/model/capability" && model && url.searchParams.get("modelConfigId")===profile.modelConfigId) {
        if (f.modelGate) await f.modelGate.pending;
        return route.fulfill({json:profile});
      }
      if (path==="/api/reviews/activity") {
        const json = {active:[],unread:f.unread.slice(),tourSeen:!fresh,notifyOnFinish:true,detailsOpen:false,guideDismissed:false};
        if (f.activityGate) await f.activityGate.pending;
        return route.fulfill({json});
      }
    }
    record.blocked.push(req.method()+" "+path);
    await route.abort();
  });
  await page.addInitScript(({id,fresh})=>{
    window.qa={clicks:[],opened:0,bridge:[],pickers:0};
    if (id) sessionStorage.setItem("papercheck.profile",id);
    window.webkit={messageHandlers:{papercheckProgress:{postMessage(m){
      qa.bridge.push(m.action);
      if (m.action==="ready" && !fresh) queueMicrotask(()=>PapercheckActivity.native({front:true,permission:"unknown"}));
    }}}};
    // Observe capture before the guard, then record which events reached the page.
    window.addEventListener("click",e=>{
      const node=e.target.closest("button,input,select,#file-drop");
      if (node?.id==="file-input") { e.preventDefault(); qa.pickers++; }
      if (!e.isTrusted) return;
      const click={hit:node?.id || "",detail:e.detail,prevented:false};
      qa.clicks.push(click);
      setTimeout(()=>{click.prevented=e.defaultPrevented;},0);
    },true);
    document.addEventListener("DOMContentLoaded",()=>{
      document.documentElement.style.setProperty("--window-inset","38px");
      new MutationObserver(changes=>{
        for (const change of changes) if (change.oldValue!==null) qa.opened++;
      }).observe(document.getElementById("tour-layer"),{attributes:true,attributeFilter:["hidden"],attributeOldValue:true});
    });
  },{id:model ? profile.modelConfigId : "",fresh});
  try {
    await page.goto(origin);
    if (!options.delayed) await page.waitForFunction(()=>$("service-state").textContent.includes("已连接"));
    await test(f);
    await delay(100);
    const qa=await page.evaluate(()=>window.qa);
    Object.assign(record,qa);
    assert.deepEqual(qa.bridge,["ready"]);
    assert.equal(qa.pickers,0);
    assert.deepEqual(record.blocked,[]);
    record.passed=true;
    console.log("PASS",title);
  } catch (e) {
    record.error=e.message;
    console.error("FAIL",title,e.message);
  } finally {
    f.modelGate?.release();
    f.activityGate?.release();
    f.historyGate?.release();
    await context.close();
  }
}

const stage = page => page.locator("#file-input").setInputFiles({
  name:"示例.pdf",mimeType:"application/pdf",buffer:Buffer.from("synthetic")});
const native = (page,front)=>page.evaluate(front=>PapercheckActivity.native({front,permission:"unknown"}),front);

async function repeated({page,record},spec) {
  const {target,control,under,settings,pending,singles} = spec;
  if (pending) await stage(page);
  if (settings) {
    await page.locator("#btn-open-settings").click();
    await page.locator("#cfg-saved").waitFor();
  }
  const launcher = settings ? "btn-tour-settings" : "btn-tour";
  const open = async()=>{
    await page.locator("#"+launcher).click();
    for (let i=0;i<9;i++) {
      if (await page.locator("#tour-layer").getAttribute("data-target")===target) return;
      await page.keyboard.press("ArrowRight");
    }
    throw new Error("引导缺少目标 "+target);
  };
  // Calibrate after restoring the original scroll offsets. Reopen for the trusted gesture.
  await open();
  const box=await page.locator("#"+control).boundingBox();
  await page.keyboard.press("Escape");
  const point=await page.evaluate(({box,under})=>{
    const below=$(under).getBoundingClientRect();
    const x=Math.round((Math.max(box.x,below.left)+Math.min(box.x+box.width,below.right))/2);
    const y=Math.round((Math.max(box.y,below.top)+Math.min(box.y+box.height,below.bottom))/2);
    return {x,y,under:document.elementFromPoint(x,y)?.closest("button,input,#file-drop")?.id};
  },{box,under});
  assert.equal(point.under,under,"窗口布局未命中预期下层控件");
  await open();
  const {x,y}=point;
  assert(await page.evaluate(({x,y,control})=>$(control).contains(document.elementFromPoint(x,y)),{x,y,control}),
    "点击位置需同时覆盖引导按钮与下层控件");
  Object.assign(record,{point,control,target});
  await page.evaluate(()=>{qa.clicks.length=0;});
  if (singles) {
    await page.mouse.click(x,y);
    await delay(80);
    await page.mouse.click(x,y);
  } else await page.mouse.dblclick(x,y,{delay:35});
  await page.locator("#tour-layer").waitFor({state:"hidden"});
  await page.evaluate(()=>new Promise(done=>setTimeout(done,0)));
  const obs=await page.evaluate(()=>({clicks:qa.clicks,focus:document.activeElement.id,staged:!!pendingFile}));
  record.gesture=obs;
  assert.deepEqual(obs.clicks.map(e=>[e.hit,e.detail]),[[control,1],[under,singles?1:2]]);
  assert(obs.clicks[1].prevented,"第二次点击到达了底层操作");
  assert.equal(obs.focus,launcher);
  assert.equal(obs.staged,!!pending);
  // A new deliberate gesture at a different location must still work immediately.
  if (settings) {
    await page.locator("#btn-close-settings").click();
    await page.locator("#settings-overlay").waitFor({state:"hidden"});
  } else if (pending) {
    await delay(500);
    await page.locator("#btn-remove-file").click();
    await page.locator("#drop-empty").waitFor();
  } else {
    await page.locator("#btn-history-home").click();
    await page.locator("#history-panel").waitFor();
  }
}

try {
  const settings={settings:true,target:"notify-options",control:"tour-next",under:"btn-test-settings"};
  for (const spec of [
    {...settings,title:"完成时双击，保留模型设置且未测试连接"},
    {...settings,title:"完成时快速单击两次，第二次点击仍受保护",singles:true},
    {title:"首页首步双击关闭，文件选择器保持关闭",target:"btn-open-settings",control:"tour-close",under:"file-drop"},
    {title:"首页末步双击完成，文件选择器保持关闭",target:"btn-history-home",control:"tour-next",under:"file-drop"},
    {title:"待提交时双击关闭，保留稿件并单独验证移除操作",pending:true,model:true,width:780,height:600,
      target:"btn-start-review",control:"tour-close",under:"btn-remove-file"}
  ]) await run(spec.title,spec,f=>repeated(f,spec));

  await run("首步等待模型恢复，连过两步后立即检查提交按钮",{model:true,delayed:true},
    async({page,record,modelGate})=>{
      await page.waitForFunction(()=>qa.bridge.includes("ready"));
      await stage(page);
      await page.locator("#btn-tour").click();
      assert.equal(await page.locator("#tour-layer").getAttribute("data-target"),"btn-replace-file");
      assert.equal(await page.evaluate(()=>hasModel()),false);
      modelGate.release();
      await page.waitForFunction(()=>hasModel());
      // Read before the next ResizeObserver callback, in the very same task.
      record.onEntry=await page.evaluate(()=>{
        $("tour-next").click();
        $("tour-next").click();
        const {target,direct}=$("tour-layer").dataset;
        $("btn-start-review").click();
        return {target,direct,open:!$("tour-layer").hidden,staged:!!pendingFile,submitting:state.submitting};
      });
      assert.deepEqual(record.onEntry,{target:"btn-start-review",direct:"false",open:true,staged:true,submitting:false});
    });

  await run("桌面桥回执迟到，连续切换前后台时优先展示未读提醒",{fresh:true},async f=>{
    const {page,record}=f;
    const quiet=async()=>{
      await delay(540);
      assert.equal(await page.evaluate(()=>qa.opened),0);
    };
    const waitActivity=async n=>{
      for (let i=0;i<100;i++) {
        if (record.requests.filter(p=>p==="/api/reviews/activity").length>=n) return;
        await delay(25);
      }
      throw new Error("等待活动请求超时");
    };
    await waitActivity(1);
    await quiet();
    const stale=f.activityGate=gate();
    await native(page,true);
    await waitActivity(2);
    await native(page,false);
    f.activityGate=gate();
    f.unread=[unread];
    await native(page,true);
    stale.release();
    await waitActivity(3);
    await quiet();
    f.activityGate.release();
    await page.locator("#activity-strip").waitFor();
    await quiet();
    assert.equal(await page.locator("#activity-count").textContent(),"1");
    record.unread=1;
  });

  await run("按住 Esc 保留编辑，松开再按才关闭设置",{},async({page,record})=>{
    await page.locator("#btn-open-settings").click();
    await page.locator("#btn-new-model").click();
    await page.locator("#cfg-model").fill("示例名称");
    await page.locator("#btn-tour-settings").click();
    await page.locator("#tour-layer").waitFor();
    await page.evaluate(()=>{
      qa.escapes=[];
      window.addEventListener("keydown",e=>{
        if (e.isTrusted && e.key==="Escape") qa.escapes.push({repeat:e.repeat,focus:e.target.id});
      },true);
    });
    const snapshot=()=>page.evaluate(()=>({tour:!$("tour-layer").hidden,dialog:$("settings-overlay").open,
      preserved:$("cfg-model").value==="示例名称",focus:document.activeElement.id}));
    await page.keyboard.down("Escape");
    record.firstPress=await snapshot();
    assert.deepEqual(record.firstPress,{tour:false,dialog:true,preserved:true,focus:"btn-tour-settings"});
    await delay(550);
    await page.keyboard.down("Escape");
    await page.keyboard.up("Escape");
    record.held=await snapshot();
    assert.deepEqual(record.held,record.firstPress);
    await page.keyboard.press("Escape");
    await page.locator("#settings-overlay").waitFor({state:"hidden"});
    record.secondPress=await snapshot();
    assert.equal(record.secondPress.dialog,false);
    assert.deepEqual(await page.evaluate(()=>qa.escapes.map(e=>e.repeat)),[false,true,false]);
  });

  await run("历史记录迟到，下一步仍讲解刚载入的记录",{},async f=>{
    const {page,record}=f;
    f.historyGate=gate();
    f.rows=[completed];
    await page.locator("#btn-history-home").click();
    await page.locator("#btn-tour").click();
    const step=()=>page.evaluate(()=>({target:$("tour-layer").dataset.target,index:$("tour-index").textContent,
      rows:$("history-list").querySelectorAll(".history-item").length}));
    record.before=await step();
    assert.equal(record.before.target,"history-search");
    assert.equal(record.before.rows,0);
    f.historyGate.release();
    await page.locator("#history-list .history-item button").waitFor();
    await delay(120);
    record.loaded=await step();
    await page.locator("#tour-next").click();
    record.after=await step();
    assert.equal(record.after.target,"history-row");
    assert.equal(record.after.rows,1);
    assert.match(record.after.index,/^2 \/ (?:[6-9]|1[0-9])$/);
    await page.keyboard.press("Escape");
    assert(await page.locator("#history-panel").isVisible());
    assert.equal(await page.evaluate(()=>document.activeElement.id),"btn-tour");
    await page.keyboard.press("Escape");
    await page.locator("#dropzone").waitFor();
  });

  await run("首屏自动引导切到后台，返回时保留新提醒",{fresh:true},async f=>{
    const {page,record}=f;
    await native(page,true);
    await page.locator("#tour-layer").waitFor();
    await native(page,false);
    await page.locator("#tour-layer").waitFor({state:"hidden"});
    f.activityGate=gate();
    f.unread=[unread];
    await native(page,true);
    await delay(540);
    assert(await page.locator("#tour-layer").isHidden());
    f.activityGate.release();
    await page.locator("#activity-strip").waitFor();
    await delay(540);
    assert.equal(await page.evaluate(()=>qa.opened),1);
    assert.equal(await page.locator("#activity-count").textContent(),"1");
    record.unread=1;
  });
} finally {
  await browser.close();
  report.passed=report.cases.every(c=>c.passed);
  mkdirSync(out,{recursive:true});
  writeFileSync(join(out,"report.json"),JSON.stringify(report,null,2)+"\n");
  const rows=report.cases.map(c=>"| "+[c.title,c.point?.under || "—",c.passed?"通过":"失败"].join(" | ")+" |");
  writeFileSync(join(out,"验收报告.md"),[
    "# 新手引导防误触回归","",
    "**"+report.cases.filter(c=>c.passed).length+" / "+report.cases.length+" 项通过**　"+report.browser,"",
    "在独立临时目录中运行离线无头浏览器。桌面桥、模型配置、活动列表和文件均为模拟数据。所有请求由脚本拦截。",
    "按窗口实际布局测量引导和下层控件的重叠位置，在该点发送浏览器鼠标事件，并验证焦点、文稿和后续独立操作。","",
    "| 场景 | 重叠控件 | 结果 |","| --- | --- | --- |",...rows,"",
    "[查看点击序列、坐标、焦点、请求与源码哈希](report.json)",""].join("\n"));
  if (!report.passed) process.exitCode=1;
}
