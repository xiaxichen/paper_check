using System.Net;
using System.Runtime.CompilerServices;
using System.Text;
using System.Text.Json;
using Papercheck;

internal static class Tests
{
    private const string Ready = "papercheck server listening on http://127.0.0.1:52347 (root=private)";
    private const string Id = "notice-0123456789abcdef0123456789abcdef";
    private static readonly DesktopOrigin Origin = DesktopOrigin.Parse(Ready)!;
    private static readonly Job Job = new("proj-101", "task-202", "dv-303", "reviewing");
    private static readonly Notice Notice1 = new(Id, "completed", "result-404", false);
    private static readonly Snapshot Idle = new([], [], true), Active = new([Job], [], true);
    private static readonly PageBusy Quiet = new(false, false, false);
    private static int _count;

    public static async Task Main()
    {
        Origins();
        Messages();
        Filenames();
        await ExportsAsync();
        ProbeResults();
        await ApiAsync();
        await MonitorAsync();
        await ExitAsync();
#if WINDOWS
        NativeSaves();
        Check(LocalSaveProbe.Run() == 0);
#endif
        Console.WriteLine($"Papercheck desktop tests passed ({_count} assertions).");
    }

    private static void Check(bool actual, [CallerArgumentExpression(nameof(actual))] string? expression = null)
    {
        if (!actual) throw new Exception("Check failed: " + expression);
        _count++;
    }

    private static async Task Fails<T>(Func<Task> callback) where T : Exception
    {
        try { await callback(); }
        catch (T) { _count++; return; }
        throw new Exception("Expected " + typeof(T).Name);
    }

    private static void Origins()
    {
        Check(Origin.Root == "http://127.0.0.1:52347/");
        Check(DesktopOrigin.Parse(Ready.Replace("52347", "65535")) is not null);
        foreach (var port in new[] { "", "0", "06555", "-1", "65536", "3.14", "99999999999", "80/xx", "+200" })
            Check(DesktopOrigin.Parse(Ready.Replace("52347", port)) is null);
        foreach (var bad in new[] { "", " " + Ready, Ready + " ", Ready.Replace("private", "user"),
            Ready.Replace("127.0.0.1", "localhost"), Ready.Replace("http:", "https:") })
            Check(DesktopOrigin.Parse(bad) is null);

        Check(Origin.IsResource(Origin.Root, "GET"));
        Check(Origin.IsResource(Origin.Root + "api/reviews/activity?eventId=" + Id, "GET"));
        Check(Origin.IsResource(Origin.Root + "api/reviews/upload", "POST"));
        foreach (var allowed in new[] { "projects", "model/catalog", "model/session", "model/test",
            "review-terms", "materials/preview", "materials/release", "reviews/materials",
            "model/release", "model/forget", "reviews/retry", "reviews/recheck", "reviews/start",
            "reviews/interrupt", "reviews/resume", "reviews/activity/read", "reviews/activity/claim",
            "reviews/activity/preferences", "reviews/task-abc/download" })
            Check(Origin.IsResource(Origin.Root + "api/" + allowed, "POST"));
        foreach (var blocked in new[] { "reviews", "reviews/", "reviews///", "reviews?path=local",
            "reviews;name=x", "reviews/task/../", "reviews/task/export", "reviews/task/export/",
            "reviews/task/export?format=docx", "reviews/task/export;name=x", "reviews/task/%65xport",
            "reviews/task/download?extra=1", "reviews/task/download/", "reviews/a/b/download", "future/export" })
            Check(!Origin.IsResource(Origin.Root + "api/" + blocked, "POST"));
        Check(!Origin.IsResource(Origin.Root, "POST"));
        Check(!Origin.IsResource(Origin.Root + "api/reviews/upload", "PUT"));
        Check(!Origin.IsResource(Origin.Root + "api/desktop/shutdown", "POST"));
        Check(!Origin.IsResource(Origin.Root + "api/reviews/../desktop/shutdown", "POST"));
        foreach (string bad in new[] { "https://127.0.0.1:52347/", "http://127.0.0.1:52348/", "http://127.0.0.1:52347.evil/",
            "http://127.0.0.1:52347@other.example/", "file:///notes", "about:blank", "mailto:user@example.com",
            "http://localhost:52347/", "data:text/html,abc", Origin.Root + "path\\segment", Origin.Root + "\n" })
            Check(!Origin.IsResource(bad, "GET") && !Origin.IsRoot(bad));

        var blob = "blob:" + Origin.Root + "1f089fdf-cf5c-4500-91da-c6b1b450be09";
        Check(Origin.IsBlob(blob));
        Check(!Origin.IsBlob(blob + "#x"));
        Check(!Origin.IsBlob(blob.Replace("52347", "52348")));
        Check(!Origin.IsBlob("blob:" + Origin.Root + "wrong"));
        var download = Origin.Root + "api/reviews/task-123/download";
        Check(Origin.IsExport(download, "POST"));
        Check(Origin.IsExport(download.Replace("task-123", "task.v1"), "POST"));
        Check(!Origin.IsExport(download.Replace("task-123", ".."), "POST"));
        Check(!Origin.IsExport(download.Replace("task-123", new string('x', 65)), "POST"));
        Check(!Origin.IsExport(download, "GET"));
        Check(!Origin.IsExport(download.Replace("task-123", "bad/task"), "POST"));
        Check(!Origin.IsExport(download + "?format=xlsx", "POST"));
    }

