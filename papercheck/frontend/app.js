/* 本机工作台。结果和证据只取自本次任务，浏览器不存储报告或 API 密钥。 */
/* ---- 错误码 -> 中文提示与下一步（R01/R18 明确错误状态） ---- */
const ERROR_HINTS = {
  directory_input:       { level: "error", text: "文件夹读取失败，请检查访问权限，或点「选择文件夹」重新导入。" },
  not_found:             { level: "error", text: "文件不存在或已被移动。请确认稿件仍在原位置后重新选择。", action: "重新选稿" },
  unsupported_format:    { level: "error", text: "请选 PDF 或 DOCX 报告，可同时选择 XLSX 佐证，或导入 ZIP、文件夹。" },
  corrupt_file:          { level: "error", text: "文件疑似损坏、加密或伪装格式，无法作为稿件。请检查文件后重试。", action: "重新选稿" },
  too_large:             { level: "error", text: "文件超过资源上限（200 MiB）。请精简稿件或拆分后重试。", action: "重新选稿" },
  project_not_found:     { level: "error", text: "项目不存在。请重新选定本机项目目录。", action: "选定项目" },
  project_exists:        { level: "warn",  text: "项目已存在。请在项目列表中切换或直接使用该项目。", action: "切换项目" },
  request_conflict:      { level: "warn",  text: "该请求号已绑定另一份稿件。提交修订稿或新稿件时会自动使用新请求号。", action: "自动新建请求" },
  invalid_request:       { level: "error", text: "请求内容无效。请检查稿件与项目后重试。", action: "重新选稿" },
  invalid_json:          { level: "error", text: "请求格式错误。请刷新页面后重试。", action: "刷新页面" },
  io_error:              { level: "error", text: "读取文件时发生错误（文件可能被占用或复制期间变化）。请稍后重试。", action: "重新选稿" },
  internal_error:        { level: "error", text: "本机服务内部错误。请查看服务日志后重试。", action: "重试" },
  connection_failed:     { level: "error", text: "无法连接本机服务。请先启动后端服务，再打开本页面。", action: "启动服务" },
};

/* ---- 失败原因分类（契约 §2 + 状态样本-期望说明） ---- */
const FAILURE_REASONS = {
  indexing:    "全篇无法辨认（索引阶段全部页面不可读）",
  reviewing:   "审查请求持续失败（所有检查请求未能返回有效结果）",
  aggregating: "结果未保存（汇总阶段结果落盘失败）",
};


/* ---- 应用状态 ---- */
const DEFAULT_TIER = "strict";
const state = {
  projectId: null,
  projectName: "",
  submitting: false,
  currentTask: null,
  modelConfigId: null,
  modelCallLimit: null,  // null keeps the per-document default until the user sets a limit.
  // FE04 结果
  currentTier: DEFAULT_TIER,
  currentResultId: null,
  allFindings: [],          // 当前档位完整清单（服务端口径，保持原顺序与原编号）
  tierFindings: [],         // 临时筛选后的可见行
  allTierFindings: { relaxed: null, standard: null, strict: null }, // 三档缓存（切档复用，调用增量零）
  resultHeader: null,       // 最近一次查询返回的表头（checkedScope/restrictedNote/计数）
  filters: { severity: null, category: null, skill: null },
  // FE05 证据回看
  evidence: {
    open: false,
    finding: null,          // 当前回看的问题（固定对象）
    view: null,             // "source" | "related"
    relatedIndex: 0,        // view="related" 时的对照序号
    focusLocationId: null,  // 从证据位置双向跳转到的目标位置
    scrollRestore: null,    // 打开回看前的清单滚动位置（关闭时恢复）
    data: null,             // 最近一次回看数据（自测与展示共用）
  },
  // FE09 历史（FE05 版本往返共用）
  history: { open: false },
  // FE06 导出
  export: {
    open: false,
    format: null,            // "xlsx" | "docx"
    ids: null,               // 发起时锁定的四个标识与档位 {projectId, documentVersion, taskId, resultId, tier}
    savePath: "",
    busy: false,
    controller: null,        // AbortController（取消导出请求）
    lastSuccess: null,       // 最近一次成功回执（路径与条数）
    lastFailure: null,       // 最近一次失败原因（重试只重试保存）
  },
};

const $ = (id) => document.getElementById(id);

/* ---- 顶栏与项目 ---- */
/* 工作区的视图切换只触发本地读取。 */
let projects = [];
let pendingFile = null;
let pendingRequest = null;
// Keep draft File objects in this window only. A project switch never sends a staged draft.
const drafts = new Map();
function parkDraft() {
  if (pendingFile) drafts.set(state.projectId,{file:pendingFile, request:pendingRequest});
  stageFile(null, true);
}
function restoreDraft() {
  const draft = drafts.get(state.projectId);
  if (!draft) return;
  drafts.delete(state.projectId);
  stageFile(draft.file);
  pendingRequest = draft.request;
  MaterialReview.directoryChanged();
}
let toastTimer = 0;
const STATUS_LABELS = {
  queued:"排队中", indexing:"正在解析", reviewing:"正在审查", aggregating:"正在汇总",
  interrupted:"已暂停", completed:"已完成", partial:"部分完成", failed:"失败"
};

function historyStatus(item) {
  if (item.status === "interrupted" && item.progress?.interruptKind === "unexpected") return "待恢复";
  if (ReviewTracker.isReady(item)) return ProgressView.limited(item) ? "部分完成" : "已完成";
  return STATUS_LABELS[item.status] || "等待处理";
}

function setPage(page) {
  if (document.body.dataset.page !== page) closeReviewDialogs();
  if (page !== "home") MaterialReview.cancelImport();
  if (document.body.dataset.page !== page) Onboarding.leave();
  if (retryConfirmation) renderRetryTarget();
  document.body.dataset.page = page;
  for (const [name, id] of Object.entries({home:"dropzone", history:"history-panel",
    status:"status-panel", results:"results-panel"})) $(id).hidden = name !== page;
  state.history.open = page === "history";
  if (!state.history.open) Trash.endSelection();
  for (const [id, key] of [["btn-home","home"],["btn-history-home","history"]]) {
    if (key === page) $(id).setAttribute("aria-current", "page");
    else $(id).removeAttribute("aria-current");
  }
  $("workspace").scrollTop = 0;
  document.querySelectorAll(".recent-item").forEach(item =>
    item.classList.toggle("current", item.dataset.task === state.currentTask?.taskId && page !== "history"));
  PapercheckActivity.paint();
}

function toggleSidebar() {
  const compact = document.body.classList.toggle("compact");
  const button = $("btn-collapse");
  button.title = compact ? "展开侧栏" : "收起侧栏";
  button.setAttribute("aria-label", button.title);
  button.setAttribute("aria-expanded", String(!compact));
  try { sessionStorage.setItem("papercheck.compact", compact ? "1" : "0"); } catch {}
}

async function refreshServiceState() {
  const res = await Api.health();
  $("service-state").textContent = res.ok ? "本机服务已连接" : "本机服务未连接";
  $("service-row").title = $("service-state").textContent;
  $("service-version").textContent = res.ok ? "v" + res.data.version : "";
  $("service-dot").className = "dot " + (res.ok ? "ok" : "err");
  return res.ok;
}


// 工作目录属于项目。use 只同步原生面板的默认目录，导入动作始终由用户触发。
const ProjectDirectory = (() => {
  const bridge = window.webkit?.messageHandlers?.papercheckWorkspace;
  const selected = () => projects.find(p => p.projectId === state.projectId);
  const enabled = () => Boolean(bridge && !windowsWorkbench && selected()?.directory && selected().archiveEnabled === true);
  const unavailable = () => Boolean(bridge && !windowsWorkbench && selected()?.directory && selected()?.archiveUnavailable);
  const directory = () => selected()?.directory || "";
  const count = () => enabled() ? selected().materialCount || 0 : 0;
  const busy = () => saving.has(state.projectId);
  let revision = 0, pickSeq = 0, formSeq = 0;
  const saving = new Set();

  function catalog(data) {
    const project = selected();
    if (enabled() && data && Number.isSafeInteger(data.materialCount) &&
        Number.isSafeInteger(data.revision) && data.revision >= (project.revision || 0)) {
      project.materialCount = data.materialCount;
      project.revision = data.revision;
    }
    $("archive-policy").hidden = !enabled();
    $("home-intro").hidden = enabled();
    $("import-heading").textContent = count() ? "已提交 " + count() + " 份材料，可继续补交" : "拖入文件、ZIP 或文件夹";
    const button = $("btn-current-materials");
    button.hidden = !enabled();
    $("btn-view-materials").hidden = !count();
    $("btn-view-materials").disabled = button.disabled = !count() || $("btn-import-directory").disabled;
    button.textContent = "已提交材料 · " + count() + " 份";
  }

  async function use(project) {
    const ticket = ++revision;
    const directory = project?.directory || "";
    $("project-hint").textContent = $("project-hint").title = directory;
    $("project-select").title = [project?.name,directory].filter(Boolean).join(" · ");
    $("project-directory").hidden = !bridge && !directory;
    $("btn-pick-directory").hidden = Boolean(directory);
    $("directory-bound").hidden = !directory;
    $("btn-change-directory").hidden = $("btn-open-directory").hidden = !bridge;
    $("btn-import-directory").disabled = $("btn-open-directory").disabled = true;
    $("directory-status").hidden = true;
    $("project-directory").inert = saving.has(state.projectId);
    catalog();
    if (!bridge) {
      $("btn-import-directory").disabled = !directory;
      return;
    }
    let available = false;
    try { available = (await bridge.postMessage({action:"use",directory}))?.available === true; }
    catch { /* 原目录失效时保留更换与解除入口 */ }
    if (ticket !== revision || !directory) return;
    available = available && !unavailable();
    $("btn-import-directory").disabled = $("btn-open-directory").disabled = !available;
    catalog();
    $("directory-status").hidden = available;
    $("directory-status").textContent = available ? "" : "目录暂不可用，请重新选择。";
  }

  async function save(directory, id = state.projectId) {
    if (!id || id !== state.projectId || saving.has(id) || state.submitting || state.export.busy) return;
    saving.add(id);
    $("project-directory").inert = true;
    $("dropzone").inert = true;
    try {
      const response = await Api.setDirectory(id,directory);
      if (!response.ok || response.data?.projectId !== id || Boolean(directory) !== Boolean(response.data.directory))
        throw new Error(response.error?.message || "工作目录设置失败，请重新选择。");
      const project = projects.find(p => p.projectId === id);
      if (project) Object.assign(project,{archiveEnabled:false,archiveUnavailable:false,materialCount:0,revision:0},response.data);
      if (id !== state.projectId) return;
      use(project);
      MaterialReview.directoryChanged();
      Archive.directoryChanged();
      showMessage("ok",enabled() ? "已设置工作目录。提交材料后可随时补交，审查结果将按轮保存。" :
        directory ? "已设置工作目录。点击「从工作目录导入」可预览材料。" : "已解除工作目录关联，原文件保留。");
    } catch (error) {
      if (id === state.projectId) showMessage("error",error.message);
    } finally {
      saving.delete(id);
      if (id === state.projectId) $("project-directory").inert = $("dropzone").inert = false;
    }
  }

  async function reveal(task,path) {
    if (!enabled() || task.projectId !== state.projectId || task.archive?.available === false ||
        busy() || $("btn-open-directory").disabled || !Archive.resultPath(path)) return;
    const ticket = revision;
    try {
      if ((await bridge.postMessage({action:"reveal",path}))?.opened !== true) throw new Error();
    } catch {
      if (ticket === revision) showMessage("warn","暂时找不到这份文件，请检查工作目录或重新导出。");
    }
  }

  async function pick(form = false) {
    if (!bridge || state.submitting) return;
    const ticket = ++pickSeq, view = revision, draft = formSeq;
    const stale = () => ticket !== pickSeq || view !== revision || state.submitting ||
      (form && (!$("new-project-dialog").open || draft !== formSeq));
    try {
      const result = await bridge.postMessage({action:"pick"});
      if (stale() || result?.cancelled) return;
      if (!result?.directory) throw new Error("未取得目录，请重新选择。");
      if (form) {
        $("new-project-directory").value = result.directory;
        $("new-directory-error").hidden = true;
        return;
      }
      const projectId = state.projectId || await newProject("我的报告");
      if (ticket === pickSeq) await save(result.directory,projectId);
    } catch (error) {
      if (stale()) return;
      if (!form) return showMessage("error",error.message || "无法打开文件夹选择面板。");
      $("new-directory-error").hidden = false;
      $("new-directory-error").textContent = "读取文件夹失败，请重新选择。";
    }
  }

  function bind() {
    $("btn-new-directory").hidden = !bridge;
    if (!bridge) $("btn-choose-folder").title = "临时导入文件夹及其子目录。在 Mac 客户端可为项目设置工作目录。";
    $("btn-new-directory").onclick = () => pick(true);
    $("new-project-dialog").addEventListener("close",() => { ++formSeq; });
    $("btn-pick-directory").onclick = $("btn-change-directory").onclick = () => pick();
    $("btn-clear-directory").onclick = () => save("");
    $("btn-open-directory").onclick = async () => {
      const ticket = revision;
      try {
        const result = await bridge.postMessage({action:"open"});
        if (result?.available === false || result?.opened === false) throw new Error();
      } catch {
        if (ticket === revision) {
          showMessage("error","工作目录暂时无法打开，请检查权限或重新选择。");
          use(selected());
        }
      }
    };
    $("btn-import-directory").onclick = () => {
      const directory = selected()?.directory;
      if (!directory || state.submitting || state.export.busy || saving.has(state.projectId)) return;
      if (document.body.dataset.page !== "home") cancelAndReturn();
      MaterialReview.directory(directory);
    };
    $("btn-view-materials").onclick = $("btn-current-materials").onclick = event => {
      event.stopPropagation();
      if (!count() || state.submitting || state.export.busy || busy()) return;
      if (document.body.dataset.page !== "home") cancelAndReturn();
      MaterialReview.catalog();
    };
  }
  return {bind,use,save,enabled,unavailable,busy,directory,count,catalog,reveal};
})();

function selectProject(projectId) {
  if (projectId !== state.projectId) closeReviewDialogs();
  state.projectId = projectId;
  const project = projects.find(p => p.projectId === projectId);
  state.projectName = project?.name || "";
  ProjectDirectory.use(project);
  $("dropzone").inert = ProjectDirectory.busy();
  $("project-select").value = projectId || "";
  Trash.endSelection();
  $("history-list").replaceChildren();
  historyRows = [];
  RoundDiff.index(historyRows);
  renderRecent();
  refreshHistory();
}

let projectListVersion = 0, trashedProjectCount = 0;
function drawProjectOptions() {
  const selector = $("project-select");
  selector.replaceChildren();
  for (const p of projects) selector.add(new Option(p.name || p.projectId, p.projectId));
  if (!projects.length) selector.add(new Option("暂无项目", ""));
  if (projects.some(p => p.projectId === state.projectId)) selector.value = state.projectId;
  $("btn-project-more").hidden = !projects.length;
  $("btn-restore-project").hidden = Boolean(projects.length || !trashedProjectCount);
}

async function refreshProjectOptions(created) {
  const version = ++projectListVersion;
  const res = await Api.listProjects();
  if (version !== projectListVersion) return;
  if (!res.ok && !created) return showMessage("error", res.error.message);
  if (res.ok) {
    projects = res.data.projects || [];
    trashedProjectCount = res.data.trashedProjectCount || 0;
  }
  if (created && !projects.some(p => p.projectId === created.projectId)) projects.push(created);
  drawProjectOptions();
  const keep = projects.some(p => p.projectId === state.projectId);
  selectProject(keep ? state.projectId : (projects[0]?.projectId || null));
}

function switchProject(projectId) {
  if (state.submitting || projectId === state.projectId || Trash.busy()) {
    $("project-select").value = state.projectId || "";
    return;
  }
  Trash.close();
  parkDraft();
  cancelAndReturn();
  selectProject(projectId);
  restoreDraft();
}

async function newProject(name, directory = "") {
  const response = await Api.createProject({ name, directory });
  if (!response.ok || !response.data?.projectId) throw new Error(response.error?.message || "本机项目创建失败。");
  if (!state.submitting && state.projectId) parkDraft();
  state.projectId = response.data.projectId;
  await refreshProjectOptions(response.data);
  return response.data.projectId;
}

async function selectProjectDir() {
  $("new-project-form").reset();
  $("new-directory-error").hidden = true;
  $("new-project-dialog").showModal();
}

async function createProject(event) {
  event.preventDefault();
  const name = $("new-project-name").value.trim();
  const submit = $("new-project-form").querySelector("button[type=submit]");
  if (!name || submit.disabled) return;
  submit.disabled = true;
  try {
    const directory = $("new-project-directory").value.trim();
    const id = await newProject(name,windowsWorkbench ? directory : "");
    $("new-project-dialog").close();
    cancelAndReturn();
    showMessage("ok", "已创建项目「" + name + "」。");
    if (directory && !windowsWorkbench) await ProjectDirectory.save(directory,id);
  } catch (e) {
    $("new-project-dialog").close();
    showMessage("error", e.message);
  } finally { submit.disabled = false; }
}

/* ---- 消息条 ---- */
function showMessage(levelOrHint, maybeText) {
  let level, msg;
  if (typeof levelOrHint === "object" && levelOrHint !== null) {
    level = levelOrHint.level || "warn";
    msg = levelOrHint.text || levelOrHint.message || "操作未成功。";
    if (levelOrHint.action) msg += `（下一步：${levelOrHint.action}）`;
  } else {
    level = levelOrHint;
    msg = maybeText;
  }
  const el = $("message");
  el.className = "message " + level;
  el.textContent = msg;
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(clearMessage, level === "ok" ? 4500 : 10000);
}
function clearMessage() { clearTimeout(toastTimer); $("message").hidden = true; }

function extOf(name) {
  return /\.([A-Za-z0-9]+)$/.exec(name || "")?.[1].toLowerCase() || "";
}

// 归档回执只展示工作目录内的相对位置。Finder 只接收本轮回执列出的结果文件。
const Archive = (() => {
  const retrying = new Set();
  const key = task => JSON.stringify([task.projectId,task.taskId,task.resultId]);
  const same = (a,b) => ReviewTracker.matches(a,b) && a.resultId === b.resultId;
  const labels = {copied:"已归档",reused:"复用",versioned:"新版",existing:"原位置"};
  const relative = path => typeof path === "string" && !/[\\:\u0000-\u001f\u007f]/.test(path) &&
    path.split("/").every(part => part && !part.startsWith("."));
  const resultPath = path => relative(path) && path.startsWith("审查结果/") &&
    ["docx","xlsx"].includes(extOf(path));
  const message = text => typeof text === "string" && text && !/[\/\\]/.test(text) ?
    text : "请检查工作目录的写入权限和剩余空间。";

  function materialLines(files) {
    return (files || []).filter(file => relative(file.archivedPath)).map(file =>
      [file.retainedLatest ? "历史版" : labels[file.disposition],file.archivedPath].filter(Boolean).join(" · "));
  }

  function receipt(m) {
    const details = $("archive-paths");
    $("archive-receipt").hidden = !m?.catalog || Boolean(m.expired);
    details.open = false;
    const summary = details.querySelector("summary");
    const paths = details.querySelector("div");
    const note = $("archive-history-note");
    note.hidden = true;
    summary.textContent = paths.textContent = note.textContent = "";
    if ($("archive-receipt").hidden) return;
    const files = m.archive?.files?.length ? m.archive.files : m.files;
    const retained = files.filter(f => f.retainedLatest).length;
    if (retained) {
      note.hidden = false;
      note.textContent = "本批有 " + retained + " 份历史材料已归档，当前仍使用较新的版本。";
    }
    const counts = ["copied","reused","versioned"].map(kind => {
      const n = m.archive?.[kind];
      return n > 0 ? labels[kind] + " " + n + " 份" : "";
    }).filter(Boolean);
    summary.textContent = counts.length ? "本批" + [...counts,"查看本批位置"].join(" · ") : "查看归档位置";
    paths.textContent = materialLines(files).join("\n");
    details.hidden = !paths.textContent;
  }

  function render(panel,task) {
    const archive = task?.archive;
    const results = archive?.results;
    const files = materialLines(archive?.materials?.files);
    const paths = (results?.paths || []).filter(resultPath);
    const saved = results?.status === "saved";
    const failed = results?.status === "failed";
    const available = ProjectDirectory.enabled() && !ProjectDirectory.unavailable() &&
      task?.projectId === state.projectId && archive?.available !== false;
    const expanded = panel.querySelector("details")?.open;
    panel.replaceChildren();
    panel.hidden = !files.length && !results;
    if (panel.hidden) return;
    const history = panel.classList.contains("hist-archive");
    const title = saved ? (archive.available === false ? "严格档 Word 和 Excel 已保存到原工作目录" :
      history ? "严格档 Word、Excel 已归档" : "严格档 Word 和 Excel 已保存到「审查结果」") :
      failed ? "结果归档失败 · " + message(results.message) :
      results && task.resultId ? "正在保存本轮严格档 Word 和 Excel…" :
      results && task.status !== "failed" ? "审查完成后自动保存严格档 Word 和 Excel" : "本轮材料已归档";
    panel.classList.toggle("archive-failed",failed);
    if (paths.length || files.length) {
      const details = document.createElement("details");
      const summary = document.createElement("summary");
      summary.textContent = title;
      const entries = document.createElement("div");
      entries.tabIndex = 0;
      entries.textContent = [...paths,...files].join("\n");
      details.append(summary,entries);
      details.open = Boolean(expanded);
      panel.append(details);
    } else {
      const line = document.createElement("span");
      line.textContent = title;
      panel.append(line);
    }
    if (saved && paths.length && available) {
      const path = paths.find(p => extOf(p) === "docx") || paths[0];
      const reveal = actionButton("在 Finder 显示","plain",() => ProjectDirectory.reveal(task,path));
      reveal.title = "显示 " + path;
      panel.append(reveal);
    } else if (failed && task.resultId) {
      const busy = retrying.has(key(task));
      const button = actionButton(busy ? "正在归档…" : "重试归档","plain",() => retry(task));
      button.disabled = busy;
      button.title = "仅重新保存本轮严格档文件，无需重新审查。";
      panel.append(button);
    }
  }

  function paint() {
    if (state.history.open) showHistoryRows();
    if (state.currentTask) {
      render($("results-archive"),state.currentTask);
      render($("status-archive"),state.currentTask);
    }
  }

  async function retry(task) {
    const id = key(task);
    if (retrying.has(id) || task.projectId !== state.projectId || state.submitting ||
        state.export.busy || ProjectDirectory.busy()) return;
    const directory = ProjectDirectory.directory();
    clearMessage();
    retrying.add(id);
    paint();
    const response = await Api.retryArchive(task);
    retrying.delete(id);
    if (task.projectId !== state.projectId) return;
    if (directory !== ProjectDirectory.directory()) {
      paint();
      refreshHistory();
      return;
    }
    const archive = response.data?.archive;
    if (response.ok && archive?.results) {
      // 更早的历史读取和切档缓存都无权覆盖归档回执。
      ++historySeq;
      for (const record of [task,state.currentTask,...historyRows]) {
        if (same(record,task)) record.archive = archive;
      }
    } else if (same(state.currentTask,task) || state.history.open) {
      showMessage("warn","归档暂未完成。" + message(response.error?.message));
    }
    paint();
  }

  function directoryChanged() {
    let found = false;
    for (const record of [state.currentTask,...historyRows]) {
      if (!record?.archive) continue;
      record.archive = {...record.archive,available:false};
      found = true;
    }
    if (found) {
      paint();
      refreshHistory();
    }
  }
  return {render,receipt,resultPath,relative,directoryChanged};
})();

