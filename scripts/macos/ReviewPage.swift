import AppKit
import Darwin
import UniformTypeIdentifiers
import UserNotifications
import WebKit

/// AppKit usually takes over title-bar tracking. Some remote pointers instead
/// deliver drag events directly to the window without moving it. Handle only
/// those unclaimed events and leave all clicks and native tracking to AppKit.
@MainActor
private final class ReviewHostWindow: NSWindow {
    private var move: (down: CGPoint, start: NSPoint, expected: NSPoint)?

    override func sendEvent(_ event: NSEvent) {
        switch event.type {
        case .leftMouseDown:
            move = nil
            let p = event.locationInWindow
            if attachedSheet == nil, isMovable, !styleMask.contains(.fullScreen),
               p.x > 5, p.x < frame.width - 5, p.y < frame.height - 5, p.y > contentLayoutRect.maxY,
               let hit = contentView?.superview?.hitTest(p), hit.mouseDownCanMoveWindow,
               let point = event.cgEvent?.location {
                move = (point, frame.origin, frame.origin)
            }
        case .leftMouseDragged:
            // A changed origin means system tracking already moved the window.
            if let drag = move, drag.expected == frame.origin, isMovable, attachedSheet == nil,
               !styleMask.contains(.fullScreen), let point = event.cgEvent?.location {
                // Quartz screen coordinates are independent of the moving window,
                // including across displays with different backing scales.
                let next = NSPoint(x: drag.start.x + point.x - drag.down.x,
                                   y: drag.start.y + drag.down.y - point.y)
                setFrameOrigin(next)
                move = (drag.down, drag.start, frame.origin)
                return
            }
            move = nil
        case .leftMouseUp:
            move = nil
        default:
            break
        }
        super.sendEvent(event)
    }
}

/// Match the visible area of the active display, including on small laptop screens.
@MainActor
enum ReviewWindow {
    static func frame(in screen: NSRect) -> NSRect {
        let width = min(screen.width, min(1400, max(740, floor(screen.width * 0.92))))
        let height = min(screen.height, min(930, max(500, floor(screen.height * 0.93))))
        return NSRect(x: floor(screen.midX - width / 2), y: floor(screen.midY - height / 2),
                      width: width, height: height)
    }

    static func make() -> NSWindow {
        let display = NSScreen.main?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        let start = frame(in: display)
        let window = ReviewHostWindow(contentRect: start,
                              styleMask: [.titled, .closable, .miniaturizable, .resizable],
                              backing: .buffered, defer: false)
        window.title = "文档自查"
        window.titleVisibility = .hidden
        window.titlebarAppearsTransparent = true
        window.titlebarSeparatorStyle = .none
        window.appearance = NSAppearance(named: .aqua)
        window.backgroundColor = .white
        window.isRestorable = false
        window.minSize = NSSize(width: min(740, display.width), height: min(500, display.height))
        window.setFrame(start, display: false)
        return window
    }

    static func prepare(_ view: WKWebView, in window: NSWindow) {
        // In a titled window AppKit owns the whole title bar. The web view starts
        // below it, so title-bar double-click, dragging and edge resizing all use
        // the user's native settings. Borderless QA hosts simulate that inset.
        guard !window.styleMask.contains(.titled) else { return }
        let top = max(32, ceil(window.frame.height - window.contentLayoutRect.height))
        let source = """
            document.documentElement.style.setProperty('--window-inset', '\(Int(top))px');
            """
        view.configuration.userContentController.addUserScript(WKUserScript(
            source: source, injectionTime: .atDocumentEnd, forMainFrameOnly: true
        ))
    }
}

