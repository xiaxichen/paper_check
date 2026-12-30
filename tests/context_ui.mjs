// Run with node tests/context_ui.mjs <playwright> <chromium> [new-output-folder].
// The production UI uses the same local projections for all three lists.
// Routes are fully intercepted, with synthetic saved records and no API credentials.
import assert from "node:assert/strict";
import {mkdirSync,mkdtempSync,writeFileSync} from "node:fs";
import {createRequire} from "node:module";
import {tmpdir} from "node:os";
import {join,resolve} from "node:path";
import {fileURLToPath} from "node:url";

const {chromium}=createRequire(import.meta.url)(process.argv[2] || "playwright");
const root=fileURLToPath(new URL("../papercheck/frontend/",import.meta.url));
const home=mkdtempSync(join(tmpdir(),"papercheck-context-"));
const out=process.argv[4] ? resolve(process.argv[4]) : home;
if (process.argv[4]) mkdirSync(out);
const origin="https://review-quote.test";
const ids={projectId:"one",taskId:"current",documentVersion:"v2",resultId:"list-2"};
const task={...ids,originalName:"临床研究统计报告（合成）.docx",format:"docx",status:"completed",
  comparisonId:"compare-1",createdAt:"2026-12-30T02:15:00Z",reviewMode:"ai-only",thinkingMode:"enabled",
  modelIdentity:{model:"合成审查模型",host:"test.invalid"},
  progress:{phase:"finished",step:"done",elapsedMs:40000,stageMs:{reading:2000,local:1000,ai:32000,saving:5000}}};
const old={...task,comparisonId:null,taskId:"prior",documentVersion:"v1",resultId:"list-1",originalName:"既有清单.docx"};
const ref=(i,positionText,excerpt)=>({locationId:"loc-"+i,positionText,excerpt});
const excerpt=(before,focus,after,kind="text",note="")=>({found:true,before,focus,after,kind,note,position:"合成位置"});
const first={id:"01",category:"前后矛盾",severity:"Error",directions:["semantic"],
  reason:"摘要与统计附表列出的实际入组人数相差 10 人。请核对两处使用的分析人群和统计时点。",
  source:{...ref(1,"摘要 · 第 5 段","实际入组 118 人。"),checkedValue:"118"},
  related:[{...ref(2,"入组汇总.xlsx · 入组统计!B2","108"),locator:"material",checkedValue:"108"}]};
const second={id:"02",category:"语句衔接",severity:"Warning",directions:["semantic"],
  source:ref(3,"表 6 第 3 行第 2 列","研究方法  本研究纳入 1 项试验，记录不同访视时点的测量结果。"+
    "两组分别完成基线访视及末次访视，在各个阶段核对测量批次与实际完成情况。".repeat(8)+"末句需要核对。"),
  related:[],reason:"表中说明没有交代两次访视的实际间隔，需查阅访视计划。"};
const third={id:"03",category:"结论与明细",severity:"Warning",directions:["semantic"],
  source:ref(4,"结论 · 第 7 段","所有受试者均完成随访。"),
  related:[ref(5,"附录 · 第 12 段","缺访 4 人。"),ref(6,"附件 · 第 1 页","首日完成 93 人。")],
  reason:"请确认结论是否只指已完成首次访视的受试者。"};
