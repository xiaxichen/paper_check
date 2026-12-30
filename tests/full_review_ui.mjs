// Entirely offline. The only sources are synthetic documents and mocked loopback responses.
import assert from "node:assert/strict";
import {existsSync,mkdtempSync,readdirSync} from "node:fs";
import {createRequire} from "node:module";
import {homedir,tmpdir} from "node:os";
import {join} from "node:path";
import {fileURLToPath} from "node:url";

const root = fileURLToPath(new URL("../papercheck/frontend/",import.meta.url));
const cache = join(homedir(),"Library/Caches/ms-playwright");
const executable = existsSync(cache) && readdirSync(cache).filter(n => n.startsWith("chromium_headless_shell-"))
  .map(n => join(cache,n,"chrome-headless-shell-mac-arm64/chrome-headless-shell")).find(existsSync);
const pw = join(homedir(),".cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright");
const {chromium} = createRequire(import.meta.url)(process.argv[2] || (existsSync(pw) ? pw : "playwright"));
const temp = mkdtempSync(join(tmpdir(),"full-review-ui-"));
const browser = await chromium.launch({headless:true,executablePath:process.argv[3] || executable || undefined,
  env:{HOME:temp,TMPDIR:temp,PATH:"/usr/bin:/bin"},
  args:["--no-proxy-server","--use-mock-keychain","--password-store=basic","--disable-background-networking",
    "--host-resolver-rules=MAP * ~NOTFOUND"]});
const context = await browser.newContext({offline:true,locale:"zh-CN",serviceWorkers:"block",viewport:{width:1280,height:820}});
const origin = "https://papercheck.test", page = await context.newPage();
page.setDefaultTimeout(5500);
const errors = [], actions = [];
const profile = {configured:true,modelConfigId:"session-"+"a".repeat(32),model:"demo-model",host:"demo.test",remote:true};
const task = {projectId:"p",taskId:"t1",originalName:"复核样例.docx",documentVersion:"v1",format:"docx",status:"queued",
  sequence:1,reviewMode:"ai-only",thinkingMode:"service",modelConfigId:profile.modelConfigId,modelIdentity:profile,modelCallLimit:"all",createdAt:"2026-12-29T09:00:00Z"};
const old = {...task,reviewMode:undefined,thinkingMode:undefined,taskId:"old",documentVersion:"old",modelCallLimit:24,originalName:"旧版记录.docx",status:"completed",
  resultId:"old-result",coverage:{modelReview:{status:"completed",calls:1}}};
const total = (n,c=n) => ({total:n,read:n,sent:n,returned:n,confirmed:c});
const pair = {id:"R13",group:"relation",location:"表 2 第 5 行 ↔ 佐证.xlsx 明细!A13:G13",batch:2,
  originalQuestion:{category:"数值差异",reason:"应确认两处人数的口径。",source:{quote:"甲 150"}},
  verificationReason:"原引文未能定位。",modelReasons:["需要确认实际分母。"],
  calculations:[{status:"completed",operation:"percent",operands:[{value:"7"},{value:"8"}],value:"87.5",unit:"%"}],
  reason:"缺少配对回执",attempts:3,diagnostic:"trace-932",status:"pending",
  sources:[{location:"Word 表 2 第 5 行第 7 列",text:"<b>甲 150</b>"},{location:"明细!G13",text:"甲 151"}]};
const counts = {main:total(16),material:total(15),relation:total(15,13),synthesis:total(1)};
const sources = (group,n) => Array.from({length:n},(_,i) => ({id:group+i,group,status:"confirmed",location:"第 "+(i+1)+" 行"}));
const review = {status:"partial",groups:counts,calls:5,items:[...sources("main",16),...sources("material",15),
  ...sources("relation",13),pair,{...pair,id:"R14",location:"第 14 行"},...sources("synthesis",1)],
  priorReview:{total:16,sent:16,returned:16,confirmed:16,pending:0},
  gaps:[{path:"佐证.xlsx",location:"明细!C6",reason:"公式缓存缺失"}],excluded:[{location:"页眉",reason:"装饰内容"}],
  candidates:[{batch:2,status:"rejected",locations:["明细!C13","表 2 第 5 行"],reason:"数字未核实"}]};
