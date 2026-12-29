// Use the production service, WebKit page and WKDownload delegate. Replace
// only the destination picker, and never order this test window on screen.
import AppKit
import WebKit

@MainActor
private final class TriagePage: ReviewPage {
    var destination: ((URL?) -> Void)?
    var proposals: [(String, String)] = []
    var stages: [URL] = []

    override func download(_ download: WKDownload, decideDestinationUsing response: URLResponse,
                           suggestedFilename: String, completionHandler: @escaping @MainActor (URL?) -> Void) {
        super.download(download, decideDestinationUsing: response, suggestedFilename: suggestedFilename) { url in
            if let url { self.stages.append(url) }
            completionHandler(url)
        }
    }

    override func selectDestination(name: String, ext: String, completed: @escaping (URL?) -> Void) {
        proposals.append((name, ext))
        destination = completed
    }

    override func pickWorkspace(_ completed: @escaping (URL?) -> Void) {
        onFailure("unexpected directory picker")
    }

    override func selectMaterials(directory: Bool, multiple: Bool, _ completed: @escaping ([URL]?) -> Void) {
        onFailure("unexpected file picker")
    }
}

@main
@MainActor
private final class VerifyTriage: NSObject, NSApplicationDelegate {
    private let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
    private let service = ReviewService()
    private var page: TriagePage!
    private var window: NSWindow!

    static func main() {
        umask(0o077)
        let app = NSApplication.shared
        let host = VerifyTriage()
        app.delegate = host
        app.setActivationPolicy(.prohibited)
        withExtendedLifetime(host) { app.run() }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        let files = FileManager.default
        guard root.path.hasPrefix("/private/tmp/papercheck-triage."), root.pathComponents.count == 4,
              (try? root.resourceValues(forKeys: [.isSymbolicLinkKey]))?.isSymbolicLink == false,
              files.homeDirectoryForCurrentUser.resolvingSymlinksInPath().path ==
              root.appendingPathComponent("home").resolvingSymlinksInPath().path,
              ProcessInfo.processInfo.environment["TMPDIR"] == root.path + "/tmp/"
        else { finish("sandbox isolation") }
        Task { try? await Task.sleep(for: .seconds(130)); finish("timeout") }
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
        for _ in 0..<145 {
            if (try? await page.webView.evaluateJavaScript(js)) as? Bool == true { return }
            try? await Task.sleep(for: .milliseconds(65))
        }
        let detail = try? await page.webView.evaluateJavaScript("""
            ['service-state','message','review-range','review-candidates','formal-sources','triage-status',
             'triage-state','triage-error','triage-evidence-status','office-status','office-hint','export-status']
            .map(id=>document.getElementById(id)?.textContent?.trim() || '').concat([
              window.qa?.error, document.body.dataset.page, innerWidth, innerHeight]).join(' | ')
            """)
        finish("timeout \(js) \(detail as? String ?? "")")
    }

    private func script(_ js: String) async {
        do { _ = try await page.webView.evaluateJavaScript(js + ";true") }
        catch { finish("interaction " + error.localizedDescription) }
    }

    private func click(_ selector: String) async {
        let item = "document.querySelector('\(selector)')"
        await expect("!!\(item)?.getClientRects().length && !\(item).disabled && !\(item).closest('[inert]')")
        await script("\(item).scrollIntoView({block:'nearest',inline:'nearest',behavior:'instant'})")
        await expect("qa.visible(\(item))")
        await script("\(item).click()")
    }

    private func size(_ width: Int, _ height: Int) async {
        window.setContentSize(NSSize(width: width, height: height))
        await expect("""
            innerWidth===\(width) && innerHeight===\(height) &&
            qa.fits('dialog[open],#triage-content,#triage-actions,#triage-scroll,#triage-filters,#triage-export')
            """)
    }

