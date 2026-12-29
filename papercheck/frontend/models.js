/* 只显示可用于审稿的模型。界面只保留公开标签，密钥不回填。 */
let profile = null;
const windowsWorkbench = window.PapercheckDesktop?.platform === "windows";
const credentialStoreName = windowsWorkbench ? "Windows 当前用户加密存储" : "系统钥匙串";
let settingsSeq = 0;
let settingsBusy = false;
let editingModel = "";
let sourceModel = "";
let returnToRecheck = null;
let savedProfiles = [];
const sessionProfiles = new Map();
const modelOptions = () => [...savedProfiles, ...sessionProfiles.values()];
const findModel = id => modelOptions().find(x => x.modelConfigId === id);
const hasModel = () => Boolean(profile?.configured && state.modelConfigId &&
  profile.modelConfigId === state.modelConfigId && /^session-[\da-f]{32}$/.test(state.modelConfigId));

function modelLabel(item, host = true) {
  if (!item?.model) return "模型未记录";
  const duplicate = modelOptions().some(x => x.modelConfigId !== item.modelConfigId &&
    x.host === item.host && x.model === item.model);
  return [item.model, host ? item.host : "", duplicate ? item.modelConfigId?.slice(-6) : ""]
    .filter(Boolean).join(" · ");
}

function taskModelLabel(task, host = true) {
  const identity = task?.modelIdentity;
  if (!identity?.model) return task?.modelConfigId === "rules-only" || task?.coverage?.modelReview?.status === "disabled"
    ? "本地规则（旧记录）" : "模型未记录";
  return [identity.model, host ? identity.host : ""].filter(Boolean).join(" · ");
}

// The same plan drives the disclosure, request identity and payload. An absent
// capability on an older server always keeps the text-only request shape.
function reviewPlan(source, item) {
  const pdf = (source?.format || extOf(source?.originalName || source?.name)) === "pdf";
  const vision = pdf && item?.imageSupported === true;
  return {modelCallLimit: state.modelCallLimit ?? (vision ? 96 : 24), ...(vision ? {pdfVision:true} : {})};
}

// Queued/interrupted rounds keep the exact scope and budget of their original submission.
function savedPlan(task) {
  return {modelCallLimit: task.modelCallLimit || task.coverage?.modelCallLimit || task.coverage?.pdfVision?.limit || 24,
    pdfVision: task.pdfVision === true};
}

function matchesPlan(task, plan) {
  return (task.pdfVision === true) === Boolean(plan.pdfVision) &&
    (task.modelCallLimit == null || task.modelCallLimit === plan.modelCallLimit);
}

function transferNotice(action, item, plan, materials) {
  const target = (item.remote ? "外部服务 " : "本机服务 ") + (item.host || "");
  const content = materials ? "报告和所选佐证所需的文字、数值片段" +
    (plan.pdfVision ? "及报告必要的整页或局部图片" : "") :
    plan.pdfVision ? "原稿文字和必要的整页或局部图片" : "审查所需文字";
  return action + "，将把" + content + "发送至" + target + "。" +
    (plan.pdfVision ? "关键图表将开启思考。文字与读图共用请求上限，" : "") +
    "每轮最多请求 " + plan.modelCallLimit + " 次（含自动重试），可能产生费用。";
}

function materialNotice(plans) {
  if (!hasModel()) return "材料已在本机预览。请先配置模型，再核对每份报告的佐证和发送范围。";
  const target = (profile.remote ? "外部服务 " : "本机服务 ") + (profile.host || "");
  const hasVision = plans.some(plan => plan.pdfVision);
  const limits = [...new Set(plans.map(plan => plan.modelCallLimit))];
  const allowance = limits.length === 1 ? "每份报告最多请求 " + limits[0] + " 次" :
    "PDF 图文复核每份最多 " + plans.find(p => p.pdfVision).modelCallLimit +
    " 次，其他报告每份最多 " + plans.find(p => !p.pdfVision).modelCallLimit + " 次";
  return "点击开始审查后，" + plans.length + " 份报告将依次审查。每份报告与对应佐证所需的文字、数值片段将发送至" +
    target + "。" + (hasVision ? "PDF 报告还会发送必要的整页或局部图片。" : "") +
    allowance + "（含自动重试），可能产生费用。请确认材料的发送权限。";
}

