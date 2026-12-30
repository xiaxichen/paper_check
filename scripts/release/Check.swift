// QA-only host for the same Service.swift and ReviewPage.swift used by the signed app.
// Only native picker/save panel decisions are stubbed. All requests originate in real WebKit.
import AppKit
import WebKit

@MainActor
private final class CheckPage: ReviewPage {
    var input: URL?
    var destination: URL?

    override func selectMaterials(directory: Bool, multiple: Bool, _ completion: @escaping ([URL]?) -> Void) {
        completion(input.map { [$0] })
    }

    override func selectDestination(name: String, ext: String, completed: @escaping (URL?) -> Void) {
        completed(destination)
    }
}

@main
@MainActor
private final class Check: NSObject, NSApplicationDelegate {
    let service = ReviewService()
    let collision = ReviewService()
    let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
    let bundle = URL(fileURLWithPath: CommandLine.arguments[2], isDirectory: true)
    let phase = CommandLine.arguments[3]
    let support = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
    var window: NSWindow!
    var page: CheckPage!
    var proof: URL { root.appendingPathComponent("proof") }
    var runtime: ReviewRuntime { ReviewRuntime(bundle: bundle, support: support) }
    var token = ""
    private var starts = 0

    static func main() {
        umask(0o077)
        let app = NSApplication.shared
        let check = Check()
        app.delegate = check
        app.setActivationPolicy(.prohibited)
        withExtendedLifetime(check) { app.run() }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        let isolated = root.resolvingSymlinksInPath().path
        guard root.path.hasPrefix("/private/tmp/papercheck-install."),
              support.resolvingSymlinksInPath().path == isolated + "/home/Library/Application Support",
              bundle.resolvingSymlinksInPath().path.hasPrefix(isolated + "/home/Applications/") else {
            finish("isolation guard")
        }
        if phase == "isolation" {
            let alternate = root.appendingPathComponent("invalid-support")
            let guarded = ReviewRuntime(bundle: bundle, support: alternate)
            do {
                try FileManager.default.createDirectory(at: alternate, withIntermediateDirectories: false)
                try FileManager.default.createSymbolicLink(at: guarded.storage, withDestinationURL: support)
            } catch { finish("create test link") }
            do {
                try guarded.prepareStorage()
                finish("symlink accepted as private store")
            } catch {}
            print("PASS  isolated Application Support and installation directories")
            exit(0)
        }
        if phase == "quit" {
            guard let pid = Int32(CommandLine.arguments[4]),
                  let own = NSRunningApplication(processIdentifier: pid),
                  own.bundleURL?.resolvingSymlinksInPath() == bundle.resolvingSymlinksInPath(),
                  own.terminate() else { finish("quit request") }
            exit(0)
        }
        token = String(decoding: FileHandle.standardInput.readDataToEndOfFile(), as: UTF8.self)
        guard !token.isEmpty else { finish("missing synthetic marker") }
        Task {
            try? await Task.sleep(for: .seconds(145))
            finish("verification timeout")
        }
        service.start(runtime: runtime, port: 0) { url in
            guard url.port != 8765 else { self.finish("expected an ephemeral service port") }
            self.collision.start(runtime: self.runtime, port: UInt16(url.port!)) { _ in
                self.finish("occupied loopback port reopened")
            } failed: { error in
                guard error.contains("已占用"), self.service.isRunning else { self.finish("port isolation") }
                print("PASS  owned loopback service and port collision protection")
                Task { await self.verify(url) }
            }
        } failed: { self.finish($0) }
    }