@MainActor
class ReviewPage: NSObject, WKNavigationDelegate, WKUIDelegate, WKDownloadDelegate, NSOpenSavePanelDelegate,
                  WKScriptMessageHandler, WKScriptMessageHandlerWithReply {
    let webView: WKWebView
    let origin: URL
    private let storage: URL
    private(set) var workFolder: URL?
    var onFailure: (String) -> Void = { _ in }
    private var active: WKDownload?
    private var staging: URL?
    private var name = ""
    private var savingTerms = false
    var isSaving: Bool { active != nil || savingTerms }
    enum ActivityAction: String { case ready, started, preferences, requestPermission, settings, read }
    struct Busy {
        let submitting, exporting, active: Bool
    }
    private var onActivity: ((ActivityAction, String?) -> Void)?
    private(set) var activityReady = false
    private(set) var initializedActivity = false

    convenience init(origin: URL, workspace: URL) {
        self.init(origin: origin, runtime: ReviewRuntime(workspace: workspace))
    }

    init(origin: URL, runtime: ReviewRuntime) {
        self.origin = origin
        storage = runtime.storage.resolvingSymlinksInPath()
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()
        config.preferences.javaScriptCanOpenWindowsAutomatically = false
        webView = WKWebView(frame: NSRect(x: 0, y: 0, width: 1120, height: 760), configuration: config)
        super.init()
        webView.navigationDelegate = self
        webView.uiDelegate = self
        webView.allowsLinkPreview = false
        config.userContentController.addScriptMessageHandler(self, contentWorld: .page, name: "papercheckWorkspace")
        config.userContentController.addScriptMessageHandler(self, contentWorld: .page, name: "papercheckTerms")
    }

    func load(session: String) {
        var request = URLRequest(url: origin)
        request.setValue(session, forHTTPHeaderField: "X-Papercheck-Desktop")
        webView.load(request)
    }

    func close() {
        webView.configuration.userContentController.removeScriptMessageHandler(forName: "papercheckWorkspace", contentWorld: .page)
        webView.configuration.userContentController.removeScriptMessageHandler(forName: "papercheckTerms", contentWorld: .page)
        if onActivity != nil {
            webView.configuration.userContentController.removeScriptMessageHandler(forName: "papercheckProgress")
            onActivity = nil
            activityReady = false
        }
        webView.stopLoading()
        webView.navigationDelegate = nil
        webView.uiDelegate = nil
        active?.cancel { _ in }
        clearDownload()
    }

    private func local(_ frame: WKFrameInfo) -> Bool {
        let source = frame.securityOrigin
        return frame.isMainFrame && source.protocol == origin.scheme &&
               source.host == origin.host && source.port == origin.port
    }

    // Choosing a folder establishes a project preference. WebKit receives only the
    // path of that folder, never the contents of its descendants or implicit uploads.
    private func usableFolder(_ path: String) -> URL? {
        guard path.hasPrefix("/"), path.count > 1, !path.hasPrefix("//"),
              !path.unicodeScalars.contains(where: { CharacterSet.controlCharacters.contains($0) })
        else { return nil }
        let url = URL(fileURLWithPath: path, isDirectory: true).standardizedFileURL
        let resolved = url.resolvingSymlinksInPath()
        let keys: Set<URLResourceKey> = [.isDirectoryKey, .isPackageKey, .volumeIsLocalKey]
        guard let attrs = try? resolved.resourceValues(forKeys: keys),
              attrs.isDirectory == true, attrs.isPackage != true, attrs.volumeIsLocal == true,
              FileManager.default.isReadableFile(atPath: resolved.path),
              resolved.path != "/", resolved.path != storage.path,
              !storage.path.hasPrefix(resolved.path + "/"),
              !resolved.path.hasPrefix(storage.path + "/") else { return nil }
        return resolved
    }

    func pickWorkspace(_ completed: @escaping (URL?) -> Void) {
        guard let window = webView.window else { completed(nil); return }
        let panel = NSOpenPanel()
        panel.title = "选择当前项目的工作目录"
        panel.message = "将在这里建立「项目资料」「审查结果」和隐藏的项目索引。提交后复制外部材料，保留来源文件。"
        panel.prompt = "设为工作目录"
        panel.canCreateDirectories = true
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        panel.resolvesAliases = false
        if let folder = workFolder { panel.directoryURL = usableFolder(folder.path) }
        panel.beginSheetModal(for: window) { completed($0 == .OK ? panel.url : nil) }
    }

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage,
                               replyHandler: @escaping @MainActor (Any?, String?) -> Void) {
        guard ["papercheckWorkspace", "papercheckTerms"].contains(message.name), message.webView === webView,
              webView.url == origin, local(message.frameInfo), let data = message.body as? [String: Any],
              let action = data["action"] as? String else {
            replyHandler(nil, "请在本机工作台选择目录。"); return
        }
        if message.name == "papercheckTerms" {
            handleTerms(action, data, replyHandler)
            return
        }
        switch action {
        case "pick":
            pickWorkspace { [weak self] url in
                guard let url else { replyHandler(["cancelled": true], nil); return }
                guard let folder = self?.usableFolder(url.path) else {
                    replyHandler(nil, "请选择可读取的本机项目文件夹，避开应用数据区及其上级目录。")
                    return
                }
                replyHandler(["directory": folder.path], nil)
            }
        case "use":
            workFolder = usableFolder(data["directory"] as? String ?? "")
            replyHandler(["available": workFolder != nil], nil)
        case "open":
            guard let location = workFolder, let folder = usableFolder(location.path),
                  folder.path == location.path, NSWorkspace.shared.open(folder) else {
                replyHandler(nil, "工作目录已移动或无法打开，请重新选择。"); return
            }
            replyHandler(["opened": true], nil)
        case "reveal":
            guard let path = data["path"] as? String, let file = archivedResult(path) else {
                replyHandler(nil, "归档位置已变化，请核对当前项目的工作目录。"); return
            }
            NSWorkspace.shared.activateFileViewerSelecting([file])
            replyHandler(["opened": true], nil)
        default:
            replyHandler(nil, "请重新选择目录操作。")
        }
    }

    // A separate file picker keeps term lists outside the material upload queue.
    // Only the selected filename and bytes cross the bridge, never a path from JS.
    func selectTermFile(_ completed: @escaping (URL?) -> Void) {
        guard let window = webView.window else { completed(nil); return }
        let panel = NSOpenPanel()
        panel.title = "导入审查词表"
        panel.message = "选择 CSV 或 XLSX。先在本机预览，确认后加入词表草稿。"
        panel.prompt = "预览"
        panel.allowedContentTypes = ["csv", "xlsx"].compactMap { UTType(filenameExtension: $0) }
        panel.canChooseFiles = true
        panel.canChooseDirectories = false
        panel.allowsMultipleSelection = false
        panel.resolvesAliases = false
        panel.beginSheetModal(for: window) { completed($0 == .OK ? panel.url : nil) }
    }

    func selectTermDestination(_ ext: String, completed: @escaping (URL?) -> Void) {
        guard let window = webView.window, let type = UTType(filenameExtension: ext)
        else { completed(nil); return }
        let panel = NSSavePanel()
        panel.title = "保存审查词表模板"
        panel.delegate = self
        panel.nameFieldStringValue = "审查词表模板." + ext
        panel.allowedContentTypes = [type]
        panel.canCreateDirectories = true
        panel.beginSheetModal(for: window) { completed($0 == .OK ? panel.url : nil) }
    }

    private func selectedTerms(_ file: URL) -> [String: Any]? {
        let ext = file.pathExtension.lowercased()
        let path = file.resolvingSymlinksInPath().path
        let keys: Set<URLResourceKey> = [.volumeIsLocalKey, .isRegularFileKey, .isSymbolicLinkKey]
        guard file.isFileURL, ["csv", "xlsx"].contains(ext),
              !path.hasPrefix(storage.path + "/"), let attributes = try? file.resourceValues(forKeys: keys),
              attributes.volumeIsLocal == true, attributes.isRegularFile == true,
              attributes.isSymbolicLink == false else { return nil }
        let fd = Darwin.open(file.path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK)
        guard fd >= 0 else { return nil }
        let stream = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        defer { try? stream.close() }
        var info = stat()
        let limit = 4 * 1024 * 1024
        guard fstat(fd, &info) == 0, info.st_mode & S_IFMT == S_IFREG,
              info.st_size > 0, info.st_size <= limit,
              let content = try? stream.read(upToCount: limit + 1), content.count == info.st_size
        else { return nil }
        return ["name": file.lastPathComponent, "format": ext, "content": content.base64EncodedString()]
    }

    private func handleTerms(_ action: String, _ body: [String: Any],
                             _ reply: @escaping @MainActor (Any?, String?) -> Void) {
        guard !isSaving, webView.window?.attachedSheet == nil else {
            reply(nil, "请先完成当前文件操作。")
            return
        }
        if action == "pick", body.count == 1 {
            selectTermFile { [weak self] file in
                guard let file else { reply(["cancelled": true], nil); return }
                guard let self, self.webView.url == self.origin, let data = self.selectedTerms(file) else {
                    reply(nil, "请选择本机的 CSV 或 XLSX 词表文件，文件需有内容且不超过 4 MiB。")
                    return
                }
                reply(data, nil)
            }
            return
        }
        guard action == "save", body.count == 3, let ext = body["format"] as? String,
              let encoded = body["content"] as? String, encoded.utf8.count <= 128 * 1024,
              let bytes = Data(base64Encoded: encoded),
              (ext == "csv" && bytes == Data("\u{FEFF}词条\r\n".utf8)) ||
              (ext == "xlsx" && bytes.starts(with: [0x50, 0x4B, 0x03, 0x04])) else {
            reply(nil, "词表模板格式异常，请重新下载。")
            return
        }
        savingTerms = true
        selectTermDestination(ext) { [weak self] file in
            defer { self?.savingTerms = false }
            guard let file else { reply(["cancelled": true], nil); return }
            guard let self, self.webView.url == self.origin, file.isFileURL,
                  file.pathExtension.lowercased() == ext else {
                reply(nil, "请核对词表模板的保存格式。")
                return
            }
            do {
                try self.publish(bytes, to: file)
                reply(["saved": true, "name": file.lastPathComponent], nil)
            } catch {
                reply(nil, "模板保存失败，请另选一个可写位置和未使用的文件名。")
            }
        }
    }

    /// Reveal an existing report pair in Finder. Never execute or open the file.
    func archivedResult(_ relative: String) -> URL? {
        let parts = relative.components(separatedBy: "/")
        guard let root = workFolder, usableFolder(root.path)?.path == root.path,
              parts.count == 3, parts.first == "审查结果",
              !relative.contains("\\"),
              !relative.unicodeScalars.contains(where: { CharacterSet.controlCharacters.contains($0) }),
              parts.allSatisfy({ !$0.isEmpty && !$0.hasPrefix(".") }),
              let last = parts.last, ["xlsx", "docx"].contains((last as NSString).pathExtension.lowercased())
        else { return nil }
        var url = root
        for (index, part) in parts.enumerated() {
            url.appendPathComponent(part, isDirectory: index < 2)
            guard let values = try? url.resourceValues(forKeys: [.isSymbolicLinkKey, .isRegularFileKey,
                        .isDirectoryKey, .isPackageKey, .volumeIsLocalKey]),
                  values.isSymbolicLink == false, values.volumeIsLocal == true,
                  (index < 2 ? values.isDirectory == true && values.isPackage != true : values.isRegularFile == true),
                  url.resolvingSymlinksInPath().path == url.path else { return nil }
        }
        return url
    }

    // Only the desktop host opts in. A regular web page and the QA hosts never
    // request system permission just because a document or a history entry loads.
    func enableActivity(_ handler: @escaping (ActivityAction, String?) -> Void) {
        onActivity = handler
        webView.configuration.userContentController.add(self, name: "papercheckProgress")
    }

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.name == "papercheckProgress", message.webView === webView, webView.url == origin,
              local(message.frameInfo), let body = message.body as? [String: Any],
              let raw = body["action"] as? String, let action = ActivityAction(rawValue: raw)
        else { return }
        if action == .ready {
            activityReady = true
            initializedActivity = true
        }
        guard activityReady else { return }
        if action == .read {
            guard let id = body["eventId"] as? String, ReviewActivity.Notice.valid(id) else { return }
            onActivity?(action, id)
        } else {
            onActivity?(action, nil)
        }
    }

    func webView(_ webView: WKWebView, didStartProvisionalNavigation navigation: WKNavigation!) {
        activityReady = false
    }

    func updateActivity(permission: String, front: Bool) {
        guard activityReady, webView.url == origin else { return }
        webView.callAsyncJavaScript("window.PapercheckActivity.native({ permission, front })",
                                    arguments: ["permission": permission, "front": front],
                                    in: nil, in: .page, completionHandler: nil)
    }

    func refreshActivity() {
        guard activityReady, webView.url == origin else { return }
        webView.callAsyncJavaScript("window.PapercheckActivity.refresh()", arguments: [:],
                                    in: nil, in: .page, completionHandler: nil)
    }

    func openNotice(_ eventId: String) async -> Bool {
        guard activityReady, webView.url == origin, ReviewActivity.Notice.valid(eventId) else { return false }
        let opened = try? await webView.callAsyncJavaScript("""
            await window.PapercheckActivity.open(eventId, preserve); return true
            """, arguments: ["eventId": eventId, "preserve": isSaving], in: nil, contentWorld: .page)
        return opened as? Bool == true
    }

    func busy() async -> Busy? {
        guard activityReady, webView.url == origin,
              let fields = try? await webView.evaluateJavaScript("window.PapercheckActivity.busy()") as? [String: Bool],
              let submitting = fields["submitting"], let exporting = fields["exporting"], let active = fields["active"]
        else { return nil }
        return Busy(submitting: submitting, exporting: exporting || isSaving, active: active)
    }

    func localBlob(_ url: URL?) -> Bool {
        let prefix = "blob:" + origin.absoluteString
        guard let value = url?.absoluteString, value.hasPrefix(prefix) else { return false }
        return UUID(uuidString: String(value.dropFirst(prefix.count))) != nil
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping @MainActor (WKNavigationActionPolicy) -> Void) {
        if action.shouldPerformDownload, local(action.sourceFrame), localBlob(action.request.url) {
            decisionHandler(.download)
        } else if action.targetFrame?.isMainFrame == true, action.request.url == origin,
                  action.request.httpMethod == "GET" {
            decisionHandler(.allow)
        } else {
            decisionHandler(.cancel)
        }
    }

    func webView(_ webView: WKWebView, decidePolicyFor response: WKNavigationResponse,
                 decisionHandler: @escaping @MainActor (WKNavigationResponsePolicy) -> Void) {
        let valid = response.isForMainFrame && response.response.url == origin &&
                    response.response.mimeType == "text/html" &&
                    (response.response as? HTTPURLResponse)?.statusCode == 200
        decisionHandler(valid ? .allow : .cancel)
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!,
                 withError error: Error) {
        if webView.url == nil && (error as NSError).code != NSURLErrorCancelled {
            onFailure("工作台页面加载失败。请退出并重新打开文档自查。若仍然失败，请核对应用文件。")
        }
    }

    // The workbench has no HTTP login. Model credentials belong to the settings form only.
    func webView(_ webView: WKWebView, didReceive challenge: URLAuthenticationChallenge,
                 completionHandler: @escaping @MainActor (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        completionHandler(.cancelAuthenticationChallenge, nil)
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        onFailure("页面进程已退出。请重新打开文档自查，在历史任务中查看进度。")
    }

    func webView(_ webView: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters,
                 initiatedByFrame frame: WKFrameInfo,
                 completionHandler: @escaping @MainActor ([URL]?) -> Void) {
        guard local(frame) else { completionHandler(nil); return }
        let folder = parameters.allowsDirectories
        let multiple = !folder && parameters.allowsMultipleSelection
        selectMaterials(directory: folder, multiple: multiple) { urls in
            guard let urls, !urls.isEmpty, multiple || urls.count == 1,
                  urls.allSatisfy({ url in
                      guard url.isFileURL else { return false }
                      if folder { return url.hasDirectoryPath }
                      return !url.hasDirectoryPath && ["doc", "docx", "pdf", "xlsx", "zip"].contains(url.pathExtension.lowercased())
                  }) else { completionHandler(nil); return }
            completionHandler(urls)
        }
    }

    func selectMaterials(directory: Bool, multiple: Bool, _ completed: @escaping ([URL]?) -> Void) {
        guard let window = webView.window else { completed(nil); return }
        let panel = NSOpenPanel()
        panel.title = directory ? "选择材料文件夹" : (multiple ? "选择报告和支持材料" : "导入 ZIP 压缩包")
        if let folder = workFolder { panel.directoryURL = usableFolder(folder.path) }
        panel.prompt = directory ? "选择文件夹" : "选择"
        panel.allowsMultipleSelection = multiple
        panel.canChooseDirectories = directory
        panel.canChooseFiles = !directory
        panel.canCreateDirectories = false
        panel.resolvesAliases = false
        if !directory {
            panel.allowedContentTypes = multiple
                ? [.pdf, .zip] + ["doc", "docx", "xlsx"].compactMap { UTType(filenameExtension: $0) }
                : [.zip]
        }
        panel.beginSheetModal(for: window) { completed($0 == .OK ? panel.urls : nil) }
    }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction,
                 didBecome download: WKDownload) {
        guard !isSaving else { download.cancel { _ in }; return }
        active = download
        download.delegate = self
        message("ok", "正在准备保存清单…")
    }

    func download(_ download: WKDownload, willPerformHTTPRedirection response: HTTPURLResponse,
                  newRequest request: URLRequest,
                  decisionHandler: @escaping @MainActor (WKDownload.RedirectPolicy) -> Void) {
        decisionHandler(.cancel)
    }

    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse,
                  suggestedFilename: String, completionHandler: @escaping @MainActor (URL?) -> Void) {
        let types = [
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx"
        ]
        guard active === download, localBlob(download.originalRequest?.url),
              let ext = types[response.mimeType ?? ""] else {
            completionHandler(nil)
            clearDownload()
            message("error", "导出格式无效。请重新选择 Excel 或 Word。")
            return
        }
        let candidate = (suggestedFilename as NSString).lastPathComponent
        name = candidate.lowercased().hasSuffix("." + ext) ? candidate : "审查清单." + ext
        // WebKit requires a fresh file. Never remove a previous export to prepare its destination.
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        do {
            try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: false,
                                                    attributes: [.posixPermissions: 0o700])
            staging = dir.appendingPathComponent("review." + ext)
            completionHandler(staging)
        } catch {
            completionHandler(nil)
            clearDownload()
            message("error", "临时目录无法写入。请检查可用空间后重试。")
        }
    }

    func downloadDidFinish(_ download: WKDownload) {
        guard active === download, let file = staging else { return }
        selectDestination(name: name, ext: file.pathExtension) { [weak self] url in
            guard let self, self.active === download else { return }
            defer { self.clearDownload() }
            guard let url else { self.message("warn", "已取消保存，清单仍可导出。"); return }
            guard url.isFileURL, url.pathExtension.lowercased() == file.pathExtension else {
                self.message("error", "保存文件的扩展名与所选格式不符。")
                return
            }
            do {
                try self.publish(Data(contentsOf: file, options: .mappedIfSafe), to: url)
                self.message("ok", "已保存「\(url.lastPathComponent)」。")
            } catch let error as NSError where error.domain == "Papercheck.Save" {
                self.message("error", error.localizedDescription)
            } catch {
                self.message("error", "保存失败。请检查磁盘空间和所选位置的写入权限，再次导出。")
            }
        }
    }

    // WebKit's temporary file may have mode 0644 even when our process uses umask 077.
    // Create a new private inode before writing any bytes, then publish it exclusively.
    private func publish(_ content: Data, to destination: URL) throws {
        let folder = destination.deletingLastPathComponent().resolvingSymlinksInPath()
        let name = destination.lastPathComponent
        try validateDestination(folder.appendingPathComponent(name))
        let directory = Darwin.open(folder.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        guard directory >= 0 else { throw POSIXError(.EACCES) }
        defer { Darwin.close(directory) }
        let temp = ".papercheck-\(UUID()).tmp"
        let flags = O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC
        let fd = openat(directory, temp, flags, mode_t(0o600))
        guard fd >= 0 else { throw POSIXError(.EACCES) }
        let output = FileHandle(fileDescriptor: fd)
        var original = stat()
        func sameFile(_ entry: String, checkMode: Bool = true) -> Bool {
            var actual = stat()
            return fstatat(directory, entry, &actual, AT_SYMLINK_NOFOLLOW) == 0 &&
                   actual.st_dev == original.st_dev && actual.st_ino == original.st_ino &&
                   actual.st_nlink == 1 && (!checkMode || (actual.st_mode & 0o7777) == 0o600)
        }
        defer {
            if sameFile(temp, checkMode: false) { unlinkat(directory, temp, 0) }
            try? output.close()
        }
        guard fstat(fd, &original) == 0, original.st_nlink == 1,
              fchmod(fd, 0o600) == 0, sameFile(temp) else { throw POSIXError(.EACCES) }
        try output.write(contentsOf: content)
        try output.synchronize()
        guard sameFile(temp), renameatx_np(directory, temp, directory, name, UInt32(RENAME_EXCL)) == 0,
              sameFile(name) else { throw POSIXError(.EIO) }
    }

    func selectDestination(name: String, ext: String, completed: @escaping (URL?) -> Void) {
        guard let window = webView.window else { completed(nil); return }
        let panel = NSSavePanel()
        panel.delegate = self
        if let folder = workFolder { panel.directoryURL = usableFolder(folder.path) }
        panel.title = "保存审查清单"
        panel.nameFieldStringValue = name
        panel.allowedContentTypes = [UTType(filenameExtension: ext)!]
        panel.canCreateDirectories = true
        panel.beginSheetModal(for: window) { completed($0 == .OK ? panel.url : nil) }
    }

    func panel(_ sender: Any, validate url: URL) throws {
        try validateDestination(url)
    }

    private func validateDestination(_ url: URL) throws {
        let files = FileManager.default
        let folder = url.deletingLastPathComponent().resolvingSymlinksInPath()
        var relationship: FileManager.URLRelationship = .other
        try files.getRelationship(&relationship, ofDirectoryAt: storage, toItemAt: folder)
        if relationship != .other {
            throw NSError(domain: "Papercheck.Save", code: 1,
                          userInfo: [NSLocalizedDescriptionKey: "请选择审稿数据目录以外的位置。"])
        }
        if files.fileExists(atPath: url.path) || (try? files.destinationOfSymbolicLink(atPath: url.path)) != nil {
            throw NSError(domain: "Papercheck.Save", code: 2,
                          userInfo: [NSLocalizedDescriptionKey: "已有同名文件，请另选名称。"])
        }
    }

    func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
        guard active === download else { return }
        clearDownload()
        message("error", "文件生成失败，清单仍可导出。")
    }

    private func clearDownload() {
        active?.delegate = nil
        active = nil
        if let file = staging { try? FileManager.default.removeItem(at: file.deletingLastPathComponent()) }
        staging = nil
    }

    private func message(_ level: String, _ text: String) {
        webView.callAsyncJavaScript("showMessage(level, text)",
                                    arguments: ["level": level, "text": text],
                                    in: nil, in: .page, completionHandler: nil)
    }
}