/* 材料草稿只保存在当前窗口。预检用本机服务，确认时只传预览标识和逐份的引用关系。 */
const MaterialReview = (() => {
  const MiB = 1024 * 1024;
  const roles = {report:"报告", support:"佐证", uncertain:"待确认", ignore:"忽略"};
  const reportType = path => ["pdf","docx"].includes(extOf(path));
  const reports = m => m.files.filter(f => f.role === "report");
  const supports = m => m.files.filter(f => f.role === "support");
  const current = () => pendingFile?.materials;
  const canReview = m => !m.expired && (m.catalog || !ProjectDirectory.count());
  const bytes = size => size < 1024 ? size + " B" : size < MiB ?
    Math.ceil(size / 1024) + " KiB" : (size / MiB).toFixed(1) + " MiB";
  const tooMany = "最多读取 3000 个目录条目，请选择更小的文件夹。";
  const invalid = "材料清单与导入内容不匹配，请重新选择。";
  let importing = null;

  function pathOf(value) {
    const path = String(value || "").replaceAll("\\","/").normalize("NFC");
    if (/^[a-z]:/i.test(path) || /[\u0000-\u001f\u007f]/.test(path) ||
        path.split("/").some(part => !part || part === "." || part === "..")) {
      throw new Error("文件名或目录层级无效，请整理后重新导入。");
    }
    return path;
  }

  function isHidden(path) {
    return path.split("/").some(part => /^(?:\.|~\$|__MACOSX$|\$recycle\.bin$|Thumbs\.db$|desktop\.ini$)/i.test(part));
  }

  function isOutput(path) {
    if (!ProjectDirectory.enabled()) return false;
    const [root,child] = path.split("/");
    return child === "审查结果" && root === ProjectDirectory.directory().split("/").pop().normalize("NFC");
  }

  function skipReason(path, folder = false) {
    if (isHidden(path)) return "隐藏、临时或系统文件";
    if (folder && isOutput(path)) return "工作目录中的审查结果";
    if (extOf(path) === "zip") return "请单独导入 ZIP";
    if (!reportType(path) && extOf(path) !== "xlsx") return "仅支持 PDF、DOCX、XLSX";
    return "";
  }

  function cancelImport() {
    if (!importing) return;
    importing = null;
    $("material-loading").hidden = true;
    $("file-drop").removeAttribute("aria-busy");
    $("materials-panel").inert = state.submitting;
    $("archive-submission").inert = state.submitting;
    $("btn-start-review").disabled = state.submitting || !comparisonReady(current());
  }

  function release(file) {
    if (file?.materials?.previewId) Api.releaseMaterials(file.materials.previewId);
  }

  // readEntries 每次只返回一个批次。持续读取到空批次，保留根文件夹与所有子目录。
  async function walk(roots, ticket) {
    const files = [];
    let count = 0;
    async function visit(entry, prefix) {
      if (importing !== ticket) return;
      if (++count > 3000) throw new Error(tooMany);
      const path = pathOf(prefix + entry.name);
      if (isHidden(path) || isOutput(path)) {
        files.push({path});
      } else if (entry.isDirectory) {
        const reader = entry.createReader();
        while (importing === ticket) {
          const batch = await new Promise((ok,fail) => reader.readEntries(ok,fail));
          if (!batch.length) break;
          if (batch.length + count > 3000) throw new Error(tooMany);
          for (const child of batch) {
            if (importing !== ticket) return;
            await visit(child, path + "/");
          }
        }
      } else if (entry.isFile) {
        const file = await new Promise((ok,fail) => entry.file(ok,fail));
        files.push({path,file});
      } else throw new Error(ERROR_HINTS.directory_input.text);
    }
    for (const root of roots) await visit(root, "");
    return files;
  }

  function draft(data, kind, name, skipped, entries, single = false) {
    if (!data?.previewId || !data.fingerprint || data.kind !== kind || !Array.isArray(data.files) ||
        !Array.isArray(data.reports) || !Array.isArray(data.skipped) || data.files.length > 200) {
      throw new Error(invalid);
    }
    const sent = new Map(entries.map(({path,file}) => [path,file.size]));
    const seen = new Set();
    let size = 0;
    for (const f of data.files) {
      if (pathOf(f.path) !== f.path || seen.has(f.path) || skipReason(f.path) ||
          !Number.isSafeInteger(f.size) || f.size <= 0 || f.size > 200 * MiB ||
          (kind !== "zip" && sent.size && sent.get(f.path) !== f.size)) throw new Error(invalid);
      seen.add(f.path);
      size += f.size;
      if (!["report","support","uncertain"].includes(f.role)) f.role = "uncertain";
      if (!reportType(f.path)) f.role = "support";
      f.initialRole = f.role;
    }
    if (size > 500 * MiB) throw new Error(invalid);
    if (kind !== "zip" && sent.size) {
      for (const item of data.skipped) seen.add(item.path);
      for (const path of sent.keys()) if (!seen.has(path)) throw new Error(invalid);
    }
    if (!data.files.length && !(data.catalog && data.skipped.length)) throw new Error("没有找到可用文件。请导入 PDF、DOCX 报告及其佐证。");
    const suggestions = new Map(), choices = new Map();
    for (const item of data.reports) {
      const refs = new Map();
      for (const ref of item.references || []) {
        if (seen.has(ref.path) && ref.path !== item.path) refs.set(ref.path,ref.reason || "根据报告内容建议");
      }
      suggestions.set(item.path,refs);
      choices.set(item.path,new Set(refs.keys()));
    }
    const catalog = data.catalog === true;
    if (catalog) {
      if (!ProjectDirectory.enabled() || !Number.isSafeInteger(data.materialCount) || data.materialCount < data.files.length ||
          !Number.isSafeInteger(data.revision)) throw new Error(invalid);
      single = data.files.length === 1 && data.files[0].role === "report" && !data.skipped.length;
    }
    if (single) {
      if (data.files.length !== 1 || !reportType(data.files[0].path)) throw new Error(invalid);
      // 单独选择的报告沿用用户的选稿意图，即使自动分类仍待确认。
      data.files[0].role = "report";
      name = data.files[0].path;
    }
    const materials = {kind, previewId:data.previewId, fingerprint:data.fingerprint,
      files:data.files, size, skipped:[...skipped,...data.skipped], suggestions, choices,
      matching:single, single, active:"", catalog, archive:data.archive, comparison:null,
      directory:ProjectDirectory.directory(), enabled:ProjectDirectory.enabled()};
    return {name,size,materials};
  }

  function present(next) {
    stageFile(next);
    const button = next.materials.single ? ($("btn-start-review").hidden ?
      "btn-commit-materials" : "btn-start-review") : "material-step";
    if (!document.querySelector("dialog[open]")) $(button).focus({preventScroll:true});
  }

  async function choose(files, kind, roots = null, directory = "", catalog = false) {
    if (state.submitting || state.export.busy || ProjectDirectory.busy() || document.body.dataset.page !== "home" ||
        (!files.length && !roots && !directory)) return;
    cancelImport();
    clearMessage();
    Onboarding.leave();
    if (ProjectDirectory.unavailable()) return showMessage("warn","工作目录暂不可用，请重新选择或解除关联。");
    const single = kind === "files" && files.length === 1 && reportType(files[0].name);
    if (kind === "files" && files.length === 1 && extOf(files[0].name) !== "zip" && !ProjectDirectory.enabled()) {
      if (extOf(files[0].name) === "xlsx")
        return showMessage("warn","XLSX 用作佐证，请与 PDF 或 DOCX 报告一同选择。");
      return handleFile(files[0]);
    }
    if (kind === "zip" || (kind === "files" && files.some(f => extOf(f.name) === "zip"))) {
      if (files.length !== 1 || extOf(files[0].name) !== "zip")
        return showMessage("error","请一次导入一个 ZIP。也可先解压，再选择文件夹。");
      kind = "zip";
    }
    const ticket = importing = {directory:ProjectDirectory.directory(),projectId:state.projectId};
    $("material-loading").hidden = false;
    $("material-loading").querySelector("span").textContent = catalog ? "正在读取已提交材料…" : "正在本机读取材料、识别报告与佐证…";
    $("file-drop").setAttribute("aria-busy","true");
    $("materials-panel").inert = true;
    $("archive-submission").inert = true;
    $("btn-start-review").disabled = true;
    let preview;
    try {
      if (files.length > 3000) throw new Error(tooMany);
      const items = roots ? await walk(roots,ticket) :
        files.map(file => ({file,path:pathOf(file.webkitRelativePath || file.name)}));
      if (importing !== ticket) return;
      const skipped = [], entries = [], paths = new Set();
      let total = 0;
      for (const {path,file} of items) {
        const reason = kind !== "zip" && skipReason(path,kind === "folder");
        if (reason || !file?.size) {
          skipped.push({path, reason:reason || "文件为空或缺少读取权限"});
          continue;
        }
        if (paths.has(path)) throw new Error("相对路径重复：" + path + "。请通过共同的上级文件夹导入。");
        if (file.size > 200 * MiB) throw new Error(path + " 超过单文件 200 MiB 上限，请精简后重试。");
        paths.add(path);
        total += file.size;
        entries.push({path,file});
      }
      if (!entries.length && !directory) throw new Error(items.length ?
        "没有可用材料，已跳过 " + skipped.length + " 项（" + skipped[0].reason + "）。请检查文件与权限。" :
        "文件夹为空或读取受限，请点「选择文件夹」重新导入。");
      if (entries.length > 200 || total > 500 * MiB)
        throw new Error("材料超过上限，请将本次导入控制在 200 份、合计 500 MiB 以内。");
      const name = catalog ? "已提交材料" : directory ? "工作目录 · " + directory.split("/").filter(Boolean).pop() :
        kind === "zip" ? entries[0].path : kind === "folder" ?
        "文件夹 · " + [...new Set(entries.map(f => f.path.split("/")[0]))].join("、") :
        entries.length === 1 ? entries[0].path : "多份文件";
      // 重选后仍接收迟到的缓存标识，以释放旧预览。任何旧响应都无权覆盖当前草稿。
      if (directory) {
        const result = catalog ? await Api.currentMaterials(ticket.projectId) : await Api.previewDirectory(ticket.projectId);
        if (!result.ok) throw new Error(result.error?.message || "请检查工作目录与读取权限。");
        preview = result.data;
      } else preview = await Api.previewMaterials(kind, entries, ticket.projectId);
      if (importing !== ticket || ticket.projectId !== state.projectId ||
          ticket.directory !== ProjectDirectory.directory()) return;
      const next = draft(preview,kind,name,skipped,entries,single);
      if (next.materials.catalog !== catalog) throw new Error(invalid);
      if (catalog) ProjectDirectory.catalog(preview);
      preview = null;
      present(next);
    } catch (error) {
      if (importing !== ticket) return;
      const reason = error instanceof DOMException ? ERROR_HINTS.directory_input.text :
        error instanceof TypeError || error instanceof SyntaxError ?
          "材料读取失败，请检查本机服务与文件访问权限后重试。" : error.message;
      showMessage("error",reason + (pendingFile ? " 已保留原选择。" : ""));
    } finally {
      if (preview?.previewId) Api.releaseMaterials(preview.previewId);
      if (importing === ticket) cancelImport();
    }
  }

  function fileLabel(f, reason) {
    const copy = document.createElement("span");
    copy.className = "material-copy";
    const name = document.createElement("bdi");
    const split = f.path.lastIndexOf("/") + 1;
    const folders = document.createElement("span");
    folders.textContent = f.path.slice(0,split);
    name.append(folders,f.path.slice(split));
    const note = document.createElement("small");
    note.textContent = [bytes(f.size),reason].filter(Boolean).join(" · ");
    copy.append(name,note);
    if (Archive.relative(f.archivedPath) && f.archivedPath !== f.path) {
      const location = document.createElement("small");
      location.textContent = "本版位置 · " + f.archivedPath;
      copy.append(location);
    }
    if (f.limited?.length) {
      const warning = document.createElement("small");
      warning.className = "material-limit";
      warning.textContent = "受限 · " + f.limited.join("，");
      copy.append(warning);
    }
    return copy;
  }

  function classify(m) {
    if (m !== current() || importing || state.submitting) return;
    const count = reports(m).length;
    $("material-count").textContent = Object.entries(roles).map(([key,label]) => {
      const n = m.files.filter(f => f.role === key).length;
      return key === "ignore" && !n ? "" : label + " " + n;
    }).filter(Boolean).join(" · ");
    submission(m);
    $("btn-material-match").disabled = !count || !canReview(m);
    $("material-warning").hidden = count > 0;
    $("material-warning").textContent = !m.files.length ? "已提交的文件暂不可用，请展开查看跳过原因。" :
      m.enabled && !m.files.some(f => reportType(f.path)) ?
      (m.catalog ? "请继续补交 PDF 或 DOCX 报告。" : "佐证可单独提交，稍后再补交报告。") :
      !count && m.files.some(f => reportType(f.path)) ?
      "请选择至少一份 PDF 或 DOCX，将分类改为「报告」。" : "请重新导入包含 PDF 或 DOCX 报告的材料。";
  }

  function submission(m) {
    const catalog = m?.catalog && !m.expired;
    const append = ProjectDirectory.count() > 0;
    $("btn-append-zip").hidden = !catalog;
    $("btn-replace-file").textContent = catalog ? "继续补交" : "更换文件";
    $("btn-replace-file").title = catalog ? "选择文件或 ZIP 补交" : "重新选择文件或 ZIP";
    $("btn-replace-folder").textContent = catalog ? "补交文件夹" : "更换文件夹";
    $("btn-replace-folder").hidden = !m || (m.single && !catalog);
    $("btn-remove-file").title = m?.enabled ? "移除本次选择不会删除已归档文件。" : "移除本次选择";
    $("archive-submission").hidden = !m?.enabled || m.catalog || Boolean(m.expired);
    if ($("archive-submission").hidden) return;
    const included = m.files.filter(f => f.role !== "ignore").length;
    $("archive-batch-note").textContent = (append ?
      "已提交 " + ProjectDirectory.count() + " 份，补交后合并匹配佐证。移除本次选择不会删除已归档文件。" :
      "当前仅预览。可先提交" + (m.single ? "报告" : "除「忽略」外的材料") + "，稍后补交。");
    $("btn-commit-materials").disabled = !included || state.submitting;
    $("btn-commit-materials").textContent = (append ? "提交本批" : "提交材料") + " · " + included + " 份";
  }

  function roleRow(m, f) {
    const row = document.createElement("label");
    row.className = "material-row";
    const select = document.createElement("select");
    for (const [key,label] of Object.entries(roles)) {
      if (key !== "report" || reportType(f.path)) select.add(new Option(label,key));
    }
    select.value = f.role;
    select.setAttribute("aria-label",f.path + " 的分类");
    row.dataset.role = f.role;
    const description = () => fileLabel(f,[f.role !== f.initialRole ? "原建议为" + roles[f.initialRole] : "",
      f.reason].filter(Boolean).join("，"));
    row.append(description(),select);
    select.onchange = () => {
      if (current() !== m || state.submitting || importing) return;
      f.role = row.dataset.role = select.value;
      // 重新指定用途会撤销先前授权，再改回原分类也需要重新勾选。
      m.comparison?.delete(f.path);
      if (reports(m).length < 2) m.comparison = null;
      m.choices.delete(f.path);
      for (const refs of m.choices.values()) refs.delete(f.path);
      row.firstElementChild.replaceWith(description());
      pendingRequest = null;
      classify(m);
    };
    if (!m.catalog || m.expired) return row;
    const wrapper = reviewNode("div","","catalog-row");
    wrapper.append(row);
    Trash.addMore(wrapper,() => Trash.material(m,f));
    return wrapper;
  }

  function references(m, path) {
    const selected = m.choices.get(path);
    return supports(m).filter(f => selected?.has(f.path)).map(f => f.path);
  }

  function comparisonReady(m) {
    return !m?.comparison || (m.comparison.size >= 2 && m.comparison.size <= 10);
  }

  function comparisonCounts(m, list) {
    const chosen = m.comparison;
    $("comparison-enable").checked = Boolean(chosen);
    $("comparison-setup").hidden = !chosen;
    const label = $("comparison-count");
    if (!chosen) {
      label.textContent = "可选 · 选 2–10 份主稿在本机核对";
      return;
    }
    const n = chosen.size, valid = comparisonReady(m);
    label.textContent = "已选 " + n + " / " + list.length + " 份" +
      (valid ? " · 最多 " + (n * (n - 1) / 2) + " 对" : " · 需选 2–10 份");
    const hint = $("comparison-hint");
    hint.classList.toggle("limited", !valid);
    hint.textContent = n > 10 ? "超过 10 份，请分组互查。也可关闭互查，继续逐份审查。" :
      n < 2 ? "请再选 " + (2 - n) + " 份主报告，或关闭互查。" :
      "开始审查后，为所选 " + n + " 份报告单独生成一份严格档 Word 和一份 Excel 互查清单。";
    const outside = list.filter(f => !valid || !chosen.has(f.path));
    const omitted = $("comparison-omitted");
    omitted.hidden = !outside.length;
    omitted.querySelector("summary").textContent = valid ? "仅逐份审查 · " + outside.length + " 份" :
      "当前未组成互查组 · 共 " + list.length + " 份主报告";
    omitted.querySelector("div").textContent = outside.map(f => f.path).join("\n");
  }

  function showComparison(m, list = []) {
    const box = $("comparison-choice"), options = $("comparison-options");
    box.hidden = list.length < 2 || !canReview(m);
    options.replaceChildren();
    $("comparison-omitted").open = false;
    $("comparison-omitted").querySelector("div").textContent = "";
    $("comparison-enable").checked = false;
    if (box.hidden) return;
    comparisonCounts(m, list);
    if (!m.comparison) return;
    const ids = new Map();
    for (const f of list) for (const id of f.studyIds || []) ids.set(id, (ids.get(id) || 0) + 1);
    for (const f of list) {
      const row = document.createElement("label");
      row.className = "material-row";
      const check = document.createElement("input");
      check.type = "checkbox";
      check.value = f.path;
      check.checked = m.comparison.has(f.path);
      check.setAttribute("aria-label", f.path + " 参与主报告互查");
      check.onchange = () => {
        if (current() !== m || !m.matching || !m.comparison || f.role !== "report" || importing || state.submitting) return;
        if (check.checked) m.comparison.add(f.path);
        else m.comparison.delete(f.path);
        pendingRequest = null;
        comparisonCounts(m,list);
        renderModelState();
      };
      const shared = f.studyIds?.filter(id => ids.get(id) > 1) || [];
      const reason = shared.length ? "候选 · 研究编号相同 " + shared.join("、") :
        f.studyIds?.length ? "研究编号 " + f.studyIds.join("、") : "研究编号待确认";
      row.append(check, fileLabel(f, reason));
      options.append(row);
    }
    options.scrollTop = 0;
  }

  function enableComparison(enabled) {
    const m = current();
    if (!m?.matching || m.single || importing || state.submitting || reports(m).length < 2) return;
    m.comparison = enabled ? new Set() : null;
    pendingRequest = null;
    showComparison(m,reports(m));
    selectionCounts(m);
    renderModelState();
    if (!enabled) $("comparison-enable").focus();
  }

  function selectionCounts(m) {
    const choices = supports(m);
    const count = references(m,m.active).length;
    $("material-all").checked = choices.length > 0 && count === choices.length;
    $("material-all").indeterminate = count > 0 && count < choices.length;
    $("material-selected").textContent = "本份已选 " + count + " / " + choices.length;
    const list = reports(m);
    const overview = $("material-overview");
    overview.hidden = list.length < 2;
    const lines = [], shared = new Set();
    list.forEach((f,i) => {
      const refs = references(m,f.path);
      $("material-main").options[i].textContent = (i + 1) + ". " + f.path +
        "（" + refs.length + " 份佐证）";
      for (const path of refs) shared.add(path);
      if (overview.open) lines.push((i + 1) + ". " + f.path + "\n" +
        (refs.length ? refs.map(path => "　佐证 · " + path).join("\n") : "　仅审查报告"));
    });
    overview.querySelector("summary").textContent = "查看全部关联 · " + list.length + " 份报告，" + shared.size + " 份佐证";
    overview.querySelector("div").textContent = lines.join("\n\n");
    const unused = m.files.filter(f => f.role === "uncertain").length;
    const noReferences = m.comparison && !count;
    $("material-warning").hidden = choices.length > 0 && !unused && !noReferences;
    $("material-warning").textContent = [
      noReferences ? "本稿没有关联佐证，仍可参与主报告互查。" :
        !choices.length ? "当前没有佐证，将逐份审查报告。" : "",
      unused ? unused + " 份待确认材料未纳入。可点「修改分类」重新指定。" : ""].join("");
  }

  function renderMatches(m, index) {
    const list = reports(m);
    const active = list[index];
    if (!active) return;
    m.active = active.path;
    if (!m.choices.has(m.active)) m.choices.set(m.active,new Set());
    const selected = m.choices.get(m.active);
    const suggested = m.suggestions.get(m.active);
    $("material-main").value = m.active;
    $("material-main").title = m.active;
    $("material-count").textContent = "第 " + (index + 1) + " / " + list.length + " 份报告";
    $("btn-material-prev").disabled = index === 0;
    $("btn-material-next").disabled = index === list.length - 1;
    $("btn-material-prev").parentElement.hidden = list.length < 2;
    $("material-path").textContent = m.active;
    $("material-path").hidden = m.active.length <= 20 && $("material-main").clientWidth >= 285;
    const refs = supports(m).sort((a,b) => Number(suggested?.has(b.path) || 0) - Number(suggested?.has(a.path) || 0));
    $("material-tools").hidden = $("material-list").hidden = !refs.length;
    $("material-list").replaceChildren(...refs.map(f => {
      const row = document.createElement("label");
      row.className = "material-row";
      const check = document.createElement("input");
      check.type = "checkbox";
      check.value = f.path;
      check.checked = selected.has(f.path);
      check.setAttribute("aria-label",f.path + " 作为本份报告的佐证");
      check.onchange = () => {
        if (current() !== m || m.active !== active.path || importing || state.submitting) return;
        if (check.checked) selected.add(f.path);
        else selected.delete(f.path);
        pendingRequest = null;
        selectionCounts(m);
      };
      const reason = suggested?.get(f.path);
      row.append(check,fileLabel(f, reason ? "建议关联 · " + reason : "可手动关联"));
      return row;
    }));
    $("material-list").scrollTop = 0;
    selectionCounts(m);
  }

  function show(m) {
    showComparison(m, m?.matching && !m.single ? reports(m) : []);
    $("materials-panel").hidden = !m || m.single;
    $("btn-material-more").hidden = !(m?.single && m.catalog && !m.expired);
    $("material-roles").replaceChildren();
    $("material-list").replaceChildren();
    $("material-main").replaceChildren();
    $("material-path").textContent = "";
    $("material-expired").hidden = !m?.expired;
    $("material-expired").textContent = m?.expired || "";
    submission(m);
    Archive.receipt(m);
    $("material-overview").hidden = true;
    $("material-overview").open = false;
    $("material-overview").querySelector("div").textContent = "";
    const skipped = $("material-skipped");
    skipped.open = false;
    skipped.querySelector("div").textContent = "";
    if (!m || m.single) return;
    const list = reports(m);
    const match = m.matching && list.length > 0;
    $("pending-size").textContent = m.catalog ?
      "已提交 " + ProjectDirectory.count() + " 份 · 可用 " + m.files.length + " 份 · " + bytes(m.size) :
      m.files.length + " 份材料 · " + bytes(m.size) + " · 本机预览";
    const attachmentsOnly = m.enabled && !m.files.some(f => reportType(f.path));
    $("material-step").textContent = match ? (list.length > 1 ? "2 / 2　确认佐证与主报告互查" : "2 / 2　确认每份报告的佐证") :
      !canReview(m) || attachmentsOnly ? "核对本批文件分类" : "1 / 2　核对文件分类";
    $("material-roles").hidden = match;
    $("material-classify").hidden = match || !canReview(m) || attachmentsOnly;
    $("material-classify-hint").textContent = m.enabled && !m.catalog ?
      "直接审查时，仅提交报告和选中的佐证。" : "可调整分类。本轮将跳过待确认和忽略的文件。";
    $("btn-material-match").className = m.enabled && !m.catalog ? "tinted" : "primary";
    $("material-matching").hidden = $("btn-material-back").hidden = !match;
    skipped.hidden = !m.skipped.length;
    skipped.querySelector("summary").textContent = "已跳过 " + m.skipped.length + " 项，查看原因";
    skipped.querySelector("div").textContent = m.skipped.map(f => f.path + " · " + f.reason).join("\n");
    if (match) {
      $("material-main").replaceChildren(...list.map(f => new Option(f.path,f.path)));
      renderMatches(m, Math.max(0,list.findIndex(f => f.path === m.active)));
    } else {
      $("material-roles").replaceChildren(...m.files.map(f => roleRow(m,f)));
      $("material-roles").scrollTop = 0;
      classify(m);
    }
  }

  function changeStep(matching) {
    const m = current();
    if (!m || !canReview(m) || m.single || importing || state.submitting || (matching && !reports(m).length)) return;
    Onboarding.leave();
    m.matching = matching;
    show(m);
    renderModelState();
    $(matching ? "material-main" : "material-step").focus();
  }

  function setReferences(reset) {
    const m = current();
    if (!m || !m.matching || importing || state.submitting) return;
    const paths = reset ? m.suggestions.get(m.active)?.keys() :
      $("material-all").checked ? supports(m).map(f => f.path) : [];
    const available = new Set(supports(m).map(f => f.path));
    m.choices.set(m.active,new Set(Array.from(paths || []).filter(path => available.has(path))));
    pendingRequest = null;
    renderMatches(m,$("material-main").selectedIndex);
  }

  function plans(m, model) {
    return reports(m).map(f => {
      const plan = reviewPlan({name:f.path},model);
      return {main:f.path,references:references(m,f.path),pdfVision:!!plan.pdfVision,
        modelCallLimit:plan.modelCallLimit};
    });
  }

  function directoryChanged() {
    const directory = ProjectDirectory.directory();
    if (importing && importing.directory !== directory) cancelImport();
    const m = current();
    if (m && (m.directory !== directory || m.enabled !== ProjectDirectory.enabled())) {
      release(pendingFile);
      m.previewId = "";
      m.expired = "工作目录已变更，请重新导入材料。";
      show(m);
      renderModelState();
    } else if (!m && pendingFile && ProjectDirectory.enabled()) {
      // 原来未绑定时只选择了单稿，切换到本机预览流程后仍须显式提交。
      const file = pendingFile;
      queueMicrotask(() => {
        if (pendingFile === file && !importing && directory === ProjectDirectory.directory()) choose([file],"files");
      });
    }
  }

  function reject(m,result,message) {
    if (result.status === 409 && /重新导入|过期|工作目录|重新选择|重新打开|已变更|已归档/.test(message)) {
      m.expired = message;
      show(m);
    }
    throw new Error(message);
  }

  async function commit() {
    const m = current();
    if (!m?.enabled || m.catalog || m.expired || importing || state.submitting || state.export.busy ||
        !ProjectDirectory.enabled() || ProjectDirectory.busy() || document.body.dataset.page !== "home") return;
    if (m.directory !== ProjectDirectory.directory()) return directoryChanged();
    const include = m.files.filter(f => f.role !== "ignore");
    if (!include.length) return;
    const projectId = state.projectId;
    const batch = {previewId:m.previewId, fingerprint:m.fingerprint, included:include.map(f => f.path),
      roles:Object.fromEntries(include.filter(f => f.role !== f.initialRole).map(f => [f.path,f.role]))};
    clearMessage();
    Onboarding.leave();
    setSubmitting(true,true);
    $("btn-commit-materials").textContent = "正在提交…";
    let preview, next;
    try {
      const result = await Api.commitMaterials(projectId,batch);
      preview = result.data;
      if (projectId !== state.projectId || m !== current() || m.directory !== ProjectDirectory.directory()) return;
      if (!result.ok) {
        const message = result.error?.message || "提交材料失败，请检查工作目录后重试。";
        if (result.status === 409 && message.includes("已归档")) {
          const projects = await Api.listProjects();
          const latest = projects.data?.projects?.find(p => p.projectId === projectId);
          if (latest?.directory === m.directory) ProjectDirectory.catalog(latest);
        }
        reject(m,result,message);
      }
      if (preview?.catalog !== true) throw new Error("未取得最新材料清单，请从「已提交材料」核对。");
      next = draft(preview,"folder","已提交材料",[],[]);
      ProjectDirectory.catalog(preview);
      preview = null;
    } catch (error) {
      showMessage("error",error.message || "提交材料失败，请检查工作目录后重试。");
      return;
    } finally {
      if (preview?.previewId) Api.releaseMaterials(preview.previewId);
      setSubmitting(false);
      submission(current());
    }
    present(next);
  }

  function matches(task, plan, m) {
    const saved = task?.materials;
    if (!saved || saved.main !== plan.main || !matchesPlan(task,plan) || !Array.isArray(saved.files))
      return false;
    const paths = new Set([plan.main,...plan.references]);
    const sizes = new Map(m.files.map(f => [f.path,f.size]));
    return saved.files.length === paths.size &&
      saved.files.every(f => paths.delete(f.path) && sizes.get(f.path) === f.size);
  }

  async function submit(m, event) {
    const selected = plans(m,profile);
    if (!selected.length || !canReview(m)) return;
    const members = selected.map(p => p.main).filter(path => m.comparison?.has(path));
    if (!comparisonReady(m) || (m.comparison && members.length !== m.comparison.size)) {
      return showMessage("warn","请选 2–10 份主报告，或关闭互查后再开始审查。");
    }
    const comparison = members.length ? {members,mode:"local"} : undefined;
    if (m.directory !== ProjectDirectory.directory()) return directoryChanged();
    const id = state.modelConfigId;
    clearMessage();
    setSubmitting(true);
    let tasks;
    try {
      if (!state.projectId) await newProject("我的报告");
      if (!state.projectId || current() !== m || state.modelConfigId !== id) return;
      const projectId = state.projectId;
      const key = JSON.stringify([m.previewId,projectId,id,selected,comparison]);
      if (pendingRequest?.key !== key) pendingRequest = {key,request:"req-" + crypto.randomUUID()};
      const result = await Api.submitMaterials({previewId:m.previewId,fingerprint:m.fingerprint,
        projectId,requestId:pendingRequest.request,modelConfigId:id,plans:selected,comparison});
      if (projectId !== state.projectId || current() !== m) return;
      if (!result.ok) {
        const message = result.error?.message || "提交失败，请检查本机服务与预览有效期。";
        reject(m,result,message);
      }
      tasks = result.data?.tasks;
      const groupId = tasks?.[selected.findIndex(p => members.includes(p.main))]?.comparisonId;
      if (!result.data?.groupId || !Array.isArray(tasks) || tasks.length !== selected.length ||
          new Set(tasks.map(t => t.taskId)).size !== tasks.length ||
          !tasks.every((t,i) => t.projectId === projectId && t.modelConfigId === id &&
            (members.includes(selected[i].main) ? groupId && t.comparisonId === groupId : !t.comparisonId) &&
            t.materials?.groupId === result.data.groupId && t.materials.kind === m.kind &&
            t.materials.index === i + 1 && t.materials.count === tasks.length && matches(t,selected[i],m))) {
        throw new Error("受理回执与本次报告、佐证或模型设置有差异，请从审查历史核对。");
      }
      ProjectDirectory.catalog(result.data);
    } catch (error) {
      showMessage("error",error.message || "材料暂未提交，请检查本机服务。");
      return;
    } finally {
      setSubmitting(false);
    }
    stageFile(null);
    if (tasks.length > 1) showMessage("ok","已提交 " + tasks.length + " 份报告，将依次审查。" +
      (comparison ? "已选 " + members.length + " 份互查，可从审查历史打开同一组。" : "可在审查历史查看各份进度。"));
    await enterTask(tasks[0],{start:true,event});
    refreshHistory();
    PapercheckActivity.refresh();
  }

  function drop(transfer) {
    if (!transfer) return;
    // 拖放权限仅在 drop 事件内有效，先同步取得全部入口和文件句柄。
    const items = Array.from(transfer.items || []).filter(item => item.kind === "file");
    const files = Array.from(transfer.files || []);
    try {
      const roots = items.map(item => item.webkitGetAsEntry?.());
      if (roots.some(entry => entry?.isDirectory)) {
        if (roots.some(entry => !entry)) return showMessage(ERROR_HINTS.directory_input);
        return choose([],"folder",roots);
      }
      if (files.some(file => file.webkitRelativePath)) return choose(files,"folder");
      if (files.some(file => !file.name || (files.length === 1 && !extOf(file.name) && !file.type)) ||
          (items.length > files.length)) return showMessage(ERROR_HINTS.directory_input);
      return choose(files,"files");
    } catch { showMessage(ERROR_HINTS.directory_input); }
  }

  function bind() {
    for (const [kind,id] of [["files","file-input"],["folder","folder-input"],["zip","zip-input"]]) {
      $(id).addEventListener("change", e => {
        const files = Array.from(e.target.files || []);
        e.target.value = "";
        choose(files,kind);
      });
    }
    $("file-drop").addEventListener("click", e => {
      if (state.submitting || e.defaultPrevented) return;
      const button = e.target.closest("button")?.id;
      if (button === "btn-replace-folder" || button === "btn-choose-folder") $("folder-input").click();
      else if (button === "btn-choose-zip" || button === "btn-append-zip") $("zip-input").click();
      else if (button === "btn-replace-file" || !pendingFile) $("file-input").click();
    });
    $("btn-cancel-import").onclick = () => {
      cancelImport();
      $(pendingFile ? "btn-replace-file" : "btn-choose-file").focus();
    };
    $("btn-remove-file").onclick = e => {
      e.stopPropagation();
      clearMessage();
      stageFile(null);
      $("btn-choose-file").focus();
    };
    $("btn-material-match").onclick = () => changeStep(true);
    $("btn-commit-materials").onclick = commit;
    $("btn-material-back").onclick = () => changeStep(false);
    $("material-main").onchange = e => renderMatches(current(),e.target.selectedIndex);
    $("btn-material-next").onclick = () => renderMatches(current(),$("material-main").selectedIndex+1);
    $("btn-material-prev").onclick = () => renderMatches(current(),$("material-main").selectedIndex-1);
    $("material-all").onchange = () => setReferences(false);
    $("btn-material-reset").onclick = () => setReferences(true);
    $("comparison-enable").onchange = event => enableComparison(event.target.checked);
    $("comparison-disable").onclick = () => enableComparison(false);
    $("material-overview").ontoggle = () => {
      if (current()?.matching && $("material-overview").open) selectionCounts(current());
    };
    window.addEventListener("pagehide",event => {
      if (event.persisted) return;
      cancelImport();
      release(pendingFile);
      for (const value of drafts.values()) release(value.file);
    });
  }

  return {bind,show,drop,plans,release,cancelImport,directoryChanged,canReview,comparisonReady,loading:() => !!importing,
    catalog:() => choose([],"folder",null,ProjectDirectory.directory(),true),
    directory:directory => choose([],"folder",null,directory),submit};
})();

function stageFile(file, keepPreview = false) {
  MaterialReview.cancelImport();
  if (file !== pendingFile) Onboarding.leave();
  if (file !== pendingFile && !keepPreview) MaterialReview.release(pendingFile);
  pendingFile = file;
  pendingRequest = null;
  $("drop-empty").hidden = Boolean(file);
  $("drop-pending").hidden = !file;
  $("home-scope").hidden = Boolean(file);
  $("file-drop").classList.toggle("has-file", Boolean(file));
  const multiple = Boolean(file?.materials && !file.materials.single);
  $("file-drop").classList.toggle("has-materials", multiple);
  $("single-plate").hidden = multiple;
  $("pending-name").textContent = file?.name || "";
  $("pending-name").title = file?.name || "";
  $("pending-format").textContent = extOf(file?.name).toUpperCase();
  $("pending-size").textContent = !file || multiple ? "" : (file.size < 1024 * 1024 ?
    Math.ceil(file.size / 1024) + " KB" : (file.size / 1024 / 1024).toFixed(1) + " MB") +
    (file.materials?.catalog ? " · 已提交" : file.materials ? " · 本机预览" : "   ·   待审查");
  MaterialReview.show(file?.materials);
  renderModelState();
}

