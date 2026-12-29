using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Text;
using Microsoft.Win32.SafeHandles;

namespace Papercheck;

/// Pin each component without FILE_SHARE_DELETE. A link, directory junction,
/// substituted drive or short-name alias must not redirect a save into storage.
internal sealed class DirectoryPins : IDisposable
{
    private const uint ReadAttributes = 0x80, OpenExisting = 3,
        OpenReparsePoint = 0x00200000, BackupSemantics = 0x02000000;
    private readonly Stack<SafeFileHandle> _pins = new();

    public static void RequireLocal(string path)
    {
        string? root = Path.GetPathRoot(path);
        if (root is not { Length: 3 } || !char.IsAsciiLetter(root[0]) || root[1..] != @":\" ||
            !string.Equals(path, Path.GetFullPath(path), StringComparison.OrdinalIgnoreCase))
            throw new IOException();
        var drive = new DriveInfo(root);
        if (drive.DriveType != DriveType.Fixed || drive.DriveFormat is not ("NTFS" or "ReFS"))
            throw new IOException();
    }

    public DirectoryPins(string path)
    {
        RequireLocal(path);
        try
        {
            var current = path[..3];
            foreach (var part in path[3..].Split('\\', StringSplitOptions.RemoveEmptyEntries))
            {
                if (part.Contains(':') || part.EndsWith('.') || part.EndsWith(' ')) throw new IOException();
                current = Path.Combine(current, part);
                var handle = CreateFile(current, ReadAttributes, FileShare.ReadWrite, 0, OpenExisting,
                    BackupSemantics | OpenReparsePoint, 0);
                _pins.Push(handle);
                Verify(handle, current, true);
            }
        }
        catch { Dispose(); throw; }
    }