enum ReviewPermission: String { case unknown, granted, denied, unavailable }

@MainActor
protocol ReviewNotifications: AnyObject {
    func permission() async -> ReviewPermission
    func authorize() async -> ReviewPermission
    func post(_ request: UNNotificationRequest) async throws
    func clear(_ id: String)
    func openSettings() -> Bool
}

/// Native polling stays alive when WebKit throttles a hidden page. The server
/// owns the atomic claim shared with the page and the independent unread flag.
@MainActor
final class ReviewMonitor {
    private let page: ReviewPage
    private let api: ReviewActivityClient
    private let notifications: ReviewNotifications
    private let foreground: () -> Bool
    private var permission = ReviewPermission.unknown
    private var deliveryFailed = false
    private var asked = false
    private var pendingOpen: String?
    private var posting: String?
    private var timer: Task<Void, Never>?
    private var polling: Task<Void, Never>?
    private var dirty = false
    private var inspectPermission = false
    private var askPermission = false
    private var preferenceRevision = 0

    init(page: ReviewPage, api: ReviewActivityClient, notifications: ReviewNotifications,
         foreground: @escaping () -> Bool) {
        self.page = page
        self.api = api
        self.notifications = notifications
        self.foreground = foreground
        page.enableActivity { [weak self] action, id in self?.handle(action, id) }
        timer = Task { [weak self] in
            while !Task.isCancelled {
                do { try await Task.sleep(for: .seconds(3)) } catch { return }
                guard let self else { return }
                if !self.foreground() { self.poll() }
            }
        }
    }