function handleFile(file) {
  if (!file || state.submitting) return;
  clearMessage();
  if (!["pdf", "docx"].includes(extOf(file.name))) return showMessage(ERROR_HINTS.unsupported_format);
  if (file.size > 200 * 1024 * 1024) return showMessage(ERROR_HINTS.too_large);
  if (file.size === 0) return showMessage("error", "文件为空或缺少读取权限，请检查后重新选稿。");
  stageFile(file);
  $("btn-start-review").focus({preventScroll:true});
}

function setSubmitting(busy, commitOnly = false) {
  state.submitting = busy;
  $("dropzone").setAttribute("aria-busy", String(busy));
  $("sidebar").inert = busy;
  $("materials-panel").inert = busy;
  $("archive-submission").inert = busy;
  for (const id of ["btn-choose-file","btn-choose-zip","btn-choose-folder","btn-start-review",
    "btn-remove-file","btn-replace-file","btn-replace-folder","btn-append-zip",
    "btn-configure-model","project-select","btn-new-project","btn-open-settings","btn-history-home"]) {
    $(id).disabled = busy;
  }
  if (pendingFile) {
    if (busy && !commitOnly) $("btn-start-review").firstChild.textContent = "正在准备文档…";
    else renderModelState();
  }
}

async function startStagedReview(event) {
  const file = pendingFile;
  if (state.submitting || ProjectDirectory.busy() || MaterialReview.loading() || !file || document.body.dataset.page !== "home") return;
  if (file.materials && (!file.materials.matching || !MaterialReview.canReview(file.materials) ||
      !MaterialReview.comparisonReady(file.materials))) return;
  if (!file.materials && ProjectDirectory.enabled()) return MaterialReview.directoryChanged();
  if (!hasModel()) { openSettings(); return; }
  if (file.materials) return MaterialReview.submit(file.materials, event);
  const id = state.modelConfigId;
  const plan = reviewPlan(file, profile);
  const {modelCallLimit:limit, pdfVision} = plan;
  clearMessage();
  setSubmitting(true);
  let record;
  try {
    try { await file.slice(0, 8).arrayBuffer(); }
    catch {
      showMessage("error", "文件读取失败，请检查权限或文件位置，再重新选稿。");
      return;
    }
    if (!state.projectId) await newProject("我的报告");
    if (!pendingRequest || pendingRequest.id !== id || pendingRequest.limit !== limit ||
        pendingRequest.pdfVision !== pdfVision || pendingRequest.project !== state.projectId) {
      pendingRequest = {id, limit, pdfVision, project:state.projectId, request:"req-" + crypto.randomUUID()};
    }
    record = await Api.upload(file, state.projectId, pendingRequest.request, id, limit, pdfVision);
    if (record.projectId !== state.projectId || record.modelConfigId !== id || !matchesPlan(record, plan)) {
      showMessage("error", "受理的项目、模型或发送范围与本轮选择不同，请从审查历史核对任务。");
      return;
    }
  } catch (err) {
    showMessage("error", err instanceof TypeError ? "提交失败，请检查网络和文件的读取权限。"
      : (err.message || "提交失败，请检查本机服务与文件。"));
    return;
  } finally {
    setSubmitting(false);
  }
  stageFile(null);
  await enterTask(record, {start:true, event});
}

async function enterTask(record, options = {}) {
  closeReviewDialogs();
  if (state.export.open) closeExportPanel();
  if (state.evidence.open) closeEvidence();
  const task = state.currentTask = PapercheckActivity.attach(record);
  resetTierCache();
  if (task.resultId && ReviewTracker.isReady(task)) return openResultForTask({keepCache:true});
  showTask(task);
  return PapercheckActivity.observe(task,options);
}

function showTask(task) {
  setPage("status");
  renderTaskState(task);
  PapercheckActivity.paint();
}

function renderTaskState(task) {
  const suffix = task.modelConfigId?.startsWith("session-") ? " · 配置 " + task.modelConfigId.slice(-6) : "";
  $("status-model").textContent = (task.status === "failed" ? "失败记录 · " : "") + taskModelLabel(task) + suffix;
  renderRetryTarget();
  renderResumeTarget();
  renderVisionCoverage($("status-vision"),task);
  renderMaterialCoverage($("status-materials"),task);
  Archive.render($("status-archive"),task);
  $("id-taskId").textContent = task.taskId || "";
  $("id-documentVersion").textContent = task.documentVersion || "";
  $("id-requestId").textContent = task.requestId || "";
  $("failed-section").hidden = task.status !== "failed";
  $("interrupted-section").hidden = task.status !== "interrupted";
  $("partial-section").hidden = !ProgressView.limited(task);
  $("retry-error").hidden = true;
  $("failed-details").open = false;
  switch (task.status) {
    case "interrupted": {
      const p = task.progress || {};
      const remaining = p.unit === "batches" && p.total && Number.isInteger(p.processed) ?
        p.total - p.processed - (p.skipped || 0) : 0;
      const saved = p.unit === "batches" && p.total ? "本阶段已保存 " +
        p.processed + " / " + p.total + " 批。" : "";
      $("interrupted-reason").textContent = saved + (p.interruptKind === "unexpected" ?
        "请核对原模型和发送范围，继续后会从已有进度恢复。" : "继续审查时会保留已完成的检查。");
      $("btn-resume").textContent = remaining > 0 && p.step === "semantic" ?
        "继续剩余 " + remaining + " 批" : "继续审查";
      break;
    }
    case "completed":
    case "partial":
      if (ProgressView.limited(task)) renderPartialNote(task);
      break;
    case "failed": renderFailure(task); break;
  }
}

const knownCount = value => Number.isSafeInteger(value) && value >= 0;

// 只使用本机分类文案。旧记录没有结构化诊断时按现有标记归类，避免回显原始响应。
function failureGuide(task) {
  const cov = task.coverage || {};
  const diagnostic = cov.modelReview?.diagnostic;
  const reason = task.failureReason || cov.failureReason || "";
  if (cov.failedAt === "aggregating" || /结果保存|结果未保存|写入失败|结果固化/.test(reason))
    return [FAILURE_REASONS.aggregating + "。","请检查本机可用空间和数据目录权限，再重试。"];
  if (cov.failedAt === "indexing" || /解析失败|无法辨认|不可读/.test(reason))
    return ["稿件读取失败。","请检查原稿能否正常打开，确认格式和文件权限后重新选稿。"];
  if (diagnostic?.title && diagnostic.advice) return [diagnostic.title,diagnostic.advice];
  if (/403|拒绝访问/.test(reason)) return ["模型服务拒绝访问。","请核对账户和模型访问权限。"];
  if (/401|鉴权失败/.test(reason)) return ["模型鉴权失败。","请在模型设置中核对服务地址和 API 密钥。"];
  if (/402|余额/.test(reason)) return ["模型服务提示余额不足。","请核对账户余额和计费状态。"];
  if (/429|限流/.test(reason)) return ["模型服务限制了请求频率或用量。","请稍后重试，或核对账户用量和并发限制。"];
  if (/超时/.test(reason)) return ["模型服务请求超时。","请核对网络和服务负载，稍后重试。"];
  if (/连接|网络/.test(reason)) return ["模型服务连接失败。","请检查网络、服务地址和运行状态，再测试连接。"];
  if (/截断|长度上限/.test(reason)) return ["模型回复被截断。","请核对输出长度设置，或选用支持更长输出的模型。"];
  if (/空白|为空/.test(reason)) return ["模型返回的内容为空。","请检查文本输出和长度设置后重试。"];
  if (/结构|格式|JSON/.test(reason)) return ["模型回复格式异常。","请确认模型支持按要求输出 JSON 后重试。"];
  if (cov.modelReview?.allRequestsFailed || /模型|AI/.test(reason))
    return ["本轮未收到有效的 AI 复核结果。","请核对服务状态和模型输出设置，再重试。"];
  return [FAILURE_REASONS[cov.failedAt] || "本轮审查中止。","请核对稿件和上次进度，再重试或重新选稿。"];
}

function renderFailure(task) {
  const [title,advice] = failureGuide(task);
  const cov = task.coverage || {}, model = cov.modelReview || {}, summary = task.reviewSummary;
  const p = task.progress || {};
  const facts = [
    knownCount(cov.okPageCount) ? "已读取 " + cov.okPageCount + " 页" : "",
    knownCount(cov.completedUnits) ? "完成 " + cov.completedUnits + " 个检查单元" : "",
    knownCount(summary?.returnedBatches) ? "正文有效返回 " + summary.returnedBatches +
      (knownCount(summary.planned) ? " / " + summary.planned : "") + " 批" : "",
    knownCount(model.calls) ? "本轮已计 " + model.calls + " 次请求" : "",
  ].filter(Boolean);
  const stage = {reading:"读取文档",local:"本机检查",ai:"AI 复核",saving:"生成清单"}[p.phase] ||
    {indexing:"读取文档",reviewing:"审查",aggregating:"生成清单"}[cov.failedAt];
  const details = [
    stage ? "停止阶段 · " + stage : "",
    "原模型 · " + taskModelLabel(task),
    ...reviewBatchDetails(summary),...reviewGaps(task),
    model.diagnostic?.code && /^[a-z][a-z_0-9]{0,40}$/.test(model.diagnostic.code) ?
      "诊断代码 · " + model.diagnostic.code : "",
    "重试会用本轮原稿快照另开一轮，已有记录保留。",
  ].filter(Boolean);
  $("failed-reason").replaceChildren(reviewNode("strong",title),advice);
  $("failed-progress").textContent = facts.join(" · ");
  $("failed-details").hidden = false;
  $("failed-details").querySelector("div").textContent = details.join("\n");
}

function materialSummary(task) {
  const m = task?.materials;
  if (!m?.main) return "";
  const cov = task.coverage?.materials;
  if (m.count === 1 && m.files?.length === 1 && task.archive?.materials) return "单份报告";
  const source = {folder:"文件夹",files:"多选文件",zip:"ZIP"}[m.kind] || "材料";
  const refs = m.files?.filter(f => f.path !== m.main).length || 0;
  const scope = Number.isInteger(cov?.checked) && Number.isInteger(cov.total) && cov.total > 0 ?
    "已核对 " + cov.checked + " / " + cov.total + " 份佐证" : "佐证 " + refs + " 份";
  return [source, m.count > 1 ? "本组第 " + m.index + " / " + m.count + " 份报告" : "",
    scope, cov?.limited?.length ? "受限 " + cov.limited.length + " 项" : ""].filter(Boolean).join(" · ");
}

function renderMaterialCoverage(panel,task) {
  ComparisonReview.link($(panel.id === "results-materials" ? "results-comparison" : "status-comparison"),task);
  const m = task?.materials;
  panel.hidden = !m?.main;
  const summary = panel.querySelector("summary");
  const body = panel.querySelector("div");
  if (panel.hidden) {
    panel.open = false;
    body.textContent = summary.textContent = "";
    return;
  }
  const cov = task.coverage?.materials;
  const byPath = new Map((cov?.files || []).map(f => [f.path,f]));
  const details = ["主报告 · " + m.main];
  if (m.count > 1 && !task.comparisonId) details.push(comparisonNote(task));
  const totals = [Number.isInteger(cov?.rows) ? "读取佐证 " + cov.rows + " 行" : "",
    Number.isInteger(cov?.pairs) ? "本机核对发现 " + cov.pairs + " 项差异" : "",
    Number.isInteger(cov?.modelExcerpts) ? "AI 复核选用 " + cov.modelExcerpts + " 条摘录" : ""];
  if (totals.some(Boolean)) details.push(totals.filter(Boolean).join(" · "));
  if (cov?.gapChecks) {
    const labels = {attachmentExplained:"佐证已说明", notFound:"所选范围未见", conflict:"材料冲突", limited:"受限待核"};
    const items = Object.entries(labels).filter(([key]) => cov.gapChecks[key] > 0)
      .map(([key,label]) => label + " " + cov.gapChecks[key] + " 项");
    if (items.length) details.push("专业说明核对 · " + items.join(" · "));
  }
  for (const file of m.files || []) {
    const saved = byPath.get(file.path);
    if (file.path !== m.main) details.push(["佐证",file.path,
      Number.isInteger(saved?.rows) ? "读取 " + saved.rows + " 行" : "",
      saved?.limited ? "受限" : ""].filter(Boolean).join(" · "));
  }
  const limits = task.coverage?.materials?.limited || [];
  panel.classList.toggle("limited",limits.length > 0);
  for (const item of limits) details.push("受限 · " + [item.path,item.reason].filter(Boolean).join(" · "));
  if (m.count > 1 && m.groupId) {
    // 复审保留原材料的组号与序号。按首次提交的任务统计本批进度。
    const rows = new Map();
    for (const row of historyRows) {
      if (row.projectId === task.projectId && row.materials?.groupId === m.groupId)
        rows.set(row.materials.index,row);
    }
    if (!rows.has(m.index) || rows.get(m.index).taskId === task.taskId) rows.set(m.index,task);
    details.push("", "本组进度 · 可在审查历史查看每份报告");
    for (const [index,row] of [...rows].sort(([a],[b]) => a-b))
      details.push(index + ". " + historyStatus(row) + " · " + row.materials.main);
  }
  const text = details.join("\n");
  if (body.textContent !== text) body.textContent = text;
  summary.textContent = materialSummary(task) + " · 查看来源";
}

function comparisonNote(task) {
  return task.comparisonUnavailable ? "主报告互查 · 本组成员已删除，互查暂不可用" : "主报告互查 · 本稿本轮未开启";
}

function sameMaterials(a,b) {
  if (!a?.materials && !b?.materials) return true;
  return !!a?.materials?.fingerprint && a.materials.main === b?.materials?.main &&
    a.materials.fingerprint === b.materials.fingerprint;
}

function renderPartialNote(task) {
  const cov = task.coverage || {};
  const notes = [];
  if (cov.locationMethod === "structural" || cov.structuralIndex) notes.push("按章节和段落定位");
  else if (cov.totalPageCount) notes.push("共 " + cov.totalPageCount + " 页");
  if (cov.okPageCount != null && !cov.structuralIndex) notes.push("完整读取 " + cov.okPageCount + " 页");
  const warning = reviewWarning(task);
  if (warning) notes.push(warning);
  else {
    for (const page of cov.restrictedPages || []) {
      const reasons = (page.reasons || []).map(r => r.reason || r).join("、");
      notes.push("第 " + page.pageNo + " 页受限" + (reasons ? "（" + reasons + "）" : ""));
    }
    for (const unit of cov.restrictedUnits || []) notes.push(unit.reason || unit.unitId + " 未完成");
  }
  $("partial-note").textContent = notes.join("。") || "存在受限范围，请打开本次清单查看详情。";
}

function chapterSummary(coverage,summary) {
  const groups = coverage?.chapterReview;
  if (!groups) return "";
  return [["text","文字"],["semantic","AI 语义"]].flatMap(([key,label])=>{
    if (key === "semantic" && summary) return [];
    const group = groups[key];
    if (!group || !group.total) return [];
    const completed = group.completed || 0;
    return [label + " " + completed + "/" + group.total + " 组" +
        (group.reused ? "（复用 " + group.reused + " 组）" : "") +
        (group.restricted ? "，受限 " + group.restricted + " 组" : "")];
  }).join(" · ");
}

const VISION_STATES = {pending:"等待复核", running:"复核中", completed:"已完成", partial:"部分完成",
  failed:"复核失败", unavailable:"读图不可用", skipped:"已跳过"};
const VISION_KINDS = {table:"表格", figure:"图形", scan:"扫描页", layout:"版面", restricted:"本机初读受限", text:"文字"};

// Physical PDF page numbers, inclusive. Keep isolated gaps visible even in long reports.
function pageRanges(pages) {
  const numbers = [...new Set(pages)].filter(n => Number.isInteger(n) && n > 0).sort((a,b) => a - b);
  const ranges = [];
  for (let i = 0; i < numbers.length; i++) {
    const start = numbers[i];
    while (numbers[i+1] === numbers[i] + 1) i++;
    ranges.push(numbers[i] === start ? start : start + "–" + numbers[i]);
  }
  return ranges.length ? "第 " + ranges.join("、") + " 页" : "";
}

function visionSummary(task) {
  const vision = task.coverage?.pdfVision;
  if (!vision?.enabled && !(task.pdfVision === true && vision?.status === "unavailable")) return "";
  const planned = vision.plannedPages?.length;
  const active = ["pending","running"].includes(vision.status);
  const phase = active && ["interrupted","failed"].includes(task.status) ?
    STATUS_LABELS[task.status] : VISION_STATES[vision.status];
  const textGaps = !active && vision.unreviewedTextPages?.length;
  const imageProgress = planned ? (active ? "计划读图 " + planned :
    "图页复核 " + (vision.reviewedPages?.length || 0) + "/" + planned) + " 页" :
    vision.status === "completed" ? "无待读图页" : "";
  return ["图文复核", phase,
    active && vision.plannedReadBatches ? "转录 " + (vision.readBatches || 0) + "/" + vision.plannedReadBatches + " 批" : "",
    vision.textBatches ? "文字 " + (vision.coveredTextBatches || 0) + "/" + vision.textBatches + " 批" +
      (textGaps ? "（" + textGaps + " 页未查全）" : "") : "",
    imageProgress,
    (active || vision.estimatedCalls > savedPlan(task).modelCallLimit) && vision.estimatedCalls ?
      "预计 " + vision.estimatedCalls + " 次" : "",
    "上限 " + savedPlan(task).modelCallLimit + " 次"].filter(Boolean).join(" · ");
}

function recordedPages(task) {
  return (task.coverage?.pdfVision?.details || []).filter(d => Number.isInteger(d.page) && d.page > 0 && d.blocks > 0)
    .sort((a,b) => a.page - b.page);
}

function renderVisionCoverage(panel, task) {
  const vision = task.coverage?.pdfVision;
  const summary = visionSummary(task);
  panel.hidden = !summary;
  if (panel.id === "results-vision") {
    $("vision-report").hidden = !summary;
    $("btn-vision-records").hidden = !summary || !recordedPages(task).length;
  }
  if (!summary || panel.dataset.task !== task.taskId) {
    panel.open = false;
    panel.dataset.task = task.taskId;
    panel.querySelector("div").replaceChildren();
  }
  const heading = panel.querySelector("summary");
  if (heading.textContent !== summary) heading.textContent = summary;
  if (!summary) return;
  const over = vision.estimatedCalls > savedPlan(task).modelCallLimit;
  const limited = ["partial","failed","unavailable"].includes(vision.status);
  panel.classList.toggle("limited", limited || (over && vision.status !== "completed"));
  const calls = task.coverage.modelReview?.calls;
  const lines = [[vision.totalPages ? "原稿共 " + vision.totalPages + " 页" : "",
    calls != null ? "本轮已计 " + calls + " 次" : "",
    vision.calls != null ? "其中图文 " + vision.calls + " 次" : ""].filter(Boolean).join(" · ")];
  if (calls != null) lines.push("次数含预留和自动补查，核实范围以实际收到的结果为准。");
  const active = ["pending","running"].includes(vision.status);
  if (over && active) lines.push("预计请求数超过上限，部分内容可能未覆盖。");
  if (vision.reason) lines.push(vision.reason);
  for (const [label, pages] of [[active ? "文字待查" : "文字未查全",vision.unreviewedTextPages],
    [active ? "图页待复核" : "图页未查全",vision.unreviewedPages],
    ["图页复核失败",vision.failedPages],["已完成图页复核",vision.reviewedPages],
    ["已返回转录记录",vision.transcribedPages],["计划读图",vision.plannedPages]]) {
    if (pages?.length) lines.push(label + " · " + pageRanges(pages));
  }
  // Group pages with the same checks and outcome so repetitive failures stay compact.
  const groups = new Map();
  for (const detail of vision.details || []) {
    const kinds = (detail.kinds || []).map(k => VISION_KINDS[k]).filter(Boolean).join("、");
    const key = [kinds, VISION_STATES[detail.status], detail.reason].filter(Boolean).join(" · ");
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(detail.page);
  }
  for (const [description, pages] of groups) lines.push(pageRanges(pages) + " · " + description);
  const text = lines.filter(Boolean).join("\n");
  const detail = panel.querySelector("div");
  if (detail.textContent !== text) detail.textContent = text;
}

/* ---- 重试与恢复（BE06：POST /api/reviews/start 与 /resume） ---- */
async function retryReview(event) {
  const task = state.currentTask;
  if (!task || task.status !== "failed" || state.submitting) return;
  if (!hasModel()) { openSettings(); return; }
  const modelConfigId = state.modelConfigId;
  const projectId = state.projectId;
  const plan = reviewPlan(task, profile);
  if (event?.detail > 1) return;
  if (task.modelConfigId !== modelConfigId && (retryConfirmation?.task !== task ||
      retryConfirmation.id !== modelConfigId || retryConfirmation.modelCallLimit !== plan.modelCallLimit ||
      retryConfirmation.pdfVision !== plan.pdfVision)) {
    renderRetryTarget(true);
    $("btn-cancel-retry").focus();
    return;
  }
  renderRetryTarget();
  if (task.retryModel !== modelConfigId || task.retryLimit !== plan.modelCallLimit || task.retryVision !== plan.pdfVision) {
    task.retryRequest = "retry-" + crypto.randomUUID();
    task.retryModel = modelConfigId;
    task.retryLimit = plan.modelCallLimit;
    task.retryVision = plan.pdfVision;
  }
  setSubmitting(true);
  $("btn-cancel").disabled = $("btn-reselect").disabled = true;
  $("btn-retry").disabled = true;
  $("retry-error").hidden = true;
  clearMessage();
  let accepted;
  try {
    const res = await Api.retryReview({projectId, modelConfigId, ...plan, taskId: task.taskId,
                                       requestId: task.retryRequest});
    if (state.currentTask !== task || state.projectId !== projectId) return;
    if (!res.ok || !res.data || res.data.modelConfigId !== modelConfigId || res.data.projectId !== projectId ||
        !matchesPlan(res.data, plan) || !sameMaterials(task,res.data)) {
      $("retry-error").hidden = false;
      $("retry-error").textContent = "重试任务未确认，请检查本机服务并在审查历史中核对。";
      return;
    }
    accepted = res.data;
  } finally {
    setSubmitting(false);
    $("btn-cancel").disabled = $("btn-reselect").disabled = false;
    $("btn-retry").disabled = false;
  }
  if (accepted) await enterTask(accepted, {start:true,event});
}

function pauseReview() {
  return PapercheckActivity.pause(state.currentTask);
}

async function resumeReview(event) {
  const task = state.currentTask;
  if (!task || task.status !== "interrupted" || $("btn-resume").disabled) return;
  if (task.modelConfigId === "rules-only") {
    $("interrupted-reason").textContent = "该任务创建于旧版本。请重新选择文件，并配置 AI 开始新审查。";
    return;
  }
  const original = task.modelIdentity;
  if (!hasModel() || (task.pdfVision === true && profile.imageSupported !== true) ||
      (original?.host && (original.host !== profile.host || original.model !== profile.model))) {
    $("interrupted-reason").textContent = "请先在模型设置中选择与原任务相同的服务和模型，再继续本轮审查。";
    openSettings();
    return;
  }
  return PapercheckActivity.observe(task,{modelId:state.modelConfigId,event});
}

function clearCurrentReview() {
  state.currentTask = null;
  resetTierCache();
  if (state.export.busy) cancelExport();
  closeExportPanel();
  if (state.evidence.open) closeEvidence();
}

function cancelAndReturn() {
  clearCurrentReview();
  setPage("home");
  refreshHistory();
  clearMessage();
}

const TIER_NAMES = { relaxed: "宽松", standard: "标准", strict: "严格" };
const categoryLabel = key => ({I01:"图形疑似复用",I02:"表内数据重复",AI31:"跨文件核对",
  "MATERIAL-VALUE":"跨文件核对","MODEL-MATERIAL":"跨文件核对"})[key] || key || "";
const crossFile = f => ["MATERIAL-VALUE","MODEL-MATERIAL"].includes(f.ruleId) ||
  f.directions?.includes("AI31") || f.related?.some(r => r.locator === "material");

async function viewResults(options = {}) {
  const task = state.currentTask;
  if (!task?.resultId) {
    showMessage("error", "本轮尚无已保存的清单，请重开任务查看状态。");
    return;
  }
  if (!options.keepTier) state.currentTier = $("tier-select").value || DEFAULT_TIER;
  $("tier-select").value = state.currentTier;
  await switchTier(state.currentTier,true);
}
/* 应用筛选并渲染 */
function applyFilters() {
  let visible = state.allFindings;
  const category = $("category-select");
  const choices = [...new Set(state.allFindings.map(f => f.category).filter(Boolean))];
  if (!choices.includes(state.filters.category)) state.filters.category = null;
  category.replaceChildren(new Option("所有类别", ""), ...choices.map(value => new Option(categoryLabel(value), value)));
  category.value = state.filters.category || "";

  // 等级临时筛选（只影响屏幕可见行）
  if (state.filters.severity) {
    visible = visible.filter((f) => f.severity === state.filters.severity);
  }

  // 类别临时筛选
  if (state.filters.category) {
    visible = visible.filter((f) => f.category === state.filters.category);
  }
  const skill = state.filters.skill;
  $("filter-skill").hidden = !skill;
  if (skill) {
    visible = visible.filter(f => belongsToSkill(f, skill));
    $("filter-skill").textContent = skill.name + " ×";
    $("filter-skill").title = "清除“" + skill.name + "”筛选";
  }

  state.tierFindings = visible;
  renderFindings(visible);
  renderResultsMeta();
  renderFilterStatus(visible.length);
}

// 失败记录和部分结果共用同一组本机回执。只读取数字与状态，逐批错误正文保持在服务端。
function reviewGaps(task) {
  const cov = task.coverage || {}, summary = task.reviewSummary;
  const receipts = cov.chapterReview?.semantic?.receipts;
  if (!Array.isArray(receipts) || summary?.legacy && !summary.coverageLimited) return [];
  const label = summary?.unitLabel === "章节" || cov.structuralIndex || task.format === "docx" ? "章" : "页";
  const status = {failed:"未获得有效返回",skipped:"已跳过",partial:"部分内容待核实"};
  return receipts.flatMap((row,i) => {
    if (!row || !Object.hasOwn(status,row.status) || (summary?.legacy && row.status === "partial")) return [];
    const position = knownCount(row.start) && row.start > 0 && knownCount(row.end) && row.end >= row.start ?
      "（第 " + row.start + (row.end === row.start ? "" : "–" + row.end) + " " + label + "）" : "";
    return ["正文第 " + (i+1) + " 批" + position + " · " + status[row.status]];
  });
}

function reviewBatchDetails(summary) {
  if (!summary) return [];
  const batch = (label,value) => knownCount(value) ? label + " " + value + " 批" : "";
  const units = reviewUnits(summary);
  return [
    [batch("正文计划",summary.planned),batch("已发起",summary.submittedBatches),
      batch("有效返回",summary.returnedBatches),batch("失败",summary.failedBatches),
      batch("跳过",summary.skippedBatches)].filter(Boolean).join(" · "),
    [units("发起复核",summary.submittedUnits),units("返回覆盖",summary.reviewedUnits),
      knownCount(summary.attempts) ? "正文请求 " + summary.attempts + " 次（含重试）" : ""].filter(Boolean).join(" · "),
  ].filter(Boolean);
}

function reviewUnits(summary) {
  const label = summary.unitLabel === "章节" ? "个章节" : summary.unitLabel === "页" ? "页" : "";
  return (prefix,count,ratio = true) => label && knownCount(count) ? prefix + " " + count +
    (ratio && knownCount(summary.totalUnits) ? " / " + summary.totalUnits : "") + " " + label : "";
}

function reviewWarning(task) {
  const summary = task.reviewSummary;
  if (summary?.legacy && summary.coverageLimited === false && !ProgressView.limited(task)) return "";
  const diagnosis = task.coverage?.modelReview?.diagnostic;
  let notes = (task.restrictedNote || "").split("；").filter(Boolean);
  if (diagnosis?.title && diagnosis.advice) {
    notes = notes.filter(note => !/^模型复核受限[：:]/.test(note));
    notes.push(diagnosis.title + diagnosis.advice);
  }
  const gaps = reviewGaps(task);
  if (gaps.length && diagnosis) {
    notes.push(...gaps.slice(0,2));
    if (gaps.length > 2) notes.push("其他 " + (gaps.length-2) + " 批请查看核验详情");
  }
  if (!notes.length && summary?.coverageLimited) {
    if (summary.failedBatches) notes.push("正文 " + summary.failedBatches + " 批未获得有效结果");
    if (summary.skippedBatches) notes.push("正文 " + summary.skippedBatches + " 批已跳过");
  }
  return notes.join("；");
}

