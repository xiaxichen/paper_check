"""BE04 DOCX 深度解析与固定预览自测（可重复运行）。

覆盖：
1. 快照深度结构校验（魔数 + python-docx 可打开）
2. 章节结构提取（Heading 样式 → 章节层级）
3. 段落提取（段落号从 1 起算，含章节归属）
4. 表格提取（含续表识别：续表标记 → isContinuation）
5. 脚注提取（读底层 XML，TL02 RK5）
6. 图题提取（FIGURE_PATTERN 匹配）
7. 附录提取（APPENDIX_PATTERN 匹配）
8. 原件 SHA-256 前后不变（只读快照，不写原件）
9. 固定预览复用（同快照 SHA-256 复用索引）
10. 与 PDF 索引同构（顶层字段对齐）
11. SnapshotService 集成（DOCX 任务 queued→indexing 触发 BE04 解析）
12. 版式变化：同名修订稿创建新 documentVersion

测试输入：用 python-docx 生成含脚注、续表、附录、图题的合成 DOCX。
另用最小 DOCX 验证解析链路。

运行：papercheck/.venv/bin/python -m unittest discover -s tests -v
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "papercheck"))

import docx  # noqa: E402
from docx.shared import Pt  # noqa: E402

from server.docxparse import (  # noqa: E402
    DocxParseEngine,
    DocxParseIndex,
    index_docx,
)
from server.models import ApiError, ErrorCode, STATUS_INDEXING, STATUS_QUEUED  # noqa: E402
from server.snapshot import SnapshotService  # noqa: E402
from server.store import Store  # noqa: E402
from chat_review_fixture import case_profile


def sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_synthetic_docx(path: Path) -> Path:
    """生成含脚注、续表、附录、图题的合成 DOCX。

    结构：
    - Heading 1: 摘要
      - 正文段落（含脚注引用）
    - Heading 1: 方法
      - 正文段落
      - 表 1 数据（3×3）
      - 续表（标记为"续表 1"）
      - 图 1-1 题注
    - Heading 1: 结果
      - 正文段落（含 "118"、"108" 等关键数字）
    - Heading 1: 附录 A
      - 附录正文
    """
    doc = docx.Document()

    # ---- 章节 1：摘要 ----
    doc.add_heading("摘要", level=1)
    p1 = doc.add_paragraph("本研究分析了 118 台灯具的照明效果。")
    # 注意：python-docx 不直接支持脚注，需手动插入 XML
    # 这里用简化方式：在段落末尾添加脚注引用标记
    from docx.oxml.ns import qn
    from docx.oxml import OxmlElement

    # 创建脚注引用
    fn_ref = OxmlElement("w:footnoteReference")
    fn_ref.set(qn("w:id"), "1")
    p1._element.append(fn_ref)

    doc.add_paragraph("经筛选后，有效样本为 108 台。")

    # ---- 章节 2：方法 ----
    doc.add_heading("方法", level=1)
    doc.add_paragraph("采用分区分层抽样方法，按楼栋分组。")

    # 表 1
    table_caption = doc.add_paragraph("表 1 各楼栋样本分布")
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

    # 续表
    doc.add_paragraph("续表 1 各楼栋达标率")
    table2 = doc.add_table(rows=2, cols=2)
    table2.cell(0, 0).text = "楼栋"
    table2.cell(0, 1).text = "达标率"
    table2.cell(1, 0).text = "A 栋"
    table2.cell(1, 1).text = "87.5%"

    # 图题
    doc.add_paragraph("图 1-1 抽样流程图")

    # ---- 章节 3：结果 ----
    doc.add_heading("结果", level=1)
    doc.add_paragraph("本次分析的有效样本共 118 台灯具。")
    doc.add_paragraph("缺失，剔除后有效样本共 108 台。")

    # ---- 章节 4：附录 A ----
    doc.add_heading("附录 A 原始数据清单", level=1)
    doc.add_paragraph("原始数据清单见下表（略）。")

    doc.save(str(path))
    return path


def make_minimal_docx(path: Path) -> Path:
    """生成最小 DOCX（单段落，无结构）。"""
    doc = docx.Document()
    doc.add_paragraph("最小测试文档。")
    doc.save(str(path))
    return path


def make_footnote_docx(path: Path) -> Path:
    """生成含真实脚注的 DOCX（通过底层 XML）。

    脚注存储在 word/footnotes.xml 中，需在段落中插入脚注引用。
    """
    doc = docx.Document()
    doc.add_heading("脚注测试", level=1)

    p = doc.add_paragraph("这是一段包含脚注的文字")
    # 添加脚注引用
    from docx.oxml.ns import qn
    from docx.oxml import OxmlElement

    fn_ref = OxmlElement("w:footnoteReference")
    fn_ref.set(qn("w:id"), "1")
    p._element.append(fn_ref)

    doc.add_paragraph("脚注内容在底层 XML 中。")

    # 手动创建 footnotes.xml part
    # python-docx 不直接支持，需操作底层 OPC
    doc_part = doc.part
    # 检查是否已有 footnotes part
    try:
        footnotes_part = doc_part.part_related_by(
            "http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes"
        )
    except KeyError:
        # 创建 footnotes part
        from docx.opc.part import Part
        from docx.opc.packuri import PackURI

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
        <w:t>这是脚注 1 的内容：测试数据。</w:t>
      </w:r>
    </w:p>
  </w:footnote>
</w:footnotes>""".encode("utf-8")

        footnotes_part = Part(
            PackURI("/word/footnotes.xml"),
            "application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml",
            footnotes_xml,
            doc_part.package,
        )
        doc_part.relate_to(
            footnotes_part,
            "http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes",
        )

    doc.save(str(path))
    return path


