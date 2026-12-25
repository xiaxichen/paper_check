# 文档科学性和严谨性的自查系统

**产品 V1 研发交接**　[从会话分发清单开始](docs/v1/会话分发清单.md)　[研发计划](docs/v1/README.md)　[需求基线](docs/v1/需求基线.md)　[独立验收方案](docs/v1/独立验收方案.md)

当前交接按计划修订 V1.1 和契约 0.2 执行。下文为前期调研与历史样稿试验，首版范围见上方文档。

**同类系统、开源选型与中文样稿试验**　|　2026 年 12 月 24 日

[打开交互示例](output/审查示例.html)　·　[试验方法与逐项结果](output/verification/试验记录.md)　·　[含错稿 A](output/pdf/园区照明跟踪报告-A.pdf)　·　[修订稿 B](output/pdf/园区照明跟踪报告-B.pdf)　·　[候选系统评分表](outputs/01a2a6a5-f9b8-7003-b960-976a4a2843d9/试测评分表.xlsx)

## 一、选型建议

**建议按“自有服务器运行、问题能回到证据、作者逐条复核”立项。** 先用一批中文报告对比现成审校服务和自建方案。自研优先投入三个地方，分别是关联散落在不同章节的事实、将图题与图内信息及正文配对、让作者一键查看冲突两端。账号、分组、文件版本和通用解析优先复用。

| 决策条件 | 优先试哪条路 | 决定是否采用的验证 |
|---|---|---|
| 已有服务器，想尽快用上中文校对 | 蜜度校对通的客户服务器部署版 | 用自己的机器断网跑样稿，观察第 9 项的回升和第 12 项的因果问题。核对本地版与在线版功能差异 |
| 专业报告图表多，希望直接采购审校能力 | QKCLAW 本地算力版，同时对照 WPS 黑马 | 让厂商演示通用项目报告，确认可安装到现有服务器、模型本地运行、可导出两处原文坐标。QKCLAW 的常规配置仍会调用托管模型 |
| 需自主掌控数据流、检查规则与版本复审 | 自建审查服务，接入本地解析、规则和视觉语言模型 | 先验证图表识别、结论核对、复核耗时与权限，再决定算力投入。对外采购的模块也走相同测试 |

在本次核对的公开资料中，尚未找到一套有充分证据同时覆盖中文长报告、图形趋势、推理核查、项目级权限和自有服务器离线运行的成熟开源整包。下文区分**本次实测、源码核查、厂商说明和设计建议**。商业版交付范围、授权费及真实报告的处理速度仍待同条件测试。

### 最能拉开差距的一条检查

> **请复核第 3 页的“逐月下降”。** 图 1 的 3 月至 4 月线段向上，约从 9,600 回升至 10,200 kWh。建议改为“总体下降，3 月至 4 月出现回升”。读图值为估计数，确切值以原表为准。

图题写错“水量”时，识别图中文字和单位就能提供线索。上面这条还需要理解折线形状。首轮演示要分别计分。另一个有区分度的场景是总量下降、某一分组上升，结论却写“各组均下降”。原文、反例、页码和计算过程都应出现在同一条提示里。

## 二、一次中文小样试验

使用两份自制的三页照明改造报告，包含两张表和一幅嵌入位图。A 稿预设 12 项问题，B 稿修正这 12 项。两个输入都保留了登记 120 台、剔除 12 台、有效 108 台的合理口径差异。两个 AI 会话互相独立，各自只阅读一份报告的页面图像，事前均未获得答案或问题数量。

