// node tests/guide_coverage.mjs <playwright-package> <chromium-executable> <new-output-directory>
// Offline only. Synthetic full_review_ui data, scopeReply contract and guide_paths layout checks.
import assert from "node:assert/strict";
import {mkdirSync,mkdtempSync,rmSync,writeFileSync} from "node:fs";
import {createRequire} from "node:module";
import {tmpdir} from "node:os";
import {join,resolve} from "node:path";
import {fileURLToPath} from "node:url";
import {scopeReply} from "./coverage_fixture.mjs";

const {chromium} = createRequire(import.meta.url)(process.argv[2] || "playwright");
const root = fileURLToPath(new URL("../papercheck/frontend/",import.meta.url));
const output = process.argv[4] ? resolve(process.argv[4]) : mkdtempSync(join(tmpdir(),"pc-coverage-guide-"));
if (process.argv[4]) mkdirSync(output); // Fail closed on collisions. Preserve evidence of earlier runs.
const home = mkdtempSync(join(output,".browser-"));
const origin = "https://guide-coverage.test";
const profile = {configured:true,modelConfigId:"session-"+"b".repeat(32),model:"offline-XQ9",host:"model-XQ9.test",remote:true};
const projectId = "p";
const task = (taskId,extra={}) => ({projectId,taskId,originalName:"样本-XQ9-"+taskId+".docx",format:"docx",
  documentVersion:"version-"+taskId,sequence:1,status:"queued",modelCallLimit:"all",modelConfigId:profile.modelConfigId,
  modelIdentity:profile,reviewMode:"ai-only",thinkingMode:"service",createdAt:"2026-12-29T09:00:00Z",...extra});
const plain = task("plain"), excel = task("excel"), stale = task("stale");
const book = "账表-XQ9.xlsx";
excel.materials = {kind:"files",main:excel.originalName,groupId:"g",index:1,count:1,fingerprint:"pair",
  files:[excel.originalName,book].map(path => ({path,size:10}))};
const gap = {path:book,location:"明细!C6",reason:"公式缓存缺失"};
const excluded = {path:book,location:"明细!第 8 行",reason:"隐藏行"};
const warning = {path:book,location:"明细",reason:"本次包含隐藏行"};
const sources = [{location:"表 2 第 5 行",text:"<em>主稿-XQ9 150</em>"},{location:"明细!G13",text:"佐证-XQ9 151"}];
const relation = {id:"R13",group:"relation",location:"表 2 第 5 行 ↔ 明细!G13",reason:"片段回执不完整",
  attempts:3,batch:2,status:"pending",diagnostic:"trace-XQ9",parts:2,confirmedParts:1,sources,
  receipts:[{id:"receipt-A",status:"confirmed",batch:2,evidence:["A","B"]},{id:"receipt-B",status:"pending",batch:3}]};
const confirmed = (group,n) => Array.from({length:n},(_,i) =>
  ({id:group+(i+1),group,status:"confirmed",location:"第 "+(i+1)+" 行"}));
const total = (n,c=n) => ({total:n,read:n,sent:n,returned:n,confirmed:c});
const complete = {status:"complete",calls:4,groups:{main:total(28),material:total(1),relation:total(2),synthesis:total(1)},
  items:[...confirmed("main",28),...confirmed("material",1),...confirmed("relation",2),...confirmed("synthesis",1)]};
const review = {...complete,status:"partial",groups:{...complete.groups,relation:total(2,0),recheck:total(1,0)},
  items:[...complete.items.filter(x=>x.group!=="relation"),relation,{...relation,id:"R14",location:"另一处配对"},
    {id:"C1",group:"recheck",status:"recheck",reason:"按批次复核"}],
  gaps:[gap],excluded:[excluded],warnings:[warning],candidates:[
    {status:"admitted",index:1,batch:1,locations:["第 1 章"],reason:"初核通过"},
    {status:"rejected",index:2,batch:2,locations:["明细!C13","表 2 第 5 行"],reason:"数字未核实"}]};
