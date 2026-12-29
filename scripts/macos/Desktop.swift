import AppKit
import UserNotifications
import WebKit

@MainActor
private final class SystemNotifications: ReviewNotifications {
    // UNUserNotificationCenter requires an application bundle. Offscreen hosts
    // have no bundle identity and never instantiate a real notification center.
    let center: UNUserNotificationCenter? = {
        let identifiers = ["local.papercheck.workbench", "local.papercheck.desktop"]
        guard Bundle.main.bundleURL.pathExtension == "app",
              identifiers.contains(Bundle.main.bundleIdentifier ?? "") else { return nil }
        return .current()
    }()

    func permission() async -> ReviewPermission {
        guard let center else { return .unavailable }
        let settings = await center.notificationSettings()
        switch settings.authorizationStatus {
        case .notDetermined: return .unknown
        case .denied: return .denied
        case .authorized, .provisional:
            return settings.alertSetting == .enabled || settings.notificationCenterSetting == .enabled
                ? .granted : .denied
        default: return .unavailable
        }
    }

    func authorize() async -> ReviewPermission {
        guard let center else { return .unavailable }
        do {
            guard try await center.requestAuthorization(options: [.alert]) else { return .denied }
            return await permission()
        } catch { return .unavailable }
    }

    func post(_ request: UNNotificationRequest) async throws {
        guard let center else { throw CocoaError(.featureUnsupported) }
        try await center.add(request)
    }

    func clear(_ id: String) {
        center?.removeDeliveredNotifications(withIdentifiers: [id])
    }

    func openSettings() -> Bool {
        let address = "x-apple.systempreferences:com.apple.Notifications-Settings.extension"
        guard let url = URL(string: address) else { return false }
        return NSWorkspace.shared.open(url)
    }
}

@main
@MainActor
final class Desktop: NSObject, NSApplicationDelegate, NSWindowDelegate, UNUserNotificationCenterDelegate {
    private let service = ReviewService()
    private let notifications = SystemNotifications()
    private var window: NSWindow!
    private var page: ReviewPage?
    private var monitor: ReviewMonitor?
    private var exitFlow: ReviewExit?
    private var pendingOpen: String?
    private var checkingExit = false
    private var confirmedExit = false
    private var failed = false

    static func main() {
        umask(0o077)
        let app = NSApplication.shared
        let desktop = Desktop()
        app.delegate = desktop
        app.setActivationPolicy(.regular)
        withExtendedLifetime(desktop) { app.run() }
    }

    func applicationWillFinishLaunching(_ notification: Notification) {
        notifications.center?.delegate = self
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        configureMenu()
        NSWorkspace.shared.notificationCenter.addObserver(self, selector: #selector(didWake(_:)),
                                                         name: NSWorkspace.didWakeNotification, object: nil)
        window = ReviewWindow.make()
        window.delegate = self
        let label = NSTextField(labelWithString: "正在启动本机审稿服务…")
        let holder = window.contentView!
        label.translatesAutoresizingMaskIntoConstraints = false
        holder.addSubview(label)
        NSLayoutConstraint.activate([label.centerXAnchor.constraint(equalTo: holder.centerXAnchor),
                                     label.centerYAnchor.constraint(equalTo: holder.centerYAnchor)])
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        let runtime = ReviewRuntime.current
        service.start(runtime: runtime) { [weak self] origin in
            guard let self else { return }
            guard let api = self.service.activityClient() else {
                self.fail("无法确认本机审稿服务，请重新打开文档自查。")
                return
            }
            let page = ReviewPage(origin: origin, runtime: runtime)
            page.onFailure = { [weak self] message in self?.fail(message) }
            self.page = page
            self.monitor = ReviewMonitor(page: page, api: api, notifications: self.notifications,
                                         foreground: { [weak self] in self?.inFront == true })
            self.exitFlow = ReviewExit(page: page, api: api)
            if let id = self.pendingOpen {
                self.pendingOpen = nil
                self.monitor?.open(id)
            }
            ReviewWindow.prepare(page.webView, in: self.window)
            self.window.contentView = page.webView
            self.window.makeFirstResponder(page.webView)
            page.load(session: self.service.session)
        } failed: { [weak self] message in self?.fail(message) }
    }

    private func fail(_ message: String) {
        guard !failed else { return }
        failed = true
        monitor?.stop()
        page?.close()
        window.contentView = nil
        let alert = NSAlert()
        alert.messageText = "文档自查暂时无法使用"
        alert.informativeText = message
        alert.addButton(withTitle: "退出")
        alert.runModal()
        NSApp.terminate(nil)
    }

    private var inFront: Bool {
        NSApp.isActive && !NSApp.isHidden && window?.isVisible == true && !window.isMiniaturized
    }

    private func reveal() {
        guard let window else { return }
        NSApp.unhide(nil)
        if window.isMiniaturized { window.deminiaturize(nil) }
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        reveal()
        return true
    }

    func applicationDidBecomeActive(_ notification: Notification) { monitor?.focusChanged() }
    func applicationDidResignActive(_ notification: Notification) { monitor?.focusChanged() }
    func applicationDidHide(_ notification: Notification) { monitor?.focusChanged() }
    func applicationDidUnhide(_ notification: Notification) { monitor?.focusChanged() }
    func windowDidMiniaturize(_ notification: Notification) { monitor?.focusChanged() }
    func windowDidDeminiaturize(_ notification: Notification) { monitor?.focusChanged() }

