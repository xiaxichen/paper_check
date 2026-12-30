// Offline onboarding UI acceptance. Run with node scripts/check_onboarding.mjs
// [playwright-package] [chromium-executable]. PAPERCHECK_QA_ONLY=T-01 keeps a focused run temporary.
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
  .map(n => join(cache, n, "chrome-headless-shell-mac-arm64/chrome-headless-shell")).find(existsSync);
const home = mkdtempSync(join(tmpdir(), "papercheck-tour-ui-"));
process.env.HOME = process.env.TMPDIR = home;
const { chromium } = createRequire(import.meta.url)(playwright || (existsSync(cached) ? cached : "playwright"));
const root = fileURLToPath(new URL("../", import.meta.url));
const only = process.env.PAPERCHECK_QA_ONLY;
const out = process.env.PAPERCHECK_QA_OUTPUT ? join(process.env.PAPERCHECK_QA_OUTPUT, "引导验收") : home;
const origin = "https://onboarding.test";
const files = ["index.html","app.js","inspection.js","inspection.css","review-chat.js","diagnostics.js","styles.css","api.js","models.js","skills.js","activity.js",
  "review-tracker.js","progress-view.js","onboarding.js","onboarding.css","review-terms.js","review-terms.css"];
const assets = new Map(files.map(name => [name, readFileSync(join(root, "papercheck/frontend", name))]));
const source = Object.fromEntries([...assets].map(([name,data])=>[name, createHash("sha256").update(data).digest("hex")]));
const browser = await chromium.launch({
  headless:true, executablePath:executable || installed || undefined, downloadsPath:home,
  env:{HOME:home,TMPDIR:home,PATH:"/usr/bin:/bin"},
  args:["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND","--disable-notifications",
    "--no-proxy-server","--use-mock-keychain","--password-store=basic"]
});
mkdirSync(out,{recursive:true});
const report = {generatedAt:new Date().toISOString(), browser:"Chromium " + browser.version(), source,
  isolation:"使用独立临时 HOME 和离线浏览器。页面来自当前工作区，接口、桌面桥、文件与下载均由验收脚本模拟。",
  cases:[]};
const model = {modelConfigId:"session-" + "c".repeat(32), configured:true, model:"示例模型",
  host:"sample.test", remote:true, imageSupported:true};
const project = "project-a";
const skills = [{id:"example",name:"编号一致性",scope:"正文与图表编号",example:"正文引用图 3，图题标记图 4。",
  directions:["text"],limit:"请核对正文引用与实际图题。",status:"screened"}];
const taskIds = ({taskId,documentVersion,projectId}) => ({taskId,documentVersion,projectId});
const finding = (_,i) => ({id:"F" + (i+1), severity:i%2?"Warning":"Error", category:i%2?"格式":"编号",
  source:{locationId:"L" + i, pageNo:i+1, excerpt:"演示稿第 " + (i+1) + " 行"}, directions:["text"],
  reason:"请核对示例编号。",related:[]});
async function until(test,description) {
  const end = Date.now()+4000;
  do {
    if (await test()) return;
    await delay(20);
  } while (Date.now() < end);
  throw new Error("等待超时　"+description);
}

class Fixture {
  constructor(record) {
    this.record = record;
    this.prefs = {tourSeen:false,guideDismissed:false,detailsOpen:false,notifyOnFinish:true,revision:0};
    this.tasks = [];
    this.unread = [];
    this.projects = [{name:"演示项目",projectId:project},{name:"另一个项目",projectId:"project-b"}];
  }
  add(name,status="completed") {
    const n=this.tasks.length+1;
    const task = {projectId:project,taskId:"task-"+n,documentVersion:"version-"+n,
      originalName:name,sourceSha256:"sample-"+n,format:"docx",requestId:"req-"+n,
      status:"reviewing",sequence:1,createdAt:"2026-12-27T08:00:00Z",resultId:null,
      modelConfigId:model.modelConfigId,modelIdentity:{host:model.host,model:model.model,remote:true},
      modelCallLimit:24,pdfVision:false,
      coverage:{totalPageCount:8,modelReview:{status:"running",calls:2},reviewSkills:{skills}},
      progress:{phase:"ai",step:"semantic",processed:2,total:6,unit:"batches",revision:1,
        timingAvailable:true,elapsedMs:60000,stageMs:{reading:10000,local:20000,ai:30000,saving:0},
        lastProgressAt:new Date().toISOString(),pauseRequested:false,inFlight:1,skipped:0,restricted:0}};
    this.tasks.push(task);
    if (status!=="reviewing") this.finish(task,status);
    return task;
  }
  finish(t,status="completed",publish=false) {
    const ready = status==="completed" || status==="partial";
    t.status = status;
    t.resultId = ready ? "result-"+t.taskId : null;
    t.sequence++;
    Object.assign(t.progress,{inFlight:0,revision:t.sequence,lastProgressAt:new Date().toISOString()},
      ready ? {phase:"finished",step:"done",processed:6} : {interruptKind:"manual"});
    if (status==="failed") t.failureReason = "写入失败，请检查存储空间。";
    t.coverage.modelReview.status=status;
    if (publish) this.unread.push({...taskIds(t),status,resultId:t.resultId,originalName:t.originalName,
      eventId:"notice-"+String(this.unread.length+1).padStart(32,"0"),claimed:true});
  }
  count(op) {return this.record.calls.filter(c=>c.op===op).length;}
  holdActivity() {
    this.gate = new Promise(resolve=>{this.release=resolve;});
  }
  holdModel() {
    this.modelGate = new Promise(resolve=>{this.releaseModel=resolve;});
  }
  async route(route) {
    const req=route.request(), url=new URL(req.url());
    assert.equal(url.origin, origin, "尝试连接意外来源");
    const path=url.pathname, q=url.searchParams, method=req.method();
    const file=path==="/" ? "index.html" : path.slice(1);
    if (method==="GET" && assets.has(file)) return route.fulfill({body:assets.get(file),
      contentType:file.endsWith(".js")?"text/javascript":file.endsWith(".css")?"text/css":"text/html"});
    const op=path.includes("/results/")?"results":path.split("/").at(-1);
    const entry={method,op,path};
    this.record.calls.push(entry);
    const reply=(json,status=200)=>{ entry.http=status; return route.fulfill({status,json}); };
    if (method==="GET") {
      if (path==="/api/health") return reply({version:"1019"});
      if (path==="/api/projects") return reply({projects:this.projects});
      if (path==="/api/model/capability" && this.configured) {
        assert.equal(q.get("modelConfigId"),model.modelConfigId);
        if (this.modelGate) await this.modelGate;
        return reply(model);
      }
      if (path==="/api/model/profiles" && this.allowProfiles) {
        this.allowProfiles=false;
        return reply({profiles:[]});
      }
      if (path==="/api/review-skills" && this.allowSkills) {
        this.allowSkills=false;
        return reply({skills});
      }
      if (path==="/api/reviews/activity") {
        if (q.has("eventId")) return reply({event:this.unread.find(e=>e.eventId===q.get("eventId"))});
        const snapshot=structuredClone({...this.prefs,unread:this.unread,
          active:this.tasks.filter(t=>t.status==="reviewing").map(t=>({...taskIds(t),status:t.status,
            sequence:t.sequence,progress:t.progress,originalName:t.originalName}))});
        if (this.gate) await this.gate;
        if (this.failActivity) return reply({error:{message:"模拟活动信息读取失败"}},503);
        Object.assign(entry,{tourSeen:snapshot.tourSeen,active:snapshot.active.length,unread:snapshot.unread.length});
        return reply(snapshot);
      }
      if (/^\/api\/projects\/[^/]+\/history$/.test(path)) {
        const id=path.split("/")[3];
        return reply({history:this.tasks.filter(t=>t.projectId===id).map(({projectId,...item})=>item)});
      }
    }
    if (method==="POST" && path==="/api/model/catalog" && this.allowManualCatalog) {
      this.allowManualCatalog = false;
      assert.deepEqual(req.postDataJSON(),{endpoint:"https://example.invalid/v1",apiKey:""});
      return reply({models:["model-a","model-b"]});
    }
    if (method==="POST" && path==="/api/reviews/activity/preferences") {
      const body=req.postDataJSON();
      assert.deepEqual(body,{tourSeen:true},"引导仅保存独立偏好");
      entry.body=body;
      if (this.failSave) return reply({error:{message:"模拟保存失败"}},503);
      Object.assign(this.prefs,body);
      this.prefs.revision++;
      return reply(this.prefs);
    }
    if (method==="POST" && path==="/api/reviews/activity/read" && this.allowRead) {
      const {eventId}=req.postDataJSON();
      assert(this.unread.some(e=>e.eventId===eventId));
      this.unread=this.unread.filter(e=>e.eventId!==eventId);
      return reply({read:true});
    }
    const task=this.tasks.find(t=>t.taskId===path.split("/")[3]);
    if (task && method==="GET" && q.get("projectId")===task.projectId) {
      if (op==="progress") return reply(task);
      if (op==="evidence") {
        assert.equal(q.get("resultId"),task.resultId);
        assert.equal(q.get("documentVersion"),task.documentVersion);
        const src=finding(null,Number(q.get("locationId").slice(1))).source;
        return reply({...taskIds(task),resultId:task.resultId,
          source:{...src,found:true,kind:"text",detail:{pageNo:src.pageNo}},related:[]});
      }
      if (op==="results" && path.endsWith("/"+task.resultId)) {
        const tier=entry.tier=q.get("tier");
        const length={strict:4,standard:2,relaxed:1}[tier];
        assert(length,"清单档位缺失");
        return reply({...taskIds(task),resultId:task.resultId,status:task.status,findingsCount:length,
          header:{tier,originalName:task.originalName,checkedScope:task.coverage,restrictedNote:""},
          findings:Array.from({length},finding)});
      }
    }
    if (task && method==="POST" && op==="download" && this.exportIds) {
      const body=entry.body=req.postDataJSON();
      assert.deepEqual(body,this.exportIds);
      this.exportIds=null;
      entry.http=200;
      return route.fulfill({contentType:"application/octet-stream",body:Buffer.from("synthetic export")});
    }
    throw new Error("拦截了意外请求　"+method+" "+path);
  }
}