    private static void Messages()
    {
        foreach (var action in new[] { "ready", "started", "preferences", "requestPermission", "settings" })
            Check(BridgeMessage.Parse(JsonSerializer.Serialize(new { action })) == new BridgeMessage(action, null));
        Check(BridgeMessage.Parse(JsonSerializer.Serialize(new { action = "read", eventId = Id })) == new BridgeMessage("read", Id));
        foreach (var bad in new[] { "null", "[]", "{", "{}", "{\"action\":\"read\"}", "{\"action\":\"exec\"}",
            "{\"action\":\"ready\",\"value\":1}", "{\"action\":\"ready\",\"action\":\"read\"}",
            "{\"action\":\"settings\",\"eventId\":\"a\"}", "{\"action\":[\"ready\"]}",
            "{\"action\":\"read\",\"eventId\":\"notice-a\"}", new string('x', 300) })
            Check(BridgeMessage.Parse(bad) is null);

        var ticket = Notice.ActivationPrefix + Id;
        Check(Notice.Activation(["--notice", ticket]) == Id);
        Check(Notice.Activation(["--notice", ticket, "extra"]) is null);
        foreach (var bad in new[] { Id, ticket.ToUpperInvariant(), ticket + "?extra", ticket + "/", ticket + "\n",
            ticket[..^1], ticket.Replace("notice-", "notice-%20"), "file:///tmp/item" })
            Check(Notice.Activation(["--notice", bad]) is null);
        Check(Notice1.Body == "审查完成，清单可查看。");
        Check((Notice1 with { ResultId = null }).Body is null);
        Check((Notice1 with { EventId = "notice-invalid" }).Body is null);
        Check((Notice1 with { Status = "partial" }).Body is not null);
        Check((Notice1 with { Status = "failed", ResultId = null }).Body is not null);
        Check((Notice1 with { Status = "interrupted", ResultId = null }).Body is not null);
        Check((Notice1 with { Status = "queued" }).Body is null);
    }

    private static void Filenames()
    {
        const string mime = "application/vnd.openxmlformats-officedocument.";
        Check(ExportPolicy.Extension(mime + "spreadsheetml.sheet") == ".xlsx");
        Check(ExportPolicy.Extension(mime + "wordprocessingml.document; charset=utf-8") == ".docx");
        Check(ExportPolicy.Extension("application/octet-stream") is null);
        Check(ExportPolicy.ValidName("审查 清单.第二轮.XLSX", ".xlsx"));
        Check(ExportPolicy.ValidName("Review.docx", ".docx"));
        Check(!ExportPolicy.ValidName("Review.docx", ".xlsx"));
        Check(!ExportPolicy.ValidName("Review.exe", ".exe"));
        foreach (var name in new[] { "PRN", "COM1", "com²", "COM0", "LPT9", "lpt³", "aux", "CON", "Nul", "con.更多",
            "NUL .txt", "conin$", "conout$", "clock$", ".", "..", "", @"..\draft", "a/b", @"C:\review", "x:alternate",
            "a<b", "a>b", "a|b", "a*b", "?file", "a\u202eb", "x\0y", "x\ny", new string('a', 251) })
            Check(!ExportPolicy.ValidName(name + ".docx", ".docx"));
        Check(!ExportPolicy.ValidName("review.xlsx ", ".xlsx"));
        Check(!ExportPolicy.ValidName("review.xlsx.", ".xlsx"));
        Check(ExportPolicy.IsInside(@"C:\Review\Data\project", @"c:\review\DATA"));
        Check(ExportPolicy.IsInside(@"C:\Review\Data", @"c:\review\DATA"));
        Check(!ExportPolicy.IsInside(@"C:\Review\DataBackup", @"C:\Review\Data"));
    }

