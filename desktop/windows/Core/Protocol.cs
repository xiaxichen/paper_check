using System.Globalization;
using System.Text.Json;

namespace Papercheck;

/// The only authority for the origin is the new child's private stderr pipe.
internal sealed class DesktopOrigin
{
    private const string Prefix = "papercheck server listening on http://127.0.0.1:";
    public string Root { get; }
    private DesktopOrigin(ushort port) => Root = $"http://127.0.0.1:{port}/";

    public static DesktopOrigin? Parse(string line)
    {
        if (!line.StartsWith(Prefix, StringComparison.Ordinal) ||
            !line.EndsWith(" (root=private)", StringComparison.Ordinal)) return null;
        var digits = line.AsSpan(Prefix.Length, line.IndexOf(' ', Prefix.Length) - Prefix.Length);
        return digits.Length is >= 1 and <= 5 && digits[0] != '0' &&
               ushort.TryParse(digits, NumberStyles.None, CultureInfo.InvariantCulture, out ushort port) && port > 0
            ? new DesktopOrigin(port) : null;
    }

    public bool IsRoot(string? url) => url == Root;

    public bool IsResource(string url, string method)
    {
        if (method is not ("GET" or "POST") || !url.StartsWith(Root, StringComparison.Ordinal)
            || url.Contains('\\') || url.Any(char.IsControl)) return false;
        if (!Uri.TryCreate(url, UriKind.Absolute, out var uri)) return false;
        var path = uri.AbsolutePath;
        if (path.StartsWith("/api/desktop/", StringComparison.OrdinalIgnoreCase)) return false;
        // Server API route names and generated identifiers are ASCII. Queries may be URL-encoded.
        if (path.Contains('%') || path.Contains(';') ||
            path.TrimEnd('/').EndsWith("/export", StringComparison.OrdinalIgnoreCase)) return false;
        if (method == "GET") return true;
        // Allow the byte-based workbench commands only. The legacy POST /api/reviews
        // and /export accept operating-system paths and are never desktop commands.
        return path is "/api/projects" or "/api/model/session" or "/api/model/catalog" or
            "/api/review-terms" or "/api/materials/preview" or "/api/materials/release" or
            "/api/reviews/materials" or
            "/api/model/test" or "/api/model/forget" or "/api/model/release" or
            "/api/reviews/upload" or "/api/reviews/retry" or "/api/reviews/recheck" or
            "/api/reviews/start" or "/api/reviews/resume" or "/api/reviews/interrupt" or
            "/api/reviews/activity/read" or "/api/reviews/activity/claim" or
            "/api/reviews/activity/preferences" || IsExport(url, method);
    }

    public bool IsBlob(string url)
    {
        var prefix = "blob:" + Root;
        return url.Length == prefix.Length + 36 && url.StartsWith(prefix, StringComparison.Ordinal)
            && Guid.TryParseExact(url.AsSpan(prefix.Length), "D", out _);
    }

    public bool IsExport(string url, string method)
    {
        var prefix = Root + "api/reviews/";
        const string suffix = "/download";
        if (method != "POST" || !url.StartsWith(prefix, StringComparison.Ordinal)
            || !url.EndsWith(suffix, StringComparison.Ordinal) || url.Length <= prefix.Length + suffix.Length)
            return false;
        string id = url[prefix.Length..^suffix.Length];
        return id.Length <= 64 && char.IsAsciiLetterOrDigit(id[0]) && !id.EndsWith('.')
            && id.All(c => char.IsAsciiLetterOrDigit(c) || c is '-' or '_' or '.');
    }
}

internal sealed record BridgeMessage(string Action, string? EventId)
{
    public static BridgeMessage? Parse(string json)
    {
        if (json.Length is < 2 or > 256) return null;
        try
        {
            using var doc = JsonDocument.Parse(json, new JsonDocumentOptions { MaxDepth = 2 });
            if (doc.RootElement.ValueKind != JsonValueKind.Object) return null;
            string? action = null, eventId = null;
            foreach (var field in doc.RootElement.EnumerateObject())
            {
                if (field.Value.ValueKind != JsonValueKind.String) return null;
                if (field.Name == "action" && action is null) action = field.Value.GetString();
                else if (field.Name == "eventId" && eventId is null) eventId = field.Value.GetString();
                else return null;
            }
            return action switch
            {
                "ready" or "started" or "preferences" or "requestPermission" or "settings" when eventId is null
                    => new(action, null),
                "read" when Notice.Valid(eventId) => new(action, eventId),
                _ => null
            };
        }
        catch (JsonException) { return null; }
    }
}

internal sealed record Notice(string EventId, string Status, string? ResultId, bool Claimed)
{
    public const string ActivationPrefix = "papercheck-review://open/";
    public static bool Valid(string? id) =>
        id is { Length: 39 } && id.StartsWith("notice-", StringComparison.Ordinal)
        && id.AsSpan(7).IndexOfAnyExcept("0123456789abcdef") < 0;

    public static string? Activation(string[] args)
    {
        if (args is not ["--notice", var uri] || !uri.StartsWith(ActivationPrefix, StringComparison.Ordinal))
            return null;
        var id = uri[ActivationPrefix.Length..];
        return Valid(id) ? id : null;
    }

    public string? Body => !Valid(EventId) ? null : Status switch
    {
        "completed" when !string.IsNullOrWhiteSpace(ResultId) => "审查完成，清单可查看。",
        "partial" when !string.IsNullOrWhiteSpace(ResultId) => "清单可查看，部分内容待核实。",
        "failed" => "本轮审查未生成清单，请打开应用查看。",
        "interrupted" => "审查意外中断，请打开应用查看。",
        _ => null
    };
}

internal static class ExportPolicy
{
    public static string? Extension(string? type) => type?.Split(';')[0].Trim().ToLowerInvariant() switch
    {
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" => ".xlsx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document" => ".docx",
        _ => null
    };

    public static bool ValidName(string name, string ext)
    {
        if (ext is not (".xlsx" or ".docx") || name.Length <= ext.Length || name.Length > 255
            || !name.EndsWith(ext, StringComparison.OrdinalIgnoreCase)
            || name != name.Trim() || name[0] == '.' || name.Any(char.IsControl)
            || name.Any(c => CharUnicodeInfo.GetUnicodeCategory(c) == UnicodeCategory.Format)
            || name.AsSpan().IndexOfAny("<>:\"/\\|?*") >= 0) return false;
        var device = name.Split('.')[0].TrimEnd().ToUpperInvariant();
        if (device is "CON" or "PRN" or "AUX" or "NUL" or "CONIN$" or "CONOUT$" or "CLOCK$") return false;
        return device.Length != 4 || !(device.StartsWith("COM", StringComparison.Ordinal)
            || device.StartsWith("LPT", StringComparison.Ordinal)) || !"0123456789¹²³".Contains(device[3]);
    }

    public static bool IsInside(string path, string root) =>
        path.Equals(root, StringComparison.OrdinalIgnoreCase)
        || path.StartsWith(root.TrimEnd('\\') + "\\", StringComparison.OrdinalIgnoreCase);
}
