// Compile beside Service.swift and ReviewPage.swift. The Python launcher supplies
// an isolated HOME and a disposable authenticated localhost session through stdin.
import AppKit
import WebKit

@MainActor
private final class FixturePage: ReviewPage {
    var root: URL!
    var pick: String?
    var save = false
    var selected = 0
    override func selectTermFile(_ completed: @escaping (URL?) -> Void) {
        selected += 1
        completed(pick.map { root.appendingPathComponent($0) })
    }
    override func selectTermDestination(_ ext: String, completed: @escaping (URL?) -> Void) {
        completed(save ? root.appendingPathComponent("template." + ext) : nil)
    }
    override func selectMaterials(directory: Bool, multiple: Bool, _ completed: @escaping ([URL]?) -> Void) {
        fatalError("Unexpected review document picker")
    }
    override func selectDestination(name: String, ext: String, completed: @escaping (URL?) -> Void) {
        fatalError("Unexpected review export")
    }
}

@main @MainActor
private final class ConfigCheck: NSObject, NSApplicationDelegate, NSWindowDelegate {
    let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
    let visible = CommandLine.arguments.contains("--interactive")
    var window: NSWindow!
    var page: FixturePage!
    var monitor: Any?
    static func main() {
        umask(0o077)
        let host = ConfigCheck()
        NSApplication.shared.delegate = host
        NSApp.setActivationPolicy(host.visible ? .regular : .prohibited)
        withExtendedLifetime(host) { NSApp.run() }
    }