const history = [task,old];
let stale = true;
page.on("pageerror",error => errors.push(error.stack));
await page.addInitScript(id => sessionStorage.setItem("papercheck.profile",id),profile.modelConfigId);
await context.route("**/*", async route => {
  try {
    const req = route.request(), url = new URL(req.url()), path = url.pathname;
    assert.equal(url.origin,origin);
    const reply = (json,status=200) => route.fulfill({json,status});
    if (path === "/" || /^\/[\w-]+\.(css|js)$/.test(path))
      return route.fulfill({path:join(root,path === "/" ? "index.html" : path.slice(1))});
    if (path === "/api/health") return reply({version:"test"});
    if (path === "/api/model/capability") return reply(profile);
    if (path === "/api/model/profiles") return reply({profiles:[]});
    if (path === "/api/projects") return reply({projects:[{projectId:"p",name:"合成复核项目"}]});
    if (path === "/api/reviews/activity") return reply({active:[],unread:[],tourSeen:true});
    if (path === "/api/projects/p/history") return reply({history});
    if (path.includes("/results/")) {
      const row = history.find(t=>t.taskId===path.split("/")[3]);
      return reply({...row,header:{tier:url.searchParams.get("tier"),originalName:row.originalName,checkedScope:row.coverage},findings:[]});
    }
    assert.equal(req.method(),"POST");
    const body = req.postDataJSON(), op = path.split("/").at(-1);
    actions.push({op,body});
    const row = history.find(t=>t.taskId===body.taskId);
    assert.equal(row.projectId,body.projectId);
    if (op === "scope") return reply({known:true,includeHidden:body.includeHidden,fingerprint:body.includeHidden?"with":"without",
      files:[{path:"复核样例.docx",role:"main",tables:["表 1","表 2"],rows:16,cells:105},
        {path:"佐证.xlsx",role:"material",sheets:["明细"],items:[{id:"M13",location:"明细!A13:G13",cells:["G13"]}],
          rows:body.includeHidden ? 16 : 15,cells:105}],
      gaps:review.gaps,excluded:body.includeHidden?[]:[{location:"明细!第 8 行",reason:"隐藏行"}],
      warnings:body.includeHidden?[{location:"隐藏材料",reason:"已选中"}]:[]});
    if (op === "authorize") {
      assert.equal(body.fingerprint,body.includeHidden?"with":"without");
      if (stale) {
        stale = false;
        return reply({error:{message:"文件版本已改变"}},409);
      }
      return reply({fullReview:row.fullReview=true});
    }
    if (op === "start") {
      assert.equal(row.fullReview,true);
      return reply(Object.assign(row,{status:"partial",sequence:6,resultId:"result-"+row.taskId,
        coverage:{modelReview:{status:"partial",calls:5},fullReview:review}}));
    }
    assert.equal(op,"coverage");
    assert.equal(body.documentVersion,"v1");
    assert.equal(body.resultId,row.resultId);
    if (body.action==="manual") {
      assert.deepEqual(body.ids,["R14"]);
      review.items.find(x=>x.id==="R14").status="manual";
      return reply(review);
    }
    assert.equal(body.action,"repair");
    assert.deepEqual(body.ids,["R13"]);
    assert.equal(body.modelConfigId,profile.modelConfigId);
    const repair = {...task,repairOf:"t1",taskId:"t2",documentVersion:"v2",status:"queued",resultId:null,sequence:1};
    history.push(repair);
    return reply(repair);
  } catch (error) {
    errors.push(error.stack);
    return route.abort();
  }
});
const el = id => page.locator("#"+id);
const has = (id,hasText) => el(id).filter({hasText}).waitFor();
const click = id => el(id).click();
const shot = name => page.screenshot({path:join(temp,name+".png")});
const queued = () => page.locator(".history-item").filter({hasText:task.originalName}).getByRole("button",{name:"开始审查"}).click();
try {
  await page.goto(origin);
  await has("model-state-text","demo-model");
  await click("btn-history-home");
  await queued();
  await has("scope-body","公式缓存缺失");
  await shot("scope");
  assert.equal(actions.some(a=>a.op!=="scope"),false);
  await click("scope-cancel");
  await queued();
  await el("scope-hidden").check();
  await has("scope-body","已选中");
  await click("scope-confirm");
  await has("scope-message","文件版本已改变");
  assert.equal(actions.some(a=>a.op==="start"),false);
  await click("scope-reload");
  await click("scope-confirm");
  await has("coverage-results","待补查 2 项");
  await has("coverage-results","佐证 15/15");
  await has("coverage-results","已有意见复核 16/16 条");
  await has("coverage-results","trace-932");
  await shot("results");
  await click("coverage-results-open");
  await has("coverage-items","重试 2 次");
  await el("coverage-items").locator("summary").first().click();
  await has("coverage-items","<b>甲 150</b>");
  await has("coverage-counts","已有意见（条）");
  await el("coverage-items").locator('[data-content="reasoning"] summary').first().click();
  for (const value of ["原引文未能定位","应确认两处人数的口径","待核引文","87.5%","实际分母"])
    await has("coverage-items",value);
  assert.equal(await el("coverage-items").locator("b").count(),0);
  await shot("details");
  await el("coverage-kind").selectOption("candidates");
  await has("coverage-items","数字未核实");
  await el("coverage-kind").selectOption("missing");
  await el("coverage-query").fill("第 14 行");
  await el("coverage-items").getByRole("button",{name:"转人工核实"}).click();
  await click("coverage-do-action");
  await has("coverage-action-note","已转人工");
  await click("coverage-close");
  await has("coverage-results","待人工 1 项");
  await page.setViewportSize({width:390,height:760});
  await click("coverage-results-open");
  await shot("mobile");
  for (const id of ["coverage-dialog","coverage-items","workspace"]) assert(await el(id).evaluate(e=>e.scrollWidth<=e.clientWidth),id);
  await click("coverage-repair");
  await has("coverage-action-note","全部 1 个");
  await click("coverage-cancel-action");
  await el("coverage-items").getByRole("button",{name:"只补查这一项"}).click();
  await has("coverage-action-note",pair.location);
  assert.doesNotMatch(await el("coverage-action-note").innerText(),/\bR13\b/);
  await click("coverage-do-action");
  await page.waitForFunction(()=>state.currentResultId==="result-t2");
  assert.deepEqual(actions.map(a=>a.op),["scope","scope","scope","authorize","scope","authorize","start","coverage","coverage","start"]);
  await page.setViewportSize({width:1200,height:840});
  await click("btn-history-home");
  await page.locator(".history-item").filter({hasText:"旧版记录.docx"}).getByRole("button",{name:"回看结果"}).click();
  await has("review-mode","逐项核验情况未知");
  assert(await el("coverage-results").isHidden());
  assert.deepEqual(errors,[]);
  console.log("PASS 范围取消、隐藏授权、过期重读、逐行明细、缺号和重试、原文安全、过滤原因、转人工、单项补查、旧记录",temp);
} catch(error) {
  await shot("failure");
  console.error({errors,temp});
  throw error;
} finally { await browser.close(); }
