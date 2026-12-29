"""AI26　核对虚拟人群独立抽样声明与批内同序号的生理参数。"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
from itertools import combinations
import re
from unicodedata import normalize

from .ai04_numeric import ParsedTable
from .findings import CheckResult, SEVERITY_WARNING, make_finding
from .record_audit import _Cell, _norm
from .units import (
    DocumentText, TextUnit, KIND_FOOTNOTE, KIND_HEADING, KIND_PARAGRAPH, KIND_TABLE_CAPTION, KIND_TABLE_ROW,
)


# 需要独立声明、明确的批次维度和可对齐的批内序号。物理行次没有个体含义。
_GROUP = re.compile(
    r"(?:虚拟|模拟|抽样|抽取|生成|运行|试验|人群|队列){0,2}"
    r"(?:分组|组别|组|批次?|轮次|情景|场景|方案|队列|人群|组名|模拟|运行|试验)(?:名称|名|号|编号|代号|id)?|"
    r"(?:virtual|simulation)?(?:batch|cohort|group|scenario|population|trial|arm|run)(?:id|name|number|no\.?)?"
)
_ORDER = re.compile(
    r"(?:(?:批次?|组|队列|情景|场景|人群|模拟)内)?(?:虚拟)?(?:个体|受试者|志愿者|患者|样本|抽样|抽取|生成)?"
    r"(?:序号|序位|顺序|次序|编号|序列号|抽样序号)|"
    r"(?:(?:批次?|组|队列|情景|场景|人群|模拟)内)(?:个体|受试者)?(?:id|号)|"
    r"(?:within(?:batch|group|cohort|trial))?(?:subject|individual|draw|sample)?(?:index|order|sequence|no\.?|number|rank)"
)
_VIRTUAL = re.compile(
    r"(?:虚拟|模拟)(?:健康|成人|儿童|患者|受试)?(?:人群|群体|队列|个体|受试者|志愿者|患者|人|试验|群组)|"
    r"虚拟(?:健康)?(?:成人|成年人|儿童|青少年|婴幼儿|婴儿|新生儿|老年人|患者|病人|男性|女性)|"
    r"virtual(?:healthy)?(?:populations?|individuals?|patients?|volunteers?|subjects?|cohorts?|trials?|adults?|children)"
)
_REFERENCE = re.compile(r"(?:表|table)([a-z]?\d+(?:[-–—.]\d+)*)")
_METHOD = re.compile(r"(?:试验|研究|模拟|抽样|人群|情景|场景)?(?:设计|设置|方案|方法|生成过程)|methods?|design")
_POP_FILE = re.compile(r"(?:人群|队列|个体|受试者|生理参数)(?:参数|文件|清单|明细|信息|数据|摘录|记录|样本)|populationfile")
_STUDY = re.compile(r"(?:研究|试验|方案|项目|中心)(?:编号|号)?[:#-]?([a-z0-9]+(?:[-_.][a-z0-9]+)*|[甲乙丙丁])")
_SKIP = re.compile(
    r"参考文献|示例|举例|模板|演示|勘误|更正前|模拟样表|典型|基准个体|均值|平均值|中位数?|分位数?|"
    r"汇总|合并单元格|分段|分档|分箱|离散化|取整|四舍五入|舍入|截断显示|显示精度|保留.{0,6}位|"
    r"固定的?(?:试验|实验|设计|参数|值|个体|人群|参考)|统一赋值|按比例(?:推算|缩放|计算)|"
    r"基准人群|中间步骤|取舍精度|(?:各|两)(?:批|组).{0,12}单位.{0,4}(?:有别|不同|不一)|"
    r"(?:为|按|用)(?:公斤|千克|克|升|毫升|kg|g|ml|l)[,、].{0,12}(?:为|按|用)(?:公斤|千克|克|升|毫升|kg|g|ml|l)|"
    r"examples?|illustrat|template|typical|summary|median|percentile|rounded|rounding|fixedtrial"
)
_SHARED = re.compile(
    r"共用|共享|沿用|复用|重复使用|重复列示|复现|配对|匹配设计|个体匹配|一一对应|交叉(?:设计|研究|试验|模拟)|"
    r"(?<!不)同一(?:批|组|套|个|份|组别)?(?:虚拟|模拟)?(?:人群|队列|个体|受试者|参数|数据)|"
    r"(?:共同|公共|共通|相同|同一|同样|同步|固定|一致)的?随机数|"
    r"(?:相同|(?<!不)同一|同样|固定|一致)的?(?:随机数?)?种子|(?:随机数?)?种子(?:设置|均|都|完全|保持|为){0,3}(?:相同|一致|固定|同一)|"
    r"种子(?:均|都|统一)(?:被)?(?:设置?|指定)?为?\d|(?:均|都|统一)(?:使用|设定|采用)(?:随机数?)?种子(?:为|=)?\d|"
    r"(?:参数|体重|身高|体积|容积|血流量?).{0,6}(?:保持不变|固定|预设|匹配|按比例|确定性计算)|"
    r"(?:same|shared|common|fixed|identical)(?:virtual|random)?(?:subjects?|individuals?|population|cohort|seeds?|numbers?|streams?)|"
    r"re-?use|paired|cross-?over|crn(?![a-z])"
)
_NEGATED = re.compile(r"(?:未曾?|没有|无|不再?|非|排除|without|not|no)(?:使用|采用|进行|设置|存在|引入|共享|复用|共用|过|using|use|used)?$")
_UNCERTAIN = re.compile(
    r"假设|如果|若|是否|可能|或许|建议|应当|应该|应(?:独立|分别|重新|随机)|计划|拟于|拟将|拟采用|"
    r"(?:未|没有|并非|不再?|禁止|无需)(?:采用|实现|按|作|进行|分别|相互|各自|重新|随机|的){0,3}(?:独立|抽取|抽样|采样|重抽)|"
    r"以外|之外|除外|不含|不包括|仅限|排除.{0,6}(?:体重|身高|体积|血流)|"
    r"并不独立|非独立|独立性|[?？]|should|would|notindependent|not(?:re)?sampled"
)
_EACH = re.compile(
    r"(?:两|(?<!第)[二2]|每一?|各|不同|按|分(?=批))(?:个|种)?(?:独立的?|虚拟|模拟|新生成的?|重复|给药|剂量){0,3}"
    r"(?:组|批|次|轮|情景|场景|人群|群体|队列|试验|方案|运行)|(?:批次?|组|情景|场景|队列)间|"
    r"(?:each|both|two|every|across)(?:virtual|simulation)?(?:cohort|batch|group|scenario|trial|population|run)"
)
_DRAW = r"(?:抽取|抽样|采样|重抽|随机生成|(?:re-?)?(?:sampled|sampling|drawn|draws?)|randomlygenerated)"
_INDEPENDENT_DRAW = re.compile(
    rf"独立(?:地|的|各自|再次|分别|重新|进行|随机|再|重|均|从[^,。;]{{1,14}}分布中?|按[^,。;]{{1,14}}分布){{0,5}}{_DRAW}|"
    rf"{_DRAW}(?:过程|之间|均|各自|相互|彼此|完全){{0,3}}独立|"
    rf"independent(?:ly)?(?:random(?:ly)?)?{_DRAW}|{_DRAW}(?:randomly)?independently"
)
_POPULATION_INDEPENDENCE = re.compile(
    r"(?:人群|队列|群体|两批|两组|批次|批次?间|组间|两次抽样)(?:均|彼此|相互|互相|各自|完全){0,3}独立(?:[的,。;]|$)|"
    r"(?:两|二|2)(?:组|批|个)(?:相互|彼此)?独立的?虚拟(?:人群|队列|群体)"
)
_OTHER = re.compile(
    r"误差|残差|测量噪声|随机效应|扰动|分配方案|随机分组|组内独立|批内独立|变量间|参数之间|"
    r"(?:体重|身高|体积|容积|血流量?)之?间(?:相互|彼此)?独立|residual|error|noise|randomeffects?"
)
_PHYSIOLOGY = re.compile(
    r"生理(?:学)?(?:参数|变量|指标|特征|数值|量)|连续(?:型|性)?(?:参数|变量|指标)|"
    r"physiological(?:parameters?|variables?|characteristics?)"
)
_POP_SUBJECT = re.compile(r"人群|个体|受试者|志愿者|队列|群体|subjects?|individuals?|population|cohort")

# 名称和量纲均按列解析。别名指向同一个生理量，杜绝将一列的两种记法计为两项。
_MASS = "kg|g|千克|公斤|克"
_VOLUME = "l|ml|升|毫升|cm3|立方厘米"
_FLOW = "(?:ml|l|毫升|升)/(?:min|h|分钟|小时)"
_PARAMETERS = [
    (r"体重|体质量|bodyweight|(?<!liver)(?<!kidney)(?<!organ)weight|(?<![a-z])(?:bw|wt)(?![a-z])", _MASS),
    (r"身高|身长|height|(?<![a-z])ht(?![a-z])", "cm|m|厘米|米"),
    (r"心(?:输出|排出|排血)量|cardiacoutput", _FLOW),
    (r"肾小球滤过率|glomerularfiltrationrate|gfr", _FLOW),
    (r"红细胞(?:比容|压积)|血细胞比容|hematocrit|hct", "%|l/l"),
]
for _organ, _en in [("肝", "liver|hepatic"), ("肾", "kidney|renal"), ("肺", "lung|pulmonary"),
                    ("心", "heart|cardiac"), ("脑", "brain|cerebral"), ("器官", "organ")]:
    _PARAMETERS.extend([
        (rf"{_organ}脏?(?:容积|体积)|(?:{_en})volume", _VOLUME),
        (rf"{_organ}脏?血流量?|(?:{_en})bloodflow", _FLOW),
        (rf"{_organ}脏?(?:重量?|质量)|(?:{_en})weight", _MASS),
    ])
_HEADERS = [
    re.compile(rf"(?:{names})(?:[,/:(\[]?({units})[)\]]?)?")
    for names, units in _PARAMETERS
]


@dataclass(frozen=True)
class _Measure:
    col: int
    key: int
    unit: str

    def reading(self, text: str):
        # 保留原始小数位，拒绝近似号、区间、取整以及格内与表头冲突的单位。
        value = normalize("NFKC", text).strip().casefold()
        unit = _PARAMETERS[self.key][1]
        m = re.fullmatch(rf"(\d{{1,9}}\.\d{{1,10}})\s*({unit})?", value)
        if not m or (m[2] and self.unit and m[2] != self.unit) or Decimal(m[1]) <= 0:
            return None
        return m[1], m[2] or self.unit


def _columns(t: ParsedTable):
    headers = [_norm(name) for name in t.header]
    group = [i for i, name in enumerate(headers) if _GROUP.fullmatch(name)]
    order = [i for i, name in enumerate(headers) if _ORDER.fullmatch(name)]
    if (len(group) != 1 or len(order) != 1 or group == order
            or any(re.search(r"单位|units?$|阶段|周期|访视|分段|时点|period|visit", h) for h in headers)):
        return None
    fields = [_Measure(col, key, m[1] or "") for col, name in enumerate(headers)
              for key, pattern in enumerate(_HEADERS) if (m := pattern.fullmatch(name))]
    keys = Counter(field.key for field in fields)
    fields = [field for field in fields if keys[field.key] == 1]
    if len(fields) >= 2:
        return group[0], order[0], fields


def _label(t: ParsedTable) -> str:
    if t.printed_label is not None:
        return re.sub(r"^(?:表|table)", "", _norm(t.printed_label))
    ref = _REFERENCE.search(_norm(t.caption))
    return ref[1] if ref else ""


def _preceding_method(units, at, t, group, unique):
    """方法节紧接人群明细节时，核实研究范围和两个组名或明确的分批摘录。"""
    title = _norm(units[at].section or t.scope_title)
    local = []
    pos = at - 1
    while pos >= 0 and len(local) < 5:
        u = units[pos]
        if u.unread or u.kind == KIND_TABLE_CAPTION:
            return ()
        if u.kind == KIND_HEADING:
            title = _norm(u.text)
            pos -= 1
            break
        if u.section != units[at].section:
            break
        local.append(_norm(u.text))
        pos -= 1
    if pos < 0 or not _POP_FILE.search(title) or not _VIRTUAL.search(_norm(t.caption) + title):
        return ()
    previous = units[pos].section
    start = pos
    while start >= 0 and pos - start < 6:
        u = units[start]
        if u.unread or u.kind not in (KIND_PARAGRAPH, KIND_FOOTNOTE) or u.section != previous:
            break
        start -= 1
    if start >= 0 and units[start].kind == KIND_HEADING:
        previous = units[start].text
    if not previous or not _METHOD.search(_norm(previous)):
        return ()
    indices = range(start + 1, pos + 1)
    method = " ".join(_norm(units[i].text) for i in indices)
    if not _VIRTUAL.search(method) or _REFERENCE.search(method):
        return ()
    scope = " ".join([_norm(previous), method, title, _norm(t.scope_title), _norm(t.caption), *local])
    if len(set(_STUDY.findall(scope))) > 1 or re.search(r"另(?:一项|一组|一批)|其他研究|不同研究", scope):
        return ()
    named = {_norm(row[group]) for row in t.rows}
    if all(len(name) >= 2 and name in method for name in named):
        return indices
    excerpts = " ".join(local)
    if unique and _EACH.search(excerpts) and re.search(r"个体|样本|受试者|摘录|展示|列出|节选", excerpts):
        return indices
    return ()


def _contexts(doc: DocumentText, tables: list[ParsedTable]):
    """就近核对同节文字及相邻方法说明。带表号的段落需要唯一、相符的印刷编号。"""
    units = [u for u in doc.units if u.kind != KIND_TABLE_ROW]
    positions = {u.unit_id: i for i, u in enumerate(units) if u.unit_id}
    in_page, captions, references = defaultdict(list), defaultdict(list), defaultdict(list)
    pages, labels = Counter(t.page for t in tables), Counter(_label(t) for t in tables)
    potential = {id(t): _columns(t) for t in tables if len(t.header) >= 4 and len(t.rows) >= 6}
    unique = sum(bool(cols) for cols in potential.values()) == 1
    if not any(potential.values()):
        return
    for i, u in enumerate(units):
        if u.unread:
            continue
        if u.kind == KIND_TABLE_CAPTION:
            captions[u.page, _norm(u.text)].append(i)
        elif u.kind in (KIND_PARAGRAPH, KIND_FOOTNOTE):
            in_page[u.page].append(i)
            for ref in set(_REFERENCE.findall(_norm(u.text))):
                references[ref].append(i)
    seen = set()
    for t in tables:
        if (not t.cell_ids or len(t.rows) < 6 or len(t.header) < 4 or id(t) in seen
                or any(len(row) != len(t.header) for row in t.rows)):
            continue
        seen.add(id(t))
        cols = potential[id(t)]
        if not cols:
            continue
        at = positions.get(t.unit_id)
        candidates = captions[t.page, _norm(t.caption)]
        if at is None and len(candidates) == 1:
            at = candidates[0]
        label = _label(t)
        nearby = set(references[label]) if label and labels[label] == 1 else set()
        titles = set(t.scope_title.split(" / ")) - {""}
        if at is not None:
            if units[at].unread:
                continue
            if units[at].section:
                titles.add(units[at].section)
            nearby.add(at)
            for direction in (-1, 1):
                for distance in range(1, 5):
                    i = at + direction * distance
                    if not 0 <= i < len(units):
                        break
                    u = units[i]
                    if (u.unread or u.page != t.page or u.section != units[at].section
                            or u.kind not in (KIND_PARAGRAPH, KIND_FOOTNOTE)
                            or (direction < 0 and u.kind == KIND_FOOTNOTE)):
                        break
                    # 紧接下一张表的引言只属于下一张表。正文明确指向本表时另按表号处理。
                    if (direction > 0 and u.kind != KIND_FOOTNOTE
                            and not re.match(r"^(?:注|表注|说明|本表|上表|其中)", u.text.strip())
                            and not _explained(_norm(u.text))):
                        break
                    nearby.add(i)
        elif pages[t.page] == 1 and not candidates:
            # 显式传表、未传题注时，只接受同一页内唯一的表。
            nearby.update(in_page[t.page])
        text = []
        for i in sorted(nearby):
            u = units[i]
            refs = set(_REFERENCE.findall(_norm(u.text)))
            if (u.unread or not u.unit_id or (u.section and titles and u.section not in titles)
                    or (i != at and refs and (not label or refs != {label} or labels[label] > 1))
                    or (u.page != t.page and (not u.section or u.section not in titles))):
                continue
            text.append((i, u))
        if at is not None:
            earlier = _preceding_method(units, at, t, cols[0], unique)
            text = [(i, units[i]) for i in earlier if units[i].unit_id] + text
        yield t, cols, text


def _explained(text: str) -> bool:
    if _SKIP.search(text):
        return True
    seeds = re.findall(r"(?:种子|seed)(?:设置?|指定)?(?:为|=|:)?(\d{1,18})", text)
    if len(seeds) > len(set(seeds)) or re.search(
            r"(?:种子|seeds?)分别(?:设置?|指定)?(?:为|=|:)?(\d+)(?:、|和|与|,)\1(?!\d)", text):
        return True
    return any(not _NEGATED.search(text[max(0, m.start() - 16):m.start()]) for m in _SHARED.finditer(text))


def _groups(t: ParsedTable, group: int, order: int):
    """每个组内序号只能有一条记录。分段、全局编号或重复记录均不猜测。"""
    groups = defaultdict(dict)
    for r, row in enumerate(t.rows, 1):
        name, slot = _norm(row[group]), _norm(row[order])
        if (not re.fullmatch(r"[a-z0-9\u3400-\u9fff][a-z0-9\u3400-\u9fff_.()-]{0,23}", name)
                or re.search(r"\d{9}|缺失|未知|合计|汇总|^n/?a$|^null$", name)
                or not re.fullmatch(r"\d{1,6}", slot)
                or int(slot) in groups[name] or len(groups) > 2):
            return None
        groups[name][int(slot)] = r
    if len(groups) == 2:
        return groups


def _scope(text: str, names) -> bool:
    # 具名的组别声明优先，避免把甲乙两组的描述借给丙丁两组。
    codes = set(re.findall(r"(?<![a-z])([a-z甲乙丙丁])(?:组|批)", text))
    codes.update(re.findall(r"(?:情景|场景|队列|批次)([a-z甲乙丙丁])(?![a-z])", text))
    if codes and any(not any(code in name for name in names) for code in codes):
        return False
    return bool(_EACH.search(text)) or all(
        not name.isnumeric() and re.search(rf"(?<![a-z]){re.escape(name)}(?![a-z])", text)
        for name in names
    )


def _declared(text: str, fields: list[_Measure]):
    # 正文逐项列举时仅核对列举的变量；总称须确指生理参数或连续变量。
    named = [field for field in fields if re.search(_PARAMETERS[field.key][0], text)]
    return named if named or not _PHYSIOLOGY.search(text) else fields


def _quotes(units):
    for i, u in units:
        for part in re.finditer(r"[^。！？!?；;\n]+[。！？!?；;]?", u.text):
            excerpt = part[0].strip()
            if not excerpt or len(excerpt) > 260:
                continue
            ref = u.to_source(excerpt, "虚拟人群的抽样说明")
            ref.update(locationId=u.unit_id, offset=part.start() + part[0].index(excerpt))
            yield i, _norm(excerpt), ref


def _population_draw(text: str) -> bool:
    # “独立运行”和“独立生成虚拟个体”分别描述运行与人群。仅后者可为另一分句提供前提。
    for part in re.split(r"[,。;]", text):
        if _OTHER.search(part):
            continue
        if _POPULATION_INDEPENDENCE.search(part):
            return True
        if (_INDEPENDENT_DRAW.search(part) or re.search(r"独立(?:重新)?生成", part)) and (
                _POP_SUBJECT.search(part) or _EACH.search(part) and part.endswith(("抽样", "重采样", "重抽"))):
            return True
    return False


def _declarations(t: ParsedTable, units: list[tuple[int, TextUnit]], groups, fields):
    table = " ".join(_norm(s) for s in [t.caption, t.scope_title, *t.header])
    for c, label in enumerate(t.header):
        if re.fullmatch(r"(?:随机数?)?种子|(?:random)?seed", _norm(label)):
            left, right = ({_norm(t.rows[r-1][c]) for r in g.values()} for g in groups.values())
            if left & right:
                return
    if (_explained(table) or any(_explained(_norm(u.text)) for _, u in units)
            or any(_explained(_norm(cell)) for row in t.rows for cell in row if cell)):
        return
    previous = None
    for i, clause, quote in _quotes(units):
        prior = previous if previous and i - previous[0] <= 1 else None
        previous = i, clause, quote
        if _UNCERTAIN.search(clause) or not re.search(_DRAW, clause):
            continue
        # 先在本句内寻找声明。只有前句直接说明虚拟人群或分批独立时才合看。
        for extra in ((None, prior) if prior else (None,)):
            if extra and (_UNCERTAIN.search(extra[1]) or not (_VIRTUAL.search(extra[1])
                          or _POP_SUBJECT.search(extra[1]) and _population_draw(extra[1]))):
                continue
            combined = extra[1] + clause if extra else clause
            if not (_VIRTUAL.search(table) or _VIRTUAL.search(combined)) or not _scope(combined, groups):
                continue
            for part in clause.split(","):
                if _OTHER.search(part) or not (re.search(_DRAW, part) or "连续分布" in part):
                    continue
                independent = _INDEPENDENT_DRAW.search(part)
                if not independent and not _population_draw(combined):
                    continue
                declared = _declared(part, fields)
                if len(declared) < 2:
                    continue
                refs = [quote]
                if extra:
                    refs.append(extra[2])
                if extra and not independent and not _population_draw(clause):
                    refs.reverse()
                yield refs, declared
                break


def _sample(slots, first, second):
    """从已匹配的序号中找三对代表值。遇到重复读数时允许更换先前选择。"""
    choices = defaultdict(list)
    for slot in slots:
        choices[Decimal(first[slot])].append((Decimal(second[slot]), slot))
    # 左、右节点为两列的不同读数，边为同一个序号。只需三条互不共用读数的边。
    paired = {}

    def assign(x, seen):
        for y, slot in choices[x]:
            if y in seen:
                continue
            seen.add(y)
            if y not in paired or assign(paired[y][0], seen):
                paired[y] = (x, slot)
                return True
        return False

    for x in choices:
        if assign(x, set()) and len(paired) == 3:
            return sorted(slot for _, slot in paired.values())
    return []


def _matches(t: ParsedTable, groups, fields):
    left, right = groups.values()
    aligned = sorted(left.keys() & right.keys())
    if len(aligned) < 3:
        return
    values = {}
    for field in fields:
        col = field.col
        readings = {r: field.reading(row[col]) for r, row in enumerate(t.rows, 1)}
        if len({value[1] for value in readings.values() if value}) != 1:
            continue
        common = {
            slot: a[0] for slot in aligned
            if (a := readings[left[slot]]) and a == readings[right[slot]]
        }
        if len({Decimal(v) for v in common.values()}) >= 3:
            values[col] = common

    # 同一对变量在同一组三个序号上均有区分度。不同列各自命中的序号不可拼接。
    best = None
    for a, b in combinations(values, 2):
        slots = sorted(values[a].keys() & values[b].keys())
        if len(slots) < 3 or best and len(slots) <= len(best[0]):
            continue
        sample = _sample(slots, values[a], values[b])
        if (not sample or all(Decimal(values[a][s]) == Decimal(values[b][s]) for s in sample)
                or any(not any(Decimal(values[c][s]) % 1 for s in sample) for c in (a, b))):
            continue
        best = slots, sample, (a, b)
    if best:
        slots, sample, pair = best
        # 其余同样匹配的参数只保留实际参与这组比较的格子，避免纳入同一行的无关字段。
        checked = [c for c, vals in values.items() if all(s in vals for s in slots)
                   and len({Decimal(vals[s]) for s in sample}) == 3
                   and any(Decimal(vals[s]) % 1 for s in sample)]
        return slots, sample, pair, checked


def _finding(t: ParsedTable, seq: int, quotes, groups, group: int, order: int, match):
    slots, sample, pair, checked = match
    rows = [0, *(g[s] for s in slots for g in groups.values())]
    # _Cell.loc 同时校验表头和数据格的合并状态。复用同一锚点时放弃整次比较。
    ids = [_Cell(t, r, c).loc for r in rows for c in (group, order, *checked)]
    if (not all(ids) or len(set(ids)) != len(ids)
            or {ref["unitId"] for ref in quotes}.intersection(ids)):
        return None
    left, right = groups.values()
    names = [_Cell(t, g[sample[0]], group).text for g in (left, right)]
    evidence = list(quotes)
    for g in (left, right):
        evidence.append(_Cell(t, g[sample[0]], group).source("对照的虚拟人群"))
    examples = []
    for slot in sample:
        ordinal = _Cell(t, left[slot], order).text
        shown = "、".join(_Cell(t, left[slot], c).text for c in pair)
        examples.append(f"序号 {ordinal} 为 {shown}")
        for g, name in zip((left, right), names):
            label = f"{name} 序号 {_Cell(t, g[slot], order).text}"
            for c in (order, *pair):
                evidence.append(_Cell(t, g[slot], c).source(f"{label} 的 {t.header[c]}"))
    for c in (*pair, order):
        if len(evidence) < 24:
            evidence.append(_Cell(t, 0, c).source("对应列的表头"))
    reason = (
        f"文中说明分批独立抽样。「{names[0]}」与「{names[1]}」有 {len(slots)} 对相同序号的虚拟个体，"
        f"其{t.header[pair[0]]}和{t.header[pair[1]]}的数值及显示精度逐项一致"
        f"（{'，'.join(examples)}）。请核对抽样记录、随机种子、个体对应关系和表格导出过程。"
    )
    item = make_finding(
        direction="AI26", local_id=f"AI26-{seq:04d}", rule_id="AI26-INDEPENDENT-DRAWS",
        severity=SEVERITY_WARNING, category="数据完整性", min_tier="standard",
        source=evidence[0], related=evidence[1:], reason=reason,
    )
    item["profileCellIds"] = sorted(ids)
    return item


def check_virtual_audit(doc: DocumentText, tables: list[ParsedTable]) -> CheckResult:
    """同一张个体表只报一次可回查的线索，使用项目筛查阈值。"""
    result = CheckResult("AI26")
    for table, (group, order, fields), units in _contexts(doc, tables):
        groups = _groups(table, group, order)
        if groups:
            for quotes, declared in _declarations(table, units, groups, fields):
                match = _matches(table, groups, declared)
                if match and (item := _finding(table, len(result.findings) + 1, quotes,
                                               groups, group, order, match)):
                    result.findings.append(item)
                    break
    return result
