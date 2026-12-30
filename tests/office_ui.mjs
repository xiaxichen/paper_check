// node tests/office_ui.mjs [playwright-package] [chromium-executable]
// No customer files or running service. The browser receives only in-memory fixtures and the local UI.
import assert from "node:assert/strict";
import {existsSync,mkdtempSync,readFileSync,readdirSync} from "node:fs";
import {createRequire} from "node:module";
import {homedir,tmpdir} from "node:os";
import {join} from "node:path";
import {fileURLToPath} from "node:url";

const cached = join(homedir(),".cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright");
const {chromium} = createRequire(import.meta.url)(process.argv[2] || (existsSync(cached) ? cached : "playwright"));
const cache = join(homedir(),"Library/Caches/ms-playwright");
const executablePath = process.argv[3] || (existsSync(cache) && readdirSync(cache)
  .filter(x => x.startsWith("chromium_headless_shell-"))
  .map(x => join(cache,x,"chrome-headless-shell-mac-arm64/chrome-headless-shell")).find(existsSync)) || undefined;
const home = mkdtempSync(join(tmpdir(),"papercheck-office-"));
const browser = await chromium.launch({headless:true,executablePath,downloadsPath:home,
  env:{HOME:home,TMPDIR:home,PATH:"/usr/bin:/bin"},
  args:["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND","--disable-notifications"]});
const origin = "https://office.test";
const root = fileURLToPath(new URL("../papercheck/frontend/",import.meta.url));
const main = "甲组/统计报告.docx", book = "甲组/入组统计.xlsx", other = "甲组/总结报告.docx";
const history = [], errors = [], calls = [];
function task(taskId,path,files = [],comparisonId) {
  const list = [path,...files].map(path => ({path,size:10}));
  const t = {projectId:"p1",taskId,comparisonId,originalName:path.split("/").pop(),format:path.split(".").pop(),
    resultId:"result-"+taskId,documentVersion:"version-"+taskId,sourceSha256:"hash-"+taskId,
    status:"completed",createdAt:"2026-01-01T10:00:03Z",materials:{main:path,files:list,kind:"files",
      groupId:comparisonId || taskId,index:path === other ? 2 : 1,count:comparisonId ? 2 : 1,fingerprint:"batch-"+taskId}};
  history.push(t);
  return t;
}
const zero = task("zero","合并报告.docx",["说明.pdf",book]);
const pdf = task("pdf","文档.pdf");
const before = task("old",main,[book]);
const after = task("new",main,[book],"pair");
const partner = task("member",other,[],"pair");
const ids = ({projectId,taskId,resultId,documentVersion}) => ({projectId,taskId,resultId,documentVersion});
function ref(t,material = false) {
  const value = t === before ? 108 : 118;
  return {taskId:t.taskId,documentVersion:t.documentVersion,locationId:(material ? "mat-" : "loc-")+t.taskId,
    ...(material ? {locator:"material",materialPath:book,materialPosition:"入组!B2",positionText:book+" · 入组!B2"} :
      {reportPath:t.materials.main,positionText:"第 4 章 第 8 段",paragraphNo:8}),
    excerpt:"入组 "+value+" 例"};
}
const issue = t => ({id:"01",severity:"Error",category:"入组人数",reason:"核对入组人数",
  source:ref(t),related:[ref(t,true)]});
