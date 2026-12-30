// Launched by verify_pdf_ui.py. All application requests reach the real loopback server.
import { strict as assert } from "node:assert";
import { createHash } from "node:crypto";
import { mkdirSync, readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { join } from "node:path";

const [port, temp, playwright, executable] = process.argv.slice(2);
const { session, token, previews } = JSON.parse(readFileSync(0, "utf8"));
assert(/^\d{1,5}$/.test(port) && /^[a-f0-9]{64}$/.test(session));
assert.equal(token, "offline-synthetic-only");
const { chromium } = createRequire(import.meta.url)(playwright);
const origin = "http://127.0.0.1:" + port;
const out = join(temp, "screens");
mkdirSync(out);
const browser = await chromium.launch({headless:true, executablePath:executable || undefined,
  args:["--disable-background-networking", "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"]});
const context = await browser.newContext({viewport:{width:1504, height:1050}, locale:"zh-CN", serviceWorkers:"block"});
await context.addCookies([{name:"pc_session", value:session, url:origin, httpOnly:true, sameSite:"Strict"}]);
const page = await context.newPage();
page.setDefaultTimeout(15000);
const errors = [], requests = [], ids = {}, shots = [];
const report = {browser:"Chromium " + browser.version(), tests:{}, screenshots:shots};
await context.route("**/*", route => {
  const req = route.request(), url = new URL(req.url());
  if (url.origin !== origin) {
    errors.push("Unexpected browser origin");
    return route.abort();
  }
  if (url.pathname === "/api/model/session" && req.postDataJSON().remember !== false) {
    errors.push("Refused persistent profile");
    return route.abort();
  }
  requests.push(url.pathname);
  return route.continue();
});
page.on("pageerror", e => errors.push(e.name));
page.on("response", res => {
  if (res.status() >= 400) errors.push(res.status() + " " + new URL(res.url()).pathname);
});
const el = id => page.locator("#" + id);
const click = id => el(id).click();
const count = suffix => requests.filter(p => p.endsWith("/" + suffix)).length;
const file = tag => "PDF图文试审-" + tag + ".pdf";
const row = tag => page.locator(".history-item").filter({hasText:file(tag)});
const waitText = (id, s) => el(id).filter({hasText:s}).waitFor();
const response = fn => page.waitForResponse(r => fn(new URL(r.url())), {timeout:30000});
const identity = data => Object.fromEntries(["projectId","taskId","resultId","documentVersion"].map(k => [k,data[k]]));
const has = (text, ...terms) => terms.forEach(s => assert(text.includes(s), s + " missing in " + text));
async function screenshot(name) {
  shots.push(name + ".png");
  await page.screenshot({path:join(out, shots.at(-1)), animations:"disabled"});
}
async function setup() {
  await page.goto(origin);
  await waitText("service-state","已连接");
  await el("tour-layer").waitFor({state:"visible"});
  assert.equal(await el("tour-layer").getAttribute("data-target"),"btn-open-settings");
  const [tour] = await Promise.all([response(url => url.pathname.endsWith("/activity/preferences")),
    click("btn-open-settings")]);
  assert.equal((await tour.json()).tourSeen,true);
  assert(await el("tour-layer").isHidden());
  assert.equal(count("start")+count("upload")+count("session"),0);
  await click("btn-new-model");
  await el("cfg-endpoint").fill("https://api.deepseek.com/v1");
  await el("cfg-model").fill("deepseek-flash");
  assert.equal(await el("cfg-remember").isChecked(), false);
  await el("cfg-key").fill(token);
  const [res] = await Promise.all([response(url => url.pathname === "/api/model/session"), click("btn-save-settings")]);
  assert.equal(res.status(),201);
  const {configured, imageSupported, remote, host, model, modelConfigId} = await res.json();
  assert(configured && imageSupported === true && remote);
  assert.equal(host, "api.deepseek.com");
  assert.equal(model, "deepseek-flash");
  await waitText("model-state-text",model);
  assert.equal(await el("cfg-key").inputValue(),"");
  report.profile = {configured, imageSupported, remote, host, model};
  return modelConfigId;
}
async function review(tag, profileId, history = false) {
  const expected = tag === "A" ? 1 : 0;
  if (!history) {
    await el("file-input").setInputFiles(join(temp,file(tag)));
    await waitText("pending-note","整页或局部图片");
    has(await el("pending-note").innerText(),"api.deepseek.com","开启思考","按实际内容安排请求","费用");
    assert.equal(count("upload"),tag === "A" ? 0 : 1);
    if (tag === "A") await screenshot("01-发送范围");
    const [res, result] = await Promise.all([response(u => u.pathname.endsWith("/upload")),
      response(u => u.pathname.includes("/results/")), click("btn-start-review").then(()=>click("scope-confirm"))]);
    assert.equal(res.status(),201);
    const headers = res.request().headers();
    assert.equal(headers["x-papercheck-model"],profileId);
    assert.equal(headers["x-papercheck-pdf-vision"],"1");
    assert.equal(headers["x-papercheck-call-limit"],"all");
    const data = await result.json();
    ids[tag] = identity(data);
    assert.equal(data.projectId, headers["x-papercheck-project"]);
    assert.equal(data.header.originalName,file(tag));
    assert.equal(data.header.tier,"strict");
    assert.equal(data.findings.length,expected);
    if (expected) {
      const finding = data.findings[0];
      assert.equal(finding.ruleId,"MODEL-PDF-VISION");
      assert.equal(finding.category,"前后矛盾");
      assert.equal(finding.severity,"Warning");
      assert.equal(finding.related.length,2);
      assert(finding.related.every(r => r.extractedBy === "vision"));
    }
  } else {
    await click("btn-history-home");
    await row(tag).waitFor();
    assert.equal(await page.locator(".history-item").count(),2);
    for (const code of ["A","B"]) has(await row(code).innerText(),"图页复核 2/2 页","文字 1/1 批","回看结果");
    if (tag === "B") await screenshot("08-审查历史");
    const [res] = await Promise.all([response(u => u.pathname.includes("/results/")),row(tag).locator("button").click()]);
    const reopened = await res.json();
    assert.deepEqual(identity(reopened),ids[tag]);
    assert.equal(reopened.findings.length,expected);
    report.tests[tag].historyReopened = true;
  }
  await waitText("results-file",file(tag));
  await waitText("results-count","严格档");
  const label = await el("results-count").innerText();
  has(label,"严格档 " + expected + " 条");
  assert.equal(await el("results-version").getAttribute("title"),ids[tag].documentVersion);
  assert.equal(await el("findings-body").locator("tr").count(),expected);
  if (!expected) await waitText("findings-empty","本档零条发现");
  await el("btn-vision-records").waitFor();
  await el("results-vision").locator("summary").click();
  const scope = await el("results-vision").innerText();
  has(scope,"图页复核 2/2 页","本轮已计 5 次","次数含预留和自动补查","文字 1/1 批","已返回转录记录 · 第 1–2 页");
  if (!history) {
    report.tests[tag] = {label,scope,records:[],evidence:[]};
    await screenshot(tag === "A" ? "02-A-前后矛盾" : "07-B-零条发现");
  }
}
async function validatePreview(res, tag, number, img) {
  assert.equal(res.status(),200);
  assert.equal(res.headers()["content-type"],"image/png");
  const url = new URL(res.url());
  for (const [key,value] of Object.entries(ids[tag])) {
    if (key === "projectId" && url.pathname.endsWith("/pdf-vision"))
      assert.equal(url.pathname,"/api/projects/" + value + "/pdf-vision");
    else assert.equal(url.searchParams.get(key),value);
  }
  const hash = createHash("sha256").update(await res.body()).digest("hex");
  assert.equal(hash,previews[tag][number]);
  await img.waitFor();
  const dimensions = await img.evaluate(async image => {
    await image.decode();
    return [image.naturalWidth,image.naturalHeight];
  });
  assert(dimensions[0] > 900 && dimensions[1] > 1200);
  return {page:number, dimensions, pngSha256:hash};
}
async function evidence() {
  const item = el("findings-body").locator("tr");
  has(await item.locator(".col-category").innerText(),"前后矛盾","AI 读图");
  const source = await item.locator(".col-excerpt").innerText();
  const related = await item.locator(".comparison-quote").allTextContents();
  const reason = await item.locator(".col-reason").innerText();
  has(source,"安慰剂组有 27 人进入延长期");
  has(related[0],"安慰剂组","进入延长期","N = 30");
  has(related[1],"安慰剂组","数据截止时仍在延长期","N = 27");
  has(reason,"进入延长期","30","27","仍在延长期");
  Object.assign(report.tests.A,{source,related,reason});
  const positions = item.locator(".loc-link");
  assert.equal(await positions.count(),1 + related.length);
  for (let i=0; i<=related.length; i++) {
    const api = u => u.pathname.endsWith("/evidence");
    const proof = response(u => api(u) && !u.searchParams.has("preview"));
    const preview = response(u => api(u) && u.searchParams.has("preview"));
    await positions.nth(i).click();
    const data = await (await proof).json();
    assert.deepEqual(identity(data),ids.A);
    const ref = i ? data.related[i-1] : data.source;
    assert(ref.found && ref.detail.bbox && ref.detail.pageNo === 1);
    const card = page.locator(".evidence-card[aria-current=location]");
    await card.waitFor();
    assert(await el("evidence-gap-note").isHidden());
    const quote = await card.locator(".evidence-excerpt").innerText();
    has(quote, i ? related[i-1].trim() : source);
    if (ref.detail.source === "vision") {
      has(await card.innerText(),"AI 读图 · 请对照原图");
      assert(await card.locator(".page-view").evaluate(e => e.open));
    } else await card.locator(".page-view summary").click();
    const png = await preview;
    assert.equal(new URL(png.url()).searchParams.get("locationId"),ref.locationId);
    const image = await validatePreview(png,"A",1,card.locator(".page-view img"));
    const marker = card.locator(".page-view span");
    await marker.waitFor();
    const rect = await marker.evaluate(e => ["left","top","width","height"].map(k => parseFloat(e.style[k])));
    const [x,y,w,h] = rect;
    assert(x >= 0 && y >= 0 && w > 0 && h > 0 && x+w <= 100 && y+h <= 100);
    report.tests.A.evidence.push({...image,quote,source:ref.detail.source,highlightPercent:rect});
    if (i === 1) await card.scrollIntoViewIfNeeded();
    if (i <= 1) await screenshot(i ? "04-A-图中人数" : "03-A-正文定位");
    await click("btn-evidence-close");
  }
  assert(report.tests.A.evidence.some(e => e.source === "vision" && e.quote.includes("N = 30")));
}
async function records(tag, history) {
  for (const n of [1,2]) {
    const match = u => u.pathname.endsWith("/pdf-vision") && u.searchParams.get("page") === String(n);
    const [res, png] = await Promise.all([
      response(u => match(u) && !u.searchParams.has("preview")),
      response(u => match(u) && u.searchParams.get("preview") === "page"),
      n === 1 ? click("btn-vision-records") : page.getByRole("button",{name:"下一页",exact:true}).click()
    ]);
    const data = await res.json();
    assert.deepEqual(identity(data),ids[tag]);
    assert.equal(data.page,n);
    assert.equal(data.status,"ok");
    assert.equal(await el("vision-page").locator("option").count(),2);
    assert.equal(await el("vision-page").inputValue(),String(n));
    const image = await validatePreview(png,tag,n,page.locator(".vision-original img"));
    const blocks = page.locator(".vision-blocks");
    assert.equal(await blocks.locator("table").count(),data.blocks.length);
    const section = blocks.locator("section").filter({hasText:n === 1 ? "随访流程" : "不同随访阶段"});
    const rows = await section.locator("tbody tr").evaluateAll(list =>
      list.map(tr => Array.from(tr.cells, cell => cell.textContent)));
    if (n === 1) {
      has(await blocks.innerText(),"安慰剂组有 " + (tag === "A" ? 27 : 30) + " 人进入延长期");
      assert(rows.some(r => r[0] === "安慰剂组" && r[1] === "进入延长期" && r[2] === "N = 30"));
      assert(rows.some(r => r[0] === "安慰剂组" && r[1] === "数据截止时仍在延长期" && r[2] === "N = 27"));
      await section.scrollIntoViewIfNeeded();
    } else {
      assert.deepEqual(await section.locator("th").allTextContents(),["参数","试验组","安慰剂组"]);
      assert.deepEqual(rows,[["完成核心期 / 人","32","31"],["进入延长期 / 人","31","30"],["仍在延长期 / 人","29","27"]]);
    }
    const table = data.blocks.find(b => b.kind === (n === 1 ? "figure" : "table"));
    assert.deepEqual(rows,table.rows);
    report.tests[tag].records.push({...image,history,kind:table.kind,rows:rows.length});
    if ((tag === "A" && !history) || (tag === "B" && history))
      await screenshot((tag === "A" ? (n === 1 ? "05-A" : "06-A") : (n === 1 ? "09-B-历史" : "10-B-历史")) +
        (n === 1 ? "-流程图" : "-表格"));
  }
  const original = page.locator(".vision-original");
  await original.click();
  assert.equal(await original.getAttribute("aria-pressed"),"true");
  assert(await original.evaluate(e => e.scrollWidth > e.clientWidth));
  await click("btn-evidence-close");
  assert.equal(await page.evaluate(() => document.activeElement.id),"btn-vision-records");
}
try {
  const profile = await setup();
  await review("A",profile);
  await evidence();
  await records("A",false);
  await click("btn-review-another");
  await review("B",profile);
  await records("B",false);
  await page.reload();
  await waitText("service-state","已连接");
  for (const tag of ["B","A"]) {
    await review(tag,profile,true);
    await records(tag,true);
  }
  assert.deepEqual(errors,[]);
  assert.equal(count("upload"),2);
  assert.equal(count("start"),2);
  assert.equal(count("evidence"),6);
  assert.equal(count("pdf-vision"),16);
  report.browserErrors = errors.length;
  report.http = {uploads:count("upload"), starts:count("start"), history:count("history"),
                 evidence:count("evidence"), vision:count("pdf-vision"), external:0};
  console.log(JSON.stringify(report));
} catch (error) {
  console.error((await page.locator("body").innerText()).slice(-750),errors);
  throw error;
} finally {
  await browser.close();
}
