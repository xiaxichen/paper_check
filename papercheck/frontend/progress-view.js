/* 任务页和顶部提示使用同一份快照。这里仅负责显示，异步操作、计时与偏好由调用方管理。 */
const ProgressView = (() => {
  const phases = ["reading", "local", "ai", "saving"];
  const labels = ["读取文档", "定位原文", "AI 审稿", "生成清单"];
  const units = {pages:"页", checks:"项", batches:"批"};
  const el = id => document.getElementById(id);
  const set = (node, value) => {
    if (node.textContent !== value) node.textContent = value;
  };
  const attr = (node, key, value) => {
    if (node.getAttribute(key) !== String(value)) node.setAttribute(key, String(value));
  };
  const text = (id, value) => set(el(id), value);
  const known = n => Number.isFinite(n) && n >= 0;
  // 旧版任务因筛除候选标成 partial。仅在后端已核对覆盖范围时更新展示，保留原始任务状态。
  function limited(task) {
    if (!["completed","partial"].includes(task?.status)) return false;
    const cov = task.coverage;
    const audit = cov?.fullReview;
    if (audit && (audit.gaps?.length || audit.known === false ||
        audit.items?.some(i => i.status !== "confirmed") ||
        Object.values(audit.groups || {}).some(g => g && g.confirmed !== g.total) ||
        cov.pdfVision?.unreviewedPages?.length)) return true;
    if (cov?.fullReview?.status === "partial" || cov?.restrictedPageCount > 0 || cov?.restrictedPages?.length > 0 ||
        cov?.restrictedUnits?.length > 0 || cov?.materials?.limited?.length > 0 ||
        ["partial","failed","unavailable"].includes(cov?.pdfVision?.status)) return true;
    const summary = task.reviewSummary;
    if (cov?.fullReview?.status === "complete") return task.status === "partial";
    if (summary?.failedBatches > 0 || summary?.skippedBatches > 0) return true;
    if (summary?.legacy && summary.coverageLimited === false) return false;
    return summary?.coverageLimited === true || task.status === "partial";
  }
  const pad = n => String(n).padStart(2, "0");
  function clock(ms) {
    if (!known(ms)) return "";
    const seconds = Math.floor(ms / 1000);
    const hours = Math.floor(seconds / 3600);
    return (hours ? pad(hours) + ":" : "") + pad(Math.floor(seconds / 60) % 60) + ":" + pad(seconds % 60);
  }

  function syncLabel(opt) {
    const age = known(opt.sinceSyncSec) ? Math.floor(opt.sinceSyncSec) : null;
    const last = known(age) ? (age === 0 ? "刚刚同步" : "上次同步于 " +
      (age >= 60 ? Math.floor(age / 60) + " 分钟前" : age + " 秒前")) : "";
    if (opt.fresh === "connecting") return ["正在同步", last].filter(Boolean).join(" · ");
    if (opt.fresh === "lost") return last || "正在自动重连";
    return last || (opt.fresh ? "刚刚同步" : "");
  }

  function describe(task, opt) {
    const p = task.progress || {};
    const cov = task.coverage || {};
    const vision = cov.pdfVision;
    const finished = ["completed", "partial"].includes(task.status);
    const partial = limited(task);
    const failed = task.status === "failed";
    const paused = task.status === "interrupted";
    const interrupted = paused && (p.interruptKind === "unexpected" || (opt.notice && !p.interruptKind));
    const pending = finished && (opt.readyPending || !(task.resultId || opt.notice));
    const active = !finished && !failed && !paused;
    const lost = opt.fresh === "lost" && !finished && !failed;
    const stopping = active && (opt.pausing || p.pauseRequested);
    const status = failed ? cov.failedAt : paused ? task.interruptedAtPhase : task.status;
    const phase = p.phase || ({indexing:"reading",reviewing:"local",aggregating:"saving"})[status] || "queued";
    const index = finished ? (pending ? 3 : 4) : phases.indexOf(phase);
    const timing = p.timingAvailable !== false && !opt.waitingOnly && !!task.progress;
    const stage = opt.stageMs || p.stageMs || {};
    const times = phases.map((key, i) => i > index ? "待开始" :
      (timing && clock(stage[key])) || "未记录");
    const waiting = active && (phase === "queued" || !timing);
    const duration = waiting ? clock(phase === "queued" ? opt.waitingMs ?? p.waitingMs : opt.waitingMs ?? opt.elapsedMs) :
      timing ? clock(opt.elapsedMs ?? p.elapsedMs) : "";
    const elapsed = duration ? (waiting ? "本次等待 " : lost ? "上次记录用时 " :
      active ? "本轮已用 " : "本轮用时 ") + duration : "";

    // 仅接受当前阶段有明确分母的回执。长时间运行或轮询次数均不改变填充比例。
    const unit = units[p.unit];
    const measurable = !finished && !failed && ["reading","local","ai"].includes(phase) &&
      unit && Number.isInteger(p.processed) && Number.isInteger(p.total) &&
      p.total > 0 && p.processed >= 0 && p.processed <= p.total &&
      !(p.unit === "batches" && p.total === 1 && p.processed === 0 && active);
    const count = measurable ? p.processed + " / " + p.total + " " + unit : "";
    const limits = [];
    let predictedLimit = false;
    if (!finished && !failed) {
      if (p.restricted > 0) limits.push("本阶段有 " + p.restricted + " " + (unit || "组") + "受限");
      if (p.skipped > 0) limits.push("已跳过 " + p.skipped + " " + (unit || "组"));
      const transcription = cov.chapterReview?.vision;
      if ((p.step === "semantic" || phase === "saving") &&
          (vision?.status === "partial" || transcription?.restricted > 0 || transcription?.skipped > 0)) {
        limits.push("部分图页待核实");
      }
      const budget = task.modelCallLimit || vision?.limit;
      if (!limits.length && known(budget) && vision?.estimatedCalls > budget && ["pending","running"].includes(vision.status)) {
        limits.push("预计用量超过本轮上限，部分内容可能无法覆盖");
        predictedLimit = true;
      }
    }
    const tag = {queued:"排队中", reading:"读取中", local:"审查中", ai:"审查中", saving:"汇总中"};
    const withImages = vision?.plannedPages?.length > 0 || p.planAdjusted || (task.pdfVision && !vision);
    const step = {
      queued:"等待本机开始", reading:"正在读取文档并定位图表", local:"正在整理原文位置和佐证材料",
      ai:p.step === "vision" ? "AI 正在读取图表" : withImages ? "AI 正在核对正文与图表" : "AI 正在核对正文",
      saving:"正在生成清单"
    };
    let badge = tag[phase] || "审查中", tone = "active", action = step[phase] || "正在审查稿件";
    let sync = syncLabel(opt), note = "", open = "查看进度";
    if (pending) {
      badge = opt.readError ? "需要处理" : "确认中";
      tone = opt.readError ? "wait" : "active";
      action = opt.readError ? "暂未读取到清单" : "正在确认清单";
      note = opt.readError ? "请重新读取本轮清单，稿件无需再次提交。" : "正在读取本轮保存的清单。";
      open = "查看状态";
    } else if (finished) {
      badge = partial ? "部分完成" : "已完成";
      tone = partial ? "wait" : "ok";
      action = partial ? "清单可查看，部分内容待核实" : "审查完成";
      sync = "清单已保存";
      open = "查看清单";
    } else if (failed) {
      badge = "需要处理";
      tone = "error";
      action = "本轮未生成清单";
      sync = "本轮已停止";
      open = "查看原因";
    } else if (lost) {
      badge = "正在重连";
      tone = "wait";
      action = "进度暂未同步";
      note = "已保留上次进度。正在自动重连，暂时无需重新提交稿件。";
    } else if (opt.resuming) {
      badge = "恢复中";
      action = "正在恢复本轮审查";
      sync = "正在同步";
    } else if (paused) {
      tone = "wait";
      badge = interrupted ? "待恢复" : "已暂停";
      action = interrupted ? "上次审查中断，已有进度可恢复" :
        p.interruptKind === "exit" ? "退出前已暂停并保存进度" : "已保存本轮进度";
      sync = "进度已保存";
      open = interrupted ? "查看恢复信息" : "查看进度";
    } else if (stopping) {
      badge = "正在暂停";
      action = "正在保存本轮进度";
      note = "正在暂停，等已发出的检查结束后保存。";
    } else if (opt.fresh === "slow" && known(opt.sinceProgressSec)) {
      const seconds = Math.floor(opt.sinceProgressSec);
      const delay = seconds < 60 ? seconds + " 秒" : clock(seconds * 1000);
      const model = phase === "ai" && p.lastProgressAt && p.inFlight > 0;
      note = "本机连接正常，" + (model ? "AI 审稿" : "") + "已等待 " + delay + "。" +
        (opt.guideDismissed ? "" : "可以最小化窗口继续工作。");
    } else if (phase === "saving") {
      note = "正在定位 AI 引用的原文，保存意见和核查范围。";
    } else if (p.step === "vision") {
      note = "正在识别表头、数值和图内分组，随后核对正文。";
    } else if (p.step === "semantic" && p.planAdjusted) {
      note = "已按读图结果安排本阶段核查。可以最小化窗口，审查会继续。";
    } else if (phase === "reading") {
      note = "文件已交给本机处理，正在识别文档结构和版面。";
    } else if (active) {
      note = "可以最小化窗口继续工作。请保持电脑唤醒和文档自查运行。";
    }
    return {p, index, times, duration, elapsed, count, badge, action, tone, sync, note, open, lost,
      limits:limits.join("，"), predictedLimit, active, finished, partial, pending, stopping};
  }

  function meter(id, fillId, view) {
    const bar = el(id), fill = el(fillId);
    const {count, p} = view;
    const busy = !count && (view.active || (view.pending && view.tone !== "wait"));
    bar.hidden = !(busy || count);
    bar.classList.toggle("busy", busy);
    bar.classList.toggle("stalled", view.lost);
    attr(bar, "aria-label", view.action);
    fill.style.width = count ? (100 * p.processed / p.total) + "%" : "";
    for (const [key, value] of Object.entries({min:0, max:p.total, now:p.processed, text:count})) {
      if (count) attr(bar, "aria-value" + key, value);
      else bar.removeAttribute("aria-value" + key);
    }
  }

  function renderStages(task, view) {
    const cov = task.coverage;
    el("progress-stages").querySelectorAll("li").forEach((item, i) => {
      const current = i === view.index;
      const past = i < view.index;
      const limited = view.partial && (i === 2 && (["partial","failed"].includes(cov?.modelReview?.status) ||
        ["partial","failed","unavailable"].includes(cov?.pdfVision?.status)) ||
        i === 1 && (cov?.restrictedPageCount > 0 || cov?.restrictedPages?.length > 0));
      item.classList.toggle("is-past", past);
      item.classList.toggle("is-limited", limited);
      if (current) attr(item, "aria-current", "step");
      else item.removeAttribute("aria-current");
      set(item.firstElementChild, limited ? "!" : past ? "✓" : String(i + 1));
      set(item.querySelector("small"), view.times[i]);
      attr(item, "aria-label", [labels[i], limited ? "受限" : past ? "已结束" : "", view.times[i]].filter(Boolean).join("，"));
    });
  }

  function renderFacts(task, view) {
    const p = view.p, cov = task.coverage || {};
    const rows = [];
    const budget = task.modelCallLimit ?? cov.modelCallLimit ?? cov.pdfVision?.limit;
    if (p.waitingMs > 0 && view.index >= 0) rows.push(["排队等待", clock(p.waitingMs)]);
    if (p.timingAvailable !== false && view.index >= 2) {
      if (p.stepMs?.vision > 0) rows.push(["图表转录", clock(p.stepMs.vision)]);
      if (p.stepMs?.semantic > 0) rows.push(["正文复核", clock(p.stepMs.semantic)]);
    }
    if (p.reused > 0) rows.push(["已复用", p.reused + " " + (units[p.unit] || "组")]);
    if (view.active && p.inFlight > 0) rows.push(["正在处理", p.inFlight + " 批"]);
    if (view.active && p.retrying > 0) rows.push(["自动补查", "有 " + p.retrying + " 批正在重试"]);
    const summary = task.reviewSummary;
    if (known(summary?.submittedBatches)) rows.push([cov.fullReview ? "核查请求" : "正文送审", "已发起 " + summary.submittedBatches +
      (known(summary.planned) ? " / " + summary.planned : "") + " 批"]);
    if (known(summary?.returnedBatches)) rows.push(["格式有效", summary.returnedBatches + " 批"]);
    if (known(cov.modelReview?.calls)) rows.push(["本轮用量", cov.modelReview.calls + (cov.pdfVision?.enabled ? " 次，含预留和补查" : " 次，含补查")]);
    if (known(cov.modelReview?.usage?.total_tokens)) rows.push(["服务已报告",cov.modelReview.usage.total_tokens.toLocaleString() + " Token"]);
    if (known(budget)) rows.push(["请求上限", budget + " 次，含自动重试"]);
    const facts = el("progress-facts");
    // 旧记录只有原有的图文摘要，仍可从原入口直接展开。
    const vision = el("status-vision"), details = el("progress-details");
    if ((!task.progress || p.timingAvailable === false) && details.contains(vision)) details.after(vision);
    else if (task.progress && p.timingAvailable !== false && !details.contains(vision)) facts.after(vision);
    // 稳定保留节点，计时更新时避免打断用户对详情的选择、复制和阅读。
    rows.forEach(([key, value], i) => {
      let row = facts.children[i];
      if (!row) {
        row = document.createElement("div");
        row.append(document.createElement("dt"), document.createElement("dd"));
        facts.append(row);
      }
      set(row.firstElementChild, key);
      set(row.lastElementChild, value);
    });
    while (facts.childElementCount > rows.length) facts.lastElementChild.remove();
  }

  const announced = new Map();
  function announce(task, view) {
    // 公告只随任务、阶段或需要处理的状态变化。计数、轮询和秒表没有 live 属性。
    const id = [task.projectId, task.taskId, task.documentVersion].join("/");
    const key = [view.badge, view.p.phase, view.p.step].join("/");
    if (announced.get(id) === key) return;
    announced.set(id, key);
    if (announced.size > 8) announced.delete(announced.keys().next().value);
    text("progress-announcement", view.badge + "，" + view.action);
  }

  function render(task, opt = {}) {
    const view = describe(task, opt);
    const panel = el("status-panel");
    panel.dataset.tone = view.tone;
    panel.dataset.format = (task.format || "").toLowerCase();
    const cov = task.coverage;
    const pages = panel.dataset.format === "docx" || cov?.structuralIndex || cov?.locationMethod === "structural"
      ? cov?.fixedPreviewPageCount : (cov?.totalPages || cov?.totalPageCount || cov?.pdfVision?.totalPages);
    const report = task.materials?.main || task.originalName || "未命名稿件";
    text("status-task-name", report);
    attr(el("status-task-name"), "title", report);
    text("progress-meta", [pages ? pages + " 页" : panel.dataset.format.toUpperCase(),
      task.modelIdentity?.model].filter(Boolean).join(" · "));
    text("status-badge", view.badge);
    text("progress-action", view.action);
    text("progress-text", view.count);
    text("progress-elapsed", view.elapsed);
    text("progress-sync", view.sync);
    text("status-detail", view.note);
    el("progress-tip-dismiss").hidden = opt.fresh !== "slow" || !!opt.guideDismissed || !view.active || view.stopping;
    text("progress-limit", view.limits);
    el("progress-limit").hidden = !view.limits;
    el("progress-section").hidden = false;
    el("progress-refresh").hidden = !view.lost;
    el("progress-notify").hidden = !view.active || view.stopping;
    renderStages(task, view);
    meter("progress-bar", "progress-bar-fill", view);
    renderFacts(task, view);
    if (opt.permission || opt.notifyOnFinish != null) notifyText(opt);
    announce(task, view);
  }

  function mini(task, opt = {}) {
    const strip = el("activity-strip");
    strip.hidden = !task;
    if (!task) return;
    const view = describe(task, opt);
    const unread = Boolean(opt.notice) && !view.pending;
    strip.dataset.tone = view.tone;
    text("activity-name", task.materials?.main || task.originalName || "审查任务");
    const limit = view.predictedLimit ? "可能受限" : view.limits ? "覆盖受限" : "";
    text("activity-state", [view.badge, limit, unread ? "未读" : ""].filter(Boolean).join(" · "));
    text("activity-action", view.finished && !view.partial && !view.pending ? "清单可查看" : view.action);
    text("activity-progress", view.count);
    text("activity-time", view.elapsed);
    text("activity-sync", view.lost || opt.fresh === "connecting" ? view.sync : "");
    text("activity-open", view.open);
    el("activity-later").hidden = !unread;
    el("activity-dismiss").hidden = !unread;
    el("activity-refresh").hidden = !view.lost;
    meter("activity-bar", "activity-fill", view);
    announce(task, view);
  }

  function paired(task, opt = {}) {
    const panel = el("activity-paired");
    panel.hidden = !task;
    if (!task) return;
    const summary = describe(task,opt);
    panel.dataset.tone = summary.tone;
    text("paired-name",task.materials?.main || task.originalName || "审查任务");
    text("paired-info",[summary.lost ? summary.action : summary.badge,summary.count,summary.duration]
      .filter(Boolean).join(" · "));
    meter("paired-bar","paired-fill",summary);
    announce(task,summary);
  }

  function notice(task, opt = {}) {
    const banner = el("result-notice");
    banner.hidden = !task || opt.readyPending || !["completed","partial"].includes(task.status);
    if (banner.hidden) return;
    const view = describe(task, {...opt, notice:true});
    banner.dataset.tone = view.tone;
    text("result-notice-title", view.action);
    text("result-notice-time", view.duration ? "用时 " + view.duration : "");
    const timings = labels.flatMap((label, i) => view.times[i].includes(":") ? [label + " " + view.times[i]] : []);
    text("result-notice-stages", timings.join(" · "));
    el("result-notice-coverage").hidden = !view.partial;
    if (opt.notice) announce(task, view);
  }

  function notifyText(opt) {
    const enabled = opt.notifyOnFinish !== false;
    const permission = opt.permission;
    const denied = enabled && permission === "denied";
    text("progress-notify-text", denied ? "已保留应用内提醒" :
      enabled && permission === "unknown" ? "离开文档自查后，审查结束会提醒你" :
      enabled && permission === "granted" ? "审查结束时会通知你" : "结束时在应用内提醒");
    el("progress-notify-settings").hidden = !denied;
  }

  function settings(opt = {}) {
    const count = Math.max(0, Math.floor(opt.unread || 0));
    el("activity-count").hidden = !count;
    text("activity-count", count > 99 ? "99+" : String(count));
    const history = el("btn-history-home");
    history.title = count ? "审查历史，" + count + " 条未读提醒" : "审查历史";
    history.setAttribute("aria-label", history.title);
    const enabled = opt.notifyOnFinish !== false;
    const permission = opt.permission || "web";
    const denied = permission === "denied";
    el("notify-enabled").checked = enabled;
    el("notify-options").hidden = permission === "web";
    el("notify-settings").hidden = !denied;
    el("notify-intro").hidden = !enabled || permission !== "unknown";
    text("notify-explanation", permission === "unavailable" ? "系统通知暂时不可用，已保留应用内提醒。" : denied ? "系统通知权限未开启，已保留应用内提醒。" :
      !enabled ? "审查结束时仅在应用内提醒。" : permission === "unknown" ?
        "首次开始审查时会请求通知权限。离开应用后，也能收到审查结束提醒。" :
        "离开应用后，审查结束时会收到无声提醒。通知只显示审查状态。");
    notifyText(opt);
  }

  return {render, mini, paired, notice, settings, limited};
})();
