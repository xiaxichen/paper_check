"""A private, bounded RapidOCR subprocess for one draft at a time."""

from __future__ import annotations

import os
from pathlib import Path, PureWindowsPath
import subprocess
import sys
import threading

from .ocr_rapid import MAX_PNG, MAX_RESULT


TIMEOUT = 45


def command() -> list[str]:
    executable = Path(sys.executable).resolve().with_name("python.exe")
    if not executable.is_file() or executable.resolve() != executable:
        raise OSError("missing bundled interpreter")
    return [str(executable), "-IB", "-m", "server.ocr_rapid"]


def environment(interpreter: str, home: str) -> dict[str, str]:
    """Deliberate allowlist. Never pass proxies, credentials or application state."""
    root = PureWindowsPath(os.environ.get("SystemRoot", r"C:\Windows"))
    if not root.is_absolute() or len(root.drive) != 2:
        raise OSError("invalid system root")
    return {
        "SystemRoot": str(root), "SystemDrive": root.drive,
        "PATH": f"{PureWindowsPath(interpreter).parent};{root / 'System32'}",
        "TEMP": home, "TMP": home, "HOME": home, "USERPROFILE": home,
        "LOCALAPPDATA": home, "APPDATA": home,
        "ORT_DISABLE_TELEMETRY": "1", "OPENCV_OPENCL_RUNTIME": "disabled",
        "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1",
    }


def _options(cmd, home):
    return dict(cwd=home, env=environment(cmd[0], home),
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def single(png: bytes, home: str) -> bytes:
    cmd = command()
    result = subprocess.run(cmd, input=png, timeout=TIMEOUT, check=True, **_options(cmd, home))
    return result.stdout


class DraftWorker:
    """Only pipes connect the application and the worker. No files or sockets."""

    def __init__(self, home: str):
        cmd = command() + ["--stream"]
        self.child = subprocess.Popen(cmd, stdin=subprocess.PIPE, **_options(cmd, home))

    def close(self):
        proc = self.child
        if proc.stdout.closed:
            return
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        finally:
            proc.stdout.close()

    def read(self, png: bytes) -> bytes:
        proc = self.child
        if not 0 < len(png) <= MAX_PNG or proc.poll() is not None:
            raise OSError("worker unavailable")
        expired = threading.Event()

        def abort():
            expired.set()
            try:
                proc.kill()
            except ProcessLookupError:
                pass

        # Include both pipe writes and reads in the deadline. In particular
        # a loader that stalls before reading its stdin can block a large PNG.
        timer = threading.Timer(TIMEOUT, abort)
        timer.start()
        try:
            proc.stdin.write(len(png).to_bytes(4))
            proc.stdin.write(png)
            proc.stdin.flush()
            header = proc.stdout.read(4)
            length = int.from_bytes(header)
            if len(header) != 4 or not 0 < length <= MAX_RESULT:
                raise OSError("invalid response length")
            payload = proc.stdout.read(length)
            if len(payload) != length:
                raise OSError("truncated response")
            return payload
        finally:
            timer.cancel()
            timer.join()
            if expired.is_set():
                raise subprocess.TimeoutExpired(proc.args, TIMEOUT)
