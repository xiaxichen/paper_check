"""BE13 按档查询与 BE08 Excel 导出自测。

覆盖：
1. 分档计数（QA02 六条分档样例期望：relaxed 2/standard 5/strict 6）
2. 仅筛 Error 后导出条数（relaxed 2/standard 5/strict 6 的口径——导出是本档完整清单）
3. 零条导出保留表头（TC53 独立样例：relaxed 0 条仍保留范围与七列表头）
4. 文本安全对照（保留原文，强制字符串及 quotePrefix，不生成公式节点）
5. 调用增量零（切档/筛选/导出读取本机已存数据，无重新解析与模型调用）
6. 导出成功返回路径、失败保留清单
7. 导出动作不改任务状态
8. HTTP 导出路由 POST /api/reviews/<taskId>/export
9. 编号保留前导零、多处证据、多份指南
10. 对照列保留全部 related 与 checkedScope，依据列保留 reason 与 references 标注

运行：papercheck/.venv/bin/python -m pytest tests/test_be13_be08.py -v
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
from openpyxl import load_workbook  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import chat_review_fixture as fixed
from server.app import make_handler  # noqa: E402
from server.exporter import (  # noqa: E402
    SEVEN_COLUMNS,
    _sanitize_text,
    export_to_xlsx,
)
from server.models import (  # noqa: E402
    STATUS_COMPLETED,
    STATUS_PARTIAL,
    STATUS_FAILED,
    ApiError,
    ErrorCode,
)
from server.orchestrator import Orchestrator  # noqa: E402
from server.results import ResultService, finalize_results, query_results  # noqa: E402
from server.snapshot import SnapshotService  # noqa: E402
from server.store import Store  # noqa: E402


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
    """构建测试用 finding。"""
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
    """构造 QA02 六条分档固定样例（契约 §4）。

    01: Error, relaxed — 明确错误
    02: Warning, relaxed — 全档疑点
    03: Warning, standard, I01 — 疑似图形复用
    04: Warning, standard, I02 — 疑似表内数据重复
    05: Warning, standard — 仅国际补充依据
    06: Warning, strict — 仅严格档显示
    """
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


class TierCountTestCase(unittest.TestCase):
    """1. 分档计数（QA02 六条分档样例期望）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="be13-count-")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "data")
        self.service = SnapshotService(self.store)
        self.service.create_project(project_id="proj-a", name="项目A")
        src = make_pdf(self.tmp / "test.pdf")
        self.record, _ = self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-a", request_id="req-001", file_path=str(src)
        )
        self.task_id = self.record["taskId"]
        self.dv = self.record["documentVersion"]

        self.findings = build_six_findings()
        finalize_results(
            store=self.store,
            project_id="proj-a",
            document_version=self.dv,
            task_id=self.task_id,
            result_id="result-six",
            findings=self.findings,
            skip_anchor_check=True,
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_relaxed_tier_count(self):
        """relaxed 档：01、02 可见，1E/1W。"""
        result = query_results(self.store, "proj-a", self.task_id, "result-six", tier="relaxed")
        self.assertEqual(result["findingsCount"], 2)
        self.assertEqual(result["errorCount"], 1)
        self.assertEqual(result["warningCount"], 1)
        ids = [f["id"] for f in result["findings"]]
        self.assertEqual(ids, ["01", "02"])

    def test_standard_tier_count(self):
        """standard 档：01–05 可见，1E/4W。"""
        result = query_results(self.store, "proj-a", self.task_id, "result-six", tier="standard")
        self.assertEqual(result["findingsCount"], 5)
        self.assertEqual(result["errorCount"], 1)
        self.assertEqual(result["warningCount"], 4)
        ids = [f["id"] for f in result["findings"]]
        self.assertEqual(ids, ["01", "02", "03", "04", "05"])

    def test_strict_tier_count(self):
        """strict 档：01–06 全部可见，1E/5W。"""
        result = query_results(self.store, "proj-a", self.task_id, "result-six", tier="strict")
        self.assertEqual(result["findingsCount"], 6)
        self.assertEqual(result["errorCount"], 1)
        self.assertEqual(result["warningCount"], 5)
        ids = [f["id"] for f in result["findings"]]
        self.assertEqual(ids, ["01", "02", "03", "04", "05", "06"])

    def test_all_tiers_same_ids(self):
        """三档的四标识相同，档位仅改变展示范围。"""
        for tier in ("relaxed", "standard", "strict"):
            result = query_results(self.store, "proj-a", self.task_id, "result-six", tier=tier)
            self.assertEqual(result["resultId"], "result-six")
            self.assertEqual(result["projectId"], "proj-a")
            self.assertEqual(result["taskId"], self.task_id)

    def test_05_international_refs_preserved(self):
        """05 在标准与严格档保留"国际补充依据"、两份出处及已查范围。"""
        for tier in ("standard", "strict"):
            result = query_results(self.store, "proj-a", self.task_id, "result-six", tier=tier)
            f05 = next(f for f in result["findings"] if f["id"] == "05")
            refs = f05.get("references", [])
            self.assertEqual(len(refs), 2)
            self.assertTrue(all(r["kind"] == "international" for r in refs))
            self.assertIn("checkedScope", f05)
            self.assertEqual(len(f05["checkedScope"]), 5)

    def test_06_only_in_strict(self):
        """06 仅严格档显示。"""
        for tier in ("relaxed", "standard"):
            result = query_results(self.store, "proj-a", self.task_id, "result-six", tier=tier)
            ids = [f["id"] for f in result["findings"]]
            self.assertNotIn("06", ids)
        result = query_results(self.store, "proj-a", self.task_id, "result-six", tier="strict")
        ids = [f["id"] for f in result["findings"]]
        self.assertIn("06", ids)


class ExportCountTestCase(unittest.TestCase):
    """2. 导出条数口径（导出取本档完整清单，不受临时筛选影响）。

    QA02 期望：仅筛 Error 后 Excel/Word 条数 = relaxed 2/standard 5/strict 6
    （导出是本档完整清单，不是仅 Error 的条数）
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="be08-count-")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "data")
        self.service = SnapshotService(self.store)
        self.service.create_project(project_id="proj-a", name="项目A")
        src = make_pdf(self.tmp / "test.pdf")
        self.record, _ = self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-a", request_id="req-001", file_path=str(src)
        )
        self.task_id = self.record["taskId"]
        self.dv = self.record["documentVersion"]

        self.findings = build_six_findings()
        finalize_results(
            store=self.store,
            project_id="proj-a",
            document_version=self.dv,
            task_id=self.task_id,
            result_id="result-six",
            findings=self.findings,
            skip_anchor_check=True,
        )

    def tearDown(self):
        self._tmp.cleanup()

    def _export_count(self, tier: str) -> int:
        save_path = self.tmp / f"export-{tier}.xlsx"
        result = export_to_xlsx(
            self.store, "proj-a", self.task_id, "result-six", tier, save_path
        )
        self.assertEqual(result["status"], "success")
        wb = load_workbook(str(save_path))
        ws = wb.active
        # 表头区 7 行 + 空行 1 + 列头 1 = 9 行，之后是数据行
        # 数据行 = 总行数 - 9（表头） - 1（列头行本身已计入）
        # 实际：header 7 行(1-7) + 空行(8) + 列头(9) + 数据(10起)
        data_rows = ws.max_row - 9
        return data_rows

    def test_relaxed_export_count(self):
        """relaxed 档导出 2 条（01、02）。"""
        self.assertEqual(self._export_count("relaxed"), 2)

    def test_standard_export_count(self):
        """standard 档导出 5 条（01–05）。"""
        self.assertEqual(self._export_count("standard"), 5)

    def test_strict_export_count(self):
        """strict 档导出 6 条（01–06）。"""
        self.assertEqual(self._export_count("strict"), 6)

    def test_export_ids_preserve_leading_zeros(self):
        """编号保留前导零（文本格式）。"""
        save_path = self.tmp / "export-ids.xlsx"
        export_to_xlsx(
            self.store, "proj-a", self.task_id, "result-six", "strict", save_path
        )
        wb = load_workbook(str(save_path))
        ws = wb.active
        # 数据行从第 10 行开始（7 表头 + 1 空行 + 1 列头 + 1 = 第 10 行）
        for i in range(6):
            cell = ws.cell(row=10 + i, column=1)
            self.assertIsInstance(cell.value, str)
            self.assertEqual(len(cell.value), 2)  # "01"–"06"


class ZeroFindingsExportTestCase(unittest.TestCase):
    """3. 零条导出保留表头（TC53 独立样例）。

    TC53：将 05 号缺项独立成一份样例，三档分别为 0、1、1 条。
    零行档保留档位、表头、范围与统计（0/0）。
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="be08-zero-")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "data")
        self.service = SnapshotService(self.store)
        self.service.create_project(project_id="proj-a", name="项目A")
        src = make_pdf(self.tmp / "test.pdf")
        self.record, _ = self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-a", request_id="req-001", file_path=str(src)
        )
        self.task_id = self.record["taskId"]
        self.dv = self.record["documentVersion"]

        # 仅 05 号缺项（minTier=standard），relaxed 档为零条
        intl_refs = [
            {
                "kind": "international",
                "title": "某国际人群药代动力学报告指南",
                "version": "2022 年版",
                "section": "表 1",
                "relevance": "核对数据",
            },
        ]
        self.findings = [
            make_finding(
                severity="Warning", category="G01", min_tier="standard",
                page=1, line=1, reason="仅国际依据缺项",
                references=intl_refs,
                checked_scope=["方法", "结果"],
            ),
        ]
        finalize_results(
            store=self.store,
            project_id="proj-a",
            document_version=self.dv,
            task_id=self.task_id,
            result_id="result-tc53",
            findings=self.findings,
            skip_anchor_check=True,
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_tc53_relaxed_zero_count(self):
        """TC53 relaxed 档：0 条。"""
        result = query_results(self.store, "proj-a", self.task_id, "result-tc53", tier="relaxed")
        self.assertEqual(result["findingsCount"], 0)
        self.assertEqual(result["errorCount"], 0)
        self.assertEqual(result["warningCount"], 0)

    def test_tc53_standard_one_count(self):
        """TC53 standard 档：1 条。"""
        result = query_results(self.store, "proj-a", self.task_id, "result-tc53", tier="standard")
        self.assertEqual(result["findingsCount"], 1)

    def test_tc53_strict_one_count(self):
        """TC53 strict 档：1 条。"""
        result = query_results(self.store, "proj-a", self.task_id, "result-tc53", tier="strict")
        self.assertEqual(result["findingsCount"], 1)

    def test_zero_findings_export_preserves_header(self):
        """零条导出保留摘要与列头。"""
        save_path = self.tmp / "export-zero.xlsx"
        result = export_to_xlsx(
            self.store, "proj-a", self.task_id, "result-tc53", "relaxed", save_path
        )
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["findingsCount"], 0)

        wb = load_workbook(str(save_path))
        ws = wb.active
        # 表头区 7 行应有内容
        self.assertTrue(ws.cell(row=1, column=1).value)  # 文件名标签
        self.assertTrue(ws.cell(row=1, column=2).value)  # 文件名值
        # 七列表头行（第 9 行）应有列名
        header_row = 9
        for col_idx, col_name in enumerate(SEVEN_COLUMNS, 1):
            self.assertEqual(ws.cell(row=header_row, column=col_idx).value, col_name)
        # 无数据行（第 10 行应为空或不存在）
        self.assertIsNone(ws.cell(row=10, column=1).value)

    def test_zero_findings_export_has_tier_label(self):
        """零条导出表头含档位标签。"""
        save_path = self.tmp / "export-zero-tier.xlsx"
        export_to_xlsx(
            self.store, "proj-a", self.task_id, "result-tc53", "relaxed", save_path
        )
        wb = load_workbook(str(save_path))
        ws = wb.active
        # 档位行（第 3 行）应为"宽松"
        tier_cell = ws.cell(row=3, column=2).value
        self.assertIn("宽松", str(tier_cell))

    def test_zero_findings_export_has_error_warning_counts(self):
        """零条导出表头含 Error/Warning 计数 0/0。"""
        save_path = self.tmp / "export-zero-counts.xlsx"
        export_to_xlsx(
            self.store, "proj-a", self.task_id, "result-tc53", "relaxed", save_path
        )
        wb = load_workbook(str(save_path))
        ws = wb.active
        # Error 数量行（第 6 行）
        self.assertEqual(ws.cell(row=6, column=2).value, "0")
        # Warning 数量行（第 7 行）
        self.assertEqual(ws.cell(row=7, column=2).value, "0")