function renderResumeTarget() {
  const task = state.currentTask;
  const label = $("resume-target");
  label.hidden = task?.status !== "interrupted" || task.modelConfigId === "rules-only";
  if (label.hidden) return;
  const item = task.modelIdentity || (hasModel() && profile);
  label.textContent = item?.host ? transferNotice("恢复后", item, savedPlan(task), task.materials) :
    "请先选用原模型配置，再继续本轮审查。";
}

function renderModelState() {
  const active = hasModel();
  const plan = reviewPlan(pendingFile, active && profile);
  const materials = pendingFile?.materials;
  const plans = materials?.matching ? MaterialReview.plans(materials,active && profile) : [];
  const ready = pendingFile && (!materials || (plans.length > 0 && MaterialReview.canReview(materials)));
  const vision = materials ? plans.some(p => p.pdfVision) : plan.pdfVision;
  $("model-state-text").textContent = active ? modelLabel(profile, false) : "未配置";
  $("model-chip").classList.toggle("ready", active);
  $("model-guide").textContent = active
    ? "本地规则 + AI · " + (vision ? "PDF 图文复核" : profile.host || (profile.remote ? "外部服务" : "本机服务"))
    : "可先选择文件，配置 AI 后再开始审查。";
  $("btn-configure-model").firstChild.textContent = active ? "切换模型" : "配置模型";
  $("btn-configure-model").hidden = Boolean(ready && !active);
  $("btn-start-review").hidden = !ready;
  $("btn-start-review").disabled = state.submitting || MaterialReview.loading() || !MaterialReview.comparisonReady(materials);
  $("btn-start-review").firstChild.textContent = active ?
    (plans.length > 1 ? "开始审查 " + plans.length + " 份" : "开始审查") : "先配置模型";
  renderRetryTarget();
  renderResumeTarget();
  $("pending-note").hidden = !ready;
  $("pending-note").classList.toggle("vision-notice", Boolean(vision));
  const shortcut = materials?.enabled && !materials.catalog && active && ready;
  $("pending-note").textContent = (shortcut ? (materials.single ? "开始审查时将同时提交本稿。" :
    "开始审查时只提交本轮报告和勾选的佐证。") : "") + (materials && ready && !materials.single ? materialNotice(plans) : active
    ? transferNotice("点击开始审查后", profile, plan)
    : (materials?.enabled ? "验证模型后，点击开始审查才会发送稿件内容。" :
      "选中的文件仅暂存在当前窗口。验证模型后，点击开始审查才会发送稿件内容。")) +
      (materials?.comparison && ready && MaterialReview.comparisonReady(materials) ?
        "另在本机互查所选 " + materials.comparison.size + " 份主报告，互查无需调用模型。" : "");
}

// The failed round retains its original model. Never silently retry it with a new destination.
let retryConfirmation = null;
function renderRetryTarget(confirming = false) {
  const task = state.currentTask;
  const active = hasModel();
  const plan = reviewPlan(task, active && profile);
  const changed = active && task?.status === "failed" && task.modelConfigId !== state.modelConfigId;
  retryConfirmation = confirming && changed ?
    {task, id:state.modelConfigId, ...plan} : null;
  const label = $("retry-target");
  label.hidden = !task || task.status !== "failed";
  label.textContent = active
    ? (changed ? "重试将切换配置。" : "") + "重试目标为 " + profile.model + " · 配置 " +
      state.modelConfigId.slice(-6) + "。" + transferNotice("确认重试后", profile, plan, task?.materials) +
      (retryConfirmation ? "请核对发送范围和服务地址。" : "")
    : "请先在模型设置中选用重试所需的模型。";
  label.classList.toggle("target-differs", Boolean(changed));
  $("btn-cancel-retry").hidden = !retryConfirmation;
  $("btn-retry").textContent = !active ? "先配置模型" : retryConfirmation ?
    "确认切换并重试" : changed ? "核对新目标" : "使用 " + profile.model + " 重试原稿";
}

