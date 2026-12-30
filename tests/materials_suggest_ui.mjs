// node tests/materials_suggest_ui.mjs <playwright> <chromium> [fresh-screenshot-directory]
// Production UI and no outbound connection. Stale, interrupted and inconsistent replies are intentional.
import assert from "node:assert/strict";
import {createRequire} from "node:module";
import {mkdirSync,mkdtempSync,rmSync} from "node:fs";
import {tmpdir} from "node:os";
import {join} from "node:path";
import {fileURLToPath} from "node:url";

const {chromium} = createRequire(import.meta.url)(process.argv[2] || "playwright");
const root = fileURLToPath(new URL("../papercheck/frontend/",import.meta.url));
const home = mkdtempSync(join(tmpdir(),"pc-suggest-"));
const shots = process.argv[4];
if (shots) mkdirSync(shots);
const origin = "https://material-suggestions.test";
const alpha = "甲/同名报告.docx", beta = "乙/同名报告.docx", a = "甲/附表.xlsx", b = "乙/附表.xlsx";
const specified = "手动用途.docx", excluded = "忽略文件.pdf", other = "尚未选择.pdf";
const rows = [alpha,beta,a,b,specified,excluded,other].map(path=>({
  path,role:path.endsWith("xlsx") ? "support":"report",size:5,roleLocked:path===alpha,reason:"格式候选"
}));
const mock = {modelConfigId:"session-"+"a".repeat(32),configured:true,model:"合成服务",host:"example.invalid",
              remote:true,thinkingMode:"enabled",thinkingSupported:true};
const requests = [], errors = [];
let generation = 0, mode = "", release;

async function serve(route) {
  const request = route.request(), {origin:target,pathname:path} = new URL(request.url());
  assert.equal(target,origin);
  const reply = (json,status=200) => route.fulfill({status,json});
  if (path === "/" || /^\/[\w-]+\.(js|css)$/.test(path))
    return route.fulfill({path:join(root,path==="/"?"index.html":path.slice(1))});
  if (path === "/api/health") return reply({version:"synthetic"});
  if (path === "/api/projects") {
    assert.equal(request.method(),"GET","识别不应创建项目");
    return reply({projects:[]});
  }
  if (path === "/api/reviews/activity") return reply({tourSeen:true,active:[],unread:[]});
  if (path === "/api/model/capability") return reply(mock);
  if (path === "/api/materials/release") return reply({released:true});
  if (path === "/api/materials/preview") {
    const key = String(++generation);
    return reply({kind:"zip",previewId:"p"+key,fingerprint:"fp"+key,files:rows,skipped:[],
      reports:rows.filter(r=>r.role==="report").map(r=>({path:r.path,references:[]}))});
  }
  assert.equal(path,"/api/materials/suggest");
  const data = request.postDataJSON();
  requests.push(data);
  assert.equal(data.projectId,"");
  assert.equal(data.confirmed,true);
  assert.equal(data.modelConfigId,mock.modelConfigId);
  assert(!data.included.includes(excluded));
  assert.deepEqual(Object.keys(data).sort(),["confirmed","fingerprint","included","modelConfigId","previewId","projectId","roles"]);
  if (mode==="fail") return reply({error:{message:"本次识别超时，请重新核对。"}},502);
  const response = {previewId:data.previewId,fingerprint:data.fingerprint,calls:1,usage:{total_tokens:322},
    thinkingMode:"enabled",limitations:["图页未发送，请核对原件。"],
    files:data.included.map(path=>({path,role:path===alpha || path===beta ? "report" : "support",
      reason:"示例建议 <strong>按原文显示</strong>"})),
    reports:[{path:alpha,references:[{path:a,reason:"甲表与报告对应"}]},
             {path:beta,references:[{path:b,reason:"乙表与报告对应"}]}]};
  if (mode==="mismatch") response.fingerprint="different";
  if (mode==="wrongfile") response.reports[0].references[0].path=excluded;
  if (mode==="wrongmode") response.thinkingMode="disabled";
  if (mode==="late") await new Promise(resolve=>{release=resolve;});
  return reply(response);
}

