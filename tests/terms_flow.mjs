// Invoked by terms_flow.py. The active profile, files, service, model and browser are all disposable.
import assert from "node:assert/strict";
import {createRequire} from "node:module";
import {readFileSync} from "node:fs";
import {join} from "node:path";

const options = JSON.parse(readFileSync(0,"utf8"));
const {phase,port,pw,shell,session,out,sample,model,project,personal,previous}=options;
const {chromium}=createRequire(import.meta.url)(pw);
const origin="http://127.0.0.1:"+port;
const browser=await chromium.launch({headless:true,executablePath:shell,
  args:["--disable-background-networking","--disable-sync","--no-proxy-server","--use-mock-keychain",
    "--password-store=basic","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-notifications"]});
const context=await browser.newContext({serviceWorkers:"block",locale:"zh-CN",acceptDownloads:true,
  viewport:{width:1300,height:860},reducedMotion:"reduce"});
const page=await context.newPage();
page.setDefaultTimeout(11000);
const errors=[],requests=[];
page.on("pageerror",e=>errors.push(e.message));
page.on("response",r=>{if(r.status()>=400)errors.push([r.status(),new URL(r.url()).pathname])});
await context.route("**/*",route=>{
  const req=route.request(),url=new URL(req.url());
  if(url.origin!==origin) {errors.push("external request");return route.abort()}
  requests.push([req.method(),url.pathname]);
  if(url.pathname==="/" && req.isNavigationRequest())
    return route.continue({headers:{...req.headers(),"X-Papercheck-Desktop":session}});
  return route.continue();
});
const el=id=>page.locator("#"+id);
const click=id=>el(id).click();
const visible=id=>el(id).waitFor({state:"visible"});
const hidden=id=>el(id).waitFor({state:"hidden"});
const shot=name=>page.screenshot({path:join(out,name+".png")});
const when=(suffix,method="POST")=>page.waitForResponse(r=>
  r.request().method()===method && new URL(r.url()).pathname.endsWith(suffix));
const count=(suffix,method="POST")=>requests.filter(([m,p])=>m===method&&p.endsWith(suffix)).length;
const fixture=["血桨浓度","药带动力学","频律","TMAX_REF","。。"];
let step="start",full;
async function create(name) {
  await click("btn-new-project");
  await el("new-project-name").fill(name);
  const [response]=await Promise.all([when("/api/projects"),el("new-project-form").locator("button[type=submit]").click()]);
  assert.equal(response.status(),201);
  await hidden("new-project-dialog");
  const id=await el("project-select").inputValue();
  assert.ok(id);
  assert.equal(await el("project-select").locator("option:checked").textContent(),name);
  return id;
}
async function stage(withProfile) {
  await el("file-input").setInputFiles(sample);
  await el("pending-name").filter({hasText:"词表合成稿.docx"}).waitFor();
  if(withProfile) {
    await click("btn-start-review");
    await visible("settings-overlay");
    await click("btn-new-model");
    await el("cfg-endpoint").fill("http://127.0.0.1:"+model+"/v1");
    await el("cfg-model").fill("word-fixture");
    assert.equal(await el("cfg-key").inputValue(),"");
    assert.equal(await el("cfg-remember").isChecked(),false);
    const [profile]=await Promise.all([when("/model/session"),click("btn-save-settings")]);
    assert.equal(profile.status(),201);
    await hidden("settings-overlay");
  }
}
async function approve(termCount) {
  const before=count("/reviews/start");
  const [posted]=await Promise.all([when("/reviews/upload"),click("btn-start-review")]);
  assert.equal(posted.status(),201);
  if(full) {
    await visible("scope-dialog");
    await el("scope-body").filter({hasText:"词表合成稿.docx"}).waitFor();
    assert.equal(count("/reviews/start"),before);
    await click("scope-confirm");
  }
  await el("results-panel").waitFor({state:"visible",timeout:40000});
  assert.equal(count("/reviews/start"),before+1);
  const receipt=await page.evaluate(()=>state.currentTask);
  if ("termCount" in receipt) assert.equal(receipt.termCount,termCount);
  for (const word of [project.at(-1),personal.at(-1)])
    assert.equal(JSON.stringify(receipt).includes(word),false);
  return receipt.taskId;
}