function renderReviewSummary(task,tier) {
  const summary = task?.reviewSummary;
  const panel = $("review-summary"), formal = $("formal-sources");
  const details = $("review-details"), button = $("triage-open");
  panel.hidden = !summary;
  if (!summary) {
    formal.hidden = button.hidden = details.hidden = true;
    button.title = "";
    $("review-breakdown").setAttribute("aria-expanded","false");
    for (const id of ["review-range","review-candidates","review-details","formal-sources"]) $(id).replaceChildren();
    return;
  }
  const {planned,submittedBatches,returnedBatches,submittedUnits,reviewedUnits,
    returned,admitted,pending,rejected,formalAI,formalLocal,formalJoint} = summary;
  const units = reviewUnits(summary);
  const batches = (label,count) => knownCount(count) ? label + " " + count +
    (knownCount(planned) ? " / " + planned : "") + " 批" : "";
  const submitted = units("已发起",submittedUnits) || batches("已发起",submittedBatches);
  const range = [!knownCount(submittedUnits) && !knownCount(reviewedUnits) ? units("共",summary.totalUnits,false) : "",
    submitted, batches("有效返回",returnedBatches),
    !submitted || submittedUnits !== reviewedUnits ? units("已覆盖",reviewedUnits) : "",
    summary.failedBatches > 0 ? "失败 " + summary.failedBatches + " 批" : "",
    summary.skippedBatches > 0 ? "跳过 " + summary.skippedBatches + " 批" : ""].filter(Boolean);
  const count = (label,value) => knownCount(value) ? label + " " + value + " 条" : "";
  const tally = [count("返回",returned),count("初核通过",admitted),count("转人工",pending),count("过滤",rejected)];
  if (summary.legacy) tally.push("旧版未保存候选明细");
  const line = (id,label,parts) => {
    const contents = parts.filter(Boolean).join(" · ");
    $(id).hidden = !contents;
    $(id).replaceChildren(reviewNode("strong",label),contents);
  };
  line("review-range","正文复核",range);
  line("review-candidates","AI 候选",tally);
  button.hidden = summary.legacy || !(pending > 0);
  if (!button.hidden) button.title = "本轮转入 " + pending + " 条，含已处理的候选，可按状态单独导出";
  formal.hidden = ![formalAI,formalLocal,formalJoint].every(knownCount);
  formal.textContent = formal.hidden ? "" : ["清单来源", count("AI",formalAI),
    count("本地规则",formalLocal),count("共同命中",formalJoint)].join(" · ");
  const facts = [...reviewBatchDetails(summary),...reviewGaps(task)];
  if (summary.legacy && !knownCount(returnedBatches)) facts.push("旧版未记录正文批次的有效返回数。");
  if (summary.legacy && knownCount(summary.totalUnits) && !knownCount(reviewedUnits))
    facts.push("旧版未记录逐" + (summary.unitLabel === "章节" ? "章" : "页") + "复核范围，以上总数来自稿件。");
  if (knownCount(admitted)) facts.push("初核通过的候选会与本地规则意见合并。清单来源按" + tier + "档逐条统计，共同命中单独计数。");
  if (pending > 0) facts.push("转人工共 " + pending + " 条，含已处理的候选。人工核实记录随本轮保存，单独导出。");
  if (rejected > 0) {
    facts.push("过滤 " + rejected + " 条，仅保留" + (summary.exclusions?.length ? "原因统计。" : "数量统计。"));
    for (const item of summary.exclusions || []) {
      if (item?.reason && knownCount(item.count)) facts.push(item.reason + " · " + item.count + " 条");
    }
  }
  details.textContent = facts.join("\n");
  $("review-breakdown").hidden = !facts.length;
  panel.hidden = $("review-range").hidden && $("review-candidates").hidden;
}

/* 渲染结果元信息（表头：文件名、版本、档位、范围、计数）。
 * FE10：检查范围与受限说明优先取 BE13 返回的 header（checkedScope/restrictedNote）。 */
function renderResultsMeta() {
  const task = state.currentTask || {};
  const tierName = TIER_NAMES[state.currentTier] || state.currentTier;
  const errCount = state.allFindings.filter((f) => f.severity === "Error").length;
  const warnCount = state.allFindings.filter((f) => f.severity === "Warning").length;

  $("results-file").textContent = task.materials?.main || (state.resultHeader && state.resultHeader.originalName)
    || task.originalName || "(未命名稿件)";
  $("results-file").title = $("results-file").textContent;
  $("results-version").textContent = "版本 " + (task.documentVersion || "").slice(-8);
  $("results-version").title = task.documentVersion || "";
  $("results-count").textContent =
    `${tierName}档 ${errCount + warnCount} 条（Error ${errCount} / Warning ${warnCount}）`;

  const header = state.resultHeader || {};
  const cov = (header.checkedScope && typeof header.checkedScope === "object")
    ? header.checkedScope
    : (task.coverage || {});
  let scope = "";

  if (cov.locationMethod === "structural" || cov.structuralIndex || task.format === "docx") {
    const count = cov.structuralIndex?.sectionCount;
    scope += count ? "共 " + count + " 个章节（按段落定位）" : "按章节和段落定位";
    if (cov.fixedPreviewPageCount) scope += " · 固定预览 " + cov.fixedPreviewPageCount + " 页";
  } else if (cov.totalPages || cov.totalPageCount || cov.pdfVision?.totalPages) {
    scope += `共 ${cov.totalPages || cov.totalPageCount || cov.pdfVision.totalPages} 页`;
  }
  else if (cov.totalUnits) scope += `共 ${cov.totalUnits} 个检查单元`;
  else scope += "全文";
  const limited = cov.restrictedPageCount || cov.restricted?.length;
  if (limited) scope += "，受限 " + limited + " 处";
  const chapters = chapterSummary(cov,task.reviewSummary);
  if (chapters) scope += " · " + chapters;
  if (cov.discipline?.label) scope += " · " + cov.discipline.label;
  $("results-scope").textContent = scope;
  const model = cov.modelReview;
  const modes = {disabled: "旧版记录 · AI 未参与", completed: "本地规则 + AI",
    partial: cov.pdfVision?.enabled ? "AI 图文审稿部分受限" : "AI 语义审稿部分受限", failed: "AI 审稿失败，保留规则结果"};
  const reviewed = task.reviewSummary && (model?.status === "completed" ||
    (task.reviewSummary.legacy && model?.status === "partial" && !ProgressView.limited(task)));
  const mode = reviewed ? "AI 已复核" : modes[model?.status] || "历史记录";
  $("review-mode").textContent = [mode,
    model?.status === "disabled" ? "" : taskModelLabel(task),
    model?.calls ? "已计 " + model.calls + " 次" : ""].filter(Boolean).join(" · ");
  renderReviewSummary(task,tierName);
  renderVisionCoverage($("results-vision"), task);
  renderMaterialCoverage($("results-materials"),task);
  Archive.render($("results-archive"),task);

  // 受限说明（coverage-note）：BE13 restrictedNote 优先，其次 coverage.restricted 明细
  const noteEl = $("coverage-note");
  const restricted = cov.restricted || [];
  const restrictedNote = reviewWarning(task);
  if (restrictedNote || restricted.length) {
    noteEl.hidden = false;
    let text = restrictedNote ? "受限说明：" + restrictedNote : "受限范围：";
    if (restricted.length && !restrictedNote) {
      text += restricted.map((r) => {
        let s = "";
        if (r.page) s += `第 ${r.page} 页`;
        if (r.unitId) s += (s ? " " : "") + r.unitId;
        if (r.area) s += ` ${r.area}`;
        if (r.reason) s += `（${r.reason}）`;
        return s;
      }).join("、");
    }
    noteEl.textContent = text;
  } else {
    noteEl.hidden = true;
    noteEl.textContent = "";
  }
}

/* 渲染筛选状态 */
function renderFilterStatus(visibleCount) {
  const total = state.allFindings.length;
  const statusEl = $("filter-status");
  if (state.filters.severity || state.filters.category || state.filters.skill) {
    statusEl.textContent = `本档 ${total} 条，当前显示 ${visibleCount} 条`;
    if (visibleCount === 0) {
      statusEl.textContent += " · 无匹配结果，请清空筛选";
    }
  } else {
    statusEl.textContent = "";
  }

  // 更新筛选按钮状态
  document.querySelectorAll(".filter-btn[data-severity]").forEach((btn) => {
    const active = state.filters.severity === btn.dataset.severity;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-pressed", String(active));
  });
}

/* 只标出检查器已给出的唯一数字。忽略不同单位、重复值和编号内的数字。 */
function putExcerpt(container, ref, text) {
  text = String(text ?? "");
  const note = String(ref?.note || "");
  const target = String(ref?.checkedValue || "").match(/^\s*(-?\d+(?:,\d{3})*(?:\.\d+)?%?)(?![\d.eE])/)
    || note.match(/=\s*(-?\d+(?:\.\d+)?%?)(?=\s*(?:$|[；;]))/);
  if (!target || !text) { container.textContent = text; return; }
  const clean = value => value.replaceAll(",", "").replace(/(\.\d*?)0+(?=%?$)/, "$1").replace(/\.(?=%?$)/,"");
  const wanted = clean(target[1]);
  let match = null;
  for (const token of text.matchAll(/-?\d+(?:,\d{3})*(?:\.\d+)?%?/g)) {
    if (clean(token[0]) !== wanted) continue;
    const prev = text[token.index - 1] || "";
    const next = text[token.index + token[0].length] || "";
    if (/[A-Za-z\d_.]/.test(prev) || /[A-Za-z\d_]/.test(next)) continue;
    if (match) { container.textContent = text; return; }
    match = token;
  }
  if (!match) { container.textContent = text; return; }
  const highlighted = document.createElement("mark");
  highlighted.textContent = match[0];
  container.append(text.slice(0,match.index), highlighted, text.slice(match.index+match[0].length));
}

/* 渲染清单表格 */
function renderFindings(findings) {
  const tbody = $("findings-body");
  const emptyDiv = $("findings-empty");
  tbody.innerHTML = "";

  // 服务端返回顺序即编号顺序（BE07 按主位置排序后编号），前端不再重排。
  const sorted = findings;

  if (sorted.length === 0) {
    emptyDiv.hidden = false;
    emptyDiv.textContent = state.allFindings.length === 0
      ? "本档零条发现。检查范围与表头保留如上。"
      : "当前筛选无匹配结果。请清空筛选后查看全部。";
    return;
  }
  emptyDiv.hidden = true;

  for (const f of sorted) {
    const tr = document.createElement("tr");

    // 序号
    const tdId = document.createElement("td");
    tdId.className = "col-id";
    tdId.textContent = f.id;
    tr.appendChild(tdId);

    // 等级（文字 + 颜色）
    const tdSev = document.createElement("td");
    tdSev.className = "col-severity";
    const sevSpan = document.createElement("span");
    sevSpan.className = "severity-tag " + (f.severity === "Error" ? "sev-error" : "sev-warning");
    sevSpan.textContent = f.severity;
    tdSev.appendChild(sevSpan);
    tr.appendChild(tdSev);

    // 问题类别
    const tdCat = document.createElement("td");
    tdCat.className = "col-category";
    tdCat.textContent = categoryLabel(f.category);
    const readImage = f.ruleId === "MODEL-PDF-VISION" || f.source?.extractedBy === "vision" ||
      f.related?.some(r => r.extractedBy === "vision");
    if (crossFile(f) || readImage || f.directions?.includes("semantic")) {
      const badge = document.createElement("small");
      badge.className = "source-kind";
      badge.textContent = crossFile(f) ?
        (f.ruleId === "MODEL-MATERIAL" || f.directions?.includes("semantic") ? "跨文件核对 · AI" : "跨文件核对 · 本机") :
        readImage ? "AI 读图" : f.directions.length === 1 ? "AI 语义审稿" : "AI 与规则";
      tdCat.appendChild(badge);
    }
    tr.appendChild(tdCat);

    // 原文位置（FE05：点击打开主位置证据回看）
    const tdSrc = document.createElement("td");
    tdSrc.className = "col-source";
    const srcText = formatSource(f.source);
    if (srcText) {
      const srcLink = document.createElement("button");
      srcLink.type = "button";
      srcLink.className = "loc-link";
      srcLink.textContent = srcText;
      srcLink.title = "点击查看主位置证据";
      srcLink.onclick = () => openEvidence(f.id, "source", 0, srcLink);
      tdSrc.appendChild(srcLink);
    } else {
      tdSrc.textContent = srcText;
    }
    tr.appendChild(tdSrc);

    // 原文摘录
    const tdExc = document.createElement("td");
    tdExc.className = "col-excerpt";
    putExcerpt(tdExc, f.source, f.source?.excerpt || "");
    tr.appendChild(tdExc);

    // 对照位置与内容（FE10：保留所有 related 证据 + checkedScope 已查范围；
    // FE05：每处对照位置可点击打开对照证据回看，多处全部列出）
    const tdRel = document.createElement("td");
    tdRel.className = "col-related";
    (f.related || []).forEach((r, i) => {
      const span = document.createElement("button");
      span.type = "button";
      span.className = "loc-link";
      const position = document.createElement("span");
      position.textContent = formatSource(r);
      span.appendChild(position);
      const quote = r?.excerpt || r?.content;
      if (quote) {
        const excerpt = document.createElement("span");
        excerpt.className = "comparison-quote";
        putExcerpt(excerpt, r, " " + quote);
        span.appendChild(excerpt);
      }
      span.title = "点击查看对照证据";
      span.onclick = () => openEvidence(f.id, "related", i, span);
      tdRel.appendChild(span);
    });
    const scopeText = formatCheckedScope(f.checkedScope);
    if (scopeText) {
      const scopeDiv = document.createElement("div");
      scopeDiv.className = "checked-scope";
      scopeDiv.textContent = "已查范围：" + scopeText;
      tdRel.appendChild(scopeDiv);
    }
    tr.appendChild(tdRel);

    // 判断依据（FE10：reason + references 国内依据/国际补充依据标注，同项多份指南逐份列出）
    const tdReason = document.createElement("td");
    tdReason.className = "col-reason";
    if (f.reason) tdReason.textContent = f.reason;
    for (const ref of (f.references || [])) {
      const div = document.createElement("div");
      const tag = document.createElement("span");
      const domestic = ref.kind === "domestic";
      tag.className = "ref-tag " + (domestic ? "ref-domestic" : "ref-intl");
      tag.textContent = domestic ? "国内依据" : "国际补充依据";
      div.appendChild(tag);
      div.appendChild(document.createTextNode(" "
        + (ref.title || "")
        + (ref.version ? " · " + ref.version : "")
        + (ref.section ? " · " + ref.section : "")
        + (ref.relevance ? " · " + ref.relevance : "")));
      tdReason.appendChild(div);
    }
    tr.appendChild(tdReason);

    tbody.appendChild(tr);
  }
}

function formatSource(src) {
  if (!src) return "";
  if (src.positionText) return src.positionText;
  if (src.materialPath) return [src.materialPath,src.materialPosition].filter(Boolean).join(" · ");
  if (src.display) return src.display;
  const suffix = src.extractedBy === "vision" ? " · 请对照原图" : "";
  const parts = [];
  if (src.section || src.sectionNo) parts.push(src.section || ("第 " + src.sectionNo + " 章"));
  if (src.paragraph || src.paragraphNo) parts.push("第 " + (src.paragraph || src.paragraphNo) + " 段");
  if (src.pageNo || (src.page && !src.sectionNo && !src.paragraphNo)) parts.push("第 " + (src.pageNo || src.page) + " 页");
  if (src.readingParagraph) parts.push("页内识别第 " + src.readingParagraph + " 段");
  if (src.lineNo || (src.line && !src.sectionNo && !src.paragraphNo && !src.tableNo)) parts.push("第 " + (src.lineNo || src.line) + " 行");
  if (src.tableNo) {
    parts.push("表 " + (src.tableLabel || src.tableNo));
    if (src.row != null && src.col != null) parts.push("第 " + (src.row+1) + " 行第 " + (src.col+1) + " 列");
    if (src.rowLabel) parts.push("“" + src.rowLabel + "”行");
    if (src.columnLabel) parts.push("“" + src.columnLabel + "”列");
  }
  if (src.figureNo) parts.push("图 " + (src.figureLabel || src.figureNo));
  if (src.axis) parts.push(src.axis === "x" ? "横轴" : "纵轴");
  if (src.footnoteNo) parts.push("脚注 " + src.footnoteNo);
  if (src.preview) {
    const p = src.preview;
    parts.push("固定预览第 " + p.page + " 页第 " + p.line + " 行"
      + (p.endPage ? "至第 " + p.endPage + " 页第 " + p.endLine + " 行" : ""));
  }
  if (src.extractedBy === "ocr") parts.push("图像识别");
  if (src.table) parts.push(src.table);
  if (src.figure) parts.push(src.figure);
  return (parts.join(" ") || src.displayText || "回看原文") + suffix;
}

/* checkedScope 展示（FE10）：兼容字符串与数组两种形态 */
function formatCheckedScope(scope) {
  if (!scope) return "";
  if (Array.isArray(scope)) return scope.filter(Boolean).join("、");
  return String(scope);
}

/* ---- 切换档位（FE10：即时切档，复用已存结果，调用增量零） ---- */
let tierSwitchSeq = 0;

async function switchTier(tier, opening = false) {
  const seq = ++tierSwitchSeq;
  const task = state.currentTask;
  if (!task?.resultId) return;
  TriageReview.close();
  setResultsLoading(true);
  if (state.evidence.open) closeEvidence();
  if (state.export.open && !state.export.busy) closeExportPanel();
  let data = state.allTierFindings[tier];
  if (!data) {
    const archive = task.archive;
    const directory = ProjectDirectory.directory();
    if (!opening) $("results-count").textContent = "正在读取" + TIER_NAMES[tier] + "档清单…";
    const res = await Api.getResults(task.taskId, task.resultId, tier, state.projectId);
    if (seq !== tierSwitchSeq || state.currentTask !== task) return;
    if (opening) PapercheckActivity.loadingResult(task,false);
    if (!res.ok || !Array.isArray(res.data?.findings) || res.data.header?.tier !== tier
        || (res.data.status && res.data.status !== task.status)
        || (res.data.findingsCount != null && res.data.findingsCount !== res.data.findings.length)
        || res.data.taskId !== task.taskId || res.data.resultId !== task.resultId
        || res.data.documentVersion !== task.documentVersion || res.data.projectId !== state.projectId
        || (task.materials && res.data.materials && !sameMaterials(task,res.data))) {
      $("tier-select").value = state.currentTier;
      if (state.resultHeader) renderResultsMeta();
      showMessage("error", res.error?.message || "清单版本未匹配，请从本项目的历史记录重开。");
      setResultsLoading(false);
      if (!state.resultHeader && !state.history.open) {
        $("results-panel").hidden = true;
        PapercheckActivity.loadingResult(task,false,true);
        showTask(task);
      }
      return;
    }
    data = state.allTierFindings[tier] = res.data;
    if (task.archive === archive && directory === ProjectDirectory.directory()) {
      task.archive = data.archive || data.header.archive || archive;
    }
  }
  if (opening && !state.history.open) setPage("results");
  state.currentResultId = task.resultId;
  task.coverage = data.header.checkedScope;
  task.reviewSummary = data.reviewSummary;
  task.progress = data.progress || task.progress;
  task.modelIdentity = data.modelIdentity || data.header.modelIdentity || task.modelIdentity;
  task.modelConfigId = data.modelConfigId || task.modelConfigId;
  task.materials = data.materials || data.header.materials || task.materials;
  task.restrictedNote = data.header.restrictedNote;
  state.currentTier = tier;
  state.allFindings = data.findings;
  state.resultHeader = data.header;
  setResultsLoading(false);
  OfficePreview.results(task);
  applyFilters();
  updateRounds();
  if (document.body.dataset.page === "results") PapercheckActivity.presented(task);
}

/* ---- 切换档位入口（tier-select change） ---- */
function changeTier() {
  const tier = $("tier-select").value || DEFAULT_TIER;
  switchTier(tier);
}

/* 新任务/重开任务时清空三档缓存与筛选（避免跨任务串档） */
function setResultsLoading(busy) {
  $("results-panel").setAttribute("aria-busy", String(busy));
  for (const id of ["btn-export-excel","btn-export-word","btn-recheck","btn-vision-records","btn-result-skills","filter-skill","filter-error","filter-warning","filter-clear","category-select","results-office","results-office-file","triage-open","review-breakdown"]) {
    $(id).disabled = busy || !state.resultHeader;
  }
}

function resetTierCache() {
  ++tierSwitchSeq;
  TriageReview.close();
  renderReviewSummary(null);
  ProgressView.notice(null);
  state.currentTier = DEFAULT_TIER;
  $("tier-select").value = DEFAULT_TIER;
  roundRows = [];
  $("round-select").replaceChildren();
  $("round-select").disabled = true;
  RoundDiff.link($("results-round-diff"),null);
  OfficePreview.results(null);
  state.allFindings = [];
  state.tierFindings = [];
  state.allTierFindings = { relaxed: null, standard: null, strict: null };
  state.currentResultId = null;
  state.resultHeader = null;
  for (const id of ["results-file","results-count","results-version","results-scope","review-mode","coverage-note","filter-status"]) {
    $(id).textContent = "";
  }
  $("findings-empty").hidden = true;
  $("findings-body").replaceChildren();
  $("coverage-note").hidden = true;
  $("vision-report").hidden = true;
  $("results-vision").open = false;
  renderMaterialCoverage($("results-materials"),null);
  renderMaterialCoverage($("status-materials"),null);
  Archive.render($("results-archive"),null);
  Archive.render($("status-archive"),null);
  $("category-select").replaceChildren(new Option("所有类别", ""));
  setResultsLoading(false);
  state.filters = { severity: null, category: null, skill: null };
  $("filter-skill").hidden = true;
}

/* ---- 筛选操作 ---- */
function toggleSeverityFilter(severity) {
  // 点击同一按钮取消筛选，点击不同按钮切换筛选
  state.filters.severity = (state.filters.severity === severity) ? null : severity;
  applyFilters();
}

function clearFilters() {
  state.filters.severity = null;
  state.filters.category = null;
  state.filters.skill = null;
  applyFilters();
}

/* ---- 返回进度 ---- */

function backToStatus() {
  if (state.evidence.open) closeEvidence();
  if (state.export.open) closeExportPanel();
  showTask(state.currentTask);
}

/* 打开当前任务的清单（FE04 入口与轮询终态自动进入共用）。
 * 新任务先清空三档缓存，避免复用上一任务的档位数据；
 * keepCache 用于终态自动进入（缓存本就是本轮数据，直接复用）。 */
async function openResultForTask(options) {
  const opts = options || {};
  if (!opts.keepCache) resetTierCache();
  closeExportPanel();
  // Keep the progress panel until a complete, correctly bound result actually arrives.
  const task = state.currentTask;
  if (!task?.resultId) return;
  PapercheckActivity.loadingResult(task,true);
  if (state.allTierFindings[state.currentTier]) {
    PapercheckActivity.loadingResult(task,false);
  } else if (document.body.dataset.page !== "status") showTask(task);
  else PapercheckActivity.paint();
  refreshHistory();
  $("findings-body").replaceChildren();
  $("findings-empty").hidden = true;
  ProgressView.notice(null);
  await viewResults(opts);
}

/* FE06 导出操作 */
const EXPORT_NAMES = { xlsx: "Excel（.xlsx）", docx: "Word（.docx）" };

function exportDefaultName(fmt) {
  const task = state.currentTask || {};
  const base = (task.originalName || "审查清单").replace(/\.(pdf|docx)$/i, "");
  const ver = (task.documentVersion || "").slice(-6);
  const tier = TIER_NAMES[state.currentTier] || state.currentTier;
  return `${base}-审查清单-${tier}${ver ? "-" + ver : ""}.${fmt}`;
}

/* 打开导出面板。fmt = "xlsx" | "docx"。 */
function openExportPanel(fmt) {
  if (!state.currentTask?.resultId || !state.resultHeader || state.currentResultId !== state.currentTask.resultId) {
    showMessage("warn", "本轮结果还在准备，请等清单显示后再导出。");
    return;
  }
  const ex = state.export;
  if (ex.busy) return;
  if (state.evidence.open) closeEvidence();
  ex.open = true;
  ex.format = fmt;
  // 发起时锁定：四个标识 + 当前档位（后续切档/切项目不影响已发起的导出）
  ex.ids = {
    projectId: state.projectId,
    documentVersion: state.currentTask.documentVersion,
    taskId: state.currentTask.taskId,
    resultId: state.currentResultId || state.currentTask.resultId,
    tier: state.currentTier,
  };
  ex.busy = false;
  ex.lastFailure = null;

  $("export-title").textContent = `导出审查清单 · ${EXPORT_NAMES[fmt]}`;
  $("export-tier-note").textContent =
    `导出${TIER_NAMES[state.currentTier] || state.currentTier}档全部 ${state.allFindings.length} 条`
    + `（Error ${state.allFindings.filter((f) => f.severity === "Error").length}`
    + ` / Warning ${state.allFindings.filter((f) => f.severity === "Warning").length}）。`
    + "临时筛选只影响屏幕，不影响导出内容。";
  $("export-ids-note").textContent =
    taskModelLabel(state.currentTask) + " · " + `任务 ${ex.ids.taskId} · 版本 ${ex.ids.documentVersion} · 结果 ${ex.ids.resultId}`;

  $("export-path").value = exportDefaultName(fmt);
  $("export-path").readOnly = false;
  $("export-status").textContent = "";
  $("export-status").className = "hint";
  $("btn-export-cancel").disabled = false;
  $("btn-export-confirm").disabled = false;
  $("btn-export-confirm").textContent = "开始保存";
  $("export-panel").hidden = false;
  $("export-shade").hidden = false;
  $("sidebar").inert = $("results-panel").inert = true;
  $("export-path").focus();

}

function closeExportPanel() {
  if (state.export.busy) return; // 保存中只能取消，不能直接关闭
  state.export.open = false;
  $("export-panel").hidden = true;
  $("export-shade").hidden = true;
  $("sidebar").inert = state.submitting;
  $("results-panel").inert = false;
}

function setExportBusy(busy) {
  const ex = state.export;
  ex.busy = busy;
  $("btn-export-confirm").disabled = busy;
  $("btn-export-cancel").disabled = false;
  $("btn-export-close").disabled = busy;
  $("export-path").readOnly = busy;
}


async function confirmExport() {
  const ex = state.export;
  if (ex.busy || !ex.ids) return;
  const name = $("export-path").value.trim();
  if (!name || /[\\/]/.test(name) || !name.toLowerCase().endsWith("." + ex.format)) {
    $("export-status").textContent = "请填写带 ." + ex.format + " 后缀的文件名。";
    $("export-status").className = "hint err";
    return;
  }
  const controller = ex.controller = new AbortController();
  setExportBusy(true);
  $("export-status").textContent = "正在生成文件…";
  try {
    const blob = await Api.download(ex.ids, ex.format, controller.signal);
    if (controller.signal.aborted || ex.controller !== controller) return;
    saveDownload(blob,name);
    showMessage("ok", "已生成 " + name + "。");
    setExportBusy(false);
    closeExportPanel();
  } catch (e) {
    if (controller.signal.aborted) return;
    $("export-status").textContent = "下载失败，清单仍可使用。" + e.message;
    $("export-status").className = "hint err";
    $("btn-export-confirm").textContent = "重试下载";
  } finally {
    if (ex.controller === controller) {
      ex.controller = null;
      setExportBusy(false);
    }
  }
}

function cancelExport() {
  state.export.controller?.abort();
  state.export.controller = null;
  setExportBusy(false);
  closeExportPanel();
}

function saveDownload(blob,name) {
  const link = document.createElement("a");
  link.href = URL.createObjectURL(blob);
  link.download = name;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 30000);
}

function closeReviewDialogs() {
  OfficePreview.close();
  TriageReview.close();
  RoundDiff.close();
  ComparisonReview.close();
}

function reviewNode(tag,text = "",style = "") {
  const element = document.createElement(tag);
  element.textContent = text;
  element.className = style;
  return element;
}

