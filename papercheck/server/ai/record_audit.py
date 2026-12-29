"""AI15：从有单元格锚点的个体明细中提取可供专家回查的记录差异。"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
import re
from unicodedata import normalize

from .ai04_numeric import ParsedTable
from .findings import CheckResult, SEVERITY_WARNING, make_finding, make_source
from .units import DocumentText, KIND_FOOTNOTE, KIND_HEADING, KIND_PARAGRAPH, KIND_TABLE_CAPTION


_MIN_POINTS = 4
_TABLE = re.compile(r"(?:表|table)\s*(\d+(?:[-.]\d+)*)", re.I)
_SUBJECT = re.compile(
    r"(?:受试者|受试|患者|病例|个体)(?:编号|编码|代码|号|id)?|随机(?:编号|号)|"
    r"(?:subject|patient|participant)(?:id|number|no\.?)?|usubjid|subjid|id"
)
_SAMPLE = re.compile(r"(?:样本|样品|标本)(?:编号|编码|号|id)|(?:sample|specimen)(?:id|no\.?)|pcspid")
_GROUP = re.compile(r"(?:随机化?|计划|治疗|分配)?(?:分组|组别)|组|队列|arm(?:cd)?|group|cohort|randomi[sz]edgroup")
_EXCLUSIVE = re.compile(
    r"(?:组别?|队列)(?:间|相互|彼此)?(?:互斥|互不重叠|无重叠)|互斥(?:的)?(?:分?组|队列)|"
    r"平行(?:分?组|对照|设计|试验)|"
    r"(?:受试者|每人).{0,8}(?:仅|只能|只可).{0,8}(?:一|1)个?组|mutuallyexclusive|parallel-?(?:groups?|arms?|design)"
)
_EXCEPTION = re.compile(
    r"共用|共享|共同对照|同一(?:批|组)?(?:原始|实测|观测)?(?:对照|数据|来源|样本|记录)|"
    r"复用|沿用|引用自|重复(?:引用|列示|展示|解析|使用)|"
    r"交叉(?:试验|设计|给药|研究|分组|期)|(?:双|两|二|多|[2-9])周期.{0,8}交叉|"
    r"转组|换组|重新随机|再随机|二次随机|多阶段分组|析因设计|洗脱期|"
    r"合并单元格|模板|示例|模拟|预测|虚拟|汇总|均值|平均|中位数|"
    r"sharedcontrol|re-?used|crossover|cross-over|switch(?:ed|ing)?arm|re-?randomi[sz]|"
    r"simulat|predict|virtual|summary|mean|median"
)
_ASSAY_EXCEPTION = re.compile(
    r"复测|重测|复验|重分析|再分析|重复(?:检测|测定|测量|采样|进样)|平行样|平行测定|复孔|"
    r"插补|填补|填充|替代值|赋值|低于定量|四舍五入|舍入|显示精度|取整|保留.{0,6}位|"
    r"blq|bql|bloq|lloq|isr|replicate|re-?analy|re-?assay|retest|imput|round(?:ed|ing)"
)
_NEGATION = re.compile(r"(?:未|无|不|没有|非|已排除|not|no|without)(?:采用|进行|发生|使用|存在|经|作)?$")
_OBSERVED = re.compile(r"实测|观测|测定|原始|observed|measured|rawdata")
_METRIC = re.compile(
    r"(?:个体|原始|实测|观测|测定|检测|血药|血浆|血清|全血|药物){0,5}(?:浓度|实测值|观测值|测定值)|"
    r"(?:measured|observed|plasma|drug|blood|serum){0,5}(?:concentration|conc|value)|"
    r"observed|measured|dv|obs|pcorres"
)
_UNIT = re.compile(r"(?:[pnumμ]?g|[pnmuμ]?mol)/(?:[mμud]?l)", re.I)
_TIME_UNIT = r"(?:小时|分钟|天|秒|时|分|h(?:rs?|ours?)?|min(?:utes?)?|d(?:ays?)?|s(?:ec)?)"
_TIME_HEADER = re.compile(
    r"(?:实测|实际|实采|采样|采血|取样|给药后|相对|测定|观测|采集|采样后){0,4}"
    r"(?:时间|时点|时间点|时刻)|(?:actual|sampling|sample|elapsed|observation)?time|tad|t|pctpt"
)
_TIME = re.compile(rf"(?:t=?|给药后)?(\d{{1,9}}(?:\.\d{{1,8}})?)({_TIME_UNIT})?")
_AMOUNT = re.compile(r"\d{1,12}(?:\.\d{1,10})?")
_MISSING = re.compile(r"[-./—–]+|n/?a|n/?d|nan|null|未知|缺失|未(?:测|知|分组|分配)|不详|missing|unassigned")
_DESIGN_FIELDS = re.compile(
    r"研究(?:编号|中心|号|阶段|日)?|试验(?:编号|号|中心|阶段)?|中心(?:号|编号)?|方案号|"
    r".*(?:周期|阶段|访视|访视日|访视号|给药日|给药次数|序列|时期|期别|周期编号|周期号|中心号|中心编号)|"
    r"study(?:id)?|site(?:id)?|period|visit(?:num)?|epoch|sequence|phase|day|occasion|occ|pctpt(?:ref|day)"
)
_METADATA = re.compile(
    r"序号|行号|记录号|pcseq|row|no\.?|姓名|性别|年龄.*|体重.*|身高.*|联系方式|电话|"
    r"name|age|sex|weight|height|gender|pred|ipred|cwres|iwres|wres|res"
)
_UNIT_HEADER = re.compile(r"(?:浓度|结果|测定|数值)?单位|(?:concentration)?units?|pcorresu")
_TIME_UNIT_HEADER = re.compile(r"(?:采样)?时间单位|timeunits?")
_ROW_NOTE = re.compile(r"备注|说明|注释|notes?|comments?|remarks?|(?:数据|记录|结果)(?:来源|类型|性质)|来源")
_SCOPE_MARK = re.compile(
    r"研究|试验|方案号|中心|队列|剂量|给药|周期|访视|阶段|空腹|餐后|分析物|待测物|"
    r"药物|母药|原形药|代谢物|血浆|全血|血清|尿液|基质|制剂|"
    r"第?[一二三四五六七八九十\dixv]+期|\d+(?:\.\d+)?(?:[pnumμ]?g|毫克|微克|克|iu)|"
    r"study|trial|protocol|cohort|dose|period|phase|visit|analyte|metabolite|plasma|serum|fasted|fed"
)


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", normalize("NFKC", text)).casefold()


def _affirmed(pattern, text):
    return any(not _NEGATION.search(text[max(0, m.start() - 12):m.start()])
               for m in pattern.finditer(text))


def _section_scope(text: str) -> str:
    """保留具有研究意义的标题，忽略普通章节和续表的排版差异。"""
    text = normalize("NFKC", text).strip().casefold()
    text = re.sub(r"^(?:第[一二三四五六七八九十\d]+章|附录\s*[a-z\d]*\s+|"
                  r"\d+(?:\.\d+)*(?:[.、](?!\d)\s*|\s+)(?!\s*(?:[pnumμ]?g|毫克|微克|克|iu|期)))", "", text)
    tag = re.sub(r"\((?:续表?|cont(?:inued)?\.?)\)$", "", _norm(text))
    if tag in {"研究背景", "研究结果", "试验结果", "研究方法", "试验设计", "研究设计"}:
        return ""
    return tag if _SCOPE_MARK.search(tag) else ""


def _contexts(doc: DocumentText, tables: list[ParsedTable]):
    """按表号和邻近题注索引说明，避免逐表重复扫描正文或串用下一表的脚注。"""
    units = [u for u in doc.units if not u.unread and u.kind in
             (KIND_PARAGRAPH, KIND_FOOTNOTE, KIND_TABLE_CAPTION, KIND_HEADING)]
    positions = {u.unit_id: i for i, u in enumerate(units) if u.unit_id}
    references = defaultdict(list)
    unlabelled = defaultdict(list)
    captions = defaultdict(list)
    headings = []
    heading = ""
    for u in units:
        if u.kind == KIND_HEADING:
            heading = u.text
        headings.append(u.section or heading)
        if u.kind == KIND_TABLE_CAPTION:
            captions[u.page, _norm(u.text)].append(len(headings) - 1)
            continue
        if u.kind == KIND_HEADING:
            continue
        numbers = _TABLE.findall(u.text)
        for number in set(numbers):
            references[number].append((_section_scope(headings[-1]), u.text))
        if not numbers:
            unlabelled[u.page].append((_section_scope(headings[-1]), u.text))
    seen = set()
    for table in tables:
        if id(table) in seen or not table.cell_ids or not table.header or not table.rows:
            continue
        seen.add(id(table))
        at = positions.get(table.unit_id)
        candidates = captions.get((table.page, _norm(table.caption)), ())
        if at is None and len(candidates) == 1:
            at = candidates[0]
        titles = table.scope_title.split(" / ")
        if at is not None:
            titles.extend(headings[at].split(" / "))
        scopes = {_section_scope(title) for title in titles if title} - {""}
        if at is None and len(candidates) > 1 and not scopes:
            scopes.add(f"@{id(table)}")
        parts = [table.caption, *table.header, *titles]
        title = _TABLE.search(table.caption)
        refs = references.get(title[1] if title else str(table.source_table_no), [])
        parts.extend(text for scope, text in refs if not scope or scope in scopes)
        if at is None:
            parts.extend(text for scope, text in unlabelled.get(table.page, []) if not scope or scope in scopes)
        else:
            for i in (at - 1, at + 1, at + 2):
                if not 0 <= i < len(units):
                    continue
                u = units[i]
                section = _section_scope(headings[i])
                if (u.page != table.page or u.kind in (KIND_TABLE_CAPTION, KIND_HEADING)
                        or (section and section not in scopes)):
                    if i > at:
                        break
                    continue
                if not _TABLE.search(u.text) and (i > at or u.kind != KIND_FOOTNOTE):
                    parts.append(u.text)
        # 每段分别匹配，避免表头或上下段粘连后形成另一个词。
        context = " ".join(_norm(part) for part in parts if part)
        if not _affirmed(_EXCEPTION, context):
            yield table, context, tuple(sorted(scopes))


def _scope(table: ParsedTable, sections: tuple[str, ...]) -> str:
    # 仅去除流水号和续表标记。标题中的研究、药物、基质、周期等信息原样保留。
    title = re.sub(r"^续?(?:表|table)\s*\d+(?:[-.]\d+)*[.:、]?", "", table.caption.strip(), flags=re.I)
    title = _norm(title)
    title = re.sub(r"\((?:续表?|cont(?:inued)?\.?)\)", "", title)
    return "\n".join((*sections, title)) if title else f"@{id(table)}"


def _identifier(text: str) -> str:
    code = _norm(text)
    # 仅接收带数字的短研究代码，避免展示姓名、联系方式及长身份号码。
    if (re.fullmatch(r"(?:受试者|样本|样品|患者)?[a-z0-9][a-z0-9._-]{0,23}", code)
            and 1 <= sum(char.isdigit() for char in code) <= 9):
        return code
    return ""


def _comparison_id(text: str) -> str:
    """Common spelling variants are insufficient evidence of separate subjects.

    Use this only to avoid claiming independence. Do not join records for other
    checks, since the original study's identifier convention can be significant.
    """
    code = re.sub(r"^(受试者|样本|样品|患者)", "", _norm(text))
    code = re.sub(r"(?<=[a-z])[-_](?=\d)", "", code)
    return re.sub(r"\d+", lambda m:m[0].lstrip("0") or "0", code)


def _time_unit(unit: str) -> str:
    if not unit:
        return ""
    if unit.startswith("h") or unit in {"小时", "时"}:
        return "h"
    if unit.startswith("min") or unit in {"分钟", "分"}:
        return "min"
    return "d" if unit.startswith("d") or unit == "天" else "s"


def _unit(text: str) -> str:
    return text.replace("μ", "u")


def _anchor(table: ParsedTable, row: int, col: int) -> str | None:
    # Word 合并格展开后每一格仍可有不同的索引编号，原始观测只有一份。
    merged = table.merged_cells
    if merged and ((row, col) in merged or (0, col) in merged):
        return None
    return table.cell_ids.get((row, col))


@dataclass(slots=True)
class _Cell:
    table: ParsedTable
    row: int
    col: int

    @property
    def text(self):
        return (self.table.rows[self.row - 1] if self.row else self.table.header)[self.col].strip()

    @property
    def loc(self):
        return _anchor(self.table, self.row, self.col)

    def source(self, note):
        return dict(make_source(page=self.table.page, unit_id=self.loc, excerpt=self.text,
                                locator="table_cell", note=note),
                    locationId=self.loc, tableNo=self.table.source_table_no, row=self.row, col=self.col)


@dataclass(slots=True)
class _Entry:
    identity: _Cell
    value: _Cell
    time: _Cell | None = None
    number: Decimal | None = None
    sample: str = ""


@dataclass(slots=True)
class _Profile:
    points: dict[Decimal, _Entry] = field(default_factory=dict)
    repeats: dict[Decimal, list[_Entry]] = field(default_factory=dict)
    complete: bool = True

    def add(self, when: Decimal, item: _Entry):
        raw = normalize("NFKC", item.value.text)
        if (not _AMOUNT.fullmatch(raw) or not item.value.loc or not item.identity.loc or not item.time.loc
                or len({item.identity.loc, item.time.loc, item.value.loc}) != 3):
            self.complete = False
            return
        item.number = Decimal(raw)
        if item.number <= 0:
            self.complete = False
            return
        first = self.points.setdefault(when, item)
        if first is not item and first.value.loc != item.value.loc:
            self.repeats.setdefault(when, [first]).append(item)

    def signature(self):
        if not self.complete or self.repeats or len(self.points) < _MIN_POINTS:
            return None
        values = [item.number for item in self.points.values()]
        if (any(v.as_tuple().exponent > -2 for v in values) or len(set(values)) < 3
                or sum(v * 10 != int(v * 10) for v in values) < 2
                or len({p.value.loc for p in self.points.values()}) != len(values)):
            return None
        # Decimal 只比较数值，另比小数位，避免把显示精度不同的序列合并。
        return tuple((t, p.number, p.number.as_tuple().exponent) for t, p in sorted(self.points.items()))

    def conflicts(self):
        for when, repeats in self.repeats.items():
            groups = defaultdict(list)
            for entry in repeats:
                groups[entry.sample].append(entry)
            for entries in groups.values():
                if len(entries) < 2:
                    continue
                # 对每个显示值取末位半个单位的舍入区间。区间有交集或相接时保留原文。
                edges = []
                for entry in entries:
                    half = Decimal("0.5").scaleb(entry.number.as_tuple().exponent)
                    edges.append((entry.number - half, entry.number + half, entry))
                low = min(edges, key=lambda x: x[1])
                high = max(edges, key=lambda x: x[0])
                if low[1] < high[0] and low[2].value.loc != high[2].value.loc:
                    yield when, low[2], high[2]


@dataclass(frozen=True, slots=True)
class _Scope:
    title: str
    kind: str
    identifier: str
    measure: str
    unit: str
    time_unit: str
    fields: tuple[tuple[str, str], ...]


def _clock_header(text):
    parts = re.fullmatch(rf"(.+?)(?:\(({_TIME_UNIT})\)|\[({_TIME_UNIT})\]|/({_TIME_UNIT}))?", text)
    if parts and _TIME_HEADER.fullmatch(parts[1]):
        return _time_unit(parts[2] or parts[3] or parts[4])
    return None


def _arm(text):
    name = _norm(text)
    if (not re.fullmatch(r"[\w./+-]{1,24}", name) or _MISSING.fullmatch(name)
            or sum(char.isdigit() for char in name) >= 10 or _EXCEPTION.search(name)
            or re.search(r"未入组|退出|脱落|筛选|不适用|汇总|合并|分析集|^([pm]?fas|pps|ss|itt)$", name)):
        return ""
    name = re.sub(r"^(?:组|group|arm)|组$", "", name)
    return {"placebo": "安慰剂", "control": "对照"}.get(name, name)


def _column_indices(headers, pattern):
    return [c for c, h in enumerate(headers) if pattern.fullmatch(h)]


def _wide_times(headers, id_col, clock_unit):
    """时间列须显式带单位，或由编号和时间共用的角标给出单位。"""
    triples, seen, units = [], set(), set()
    for c, h in enumerate(headers):
        match = _TIME.fullmatch(h)
        if not match or not (match[2] or clock_unit):
            continue
        unit = _time_unit(match[2]) or clock_unit
        t = Decimal(match[1])
        if (clock_unit and unit != clock_unit) or t in seen:
            # 重复时点列常来自多层表头。
            return []
        units.add(unit)
        seen.add(t)
        triples.append((id_col, c, c))
    return triples if len(units) == 1 else []


def _collect(table, context, sections, profiles, arms):
    """长表和两种宽表统一成（编号格、时间格、实测值格），原坐标始终保持不变。"""
    headers = [_norm(h) for h in table.header]
    if any(len(row) != len(headers) for row in table.rows):
        return
    bare = [re.sub(rf"[(\[]?{_UNIT.pattern}[)\]]?$", "", h) for h in headers]
    corner = re.fullmatch(rf"(.+?)[/\\](?:采样)?(?:时间|时点|time)\(({_TIME_UNIT})\)", bare[0])
    if corner:
        bare[0] = corner[1]
    if "编号" in bare:
        roles = set(re.findall(r"受试者|样本|样品", _norm(table.caption)))
        if len(roles) == 1:
            bare[bare.index("编号")] = roles.pop() + "编号"
    subjects = _column_indices(bare, _SUBJECT)
    samples = _column_indices(bare, _SAMPLE)
    times = {c: u for c, h in enumerate(headers) if (u := _clock_header(h)) is not None}
    transposed = not (subjects or samples) and list(times) == [0]
    if len(subjects) > 1 or len(samples) > 1 or not (subjects or samples or transposed):
        return
    kind = "受试者" if subjects else "样本"
    if transposed:
        # AI13 已覆盖按队列列示的独立组表。此处须有个体轴证据和短编号。
        if re.search(r"受试者|个体|患者|subject|participant|patient", context):
            kind = "受试者"
        elif not re.search(r"样本|样品|sample|specimen", context):
            return
        if (not all(_identifier(label) for label in bare[1:]) or len(set(bare[1:])) != len(bare) - 1
                or re.search(r"独立.{0,6}(?:队列|组)|independent(?:cohort|group)", context)):
            return
    title = _scope(table, sections)
    identity_axis = kind + "编号" if transposed else bare[(subjects or samples)[0]]
    groups = _column_indices(headers, _GROUP)
    exclusive = bool(subjects and len(groups) == 1 and _affirmed(_EXCLUSIVE, context)
                     and not re.search(r"可重叠|可多选|非互斥|不互斥|允许重复|notmutuallyexclusive", context))
    design_label = "平行分组" if re.search(r"平行|parallel", context) else "互斥分组"
    metrics = _column_indices(bare, _METRIC)
    units = _column_indices(headers, _UNIT_HEADER)
    clock_units = _column_indices(headers, _TIME_UNIT_HEADER)
    declared = {_unit(unit) for unit in _UNIT.findall(" ".join([_norm(table.caption), *headers]))}
    measured = (len(units) <= 1 and len(clock_units) <= 1 and len(declared) <= 1
                and not _affirmed(_ASSAY_EXCEPTION, context)
                and (_affirmed(_OBSERVED, context) or "pcorres" in bare)
                and (declared or units or re.search(r"浓度|concentration|pcorres", context)))
    clock_unit = next(iter(times.values()), _time_unit(corner[2]) if corner else "")
    # 让单位与基质、分析物、给药周期等共同参与配对。未知列同样保留，防止丢失分层。
    measure = "浓度"
    if transposed:
        triples = [(c, 0, c) for c in range(1, len(headers))]
    elif len(times) == 1 and len(metrics) == 1:
        triples = [((subjects or samples)[0], next(iter(times)), metrics[0])]
        measure = bare[metrics[0]]
        if measure in {"实测浓度", "测定浓度", "观测浓度", "原始浓度"}:
            measure = "浓度"
    elif not times and not metrics:
        triples = _wide_times(headers, (subjects or samples)[0], clock_unit)
    else:
        triples = []
    if not measured:
        triples = []
    if not exclusive and not triples:
        return
    if times:
        axis = re.search(r"实际|实采|实测|给药后|相对|actual|elapsed|tad|pctpt", headers[next(iter(times))])
        if axis:
            measure += "/" + axis[0]
    notes = _column_indices(headers, _ROW_NOTE)
    design = _column_indices(headers, _DESIGN_FIELDS)
    events = [c for c, h in enumerate(headers) if h in {"evid", "mdv"}]
    excluded = set(subjects + samples + units + clock_units + notes + events + groups)
    excluded.update(c for triple in triples for c in triple)
    fields = [c for c, h in enumerate(headers) if c not in excluded and not _METADATA.fullmatch(h)]
    unit = next(iter(declared), "")
    for r, row in enumerate(table.rows, 1):
        if any(_affirmed(_EXCEPTION, _norm(row[c])) or _affirmed(_ASSAY_EXCEPTION, _norm(row[c]))
               for c in notes):
            continue
        assignment = tuple(_arm(row[c]) for c in groups)
        if not all(assignment) or any(not _anchor(table, r, c) for c in groups):
            continue
        if exclusive:
            id_cell = _Cell(table, r, subjects[0])
            group = _Cell(table, r, groups[0])
            code = _identifier(id_cell.text)
            stage = tuple((headers[c], _norm(row[c])) for c in design)
            if (code and id_cell.loc and id_cell.loc != group.loc
                    and all(_anchor(table, r, c) for c in design)
                    and all(v and not _MISSING.fullmatch(v) for _, v in stage)):
                arms[title, identity_axis, stage, headers[groups[0]], code, design_label].setdefault(
                    assignment[0], _Entry(id_cell, group))
        if not triples or any(not _anchor(table, r, c) or not re.fullmatch(r"0(?:\.0+)?", row[c].strip())
                              for c in events):
            continue
        conditions = tuple((headers[c], _norm(row[c])) for c in fields)
        if (any(not val or _MISSING.fullmatch(val) for _, val in conditions)
                or any(not _anchor(table, r, c) for c in fields + units + clock_units)):
            continue
        sample = ""
        if subjects and samples:
            sample = _identifier(row[samples[0]])
            if not sample or not _anchor(table, r, samples[0]):
                continue
        row_unit = _unit(_norm(row[units[0]])) if units else unit
        if units and (not _UNIT.fullmatch(row_unit) or (unit and unit != row_unit)):
            continue
        row_clock = clock_unit
        if clock_units:
            text = _norm(row[clock_units[0]])
            if not re.fullmatch(_TIME_UNIT, text) or (clock_unit and _time_unit(text) != clock_unit):
                continue
            row_clock = _time_unit(text)
        for identity, clock, value in triples:
            id_cell = _Cell(table, 0 if transposed else r, identity)
            when = _Cell(table, r if times else 0, clock)
            code = _identifier(bare[identity] if transposed else id_cell.text)
            match = _TIME.fullmatch(_norm(when.text))
            if not code or not match:
                continue
            inline = _time_unit(match[2])
            if inline and row_clock and inline != row_clock:
                continue
            time_unit = inline or row_clock
            # 缺少量纲时仅在同一个物理表中比对，避免跨表猜测换算关系。
            scope = _Scope(title if row_unit and time_unit else f"@{id(table)}", kind, identity_axis, measure,
                           row_unit, time_unit, conditions)
            profiles[scope, assignment, code].add(Decimal(match[1]), _Entry(
                id_cell, _Cell(table, r, value), when, sample=sample))
    # 只有影响当前核查字段的合并格进入范围说明。
    if table.merged_cells:
        checked = set(subjects + groups + design) if exclusive else set()
        if triples:
            checked.update((excluded - set(notes)) | set(fields))
        return any(c in checked for _, c in table.merged_cells)
    return False


def _finding(result, rule, left, right, reason, extra=()):
    cells = [(left.value, "记录一"), (right.value, "记录二"),
             (left.identity, "记录一的编号"), (right.identity, "记录二的编号")]
    if left.time and right.time:
        cells.extend([(left.time, "记录一的时点"), (right.time, "记录二的时点")])
    cells.extend(extra)
    sources = {}
    for cell, note in cells:
        if cell.loc in sources and (sources[cell.loc]["row"], sources[cell.loc]["col"]) != (cell.row, cell.col):
            return
        sources.setdefault(cell.loc, cell.source(note))
    main, *related = sources.values()
    finding = make_finding(
        direction="AI15", local_id=f"AI15-{len(result.findings)+1:04d}", rule_id=rule,
        severity=SEVERITY_WARNING, category="数据完整性", min_tier="standard",
        source=main, related=related, reason=reason,
    )
    result.findings.append(finding)
    return finding


def _format_unit(scope):
    return " " + scope.unit[:-1].replace("u", "μ") + "L" if scope.unit else ""


def _format_time(when, scope):
    return f"{when:f} {scope.time_unit}" if scope.time_unit else f"时点 {when:f}"


def _independent(group):
    """合并同源的测量格或样本号后再计数，保留其余独立编号。"""
    cells, samples, subjects = set(), set(), set()
    for code,profile in group.items():
        subject = _comparison_id(code)
        observations = profile.points.values()
        locations = {p.value.loc for p in observations} | {p.identity.loc for p in observations}
        identifiers = {_comparison_id(p.sample) for p in observations if p.sample}
        if subject not in subjects and cells.isdisjoint(locations) and samples.isdisjoint(identifiers):
            cells.update(locations)
            samples.update(identifiers)
            subjects.add(subject)
            yield profile.points


def _profiles(result, profiles):
    matches = defaultdict(dict)
    for (scope, _, code), profile in profiles.items():
        conflicts = list(profile.conflicts())
        if conflicts:
            when, a, b = conflicts[0]
            other = f"同一编号另有 {len(conflicts)-1} 处同类差异。" if len(conflicts) > 1 else ""
            _finding(result, "AI15-R02-VALUE-CONFLICT", a, b,
                     f"{scope.kind}编号 {a.identity.text} 在 {_format_time(when, scope)} 的两处实测值分别为"
                     f" {a.value.text} 和 {b.value.text}{_format_unit(scope)}，按各自小数位估算的舍入区间分离。"
                     f"{other}请核对原始记录、复测说明及最终采用值。")
        signature = profile.signature()
        if signature:
            # 不同组中两个独立编号也可核对，同一编号仅计一次。
            matches[scope, signature].setdefault(code, profile)
    for (scope, signature), group in matches.items():
        if len(group) < 2:
            continue
        # 同一整段只列一次，避免多名对象两两组合产生大量重复意见。
        independent = list(_independent(group))
        if len(independent) < 2:
            continue
        left, right = independent[:2]
        first, last = signature[0][0], signature[-1][0]
        a, b = left[first], right[first]
        names = f"{scope.kind}编号 {a.identity.text} 与 {b.identity.text}"
        if len(independent) > 2:
            names = f"{len(independent)} 个编号（如{names}）"
        examples = "、".join(f"{_format_time(t, scope)} 为 {left[t].value.text}{_format_unit(scope)}"
                            for t in (first, last))
        item = _finding(result, "AI15-R01-PROFILE-REUSE", a, b,
                 f"{names} 在 {len(signature)} 个相同时点的实测值和显示精度逐点相同"
                 f"（{examples}）。请核对原始记录、编号对应关系及数据共用说明。",
                 [(left[last].value, "首处末时点"), (right[last].value, "对照末时点")])
        # Local-only provenance. The readable finding shows the two endpoints.
        # A provider may cite interior points or their headers too, including
        # long-form data with one row per measurement. Never trust all columns
        # merely because a verified value occurs on the same row.
        if item:
            verified = set()
            for profile in (left,right):
                for point in profile.values():
                    for cell in (point.value,point.time,point.identity):
                        verified.add(cell.loc)
                        verified.add(_anchor(cell.table,0,cell.col))
            item["profileCellIds"] = sorted(verified - {None,""})


def check_record_audit(doc: DocumentText, tables: list[ParsedTable]) -> CheckResult:
    """本地一次核对个体记录。仅输出有两处原始定位的标准档提示。"""
    result = CheckResult("AI15")
    profiles = defaultdict(_Profile)
    arms = defaultdict(dict)
    skipped = 0
    for table, context, sections in _contexts(doc, tables):
        if _collect(table, context, sections, profiles, arms):
            skipped += 1
    if skipped:
        result.notes.append(f"个体记录核对有 {skipped} 张表涉及合并单元格，已跳过依赖这些单元格的比较。")
    _profiles(result, profiles)
    for key, group in arms.items():
        if len(group) > 1:
            a, b, *_ = group.values()
            if a.value.loc != b.value.loc:
                _finding(result, "AI15-R03-ARM-CONFLICT", a, b,
                         f"{key[-1]}记录中，受试者编号 {a.identity.text} 分别列入「{a.value.text}」"
                         f"和「{b.value.text}」。请核对随机分组表、编号及阶段或转组说明。")
    return result