// Evaluate the screen as rendered, including clipping by nested scroll containers.
function measureTour() {
  const byId=id=>document.getElementById(id);
  const layer=byId("tour-layer"), card=byId("tour-card"), focus=byId("tour-focus");
  const {target,context,direct}=layer.dataset;
  const selectors={
    "history-row":"#history-list .history-item button",
    "source-link":"#findings-body .col-source button.loc-link",
    "evidence-source":"#evidence-body .is-source h3",
    "evidence-related":"#evidence-body .is-related h3",
    "review-budget":"#review-budget > summary",
    "notify-options":"#notify-options label",
    "progress-details":"#progress-details > summary"
  };
  const anchor=Onboarding.target();
  if (!anchor) throw new Error("找不到当前实物控件　"+target);
  if (selectors[target] && !anchor.matches(selectors[target])) throw new Error("引导目标错位 "+target);
  const round=n=>Math.round(n*10)/10;
  const rect=node=>{
    const {left,top,right,bottom}=node.getBoundingClientRect();
    return [left,top,right,bottom].map(round);
  };
  const inset=parseFloat(getComputedStyle(document.querySelector("main")).paddingTop) || 0;
  const bounds=[0,inset,innerWidth,innerHeight];
  const clip=(a,b)=>[Math.max(a[0],b[0]),Math.max(a[1],b[1]),Math.min(a[2],b[2]),Math.min(a[3],b[3])];
  const area=r=>Math.max(0,r[2]-r[0])*Math.max(0,r[3]-r[1]);
  const inside=(a,b,p=1)=>a[0]>=b[0]-p && a[1]>=b[1]-p && a[2]<=b[2]+p && a[3]<=b[3]+p;
  const atCenter=r=>document.elementFromPoint((r[0]+r[2])/2,(r[1]+r[3])/2);
  const a=rect(anchor),c=rect(card),s=rect(focus);
  let shown=clip(a,bounds);
  for (let p=anchor.parentElement;p;p=p.parentElement) {
    const style=getComputedStyle(p), b=rect(p);
    if (style.overflowX==="visible") { b[0]=0; b[2]=innerWidth; }
    if (style.overflowY==="visible") { b[1]=0; b[3]=innerHeight; }
    shown=clip(shown,b);
  }
  const issues=[];
  if (area(c)<200 || !inside(c,bounds)) issues.push("说明卡片超出视口");
  // The pointer intentionally protrudes past the card. Check the actual content regions.
  for (const part of card.querySelectorAll(".tour-heading,#tour-copy,#tour-steps,.tour-controls")) {
    if (!inside(rect(part),c,1) || (part.id==="tour-copy" && part.clientWidth+1<part.scrollWidth))
      issues.push("卡片内容超宽 "+(part.id || part.className));
  }
  const copy=byId("tour-copy"), copyOverflow=Math.max(0,copy.scrollHeight-copy.clientHeight);
  if (copyOverflow>1) issues.push("当前说明需要向下滚动 "+copyOverflow+" 像素");
  const intent=byId("tour-intent");
  if (intent.innerText!==(direct==="true"?"可直接点击":"功能说明") || !area(rect(intent)) ||
      !inside(rect(intent),c) || area(clip(rect(intent),rect(byId("tour-close")))))
    issues.push("操作标签缺失、遮挡或与实际点击行为不符");
  if (!byId("tour-mode").textContent.includes(direct==="true"?"可直接操作":"仅介绍功能"))
    issues.push("辅助说明与实际点击行为不符");
  if (area(s)<10 || !inside(s,bounds)) issues.push("高亮框超出视口");
  if (area(shown)<10 || !inside(shown,s,3)) issues.push("目标与高亮框错位");
  if (anchor.matches("button,select,input,summary") && !inside(a,shown,3)) issues.push("目标控件被裁切");
  if (area(clip(shown,c))>1) issues.push("说明卡片压住实际控件");
  const hit=atCenter(shown);
  if (direct==="true" && !anchor.contains(hit)) issues.push("可操作的高亮目标被遮挡");
  if (direct!=="true" && !layer.contains(hit)) issues.push("只读高亮区域发生点击穿透");
  if (!card.contains(document.activeElement)) issues.push("键盘焦点在说明卡片之外");
  if (!byId("tour-title").innerText.trim()) issues.push("标题为空");
  const controls=[];
  for (const b of card.querySelectorAll("button")) {
    if (!b.getClientRects().length || b.disabled) continue;
    controls.push(b.id);
    if (!inside(rect(b),c,2) || !b.contains(atCenter(rect(b)))) issues.push("卡片按钮无法点击 "+b.id);
  }
  if (!controls.includes("tour-next") || !controls.includes("tour-close")) issues.push("前进或关闭按钮缺失");
  return {context,target,direct,intent:intent.innerText,title:byId("tour-title").innerText,next:byId("tour-next").innerText.trim(),
    viewport:[innerWidth,innerHeight],inset,dpr:devicePixelRatio,anchor:a,focus:s,card:c,copyOverflow,controls,
    active:document.activeElement?.id,workspaceScroll:Math.round(byId("workspace").scrollTop),issues};
}