// 候选只在打开时按本轮身份读取。状态和导出均锁定反馈版本，与正式清单的档位及筛选分开。
const TriageReview = (() => {
  const el = name => $("triage-" + name);
  const labels = {all:"全部",pending:"待核实",accepted:"已采纳",ignored:"已忽略",falsePositive:"误判"};
  const filters = () => el("filters").querySelectorAll("button");
  const choices = () => el("actions").querySelectorAll("button");
  const node = reviewNode;
  const refs = item => [item.source,...item.related];
  const nonempty = value => typeof value === "string" && value.trim().length > 0;
  const matches = (view,data) => Object.keys(view.ids).every(key => data?.[key] === view.ids[key]);
  const live = view => view && current === view && el("dialog").open && document.body.dataset.page === "results" &&
    state.currentTask === view.task && state.projectId === view.ids.projectId && state.currentResultId === view.ids.resultId &&
    matches(view,state.currentTask);
  let current = null;

  function valid(view,data) {
    if (!matches(view,data) || !knownCount(data.revision) || data.revision < (view.data?.revision || 0) ||
        !Array.isArray(data.items) || data.items.length !== view.task.reviewSummary.pending) return false;
    const ids = new Set();
    return data.items.every(item => {
      if (!item || !nonempty(item.id) || !/^candidate-[1-9]\d*-[1-9]\d*$/.test(item.id) || ids.has(item.id) ||
          ![item.category,item.reason,item.checkReason,item.checkCode].every(nonempty) ||
          !nonempty(item.decision) || !Object.hasOwn(labels,item.decision) ||
          item.decision === "all" || !Array.isArray(item.related)) return false;
      ids.add(item.id);
      return refs(item).every(ref => nonempty(ref?.locationId) && nonempty(ref.excerpt) && nonempty(ref.positionText) &&
        Object.keys(view.ids).every(key => ref[key] == null || ref[key] === view.ids[key]));
    });
  }

  function closeSource() {
    current?.evidence?.abort();
    if (current) current.evidence = null;
    if (el("evidence").open) {
      OfficePreview.close();
      el("evidence").close();
    }
    for (const key of ["evidence-heading","evidence-file","evidence-status","evidence-body"]) el(key).replaceChildren();
    el("previous").onclick = el("next").onclick = null;
  }

  function clearItem() {
    for (const key of ["heading","state","origin","reason","refs"]) el(key).replaceChildren();
    el("check").querySelector("p").textContent = "";
  }

  function clearRows() {
    for (const key of ["list","select","export-note","empty"]) el(key).replaceChildren();
    for (const key of ["toolbar","content","empty","export"]) el(key).hidden = true;
    clearItem();
  }

  function close() {
    if (!current) return;
    closeSource();
    current.controller?.abort();
    current = null;
    if (el("dialog").open) el("dialog").close();
    el("dialog").removeAttribute("aria-busy");
    el("file").textContent = el("status").textContent = "";
    el("error").hidden = true;
    el("error").querySelector("p").textContent = "";
    clearRows();
    if (document.body.dataset.page === "results" && !el("open").hidden) el("open").focus({preventScroll:true});
  }

  function open() {
    const task = state.currentTask;
    if (!task?.reviewSummary?.pending || task.reviewSummary.legacy || task.projectId !== state.projectId ||
        !state.resultHeader || task.resultId !== state.currentResultId || el("open").disabled ||
        state.submitting || state.export.open || current) return;
    if (state.evidence.open) closeEvidence();
    const {projectId,taskId,documentVersion,resultId} = task;
    const ids = {projectId,taskId,documentVersion,resultId};
    if (!Object.values(ids).every(nonempty)) return;
    const view = current = {task,ids,filter:"all",rows:[],index:0};
    el("file").textContent = [$("results-file").textContent,"版本 " + documentVersion.slice(-8),
      localDate(task.createdAt)].join(" · ");
    el("dialog").showModal();
    el("dialog").scrollTop = 0;
    request(view,"list");
  }

  function controls(view) {
    const busy = !!view.controller;
    el("dialog").setAttribute("aria-busy",String(busy));
    for (const button of [...filters(),el("refresh"),el("retry"),el("select")]) button.disabled = busy;
    for (const fmt of ["xlsx","docx"]) el(fmt).disabled = busy || !view.rows.length;
    const decision = view.rows[view.index]?.decision;
    for (const button of choices()) {
      button.disabled = busy || !decision || button.dataset.decision === decision;
      button.hidden = button.dataset.decision === "pending" && decision === "pending";
    }
  }

  function select(view,index,focus = false) {
    if (!live(view) || !view.rows[index]) return;
    if (view.index !== index) el("status").textContent = "";
    const list = el("list");
    const before = list.children[view.index];
    if (before) {
      before.tabIndex = -1;
      before.removeAttribute("aria-current");
    }
    const button = list.children[index], item = view.rows[index];
    view.index = index;
    button.tabIndex = 0;
    button.setAttribute("aria-current","true");
    el("select").selectedIndex = index;
    if (button.offsetWidth) {
      button.scrollIntoView({block:"nearest"});
      if (focus) button.focus({preventScroll:true});
    } else if (focus) el("select").focus();
    const label = labels[item.decision];
    el("heading").textContent = item.number + " · " + categoryLabel(item.category);
    const [,batch,ordinal] = item.id.split("-");
    el("origin").textContent = "模型返回 · 第 " + batch + " 批第 " + ordinal + " 条";
    el("state").textContent = label;
    el("state").className = "badge " + (item.decision === "accepted" ? "completed" :
      item.decision === "pending" ? "partial" : "resolved");
    el("check").querySelector("p").textContent = item.checkReason;
    el("reason").textContent = item.reason;
    const sources = refs(item);
    el("evidence-title").textContent = "原文证据 · " + sources.length + " 处";
    el("refs").replaceChildren(...sources.map((ref,i) => {
      const open = actionButton("","triage-ref",() => evidence(view,item,i));
      open.setAttribute("aria-haspopup","dialog");
      const head = node("span","","row");
      const quote = node("span","","triage-quote");
      putExcerpt(quote,ref,ref.excerpt);
      head.append(node("strong",i ? "对照 " + i : "主位置"),node("span",formatSource(ref)),node("small","查看原文"));
      open.append(head,quote);
      return open;
    }));
    el("scroll").scrollTop = 0;
    controls(view);
  }

  function render(view,focus = false) {
    const old = view.rows[view.index];
    const items = view.data.items.map((item,i) => ({...item,number:String(i+1).padStart(2,"0")}));
    const counts = {all:items.length,pending:0,accepted:0,ignored:0,falsePositive:0};
    for (const item of items) counts[item.decision]++;
    for (const button of filters()) {
      const key = button.dataset.filter;
      button.setAttribute("aria-pressed",String(key === view.filter));
      button.setAttribute("aria-label",labels[key] + " " + counts[key] + " 条");
      button.replaceChildren(node("span",labels[key]),node("span",String(counts[key])));
    }
    const rows = view.rows = items.filter(item => view.filter === "all" || item.decision === view.filter);
    el("toolbar").hidden = el("export").hidden = false;
    el("empty").hidden = !!rows.length;
    el("content").hidden = !rows.length;
    el("export-note").textContent = "单独导出 · " + labels[view.filter] + "候选 " + rows.length + " 条";
    el("list").replaceChildren();
    el("select").replaceChildren();
    if (!rows.length) {
      clearItem();
      el("empty").textContent = "当前没有“" + labels[view.filter] + "”候选，可切换状态查看。";
      if (focus) el("filters").querySelector('[aria-pressed="true"]').focus();
      controls(view);
      return;
    }
    const fragment = document.createDocumentFragment(), options = document.createDocumentFragment();
    rows.forEach((item,i) => {
      const title = item.number + " · " + categoryLabel(item.category);
      const row = actionButton("","triage-row",() => { if (!view.controller) select(view,i,true); });
      row.tabIndex = -1;
      row.append(node("strong",title),node("small",labels[item.decision]),node("span",item.reason));
      fragment.append(row);
      options.append(new Option(title + " · " + labels[item.decision],item.id));
    });
    el("list").append(fragment);
    el("select").append(options);
    const retained = rows.findIndex(item => item.id === old?.id);
    select(view,retained < 0 ? Math.min(view.index,rows.length - 1) : retained,focus);
  }

  // 读、写与导出串行。409 只重读状态，避免替用户覆盖另一窗口的判断。
  async function request(view,action,value) {
    if (!live(view) || view.controller) return;
    const item = view.rows[view.index];
    const list = action === "list", save = action === "save";
    if (!list && !item) return;
    const controller = view.controller = new AbortController();
    const active = () => live(view) && view.controller === controller;
    const timer = setTimeout(() => controller.abort(),list || save ? 15000 : 60000);
    view.action = action;
    controls(view);
    el("error").hidden = true;
    const status = el("status");
    status.className = "";
    status.textContent = list ? "正在读取本轮候选…" : save ? "正在保存判断…" : "正在生成候选文件…";
    let conflict = false;
    try {
      const payload = {...view.ids,revision:view.data?.revision};
      const response = list ? await Api.listTriage(view.ids,controller.signal) : save ?
        await Api.decideTriage({...payload,candidateId:item.id,decision:value},controller.signal) :
        await Api.downloadTriage({...payload,format:value,filter:view.filter},controller.signal);
      if (!active()) return;
      if (!list && response.status === 409) { conflict = true; return; }
      if (!response.ok || controller.signal.aborted) throw new Error();
      if (action === "export") {
        if (response.count != null && response.count !== String(view.rows.length)) throw new Error();
        const name = "人工核实-" + labels[view.filter] + "-" + view.ids.resultId.slice(-8) + "." + value;
        saveDownload(response.blob,name);
        status.textContent = "已生成 " + name;
        return;
      }
      const data = response.data;
      if (!valid(view,data) || (save && (data.revision <= view.data.revision ||
          !data.items.some(row => row.id === item.id && row.decision === value)))) throw new Error();
      const refresh = !!view.data;
      view.data = data;
      view.controller = null;
      controls(view);
      render(view,save);
      status.className = value === "conflict" ? "warning" : "";
      if (save) {
        status.textContent = view.rows[view.index]?.id === item.id ?
          "候选 " + item.number + " 已保存 · " + labels[value] : "已保存，筛选结果已更新。";
      } else {
        status.textContent = value === "conflict" ? "另一窗口已更新记录。已刷新，请核对后再操作。" :
          refresh ? "已刷新本轮候选" : "";
      }
    } catch {
      if (!active()) return;
      status.textContent = "";
      if (action === "export") {
        status.className = "warning";
        status.textContent = "候选导出失败，请刷新后重新导出。";
      } else {
        clearRows();
        el("error").hidden = false;
        el("error").querySelector("p").textContent = save ?
          "保存结果尚未确认，请重新读取后核对本条状态。" : "候选读取失败，请重新读取，或从原项目审查历史重开本轮。";
      }
    } finally {
      clearTimeout(timer);
      if (active()) {
        view.controller = null;
        controls(view);
        if (conflict) request(view,"list","conflict");
        else if (!el("error").hidden) el("retry").focus();
      }
    }
  }
  async function evidence(view,item,index) {
    if (!live(view) || view.controller || view.rows[view.index] !== item) return;
    const sources = refs(item), ref = sources[index];
    if (!ref) return;
    view.evidence?.abort();
    const controller = view.evidence = new AbortController();
    const active = () => live(view) && el("evidence").open && view.evidence === controller;
    const panel = el("evidence"), body = el("evidence-body"), status = el("evidence-status");
    el("evidence-heading").textContent = "候选 " + item.number + " · 证据 " + (index+1) + " / " + sources.length;
    el("evidence-file").textContent = el("file").textContent;
    el("previous").disabled = index === 0;
    el("next").disabled = index === sources.length - 1;
    el("previous").onclick = () => evidence(view,item,index-1);
    el("next").onclick = () => evidence(view,item,index+1);
    status.textContent = "正在回查本轮原文…";
    body.replaceChildren(node("strong",formatSource(ref)),node("p",ref.excerpt,"evidence-excerpt"));
    if (!panel.open) panel.showModal();
    panel.scrollTop = body.scrollTop = 0;
    const timer = setTimeout(() => controller.abort(),15000);
    try {
      const response = await Api.getEvidence({...view.ids,findingId:item.id},ref.locationId,controller.signal);
      if (!active()) return;
      const data = response.data;
      const raw = index ? data?.related?.[index-1] : data?.source;
      if (!response.ok || controller.signal.aborted || !matches(view,data) || data.findingId !== item.id ||
          raw?.found !== true || raw.locationId !== ref.locationId ||
          (raw.documentVersion && raw.documentVersion !== view.ids.documentVersion) ||
          (raw.reviewExcerpt && raw.reviewExcerpt !== ref.excerpt)) throw new Error();
      const norm = normalizeLocatedRef(raw);
      norm.excerpt ||= ref.excerpt;
      const card = buildEvidenceCard(norm,index ? "related" : "source",item,null,index-1,true);
      body.replaceChildren(card);
      status.textContent = "已核对本轮原文位置";
    } catch {
      if (active()) status.textContent = "暂时无法回查原位置，以下为本轮保存的摘录。";
    } finally {
      clearTimeout(timer);
      if (active()) view.evidence = null;
    }
  }

  function bind() {
    $("review-breakdown").onclick = () => {
      const details = $("review-details");
      details.hidden = !details.hidden;
      $("review-breakdown").setAttribute("aria-expanded",String(!details.hidden));
    };
    el("open").onclick = open;
    el("close").onclick = close;
    el("evidence-close").onclick = el("return").onclick = closeSource;
    el("dialog").oncancel = event => { event.preventDefault(); close(); };
    el("evidence").oncancel = event => { event.preventDefault(); closeSource(); };
    el("refresh").onclick = el("retry").onclick = () => request(current,"list");
    for (const button of filters()) button.onclick = () => {
      if (!live(current) || current.controller || current.filter === button.dataset.filter) return;
      current.filter = button.dataset.filter;
      current.index = 0;
      current.rows = [];
      el("status").textContent = "";
      render(current);
    };
    el("select").onchange = () => select(current,el("select").selectedIndex);
    el("list").onkeydown = event => {
      if (!live(current) || current.controller) return;
      const last = current.rows.length-1, i = current.index;
      const index = {Home:0,End:last,ArrowUp:Math.max(0,i-1),ArrowDown:Math.min(last,i+1)}[event.key];
      if (!Number.isInteger(index)) return;
      event.preventDefault();
      select(current,index,true);
    };
    for (const button of choices()) button.onclick = event => {
      if (event.detail <= 1) request(current,"save",button.dataset.decision);
    };
    for (const fmt of ["xlsx","docx"]) el(fmt).onclick = () => request(current,"export",fmt);
  }
  return {bind,close,saving:() => !!current?.controller && current.action === "save",
    exporting:() => !!current?.controller && current.action === "export"};
})();

// 内置只读预览。证据绑定到成员单稿，翻页、换表只改变查看位置。
const OfficePreview = (() => {
  const el = name => $("office-" + name);
  const node = reviewNode;
  const supported = name => ["docx","xlsx"].includes(extOf(name));
  const basename = path => path.split("/").pop();
  const live = view => current === view && view.projectId === state.projectId && el("dialog").open;
  let current = null;

  function results(task) {
    const select = $("results-office-file"), button = $("results-office");
    const prior = select.dataset.task === task?.taskId ? select.value : "";
    select.dataset.task = task?.taskId || "";
    select.replaceChildren();
    const files = task?.materials?.files?.length ? task.materials.files :
      [{path:task?.materials?.main || task?.originalName || state.resultHeader?.originalName}];
    if (task?.documentVersion && task.resultId === state.currentResultId) {
      files.forEach(({path},index) => {
        if (supported(path)) select.add(new Option((index ? "佐证 · " : "原稿 · ") + path,String(index)));
      });
    }
    if (prior && [...select.options].some(o => o.value === prior)) select.value = prior;
    select.hidden = !select.length || (select.length === 1 && select.value === "0");
    select.onchange = () => {
      const fileIndex = Number(select.value), name = files[fileIndex].path;
      select.title = name;
      link(button,null,name,"",fileIndex ? "佐证" : "原稿",task,fileIndex);
    };
    if (select.length) select.onchange();
    else {
      select.title = "";
      select.onchange = null;
      link(button,null);
    }
  }

  function link(button,ref,name,position,label,task,fileIndex) {
    if (current?.trigger === button) close();
    button.hidden = true;
    button.onclick = null;
    button.title = "";
    const {taskId,documentVersion} = ref || task || {};
    if (!supported(name) || !taskId || !documentVersion ||
        (!ref?.locationId && !Number.isInteger(fileIndex)) ||
        (task?.projectId && task.projectId !== state.projectId)) return;
    const projectId = state.projectId;
    // 编号来自本轮清单。当前目录的文件名及选项排序均不参与定位。
    if (ref) {
      const archived = task?.archive?.materials?.files?.find(f => f.archivedPath === name);
      const index = task?.materials?.files?.findIndex(f => f.path === (archived?.path || name));
      if (index >= 0) fileIndex = index;
    }
    const target = {projectId,taskId,documentVersion,resultId:task?.resultId,
      name,position,label,locationId:ref?.locationId,excerpt:ref?.excerpt,fileIndex};
    button.hidden = false;
    button.setAttribute("aria-haspopup","dialog");
    button.title = "只读预览 · " + name;
    button.onclick = () => {
      if (projectId !== state.projectId || !button.isConnected || button.hidden) return;
      close();
      current = {...target,trigger:button};
      el("file").textContent = basename(name);
      el("file").title = name;
      el("version").textContent = label + " · 版本 " + documentVersion.slice(-8);
      el("version").title = documentVersion;
      el("location").textContent = position ? "证据位置 · " + position : "";
      el("target").hidden = !ref;
      el("return").textContent = ref ? "返回原文" : "返回清单";
      el("dialog").showModal();
      read(current);
    };
  }

  function close() {
    if (!current) return;
    const view = current;
    current = null;
    view.request?.abort();
    el("dialog").close();
    el("address").value = el("address").placeholder = el("file").title = el("version").title = el("sheet").title = "";
    for (const id of ["file","location","version","sheet","viewer","status","hint","notice","excerpt",
      "range","focus-label","focused-text","validation"]) el(id).replaceChildren();
    if (view.trigger.isConnected) view.trigger.focus({preventScroll:true});
  }

  // 互查结果和成员单稿各有自己的结果号。按任务及版次匹配，缺记录时只重读本项目历史。
  async function memberResult(view) {
    if (view.resultId) return view.resultId;
    const match = row => (!row.projectId || row.projectId === view.projectId) &&
      row.taskId === view.taskId && row.documentVersion === view.documentVersion && row.resultId;
    const cached = historyRows.find(match);
    if (cached) return cached.resultId;
    const reply = await Api.getProjectHistory(view.projectId,view.request.signal);
    return reply.ok && reply.data?.history?.find(match)?.resultId;
  }

  function valid(view,data) {
    if (!data || !["projectId","taskId","documentVersion","resultId"].every(k => view[k] === data[k]) ||
        (view.locationId || "") !== (data.locationId || "") || !Number.isInteger(data.fileIndex) || data.fileIndex < 0 ||
        (view.fileIndex != null && view.fileIndex !== data.fileIndex) || !data.fileName ||
        data.fileType !== extOf(view.name) || extOf(data.fileName) !== data.fileType ||
        (view.data && (view.data.fileName !== data.fileName || view.data.fileIndex !== data.fileIndex))) return false;
    const w = data.workbook, d = data.document, options = view.options;
    if (data.fileType === "docx") return d?.page >= 1 && d.page <= d.pageCount && Array.isArray(d.blocks) &&
      (!options.page || options.page === d.page) &&
      (!options.paragraph || d.blocks.some(b => b.focus && b.paragraphNo === options.paragraph));
    return w?.sheets?.some(s => s.index === w.sheetIndex) && coordinates(w.cell) &&
      (options.sheetIndex == null || options.sheetIndex === w.sheetIndex) &&
      (!options.cell || options.cell === w.cell) && Array.isArray(w.columns) &&
      Array.isArray(w.rows) && w.rows.every(r => r.cells?.length === w.columns.length);
  }

  async function read(view,options = {}) {
    if (!view || !live(view)) return;
    view.request?.abort();
    const controller = view.request = new AbortController();
    const active = () => live(view) && view.request === controller;
    const timer = setTimeout(() => controller.abort(),30000);
    view.options = options;
    el("controls").hidden = el("focus").hidden = el("viewer").hidden = true;
    el("fallback").hidden = el("validation").hidden = true;
    el("message").hidden = false;
    el("status").textContent = "正在读取本轮快照…";
    el("hint").textContent = el("notice").textContent = "";
    try {
      const memberId = await memberResult(view);
      if (!active()) return;
      if (controller.signal.aborted) throw new Error("读取超时，请稍后重试。");
      view.resultId = memberId;
      if (!view.resultId) throw new Error("未找到该版次的单稿清单，请从本项目审查历史重开。");
      const {projectId,taskId,documentVersion,resultId,locationId,fileIndex} = view;
      const reply = await Api.previewOffice({projectId,taskId,documentVersion,resultId,
        ...(locationId ? {locationId} : {fileIndex}),...options},controller.signal);
      if (!active()) return;
      if (controller.signal.aborted) throw new Error("读取超时，请稍后重试。");
      if (!reply.ok) throw new Error(reply.error?.message || "请核对本轮原稿与材料快照。");
      if (!valid(view,reply.data)) throw new Error("文件与所选记录不符，请从本项目审查历史重开。");
      render(view,reply.data);
    } catch (error) {
      if (!active()) return;
      el("viewer").replaceChildren();
      el("controls").hidden = el("focus").hidden = el("viewer").hidden = true;
      el("message").hidden = el("fallback").hidden = false;
      el("status").textContent = "本轮文件暂时无法预览";
      el("hint").textContent = error.message;
      el("excerpt").textContent = view.excerpt ? "已存摘录 · " + view.excerpt : "";
    } finally {
      clearTimeout(timer);
      if (active()) view.request = null;
    }
  }

  function render(view,data) {
    view.data = data;
    const viewer = el("viewer"), excel = data.fileType === "xlsx";
    el("file").textContent = basename(data.fileName);
    el("file").title = data.fileName;
    if (view.locationId && !Object.keys(view.options).length && data.positionText)
      el("location").textContent = "证据位置 · " + data.positionText;
    el("sheet").hidden = el("left").hidden = el("right").hidden = !excel;
    el("address-label").textContent = excel ? "单元格" : "段号";
    el("address").inputMode = excel ? "text" : "numeric";
    el("previous").textContent = excel ? "前一组行" : "上一页";
    el("next").textContent = excel ? "后一组行" : "下一页";
    el("focus-label").textContent = data.focusLabel || "";
    el("focused-text").textContent = data.focusedText || "";
    el("focus").hidden = data.focusApplied === false || (!data.focusLabel && !data.focusedText);
    el("notice").textContent = data.notice || (excel ? "表格显示本轮保存的内容。" : "阅读页按本轮内容分页。");
    viewer.replaceChildren(excel ? workbook(data.workbook) : documentPage(data.document));
    el("status").textContent = "已读取本轮快照";
    el("message").hidden = true;
    el("controls").hidden = viewer.hidden = false;
    viewer.scrollTop = viewer.scrollLeft = el("focused-text").scrollTop = 0;
    const focus = viewer.querySelector(".office-focus");
    if (focus) {
      const box = viewer.getBoundingClientRect(), pos = focus.getBoundingClientRect();
      const horizontal = focus.closest(".office-word-table") || viewer;
      const bounds = horizontal.getBoundingClientRect();
      const header = viewer.querySelector("thead")?.offsetHeight || 0;
      viewer.scrollTop = pos.top - box.top - Math.max(header+8,(box.height-pos.height)/2);
      horizontal.scrollLeft = pos.left - bounds.left - Math.max(excel ? 60 : 35,(bounds.width-pos.width)/2);
    }
  }

  function documentPage(d) {
    el("previous").disabled = d.page <= 1;
    el("next").disabled = d.page >= d.pageCount;
    el("range").textContent = "阅读页 " + d.page + " / " + d.pageCount;
    el("address").placeholder = "共 " + d.paragraphCount + " 段";
    el("address").value = d.blocks.find(b => b.focus)?.paragraphNo || "";
    el("address").disabled = el("go").disabled = !d.paragraphCount;
    const page = node("article");
    page.id = "office-document";
    let table = null;
    for (const b of d.blocks) {
      if (b.kind === "table" && Array.isArray(b.cells)) {
        if (!table || table.dataset.number !== String(b.tableNo)) {
          table = node("table");
          table.dataset.number = String(b.tableNo);
          const caption = node("caption");
          caption.append(node("span","表 " + b.tableNo));
          table.append(caption);
          const region = node("div","","office-word-table");
          region.tabIndex = 0;
          region.setAttribute("role","region");
          region.setAttribute("aria-label","表 " + b.tableNo);
          region.append(table);
          page.append(region);
        }
        const tr = node("tr");
        const header = node("th",b.row || "");
        header.scope = "row";
        tr.append(header);
        b.cells.forEach((value,i) => {
          const tag = b.row === 1 ? "th" : "td";
          const cell = node(tag,value);
          if (b.focus && b.focusColumn === i+1) cell.className = "office-focus";
          tr.append(cell);
        });
        if (b.focus && !tr.querySelector(".office-focus")) tr.className = "office-focus";
        table.append(tr);
      } else {
        table = null;
        const block = node(b.kind === "heading" ? "h3" : "p", "", b.focus ? "office-focus" : "");
        const number = node("span",b.paragraphNo || "","office-paragraph");
        if (b.paragraphNo) number.title = "第 " + b.paragraphNo + " 段";
        block.append(number,b.text || "");
        page.append(block);
      }
    }
    if (!d.blocks.length) page.append(node("p","此阅读页没有可显示的段落或表格。","hint"));
    return page;
  }

  function columnName(index) {
    let name = "";
    while (index > 0) {
      index -= 1;
      name = String.fromCharCode(65 + index % 26) + name;
      index = Math.floor(index / 26);
    }
    return name;
  }

  function coordinates(cell) {
    const match = /^([A-Z]{1,3})([1-9]\d{0,6})$/.exec(cell);
    if (!match) return null;
    const col = [...match[1]].reduce((n,ch) => n*26 + ch.charCodeAt(0) - 64,0);
    return {row:Number(match[2]),col};
  }

  function workbook(w) {
    const sheet = el("sheet");
    sheet.replaceChildren(...w.sheets.map(s => new Option(s.name + (s.hidden ? "（隐藏）" : ""),String(s.index))));
    sheet.value = String(w.sheetIndex);
    sheet.title = sheet.selectedOptions[0].text;
    el("previous").disabled = w.firstRow <= 1;
    el("next").disabled = w.lastRow >= w.maxRow;
    el("left").disabled = w.firstColumn <= 1;
    el("right").disabled = w.lastColumn >= w.maxColumn;
    el("range").textContent = columnName(w.firstColumn) + w.firstRow + " – " + columnName(w.lastColumn) + w.lastRow;
    el("address").disabled = el("go").disabled = false;
    el("address").value = w.cell;
    el("address").placeholder = "如 B2";
    const table = node("table");
    table.id = "office-grid";
    table.setAttribute("aria-label",sheet.title);
    const header = table.createTHead().insertRow();
    header.append(node("th"));
    function axis(text,scope,isHidden) {
      const th = node("th",text);
      th.scope = scope;
      if (isHidden) th.append(node("small","隐藏"));
      return th;
    }
    for (const c of w.columns) header.append(axis(c.label,"col",c.hidden));
    const body = table.createTBody();
    for (const r of w.rows) {
      const tr = body.insertRow();
      tr.append(axis(r.index,"row",r.hidden));
      r.cells.forEach((c,i) => {
        const cell = tr.insertCell();
        cell.dataset.address = c.address;
        cell.title = [c.address,c.text,c.formula].filter(Boolean).join("\n");
        if (r.hidden || w.columns[i].hidden) cell.classList.add("office-hidden");
        if (c.number) cell.classList.add("office-number");
        if (c.focus || c.address === w.cell) {
          cell.classList.add("office-focus");
          header.cells[i+1].classList.add("office-axis");
          tr.cells[0].classList.add("office-axis");
        }
        cell.append(node("span",c.text || ""));
        if (c.merged) cell.append(node("small","合并 " + c.merged));
        if (c.formula || c.uncached)
          cell.append(node("small",c.uncached ? "公式无缓存" : "公式",c.uncached ? "office-warning" : ""));
      });
    }
    return table;
  }

  function jump() {
    if (!current?.data || current.request) return;
    const {document:d,workbook:w} = current.data;
    const input = el("address"), value = input.value.trim();
    if (w) {
      const cell = value.toUpperCase().replace(/^\$?([A-Z]+)\$?(\d+)$/,"$1$2");
      const pos = coordinates(cell);
      if (pos && pos.row <= w.maxRow && pos.col <= w.maxColumn) {
        // The current window belongs to the already verified immutable snapshot.
        // Do not reread a large workbook for ordinary clicks inside this window.
        const selected = w.rows[pos.row-w.firstRow]?.cells?.[pos.col-w.firstColumn];
        if (selected?.address === cell && !selected.truncated && !selected.merged) {
          const rows = w.rows.map(row => ({...row,cells:row.cells.map(c => ({...c,focus:c.address===cell}))}));
          const sheet = w.sheets.find(s => s.index===w.sheetIndex);
          const text = (selected.text || "空白单元格") + (selected.raw ? "　原值 "+selected.raw : "") +
            (selected.formula ? "　公式 "+selected.formula : "");
          el("validation").hidden = true;
          current.options = {sheetIndex:w.sheetIndex,cell};
          render(current,{...current.data,workbook:{...w,cell,rows},focusApplied:true,
            focusLabel:sheet.name+"!"+cell,focusedText:text});
          return;
        }
        return read(current,{sheetIndex:w.sheetIndex,cell});
      }
      el("validation").textContent = "请输入本表范围内的单元格地址，范围为 A1 至 " + columnName(w.maxColumn) + w.maxRow + "。";
    } else {
      const paragraph = Number(value);
      if (/^\d+$/.test(value) && paragraph > 0 && paragraph <= d.paragraphCount)
        return read(current,{paragraph});
      el("validation").textContent = "请输入 1 至 " + d.paragraphCount + " 之间的段号。";
    }
    el("validation").hidden = false;
    input.focus();
    input.select();
  }

  function move(direction,across = false) {
    if (!current?.data || current.request) return;
    const {document:d,workbook:w} = current.data;
    if (d) return read(current,{page:d.page+direction});
    const pos = coordinates(w.cell);
    const row = across ? pos.row : direction === 1 ? w.lastRow+1 : w.firstRow-1;
    const col = across ? direction === 1 ? w.lastColumn+1 : w.firstColumn-1 : pos.col;
    read(current,{sheetIndex:w.sheetIndex,cell:columnName(col)+row});
  }

  function bind() {
    el("dialog").oncancel = event => { event.preventDefault(); close(); };
    el("dialog").onclose = () => { if (!el("dialog").open) close(); };
    el("close").onclick = el("return").onclick = close;
    el("retry").onclick = () => read(current,current.options);
    el("target").onclick = () => read(current);
    el("previous").onclick = () => move(-1);
    el("next").onclick = () => move(1);
    el("left").onclick = () => move(-1,true);
    el("right").onclick = () => move(1,true);
    el("sheet").onchange = event => read(current,{sheetIndex:Number(event.target.value),cell:"A1"});
    el("address").oninput = () => { el("validation").hidden = true; };
    el("address").onkeydown = event => { if (event.key === "Enter" && !event.isComposing) jump(); };
    el("go").onclick = jump;
    el("viewer").onclick = event => {
      const cell = event.target.closest("td[data-address]");
      if (!cell || !current?.data?.workbook) return;
      el("address").value = cell.dataset.address;
      jump();
    };
    window.addEventListener("pagehide",close);
  }
  return {bind,close,link,results};
})();