function displaySettingNote(message, level = "error") {
  const el = $("settings-error");
  el.hidden = !message;
  el.className = "message " + level;
  el.textContent = message;
}

function showModal(id) {
  const el = $(id);
  el.hidden = false;
  if (!el.open) el.showModal();
}

function hideModal(id) {
  const el = $(id);
  if (el.open) el.close();
  el.hidden = true;
}

// A user's saved profiles and the current window's temporary profiles are separate.
async function loadSavedModels() {
  const seq = ++settingsSeq;
  const res = await Api.profileList();
  if (seq !== settingsSeq) return null;
  if (!res.ok || !Array.isArray(res.data?.profiles)) return false;
  savedProfiles = res.data.profiles.map(item => ({...item, saved: true}));
  for (const item of savedProfiles) sessionProfiles.delete(item.modelConfigId);
  return true;
}

function setModelForm(item) {
  sourceModel = "";
  $("cfg-title").textContent = "添加模型";
  $("cfg-connection").hidden = false;
  $("cfg-source").hidden = true;
  manualModelField();
  editingModel = item?.modelConfigId || "";
  $("cfg-profile").hidden = Boolean(item);
  $("cfg-saved").hidden = !item;
  $("cfg-key").value = "";
  $("cfg-endpoint").value = "";
  $("cfg-model").value = "";
  $("cfg-remember").checked = false;
  $("saved-title").textContent = item?.model || "";
  $("saved-state").textContent = item ? [item.host, storeNote(item)].filter(Boolean).join(" · ") : "";
  $("btn-save-settings").textContent = item ? "验证并选用" : "验证并使用";
  $("settings-selection").textContent = returnToRecheck ? "添加后可返回原稿选择复审模型。" :
    pendingFile ? "已选「" + pendingFile.name + "」。配置完成后回到审查页确认开始。"
      : "可以添加多个 API，也可以为同一 API 添加不同模型。每轮选用一个模型。";
  displaySettingNote("");
  renderModelList();
}

function manualModelField() {
  $("cfg-model-label").htmlFor = "cfg-model";
  $("cfg-model").hidden = false;
  $("cfg-catalog").hidden = true;
  $("cfg-catalog").replaceChildren();
}

function addWithSameAPI() {
  const item = findModel(editingModel);
  if (!item || settingsBusy) return;
  setModelForm(null);
  sourceModel = item.modelConfigId;
  $("cfg-title").textContent = "添加同一 API 的模型";
  $("cfg-connection").hidden = true;
  $("cfg-source").hidden = false;
  $("cfg-source").textContent = "沿用「" + modelLabel(item) + "」的连接。新模型单独保存和移除。";
  $("cfg-model").focus();
}

async function readModelCatalog() {
  if (settingsBusy || editingModel) return;
  const body = sourceModel ? {modelConfigId:sourceModel} :
    {endpoint:$("cfg-endpoint").value.trim(), apiKey:$("cfg-key").value.trim()};
  if (!sourceModel && !body.endpoint) {
    displaySettingNote("请先填写 API 地址，再读取模型列表。");
    $("cfg-endpoint").focus();
    return;
  }
  busySettings(true);
  displaySettingNote("正在读取服务提供的模型列表…","warn");
  let succeeded = false;
  try {
    const res = await Api.modelCatalog(body);
    const options = res.data?.models;
    if (!res.ok || !Array.isArray(options) || !options.length) {
      manualModelField();
      displaySettingNote(res.error?.message || "未获取模型列表，请手动填写模型名称。");
      return;
    }
    const select = $("cfg-catalog");
    const prompt = new Option("选择模型（" + options.length + " 个）", "");
    prompt.disabled = true;
    select.replaceChildren(prompt, ...options.map((m,i)=>new Option(m, "item-" + i)),
      new Option("手动输入模型名称…", "manual"));
    const pos = options.indexOf($("cfg-model").value.trim());
    select.value = pos < 0 ? "" : "item-" + pos;
    if (pos < 0) $("cfg-model").value = "";
    $("cfg-model-label").htmlFor = "cfg-catalog";
    $("cfg-model").hidden = true;
    select.hidden = false;
    displaySettingNote("");
    succeeded = true;
  } finally {
    busySettings(false);
    if (succeeded) $("cfg-catalog").focus();
  }
}

