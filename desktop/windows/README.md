# 文档自查 Windows 桌面端

Windows 11 x64 试用构建 1020 使用 WPF、.NET 10 和 WebView2。程序清单采用 `asInvoker`，请从普通用户账户启动。窗口沿用随包前端的选稿、审查、历史和导出页面。

## 构建与验证

从仓库根目录使用 .NET 10 SDK 执行下列命令。交叉编译和 Windows 本机编译使用同一项目。发布目录需要完整保留，包括 WebView2 加载器、WinRT 组件、WPF 资源及 `licenses/WebView2` 下的版权声明。

```sh
dotnet restore desktop/windows/Papercheck.csproj -r win-x64 --locked-mode
dotnet publish desktop/windows/Papercheck.csproj -c Release -r win-x64 --self-contained true --no-restore -o desktop/windows/artifacts/publish
dotnet run --project desktop/windows/tests/Papercheck.Tests.csproj -c Release
node --test desktop/windows/tests/bridge.test.mjs
```

C# 测试使用模拟 HTTP 响应和任务状态，覆盖启动管道、请求、桥消息、提醒条件、暂停保存和文件名。Windows 上执行同一命令会在新建的临时目录内另测实际落盘、取消和并发同名保存。其他平台可运行 `dotnet build desktop/windows/tests/Papercheck.Tests.csproj -r win-x64 -p:TestWindows=true` 交叉编译该分支。Node 测试从生产源码提取桥接脚本，在隔离环境内测试来源、结构化消息和自检握手。

## 安装目录和命令

应用通过 `AppContext.BaseDirectory` 定位随包文件。发布根包含 `Papercheck.exe`、`PapercheckCheck.exe` 和 `python\python.exe`。Python 的 `Lib\site-packages` 内含 `server\app.py` 和 `frontend\index.html`，其余依赖和资源由发行脚本准备。

| 命令 | 行为 |
|---|---|
| `Papercheck.exe` | 启动工作台。重复启动会通过当前用户的命名管道唤起原窗口 |
| `Papercheck.exe --self-test` | 从发布根启动配套的 `PapercheckCheck.exe`，等待并返回该程序的退出码 |
| `Papercheck.exe --probe-webview` | 供自检器调用。创建独立临时目录、隐藏的 WPF 宿主和 InPrivate WebView2，以本地 `about:blank` 页面和生产桥完成双向消息验证 |
| `Papercheck.exe --probe-save` | 在全新私有目录内用合成文件验证两种扩展名的保存、中文文件名、同名保护、取消及清理 |
| `Papercheck.exe --notice "papercheck-review://open/notice-<32 位小写十六进制>"` | 处理系统提醒。已有窗口时转发，冷启动时等页面就绪，再由工作台按事件编号核验原任务 |
| `Papercheck.exe --unregister` | 卸载时在当前用户下清除应用通知历史，成功返回 0，清理失败返回 1 |

`--probe-webview` 只检查 WebView2 初始化、离线页面、文件夹隔离及 JavaScript 桥。检查期间跳过主实例锁、审稿数据目录、Python、模型和系统通知。总检查超时为 25 秒，退出时另留至多 3 秒等待浏览器释放临时目录。自检器应分别核对 Python、审稿流程和产物。

| 退出码 | 自检结果 |
|---|---|
| 0 | 页面向原生端报告就绪，收到原生状态后成功回传，浏览器已退出并完成目录清理 |
| 41 | 系统缺少可用的 WebView2 运行时 |
| 42 | WebView2 初始化或隔离配置失败 |
| 43 | 页面、桥接脚本或双向消息验证失败 |
| 44 | 整体检查超时 |
| 45 | 其他启动或清理故障 |

`--probe-save` 成功返回 0。51 表示预定自检路径已占用，52 表示首份副本内容有差异，53 或 54 表示同名保护异常，55 或 56 表示取消或临时文件异常，57 表示文件操作异常，58 表示检查通过后清理失败。两项自检若在检查和清理阶段都遇到错误，会保留先发生的检查错误码。正式清单的内容校验由配套自检器执行。

## 会话与文件保护