// 互查独立于单稿的档位、筛选和导出。重开同一组时也隔离上一窗口的异步回执。
const ComparisonReview = (() => {
  const el = name => $("comparison-" + name);
  const states = {waiting:"等待单稿",running:"正在互查",interrupted:"已暂停",completed:"已完成",
    partial:"部分完成",unverified:"本次未核实"};
  const lists = {findings:"冲突",agreements:"一致",pending:"待确认"};
  const buttons = () => el("filters").querySelectorAll("[data-list]");
  const refs = item => [item.source,...(item.related || [])];
  function position(ref,text = ref.positionText || "") {
    const prefix = ref.reportPath + "、";
    if (text.startsWith(prefix)) return text.slice(prefix.length);
    return text && text !== ref.reportPath ? text : "存档位置";
  }
  const node = reviewNode;
  let current = null;
  const live = view => view && current === view && view.projectId === state.projectId && el("dialog").open;

  function link(button,task) {
    button.hidden = !task?.comparisonId || task.projectId !== state.projectId;
    button.textContent = button.hidden ? "" : "查看主报告互查";
    button.onclick = button.hidden ? null : () => open(task);
  }

  function closeEvidence() {
    current?.evidence?.abort();
    OfficePreview.link(el("office"),null);
    if (el("evidence").open) el("evidence").close();
    el("version").open = false;
    el("version").querySelector("p").textContent = "";
    for (const id of ["evidence-path","location","original","fallback"]) el(id).textContent = "";
  }

  function close() {
    if (!current) return;
    closeEvidence();
    clearTimeout(current.timer);
    current.read?.abort();
    current.download?.abort();
    current = null;
    el("dialog").close();
    for (const id of ["scope","results","save","control","error"]) el(id).hidden = true;
    for (const id of ["message","limits","list","archive","download-status","visible"]) el(id).replaceChildren();
    el("members").querySelector("div").replaceChildren();
    el("members").open = false;
    el("search").value = "";
    el("control").onclick = null;
    RoundDiff.link(el("round-diff"),null,"comparison");
    el("next").onclick = el("previous").onclick = null;
  }

  function open(task) {
    if (task.projectId !== state.projectId || !task.comparisonId || state.submitting || state.export.busy) return;
    close();
    const view = current = {projectId:task.projectId, comparisonId:task.comparisonId,
      taskId:task.taskId, documentVersion:task.documentVersion, list:"findings", count:25,tier:"strict"};
    el("tier").value = "strict";
    el("status").className = "badge";
    el("status").textContent = "正在读取…";
    el("dialog").showModal();
    el("scroll").scrollTop = 0;
    read(view);
  }

  function valid(view,data) {
    if (!data || data.projectId !== view.projectId || data.comparisonId !== view.comparisonId ||
        !states[data.status] || !Array.isArray(data.members) || data.members.length < 2 || data.members.length > 10 ||
        (view.resultId && data.resultId !== view.resultId)) return false;
    const members = new Map(data.members.map(m => [m.taskId,m]));
    if (members.size !== data.members.length || !members.has(view.taskId) ||
        members.get(view.taskId).documentVersion !== view.documentVersion) return false;
    if (view.data && data.members.some(m => !view.data.members.some(old =>
      old.taskId === m.taskId && old.documentVersion === m.documentVersion && old.path === m.path))) return false;
    if (!data.resultId) return ["waiting","running","interrupted","unverified"].includes(data.status);
    return Object.keys(lists).every(key => Array.isArray(data[key]) && data[key].every(item =>
      item.id && refs(item).every(ref => {
        const member = members.get(ref?.taskId);
        return member && member.documentVersion === ref.documentVersion &&
          [member.path,member.reportPath].includes(ref.reportPath);
      })));
  }

  async function read(view,action) {
    if (!live(view)) return;
    clearTimeout(view.timer);
    view.read?.abort();
    const controller = view.read = new AbortController();
    const timeout = setTimeout(() => controller.abort(),20000);
    el("error").hidden = true;
    el("control").disabled = el("retry").disabled = true;
    try {
      const response = action ? await Api.updateComparison(view,action,controller.signal) :
        await Api.getComparison(view,controller.signal);
      if (!live(view) || view.read !== controller) return;
      if (controller.signal.aborted) throw new Error("读取超时，请重新读取互查进度。");
      if (!response.ok) throw new Error(response.error?.message || "互查记录读取失败。");
      if (!valid(view,response.data)) throw new Error("互查记录与本轮报告版次不匹配，请从本项目的审查历史重开。");
      const first = !view.resultId;
      view.data = response.data;
      view.resultId = view.data.resultId;
      render(view,first);
      if (["waiting","running"].includes(view.data.status) || view.data.archive?.status === "pending")
        view.timer = setTimeout(() => read(view),view.data.status === "running" ? 1000 : 2500);
    } catch (error) {
      if (!live(view) || view.read !== controller) return;
      el("status").textContent = "待刷新";
      el("status").className = "badge interrupted";
      el("error").hidden = false;
      el("error").querySelector("p").textContent = error.message;
      el("control").hidden = true;
    } finally {
      clearTimeout(timeout);
      if (live(view) && view.read === controller) {
        view.read = null;
        el("control").disabled = el("retry").disabled = false;
      }
    }
  }

  function render(view,first) {
    const d = view.data;
    updateDiffLink();
    const progress = d.total > 0 && ["running","interrupted","waiting"].includes(d.status) ?
      " · " + (d.done || 0) + " / " + d.total : "";
    el("status").className = "badge " + (d.status === "unverified" ? "partial" : d.status);
    el("status").textContent = states[d.status] + progress;
    const resume = d.status === "interrupted";
    el("control").hidden = !resume && d.status !== "running";
    el("control").textContent = resume ? "恢复互查" : "暂停互查";
    el("control").onclick = () => read(view,resume ? "resume" : "pause");
    el("scope").hidden = false;
    el("message").textContent = d.message || (d.status === "waiting" ?
      "待成员单稿审查结束后自动开始。已暂停的单稿可在审查历史中恢复。" : "");
    const members = el("members");
    const counts = d.resultId ? " · " + (d.findings.length + d.agreements.length) + " 项已核对" : "";
    members.querySelector("summary").textContent = d.members.length + " 份主报告" + counts + " · 仅本机核对 · 查看成员和版次";
    const lines = d.members.map(m => {
      const path = m.path || m.reportPath;
      return node("p",[historyStatus(m),path,m.reportPath !== path ? m.reportPath : "",
        m.revision ? "材料修订 " + m.revision : "",
        "版本 " + m.documentVersion].filter(Boolean).join(" · "));
    });
    lines.push(node("p","互查 " + d.comparisonId + (d.resultId ? " · 结果 " + d.resultId : ""),"hint"));
    members.querySelector("div").replaceChildren(...lines);
    el("limits").hidden = !d.limitations?.length;
    el("limits").textContent = (d.limitations || []).join("\n");
    el("save").hidden = el("results").hidden = !d.resultId;
    if (!d.resultId) return;
    const archive = d.archive || {};
    const saved = archive.status === "saved", failed = archive.status === "failed";
    el("archive").className = saved ? "saved" : failed ? "limited" : "hint";
    el("archive").textContent = saved ? "Word、Excel 已归档" + (archive.folder ? " · " + archive.folder : "") :
      archive.message || (failed ? "归档失败，清单已保存在应用内。" : "可分别导出 Word 和 Excel。");
    el("retry").hidden = !failed;
    el("export-note").textContent = "导出" + TIER_NAMES[view.tier] + "档全部 " +
      viewFindings(view).length + " 条意见，含核对范围。筛选仅影响本页。";
    if (!first) return;
    el("xlsx").disabled = el("docx").disabled = false;
    view.list = Object.keys(lists).find(key => d[key].length) || "findings";
    filter(view);
  }

  function viewFindings(view) {
    const tiers = ["relaxed","standard","strict"];
    return view.data.findings.filter(row => tiers.indexOf(row.minTier || "relaxed") <= tiers.indexOf(view.tier));
  }

  function filter(view,more = false) {
    if (!live(view) || !view.resultId) return;
    const d = {...view.data,findings:viewFindings(view)};
    for (const button of buttons()) {
      const key = button.dataset.list;
      button.textContent = lists[key] + " " + d[key].length;
      button.setAttribute("aria-pressed",String(view.list === key));
    }
    const search = el("search").value.trim().toLowerCase();
    const list = d[view.list];
    const matches = search ? list.filter(item => [item.category,item.reason,formatCheckedScope(item.checkedScope),
      ...refs(item).flatMap(r => [r.reportPath,r.positionText,r.excerpt])].join(" ").toLowerCase().includes(search)) : list;
    const start = more ? view.count : 0;
    view.count = start + 25;
    if (!more) el("list").replaceChildren();
    el("more").hidden = matches.length <= view.count;
    el("visible").textContent = matches.length ? "显示 " + Math.min(view.count,matches.length) + " / " +
      matches.length + " 条" + (search ? " · 本类共 " + list.length + " 条" : "") :
      search ? "未找到匹配记录，请修改搜索内容。" : "本轮没有可展示的" + lists[view.list] + "记录。";
    for (const item of matches.slice(start,view.count)) {
      const card = document.createElement("article");
      const header = node("h3","","row");
      const label = view.list === "findings" ? item.severity || "冲突" : lists[view.list];
      const tone = view.list === "findings" ? "failed" : view.list === "agreements" ? "completed" : "partial";
      header.append(node("span",label,"badge " + tone),item.category || item.ruleId || "");
      card.append(header,node("p",item.reason || ""));
      const scope = formatCheckedScope(item.checkedScope);
      if (scope) card.append(node("p",scope,"hint"));
      const sources = node("div","","comparison-refs");
      const all = refs(item);
      let added = 0;
      const add = () => {
        const end = Math.min(added + 20, all.length);
        while (added < end) {
          const index = added++, ref = all[index];
          const open = actionButton("","comparison-ref",() => evidence(view,item,index));
          open.setAttribute("aria-haspopup","dialog");
          open.append(node("strong",ref.reportPath),node("small",position(ref) + " · 查看原文"));
          const quote = node("span","");
          putExcerpt(quote,ref,ref.excerpt);
          open.append(quote);
          sources.append(open);
        }
        more.hidden = added === all.length;
        more.textContent = "查看更多出处（" + added + " / " + all.length + "）";
      };
      const more = actionButton("","plain",add);
      add();
      card.append(sources,more);
      el("list").append(card);
    }
  }

  async function evidence(view,item,index) {
    if (!live(view)) return;
    const sources = refs(item), ref = sources[index];
    view.evidence?.abort();
    const controller = view.evidence = new AbortController();
    const panel = el("evidence");
    el("evidence-title").textContent = "互查证据 · " + (index + 1) + " / " + sources.length;
    el("evidence-path").textContent = ref.reportPath;
    el("location").textContent = position(ref);
    OfficePreview.link(el("office"),ref,ref.reportPath,position(ref),"主报告互查");
    el("version").querySelector("p").textContent = ref.documentVersion;
    el("original").replaceChildren();
    putExcerpt(el("original"),ref,ref.excerpt);
    el("fallback").textContent = "正在核对本轮原文…";
    el("previous").disabled = !index;
    el("next").disabled = index === sources.length - 1;
    el("previous").onclick = () => evidence(view,item,index - 1);
    el("next").onclick = () => evidence(view,item,index + 1);
    if (!panel.open) panel.showModal();
    el("original").scrollTop = panel.scrollTop = 0;
    const timeout = setTimeout(() => controller.abort(),15000);
    try {
      const response = await Api.comparisonEvidence(view,item.id,index,controller.signal);
      if (!live(view) || !panel.open || view.evidence !== controller) return;
      const data = response.data;
      const same = data?.reportPath === ref.reportPath && (!data.taskId || data.taskId === ref.taskId) &&
        (!data.documentVersion || data.documentVersion === ref.documentVersion);
      if (!response.ok || !same || !data.found || controller.signal.aborted) {
        el("fallback").textContent = (same && data.reason) || "显示本轮已存摘录。" +
          (response.error?.message || "暂时无法核对原位置。");
        return;
      }
      el("location").textContent = position(ref,data.displayText || ref.positionText);
      el("original").replaceChildren();
      putExcerpt(el("original"),ref,data.reviewExcerpt || data.excerpt || ref.excerpt);
      el("fallback").textContent = "已核对本轮原文位置";
    } finally { clearTimeout(timeout); }
  }

  async function download(view,format) {
    if (!live(view) || !view.resultId || view.download) return;
    const controller = view.download = new AbortController();
    const tier = view.tier;
    el("xlsx").disabled = el("docx").disabled = true;
    const status = el("download-status");
    status.textContent = "正在生成清单…";
    try {
      const blob = await Api.download({projectId:view.projectId,comparisonId:view.comparisonId,
        resultId:view.resultId,tier},format,controller.signal);
      if (!live(view) || controller.signal.aborted) return;
      const name = "主报告互查-" + TIER_NAMES[tier] + "档-" + view.resultId.slice(-8) + "." + format;
      saveDownload(blob,name);
      status.textContent = "已生成 " + name;
    } catch (error) {
      if (live(view)) status.textContent = "导出失败，可重新导出。" + error.message;
    } finally {
      if (live(view)) {
        el("xlsx").disabled = el("docx").disabled = false;
        view.download = null;
      }
    }
  }

  function bind() {
    for (const [id,handler] of [["dialog",close],["evidence",closeEvidence]]) {
      el(id).oncancel = event => { event.preventDefault(); handler(); };
    }
    el("close").onclick = close;
    el("evidence-close").onclick = closeEvidence;
    el("refresh").onclick = () => read(current);
    el("retry").onclick = () => read(current,"archive");
    el("tier").onchange = () => {
      if (!live(current) || !current.resultId) return;
      current.tier = el("tier").value;
      render(current,false);
      filter(current);
    };
    el("search").oninput = () => filter(current);
    el("more").onclick = () => filter(current,true);
    for (const button of buttons()) button.onclick = () => {
      current.list = button.dataset.list;
      filter(current);
    };
    for (const format of ["docx","xlsx"]) el(format).onclick = () => download(current,format);
  }
  function updateDiffLink() {
    RoundDiff.link(el("round-diff"),current?.resultId ? current.data : null,"comparison");
  }
  return {bind,close,link,updateDiffLink};
})();

// 跨轮比较按逻辑稿名或已勾选的整组主稿分组。同内容的模型切换仍由 updateRounds 处理。
const RoundDiff = (() => {
  const el = name => $("round-diff-" + name);
  const node = reviewNode;
  const sides = ["before","after"];
  const labels = {before:"前轮",after:"后轮"};
  const tones = {"新增":"failed","仍存在":"ongoing","已解决":"completed","证据变化":"changed","本次未核实":"partial"};
  const path = row => row.materials?.main || row.originalName;
  const sources = issue => issue ? [issue.source,...(issue.related || [])] : [];
  const file = ref => ref.reportPath || ref.materialPath;
  const available = row => ReviewTracker.isReady(row) && row.resultId;
  const lookup = {report:new Map(),comparison:new Map()};
  let current = null;
  const live = view => view && current === view && view.projectId === state.projectId && el("dialog").open;

  // 历史接口按写入顺序返回。沿用同秒内的先后顺序，已失败的单稿只能作后轮。
  function index(history) {
    lookup.report.clear();
    lookup.comparison.clear();
    const groups = new Map(), series = new Map();
    function add(kind,id,members,canStart) {
      const names = members.map(path).sort();
      const key = JSON.stringify([kind,names]);
      if (!series.has(key)) series.set(key,{kind,names,rounds:[]});
      const record = series.get(key);
      if (!canStart && !record.rounds.length) return;
      record.rounds.push({id,members,canStart});
      lookup[kind].set(id,record);
    }
    for (const row of history.slice().reverse()) {
      if (row.projectId !== state.projectId || !row.taskId) continue;
      if (row.comparisonId) {
        if (!groups.has(row.comparisonId)) groups.set(row.comparisonId,[]);
        groups.get(row.comparisonId).push(row);
      }
      if (path(row) && (available(row) || row.status === "failed")) add("report",row.taskId,[row],!!available(row));
    }
    for (const [id,members] of groups) {
      if (members.length >= 2 && members.length <= 10 && new Set(members.map(path)).size === members.length &&
          members.every(m => path(m) && (available(m) || m.status === "failed"))) add("comparison",id,members,true);
    }
  }

  function link(button,record,kind = "report") {
    const id = kind === "report" ? record?.taskId : record?.comparisonId;
    const group = lookup[kind].get(id);
    button.hidden = !group || group.rounds.length < 2 || record.projectId !== state.projectId;
    button.onclick = button.hidden ? null : () => {
      if (record.projectId === state.projectId && !state.submitting && !state.export.busy) open(kind,id);
    };
  }

  function closeEvidence() {
    current?.evidence?.abort();
    OfficePreview.link(el("office"),null);
    if (current) current.evidence = null;
    if (el("evidence").open) el("evidence").close();
    for (const id of ["evidence-title","path","location","version","original","fallback"]) el(id).replaceChildren();
    el("previous").onclick = el("next").onclick = null;
  }

  function reset(view) {
    closeEvidence();
    view.request?.abort();
    view.request = view.data = null;
    view.filter = "";
    el("search").value = "";
    el("run").disabled = false;
    el("run").textContent = "查看变化";
    el("error").hidden = el("results").hidden = el("limits").hidden = true;
    for (const key of ["error","list","limits","visible","filters"]) el(key).replaceChildren();
  }

  function close() {
    if (!current) return;
    reset(current);
    current = null;
    el("dialog").close();
    for (const id of ["name",...sides]) el(id).replaceChildren();
    el("versions").querySelector("div").replaceChildren();
    el("versions").open = false;
  }

  function open(kind,id) {
    const group = lookup[kind].get(id);
    if (!group || group.rounds.length < 2) return;
    close();
    const view = current = {...group,projectId:state.projectId};
    const rounds = view.rounds;
    const after = Math.max(1,rounds.findIndex(r => r.id === id));
    let before = after - 1;
    while (!rounds[before].canStart) --before;
    el("title").textContent = kind === "report" ? "跨轮问题追踪" : "跨轮互查追踪";
    const scope = kind === "report" ? "同名主稿" : "同组主稿";
    el("note").textContent = "按" + scope + "的提交顺序，在本机比较已存记录。只有相同范围复核通过的问题才会标为已解决。";
    el("name").textContent = view.names.join("、");
    for (const side of sides) {
      const select = el(side);
      rounds.forEach((r,i) => {
        const first = r.members[0];
        const version = kind === "report" ? first.documentVersion : r.id;
        const status = kind === "report" && first.status !== "completed" ? " · " + historyStatus(first) : "";
        const title = "第 " + (i+1) + " 轮 · " + localDate(first.createdAt) +
          (version ? " · " + version.slice(-8) : "") + status;
        const option = new Option(title,r.id);
        option.disabled = side === "before" ? !r.canStart || i === rounds.length - 1 : !i;
        select.add(option);
      });
      select.selectedIndex = side === "before" ? before : after;
    }
    choose(view);
    el("dialog").showModal();
    el("scroll").scrollTop = 0;
  }

  function versions(view) {
    const columns = sides.map(side => {
      const round = view[side], meta = view.data?.[side];
      const col = node("div");
      col.append(node("strong",labels[side] + " · " + round.id));
      const resultId = meta?.resultId || (view.kind === "report" && round.members[0].resultId);
      if (resultId) col.append(node("p","结果 " + resultId));
      for (const row of round.members) {
        const sources = view.kind === "report" ? (row.materials?.files || []).filter(f => f.path !== path(row)) : [];
        col.append(node("p",[path(row),historyStatus(row),taskModelLabel(row,false),
          "版本 " + (row.documentVersion || "未记录"),...sources.map(f => "佐证 " + f.path)].join(" · ")));
      }
      return col;
    });
    el("versions").querySelector("div").replaceChildren(...columns);
    // 选轮时先提示已知的范围变化。收到回执后以服务端记录为准。
    const notes = view.data?.limitations || [];
    if (!view.data && view.kind === "report") {
      const [a,b] = sides.map(s => view[s].members[0].materials?.files || []);
      const kept = new Set(b.map(f => f.path));
      const removed = a.filter(f => f.path !== view.names[0] && !kept.has(f.path));
      if (removed.length) notes.push("后轮未列入的佐证 · " + removed.map(f => f.path).join("、"));
    }
    el("limits").hidden = !notes.length;
    el("limits").textContent = notes.join("\n");
  }

  function choose(view,changed) {
    reset(view);
    const a = el("before"), b = el("after");
    if (a.selectedIndex >= b.selectedIndex) {
      if (changed === "before") b.selectedIndex = a.selectedIndex + 1;
      else {
        let i = b.selectedIndex - 1;
        while (i > 0 && !view.rounds[i].canStart) --i;
        a.selectedIndex = i;
      }
    }
    view.before = view.rounds[a.selectedIndex];
    view.after = view.rounds[b.selectedIndex];
    view.pair = {projectId:view.projectId,kind:view.kind,beforeId:a.value,afterId:b.value};
    versions(view);
  }

  function valid(view,data) {
    if (!data || !Object.keys(view.pair).every(k => data[k] === view.pair[k]) || !Array.isArray(data.items) ||
        !sides.every(s => data[s]?.id === view[s].id) || !Array.isArray(data.limitations || [])) return false;
    if (view.kind === "report" && sides.some(s => {
      const t = view[s].members[0], d = data[s];
      return t.status !== d.status || (t.documentVersion && d.documentVersion !== t.documentVersion) ||
        (t.resultId && d.resultId !== t.resultId);
    })) return false;
    const ids = new Set();
    return data.items.every(item => {
      if (!item?.id || ids.has(item.id) || !Object.hasOwn(tones,item.state) ||
          (item.state === "已解决" && (data.after.status !== "completed" || !item.before?.source ||
            !item.after?.source?.locationId))) return false;
      ids.add(item.id);
      return sides.every(s => sources(item[s]).every(ref => !ref || view[s].members.some(m =>
        (!ref.taskId || m.taskId === ref.taskId) && (!ref.documentVersion || m.documentVersion === ref.documentVersion) &&
        (ref.materialPath || !ref.logicalPath || path(m) === ref.logicalPath))));
    });
  }

  async function read(view) {
    if (!live(view) || view.request) return;
    reset(view);
    versions(view);
    const controller = view.request = new AbortController();
    const timer = setTimeout(() => controller.abort(),30000);
    el("run").disabled = true;
    el("run").textContent = "正在比较…";
    try {
      const response = await Api.roundDiff(view.pair,controller.signal);
      if (!live(view) || view.request !== controller) return;
      if (controller.signal.aborted) throw new Error("读取超时，请重试。");
      if (!response.ok) throw new Error(response.error?.message || "暂时无法读取两轮清单，请重试。");
      if (!valid(view,response.data)) throw new Error("返回记录与所选项目、轮次或版次不符，请从审查历史重开。");
      view.data = response.data;
      versions(view);
      render(view);
    } catch (error) {
      if (!live(view) || view.request !== controller) return;
      el("error").textContent = error.message;
      el("error").hidden = false;
    } finally {
      clearTimeout(timer);
      if (live(view) && view.request === controller) {
        view.request = null;
        el("run").disabled = false;
        el("run").textContent = view.data ? "重新读取" : "重试";
      }
    }
  }

  function render(view) {
    const {items} = view.data;
    for (const key of ["",...Object.keys(tones)]) {
      const count = key ? items.filter(item => item.state === key).length : items.length;
      const button = actionButton((key || "全部") + " " + count,"",() => {
        view.filter = key;
        filter(view);
      });
      button.dataset.state = key;
      el("filters").append(button);
    }
    el("results").hidden = false;
    filter(view);
  }

  function filter(view,more = false) {
    if (!live(view) || !view.data) return;
    for (const button of el("filters").children)
      button.setAttribute("aria-pressed",String(view.filter === button.dataset.state));
    const query = el("search").value.trim().normalize("NFC").toLowerCase();
    const matches = view.data.items.filter(item => {
      if (view.filter && item.state !== view.filter) return false;
      if (!query) return true;
      return [item.id,item.reason,...sides.flatMap(s => {
        const issue = item[s];
        return issue ? [issue.id,issue.category,issue.ruleId,issue.reason,
          ...sources(issue).filter(Boolean).flatMap(r => [file(r),r.positionText,r.excerpt])] : [];
      })].join(" ").normalize("NFC").toLowerCase().includes(query);
    });
    const start = more ? view.count : 0;
    view.count = Math.min(matches.length,start+20);
    const list = el("list");
    if (!more) list.replaceChildren();
    for (const item of matches.slice(start,view.count)) {
      const card = node("article");
      card.dataset.state = item.state;
      card.dataset.itemId = item.id;
      const header = node("h3","","row");
      header.append(node("span",item.state,"badge " + tones[item.state]),
        item.before?.category || item.after?.category || item.before?.ruleId || item.after?.ruleId || "问题",
        node("small",item.id,"hint"));
      const columns = node("div","","round-diff-columns");
      columns.append(...sides.map(side => column(view,item,side)));
      card.append(header,node("p",item.reason),columns);
      list.append(card);
    }
    el("visible").textContent = matches.length ? "显示 " + view.count + " / " + matches.length + " 条" :
      query || view.filter ? "没有符合筛选条件的问题。" : "两轮没有可列出的问题。";
    el("more").hidden = view.count === matches.length;
    const scroll = el("scroll");
    const delta = el("results").getBoundingClientRect().top - scroll.getBoundingClientRect().top;
    if (!more && delta < 0) scroll.scrollTop += delta;
  }

  function position(ref,text = ref.positionText || ref.materialPosition || "") {
    for (const delimiter of ["、"," · "]) {
      const prefix = file(ref) + delimiter;
      if (text.startsWith(prefix)) return text.slice(prefix.length);
    }
    return text && text !== file(ref) ? text : "存档位置";
  }

  function column(view,item,side) {
    const issue = item[side], col = node("section");
    col.dataset.side = side;
    const round = view[side];
    const number = view.rounds.indexOf(round) + 1;
    const matched = side === "after" && item.state === "已解决";
    const reference = matched ? "复核通过" : issue?.id ? "意见 " + issue.id : "";
    const header = node("h4",[labels[side],"第 " + number + " 轮",reference].filter(Boolean).join(" · "));
    const version = view.kind === "report" ? view.data[side].documentVersion : round.id;
    if (version) header.append(node("small","版本 " + version.slice(-8)));
    const caption = node("div");
    caption.append(header);
    col.append(caption);
    if (!issue) {
      caption.append(node("p",item.state === "新增" ? "前轮未列出此问题。" : labels[side] + "缺少可比记录。","hint"));
      return col;
    }
    if (issue.reason && issue.reason !== item.reason) caption.append(node("p",issue.reason,"sub"));
    const refs = sources(issue);
    let i = 0;
    const more = actionButton("","plain",add);
    const citations = node("div");
    citations.append(more);
    col.append(citations);
    function add() {
      const end = Math.min(i + 20,refs.length);
      while (i < end) {
        const index = i++, ref = refs[index];
        if (!ref) continue;
        const open = actionButton("","round-diff-ref",() => evidence(view,item,side,index));
        open.dataset.side = side;
        open.dataset.index = String(index);
        open.setAttribute("aria-haspopup","dialog");
        const quote = node("span");
        putExcerpt(quote,ref,ref.excerpt);
        open.append(node("strong",file(ref) || view.names[0]),
          node("small",position(ref) + (ref.locationId ? " · 查看原文" : " · 查看存档摘录")),quote);
        more.before(open);
      }
      more.hidden = i === refs.length;
      more.textContent = "查看更多出处（" + i + " / " + refs.length + "）";
    }
    add();
    return col;
  }

  async function evidence(view,item,side,index) {
    if (!live(view)) return;
    const slots = sides.flatMap(s => sources(item[s]).map((ref,i) => ({side:s,index:i,ref}))).filter(x => x.ref);
    const at = slots.findIndex(x => x.side === side && x.index === index);
    if (at < 0) return;
    const ref = slots[at].ref;
    view.evidence?.abort();
    const controller = view.evidence = new AbortController();
    const panel = el("evidence");
    const move = slot => evidence(view,item,slot.side,slot.index);
    el("previous").disabled = at === 0;
    el("next").disabled = at === slots.length-1;
    el("previous").onclick = () => move(slots[at-1]);
    el("next").onclick = () => move(slots[at+1]);
    el("evidence-title").textContent = labels[side] + "出处 · " + (at+1) + " / " + slots.length;
    el("path").textContent = file(ref) || view.names[0];
    el("location").textContent = position(ref);
    const member = view[side].members.find(m => m.taskId === ref.taskId && m.documentVersion === ref.documentVersion);
    const roundLabel = labels[side] + " · 第 " + (view.rounds.indexOf(view[side])+1) + " 轮";
    OfficePreview.link(el("office"),ref,el("path").textContent,position(ref),roundLabel,member);
    el("version").textContent = [localDate(view[side].members[0].createdAt),"版本 " +
      (ref.documentVersion || view.data[side].documentVersion || "未记录")].join(" · ");
    const original = el("original"), message = el("fallback");
    original.replaceChildren();
    putExcerpt(original,ref,ref.excerpt);
    message.textContent = "正在核对本轮原文…";
    if (!panel.open) panel.showModal();
    original.scrollTop = panel.scrollTop = 0;
    if (!ref.taskId || !ref.documentVersion || !ref.locationId) {
      message.textContent = "旧记录缺少定位信息，显示本轮已存摘录。";
      return;
    }
    const timer = setTimeout(() => controller.abort(),15000);
    const active = () => live(view) && panel.open && view.evidence === controller;
    try {
      const response = await Api.roundDiffEvidence(view.pair,item.id,side,index,controller.signal);
      if (!active()) return;
      const data = response.data;
      const same = data?.taskId === ref.taskId && data.documentVersion === ref.documentVersion &&
        (!file(ref) || data.reportPath === file(ref)) && (!data.locationId || data.locationId === ref.locationId) &&
        (!data.projectId || data.projectId === view.projectId);
      if (!response.ok || controller.signal.aborted || !same || !data.found) {
        message.textContent = (same && data.reason) || "暂时无法核对原位置，显示本轮已存摘录。";
        return;
      }
      el("location").textContent = position(ref,data.displayText || ref.positionText);
      original.replaceChildren();
      putExcerpt(original,ref,data.excerpt || data.reviewExcerpt || ref.excerpt);
      message.textContent = "已核对" + labels[side] + "原文位置";
    } catch {
      if (active()) message.textContent = "读取原文失败，显示本轮已存摘录。";
    } finally { clearTimeout(timer); }
  }

  function bind() {
    for (const [id,handler] of [["dialog",close],["evidence",closeEvidence]]) {
      el(id).oncancel = event => { event.preventDefault(); handler(); };
    }
    el("close").onclick = close;
    el("evidence-close").onclick = closeEvidence;
    for (const side of sides) el(side).onchange = () => choose(current,side);
    el("run").onclick = () => read(current);
    el("search").oninput = () => filter(current);
    el("more").onclick = () => filter(current,true);
  }
  return {bind,close,link,index};
})();

