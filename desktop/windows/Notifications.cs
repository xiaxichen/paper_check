using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.ComTypes;
using System.Security.Principal;
using System.Text;
using Microsoft.Win32;
using Windows.Data.Xml.Dom;
using Windows.UI.Notifications;

namespace Papercheck;

/// The Start shortcut supplies a stable, per-app notification identity. Only
/// protocol activations are used. No COM server, arbitrary URL or document path
/// is accepted as an activation argument by the host.
internal sealed class Notifications : INotifications
{
    private const string AppId = "Local.Papercheck.Desktop";
    private static readonly Guid Stub = new("75c5b9b7-768c-481c-8c8e-30e62cc1a6bd");
    private readonly ToastNotifier? _notifier;
    public event Action? Failed;

    public Notifications()
    {
        try
        {
            using var identity = WindowsIdentity.GetCurrent();
            if (new WindowsPrincipal(identity).IsInRole(WindowsBuiltInRole.Administrator)) return;
            using var protocol = Registry.CurrentUser.OpenSubKey(@"Software\Classes\papercheck-review\shell\open\command");
            var expected = $"\"{Environment.ProcessPath}\" --notice \"%1\"";
            if (protocol?.GetValue("") is not string value ||
                !value.Equals(expected, StringComparison.OrdinalIgnoreCase)) return;
            if (SetCurrentProcessExplicitAppUserModelID(AppId) < 0) return;
            StampShortcut();
            _notifier = ToastNotificationManager.CreateToastNotifier(AppId);
        }
        catch (Exception) { /* The workbench inbox is always available. */ }
    }

    public string Permission
    {
        get
        {
            try
            {
                return _notifier?.Setting switch
                {
                    NotificationSetting.Enabled => "granted",
                    NotificationSetting.DisabledForApplication or NotificationSetting.DisabledForUser or
                        NotificationSetting.DisabledByGroupPolicy => "denied",
                    _ => "unavailable"
                };
            }
            catch (Exception) { return "unavailable"; }
        }
    }

    public bool Show(Notice notice)
    {
        if (_notifier is null || notice.Body is not { } text || Permission != "granted") return false;
        try
        {
            var id = notice.EventId;
            var doc = new XmlDocument();
            // Text comes exclusively from the fixed status map. The validated
            // 32-digit notice key fits exactly into the two 16-character fields.
            doc.LoadXml($"<toast activationType=\"protocol\" launch=\"{Notice.ActivationPrefix}{id}\">" +
                $"<visual><binding template=\"ToastGeneric\"><text>文档自查</text><text>{text}</text>" +
                "</binding></visual><audio silent=\"true\"/></toast>");
            var toast = new ToastNotification(doc) { Tag = id[7..23], Group = id[23..] };
            toast.Failed += (_, _) => Failed?.Invoke();
            _notifier.Show(toast);
            return true;
        }
        catch (Exception) { return false; }
    }

    public void Clear(string id)
    {
        if (_notifier is null || !Notice.Valid(id)) return;
        try { ToastNotificationManager.History.Remove(id[7..23], id[23..], AppId); }
        catch (Exception) { }
    }

    // Called by the per-user uninstaller before it removes the Start shortcut
    // and protocol. No COM class is installed by this host.
    public static int ClearHistory()
    {
        try
        {
            ToastNotificationManager.History.Clear(AppId);
            return 0;
        }
        catch (Exception) { return 1; }
    }

    public bool OpenSettings()
    {
        try
        {
            using var process = Process.Start(new ProcessStartInfo("ms-settings:notifications") { UseShellExecute = true });
            return true;
        }
        catch (Exception) { return false; }
    }

    private static void StampShortcut()
    {
        string path = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Programs), "文档自查.lnk");
        if (!File.Exists(path) || File.GetAttributes(path).HasFlag(FileAttributes.ReparsePoint)) throw new IOException();
        var type = Type.GetTypeFromCLSID(new Guid("00021401-0000-0000-C000-000000000046"), true)!;
        object shell = Activator.CreateInstance(type)!;
        try
        {
            var file = (IPersistFile)shell;
            file.Load(path, 2); // STGM_READWRITE
            var target = new StringBuilder(32768);
            ((IShellLink)shell).GetPath(target, target.Capacity, 0, 0);
            if (!target.ToString().Equals(Environment.ProcessPath, StringComparison.OrdinalIgnoreCase))
                throw new IOException();
            var store = (IPropertyStore)shell;
            var key = new PropertyKey { Format = new Guid("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3"), Id = 5 };
            var value = new PropVariant { Type = 31, Pointer = Marshal.StringToCoTaskMemUni(AppId) }; // VT_LPWSTR
            try { store.SetValue(ref key, ref value); }
            finally { Marshal.FreeCoTaskMem(value.Pointer); }
            key.Id = 26;
            value = new PropVariant { Type = 72, Pointer = Marshal.AllocCoTaskMem(16) }; // VT_CLSID
            try
            {
                Marshal.StructureToPtr(Stub, value.Pointer, false);
                store.SetValue(ref key, ref value);
            }
            finally { Marshal.FreeCoTaskMem(value.Pointer); }
            store.Commit();
            file.Save(path, true);
        }
        finally { Marshal.FinalReleaseComObject(shell); }
    }

    [DllImport("shell32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern int SetCurrentProcessExplicitAppUserModelID(string id);

    [StructLayout(LayoutKind.Sequential, Pack = 4)]
    private struct PropertyKey { public Guid Format; public uint Id; }

    [StructLayout(LayoutKind.Explicit, Size = 24)]
    private struct PropVariant
    {
        [FieldOffset(0)] public ushort Type;
        [FieldOffset(8)] public nint Pointer;
    }

    [ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown), Guid("000214F9-0000-0000-C000-000000000046")]
    private interface IShellLink
    {
        void GetPath([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder path, int size, nint findData, uint flags);
    }

    [ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown), Guid("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99")]
    private interface IPropertyStore
    {
        void GetCount(out uint count);
        void GetAt(uint index, out PropertyKey key);
        void GetValue(ref PropertyKey key, out PropVariant value);
        void SetValue(ref PropertyKey key, ref PropVariant value);
        void Commit();
    }
}
