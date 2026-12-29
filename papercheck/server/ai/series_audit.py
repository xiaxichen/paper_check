"""AI30　比较同一实测浓度表中不同受试者的连续重合区段。"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
import re
from unicodedata import normalize

from .ai04_numeric import ParsedTable
from .findings import CheckResult, SEVERITY_WARNING, make_finding
from .record_audit import (
    _AMOUNT, _Cell, _SUBJECT, _TIME, _UNIT, _affirmed, _clock_header,
    _comparison_id, _identifier, _norm, _time_unit, _unit,
)
from .subject_audit import _Grid, _contexts, _raw_label, _ref_labels
from .units import DocumentText


# 项目自定的提示阈值。整条曲线的重复交给 AI15。
_MIN_RUN = 5
_PERSON = re.compile(r"受试者?|参与者|参加者|志愿者|患者|个体|subjects?|participants?|patients?|volunteers?")
_CONCENTRATION = re.compile(r"浓度|concentration")
_MEASURED = re.compile(r"实测|测定|测得|观测|实检|检测结果|measured|observed|assayed")
_DRAW = r"(?:采血|抽血|采集(?:静脉)?(?:血样|血液|血标本)|采集(?:各自的?)?血浆样本)"
_INDEPENDENT = re.compile(
    rf"(?:独立|各自|单独)(?:地|的|进行|完成|单独|独立|分别|接受|用|使用){{0,3}}{_DRAW}|"
    rf"(?:受试者|志愿者|患者|每人|各人|每例)(?:均|均已)?分别{_DRAW}|"
    rf"{_DRAW}(?:过程|样本|管)?(?:均|各自|彼此|互相|相互|完全){{0,3}}独立|"
    r"(?:独立|各自)(?:采集|留取)?的?(?:血样|血液样本|血浆样本)|"
    r"(?:independent(?:ly)?|separate(?:ly)?)(?:collected|drawn)?blood(?:draws?|samples?|sampling)|"
    r"blood(?:samples?)?(?:was|were)?(?:drawn|collected)(?:independently|separately)"
)
_SKIP = re.compile(
    r"模拟|仿真|预测|虚拟|假设|样例|教学|演示|拟合值|模型输出|均值|均数|平均|中位数?|汇总|"
    r"共用|共享|复用|沿用[^。;, ]{0,10}(?:结果|读数|浓度|数据|样本|记录)|同源|分装|混合样|混样|"
    r"(?<!不)同一(?:名|位|个|套|组|份|支|管)?(?:受试者|患者|个体|人|样本|标本|样品|血样|留样|数据|记录)|"
    r"(?:共同|相同)的?(?:样本|标本|样品|血样|留样|数据源)|(?:另一个?|其他)(?:项目|研究|试验)|"
    r"重复(?:编号|记录|列示|导入|导出|测定|检测|进样)|编号重复|重新编号|重编号|转存|副本|复制|备份|历史版本|"
    r"平行样|复测|重测|重分析|再分析|插补|填补|填充|补零|填零|补齐|补0|替代值|赋值|前值|"
    r"填0|默认值|占位|四舍五入|舍入|取整|不同的?(?:计量单位|浓度单位|单位|量纲|时点|采血时间)|"
    r"(?:单位|量纲|时点|采血时间)(?:混用|有别|不同|不一)|"
    r"(?:计划|假定|可能|拟|是否|如需|若需|应当|未曾?|没有|并非|非|无|不)(?:进行|采取|采用|要求|均)?"
    r"(?:独立|各自|分别|单独)|"
    r"simulat|predict|virtual|synthetic|example|illustrat|template|shared|pooled|same(?:person|subject|sample)|"
    r"re-?use|replicate|retest|imput|round(?:ed|ing)|carryforward|locf|backup|copy|differentunits?"
)
_NOT_PERSON = re.compile(r"^(?:样本|样品|sample|group|arm|cohort|site|batch|run|tube|period|visit|pred|ipred|mean|test)")
_BEFORE = re.compile(r"(?:给药|服药|用药|注射)前|基线|pre-?dose")
_MISSING = re.compile(r"blq|bql|bloq|lloq|<lloq|未定量|未测|缺测|缺失|未采样|低于定量下限|[-—./]+|n/?[ad]")


def _same_table(table, texts):
    """核对相邻说明中的完整印刷表号，包含附录的字母与分隔符。"""
    label = _raw_label(table)
    for u in texts:
        if u.unit_id == table.unit_id:
            continue
        refs = _ref_labels(u.text)
        if refs and refs != {label}:
            return False
    return True


def _axis(table):
    """逻辑行是受试者，逻辑列是时点。仅交换访问坐标，保留原表的顺序及物理位置。"""
    corner = _norm(table.header[0])
    parts = re.split(r"[/\\]", corner, maxsplit=1)
    wide = bool(_SUBJECT.fullmatch(parts[0]) or parts[0] == "编号")
    grid = _Grid(table, transposed=not wide)
    heading = (parts[1] if len(parts) == 2 else "") if wide else corner
    clock = _clock_header(re.sub(r"^(?:名义|计划|标称|nominal|scheduled)", "", heading)) if heading else ""
    if clock is None or len(grid.rows) < 2:
        return
    times = []
    previous = None
    units = set()
    for c, text in enumerate(grid.headers[1:], 1):
        if c == 1 and _BEFORE.fullmatch(text):
            continue
        m = _TIME.fullmatch(text)
        if not m:
            return
        when = Decimal(m[1])
        unit = _time_unit(m[2]) or clock
        if (clock and unit != clock) or (previous is not None and when <= previous):
            return
        previous = when
        units.add(unit)
        times.append((c, f"{m[1]} {unit}".strip()))
    if len(units) == 1 and len(times) > _MIN_RUN and (heading or units != {""}):
        return grid, times


@dataclass(slots=True)
class _Profile:
    row: int
    identity: _Cell
    numbers: list[Decimal | None]
    precise: list[str]
    locations: set[str]


def _profiles(grid, times, counts):
    codes = {}
    width = len(grid.headers)
    for r in grid.rows:
        name = grid.cell(r, 0).text
        code = _identifier(name)
        if not code or _NOT_PERSON.match(code):
            return
        # 避免把大小写、零填充和常见分隔符视作不同个体。
        code = re.sub(r"^(?:subject|participant|patient|subj)[-_.]?", "", code)
        codes[r] = re.sub(r"(?<=[a-z])\.(?=\d)", "", _comparison_id(code))
    repeated = Counter(codes.values())
    for r, code in codes.items():
        identity = grid.cell(r, 0)
        if repeated[code] > 1 or not identity.loc or counts[identity.loc] != 1:
            continue
        locations = {identity.loc}
        numbers, precise = [], []
        for c in range(1, width):
            cell = grid.cell(r, c)
            raw = normalize("NFKC", cell.text)
            if (raw and not cell.loc) or (cell.loc and counts[cell.loc] != 1) or _UNIT.search(_norm(raw)):
                break
            # NFKC 也会把上标脚注变成末位数字，采纳前再核对原格字符。
            number = (Decimal(raw) if _AMOUNT.fullmatch(raw)
                      and re.fullmatch(r"[0-9０-９.．]+", cell.text) else None)
            if cell.loc and (number is not None or _MISSING.fullmatch(_norm(raw))):
                locations.add(cell.loc)
            if c < times[0][0]:
                continue
            # 以原显示字符串比较，同时要求百分位或更低位含有效数字。
            positive = number if number and number > 0 else None
            precise.append(raw if positive and positive * 10 % 1 else "")
            if positive and positive.as_tuple().exponent <= -2 and not precise[-1]:
                positive = None
            numbers.append(positive)
        else:
            yield _Profile(r, identity, numbers, precise, locations)


def _different(x, y):
    if x is None or y is None or x == y:
        return False
    # 同精度下直接比较原数。精度不同时，落入同一舍入区间的差异不作佐证。
    left, right = x.as_tuple().exponent, y.as_tuple().exponent
    return left == right or abs(x - y) > Decimal("0.5").scaleb(left) + Decimal("0.5").scaleb(right)


def _longest(a, b):
    best = range(0)
    first = 0
    values = set()
    for i, (x, y) in enumerate(zip(a.precise, b.precise)):
        if not x or x != y:
            first = i + 1
            values.clear()
            continue
        values.add(a.numbers[i])
        if len(values) >= 3 and i + 1 - first >= max(_MIN_RUN, len(best) + 1):
            best = range(first, i + 1)
    return best


def _matches(profiles):
    """只为同一位置上有连续五个精确读数的对象展开比较，合并重叠窗口。"""
    windows = defaultdict(list)
    reported = set()
    seen = set()
    for b in profiles:
        if len({x for x, raw in zip(b.numbers, b.precise) if raw}) < 3:
            continue
        key = tuple(b.precise), tuple(b.numbers)
        if key in seen:
            continue
        seen.add(key)
        checked = set()
        for start in range(len(b.precise) - _MIN_RUN + 1):
            window = tuple(b.precise[start:start + _MIN_RUN])
            if not all(window):
                continue
            group = windows[start, window]
            for a in group:
                if a.identity.loc in checked:
                    continue
                checked.add(a.identity.loc)
                # 必须在同一个可量化时点读到真实差异，缺失、BLQ 或尾零差异均不构成证据。
                diff = next((i for i, (x, y) in enumerate(zip(a.numbers, b.numbers)) if _different(x, y)), None)
                if diff is None:
                    continue
                best = _longest(a, b)
                marker = best.start, tuple(a.precise[best.start:best.stop])
                if best and marker not in reported:
                    reported.add(marker)
                    yield a, b, best, diff
                if start in best:
                    break
            group.append(b)


def _finding(result, grid, times, unit, axes, a, b, run, diff):
    who = (a.identity.text, b.identity.text)
    refs = []
    for i in (*run, diff):
        c, label = times[i]
        kind = "实测浓度" if i != diff else "区段外实测浓度"
        for profile in (a, b):
            cell = grid.cell(profile.row, c)
            refs.append(cell.source(f"{profile.identity.text} 在 {label} 的{kind}"))
        refs.append(grid.cell(0, c).source("采血时点"))
    refs.extend([a.identity.source("受试者编号"), b.identity.source("对照受试者编号")])
    refs.append(grid.cell(0, 0).source("表头"))
    x, y = (grid.cell(p.row, times[diff][0]).text for p in (a, b))
    sample = "、".join(a.precise[i] for i in (run[0], run[-1]))
    reason = (f"受试者 {who[0]} 与 {who[1]} 在 {times[run[0]][1]} 至 {times[run[-1]][1]} "
              f"连续 {len(run)} 个时点的实测浓度和显示精度逐点相同，首末读数为 {sample}{unit}。"
              f"{times[diff][1]} 的实测浓度分别为 {x} 和 {y}{unit}。"
              "请核对原始检测记录及样本与受试者编号的对应关系。")
    item = make_finding(
        direction="AI30", local_id=f"AI30-{len(result.findings) + 1:04d}", rule_id="AI30-MEASURED-RUN",
        severity=SEVERITY_WARNING, category="数据完整性", min_tier="standard",
        source=refs[0], related=refs[1:], reason=reason,
    )
    item["profileCellIds"] = sorted(axes | a.locations | b.locations)
    result.findings.append(item)


def check_series_audit(doc: DocumentText, tables: list[ParsedTable]) -> CheckResult:
    """按表核对两人实测区段。单元格索引仅覆盖时间轴、两名受试者及相应读数。"""
    result = CheckResult("AI30")
    for table, texts, context in _contexts(doc, tables):
        if (not all(_affirmed(p, context) for p in (_PERSON, _MEASURED, _CONCENTRATION, _INDEPENDENT))
                or _affirmed(_SKIP, context) or not _same_table(table, texts)):
            continue
        units = {_unit(u) for u in _UNIT.findall(context)}
        layout = _axis(table)
        if not layout or len(units) > 1:
            continue
        unit = next(iter(units), "")
        suffix = " " + unit[:-1].replace("u", "μ") + "L" if unit else ""
        grid, times = layout
        counts = Counter(table.cell_ids.values())
        axes = {grid.cell(0, c).loc for c in range(len(grid.headers))}
        if any(not loc or counts[loc] != 1 for loc in axes):
            continue
        for match in _matches(_profiles(grid, times, counts)):
            _finding(result, grid, times, suffix, axes, *match)
    return result
