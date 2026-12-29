/* One short tour for each real screen. Copy is fixed and never reads form values,
 * report text, model names, endpoints or API keys. Only explicit user input on a
 * safe highlighted control may enter the underlying UI. */
const Onboarding = (() => {
  const page = () => document.body.dataset.page;
  const labels = {
    home:"新手引导", pending:"提交前确认", settings:"模型设置", history:"审查历史",
    status:"审查进度", results:"问题清单", evidence:"证据回看"
  };
  const step = (target,title,text,direct = false,selector = "#" + target) =>
    ({target,title,text,direct,selector});
  const model = () => step("btn-open-settings",
    hasModel() ? "查看和切换模型" : "配置审查模型",
    hasModel() ? "点「模型设置」可以添加或切换模型。每轮使用一个模型，已有清单会保留。" :
      "可先选稿，也可点「模型设置」添加或选用模型。首次添加时填写 API 地址、密钥和模型名。",true);
  const history = () => step("btn-history-home","从历史找回审查",
    "点「审查历史」回看清单或继续审查。其他页面也能打开「新手引导」。",true);
  const file = () => step("btn-choose-file","选择报告和佐证材料",
    "可多选文件，或导入 ZIP、文件夹。先核对报告与佐证的分类，再逐份确认关联。XLSX 用于佐证。",true);
  const skills = () => step("btn-review-skills","看看 AI 会检查什么",
    "点「查看审稿技能」，了解文字、图表、统计和临床药理的检查方法与示例。",true);
  const transfer = () => step("pending-note","确认发送范围",
    hasModel() ? "这里列出接收稿件的服务和请求上限。图文复核还会发送必要的页图，请先确认稿件的外发权限。" :
      "先配置模型，再核对将发送哪些内容。");
  const previous = () => step("btn-history-back","返回之前的页面",
    "点「返回」回到刚才的稿件或选稿页。回看已有清单和切换档位都无需重新审查。",true);

  function homeSteps() {
    const steps = [];
    if (!$("activity-strip").hidden) steps.push(step("activity-open","随时回到上一轮",
      "点这里回到对应的任务或清单。已有新选稿时，可以选择保留它并查看上一轮。",true));
    const materials = pendingFile?.materials;
    if (materials?.enabled && !materials.expired) {
      if (materials.catalog) steps.push(step("btn-replace-file","继续补交",
        "可以分批提交报告或佐证。新一批提交后会与此前材料合并，并重新匹配佐证。",true));
      else steps.push(step("btn-commit-materials","先提交材料",
        "退出引导后可将本批材料提交到工作目录。「忽略」的文件会跳过。只交佐证也可以，无需先配置模型。"));
    }
    if (materials && !materials.matching) return [...steps,
      step("material-step","先核对分类","本机已识别各文件用途。可将 PDF、DOCX 指定为报告，或改为佐证。待确认材料需先改判才能纳入。"),
      step("btn-material-match","为每份报告选择佐证","核对分类后，逐份查看建议和理由。可以为多份报告选择同一份佐证。"),
      history()];
    if (pendingFile) return [...steps,
      materials && !materials.single ? step("material-main","逐份确认佐证","切换报告查看各自的建议，勾选本份需要的材料。" +
        ($("comparison-choice").hidden ? "「修改分类」可回到上一步。" : "还可开启主报告互查，勾选 2–10 份在本机核对。"),true) :
        materials?.catalog ? step("archive-paths","查看归档位置","展开后可查看本轮材料在工作目录中的位置。",true,"#archive-paths > summary") :
        step("btn-replace-file","核对选中的稿件","文件选错了，点「更换文件」重新选。审查期间原稿保持只读。",true),
      transfer(),
      hasModel() ? step("btn-start-review","准备好再开始",materials && !materials.single ?
        "点击开始将依次审查本组报告。每份独立计算用量，可在「审查历史」查看进度和结果。" :
        "结束引导后，点「开始审查」才会提交本稿。使用外部模型可能产生费用。") :
        step("btn-start-review","先配置模型","退出引导后，点「先配置模型」验证服务。配置好再点「开始审查」才会发送稿件。"),
      history()];
    return [...steps,model(),
      step("project-select","按项目整理报告","可切换项目，或点「+」新建项目。Mac 版设置工作目录后，可分批提交材料并按轮保存审查结果。",true),
      file(),skills(),history()];
  }

  function settingsSteps() {
    const saved = $("cfg-profile").hidden;
    const use = saved ? "验证并选用" : "验证并使用";
    return [
      ...(saved ?
        [step("btn-new-model","添加另一个模型","点「添加」可配置新的服务。已保存的模型在左侧列表中，选择后可以查看或启用。",true),
         step("btn-same-api","复用已有连接","同一服务提供多个模型时，点这里可沿用 API 地址和密钥，再选择新的模型名。",true)] :
        [step("cfg-endpoint","连接模型服务","先填写 API 地址，再填写密钥。使用本机免密服务时，密钥可以留空。",true),
         step("cfg-source","使用已有 API","这里显示沿用的服务。为它添加的模型可单独选用和移除。"),
         step("cfg-catalog","从列表选择模型","点下拉框选择模型。需要手动指定时，选择列表末尾的「手动输入模型名称…」。",true),
         step("cfg-model","指定审查模型","输入服务商提供的模型名，也可以点「读取模型列表」选择。读取列表会联系模型服务。",true)]),
      step("review-budget","设置长稿用量","展开「长稿与用量」，可调整每份稿件的 AI 请求上限。自动补查也会占用额度。",true,"#review-budget > summary"),
      step("btn-save-settings","验证后再使用","退出引导后，点「" + use + "」检查连接。验证可能产生少量费用，测试消息不含报告内容。"),
      step("notify-options","离开窗口也能收到提醒","在这里开关" + (windowsWorkbench ? " Windows " : " Mac ") + "系统通知。即使关闭，仍可在审查历史查看未读提醒。",false,"#notify-options label")
    ];
  }

  function statusSteps() {
    const t = state.currentTask;
    return [
      step("progress-stages","查看每一步的耗时","从读取文档到生成清单，四个阶段分别计时。暂停期间计时停止，继续后从保存的位置接着算。"),
      step("progress-section","看懂当前进度","这里显示当前步骤已处理的页数、检查项或批次。读图与正文分开计数，等待单次回复时显示活动条。"),
      step("progress-details","展开查看进度详情","点「查看进度详情」，可以核对审查模型、批次、用量和本轮请求上限。",true,"#progress-details > summary"),
      step("btn-cancel",ReviewTracker.isActive(t) ? "收起进度，继续工作" : "回到选稿页面",
        ReviewTracker.isActive(t) ? "点「收起进度」后，顶部仍会显示审查进度。也可以最小化窗口，请保持电脑唤醒。" :
        "点「返回选稿」可以准备下一份报告。之前的记录会留在「审查历史」。",true),
      step("btn-pause","需要时暂停","退出引导后可点「暂停审查」。等已发出的请求返回、进度保存后，再退出应用或继续剩余批次。"),
      step("btn-resume","接着上次的进度","核对原稿和原模型后，再点继续按钮。已完成的批次会保留，新的模型请求仍会计入本轮用量。"),
      step("btn-check-config","查看失败详情","先按上方提示核对失败原因。需要调整模型、地址或请求上限时，点「模型设置」。",true),
      step("btn-retry","确认后再重试","重试会用原稿快照开启新一轮审查。请先核对服务、发送范围和请求上限。"),
      step("btn-view-results","查看本轮清单","读取的是已保存的结果。若读取暂时失败，可在这里重新读取，无需提交原稿。",true)
    ];
  }

  function resultsSteps() {
    return [
      step("result-notice-coverage","先看哪些内容尚未核实","点「查看未核实范围」，核对缺失的页码和原因。即使当前档位是零条，也请查看这些范围。",true),
      step("triage-open","单独核实候选","点「人工核实」查看模型理由、待核原因和各处原文。处理结果保存在本机，可按状态单独导出。",true),
      step("tier-select","切换审查严格程度","在严格、标准和宽松之间切换，比较各档列出的意见。切换只读取这轮的清单。",true),
      step("filter-error","筛选明确问题和疑点","点 Error 看明确问题，点 Warning 看待核实的疑点。还可以叠加类别筛选，再点「清空筛选」恢复。",true),
      step("source-link","回到报告核对原文","点蓝色的原文位置，查看原句和对照位置。PDF 可以打开原页，Word 可以查看固定预览。",true,"#findings-body .col-source button.loc-link"),
      step("findings-empty","当前没有匹配的意见","如已设置筛选，点「清空筛选」查看本档全部意见。部分完成时请同时核对未查全的范围。"),
      step("btn-vision-records","查看图表识别结果","点「查看读图结果」，逐页对照表格、分组和数字。读图记录与问题清单都可以回看。",true),
      step("btn-export-excel","导出 Excel 或 Word","退出引导后，选择右上方的导出格式。导出包含当前档位的完整清单，屏幕上的临时筛选只影响显示。"),
      step("btn-recheck","换一个模型复审","可用同一份原稿快照另开一轮。确认后才会发送稿件并产生新用量，之后可在「审查记录」切换结果。")
    ];
  }

  function stepsFor(context) {
    if (context === "home" || context === "pending") return homeSteps();
    if (context === "settings") return settingsSteps();
    if (context === "status") return statusSteps();
    if (context === "results") return resultsSteps();
    if (context === "history") return [
      step("history-search","按报告或模型查找","在这里输入文件名或模型名，快速找出当前项目的审查记录。",true),
      step("history-unread","找到待看的提醒","点「查看未读」打开对应的任务或清单。查看后会自动标为已读。",true),
      step("history-row","按状态选择下一步","已完成的记录可直接回看。暂停或中断的任务可以查看状态，再核对原模型并继续。",false,"#history-list .history-item > button"),
      step("btn-home","开始一轮新的审查","点「新建审查」回到选稿页。重新选择稿件和模型后，会另存一轮结果。",true),
      previous()
    ];
    return [
      step("vision-page","按页查看图表","点这里切换已有记录的页面，逐项与原图核对。",true),
      $("evidence-panel").classList.contains("vision-reader") ?
        step("evidence-finding-meta","核对读图内容","将识别的表格、图例和数字与原图逐项比较。点击原页可以放大。") :
        step("evidence-finding-meta","先读本条审查意见","这里说明问题类型和判断理由。再往下看，核对意见所引用的文字与数字。"),
      step("evidence-source","找到问题原文","主位置标记了意见所指的文字或图表。可以展开下方的原文预览，核对上下文。",false,"#evidence-body .is-source h3"),
      step("evidence-related","对照另一处表述","这里是同一份报告里的对照位置。把两处的口径、单位和适用人群放在一起看。",false,"#evidence-body .is-related h3"),
      step("btn-evidence-close","回到问题清单","点这里关闭回看面板，返回刚才的清单和阅读位置。",true)
    ];
  }


  let tour = null, readyForHelp = false, seen = false, first = null, timer = 0;
  let visibilityId = 0;
  // A second mouse-down can otherwise land on a different control as soon as
  // the card moves or closes (for example, Test connection or Remove file).
  let previousPress = null, escapeHeld = false;
  let idle = true, front = !window.webkit?.messageHandlers?.papercheckProgress;
  const layer = () => $("tour-layer");
  const card = () => $("tour-card");
  const clamp = (v,min,max) => Math.max(min,Math.min(v,max));
  const visible = el => !!(el?.isConnected && !el.disabled && el.getClientRects().length &&
    el.getBoundingClientRect().width && el.getBoundingClientRect().height &&
    getComputedStyle(el).visibility !== "hidden");
  const resolve = descriptor => document.querySelector(descriptor.selector);

  function context() {
    if (state.submitting || state.export.open || state.export.busy) return null;
    const dialog = document.querySelector("dialog[open]");
    if (dialog) return dialog.id === "settings-overlay" && !settingsBusy ? "settings" : null;
    if (state.evidence.open) return "evidence";
    if (page() === "results" && (!state.resultHeader || $("results-panel").getAttribute("aria-busy") === "true")) return null;
    return page() === "home" && pendingFile ? "pending" : page();
  }

  // Resolve each step against the current DOM. A window resize can hide a sidebar,
  // a history update can replace a row, and a finished job can replace the whole page.
  function available(scope) {
    return stepsFor(scope).filter(item => visible(resolve(item)));
  }

  function frame() {
    const root = document.documentElement;
    const bar = parseFloat(getComputedStyle(document.querySelector("main")).paddingTop) || 0;
    return {w:root.clientWidth,h:root.clientHeight,bar:Math.ceil(bar)};
  }

  function scrollToTarget(el,screen) {
    const limits = {left:0,top:screen.bar,right:screen.w,bottom:screen.h};
    for (let p=el.parentElement; p && p !== document.body; p=p.parentElement) {
      const style = getComputedStyle(p);
      if (!/(auto|scroll|hidden|clip)/.test(style.overflowX+" "+style.overflowY)) continue;
      const box = p.getBoundingClientRect();
      let top = box.top + p.clientTop;
      const bottom = top + p.clientHeight;
      const left = box.left + p.clientLeft, right = left + p.clientWidth;
      if (p.classList.contains("table-wrap")) top += p.querySelector("thead")?.offsetHeight || 0;
      if (p === $("evidence-panel") && !$("evidence-header").contains(el)) {
        top = Math.max(top,$("evidence-header").getBoundingClientRect().bottom);
      }
      const r = el.getBoundingClientRect();
      if (!tour.scroll.has(p)) tour.scroll.set(p,{left:p.scrollLeft,top:p.scrollTop});
      const delta = (a,b,lo,hi) => {
        const pad = Math.min(12,Math.max(0,(hi-lo-(b-a))/2));
        if (a >= lo+pad-0.5 && b <= hi-pad+0.5) return 0;
        return (a+b-lo-hi)/2;
      };
      if (p.scrollHeight > p.clientHeight) p.scrollTop += delta(r.top,r.bottom,top,bottom);
      if (p.scrollWidth > p.clientWidth) p.scrollLeft += delta(r.left,r.right,left,right);
    }
    // Re-read after nested containers have moved, including sticky header offsets.
    for (let p=el.parentElement; p && p !== document.body; p=p.parentElement) {
      const style = getComputedStyle(p);
      const box = p.getBoundingClientRect();
      if (style.overflowX !== "visible") {
        limits.left = Math.max(limits.left,box.left);
        limits.right = Math.min(limits.right,box.right);
      }
      if (style.overflowY !== "visible") {
        let top = box.top;
        if (p.classList.contains("table-wrap")) top += p.querySelector("thead")?.offsetHeight || 0;
        if (p === $("evidence-panel") && !$("evidence-header").contains(el)) {
          top = Math.max(top,$("evidence-header").getBoundingClientRect().bottom);
        }
        limits.top = Math.max(limits.top,top);
        limits.bottom = Math.min(limits.bottom,box.bottom);
      }
    }
    const r = el.getBoundingClientRect();
    const x1 = Math.max(r.left,limits.left), x2 = Math.min(r.right,limits.right);
    const y1 = Math.max(r.top,limits.top), y2 = Math.min(r.bottom,limits.bottom);
    if (x1 >= x2 || y1 >= y2) return null;
    return {
      left:Math.max(5,Math.floor(x1)-6), right:Math.min(screen.w-5,Math.ceil(x2)+6),
      top:Math.max(screen.bar+5,Math.floor(y1)-6), bottom:Math.min(screen.h-5,Math.ceil(y2)+6)
    };
  }

  function position() {
    if (!tour) return;
    const el = tour.target;
    const screen = frame(), box = scrollToTarget(el,screen);
    if (!box) { end(false); return; }
    const mask = layer(), tip = card();
    for (const [name,v] of Object.entries({tx:box.left,ty:box.top,tw:box.right-box.left,th:box.bottom-box.top})) {
      mask.style.setProperty("--"+name,v+"px");
    }
    const margin = 12, gap = 21;
    const left = margin, right = screen.w - margin, top = screen.bar + margin, bottom = screen.h - margin;
    const x = (box.left+box.right)/2, y = (box.top+box.bottom)/2;
    const room = {left:box.left-left-gap,right:right-box.right-gap,
      top:box.top-top-gap,bottom:bottom-box.bottom-gap};
    const horizontal = room.right >= room.left ? ["right","left"] : ["left","right"];
    const vertical = room.bottom >= room.top ? ["bottom","top"] : ["top","bottom"];
    const order = el.closest("#sidebar") || tour.scope === "settings" ? [...horizontal,...vertical] : [...vertical,...horizontal];
    tip.classList.remove("scroll-copy","is-short");
    let w = tip.offsetWidth, h = tip.offsetHeight;
    const fits = side => horizontal.includes(side) ? room[side] >= w && bottom-top >= h : room[side] >= h;
    let side = order.find(fits);
    if (!side) {
      tip.classList.add("is-short");
      h = tip.offsetHeight;
      side = order.find(fits);
    }
    if (!side) {
      side = horizontal.find(s => room[s] >= w) || vertical[0];
      const space = horizontal.includes(side) ? bottom - top : room[side];
      const chrome = h - $("tour-copy").offsetHeight;
      tip.style.setProperty("--copy-max",Math.max(48,Math.floor(space-chrome))+"px");
      tip.classList.add("scroll-copy");
      h = tip.offsetHeight;
    }
    let cx = clamp(x-w/2,left,right-w), cy = clamp(y-h/2,top,bottom-h);
    if (side === "left") cx = box.left-w-gap;
    if (side === "right") cx = box.right+gap;
    if (side === "top") cy = box.top-h-gap;
    if (side === "bottom") cy = box.bottom+gap;
    // On very small viewports keep the dismissal controls reachable.
    cx = Math.round(clamp(cx,left,right-w));
    cy = Math.round(clamp(cy,top,bottom-h));
    tip.dataset.side = side;
    tip.style.left = cx+"px";
    tip.style.top = cy+"px";
    const offset = horizontal.includes(side) ? clamp(y-cy,24,h-24) : clamp(x-cx,24,w-24);
    tip.style.setProperty("--tip-offset",Math.round(offset)+"px");
  }

  function clearIsolation() {
    for (const el of tour.inert) el.inert = false;
    tour.inert.clear();
  }

  function isolate() {
    clearIsolation();
    // Keep only the card and an explicitly safe, real target interactive.
    const host = layer().parentElement;
    const direct = tour.direct ? tour.target : null;
    for (let p=host; p && p !== direct;) {
      for (const sibling of p.children) {
        if (sibling === layer() || sibling.contains(direct) || sibling.inert ||
            !(sibling instanceof HTMLElement) || sibling.matches("script,style")) continue;
        sibling.inert = true;
        tour.inert.add(sibling);
      }
      if (!direct) break;
      p = Array.from(p.children).find(el => el.contains(direct));
    }
  }


  function update(index, focus = true) {
    const s = tour.steps[index], el = resolve(s);
    if (!visible(el)) { syncLayout(); return; }
    const host = layer();
    tour.index = index;
    tour.target = el;
    tour.direct = s.direct;
    host.dataset.context = tour.scope;
    host.dataset.target = s.target;
    host.dataset.direct = String(s.direct);
    host.hidden = false;
    const total = tour.steps.length, last = index === total - 1;
    $("tour-label").textContent = labels[tour.scope];
    $("tour-index").textContent = (index + 1) + " / " + total;
    $("tour-title").textContent = s.title;
    $("tour-text").replaceChildren(...s.text.split(/(「[^」]+」)/u).map(part => {
      if (!part.startsWith("「")) return part;
      const label = document.createElement("strong");
      label.textContent = part;
      return label;
    }));
    $("tour-mode").textContent = "第 " + (index+1) + " 步，共 " + total + " 步。" +
      (s.direct ? "可直接操作高亮控件。" : "当前仅介绍功能。") + "按 Esc 退出引导。";
    $("tour-intent").textContent = s.direct ? "可直接点击" : "功能说明";
    $("tour-copy").scrollTop = 0;
    $("tour-back").hidden = !index;
    $("tour-skip").hidden = last;
    $("tour-next").dataset.last = String(last);
    $("tour-next").querySelector("span").textContent = last ? "完成" : "下一步";
    $("tour-steps").replaceChildren(...tour.steps.map((_,i) => {
      const part = document.createElement("span");
      part.className = i < index ? "done" : i === index ? "current" : "";
      return part;
    }));
    isolate();
    position();
    if (!tour) return;
    tour.observer?.disconnect();
    if (tour.observer) {
      const panel = tour.target.closest("#settings-overlay,#evidence-panel,#sidebar,#workspace");
      for (const node of new Set([panel,tour.target,card()])) if (node) tour.observer.observe(node);
    }
    if (focus || !permitted(document.activeElement)) $("tour-next").focus({preventScroll:true});
  }

  function syncLayout() {
    if (!tour) return;
    if (context() !== tour.scope) return end(false);
    const list = available(tour.scope), old = tour.steps[tour.index];
    const i = list.findIndex(s => s.target === old.target);
    if (!list.length) return end(false);
    const changed = list.length !== tour.steps.length || i === -1 ||
      list.some((s,k) => s.target !== tour.steps[k].target) ||
      (i >= 0 && (resolve(list[i]) !== tour.target || old.text !== list[i].text || old.direct !== list[i].direct));
    if (!changed) return position();
    tour.steps = list;
    update(i < 0 ? Math.min(tour.index,list.length-1) : i,false);
  }

  function move(direction) {
    if (!tour) return;
    tour.automatic = false;
    const showing = tour.steps[tour.index].target;
    // Rows and model capabilities can arrive while the user is reading the card.
    syncLayout();
    if (!tour || showing !== tour.steps[tour.index].target) return;
    const index = tour.index + direction;
    if (index >= tour.steps.length) end(true);
    else if (index >= 0) update(index);
  }

  const next = () => move(1);
  const back = () => move(-1);

  function start(button, automatic = false) {
    if (tour) return;
    cancelAuto();
    const scope = context();
    if (!scope) return;
    const steps = available(scope);
    if (!steps.length) return;
    // A native <dialog> is in the browser's top layer. Put the mask inside that
    // dialog for this tour without opening a second dialog or disturbing its form.
    const parent = scope === "settings" ? $("settings-overlay") : document.body;
    parent.appendChild(layer());
    tour = {scope,steps,automatic,index:0,scroll:new Map(),inert:new Set(),restore:button || $("btn-tour"),
      target:null,direct:false,observer:typeof ResizeObserver === "function" ? new ResizeObserver(syncLayout) : null};
    update(0);
  }

  async function remember() {
    if (seen) return;
    seen = true;
    const res = await Api.notifyPreferences({tourSeen:true});
    if (!res.ok) {
      seen = false;
      showMessage("warn","已关闭引导。本次偏好暂未保存，下次打开时可能再次显示。");
    }
  }

  function end(accepted, activated = false) {
    if (!tour) return;
    const state = tour;
    state.observer?.disconnect();
    clearIsolation();
    tour = null;
    const host = layer();
    host.hidden = true;
    delete host.dataset.target;
    delete host.dataset.context;
    delete host.dataset.direct;
    if (host.parentElement !== document.body) document.body.appendChild(host);
    if (!activated) {
      for (const [el,point] of state.scroll) {
        el.scrollLeft = point.left;
        el.scrollTop = point.top;
      }
      if (accepted && visible(state.restore)) state.restore.focus({preventScroll:true});
    }
    if (accepted) remember();
  }

  function cancelAuto() {
    idle = false;
    clearTimeout(timer);
    timer = 0;
  }

  function schedule() {
    clearTimeout(timer);
    timer = 0;
    if (!idle || !readyForHelp || seen || !first || !front || document.hidden || tour) return;
    if (context() !== "home" || first.active.length || first.unread.length || state.currentTask) {
      cancelAuto();
      return;
    }
    timer = setTimeout(() => {
      if (!idle || seen || !front || document.hidden || context() !== "home" ||
          pendingFile || state.currentTask || !$("message").hidden || !$("activity-strip").hidden) return;
      start(null,true);
    },350);
  }

  function activity(data, inFront, requestedAt) {
    if (data.tourSeen === true) seen = true;
    if (data.tourSeen === false && idle && inFront && requestedAt === visibilityId) first = data;
    if (data.active.length || data.unread.length || seen) {
      cancelAuto();
      if (tour?.automatic) end(false);
    }
    schedule();
    if (tour) syncLayout();
  }

  function visibilityChanged() {
    if (tour?.automatic && (!front || document.hidden)) {
      end(false);
      idle = !seen;
    }
    visibilityId++;
    first = null;
    clearTimeout(timer);
    timer = 0;
  }

  function foreground(value) {
    if (front === value) return;
    front = value;
    visibilityChanged();
  }

  function leave() {
    cancelAuto();
    end(false);
  }

  function transition(task,previous) {
    if (!tour || task.status === previous) return;
    if (tour.automatic || (tour.scope === "status" && state.currentTask === task &&
        !ReviewTracker.isActive(task))) end(false);
  }

  function permitted(el) {
    return card().contains(el) || (tour?.direct && tour.target.contains(el));
  }

  function cancelEvent(e) {
    e.preventDefault();
    e.stopImmediatePropagation();
  }

  function keyboard(e) {
    cancelAuto();
    if (e.key === "Escape" && e.repeat && escapeHeld) {
      cancelEvent(e);
      return;
    }
    if (!tour || e.isComposing) return;
    if (e.key === "Escape") {
      escapeHeld = true;
      cancelEvent(e);
      end(true);
      return;
    }
    if (e.key === "Tab") {
      const controls = [...card().querySelectorAll("button")].filter(visible);
      if (tour.direct && tour.target.tabIndex >= 0) controls.push(tour.target);
      const i = controls.indexOf(document.activeElement);
      const index = (i + (e.shiftKey ? -1 : 1) + controls.length) % controls.length;
      cancelEvent(e);
      controls[index].focus({preventScroll:true});
      return;
    }
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
      if (e.target.matches("input,select")) return;
      cancelEvent(e);
      if (e.key === "ArrowLeft") back(); else next();
    } else if (!permitted(e.target)) cancelEvent(e);
  }

  function repeatThrough(e) {
    if (!previousPress || !e.isTrusted || !["pointerdown","mousedown","mouseup","click","dblclick"].includes(e.type)) return false;
    if (e.type === "click" && e.detail === 0) return false;
    const age = performance.now() - previousPress.at;
    const nearby = Math.abs(e.clientX-previousPress.x) <= 14 && Math.abs(e.clientY-previousPress.y) <= 14;
    if (age > 1200 || (e.type === "pointerdown" && !nearby)) previousPress = null;
    return !!previousPress && nearby && (age < 450 || e.detail > 1);
  }

  function guard(e) {
    cancelAuto();
    const inCard = tour && card().contains(e.target);
    if (!inCard && repeatThrough(e)) { cancelEvent(e); return; }
    if (!tour) return;
    if (e.type === "click" && e.isTrusted && e.detail && (inCard || tour.target.contains(e.target))) {
      previousPress = {at:performance.now(),x:e.clientX,y:e.clientY};
    }
    if (inCard) return;
    if (e.type === "cancel") {
      cancelEvent(e);
      end(true);
      return;
    }
    if (tour.direct && tour.target.contains(e.target) && tour.target !== $("btn-start-review") &&
        !["dragenter","dragover","drop","contextmenu","submit","wheel","touchmove"].includes(e.type)) {
      if (["click","change","input"].includes(e.type)) end(true,true);
      return;
    }
    cancelEvent(e);
  }

  function init() {
    for (const id of ["btn-tour","btn-tour-settings","btn-tour-evidence"]) {
      $(id).addEventListener("click",e => start(e.currentTarget));
    }
    for (const id of ["tour-close","tour-skip"]) $(id).addEventListener("click",() => end(true));
    $("tour-next").addEventListener("click",next);
    $("tour-back").addEventListener("click",back);
    // Capture before the normal Escape/submit handlers and before a click can reach a dimmed control.
    document.addEventListener("keydown",keyboard,true);
    document.addEventListener("keyup",e => { if (e.key === "Escape") escapeHeld = false; },true);
    for (const type of ["pointerdown","mousedown","mouseup","click","dblclick","auxclick","contextmenu","dragenter","dragover",
      "drop","input","change","submit","wheel","touchmove","cancel"]) {
      document.addEventListener(type,guard,{capture:true,passive:false});
    }
    document.addEventListener("focusin",e => {
      if (tour && !permitted(e.target)) $("tour-next").focus({preventScroll:true});
    },true);
    document.addEventListener("visibilitychange",visibilityChanged);
    document.addEventListener("scroll",e => {
      if (tour && !card().contains(e.target)) syncLayout();
    },true);
    window.addEventListener("resize",syncLayout);
    window.visualViewport?.addEventListener("resize",syncLayout);
    $("settings-overlay").addEventListener("close",() => { if (tour?.scope === "settings") end(false); });
  }
  return {init, visibility:() => visibilityId, ready:() => { readyForHelp = true; schedule(); }, leave, activity, foreground, transition};
})();
