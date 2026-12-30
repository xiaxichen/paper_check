"""Synthetic round-trip of the review appendix, separate from the seven-column list."""

import sys
import unittest
from io import BytesIO
from pathlib import Path

from docx import Document
from openpyxl import load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server.exporter import _build_docx, _build_xlsx, SEVEN_COLUMNS


def saved(result):
    xlsx, docx = BytesIO(), BytesIO()
    _build_xlsx(result).save(xlsx)
    _build_docx(result).save(docx)
    return load_workbook(xlsx), Document(docx)


class FullReviewExports(unittest.TestCase):
    def test_pending_and_manual_detail_in_both_formats(self):
        review = dict(status="partial", groups={
            "main": dict(total=16, read=16, sent=16, returned=16, confirmed=16),
            "material": dict(total=15, read=15, sent=15, returned=15, confirmed=15),
            "relation": dict(total=2, read=2, sent=2, returned=2, confirmed=0)
        }, items=[
            dict(id="U1", group="main", status="confirmed", location="标题", attempts=1),
            dict(id="R1", group="relation", status="pending", location="表 2 第 5 行 ↔ Sheet1!A13:G13",
                 batch=3, attempts=3, reason="缺少回执", diagnostic="diag-987",
                 sources=[dict(location="第 13 行", text="原文隐私占位")]),
            dict(id="R2", group="relation", status="manual", location="第 2 页", attempts=1,
                 reason="对应关系待确认")], gaps=[dict(location="Sheet2!A7", reason="公式缺缓存")],
            excluded=[dict(location="=1+1", reason="隐藏行")])
        result = dict(header=dict(checkedScope=dict(fullReview=review), modelIdentity=dict(host="sensitive.local")))
        xlsx, docx = saved(result)
        self.assertEqual([cell.value for cell in xlsx.active[9]], SEVEN_COLUMNS)
        self.assertEqual([c.text for c in docx.tables[1].rows[0].cells], SEVEN_COLUMNS)
        self.assertIn("部分完成", xlsx.active["B4"].value)
        self.assertIn("待人工 1", docx.tables[0].rows[3].cells[1].text)
        extra = xlsx["审查覆盖"]
        self.assertEqual(extra["F3"].value, "15")
        records = [tuple(c.text for c in row.cells) for row in docx.tables[-1].rows]
        self.assertEqual([tuple(c or "" for c in row) for row in list(extra.values)[-5:]], records)
        self.assertEqual(records[1][1:], ("R1", "表 2 第 5 行 ↔ Sheet1!A13:G13", "待补查", "缺少回执", "3", "2", "diag-987"))
        self.assertEqual(extra.cell(extra.max_row, 3).data_type, "s")
        self.assertTrue(extra.cell(extra.max_row, 3).quotePrefix)
        self.assertNotIn("原文隐私占位", str(records))
        self.assertNotIn("sensitive.local", xlsx.active["B4"].value)

    def test_old_result_and_complete_round(self):
        scope = {"modelReview": {"status": "completed"}}
        result = {"header": {"checkedScope": scope}}
        xlsx, docx = saved(result)
        self.assertEqual(xlsx.sheetnames, ["审查清单"])
        self.assertEqual(len(docx.tables), 2)
        self.assertIn("逐项核验情况未知", xlsx.active["B4"].value)
        scope["fullReview"] = dict(status="complete", groups={"main": dict(total=1, confirmed=1)})
        xlsx, docx = saved(result)
        self.assertEqual(xlsx.sheetnames, ["审查清单", "审查覆盖"])
        self.assertIn("自动核查完成", docx.tables[0].rows[3].cells[1].text)
        self.assertEqual(len(docx.tables), 3)