const issue = {id:"01",reason:"本轮记录-XQ9 中数字需要核实。",severity:"Warning",directions:["semantic"],category:"人数",
  source:{locationId:"L1",positionText:sources[0].location,excerpt:sources[0].text},related:[]};
const partial = task("partial",{status:"partial",resultId:"saved",fullReview:true,
  coverage:{modelReview:{status:"partial",calls:4},fullReview:review}});
const old = task("old",{reviewMode:undefined,thinkingMode:undefined,status:"completed",resultId:"legacy",modelCallLimit:24,coverage:{modelReview:{status:"completed",calls:1}}});
const history = [old,plain,stale,excel,partial];
const actions = [], errors = [], tours = [], screenshots = [], requests = [];
let expected = [], fault = true;
const expect = (...ops) => {assert.deepEqual(expected,[]);expected=ops;};
async function routeFixture(route) {
  const req = route.request(), {origin:host,pathname:path,searchParams:q} = new URL(req.url());
  assert.equal(host,origin);
  assert.doesNotMatch(decodeURIComponent(req.url()),/draft-secret|XQ9/);
  const reply = (json,status=200) => route.fulfill({status,json});
  if (path.startsWith("/api/") && path!=="/api/reviews/activity") requests.push(path);
  if (req.method()==="GET") {
    if (path==="/" || /^\/[\w-]+\.(css|js)$/.test(path))
      return route.fulfill({path:join(root,path==="/" ? "index.html" : path.slice(1))});
    if (path==="/api/projects") return reply({projects:[{projectId,name:"演示-XQ9"}]});
    if (path==="/api/health") return reply({version:"test"});
    if (path==="/api/model/capability") return reply(profile);
    if (path==="/api/reviews/activity") return reply({active:[],unread:[],tourSeen:true});
    if (path==="/api/projects/p/history") return reply({history});
    const row = history.find(t => t.resultId && path==="/api/reviews/"+t.taskId+"/results/"+t.resultId);
    assert.ok(row,path);
    assert.equal(q.get("projectId"),projectId);
    assert.equal(q.get("tier"),"strict");
    return reply({...row,header:{tier:"strict",originalName:row.originalName,checkedScope:row.coverage},
      findings:row===partial ? [issue] : []});
  }
  assert.equal(req.method(),"POST");
  const body = req.postDataJSON();
  assert.equal(body.projectId,projectId);
  if (path==="/api/chat/list") {
    assert.deepEqual(body,{projectId,taskId:partial.taskId,documentVersion:partial.documentVersion,
      resultId:partial.resultId,findingId:issue.id,modelConfigId:profile.modelConfigId});
    return reply({...body,turns:[],plan:{...profile,ready:true,confirm:false,thinkingMode:"service",
      grant:"fixture",files:[partial.originalName,book],reviewCalls:4,chatCalls:0,maxCalls:6}});
  }
  const op = path==="/api/reviews/coverage" ? body.action : path.split("/").at(-1);
  assert.equal(path,"/api/reviews/"+(["manual","repair"].includes(op) ? "coverage" : op));
  assert.equal(op,expected.shift(),"Unapproved request "+op);
  actions.push(op);
  if (op==="scope") {
    const base = scopeReply(history,body,op);
    if (body.taskId==="stale" && fault) {
      fault=false;
      return reply({error:{message:"文件清点失败，请重新清点。"}},409);
    }
    if (body.taskId!=="excel") return reply(base);
    const hidden = body.includeHidden;
    return reply({...base,includeHidden:hidden,fingerprint:base.fingerprint+"-"+hidden,
      files:base.files.map(f => f.role==="main" ? {...f,tables:["表 1","表 2"],rows:16,cells:105} :
        {...f,sheets:["明细"],rows:hidden ? 16 : 15,cells:105,items:[{id:"M13",location:"明细!A13:G13",cells:["G13"]}]}),
      gaps:[gap],excluded:hidden ? [] : [excluded],warnings:hidden ? [warning] : []});
  }
  if (op==="start") {
    const row = history.find(r=>r.taskId===body.taskId);
    assert.equal(row.taskId,"repair");
    return reply(Object.assign(row,{status:"completed",resultId:"saved-repair",sequence:7,
      coverage:{modelReview:{status:"completed",calls:4},fullReview:complete}}));
  }
  assert.equal(body.taskId,partial.taskId);
  assert.equal(body.documentVersion,partial.documentVersion);
  assert.equal(body.resultId,partial.resultId);
  if (op==="manual") {
    assert.deepEqual(body.ids,["R14"]);
    assert.ok(!body.modelConfigId);
    review.items.find(r=>r.id==="R14").status="manual";
    return reply(review);
  }
  assert.equal(op,"repair");
  assert.deepEqual(body.ids,["R13"]);
  assert.equal(body.modelConfigId,profile.modelConfigId);
  const repaired = task("repair",{repairOf:partial.taskId,fullReview:true});
  history.push(repaired);
  return reply(repaired);
}