    func stop() {
        timer?.cancel()
        polling?.cancel()
        api.close()
    }

    func focusChanged() {
        report()
        poll(inspect: foreground())
    }

    func open(_ id: String) {
        guard ReviewActivity.Notice.valid(id) else { return }
        pendingOpen = id
        guard page.activityReady else { return }
        pendingOpen = nil
        Task { [weak self] in
            guard let self else { return }
            if !(await page.openNotice(id)), !page.activityReady { pendingOpen = id }
        }
    }

    private func report() {
        let visible = deliveryFailed && permission == .granted ? ReviewPermission.unavailable : permission
        page.updateActivity(permission: visible.rawValue, front: foreground())
    }

    private func handle(_ action: ReviewPage.ActivityAction, _ id: String?) {
        switch action {
        case .ready:
            focusChanged()
            if let pendingOpen { open(pendingOpen) }
        case .started, .requestPermission:
            poll(inspect: true, ask: foreground() && (!asked || action == .requestPermission))
        case .preferences:
            preferenceRevision += 1
            poll(inspect: true)
        case .settings:
            if foreground(), !notifications.openSettings() { permission = .unavailable; report() }
        case .read:
            guard let id else { return }
            if posting == id { posting = nil }
            notifications.clear(id)
        }
    }

    // Coalesce wake/activation/permission events without dropping a user action
    // received while an earlier snapshot is in flight.
    private func poll(inspect: Bool = false, ask: Bool = false) {
        dirty = true
        inspectPermission = inspectPermission || inspect
        askPermission = askPermission || ask
        guard polling == nil else { return }
        polling = Task { [weak self] in
            guard let self else { return }
            defer { polling = nil }
            while dirty && !Task.isCancelled {
                let inspect = inspectPermission, ask = askPermission
                dirty = false
                inspectPermission = false
                askPermission = false
                await synchronize(inspect: inspect, ask: ask)
            }
        }
    }