    private static async Task ExportsAsync()
    {
        long now = 0;
        var gate = new ExportGate(() => now);
        const string mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";
        string url = Origin.Root + "api/reviews/task-1/download";
        ExitKind CloseState() => ExitState.Decide(Idle, Quiet, gate.Saving, true).Kind;
        Check(!gate.Saving && CloseState() == ExitKind.Idle);
        var first = gate.Begin(url)!;
        Check(gate.Saving && CloseState() == ExitKind.Exporting);
        Check(gate.Begin(url) is null && gate.Begin(url + "2") is null);
        gate.Received(url, null, 403, "");
        gate.Received(url, "unrelated", 200, mime);
        gate.Received(url + "2", first.Id, 200, mime);
        Check(gate.Saving && !first.Format.Task.IsCompleted);
        gate.Received(url, first.Id, 200, mime);
        Check(await first.Format.Task == ".xlsx");
        // The page has set export.busy=false, but DownloadStarting is still queued.
        Check(CloseState() == ExitKind.Exporting && gate.Begin(url) is null);
        now += 29_999;
        Check(CloseState() == ExitKind.Exporting && gate.StartDownload() == first);
        now += 180_000; // A user may leave the native save dialog open.
        Check(gate.Saving && gate.StartDownload() is null && gate.Begin(url) is null);
        gate.Finish(first);
        Check(CloseState() == ExitKind.Idle);

        var aborted = gate.Begin(url)!;
        now += 120_000;
        Check(!gate.Saving && await aborted.Format.Task is null);
        var delayed = gate.Begin(url)!;
        gate.Received(url, aborted.Id, 200, mime);
        gate.Finish(aborted);
        Check(gate.Saving && !delayed.Format.Task.IsCompleted);
        gate.Received(url, delayed.Id, 200, mime);
        now += 30_000;
        Check(gate.StartDownload() is null && !gate.Saving);
        var failed = gate.Begin(url)!;
        gate.Received(url, failed.Id, 500, mime);
        Check(!gate.Saving && await failed.Format.Task is null);
        var invalid = gate.Begin(url)!;
        gate.Received(url, invalid.Id, 200, "text/html");
        Check(!gate.Saving && await invalid.Format.Task is null);
        var reordered = gate.Begin(url)!;
        Check(gate.StartDownload() == reordered && gate.Saving);
        gate.Received(url, reordered.Id, 200, mime);
        Check(await reordered.Format.Task == ".xlsx" && CloseState() == ExitKind.Exporting);
        gate.Finish(reordered);
        var interrupted = gate.Begin(url)!;
        Check(gate.StartDownload() == interrupted);
        gate.Finish(interrupted);
        Check(!gate.Saving && await interrupted.Format.Task is null);
    }

    private static void ProbeResults()
    {
        bool cleaned = false;
        Check(ProbeCleanup.Complete(0, true, () => cleaned = true, 45) == 0 && cleaned);
        cleaned = false;
        Check(ProbeCleanup.Complete(0, false, () => cleaned = true, 45) == 45 && cleaned);
        Check(ProbeCleanup.Complete(0, true, () => throw new IOException(), 45) == 45);
        Check(ProbeCleanup.Complete(0, true, () => throw new IOException(), 58) == 58);
        foreach (var code in new[] { 41, 42, 43, 44, 52, 56, 57 })
            Check(ProbeCleanup.Complete(code, false, () => throw new IOException(), 45) == code);
    }