    private func verify(_ url: URL) async {
        page = CheckPage(origin: url, runtime: runtime)
        page.onFailure = { self.finish($0) }
        let view = page.webView
        window = NSWindow(contentRect: view.frame, styleMask: [.borderless], backing: .buffered, defer: false)
        window.contentView = view
        guard !window.isVisible, !view.configuration.websiteDataStore.isPersistent else { finish("WebKit session") }
        page.load(session: service.session)
        let initialModelState = phase == "reopen" ? "已保存，待选用" : "未配置"
        await expect("home", """
          $('service-state').textContent.includes('已连接') && $('settings-overlay').hidden &&
          $('model-state-text').textContent.includes('\(initialModelState)') && !state.modelConfigId &&
          !document.getElementById('cfg-mode')
          """)
        // An offscreen WKWebView stays hidden forever. The first visit must
        // be in front so the user can dismiss the actual onboarding UI.
        await action("""
          performance.setResourceTimingBufferSize(1024);
          window.__papercheckAway = false;
          Object.defineProperty(document,"hidden",{get:()=>window.__papercheckAway});
          document.dispatchEvent(new Event("visibilitychange"))
          """)
        print("PASS  nonpersistent WebKit and no model activated at startup")
        await checkTour()
        if phase == "review" {
            // Keep the original background-completion test intact after onboarding.
            await action("window.__papercheckAway = true; document.dispatchEvent(new Event('visibilitychange'))")
            await stage("合成试验 甲.docx")
            await click("btn-start-review")
            await expect("configuration required", "!$('settings-overlay').hidden && !state.modelConfigId")
            await checkStaged("合成试验 甲.docx")
            print("PASS  unconfigured start opened settings, no submission or uploaded document")
            let base = "http://127.0.0.1:\(CommandLine.arguments[4])"
            await configure("http://example.invalid/v1", rejection: "HTTPS")
            await configure(base + "/denied/v1", rejection: "鉴权")
            await configure(base + "/broken/v1", rejection: "稿件尚未发送")
            await configure(base + "/fallback/v1", testOnly: true)
            await configure(base + "/v1")
            await checkStaged("合成试验 甲.docx")
            print("PASS  model validation kept the selected file pending until explicit start")
        } else {
            await checkSavedModels()
        }
        for (label, filename, excerpt) in [("word", "合成试验 甲.docx", "随机序列"),
                                            ("pdf", "合成试验 乙.pdf", "random sequence")] {
            if phase == "review" {
                if label == "pdf" { await stage(filename) }
                await start(filename)
                if label == "word" {
                    await expect("hidden review has a saved list and remains on status", """
                      document.hidden && state.currentTask?.resultId &&
                      ['completed','partial'].includes(state.currentTask.status) &&
                      $('results-panel').hidden && !$('status-panel').hidden
                      """)
                    await action("window.__papercheckAway = false; document.dispatchEvent(new Event('visibilitychange'))")
                    print("PASS  simulated return of an offscreen WebKit page after background completion")
                }
                await result(filename)
            } else {
                await click("btn-history-home")
                await expect("history", "document.querySelectorAll('.history-item').length === 4")
                await action("[...document.querySelectorAll('.history-item')].find(x => x.querySelector('.hist-name').textContent === '\(filename)').querySelector('button').click()")
                await result(filename)
            }
            await expect("semantic evidence", """
              !!document.querySelector('.source-kind') && $('review-mode').textContent.includes('AI') &&
              $('review-mode').textContent.includes('desktop-check')
              """)
            await record(label)
            await action("document.querySelector('.source-kind').closest('tr').querySelector('.loc-link').click()")
            await expect("two source cards", "!$('evidence-panel').hidden && $('evidence-body').textContent.includes('\(excerpt)') && !!document.querySelector('.evidence-card.is-related')")
            if label == "pdf" {
                await action("document.querySelector('.page-view summary').click()")
                await expect("rendered PDF page", "document.querySelector('.page-view img')?.naturalWidth > 400 && !!document.querySelector('.page-view span')")
            } else {
                await action("document.querySelector('.word-page summary').click()")
                await expect("DOCX fixed preview", "document.querySelector('.word-page[open] .highlight')?.textContent.includes('随机序列')")
            }
            await snapshot(label)
            await click("btn-evidence-close")
            print("PASS  \(phase) \(label): matching source and comparison evidence")
            if phase == "review" && label == "word" {
                await save("word", to: nil, expected: "已取消保存")
                await save("word", to: page.input, expected: "已有同名文件")
                await save("word", to: root.appendingPathComponent("existing.docx"), expected: "已有同名文件")
                await save("word", to: root.appendingPathComponent("link.docx"), expected: "已有同名文件")
                await save("word", to: runtime.storage.appendingPathComponent("projects/review.docx"),
                           expected: "请选择审稿数据目录以外")
                print("PASS  cancellation, original, existing, symlink and Application Support protections")
            }
            for (button, ext) in [("word", "docx"), ("excel", "xlsx")] {
                await save(button, to: proof.appendingPathComponent("\(phase)-\(label).\(ext)"), expected: "已保存")
            }
            print("PASS  \(phase) \(label): XLSX and DOCX downloaded through the native delegates")
            await click("btn-review-another")
        }
        if phase == "review" {
            let base = "http://127.0.0.1:\(CommandLine.arguments[4])"
            await click("btn-open-settings")
            await expect("temporary session", """
              !$('btn-close-settings').disabled && !!document.querySelector('#model-list [data-session]') &&
              $('model-list').textContent.includes('desktop-check') &&
              !document.querySelector('#model-list [data-saved]')
              """)
            await click("btn-close-settings")
            await configure(base + "/unauthorized/v1")
            await failedSubmission("鉴权失败.docx", reason: "401")
            await configure(base + "/reset/v1")
            await failedSubmission("网络中断.docx", reason: "连接失败")
            await configure(base + "/saved/v1", model: "desktop-local-a", remember: true)
            await configure(base + "/second/v1", model: "desktop-local-b", remember: true)
            await checkSavedModels()
            print("PASS  two keyless loopback models saved by explicit choice")
        } else {
            await expect("offline read only", "!state.modelConfigId && " + expectedTraffic)
            print("PASS  offline history reopened with original model names and zero uploads or restarts")
        }
        finish(nil)
    }