function storeNote(item) {
  if (item.saved) return item.hasKey ? "已保存 · " + credentialStoreName : "已保存 · 无需密钥";
  return item.hasKey ? "本次运行 · 已设密钥" : "本次运行 · 无需密钥";
}

function actionButton(text, className, action) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = className;
  button.textContent = text;
  button.addEventListener("click", action);
  return button;
}

function renderModelList() {
  const list = $("model-list");
  list.replaceChildren();
  const all = modelOptions();
  if (!all.length) {
    const empty = document.createElement("p");
    empty.className = "empty-models";
    empty.textContent = "还没有添加模型。可配置多个 API，随时切换使用。";
    list.append(empty);
  }
  for (const item of all) {
    const id = item.modelConfigId;
    const active = state.modelConfigId === id;
    const row = document.createElement("div");
    row.className = "model-entry";
    row.classList.toggle("selected", id === editingModel);
    row.dataset[item.saved ? "saved" : "session"] = id;
    const label = actionButton("", "entry-info", () => {
      setModelForm(item);
      $("btn-save-settings").focus({preventScroll:true});
    });
    const title = document.createElement("strong");
    title.textContent = modelLabel(item, false);
    const host = document.createElement("span");
    host.textContent = item.host || (item.remote ? "外部服务" : "本机服务");
    const note = document.createElement("small");
    note.textContent = storeNote(item);
    label.append(title, host, note);
    const buttons = document.createElement("div");
    buttons.className = "entry-actions";
    const use = actionButton(active ? "使用中" : "选用", "use-model plain", () => {
      if (active) { setModelForm(item); return; }
      setModelForm(item);
      saveSettings(null, false);
    });
    use.setAttribute("aria-label", (active ? "正在使用 " : "选用 ") + modelLabel(item));
    use.setAttribute("aria-pressed", String(active));
    const remove = actionButton("移除", "remove-model plain", () => forgetProfile(item, remove));
    remove.setAttribute("aria-label", "移除 " + modelLabel(item));
    buttons.append(use, remove);
    row.append(label, buttons);
    list.append(row);
  }
}

function busySettings(busy) {
  settingsBusy = busy;
  $("settings-dialog").querySelectorAll("input,button,select").forEach(el => el.disabled = busy);
  $("settings-dialog").setAttribute("aria-busy", String(busy));
}

async function openSettings(options = {}) {
  if (settingsBusy || state.submitting || state.export.busy) return;
  renderRetryTarget();
  if (state.export.open) closeExportPanel();
  returnToRecheck = options.recheckTask || null;
  $("cfg-call-limit").value = String(state.modelCallLimit ?? "auto");
  $("review-budget").open = false;
  setModelForm(null);
  showModal("settings-overlay");
  busySettings(true);
  const loaded = await loadSavedModels();
  if (loaded === null || $("settings-overlay").hidden) return;
  busySettings(false);
  const current = findModel(state.modelConfigId) || savedProfiles[0] || modelOptions()[0];
  setModelForm(options.add ? null : current);
  if (!loaded) displaySettingNote("未能读取已保存的配置，请检查本机服务。");
  $(editingModel ? "btn-save-settings" : "cfg-endpoint").focus({preventScroll:true});
  $("settings-overlay").scrollTop = 0;
}

function closeSettings(activated = false) {
  if (settingsBusy) return;
  ++settingsSeq;
  $("cfg-key").value = "";
  $("cfg-endpoint").value = "";
  $("cfg-model").value = "";
  hideModal("settings-overlay");
  const reopen = returnToRecheck;
  returnToRecheck = null;
  if (reopen && state.currentTask === reopen) openRecheck(activated === true ? state.modelConfigId : "");
  else if (pendingFile && activated === true)
    $(!$("btn-start-review").hidden ? "btn-start-review" :
      !$("archive-submission").hidden ? "btn-commit-materials" : "btn-material-match").focus();
}

