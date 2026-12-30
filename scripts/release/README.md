# 文档自查　Mac 双架构发布

## 3035 独立试用

本工程使用 `coverage_trial.py` 构建「文档自查·覆盖引导试用」，沿用 3034 的独立应用标识、试用资料库与钥匙串服务。请准备 Python 3.12 及锁定的离线依赖。以下命令分别在全新输出路径生成两种应用，并校验实际随包脚本。

```sh
python3.12 -EB scripts/release/coverage_trial.py --require-git --arch arm64 --cache "$CACHE" --output "$OUT/arm64"
python3.12 -EB scripts/release/coverage_trial.py --require-git --arch x86_64 --cache "$CACHE" --output "$OUT/x86_64"
```

版本由 Git 管理。发布时在当前提交的干净工作树内运行上述命令，将 OUT 设为仓库 outputs 下的新目录。构建器会核对当前提交包含的每一份构建输入。任一构建文件未提交或内容变更时，发布检查会停止。可从应用的 Contents/Resources/build.json 读取 gitCommit，或在 Contents/Info.plist 查看 PapercheckCommit。两份包必须指向同一提交。个人项目、模型设置、安装包和本机验收输出均由 .gitignore 隔离。

本机在请求前标记原文位置，AI 负责审查判断与合并。问题清单与两种导出附带短上下文。旧结果按原来源回看。操作与迁移请看[安装说明](安装与回退.txt)。下文记录常用版独立发布通道及历史专属脚本，涉及历史版的断言按其对应工程执行。

## 常用版渠道参考

从 1025 开始，默认发布入口固定生成 `arm64` 与 `x86_64` 两份独立应用和安装 ZIP。每份都有自己的构建清单和 SHA-256。只有两份的版本号、构建号、审查能力、源码与依赖校验一致，才会出现正式输出目录。发布区仅保留当前版本。进行跨版本复验时，按需临时准备旧安装包。

## 1. 在构建机准备缓存

当前构建机使用 Apple 芯片 Mac、Xcode Command Line Tools、Rosetta 和项目 `papercheck/.venv` 的 Python 3.12。安装者按「关于本机」显示的芯片选择对应版本。两种包均以 macOS 13.0 为部署目标。工作区调试入口 `scripts/macos/build.sh` 仍按当前主机构建调试启动器，发布入口是 `scripts/release/build.sh`。