    private func checkTour() async {
        if phase == "review" {
            await expect("first-use tour", """
              !$('tour-layer').hidden && $('tour-card').offsetWidth > 0 &&
              !$('tour-skip').disabled && $('tour-skip').offsetWidth > 0
              """)
            await click("tour-skip")
            await expect("skip saved", """
              $('tour-layer').hidden && performance.getEntriesByType('resource').some(e =>
                new URL(e.name).pathname === '/api/reviews/activity/preferences')
              """)
        }
        let seen = try? await page.webView.callAsyncJavaScript("""
            const reply = await Api.getActivity();
            return reply.ok && reply.data.tourSeen === true;
            """, arguments: [:], in: nil, contentWorld: .page)
        guard seen as? Bool == true else { finish("first-use preference persistence") }
        if phase == "reopen" { try? await Task.sleep(for: .milliseconds(1500)) }
        await expect("quiet home after tour", """
          $('tour-layer').hidden && $('settings-overlay').hidden && $('btn-tour').offsetWidth > 0 &&
          !pendingFile && !state.modelConfigId && \(expectedTraffic)
          """)
        print(phase == "review" ? "PASS  first-use skip saved before the background review" :
              "PASS  relocated reinstall retained the skip and manual tour entry")
    }

    private func checkSavedModels() async {
        await click("btn-open-settings")
        await expect("two keyless saved profiles", """
          (() => {
            const rows = [...document.querySelectorAll('#model-list [data-saved]')];
            return !$('btn-close-settings').disabled && rows.length === 2 && ['desktop-local-a', 'desktop-local-b'].every(name =>
              rows.some(row => row.textContent.includes(name) && row.textContent.includes('无需密钥')));
          })()
          """)
        if phase == "reopen" {
            await expect("no session restored", """
              !document.querySelector('#model-list [data-session]') &&
              $('model-state-text').textContent.includes('已保存，待选用') && !state.modelConfigId
              """)
            print("PASS  two saved profiles visible offline after reinstall, temporary entries gone and no implicit activation")
        }
        await click("btn-close-settings")
    }

