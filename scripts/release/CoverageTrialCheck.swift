// Offscreen host for the trial's own launcher, embedded interpreter and WebKit page.
import AppKit
import WebKit

@main
@MainActor
private final class TrialCheck: NSObject, NSApplicationDelegate {
    let service = ReviewService()
    var window: NSWindow!
    var page: ReviewPage!

    static func main() {
        umask(0o077)
        let app = NSApplication.shared
        let check = TrialCheck()
        app.delegate = check
        app.setActivationPolicy(.prohibited)
        withExtendedLifetime(check) { app.run() }
    }

    func finish(_ message: String? = nil) -> Never {
        page?.close()
        service.stop()
        if let message {
            print("FAIL  \(message)")
            exit(1)
        }
        print("PASS  trial support directory, ephemeral loopback, private WebKit and coverage UI")
        exit(0)
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        let files = FileManager.default
        let work = URL(fileURLWithPath: files.currentDirectoryPath).resolvingSymlinksInPath()
        let support = files.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        let bundle = work.appendingPathComponent("文档自查·覆盖引导试用.app")
        let runtime = ReviewRuntime(bundle: bundle, support: support)
        guard work.deletingLastPathComponent().path == URL(fileURLWithPath: "/private/tmp").resolvingSymlinksInPath().path,
              work.lastPathComponent.hasPrefix("papercheck-release."),
              files.homeDirectoryForCurrentUser.resolvingSymlinksInPath().path == work.path + "/home",
              runtime.storage.resolvingSymlinksInPath().path ==
              work.path + "/home/Library/Application Support/PapercheckCoverageGuideTrial",
              !files.fileExists(atPath: runtime.storage.path),
              Bundle(url: bundle)?.bundleIdentifier == "local.papercheck.coverageGuideTrial"
        else { finish("trial isolation") }
        Task {
            try? await Task.sleep(for: .seconds(50))
            finish("launch timeout")
        }
        service.start(runtime: runtime) { url in
            guard url.host == "127.0.0.1", let port = url.port, port > 0 && port != 8765
            else { self.finish("trial loopback") }
            Task { await self.verify(url, runtime: runtime) }
        } failed: { self.finish($0) }
    }

    func verify(_ url: URL, runtime: ReviewRuntime) async {
        page = ReviewPage(origin: url, runtime: runtime)
        page.onFailure = { self.finish($0) }
        let view = page.webView
        window = NSWindow(contentRect: view.frame, styleMask: [.borderless], backing: .buffered, defer: false)
        window.contentView = view
        guard !window.isVisible, !view.configuration.websiteDataStore.isPersistent else { finish("WebKit") }
        page.load(session: service.session)
        let ready = """
        document.querySelector('#service-state')?.textContent.includes('已连接') &&
        document.querySelector('#model-state-text')?.textContent.includes('未配置') &&
        !state.modelConfigId && !!document.getElementById('scope-dialog') &&
        !!document.getElementById('coverage-dialog') &&
        !!document.querySelector('#coverage-dialog #btn-tour-coverage') &&
        !!document.querySelector('#scope-dialog #btn-tour-scope') &&
        !!document.querySelector('#inspect-dialog #btn-tour-inspect') &&
        !!document.querySelector('#review-terms-dialog #btn-tour-terms') &&
        !!document.getElementById('btn-review-terms') &&
        document.getElementById('file-input').accept.split(',').includes('.doc') &&
        !document.getElementById('cfg-call-limit') &&
        !!document.getElementById('cfg-thinking') &&
        document.getElementById('cfg-thinking').defaultChecked &&
        !!document.getElementById('terms-template-csv') &&
        !!document.getElementById('terms-template-xlsx') &&
        !!document.getElementById('inspect-send') &&
        document.querySelector('.brand strong')?.textContent.includes('试用版 3034')
        """
        while service.isRunning {
            if (try? await view.evaluateJavaScript(ready) as? Bool) == true { finish() }
            try? await Task.sleep(for: .milliseconds(100))
        }
        finish("service exited")
    }
}
