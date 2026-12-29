// Hidden production WKWebView. Substitute only user decisions in native panels.
import AppKit
import WebKit

@MainActor
private final class MaterialPage: ReviewPage {
    var chosenDirectory: URL?
    var chosenFiles: [URL]?
    var picks = 0
    var panels: [String] = []
    var saves = 0

    override func pickWorkspace(_ completed: @escaping (URL?) -> Void) {
        picks += 1
        completed(chosenDirectory)
    }

    override func selectMaterials(directory: Bool, multiple: Bool, _ completed: @escaping ([URL]?) -> Void) {
        panels.append(directory ? (multiple ? "unexpected" : "folder") : (multiple ? "multiple" : "zip"))
        completed(chosenFiles)
    }

    override func selectDestination(name: String, ext: String, completed: @escaping (URL?) -> Void) {
        saves += 1
        completed(nil)
    }
}

@main
@MainActor
private final class Materials: NSObject, NSApplicationDelegate {
    private let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
    private let service = ReviewService()
    private var window: NSWindow!
    private var page: MaterialPage!
    private var previews = 0

    static func main() {
        umask(0o077)
        let app = NSApplication.shared
        let host = Materials()
        app.delegate = host
        app.setActivationPolicy(.prohibited)
        withExtendedLifetime(host) { app.run() }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        guard root.path.hasPrefix("/private/tmp/papercheck-materials."),
              FileManager.default.homeDirectoryForCurrentUser.resolvingSymlinksInPath().path ==
              root.appendingPathComponent("home").resolvingSymlinksInPath().path else { finish("isolation") }
        Task { try? await Task.sleep(for: .seconds(80)); finish("timeout") }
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

    private func check(_ condition: Bool, _ label: String) {
        if !condition { finish(label) }
    }

    private func script(_ js: String) async {
        do { _ = try await page.webView.evaluateJavaScript(js + ";true") }
        catch { finish("interaction " + error.localizedDescription) }
    }

    private func click(_ id: String) async {
        await expect("!!$('\(id)')?.getClientRects().length && !$('\(id)').disabled && !$('\(id)').closest('[inert]')")
        await script("$('\(id)').click()")
    }

    private func expect(_ condition: String) async {
        for _ in 0..<180 {
            if (try? await page.webView.evaluateJavaScript(condition)) as? Bool == true { return }
            try? await Task.sleep(for: .milliseconds(60))
        }
        let detail = try? await page.webView.evaluateJavaScript("""
            ['service-state','message','new-directory-error','directory-status','pending-name',
             'material-step','material-count','material-selected','material-path','material-warning']
             .map(id => document.getElementById(id)?.textContent || '').join(' | ')
            """)
        finish("\(condition) timeout \(detail as? String ?? "") panels=\(page.panels)")
    }

    private func screenshot(_ name: String, window: Bool = false) async {
        let js = """
            (() => {
                const box=$('file-drop').getBoundingClientRect();
                return [Math.ceil(box.left),Math.ceil(box.top),Math.floor(box.width),Math.floor(box.height)]
            })()
            """
        try? await Task.sleep(for: .milliseconds(300))
        do {
            guard let b = try await page.webView.evaluateJavaScript(js) as? [Int], b.count == 4
            else { finish("snapshot geometry") }
            let crop = WKSnapshotConfiguration()
            crop.rect = window ? page.webView.bounds :
                NSRect(x: b[0], y: b[1], width: b[2], height: b[3]).intersection(page.webView.bounds)
            if window { crop.snapshotWidth = NSNumber(value: 1280) }
            check(crop.rect.width > 400 && crop.rect.height > 180, "visible material panel")
            let image = try await page.webView.takeSnapshot(configuration: crop)
            guard let data = image.tiffRepresentation, let bitmap = NSBitmapImageRep(data: data),
                  let png = bitmap.representation(using: .png, properties: [:]) else { finish("snapshot data") }
            try png.write(to: root.appendingPathComponent("proof/\(name).png"))
        } catch { finish("snapshot " + name) }
    }

    private func load() async {
        let runtime: ReviewRuntime
        if CommandLine.arguments.count == 3 {
            let bundle = URL(fileURLWithPath: CommandLine.arguments[2], isDirectory: true)
            guard bundle.path.hasPrefix(root.path + "/") else { finish("temporary bundle required") }
            runtime = ReviewRuntime(bundle: bundle, support: root.appendingPathComponent("support"))
        } else {
            runtime = ReviewRuntime(workspace: root)
        }
        let origin: URL = await withCheckedContinuation { done in
            service.start(runtime: runtime, port: 0) { done.resume(returning: $0) } failed: { _ in self.finish("service boot") }
        }
        guard let port = origin.port, port > 0, port != 8765, origin.host == "127.0.0.1" else { finish("origin") }
        page = MaterialPage(origin: origin, runtime: runtime)
        page.enableActivity { [weak self] action, _ in
            if action == .ready { self?.page.updateActivity(permission: "unavailable", front: true) }
        }
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1320, height: 920),
                          styleMask: [.borderless], backing: .buffered, defer: false)
        window.contentView = page.webView
        ReviewWindow.prepare(page.webView, in: window)
        check(!window.isVisible && !page.webView.configuration.websiteDataStore.isPersistent, "hidden session")
        page.load(session: service.session)
        await expect("$('service-state').textContent.includes('已连接') && !state.modelConfigId")
        // Allow the first-use tour timer to run while keeping the window invisible.
        if (try? await page.webView.evaluateJavaScript("document.hidden")) as? Bool == true {
            await script("""
                Object.defineProperty(document,'hidden',{get:()=>false});
                document.dispatchEvent(new Event('visibilitychange'))
                """)
        }
        await expect("!$('tour-layer').hidden")
        await click("tour-skip")
        await expect("$('tour-layer').hidden && !$('project-directory').hidden")
        print("PASS 隐藏的非持久 WKWebView 已连接独立随机端口，未配置模型")
    }

    private func project(_ label: String, folder: URL?) async {
        await click("btn-new-project")
        await expect("$('new-project-dialog').open")
        await script("$('new-project-name').value='合成项目\(label)'")
        if let folder {
            page.chosenDirectory = nil
            await click("btn-new-directory")
            await expect("$('new-project-directory').value === ''")
            page.chosenDirectory = folder
            await click("btn-new-directory")
            await expect("$('new-project-directory').value.endsWith('/\(folder.lastPathComponent)')")
        }
        await script("document.querySelector('#new-project-form button[type=submit]').click()")
        await expect("!$('new-project-dialog').open && state.projectName==='合成项目\(label)'")
        await bound(folder)
    }

    private func bound(_ folder: URL?) async {
        if let folder {
            await expect("""
                !$('directory-bound').hidden && !$('project-directory').inert &&
                !$('btn-import-directory').disabled && $('directory-status').hidden &&
                $('project-hint').textContent.endsWith('/\(folder.lastPathComponent)')
                """)
        } else {
            await expect("$('directory-bound').hidden && !$('btn-pick-directory').hidden && $('project-hint').textContent===''")
        }
        for _ in 0..<60 {
            let current = page.workFolder?.resolvingSymlinksInPath().path
            if current == folder?.resolvingSymlinksInPath().path { return }
            try? await Task.sleep(for: .milliseconds(30))
        }
        finish("native panel directory wanted \(folder?.lastPathComponent ?? "none"), got \(page.workFolder?.lastPathComponent ?? "none")")
    }

    private func select(_ label: String, _ folder: URL?) async {
        await script("""
            $('project-select').value=projects.find(p=>p.name==='合成项目\(label)').projectId;
            $('project-select').dispatchEvent(new Event('change',{bubbles:true}))
            """)
        await expect("state.projectName==='合成项目\(label)'")
        await bound(folder)
    }

    private func releaseCount(_ count: Int) async {
        await expect("""
            performance.getEntriesByType('resource').filter(r=>new URL(r.name).pathname.endsWith('/materials/preview')).length===\(count)
            && performance.getEntriesByType('resource').filter(r=>new URL(r.name).pathname==='/api/materials/release').length===\(count)
            """)
    }

    private func matches() async {
        await expect("""
            (() => {
                const main=$('material-main').value;
                const selected=Array.from($('material-list').querySelectorAll('input:checked'));
                const code=main.includes('ALP-101') ? 'ALP-101' : 'BET-202';
                return $('material-main').options.length===2 && $('material-path').textContent===main &&
                    main.endsWith(code+' 报告.docx') && selected.length===1 &&
                    selected[0].value.endsWith(code+' 附表.xlsx') &&
                    $('material-list').querySelectorAll('input').length===2;
            })()
            """)
    }

    private func preview(_ entry: String, kind: String, prefix: String) async {
        previews += 1
        await click(entry)
        await expect("""
            !$('materials-panel').hidden && $('material-loading').hidden && pendingFile?.materials?.kind==='\(kind)' &&
            $('material-roles').querySelectorAll('[data-role=report]').length===2 &&
            $('material-roles').querySelectorAll('[data-role=support]').length===2
            """)
        await expect("""
            (() => {
                const paths=pendingFile.materials.files.map(f=>f.path);
                return ['ALP-101 报告.docx','ALP-101 附表.xlsx','BET-202 报告.docx','BET-202 附表.xlsx']
                    .every((p,i)=>paths.includes('\(prefix)'+(\(kind != "files") ? (i<2?'甲/':'乙/') : '')+p));
            })()
            """)
        if kind != "files" {
            await expect("!$('material-skipped').hidden && $('material-skipped').textContent.includes('说明.txt')")
        }
        if kind == "zip" { await screenshot("01-classification") }
        await click("btn-material-match")
        await matches()
        await expect("$('material-main').selectedIndex===0")
        if kind == "zip" { await screenshot("02-first-report") }
        await script("$('material-list').querySelector('input:not(:checked)').click()")
        await expect("$('material-list').querySelectorAll('input:checked').length===2")
        if entry == "btn-import-directory" {
            let key = try? await page.webView.evaluateJavaScript("pendingFile.materials.previewId") as? String
            await select("乙", root.appendingPathComponent("备用目录", isDirectory: true))
            await expect("!pendingFile && $('materials-panel').hidden")
            await select("甲", root.appendingPathComponent("合成资料", isDirectory: true))
            await expect("""
                !$('material-matching').hidden && $('material-main').selectedIndex===0 &&
                $('material-list').querySelectorAll('input:checked').length===2
                """)
            let restored = try? await page.webView.evaluateJavaScript("pendingFile.materials.previewId") as? String
            check(key != nil && restored == key, "project-specific preview and manual selection")
            print("PASS 切换项目后隐藏原项目预览，切回后保留原预览和手动勾选的佐证")
        }
        await click("btn-material-next")
        await expect("$('material-main').selectedIndex===1")
        await matches()
        if kind == "zip" { await screenshot("03-second-report") }
        await click("btn-material-prev")
        await expect("$('material-list').querySelectorAll('input:checked').length===2")
        await click("btn-material-reset")
        await matches()
        await click("btn-material-back")
        await expect("!$('material-roles').hidden && $('material-matching').hidden")
        await click("btn-remove-file")
        await expect("!pendingFile && $('materials-panel').hidden && !$('drop-empty').hidden")
        await releaseCount(previews)
        print("PASS \(entry) 两份报告及各自附表，切换、单独改选、恢复建议、返回分类并释放预览")
    }

    private func supplementary(_ source: URL, _ project: URL) async {
        await select("乙", project)
        let docs = project.appendingPathComponent("项目资料")
        let sheet = "ALP-101 附表.xlsx"
        let report = "ALP-101 报告.docx"
        let sourceDir = source.appendingPathComponent("甲")
        let manager = FileManager.default
        check(manager.fileExists(atPath: project.appendingPathComponent(".papercheck/index.json").path),
              "project layout")
        page.chosenFiles = [sourceDir.appendingPathComponent(sheet)]
        await click("btn-choose-file")
        await expect("pendingFile?.materials?.files?.length===1 && !$('btn-commit-materials').disabled")
        check(!manager.fileExists(atPath: docs.appendingPathComponent(sheet).path),"no archive on preview")
        await screenshot("04-preview-sheet",window:true)
        await click("btn-commit-materials")
        await expect("pendingFile?.materials?.catalog===true && ProjectDirectory.count()===1 && !state.submitting")
        check(manager.fileExists(atPath: docs.appendingPathComponent(sheet).path),"filed first sheet")
        await click("btn-remove-file")
        await click("btn-current-materials")
        await expect("pendingFile?.materials?.catalog===true && pendingFile.materials.files.length===1")
        page.chosenFiles=[sourceDir.appendingPathComponent(report)]
        await click("btn-replace-file")
        await expect("pendingFile?.materials?.catalog===false && !state.submitting && $('archive-batch-note').textContent.includes('已提交')")
        await screenshot("05-supplement",window:true)
        await click("btn-commit-materials")
        await expect("pendingFile?.materials?.catalog===true && ProjectDirectory.count()===2 && !state.submitting")
        await click("btn-material-match")
        await expect("$('material-list').querySelectorAll('input:checked').length===1 && $('material-main').value.endsWith('报告.docx')")
        check(manager.fileExists(atPath:docs.appendingPathComponent(report).path),"supplemental report")
        await screenshot("06-combined",window:true)
        await click("btn-remove-file")
        await select("甲",nil)
        await select("乙",project)
        await expect("ProjectDirectory.count()===2 && !pendingFile")
        check(page.archivedResult("../项目资料/甲.xlsx")==nil &&
              page.archivedResult("审查结果/../../甲.docx")==nil,"reject arbitrary reveal")
        do {
            let pair = project.appendingPathComponent("审查结果/测试轮次")
            try manager.createDirectory(at:pair,withIntermediateDirectories:false)
            let file = pair.appendingPathComponent(sheet)
            try manager.copyItem(at:sourceDir.appendingPathComponent(sheet),to:file)
            let revealed = page.archivedResult("审查结果/测试轮次/" + sheet)
            guard let revealed else { finish("finder address missing") }
            let expected = try file.resourceValues(forKeys:[.fileResourceIdentifierKey])
            let actual = try revealed.resourceValues(forKeys:[.fileResourceIdentifierKey])
            guard let id = expected.fileResourceIdentifier as? NSObject,
                  id.isEqual(actual.fileResourceIdentifier),
                  file.resolvingSymlinksInPath().path == revealed.resolvingSymlinksInPath().path
            else { finish("finder address mismatch") }
            try manager.createSymbolicLink(at:pair.appendingPathComponent("链接.docx"),
                                           withDestinationURL:sourceDir.appendingPathComponent(report))
            check(page.archivedResult("审查结果/测试轮次/链接.docx")==nil,"refuse result link")
        } catch { finish("test reveal path") }
        print("PASS 先交一张表、重开后补交报告、自动关联、切换后保留提交记录及 Finder 路径保护")
    }

    private func run() async {
        await load()
        await screenshot("00-home", window: true)
        let first = root.appendingPathComponent("合成资料", isDirectory: true)
        let second = root.appendingPathComponent("备用目录", isDirectory: true)
        await project("甲", folder: first)
        await project("乙", folder: nil)
        page.chosenDirectory = second
        await click("btn-pick-directory")
        await bound(second)
        await select("甲", first)
        page.chosenDirectory = nil
        await click("btn-change-directory")
        await bound(first)
        await releaseCount(0)
        check(page.picks == 4, "selection and cancellation")
        print("PASS 新建项目绑定、另一个项目独立选择、切回恢复面板默认目录，取消更换后保留原目录")
        page.chosenFiles = nil
        await click("btn-choose-file")
        await expect("!pendingFile && $('materials-panel').hidden")
        await script("$('btn-import-directory').click(); $('btn-cancel-import').click()")
        previews += 1
        await releaseCount(previews)
        await expect("!pendingFile && $('material-loading').hidden")
        print("PASS 取消文件选择、取消工作目录导入，迟到的预览已释放")
        await preview("btn-import-directory", kind: "folder", prefix: "")
        page.chosenFiles = [root.appendingPathComponent("合成资料.zip")]
        await preview("btn-choose-zip", kind: "zip", prefix: "压缩材料/")
        page.chosenFiles = ["甲/ALP-101 报告.docx","甲/ALP-101 附表.xlsx",
                            "乙/BET-202 报告.docx","乙/BET-202 附表.xlsx"].map { first.appendingPathComponent($0) }
        await preview("btn-choose-file", kind: "files", prefix: "")
        page.chosenFiles = [first]
        await preview("btn-choose-folder", kind: "folder", prefix: "合成资料/")
        check(page.panels == ["multiple", "zip", "multiple", "folder"] && page.saves == 0, "open panel flags")
        await click("btn-clear-directory")
        await bound(nil)
        await select("乙", second)
        await select("甲", nil)
        await releaseCount(previews)
        await expect("""
            !state.modelConfigId && !state.currentTask && performance.getEntriesByType('resource').every(e=>{
                const u=new URL(e.name);
                return u.origin===location.origin && (!u.pathname.startsWith('/api/model/') ||
                    u.pathname==='/api/model/profiles') && !['/api/reviews/materials','/api/reviews/start',
                    '/api/reviews/upload','/api/reviews'].includes(u.pathname);
            })
            """)
        check(!window.isVisible && !page.isSaving, "hidden preview-only run")
        print("PASS 解除工作目录后切换复核，未提交审查、未打开保存面板")
        await supplementary(first,second)
        finish()
    }
}