async function inspect(expected,name) {
  await el("findings-body").locator("tr").first().waitFor();
  assert.equal(await el("tier-select").inputValue(),"strict");
  const data=await page.evaluate(()=>{
    const {projectId,taskId,resultId,documentVersion,status}=state.currentTask;
    const full=state.currentTask.coverage?.fullReview;
    const review=state.currentTask.reviewSummary;
    return {projectId,taskId,resultId,documentVersion,status,termsBound:state.currentTask.termCount || 0,
      language:state.currentTask.coverage.languageReview,
      summary:{returned:review.returned,admitted:review.admitted,pending:review.pending,rejected:review.rejected,
        limited:review.coverageLimited,acceptedAI:review.formalAI},
      coverage:full ? {status:full.status,main:full.groups.main,synthesis:full.groups.synthesis,
        incomplete:full.items.filter(item=>item.status!=="confirmed").map(item=>[item.id,item.status,item.reason]),
        candidates:full.candidates.map(candidate=>[candidate.status,candidate.code])} : null,
      findings:state.allFindings.map(row=>({category:row.category,severity:row.severity,
        quote:row.source.excerpt,rule:row.ruleId,position:row.source.positionText}))};
  });
  await shot(name);
  assert.ok(["partial","completed"].includes(data.status));
  assert.equal(Boolean(data.coverage),full);
  const words=data.findings.map(row=>fixture.find(word=>row.quote.includes(word)) || row.quote);
  assert.deepEqual([...words].sort(),[...expected].sort(),JSON.stringify(data.findings));
  // Neighbouring paragraphs may legitimately contain other terms or a code
  // sample. Only the highlighted excerpt represents the model's finding.
  const rendered=await page.locator("#findings-body .col-excerpt .finding-quote").allTextContents();
  assert.equal(rendered.length,words.length);
  for (const word of fixture) assert.equal(rendered.filter(s=>s.includes(word)).length,expected.includes(word)?1:0,word);
  assert.ok(!rendered.some(text=>text.includes("THETA(1)") || text.includes(";;")));
  for(const [index,word] of words.entries()){
    const row=data.findings[index];
    assert.equal(row.category,word==="。。"?"标点":word==="TMAX_REF"?"语句衔接":"错字");
    assert.equal(row.severity,word==="。。"?"Error":"Warning");
    // A NONMEM directive must never become a heading for the following prose.
    if(word==="。。"){
      const cell=await page.locator("#findings-body .col-source").nth(index).innerText();
      for(const location of [row.position,cell]) {
        assert.match(location,/第\s*7\s*段/);
        assert.doesNotMatch(location,/\$PK|THETA\(1\)/);
      }
    }
  }
  if (full) {
    await visible("coverage-results");
    const counts=await el("coverage-results").innerText();
    assert.ok(counts.includes("主稿 "+data.coverage.main.confirmed+"/"+data.coverage.main.total));
    assert.ok(counts.includes("综合复核 "+data.coverage.synthesis.confirmed+"/"+data.coverage.synthesis.total));
  }
  return {...data,observed:words};
}
async function list(scope,expected,write=false) {
  const button=scope==="project"?"btn-review-terms":"terms-personal";
  const [response]=await Promise.all([when("/review-terms","GET"),click(button)]);
  assert.equal(response.status(),200);
  await visible("terms-editor");
  assert.equal(await el("terms-"+scope).getAttribute("aria-selected"),"true");
  const words=()=>el("terms-list").locator("bdi").allTextContents();
  if(write){
    assert.deepEqual(await words(),[]);
    await el("terms-input").fill(expected.join("\n")+"\n"+expected[0]+"\n");
    await click("terms-add");
    await el("terms-status").filter({hasText:"跳过重复 1 条"}).waitFor();
    const [saved]=await Promise.all([when("/review-terms"),click("terms-save")]);
    assert.equal(saved.status(),200);
    await el("terms-status").filter({hasText:"已保存"}).waitFor();
  }
  assert.deepEqual(await words(),expected);
}
async function download(stem) {
  for(const [button,ext] of [["word","docx"],["excel","xlsx"]]){
    await click("btn-export-"+button);
    const [response,file]=await Promise.all([when("/download"),page.waitForEvent("download"),click("btn-export-confirm")]);
    assert.equal(response.status(),200);
    await file.saveAs(join(out,stem+"."+ext));
    await hidden("export-panel");
  }
}

