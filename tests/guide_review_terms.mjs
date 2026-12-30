// node tests/guide_review_terms.mjs [playwright-module] [browser] [new-evidence-directory]
// Offline browser with synthetic terms only. Mock the existing HTTP boundary, not the UI.
import assert from "node:assert/strict";
import {createRequire} from "node:module";
import {join} from "node:path";
import {fileURLToPath} from "node:url";
import {tmpdir} from "node:os";
import {mkdtempSync,mkdirSync,rmSync,writeFileSync} from "node:fs";

const frontend = fileURLToPath(new URL("../papercheck/frontend/",import.meta.url));
const {chromium} = createRequire(import.meta.url)(process.argv[2] || "playwright");
const output = process.argv[4];
if (output) mkdirSync(output,{mode:0o700});
const origin = "https://local-terms.invalid";
const home = mkdtempSync(join(tmpdir(),"review-terms-"));
const errors = [], checks = [], changes = [], snapshots = [], requests = [];
const projects = [{projectId:"one",name:"项目甲 · 合成示例"},{projectId:"two",name:"项目乙 · 合成示例"}];
const sample = {one:["IPRED","$THETA","CL/F","稳态谷浓度"],two:["PRED"],personal:["PBPK","NONMEM"]};
let noProjects = false, fail = "", delayReply = null, browser, page, passed = false;
const versions = {one:1,two:1,personal:1};
function hold() {
  let start, finish, done;
  const started = new Promise(resolve => start = resolve);
  const wait = new Promise(resolve => finish = resolve);
  const complete = new Promise(resolve => done = resolve);
  return delayReply = {start,finish,done,started,wait,complete};
}

async function routeLocal(route) {
  const r = route.request(), method = r.method(), url = new URL(r.url()), path = url.pathname;
  assert.equal(url.origin,origin);
  const send = (json,status=200) => route.fulfill({json,status});
  if (path === "/api/review-terms") {
    assert.ok(["GET","POST"].includes(method));
    const args = method === "POST" ? r.postDataJSON() : Object.fromEntries(url.searchParams);
    const {scope,projectId="",revision,terms} = args;
    const id = scope === "project" ? projectId : "personal";
    if (scope === "project") assert.ok(["one","two"].includes(projectId));
    else {
      assert.equal(scope,"personal");
      assert.equal(projectId,"");
    }
    assert.equal(url.searchParams.has("terms"),false);
    requests.push({scope,id,method});
    if (method==="POST") {
      assert.ok(Array.isArray(terms) && terms.length<=2000);
      assert.equal(revision,"revision-"+versions[id]);
      changes.push(id);
      if (fail==="conflict") {
        fail="";
        versions[id]++;
        return send({error:{message:"词表已更新，请重新读取。"}},409);
      }
      sample[id]=terms;
      versions[id]++;
    } else if (fail==="read") {
      fail="";
      return send({error:{message:"词表暂时不可用。"}},503);
    }
    const next = delayReply;
    if (next) {
      delayReply = null;
      next.start();
      await next.wait;
    }
    const result = {projectId,scope,terms:sample[id],revision:"revision-"+versions[id]};
    if (fail === "wrong-scope") {
      fail="";
      result.scope = "personal";
    }
    try { return await send(result); } finally { next?.done(); }
  }
  assert.equal(method,"GET","unexpected write "+path);
  if (path==="/" || /^\/[\w-]+\.(js|css)$/.test(path))
    return route.fulfill({path:join(frontend,path==="/" ? "index.html" : path.slice(1))});
  if (path==="/api/health") return send({version:"offline"});
  if (path==="/api/projects") return send({projects:noProjects ? [] : projects,trashedProjectCount:noProjects ? 1 : 0});
  if (/^\/api\/projects\/(one|two)\/history$/.test(path)) return send({history:[]});
  if (path==="/api/reviews/activity") return send({active:[],unread:[],tourSeen:true});
  throw Error("unexpected read "+path);
}

