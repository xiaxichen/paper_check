using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using Microsoft.Win32.SafeHandles;

namespace Papercheck;

internal sealed class ReviewService : IDisposable
{
    private readonly Process _process = new();
    private SafeFileHandle? _job;
    private bool _started;
    private volatile bool _stopping;
    public event Action? Exited;
    public ReviewApi? Api { get; private set; }
    public DesktopOrigin? Origin { get; private set; }
    public string Session { get; private set; } = "";
    public bool Alive => _started && !_stopping && !_process.HasExited;

    public async Task StartAsync(PrivateFolders folders, CancellationToken token)
    {
        var python = Path.Combine(AppContext.BaseDirectory, "python");
        var library = Path.Combine(python, "Lib", "site-packages");
        var frontend = Path.Combine(library, "frontend");
        var exe = Path.Combine(python, "python.exe");
        if (!File.Exists(exe) || !File.Exists(Path.Combine(library, "server", "app.py"))
            || !File.Exists(Path.Combine(frontend, "index.html"))) throw new FileNotFoundException();

        var start = new ProcessStartInfo(exe)
        {
            UseShellExecute = false, CreateNoWindow = true, WorkingDirectory = library,
            RedirectStandardInput = true, RedirectStandardError = true, RedirectStandardOutput = true,
            StandardInputEncoding = new UTF8Encoding(false), StandardErrorEncoding = Encoding.UTF8
        };
        foreach (string arg in new[] { "-IB", "-X", "utf8", "-m", "server.app", "--private-desktop",
            "--host", "127.0.0.1", "--port", "0", "--root", PrivateFolders.Data, "--frontend", frontend })
            start.ArgumentList.Add(arg);

        var env = start.Environment;
        env.Clear();
        var windows = Environment.GetFolderPath(Environment.SpecialFolder.Windows);
        env["SystemRoot"] = env["WINDIR"] = windows;
        env["PATH"] = string.Join(';', Environment.SystemDirectory, windows, python);
        env["USERPROFILE"] = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
        env["LOCALAPPDATA"] = PrivateFolders.Local;
        env["APPDATA"] = Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData);
        env["TEMP"] = env["TMP"] = folders.Temp;
        env["ORT_DISABLE_TELEMETRY"] = "1";
        // Do not forward desktop credentials, helper overrides, PYTHONPATH or proxies.
        env["PAPERCHECK_OCR_HELPER"] = "";

        var ready = new TaskCompletionSource<DesktopOrigin>(TaskCreationOptions.RunContinuationsAsynchronously);
        _process.StartInfo = start;
        _process.ErrorDataReceived += (_, e) =>
        {
            // Keep the pipe drained. Do not persist process output or user paths.
            if (e.Data is null) ready.TrySetException(new EndOfStreamException());
            else if (!ready.Task.IsCompleted && DesktopOrigin.Parse(e.Data) is { } origin)
                ready.TrySetResult(origin);
        };
        _process.EnableRaisingEvents = true;
        _process.Exited += (_, _) =>
        {
            ready.TrySetException(new EndOfStreamException());
            if (!_stopping) Exited?.Invoke();
        };

        _job = CreateJobObject(0, null);
        var limits = new JobLimits { LimitFlags = 0x2000 }; // JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if (_job.IsInvalid || !SetInformationJobObject(_job, 9, ref limits, Marshal.SizeOf<JobLimits>()))
            throw new IOException();
        _started = _process.Start();
        if (!_started || !AssignProcessToJobObject(_job, _process.SafeHandle)) throw new IOException();
        _process.BeginErrorReadLine();
        _ = _process.StandardOutput.BaseStream.CopyToAsync(Stream.Null);
        Session = Convert.ToHexStringLower(RandomNumberGenerator.GetBytes(32));
        // The child waits on stdin before opening storage. It belongs to our job
        // before we release that gate. EOF follows exactly one lowercase token.
        await _process.StandardInput.WriteAsync((Session + "\n").AsMemory(), token);
        _process.StandardInput.Close();
        Origin = await ready.Task.WaitAsync(TimeSpan.FromSeconds(30), token);
        if (!Alive) throw new EndOfStreamException();
        Api = new ReviewApi(Origin, Session, () => Alive);
    }

    public async Task<bool> ShutDownAsync(CancellationToken token)
    {
        if (!Alive || Api is null) return true;
        if (!await Api.ShutdownAsync(token)) return false;
        _stopping = true;
        try { await _process.WaitForExitAsync(token).WaitAsync(TimeSpan.FromSeconds(5), token); }
        catch (TimeoutException) { /* Dispose will close the private job. */ }
        return true;
    }

    public void Dispose()
    {
        _stopping = true;
        Api?.Dispose();
        Session = "";
        Origin = null;
        _job?.Dispose();
        if (_started)
        {
            try
            {
                if (!_process.HasExited) _process.Kill(entireProcessTree: true);
                _process.WaitForExit(2000);
            }
            catch (Exception) { }
        }
        _process.Dispose();
    }

    // JOBOBJECT_EXTENDED_LIMIT_INFORMATION, Windows x64 only.
    [StructLayout(LayoutKind.Explicit, Size = 144)]
    private struct JobLimits { [FieldOffset(16)] public uint LimitFlags; }

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern SafeFileHandle CreateJobObject(nint security, string? name);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool SetInformationJobObject(SafeFileHandle job, int info, ref JobLimits limits, int length);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool AssignProcessToJobObject(SafeFileHandle job, SafeProcessHandle process);
}
