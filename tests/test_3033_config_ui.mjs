// Invoked by verify_3033_config.py. Production UI + local handlers, synthetic inputs only.
import assert from "node:assert/strict";
import {createRequire} from "node:module";
import {readFileSync} from "node:fs";
import {join} from "node:path";

const {origin,session,root} = JSON.parse(readFileSync(0,"utf-8"));
const {chromium} = createRequire(import.meta.url)(process.argv[2]);
const browser = await chromium.launch({executablePath:process.argv[3], headless:true,
  args:["--disable-background-networking","--disable-sync","--no-proxy-server","--use-mock-keychain",
    "--password-store=basic","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-notifications"]});
let page;
try {
  const calls = [], errors = [];
  const context = await browser.newContext({viewport:{width:740,height:468},locale:"zh-CN",
    acceptDownloads:true, reducedMotion:"reduce", serviceWorkers:"block"});
  await context.route("**/*", route => {
    const request = route.request(), url = new URL(request.url());
    if (url.origin !== origin) { errors.push(url.origin); return route.abort(); }
    if (request.method() === "POST") calls.push(url.pathname);
    if (url.pathname === "/" && request.isNavigationRequest())
      return route.continue({headers:{...request.headers(),"X-Papercheck-Desktop":session}});
    return route.continue();
  });
  page = await context.newPage();
  page.setDefaultTimeout(5500);
  page.on("pageerror", e => errors.push(e.message));
  const id = name => page.locator("#"+name);
  const el = name => id("terms-"+name);
  const click = name => el(name).click();
  const has = (name,value) => el(name).filter({hasText:value}).waitFor();
  const capture = name => page.screenshot({path:join(root,name+".png")});
  const waitForPreview = async action => {
    const [reply] = await Promise.all([page.waitForResponse(r => r.url().endsWith("/api/review-terms/preview")),action()]);
    assert.equal(reply.status(),200);
    await el("summary").waitFor();
    return await reply.json();
  };
  const choose = name => waitForPreview(() => el("file").setInputFiles(join(root,name)));
  const reopen = async () => {await id("btn-review-terms").click(); await el("editor").waitFor();};
  await page.goto(origin);
  await id("tour-skip").click();
  await reopen();
  assert.equal(await el("project").getAttribute("aria-selected"),"true");
  for (const fmt of ["csv","xlsx"]) {
    const [download] = await Promise.all([page.waitForEvent("download"),click("template-"+fmt)]);
    assert.equal(download.suggestedFilename(),"审查词表模板."+fmt);
    await download.saveAs(join(root,"template."+fmt));
    await click("import");
    const empty = await choose("template."+fmt);
    assert.equal(empty.total,0);
    assert.equal(await el("merge").isDisabled(),true);
    await click("import-cancel");
  }
  await click("import");
  await has("import-target","导入测试");
  const csv = await choose("filled.csv");
  assert.deepEqual(csv.counts,{new:3,existing:0,duplicate:1,invalid:2});
  await el("summary").locator('[data-kind="invalid"]').click();
  assert.deepEqual(await el("rows").locator("tr td:first-child").allTextContents(),["5","7"]);
  await capture("01-invalid");
  await page.keyboard.press("Escape");
  assert.equal(await el("save").isDisabled(),true);
  await click("import");
  assert.equal((await choose("encoding.csv")).encoding,"gb18030");
  await has("rows","体重,基线");
  await el("encoding").selectOption("utf-8");
  await has("import-status","切换字符编码");
  assert.ok(await el("merge").isDisabled());
  await waitForPreview(() => el("encoding").selectOption("gb18030"));
  await click("merge");
  await has("count","2 / 2000");
  await click("import");
  await choose("filled.xlsx");
  await waitForPreview(() => el("sheet").selectOption("变量词表"));
  await waitForPreview(() => el("column").selectOption("2"));
  const xlsx = await waitForPreview(() => el("header").check());
  assert.deepEqual(xlsx.counts,{new:3,existing:1,duplicate:1,invalid:3});
  await has("rows","公式");
  assert.equal(await el("sheet").inputValue(),"变量词表");
  await capture("02-workbook");
  for (const [width,height] of [[740,468],[390,560],[1280,800]]) {
    await page.setViewportSize({width,height});
    const geometry = await el("import-dialog").evaluate(d => {
      const r=d.getBoundingClientRect(), b=d.querySelector("#terms-merge"), box=b.getBoundingClientRect();
      return r.left>=0 && r.right<=innerWidth+1 && r.top>=0 && r.bottom<=innerHeight+1 &&
        d.scrollWidth<=d.clientWidth+1 && b.contains(document.elementFromPoint(box.x+box.width/2,box.y+box.height/2));
    });
    assert.ok(geometry,"preview controls "+width);
  }
  await page.setViewportSize({width:740,height:468});
  await click("merge");
  assert.deepEqual(await el("list").locator("bdi").allTextContents(),["体重,基线","IPRED","CL/F","THETA(1)","体重  基线"]);
  assert.ok(!calls.includes("/api/review-terms"));
  assert.equal(await page.evaluate(() => !!pendingFile),false);
  await capture("03-draft");
  await click("save");
  await has("status","已保存 5 条");
  await click("close");
  await reopen();
  await has("count","5 / 2000");
  await click("personal");
  await has("count","0 / 2000");
  await click("import");
  await has("import-target","个人通用");
  const overflow = await waitForPreview(() => el("file").setInputFiles({name:"many.csv", mimeType:"text/csv",
    buffer:Buffer.from(["词条",...Array.from({length:2001},(_,i)=>"术语"+i)].join("\n"))}));
  assert.equal(overflow.over,1);
  assert.ok(await el("merge").isDisabled());
  await has("import-status","超出容量 1 条");
  await capture("04-capacity");
  await click("import-cancel");
  await click("project");
  await has("count","5 / 2000");
  assert.equal(calls.filter(p=>p==="/api/review-terms").length,1);
  assert.ok(!calls.some(p=>p.includes("/model/") || p.includes("/materials/") || p.includes("/upload")));
  assert.deepEqual(errors,[]);
  console.log("PASS CSV/XLSX native HTTP, encodings, source rows, preview-only, exact merge, reload, separate scope and capacity");
} catch (error) {
  if (page) await page.screenshot({path:join(root,"failure.png")});
  throw error;
} finally {
  await browser.close();
}
