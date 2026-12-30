/* One short tour for each real screen. Copy is fixed and never reads form values,
 * report text, model names, endpoints or API keys. Only explicit user input on a
 * safe highlighted control may enter the underlying UI. */
const Onboarding = (() => {
  const page = () => document.body.dataset.page;
  const labels = {
    terms:"审查词表",
    home:"新手引导", pending:"提交前确认", settings:"模型设置", history:"审查历史",
    status:"审查进度", results:"问题清单", evidence:"证据回看", inspect:"查证详情",
    triage:"人工核实", trash:"回收站", office:"只读预览", diagnostics:"诊断日志",
    comparison:"主报告互查", rounds:"跨轮追踪", recheck:"换模型复审", skills:"审稿技能", project:"新建项目",
    suggest:"识别材料", scope:"送审范围", coverage:"覆盖明细"
  };
  // Guards are attached to the live controls. Never advance by triggering a
  // payment, upload, verification, export, delete, decision or native picker.
  const step = (target,title,text,direct = false,selector = "#" + target) =>
    ({target,title,text,direct,selector});
  const inspectStep = (target,selector = "#"+target) => step(target,"逐条打开查证详情",
    "点「查证详情」可回看四类已存资料，或围绕这条意见连续追问。只有发送问题时才会调用模型，可能增加用量。",true,selector);
  const history = () => step("btn-history-home","从历史找回审查",
    "按稿名或模型查找。可回看清单、继续暂停任务或批量整理记录。",true);
  const file = () => step("btn-choose-file","选择报告和佐证材料",
    "可多选 PDF、DOC、DOCX，或导入 ZIP、文件夹。DOC 先转副本，XLSX 作佐证。",true);
  const retryCost = "缺少回执、超时或限流时，通常会对未确认的内容再试最多两次。内容过长可拆分，候选可能另行复核，实际用量会增加。";
  const sourceLimit = "分批会带上相关前文、表头或定义，还会综合复核。比如人数写在摘要、口径藏在附录，跨章差异仍可能漏掉。";
  const hasBudget = () => !!$("cfg-call-limit");
  const fullRound = task => task?.fullReview || task?.coverage?.fullReview ||
    (task?.modelCallLimit ?? task?.coverage?.modelCallLimit) === "all";
  const viewingRecords = () => $("evidence-panel").classList.contains("vision-reader");
  const projectStep = () => step("project-select","按项目分开管理",
    "这里切换个人项目，「+」可新建。项目旁的「⋯」或右键可以移到回收站，原稿和已导出文件会保留。",true);

  function homeSteps() {
    const steps = [];
    if (!$("activity-strip").hidden) steps.push(step("activity-open","回到正在处理的任务",
      "点这里查看当前进度或已保存的结果。窗口里有新选稿时，可先保留选稿再查看。",true));
    if (!pendingFile) {
      const workspace = visible($("recent-list"));
      const noProject = visible($("btn-restore-project"));
      if (noProject) return [
        step("btn-restore-project","从回收站找回项目","先恢复整个项目，再查看其中的审查记录或材料。历史和原有工作目录会随项目恢复。",true),
        step("btn-new-project","也可以新建项目","输入新的项目名称，按需选择工作目录。新建同名项目会使用新的项目标识。")
      ];
      return [...steps,
        step("btn-open-settings",hasModel() ? "查看和切换模型" : savedModelHint ? "选用已保存的模型" : "配置审查模型",
          hasModel() ? "每轮选用一个模型。更换模型只影响新一轮，已有清单可回看。遇到连接问题可在设置中查「诊断日志」。" :
          savedModelHint ? "在「模型设置」选中保存项，点「验证并选用」。看到「使用中」后再审查。可在设置里打开「使用引导」。" :
          "可以先选稿。在「模型设置」添加或选用服务，再确认开始审查。设置页有单独的「使用引导」。",true),
        projectStep(),
        file(),
        step("btn-pick-directory","按项目保留材料和结果","可选文件夹作为工作目录。提交时外部材料复制到「项目资料」，每轮严格档 Word 和 Excel 自动归入「审查结果」。"),
        step("btn-import-directory","从工作目录补交","这里先预览目录中的文件。「提交材料」后按版本归档，来源文件保留。更换或解除目录前，请先确认手头的选稿。"),
        step("btn-current-materials","继续核对已提交材料","可重开材料清单、补交修订稿或移除一份材料。历史清单仍按当时的版本回看。",true),
        step("btn-review-skills","AI 会检查到哪里",
          "点这里看检查方法。侧栏「审查词表」可收录术语和代码名。长稿按批复核，跨段结论、图中数字及页眉页脚可能漏检，请回原稿确认。",true),
        ...(workspace ? [step("recent-more","整理最近审查","右键记录或点「⋯」，可删除这一轮或打开回收站。批量整理请去「审查历史」。",false,"#recent-list .trash-more")] : []),
        history()];
    }
    const m = pendingFile.materials;
    if (m?.expired) return [...steps,
      step("material-expired","先更新材料预览","材料、目录或项目已变化时，重新选择文件或从已提交材料重新读取，再确认报告与佐证。"),
      step("btn-replace-file","重新选取材料","核对文件版本和目录后再提交。已有审查记录仍按原版本保留。"),history()];
    if (m && !m.single) steps.push(
      step("material-step",m.matching ? "逐份核对关联" : "先核对文件分类",
        m.matching ? "每份主报告有独立的佐证范围。未选中的材料不会参与这份报告的关联核对。" :
        "先按格式列出候选。PDF、DOCX 和转好的 DOC 副本可选报告或佐证，XLSX 用作佐证。「待确认」需要你指定用途。"),
      step("btn-material-suggest","可选的 AI 材料识别",
        "勾选要识别的文件，确认模型和费用后才会发送文件名、已指定用途和可见文字摘录。AI 建议先加入草稿，正式审查另行确认。也可手动分配。"),
      step("catalog-more","移出已提交材料","右键材料或点「⋯」可从清单移除这份材料，保留各版文件和历史结果。",false,"#material-roles .catalog-row .trash-more"),
      step("material-skipped","检查跳过的材料","展开查看跳过原因。需要核对的文件若在这里，请先处理格式或可读性问题。",true,"#material-skipped > summary"));
    if (m?.enabled && !m.catalog) steps.push(step("btn-commit-materials","提交到当前工作目录",
      "提交会保留除「忽略」外的材料，包括「待确认」。可先只交佐证，之后补交主报告。提交归档本身无需调用模型。"));
    if (m?.catalog) steps.push(
      step("btn-replace-file","继续补交","可补交文件、ZIP 或文件夹。提交后与已有材料合并，请再核对每份主稿关联哪些佐证。",true),
      step("archive-paths","查看本轮材料位置","展开查看工作目录中的原稿或修订版位置。",true,"#archive-paths > summary"),
      step("btn-material-more","从材料清单移除","这里可以将已提交材料移入回收站。工作目录内各版文件和历史审查记录仍保留。"));
    if (m && !m.matching) return [...steps,
      step("btn-material-match","为每份报告选择佐证","先确定至少一份主报告。多稿时可逐份手动勾选佐证，或先用 AI 识别材料再核对。已有归档材料时，按提示先提交本批。"),
      step("material-classify-hint","分类后再确认",m.enabled ?
        "指定报告和佐证后再核对关联。只有佐证时，可先保留材料，之后再补交主稿。" :
        "至少需要一份主报告。只有佐证时请连同报告重新选择。待确认和忽略的文件会跳过。"),
      history()];
    if (m && !m.single) {
      steps.push(
        step("material-main","逐份确认佐证","按相对路径区分同名文件，切换报告逐项勾选。多份报告可共用一份佐证，「全选佐证」只作用于当前这份。",true),
        step("material-overview","复查全部关联","展开核对各主稿对应的佐证。需要重新分配用途时可返回「修改分类」。",true,"#material-overview > summary"),
        step("comparison-enable","需要比较多份报告时","开启「主报告互查」后选 2–10 份允许彼此查阅的主稿。AI 会另行对照这些主稿的可读内容，可能增加用量。佐证只供各稿单独审查。"),
        step("material-selected","核实附件中的关键数值",hasBudget() ?
          "所选佐证与主报告按本轮范围分批交给 AI。Excel 公式取已保存的值。PDF 佐证中标为本机识别的扫描页仅发送可辨文字，请核对原页。" :
          "确认范围内的佐证可读文字和数值会独立分批送审。Excel 公式取已保存的值。隐藏内容默认排除，授权时可另外勾选。"));
    } else if (!m?.catalog) {
      steps.push(step("btn-replace-file","核对选中的稿件","点「更换文件」可重新选择。移除本次选稿会清空预览，原文件保留。",true));
    }
    const pdf = (pendingFile.format || extOf(pendingFile.originalName || pendingFile.name || "")) === "pdf";
    const scope = pdf
      ? "PDF 正文分批时，识别为重复页眉页脚、页码或未读的文字会跳过。开启图文复核后，每一页的图像都可能包含页边内容。"
      : "Word 按章节、段落和表格定位。正文复核跳过页眉页脚。可识别的内嵌图按段落和文字块定位。题注不明确时请对照原图核实，曲线和流程分支也请回原稿核对。";
    return [...steps,
      step("pending-note","确认发送范围",hasModel() ?
        "先核对服务和材料。「开始审查」后先在本机清点，点「确认范围并开始」才会发送稿件。开启图文时还会发送当前 PDF 各页图像。" :
        "先按提示选用模型。验证连接使用测试消息，确认开始后才会送审稿件。"),
      step("btn-start-review",hasModel() ? "确认后再开始" : modelSetupAction(),
        !hasModel() ? "退出引导后选用模型，再点「开始审查」提交。模型验证和正式审查都可能计费。" :
          m && !m.single ? "先核对每份报告和勾选的佐证。下一页可看本批位置、缺口与排除项。确认范围后按顺序逐份审查，可能产生费用。" :
          "点「开始审查」先在本机清点。确认范围后才发送，模型调用可能计费。"),
      step("reading-scope","哪些内容容易漏掉",m && !m.single ? sourceLimit : scope,false,
        m && !m.single ? "#material-count" : "#pending-name"),
      history()];
  }

  function settingsSteps() {
    const existing = $("cfg-profile").hidden;
    const use = existing ? "验证并选用" : "验证并使用";
    return [
      ...(existing ?
        [step("btn-new-model","添加另一个模型","选择一项先看连接与保存状态。点「选用」会验证服务。移除配置需再次确认，已有审查清单可继续打开。",true),
         step("btn-same-api","复用已有连接","可沿用这个服务的地址和凭据，另选一个模型名。每个模型可独立选用和移除。",true)] :
        [step("cfg-endpoint","连接模型服务","填写兼容 OpenAI 的服务地址。远程服务使用 HTTPS。本机免密服务的密钥可留空。",true),
         step("cfg-source","复用已选连接","沿用此连接的地址和凭据，再为新模型单独选择名称及是否保存。"),
         step("cfg-catalog","从列表选择模型","选一个已返回的模型。列表末尾可切回手动输入，读取列表会访问模型服务。",true),
         step("cfg-model","指定审查模型","填写模型名，或在退出引导后点「读取模型列表」。读取时会联系服务，尚未发送稿件。",true),
         step("remember-model","决定是否记住模型","不勾选时只在本次运行使用。勾选后凭据由系统保管，重开应用时仍要「验证并选用」。",false,"#cfg-remember-label")]),
      step("cfg-thinking-row","思考模式默认开启","支持时可按模型单独关闭。强度沿用模型默认值，可能增加耗时和用量。补查、追问沿用原轮选择。未知接口跟随服务设置。",true),
      step("review-budget",hasBudget() ? "设置每份报告的请求上限" : "核对送审范围与用量",
        hasBudget() ? "展开「长稿与用量」。自动档下，图文 PDF 每份最多 96 次，其他报告 24 次。正文、读图和自动补查共用额度。" :
          "展开「送审范围与用量」。新任务按实际内容分批，读图和自动补查可能增加费用。原有结果可回看，重新审稿前请再次检查发送范围。",true,"#review-budget > summary"),
      step("cfg-call-limit","用量按每份稿件设置","可选自动、24、96 或 240 次。文字按每批最多 12,000 字符或 100 个文本单元切分，图文批次可能更短。"),
      step("model-notice","自动补查也会计入用量",retryCost),
      step("settings-trace","查看这次验证的诊断","点击查看已保存的步骤、耗时和异常类型。检查凭据和模型服务前，可先定位失败环节。",true),
      step("btn-test-settings","测试连接能验证什么","测试会访问服务，可能计费，保留当前选用的模型。连接通过后，实际稿件的回复格式仍要在审查时核对。"),
      step("btn-save-settings","验证后再使用","退出引导后点「" + use + "」。验证可能产生少量费用，测试消息不含报告内容。" + (hasBudget() ? "调整的请求上限会随选用生效。" : "")),
      step("btn-diagnostics","连接有问题时看这里","点「诊断日志」，按异常筛选，查看读取凭据、模型列表或验证步骤与耗时。可单独复制一次操作的诊断。",true),
      step("notify-options","离开窗口也能收到提醒","可开关" + (windowsWorkbench ? " Windows " : " Mac ") + "系统通知。关闭后仍可在审查历史查看未读提醒。",false,"#notify-options label")
    ];
  }

  function statusSteps() {
    const t = state.currentTask;
    const active = ReviewTracker.isActive(t);
    const limit = t?.modelCallLimit ?? t?.coverage?.modelCallLimit;
    const full = fullRound(t);
    const budget = !full && (Number.isSafeInteger(limit) || (limit == null && hasBudget()));
    return [
      step("progress-stages","查看各阶段用时","这里分别计时读取文件、定位原文、AI 审稿和保存清单。收起进度不会暂停任务，暂停期间停止计时。"),
      step("progress-section","已处理也可能包含受限项","页数、检查项或批次数对应当前阶段。等待单次回复时显示活动条。读图与正文分开统计，进度走满仍需核对结果。"),
      step("coverage-status-open","查看当前逐项回执","点「覆盖明细」可查本轮已有记录。在进度页只能查看。等清单生成后，可从部分完成的清单处理待补查项。",true),
      step("progress-details","查看送审与用量",full ?
        "按内容和模型容量安排批次。过长或截断时可能拆分，补查另有请求并可能计费。批次返回后请再核对逐项回执。" : budget ?
        "读图、正文和补查共用上限。比如上限 24 次、读图用了 6 次，正文和补查合计最多 18 次。达到上限时请查未送审范围。" :
        "展开看当前步骤、复核批次和用量。超时或限流时可能自动补查，额外调用也可能计费。",true,"#progress-details > summary"),
      step("progress-refresh","连接中断时先刷新","可等自动重连，或点「立即刷新」读取现有任务的进展。先确认状态，避免重复提交。"),
      step("btn-cancel",active ? "收起进度，继续工作" : "回到选稿页面",
        active ? "顶部仍会显示进度，点回去就能继续看。可以最小化应用，请保持电脑唤醒。" :
          "可以准备另一份报告。此前记录保留在「审查历史」。",true),
      step("btn-pause","暂停要等进度保存","退出引导后点「暂停审查」。系统停止派发新批次，等待已发出的请求结束并保存。看到暂停或中断状态后再离开。"),
      step("interrupted-reason","先核对暂停原因","已有审查进度会保留。若原因涉及原稿、服务或方法，请先按提示确认，再决定继续或另开一轮。"),
      step("btn-resume","继续原来这一轮","核对原稿快照、原服务和模型。继续时复用匹配的已完成批次，剩余请求仍计入原轮次。"),
      step("failed-details","查看失败详情","展开查看停止阶段、失败批次和处理建议。先分清是文件读取、模型回复还是清单保存出错。",true,"#failed-details > summary"),
      step("btn-failure-diagnostics","追查本次异常","查看本轮操作的步骤与状态。脱敏诊断可帮助定位异常，诊断日志中没有稿件或模型回复正文。",true),
      step("btn-check-config","核对模型设置","鉴权或访问异常时，核对服务、模型和密钥。回复为空或格式异常时，也请核对模型输出能力。",true),
      step("btn-retry","确认后再重试",(hasModel() ? "先核对服务和发送范围。" : "先在模型设置选用模型。") +
        "重试使用原稿快照另开一轮，可能增加费用。稿件已经修改时请重新选稿。"),
      step("btn-view-results","查看已保存的清单","读取的是本轮结果。若暂时读取失败，可重新读取，无需再次送审。",true),
      step("status-comparison","查看互查进度","主报告的单稿审查和组内互查分别记录，点这里查看成员及互查范围。",true)
    ];
  }

  function resultsSteps() {
    const task = state.currentTask, summary = task?.reviewSummary;
    const legacy = summary?.legacy, full = task?.coverage?.fullReview;
    const filtered = $("filter-error").getAttribute("aria-pressed") === "true" ||
      $("filter-warning").getAttribute("aria-pressed") === "true" || $("category-select").value ||
      !$("filter-skill").hidden;
    const filtering = full?.candidates?.length ?
      "在「覆盖明细」选「候选核验」查看引用位置、补证原因和核对状态。" : legacy ? "旧记录只显示已保存的统计，缺少明细时无法逐条还原。":
      "比如表中两格都是 10，缺少列号时难以确定引文位置，候选可能被过滤。";
    return [
      step("result-notice-coverage","优先核对未查全的范围","点「查看未核实范围」，检查受影响的章节、页图、佐证或检查项。即使当前档位为零条，也请先确认这些缺口。",true),
      step("coverage-results-open","先看哪些项目拿到了回执","点「覆盖明细」核对主稿、佐证、对照和综合复核。例如佐证 15/15，对照仍可能只有 14/15。逐项确认后仍要核对关键差异。",true),
      step("review-breakdown","先分清批次和具体位置",full ?
        "「核验详情」看请求和候选。有查证记录时可展开看调阅、复算和发回情况。格式有效也可能漏掉某个位置，逐项确认请看「覆盖明细」。" :
        "查看已保存的批次和候选统计。旧记录缺少逐项回执时，逐项核验情况未知。即使 1/1 批返回，仍可能漏掉跨章差异。",true),
      step("review-candidates","看懂 AI 候选去向","AI 会复核疑点和合并重复意见。依据不足的疑点可转人工。未送审位置另列。"+filtering),
      step("triage-open","单独核实候选","打开「人工核实清单」看模型理由、待核原因和原文。含已处理项，可按状态单独导出。采纳后原稿和正式清单保持原样。",true),
      step("tier-select","切换严格程度","切换严格、标准和宽松只读取已保存的结果。新审查由 AI 确定意见和级别。切换档位只调整显示范围，原意见保留。",true),
      step("filter-error","筛选明确问题和疑点","Error 是明确问题，Warning 需判断。可叠加类别或技能，再点「清空筛选」。正式清单的 Warning 与转人工候选分开。",true),
      step("finding-context","连同上下文读原句","底色标出本条引用的原文，前后的小字只供对照。表格可结合表头和同行内容核对。较长时点「展开上下文」，无需请求模型。",false,"#findings-body .quote-block .finding-quote"),
      inspectStep("inspect-open","#findings-body .inspect-open"),
      step("source-link","从位置直接回到原文","点蓝色位置核对原句、对照和上下文。回看面板的「查证详情」还可查看本条的判断依据。",true,"#findings-body .col-source button.loc-link"),
      step("findings-empty",filtered ? "本次筛选没有匹配项" : "本档暂未列出意见",
        (filtered ? "点「清空筛选」恢复本档意见。" : "可切到严格档查看。") +
        "有意见时，问题类别下方才有「查证详情」。即使零条，仍请复核关键数字和结论。"),
      step("btn-vision-records","对照原图核对读数","点「查看读图结果」对照表头、单位和曲线。图页被识别后，还要单独核对正文复核的返回范围。",true),
      step("results-materials","查看实际关联的材料","展开核对本轮引用的佐证及受限内容。文件成功读取后，关键单元格、扫描页和未读出的公式值仍需人工回查。",true,"#results-materials > summary"),
      step("results-office","回看本轮文件","打开只读预览，按段落、表格或工作表单元格定位。若有多份可预览文件，可在旁边的列表切换。",true),
      step("results-comparison","单独查看主报告互查","点这里核对参与报告、人数和去向。互查清单与每份报告的意见分别保存和导出。",true),
      step("results-round-diff","比较两轮问题","在本机对照两轮严格档记录。请同时查看范围变化，后轮缺少核验时会显示「本次未核实」。",true),
      step("results-archive","核对归档状态","查看本轮严格档文件的保存位置或失败提示。重试归档只补存结果，手动导出可另存当前档。"),
      step("btn-result-skills","看本轮用了哪些方法","有技能记录时可查看判断条件。专业技能按本档意见标注计数，选用后仍需核对实际范围。跨章结论和复杂图表请逐一核实。",true),
      step("btn-export-excel","导出 Excel 或 Word","退出引导后导出本档完整清单。临时筛选只改变显示。"+($("context-heading").hidden ? "" : "按意见序号查「原文上下文」工作表或附录。")+(full ? "另附覆盖统计和未完成项。" : "")+"人工候选在人工核实清单中单独导出。"),
      step("round-select","切换同稿审查记录","在同一份稿件和相同材料版本的已存结果间切换，无需再次调用模型。",true),
      step("btn-recheck","用同一快照另开一轮","可沿用或更换模型。确认复审会重新发送本轮需要的材料并产生新用量。稿件内容变更后请重新选稿。")
    ];
  }

  function historySteps() {
    const selection = !$("history-selection").hidden;
    return [
      step("history-search","按报告或模型查找","输入文件名、模型、版本或归档路径筛选当前项目。多选时改变搜索范围，移出结果的勾选会清除。",true),
      step("history-unread","找到待看的提醒","点「查看未读」打开对应任务，可能切到另一项目。看过后提醒会标为已读。",true),
      step("history-row","按状态选择下一步","暂不送审的任务可从这里重新核对范围。旧任务按原设置继续。完成后回看清单，暂停或中断先核对原服务和模型。",false,"#history-list .history-item > button"),
      step("history-more","整理单条审查记录","右键记录或点「⋯」可打开回收站。删除时先确认稿名、时间和版本，已提交材料保留。移走互查成员后，恢复齐全才能再看该组。",false,"#history-list .history-item > .trash-more"),
      step("history-comparison","打开这一组的互查","查看成员版次、互查范围和共用的组内清单。各份单稿的审查意见仍可分别查看。",true,"#history-list .comparison-link"),
      step("history-rounds","对照修改前后","同项目同名主稿可按提交顺序选择前后轮。对照使用严格档已存结果，未核实的部分会另列。",true,"#history-list .round-diff-link"),
      step("btn-history-select",selection ? "结束多选" : "按筛选批量整理",
        selection ? "点「取消多选」可退出选择状态。确认删除前，先核对当前搜索范围和已选条数。" :
        "退出引导后点「多选」。全选只勾当前筛选下可删除的记录，运行和排队中的记录会受到保护。删除所选还需确认。"),
      step("history-select-all","只全选当前可删记录","核对勾选数量再点「删除所选」。取消或退出多选可保留原记录。"),
      step("btn-history-trash","确认后移到回收站","核对每条记录的版本，确认后移入回收站。移走互查成员后，相应互查会暂时隐藏。"),
      step("btn-trash","恢复和彻底删除","回收站列出本项目移除的记录、材料和所有已删除项目。可逐条恢复。清空会涉及列表里的其他项目，请先核对。",true),
      step("btn-home","开始一轮新的审查","点「新建审查」回到选稿页。新审查另存一轮，原结果仍可回看。",true),
      step("btn-history-back","返回之前的页面","回到刚才的稿件或选稿页，保留原来的审查记录。",true)
    ];
  }

  function evidenceSteps() {
    const reader = viewingRecords();
    return [
      step("vision-page","按页查看图表","切换本轮有记录的页面，把识别的表格、分组和读数与原图核对。",true),
      step("evidence-finding-meta", reader ? "核对读图内容" : "先读本条意见",
        reader ? "先确认表头和图例，再核对坐标轴、单位和数字。缺录或模糊的部分请回到原页。" :
          "这里说明问题类型与判断理由。请对照原文中的对象、时间、单位和统计口径。"),
      ...(!reader ? [inspectStep("btn-inspect-evidence")] : []),
      step("evidence-source","找到问题原文","主位置是本条意见指向的文字或图表。展开已有预览核对上下文。定位受限时请按摘录回到原文件。",false,"#evidence-body .is-source h3"),
      step("evidence-related","核对另一处表述","对照可能在同一报告，也可能来自关联佐证。先核对文件和版本，再比较数字、单位和适用人群。",false,"#evidence-body .is-related h3"),
      step("evidence-office","只读查看本轮快照","点「只读预览」核对所指段落、表格或单元格。这里沿用当前版本，原稿保持只读。",true,"#evidence-body .office-open"),
      step("btn-evidence-close","回到问题清单","关闭回看面板，返回本轮清单和原先的阅读位置。",true)
    ];
  }

  function inspectionSteps() {
    const tab = (key,title,message) => ({...step("inspect-"+key,title,message,false,
      '#inspect-tabs [data-inspect-command="'+key+'"]'),panel:key});
    return [
      tab("chat","围绕当前意见追问","打开详情会带入本条意见和已有证据。可请 AI 核对分母、复算比例。看到「回看引文」可逐个核对输入来源。每条意见的讨论单独保存。"),
      tab("evidence","原文对照","先看问题位置，再看对照引文。例如人数不同，先核对是否是同一人群、同一时点。"),
      {...step("inspect-jump","查看段落或单元格","点「回看原文」可打开本轮证据，核对完返回查证对话。若找不到原文，请结合已存摘录核对原件。",false,
        "#inspect-content [data-inspect-source]"),panel:"evidence"},
      tab("why","判断依据","看理由、级别和已存的比较口径、反证、复算过程。看到「模型提及，出处待核」，请核实文献来源和适用性。"),
      tab("scope","核查范围","查看这条意见用到了哪些资料。整稿已查范围、待补查和读取缺口可在清单的「覆盖明细」查看。"),
      tab("trace","审查过程","看本轮保存的来源和处理记录。旧轮保留原来的来源。已存资料可直接回看，不会产生模型用量。"),
      {...step("inspect-menu","快速查看已有资料","点左侧斜杠可选择四类已存资料。查看这些资料和跳转原文都不会发起模型请求。"),panel:"chat"},
      {...step("inspect-model","先看模型与发送范围","展开「本次查证」查看使用的模型、资料范围和用量。若提示授权，先核对本次选择。"),panel:"chat"},
      {...step("inspect-input","像对话一样连续提问","可以问“这里是目录标题，请结合下一页再判断”，或“请核对附件里的人数”。按回车发送，Shift 加回车换行。"),panel:"chat"},
      {...step("inspect-submit","发送、停止与重试","发送会调用 AI，可能计费。回答中可停止，失败时能重试。后续讨论单独保留，不会改写原文和正式清单。",false,"#inspect-query"),panel:"chat"}
    ];
  }

  function modalSteps(scope) {
    if (scope === "suggest") return [
      step("suggest-model","核对模型与思考设置","识别前请核对本机或外部服务的名称和地址。更换模型后仍需确认本次识别。"),
      step("suggest-notice","材料识别单独授权","识别时会请求模型 1 次，可能计费。每份文件最多发送 600 字可见文字、文件名及已指定用途。隐藏行列、批注和页图留在本机。"),
      step("suggest-all-label","按文件选择范围","可勾选部分文件或全选可用文件。请按相对路径确认同名文件，忽略项已排除。"),
      step("suggest-count","核对选择与建议","先核对文件数量，收到结果后查看每份用途和各稿关联的理由。手动指定的用途、勾选和取消都会保留。"),
      step("suggest-confirm","确认后才会发送","退出引导，再点「确认发送并识别」。保留原分配或将建议加入草稿，都不会自动开始正式审查。"),
      step("suggest-apply","检查后加入草稿","返回分类页再逐份确认佐证。正式审查前将单独列出送审模型、文件范围和费用提醒。")
    ];
    if (scope === "scope") return [
      step("scope-target","先确认接收材料的服务","这里显示本次使用的模型和目的地址。当前正在本机清点，正式审查须单独确认。"),
      step("scope-notice","确认会发送什么","主稿和佐证的可读文字、数值及上下文分批送审。图文审查会发送 PDF 主稿各页图像。标为本机识别的 Word 内嵌图和佐证扫描页只发可辨文字。"),
      step("scope-gaps","先处理读取缺口","展开查看哪些内容没读到。例如 Excel 公式缺少已保存的结果。请核对原文件，需要补齐材料时先选「暂不送审」。",false,"#scope-gaps > summary"),
      step("scope-warnings","检查发送范围提醒","展开看需要特别留意的位置和原因。请留意 Excel 隐藏内容、公式缓存或 PDF 页图中可能带出的信息。",false,"#scope-warnings > summary"),
      step("scope-excluded","核对本轮排除项","展开查看排除位置和原因。只在 Word 页眉、页脚出现的版本号请回原文件核对。",false,"#scope-excluded > summary"),
      step("scope-files","核对主稿、佐证和版本","逐稿核对关联文件和版本。展开查看段落、内表位置与格址。公式和文本框转为顺序文字时，请对照原稿核实符号和版式。",false,"#scope-body h3"),
      step("scope-hidden-option","隐藏的 Excel 内容单独授权","隐藏工作表、行和列默认排除。勾选会重新清点本批所选 Excel，连同隐藏内容一起送审前请再核对。引导保持当前选择。"),
      step("scope-reload","重新获取清点结果","清点失败或文件版本变化时，退出引导后点「重新清点」，再核对模型、版本和授权范围。"),
      step("scope-cancel","还需要确认时先停在这里","「暂不送审」保留这次任务。稍后可从「审查历史」打开它，再核对范围。修订了原文件请重新选稿。"),
      step("scope-confirm","确认后才开始送审","退出引导后，确认允许发送这些材料，再点「确认范围并开始」。长稿、读图和补查可能增加用量。")
    ];
    if (scope === "coverage") {
      if ($("coverage-actions").dataset.decision) return [
        step("coverage-action-note","核对本机记录","请确认主稿位置和人工判断。保存或撤销仅更新本机的人工记录，AI 逐项确认数、原稿和正式清单保持原样。"),
        step("coverage-cancel-action","还想再看时","结束引导后点「取消」，保留刚才选择的位置，确认依据后再决定。")
      ];
      if (!$("coverage-actions").hidden) return [
        step("coverage-action-note","核对这次操作的范围","补查前核对内容、接收服务和用量。转人工只标记选中的位置并保留原因。走完引导后仍由你决定。"),
        step("coverage-cancel-action","想再看原文时","退出引导后点「取消」，返回刚才的记录。确认补查会使用原授权，可能产生费用。")
      ];
      const kind = $("coverage-kind").value;
      const info = {
        missing:"待补查表示缺少有效回执。读取缺口要回原文件核对，必要时补齐材料重新审查。",
        manual:"人工核对只记录本机判断，AI 确认数保持原样。要采纳或忽略 AI 提出的疑点，请回到「人工核实清单」。",
        reviewed:"这里保留人工判断和时间。结果页可撤销，返回「待人工」。AI 完成情况仍以本轮原始回执为准。",
        excluded:"核对本轮主动排除的位置和原因，尤其是隐藏内容与页边信息。",
        warnings:"检查材料发送范围和提醒原因，回到原始版本核对相关内容。",
        candidates:"查看初核、过滤或复核原因。位置有歧义时请回看原文。过滤原因只说明核验结果，候选本身仍需结合原件判断。",
        main:"按主稿中的文字或表格行查回执，留意长段是否分片。",
        material:"佐证独立核查。行和单元格位置帮助定位，还需另看它与主稿的对照关系。",
        relation:"查看主稿和佐证的对应位置。有差异也可能已确认，请回正式清单核对数字。",
        synthesis:"「综合复核」按组统计跨段或跨章的核对。「已有意见」按条统计模型已经复核的原意见。仍待处理时原判保留。",
        recheck:"部分 AI 候选会再次交模型核实。对照「候选核验」查看记录。"
      };
      return [
        step("coverage-counts","从应查到逐项确认","分开看应查、读取、发出、有效返回和逐项确认。回复格式有效也可能缺号。比如佐证 15/15，对照关系可能仅确认 14/15。"),
        step("coverage-kind","按核查类型查看", "下拉列表只列有记录的类型。" + (info[kind] || "进度页只读，清单生成后再处理缺项。")),
        step("coverage-query","查找记录","可按位置、批次或原因查找。搜索和翻页只改变显示。在「查证对话」可查看一条意见的依据或向 AI 追问。"),
        step("coverage-source","展开回看原文","退出引导后展开「查看原文」或「查看对照原文」。两侧都可定位时，对照原文、单位和统计口径。",false,'#coverage-items [data-content="source"] > summary'),
        step("coverage-explanation","查看疑点与复算","这里按实际记录展示原疑点、复算输入和结果、模型说明。原疑点可能经过补证或撤回，正式意见以清单为准。",false,'#coverage-items [data-content="reasoning"] > summary'),
        step("coverage-receipts","查看回执和片段","长行或过长的段落可能拆成多片。展开查看各片的状态、批次和证据位置。逐项确认后仍可能发现差异，也可能漏检。",false,'#coverage-items [data-content="receipt"] > summary'),
        step("coverage-item-repair","只想补查这一处","用该行「只补查这一项」。沿用原授权、服务和模型，发送相应原文与必要背景，可能计费。确认后另存一轮，保留原报告。",false,'#coverage-items [data-coverage-action="repair"]'),
        step("coverage-item-manual","把这个位置留给人工","「转人工核实」标记这处位置并保留原因，后续补查会跳过它。它会列入这里的「待人工」，与可采纳的 AI 候选分开。",false,'#coverage-items [data-coverage-action="manual"]'),
        step("coverage-choose","核对未配对的佐证","结束引导后点「选择主稿核对」。按位置或原文查找，选中对应的主稿位置，逐处对照两侧原文。",false,'#coverage-items [data-coverage-action="choose"]'),
        step("coverage-select-main","选择本轮主稿位置","请核对佐证与主稿的对象、时间及单位。选择「两处一致」或「存在差异」后还需确认。无法判断则保留待人工。",false,"#coverage-items .coverage-editor select"),
        step("coverage-reviewed","保存人工判断","核对原文后点「标记人工已核对」，二次确认后保存到「人工已核对」。只在本机保存，AI 完成数保持原样。",false,'#coverage-items [data-coverage-action="reviewed"]'),
        step("coverage-undo","撤销人工核对","退出引导后点击，确认撤销可将这一项移回「待人工」。原有模型回执、报告和导出保持原样。",false,'#coverage-items [data-coverage-action="undo"]'),
        step("coverage-repair","顶部按钮处理全部待补查项","「只补查缺项」涵盖本轮全部待补查项，包括搜索或翻页后看不到的项。请核对确认框里的总数。只查一处请用行内按钮。"),
        step("coverage-range","回到原记录",page() === "status" ?
          "进度页只读。清单生成后，可在部分完成的结果页处理待补查项。列表一页最多 25 条。" :
          "每页最多 25 条。关闭后回到清单，按意见点「查证详情」。补查只补回执，补齐后仍需核对关键数字。")
      ];
    }
    if (scope === "project") return [
      step("new-project-name","为一组报告命名","建议用研究编号和阶段区分不同项目。项目内管理各轮记录、材料和清单。",true),
      step("new-project-directory","工作目录可以稍后再选","建议为项目选择独立的文件夹。目录中的已有文件需另行导入和确认，创建项目不会自动开始审查。"),
      step("project-create","核对后创建项目","创建后再选择报告和佐证。启用工作目录归档时，外部文件会在提交后复制进「项目资料」，来源文件保留。",false,
        '#new-project-form button[type="submit"]')
    ];
    if (scope === "triage") return [
      step("triage-filters","按人工判断筛选","「全部」包括已处理的候选。选择待核实、已采纳、已忽略或误判，看看还有哪些意见要处理。"),
      step("triage-select","切换一条候选","窄窗口可用这里的列表切换。下方会显示对应待核原因、模型理由和原文证据。",true),
      step("triage-check","先读为什么待核","例如原文提到模型，却未明确要求列出版本。先核对适用条件，再看其他章节是否已经解释。",false,"#triage-check strong"),
      inspectStep("triage-inspect"),
      step("triage-evidence-title","逐处回看原文","点证据旁的「查看原文」，核实主位置与对照。可在证据间切换，再返回这条候选。"),
      step("triage-context","结合上下文判断","底色标出候选的引用。先读周围的文字或同行数据，再核对待核原因。点「展开上下文」可查看较长的摘录。",false,"#triage-refs .quote-block .finding-quote"),
      step("triage-actions","保存自己的判断","可采纳、忽略、标记误判，之后也能恢复待核。判断随本轮保存在本机，原稿和正式清单保持原样。"),
      step("triage-xlsx","按当前状态单独导出","先选「已采纳」等状态，再导出 Excel 或 Word。可在「原文上下文」中按候选批次和序号对照。"),
      step("triage-empty","没有匹配的候选","切换到「全部」查看本轮其他候选。旧版若未保留逐条记录，无法从汇总还原引文。"),
      step("triage-retry","重新读取待核记录","读取失败时可重新读取本地记录。如果另一窗口刚保存了判断，请先核对最新状态。")
    ];
    if (scope === "terms") return [
      step("terms-tabs","选择词表的适用范围","项目专用名放在「当前项目」，各个项目都会用的缩写放在「个人通用」。新建审查会同时使用两份词表。"),
      step("terms-about","哪些提示会减少","AI 将结合命中的词条理解专业写法，仍会核对定义、数字、单位和上下文。术语旁的错误也可以报告。"),
      $("terms-cancel-edit").hidden
        ? step("terms-input","每行录入一个词条","可输入 IPRED、$THETA 这样的缩写或代码名，也可以粘贴多行。保留大小写和词内空格。重复项会跳过，每份词表最多 2,000 条。")
        : step("terms-input","每次编辑一个词条","确认大小写和词内空格，再点「应用修改」更新草稿。点「取消编辑」可保留原来的词条。"),
      step("terms-files","下载模板或导入已有词表","下载 CSV 或 Excel 模板，只需填写词条列。已有词表可直接导入，选定工作表、列和编码后预览。文件只用于词表，不会作为报告提交。"),
      step("terms-import","检查异常，再保存","导入预览会列出新增、重复和异常行。检查行号后合并到草稿，最后点「保存词表」。点取消可保留原表。"),
      step("terms-search","查找、编辑和移除","输入关键词查找，再点词条旁的「编辑」或「移除」。清空操作作用于当前整份词表，需先清除搜索，再单独确认。"),
      step("terms-reload","先保留未保存的修改","如果本机记录已变化，先把自己的修改复制出来，再点「重新读取」核对最新词表。"),
      ...($("terms-editor").hidden ? [] : [
        step($("terms-save").disabled ? "terms-status" : "terms-save","保存后何时生效",
          "「加入列表」只更新当前草稿。退出引导后点「保存词表」，也会一起保存输入框中的有效词条。保存只影响新建审查，历史清单保持原样。")
      ])
    ];
    if (scope === "trash") return [
      step("trash-scope","先看列表包括哪些项目","这里列出当前项目删除的记录、材料，以及所有已删除项目。要找已删除项目里的材料，请先恢复那个项目。"),
      step("trash-restore","核对后逐项恢复","退出引导再点「恢复」，会直接处理所选条目。恢复审查沿用原轮次。工作目录离线或文件变化时，先按提示核实。",false,"#trash-list .trash-restore"),
      step("trash-purge","只清理这一项","彻底删除要再次确认，之后无法在应用内恢复。原文件、工作目录里的修订副本和已有导出仍保留。",false,"#trash-list .trash-purge"),
      step("trash-purge-all","清空前核对全部范围","「彻底删除以上全部」包括列表里其他已删除项目及其记录。只想清理一项，请改用对应行的按钮。"),
      step("trash-status","确认恢复条件","记录和材料按项目查看。若工作目录暂时不可用，先接回原目录再读取。可恢复的条目会一直保留到主动清理。")
    ];
    if (scope === "diagnostics") return [
      step("diagnostics-filter","按异常或操作类型找日志","选「有异常的操作」看失败记录。也可筛选模型设置或审查任务，查看哪个环节需要处理。",true),
      step("diagnostics-step","用步骤定位故障","选中一次操作，核对步骤、状态和耗时。例如读取凭据失败与模型回复格式异常需要分别处理。",false,"#diagnostics-detail .diagnosis h3"),
      step("diagnostics-status","先看日志是否可用","这里会提示加载、筛选结果或记录受限情况。没有匹配项时，可更换筛选后再看。"),
      step("diagnostics-all","从本次切到全部记录","当前可能只显示跟随错误打开的一次操作。点「全部记录」返回本机日志列表。",true),
      step("diagnostics-copy","只复制当前这次诊断","退出引导后再复制。诊断排除密钥、文件名、路径、稿件和模型回复正文。对外分享前请再看一遍。"),
      step("diagnostics-refresh","重新读取本机记录","刷新只读取日志。需要重新验证模型或重试审查时，请返回对应的页面确认。")
    ];
    if (scope === "office") {
      const workbook = !$("office-sheet").hidden;
      return [
        step("office-file","核对文件和版本","这是本轮保存的只读快照。请确认文件名和版次，再对照证据。精确版式、修订和复杂图形请回原文件查看。"),
        step("office-sheet","先选工作表","切换到对应的工作表。公式取文件已保存的值，缺少缓存时请回原表核算。预览不会执行宏或重算。"),
        step("office-address","跳到指定位置",workbook ?
          "输入格址，例如 B2，再点「跳转」。可按行翻阅或切换前后一组列。" :
          "输入段号再点「跳转」。也可翻页查看表格。阅读页用于定位，分页可能和办公软件不同。"),
        step("office-target","回到原来的证据","翻到其他位置后，可点「回到证据」重新定位本轮引用。关闭预览会返回打开它的位置。"),
        step("office-retry","暂未读到预览","可重新读取本机快照。若仍失败，请按已保存的摘录和位置回原稿核实。")
      ];
    }
    if (scope === "comparison") return [
      step("comparison-status","看本组互查状态","每份报告先单独审查。AI 另行对照获准互查的主稿，查看实际调用和两侧依据。旧版按原记录回看。"),
      step("comparison-members","先核对参与的报告","展开成员清单，核实文件和版次。所选佐证供单份报告使用，组内互查只比较选定主稿。",true,"#comparison-members > summary"),
      step("comparison-filters","分开看冲突与待确认","切换「冲突」「一致」「待确认」，先判断对象和口径是否一致，再回看各份原文。",false,"#comparison-filters [data-list='pending']"),
      step("comparison-context","逐份核对上下文","底色标出这一份报告的引文。结合前后文、单位和时间判断各份报告是否可比。需要时再点「查看原文」。",false,"#comparison-list .quote-block .finding-quote"),
      step("comparison-round-diff","追踪整组变化","有匹配记录时可比较两轮互查。先核对成员和范围，再看严格档变化。",true),
      step("comparison-xlsx","导出本组清单","按互查的档位另存 Word 或 Excel。临时搜索只影响显示。可在「原文上下文」中逐份核对正式意见的引文。"),
      step("comparison-refresh","重新读取当前互查","先确认之前的互查状态，读取失败时可点这里重新读取。")
    ];
    if (scope === "rounds") return [
      step("round-diff-before","选择前轮","核对同一项目下的主稿名称和相对路径。整组互查还要确认参与主稿一致。"),
      step("round-diff-after","选择后轮","按提交顺序选择后轮。点击「查看变化」使用两轮已存的严格档清单，本机比较无需再次调用模型。"),
      step("round-diff-run","核对两轮意见的变化","这里比较清单和证据。前轮有、本轮没列出的意见，请再核对是否修正。若审查不完整，先看「本次未核实」。"),
      step("round-diff-versions","核对两轮的材料","展开查看稿件版本和关联材料，排除范围改变带来的差异。",true,"#round-diff-versions > summary"),
      step("round-diff-search","查找变化","按状态和关键词找问题。可查看前后轮次保存的证据，判断是问题改变还是引用位置变化。",true)
    ];
    if (scope === "recheck") return [
      step("recheck-file","先确认复审版本","复审使用同一轮的稿件和材料快照。若已经改稿，返回选稿页面重新选择修订版。"),
      step("recheck-model","选择本轮模型","可沿用原模型，也可添加或选用其他配置。请核对接收材料的服务与用量。"),
      step("btn-recheck-confirm","另存一轮复审","点「开始复审」先在本机清点，确认范围后才会发给模型并可能产生费用。原清单保留。")
    ];
    if (scope === "skills") return [
      step("skills-title","核对检查方法","先选一类检查，再读右侧的示例和判断条件。首页介绍可用方法，结果页按当时保存的技能记录说明。"),
      step("skill-scope","看看这一项会检查什么","先看适用条件。临床药理等专业技能可展开看核对要点、反例和参考版本。实际采用的依据请到对应意见的「判断依据」查看。"),
      step("skill-limit","了解判断条件和遗漏风险",sourceLimit),
      step("btn-skill-filter","只看相关意见","点这里回到本轮清单，查看本档相关意见。可再清空筛选。",true)
    ];
    return [];
  }

  const dialogs = {
    terms:"review-terms-dialog",
    settings:"settings-overlay", inspect:"inspect-dialog", triage:"triage-dialog",
    trash:"trash-dialog", diagnostics:"diagnostics-dialog", office:"office-dialog",
    comparison:"comparison-dialog", rounds:"round-diff-dialog", skills:"skills-overlay",
    recheck:"recheck-overlay", project:"new-project-dialog",
    suggest:"material-suggest-dialog", scope:"scope-dialog", coverage:"coverage-dialog"
  };

  function stepsFor(scope) {
    switch (scope) {
      case "home": case "pending": return homeSteps();
      case "settings": return settingsSteps();
      case "status": return statusSteps();
      case "history": return historySteps();
      case "results": return resultsSteps();
      case "evidence": return evidenceSteps();
      case "inspect": return inspectionSteps();
      default: return modalSteps(scope);
    }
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
  function visible(el) {
    if (!el?.isConnected || el.disabled || el.closest("[hidden]")) return false;
    // Closed native details can report a cached rectangle for their contents.
    // Only the first summary remains visible. Check enclosing details as well.
    for (let group = el.parentElement?.closest("details:not([open])"); group;
         group = group.parentElement?.closest("details:not([open])")) {
      if (!group.querySelector(":scope > summary")?.contains(el)) return false;
    }
    const rect = el.getBoundingClientRect();
    return !!(rect.width && rect.height && getComputedStyle(el).visibility !== "hidden");
  }
  const resolve = descriptor => Array.from(document.querySelectorAll(descriptor.selector)).find(visible);

  function context(trigger) {
    if (state.submitting || state.export.open || state.export.busy) return null;
    // A candidate can open inspection, or Settings can open Diagnostics.
    // Use the acting modal, not the first dialog in DOM order.
    const dialog = (trigger || document.activeElement)?.closest("dialog[open]") ||
      document.querySelector("dialog[open]");
    if (dialog) {
      const key = Object.keys(dialogs).find(k => dialogs[k] === dialog.id);
      if (!key || dialog.inert || (key === "settings" && settingsBusy)) return null;
      return key;
    }
    if (state.evidence.open) return "evidence";
    if (page() === "results" && (!state.resultHeader || $("results-panel").getAttribute("aria-busy") === "true")) return null;
    return page() === "home" && pendingFile ? "pending" : page();
  }

  // Resolve each step against the current DOM. A window resize can hide a sidebar,
  // a history update can replace a row, and a finished job can replace the whole page.
  function available(scope) {
    // The real citation button only exists while its read-only tab is shown.
    return stepsFor(scope).filter(item => item.target === "inspect-jump"
      ? visible(document.querySelector('#inspect-tabs [data-inspect-command="evidence"]')) : !!resolve(item));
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
      left:Math.max(Math.min(5,x1),Math.floor(x1)-6),
      right:Math.min(Math.max(screen.w-5,x2),Math.ceil(x2)+6),
      top:Math.max(Math.min(screen.bar+5,y1),Math.floor(y1)-6),
      bottom:Math.min(Math.max(screen.h-5,y2),Math.ceil(y2)+6)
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
    const s = tour.steps[index];
    if (tour.preview && !tour.preview.show(s.panel)) return end(false);
    const el = resolve(s);
    if (!el) return end(false);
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
    $("tour-text").replaceChildren(...s.text.split(/(「[^」]+」|\/(?:trace|evidence|why|scope)\b)/u).map(part => {
      if (!part.startsWith("「") && !part.startsWith("/")) return part;
      const label = document.createElement(part.startsWith("/") ? "code" : "strong");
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
      const panel = tour.target.closest("dialog,#evidence-panel,#sidebar,#workspace");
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
      (i >= 0 && (resolve(list[i]) !== tour.target || old.text !== list[i].text ||
        old.title !== list[i].title || old.direct !== list[i].direct));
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
    const scope = context(button);
    if (!scope) return;
    const steps = available(scope);
    if (!steps.length) return;
    // A native <dialog> is in the browser's top layer. Put the mask inside that
    // dialog for this tour without opening a second dialog or disturbing its form.
    const parent = dialogs[scope] ? $(dialogs[scope]) : document.body;
    const preview = scope === "inspect" ? ReviewInspection.beginTour() : null;
    if (scope === "inspect" && !preview) return;
    parent.appendChild(layer());
    tour = {scope,steps,automatic,preview,index:0,scroll:new Map(),inert:new Set(),restore:button || $("btn-tour"),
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
    }
    state.preview?.restore();
    if (!activated && accepted && visible(state.restore)) state.restore.focus({preventScroll:true});
    // Only the first-run home guide records a preference. Reading an existing
    // result, including a tour opened in a nested dialog, stays read-only.
    if (accepted && state.scope === "home") remember();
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
      if (["click","change","input"].includes(e.type)) {
        const target = tour.steps[tour.index].target;
        const follow = e.type !== "click" ? "" :
          ["inspect-open","btn-inspect-evidence","triage-inspect"].includes(target) ? "inspect" :
          ["coverage-results-open","coverage-status-open"].includes(target) ? "coverage" : "";
        end(true,true);
        // Follow only an explicit click on the real detail button. "Next"
        // never opens a record. Let the existing click handler check ownership.
        if (follow) setTimeout(() => {
          const button = $("btn-tour-"+follow), dialog = $(dialogs[follow]);
          if (!tour && dialog.open && visible(button) && dialog.contains(document.activeElement)) start(button);
        },0);
      }
      return;
    }
    cancelEvent(e);
  }

  function init() {
    for (const button of document.querySelectorAll("#btn-tour, .tour-link")) {
      button.addEventListener("click",e => start(e.currentTarget));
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
    for (const [key,id] of Object.entries(dialogs)) {
      $(id)?.addEventListener("close",() => {
        if (tour?.scope === key && !$(id).open) end(false);
      });
    }
  }
  return {init, target:() => tour?.target || null, visibility:() => visibilityId,
    ready:() => { readyForHelp = true; schedule(); }, leave, activity, foreground, transition};
})();
