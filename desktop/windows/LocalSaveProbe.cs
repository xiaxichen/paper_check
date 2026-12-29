using System.IO.Compression;

namespace Papercheck;

/// Runs only through --probe-save, using a fresh, private folder and no user documents.
/// The Python diagnostics separately open and compare the real seven-column OOXML exports.
internal static class LocalSaveProbe
{
    public static int Run()
    {
        var dir = Path.Combine(PrivateFolders.Local, "Papercheck-SaveCheck-" + Guid.NewGuid().ToString("N"));
        if (Directory.Exists(dir) || File.Exists(dir)) return 51;
        var created = new List<string>();
        int outcome;
        try
        {
            PrivateFolders.CreatePrivate(dir);
            using var pins = new DirectoryPins(dir);
            outcome = Check(dir, created);
        }
        catch { outcome = 57; }
        return ProbeCleanup.Complete(outcome, true, () =>
        {
            foreach (string file in created) File.Delete(file);
            if (Directory.Exists(dir)) Directory.Delete(dir, false);
        }, 58);
    }

    private static int Check(string dir, List<string> created)
    {
        foreach (var suffix in new[] { ".docx", ".xlsx" })
        {
            string source = Path.Combine(dir, "input" + suffix);
            string target = Path.Combine(dir, "自检 保存" + suffix);
            string cancelled = Path.Combine(dir, "cancel" + suffix);
            using (var fs = new FileStream(source, FileMode.CreateNew, FileAccess.Write, FileShare.None))
            {
                created.Add(source);
                using var archive = new ZipArchive(fs, ZipArchiveMode.Create);
                using var w = new StreamWriter(archive.CreateEntry("check.txt").Open());
                w.Write("synthetic");
            }
            SafeExport.Publish(source, target, suffix, CancellationToken.None);
            created.Add(target);
            byte[] first = File.ReadAllBytes(target);
            if (first.Length == 0 || !first.SequenceEqual(File.ReadAllBytes(source))) return 52;
            File.WriteAllText(source, "second");
            try { SafeExport.Publish(source, target, suffix, CancellationToken.None); return 53; }
            catch (SafeExport.DuplicateNameException) { }
            if (!first.SequenceEqual(File.ReadAllBytes(target))) return 54;
            try
            {
                SafeExport.Publish(source, cancelled, suffix, new CancellationToken(true));
                created.Add(cancelled);
                return 55;
            }
            catch (OperationCanceledException) { }
            if (File.Exists(cancelled) || Directory.EnumerateFiles(dir, "*.tmp").Any()) return 56;
        }
        return 0;
    }
}
