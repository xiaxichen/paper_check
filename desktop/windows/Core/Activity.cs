using System.Net;
using System.Net.Http.Json;
using System.Text.Json;

namespace Papercheck;

internal sealed record Progress(bool PauseRequested);
internal sealed record Job(string ProjectId, string TaskId, string DocumentVersion, string Status, Progress? Progress = null)
{
    public bool Pausable => Status is "reviewing" or "indexing" &&
        !string.IsNullOrEmpty(ProjectId) && !string.IsNullOrEmpty(TaskId) && !string.IsNullOrEmpty(DocumentVersion);
    public bool Matches(Job other) => ProjectId == other.ProjectId &&
        TaskId == other.TaskId && DocumentVersion == other.DocumentVersion;
}
internal sealed record Snapshot(Job[] Active, Notice[] Unread, bool NotifyOnFinish);
internal sealed record PageBusy(bool Submitting, bool Exporting, bool Active);

internal interface IReviewApi
{
    Task<Snapshot> SnapshotAsync(CancellationToken token);
    Task<bool> PauseAsync(Job job, CancellationToken token);
    Task<bool> ClaimAsync(Notice notice, CancellationToken token);
}

/// No proxy, redirects, default credentials, shared cookies or user-supplied request targets.
internal sealed class ReviewApi : IReviewApi, IDisposable
{
    private readonly Func<bool> _alive;
    private readonly HttpClient _client;
    internal static readonly JsonSerializerOptions Json = new(JsonSerializerDefaults.Web)
    {
        RespectRequiredConstructorParameters = true,
        RespectNullableAnnotations = true,
        MaxDepth = 12
    };

    public ReviewApi(DesktopOrigin origin, string session, Func<bool> alive, HttpMessageHandler? testHandler = null)
    {
        if (session.Length != 64 || session.AsSpan().IndexOfAnyExcept("0123456789abcdef") >= 0)
            throw new ArgumentException(nameof(session));
        _alive = alive;
        _client = new HttpClient(testHandler ?? new SocketsHttpHandler
        {
            UseCookies = false, UseProxy = false, AllowAutoRedirect = false,
            Credentials = null, ConnectTimeout = TimeSpan.FromSeconds(3)
        })
        {
            BaseAddress = new Uri(origin.Root), Timeout = TimeSpan.FromSeconds(6),
            MaxResponseContentBufferSize = 4 * 1024 * 1024
        };
        _client.DefaultRequestHeaders.Add("Cookie", "pc_session=" + session);
        _client.DefaultRequestHeaders.Add("Cache-Control", "no-store");
    }

    private async Task<T> RequestAsync<T>(string route, CancellationToken token, object? body = null,
        HttpStatusCode expected = HttpStatusCode.OK) where T : class
    {
        token.ThrowIfCancellationRequested();
        if (!_alive()) throw new OperationCanceledException();
        using var request = new HttpRequestMessage(body is null ? HttpMethod.Get : HttpMethod.Post, route);
        if (body is not null) request.Content = JsonContent.Create(body);
        // The Python HTTP handler requires Content-Length, not chunked transfer encoding.
        if (request.Content is not null) await request.Content.LoadIntoBufferAsync(token);
        using var response = await _client.SendAsync(request, token);
        if (response.StatusCode != expected || response.RequestMessage?.RequestUri != request.RequestUri ||
            response.Content.Headers.ContentType?.MediaType != "application/json")
            throw new InvalidDataException();
        var data = await response.Content.ReadFromJsonAsync<T>(Json, token);
        if (route != "api/desktop/shutdown" && !_alive()) throw new OperationCanceledException();
        return data ?? throw new InvalidDataException();
    }

    private sealed record ClaimedReply(bool Claimed);
    private sealed record AcceptedReply(bool Accepted);

    public async Task<Snapshot> SnapshotAsync(CancellationToken token)
    {
        var snapshot = await RequestAsync<Snapshot>("api/reviews/activity?native=1", token);
        if (snapshot.Active.Any(job => job is null) || snapshot.Unread.Any(item => item is null))
            throw new InvalidDataException();
        return snapshot;
    }

