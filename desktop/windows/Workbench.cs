using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Media;
using System.Windows.Threading;
using Microsoft.Web.WebView2.Core;
using Microsoft.Win32;

namespace Papercheck;

internal sealed class Workbench : Window, IDisposable
{
    private readonly PrivateFolders _folders;
    private readonly Notifications _notifications;
    private readonly ReviewService _service = new();
    private readonly Browser _browser = new();
    private readonly CancellationTokenSource _lifetime = new();
    private readonly DispatcherTimer _timer = new() { Interval = TimeSpan.FromSeconds(3) };
    private readonly TaskCompletionSource _ready = new(TaskCreationOptions.RunContinuationsAsynchronously);
    private readonly Queue<string> _pending = new();
    private readonly Dictionary<string, long> _recent = new();
    private ReviewMonitor? _monitor;
    private ReviewPage? _page;
    private ReviewExit? _exit;
    private bool _checking, _shuttingDown, _ending, _confirmed, _disposed;

    public Workbench(PrivateFolders folders, Notifications notifications, string? initial)
    {
        _folders = folders;
        _notifications = notifications;
        if (initial is not null) _pending.Enqueue(initial);
        Title = "文档自查";
        var screen = SystemParameters.WorkArea;
        MinWidth = Math.Min(740, screen.Width);
        MinHeight = Math.Min(500, screen.Height);
        Width = Math.Clamp(Math.Floor(screen.Width * 0.92), MinWidth, Math.Min(1400, screen.Width));
        Height = Math.Clamp(Math.Floor(screen.Height * 0.93), MinHeight, Math.Min(930, screen.Height));
        WindowStartupLocation = WindowStartupLocation.CenterScreen;
        Background = Brushes.White;
        Content = new TextBlock
        {
            Text = "正在启动本机审稿服务…", FontSize = 16, Foreground = Brushes.SlateGray,
            HorizontalAlignment = HorizontalAlignment.Center, VerticalAlignment = VerticalAlignment.Center
        };
        Activated += (_, _) => _monitor?.Changed();
        Deactivated += (_, _) => _monitor?.Changed();
        StateChanged += (_, _) => _monitor?.Changed();
        _timer.Tick += (_, _) => { if (!InFront() && _monitor is not null) _ = _monitor.PollAsync(); };
        _notifications.Failed += DeliveryFailed;
        _service.Exited += ServiceExited;
        SystemEvents.PowerModeChanged += PowerChanged;
        PreviewKeyDown += KeyPressed;
        Loaded += Start;
    }

    private async void Start(object sender, RoutedEventArgs e)
    {
        Loaded -= Start;
        try
        {
            var token = _lifetime.Token;
            await _service.StartAsync(_folders, token);
            token.ThrowIfCancellationRequested();
            var origin = _service.Origin!;
            var api = _service.Api!;
            _page = new ReviewPage(this, _browser, origin, () => _service.Alive, _folders.Temp, token);
            _monitor = new ReviewMonitor(api, _notifications, InFront, _page.Report, token);
            _exit = new ReviewExit(api, _page);
            _page.Message += Handle;
            _page.Failed += () => Fail("工作台页面加载失败或已关闭，请重新打开文档自查，在审查历史中查看进度。");
            Content = _browser.View;
            _folders.BrowserClosed = false;
            await _page.LoadAsync(_folders.Browser, _service.Session).WaitAsync(TimeSpan.FromSeconds(30), token);
            await _ready.Task.WaitAsync(TimeSpan.FromSeconds(30), token);
            _timer.Start();
            _browser.View.Focus();
        }
        catch (Exception error)
        {
            if (_ending) return;
            Fail(error switch
            {
                WebView2RuntimeNotFoundException => "缺少 Microsoft Edge WebView2 运行时，请重新运行安装程序。",
                FileNotFoundException => "应用文件缺失，请从已核验的安装包重新安装。",
                TimeoutException => "启动超时，请检查可用空间、个人目录权限和 WebView2 运行时后重试。",
                _ => "启动失败，请检查个人目录写入权限、安装文件及 WebView2 运行时。"
            });
        }
    }

    private void Handle(BridgeMessage message)
    {
        if (_ending) return;
        _monitor?.Handle(message);
        if (message.Action != "ready") return;
        _ready.TrySetResult();
        DeliverPending();
    }

    public void Reveal(string? id = null)
    {
        if (_ending) return;
        if (WindowState == WindowState.Minimized) WindowState = WindowState.Normal;
        Activate();
        if (!Notice.Valid(id) || _pending.Contains(id!) || _pending.Count >= 32) return;
        _pending.Enqueue(id!);
        DeliverPending();
    }

    private void DeliverPending()
    {
        if (_page?.Initialized != true || _ending) return;
        long now = Environment.TickCount64;
        foreach (var id in _recent.Where(item => now - item.Value > 3000).Select(item => item.Key).ToArray())
            _recent.Remove(id);
        while (_pending.TryDequeue(out var id))
            if (_recent.TryAdd(id, now)) _page.Open(id, preserve: _checking);
    }

    private bool InFront()
    {
        if (_ending || !IsVisible || WindowState == WindowState.Minimized) return false;
        GetWindowThreadProcessId(GetForegroundWindow(), out uint pid);
        return IsActive || pid == Environment.ProcessId;
    }

