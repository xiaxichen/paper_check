using System.Text.Json;
using System.Windows;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.Wpf;

namespace Papercheck;

internal sealed class Browser : IDisposable
{
    public WebView2 View { get; } = new();
    public CoreWebView2 Core => View.CoreWebView2;
    public CoreWebView2Environment Environment { get; private set; } = null!;
    private readonly TaskCompletionSource _exited = new(TaskCreationOptions.RunContinuationsAsynchronously);
    private bool _disposed;

    public async Task InitializeAsync(string folder, string root)
    {
        // Process-only overrides must not silently select a shared profile, a
        // custom browser executable or remote debugging arguments.
        foreach (string key in System.Environment.GetEnvironmentVariables().Keys)
            if (key.StartsWith("WEBVIEW2_", StringComparison.OrdinalIgnoreCase))
                System.Environment.SetEnvironmentVariable(key, null, EnvironmentVariableTarget.Process);

        var options = new CoreWebView2EnvironmentOptions
        {
            ExclusiveUserDataFolderAccess = true, IsCustomCrashReportingEnabled = true,
            AllowSingleSignOnUsingOSPrimaryAccount = false, AreBrowserExtensionsEnabled = false,
            ReleaseChannels = CoreWebView2ReleaseChannels.Stable,
            AdditionalBrowserArguments = "--no-proxy-server --disable-background-networking --disable-sync"
        };
        Environment = await CoreWebView2Environment.CreateAsync(null, folder, options);
        if (_disposed || !Path.TrimEndingDirectorySeparator(Environment.UserDataFolder)
                .Equals(folder, StringComparison.OrdinalIgnoreCase)) throw new InvalidOperationException();
        Environment.BrowserProcessExited += (_, _) => _exited.TrySetResult();
        var controller = Environment.CreateCoreWebView2ControllerOptions();
        controller.IsInPrivateModeEnabled = true;
        await View.EnsureCoreWebView2Async(Environment, controller);
        if (_disposed || !Core.Profile.IsInPrivateModeEnabled) throw new InvalidOperationException();

        Core.Profile.IsGeneralAutofillEnabled = false;
        Core.Profile.IsPasswordAutosaveEnabled = false;
        var settings = Core.Settings;
        settings.AreDevToolsEnabled = false;
        settings.AreHostObjectsAllowed = false;
        settings.AreDefaultContextMenusEnabled = false;
        settings.AreDefaultScriptDialogsEnabled = false;
        settings.AreBrowserAcceleratorKeysEnabled = false;
        settings.IsBuiltInErrorPageEnabled = false;
        settings.IsStatusBarEnabled = false;
        settings.IsSwipeNavigationEnabled = false;
        settings.IsWebMessageEnabled = true;
        settings.IsZoomControlEnabled = true;
        settings.IsPinchZoomEnabled = true;
        Core.NewWindowRequested += (_, e) => e.Handled = true;
        Core.LaunchingExternalUriScheme += (_, e) => e.Cancel = true;
        Core.FrameNavigationStarting += (_, e) => e.Cancel = true;
        Core.BasicAuthenticationRequested += (_, e) => e.Cancel = true;
        Core.ClientCertificateRequested += (_, e) => e.Cancel = true;
        Core.ServerCertificateErrorDetected += (_, e) => e.Action = CoreWebView2ServerCertificateErrorAction.Cancel;
        Core.PermissionRequested += (_, e) =>
        {
            e.State = CoreWebView2PermissionState.Deny;
            e.SavesInProfile = false;
            e.Handled = true;
        };
        Core.SaveAsUIShowing += (_, e) => { e.Cancel = true; e.SuppressDefaultDialog = true; };
        Core.AddWebResourceRequestedFilter("*", CoreWebView2WebResourceContext.All,
            CoreWebView2WebResourceRequestSourceKinds.All);
        await Core.AddScriptToExecuteOnDocumentCreatedAsync(Bridge.Replace("__ROOT__", JsonSerializer.Serialize(root)));
    }

    public void Reject(CoreWebView2WebResourceRequestedEventArgs e) =>
        e.Response = Environment.CreateWebResourceResponse(null, 403, "Forbidden", "Cache-Control: no-store");

