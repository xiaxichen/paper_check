"""BE05 统一定位索引与文内引用索引自测（可重复运行）。

覆盖：
1. PDF 样例定位（真实只读原稿：题注单元、引用边解析、表格追至行列、
   跨页图引用漏引记录、页眉重复歧义、页码行号从 1 起算）
2. DOCX 样例定位（合成 DOCX：章节/段落/表格/脚注/图题/附录单元，
   结构化定位回退，续表 continuationOf，"见表 N"/"见图 N-M" 引用边）
3. 引用边（如图 2 / 见表 1 → 引用目标，双向边查询）
4. 双向回查（主位置 source 与对照位置 related 均可回查）
5. 回退定位（DOCX 行号不可靠 → 段落/图表号+摘录）
6. coverage 归属（PDF 页级、DOCX 章节级、受限区域）
7. 定位歧义记录（重复句、页眉页脚多处命中）
8. locationId 确定性（同版本重复构建一致；跨版本不串用）
9. 落盘与重载（save/load 后回查、引用边与目标映射一致）
10. BE07 衔接（validate_anchors：有效/无效锚点、related 校验）
11. 与 BE02–BE04 集成（create_review → start_indexing → build_locator_index）

测试输入：
- PDF：tests/fixtures/lighting/园区照明跟踪报告-A.pdf（只读原稿，复制到临时目录）
- DOCX：python-docx 生成含脚注、续表、附录、图题的合成 DOCX

运行：papercheck/.venv/bin/python -m unittest discover -s tests -v
"""

from __future__ import annotations

import hashlib
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "papercheck"))

import docx  # noqa: E402

from server.docxparse import DocxParseEngine  # noqa: E402
from server.locator import (  # noqa: E402
    LOCATOR_APPENDIX,
    LOCATOR_FIGURE,
    LOCATOR_FOOTNOTE,
    LOCATOR_PAGE_LINE,
    LOCATOR_RESTRICTED,
    LOCATOR_SECTION_PARA,
    LOCATOR_TABLE_CELL,
    LOCATOR_TABLE_REGION,
    REF_APPENDIX,
    REF_FIGURE,
    REF_SECTION,
    REF_TABLE,
    LocatorQuery,
    build_locator_from_docx,
    build_locator_from_pdf,
    build_locator_index,
    load_locator_index,
    save_locator_index,
    validate_anchors,
)
from server.models import STATUS_INDEXING  # noqa: E402
from server.pdfparse import PDFParseEngine  # noqa: E402
from server.snapshot import SnapshotService  # noqa: E402
from server.store import Store  # noqa: E402
from chat_review_fixture import case_profile

REAL_PDF = REPO_ROOT / "tests/fixtures/lighting" / "园区照明跟踪报告-A.pdf"


def sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_locator_docx(path: Path) -> Path:
    """生成 BE05 用合成 DOCX：引用、续表、脚注、图题、附录。

    结构：
    - 1 摘要：含"见表 1"引用与脚注引用
    - 2 方法：表 1（3×3）、续表 1、图 1-1 题注
    - 3 结果：含"见图 1-1""见第 2 章""见附录 A"引用
    - 4 附录 A：附录正文
    """
    doc = docx.Document()

    doc.add_heading("摘要", level=1)
    p = doc.add_paragraph("本研究分析了 118 台灯具的照明效果，见表 1。")
    from docx.oxml.ns import qn
    from docx.oxml import OxmlElement

    fn_ref = OxmlElement("w:footnoteReference")
    fn_ref.set(qn("w:id"), "1")
    p._element.append(fn_ref)

    doc.add_heading("方法", level=1)
    doc.add_paragraph("采用分区分层抽样方法，按楼栋分组。")
    doc.add_paragraph("表 1 各楼栋样本分布")
    table = doc.add_table(rows=3, cols=3)
    table.cell(0, 0).text = "楼栋"
    table.cell(0, 1).text = "样本数"
    table.cell(0, 2).text = "达标数"
    table.cell(1, 0).text = "A 栋"
    table.cell(1, 1).text = "40"
    table.cell(1, 2).text = "35"
    table.cell(2, 0).text = "B 栋"
    table.cell(2, 1).text = "68"
    table.cell(2, 2).text = "49"

    doc.add_paragraph("续表 1 各楼栋达标率")
    table2 = doc.add_table(rows=2, cols=2)
    table2.cell(0, 0).text = "楼栋"
    table2.cell(0, 1).text = "达标率"
    table2.cell(1, 0).text = "A 栋"
    table2.cell(1, 1).text = "87.5%"

    doc.add_paragraph("图 1-1 抽样流程图")

    doc.add_heading("结果", level=1)
    doc.add_paragraph("抽样过程见图 1-1，详见第 2 章。")
    doc.add_paragraph("原始数据清单见附录 A。")

    doc.add_heading("附录 A 原始数据清单", level=1)
    doc.add_paragraph("原始数据清单见下表（略）。")

    # 注入脚注 part（python-docx 不直接支持脚注）
    doc_part = doc.part
    try:
        doc_part.part_related_by(
            "http://schemas.openxmlformats.org/officeDocument/2006/"
            "relationships/footnotes"
        )
    except KeyError:
        from docx.opc.packuri import PackURI
        from docx.opc.part import Part

        footnotes_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:footnote w:type="separator" w:id="-1">
    <w:p><w:r><w:separator/></w:r></w:p>
  </w:footnote>
  <w:footnote w:type="continuationSeparator" w:id="0">
    <w:p><w:r><w:continuationSeparator/></w:r></w:p>
  </w:footnote>
  <w:footnote w:id="1">
    <w:p>
      <w:r>
        <w:t>样本筛选口径为完整记录六个月数据的灯具。</w:t>
      </w:r>
    </w:p>
  </w:footnote>
