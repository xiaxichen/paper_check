# Papercheck 0.4.0 · DSH Web 与 Desktop 入口

在本机 DSH Web 侧栏点击“打开文档审查工作台”，浏览器会在新标签页打开当前 Python 内核的工作台。可在这里选一份 PDF 或 DOCX，按档查看清单、回看原页和导出 Word 或 Excel。第一次提交前请配置并选用 AI 模型。文档审查工作台的模型设置和 DSH 对话中的模型设置分别生效。

## 安装和移除

此前宿主验证环境为 DeepSeek Harness `0.4.0-alpha.1`，提交 `e018ed8b99eca2bef24dcd5299146e4e9ab002c4`，Node `v26.15.1`、pnpm `11.28.5`、Python 3.12 和 macOS Vision。Node 要求为 `^24.22.3 || >=26.13.1`。插件的加载版本范围为 `>=0.4.0-alpha.1 <0.5.0`，升级宿主前请在新 profile 中重复验收。宿主提供 Cordis、工具、作业和模型运行时。离线安装可能提示 peer dependencies 警告，旧版宿主实测只用作环境参考。

以下命令面向已装好 DSH、Python 依赖和 OCR 帮助程序的环境。请使用与本插件一同验证的 Papercheck 内核。若内核已经运行，只需使插件地址与本机服务一致。安装包保留在固定位置以便后续重装。

```sh
# 在 paper_check 仓库根目录启动独立服务，data 目录由本机用户指定
cd papercheck
.venv/bin/python -B -m server.app --host 127.0.0.1 --port 8765 --root /absolute/path/to/papercheck-data
```

在另一个终端使用选定的 profile。下例使用独立的 DSH 主目录，所有命令在同一组环境变量下执行。

```sh
export DSH_HOME=/absolute/path/to/dedicated-dsh-home
dsh plugin --profile web add /absolute/path/to/dsh-plugin-papercheck-0.4.0.tgz --offline --ignore-scripts
dsh web
```

