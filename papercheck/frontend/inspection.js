/* 本机记录和查证消息共用一条固定的意见身份。切页、引导和回看均保留输入草稿。 */
const ReviewInspection = (() => {
  const el = key => document.getElementById("inspect-" + key);
  const identity = ["projectId","taskId","documentVersion","resultId"];
  const commands = [
    {key:"trace", title:"审查过程", hint:"哪个步骤发现，何时检查"},
    {key:"evidence", title:"原文对照", hint:"查看主位置和对照原文"},
    {key:"why", title:"判断依据", hint:"为什么列出这条意见"},
    {key:"scope", title:"核查范围", hint:"已查内容和本轮缺口"},
  ];
  const list = rows => Array.isArray(rows) ? rows : [];
  const strings = rows => [...new Set(list(rows).filter(s => typeof s === "string" && s.trim()))];
  const text = s => typeof s === "string" ? s.trim() : "";
  const node = (tag,value,style) => reviewNode(tag,value,style);
  const join = parts => parts.filter(Boolean).join(" · ");
  let current = null, choices = [], selected = -1;

  function belongs(view) {
    return view && document.body.dataset.page === "results" && state.currentTask === view.task &&
      state.projectId === view.result.projectId && state.currentResultId === view.result.resultId &&
      state.allTierFindings[state.currentTier] === view.result && state.resultHeader === view.result.header &&
      identity.every(k => text(view.result[k]) && view.result[k] === view.task[k]) && view.matches();
  }

  function section(title,lines = [],style = "") {
    const region = node("section","","inspect-block " + style);
    region.append(node("h3",title));
    for (const line of lines) if (text(line)) region.append(node("p",line));
    el("content").append(region);
    return region;
  }

  // 一条正式意见可来自多个方向。合并前编号与方向、规则的顺序彼此独立。
  function sources(item,candidate,coverage,aiOnly) {
    const raw = strings(item.directions);
    const directions = candidate || aiOnly ? ["semantic"] : (raw.length ? raw : [item.direction])
      .filter(d => d === "semantic" || (/^AI\d{2}$/.test(d) && d !== "AI07"));
    const skills = list(coverage.reviewSkills?.skills).filter(s =>
      text(s?.name) && belongsToSkill(item,s,directions));
    const ai = directions.includes("semantic");
    const label = ai ? (directions.length > 1 ? "本机规则与 AI 共同命中" : "AI 复核") :
      directions.length ? "本机规则" : "来源未记录";
    return {directions, skills, label};
  }

  function dateText(value) {
    if (!text(value) || !/(?:Z|[+-]\d\d:\d\d)$/.test(value) || !Number.isFinite(Date.parse(value))) return "";
    return localDate(value);
  }

  function interval(start,end) {
    if (!Number.isFinite(start) || !Number.isFinite(end) || start <= 0 || end < start ||
        !Number.isFinite(new Date(end).getTime())) return "";
    const from = localDate(start), to = localDate(end);
    if (from === to) return from + "（同秒内完成）";
    return from + " – " + (from.slice(0,10) === to.slice(0,10) ? to.slice(11) : to);
  }

  // 仅根据原始候选编号匹配同一份稿件的批次。清单编号按原文位置排序。
  function batches(view) {
    const {item,candidate,coverage,result,directions} = view;
    const ids = candidate ? [item.id] : strings([...list(item.originalIds),item.localId]);
    const wanted = new Map();
    for (const id of ids) {
      const ai = candidate ? /^candidate-([1-9]\d*)-[1-9]\d*$/.exec(id) :
        /^semantic-([1-9]\d*)-[1-9]\d*$/.exec(id);
      const chapter = !candidate && /^ch([1-9]\d*)-/.exec(id);
      if (ai && directions.includes("semantic")) wanted.set("semantic-" + ai[1].padStart(5,"0"),ai[1]);
      if (chapter && directions.includes("AI02")) wanted.set("text-" + chapter[1].padStart(5,"0"),chapter[1]);
    }
    const groups = [];
    for (const [agentId,number] of wanted) {
      const role = agentId.split("-")[0];
      const rows = list(coverage.chapterReview?.[role]?.receipts).filter(r => r?.agentId === agentId);
      const row = rows[0];
      if (rows.length !== 1 || !["completed","partial"].includes(row.status) ||
          identity.some(k => !(k === "resultId" && row[k] == null) && row[k] !== result[k])) continue;
      const attempts = list(row.attempts);
      const last = attempts.at(-1);
      const start = last?.startedNs, end = last?.finishedNs;
      const withinRound = Number.isFinite(start) && Number.isFinite(end) &&
        (!last.status || last.status === row.status) &&
        !(start/1e6 < Date.parse(view.task.createdAt) || end/1e6 >= Date.parse(result.savedAt) + 1000);
      // 批次使用纳秒时间戳，清单的保存时间只记到秒。
      const when = withinRound ? interval(start/1e6,end/1e6) : "";
      const unit = view.task.format === "docx" || coverage.structuralIndex ? "章" : "页";
      const range = knownCount(row.start) && row.start && knownCount(row.end) && row.end >= row.start ?
        "第 " + row.start + (row.end === row.start ? "" : "–" + row.end) + " " + unit : "";
      groups.push({key:role === "text" ? "AI02" : "semantic", time:when ? start/1e6 : null,
        title:(role === "text" ? "本机文字检查" : "AI 复核") + " · 第 " + number + " 批",
        when, detail:join([range, row.status === "partial" ? "部分完成" : "已完成",
          attempts.length > 1 && "共尝试 " + attempts.length + " 次，显示末次时段", row.reused && "复用已有回执"])});
    }
    return groups;
  }

  function trace(view) {
    const {result,item,candidate,skills,directions,label} = view;
    const steps = batches(view);
    const seen = new Set();
    for (const key of directions) {
      if (steps.some(s => s.key === key && s.when)) continue;
      const win = result.reviewWindows?.[key];
      if (!win || seen.has(win.unitId)) continue;
      const when = interval(Date.parse(win.startedAt),Date.parse(win.completedAt));
      if (!when) continue;
      seen.add(win.unitId);
      const name = skills.find(s => s.directions.includes(key))?.name;
      steps.push({key,when,time:Date.parse(win.startedAt),title:key === "semantic" ?
        "AI 复核时段" : join([text(name) || "本机检查","所属检查 " + win.unitId]),
        detail:win.attempt > 1 ? "检查单元共尝试 " + win.attempt + " 次" : ""});
    }
    steps.sort((a,b) => (a.time || Infinity) - (b.time || Infinity));
    const names = strings(skills.filter(s => s.id !== "semantic").map(s => s.name));
    const model = directions.includes("semantic") && text(result.modelIdentity?.model);
    const summary = section(join([label,...names,model]),[formatSource(item.source)],"inspect-summary");
    const excerpt = text(item.source.excerpt) || text(item.source.content);
    if (excerpt) {
      const quote = node("p","","inspect-excerpt");
      putExcerpt(quote,item.source,excerpt);
      summary.append(quote);
    }
    summary.append(node("p",steps.some(s => s.when) ?
      "以下为所属检查或批次的本机时段，单条首次发现时间未单独记录。" :
      "本轮未保存可对应到这条意见的检查时段。","inspect-note"));
    const timeline = node("ol","","inspect-timeline");
    const step = (title,when,detail) => {
      const entry = node("li");
      entry.append(node("strong",title));
      if (when) entry.append(node("span",when,"inspect-when"));
      if (detail) entry.append(node("p",detail));
      timeline.append(entry);
    };
    for (const row of steps) step(row.title,row.when,row.detail);
    if (candidate) {
      const [,batch,index] = item.id.split("-");
      step("转入人工核实","","第 " + batch + " 批第 " + index + " 条。"+item.checkReason);
    } else if (knownCount(item.mergedCount) && item.mergedCount > 1) {
      step("合并同一问题的 " + item.mergedCount + " 条候选","","合并后保留 " + view.refs.length + " 处引文。");
    }
    const saved = dateText(result.savedAt);
    if (saved) step("本轮清单保存",saved,candidate ? "本条单独列入人工核实清单。" : "");
    el("content").append(timeline);
  }

  function evidence(view) {
    const block = section("本条引用 " + view.refs.length + " 处",[view.item.reason]);
    view.refs.forEach((ref,i) => {
      const line = node("div","","inspect-citation");
      const location = node("div","","inspect-location");
      const label = (i ? "对照 " + i : "主位置") + " · " + formatSource(ref);
      const jump = actionButton("回看原文","plain",() => {
        if (current !== view || !belongs(view)) return close();
        view.chat.source("",i+1,jump);
      });
      jump.dataset.inspectSource = String(i);
      jump.setAttribute("aria-label","回看原文 · " + label);
      location.append(node("strong",label),jump);
      const excerpt = node("p","","inspect-excerpt");
      putExcerpt(excerpt,ref,ref.excerpt || ref.content || "本轮未保存文字摘录。");
      line.append(location,excerpt);
      block.append(line);
    });
  }

  function operandLink(view,operand) {
    if (!operand.locationId || !operand.quote) return null;
    const matches = [];
    view.refs.forEach((ref,i)=>{
      if (ref.unitId === operand.locationId && ref.excerpt === operand.quote &&
          (operand.quoteOffset == null || ref.offset === operand.quoteOffset)) matches.push(i);
    });
    if (matches.length !== 1) return null;
    const index = matches[0];
    return {id:index+1,position:formatSource(view.refs[index]),open:button=>{
      if (view !== current || !belongs(view)) return close();
      view.chat.source("",index+1,button);
    }};
  }

  function why(view) {
    const {item,candidate,label} = view;
    section(candidate ? "候选意见" : "本轮判断",[text(item.reason) || "本轮未保存判断说明。"],"inspect-summary");
    if (candidate) section("待核原因",[item.checkReason]);
    for (const [field,title] of Object.entries({criterion:"比较口径",alternative:"其他解释与反证",limitation:"尚需核实"})) {
      const part = text(item.reviewBasis?.[field]);
      if (part) section(title,[part]);
    }
    if (item.calculations?.length) {
      const record = section("本条复算");
      for (const calc of item.calculations) record.append(calculationCard(calc,input=>operandLink(view,input)));
    }
    const rules = view.aiOnly ? [] : strings([...list(item.ruleIds),item.ruleId]);
    const methods = view.skills.filter(clinicalCard).map(s=>s.name);
    section("判断来源",[join([label, !candidate && item.severity]),
      methods.length && "本条关联方法 · " + methods.join("、"),
      rules.length && "规则编号 " + rules.join("、"),
      !candidate && TIER_NAMES[item.minTier] && "从" + TIER_NAMES[item.minTier] + "档起显示"]);
    for (const ref of list(item.references)) {
      if (!text(ref?.title)) continue;
      const block = section(referenceLabel(ref),[referenceText(ref),ref.relevance]);
      for (const url of referenceSources(ref)) block.append(node("small",url,"inspect-source-url"));
    }
    if (list(item.unverifiedEvidence).length) section("回查提示",["本条有证据待核实，请对照本轮原文。"],"inspect-warning");
    el("content").append(actionButton("对照 " + view.refs.length + " 处原文","tinted inspect-why-source",() => display("evidence")));
  }

  function scope(view) {
    const {item,task,result,coverage,skills} = view;
    const checked = formatCheckedScope(item.checkedScope);
    const batchScope = batches(view).map(row => join([row.title,row.detail]));
    section("本条核查范围",[checked || (batchScope.length ? "" : "本条未另列已查范围。"),
      ...batchScope,"相关引文 " + view.refs.length + " 处。"],"inspect-summary");
    for (const skill of skills) if (text(skill.scope)) section("本轮方法 · " + skill.name,[skill.scope,skill.limit]);
    const range = reviewBatchDetails(result.reviewSummary);
    if (coverage.fullReview?.groups) {
      const labels = {main:"主稿",material:"佐证",relation:"资料对照",synthesis:"综合审查",recheck:"意见复核"};
      for (const [kind,g] of Object.entries(coverage.fullReview.groups)) {
        if (labels[kind] && g?.total > 0) range.push(labels[kind] + " · 已发送 " + g.sent +
          " · 已返回 " + g.returned + " · 已确认 " + g.confirmed + " / " + g.total);
      }
    }
    const pages = coverage.totalPageCount || coverage.totalPages;
    const sections = coverage.structuralIndex?.sectionCount;
    if (knownCount(sections)) range.unshift("稿件共 " + sections + " 个章节");
    else if (knownCount(pages)) range.unshift("稿件共 " + pages + " 页");
    if (knownCount(coverage.completedUnits) && knownCount(coverage.totalUnits)) {
      range.push("已完成 " + coverage.completedUnits + " / " + coverage.totalUnits + " 个检查单元");
    }
    if (coverage.materials) range.push(materialSummary(task));
    range.push(...wordImageNotes(coverage.wordImageRecords));
    for (const file of list(coverage.materials?.files)) if (file.ocr)
      range.push(join([file.path,...scanNotes(file.ocr)]));
    for (const file of list(coverage.fullReview?.files)) if (file.linearized?.length)
      range.push(join([file.path,file.linearized.join("、") + "转为顺序文字，符号和版式请对照原件。"]));
    section("整份报告的记录",range.length ? range : ["本轮缺少范围统计。"]);
    const gaps = reviewGaps(task);
    if (ProgressView.limited(task) || gaps.length) {
      if (coverage.restrictedPages?.length) gaps.unshift("读取受限 " + coverage.restrictedPages.length + " 页");
      if (coverage.materials?.limited?.length) gaps.push("关联材料受限 " + coverage.materials.limited.length + " 项");
      section("本轮有未核实范围",gaps.length ? gaps : ["请在本轮结果页查看受限说明。"],"inspect-warning");
    }
  }

  const renderers = {trace, evidence, why, scope};
  const panels = [{key:"chat",title:"对话"}, ...["evidence","why","scope","trace"].map(
    key => commands.find(c => c.key === key))];

  function display(key, preview = false) {
    if (!belongs(current)) return close();
    const cmd = panels.find(c => c.key === key);
    if (!cmd) return;
    if (!preview) hideMenu();
    current.chat.hidePlan();
    const body = el("content"), chat = el("conversation");
    if (!chat.hidden) current.chatTop = chat.scrollTop;
    body.hidden = key === "chat";
    chat.hidden = !body.hidden;
    current.panel = key;
    for (const button of el("tabs").children)
      button.setAttribute("aria-pressed",String(button.dataset.inspectCommand === key));
    if (key !== "chat") {
      body.replaceChildren();
      renderers[key](current);
      body.setAttribute("aria-label",cmd.title);
      body.scrollTop = 0;
    } else {
      chat.scrollTop = current.chatTop || 0;
    }
    current.chat.update();
  }

  function beginTour() {
    const view = current;
    if (!view || !belongs(view) || !el("dialog").open) return null;
    const body = el("content"), menu = el("commands");
    const original = {panel:view.panel, top:body.scrollTop, menu:!menu.hidden,
      menuTop:menu.scrollTop, selected, plan:!el("plan").hidden, chatTop:el("conversation").scrollTop};
    view.touring = true;
    hideMenu();
    view.chat.hidePlan();
    return {
      show(key) {
        if (current !== view || !belongs(view) || !el("dialog").open) return false;
        if (view.panel !== key) display(key,true);
        return true;
      },
      restore() {
        if (current !== view || !belongs(view) || !el("dialog").open) return;
        view.touring = false;
        display(original.panel,true);
        body.scrollTop = original.top;
        el("conversation").scrollTop = original.chatTop;
        if (original.plan) view.chat.showPlan();
        if (original.menu) {
          showMenu(el("input").value.startsWith("/") ? el("input").value : "/");
          if (choices.length) highlight(original.selected);
          menu.scrollTop = original.menuTop;
        }
      }
    };
  }

  function hideMenu() {
    choices = [];
    selected = -1;
    el("commands").hidden = true;
    el("input").removeAttribute("aria-activedescendant");
    el("menu").setAttribute("aria-expanded","false");
  }

  function highlight(index) {
    selected = (index + choices.length) % choices.length;
    for (const option of el("commands").children)
      option.setAttribute("aria-selected",String(option.dataset.key === choices[selected].key));
    const active = el("option-" + choices[selected].key);
    el("input").setAttribute("aria-activedescendant",active.id);
    active.scrollIntoView({block:"nearest"});
  }

  function showMenu(prefix = "/") {
    current?.chat.hidePlan();
    choices = commands.filter(c => ("/" + c.key).startsWith(prefix.toLowerCase()));
    if (!choices.length) return hideMenu();
    const menu = el("commands");
    for (const opt of menu.children) opt.hidden = !choices.some(c => c.key === opt.dataset.key);
    menu.hidden = false;
    el("menu").setAttribute("aria-expanded","true");
    highlight(0);
  }

  function choose(key) {
    const input = el("input");
    if (input.value.startsWith("/") && ("/" + key).startsWith(input.value.trim().toLowerCase()))
      input.value = "";
    display(key);
    input.focus({preventScroll:true});
  }

  function close() {
    if (!current) return;
    const {trigger,chat} = current;
    current = null;
    chat.close();
    hideMenu();
    el("dialog").close();
    for (const key of ["topic","file","content","status","origin","turns","disclosure","selection",
                      "limits","offline-note","consent-text"]) el(key).replaceChildren();
    el("input").value = "";
    if (trigger?.isConnected) trigger.focus({preventScroll:true});
  }

  function open(item,trigger,options) {
    const result = state.allTierFindings[state.currentTier];
    if (!result || current || state.submitting || state.export.open ||
        $("results-panel").getAttribute("aria-busy") === "true") return;
    const task = state.currentTask, coverage = result.header?.checkedScope || {};
    const refs = [item.source,...list(item.related)];
    const aiOnly = (result.reviewMode || task?.reviewMode) === "ai-only";
    const view = {item,trigger,task,coverage,result,refs,aiOnly,...options};
    if (!task || !belongs(view) || refs.some(r => !r || identity.some(k =>
        r[k] != null && r[k] !== result[k]))) return;
    current = Object.assign(view,sources(item,view.candidate,coverage,aiOnly));
    const ids = {...Object.fromEntries(identity.map(k => [k,result[k]])),findingId:item.id};
    const name = view.candidate ? "待核 " + item.number : "意见 " + item.id;
    el("file").textContent = join([result.header.originalName,"版本 " + task.documentVersion.slice(-8)]);
    el("file").title = el("file").textContent;
    el("topic").textContent = join([name,categoryLabel(item.category)]);
    view.chat = ReviewChat.attach(view,ids,() => current === view && belongs(view),() => display("chat"));
    display("chat");
    el("dialog").showModal();
    el("dialog").scrollTop = 0;
    el("input").focus({preventScroll:true});
    view.chat.load();
  }

  function bind() {
    const input = el("input"), menu = el("commands");
    for (const {key,title} of panels) {
      const button = actionButton(title,"",() => display(key));
      button.dataset.inspectCommand = key;
      button.setAttribute("aria-controls",key === "chat" ? "inspect-conversation" : "inspect-content");
      if (key !== "chat") button.title = "/" + key + " · 回看已存记录";
      el("tabs").append(button);
    }
    for (const {key,hint} of commands) {
      const option = node("li");
      option.id = "inspect-option-" + key;
      option.dataset.key = key;
      option.setAttribute("role","option");
      option.append(node("kbd","/" + key),node("span",hint));
      option.onclick = () => choose(key);
      menu.append(option);
    }
    el("close").onclick = close;
    el("dialog").oncancel = e => {
      e.preventDefault();
      if (!menu.hidden) hideMenu();
      else if (!el("plan").hidden) current?.chat.hidePlan();
      else close();
    };
    el("menu").onclick = () => {
      if (menu.hidden) showMenu();
      else hideMenu();
      input.focus({preventScroll:true});
    };
    el("dialog").addEventListener("pointerdown",event => {
      if (event.target.closest("#btn-tour-inspect,#tour-layer")) return;
      if (!event.target.closest("#inspect-commands,#inspect-menu,#inspect-input")) hideMenu();
      if (!event.target.closest("#inspect-plan,#inspect-model")) current?.chat.hidePlan();
    });
    input.oncompositionstart = () => { if (current) current.composing = true; };
    input.oncompositionend = () => {
      if (current) {
        current.composing = false;
        current.composedAt = performance.now();
        current.chat.update();
      }
    };
    input.oninput = () => {
      if (input.value.startsWith("/")) showMenu(input.value.trim());
      else hideMenu();
      current?.chat.edited();
    };
    input.onkeydown = e => {
      if (!current || e.isComposing || current.composing || e.keyCode === 229) return;
      if (!menu.hidden && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
        e.preventDefault();
        highlight(selected + (e.key === "ArrowDown" ? 1 : -1));
      } else if (e.key === "Escape" && (!menu.hidden || !el("plan").hidden)) {
        e.preventDefault();
        hideMenu();
        current.chat.hidePlan();
      } else if (e.key === "Tab") hideMenu();
      else if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        // WebKit sometimes delivers compositionend immediately before this keydown.
        if (e.repeat || performance.now() - current.composedAt < 35) return;
        el("query").requestSubmit();
      }
    };
    el("query").onsubmit = e => {
      e.preventDefault();
      if (!current || current.touring || current.composing || !belongs(current)) return;
      const key = choices[selected]?.key || commands.find(c => "/" + c.key === input.value.trim().toLowerCase())?.key;
      if (key) choose(key);
      else current.chat.send();
    };
  }

  return {bind,open,close,beginTour};
})();
