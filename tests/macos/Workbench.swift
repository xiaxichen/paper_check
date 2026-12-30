// Production scripts, service and WKWebView, with an offline model and controlled UI decisions.
// This executable does not link Desktop.swift or instantiate UNUserNotificationCenter.
import AppKit
import UserNotifications
import WebKit

@MainActor
private final class WorkbenchPage: ReviewPage {
    var input: URL?
    var destination: ((URL?) -> Void)?
    var selections = 0
    var saves = 0
    override func pickWorkspace(_ completed: @escaping (URL?) -> Void) {
        selections += 1
        completed(nil)
    }
    override func selectMaterials(directory: Bool, multiple: Bool, _ completed: @escaping ([URL]?) -> Void) {
        selections += 1
        completed(input.map { [$0] })
    }
    override func selectDestination(name: String, ext: String, completed: @escaping (URL?) -> Void) {
        saves += 1
        destination = completed
    }
}

@MainActor
private final class Recorder: ReviewNotifications {
    var status = ReviewPermission.unknown
    var prompts = 0
    var settings = 0
    var posted: [String] = []
    var removed: [String] = []
    func permission() async -> ReviewPermission { status }
    func authorize() async -> ReviewPermission { prompts += 1; return .denied }
    func post(_ request: UNNotificationRequest) async throws {
        precondition(ReviewActivity.Notice.valid(request.identifier))
        precondition(request.content.userInfo.isEmpty && request.content.sound == nil && request.content.badge == nil)
        precondition(request.content.title == "文档自查" && request.content.body == "审查完成，清单可查看。")
        posted.append(request.identifier)
    }
    func clear(_ id: String) { removed.append(id) }
    func openSettings() -> Bool { settings += 1; return false }
}

@main
@MainActor
private final class Workbench: NSObject, NSApplicationDelegate {
    private let work = URL(fileURLWithPath: CommandLine.arguments[0]).deletingLastPathComponent()
    private let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
    private let service = ReviewService()
    private let recorder = Recorder()
    private var window: NSWindow!
    private var page: WorkbenchPage!
    private var monitor: ReviewMonitor!
    private var api: ReviewActivityClient!
    private var front = true
    private var geometry = [[String: Any]]()
    private var flow: ReviewExit { ReviewExit(page: page, api: api) }

    static func main() {
        umask(0o077)
        let app = NSApplication.shared
        let test = Workbench()
        app.delegate = test
        app.setActivationPolicy(.prohibited)
        withExtendedLifetime(test) { app.run() }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        guard (4...5).contains(CommandLine.arguments.count),
              work.path.hasPrefix("/private/tmp/papercheck-workbench."), work.pathComponents.count == 4,
              root.path == (CommandLine.arguments[3] == "review" ? work.path : work.path + "/" + CommandLine.arguments[3]),
              (try? root.resourceValues(forKeys: [.isSymbolicLinkKey]))?.isSymbolicLink == false,
              FileManager.default.homeDirectoryForCurrentUser.resolvingSymlinksInPath().path ==
              root.appendingPathComponent("home").resolvingSymlinksInPath().path,
              ProcessInfo.processInfo.environment["TMPDIR"] == root.path + "/tmp/",
              let port = UInt16(CommandLine.arguments[2]), port > 0, port != 8765 else { finish("isolation") }
        Task { try? await Task.sleep(for: .seconds(90)); finish("timeout") }
        Task {
            switch CommandLine.arguments[3] {
            case "escape", "finish": await verifyTour(CommandLine.arguments[3])
            case "priority": await verifyPriority(port)
            case "review": await verify(port)
            default: finish("unknown scenario")
            }
        }
    }

    private func closePage() {
        monitor?.stop()
        page?.close()
        window?.contentView = nil
    }

    private func stop() {
        closePage()
        service.stop()
    }

    private func finish(_ error: String? = nil) -> Never {
        stop()
        if let error { print("FAIL  " + error); exit(1) }
        exit(0)
    }

    private func check(_ value: Bool, _ label: String) {
        if !value { finish(label) }
    }

    private func until(_ label: String, _ ready: () async -> Bool) async {
        for _ in 0..<180 {
            if await ready() { return }
            try? await Task.sleep(for: .milliseconds(60))
        }
        let detail = try? await page.webView.evaluateJavaScript("""
            [document.body.dataset.page,'service-state','message','settings-error','status-badge','activity-state',
             'pending-name','results-file','tour-title',$('tour-layer')?.dataset.target,
             "open="+document.querySelector('dialog[open]')?.id,"active="+document.activeElement?.id]
             .map(x=>document.getElementById(x)?.textContent || x).join(' | ')
            """)
        await snapshot("timeout")
        finish("\(label) timeout \(detail as? String ?? "")")
    }

    private func expect(_ expression: String) async {
        await until(expression) { (try? await self.page.webView.evaluateJavaScript(expression)) as? Bool == true }
    }

    private func script(_ code: String) async {
        do { _ = try await page.webView.evaluateJavaScript(code + ";true") }
        catch { finish("fixture interaction " + error.localizedDescription) }
    }

    private func click(_ id: String) async { await script("$('\(id)').click()") }