const browser = await chromium.launch({executablePath:process.argv[3],headless:true,
  env:{HOME:home,TMPDIR:home,PATH:"/usr/bin:/bin"},
  args:["--disable-background-networking","--disable-sync","--no-proxy-server","--use-mock-keychain",
    "--password-store=basic","--host-resolver-rules=MAP * ~NOTFOUND"]});
let page;
try {
  const context = await browser.newContext({locale:"zh-CN",offline:true,serviceWorkers:"block",viewport:{width:740,height:468}});
  await context.route("**/*",route=>serve(route).catch(error=>{errors.push(error.message);return route.abort()}));
  page = await context.newPage();
  page.on("pageerror",e=>errors.push(e.message));
  page.on("dialog",async dialog=>{errors.push(dialog.message());await dialog.dismiss();});
  page.setDefaultTimeout(5000);
  await page.addInitScript(id=>sessionStorage.setItem("papercheck.profile",id),mock.modelConfigId);
  const el = key => page.locator("#"+key);
  const click = key => el(key).click();
  const has = (key,s) => el(key).filter({hasText:s}).waitFor();
  const capture = name => shots && page.screenshot({path:join(shots,name+".png")});
  const role = path => page.getByLabel(path+" 的分类",{exact:true});
  const check = path => page.getByLabel(path+" 作为本份报告的佐证",{exact:true});
  const select = path => page.getByLabel("识别 "+path,{exact:true});
  const importZip = () => el("zip-input").setInputFiles({name:"清单.zip",mimeType:"application/zip",buffer:Buffer.from("demo")});
  const selected = () => page.locator("#material-list input:checked").evaluateAll(list=>list.map(x=>x.value));
  async function layout(button,width,height) {
    await page.setViewportSize({width,height});
    const valid = await el("material-suggest-dialog").evaluate((dialog,id)=>{
      const rect = dialog.getBoundingClientRect(), button = document.getElementById(id);
      const r = button.getBoundingClientRect();
      return rect.left>=0 && rect.right<=innerWidth+1 && rect.top>=0 && rect.bottom<=innerHeight+1 &&
        dialog.scrollWidth<=dialog.clientWidth+1 && r.bottom<=innerHeight &&
        button.contains(document.elementFromPoint(r.left+r.width/2,r.top+r.height/2));
    },button);
    assert.ok(valid,button+" "+width+" × "+height);
  }
  async function pick() {
    await click("btn-material-suggest");
    assert.equal(await page.locator("#suggest-files input:checked").count(),0);
    assert.ok(await el("suggest-confirm").isDisabled());
    await has("suggest-target","思考已开启");
    assert.ok((await el("suggest-files").innerText()).includes(alpha));
    assert.ok(!(await el("suggest-files").innerText()).includes(excluded));
    await el("suggest-all").check();
    await select(other).uncheck();
    assert.equal(await page.locator("#suggest-files input:checked").count(),5);
  }
  async function guide(expected) {
    const before = requests.length;
    await click("btn-tour-suggest");
    await el("tour-layer").waitFor();
    const keys = [];
    for (let i=0;i<10 && await el("tour-layer").isVisible();i++) {
      const key = await el("tour-layer").getAttribute("data-target");
      keys.push(key);
      assert.equal(await el("tour-layer").getAttribute("data-direct"),"false");
      if (key===expected) {
        const r = await el("tour-focus").boundingBox();
        await page.mouse.click(r.x+r.width/2,r.y+r.height/2);
        assert.equal(await el("tour-layer").getAttribute("data-target"),key);
      }
      await el("tour-next").press("Enter");
    }
    assert.ok(keys.includes(expected),JSON.stringify(keys));
    assert.equal(requests.length,before);
  }
  await page.goto(origin);
  await has("model-state-text","合成服务");
  await importZip();
  await role(specified).selectOption("support");
  await role(excluded).selectOption("ignore");
  await click("btn-material-match");
  await has("material-path",alpha);
  assert.deepEqual(await selected(),[]);
  assert.ok(await el("btn-material-reset").isHidden());
  await check(b).check();
  await check(a).check();
  await check(a).uncheck();
  await click("btn-material-next");
  await has("material-path",beta);
  await check(specified).check();
  await pick();
  await layout("suggest-confirm",390,560);
  await capture("01-选择范围-窄屏");
  await layout("suggest-confirm",740,468);
  await guide("suggest-confirm");
  assert.equal(requests.length,0);
  await capture("02-确认范围");
  await click("suggest-confirm");
  await el("suggest-apply").waitFor();
  assert.deepEqual(requests[0],{projectId:"",previewId:"p1",fingerprint:"fp1",
    included:[alpha,beta,a,b,specified],modelConfigId:mock.modelConfigId,confirmed:true,roles:{[alpha]:"report",[specified]:"support"}});
  await has("suggest-files","已手动取消，跳过");
  await has("suggest-files","保留手动勾选 · "+b);
  assert.equal(await page.locator("#suggest-files strong").count(),0);
  await has("suggest-files","图页未发送");
  await layout("suggest-apply",390,560);
  await layout("suggest-apply",740,468);
  await guide("suggest-apply");
  await capture("03-核对建议");
  await click("suggest-cancel");
  assert.deepEqual(await selected(),[specified]);
  await click("btn-material-prev");
  assert.deepEqual(await selected(),[b]);
  for (mode of ["mismatch","wrongfile","wrongmode","fail"]) {
    await pick();
    await click("suggest-confirm");
    await has("suggest-status",mode==="fail"?"超时":"不符");
    assert.ok(await el("suggest-apply").isHidden());
    assert.deepEqual(await selected(),[b]);
    await click("suggest-cancel");
  }
  mode = "";
  await pick();
  await click("suggest-confirm");
  await click("suggest-apply");
  assert.ok(await el("btn-start-review").isHidden());
  assert.equal(await role(alpha).inputValue(),"report");
  assert.equal(await role(specified).inputValue(),"support");
  assert.equal(await role(other).inputValue(),"report");
  assert.equal(await role(excluded).inputValue(),"ignore");
  await click("btn-material-match");
  assert.deepEqual(await selected(),[b],"手动取消甲表、选中乙表都须保留");
  await click("btn-material-next");
  assert.deepEqual(await selected(),[b,specified]);
  await capture("04-手动关联保留");
  await click("btn-material-reset");
  assert.deepEqual(await selected(),[b]);
  await click("btn-material-next");
  assert.ok(await el("btn-material-reset").isHidden());
  await has("material-warning","未勾选佐证");
  mode = "late";
  await pick();
  const awaiting = page.waitForRequest(r=>r.url().endsWith("/api/materials/suggest"));
  await click("suggest-confirm");
  await awaiting;
  assert.ok(await el("suggest-confirm").isDisabled());
  await click("suggest-cancel");
  await click("btn-remove-file");
  await importZip();
  await has("material-count","报告 5");
  release();
  await page.evaluate(()=>new Promise(requestAnimationFrame));
  assert.equal(requests.length,7);
  assert.equal(await role(specified).inputValue(),"report");
  assert.ok(await el("material-suggest-dialog").isHidden());
  assert.deepEqual(errors,[]);
  console.log("PASS no-project explicit consent, protected manual choices, duplicate paths, limited selection, scope and guide guards, cancellation, invalid responses, late responses, no review calls");
} catch (error) {
  if (shots && page) await page.screenshot({path:join(shots,"failure.png")});
  console.error(errors);
  throw error;
} finally {
  release?.();
  await browser.close();
  rmSync(home,{recursive:true,force:true});
}