const id = key => page.locator("#"+key);
const el = key => id("terms-"+key);
const click = key => el(key).click();
const launch = () => id("btn-review-terms").click();
const edit = () => el("input");
const read = async () => el("editor").waitFor();
const status = phrase => el("status").filter({hasText:phrase}).waitFor();
const labels = () => el("list").locator("bdi").allTextContents();
const esc = () => page.keyboard.press("Escape");
const selected = () => el("tabs").locator("[aria-selected=true]").getAttribute("id");
async function capture(name) {
  if (!output) return;
  await page.screenshot({path:join(output,name+".png")});
  snapshots.push(name+".png");
}
async function geometry(name) {
  const result = await page.evaluate(() => {
    const dlg=document.getElementById("review-terms-dialog"),r=dlg.getBoundingClientRect();
    const controls = Array.from(dlg.querySelectorAll("button,input,textarea")).filter(node => node.offsetWidth>0);
    return {
      fits:r.left>=0 && r.right<=innerWidth+1 && r.top>=31 && r.bottom<=innerHeight+1,
      overflow:dlg.scrollWidth-dlg.clientWidth,
      clipped:controls.filter(x=>x.scrollWidth-x.clientWidth>3 && x.tagName==="BUTTON").map(x=>x.id),
      size:[innerWidth,innerHeight]
    };
  });
  assert.ok(result.fits && result.overflow<2 && !result.clipped.length,JSON.stringify({name,result}));
}
async function guide(name,doEscape=false) {
  const before = {tab:await selected(),text:await edit().inputValue(),search:await el("search").inputValue(),
    entries:await labels(),actions:requests.length};
  const seen = [];
  await id("btn-tour-terms").click();
  while(await id("tour-layer").isVisible()) {
    const step = await page.evaluate(()=>{
      const mask=document.getElementById("tour-layer"),target=Onboarding.target();
      const card=document.getElementById("tour-card").getBoundingClientRect();
      const ring=document.getElementById("tour-focus").getBoundingClientRect();
      const r=target.getBoundingClientRect();
      const bound=x=>x.left>=-1&&x.top>=31&&x.right<=innerWidth+1&&x.bottom<=innerHeight+1;
      const overlap=(a,b)=>Math.max(0,Math.min(a.right,b.right)-Math.max(a.left,b.left))*
        Math.max(0,Math.min(a.bottom,b.bottom)-Math.max(a.top,b.top));
      const center = document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);
      return {key:mask.dataset.target,scope:mask.dataset.context,safe:mask.dataset.direct==="false",
        fits:bound(card)&&bound(ring)&&overlap(card,ring)<1&&overlap(r,ring)>=r.width*r.height*.95,
        guarded:center?.id==="tour-focus",text:document.getElementById("tour-card").innerText};
    });
    assert.ok(step.scope==="terms"&&step.safe&&step.guarded&&step.fits,JSON.stringify(step));
    assert.ok(!seen.includes(step.key));
    seen.push(step.key);
    assert.doesNotMatch(step.text,/synthetic_draft|合成示例|长字符/);
    if (step.key==="terms-input") await capture(name+"-guide");
    if (doEscape && seen.length>2) { await esc(); break; }
    await id("tour-next").press("Enter");
  }
  assert.ok(seen.length>=3);
  if (!doEscape) for(const key of ["terms-tabs","terms-about","terms-input","terms-files",
    ...(await el("import").isEnabled() ? ["terms-import"] : []),
    await el("save").isDisabled() ? "terms-status" : "terms-save"])
    assert.ok(seen.includes(key),key);
  assert.equal(await id("review-terms-dialog").isVisible(),true);
  assert.equal(await page.evaluate(()=>document.activeElement.id),"btn-tour-terms");
  assert.deepEqual({tab:await selected(),text:await edit().inputValue(),search:await el("search").inputValue(),
    entries:await labels(),actions:requests.length},before);
  checks.push(name+" read-only guide "+seen.length);
}

