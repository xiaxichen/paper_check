// Exercise the exact bridge injected by both the desktop window and the
// isolated WebView2 probe, with no browser, network or real document data.
import {readFileSync} from "node:fs";
import {runInNewContext} from "node:vm";
import {test} from "node:test";
import assert from "node:assert/strict";

const code = readFileSync(new URL("../Browser.cs", import.meta.url), "utf8")
  .match(/private const string Bridge = """\s*([\s\S]+?)\s*""";/)[1];
const root = "http://127.0.0.1:52837/";
function fixture({source = root, top = true, expected = root} = {}) {
  const file = {type:"file",multiple:true};
  const sent = [], received = [];
  const handlers = new Map();
  const listen = (key, callback) => handlers.set(key, callback);
  const context = {
    location:{href:source},
    navigator:{userActivation:{isActive:false}},
    document:{addEventListener:listen,getElementById:id => id === "file-input" ? file : undefined},
    window:{
      chrome:{webview:{postMessage:data => sent.push(data),addEventListener:listen}},
      PapercheckActivity:{
        native:({permission,front}) => received.push(["native",permission,front]),
        refresh:() => received.push(["refresh"]),
        open:async (id,preserve) => { await Promise.resolve(); received.push(["open",id,preserve]); }
      },
      showMessage:(level,text) => received.push(["message",level,text])
    }
  };
  context.window.top = top ? context.window : {};
  runInNewContext(code.replaceAll("__ROOT__",JSON.stringify(expected)),context);
  return {context,sent,received,handlers,file};
}

test("only the exact main document gets the bridge", () => {
  for (const options of [{source:"http://127.0.0.1:52836/"},{source:root + "x"},{top:false}]) {
    const {context,handlers} = fixture(options);
    assert.equal(context.window.PapercheckDesktop,undefined);
    assert.equal(context.window.webkit,undefined);
    assert.equal(handlers.size,0);
  }
});

test("the picker becomes single-select and the bridge checks settings activation", () => {
  const {context,sent,file,handlers} = fixture();
  assert.equal(context.window.PapercheckDesktop.platform,"windows");
  assert.equal(Object.isFrozen(context.window.webkit.messageHandlers),true);
  handlers.get("DOMContentLoaded")();
  assert.equal(file.multiple,false);
  const bridge = context.window.webkit.messageHandlers.papercheckProgress;
  bridge.postMessage({action:"ready"});
  bridge.postMessage({action:"settings"});
  context.navigator.userActivation.isActive = true;
  bridge.postMessage({action:"settings"});
  assert.deepEqual(sent,[{action:"ready"},{action:"settings"}]);
});

test("host replies stay structured, open in order and stop after navigation", async () => {
  const {received,handlers,context} = fixture();
  const send = data => handlers.get("message")({data});
  send({action:"native",permission:"granted",front:false});
  send({action:"refresh"});
  send({action:"open",eventId:"A",preserve:true});
  send({action:"open",eventId:"B",preserve:false});
  send({action:"message",level:"ok",text:"中文清单.xlsx"});
  send({action:"unknown"});
  await new Promise(resolve => setImmediate(resolve));
  context.location.href = "http://127.0.0.1:52838/";
  send({action:"refresh"});
  assert.deepEqual(received,[
    ["native","granted",false],["refresh"],["message","ok","中文清单.xlsx"],
    ["open","A",true],["open","B",false]
  ]);
});

test("the isolated about:blank probe can complete a two-way handshake", () => {
  const {context,sent,handlers} = fixture({source:"about:blank",expected:"about:blank"});
  const probe = readFileSync(new URL("../Browser.cs", import.meta.url), "utf8")
    .match(/core\.NavigateToString\("""[\s\S]*?<script>\s*([\s\S]*?)\s*<\/script>/)[1];
  runInNewContext(probe,context);
  assert.equal(sent[0].action,"ready");
  handlers.get("message")({data:{action:"native",permission:"granted",front:true}});
  assert.equal(sent[1].action,"started");
});