    private sealed class Handler : HttpMessageHandler
    {
        public HttpStatusCode Code = HttpStatusCode.OK;
        public string MediaType = "application/json", Response = "", Body = "", Url = "", Cookie = "";
        public int Count;
        public bool ReplaceUri;
        public Action? AfterSend;
        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
        {
            Count++;
            Url = request.RequestUri!.AbsoluteUri;
            Cookie = request.Headers.GetValues("Cookie").Single();
            Check(!request.Headers.Contains("X-Papercheck-Desktop"));
            Check(request.Headers.CacheControl!.NoStore);
            if (request.Content is not null)
            {
                Check(request.Method == HttpMethod.Post);
                var size = request.Content.Headers.ContentLength;
                Body = await request.Content.ReadAsStringAsync(cancellationToken);
                Check(size > 0 && size == Encoding.UTF8.GetByteCount(Body));
            }
            else Check(request.Method == HttpMethod.Get);
            AfterSend?.Invoke();
            return new HttpResponseMessage(Code)
            {
                RequestMessage = ReplaceUri ? new HttpRequestMessage(HttpMethod.Get, "http://127.0.0.1:52348/") : request,
                Content = new StringContent(Response, Encoding.UTF8, MediaType)
            };
        }
    }

    private static async Task ApiAsync()
    {
        string session = new('c', 64);
        var mock = new Handler();
        bool alive = true;
        using var api = new ReviewApi(Origin, session, () => alive, mock);
        mock.Response = JsonSerializer.Serialize(new Snapshot([Job], [Notice1], true), ReviewApi.Json);
        var result = await api.SnapshotAsync(default);
        Check(result.Active.Single() == Job && result.Unread.Single() == Notice1);
        Check(mock.Url == Origin.Root + "api/reviews/activity?native=1");
        Check(mock.Cookie == "pc_session=" + session);
        mock.Response = """{"claimed":true}""";
        Check(await api.ClaimAsync(Notice1, default));
        Check(mock.Url == Origin.Root + "api/reviews/activity/claim");
        Check(mock.Body == JsonSerializer.Serialize(new { eventId = Id, channel = "system" }));
        Check(!await api.ClaimAsync(Notice1 with { Claimed = true }, default));
        Check(!await api.ClaimAsync(Notice1 with { EventId = "invalid" }, default));
        Check(mock.Count == 2);
        mock.Response = """{"accepted":true}""";
        await Fails<InvalidDataException>(() => api.PauseAsync(Job, default));
        mock.Code = HttpStatusCode.Accepted;
        Check(await api.PauseAsync(Job, default));
        Check(mock.Url == Origin.Root + "api/reviews/interrupt");
        Check(mock.Body == """{"projectId":"proj-101","taskId":"task-202","interruptKind":"exit"}""");
        Check(!await api.PauseAsync(Job with { Status = "aggregating" }, default));
        Check(await api.ShutdownAsync(default));
        Check(mock.Url == Origin.Root + "api/desktop/shutdown" && mock.Body == "{}");
        mock.Code = HttpStatusCode.Conflict;
        await Fails<InvalidDataException>(() => api.ShutdownAsync(default));
        mock.Code = HttpStatusCode.Redirect;
        await Fails<InvalidDataException>(() => api.SnapshotAsync(default));
        mock.Code = HttpStatusCode.OK;
        mock.ReplaceUri = true;
        await Fails<InvalidDataException>(() => api.SnapshotAsync(default));
        mock.ReplaceUri = false;
        mock.MediaType = "text/html";
        await Fails<InvalidDataException>(() => api.SnapshotAsync(default));
        mock.MediaType = "application/json";
        mock.Response = """{"active":[],"unread":[]}""";
        await Fails<JsonException>(() => api.SnapshotAsync(default));
        mock.Response = """{"active":[null],"unread":[],"notifyOnFinish":true}""";
        await Fails<InvalidDataException>(() => api.SnapshotAsync(default));
        mock.Response = JsonSerializer.Serialize(Idle, ReviewApi.Json);
        mock.AfterSend = () => alive = false;
        await Fails<OperationCanceledException>(() => api.SnapshotAsync(default));
        int sent = mock.Count;
        await Fails<OperationCanceledException>(() => api.SnapshotAsync(default));
        Check(sent == mock.Count);
    }

