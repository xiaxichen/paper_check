// Keep the production WKWebView, local service and WKDownload implementation.
// Replace native panel decisions only. This host never orders a window on screen.
import AppKit
import WebKit

@MainActor
private final class ABCPage: ReviewPage {
    var destination: ((URL?) -> Void)?
    var proposed: [(String, String)] = []
    var stagingFiles: [URL] = []

    override func download(_ download: WKDownload, decideDestinationUsing response: URLResponse,
                           suggestedFilename: String, completionHandler: @escaping @MainActor (URL?) -> Void) {
        super.download(download, decideDestinationUsing: response, suggestedFilename: suggestedFilename) { url in
            if let url { self.stagingFiles.append(url) }
            completionHandler(url)
        }
    }

    override func selectDestination(name: String, ext: String, completed: @escaping (URL?) -> Void) {
        proposed.append((name, ext))
        destination = completed
    }

    override func pickWorkspace(_ completed: @escaping (URL?) -> Void) { completed(nil) }

    override func selectMaterials(directory: Bool, multiple: Bool, _ completed: @escaping ([URL]?) -> Void) {
        completed(nil)
    }
}

private struct Fixture: Decodable {
    let versions: [String]
    let groupIds: [String]
}

@main
@MainActor
private final class VerifyABC: NSObject, NSApplicationDelegate {
    private let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
    private let service = ReviewService()
    private var page: ABCPage!
    private var window: NSWindow!
    private var fixture: Fixture!

    static func main() {
        umask(0o077)
        let app = NSApplication.shared
        let host = VerifyABC()
        app.delegate = host
        app.setActivationPolicy(.prohibited)
        withExtendedLifetime(host) { app.run() }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        let files = FileManager.default
        guard root.path.hasPrefix("/private/tmp/papercheck-abc.") else { finish("fixture path") }
        guard files.homeDirectoryForCurrentUser.resolvingSymlinksInPath().path ==
              root.appendingPathComponent("home").resolvingSymlinksInPath().path else { finish("HOME isolation") }
        // Outside a sandbox Foundation can choose Darwin's per-user temp root
        // even with TMPDIR set. Track only UUIDs received from our own downloads.
        let requested = root.appendingPathComponent("tmp").resolvingSymlinksInPath().path
        let actual = files.temporaryDirectory.resolvingSymlinksInPath().path
        guard ProcessInfo.processInfo.environment["TMPDIR"] == root.path + "/tmp/",
              actual == requested || ((actual.hasPrefix("/private/var/folders/") || actual.hasPrefix("/var/folders/"))
                                      && actual.hasSuffix("/T")) else { finish("TMPDIR isolation") }
        guard let data = try? Data(contentsOf: root.appendingPathComponent("fixture.json")),
              let saved = try? JSONDecoder().decode(Fixture.self, from: data),
              saved.versions.count == 2, saved.groupIds.count == 2,
              (saved.versions + saved.groupIds).allSatisfy({ $0.allSatisfy { $0.isHexDigit || $0.isLetter || $0 == "-" } })
        else { finish("fixture ids") }
        fixture = saved
        Task { try? await Task.sleep(for: .seconds(95)); finish("timeout") }
        Task { await run() }
    }

    private func finish(_ error: String? = nil) -> Never {
        page?.close()
        window?.contentView = nil
        service.stop()
        if let error {
            print("FAIL " + error.replacingOccurrences(of: root.path, with: "<fixture>"))
            exit(1)
        }
        exit(0)
    }

    private func expect(_ js: String) async {
        for _ in 0..<180 {
            if (try? await page.webView.evaluateJavaScript(js)) as? Bool == true { return }
            try? await Task.sleep(for: .milliseconds(60))
        }
        let detail = try? await page.webView.evaluateJavaScript("""
            ['service-state','message','comparison-error','comparison-fallback','comparison-download-status',
             'round-diff-error','round-diff-fallback','round-diff-path','round-diff-location','history-source-note']
             .map(id => document.getElementById(id)?.textContent || '').join(' | ')
            """)
        finish("timeout \(js) \(detail as? String ?? "")")
    }