const fourth={...third,id:"04",source:ref(7,"结论 · 第 8 段","核对登记总数。"),related:[]};
const fifth={...fourth,id:"05",source:ref(8,"说明 · 第 20 段","核对多年数据。")};
const before="本阶段共有 123 人通过筛选，所有中心完成资料登记。受试者须签署知情同意书。";
const after="其中 96 人完成末次随访。其余受试者的去向见附录。";
const mismatch={found:false,before:"禁止展示前文",after:"禁止展示后文",focus:"禁止展示定位",note:"这处引文原位置待确认。"};
const contexts={
 "01":[excerpt(before,first.source.excerpt,after),excerpt("表头 · 实际入组人数","108","同行 · 主要分析集","table")],
 "02":[excerpt("表头 · 项目、说明",second.source.excerpt,"同行 · 核查范围为临床研究项目","table")],
 "03":[excerpt("研究随访情况如下。",third.source.excerpt,"第 7 页末。","pdf"),mismatch,
    excerpt("第 1 页 · 附件首行","首日完成 93 人。","原文 <svg onload=alert(1)>","pdf")],
 "04":[excerpt("","核对登记总数。","")],
 "05":[excerpt("不可串用的原文","误配位置","不可串用的后文"),mismatch]
};
const reports=[first,second,third,fourth,fifth];
const candidate={...first,id:"candidate-1-1",decision:"pending",checkCode:"uncertain",checkReason:"原文无法确认分母口径。"};
const contextsDraft={[candidate.id]:contexts["01"]};
const summary={planned:1,submittedBatches:1,returnedBatches:1,attempts:1,failedBatches:0,skippedBatches:0,
  returned:6,admitted:5,pending:1,rejected:0,exclusions:[],formalAI:5,formalLocal:0,formalJoint:0};
const members=[task,{...task,taskId:"peer",documentVersion:"v3",originalName:"年度统计报告（合成）.docx"}]
  .map(t=>({taskId:t.taskId,documentVersion:t.documentVersion,path:t.originalName,reportPath:t.originalName,status:t.status}));
const paired=(k)=>({...first,id:k,source:{...members[0],...first.source},
  related:[{...members[1],...ref(10,"表 1 第 2 行第 2 列","108")}]});
const comparison={projectId:"one",comparisonId:task.comparisonId,members,status:"completed",resultId:"cross-1",
    findings:[paired("F01")],agreements:[paired("A01")],pending:[paired("P01")],limitations:[],
    contexts:{F01:contexts["01"],A01:contexts["01"],P01:contexts["01"]}};
const requests=[],errors=[];
let revision=0;
function serve(route){
  const req=route.request(),u=new URL(req.url()),path=u.pathname,q=u.searchParams;
  assert.equal(u.origin,origin);
  const reply=json=>route.fulfill({json});
  if(path==="/"||/^\/[\w-]+\.(css|js)$/.test(path))
    return route.fulfill({path:join(root,path==="/"?"index.html":path.slice(1))});
  if(path==="/api/health")return reply({version:"fixture"});
  if(path==="/api/projects")return reply({projects:[{projectId:"one",name:"合成报告项目"}]});
  if(path==="/api/reviews/activity")return reply({active:[],unread:[],tourSeen:true});
  if(path==="/api/model/profiles")return reply({profiles:[]});
  if(path==="/api/projects/one/history")return reply({history:[task,old]});
  requests.push(path);
  const tier=q.get("tier");
  if(path==="/api/reviews/current/results/list-2"){
    const rows=tier==="relaxed"?[]:tier==="standard"?reports.slice(0,1):reports;
    const payload=structuredClone(contexts);
    if(tier==="standard")payload["01"][0].before="本档单独的送审上下文";
    return reply({...task,contexts:payload,findings:rows,findingsCount:rows.length,
      reviewSummary:{...summary,formalAI:rows.length},header:{originalName:task.originalName,tier,checkedScope:{}}});
  }
  if(path==="/api/reviews/prior/results/list-1")return reply({...old,findings:[first],
    header:{originalName:old.originalName,tier,checkedScope:{}}});
  if(path.startsWith("/api/triage/")){
    const body=req.postDataJSON();
    for(const [k,v] of Object.entries(ids))assert.equal(body[k],v);
    if(path.endsWith("/decide")){
      assert.equal(body.revision,revision++);candidate.decision=body.decision;
    }else assert.equal(path,"/api/triage/list");
    return reply({...ids,items:[candidate],revision,contexts:contextsDraft,exclusions:[]});
  }
  if(path==="/api/reviews/current/evidence"){
    const found=[first,candidate].find(e=>e.id===q.get("findingId"));assert.ok(found);
    const located=r=>({...r,displayText:r.positionText,kind:"paragraph",detail:r,found:true});
    return reply({...ids,findingId:found.id,source:located(found.source),related:found.related.map(located)});
  }
  if(path==="/api/comparisons/compare-1")return reply(comparison);
  if(path==="/api/comparisons/compare-1/evidence"){
    const item=comparison.findings[0];const source=[item.source,...item.related][Number(q.get("index"))];
    assert.equal(item.id,q.get("findingId"));return reply({...source,displayText:source.positionText,found:true});
  }
  throw new Error("Unexpected request "+path);
}
const browser=await chromium.launch({headless:true,executablePath:process.argv[3],
  env:{HOME:home,PATH:"/usr/bin:/bin",TMPDIR:home,CFFIXED_USER_HOME:home},
  args:["--disable-background-networking","--no-proxy-server","--host-resolver-rules=MAP * ~NOTFOUND"]});