    private func snapshot(_ name: String) async {
        try? await Task.sleep(for: .milliseconds(260))
        do {
            let image = try await page.webView.takeSnapshot(configuration: nil)
            guard let data = image.tiffRepresentation, let bitmap = NSBitmapImageRep(data: data),
                  let png = bitmap.representation(using: .png, properties: [:]) else { finish("image data") }
            try png.write(to: root.appendingPathComponent("proof/\(name).png"))
        } catch { finish("snapshot " + name) }
    }

    private func load(click id: String? = nil) async {
        let runtime: ReviewRuntime
        if CommandLine.arguments.count == 5 {
            // The four isolated scenarios share one verified, read-only app copy.
            let bundle = URL(fileURLWithPath: CommandLine.arguments[4], isDirectory: true)
            guard bundle.path == work.appendingPathComponent("Trial.app").path,
                  (try? bundle.resourceValues(forKeys: [.isSymbolicLinkKey]))?.isSymbolicLink == false
            else { finish("temporary bundle required") }
            runtime = ReviewRuntime(bundle: bundle, support: root.appendingPathComponent("support"))
        } else {
            runtime = ReviewRuntime(workspace: root)
        }
        guard runtime.storage.resolvingSymlinksInPath().path.hasPrefix(root.resolvingSymlinksInPath().path + "/")
        else { finish("storage isolation") }
        let origin: URL = await withCheckedContinuation { done in
            if let existing = service.origin {
                closePage()
                done.resume(returning: existing)
                return
            }
            service.start(runtime: runtime, port: 0) { done.resume(returning: $0) }
                failed: { _ in self.finish("service boot") }
        }
        guard let client = service.activityClient(), origin.host == "127.0.0.1",
              let port = origin.port, port > 1024, port != 8765 else { finish("service origin") }
        api = client
        page = WorkbenchPage(origin: origin, runtime: runtime)
        window = NSWindow(contentRect: page.webView.frame, styleMask: [.borderless], backing: .buffered, defer: false)
        window.contentView = page.webView
        ReviewWindow.prepare(page.webView, in: window)
        check(!window.isVisible && !page.webView.configuration.websiteDataStore.isPersistent, "hidden WKWebView")
        monitor = ReviewMonitor(page: page, api: api, notifications: recorder, foreground: { self.front })
        if let id { monitor.open(id) }
        page.load(session: service.session)
        await expect("$('service-state').textContent.includes('已连接') && !state.modelConfigId")
        await until("production bridge ready") { self.page.activityReady }
        if (try? await page.webView.evaluateJavaScript("document.hidden")) as? Bool == true {
            // There is no on-screen window. Model visibility only; actual focus is delivered
            // through Swift's native callback. Do not override any application function.
            await script("""
                Object.defineProperty(document, 'hidden', {get:()=>false});
                document.dispatchEvent(new Event('visibilitychange'))
                """)
            print("INFO  hidden WKWebView uses simulated document visibility and native front state")
        }
        await script("performance.setResourceTimingBufferSize(3000)")
    }

    private func focus(_ value: Bool) {
        front = value
        monitor.focusChanged()
    }

    private func preferences(_ enabled: Bool) async {
        await click("notify-enabled")
        await until("persisted reminder setting") { (try? await self.api.snapshot().notifyOnFinish) == enabled }
        await expect("$('notify-enabled').checked === \(enabled)")
    }

    private func configure(_ port: UInt16) async {
        await click("btn-open-settings")
        await expect("$('settings-overlay').open && !$('btn-new-model').disabled && !$('notify-options').hidden")
        await preferences(false)
        await preferences(true)
        try? await Task.sleep(for: .milliseconds(250))
        check(recorder.prompts == 0, "scripted checkbox interaction requested permission")
        recorder.status = .unavailable
        monitor.focusChanged()
        await expect("!$('notify-options').hidden && $('notify-explanation').textContent.includes('系统通知暂时不可用')")
        recorder.status = .denied
        monitor.focusChanged()
        await expect("$('notify-explanation').textContent.includes('已保留应用内提醒') && !$('notify-settings').hidden")
        await preferences(false)
        await preferences(true)
        recorder.status = .granted
        monitor.focusChanged()
        await expect("$('notify-explanation').textContent.includes('无声')")
        await configureLocalModel(port)
    }

    private func configureLocalModel(_ port: UInt16) async {
        await click("btn-new-model")
        await script("""
            $('cfg-endpoint').value = 'http://127.0.0.1:\(port)/v1';
            $('cfg-model').value = 'BridgeOffline';
            $('cfg-remember').checked = false;
            for(const id of ['cfg-endpoint','cfg-model']) $(id).dispatchEvent(new Event('input',{bubbles:true}))
            """)
        await click("btn-save-settings")
        await expect("!$('settings-overlay').open && $('model-state-text').textContent.includes('BridgeOffline')")
    }

    private func newProject(_ label: String) async {
        await click("btn-new-project")
        await script("$('new-project-name').value='合成项目\(label)'; $('new-project-form').requestSubmit()")
        await expect("!$('new-project-dialog').open && state.projectName === '合成项目\(label)'")
    }