    private func snapshot(_ name: String) async {
        try? await Task.sleep(for: .milliseconds(260))
        guard !window.isVisible else { finish("visible window") }
        do {
            let config = WKSnapshotConfiguration()
            config.rect = page.webView.bounds
            config.snapshotWidth = NSNumber(value: Double(config.rect.width))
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
        guard runtime.storage.resolvingSymlinksInPath().path.hasPrefix(root.resolvingSymlinksInPath().path + "/")
        else { finish("storage isolation") }
        guard let fixture = try? Data(contentsOf: root.appendingPathComponent("fixture.json"))
        else { finish("missing fixture") }
        let origin: URL = await withCheckedContinuation { done in
            service.start(runtime: runtime, port: 0) { done.resume(returning: $0) }
                failed: { _ in self.finish("service boot") }
        }
        guard let port = origin.port, port > 1024, port != 8765, origin.host == "127.0.0.1"
        else { finish("origin") }
        page = TriagePage(origin: origin, runtime: runtime)
        page.onFailure = { [weak self] message in self?.finish(message) }
        page.enableActivity { [weak self] action, _ in
            if action == .ready { self?.page.updateActivity(permission: "unavailable", front: false) }
        }
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1280, height: 900),
                          styleMask: [.borderless], backing: .buffered, defer: false)
        window.contentView = page.webView
        ReviewWindow.prepare(page.webView, in: window)
        guard !window.isVisible, !page.webView.configuration.websiteDataStore.isPersistent else { finish("session") }
        let audit = """
            (() => {
              const fixture = JSON.parse(new TextDecoder().decode(
                Uint8Array.from(atob('\(fixture.base64EncodedString())'), c=>c.charCodeAt(0))));
              const qa = window.qa = {...fixture, decisions:[], downloads:[], lookups:[], lists:0, error:'',
                visible(n) {
                  if (!n?.getClientRects().length) return false;
                  const r = n.getBoundingClientRect();
                  return n.contains(document.elementFromPoint(r.x+r.width/2, r.y+r.height/2));
                },
                fits(sel) {
                  return [...document.querySelectorAll(sel)].every(n=>!n.clientWidth || n.scrollWidth<=n.clientWidth+1);
                },
                same(data) {return Object.entries(fixture.ids).every(([key,value])=>data?.[key]===value)}
              };
              const send = window.fetch;
              performance.setResourceTimingBufferSize(1000);
              addEventListener('error', () => {qa.error = 'page error'});
              addEventListener('unhandledrejection', () => {qa.error = 'unhandled rejection'});
              window.fetch = function(resource, options) {
                const url = new URL(resource.url || resource, location.href);
                const method = (options?.method || resource.method || 'GET').toUpperCase();
                const path = url.pathname;
                const review = '/api/reviews/' + qa.ids.taskId;
                const feedback = ['/api/triage/list','/api/triage/decide','/api/triage/download'].includes(path);
                const safe = ['/api/office/preview','/api/reviews/activity/read','/api/reviews/activity/claim',
                              '/api/projects/triageqa/materials/current','/api/materials/release'].includes(path);
                const reject = () => { qa.error = 'unexpected ' + method + ' ' + path; throw Error(qa.error) };
                if (url.origin !== location.origin ||
                    (path.startsWith('/api/model/') && path !== '/api/model/profiles') ||
                    !(method === 'GET' || (method === 'POST' && (feedback || safe || path === review+'/download'))))
                  return reject();
                if (feedback || path === review+'/download') {
                  const data = JSON.parse(options.body);
                  if (!qa.same(data)) return reject();
                  if (path.endsWith('/list')) qa.lists++;
                  if (path.endsWith('/decide')) qa.decisions.push(data);
                  if (path.endsWith('/download')) qa.downloads.push(data);
                }
                if (path === review+'/evidence') {
                  const query = Object.fromEntries(url.searchParams);
                  if (!qa.same(query) || !query.findingId.startsWith('candidate-')) return reject();
                  qa.lookups.push(query.locationId);
                }
                return send.apply(this, arguments);
              };
            })()
            """
        page.webView.configuration.userContentController.addUserScript(WKUserScript(
            source: audit, injectionTime: .atDocumentStart, forMainFrameOnly: true))
        page.load(session: service.session)
        await expect("""
            $('service-state').textContent.includes('已连接') && !state.modelConfigId && !qa.error &&
            state.projectId===qa.ids.projectId && projects.length===1 && historyRows.length===2 &&
            historyRows.some(row=>row.taskId===qa.ids.taskId) && historyRows.some(row=>row.taskId===qa.failedId) &&
            $('tour-layer').hidden
            """)
        guard page.workFolder?.path == root.appendingPathComponent("临床药理合成项目").resolvingSymlinksInPath().path
        else { finish("work folder") }
        print("PASS 私有随机端口与非持久 WKWebView 从新进程重开唯一的合成项目")
    }

    private func history(failed: Bool) async {
        await click("#btn-history-home")
        await expect("document.body.dataset.page==='history' && document.querySelectorAll('.history-item').length===2")
        guard let tid = try? await page.webView.evaluateJavaScript(failed ? "qa.failedId" : "qa.ids.taskId") as? String,
              !tid.isEmpty, tid.allSatisfy({ $0.isASCII && ($0.isLetter || $0.isNumber || $0 == "-") })
        else { finish("history selection") }
        await click("#history-list .history-item[data-task=\"\(tid)\"] > button")
    }

    private func failure() async {
        await history(failed: true)
        await expect("""
            state.currentTask?.taskId===qa.failedId && state.currentTask.status==='failed' &&
            !$('failed-section').hidden && !$('failed-details').hidden &&
            $('failed-reason').textContent.includes('JSON') && !$('failed-reason').textContent.includes('密钥') &&
            $('failed-progress').textContent.includes('正文有效返回 0 / 1 批') &&
            $('failed-progress').textContent.includes('已计 1 次请求') &&
            !$('btn-retry').disabled && !$('btn-check-config').disabled && !$('failed-section').textContent.includes('rejected-synthetic')
            """)
        await click("#failed-details summary")
        await expect("""
            $('failed-details').open && $('failed-details').textContent.includes('invalid_json') &&
            $('failed-details').textContent.includes('失败 1 批') && !$('results-panel').getClientRects().length
            """)
        await snapshot("00-失败记录与安全诊断")
        await click("#btn-check-config")
        await expect("$('settings-overlay').open && !$('btn-test-settings').hidden && !state.modelConfigId")
        await click("#btn-close-settings")
        await expect("!$('settings-overlay').open && state.currentTask.taskId===qa.failedId && !qa.error")
        print("PASS 失败记录显示 JSON 诊断、有效返回 0 / 1 批、请求次数、失败详情与模型设置，未重复送审")
    }

    private func summary() async {
        await history(failed: false)
        await expect("""
            document.body.dataset.page==='results' && qa.same(state.currentTask) &&
            state.currentTask.status==='completed' && state.currentTier==='strict' &&
            state.currentResultId===qa.ids.resultId && state.resultHeader && !qa.lists &&
            $('coverage-note').hidden && $('review-mode').textContent.includes('AI 已复核') &&
            !$('review-summary').hidden && !$('triage-open').hidden &&
            $('results-count').textContent.includes('23 条（Error 3 / Warning 20）') &&
            $('review-range').textContent.includes('19 / 19 个章节') &&
            $('review-range').textContent.includes('有效返回 1 / 1 批') &&
            ['返回 23 条','初核通过 16 条','转人工 6 条','过滤 1 条'].every(t=>$('review-candidates').textContent.includes(t)) &&
            ['AI 16 条','本地规则 7 条','共同命中 0 条'].every(t=>$('formal-sources').textContent.includes(t)) &&
            state.allFindings.length===qa.formal && $('findings-body').rows.length===qa.formal
            """)
        await script("qa.issued = JSON.stringify(state.allFindings)")
        await snapshot("01-送审范围与清单来源")
        await click("#review-breakdown")
        await expect("""
            !$('review-details').hidden && $('review-details').textContent.includes('失败 0 批') &&
            $('review-details').textContent.includes(qa.summary.exclusions[0].reason) &&
            !$('review-details').textContent.includes('rejected-synthetic')
            """)
        await snapshot("02-核验详情")
        await click("#review-breakdown")
        await script("$('tier-select').value='standard';$('tier-select').dispatchEvent(new Event('change',{bubbles:true}))")
        await expect("""
            state.currentTier==='standard' && state.allFindings.length<qa.formal &&
            $('formal-sources').textContent.includes('AI 0 条') && $('review-candidates').textContent.includes('转人工 6 条')
            """)
        await script("$('tier-select').value='strict';$('tier-select').dispatchEvent(new Event('change',{bubbles:true}))")
        await expect("state.currentTier==='strict' && JSON.stringify(state.allFindings)===qa.issued")
        print("PASS 19 章 1 批已复核，23 候选分为通过 16、转人工 6、过滤 1，切档后恢复 16 条 AI 与 7 条本地意见")
    }

    private func openList(_ expected: String) async {
        await click("#triage-open")
        await expect("""
            $('triage-dialog').open && !$('triage-content').hidden && $('triage-error').hidden &&
            $('triage-dialog').getAttribute('aria-busy')==='false' &&
            $('triage-file').textContent.includes(qa.ids.documentVersion.slice(-8)) &&
            $('triage-list').children.length===6 && $('triage-state').textContent==='\(expected)' &&
            $('triage-select').value===qa.items[0].id &&
            [...$('triage-list').children].every((n,i)=>n.textContent.includes(qa.items[i].reason)) &&
            $('triage-reason').textContent===qa.items[0].reason &&
            $('triage-check').querySelector('p').textContent===qa.items[0].checkReason &&
            $('triage-refs').children.length===2 &&
            [...$('triage-refs').children].every((n,i)=>{
              const ref = i ? qa.items[0].related[0] : qa.items[0].source;
              return n.textContent.includes(ref.excerpt) && n.textContent.includes(ref.section);
            }) && !$('triage-dialog').textContent.includes('rejected-synthetic')
            """)
    }

    private func evidence() async {
        await openList("待核实")
        await expect("""
            qa.lists===1 && document.querySelector('[data-filter="pending"]').getAttribute('aria-label')==='待核实 6 条' &&
            qa.visible($('triage-xlsx')) && qa.visible($('triage-docx'))
            """)
        await snapshot("03-待核原因和原文引文")
        await click("#triage-refs .triage-ref:first-child")
        for i in 0...1 {
            if i == 1 { await click("#triage-next") }
            await script("qa.ref = \(i)===0 ? qa.items[0].source : qa.items[0].related[0]")
            await expect("""
                $('triage-evidence').open && $('triage-evidence-status').textContent==='已核对本轮原文位置' &&
                qa.lookups.at(-1)===qa.ref.locationId && $('triage-evidence-heading').textContent.includes('\(i+1) / 2') &&
                $('triage-evidence-body').querySelector('.evidence-excerpt')?.textContent.includes(qa.ref.excerpt) &&
                $('triage-previous').disabled===\(i == 0) && $('triage-next').disabled===\(i == 1)
                """)
            await snapshot(i == 0 ? "04-主位置回看" : "06-对照位置回看")
            if i == 0 {
                await click("#triage-evidence-body .office-open")
                await expect("""
                    $('office-dialog').open && !$('office-viewer').hidden && $('office-fallback').hidden &&
                    $('office-version').title===qa.ids.documentVersion && !$('office-viewer').isContentEditable &&
                    $('office-address').value===String(qa.ref.paragraphNo) &&
                    document.querySelector('#office-document p.office-focus')?.textContent.endsWith(qa.ref.excerpt) &&
                    $('office-focused-text').textContent.includes(qa.ref.excerpt)
                    """)
                await snapshot("05-原稿只读定位")
                await click("#office-close")
                await expect("!$('office-dialog').open && $('triage-evidence').open")
            }
        }
        await click("#triage-previous")
        await expect("""
            qa.lookups.length===3 && qa.lookups.at(-1)===qa.items[0].source.locationId &&
            $('triage-evidence-status').textContent==='已核对本轮原文位置'
            """)
        await click("#triage-return")
        await expect("!$('triage-evidence').open && $('triage-dialog').open && $('triage-select').value===qa.items[0].id")
        print("PASS 待核原因、模型理由、主位置与对照位置逐项匹配，双向回看并打开同一版本的只读原稿段落")
    }

    private func decide(_ key: String, _ label: String, _ index: Int, _ revision: Int) async {
        await expect("$('triage-select').value===qa.items[\(index)].id && $('triage-reason').textContent===qa.items[\(index)].reason")
        await click("#triage-actions [data-decision=\"\(key)\"]")
        await expect("""
            $('triage-dialog').getAttribute('aria-busy')==='false' && $('triage-error').hidden &&
            $('triage-status').textContent.includes('已保存 · \(label)') && $('triage-state').textContent==='\(label)' &&
            qa.decisions.length===\(revision) && qa.decisions.at(-1).revision===\(revision-1) &&
            qa.decisions.at(-1).decision==='\(key)' && qa.decisions.at(-1).candidateId===qa.items[\(index)].id &&
            JSON.stringify(state.allFindings)===qa.issued && $('coverage-note').hidden
            """)
    }

    private func download(_ ext: String, label: String, filter: String? = nil) async {
        let oldCount = page.proposals.count
        if let filter {
            await expect("document.querySelector('#triage-filters [aria-pressed=true]')?.dataset.filter==='\(filter)'")
            await click("#triage-" + ext)
        } else {
            await click(ext == "xlsx" ? "#btn-export-excel" : "#btn-export-word")
            await expect("""
                !$('export-panel').hidden && $('export-tier-note').textContent.includes('严格档全部 23 条') &&
                $('export-ids-note').textContent.includes(qa.ids.resultId) && $('export-path').value.endsWith('.\(ext)')
                """)
            if ext == "xlsx" { await snapshot("11-严格档正式清单导出") }
            await click("#btn-export-confirm")
        }
        for _ in 0..<200 {
            if page.destination != nil { break }
            try? await Task.sleep(for: .milliseconds(60))
        }
        guard let complete = page.destination, page.isSaving, page.proposals.count == oldCount + 1,
              let (name, kind) = page.proposals.last, kind == ext, name.hasSuffix("." + ext),
              name.contains(filter == nil ? "审查清单" : "人工核实"),
              page.stages.count == oldCount + 1, let staged = page.stages.last,
              staged.lastPathComponent == "review." + ext else { finish("WKDownload \(label).\(ext)") }
        let files = FileManager.default
        let folder = staged.deletingLastPathComponent()
        guard UUID(uuidString: folder.lastPathComponent) != nil,
              folder.deletingLastPathComponent().path == files.temporaryDirectory.path,
              let attrs = try? files.attributesOfItem(atPath: folder.path),
              attrs[.posixPermissions] as? Int == 0o700, files.fileExists(atPath: staged.path)
        else { finish("private staging") }
        let url = root.appendingPathComponent("downloads/\(label).\(ext)")
        page.destination = nil
        complete(url)
        await expect("""
            $('message').textContent.includes('已保存「\(label).\(ext)」') &&
            qa.downloads.length===\(oldCount+1) && qa.downloads.at(-1).format==='\(ext)'
            """)
        if let filter {
            await expect("$('triage-dialog').open && qa.downloads.at(-1).filter==='\(filter)' && qa.downloads.at(-1).revision===1")
        } else {
            await expect("$('export-panel').hidden && qa.downloads.at(-1).tier==='strict' && !qa.downloads.at(-1).filter")
        }
        guard !page.isSaving, !files.fileExists(atPath: folder.path), files.fileExists(atPath: url.path)
        else { finish("save completion") }
    }

    private func feedback() async {
        await decide("accepted", "已采纳", 0, 1)
        await expect("""
            document.querySelector('[data-filter="accepted"]').getAttribute('aria-label')==='已采纳 1 条' &&
            document.querySelector('[data-filter="pending"]').getAttribute('aria-label')==='待核实 5 条'
            """)
        for ext in ["xlsx","docx"] { await download(ext, label: "全部候选", filter: "all") }
        await click("#triage-filters [data-filter=\"accepted\"]")
        await expect("""
            $('triage-list').children.length===1 && $('triage-select').value===qa.items[0].id &&
            $('triage-export-note').textContent.includes('已采纳候选 1 条')
            """)
        await snapshot("07-已采纳清单单独导出")
        for ext in ["xlsx","docx"] { await download(ext, label: "已采纳", filter: "accepted") }
        await click("#triage-filters [data-filter=\"ignored\"]")
        await expect("!$('triage-empty').hidden && $('triage-xlsx').disabled && $('triage-docx').disabled")
        await click("#triage-filters [data-filter=\"all\"]")
        await click("#triage-list button:nth-child(2)")
        await decide("ignored", "已忽略", 1, 2)
        await click("#triage-list button:nth-child(3)")
        await decide("falsePositive", "误判", 2, 3)
        await size(740, 500)
        await expect("""
            $('triage-list').offsetWidth>0 && $('triage-select').offsetWidth===0 &&
            document.querySelector('#triage-actions [data-decision="pending"]').offsetWidth>0 &&
            [$('triage-xlsx'),$('triage-docx')].every(button=>qa.visible(button) &&
               button.getBoundingClientRect().bottom <= $('triage-dialog').getBoundingClientRect().bottom)
            """)
        await snapshot("08-小窗口标记误判与恢复")
        await decide("pending", "待核实", 2, 4)
        await size(390, 780)
        await expect("$('triage-select').offsetWidth>0 && $('triage-list').offsetWidth===0")
        await script("$('triage-select').selectedIndex=1;$('triage-select').dispatchEvent(new Event('change',{bubbles:true}))")
        await expect("$('triage-state').textContent==='已忽略'")
        await decide("pending", "待核实", 1, 5)
        await script("$('triage-select').selectedIndex=5;$('triage-select').dispatchEvent(new Event('change',{bubbles:true}))")
        await expect("""
            $('triage-reason').textContent===qa.items[5].reason && $('triage-refs').children.length===2 &&
            qa.fits('#triage-dialog,#triage-refs,.triage-ref') && qa.visible($('triage-xlsx')) &&
            !$('triage-status').textContent.includes('候选 02')
            """)
        await snapshot("09-窄屏实测数据复核")
        await size(1280, 900)
        await click("#triage-close")
        await expect("!$('triage-dialog').open && !$('triage-list').childElementCount && !qa.error")
        await openList("已采纳")
        await expect("""
            qa.lists===2 && document.querySelector('[data-filter="pending"]').getAttribute('aria-label')==='待核实 5 条' &&
            [...$('triage-list').children].slice(1).every(n=>n.textContent.includes('待核实')) &&
            JSON.stringify(state.allFindings)===qa.issued
            """)
        await snapshot("10-重开核实记录")
        await click("#triage-close")
        print("PASS 采纳、忽略、标记误判及两次恢复共五次修订，清单重开后保留一条已采纳和五条待核实")
        print("PASS 740×500 小窗口和 390×780 窄屏完成记录和恢复，候选列表及下拉选择均可操作")
    }

    private func run() async {
        await load()
        await failure()
        await summary()
        await evidence()
        await feedback()
        for ext in ["xlsx","docx"] { await download(ext, label: "正式清单") }
        await expect("""
            !qa.error && !state.modelConfigId && !state.submitting && !state.export.open &&
            qa.downloads.length===6 && qa.lists===2 && qa.decisions.length===5 &&
            qa.same(state.currentTask) && $('coverage-note').hidden && JSON.stringify(state.allFindings)===qa.issued &&
            performance.getEntriesByType('resource').every(e=>new URL(e.name).origin===location.origin)
            """)
        guard !window.isVisible, !page.isSaving, page.webView.url == page.origin else { finish("final state") }
        print("PASS WKDownload 分别保存全部候选、仅已采纳和正式清单的 Word 与 Excel，全程只访问隔离服务")
        finish()
    }
}