try {
  await page.goto(origin);
  full=!!await el("scope-dialog").count();
  await el("service-state").filter({hasText:"已连接"}).waitFor();
  const result={full};
  if (phase==="initial") {
    step="new project, baseline";
    await visible("tour-layer");
    await click("tour-close");
    await hidden("tour-layer");
    const id=await create("词表甲");
    await stage(true);
    const first=await approve(0);
    result.before=await inspect(fixture,"01-加入词表前");
    assert.equal(result.before.projectId,id);
    assert.equal(result.before.taskId,first);
    await download("保存前");
    step="save project and personal terms";
    await list("project",project,true);
    await shot("02-项目词表");
    await list("personal",personal,true);
    await shot("03-个人通用词表");
    await click("terms-close");
    assert.deepEqual(await inspect(fixture,"04-保存后旧清单保持原样"),result.before);
    assert.equal(count("/review-terms"),2);
    assert.equal(count("/reviews/start"),1);
  } else {
    step="reopen original round";
    assert.equal(full,previous.full);
    await page.waitForFunction(()=>Boolean(state.projectId));
    if(await el("project-select").inputValue()!==previous.before.projectId)
      await el("project-select").selectOption(previous.before.projectId);
    await click("btn-history-home");
    await page.locator("#history-list .history-item").filter({hasText:"词表合成稿.docx"})
      .getByRole("button",{name:"回看结果",exact:true}).click();
    result.history=await inspect(fixture,"05-重启回看原轮");
    assert.deepEqual(result.history,previous.before);
    assert.equal(count("/reviews/start")+count("/model/session"),0);
    step="verify persistence in A";
    await list("project",project);
    await list("personal",personal);
    await click("terms-close");
    await click("btn-review-another");
    await stage(true);
    const second=await approve(project.length+personal.length);
    result.newA=await inspect(["频律","。。"],"06-项目甲新一轮");
    assert.equal(result.newA.taskId,second);
    assert.notEqual(result.newA.taskId,result.history.taskId);
    assert.equal(result.newA.projectId,result.history.projectId);
    await download("项目甲");
    step="verify personal-only behavior in B";
    await click("btn-review-another");
    const secondProject=await create("词表乙");
    assert.notEqual(secondProject,result.newA.projectId);
    await list("project",[]);
    await shot("07-项目乙词表为空");
    await list("personal",personal);
    await click("terms-close");
    await stage(false);
    const third=await approve(personal.length);
    result.newB=await inspect(["血桨浓度","频律","TMAX_REF","。。"],"08-项目乙仅个人通用生效");
    assert.equal(result.newB.taskId,third);
    assert.equal(result.newB.projectId,secondProject);
    await download("项目乙");
    assert.equal(count("/review-terms"),0);
    assert.equal(count("/reviews/start"),2);
    step="return to A without re-submission";
    await click("btn-review-another");
    await el("project-select").selectOption(result.newA.projectId);
    await list("project",project);
    await click("terms-close");
  }
  assert.equal(count("/reviews/upload"),count("/reviews/start"));
  assert.equal(count("/reviews/authorize"),full ? count("/reviews/start") : 0);
  assert.equal(count("/model/session"),1);
  assert.deepEqual(errors,[]);
  result.starts=count("/reviews/start");
  result.saves=count("/review-terms");
  console.log(JSON.stringify(result));
} catch (error) {
  console.error({step,errors,tail:requests.slice(-8)});
  await shot("failure-"+phase).catch(()=>{});
  throw error;
} finally {
  await browser.close();
}