    private func select(_ label: String) async {
        await script("""
            $('project-select').value=projects.find(p=>p.name==='合成项目\(label)').projectId;
            $('project-select').dispatchEvent(new Event('change',{bubbles:true}))
            """)
        await expect("state.projectName==='合成项目\(label)'")
    }

    private func stage(_ label: String) async {
        page.input = root.appendingPathComponent("合成稿\(label).docx")
        await click("btn-choose-file")
        await expect("$('pending-name').textContent==='合成稿\(label).docx' && !$('btn-start-review').disabled")
    }

    private func start(_ label: String, tourToCheck: Bool = false) async -> ReviewActivity.Job {
        await click("btn-start-review")
        await expect("$('scope-dialog').open && !$('scope-confirm').disabled && $('scope-target').textContent.includes('BridgeOffline')")
        check(!FileManager.default.fileExists(atPath: root.path+"/arrived-"+label), "sent before scope approval")
        if tourToCheck {
            await click("btn-tour-scope")
            await walk(["scope-target","scope-notice","scope-files","scope-cancel","scope-confirm"],prefix:"tour-grant")
            await expect("$('scope-dialog').open && !$('scope-confirm').disabled && !$('scope-hidden').checked")
            check(!FileManager.default.fileExists(atPath: root.path+"/arrived-"+label), "tour must not approve a submission")
        }
        await click("scope-confirm")
        await until("local model " + label) { FileManager.default.fileExists(atPath: self.root.path+"/arrived-"+label) }
        await expect("PapercheckActivity.busy().active && state.currentTask?.status==='reviewing'")
        guard case .review(let job) = await flow.state() else { finish("native busy state") }
        return job
    }

    private func release(_ label: String) {
        check(FileManager.default.createFile(atPath: root.path+"/release-"+label, contents: nil), "release model")
    }

    private func notice(_ label: String, count: Int) async -> ReviewActivity.Notice {
        focus(false)
        try? await Task.sleep(for: .milliseconds(180))
        release(label)
        await until("notification "+label) { self.recorder.posted.count == count }
        guard let notice = try? await api.snapshot().unread.first, notice.status == "completed",
              notice.claimed, notice.eventId == recorder.posted.last else { finish("claim identity " + label) }
        return notice
    }

    private func result(_ job: ReviewActivity.Job, _ notice: ReviewActivity.Notice) async {
        // A previous report may still be on screen while the notification's
        // original project history loads. Wait for this event's own receipt.
        await until("read receipt and removal") { self.recorder.removed.contains(notice.eventId) }
        await expect("document.body.dataset.page==='results' && !$('result-notice').hidden")
        let correct = try? await page.webView.callAsyncJavaScript("""
            return state.projectId===project && state.currentTask.taskId===task &&
                state.currentTask.documentVersion===version && state.currentResultId===result &&
                state.currentTask.resultId===result && state.currentTier==='strict'
            """, arguments:["project":job.projectId,"task":job.taskId,"version":job.documentVersion,
                             "result":notice.resultId ?? ""], in:nil, contentWorld:.page)
        check(correct as? Bool == true, "target project, task, version and result")
        await expect("$('activity-count').hidden")
    }