const wide = {width:1240,height:820}, compact = {width:740,height:500}, narrow = {width:375,height:560};
let browser,page,passed=false;
try {
  browser = await chromium.launch({headless:true,executablePath:process.argv[3] || undefined,downloadsPath:home,
    env:{HOME:home,TMPDIR:home,PATH:"/usr/bin:/bin"},
    args:["--no-proxy-server","--use-mock-keychain","--password-store=basic","--disable-notifications",
      "--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND"]});
  const context = await browser.newContext({offline:true,serviceWorkers:"block",locale:"zh-CN",timezoneId:"Asia/Shanghai",
    reducedMotion:"reduce",viewport:wide});
  await context.route("**/*",route => routeFixture(route).catch(e => {errors.push(e.stack);return route.abort();}));
  page = await context.newPage();
  page.setDefaultTimeout(4800);
  page.on("pageerror",e=>errors.push(e.stack));
  for (const event of ["download","popup","filechooser"]) page.on(event,()=>errors.push("unexpected "+event));
  await page.addInitScript(id => sessionStorage.setItem("papercheck.profile",id),profile.modelConfigId);
  const el = id => page.locator("#"+id);
  const click = id => el(id).click();
  const has = (id,hasText) => el(id).filter({hasText}).waitFor();
  const hidden = id => el(id).waitFor({state:"hidden"});
  const esc = () => page.keyboard.press("Escape");
  const focused = async id => assert.ok(await el(id).evaluate(e=>e===document.activeElement),"focus "+id);
  const shot = async name => {
    const file = name+".png";
    await page.screenshot({path:join(output,file)});
    screenshots.push(file);
  };
  const original = scope => page.evaluate(key => {
    const field = id => document.getElementById(id), dialog=field(key+"-dialog");
    return {open:dialog.open,hidden:field("scope-hidden").checked,kind:field("coverage-kind").value,
      query:field("coverage-query").value,actions:field("coverage-actions").hidden,
      command:field("inspect-input").value,range:field("coverage-range").textContent,
      details:[...dialog.querySelectorAll("details")].map(d=>d.open),note:field("coverage-action-note").textContent,
      scroll:[dialog,...dialog.querySelectorAll("#scope-body,#coverage-items,#inspect-content")].map(e=>[e.scrollTop,e.scrollLeft])};
  },scope);
  async function guide(scope,name,{stop=false,capture=[],started=false}={}) {
    const button = "btn-tour-"+scope, layer=el("tour-layer"), seen=[], copy=[];
    if (!started) await el(button).scrollIntoViewIfNeeded();
    const before = await original(scope), n = requests.length;
    if (!started) await click(button);
    await layer.waitFor();
    for (let i=0;i<25;i++) {
      const data = await layer.evaluate(async host=>{
        await new Promise(requestAnimationFrame);
        const byId = id=>document.getElementById(id), target=Onboarding.target();
        if (!target) return {error:"Missing active highlight",context:host.dataset.context};
        const card=byId("tour-card"), box=card.getBoundingClientRect(), r=byId("tour-focus").getBoundingClientRect();
        const targetBox=target.getBoundingClientRect(), text=byId("tour-copy");
        const inside=b=>b.x>=-1 && b.y>=31 && b.right<=innerWidth+1 && b.bottom<=innerHeight+1 && b.width>0 && b.height>0;
        const intersects=(a,b)=>Math.min(a.right,b.right)-Math.max(a.left,b.left)>1 &&
          Math.min(a.bottom,b.bottom)-Math.max(a.top,b.top)>1;
        const hit=b=>{const rect=b.getBoundingClientRect();return inside(rect) &&
          b.contains(document.elementFromPoint(rect.x+rect.width/2,rect.y+rect.height/2));};
        const blocked = "#scope-confirm,#scope-hidden-option,#scope-hidden,#scope-cancel,#scope-reload,"+
          "#coverage-repair,#coverage-do-action,#coverage-cancel-action,"+
          "#coverage-items article button,#inspect-query [type=submit]";
        const focus=document.activeElement;
        return {key:host.dataset.target,context:host.dataset.context || host.dataset.tourContext,
          owner:host.closest("dialog")?.id,last:byId("tour-next").dataset.last==="true",copy:text.innerText,
          direct:host.dataset.direct==="true",control:target.id,blocked:target.matches(blocked)||!!target.querySelector(blocked),
          center:[r.x+r.width/2,r.y+r.height/2],checks:{card:inside(box),highlight:inside(r),active:card.contains(focus),
            real:target.isConnected && !target.disabled && !target.closest("[hidden]"),aligned:intersects(r,targetBox),
            clear:!intersects(r,box),controls:[...card.querySelectorAll("button:not([hidden])")].every(hit),
            textFits:text.scrollWidth<=text.clientWidth+1}};
      });
      assert.equal(data.context,scope,JSON.stringify(data));
      assert.equal(data.owner,scope+"-dialog");
      assert.ok(Object.values(data.checks).every(Boolean),name+" "+JSON.stringify(data));
      assert.doesNotMatch(data.copy,/XQ9|draft-secret|receipt-A/);
      assert.ok(!seen.includes(data.key),"Guide stalled at "+data.key);
      seen.push(data.key);
      copy.push(data.copy);
      if (capture.includes(data.key) || capture.includes(i)) await shot(name+"-"+data.key);
      if (data.blocked) {
        assert.equal(data.direct,false,data.key+" should be shielded");
        await page.mouse.click(...data.center);
        assert.equal(await layer.getAttribute("data-target"),data.key);
        assert.equal(requests.length,n);
      }
      if (scope==="coverage" && !before.actions) {
        const rect = await el("coverage-do-action").boundingBox();
        await page.mouse.click(rect.x+rect.width/2,rect.y+rect.height/2);
        assert.equal(await layer.getAttribute("data-target"),data.key);
        assert.ok(await el("coverage-actions").isVisible());
        assert.equal(requests.length,n);
      }
      if (i===0) {
        await page.keyboard.press("Tab");
        assert.ok(await page.evaluate(()=>document.getElementById("tour-card").contains(document.activeElement) ||
          Onboarding.target().contains(document.activeElement)));
        await page.keyboard.press("Shift+Tab");
      }
      if (stop && (i===1||data.last)) {await esc();break;}
      await el("tour-next").press("Enter");
      if (data.last) break;
    }
    await hidden("tour-layer");
    await focused(button);
    assert.deepEqual(await original(scope),before,name+" changed underlying selection or draft");
    assert.deepEqual(requests.slice(n),[],name+" caused requests");
    assert.deepEqual(errors,[]);
    tours.push({name,scope,viewport:page.viewportSize(),steps:seen});
    return {seen,copy:copy.join("\n"),text:Object.fromEntries(seen.map((key,i)=>[key,copy[i]]))};
  }

  // Only a user click on the real highlighted opener should bring up the nested guide.
  async function follow(area) {
    const target="coverage-"+area+"-open", layer=el("tour-layer"), n=requests.length;
    await click("btn-tour");
    await layer.waitFor();
    for (let i=0;i<30 && await layer.getAttribute("data-target")!==target;i++) {
      assert.equal(await layer.getAttribute("data-context"),area);
      assert.equal(await el("tour-next").getAttribute("data-last"),"false",target);
      await el("tour-next").press("Enter");
    }
    assert.equal(await layer.getAttribute("data-target"),target);
    assert.equal(await layer.getAttribute("data-direct"),"true");
    assert.ok(await el(target).evaluate(e=>Onboarding.target()===e));
    await click(target);
    await page.locator('#tour-layer[data-context="coverage"][data-target="coverage-counts"]').waitFor();
    assert.deepEqual(requests.slice(n),[]);
  }
  const confirmation=async (name,stop=false)=>{
    const result=await guide("coverage",name,{stop,capture:["coverage-action-note"]});
    assert.deepEqual(result.seen,["coverage-action-note","coverage-cancel-action"]);
    assert.match(result.copy,/转人工/);
    assert.match(result.copy,/费用|计费/);
    for (const id of ["coverage-tools","coverage-items"]) assert.ok(await el(id).evaluate(e=>e.inert));
  };

  const row=t=>page.locator('.history-item[data-task="'+t.taskId+'"] > button');
  const openHistory=async t=>{
    await page.setViewportSize(wide);
    await click("btn-history-home");
    await row(t).click();
    await has("results-file",t.originalName);
  };
  const scopeFor=async t=>{
    expect("scope");
    await row(t).click();
    await el("scope-dialog").waitFor();
    if (t!==stale) await has("scope-body","份主稿");
    else await has("scope-message","清点失败");
  };
  await page.goto(origin);
  await page.evaluate(()=>document.documentElement.style.setProperty("--window-inset","32px"));
  await has("model-state-text",profile.model);
  await click("btn-history-home");
  await scopeFor(plain);
  assert.ok(await el("scope-hidden-option").isHidden());
  const simple=await guide("scope","01-plain",{capture:[0]});
  assert.ok(!simple.seen.some(x=>x.includes("hidden")));
  assert.ok(simple.seen.includes("scope-files") && simple.seen.includes("scope-confirm"));
  await esc();
  await hidden("scope-dialog");

  await scopeFor(stale);
  assert.ok(await el("scope-confirm").isDisabled());
  const errorSteps=await guide("scope","02-scope-error",{capture:["scope-reload"]});
  assert.ok(errorSteps.seen.includes("scope-reload") && !errorSteps.seen.includes("scope-confirm"));
  expect("scope");
  await click("scope-reload");
  await has("scope-body","份主稿");
  await click("scope-cancel");
  await hidden("scope-dialog");

  await scopeFor(excel);
  await has("scope-body",gap.reason);
  await el("scope-body").locator("section details summary").click();
  await has("scope-body","明细!A13:G13");
  assert.ok(!(await el("scope-hidden").isChecked()));
  await guide("scope","03-esc",{stop:true});
  const hiddenSteps=await guide("scope","04-excel",{capture:["scope-hidden","scope-hidden-option","scope-confirm"]});
  assert.match(hiddenSteps.copy,/隐藏/);
  for (const k of ["scope-gaps","scope-excluded","scope-hidden-option","scope-confirm"]) assert.ok(hiddenSteps.seen.includes(k),k);
  assert.ok(!(await el("scope-hidden").isChecked()));
  expect("scope");
  await el("scope-hidden").check();
  await has("scope-body",warning.reason);
  await page.setViewportSize(narrow);
  const allowed=await guide("scope","05-narrow-excel",{capture:["scope-warnings","scope-hidden-option",0]});
  assert.ok(allowed.seen.includes("scope-warnings") && !allowed.seen.includes("scope-excluded"));
  assert.ok(await el("scope-hidden").isChecked());
  await click("scope-cancel");
  await hidden("scope-dialog");
  assert.deepEqual(actions,["scope","scope","scope","scope","scope"]);

  await openHistory(partial);
  await has("coverage-results","待补查 2 项");
  await has("coverage-results","读取缺口 1 处");
  await page.locator("#findings-body .inspect-open").click();
  await has("inspect-selection",profile.model);
  assert.equal(requests.filter(p=>p==="/api/chat/list").length,1);
  const input=el("inspect-input"), n=requests.length;
  await input.fill("draft-secret 尚未提交");
  const inspection=await guide("inspect","06-inspect",{capture:["inspect-submit"]});
  assert.deepEqual(inspection.seen,["inspect-chat","inspect-evidence","inspect-jump","inspect-why",
    "inspect-scope","inspect-trace","inspect-menu","inspect-model","inspect-input","inspect-submit"]);
  assert.match(inspection.copy,/不会发起模型请求/);
  assert.match(inspection.copy,/发送会调用 AI/);
  await input.fill("/scope");
  await input.press("Enter");
  await has("inspect-content","核查范围");
  await input.fill("/repair");
  await input.press("Enter");
  await has("inspect-status",/请选择|命令/);
  assert.deepEqual(requests.slice(n),[],"Read-only commands must not trigger repair");
  await esc();
  await hidden("inspect-dialog");

  await click("btn-back-to-status");
  await follow("status");
  await has("coverage-items",relation.location);
  assert.ok(await el("coverage-repair").isHidden());
  assert.equal(await el("coverage-items").locator("article button").count(),0);
  const readonly=await guide("coverage","07-progress",{capture:[0,"coverage-range"],started:true});
  assert.ok(!readonly.seen.includes("coverage-repair"));
  assert.match(readonly.copy,/只读|只能查看/);
  await esc();
  await hidden("coverage-dialog");
  await openHistory(partial);
  await follow("results");
  await guide("coverage","08-results",{started:true,stop:true});
  await has("coverage-counts","逐项确认");
  await has("coverage-items","重试 2 次");
  const items=el("coverage-items"), kind=el("coverage-kind"), query=el("coverage-query");
  const choose=async (value,text)=>{
    await kind.selectOption(value);
    await has("coverage-items",text);
  };
  await query.fill("R13");
  await items.getByText("查看对照原文",{exact:true}).click();
  await items.getByText("查看分段回执",{exact:true}).click();
  await has("coverage-items","receipt-B");
  const pair=items.locator(".coverage-pair .coverage-source");
  assert.deepEqual(await pair.allTextContents(),sources.map(s=>s.text));
  assert.equal(await items.locator("em").count(),0);
  await shot("08-originals");
  await guide("coverage","09-esc",{stop:true});
  const detail=await guide("coverage","10-pair",{capture:["coverage-repair","coverage-item-manual","coverage-source",
    "coverage-item-repair","coverage-receipts"]});
  assert.match(detail.text["coverage-counts"],/逐项确认/);
  assert.match(detail.text["coverage-kind"],/读取缺口/);
  assert.match(detail.text["coverage-item-repair"],/另存/);
  assert.match(detail.text["coverage-item-manual"],/人工/);
  assert.match(detail.text["coverage-repair"],/全部/);
  assert.match(detail.text["coverage-source"],/对照/);
  assert.match(detail.text["coverage-receipts"],/片/);
  assert.equal(await query.inputValue(),"R13");
  assert.equal(await items.locator("details[open]").count(),2);
  await page.setViewportSize(narrow);
  await guide("coverage","11-narrow",{capture:[0,"coverage-query","coverage-source","coverage-repair"]});
  for (const id of ["coverage-dialog","coverage-items"]) {
    assert.ok(await el(id).evaluate(e=>e.scrollWidth<=e.clientWidth+1),id+" overflow");
  }
  await page.setViewportSize(compact);
  await guide("coverage","12-compact",{capture:["coverage-kind"]});
  await page.setViewportSize(wide);

  for (const [value,text,hint] of [["main","已核对",/主稿/],["material","已核对",/佐证/],["relation",relation.location,/对应|对照/],
      ["synthesis","全文前后对照",/综合/],["recheck","已安排复核",/再次|复核/],["excluded","隐藏行",/排除/],
      ["warnings","本次包含隐藏行",/提醒/],["candidates","数字未核实",/过滤/]]) {
    await choose(value,text);
    if (value==="main") {
      await click("coverage-next");
      await has("coverage-range","26–28");
    }
    const item=await guide("coverage","13-"+value,{capture:value==="candidates" ? [1] : []});
    assert.match(item.text["coverage-kind"],hint);
    assert.equal(item.seen.includes("coverage-item-repair"),value==="relation");
  }
  await choose("missing",gap.reason);
  await query.fill("draft-secret");
  await has("coverage-items","没有匹配");
  await guide("coverage","14-empty");
  await query.fill("R13");
  await click("coverage-repair");
  await has("coverage-action-note","全部 2 个");
  await has("coverage-action-note","费用");
  await shot("15-repair-all");
  await confirmation("15-review-all",true);
  await esc();
  await hidden("coverage-actions");
  assert.equal(await query.inputValue(),"R13");
  await query.fill("R14");
  await items.getByRole("button",{name:"转人工核实"}).click();
  await has("coverage-action-note","另一处配对");
  await has("coverage-do-action","确认转人工");
  await shot("16-manual-confirm");
  await confirmation("16-review-manual");
  expect("manual");
  await click("coverage-do-action");
  await has("coverage-action-note","已转人工");
  assert.equal(await kind.inputValue(),"manual");
  await has("coverage-items","待人工核实");
  const manual=await guide("coverage","17-manual",{capture:[1]});
  assert.match(manual.text["coverage-kind"],/人工/);
  assert.ok(!manual.seen.includes("coverage-item-repair"));
  await choose("missing",relation.location);
  await items.getByRole("button",{name:"只补查这一项"}).click();
  await has("coverage-action-note",relation.location);
  await has("coverage-action-note","另存");
  await shot("18-repair-one");
  await page.setViewportSize(narrow);
  await confirmation("18-narrow-confirm");
  await page.setViewportSize(wide);
  await confirmation("18-review-one");
  expect("repair","start");
  await click("coverage-do-action");
  await has("coverage-results","自动核查完成");
  await click("coverage-results-open");
  await has("coverage-items","已核对");
  assert.ok(await el("coverage-repair").isHidden());
  await guide("coverage","19-complete");
  await esc();
  await hidden("coverage-dialog");
  await openHistory(old);
  await has("review-mode","逐项核验情况未知");
  assert.ok(await el("coverage-results").isHidden());
  assert.deepEqual(actions,["scope","scope","scope","scope","scope","manual","repair","start"]);
  assert.deepEqual(expected,[]);
  assert.deepEqual(errors,[]);
  assert.equal(await page.locator("dialog[open],#tour-layer:not([hidden]),[inert]").count(),0);
  passed=true;
  console.log("PASS coverage guide",tours.length,"walkthroughs",screenshots.length,"screenshots",output);
} catch(error) {
  await page?.screenshot({path:join(output,"failure.png")}).catch(()=>{});
  console.error({output,errors,actions,last:tours.at(-1)});
  throw error;
} finally {
  writeFileSync(join(output,"coverage-report.json"),JSON.stringify({passed,tours,actions,errors,screenshots},null,2)+"\n");
  await browser?.close();
  rmSync(home,{recursive:true,force:true});
}
