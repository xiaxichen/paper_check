// Offline restart, multi-file selection and error-correlation regression.
// node tests/model_saved_ui.mjs [playwright-package] [chromium-executable]
import assert from "node:assert/strict";
import {existsSync,mkdtempSync,readdirSync,rmSync} from "node:fs";
import {createRequire} from "node:module";
import {homedir,tmpdir} from "node:os";
import {join} from "node:path";
import {fileURLToPath} from "node:url";

const pw = join(homedir(),".cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright");
const cache = join(homedir(),"Library/Caches/ms-playwright");
const shell = existsSync(cache) && readdirSync(cache).filter(n => n.startsWith("chromium_headless_shell-"))
  .map(n => join(cache,n,"chrome-headless-shell-mac-arm64/chrome-headless-shell")).find(existsSync);
const {chromium} = createRequire(import.meta.url)(process.argv[2] || (existsSync(pw) ? pw : "playwright"));
const root = fileURLToPath(new URL("../papercheck/frontend/",import.meta.url));
const origin = "https://models.test";
const saved = {modelConfigId:"session-"+"a".repeat(32),model:"deepseek-flash",host:"api.deepseek.com",
  hasKey:true,remote:true,imageSupported:true,thinkingEndpoint:true,thinkingSupported:true,thinkingMode:"enabled"};
const other = {...saved,modelConfigId:"session-"+"b".repeat(32),model:"deepseek-v4-pro",imageSupported:false};
const task = {projectId:"p",taskId:"t",documentVersion:"v",resultId:"r",originalName:"历史.docx",format:"docx",
  createdAt:"2026-12-29T00:00:00Z",status:"completed",modelConfigId:saved.modelConfigId,modelIdentity:saved};
const errors = [], posts = [];
let profiles = [saved], hint = true, reads = 0, fault = null, mismatched = false, staleChecks = 0;
const logReads = [];
const testTrace = "a".repeat(16), serviceTrace = "9".repeat(16);
const testEvent = {traceId:testTrace,action:"model.test",timestamp:"2026-12-29T00:00:00.000Z",
  mode:"desktop",platform:"macOS",version:"1.0.0-rc.25"};
const events = [
  {...testEvent,traceId:serviceTrace,stage:"request",outcome:"failed",localStatus:500,code:"internal_error"},
  {...testEvent,stage:"request",outcome:"failed",localStatus:400,code:"invalid_request"},
  {...testEvent,stage:"model.probe",route:"v1",outcome:"failed",upstreamStatus:500,code:"http_500"},
  {...testEvent,stage:"model.catalog",route:"v1",outcome:"ok",upstreamStatus:200,modelListed:true},
  {...testEvent,stage:"credential.read",storage:"keychain",outcome:"ok",durationMs:8},
];

