"""Table checks with explicit labels, definitions and links to actual cells."""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP, InvalidOperation
import re

from .findings import make_finding, make_source
from .units import KIND_PARAGRAPH


def _cell(table, row, col, note):
    return make_source(page=table.page, unit_id=table.cell_ids[row,col], excerpt=table.rows[row-1][col],
                       locator="table_cell", note=note)


def _column(headers, pattern):
    hits = [i for i,text in enumerate(headers) if re.fullmatch(pattern, text, re.I)]
    return hits[0] if len(hits)==1 else None


def _quantity(raw):
    number=re.fullmatch(r"\s*(-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*(?:人|例|名)?\s*",raw)
    if number and len(number[1]) < 22:
        return Decimal(number[1].replace(",",""))
    return None


def _rates(t, headers):
    denominator = _column(headers,r"(?:分母|分析集人数|总人数|受试者总数|总例数|样本量)(?:[（(](?:人|例|名)[）)])?")
    numerator = _column(headers,r"(?:发生人数|发生例数|发生事件人数|发生事件的受试者人数|发生受试者数|发生事件受试者数|事件人数)(?:[（(](?:人|例|名)[）)])?")
    rate = _column(headers,r"(?:发生率|发生比例|发生百分比|事件发生率)(?:[（(]?[%％][）)]?)?")
    if None in (denominator,numerator,rate):
        return
    for n,row in enumerate(t.rows,1):
        if any(c>=len(row) or (n,c) not in t.cell_ids for c in (denominator,numerator,rate)):
            continue
        base,events = _quantity(row[denominator]),_quantity(row[numerator])
        pct=re.fullmatch(r"\s*(\d{1,3}(?:\.\d{1,8})?)\s*([%％]?)\s*",row[rate])
        if (base is None or events is None or base<=0 or events<0 or int(base)!=base or int(events)!=events
                or not pct or (not pct[2] and not re.search(r"[%％]",headers[rate]))):
            continue
        seen=Decimal(pct[1])
        try:
            expected=(events*100/base).quantize(Decimal(1).scaleb(seen.as_tuple().exponent),rounding=ROUND_HALF_UP)
        except InvalidOperation:
            continue
        if expected==seen:
            continue
        yield make_finding(
            direction="AI10",local_id=f"C02-{t.page}-{t.source_table_no}-{n}",
            rule_id="AI10-C02-EVENT-RATE",severity="Error",category="计算错误",min_tier="relaxed",
            source=_cell(t,n,rate,"表内所列发生率"),
            related=[_cell(t,n,numerator,"发生人数"),_cell(t,n,denominator,"分母人数")],
            reason=(f"《{t.caption}》的“{row[0]}”行按同一行发生人数和分母复算，"
                    f"{events} ÷ {base} × 100% = {expected}%，表内列为 {pct[1]}%。"),
        )


def _trends(doc,table,headers):
    if not headers or not re.fullmatch(r"队列|组别|组|分组|亚组|人群",headers[0]):
        return
    before=_column(headers,r"给药前|基线|治疗前|用药前")
    after=_column(headers,r"给药后|末次(?:访视)?|治疗后|用药后")
    if before is None or after is None:
        return
    metrics=re.findall(r"(?<![A-Za-z])(?:Cmax|Cmin|AUC(?:0[-–](?:t|inf|\d+))?|Tmax)(?![A-Za-z0-9])",table.caption,re.I)
    if len(metrics)!=1:
        return
    metric=metrics[0]
    qualifiers = re.compile(
        r"(?:高|中|低)剂量组|(?:单次|多次|重复|连续|稳态)给药|空腹|餐后|成人|儿童|"
        r"安慰剂组|对照组|试验组|血清|血浆|全血|首剂|末剂|(?:\d+(?:\.\d+)?)\s*(?:mg|μg|ug)(?:/kg)?",
        re.I,
    )
    for u in doc.units:
        if u.unread or u.kind!=KIND_PARAGRAPH or re.search(r"参考文献|references",u.section or "",re.I):
            continue
        for clause in re.split(r"(?<=[；。])",u.text):
            if set(qualifiers.findall(clause)) != set(qualifiers.findall(table.caption)):
                continue
            exceptions = re.findall(r"除(?:了)?\s*([^，。；]{1,28}?)(?:以)?外",clause)
            if not re.search(r"(?<![A-Za-z])"+re.escape(metric)+r"(?![A-Za-z0-9])",clause,re.I):
                continue
            if not re.search(r"队列|各组|所有组|亚组|分组",clause) or re.search(
                    r"均值|汇总|合并|总体|部分|有的|个别|例外|除外|并非|未见|没有|未升高|未降低|未下降|保持稳定",clause):
                continue
            direction=re.search(r"升高|增加|上升|下降|减少|降低",clause)
            if not direction or re.search(r"(?:甲|乙|丙|丁|[A-Z]|\d+)组|队列\s*[甲乙丙丁A-Z]\b",clause):
                continue
            if not re.search(r"所有|各队列|各组|各亚组|全部|均|皆|一律",clause):
                continue
            upward=direction[0] in ("升高","增加","上升")
            cases=[]
            refs=[]
            for n,row in enumerate(table.rows,1):
                if any(c>=len(row) or (n,c) not in table.cell_ids for c in (before,after)):
                    continue
                if not row[0] or re.search(r"汇总|合计|总计|全部|总体|合并",row[0]):
                    continue
                if any(row[0].replace("队列","").strip() in excluded for excluded in exceptions):
                    continue
                a,b=_quantity(row[before]),_quantity(row[after])
                if a is None or b is None or a==b or (b>a)==upward:
                    continue
                cases.append(f"队列 {row[0]} 从 {row[before]} 变为 {row[after]}")
                refs.extend([_cell(table,n,before,headers[before]),_cell(table,n,after,headers[after])])
            if cases:
                yield make_finding(
                    direction="AI10",local_id=f"C04-{table.page}-{table.source_table_no}-{u.unit_id}",
                    rule_id="AI10-C04-COHORT-TREND",severity="Error",category="结论与明细",min_tier="relaxed",
                    source=u.to_source(excerpt=clause.strip()),related=refs,
                    reason=(f"正文称各队列的 {metric} 均{direction[0]}。核对《{table.caption}》中"
                            f"{headers[before]}与{headers[after]}两列，{'，'.join(cases)}，与全称结论相反。"),
                )


def clinical_table_findings(doc, tables):
    findings=[]
    for t in tables:
        headers=[re.sub(r"\s+", "",h) for h in t.header]
        findings.extend(_rates(t,headers))
        findings.extend(_trends(doc,t,headers))
    return findings