class TextSafetyTestCase(unittest.TestCase):
    """4. 文本安全对照（防公式注入）。"""

    def test_sanitize_equals_prefix(self):
        """= 开头保留原字符。"""
        self.assertEqual(_sanitize_text("=SUM(A1)"), "=SUM(A1)")

    def test_sanitize_plus_prefix(self):
        """+ 开头保留原字符。"""
        self.assertEqual(_sanitize_text("+123"), "+123")

    def test_sanitize_minus_prefix(self):
        """- 开头保留原字符。"""
        self.assertEqual(_sanitize_text("-value"), "-value")

    def test_sanitize_at_prefix(self):
        """@ 开头保留原字符。"""
        self.assertEqual(_sanitize_text("@SUM(A1)"), "@SUM(A1)")

    def test_sanitize_normal_text_unchanged(self):
        """普通文本不变。"""
        self.assertEqual(_sanitize_text("正常文本"), "正常文本")

    def test_sanitize_empty_string(self):
        """空字符串不变。"""
        self.assertEqual(_sanitize_text(""), "")

    def test_sanitize_none(self):
        """None 转为空字符串。"""
        self.assertEqual(_sanitize_text(None), "")

    def test_formula_prefix_in_cell(self):
        """以 =+-@ 开头的单元格在 XLSX 中保持原文并用纯文本类型保护。"""
        _tmp = tempfile.TemporaryDirectory(prefix="be08-safe-")
        tmp = Path(_tmp.name)
        try:
            store = Store(tmp / "data")
            service = SnapshotService(store)
            service.create_project(project_id="proj-a", name="项目A")
            src = make_pdf(tmp / "test.pdf")
            record, _ = service.create_review(
            model_config_id=fixed.case_profile(self),
                project_id="proj-a", request_id="req-001", file_path=str(src)
            )
            task_id = record["taskId"]
            dv = record["documentVersion"]

            findings = [
                make_finding(
                    severity="Error", category="G01", min_tier="relaxed",
                    page=1, line=1,
                    reason="=SUM(A1) 恶意公式",
                    excerpt="=HYPERLINK(\"http://evil\")",
                ),
                make_finding(
                    severity="Warning", category="G01", min_tier="relaxed",
                    page=1, line=2,
                    reason="+cmd|' /C calc'!A0",
                    excerpt="@SUM(A1:A10)",
                ),
            ]
            finalize_results(
                store=store,
                project_id="proj-a",
                document_version=dv,
                task_id=task_id,
                result_id="result-safe",
                findings=findings,
                skip_anchor_check=True,
            )

            save_path = tmp / "safe.xlsx"
            export_to_xlsx(store, "proj-a", task_id, "result-safe", "relaxed", save_path)

            wb = load_workbook(str(save_path))
            ws = wb.active
            from xml.etree import ElementTree
            from zipfile import ZipFile
            for r, finding in enumerate(findings, 10):
                for col, value in [(5, finding["source"]["excerpt"]), (7, finding["reason"])]:
                    cell = ws.cell(row=r, column=col)
                    self.assertEqual(cell.value, value)
                    self.assertEqual(cell.data_type, "s")
                    self.assertTrue(cell.quotePrefix)
                    self.assertIsNone(cell.hyperlink)
            with ZipFile(save_path) as package:
                tree = ElementTree.fromstring(package.read("xl/worksheets/sheet1.xml"))
                self.assertEqual(tree.findall(".//{*}f"), [])
                self.assertFalse(any("externalLinks" in name for name in package.namelist()))
        finally:
            _tmp.cleanup()