[运行时锁定清单](runtime.lock.json)固定 11 份制品，包括 [Astral CPython 3.12.12](https://github.com/astral-sh/python-build-standalone/releases/tag/20260211) 的两种架构、[PyMuPDF Lite 2.3](https://pypi.org/project/pymupdf-lite/2.3/) 及 [NumPy 2.5.5](https://pypi.org/project/numpy/2.5.5/) 的两种架构和公用依赖。Intel 对应的 PDF 扩展、解释器与线性代数库均从相应平台的制品取得。只打包产品使用的 PDF、图像、文字提取及表格接口。

在项目根目录执行。首次获取需要网络，文件缓存位于忽略跟踪的 `.macos-release-cache`。每次构建先复核各文件长度及 SHA-256。自定义缓存目录可统一加 `--cache /绝对路径`。

```sh
scripts/release/build.sh --prepare-only --fetch
scripts/release/build.sh --prepare-only
```

## 2. 每次同时生成两份

先更新 `papercheck/server/__init__.py` 的 Mac 服务版号与 `scripts/macos/Info.plist` 的 CFBundleVersion。避免复用已经对外分发的构建号。以下命令会创建一个全新目录。

```sh
work=$(mktemp -d /private/tmp/papercheck-publish.XXXXXXXX)
scripts/release/build.sh --output "$work/mac"
```

也可直接运行 `scripts/release/build.sh`，默认读取 Info.plist 并打印临时输出目录。使用显式构建号时可以传一个整数。旧的 NumPy wheel 路径加构建号调用方式仍可使用，两个平台所需的其他制品也要在缓存中。

| 相对路径 | 用途 |
|---|---|
| `arm64/文档自查.app` 与 `arm64/*-macos-arm64.zip` | Apple 芯片 |
| `x86_64/文档自查.app` 与 `x86_64/*-macos-x86_64.zip` | Intel |
| `arm64/manifest.json`、`x86_64/manifest.json` | 原生文件、SDK、运行时、组件许可、应用输入与哈希 |
| `release.json`、`SHA256SUMS` | 双包版本、相对路径及校验值 |

同名应用分别保留在各自的目录。ZIP 解压后的顶层目录含架构，适合把两份同时交给测试人员。构建运行中如果第二个目标失败、哈希变化或出现目标架构不符，脚本中止发布，原有版本继续保留。

两个平台都先验证 Mach-O 架构、最低版本和依赖路径，然后逐件临时签名。Intel 包的主程序、Python 和扩展使用 x86_64。为兼顾 Rosetta 下的中文扫描件，只有 `PapercheckOCR` 允许额外保留已签名的原生 arm64 切片，两个切片都核验最低系统要求。实体 Intel 电脑走 x86_64，转译环境在读取图片之前切换至系统原生 Vision。临时签名适用于内部试用，外部分发仍需完成签名、公证和许可流程。

## 3. 双包验收

```sh
papercheck/.venv/bin/python -IB scripts/release/verify_pair.py "$work/mac" "$work/proof" --summary "$work/验收.json"
(cd "$work/mac" && shasum -a 256 -c SHA256SUMS)
```

`verify_pair.py` 默认启用隔离测试，使用随机回环端口和临时项目，不占用当前用户的 8765 服务。分别运行每个压缩包的安装验证、原生材料入口、主报告互查、离线预览及 1025 起的回收站测试。验收读取目标进程的实际架构和转译标志，记录在各自的 JSON 文件中。明确区分 Apple 芯片本机运行、Rosetta 验证及独立 Intel 硬件试装。

重新检查已生成的验收记录时加 `--reuse-proof`，命令会按同一安装包 SHA-256、清单摘要、截图和执行架构逐项核对。若需重新执行完整测试，请使用新目录。分别运行 `tests/macos/verify_*.py` 时，`--proof-dir` 用于指定新目录；单独加 `--proof` 会创建独立临时目录。

## 4. 候选复核、回收站和试用套件

自 1026 起配对验收会在两份成品中运行 [原生候选复核](../../tests/macos/verify_triage.py)。合成 19 章示例要求有效返回 1 批，23 条候选分成 16 条初核通过、6 条转人工和 1 条因定位歧义过滤。另测失败诊断、小窗、反馈、证据定位和六份下载。试用材料中还要提供 D-人工核实.zip。详见 [1026 记录](../../验收记录/V1-RC24/README.md)。

用 [升级复验](../../tests/macos/verify_triage_upgrade.py) 比较 1025 和 1026 对相同模拟回复的处理。此专项需要显式提供两版应用，常规验收使用当版安装包。新旧应用都使用一次性目录。三份历史 UI 验收脚本默认写入独立临时目录。指定 PAPERCHECK_QA_OUTPUT 可将引导、提示和防误触截图写入所选验收目录。

通过配对核验后按 [专家安装盘说明](expert_disk/README.md) 生成两份 DMG。分发前检查两个版本均能在镜像弹出后读取原稿快照、恢复反馈并独立导出。

见 [1025 发布台账](../../docs/v1/1025回收站与双架构发布台账.md) 与 [本版双架构验收](../../验收记录/V1-RC24/README.md)。单测回收站可将下例的 arm64 改为 x86_64。使用临时数据和隐藏的原生窗口，验证最近审查、历史、材料、项目、取消、恢复、批量整理和主动清空。

```sh
papercheck/.venv/bin/python -IB tests/macos/verify_trash.py --app "$work/mac/arm64/文档自查.app"
```

双包核验同时要求 1025 起的系统扫描样稿中英文都可识别。验收通过后，将当版的合成「试用材料」、已更新版本号和构建号的「快速试用.html」和「安装与回退.txt」放在双包根目录。可用以下命令再生成两套含应用的练习包和一份公共资料包。

```sh
papercheck/.venv/bin/python -IB scripts/release/make_trial_kits.py "$work/mac" "$work/验收.json"
```

脚本逐件复核应用内容和权限，只接收指南中列明的合成样例、图片和安装说明。已生成的套件会保留。归档时请另为套件和源码包核对各自的 SHA-256。构建阶段的校验清单只含两个安装包。

## 1024 离线预览

参阅 [离线预览台账](../../docs/v1/1024内置离线预览台账.md) 与 [本版验收](../../验收记录/V1-RC24/README.md)。使用当前版本的脚本在独立临时项目测试，无需安装 Office 服务。取对应架构子目录中的应用作为下文的 $app。

```sh
papercheck/.venv/bin/python -IB tests/macos/verify_office.py --app "$app"
node tests/office_ui.mjs "$playwright" "$chromium"
```

## 1023 主报告互查及跨轮追踪

完整结果与用例对应关系见 [1023 研发与验收台账](../../docs/v1/1023研发与验收台账.md)。使用独立临时目录、合成数据和回环服务复验。实际工作目录中已有服务时保持原进程，安装验证选用 `--headless`。各个浏览器联测的输出目录应为新目录。

```bash
papercheck/.venv/bin/python -IB tests/macos/verify_materials.py --app "$app"
papercheck/.venv/bin/python -IB tests/macos/verify_abc.py --app "$app"
papercheck/.venv/bin/python -IB tests/comparison_flow.py "$new/B" "$playwright" "$chromium" --app "$app"
papercheck/.venv/bin/python -IB tests/round_diff_flow.py "$new/C" "$playwright" "$chromium" --app "$app"
papercheck/.venv/bin/python -IB tests/materials_flow.py "$new/legacy" "$playwright" "$chromium" --app "$app" --archive
papercheck/.venv/bin/python -EsB tests/mac_archive_flow.py --app "$app"
```

## 1022 项目归档和补交

工作目录资料、修订记录、成对保存、故障重试的联调见 [项目归档与补交](../../docs/v1/项目归档与补交实施台账.md)。使用 `tests/macos/verify_materials.py --app <当版应用路径>` 可在隔离环境实测原生入口和两次提交。使用 `tests/materials_flow.py` 的 `--archive` 参数跑两批材料、两份报告、结果自动归档及重启补交修订。独立复核脚本 `tests/mac_archive_flow.py --app <当版应用路径>` 会使用临时项目与本机规则验证三次启动。

## 1021 材料导入和工作目录

按[工作目录与多报告实施台账](../../docs/v1/工作目录与多报告实施台账.md)核对 4 种入口。执行 `papercheck/.venv/bin/python -IB tests/macos/verify_materials.py` 可在隐藏的原生 WebKit 进行测试。加 `--proof` 时写入本轮 QA 目录。双报告端到端脚本 `tests/materials_flow.py` 接收新的输出目录、Playwright 模块、Chromium 路径和可选的 `--app` 独立应用路径，会在临时 HOME 连接合成回环服务并核对两份清单和四个导出。脚本使用临时模拟模型，支持重启复核和调用数检查。

## 1028 引导与查证回归

配对验收从 1028 起在每个独立包执行 [verify_workbench.py](../../tests/macos/verify_workbench.py)。可用 `--app <独立应用路径> --proof-dir <新目录>` 单独验证。两套尺寸均需走完查证四页和查询区，核对前端源码、隔离目录、焦点、遮罩和所有截图的校验值。浏览器分支还需运行 [guide_paths.mjs](../../tests/guide_paths.mjs) 和 [guide_settings.mjs](../../tests/guide_settings.mjs)。[本轮验收](../../验收记录/V1-RC26/README.md)记录复跑方式。

3029 全量审查新增送审确认和逐项回执。合入该分支时，须同时核对 [3030 引导衔接](../../docs/v1/3030全量审查引导衔接.md) 中的用量、授权和补查差别。

## 1019 新手引导回归

按 [1019 实施台账](../../docs/v1/新手引导实施台账.md)复验首用、重启、模型设置、选稿与清单保护。运行 `node scripts/check_onboarding.mjs` 和 `node scripts/check_tour_edges.mjs` 可在离线浏览器复核遮罩与误触场景。原生测试继续使用 `tests/macos/verify_workbench.py`。工作区测试与解包验证要求实际看到首次引导并进行显式跳过。重装时核对用户选择和手动入口。

## 1018 进度与提醒回归

- `node scripts/check_review_tracker.mjs` 复验排队、恢复和迟到回执。另可运行 `node scripts/check_progress_view.mjs`、`node scripts/check_review_activity.mjs` 及 `node scripts/check_pdf_vision_ui.mjs`，用离线 Chromium 检查布局、交互和图文流程。后三个脚本支持将 Playwright 模块位置、Chromium 可执行文件作为前两个参数。
- 工作区版通过 `scripts/macos/smoke.sh` 验证。安装包的隐藏 WebKit 通过 `Check.swift` 模拟原页面失焦后回到前台。它会先核对后台已有清单仍停留在任务页，再核对回到前台后出现正确的完成提示与默认严格档。测试环境的系统授权和投递使用替身。
- 运行 `scripts/verify_pdf_flash.py` 时可用 `--layout-stub --progress-audit` 对 `whole` 离线记录逐批进度。24 与 96 两个上限的目录分别交由 `scripts/release/audit_progress_receipts.py` 复核。[进度与提醒实施台账](../../docs/v1/审查进度与提醒-实施台账.md)。

## 验证同一安装包

复核需在支持图形会话、Vision、WebKit、本机回环和 `sandbox-exec` 的构建机运行。将下面的 `release` 改为本次构建输出目录。`proof` 必须指向新目录。验证先比对 ZIP 和随附校验文件，请再通过交接清单独立核对包哈希。

```sh
release="$work/mac"
proof=$(mktemp -d /private/tmp/papercheck-proof.XXXXXXXX)
scripts/release/verify.sh "$release"/arm64/*-macos-arm64.zip "$proof/arm64"
scripts/release/verify.sh "$release"/x86_64/*-macos-x86_64.zip "$proof/x86_64"
```

- 验证程序从 ZIP 解压并复制到临时个人目录，使用全新 HOME、CFFIXED_USER_HOME 和 TMPDIR，临时审稿目录权限为 `0700`。运行时附加操作系统读权限限制，覆盖项目、构建机 Python、开发工具、uv 缓存与 Homebrew。先用四次被拒绝的读取校准，随后对内置环境和应用启用相同限制。
- 默认两次启动、正常退出实际签名应用，确认监听 8765 的进程属于该副本且使用包内解释器。若该端口已占用，验证会停在应用本体检查前，保留现有服务。可加 `--headless` 单独做随机端口验证，报告会标出跳过的本体启动。
- [Check.swift](Check.swift) 使用与包内启动器散列一致的服务和页面源码，加载解压后的服务及前端。隐藏窗口以回调提供合成稿件和保存位置。未配置拦截、模型预检与应用、严格档启动、原文和对照回看、下载、重启及历史恢复均通过实际页面执行。覆盖 DOCX 固定预览、PDF 页图、联机失败提示、取消保存、重名文件、符号链接与数据目录保护。
- 回环模型只接收合成稿文本。临时标记从专用管道传入，未勾选保存。记住配置的测试使用免密本机模型，加载系统动态库时跳过所有钥匙串条目操作。
- [verify.py](verify.py) 复核首次撤回、备份、换路径重装，比较应用、原稿、记录、模拟相邻设置和清单。重读每次导出的 Word、Excel 文件，检查权限、压缩包、稳定编号及七列内容。对任务记录、日志、导出内部文件和临时用户目录排查合成标记。
- 完整报告是 `verification.json`。同目录有合成原稿、两个阶段的界面表格、导出清单、证据截图和错误提示。归档时请一起保存构建清单、校验文件、该版安装说明。真实用户数据和 API 凭据始终留在用户自己的环境。
