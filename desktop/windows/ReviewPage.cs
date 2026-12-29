using System.Text.Json;
using System.Windows;
using Microsoft.Web.WebView2.Core;
using Microsoft.Win32;

namespace Papercheck;

internal sealed class ReviewPage(Window owner, Browser browser, DesktopOrigin origin,
    Func<bool> alive, string temp, CancellationToken lifetime) : IReviewPage
{
    private CoreWebView2 Core => browser.Core;
    private bool Current => !lifetime.IsCancellationRequested && alive() && origin.IsRoot(Core.Source);
    public bool Initialized { get; private set; }
    public bool Saving => _exports.Saving;
    public event Action<BridgeMessage>? Message;
    public event Action? Failed;
    private ulong? _navigation;
    private readonly ExportGate _exports = new();
    private CoreWebView2DownloadOperation? _download;

    public async Task LoadAsync(string folder, string session)
    {
        await browser.InitializeAsync(folder, origin.Root);
        lifetime.ThrowIfCancellationRequested();
        if (!alive()) throw new IOException();
        Core.Profile.DefaultDownloadFolderPath = temp;
        Core.NavigationStarting += (_, e) =>
        {
            // This workbench is a single document. In particular, no redirect
            // or reload may replay the private bootstrap header.
            if (_navigation is not null || !alive() || e.IsRedirected || !origin.IsRoot(e.Uri)) e.Cancel = true;
            else _navigation = e.NavigationId;
        };
        Core.NavigationCompleted += (_, e) =>
        {
            if (_navigation == e.NavigationId && (!e.IsSuccess || e.HttpStatusCode != 200 || !Current))
                Failed?.Invoke();
        };
        Core.ProcessFailed += (_, e) =>
        {
            if (e.ProcessFailedKind is CoreWebView2ProcessFailedKind.BrowserProcessExited or
                CoreWebView2ProcessFailedKind.RenderProcessExited) Failed?.Invoke();
        };
        Core.WebResourceRequested += Requested;
        Core.WebResourceResponseReceived += Received;
        Core.DownloadStarting += Download;
        // Core.WebMessageReceived is for the top document only. Never subscribe to frame messages.
        Core.WebMessageReceived += (_, e) =>
        {
            if (!Current || !origin.IsRoot(e.Source) || e.AdditionalObjects is { Count: > 0 }) return;
            var message = BridgeMessage.Parse(e.WebMessageAsJson);
            if (message is null) return;
            if (message.Action == "ready")
            {
                if (Initialized) return;
                Initialized = true;
            }
            if (Initialized) Message?.Invoke(message);
        };
        var request = browser.Environment.CreateWebResourceRequest(origin.Root, "GET", null,
            "X-Papercheck-Desktop: " + session + "\r\n");
        Core.NavigateWithWebResourceRequest(request);
    }

    private void Requested(object? sender, CoreWebView2WebResourceRequestedEventArgs e)
    {
        var request = e.Request;
        var uri = request.Uri;
        var method = request.Method;
        bool image = e.ResourceContext == CoreWebView2WebResourceContext.Image &&
            uri.StartsWith("data:image/", StringComparison.OrdinalIgnoreCase);
        if (lifetime.IsCancellationRequested || !alive() ||
            e.RequestedSourceKind != CoreWebView2WebResourceRequestSourceKinds.Document ||
            !(origin.IsResource(uri, method) || method == "GET" && (origin.IsBlob(uri) || image)) ||
            e.ResourceContext == CoreWebView2WebResourceContext.Document && !origin.IsRoot(uri))
        {
            browser.Reject(e);
            return;
        }
        if (!origin.IsExport(uri, method)) return;
        if (!Current || !Initialized || _exports.Begin(uri) is not { } ticket)
        {
            browser.Reject(e);
            return;
        }
        // A second request to the same URL can be rejected while the first
        // one is still pending. Correlate only our own committed request.
        try { request.Headers.SetHeader(ExportGate.Header, ticket.Id); }
        catch (Exception) { _exports.Finish(ticket); browser.Reject(e); }
    }

    private void Received(object? sender, CoreWebView2WebResourceResponseReceivedEventArgs e)
    {
        if (lifetime.IsCancellationRequested || !alive()) return;
        string uri = e.Request.Uri;
        if (!origin.IsRoot(uri) && !origin.IsExport(uri, e.Request.Method)) return;
        string type = e.Response.Headers.Contains("Content-Type") ? e.Response.Headers.GetHeader("Content-Type") : "";
        if (origin.IsRoot(uri))
        {
            if (e.Response.StatusCode != 200 || !type.Split(';')[0].Trim().Equals("text/html", StringComparison.OrdinalIgnoreCase))
                Failed?.Invoke();
        }
        else if (e.Request.Headers.Contains(ExportGate.Header))
        {
            _exports.Received(uri, e.Request.Headers.GetHeader(ExportGate.Header), e.Response.StatusCode, type);
        }
    }

    private void Post(object data)
    {
        if (!Initialized || !Current) return;
        try { Core.PostWebMessageAsJson(JsonSerializer.Serialize(data)); }
        catch (Exception) { Failed?.Invoke(); }
    }

    public void Report(string permission, bool front) => Post(new { action = "native", permission, front });
    public void Refresh() => Post(new { action = "refresh" });
    public void Open(string id, bool preserve)
    {
        if (Notice.Valid(id)) Post(new { action = "open", eventId = id, preserve = preserve || Saving });
    }
    private void Feedback(string level, string text) => Post(new { action = "message", level, text });

    public async Task<PageBusy?> BusyAsync()
    {
        if (!Initialized || !Current) return null;
        try
        {
            string json = await Core.ExecuteScriptAsync("window.PapercheckActivity.busy()")
                .WaitAsync(TimeSpan.FromSeconds(4), lifetime);
            return Current ? JsonSerializer.Deserialize<PageBusy>(json, ReviewApi.Json) : null;
        }
        catch (Exception) { return null; }
    }

    private async void Download(object? sender, CoreWebView2DownloadStartingEventArgs e)
    {
        e.Handled = true;
        var operation = e.DownloadOperation;
        var ext = ExportPolicy.Extension(operation.MimeType);
        if (!Current || !origin.IsBlob(operation.Uri) || _exports.StartDownload() is not { } ticket)
        {
            e.Cancel = true;
            if (Current) Feedback("error", "请从当前审查清单重新选择 Excel 或 Word 导出。");
            return;
        }
        // A WebResourceResponseReceived callback can be delivered after the
        // renderer starts its blob download. Wait briefly for the same request.
        CoreWebView2Deferral? pending = null;
        try
        {
            pending = e.GetDeferral();
            if (ext is null || ext != await ticket.Format.Task.WaitAsync(TimeSpan.FromSeconds(3), lifetime) || !Current)
                throw new InvalidDataException();
            var name = Path.GetFileName(e.ResultFilePath);
            if (!ExportPolicy.ValidName(name, ext)) name = "审查清单" + ext;
            string folder = Path.Combine(temp, Guid.NewGuid().ToString("N"));
            PrivateFolders.CreatePrivate(folder);
            string path = Path.Combine(folder, Guid.NewGuid().ToString("N") + ext);
            if (File.Exists(path)) throw new IOException();
            e.ResultFilePath = path;
            _download = operation;
            Feedback("ok", "正在准备保存清单…");
            operation.StateChanged += Changed;
            _ = owner.Dispatcher.InvokeAsync(() => Changed(null, EventArgs.Empty));

            void Changed(object? _, object args)
            {
                if (_download != operation || lifetime.IsCancellationRequested ||
                    operation.State == CoreWebView2DownloadState.InProgress) return;
                operation.StateChanged -= Changed;
                _download = null;
                var completed = operation.State == CoreWebView2DownloadState.Completed;
                // Do not open a modal picker from a WebView2 COM event.
                owner.Dispatcher.InvokeAsync(() => FinishAsync(ticket, completed, path, name, ext));
            }
        }
        catch (Exception)
        {
            _exports.Finish(ticket);
            e.Cancel = true;
            Feedback("error", "清单下载失败，请检查可用空间后重新导出。");
        }
        finally { pending?.Complete(); }
    }

    private async Task FinishAsync(ExportGate.Ticket ticket, bool completed, string source, string name, string ext)
    {
        try
        {
            if (!Current) return;
            if (!completed) { Feedback("error", "下载已中断，清单仍可导出。"); return; }
            var dialog = new SaveFileDialog
            {
                Title = "保存审查清单", FileName = name, DefaultExt = ext, AddExtension = true,
                Filter = ext == ".xlsx" ? "Excel 工作簿 (*.xlsx)|*.xlsx" : "Word 文档 (*.docx)|*.docx",
                OverwritePrompt = false, CheckPathExists = true, RestoreDirectory = true,
                DereferenceLinks = false, ValidateNames = true, AddToRecent = false
            };
            while (Current)
            {
                if (dialog.ShowDialog(owner) != true)
                {
                    Feedback("warn", "已取消保存，清单仍可导出。");
                    return;
                }
                string target = dialog.FileName;
                string? problem = null;
                if (!ExportPolicy.ValidName(Path.GetFileName(target), ext))
                    problem = $"请使用有效的 Windows 文件名，并保留 {ext} 扩展名。";
                else
                {
                    try
                    {
                        await Task.Run(() => SafeExport.Publish(source, target, ext, lifetime), lifetime);
                        Feedback("ok", $"已保存「{Path.GetFileName(target)}」。");
                        return;
                    }
                    catch (SafeExport.DuplicateNameException) { problem = "已有同名文件，请为清单另选名称。"; }
                    catch (Exception)
                    {
                        problem = "请检查空间和写入权限，另选本机 NTFS 或 ReFS 文件夹，避开程序目录、审稿目录和目录链接。";
                    }
                }
                if (Current) MessageBox.Show(owner, problem, "暂未保存清单", MessageBoxButton.OK, MessageBoxImage.Information);
            }
        }
        catch (Exception) { Feedback("error", "保存失败，请重新导出清单。"); }
        finally
        {
            _exports.Finish(ticket);
            try { File.Delete(source); Directory.Delete(Path.GetDirectoryName(source)!); }
            catch (Exception) { }
        }
    }

    public void CancelDownload()
    {
        try { _download?.Cancel(); }
        catch (Exception) { }
    }
}
