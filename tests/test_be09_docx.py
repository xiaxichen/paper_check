"""BE09 Word（DOCX）导出自测。

覆盖：
1. 与 BE08 Excel 同版双导出逐项一致性对照（同档同编号同内容：表头区七行、
   七列表头、每条 finding 的七列文本）
2. 表头跨页重复（w:tblHeader 设置）
3. 零条导出保留表头区与七列表头（TC53）
4. 长文本完整不截断（长摘录、长依据；与 Excel 32767 上限的口径差异登记）
5. failed 状态拒绝导出
6. 导出不改任务状态、成功返回路径
7. 中文字体设置（宋体 / Times New Roman，w:eastAsia）
8. 保存保护：快照区路径拒绝、写入失败保留清单
9. HTTP 路由 format=docx 分支
10. 原稿页码（第X页，稿件定位）与清单自身页码（页脚 PAGE 域）区分

运行：papercheck/.venv/bin/python -m pytest tests/test_be09_docx.py -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "papercheck"))

import pymupdf  # noqa: E402
from docx import Document  # noqa: E402
from docx.oxml.ns import qn  # noqa: E402
from openpyxl import load_workbook  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import chat_review_fixture as fixed
from server.app import make_handler  # noqa: E402
from server.exporter import (  # noqa: E402
    HEADER_LABELS,
    SEVEN_COLUMNS,
    export_to_docx,
    export_to_xlsx,
)
from server.models import (  # noqa: E402
    STATUS_FAILED,
    STATUS_PARTIAL,
    ApiError,
)
from server.orchestrator import Orchestrator  # noqa: E402
from server.results import ResultService, finalize_results, query_results  # noqa: E402
from server.snapshot import SnapshotService  # noqa: E402
from server.store import Store  # noqa: E402

# Excel 单元格上限（口径差异对照用）
XLSX_CELL_LIMIT = 32767


def make_pdf(path: Path, text: str = "synthetic test manuscript") -> Path:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 100), text, fontsize=12)
    doc.save(str(path))
    doc.close()
    return path


def make_finding(
    severity: str = "Error",
    category: str = "G01",
    min_tier: str = "relaxed",
    page: int = 1,
    line: int = 1,
    reason: str = "测试原因",
    references: list[dict] | None = None,
    related: list[dict] | None = None,
    checked_scope: list[str] | None = None,
    excerpt: str = "",
    **extra,
) -> dict:
    """构建测试用 finding（与 test_be13_be08 同构）。"""
    source: dict = {"pageNo": page, "lineNo": line}
    if excerpt:
        source["excerpt"] = excerpt
    f: dict = {
        "severity": severity,
        "category": category,
        "minTier": min_tier,
        "source": source,
        "reason": reason,
        "references": references or [],
    }
    if related is not None:
        f["related"] = related
    if checked_scope is not None:
        f["checkedScope"] = checked_scope
    f.update(extra)
    return f


def build_six_findings() -> list[dict]:
    """构造 QA02 六条分档固定样例（契约 §4），与 BE08 自测一致。"""
    intl_refs = [
        {
            "kind": "international",
            "title": "某国际人群药代动力学报告指南（合成占位）",
            "version": "2022 年版",
            "section": "表 1",
            "relevance": "有助于核对可用数据与最终建模数据的区别",
        },
        {
            "kind": "international",
            "title": "某国际生理药代动力学报告指南（合成占位）",
            "version": "2018 年版",
            "section": "III.C.2",
            "relevance": "建议逐项说明估计参数所用数据来源和估计方法",
        },
    ]
    return [
        make_finding(
            severity="Error", category="G01", min_tier="relaxed",
            page=1, line=1, reason="明确错误",
        ),
        make_finding(
            severity="Warning", category="G01", min_tier="relaxed",
            page=1, line=2, reason="全档疑点",
        ),
        make_finding(
            severity="Warning", category="I01", min_tier="standard",
            page=1, line=3, reason="疑似图形复用",
            related=[
                {"pageNo": 1, "lineNo": 3, "excerpt": "图2 曲线"},
                {"pageNo": 2, "lineNo": 1, "excerpt": "图4 曲线"},
            ],
        ),
        make_finding(
            severity="Warning", category="I02", min_tier="standard",
            page=1, line=4, reason="疑似表内数据重复",
            related=[
                {"pageNo": 1, "lineNo": 5, "excerpt": "表1 数据"},
            ],
        ),
        make_finding(
            severity="Warning", category="G01", min_tier="standard",
            page=2, line=1, reason="仅国际依据缺项",
            references=intl_refs,
            checked_scope=["方法", "结果", "表注", "同稿附录A", "参考文献"],
        ),
        make_finding(
            severity="Warning", category="G01", min_tier="strict",
            page=2, line=2, reason="仅严格档显示的措辞疑点",
        ),
    ]


class _ExportFixtureMixin:
    """公共夹具：临时目录 + 项目 + 任务 + 六条固化结果。"""

    def _setup_fixture(self, findings: list[dict] | None = None, **finalize_kwargs):
        self._tmp = tempfile.TemporaryDirectory(prefix="be09-")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "data")
        self.service = SnapshotService(self.store)
        self.service.create_project(project_id="proj-a", name="项目A")
        src = make_pdf(self.tmp / "test.pdf")
        record, _ = self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-a", request_id="req-001", file_path=str(src)
        )
        self.task_id = record["taskId"]
        self.dv = record["documentVersion"]

        self.findings = findings if findings is not None else build_six_findings()
        finalize_results(
            store=self.store,
            project_id="proj-a",
            document_version=self.dv,
            task_id=self.task_id,
            result_id="result-be09",
            findings=self.findings,
            skip_anchor_check=True,
            **finalize_kwargs,
        )

    def _teardown_fixture(self):
        self._tmp.cleanup()

    def _export_both(self, tier: str):
        """同档双导出，返回 (xlsx_path, docx_path)。"""
        xlsx_path = self.tmp / f"export-{tier}.xlsx"
        docx_path = self.tmp / f"export-{tier}.docx"
        export_to_xlsx(self.store, "proj-a", self.task_id, "result-be09", tier, xlsx_path)
        export_to_docx(self.store, "proj-a", self.task_id, "result-be09", tier, docx_path)
        return xlsx_path, docx_path


class DualExportConsistencyTestCase(_ExportFixtureMixin, unittest.TestCase):
    """1. 与 BE08 Excel 同版双导出逐项一致性对照。"""

    def setUp(self):
        self._setup_fixture()

    def tearDown(self):
        self._teardown_fixture()

    def _xlsx_header_rows(self, ws) -> list[tuple[str, str]]:
        """读取 Excel 表头区 7 行 (标签, 值)。"""
        rows = []
        for r in range(1, 8):
            rows.append((ws.cell(row=r, column=1).value, ws.cell(row=r, column=2).value))
        return rows

    def _docx_header_rows(self, doc: Document) -> list[tuple[str, str]]:
        """读取 DOCX 表头区 7 行 (标签, 值)。第一个表为摘要表。"""
        summary = doc.tables[0]
        rows = []
        for row in summary.rows:
            rows.append((row.cells[0].text, row.cells[1].text))
        return rows

    def _xlsx_data_rows(self, ws) -> list[list[str]]:
        """读取 Excel 数据行（第 10 行起）的七列文本。"""
        rows = []
        r = 10
        while ws.cell(row=r, column=1).value:
            rows.append([str(ws.cell(row=r, column=c).value or "") for c in range(1, 8)])
            r += 1
        return rows

    def _docx_data_rows(self, doc: Document) -> list[list[str]]:
        """读取 DOCX 七列清单表数据行的七列文本。第二个表为清单表。"""
        table = doc.tables[1]
        rows = []
        for row in table.rows[1:]:  # 跳过表头行
            rows.append([cell.text for cell in row.cells])
        return rows

    def test_header_area_identical(self):
        """表头区七行（标签与值）与 Excel 逐项一致。"""
        for tier in ("relaxed", "standard", "strict"):
            xlsx_path, docx_path = self._export_both(tier)
            ws = load_workbook(str(xlsx_path)).active
            doc = Document(str(docx_path))
            xlsx_rows = self._xlsx_header_rows(ws)
            docx_rows = self._docx_header_rows(doc)
            self.assertEqual(len(docx_rows), 7, f"{tier}: DOCX 表头区应为 7 行")
            for i, ((xl, xv), (dl, dv)) in enumerate(zip(xlsx_rows, docx_rows)):
                self.assertEqual(xl, dl, f"{tier} 表头第 {i+1} 行标签不一致")
                # Excel 防公式注入加单引号前缀；DOCX 为纯文本无此处理，
                # 比较时剥离前缀。空值单元格（如受限说明为空）为 None。
                xv_text = "" if xv is None else str(xv)
                xv_stripped = xv_text[1:] if xv_text.startswith("'") else xv_text
                self.assertEqual(xv_stripped, dv, f"{tier} 表头第 {i+1} 行值不一致")

    def test_seven_column_headers_identical(self):
        """七列表头与 Excel 逐项一致。"""
        for tier in ("relaxed", "standard", "strict"):
            _, docx_path = self._export_both(tier)
            doc = Document(str(docx_path))
            header_row = doc.tables[1].rows[0]
            names = [cell.text for cell in header_row.cells]
            self.assertEqual(names, SEVEN_COLUMNS, f"{tier}: 七列表头不一致")
            self.assertEqual(names, ["序号", "等级", "问题类别", "原文位置",
                                     "原文摘录", "对照位置与内容", "判断依据"])

    def test_data_rows_same_ids_same_order(self):
        """同档双导出：同编号、同顺序。"""
        for tier in ("relaxed", "standard", "strict"):
            xlsx_path, docx_path = self._export_both(tier)
            ws = load_workbook(str(xlsx_path)).active
            doc = Document(str(docx_path))
            xlsx_ids = [r[0] for r in self._xlsx_data_rows(ws)]
            docx_ids = [r[0] for r in self._docx_data_rows(doc)]
            self.assertEqual(xlsx_ids, docx_ids, f"{tier}: 编号或顺序不一致")
            expected = {"relaxed": ["01", "02"],
                        "standard": ["01", "02", "03", "04", "05"],
                        "strict": ["01", "02", "03", "04", "05", "06"]}[tier]
            self.assertEqual(docx_ids, expected)

    def test_data_rows_content_identical(self):
        """同档双导出：七列内容逐项一致（剥离 Excel 防注入前缀后比较）。"""
        xlsx_path, docx_path = self._export_both("strict")
        ws = load_workbook(str(xlsx_path)).active
        doc = Document(str(docx_path))
        xlsx_rows = self._xlsx_data_rows(ws)
        docx_rows = self._docx_data_rows(doc)
        self.assertEqual(len(xlsx_rows), len(docx_rows))
        for r_idx, (x_row, d_row) in enumerate(zip(xlsx_rows, docx_rows)):
            for c_idx, (xv, dv) in enumerate(zip(x_row, d_row)):
                xv_stripped = xv[1:] if xv.startswith("'") else xv
                self.assertEqual(xv_stripped, dv,
                                 f"strict 档第 {r_idx+1} 行第 {c_idx+1} 列内容不一致")

    def test_multiple_related_and_checked_scope_consistent(self):
        """多处证据（03 号两条 related）与已查范围（05 号）双格式一致。"""
        xlsx_path, docx_path = self._export_both("strict")
        ws = load_workbook(str(xlsx_path)).active
        doc = Document(str(docx_path))
        # 03 号第 3 行数据（strict 档第 12 行 Excel / 清单表第 3 数据行）
        x_related = str(ws.cell(row=12, column=6).value)
        d_related = self._docx_data_rows(doc)[2][5]
        self.assertIn("对照1", d_related)
        self.assertIn("对照2", d_related)
        self.assertEqual(x_related[1:] if x_related.startswith("'") else x_related,
                         d_related)
        # 05 号第 5 行数据
        x_scope = str(ws.cell(row=14, column=6).value)
        d_scope = self._docx_data_rows(doc)[4][5]
        self.assertIn("已查范围", d_scope)
        self.assertIn("方法", d_scope)
        self.assertEqual(x_scope[1:] if x_scope.startswith("'") else x_scope, d_scope)

    def test_references_labels_consistent(self):
        """历史未绑定出处标注在两种格式中一致。"""
        xlsx_path, docx_path = self._export_both("strict")
        ws = load_workbook(str(xlsx_path)).active
        doc = Document(str(docx_path))
        x_refs = str(ws.cell(row=14, column=7).value)
        d_refs = self._docx_data_rows(doc)[4][6]
        # This archived synthetic fixture provides titles but no resolved
        # reference IDs. Keep both titles while marking their provenance.
        self.assertNotIn("国际补充依据", d_refs)
        self.assertEqual(d_refs.count("出处待核"), 2)
        self.assertIn("某国际人群药代动力学报告指南", d_refs)
        self.assertIn("某国际生理药代动力学报告指南", d_refs)
        self.assertEqual(x_refs[1:] if x_refs.startswith("'") else x_refs, d_refs)

    def test_counts_consistent_with_query(self):
        """双导出返回的计数与 query_results 同档一致。"""
        query = query_results(self.store, "proj-a", self.task_id, "result-be09", tier="standard")
        docx_result = export_to_docx(
            self.store, "proj-a", self.task_id, "result-be09", "standard",
            self.tmp / "count.docx",
        )
        self.assertEqual(docx_result["findingsCount"], query["findingsCount"])
        self.assertEqual(docx_result["errorCount"], query["errorCount"])
        self.assertEqual(docx_result["warningCount"], query["warningCount"])


class TableHeaderRepeatTestCase(_ExportFixtureMixin, unittest.TestCase):
    """2. 表头跨页重复（w:tblHeader）。"""

    def setUp(self):
        self._setup_fixture()

    def tearDown(self):
        self._teardown_fixture()

    def test_header_row_has_tbl_header(self):
        """七列清单表首行设置 w:tblHeader（跨页重复表头）。"""
        save_path = self.tmp / "repeat.docx"
        export_to_docx(self.store, "proj-a", self.task_id, "result-be09", "strict", save_path)
        doc = Document(str(save_path))
        table = doc.tables[1]
        header_row = table.rows[0]
        tr_pr = header_row._tr.find(qn("w:trPr"))
        self.assertIsNotNone(tr_pr, "表头行应有 trPr")
        tbl_header = tr_pr.find(qn("w:tblHeader"))
        self.assertIsNotNone(tbl_header, "表头行应设置 w:tblHeader")
        self.assertEqual(tbl_header.get(qn("w:val")), "true")

    def test_summary_table_header_not_marked(self):
        """摘要表不设置跨页重复（仅清单表表头跨页）。"""
        save_path = self.tmp / "repeat2.docx"
        export_to_docx(self.store, "proj-a", self.task_id, "result-be09", "strict", save_path)
        doc = Document(str(save_path))
        summary = doc.tables[0]
        tr_pr = summary.rows[0]._tr.find(qn("w:trPr"))
        if tr_pr is not None:
            self.assertIsNone(tr_pr.find(qn("w:tblHeader")))

    def test_long_findings_span_pages(self):
        """足够多的长文本 finding 使表格跨页（结构上可分页，表头行带 tblHeader）。"""
        long_text = "长文本段落。" * 400  # 约 2400 字
        findings = [
            make_finding(
                severity="Error", category="G01", min_tier="relaxed",
                page=i + 1, line=1, reason=f"错误 {i+1}：{long_text}",
                excerpt=long_text,
            )
            for i in range(12)
        ]
        self._setup_fixture(findings=findings)
        save_path = self.tmp / "long-span.docx"
        export_to_docx(self.store, "proj-a", self.task_id, "result-be09", "relaxed", save_path)
        doc = Document(str(save_path))
        table = doc.tables[1]
        self.assertGreaterEqual(len(table.rows), 13)  # 表头 + 12 数据行
        tr_pr = table.rows[0]._tr.find(qn("w:trPr"))
        self.assertIsNotNone(tr_pr.find(qn("w:tblHeader")))


class ZeroFindingsDocxTestCase(_ExportFixtureMixin, unittest.TestCase):
    """3. 零条导出保留表头区与七列表头（TC53）。"""

    def setUp(self):
        intl_refs = [
            {
                "kind": "international",
                "title": "某国际人群药代动力学报告指南",
                "version": "2022 年版",
                "section": "表 1",
                "relevance": "核对数据",
            },
        ]
        findings = [
            make_finding(
                severity="Warning", category="G01", min_tier="standard",
                page=1, line=1, reason="仅国际依据缺项",
                references=intl_refs,
                checked_scope=["方法", "结果"],
            ),
        ]
        self._setup_fixture(findings=findings)

    def tearDown(self):
        self._teardown_fixture()

    def test_relaxed_zero_preserves_header_and_columns(self):
        """relaxed 档零条：表头区 7 行 + 七列表头保留。"""
        save_path = self.tmp / "zero.docx"
        result = export_to_docx(
            self.store, "proj-a", self.task_id, "result-be09", "relaxed", save_path
        )
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["findingsCount"], 0)

        doc = Document(str(save_path))
        # 表头区 7 行
        summary = doc.tables[0]
        self.assertEqual(len(summary.rows), 7)
        labels = [row.cells[0].text for row in summary.rows]
        self.assertEqual(labels, HEADER_LABELS)
        # 档位标签
        self.assertIn("宽松", summary.rows[2].cells[1].text)
        # Error/Warning 计数 0/0
        self.assertEqual(summary.rows[5].cells[1].text, "0")
        self.assertEqual(summary.rows[6].cells[1].text, "0")
        # 七列表头保留，无数据行
        table = doc.tables[1]
        self.assertEqual(len(table.rows), 1)
        names = [cell.text for cell in table.rows[0].cells]
        self.assertEqual(names, SEVEN_COLUMNS)

    def test_standard_one_count(self):
        """standard 档 1 条。"""
        save_path = self.tmp / "zero-std.docx"
        result = export_to_docx(
            self.store, "proj-a", self.task_id, "result-be09", "standard", save_path
        )
        self.assertEqual(result["findingsCount"], 1)
        doc = Document(str(save_path))
        self.assertEqual(len(doc.tables[1].rows), 2)  # 表头 + 1 数据行

    def test_partial_zero_with_restricted_note(self):
        """受限且本档零条：保留范围说明与受限说明（TC59 口径）。"""
        # 复用当前夹具加受限说明重新固化一份结果
        findings = [
            make_finding(
                severity="Warning", category="G01", min_tier="strict",
                page=1, line=1, reason="仅严格档措辞疑点",
            ),
        ]
        coverage = {
            "totalUnits": 10,
            "completedUnits": 8,
            "failedUnits": 2,
            "restrictedUnits": [
                {"unitId": "unit-page-3", "reason": "图像模糊", "attempts": 3},
            ],
        }
        finalize_results(
            store=self.store,
            project_id="proj-a",
            document_version=self.dv,
            task_id=self.task_id,
            result_id="result-partial-be09",
            findings=findings,
            coverage=coverage,
            restricted_note="部分单元受限：图像模糊",
            skip_anchor_check=True,
            task_status=STATUS_PARTIAL,
        )
        save_path = self.tmp / "partial-relaxed.docx"
        result = export_to_docx(
            self.store, "proj-a", self.task_id, "result-partial-be09", "relaxed", save_path
        )
        self.assertEqual(result["findingsCount"], 0)
        doc = Document(str(save_path))
        summary = doc.tables[0]
        self.assertIn("受限", summary.rows[4].cells[1].text)
        # 七列表头保留
        self.assertEqual([cell.text for cell in doc.tables[1].rows[0].cells], SEVEN_COLUMNS)


class LongTextDocxTestCase(_ExportFixtureMixin, unittest.TestCase):
    """4. 长文本完整不截断（与 Excel 32767 上限的口径差异对照）。"""

    def setUp(self):
        self._setup_fixture()

    def tearDown(self):
        self._teardown_fixture()

    def test_long_excerpt_not_truncated_in_docx(self):
        """超长摘录（>32767 字符）在 DOCX 中完整写入。"""
        long_excerpt = "这是一段很长的原文摘录。" * 3000  # 约 3.6 万字
        findings = [
            make_finding(
                severity="Error", category="G01", min_tier="relaxed",
                page=1, line=1, reason="长摘录测试", excerpt=long_excerpt,
            ),
        ]
        self._setup_fixture(findings=findings)
        save_path = self.tmp / "long.docx"
        export_to_docx(self.store, "proj-a", self.task_id, "result-be09", "relaxed", save_path)
        doc = Document(str(save_path))
        excerpt_cell = doc.tables[1].rows[1].cells[4].text
        self.assertEqual(excerpt_cell, long_excerpt)
        self.assertGreater(len(excerpt_cell), XLSX_CELL_LIMIT)

    def test_long_reason_not_truncated_in_docx(self):
        """超长判断依据在 DOCX 中完整写入。"""
        long_reason = "详细判断依据说明。" * 3000
        findings = [
            make_finding(
                severity="Error", category="G01", min_tier="relaxed",
                page=1, line=1, reason=long_reason,
            ),
        ]
        self._setup_fixture(findings=findings)
        save_path = self.tmp / "long-reason.docx"
        export_to_docx(self.store, "proj-a", self.task_id, "result-be09", "relaxed", save_path)
        doc = Document(str(save_path))
        reason_cell = doc.tables[1].rows[1].cells[6].text
        self.assertEqual(reason_cell, long_reason)

    def test_docx_vs_xlsx_long_text_roundtrip(self):
        """超过单元格上限时，Excel 长文本表可以逐字恢复原文。"""
        long_excerpt = "截断对照。" * 9000  # 4.5 万字 > 32767
        findings = [
            make_finding(
                severity="Error", category="G01", min_tier="relaxed",
                page=1, line=1, reason="截断对照", excerpt=long_excerpt,
            ),
        ]
        self._setup_fixture(findings=findings)
        xlsx_path, docx_path = self._export_both("relaxed")

        # DOCX：完整
        doc = Document(str(docx_path))
        docx_text = doc.tables[1].rows[1].cells[4].text
        self.assertEqual(docx_text, long_excerpt)

        book = load_workbook(str(xlsx_path))
        self.assertIn("全文见", book.active.cell(row=10, column=5).value)
        rows = list(book["长文本"].iter_rows(min_row=2,values_only=True))
        self.assertTrue(all(r[0:2]==("E10","01") for r in rows))
        self.assertEqual([int(r[2]) for r in rows], list(range(1,len(rows)+1)))
        self.assertEqual("".join(r[3] for r in rows),docx_text)


class FontAndLayoutTestCase(_ExportFixtureMixin, unittest.TestCase):
    """7. 中文字体与页面设置。"""

    def setUp(self):
        self._setup_fixture()

    def tearDown(self):
        self._teardown_fixture()

    def test_cjk_font_set(self):
        """数据单元格 run 设置宋体（w:eastAsia）与 Times New Roman（西文）。"""
        save_path = self.tmp / "font.docx"
        export_to_docx(self.store, "proj-a", self.task_id, "result-be09", "strict", save_path)
        doc = Document(str(save_path))
        cell = doc.tables[1].rows[1].cells[0]
        run = cell.paragraphs[0].runs[0]
        self.assertEqual(run.font.name, "Times New Roman")
        rpr = run._element.find(qn("w:rPr"))
        rfonts = rpr.find(qn("w:rFonts"))
        self.assertIsNotNone(rfonts)
        self.assertEqual(rfonts.get(qn("w:eastAsia")), "宋体")

    def test_landscape_page(self):
        """A4 横向页面（七列可打印）。"""
        save_path = self.tmp / "layout.docx"
        export_to_docx(self.store, "proj-a", self.task_id, "result-be09", "strict", save_path)
        doc = Document(str(save_path))
        section = doc.sections[0]
        # 横向：宽 > 高
        self.assertGreater(section.page_width, section.page_height)

    def test_footer_page_number_field(self):
        """页脚含 PAGE 域（清单自身页码，与稿件页码区分）。"""
        save_path = self.tmp / "footer.docx"
        export_to_docx(self.store, "proj-a", self.task_id, "result-be09", "strict", save_path)
        doc = Document(str(save_path))
        footer = doc.sections[0].footer
        xml = footer._element.xml
        self.assertIn("PAGE", xml)

    def test_source_page_numbers_in_content(self):
        """原文位置列含稿件页码（第X页），与清单页脚页码区分。"""
        save_path = self.tmp / "loc.docx"
        export_to_docx(self.store, "proj-a", self.task_id, "result-be09", "strict", save_path)
        doc = Document(str(save_path))
        # 01 号 source: pageNo=1, lineNo=1
        loc_text = doc.tables[1].rows[1].cells[3].text
        self.assertIn("第1页", loc_text)
        self.assertIn("第1行", loc_text)


class SaveProtectionTestCase(_ExportFixtureMixin, unittest.TestCase):
    """8. 保存保护（复用 BE08 逻辑）。"""

    def setUp(self):
        self._setup_fixture()

    def tearDown(self):
        self._teardown_fixture()

    def test_snapshot_path_rejected(self):
        """导出目标路径在快照区时拒绝。"""
        snapshots_dir = self.store.snapshots_dir("proj-a")
        bad_path = snapshots_dir / "evil.docx"
        with self.assertRaises(ApiError) as ctx:
            export_to_docx(
                self.store, "proj-a", self.task_id, "result-be09", "strict", bad_path
            )
        self.assertIn("快照区", ctx.exception.message)
        self.assertFalse(bad_path.exists())

    def test_write_failure_preserves_result(self):
        """写入失败抛 ApiError，清单保留可重试（结果文件未被修改）。"""
        result_path = self.store.results_dir("proj-a") / "result-be09.json"
        mtime_before = result_path.stat().st_mtime
        # 目标路径的父级是一个文件，必然写入失败
        blocker = self.tmp / "blocker"
        blocker.write_text("I am a file, not a directory")
        bad_path = blocker / "sub" / "export.docx"
        with self.assertRaises(ApiError) as ctx:
            export_to_docx(
                self.store, "proj-a", self.task_id, "result-be09", "strict", bad_path
            )
        self.assertEqual(ctx.exception.code, "io_error")
        self.assertIn("清单已保留", ctx.exception.message)
        mtime_after = result_path.stat().st_mtime
        self.assertEqual(mtime_before, mtime_after)

    def test_failed_task_rejected(self):
        """failed 状态拒绝导出。"""
        tasks = self.store.load_tasks("proj-a")
        tasks[0]["status"] = STATUS_FAILED
        self.store.save_tasks("proj-a", tasks)
        save_path = self.tmp / "failed.docx"
        with self.assertRaises(ApiError) as ctx:
            export_to_docx(
                self.store, "proj-a", self.task_id, "result-be09", "strict", save_path
            )
        self.assertIn("failed", ctx.exception.message.lower())
        self.assertFalse(save_path.exists())

    def test_export_does_not_change_task_status(self):
        """导出动作不改任务状态。"""
        tasks_before = self.store.load_tasks("proj-a")
        save_path = self.tmp / "status.docx"
        export_to_docx(
            self.store, "proj-a", self.task_id, "result-be09", "strict", save_path
        )
        tasks_after = self.store.load_tasks("proj-a")
        self.assertEqual(tasks_before[0].get("status"), tasks_after[0].get("status"))

    def test_repeated_export_same_ids(self):
        """重复导出编号一致。"""
        id_sets = set()
        for i in range(3):
            save_path = self.tmp / f"repeat-{i}.docx"
            export_to_docx(
                self.store, "proj-a", self.task_id, "result-be09", "strict", save_path
            )
            doc = Document(str(save_path))
            ids = tuple(row.cells[0].text for row in doc.tables[1].rows[1:])
            id_sets.add(ids)
        self.assertEqual(len(id_sets), 1)
        self.assertEqual(list(id_sets)[0], ("01", "02", "03", "04", "05", "06"))

    def test_result_file_not_modified_by_export(self):
        """导出不修改结果文件。"""
        result_path = self.store.results_dir("proj-a") / "result-be09.json"
        mtime_before = result_path.stat().st_mtime
        export_to_docx(
            self.store, "proj-a", self.task_id, "result-be09", "strict",
            self.tmp / "side.docx",
        )
        self.assertEqual(mtime_before, result_path.stat().st_mtime)


class HTTPDocxExportTestCase(unittest.TestCase):
    """9. HTTP 路由 format=docx 分支。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="be09-http-")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "data")
        self.service = SnapshotService(self.store)
        self.result_service = ResultService(self.store)
        self.orchestrator = Orchestrator(self.store, result_service=self.result_service)
        self.service.create_project(project_id="proj-http", name="HTTP项目")

        src = make_pdf(self.tmp / "http-test.pdf")
        record, _ = self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-http", request_id="req-http", file_path=str(src)
        )
        self.task_id = record["taskId"]
        self.dv = record["documentVersion"]

        self.result_service.finalize(
            project_id="proj-http",
            document_version=self.dv,
            task_id=self.task_id,
            result_id="result-http-be09",
            findings=build_six_findings(),
            skip_anchor_check=True,
        )

        self.httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(self.service, self.orchestrator, result_service=self.result_service),
        )
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self._tmp.cleanup()

    def _post(self, path: str, body: dict) -> tuple[int, dict]:
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base}{path}",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read())

    def test_http_export_docx_success(self):
        """POST export format=docx 成功，文件存在且可被 python-docx 打开。"""
        save_path = str(self.tmp / "http-export.docx")
        status, body = self._post(
            f"/api/reviews/{self.task_id}/export",
            {
                "projectId": "proj-http",
                "resultId": "result-http-be09",
                "tier": "strict",
                "format": "docx",
                "savePath": save_path,
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "success")
        self.assertTrue(Path(body["path"]).exists())
        self.assertEqual(body["findingsCount"], 6)
        doc = Document(body["path"])
        self.assertEqual(len(doc.tables[1].rows), 7)  # 表头 + 6 数据行

    def test_http_export_docx_relaxed(self):
        """docx 导出 relaxed 档（2 条）。"""
        save_path = str(self.tmp / "http-export-relaxed.docx")
        status, body = self._post(
            f"/api/reviews/{self.task_id}/export",
            {
                "projectId": "proj-http",
                "resultId": "result-http-be09",
                "tier": "relaxed",
                "format": "docx",
                "savePath": save_path,
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["findingsCount"], 2)

    def test_http_export_docx_default_format_still_xlsx(self):
        """不传 format 时默认 xlsx（BE08 行为不变）。"""
        save_path = str(self.tmp / "http-export-default.xlsx")
        status, body = self._post(
            f"/api/reviews/{self.task_id}/export",
            {
                "projectId": "proj-http",
                "resultId": "result-http-be09",
                "tier": "strict",
                "savePath": save_path,
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(save_path.endswith(".xlsx"))
        self.assertTrue(Path(body["path"]).exists())

    def test_http_export_both_formats_same_ids(self):
        """同档双格式导出：编号一致。"""
        results = {}
        for fmt in ("xlsx", "docx"):
            save_path = str(self.tmp / f"http-both.{fmt}")
            status, body = self._post(
                f"/api/reviews/{self.task_id}/export",
                {
                    "projectId": "proj-http",
                    "resultId": "result-http-be09",
                    "tier": "standard",
                    "format": fmt,
                    "savePath": save_path,
                },
            )
            self.assertEqual(status, 200)
            self.assertEqual(body["findingsCount"], 5)
            results[fmt] = body["path"]

        # 双格式内容一致（编号、条数）
        doc = Document(results["docx"])
        docx_ids = [row.cells[0].text for row in doc.tables[1].rows[1:]]
        self.assertEqual(docx_ids, ["01", "02", "03", "04", "05"])

    def test_http_export_docx_missing_fields(self):
        """缺少 projectId/resultId/savePath 返回 400。"""
        base_body = {
            "projectId": "proj-http",
            "resultId": "result-http-be09",
            "tier": "strict",
            "format": "docx",
            "savePath": str(self.tmp / "missing.docx"),
        }
        for field in ("projectId", "resultId", "savePath"):
            body = {k: v for k, v in base_body.items() if k != field}
            status, resp = self._post(f"/api/reviews/{self.task_id}/export", body)
            self.assertEqual(status, 400, f"缺少 {field} 应返回 400")

    def test_http_export_docx_nonexistent_result(self):
        """不存在的 resultId 返回 404。"""
        status, body = self._post(
            f"/api/reviews/{self.task_id}/export",
            {
                "projectId": "proj-http",
                "resultId": "result-nonexistent",
                "tier": "strict",
                "format": "docx",
                "savePath": str(self.tmp / "404.docx"),
            },
        )
        self.assertEqual(status, 404)

    def test_http_export_unknown_format(self):
        """非 xlsx/docx 格式返回 400。"""
        status, body = self._post(
            f"/api/reviews/{self.task_id}/export",
            {
                "projectId": "proj-http",
                "resultId": "result-http-be09",
                "tier": "strict",
                "format": "pdf",
                "savePath": str(self.tmp / "unknown.pdf"),
            },
        )
        self.assertEqual(status, 400)
        self.assertIn("docx", body.get("error", {}).get("message", "").lower())


if __name__ == "__main__":
    unittest.main(verbosity=2)