function workbook(t,b) {
  const cell = b.cell || (b.locationId ? "B2" : "A1"), sheetIndex = b.sheetIndex ?? 0;
  const sheets = [{index:0,name:"入组"},{index:1,name:"复核",hidden:true}];
  const firstRow = Number(cell.slice(1)) > 25 ? 26 : 1, lastRow = firstRow + 24;
  const firstColumn = cell.charCodeAt(0) > 76 ? 13 : 1, lastColumn = firstColumn + 11;
  const columns = Array.from({length:12},(_,i) => ({index:firstColumn+i,
    label:String.fromCharCode(64+firstColumn+i),hidden:i === 7}));
  const texts = {A1:"研究中心",B1:"入组人数",C1:"完成访视",D1:"复核结果",E1:"备注",A2:"中心一",
    B2:t === before ? "108" : "118",C2:"96",D2:"未保存计算值",E2:"<img src='https://example.invalid'>"};
  const rows = Array.from({length:25},(_,i) => ({index:firstRow+i,hidden:i === 4,cells:columns.map(c => {
    const address = c.label+(firstRow+i);
    return {address,focus:address === cell,text:texts[address] || "",
      ...(address === "D2" ? {uncached:true,formula:"=B2-C2"} : {}),
      ...(address === "A3" ? {merged:"A3:B3"} : {})};
  })}));
  return {workbook:{sheets,sheetIndex,cell,firstRow,lastRow,firstColumn,lastColumn,maxRow:50,maxColumn:24,columns,rows},
    focusLabel:sheets[sheetIndex].name+"!"+cell,focusedText:texts[cell] || "空白单元格",
    notice:"已标明原表隐藏的工作表或行列。合并区域按原格址标明，值取左上角。公式显示文件内已保存的值，本机未重算。"};
}
function documentPage(t,b) {
  const paragraph = b.paragraph || (b.locationId && !b.page ? 8 : null);
  const page = b.page ?? (paragraph > 6 ? 2 : 1);
  const blocks = Array.from({length:6},(_,i) => {
    const paragraphNo = (page-1)*6+i+1;
    const text = i === 0 ? "4   入组人群与研究结果" : i === 1 ? "各研究中心合计入组 118 例，详细分布见下表。" :
      "入组、完成随访及退出研究的受试者人数由各中心分别统计。";
    return {kind:i === 0 ? "heading" : "paragraph",paragraphNo,text,focus:paragraphNo === paragraph};
  });
  blocks.splice(2,0,{kind:"table",tableNo:1,row:1,cells:["中心","入组人数","完成访视"]},
    {kind:"table",tableNo:1,row:2,cells:["中心一","118","96"],focus:page === 1 && !paragraph,focusColumn:2});
  if (t === zero && page === 1) {
    blocks[2].cells.push(...Array.from({length:15},(_,i) => "第 "+(i+1)+" 次访视"));
    blocks[3].cells.push(...Array(15).fill("96"));
    blocks[3].focusColumn = 18;
  }
  return {document:{page,pageCount:2,paragraphCount:12,blocks},focusLabel:paragraph ? "第 "+paragraph+" 段" : "本轮阅读页",
    focusedText:blocks.find(b => b.focus)?.text || "",notice:"阅读页按本轮内容分页。"};
}
let fault = "";
async function respond(route) {
  const req = route.request(), {origin:host,pathname:path,searchParams:q} = new URL(req.url());
  assert.equal(host,origin);
  const reply = json => route.fulfill({json});
  if (path === "/" || /^\/[\w-]+\.(css|js)$/.test(path)) {
    const name = path === "/" ? "index.html" : path.slice(1);
    return route.fulfill({body:readFileSync(join(root,name)),contentType:name.endsWith(".js") ?
      "text/javascript" : name.endsWith(".css") ? "text/css" : "text/html"});
  }
  if (path === "/api/projects") return reply({projects:[{projectId:"p1",name:"甲"},{projectId:"p2",name:"乙"}]});
  if (path === "/api/health") return reply({version:"mock"});
  if (path === "/api/reviews/activity") return reply({active:[],unread:[],tourSeen:true});
  if (path.endsWith("/history")) return reply({history:path.includes("/p1/") ? history : []});
  if (path.includes("/results/")) {
    const t = history.find(t => path.endsWith("/"+t.resultId));
    return reply({...t,header:{tier:q.get("tier"),checkedScope:{}},findings:t === after ? [issue(t)] : []});
  }
  if (path === "/api/reviews/new/evidence") {
    const located = r => ({...r,kind:r.locator || "paragraph",found:true,displayText:r.positionText,detail:r});
    return reply({...ids(after),source:located(ref(after)),related:[located(ref(after,true))]});
  }
  if (path === "/api/comparisons/pair") {
    const members = [after,partner].map(t => ({...ref(t),path:t.materials.main,status:t.status}));
    return reply({projectId:"p1",comparisonId:"pair",resultId:"group-result",members,status:"completed",
      findings:[{...issue(after),related:[ref(partner)]}],pending:[],agreements:[],limitations:[]});
  }
  if (path === "/api/comparisons/pair/evidence") return reply({...ref(partner),found:true});
  assert.equal(req.method(),"POST");
  const b = req.postDataJSON();
  if (path === "/api/round-diff") return reply({...b,before:{id:before.taskId,...before},after:{id:after.taskId,...after},
    items:[{id:"D01",state:"记录变化",before:issue(before),after:issue(after),reason:"补交材料后已复核"}],limitations:[]});
  if (path === "/api/round-diff/evidence") {
    const r = ref(b.side === "before" ? before : after,!!b.index);
    return reply({...r,reportPath:r.materialPath || r.reportPath,found:true});
  }
  assert.equal(path,"/api/office/preview");
  const t = history.find(t => t.taskId === b.taskId);
  assert.deepEqual(ids(b),ids(t));
  assert.ok(("locationId" in b) !== ("fileIndex" in b));
  for (const k of Object.keys(b)) assert.ok([...Object.keys(ids(t)),"locationId","fileIndex","page","paragraph","sheetIndex","cell"].includes(k),k);
  calls.push(b);
  const fileIndex = b.fileIndex ?? (b.locationId.startsWith("mat-") ? 1 : 0);
  const fileName = t.materials.files[fileIndex].path, excel = fileName.endsWith(".xlsx");
  const data = {...ids(t),fileIndex,fileName,fileType:excel ? "xlsx" : "docx",locationId:b.locationId || "",
    positionText:b.locationId ? (excel ? "入组!B2" : "第 4 章 第 8 段") : "",focusApplied:true,
    ...(excel ? workbook(t,b) : documentPage(t,b))};
  if (fault === "changed") return route.fulfill({status:409,json:{error:{message:"本轮快照已变化，请使用原文回看。"}}});
  if (fault === "version") data.documentVersion = "foreign";
  return reply(data);
}

