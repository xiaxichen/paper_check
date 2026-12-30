// Isolated browser against production handlers and a local synthetic SSE transport.
// node tests/test_3033_chat_ui.mjs <playwright> <chromium> <python> [screenshot-folder]
import assert from "node:assert/strict";
import {spawn} from "node:child_process";
import {mkdtempSync, rmSync, writeFileSync} from "node:fs";
import {createRequire} from "node:module";
import {createInterface} from "node:readline";
import {tmpdir} from "node:os";
import {join} from "node:path";
import {fileURLToPath} from "node:url";
const {chromium} = createRequire(import.meta.url)(process.argv[2] || "playwright");
const home = mkdtempSync(join(tmpdir(),"pc-chat-ui-"));
const env = {HOME:home,TMPDIR:home,LANG:"en_US.UTF-8",PATH:"/usr/bin:/bin:/opt/homebrew/bin"};
const fixture = fileURLToPath(new URL("test_3033_chat_web.py",import.meta.url));
const server = spawn(process.argv[4] || "python3",["-IB",fixture,home],{env});
const errors = [], history = [], log = [];
server.stderr.on("data",s => log.push(s.toString()));
const lines = createInterface({input:server.stdout});
let browser, page, calls = 0;
try {
  const info = await new Promise((resolve,reject) => {
    lines.once("line",line => resolve(JSON.parse(line)));
    server.once("exit",() => reject(new Error(log.join(""))));
  });
  lines.on("line",line => { if (line.startsWith("model_call")) calls++; });
  browser = await chromium.launch({executablePath:process.argv[3],headless:true,env,
    args:["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--no-proxy-server"]});
  const context = await browser.newContext({locale:"zh-CN",timezoneId:"Asia/Shanghai",serviceWorkers:"block",
    reducedMotion:"reduce",viewport:{width:1240,height:820}});
  await context.route("**/*",async route => {
    const url = new URL(route.request().url());
    if (url.origin !== info.url) {errors.push("external " + url.origin); return route.abort();}
    if (url.pathname.startsWith("/api/chat/")) history.push(url.pathname.split("/").at(-1));
    await route.continue();
  });
  page = await context.newPage();
  page.setDefaultTimeout(6500);
  page.on("pageerror",err => errors.push(err.stack));
  page.on("console",msg => { if (msg.type() === "error") errors.push(msg.text()); });
  await page.addInitScript(id => sessionStorage.setItem("papercheck.profile",id),info.profile);
  const el = key => page.locator("#inspect-" + key);
  const open = async (type="docx") => {
    await page.goto(info.url);
    await page.locator("#btn-history-home").click();
    await page.locator('.history-item[data-task="' + info[type] + '"] > button').click();
    await page.locator("#findings-body .inspect-open").first().click();
    await el("selection").filter({hasText:type==="raw" ? "旧轮仅回看" : "deepseek-flash"}).waitFor();
  };
  const shot = async name => {
    if (process.argv[5]) await page.screenshot({path:join(process.argv[5],name + ".png")});
  };
  const command = key => el("tabs").locator('[data-inspect-command="'+key+'"]');
  const chat = el("dialog"), input = el("input");
  const send = async q => {await input.fill(q); await input.press("Enter");};
  const done = n => page.waitForFunction(n =>
    document.querySelectorAll("#inspect-turns [data-status=completed]").length === n &&
    !document.querySelector("#inspect-status").textContent.includes("读取"), n);
  async function layout(width,height) {
    await page.setViewportSize({width,height});
    const check = await chat.evaluate(root => {
      const over = [...root.querySelectorAll("#inspect-query,#inspect-content,#inspect-model,#inspect-conversation,#inspect-origin")]
        .filter(n => n.clientWidth && n.scrollWidth > n.clientWidth+1).map(n=>[n.id,n.clientWidth,n.scrollWidth]);
      const location = name => document.querySelector("#inspect-"+name).getBoundingClientRect().toJSON();
      return {over,dialog:location("dialog"),send:location("send"),input:location("input"),close:location("close"),
        thread:location("conversation")};
    });
    assert.deepEqual(check.over,[],JSON.stringify(check));
    for (const key of ["dialog","input","close","send"]) {
      const rect = check[key];
      assert.ok(rect.left >= 0 && rect.top >= 0 && rect.right <= width && rect.bottom <= height,JSON.stringify(check));
    }
    assert.ok(check.thread.height >= 90, JSON.stringify(check));
  }
  await open();
  await shot("chat-new");
  await el("model").click();
  assert.match(await el("disclosure").innerText(),/本轮审查 1 次.*查证对话 0 次/);
  await shot("chat-plan");
  await el("plan-close").click();
  await chat.locator(".chat-draft").first().click();
  assert.ok((await input.inputValue()).includes("回看"));
  assert.equal(await el("turns").locator("article").count(),0);
  assert.equal(calls,0);
  await input.fill("未发送的草稿");
  for(const key of ["evidence","why","scope","trace","chat"]) {
    await command(key).click();
    assert.equal(await input.inputValue(),"未发送的草稿");
  }
  await el("menu").click();
  await input.press("ArrowDown");
  await input.press("Enter");
  assert.equal(await command("evidence").getAttribute("aria-pressed"),"true");
  assert.equal(await input.inputValue(),"未发送的草稿");
  await el("content").locator("[data-inspect-source]").first().click();
  await el("reader-body").locator(".chat-quote").waitFor();
  await el("reader-return").click();
  await command("chat").click();
  await input.dispatchEvent("compositionstart");
  await input.dispatchEvent("keydown",{key:"Enter",keyCode:229,isComposing:true});
  await input.dispatchEvent("compositionend");
  await input.press("Shift+Enter");
  assert.ok((await input.inputValue()).includes("\n"));
  assert.equal(calls,0);
  await send("这是目录标题，为什么会报残句？");
  await done(1);
  assert.equal(calls,1);
  assert.ok((await chat.innerText()).includes("目录标题"));
  assert.equal(await chat.locator("[data-test]").count(),0);
  assert.equal((await chat.innerText()).includes("PRIVATE_REASONING"),false);
  await input.fill("下一条草稿");
  await chat.locator(".chat-inline").first().click();
  await el("reader-body").locator(".chat-quote").waitFor();
  await el("reader-office").click();
  await page.locator("#office-dialog").waitFor();
  await page.locator("#office-close").click();
  await el("reader-return").click();
  assert.equal(await input.inputValue(),"下一条草稿");
  await send("再对照附件");
  await done(2);
  assert.equal(calls,3);
  await shot("chat-turns");
  await chat.locator('[data-citation-id="2"]').click();
  await el("reader-body").locator(".chat-cells .is-target").filter({hasText:"19"}).waitFor();
  await shot("chat-sheet");
  await page.keyboard.press("Escape");
  for (const [w,h] of [[740,500],[390,640],[320,500],[280,440],[1240,820]]) {
    await layout(w,h);
    await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
    if (await el("latest").isVisible()) await el("latest").click();
    const last=await chat.locator(".chat-answer").last().boundingBox();
    const footer=await el("query").boundingBox();
    assert.ok(last && footer && last.y+last.height<=footer.y+1,JSON.stringify({w,h,last,footer}));
    await shot("chat-" + w);
  }
  await send("停止时保留已收到的回答");
  await chat.locator(".chat-answer").last().filter({hasText:"收到的部分回答"}).waitFor();
  await shot("chat-generating");
  await el("stop").click();
  await chat.locator(".chat-turn[data-status=stopped]").waitFor();
  assert.equal(calls,4);
  await shot("chat-stopped");
  await chat.locator(".chat-retry").click();
  await done(3);
  assert.equal(await chat.locator("[data-test]").count(),0);
  assert.ok((await chat.innerText()).includes("<i data-test>文本</i>"));
  assert.equal(calls,5);
  await el("close").click();
  await page.locator("#tier-select").selectOption("standard");
  await page.locator("#findings-body .inspect-open").last().click();
  await el("selection").filter({hasText:"deepseek-flash"}).waitFor();
  assert.equal(await el("turns").locator("article").count(),0);
  assert.match(await el("limits").innerText(),/本条 0 次/);
  assert.match(await el("disclosure").textContent(),/查证对话 5 次.*其中本条 0 次/);
  await el("close").click();
  await open();
  await done(3);
  assert.equal(await chat.locator("[data-test]").count(),0);
  assert.ok((await chat.innerText()).includes("<i data-test>文本</i>"));
  assert.equal(calls,5);
  await el("close").click();
  await open("pdf");
  await send("查看PDF下一页");
  await done(1);
  await chat.locator('[data-citation-id="2"]').click();
  await el("reader-body").locator("img").waitFor();
  await shot("chat-pdf");
  assert.ok((await el("reader-body").innerText()).includes("缩略语"));
  await el("reader-return").click();
  await el("close").click();
  await open("raw");
  await input.fill("含隐藏内容的旧稿");
  assert.equal(await el("send").isDisabled(),true);
  assert.equal(await el("consent").isHidden(),true);
  assert.match(await el("status").innerText(),/另开一轮 AI 审查/);
  await input.press("Enter");
  await command("evidence").click();
  assert.ok((await el("content").innerText()).includes("正文表目录"));
  assert.equal(calls,7);
  await shot("chat-readonly");
  await el("close").click();
  await open("legacy");
  await input.fill("再核对一次");
  assert.equal(await el("send").isDisabled(),true);
  await shot("chat-legacy");
  await el("confirm").check();
  await el("send").click();
  await done(1);
  assert.equal(calls,8);
  const diagnostics = await page.evaluate(async () => (await Api.diagnostics()).data.events);
  const traces = new Set(diagnostics.filter(e=>e.stage==="request" && e.action==="chat.send").map(e=>e.traceId));
  assert.equal(traces.size,6);
  const modelEvents = diagnostics.filter(e=>e.stage==="model.text" && e.outcome!=="started" && e.action==="chat.send");
  assert.equal(modelEvents.length,calls);
  assert.ok(modelEvents.every(e=>traces.has(e.traceId) && e.taskRef && e.profileRef));
  assert.ok(diagnostics.some(e=>e.action==="chat.stop"));
  assert.ok(diagnostics.some(e=>e.action==="chat.source"));
  assert.ok(!diagnostics.some(e=>e.action==="chat.events" || e.action==="request.invalid"));
  assert.doesNotMatch(JSON.stringify(diagnostics),/PRIVATE_REASONING|合成稿|佐证.xlsx|正文表目录|这是目录标题|下一条草稿/);
  assert.deepEqual(errors,[]);
  const summary={passed:true,transport:"synthetic SSE",externalRequests:0,calls,
    submissions:history.filter(x=>x==="send").length,sources:history.filter(x=>x==="source").length,
    viewportWidths:[1240,740,390,320,280],assertions:["IME selection","Shift+Enter","commands and draft",
      "Word paragraph","Excel cell","PDF physical page","stream and stop","retry","tier switch",
      "separate opinion usage","legacy consent","legacy visible text restriction","scoped diagnostic traces","redacted logs"]};
  if (process.argv[5]) writeFileSync(join(process.argv[5],"chat-audit.json"),JSON.stringify(summary,null,2)+"\n");
  console.log("3033 chat UI passed",summary);
} catch (error) {
  console.error({errors,history,calls,log:log.slice(-8),body:await page?.locator("body").innerText().then(x=>x.slice(-1150))});
  if (page && process.argv[5]) await page.screenshot({path:join(process.argv[5],"chat-failure.png")});
  throw error;
} finally {
  await browser?.close();
  server.kill();
  rmSync(home,{recursive:true,force:true});
}
