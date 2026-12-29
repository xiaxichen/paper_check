using System.Diagnostics;
using System.IO.Pipes;
using System.Runtime.InteropServices;
using System.Text;
using System.Windows;
using Microsoft.Win32.SafeHandles;

namespace Papercheck;

internal static class Program
{
    [STAThread]
    public static int Main(string[] args)
    {
        try
        {
            if (args is ["--self-test"])
            {
                using var check = Process.Start(new ProcessStartInfo(Path.Combine(AppContext.BaseDirectory, "PapercheckCheck.exe"))
                {
                    WorkingDirectory = AppContext.BaseDirectory, UseShellExecute = false
                });
                if (check is null) return 45;
                check.WaitForExit();
                return check.ExitCode;
            }
            if (args is ["--unregister"]) return Notifications.ClearHistory();
            if (args is ["--probe-webview"]) return BrowserProbe.Run();
            if (args is ["--probe-save"]) return LocalSaveProbe.Run();
            string? id = Notice.Activation(args);
            if (args.Length != 0 && id is null) return 2;

            using var folders = new PrivateFolders();
            bool first;
            // Serialize the gap between setup's busy check and the creation of the
            // durable per-user lock. Self-check and the unregistration helper are separate.
            using (var gate = new Mutex(false, @"Local\Papercheck.InstallGate.v1", out bool created))
            {
                if (!created)
                {
                    MessageBox.Show("文档自查正在启动或安装中。请等待当前操作完成后再打开。", "文档自查");
                    return 12;
                }
                first = folders.Acquire();
                GC.KeepAlive(gate);
            }
            if (!first)
            {
                if (Activations.ForwardAsync(id).GetAwaiter().GetResult()) return 0;
                MessageBox.Show("文档自查已在当前账户运行，请回到原窗口或等待它退出。", "文档自查");
                return 3;
            }
            folders.Prepare();
            using var lifetime = new CancellationTokenSource();
            var app = new Application { ShutdownMode = ShutdownMode.OnMainWindowClose };
            var notifications = new Notifications();
            var window = new Workbench(folders, notifications, id);
            _ = Activations.ListenAsync(ticket => window.Dispatcher.InvokeAsync(() => window.Reveal(ticket)),
                lifetime.Token);
            try { return app.Run(window); }
            finally { lifetime.Cancel(); window.Dispose(); }
        }
        catch (Exception)
        {
            if (args.Length == 0 || Notice.Activation(args) is not null)
                MessageBox.Show("启动失败。请检查个人文件夹权限、可用空间及安装文件，再重新打开。", "文档自查");
            return 45;
        }
    }
}

/// An exclusive file lock protects the data across installations and sessions.
/// The user-only pipe transports one fixed-size, strictly validated activation.
internal static class Activations
{
    private static string Name => "Papercheck.Desktop." + PrivateFolders.User.Value;
    private const PipeOptions Options = PipeOptions.Asynchronous | PipeOptions.CurrentUserOnly;

    public static async Task<bool> ForwardAsync(string? id)
    {
        try
        {
            using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(5));
            using var pipe = new NamedPipeClientStream(".", Name, PipeDirection.InOut, Options);
            await pipe.ConnectAsync(timeout.Token);
            if (GetNamedPipeServerProcessId(pipe.SafePipeHandle, out uint pid)) AllowSetForegroundWindow(pid);
            await pipe.WriteAsync(id is null ? new byte[39] : Encoding.ASCII.GetBytes(id), timeout.Token);
            byte[] reply = new byte[1];
            await pipe.ReadExactlyAsync(reply, timeout.Token);
            return reply[0] == 1;
        }
        catch (Exception) { return false; }
    }

    public static async Task ListenAsync(Action<string?> reveal, CancellationToken token)
    {
        while (!token.IsCancellationRequested)
        {
            try
            {
                using var pipe = new NamedPipeServerStream(Name, PipeDirection.InOut, 1, PipeTransmissionMode.Byte, Options);
                await pipe.WaitForConnectionAsync(token).ConfigureAwait(false);
                using var timeout = CancellationTokenSource.CreateLinkedTokenSource(token);
                timeout.CancelAfter(TimeSpan.FromSeconds(2));
                byte[] bytes = new byte[39];
                await pipe.ReadExactlyAsync(bytes, timeout.Token).ConfigureAwait(false);
                var id = bytes.All(b => b == 0) ? null : Encoding.ASCII.GetString(bytes);
                if (id is not null && !Notice.Valid(id)) continue;
                reveal(id);
                await pipe.WriteAsync(new byte[] { 1 }, timeout.Token).ConfigureAwait(false);
            }
            catch (Exception) when (!token.IsCancellationRequested)
            {
                await Task.Delay(100).ConfigureAwait(false);
            }
            catch (Exception) { return; }
        }
    }

    [DllImport("kernel32.dll")]
    private static extern bool GetNamedPipeServerProcessId(SafePipeHandle pipe, out uint pid);
    [DllImport("user32.dll")]
    private static extern bool AllowSetForegroundWindow(uint pid);
}