    public static void Verify(SafeFileHandle handle, string path, bool directory = false)
    {
        if (handle.IsInvalid || !GetFileInformationByHandle(handle, out var info)
            || info.Attributes.HasFlag(FileAttributes.ReparsePoint)
            || info.Attributes.HasFlag(FileAttributes.Directory) != directory
            || (!directory && info.Links != 1)) throw new IOException();
        var buffer = new StringBuilder(path.Length + 16);
        uint count = GetFinalPathNameByHandle(handle, buffer, (uint)buffer.Capacity, 0);
        if (count == 0 || count >= buffer.Capacity ||
            !buffer.ToString().Equals(@"\\?\" + path, StringComparison.OrdinalIgnoreCase)) throw new IOException();
    }

    public void Dispose()
    {
        while (_pins.TryPop(out var handle)) handle.Dispose();
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct FileInfoNative
    {
        public FileAttributes Attributes;
        public System.Runtime.InteropServices.ComTypes.FILETIME Creation, Access, Write;
        public uint Volume, SizeHigh, SizeLow, Links, IndexHigh, IndexLow;
    }

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern SafeFileHandle CreateFile(string path, uint access, FileShare share, nint security,
        uint disposition, uint flags, nint template);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool GetFileInformationByHandle(SafeFileHandle handle, out FileInfoNative info);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern uint GetFinalPathNameByHandle(SafeFileHandle handle, StringBuilder path, uint size, uint flags);
}

internal sealed class PrivateFolders : IDisposable
{
    public static readonly SecurityIdentifier User = CurrentUser();
    public static string Local => Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
    public static string Home => Path.Combine(Local, "Papercheck");
    public static string Data => Path.Combine(Home, "Data");
    public readonly string Session = Path.Combine(Home, "Sessions", Guid.NewGuid().ToString("N"));
    public string Temp => Path.Combine(Session, "Temp");
    public string Browser => Path.Combine(Session, "Browser");
    public bool BrowserClosed { get; set; } = true;
    private readonly Stack<DirectoryPins> _pins = new();
    private FileStream? _lock;

    private static SecurityIdentifier CurrentUser()
    {
        using var identity = WindowsIdentity.GetCurrent();
        return identity.User ?? throw new UnauthorizedAccessException();
    }

    public static void CreatePrivate(string path)
    {
        var security = new DirectorySecurity();
        security.SetAccessRuleProtection(true, false);
        security.SetOwner(User);
        security.AddAccessRule(new FileSystemAccessRule(User, FileSystemRights.FullControl,
            InheritanceFlags.ContainerInherit | InheritanceFlags.ObjectInherit, PropagationFlags.None, AccessControlType.Allow));
        var directory = new DirectoryInfo(path);
        if (!directory.Exists) directory.Create(security);
        using var pins = new DirectoryPins(path);
        var acl = directory.GetAccessControl(AccessControlSections.Owner | AccessControlSections.Access);
        if (!User.Equals(acl.GetOwner(typeof(SecurityIdentifier)))) throw new UnauthorizedAccessException();
        foreach (FileSystemAccessRule rule in acl.GetAccessRules(true, true, typeof(SecurityIdentifier)))
        {
            var sid = (SecurityIdentifier)rule.IdentityReference;
            if (rule.AccessControlType == AccessControlType.Allow && !sid.Equals(User) &&
                !sid.IsWellKnown(WellKnownSidType.LocalSystemSid) &&
                !sid.IsWellKnown(WellKnownSidType.BuiltinAdministratorsSid)) throw new UnauthorizedAccessException();
        }
    }

    public bool Acquire()
    {
        _pins.Push(new DirectoryPins(Local));
        CreatePrivate(Home);
        _pins.Push(new DirectoryPins(Home));
        string path = Path.Combine(Home, ".desktop.lock");
        try { _lock = new FileStream(path, FileMode.OpenOrCreate, FileAccess.ReadWrite, FileShare.None); }
        catch (IOException ex) when ((ex.HResult & 0xffff) == 32) { return false; }
        DirectoryPins.Verify(_lock.SafeFileHandle, path);
        return true;
    }

    public void Prepare()
    {
        foreach (string path in new[] { Data, Path.Combine(Home, "Sessions"), Session, Temp, Browser })
        {
            CreatePrivate(path);
            _pins.Push(new DirectoryPins(path));
        }
        // Only directories tagged by this host may be reclaimed after a crash.
        using var marker = File.Open(Path.Combine(Session, ".papercheck-session"), FileMode.CreateNew);
        try
        {
            foreach (var prior in Directory.EnumerateDirectories(Path.Combine(Home, "Sessions")))
            {
                if (prior == Session || !Guid.TryParseExact(Path.GetFileName(prior), "N", out _)) continue;
                CleanSession(prior);
            }
        }
        catch (Exception) { }
    }

    private static void CleanSession(string path)
    {
        try
        {
            using (new DirectoryPins(path))
            {
                string marker = Path.Combine(path, ".papercheck-session");
                if (!File.Exists(marker)) return;
                using (var file = File.Open(marker, FileMode.Open, FileAccess.Read, FileShare.None))
                    DirectoryPins.Verify(file.SafeFileHandle, marker);
                // Preserve unrelated files even if their parent resembles a session.
                foreach (string child in new[] { "Browser", "Temp" })
                {
                    string folder = Path.Combine(path, child);
                    if (!Directory.Exists(folder)) continue;
                    using (new DirectoryPins(folder)) { }
                    Directory.Delete(folder, recursive: true);
                }
                File.Delete(marker);
            }
            Directory.Delete(path);
        }
        catch (Exception) { /* A browser process may still be releasing its private profile. */ }
    }

    public void Dispose()
    {
        while (_pins.TryPop(out var pins)) pins.Dispose();
        if (_lock is null) return;
        if (BrowserClosed && Directory.Exists(Session)) CleanSession(Session);
        _lock.Dispose();
        _lock = null;
    }
}

internal static class SafeExport
{
    public static void Publish(string source, string target, string ext, CancellationToken token)
    {
        var name = Path.GetFileName(target);
        if (!ExportPolicy.ValidName(name, ext)) throw new IOException();
        DirectoryPins.RequireLocal(target);
        string folder = Path.GetDirectoryName(target) ?? throw new IOException();
        using var pins = new DirectoryPins(folder);
        if (ExportPolicy.IsInside(folder, PrivateFolders.Home) ||
            ExportPolicy.IsInside(folder, Path.TrimEndingDirectorySeparator(AppContext.BaseDirectory)))
            throw new UnauthorizedAccessException();
        if (File.Exists(target) || Directory.Exists(target)) throw new DuplicateNameException();

        using var input = File.Open(source, FileMode.Open, FileAccess.Read, FileShare.Read);
        DirectoryPins.Verify(input.SafeFileHandle, source);
        if (input.Length == 0) throw new IOException();
        string temp = Path.Combine(folder, $".papercheck-{Guid.NewGuid():N}.tmp");
        var security = new FileSecurity();
        security.SetAccessRuleProtection(true, false);
        security.SetOwner(PrivateFolders.User);
        security.AddAccessRule(new FileSystemAccessRule(PrivateFolders.User, FileSystemRights.FullControl,
            AccessControlType.Allow));
        using var output = new FileInfo(temp).Create(FileMode.CreateNew, FileSystemRights.Write |
            FileSystemRights.ReadAttributes | FileSystemRights.Delete | FileSystemRights.Synchronize,
            FileShare.None, 81920, FileOptions.WriteThrough, security);
        var handle = output.SafeFileHandle;
        try
        {
            DirectoryPins.Verify(handle, temp);
            token.ThrowIfCancellationRequested();
            input.CopyTo(output);
            output.Flush(flushToDisk: true);
            DirectoryPins.Verify(handle, temp);
            token.ThrowIfCancellationRequested();
            // x64 FILE_RENAME_INFO. ReplaceIfExists and RootDirectory stay zero.
            // Rename the open handle, so even a destination created after the picker wins.
            var bytes = Encoding.Unicode.GetBytes(target);
            var rename = new byte[20 + bytes.Length + 2];
            BitConverter.TryWriteBytes(rename.AsSpan(16), bytes.Length);
            bytes.CopyTo(rename, 20);
            if (!SetFileInformationByHandle(handle, 3, rename, (uint)rename.Length))
            {
                int code = Marshal.GetLastWin32Error();
                if (code is 80 or 183 || File.Exists(target)) throw new DuplicateNameException();
                throw new Win32Exception(code);
            }
        }
        catch
        {
            // FileDispositionInfo deletes only this handle's private staging file.
            SetFileInformationByHandle(handle, 4, [1], 1);
            throw;
        }
    }

    internal sealed class DuplicateNameException : IOException;

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool SetFileInformationByHandle(SafeFileHandle handle, int infoClass, byte[] buffer, uint length);
}