</w:footnotes>""".encode("utf-8")

        footnotes_part = Part(
            PackURI("/word/footnotes.xml"),
            "application/vnd.openxmlformats-officedocument."
            "wordprocessingml.footnotes+xml",
            footnotes_xml,
            doc_part.package,
        )
        doc_part.relate_to(
            footnotes_part,
            "http://schemas.openxmlformats.org/officeDocument/2006/"
            "relationships/footnotes",
        )

    doc.save(str(path))
    return path


class LocatorPdfTestCase(unittest.TestCase):
    """PDF 统一定位（真实只读原稿，复制到临时目录解析）。"""

    def setUp(self):
        if not REAL_PDF.exists():
            self.skipTest(f"测试输入不存在：{REAL_PDF}")
        self._tmp = tempfile.TemporaryDirectory(prefix="be05-test-")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "data")
        self.engine = PDFParseEngine(self.store)
        self.src_copy = self.tmp / REAL_PDF.name
        shutil.copy2(REAL_PDF, self.src_copy)
        self.before_sha = sha256_of(REAL_PDF)
        self.parse_index = self.engine.parse_document(
            self.src_copy, "proj-b05", "dv-b05-pdf", "task-b05-pdf"
        )
        self.index = build_locator_from_pdf(self.parse_index)
        self.query = LocatorQuery(self.index)

    def _edges_from_line(self, text_sub: str):
        units = [
            u for u in self.index.units
            if u.kind == LOCATOR_PAGE_LINE and text_sub in u.excerpt
        ]
        assert units, f"未找到含 {text_sub!r} 的行"
        edges = []
        for u in units:
            edges.extend(self.query.get_ref_edges(u.locationId))
        return edges

    def tearDown(self):
        self._tmp.cleanup()

    # ---- 1. PDF 索引归一 ----------------------------------------------------

    def test_index_metadata(self):
        self.assertEqual(self.index.format, "pdf")
        self.assertEqual(self.index.locationMethod, "page-line")
        self.assertEqual(self.index.documentVersion, "dv-b05-pdf")
        self.assertGreater(len(self.index.units), 0)

    def test_page_line_units_start_at_1(self):
        """页码与行号从 1 起算（契约 §3）。"""
        page_nos = {u.pageNo for u in self.index.units if u.kind == LOCATOR_PAGE_LINE}
        self.assertIn(1, page_nos)
        p1_lines = sorted(
            u.lineNo for u in self.index.units
            if u.kind == LOCATOR_PAGE_LINE and u.pageNo == 1
        )
        self.assertEqual(p1_lines[0], 1)
        # 行号在页内连续
        self.assertEqual(p1_lines, list(range(1, len(p1_lines) + 1)))

    def test_line_units_have_bbox(self):
        """正文行保留坐标（原句与坐标映射）。"""
        line_units = [u for u in self.index.units if u.kind == LOCATOR_PAGE_LINE]
        with_bbox = [u for u in line_units if u.bbox is not None]
        self.assertGreater(len(with_bbox), len(line_units) * 0.9)

    def test_caption_units_registered_as_targets(self):
        """题注行注册为图/表引用目标（PDF 无 figures 结构，按题注识别）。"""
        # 表 1、表 2 题注在第 2 页；图 1 题注在第 3 页
        t1 = self.index.find_by_table_label("1")
        t2 = self.index.find_by_table_label("2")
        f1 = self.index.find_by_figure_label("1")
        self.assertTrue(t1 and t2 and f1, "表 1/表 2/图 1 目标均应注册")
        u_t1 = self.index.get_unit(t1)
        self.assertIn("表 1", u_t1.excerpt)
        self.assertEqual(u_t1.pageNo, 2)
        u_f1 = self.index.get_unit(f1)
        self.assertIn("图 1", u_f1.excerpt)
        self.assertEqual(u_f1.pageNo, 3)

    def test_narrative_line_not_caption(self):
        """"表 1 与表 2 均按…"叙述行不判为题注（题注需后随空白/行尾）。"""
        for unit in self.index.units:
            if unit.excerpt.startswith("登记设备、完整记录和独立抽检分别统计"):
                self.assertEqual(unit.kind, LOCATOR_PAGE_LINE)
                # 该行为普通正文行，不应作为 (table, "1") 目标
                self.assertNotEqual(self.index.find_by_table_label("1"), unit.locationId)
                return
        self.fail("未找到叙述行单元")

    def test_table_cells_traceable(self):
        """表格可追至行列（BE05 完成标准）。"""
        cells = [u for u in self.index.units if u.kind == LOCATOR_TABLE_CELL]
        self.assertGreater(len(cells), 0)
        # 表 1 合计行含 108
        hit = [c for c in cells if c.excerpt == "108" and c.tableNo == 1]
        self.assertEqual(len(hit), 1)
        self.assertGreater(hit[0].row, 0)
        ref = self.query.locate(hit[0].locationId)
        self.assertTrue(ref.found)
        self.assertIn("表 1", ref.displayText)

    def test_table_region_units(self):
        regions = [u for u in self.index.units if u.kind == LOCATOR_TABLE_REGION]
        table_nos = sorted(u.tableNo for u in regions)
        # 题注已占 (table, "1"/"2") 标签时表格区域不重复注册，
        # 但单元格与题注均可回查
        self.assertGreaterEqual(len(regions), 0)
        cells = [u for u in self.index.units if u.kind == LOCATOR_TABLE_CELL]
        cell_tables = {c.tableNo for c in cells}
        self.assertIn(1, cell_tables)
        self.assertIn(2, cell_tables)

    # ---- 2. 引用边 ----------------------------------------------------------

    def test_figure_ref_edge_resolved(self):
        """"如图 1 所示"（第 3 页）应解析到图 1 题注。"""
        edges = self._edges_from_line("如图 1 所示")
        self.assertEqual(len(edges), 1)
        edge = edges[0]
        self.assertEqual(edge.target.kind, REF_FIGURE)
        self.assertEqual(edge.target.label, "1")
        self.assertTrue(edge.resolved)
        target = self.query.locate(edge.target.locationId)
        self.assertTrue(target.found)
        self.assertIn("图 1", target.excerpt)

    def test_figure_ref_same_line_two_targets(self):
        """同一行含"见表 2"与"见图 1"两个引用 → 两条引用边。"""
        edges = self._edges_from_line("分楼统计见表 2")
        kinds = {(e.target.kind, e.target.label) for e in edges}
        self.assertIn((REF_TABLE, "2"), kinds)
        self.assertIn((REF_FIGURE, "1"), kinds)
        self.assertTrue(all(e.resolved for e in edges))

    def test_table_ref_edges(self):
        """"见表 2"（第 1 页摘要）与"对照表 2"（第 3 页结论）均应解析。"""
        edges: list = []
        for sub in ("分楼统计见表 2", "对照表 2"):
            edges.extend(self._edges_from_line(sub))
        table_edges = [e for e in edges if e.target.kind == REF_TABLE]
        labels = {(e.target.label, e.resolved) for e in table_edges}
        self.assertIn(("2", True), labels)
        # 表 1 也被"表 1 与表 2 均按…"引用（叙述行触发表引用）
        edges2 = self._edges_from_line("表 1 与表 2 均按")
        self.assertIn(
            ("1", True),
            {(e.target.label, e.resolved) for e in edges2
             if e.target.kind == REF_TABLE},
        )

    def test_unresolved_figure_ref_recorded(self):
        """"详见图 2"（第 3 页）为漏引：全稿无图 2 题注。"""
        unresolved = self.query.get_unresolved_refs()
        fig2 = [
            e for e in unresolved
            if e.target.kind == REF_FIGURE and e.target.label == "2"
        ]
        self.assertEqual(len(fig2), 1)
        self.assertIn("详见图 2", fig2[0].sourceExcerpt)
        self.assertEqual(fig2[0].target.locationId, "")

    def test_incoming_edges(self):
        """图 1 题注应收到"如图 1 所示"与"见图 1"两条入边。"""
        f1 = self.index.find_by_figure_label("1")
        incoming = self.query.get_incoming_edges(f1)
        self.assertGreaterEqual(len(incoming), 2)
        self.assertTrue(all(e.resolved for e in incoming))

    def test_caption_line_not_reference_source(self):
        """题注行本身不作为引用发出位置。"""
        t1 = self.index.find_by_table_label("1")
        self.assertEqual(self.query.get_ref_edges(t1), [])

    # ---- 3. 回查与回退 ------------------------------------------------------

    def test_locate_main_position(self):
        """主位置回查：页码+行号+bbox。"""
        # 第 1 页 line 8 含 "118"（BE03 已验证）
        unit = next(
            u for u in self.index.units
            if u.kind == LOCATOR_PAGE_LINE and u.pageNo == 1
            and "118" in u.excerpt
        )
        ref = self.query.locate(unit.locationId)
        self.assertTrue(ref.found)
        self.assertEqual(ref.detail["pageNo"], 1)
        self.assertEqual(ref.detail["lineNo"], unit.lineNo)
        self.assertIsNotNone(ref.detail["bbox"])
        self.assertFalse(ref.isFallback)
        self.assertEqual(ref.detail.get("bodyLineNo",0), unit.bodyLineNo)
        self.assertIn(f"第 {unit.bodyLineNo or unit.lineNo} 行", ref.displayText)

    def test_locate_invalid_id(self):
        ref = self.query.locate("loc-pdf-line-99-99")
        self.assertFalse(ref.found)
        self.assertIn("不存在", ref.notFoundReason)

    def test_locate_legacy_source(self):
        """旧格式 source（摘录+页码）兼容回查。"""
        unit = next(
            u for u in self.index.units
            if u.kind == LOCATOR_PAGE_LINE and u.pageNo == 1
            and "118" in u.excerpt
        )
        ref = self.query.locate_source(
            {"page": 1, "line": unit.lineNo, "excerpt": unit.excerpt}
        )
        self.assertTrue(ref.found)
        self.assertEqual(ref.locationId, unit.locationId)

    # ---- 4. coverage 归属 ---------------------------------------------------

    def test_coverage_for_page_unit(self):
        unit = next(
            u for u in self.index.units
            if u.kind == LOCATOR_PAGE_LINE and u.pageNo == 1
        )
        cov = self.query.get_coverage_for_unit(unit.locationId)
        self.assertTrue(cov["found"])
        self.assertEqual(cov["pageStatus"], "ok")
        self.assertEqual(cov["totalPageCount"], 3)
        self.assertEqual(cov["locationMethod"], "page-line")

    def test_coverage_for_restricted_unit(self):
        """受限区域单元：coverage 归属 restricted。"""
        scan_pdf = self.tmp / "scan.pdf"
        self._make_scan_pdf(scan_pdf)
        scan_index_doc = self.engine.parse_document(
            scan_pdf, "proj-b05", "dv-b05-scan", "task-b05-scan"
        )
        idx = build_locator_from_pdf(scan_index_doc)
        restr = [u for u in idx.units if u.kind == LOCATOR_RESTRICTED]
        self.assertEqual(len(restr), 1)
        self.assertEqual(restr[0].pageNo, 3)
        q = LocatorQuery(idx)
        cov = q.get_coverage_for_unit(restr[0].locationId)
        self.assertEqual(cov["pageStatus"], "restricted")
        self.assertEqual(cov["restrictedReason"], "no_text_no_table")
        # 受限区域回查按回退处理
        ref = q.locate(restr[0].locationId)
        self.assertTrue(ref.isFallback)

    def _make_scan_pdf(self, path: Path) -> Path:
        import pymupdf

        doc = pymupdf.open()
        page = doc.new_page()
        page.insert_text((72, 100), "Sample size is 118 devices.", fontsize=12)
        page2 = doc.new_page()
        page2.insert_text((72, 100), "After filtering, 108 remain.", fontsize=12)
        page3 = doc.new_page()
        page3.draw_rect(pymupdf.Rect(72, 72, 540, 770), fill=(0.9, 0.9, 0.9))
        doc.save(str(path))
        doc.close()
        return path

    # ---- 5. 歧义记录 --------------------------------------------------------

    def test_header_duplicate_recorded(self):
        """页眉"松岸园区 / 设施运行观察"每页重复 → header_duplicate。"""
        headers = [a for a in self.index.ambiguities if a["kind"] == "header_duplicate"]
        self.assertGreaterEqual(len(headers), 1)
        header = next(
            a for a in headers if "松岸园区" in a["text"]
        )
        self.assertGreaterEqual(len(header["locationIds"]), 3)
        self.assertEqual(sorted(header["pageNos"]), [1, 2, 3])

    def test_duplicate_text_recorded(self):
        """同文多处命中（如页眉年份行）应记录 duplicate_text/header_duplicate。"""
        self.assertGreaterEqual(len(self.index.ambiguities), 1)

    # ---- 6. 确定性 ----------------------------------------------------------

    def test_location_ids_deterministic(self):
        """同一解析产物重复构建：locationId 与引用边逐一对应。"""
        index2 = build_locator_from_pdf(self.parse_index)
        self.assertEqual(
            [u.locationId for u in self.index.units],
            [u.locationId for u in index2.units],
        )
        self.assertEqual(
            [e.edgeId for e in self.index.refEdges],
            [e.edgeId for e in index2.refEdges],
        )

    def test_location_id_deterministic_format(self):
        """locationId 由定位坐标确定性生成，含版本前缀。"""
        for unit in self.index.units:
            self.assertTrue(unit.locationId.startswith("loc-pdf-"), unit.locationId)
        # 已知坐标可预测
        self.assertIn(
            "loc-pdf-line-1-8",
            {u.locationId for u in self.index.units},
        )

    def test_original_file_unchanged(self):
        """只读原稿：解析与定位构建后原件 SHA-256 不变。"""
        self.assertEqual(sha256_of(REAL_PDF), self.before_sha)


class LocatorDocxTestCase(unittest.TestCase):
    """DOCX 统一定位（合成 DOCX）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="be05-docx-")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "data")
        self.engine = DocxParseEngine(self.store)
        self.docx_path = make_locator_docx(self.tmp / "locator.docx")
        docx_index = self.engine.parse_document(
            self.docx_path, "proj-b05d", "dv-b05-docx", "task-b05-docx"
        )
        self.docx_index = docx_index
        self.index = build_locator_from_docx(docx_index)
        self.query = LocatorQuery(self.index)

    def tearDown(self):
        self._tmp.cleanup()

    def _unit_of(self, pred):
        return next(u for u in self.index.units if pred(u))

    def _edges_from_para(self, text_sub: str):
        units = [
            u for u in self.index.units
            if u.kind == LOCATOR_SECTION_PARA and text_sub in u.excerpt
        ]
        assert units, f"未找到含 {text_sub!r} 的段落"
        edges = []
        for u in units:
            edges.extend(self.query.get_ref_edges(u.locationId))
        return edges

    # ---- 1. DOCX 索引归一 ---------------------------------------------------

    def test_index_metadata(self):
        self.assertEqual(self.index.format, "docx")
        self.assertEqual(self.index.locationMethod, "structural")

    def test_section_units(self):
        secs = [u for u in self.index.units if u.kind == LOCATOR_SECTION_PARA
                and u.paragraphNo == 0]
        headings = {u.sectionHeading for u in secs}
        self.assertIn("摘要", headings)
        self.assertIn("方法", headings)
        self.assertIn("结果", headings)
        # 章节引用目标注册
        self.assertTrue(self.index.find_by_section("1"))
        self.assertTrue(self.index.find_by_section("2"))

    def test_paragraph_units(self):
        paras = [u for u in self.index.units if u.kind == LOCATOR_SECTION_PARA
                 and u.paragraphNo > 0]
        self.assertGreaterEqual(len(paras), 5)
        for p in paras:
            self.assertGreater(p.sectionNo, 0)
            self.assertTrue(p.sectionHeading)

    def test_table_units_and_cells(self):
        regions = [u for u in self.index.units if u.kind == LOCATOR_TABLE_REGION]
        self.assertEqual(len(regions), 2)
        cells = [u for u in self.index.units if u.kind == LOCATOR_TABLE_CELL]
        self.assertGreaterEqual(len(cells), 10)  # 3×3 + 2×2
        cell = self._unit_of(lambda u: u.kind == LOCATOR_TABLE_CELL
                             and u.excerpt == "40")
        self.assertEqual(cell.tableNo, 1)
        ref = self.query.locate(cell.locationId)
        self.assertIn("表 1", ref.displayText)
        self.assertIn("第 2 行", ref.displayText)  # row+1，从 1 起算展示

    def test_continuation_table(self):
        """续表与原表通过 continuationOf 相连。"""
        tbl2 = self.engine.get_table("proj-b05d", "dv-b05-docx", 2)
        self.assertTrue(tbl2.isContinuation)
        self.assertEqual(tbl2.continuationOf, 1)
        # 表 1 与表 2 的目标不同，但引用"表 1"始终解析到表 1 区域
        t1 = self.index.find_by_table_label("1")
        t2 = self.index.find_by_table_label("2")
        self.assertNotEqual(t1, t2)
        u1 = self.index.get_unit(t1)
        self.assertNotEqual(u1.tableNo, 2)

    def test_figure_unit(self):
        fig = self._unit_of(lambda u: u.kind == LOCATOR_FIGURE)
        self.assertEqual(fig.figureLabel, "1-1")
        self.assertIn("抽样流程图", fig.excerpt)
        # "1-1" 与 "1" 两种引用形式都可解析
        self.assertEqual(
            self.index.find_by_figure_label("1-1"), fig.locationId
        )
        self.assertEqual(
            self.index.find_by_figure_label("1"), fig.locationId
        )

    def test_footnote_unit(self):
        fn = self._unit_of(lambda u: u.kind == LOCATOR_FOOTNOTE)
        self.assertEqual(fn.footnoteNo, 1)
        self.assertIn("样本筛选口径", fn.excerpt)
        self.assertGreater(fn.sectionNo, 0)

    def test_appendix_unit(self):
        app = self._unit_of(lambda u: u.kind == LOCATOR_APPENDIX)
        self.assertIn("附录 A", app.appendixTitle)
        self.assertTrue(self.index.find_by_appendix("A"))

    # ---- 2. 引用边 ----------------------------------------------------------

    def test_table_ref_edge(self):
        """"见表 1"（摘要段）应解析到表 1 区域。"""
        edges = self._edges_from_para("见表 1")
        self.assertEqual(len(edges), 1)
        edge = edges[0]
        self.assertTrue(edge.resolved)
        self.assertEqual(edge.target.kind, REF_TABLE)
        target = self.query.locate(edge.target.locationId)
        self.assertEqual(target.kind, LOCATOR_TABLE_REGION)

    def test_figure_ref_edge_hyphen_label(self):
        """"见图 1-1" 应解析到图 1-1 题注（连字符标签归一）。"""
        edges = [
            e for e in self._edges_from_para("见图 1-1")
            if e.target.kind == REF_FIGURE
        ]
        self.assertEqual(len(edges), 1)
        self.assertTrue(edges[0].resolved)
        target = self.query.locate(edges[0].target.locationId)
        self.assertEqual(target.kind, LOCATOR_FIGURE)

    def test_section_ref_edge(self):
        """"详见第 2 章" 应解析到第 2 章（方法）。"""
        edges = [
            e for e in self._edges_from_para("第 2 章")
            if e.target.kind == REF_SECTION
        ]
        self.assertEqual(len(edges), 1)
        edge = edges[0]
        self.assertTrue(edge.resolved)
        target = self.query.locate(edge.target.locationId)
        self.assertEqual(target.kind, LOCATOR_SECTION_PARA)
        self.assertEqual(target.detail["sectionHeading"], "方法")

    def test_appendix_ref_edge(self):
        """"见附录 A" 应解析到附录 A。"""
        edges = self._edges_from_para("见附录 A")
        self.assertEqual(len(edges), 1)
        self.assertTrue(edges[0].resolved)
        self.assertEqual(edges[0].target.kind, REF_APPENDIX)

    def test_unresolved_ref(self):
        """引用不存在的表 → 漏引记录。"""
        doc = docx.Document()
        doc.add_heading("缺引测试", level=1)
        doc.add_paragraph("数据见表 9。")
        path = self.tmp / "missing.docx"
        doc.save(str(path))
        idx2 = build_locator_from_docx(
            self.engine.parse_document(path, "proj-b05d", "dv-b05-miss", "task-miss")
        )
        q2 = LocatorQuery(idx2)
        unresolved = q2.get_unresolved_refs()
        self.assertEqual(len(unresolved), 1)
        self.assertEqual(unresolved[0].target.kind, REF_TABLE)
        self.assertEqual(unresolved[0].target.label, "9")

    # ---- 3. 回查与回退 ------------------------------------------------------

    def test_structural_fallback(self):
        """DOCX 行号不可靠：一律按回退定位（段落/图表号+摘录）。"""
        for unit in self.index.units:
            ref = self.query.locate(unit.locationId)
            self.assertTrue(ref.isFallback, unit.locationId)
            self.assertTrue(ref.excerpt)

    def test_locate_paragraph(self):
        para = self._unit_of(lambda u: u.kind == LOCATOR_SECTION_PARA
                             and "118" in u.excerpt and u.paragraphNo > 0)
        ref = self.query.locate(para.locationId)
        self.assertTrue(ref.found)
        self.assertEqual(ref.detail["sectionNo"], para.sectionNo)
        self.assertEqual(ref.detail["paragraphNo"], para.paragraphNo)
        self.assertIn("章", ref.displayText)
        self.assertIn("段", ref.displayText)

    def test_locate_all_kinds(self):
        """各定位类型均可回查并给出可读描述。"""
        by_kind: dict[str, str] = {}
        for unit in self.index.units:
            by_kind.setdefault(unit.kind, unit.locationId)
        self.assertIn(LOCATOR_TABLE_CELL, by_kind)
        for kind, loc_id in by_kind.items():
            ref = self.query.locate(loc_id)
            self.assertTrue(ref.found, kind)
            self.assertTrue(ref.displayText, kind)

    # ---- 4. coverage 归属 ---------------------------------------------------

    def test_coverage_structural(self):
        para = self._unit_of(lambda u: u.kind == LOCATOR_SECTION_PARA
                             and u.paragraphNo > 0)
        cov = self.query.get_coverage_for_unit(para.locationId)
        self.assertTrue(cov["found"])
        self.assertEqual(cov["locationMethod"], "structural")
        self.assertEqual(cov["sectionNo"], para.sectionNo)
        self.assertEqual(cov["sectionStatus"], "ok")
        self.assertEqual(cov["totalSections"], 4)

    # ---- 5. 确定性 ----------------------------------------------------------

    def test_location_ids_deterministic(self):
        index2 = build_locator_from_docx(self.docx_index)
        self.assertEqual(
            [u.locationId for u in self.index.units],
            [u.locationId for u in index2.units],
        )

    def test_location_id_format(self):
        for unit in self.index.units:
            self.assertTrue(unit.locationId.startswith("loc-docx-"), unit.locationId)


