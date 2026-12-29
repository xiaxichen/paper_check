"""只读材料快照。快照路径只用于打开文件，所有定位均使用材料内的相对名称。

预检只取样本，正式核对重新读取。表格行同时给出可读摘录和按原值定位的字段。
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
import posixpath
import re
import unicodedata
from zipfile import ZipFile

from lxml import etree
from openpyxl.utils.cell import column_index_from_string, get_column_letter
import pymupdf

from .caption_role import DISPLAY_CODE
from .local_files import reading
from .pdfvision import _RENDER_LOCK


_MIB = 1024 ** 2
MAX_FILE_BYTES = 200 * _MIB
MAX_PARTS = 3_000
MAX_EXPANDED_BYTES = 500 * _MIB
MAX_XML_BYTES = 128 * _MIB
MAX_CELL_CHARS = 1_024
MAX_COLUMNS = 128
MAX_ROWS = 16_000
MAX_CHARS = 2_000_000
MAX_FIELDS = 80_000
MAX_PAGES = 400
MAX_SHEETS = 64


class _Limit(Exception):
    """A named reading limit. Never interpolate underlying parser exceptions."""


def _clean(value: str) -> str:
    return " ".join(value.split())


class _Reader:
    def __init__(self, preview: bool):
        self.preview = preview
        self.rows = []
        self.sheets = []
        self.limited = []
        self.chars = self.fields = 0
        self.max_rows = 512 if preview else MAX_ROWS
        self.max_chars = 60_000 if preview else MAX_CHARS
        self.max_fields = 2_000 if preview else MAX_FIELDS

    def note(self, reason):
        if reason in self.limited:
            return
        if len(self.limited) < 12:
            self.limited.append(reason)
        elif len(self.limited) == 12:
            self.limited.append("其余受限项已省略。")

    def put(self, text: str, location: str, fields=None):
        if not text:
            return
        if len(self.rows) >= self.max_rows:
            raise _Limit(f"读取达到 {self.max_rows} 行，后续内容待核。")
        self.chars += len(text)
        if self.chars > self.max_chars:
            raise _Limit(f"摘录达到 {self.max_chars} 字符上限，后续内容待核。")
        self.fields += len(fields or ())
        if self.fields > self.max_fields:
            raise _Limit(f"表格达到 {self.max_fields} 个字段上限，后续内容待核。")
        self.rows.append({"text": text, "location": location, "fields": fields or []})


_NUMBER = re.compile(r"^[<>=≤≥~约±+\-−（(\s]*(?:\d|\.\d)")
_UNIT = re.compile(r"(?:例|人|名|个|次|条|份|天|周|岁|%|％|小时|分钟|(?:[μµunmk]?g|[mμµu]?L|h|min)(?:/\w+)?)$", re.I)
_ID_COLUMN = re.compile(r"编号|编码|标识|序号|\b(?:id|usubjid|subjid)\b", re.I)


class _Table:
    """Share row/column semantics across Word tables, PDF grids and spreadsheets."""

    def __init__(self, reader: _Reader, name: str, *, excel=False):
        self.reader = reader
        self.name = name
        self.excel = excel
        self.headers = {}

    def add(self, row: int, cells: dict[int, str]):
        values = {}
        for col, value in cells.items():
            if col > MAX_COLUMNS:
                self.reader.note(f"仅提取前 {MAX_COLUMNS} 列。")
                break
            value = _clean(value or "")
            if len(value) > MAX_CELL_CHARS:
                self.reader.note(f"已跳过超过 {MAX_CELL_CHARS} 字符的长单元格。")
            elif value:
                values[col] = value
        if not values:
            self.headers = {}
            return
        first, last = min(values), max(values)
        if self.excel:
            loc = f"{self.name}!{get_column_letter(first)}{row}"
            if first != last:
                loc += f":{get_column_letter(last)}{row}"
        else:
            loc = f"{self.name} 第 {row} 行"
        numeric = {col for col, v in values.items() if _NUMBER.match(v)}
        raw = " | ".join(values.values())
        if len(values) <= 2 and _ids(_key(raw)):
            self.headers = {}
            self.reader.put(raw, loc)
            return
        # A one-cell title can precede a whole header row. A key/value row
        # starting immediately with data needs no synthetic header.
        if not numeric and (not self.headers or len(self.headers) == 1 < len(values)
                            or any(v in ("指标", "项目", "参数", "组别", "单位") for v in values.values())):
            self.headers = values
            self.reader.put(raw, loc)
            return
        units = {col for col, v in values.items() if self.headers.get(col, "").lower()
                 in ("单位", "unit", "units") or _UNIT.fullmatch(v)}
        unit = next((values[col] for col in values if col in units), "")
        labels = []
        for col, value in values.items():
            header = self.headers.get(col, "")
            if col in units:
                continue
            if header in ("组", "组别", "分组", "队列", "阶段", "周期", "中心", "场景"):
                kind = "组" if "组" in header else header
                if kind not in value and value not in ("合计", "总计", "全部", "全体", "总体"):
                    value = value + kind if kind == "组" else kind + value
            elif col in numeric and not _ID_COLUMN.search(header):
                continue
            labels.append(value)
        fields = []
        text = []
        for col, value in values.items():
            header = self.headers.get(col, "")
            text.append(f"{header}={value}" if header else value)
            if (col not in numeric or _ID_COLUMN.search(header) or col in units
                    or header in ("组", "组别", "分组", "队列", "阶段", "周期", "中心", "场景")):
                continue
            label = " ".join(dict.fromkeys([*labels[:3], header])).strip()
            if unit and unit not in label:
                label += f"（{unit}）"
            address = (f"{self.name}!{get_column_letter(col)}{row}" if self.excel
                       else f"{loc} 第 {col} 列")
            fields.append({"label": label[:300], "value": value, "location": address})
        self.reader.put(" | ".join(text), loc, fields)


# OOXML 部件只在压缩包内按名称读取。跳过嵌入对象、超链接、外部关系和公式正文。
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_RID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


def _xml(package: ZipFile, name: str, tags):
    """Stream selected records and discard them before parsing the next block."""
    if package.getinfo(name).file_size > MAX_XML_BYTES:
        raise _Limit(f"Office 数据部件超过 {MAX_XML_BYTES // _MIB} MiB，已跳过。")
    with package.open(name) as source:
        for _, node in etree.iterparse(source, tag=tags, no_network=True,
                                       resolve_entities=False, load_dtd=False):
            # A Word cell owns its paragraphs until the row is emitted.
            if node.tag.startswith(_W) and next(node.iterancestors(_W + "tc"), None) is not None:
                continue
            yield node
            node.clear()
            parent = node.getparent()
            while node.getprevious() is not None:
                del parent[0]


def _word_text(paragraph):
    return _clean("".join(n.text if n.tag == _W + "t" else " "
                          for n in paragraph.iter(_W + "t", _W + "tab", _W + "br")
                          if n.text is not None or n.tag != _W + "t"))


def _docx(package: ZipFile, reader: _Reader):
    # Count empty paragraphs as well so the location follows Word's body order.
    para = table_no = 0
    row = 0
    for node in _xml(package, "word/document.xml", (_W + "p", _W + "tr", _W + "tbl")):
        if node.tag == _W + "p":
            para += 1
            reader.put(_word_text(node), f"第 {para} 段")
            continue
        if node.tag == _W + "tbl":
            row = 0
            continue
        if not row:
            table_no += 1
            table = _Table(reader, f"表 {table_no}")
        row += 1
        cells = {}
        col = 1
        for tc in node.iterchildren(_W + "tc"):
            cells[col] = " ".join(_word_text(p) for p in tc.iter(_W + "p"))
            span = tc.find(f"{_W}tcPr/{_W}gridSpan")
            col += max(1, int(span.get(_W + "val", "1"))) if span is not None else 1
        table.add(row, cells)


def _rich_text(node):
    return "".join(t.text or "" for t in node.iter(_S + "t")
                   if t.getparent().tag != _S + "rPh")


def _spreadsheet(package: ZipFile, reader: _Reader):
    links = {}
    for rel in _xml(package, "xl/_rels/workbook.xml.rels", "{*}Relationship"):
        if rel.get("TargetMode", "Internal") != "Internal":
            continue
        target = posixpath.normpath(posixpath.join("xl", rel.get("Target", ""))).lstrip("/")
        if target.startswith("xl/worksheets/") and target.endswith(".xml"):
            links[rel.get("Id")] = target
    sheets = []
    maximum = 24 if reader.preview else MAX_SHEETS
    for sheet in _xml(package, "xl/workbook.xml", _S + "sheet"):
        if len(sheets) >= maximum:
            reader.note(f"仅读取前 {maximum} 张工作表。")
            break
        name = sheet.get("name", "")
        reader.sheets.append(name)
        if sheet.get(_RID) in links:
            sheets.append((name, links[sheet.get(_RID)]))
        else:
            reader.note(f"工作表“{name}”缺少内部数据。")
    shared = []
    if "xl/sharedStrings.xml" in package.namelist():
        limit = 12_000 if reader.preview else 150_000
        for item in _xml(package, "xl/sharedStrings.xml", _S + "si"):
            if len(shared) >= limit:
                reader.note(f"仅读取前 {limit} 条共享字符串。")
                break
            shared.append(_rich_text(item)[:MAX_CELL_CHARS + 1])
    for name, target in sheets:
        table = _Table(reader, name, excel=True)
        previous = 0
        for ordinal, row in enumerate(_xml(package, target, _S + "row"), 1):
            if reader.preview and ordinal > 20:
                reader.note("每张工作表预检前 20 行。")
                break
            number = int(row.get("r", previous + 1))
            if number > previous + 1:
                table.headers = {}
            previous = number
            cells = {}
            col = 0
            for cell in row.iterchildren(_S + "c"):
                ref = cell.get("r", "")
                col = column_index_from_string(ref.rstrip("0123456789")) if ref else col + 1
                if col > MAX_COLUMNS:
                    reader.note(f"仅提取前 {MAX_COLUMNS} 列。")
                    break
                kind = cell.get("t", "n")
                value = cell.findtext(_S + "v", "")
                if cell.find(_S + "f") is not None and not value:
                    reader.note(f"{name}!{ref} 公式缺少缓存值，已跳过。")
                    continue
                if kind == "e":
                    reader.note(f"{name}!{ref} 含 Excel 错误值，已跳过。")
                    continue
                if kind == "inlineStr":
                    value = _rich_text(cell)
                elif kind == "s":
                    if not value.isdecimal() or int(value) >= len(shared):
                        reader.note(f"{name}!{ref} 缺少共享文本，已跳过。")
                        continue
                    value = shared[int(value)]
                elif kind == "b":
                    value = {"1": "TRUE", "0": "FALSE"}.get(value, "")
                cells[col] = value
            table.add(number, cells)


def _pdf(source, reader: _Reader):
    from .pdfparse import PDFParseEngine, PageIndex

    # Only the native text and table passes are used. No rendering, OCR, model,
    # project directory or page cache is needed for a material snapshot.
    engine = PDFParseEngine(None)
    with _RENDER_LOCK, pymupdf.open(stream=source.read(), filetype="pdf") as doc:
        if not doc.is_pdf or doc.needs_pass:
            raise _Limit("PDF 加密或格式异常，无法提取。")
        maximum = 12 if reader.preview else MAX_PAGES
        pages = range(min(maximum, doc.page_count))
        if doc.page_count > maximum:
            if reader.preview:
                pages = [*range(9), *range(doc.page_count - 3, doc.page_count)]
                reader.note("PDF 预检前 9 页和末 3 页。")
            else:
                reader.note(f"PDF 仅读取前 {maximum} 页。")
        for i in pages:
            prefix = f"第 {i + 1} 页"
            try:
                page = doc[i]
                index = PageIndex(pageNo=i + 1, width=page.rect.width, height=page.rect.height)
                index.textLines = engine._extract_page_text(page, i + 1)
                if not index.textLines:
                    reader.note(f"{prefix}缺少文本层，需核对原页。")
                    continue
                if not reader.preview:
                    index.tables = engine._extract_tables(page)
                    engine._layout(page, index)
                for line in index.textLines:
                    if line.zone != "table":
                        reader.put(line.text, f"{prefix} 第 {line.lineNo} 行")
                for tab in index.tables:
                    table = _Table(reader, f"{prefix} 表 {tab.tableNo}")
                    for n, values in enumerate(tab.data, 1):
                        table.add(n, dict(enumerate(values, 1)))
            except _Limit:
                raise
            except Exception:
                reader.note(f"{prefix}提取异常，需核对原页。")


def read_material(file: Path, path: str, *, preview: bool = False) -> dict:
    """Extract from the supplied snapshot, even when its name has no extension."""
    reader = _Reader(preview)
    suffix = PurePosixPath(path).suffix.lower()
    try:
        if file.lstat().st_size > MAX_FILE_BYTES:
            raise _Limit(f"材料超过 {MAX_FILE_BYTES // _MIB} MiB，已跳过。")
        with reading(file) as source:
            if suffix == ".pdf":
                _pdf(source, reader)
            elif suffix in (".xlsx", ".docx"):
                with ZipFile(source) as package:
                    parts = package.infolist()
                    if len(parts) > MAX_PARTS or sum(p.file_size for p in parts) > MAX_EXPANDED_BYTES:
                        raise _Limit("Office 包超过 3000 个部件或解压后超过 500 MiB，已跳过。")
                    if any(p.flag_bits & 1 for p in parts):
                        raise _Limit("Office 文件已加密，已跳过。")
                    (_docx if suffix == ".docx" else _spreadsheet)(package, reader)
            else:
                raise _Limit("仅提取 DOCX、PDF、XLSX 材料。")
    except _Limit as exc:
        reader.note(str(exc))
    except Exception:
        reader.note("读取受限，请检查快照是否可读、已加密或损坏。")
    if not reader.rows and not reader.limited:
        reader.note("未提取到可核对的文字或表格数据。")
    return {"path": path, "rows": reader.rows, "limited": reader.limited, "sheets": reader.sheets}


# 角色判断只看文档自身。关联判断随后逐份使用报告中的线索。
_REPORT = re.compile(r"报告(?!表|单|清单|模板|填写)|总结稿|主稿|主文稿|正文|研究总结|"
                     r"(?<![a-z])(?:csr|report|manuscript|main)(?![a-z])")
_SUPPORT = re.compile(
    r"附[件录表图]|补充材料|支持材料|佐证|指标定义|变量定义|术语表|口径说明|共用说明|"
    r"底表|源数据|原始(?:数据|记录)|明细|汇总表|核对表|"
    r"病例报告表|统计分析计划|试验方案|研究方案|方案修订|知情同意|说明书|操作手册|数据字典|"
    r"参数表|数据集|清单|统计输出|模型输出|参考文献|签字页|^方案|^数据(?:表|汇总|说明|$)|^表\s*[a-z]?\s*\d|"
    r"(?<![a-z])(?:appendix|annex|attachment|supplement\w*|protocol|listing|dataset|data|"
    r"tables?|sap|crf|tlf|output)(?![a-z])")
_SECTIONS = re.compile(r"摘要|研究目的|研究方法|研究设计|统计方法|研究结果|分析结果|模拟结果|讨论|结论|"
                       r"abstract|objective|methods|results|discussion|conclusion")
_NARRATIVE = re.compile(r"本(?:研究|试验|次分析|报告|模型)|共(?:计)?(?:纳入|入组|筛选)|"
                        r"研究表明|结果显示|this (?:study|trial|analysis)|we (?:studied|included|enrolled)")
_STUDY = re.compile(
    r"(?:研究|试验|项目|方案|协议|study|trial|protocol)\s*"
    r"(?:编\s*号|登记号|代号|代码|号|id|number|no\.?|code)\s*[=:为#|]*\s*"
    r"([a-z\d]{1,18}(?:[-_/.][a-z\d]{1,15}){0,5})")
_CODE = re.compile(r"(?<![a-z\d])(?:[a-z]{1,12}[-_]\d{1,9}|[a-z]{1,10}\d{3,9})"
                   r"(?:-(?!(?:ppk|pbpk|report|csr|data|v\d+)(?![a-z\d]))[a-z\d]{1,8})*(?![a-z\d])")
_DISPLAY = re.compile(
    r"(表|(?<![a-z])table|(?<![a-z])t(?=\d+\.)|图|figure|附件|附录|appendix|listing)\s*"
    r"(" + DISPLAY_CODE + r"|[一二三四五六七八九十甲乙丙丁])", re.I)
_DOMAINS = {
    "PPK": r"(?<![a-z])(?:poppk|ppk|nonmem|focei?)(?![a-z])|群体药(?:代|物代谢)|"
           r"population\s*(?:pk|pharmacokinetic)|非线性混合效应|协变量筛选|个体间变异",
    "PBPK": r"pbpk|生理药代|生理学药代|生理药动|physiologically\s*based|虚拟人群|虚拟队列|simcyp",
    "临床": r"临床试验|临床研究|不良事件|随机分组|安慰剂|clinical (?:study|trial)|"
            r"(?<![a-z])(?:csr|adsl|adae|crf)(?![a-z])",
}
_TOPICS = {
    "入组人数": r"入组|纳入|受试者处置|受试者流转|人数|例数|样本量|筛选|脱落|enrol|disposition|adsl",
    "分析集": r"分析集|分析人群|数据构成|观测记录",
    "安全性": r"安全性|不良事件|不良反应|adverse event|safety|adae",
    "疗效": r"疗效|有效性|研究终点|有效率|efficacy|endpoint",
    "基线": r"人口学|基线|demographic|baseline",
    "协变量": r"协变量|covariate",
    "模型诊断": r"bootstrap|自助法|预测检验|vpc|诊断图",
    "生理参数": r"器官|生理参数|酶活性|生理模型",
    "虚拟人群": r"虚拟人群|虚拟队列|虚拟受试者|virtual population",
    "预测与实测": r"预测值|实测值|预测比|模拟场景|模拟结果|预测结果",
    "药物相互作用": r"相互作用|ddi",
    "药代参数": r"药代参数|药动学参数|auc|cmax|清除率",
    "浓度": r"血药浓度|浓度数据|浓度记录|采样时点|concentration",
}


def _key(value: str):
    return unicodedata.normalize("NFKC", value).casefold().translate(
        str.maketrans({"\\": "/", "–": "-", "—": "-", "‑": "-"}))


def _ids(value: str):
    return {code.upper().replace("_", "-") for code in _STUDY.findall(value)
            if any(c.isdigit() for c in code)}


def _codes(value: str):
    return {code.upper().replace("_", "-") for code in _CODE.findall(value)
            if not re.match(r"^(?:v|ver|version|sheet|t|table|fig|figure|auc|cyp|page)[-_]?\d", code)}


def _displays(value: str):
    types = {"table": "表", "t": "表", "figure": "图", "appendix": "附录"}
    return {types.get(kind, kind) + re.sub(r"\s+", "", code).upper()
            for kind, code in _DISPLAY.findall(value)}


def _classify(name, lines, rows):
    if name.suffix == ".xlsx":
        return "support", "Excel 工作表，作为核对数据。"
    title = next((s for s in lines[:4] if len(s) <= 100 and not _NARRATIVE.search(s)
                  and not re.search(r"[。!?]|\.(?:xlsx|docx|pdf)", s)), "")
    if _SUPPORT.search(name.stem) or _SUPPORT.search(title) and not _REPORT.search(name.stem):
        return "support", "文件名或标题标明附表、方案或支持材料。"
    if _REPORT.search(name.stem):
        return "report", "文件名标明报告或正文。"
    if any(_REPORT.search(s) and len(s) <= 100 and not re.search(r"[。!?]|\.(?:docx|pdf)", s)
           for s in lines[:5]):
        return "report", "文档开头含报告标题。"
    sample = "\n".join(lines)
    if len(set(_SECTIONS.findall(sample))) >= 2 or _NARRATIVE.search(sample):
        return "report", "正文含研究叙述、研究方法或结果与结论。"
    if any(r["fields"] for r in rows) or _SUPPORT.search(str(name.parent)):
        return "support", "材料以表格为主，或位于附件目录。"
    return "uncertain", "尚缺少报告标题或明确的附件标识，请确认用途。"


@dataclass
class _Profile:
    info: dict
    name: PurePosixPath
    text: str
    sheets: set[str]
    studies: set[str]
    displays: set[str]
    domains: set[str]
    topics: set[str]
    mentioned: set[str] = field(default_factory=set)

    @property
    def path(self):
        return self.info["path"]


def _profile(item):
    path = item["path"]
    name = PurePosixPath(_key(path))
    sample = read_material(Path(item["file"]), path, preview=True)
    rows = sample["rows"]
    lines = [_key(r["text"]) for r in rows]
    text = "\n".join(lines)
    sheets = {_key(s) for s in sample["sheets"]}
    role, reason = _classify(name, lines, rows)
    info = {"path": path, "size": item["size"], "role": role, "reason": reason,
            "limited": sample["limited"]}
    # A study code inside a quoted filename is not the report's own identifier.
    heading = "\n".join(line for line in lines[:6] if not re.search(
        r"\.(?:docx|xlsx|pdf)|受试者编号|受试者id|个体编号|患者编号|subject ?id|usubjid|subjid", line))
    identity = "\n".join([name.stem, *sorted(sheets)])
    studies = (_ids(text) or _ids(identity) or _codes(identity) or _codes(heading)
               or _codes(str(name.parent)))
    info["studyIds"] = sorted(studies)[:8]
    content = identity + "\n" + text
    domains = {key for key, pattern in _DOMAINS.items() if re.search(pattern, content)}
    if len(domains) > 1:
        domains.discard("临床")
    topics = {key for key, pattern in _TOPICS.items() if re.search(pattern, content)}
    return _Profile(info, name, text, sheets, studies, _displays(content), domains, topics)


def _citation(report, support):
    """Prefer a cited path over a basename, even across neighbouring directories."""
    name = support.name
    relative = name.relative_to(report.name.parent, walk_up=True).as_posix()
    if any("/" in token and token in report.text for token in (str(name), relative)):
        return 6, "报告正文指明材料路径。"
    if name.name in report.mentioned:
        return 5, "报告正文引用了文件名。"
    for token in [name.stem, *sorted(support.sheets)]:
        if len(token) < 3 or token in ("汇总表", "汇总数据", "原始数据", "支持材料"):
            continue
        if token in report.text and re.search(
                r"(?:详?见|引用|来自|来源|参照|参阅|依据|工作表|sheet|附表|附件|《)\s*[:“\"《「]*\s*"
                + re.escape(token), report.text):
            return 4, "报告点名了材料或工作表。"
    return 0, ""


def _proximity(a, b):
    parts = a.parent.parts
    other = b.parent.parts
    shared = 0
    for left, right in zip(parts, other):
        if left != right:
            break
        shared += 1
    return 2 * shared - len(parts) - len(other)


def _match(report: _Profile, support: _Profile):
    cite, reason = _citation(report, support)
    study = report.studies & support.studies
    if report.studies and support.studies and not study:
        return None
    display = report.displays & support.displays
    domain = report.domains & support.domains
    topic = report.topics & support.topics
    near = _proximity(report.name, support.name)
    if not cite:
        if report.domains and support.domains and not domain:
            return None
        if support.displays and report.displays and not display:
            return None
        if display:
            cite, reason = 3, f"报告和材料均标有{sorted(display)[0]}。"
        elif study:
            cite, reason = 2, f"研究或试验编号一致（{sorted(study)[0]}）。"
        elif topic:
            cite, reason = 1, f"报告及材料均涉及{sorted(topic)[0]}。"
        elif domain:
            cite, reason = 1, f"专业内容吻合（{sorted(domain)[0]}）。"
        elif (near >= -1 and not support.displays and not support.studies
              and not support.domains and not support.topics):
            reason = "相邻目录的支持材料，建议核对用途。"
        else:
            return None
    rank = (cite, bool(study), bool(display), len(domain), len(topic), near)
    return rank, reason


def plan_materials(items: list[dict], *, roles=None) -> dict:
    """Infer roles first, then resolve each report's citations within this batch."""
    profiles = [_profile(item) for item in items]
    explicit = roles or {}
    for p in profiles:
        if p.path in explicit:
            p.info.update(role=explicit[p.path], reason="沿用提交时手动确认的文件用途。")
    reports = [p for p in profiles if p.info["role"] == "report"]
    unknown = [p for p in profiles if p.info["role"] == "uncertain" and p.path not in explicit]
    if not reports and len(unknown) == 1 and unknown[0].text:
        reports = unknown
        reports[0].info.update(role="report", reason="本组唯一含正文的候选文档，请确认报告身份。")
    # Mask longer filenames before searching for shorter suffixes. For instance
    # “随机数据.xlsx” alone provides no evidence for a separate “数据.xlsx”.
    names = sorted({p.name.name for p in profiles}, key=len, reverse=True)
    for report in reports:
        text = report.text
        for name in names:
            if name in text:
                report.mentioned.add(name)
                text = text.replace(name, "\0")
    # A referenced record can contain prose such as “本研究共纳入…”. Prefer
    # its explicit use as evidence unless the document itself looks like a report.
    for source in reports:
        if (source.path in explicit or _REPORT.search(source.name.stem) or _REPORT.search(source.text[:150])
                or len(set(_SECTIONS.findall(source.text))) >= 2):
            continue
        if any(source.name.name in other.mentioned and other.name.name not in source.mentioned
               for other in reports if other is not source):
            source.info.update(role="support", reason="另一份报告点名引用该记录，未见独立报告标题。")
    reports = [p for p in reports if p.info["role"] == "report"]
    for source in unknown:
        if source not in reports and any(_citation(report, source)[0] for report in reports):
            source.info.update(role="support", reason="报告正文点名引用了该材料。")
    supports = [p for p in profiles if p.info["role"] == "support"]
    choices = defaultdict(list)
    for report in reports:
        by_name = defaultdict(list)
        for support in supports:
            match = _match(report, support)
            if match:
                rank, reason = match
                by_name[support.name.name].append((rank, support.path, reason))
        # Duplicate basenames require an unambiguous path, study or proximity.
        for candidates in by_name.values():
            best = max(c[0] for c in candidates)
            selected = [c for c in candidates if c[0] == best or c[0][0] == 6]
            if len(selected) > 1 and best[0] != 6:
                report.info["limited"].append("多份同名支持材料的线索相同，请确认引用路径。")
                continue
            for rank, path, reason in selected:
                choices[path].append((rank, report.path, reason))
    links = defaultdict(list)
    for path, candidates in choices.items():
        best = max(c[0] for c in candidates)
        for rank, report_path, reason in candidates:
            # Sharing needs a specific citation, matching table or study.
            # A weak directory/topic fallback can only go to a unique best match.
            if rank[0] < 2 and (rank != best or sum(c[0] == best for c in candidates) > 1):
                continue
            links[report_path].append((rank, path, reason))
    plans = []
    for report in reports:
        matches = sorted(links[report.path], key=lambda x: x[0], reverse=True)
        refs = [{"path": path, "reason": reason} for rank, path, reason in matches
                if rank[0] or matches[0][0][0] == 0]
        plans.append({"path": report.path, "references": refs})
    return {"files": [p.info for p in profiles], "reports": plans}
