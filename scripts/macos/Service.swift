import Darwin
import Foundation

/// A packaged build never falls back to a sibling folder, external Python or user site.
struct ReviewRuntime {
    let folder: URL
    let python: URL
    let storage: URL
    let ocr: URL
    let embedded: Bool

    init(workspace: URL) {
        embedded = false
        folder = workspace.appendingPathComponent("papercheck", isDirectory: true)
        python = folder.appendingPathComponent(".venv/bin/python")
        storage = folder.appendingPathComponent("data-user", isDirectory: true)
        ocr = Bundle.main.bundleURL.appendingPathComponent("Contents/MacOS/PapercheckOCR")
    }

    init(bundle: URL, support: URL) {
        embedded = true
        let root = bundle.appendingPathComponent("Contents/Resources/python", isDirectory: true)
        python = root.appendingPathComponent("bin/python3.12")
        folder = root.appendingPathComponent("lib/python3.12/site-packages", isDirectory: true)
        storage = support.appendingPathComponent("Papercheck", isDirectory: true)
        ocr = bundle.appendingPathComponent("Contents/MacOS/PapercheckOCR")
    }

    static var current: ReviewRuntime {
        #if EMBEDDED_RUNTIME
        let support = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        return ReviewRuntime(bundle: Bundle.main.bundleURL, support: support)
        #else
        return ReviewRuntime(workspace: Bundle.main.bundleURL.deletingLastPathComponent())
        #endif
    }

    func prepareStorage() throws {
        guard embedded else { return }
        try FileManager.default.createDirectory(at: storage.deletingLastPathComponent(),
                                                withIntermediateDirectories: true)
        guard mkdir(storage.path, 0o700) == 0 || errno == EEXIST else { throw POSIXError(.EACCES) }
        let fd = Darwin.open(storage.path, O_DIRECTORY | O_RDONLY | O_NOFOLLOW | O_CLOEXEC)
        guard fd >= 0 else { throw POSIXError(.EACCES) }
        defer { Darwin.close(fd) }
        var state = stat()
        guard fstat(fd, &state) == 0, state.st_uid == getuid(),
              state.st_mode & 0o777 == 0o700 else { throw POSIXError(.EACCES) }
    }
}

/// Only the subprocess we started can signal readiness through this private pipe.
/// In particular, never load a web page from an unidentified listener on 8765.
@MainActor
final class ReviewService {
    private var child: Process?
    private(set) var session = ""
    private(set) var origin: URL?
    var isRunning: Bool { child?.isRunning == true }

    func start(in workspace: URL, port: UInt16 = 8765,
               ready: @escaping @MainActor @Sendable (URL) -> Void,
               failed: @escaping @MainActor @Sendable (String) -> Void) {
        start(runtime: ReviewRuntime(workspace: workspace), port: port, ready: ready, failed: failed)
    }