    private func synchronize(inspect: Bool, ask: Bool) async {
        let revision = preferenceRevision
        if inspect {
            permission = await notifications.permission()
            report()
        }
        guard !Task.isCancelled, let activity = try? await api.snapshot(),
              revision == preferenceRevision, activity.notifyOnFinish else { return }
        if ask, permission == .unknown, foreground(), !Task.isCancelled {
            asked = true
            permission = await notifications.authorize()
            report()
        }
        guard !foreground(), activity.unread.contains(where: { !$0.claimed && $0.body != nil }) else { return }
        if !inspect {
            let current = await notifications.permission()
            if current != permission { permission = current; report() }
        }
        guard permission == .granted else { return }
        for notice in activity.unread where !notice.claimed {
            guard let body = notice.body else { continue }
            guard !Task.isCancelled, !foreground(), revision == preferenceRevision else { return }
            let id = notice.eventId
            posting = id
            defer { posting = nil }
            guard (try? await api.claim(notice)) == true, posting == id,
                  !Task.isCancelled, !foreground(), revision == preferenceRevision else { continue }
            let content = UNMutableNotificationContent()
            content.title = "文档自查"
            content.body = body
            content.sound = nil
            do {
                try await notifications.post(UNNotificationRequest(identifier: id, content: content, trigger: nil))
                if deliveryFailed { deliveryFailed = false; report() }
                if posting != id { notifications.clear(id) }
            } catch {
                // A claim never marks the record read. Leave it in the workbench
                // on denial, a signing error or an unavailable notification service.
                deliveryFailed = true
                report()
                return
            }
        }
    }
}