    private sealed class FakeApi : IReviewApi
    {
        public Queue<Snapshot> Responses = new();
        public Snapshot Fallback = Idle;
        public bool Accepted = true, Claimed = true;
        public int Polls, Pauses, Claims;
        public Action? DuringClaim;
        public Task<Snapshot> SnapshotAsync(CancellationToken token)
        {
            Polls++;
            return Task.FromResult(Responses.TryDequeue(out var value) ? value : Fallback);
        }

        public Task<bool> PauseAsync(Job job, CancellationToken token)
        {
            Pauses++;
            return Task.FromResult(Accepted);
        }

        public Task<bool> ClaimAsync(Notice notice, CancellationToken token)
        {
            Claims++;
            DuringClaim?.Invoke();
            return Task.FromResult(Claimed);
        }
    }

    private sealed class FakeNotifications : INotifications
    {
        public string Permission { get; set; } = "granted";
        public int Posted, Settings;
        public string? Removed;
        public bool Succeeds = true;
        public bool Show(Notice notice) { Posted++; return Succeeds; }
        public void Clear(string id) => Removed = id;
        public bool OpenSettings() { Settings++; return true; }
    }

    private static async Task MonitorAsync()
    {
        var api = new FakeApi();
        var push = new FakeNotifications();
        bool foreground = true;
        string? reported = null;
        using var lifetime = new CancellationTokenSource();
        var monitor = new ReviewMonitor(api, push, () => foreground,
            (permission, _) => reported = permission, lifetime.Token);
        var unread = new Snapshot([], [Notice1], true);
        api.Fallback = unread;
        await monitor.PollAsync();
        Check(api.Claims == 0);
        foreground = false;
        monitor.Handle(new("settings", null));
        Check(push.Settings == 0);
        api.Fallback = unread with { NotifyOnFinish = false };
        await monitor.PollAsync();
        api.Fallback = unread with { Unread = [Notice1 with { Claimed = true }, Notice1 with { ResultId = null }] };
        await monitor.PollAsync();
        api.Fallback = unread;
        push.Permission = "denied";
        await monitor.PollAsync();
        Check(api.Claims == 0 && push.Posted == 0);
        push.Permission = "granted";
        api.Claimed = false;
        await monitor.PollAsync();
        Check(api.Claims == 1 && push.Posted == 0);
        api.Claimed = true;
        api.DuringClaim = () => foreground = true;
        await monitor.PollAsync();
        Check(api.Claims == 2 && push.Posted == 0);
        foreground = false;
        api.DuringClaim = () => monitor.Handle(new("read", Id));
        await monitor.PollAsync();
        Check(push.Removed == Id && push.Posted == 0);
        api.DuringClaim = () =>
        {
            api.Fallback = Idle;
            monitor.Handle(new("preferences", null));
        };
        var before = api.Polls;
        await monitor.PollAsync();
        Check(api.Polls == before + 2 && push.Posted == 0);
        api.Fallback = unread;
        api.DuringClaim = null;
        push.Succeeds = false;
        await monitor.PollAsync();
        Check(push.Posted == 1 && reported == "unavailable");
        push.Succeeds = true;
        await monitor.PollAsync();
        Check(push.Posted == 2 && reported == "granted");
        lifetime.Cancel();
        await monitor.PollAsync();
        Check(push.Posted == 2);
    }

    private sealed class FakePage : IReviewPage
    {
        public bool Saving { get; set; }
        public bool Initialized => true;
        public Queue<PageBusy?> Readings = new();
        public int Refreshes;
        public Task<PageBusy?> BusyAsync() => Task.FromResult(Readings.TryDequeue(out var busy) ? busy : Quiet);
        public void Refresh() => Refreshes++;
    }

