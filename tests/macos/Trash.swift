// Run the production desktop bridge in a hidden window. All state belongs to
// the temporary directory created by verify_trash.py, including the project.
import AppKit
import WebKit

@MainActor
private final class TrashPage: ReviewPage {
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
private final class Trash: NSObject, NSApplicationDelegate {
    private let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
    private let service = ReviewService()
    private var page: TrashPage!
    private var window: NSWindow!
    private var fixture: Fixture!
    private var comparisonFolders = [URL]()

    static func main() {
        umask(0o077)
        let app = NSApplication.shared
        let host = Trash()
        app.delegate = host
        app.setActivationPolicy(.prohibited)
        withExtendedLifetime(host) { app.run() }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        let files = FileManager.default
        guard root.path.hasPrefix("/private/tmp/papercheck-trash."), root.pathComponents.count == 4,
              (try? root.resourceValues(forKeys: [.isSymbolicLinkKey]))?.isSymbolicLink == false
        else { finish("fixture path") }
        guard files.homeDirectoryForCurrentUser.resolvingSymlinksInPath().path ==
              root.appendingPathComponent("home").resolvingSymlinksInPath().path else { finish("HOME isolation") }
        guard ProcessInfo.processInfo.environment["TMPDIR"] == root.path + "/tmp/" else { finish("TMPDIR isolation") }
        guard let data = try? Data(contentsOf: root.appendingPathComponent("fixture.json")),
              let saved = try? JSONDecoder().decode(Fixture.self, from: data),
              saved.versions.count == 2, saved.groupIds.count == 2,
              (saved.versions + saved.groupIds).allSatisfy({ !$0.isEmpty && $0.allSatisfy {
                  $0.isASCII && ($0.isLetter || $0.isNumber || $0 == "-")
              } }) else { finish("fixture ids") }
        fixture = saved
        NotificationCenter.default.addObserver(self, selector: #selector(unexpectedMenu(_:)),
                                               name: NSMenu.didBeginTrackingNotification, object: nil)
        Task { try? await Task.sleep(for: .seconds(120)); finish("timeout") }
        Task { await run() }
    }

    @objc private func unexpectedMenu(_ event: Notification) {
        (event.object as? NSMenu)?.cancelTracking()
        finish("system context menu opened")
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
        for _ in 0..<160 {
            if (try? await page.webView.evaluateJavaScript(js)) as? Bool == true { return }
            try? await Task.sleep(for: .milliseconds(60))
        }
        let detail = try? await page.webView.evaluateJavaScript("""
            ['service-state','message','history-source-note','trash-error','trash-status','trash-menu-name']
            .map(id=>document.getElementById(id)?.textContent || '').concat([
                JSON.stringify(window.qa?.right), window.qa?.error, document.body.dataset.page]).join(' | ')
            """)
        finish("timeout \(js) \(detail as? String ?? "")")
    }

    private func script(_ js: String) async {
        do { _ = try await page.webView.evaluateJavaScript(js + ";true") }
        catch { finish("interaction " + error.localizedDescription) }
    }

    private func prepare(_ selector: String) async {
        let node = "document.querySelector('\(selector)')"
        await expect("!!\(node)?.getClientRects().length && !\(node).disabled && !\(node).closest('[inert]')")
        await script("\(node).scrollIntoView({block:'nearest',inline:'nearest',behavior:'instant'})")
        await expect("qa.visible(\(node))")
    }

    private func click(_ selector: String) async {
        await prepare(selector)
        await script("document.querySelector('\(selector)').click()")
    }