class ZeroIncrementTestCase(unittest.TestCase):
    """5. 调用增量零（切档/筛选/导出读取本机已存数据）。

    TC60：切档、筛选、回看、双导出全程零新增模型请求与重新解析。
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="be13-incr-")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "data")
        self.service = SnapshotService(self.store)
        self.service.create_project(project_id="proj-a", name="项目A")
        src = make_pdf(self.tmp / "test.pdf")
        self.record, _ = self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-a", request_id="req-001", file_path=str(src)
        )
        self.task_id = self.record["taskId"]
        self.dv = self.record["documentVersion"]

        self.findings = build_six_findings()
        finalize_results(
            store=self.store,
            project_id="proj-a",
            document_version=self.dv,
            task_id=self.task_id,
            result_id="result-incr",
            findings=self.findings,
            skip_anchor_check=True,
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_query_no_side_effects(self):
        """多次查询不产生新文件。"""
        results_dir = self.store.results_dir("proj-a")
        before = set(results_dir.iterdir())

        for tier in ("relaxed", "standard", "strict", None):
            query_results(self.store, "proj-a", self.task_id, "result-incr", tier=tier)

        after = set(results_dir.iterdir())
        self.assertEqual(before, after)

    def test_export_no_side_effects_on_tasks(self):
        """导出不改变任务状态。"""
        tasks_before = self.store.load_tasks("proj-a")
        status_before = tasks_before[0].get("status", "")

        save_path = self.tmp / "export-incr.xlsx"
        export_to_xlsx(
            self.store, "proj-a", self.task_id, "result-incr", "strict", save_path
        )

        tasks_after = self.store.load_tasks("proj-a")
        status_after = tasks_after[0].get("status", "")
        self.assertEqual(status_before, status_after)

    def test_repeated_export_same_result(self):
        """重复导出读取同一已存结果，编号一致。"""
        ids_set = set()
        for i in range(3):
            save_path = self.tmp / f"export-repeat-{i}.xlsx"
            export_to_xlsx(
                self.store, "proj-a", self.task_id, "result-incr", "strict", save_path
            )
            wb = load_workbook(str(save_path))
            ws = wb.active
            ids = []
            for row in range(10, 16):
                val = ws.cell(row=row, column=1).value
                if val:
                    ids.append(val)
            ids_set.add(tuple(ids))

        # 所有导出应得到相同编号序列
        self.assertEqual(len(ids_set), 1)
        self.assertEqual(list(ids_set)[0], ("01", "02", "03", "04", "05", "06"))

    def test_result_file_not_modified_by_query(self):
        """查询不修改结果文件。"""
        result_path = self.store.results_dir("proj-a") / "result-incr.json"
        mtime_before = result_path.stat().st_mtime

        for tier in ("relaxed", "standard", "strict"):
            query_results(self.store, "proj-a", self.task_id, "result-incr", tier=tier)

        mtime_after = result_path.stat().st_mtime
        self.assertEqual(mtime_before, mtime_after)


class ExportContentTestCase(unittest.TestCase):
    """6-10. 导出内容验证：路径返回、状态不改、多处证据、多份指南、对照列。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="be08-content-")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "data")
        self.service = SnapshotService(self.store)
        self.service.create_project(project_id="proj-a", name="项目A")
        src = make_pdf(self.tmp / "test.pdf")
        self.record, _ = self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-a", request_id="req-001", file_path=str(src)
        )
        self.task_id = self.record["taskId"]
        self.dv = self.record["documentVersion"]

        self.findings = build_six_findings()
        finalize_results(
            store=self.store,
            project_id="proj-a",
            document_version=self.dv,
            task_id=self.task_id,
            result_id="result-content",
            findings=self.findings,
            skip_anchor_check=True,
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_export_returns_path(self):
        """成功返回路径。"""
        save_path = self.tmp / "export-path.xlsx"
        result = export_to_xlsx(
            self.store, "proj-a", self.task_id, "result-content", "strict", save_path
        )
        self.assertEqual(result["status"], "success")
        self.assertIn("path", result)
        self.assertTrue(Path(result["path"]).exists())

    def test_export_does_not_change_task_status(self):
        """导出动作不改任务状态。"""
        tasks_before = self.store.load_tasks("proj-a")
        save_path = self.tmp / "export-status.xlsx"
        export_to_xlsx(
            self.store, "proj-a", self.task_id, "result-content", "strict", save_path
        )
        tasks_after = self.store.load_tasks("proj-a")
        self.assertEqual(
            tasks_before[0].get("status"), tasks_after[0].get("status")
        )

    def test_export_failed_task_rejected(self):
        """failed 状态拒绝导出。"""
        # 将任务状态改为 failed
        tasks = self.store.load_tasks("proj-a")
        tasks[0]["status"] = STATUS_FAILED
        self.store.save_tasks("proj-a", tasks)

        save_path = self.tmp / "export-failed.xlsx"
        with self.assertRaises(ApiError) as ctx:
            export_to_xlsx(
                self.store, "proj-a", self.task_id, "result-content", "strict", save_path
            )
        self.assertIn("failed", ctx.exception.message.lower())

    def test_export_preserves_multiple_related(self):
        """对照列保留全部 related 证据（03 号有两条）。"""
        save_path = self.tmp / "export-related.xlsx"
        export_to_xlsx(
            self.store, "proj-a", self.task_id, "result-content", "standard", save_path
        )
        wb = load_workbook(str(save_path))
        ws = wb.active
        # 03 号在第 12 行（10=01, 11=02, 12=03）
        related_cell = ws.cell(row=12, column=6).value
        self.assertIn("对照1", str(related_cell))
        self.assertIn("对照2", str(related_cell))

    def test_export_preserves_checked_scope(self):
        """对照列保留 checkedScope 已查范围（05 号）。"""
        save_path = self.tmp / "export-scope.xlsx"
        export_to_xlsx(
            self.store, "proj-a", self.task_id, "result-content", "standard", save_path
        )
        wb = load_workbook(str(save_path))
        ws = wb.active
        # 05 号在第 14 行（10=01, 11=02, 12=03, 13=04, 14=05）
        scope_cell = ws.cell(row=14, column=6).value
        self.assertIn("已查范围", str(scope_cell))
        self.assertIn("方法", str(scope_cell))

    def test_export_preserves_references_labels(self):
        """历史未绑定编号的文献保留原始题名并提示核实。"""
        save_path = self.tmp / "export-refs.xlsx"
        export_to_xlsx(
            self.store, "proj-a", self.task_id, "result-content", "standard", save_path
        )
        wb = load_workbook(str(save_path))
        ws = wb.active
        # 05 号在第 14 行，列 7 为判断依据
        reason_cell = ws.cell(row=14, column=7).value
        self.assertNotIn("国际补充依据", str(reason_cell))
        self.assertEqual(str(reason_cell).count("出处待核"), 2)
        # 应包含两份指南的 title
        self.assertIn("某国际人群药代动力学报告指南", str(reason_cell))
        self.assertIn("某国际生理药代动力学报告指南", str(reason_cell))

    def test_export_unbound_domestic_reference_label(self):
        """无内置编号的国内出处保留标题，并提示核实。"""
        # 添加一条有国内依据的 finding
        domestic_refs = [
            {"kind": "domestic", "title": "NMPA 指导原则", "version": "2023",
             "section": "第3章", "relevance": "适用理由"},
        ]
        findings = [
            make_finding(
                severity="Warning", category="G01", min_tier="relaxed",
                page=1, line=1, reason="需要核对原文。",
                references=domestic_refs,
            ),
        ]
        finalize_results(
            store=self.store,
            project_id="proj-a",
            document_version=self.dv,
            task_id=self.task_id,
            result_id="result-domestic",
            findings=findings,
            skip_anchor_check=True,
        )

        save_path = self.tmp / "export-domestic.xlsx"
        export_to_xlsx(
            self.store, "proj-a", self.task_id, "result-domestic", "relaxed", save_path
        )
        wb = load_workbook(str(save_path))
        ws = wb.active
        reason_cell = ws.cell(row=10, column=7).value
        self.assertNotIn("国内依据", str(reason_cell))
        self.assertIn("出处待核", str(reason_cell))

    def test_export_header_has_seven_columns(self):
        """表头含七列统一口径。"""
        save_path = self.tmp / "export-7col.xlsx"
        export_to_xlsx(
            self.store, "proj-a", self.task_id, "result-content", "strict", save_path
        )
        wb = load_workbook(str(save_path))
        ws = wb.active
        header_row = 9
        for col_idx, expected in enumerate(SEVEN_COLUMNS, 1):
            self.assertEqual(ws.cell(row=header_row, column=col_idx).value, expected)

    def test_export_has_autofilter(self):
        """XLSX 可筛选（有自动筛选区域）。"""
        save_path = self.tmp / "export-filter.xlsx"
        export_to_xlsx(
            self.store, "proj-a", self.task_id, "result-content", "strict", save_path
        )
        wb = load_workbook(str(save_path))
        ws = wb.active
        self.assertIsNotNone(ws.auto_filter.ref)
        # 筛选区域应覆盖列头到最后一行数据
        self.assertIn("A9", ws.auto_filter.ref)


class HTTPExportTestCase(unittest.TestCase):
    """8. HTTP 导出路由。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="be08-http-")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "data")
        self.service = SnapshotService(self.store)
        self.result_service = ResultService(self.store)
        self.orchestrator = Orchestrator(self.store, result_service=self.result_service)
        self.service.create_project(project_id="proj-http", name="HTTP项目")

        src = make_pdf(self.tmp / "http-test.pdf")
        self.record, _ = self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-http", request_id="req-http", file_path=str(src)
        )
        self.task_id = self.record["taskId"]
        self.dv = self.record["documentVersion"]

        self.findings = build_six_findings()
        self.result_service.finalize(
            project_id="proj-http",
            document_version=self.dv,
            task_id=self.task_id,
            result_id="result-http-export",
            findings=self.findings,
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

    def test_http_export_success(self):
        """POST /api/reviews/<taskId>/export 成功。"""
        save_path = str(self.tmp / "http-export.xlsx")
        status, body = self._post(
            f"/api/reviews/{self.task_id}/export",
            {
                "projectId": "proj-http",
                "resultId": "result-http-export",
                "tier": "strict",
                "format": "xlsx",
                "savePath": save_path,
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "success")
        self.assertTrue(Path(body["path"]).exists())
        self.assertEqual(body["findingsCount"], 6)

    def test_http_export_relaxed_tier(self):
        """导出 relaxed 档（2 条）。"""
        save_path = str(self.tmp / "http-export-relaxed.xlsx")
        status, body = self._post(
            f"/api/reviews/{self.task_id}/export",
            {
                "projectId": "proj-http",
                "resultId": "result-http-export",
                "tier": "relaxed",
                "format": "xlsx",
                "savePath": save_path,
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["findingsCount"], 2)

    def test_http_export_missing_project_id(self):
        """缺少 projectId 返回 400。"""
        save_path = str(self.tmp / "http-export-err.xlsx")
        status, body = self._post(
            f"/api/reviews/{self.task_id}/export",
            {
                "resultId": "result-http-export",
                "tier": "strict",
                "format": "xlsx",
                "savePath": save_path,
            },
        )
        self.assertEqual(status, 400)
        self.assertIn("error", body)

    def test_http_export_missing_result_id(self):
        """缺少 resultId 返回 400。"""
        save_path = str(self.tmp / "http-export-err2.xlsx")
        status, body = self._post(
            f"/api/reviews/{self.task_id}/export",
            {
                "projectId": "proj-http",
                "tier": "strict",
                "format": "xlsx",
                "savePath": save_path,
            },
        )
        self.assertEqual(status, 400)

    def test_http_export_missing_save_path(self):
        """缺少 savePath 返回 400。"""
        status, body = self._post(
            f"/api/reviews/{self.task_id}/export",
            {
                "projectId": "proj-http",
                "resultId": "result-http-export",
                "tier": "strict",
                "format": "xlsx",
            },
        )
        self.assertEqual(status, 400)

    def test_http_export_unsupported_format(self):
        """非 xlsx/docx 格式返回 400（BE09 起 docx 已由 export 路由支持）。"""
        save_path = str(self.tmp / "http-export-pdf.xlsx")
        status, body = self._post(
            f"/api/reviews/{self.task_id}/export",
            {
                "projectId": "proj-http",
                "resultId": "result-http-export",
                "tier": "strict",
                "format": "pdf",
                "savePath": save_path,
            },
        )
        self.assertEqual(status, 400)
        self.assertIn("docx", body.get("error", {}).get("message", "").lower())

    def test_http_export_nonexistent_result(self):
        """不存在的 resultId 返回 404。"""
        save_path = str(self.tmp / "http-export-404.xlsx")
        status, body = self._post(
            f"/api/reviews/{self.task_id}/export",
            {
                "projectId": "proj-http",
                "resultId": "result-nonexistent",
                "tier": "strict",
                "format": "xlsx",
                "savePath": save_path,
            },
        )
        self.assertEqual(status, 404)

    def test_http_query_and_export_consistent(self):
        """HTTP 查询与导出结果一致（同档同编号）。"""
        # 查询
        with urllib.request.urlopen(
            f"{self.base}/api/reviews/{self.task_id}/results/result-http-export"
            f"?projectId=proj-http&tier=standard",
            timeout=5,
        ) as resp:
            query_body = json.loads(resp.read())

        # 导出
        save_path = str(self.tmp / "http-export-consistent.xlsx")
        status, export_body = self._post(
            f"/api/reviews/{self.task_id}/export",
            {
                "projectId": "proj-http",
                "resultId": "result-http-export",
                "tier": "standard",
                "format": "xlsx",
                "savePath": save_path,
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(query_body["findingsCount"], export_body["findingsCount"])


class TCRPartialRestrictedTestCase(unittest.TestCase):
    """TC59：严格档独有意见 + 受限区域，宽松导出零行清单保留受限说明。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="be08-partial-")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "data")
        self.service = SnapshotService(self.store)
        self.service.create_project(project_id="proj-a", name="项目A")
        src = make_pdf(self.tmp / "test.pdf")
        self.record, _ = self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-a", request_id="req-001", file_path=str(src)
        )
        self.task_id = self.record["taskId"]
        self.dv = self.record["documentVersion"]

        # 一条仅严格档的 Warning + 受限说明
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
            result_id="result-partial",
            findings=findings,
            coverage=coverage,
            restricted_note="部分单元受限：图像模糊",
            skip_anchor_check=True,
            task_status=STATUS_PARTIAL,
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_relaxed_zero_with_restricted_note(self):
        """relaxed 档零条，但受限说明保留。"""
        result = query_results(self.store, "proj-a", self.task_id, "result-partial", tier="relaxed")
        self.assertEqual(result["findingsCount"], 0)
        self.assertIn("受限", result["header"]["restrictedNote"])

    def test_export_relaxed_zero_rows_with_header(self):
        """relaxed 档导出零行清单：保留表头、范围、受限说明。"""
        save_path = self.tmp / "export-partial-relaxed.xlsx"
        result = export_to_xlsx(
            self.store, "proj-a", self.task_id, "result-partial", "relaxed", save_path
        )
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["findingsCount"], 0)

        wb = load_workbook(str(save_path))
        ws = wb.active
        # 受限说明行（第 5 行）应有内容
        restricted_cell = ws.cell(row=5, column=2).value
        self.assertIn("受限", str(restricted_cell))
        # 七列表头保留
        for col_idx, col_name in enumerate(SEVEN_COLUMNS, 1):
            self.assertEqual(ws.cell(row=9, column=col_idx).value, col_name)

    def test_strict_one_with_restricted_note(self):
        """strict 档 1 条，受限说明保留。"""
        result = query_results(self.store, "proj-a", self.task_id, "result-partial", tier="strict")
        self.assertEqual(result["findingsCount"], 1)
        self.assertIn("受限", result["header"]["restrictedNote"])

    def test_reload_after_export_preserves_ids(self):
        """重开切回严格时保留原编号、依据和受限说明。"""
        # 先切 relaxed 导出
        save_relaxed = self.tmp / "export-partial-relaxed2.xlsx"
        export_to_xlsx(
            self.store, "proj-a", self.task_id, "result-partial", "relaxed", save_relaxed
        )
        # 再切回 strict
        result = query_results(self.store, "proj-a", self.task_id, "result-partial", tier="strict")
        self.assertEqual(result["findings"][0]["id"], "01")
        self.assertIn("受限", result["header"]["restrictedNote"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