try {
  const context = await browser.newContext({viewport:{width:1160,height:800},offline:true,serviceWorkers:"block",locale:"zh-CN"});
  const page = await context.newPage();
  page.setDefaultTimeout(4300);
  page.on("pageerror",e => errors.push(e.message));
  await context.route("**/*",route => respond(route).catch(e => {errors.push(e.message); return route.abort();}));
  const el = name => page.locator("#"+name);
  const click = name => el(name).click();
  const has = (name,text) => el(name).filter({hasText:text}).waitFor();
  const shot = name => process.env.PAPERCHECK_UI_SHOTS ? page.screenshot({path:join(home,name+".png")}) : undefined;
  const open = async t => {
    await click("btn-history-home");
    await page.locator('.history-item[data-task="'+t.taskId+'"] > button').click();
    await has("results-file",t.materials.main);
  };
  const close = async () => {
    await click("office-close");
    assert.equal(await el("office-dialog").isVisible(),false);
    assert.equal(await el("office-viewer").textContent(),"");
  };
  const jump = async address => {
    await el("office-address").fill(address);
    await el("office-address").press("Enter");
  };
  const delay = () => page.evaluate(() => {
    const original = Api.previewOffice;
    window.reply = null;
    Api.previewOffice = async (...args) => {
      Api.previewOffice = original;
      const result = await original(...args);
      return new Promise(resolve => { window.reply = () => resolve(result); });
    };
  });
  await page.goto(origin);
  await open(pdf);
  assert.equal(await el("results-office").isVisible(),false);
  await open(zero);
  await has("findings-empty","零条");
  assert.deepEqual(await el("results-office-file").locator("option").evaluateAll(a => a.map(o => o.value)),["0","2"]);
  assert.equal(calls.length,0);
  await click("results-office");
  await has("office-document","中心一");
  assert.deepEqual(calls.at(-1),{...ids(zero),fileIndex:0});
  assert.equal(await page.locator("#office-document td.office-focus").textContent(),"96");
  assert.ok(await page.locator(".office-word-table").evaluate(e => e.scrollLeft > 0 &&
    e.querySelector(".office-focus").getBoundingClientRect().right <= e.getBoundingClientRect().right+1 &&
    e.querySelector("caption span").getBoundingClientRect().left >= e.getBoundingClientRect().left-1 &&
    e.querySelector("th[scope=row]").getBoundingClientRect().left >= e.getBoundingClientRect().left-1));
  await shot("wide-table");
  await click("office-next");
  await has("office-range","2 / 2");
  await click("office-previous");
  await has("office-range","1 / 2");
  await jump("8");
  await has("office-focus-label","第 8 段");
  await jump("21");
  await has("office-validation","段号");
  await close();
  await el("results-office-file").selectOption("2");
  await click("results-office");
  await has("office-focus-label","入组!A1");
  assert.deepEqual(calls.at(-1),{...ids(zero),fileIndex:2});
  await close();

  await open(after);
  await page.locator(".col-source .loc-link").click();
  const card = role => page.locator("#evidence-body .is-"+role+" .office-open");
  await card("source").click();
  await has("office-focus-label","第 8 段");
  assert.deepEqual(calls.at(-1),{...ids(after),locationId:"loc-new"});
  assert.ok(await page.locator(".office-paragraph").filter({hasText:"10"}).evaluate(e => e.clientHeight < 26));
  await shot("word");
  await page.keyboard.press("Escape");
  await el("office-dialog").waitFor({state:"hidden"});
  assert.ok(await el("evidence-panel").isVisible());
  await card("related").click();
  await has("office-focus-label","入组!B2");
  assert.deepEqual(calls.at(-1),{...ids(after),locationId:"mat-new"});
  assert.equal(await page.locator("#office-grid td.office-focus").textContent(),"118");
  assert.deepEqual(await page.locator("#office-grid th.office-axis").allTextContents(),["B","2"]);
  assert.equal(await el("office-grid").locator("img").count(),0);
  await has("office-grid","公式无缓存");
  await has("office-grid","合并 A3:B3");
  await has("office-grid","隐藏");
  await shot("excel");
  await jump("Z99");
  await has("office-validation","本表范围");
  const priorClickCount = calls.length;
  await jump("$l$25");
  await has("office-focus-label","入组!L25");
  assert.equal(calls.length,priorClickCount,"同一窗口的普通单元格跳转只在本机页面内移动");
  assert.ok(await el("office-viewer").evaluate(e => {
    const a = e.getBoundingClientRect(), b = e.querySelector(".office-focus").getBoundingClientRect();
    return b.top >= a.top && b.bottom <= a.bottom+1 && b.left >= a.left && b.right <= a.right+1;
  }));
  await click("office-next");
  await has("office-focus-label","入组!L26");
  await click("office-right");
  await has("office-focus-label","入组!M26");
  await click("office-previous");
  await has("office-focus-label","入组!M25");
  await click("office-left");
  await has("office-focus-label","入组!L25");
  await el("office-sheet").selectOption("1");
  await has("office-focus-label","复核!A1");
  await has("office-location","入组!B2");
  await click("office-target");
  await has("office-focus-label","入组!B2");
  assert.deepEqual(calls.at(-1),{...ids(after),locationId:"mat-new"});
  await page.setViewportSize({width:590,height:570});
  await shot("compact");
  assert.ok(await el("office-dialog").evaluate(e => e.scrollWidth <= e.clientWidth+1));
  await close();
  await page.setViewportSize({width:1160,height:800});
  fault = "changed";
  await card("related").click();
  await has("office-hint","本轮快照已变化");
  await has("office-excerpt","118");
  await shot("failure");
  fault = "version";
  await click("office-retry");
  await has("office-hint","文件与所选记录不符");
  assert.equal(await el("office-viewer").isVisible(),false);
  fault = "";
  await click("office-return");
  await has("evidence-body","入组 118 例");
  await click("btn-evidence-close");

  await click("results-comparison");
  await page.locator(".comparison-ref").nth(1).click();
  await click("comparison-office");
  await has("office-file","总结报告");
  await has("office-document","中心一");
  assert.deepEqual(calls.at(-1),{...ids(partner),locationId:"loc-member"});
  await close();
  await click("comparison-evidence-close");
  await click("comparison-close");

  await click("results-round-diff");
  await click("round-diff-run");
  const source = side => page.locator('.round-diff-ref[data-side="'+side+'"][data-index="1"]');
  await source("before").click();
  await click("round-diff-office");
  await has("office-focused-text","108");
  await has("office-version","前轮");
  assert.deepEqual(calls.at(-1),{...ids(before),locationId:"mat-old"});
  await close();
  await delay();
  await click("round-diff-office");
  await page.waitForFunction(() => !!window.reply);
  await close();
  await click("round-diff-evidence-close");
  await source("after").click();
  await click("round-diff-office");
  await has("office-focused-text","118");
  await page.evaluate(() => window.reply());
  await has("office-version","后轮");
  assert.equal(await page.locator("#office-grid td.office-focus").textContent(),"118");
  assert.deepEqual(calls.at(-1),{...ids(after),locationId:"mat-new"});
  await close();
  await delay();
  await click("round-diff-office");
  await page.waitForFunction(() => !!window.reply);
  await page.evaluate(() => { switchProject("p2"); window.reply(); });
  assert.equal(await el("office-dialog").isVisible(),false);
  assert.doesNotMatch(await el("office-dialog").textContent(),/统计报告|入组|118/);
  assert.deepEqual(errors,[]);
  if (process.env.PAPERCHECK_UI_SHOTS) console.log(home);
  console.log("PASS 离线只读预览 · 零意见、文件下标、单稿、互查、跨轮 108/118、翻页、换表、坐标、高亮、窄屏、快照失效、迟到回执、项目隔离");
} finally {
  await browser.close();
}
