// Built separately from the app. No visible windows, user data, fixed ports or credentials.
import AppKit
import WebKit

@MainActor
private final class TestPage: ReviewPage {
    var work: URL!
    var selected = 0
    var saved = [String]()
    var cancel = true
    var forcedDestination: URL?
    var rejectedNavigation = false

    override func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                          decisionHandler: @escaping @MainActor (WKNavigationActionPolicy) -> Void) {
        super.webView(webView, decidePolicyFor: action) { policy in
            if action.request.url?.host == "localhost" { self.rejectedNavigation = policy == .cancel }
            decisionHandler(policy)
        }
    }

    override func selectMaterials(directory: Bool, multiple: Bool, _ completed: @escaping ([URL]?) -> Void) {
        selected += 1
        completed([work.appendingPathComponent(selected == 1 ? "合成稿 甲.docx" : "合成稿 乙.pdf")])
    }

    override func selectDestination(name: String, ext: String, completed: @escaping (URL?) -> Void) {
        if cancel {
            cancel = false
            completed(nil)
            return
        }
        if let forcedDestination { completed(forcedDestination); return }
        saved.append(name)
        completed(work.appendingPathComponent("report." + ext))
    }
}

@main
@MainActor
private final class Smoke: NSObject, NSApplicationDelegate {
    let service = ReviewService()
    let collision = ReviewService()
    var window: NSWindow!
    var page: TestPage!
    let work = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)

    static func main() {
        umask(0o077)
        let app = NSApplication.shared
        let smoke = Smoke()
        app.delegate = smoke
        app.setActivationPolicy(.prohibited)
        withExtendedLifetime(smoke) { app.run() }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        guard work.path.hasPrefix("/private/tmp/"), work.lastPathComponent.hasPrefix("papercheck-smoke."),
              FileManager.default.homeDirectoryForCurrentUser.resolvingSymlinksInPath().path ==
                work.appendingPathComponent("home").resolvingSymlinksInPath().path,
              CommandLine.arguments.count == 3, let port = UInt16(CommandLine.arguments[2]),
              port > 0, port != 8765 else {
            finish("expected isolated temporary workspace")
        }
        Task {
            try? await Task.sleep(for: .seconds(60))
            finish("verification timeout")
        }
        service.start(in: work, port: 0) { url in
            guard url.port != 8765 else { self.finish("expected an ephemeral service port") }
            self.collision.start(in: self.work, port: UInt16(url.port!)) { _ in
                self.finish("duplicate port was accepted")
            } failed: { issue in
                guard issue.contains("已占用"), self.service.isRunning else { self.finish(issue) }
                print("PASS  owned service, random loopback port, collision isolation")
                Task { await self.verify(url, port: port) }
            }
        } failed: { self.finish($0) }
    }

    private func verify(_ url: URL, port: UInt16) async {
        page = TestPage(origin: url, workspace: work)
        page.work = work
        page.onFailure = { self.finish($0) }
        let view = page.webView
        window = NSWindow(contentRect: view.frame, styleMask: [.borderless], backing: .buffered, defer: false)
        window.contentView = view
        guard !window.isVisible, !view.configuration.websiteDataStore.isPersistent,
              !page.localBlob(URL(string: "blob:http://localhost:\(url.port!)/\(UUID())")) else {
            finish("window, origin or persistence policy")
        }
        page.load(session: service.session)
        await expect("本机服务", """
          $('service-state').textContent.includes('已连接') && $('settings-overlay').hidden &&
          $('model-state-text').textContent.includes('未配置') && !state.modelConfigId
          """)
        // This harness has no visible window. Exercise the foreground flow without
        // displaying a window or asking the OS for notification privileges.
        do {
            _ = try await view.evaluateJavaScript("""
                Object.defineProperty(document,"hidden",{get:()=>false});
                document.dispatchEvent(new Event("visibilitychange"))
                """)
        } catch { finish("simulate foreground visibility") }
        print("PASS  offscreen nonpersistent WebKit page and service connection, simulated foreground")
        await expect("首次引导", """
          !$('tour-layer').hidden && $('tour-card').offsetWidth > 0 && !$('tour-skip').disabled &&
          $('tour-skip').offsetWidth > 0 && $('settings-overlay').hidden && !pendingFile
          """)
        await click("tour-skip")
        await expect("跳过并保存引导偏好", """
          $('tour-layer').hidden && !state.modelConfigId && \(traffic(0)) &&
          performance.getEntriesByType('resource').some(e =>
            new URL(e.name).pathname === '/api/reviews/activity/preferences')
          """)
        guard page.selected == 0, page.cancel, page.saved.isEmpty, !page.isSaving else {
            finish("tour opened a file or save panel")
        }
        print("PASS  first-use tour skipped through the visible button before selection or submission")
        await stage("合成稿 甲.docx", previous: 0)
        await click("btn-start-review")
        await expect("未配置时引导", """
          !$('settings-overlay').hidden && !$('btn-new-model').disabled && !$('cfg-endpoint').disabled &&
          !state.modelConfigId && \(traffic(0))
          """)
        await click("btn-new-model")
        do {
            _ = try await view.evaluateJavaScript("""
              (() => {
                $('cfg-endpoint').value = 'http://127.0.0.1:\(port)/v1';
                $('cfg-model').value = 'desktop-smoke';
                $('cfg-key').value = '';
                $('cfg-remember').checked = false;
                for (const id of ['cfg-endpoint', 'cfg-model', 'cfg-key']) {
                  $(id).dispatchEvent(new Event('input', {bubbles: true}));
                }
              })()
              """)
        } catch { finish("custom model setup") }
        await click("btn-save-settings")
        await expect("配置后等待明确启动", """
          $('settings-overlay').hidden && $('model-state-text').textContent.includes('desktop-smoke') &&
          $('pending-name').textContent.includes('合成稿 甲.docx') && !state.submitting && \(traffic(0))
          """)
        await start("合成稿 甲.docx", total: 1)
        guard page.selected == 1 else { finish("file picker dispatch") }
        print("PASS  unconfigured DOCX selection, keyless setup, explicit upload and strict rules plus AI review")
        for (button, status) in [("excel", "已取消保存"), ("excel", "已保存"), ("word", "已保存")] {
            _ = try? await view.evaluateJavaScript("document.getElementById('message').textContent = ''")
            await click("btn-export-" + button)
            await click("btn-export-confirm")
            await expect("保存回执 " + button, "document.getElementById('message').textContent.startsWith('\(status)')")
        }
        guard page.saved.count == 2, page.saved[0].hasSuffix(".xlsx"), page.saved[1].hasSuffix(".docx"),
              page.saved.allSatisfy({ $0.hasPrefix("合成稿 甲") }) else {
            finish("download filenames " + page.saved.joined(separator: ", "))
        }
        print("PASS  native blob downloads, cancel, Unicode filenames, XLSX and DOCX")
        for (path, expected) in [("合成稿 甲.docx", "已有同名文件"),
                                ("existing.docx", "已有同名文件"),
                                ("link.docx", "已有同名文件"),
                                ("papercheck/data-user/projects/review.docx", "请选择审稿数据目录以外")] {
            _ = try? await view.evaluateJavaScript("document.getElementById('message').textContent = ''")
            page.forcedDestination = work.appendingPathComponent(path)
            await click("btn-export-word")
            await click("btn-export-confirm")
            await expect("导出保护", "document.getElementById('message').textContent.startsWith('\(expected)')")
        }
        print("PASS  existing original and review data directory protection")
        await click("btn-review-another")
        await stage("合成稿 乙.pdf", previous: 1)
        await start("合成稿 乙.pdf", total: 2)
        guard page.selected == 2 else { finish("PDF picker dispatch") }
        print("PASS  PDF picker callback, explicit start with selected AI and strict results")
        let other = URL(string: "http://localhost:\(url.port!)/")!
        view.load(URLRequest(url: other))
        for _ in 0..<40 where !page.rejectedNavigation { try? await Task.sleep(for: .milliseconds(50)) }
        guard page.rejectedNavigation, view.url == url else { finish("cross-origin navigation") }
        print("PASS  blocked different origin on the same loopback port")
        finish(nil)
    }

    private func traffic(_ count: Int) -> String {
        """
        ['upload', 'start'].every(action => performance.getEntriesByType('resource').filter(e =>
          new URL(e.name).pathname === '/api/reviews/' + action).length === \(count))
        """
    }

    private func stage(_ name: String, previous: Int) async {
        await click("btn-choose-file")
        await expect("窗口暂存 " + name, """
          $('pending-name').textContent.includes('\(name)') && !state.submitting &&
          $('settings-overlay').hidden && !$('btn-start-review').disabled && \(traffic(previous))
          """)
    }

    private func start(_ name: String, total: Int) async {
        await click("btn-start-review")
        await expect("严格档审查 " + name, """
          !$('results-panel').hidden && $('results-file').textContent === '\(name)' &&
          !$('btn-export-word').disabled && state.currentTier === 'strict' && $('tier-select').value === 'strict' &&
          $('review-mode').textContent.includes('AI') && $('review-mode').textContent.includes('desktop-smoke') &&
          \(traffic(total))
          """)
    }

    private func click(_ id: String) async {
        do { _ = try await page.webView.evaluateJavaScript("document.getElementById('\(id)').click()") }
        catch { finish("button " + id) }
    }

    private func expect(_ label: String, _ condition: String) async {
        for _ in 0..<160 {
            if (try? await page.webView.evaluateJavaScript(condition)) as? Bool == true { return }
            try? await Task.sleep(for: .milliseconds(75))
        }
        let status = try? await page.webView.evaluateJavaScript(
            "['service-state','message','model-state-text','settings-error','pending-name','review-mode','export-status','status-detail'].map(id => document.getElementById(id)?.textContent).join(' | ')")
        finish(label + " timeout, picker=\(page.selected), status=\(status as? String ?? "n/a")")
    }

    private func finish(_ reason: String?) -> Never {
        page?.close()
        collision.stop()
        service.stop()
        if let reason {
            print("FAIL  " + reason)
            exit(1)
        }
        print("PASS  owned subprocess exit")
        exit(0)
    }
}