@MainActor
struct ReviewExit {
    enum Choice: String {
        case minimize = "最小化并继续", pause = "暂停后退出", cancel = "取消", wait = "继续等待", quit = "直接退出"
    }

    enum State: Equatable {
        case idle, exporting, submitting, saving, waiting, unconfirmed
        case review(ReviewActivity.Job)

        func choices(closingWindow: Bool) -> [Choice] {
            switch self {
            case .idle: return []
            case .review: return closingWindow ? [.minimize, .pause, .cancel] : [.pause, .cancel, .quit]
            default: return closingWindow ? [.minimize, .cancel] : [.wait, .quit]
            }
        }

        var explanation: String {
            switch self {
            case .idle: return ""
            case .exporting: return "正在导出清单，请等待文件保存完成。"
            case .submitting: return "正在准备文档，请等待本机服务确认接收。"
            case .saving: return "正在汇总并保存清单，请等待保存完成。"
            case .waiting: return "正在确认本轮审查状态，请稍候。"
            case .unconfirmed: return "暂时无法确认任务状态，请等待本机服务恢复连接。"
            case .review: return "暂停后退出会等待已发出的检查结束，并保存进度。"
            }
        }
    }

    let page: ReviewPage
    let api: ReviewActivityClient

    func state() async -> State {
        let snapshot = try? await api.snapshot()
        let busy = await page.busy()
        if page.isSaving || busy?.exporting == true { return .exporting }
        if busy?.submitting == true { return .submitting }
        if !page.initializedActivity && snapshot?.active.isEmpty == true { return .idle }
        guard let snapshot, let busy else { return .unconfirmed }
        if snapshot.active.isEmpty { return busy.active ? .waiting : .idle }
        if snapshot.active.contains(where: { $0.status == "aggregating" }) { return .saving }
        guard snapshot.active.count == 1, let job = snapshot.active.first, job.canPause else { return .waiting }
        return .review(job)
    }

    // 202 acknowledges an intent. Only disappearance from the service's active
    // ledger after persistence, followed by an idle page, allows termination.
    func pauseAndWait(_ expected: ReviewActivity.Job) async -> Bool {
        guard case .review(let job) = await state(), job.matches(expected), !Task.isCancelled else { return false }
        if job.progress?.pauseRequested != true {
            guard (try? await api.pauseForExit(job)) == true else { return false }
            page.refreshActivity()
        }
        var saved = false
        while !Task.isCancelled {
            guard let snapshot = try? await api.snapshot(), !page.isSaving else { return false }
            if snapshot.active.isEmpty {
                if !saved { saved = true; page.refreshActivity() }
                guard let busy = await page.busy(), !busy.exporting, !busy.submitting else { return false }
                if !busy.active { return !Task.isCancelled }
            } else if saved || snapshot.active.count != 1 || !snapshot.active[0].matches(job) {
                return false
            }
            do { try await Task.sleep(for: .milliseconds(500)) } catch { return false }
        }
        return false
    }
}
