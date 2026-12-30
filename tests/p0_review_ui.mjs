// Offline UI regression. node tests/p0_review_ui.mjs <playwright> <chromium> [output] [python]
// Read the installed skill cards locally. Route every request to in-memory synthetic records.
import assert from "node:assert/strict";
import {execFileSync} from "node:child_process";
import {existsSync,mkdirSync,mkdtempSync,writeFileSync} from "node:fs";
import {createRequire} from "node:module";
import {tmpdir} from "node:os";
import {join,resolve} from "node:path";
import {fileURLToPath} from "node:url";

const {chromium}=createRequire(import.meta.url)(process.argv[2] || "playwright");
const pkg=fileURLToPath(new URL("../papercheck/",import.meta.url));
const home=mkdtempSync(join(tmpdir(),"papercheck-p0-"));
const env={HOME:home,CFFIXED_USER_HOME:home,TMPDIR:home,PATH:"/usr/bin:/bin",LANG:"en_US.UTF-8"};
const out=process.argv[4] ? resolve(process.argv[4]) : home;
if (process.argv[4]) mkdirSync(out);
const venv=join(pkg,".venv/bin/python");
const catalog=JSON.parse(execFileSync(process.argv[5] || (existsSync(venv)?venv:"python3"),["-IB","-c",
  "import sys,json;sys.path.insert(0,'.');from server.ai.review_skills import catalog;print(json.dumps(catalog()))"],
  {env,cwd:pkg,encoding:"utf8"}));
const clinical=catalog.skills.filter(s=>s.group==="clinical");
assert.deepEqual(clinical.map(s=>s.id).sort(),["clinical","er","pbpk","ppk"]);
const methods=clinical.filter(s=>["ppk","pbpk"].includes(s.id)).map(s=>({...s,status:"selected"}));
const ppk=methods.find(s=>s.id==="ppk");
const target="https://p0-review.test";
const ids={projectId:"sandbox",taskId:"review",documentVersion:"version-2",resultId:"saved"};
const profile={configured:true,modelConfigId:"session-"+"a".repeat(32),model:"模拟模型",host:"fixture.test",remote:true};
const main="临床药理研究报告（合成）.docx", pdf="随访记录（合成）.pdf", tablePath="表 1 第 4 行第 3 列内表 1";
const files=[{role:"main",path:main,linearized:["公式","文本框"],imageTextParagraphs:[2,6],rows:15,cells:14,tables:["表 1",tablePath]},
  {role:"material",path:pdf,ocrPages:[1,2,3,5],rows:5}];
const req={projectId:ids.projectId,taskId:"queued",documentVersion:"v0",status:"queued",sequence:1,
  modelConfigId:profile.modelConfigId,modelIdentity:profile,reviewMode:"ai-only",thinkingMode:"enabled",
  originalName:main,format:"docx",modelCallLimit:"all",materialOcr:true,wordImageText:true,createdAt:"2026-12-30T02:00:00Z",
  materials:{kind:"files",main,groupId:"batch",index:1,count:1,fingerprint:"grant",files:[{path:main},{path:pdf}]}};
const source={locator:"table_cell",unitId:"nested",locationId:"nested",tableNo:1,tablePath,
  row:1,col:1,excerpt:"完成 7 人",offset:0};
const related={locator:"material",unitId:"linked",locationId:"linked",materialPath:pdf,
  materialPosition:"第 1 页 · 图像识别",excerpt:"分析集 8 人",offset:2};
const calculation={operation:"percent",status:"completed",value:"87.50",rawValue:"87.5",unit:"%",digits:2,
  formula:"7 ÷ 8 × 100",rounding:"四舍五入，保留 2 位小数。",operands:[
    {locationId:source.unitId,quoteOffset:0,quote:source.excerpt,value:"7",position:tablePath+" 第 2 行第 2 列"},
    {locationId:related.unitId,quoteOffset:2,quote:related.excerpt,value:"8",position:"佐证 1 · 第 1 页"}]};
