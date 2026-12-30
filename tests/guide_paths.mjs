// node tests/guide_paths.mjs [playwright-package] [chromium-executable]
// Exercise the shipped HTML/JS in an offline browser. All records are synthetic.
import assert from "node:assert/strict";
import {existsSync,mkdtempSync,readdirSync,rmSync} from "node:fs";
import {createRequire} from "node:module";
import {homedir,tmpdir} from "node:os";
import {join} from "node:path";
import {fileURLToPath} from "node:url";
import {documentGuides} from "./guide_documents.mjs";

const cached = join(homedir(),".cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright");
const cache = join(homedir(),"Library/Caches/ms-playwright");
const shell = existsSync(cache) && readdirSync(cache).filter(n => n.startsWith("chromium_headless_shell-"))
  .map(n => join(cache,n,"chrome-headless-shell-mac-arm64/chrome-headless-shell")).find(existsSync);
const {chromium} = createRequire(import.meta.url)(process.argv[2] || (existsSync(cached) ? cached : "playwright"));
const root = fileURLToPath(new URL("../papercheck/frontend/",import.meta.url));
const origin = "https://guide.test";
const ids = {projectId:"one",taskId:"current",documentVersion:"ver-2",resultId:"list-2"};
const task = {...ids,originalName:"样本-Z8.docx",format:"docx",status:"completed",createdAt:"2026-12-29T00:59:00Z"};
const older = {...task,taskId:"old",documentVersion:"ver-1",resultId:"list-1",originalName:"早期-Z8.docx"};
const running = {...task,taskId:"busy",resultId:null,status:"reviewing",originalName:"运行-Z8.docx"};
const summary = {planned:1,returnedBatches:1,submittedBatches:1,attempts:1,failedBatches:0,skippedBatches:0,
  returned:1,admitted:0,pending:1,rejected:0,formalLocal:1,formalAI:0,formalJoint:0,exclusions:[]};
const source = n => ({locationId:"loc-"+n,positionText:"第 "+n+" 章 · 第 2 段",excerpt:"仅供测试-Z8 第 "+n+" 处统计数据。"});
const issue = {id:"01",category:"计算错误",severity:"Error",reason:"本轮-Z8 计算依据。",
  directions:["AI04"],ruleIds:["AI04-CALC-PCT"],source:source(1),related:Array.from({length:6},(_,i) => source(i+2))};
const candidate = {id:"candidate-1-1",category:"报告遗漏",decision:"pending",checkCode:"omission",
  reason:"待核-Z8 的分组方法。",checkReason:"请复核-Z8 的适用条件。",source:source(8),related:[]};
const trash = ["material","review","project"].map((kind,i) => ({kind,id:"gone-"+i,projectId:i===2 ? "two" : "one",
  name:"回收-Z8-"+i,deletedAt:"2026-12-29T01:04:00Z",restorable:i!==0}));
const errors = [], reads = [], requests = [];
let emptyTrash = false, documentRoute;

async function fixture(route) {
  const req = route.request(), {origin:host,pathname:path,searchParams:q} = new URL(req.url());
  const reply = json => route.fulfill({json});
  assert.equal(host,origin);
  assert.doesNotMatch(decodeURIComponent(req.url()),/draft-secret|-Z8/);
  if (path.startsWith("/api/") && path !== "/api/reviews/activity") requests.push(path);
  if (documentRoute && path.startsWith("/api/") && !["/api/health","/api/reviews/activity"].includes(path))
    return documentRoute({req,path,q,reply,route});
  // The two accepted POST routes only read the selected list and its history.
  if (path === "/api/chat/list") {
    assert.equal(req.method(),"POST");
    const {findingId,...owner} = req.postDataJSON();
    assert.deepEqual(owner,{...ids,modelConfigId:""});
    assert.ok([issue.id,candidate.id].includes(findingId));
    return reply({...ids,findingId,turns:[],plan:{ready:true,confirm:false,legacy:false,
      model:"guide-test",host:"local.test",thinkingMode:"service",grant:"test-grant",
      files:[task.originalName],reviewCalls:1,chatCalls:0,maxCalls:6,remaining:23}});
  }
  if (path === "/api/triage/list") {
    assert.equal(req.method(),"POST");
    assert.deepEqual(req.postDataJSON(),ids);
    reads.push("triage");
    return reply({...ids,revision:0,items:[candidate],exclusions:[]});
  }
  assert.equal(req.method(),"GET",path);
  if (path === "/" || /^\/[\w-]+\.(js|css)$/.test(path))
    return route.fulfill({path:join(root,path === "/" ? "index.html" : path.slice(1))});
  if (path === "/api/health") return reply({version:"mock"});
  if (path === "/api/projects") return reply({projects:[{projectId:"one",name:"项目-Z8"}]});
  if (path === "/api/reviews/activity") return reply({active:[],unread:[],tourSeen:true});
  if (path === "/api/projects/one/history") return reply({history:[older,running,task]});
  if (path === "/api/trash") {
    assert.equal(q.get("projectId"),ids.projectId);
    reads.push("trash");
    return reply({projectId:ids.projectId,items:emptyTrash ? [] : trash});
  }
  if (path === "/api/reviews/current/results/list-2") {
    assert.equal(q.get("projectId"),ids.projectId);
    assert.equal(q.get("tier"),"strict");
    reads.push("results");
    return reply({...task,reviewSummary:summary,findings:[issue],header:{originalName:task.originalName,
      tier:"strict",checkedScope:{structuralIndex:{sectionCount:8}}}});
  }
  assert.equal(path,"/api/reviews/current/evidence");
  assert.deepEqual(Object.fromEntries(q),{...ids,findingId:issue.id,locationId:issue.source.locationId});
  const located = r => ({...r,kind:"paragraph",found:true,displayText:r.positionText,detail:r});
  reads.push("evidence");
  return reply({...ids,findingId:issue.id,source:located(issue.source),related:issue.related.map(located)});
}