function writeReport() {
  const cases=report.cases.sort((a,b)=>a.id.localeCompare(b.id));
  const calls=cases.flatMap(c=>c.calls), count=op=>calls.filter(c=>c.op===op).length;
  const passed=cases.filter(c=>c.passed).length, screens=cases.flatMap(c=>c.screens).length;
  const samples=cases.flatMap(c=>c.samples);
  report.passed=Boolean(report.complete) && cases.length>0 && cases.length===passed;
  report.summary={cases:cases.length,passed,screens,samples:samples.length,
    calls:Object.fromEntries([...new Set(calls.map(c=>c.op))].sort().map(op=>[op,count(op)])),
    privilegedAttempts:cases.flatMap(c=>c.blocked).length};
  const lines=["# 新手引导 · 离线浏览器验收","",
    "**"+passed+" / "+cases.length+" 项通过**　共检查 "+samples.length+" 次高亮位置，保留 "+screens+" 张截图。","",
    report.browser+"，运行时间 "+report.generatedAt+"。", "",report.isolation,
    "浏览器实际执行页面脚本、鼠标与键盘操作。模拟桌面窗口按 ReviewPage.swift 预留 32 像素标题栏，也覆盖普通浏览器视口。",
    "缩放按布局视口与设备像素比等效模拟。模拟下载仅检查触发时机、文件名、所属稿件与档位。","",
    "模拟用户主动读取模型列表 "+count("catalog")+" 次。模型测试或注册 "+(count("test")+count("session"))+" 次，稿件上传 "+count("upload")+
      " 次，启动、恢复、重试或复审 "+(count("start")+count("resume")+count("retry")+count("recheck"))+
      " 次。桌面授权或意外弹窗 "+report.summary.privilegedAttempts+" 次。","",
    "详见 [检测数据与请求记录](report.json)，其中含页面文件的 SHA-256、各步骤的目标、坐标和焦点。","",
    "| 场景 | 结果 | 高亮采样 | 截图 |","| --- | --- | --- | --- |"];
  for (const c of cases) lines.push("| "+[c.id+" "+c.title,c.passed?"通过":"失败",c.samples.length,
    c.screens.map((name,i)=>"["+(i+1)+"]("+name+")").join(" ")].join(" | ")+" |");
  for (const c of cases) {
    lines.push("","## "+c.id+"　"+c.title,"");
    for (const check of c.checks) lines.push("- "+check);
    for (const error of c.errors) lines.push("- 失败　"+error);
  }
  writeFileSync(join(out,"report.json"),JSON.stringify(report,null,2)+"\n");
  writeFileSync(join(out,"验收报告.md"),lines.join("\n")+"\n");
}

async function run(id,title,test,options={}) {
  if (only && !id.startsWith(only)) return;
  const record={id,title,passed:false,checks:[],screens:[],samples:[],calls:[],bridge:[],blocked:[],errors:[]};
  report.cases.push(record);
  const f=new Fixture(record);
  f.configured=!!options.configured;
  if (options.seen) f.prefs.tourSeen=true;
  const context=await browser.newContext({viewport:options.viewport || {width:1120,height:760},
    offline:true,serviceWorkers:"block",locale:"zh-CN",timezoneId:"Asia/Shanghai",permissions:[],
    acceptDownloads:true,reducedMotion:options.motion || "no-preference"});
  const page=await context.newPage();
  page.setDefaultTimeout(4000);
  page.on("pageerror",err=>record.errors.push(err.message));
  page.on("console",m=>{
    if (m.type()==="error" && /Content Security Policy|Refused to/i.test(m.text())) record.errors.push(m.text());
  });
  page.on("dialog",d=>{record.blocked.push(d.type());return d.dismiss();});
  page.on("filechooser",()=>record.blocked.push("filechooser"));
  page.on("popup",p=>{record.blocked.push("popup");return p.close();});
  await context.route("**/*",async route=>{
    try { await f.route(route); }
    catch (err) {
      if (!page.isClosed()) record.errors.push(err.message);
      await route.abort().catch(()=>{});
    }
  });
  await page.exposeFunction("qaEvent",(kind,action)=>{
    if (kind==="bridge" && ["ready","preferences","read"].includes(action)) record.bridge.push(action);
    else if (kind==="file") record.pickers=(record.pickers || 0)+1;
    else record.blocked.push(action);
  });
  await page.addInitScript(({profile,desktop,deferNative})=>{
    if (profile) sessionStorage.setItem("papercheck.profile",profile);
    if (desktop) window.webkit={messageHandlers:{papercheckProgress:{
      postMessage(m) {
        window.qaEvent("bridge",m.action);
        if (!deferNative && m.action==="ready")
          queueMicrotask(()=>window.PapercheckActivity.native({front:true,permission:"unknown"}));
      }}}};
    window.Notification=class {
      constructor() { window.qaEvent("permission","Notification"); }
      static permission="denied";
      static async requestPermission() { await window.qaEvent("permission","requestPermission"); return "denied"; }
    };
    document.addEventListener("click",e=>{
      if (e.target.matches?.('input[type="file"]')) {
        e.preventDefault();
        window.qaEvent("file","click");
      }
    },true);
    const picker=HTMLInputElement.prototype.showPicker;
    HTMLInputElement.prototype.showPicker=function(){
      if (this.type==="file") { window.qaEvent("file","showPicker"); return; }
      return picker.call(this);
    };
    document.addEventListener("DOMContentLoaded",()=>{
      if (desktop) document.documentElement.style.setProperty("--window-inset","32px");
      window.tourOpens=0;
      const layer=document.getElementById("tour-layer");
      if (layer) new MutationObserver(changes=>{
        for (const change of changes) if (change.oldValue!==null) window.tourOpens++;
      }).observe(layer,{attributes:true,attributeFilter:["hidden"],attributeOldValue:true});
    });
  },{profile:f.configured ? model.modelConfigId : "",desktop:options.desktop!==false,deferNative:options.deferNative});
  const el=id=>page.locator("#"+id);
  const click=id=>el(id).click();
  const visible=id=>el(id).waitFor({state:"visible"});
  const hidden=id=>el(id).waitFor({state:"hidden"});
  const has=(id,text)=>el(id).filter({hasText:text}).waitFor();
  const check=(ok,description)=>{
    assert(ok,description);
    record.checks.push(description);
  };
  const snap=async suffix=>{
    const file=id+"-"+suffix+".png";
    await page.screenshot({path:join(out,file),animations:"disabled"});
    record.screens.push(file);
  };
  const load=async()=>{
    await page.goto(origin);
    await page.waitForFunction(()=>document.getElementById("service-state").textContent.includes("已连接"));
    await until(()=>f.count("activity")>0,"读取首次活动");
  };
  const refresh=()=>page.evaluate(()=>PapercheckActivity.refresh());
  const native=front=>page.evaluate(front=>PapercheckActivity.native({front,permission:"unknown"}),front);
  const choose=name=>el("file-input").setInputFiles({name,mimeType:"application/octet-stream",buffer:Buffer.from("UI-only")});
  const row=t=>page.locator('.history-item[data-task="'+t.taskId+'"]');
  const point=async id=>{
    const box=await el(id).boundingBox();
    assert(box,"缺少可见控件 "+id);
    await page.mouse.click(box.x+box.width/2,box.y+box.height/2);
  };
  const waitQuiet=async()=>{
    const n=await page.evaluate(()=>window.tourOpens);
    await delay(650);
    assert(await el("tour-layer").isHidden() && await page.evaluate(()=>window.tourOpens)===n,"静默期出现了引导");
  };
  const saved=async()=>{
    await hidden("tour-layer");
    await until(()=>f.prefs.tourSeen===true,"保存引导偏好");
    assert.deepEqual(f.record.calls.filter(c=>c.op==="preferences").map(c=>c.body),[{tourSeen:true}]);
  };
  const manual=async(button="btn-tour")=>{await click(button);await visible("tour-layer");};
  const step=async(context,target)=>{
    await visible("tour-card");
    await page.evaluate(async()=>{
      await new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)));
      const animations=document.getElementById("tour-layer").getAnimations({subtree:true});
      await Promise.allSettled(animations.filter(a=>a.effect?.getComputedTiming().endTime<=500).map(a=>a.finished));
    });
    const data=await page.evaluate(measureTour);
    record.samples.push(data);
    assert.equal(data.context,context,"当前教学页");
    if (target) assert.equal(data.target,target,"引导目标");
    if (data.issues.length) {
      record.errors.push(data.context+" / "+data.target+" "+data.viewport.join("×")+"　"+data.issues.join("，"));
      await snap("layout-"+record.samples.length);
    }
    return data;
  };
  const walk=async(context,each)=>{
    const targets=[];
    for (let n=0;n<26;n++) {
      const data=await step(context);
      targets.push(data.target);
      if (each) await each(data,n);
      await click("tour-next");
      if (data.next==="完成") {
        await hidden("tour-layer");
        return targets;
      }
    }
    throw new Error("引导未到达完成步骤");
  };
  const current=()=>page.evaluate(()=>document.body.dataset.page);
  try {
    await test({page,f,el,click,visible,hidden,has,check,snap,load,refresh,native,choose,row,point,
      waitQuiet,saved,manual,step,walk,current});
    assert.deepEqual(record.blocked,[],"出现意外桌面操作或原生弹窗");
    assert.equal(record.pickers || 0,f.pickerCount || 0,"文件选择器触发次数");
  } catch(err) {
    record.errors.push(err.message);
    await snap("failure").catch(()=>{});
  } finally {
    f.release?.();
    f.releaseModel?.();
    await context.close();
    record.passed=!record.errors.length && !record.blocked.length;
    console.log(id,record.passed?"PASS":"FAIL",record.errors.join(" | "));
  }
}