try {
  browser=await chromium.launch({executablePath:process.argv[3]||undefined,headless:true,
    env:{HOME:home,TMPDIR:home,PATH:"/usr/bin:/bin"},downloadsPath:home,
    args:["--disable-background-networking","--disable-sync","--host-resolver-rules=MAP * ~NOTFOUND",
      "--no-proxy-server","--disable-notifications","--use-mock-keychain","--password-store=basic"]});
  const context=await browser.newContext({offline:true,serviceWorkers:"block",locale:"zh-CN",
    reducedMotion:"reduce",viewport:{width:1220,height:842}});
  await context.route("**/*",route=>routeLocal(route).catch(err=>{errors.push(err.stack);return route.abort()}));
  page=await context.newPage();
  page.on("pageerror",err=>errors.push(err.stack));
  page.setDefaultTimeout(5000);
  await page.goto(origin);
  await id("service-state").filter({hasText:"已连接"}).waitFor();
  await page.evaluate(()=>document.documentElement.style.setProperty("--window-inset","32px"));
  assert.equal(requests.length,0);
  await launch();await read();
  assert.equal(await selected(),"terms-project");
  assert.deepEqual(await labels(),sample.one);
  await capture("01-desktop");
  await guide("01-clean");
  await geometry("desktop");

  const raw="  IPRED \nIPRED\nipred\nC++\n稳态谷浓度\nClinical  Assay\n$OMEGA\n<b>示例</b>";
  await edit().fill(raw);
  await capture("02-input");
  await click("add");
  await status(/跳过重复 3 条/);
  const words=["ipred","C++","Clinical  Assay","$OMEGA","<b>示例</b>",...sample.one];
  assert.deepEqual(await labels(),words);
  assert.equal(await el("list").locator("b").count(),0);
  assert.equal(changes.length,0);
  await click("personal");await el("confirm").waitFor();
  await esc();
  assert.deepEqual(await labels(),words);
  await click("save");await status(/已保存 9 条/);
  assert.deepEqual(sample.one,words);
  checks.push("case, code punctuation, CJK, deduplication, escaped HTML and draft confirmation");

  await el("search").fill("ipred");
  assert.deepEqual(await labels(),["ipred","IPRED"]);
  assert.ok(await el("clear").isDisabled());
  await el("list").getByRole("button",{name:"编辑"}).first().click();
  await guide("02-edit");
  await edit().fill("IPRED");await click("add");await status(/已有此词/);
  await edit().fill("ipred_1");await click("add");
  await status(/更新列表/);
  assert.equal((await labels())[0],"ipred_1");
  await el("list").getByRole("button",{name:"移除"}).first().click();
  await click("save");await status(/已保存 8 条/);
  assert.equal(sample.one.length,8);
  assert.equal(sample.two.length,1);
  checks.push("search, edit, reject duplicate edit, remove and persist");
  await click("personal");await read();
  assert.deepEqual(await labels(),sample.personal);
  await edit().fill("synthetic_draft");
  await guide("03-desktop");
  await esc();await el("confirm").waitFor();await click("stay");
  assert.equal(await edit().inputValue(),"synthetic_draft");
  await click("save");await status(/已保存 3 条/);
  await click("project");await read();
  assert.deepEqual(await labels(),sample.one);
  await click("close");
  assert.ok(await id("review-terms-dialog").isHidden());
  assert.equal(await page.evaluate(()=>document.activeElement.id),"btn-review-terms");
  await id("project-select").selectOption("two");
  await launch();await read();
  assert.deepEqual(await labels(),["PRED"]);
  await click("personal");await read();
  assert.deepEqual(await labels(),["synthetic_draft","PBPK","NONMEM"]);
  await el("personal").press("ArrowLeft");await read();
  assert.equal(await selected(),"terms-project");
  checks.push("separate projects and personal terms, reload, keyboard tabs and discard guard");

  const commits=changes.length;
  for(const [bad,match] of [["333",/汉字|字母/],["*+?\n合法",/汉字|字母/],
    ["abc\tx",/制表符/],["abc\u200b",/控制符/],["x".repeat(101),/100/]]) {
    await edit().fill(bad);await click("save");await status(match);
    assert.equal(changes.length,commits);
    assert.equal(await edit().inputValue(),bad);
  }
  const many=Array.from({length:2000},(_,i)=>"长字符"+i);
  await edit().fill(many.join("\n"));await click("save");await status(/2000/);
  assert.equal(changes.length,commits);
  await edit().fill(many.slice(0,-1).join("\n"));await click("add");
  await el("pager").waitFor();
  await click("next");
  assert.deepEqual((await labels()).slice(0,1),["长字符30"]);
  await el("search").fill("长字符1987");assert.deepEqual(await labels(),["长字符1987"]);
  await el("search").fill("never-found");assert.equal((await labels()).length,0);
  await el("search").fill("");
  checks.push("invalid controls, digits and length, 2000-term limit, paging and empty filter");

  for(const [name,width,height] of [["04-compact",740,500],["05-narrow",375,560],["06-mobile",390,780]]) {
    await page.setViewportSize({width,height});
    await geometry(name);
    await capture(name);
    assert.ok(await page.evaluate(()=>{
      const pager=document.getElementById("terms-pager").getBoundingClientRect();
      return pager.bottom<=document.getElementById("terms-panel").getBoundingClientRect().bottom + 1;
    }),"pager clipped at "+name);
    await guide(name,name==="06-mobile");
  }
  await click("clear");await capture("07-clear");
  await click("stay");assert.ok((await labels()).length);
  await click("clear");await click("accept");
  assert.equal((await labels()).length,0);
  assert.deepEqual(sample.two,["PRED"]);
  await click("save");await status(/已保存 0 条/);
  assert.deepEqual(sample.two,[]);
  checks.push("clear all needs explicit confirmation and save");

  await edit().fill("draft-on-conflict");
  fail="conflict";
  await click("save");await status(/词表已更新/);
  assert.deepEqual(await labels(),["draft-on-conflict"]);
  assert.deepEqual(sample.two,[]);
  await click("reload");await click("stay");
  assert.deepEqual(await labels(),["draft-on-conflict"]);
  await click("reload");await click("accept");await read();
  assert.deepEqual(await labels(),[]);
  await click("close");
  fail="read";await launch();await status(/暂时不可用/);
  assert.ok(await el("editor").isHidden() && await el("save").isDisabled());
  fail="wrong-scope";await click("reload");await status(/读取失败/);
  assert.ok(await el("editor").isHidden());
  await click("reload");await read();
  checks.push("conflict preserves draft, fail closed on load and scope mismatch");

  await click("close");
  const gate=hold();
  await launch();await gate.started;
  await click("personal");await read();
  gate.finish();await gate.complete;
  assert.equal(await selected(),"terms-personal");
  assert.deepEqual(await labels(),sample.personal);
  const slow=hold();
  await edit().fill("after-retry");
  await click("save");await slow.started;
  await esc();assert.ok(await id("review-terms-dialog").isVisible());
  assert.ok(await el("save").isDisabled() && await el("project").isDisabled());
  slow.finish();await slow.complete;await status(/已保存 4 条/);
  await click("close");
  checks.push("late reply and in-flight save protect active scope");

  noProjects=true;
  await page.reload();
  await id("service-state").filter({hasText:"已连接"}).waitFor();
  await launch();await read();
  assert.equal(await selected(),"terms-personal");
  assert.ok(await el("project").isDisabled());
  assert.deepEqual(await labels(),sample.personal);
  await esc();
  assert.deepEqual(errors,[]);
  checks.push("personal terms available with no active project");
  passed=true;
  console.log("PASS review terms",checks.length,"checks",requests.length,"synthetic API requests",snapshots.length,"screens");
} catch(e) {
  if(page && output) await capture("failure").catch(()=>{});
  console.error({checks,errors,requests});
  throw e;
} finally {
  if (output) writeFileSync(join(output,"terms.json"),JSON.stringify({passed,checks,requests,errors,snapshots},null,2)+"\n");
  await browser?.close();
  rmSync(home,{recursive:true,force:true});
}
