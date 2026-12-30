/* 本机审查词表。只在主动打开时读取，提交时使用打开该表的项目标识和修订号。 */
document.addEventListener("DOMContentLoaded", () => {
  const el = name => document.getElementById("terms-" + name);
  const dialog = document.getElementById("review-terms-dialog");
  const launch = document.getElementById("btn-review-terms");
  const help = document.getElementById("btn-tour-terms");
  const input = el("input"), search = el("search"), ask = el("confirm");
  const scopes = ["project","personal"];
  const max = 2000, pageSize = 30;
  const initial = "保存后用于新建审查，历史清单保持原样。";
  const importer = el("import-dialog");
  const bridge = window.webkit?.messageHandlers?.papercheckTerms;
  let view = null, importing = null;

  function note(text,tone = "") {
    el("status").textContent = text;
    el("status").dataset.tone = tone;
  }

  function confirm(title,description,accept,done) {
    if (ask.open) return;
    el("confirm-title").textContent = title;
    el("confirm-description").textContent = description;
    el("accept").textContent = accept;
    el("accept").onclick = () => {
      ask.close();
      done();
    };
    ask.showModal();
  }

  const same = (a,b) => a.length === b.length && a.every((word,i) => word === b[i]);
  const changed = () => !same(view.saved,view.words);
  const staged = () => input.value !== (view.words[view.edit] ?? "");
  const ready = () => view && view.loaded && !view.saving;
  const current = owner => view === owner && dialog.open;
  function leave(action) {
    if (!view || ask.open || importer.open || view.saving) return;
    if (!changed() && !staged()) return action();
    confirm("放弃未保存的修改？","本次编辑和输入内容会丢失。可先返回保存当前词表。","放弃修改",action);
  }

  function sync() {
    const editing = view.edit >= 0;
    el("label").textContent = editing ? "编辑词条" : "新增词条";
    el("rules").textContent = editing ? "每次编辑一个词条，区分大小写" : "每行一个，区分大小写，每个最多 100 字符";
    el("add").textContent = editing ? "应用修改" : "加入列表";
    el("add").disabled = !ready() || !input.value.trim();
    el("cancel-edit").hidden = !editing;
    el("save").disabled = !ready() || (!changed() && !staged());
    el("save").textContent = view.saving ? "正在保存…" : "保存词表";
    el("clear").disabled = !ready() || editing || !view.words.length || !!input.value || !!search.value.trim();
    el("clear").title = search.value.trim() ? "先清除搜索，再清空整个词表" : "清空当前范围的所有词条";
    for (const button of el("list").querySelectorAll("button")) {
      button.disabled = editing || Boolean(input.value);
      button.title = button.disabled ? "请先完成输入或编辑" : "";
    }
    search.disabled = editing;
    for (const id of ["prev","next"]) el(id).disabled = editing || el(id).dataset.allowed !== "true";
    for (const scope of scopes) {
      const selected = view.scope === scope;
      el(scope).disabled = view.saving || (scope === "project" && !state.projectId);
      el(scope).setAttribute("aria-selected",String(selected));
      el(scope).tabIndex = selected ? 0 : -1;
    }
    el("panel").setAttribute("aria-labelledby","terms-"+view.scope);
    el("panel").setAttribute("aria-busy",String(view.saving || view.loading));
    el("editor").inert = view.saving;
    el("close").disabled = view.saving;
    help.disabled = view.saving || view.loading;
    el("reload").disabled = view.saving || view.loading;
    el("import").disabled = !ready() || editing || Boolean(input.value);
    el("import").title = editing || input.value ? "先完成本次输入或编辑" : "导入到当前词表草稿";
    for (const fmt of ["csv","xlsx"]) el("template-" + fmt).disabled = view.saving || Boolean(view.downloading);
  }

  function edit(i) {
    view.edit = i;
    input.value = view.words[i] ?? "";
    sync();
    note(i < 0 ? initial : "修改后点「应用修改」或直接保存词表。");
    input.focus();
    input.select();
  }

  function action(text,handler) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "plain";
    button.textContent = text;
    button.onclick = handler;
    return button;
  }

  function render() {
    const query = search.value.trim().toLowerCase();
    const rows = [];
    view.words.forEach((word,i) => {
      if (word.toLowerCase().includes(query)) rows.push(i);
    });
    const pages = Math.ceil(rows.length / pageSize);
    view.page = Math.max(0,Math.min(view.page,pages-1));
    const offset = view.page * pageSize;
    el("count").textContent = query ? "匹配 " + rows.length + " / " + view.words.length :
      "词条 " + view.words.length + " / " + max;
    const items = rows.slice(offset,offset + pageSize).map(i => {
      const row = document.createElement("div"), word = document.createElement("bdi");
      row.setAttribute("role","listitem");
      word.textContent = view.words[i];
      row.append(word,action("编辑",() => edit(i)),action("移除",() => {
        view.words.splice(i,1);
        render();
        note("已从列表移除。保存后生效。");
        el("list").focus({preventScroll:true});
      }));
      return row;
    });
    if (!items.length) {
      const p = document.createElement("p");
      p.textContent = query ? "没有匹配的词条，试试其他关键词。" : "词表为空。可以在上方输入术语，或粘贴多行词表。";
      items.push(p);
    }
    el("list").replaceChildren(...items);
    el("list").scrollTop = 0;
    el("pager").hidden = pages <= 1;
    el("page").textContent = "第 " + (view.page + 1) + " / " + pages + " 页";
    el("prev").dataset.allowed = String(view.page > 0);
    el("next").dataset.allowed = String(view.page < pages-1);
    sync();
  }

  function invalid(message) {
    note(message,"error");
    input.focus();
    return false;
  }

  function add() {
    if (!ready()) return false;
    const lines = input.value.split(/\r\n?|\n/u), unique = new Set();
    let count = 0;
    for (let i=0;i<lines.length;i++) {
      const raw = lines[i], term = raw.trim(), at = "第 " + (i+1) + " 行";
      if (/[\p{Cc}\p{Cf}\p{Cs}\p{Zl}\p{Zp}]/u.test(raw)) return invalid(at + "含制表符或控制符，请移除。");
      if (!term) continue;
      if (Array.from(term).length > 100) return invalid(at + "超过 100 个字符。");
      if (!/\p{L}/u.test(term)) return invalid(at + "请至少包含一个汉字或字母。");
      count++;
      unique.add(term);
      if (unique.size > max) return invalid("每份词表最多 " + max + " 条，请减少输入。");
    }
    if (!count) return invalid("请输入词条，每行一个。");
    let index;
    if (view.edit >= 0) {
      if (count !== 1) return invalid("编辑时请只输入一个词条。");
      const [term] = unique, old = view.words.indexOf(term);
      if (old !== -1 && old !== view.edit) return invalid("词表中已有此词，请检查后再修改。");
      index = view.edit;
      view.words[index] = term;
      view.edit = -1;
      note(changed() ? "已更新列表。保存后生效。" : "词条未变化。");
    } else {
      const existing = new Set(view.words);
      const entries = [...unique].filter(word => !existing.has(word));
      if (entries.length + existing.size > max)
        return invalid("每份词表最多 " + max + " 条，当前还可加入 " + (max-existing.size) + " 条。");
      view.words.unshift(...entries);
      index = 0;
      note("已加入 " + entries.length + " 条" + (count > entries.length ? "，跳过重复 " + (count-entries.length) + " 条" : "") +
        (changed() ? "。保存后生效。" : "。"));
    }
    input.value = search.value = "";
    view.page = Math.floor(index / pageSize);
    render();
    return true;
  }

  function valid(owner,data) {
    return data?.scope === owner.scope && (data.projectId == null || data.projectId === owner.id) &&
      typeof data.revision === "string" && Array.isArray(data.terms) && data.terms.length <= max &&
      data.terms.every(word => typeof word === "string") && new Set(data.terms).size === data.terms.length;
  }

  async function load(scope) {
    const id = scope === "project" ? state.projectId : "";
    if (scope === "project" && !id) return;
    const owner = view = {id,scope,edit:-1,page:0,words:[],saved:[],loading:true,saving:false,loaded:false};
    input.value = search.value = "";
    el("list").replaceChildren();
    el("scope").textContent = scope === "project"
      ? "仅用于「" + (state.projectName || id) + "」，与个人通用词表一起生效。"
      : state.projectId ? "用于所有个人项目。各项目还会使用自己的词表。" : "暂无项目。个人通用词表会用于以后创建的项目。";
    el("editor").hidden = el("reload").hidden = true;
    note("正在读取本机词表…");
    sync();
    let reply;
    try { reply = await Api.reviewTerms(id,scope); } catch {}
    if (!current(owner)) return;
    view.loading = false;
    if (!reply?.ok || !valid(owner,reply.data)) {
      note(reply?.error?.message || "词表读取失败，请检查本机服务后重试。","error");
      el("reload").hidden = false;
    } else {
      view.loaded = true;
      view.revision = reply.data.revision;
      view.words = [...reply.data.terms];
      view.saved = [...view.words];
      el("editor").hidden = false;
      note(initial);
      render();
    }
    sync();
  }

  async function save() {
    if (!ready() || ask.open) return;
    if (view.id && state.projectId !== view.id)
      return note("当前项目已切换。请先保留草稿，再重新打开对应项目。","error");
    if ((input.value || view.edit >= 0) && !add()) return;
    if (!changed()) return;
    const owner = view;
    view.saving = true;
    sync();
    note("正在本机保存…");
    let reply;
    try { reply = await Api.saveReviewTerms(view.id,view.scope,[...view.words],view.revision); } catch {}
    if (!current(owner)) return;
    view.saving = false;
    const saved = reply?.ok && valid(owner,reply.data) && new Set(reply.data.terms);
    if (!saved || saved.size !== view.words.length || view.words.some(word => !saved.has(word))) {
      note(reply?.error?.message || "保存结果待确认。请保留草稿后重新读取。","error");
      el("reload").hidden = false;
    } else {
      view.saved = [...view.words];
      view.revision = reply.data.revision;
      note("已保存 " + view.saved.length + " 条。新建审查时生效。","saved");
      el("reload").hidden = true;
    }
    sync();
    (changed() ? el("save") : el("close")).focus({preventScroll:true});
  }

  function changeTab(scope) {
    if (scope === view.scope || el(scope).disabled) return;
    leave(() => {
      load(scope);
      el(scope).focus({preventScroll:true});
    });
  }

  async function downloadTemplate(format) {
    if (!view || view.downloading || view.saving) return;
    const owner = view;
    owner.downloading = true;
    sync();
    note("正在准备 " + format.toUpperCase() + " 模板…");
    try {
      const reply = await Api.reviewTermsTemplate(format);
      if (!current(owner)) return;
      const data = reply?.data;
      if (!reply?.ok || data?.format !== format || !data.content)
        throw new Error(reply?.error?.message || "模板下载失败，请稍后重试。");
      if (bridge) {
        const result = await bridge.postMessage({action:"save",format,content:data.content});
        if (current(owner)) note(result?.saved ? "已保存「" + result.name + "」。填好后可从这里导入。" :
          "已取消模板保存。",result?.saved ? "saved" : "");
      } else {
        const bytes = Uint8Array.from(atob(data.content), c => c.charCodeAt(0));
        const link = document.createElement("a");
        link.href = URL.createObjectURL(new Blob([bytes], {type:data.mime}));
        link.download = "审查词表模板." + format;
        document.body.append(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(link.href),60000);
        note("已请求下载 " + format.toUpperCase() + " 模板。填好后可从这里导入。");
      }
    } catch (error) {
      if (current(owner)) note(error?.message || "模板保存失败，请重试。","error");
    } finally {
      owner.downloading = false;
      if (current(owner)) sync();
    }
  }

  const isImporting = job => job && job === importing && importer.open && current(job.owner);
  function importNote(message, error = false) {
    el("import-status").textContent = message;
    el("import-status").dataset.tone = error ? "error" : "";
  }

  function clearPreview() {
    el("merge").disabled = true;
    el("merge").textContent = "加入草稿";
    el("table").hidden = el("summary").hidden = el("import-pager").hidden = true;
    el("empty").hidden = true;
    el("rows").replaceChildren();
  }

  function closeImport() {
    if (!importing) return;
    importing.controller?.abort();
    importing = null;
    importer.close();
    clearPreview();
    el("file").value = el("file-name").textContent = el("import-target").textContent = "";
    el("column").replaceChildren();
    el("sheet").replaceChildren();
    if (view) el("import").focus({preventScroll:true});
  }

  function openImport() {
    if (!ready() || el("import").disabled || importing) return;
    importing = {owner:view, controller:null, source:null, data:null, page:0, filter:"all"};
    el("import-target").textContent = "目标词表 · " + (view.scope === "personal" ? "个人通用" :
      "当前项目「" + (state.projectName || view.id) + "」") + "　草稿已有 " + view.words.length + " 条";
    clearPreview();
    el("options").hidden = true;
    el("import-help").hidden = false;
    el("file-name").textContent = "CSV 或 XLSX，最大 4 MiB";
    el("pick").textContent = "选择词表文件";
    el("pick").disabled = false;
    importNote("每份词表最多 2,000 条。");
    importer.showModal();
  }

  function showRows() {
    const job = importing, data = job?.data;
    if (!data) return;
    const labels = {new:"新增",existing:"已存在，跳过",duplicate:"文件内重复",invalid:"异常"};
    const entries = job.filter === "all" ? data.rows : data.rows.filter(row => row.status === job.filter);
    const offset = job.page * pageSize;
    el("rows").replaceChildren(...entries.slice(offset,offset + pageSize).map(row => {
      const tr = document.createElement("tr");
      tr.dataset.kind = row.status;
      for (const value of [row.row,row.value || "—",labels[row.status] + (row.reason ? " · " + row.reason : "")]) {
        const td = document.createElement("td");
        td.textContent = value;
        tr.append(td);
      }
      return tr;
    }));
    el("empty").hidden = entries.length > 0;
    el("empty").textContent = data.total ? "没有这类记录。" : "这列还没有词条，请核对工作表、词条列和表头。";
    for (const button of el("summary").querySelectorAll("button")) {
      const key = button.dataset.kind;
      button.setAttribute("aria-pressed", String(job.filter === key));
      button.querySelector("b").textContent = key === "all" ? data.total : data.counts[key];
    }
    const pages = Math.ceil(entries.length / pageSize);
    el("import-page").textContent = "第 " + (job.page + 1) + " / " + pages + " 页";
    el("import-pager").hidden = pages <= 1;
    el("import-prev").disabled = !job.page;
    el("import-next").disabled = job.page + 1 >= pages;
    el("table").hidden = el("summary").hidden = false;
    el("table").scrollTop = 0;
  }

  function showPreview(data) {
    const job = importing;
    job.data = data;
    job.page = 0;
    job.filter = "all";
    if (data.format === "csv") {
      el("encoding").value = data.encoding;
    } else {
      el("sheet").replaceChildren(...data.sheets.map(name => new Option(name,name)));
      el("sheet").value = data.sheet;
    }
    const columns = document.createDocumentFragment();
    for (const c of data.columns) columns.append(new Option(c.letter + (c.title ? " · " + c.title : ""),c.index));
    el("column").replaceChildren(columns);
    el("column").value = String(data.column);
    el("header").checked = data.hasHeader;
    showRows();
    el("merge").disabled = data.counts.new === 0 || data.over > 0;
    el("merge").textContent = data.counts.new > 0 ? "加入草稿 " + data.counts.new + " 条" : "加入草稿";
    const skipped = data.total - data.counts.new;
    if (data.over) {
      importNote("还可加入 " + data.capacity + " 条，超出容量 " + data.over + " 条。请精简文件后重选。",true);
    } else if (!data.counts.new) {
      importNote(data.total ? "没有可新增的词条。请检查重复或异常行。" : "可更改选列或重新选择文件。");
    } else {
      importNote((skipped ? "跳过 " + skipped + " 条。":"") + "合并后共 " + (job.owner.words.length + data.counts.new) +
        " 条，保存后生效。");
    }
  }

  async function preview(options) {
    const job = importing;
    if (!isImporting(job) || !job.source) return;
    job.controller?.abort();
    const controller = job.controller = new AbortController();
    const owner = job.owner;
    job.data = null;
    clearPreview();
    el("options").hidden = true;
    el("import-help").hidden = true;
    el("pick").disabled = true;
    el("pick").textContent = "重新选择";
    importNote("正在本机读取词条…");
    const timer = setTimeout(() => controller.abort(),30000);
    try {
      const result = await Api.previewReviewTerms({scope:owner.scope,projectId:owner.id,revision:owner.revision,
        terms:owner.words,format:job.source.format,content:job.source.content,...options},controller.signal);
      if (!isImporting(job) || job.controller !== controller) return;
      const data = result?.data;
      if (controller.signal.aborted) throw new Error("读取超时，请精简文件后重试。");
      if (!result?.ok || data?.scope !== owner.scope || data.projectId !== owner.id || data.revision !== owner.revision ||
          data.format !== job.source.format || !Array.isArray(data.rows) || data.total !== data.rows.length ||
          !data.counts || Object.values(data.counts).reduce((a,b) => a+b,0) !== data.total)
        throw new Error(result?.error?.message || "预览结果异常，请重新选择词表文件。");
      showPreview(data);
    } catch (error) {
      if (isImporting(job) && job.controller === controller) {
        job.data = null;
        clearPreview();
        importNote(error?.message || "预览失败，请检查文件后重试。",true);
      }
    } finally {
      clearTimeout(timer);
      if (isImporting(job) && job.controller === controller) {
        el("pick").disabled = false;
        const csv = job.source.format === "csv";
        el("options").hidden = !csv && !job.data && !el("sheet").options.length;
        el("charset").hidden = !csv;
        el("worksheet").hidden = csv;
        el("column-label").hidden = el("header-label").hidden = !job.data;
      }
    }
  }

  function selected(job, file) {
    if (!isImporting(job) || !file || file.cancelled) return;
    job.source = file;
    el("sheet").replaceChildren();
    el("encoding").value = "auto";
    el("file-name").textContent = file.name;
    preview({});
  }

  async function pick() {
    const job = importing;
    if (!isImporting(job)) return;
    if (!bridge) {
      el("file").value = "";
      el("file").click();
      return;
    }
    try {
      selected(job,await bridge.postMessage({action:"pick"}));
    } catch (error) {
      if (isImporting(job)) failedSelection(error?.message || "文件读取失败，请重新选择。");
    }
  }

  function failedSelection(message) {
    importing.source = importing.data = null;
    el("file-name").textContent = "CSV 或 XLSX，最大 4 MiB";
    el("options").hidden = true;
    clearPreview();
    importNote(message,true);
  }

  el("file").onchange = () => {
    const job = importing, file = el("file").files[0];
    if (!isImporting(job) || !file) return;
    const format = file.name.split(".").pop().toLowerCase();
    if (!["csv","xlsx"].includes(format) || !file.size || file.size > 4 * 1024 * 1024)
      return failedSelection("请选择有内容且不超过 4 MiB 的 CSV 或 XLSX 词表。");
    el("pick").disabled = true;
    clearPreview();
    const reader = new FileReader();
    reader.onload = () => selected(job,{format,name:file.name,content:reader.result.split(",")[1]});
    reader.onerror = () => {
      if (isImporting(job)) {
        el("pick").disabled = false;
        failedSelection("文件读取失败，请重新选择。");
      }
    };
    reader.readAsDataURL(file);
  };

  function merge() {
    const job = importing;
    if (!isImporting(job) || !job.data || el("merge").disabled || !ready()) return;
    if (view.id && state.projectId !== view.id)
      return importNote("当前项目已切换，请从目标项目重新导入。",true);
    const words = job.data.rows.filter(row => row.status === "new").map(row => row.value);
    const merged = [...view.words,...words];
    if (!words.length || words.length !== job.data.counts.new || merged.length > max ||
        merged.length !== new Set(merged).size) return importNote("草稿已变化，请重新预览后再加入。",true);
    view.page = Math.floor(view.words.length / pageSize);
    view.words = merged;
    search.value = "";
    closeImport();
    render();
    note("已追加 " + words.length + " 条到草稿。核对后点「保存词表」生效。");
    el("save").focus({preventScroll:true});
  }

  for (const fmt of ["csv","xlsx"]) el("template-" + fmt).onclick = () => downloadTemplate(fmt);
  el("import").onclick = openImport;
  el("import-cancel").onclick = el("import-close").onclick = closeImport;
  importer.oncancel = e => { e.preventDefault(); closeImport(); };
  el("pick").onclick = pick;
  el("merge").onclick = merge;
  el("sheet").onchange = () => preview({sheet:el("sheet").value});
  el("encoding").onchange = () => preview({encoding:el("encoding").value});
  el("column").onchange = el("header").onchange = e => preview({
    ...(importing.source.format === "csv" ? {encoding:el("encoding").value} : {sheet:el("sheet").value}),
    column:Number(el("column").value),...(e.target === el("header") ? {hasHeader:el("header").checked} : {})
  });
  for (const button of el("summary").querySelectorAll("button")) button.onclick = () => {
    importing.page = 0;
    importing.filter = button.dataset.kind;
    showRows();
  };
  el("import-prev").onclick = () => { importing.page--; showRows(); };
  el("import-next").onclick = () => { importing.page++; showRows(); };

  function close() {
    view = null;
    dialog.close();
    input.value = search.value = "";
    el("list").replaceChildren();
    el("scope").textContent = "";
    launch.focus({preventScroll:true});
  }

  launch.onclick = () => {
    if (state.submitting || state.export.open || document.querySelector("dialog[open]")) return;
    dialog.showModal();
    const scope = state.projectId ? "project" : "personal";
    load(scope);
    el(scope).focus({preventScroll:true});
  };
  for (const scope of scopes) el(scope).onclick = () => changeTab(scope);
  el("tabs").onkeydown = e => {
    if (!["ArrowLeft","ArrowRight","Home","End"].includes(e.key)) return;
    e.preventDefault();
    changeTab(e.key === "Home" ? "project" : e.key === "End" ? "personal" : scopes.find(s => s !== view.scope));
  };
  el("close").onclick = () => leave(close);
  dialog.oncancel = e => { e.preventDefault(); leave(close); };
  el("stay").onclick = () => ask.close();
  el("reload").onclick = () => leave(() => load(view.scope));
  el("save").onclick = save;
  el("cancel-edit").onclick = () => edit(-1);
  el("add").onclick = () => { if (add()) input.focus(); };
  el("clear").onclick = () => confirm(view.scope === "project" ? "清空当前项目词表？" : "清空个人通用词表？",
    "将从当前列表移除全部 " + view.words.length + " 个词条，点「保存词表」后生效。","清空列表",() => {
      view.words = [];
      render();
      note("当前列表已清空。保存后生效。");
      input.focus();
    });
  input.oninput = () => {
    note(staged() ? (view.edit >= 0 ? "可直接保存，也可先应用修改。" : "可直接保存，也可先加入列表。") :
      changed() ? "有未保存的修改。" : initial);
    sync();
  };
  input.onkeydown = e => {
    if ((e.metaKey || e.ctrlKey) && e.key === "Enter" && !e.isComposing) {
      e.preventDefault();
      add();
    }
  };
  search.oninput = () => { view.page = 0; render(); };
  el("prev").onclick = () => { view.page--; render(); };
  el("next").onclick = () => { view.page++; render(); };
});
