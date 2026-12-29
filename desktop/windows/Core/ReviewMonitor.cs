namespace Papercheck;

internal interface INotifications
{
    string Permission { get; }
    bool Show(Notice notice);
    void Clear(string id);
    bool OpenSettings();
}

/// Runs on the UI synchronization context. Coalesce ticks so a slow local
/// request never results in concurrent system claims for the same notice.
internal sealed class ReviewMonitor(
    IReviewApi api, INotifications notifications, Func<bool> foreground,
    Action<string, bool> report, CancellationToken lifetime)
{
    private bool _dirty, _polling, _deliveryFailed;
    private string? _posting;
    private int _revision;

    public void Report()
    {
        var permission = notifications.Permission;
        report(_deliveryFailed && permission == "granted" ? "unavailable" : permission, foreground());
    }

    public void DeliveryFailed()
    {
        _deliveryFailed = true;
        Report();
    }

    public void Handle(BridgeMessage message)
    {
        switch (message.Action)
        {
            case "read" when Notice.Valid(message.EventId):
                if (_posting == message.EventId) _posting = null;
                notifications.Clear(message.EventId!);
                return;
            case "preferences":
                _revision++;
                break;
            case "settings":
                if (foreground() && !notifications.OpenSettings()) DeliveryFailed();
                return;
        }
        Changed();
    }

    public void Changed()
    {
        Report();
        _ = PollAsync();
    }

    private bool Background(int revision) => !lifetime.IsCancellationRequested && !foreground() && revision == _revision;

    public async Task PollAsync()
    {
        _dirty = true;
        if (_polling) return;
        _polling = true;
        try
        {
            while (_dirty && !lifetime.IsCancellationRequested)
            {
                _dirty = false;
                var revision = _revision;
                try
                {
                    var snapshot = await api.SnapshotAsync(lifetime);
                    if (!snapshot.NotifyOnFinish || !Background(revision) || notifications.Permission != "granted")
                        continue;
                    foreach (var notice in snapshot.Unread)
                    {
                        if (notice.Claimed || notice.Body is null) continue;
                        if (!Background(revision)) break;
                        _posting = notice.EventId;
                        if (!await api.ClaimAsync(notice, lifetime) || _posting != notice.EventId ||
                            !Background(revision) || notifications.Permission != "granted") continue;
                        if (!notifications.Show(notice)) { DeliveryFailed(); break; }
                        if (_deliveryFailed) { _deliveryFailed = false; Report(); }
                    }
                }
                // A missed tick is retried. Claims never mark the item read.
                catch (Exception) { }
                finally { _posting = null; }
            }
        }
        finally { _polling = false; }
    }
}