| 实际运行方式 | A 稿检出 | B 稿问题提示 | 怎样解读 |
|---|---:|---:|---|
| [paper-fact-check 1.0.1](https://github.com/Biajin-PKU/paper-fact-check/tree/5a92fbefd502105e40ebab27adc01ba8247f6f9d) 本地命令行，PDF 输入、离线规则 | 0 / 12 | 0 | 工具提示 PDF 表格结构受限。脚本提取的正文中能读到错误数字。仅测命令行，未启用配套的模型审阅 |
| 当前 Codex 两个独立会话，逐页看图，各跑一次 | 12 / 12 | 0 | 每项都给出位置或计算依据。这个结果来自合成短稿和当前会话，拟部署的本地模型还需另测 |

**写法会改变规则命中。** 把同一处比例错误单独写成“合格率为 80%（18/24）”，脚本返回 0 项。换成“合格率为 18/24 (80%)”，脚本报出应为 75%。因此自研时应先识别分子、分母和数值含义，再进行复算。[原始试验输出](output/verification/controls.json)

受测方法的输入和能力范围不同。短稿结果用于决定下一轮怎么测。ICLR 2026 的 [PRISMM-Bench](https://proceedings.iclr.cc/paper_files/paper/2026/hash/d6c01b025cad37d5c8bab4ba18846c02-Abstract-Conference.html) 从 353 篇论文整理了 384 个真实跨模态矛盾，21 个模型在该基准的识别、修正和配对任务上表现仍有较大提升空间。这也解释了为什么产品要保留证据和人工复核。

## 三、同类商业产品

下表依据厂商页面。不同版本的部署方式和功能需要写进试用范围，比较时优先看拟采购的具体版本。

| 系统 | 与需求最接近的功能 | 数据处理与管理 | 试用时重点追问 |
|---|---|---|---|
| [QKCLAW 整期校对](https://qkclaw.com/issue-proof/) | 中文错字、百分比和分项复算、摘要数字、图例及坐标轴与正文核对、PDF 高亮。识图问题标为疑似 | [定制版说明](https://qkclaw.com/custom-edition/)列出多刊独立配置与建单。常规配置本地存稿、调用厂商托管模型，选配本地算力一体机后权重在内网运行 | 现有服务器安装方式、通用报告模板、离线收发稿、引文外查、项目权限和接口 |
| [蜜度校对通](https://www.midu.com/jdt/) | 中文错漏字、术语、人名、跨章节数据扫描和勘误报告。[文修能力说明](https://www.midu.com/capability)也涉及学科逻辑和因果判断 | [部署方案](https://www.midu.com/news/details/161)明确支持客户指定服务器部署模型与服务，另有内网设备 | 验证实际交付版能否读取折线走势、给出两端证据，是否支持项目组独立词表 |
| [WPS 黑马可研报告方案](https://365.wps.cn/content/a611983409e1457696f87437f45498b7.html) | 文字、术语、单位、表文数字、投资估算、版本比对、审校导出，适合已有 WPS 流程的团队 | 方案列出私有云、单机版和分级管理。该页 FAQ 明确图表检查覆盖图题、注释及内嵌文字，暂未解析图形本身 | 让对应版本单独演示只在曲线中出现的反例。若能提供新版识图模块，单列报价与测试 |
| [DeskReady](https://deskready.eu/) | 展示图注与图内标签不同、声称全部领先却有一项落后等真实可理解的对照案例。修订后区分已解决、遗留、新增和忽略 | 官网公开流程在欧盟处理 PDF，同项目可复查新版本 | 借鉴证据展示与版本交互。自有服务器交付和中文质量待确认 |
| [科研哨兵](https://rigorsentry.cn/features/chart) | 将一张图或单页 PDF 与 Excel、CSV 配对，核对图形与原始数值，另列无法判断的项 | [机构采购页](https://rigorsentry.cn/pricing)列出检测、报告和清理均在机构内网完成的方案 | 适合能提供数据底表的项目。自动从长报告提取图、匹配底表及项目隔离需另验 |

## 四、开源方案与实际缺口

| 项目 | 许可标识 | 推荐用途 | 接入前检查 |
|---|---|---|---|
| [sciwrite-lint](https://github.com/authentic-research-partners/sciwrite-lint) | [MIT，项目标为 Alpha](https://raw.githubusercontent.com/authentic-research-partners/sciwrite-lint/main/pyproject.toml) | 检查清单最贴近，涵盖摘要与结果、跨章节数字、因果措辞、图注与图像、坐标及图表 | 中文章节映射、PDF 图片提取、视觉阶段与引文外联详见下方源码核查 |
| [Loupe](https://github.com/AIScientists-Dev/loupe) | Apache-2.0 | PDF 框选、逐条确认、忽略、追问。支持自托管解析和本地模型接口 | README 的本地视觉说明与路线图有差异。断网测高亮定位，记录视觉服务失效时跳过了哪些项 |
| [paper-fact-check](https://github.com/Biajin-PKU/paper-fact-check) | MIT | 可离线运行的数字规则、可机器读取的结果，支持 Word、PDF、Markdown 等 | 本次样稿漏检明显。建议作为规则参考。默认引文查询会访问外部服务 |
| [DocQuality](https://github.com/jitOffice/DocQuality) | GPL-3.0 | 中文 Word 审查、规则管理、审查进度和导出 | 文档描述了本地存储，同时注明 DOCX 解析、预览依赖 JitWord 在线服务。封闭网络需先替换或本地化该环节 |
| [PaddleOCR](https://github.com/PaddlePaddle/PaddleOCR) / [Docling](https://github.com/docling-project/docling) | Apache-2.0 / MIT | 前者优先测试中文页面、表格和图题定位，后者作为 DOCX 等多格式候选 | 保留原始页码、段落框、单元格和图像坐标。模型权重分开核查许可。使用 [PP-StructureV3](https://www.paddleocr.ai/latest/version3.x/pipeline_usage/PP-StructureV3.html) 时显式开启图表解析并预置模型 |
| [pycorrector](https://github.com/shibing624/pycorrector) / [Qwen3-VL-8B-Instruct](https://huggingface.co/Qwen/Qwen3-VL-8B-Instruct) | 两个链接对应项目或模型均标 Apache-2.0 | 前者提出中文笔误候选，后者作为本地看图与语义复核的起测模型 | 先用项目术语白名单降低误报。小字号、双轴、整页多图和长报告单独测，推理显存按实际输入评估 |
| [Nextcloud](https://nextcloud.com/faq/) + [Group folders](https://github.com/nextcloud/groupfolders) | AGPL 系列 | 可复用[用户和组](https://docs.nextcloud.com/server/stable/admin_manual/configuration_user/user_configuration.html)、项目目录、文件权限和版本历史 | 新成员可能看到旧版和回收站，同一人多组授权冲突时允许优先。按项目复核历史可见范围 |
| [RAGFlow](https://github.com/infiniflow/ragflow) | Apache-2.0 | 以后增加跨报告、历史标准和附件检索时再评估，可用[本地模型](https://ragflow.io/docs/deploy_local_llm) | [共享权限表](https://ragflow.io/docs/guides/team/resource_sharing/resource_sharing_and_permissions)列出成员可删文件，作者退组后保留部分自建文档权限。服务端另做项目授权 |

许可标识按链接对应的公开版本记录。准备分发、改造或提供网络服务时，还应按锁定版本复核代码、模型、依赖和插件各自的条款。

### 为什么建议先读 sciwrite-lint 的代码再接入

源码核查版本为 [6537ede](https://github.com/authentic-research-partners/sciwrite-lint/tree/6537edeef1a42fe13249ac299629f388ae798405)。以下来自静态阅读，尚未运行它的 GPU 流程。

1. [直接检查 PDF 的入口](https://github.com/authentic-research-partners/sciwrite-lint/blob/6537edeef1a42fe13249ac299629f388ae798405/sciwrite_lint/cli/check.py)走正文解析、文字和模型检查。[完整项目流程](https://github.com/authentic-research-partners/sciwrite-lint/blob/6537edeef1a42fe13249ac299629f388ae798405/sciwrite_lint/pipeline/orchestration.py)另有视觉阶段，试用时需核对实际处理的图数。
2. [PDF 图片提取器](https://github.com/authentic-research-partners/sciwrite-lint/blob/6537edeef1a42fe13249ac299629f388ae798405/sciwrite_lint/vision/image_extraction.py)提取内嵌位图，纯矢量曲线容易遗漏，图片的题注字段初始为空。需增加整页渲染、按版面裁图、连接相邻题注和正文引用。
3. [跨章节专用规则](https://github.com/authentic-research-partners/sciwrite-lint/blob/6537edeef1a42fe13249ac299629f388ae798405/sciwrite_lint/checks/cross_section_consistency.py)使用英文标题关键词，每侧截取前 3,000 个字符。中文“摘要、主要发现、结果分析、结论与建议”需要映射，还要检查章节后半段覆盖率。
4. [GROBID 客户端](https://github.com/authentic-research-partners/sciwrite-lint/blob/6537edeef1a42fe13249ac299629f388ae798405/sciwrite_lint/pdf/grobid.py)传入 `consolidateCitations=1`。[GROBID 默认补全服务](https://grobid.readthedocs.io/en/latest/Consolidation/)为 Crossref，可能产生引文元数据外联。内网部署建议关闭补全、外部检索和全文下载，预置模型后再做断网验收。

## 五、建议的自建首版

**先覆盖中文 PDF 和 DOCX，围绕单份报告的内部一致性做完整复核。** Word 原件保留段落和表格结构，另存固定版式预览用于页码定位。对扫描件记录识别质量。等团队可提供外部标准或 Excel 底表时，再扩展到来源核查。文内自洽的错误数值仍可能需要原始数据才能发现。

| 阶段 | 建议实现 | 作者看到的结果 |
|---|---|---|
| 账号与项目 | 有现成身份系统时沿用单点登录。缺少文档库时用 Nextcloud 管用户组与文件。项目内设负责人、编辑、复核人和只读成员。审查服务独立记录角色、任务、版本、处理意见和操作时间 | 按项目上传、查看文档历史、分派复核任务和查看状态 |
| 解析与定位 | PDF 文字层优先，缺失处 OCR。保留页图、标题层级、图题、表格结构和框坐标。整页渲染覆盖矢量图 | 显示已解析页、图表数、低置信度区域与跳过原因 |
| 快速检查 | 重复符号、错别字、专业词表、单位、图表编号和交叉引用用规则处理。合计、比率和变化率按确定的基数复算 | 上传后分批出现问题，长任务可取消、重试，已完成结果可查看 |
| 跨章节比对 | 给事实保留对象、指标、时间、分组、单位、分母、限定词和来源。先对齐统计口径，再比较数值或互斥陈述。为“所有、逐月、唯一、显著”等词主动查找反例 | “登记 120 台，有效 108 台”允许并存。相同口径的有效样本 118 与 108 则并列提示 |
| 图文与结论 | 给本地视觉模型同时提供图像裁片、图题、引用段落和相关表格。图形读数标注估计性质。证据不足时提示补证，证据冲突时指明两端 | 每条给出原话、反例、定位和建议。低清图标记待人工读图 |
| 修订复查 | 文档版本固定关联检查结果。对修改的页、关联图表和受影响的结论重新核查，保留原意见。按算法和模型版本区分缓存 | 新增、遗留、已解决、已忽略，支持导出复核记录 |

### 自有服务器如何验收

- **网络与数据流**　先把解析、OCR、模型、字体、存储和日志都放入内网。封闭公网出口后冷启动，完整执行上传、解析、审查、复核、导出和删除。审阅 DNS 与出站日志，覆盖版本检查、遥测、远程支持、引文补全、模型拉取和临时链接。vLLM 可依[官方说明](https://docs.vllm.ai/en/latest/usage/usage_stats/)设置 `VLLM_NO_USAGE_STATS=1`。
- **权限**　以两个项目、不同角色及一次退组操作检查列表、原件直链、旧版、页图、缓存、搜索和导出。每次读取都重新验证项目、文档、版本授权，审查任务继承提交者范围。参考 [OWASP 授权指南](https://cheatsheetseries.owasp.org/cheatsheets/Authorization_Cheat_Sheet.html)。
- **文件和模型**　用隔离进程处理上传件，验证格式和大小，限制资源及临时文件寿命。把文内文字和图片作为待查材料，禁止其触发外部操作。只允许模型返回经过校验的结构化结果。参考 [OWASP 文件上传指南](https://cheatsheetseries.owasp.org/cheatsheets/File_Upload_Cheat_Sheet.html)与[多模态提示注入说明](https://genai.owasp.org/llmrisk/llm01-prompt-injection/)。
- **留存与恢复**　传输、存储与备份加密，日志默认只记任务和状态。项目删除时跟踪原件、页图、文本、索引、结果和缓存的清理，按保留期处理备份并做一次恢复演练。
- **交互速度**　文字规则和视觉审查分队列。按项目、文档版本、页面内容和模型版本缓存。用代表性的短稿、长稿、扫描件，分别测单人和多人并发的排队、首条提示、全稿完成、跳页响应及峰值显存。样本充足时记录中位数和第 95 百分位。根据实测选择服务器配置。

## 六、选型时怎样用这套材料

1. 先将 A 与 B 作为两个独立任务录入，保持相同配置，暂时隐藏答案。记录原始结果后用评分表逐项核对。再把 B 作为 A 的新版本提交，检查系统是否正确关闭已修正的问题。
2. 在同样内容下补测 Office 导出的矢量图、扫描件、跨页表格、双轴图、舍入差和不同统计口径。给厂商的演示材料只含虚构或经授权脱敏的报告。
3. 进入下一轮时，建议准备约 20 份本单位脱敏历史报告，由两人独立标注并合并分歧。重点检查明细推翻结论、图表趋势和跨章矛盾，每类单独统计命中和误报。同时记录每份报告复核净用时。将一部分样本保留到版本冻结后再测试。
4. 将断网运行、权限隔离和数据清理单列为交付条件。报价拆分为软件授权、模型与推理、服务器、并发、离线升级、接口或二次开发、年度维护。比较相同负载下的三年总成本。

**推荐的下一项投入**　先打通一份真实长报告从上传到双处定位和复核导出的过程，再决定采购哪一块。若商业版通过内网验收且可导出证据，接入它的校对接口有机会节省开发。若图形、跨节或结论核查覆盖不足，就将这些部分留在自有审查服务内。