    public async Task<bool> ClaimAsync(Notice notice, CancellationToken token) =>
        !notice.Claimed && notice.Body is not null &&
        (await RequestAsync<ClaimedReply>("api/reviews/activity/claim", token,
            new { notice.EventId, channel = "system" })).Claimed;

    public async Task<bool> PauseAsync(Job job, CancellationToken token) =>
        job.Pausable && (await RequestAsync<AcceptedReply>("api/reviews/interrupt", token,
            new { job.ProjectId, job.TaskId, interruptKind = "exit" }, HttpStatusCode.Accepted)).Accepted;

    public async Task<bool> ShutdownAsync(CancellationToken token) =>
        (await RequestAsync<AcceptedReply>("api/desktop/shutdown", token, new { }, HttpStatusCode.Accepted)).Accepted;

    public void Dispose() => _client.Dispose();
}

internal enum ExitKind { Idle, Exporting, Submitting, Saving, Waiting, Unknown, Review }
internal sealed record ExitState(ExitKind Kind, Job? Current = null)
{
    public string Explanation => Kind switch
    {
        ExitKind.Exporting => "正在导出清单，请等待文件保存完成。",
        ExitKind.Submitting => "正在准备文档，请等待本机服务确认接收。",
        ExitKind.Saving => "正在汇总并保存清单，请等待保存完成。",
        ExitKind.Waiting => "正在确认本轮审查状态，请稍候。",
        ExitKind.Review => "暂停后退出会等待已发出的检查结束，并保存进度。",
        _ => "暂时无法确认任务状态，请等待本机服务恢复连接。"
    };

    public static ExitState Decide(Snapshot? snapshot, PageBusy? busy, bool saving, bool initialized)
    {
        if (saving || busy?.Exporting == true) return new(ExitKind.Exporting);
        if (busy?.Submitting == true) return new(ExitKind.Submitting);
        if (!initialized && snapshot?.Active.Length == 0) return new(ExitKind.Idle);
        if (snapshot is null || busy is null) return new(ExitKind.Unknown);
        if (snapshot.Active.Length == 0) return new(busy.Active ? ExitKind.Waiting : ExitKind.Idle);
        if (snapshot.Active.Any(job => job.Status == "aggregating")) return new(ExitKind.Saving);
        return snapshot.Active is [{ Pausable: true } job] ? new(ExitKind.Review, job) : new(ExitKind.Waiting);
    }
}

internal interface IReviewPage
{
    bool Saving { get; }
    bool Initialized { get; }
    Task<PageBusy?> BusyAsync();
    void Refresh();
}

internal sealed class ReviewExit(IReviewApi api, IReviewPage page)
{
    public async Task<ExitState> StateAsync(CancellationToken token)
    {
        Snapshot? snapshot = null;
        try { snapshot = await api.SnapshotAsync(token); }
        catch (Exception) when (!token.IsCancellationRequested) { }
        var busy = await page.BusyAsync();
        return ExitState.Decide(snapshot, busy, page.Saving, page.Initialized);
    }

    // A 202 acknowledges the request. Persistence is established by a drained
    // ledger followed by an idle page, with no new job appearing in between.
    public async Task<bool> PauseAndWaitAsync(Job expected, CancellationToken token)
    {
        var state = await StateAsync(token);
        if (state.Current is not { } job || !job.Matches(expected)) return false;
        token.ThrowIfCancellationRequested();
        if (job.Progress?.PauseRequested != true)
        {
            if (!await api.PauseAsync(job, token)) return false;
            page.Refresh();
        }
        var saved = false;
        while (true)
        {
            token.ThrowIfCancellationRequested();
            var snapshot = await api.SnapshotAsync(token);
            if (page.Saving) return false;
            if (snapshot.Active.Length == 0)
            {
                if (!saved) { saved = true; page.Refresh(); }
                if (await page.BusyAsync() is not { Submitting: false, Exporting: false } busy || page.Saving)
                    return false;
                if (!busy.Active) return !token.IsCancellationRequested;
            }
            else if (saved || snapshot.Active.Length != 1 || !snapshot.Active[0].Matches(job)) return false;
            await Task.Delay(500, token);
        }
    }
}
