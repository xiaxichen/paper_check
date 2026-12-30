/* A single attached conversation owns all callbacks, including delayed replies. */
const ReviewChat = (() => {
  const el = name => document.getElementById("inspect-" + name);
  const node = (...args) => reviewNode(...args);
  function passage(tag,text,scope) {
    const value = Array.from(text || "");
    const start=scope.focusStart, end=scope.focusEnd;
    if (!Number.isInteger(start) || !Number.isInteger(end) ||
        start<0 || end<=start || end>value.length) return node(tag,text);
    const focus = node("mark",value.slice(start,end).join(""));
    const block = node(tag,"");
    block.append(value.slice(0,start).join(""),focus,value.slice(end).join(""));
    return block;
  }

  // Keep both axes local to the evidence reader. scrollIntoView() would
  // also move the conversation, the checklist or the surrounding document.
  function revealPassage(body,lines) {
    const cell = lines.querySelector(".chat-cells > .is-target");
    const mark = lines.querySelector(".is-target mark");
    if (!cell && !mark) return;
    function reveal() {
      if (!body.contains(lines) || !body.clientHeight) return;
      if (cell) {
        const cells = cell.parentElement;
        const box = cells.getBoundingClientRect(), hit = cell.getBoundingClientRect();
        if (box.width && cells.scrollWidth > cells.clientWidth)
          cells.scrollLeft += ((hit.left+hit.right)-(box.left+box.right))/2 * cells.offsetWidth/box.width;
      }
      if (!mark) return;
      const box = body.getBoundingClientRect(), hit = mark.getBoundingClientRect();
      if (!box.height) return;
      const scale = body.offsetHeight/box.height;
      const top = (hit.top-box.top)*scale-body.clientTop, height = hit.height*scale;
      if (top<0 || top+height>body.clientHeight)
        body.scrollTop += top - Math.max(8,(body.clientHeight-height)/2);
    }
    reveal();
    const observer = new ResizeObserver(reveal);
    observer.observe(body);
    return observer;
  }
  const label = parts => parts.filter(Boolean).join(" · ");
  const mode = key => thinkingLabel({thinkingMode:key});
  const modelId = () => /^session-[a-f0-9]{32}$/.test(state.modelConfigId) ? state.modelConfigId : "";
  const nextId = () => "chat-" + Array.from(crypto.getRandomValues(new Uint8Array(16)),
    n => n.toString(16).padStart(2,"0")).join("");
  const errorText = reply => reply.error?.message || "对话记录暂时无法核对，请重新打开这条意见。";
  const action = (title,style,fn) => actionButton(title,style,fn);

  function attach(view,ids,active,showChat) {
    const input = el("input"), log = el("turns"), region = el("conversation"), confirm = el("confirm");
    const lifetime = new AbortController(), entries = new Map();
    let plan, running, reader, pending, uncertain, warning = "", stopping = false, loading = true;
    let liveModel = modelId(), version = 0, pinned = true, counted = 0;
    const prompts = node("div","","chat-prompts");
    prompts.hidden = true;
    prompts.setAttribute("role","group");
    prompts.setAttribute("aria-label","选择问题填入草稿");
    const current = () => active() && !lifetime.signal.aborted;
    const belongs = data => data && Object.keys(ids).every(key => data[key] === ids[key]);
    const api = (name,body={},signal=lifetime.signal) => Api.reviewChat(name,{...ids,...body},signal);
    const atBottom = () => region.scrollHeight - region.scrollTop - region.clientHeight < 48;
    function follow() {
      if (!current()) return;
      pinned = true;
      el("latest").hidden = true;
      el("dialog").classList.remove("chat-has-latest");
      if (region.hidden) view.chatTop = Number.MAX_SAFE_INTEGER;
      else region.scrollTop = region.scrollHeight;
    }
    function scrollState() {
      el("latest").hidden = region.hidden || atBottom() || !entries.size || view.touring;
      el("dialog").classList.toggle("chat-has-latest",!el("latest").hidden);
    }

    const resize = new ResizeObserver(() => {
      if (!current() || region.hidden || view.touring) return;
      if (pinned && entries.size) follow();
      else scrollState();
    });

    function hidePlan() {
      el("plan").hidden = true;
      el("model").setAttribute("aria-expanded","false");
    }
    function showPlan() {
      el("plan").hidden = false;
      el("model").setAttribute("aria-expanded","true");
      el("plan").scrollTop = 0;
    }

    function original() {
      const block = el("origin"), ref = view.refs[0];
      const head = node("div","","chat-origin-head");
      head.append(node("strong",view.candidate ? "待核意见" : "原意见"));
      if (view.item.severity) head.append(node("span",view.item.severity,"chat-grade"));
      const details = action(view.refs.length + " 处引文","plain",() =>
        el("tabs").querySelector('[data-inspect-command="evidence"]').click());
      head.append(details);
      const line = action("","chat-original",() => source("",1,line));
      line.setAttribute("aria-haspopup","dialog");
      line.append(node("span",formatSource(ref) || "主位置"),
        node("span",ref.excerpt || ref.content || "回看本轮原文"));
      block.replaceChildren(head,node("p",view.item.reason || "本轮未保存判断说明。"),line);
      if (view.candidate && view.item.checkReason) block.append(node("p",view.item.checkReason,"chat-candidate"));
    }

    function draftPrompts(files) {
      prompts.replaceChildren();
      const examples = [
        ["回查上下文","请回看引文前后的完整内容，再判断这条意见是否成立。"],
        ...(files.length > 1 ? [["对照佐证","请对照本轮佐证，列出与这条意见有关的原文和位置。"]] : []),
        ["核实依据","支持和反驳这条意见的依据分别有哪些？"],
        ["建议改法","如果要修改，怎样表达更准确？请给出建议写法并解释原因。"]
      ];
      for (const [title,draft] of examples) {
        const choice = action(title,"chat-draft",() => {
          if (!current() || view.touring || input.value) return;
          input.value = draft;
          update();
          input.focus({preventScroll:true});
        });
        choice.title = draft;
        choice.setAttribute("aria-label","填入问题 · " + draft);
        prompts.append(choice);
      }
    }

    function disclosure() {
      const holder = el("disclosure"), files = plan.files || [];
      draftPrompts(files);
      const summary = files.length > 1 ? "主稿和 " + (files.length - 1) + " 份佐证" : "本轮主稿";
      if (plan.ready) {
        el("selection").replaceChildren(node("span",plan.model),node("span",mode(plan.thinkingMode)));
      } else el("selection").textContent = plan.readOnly ? "旧轮仅回看" : "查证模型待选用";
      el("limits").textContent = label([summary,"本条 " + (plan.opinionCalls ?? plan.chatCalls) + " 次"]);
      const identity = label([plan.model,plan.host,mode(plan.thinkingMode)]);
      el("model").title = plan.readOnly ? plan.reason : label([identity,...files]) || "模型、范围和用量";
      holder.replaceChildren(node("p",plan.ready ? identity : plan.reason));
      if (plan.readOnly) {
        el("consent").hidden = true;
        el("consent-text").textContent = "";
        holder.append(node("p","已保存的原意见、对话和引文仍可在这里查阅。"));
        return;
      }
      holder.append(node("p","发送问题时，模型会收到本条意见、近期对话和相关引文，可按需回查下列材料。"));
      const list = node("ul");
      files.forEach((name,i) => list.append(node("li",label([i ? "佐证" : "主稿",name]))));
      holder.append(list);
      if (view.coverage.wordImageRecords?.some(r=>r.blocks>0) || view.coverage.materials?.files?.some(f=>f.ocr?.blocks>0))
        holder.append(node("p","本轮材料含本机识别的图中文字。图形、曲线及数值请核对原图。"));
      if (plan.includeHidden) holder.append(node("p","本轮范围包含已授权的 Excel 隐藏内容。","chat-caution"));
      if (plan.legacy) holder.append(node("p","历史审查的原设置可能未记录。请核对本次查证的模型和材料。"));
      holder.append(node("p",label([(plan.repair ? "本轮补查 " : "本轮审查 ") + plan.reviewCalls + " 次",
        "主稿互查 " + (plan.comparisonCalls || 0) + " 次","查证对话 " + plan.chatCalls + " 次","其中本条 " + (plan.opinionCalls ?? plan.chatCalls) + " 次",
        plan.remaining != null && "剩余 " + plan.remaining + " 次"])));
      holder.append(node("p","本次提问最多请求 " + plan.maxCalls + " 次。追问、回查和重试按实际请求计入模型用量。"));
      el("consent").hidden = !plan.ready || !plan.confirm;
      el("consent-text").textContent = plan.ready && plan.confirm
        ? "确认向 " + label([plan.model,plan.host]) + " 发送本次问题、本条讨论和" + summary + "的相关内容" +
          (plan.includeHidden ? "（含隐藏内容）" : "") : "";
    }

    function update() {
      if (!current()) return;
      const busy = !!running || !!pending;
      prompts.hidden = !!(busy || warning || !plan?.ready || entries.size || input.value || uncertain);
      const canSend = plan?.ready && plan.remaining !== 0 && (!plan.confirm || confirm.checked) && !busy && !loading && !uncertain;
      const command = /^\/(trace|why|evidence|scope)$/i.test(input.value.trim());
      const submit = el("send"), stop = el("stop");
      submit.hidden = !!running;
      submit.disabled = !command && (!canSend || !input.value.trim());
      stop.hidden = !running;
      stop.disabled = stopping;
      stop.lastChild.textContent = stopping ? "停止中" : "停止";
      for (const btn of log.querySelectorAll(".chat-retry")) btn.disabled = !canSend;
      const status = el("status");
      const notice = warning || (!busy && (plan?.reason || (plan?.remaining === 0 && "本轮请求次数已达上限。")));
      status.classList.toggle("chat-caution",Boolean(notice));
      status.textContent = notice || (stopping ? "正在停止本次回答…" : running ? "回答期间可回看资料，关闭窗口会停止生成。" :
        pending ? "正在提交问题…" : loading ? "正在读取查证记录…" : view.panel === "chat" ?
        "讨论单独保存，原清单保持不变。" : "本机回看 · 在下方提问可继续对话。");
      el("keys").hidden = !!notice || busy;
      input.rows = Math.min(5,Math.max(2,input.value.split("\n").length));
      scrollState();
    }

    function error(message,reconnect=false) {
      warning = reconnect ? "" : message;
      el("offline").hidden = !reconnect;
      el("offline-note").textContent = reconnect ? message : "";
      if (reconnect) follow();
      update();
    }

    function renderAnswer(body,turn) {
      // Only text, emphasis, inline code and locally verified citation buttons.
      // HTML, URLs and file commands in model output have no executable path.
      const refs = new Map(turn.citations.map(ref => [ref.citationId,ref]));
      const parts = turn.answer.split(/(\[\d{1,6}\]|\*\*[^*\n]{1,500}\*\*|`[^`\n]{1,500}`)/g);
      const output = document.createDocumentFragment();
      for (const part of parts) {
        const id = /^\[(\d+)\]$/.exec(part);
        const ref = id && refs.get(Number(id[1]));
        if (ref && !ref.reason) {
          const jump = action(part,"chat-inline",() => source(turn.requestId,ref.citationId,jump));
          jump.title = label([ref.fileName,ref.position]);
          jump.setAttribute("aria-label","回看引文 " + ref.citationId + " · " + jump.title);
          jump.setAttribute("aria-haspopup","dialog");
          output.append(jump);
        } else if (part.startsWith("**") && part.endsWith("**") && part.length > 4) {
          output.append(node("strong",part.slice(2,-2)));
        } else if (part.startsWith("`") && part.endsWith("`") && part.length > 2) {
          output.append(node("code",part.slice(1,-1)));
        } else output.append(document.createTextNode(part));
      }
      body.replaceChildren(output);
    }

    function renderTurn(turn) {
      let entry = entries.get(turn.requestId);
      if (entry && entry.turn.sequence >= turn.sequence) return;
      if (!entry) {
        const article = node("article","","chat-turn");
        const ask = node("div",turn.question,"chat-question");
        ask.setAttribute("aria-label",turn.retryOf ? "重试的问题" : "我的问题");
        const title = node("div","","chat-sign");
        title.append(node("strong","AI 查证"),node("span",turn.model));
        const progress = node("details","","chat-steps"), summary = node("summary");
        const actions = node("ol");
        progress.append(summary,actions);
        const body = node("div","","chat-answer");
        const math = node("div"), refs = node("div","","chat-sources"), footer = node("div","","chat-info");
        if (turn.retryOf) article.append(node("p","重新提问","chat-retried"));
        article.append(ask,title,progress,body,math,refs,footer);
        log.append(article);
        entry = {article,progress,summary,actions,body,math,refs,footer};
        entries.set(turn.requestId,entry);
      }
      const {article,progress,summary,actions,body,math,refs,footer} = entry;
      const working = turn.status === "running";
      article.dataset.status = turn.status;
      progress.hidden = !turn.actions.length && !working;
      summary.textContent = working
        ? (turn.answer ? "正在回答" : turn.calls ? "等待模型返回" : "正在核对本轮原文") +
          (turn.actions.length ? " · " + turn.actions.at(-1).text : "")
        : "查证过程 · " + turn.actions.length + " 项操作";
      if (turn.actions.length !== entry.turn?.actions.length)
        actions.replaceChildren(...turn.actions.map(s => node("li",s.text)));
      if (turn.answer !== entry.turn?.answer || turn.citations.length !== entry.turn?.citations.length)
        renderAnswer(body,turn);
      if (turn.calculations?.length !== entry.turn?.calculations?.length ||
          turn.citations.length !== entry.turn?.citations.length) {
        const anchor = input => {
          const records = turn.citations.filter(ref => ref.citationId === input.citationId);
          if (records.length !== 1 || records[0].reason || !Number.isSafeInteger(input.citationId)) return null;
          const ref = records[0];
          return {id:ref.citationId,position:label([ref.fileName,ref.position]),
            open:button=>source(turn.requestId,ref.citationId,button)};
        };
        math.replaceChildren(...(turn.calculations || []).map(calc=>calculationCard(calc,anchor)));
      }
      if (turn.citations.length !== entry.turn?.citations.length) {
        refs.replaceChildren();
        for (const ref of turn.citations) {
          if (ref.reason) {
            refs.append(node("span","[" + ref.citationId + "] " + ref.reason,"chat-caution"));
            continue;
          }
          const jump = action("","chat-source",() => source(turn.requestId,ref.citationId,jump));
          jump.setAttribute("aria-haspopup","dialog");
          jump.dataset.citationId = ref.citationId;
          jump.append(node("b",String(ref.citationId)), node("span",label([ref.fileName,ref.position])));
          jump.title = ref.excerpt || "";
          refs.append(jump);
        }
      }
      const usage = turn.usage || {};
      const amount = Number.isSafeInteger(usage.total_tokens) ? usage.total_tokens + " tokens" :
        label([Number.isSafeInteger(usage.prompt_tokens) && "输入 " + usage.prompt_tokens + " tokens",
          Number.isSafeInteger(usage.completion_tokens) && "输出 " + usage.completion_tokens + " tokens"]);
      const estimate = amount && turn.usageReports < turn.calls ? "已记录 " + amount + "（部分请求）" : amount;
      footer.replaceChildren();
      if (turn.reason) footer.append(node("span",turn.reason,"chat-result"));
      footer.append(node("span",label([mode(turn.thinkingMode),"请求 " + turn.calls + " 次",
        estimate,turn.endedAt && localDate(turn.endedAt,true)])));
      if (["stopped","failed"].includes(turn.status)) {
        const retry = action("重试这个问题","plain chat-retry",() => send(turn.requestId));
        footer.append(retry);
      }
      entry.turn = turn;
    }

    async function load(reset=false) {
      if (!current()) return;
      const seq = ++version;
      loading = true;
      warning = "";
      liveModel = modelId();
      update();
      const reply = await api("list",{modelConfigId:liveModel});
      if (!current() || seq !== version) return;
      loading = false;
      const data = reply.data;
      if (!reply.ok || !belongs(data) || !Array.isArray(data.turns) || !data.plan) {
        plan = null;
        el("selection").textContent = "查证记录暂不可用";
        el("limits").textContent = "";
        el("disclosure").replaceChildren(node("p","请重新连接本机服务。"));
        return error(errorText(reply),true);
      }
      const first = entries.size === 0, pin = first || reset || atBottom();
      plan = data.plan;
      running = null;
      stopping = false;
      el("offline").hidden = true;
      for (const turn of data.turns) {
        if (turn.status === "running") running = turn;
        if (uncertain?.requestId === turn.requestId && uncertain.question === input.value.trim()) input.value = "";
        renderTurn(turn);
      }
      uncertain = null;
      counted = running?.calls || 0;
      confirm.checked = false;
      disclosure();
      update();
      if (pin && entries.size) follow();
      else if (!entries.size) region.scrollTop = 0;
      if (running) watch(seq);
    }

    function receive(reply,request) {
      const data = reply.data;
      if (!reply.ok || !belongs(data) || data.turn?.requestId !== request) {
        error(errorText(reply),true);
        return false;
      }
      const pin = atBottom() || region.hidden;
      const turn = data.turn;
      if (plan && turn.calls > counted) {
        const increment = turn.calls - counted;
        counted = turn.calls;
        plan.chatCalls += increment;
        if (plan.opinionCalls != null) plan.opinionCalls += increment;
        if (plan.remaining != null) plan.remaining = Math.max(0,plan.remaining - increment);
        disclosure();
      }
      renderTurn(turn);
      running = turn.status === "running" ? turn : null;
      if (!running) stopping = false;
      update();
      if (pin) follow();
      return true;
    }

    async function watch(seq) {
      while (current() && seq === version && running) {
        const id = running.requestId;
        const reply = await api("events",{requestId:id,after:running.sequence});
        if (!current() || seq !== version) return;
        if (!receive(reply,id)) return;
        if (!running) return load();
        // Coalesce fast bursts and allow WebKit to paint and receive Stop.
        await new Promise(resolve => setTimeout(resolve,55));
      }
    }

    async function send(retryOf="") {
      if (!current() || view.touring || view.composing || running || pending || loading || uncertain) return;
      const question = retryOf ? "" : input.value.trim();
      if (!question && !retryOf) return;
      if (/^\/[^\s]+$/.test(question)) return error("未找到这条命令。点 / 选择资料，或输入完整问题。");
      if (!plan?.ready) return error(plan?.reason || "请先重新连接本机服务。");
      if (plan.remaining === 0) return error("本轮请求次数已达上限。请回看现有记录或另开新一轮。");
      if (plan.confirm && !confirm.checked) {
        showPlan();
        return error("请先核对并勾选本次发送范围。");
      }
      if (liveModel !== modelId()) return load();
      const requestId = nextId(), seq = ++version;
      pending = {requestId,question};
      hidePlan();
      showChat();
      error("");
      const reply = await api("send",{requestId,question,retryOf,grant:plan.grant,
        confirmed:confirm.checked,modelConfigId:liveModel},null);
      if (!current() || seq !== version) {
        if (reply.ok && reply.data?.turn?.status === "running")
          Api.reviewChat("stop",{...ids,requestId});
        return;
      }
      const sent = pending;
      pending = null;
      if (!reply.ok || !belongs(reply.data) || reply.data.turn?.requestId !== requestId) {
        uncertain = sent;
        return error(errorText(reply) + " 草稿已保留，请重新连接核对发送状态。",true);
      }
      if (!retryOf && input.value.trim() === question) input.value = "";
      confirm.checked = false;
      if (!receive(reply,requestId)) return;
      follow();
      input.focus({preventScroll:true});
      if (running) watch(seq);
      else load();
    }

    async function stop() {
      if (!current() || !running || stopping) return;
      const id = running.requestId, seq = ++version;
      stopping = true;
      update();
      const reply = await api("stop",{requestId:id});
      if (!current() || seq !== version) return;
      stopping = false;
      if (!receive(reply,id)) return;
      if (running) watch(seq);
      else load();
    }

    function closeReader() {
      if (!reader) return;
      const old = reader;
      reader = null;
      old.controller.abort();
      old.observer?.disconnect();
      OfficePreview.link(el("reader-office"),null);
      el("reader").close();
      el("reader-body").replaceChildren();
      el("reader-file").textContent = "";
      if (old.trigger?.isConnected) old.trigger.focus({preventScroll:true});
      else if (current()) input.focus({preventScroll:true});
    }

    async function source(requestId,citationId,trigger) {
      if (!current() || reader || view.touring) return;
      const controller = new AbortController(), body = el("reader-body"), dialog = el("reader");
      reader = {controller,trigger};
      body.replaceChildren(node("p","正在核对本轮快照与引文…"));
      el("reader-title").textContent = requestId ? "引文 " + citationId : "原意见 · 引文 " + citationId;
      el("reader-file").textContent = "版本 " + ids.documentVersion.slice(-8);
      dialog.showModal();
      const reply = await api("source",{requestId,citationId},controller.signal);
      if (!current() || reader?.controller !== controller) return;
      const data = reply.data, ref = data?.source;
      if (!reply.ok || !belongs(data) || data.requestId !== requestId || data.citationId !== citationId || !ref) {
        body.replaceChildren(node("p",errorText(reply),"chat-caution"));
        return;
      }
      if (!ref.found) {
        body.replaceChildren(node("p",ref.reason,"chat-caution"));
        if (ref.excerpt) body.append(node("p","本轮保存的摘录"),node("p",ref.excerpt,"inspect-excerpt"));
        return;
      }
      el("reader-file").textContent = label([ref.fileName,"版本 " + ids.documentVersion.slice(-8),ref.position]);
      body.replaceChildren(node("p",ref.excerpt,"chat-quote"));
      if (ref.note) body.append(node("p",ref.note,"chat-caution"));
      const lines = node("div","","chat-context");
      for (const row of ref.context || []) {
        const line = node("div","",row.focused ? "is-target" : "");
        line.append(node("small",row.position));
        if (row.cells?.length) {
          const cells = node("div","","chat-cells");
          for (const cell of row.cells) {
            const cellBody = node("div","",cell.focused ? "is-target" : "");
            cellBody.append(node("small",cell.position),passage("span",cell.text,cell));
            cells.append(cellBody);
          }
          line.append(cells);
          if (row.focused && Number.isInteger(row.focusStart) &&
              !row.cells.some(cell=>Number.isInteger(cell.focusStart)))
            line.append(passage("p",row.excerpt,row));
        } else line.append(passage("p",row.excerpt,row));
        lines.append(line);
      }
      body.append(lines);
      if (ref.image) {
        const image = node("img");
        image.alt = (/\.pdf$/i.test(ref.fileName) ? "本轮 PDF 原页 · " : "本轮 Word 原图 · ") + ref.position;
        image.src = "data:image/png;base64," + ref.image;
        body.append(image);
      }
      if (ref.locationId) {
        OfficePreview.link(el("reader-office"),{...ids,locationId:ref.locationId,excerpt:ref.excerpt},
          ref.fileName,ref.position,"查证引文",view.task,ref.file);
      }
      body.scrollTop = 0;
      reader.observer = revealPassage(body,lines);
    }

    function close() {
      ++version;
      closeReader();
      if (running && !stopping) Api.reviewChat("stop",{...ids,requestId:running.requestId});
      lifetime.abort();
      hidePlan();
      for (const id of ["offline","consent","latest","stop"]) el(id).hidden = true;
      confirm.checked = false;
      resize.disconnect();
      prompts.remove();
      el("model").title = el("file").title = "";
      el("reader-title").textContent = "引文回看";
      el("dialog").classList.remove("chat-has-latest");
      region.onscroll = null;
      for (const id of ["model","plan-close","reader-close","reader-return","latest","refresh","stop"])
        el(id).onclick = null;
      el("reader").oncancel = confirm.onchange = null;
      entries.clear();
    }

    original();
    el("origin").after(prompts);
    resize.observe(region);
    region.onscroll = () => {
      if (!region.hidden) pinned = atBottom();
      scrollState();
    };
    confirm.onchange = () => { warning = ""; update(); };
    el("model").onclick = () => el("plan").hidden ? showPlan() : hidePlan();
    el("plan-close").onclick = () => { hidePlan(); el("model").focus({preventScroll:true}); };
    el("reader-close").onclick = el("reader-return").onclick = closeReader;
    el("reader").oncancel = event => { event.preventDefault(); closeReader(); };
    el("latest").onclick = follow;
    el("refresh").onclick = () => load(true);
    el("stop").onclick = stop;
    el("offline").hidden = el("consent").hidden = true;
    el("selection").textContent = "读取查证记录…";
    return {load,source,send,update,close,hidePlan,showPlan,edited() { warning = ""; update(); }};
  }
  return {attach};
})();
