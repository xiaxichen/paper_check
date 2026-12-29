"""Synthetic fixtures for the Mac disk verifier, with no app or external commands."""
from contextlib import redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).parent / "macos/verify_expert_disk.py"
SPEC = importlib.util.spec_from_file_location("verify_expert_disk", SCRIPT)
disk = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(disk)
MANIFEST = {"architecture": "arm64", "version": "1.0.0", "minOS": "13.0", "build": "123",
            "runtime": {"service": "1.0.0-rc.2"}}
PAGE = "<html><body>文档自查 Apple 芯片 macOS 13.0 版本 1.0.0-rc.2 · 构建 123 {}</body></html>"


class GuideTest(unittest.TestCase):
    def test_inline_svg(self):
        disk.check_guide(PAGE.format('<svg><path fill="url(#ink)"/></svg>').encode(), MANIFEST)

    def test_reject_external_active_or_sensitive_content(self):
        for markup in ('<script>alert(1)</script>', '<a href="//example.test">visit</a>',
                       '<meta http-equiv="refresh" content="0">', '<svg onload="alert(1)"/>',
                       '<style>body { background: url(//example.test/i) }</style>',
                       '%2FUsers%2Fsample%2Fsource', '/U<b>sers</b>/sample/source',
                       'sk-' + 'x' * 20, 'api_key=' + 'x' * 20, '{{UNSET}}'):
            with self.subTest(markup=markup), self.assertRaises(disk.Rejected):
                disk.check_guide(PAGE.format(markup).encode(), MANIFEST)

    def test_reject_other_build_version_chip_or_system(self):
        for value in ("123", "1.0.0-rc.2", "Apple 芯片", "13.0"):
            with self.subTest(value=value), self.assertRaises(disk.Rejected):
                disk.check_guide(PAGE.replace(value, "other").format("").encode(), MANIFEST)


class DiskTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.app = self.root / disk.APP
        self.app.mkdir()
        self.app.chmod(0o755)
        self.link = self.root / "Applications"
        self.link.symlink_to("/Applications")
        (self.root / ".background").mkdir()
        (self.root / ".DS_Store").touch()
        (self.root / disk.GUIDE).write_bytes(PAGE.format("").encode())

    def inspect(self, flags=os.ST_RDONLY):
        with patch.object(Path, "is_mount", return_value=True), \
                patch.object(os, "statvfs", return_value=SimpleNamespace(f_flag=flags)):
            return disk.check_volume(self.root)

    def test_read_only_root_and_finder_metadata(self):
        self.assertEqual(self.inspect(), PAGE.format("").encode())
        with self.assertRaisesRegex(disk.Rejected, "expected-read-only-mount"):
            self.inspect(flags=0)
        (self.root / "extra").touch()
        with self.assertRaisesRegex(disk.Rejected, "visible-items"):
            self.inspect()

    def test_reject_retargeted_link_and_linked_guide(self):
        self.link.unlink()
        self.link.symlink_to("/tmp")
        with self.assertRaisesRegex(disk.Rejected, "applications-link"):
            self.inspect()
        self.link.unlink()
        self.link.symlink_to("/Applications")
        guide = self.root / disk.GUIDE
        guide.unlink()
        guide.symlink_to(".DS_Store")
        with self.assertRaisesRegex(disk.Rejected, "expected-regular-file"):
            self.inspect()

    def test_content_execute_permissions_and_symlinks(self):
        sample = self.app / "cafe\u0301"
        sample.write_bytes(b"1")
        sample.chmod(0o644)
        expected = disk.snapshot(self.app, public=True)
        self.assertIn("café", expected)
        sample.chmod(0o755)
        self.assertNotEqual(expected, disk.snapshot(self.app, public=True))
        sample.chmod(0o644)
        sample.write_bytes(b"2")
        self.assertNotEqual(expected, disk.snapshot(self.app, public=True))
        (self.app / "alias").symlink_to(sample)
        with self.assertRaisesRegex(disk.Rejected, "unexpected-file-type"):
            disk.snapshot(self.app, public=True)

    def test_receipt_option_and_failure_privacy(self):
        args = [str(self.root), "arm64", str(self.root), "--receipt"]
        receipt = self.root / "private-receipt.json"
        with patch.object(disk.sys, "platform", "darwin"), redirect_stdout(io.StringIO()) as output, \
                patch.object(disk, "verify", side_effect=OSError(str(receipt))) as verify:
            self.assertEqual(disk.main(args + [str(receipt)]), 1)
        self.assertEqual(verify.call_args.args[-1], receipt)
        self.assertEqual(json.loads(output.getvalue()), {"ok": False, "error": "OSError"})
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(disk.main(args + [receipt.name]), 1)
        self.assertEqual(json.loads(output.getvalue())["error"], "expected-absolute-receipt")


if __name__ == "__main__":
    unittest.main()
