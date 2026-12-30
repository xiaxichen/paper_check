# Papercheck 与 DeepSeek Harness 怎么分工

2026 年 12 月 29 日 · Papercheck 1026 · 提交 `c5a4877` · [复验记录与方法](验证记录.md)

**建议保留 Python 对整份报告的调度，把单条疑点的多轮查证交给独立运行的 DeepSeek Harness（DSH）。** 优先复用官方程序来管理智能体会话、调用模型和选择工具。项目维护自己的审查规则、证据权限、结果校验和少量接口代码。先在「人工核实清单」上试点，沿用已有的 [E07 专业复判计划](../预研1022/需求及工作包.json#L251)。

同一套 Python 代码驱动了本机 `0.4.0-alpha.1` 和 [官方候选版 `0.4.0-rc.1`](https://github.com/deepseek-ai/deepseek-harness/releases/tag/dsh-v0.4.0-rc.1)。两版均通过取证、比例复算、并发取消、已完成会话重开和引文过滤。**建议以 rc.1 作下一轮试点基线**，保留 alpha.1 作回退。PyPI 上的 0.3.0rc2 会将名单外的测试工具也展示给模型，未通过工具隔离检查。

Harness 与 Papercheck 使用真实代码，模型由本机脚本模拟。此次未改桌面程序、插件或上游工作树，审稿质量、费用和真实服务延迟仍需对照试验。

## 一条疑点怎样走完

假设报告第 1 页写「本月设备合格率为 18/24（80%）」，第 2 页写「本月设备合格率为 75%」。试点中，专家可以在待核意见旁点「补充查证」。Python 核对项目、任务、稿件版本和结果编号，首次只提供这条疑点、U1 原文和获准证据的临时编号。U2 原文按需提供。

~~~mermaid
sequenceDiagram
    participant W as 现有工作台
    participant P as Python 审查服务
    participant D as 独立 DSH 进程
    participant L as 本次选定的模型
    W->>P: 补充查证一条疑点
    P->>D: ACP · 创建会话，指定任务和工具
    D->>L: 提交问题及可用工具
    L-->>D: 请求对照段落
    D->>P: MCP · read_quote(U2)
    P-->>D: 返回已授权的第 2 页原文
    D->>L: 继续核对两处口径
    L-->>D: 请求复算
    D->>P: MCP · recheck_ratio(U1)
    P-->>D: AI04 复算得 75%
    D->>L: 提交复算结果
    L-->>D: 返回结构化候选及引文
    D-->>P: 交付候选，关闭会话
    P-->>W: 校验原文和位置，独立展示查证依据
~~~

图中是预期的正常过程。离线试验按预定顺序调用工具，额外加入越范围取证和虚构引文，二者均由 Python 拦下。真实模型选择工具和识别反例的表现待测。试验以现有语义批次的校验函数为接点，图中的工作台按钮和独立建议记录是下一步产品设计。

- **ACP（Agent Client Protocol）让 Python 管会话。** 由桌面私有服务启动 `dsh --profile acp`，经标准输入输出创建会话、挂接获准工具、接收进度、取消和关闭。首期每个审查任务使用单独进程、独立工作目录和 `DSH_HOME`。同一任务内的会话共用进程级审查说明，各自挂载工具。[官方 ACP 接口](https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.4.0-rc.1/packages/acp/acp/README.md#standard-acp-v1-surface)
- **MCP（Model Context Protocol）让 Harness 调 Python。** 试验使用带独立临时凭据的本机回环服务。工具只接受本次分配的短编号，Python 保存编号到原文的映射。初期只开放取证和指定规则复算。Python 按会话裁剪工具清单，再逐次校验工具参数和授权范围。既有桌面令牌、整份文件路径和通用任务写接口都留在 Python 内。[官方 MCP 接入](https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.4.0-rc.1/packages/mcp/mcp-client/README.md#use-this-package)

## 现在已经有什么

| 位置 | 现状 | 建议保留的职责 |
|---|---|---|
| [多稿队列](../../../papercheck/server/material_batches.py#L378)、[主调度](../../../papercheck/server/orchestrator.py#L549) | 多报告排队，每稿按[九个本地方向](../../../papercheck/server/ai/pipeline.py#L31)执行，附带 [17 个子检查](../../../papercheck/server/ai/review_skills.py#L65)。开启模型后追加语义或图文复核 | Python 管任务归属、必查项、覆盖率、模型绑定、暂停、正式清单和导出 |
| [章节调度](../../../papercheck/server/ai/chapters.py#L72)、[语义检查](../../../papercheck/server/ai/semantic.py#L944) | 默认并发 3 组，按额度最多补试两次，按版本和输入复用回执。常规文字批次由 Python 组织 system 和 user 两条消息，工具列表为空，模型返回候选 | 保留现有直连模式和[出站校验](../../../papercheck/server/adapters.py#L412)。针对需要多轮取证的任务增加独立入口 |
| [PDF 复核](../../../papercheck/server/ai/pdf_review.py#L222)、[本机核证](../../../papercheck/server/ai/semantic.py#L981) | 读图另有请求预留、逐页覆盖和不可读记录。候选需核验逐字引文、列号、数值与材料归属 | Python 继续渲染、读图、按页计量和验收。统计复算等已有能力可封装为只读工具 |
| [现有插件 0.2.1](../../../plugins/dsh-plugin-papercheck/README.md) | DSH Web / Desktop 可打开独立工作台。对话工具默认本地规则，显式 `mode=dsh-agent` 可经临时中继把单批文字交给通用或专业子代理 | 保留侧栏、对话发起和进度查询。两个入口共享一套 Python 业务规则。每次复核只由一个 Harness 管理模型循环 |

**现有插件可复用，但它的审查格式已经落后于 1026。** [委派代码](../../../plugins/dsh-plugin-papercheck/src/kernel/delegation.ts#L160)只取 user 材料，子代理另用固定提示词。Python 的[动态专业指令](../../../papercheck/server/ai/semantic.py#L79)未随批次传入。插件[校验器](../../../plugins/dsh-plugin-papercheck/src/tools/evidence.ts#L11)支持 8 类、4 处对照、U 编号。Python [现行规则](../../../papercheck/server/ai/semantic.py#L24)有 16 类、20 处对照、表格列号和授权佐证。5 组针对性用例中 4 组出现差异。旧中继还会把多种异常归为 HTTP 422，Python 可能据此停止派发后续批次。

当前 Mac 和 Windows 桌面服务使用[专属会话](../../../papercheck/server/app.py#L149)。直接把插件指向桌面端口还缺少会话授权。由 Python 主动启动 DSH 可以延续桌面隔离。旧插件中的子代理路径已拥有自己的 DSH 宿主，保留时应避免再从该批次启动第二个 DSH。

## 第一版接在哪里

| 改动位置 | 最小改动 |
|---|---|
| 工作台与 [`triage.py`](../../../papercheck/server/triage.py#L146) | 为单条待核意见新增「补充查证」操作。独立记录复判状态、证据编号、结论和用量。完成后核对候选版本，保留专家的原有处置 |
| Python 的 ACP 客户端 | 单独管理 DSH 进程、会话、任务截止时间、取消和事件映射。首轮用一个审查角色。给工具的输入限于本次授权编号，输出限于对应证据或计算结果 |
| Python 的只读工具 | 用现有证据索引提供正文和对照摘录，复用 AI04（旧版 `ai04_numeric.py#L685`） 做数值复算。实际复核按表头、表注、分母和上下文确定可复算范围。用短编号定位原文，拒绝模型指定项目或文件路径 |
| 模型连接 | 沿用工作台已验证的模型选择和授权流程，新增独立的工具调用模式。建议给 DSH 一次性本机凭据，由 Python 在转发前校验最终目标、模型、工具和额度，真实密钥留在原凭据服务。现有 [`LocalModelGateway.complete`](../../../papercheck/server/adapters.py#L278) 继续只承接原有文字直连 |

若试点证明多轮查证有价值，再把 [`_check_batch`](../../../papercheck/server/ai/semantic.py#L944) 中的「取得候选」与「验收候选」拆开。前者按任务选择直连模型或 DSH，后者继续使用同一份 Python 逻辑。试验代码通过网关注入验证此处，正式接入还应让任务明确记录额外工具权限和实际模型调用数。

## 怎样跟着上游升级

1. **项目外保留官方原版。** 研发优先用精确版本的 `@deepseek-ai/dsh`，同发行版的 CLI、运行时和宿主服务一起升级。源码调试时从官方标签创建干净的独立工作树。当前本机上游的 `pnpm-workspace.yaml` 与 `pnpm-lock.yaml` 留有旧试验的本地 xlsx 路径覆盖，这次用独立 npm 目录验证了新版本。
2. **把变化集中在几个文件。** 在 Papercheck 保存 ACP 客户端、专用 profile 补丁、MCP 工具和版本化的审查输入输出定义。从 Python 的同一份定义生成校验格式和动态审查说明，TypeScript 只做传输与预检。将 DSH 版本、补丁摘要、工具版本、模型路由、检查规则和证据指纹写入尝试记录，防止跨版本误用旧回执。
3. **按候选版复验。** 用相同合成稿在旧版和新版各跑一次[离线检查](verify_acp.py)，核对实际可见工具、回执、请求次数、并发取消、会话重启、无效引文和日志。另跑插件加载与对话委派测试，再用获准小样实测费用。上游[仍处于开发预览](https://github.com/deepseek-ai/deepseek-harness#developer-preview)。新能力按需开启，新增配置行默认停用。当前插件的 [peerDependencies](../../../plugins/dsh-plugin-papercheck/package.json#L56) 精确锁在 alpha.1，发布新版前应同步校准并锁定依赖。
4. **新任务切换，在途任务沿用原版本。** 每个运行时版本独立存放，保留上一套可运行组合。升级失败时切回上一套，或关闭补充查证。原始清单和专家处置继续可用。已发出且结果未知的请求先核对记录，避免重复计费。本次已用 rc.1 重新打开 alpha.1 完成的合成会话并再次取证。在途切换和更老版本历史另做迁移验证。

### 三个需要在试点前处理的问题

| 问题 | 具体处理 |
|---|---|
| 一次批次会触发多次推理 | 离线故障用例中 Python 记 1 次，DSH 主会话实际发了 4 次请求。为每次复判设实际模型请求数、输出、工具调用数和总时长上限。由模型出口逐次预留并记账，含重试和压缩。初期停用 DSH 自动重试，由 Python 统一安排补试。显示实际模型服务和用量。当前 Python 用 Chat Completions，本次 DSH 官方适配器走 [Messages](https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.4.0-rc.1/packages/llm/llm-deepseek/README.md)，需单独验证路由和鉴权 |
| 临床稿的权限与留存 | 每次从空白配置启动，停用通用文件、终端、外查、工作区指令、子代理、遥测、插件清单及[官方模型的会话日志上传](https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.4.0-rc.1/packages/session/session-log-deepseek/README.md#configuration)。工具服务逐次验范围。关闭会话后本机仍有明文证据，按数据政策清理临时目录及异常退出残留。工作台只收必要进度、结论和证据编号 |
| 运行和验收责任 | [ACP 的结束状态](https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.4.0-rc.1/packages/acp/acp/src/codec.ts)可能由多种原因产生。Python 同时核验任务版本、尝试号、授权证据、回复结构和引文。取消时先撤销工具权限，取消并关闭会话，丢弃迟到结果。断线或超时保留「未完成」和已核实的进度 |

## 第一轮怎样判断值不值得推广

- **入口**　以 [`triage.evidence_row`](../../../papercheck/server/triage.py#L183) 读取一条已封存的待核意见。由 Python 检查四项任务标识和候选编号。补查建议单独保存，标明支持证据、反例、还缺的材料和模型用量。采纳、忽略、误判仍由专家操作。
- **对照**　同一批脱敏疑点、同一模型、相同获准证据及预算上限，对比一次直接复核和 DSH 按需取证。覆盖跨段口径、重复表格数值、已解释差异和证据不足四类。给专家打乱顺序评阅，记录每百条新增有效判断、误报、查证用时、实际请求数、Token、费用及 P95 延迟。
- **放量条件**　越权读取、错误归属、虚构引文入选、重复提交和改动原清单均为零。只有专家认可的增益足以覆盖时间与费用，才扩大到个别语义批次。常规规则、图文流程、其他兼容模型和离线模式保持现状。