/* ---- 定位数据规范化 ----
 * 把 BE05 LocatedRef（或固定样例中的定位对象）归一为回看卡片所需结构。
 * LocatedRef：{found, kind, excerpt, documentVersion, detail, displayText, isFallback}
 * detail 按 kind 含 pageNo/lineNo（PDF）或 sectionNo/sectionHeading/paragraphNo、
 * tableNo/row/col（表格）、figureNo/figureLabel（图）等（BE05 _build_detail）。
 */
function normalizeLocatedRef(raw) {
  if (!raw || typeof raw !== "object") return null;
  const detail = raw.detail && typeof raw.detail === "object" ? raw.detail : {};
  const norm = {
    found: raw.found !== false,
    locationId: raw.locationId || "",
    kind: raw.kind || "",
    excerpt: raw.excerpt != null ? String(raw.excerpt) : "",
    displayText: raw.displayText || raw.display || "",
    reviewExcerpt: raw.reviewExcerpt || "",
    previewDpi: raw.previewDpi || 0,
    reviewPage: raw.reviewPage || null,
    previewWarning: raw.previewWarning || "",
    figurePreview: Boolean(raw.figurePreview),
    isFallback: Boolean(raw.isFallback),
    notFoundReason: raw.notFoundReason || "",
    documentVersion: raw.documentVersion || "",
    detail,
  };
  // 受限判定：detail.pageStatus === "restricted" 或 kind=restricted（BE05 给 FE05 的口径）
  norm.restricted = detail.pageStatus === "restricted" || norm.kind === "restricted";
  return norm;
}

/* 由定位归一结果生成「文字定位」描述：优先 displayText；
 * 缺失时按 detail 字段拼装（页码+行号 / 章节+段落 / 表号行列 / 图号），R05 回退口径。 */
function locateText(norm) {
  if (!norm) return "";
  if (norm.displayText) return norm.displayText;
  const d = norm.detail || {};
  if (d.materialPath) return [d.materialPath,d.materialPosition].filter(Boolean).join(" · ");
  const parts = [];
  if (d.pageNo) parts.push(`第 ${d.pageNo} 页`);
  if (d.lineNumberReliable !== false && (d.bodyLineNo || d.lineNo)) parts.push(`第 ${d.bodyLineNo || d.lineNo} 行`);
  if (d.tableNo) {
    let s = `表 ${d.tableLabel || d.tableNo}`;
    if (d.row != null && d.col != null) s += ` 第 ${d.row + 1} 行第 ${d.col + 1} 列`;
    parts.push(s);
    if (d.rowLabel) parts.push("“" + d.rowLabel + "”行");
    if (d.columnLabel) parts.push("“" + d.columnLabel + "”列");
  } else if (d.sectionNo) {
    const head = d.sectionHeading ? `「${d.sectionHeading}」` : "";
    let s = `第 ${d.sectionNo} 章${head}`;
    if (d.paragraphNo) s += `第 ${d.paragraphNo} 段`;
    parts.push(s);
  }
  if (d.figureLabel) parts.push(`图 ${d.figureLabel}`);
  else if (d.figureNo) parts.push(`图 ${d.figureNo}`);
  if (d.footnoteNo) parts.push(`脚注 ${d.footnoteNo}`);
  if (d.appendixNo || d.appendixTitle) parts.push(d.appendixTitle || `附录 ${d.appendixNo}`);
  if (norm.restricted && d.reason) parts.push(`[受限] ${d.reason}`);
  return parts.join(" ") || norm.locationId || "（位置不可还原）";
}

/* 该定位是否需要按「受限回退」展示：isFallback 或预览受限（不显示空白，给文字定位+摘录） */
function needsFallbackDisplay(norm) {
  return Boolean(norm && (norm.isFallback || norm.restricted));
}


function evidenceIds(finding) {
  return {projectId: state.projectId, documentVersion: state.currentTask.documentVersion,
    taskId: state.currentTask.taskId, resultId: state.currentResultId, findingId: finding.id};
}

async function fetchEvidence(finding, view, relatedIndex) {
  const ids = evidenceIds(finding);
  const locId = view === "source" ? finding.source?.locationId : finding.related?.[relatedIndex]?.locationId;
  const res = await Api.getEvidence(ids, locId);
  if (res.ok && res.data?.source && res.data.documentVersion === ids.documentVersion &&
      res.data.taskId === ids.taskId && res.data.resultId === ids.resultId && res.data.projectId === ids.projectId) {
    const located = {
      source: normalizeLocatedRef(res.data.source),
      related: res.data.related.map(normalizeLocatedRef)
    };
    const edges = res.data.edges || {out: [], in: []};
    return { located, edges, source: "backend" };
  }
  // 有些历史任务没有可回看的索引，只显示当前版本清单已经保存的摘录。
  const fromSaved = item => normalizeLocatedRef({
    ...item, isFallback: true, displayText: formatSource(item), excerpt: item.excerpt || item.content || "",
  });
  return {
    located: { source: fromSaved(finding.source), related: (finding.related || []).map(fromSaved) },
    edges: {out: [], in: []}, source: "saved"
  };
}

function showEvidencePanel(trigger, records = false) {
  if (state.evidence.open) closeEvidence();
  const table = document.querySelector(".table-wrap");
  state.evidence.scrollRestore = {
    trigger, top:table.scrollTop, left:table.scrollLeft, workspace:$("workspace").scrollTop
  };
  state.evidence.open = true;
  state.evidence.focusLocationId = null;
  $("evidence-panel").classList.toggle("vision-reader", records);
  $("evidence-panel").hidden = false;
  $("evidence-panel").scrollTop = 0;
  $("evidence-jump").hidden = true;
  $("evidence-gap-note").hidden = true;
}

/* ---- 打开证据回看（从清单点击「原文位置」或「对照位置」） ---- */
async function openEvidence(findingId, view, relatedIndex, trigger) {
  const finding = state.allFindings.find((f) => f.id === findingId);
  if (!finding) return;
  showEvidencePanel(trigger);
  state.evidence.finding = finding;
  state.evidence.view = view || "source";
  state.evidence.relatedIndex = relatedIndex || 0;
  $("evidence-title").textContent = "证据回看";
  $("evidence-finding-meta").textContent = "";
  $("evidence-body").textContent = "正在回查本稿索引…";
  await renderEvidence();
}

// Reader and findings use the same panel. Load only the selected, version-bound
// page, including when the result has no findings.
function openVisionRecords() {
  const task = state.currentTask;
  if (!task?.resultId || task.resultId !== state.currentResultId) return;
  const pages = recordedPages(task);
  if (!pages.length) return;
  showEvidencePanel($("btn-vision-records"), true);
  $("evidence-title").textContent = "读图结果";
  $("evidence-finding-meta").textContent = "AI 读图记录 · 以原稿为准 · 点击原页可放大";
  const controls = document.createElement("div");
  controls.className = "row vision-controls";
  const select = document.createElement("select");
  select.id = "vision-page";
  select.setAttribute("aria-label", "选择有读图记录的 PDF 页");
  for (const d of pages) {
    const info = ["第 " + d.page + " 页", d.blocks + " 个区域", d.rows != null ? d.rows + " 行" : "",
      d.status !== "completed" ? VISION_STATES[d.status] : ""];
    select.add(new Option(info.filter(Boolean).join(" · "), d.page));
  }
  const previous = actionButton("上一页", "", () => load(select.selectedIndex - 1));
  const next = actionButton("下一页", "", () => load(select.selectedIndex + 1));
  controls.append(select, previous, next);
  const view = document.createElement("div");
  $("evidence-body").replaceChildren(controls, view);
  select.onchange = () => load(select.selectedIndex);
  select.focus({preventScroll:true});
  load(0);

  async function load(index) {
    if (!pages[index]) return;
    const {page} = pages[index];
    select.selectedIndex = index;
    previous.disabled = index === 0;
    next.disabled = index === pages.length - 1;
    const seq = ++evidenceRequest;
    visionRequest?.abort();
    visionRequest = new AbortController();
    view.textContent = "正在读取本轮记录…";
    const {ok, data, error} = await Api.getVisionPage(task, page, visionRequest.signal);
    if (seq !== evidenceRequest || task !== state.currentTask) return;
    if (!ok || data?.page !== page || !Array.isArray(data.blocks) || !data.blocks.length ||
        data.blocks.some(b => !Array.isArray(b?.columns) || !Array.isArray(b?.rows) || !b.rows.every(Array.isArray)) ||
        ["projectId","taskId","resultId","documentVersion"].some(k => data[k] !== task[k])) {
      view.textContent = error?.message || "该页记录缺失或版本不符，请从审查历史重开清单。";
      return;
    }
    const blocks = document.createElement("div");
    blocks.className = "vision-blocks";
    if (["partial","unclear"].includes(data.status) || pages[index].status !== "completed") {
      const warning = document.createElement("p");
      warning.className = "partial-note";
      warning.textContent = pages[index].reason || "此页保留了转录记录，部分内容仍需对照原稿核实。";
      blocks.append(warning);
    }
    for (const block of data.blocks) blocks.append(visionTable(block));
    const image = document.createElement("img");
    image.alt = "本轮 PDF 原稿第 " + page + " 页";
    const preview = actionButton("", "vision-original", event => {
      const rect = image.getBoundingClientRect();
      const x = event.detail ? (event.clientX - rect.left) / rect.width : 0.5;
      const y = event.detail ? (event.clientY - rect.top) / rect.height : 0.5;
      const zoomed = preview.classList.toggle("zoomed");
      preview.scrollLeft = x * image.offsetWidth - preview.clientWidth / 2;
      preview.scrollTop = y * image.offsetHeight - preview.clientHeight / 2;
      preview.title = zoomed ? "适应宽度" : "放大原页";
      preview.setAttribute("aria-pressed", String(zoomed));
    });
    preview.title = "放大原页";
    preview.setAttribute("aria-pressed", "false");
    preview.append(image);
    image.onerror = () => preview.replaceWith("原页图暂不可用，请按页码核对原稿。");
    image.src = Api.visionPreviewURL(task, page);
    view.className = "vision-page-data";
    view.replaceChildren(blocks, preview);
  }
}

function visionTable(block) {
  const region = document.createElement("section");
  const title = document.createElement("h3");
  title.textContent = [VISION_KINDS[block.kind], block.label,
    block.continuesFrom ? "续自第 " + block.continuesFrom + " 页" : "",
    block.continuationLabel !== block.label ? block.continuationLabel : "",
    block.continuedRow ? (block.continuedRowIndex > 1 ? "第 " + block.continuedRowIndex + " 行接“" : "首行接“") +
      block.continuedRow + "”" : ""].filter(Boolean).join(" · ");
  const wrap = document.createElement("div");
  wrap.tabIndex = 0;
  const table = document.createElement("table");
  table.setAttribute("aria-label", title.textContent);
  const addRow = (group, values, tag) => {
    const row = group.insertRow();
    for (const value of values) {
      const cell = document.createElement(tag);
      cell.textContent = value ?? "";
      row.append(cell);
    }
  };
  if (block.columns.length) addRow(table.createTHead(), block.columns, "th");
  const body = table.createTBody();
  for (const row of block.rows) addRow(body, row, "td");
  wrap.append(table);
  region.append(title, wrap);
  return region;
}

/* 关闭证据回看：恢复清单滚动位置与筛选（切换两端时不丢上下文） */
function closeEvidence() {
  OfficePreview.close();
  ++evidenceRequest;
  visionRequest?.abort();
  visionRequest = null;
  state.evidence.open = false;
  state.evidence.finding = null;
  state.evidence.focusLocationId = null;
  $("evidence-panel").hidden = true;
  $("evidence-body").innerHTML = "";
  const restore = state.evidence.scrollRestore;
  if (restore) {
    // 恢复打开前的滚动位置（筛选与档位保持不变）
    const table = document.querySelector(".table-wrap");
    table.scrollTop = restore.top;
    table.scrollLeft = restore.left;
    $("workspace").scrollTop = restore.workspace;
    if (restore.trigger?.isConnected) restore.trigger.focus({preventScroll:true});
  }
  state.evidence.scrollRestore = null;
}

function focusEvidenceCard(card, fromTop = false) {
  const panel = $("evidence-panel");
  if (!state.evidence.open || !card?.isConnected) return;
  panel.scrollTop = 0;
  card.tabIndex = -1;
  card.setAttribute("aria-current","location");
  card.focus({preventScroll:true});
  const start = card.getBoundingClientRect().top;
  const top = $("evidence-header").getBoundingClientRect().bottom + 12;
  if (!fromTop || start > panel.clientHeight * 0.60) panel.scrollTop = Math.max(0, start - top);
}

/* ---- 渲染证据回看面板 ---- */
async function renderEvidence() {
  const ev = state.evidence;
  const finding = ev.finding;
  if (!finding) return;


  const seq = ++evidenceRequest;
  const { located, edges, source } = await fetchEvidence(finding, ev.view, ev.relatedIndex);
  if (!ev.open || ev.finding !== finding || seq !== evidenceRequest) return;
  $("evidence-gap-note").hidden = source === "backend";
  $("evidence-gap-note").textContent = "本次索引暂时无法回查，以下内容来自本次清单已保存的摘录。";
  ev.data = { located, edges, source };

  // 问题元信息（编号、等级、类别、理由）
  $("evidence-finding-meta").textContent =
    `问题 ${finding.id} · ${finding.severity} · ${categoryLabel(finding.category)}`
    + (finding.reason ? ` · ${finding.reason}` : "");

  const body = $("evidence-body");
  body.innerHTML = "";

  // 主位置卡片
  body.appendChild(buildEvidenceCard(located.source, "source", finding, edges));

  // 对照位置：related 可能多处，全部列出
  if (located.related && located.related.length) {
    located.related.forEach((rel, i) => {
      body.appendChild(buildEvidenceCard(rel, "related", finding, null, i));
    });
  } else {
    const p = document.createElement("p");
    p.className = "evidence-note";
    p.textContent = "单处问题：无对照位置，仅显示已有证据。";
    body.appendChild(p);
  }

  // 双向跳转按钮：从证据位置可跳回问题行
  const jump = $("evidence-jump");
  jump.hidden = false;
  const backSource = $("btn-evidence-back-source");
  const isSourceView = ev.view === "source";
  backSource.hidden = isSourceView;
  if (!isSourceView) {
    backSource.onclick = () => { ev.view = "source"; ev.relatedIndex = 0; ev.focusLocationId = null; renderEvidence(); };
  }

  $("evidence-title").textContent = isSourceView
    ? "证据回看 · 主位置"
    : `证据回看 · 对照位置 ${ev.relatedIndex + 1}/${(located.related || []).length || 1}`;
  const selected = isSourceView ? body.querySelector(".is-source") :
    body.querySelectorAll(".is-related")[ev.relatedIndex];
  focusEvidenceCard(selected, isSourceView);
}

/* 构建单张证据卡片：主位置或对照位置。
 * 受限回退（R05）：isFallback/预览受限 → 文字定位（章节/图表号）+ 摘录，不显示空白。 */
function buildEvidenceCard(norm, role, finding, edges, relatedIndex, standalone = false) {
  const card = document.createElement("div");
  card.className = "evidence-card " + (role === "source" ? "is-source" : "is-related");

  const h3 = document.createElement("h3");
  const roleTag = document.createElement("span");
  roleTag.className = "evidence-role" + (role === "source" ? "" : " related");
  roleTag.textContent = role === "source" ? "主位置" : `对照 ${Number(relatedIndex || 0) + 1}`;
  h3.appendChild(roleTag);

  if (!norm || !norm.found) {
    // 定位失败（locationId 无效/跨版本）：按契约提示选取原项目与相应任务
    card.classList.add("is-fallback");
    const miss = document.createElement("span");
    miss.className = "evidence-missing";
    miss.textContent = "定位不可用：" + (norm?.notFoundReason || "该位置在当前版本中不存在。")
      + " 请核对项目与稿件版本，再从审查历史打开原任务。";
    h3.appendChild(miss);
    card.appendChild(h3);
    return card;
  }

  const posSpan = document.createElement("span");
  posSpan.className = "evidence-pos";
  const submitted = role === "source" ? finding.source : finding.related?.[relatedIndex];
  const material = norm.kind === "material" || submitted?.locator === "material";
  if (material) roleTag.textContent = "佐证 " + (Number(relatedIndex || 0) + 1);
  const readImage = norm.detail.source === "vision" ||
    (submitted?.extractedBy === "vision" && submitted.locationId === norm.locationId);
  const fallback = needsFallbackDisplay(norm);
  if (fallback) {
    roleTag.classList.add("fallback");
    roleTag.textContent += readImage ? (norm.detail.bbox ? " · 区域定位" : " · 按页定位") : " · 文字定位";
  }
  posSpan.textContent = readImage && norm.detail.pageNo ? "第 " + norm.detail.pageNo + " 页" : locateText(norm);
  const main = state.currentTask?.materials?.main;
  if (main && role === "source" && crossFile(finding) && !posSpan.textContent.includes(main))
    posSpan.textContent = main + " · " + posSpan.textContent;
  h3.appendChild(posSpan);
  const task = state.currentTask;
  const fileName = material ? norm.detail.materialPath || submitted?.materialPath :
    submitted?.reportPath || main || task?.originalName;
  if (fileName && (!norm.documentVersion || norm.documentVersion === task?.documentVersion)) {
    const button = reviewNode("button","只读预览","tinted office-open");
    button.type = "button";
    OfficePreview.link(button,{...evidenceIds(finding),locationId:norm.locationId,
      excerpt:norm.reviewExcerpt || norm.excerpt},fileName,posSpan.textContent,roleTag.textContent,task);
    if (!button.hidden) h3.append(button);
  }
  card.appendChild(h3);
  if (readImage) {
    const note = document.createElement("p");
    note.className = "vision-source";
    note.textContent = "AI 读图 · 请对照原图";
    card.append(note);
  }

  // 摘录（原句/题注/单元格文字）：任何情况下都展示，受限回退时是主要依据
  if (readImage || norm.excerpt) {
    const exc = document.createElement("div");
    exc.className = "evidence-excerpt";
    const surrounding = norm.reviewExcerpt && norm.reviewExcerpt.includes(norm.excerpt)
      ? norm.reviewExcerpt : norm.excerpt;
    const quote = norm.reviewExcerpt?.trim();
    const at = quote ? surrounding.indexOf(quote) : -1;
    if (readImage) exc.textContent = quote || norm.excerpt || submitted?.excerpt;
    else if (at >= 0 && quote !== surrounding && surrounding.lastIndexOf(quote) === at) {
      const mark = document.createElement("mark");
      mark.textContent = quote;
      exc.append(surrounding.slice(0,at), mark, surrounding.slice(at+quote.length));
    } else exc.textContent = surrounding;
    if (exc.textContent) card.appendChild(exc);
  }

  if (norm.reviewPage && norm.detail.preview) {
    const page = norm.reviewPage;
    const fixed = document.createElement("details");
    fixed.className = "word-page";
    const heading = document.createElement("summary");
    const where = norm.detail.preview;
    const pages = [page, ...(page.continuationPages || [])];
    const span = where.endPage ? page.page + "–" + where.endPage : page.page;
    heading.textContent = "查看固定预览 · 第 " + span + "/" + page.count + " 页";
    const range = document.createElement("div");
    range.className = "word-page-range";
    range.tabIndex = 0;
    range.setAttribute("role", "region");
    range.setAttribute("aria-label", "本稿固定预览第 " + span + " 页");
    for (const current of pages) {
      if (pages.length > 1) {
        const label = document.createElement("div");
        label.className = "word-page-number";
        label.textContent = "第 " + current.page + " 页";
        range.append(label);
      }
      const lines = document.createElement("ol");
      const first = current.page === where.page ? where.line : 1;
      const last = current.page === (where.endPage || where.page)
        ? where.endLine || where.line : current.lines.length;
      for (const [i, row] of current.lines.entries()) {
        const line = document.createElement("li");
        line.textContent = row.text;
        line.className = row.kind;
        line.value = i + 1;
        if (i + 1 >= first && i + 1 <= last && row.kind !== "continued-header") {
          line.classList.add("highlight");
        }
        lines.append(line);
      }
      range.append(lines);
    }
    fixed.append(heading,range);
    fixed.ontoggle = () => {
      if (fixed.open) range.querySelector(".highlight")?.scrollIntoView({block: "nearest"});
    };
    card.append(fixed);
  }
  if (!material && (norm.previewDpi || norm.figurePreview) && norm.locationId) {
    const details = document.createElement("details");
    details.className = "page-view";
    details.open = readImage && (standalone || (role === state.evidence.view &&
      (role === "source" || relatedIndex === state.evidence.relatedIndex)));
    const summary = document.createElement("summary");
    summary.textContent = norm.figurePreview ? "查看本稿图形" : "查看原页 · 第 " + norm.detail.pageNo + " 页";
    const frame = document.createElement("div");
    const image = document.createElement("img");
    image.alt = norm.figurePreview ? "原稿中的图形" : "本次审查的原始 PDF 页图";
    image.loading = "lazy";
    // Only retrieve the page belonging to this stored, server-validated finding.
    image.src = Api.previewURL(evidenceIds(finding), norm.locationId);
    image.onload = () => {
      const box = norm.detail.bbox;
      if (!box) return;
      const marker = document.createElement("span");
      const sx = norm.figurePreview ? 100 : 100 * norm.previewDpi / 72 / image.naturalWidth;
      const sy = norm.figurePreview ? 100 : 100 * norm.previewDpi / 72 / image.naturalHeight;
      marker.style.left = box.x0 * sx + "%";
      marker.style.top = box.y0 * sy + "%";
      marker.style.width = (box.x1-box.x0) * sx + "%";
      marker.style.height = (box.y1-box.y0) * sy + "%";
      frame.append(marker);
    };
    image.onerror = () => { frame.textContent = "原页图暂不可用，请按上方定位在本稿核对。"; };
    frame.append(image);
    details.append(summary, frame);
    card.append(details);
  }

  // 定位详情与回退说明
  const note = document.createElement("p");
  note.className = "evidence-note";
  if (material) {
    note.textContent = "摘录来自本轮佐证快照。请按上方相对路径和位置核对原文件。";
  } else if (fallback) {
    const bits = [];
    if (norm.previewWarning) bits.push(norm.previewWarning.replace(/。$/,""));
    else if (readImage) bits.push(norm.detail.bbox ? "框线标出本轮定位区域" : "请按页码核对原稿中的图表");
    else if (norm.isFallback && norm.kind !== "restricted") bits.push("按段落或图表编号定位");
    if (!readImage && norm.restricted) bits.push("预览受限，展示可信的文字定位和摘录");
    note.textContent = bits.join("。") + (readImage ? "。" : "。原稿只读，摘录取自本轮快照。");
  } else {
    const d = norm.detail || {};
    const bits = [];
    if (d.pageNo) bits.push(`第 ${d.pageNo} 页`);
    if (d.lineNo) bits.push(`第 ${d.bodyLineNo || d.lineNo} 行`);
    if (norm.locationId) bits.push(norm.locationId);
    note.textContent = bits.join(" · ") || norm.locationId;
  }
  card.appendChild(note);

  // 引用边（双向跳转入口）：从该位置发出的边 + 指向该位置的边
  if (edges && (edges.out.length || edges.in.length)) {
    const edgesDiv = document.createElement("div");
    edgesDiv.className = "evidence-edges";
    if (edges.out.length) {
      const t = document.createElement("div");
      t.textContent = "文内引用（由此处发出）：";
      edgesDiv.appendChild(t);
      for (const e of edges.out) {
        edgesDiv.appendChild(buildEdgeItem(e, "→"));
      }
    }
    if (edges.in.length) {
      const t = document.createElement("div");
      t.textContent = "被引用（指向此处）：";
      edgesDiv.appendChild(t);
      for (const e of edges.in) {
        edgesDiv.appendChild(buildEdgeItem(e, "←"));
      }
    }
    card.appendChild(edgesDiv);
  }

  // 对照位置卡片提供「跳回问题位置」链接（双向回看）
  if (role === "related" && !standalone) {
    const link = document.createElement("div");
    link.className = "evidence-edges";
    const a = document.createElement("button");
    a.type = "button";
    a.className = "evidence-edge-link";
    a.textContent = "回到问题位置（主位置）";
    a.onclick = () => {
      state.evidence.view = "source";
      state.evidence.focusLocationId = null;
      renderEvidence();
    };
    link.appendChild(a);
    card.appendChild(link);
  }

  return card;
}

/* 引用边条目（可点击跳转到目标位置，双向回看） */
function buildEdgeItem(edge, arrow) {
  const actionable = edge.resolved && edge.target?.locationId;
  const item = document.createElement(actionable ? "button" : "div");
  if (actionable) item.type = "button";
  item.className = "evidence-edge-item";
  const targetText = edge.target?.locationId
    ? (edge.target.kind === "table" ? `表 ${edge.target.label}`
      : edge.target.kind === "figure" ? `图 ${edge.target.label}`
      : edge.target.kind === "section" ? `第 ${edge.target.label} 章`
      : edge.target.kind === "appendix" ? `附录 ${edge.target.label}`
      : edge.target.locationId)
    : "（漏引：未解析到目标）";
  item.textContent = `${arrow} ${targetText} · ${edge.sourceExcerpt || ""}`;
  if (actionable) {
    item.className += " evidence-edge-link";
    item.onclick = () => jumpToLocation(arrow === "←" ? edge.sourceLocationId : edge.target.locationId);
  } else {
    item.className += " evidence-missing";
  }
  return item;
}

/* 双向跳转：从证据位置跳到引用目标位置（在同一回看面板内展示） */


let evidenceRequest = 0;
let visionRequest = null;
async function jumpToLocation(locationId) {
  const ev = state.evidence;
  const finding = ev.finding;
  if (!finding || !locationId) return;
  const seq = ++evidenceRequest;
  const res = await Api.getEvidence(evidenceIds(finding), locationId);
  if (!ev.open || ev.finding !== finding || seq !== evidenceRequest) return;
  const norm = res.ok ? normalizeLocatedRef(res.data.source) :
    { found: false, notFoundReason: res.error?.message || "未取得本稿定位。" };
  const source = "backend";
  const body = $("evidence-body");
  const card = buildEvidenceCard(norm, "source", finding, null);
  // 标记为跳转目标
  card.querySelector("h3").prepend(Object.assign(document.createElement("span"), {
    className: "evidence-role", textContent: "跳转目标",
  }));
  body.innerHTML = "";
  body.appendChild(card);

  // 从跳转目标可跳回原问题主位置（双向）
  const link = document.createElement("div");
  link.className = "evidence-edges";
  const a = document.createElement("button");
  a.type = "button";
  a.className = "evidence-edge-link";
  a.textContent = "回到问题位置（主位置）";
  a.onclick = () => { ev.view = "source"; ev.focusLocationId = null; renderEvidence(); };
  link.appendChild(a);
  body.appendChild(link);

  ev.data = { located: { source: norm, related: [], findingId: finding.id }, edges: { out: [], in: [] }, source };
  $("evidence-title").textContent = "证据回看 · 跳转位置";
  focusEvidenceCard(card, true);
}


/* 历史与轮次。只有同一项目、同一内容且有结果的记录能互相切换。 */
let historySeq = 0;
let historyRows = [];
let roundRows = [];

function localDate(timestamp, short = false) {
  const date = new Date(timestamp);
  if (!Number.isFinite(date.getTime())) return "时间未记录";
  const pad = value => String(value).padStart(2,"0");
  const d = [pad(date.getMonth()+1),pad(date.getDate())].join("/");
  return (short ? "" : date.getFullYear() + "/") + d + " " +
    [pad(date.getHours()),pad(date.getMinutes()),pad(date.getSeconds())].join(":");
}

function canRunHistoryTask(item) {
  if (item.status !== "queued" || PapercheckActivity.observing(item)) return true;
  if (hasModel() && state.modelConfigId === item.modelConfigId &&
      (item.pdfVision !== true || profile.imageSupported === true)) return true;
  showMessage("warn", item.modelConfigId === "rules-only" ?
    "这份旧稿尚未开始。请配置 AI 后重新选择文件。" : "请先在模型设置中选用这轮任务的原模型配置。");
  return false;
}

async function viewHistoryItem(item,event) {
  if (state.submitting || state.export.busy || item.projectId !== state.projectId || !canRunHistoryTask(item)) return;
  clearMessage();
  if (state.evidence.open) closeEvidence();
  if (state.export.open) closeExportPanel();
  await enterTask({...item}, {start:item.status === "queued" && !PapercheckActivity.observing(item),event});
}

function renderRecent() {
  const recent = $("recent-list");
  recent.replaceChildren();
  // Give a revision or a new model its own row. No side effect on hover or startup.
  for (const item of historyRows.filter(x=>x.status !== "queued").slice(0,6)) {
    const link = actionButton("", "recent-item", () => viewHistoryItem(item));
    link.dataset.task = item.taskId;
    link.classList.toggle("current", item.taskId === state.currentTask?.taskId && !state.history.open);
    const mark = document.createElement("b");
    mark.className = item.format === "pdf" ? "pdf-mark" : "docx-mark";
    mark.textContent = item.format === "pdf" ? "P" : "W";
    const note = document.createElement("span");
    const name = document.createElement("span");
    const path = item.materials?.main || item.originalName || "未命名报告";
    name.textContent = path.split("/").pop();
    const tag = document.createElement("small");
    tag.textContent = item.resultId && ReviewTracker.isReady(item) ? taskModelLabel(item, false) : historyStatus(item);
    note.append(name,tag);
    link.append(mark,note);
    link.title = [path,materialSummary(item),taskModelLabel(item),localDate(item.createdAt)]
      .filter(Boolean).join(" · ");
    const row = reviewNode("div","","recent-row");
    row.append(link);
    Trash.addMore(row,() => Trash.reviews([item]));
    recent.append(row);
  }
  $("recent").hidden = !recent.children.length;
  PapercheckActivity.marks();
}

