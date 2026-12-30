// node tests/coverage_decision_ui.mjs <playwright-package> <chromium> [new output directory]
// Real workbench HTML in an isolated offline context. Every operation is explicitly expected.
import assert from "node:assert/strict";
import {mkdirSync,mkdtempSync,rmSync,writeFileSync} from "node:fs";
import {createRequire} from "node:module";
import {tmpdir} from "node:os";
import {join,resolve} from "node:path";
import {fileURLToPath} from "node:url";

const {chromium}=createRequire(import.meta.url)(process.argv[2] || "playwright");
const frontend=fileURLToPath(new URL("../papercheck/frontend/",import.meta.url));
const out=process.argv[4] ? resolve(process.argv[4]) : mkdtempSync(join(tmpdir(),"pc-human-"));
if (process.argv[4]) mkdirSync(out);
const home=mkdtempSync(join(out,".browser-")), origin="https://decision.test";
const wide={width:1250,height:845}, compact={width:740,height:500}, narrow={width:375,height:560};
const main=Array.from({length:827},(_,i)=>({id:"U"+(i+1),group:"main",status:"confirmed",
  location:"第 "+(i+1)+" 段",sources:[{location:"第 "+(i+1)+" 段",text:i===1?"摘要合计 118 人。":
    i===826?"末段合计 108 人。":i===2?"<em>看作原文</em>":"合成位置 "+(i+1)}]}));
const row={group:"relation",status:"manual",location:"示例工作表!A2:C2",attempts:0,id:"R1_2",
  reason:"对应关系待确认",possible:["U2","U827"],sources:[{location:"工作表!A2:C2",text:"安全性分析集，合计 108 人。"}]};
const review={status:"partial",calls:1,groups:{main:{total:827,read:827,sent:827,returned:827,confirmed:827},
  relation:{total:2,read:2,sent:0,returned:0,confirmed:0},recheck:{total:1,read:1,sent:1,returned:1,confirmed:0}},
  items:[...main,row,{...row,id:"R1_1",location:"示例工作表!A3:C3",possible:[],sources:[{location:"工作表!A3:C3",text:"入组人数 118 人"}]},
    {id:"C1_1",group:"recheck",attempts:1,status:"manual",location:"第 3 段",reason:"引文有歧义",sources:main[2].sources}]};
const task={projectId:"p",taskId:"test",resultId:"saved",status:"partial",documentVersion:"v1",sequence:1,
  originalName:"演示稿.docx",format:"docx",createdAt:"2026-12-29T09:27:14Z",modelCallLimit:"all",
  reviewMode:"ai-only",thinkingMode:"service",modelConfigId:"session-"+("c".repeat(32)),fullReview:true,
  coverage:{fullReview:review,modelReview:{status:"partial",calls:1}}};
