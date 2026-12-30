// Offline rendering and accessibility checks for ProgressView, using only synthetic task snapshots.
// node scripts/check_progress_view.mjs [playwright-package] [chromium-executable]
import { strict as assert } from "node:assert";
import { existsSync, mkdtempSync, readdirSync, readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { homedir, tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const [playwright, executable] = process.argv.slice(2);
const cached = join(homedir(), ".cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright");
const { chromium } = createRequire(import.meta.url)(playwright || (existsSync(cached) ? cached : "playwright"));
const cache = join(homedir(), "Library/Caches/ms-playwright");
const installed = existsSync(cache) && readdirSync(cache).filter(n => n.startsWith("chromium_headless_shell-"))
  .map(n => join(cache, n, "chrome-headless-shell-mac-arm64/chrome-headless-shell")).find(existsSync);
const out = mkdtempSync(join(tmpdir(), "papercheck-progress-ui-"));
const frontend = fileURLToPath(new URL("../papercheck/frontend/", import.meta.url));
const markup = readFileSync(join(frontend, "index.html"), "utf8").replace(/<script src="(?!progress-view\.js")[^"]+"><\/script>/g, "");
const origin = "https://progress.test";
const browser = await chromium.launch({headless:true, executablePath:executable || installed || undefined});
const context = await browser.newContext({viewport:{width:1120,height:760}, offline:true, serviceWorkers:"block", locale:"zh-CN"});
const page = await context.newPage();
const errors = [];
page.on("pageerror", e => errors.push(e.message));
await context.route("**/*", route => {
  const url = route.request().url();
  if (url === origin + "/") return route.fulfill({contentType:"text/html",body:markup});
  if ([origin + "/styles.css", origin + "/onboarding.css", origin + "/review-terms.css", origin + "/inspection.css", origin + "/progress-view.js"].includes(url))
    return route.fulfill({path:join(frontend, new URL(url).pathname)});
  errors.push(url);
  return route.abort();
});
const task = {
  projectId:"sample", taskId:"sample-round", originalName:"审查界面示例报告.pdf", documentVersion:"demo", format:"pdf",
  status:"reviewing", modelCallLimit:96, pdfVision:true, modelIdentity:{model:"示例模型"},
  coverage:{totalPages:134, modelReview:{calls:24}, pdfVision:{status:"running", plannedPages:[1,2,3]}},
  progress:{phase:"ai", step:"semantic", unit:"batches", processed:18, total:48, elapsedMs:266000,
    stageMs:{reading:18000,local:32000,ai:216000,saving:0}, stepMs:{vision:73000,semantic:143000},
    lastProgressAt:"2026-12-01T00:00:00Z", inFlight:3, planAdjusted:true, timingAvailable:true}
};
const options = {fresh:"ok",sinceSyncSec:0,notifyOnFinish:true,permission:"granted"};
const sample = (fields={}, progress={}) => ({...task,...fields,progress:{...task.progress,...progress}});
const result = sample({status:"partial",resultId:"saved",coverage:{modelReview:{status:"partial"}}},
  {phase:"finished",step:"done",stageMs:{...task.progress.stageMs,saving:1000},elapsedMs:267000});
const loc = id => page.locator("#" + id);
const content = id => loc(id).innerText();
async function render(record=task, flags={}, mode="render") {
  await page.evaluate(({record, flags, mode}) => {
    const id = name => document.getElementById(name);
    const active = mode === "render" ? "status" : mode === "notice" ? "results" : "home";
    document.body.dataset.page = active;
    for (const [page, selector] of [["status","status-panel"],["results","results-panel"],["home","dropzone"]])
      id(selector).hidden = active !== page;
    if (mode !== "mini") ProgressView.mini(null);
    id("btn-pause").hidden = record?.status !== "reviewing";
    id("btn-pause").disabled = !!flags.pausing;
    id("btn-cancel").textContent = record?.status === "reviewing" ? "收起进度" : "返回选稿";
    id("btn-view-results").hidden = !record?.resultId;
    id("btn-view-results").textContent = flags.readyPending ? "重新读取清单" : "查看清单";
    id("failed-section").hidden = record?.status !== "failed";
    id("failed-reason").textContent = "模型验证失败。请检查模型设置。";
    id("interrupted-section").hidden = record?.status !== "interrupted";
    id("interrupted-reason").textContent = "继续时沿用原模型与发送范围。";
    id("btn-resume").textContent = "继续剩余 1 批";
    id("status-vision").hidden = !record?.coverage?.pdfVision;
    id("status-vision").querySelector("summary").textContent =
      "图文复核 · 复核中 · 转录 30/30 批 · 文字 18/48 批 · 计划读图 60 页 · 预计 78 次 · 上限 96 次";
    id("results-file").textContent = record?.originalName || "";
    id("results-count").textContent = "严格档 0 条（Error 0 / Warning 0）";
    id("coverage-note").hidden = record?.status !== "partial";
    id("coverage-note").textContent = "正文第 49–134 页与 44 个图页待核实。";
    ProgressView.settings(flags);
    ProgressView[mode](record, flags);
  },{record,flags:{...options,...flags},mode});
}
async function shot(name, width=1120, height=760) {
  await page.setViewportSize({width,height});
  await page.screenshot({path:join(out,name + ".png")});
  const fit = await page.evaluate(() => ["workspace","activity-strip","status-panel"].every(id => {
    const el = document.getElementById(id);
    return el.hidden || el.scrollWidth <= el.clientWidth + 1;
  }));
  assert(fit, name + " horizontal overflow");
}
try {
  await page.goto(origin);
  await page.evaluate(() => {
    const ids = Array.from(document.querySelectorAll("[id]"), e => e.id);
    if (new Set(ids).size !== ids.length) throw new Error("Duplicate element id");
    for (const id of ["progress-details","progress-refresh","progress-notify-settings","notify-enabled",
      "notify-settings","activity-open","activity-later","activity-dismiss","activity-refresh","activity-count",
      "activity-choice","activity-choice-note","activity-stay","activity-switch","history-unread","result-notice-coverage",
      "status-task-name","status-badge","status-model","status-vision","progress-section","progress-bar-fill",
      "progress-text","status-detail","btn-pause","btn-cancel","btn-view-results","btn-resume"]) {
      if (!document.getElementById(id)) throw new Error("Missing DOM id " + id);
    }
    document.documentElement.style.setProperty("--window-inset","32px");
    document.getElementById("project-select").add(new Option("示例项目"));
    document.getElementById("service-state").textContent = "本机服务已连接";
    document.getElementById("service-dot").classList.add("ok");
  });
  await render();
  assert.equal(await content("progress-text"),"18 / 48 批");
  assert.equal(await content("progress-elapsed"),"本轮已用 04:26");
  assert.equal(await loc("progress-bar").getAttribute("aria-valuenow"),"18");
  assert.equal(await page.locator("#progress-stages [aria-current] small").innerText(),"03:36");
  await shot("01-review");
  await shot("02-review-small",740,500);
  assert(await loc("btn-pause").evaluate(el => el.getBoundingClientRect().bottom <= innerHeight));
  assert(!(await loc("status-vision").isVisible()));
  await shot("03-review-narrow",390,844);
  await page.setViewportSize({width:1120,height:760});
  await page.locator("#progress-details > summary").click();
  await page.evaluate(() => {
    window.announcements = 0;
    new MutationObserver(() => window.announcements++).observe(document.getElementById("progress-announcement"),
      {subtree:true,childList:true,characterData:true});
  });
  await render(task,{elapsedMs:267000,stageMs:{...task.progress.stageMs, ai:217000}});
  assert.equal(await page.evaluate(() => window.announcements),0);
  assert(await loc("progress-details").evaluate(e => e.open));
  assert(await loc("status-vision").isVisible());
  await shot("04-detail");
  await page.locator("#progress-details > summary").click();
  await render({...task,progress:undefined},{waitingOnly:true,waitingMs:8000});
  assert(await loc("status-vision").isVisible());
  assert.equal(await content("progress-elapsed"),"本次等待 00:08");
  await render(sample({format:"docx",pdfVision:false,coverage:{totalPageCount:47,structuralIndex:{sectionCount:47}}}));
  assert.equal(await content("progress-meta"),"DOCX · 示例模型");
  await render(sample({format:"docx",pdfVision:false,coverage:{totalPageCount:47,fixedPreviewPageCount:21}}));
  assert.equal(await content("progress-meta"),"21 页 · 示例模型");
  await render(sample({status:"queued"},{phase:"queued",step:"preparing",waitingMs:1234}));
  assert.equal(await content("progress-elapsed"),"本次等待 00:01");
  assert.equal(await loc("progress-bar").getAttribute("aria-valuenow"),null);
  await render(sample({status:"indexing"},{phase:"reading",step:"indexing",unit:null,total:null,processed:null}));
  assert.equal(await page.locator("#progress-stages [aria-current]").count(),1);
  await render(sample({}, {phase:"local",step:"checking",unit:"checks",processed:6,total:9}));
  assert.equal(await content("progress-text"),"6 / 9 项");
  await render(sample({}, {step:"vision",unit:null,total:null,processed:null}),{fresh:"lost",sinceSyncSec:15});
  assert.equal(await loc("progress-bar-fill").evaluate(e => getComputedStyle(e).animationPlayState),"paused");
  await render(sample({}, {step:"vision",processed:12,total:30,restricted:1,skipped:2}));
  assert.equal(await content("progress-text"),"12 / 30 批");
  assert.match(await content("progress-limit"),/1 批受限.*跳过 2 批/);
  await render(sample({coverage:{...task.coverage,chapterReview:{vision:{skipped:1}}}}));
  assert.match(await content("progress-limit"),/部分图页待核实/);
  await render(task,{permission:"unknown"});
  assert.equal(await content("progress-notify-text"),"离开文档自查后，审查结束会提醒你");
  await render(task,{permission:"unknown",notifyOnFinish:false});
  assert.equal(await content("progress-notify-text"),"结束时在应用内提醒");
  await render(sample({}, {step:"semantic",processed:24,total:48}),{elapsedMs:3612000});
  assert.equal(await content("progress-text"),"24 / 48 批");
  assert.equal(await content("progress-elapsed"),"本轮已用 01:00:12");
  await render(task,{fresh:"slow",sinceProgressSec:64});
  assert.match(await content("status-detail"),/本机连接正常/);
  await render(task,{fresh:"lost",sinceSyncSec:15,permission:"denied"});
  assert.equal(await content("progress-text"),"18 / 48 批");
  assert(await loc("progress-refresh").isVisible());
  assert(await loc("progress-notify-settings").isVisible());
  await shot("05-lost",740,500);
  await render(sample({}, {processed:0,total:4}));
  assert.equal(await loc("progress-bar").getAttribute("aria-valuenow"),"0");
  await render(sample({}, {processed:3,total:4}),{pausing:true});
  assert.match(await content("status-detail"),/正在暂停/);
  await render(sample({status:"interrupted"},{processed:3,total:4,interruptKind:"manual"}));
  assert.equal(await content("progress-text"),"3 / 4 批");
  assert.equal(await content("status-badge"),"已暂停");
  await shot("06-paused",740,500);
  assert(await loc("btn-resume").evaluate(el => el.getBoundingClientRect().bottom <= innerHeight));
  await render(sample({status:"interrupted"},{interruptKind:"unexpected"}));
  assert.match(await content("progress-action"),/中断/);
  await render(sample({status:"interrupted"},{interruptKind:"exit"}));
  assert.match(await content("progress-action"),/退出前已暂停/);
  await render(sample({status:"aggregating"},{phase:"saving",step:"aggregating"}));
  assert.equal(await loc("progress-bar").getAttribute("aria-valuenow"),null);
  await page.emulateMedia({reducedMotion:"reduce"});
  assert.equal(await loc("progress-bar-fill").evaluate(e => getComputedStyle(e).animationName),"none");
  await render(result,{readyPending:true});
  assert.match(await content("progress-action"),/确认清单/);
  await render(result,{readyPending:true,readError:true});
  assert.match(await content("progress-action"),/暂未读取到清单/);
  assert(!(await loc("progress-bar").isVisible()));
  await render(sample({status:"failed"}));
  assert.match(await content("progress-action"),/未生成清单/);
  assert(!(await loc("progress-bar").isVisible()));
  await shot("07-failed",740,500);
  await render(result,{notice:true},"notice");
  assert.match(await content("result-notice"),/部分内容待核实/);
  await shot("08-partial",1120,760);
  await shot("09-partial-small",740,500);
  await render({...result,status:"completed"},{notice:true},"notice");
  assert.match(await content("result-notice"),/审查完成/);
  await render(task,{},"mini");
  await shot("10-mini",740,500);
  await render(result,{notice:true,unread:2},"mini");
  assert(await loc("activity-dismiss").isVisible());
  assert(await loc("activity-later").isVisible());
  await shot("11-unread",740,500);
  await page.evaluate(() => document.body.classList.add("compact"));
  assert(await loc("activity-count").isVisible());
  await shot("12-unread-narrow",390,844);
  await page.evaluate(() => {
    document.body.classList.remove("compact");
    document.body.dataset.page = "history";
    document.getElementById("dropzone").hidden = true;
    document.getElementById("history-panel").hidden = false;
    document.getElementById("history-unread").hidden = false;
    document.getElementById("history-unread").textContent = "查看未读（2）";
    document.getElementById("history-source-note").textContent = "共 2 条记录";
  });
  await shot("13-history",740,500);
  assert(await loc("history-unread").evaluate(button => {
    const search = document.getElementById("history-search").getBoundingClientRect();
    const rect = button.getBoundingClientRect();
    return rect.right <= search.left && rect.top < search.bottom;
  }));
  await page.evaluate(() => {
    document.getElementById("settings-overlay").hidden = false;
    document.getElementById("settings-overlay").showModal();
  });
  await page.setViewportSize({width:1120,height:760});
  for (const permission of ["granted","unknown","denied","web","unavailable"]) {
    await page.evaluate(permission => ProgressView.settings({permission,notifyOnFinish:true}),permission);
    assert.equal(await loc("notify-settings").isVisible(),permission === "denied");
    assert.equal(await loc("notify-enabled").isVisible(),permission !== "web");
    if (permission === "unavailable") assert.match(await loc("notify-explanation").innerText(),/已保留应用内提醒/);
    if (permission !== "denied") continue;
    assert(await loc("notify-enabled").evaluate(e => e.form === null));
    await loc("notify-enabled").uncheck();
    assert(await loc("settings-overlay").isVisible());
    await shot("14-preferences",740,500);
  }
  assert.deepEqual(errors,[]);
  console.log("ProgressView offline checks passed",out);
} finally {
  await browser.close();
}
