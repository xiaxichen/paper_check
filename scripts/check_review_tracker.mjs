// Offline deterministic checks on the production observer, independent of the page's clock and DOM.
import {strict as assert} from "node:assert";
import {readFileSync} from "node:fs";
import {runInNewContext} from "node:vm";

const script = readFileSync(new URL("../papercheck/frontend/review-tracker.js",import.meta.url),"utf8");
const identity = {projectId:"demo",taskId:"t-1",documentVersion:"v-1"};
const task = (status,sequence=1) => ({...identity,status,sequence,progress:{
  phase:status === "queued" ? "queued" : "ai",step:"semantic",
  revision:sequence,total:4,processed:3,unit:"batches",timingAvailable:true,stageMs:{ai:3000},elapsedMs:3000
}});
const ok = data => ({ok:true,data});
const refused = {ok:false,error:{message:"原稿版本已变化，请另建任务。"}};
function pending() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return {promise,resolve};
}
function fixture(initial) {
  let now = 100000;
  const calls = {start:0,resume:0,progress:0};
  const data = {next:initial,refused:[],changes:[]};
  const Api = {
    startReview:async () => { calls.start++; return data.reply; },
    resumeReview:async () => { calls.resume++; return data.reply; },
    getProgress:async () => { calls.progress++; return ok(await data.next); },
  };
  const Tracker = runInNewContext(script + "\nReviewTracker",{
    Api,AbortController,clearTimeout,setTimeout,Date:{now:()=>now,parse:Date.parse}});
  const m = Tracker.create({visible:()=>true, changed:(w,from)=>data.changes.push([from,w.task.status]),
    rejected:(_,message)=>data.refused.push(message)});
  const w = m.watch(structuredClone(initial));
  return {m,w,calls,data,Tracker,advance:ms=>now+=ms};
}

// Two explicit attempts are allowed after a rejected start. A refresh itself never sends a command.
{
  const {m,w,calls,data} = fixture(task("queued"));
  data.reply = refused;
  await m.run(w);
  assert.equal(m.active().length,0);
  await m.refresh(w);
  assert(w.stopped);
  assert.equal(calls.start,1);
  data.reply = ok({...task("completed",4),resultId:"r-1"});
  await m.run(w);
  assert.equal(w.task.status,"completed");
  assert.equal(calls.start,2);
  assert.equal(calls.resume,0);
}

// A queued task adopted on restart can vanish before the worker starts.
// The authoritative record may still be paused and must allow an explicit resume.
for (const resume of [false,true]) {
  const {m,w,calls,data,advance} = fixture(task("queued"));
  Object.assign(w,{fromQueue:true,resuming:resume,resumeFrom:1});
  data.next = task(resume ? "interrupted" : "queued");
  advance(3000);
  await m.checkQueue(w);
  assert.equal(m.active().length,0);
  assert.equal(w.task.status,data.next.status);
  assert.equal(w.resuming,false);
  assert.equal(calls.start+calls.resume,0);
}

// A real resume rejection has its own sequence number. Show it even after reconciling that revision.
{
  const {m,w,calls,data} = fixture(task("interrupted"));
  data.next = task("interrupted",2);
  data.reply = refused;
  await m.run(w,"original-model");
  assert.match(data.refused[0],/原稿版本/);
  assert.equal(w.task.sequence,2);
  assert.equal(m.active().length,0);
  assert.equal(calls.resume,1);
}

// Old history without timing has a local stopwatch. Time spent paused must stay outside the clock.
{
  const initial = task("interrupted");
  initial.progress.timingAvailable = false;
  const {m,w,data,advance,Tracker} = fixture(initial);
  advance(120000);
  const reviewing = task("reviewing",2);
  reviewing.progress.timingAvailable = false;
  data.reply = ok(reviewing);
  await m.run(w,"original-model");
  advance(3000);
  assert.equal(Tracker.view(w).waitingMs,3000);
}

// If a command is still outstanding when the saved pause arrives, another user gesture can continue.
// A late HTTP response from the first command must not overwrite the second.
{
  const {m,w,data,calls} = fixture(task("queued"));
  const p = pending();
  data.reply = p.promise;
  const started = m.run(w);
  data.next = task("interrupted",2);
  await m.refresh(w);
  assert.equal(w.command,null);
  data.reply = ok({...task("completed",5),resultId:"r-2"});
  await m.run(w,"original-model");
  p.resolve(ok(data.next));
  await started;
  assert.deepEqual([w.task.status,w.task.resultId,calls.start,calls.resume],["completed","r-2",1,1]);
}

// Single-flight in each window. Returning to the foreground retires an old generation,
// even if the old transport fails to honor AbortController.
{
  const {m,w,calls,data} = fixture(task("reviewing",3));
  const p = pending();
  data.next = p.promise;
  const before = m.refresh(w);
  assert.equal(m.refresh(w),before);
  assert.equal(calls.progress,1);
  data.next = task("aggregating",5);
  await m.refresh(w,true);
  p.resolve(task("reviewing",4));
  await before;
  assert.equal(w.task.status,"aggregating");
  assert.equal(w.task.sequence,5);
  assert.equal(calls.progress,2);
}
console.log("7 review tracker cases passed. No network or model used.");