    private func configure(_ endpoint: String, model: String = "desktop-check", rejection: String? = nil,
                           testOnly: Bool = false, remember: Bool = false) async {
        if (try? await page.webView.evaluateJavaScript("$('settings-overlay').hidden")) as? Bool == true {
            await click("btn-open-settings")
        }
        await expect("open model settings", "!$('settings-overlay').hidden && !$('btn-new-model').disabled")
        await click("btn-new-model")
        await expect("editable custom model", "!$('cfg-endpoint').readOnly && !$('cfg-endpoint').disabled")
        page.webView.callAsyncJavaScript("""
                for (const [id, value] of [['cfg-endpoint', endpoint], ['cfg-model', name], ['cfg-key', marker]]) {
                  $(id).value = value;
                  $(id).dispatchEvent(new Event('input', {bubbles:true}));
                }
                $('cfg-remember').checked = remember;
                $('cfg-remember').dispatchEvent(new Event('change', {bubbles:true}));
                if ($('cfg-remember').checked && $('cfg-key').value) throw new Error('keyed persistence forbidden');
                $(testOnly ? 'btn-test-settings' : 'btn-save-settings').click();
                """, arguments: ["endpoint": endpoint, "name": model, "marker": remember ? "" : token, "remember": remember,
                                 "testOnly": testOnly], in: nil, in: .page) { result in
            if case .failure = result { self.finish("configure model") }
        }
        if let rejection {
            await expect("preflight rejection " + rejection, "!$('settings-error').hidden && $('settings-error').classList.contains('error') && $('settings-error').textContent.includes('\(rejection)') && !$('btn-close-settings').disabled && $('model-state-text').textContent.includes('未配置') && !state.modelConfigId")
            await click("btn-close-settings")
            print("PASS  preflight rejected (\(rejection)) without sending a report")
        } else if testOnly {
            await expect("test only", "$('settings-error').classList.contains('ok') && !$('btn-close-settings').disabled && $('model-state-text').textContent.includes('未配置') && !state.modelConfigId")
            await click("btn-close-settings")
            print("PASS  fallback connection check excluded reports and left the model unconfigured")
        } else {
            await expect("model activated", "$('settings-overlay').hidden && $('cfg-key').value === '' && $('model-state-text').textContent.includes('\(model)') && !!state.modelConfigId")
        }
    }

    private func failedSubmission(_ name: String, reason: String) async {
        await stage(name)
        await start(name)
        await expect("provider error " + reason, """
          state.currentTask?.originalName === '\(name)' && (
            (state.currentTask.status === 'failed' && !$('failed-section').hidden && !$('status-panel').hidden) ||
            (state.currentTask.status === 'partial' && !$('results-panel').hidden && $('review-mode').textContent.includes('失败') &&
              !$('coverage-note').hidden && !!document.querySelector('.loc-link')))
          """)
        do {
            let failed = try await page.webView.evaluateJavaScript("state.currentTask.status === 'failed'") as? Bool == true
            let field = failed ? "failed-reason" : "coverage-note"
            let phrases = reason == "401" ? ["401", "鉴权"] : ["连接失败", "网络", "连接中断", "请求超时"]
            guard let summary = try await page.webView.evaluateJavaScript("$('\(field)').textContent") as? String,
                  !summary.contains(token), phrases.contains(where: { summary.contains($0) }) else { finish("provider notice") }
            try summary.write(to: proof.appendingPathComponent("provider-\(reason).txt"), atomically: true, encoding: .utf8)
            print("PASS  \(reason) surfaced in \(failed ? "failed task" : "partial task with retained rules")")
            await click(failed ? "btn-reselect" : "btn-review-another")
        } catch { finish("record provider notice") }
    }

    // Observe completed WebKit requests, leaving the app's APIs and fetch implementation intact.
    private var expectedTraffic: String {
        """
        ['upload', 'start'].every(action => performance.getEntriesByType('resource').filter(e =>
          new URL(e.name).pathname === '/api/reviews/' + action).length === \(starts))
        """
    }