    private static async Task ExitAsync()
    {
        Check(ExitState.Decide(Idle, Quiet, false, true).Kind == ExitKind.Idle);
        Check(ExitState.Decide(Idle, null, false, false).Kind == ExitKind.Idle);
        Check(ExitState.Decide(Idle, null, false, true).Kind == ExitKind.Unknown);
        Check(ExitState.Decide(null, Quiet, false, true).Kind == ExitKind.Unknown);
        Check(ExitState.Decide(Idle, Quiet with { Active = true }, false, true).Kind == ExitKind.Waiting);
        Check(ExitState.Decide(Active, Quiet, true, true).Kind == ExitKind.Exporting);
        Check(ExitState.Decide(Active, Quiet with { Exporting = true }, false, true).Kind == ExitKind.Exporting);
        Check(ExitState.Decide(Active, Quiet with { Submitting = true }, false, true).Kind == ExitKind.Submitting);
        Check(ExitState.Decide(Active, Quiet, false, true).Current == Job);
        Check(ExitState.Decide(Active with { Active = [Job, Job] }, Quiet, false, true).Kind == ExitKind.Waiting);
        Check(ExitState.Decide(Active with { Active = [Job with { Status = "aggregating" }] }, Quiet, false, true).Kind == ExitKind.Saving);
        Check(ExitState.Decide(Active with { Active = [Job with { Status = "queued" }] }, Quiet, false, true).Kind == ExitKind.Waiting);
        var api = new FakeApi();
        var page = new FakePage();
        var flow = new ReviewExit(api, page);
        api.Responses = new([Active, Active, Idle, Idle]);
        page.Readings = new([Quiet, Quiet with { Active = true }, Quiet]);
        Check(await flow.PauseAndWaitAsync(Job, default));
        Check(api.Polls == 4 && api.Pauses == 1 && page.Refreshes == 2);
        api.Responses = new([Active, Active with { Active = [Job with { DocumentVersion = "changed" }] }]);
        Check(!await flow.PauseAndWaitAsync(Job, default));
        api.Responses = new([Active]);
        Check(!await flow.PauseAndWaitAsync(Job with { ProjectId = "foreign" }, default));
        Check(api.Pauses == 2);
        api.Responses = new([Active with { Active = [Job with { Progress = new Progress(true) }] }, Idle]);
        Check(await flow.PauseAndWaitAsync(Job, default) && api.Pauses == 2);
        api.Responses = new([Active, Idle]);
        page.Readings = new([Quiet, Quiet with { Exporting = true }]);
        Check(!await flow.PauseAndWaitAsync(Job, default));
        api.Responses = new([Active]);
        api.Accepted = false;
        Check(!await flow.PauseAndWaitAsync(Job, default));
        api.Accepted = true;
        api.Fallback = Active;
        using var stop = new CancellationTokenSource();
        stop.CancelAfter(50);
        await Fails<OperationCanceledException>(() => flow.PauseAndWaitAsync(Job, stop.Token));
    }

#if WINDOWS
    private static void NativeSaves()
    {
        var folder = Path.Combine(Path.GetTempPath(), "Papercheck-save-tests-" + Guid.NewGuid().ToString("N"));
        PrivateFolders.CreatePrivate(folder);
        try
        {
            var source = Path.Combine(folder, "source.xlsx");
            var output = Path.Combine(folder, "中文清单.xlsx");
            File.WriteAllText(source, "first");
            SafeExport.Publish(source, output, ".xlsx", default);
            Check(File.ReadAllText(output) == "first");
            File.WriteAllText(source, "second");
            try { SafeExport.Publish(source, output, ".xlsx", default); throw new Exception("Overwritten"); }
            catch (SafeExport.DuplicateNameException) { }
            Check(File.ReadAllText(output) == "first");
            using var stop = new CancellationTokenSource();
            stop.Cancel();
            try { SafeExport.Publish(source, Path.Combine(folder, "cancel.xlsx"), ".xlsx", stop.Token); }
            catch (OperationCanceledException) { }
            Check(Directory.GetFiles(folder).Length == 2);
            var race = Path.Combine(folder, "race.xlsx");
            int wins = 0;
            Parallel.For(0, 8, _ =>
            {
                try { SafeExport.Publish(source, race, ".xlsx", default); Interlocked.Increment(ref wins); }
                catch (SafeExport.DuplicateNameException) { }
            });
            Check(wins == 1 && File.ReadAllText(race) == "second");
            Check(Directory.GetFiles(folder).Length == 3);
        }
        finally { Directory.Delete(folder, true); }
    }
#endif
}
