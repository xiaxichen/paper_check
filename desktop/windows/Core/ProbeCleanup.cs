namespace Papercheck;

internal static class ProbeCleanup
{
    // Preserve an earlier diagnostic. A successful check also requires its
    // private process to stop and its temporary files to be removed.
    public static int Complete(int code, bool closed, Action remove, int cleanupFailure)
    {
        try { remove(); }
        catch (Exception) { closed = false; }
        return code == 0 && !closed ? cleanupFailure : code;
    }
}