- 在 `%LOCALAPPDATA%\Papercheck` 下按当前账户创建私有目录。独占 `.desktop.lock` 后使用 `Data` 存放持久记录。每次启动创建 `Sessions\<32 位十六进制标识>\Temp` 与 `Browser`。正常退出等浏览器释放目录后回收，异常遗留的缓存由下次独占启动检查专用标记后回收。
- 用独立进程和 [Job Object](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects) 管理 Python。启动参数为 `-IB -X utf8 -m server.app --private-desktop --host 127.0.0.1 --port 0 --root <Data> --frontend <frontend>`。随机会话通过标准输入交付，就绪地址只从该子进程的标准错误管道读取。浏览器只向首次根页面请求附加私有头，后续沿用服务端 HttpOnly Cookie。后台客户端禁用代理、自动重定向与共享 Cookie。
- [WebView2 隔离](https://learn.microsoft.com/en-us/microsoft-edge/webview2/concepts/security)按协议、主机、端口和主框架校验。限制文档导航、跨源资源、外链、弹窗和身份挑战。仅处理六种活动消息。生产页以 `window.PapercheckDesktop?.platform === "windows"` 识别桌面端，原 WebKit 消息接口通过受限兼容层连接 WebView2。
- 选稿使用 WebView2 的 Windows 单选文件对话框。拖入沿用前端整批校验。导出核对同源请求、响应 MIME 和当前 Blob，[拦截浏览器下载](https://learn.microsoft.com/en-us/microsoft-edge/webview2/reference/win32/icorewebview2downloadstartingeventargs?view=webview2-1.0.4022.49)，完成后打开系统另存为窗口。请选择本机固定 NTFS 或 ReFS 卷上的普通文件夹，避开应用、个人数据目录、网络共享和目录联接。桌面端排他新建私有暂存文件，刷新并复核身份后用 [FILE_RENAME_INFO](https://learn.microsoft.com/en-us/windows/win32/api/winbase/ns-winbase-file_rename_info) 发布，关闭同名替换。重名时原件保留，可重新选择文件名。
- 桌面端从发出 `/download` 请求起保持导出保护，覆盖页面生成文件到浏览器开始下载的间隔，直到另存为结束。每次只受理一份导出。响应失败会释放保护，缺少响应时最多等 120 秒，收到有效响应后最多等 30 秒开始下载。进入系统另存为窗口后可从容选定位置。旧的按路径提交和导出接口在浏览器请求层拦截。

## 提醒与退出

安装器在当前用户的开始菜单程序目录建立 `文档自查.lnk`，并在 `HKCU\Software\Classes\papercheck-review` 写入协议注册。命令应为 `"<安装根>\Papercheck.exe" --notice "%1"`。主程序核对协议命令和快捷方式目标后，将 `Local.Papercheck.Desktop` 及占位 [ToastActivatorCLSID](https://learn.microsoft.com/en-us/windows/win32/properties/props-system-appusermodel-toastactivatorclsid) 写入该快捷方式。通知使用系统 WinRT 本地 Toast 和协议点击激活。普通卸载先确认窗口已退出，执行 `--unregister`，再删除本安装创建的快捷方式和协议。占位标识仅保存在快捷方式中。

应用转到后台时每 3 秒查询私有活动清单。开关开启且系统允许时，领取事件后复核前台状态和偏好，静音发送固定状态文案。用户在应用内读过相应任务后清除对应系统提醒。系统禁用、投递失败或安装注册缺失时保留工作台未读入口。

关闭窗口或按 Ctrl+W 时，活动任务可最小化继续。可暂停的单个任务可选择暂停后退出，应用会等服务端活动清单清空并核实页面空闲，再请求后端关闭。Ctrl+Q 提供额外的确认退出选项。Ctrl+M 最小化，Ctrl 加加号或减号调整缩放，Ctrl+0 恢复原始比例。

## Windows 实机验收

在干净的普通用户 Windows 11 x64 机器上使用同一安装包，记录安装、缺失运行时修复、自检、中文路径、拖入、多显示器缩放、两种保存、重名抢写和重启历史。另核对静音系统提醒的热启动与冷启动、关闭时的暂停落盘、浏览器及服务进程回收、升级和卸载。跨平台测试与交叉编译覆盖源码及打包前检查，Windows 原生行为以该实机记录为准。