移除前检查当前 DSH_HOME，停止该 profile 的 Web 宿主，然后执行以下命令。内核的历史版本和清单仍保存在原数据目录。回退时保持相同的内核和数据目录，直接访问 [本机工作台](http://127.0.0.1:8765/) 即可。

```sh
dsh plugin --profile web remove dsh-plugin-papercheck --config.offline=true --config.ignore-scripts=true
```

## 在工作台与对话中选稿

- 在支持客户端命令的本机 DSH Web 或 Desktop 中，输入 `/`，看到 `/papercheck`「打开文档审查工作台」后点选，或单独输入 `/papercheck` 回车。它与侧栏共用 `showWorkbench` 开关和本机地址，仅打开工作台，无需推理。请在工作台选稿。带参数的文本可能被宿主当作普通消息发送。菜单中未出现该命令时可用侧栏入口。
- 在配套工作台打开一条意见的「查证详情」后，可在该窗口查询 `/trace`、`/evidence`、`/why`、`/scope`。这四项由本机工作台处理。升级插件可获得 `/papercheck` 入口，查证详情由配套的 Python 服务和前端提供。
- 工作台通过浏览器选稿，保留只读原件。先在个人模型设置中验证服务，提交前确认选中模型和材料范围。支持思考设置的模型默认开启思考，强度沿用服务默认。
- DSH 对话由当前对话模型处理。建议选择 **Papercheck Lead**，在同一条用户消息中附上一份 PDF 或 DOCX，或给出完整的本地绝对路径。还需提供本机工作台中已建立的项目 ID 和本次唯一请求号。保留请求号可查询同一份稿件的既有任务。优先使用无敏感信息的文件名。
- 每次发起审查需明确选择 AI 服务。希望在此稿上启用 DSH 子代理时，用户需在消息中另起一行写 `mode=dsh-agent`。选择内核环境模型时写 `mode=server-env`。这两项均需相应的服务配置。单独的对话调用本身仍由 DSH 的当前模型计费。
- 查看进度时优先看主稿、对照、综合复核和已有意见的确认数，读取缺口与人工项单列。部分完成且仍有可补查的项目时，可在原 DSH 子会话审稿的同一宿主及父会话中明确要求补查。请将原任务号和结果号代入下方示例。主审使用 papercheck_resume，操作参数为 repair。补查单独计费，使用原服务范围，新建一轮，仅处理缺失项。原转接已释放且无法重建或完成用户确认时，请保留原清单。

    补查 task-示例 result-示例
    mode=dsh-agent

- 作业后台执行期间可在 DSH 的作业界面请求取消。内核在索引或审查阶段收到请求后，等在途检查组交付，保存断点，再将状态改为 `interrupted`。已经发生的模型调用仍会计入本次审查。若报告先进入汇总，以实际完成状态为准。
- 在相同宿主、相同会话中，主审可用 `papercheck_resume` 恢复该会话暂停的作业。消息需明确写“恢复”、原任务 ID，另起一行写原模式，如 `mode=server-env`。恢复时复核版本、端口、服务地址、模型和会话归属。DSH 子代理使用一次性转接，端口占用或路由发生变化时保留原任务。宿主重启会清空临时转接记录。可在本机工作台恢复普通任务，原子代理路由无法确认时请保留旧版本并重新选稿。
- 侧栏入口随内核回环地址更新，通过 `noopener noreferrer` 打开。浏览器和 Python 内核须在同一台电脑上运行。Web 仅限 HTTP 或 HTTPS 回环页面。DSH Desktop 仅开放主文档 `dsh-app://app/`，由官方 Electron 壳将工作台的 HTTP 回环链接交给系统浏览器。其他窗口和远程页面会隐藏入口。上面的安装命令用于 Web profile，Desktop 使用自己的 profile。

## 可选的宿主配置

`host.patch.yml` 新增一行插件和四个角色。Web 端由包清单中的 `dsh.client` 自动发现，`web.patch.yml` 保留空数组，防止重复装载。覆盖配置会替换对应行的整个 `config`。示例中的模型与导出目录默认留空，全部清单仍可由用户从工作台下载。

```yaml
- id: papercheck
  config:
    kernelBaseUrl: 'http://127.0.0.1:8765'
    showWorkbench: true
    requestTimeoutMs: 15000
    pollIntervalMs: 2000
    pollTimeoutMs: 600000
    dshProvider: ''
    dshModel: ''
    exportDirectory: ''
```

启用原生分派时，在 DSH 的 `llm-pi-ai` 中配置自己的 OpenAI 兼容提供方，凭据使用 `apiKeyEnv` 引用。将上面的 `dshProvider` 和 `dshModel` 填为相应的路由和模型名称。模型需支持工具调用和 JSON 回复。模型端点使用 HTTPS 或本机 HTTP 回环地址。当前 DSH 子会话接收文字和定位信息。PDF 逐页图文审查请在工作台中选用支持该能力的模型。

如需工具直接保存文件，将 `exportDirectory` 设置为用户专用的本机绝对目录，在对话中明确请求导出 Excel 或 Word。工具生成随机新文件名，内核拒绝覆盖已有文件。导出目标路径由宿主配置决定。浏览器下载仍由用户和浏览器选择位置。

## 工具与权限

| 角色 | 可用工具与职责 |
| --- | --- |
| `papercheck-review` | `papercheck_review` 提交一稿，`papercheck_progress` 查询状态、增量事件和分档数量。用于显式选择的 AI 审查。 |
| `papercheck-lead` | 使用上述两项，并通过 `papercheck_capability` 查询状态、`papercheck_resume` 恢复作业、`papercheck_finalize` 复核已固化的结果、`papercheck_export` 导出。另有受限的原生 `papercheck_delegate`，只允许两个检查角色。 |
| `papercheck-general` | 通过 `papercheck_evidence` 读取本子会话被分配的一批文字，核对措辞及内部一致性。 |
| `papercheck-specialist` | 使用相同的单次取证权限，关注人群、专业术语、统计量和时间点。 |

审稿工具通过内核的 `/api/model/session` 建立本任务专用的回环转接。每次建立时使用新的随机凭据和本机端口。转接只接受指定的模型、多段文本格式和一次性身份。预检由 DSH 的已配置模型目录和无稿件的 `Reply OK.` 推理组成。模型请求发出前复核 pi-ai 实际提供方、模型名与端点。暂停恢复时尝试重新绑定原端口，验证原路由，并换发新的临时凭据。任务结束或中断后关闭监听并调用 `/api/model/release`。

内核先在本机建立段落、页行、表格及附件索引。每批文字随附本轮位置标记，表格附可读单元格地址，子会话无需推算坐标。保留原文片段与位置字段的分离，主会话进度只展示核查统计。

请通过 skillRequests 仅调阅相关的本机专业资料卡。跨批原文索引用于定位，引用必须有本批具体原文。查找和计算只处理本轮授权材料，计算结果列出算式、舍入和出处。

每批由一个受限的通用审查子会话处理，模型自行识别文档领域和选用方法。委派深度为 1。分配内容包括本批文字、证据位置、补证疑点、已授权的调阅或计算结果，以及需要综合复核的意见。子会话只能读取本批一次。启动回执仅表示启动，AI 判定、引文和逐项回执经内核格式及定位核验后才计入相应进度。合并、撤回和分级由模型明确给出。缺项仍在工作台列出。请使用与 3035 一致的逐项审查协议。

## 隐私与留存

DSH 的模型可见内容会进入相应会话记录。对话消息、工具参数、文件名、本机路径或附件引用可出现在父会话中。选用 `dsh-agent` 时，单批材料、子代理答复和取证结果会保存在本机子会话中。DSH 附件还有自己的只读字节副本。移除插件或释放临时模型配置后，DSH 的历史和附件依然按宿主设置保留。请按本机资料管理要求选择工作方式和清理历史。

插件提交工具返回任务标识、状态、数量和精简事件，完整清单在本机工作台查看。插件只向浏览器同步内核地址及入口开关。宿主侧凭据通过环境变量引用，Python 内核快照、索引和结果保存在用户指定的数据目录。希望推理在本机完成时，请配置本机模型服务，并同时检查 DSH 会话所选模型和留存设置。

## 开发与复测

在插件目录使用已安装的本地依赖执行 `npm run typecheck`、`npm test`、`npm run build`。分发使用 `npm pack --offline --ignore-scripts`。历史验收档案中的 `V1-RC/DSH/` 提供完整的临时 profile、官方 CLI 离线安装与移除、宿主原生委派、浏览器及双导出复测脚本。
