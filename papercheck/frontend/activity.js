/* 工作台和桌面客户端共用服务端的活动清单。前台只负责当前视图和已读确认。
 * 切换页面不销毁观察器。窗口刷新与通知点击只走读取接口。 */
const PapercheckActivity = (() => {
  const {matches,isReady,isActive,activity,view} = ReviewTracker;
  const prefs = {notifyOnFinish:true,detailsOpen:false,guideDismissed:false};
  const bridge = window.webkit?.messageHandlers?.papercheckProgress;
  let permission = bridge ? "unknown" : "web", front = !bridge;
  let initialized = false, inbox = [], strip = null, paired = null, choice = null, pinned = null;
  let lastTick = 0, nextCheck = 0, syncing = null, again = false, opening = 0, revision = 0;
  let saving = Promise.resolve(), preferencesPending = 0;
  const deferredNote = "已保留当前工作，稍后可从顶部提醒或审查历史查看。";
  const snoozed = new Set(), claimed = new Set(), reading = new Set(), read = new Set();
  const visible = () => front && !document.hidden;
  const page = () => document.body.dataset.page;
  const onTask = w => state.currentTask === w.task && page() === "status";
  const covered = () => state.submitting || state.export.open || state.export.busy ||
    state.evidence.open || Boolean(document.querySelector("dialog[open]"));
  const tracker = ReviewTracker.create({visible, changed, rejected});

  function post(action, extra = {}) {
    try { bridge?.postMessage({action,...extra}); }
    catch { permission = "unavailable"; }
  }

  function busy() {
    return {submitting:Boolean(state.submitting || TriageReview.saving()),exporting:Boolean(state.export.busy || TriageReview.exporting()),
      active:tracker.active().length > 0};
  }

  function native(data) {
    const was = visible();
    if (["unknown","granted","denied","unavailable"].includes(data.permission)) permission = data.permission;
    if (typeof data.front === "boolean") front = data.front;
    Onboarding.foreground(front);
    if (!initialized) return;
    if (!was && visible()) refresh();
    else paint();
  }

  function preference(values,trusted = false) {
    Object.assign(prefs,values);
    preferencesPending++;
    paint();
    saving = saving.then(async () => {
      const res = await Api.notifyPreferences(values);
      preferencesPending--;
      if (res.ok) {
        post("preferences");
        if (trusted && values.notifyOnFinish && prefs.notifyOnFinish && permission === "unknown") post("requestPermission");
      } else showMessage("warn","本次提醒设置暂未保存，请检查本机服务后重试。");
      if (!preferencesPending) sync(true);
    });
  }

  function marks() {
    const ids = new Set(inbox.filter(e => e.projectId === state.projectId).map(e => e.taskId));
    for (const el of document.querySelectorAll(".recent-item[data-task],.history-item[data-task]")) {
      const unread = ids.has(el.dataset.task);
      el.classList.toggle("unread",unread);
      const button = el.matches("button") ? el : el.querySelector("button");
      if (unread) button?.setAttribute("aria-description","有未读提醒");
      else button?.removeAttribute("aria-description");
    }
    $("history-unread").hidden = !inbox.length;
    $("history-unread").textContent = "查看未读（" + inbox.length + "）";
  }

  async function markRead(e) {
    if (!e || read.has(e.eventId) || reading.has(e.eventId)) return;
    reading.add(e.eventId);
    const res = await Api.notifyRead(e.eventId);
    reading.delete(e.eventId);
    if (!res.ok) { nextCheck = Date.now() + 3000; return; }
    read.add(e.eventId);
    if (pinned?.eventId === e.eventId) pinned = null;
    inbox = inbox.filter(item => item.eventId !== e.eventId);
    post("read",{eventId:e.eventId});
    marks();
    paint();
  }

  function displayed(e) {
    if (!visible() || covered() || !matches(state.currentTask,e) || state.currentTask.status !== e.status) return false;
    if (isReady(e)) return page() === "results" && state.currentResultId === e.resultId && !!state.resultHeader;
    return page() === "status" && ["failed","interrupted"].includes(e.status);
  }

  function notify(e) {
    if (!visible() || !e || e.claimed || claimed.has(e.eventId) || reading.has(e.eventId)) return;
    claimed.add(e.eventId);
    Api.notifyClaim(e.eventId).then(res => {
      if (!res.ok) claimed.delete(e.eventId);
      else e.claimed = true;
    });
  }

  function status(w) {
    const task = w.task, p = task.progress || {};
    const opt = {...view(w), ...prefs, permission};
    opt.readyPending ||= !!w.readingResult;
    $("partial-section").hidden = !ProgressView.limited(task) || opt.readyPending;
    ProgressView.render(task,opt);
    const stopping = w.pausing || p.pauseRequested;
    $("btn-pause").hidden = !["indexing","reviewing"].includes(task.status);
    $("btn-pause").disabled = !!stopping || w.lost;
    $("btn-cancel").textContent = activity(w) ? "收起进度" : "返回选稿";
    $("btn-resume").disabled = !!(w.resuming || w.command || w.lost);
    $("btn-view-results").hidden = !isReady(task) || !task.resultId || w.autoOpen || w.readingResult;
    $("btn-view-results").textContent = w.readError ? "重新读取清单" : "查看清单";
    if (task.status === "interrupted" && w.problem) $("interrupted-reason").textContent = w.problem;
    if (w.stopped && task.status === "queued") {
      $("status-badge").textContent = "待确认";
      $("progress-action").textContent = "本轮启动尚未确认";
      $("status-detail").textContent = w.problem || "请打开审查历史，查看本轮状态。";
      $("progress-bar").hidden = true;
      $("progress-sync").textContent = "";
    }
  }

  function paint() {
    if (!initialized) return;
    const task = state.currentTask, w = tracker.get(task);
    if (w && onTask(w)) status(w);
    const opt = {...prefs,permission,unread:inbox.length};
    ProgressView.settings(opt);
    // Keep working on the user's current page. A click is needed to change reports.
    const other = tracker.active().find(item => !onTask(item));
    const current = e => matches(e,task) && (page() === "status" || page() === "results");
    const notice = inbox.find(e => !current(e) && !snoozed.has(e.eventId));
    // When the next review begins, keep the previous completion directly accessible.
    const event = pinned && !current(pinned) ? pinned : notice;
    strip = event || other?.task || null;
    const source = tracker.get(strip);
    const data = event && source && event.status === source.task.status ? source.task : strip;
    ProgressView.mini(data,event ? {notice:true} : other ? view(other) : {});
    paired = event && other ? other.task : null;
    ProgressView.paired(paired,paired ? view(other) : {});
    if (event && !covered()) notify(event);
    if (w?.autoOpen && onTask(w) && visible() && !covered() && !w.readError && !w.readingResult) {
      w.autoOpen = false;
      openResultForTask({keepCache:true});
    }
  }

  function presented(task) {
    const w = tracker.get(task);
    if (w) w.readError = w.autoOpen = w.readingResult = false;
    if (page() === "results") ProgressView.notice(task,{notice:true});
    for (const item of inbox) if (displayed(item)) markRead(item);
    if (pinned && displayed(pinned)) {
      if ($("message").textContent === deferredNote) clearMessage();
      markRead(pinned);
      pinned = null;
    }
    paint();
  }

  function changed(w, was) {
    const task = w.task;
    if (onTask(w)) {
      if (was !== task.status) renderTaskState(task);
      else {
        renderVisionCoverage($("status-vision"),task);
        renderMaterialCoverage($("status-materials"),task);
      }
    }
    if (task.status !== was) {
      Onboarding.transition(task,was);
      if (task.projectId === state.projectId) refreshHistory();
      if (!activity(w)) sync(true);
    }
    paint();
  }

  function rejected(w,message) {
    w.problem = w.task.status === "interrupted" ? "暂未恢复。" + message : message;
    if (!onTask(w)) return;
    if (w.task.status === "interrupted") {
      $("interrupted-reason").textContent = "暂未恢复。" + message;
    } else showMessage("warn",message);
  }

  function reconcile(data,visibility) {
    if (!preferencesPending) {
      for (const k of Object.keys(prefs)) if (typeof data[k] === "boolean") prefs[k] = data[k];
      if ($("progress-details").open !== prefs.detailsOpen) $("progress-details").open = prefs.detailsOpen;
    }
    let refreshRows = false;
    for (const w of tracker.active()) {
      if (!data.active.some(t => matches(t,w.task))) tracker.checkQueue(w);
    }
    for (const t of data.active) {
      if (!isActive(t) || !matches(t,t)) continue;
      const prior = tracker.get(t);
      if (prior) prior.fromQueue = t.status === "queued";
      // The activity list discovers other tasks. The per-task response is authoritative.
      if (prior && !prior.stopped && (activity(prior) || prior.task.status !== "interrupted")) continue;
      const w = prior || tracker.watch(t);
      w.stopped = false;
      w.fromQueue = t.status === "queued";
      w.observed = true;
      if (t.resuming || w.task.status === "interrupted") {
        w.resuming = true;
        w.resumeFrom = w.task.sequence ?? 0;
      }
      tracker.poll(w,true);
      refreshRows ||= t.projectId === state.projectId;
    }
    const old = new Set(inbox.map(e => e.eventId));
    inbox = data.unread.filter(e => matches(e,e) && e.eventId && !read.has(e.eventId));
    if (pinned && !inbox.some(e => e.eventId === pinned.eventId)) pinned = null;
    for (const e of inbox) {
      const w = tracker.get(e);
      if (activity(w)) tracker.poll(w,true);
      if (displayed(e)) markRead(e);
      if (e.projectId === state.projectId && !old.has(e.eventId)) refreshRows = true;
    }
    if (refreshRows) refreshHistory();
    tracker.forgetExcept(t => matches(t,state.currentTask) || inbox.some(e => matches(e,t)));
    marks();
    Onboarding.activity(data,visible(),visibility);
    paint();
  }

  function sync(force = false) {
    if (!initialized) return;
    if (syncing) {
      if (force) again = true;
      return syncing;
    }
    syncing = (async () => {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(),10000);
      try {
        const visibility = Onboarding.visibility(), ticket = revision;
        const res = await Api.getActivity(null,controller.signal);
        if (ticket === revision && res.ok && Array.isArray(res.data?.active) &&
            Array.isArray(res.data?.unread)) reconcile(res.data,visibility);
      } finally {
        clearTimeout(timer);
        nextCheck = Date.now() + (tracker.active().length ? 5000 : 20000);
        syncing = null;
        if (again) { again = false; sync(); }
      }
    })();
    return syncing;
  }

  function refresh() {
    if (!initialized) return;
    lastTick = Date.now();
    for (const w of tracker.active()) tracker.refresh(w,true);
    paint();
    sync(true);
  }

  // 删除后立即收起关联提醒，早于删除发出的活动列表和通知跳转回执一并失效。
  function removed(projectId,ids) {
    ++revision;
    ++opening;
    const matchesRemoved = t => t?.projectId === projectId && (!ids || ids.has(t.taskId));
    inbox = inbox.filter(e => !matchesRemoved(e));
    if (matchesRemoved(pinned)) pinned = null;
    if (matchesRemoved(choice)) choice = null;
    tracker.forgetExcept(t => !matchesRemoved(t));
    marks();
    paint();
    sync(true);
  }

  function tick() {
    const now = Date.now();
    if (visible() && (now - lastTick > 10000 || now < lastTick)) return refresh();
    lastTick = now;
    tracker.tick(now);
    if (visible() && now >= nextCheck) sync();
    if (!visible()) return;
    if (tracker.active().length || tracker.get(state.currentTask)?.autoOpen ||
        (strip?.eventId && !strip.claimed && !claimed.has(strip.eventId))) paint();
    for (const e of inbox) if (displayed(e)) markRead(e);
  }

  function defer(event) {
    if (event.eventId) {
      snoozed.delete(event.eventId);
      pinned = event;
    }
    paint();
    showMessage("warn",deferredNote);
  }

  async function navigate(target, confirmed = false, preserve = false) {
    if (!target || state.submitting && !target.eventId) return;
    Onboarding.leave();
    const ticket = ++opening;
    const from = {task:state.currentTask, page:page(), file:pendingFile, project:state.projectId};
    const moved = () => from.task !== state.currentTask || from.page !== page() ||
      from.file !== pendingFile || from.project !== state.projectId;
    let event = target;
    if (target.eventId) {
      const res = await Api.getActivity(target.eventId);
      if (ticket !== opening) return;
      const e = res.data?.event;
      if (!res.ok || !e || e.eventId !== target.eventId || !matches(e,e) ||
          (target.taskId && (!matches(e,target) || e.resultId !== target.resultId))) {
        sync(true);
        return showMessage("warn","这条提醒暂时无法打开，请从审查历史核对原任务。");
      }
      event = e;
    }
    if (displayed(event)) {
      markRead(event);
      return;
    }
    if (preserve || covered() || moved()) return defer(event);
    if (pendingFile && !confirmed && (page() === "home" || page() === "history" || event.projectId !== state.projectId)) {
      choice = event;
      $("activity-choice-note").textContent = "已选稿件「" + pendingFile.name +
        "」会留在当前项目中。查看「" + (event.originalName || "本次审查") + "」后，可回到原项目继续选稿。";
      showModal("activity-choice");
      return;
    }
    const res = await Api.getProjectHistory(event.projectId);
    if (ticket !== opening) return;
    const item = res.data?.history?.find(t => matches({...t,projectId:t.projectId || event.projectId},event));
    if (!res.ok || !item || (event.eventId &&
        (event.status !== item.status || (isReady(event) && event.resultId !== item.resultId)))) {
      sync(true);
      return showMessage("warn","记录已经更新，请从审查历史查看本轮最新状态。");
    }
    if (covered() || moved()) return defer(event);
    if (state.projectId !== event.projectId) {
      if (!projects.some(p => p.projectId === event.projectId)) {
        return showMessage("warn","原项目暂时不可用，请检查项目目录。");
      }
      switchProject(event.projectId);
    }
    pinned = null;
    await enterTask({...item,projectId:event.projectId});
    if (event.eventId && displayed(event)) markRead(event);
  }

  function open(eventId, preserve = false) {
    if (typeof eventId === "string" && /^notice-[0-9a-f]{32}$/.test(eventId)) {
      return navigate({eventId},false,preserve);
    }
  }

  function stay() {
    choice = null;
    hideModal("activity-choice");
    paint();
  }

  function bind() {
    if (typeof ResizeObserver !== "undefined") {
      const observer = new ResizeObserver(() => {
        const top = $("activity-strip"), extra = $("activity-paired");
        const height = top.offsetHeight + (extra.hidden ? 0 : extra.offsetHeight + 5);
        $("workspace").style.setProperty("--activity-offset",height + "px");
      });
      observer.observe($("activity-strip"));
      observer.observe($("activity-paired"));
    }
    $("progress-tip-dismiss").addEventListener("click",() => preference({guideDismissed:true}));
    $("paired-open").addEventListener("click",() => navigate(paired));
    $("activity-open").addEventListener("click",() => navigate(strip));
    $("activity-later").addEventListener("click",() => {
      if (strip?.eventId) snoozed.add(strip.eventId);
      pinned = null;
      paint();
    });
    $("activity-dismiss").addEventListener("click",() => { if (strip?.eventId) markRead(strip); });
    $("activity-refresh").addEventListener("click",refresh);
    $("progress-refresh").addEventListener("click",refresh);
    $("history-unread").addEventListener("click",() => navigate(inbox.find(e => e.projectId === state.projectId) || inbox[0]));
    $("activity-stay").addEventListener("click",stay);
    $("activity-choice").addEventListener("cancel",event => { event.preventDefault(); stay(); });
    $("activity-switch").addEventListener("click",() => {
      const target = choice;
      stay();
      navigate(target,true);
    });
    $("progress-details").addEventListener("toggle",() => {
      const detailsOpen = $("progress-details").open;
      if (prefs.detailsOpen !== detailsOpen) preference({detailsOpen});
    });
    $("notify-enabled").addEventListener("click",event => preference({notifyOnFinish:event.target.checked},event.isTrusted));
    for (const id of ["notify-settings","progress-notify-settings"]) {
      $(id).addEventListener("click",event => { if (event.isTrusted) post("settings"); });
    }
    $("result-notice-coverage").addEventListener("click",() => {
      if (state.currentTask?.coverage?.fullReview) return ReviewCoverage.open("results");
      const vision = $("results-vision");
      const materials = $("results-materials");
      const limited = !materials.hidden && materials.classList.contains("limited");
      if (limited) materials.open = true;
      if (!vision.hidden) vision.open = true;
      const target = limited ? materials : !$("coverage-note").hidden ?
        $("coverage-note") : !vision.hidden ? vision : $("results-scope");
      target.tabIndex = -1;
      target.focus({preventScroll:true});
      target.scrollIntoView({block:"center"});
    });
    document.addEventListener("visibilitychange",() => { if (visible()) refresh(); });
    for (const name of ["focus","pageshow","online"]) window.addEventListener(name,() => {
      if (visible()) refresh();
    });
  }

  function init() {
    if (initialized) return;
    initialized = true;
    bind();
    post("ready");
    refresh();
    setInterval(tick,1000);
  }

  function attach(t) {
    const w = tracker.watch(t);
    w.task.comparisonId = t.comparisonId;
    w.task.comparisonUnavailable = t.comparisonUnavailable;
    w.autoOpen = false;
    return w.task;
  }

  function observe(task,{start = false,event,modelId} = {}) {
    const w = tracker.get(task);
    if (!w) return;
    if ((start && task.status === "queued" && (!w.observed || w.stopped)) || modelId) {
      w.observed = true;
      if (event?.isTrusted && prefs.notifyOnFinish) post("started");
      return tracker.run(w,modelId);
    }
    if (isActive(task) || task.status === "interrupted") {
      w.observed = true;
      return tracker.refresh(w);
    }
  }

  function loadingResult(task, loading, failed = false) {
    const w = tracker.get(task);
    if (!w) return;
    w.readingResult = loading;
    w.readError = failed;
    w.autoOpen = false;
  }

  return {init, native, busy, open, refresh, removed, marks, paint, attach, observe, presented, loadingResult,
    observing:task => {
      const w = tracker.get(task);
      return Boolean(w?.observed && activity(w));
    },
    pause:task => tracker.pause(tracker.get(task))};
})();
window.PapercheckActivity = PapercheckActivity;
