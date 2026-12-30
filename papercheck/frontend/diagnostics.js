/* One local request can have several upstream calls. Keep their outcomes distinct. */
const ModelDiagnostics = (() => {
  const el = key => document.getElementById("diagnostics-" + key);
  const validId = id => typeof id === "string" && /^[a-f0-9]{16}$/.test(id);
  const labels = {
    "chat.list":"打开查证对话","chat.send":"发送查证问题","chat.events":"接收查证消息",
    "chat.stop":"停止查证","chat.source":"回看对话引用",
    "review-terms.list":"读取词表","review-terms.save":"保存词表","review-terms.preview":"预览导入词表",
    "review-terms.template":"下载词表模板",
    "service.start":"启动本机服务", "service.stop":"关闭本机服务",
    "model.profiles":"读取已存模型", "model.capability":"检查当前选用状态",
    "model.session":"验证并选用模型", "model.test":"测试连接", "model.catalog":"读取模型列表",
    "model.forget":"移除配置", "model.release":"释放临时配置",
    "review.start":"开始审查", "review.resume":"恢复审查", "review.interrupt":"暂停审查",
    "review.recheck":"换模型复审", "review.retry":"重试审查", "review.upload":"选稿提交",
    "review.create":"创建审查", "review.materials":"提交多份材料", "review.progress":"读取进度",
    "review.evidence":"回看证据", "review.results":"读取清单", "review.archive":"归档清单",
    "review.vision":"查看读图结果", "review.export":"导出清单", "review.download":"下载清单",
    "review.skills":"读取技能", "review.activity":"审查提醒", "projects.list":"读取项目",
    "projects.create":"创建项目", "projects.directory":"设置项目目录", "projects.tasks":"任务列表",
    "projects.history":"审查历史", "materials.commit":"保存材料", "materials.current":"读取已提交材料",
    "materials.preview":"预览材料", "materials.release":"关闭材料预览", "office.preview":"只读预览",
    "comparison":"报告互查", "round.diff":"两轮对比", "triage.list":"读取待核意见",
    "triage.decide":"保存人工判断", "triage.download":"导出待核意见",
    "trash.list":"读取回收站", "trash.move":"移入回收站", "trash.restore":"恢复记录", "trash.purge":"清理记录",
    "request.invalid":"未识别的请求",
  };
  const stages = {
    request:"本机接口", service:"本机服务", "profile.index":"读取配置索引",
    "profile.select":"核对模型配置", "profile.check":"检查选用状态",
    "credential.read":"读取凭据", "credential.write":"保存凭据", "credential.delete":"移除凭据",
    "model.catalog":"读取模型列表", "model.probe":"测试模型回复", "profile.activate":"启用模型",
    "profile.save":"保存模型配置", "profile.forget":"移除配置",
    "review.task":"审查任务", "review.unit":"检查单元", "review.batch":"分批核查",
    "review.pause":"保存暂停进度", "model.text":"文字模型请求", "model.vision":"图文模型请求",
  };
  const storage = {keychain:"Mac 钥匙串", dpapi:"Windows 凭据保护",temporary:"本次运行",env:"环境配置",keyless:"免密"};
  const source = {saved:"已保存", new:"新配置", temporary:"临时配置", reuse:"沿用连接", env:"环境配置"};
  const phase = {validate:"核对",connect:"建立连接",send:"发送请求",headers:"等待响应头",read:"读取响应",decode:"解析响应"};
  const outcomes = {started:"未见结束记录", ok:"成功", failed:"失败", partial:"部分完成", skipped:"跳过", cancelled:"已停止"};
  const modes = {standalone:"独立服务",workspace:"工作区版",desktop:"桌面安装版"};
  const reason = {
    thinking_rejected:"服务拒绝思考参数，请检查所选模型",
    index_invalid:"配置索引格式异常",index_missing:"无已保存配置",profile_missing:"未找到已存配置",
    profile_mismatch:"配置索引与凭据不匹配",profile_expired:"选用状态已失效",
    credential_missing:"凭据缺失",credential_unavailable:"凭据存储不可用",credential_invalid:"凭据格式异常",
    index_write_failed:"保存配置索引失败",catalog_unavailable:"服务未提供可用列表",
    connection:"连接失败",timeout:"请求超时",disconnected:"连接中断",response_json:"响应格式异常",
    invalid_json:"返回内容格式异常",truncated:"回复被截断",empty_text:"回复正文为空",configuration:"配置未就绪",
    internal_error:"本机处理异常",io_error:"本机读写异常",invalid_request:"请求未完成",
  };
  const network = {gaierror:"域名解析失败",SSLCertVerificationError:"证书验证失败",SSLError:"TLS 连接失败",
    TimeoutError:"连接或响应超时",ConnectionRefusedError:"连接被拒绝",ConnectionResetError:"连接被重置",
    RemoteDisconnected:"远端断开连接",IncompleteRead:"响应传输中断",BrokenPipeError:"连接中断"};
  const join = values => values.filter(Boolean).join(" · ");
  const tag = (name,text,cls) => reviewNode(name,text,cls);
  let selection = "", focused = "", rows = [], response = null, pending = null, trigger = null;

  function showError(id,target = "settings") {
    const button = document.getElementById(target + "-trace");
    const visible = validId(id);
    button.hidden = !visible;
    button.textContent = visible ? "查看本次诊断 · " + id : "";
    button.onclick = visible ? () => open(button,id) : null;
  }

  function clock(event,short = false) {
    const time = new Date(event.timestamp);
    if (!Number.isFinite(time.getTime())) return "";
    return short ? localDate(time,true) : localDate(time) + "." + String(time.getMilliseconds()).padStart(3,"0");
  }

  function group(events) {
    const byId = new Map();
    for (const event of events) {
      if (!validId(event.traceId) || (focused && event.traceId !== focused)) continue;
      if (!byId.has(event.traceId)) byId.set(event.traceId,[]);
      byId.get(event.traceId).push(event);
    }
    return [...byId].map(([id,events]) => {
      const first = events.at(-1), action = first.action;
      const request = events.find(e => e.stage === "request" && e.outcome !== "started");
      const task = events.find(e => e.stage === "review.task" && e.outcome !== "started");
      const failed = events.filter(e => e.outcome === "failed");
      const cause = failed.find(e => e.upstreamStatus >= 300) ||
        failed.find(e => e.stage.startsWith("model.") || e.stage.startsWith("credential.")) ||
        failed.find(e => e.stage !== "request") || failed[0];
      const end = task || request || events[0];
      const state = end.outcome === "ok" && cause ? "recovered" : end.outcome;
      const status = state === "recovered" ? "含异常" : outcomes[state] || "未完成";
      const title = labels[action] || "本机操作";
      return {id,events,action,title,request,first,cause,state,status};
    });
  }

  function description(row) {
    const e = row.cause;
    if (!e) return row.state === "ok" ? "本次操作已完成" : row.status;
    const stage = stages[e.stage] || "处理请求";
    if (e.upstreamStatus >= 300) {
      const who = e.provider === "loopback" ? "本机模型接口" : "上游模型接口";
      return stage + "时，" + who + "返回 HTTP " + e.upstreamStatus;
    }
    const fault = network[e.errorType] || reason[e.code] || e.code || "执行异常";
    if (e.stage.startsWith("credential.")) return join([storage[e.storage],stage,fault]);
    if (e.stage === "request") return join(["本机服务",e.localStatus && "HTTP " + e.localStatus,fault]);
    return join([stage,fault]);
  }

  function details(e) {
    const target = {deepseek:"DeepSeek 官方",loopback:"本机模型接口",custom:"自定义服务"}[e.provider];
    const base = e.route === "v1" ? "/v1/" : e.route === "standard" ? "/" : "…/";
    const path = e.stage === "model.catalog" ? "GET " + base + "models" :
      ["model.text","model.vision","model.probe"].includes(e.stage) ? "POST " + base + "chat/completions" : "";
    const status = e.upstreamStatus ? "模型接口 HTTP " + e.upstreamStatus : e.localStatus ? "本机 HTTP " + e.localStatus : "";
    const qty = e.stage === "profile.index" ? "份配置" : e.stage === "model.catalog" ? "个模型" :
      e.stage?.startsWith("review.") ? "条意见" : "";
    return join([status,storage[e.storage],source[e.source],target,e.model !== "other" && e.model,path,
      e.unit, {text:"本机文字",semantic:"语义",vision:"读图"}[e.role],
      e.batch && "第 " + e.batch + " 批", e.attempt && "第 " + e.attempt + " 次",
      e.workers && "并发 " + e.workers, e.imageCount && e.imageCount + " 张图",
      qty && Number.isInteger(e.count) && e.count + " " + qty,
      path && e.outcome === "failed" && !(e.phase === "headers" && e.upstreamStatus) && phase[e.phase],
      e.timeoutMs && e.outcome === "failed" && "超时设置 " + e.timeoutMs / 1000 + " 秒",
      e.modelListed === true && "列表含目标模型",e.modelListed === false && "列表未列出目标模型",
      Number.isSafeInteger(e.total_tokens) && "模型用量 " + e.total_tokens.toLocaleString() + " Token",
      e.taskRef && e.stage === "review.task" && "任务标记 " + e.taskRef,
      e.code && !e.code.startsWith("http_") && (reason[e.code] || e.code),
      e.errorType && e.errorType !== "ApiError" && e.errorType,
      Number.isInteger(e.osStatus) && "OSStatus " + e.osStatus,
      e.component && e.line && e.component + ".py " + e.line + " 行"]);
  }

  function resetCopy() {
    el("manual").hidden = true;
    el("plain").value = "";
    el("copy").disabled = true;
  }

  function select(row) {
    resetCopy();
    selection = row?.id || "";
    const panel = el("detail");
    panel.replaceChildren();
    el("board").hidden = !row;
    if (!row) return;
    el("select").value = row.id;
    for (const button of el("list").children) button.setAttribute("aria-pressed",String(button.dataset.trace === row.id));
    const header = tag("div","","diagnosis " + row.state);
    const first = row.first;
    header.append(tag("h3",description(row)),tag("p",join([row.title,row.status,
      row.request?.localStatus && "本机 HTTP " + row.request.localStatus,
      first.platform, first.version, modes[first.mode]])),tag("p","诊断编号 " + row.id));
    panel.append(header);
    const timeline = tag("ol","","log-events");
    const steps = new Set();
    const visible = [];
    for (const e of row.events) {
      const key = e.spanId || e.stage;
      if (e.outcome === "started" && steps.has(key)) continue;
      steps.add(key);
      visible.push(e);
    }
    for (const e of visible.reverse()) {
      const li = tag("li","",e.outcome);
      const meta = tag("div","","log-line");
      meta.append(tag("strong",stages[e.stage] || "本机步骤"),tag("span",outcomes[e.outcome]),
        tag("time",join([clock(e).slice(11),Number.isFinite(e.durationMs) && e.durationMs + " ms"])));
      li.append(meta);
      const line = details(e);
      if (line) li.append(tag("p",line));
      timeline.append(li);
    }
    panel.append(timeline);
    if (response.truncated && !focused && !row.events.some(e => e.stage === "request" && e.outcome === "started")) {
      panel.append(actionButton("按编号查找较早步骤","plain",() => load(row.id)));
    }
    panel.scrollTop = 0;
    el("copy").disabled = false;
  }

  function status(message) {
    const problem = response?.unavailable || response?.writeFailures;
    el("status").classList.toggle("problem",Boolean(problem));
    el("status").textContent = join([message,problem && "部分日志未能读写，当前显示可用记录",
      response?.writeFailures && "未写入的步骤仅在本次运行中保留",
      response?.truncated && "仅显示最近的记录"]);
  }

  function render() {
    const filter = el("filter").value;
    const shown = rows.filter(r => filter === "all" || (filter === "failed" ?
      r.cause || r.state === "partial" : r.action.startsWith(filter + ".")));
    const buttons = document.createDocumentFragment(),options = document.createDocumentFragment();
    for (const row of shown) {
      const button = actionButton("","log-item",() => { select(row); status(""); });
      button.dataset.trace = row.id;
      button.append(tag("strong",row.title),tag("span",join([clock(row.first,true),row.status]),row.state));
      buttons.append(button);
      options.append(new Option(join([row.title,clock(row.first,true),row.status]),row.id));
    }
    el("list").replaceChildren(buttons);
    el("select").replaceChildren(options);
    const preferred = shown.find(r => r.id === selection) || shown.find(r =>
      ["model.session","model.test","model.catalog","review.start","review.resume"].includes(r.action) || r.cause);
    select(preferred || shown[0]);
    if (preferred) el("list").querySelector('[aria-pressed="true"]')?.scrollIntoView({block:"nearest"});
    status(shown.length ? "" : focused ? "未找到该次操作，记录可能已轮换。" : "当前筛选下暂无诊断记录。");
  }

  async function load(id = "") {
    const wanted = id || selection;
    pending?.abort();
    focused = id;
    rows = [];
    response = null;
    select(null);
    el("list").replaceChildren();
    el("select").replaceChildren();
    el("storage").textContent = "";
    el("all").hidden = !id;
    el("filter").hidden = Boolean(id);
    el("filter").disabled = true;
    if (id) el("filter").value = "all";
    status("正在读取本机诊断记录…");
    const controller = pending = new AbortController();
    const timer = setTimeout(() => controller.abort(),15000);
    try {
      const res = await Api.diagnostics(id,controller.signal);
      if (pending !== controller) return;
      if (!res.ok || controller.signal.aborted || !Array.isArray(res.data?.events)) throw new Error();
      response = res.data;
      el("storage").textContent = "数据目录内 diagnostics 文件夹，最多保留 " +
        response.fileCount + " 份，每份 " + Math.round(response.fileBytes / 1048576) + " MiB。";
      rows = group(response.events);
      selection = wanted;
      render();
    } catch {
      if (pending === controller) status("读取失败，请确认本机服务已连接后刷新。");
    } finally {
      clearTimeout(timer);
      if (pending === controller) {
        el("filter").disabled = false;
        pending = null;
      }
    }
  }

  async function copy() {
    const row = rows.find(r => r.id === selection);
    if (!row) return;
    const value = ["文档自查 · " + row.title,"诊断编号 " + row.id,description(row),
      ...row.events.slice().reverse().map(e => JSON.stringify(e))].join("\n");
    try {
      await navigator.clipboard.writeText(value);
      if (rows.includes(row) && row.id === selection) status("本次诊断已复制。");
    } catch {
      if (!rows.includes(row) || row.id !== selection) return;
      el("manual").hidden = false;
      el("plain").value = value;
      el("plain").select();
      status("已选中本次诊断，请按系统复制快捷键。");
    }
  }

  function open(button,id = "",filter = "all") {
    trigger = button;
    el("filter").value = filter;
    el("dialog").showModal();
    load(id);
  }

  function close() {
    pending?.abort();
    pending = response = null;
    rows = [];
    focused = "";
    select(null);
    el("list").replaceChildren();
    el("select").replaceChildren();
    status("");
    el("dialog").close();
    trigger?.focus({preventScroll:true});
    trigger = null;
  }

  function bind() {
    $("btn-diagnostics").onclick = e => open(e.currentTarget);
    $("btn-failure-diagnostics").onclick = e => open(e.currentTarget,"","review");
    el("close").onclick = close;
    el("dialog").oncancel = e => { e.preventDefault(); close(); };
    el("refresh").onclick = () => load(focused);
    el("all").onclick = () => load();
    el("filter").onchange = render;
    el("select").onchange = () => { select(rows.find(r => r.id === el("select").value)); status(""); };
    el("copy").onclick = copy;
  }
  return {bind,showError};
})();