const rationale={criterion:"同一批次分析集的随访完成率",alternative:"已对照脱落说明和分析集定义。",limitation:"仍需确认主要分析的排除条件。"};
const first={id:"01",category:"比例与明细",severity:"Warning",minTier:"standard",directions:["semantic"],
  skillIds:["ppk"],source,related:[related],reason:"摘要报告完成率 92%，明细为 7/8，请核实分析集。",
  calculations:[calculation],reviewBasis:rationale,references:[ppk.references.find(s=>s.kind==="domestic"),
    ppk.references.find(s=>s.kind==="international"),{kind:"model",title:"报告讨论中提及的资料",version:"待确认"}]};
const second={...first,id:"02",category:"表述",reason:"结论需要核实。",skillIds:[],reviewBasis:{},
  related:[related,{...related}],references:[{kind:"domestic",title:"历史未记录来源"},
    {kind:"model",title:"<img src=x onerror=alert()>",referenceId:"fake",sourceRef:"https://test.invalid"}],
  calculations:[{...calculation,operands:[{...calculation.operands[0],quoteOffset:9},calculation.operands[1]]}]};
const count={total:1,read:1,sent:1,returned:1,confirmed:1}, groups={main:count,material:count,synthesis:count};
const firstLoc=tablePath+" 第 2 行第 2 列";
const checked=(id,group,location,text,refs)=>({id,group,location,sources:[{location,text}],status:"confirmed",
  parts:1,attempts:1,receipts:[{id,batch:2,status:"confirmed",evidence:refs}]});
const receipt=[checked("U5","main",firstLoc,source.excerpt,["U5"]),checked("M1R1","material","佐证第 1 页",related.excerpt,["M1R1"]),
  checked("S1","synthesis","多处对照","对比完成率",["U5","M1R1"])];
const records=[{kind:"lookup",status:"completed",batch:1,count:3,sentCount:2,feedback:"partial",sentBatch:2,more:true,
  positions:["第 8 段",firstLoc,"第 13 段"]},{kind:"guidance",batch:1,status:"completed",feedback:"sent",sentBatch:2,positions:[ppk.name]},
  {kind:"calculation",status:"completed",batch:2,feedback:"sent",sentBatch:3,formula:calculation.formula,
    value:calculation.value,unit:"%",rounding:calculation.rounding,positions:calculation.operands.map(x=>x.position)},
  {kind:"lookup",status:"unavailable",batch:2,count:0,feedback:"pending",reason:"缺少指定页。"},
  {kind:"calculation",status:"unavailable",feedback:"unknown",reason:"原始数值待核对。"},
  ...Array.from({length:26},(_,i)=>({kind:"lookup",batch:i+3,status:"completed",feedback:"sent",count:1,
    sentCount:1,positions:["合成附录 "+(i+1)]}))];
const coverage={reviewSkills:{revision:"3035",skills:methods},modelReview:{calls:30,status:"completed"},
  wordImageRecords:[{figureNo:1,paragraphNo:2,captionParagraphNo:3,blocks:6,recordHash:"no-raw-hash"},
    {figureNo:2,paragraphNo:6,captionParagraphNo:7,blocks:0,recordHash:"no-raw-hash"}],
  materials:{total:1,checked:1,limited:[{path:pdf,reason:"部分扫描页读取受限。"}],files:[{path:pdf,rows:4,
    ocr:{engine:"macOS Vision",pages:[1,2,3],partialPages:[2],failedPages:[5],blocks:7}}]},
  investigation:{verifiedFacts:3,omittedHints:1,records,lookups:28,calculations:1,guidanceReads:1,pending:1,unavailable:3},
  fullReview:{status:"partial",groups,calls:30,items:receipt,gaps:[{path:pdf,location:"第 5 页",reason:"扫描受限"}],
    files,excluded:[],candidates:[],warnings:[]}};
const stats={planned:30,submittedBatches:30,returnedBatches:30,attempts:30,failedBatches:0,skippedBatches:0,
  returned:2,admitted:2,pending:0,rejected:0,formalAI:2,formalLocal:0,formalJoint:0};
const saved={...req,...ids,sequence:2,coverage,reviewSummary:stats,fullReview:true,status:"partial",
  progress:{phase:"finished",step:"done",elapsedMs:49000,stageMs:{reading:1000,ai:46000,saving:2000}}};