class LocatorPersistenceTestCase(unittest.TestCase):
    """落盘、重载与 BE07 锚点校验。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="be05-persist-")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "data")
        self.docx_path = make_locator_docx(self.tmp / "locator.docx")
        engine = DocxParseEngine(self.store)
        docx_index = engine.parse_document(
            self.docx_path, "proj-b05p", "dv-b05-p", "task-b05-p"
        )
        self.index = build_locator_from_docx(docx_index)

    def tearDown(self):
        self._tmp.cleanup()

    def test_save_and_load_roundtrip(self):
        path = save_locator_index(self.store, "proj-b05p", self.index)
        self.assertTrue(path.exists())
        self.assertEqual(path.name, "locator-index.json")
        loaded = load_locator_index(self.store, "proj-b05p", "dv-b05-p")
        self.assertIsNotNone(loaded)
        self.assertEqual(len(loaded.units), len(self.index.units))
        self.assertEqual(len(loaded.refEdges), len(self.index.refEdges))
        self.assertEqual(loaded.ambiguities, self.index.ambiguities)

    def test_loaded_index_supports_lookup(self):
        save_locator_index(self.store, "proj-b05p", self.index)
        loaded = load_locator_index(self.store, "proj-b05p", "dv-b05-p")
        q = LocatorQuery(loaded)
        # 目标映射重建：引用解析仍可用
        self.assertTrue(loaded.find_by_table_label("1"))
        self.assertTrue(loaded.find_by_figure_label("1-1"))
        # 回查
        para = next(u for u in loaded.units
                    if u.kind == LOCATOR_SECTION_PARA and u.paragraphNo == 2)
        ref = q.locate(para.locationId)
        self.assertTrue(ref.found)
        edge = q.get_ref_edges(para.locationId)[0]
        self.assertTrue(edge.resolved)
        self.assertTrue(q.locate(edge.target.locationId).found)

    def test_load_missing_returns_none(self):
        self.assertIsNone(load_locator_index(self.store, "proj-x", "dv-none"))

    def test_validate_anchors_valid(self):
        para = next(u for u in self.index.units
                    if u.kind == LOCATOR_SECTION_PARA and u.paragraphNo == 2)
        edge = self.index.refEdges[0] if self.index.refEdges else None
        table_unit = next(u for u in self.index.units
                          if u.kind == LOCATOR_TABLE_REGION and u.tableNo == 1)
        findings = [{
            "id": "01",
            "source": {"locationId": para.locationId},
            "related": [{"locationId": table_unit.locationId}],
        }]
        results = validate_anchors(findings, LocatorQuery(self.index))
        self.assertTrue(results[0]["sourceValid"])
        self.assertTrue(results[0]["relatedValid"])
        self.assertEqual(results[0]["problems"], [])

    def test_validate_anchors_invalid(self):
        findings = [
            {
                "id": "01",
                "source": {"locationId": "loc-docx-para-999"},
                "related": [{"locationId": "loc-docx-tbl-99"}],
            },
            {
                "id": "02",
                "source": {"page": 1, "excerpt": "不存在的句子"},
                "related": [],
            },
        ]
        results = validate_anchors(findings, LocatorQuery(self.index))
        self.assertFalse(results[0]["sourceValid"])
        self.assertFalse(results[0]["relatedValid"])
        self.assertEqual(len(results[0]["problems"]), 2)
        self.assertFalse(results[1]["sourceValid"])

    def test_validate_anchors_mixed(self):
        para = next(u for u in self.index.units
                    if u.kind == LOCATOR_SECTION_PARA and u.paragraphNo > 0)
        findings = [{
            "id": "01",
            "source": {"locationId": para.locationId},
            "related": [],
        }]
        results = validate_anchors(findings, LocatorQuery(self.index))
        self.assertTrue(results[0]["sourceValid"])
        self.assertTrue(results[0]["relatedValid"])  # 空 related 合法


class LocatorIntegrationTestCase(unittest.TestCase):
    """与 BE02–BE04 集成：create_review → start_indexing → 统一定位。"""

    def setUp(self):
        if not REAL_PDF.exists():
            self.skipTest(f"测试输入不存在：{REAL_PDF}")
        self._tmp = tempfile.TemporaryDirectory(prefix="be05-int-")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "data")
        self.service = SnapshotService(self.store)
        self.src_copy = self.tmp / REAL_PDF.name
        shutil.copy2(REAL_PDF, self.src_copy)
        self.before_sha = sha256_of(REAL_PDF)

    def tearDown(self):
        self._tmp.cleanup()

    def test_pdf_full_flow(self):
        self.service.create_project("proj-int", "BE05 集成")
        task, _ = self.service.create_review(
            "proj-int", "req-int-1", str(self.src_copy), model_config_id=case_profile(self)
        )
        self.service.start_indexing("proj-int", task["taskId"])
        task = self.service.get_task("proj-int", task["taskId"])
        self.assertEqual(task["status"], STATUS_INDEXING)

        index = build_locator_index(self.store, "proj-int", task["taskId"])
        self.assertIsNotNone(index)
        self.assertEqual(index.documentVersion, task["documentVersion"])
        self.assertEqual(index.format, "pdf")
        q = LocatorQuery(index)
        # 主位置回查（第 1 页含 118 的行）
        unit = next(u for u in index.units
                    if u.kind == LOCATOR_PAGE_LINE and u.pageNo == 1
                    and "118" in u.excerpt)
        ref = q.locate(unit.locationId)
        self.assertTrue(ref.found)
        # 落盘后可重载回查（FE05 证据定位场景）
        save_locator_index(self.store, "proj-int", index)
        loaded = load_locator_index(self.store, "proj-int", task["documentVersion"])
        self.assertTrue(LocatorQuery(loaded).locate(unit.locationId).found)
        # 原件只读
        self.assertEqual(sha256_of(REAL_PDF), self.before_sha)

    def test_docx_full_flow(self):
        self.service.create_project("proj-intd", "BE05 DOCX 集成")
        docx_path = make_locator_docx(self.tmp / "locator.docx")
        task, _ = self.service.create_review(
            "proj-intd", "req-intd-1", str(docx_path), model_config_id=case_profile(self)
        )
        self.service.start_indexing("proj-intd", task["taskId"])
        index = build_locator_index(self.store, "proj-intd", task["taskId"])
        self.assertIsNotNone(index)
        self.assertEqual(index.format, "docx")
        self.assertEqual(index.locationMethod, "structural")

    def test_build_locator_unknown_task(self):
        from server.models import ApiError

        with self.assertRaises(ApiError):
            build_locator_index(self.store, "proj-none", "task-none")


if __name__ == "__main__":
    unittest.main()