    // Deliver native events to this window alone. Never post to the global
    // event queue or move the user's pointer. Require WebKit's trusted event.
    private func rightClick(_ selector: String, _ label: String) async {
        await prepare(selector)
        guard !window.isVisible,
              let pos = try? await page.webView.evaluateJavaScript("""
                  (() => {
                    qa.right = null;
                    qa.target = '\(selector)';
                    const r = document.querySelector(qa.target).getBoundingClientRect();
                    return [r.x + r.width/2, r.y + r.height/2];
                  })()
                  """) as? [Double], pos.count == 2 else { finish("event target") }
        let view = page.webView
        let point = NSPoint(x: pos[0], y: view.isFlipped ? pos[1] : view.bounds.height - pos[1])
        let location = view.convert(point, to: nil)
        guard let target = view.hitTest(view.convert(point, to: view.superview)) else { finish("native hit") }
        for type in [NSEvent.EventType.rightMouseDown, .rightMouseUp] {
            guard let event = NSEvent.mouseEvent(with: type, location: location, modifierFlags: [],
                  timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: window.windowNumber,
                  context: nil, eventNumber: 1, clickCount: 1, pressure: type == .rightMouseDown ? 1 : 0)
            else { finish("native event") }
            if type == .rightMouseDown {
                target.rightMouseDown(with: event)
            } else {
                target.rightMouseUp(with: event)
            }
        }
        await expect("""
            qa.right?.matched && qa.right.trusted && qa.right.button===2 && $('trash-menu').open &&
            $('trash-move').textContent.includes('\(label)') && qa.visible($('trash-move'))
            """)
    }