const turn={requestId:"dialog-turn",model:profile.model,question:"请核实完成率。",sequence:3,status:"completed",
  actions:[{text:"查阅两处引文"},{text:"按原始数值复算"}],calls:2,answer:"按两处记录计算，完成率为 87.50%。",
  calculations:[{...calculation,operands:[{value:"7",citationId:4},{value:"8",citationId:9}]}],citations:[
    {citationId:4,fileName:main,position:firstLoc,excerpt:source.excerpt},
    {citationId:9,fileName:pdf,position:"第 1 页",excerpt:related.excerpt}]};
const requests=[],sources=[],errors=[];
async function serve(route) {
  const r=route.request(),u=new URL(r.url()),path=u.pathname;
  assert.equal(u.origin,target);
  const reply=json=>route.fulfill({json});
  if(path==="/"||/^\/[\w-]+\.(js|css)$/.test(path))
    return route.fulfill({path:join(pkg,"frontend",path==="/"?"index.html":path.slice(1))});
  requests.push(path);
  if(path==="/api/health")return reply({version:"synthetic"});
  if(path==="/api/projects")return reply({projects:[{projectId:ids.projectId,name:"药理报告试验"}]});
  if(path==="/api/reviews/activity")return reply({active:[],unread:[],tourSeen:true});
  if(path==="/api/model/capability")return reply(profile);
  if(path==="/api/model/profiles")return reply({profiles:[]});
  if(path==="/api/review-skills")return reply(catalog);
  if(path==="/api/projects/sandbox/history")return reply({history:[req,saved]});
  if(path==="/api/reviews/review/results/saved"){
    const tier=u.searchParams.get("tier"),findings=tier==="strict"?[first,second]:tier==="standard"?[first]:[];
    return reply({...saved,header:{originalName:main,tier,checkedScope:coverage},findings,findingsCount:findings.length});
  }
  assert.equal(r.method(),"POST",path);
  const b=r.postDataJSON();
  if(path==="/api/reviews/scope"){
    assert.equal(b.taskId,req.taskId);assert.equal(b.includeHidden,false);
    return reply({known:true,materialOcr:true,wordImageText:true,sendPdfImages:false,includeHidden:false,
      fingerprint:"scope",files,gaps:[],excluded:[],warnings:[{path:pdf,location:"第 1 页",reason:"仅送审可辨文字。"}]});
  }
  for(const [k,v] of Object.entries(ids))assert.equal(b[k],v);
  if(path==="/api/office/preview")return reply({...ids,fileIndex:0,fileName:main,fileType:"docx",focusApplied:true,
    positionText:"",locationId:"",notice:"阅读页按本轮内容分页。",document:{page:1,pageCount:1,paragraphCount:1,
      blocks:[{kind:"paragraph",text:"随访完成情况",paragraphNo:1},{kind:"table",tableNo:1,row:1,cells:["试验中心","随访记录"]},
        {kind:"table",tableNo:1,tablePath,row:1,cells:["时间点","完成情况"]},
        {kind:"table",tableNo:1,tablePath,row:2,cells:["末次访视","完成 7 人"],focus:true,focusColumn:2}]}});
  if(path==="/api/chat/list") return reply({...ids,findingId:b.findingId,turns:b.findingId==="01"?[turn]:[],
    plan:{ready:false,files:[main,pdf],reason:"仅回看合成样例。",reviewCalls:30,chatCalls:2,maxCalls:6}});
  if(path==="/api/chat/source"){
    const {requestId,citationId}=b;
    const ref=requestId ? turn.citations.find(s=>s.citationId===citationId) : [source,related][citationId-1];
    assert.ok(ref);sources.push([requestId,citationId]);
    return reply({...b,source:{...ref,found:true,position:ref.position || ref.materialPosition || firstLoc,
      fileName:ref.fileName || ref.materialPath || main}});
  }
  throw new Error("Unexpected request "+path);
}
const browser=await chromium.launch({executablePath:process.argv[3],headless:true,env,
  args:["--disable-background-networking","--no-proxy-server","--host-resolver-rules=MAP * ~NOTFOUND"]});