function selectModel(item) {
  profile = item;
  state.modelConfigId = item?.modelConfigId || null;
  try {
    if (state.modelConfigId) sessionStorage.setItem("papercheck.profile", state.modelConfigId);
    else sessionStorage.removeItem("papercheck.profile");
  } catch {}
  renderModelState();
  if (state.history.open) showHistoryRows();
}

async function forgetProfile(item, button) {
  if (settingsBusy) return;
  const id = item.modelConfigId;
  if (!button.dataset.confirm) {
    $("model-list").querySelectorAll(".remove-model[data-confirm]").forEach(el => {
      delete el.dataset.confirm;
      el.textContent = "移除";
    });
    button.dataset.confirm = "yes";
    button.textContent = "确认移除";
    displaySettingNote("将移除「" + modelLabel(item) + "」" +
      (item.saved && item.hasKey ? "及" + credentialStoreName + "中的对应密钥" : "") + "。历史清单会保留。", "warn");
    return;
  }
  busySettings(true);
  try {
    const res = item.saved ? await Api.forgetProfile(id) : await Api.releaseModel(id);
    if (!res.ok) return displaySettingNote(res.error?.message || "暂时无法移除该配置。");
    sessionProfiles.delete(id);
    savedProfiles = savedProfiles.filter(p => p.modelConfigId !== id);
    if (id === state.modelConfigId) selectModel(null);
    setModelForm(findModel(state.modelConfigId) || modelOptions()[0]);
    renderModelState();
    displaySettingNote("已移除配置，原有审查结果仍可查看。", "ok");
  } finally { busySettings(false); }
}

async function saveSettings(event, testOnly = false) {
  event?.preventDefault();
  if (settingsBusy) return;
  const existing = findModel(editingModel);
  if (editingModel && !existing) return displaySettingNote("所选模型已失效，请重新选择。");
  const details = {model: $("cfg-model").value.trim(), remember: $("cfg-remember").checked};
  const config = existing ? {modelConfigId: editingModel} : sourceModel ?
    {...details,sourceModelConfigId:sourceModel} :
    {...details,endpoint:$("cfg-endpoint").value.trim(), apiKey:$("cfg-key").value.trim()};
  if (!existing && ((!sourceModel && !config.endpoint) || !config.model)) {
    displaySettingNote("请填写 API 地址和模型名称。尚未发送稿件。");
    return;
  }
  busySettings(true);
  displaySettingNote("正在验证服务与模型…", "warn");
  let applied = false;
  try {
    const res = testOnly ? await Api.testModel(config) : await Api.registerModel({...config, verify:true});
    if (!res.ok || !(testOnly ? res.data?.ok : res.data?.configured)) {
      displaySettingNote(res.error?.message || "模型未通过连接验证，请核对服务地址和模型名后重试。");
      return;
    }
    if (testOnly) {
      displaySettingNote("连接验证通过，当前配置未变，尚未发送稿件。" +
        (res.data.note || "本次只测试连接，整稿审查的输出格式将在实际复核时核对。"), "ok");
      return;
    }
    const next = res.data;
    const item = {modelConfigId:next.modelConfigId, model:next.model, host:next.host, remote:next.remote,
                  imageSupported:next.imageSupported === true,
                  saved:existing?.saved ?? config.remember,
                  hasKey:existing?.hasKey ?? findModel(sourceModel)?.hasKey ?? Boolean(config.apiKey)};
    if (item.saved) {
      savedProfiles = savedProfiles.filter(p => p.modelConfigId !== item.modelConfigId);
      savedProfiles.push(item);
    } else sessionProfiles.set(item.modelConfigId, item);
    const limit = $("cfg-call-limit").value;
    state.modelCallLimit = limit === "auto" ? null : Number(limit);
    try {
      if (state.modelCallLimit) sessionStorage.setItem("papercheck.modelCallLimit", limit);
      else sessionStorage.removeItem("papercheck.modelCallLimit");
    } catch {}
    selectModel(next);
    applied = true;
    if (!returnToRecheck) showMessage("ok", pendingFile ? "模型已验证，请确认文件后开始审查。" : "已选用 " + next.model + "。");
  } finally {
    busySettings(false);
    if (applied) closeSettings(true);
  }
}