const context=await browser.newContext({offline:true,serviceWorkers:"block",locale:"zh-CN",viewport:{width:1420,height:940},
  reducedMotion:"reduce"});
await context.route("**/*",async r=>{try{await serve(r)}catch(e){errors.push(e.message);await r.abort()}});
const page=await context.newPage();
page.setDefaultTimeout(5500);
page.on("pageerror",e=>errors.push(e.message));
page.on("dialog",async d=>{errors.push("unexpected dialog");await d.dismiss()});
const el=id=>page.locator("#"+id),click=id=>el(id).click();
const shot=name=>page.screenshot({path:join(out,name+".png")});
const open=async t=>{
  await click("btn-history-home");
  await page.locator('.history-item[data-task="'+t.taskId+'"] > button').click();
  await el("results-file").filter({hasText:t.originalName}).waitFor();
}
const has=(id,s)=>el(id).filter({hasText:s}).waitFor();
const rows=el("findings-body").locator("tr");
const firstQuote=rows.nth(0).locator(".col-excerpt .finding-quote");
const toggle=rows.nth(0).locator(".col-excerpt .context-toggle");
const guide=async(trigger,desired,name)=>{
  const prior=requests.length;
  await click(trigger);
  for(let i=0; i<40; ++i){
    const target=await el("tour-layer").getAttribute("data-target");
    if(target===desired){
      assert.match(await el("tour-text").textContent(),/上下文|周围的文字|前后文/);
      assert.equal(await el("tour-layer").getAttribute("data-direct"),"false");
      await shot(name);
      await click("tour-close");
      assert.equal(requests.length,prior);return;
    }
    await el("tour-next").press("Enter");
  }
  assert.fail("unvisited "+desired)
};
try{
  await page.goto(origin);
  await open(task);await firstQuote.waitFor();
  assert.equal(await rows.count(),5);
  assert.equal(await rows.first().locator("td").count(),7);
  assert.equal(await firstQuote.textContent(),first.source.excerpt);
  assert.equal(await firstQuote.locator("mark").textContent(),"118");
  const firstText=await rows.first().innerText();
  assert.match(firstText,/签署知情同意书/);assert.match(firstText,/其中 96 人/);
  assert.match(firstText,/表头 · 实际入组人数/);assert.match(firstText,/同行 · 主要分析集/);
  assert.equal((await rows.nth(1).innerText()).split("研究方法").length,2);
  assert.equal(await rows.nth(1).locator(".finding-quote").textContent(),second.source.excerpt);
  assert.equal(await rows.nth(2).locator("svg").count(),0);
  const table=await el("findings-body").innerText();
  assert.doesNotMatch(table,/禁止展示|不可串用/);assert.match(table,/没有可显示/);
  assert.match(table,/引文原位置待确认/);
  await shot("01-清单");
  const beforeExpand=requests.length;
  await toggle.focus();await toggle.press("Space");
  assert.equal(await toggle.getAttribute("aria-expanded"),"true");
  await has("findings-body",before);await has("findings-body",after);
  await shot("02-展开");
  await click("filter-error");assert.equal(await rows.count(),1);
  assert.equal(await toggle.getAttribute("aria-expanded"),"true");
  await click("filter-clear");assert.equal(await rows.count(),5);
  await toggle.press("Enter");assert.equal(await toggle.getAttribute("aria-expanded"),"false");
  const more=rows.nth(1).locator(".col-excerpt .context-toggle");
  const long=rows.nth(1).locator(".col-excerpt .finding-quote");
  assert.equal(await more.textContent(),"展开摘录");
  assert.ok(await long.evaluate(el=>el.clientHeight<el.scrollHeight));
  await more.press("Enter");
  assert.equal(await more.textContent(),"收起摘录");
  assert.ok(await long.evaluate(el=>el.clientHeight>=el.scrollHeight));
  await more.press("Enter");
  assert.equal(requests.length,beforeExpand);
  await guide("btn-tour","finding-context","03-清单引导");
  await rows.first().locator(".col-related .loc-link").click();
  await has("evidence-title","对照位置");await click("btn-evidence-close");
  await rows.first().locator(".col-source .loc-link").click();
  await has("evidence-title","主位置");await click("btn-evidence-close");
  await click("btn-export-excel");await has("export-tier-note","「原文上下文」工作表");await click("btn-export-cancel");
  await click("btn-export-word");await has("export-tier-note","「原文上下文」附录");await click("btn-export-cancel");
  await el("tier-select").selectOption("standard");await has("findings-body","本档单独的送审上下文");
  await el("tier-select").selectOption("relaxed");await el("findings-empty").waitFor();
  assert.equal(await el("context-heading").isVisible(),false);
  await el("tier-select").selectOption("strict");await firstQuote.waitFor();
  assert.doesNotMatch(await rows.first().innerText(),/本档单独/);
  assert.equal(requests.filter(p=>p.endsWith("/results/list-2")).length,3);
  await click("triage-open");await has("triage-refs","签署知情同意书");await has("triage-refs","同行");
  assert.equal(await el("triage-refs").locator(".context-toggle").first().getAttribute("aria-expanded"),"false");
  await guide("btn-tour-triage","triage-context","04-候选引导");
  await el("triage-refs").locator(".context-toggle").first().click();
  await has("triage-refs",before);await shot("05-候选核实");
  await el("triage-refs").locator(".triage-ref").nth(1).click();
  await has("triage-evidence-heading","证据 2 / 2");await click("triage-evidence-close");
  await el("triage-actions").locator('[data-decision="accepted"]').click();
  await has("triage-status","已保存");await has("triage-refs","知情同意书");
  await click("triage-close");
  await click("results-comparison");await has("comparison-list","签署知情同意书");
  await guide("btn-tour-comparison","comparison-context","06-互查引导");
  await shot("07-互查");
  await el("comparison-list").locator(".comparison-ref").nth(1).click();
  await has("comparison-fallback","已核对");await click("comparison-evidence-close");
  for(const list of ["pending","agreements","findings"]){
    await el("comparison-filters").locator('[data-list="'+list+'"]').click();
    await has("comparison-list","签署知情同意书");
    await has("comparison-list","实际入组人数");
  }
  await click("comparison-close");
  for(const [width,height] of [[740,468],[390,770]]){
    await page.setViewportSize({width,height});
    await toggle.scrollIntoViewIfNeeded();
    await toggle.click();await has("findings-body",before);await shot("08-上下文-"+width);
    assert.equal(await el("workspace").evaluate(n=>n.scrollWidth<=n.clientWidth),true);
    const pos=await firstQuote.boundingBox();
    assert(pos.y>=0 && pos.y+pos.height<=height,"expanded quotation visible at "+width+" px");
    await toggle.click();
    await guide("btn-tour","finding-context","09-引导-"+width);
  }
  await page.setViewportSize({width:1200,height:800});
  await open(old);
  assert.equal(await el("findings-body").locator(".quote-block").count(),0);
  assert.equal(await firstQuote.textContent(),first.source.excerpt);
  assert.equal(await el("context-heading").isVisible(),false);
  assert.deepEqual(errors,[]);
  assert(!requests.some(p=>p.startsWith("/api/chat/")));
  const report={passed:true,columns:7,tiers:3,viewportWidths:[1420,740,390],requests,totalModelCalls:0,externalRequests:0};
  writeFileSync(join(out,"checks.json"),JSON.stringify(report,null,2));
  console.log("PASS context, related references, keyboard, tours, filters, older records, triage and multi-report checks",out)
}catch(e){
  await shot("error");console.log(errors,requests.slice(-8));throw e;
}finally{await browser.close()}