function buildHistoryItem(item) {
  const row = document.createElement("div");
  row.className = "history-item";
  row.dataset.task = item.taskId;
  const mark = document.createElement("b");
  mark.className = item.format === "pdf" ? "pdf-mark" : "docx-mark";
  mark.textContent = item.format === "pdf" ? "PDF" : "W";
  const main = document.createElement("div");
  main.className = "hist-main";
  const name = document.createElement("span");
  name.className = "hist-name";
  name.textContent = item.materials?.main || item.originalName || "未命名报告";
  const meta = document.createElement("span");
  meta.className = "hist-meta";
  meta.textContent = [localDate(item.createdAt),"版本 " + (item.documentVersion || "").slice(-8)].join(" · ");
  main.append(name,meta);
  if (item.materials?.main) {
    const material = document.createElement("details");
    material.className = "hist-meta hist-vision hist-materials";
    const title = document.createElement("summary");
    title.textContent = materialSummary(item);
    const list = document.createElement("div");
    const paths = (item.materials.files || []).filter(f => f.path !== item.materials.main);
    list.textContent = paths.length ? paths.map(f => f.path).join("\n") : "本轮仅审查主报告。";
    if (item.materials.count > 1 && !item.comparisonId) list.textContent += "\n" + comparisonNote(item);
    material.append(title,list);
    main.append(material);
  }
  const actions = document.createElement("div");
  actions.className = "row hist-reviews";
  if (item.comparisonId) {
    const open = document.createElement("button");
    open.type = "button";
    open.className = "plain comparison-link";
    open.setAttribute("aria-haspopup","dialog");
    ComparisonReview.link(open,item);
    actions.append(open);
  }
  const compare = document.createElement("button");
  compare.className = "plain round-diff-link";
  compare.type = "button";
  compare.textContent = "比较两轮问题";
  compare.setAttribute("aria-haspopup","dialog");
  RoundDiff.link(compare,item);
  if (!compare.hidden) actions.append(compare);
  if (actions.childElementCount) main.append(actions);
  if (item.archive) {
    const note = document.createElement("div");
    note.className = "archive-note hist-archive";
    Archive.render(note,item);
    main.append(note);
  }
  const model = document.createElement("div");
  model.className = "hist-model";
  model.textContent = taskModelLabel(item,false);
  const host = document.createElement("small");
  host.textContent = item.modelIdentity?.host || "";
  model.append(host);
  const status = document.createElement("span");
  status.className = "badge " + (ReviewTracker.isReady(item) ?
    (ProgressView.limited(item) ? "partial" : "completed") : item.status);
  status.textContent = historyStatus(item);
  const start = item.status === "queued" && !PapercheckActivity.observing(item);
  const button = actionButton(item.resultId && ReviewTracker.isReady(item) ? "回看结果" : start ? "开始审查" : "查看状态",
    "plain", event => viewHistoryItem(item,event));
  const summary = visionSummary(item);
  if (summary || (start && (item.pdfVision === true || item.materials))) {
    const scope = document.createElement("span");
    scope.className = "hist-meta hist-vision";
    scope.id = "vision-" + item.taskId;
    const target = item.modelIdentity?.host ? item.modelIdentity :
      hasModel() && state.modelConfigId === item.modelConfigId && profile;
    scope.textContent = !start ? summary : target ?
      transferNotice("点击开始审查后", target, savedPlan(item), item.materials) : "请先在模型设置中选用原模型，核对发送范围。";
    button.setAttribute("aria-describedby", scope.id);
    main.append(scope);
  }
  row.append(mark, main, model, status, button);
  Trash.historyActions(row,item);
  return row;
}

function showHistoryRows() {
  const query = $("history-search").value.trim().toLowerCase();
  const rows = historyRows.filter(item => !query ||
    [item.originalName, taskModelLabel(item), item.documentVersion,item.materials?.main,
      ...(item.materials?.files || []).map(f => f.path),
      ...(item.archive?.materials?.files || []).map(f => f.archivedPath).filter(Archive.relative),
      ...(item.archive?.results?.paths || []).filter(Archive.resultPath)].join(" ").normalize("NFC").toLowerCase().includes(query.normalize("NFC")));
  $("history-source-note").textContent = query ? "找到 " + rows.length + " 条记录" : "共 " + rows.length + " 条记录";
  const list = $("history-list");
  Trash.filterSelection(rows);
  list.replaceChildren(...rows.map(buildHistoryItem));
  PapercheckActivity.marks();
  if (!rows.length) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent = query ? "没有找到匹配的审查记录。" : "本项目还没有审查记录。";
    list.append(empty);
  }
}

function updateRounds() {
  const task = state.currentTask;
  if (!task?.resultId || !state.resultHeader) return;
  const selector = $("round-select");
  const saved = historyRows.find(x => x.taskId === task.taskId && x.resultId === task.resultId);
  RoundDiff.link($("results-round-diff"),saved || task);
  const hash = saved?.sourceSha256 || task.sourceSha256;
  roundRows = hash ? historyRows.filter(x => x.projectId === task.projectId && x.sourceSha256 === hash &&
    sameMaterials(task,x) && x.resultId && ["completed","partial"].includes(x.status)) : [];
  if (!roundRows.some(x => x.taskId === task.taskId)) roundRows.unshift(task);
  selector.replaceChildren();
  roundRows.forEach((item,i) => {
    const label = "第 " + (roundRows.length-i) + " 轮 · " + taskModelLabel(item, false) +
      " · " + localDate(item.createdAt,true) + (ProgressView.limited(item) ? " · 部分完成" : "");
    selector.add(new Option(label, item.taskId));
  });
  selector.value = task.taskId;
  selector.title = taskModelLabel(task) + " · " + localDate(task.createdAt) + " · " + task.documentVersion;
  selector.disabled = roundRows.length < 2;
}

async function refreshHistory() {
  const project = state.projectId;
  const seq = ++historySeq;
  const response = project ? await Api.getProjectHistory(project) : {ok: true, data: {history: []}};
  if (seq !== historySeq || project !== state.projectId) return;
  if (!response.ok || !Array.isArray(response.data?.history)) {
    if (state.history.open) $("history-source-note").textContent = "读取历史失败，请稍后重试。";
    return;
  }
  historyRows = response.data.history.filter(item => !item.projectId || item.projectId === project)
    .reverse().map(item=>({...item, projectId:project}));
  paintHistory();
}

function paintHistory() {
  RoundDiff.index(historyRows);
  ComparisonReview.updateDiffLink();
  const task = state.currentTask;
  const saved = task && historyRows.find(row => ReviewTracker.matches(row,task) && row.resultId === task.resultId);
  if (saved) {
    task.comparisonId = saved.comparisonId;
    task.comparisonUnavailable = saved.comparisonUnavailable;
  }
  if (saved?.archive) {
    task.archive = saved.archive;
    Archive.render($("results-archive"),task);
    Archive.render($("status-archive"),task);
  }
  renderRecent();
  if (state.history.open) showHistoryRows();
  if (task && state.resultHeader) {
    updateRounds();
    renderMaterialCoverage($("results-materials"),task);
  }
  if (task) renderMaterialCoverage($("status-materials"),task);
}

async function openHistoryPanel() {
  if (state.submitting || state.export.busy) return;
  if (state.evidence.open) closeEvidence();
  closeExportPanel();
  clearMessage();
  setPage("history");
  Trash.endSelection();
  $("btn-history-select").hidden = true;
  $("history-list").replaceChildren();
  $("history-search").value = "";
  $("history-source-note").textContent = "正在读取…";
  await refreshHistory();
}

function backFromHistory() {
  const task = state.currentTask;
  if (task && state.currentResultId && state.resultHeader) {
    setPage("results");
    updateRounds();
    PapercheckActivity.presented(task);
  } else if (task?.resultId && ["completed","partial"].includes(task.status)) {
    openResultForTask();
  } else if (task) {
    showTask(task);
    PapercheckActivity.observe(task);
  } else setPage("home");
}

// 删除仅提交项目、任务版本或已核验的材料预览标识。列表重绘时按同一版本保留多选。
const Trash = (() => {
  const el = id => $("trash-" + id);
  const types = {review:"审查记录",material:"已提交材料",project:"项目"};
  const running = row => ["indexing","reviewing","aggregating"].includes(row.status) ||
    PapercheckActivity.observing(row);
  const key = row => JSON.stringify([row.taskId,row.documentVersion]);
  const selected = new Set();
  let candidates = [], writing = false, readSeq = 0;

  function reviews(rows) {
    return {
      payload:{kind:"review",projectId:rows[0].projectId,reviews:rows.map(({taskId,documentVersion}) =>
        ({taskId,documentVersion}))},
      labels:rows.map(row => [row.materials?.main || row.originalName || "未命名报告",
        localDate(row.createdAt),taskModelLabel(row,false),row.documentVersion && "版本 " + row.documentVersion.slice(-8)]
        .filter(Boolean).join(" · ")),
      blocked:rows.some(running),
      info:"记录将从「最近审查」和「审查历史」移除，已提交材料会保留。" +
        (rows.some(r => r.comparisonId) ? "同轮其他报告仍保留，成员恢复齐全后可再次查看互查。" : "")
    };
  }

  function material(m,f) {
    if (!m?.catalog || m.expired || !f || m !== pendingFile?.materials) return null;
    const version = Archive.relative(f.archivedPath) && f.archivedPath !== f.path ? " · 本版位置 " + f.archivedPath : "";
    return {
      payload:{kind:"material",projectId:state.projectId,previewId:m.previewId,fingerprint:m.fingerprint,paths:[f.path]},
      labels:[f.path + version],
      info:"只从本项目的已提交材料清单移出这份材料。各版文件和已有审查记录都会保留。"
    };
  }

  function project() {
    const p = projects.find(item => item.projectId === state.projectId);
    if (!p) return null;
    return {
      payload:{kind:"project",projectId:p.projectId,createdAt:p.createdAt},
      labels:[p.name || p.projectId],
      blocked:historyRows.some(running),
      info:"这个项目及其全部审查记录、已提交材料清单将一同移入回收站。" +
        (pendingFile ? "当前选稿会从窗口清除，恢复后请重新选择。" : "")
    };
  }

  function addMore(row,target,button) {
    if (!button) {
      button = document.createElement("input");
      button.type = "button";
      button.value = "⋯";
      button.className = "trash-more";
      button.title = "更多操作";
      button.setAttribute("aria-label",button.title + " · " + target().labels[0]);
      button.setAttribute("aria-haspopup","dialog");
      row.append(button);
    }
    const show = event => {
      const item = target();
      if (!item || item.payload.projectId !== state.projectId) return;
      event.preventDefault();
      event.stopPropagation();
      if (writing || state.submitting || state.export.open || state.evidence.open) return;
      if (ProjectDirectory.busy() || MaterialReview.loading())
        return showMessage("warn","正在更新项目材料，请稍后再试。");
      const menu = el("menu"), move = el("move");
      el("menu-name").textContent = item.labels[0];
      move.textContent = "删除" + types[item.payload.kind] + "…";
      move.disabled = Boolean(item.blocked);
      el("blocked").hidden = !item.blocked;
      el("blocked").textContent = item.blocked ? "有审查正在运行或排队，请结束后再删除。" : "";
      move.onclick = () => {
        menu.close();
        confirmMove(item);
      };
      const anchor = button.getBoundingClientRect();
      const pointer = event.type === "contextmenu" && (event.clientX || event.clientY);
      menu.showModal();
      const x = pointer ? event.clientX : anchor.right - menu.offsetWidth;
      const y = pointer ? event.clientY : anchor.bottom + 4;
      menu.style.left = Math.max(8,Math.min(x,innerWidth - menu.offsetWidth - 8)) + "px";
      menu.style.top = Math.max(8,Math.min(y,innerHeight - menu.offsetHeight - 8)) + "px";
    };
    button.onclick = show;
    row.addEventListener("contextmenu",show);
    if (!row.contains(button)) button.addEventListener("contextmenu",show);
  }

  function endSelection() {
    selected.clear();
    candidates = [];
    $("history-selection").hidden = true;
    $("btn-history-select").textContent = "多选";
    $("btn-history-select").setAttribute("aria-expanded","false");
  }

  function countSelected() {
    const box = $("history-select-all");
    box.disabled = !candidates.length;
    box.checked = candidates.length > 0 && selected.size === candidates.length;
    box.indeterminate = selected.size > 0 && !box.checked;
    $("btn-history-trash").disabled = !selected.size;
    $("history-selected").textContent = "已选 " + selected.size + " 条";
  }

  function filterSelection(rows) {
    $("btn-history-select").hidden = !historyRows.length;
    if (!historyRows.length) endSelection();
    if ($("history-selection").hidden) return;
    candidates = rows.filter(row => !running(row));
    const current = new Set(candidates.map(key));
    for (const id of selected) if (!current.has(id)) selected.delete(id);
    countSelected();
  }

  function historyActions(row,item) {
    if ($("history-selection").hidden) return addMore(row,() => reviews([item]));
    const input = document.createElement("input");
    input.type = "checkbox";
    input.className = "history-check";
    input.setAttribute("aria-label","选择 " + reviews([item]).labels[0]);
    input.disabled = running(item);
    if (input.disabled) input.title = "审查正在运行或排队";
    input.checked = selected.has(key(item));
    input.onchange = () => {
      if (input.checked) selected.add(key(item));
      else selected.delete(key(item));
      countSelected();
    };
    row.prepend(input);
  }

  function bindSelection() {
    $("btn-history-select").onclick = () => {
      if ($("history-selection").hidden) {
        $("history-selection").hidden = false;
        $("btn-history-select").textContent = "取消多选";
        $("btn-history-select").setAttribute("aria-expanded","true");
      } else endSelection();
      showHistoryRows();
    };
    $("history-select-all").onchange = event => {
      selected.clear();
      if (event.target.checked) for (const item of candidates) selected.add(key(item));
      showHistoryRows();
    };
    $("btn-history-trash").onclick = () => {
      const items = candidates.filter(item => selected.has(key(item)));
      if (items.length) confirmMove(reviews(items));
    };
  }

  function confirm(title,labels,info,button,submit) {
    el("confirm-title").textContent = title;
    el("targets").replaceChildren(...labels.map(label => reviewNode("li",label)));
    el("targets").scrollTop = 0;
    el("info").textContent = info;
    el("error").hidden = true;
    el("confirm").textContent = button;
    el("confirm").onclick = submit;
    el("confirm-dialog").showModal();
  }

  function confirmMove(item) {
    const {kind} = item.payload;
    const title = kind === "review" ? " " + item.labels.length + " 条审查记录" : types[kind];
    confirm("将" + title + "移到回收站？",item.labels,item.info + "可在回收站恢复。",
      "移到回收站",() => submit("move",item.payload));
  }

  function confirmPurge(items) {
    const projectId = state.projectId || "";
    const extra = items.some(item => item.kind === "project") ? "所选项目中的记录和材料清单也会一并清除。" : "";
    confirm("彻底删除这 " + items.length + " 项？",
      items.map(item => [types[item.kind],item.name,item.description,localDate(item.deletedAt) + " 删除"].filter(Boolean).join(" · ")),
      "应用内的这些内容将永久清除，删除后无法恢复。" + extra,
      "彻底删除",() => submit("purge",{projectId,items}));
  }

  function trashRow(item) {
    const projectId = state.projectId || "";
    const row = reviewNode("div","","trash-item");
    row.dataset.kind = item.kind;
    const copy = reviewNode("div");
    copy.append(reviewNode("strong",item.name),reviewNode("small",
      [types[item.kind],item.description,localDate(item.deletedAt) + " 删除"].filter(Boolean).join(" · ")));
    if (!item.restorable) copy.append(reviewNode("small","暂时无法恢复"));
    const actions = reviewNode("span","","row");
    const restore = actionButton("恢复","trash-restore",() => submit("restore",{projectId,items:[item]}));
    restore.disabled = !item.restorable;
    const purge = actionButton("彻底删除…","trash-purge delete-action",() => confirmPurge([item]));
    purge.setAttribute("aria-haspopup","dialog");
    actions.append(restore,purge);
    row.append(copy,actions);
    return row;
  }

  function status(text,error = false) {
    el("status").classList.toggle("err",error);
    el("status").textContent = text;
    el("reload").hidden = !error;
  }

  async function loadTrash(note = "") {
    const ticket = ++readSeq, projectId = state.projectId || "";
    const scroll = note ? el("list").scrollTop : 0;
    el("scope").textContent = projectId ? "显示「" + state.projectName +
      "」已删除的审查记录和材料，以及所有已删除的项目。" : "显示所有已删除的项目。";
    el("list").replaceChildren();
    el("purge-all").hidden = true;
    status("正在读取…");
    const res = await Api.listTrash(projectId);
    if (ticket !== readSeq || !el("dialog").open || (state.projectId || "") !== projectId) return;
    const items = res.data?.items;
    if (!res.ok || res.data?.projectId !== projectId || !Array.isArray(items) ||
        items.some(item => !item?.id || !Object.hasOwn(types,item.kind) ||
          (item.kind !== "project" && item.projectId !== projectId)) ||
        new Set(items.map(item => item.id)).size !== items.length) {
      return status(res.error?.message || "读取回收站失败，请重新读取。",true);
    }
    el("list").replaceChildren(...items.map(trashRow));
    el("list").scrollTop = scroll;
    el("purge-all").hidden = items.length < 2;
    el("purge-all").onclick = () => confirmPurge(items);
    status(note + (items.length ? "共 " + items.length + " 项" : "回收站为空。") +
      (res.data.notice ? "　" + res.data.notice : ""));
  }

  function openTrash() {
    if (writing || state.submitting || state.export.busy) return;
    el("menu").close();
    clearMessage();
    el("dialog").showModal();
    loadTrash();
  }

  function close() {
    ++readSeq;
    el("confirm-dialog").close();
    el("dialog").close();
    el("menu").close();
  }

  function bind() {
    bindSelection();
    addMore($("project-select").parentElement,project,$("btn-project-more"));
    addMore($("pending-name"),() => {
      const m = pendingFile?.materials;
      return m?.single && material(m,m.files[0]);
    },$("btn-material-more"));
    const menu = el("menu");
    menu.onclick = event => { if (event.target === menu) menu.close(); };
    menu.oncontextmenu = event => { event.preventDefault(); menu.close(); };
    menu.onkeydown = event => {
      if (!["ArrowUp","ArrowDown"].includes(event.key)) return;
      event.preventDefault();
      const move = el("move");
      (move.disabled || document.activeElement === move ? el("open") : move).focus();
    };
    window.addEventListener("resize",() => menu.close());
    $("btn-trash").onclick = $("btn-restore-project").onclick = el("open").onclick = openTrash;
    el("reload").onclick = () => loadTrash();
    el("close").onclick = () => el("dialog").close();
    el("cancel").onclick = () => el("confirm-dialog").close();
    el("dialog").onclose = () => {
      if (el("dialog").open) return;
      el("list").replaceChildren();
      el("purge-all").onclick = null;
    };
    el("confirm-dialog").onclose = () => {
      if (el("confirm-dialog").open) return;
      el("targets").replaceChildren();
      el("confirm").onclick = null;
    };
    for (const dialog of [el("confirm-dialog"),el("dialog")]) {
      dialog.addEventListener("cancel",event => { if (writing) event.preventDefault(); });
    }
  }

  function removeReviews({projectId,reviews}) {
    ++historySeq;
    const ids = new Set(reviews.map(r => r.taskId));
    const comparisons = new Set(historyRows.filter(r => ids.has(r.taskId)).map(r => r.comparisonId).filter(Boolean));
    historyRows = historyRows.filter(r => !ids.has(r.taskId));
    // 先收起受影响的入口。即使随后读取历史失败，也不会沿用旧的互查组和轮次。
    for (const item of historyRows) if (comparisons.has(item.comparisonId)) {
      delete item.comparisonId;
      item.comparisonUnavailable = true;
    }
    if (ids.has(state.currentTask?.taskId)) {
      clearCurrentReview();
      if (!state.history.open) setPage("home");
    }
    PapercheckActivity.removed(projectId,ids);
    endSelection();
    if (!state.history.open) $("history-list").replaceChildren();
    paintHistory();
  }

  function removeProject(projectId) {
    ++projectListVersion;
    ++historySeq;
    stageFile(null);
    clearCurrentReview();
    projects = projects.filter(p => p.projectId !== projectId);
    trashedProjectCount++;
    drawProjectOptions();
    setPage("home");
    selectProject(projects[0]?.projectId || null);
    restoreDraft();
    PapercheckActivity.removed(projectId);
  }

  async function refreshMaterials(delta) {
    if (pendingFile?.materials?.catalog) stageFile(null);
    const project = projects.find(p => p.projectId === state.projectId);
    const res = await Api.listProjects();
    if (project?.projectId !== state.projectId) return;
    const updated = res.data?.projects?.find(p => p.projectId === state.projectId);
    if (updated && updated.directory === project.directory) ProjectDirectory.catalog(updated);
    else {
      project.materialCount = Math.max(0,ProjectDirectory.count() + delta);
      ProjectDirectory.catalog();
    }
    if (ProjectDirectory.count() && !pendingFile && document.body.dataset.page === "home")
      await MaterialReview.catalog();
    else if (pendingFile?.materials) {
      MaterialReview.show(pendingFile.materials);
      renderModelState();
    }
  }

  async function apply(action,payload,changed) {
    const moving = action === "move";
    const kinds = new Set(moving ? [payload.kind] : payload.items.map(item => item.kind));
    if (kinds.has("project")) {
      if (moving) removeProject(payload.projectId);
      else if (action === "restore") {
        await refreshProjectOptions();
        MaterialReview.directoryChanged();
        if (state.projectId && !pendingFile) restoreDraft();
      } else {
        trashedProjectCount = Math.max(0,trashedProjectCount - payload.items.filter(i => i.kind === "project").length);
        drawProjectOptions();
      }
    }
    if (action === "purge") {
      // 永久移除材料会改变工作目录清单的版本，旧预览需一并释放。
      if (kinds.has("material") && pendingFile?.materials?.catalog) await refreshMaterials(0);
      return;
    }
    if (kinds.has("review")) {
      if (moving) removeReviews(payload);
      else PapercheckActivity.refresh();
      await refreshHistory();
    }
    if (kinds.has("material")) await refreshMaterials(moving ? -changed : changed);
  }

  async function submit(action,payload) {
    if (writing || state.submitting || (state.projectId || "") !== payload.projectId) return;
    const moving = action === "move", confirm = el("confirm-dialog");
    const fromList = action === "restore";
    if (!(fromList ? el("dialog") : confirm).open) return;
    writing = true;
    el("dialog").inert = true;
    el("confirm").disabled = el("cancel").disabled = true;
    const original = el("confirm").textContent;
    el("confirm").textContent = "正在处理…";
    el("error").hidden = true;
    if (fromList) status("正在恢复…");
    clearMessage();
    try {
      const ids = payload.items?.map(item => item.id);
      const res = moving ? await Api.moveToTrash(payload) : action === "restore" ?
        await Api.restoreTrash(payload.projectId,ids) : await Api.purgeTrash(payload.projectId,ids);
      const count = ids?.length ?? payload.reviews?.length ?? payload.paths?.length ?? 1;
      if (!res.ok || res.data?.changed !== count) {
        const error = res.error?.message || "操作结果待核对，请重新读取回收站。";
        if (fromList) return status(error,true);
        el("error").hidden = false;
        el("error").textContent = error;
        if (moving && payload.kind !== "material") refreshHistory();
        return;
      }
      await apply(action,payload,res.data.changed);
      if (!fromList) confirm.close();
      if (moving) {
        if ($("message").hidden) showMessage("ok","已移到回收站。可从「审查历史」中的回收站恢复。");
      } else await loadTrash(fromList ? "已恢复。" : "已彻底删除。");
    } finally {
      writing = false;
      el("dialog").inert = false;
      el("confirm").disabled = el("cancel").disabled = false;
      el("confirm").textContent = original;
      if (el("dialog").open && !confirm.open) el("close").focus({preventScroll:true});
    }
  }
  return {bind,close,addMore,material,reviews,historyActions,endSelection,filterSelection,busy:() => writing};
})();

function bindEvents() {
  bindModelEvents();
  bindSkillEvents();
  Trash.bind();
  $("btn-collapse").addEventListener("click", toggleSidebar);
  $("btn-new-project").addEventListener("click", selectProjectDir);
  $("project-select").addEventListener("change", event => switchProject(event.target.value));
  $("btn-home").addEventListener("click", () => {
    if (document.body.dataset.page !== "home") {
      cancelAndReturn();
    }
  });
  $("btn-review-another").addEventListener("click", cancelAndReturn);
  $("btn-history-home").addEventListener("click", openHistoryPanel);
  $("new-project-form").addEventListener("submit", createProject);
  $("close-project-dialog").addEventListener("click", () => $("new-project-dialog").close());
  $("history-search").addEventListener("input", showHistoryRows);
  $("btn-history-back").addEventListener("click", backFromHistory);
  $("round-select").addEventListener("change", event => {
    const row = roundRows.find(item => item.taskId === event.target.value);
    if (row && row.taskId !== state.currentTask?.taskId) viewHistoryItem(row);
  });
  $("btn-start-review").addEventListener("click", startStagedReview);
  MaterialReview.bind();
  ProjectDirectory.bind();
  let dragDepth = 0;
  const target = $("dropzone");
  const area = $("file-drop");
  target.addEventListener("dragenter", e => { e.preventDefault(); dragDepth++; area.classList.add("dragover"); });
  target.addEventListener("dragover", e => e.preventDefault());
  target.addEventListener("dragleave", e => {
    e.preventDefault();
    if (--dragDepth <= 0) { dragDepth = 0; area.classList.remove("dragover"); }
  });
  target.addEventListener("drop", e => {
    e.preventDefault();
    dragDepth = 0;
    area.classList.remove("dragover");
    if (state.submitting || document.querySelector("dialog[open]")) return;
    MaterialReview.drop(e.dataTransfer);
  });
  // Dropping outside the input must never navigate away from this private workspace.
  for (const event of ["drop","dragover"]) document.addEventListener(event,e=>e.preventDefault());
  $("btn-cancel").addEventListener("click", cancelAndReturn);
  $("btn-retry").addEventListener("click", retryReview);
  $("btn-cancel-retry").addEventListener("click", () => {
    renderRetryTarget();
    $("btn-retry").focus();
  });
  $("btn-reselect").addEventListener("click", () => { cancelAndReturn(); $("btn-choose-file").focus(); });
  $("btn-check-config").addEventListener("click", () => openSettings());
  $("btn-resume").addEventListener("click", resumeReview);
  $("btn-pause").addEventListener("click", pauseReview);
  $("btn-view-results").addEventListener("click", () => {
    clearMessage();
    openResultForTask({keepCache:true, keepTier:true});
  });
  $("tier-select").addEventListener("change", changeTier);
  $("filter-error").addEventListener("click", () => toggleSeverityFilter("Error"));
  $("filter-warning").addEventListener("click", () => toggleSeverityFilter("Warning"));
  $("filter-clear").addEventListener("click", clearFilters);
  $("btn-back-to-status").addEventListener("click", backToStatus);
  $("category-select").addEventListener("change", event => {
    state.filters.category = event.target.value || null;
    applyFilters();
  });
  $("btn-export-excel").addEventListener("click", () => openExportPanel("xlsx"));
  $("btn-export-word").addEventListener("click", () => openExportPanel("docx"));
  $("btn-export-confirm").addEventListener("click", confirmExport);
  $("btn-export-cancel").addEventListener("click", cancelExport);
  $("btn-export-close").addEventListener("click", closeExportPanel);
  $("export-shade").addEventListener("click", closeExportPanel);
  $("export-path").addEventListener("keydown", e => {
    if (e.key === "Enter" && !state.export.busy) { e.preventDefault(); confirmExport(); }
  });
  $("btn-evidence-close").addEventListener("click", closeEvidence);
  $("btn-vision-records").addEventListener("click", openVisionRecords);
  $("btn-evidence-back-list").addEventListener("click", closeEvidence);
  document.addEventListener("keydown", e => {
    if (e.key !== "Escape" || document.querySelector("dialog[open]")) return;
    if (state.export.open) { cancelExport(); return; }
    if (state.evidence.open) closeEvidence();
    else if (state.history.open && !$("history-selection").hidden) {
      Trash.endSelection();
      showHistoryRows();
      $("btn-history-select").focus();
    }
    else if (state.history.open) backFromHistory();
    else clearMessage();
  });
  $("message").addEventListener("click", clearMessage);
}

async function init() {
  OfficePreview.bind();
  TriageReview.bind();
  ComparisonReview.bind();
  RoundDiff.bind();
  Onboarding.init();
  bindEvents();
  setPage("home");
  renderModelState();
  await refreshProjectOptions();
  PapercheckActivity.init();
  let id;
  try {
    const limit = Number(sessionStorage.getItem("papercheck.modelCallLimit"));
    if ([24,96,240].includes(limit)) state.modelCallLimit = limit;
    if (sessionStorage.getItem("papercheck.compact") === "1") toggleSidebar();
    id = sessionStorage.getItem("papercheck.profile");
  } catch {}
  // Refresh only an already-live selection in this same window. Never contact a provider on load.
  if (/^session-[\da-f]{32}$/.test(id || "")) {
    const res = await Api.modelConfig(id);
    if (res.ok && res.data?.configured && !state.modelConfigId) {
      selectModel(res.data);
      sessionProfiles.set(id, {...res.data, saved:false, hasKey:Boolean(res.data.remote)});
    }
  }
  if (await refreshServiceState()) Onboarding.ready();
  else showMessage("error", "本机服务不可用，请重新打开工作台。");
}

document.addEventListener("DOMContentLoaded", init);