function failNext(path, traceId) { fault = {path,traceId}; }
async function serve(route) {
  const req = route.request(), url = new URL(req.url()), path = url.pathname;
  assert.equal(url.origin,origin);
  const reply = (json,status=200,traceId="123456789abcdef0") =>
    route.fulfill({status,json,headers:{"X-Papercheck-Trace":traceId}});
  if (req.method() === "GET") {
    if (path === "/" || /^\/[\w-]+\.(css|js)$/.test(path))
      return route.fulfill({path:join(root,path === "/" ? "index.html" : path.slice(1))});
    if (path === "/api/health") return reply({version:"test"});
    if (path === "/api/diagnostics") {
      const trace = url.searchParams.get("traceId");
      assert.ok(!trace || trace === testTrace);
      logReads.push(trace);
      return reply({events:events.filter(e => !trace || e.traceId === trace),
        fileCount:4,fileBytes:1048576,truncated:false,writeFailures:0,unavailable:false});
    }
    if (path === "/api/reviews/activity") return reply({active:[],unread:[],tourSeen:true});
    if (path === "/api/projects") return reply({projects:[{projectId:"p",name:"演示"}],hasSavedModels:hint});
    if (path === "/api/model/capability") {
      assert.equal(url.searchParams.get("modelConfigId"),saved.modelConfigId);
      staleChecks++;
      return reply({modelConfigId:saved.modelConfigId,configured:false});
    }
    if (path === "/api/projects/p/history") return reply({history:[task]});
    if (path === "/api/reviews/t/results/r") return reply({...task,
      header:{originalName:task.originalName,checkedScope:{},tier:url.searchParams.get("tier")},findings:[]});
    if (path === "/api/model/profiles") {
      reads++;
      if (path === fault?.path) {
        const {traceId} = fault;
        fault = null;
        return reply({error:{code:"io_error",message:"索引读取失败"}},409,traceId);
      }
      return reply({profiles});
    }
    throw new Error("Unexpected GET " + path);
  }
  assert.equal(req.method(),"POST");
  if (path === "/api/materials/preview") {
    const data = req.postDataBuffer();
    const {kind,files} = JSON.parse(data.subarray(4,4+data.readUInt32BE(0)).toString());
    return reply({kind,previewId:"demo-1",fingerprint:"1".repeat(64),skipped:[],
      files:files.map(f => ({...f,role:"report"})),reports:files.map(f => ({path:f.path,references:[]}))});
  }
  if (path === "/api/materials/release") return reply({released:true});
  const body = req.postDataJSON();
  posts.push({path,body});
  if (path.startsWith("/api/model/") && body.modelConfigId) {
    const fields = ["modelConfigId"];
    if (Object.hasOwn(body,"thinking")) {
      assert.equal(typeof body.thinking,"boolean");
      fields.push("thinking");
    }
    if (path.endsWith("/session")) fields.push("verify");
    assert.deepEqual(Object.keys(body).sort(),fields);
    assert.ok(profiles.some(p => p.modelConfigId === body.modelConfigId));
  }
  if (path === fault?.path) {
    const {traceId} = fault;
    fault = null;
    return reply({error:{code:"invalid_request",message:"模拟服务暂时异常（HTTP 500）。稿件尚未发送。"},
      raw:"private-fixture-body"},400,traceId);
  }
  if (path === "/api/model/test") return reply({ok:true,model:saved.model,remote:true});
  if (path === "/api/model/session") {
    if (!body.modelConfigId) {
      assert.equal(typeof body.remember,"boolean");
      assert.deepEqual(body,{endpoint:"http://127.0.0.1:8901/v1",model:"local-test",apiKey:"",remember:body.remember,verify:true});
      const item = {modelConfigId:"session-"+"c".repeat(32),model:body.model,host:"127.0.0.1:8901",
        remote:false,hasKey:false};
      if (body.remember) profiles.push(item);
      return reply({...item,configured:true},201);
    }
    const item = profiles.find(p => p.modelConfigId === body.modelConfigId);
    assert.ok(item && body.verify === true);
    if (Object.hasOwn(body,"thinking")) Object.assign(item,{thinking:body.thinking,
      thinkingMode:body.thinking ? "enabled" : "disabled"});
    return reply({...(mismatched ? other : item),configured:true},201);
  }
  if (path === "/api/model/forget") {
    profiles = profiles.filter(p => p.modelConfigId !== body.modelConfigId);
    return reply({ok:true});
  }
  throw new Error("Unexpected POST " + path);
}

const home = mkdtempSync(join(tmpdir(),"papercheck-saved-model-"));
const browser = await chromium.launch({executablePath:process.argv[3] || shell || undefined,headless:true,
  env:{HOME:home,TMPDIR:home,PATH:"/usr/bin:/bin"},downloadsPath:home,
  args:["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND","--no-proxy-server"]});