    private func checkStaged(_ name: String) async {
        await expect("staged " + name, "$('pending-name').textContent.includes('\(name)') && !state.submitting && " + expectedTraffic)
        if starts == 0 {
            guard let files = try? FileManager.default.subpathsOfDirectory(atPath: runtime.storage.path) else {
                finish("missing test storage")
            }
            if files.contains(where: { $0.hasSuffix(".docx") || $0.hasSuffix(".pdf") }) {
                finish("draft written before explicit start")
            }
        }
    }

    private func stage(_ name: String) async {
        page.input = proof.appendingPathComponent(name)
        await click("btn-choose-file")
        await checkStaged(name)
        await expect("await explicit start", "$('settings-overlay').hidden && !$('btn-start-review').disabled")
    }

    private func start(_ name: String) async {
        await checkStaged(name)
        await click("btn-start-review")
        starts += 1
        await expect("one upload and one start for " + name, expectedTraffic)
    }

    private func result(_ name: String) async {
        await expect("strict results " + name, """
          !$('results-panel').hidden && $('results-file').textContent === '\(name)' &&
          !$('btn-export-word').disabled && state.currentTier === 'strict' && $('tier-select').value === 'strict' &&
          !$('result-notice').hidden && $('result-notice-time').textContent.includes('用时')
          """)
    }

    private func save(_ button: String, to file: URL?, expected: String) async {
        page.destination = file
        await action("void ($('message').textContent = '')")
        await click("btn-export-" + button)
        await click("btn-export-confirm")
        await expect("download " + expected, "$('message').textContent.startsWith('\(expected)')")
    }

    private func record(_ label: String) async {
        let script = """
          JSON.stringify({project: state.projectId, version: state.currentTask.documentVersion,
            task: state.currentTask.taskId, result: state.currentResultId,
            tier: state.currentTier, rows: [...document.querySelectorAll('#findings-body tr')].map(tr =>
              [...tr.cells].map(td => {
                let copy = td.cloneNode(true);
                copy.querySelectorAll('.source-kind,.inspect-open').forEach(n => n.remove());
                return copy.textContent.trim();
              }))})
          """
        do {
            guard let content = try await page.webView.evaluateJavaScript(script) as? String,
                  !content.contains(token) else { finish("UI export") }
            try content.write(to: proof.appendingPathComponent("\(phase)-\(label).json"),
                              atomically: true, encoding: .utf8)
        } catch { finish("record") }
    }

    private func snapshot(_ label: String) async {
        guard phase == "reopen" else { return }
        try? await Task.sleep(for: .milliseconds(250))
        do {
            let image = try await page.webView.takeSnapshot(configuration: nil)
            guard let data = image.tiffRepresentation, let bitmap = NSBitmapImageRep(data: data),
                  let png = bitmap.representation(using: .png, properties: [:]) else { finish("snapshot") }
            try png.write(to: proof.appendingPathComponent("evidence-\(label).png"))
        } catch { finish("snapshot") }
    }

    private func click(_ id: String) async { await action("$('\(id)').click()") }

    private func action(_ code: String) async {
        do { _ = try await page.webView.evaluateJavaScript(code) }
        catch { finish("UI action: " + code) }
    }

    private func expect(_ label: String, _ expression: String) async {
        for _ in 0..<240 {
            if (try? await page.webView.evaluateJavaScript(expression)) as? Bool == true { return }
            try? await Task.sleep(for: .milliseconds(75))
        }
        let status = try? await page.webView.evaluateJavaScript(
            "['service-state','message','model-state-text','pending-name','review-mode','coverage-note','settings-error','status-detail'].map(id => document.getElementById(id)?.textContent).join(' | ')")
        let line = (status as? String ?? "").replacingOccurrences(of: token, with: "[redacted]")
        finish("timeout " + label + " " + line)
    }

    private func finish(_ reason: String?) -> Never {
        page?.close()
        collision.stop()
        service.stop()
        if let reason { print("FAIL  " + reason); exit(1) }
        print("PASS  owned subprocess exited")
        exit(0)
    }
}