const homeTargets=["btn-open-settings","project-select","btn-choose-file","btn-review-skills","btn-history-home"];
const small={width:740,height:500};
const narrow={width:390,height:690};
const quiet={seen:true};
const confirmed={seen:true,configured:true};

try {
  await run("T-01","初次打开，未配置模型时完整浏览",async({page,f,load,step,walk,el,click,point,snap,saved,waitQuiet,check,current})=>{
    f.projects=[];
    Object.assign(f.prefs,{guideDismissed:true,notifyOnFinish:false});
    await load();
    const first=await step("home",homeTargets[0]);
    check(!first.controls.includes("tour-back") && first.controls.includes("tour-skip"),
      "空项目首页先介绍模型设置，首步可跳过，后退处于隐藏或禁用状态。");
    check(!f.count("preferences") && await el("model-state-text").innerText()==="未配置",
      "首屏展示时模型尚未配置，已读偏好仍待用户操作。");
    await snap("01-start");
    await point("btn-history-home");
    check(await current()==="home" && await el("tour-layer").isVisible(),"点按遮罩下的审查历史，首页和引导保持原位。");
    await click("tour-next");
    await step("home",homeTargets[1]);
    await click("tour-back");
    const sequence=await walk("home",async(data,n)=>{
      assert.equal(data.target,homeTargets[n]);
      if (n>0) await snap("0"+(n+1)+"-"+data.target);
    });
    assert.deepEqual(sequence,homeTargets);
    await saved();
    check(f.prefs.guideDismissed && !f.prefs.notifyOnFinish && !f.prefs.detailsOpen,
      "逐步查看模型、项目、选稿、技能和历史，完成只写入一次引导偏好，原有提醒与进度设置保留。");
    await page.evaluate(()=>{localStorage.clear();sessionStorage.clear();});
    await page.reload();
    await until(()=>f.record.calls.some(c=>c.op==="activity" && c.tourSeen===true),"重读已保存偏好");
    await waitQuiet();
    check(!(await page.evaluate(()=>window.tourOpens)) && !f.count("profiles") && !f.count("review-skills"),
      "清除测试窗口存储再重开，服务端偏好生效。全程仅浏览教学，未主动读取模型配置与技能库。");
    await snap("06-reopen");
  });

  for (const [id,button,title] of [["T-02a","tour-skip","跳过"],["T-02b","tour-close","关闭"],["T-02c","Escape","Escape"]]) {
    await run(id,title+(button==="Escape"?" ":"")+"后记住选择，键盘重开与返回",async({page,f,load,step,click,saved,waitQuiet,el,check})=>{
      await load();
      await step("home",homeTargets[0]);
      if (button==="Escape") await page.keyboard.press(button);
      else await click(button);
      await saved();
      await page.reload();
      await waitQuiet();
      check(await page.evaluate(()=>window.tourOpens===0),title+" 后重开，首次引导保持静默。");
      await el("btn-tour").focus();
      await page.keyboard.press("Enter");
      await step("home",homeTargets[0]);
      const inCard=()=>page.evaluate(()=>document.getElementById("tour-card").contains(document.activeElement));
      assert(await inCard(),"首次焦点应在教学卡片");
      const tabs=new Set();
      for (const key of ["Tab","Shift+Tab"]) {
        for (let i=0;i<6;i++) {
          await page.keyboard.press(key);
          const active=await page.evaluate(()=>document.activeElement.id);
          assert(await inCard() || active===homeTargets[0],"键盘焦点离开教学和当前高亮入口 "+key);
          tabs.add(active);
        }
      }
      check(["tour-next","tour-skip","tour-close",homeTargets[0]].every(id=>tabs.has(id)),
        "按 Enter 可重新启动，Tab 与 Shift+Tab 仅在说明卡片与可直接操作的亮区之间双向循环。");
      await page.keyboard.press("ArrowRight");
      await step("home",homeTargets[1]);
      await page.keyboard.press("ArrowLeft");
      await step("home",homeTargets[0]);
      await page.keyboard.press("Escape");
      await waitQuiet();
      check(await page.evaluate(()=>document.activeElement?.id==="btn-tour") && f.prefs.tourSeen,
        "Escape 只关闭引导，焦点回到手动入口。");
    },{desktop:button!=="tour-close"});
  }

  for (const [id,kind,label] of [["T-03a","reviewing","已有进行中任务"],["T-03b","unread","存在未读提醒"],
    ["T-03c","background","桌面处于后台"],["T-03d","old","旧服务缺少引导字段"],
    ["T-03e","changed","等待响应时先进入历史"],["T-03f","draft","等待响应时先选好稿件"]]) {
    await run(id,label,async({page,f,load,waitQuiet,el,click,choose,native,check,snap,has})=>{
      f.holdActivity();
      if (kind==="reviewing") f.add("后台审查.docx","reviewing");
      if (kind==="unread") f.finish(f.add("已出结果.docx","reviewing"),"completed",true);
      if (kind==="old") delete f.prefs.tourSeen;
      await load();
      if (kind==="background") await native(false);
      if (kind==="changed") await click("btn-history-home");
      if (kind==="draft") await choose("先选好的稿件.docx");
      if (kind==="changed") {
        await waitQuiet();
        check(await page.evaluate(()=>window.tourOpens===0),"等待首次活动信息期间，页面可用且引导保持静默。");
      }
      f.release();
      await until(()=>f.record.calls.some(c=>c.op==="activity" && c.http===200),"首个活动响应");
      if (kind==="reviewing") await has("activity-name","后台审查");
      if (kind==="unread") await has("activity-name","已出结果");
      if (kind==="draft") await has("pending-name","先选好的稿件");
      if (kind==="changed") await el("history-panel").waitFor();
      await waitQuiet();
      check(await page.evaluate(()=>window.tourOpens===0) && !f.count("preferences") && !f.count("read"),
        label+"时保留用户现场，自动引导、偏好写入、提醒已读回执均为零。");
      if (["reviewing","unread","draft"].includes(kind)) await snap("quiet");
    });
  }

  for (const [id,viewport,compact,desktop] of [["T-04a",small,false,false],["T-04b",narrow,false,false],
    ["T-04c",small,true,true],["T-04e",small,false,true],["T-04f",{width:320,height:480},false,false]]) {
    await run(id,viewport.width+" × "+viewport.height+(desktop?" 桌面窗口":" 浏览器")+(compact?" 收起侧栏":" 全部首页步骤"),
      async({page,load,click,walk,manual,snap,check})=>{
        await load();
        if (compact) await click("btn-collapse");
        await manual();
        const targets=await walk("home",async(data,n)=>{
          assert.equal(data.inset,desktop?32:0);
          if (!compact || n===0) await snap(String(n+1)+"-"+data.target);
        });
        if (compact) {
          assert.deepEqual(targets.filter(t=>t!=="btn-collapse"),homeTargets.filter(t=>t!=="project-select"));
          check(await page.evaluate(()=>document.body.classList.contains("compact")),
            "收起侧栏时跳过隐藏项目控件或引导展开侧栏，结束后仍保留收起状态。");
        } else {
          assert.deepEqual(targets,homeTargets);
          check(true,"五个首页步骤均可前进至完成，逐步检查控件裁切、说明卡片位置和按钮可点击性。");
        }
      },{...quiet,desktop,viewport,motion:compact?"reduce":"no-preference"});
  }
  await run("T-04d","滚动、动态调整窗口与 125% 等效缩放",async({page,load,manual,step,click,check,snap})=>{
    await load();
    await manual();
    await step("home",homeTargets[0]);
    await click("tour-next");
    await click("tour-next");
    await step("home","btn-choose-file");
    await page.setViewportSize(small);
    const before=await step("home","btn-choose-file");
    await page.evaluate(()=>document.getElementById("workspace").scrollBy(0,40));
    const after=await step("home","btn-choose-file");
    check(before.workspaceScroll!==after.workspaceScroll,"真实工作区滚动后重新测量高亮框与控件。");
    await snap("01-scroll");
    const session=await page.context().newCDPSession(page);
    await session.send("Emulation.setDeviceMetricsOverride",{width:896,height:608,deviceScaleFactor:1.25,mobile:false});
    const zoomed=await step("home","btn-choose-file");
    check(zoomed.dpr===1.25 && zoomed.viewport.join()==="896,608",
      "将 1120 × 760 窗口的有效布局视口调至 896 × 608、像素比调至 1.25，当前步骤保持。");
    await snap("02-scale");
    await session.send("Emulation.clearDeviceMetricsOverride");
    await session.detach();
    await page.setViewportSize(narrow);
    await click("tour-next");
    await step("home","btn-review-skills");
    await snap("03-narrow");
    await page.keyboard.press("Escape");
    check(await page.evaluate(()=>document.getElementById("workspace").scrollTop===0),
      "退出后工作区恢复到启动教学前的滚动位置。");
  },{...quiet,desktop:false});

  await run("T-05a","直接进入真实设置，并保护编辑内容",async({page,f,load,step,click,hidden,visible,el,check,snap,manual,walk,point})=>{
    await load();
    await step("home","btn-open-settings");
    f.allowProfiles=true;
    await click("btn-open-settings");
    await hidden("tour-layer");
    await visible("settings-overlay");
    await el("cfg-model").fill("示例模型甲");
    check(f.count("profiles")===1,"点击高亮的模型设置进入实际表单，只读取一次配置列表。");
    await manual("btn-tour-settings");
    const targets=await walk("settings",async(data,n)=>{
      if (!n || data.target==="btn-save-settings") await snap("settings-"+n);
      if (["btn-test-settings","btn-save-settings","btn-model-catalog","notify-enabled"].includes(data.target)) {
        await point(data.target);
        await visible("tour-layer");
      }
    });
    check(targets.length>=2 && await el("cfg-model").inputValue()==="示例模型甲" && await el("settings-overlay").isVisible(),
      "表单内教学完成后，输入值与设置窗口保留，模型验证、连接测试、授权请求均为零。");
    await manual("btn-tour-settings");
    await page.keyboard.press("Escape");
    await hidden("tour-layer");
    check(await el("settings-overlay").isVisible() && await page.evaluate(()=>document.activeElement?.id==="btn-tour-settings"),
      "设置中的 Escape 只退出教学，焦点回到设置内入口。");
    await click("btn-close-settings");
    await hidden("settings-overlay");
  },{viewport:small});

  await run("T-05b","主动选择稿件，保留未配置模型的待审稿",async({f,load,manual,click,step,hidden,choose,has,check,walk,snap,current,point,el})=>{
    await load();
    await manual();
    await click("tour-next");
    await click("tour-next");
    await step("home","btn-choose-file");
    await click("btn-choose-file");
    await hidden("tour-layer");
    await until(()=>f.record.pickers===1,"主动选择文件");
    f.pickerCount=1;
    const name="示例原稿.docx";
    await choose(name);
    await has("pending-name",name);
    await manual();
    const targets=await walk("pending",async(data,n)=>{
      if (!n || data.target==="btn-start-review") await snap("pending-"+n);
      if (data.target==="btn-start-review") {
        await point(data.target);
        check(data.direct==="false" && await el("tour-layer").isVisible() && await el("settings-overlay").isHidden(),
          "“先配置模型”与“开始审查”共用的按钮始终只作说明，点击后仍在引导中。");
      }
    });
    await has("pending-name",name);
    await has("btn-start-review","先配置模型");
    check(targets.includes("btn-replace-file") && await current()==="home" && !f.count("profiles"),
      "用户点击高亮选稿后，脚本拦截文件选择事件并注入内存稿件。教学结束原稿仍待配置。");
  },quiet);

  await run("T-05c","已配置模型时保护待审稿与开始按钮",async({page,f,load,manual,choose,has,check,walk,snap,point,el})=>{
    const name="演示选稿与跨项目恢复.pdf";
    await load();
    await choose(name);
    await has("pending-note",model.host);
    await page.evaluate(()=>{window.qaDraft=pendingFile;});
    await manual();
    const targets=await walk("pending",async data=>{
      if (data.target==="btn-start-review") {
        await snap("confirm");
        await point(data.target);
        check(await el("tour-layer").isVisible() && !f.count("upload"),"点击高亮的开始审查按钮，教学继续，上传次数为零。");
      }
    });
    assert(targets.includes("pending-note") && targets.includes("btn-start-review"));
    await el("project-select").selectOption("project-b");
    await el("drop-empty").waitFor();
    await el("project-select").selectOption(project);
    await has("pending-name",name);
    check(await page.evaluate(()=>window.qaDraft===pendingFile) && !f.count("start"),
      "读完发送范围说明后切换项目再返回，选稿仍为原始 File 对象，审查启动次数为零。");
  },{...confirmed,viewport:small});

  for (const saved of [false,true]) {
    await run(saved ? "T-05e" : "T-05d",saved ? "使用已有模型的引导" : "已读取模型列表的引导",
      async ({f,load,manual,click,walk,has,visible,el,check,snap,point}) => {
        await load();
        f.allowProfiles = true;
        await click("btn-open-settings");
        await visible("settings-overlay");
        const label = saved ? "验证并选用" : "验证并使用";
        await has("btn-save-settings",label);
        if (!saved) {
          await el("cfg-endpoint").fill("https://example.invalid/v1");
          f.allowManualCatalog = true;
          await click("btn-model-catalog");
          await visible("cfg-catalog");
          await el("cfg-catalog").selectOption("item-1");
        }
        await manual("btn-tour-settings");
        const ids = await walk("settings",async data => {
          if (data.target === "cfg-catalog") await snap("01-catalog");
          if (data.target === "btn-save-settings") {
            await has("tour-text","「"+label+"」");
            check(data.direct === "false","引导对准实际按钮名称，保持功能说明状态。");
            await point("btn-save-settings");
            await visible("tour-card");
            await snap("02-confirm");
          }
        });
        assert(ids.includes("btn-save-settings"));
        if (!saved) check(ids.includes("cfg-catalog") && !ids.includes("cfg-model") &&
          await el("cfg-catalog").inputValue()==="item-1","引导指向真实可见的下拉列表，保留原有选择。");
        else check(ids.includes("btn-same-api"),"选中已有配置时介绍复用服务地址。");
        check(f.count("catalog")===(saved ? 0 : 1) && !f.count("test") && !f.count("session"),
          "用户明确操作之外没有再次读取模型列表、验证或申请连接。");
      }, saved ? confirmed : quiet);
  }

  await run("T-06","历史搜索、返回与选稿恢复",async({page,f,load,choose,click,manual,walk,step,el,has,check,snap,row,current})=>{
    const t=f.add("第二季度.docx");
    f.add("年度汇总.docx");
    await load();
    await choose("本轮新稿.docx");
    await click("btn-history-home");
    await row(t).waitFor();
    await el("history-search").fill("季度");
    await has("history-source-note","找到 1 条");
    await manual();
    await step("history","history-search");
    await snap("01-search");
    await page.keyboard.press("Escape");
    check(await current()==="history" && await el("history-search").inputValue()==="季度",
      "在历史教学中按 Escape，原搜索词与所在页面保留。");
    await manual();
    const targets=await walk("history",async(data,n)=>{if (n===1) await snap("02-history");});
    check(targets.includes("btn-history-back") && await row(t).isVisible() && await page.locator(".history-item").count()===1,
      "重开并完成本页教学，仍只显示匹配稿件。");
    await click("btn-history-back");
    await has("pending-name","本轮新稿.docx");
    check(!f.count("results") && await current()==="home","返回首页仍保留选稿，浏览历史教学时清单读取次数为零。");
  },quiet);

  await run("T-07a","结果教学、切档、筛选、双格式导出",async({page,f,load,click,manual,walk,el,has,check,snap,row,point,hidden})=>{
    const task=f.add("审查清单回看.docx");
    await load();
    await click("btn-history-home");
    await row(task).locator("button").click();
    await has("results-count","严格档 4 条");
    await el("tier-select").selectOption("standard");
    await has("results-count","标准档 2 条");
    await click("filter-warning");
    await has("filter-status","当前显示 1 条");
    await manual();
    const targets=await walk("results",async(data,n)=>{
      await snap(String(n+1)+"-result");
      if (["btn-recheck","btn-export-excel","btn-export-word"].includes(data.target)) {
        await point(data.target);
        assert(await el("tour-layer").isVisible() && await el("export-panel").isHidden() && await el("recheck-overlay").isHidden(),
          "教学中的导出和复审应保持只读");
      }
    });
    for (const item of ["tier-select","filter-error","inspect-open","btn-export-excel","btn-recheck"]) assert(targets.includes(item),"缺少 "+item);
    check(await el("tier-select").inputValue()==="standard" && await el("filter-warning").getAttribute("aria-pressed")==="true" &&
      f.count("results")===2 && !f.count("download") && !f.count("profiles") && !f.count("evidence"),
      "教学完成后保留标准档与 Warning 筛选，期间清单重读、下载、证据读取和复审均为零。");
    await el("tier-select").selectOption("strict");
    await has("results-count","严格档 4 条");
    await el("tier-select").selectOption("standard");
    await has("results-count","标准档 2 条");
    await has("filter-status","当前显示 1 条");
    for (const [button,format] of [["btn-export-excel","xlsx"],["btn-export-word","docx"]]) {
      await click(button);
      await has("export-tier-note","标准档全部 2 条");
      const name="示例清单."+format;
      await el("export-path").fill(name);
      f.exportIds={...taskIds(task),resultId:task.resultId,tier:"standard",format};
      const download=page.waitForEvent("download");
      await click("btn-export-confirm");
      const result=await download;
      assert.equal(result.suggestedFilename(),name);
      assert.equal(await result.failure(),null);
      await hidden("export-panel");
    }
    check(f.count("results")===2 && f.count("download")===2 && !f.count("start") && !f.count("recheck"),
      "重复切档复用缓存，明确确认后分别模拟下载 Excel 与 Word。两次导出均绑定原任务、稿件版本和标准档全量清单。");
    await snap("after-export");
  },quiet);

  await run("T-07b","证据回看与两级 Escape",async({page,f,load,click,manual,step,el,has,check,snap,row,hidden,current})=>{
    const task=f.add("证据回看示例.docx");
    await load();
    await click("btn-history-home");
    await row(task).locator("button").click();
    await has("results-count","严格档 4 条");
    await manual();
    for (let i=0;i<20 && (await step("results")).target!=="source-link";i++) await click("tour-next");
    await step("results","source-link");
    await snap("source-link");
    await page.locator(".loc-link").first().click();
    await hidden("tour-layer");
    await has("evidence-title","主位置");
    await manual("btn-tour-evidence");
    await step("evidence");
    await snap("evidence");
    await page.keyboard.press("Escape");
    await hidden("tour-layer");
    check(await el("evidence-panel").isVisible() && await page.evaluate(()=>document.activeElement.id==="btn-tour-evidence"),
      "第一次 Escape 关闭教学，保留证据并恢复证据面板入口焦点。");
    await page.keyboard.press("Escape");
    await hidden("evidence-panel");
    check(await current()==="results" && f.count("results")===1 && f.count("evidence")===1,
      "第二次 Escape 返回原清单，教学期间沿用已取得的证据与结果。");
  },{...quiet,viewport:small});

  await run("T-07c","部分完成的 PDF 与筛选空态",async({f,load,click,manual,walk,el,has,check,snap,row})=>{
    const t=f.add("图表含未核实页.pdf","partial");
    Object.assign(t,{format:"pdf",pdfVision:true,modelCallLimit:96});
    Object.assign(t.coverage,{restricted:[{page:5,reason:"图文受限"}],pdfVision:{enabled:true,
      status:"partial",plannedPages:[1,5],reviewedPages:[1],unreviewedPages:[5],totalPages:8,
      details:[{page:1,blocks:2,status:"completed",kinds:["table"]},{page:5,status:"partial",kinds:["figure"]}]}});
    await load();
    await click("btn-history-home");
    await row(t).locator("button").click();
    await has("results-count","严格档 4 条");
    await click("filter-warning");
    await el("category-select").selectOption("编号");
    await has("findings-empty","无匹配结果");
    await manual();
    const targets=await walk("results",async(data,n)=>{
      if (["result-notice-coverage","findings-empty","btn-vision-records"].includes(data.target)) await snap("pdf-"+n);
    });
    check(targets[0]==="result-notice-coverage" && targets.includes("findings-empty") && !targets.includes("source-link") &&
      targets.includes("btn-vision-records"),"优先提示未核实范围，空态显示清除筛选帮助，并提供已有读图记录的入口。");
    check(f.count("results")===1 && !f.count("pdf-vision") && await el("category-select").inputValue()==="编号" &&
      await el("filter-warning").getAttribute("aria-pressed")==="true",
      "教学期间未读取图像或重查清单，原有类别和级别筛选保留。");
  },{...quiet,viewport:small});

  for (const [id,status,label] of [["T-08a","completed","完成"],["T-08b","failed","失败"],["T-08c","interrupted","暂停"]]) {
    await run(id,"进度教学期间任务"+label,async({f,load,has,click,manual,step,walk,point,check,snap,hidden,refresh,el,current})=>{
      const t=f.add("进度演示.docx","reviewing");
      await load();
      await has("activity-name",t.originalName);
      await click("activity-open");
      await has("progress-text","2 / 6 批");
      await manual();
      await step("status");
      if (status==="completed") await snap("01-running");
      f.allowRead=true;
      f.finish(t,status,status==="completed");
      await refresh();
      await hidden("tour-layer");
      if (status==="completed") {
        await has("results-file",t.originalName);
        await until(()=>f.count("read")===1,"回执");
        check(await current()==="results" && f.count("results")===1,"任务完成时自动结束教学并打开当前稿件清单，仅回执一次。");
      } else {
        const button=status==="failed"?"btn-retry":"btn-resume";
        await el(button).waitFor();
        check(await current()==="status" && !f.count("results"),"任务"+label+"时退出教学，保留实际状态和用户操作入口。");
        await manual();
        const targets=await walk("status",async data=>{
          if (data.target===button) {
            await point(button);
            assert(await el("tour-layer").isVisible());
          }
        });
        check(targets.includes(button) && !f.count("profiles") && !f.count("retry") && !f.count("resume"),
          "终态页面可重新教学，点击受保护按钮仍停留在教学中。");
      }
      await snap("02-"+status);
    },quiet);
  }

  await run("T-08d","进度详情与暂停保护",async({f,load,click,manual,walk,has,check,point,el,snap})=>{
    f.add("进度教学示例.docx","reviewing");
    await load();
    await has("activity-name","进度教学示例");
    await click("activity-open");
    await has("progress-text","2 / 6 批");
    await manual();
    const targets=await walk("status",async(data,n)=>{
      if (n===1 || data.target==="btn-pause") await snap("status-"+n);
      if (data.target==="btn-pause") {
        await point("btn-pause");
        assert(await el("tour-layer").isVisible());
      }
    });
    check(targets.includes("progress-stages") && targets.includes("btn-pause") && !f.count("interrupt") &&
      await el("btn-pause").isEnabled(),"浏览进度教学并点击受保护的暂停按钮，任务仍在审查，暂停请求为零。");
  },{...quiet,viewport:small});

  await run("T-09a","从高亮入口进入技能与历史",async({f,load,manual,click,step,hidden,has,snap,check,current,el})=>{
    const go=async target=>{
      await manual();
      for (let i=0;i<homeTargets.indexOf(target);i++) await click("tour-next");
      await step("home",target);
      await click(target);
      await hidden("tour-layer");
    };
    await load();
    f.allowSkills=true;
    await go("btn-review-skills");
    await has("skill-name",skills[0].name);
    await snap("01-skills");
    await click("btn-close-skills");
    await go("btn-history-home");
    await has("history-list","还没有审查记录");
    check(f.count("review-skills")===1 && await current()==="history",
      "高亮技能按钮直接打开真实技能浏览器。再从首页教学进入空历史，技能库仅在主动点击后读取一次。");
    await manual();
    await step("history","history-search");
    await click("history-search");
    await hidden("tour-layer");
    await el("history-search").pressSequentially("demo");
    await has("history-list","没有找到匹配");
    check(await el("history-search").inputValue()==="demo","点击高亮搜索框后可直接输入并获得筛选反馈。");
  },quiet);

  await run("T-09p","个人项目表单和工作目录只说明操作，保留草稿",async({f,page,load,click,manual,walk,el,check,snap})=>{
    await load();
    await click("btn-new-project");
    await el("new-project-name").fill("offline-project-X9");
    await el("new-project-directory").fill("/synthetic/scope-X9");
    const count=f.count("projects");
    await manual("btn-tour-project");
    const targets=await walk("project",async data=>{
      assert.doesNotMatch(await el("tour-copy").innerText(),/X9|synthetic/);
      if (data.target==="project-create") {
        await snap("confirm");
        assert.equal(data.direct,"false");
        const [l,t,r,b] = data.focus;
        await page.mouse.click((l+r)/2,(t+b)/2);
        assert.equal(await el("tour-layer").getAttribute("data-target"),"project-create");
      }
    });
    assert.deepEqual(targets,["new-project-name","new-project-directory","project-create"]);
    check(f.count("projects")===count && await el("new-project-dialog").isVisible() &&
      await el("new-project-name").inputValue()==="offline-project-X9" &&
      await el("new-project-directory").inputValue()==="/synthetic/scope-X9",
      "引导没有创建项目、选择文件夹或改变项目草稿。");
  },{...quiet,viewport:small});

  await run("T-09b","偏好保存失败与再次同步",async({f,load,step,click,hidden,waitQuiet,refresh,check,manual,snap})=>{
    f.failSave=true;
    await load();
    await step("home",homeTargets[0]);
    await click("tour-skip");
    await hidden("tour-layer");
    await until(()=>f.record.calls.some(c=>c.op==="preferences" && c.http===503),"模拟偏好写入失败");
    await refresh();
    await waitQuiet();
    check(!f.prefs.tourSeen && f.count("preferences")===1,"模拟保存失败后页面仍可操作，本窗口再次同步时保持静默。");
    await snap("save-error");
    f.failSave=false;
    await manual();
    await click("tour-close");
    await hidden("tour-layer");
    await until(()=>f.prefs.tourSeen,"主动重开并再次保存");
    check(f.count("preferences")===2,"恢复服务后主动重开并关闭，引导偏好保存成功。");
  });

  await run("T-09c","桌面提醒到达时保留待审稿",async({page,f,load,manual,step,choose,click,has,hidden,check,snap,current})=>{
    const old=f.add("上一轮结果.docx","reviewing");
    f.finish(old,"completed",true);
    f.allowRead=true;
    await load();
    await has("activity-name",old.originalName);
    const name="另选的新稿.docx";
    await choose(name);
    await manual();
    await step("pending","activity-open");
    await page.evaluate(eventId=>PapercheckActivity.open(eventId),f.unread[0].eventId);
    await hidden("tour-layer");
    await has("activity-choice-note",name);
    await snap("choice");
    check(!f.count("results") && !f.count("read"),"模拟桌面提醒打开请求先收起引导，再询问是否保留当前稿件。");
    await click("activity-switch");
    await has("results-file",old.originalName);
    await until(()=>f.count("read")===1,"查看旧稿后确认已读");
    await click("btn-home");
    await has("pending-name",name);
    check(await current()==="home" && f.count("results")===1 && !f.count("upload"),
      "主动确认后回看旧结果一次，切回首页仍保留原选稿。");
  },quiet);

  await run("T-10a","桌面桥首次前台回执迟到",async({page,f,load,native,waitQuiet,check,step,click,saved,snap})=>{
    await load();
    await until(()=>f.record.calls.some(c=>c.op==="activity" && c.http===200),"无前台回执的活动响应");
    await waitQuiet();
    check(await page.evaluate(()=>window.tourOpens===0) && !f.count("preferences"),
      "已收到空活动清单，桌面桥尚未报告窗口状态时保持静默。");
    await native(true);
    await step("home",homeTargets[0]);
    await snap("front");
    await click("tour-skip");
    await saved();
    check(await page.evaluate(()=>window.tourOpens===1),"确认窗口处于前台后仅自动展示一次，跳过后记住选择。");
  },{deferNative:true});

  for (const [id,unread] of [["T-10b",true],["T-10c",false]]) {
    await run(id,unread?"切回前台时有新的未读提醒":"切回前台时活动查询失败，随后恢复",
      async({page,f,load,native,has,waitQuiet,refresh,step,check,snap,click,saved})=>{
        f.holdActivity();
        await load();
        await native(false);
        f.release();
        await until(()=>f.record.calls.some(c=>c.op==="activity" && c.http===200),"后台收到空列表");
        await waitQuiet();
        if (unread) f.finish(f.add("后台刚完成.docx","reviewing"),"completed",true);
        else f.failActivity=true;
        f.holdActivity();
        const count=f.count("activity");
        await native(true);
        await until(()=>f.count("activity")>count,"前台请求新的活动快照");
        await waitQuiet();
        check(await page.evaluate(()=>window.tourOpens===0),"切回时等待前台最新活动信息，后台空清单未触发引导。");
        f.release();
        if (unread) {
          await has("activity-name","后台刚完成");
          await waitQuiet();
          check(await page.evaluate(()=>window.tourOpens===0) && !f.count("read") && !f.count("preferences"),
            "新到的未读提醒优先展示，提醒与引导偏好均保留原状态。");
          await snap("unread");
        } else {
          await until(()=>f.record.calls.some(c=>c.op==="activity" && c.http===503),"活动信息暂不可用");
          await waitQuiet();
          check(await page.evaluate(()=>window.tourOpens===0),"读取失败期间继续等待有效清单。");
          f.failActivity=false;
          await refresh();
          await step("home",homeTargets[0]);
          await click("tour-close");
          await saved();
          check(await page.evaluate(()=>window.tourOpens===1),"前台恢复有效空清单后正常引导一次。");
        }
      });
  }

  await run("T-10d","模型能力回执迟到时保护同一提交按钮",async({page,f,manual,choose,click,step,point,has,el,check,snap})=>{
    f.holdModel();
    await page.goto(origin);
    await until(()=>f.count("capability")===1,"模拟等待原有模型能力回执");
    await choose("等待模型恢复的稿件.pdf");
    await has("btn-start-review","先配置模型");
    await manual();
    await click("tour-next");
    await click("tour-next");
    const before=await step("pending","btn-start-review");
    await snap("01-before");
    f.releaseModel();
    await has("btn-start-review","开始审查");
    await has("pending-note",model.host);
    const after=await step("pending","btn-start-review");
    await snap("02-after");
    await point("btn-start-review");
    check(before.direct==="false" && after.direct==="false" && before.title!==after.title &&
      await el("tour-layer").isVisible() && !f.count("upload") && !f.count("start"),
      "模型恢复前后说明文字同步更新，亮区都只作说明。点击后仍保留稿件与引导，未发送稿件。");
    await click("tour-close");
    await has("pending-name","等待模型恢复的稿件.pdf");
  },confirmed);
  await run("T-10e","后台空快照迟到，前台最新回执仍在等待",async({page,f,load,native,waitQuiet,has,check})=>{
    f.holdActivity();
    await load();
    await native(false);
    const oldResponse=f.release, count=f.count("activity");
    f.holdActivity();
    f.finish(f.add("切回时出现的未读.docx","reviewing"),"completed",true);
    await native(true);
    oldResponse();
    await until(()=>f.count("activity")>count,"迟到响应之后重新发起前台查询");
    await waitQuiet();
    check(await page.evaluate(()=>window.tourOpens===0),"切回前发出的空清单在前台才返回，等待新回执期间仍保持静默。");
    f.release();
    await has("activity-name","切回时出现的未读");
    await waitQuiet();
    check(await page.evaluate(()=>window.tourOpens===0) && !f.count("read"),"前台新快照到达后正确保留未读。");
  },{deferNative:true});
  report.complete=true;
} finally {
  await browser.close();
  writeReport();
  console.log("Report",out);
  if (!report.passed) process.exitCode=1;
}