try {
  const context = await browser.newContext({offline:true,serviceWorkers:"block",locale:"zh-CN",
    reducedMotion:"reduce",viewport:{width:1250,height:840}});
  await context.route("**/*",route => serve(route).catch(err => {errors.push(err.stack);return route.abort();}));
  let page;
  const el = id => page.locator("#"+id);
  const click = id => el(id).click();
  const has = (id,str) => el(id).filter({hasText:str}).waitFor();
  const cleared = async id => assert.ok(await el(id).evaluate(button => button.hidden));
  const error = async (target,trace) => {
    await has(target+"-trace",trace);
    assert.match(await el(target+"-error").innerText(),/HTTP 500/);
    assert.doesNotMatch(await page.locator("body").innerText(),/private-fixture-body/);
  };
  async function restart() {
    if (page) await page.close();
    const calls = [posts.length,reads,staleChecks];
    page = await context.newPage();
    page.setDefaultTimeout(5500);
    page.on("pageerror",err => errors.push(err.stack));
    await page.goto(origin);
    await has("service-state","已连接");
    await has("model-state-text",hint === true ? "已保存，待选用" : "未配置");
    assert.equal(await page.evaluate(() => state.modelConfigId),null);
    assert.deepEqual([posts.length,reads,staleChecks],calls);
  }

  await restart();
  await has("btn-configure-model","选用模型");
  await el("file-input").setInputFiles(["甲报告.pdf","乙报告.docx"].map(name =>
    ({name,mimeType:"application/octet-stream",buffer:Buffer.from("fixture-only")})));
  await click("btn-material-match");
  await has("btn-start-review","先选用模型");
  await has("pending-note","先选用模型");
  assert.equal(reads,0);
  await click("btn-start-review");
  await has("saved-title",saved.model);
  await has("settings-selection","无需重新填写");
  await has("settings-selection","多份文件");
  assert.ok(await el("cfg-thinking").isChecked());
  await has("cfg-thinking-value","默认开启");
  await has("cfg-thinking-help","强度随模型默认值");
  assert.equal(await el("cfg-key").inputValue(),"");
  assert.equal(posts.length,0);
  failNext("/api/model/test","aaaaaaaaaaaaaaaa");
  await click("btn-test-settings");
  await error("settings","aaaaaaaaaaaaaaaa");
  assert.deepEqual(logReads,[]);
  await click("settings-trace");
  await has("diagnostics-detail","上游模型接口返回 HTTP 500");
  const detail = await el("diagnostics-detail").innerText();
  assert.match(detail,/本机 HTTP 400/);
  assert.match(detail,/Mac 钥匙串/);
  assert.match(detail,/GET \/v1\/models/);
  assert.match(detail,/POST \/v1\/chat\/completions/);
  assert.doesNotMatch(detail,/private-fixture-body|甲报告|乙报告/);
  assert.equal(await el("diagnostics-list").locator("button").count(),1);
  await click("diagnostics-all");
  await el("diagnostics-list").locator("button").nth(1).waitFor();
  await el("diagnostics-list").locator('[data-trace="'+serviceTrace+'"]').click();
  await has("diagnostics-detail","本机 HTTP 500");
  assert.doesNotMatch(await el("diagnostics-detail").innerText(),/上游|POST \/v1/);
  await el("diagnostics-filter").selectOption("failed");
  await el("diagnostics-list").locator('[data-trace="'+testTrace+'"]').click();
  await click("diagnostics-refresh");
  await has("diagnostics-detail",testTrace);
  assert.deepEqual(logReads,[testTrace,null,null]);
  await click("diagnostics-close");
  assert.equal(await el("diagnostics-detail").textContent(),"");
  assert.ok(await el("settings-overlay").isVisible());
  assert.equal(posts.length,1);
  await click("btn-test-settings");
  await has("settings-error","连接验证通过");
  await cleared("settings-trace");
  assert.equal(await page.evaluate(() => state.modelConfigId),null);
  failNext("/api/model/session","bbbbbbbbbbbbbbbb");
  await click("btn-save-settings");
  await error("settings","bbbbbbbbbbbbbbbb");
  assert.ok(await page.locator("#model-list [data-saved].selected").isVisible());
  await click("btn-close-settings");
  await cleared("settings-trace");
  await has("btn-start-review","先选用模型");
  await click("btn-start-review");
  await click("btn-same-api");
  failNext("/api/model/catalog","cccccccccccccccc");
  await click("btn-model-catalog");
  await error("settings","cccccccccccccccc");
  await el("cfg-model").fill("demo");
  await cleared("settings-trace");
  mismatched = true;
  await page.locator("#model-list .use-model").click();
  await has("settings-error","所选模型不一致");
  await has("settings-trace","123456789abcdef0");
  assert.equal(await page.evaluate(() => state.modelConfigId),null);
  mismatched = false;
  await page.locator("#model-list .use-model").click();
  await has("btn-start-review","开始审查 2 份");
  await has("pending-note",saved.host);
  await has("pending-note","思考已开启");
  await has("pending-note","各页图像");
  assert.equal(await page.evaluate(() => state.modelConfigId),saved.modelConfigId);
  assert.deepEqual(posts.map(p => p.path),["/api/model/test","/api/model/test","/api/model/session",
    "/api/model/catalog","/api/model/session","/api/model/session"]);
  // The same window may still remember an ID after its local service restarted.
  const counts = [posts.length,reads];
  await page.reload();
  await has("service-state","已连接");
  await has("model-state-text","已保存，待选用");
  assert.equal(await page.evaluate(() => state.modelConfigId),null);
  assert.equal(staleChecks,1);
  assert.deepEqual([posts.length,reads],counts);

  profiles = [saved,other];
  await restart();
  await click("btn-open-settings");
  await has("saved-title",saved.model);
  await el("cfg-thinking").uncheck();
  await click("btn-test-settings");
  await has("settings-error","连接验证通过");
  assert.equal(saved.thinkingMode,"enabled");
  await click("btn-save-settings");
  await has("model-guide","思考已关闭");
  assert.deepEqual(posts.at(-1).body,{modelConfigId:saved.modelConfigId,thinking:false,verify:true});
  assert.equal(other.thinkingMode,"enabled");
  await restart();
  await click("btn-open-settings");
  await has("saved-title",saved.model);
  assert.equal(await el("cfg-thinking").isChecked(),false);
  assert.equal(await el("cfg-key").inputValue(),"");
  await click("btn-same-api");
  await el("cfg-model").fill("deepseek-v4-pro");
  assert.equal(await el("cfg-thinking").isChecked(),true);
  await page.locator("#model-list .entry-info").nth(1).click();
  assert.equal(await el("cfg-thinking").isChecked(),true);
  await click("btn-close-settings");
  await click("btn-history-home");
  await page.locator('.history-item[data-task="t"] > button').click();
  await click("btn-recheck");
  await el("recheck-model").selectOption(other.modelConfigId);
  failNext("/api/model/session","dddddddddddddddd");
  await click("btn-recheck-confirm");
  await error("recheck","dddddddddddddddd");
  await el("recheck-model").selectOption(saved.modelConfigId);
  await cleared("recheck-trace");
  failNext("/api/reviews/recheck","eeeeeeeeeeeeeeee");
  await click("btn-recheck-confirm");
  await error("recheck","eeeeeeeeeeeeeeee");
  await click("btn-recheck-close");
  await cleared("recheck-trace");
  assert.equal(posts.filter(p => p.path === "/api/reviews/recheck").length,1);

  profiles = [saved];
  await restart();
  await click("btn-open-settings");
  const remove = page.locator("#model-list .remove-model");
  await remove.click();
  failNext("/api/model/forget","ffffffffffffffff");
  await remove.click();
  await error("settings","ffffffffffffffff");
  await remove.click();
  await has("settings-error","已移除");
  await cleared("settings-trace");
  await click("btn-close-settings");
  await has("model-state-text","未配置");
  hint = undefined;
  await restart();
  await click("btn-open-settings");
  await el("cfg-endpoint").fill("http://127.0.0.1:8901/v1");
  await el("cfg-model").fill("local-test");
  await has("cfg-thinking-value","跟随服务设置");
  assert.ok(await el("cfg-thinking").isHidden());
  await el("cfg-remember").check();
  failNext("/api/model/session","invalid-header");
  await click("btn-save-settings");
  await has("settings-error","HTTP 500");
  await cleared("settings-trace");
  assert.equal(profiles.length,0);
  await el("cfg-remember").uncheck();
  await click("btn-save-settings");
  await has("model-state-text","local-test");
  assert.equal(profiles.length,0);
  await restart();
  await click("btn-open-settings");
  await el("cfg-endpoint").fill("http://127.0.0.1:8901/v1");
  await el("cfg-model").fill("local-test");
  await el("cfg-remember").check();
  await click("btn-save-settings");
  await has("model-state-text","local-test");
  assert.equal(profiles.length,1);
  hint = true;
  await restart();
  failNext("/api/model/profiles","a1b2c3d4e5f60789");
  await click("btn-configure-model");
  await has("settings-trace","a1b2c3d4e5f60789");
  await has("settings-error","未能读取已保存的配置");
  await click("btn-close-settings");
  await cleared("settings-trace");
  await has("model-state-text","已保存，待选用");
  await click("btn-configure-model");
  await has("saved-title","local-test");
  await has("saved-state","无需密钥");
  await click("btn-close-settings");
  await has("model-state-text","已保存，待选用");
  assert.deepEqual(errors,[]);
  console.log("PASS saved profile, explicit selection, preserved multi-file draft, diagnostic IDs, recheck and removal");
} catch (err) {
  console.error(errors);
  throw err;
} finally {
  await browser.close();
  rmSync(home,{recursive:true,force:true});
}
