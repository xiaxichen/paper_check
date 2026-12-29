"""AI29 对照同一张分中心表与邻接正文中的分组应答人数和粗应答率。"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
import re
from unicodedata import normalize

from .ai04_numeric import ParsedTable
from .findings import CheckResult, SEVERITY_ERROR, make_finding
from .record_audit import _Cell, _MISSING, _affirmed, _norm
from .units import (
    DocumentText, KIND_FOOTNOTE, KIND_HEADING, KIND_PARAGRAPH, KIND_TABLE_CAPTION, KIND_TABLE_ROW,
)


_SITE = re.compile(r"(?:研究|临床|临床试验|试验|医疗)?中心(?:号|编号|代号|名称|名|编码|代码|id)?|(?:site|centre|center)(?:id|name|no\.?)?")
_UNIT = re.compile(r"(?:\((?:人|名|例|n|人数|例数)\)|\[(?:人|名|例|n)\]|/(?:人|名|例|n))$")
_METRIC = re.compile(
    r"([a-z0-9\u3400-\u9fff][a-z0-9\u3400-\u9fff-]{0,17}?)组?[:_-]?(应答|可评价|可评估)"
    r"(?:者|受试者|患者|病例)?(?:总人数|总例数|人数|例数|数|人|例|n)?"
)
_BAD_ARM = re.compile(r"未|非|无|不|率|预计|目标|所有|总体|全部|各组|合计|总计|亚组|中心|应答|可评|^总$")
_TOTAL = re.compile(r"(?:(?:全部|所有|全体|各|研究)?中心)?(?:合计|总计|总和|总数|总体)|全部(?:中心)?|所有中心|total|overall")
_COUNT = re.compile(r"(0|[1-9]\d{0,7})(?:人|名|例)?")
_LABEL = re.compile(r"(?:附?表|table)([a-z]?\d+(?:[-.]\d+)*)")
_CN = "零一二三四五六七八九十"
_N = r"(?:[0-9]{1,4}|[一二两三四五六七八九十]{1,3})"
_WHO = rf"(?:所有|全部|全体|各|多|{_N})[个家所]?(?:研究|试验)?中心"
_POOL = re.compile(
    rf"(?:合并|汇总|合计)(?:了|来自|上述|以上)?(?:附?表[a-z]?\d+(?:中|的|所列)?)?({_WHO})|"
    rf"({_WHO})(?:的)?(?:数据|结果|人数|病例|受试者)?(?:合并|汇总|合计|总计|共计)|跨中心(?:合并|汇总|合计)"
)
_WHEN = re.compile(
    rf"第?({_N})(?:个)?(周|日|天|月|年|次访视|次随访|周期|疗程|阶段)|"
    rf"(访视|随访|week|visit|day|v|w|d)({_N})|基线|末次访视|治疗结束|随访结束|"
    r"(?:19|20)\d\d[-/.]\d{1,2}[-/.]\d{1,2}"
)
_RELATIVE_TIME = re.compile(r"首月|末月|首周|末周|首次访视|末次访视|治疗前|治疗后")
_ONE_SITE = re.compile(r"单个?中心|本中心|该中心|某一?中心|每个中心|逐中心|各中心分别")
_SCOPE = re.compile(
    r"(?:研究|试验|方案|队列)(?:编号|号)?[:#-]?(?:[a-z0-9][a-z0-9_-]*|[甲乙丙丁](?!药|组))|"
    r"成人|儿童|青少年|老年|男性|女性|国内|国外|境内|境外|高危|低危|初治|复治"
)
_SKIP = re.compile(
    r"方案设计|(?<!分析)计划|预计|预期|期望|目标|预测|假设|假如|拟定|拟纳入|模拟|模板|示例|样例|教学|"
    r"修订前|更正|既往研究|历史对照|外部|另一(?:项|组)|参考文献|节选|举例|抽取|选取|部分中心|"
    r"仅(?:含|用|合并|纳入|统计|限)|其中[一二两三四五六七八九\d]+个中心|其余中心|其他中心|"
    r"分层|加权|权重|调整|校正|矫正|标准化|平均|均值|回归|模型|估计|估算|"
    r"mantel|cmh|kaplan|weighted|adjusted|stratified|standardized|"
    r"重叠|重复|交叉纳入|交叉计|多次计|转中心|转院|跨中心(?:就诊|登记|入组|转诊)|去重|共享|共用|人次|例次|事件数|"
    r"同一(?:名|位)?(?:患者|受试者).{0,12}(?:多|[两二三])个中心|"
    r"脱落|失访|插补|填补|缺失|排除|剔除|合并单元格|小计|续表|\(续\)|"
    r"全分析|安全集|安全性分析|符合方案|意向(?:性)?治疗|按方案(?:集|分析|人群)|随机化?人数|随机入组|全部随机|"
    r"入组人数|入组总数|总入组|所有入组|所有随机|不同分母|另[一用]分母|替代分母|"
    r"(?<![a-z])(?:itt|mitt|fas|pps?|ss)(?![a-z])|敏感性分析|亚组|子集|分母变更|"
    r"期中|中期分析|截止|截至|累计|累积|持续应答|完全应答|部分应答|最佳应答|客观应答|"
    r"截尾|截断|直接舍去"
)
_APPROX = re.compile(r"约(?:为|有|计|\d)|大约|近似|至少|至多|超过|不足|大于|小于|≤|≥")
_NEGATED = re.compile(
    r"(?:无|没有|互不|不|未|未经|未做|未作|未进行|未采用|未使用)(?:中心|按中心)?"
    r"(?:分层|加权|权重|调整|校正|重叠|重复)(?:[、和或及]?(?:分层|加权|权重|调整|校正|重叠|重复))*"
)
_DENOMINATOR = re.compile(r"以([^,。;]{1,22})为分母|按([^,。;]{1,22})作分母")
_BOUNDARY = re.compile(r"(?:^|[,、;:(]|结果(?:显示|为)?|显示|其中|而|合并后?|合计|汇总后?|中心后?|可见)$")
_PREFIX = re.compile(r"(?:中|的)?(?:合计|总计)?")
_DEN_FIRST = re.compile(
    r"(?:(?:共有?|有)?(\d{1,8})(?:名|例|人)(?:可评价|可评估)(?:受试者|患者|病例)?|"
    r"(?:可评价|可评估)(?:受试者|患者)?(?:人数|例数)?(?:为|共|有|共计)?(\d{1,8})(?:名|例|人))"
    r"(?:中|内)?[,]?(?:其中)?"
)
_RESP_FIRST = re.compile(
    r"(?:共有?|共计|有|计|为|:)?(\d{1,8})(?:/(\d{1,8}))?(?:例|人|名)(?:受试者|患者|病例)?"
    r"(?:获得|达到|出现|实现|发生|有|为)?应答(?:者)?"
)
_COUNT_FIRST = re.compile(
    r"应答(?:者)?(?:人数|例数|数)?(?:合计|总计|共有?|共计|为|有|:|=)?(\d{1,8})(?:/(\d{1,8}))?(?:例|人|名)?"
)
_RATE = r"(\d{1,3}(?:\.\d{1,6})?)%"
_RATE_SUFFIX = re.compile(
    rf"(?:\((?:(?:粗?应答率|占比|比例|占|粗率)(?:为|:|=)?)?{_RATE}\)|"
    rf",?(?:粗?应答率|占比|比例|占|粗率)(?:为|:|=)?{_RATE})"
)
_RATE_FIRST = re.compile(rf"(?:粗?应答率|应答比例)(?:为|是|:|=)?{_RATE}(?:\((\d{{1,8}})/(\d{{1,8}})\))?")
_END = re.compile(r"(?:$|[,;。！？、]|[和而与]|详见|见表|\(见表)")


def _number(text):
    if text.isdigit():
        return int(text)
    text = text.replace("两", "二")
    if len(text) == 1 and text in _CN:
        return _CN.index(text)
    if re.fullmatch(r"[一二三四五六七八九]?十[一二三四五六七八九]?", text):
        a, b = text.split("十")
        return 10 * (_CN.index(a) if a else 1) + (_CN.index(b) if b else 0)


def _excluded(text):
    if _affirmed(_SKIP, _NEGATED.sub("", text)):
        return True
    return any(not re.search(r"可评价|可评估", m[1] or m[2]) for m in _DENOMINATOR.finditer(text))


def _periods(text):
    result = set()
    for m in _WHEN.finditer(text):
        if m[1] or m[4]:
            unit = m[2] or m[3]
            unit = {"日": "天", "day": "天", "d": "天", "week": "周", "w": "周",
                    "visit": "访视", "v": "访视", "次访视": "访视"}.get(unit, unit)
            result.add((unit, _number(m[1] or m[4])))
        else:
            result.add(m[0])
    return result


def _site(value):
    value = re.sub(r"^(?:研究中心|中心|centre|center|site|第)|(?:号?中心|号)$", "", value)
    value = re.sub(r"[-_.]", "", value)
    if (not re.fullmatch(r"[a-z0-9\u3400-\u9fff]{1,30}", value) or _MISSING.fullmatch(value)
            or re.search(r"备注|汇总|其他|其余|小计|总计|合计|合并|共计|全部|未知|不详|未填|^注", value)):
        return ""
    if len(value) <= 4 and (n := _number(value)) is not None:
        return str(n)
    return re.sub(r"\d+", lambda m: m[0].lstrip("0") or "0", value)


@dataclass(frozen=True)
class _Totals:
    arm: str
    cols: tuple[int, int, int]
    responses: tuple[int, ...]
    evaluable: tuple[int, ...]


def _totals(table):
    """按表头定位列。相同的数字仍保留各自的列号和证据。"""
    headers = [_UNIT.sub("", _norm(h)) for h in table.header]
    sites = [i for i, h in enumerate(headers) if _SITE.fullmatch(h)]
    if (len(sites) != 1 or table.merged_cells or len(table.rows) < 2
            or any(len(row) != len(headers) for row in table.rows)):
        return
    arms = defaultdict(lambda: ([], []))
    for c, h in enumerate(headers):
        m = _METRIC.fullmatch(h)
        if m and not _BAD_ARM.search(m[1]):
            arms[m[1]][m[2] != "应答"].append(c)
    site = sites[0]
    names = set()
    total = False
    for r, row in enumerate(table.rows, 1):
        raw = _UNIT.sub("", _norm(row[site]))
        if _TOTAL.fullmatch(raw) and r == len(table.rows):
            total = True
            continue
        name = _site(raw)
        if not name or name in names or _TOTAL.fullmatch(raw) or any(_excluded(_norm(s)) for s in row):
            return
        names.add(name)
    if len(names) < 2:
        return
    counts = Counter(table.cell_ids.values())
    for arm, (num, den) in arms.items():
        if len(num) != 1 or len(den) != 1:
            continue
        cols = (site, num[0], den[0])
        if any(not (loc := table.cell_ids.get((r, c))) or counts[loc] != 1
               for r in range(len(table.rows) + 1) for c in cols):
            continue
        xs, ns = [], []
        for row in table.rows:
            x, n = (_COUNT.fullmatch(_norm(row[c])) for c in cols[1:])
            if not x or not n or int(x[1]) > int(n[1]):
                break
            xs.append(int(x[1]))
            ns.append(int(n[1]))
        else:
            if total:
                x_total, n_total = xs.pop(), ns.pop()
                if x_total != sum(xs) or n_total != sum(ns):
                    continue
            if sum(ns):
                yield _Totals(arm, cols, tuple(xs), tuple(ns))


def _nearby(doc, tables):
    """只在同页同节的邻接段落配对。夹在两张表之间时须能凭表号唯一归属。"""
    units = doc.units
    positions = {u.unit_id: i for i, u in enumerate(units) if u.unit_id}
    captions, pages = defaultdict(list), defaultdict(list)
    for i, u in enumerate(units):
        pages[u.page].append(i)
        if u.kind == KIND_TABLE_CAPTION:
            captions[u.page, _norm(u.text)].append(i)
    page_counts = Counter(t.page for t in tables)
    linked = defaultdict(list)
    for table in tables:
        if not table.cell_ids or not any(_SITE.fullmatch(_norm(h)) for h in table.header):
            continue
        title = _norm(table.caption)
        label = _LABEL.search(title) if table.printed_label != "" else None
        at = positions.get(table.unit_id)
        alternatives = captions.get((table.page, title), ())
        if at is None and len(alternatives) == 1:
            at = alternatives[0]
        span = [positions[loc] for loc in table.cell_ids.values() if loc in positions]
        if at is not None:
            span.append(at)
        local = []
        if span:
            first, last = min(span), max(span)
            if any(u.unread for u in units[first:last+1]):
                continue
            section = units[at if at is not None else first].section
            for edge, step in ((first, -1), (last, 1)):
                for distance in range(1, 4):
                    i = edge + step * distance
                    if not 0 <= i < len(units):
                        break
                    u = units[i]
                    if (u.unread or u.page != table.page or u.kind not in (KIND_PARAGRAPH, KIND_FOOTNOTE)
                            or section and u.section and u.section != section):
                        break
                    if step < 0 and u.kind == KIND_FOOTNOTE:
                        break
                    local.append(i)
        elif page_counts[table.page] == 1:
            indices = pages[table.page]
            if len(indices) > 4 or any(units[i].unread or units[i].kind in
                                       (KIND_TABLE_CAPTION, KIND_TABLE_ROW, KIND_HEADING) for i in indices):
                continue
            local = indices
        context = [title, _norm(table.scope_title), *map(_norm, table.header)]
        claims = []
        for i in local:
            u = units[i]
            text = _norm(u.text)
            refs = set(_LABEL.findall(text))
            if refs and (not label or refs != {label[1]}):
                continue
            if u.kind == KIND_PARAGRAPH and _POOL.search(text) and "应答" in text:
                claims.append(i)
            else:
                context.append(text)
        for i in claims:
            linked[i].append((table, context))
    for i, links in sorted(linked.items()):
        if len(links) == 1 and not any(map(_excluded, links[0][1])):
            yield links[0][0], units[i]


def _compact(text):
    """识别标准化文本时保存逐字偏移，摘录仍用原文中的连续区间。"""
    chars, indices = [], []
    for index, ch in enumerate(text):
        for c in normalize("NFKC", ch).casefold():
            if not c.isspace():
                chars.append(c)
                indices.append(index)
    return "".join(chars), indices


def _specific_site(table, totals, text):
    """合并声明后若转向单一中心，本句的组别人数可能仅指该中心。"""
    if _ONE_SITE.search(text):
        return True
    for row in table.rows[:len(totals.responses)]:
        name = _site(_norm(row[totals.cols[0]]))
        if name + "中心" in text or "中心" + name in text:
            return True
    return False


@dataclass(frozen=True)
class _Claim:
    start: int
    end: int
    responses: int | None
    denominator: int | None
    explicit: bool
    rate: Decimal | None


def _claim(text, arm, start):
    """解析一个组的连续短语。未明确可评价口径时须另核对分数的分母。"""
    for m in re.finditer(re.escape(arm) + r"组?", text):
        if m.start() < start or not _BOUNDARY.search(text[:m.start()]):
            continue
        pos = _PREFIX.match(text, m.end()).end()
        base = _DEN_FIRST.match(text, pos)
        if base:
            pos = base.end()
        count = _RESP_FIRST.match(text, pos) or _COUNT_FIRST.match(text, pos)
        if count:
            x, n = count.groups()
            suffix = _RATE_SUFFIX.match(text, count.end())
            rate = (suffix[1] or suffix[2]) if suffix else None
            end = suffix.end() if suffix else count.end()
        elif percent := _RATE_FIRST.match(text, pos):
            rate, x, n = percent.groups()
            end = percent.end()
        else:
            continue
        if not _END.match(text, end) or base and n and int(n) != int(base[1] or base[2]):
            continue
        if base:
            n = base[1] or base[2]
        if (n and (int(n) == 0 or x and int(x) > int(n))) or rate and Decimal(rate) > 100:
            continue
        yield _Claim(m.start(), end, int(x) if x else None, int(n) if n else None,
                     bool(base), Decimal(rate) if rate else None)


def _compare(result, table, unit, totals, claim, indices):
    x, n = sum(totals.responses), sum(totals.evaluable)
    if claim.denominator not in (None, n) and not claim.explicit:
        return
    rate = claim.rate
    last = Decimal(1).scaleb(rate.as_tuple().exponent) if rate is not None else Decimal("0.1")
    # 用整数人数交叉相乘，恰在半个末位上时接受两种舍入方向。
    difference = []
    if claim.responses not in (None, x):
        difference.append(f"应答人数为 {claim.responses} 人")
    if claim.denominator not in (None, n):
        difference.append(f"可评价人数为 {claim.denominator} 人")
    if rate is not None and 2 * abs(rate*n - 100*x) > last*n:
        difference.append(f"应答率为 {rate}%")
    if not difference:
        return
    start, end = indices[claim.start], indices[claim.end-1] + 1
    source = unit.to_source(unit.text[start:end], note="正文所列该组的中心合并结果")
    source.update(offset=start, locationId=unit.unit_id)
    related = [_Cell(table, r, c).source(note if r else note + "表头")
               for r in range(len(totals.responses)+1)
               for c, note in zip(totals.cols, ("研究中心", "应答人数", "可评价人数"))]
    actual = (Decimal(x*100)/n).quantize(last, rounding=ROUND_HALF_UP)
    op = "=" if actual*n == 100*x else "≈"
    arm = unit.text[start:indices[claim.start + len(totals.arm) - 1]+1]
    reason = (f"按表中 {len(totals.responses)} 个中心的{arm}组逐项相加，"
              f"应答人数 {' + '.join(map(str, totals.responses))} = {x} 人，"
              f"可评价人数 {' + '.join(map(str, totals.evaluable))} = {n} 人，"
              f"粗应答率 {x} ÷ {n} × 100% {op} {actual}%。"
              f"正文所列{'、'.join(difference)}，与表中合计不一致。请核对该组的合并结果。")
    result.findings.append(make_finding(
        direction="AI29", local_id=f"AI29-{len(result.findings)+1:04d}", rule_id="AI29-CENTER-RESPONSE",
        severity=SEVERITY_ERROR, min_tier="relaxed", category="前后矛盾",
        source=source, related=related, reason=reason,
    ))


def check_center_audit(doc: DocumentText, tables: list[ParsedTable]) -> CheckResult:
    result = CheckResult("AI29")
    unique = list({id(t): t for t in tables}.values())
    if not any(any("应答" in h for h in t.header) for t in unique):
        return result
    for table, unit in _nearby(doc, unique):
        text, indices = _compact(unit.text)
        pools = list(_POOL.finditer(text))
        if (len(pools) != 1 or not unit.unit_id or _excluded(text)
                or _excluded(_norm(unit.section or ""))):
            continue
        # 阈值定义和下一句的基线讨论不限定合并结果。时间和近似词只取合并声明所在句。
        pos = pools[0].start()
        begin = max(text.rfind(c, 0, pos) for c in "。？！?!") + 1
        end = re.search(r"[。！？?!]", text[pos:])
        text, indices = text[begin:pos + end.start() if end else None], indices[begin:]
        if _APPROX.search(text):
            continue
        title = _norm(table.caption) + " " + _norm(table.scope_title)
        body = _norm(unit.section or "") + " " + text
        when = _periods(title)
        if (when != _periods(body) or len(when) > 1
                or len(set(_RELATIVE_TIME.findall(title + " " + body))) > 1
                or set(_SCOPE.findall(title)) != set(_SCOPE.findall(body))):
            continue
        pool = pools[0]
        number = re.match(_N, pool[1] or pool[2] or "")
        after_pool = pool.end() - begin
        for totals in _totals(table):
            if (number and _number(number[0]) != len(totals.responses)
                    or _specific_site(table, totals, text[after_pool:])):
                continue
            claims = list(_claim(text, totals.arm, after_pool))
            if len(claims) == 1:
                _compare(result, table, unit, totals, claims[0], indices)
    return result