    private func script(_ js: String) async {
        do { _ = try await page.webView.evaluateJavaScript(js + ";true") }
        catch { finish("interaction " + error.localizedDescription) }
    }

    private func click(_ selector: String, index: Int = 0) async {
        let element = "document.querySelectorAll('\(selector)')[\(index)]"
        await expect("!!\(element)?.getClientRects().length && !\(element).disabled && !\(element).closest('[inert]')")
        await script("\(element).scrollIntoView({block:'nearest'}); \(element).click()")
    }

    private func search(_ id: String, _ value: String) async {
        await script("$('\(id)').value='\(value)'; $('\(id)').dispatchEvent(new Event('input',{bubbles:true}))")
    }

    private func screenshot(_ name: String) async {
        try? await Task.sleep(for: .milliseconds(280))
        guard !window.isVisible else { finish("visible window") }
        do {
            let config = WKSnapshotConfiguration()
            config.rect = page.webView.bounds
            config.snapshotWidth = 1280
            let image = try await page.webView.takeSnapshot(configuration: config)
            guard let data = image.tiffRepresentation, let bitmap = NSBitmapImageRep(data: data),
                  let png = bitmap.representation(using: .png, properties: [:]) else { finish("snapshot data") }
            try png.write(to: root.appendingPathComponent("proof/\(name).png"))
        } catch { finish("snapshot " + name) }
    }