class DocxParseTestCase(unittest.TestCase):
    """BE04 核心解析测试（直接用 DocxParseEngine）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="be04-test-")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "data")
        self.engine = DocxParseEngine(self.store)

        # 生成合成 DOCX
        self.synthetic_docx = make_synthetic_docx(self.tmp / "synthetic.docx")
        self.minimal_docx = make_minimal_docx(self.tmp / "minimal.docx")
        self.footnote_docx = make_footnote_docx(self.tmp / "footnote.docx")

    def tearDown(self):
        self._tmp.cleanup()

    # ---- 1. 快照深度结构校验 ------------------------------------------------

    def test_validate_snapshot_real_docx(self):
        self.engine.validate_snapshot(self.synthetic_docx)
        # 不应抛异常

    def test_validate_snapshot_nonexistent(self):
        with self.assertRaises(ApiError) as ctx:
            self.engine.validate_snapshot(self.tmp / "no-such.docx")
        self.assertEqual(ctx.exception.code, ErrorCode.NOT_FOUND)

    def test_validate_snapshot_not_docx(self):
        bad = self.tmp / "bad.docx"
        bad.write_bytes(b"NOT A DOCX FILE")
        with self.assertRaises(ApiError) as ctx:
            self.engine.validate_snapshot(bad)
        self.assertEqual(ctx.exception.code, ErrorCode.CORRUPT_FILE)

    # ---- 2. 章节结构提取 ----------------------------------------------------

    def test_section_extraction(self):
        result = self.engine.parse_document(
            self.synthetic_docx, "proj-a", "dv-001", "task-001"
        )
        # 应有 4 个章节：摘要、方法、结果、附录 A
        self.assertEqual(len(result.sections), 4)
        headings = [s.heading for s in result.sections]
        self.assertIn("摘要", headings)
        self.assertIn("方法", headings)
        self.assertIn("结果", headings)
        self.assertIn("附录 A 原始数据清单", headings)
        # 章节号从 1 起算
        section_nos = [s.sectionNo for s in result.sections]
        self.assertEqual(section_nos, [1, 2, 3, 4])

    def test_section_levels(self):
        result = self.engine.parse_document(
            self.synthetic_docx, "proj-a", "dv-002", "task-002"
        )
        # 所有 Heading 1 的级别应为 1
        for sec in result.sections:
            self.assertEqual(sec.level, 1)

    # ---- 3. 段落提取 ----------------------------------------------------------

    def test_paragraph_extraction(self):
        result = self.engine.parse_document(
            self.synthetic_docx, "proj-a", "dv-003", "task-003"
        )
        # 段落号从 1 起算，连续
        para_nos = [p.paragraphNo for p in result.paragraphs]
        self.assertEqual(para_nos, list(range(1, len(para_nos) + 1)))
        # 应有内容段落
        self.assertGreater(len(result.paragraphs), 5)

    def test_paragraph_section_mapping(self):
        result = self.engine.parse_document(
            self.synthetic_docx, "proj-a", "dv-004", "task-004"
        )
        # 每个段落应有章节归属
        for para in result.paragraphs:
            self.assertGreater(para.sectionNo, 0)
            self.assertLessEqual(para.sectionNo, len(result.sections))

    def test_paragraph_text_extraction(self):
        result = self.engine.parse_document(
            self.synthetic_docx, "proj-a", "dv-005", "task-005"
        )
        # 关键数字应可提取
        all_text = " ".join(p.text for p in result.paragraphs)
        self.assertIn("118", all_text)
        self.assertIn("108", all_text)

    # ---- 4. 表格提取（含续表识别） ------------------------------------------

    def test_table_extraction(self):
        result = self.engine.parse_document(
            self.synthetic_docx, "proj-a", "dv-006", "task-006"
        )
        # 应有 2 个表格（表 1 和续表）
        self.assertEqual(len(result.tables), 2)

    def test_table_data(self):
        result = self.engine.parse_document(
            self.synthetic_docx, "proj-a", "dv-007", "task-007"
        )
        # 表 1 应为 3×3
        table1 = result.tables[0]
        self.assertEqual(table1.rows, 3)
        self.assertEqual(table1.cols, 3)
        # 表头
        self.assertEqual(table1.data[0][0], "楼栋")
        self.assertEqual(table1.data[0][1], "样本数")
        self.assertEqual(table1.data[0][2], "达标数")

    def test_continuation_table_detection(self):
        result = self.engine.parse_document(
            self.synthetic_docx, "proj-a", "dv-008", "task-008"
        )
        # 第 2 个表格应为续表
        table2 = result.tables[1]
        self.assertTrue(table2.isContinuation, "续表应标记 isContinuation=True")
        self.assertEqual(table2.continuationOf, 1, "续表应指向原表序号")

    # ---- 5. 脚注提取（读底层 XML） --------------------------------------------

    def test_footnote_extraction(self):
        result = self.engine.parse_document(
            self.footnote_docx, "proj-a", "dv-009", "task-009"
        )
        # 应有 1 个脚注（跳过 separator 和 continuationSeparator）
        self.assertGreaterEqual(len(result.footnotes), 1)
        # 脚注内容应包含"测试数据"
        fn_texts = [fn.text for fn in result.footnotes]
        self.assertTrue(
            any("测试数据" in t for t in fn_texts),
            f"脚注内容应包含'测试数据'，实际：{fn_texts}",
        )

    def test_footnote_no_separator(self):
        result = self.engine.parse_document(
            self.footnote_docx, "proj-a", "dv-010", "task-010"
        )
        # 不应包含 separator 或 continuationSeparator 类型
        for fn in result.footnotes:
            self.assertNotIn(fn.footnoteType, ("separator", "continuationSeparator"))

    # ---- 6. 图题提取 ----------------------------------------------------------

    def test_figure_extraction(self):
        result = self.engine.parse_document(
            self.synthetic_docx, "proj-a", "dv-011", "task-011"
        )
        # 应有 1 个图题
        self.assertEqual(len(result.figures), 1)
        fig = result.figures[0]
        self.assertEqual(fig.figureLabel, "1-1")
        self.assertIn("抽样流程图", fig.caption)

    # ---- 7. 附录提取 ----------------------------------------------------------

    def test_appendix_extraction(self):
        result = self.engine.parse_document(
            self.synthetic_docx, "proj-a", "dv-012", "task-012"
        )
        # 应有 1 个附录
        self.assertEqual(len(result.appendices), 1)
        app = result.appendices[0]
        self.assertIn("附录 A", app.title)
        self.assertIn("原始数据清单", app.title)

    # ---- 8. 原件 SHA-256 前后不变 ---------------------------------------------

    def test_original_sha256_unchanged(self):
        before_sha = sha256_of(self.synthetic_docx)
        before_mtime = self.synthetic_docx.stat().st_mtime_ns

        self.engine.parse_document(
            self.synthetic_docx, "proj-a", "dv-013", "task-013"
        )

        after_sha = sha256_of(self.synthetic_docx)
        after_mtime = self.synthetic_docx.stat().st_mtime_ns
        self.assertEqual(before_sha, after_sha, "原件 SHA-256 不应变化")
        self.assertEqual(before_mtime, after_mtime, "原件 mtime 不应变化")

    def test_snapshot_sha_matches_original(self):
        """快照 SHA-256 应与原件一致。"""
        result = self.engine.parse_document(
            self.synthetic_docx, "proj-a", "dv-014", "task-014"
        )
        self.assertEqual(
            result.snapshotSha256,
            sha256_of(self.synthetic_docx),
            "索引中的 snapshotSha256 应与快照文件一致",
        )

    # ---- 9. 固定预览复用 ------------------------------------------------------

    def test_cache_hit_same_snapshot(self):
        """同快照重复解析应复用索引（固定预览语义）。"""
        self.engine.parse_document(
            self.synthetic_docx, "proj-a", "dv-015", "task-015"
        )
        # 再次解析同一快照
        result2 = self.engine.parse_document(
            self.synthetic_docx, "proj-a", "dv-015", "task-015"
        )
        self.assertEqual(result2.totalPageCount, 4)
        self.assertEqual(result2.taskId, "task-015")

    def test_index_json_written_to_cache(self):
        self.engine.parse_document(
            self.synthetic_docx, "proj-a", "dv-016", "task-016"
        )
        cache_dir = self.store.cache_dir("proj-a")
        index_path = cache_dir / "dv-016" / "parse-index.json"
        self.assertTrue(index_path.exists())
        data = json.loads(index_path.read_text(encoding="utf-8"))
        self.assertEqual(data["totalPageCount"], 4)
        self.assertEqual(data["documentVersion"], "dv-016")

    # ---- 10. 与 PDF 索引同构 --------------------------------------------------

    def test_index_structure_alignment(self):
        """DOCX 索引顶层字段应与 PDF ParseIndex 对齐。"""
        result = self.engine.parse_document(
            self.synthetic_docx, "proj-a", "dv-017", "task-017"
        )
        # 必备字段（与 PDF ParseIndex 对齐）
        self.assertTrue(hasattr(result, "documentVersion"))
        self.assertTrue(hasattr(result, "taskId"))
        self.assertTrue(hasattr(result, "snapshotSha256"))
        self.assertTrue(hasattr(result, "totalPageCount"))
        self.assertTrue(hasattr(result, "pages"))
        self.assertTrue(hasattr(result, "coverage"))
        # DOCX 特有字段
        self.assertTrue(hasattr(result, "sections"))
        self.assertTrue(hasattr(result, "paragraphs"))
        self.assertTrue(hasattr(result, "tables"))
        self.assertTrue(hasattr(result, "footnotes"))
        self.assertTrue(hasattr(result, "figures"))
        self.assertTrue(hasattr(result, "appendices"))

    def test_coverage_structure(self):
        result = self.engine.parse_document(
            self.synthetic_docx, "proj-a", "dv-018", "task-018"
        )
        cov = result.coverage
        self.assertEqual(cov["totalPageCount"], 4)
        self.assertEqual(cov["okPageCount"], 4)
        self.assertEqual(cov["restrictedPageCount"], 0)
        self.assertIn("parseNote", cov)
        self.assertIn("结构化", cov["parseNote"])
        self.assertEqual(cov["locationMethod"], "structural")
        self.assertIn("structuralIndex", cov)

    # ---- 11. 最小 DOCX 验证解析链路 ------------------------------------------

    def test_minimal_docx_parse(self):
        """最小 DOCX（单段落）应能正常解析。"""
        result = self.engine.parse_document(
            self.minimal_docx, "proj-a", "dv-019", "task-019"
        )
        self.assertGreater(len(result.paragraphs), 0)
        # 无章节时应创建默认章节
        self.assertGreater(len(result.sections), 0)

    # ---- 12. 模块级便捷函数 ----------------------------------------------------

    def test_index_docx_convenience(self):
        result = index_docx(
            self.store, self.synthetic_docx, "proj-a", "dv-020", "task-020"
        )
        self.assertIsInstance(result, DocxParseIndex)
        self.assertEqual(result.totalPageCount, 4)

    # ---- 13. 索引查询接口 ------------------------------------------------------

    def test_load_index(self):
        self.engine.parse_document(
            self.synthetic_docx, "proj-a", "dv-021", "task-021"
        )
        index = self.engine.load_index("proj-a", "dv-021")
        self.assertIsNotNone(index)
        self.assertEqual(index.totalPageCount, 4)
        self.assertEqual(len(index.pages), 4)

    def test_get_section_index(self):
        self.engine.parse_document(
            self.synthetic_docx, "proj-a", "dv-022", "task-022"
        )
        sec1 = self.engine.get_section_index("proj-a", "dv-022", 1)
        self.assertIsNotNone(sec1)
        self.assertEqual(sec1.pageNo, 1)
        self.assertEqual(sec1.sectionHeading, "摘要")

    def test_get_paragraph(self):
        self.engine.parse_document(
            self.synthetic_docx, "proj-a", "dv-023", "task-023"
        )
        p1 = self.engine.get_paragraph("proj-a", "dv-023", 1)
        self.assertIsNotNone(p1)
        self.assertEqual(p1.paragraphNo, 1)

    def test_get_table(self):
        self.engine.parse_document(
            self.synthetic_docx, "proj-a", "dv-024", "task-024"
        )
        t1 = self.engine.get_table("proj-a", "dv-024", 1)
        self.assertIsNotNone(t1)
        self.assertEqual(t1.tableNo, 1)

    def test_get_figure(self):
        self.engine.parse_document(
            self.synthetic_docx, "proj-a", "dv-025", "task-025"
        )
        f1 = self.engine.get_figure("proj-a", "dv-025", 1)
        self.assertIsNotNone(f1)
        self.assertEqual(f1.figureNo, 1)


class SnapshotServiceIntegrationTestCase(unittest.TestCase):
    """BE04 与 BE02 SnapshotService 的集成测试。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="be04-int-")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "data")
        self.service = SnapshotService(self.store)
        self.service.create_project(project_id="proj-a", name="项目A")
        self.synthetic_docx = make_synthetic_docx(self.tmp / "synthetic.docx")

    def tearDown(self):
        self._tmp.cleanup()

    def test_docx_queued_to_indexing_triggers_parse(self):
        """start_indexing 应触发 DOCX 解析并推进状态。"""
        record, _ = self.service.create_review(
            model_config_id=case_profile(self), project_id="proj-a", request_id="req-001",
            file_path=str(self.synthetic_docx),
        )
        self.assertEqual(record["status"], STATUS_QUEUED)
        self.assertEqual(record["format"], "docx")

        task = self.service.start_indexing("proj-a", record["taskId"])
        self.assertEqual(task["status"], STATUS_INDEXING)
        self.assertIn("coverage", task)
        self.assertEqual(task["coverage"]["okPageCount"], 4)

    def test_docx_double_indexing_rejected(self):
        record, _ = self.service.create_review(
            model_config_id=case_profile(self), project_id="proj-a", request_id="req-002",
            file_path=str(self.synthetic_docx),
        )
        self.service.start_indexing("proj-a", record["taskId"])
        with self.assertRaises(ApiError) as ctx:
            self.service.start_indexing("proj-a", record["taskId"])
        self.assertEqual(ctx.exception.code, ErrorCode.INVALID_REQUEST)

    def test_docx_get_parse_index_via_service(self):
        record, _ = self.service.create_review(
            model_config_id=case_profile(self), project_id="proj-a", request_id="req-003",
            file_path=str(self.synthetic_docx),
        )
        self.service.start_indexing("proj-a", record["taskId"])
        index = self.service.get_parse_index("proj-a", record["taskId"])
        self.assertIsNotNone(index)
        self.assertEqual(index.totalPageCount, 4)

    def test_docx_original_file_unchanged_after_full_flow(self):
        """完整流程（创建审查→索引→查询）后原件不变。"""
        before_sha = sha256_of(self.synthetic_docx)
        before_mtime = self.synthetic_docx.stat().st_mtime_ns

        record, _ = self.service.create_review(
            model_config_id=case_profile(self), project_id="proj-a", request_id="req-004",
            file_path=str(self.synthetic_docx),
        )
        self.service.start_indexing("proj-a", record["taskId"])
        self.service.get_parse_index("proj-a", record["taskId"])

        self.assertEqual(sha256_of(self.synthetic_docx), before_sha)
        self.assertEqual(self.synthetic_docx.stat().st_mtime_ns, before_mtime)

    def test_revision_creates_new_document_version(self):
        """版式变化：同名修订稿创建新 documentVersion。"""
        # 第一次提交
        record1, _ = self.service.create_review(
            model_config_id=case_profile(self), project_id="proj-a", request_id="req-rev1",
            file_path=str(self.synthetic_docx),
        )
        dv1 = record1["documentVersion"]
        task1 = record1["taskId"]

        # 修改文件内容（模拟修订稿）
        self.synthetic_docx.write_bytes(
            self.synthetic_docx.read_bytes() + b"\x00"  # 改变内容
        )

        # 第二次提交（新 requestId）
        record2, created = self.service.create_review(
            model_config_id=case_profile(self), project_id="proj-a", request_id="req-rev2",
            file_path=str(self.synthetic_docx),
        )
        self.assertTrue(created)
        self.assertNotEqual(record2["taskId"], task1)
        self.assertNotEqual(record2["documentVersion"], dv1)
        self.assertEqual(len(self.service.list_tasks("proj-a")), 2)

    def test_fixed_preview_reuse(self):
        """固定预览：同一任务复用同一版面。"""
        record, _ = self.service.create_review(
            model_config_id=case_profile(self), project_id="proj-a", request_id="req-fp",
            file_path=str(self.synthetic_docx),
        )
        task_id = record["taskId"]
        dv = record["documentVersion"]

        # 第一次索引
        self.service.start_indexing("proj-a", task_id)
        index1 = self.service.get_parse_index("proj-a", task_id)

        # 第二次查询（应复用同一索引）
        index2 = self.service.get_parse_index("proj-a", task_id)

        self.assertEqual(index1.totalPageCount, index2.totalPageCount)
        self.assertEqual(len(index1.pages), len(index2.pages))


if __name__ == "__main__":
    unittest.main(verbosity=2)