    private func screenshot(_ name: String) async {
        try? await Task.sleep(for: .milliseconds(280))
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
        else { finish("storage") }
        comparisonFolders = fixture.groupIds.map {runtime.storage.appendingPathComponent("projects/abc/results/" + $0)}
        guard comparisonFolders.allSatisfy({FileManager.default.fileExists(atPath: $0.path)})
        else { finish("seeded comparisons") }
        let origin: URL = await withCheckedContinuation { done in
            service.start(runtime: runtime, port: 0) { done.resume(returning: $0) }
                failed: { _ in self.finish("service boot") }
        }
        guard let port = origin.port, port > 1024, port != 8765, origin.host == "127.0.0.1" else { finish("origin") }
        page = TrashPage(origin: origin, runtime: runtime)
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
              const send = window.fetch;
              const qa = window.qa = {writes:[], rightCount:0, error:'', visible(node) {
                if (!node?.getClientRects().length) return false;
                const r = node.getBoundingClientRect();
                return node.contains(document.elementFromPoint(r.x+r.width/2, r.y+r.height/2));
              }};
              performance.setResourceTimingBufferSize(2000);
              addEventListener('contextmenu', e => {
                qa.right = {trusted:e.isTrusted, button:e.button, matched:!!e.target.closest(qa.target)};
                qa.rightCount++;
              }, true);
              addEventListener('error', () => {qa.error = 'page error'});
              addEventListener('unhandledrejection', () => {qa.error = 'unhandled rejection'});
              window.fetch = function(resource, options) {
                const url = new URL(resource.url || resource, location.href);
                const method = (options?.method || resource.method || 'GET').toUpperCase();
                const path = url.pathname;
                const trash = ['/api/trash/move','/api/trash/restore','/api/trash/purge'].includes(path);
                const read = ['/api/office/preview','/api/reviews/activity/read','/api/reviews/activity/claim',
                    '/api/projects/abc/materials/current','/api/materials/release'].includes(path);
                if (url.origin !== location.origin ||
                    (path.startsWith('/api/model/') && path!=='/api/model/profiles') ||
                    !(method==='GET' || (method==='POST' && (trash || read)))) {
                   qa.error = 'unexpected request'; throw Error(qa.error);
                }
                if (trash) {
                  const data = JSON.parse(options.body);
                  if (!['abc',''].includes(data.projectId)) throw Error('foreign project');
                  qa.writes.push({action:path.split('/').at(-1), ...data});
                }
                return send.apply(this, arguments);
              };
            })()
            """
        page.webView.configuration.userContentController.addUserScript(WKUserScript(
            source: audit, injectionTime: .atDocumentStart, forMainFrameOnly: true))
        page.load(session: service.session)
        await expect("""
            $('service-state').textContent.includes('已连接') && !state.modelConfigId &&
            state.projectId==='abc' && projects.length===1 && ProjectDirectory.count()===4 &&
            historyRows.length===6 && $('tour-layer').hidden && !$('btn-current-materials').disabled
            """)
        guard page.workFolder?.path == root.appendingPathComponent("合成试验项目").resolvingSymlinksInPath().path
        else { finish("work folder") }
        print("PASS 隐藏的非持久 WKWebView 从随机本机端口重开合成项目，六条历史和四份材料可用")
    }

    private func size(compact: Bool) async {
        let width = compact ? 740 : 1280, height = compact ? 500 : 900
        window.setContentSize(NSSize(width: width, height: height))
        await expect("""
            innerWidth===\(width) && innerHeight===\(height) &&
            [...document.querySelectorAll('#sidebar,#workspace,#history-panel,#history-list,.history-item,'+
            '.history-tools,#history-selection,#file-drop,#material-roles,.catalog-row,dialog[open],'+
            '#trash-list,.trash-item,#trash-targets')].every(n=>!n.clientWidth || n.scrollWidth<=n.clientWidth+1)
            """)
    }

    private func confirm(_ action: String = "move", count: Int = 1) async {
        await expect("""
            $('trash-confirm-dialog').open && $('trash-targets').childElementCount===\(count) &&
            $('trash-protection').textContent.includes('原稿') && $('trash-protection').textContent.includes('清单') &&
            $('trash-confirm').textContent==='\(action == "move" ? "移到回收站" : "彻底删除")' &&
            qa.visible($('trash-cancel')) && qa.visible($('trash-confirm'))
            """)
        await script("qa.before = qa.writes.length")
        await click("#trash-confirm")
        await expect("""
            !$('trash-confirm-dialog').open && qa.writes.length===qa.before+1 &&
            qa.writes.at(-1).action==='\(action)' && !Trash.busy()
            """)
    }

    private func cancel() async {
        await expect("$('trash-confirm-dialog').open && document.activeElement===$('trash-cancel')")
        await script("qa.before = qa.writes.length")
        await click("#trash-cancel")
        await expect("!$('trash-confirm-dialog').open && qa.writes.length===qa.before")
    }

    private func restore(_ kind: String, remaining: Int = 0) async {
        await expect("""
            $('trash-dialog').open && $('trash-list').childElementCount===1 &&
            $('trash-list').firstElementChild.dataset.kind==='\(kind)' && !Trash.busy()
            """)
        await click("#trash-list .trash-restore")
        await expect("""
            $('trash-status').textContent.includes('已恢复') && !Trash.busy() &&
            $('trash-list').childElementCount===\(remaining) && qa.writes.at(-1).action==='restore'
            """)
        await click("#trash-close")
    }

    private func history(_ count: Int = 6) async {
        await click("#btn-history-home")
        await expect("""
            document.body.dataset.page==='history' &&
            document.querySelectorAll('#history-list .history-item').length===\(count)
            """)
    }

    private func openResult() async {
        await click("#history-list .history-item:first-child > button")
        await expect("""
            document.body.dataset.page==='results' && state.currentTask?.taskId===qa.item.taskId &&
            state.currentTask.documentVersion===qa.item.documentVersion && state.currentResultId===qa.item.resultId &&
            state.resultHeader && $('findings-body').rows.length>0 &&
            JSON.stringify(state.allFindings)===qa.findings && $('results-office-file').length===2
            """)
    }

    private func records() async {
        await script("""
            qa.identity = row=>[row.taskId,row.documentVersion,row.resultId,row.comparisonId];
            qa.original = JSON.stringify(historyRows.map(qa.identity));
            qa.item = {...historyRows[0]};
            """)
        await expect("qa.item.documentVersion==='\(fixture.versions[1])' && !!qa.item.resultId")
        await click("#recent-list .recent-item")
        await expect("""
            document.body.dataset.page==='results' && state.currentResultId===qa.item.resultId &&
            $('findings-body').rows.length>0
            """)
        await script("qa.findings = JSON.stringify(state.allFindings)")
        await rightClick("#recent-list .recent-item", "删除审查记录")
        await expect("$('trash-menu-name').textContent.includes(qa.item.documentVersion.slice(-8))")
        await screenshot("01-最近审查右键菜单")
        await click("#trash-move")
        await cancel()
        await expect("qa.writes.length===0 && state.currentResultId===qa.item.resultId")
        await click("#recent-list .recent-row:first-child .trash-more")
        await click("#trash-move")
        await confirm()
        await expect("""
            qa.writes[0].reviews.length===1 && qa.writes[0].reviews[0].taskId===qa.item.taskId &&
            qa.writes[0].reviews[0].documentVersion===qa.item.documentVersion &&
            !state.currentTask && !state.resultHeader && document.body.dataset.page==='home' &&
            ![...document.querySelectorAll('.recent-item')].some(n=>n.dataset.task===qa.item.taskId)
            """)
        await history(5)
        await click("#btn-trash")
        await expect("$('trash-list').textContent.includes(qa.item.documentVersion.slice(-8))")
        await screenshot("02-恢复同一版审查")
        await restore("review")
        await expect("""
            JSON.stringify(historyRows.map(qa.identity))===qa.original &&
            document.querySelector('#recent-list .recent-item')?.dataset.task===qa.item.taskId &&
            document.querySelector('#history-list .history-item')?.dataset.task===qa.item.taskId
            """)
        await openResult()
        print("PASS 最近审查原生右键、取消与更多操作，移除当前记录后还原原任务、版本、结果及全部问题")

        await history()
        await rightClick("#history-list .history-item:first-child .hist-name", "删除审查记录")
        await screenshot("03-审查历史右键菜单")
        await click("#trash-move")
        await confirm()
        await expect("""
            historyRows.length===5 && !historyRows.some(row=>row.taskId===qa.item.taskId) &&
            ![...document.querySelectorAll('.history-item,.recent-item')].some(n=>n.dataset.task===qa.item.taskId)
            """)
        await click("#btn-trash")
        await restore("review")
        await expect("JSON.stringify(historyRows.map(qa.identity))===qa.original")
        print("PASS 审查历史原生右键移除同一条记录，两处列表同步，恢复后顺序和版本一致")
    }

    private func materials() async {
        let row = "#material-roles .catalog-row:has(select[aria-label=\"项目资料/附表.xlsx 的分类\"])"
        await click("#btn-current-materials")
        await expect("""
            document.querySelectorAll('#material-roles .catalog-row').length===4 &&
            document.querySelector('\(row)')?.textContent.includes('修订版 2/附表.xlsx') &&
            !MaterialReview.loading()
            """)
        await rightClick(row + " .material-copy", "删除已提交材料")
        await click("#trash-move")
        await expect("""
            $('trash-info').textContent.includes('已有审查记录') &&
            $('trash-targets').textContent.includes('修订版 2/附表.xlsx')
            """)
        await screenshot("04-移除单份已提交材料")
        await confirm()
        await expect("""
            qa.writes.at(-1).paths.length===1 && qa.writes.at(-1).paths[0]==='项目资料/附表.xlsx' &&
            ProjectDirectory.count()===3 && document.querySelectorAll('#material-roles .catalog-row').length===3 &&
            !document.querySelector('\(row)') && JSON.stringify(historyRows.map(qa.identity))===qa.original
            """)
        await history()
        await openResult()
        await script("""
            $('results-office-file').value='1';
            $('results-office-file').dispatchEvent(new Event('change',{bubbles:true}))
            """)
        await click("#results-office")
        await expect("""
            $('office-dialog').open && !$('office-viewer').hidden &&
            $('office-version').title===qa.item.documentVersion && $('office-file').title.endsWith('修订版 2/附表.xlsx')
            """)
        await click("#office-grid td[data-address=\"B2\"]")
        await expect("$('office-focus-label').textContent==='入组统计!B2' && $('office-focused-text').textContent==='118'")
        await screenshot("05-历史清单保留附表B2")
        await click("#office-close")
        await click("#btn-project-more")
        await click("#trash-open")
        await restore("material")
        await click("#btn-current-materials")
        await expect("""
            ProjectDirectory.count()===4 && document.querySelector('\(row)')?.textContent.includes('修订版 2/附表.xlsx') &&
            !MaterialReview.loading()
            """)
        await click(row + " .trash-more")
        await click("#trash-move")
        await confirm()
        await expect("ProjectDirectory.count()===3 && !document.querySelector('\(row)') && !MaterialReview.loading()")
        print("PASS 原生右键移除单份材料后历史清单仍一致，修订版附表 B2 为 118，恢复后可通过更多操作再次移除")
    }

    private func project() async {
        await rightClick("#project-select", "删除项目")
        await click("#trash-move")
        await expect("""
            $('trash-info').textContent.includes('全部审查记录') &&
            $('trash-targets').textContent.includes('合成试验项目')
            """)
        await confirm()
        await expect("""
            !state.projectId && !projects.length && !historyRows.length && !pendingFile &&
            $('project-select').textContent.includes('暂无项目') && !$('btn-restore-project').hidden
            """)
        await click("#btn-restore-project")
        await expect("""
            $('trash-list').childElementCount===1 && $('trash-list').textContent.includes('合成试验项目') &&
            qa.visible(document.querySelector('#trash-list .trash-restore'))
            """)
        await screenshot("06-恢复整个项目")
        await restore("project", remaining: 1)
        await expect("""
            state.projectId==='abc' && $('project-select').value==='abc' && ProjectDirectory.count()===3 &&
            !$('btn-current-materials').disabled && JSON.stringify(historyRows.map(qa.identity))===qa.original
            """)
        guard page.workFolder?.path == root.appendingPathComponent("合成试验项目").resolvingSymlinksInPath().path
        else { finish("restored workspace") }
        await history()
        await click("#btn-trash")
        await expect("""
            $('trash-list').childElementCount===1 && $('trash-list').firstElementChild.dataset.kind==='material' &&
            $('trash-list').textContent.includes('附表.xlsx')
            """)
        await click("#trash-close")
        print("PASS 项目原生右键删除后从空项目列表恢复，原工作目录、六条历史、三份在用材料和回收站中的附表均可见")
    }

    private func batch() async {
        await expect("historyRows.slice(2,4).every(r=>r.comparisonId==='\(fixture.groupIds[1])')")
        await script("qa.batch=historyRows.slice(2,4).map(r=>r.taskId);qa.keep=historyRows.filter(r=>!qa.batch.includes(r.taskId))")
        await click("#btn-history-select")
        for index in [3, 4] {
            await click("#history-list .history-item:nth-child(\(index)) .history-check")
        }
        await expect("$('history-selected').textContent.includes('2 条') && !$('btn-history-trash').disabled")
        await prepare("#btn-history-trash")
        await screenshot("07-历史批量选择")
        await click("#btn-history-trash")
        await expect("$('trash-confirm-title').textContent.includes('2 条')")
        await size(compact: true)
        await confirm(count: 2)
        await expect("""
            qa.writes.at(-1).reviews.length===2 && qa.writes.at(-1).reviews.every(r=>qa.batch.includes(r.taskId)) &&
            historyRows.length===4 && JSON.stringify(historyRows.map(qa.identity))===JSON.stringify(qa.keep.map(qa.identity)) &&
            document.querySelectorAll('.recent-item').length===4 && $('history-selection').hidden
            """)
        await click("#btn-trash")
        await expect("""
            $('trash-list').childElementCount===3 && qa.visible($('trash-purge-all')) &&
            document.querySelectorAll('.trash-item[data-kind=review]').length===2 &&
            document.querySelectorAll('.trash-item[data-kind=material]').length===1
            """)
        await size(compact: true)
        await screenshot("08-窄屏回收站")
        await click("#trash-purge-all")
        await expect("""
            $('trash-info').textContent.includes('无法恢复') && $('trash-targets').childElementCount===3 &&
            $('trash-targets').textContent.includes('附表.xlsx') && qa.visible($('trash-cancel')) &&
            qa.visible($('trash-confirm'))
            """)
        await cancel()
        await expect("$('trash-list').childElementCount===3 && !qa.writes.some(w=>w.action==='purge')")
        guard comparisonFolders.allSatisfy({FileManager.default.fileExists(atPath: $0.path)})
        else { finish("comparison removed before permanent confirmation") }
        await size(compact: false)
        await click("#trash-purge-all")
        await screenshot("09-主动清空前核对范围")
        await confirm("purge", count: 3)
        guard FileManager.default.fileExists(atPath: comparisonFolders[0].path),
              !FileManager.default.fileExists(atPath: comparisonFolders[1].path)
        else { finish("private comparison purge scope") }
        await expect("""
            qa.writes.at(-1).confirm===true && new Set(qa.writes.at(-1).ids).size===3 &&
            $('trash-status').textContent.includes('回收站为空') && !$('trash-list').childElementCount
            """)
        await click("#trash-close")
        await click("#btn-trash")
        await expect("$('trash-status').textContent.includes('回收站为空') && !$('trash-list').childElementCount")
        await click("#trash-close")
        await openResult()
        print("PASS 批量移除两条历史，740×500 核对范围并取消，主动清空三项后复查为空，保留的清单可重开")
    }

    private func lastMaterial() async {
        await click("#btn-current-materials")
        for file in ["临床报告.docx", "试验报告.docx"] {
            let label = "项目资料/项目材料/\(file) 的分类"
            await expect("pendingFile?.materials?.catalog && !MaterialReview.loading()")
            await click("#material-roles .catalog-row:has(select[aria-label=\"\(label)\"]) .trash-more")
            await click("#trash-move")
            await confirm()
        }
        await expect("""
            ProjectDirectory.count()===1 && pendingFile?.materials?.single && !$('btn-material-more').hidden &&
            $('pending-name').textContent==='项目资料/临床试验报告.docx' && !MaterialReview.loading()
            """)
        await rightClick("#pending-name", "删除已提交材料")
        await screenshot("10-最后一份主稿右键菜单")
        await click("#trash-move")
        await confirm()
        await expect("""
            !ProjectDirectory.count() && !pendingFile && $('drop-pending').hidden &&
            $('btn-current-materials').disabled && historyRows.length===4
            """)
        await history(4)
        await openResult()
        await click("#btn-project-more")
        await click("#trash-open")
        for remaining in [2, 1, 0] {
            await expect("""
                !Trash.busy() && $('trash-list').childElementCount===\(remaining + 1) &&
                $('trash-list').firstElementChild.dataset.kind==='material'
                """)
            await click("#trash-list .trash-restore")
            await expect("""
                !Trash.busy() && $('trash-status').textContent.includes('已恢复') &&
                $('trash-list').childElementCount===\(remaining) && ProjectDirectory.count()===\(3 - remaining)
                """)
        }
        await click("#trash-close")
        print("PASS 最后一份已提交主稿可右键移除，零材料时历史清单仍可打开，三份主稿均能恢复")
    }

    private func purgeProject() async {
        await click("#btn-project-more")
        await click("#trash-move")
        await confirm()
        await click("#btn-restore-project")
        await expect("!state.projectId && $('trash-list').childElementCount===1")
        await click("#trash-list .trash-item[data-kind=project] .trash-purge")
        await expect("""
            $('trash-info').textContent.includes('无法恢复') &&
            $('trash-targets').textContent.includes('合成试验项目')
            """)
        await confirm("purge")
        await expect("""
            $('trash-status').textContent.includes('回收站为空') && $('btn-restore-project').hidden &&
            !projects.length && !state.projectId && !historyRows.length && !state.currentTask
            """)
        await click("#trash-close")
        await expect("""
            !qa.error && qa.rightCount===5 && !state.modelConfigId && !state.submitting &&
            qa.writes.filter(w=>w.action==='move').length===10 &&
            qa.writes.filter(w=>w.action==='restore').length===7 &&
            qa.writes.filter(w=>w.action==='purge' && w.confirm===true).length===2 &&
            qa.writes.length===19 && qa.writes.at(-1).ids.length===1 &&
            performance.getEntriesByType('resource').every(e=>new URL(e.name).origin===location.origin)
            """)
        guard !window.isVisible, !page.isSaving, page.webView.url == page.origin else { finish("final state") }
        print("PASS 主动彻底删除最后一个合成项目，五处收到可信原生右键事件，全程只访问隔离服务")
    }

    private func run() async {
        await load()
        await records()
        await materials()
        await project()
        await batch()
        await lastMaterial()
        await purgeProject()
        finish()
    }
}