    private func load() async {
        let runtime: ReviewRuntime
        if CommandLine.arguments.count == 3 {
            let bundle = URL(fileURLWithPath: CommandLine.arguments[2], isDirectory: true)
            guard bundle.path == root.path + "/Trial.app" else { finish("temporary bundle required") }
            runtime = ReviewRuntime(bundle: bundle, support: root.appendingPathComponent("support"))
        } else {
            runtime = ReviewRuntime(workspace: root)
        }
        let origin: URL = await withCheckedContinuation { done in
            service.start(runtime: runtime, port: 0) { done.resume(returning: $0) }
                failed: { _ in self.finish("service boot") }
        }
        guard let port = origin.port, port > 0, port != 8765, origin.host == "127.0.0.1" else { finish("origin") }
        page = ABCPage(origin: origin, runtime: runtime)
        page.onFailure = { [weak self] message in self?.finish(message) }
        page.enableActivity { [weak self] action, _ in
            if action == .ready { self?.page.updateActivity(permission: "unavailable", front: false) }
        }
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1280, height: 900),
                          styleMask: [.borderless], backing: .buffered, defer: false)
        window.contentView = page.webView
        ReviewWindow.prepare(page.webView, in: window)
        guard !window.isVisible, !page.webView.configuration.websiteDataStore.isPersistent else { finish("session") }
        page.load(session: service.session)
        await expect("""
            $('service-state').textContent.includes('已连接') && !state.modelConfigId &&
            state.projectId==='abc' && ProjectDirectory.count()===4 && $('tour-layer').hidden
            """)
        print("PASS 隐藏的非持久 WKWebView 从独立随机端口重开项目，四份材料可用")
    }

    private func choose() async {
        await click("#btn-current-materials")
        await expect("pendingFile?.materials?.catalog===true && !state.submitting")
        await click("#btn-material-match")
        await expect("!$('comparison-choice').hidden && !$('comparison-enable').checked && $('comparison-setup').hidden")
        await click("#comparison-enable")
        await expect("document.querySelectorAll('#comparison-options input').length===3")
        await click("#comparison-options input[value$=\"/临床报告.docx\"]")
        await expect("$('btn-start-review').disabled && $('comparison-hint').textContent.includes('再选 1')")
        await click("#comparison-options input[value$=\"/试验报告.docx\"]")
        await expect("""
            !$('btn-start-review').disabled && $('comparison-count').textContent.includes('2 / 3') &&
            $('comparison-omitted').textContent.includes('临床试验报告.docx')
            """)
        await click("#comparison-omitted summary")
        await screenshot("01-互查范围")
        await click("#comparison-disable")
        await expect("!$('comparison-enable').checked && $('comparison-setup').hidden")
        await click("#btn-remove-file")
        await expect("!pendingFile && !state.submitting")
        print("PASS 互查默认关闭，单选时阻止启动，三选二列出余稿，关闭后释放预览")
    }

    private func comparison() async {
        await click("#btn-history-home")
        await expect("""
            document.querySelectorAll('#history-list .history-item').length===6 &&
            document.querySelectorAll('#history-list .comparison-link').length===4
            """)
        await click("#history-list .comparison-link", index: 3)
        await expect("""
            $('comparison-dialog').open && !$('comparison-results').hidden &&
            $('comparison-members').textContent.includes('\(fixture.groupIds[0])') &&
            $('comparison-archive').textContent.includes('已归档') && $('comparison-list').children.length===2
            """)
        await screenshot("02-互查清单")
        await search("comparison-search", "118")
        await expect("$('comparison-list').children.length===1 && $('comparison-export-note').textContent.includes('全部 2 条')")
        await click("#comparison-list .comparison-ref")
        await expect("""
            $('comparison-evidence').open && $('comparison-fallback').textContent.includes('已核对') &&
            $('comparison-evidence-path').textContent.endsWith('/临床报告.docx') &&
            $('comparison-original').textContent.includes('118') && $('comparison-previous').disabled
            """)
        await click("#comparison-next")
        await expect("""
            $('comparison-fallback').textContent.includes('已核对') &&
            $('comparison-evidence-path').textContent.endsWith('/试验报告.docx') &&
            $('comparison-original').textContent.includes('108') && $('comparison-next').disabled
            """)
        await screenshot("03-跨稿原文")
        await click("#comparison-evidence-close")
        print("PASS 从六条历史记录打开首轮互查，两个冲突筛至一条，分别核对 118 例和 108 例原文")
    }

    private func download(_ ext: String, cancel: Bool = false) async {
        let oldCount = page.proposed.count
        await click("#comparison-" + ext)
        for _ in 0..<180 {
            if page.destination != nil { break }
            try? await Task.sleep(for: .milliseconds(60))
        }
        guard let complete = page.destination, page.isSaving, page.proposed.count == oldCount + 1,
              let (name, kind) = page.proposed.last, kind == ext, name.hasSuffix("." + ext),
              page.workFolder?.resolvingSymlinksInPath().path ==
              root.appendingPathComponent("合成试验项目").resolvingSymlinksInPath().path
        else { finish("WKDownload \(ext) did not reach the save panel") }
        let files = FileManager.default
        guard page.stagingFiles.count == oldCount + 1, let staged = page.stagingFiles.last,
              staged.lastPathComponent == "review." + ext else { finish("missing WKDownload staging") }
        let folder = staged.deletingLastPathComponent()
        guard UUID(uuidString: folder.lastPathComponent) != nil,
              folder.deletingLastPathComponent().path == files.temporaryDirectory.path,
              let attributes = try? files.attributesOfItem(atPath: folder.path),
              attributes[.posixPermissions] as? Int == 0o700, files.fileExists(atPath: staged.path)
        else { finish("private WKDownload staging") }
        let path = root.appendingPathComponent("downloads/互查." + ext)
        page.destination = nil
        complete(cancel ? nil : path)
        let message = cancel ? "已取消保存" : "已保存「互查." + ext + "」"
        await expect("$('message').textContent.includes('\(message)') && $('comparison-dialog').open")
        guard !page.isSaving, !files.fileExists(atPath: folder.path), files.fileExists(atPath: path.path) == !cancel
        else { finish("WKDownload \(ext) result") }
    }

    private func rounds(group: Bool) async {
        await click(group ? "#comparison-round-diff" : "#history-list .round-diff-link")
        let title = group ? "跨轮互查追踪" : "跨轮问题追踪"
        let ids = group ? fixture.groupIds : fixture.versions
        await expect("""
            $('round-diff-dialog').open && $('round-diff-title').textContent==='\(title)' &&
            $('round-diff-before').selectedIndex===0 && $('round-diff-after').selectedIndex===1 &&
            $('round-diff-versions').textContent.includes('\(ids[0])') &&
            $('round-diff-versions').textContent.includes('\(ids[1])')
            """)
        await click("#round-diff-run")
        let labels = group ? ["仍存在", "已解决"] : ["本次未核实", "证据变化", "仍存在", "新增", "已解决"]
        await expect("""
            !$('round-diff-results').hidden && $('round-diff-error').hidden &&
            $('round-diff-list').children.length===\(labels.count)
            """)
        await screenshot(group ? "05-同组跨轮" : "06-五种状态")
        for label in labels {
            await click("#round-diff-filters [data-state=\"\(label)\"]")
            await expect("""
                $('round-diff-list').children.length===1 &&
                $('round-diff-list').firstElementChild.dataset.state==='\(label)'
                """)
        }
        await expect("document.querySelectorAll('#round-diff-list .round-diff-ref').length===4")
        let files = group ? ["项目资料/项目材料/临床报告.docx", "项目资料/项目材料/试验报告.docx",
                             "项目资料/修订版 2/项目材料/试验报告.docx", "项目资料/项目材料/临床报告.docx"] :
                            ["项目资料/临床试验报告.docx", "项目资料/附表.xlsx",
                             "项目资料/临床试验报告.docx", "项目资料/修订版 2/附表.xlsx"]
        for index in 0..<4 {
            await click(index == 0 ? "#round-diff-list .round-diff-ref" : "#round-diff-next")
            let side = index < 2 ? "前轮" : "后轮"
            let value = index == 1 ? "108" : "118"
            await expect("""
                $('round-diff-evidence').open && $('round-diff-fallback').textContent==='已核对\(side)原文位置' &&
                $('round-diff-evidence-title').textContent.includes('\(index + 1) / 4') &&
                $('round-diff-original').textContent.includes('\(value)') &&
                $('round-diff-path').textContent==='\(files[index])' &&
                $('round-diff-previous').disabled===\(index == 0) && $('round-diff-next').disabled===\(index == 3)
                """)
            if !group {
                await expect("$('round-diff-version').textContent.includes('\(ids[index / 2])')")
                if index % 2 == 1 {
                    await expect("""
                        $('round-diff-location').textContent==='入组统计!B2' &&
                        $('round-diff-original').textContent.includes('纳入人数（例）=\(value)')
                        """)
                    await screenshot(index == 1 ? "07-前轮单元格" : "08-后轮单元格")
                }
            }
        }
        await click("#round-diff-evidence-close")
        await click("#round-diff-close")
        await expect("!$('round-diff-dialog').open && !$('round-diff-evidence').open")
        if group {
            await expect("$('comparison-dialog').open && $('comparison-search').value==='118'")
            print("PASS 同组主稿换序后，一条仍存在、一条已解决，前后四处原文均定位到对应稿件")
        } else {
            print("PASS 单稿跨轮五个状态各一条，前后四处证据对应原版及修订版，入组统计 B2 从 108 改为 118")
        }
    }

    private func run() async {
        await load()
        await choose()
        await comparison()
        await download("xlsx", cancel: true)
        await download("xlsx")
        await download("docx")
        await screenshot("04-筛选导出")
        print("PASS WKDownload 取消后重试，Excel 和 Word 均进入原生保存流程并成功发布")
        await rounds(group: true)
        await click("#comparison-close")
        await search("history-search", "临床试验报告.docx")
        await expect("document.querySelectorAll('#history-list .round-diff-link').length===2")
        await rounds(group: false)
        await expect("""
            !state.modelConfigId && !state.submitting && !state.currentTask &&
            performance.getEntriesByType('resource').every(e=>{
                const url=new URL(e.name);
                return url.origin===location.origin && (!url.pathname.startsWith('/api/model/') ||
                    url.pathname==='/api/model/profiles') && !['/api/reviews/materials','/api/reviews/start',
                    '/api/reviews/upload','/api/reviews'].includes(url.pathname);
            })
            """)
        guard !window.isVisible, !page.isSaving, page.proposed.count == 3 else { finish("final state") }
        print("PASS 隐藏窗口保持在本机服务，回看期间未发起新审查或模型请求")
        finish()
    }
}
