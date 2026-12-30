/* Only the pre-review catalog comes from the installed version. An opinion's
   clinical methods are explicit links in the saved review, not every AI row. */
function clinicalCard(skill) {
  return skill?.group === "clinical" || (Array.isArray(skill?.checks) && Array.isArray(skill.referenceIds));
}

function belongsToSkill(finding, skill, directions = finding.directions || []) {
  if (clinicalCard(skill)) return Array.isArray(finding.skillIds) && finding.skillIds.includes(skill.id);
  return Array.isArray(skill?.directions) && skill.directions.some(code=>directions.includes(code));
}

function referenceLabel(ref) {
  if (ref.kind === "model") return "模型提及，出处待核";
  if (ref.referenceId && ref.kind === "domestic") return "国内依据";
  if (ref.referenceId && ref.kind === "international") return "国际补充依据";
  return "出处待核";
}

function referenceText(ref) {
  return [ref.title,ref.version,ref.section].filter(Boolean).join(" · ");
}

// Plain, selectable text. Opening a local record must never request a URL.
function referenceSources(ref) {
  if (!ref.referenceId || !["domestic","international"].includes(ref.kind)) return [];
  return [ref.sourceRef,ref.noticeRef].filter(url => typeof url === "string" && /^https?:\/\//i.test(url));
}

function skillReadings(skill) {
  const readings = $("skill-readings");
  readings.replaceChildren();
  const add = (title,items,render,open = false) => {
    if (!Array.isArray(items) || !items.length) return;
    const details = reviewNode("details");
    details.open = open;
    const entries = reviewNode("ol");
    for (const item of items) entries.append(render(item));
    details.append(reviewNode("summary",title + " · " + items.length),entries);
    readings.append(details);
  };
  add("核对要点",skill.checks,line=>reviewNode("li",line),true);
  add("先排除这些情况",skill.counterexamples,line=>reviewNode("li",line));
  add("可参考的指导原则",skill.references,ref=>{
    const entry = reviewNode("li");
    entry.append(reviewNode("strong",referenceLabel(ref)),reviewNode("p",referenceText(ref)));
    if (ref.relevance) entry.append(reviewNode("p",ref.relevance));
    for (const source of referenceSources(ref)) entry.append(reviewNode("small",source));
    return entry;
  });
  readings.hidden = !readings.childElementCount;
}

function bindSkillEvents() {
  let edition = 0;
  const overlay = $("skills-overlay");
  const list = $("skills-list");
  const detail = $("skills-detail");
  const action = $("btn-skill-filter");
  const states = {screened:"已筛查", limited:"部分受限", inactive:"未执行", selected:"本轮已选用"};

  function close() {
    edition++;
    hideModal("skills-overlay");
    action.onclick = null;
  }

  function openDetail(skill, button, round) {
    for (const item of list.children) item.setAttribute("aria-pressed",String(item===button));
    $("skill-name").textContent = skill.name;
    $("skill-scope").textContent = skill.scope;
    $("skill-example").textContent = skill.example;
    $("skill-limit").textContent = skill.limit;
    $("skill-state").textContent = round ? (states[skill.status] || "未记录") : "";
    $("skill-state").className = states[skill.status] ? skill.status : "";
    const note = skill.status === "selected" ?
      "下方列出可用方法。实际核查范围请看对应意见。" : skill.detail;
    $("skill-note").hidden = !round || !note;
    $("skill-note").textContent = round ? (note || "") : "";
    $("skill-note").classList.toggle("selected",skill.status === "selected");
    skillReadings(skill);
    const n = round ? state.allFindings.filter(f=>belongsToSkill(f, skill)).length : 0;
    action.hidden = !round || !n;
    action.textContent = "查看本档 " + n + " 条相关意见";
    action.onclick = () => {
      if (!round || round !== state.currentResultId || !n) return;
      close();
      state.filters = {skill, severity:null, category:null};
      applyFilters();
      const table = document.querySelector(".table-wrap");
      table.scrollTop = table.scrollLeft = 0;
      $("filter-skill").focus({preventScroll:true});
    };
    detail.scrollTop = 0;
  }

  async function show(round) {
    const seq = ++edition;
    const task = state.currentTask;
    const tier = state.currentTier;
    const isResult = Boolean(round);
    if (state.submitting || state.export.busy || (isResult && !state.resultHeader)) return;
    if (state.evidence.open) closeEvidence();
    if (state.export.open) closeExportPanel();
    const intro = $("skills-intro");
    const footnote = $("skills-footnote");
    $("skills-title").textContent = isResult ? "本轮审稿技能" : "审稿技能";
    list.replaceChildren();
    $("skills-browser").hidden = true;
    intro.textContent = "正在读取本机记录…";
    footnote.textContent = "";
    showModal("skills-overlay");
    overlay.scrollTop = 0;
    let catalog;
    if (isResult) {
      catalog = state.resultHeader.checkedScope?.reviewSkills;
      if (!catalog?.skills?.length) {
        intro.textContent = "这份历史清单没有逐项技能记录。原有意见、证据和导出仍可正常查看。";
        footnote.textContent = "如需使用当前版本的技能，请确认后另开一轮复审。";
        return;
      }
    } else {
      const response = await Api.reviewSkills();
      if (seq!==edition || !overlay.open) return;
      if (!response.ok || !response.data?.skills?.length) {
        intro.textContent = "暂时无法读取技能，请检查本机服务。";
        return;
      }
      catalog = response.data;
    }
    if (task !== state.currentTask || (isResult && tier !== state.currentTier)) { close(); return; }
    intro.textContent = isResult
      ? TIER_NAMES[tier] + "档 · 按本轮快照查看。数字为当前档位的关联意见数，同一条意见可关联多个技能。"
      : "审查时会自动匹配报告内容。点击各项查看核对方法和判断条件。";
    footnote.textContent = isResult
      ? (catalog.skills.some(clinicalCard) ? "专业技能按意见标注计数。" : "") + "没有关联意见时，仍请核实关键结论。"
      : "完整性线索在标准档和严格档显示为 Warning，供审阅人核实。";
    const summary = task?.reviewSummary;
    const oldFilterOnly = isResult && task?.status === "partial" && summary?.legacy &&
      summary.coverageLimited === false && !ProgressView.limited(task);
    if (isResult && !oldFilterOnly && (state.resultHeader.restrictedNote || ProgressView.limited(task))) {
      footnote.textContent = "本轮有受限内容，具体范围请查看清单上方的受限说明。";
    }
    $("skills-browser").hidden = false;
    let selected;
    for (const entry of catalog.skills) {
      // 只更新经后端核对的旧版语义展示，保留原始技能快照和其他检查的状态。
      let skill = entry.name === "AI31" ? {...entry,name:"跨文件核对"} : entry;
      if (oldFilterOnly && entry.id === "semantic" && entry.status === "limited") {
        const count = knownCount(summary.rejected) ? "过滤 " + summary.rejected + " 条候选。" : "";
        skill = {...entry,status:"screened",detail:"本轮 AI 已复核。" + count + "旧版未保存候选明细。"};
      }
      const n = isResult ? state.allFindings.filter(f=>belongsToSkill(f, skill)).length : 0;
      const item = actionButton(skill.name, "skill-item", () => openDetail(skill,item,round));
      item.dataset.skill = skill.id;
      const value = document.createElement("span");
      if (isResult && skill.status==="limited") item.classList.add("limited");
      value.textContent = isResult ? (skill.status==="inactive" ? "—" : String(n)) : "›";
      item.setAttribute("aria-label",[skill.name,isResult ? states[skill.status] : "",isResult ? n+" 条" : ""].filter(Boolean).join("，"));
      item.append(value);
      list.append(item);
      if (state.filters.skill?.id===skill.id || (!selected && n>0)) selected = item;
    }
    (selected || list.firstElementChild).click();
    list.scrollTop = 0;
    list.scrollLeft = 0;
    const picked = list.querySelector('[aria-pressed="true"]');
    if (picked && list.scrollHeight>list.clientHeight) list.scrollTop = Math.max(0, picked.offsetTop-list.clientHeight/2);
    if (picked && list.scrollWidth>list.clientWidth) list.scrollLeft = Math.max(0,picked.offsetLeft-10);
  }
  $("btn-close-skills").addEventListener("click",close);
  overlay.addEventListener("cancel",event=>{event.preventDefault();close();});
  $("btn-review-skills").addEventListener("click",()=>show(null));
  $("btn-result-skills").addEventListener("click",()=>show(state.currentResultId));
  $("filter-skill").addEventListener("click",()=>{
    state.filters.skill = null;
    applyFilters();
  });
}
