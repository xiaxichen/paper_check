"""Offline DOC importer tests. All Word files are made locally from synthetic text."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from docx import Document
from docx.enum.text import WD_COLOR_INDEX
from docx.shared import RGBColor

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server import legacy_word as lw
from server.models import ApiError, ErrorCode


RTF = br"""{\rtf1\ansi\deff0{\fonttbl{\f0\fnil Arial;}{\f1\fmodern Courier New;}}
\pard\f0 \uc1\u20013?\u25991? Results 108\par
\trowd\cellx2000\cellx4000\cellx6000
\pard\intbl Arm\cell Count\cell AUC\cell\row
\trowd\cellx2000\cellx4000\cellx6000
\pard\intbl A\cell 108\cell 12.5\cell\row
\trowd\cellx2000\cellx4000\cellx6000
\pard\intbl B\cell 118\cell 13.7\cell\row
\pard\f1 if (x>0) \{\line    CL_i=THETA(1)*EXP(ETA(1));\line\}\par
\pard\f0 Last paragraph.}"""
MAC = sys.platform == "darwin" and Path("/usr/bin/textutil").is_file()


def make_doc() -> bytes:
    """Build a real Word binary with a three-column table and multiline code."""
    if not MAC:
        raise unittest.SkipTest("Requires macOS textutil")
    with tempfile.TemporaryDirectory() as tmp:
        cmd = ["/usr/bin/textutil", "-format", "rtf", "-convert", "doc", "-strip",
               "-noload", "-nostore", "-stdout", "-stdin"]
        env = dict(HOME=tmp, CFFIXED_USER_HOME=tmp, TMPDIR=tmp + "/", PATH=os.defpath)
        return subprocess.run(cmd, input=RTF, cwd=tmp, env=env, check=True,
                              timeout=15, stdout=subprocess.PIPE).stdout


def docx():
    out = BytesIO()
    d = Document()
    d.add_paragraph("合成示例")
    d.save(out)
    return out.getvalue()


class NativeTableStyleTests(unittest.TestCase):
    """Synthetic one-row PAPX with true RGB, independent of desktop apps."""

    def source(self, labels=("Group","Count","Visit")):
        document = Document()
        grid = document.add_table(rows=1, cols=3)
        for c, label in zip(grid.rows[0].cells, labels):
            run = c.paragraphs[0].add_run(label)
            run.font.color.rgb = RGBColor(255, 255, 255)
            c._tc.remove(c._tc.tcPr)  # native recovery constructs a plain tc
        return document

    def binary(self, labels=("Group","Count","Visit")):
        word = bytearray(4096)
        table = bytearray(4096)
        struct.pack_into("<H", word, 32, 14)
        struct.pack_into("<H", word, 62, 22)
        struct.pack_into("<H", word, 152, 93)
        struct.pack_into("<II", word, 154+13*8, 0, 12)
        text = ("\r" + "\x07".join(labels) + "\x07").encode("utf-16le")
        start = 2048 + len(text)
        word[2048:start+2] = text + b"\x07\0"
        struct.pack_into("<III", table, 0, start, start+2, 5)
        page = memoryview(word)[512*5:512*6]
        page[-1] = 1
        struct.pack_into("<IIB", page, 0, start, start+2, 70)
        grid = struct.pack("<B4h", 3, 0, 2750, 5630, 8640)
        props = b"\0\0\x17\x24\x01" + struct.pack("<HH", 0xd608, len(grid)+1) + grid
        props += b"\x12\xd6\x1e" + bytes.fromhex("000000ff224570000000")*3
        props += b"\x2f\xd6\x0b" + bytes.fromhex("00030f0000000004010000")
        props += b"\x07\x94\x30\x02"
        self.assertEqual(len(props)%2,1)
        page[140] = (len(props)+1)//2
        page[141:141+len(props)] = props
        return bytes(word), bytes(table)

    def test_native_recovery_preserves_exact_direct_shading_borders_and_widths(self):
        data = self.source()
        word, table = self.binary()
        styles = lw._papx_rows(word, table)
        self.assertEqual(len(styles),1)
        lw._style_table_rows(data.element, (word,styles))
        cells = data.tables[0].rows[0].cells
        self.assertEqual([cell.text for cell in cells],["Group","Count","Visit"])
        for cell,width in zip(cells, (2750,2880,3010)):
            w = lw._W
            props = cell._tc.tcPr
            self.assertEqual(props.find(w+"shd").get(w+"fill"),"224570")
            self.assertEqual(props.find(w+"tcW").get(w+"w"),str(width))
            self.assertEqual(cell.paragraphs[0].runs[0].font.color.rgb,RGBColor(255,255,255))
            edges = props.find(w+"tcBorders")
            self.assertEqual(len(edges),4)
            self.assertTrue(all(q.get(w+"val")=="single" and q.get(w+"sz")=="4"
                                and q.get(w+"color")=="000000" for q in edges))

    def test_unverified_rows_never_inherit_another_rows_colors(self):
        for labels in (("Group","Visit","Count"), ("XGroup","Count","Visit")):
            with self.subTest(labels=labels):
                data = self.source()
                word, table = self.binary(labels)
                lw._style_table_rows(data.element,(word,lw._papx_rows(word,table)))
                for cell in data.tables[0].rows[0].cells:
                    self.assertIsNone(cell._tc.tcPr)
                    self.assertEqual(cell.paragraphs[0].runs[0].font.color.rgb, RGBColor(0,0,0))

    def test_preserves_dark_runs_and_explicit_highlights_on_unstyled_cells(self):
        data = self.source()
        cells = data.tables[0].rows[0].cells
        cells[1].paragraphs[0].runs[0].font.color.rgb = RGBColor(23,57,104)
        cells[2].paragraphs[0].runs[0].font.highlight_color = WD_COLOR_INDEX.DARK_BLUE
        lw._style_table_rows(data.element,None)
        self.assertEqual([str(c.paragraphs[0].runs[0].font.color.rgb) for c in cells],
                         ["000000","173968","FFFFFF"])

    def test_malformed_optional_records_are_not_used(self):
        word, table = self.binary()
        for pos in (0,4+4,512*5+8,512*5+140,512*5+150):
            with self.subTest(index=pos):
                if pos in (0,8):
                    buf = bytearray(table)
                    struct.pack_into("<I", buf, 8, 0xffffffff)
                    try_word, try_table = word, bytes(buf) if pos else table[:8]
                else:
                    buf = bytearray(word)
                    buf[pos] = 254
                    try_word, try_table = bytes(buf), table
                with self.assertRaises((ApiError,struct.error,IndexError)):
                    lw._papx_rows(try_word,try_table)



class WordImport(unittest.TestCase):
    def test_bad_magic_and_corrupt_inputs_never_launch_an_external_tool(self):
        for sample in (b"", b"%PDF-", b"plaintext", b"<html>doc</html>", b"PK\x03\x04invalid", br"{\rtf1 broken",
                       lw._OLE + b"not-a-word-doc", lw._OLE + b"\0" * 1016, None):
            with self.subTest(sample=type(sample)), patch.object(lw, "_run") as run:
                with self.assertRaises(ApiError) as ex:
                    lw.convert_doc(sample)
                self.assertEqual(ex.exception.code, ErrorCode.CORRUPT_FILE)
                run.assert_not_called()

    def test_renamed_ooxml_is_validated_without_changes(self):
        data = docx()
        with patch.object(lw, "_run") as run:
            self.assertEqual(lw.convert_doc(data), data)
            run.assert_not_called()

    def test_active_or_external_resources_are_rejected(self):
        for item, value in (("word/vbaProject.bin", b"macro"),
                            ("word/_rels/extra.xml.rels",
                             b'<Relationships><Relationship TargetMode="External" '
                             b'Type="image" Target="file:///sample"/></Relationships>'),
                            ("../outside", b"test")):
            raw = BytesIO(docx())
            with ZipFile(raw, "a") as f:
                f.writestr(item, value)
            with self.assertRaises(ApiError):
                lw.convert_doc(raw.getvalue())
        for field in (br"\object", br"\field", br"\objdata"):
            with self.assertRaises(ApiError):
                lw.convert_doc(br"{\rtf1 " + field + b" hidden}")

    def test_input_and_xml_limits_precede_expensive_reads(self):
        data = docx()
        with patch.object(lw, "_MAX_BYTES", 10), patch.object(lw, "_run") as run:
            with self.assertRaises(ApiError) as ex:
                lw.convert_doc(data)
            self.assertEqual(ex.exception.code, ErrorCode.TOO_LARGE)
            run.assert_not_called()
        with patch.object(lw, "_MAX_XML", 10):
            with self.assertRaises(ApiError) as ex:
                lw.convert_doc(data)
            self.assertEqual(ex.exception.code, ErrorCode.TOO_LARGE)

    def test_missing_converter_gives_a_local_alternative(self):
        with patch.object(lw, "_office", return_value=None), patch.object(sys, "platform", "linux"):
            with self.assertRaises(ApiError) as ex:
                lw.convert_doc(RTF)
        self.assertEqual(ex.exception.code, ErrorCode.UNSUPPORTED_FORMAT)
        self.assertIn("DOCX", str(ex.exception))

    def test_private_errors_and_isolated_profile(self):
        locations = []
        def inspect(work, cmd):
            locations.append(work)
            config = (work / "profile/user/registrymodifications.xcu").read_text()
            self.assertIn('oor:name="DisableMacrosExecution"', config)
            self.assertTrue(any(arg.startswith("-env:UserInstallation=file:") for arg in cmd))
            self.assertEqual((work / "report.rtf").read_bytes(), RTF)
            raise OSError("private-error-on-synthetic-input")
        with patch.object(lw, "_office", return_value=Path("/test/soffice")), patch.object(lw, "_run", inspect):
            with self.assertRaises(ApiError) as error:
                lw.convert_doc(RTF)
        self.assertNotIn("private", str(error.exception))
        self.assertEqual(len(locations), 1)
        self.assertFalse(locations[0].exists())

    def test_process_never_inherits_keys_or_shell_command(self):
        with tempfile.TemporaryDirectory() as td:
            with patch.dict(os.environ, SYNTHETIC_SECRET="hidden"), patch.object(subprocess, "Popen") as popen:
                proc = popen.return_value.__enter__.return_value
                proc.wait.return_value = 0
                lw._run(Path(td), ["/usr/bin/textutil", "-help"])
                args, kw = popen.call_args
                self.assertNotIn("SYNTHETIC_SECRET", kw["env"])
                self.assertNotIn("shell", kw)
                self.assertEqual(kw["env"]["HOME"], td)
                self.assertEqual(kw["stderr"], subprocess.DEVNULL)
                if MAC:
                    self.assertEqual(args[0][0], "/usr/bin/sandbox-exec")
                    self.assertIn("(deny network*)", lw._SANDBOX)

    @unittest.skipUnless(os.name == "posix", "Checks POSIX child cleanup")
    def test_timeout_kills_isolated_group_and_cleans_the_work_directory(self):
        with patch.object(lw, "_office", return_value=Path("/synthetic/bin/lo")), patch.object(lw, "_TIMEOUT", 0), \
                patch.object(subprocess, "Popen") as popen, patch.object(os, "killpg") as kill:
            proc = popen.return_value.__enter__.return_value
            proc.returncode = None
            proc.wait.side_effect = subprocess.TimeoutExpired("tool", 1)
            with self.assertRaisesRegex(ApiError, "超时"):
                lw.convert_doc(RTF)
            self.assertFalse(popen.call_args.kwargs["cwd"].exists())
            kill.assert_called_once_with(proc.pid, lw.signal.SIGKILL)

    @unittest.skipUnless(MAC, "macOS")
    def test_safe_fallback_reports_missing_structure(self):
        with patch.object(lw, "_office", return_value=None):
            with self.assertRaisesRegex(ApiError, "DOCX"):
                lw.convert_doc(br"{\rtf1{\pict\pngblip 00} image}")

    def test_invalid_table_shape_and_mismatched_paragraphs_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            for shape in ("bad-count", "different-value"):
                def mirror(work, command, *, output):
                    text = "missing" if shape == "different-value" else "ABC"
                    cells = (f'<t:table-cell><p:p>{text}</p:p></t:table-cell>')
                    xml = ('<root xmlns:t="' + lw._OD[1:-1] + '" xmlns:p="' + lw._OT[1:-1] + '">'
                           '<body><text><t:table><t:table-column/>')
                    if shape == "bad-count":
                        xml += "<t:table-column/>"
                    xml += f"<t:table-row>{cells}</t:table-row></t:table></text></body></root>"
                    with ZipFile(output, "w") as result:
                        result.writestr("content.xml", xml)
                with tempfile.TemporaryDirectory(dir=tmp) as work:
                    w = Document()
                    w.add_paragraph("ABC")
                    with patch.object(lw, "_run", mirror), self.assertRaisesRegex(ApiError, "可靠"):
                        lw._native_tables(Path(work), Path("fake.doc"), w.element)

    def test_output_limit_while_waiting_stops_the_converter(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "report.docx"
            target.write_bytes(b"too large")
            with patch.object(lw, "_MAX_BYTES", 4), patch.object(subprocess, "Popen") as popen:
                proc = popen.return_value.__enter__.return_value
                proc.returncode = None
                proc.wait.side_effect = subprocess.TimeoutExpired("tool", 1)
                with patch.object(os, "killpg", create=True) as kill, self.assertRaises(ApiError) as ex:
                    lw._run(Path(td), ["/usr/bin/textutil"])
                self.assertEqual(ex.exception.code, ErrorCode.TOO_LARGE)
                self.assertEqual(kill.call_count + proc.kill.call_count, 1)


@unittest.skipUnless(MAC, "macOS")
class NativeFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = make_doc()

    def check_content(self, converted):
        d = Document(BytesIO(converted))
        self.assertEqual(len(d.tables), 1)
        self.assertEqual([[c.text for c in row.cells] for row in d.tables[0].rows],
                         [["Arm", "Count", "AUC"], ["A", "108", "12.5"], ["B", "118", "13.7"]])
        self.assertEqual([p.text for p in d.paragraphs],
                         ["中文 Results 108", "if (x>0) {\n   CL_i=THETA(1)*EXP(ETA(1));\n}", "Last paragraph."])

    def test_native_unavailable_background_converts_white_ink_to_readable_black(self):
        data = RTF.replace(br"\pard\f0 \uc1",br"{\colortbl;\red255\green255\blue255;}\pard\f0 \uc1")
        data = data.replace(br"\intbl Arm\cell Count\cell AUC\cell",
                            br"\intbl \cf1 Arm\cell Count\cell AUC\cf0\cell")
        with patch.object(lw,"_office",return_value=None):
            converted = lw.convert_doc(data)
        self.check_content(converted)
        row = Document(BytesIO(converted)).tables[0].rows[0]
        self.assertTrue(all(cell.paragraphs[0].runs[0].font.color.rgb == RGBColor(0,0,0)
                            for cell in row.cells))


    def test_physical_doc_and_rtf(self):
        self.assertTrue(self.data.startswith(lw._OLE))
        with patch.object(lw, "_office", return_value=None):
            for raw in (self.data, RTF):
                self.check_content(lw.convert_doc(raw))

    def test_sheet_at_end_flattened_by_office_reconstructed_from_independent_structure(self):
        # Some readers flatten the very last table of a binary Word file into one paragraph.
        with patch.object(lw, "_office",return_value=None):
            native=Document(BytesIO(lw.convert_doc(self.data)))
        office=Document()
        office.add_paragraph("".join(node.text or "" for node in native.element.body.iter(lw._W+"t")))
        stream=BytesIO()
        office.save(stream)
        with patch.object(lw,"_office",return_value=Path("/application/soffice")), \
                patch.object(lw,"_via_office",return_value=stream.getvalue()):
            self.check_content(lw.convert_doc(self.data))

    def test_disagreeing_native_and_office_contents_rejected(self):
        with patch.object(lw,"_office",return_value=Path("/application/soffice")), \
                patch.object(lw,"_via_office",return_value=docx()):
            with self.assertRaisesRegex(ApiError,"可靠"):
                lw.convert_doc(self.data)

    def test_parallel_native_imports_have_stable_content(self):
        with patch.object(lw, "_office", return_value=None), ThreadPoolExecutor(2) as pool:
            first, second = list(pool.map(lw.convert_doc, [self.data, self.data]))
        self.assertEqual(first, second)
        self.check_content(first)

    def test_encryption_and_wrong_binary_stream(self):
        start = self.data.index(b"\xec\xa5")
        protected = bytearray(self.data)
        protected[start + 11] |= 1
        wrong = self.data.replace("WordDocument".encode("utf-16le"), "XlsWorkbookX".encode("utf-16le"))
        with patch.object(lw, "_run") as run:
            with self.assertRaisesRegex(ApiError, "密码"):
                lw.convert_doc(bytes(protected))
            with self.assertRaises(ApiError):
                lw.convert_doc(wrong)
            run.assert_not_called()

    def test_complex_stories_require_a_capable_reader(self):
        start = self.data.index(b"\xec\xa5")
        image = bytearray(self.data)
        image[start + 10] |= 8
        with patch.object(lw, "_office", return_value=None), patch.object(lw, "_run") as run:
            with self.assertRaisesRegex(ApiError, "可靠"):
                lw.convert_doc(bytes(image))
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
