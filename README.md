# Papercheck · 文档自查

Papercheck 是一款用大语言模型审查中文科研报告和技术报告的桌面工具。作者导入 PDF 或 Word 主稿，按需附上 Excel、PDF 或 Word 佐证。模型核对正文、图表、附件与结论，生成带原文位置和判断依据的问题清单。审稿人可以回看证据、连续追问、登记人工判断，或导出 Word 和 Excel。

**模型负责审稿，本机负责提供和核验原文证据。** 模型判断哪些地方有问题、如何定级、在哪个档位显示，以及哪些意见应保留、合并或撤回。本机程序负责解析文档、管理送审范围、提供查阅与计算工具、核验引文位置和保存结果。模型漏答时，系统针对缺项补查。整轮未取得有效模型判断时，任务标记为失败。

例如，在[完成率复算测试](tests/test_3033_ai_engine.py)中，报告写着完成率为 90%。模型请求调取「完成访视共 7 人」和「可供评价共 8 人」两处原文，再请求本机计算百分比。本机返回 `7 ÷ 8 × 100 = 87.5%`，模型据此提出差异。审稿人从这条意见可以查到原文、分子、分母和算式。

[代码与版本](#代码与版本) · [目录结构](#目录结构) · [审查流程](#审查流程) · [模块索引](#模块索引) · [本地运行](#本地运行) · [本地测试](#本地测试) · [数据存储](#数据存储)

## 代码与版本

仓库根目录直接运行 **Papercheck 3035**。构建号见 [Info.plist](scripts/macos/Info.plist)，本机服务版本为 [`1.0.0-rc.31`](papercheck/server/__init__.py)，配套 [DSH 插件](plugins/dsh-plugin-papercheck/README.md)为 `0.4.0`。开发版本以 Git 提交为准。发布时逐份核验构建输入，应用的 build.json 记录 Git 提交号。当前优先交付 Apple 芯片 Mac（arm64），Intel 和 Windows 按明确需求单独打包。

从[启动脚本](启动文档自查.command)或 macOS 工作区窗口进入同一套工作台。[使用手册](papercheck/README.md)介绍选稿、送审和查证，[安装与验收说明](docs/v1/3035临床审稿与查证.md)介绍 arm64 安装包及验证方法。

## 目录结构

开发时可以从 [Orchestrator](papercheck/server/orchestrator.py) 跟进任务调度，从 [FullReview](papercheck/server/ai/full_review.py) 跟进模型审稿。

```text
paper_check/
├── papercheck/
│   ├── frontend/                     工作台页面、送审确认、进度、清单与查证对话
│   ├── server/                       Python 本机服务、解析、授权、任务和存储
│   │   └── ai/                       模型审稿、分批计划、回执校验和查阅工具
│   └── requirements.txt              PyMuPDF、NumPy、python-docx、openpyxl
├── scripts/
│   ├── macos/                        Swift、AppKit 和 WebKit 桌面窗口
│   ├── ocr/                          macOS Vision 文字识别助手
│   ├── release/                      macOS 打包与校验，试用版入口为 coverage_trial.py
│   └── coverage_demo.py              合成材料演练用的本机模拟服务
├── plugins/
│   └── dsh-plugin-papercheck/        DeepSeek Harness 工作台入口与审稿工具
├── skills/
│   └── papercheck-integrity-review/  可独立使用的单稿审查指引
├── desktop/windows/                  Windows 桌面适配代码
├── tests/                            模型协议、审查、查证、导出及界面回归
│   └── fixtures/                     合成报告、修订稿和固定响应
├── docs/v1/                          技术说明、需求和历史交付记录
└── 启动文档自查.command              从当前源码启动浏览器工作台
```

## 审查流程

遇到临床药理报告，模型可选择临床通用、PPK、PBPK 和暴露与效应方法，按需调阅专业资料及比较条件。详见[审查方法和适用范围](docs/v1/3035临床药理审查依据.md)。查证记录区分用户提交的材料、模型请求查阅的内容、已完成的计算，以及随请求交回模型的结果。

浏览器和桌面窗口共用原生 HTML、CSS 和 JavaScript 工作台。[`frontend/app.js`](papercheck/frontend/app.js) 管理页面状态，[`frontend/api.js`](papercheck/frontend/api.js) 通过同源 HTTP 请求访问 [`server/app.py`](papercheck/server/app.py)。Python 服务使用 `ThreadingHTTPServer` 在本机提供静态页面和 API。

| 阶段 | 关键入口 | 处理过程 |
| --- | --- | --- |
| 1. 导入 | `POST /api/reviews/upload` 或 `POST /api/materials/preview` → `POST /api/reviews/materials` | 单稿直接上传。多份文件、文件夹或 ZIP 先预检，再确认每份主稿对应的佐证。每份主稿创建独立任务和只读快照。 |
| 2. 确认范围 | `POST /api/reviews/scope` → `POST /api/reviews/authorize` | 本机清点可读内容、排除项和读取缺口。用户确认服务、模型、主稿、附件、隐藏内容及页图范围，后端将授权绑定到本轮快照。 |
| 3. 解析与定位 | `POST /api/reviews/start` → `Orchestrator` → `ReviewPipeline` | 解析正文、图表及附件，在向模型提交正文前保存原文编号和位置。PDF 保留页码和坐标，Word 保留章节、段落和表格位置，Excel 保留工作表与格址。 |
| 4. 模型审稿 | `Orchestrator._execute_model()` → `FullReview.run()` | 图文模式先让模型转录选定页图。模型分批核对主稿、佐证及两者关系，按需调取上下文和请求复算，再做综合复核。 |
| 5. 核验与补查 | [`ai/receipt_contract.py`](papercheck/server/ai/receipt_contract.py)、[`ai/semantic.py`](papercheck/server/ai/semantic.py) | 逐项核对模型答复是否包含有效判断，引文能否匹配本轮原文。遗漏的判断或定位有误的引文交给模型补查。覆盖明细分别列出读取缺口、待补查和待人工项。 |
| 6. 保存与查证 | [`ai/review_decisions.py`](papercheck/server/ai/review_decisions.py)、[`ai/ai07_review.py`](papercheck/server/ai/ai07_review.py)、[`results.py`](papercheck/server/results.py) | 执行模型明确给出的保留、合并或撤回决定，核对证据位置后保存。宽松、标准和严格三档读取同一份结果。 |
| 7. 展示上下文 | [`evidence_anchor.py`](papercheck/server/evidence_anchor.py)、[`finding_context.py`](papercheck/server/finding_context.py)、[`context_view.py`](papercheck/server/context_view.py) | 按稿件版本、原文编号和逐字引文核对落点。界面显示相邻段落、表头和同行信息。查看已存上下文在本机完成。 |

任务状态依次为 `queued` → `indexing` → `reviewing` → `aggregating` → `completed`。部分完成时返回 `partial`，清单保留未核实范围。任务暂停或中断后进入 `interrupted`，恢复时核对快照和模型配置，复用本轮有效回执。执行失败时进入 `failed`。

## 模块索引

- 主稿和佐证共用 [Word 可见范围](papercheck/server/word_scope.py)、[嵌套表格](papercheck/server/word_tables.py)及[原生公式与文本框](papercheck/server/word_inline.py)。新任务分别登记 [Word 图中文字](papercheck/server/word_images.py)和 [PDF 佐证扫描页](papercheck/server/material_ocr.py)的范围。
- [跨批查阅](papercheck/server/ai/review_guide.py)保留模型选中的原文，按[原文索引查找](papercheck/server/ai/review_lookup.py)。[计算器](papercheck/server/ai/verified_math.py)使用经核对的数字，处理临界舍入后返回算式与结果。
- [临床方法](papercheck/server/ai/clinical_review.py)与[依据索引](papercheck/server/ai/guidance.py)按模型实际选用和明确引用分别记录。打开历史意见时使用原轮资料。

下表的 Python 路径相对于 `papercheck/server/`。前端文件位于 `papercheck/frontend/`。

| 功能 | 核心模块 | 职责 |
| --- | --- | --- |
| 材料与版本 | [`materials.py`](papercheck/server/materials.py)、[`legacy_word.py`](papercheck/server/legacy_word.py)、[`material_batches.py`](papercheck/server/material_batches.py)、[`snapshot.py`](papercheck/server/snapshot.py) | 预检文件和压缩包，转换旧 DOC，保存主稿、佐证和版本关系，按批次调度任务。 |
| 材料识别 | [`ai/material_suggestions.py`](papercheck/server/ai/material_suggestions.py) | 用户单独授权后，模型根据文件名和摘录建议主稿与附件关系，用户确认最终分配。 |
| 送审范围 | [`review_scope.py`](papercheck/server/review_scope.py)、[`source_coverage.py`](papercheck/server/source_coverage.py) | 清点原始位置，记录读取缺口，核验本轮授权。 |
| 解析和证据 | [`pdfparse.py`](papercheck/server/pdfparse.py)、[`docxparse.py`](papercheck/server/docxparse.py)、[`material_read.py`](papercheck/server/material_read.py)、[`locator.py`](papercheck/server/locator.py) | 建立解析与定位索引。意见的 `source` 指向主位置，`related` 保存对照位置。 |
| 模型与词表 | [`model_settings.py`](papercheck/server/model_settings.py)、[`adapters.py`](papercheck/server/adapters.py)、[`review_terms.py`](papercheck/server/review_terms.py)、[`term_import.py`](papercheck/server/term_import.py) | 配置模型、验证连接、管理思考选项，导入个人和项目词表，向模型提供本轮术语。 |
| 长稿与图文审查 | [`ai/review_plan.py`](papercheck/server/ai/review_plan.py)、[`ai/full_review.py`](papercheck/server/ai/full_review.py)、[`ai/pdf_review.py`](papercheck/server/ai/pdf_review.py) | 组织核查目标和分批请求，处理页图、重试、补查、已有意见及综合复核。 |
| 专业审稿与工具 | [`ai/guidance.py`](papercheck/server/ai/guidance.py)、[`ai/review_skills.py`](papercheck/server/ai/review_skills.py)、[`ai/review_tools.py`](papercheck/server/ai/review_tools.py) | 提供临床试验、群体药代动力学和生理药代动力学等参考资料。模型判断适用性，可请求查找原文、求和或计算比例等。 |
| 多稿互查与两轮对照 | [`ai/cross_reports.py`](papercheck/server/ai/cross_reports.py)、[`comparisons.py`](papercheck/server/comparisons.py)、[`round_diff.py`](papercheck/server/round_diff.py) | 多稿互查由模型判断可比性和差异。两轮对照读取已存记录，展示新增、两轮均有、仅前轮列出、记录变化或本次未核实。 |
| 查证与人工复核 | [`review_chat.py`](papercheck/server/review_chat.py)、[`chat_agent.py`](papercheck/server/chat_agent.py)、[`chat_evidence.py`](papercheck/server/chat_evidence.py)、[`triage.py`](papercheck/server/triage.py) | 绑定本轮意见和引文。查看已存依据在本机完成，发送追问时调用模型。查证对话和人工决定单独保存。 |
| 工作台交互 | [`models.js`](papercheck/frontend/models.js)、[`review-tracker.js`](papercheck/frontend/review-tracker.js)、[`inspection.js`](papercheck/frontend/inspection.js)、[`review-chat.js`](papercheck/frontend/review-chat.js) | 选择模型、跟踪进度、查看已有证据和连续追问。 |
| 清单与导出 | [`results.py`](papercheck/server/results.py)、[`exporter.py`](papercheck/server/exporter.py)、[`context_export.py`](papercheck/server/context_export.py)、[`project_outputs.py`](papercheck/server/project_outputs.py) | 导出所选档位的七列清单，在 Excel 工作表和 Word 附录中附上原文上下文。绑定工作目录后自动归档严格档。 |

## 本地运行

macOS 开发环境使用 Python 3.12。首次运行时，在仓库根目录创建虚拟环境并安装依赖。

```sh
python3.12 -m venv papercheck/.venv
papercheck/.venv/bin/python -m pip install -r papercheck/requirements.txt pytest
```

**浏览器工作台**可双击 `启动文档自查.command` 或在终端执行以下命令。工作台会自动打开，在原终端按 `Ctrl+C` 退出。

```sh
./启动文档自查.command
```

在另一终端执行 `curl -fsS http://127.0.0.1:8765/api/health`，正常时返回 `{"status": "ok", "version": "1.0.0-rc.31"}`。

**macOS 工作区窗口**使用同一套代码、端口和数据目录。先退出浏览器工作台的服务，再双击根目录的 `文档自查.app`。在新工作区，安装 Xcode Command Line Tools 后运行 `scripts/macos/build.sh` 即可生成启动器。独立试用包使用[单独的打包流程](scripts/release/README.md)。

在「模型设置」验证并选用兼容 Chat Completions 的模型。选稿后点击「开始审查」，核对送审范围，再点击「确认范围并开始」。使用外部服务时，授权范围内的文字、数值及图文模式所需的页图会发送给该服务。材料识别、审稿、补查和追问均可能产生费用。

## 本地测试

在仓库根目录执行。以下用例使用合成稿和模拟模型答复，无需真实密钥或预先启动工作台。

```sh
# 送审前定位、原文上下文和模型审稿
papercheck/.venv/bin/python -IB -m pytest -q tests/test_3035*.py
papercheck/.venv/bin/python -IB -m pytest -q tests/test_3034_preindex.py tests/test_context_anchor34.py tests/test_3033_ai_engine.py

# 全量 Python 回归，pytest.ini 将默认收集范围设为 tests/
papercheck/.venv/bin/python -IB -m pytest -q -rs

# macOS 窗口、模型调用、查证和导出
scripts/macos/smoke.sh
```

- [定位测试](tests/test_3034_preindex.py)在模拟模型收到请求时检查段落、切片和单元格地址是否已保存。
- [原文上下文测试](tests/test_context_anchor34.py)核对同值多列、同名工作表、旧引文和单个位置损坏时的展示。
- [审稿测试](tests/test_full_review.py)检查逐项回执、补查与中断恢复。主稿和附件数值不同，模型确认后给出零条意见时，清单仍为空。

## 数据存储

[Store](papercheck/server/store.py) 按项目管理原稿快照、索引和结果。浏览器工作台和 macOS 工作区窗口使用 `papercheck/data-user/`。3035 独立试用包使用 `~/Library/Application Support/PapercheckCoverageGuideTrial/`。

```text
<root>/
├── projects.json                     项目注册表
├── projects/<projectId>/
│   ├── tasks.json                    任务状态、进度和结果编号
│   ├── doc-history.json              稿件历史
│   ├── snapshots/<documentVersion>/  本轮主稿副本
│   ├── snapshots/<groupId>/          同批主稿共享的佐证副本
│   ├── cache/<documentVersion>/      解析索引、位置索引、预览和回执
│   ├── results/<resultId>.json       问题清单、证据和覆盖情况
│   └── results/.chat-<taskId>.json   查证对话
└── diagnostics/events.jsonl          本机诊断日志
```

macOS 桌面端还可绑定项目工作目录。材料保存在 `项目资料/`，版本索引保存在 `.papercheck/`，自动导出的清单保存在 `审查结果/`。

[工作台操作](papercheck/README.md) · [安装与复验](docs/v1/3035临床审稿与查证.md) · [研发索引](docs/v1/README.md) · [版本与试用记录](docs/v1/版本与试用记录.md) · [早期选型与样稿试验](docs/v1/早期选型与样稿试验.md)