    private func verify(_ port: UInt16) async {
        await load()
        await firstVisit()
        await click("tour-skip")
        await savedTour()
        stop()
        await load()
        await quiet("skip on restart")
        await activity(seen:true)
        await noTourActions()
        print("PASS  clicked first-use Skip, quiet restart before model configuration or file selection")
        await expect("!$('notify-intro').hidden && !PapercheckActivity.busy().active")
        check(recorder.prompts == 0 && recorder.posted.isEmpty, "launch silence")
        await configure(port)
        await click("btn-open-settings")
        await expect("$('settings-overlay').open && !$('btn-tour-settings').disabled && !$('cfg-saved').hidden")
        await click("btn-tour-settings")
        await walk(["btn-new-model","btn-same-api","review-budget","btn-save-settings","btn-diagnostics","notify-options"],
                   prefix:"tour-existing")
        await expect("$('settings-overlay').open && $('saved-title').textContent==='BridgeOffline'")
        await click("btn-close-settings")
        await newProject("甲")
        await stage("甲")
        await click("btn-tour")
        await walk(["btn-replace-file","pending-note","btn-start-review","reading-scope","btn-history-home"],
                   prefix:"tour-pending")
        await expect("pendingFile.name==='合成稿甲.docx' && !state.submitting && !state.currentTask")
        check(page.selections == 1 && recorder.prompts == 0, "pending tour triggered a native action")
        print("PASS  selected profile and staged file preserved, no revalidation or submission from the tour")
        recorder.status = .unknown
        monitor.focusChanged()
        await expect("!$('notify-intro').hidden")
        let first = await start("甲",tourToCheck:true)
        check(recorder.prompts == 0, "scripted start requested permission")
        recorder.status = .granted
        monitor.focusChanged()
        await expect("$('notify-explanation').textContent.includes('无声')")
        await snapshot("01-active")
        await click("btn-tour")
        await walk(["progress-stages","progress-section","progress-details","btn-cancel","btn-pause"],
                   prefix:"tour-status")
        await expect("state.currentTask.status==='reviewing' && !$('btn-pause').disabled")
        print("PASS  silent launch and scripted toggles, unavailable/denied/granted settings and active review")
        await click("btn-cancel")
        await newProject("乙")
        await stage("乙")
        await expect("!$('activity-strip').hidden && $('activity-name').textContent.includes('合成稿甲')")
        await snapshot("02-other-draft")
        let firstNotice = await notice("甲", count: 1)
        focus(true)
        await expect("!$('activity-count').hidden && $('activity-count').textContent==='1' && " +
                     "pendingFile.name==='合成稿乙.docx' && state.projectName==='合成项目乙'")
        await click("btn-tour")
        await step("activity-open")
        monitor.open(firstNotice.eventId)
        await expect("$('tour-layer').hidden && $('activity-choice').open && $('activity-choice-note').textContent.includes('合成稿乙')")
        await snapshot("03-defer-click")
        await click("activity-stay")
        await expect("!$('activity-choice').open && pendingFile.name==='合成稿乙.docx'")
        await click("activity-open")
        await expect("$('activity-choice').open")
        await click("activity-switch")
        await result(first, firstNotice)
        await snapshot("04-matched-report")
        await click("btn-tour")
        await walk(["coverage-results-open","review-breakdown","review-candidates","tier-select","filter-error","inspect-open","source-link",
                    "btn-export-excel","btn-recheck"],prefix:"tour-results")
        await expect("""
            !state.export.open && !state.evidence.open && !$('inspect-dialog').open &&
            !state.submitting && state.currentTier==='strict'
            """)
        check(page.saves == 0 && !page.isSaving, "result tour created an export")
        await click("coverage-results-open")
        await expect("$('coverage-dialog').open && $('coverage-repair').hidden")
        await click("btn-tour-coverage")
        await walk(["coverage-counts","coverage-kind","coverage-query","coverage-range"],prefix:"tour-receipts")
        await expect("$('coverage-dialog').open && $('coverage-actions').hidden && !$('coverage-query').value")
        await click("coverage-close")
        print("PASS  no premature submission, verified preflight and itemized coverage in a native dialog")
        await verifyInspection()
        await script("document.querySelector('#findings-body .col-source button.loc-link').click()")
        await expect("state.evidence.open && !!document.querySelector('#evidence-body .is-source h3')")
        await click("btn-tour-evidence")
        await walk(["evidence-finding-meta","btn-inspect-evidence","evidence-source","btn-evidence-close"],
                   prefix:"tour-evidence")
        await expect("state.evidence.open && !$('evidence-panel').hidden && $('results-file').textContent==='合成稿甲.docx'")
        await click("btn-tour-evidence")
        await walk([], stopAt:"btn-inspect-evidence")
        await click("btn-inspect-evidence")
        await step("inspect-trace")
        await click("tour-close")
        await expect("$('tour-layer').hidden && $('inspect-dialog').open && state.evidence.open")
        await click("inspect-close")
        await expect("state.evidence.open && document.activeElement===$('btn-inspect-evidence')")
        await click("btn-evidence-close")
        print("PASS  live progress, saved results and evidence tours preserved the review and its report")
        await select("乙")
        await expect("pendingFile.name==='合成稿乙.docx' && document.body.dataset.page==='home'")
        print("PASS  native background delivery, foreground refresh, draft preserved, exact report and read receipt")

        let second = await start("乙")
        await select("甲")
        await expect("!!document.querySelector('.recent-item[data-task]')")
        await script("document.querySelector('.recent-item[data-task]').click()")
        await expect("document.body.dataset.page==='results' && $('results-file').textContent==='合成稿甲.docx'")
        await click("btn-export-word")
        await click("btn-export-confirm")
        await until("native save panel") { self.page.destination != nil }
        check(await flow.state() == .exporting && page.isSaving, "native export protection")
        let secondNotice = await notice("乙", count: 2)
        focus(true)
        monitor.open(secondNotice.eventId)
        await expect("$('message').textContent.includes('已保留当前工作') && !state.export.open && " +
                     "!state.export.busy && $('results-file').textContent==='合成稿甲.docx'")
        check(page.isSaving && !recorder.removed.contains(secondNotice.eventId), "preserved native save")
        await snapshot("05-export-protected")
        page.destination?(nil)
        page.destination = nil
        await expect("$('message').textContent.includes('已取消保存')")
        await click("btn-open-settings")
        await expect("$('settings-overlay').open && !$('btn-new-model').disabled")
        await click("btn-new-model")
        await script("$('cfg-model').value='未保存的模型名称'; $('cfg-model').dispatchEvent(new Event('input'))")
        monitor.open(secondNotice.eventId)
        await expect("$('message').textContent.includes('已保留当前工作') && $('settings-overlay').open && " +
                     "$('cfg-model').value==='未保存的模型名称'")
        await click("btn-close-settings")
        monitor.open(secondNotice.eventId)
        await result(second, secondNotice)
        print("PASS  native save and edited model protected on click, second event opened its own report")

        await click("btn-home")
        await stage("丙")
        let third = await start("丙")
        let pausing = Task { await flow.pauseAndWait(third) }
        await until("pause acknowledged") { (try? await self.api.snapshot().active.first?.progress?.pauseRequested) == true }
        await expect("$('btn-pause').disabled && PapercheckActivity.busy().active")
        await snapshot("06-pause-pending")
        release("丙")
        check(await pausing.value, "pause persistence")
        await expect("state.currentTask.status==='interrupted' && state.currentTask.progress.interruptKind==='exit'")
        check((try? await api.snapshot().unread.isEmpty) == true && recorder.posted.count == 2, "quiet pause")
        await snapshot("07-paused")
        await click("btn-tour")
        await walk(["progress-stages","progress-details","btn-cancel","interrupted-reason","btn-resume"],
                   prefix:"tour-paused")
        await expect("state.currentTask.status==='interrupted' && !PapercheckActivity.busy().active")
        print("PASS  native exit pause remained busy until the model drained, durable exit interruption was silent")

        await click("btn-home")
        recorder.status = .denied
        monitor.focusChanged()
        await expect("$('notify-explanation').textContent.includes('已保留应用内提醒')")
        await stage("丁")
        let fourth = await start("丁")
        await click("btn-cancel")
        focus(false)
        try? await Task.sleep(for: .milliseconds(180))
        release("丁")
        await until("denied unread") { (try? await self.api.snapshot().unread.count) == 1 }
        try? await Task.sleep(for: .milliseconds(3200))
        guard let last = try? await api.snapshot().unread.first, !last.claimed,
              recorder.posted.count == 2 else { finish("denied background delivery") }
        focus(true)
        await expect("!$('activity-count').hidden && $('activity-count').textContent==='1'")
        await click("btn-history-home")
        await expect("document.querySelectorAll('.history-item.unread').length===1")
        await snapshot("08-unread-history")
        await click("btn-tour")
        await walk(["history-search","history-unread","history-row","history-more","btn-history-select","btn-trash",
                    "btn-home","btn-history-back"],prefix:"tour-history")
        await expect("document.querySelectorAll('.history-item.unread').length===1 && state.history.open")
        await click("btn-history-select")
        await script("document.querySelector('.history-item .history-check:enabled').click()")
        await expect("!$('btn-history-trash').disabled && $('history-select-all').indeterminate")
        await click("btn-tour")
        await walk(["history-search","btn-history-select","history-select-all","btn-history-trash","btn-trash"],
                   prefix:"tour-selection")
        await expect("""
            document.querySelectorAll('.history-check:checked').length===1 && $('history-select-all').indeterminate &&
            document.querySelectorAll('.history-item.unread').length===1 && state.history.open &&
            !$('trash-dialog').open && !$('trash-confirm-dialog').open && !$('trash-menu').open &&
            performance.getEntriesByType('resource').every(e=>!new URL(e.name).pathname.startsWith('/api/trash'))
            """)
        await click("btn-history-select")
        await expect("$('history-selection').hidden")
        print("PASS  history tours preserved one selection and the unread badge with no trash operations")
        saveLayout("tour-context-layout")
        await click("btn-open-settings")
        await expect("$('settings-overlay').open && !$('notify-enabled').disabled")
        await preferences(false)
        await click("btn-close-settings")
        await expect("""
            ['start','upload'].every(name=>performance.getEntriesByType('resource')
             .filter(e=>new URL(e.name).pathname==='/api/reviews/'+name).length===4)
            """)
        print("PASS  denied permission retained the unread history entry; exactly four starts and uploads")
        stop()
        await load(click:last.eventId)
        await result(fourth,last)
        await expect("!$('notify-enabled').checked && !state.modelConfigId")
        await expect(#"""
            performance.getEntriesByType('resource').every(e=>!/^\/api\/reviews\/(start|upload|resume|retry|recheck)$/.test(new URL(e.name).pathname))
            """#)
        check(recorder.posted.count == 2 && recorder.prompts == 0, "restart silence")
        await snapshot("09-cold-click")
        print("PASS  cold-start click, preference persistence, zero new starts, no duplicate reminders or permission requests")
        finish()
    }
}

// Each scenario gets a separate service store and nonpersistent website data.
// Observe the real requests and native delegates without replacing app functions.
private extension Workbench {
    func activity(seen: Bool, active: Int = 0, unread: Int = 0) async {
        let matches = try? await page.webView.callAsyncJavaScript("""
            const {ok, data} = await Api.getActivity();
            return ok && data.tourSeen === seen && data.active.length === active &&
                data.unread.length === unread && data.notifyOnFinish === true && data.guideDismissed === false;
            """, arguments: ["seen":seen, "active":active, "unread":unread], in: nil, contentWorld: .page)
        check(matches as? Bool == true, "tour and notification preferences, active=\(active) unread=\(unread)")
    }

    func quiet(_ label: String) async {
        // Cover the full idle delay, including offscreen WebKit timer throttling.
        for _ in 0..<22 {
            let hidden = try? await page.webView.evaluateJavaScript("$('tour-layer').hidden")
            check(hidden as? Bool == true, "tour interrupted " + label)
            try? await Task.sleep(for: .milliseconds(65))
        }
    }

    func noTourActions() async {
        await expect(#"""
            !state.modelConfigId && !pendingFile && !PapercheckActivity.busy().active &&
            performance.getEntriesByType('resource').every(e => {
                const url = new URL(e.name), path = url.pathname;
                return url.origin === location.origin && (!path.startsWith('/api/') ||
                    ['/api/projects','/api/health','/api/model/profiles','/api/reviews/activity',
                     '/api/reviews/activity/preferences'].includes(path) || /^\/api\/projects\/[^/]+\/history$/.test(path));
            })
            """#)
        check(recorder.prompts == 0 && recorder.settings == 0 && recorder.posted.isEmpty &&
              page.selections == 0 && page.saves == 0 && !page.isSaving, "tour opened a native panel or requested permission")
    }

    func firstVisit() async {
        await expect("!$('tour-layer').hidden && $('tour-layer').dataset.target === 'btn-open-settings'")
        await activity(seen: false)
        await expect("""
            $('tour-card').offsetWidth > 0 && $('tour-focus').offsetHeight > 0 && $('tour-title').textContent.trim() &&
            $('tour-skip').offsetWidth > 0 && !$('tour-skip').disabled && $('tour-back').hidden &&
            $('settings-overlay').hidden && !performance.getEntriesByType('resource').some(e =>
                new URL(e.name).pathname === '/api/reviews/activity/preferences')
            """)
        await noTourActions()
    }

    func savedTour() async {
        await expect("""
            $('tour-layer').hidden && performance.getEntriesByType('resource').filter(e =>
                new URL(e.name).pathname === '/api/reviews/activity/preferences').length === 1
            """)
        await activity(seen: true)
        await noTourActions()
    }

    func escapeTour() async {
        await script("""
            document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {
                key:'Escape',code:'Escape',bubbles:true,cancelable:true
            }))
            """)
        await expect("$('tour-layer').hidden")
    }

    func verifyInspection() async {
        let required = ["inspect-trace","inspect-evidence","inspect-jump","inspect-why","inspect-scope",
                        "inspect-menu","inspect-input","inspect-submit"]
        guard let start = try? await page.webView.evaluateJavaScript("performance.now()") as? NSNumber
        else { finish("inspection timing") }
        let picks = page.selections
        await click("btn-tour")
        await walk([], stopAt:"inspect-open")
        await expect("Onboarding.target()===document.querySelector('#findings-body .inspect-open')")
        await script("document.querySelector('#findings-body .inspect-open').click()")
        await expect("$('inspect-dialog').open")
        await expect("$('tour-layer').dataset.context==='inspect'")
        await walk(required,prefix:"tour-inspect")
        await expect("""
            $('inspect-dialog').open && !$('inspect-input').value && $('inspect-commands').hidden &&
            !!document.querySelector('#inspect-tabs [data-inspect-command=trace][aria-pressed=true]')
            """)
        await click("inspect-close")
        await expect("!$('inspect-dialog').open && !$('inspect-content').textContent")

        // Normal entry leaves the saved record alone. Exercise the real command
        // parser, then keep a different draft intact while previewing the tabs.
        await script("document.querySelector('#findings-body .inspect-open').click()")
        await expect("$('inspect-dialog').open && $('tour-layer').hidden")
        await script("""
            $('inspect-input').value='/why';
            $('inspect-input').dispatchEvent(new Event('input',{bubbles:true}));
            $('inspect-query').requestSubmit()
            """)
        await expect("$('inspect-content').getAttribute('aria-label')==='判断依据' && !$('inspect-input').value")
        await script("""
            $('inspect-input').value='/unknown';
            $('inspect-input').dispatchEvent(new Event('input',{bubbles:true}));
            $('inspect-query').requestSubmit()
            """)
        await expect("""
            $('inspect-input').value==='/unknown' && $('inspect-status').textContent.includes('请选择') &&
            $('inspect-content').getAttribute('aria-label')==='判断依据'
            """)
        await script("""
            $('inspect-input').value='QA 未提交的问题';
            $('inspect-input').dispatchEvent(new Event('input',{bubbles:true}))
            """)
        let restored = """
            $('inspect-dialog').open && $('tour-layer').hidden && $('inspect-commands').hidden &&
            $('inspect-input').value==='QA 未提交的问题' && $('inspect-content').getAttribute('aria-label')==='判断依据' &&
            !!document.querySelector('#inspect-tabs [data-inspect-command=why][aria-pressed=true]')
            """
        await expect(restored)
        await click("btn-tour-inspect")
        await step("inspect-trace")
        window.setContentSize(NSSize(width:740,height:500))
        await expect("innerWidth===740 && innerHeight===500")
        await click("tour-next")
        await step("inspect-evidence")
        await escapeTour()
        await expect(restored)
        window.setContentSize(NSSize(width:375,height:560))
        await expect("innerWidth===375 && innerHeight===560 && $('inspect-dialog').scrollWidth<=$('inspect-dialog').clientWidth+1")
        await click("btn-tour-inspect")
        await walk(required,prefix:"tour-inspect-small")
        await expect(restored)
        await click("inspect-close")
        await expect("""
            !$('inspect-dialog').open && !$('inspect-content').textContent && !$('inspect-input').value &&
            !state.evidence.open && !state.export.open && !state.submitting && state.currentTier==='strict' &&
            document.activeElement===document.querySelector('#findings-body .inspect-open')
            """)
        window.setContentSize(NSSize(width:1120,height:760))
        await expect("innerWidth===1120 && innerHeight===760")
        await expect("""
            performance.getEntriesByType('resource').filter(e=>e.startTime>=\(start.doubleValue)).every(e=>{
                const url=new URL(e.name);
                return url.origin===location.origin && url.pathname==='/api/reviews/activity' && !url.search;
            })
            """)
        check(page.selections == picks && page.saves == 0 && !page.isSaving && recorder.prompts == 0,
              "inspection tour opened a native panel")
        print("PASS  inspection from results and manual replay at 375x560, restored tab and draft, no extra requests")
    }

    @discardableResult
    func step(_ id: String, capture name: String? = nil) async -> Bool {
        await expect("!$('tour-layer').hidden && $('tour-layer').dataset.target === '\(id)'")
        let probe = """
            (() => {
                const key = $('tour-layer').dataset.target, direct = $('tour-layer').dataset.direct === 'true';
                const context = $('tour-layer').dataset.context, source = Onboarding.target();
                const last = $('tour-next').dataset.last === 'true';
                const nav = $('tour-next').textContent.trim() === (last ? '完成' : '下一步');
                const card = $('tour-card').getBoundingClientRect(), ring = $('tour-focus').getBoundingClientRect();
                const target = source.getBoundingClientRect();
                const inset = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--window-inset'));
                const inside = r => r.left >= -1 && r.top >= inset-1 && r.right <= innerWidth+1 &&
                    r.bottom <= innerHeight+1 && r.width > 0 && r.height > 0;
                const overlap = (a,b) => Math.max(0, Math.min(a.right,b.right)-Math.max(a.left,b.left)) *
                    Math.max(0, Math.min(a.bottom,b.bottom)-Math.max(a.top,b.top));
                const hit = button => {
                    const r = button.getBoundingClientRect();
                    return inside(r) && button.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2));
                };
                const controls = ['tour-close','tour-next','tour-skip','tour-back'].map($)
                    .filter(b => !b.disabled && !b.hidden).every(hit);
                const center = document.elementFromPoint(target.x + target.width/2,target.y + target.height/2);
                const guarded = direct ? source.contains(center) : center === $('tour-focus');
                const valid = nav && inset >= 32 && inside(card) && inside(ring) && controls &&
                    overlap(card, ring) < 1 && overlap(target, ring) >= target.width * target.height * 0.95 &&
                    target.width > 0 && target.height > 0 && guarded && $('tour-card').contains(document.activeElement);
                const rect = r => [r.x,r.y,r.width,r.height].map(Math.round);
                return {valid,key,context,last,title:$('tour-title').textContent,viewport:[innerWidth,innerHeight],inset,
                        card:rect(card),focus:rect(ring),target:rect(target),controls,direct,guarded,
                        center:center?.id || center?.tagName || '',active:document.activeElement.id};
            })()
            """
        var observed = [String: Any]()
        for _ in 0..<50 {
            if let sample = try? await page.webView.evaluateJavaScript(probe) as? [String: Any] {
                observed = sample
                if observed["valid"] as? Bool == true { break }
            }
            try? await Task.sleep(for: .milliseconds(60))
        }
        if observed["valid"] as? Bool != true {
            await snapshot("invalid-placement")
            finish("tour placement on \(id) \(observed)")
        }
        if observed["context"] as? String == "inspect" {
            await expect("""
                $('inspect-dialog').open && $('inspect-dialog').contains($('tour-layer')) &&
                !/QA 未提交的问题|BridgeAlpha|合成稿甲/.test($('tour-card').textContent)
                """)
            let command = String(id.dropFirst("inspect-".count))
            if ["trace","evidence","why","scope"].contains(command) {
                await expect("""
                    Onboarding.target().dataset.inspectCommand==='\(command)' &&
                    Onboarding.target().getAttribute('aria-pressed')==='true' &&
                    document.querySelectorAll('#inspect-tabs [aria-pressed=true]').length===1 &&
                    $('inspect-content').childElementCount>0
                    """)
            }
        }
        if let name {
            observed["screenshot"] = name + ".png"
            geometry.append(observed)
            await snapshot(name)
        }
        return observed["last"] as? Bool == true
    }

    // Some steps depend on the available features or current task. Measure all
    // visible steps and keep an independent ordered list of required landmarks.
    func walk(_ required: [String], prefix: String? = nil, stopAt: String? = nil) async {
        await expect("!$('tour-layer').hidden && !!$('tour-layer').dataset.target")
        let actions = [page.selections, page.saves, recorder.prompts, recorder.settings]
        var visited = [String]()
        var remaining = required[...]
        while true {
            guard let id = try? await page.webView.evaluateJavaScript("$('tour-layer').dataset.target") as? String,
                  !visited.contains(id) else { finish("tour stopped or repeated after \(visited)") }
            visited.append(id)
            let last = await step(id, capture: prefix.map { "\($0)-\(visited.count)" })
            if id == remaining.first { remaining = remaining.dropFirst() }
            if id == stopAt { return }
            await click("tour-next")
            if last { break }
        }
        await expect("$('tour-layer').hidden")
        check(actions == [page.selections, page.saves, recorder.prompts, recorder.settings],
              "unexpected native action during \(visited)")
        check(stopAt == nil && remaining.isEmpty, "missing \(stopAt ?? remaining.joined(separator: ",")) in \(visited)")
    }

    func saveLayout(_ name: String) {
        do {
            let data = try JSONSerialization.data(withJSONObject: geometry, options: [.prettyPrinted,.sortedKeys])
            try data.write(to: root.appendingPathComponent("proof/\(name).json"))
        } catch { finish("save tour measurements") }
    }

    func verifyTour(_ action: String) async {
        let home = ["btn-open-settings","project-select","btn-choose-file","btn-review-skills","btn-history-home"]
        await load()
        await firstVisit()
        if action == "escape" {
            await escapeTour()
        } else {
            await click("tour-next")
            await expect("!$('tour-back').hidden && $('tour-layer').dataset.target!=='btn-open-settings'")
            await click("tour-back")
            await walk(home, prefix: "tour-home")
        }
        await savedTour()
        stop()
        await load()
        await quiet(action + " on restart")
        await activity(seen: true)
        await noTourActions()
        print("PASS  first launch \(action), one saved preference and quiet restart with fresh service and WKWebView")
        if action == "escape" { finish() }

        await click("btn-tour")
        await step(home[0])
        await click("tour-close")
        await expect("$('tour-layer').hidden && $('settings-overlay').hidden")
        await click("btn-tour")
        await step(home[0])
        window.setContentSize(NSSize(width: 740, height: 500))
        await expect("innerWidth === 740 && innerHeight === 500")
        await walk(home, prefix: "tour-small")
        await expect("$('workspace').scrollTop === 0 && document.activeElement === $('btn-tour')")
        await noTourActions()
        print("PASS  manual replay, back, close and finish, all visible targets at 1120x760 and 740x500")

        window.setContentSize(NSSize(width: 1120, height: 760))
        await expect("innerWidth === 1120 && innerHeight === 760")
        await click("btn-tour")
        await step(home[0])
        await click(home[0])
        await expect("$('tour-layer').hidden && $('settings-overlay').open && !$('btn-new-model').disabled")
        await click("btn-new-model")
        await script("$('cfg-model').value='保留中的编辑'; $('cfg-model').dispatchEvent(new Event('input',{bubbles:true}))")
        for close in [true,false] {
            await click("btn-tour-settings")
            await step("cfg-endpoint")
            if close { await escapeTour() }
            else {
                await walk(["cfg-endpoint","cfg-model","review-budget","btn-save-settings","notify-options"],
                           prefix:"tour-settings")
            }
            await expect("$('settings-overlay').open && $('cfg-model').value==='保留中的编辑'")
        }
        await noTourActions()
        await activity(seen:true)
        print("PASS  settings tour Esc and finish preserved the open form, no selection, upload, model, download or prompt")
        saveLayout("tour-layout")
        finish()
    }

    func verifyPriority(_ port: UInt16) async {
        front = false
        await load()
        await quiet("native background")
        await activity(seen: false)
        focus(true)
        await click("btn-open-settings")
        await expect("$('settings-overlay').open && !$('btn-new-model').disabled")
        await click("btn-new-model")
        await script("$('cfg-model').value='编辑中'; $('cfg-model').dispatchEvent(new Event('input',{bubbles:true}))")
        focus(false)
        focus(true)
        await quiet("settings edit")
        await expect("$('settings-overlay').open && $('cfg-model').value==='编辑中'")
        await noTourActions()
        await configureLocalModel(port)
        await newProject("甲")
        await stage("甲")
        await quiet("staged draft")
        await activity(seen:false)
        let job = await start("甲")
        // Keep the genuine child and its active job; give the next window a fresh JS environment.
        await load()
        await expect("!$('activity-strip').hidden && PapercheckActivity.busy().active")
        await quiet("active job in a new window")
        await activity(seen:false, active:1)
        await snapshot("tour-priority-active")
        release("甲")
        await until("synthetic completion") { (try? await self.api.snapshot().unread.count) == 1 }
        guard let notice = try? await api.snapshot().unread.first else { finish("synthetic notice") }
        await load()
        await expect("!$('activity-count').hidden && $('activity-count').textContent==='1'")
        await quiet("unread event in a new window")
        await activity(seen:false, unread:1)
        await snapshot("tour-priority-unread")
        stop()
        await load(click:notice.eventId)
        await result(job,notice)
        await quiet("cold notification click")
        await activity(seen:false)
        check(recorder.prompts == 0 && recorder.posted.isEmpty, "priority scenario requested notification access")
        print("PASS  background, settings edit, staged draft, active review, unread receipt and cold native click took priority")
        finish()
    }
}
