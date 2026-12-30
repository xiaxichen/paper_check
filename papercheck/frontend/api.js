/* 和当前本机服务同源通信，上传原稿字节，浏览器负责接收导出文件。 */
const Api = (() => {
  // 页面与后端同源托管；file:// 打开时 location.origin 为 "null" 字符串，回落到默认本机端口。
  const DEFAULT_BASE = "http://127.0.0.1:8765";
  const base = (location.protocol === "http:" || location.protocol === "https:")
    ? location.origin
    : DEFAULT_BASE;

  async function request(method, path, body, signal, keepalive = false) {
    let res;
    try {
      res = await fetch(base + path, {
        method,
        headers: body === undefined ? undefined : { "Content-Type": "application/json" },
        body: body === undefined ? undefined : JSON.stringify(body),
        signal,
        keepalive,
      });
    } catch (exc) {
      if (signal && signal.aborted) return { ok: false, aborted: true };
      return { ok: false, transport: true, error: { code: "connection_failed",
        message: "无法连接本机服务。请重新打开文档自查，再从审查历史查看任务。" } };
    }
    const id = res.headers?.get?.("X-Papercheck-Trace") || "";
    const traceId = /^[0-9a-f]{16}$/.test(id) ? id : "";
    let data = null;
    try { data = await res.json(); } catch { /* 非 JSON 响应按错误处理 */ }
    if (!res.ok) {
      const err = (data && data.error) || { code: "http_" + res.status,
        message: "服务返回 HTTP " + res.status };
      return { ok: false, transport: false, status: res.status, error: err, traceId };
    }
    return { ok: true, status: res.status, data, traceId };
  }

  async function readWithTimeout(path, message) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(),15000);
    try {
      const reply = await request("GET", path, undefined, controller.signal);
      return controller.signal.aborted ? {ok:false,error:{code:"read_timeout",message}} : reply;
    } finally { clearTimeout(timer); }
  }

  async function upload(file, projectId, requestId, modelConfigId, modelCallLimit="all", pdfVision=false) {
    const response = await fetch(base + "/api/reviews/upload", {
      method: "POST", body: file,
      headers: {
        "Content-Type": "application/octet-stream",
        "X-Papercheck-Name": encodeURIComponent(file.name),
        "X-Papercheck-Project": projectId,
        "X-Papercheck-Request": requestId,
        "X-Papercheck-Model": modelConfigId,
        "X-Papercheck-Call-Limit": String(modelCallLimit),
        ...(pdfVision === true ? {"X-Papercheck-Pdf-Vision": "1"} : {}),
      },
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error?.message || "上传失败，请重试。");
    return data;
  }

  // 预览仅送达同源本机服务。Blob 保持文件顺序，不在 JS 堆里拼接整份材料。
  async function previewMaterials(kind, entries, projectId) {
    const files = entries.map(({path, file}) => ({path, size:file.size}));
    const header = new TextEncoder().encode(JSON.stringify({kind, files}));
    if (header.length > 2 * 1024 * 1024) throw new Error("文件清单过长，请缩短目录或文件名。");
    const length = new ArrayBuffer(4);
    new DataView(length).setUint32(0, header.length, false);
    const response = await fetch(base + "/api/materials/preview", {
      method:"POST", headers:{"Content-Type":"application/octet-stream",
        ...(projectId ? {"X-Papercheck-Project":projectId} : {})},
      body:new Blob([length, header, ...entries.map(entry => entry.file)]),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data?.error?.message || "材料预览失败，请核对文件后重试。");
    return data;
  }

  function comparisonPath(id) {
    return "/api/comparisons/" + encodeURIComponent(id);
  }

  async function download(ids, format, signal) {
    const path = ids.comparisonId ? comparisonPath(ids.comparisonId) : "/api/reviews/" + encodeURIComponent(ids.taskId);
    const response = await fetch(base + path + "/download", {
      method: "POST", signal, headers: {"Content-Type": "application/json"},
      body: JSON.stringify(ids.comparisonId ? {projectId:ids.projectId,resultId:ids.resultId,format,
        ...(ids.tier && ids.tier !== "strict" ? {tier:ids.tier} : {})} : {...ids,format}),
    });
    if (!response.ok) {
      const detail = await response.json();
      throw new Error(detail.error?.message || "生成文件失败。");
    }
    return response.blob();
  }

  async function downloadTriage(payload, signal) {
    const response = await fetch(base + "/api/triage/download", {
      method:"POST", signal, headers:{"Content-Type":"application/json"},
      body:JSON.stringify(payload),
    });
    const expected = payload.format === "xlsx" ? "spreadsheetml.sheet" : "wordprocessingml.document";
    const type = (response.headers.get("Content-Type") || "").split(";")[0].trim().toLowerCase();
    if (!response.ok || type !== "application/vnd.openxmlformats-officedocument." + expected)
      return {ok:false,status:response.status};
    const blob = await response.blob();
    return {ok:blob.size > 0,blob,count:response.headers.get("X-Papercheck-Count")};
  }

  function visionPath({projectId, taskId, resultId, documentVersion}, page) {
    return "/api/projects/" + encodeURIComponent(projectId) + "/pdf-vision?" +
      new URLSearchParams({taskId, resultId, documentVersion, page});
  }

  return {
    base, upload, download, previewMaterials, downloadTriage,
    listTriage: (ids,signal) => request("POST","/api/triage/list",ids,signal),
    decideTriage: (payload,signal) => request("POST","/api/triage/decide",payload,signal),
    releaseMaterials: previewId => request("POST", "/api/materials/release", {previewId}, undefined, true),
    suggestMaterials: (payload,signal) => request("POST","/api/materials/suggest",payload,signal),
    submitMaterials: payload => request("POST", "/api/reviews/materials", payload),
    getComparison: ({projectId,comparisonId},signal) => request("GET",comparisonPath(comparisonId) +
      "?" + new URLSearchParams({projectId}),undefined,signal),
    updateComparison: ({projectId,comparisonId,resultId,modelConfigId},action,signal) => request("POST",
      comparisonPath(comparisonId) + "/" + action, action === "archive" ? {projectId,resultId} :
        action === "resume" ? {projectId,modelConfigId} : {projectId},signal),
    comparisonEvidence: ({projectId,comparisonId,resultId},findingId,index,signal) => request("GET",
      comparisonPath(comparisonId) + "/evidence?" + new URLSearchParams({projectId,resultId,findingId,index}),undefined,signal),
    roundDiff: (pair,signal) => request("POST","/api/round-diff",pair,signal),
    roundDiffEvidence: (pair,itemId,side,index,signal) =>
      request("POST","/api/round-diff/evidence",{...pair,itemId,side,index},signal),
    previewOffice: (payload,signal) => request("POST","/api/office/preview",payload,signal),
    modelConfig: id => request("GET", "/api/model/capability?modelConfigId=" + encodeURIComponent(id)),
    registerModel: profile => request("POST", "/api/model/session", profile),
    profileList: () => request("GET", "/api/model/profiles"),
    modelCatalog: config => request("POST", "/api/model/catalog", config),
    testModel: profile => request("POST", "/api/model/test", profile),
    forgetProfile: modelConfigId => request("POST", "/api/model/forget", {modelConfigId}),
    releaseModel: modelConfigId => request("POST", "/api/model/release", {modelConfigId}),
    health: () => request("GET", "/api/health"),
    diagnostics: (traceId, signal) => request("GET", "/api/diagnostics" +
      (traceId ? "?" + new URLSearchParams({traceId}) : ""), undefined, signal),
    reviewSkills: () => request("GET", "/api/review-skills"),
    reviewChat: (action,body,signal) => request("POST", "/api/chat/" + action, body, signal),
    previewReviewTerms: (payload,signal) => request("POST", "/api/review-terms/preview",payload,signal),
    reviewTermsTemplate: format => request("POST", "/api/review-terms/template",{format}),
    reviewTerms: (projectId,scope) => readWithTimeout("/api/review-terms?" +
      new URLSearchParams({projectId,scope}),"词表读取超时，请重试。"),
    async saveReviewTerms(projectId,scope,terms,revision) {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(),15000);
      try {
        const response = await request("POST","/api/review-terms",{projectId,scope,terms,revision},controller.signal);
        return controller.signal.aborted ? {ok:false,transport:true,error:{code:"save_timeout",
          message:"保存等待超时，请保留草稿，重新读取词表确认。"}} : response;
      } finally { clearTimeout(timer); }
    },
    listProjects: () => request("GET", "/api/projects"),
    listTrash: projectId => readWithTimeout("/api/trash" + (projectId ?
      "?" + new URLSearchParams({projectId}) : ""), "读取回收站超时，请稍后重试。"),
    moveToTrash: payload => request("POST","/api/trash/move",payload),
    restoreTrash: (projectId,ids) => request("POST","/api/trash/restore",{projectId,ids}),
    purgeTrash: (projectId,ids) => request("POST","/api/trash/purge",{projectId,ids,confirm:true}),
    createProject: (payload) => request("POST", "/api/projects", payload),
    setDirectory: (id,directory) => request("POST","/api/projects/" + encodeURIComponent(id) + "/directory",{directory}),
    previewDirectory: id => request("POST","/api/projects/" + encodeURIComponent(id) + "/materials/preview",{}),
    currentMaterials: id => request("POST","/api/projects/" + encodeURIComponent(id) + "/materials/current",{}),
    commitMaterials: (id, batch) => request("POST","/api/projects/" + encodeURIComponent(id) + "/materials/commit",batch),
    retryArchive: ({taskId,projectId,resultId}) => request("POST","/api/reviews/" +
      encodeURIComponent(taskId) + "/archive",{projectId,resultId}),
    getProject: (projectId) => request("GET", "/api/projects/" + encodeURIComponent(projectId)),
    listTasks: (projectId) => request("GET", "/api/projects/" + encodeURIComponent(projectId) + "/tasks"),
    // BE02 创建审查。同 requestId 重发幂等：201 新建，200 返回原任务。
    reviewScope: payload => request("POST", "/api/reviews/scope", payload),
    authorizeScope: payload => request("POST", "/api/reviews/authorize", payload),
    reviewCoverage: payload => request("POST", "/api/reviews/coverage", payload),
    createReview: (payload) => request("POST", "/api/reviews", payload),
    retryReview: (payload) => request("POST", "/api/reviews/retry", payload),
    recheckReview: (payload) => request("POST", "/api/reviews/recheck", payload),
    pauseReview: (projectId, taskId) => request("POST", "/api/reviews/interrupt", { projectId, taskId }),
    // FE03 进度轮询：GET /api/reviews/<taskId>/progress?projectId=&afterSequence=
    // BE06 已实现；旧事件不覆盖新状态由调用方按 sequence 判定。
    getActivity: (id, signal) => id ?
      readWithTimeout("/api/reviews/activity?eventId=" + encodeURIComponent(id), "提醒读取超时，请稍后再试。") :
      request("GET", "/api/reviews/activity", undefined, signal),
    notifyRead: eventId => request("POST","/api/reviews/activity/read",{eventId}),
    notifyClaim: eventId => request("POST","/api/reviews/activity/claim",{eventId,channel:"app"}),
    notifyPreferences: settings => request("POST","/api/reviews/activity/preferences", settings),
    getProgress: (taskId, projectId, afterSeq, signal) => {
      const qs = new URLSearchParams({ projectId: projectId || "" });
      if (afterSeq != null) qs.set("afterSequence", String(afterSeq));
      return request("GET", "/api/reviews/" + encodeURIComponent(taskId) + "/progress?" + qs.toString(), undefined, signal);
    },
    // FE04/FE10 结果查看与切档：GET /api/reviews/<taskId>/results/<resultId>?projectId=&tier=
    // BE13 按档取数（档位递进包含）；BE06 启动编排 POST /api/reviews/start。
    getResults: (taskId, resultId, tier, projectId) => {
      const qs = new URLSearchParams({ projectId: projectId || "" });
      if (tier) qs.set("tier", tier);
      return readWithTimeout("/api/reviews/" + encodeURIComponent(taskId) + "/results/"
        + encodeURIComponent(resultId) + "?" + qs.toString(), "清单读取超时，请重新读取本轮清单。");
    },
    // FE03 启动审查：POST /api/reviews/start { projectId, taskId }
    startReview: (projectId, taskId, modelConfigId) => request("POST", "/api/reviews/start",
      { projectId, taskId, modelConfigId }),
    // FE03 恢复中断任务：POST /api/reviews/resume { projectId, taskId }
    resumeReview: (projectId, taskId, modelConfigId) => request("POST", "/api/reviews/resume",
      { projectId, taskId, modelConfigId }),
    // FE06 导出：POST /api/reviews/<taskId>/export
    // { projectId, resultId, tier, format: xlsx|docx, savePath }
    // 导出在发起时锁定结果与档位；不改任务状态；成功返回 path 与计数。
    exportResult: (taskId, payload, signal) => request("POST", "/api/reviews/"
      + encodeURIComponent(taskId) + "/export", payload, signal),
    // FE09 项目文档历史（BE12）：GET /api/projects/<id>/history
    getProjectHistory: (projectId,signal) => {
      const path = "/api/projects/" + encodeURIComponent(projectId) + "/history";
      return signal ? request("GET",path,undefined,signal) : readWithTimeout(path,"读取审查历史超时，请稍后再试。");
    },
    getVisionPage: (ids, page, signal) => request("GET", visionPath(ids, page), undefined, signal),
    visionPreviewURL: (ids, page) => base + visionPath(ids, page) + "&preview=page",
    // FE05 证据定位：GET /api/reviews/<taskId>/evidence?projectId=&documentVersion=&resultId=&findingId=&locationId=
    // 回查同版固定预览的主位置/对照位置（BE05 LocatorQuery.locate_source()/locate_related()）。
    previewURL: (ids, locationId) => {
      const args = new URLSearchParams({...ids, locationId, preview: "page"});
      return base + "/api/reviews/" + encodeURIComponent(ids.taskId) + "/evidence?" + args;
    },
    getEvidence: (ids, locationId, signal) => {
      const qs = new URLSearchParams({
        projectId: ids.projectId || "",
        documentVersion: ids.documentVersion || "",
        taskId: ids.taskId || "",
        resultId: ids.resultId || "",
        findingId: ids.findingId || "",
      });
      if (locationId) qs.set("locationId", locationId);
      return request("GET", "/api/reviews/" + encodeURIComponent(ids.taskId)
        + "/evidence?" + qs.toString(), undefined, signal);
    },
  };
})();