// A fresh, explicit review of an existing snapshot. Reading a round never uses this path.
let recheckAnchor = null;
let verifiedRecheck = null;
function updateRecheckNotice() {
  const item = findModel($("recheck-model").value);
  const plan = reviewPlan(recheckAnchor, item);
  $("recheck-error").hidden = true;
  $("recheck-error").className = "message error";
  $("btn-recheck-confirm").disabled = !item;
  $("recheck-note").classList.toggle("vision-notice", Boolean(plan.pdfVision));
  $("recheck-note").textContent = item
    ? transferNotice("点击开始复审后", item, plan, recheckAnchor?.materials) + "确认后选用该模型，连接验证可能另行计费。本轮另存，原清单保留。"
    : "请先添加可用的模型，历史清单仍可离线查看。";
}

async function openRecheck(selected = "") {
  const task = state.currentTask;
  if (!task?.resultId || !state.resultHeader || state.submitting || state.export.busy) return;
  if (state.evidence.open) closeEvidence();
  if (state.export.open) closeExportPanel();
  clearMessage();
  recheckAnchor = task;
  const selector = $("recheck-model");
  selector.replaceChildren(new Option("正在读取可用模型…", ""));
  $("recheck-file").textContent = task.materials?.main || task.originalName;
  $("recheck-current").textContent = "当前记录 · " + taskModelLabel(task);
  $("btn-recheck-confirm").disabled = true;
  $("btn-recheck-add").disabled = true;
  $("recheck-error").hidden = true;
  $("recheck-note").textContent = "";
  showModal("recheck-overlay");
  const ok = await loadSavedModels();
  if (ok === null || recheckAnchor !== task || !$("recheck-overlay").open) return;
  $("btn-recheck-add").disabled = false;
  const options = modelOptions();
  selector.replaceChildren();
  for (const item of options) {
    const suffix = item.modelConfigId === task.modelConfigId ? "（此轮配置）" : "";
    selector.add(new Option(modelLabel(item) + suffix, item.modelConfigId));
  }
  const initial = findModel(selected) || options.find(item =>
    item.modelConfigId === state.modelConfigId && item.modelConfigId !== task.modelConfigId) ||
    options.find(item => item.modelConfigId !== task.modelConfigId) || options[0];
  if (initial) selector.value = initial.modelConfigId;
  else selector.add(new Option("尚未配置", ""));
  selector.disabled = !initial;
  updateRecheckNotice();
  if (!ok) {
    $("recheck-error").hidden = false;
    $("recheck-error").textContent = "已保存的模型暂时无法读取，请检查本机服务。";
  }
}

function closeRecheck() {
  if (state.submitting) return;
  ++settingsSeq;
  recheckAnchor = null;
  verifiedRecheck = null;
  hideModal("recheck-overlay");
}

