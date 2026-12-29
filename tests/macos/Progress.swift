// Isolated host. Only this in-memory sink receives permission and delivery calls.
import AppKit
import UserNotifications
import WebKit

@MainActor
private final class FakeNotifications: ReviewNotifications {
    var status = ReviewPermission.unknown
    var prompts = 0
    var requests = [UNNotificationRequest]()
    var removed = [String]()
    var settings = 0
    var fail = false

    func permission() async -> ReviewPermission { status }
    func authorize() async -> ReviewPermission {
        prompts += 1
        status = .denied
        return status
    }
    func post(_ request: UNNotificationRequest) async throws {
        if fail { throw CocoaError(.featureUnsupported) }
        requests.append(request)
    }
    func clear(_ id: String) { removed.append(id) }
    func openSettings() -> Bool { settings += 1; return false }
}

@main
@MainActor
private final class Progress: NSObject, NSApplicationDelegate {
    private let service = ReviewService()
    private let sink = FakeNotifications()
    private let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
    private let token = String(repeating: "a", count: 64)
    private let valid = "notice-" + String(repeating: "0", count: 32)
    private var window: NSWindow!
    private var page: ReviewPage!
    private var monitor: ReviewMonitor!
    private var foreground = true

    static func main() {
        umask(0o077)
        let app = NSApplication.shared
        let test = Progress()
        app.delegate = test
        app.setActivationPolicy(.prohibited)
        withExtendedLifetime(test) { app.run() }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        check(root.path.hasPrefix("/private/tmp/papercheck-progress.") &&
              FileManager.default.homeDirectoryForCurrentUser.resolvingSymlinksInPath().path ==
              root.appendingPathComponent("home").resolvingSymlinksInPath().path, "isolated home")
        guard let port = UInt16(CommandLine.arguments[2]), port > 0, port != 8765 else { finish("ephemeral port") }
        Task {
            try? await Task.sleep(for: .seconds(40))
            finish("timeout")
        }
        service.start(in: root, port: 0) { _ in
            Task { await self.verify(port) }
        } failed: { _ in self.finish("isolated service startup") }
    }

    private func check(_ passed: Bool, _ label: String) {
        if !passed { finish(label) }
    }

    private func finish(_ failure: String? = nil) -> Never {
        monitor?.stop()
        page?.close()
        service.stop()
        if let failure { print("FAIL  " + failure); exit(1) }
        exit(0)
    }

    private func phase(_ name: String) {
        do { try name.write(to: root.appendingPathComponent("phase"), atomically: true, encoding: .utf8) }
        catch { finish("fixture state") }
    }

    private func script(_ source: String) async {
        do { _ = try await page.webView.evaluateJavaScript(source + "; true") }
        catch { finish("fixture script " + source + " " + error.localizedDescription) }
    }

    private func expect(_ condition: String) async {
        for _ in 0..<120 {
            if (try? await page.webView.evaluateJavaScript(condition)) as? Bool == true { return }
            try? await Task.sleep(for: .milliseconds(40))
        }
        finish("WebKit condition " + condition)
    }

    private func settled() async { try? await Task.sleep(for: .milliseconds(200)) }

