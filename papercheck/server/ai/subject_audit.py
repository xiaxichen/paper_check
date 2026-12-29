"""AI23：核对样本检测、个体拟合、分析集包含关系和筛选去向。"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
import re
from unicodedata import normalize

from ..caption_role import DISPLAY_CODE
from .ai04_numeric import ParsedTable
from .findings import CheckResult, make_finding
from .record_audit import _Cell, _SAMPLE, _SUBJECT, _affirmed, _identifier, _norm, _section_scope
from .units import (
    DocumentText, TextUnit, KIND_FOOTNOTE, KIND_PARAGRAPH,
    KIND_TABLE_CAPTION, KIND_TABLE_ROW,
)


_REF = re.compile(r"(?:表|table)\s*("+DISPLAY_CODE+r")", re.I)


def _raw_label(t):
    """Source captions include the word '表', parsed labels often do not."""
    if t.printed_label is None:
        match = _REF.search(t.caption)
        return _norm(match[1]) if match else ""
    return re.sub(r"^(?:附录表|附表|表|table)", "", _norm(t.printed_label))


def _ref_labels(text):
    return {_norm(s) for s in _REF.findall(text)}
_SKIP = re.compile(r"参考文献|示例|练习|假设|假如|模板|模拟数据|虚构|修正前|更正前|勘误|原文有误|references")
_STUDY = re.compile(r"(?:研究|试验|中心|方案)(?:编号|号)?[:#-]?(?:[a-z0-9]+(?:[-_.][a-z0-9]+)*|[甲乙丙丁])")
_MISSING = re.compile(r"[-—./]+|n/?a|n/?d|nan|null|缺失|未测|未定|b(?:l?oq|ql|lq)|lloq|低于定量下限")
_NUMBER = re.compile(r"\d{1,12}(?:\.\d{1,10})?")
_COUNT = re.compile(r"(0|[1-9]\d{0,7})(?:人|例|名)?")
_ARM = re.compile(r"(?:试验|实验|对照|参比|受试|治疗|研究|安慰剂|高剂量|低剂量|中剂量|[甲乙丙丁]|"
                  r"(?<![a-z])[a-z]|\d+(?:\.\d+)?(?:mg|μg)?)组")


def _add(result, rule, reason, cells, *, category="数据完整性"):
    main, *related = cells
    warning = category == "数据完整性"
    result.findings.append(make_finding(
        direction="AI23", local_id=f"AI23-{len(result.findings)+1:04d}", rule_id="AI23-" + rule,
        severity="Warning" if warning else "Error", min_tier="standard" if warning else "relaxed",
        category=category, source=main, related=related, reason=reason,
    ))


def _quote(unit: TextUnit, start: int, end: int, note: str):
    ref = unit.to_source(unit.text[start:end].strip(), note)
    ref["offset"] = start
    return ref


def _sentences(units):
    for u in units:
        for m in re.finditer(r"[^。！？；;\n]+", u.text):
            if len(m[0]) <= 260:
                yield _norm(m[0]), u, m


def _contexts(doc, tables):
    """说明限同章节的邻近文字或对本表的明确引用，表号取印刷标记。"""
    units = [u for u in doc.units if u.kind != KIND_TABLE_ROW]
    by_id = {u.unit_id: i for i, u in enumerate(units)}
    by_caption, by_page, by_label = defaultdict(list), defaultdict(list), defaultdict(list)
    counts = Counter(t.page for t in tables)
    for i, u in enumerate(units):
        if u.unread:
            continue
        if u.kind == KIND_TABLE_CAPTION:
            by_caption[u.page, _norm(u.text)].append(i)
        elif u.kind in (KIND_PARAGRAPH, KIND_FOOTNOTE):
            by_page[u.page].append(i)
            for label in _ref_labels(u.text):
                by_label[label].append(i)
    seen = set()
    for t in tables:
        if (not t.rows or not t.header or not t.cell_ids or id(t) in seen
                or any(len(row) != len(t.header) for row in t.rows)):
            continue
        seen.add(id(t))
        at = by_id.get(t.unit_id)
        candidates = by_caption[t.page, _norm(t.caption)]
        if at is None and len(candidates) == 1:
            at = candidates[0]
        # 空的 printed_label 表示解析器仅给出物理表号，正文中的表号另有含义。
        label = _raw_label(t)
        nearby = set(by_label.get(label, ())) if label else set()
        titles = t.scope_title.split(" / ")
        if at is not None:
            titles.append(units[at].section or "")
            nearby.add(at)
            for direction in (-1, 1):
                for step in range(1, 5):
                    i = at + direction * step
                    if not 0 <= i < len(units):
                        break
                    u = units[i]
                    if (u.unread or u.page != t.page or u.kind not in (KIND_PARAGRAPH, KIND_FOOTNOTE)
                            or u.section != units[at].section or (direction < 0 and u.kind == KIND_FOOTNOTE)):
                        break
                    if (direction > 0 and u.kind != KIND_FOOTNOTE
                            and not re.match(r"^(?:注|表注|说明|本表|上表|其中)", u.text.strip())):
                        break
                    nearby.add(i)
        elif counts[t.page] == 1:
            nearby.update(by_page[t.page])
        scopes = {_section_scope(h) for h in titles} - {""}
        study = set(_STUDY.findall(" ".join(_norm(s) for s in [*titles, t.caption])))
        text = []
        for i in sorted(nearby):
            u = units[i]
            scope = _section_scope(u.section or "")
            refs = _ref_labels(u.text)
            stated = set(_STUDY.findall(_norm(u.text)))
            if (u.unread or (scope and scope not in scopes)
                    or (i != at and refs and refs != {label})
                    or (stated and study and stated != study)
                    or (i != at and u.page != t.page and not (scope and scope in scopes))):
                continue
            text.append(u)
        context = " ".join(_norm(s) for s in [*titles, t.caption, *t.header, *(u.text for u in text)])
        if not _SKIP.search(context):
            yield t, text, context


@dataclass(slots=True)
class _Grid:
    table: ParsedTable
    transposed: bool = False

    @property
    def rows(self):
        return range(1, len(self.table.header) if self.transposed else len(self.table.rows) + 1)

    @property
    def headers(self):
        if self.transposed:
            return [_norm(self.table.header[0]), *(_norm(row[0]) for row in self.table.rows)]
        return [_norm(h) for h in self.table.header]

    def cell(self, r, c):
        return _Cell(self.table, c, r) if self.transposed else _Cell(self.table, r, c)

    def valid(self, r, columns):
        locs = set()
        for c in columns:
            cell = self.cell(r, c)
            name = self.cell(0, c)
            if (not cell.loc or cell.loc in locs or (name.row, name.col) in self.table.merged_cells
                    or not cell.text or _MISSING.fullmatch(_norm(cell.text))):
                return False
            locs.add(cell.loc)
        return True


def _index(headers, pattern):
    found = [c for c, h in enumerate(headers) if pattern.fullmatch(h)]
    return found[0] if len(found) == 1 else None


def _refs(cells):
    """同一物理格同时出现在两个证据位置时，放弃这次比较。"""
    sources = [cell.source(note) for cell, note in cells]
    ids = {ref["locationId"] for ref in sources}
    return sources if None not in ids and len(ids) == len(sources) else []


_BATCH = re.compile(r"(?:实验室|分析|检测|检验|测定|定量|上机)?批(?:次|号)(?:编号|号|id)?|"
                    r"(?:analytical|assay|test)?(?:batch|run)(?:id|no\.?|number)?")
_ASSAY = re.compile(
    r"(?:(?:血药|血浆|样本|样品|药物|定量|实测|测定|检测|分析){0,3}浓度|(?:定量|实测|测定|检测)(?:值|结果)|"
    r"pcorres|(?:observed|measured)?conc(?:entration)?)(?:\([^()]{1,20}\)|\[[^]]{1,20}\])?"
)
_REPEAT = re.compile(
    r"质控|校准|标准品|复孔|双孔|技术重复|重复进样|重新进样|平行样|重分析|再分析|"
    r"复测|重测|复验|重复(?:测定|检测|分析|定量|实验)|一式[两二三\d]份|"
    r"(?:检测|分析|测定|进样)[两二三2-9]次|[两二三2-9]次(?:检测|测定|进样)|"
    r"replicate|re-?analy|retest|re-?inject|isr|duplicate(?:assay|measurement)"
)
_BETWEEN = re.compile(r"跨批|(?:不同|两个|2个|两|[23]个|多个)(?:检测|分析)?批|不同的批次|separatebatches")
_WITHIN = re.compile(r"(?<!不)同一?(?:检测|分析)?批|批内|每(?:一|个)?批|各批|within(?:a|the)?batch|samebatch")
_PARALLEL = re.compile(r"平行(?:测定|检测|分析|定量|试验)|平行双样")
_NONOBS = re.compile(r"填充|四舍五入|舍入|取整|插补|替代值|统一赋值|保留.{0,5}位|预测|模拟|占位|共用|复用|重复列示|"
                    r"round(?:ed|ing)|predicted|simulat|imput|template")


def _sample_rows(grid, headers, context, result):
    sample = _index(headers, _SAMPLE)
    batch = _index(headers, _BATCH)
    values = [c for c, h in enumerate(headers) if _ASSAY.fullmatch(h)]
    if sample is None or batch is None or not values or _NONOBS.search(context):
        return
    # 分批平行测定可解释跨批相同的读数，同一批内重复仍需看具体说明。
    if (_affirmed(_REPEAT, context)
            or _PARALLEL.search(context) and (not _BETWEEN.search(context) or _WITHIN.search(context))
            or re.search(r"(?:每批|批内|(?<!不)同批).{0,15}(?:[两二三\d]次|[双两二三\d]份)", context)):
        return
    matches = defaultdict(list)
    for r in grid.rows:
        if not grid.valid(r, range(len(headers))):
            continue
        row = tuple(normalize("NFKC", grid.cell(r, c).text) for c in range(len(headers)))
        fields = " ".join(row).casefold()
        if (not _identifier(row[sample]) or not re.fullmatch(r"(?:批次?|第)?[a-zA-Z0-9甲乙丙丁._-]{1,20}(?:批次?)?", row[batch])
                or sum(ch.isdigit() for ch in row[batch]) > 9
                or any(not _NUMBER.fullmatch(row[c]) or Decimal(row[c]) <= 0 for c in values)
                or _REPEAT.search(fields) or _PARALLEL.search(fields) or _NONOBS.search(fields)):
            continue
        matches[row].append(r)
    for row, rows in matches.items():
        if len(rows) < 2:
            continue
        a, b = rows[:2]
        refs = _refs((grid.cell(r, c), label)
                     for c, label in ((values[0], "定量结果"), (sample, "样本编号"), (batch, "检测批次"))
                     for r in (a, b))
        if refs:
            _add(result, "SAMPLE-BATCH-DUPLICATE",
                 f"样本 {row[sample]} 在批次 {row[batch]} 有 {len(rows)} 条逐字段相同的记录，"
                 f"其中{grid.cell(0, values[0]).text}均为 {row[values[0]]}。"
                 "请核对同批平行测定安排、复测记录和数据导入清单。", refs)


_PARAMETER = re.compile(
    r"(cl(?:/f|r|h|int)?|v(?:[123]|c|p|d|ss|z)?(?:/f)?|q[23]?|ka|ke|kel|k(?:10|12|21)|"
    r"f[12]?|alag[12]?|tlag|vmax|km|清除率|表观清除率|分布容积|表观分布容积|吸收速率常数|生物利用度)"
    r"(?:\([^()]{1,22}\)|\[[^]]{1,22}\]|%)?"
)
_FIT = re.compile(r"(?:独立|单独|逐一|逐例|逐人|分别)(?:进行|自由)?(?:估计|估算|拟合)|"
                  r"(?:拟合|估计).{0,8}相互独立|individuallyfit|independently(?:fitted|estimated)")
_FIT_SKIP = re.compile(r"固定|锁定|共享|典型(?:值|参数)|群体均值|设定值|场景|收缩|贝叶斯|约束|初始值|"
                       r"同一(?:套|条|批)?(?:实测)?(?:浓度)?(?:曲线|数据)|同一受试者|边界值|未收敛|拟合失败|"
                       r"后验|先验|联合拟合|整体拟合|合并估计|未(?:对.{0,16})?独立拟合|"
                       r"fixed|shared|typical|scenario|shrinkage|bayes|ebe|posthoc")
_AUX = re.compile(r"序号|行号|姓名|年龄.*|性别|体重.*|身高.*|name|age|sex|weight|height|gender")


def _fits(grid, headers, units, context, result):
    identity = [c for c, h in enumerate(headers) if _SUBJECT.fullmatch(h) or h == "编号"]
    params = {c: m[1] for c, h in enumerate(headers) if (m := _PARAMETER.fullmatch(h))}
    if (len(identity) != 1 or len(set(params.values())) < 3 or not _FIT.search(context)
            or not re.search(r"受试者|患者|个体|subject|patient|participant", context)
            or not re.search(r"实测|观测|自由估计|measured|observed|freelyestimated", context)
            or _affirmed(_NONOBS, context) or _affirmed(_FIT_SKIP, context)):
        return
    evidence = next((_quote(u, *m.span(), "文中对个体拟合方式的说明")
                     for text, u, m in _sentences(units) if _affirmed(_FIT, text)), None)
    if not evidence:
        return
    ident = identity[0]
    fields = [c for c, h in enumerate(headers) if c != ident and not _AUX.fullmatch(h)]
    matches = defaultdict(dict)
    for r in grid.rows:
        if not grid.valid(r, [ident, *fields]):
            continue
        code = _identifier(grid.cell(r, ident).text)
        values = [normalize("NFKC", grid.cell(r, c).text) for c in params]
        key = tuple(normalize("NFKC", grid.cell(r, c).text) for c in fields)
        if (not code or _FIT_SKIP.search(_norm(" ".join(key))) or _NONOBS.search(_norm(" ".join(key)))
                or any(not re.fullmatch(r"\d{1,12}\.\d{2,10}", v) for v in values)):
            continue
        amounts = [Decimal(v) for v in values]
        if (min(amounts) > 0 and len(set(amounts)) >= 3
                and sum(n * 10 != int(n * 10) for n in amounts) >= 2):
            matches[key].setdefault(code, r)
    for group in matches.values():
        if len(group) < 2:
            continue
        rows = list(group.values())[:2]
        shown = list(params)[:4]
        refs = _refs((grid.cell(r, c), grid.cell(0, c).text) for c in [*shown, ident] for r in rows)
        if not refs:
            continue
        names = "、".join(grid.cell(r, ident).text for r in rows)
        if len(group) > 2:
            names = f"{len(group)} 个编号（如 {names}）"
        details = "、".join(f"{grid.cell(0, c).text} 为 {grid.cell(rows[0], c).text}" for c in shown)
        _add(result, "INDIVIDUAL-FIT-REPEAT",
             f"文中说明按个体独立拟合。{names}的 {len(params)} 个参数数值和显示精度逐项相同（{details}）。"
             "请核对各编号的实测曲线、固定参数设置及拟合结果导出记录。", [*refs, evidence])


_SETS = {
    "全分析集": "FAS", "符合方案集": "PPS", "符合方案分析集": "PPS", "pp": "PPS",
    "安全性分析集": "SS", "安全性集": "SS", "安全集": "SS",
    "意向性治疗集": "ITT", "意向治疗集": "ITT", "改良意向性治疗集": "mITT",
    "药代动力学分析集": "PKS", "药代动力学参数集": "PKPS", "药代动力学浓度集": "PKCS",
}
_SETS.update({label.lower(): label for label in _SETS.values()})
_NAMES = "|".join(sorted(_SETS, key=len, reverse=True))
_TOKEN = re.compile(rf"(?<![a-z])({_NAMES})(?![a-z])(?:\(({_NAMES})\))?")
_SET_SKIP = re.compile(
    r"按实际|实际治疗|按治疗|交叉设计|交叉试验|分组依据|换组|转组|重新分组|各自独立|部分重叠|"
    r"非子集|并非|不属于|不一定|未必|另行|额外纳入|另外纳入|另加|另含|亚组分析|"
    r"人次|记录数|观测数|样本数|事件数|不同截止|不同访视|不同时间|不同版本|重新定义|计划人数|估算|加权"
)
_SET_COLUMN = re.compile(r"分析集|分析人群|人群|数据集|分析集名称|分析集类别|population|analysisset")
_GROUP_COLUMN = re.compile(r"组|组别|组名|分组|治疗组|队列|arm|group|cohort")
_COUNT_COLUMN = re.compile(r"(?:受试者|患者)?(?:人数|例数|总人数|总例数)|n|count")
_COUNT_SUFFIX = re.compile(r"(?:(?:人数|例数)?\((?:例|人|名|人数|例数|n)\)|人数|例数)$")
_NOT_ACTUAL = re.compile(
    r"(?<!分析)计划|预计|预期|预估|估计|预测|预定|目标(?:人数|例数|样本量|纳入|入组)|"
    r"拟(?:招募|纳入|筛选|筛查|入组|定|fas|pps|itt)|至少|至多|少于|多于|不超过|不少于|"
    r"大概|大致|将近|接近|近似|(?:约|近|[≈~])(?=[^。；，,]{0,18}\d)|"
    r"\d+(?:余|多)(?:例|名|人)|\d+(?:例|名|人)(?:左右|上下|以上|以下|之多)"
)
_CUTOFF = re.compile(
    r"(?<!\d)(?:[12]\d{3}[-./]\d{1,2}(?:[-./]\d{1,2})?|(?:[12]\d{3}年)?\d{1,2}月(?:\d{1,2}[日号])?)(?!\d)"
)
_OVERALL = re.compile(r"全体|总体|全样本|总人群|全人群|全部人群|所有组|全部组|各组总计|合并(?:人群|各组|组别|后)|全研究|全试验")


def _mixed_counts(text, prefix):
    """共同截点和组别可以在句首声明，第二个数字前新引入的口径须单独核实。"""
    if _NOT_ACTUAL.search(text):
        return True
    dates = {tuple(map(int, re.findall(r"\d+", m[0]))) for m in _CUTOFF.finditer(text)}
    if len(dates) > 1 or (dates and not _CUTOFF.search(prefix)):
        return True
    if re.search(r"截至|截止|数据截点|锁库日", text) and not dates:
        return True
    if _OVERALL.search(text) and (_ARM.search(text) or not _OVERALL.search(prefix)):
        return True
    return False


def _set_name(token):
    if token and (not token[2] or _SETS[token[1]] == _SETS[token[2]]):
        return _SETS[token[1]]
    return ""


def _relation(text):
    """只接受两个集合及明确方向，表中缩写的排列顺序没有包含意义。"""
    marks = list(_TOKEN.finditer(text))
    if len(marks) != 2 or re.search(
            r"若|假如|可能|通常|一般|举例|除外|不含|而非|否认|不再|是否|(?<!一)部分|之外|以外|其他来源|额外|还包括|另有", text):
        return None
    left, right = marks
    a, b = _set_name(left), _set_name(right)
    if not a or not b or a == b:
        return None
    between, tail = text[left.end():right.start()], text[right.end():]
    if (re.fullmatch(r"(?:是|为|定义为|属于|系)", between) and re.match(r"的?(?:真?子集|子人群|一部分)", tail)
            or re.fullmatch(r"(?:中|内)?的?(?:所有|全部)?(?:受试者|患者|成员)?(?:均|都|全部)?(?:属于|包含于|纳入|来自|⊂|⊆)", between)
            or re.fullmatch(r"(?:仅|全部)?(?:由|选自|取自|从)", between)
            and re.match(r"(?:当?中|内|里).{0,72}(?:组成|构成|者|受试者|患者|选取|筛选)", tail)
            and not re.search(r"以及|和其他|或其他|再加|补充|连同", tail)):
        return a, b
    if (re.fullmatch(r"(?:完整|完全)?(?:包含|包括|涵盖)(?:所有|全部)?", between)
            and not re.match(r"的?(?:中|内|若干|一些)", tail)):
        return b, a
    return None


def _definitions(units):
    definitions = {}
    for text, u, m in _sentences(units):
        relation = _relation(text)
        if not relation:
            continue
        groups = set(_ARM.findall(text))
        if re.search(r"仅限|限于|仅适用", u.text):
            groups.update(_ARM.findall(_norm(u.text)))
        if len(groups) > 1 or re.search(r"仅在|亚组|第.{1,4}(?:周期|周|日|次访视)|截至|截止", text):
            continue
        group = next(iter(groups), "")
        definitions[(*relation, group)] = _quote(u, *m.span(), "文中明确的分析集包含关系")
    return definitions


def _population(grid, headers):
    """同时处理分析集按行、按列和每组每集一行的结构。"""
    label = _index(headers, _SET_COLUMN)
    group = _index(headers, _GROUP_COLUMN)
    count = _index([re.sub(r"\([例名人]\)$", "", h) for h in headers], _COUNT_COLUMN)
    if label is not None and group is not None and count is not None and not grid.transposed:
        for r in grid.rows:
            if not grid.valid(r, range(len(headers))):
                continue
            name = _set_name(_TOKEN.fullmatch(_norm(grid.cell(r, label).text)))
            n = _COUNT.fullmatch(_norm(grid.cell(r, count).text))
            arm = _norm(grid.cell(r, group).text)
            if name and n and _ARM.fullmatch(arm):
                fields = tuple(grid.cell(r, c).text for c in range(len(headers)) if c not in (label, group, count))
                yield (arm, fields), name, int(n[1]), grid.cell(r, count), grid.cell(r, label), grid.cell(r, group)
        return
    if not (_SET_COLUMN.fullmatch(headers[0]) or _GROUP_COLUMN.fullmatch(headers[0])):
        return
    arms = {c: _COUNT_SUFFIX.sub("", h) for c, h in enumerate(headers[1:], 1)
            if (_ARM.fullmatch(_COUNT_SUFFIX.sub("", h)) or _COUNT_COLUMN.fullmatch(h)
                or _COUNT_SUFFIX.sub("", h) in {"合计", "总体", "总计"})}
    dims = [c for c in range(1, len(headers)) if c not in arms]
    for r in grid.rows:
        name_cell = grid.cell(r, 0)
        raw = _norm(name_cell.text)
        name = _set_name(_TOKEN.fullmatch(_COUNT_SUFFIX.sub("", raw)))
        if not name or not name_cell.loc or not grid.valid(r, dims):
            continue
        fields = tuple(grid.cell(r, c).text for c in dims)
        for c, arm in arms.items():
            h = headers[c]
            value, arm_cell = grid.cell(r, c), grid.cell(0, c)
            n = _COUNT.fullmatch(_norm(value.text))
            if (not n or not value.loc or not arm_cell.loc
                    or not (_COUNT_COLUMN.fullmatch(h) or _COUNT_SUFFIX.search(h) or _COUNT_SUFFIX.search(raw)
                            or re.search(r"人数|例数|[（(][例人名n][）)]", grid.table.caption)
                            or re.search(r"[人例名]$", value.text))):
                continue
            yield (arm, fields), name, int(n[1]), value, name_cell, arm_cell


def _subsets(grid, headers, units, context, result):
    if _SET_SKIP.search(context) or not any(_SET_COLUMN.fullmatch(h) or _GROUP_COLUMN.fullmatch(h)
                                            for h in headers):
        return
    if _NOT_ACTUAL.search(" ".join([_norm(grid.table.caption), *headers])):
        return
    definitions = _definitions(units)
    if not definitions:
        return
    counts = defaultdict(lambda: defaultdict(list))
    for key, name, *item in _population(grid, headers):
        counts[key][name].append(item)
    for (arm, _), entries in counts.items():
        applicable = {(child, parent): source for (child, parent, group), source in definitions.items()
                      if not group or arm == group}
        for (child, parent), definition in applicable.items():
            if (parent, child) in applicable or len(entries[child]) != 1 or len(entries[parent]) != 1:
                continue
            small, x, child_label, group = entries[child][0]
            large, y, parent_label, _ = entries[parent][0]
            if small <= large:
                continue
            refs = _refs([(x, f"{child} 人数"), (y, f"{parent} 人数"), (child_label, "子集"),
                          (parent_label, "所属分析集"), (group, "对应组别或人数列")])
            if refs:
                _add(result, "ANALYSIS-SUBSET",
                     f"文中明确 {child} 是 {parent} 的子集。「{group.text}」中 {child} 有 {small} 人，"
                     f"超过同组 {parent} 的 {large} 人，相差 {small-large} 人。请核对分组依据和分析集名单。",
                     [*refs, definition], category="计算错误")


_PERSON = re.compile(r"(?<!\d,)(?<![\d.])(?P<n>0|[1-9]\d{0,7})\s*(?:人(?!次)|名|例)"
                     r"(?:\s*(?:受试者|患者|参加者|参与者|志愿者))?")
_SET_NUMBER = re.compile(_TOKEN.pattern + r"(?:中|的)?(?:共计?|实际|包括|包含)?(?:有|纳入|入组)?"
                         r"(?:受试者|患者|人数|例数)?(?:为|[:=])?$")
_STRATUM = re.compile(r"(?:第[一二三四五六七八九十\d]+(?:阶段|期|周期|周|天|次访视)|"
                      r"(?:队列|人群|阶段|批次)[a-z甲乙丙丁\d]+|\d+(?:\.\d+)?(?:mg|μg)|"
                      r"男性|女性|成人|儿童|老年|[12]\d{3}年)")


def _subset_text(doc, result):
    """正文须在同一句给出两处带集名的人数，定义限本段或紧邻上段。"""
    for i, u in enumerate(doc.units):
        if (u.unread or u.kind != KIND_PARAGRAPH or not _PERSON.search(u.text)
                or not _TOKEN.search(_norm(u.text)) or len(u.text) > 900):
            continue
        units = [u]
        if i:
            prev = doc.units[i-1]
            if not prev.unread and prev.kind == KIND_PARAGRAPH and prev.page == u.page and prev.section == u.section:
                units.insert(0, prev)
        context = " ".join(_norm(t.text) for t in units) + _norm(u.section or "")
        if (_SET_SKIP.search(context) or _SKIP.search(context) or _REF.search(context)
                or _STRATUM.search(_CUTOFF.sub("", context)) or len(set(_STUDY.findall(context))) > 1):
            continue
        definitions = _definitions(units)
        if not definitions:
            continue
        for text, _, sentence in _sentences([u]):
            numbers = list(_PERSON.finditer(sentence[0]))
            arms = set(_ARM.findall(text))
            if len(numbers) != 2 or len(arms) > 1 or len(list(_TOKEN.finditer(text))) != 2:
                continue
            arm = next(iter(arms), "")
            prefix = _norm(sentence[0][:numbers[0].start()])
            if _mixed_counts(text, prefix) or (arm and arm not in prefix):
                continue
            entries = {}
            for m in numbers:
                prefix = re.split(r"[，,、]", sentence[0][:m.start()])[-1]
                name = _set_name(_SET_NUMBER.search(_norm(prefix)))
                if name:
                    source = _quote(u, sentence.start()+m.start()-len(prefix), sentence.start()+m.end(), name+" 人数")
                    source["offset"] = sentence.start()+m.start()
                    entries[name] = int(m["n"]), source
            for (child, parent, group), definition in definitions.items():
                if ((group and group != arm) or child not in entries or parent not in entries
                        or (parent, child, group) in definitions):
                    continue
                small, x = entries[child]
                large, y = entries[parent]
                if small > large:
                    _add(result, "ANALYSIS-SUBSET",
                         f"文中明确 {child} 是 {parent} 的子集。{arm.upper()} {child} 有 {small} 人，"
                         f"超过 {parent} 的 {large} 人，相差 {small-large} 人。请核对分组依据和分析集名单。",
                         [x, y, definition], category="计算错误")


_TOTAL = r"(?:接受|参加|进行|完成)?(?:了)?(?:筛选|筛查)"
_FAILED = r"(?:(?:筛选|筛查)(?:失败|不合格|未通过)|未(?:通过|能通过)(?:筛选|筛查))"
_ENTERED = r"(?:(?:正式|实际|最终|成功|已|随机){0,2}入组)"
_COUNTS = {
    "total": (_TOTAL, "筛选人数"),
    "failed": (_FAILED, "筛选失败人数"),
    "entered": (_ENTERED, "实际入组人数"),
}
_BEFORE = {key: re.compile(r"(?<!未)" + role + r"(?:的|了|总数|总|受试者|患者|人数|例数|者){0,3}(?:共计?|为|有|[:=])?$")
           for key, (role, _) in _COUNTS.items()}
_AFTER = {key: re.compile(r"^(?:均|都|全部|最终|已)?(?:已)?"+role+
                          (r"(?!失败|不合格|未通过)" if key == "total" else ""))
          for key, (role, _) in _COUNTS.items()}
_ONCE = re.compile(r"(?:每(?:位|名)?(?:人|受试者|患者)|各受试者)(?:均|仅|只|接受|参加|进行|计|筛选|筛查){1,5}(?:一|1)次|"
                   r"(?:每人|按人|按编号|已)去重|无重复筛选|未重复筛选|未重新筛选|仅筛选一次")
_CLOSED = re.compile(
    r"(?:全部|所有|每名|均).{0,15}(?:确定|明确|确认|完成).{0,9}(?:去向|入组|筛选结局)|"
    r"(?:去向|结局|入组状态|筛选结果).{0,12}(?:均已|全部)(?:确定|明确|确认)|"
    r"(?:仅有|只有|仅分为).{0,16}(?:两|2)(?:种|类|个)|"
    r"(?:仅有|只有|仅分为).{0,8}(?:筛选失败.{0,6}入组|入组.{0,6}筛选失败)"
)
_REMAINDER = re.compile(r"(?:其余|余下|剩余)(?:的)?\d{1,8}(?:人|名|例)(?:受试者|患者)?(?:均|都|全部)?(?:已)?"
                        rf"(?:{_ENTERED}|{_FAILED})")
_FLOW_SKIP = re.compile(
    r"预筛|初筛|复筛|再次筛|重筛|重复筛|重新筛|多次筛|二次筛|[二两三]轮|人次|待定|尚未|尚有|仍在|进行中|"
    r"有待|待确认|待入组|待筛选|未确定|未确认|未明确|暂缓|待核|截至|截止|随访|中期|期中|另有|另行|转入|转出|撤回|"
    r"拒绝|放弃|退出|失联|失访|未(?:能)?入组|第三类|其他去向|其它去向|亚组|部分中心|多阶段|"
    r"预计|计划|拟入|拟筛|估(?:算|计)|预测|约(?:有|为)?\d|至少|至多|上限|可能|模拟|预期|目标|去重前"
)


def _closed_flow(text):
    clean = re.sub(r"(?:无|未)(?:重复|重新)筛选", "", text)
    if (_SKIP.search(text) or _FLOW_SKIP.search(clean) or _NOT_ACTUAL.search(clean)
            or any(len(set(p.findall(text))) > 1 for p in (_STUDY, _ARM, _STRATUM))):
        return False
    return bool(_REMAINDER.search(text) or (_ONCE.search(text) and _CLOSED.search(text)))


def _flow(result, entries, extra=(), group=""):
    if set(entries) != set(_COUNTS):
        return
    total, base = entries["total"]
    failed, fail = entries["failed"]
    enrolled, final = entries["entered"]
    if total > 0 and failed + enrolled != total:
        _add(result, "SCREENING-FLOW",
             f"{group}文中列明筛选后的两种去向，筛选失败 {failed} 人，入组 {enrolled} 人，"
             f"合计 {failed} + {enrolled} = {failed+enrolled} 人，与筛选总数 {total} 人相差 "
             f"{abs(total-failed-enrolled)} 人。请核对筛选日志和最终入组名单。",
             [final, base, fail, *extra], category="人数去向")


def _flow_counts(unit):
    for match in _PERSON.finditer(unit.text):
        before = re.split(r"[，,。；;\n]", unit.text[max(0, match.start()-32):match.start()])[-1]
        after = re.split(r"[，,。；;\n]", unit.text[match.end():match.end()+32])[0]
        roles = [k for k in _COUNTS if _BEFORE[k].search(_norm(before)) or _AFTER[k].search(_norm(after))]
        if "failed" in roles and "total" in roles and _BEFORE["failed"].search(_norm(before)):
            roles.remove("total")
        if len(roles) != 1:
            yield "", None
            continue
        k = roles[0]
        source = _quote(unit, match.start()-len(before), match.end()+len(after), _COUNTS[k][1])
        source["offset"] = match.start()
        yield k, (int(match["n"]), source)


def _screening_text(doc, result):
    for i, first in enumerate(doc.units):
        if first.unread or first.kind != KIND_PARAGRAPH or "筛" not in first.text or len(first.text) > 750:
            continue
        counts = list(_flow_counts(first))
        if not counts or counts[0][0] != "total":
            continue
        units = [first]
        for u in doc.units[i+1:i+5]:
            if (u.unread or u.kind != KIND_PARAGRAPH or u.section != first.section
                    or u.page-first.page not in (0, 1) or len(u.text) > 450):
                break
            if len(counts) >= 3 and not re.match(r"^(?:其余|另有|另外|其中|所有|每|尚|仍|注)", u.text):
                break
            units.append(u)
            counts.extend(_flow_counts(u))
        if len(counts) != 3 or len(dict(counts)) != 3 or any(not k for k, _ in counts):
            continue
        text = _norm(first.section or "") + " ".join(_norm(u.text) for u in units)
        if not _closed_flow(text):
            continue
        # 总数属于全试验时，后文新出现的单一中心或治疗组也不应与其相减。
        prefix = _norm((first.section or "") + first.text[:_PERSON.search(first.text).start()])
        if _mixed_counts(text, prefix) or any(
                set(p.findall(text)) - set(p.findall(prefix)) for p in (_ARM, _STUDY, _STRATUM)):
            continue
        refs = [_quote(u, 0, len(u.text), "筛选方式及去向说明") for u in units
                if not _PERSON.search(u.text) and (_ONCE.search(_norm(u.text)) or _CLOSED.search(_norm(u.text)))]
        _flow(result, dict(counts), refs)


def _screening_table(grid, headers, units, context, result):
    if not _closed_flow(context):
        return
    cols = {}
    for key, (role, _) in _COUNTS.items():
        c = _index(headers, re.compile(role + r"(?:总)?(?:例数|人数|者人数)?(?:\([例人名]\))?"))
        if c is None:
            return
        cols[key] = c
    if not re.search(r"人数|例数|\([例名人]\)", "".join(headers) + grid.table.caption):
        return
    extra = [_quote(u, *m.span(), "筛选方式及去向说明") for text, u, m in _sentences(units)
             if _ONCE.search(text) or _CLOSED.search(text) or _REMAINDER.search(text)]
    if not extra or any(c not in cols.values() and re.search(r"未完成|待|退出|其他|拒绝|撤回|转入", h)
                        for c, h in enumerate(headers)):
        return
    group_column = _index(headers, re.compile(r"组别|分组|中心|中心编号|队列|阶段|研究"))
    for r in grid.rows:
        group_cols = [] if group_column is None else [group_column]
        if not grid.valid(r, [*cols.values(), *group_cols]):
            continue
        entries = {}
        for key, c in cols.items():
            cell = grid.cell(r, c)
            if n := _COUNT.fullmatch(_norm(cell.text)):
                entries[key] = int(n[1]), cell.source(_COUNTS[key][1])
        names = [grid.cell(r, c) for c in group_cols]
        if any(not re.fullmatch(r"[\w.-]{1,16}", cell.text) or sum(c.isdigit() for c in cell.text) > 9
               for cell in names):
            continue
        _flow(result, entries, [*(cell.source("筛选人群") for cell in names), *extra[:2]],
              f"「{headers[group_column]} {names[0].text}」" if names else "")


def check_subject_audit(doc: DocumentText, tables: list[ParsedTable]) -> CheckResult:
    """逐表、逐段检查可直接追溯的记录和明确计数关系。"""
    result = CheckResult("AI23")
    _screening_text(doc, result)
    _subset_text(doc, result)
    for table, units, context in _contexts(doc, tables):
        for transposed in (False, True):
            if transposed:
                first = _norm(table.rows[0][0])
                if not (_PARAMETER.fullmatch(first) or _TOKEN.fullmatch(_COUNT_SUFFIX.sub("", first))
                        or _ARM.fullmatch(_COUNT_SUFFIX.sub("", first)) or "筛" in first):
                    continue
            grid = _Grid(table, transposed)
            headers = grid.headers
            if not transposed:
                _sample_rows(grid, headers, context, result)
            _fits(grid, headers, units, context, result)
            _subsets(grid, headers, units, context, result)
            _screening_table(grid, headers, units, context, result)
    return result
