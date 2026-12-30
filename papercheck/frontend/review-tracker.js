/* 每个项目、任务、原稿版本只有一个观察器。只有 run() 能启动或恢复审查。
 * 轮询、重新连接、切换项目、重开历史只读状态。 */
const ReviewTracker = (() => {
  const isActive = t => ["queued","indexing","reviewing","aggregating"].includes(t?.status);
  const isReady = t => ["partial","completed"].includes(t?.status);
  const key = t => JSON.stringify([t.projectId, t.taskId, t.documentVersion]);
  const matches = (a, b) => Boolean(a && b && a.projectId && a.taskId && a.documentVersion &&
    a.projectId === b.projectId && a.taskId === b.taskId && a.documentVersion === b.documentVersion);
  const lag = (now, then) => Math.max(0, now - then);
  const progressKey = t => [t.status,t.progress?.step,t.progress?.total,t.progress?.processed,
    t.progress?.skipped,t.progress?.lastProgressAt].join("/");

  function newWatch(task, now) {
    return {task, started:now, lastOK:now, changed:now, since:now, next:0, failures:0, generation:0,
      loading:null, command:null, pausing:false, resuming:false, connecting:false, lost:false,
      stopped:false, autoOpen:false, readError:false};
  }
  function activity(w) {
    return !!w && !w.stopped && (isActive(w.task) || w.resuming);
  }
  function current(w, data) {
    const old = w.task;
    if (!matches(old,data) || !(isActive(data) || isReady(data) || ["interrupted","failed"].includes(data.status))) return false;
    if (old.resultId && data.resultId && old.resultId !== data.resultId) return false;
    if ((isReady(old) || old.status === "failed") && old.status !== data.status) return false;
    if (old.status === "interrupted" && data.status !== old.status && !w.resuming &&
        (data.sequence ?? 0) <= (old.sequence ?? 0)) return false;
    if (data.sequence != null && old.sequence != null) {
      if (data.sequence < old.sequence) return false;
      if (data.sequence === old.sequence && data.progress && old.progress &&
          (data.progress.revision ?? 0) < (old.progress.revision ?? 0)) return false;
    }
    return true;
  }
  function accept(w, data, now) {
    if (!current(w,data)) return false;
    const old = w.task;
    // A resume can wait behind another review. The last persisted task then still says paused.
    if (w.resuming && data.status === "interrupted" && (data.sequence ?? 0) <= w.resumeFrom) {
      w.awaitingResume = data;
      w.lastOK = w.since = now;
      w.connecting = w.lost = false;
      w.failures = 0;
      return true;
    }
    if (progressKey(old) !== progressKey(data)) w.changed = now;
    if (!isReady(old) && isReady(data)) w.autoOpen = true;
    for (const name of ["status","sequence","progress","coverage","originalName","format","modelIdentity","reviewMode","thinkingMode","materials","archive",
      "modelConfigId","modelCallLimit","fullReview","includeHidden","repairOf","pdfVision","resultId","reviewSummary","restrictedNote","failureReason",
      "interruptedAtPhase","interruptReason","requestId"]) {
      if (data[name] !== undefined) old[name] = data[name];
    }
    const failed = data.events?.findLast(e => e.data?.to === "failed");
    if (failed?.data.reason) old.failureReason = failed.data.reason;
    w.awaitingResume = null;
    w.resuming = w.connecting = w.lost = false;
    if (data.status !== "queued") w.stopped = false;
    if (data.status === "interrupted") {
      const refusal = data.events?.findLast(e => ["resume_rejected","resume_failed"].includes(e.eventType));
      if (refusal?.data?.reason && refusal.sequence === data.sequence) {
        w.problem = "恢复未成功。" + refusal.data.reason;
      }
    }
    if (!isActive(old)) w.pausing = false;
    w.failures = 0;
    w.lastOK = w.since = now;
    return true;
  }

  function view(w, now = Date.now()) {
    const p = w.task.progress || {};
    const running = activity(w);
    const sync = lag(now,w.lastOK);
    const stamp = Date.parse(p.lastProgressAt);
    const idle = lag(now,Number.isFinite(stamp) ? stamp : w.changed);
    const fresh = w.lost ? "lost" : w.connecting ? "connecting" :
      running && !w.failures && idle >= 30000 ? "slow" : "ok";
    // Interpolate the running clock only while connected. Counts always come from receipts.
    const extra = running && !w.resuming && !w.connecting && !w.lost ? sync : 0;
    const stageMs = {...p.stageMs};
    if (Number.isFinite(stageMs[p.phase])) stageMs[p.phase] += extra;
    const waitingOnly = p.timingAvailable === false || !w.task.progress;
    return {elapsedMs:(p.elapsedMs || 0) + extra, stageMs, waitingOnly,
      waitingMs:waitingOnly ? lag(w.lastOK,w.started) + extra : (p.waitingMs || 0) + extra,
      fresh, sinceSyncSec:sync / 1000, sinceProgressSec:idle / 1000, pausing:w.pausing,
      resuming:w.resuming, readError:w.readError, readyPending:w.readError || w.autoOpen};
  }

  function create({changed, visible, rejected}) {
    const watches = new Map();
    const get = task => task && watches.get(key(task));
    const active = () => [...watches.values()].filter(activity);

    function watch(task) {
      const id = key(task);
      let w = watches.get(id);
      if (!w) {
        watches.set(id,w = newWatch(task,Date.now()));
      } else if (task !== w.task) {
        // History carries the file and model identity. An older list must never rewind live progress.
        if (task.reselectedModelId && w.task.status === "queued" && !w.command) {
          w.task.reselectedModelId = task.reselectedModelId;
        }
        for (const k of ["originalName","format","modelIdentity","reviewMode","thinkingMode","modelConfigId","requestId","modelCallLimit","fullReview","includeHidden","repairOf","pdfVision","materials","archive","comparisonId","reviewSummary"]) {
          if (w.task[k] == null && task[k] != null) w.task[k] = task[k];
        }
        if (task.sequence != null && task.sequence > (w.task.sequence ?? -1)) accept(w,task,Date.now());
      }
      return w;
    }

    function forgetExcept(keep) {
      for (const [id,w] of watches) {
        if (!activity(w) && !w.command && !w.loading && !keep(w.task)) watches.delete(id);
      }
    }

    function cancelRead(w) {
      w.generation++;
      w.loading?.controller.abort();
      w.loading = null;
    }

    function poll(w, full = false) {
      if (w.loading) return w.loading.promise;
      const t = w.task, before = w.generation;
      const controller = new AbortController();
      const timeout = setTimeout(() => controller.abort(),10000);
      const promise = (async () => {
        try {
          const res = await Api.getProgress(t.taskId,t.projectId,full || w.failures ? 0 : t.sequence || 0,controller.signal);
          if (before !== w.generation) return;
          const now = Date.now(), was = t.status;
          if (res.ok && accept(w,res.data,now)) {
            if (!activity(w) && t.status !== "queued") {
              // A committed response takes precedence over a delayed or lost POST response.
              w.command = null;
            }
            w.next = now + (visible() ? 3000 : 8000);
            changed(w,was);
          } else if (activity(w)) {
            // Ignore slow/out-of-order replies; a single missed refresh is quiet.
            if (visible() && !res.ok) {
              w.failures++;
              w.connecting = false;
              if (w.failures >= 3) w.lost = true;
            }
            w.next = now + (w.lost ? 5000 : 3000);
            changed(w,was);
          }
        } finally {
          clearTimeout(timeout);
          if (w.loading?.controller === controller) w.loading = null;
        }
      })();
      w.loading = {controller,promise};
      return promise;
    }

    function refresh(w, returning = false) {
      if (!w) return;
      if (returning && activity(w)) {
        // A throttled background request can pre-date sleep. Invalidate it before a full read.
        if (w.loading && !w.connecting) cancelRead(w);
        w.since = Date.now();
        w.connecting = true;
        w.lost = false;
        w.failures = 0;
      }
      return poll(w,true);
    }

    function tick(now) {
      for (const w of active()) {
        if (visible() && lag(now,w.since) >= 15000) w.lost = true;
        if (now >= w.next) poll(w,w.lost);
      }
    }

    async function run(w, modelId) {
      if (w.command || (modelId ? w.task.status !== "interrupted" : w.task.status !== "queued")) return;
      cancelRead(w);
      const {task:t} = w;
      const command = w.command = {kind:modelId ? "resume" : "start"};
      w.problem = "";
      w.fromQueue = false;
      w.stopped = w.lost = w.connecting = w.readError = false;
      w.resuming = Boolean(modelId);
      w.resumeFrom = t.sequence ?? 0;
      w.started = w.since = w.lastOK = w.changed = Date.now();
      w.failures = 0;
      w.next = w.since + 500;
      changed(w,t.status);
      const res = await (modelId ? Api.resumeReview(t.projectId,t.taskId,modelId) :
        Api.startReview(t.projectId,t.taskId,t.reselectedModelId));
      if (w.command !== command) return;
      w.command = null;
      const was = t.status;
      if (res.ok && accept(w,res.data,Date.now())) {
        // The command response can arrive a moment after the terminal GET.
        if (w.resuming && t.status === "interrupted") w.resuming = false;
        if (!activity(w)) cancelRead(w);
        changed(w,was);
      } else {
        // Reconcile a lost HTTP reply by reading this task. Never repeat the POST.
        const generation = w.generation;
        if (activity(w)) await refresh(w);
        if (generation !== w.generation) return;
        if (t.status === "queued" || (modelId && t.status === "interrupted")) {
          w.resuming = false;
          w.stopped = true;
          rejected(w,res.error?.message || "暂未确认本轮启动，请从审查历史查看进展。");
        }
        changed(w,was);
      }
    }

    async function checkQueue(w) {
      // A waiting request owned by a different window disappeared. Read the persisted
      // state once before clearing the wait indicator. A late listing cannot end a review.
      if (w.command || w.checking || !w.fromQueue || !(w.task.status === "queued" || w.resuming)) return;
      w.checking = true;
      const generation = w.generation, previous = w.lastOK;
      try {
        await refresh(w);
        if (generation !== w.generation || w.command || !w.fromQueue || w.lastOK === previous) return;
        const was = w.task.status;
        if (w.task.status === "queued" || w.resuming) {
          w.resuming = false;
          if (w.awaitingResume) accept(w,w.awaitingResume,Date.now());
          w.stopped = true;
          rejected(w,w.task.status === "interrupted" ?
            "本机排队已结束，原进度仍保留。请核对后继续。" : "本机排队已结束，未收到启动确认。请从审查历史查看本轮。");
        }
        w.fromQueue = false;
        changed(w,was);
      } finally { w.checking = false; }
    }

    async function pause(w) {
      const t = w?.task;
      if (!t || w.pausing || t.progress?.pauseRequested || !["indexing","reviewing"].includes(t.status)) return;
      w.pausing = true;
      changed(w,t.status);
      const res = await Api.pauseReview(t.projectId,t.taskId);
      if (!res.ok || !res.data?.accepted) {
        w.pausing = false;
        await refresh(w);
        if (["indexing","reviewing"].includes(t.status) && !t.progress?.pauseRequested) {
          rejected(w,res.error?.message || "暂停尚未受理，请稍后再试。");
        }
      } else if (activity(w)) await refresh(w);
    }

    return {get,watch,forgetExcept,active,poll,refresh,tick,run,pause,checkQueue};
  }
  return {create,activity,matches,isActive,isReady,view};
})();