    func applicationDidFinishLaunching(_ note: Notification) {
        guard root.path.hasPrefix("/private/tmp/pc3033-config."),
              FileManager.default.homeDirectoryForCurrentUser.resolvingSymlinksInPath().path ==
                  root.deletingLastPathComponent().appendingPathComponent("home").resolvingSymlinksInPath().path,
              let url = URL(string: readLine() ?? ""), url.host == "127.0.0.1", url.port != 8765,
              url.scheme == "http", let session = readLine(), session.count == 64 else { finish("isolation") }
        window = ReviewWindow.make()
        window.delegate = self
        window.title = "3033 词表与窗口测试"
        page = FixturePage(origin: url, workspace: root)
        page.onFailure = { self.finish($0) }
        page.root = root
        ReviewWindow.prepare(page.webView, in: window)
        window.contentView = page.webView
        let screen = NSScreen.main!.visibleFrame
        let origin = NSPoint(x: floor(screen.midX - 370), y: floor(screen.midY - 250))
        window.setFrame(NSRect(origin: origin, size: NSSize(width: 740, height: 500)), display: true)
        if visible {
            let bar = NSMenu()
            let menu = NSMenu(title: "Window")
            bar.addItem(withTitle: "Window", action: nil, keyEquivalent: "").submenu = menu
            menu.addItem(withTitle: "Zoom", action: #selector(NSWindow.performZoom(_:)), keyEquivalent: "z")
            menu.addItem(withTitle: "Close", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
            NSApp.mainMenu = bar
            window.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
            monitor = NSEvent.addLocalMonitorForEvents(matching: [.leftMouseDown, .leftMouseDragged, .leftMouseUp]) { event in
                if event.window === self.window {
                    print("mouse", event.type.rawValue, event.locationInWindow, self.window.frame,
                          "screen point", event.cgEvent?.location ?? .zero, "click count", event.clickCount)
                    fflush(stdout)
                }
                return event
            }
        }
        page.load(session: session)
        Task { await run() }
        Task {
            try? await Task.sleep(for: .seconds(visible ? 720 : 50))
            finish("test timed out")
        }
    }

    func windowDidMove(_ note: Notification) {
        if visible { print("moved", window.frame, NSScreen.screens.firstIndex(of: window.screen ?? NSScreen.main!) ?? -1); fflush(stdout) }
    }
    func windowDidResize(_ note: Notification) {
        if visible { print("resized", window.frame); fflush(stdout) }
    }
    func windowShouldClose(_ sender: NSWindow) -> Bool { finish() }
    func finish(_ error: String? = nil) -> Never {
        if let monitor { NSEvent.removeMonitor(monitor) }
        page?.close()
        if let error { print("FAIL", error); exit(1) }
        print("PASS native window layout, template save, picker, preview and cancellation")
        exit(0)
    }
    func expect(_ condition: String) async {
        for _ in 0..<140 {
            if (try? await page.webView.evaluateJavaScript(condition)) as? Bool == true { return }
            try? await Task.sleep(for: .milliseconds(50))
        }
        let reason = try? await page.webView.evaluateJavaScript("""
          [$('terms-status')?.textContent,$('terms-import-status')?.textContent,$('service-state')?.textContent].join('|')
          """)
        finish("\(condition) \(reason as? String ?? "")")
    }
    func click(_ id: String) async {
        await expect("Boolean($('\(id)')?.getClientRects().length && !$('\(id)').disabled)")
        _ = try? await page.webView.evaluateJavaScript("$('\(id)').click()")
    }
    func snapshot(_ name: String) async {
        do {
            let image = try await page.webView.takeSnapshot(configuration: nil)
            let rep = NSBitmapImageRep(data: image.tiffRepresentation!)!
            try rep.representation(using: .png, properties: [:])!.write(to: root.appendingPathComponent(name + ".png"))
        } catch { finish("snapshot") }
    }
    func run() async {
        await expect("document.getElementById('service-state')?.textContent.includes('已连接') === true")
        if !visible {
            _ = try? await page.webView.evaluateJavaScript("""
              Object.defineProperty(document,'hidden',{get:()=>false});document.dispatchEvent(new Event('visibilitychange'))
              """)
        }
        await click("tour-skip")
        let frame = window.frame
        let content = page.webView.frame
        let nativeHeight = frame.height - content.height
        guard nativeHeight > 0, window.styleMask.contains(.resizable), let host = page.webView.superview else {
            finish("native title bar missing")
        }
        for style in [NSWindow.ButtonType.closeButton, .miniaturizeButton, .zoomButton] {
            guard let button = window.standardWindowButton(style), button.isEnabled else { finish("traffic lights") }
            let point = button.convert(NSPoint(x: button.bounds.midX, y: button.bounds.midY), to: nil)
            guard host.hitTest(point) === button else { finish("traffic light obstructed") }
        }
        for x in [CGFloat(125), frame.width/2, frame.width-30] {
            for y in [frame.height-nativeHeight/2, content.maxY+1] {
                guard let target = host.hitTest(NSPoint(x: x, y: y)), target.mouseDownCanMoveWindow,
                      !target.isDescendant(of: page.webView) else { finish("web view intercepts native drag") }
            }
        }
        print("PASS six title points and three native buttons", frame, content, "screens", NSScreen.screens.count)
        await click("btn-open-settings")
        await expect("!$('cfg-endpoint').disabled && !$('cfg-endpoint').hidden")
        _ = try? await page.webView.evaluateJavaScript("""
           $('cfg-endpoint').value = 'https://api.deepseek.com';
           $('cfg-model').value = 'deepseek-flash'; $('cfg-model').dispatchEvent(new Event('input'))
           """)
        await expect("$('cfg-thinking').checked && !$('cfg-thinking').hidden")
        await snapshot("native-settings")
        await click("btn-close-settings")
        await click("btn-review-terms")
        await expect("!$('terms-import').disabled")
        await click("terms-template-csv")
        await expect("$('terms-status').textContent.includes('取消')")
        page.save = true
        for format in ["csv", "xlsx"] {
            await click("terms-template-" + format)
            await expect("$('terms-status').textContent.includes('template.\(format)')")
            page.pick = "template." + format
            await click("terms-import")
            await click("terms-pick")
            await expect("!$('terms-empty').hidden && $('terms-merge').disabled && $('terms-header').checked")
            await click("terms-import-cancel")
        }
        await click("terms-template-xlsx")
        await expect("$('terms-status').dataset.tone === 'error'")
        page.pick = "filled.csv"
        await click("terms-import")
        await click("terms-pick")
        await expect("$('terms-rows').children.length === 6 && !$('terms-merge').disabled")
        await snapshot("native-import")
        await click("terms-merge")
        await expect("$('terms-list').children.length === 3 && !$('terms-save').disabled && !pendingFile")
        await snapshot("native-draft")
        await click("terms-close")
        await click("terms-accept")
        await click("btn-review-terms")
        await expect("!$('terms-import').disabled && $('terms-save').disabled && !$('terms-list').querySelector('bdi')")
        await click("terms-close")
        if !visible { finish() }
        print("READY interactive drag fixture", frame)
        fflush(stdout)
    }
}
