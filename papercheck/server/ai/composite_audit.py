"""AI27：同一宽表内多列实测组合、个人填报组合及独立人群统计量的逐项核对。"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
import re
from unicodedata import normalize

from .ai04_numeric import ParsedTable
from .findings import CheckResult, SEVERITY_WARNING, make_finding
from .record_audit import (
    _ASSAY_EXCEPTION, _Cell, _EXCEPTION, _METADATA, _MISSING, _ROW_NOTE, _SAMPLE, _SUBJECT,
    _TABLE, _affirmed, _anchor, _comparison_id, _identifier, _norm, _section_scope, _time_unit,
)
from .units import DocumentText, KIND_FOOTNOTE, KIND_HEADING, KIND_PARAGRAPH, KIND_TABLE_CAPTION


_MIN_POINTS = 3
_PERSON = re.compile(r"受试|患者|病例|个体|参与者|志愿者|研究对象|subject|patient|participant|volunteer")
_PERSON_HEADER = re.compile(r"(?:参与者|志愿者|研究对象|病人|volunteer)(?:编号|编码|号|id|no\.?)?")
_ORIGIN = re.compile(r"(?:原始)?(?:来源|记录|样本|设备|账号|账户|日记|source|record|account|device)(?:编号|编码|号|id)")
_GROUP = re.compile(
    r"(?:资料|数据|样本|人群|患者|受试者|队列|研究|文献|样品|独立)?"
    r"(?:组别|分组|组|来源|来历|中心|队列|群体|人群|研究|出处|机构|批次|数据集|试验)(?:名称|名|编号|id|地)?|"
    r"(?:data)?(?:source|cohort|study|group|population|arm|site)(?:id|name)?"
)
_SIZE = re.compile(r"(?:样本量|样本数|例数|人数|受试者数|n|samplesize)(?:\((?:例|人|n|样本量|例数)\))?")
_OBSERVED = re.compile(
    r"实测|原始(?:记录|数据|测量|测定|明细|采集|读数|尿量|体积|观测|浓度)|实际(?:测定|采集|测量|观测)|"
    r"自填|自报|自述|自记|自评|(?:各自|自行|独立|本人|亲自)(?:逐[日天晚次]|每天|每日)?(?:填|记录|报告)|"
    r"(?:受试者|患者|参与者|志愿者)(?:本人|直接|自行|逐日|每日|各自){0,2}(?:填写|填报|录入|报告)|"
    r"measured|observed|raw(?:data|records?|measurements?)|self-?(?:reported|recorded|completed)"
)
_INDEPENDENT = re.compile(
    r"独立的?(?:不同)?(?:来源|队列|人群|群体|样本|受试者|分?组|研究|试验|中心|数据集)"
    r"(?!者|员|人员|团队|t检验|检验|分析)|"
    r"(?:两组|各组|组间|两项研究|两项试验|队列|人群|群体|样本|受试者|来源|数据集|"
    r"(?:入组|纳入|入选|研究|招募)(?:的)?(?:对象|患者|人群))"
    r"(?:间|之间|均|且|各自|为|彼此|相互|完全|互相){0,3}"
    r"(?:独立(?!性|检测|分析|评估|测定|报告|计算|填写|验证|审查|审核|判读)|互不重叠|无重叠)|"
    r"independent(?:cohorts?|groups?|populations?|sources?|studies|samples?|trials?)|"
    r"(?:cohorts?|groups?|samples?|populations?|sources?)(?:are|were)?independent"
)
_STAT = re.compile(r"(?:均值|均数|平均值?|mean|x̄)[(,、和与及/±]*(?:标准差|sd|standarddeviation|s(?=[),。]|$))")
_SKIP = re.compile(
    r"同一(?:批|份|个|组|名|种|位)?(?:患者|受试者|个体|人|账号|账户|设备|记录|人群|队列|样本|数据|来源)|"
    r"同源|来源相同|别名|重新编号|重复编号|重复导出|重复录入|双人录入|共享|共用|配对|匹配设计|前后对照|自身对照|"
    r"(?:联合|共同|合并)(?:统计|汇总|分析)|(?:部分|存在|可能)重叠|人群重叠|"
    r"占位|默认|预填|代填|代录|补录|教学|演示|培训|测试数据|合成数据|近似|统一赋值|预设|固定值|计划值|"
    r"替代值|估算|推算|理论值|编码值|取值范围|(?<!时间)(?<!采样)区间|置信限|分位数|标准误|比值|比率|比数|"
    r"(?:浓度|体积|尿量|含量|剂量|指标)(?:之比|比|范围)|"
    r"(?:单位|口径|格式|时点)(?:各?不[同一]|有异)|不同(?:的)?(?:单位|口径|格式)|"
    r"非独立|不独立|不确定|可能为|假设|是否独立|独立性|拟采用|计划实测|非实测|未实测|非自填|"
    r"example|template|demo(?:nstration)?(?!graph)|training|default|placeholder|synthetic|"
    r"paired|matchedpairs?|shared|commoncontrol|samesubject|samepatient|approx|ratio(?!n)|"
    r"standarderror|confidenceinterval|notindependent|non-?independent"
)

# 同一量的不同名称只占一个维度。按明示的指标类别约束数值、钟点和持续时间。
_METRICS = {
    "体积": r"体积|容积|尿量|尿液量|排尿量|volume",
    "浓度": r"浓度|concentration",
    "排泄量": r"排泄量|排出量|amount(?:excreted)?",
    "收缩压": r"收缩压|systolic|sbp",
    "舒张压": r"舒张压|diastolic|dbp",
    "心率": r"心率|脉搏|heartrate|pulse",
    "体温": r"体温|temperature",
    "血糖": r"血糖|glucose",
    "体重": r"体重|体质量|weight",
    "评分": r"评分|得分|分值|score",
    "持续时间": r"持续(?:时间|分钟数|秒数)|时长|耗时|用时|秒数|duration",
    "晨间": r"晨间|早晨|晨起|起床|醒来|晨醒|早间|[早晨][、/和及与]?晚|morning|waking",
    "晚间": r"晚间|晚上|入睡|就寝|睡前|夜间|[早晨][、/和及与]?晚|evening|bedtime",
    "开始": r"(?:开始|起始|首发|发作|出现|发生)(?:的)?时[间刻]|(?:start|onset)time",
    "结束": r"(?:结束|终止|停止|缓解)(?:的)?时[间刻]|endtime",
    "用药": r"(?:给药|服药|用药|急救|服用[\u4e00-\u9fff]{1,8}药)(?:的)?时[间刻]|(?:dose|dosing|medication)time",
}
_CLOCK_KEYS = {"晨间", "晚间", "开始", "结束", "用药"}
_TIME_UNIT = r"小时|分钟|时|分|h(?:r|rs|ours?)?|min(?:utes?)?|天|日|周|月|d(?:ays?)?|weeks?|months?"
_NUMBER = r"[0-9]{1,6}(?:\.[0-9]{1,6})?"
_POINT = re.compile(
    rf"(?:给药后|采样后|治疗后?|随访|第|t=?)?({_NUMBER})(?:({_TIME_UNIT})?[-~–—至]({_NUMBER}))?({_TIME_UNIT})"
)
_VISIT = re.compile(
    r"(?:第([0-9]{1,5})(?:次(?:访视|随访)?|日|天|晚|夜|周|月)|"
    r"(访视|随访|第|day|d|t|visit|v|week|w|month|周)([0-9]{1,5})(?:日|天|次)?)"
)
_CLOCK = r"(?:[01]?[0-9]|2[0-3]):[0-5][0-9](?::[0-5][0-9])?"
_AMOUNT = r"[0-9]{1,9}(?:\.[0-9]{1,10})?"
_CONCENTRATION = re.compile(r"(?:[pnuμm]?g|[pnumμ]?mol)/(?:[mμud]?l)")
_UNIT = rf"{_CONCENTRATION.pattern}|mmhg|毫升|分钟?|秒钟?|ml|l|ms|s(?:ec)?|min|h|mg|g|kg"
_FIELD = re.compile(rf"({_CLOCK})|({_AMOUNT})\s*({_UNIT})?", re.I)
_DELIMITER = re.compile(r"\s*([|/,;、±])\s*")
_DATE = re.compile(
    r"[0-9]{4}/[0-9]{1,2}/[0-9]{1,2}|[0-9]{1,2}/[0-9]{1,2}/[0-9]{2,4}|"
    r"(?:0?[1-9]|1[0-2])/(?:[0-2]?[0-9]|3[01])|(?:[0-2]?[0-9]|3[01])/(?:0?[1-9]|1[0-2])"
)


def _excluded(text, *, population=False):
    if _affirmed(_SKIP, text) or _affirmed(_ASSAY_EXCEPTION, text):
        return True
    # 独立人群可以各自提供汇总统计。共享、联合、合并汇总仍按原文排除。
    if population:
        text = _STAT.sub("", text).replace("汇总", "").replace("summary", "")
    else:
        # 个体实测记录后续用于统计，和本表直接给出汇总值是两种用途。
        text = re.sub(r"(?:计入|纳入|列入|进入|用于|参与)(?:后续|最终|分组|总体|统计)?汇总(?!值)", "", text)
    return _affirmed(_EXCEPTION, text)


def _contexts(doc, tables):
    """仅取本表的题注、章节、邻近说明及明确指向该原稿表号的段落。"""
    units = [u for u in doc.units if u.kind in
             (KIND_TABLE_CAPTION, KIND_HEADING, KIND_PARAGRAPH, KIND_FOOTNOTE)]
    positions = {u.unit_id: i for i, u in enumerate(units) if u.unit_id}
    captions, refs, pages = defaultdict(list), defaultdict(list), defaultdict(list)
    for i, u in enumerate(units):
        if u.unread:
            continue
        if u.kind == KIND_TABLE_CAPTION:
            captions[u.page, _norm(u.text)].append(i)
        elif u.kind in (KIND_PARAGRAPH, KIND_FOOTNOTE):
            numbers = set(_TABLE.findall(u.text))
            if len(numbers) == 1:
                refs[numbers.pop()].append(u)
            elif not numbers:
                pages[u.page].append(u)
    unique = list({id(t): t for t in tables}.values())
    counts = Counter(t.page for t in unique)
    labels = {id(t): m[1] for t in unique if t.printed_label != "" and (m := _TABLE.search(t.caption))}
    label_counts = Counter(labels.values())
    for t in unique:
        if not t.cell_ids or len(t.rows) < 2 or len(t.header) <= _MIN_POINTS:
            continue
        at = positions.get(t.unit_id)
        options = captions[t.page, _norm(t.caption)]
        if at is None and len(options) == 1:
            at = options[0]
        nearby = []
        titles = t.scope_title.split(" / ")
        if at is not None:
            if units[at].unread:
                continue
            titles.append(units[at].section or "")
            for direction in (-1, 1):
                for step in range(1, 4):
                    i = at + direction * step
                    if not 0 <= i < len(units):
                        break
                    u = units[i]
                    if (u.unread or u.page != t.page or u.kind not in (KIND_PARAGRAPH, KIND_FOOTNOTE)
                            or direction < 0 and u.kind == KIND_FOOTNOTE):
                        break
                    if direction > 0 and u.kind != KIND_FOOTNOTE and not re.match(
                            r"^(?:本表|上表|表注|注[:：\s])", u.text.strip()):
                        break
                    if not _TABLE.search(u.text):
                        nearby.append(u)
        elif counts[t.page] == 1:
            nearby.extend(pages[t.page])
        label = labels.get(id(t))
        if label and label_counts[label] == 1:
            nearby.extend(refs[label])
        scopes = {_section_scope(s) for s in titles}
        parts = [t.caption, *t.header, *titles]
        parts.extend(u.text for u in nearby if not _section_scope(u.section or "")
                     or _section_scope(u.section) in scopes)
        # 英文连接词保留分隔，避免 volume and 拼接后误读成 mean。
        yield t, " ".join(_norm(re.sub(r"\s+and\s+", "、", part, flags=re.I)) for part in parts if part)


def _axis(text):
    """访视序号要求连续，实际时间可不等距，采集时间窗须相接。"""
    if text in ("基线", "给药前", "baseline"):
        return "baseline", 0, 0
    # 保留访视所属的阶段，以免混用筛选、治疗和随访中的相同日号。
    phase = re.match(r"^(?:治疗|给药|研究|试验|用药|观察|记录|随访|筛选|入组)(?:期|后)?(?=第)", text)
    if phase:
        text = text[phase.end():]
    suffix = phase[0] if phase else ""
    if m := _POINT.fullmatch(text):
        unit = m[4]
        kind = ("week" if unit.startswith(("周", "w")) else "month" if unit.startswith(("月", "mo"))
                else "d" if unit in ("日", "天") else _time_unit(unit))
        start, end = Decimal(m[1]), Decimal(m[3] or m[1])
        if m[3]:
            if (m[2] and m[2] != unit) or end <= start:
                return
            kind = "window-" + kind
        elif text.startswith("第") and unit in ("天", "日"):
            kind = "daily"
        return kind + suffix, start, end
    if m := _VISIT.fullmatch(text):
        kind = m[2] or text[-1]
        n = int(m[1] or m[3])
        return "visit-" + kind + suffix, n, n


def _valid_axis(points):
    labels = [v for _, v in points]
    if len(labels) < _MIN_POINTS:
        return False
    if labels[0][0] == "baseline":
        labels = labels[1:]
        if labels[0][1] == 0 and not labels[0][0].startswith("window-"):
            return False
    kind = labels[0][0]
    if kind == "baseline" or any(v[0] != kind for v in labels):
        return False
    for (_, _, end), (_, start, _) in zip(labels, labels[1:]):
        if kind.startswith("window-"):
            if start != end:
                return False
        elif start <= end or (kind.startswith(("daily", "visit-")) and start != end + 1):
            return False
    return True


@dataclass(frozen=True)
class _Columns:
    label: int
    times: tuple[int, ...]
    size: int | None
    kind: str
    metrics: tuple[str, ...]
    concentration_units: frozenset[str]
    scope: tuple[int, ...]
    origins: tuple[int, ...]

    @property
    def evidence(self):
        return (self.label, *self.times) if self.size is None else (self.label, self.size, *self.times)


def _columns(t, context):
    heads = [_norm(s) for s in t.header]
    people, samples, groups, sizes, points = [], [], [], [], []
    for c, h in enumerate(heads):
        if _SUBJECT.fullmatch(h) or _PERSON_HEADER.fullmatch(h) or h == "编号" and _PERSON.search(context):
            if h == "id" and not _PERSON.search(context):
                return
            people.append(c)
        elif _SAMPLE.fullmatch(h):
            samples.append(c)
        elif _GROUP.fullmatch(h):
            groups.append(c)
        elif _SIZE.fullmatch(h):
            sizes.append(c)
        elif axis := _axis(h):
            points.append((c, axis))
    if not _valid_axis(points) or len(sizes) > 1:
        return
    if people or samples:
        labels = people or samples
        kind = "受试者" if people else "样本"
        if not _affirmed(_OBSERVED, context) or _excluded(context):
            return
        metrics = tuple(k for k, p in _METRICS.items() if re.search(p, context))
        if len(metrics) < 2:
            return
    else:
        labels = groups
        kind = "来源"
        metrics = ("均值", "标准差")
        if (not _affirmed(_INDEPENDENT, context) or not _STAT.search(context)
                or _excluded(context, population=True)):
            return
    if len(labels) != 1:
        return
    times = tuple(c for c, _ in points)
    origins, scope = [], []
    for c, h in enumerate(heads):
        if c in labels or c in sizes or c in times or _METADATA.fullmatch(h):
            continue
        if _ORIGIN.fullmatch(h):
            origins.append(c)
        elif not _ROW_NOTE.fullmatch(h):
            scope.append(c)
    declared = frozenset(_CONCENTRATION.findall(_norm(t.caption)))
    return _Columns(labels[0], times, sizes[0] if sizes else None, kind, metrics, declared,
                    tuple(scope), tuple(origins))


def _identity(text, group):
    raw = _norm(text)
    if group:
        if (not re.fullmatch(r"[\w.-]{1,24}", raw) or sum(x.isdigit() for x in raw) > 9
                or _MISSING.fullmatch(raw) or re.search(r"总计|合计|合并|总体|全部|total|overall", raw)):
            return ""
        raw = re.sub(r"^(?:队列|组|来源|cohort|group|arm)|(?:队列|组)$", "", raw)
    elif not _identifier(raw) or re.match(r"(?:group|cohort|arm|test|example|demo|dummy|mock)", raw):
        return ""
    return re.sub(r"[-_.]", "", _comparison_id(raw))


def _reading(text, cols):
    """解析整个格。保留分隔符、钟点位数、原始小数位、顺序和单位。"""
    raw = normalize("NFKC", text).strip()
    if len(raw) > 100 or _DATE.fullmatch(raw):
        return
    values, units, separators = [], [], []
    pos = 0
    while len(values) < 3:
        m = _FIELD.match(raw, pos)
        if not m:
            return
        if m[1]:
            values.append(m[1])
            units.append("clock")
        else:
            if Decimal(m[2]) <= 0:
                return
            values.append(m[2])
            units.append(m[3] or "")
        if m.end() == len(raw):
            break
        sep = _DELIMITER.match(raw, m.end())
        if not sep:
            return
        separators.append(sep[1])
        pos = sep.end()
    if not 2 <= len(values) <= len(cols.metrics) or len(separators) != len(values) - 1:
        return
    declared = cols.concentration_units
    if declared and any(_CONCENTRATION.fullmatch(u) and u not in declared for u in map(_norm, units)):
        return
    if cols.kind == "来源":
        if separators != ["±"] or "clock" in units:
            return
    else:
        clocks = units.count("clock")
        named = len(_CLOCK_KEYS.intersection(cols.metrics))
        if "±" in separators or clocks > named or len(values) - clocks > len(cols.metrics) - named:
            return
    return tuple(values), tuple(units), tuple(separators)


def _profile(row, cols):
    readings = [_reading(row[c], cols) for c in cols.times]
    if not all(readings) or len({r[1:] for r in readings}) != 1:
        return
    values = [r[0] for r in readings]
    series = set()
    for unit, column in zip(readings[0][1], zip(*values)):
        if unit == "clock":
            sequence = tuple(tuple(map(int, x.split(":"))) for x in column)
        else:
            sequence = tuple(map(Decimal, column))
        if len(set(sequence)) > 1:
            series.add(sequence)
    # 仅有递增编号、小整数编码或同一量的重复排印时，保留原文。
    if (len(series) < 2 or len(set(values)) < _MIN_POINTS
            or not any(":" in x or Decimal(x) % 1 or Decimal(x) > 9 for item in values for x in item)):
        return
    scope = tuple(_norm(row[c]) for c in cols.scope)
    if any(not s or _MISSING.fullmatch(s) or re.search(r"\d\s*[/±|;]\s*\d", s) for s in scope):
        return
    if cols.size is not None:
        n = re.fullmatch(r"([1-9][0-9]{0,7})(?:人|例)?", _norm(row[cols.size]))
        if not n or cols.kind == "来源" and int(n[1]) < 2:
            return
    return tuple(readings), scope


def _finding(result, table, cols, a, b, units):
    times = cols.times
    shown = (times[0], times[len(times) // 2], times[-1])
    cells = []
    for c in (shown[0], cols.label, *shown[1:]):
        for r, label in ((a, "记录一"), (b, "记录二")):
            cells.append(_Cell(table, r, c).source(label + "的" + table.header[c].strip()))
    names = []
    for r in (a, b):
        row = table.rows[r - 1]
        size = f"（n={row[cols.size].strip()}）" if cols.size is not None else ""
        names.append(row[cols.label].strip() + size)
    examples = "，".join(f"{table.header[c].strip()} 为 {table.rows[a - 1][c].strip()}" for c in shown)
    measure = "各项记录"
    if cols.kind == "来源":
        measure = "均值和标准差"
    elif units.count("clock") == 2 and len(units) == 3 and "持续时间" in cols.metrics:
        measure = "两个时刻和持续时间"
    elif len(units) == 2 and {"体积", "浓度"}.issubset(cols.metrics):
        measure = "体积和浓度"
    axis = "采集时段" if _axis(_norm(table.header[times[0]]))[0].startswith("window-") else "时点"
    reason = (f"{cols.kind} {names[0]} 与 {names[1]} 在 {len(times)} 个{axis}的{measure}逐项相同，"
              f"显示精度一致（{examples}）。请核对原始记录、编号或来源对应关系及数据共用说明。")
    issue = make_finding(
        direction="AI27", local_id=f"AI27-{len(result.findings) + 1:04d}", rule_id="AI27-COMPOSITE-REUSE",
        severity=SEVERITY_WARNING, category="数据完整性", min_tier="standard",
        source=cells[0], related=cells[1:], reason=reason,
    )
    # 可读证据固定为两行标识和三对完整格。合并时仅允许同两行的核实列及对应表头。
    issue["profileCellIds"] = sorted(table.cell_ids[r, c] for r in (0, a, b) for c in cols.evidence)
    result.findings.append(issue)


def _compare(result, t, cols):
    occurrences = Counter(t.cell_ids.values())
    columns = (*cols.evidence, *cols.origins, *cols.scope)

    def anchored(r):
        return all((uid := _anchor(t, r, c)) and occurrences[uid] == 1 for c in columns)

    if not anchored(0):
        return
    keys = [_identity(row[cols.label], cols.kind == "来源") for row in t.rows]
    counts = Counter(keys)
    seen, reported = defaultdict(dict), set()
    for r, (key, row) in enumerate(zip(keys, t.rows), 1):
        if not key or counts[key] != 1 or not anchored(r):
            continue
        if any(_excluded(_norm(s)) for c, s in enumerate(row) if s and c not in cols.times):
            continue
        signature = _profile(row, cols)
        if not signature or signature in reported:
            continue
        origins = tuple(_identity(row[c], True) for c in cols.origins)
        if not all(origins):
            continue
        group = seen[signature]
        match = next((first for other, first in group.items() if all(x != y for x, y in zip(origins, other))), None)
        if match:
            readings, _ = signature
            _, units, _ = readings[0]
            _finding(result, t, cols, match, r, units)
            reported.add(signature)
        else:
            group.setdefault(origins, r)


def check_composite_audit(doc: DocumentText, tables: list[ParsedTable]) -> CheckResult:
    """逐表审查明确标注的宽表，仅输出有独立原文定位的复核线索。"""
    result = CheckResult("AI27")
    for t, context in _contexts(doc, tables):
        if any(len(row) != len(t.header) for row in t.rows):
            continue
        cols = _columns(t, context)
        if cols:
            _compare(result, t, cols)
    return result