    @objc private func didWake(_ notification: Notification) {
        monitor?.focusChanged()
        if inFront { page?.refreshActivity() }
    }

    nonisolated func userNotificationCenter(_ center: UNUserNotificationCenter,
        willPresent notification: UNNotification) async -> UNNotificationPresentationOptions {
        await inFront ? [] : [.banner, .list]
    }

    nonisolated func userNotificationCenter(_ center: UNUserNotificationCenter,
                                            didReceive response: UNNotificationResponse) async {
        let id = response.notification.request.identifier
        guard response.actionIdentifier == UNNotificationDefaultActionIdentifier,
              ReviewActivity.Notice.valid(id) else { return }
        await MainActor.run {
            reveal()
            if let monitor { monitor.open(id) } else { pendingOpen = id }
        }
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        guard !checkingExit, sender.attachedSheet == nil else { return false }
        guard !failed, let exitFlow else {
            NSApp.terminate(nil)
            return false
        }
        requestExit(exitFlow, closingWindow: true) { [weak self] quit in
            if quit { self?.quitNow() }
        }
        return false
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard !failed, !confirmedExit, let exitFlow else { return .terminateNow }
        guard !checkingExit, window.attachedSheet == nil else { return .terminateCancel }
        requestExit(exitFlow, closingWindow: false) { sender.reply(toApplicationShouldTerminate: $0) }
        return .terminateLater
    }

    private func quitNow() {
        confirmedExit = true
        NSApp.terminate(nil)
    }

    private func requestExit(_ flow: ReviewExit, closingWindow: Bool, reply: @escaping (Bool) -> Void) {
        checkingExit = true
        Task {
            defer { checkingExit = false }
            let state = await flow.state()
            guard window.attachedSheet == nil else { reply(false); return }
            guard state != .idle else { reply(true); return }
            reveal()
            let alert = NSAlert()
            alert.messageText = "任务仍在进行"
            alert.informativeText = state.explanation + (closingWindow
                ? "最小化后可继续工作，请让电脑保持唤醒并保持应用运行。"
                : "直接退出会停止本机服务，审查或导出可能中断。")
            let choices = state.choices(closingWindow: closingWindow)
            for choice in choices {
                let button = alert.addButton(withTitle: choice.rawValue)
                if choice == .cancel || choice == .wait { button.keyEquivalent = "\u{1b}" }
                if choice == .quit { button.hasDestructiveAction = true }
            }
            let selected = alert.runModal()
            let index = selected.rawValue - NSApplication.ModalResponse.alertFirstButtonReturn.rawValue
            guard choices.indices.contains(index) else { reply(false); return }
            let choice = choices[index]
            // End AppKit's terminateLater modal loop while the server drains work.
            reply(choice == .quit)
            if choice == .minimize { window.miniaturize(nil) }
            if choice == .pause, case .review(let job) = state { await pauseAndExit(flow, job) }
        }
    }

    private func pauseAndExit(_ flow: ReviewExit, _ job: ReviewActivity.Job) async {
        let waiting = NSAlert()
        waiting.messageText = "正在暂停，等待保存进度"
        waiting.informativeText = "已发出的检查结束后会保存进度并退出。选择留在应用后，已提交的暂停请求仍会生效。"
        waiting.addButton(withTitle: "留在应用")
        let task = Task { await flow.pauseAndWait(job) }
        waiting.beginSheetModal(for: window) { result in
            if result == .alertFirstButtonReturn { task.cancel() }
        }
        let ready = await task.value
        if window.attachedSheet === waiting.window { window.endSheet(waiting.window, returnCode: .stop) }
        guard !task.isCancelled else { return }
        if ready { quitNow(); return }
        page?.refreshActivity()
        let retry = NSAlert()
        retry.messageText = "已保留窗口"
        retry.informativeText = "任务状态已变化或保存尚未确认。请查看最新进度，等待清单或暂停保存完成后再退出。"
        retry.addButton(withTitle: "查看进度")
        retry.runModal()
    }

    func applicationWillTerminate(_ notification: Notification) {
        NSWorkspace.shared.notificationCenter.removeObserver(self)
        monitor?.stop()
        page?.close()
        service.stop()
    }

    private func configureMenu() {
        let bar = NSMenu()
        func menu(_ name: String) -> NSMenu {
            let item = bar.addItem(withTitle: name, action: nil, keyEquivalent: "")
            let menu = NSMenu(title: name)
            item.submenu = menu
            return menu
        }
        let app = menu("文档自查")
        app.addItem(withTitle: "关于文档自查", action: #selector(NSApp.orderFrontStandardAboutPanel(_:)), keyEquivalent: "")
        app.addItem(.separator())
        app.addItem(withTitle: "隐藏文档自查", action: #selector(NSApp.hide(_:)), keyEquivalent: "h")
        app.addItem(.separator())
        app.addItem(withTitle: "退出文档自查", action: #selector(NSApp.terminate(_:)), keyEquivalent: "q")
        let edit = menu("编辑")
        for (name, selector, key) in [("撤销", "undo:", "z"), ("重做", "redo:", "Z"),
                                      ("剪切", "cut:", "x"), ("复制", "copy:", "c"),
                                      ("粘贴", "paste:", "v"), ("全选", "selectAll:", "a")] {
            edit.addItem(withTitle: name, action: Selector(selector), keyEquivalent: key)
        }
        let windows = menu("窗口")
        windows.addItem(withTitle: "最小化", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        windows.addItem(withTitle: "关闭", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        NSApp.windowsMenu = windows
        NSApp.mainMenu = bar
    }
}