    // WebView2 exposes its own native Windows file dialog for input[type=file].
    // Only the picker becomes single-select. HTML drag/drop keeps the app's
    // existing all-or-nothing validation. No path passes over the message bridge.
    private const string Bridge = """
        (() => {
          if (window !== window.top || location.href !== __ROOT__) return;
          const host = window.chrome.webview;
          Object.defineProperty(window, 'PapercheckDesktop', {value:Object.freeze({platform:'windows'})});
          const progress = Object.freeze({postMessage(data) {
            if (data?.action === 'settings' && !navigator.userActivation.isActive) return;
            host.postMessage(data);
          }});
          Object.defineProperty(window, 'webkit', {value:Object.freeze({
            messageHandlers:Object.freeze({papercheckProgress:progress})
          })});
          document.addEventListener('DOMContentLoaded', () => {
            const file = document.getElementById('file-input');
            if (file?.type === 'file') file.multiple = false;
          }, {once:true});
          let queue = Promise.resolve();
          host.addEventListener('message', ({data}) => {
            if (location.href !== __ROOT__) return;
            const activity = window.PapercheckActivity;
            switch (data.action) {
              case 'native': activity?.native({permission:data.permission, front:data.front}); break;
              case 'refresh': activity?.refresh(); break;
              case 'open':
                queue = queue.then(() => activity?.open(data.eventId, data.preserve)).catch(() => {});
                break;
              case 'message': window.showMessage?.(data.level, data.text); break;
            }
          });
        })();
        """;

    public async Task<bool> CloseAsync()
    {
        Dispose();
        return Environment is null || await Task.WhenAny(_exited.Task, Task.Delay(3000)) == _exited.Task;
    }

    public void Dispose()
    {
        if (_disposed) return;
        _disposed = true;
        View.Dispose();
    }
}

/// An isolated, offline production-bridge round trip for the installer checker.
/// No review service, stored projects, notifications or instance lock are opened.
internal static class BrowserProbe
{
    public static int Run()
    {
        string folder = Path.Combine(Path.GetTempPath(), "Papercheck-probe-" + Guid.NewGuid().ToString("N"));
        PrivateFolders.CreatePrivate(folder);
        int result = 45;
        bool closed = false;
        try
        {
            var app = new Application { ShutdownMode = ShutdownMode.OnExplicitShutdown };
            using var browser = new Browser();
            var host = new Window
            {
                ShowActivated = false, ShowInTaskbar = false, WindowStyle = WindowStyle.None,
                ResizeMode = ResizeMode.NoResize, Width = 1, Height = 1, Left = -32000, Top = -32000,
                Content = browser.View, Opacity = 0
            };
            host.Loaded += async (_, _) =>
            {
                int code;
                try { code = await CheckAsync(browser, folder).WaitAsync(TimeSpan.FromSeconds(25)); }
                catch (TimeoutException) { code = 44; }
                catch (WebView2RuntimeNotFoundException) { code = 41; }
                catch (Exception) { code = 42; }
                try { closed = await browser.CloseAsync(); }
                catch (Exception) { closed = false; }
                app.Shutdown(code);
            };
            result = app.Run(host);
        }
        finally
        {
            result = ProbeCleanup.Complete(result, closed, () => Directory.Delete(folder, recursive: true), 45);
        }
        return result;
    }

    private static async Task<int> CheckAsync(Browser browser, string folder)
    {
        const string root = "about:blank";
        await browser.InitializeAsync(folder, root);
        try
        {
            var core = browser.Core;
            var reply = new TaskCompletionSource<int>(TaskCreationOptions.RunContinuationsAsynchronously);
            var sent = false;
            core.NavigationStarting += (_, e) => e.Cancel = e.Uri != root;
            core.NavigationCompleted += (_, e) => { if (!e.IsSuccess) reply.TrySetResult(43); };
            core.WebResourceRequested += (_, e) => browser.Reject(e);
            core.DownloadStarting += (_, e) => e.Cancel = true;
            core.WebMessageReceived += (_, e) =>
            {
                if (e.Source != root || core.Source != root) { reply.TrySetResult(43); return; }
                var message = BridgeMessage.Parse(e.WebMessageAsJson);
                if (!sent && message?.Action == "ready")
                {
                    sent = true;
                    core.PostWebMessageAsJson("""{"action":"native","permission":"granted","front":true}""");
                }
                else reply.TrySetResult(sent && message?.Action == "started" ? 0 : 43);
            };
            core.NavigateToString("""
                <!doctype html><meta charset="utf-8"><script>
                const send = action => window.webkit.messageHandlers.papercheckProgress.postMessage({action});
                window.PapercheckActivity = {native: data => send(
                  data.front && data.permission === 'granted' && window.PapercheckDesktop.platform === 'windows'
                    ? 'started' : 'error')};
                send('ready');
                </script>
                """);
            return await reply.Task.WaitAsync(TimeSpan.FromSeconds(8));
        }
        catch (Exception) { return 43; }
    }
}
