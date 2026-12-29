// A hidden Mac host for the product's ReviewService and ReviewPage. Only use
// the synthetic directory prepared by verify_office.py. Refuse native panels.
import AppKit
import WebKit

@MainActor
private final class OfficePage: ReviewPage {
    override func selectDestination(name: String, ext: String, completed: @escaping (URL?) -> Void) {
        onFailure("unexpected export")
    }
    override func pickWorkspace(_ completed: @escaping (URL?) -> Void) { onFailure("unexpected workspace picker") }
    override func selectMaterials(directory: Bool, multiple: Bool, _ completed: @escaping ([URL]?) -> Void) {
        onFailure("unexpected material picker")
    }
}

private struct Fixture: Decodable {
    let versions: [String]
    let groupIds: [String]
}

@main
@MainActor
private final class OfficePreview: NSObject, NSApplicationDelegate {
    private let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
    private let service = ReviewService()
    private var page: OfficePage!
    private var window: NSWindow!
    private var fixture: Fixture!

    static func main() {
        umask(0o077)
        let app = NSApplication.shared
        let host = OfficePreview()
        app.delegate = host
        app.setActivationPolicy(.prohibited)
        withExtendedLifetime(host) { app.run() }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        let files = FileManager.default
        guard root.path.hasPrefix("/private/tmp/papercheck-office.") else { finish("fixture path") }
        guard files.homeDirectoryForCurrentUser.resolvingSymlinksInPath().path ==
              root.appendingPathComponent("home").resolvingSymlinksInPath().path else { finish("HOME isolation") }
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
            ['service-state','message','comparison-error','comparison-fallback',
             'office-status','office-hint','office-file','office-focus-label','office-focused-text',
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
            // Record the actual DOM bounds for the PNG color check, independent of display scale.
            let box = try await page.webView.evaluateJavaScript("""
                (() => {
                  const target = document.querySelector('#office-viewer .office-focus');
                  const r = target.getBoundingClientRect();
                  if (!target.contains(document.elementFromPoint(r.x + r.width/2, r.y + r.height/2))) return null;
                  return JSON.stringify([r.x/innerWidth,r.y/innerHeight,r.width/innerWidth,r.height/innerHeight]);
                })()
                """)
            guard let rect = box as? String else { finish("highlight is obscured: " + name) }
            print("BOX \(name) \(rect)")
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
        page = OfficePage(origin: origin, runtime: runtime)
        page.onFailure = { [weak self] message in self?.finish(message) }
        page.enableActivity { [weak self] action, _ in
            if action == .ready { self?.page.updateActivity(permission: "unavailable", front: false) }
        }
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1280, height: 900),
                          styleMask: [.borderless], backing: .buffered, defer: false)
        window.contentView = page.webView
        ReviewWindow.prepare(page.webView, in: window)
        guard !window.isVisible, !page.webView.configuration.websiteDataStore.isPersistent else { finish("session") }
        // Observe requests before the first app script runs. Never record query strings or payloads.
        let audit = """
            (() => {
              const send = window.fetch;
              window.officeRequests = [];
              performance.setResourceTimingBufferSize(2000);
              window.fetch = function(resource, options) {
                const url = new URL(resource.url || resource, location.href);
                const method = (options?.method || resource.method || 'GET').toUpperCase();
                const call = {local:url.origin === location.origin, path:url.pathname, method};
                if (call.path === '/api/office/preview') {
                  const body = JSON.parse(options.body);
                  call.source = body.locationId && body.fileIndex == null ? 'evidence' :
                      Number.isInteger(body.fileIndex) && !body.locationId ? 'file' : 'invalid';
                }
                officeRequests.push(call);
                return send.apply(this, arguments);
              };
            })()
            """
        page.webView.configuration.userContentController.addUserScript(WKUserScript(
            source: audit, injectionTime: .atDocumentStart, forMainFrameOnly: true))
        page.load(session: service.session)
        await expect("""
            $('service-state').textContent.includes('已连接') && !state.modelConfigId &&
            state.projectId==='abc' && ProjectDirectory.count()===4 && $('tour-layer').hidden
            """)
        print("PASS 隐藏的非持久 WKWebView 从独立随机端口重开项目，四份材料可用")
    }

    private func open(_ selector: String, _ file: String, version: String, evidence: Bool = true) async {
        await expect("document.querySelector('\(selector)')?.textContent.includes('只读预览')")
        await click(selector)
        await expect("""
            $('office-dialog').open && !$('office-viewer').hidden && $('office-fallback').hidden &&
            officeRequests.filter(r=>r.path==='/api/office/preview').at(-1)?.source==='\(evidence ? "evidence" : "file")' &&
            document.querySelector('#office-dialog .office-mode')?.textContent.includes('本机只读') &&
            $('office-file').textContent==='\(file)' && $('office-version').title===\(version) &&
            $('office-target').hidden===\(!evidence) && !!$('office-location').textContent===\(evidence) &&
            !$('office-viewer').isContentEditable &&
            !$('office-viewer').querySelector('input,textarea,[contenteditable],iframe,object,embed,a[href]')
            """)
    }

    private func close(_ selector: String) async {
        await click("#office-close")
        await expect("""
            !$('office-dialog').open && !$('office-viewer').childElementCount &&
            !$('office-focused-text').textContent && !$('office-file').textContent &&
            document.activeElement===document.querySelector('\(selector)')
            """)
    }

    private func paragraph(_ number: Int, _ sentence: String) async {
        await expect("""
            !$('office-viewer').hidden && $('office-address').value==='\(number)' &&
            $('office-focus-label').textContent==='第 \(number) 段' &&
            document.querySelectorAll('#office-viewer .office-focus').length===1 &&
            document.querySelector('#office-document p.office-focus .office-paragraph')?.textContent==='\(number)' &&
            document.querySelector('#office-document p.office-focus')?.textContent.endsWith('\(sentence)') &&
            $('office-focused-text').textContent.includes('\(sentence)')
            """)
    }

    private func cell(_ address: String, _ value: String) async {
        await expect("""
            !$('office-viewer').hidden && $('office-address').value==='\(address)' &&
            $('office-sheet').selectedOptions[0]?.text==='入组统计' &&
            $('office-focus-label').textContent==='入组统计!\(address)' &&
            $('office-focused-text').textContent==='\(value)' &&
            document.querySelectorAll('#office-viewer .office-focus').length===1 &&
            document.querySelector('#office-grid td.office-focus[data-address="\(address)"]')?.textContent==='\(value)'
            """)
    }

    private func history() async {
        await click("#btn-history-home")
        await expect("""
            document.querySelectorAll('#history-list .history-item').length===6 &&
            document.querySelectorAll('#history-list .comparison-link').length===4
            """)
    }

    private func compactSheet() async {
        window.setContentSize(NSSize(width: 740, height: 500))
        await expect("""
            innerWidth===740 && innerHeight===500 &&
            $('office-dialog').scrollWidth <= $('office-dialog').clientWidth+1 &&
            [$('office-close'),$('office-go'),$('office-target'),document.querySelector('#office-grid .office-focus')]
            .every(node=>{
                const r=node.getBoundingClientRect();
                return node.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2));
            })
            """)
        await cell("B2", "108")
        window.setContentSize(NSSize(width: 1280, height: 900))
        await expect("innerWidth===1280 && innerHeight===900")
    }

    private func single() async {
        await history()
        await search("history-search", "临床试验报告.docx")
        await expect("document.querySelectorAll('#history-list .history-item').length===2")
        await click("#history-list .history-item > button", index: 1)
        let version = "'\(fixture.versions[0])'"
        await expect("""
            document.body.dataset.page==='results' && state.currentTask.documentVersion===\(version) &&
            $('results-office-file').length===2 && $('results-office-file').value==='0'
            """)
        await open("#results-office", "临床试验报告.docx", version: version, evidence: false)
        await expect("$('office-document')?.textContent.includes('本研究共纳入118例受试者。')")
        await close("#results-office")
        await script("""
            $('results-office-file').value='1';
            $('results-office-file').dispatchEvent(new Event('change',{bubbles:true}))
            """)
        await open("#results-office", "附表.xlsx", version: version, evidence: false)
        await cell("A1", "研究编号")
        await click("#office-grid td[data-address=\"B2\"]")
        await cell("B2", "108")
        await close("#results-office")
        print("PASS 从历史打开首轮单稿清单，切换原稿和佐证文件，点击附表 B2 读到 108")

        let row = """
            [...$('findings-body').rows].find(row => row.querySelector('.col-excerpt').textContent.includes('118') &&
                row.querySelector('.col-related').textContent.includes('B2'))?.querySelector('.col-source .loc-link')
            """
        await expect("!!(\(row))")
        await script("(\(row)).click()")
        let source = "#evidence-body .is-source .office-open"
        let related = "#evidence-body .is-related .office-open"
        await expect("state.evidence.open && document.querySelectorAll('#evidence-body .office-open').length===2")
        await open(source, "临床试验报告.docx", version: version)
        await paragraph(4, "本研究共纳入118例受试者。")
        await screenshot("01-单稿原文第4段")
        await search("office-address", "5")
        await click("#office-go")
        await paragraph(5, "完成研究的人数为105例。")
        await click("#office-target")
        await paragraph(4, "本研究共纳入118例受试者。")
        await close(source)
        await expect("state.evidence.open && !$('evidence-panel').hidden")
        await open(related, "附表.xlsx", version: version)
        await cell("B2", "108")
        await screenshot("02-单稿佐证B2")
        await compactSheet()
        await search("office-address", "Z99")
        await click("#office-go")
        await expect("!$('office-validation').hidden && $('office-focus-label').textContent==='入组统计!B2'")
        await search("office-address", "$c$2")
        await click("#office-go")
        await cell("C2", "105")
        await click("#office-target")
        await cell("B2", "108")
        await close(related)
        await click("#btn-evidence-back-list")
        await expect("!state.evidence.open && document.body.dataset.page==='results'")
        print("PASS 直接高亮 Word 第 4 段和入组统计 B2，740×500 可见目标与控件，支持手动跳转、越界提示和回到证据")
    }

    private func rounds() async {
        await history()
        await search("history-search", "临床试验报告.docx")
        await expect("document.querySelectorAll('#history-list .round-diff-link').length===2")
        await click("#history-list .round-diff-link")
        await click("#round-diff-run")
        await expect("!$('round-diff-results').hidden && $('round-diff-list').children.length===5")
        await click("#round-diff-filters [data-state=\"已解决\"]")
        await expect("""
            $('round-diff-list').children.length===1 &&
            $('round-diff-list').firstElementChild.dataset.state==='已解决'
            """)
        for i in 0...1 {
            let side = i == 0 ? "before" : "after"
            let label = i == 0 ? "前轮" : "后轮"
            let value = i == 0 ? "108" : "118"
            let path = i == 0 ? "项目资料/附表.xlsx" : "项目资料/修订版 2/附表.xlsx"
            await click("#round-diff-list .round-diff-ref[data-side=\"\(side)\"][data-index=\"1\"]")
            await expect("""
                $('round-diff-evidence').open && $('round-diff-fallback').textContent==='已核对\(label)原文位置' &&
                $('round-diff-path').textContent==='\(path)' && $('round-diff-location').textContent==='入组统计!B2'
                """)
            await open("#round-diff-office", "附表.xlsx", version: "'\(fixture.versions[i])'")
            await expect("""
                $('office-file').title==='\(path)' && $('office-version').textContent.includes('\(label)') &&
                $('office-location').textContent.includes('入组统计!B2')
                """)
            await cell("B2", value)
            await screenshot(i == 0 ? "03-前轮B2为108" : "04-后轮B2为118")
            await close("#round-diff-office")
            await expect("$('round-diff-evidence').open && $('round-diff-path').textContent==='\(path)'")
            await click("#round-diff-evidence-close")
        }
        await click("#round-diff-close")
        await expect("!$('round-diff-dialog').open && document.body.dataset.page==='history'")
        print("PASS 比较两轮问题中，同一已解决问题的前轮 B2 高亮 108，后轮修订版 B2 高亮 118")
    }

    private func comparison() async {
        await search("history-search", "")
        await expect("document.querySelectorAll('#history-list .comparison-link').length===4")
        await click("#history-list .comparison-link", index: 3)
        await expect("""
            $('comparison-dialog').open && !$('comparison-results').hidden &&
            $('comparison-members').textContent.includes('\(fixture.groupIds[0])') &&
            $('comparison-list').children.length===2
            """)
        await search("comparison-search", "118")
        await expect("$('comparison-list').children.length===1")
        for i in 0...1 {
            let file = i == 0 ? "临床报告.docx" : "试验报告.docx"
            let value = i == 0 ? "118" : "108"
            await click(i == 0 ? "#comparison-list .comparison-ref" : "#comparison-next")
            await expect("""
                $('comparison-evidence').open && $('comparison-fallback').textContent.includes('已核对') &&
                $('comparison-evidence-path').textContent.endsWith('/\(file)') &&
                $('comparison-original').textContent.includes('\(value)')
                """)
            await open("#comparison-office", file, version: "$('comparison-version').querySelector('p').textContent")
            await expect("$('office-file').title===$('comparison-evidence-path').textContent")
            await paragraph(5, "同一批受试者最终入组 \(value) 例。")
            await screenshot(i == 0 ? "05-互查临床报告118例" : "06-互查试验报告108例")
            await close("#comparison-office")
            await expect("$('comparison-evidence').open && $('comparison-original').textContent.includes('\(value)')")
        }
        await click("#comparison-evidence-close")
        await expect("$('comparison-dialog').open && $('comparison-search').value==='118'")
        await click("#comparison-close")
        print("PASS 互查双方分别高亮对应报告第 5 段的 118 例和 108 例，关闭后保留证据位置和筛选")
    }

    private func run() async {
        await load()
        await single()
        await rounds()
        await comparison()
        await expect("""
            !state.modelConfigId && !state.submitting && !$('office-dialog').open &&
            !officeRequests.some(r=>r.source==='invalid') &&
            officeRequests.every(r=>r.local && (r.method==='GET' ||
                (r.method==='POST' && ['/api/office/preview','/api/round-diff','/api/round-diff/evidence',
                    '/api/reviews/activity/read','/api/reviews/activity/claim'].includes(r.path))) &&
                (!r.path.startsWith('/api/model/') || r.path==='/api/model/profiles')) &&
            performance.getEntriesByType('resource').every(e=>{
                const url=new URL(e.name);
                return url.origin===location.origin && (!url.pathname.startsWith('/api/model/') ||
                    url.pathname==='/api/model/profiles') && !url.pathname.startsWith('/api/materials/') &&
                    !['/api/reviews/materials','/api/reviews/start','/api/reviews/upload','/api/reviews'].includes(url.pathname);
            })
            """)
        guard !window.isVisible, !page.isSaving, page.webView.url == page.origin else { finish("final state") }
        print("PASS 预览仅访问本机隔离服务，全程未上传材料、启动新审查、调用模型或导出文件")
        finish()
    }
}