const home = mkdtempSync(join(tmpdir(),"papercheck-guide-"));
const keepShots = !!process.env.PAPERCHECK_UI_SHOTS;
let browser, page, failed = false;
try {
  browser = await chromium.launch({executablePath:process.argv[3] || shell || undefined,headless:true,
    env:{HOME:home,TMPDIR:home,PATH:"/usr/bin:/bin"},downloadsPath:home,
    args:["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND","--no-proxy-server",
      "--disable-notifications","--use-mock-keychain","--password-store=basic"]});
  const wide = {width:1240,height:820}, narrow = {width:375,height:560}, compact = {width:740,height:500};
  const context = await browser.newContext({offline:true,serviceWorkers:"block",locale:"zh-CN",
    timezoneId:"Asia/Shanghai",reducedMotion:"reduce",viewport:wide});
  await context.route("**/*",route => fixture(route).catch(e => {errors.push(e.stack);return route.abort();}));
  page = await context.newPage();
  page.setDefaultTimeout(5000);
  page.on("pageerror",e => errors.push(e.stack));
  page.on("download",() => errors.push("Unexpected download"));
  page.on("filechooser",() => errors.push("Unexpected file chooser"));
  page.on("popup",() => errors.push("Unexpected popup"));
  const el = name => page.locator("#"+name);
  const click = name => el(name).click();
  const hidden = name => el(name).waitFor({state:"hidden"});
  const escape = () => page.keyboard.press("Escape");
  const focusIn = async selector => assert.ok(await page.locator(selector).evaluate(e => e.contains(document.activeElement)),selector);
  const input = el("inspect-input"), content = el("inspect-content"), layer = el("tour-layer");
  const active = () => page.locator('#inspect-tabs [aria-pressed="true"]').getAttribute("data-inspect-command");
  const cmd = key => page.locator('#inspect-tabs [data-inspect-command="'+key+'"]');
  const next = () => el("tour-next").press("Enter");
  const shot = name => keepShots && page.screenshot({path:join(home,name+".png")});

  // Verify the actual highlighted node, hit testing, viewport and keyboard focus at each stop.
  async function step(scope) {
    await page.locator('#tour-layer[data-context="'+scope+'"]:not([hidden])').waitFor();
    const s = await layer.evaluate(async host => {
      await new Promise(requestAnimationFrame);
      const byId = id => document.getElementById(id), target = Onboarding.target();
      const card = byId("tour-card"), ring = byId("tour-focus").getBoundingClientRect();
      const box = card.getBoundingClientRect(), rect = target.getBoundingClientRect();
      const inset = parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--window-inset")) || 0;
      const inside = r => r.left >= -1 && r.top >= inset-1 && r.right <= innerWidth+1 && r.bottom <= innerHeight+1 &&
        r.width > 0 && r.height > 0;
      const overlap = (a,b) => Math.min(a.right,b.right) > Math.max(a.left,b.left) + 1 &&
        Math.min(a.bottom,b.bottom) > Math.max(a.top,b.top) + 1;
      const controls = [...card.querySelectorAll("button:not([hidden])")].every(button => {
        const r = button.getBoundingClientRect();
        return inside(r) && button.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2));
      });
      // The decorative arrow extends past the card. Measure the text and controls independently.
      const copy = byId("tour-copy");
      return {name:host.dataset.target,direct:host.dataset.direct==="true",last:byId("tour-next").dataset.last==="true",
        copy:byId("tour-copy").innerText,owner:host.closest("dialog")?.id,control:target.id,
        selection:!!target.closest("#history-selection,.history-check"),disabled:!!target.disabled,
        command:target.dataset.inspectCommand,center:[ring.x+ring.width/2,ring.y+ring.height/2],
        layout:inside(box) && inside(ring) && overlap(rect,ring) && !overlap(box,ring) &&
          controls && card.contains(document.activeElement) && copy.scrollWidth <= copy.clientWidth+1,
        checks:{card:inside(box),ring:inside(ring),controls,highlight:overlap(rect,ring),overlap:overlap(box,ring),
          focus:document.activeElement.id,copyOverflow:copy.scrollWidth-copy.clientWidth}};
    });
    assert.ok(s.layout,JSON.stringify(s));
    assert.equal(s.disabled,false,s.name);
    assert.doesNotMatch(s.copy,/-Z8|draft-secret/);
    return s;
  }

  async function walk(scope,visit = () => {}) {
    const seen = [], count = requests.length;
    for (let i=0;i<35;i++) {
      const s = await step(scope);
      assert.ok(!seen.includes(s.name),"Repeated step "+s.name);
      seen.push(s.name);
      if (await visit(s)) {
        // Clicking the highlighted inspection entry opens exactly one local conversation.
        await el("inspect-selection").filter({hasText:"guide-test"}).waitFor();
        assert.deepEqual(requests.slice(count),["/api/chat/list"],scope+" triggered unrelated requests");
        return seen;
      }
      await next();
      if (s.last) {
        await hidden("tour-layer");
        assert.equal(requests.length,count,scope+" triggered a request");
        return seen;
      }
    }
    assert.fail("Tour failed to finish: "+scope);
  }

  async function enterFrom(scope,start,selector,name) {
    await click(start);
    const seen = await walk(scope,async s => {
      if (s.name!==name) return;
      assert.ok(s.direct,name);
      const target = page.locator(selector).first();
      assert.ok(await target.evaluate(node => node === Onboarding.target()),selector);
      await target.click();
      return true;
    });
    assert.ok(seen.includes(name),seen.join(", "));
    await el("inspect-dialog").waitFor();
    assert.equal((await step("inspect")).name,"inspect-chat");
  }

  async function inspectTour(item,tag) {
    const copy = [];
    const seen = await walk("inspect",async s => {
      assert.equal(s.owner,"inspect-dialog");
      assert.equal(s.direct,false,s.name);
      const key = s.name.slice("inspect-".length);
      if (key==="chat") {
        assert.equal(s.command,"chat");
        assert.equal(await active(),"chat");
        assert.ok((await el("inspect-origin").innerText()).includes(item.reason));
        assert.ok((await el("inspect-origin").innerText()).includes(item.source.excerpt));
      }
      if (["trace","evidence","why","scope"].includes(key)) {
        assert.equal(s.command,key);
        assert.equal(await active(),key);
        const text = await content.innerText();
        if (key==="evidence") assert.ok(text.includes(item.source.excerpt));
        if (key==="why") assert.ok(text.includes(item.reason));
        if (key==="scope") assert.match(text,/整份报告|核查范围/);
      }
      if (key==="jump") {
        assert.equal(await active(),"evidence");
        assert.ok(await page.evaluate(() => Onboarding.target().matches("[data-inspect-source]")));
      }
      if (["menu","model","input"].includes(key)) assert.equal(s.control,s.name);
      if (key==="submit") assert.equal(s.control,"inspect-query");
      if (["jump","submit"].includes(key)) {
        await page.mouse.click(...s.center);
        assert.equal(await layer.getAttribute("data-target"),s.name);
      }
      if (tag && ["jump","submit"].includes(key)) await shot(tag+"-"+key);
      copy.push(s.copy);
    });
    assert.deepEqual(seen,["inspect-chat","inspect-evidence","inspect-jump","inspect-why","inspect-scope",
      "inspect-trace","inspect-menu","inspect-model","inspect-input","inspect-submit"]);
    for (const text of ["资料","模型","发送","停止","重试","换行","单独保存"])
      assert.ok(copy.join("\n").includes(text),text);
    await focusIn("#inspect-dialog");
    assert.ok(await el("inspect-dialog").isVisible());
  }

  await page.goto(origin);
  await page.evaluate(() => document.documentElement.style.setProperty("--window-inset","32px"));
  await click("btn-history-home");
  await el("history-source-note").filter({hasText:"3 条"}).waitFor();
  await click("btn-tour");
  const historySteps = await walk("history",async s => {
    if (["history-search","btn-history-select","btn-trash"].includes(s.name)) assert.equal(s.control,s.name);
    if (s.name==="history-more")
      assert.ok(await page.evaluate(() => Onboarding.target().matches("#history-list .history-item > .trash-more")));
    if (["history-row","history-more","btn-history-select"].includes(s.name)) {
      assert.equal(s.direct,false);
      await page.mouse.click(...s.center);
      assert.ok(await el("history-selection").isHidden());
      assert.ok(await el("trash-menu").isHidden());
      assert.equal((await step("history")).name,s.name);
    }
  });
  for (const name of ["history-search","history-row","history-more","btn-history-select","btn-trash"])
    assert.ok(historySteps.includes(name),historySteps.join(", "));
  assert.ok(await el("history-selection").isHidden());
  await click("btn-history-select");
  await el("history-select-all").check();
  await el("history-selected").filter({hasText:"已选 2 条"}).waitFor();
  assert.ok(await page.locator('[data-task="busy"] .history-check').isDisabled());
  await el("history-search").fill("样本");
  await el("history-selected").filter({hasText:"已选 1 条"}).waitFor();
  await click("btn-tour");
  let explainedSelection = false;
  const multi = await walk("history",async s => {
    if (s.selection) explainedSelection = true;
    if (s.name==="btn-history-select" || s.selection) assert.equal(s.direct,false,s.name);
    if (s.name==="btn-history-trash") {
      await shot("history-selection");
      await page.mouse.click(...s.center);
      assert.ok(await el("trash-confirm-dialog").isHidden());
    }
  });
  assert.ok(explainedSelection,"The guide skipped multi-select controls");
  assert.ok(multi.includes("history-select-all") && multi.includes("btn-history-trash"));
  assert.ok(!multi.includes("history-more"));
  await click("btn-tour");
  await escape();
  await hidden("tour-layer");
  assert.equal(await el("history-search").inputValue(),"样本");
  assert.equal(await page.locator("#history-list .history-check:checked").count(),1);
  assert.ok(await el("trash-confirm-dialog").isHidden());
  await escape();
  await hidden("history-selection");
  await el("history-search").fill("");

  for (emptyTrash of [false,true]) {
    await click("btn-trash");
    await el("trash-status").filter({hasText:emptyTrash ? "为空" : "3 项"}).waitFor();
    if (!emptyTrash) {
      assert.ok(await page.locator('[data-kind="material"] .trash-restore').isDisabled());
      assert.ok(await page.locator('[data-kind="project"] .trash-restore').isEnabled());
    }
    await click("btn-tour-trash");
    const trashSteps = await walk("trash",async s => {
      assert.equal(s.owner,"trash-dialog");
      if (s.name==="trash-restore") await shot("trash-restore");
      const action = await page.evaluate(() => {
        const selector = ".trash-restore,.trash-purge,#trash-purge-all";
        const t = Onboarding.target();
        return t.matches(selector) || !!t.querySelector(selector);
      });
      if (action) {
        assert.equal(s.direct,false,s.name);
        await page.mouse.click(...s.center);
        assert.ok(await el("trash-confirm-dialog").isHidden());
      }
    });
    assert.deepEqual(trashSteps,emptyTrash ? ["trash-scope","trash-status"] :
      ["trash-scope","trash-restore","trash-purge","trash-purge-all","trash-status"]);
    assert.equal(await el("trash-list").locator(".trash-item").count(),emptyTrash ? 0 : 3);
    await focusIn("#btn-tour-trash");
    await click("trash-close");
  }
  assert.deepEqual(reads,["trash","trash"]);

  // A guide entered through an existing detail must return to the exact pre-tour view.
  await page.locator('.history-item[data-task="current"] > button').click();
  const open = page.locator("#findings-body .inspect-open");
  await open.click();
  await cmd("evidence").click();
  await input.fill("draft-secret 尚未提交的输入");
  const before = await content.evaluate(e => { e.scrollTop=79;return e.scrollTop; });
  assert.ok(before>0);
  await click("btn-tour-inspect");
  await inspectTour(issue,"wide");
  assert.equal(await active(),"evidence");
  assert.equal(await input.inputValue(),"draft-secret 尚未提交的输入");
  assert.equal(await content.evaluate(e => e.scrollTop),before);
  await focusIn("#btn-tour-inspect");
  await click("btn-tour-inspect");
  await next();
  await el("tour-back").click();
  assert.equal((await step("inspect")).name,"inspect-chat");
  await page.keyboard.press("Tab");
  await focusIn("#inspect-dialog");
  await escape();
  await hidden("tour-layer");
  assert.equal(await active(),"evidence");
  assert.equal(await input.inputValue(),"draft-secret 尚未提交的输入");
  await focusIn("#btn-tour-inspect");

  // Preserve the highlighted command, even when a menu was already open at tour start.
  await page.setViewportSize(compact);
  await input.fill("/");
  await input.press("ArrowDown");
  const menu = el("inspect-commands");
  const selected = await input.getAttribute("aria-activedescendant");
  assert.equal(selected,"inspect-option-evidence");
  await click("btn-tour-inspect");
  await hidden("inspect-commands");
  await inspectTour(issue,"compact");
  assert.ok(await menu.isVisible());
  assert.equal(await input.getAttribute("aria-activedescendant"),selected);
  assert.equal(await input.inputValue(),"/");
  await input.press("Escape");
  await hidden("inspect-commands");
  await page.setViewportSize(wide);

  // Four explicit slash commands always stay local. A draft survives ordinary tab changes.
  const queryStart = requests.length;
  for (const key of ["why","trace","scope","evidence"]) {
    await input.fill("/" + key);
    await input.press("Enter");
    assert.equal(await active(),key);
    assert.match(await el("inspect-status").innerText(),/本机|本地/);
  }
  await input.fill("原文在哪一页？");
  await cmd("chat").click();
  assert.equal(await input.inputValue(),"原文在哪一页？");
  await cmd("evidence").click();
  await input.fill("/export-draft-secret");
  await input.press("Enter");
  assert.equal(await active(),"evidence");
  assert.match(await el("inspect-status").innerText(),/请选择|命令/);
  assert.deepEqual(requests.slice(queryStart),[],"Local query made a service request");
  await escape();
  await hidden("inspect-dialog");
  await focusIn("#findings-body .inspect-open");
  assert.deepEqual(reads,["trash","trash","results"]);

  await enterFrom("results","btn-tour","#findings-body .inspect-open","inspect-open");
  await page.setViewportSize(narrow);
  await inspectTour(issue,"narrow");
  await escape();
  await hidden("inspect-dialog");
  await page.setViewportSize(wide);
  await page.locator("#findings-body .col-source .loc-link").click();
  await el("evidence-body").filter({hasText:issue.source.excerpt}).waitFor();
  await enterFrom("evidence","btn-tour-evidence","#btn-inspect-evidence","btn-inspect-evidence");
  await escape();
  await hidden("tour-layer");
  await focusIn("#inspect-dialog");
  await escape();
  await hidden("inspect-dialog");
  await focusIn("#btn-inspect-evidence");
  await click("btn-evidence-close");

  await click("triage-open");
  await el("triage-reason").filter({hasText:candidate.reason}).waitFor();
  await page.setViewportSize(narrow);
  await enterFrom("triage","btn-tour-triage","#triage-inspect","triage-inspect");
  await inspectTour(candidate,"candidate");
  await escape();
  await hidden("inspect-dialog");
  await focusIn("#triage-inspect");
  assert.equal(await el("triage-state").innerText(),"待核实");
  await escape();
  await hidden("triage-dialog");
  await focusIn("#triage-open");
  assert.equal(await page.locator("dialog[open],#tour-layer:not([hidden]),[inert]").count(),0);
  assert.deepEqual(reads,["trash","trash","results","evidence","triage"]);
  assert.deepEqual(errors,[]);
  console.log("PASS guide paths: inspection, evidence, triage, history, selection and trash");
  await documentGuides({page,el,click,hidden,escape,focusIn,walk,shot,wide,compact,narrow,
    install:handler => {documentRoute=handler;}});
  assert.deepEqual(errors,[]);
  console.log("PASS document guides: comparison, rounds, Office and materials");
  if (keepShots) console.log(home);
} catch (error) {
  failed = true;
  await page?.screenshot({path:join(home,"failed.png")}).catch(() => {});
  console.error(home,errors);
  throw error;
} finally {
  await browser?.close();
  if (!failed && !keepShots) rmSync(home,{recursive:true,force:true});
}