    func start(runtime: ReviewRuntime, port: UInt16 = 8765,
               ready: @escaping @MainActor @Sendable (URL) -> Void,
               failed: @escaping @MainActor @Sendable (String) -> Void) {
        precondition(child == nil)
        let folder = runtime.folder
        let python = runtime.python
        let files = FileManager.default
        let reinstall = "应用文件缺失或运行环境受损。请退出后从已核验的安装包重新复制「文档自查.app」。"
        guard files.isReadableFile(atPath: folder.appendingPathComponent("server/app.py").path),
              files.isReadableFile(atPath: folder.appendingPathComponent("frontend/index.html").path) else {
            failed(runtime.embedded ? reinstall : "请将「文档自查.app」放回项目根目录，与 papercheck 文件夹并排。")
            return
        }
        guard files.isExecutableFile(atPath: python.path) else {
            failed(runtime.embedded ? reinstall : "请按项目说明准备本机 Python 环境，确认 papercheck/.venv/bin/python 可运行。")
            return
        }
        do { try runtime.prepareStorage() } catch {
            failed("无法使用个人审稿目录。请检查 ~/Library/Application Support/Papercheck 的写入权限，确认它是当前账户独有的本机文件夹（权限 0700）。")
            return
        }
        let process = Process()
        let errors = Pipe()
        process.currentDirectoryURL = folder
        process.executableURL = python
        process.arguments = [runtime.embedded ? "-IB" : "-EsB", "-m", "server.app",
                             "--root", runtime.storage.path,
                             "--host", "127.0.0.1", "--port", String(port), "--private-desktop"]
        // Keep shell credentials, proxy overrides, DYLD and Python search paths out of the service.
        var environment = ["PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "en_US.UTF-8",
                           "HOME": files.homeDirectoryForCurrentUser.path,
                           "TMPDIR": files.temporaryDirectory.path + "/"]
        if files.isExecutableFile(atPath: runtime.ocr.path) {
            environment["PAPERCHECK_OCR_HELPER"] = runtime.ocr.path
        } else if runtime.embedded {
            failed(reinstall)
            return
        }
        process.environment = environment
        let channel = Pipe()
        process.standardInput = channel
        process.standardOutput = FileHandle.nullDevice
        process.standardError = errors
        do { try process.run() } catch {
            failed(runtime.embedded ? reinstall : "本机服务启动失败。请检查项目位置和 Python 运行权限。")
            return
        }
        child = process
        // Only the child, opening WebKit request and our loopback activity client use this session.
        // Neither arguments nor the inherited environment carry a credential.
        session = (UUID().uuidString + UUID().uuidString).replacingOccurrences(of: "-", with: "").lowercased()
        do {
            try channel.fileHandleForWriting.write(contentsOf: Data((session + "\n").utf8))
            try channel.fileHandleForWriting.close()
        } catch {
            stop()
            failed("无法创建隔离的本机窗口，请重开应用。")
            return
        }
        Task {
            try? await Task.sleep(for: .seconds(30))
            if child === process && origin == nil {
                stop()
                failed("等待本机服务超时。请检查可用空间和审稿目录的写入权限，再重新打开。")
            }
        }
        // FileHandle.bytes may buffer a short readiness line until EOF on a pipe.
        // Drain available bytes on a background queue even after startup, without logging.
        DispatchQueue.global(qos: .utility).async { [self] in
            let prefix = "papercheck server listening on http://127.0.0.1:"
            var pending = Data()
            var listening = false
            var occupied = false
            while true {
                let chunk = errors.fileHandleForReading.availableData
                if chunk.isEmpty { break }
                if listening { continue }
                pending.append(chunk)
                while let newline = pending.firstIndex(of: 10) {
                    let line = String(decoding: pending[..<newline], as: UTF8.self)
                    pending.removeSubrange(...newline)
                    if line.contains("Address already in use") || line.contains("[Errno 48]") {
                        occupied = true
                    }
                    guard line.hasPrefix(prefix),
                          let bound = UInt16(line.dropFirst(prefix.count).prefix(while: \.isNumber)),
                          bound != 0, port == 0 || port == bound,
                          let url = URL(string: "http://127.0.0.1:\(bound)/") else { continue }
                    listening = true
                    DispatchQueue.main.async {
                        guard self.child === process, process.isRunning else { return }
                        self.origin = url
                        ready(url)
                    }
                    break
                }
                if pending.count > 16384 || listening { pending = Data() }
            }
            let reason: String
            if occupied {
                reason = "本机端口 \(port) 已占用。可继续使用原工作台，或先退出占用端口的程序，再打开文档自查。"
            } else if listening {
                reason = "本机服务已停止。请重新打开文档自查，在历史任务中查看进度。"
            } else {
                reason = runtime.embedded ? "本机服务启动失败。请核对安装包、可用空间和个人审稿目录权限。" :
                    "本机服务启动失败。请检查 papercheck/.venv 中的依赖和目录写入权限。"
            }
            DispatchQueue.main.async {
                guard self.child === process else { return }
                self.stop()
                failed(reason)
            }
        }
    }

    func stop() {
        guard let process = child else { return }
        child = nil
        origin = nil
        session = ""
        if process.isRunning { process.terminate() }
        process.waitUntilExit()
    }

    func activityClient() -> ReviewActivityClient? {
        guard let origin, isRunning else { return nil }
        return ReviewActivityClient(origin: origin, token: session) { [weak self, session] in
            self?.isRunning == true && self?.origin == origin && self?.session == session
        }
    }
}

// Deliberately decode only the fields the desktop needs. Filenames, content, model
// settings and diagnostics never enter a notification or the native window state.
struct ReviewActivity: Decodable {
    struct Job: Decodable, Equatable {
        struct Progress: Decodable, Equatable { let pauseRequested: Bool? }
        let projectId, taskId, documentVersion, status: String
        let progress: Progress?
        var canPause: Bool { status == "indexing" || status == "reviewing" }

        func matches(_ other: Job) -> Bool {
            projectId == other.projectId && taskId == other.taskId && documentVersion == other.documentVersion
        }
    }

    struct Notice: Decodable {
        let eventId, status: String
        let resultId: String?
        let claimed: Bool