async function confirmRecheck(event) {
  const task = recheckAnchor;
  const selected = findModel($("recheck-model").value);
  if (!selected || !task || state.submitting || task !== state.currentTask ||
      state.currentResultId !== task.resultId || task.projectId !== state.projectId) return;
  const id = selected.modelConfigId;
  const plan = reviewPlan(task, selected);
  const message = $("recheck-error");
  const controls = $("recheck-overlay").querySelectorAll("select,button");
  controls.forEach(el => el.disabled = true);
  state.submitting = true;
  message.hidden = true;
  $("btn-recheck-confirm").textContent = "正在准备…";
  let created;
  let verified = hasModel() && id === state.modelConfigId ? profile : verifiedRecheck;
  try {
    // Probe a new destination only after the user confirms this specific target.
    if (verified?.modelConfigId !== id) {
      const test = await Api.registerModel({modelConfigId:id, verify:true});
      if (!test.ok || !test.data?.configured || test.data.modelConfigId !== id) {
        throw new Error(test.error?.message || "所选服务或模型发生变化，请重新配置。");
      }
      verified = test.data;
    }
    if (task !== state.currentTask || recheckAnchor !== task) return;
    if (verified.model !== selected.model || verified.host !== selected.host) {
      throw new Error("所选服务或模型发生变化，请重新配置。");
    }
    // Saved profiles from older versions can acquire image support on activation.
    // Let the user review the new disclosure before any manuscript data is sent.
    if (plan.pdfVision !== reviewPlan(task, verified).pdfVision) {
      verifiedRecheck = verified;
      selected.imageSupported = verified.imageSupported === true;
      updateRecheckNotice();
      message.hidden = false;
      message.className = "message warn";
      message.textContent = "验证后发送范围已更新。请核对上方说明，再点击开始复审。尚未发送稿件。";
      return;
    }
    if (task.recheckModel !== id || task.recheckLimit !== plan.modelCallLimit || task.recheckVision !== plan.pdfVision) {
      task.recheckRequest = "recheck-" + crypto.randomUUID();
      task.recheckLimit = plan.modelCallLimit;
      task.recheckVision = plan.pdfVision;
      task.recheckModel = id;
    }
    const res = await Api.recheckReview({
      projectId:task.projectId, taskId:task.taskId, resultId:task.resultId,
      documentVersion:task.documentVersion, modelConfigId:id,
      ...plan, requestId:task.recheckRequest
    });
    if (task !== state.currentTask || recheckAnchor !== task) return;
    if (!res.ok || !res.data || res.data.projectId !== task.projectId || !matchesPlan(res.data, plan) ||
        res.data.taskId === task.taskId || res.data.modelConfigId !== id || !sameMaterials(task,res.data)) {
      throw new Error(res.error?.message || "复审任务与所选原稿、模型或发送范围不匹配，请查看历史。");
    }
    created = res.data;
  } catch (e) {
    message.hidden = false;
    message.className = "message error";
    message.textContent = e.message || "复审暂未启动，请检查配置。";
  } finally {
    state.submitting = false;
    controls.forEach(el => el.disabled = false);
    $("btn-recheck-confirm").textContent = "开始复审";
  }
  if (!created) return;
  selectModel(verified);
  closeRecheck();
  await enterTask(created, {start:true,event});
}

function bindModelEvents() {
  if (windowsWorkbench) {
    $("cfg-remember").parentElement.lastChild.textContent = "记住此模型，密钥由当前 Windows 账户加密保存";
    document.documentElement.dataset.platform = "windows";
  }
  $("btn-open-settings").addEventListener("click", () => openSettings());
  $("btn-configure-model").addEventListener("click", () => openSettings());
  $("btn-close-settings").addEventListener("click", () => closeSettings());
  $("settings-overlay").addEventListener("cancel", event => { event.preventDefault(); closeSettings(); });
  $("settings-form").addEventListener("submit", event => saveSettings(event));
  $("btn-test-settings").addEventListener("click", event => saveSettings(event, true));
  $("btn-new-model").addEventListener("click", () => {
    setModelForm(null);
    $("cfg-endpoint").focus();
  });
  $("btn-same-api").addEventListener("click", addWithSameAPI);
  $("btn-model-catalog").addEventListener("click", readModelCatalog);
  $("cfg-catalog").addEventListener("change", event => {
    const select = event.target;
    if (select.value === "manual") {
      manualModelField();
      $("cfg-model").focus();
    } else $("cfg-model").value = select.selectedOptions[0].text;
    displaySettingNote("");
  });
  for (const id of ["cfg-endpoint","cfg-key","cfg-model"]) {
    $(id).addEventListener("input", () => {
      if (id !== "cfg-model") manualModelField();
      if (id === "cfg-endpoint") $("cfg-key").value = "";
      displaySettingNote("");
    });
  }
  $("btn-recheck").addEventListener("click", () => openRecheck());
  $("recheck-model").addEventListener("change", updateRecheckNotice);
  $("btn-recheck-cancel").addEventListener("click", closeRecheck);
  $("btn-recheck-close").addEventListener("click", closeRecheck);
  $("recheck-overlay").addEventListener("cancel", event => { event.preventDefault(); closeRecheck(); });
  $("btn-recheck-confirm").addEventListener("click", confirmRecheck);
  $("btn-recheck-add").addEventListener("click", () => {
    const task = recheckAnchor;
    closeRecheck();
    openSettings({recheckTask:task, add:true});
  });
}