const errors=[],actions=[],checks=[],shots=[],requests=[];
let expected=null, mode="", browser,page,passed=false;
const set=(action,id,decision,mainId="",manualRevision="")=>{
  assert.equal(expected,null);
  expected={action,ids:[id],decision,mainId,manualRevision,projectId:"p",taskId:"test",documentVersion:"v1",resultId:"saved"};
};
async function routeHandler(route) {
  const req=route.request(),url=new URL(req.url()), path=url.pathname;
  const reply=(json,status=200)=>route.fulfill({json,status});
  assert.equal(url.origin,origin);
  if (!path.startsWith("/api/")) {
    assert.match(path,/^\/(?:[\w-]+\.(?:css|js))?$/);
    return route.fulfill({path:join(frontend,path==="/"?"index.html":path.slice(1))});
  }
  if(path!=="/api/reviews/activity") requests.push(path);
  if(req.method()==="GET"){
    if(path==="/api/health")return reply({version:"fixture"});
    if(path==="/api/model/capability")return reply({configured:false});
    if(path==="/api/projects")return reply({projects:[{projectId:"p",name:"合成项目"}]});
    if(path==="/api/projects/p/history")return reply({history:[task]});
    if(path==="/api/reviews/activity")return reply({active:[],unread:[],tourSeen:true});
    if(path==="/api/reviews/test/results/saved")return reply({...task,findings:[],
      header:{originalName:task.originalName,tier:url.searchParams.get("tier"),checkedScope:task.coverage}});
    assert.fail(path);
  }
  assert.equal(path,"/api/reviews/coverage");
  const b=req.postDataJSON();assert.deepEqual(b,expected);expected=null;
  actions.push({...b,mode});
  if(mode==="stale") return reply({error:{message:"人工核对记录已更新，请重新打开。"}},409);
  if(mode==="malformed")return reply({items:[{...row,manualReview:{decision:"reviewed",revision:"wrong",mainId:""}}]});
  if(mode==="delayed") await new Promise(done=>setTimeout(done,230));
  const item=review.items.find(i=>i.id===b.ids[0]);
  if(b.action==="undo")delete item.manualReview;
  else item.manualReview={decision:b.decision,mainId:b.mainId,at:"2026-12-29T11:12:13Z",revision:"v"+actions.length};
  return reply(review);
}
try {
  browser=await chromium.launch({headless:true,executablePath:process.argv[3]||undefined,downloadsPath:home,
    env:{HOME:home,TMPDIR:home,PATH:"/usr/bin:/bin"},args:["--use-mock-keychain","--password-store=basic",
      "--disable-notifications","--no-proxy-server","--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND"]});
  const ctx=await browser.newContext({offline:true,serviceWorkers:"block",locale:"zh-CN",viewport:wide,timezoneId:"Asia/Shanghai"});
  await ctx.route("**/*",r=>routeHandler(r).catch(e=>{errors.push(e.stack);return r.abort()}));
  page=await ctx.newPage();
  page.setDefaultTimeout(5000);
  page.on("pageerror",e=>errors.push(e.stack));
  for(const e of ["download","popup","filechooser"])page.on(e,()=>errors.push("unexpected "+e));
  const el=id=>page.locator("#"+id),click=id=>el(id).click(),has=(id,hasText)=>el(id).filter({hasText}).waitFor(),
    shot=async name=>{const f=name+".png";await page.screenshot({path:join(out,f)});shots.push(f)},
    entry=id=>page.locator('[data-receipt-id="'+id+'"]'),
    act=(id,action)=>entry(id).locator('[data-coverage-action="'+action+'"]'),
    kind=el("coverage-kind"), start=async()=>{
      await page.goto(origin);await page.evaluate(()=>document.documentElement.style.setProperty("--window-inset","32px"));
      await click("btn-history-home");await page.locator('.history-item[data-task="test"] > button').click();
      await has("results-file","演示稿.docx");
    };
  const guide=async required=>{
    const n=actions.length;
    await click("btn-tour-coverage");await el("tour-layer").waitFor();
    const seen=[];
    for(let n=0;n<24;n++){
      const s=await page.evaluate(()=>{
        const l=document.querySelector("#tour-layer"),c=document.querySelector("#tour-card").getBoundingClientRect();
        const t=Onboarding.target().getBoundingClientRect(),mark=document.querySelector("#tour-focus").getBoundingClientRect();
        const hit=document.elementFromPoint(t.x+t.width/2,t.y+t.height/2);
        return {id:l.dataset.target,guarded:hit?.id==="tour-focus",direct:l.dataset.direct,
          visible:c.x>=-1&&c.y>=31&&c.right<=innerWidth+1&&c.bottom<=innerHeight+1&&mark.y>=31&&mark.bottom<=innerHeight+1,
          last:document.querySelector("#tour-next").dataset.last==="true"};
      });
      assert.ok(s.visible && s.guarded && s.direct==="false",JSON.stringify(s));
      seen.push(s.id);
      if (s.id===required)await shot("引导-"+required+"-"+page.viewportSize().width);
      await el("tour-next").press("Enter");
      if(s.last)break;
    }
    assert.ok(seen.includes(required),seen);assert.equal(actions.length,n);
    await el("tour-layer").waitFor({state:"hidden"});
    checks.push("guided "+required+" "+page.viewportSize().width);
  };
  const fit=async()=>assert.ok(await page.evaluate(()=>["coverage-dialog","coverage-items","coverage-tools"]
      .every(id=>{const e=document.getElementById(id);return e.scrollWidth<=e.clientWidth+1})));
  await start();await has("coverage-results","待人工 3 项");await has("coverage-results","对照关系 0/2");
  await click("coverage-results-open");await has("coverage-items",row.location);
  assert.doesNotMatch(await entry("R1_2").innerText(),/R1_2|U827/);
  await has("coverage-items","第 827 段");
  assert.equal(await kind.inputValue(),"manual");
  assert.equal(await kind.locator("option[value=reviewed]").count(),0);
  await guide("coverage-choose");await act("R1_2","choose").click();
  const current=entry("R1_2"), select=current.locator("select"), search=current.locator("input");
  assert.equal(await select.inputValue(),"");
  for(const key of ["matched","different"]) assert.ok(await act("R1_2",key).isDisabled());
  assert.equal(await current.locator("em,b").count(),0);
  await has("coverage-items","100 / 827");
  await act("R1_2","more").click();await has("coverage-items","200 / 827");
  await select.selectOption("U3");await has("coverage-items","<em>看作原文</em>");assert.equal(await current.locator("em").count(),0);
  await search.fill("不存在的选项");assert.ok(await act("R1_2","different").isDisabled());
  await search.fill("末段合计");await select.selectOption("U827");
  await has("coverage-items","末段合计 108 人。");assert.equal(await current.locator(".coverage-pair").innerText().then(s=>s.includes("安全性分析集，合计 108 人。")),true);
  await shot("01-选择两侧原文");checks.push("no preselected target, inert text only, search and long lists");
  await guide("coverage-select-main");assert.equal(await select.inputValue(),"U827");
  for(const viewport of [compact,narrow]){
    await page.setViewportSize(viewport);await fit();await guide("coverage-select-main");
    await act("R1_2","matched").click();await has("coverage-action-note","两处一致");
    await guide("coverage-action-note");await shot("确认态-"+viewport.width);
    assert.ok(await el("coverage-do-action").evaluate(e=>{const r=e.getBoundingClientRect();return r.bottom<=innerHeight && r.top>=32 && e.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2));}));
    await page.keyboard.press("Escape");assert.equal(await select.inputValue(),"U827");
  }
  await page.setViewportSize(wide);assert.equal(actions.length,0);
  await search.fill("第 2 段");assert.equal(await select.inputValue(),"");
  await select.selectOption("U2");await has("coverage-items","摘要合计 118 人");
  const confirm=async()=>{await act("R1_2","different").click();await has("coverage-do-action","确认保存")};
  await confirm();await click("coverage-cancel-action");assert.equal(actions.length,0);checks.push("cancel preserved both sides");
  for(const fault of ["stale","malformed"]){
    mode=fault;await confirm();set("confirm","R1_2","different","U2");await click("coverage-do-action");
    await has("coverage-action-note",fault==="stale"?"记录已更新":"不符");
    assert.equal(await kind.inputValue(),"manual");assert.equal(await select.inputValue(),"U2");
    assert.equal(await kind.locator("option[value=reviewed]").count(),0);
  }
  checks.push("stale and malformed response preserve original state");
  mode="delayed";await confirm();set("confirm","R1_2","different","U2");
  await el("coverage-do-action").dblclick({delay:20});
  await has("coverage-action-note","已保存人工核对");mode="";
  assert.equal(actions.length,3);assert.equal(await kind.inputValue(),"reviewed");
  await has("coverage-items","存在差异");await has("coverage-results","人工已核对 1 项");
  await has("coverage-results","待人工 2 项");await has("coverage-results","对照关系 0/2");
  await entry("R1_2").getByText("查看对照原文",{exact:true}).click();
  await has("coverage-items","摘要合计 118 人");await shot("02-人工已核对");await guide("coverage-undo");
  checks.push("one write on double-click, separated counts, original AI status unchanged");
  await start();await has("coverage-results","人工已核对 1 项");await click("btn-back-to-status");
  await click("coverage-status-open");await kind.selectOption("reviewed");
  await has("coverage-items","存在差异");assert.equal(await el("coverage-items").locator("button").count(),0);
  await kind.selectOption("manual");assert.equal(await el("coverage-items").locator("button").count(),0);
  await click("coverage-close");await click("btn-view-results");await click("coverage-results-open");
  checks.push("reopened history and read-only progress");
  await kind.selectOption("reviewed");await act("R1_2","undo").click();await click("coverage-cancel-action");
  assert.equal(actions.length,3);await act("R1_2","undo").click();await has("coverage-do-action","确认撤销");
  set("undo","R1_2","different","U2","v3");await click("coverage-do-action");
  await has("coverage-action-note","已撤销");assert.equal(await kind.inputValue(),"manual");
  assert.equal(await kind.locator("option[value=reviewed]").count(),0);await has("coverage-results","待人工 3 项");
  checks.push("revision-bound undo and restored pending review");
  await act("R1_1","choose").click();await act("R1_1","dismiss").click();
  await act("R1_1","choose").click();await entry("R1_1").locator("select").selectOption("U2");
  await act("R1_1","matched").click();set("confirm","R1_1","matched","U2");await click("coverage-do-action");
  await has("coverage-action-note","已保存人工核对");await has("coverage-items","两处一致");
  await kind.selectOption("manual");await act("C1_1","reviewed").click();set("confirm","C1_1","reviewed");
  await click("coverage-do-action");await has("coverage-action-note","已保存人工核对");
  await has("coverage-results","人工已核对 2 项");await has("coverage-results","待人工 1 项");
  await has("coverage-results","部分完成");await has("coverage-results","对照关系 0/2");
  await has("coverage-results","候选复核 0/1");await shot("03-已处理两项");
  checks.push("matching pair and stand-alone acknowledgement, no new review");
  await kind.selectOption("manual");await act("R1_2","choose").click();
  await entry("R1_2").locator("select").selectOption("U827");
  await act("R1_2","matched").click();set("confirm","R1_2","matched","U827");
  await click("coverage-do-action");await has("coverage-results","人工已核对 3 项");
  assert.equal(await kind.locator("option[value=manual]").count(),0);
  await has("coverage-results","部分完成");await has("coverage-results","对照关系 0/2");
  await has("coverage-results","候选复核 0/1");await click("coverage-close");
  await shot("04-人工核完仍为部分完成");checks.push("all manually reviewed, no AI count promotion");
  assert.equal(expected,null);assert.deepEqual(errors,[]);
  passed=true;console.log("PASS",checks.length,"checks",shots.length,"screenshots",actions.length,"authorized requests",out);
} catch(e) {
  await page?.screenshot({path:join(out,"failure.png")}).catch(()=>{});
  console.error({errors,actions,last:checks.at(-1)});throw e;
} finally {
  writeFileSync(join(out,"decision.json"),JSON.stringify({passed,checks,shots,actions,errors,requests},null,2)+"\n");
  await browser?.close();rmSync(home,{recursive:true,force:true});
}