        static func valid(_ id: String) -> Bool {
            id.utf8.count == 39 && id.hasPrefix("notice-") &&
                id.utf8.dropFirst(7).allSatisfy { (48...57).contains($0) || (97...102).contains($0) }
        }

        var body: String? {
            guard Self.valid(eventId) else { return nil }
            switch status {
            case "completed" where resultId?.isEmpty == false: return "审查完成，清单可查看。"
            case "partial" where resultId?.isEmpty == false: return "清单可查看，部分内容待核实。"
            case "failed": return "本轮审查未生成清单，请打开应用查看。"
            case "interrupted": return "审查意外中断，请打开应用查看。"
            default: return nil
            }
        }
    }

    let active: [Job]
    let unread: [Notice]
    let notifyOnFinish: Bool
}

private final class LocalRequestsOnly: NSObject, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest,
                    completionHandler: @escaping @Sendable (URLRequest?) -> Void) {
        completionHandler(nil)
    }

    func urlSession(_ session: URLSession, task: URLSessionTask,
                    didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping @Sendable (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        completionHandler(.cancelAuthenticationChallenge, nil)
    }
}

/// The only endpoints available to background polling and native quit handling.
/// A stopped or replaced child invalidates this capability, even if its port is reused.
@MainActor
final class ReviewActivityClient {
    private let origin: URL
    private let token: String
    private let alive: () -> Bool
    private let client: URLSession
    private var pending: Task<ReviewActivity, Error>?

    init?(origin: URL, token: String, alive: @escaping () -> Bool) {
        guard let port = origin.port, (1...65535).contains(port),
              origin.absoluteString == "http://127.0.0.1:\(port)/",
              token.utf8.count == 64, token.allSatisfy({ $0.isASCII && $0.isHexDigit }) else { return nil }
        self.origin = origin
        self.token = token
        self.alive = alive
        let config = URLSessionConfiguration.ephemeral
        config.urlCache = nil
        config.requestCachePolicy = .reloadIgnoringLocalCacheData
        config.httpShouldSetCookies = false
        config.httpCookieStorage = nil
        config.urlCredentialStorage = nil
        config.connectionProxyDictionary = [
            "HTTPEnable": 0, "HTTPSEnable": 0, "SOCKSEnable": 0, "ProxyAutoConfigEnable": 0,
            "ProxyAutoDiscoveryEnable": 0, "ExceptionsList": ["127.0.0.1"]
        ]
        config.timeoutIntervalForRequest = 4
        config.timeoutIntervalForResource = 6
        client = URLSession(configuration: config, delegate: LocalRequestsOnly(), delegateQueue: nil)
    }

    func close() {
        pending?.cancel()
        client.invalidateAndCancel()
    }

    private func request<T: Decodable>(_ endpoint: String, body: [String: String]? = nil) async throws -> T {
        guard alive(), let url = URL(string: origin.absoluteString + "api/reviews/" + endpoint)
        else { throw URLError(.cancelled) }
        var request = URLRequest(url: url)
        request.setValue("pc_session=" + token, forHTTPHeaderField: "Cookie")
        request.setValue("no-store", forHTTPHeaderField: "Cache-Control")
        if let body {
            request.httpMethod = "POST"
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = try JSONEncoder().encode(body)
        }
        let (data, response) = try await client.data(for: request)
        guard alive(), let http = response as? HTTPURLResponse, http.url == url,
              http.statusCode == (endpoint == "interrupt" ? 202 : 200), http.mimeType == "application/json"
        else { throw URLError(.badServerResponse) }
        return try JSONDecoder().decode(T.self, from: data)
    }

    func snapshot() async throws -> ReviewActivity {
        if let pending { return try await pending.value }
        let task = Task<ReviewActivity, Error> { try await request("activity?native=1") }
        pending = task
        defer { pending = nil }
        return try await task.value
    }

    func claim(_ notice: ReviewActivity.Notice) async throws -> Bool {
        struct Receipt: Decodable { let claimed: Bool }
        guard !notice.claimed, notice.body != nil else { return false }
        let receipt: Receipt = try await request("activity/claim", body: ["eventId": notice.eventId, "channel": "system"])
        return receipt.claimed
    }

    func pauseForExit(_ job: ReviewActivity.Job) async throws -> Bool {
        struct Receipt: Decodable { let accepted: Bool }
        guard job.canPause else { return false }
        let receipt: Receipt = try await request("interrupt", body: [
            "projectId": job.projectId, "taskId": job.taskId, "interruptKind": "exit"
        ])
        return receipt.accepted
    }
}