const large={width:1360,height:980}, narrow={width:840,height:650};
const context=await browser.newContext({offline:true,serviceWorkers:"block",locale:"zh-CN",viewport:large,reducedMotion:"reduce"});
await context.route("**/*",r=>serve(r).catch(e=>{errors.push(e.stack);return r.abort()}));
const page=await context.newPage();
page.on("pageerror",e=>errors.push(e.stack));
page.on("dialog",async d=>{errors.push("unexpected dialog");await d.dismiss()});
await page.addInitScript(id=>sessionStorage.setItem("papercheck.profile",id),profile.modelConfigId);
page.setDefaultTimeout(5200);
const el=id=>page.locator("#"+id), click=id=>el(id).click(), shown=(id,hasText)=>el(id).filter({hasText}).waitFor();
const shot=key=>page.screenshot({path:join(out,key+".png")});
const tab=key=>page.locator('[data-inspect-command="'+key+'"]').click();
const choose=key=>page.locator('#skills-list [data-skill="'+key+'"]').click();
const fits=async id=>assert.ok(await el(id).evaluate(e=>e.scrollWidth<=e.clientWidth+1),id+" overflow");
const row=el("findings-body").locator("tr");
try {
  await page.goto(target);
  await shown("model-state-text",profile.model);
  const [block,fallback,axis]=await page.evaluate(()=>{
    const detail={figureNo:1,figureBlock:5,axis:"block",paragraphNo:2};
    return [formatSource(detail),locateText({detail}),formatSource({...detail,axis:"y"})];
  });
  for(const text of [block,fallback]){
    assert.match(text,/图内文字块 5/);
    assert.doesNotMatch(text,/纵轴/);
  }
  assert.match(axis,/纵轴/);assert.doesNotMatch(axis,/文字块/);
  await click("btn-review-skills");
  for(const skill of clinical){
    await choose(skill.id);
    await shown("skill-name",skill.name);
    assert.equal(await el("skill-readings").locator("details").count(),3);
    assert.equal(await el("skill-readings").locator("details").first().locator("li").count(),skill.checks.length);
    await el("skill-readings").locator("summary").nth(1).click();
    await shown("skill-readings",skill.counterexamples.at(-1));
    await el("skill-readings").locator("summary").nth(2).click();
    await shown("skill-readings",skill.references[0].version);
    assert.equal(await el("skill-readings").locator("a").count(),0);
    await fits("skills-detail");
  }
  await choose("ppk"); await shot("01-skills");
  await page.setViewportSize(narrow); await fits("skills-detail"); await fits("skills-list"); await shot("02-skills-compact");
  await click("btn-close-skills"); await page.setViewportSize(large);
  await click("btn-history-home");
  await page.locator('.history-item[data-task="queued"] button').filter({hasText:"开始审查"}).first().click();
  await shown("scope-notice","仅发送可辨文字");
  await shown("scope-notice","原图留在本机");await shown("scope-body","内嵌图待本机识别 · 第 2、6 段");
  assert.doesNotMatch(await el("scope-notice").innerText(),/各页图像/);
  await shown("scope-body","第 1–3、5 页");await shown("scope-body","公式、文本框转为顺序文字");
  await shot("03-scope");await click("scope-cancel");
  if(!await page.locator('.history-item[data-task="review"]').isVisible())await click("btn-history-home");
  await page.locator('.history-item[data-task="review"] > button').click();
  await shown("results-file",main); await row.nth(1).waitFor();
  assert.deepEqual(await row.nth(0).locator(".ref-tag").allTextContents(),["国内依据","国际补充依据","模型提及，出处待核"]);
  assert.deepEqual(await row.nth(1).locator(".ref-tag").allTextContents(),["出处待核","模型提及，出处待核"]);
  assert.equal(await row.nth(1).locator("img").count(),0);
  assert.match(await row.nth(0).innerText(),/第 3 列内表 1/);
  await click("review-breakdown");
  await shown("review-details","未纳入索引");await shown("review-details","第 2 页 仅识别部分文字");
  await shown("review-details","第 5 页 未取得可用文字");
  await shown("review-details","纳入 6 个图内文字块");
  assert.doesNotMatch(await el("review-details").innerText(),/no-raw-hash/);
  await el("review-details").locator(".investigation summary").click();
  await shown("review-details","仅发出部分结果");
  await shown("review-details","发出 2 个");await shown("review-details","尚未发回模型");
  await shown("review-details","发回状态未记录");await shot("04-investigation");
  assert.equal(await el("review-details").locator(".investigation-step").count(),30);
  await el("review-details").getByText("继续显示").click();
  await shown("review-details","合成附录 26");
  await click("review-breakdown");
  await click("coverage-results-open");await el("coverage-kind").selectOption("synthesis");
  await el("coverage-items").locator('[data-content="receipt"] summary').click();
  await shown("coverage-items","佐证第 1 页");
  assert.doesNotMatch(await el("coverage-items").innerText(),/\b(U5|M1R1|S1)\b/);
  await click("coverage-close");
  await click("results-office");
  await shown("office-document",tablePath);
  assert.deepEqual(await el("office-document").locator("caption").allTextContents(),["表 1",tablePath]);
  assert.equal(await el("office-document").locator(".office-focus").innerText(),source.excerpt);
  await shot("05-nested");await click("office-close");
  await click("btn-result-skills");await choose("pbpk");
  await shown("skill-state","本轮已选用");
  assert.ok(await el("btn-skill-filter").isHidden());
  await choose("ppk");await shown("btn-skill-filter","1 条");await shot("06-linked");
  assert.equal(requests.filter(s=>s==="/api/review-skills").length,1);
  await click("btn-skill-filter");assert.equal(await row.count(),1);
  await click("filter-skill");assert.equal(await row.count(),2);
  await row.nth(0).locator(".inspect-open").click();
  await shown("inspect-conversation","87.50%");
  const convo=el("inspect-conversation").locator(".calculation-card");
  assert.equal(await convo.locator("button").count(),2);
  await shot("07-chat");
  await convo.locator("button").last().click();await shown("inspect-reader-body",related.excerpt);
  await shown("inspect-reader-file",pdf);await click("inspect-reader-return");
  await tab("why");
  for(const v of Object.values(rationale))await shown("inspect-content",v);
  for(const text of ["四舍五入","7 ÷ 8 × 100",ppk.name,"模型提及，出处待核"])await shown("inspect-content",text);
  assert.doesNotMatch(await el("inspect-content").innerText(),/生理药代动力学/);
  const original=el("inspect-content").locator(".calculation-card");
  assert.equal(await original.locator("button").count(),2);
  await shot("08-rationale"); await original.locator("button").first().click();
  await shown("inspect-reader-body",source.excerpt);await click("inspect-reader-return");
  assert.deepEqual(sources,[[turn.requestId,9],["",1]]);
  await tab("scope");await shown("inspect-content","macOS Vision");
  await shown("inspect-content","题注第 3 段");
  assert.doesNotMatch(await el("inspect-content").innerText(),/no-raw-hash/);
  await shown("inspect-content",ppk.name);
  assert.doesNotMatch(await el("inspect-content").innerText(),/生理药代动力学/);
  await click("inspect-close");
  await row.nth(1).locator(".inspect-open").click();await tab("why");await shown("inspect-content","出处待核");
  assert.equal(await original.locator("button").count(),0,"An offset mismatch or duplicate must not issue a jump.");
  assert.doesNotMatch(await el("inspect-content").innerText(),/test.invalid/);
  await click("inspect-close");
  assert.ok(!requests.some(s=>s.includes("authorize")||s.includes("start")||s.includes("chat/send")));
  assert.deepEqual(errors,[]);
  writeFileSync(join(out,"checks.json"),JSON.stringify({skills:clinical.length,records:records.length,sources,passed:true},null,2));
  console.log("PASS · P0 skill cards, scope, nested lookup, OCR limits, investigation, references, calculations and citations.");
} catch (e) {
  await shot("failure");
  if(errors.length)console.error(errors.slice(0,3));
  throw e;
} finally {
  await browser.close();
}
