namespace Papercheck;

/// One export spans the HTTP request, the gap before the renderer starts the
/// blob download, the download itself and the native save dialog. All methods
/// run on the host dispatcher. Never clear a newer ticket from a late callback.
internal sealed class ExportGate(Func<long>? clock = null)
{
    public const string Header = "X-Papercheck-Export-Id";
    private long Now => clock?.Invoke() ?? Environment.TickCount64;
    private Ticket? _ticket;

    internal sealed class Ticket(string url, long until)
    {
        public string Id { get; } = Guid.NewGuid().ToString("N");
        public string Url { get; } = url;
        internal long Until = until;
        internal bool Downloading;
        internal readonly TaskCompletionSource<string?> Format =
            new(TaskCreationOptions.RunContinuationsAsynchronously);
    }

    private Ticket? Current
    {
        get
        {
            // Aborted fetches need not produce a response callback. Recheck
            // the deadline on every exit, notice, request and download path.
            if (_ticket is { Downloading: false } pending && Now >= pending.Until) Finish(pending);
            return _ticket;
        }
    }

    public bool Saving => Current is not null;

    public Ticket? Begin(string url)
    {
        if (Current is not null) return null;
        return _ticket = new Ticket(url, Now + 120_000);
    }

    public void Received(string url, string? id, int status, string type)
    {
        if (Current is not { } ticket || id != ticket.Id || url != ticket.Url ||
            ticket.Format.Task.IsCompleted) return;
        if (status != 200 || ExportPolicy.Extension(type) is not { } ext)
        {
            Finish(ticket);
            return;
        }
        ticket.Until = Now + 30_000;
        ticket.Format.TrySetResult(ext);
    }

    public Ticket? StartDownload()
    {
        if (Current is not { Downloading: false } ticket) return null;
        ticket.Downloading = true;
        return ticket;
    }

    public void Finish(Ticket ticket)
    {
        if (_ticket == ticket) _ticket = null;
        ticket.Format.TrySetResult(null);
    }
}