    private func verify(_ port: UInt16) async {
        guard let real = service.activityClient(), let status = try? await real.snapshot(),
              status.active.isEmpty, status.unread.isEmpty else { finish("real /activity") }
        service.stop()
        check((try? await real.snapshot()) == nil, "expired service identity")
        real.close()
        print("PASS  private real service on an ephemeral port and invalidation on stop")
        let origin = URL(string: "http://127.0.0.1:\(port)/")!
        for address in ["http://localhost:\(port)/", "http://127.0.0.1:\(port)/bad", "http://example.invalid/"] {
            check(ReviewActivityClient(origin: URL(string: address)!, token: token, alive: { true }) == nil, "origin")
        }
        guard let api = ReviewActivityClient(origin: origin, token: token, alive: { true }) else { finish("test API") }
        page = ReviewPage(origin: origin, workspace: root)
        window = NSWindow(contentRect: page.webView.frame, styleMask: [.borderless], backing: .buffered, defer: false)
        window.contentView = page.webView
        check(!window.isVisible && !page.webView.configuration.websiteDataStore.isPersistent, "offscreen isolated page")
        monitor = ReviewMonitor(page: page, api: api, notifications: sink, foreground: { self.foreground })
        monitor.open(valid)
        monitor.open("invalid-notice")
        page.load(session: token)
        await expect("last.permission==='unknown' && last.front && opened.length===1 && opened[0].id==='\(valid)'")
        check(sink.prompts == 0 && sink.requests.isEmpty, "startup silence")
        phase("disabled")
        await script("send('started')")
        await settled()
        check(sink.prompts == 0, "disabled setting")
        phase("denied")
        await script("send('started')")
        await expect("last.permission==='denied'")
        await script("send('started');send('requestPermission')")
        foreground = false
        monitor.focusChanged()
        await settled()
        check(sink.prompts == 1 && sink.requests.isEmpty, "denial or repeated prompt")
        foreground = true
        monitor.focusChanged()
        await script("send('settings')")
        await expect("last.permission==='unavailable'")
        check(sink.settings == 1, "settings fallback")
        print("PASS  cold click, no launch prompt, opt-out, one simulated denial and unavailable settings")

        phase("foreground")
        sink.status = .granted
        monitor.focusChanged()
        await expect("last.permission==='granted' && last.front")
        await settled()
        check(sink.requests.isEmpty, "foreground silence")
        phase("idle")
        foreground = false
        monitor.focusChanged()
        await expect("!last.front")
        await settled()
        phase("deliver") // no further message from WebKit; rely on the native timer
        for _ in 0..<140 where sink.requests.count < 4 { try? await Task.sleep(for: .milliseconds(40)) }
        monitor.focusChanged()
        await settled()
        check(sink.requests.count == 4 && Set(sink.requests.map(\.identifier)).count == 4, "four unique system claims")
        let bodies = ["审查完成，清单可查看。","清单可查看，部分内容待核实。",
                      "本轮审查未生成清单，请打开应用查看。","审查意外中断，请打开应用查看。"]
        for (notice, body) in zip(sink.requests, bodies) {
            check(notice.content.title == "文档自查" && notice.content.body == body &&
                  notice.content.userInfo.isEmpty && notice.content.sound == nil && notice.content.badge == nil &&
                  notice.trigger == nil && ReviewActivity.Notice.valid(notice.identifier), "silent redacted notification")
        }
        monitor.open(sink.requests[1].identifier)
        await expect("opened.length===2 && opened[1].id==='\(sink.requests[1].identifier)' && !opened[1].preserve")
        await script("send('read','bad-id'); send('read','\(valid)')")
        await settled()
        check(sink.removed == [valid], "read clears only matching delivered event")
        phase("refuse-post")
        sink.fail = true
        monitor.focusChanged()
        await expect("last.permission==='unavailable'")
        let unread = try? await api.snapshot().unread
        check(unread?.count == 1 && unread?.first?.claimed == true, "post failure retains in-app event")
        print("PASS  foreground silence, four distinct generic silent bodies, dedup, click/read and failed post fallback")

        foreground = true
        phase("idle")
        monitor.focusChanged()
        await settled()
        await expect("last.front && last.permission==='unavailable'")
        let flow = ReviewExit(page: page, api: api)
        check(await flow.state() == .idle, "idle exit")
        await script("work.exporting=true")
        check(await flow.state() == .exporting, "export protection")
        await script("work.exporting=false; work.submitting=true")
        check(await flow.state() == .submitting, "submit protection")
        await script("work.submitting=false; work.active=true")
        check(await flow.state() == .waiting, "unconfirmed start protection")
        for (mode, expected) in [("redirect", ReviewExit.State.unconfirmed), ("aggregating", .saving),
                                 ("queued", .waiting), ("multiple", .waiting)] {
            phase(mode)
            check(await flow.state() == expected, "exit state " + mode)
        }
        phase("reviewing")
        guard case .review(let job) = await flow.state() else { finish("pausable") }
        let active = ReviewExit.State.review(job)
        check(active.choices(closingWindow: true) == [.minimize, .pause, .cancel], "close options")
        check(active.choices(closingWindow: false) == [.pause, .cancel, .quit], "quit options")
        check(ReviewExit.State.exporting.choices(closingWindow: false) == [.wait, .quit] &&
              ReviewExit.State.saving.choices(closingWindow: true) == [.minimize, .cancel], "hold options")
        phase("other")
        check(!(await flow.pauseAndWait(job)), "switched version refused")
        phase("reject-pause")
        check(!(await flow.pauseAndWait(job)), "pause refusal keeps window")
        phase("save")
        let pause = Task { await flow.pauseAndWait(job) }
        await settled()
        await expect("refreshes===1 && work.active===true")
        check(await pause.value, "pause persisted")
        await expect("refreshes===2 && work.active===false")
        print("PASS  export, submission, queued, multiple, redirected, saving, version change, pause 409/202 and drain")
        finish()
    }
}