    private void DeliveryFailed() => Dispatcher.InvokeAsync(() => _monitor?.DeliveryFailed());
    private void PowerChanged(object sender, PowerModeChangedEventArgs e)
    {
        if (e.Mode == PowerModes.Resume) Dispatcher.InvokeAsync(() =>
        {
            if (_ending) return;
            _monitor?.Changed();
            if (InFront()) _page?.Refresh();
        });
    }

    private void ServiceExited() => Dispatcher.InvokeAsync(() =>
    {
        if (!_ending && !_shuttingDown)
            Fail("本机审稿服务已停止。请重新打开文档自查，在审查历史中查看已保存的进度。");
    });

    private void Fail(string message) => Dispatcher.InvokeAsync(() => EndAsync(message));

    private void KeyPressed(object sender, KeyEventArgs e)
    {
        if (_ending || _checking || !Keyboard.Modifiers.HasFlag(ModifierKeys.Control) ||
            Keyboard.Modifiers.HasFlag(ModifierKeys.Alt)) return;
        double zoom = _browser.View.ZoomFactor;
        switch (e.Key)
        {
            case Key.W: Dispatcher.InvokeAsync(Close); break;
            case Key.Q: Dispatcher.InvokeAsync(() => RequestExitAsync(explicitQuit: true)); break;
            case Key.M: WindowState = WindowState.Minimized; break;
            case Key.OemPlus or Key.Add: _browser.View.ZoomFactor = Math.Min(3, zoom + 0.1); break;
            case Key.OemMinus or Key.Subtract: _browser.View.ZoomFactor = Math.Max(0.5, zoom - 0.1); break;
            case Key.D0 or Key.NumPad0: _browser.View.ZoomFactor = 1; break;
            default: return;
        }
        e.Handled = true;
    }

    protected override void OnClosing(CancelEventArgs e)
    {
        base.OnClosing(e);
        if (_confirmed) return;
        e.Cancel = true;
        if (!_checking && !_ending) Dispatcher.InvokeAsync(() => RequestExitAsync(explicitQuit: false));
    }

    private async Task RequestExitAsync(bool explicitQuit)
    {
        if (_checking || _ending) return;
        _checking = true;
        var token = _lifetime.Token;
        try
        {
            if (_exit is null) { await EndAsync(); return; }
            _browser.View.IsEnabled = false;
            var state = await _exit.StateAsync(token);
            token.ThrowIfCancellationRequested();
            if (state.Kind != ExitKind.Idle)
            {
                Reveal();
                var choice = ExitPrompt.Choose(this, state, explicitQuit);
                if (choice == ExitPrompt.Choice.Minimize) WindowState = WindowState.Minimized;
                if (choice == ExitPrompt.Choice.Quit)
                {
                    if (MessageBox.Show(this, "直接退出会停止本机服务，审查或导出可能中断。确定退出吗？",
                        "直接退出文档自查", MessageBoxButton.YesNo, MessageBoxImage.Warning,
                        MessageBoxResult.No) == MessageBoxResult.Yes) await EndAsync();
                    return;
                }
                if (choice != ExitPrompt.Choice.Pause || state.Current is null) return;
                if (!ExitPrompt.WaitForSave(this, _exit, state.Current, token)) return;
                state = await _exit.StateAsync(token);
                if (state.Kind != ExitKind.Idle) throw new InvalidOperationException();
            }
            token.ThrowIfCancellationRequested();
            if (_page?.Saving == true) throw new InvalidOperationException();
            _shuttingDown = true;
            if (!await _service.ShutDownAsync(token)) throw new InvalidOperationException();
            await EndAsync();
        }
        catch (Exception)
        {
            _shuttingDown = false;
            if (_ending) return;
            if (!_service.Alive) { await EndAsync(); return; }
            _page?.Refresh();
            MessageBox.Show(this, "任务状态已变化或保存尚未确认。请查看进度，等待清单或暂停保存完成后再退出。",
                "已保留窗口", MessageBoxButton.OK, MessageBoxImage.Information);
        }
        finally
        {
            if (!_ending) _browser.View.IsEnabled = true;
            _checking = false;
        }
    }

    private async Task EndAsync(string? failure = null)
    {
        if (_ending) return;
        _ending = true;
        _timer.Stop();
        _monitor = null;
        _lifetime.Cancel();
        _page?.CancelDownload();
        try { _folders.BrowserClosed = await _browser.CloseAsync(); }
        catch (Exception) { }
        _service.Dispose();
        if (failure is not null)
        {
            Content = null;
            MessageBox.Show(this, failure, "文档自查暂时无法使用", MessageBoxButton.OK, MessageBoxImage.Warning);
        }
        _confirmed = true;
        Close();
    }

    public void Dispose()
    {
        if (_disposed) return;
        _disposed = true;
        SystemEvents.PowerModeChanged -= PowerChanged;
        _notifications.Failed -= DeliveryFailed;
        _service.Exited -= ServiceExited;
        _timer.Stop();
        _lifetime.Cancel();
        _browser.Dispose();
        if (!_confirmed) _service.Dispose();
        _lifetime.Dispose();
    }

    [DllImport("user32.dll")]
    private static extern nint GetForegroundWindow();
    [DllImport("user32.dll")]
    private static extern uint GetWindowThreadProcessId(nint window, out uint process);
}
