"""Inspect visible draft remnants and local language discontinuities in this report only."""
from __future__ import annotations

import re

from .findings import CheckResult, make_finding, make_source
from .units import KIND_HEADER, KIND_FOOTER, KIND_TABLE_ROW

# Match actual displayed field errors. Ordinary prose discussing an error is not a broken field.
_BROKEN = re.compile(
    r"(?:错误\s*[!！]\s*(?:未找到引用源|找不到引用源|未定义书签|书签未定义|未找到参考源|找不到参照源)"
    r"|Error\s*!\s*(?:Reference\s+source\s+not\s+found|Bookmark\s+not\s+defined))(?=[。.\s，,；;）)]|$)",
    re.I,
)
_FIELDS = re.compile(
    r"\[\s*(?:待(?:填写|补充|完善|确认|录入|核对|补)|请(?:填写|插入|补充|填入)|TODO\b|待定|TBD\b)[^\]\n]{0,64}\]"
    r"|【\s*(?:待(?:填写|补充|完善|确认|录入|核对|补)|请(?:填写|插入|补充|填入)|TODO\b|待定|TBD\b)[^】\n]{0,64}】"
    r"|\{\{\s*(?:[A-Za-z_][\w.]{1,56}|[\u3400-\u9fff]{2,32})\s*\}\}"
    r"|(?:样本量|入组人数|试验编号|方案编号|研究编号|研究中心|主要终点|研究结论|数据截止日期|报告日期|版本号|审核人|申办方|申办者)"
    r"\s*[为=:：]\s*(?:待(?:填写|补充|完善|录入|补)|TODO|TBD)(?=[，。；;、\s]|$)"
    r"|(?:共(?:计)?(?:入组|纳入|随机分配)|纳入|实际入组|计划入组|完成随访|共计)\s*(?:[XxＸ]{2,6}|_{3,})\s*(?:名|人|例)"
    r"|(?:^|[（(【\s])(?:TODO|FIXME)\s*[:：][^\n。！；]{1,52}"
    r"|(?:在此处|在此)(?:插入|键入|输入)(?:图表|文字|内容|图片|正文)"
    r"|Click or tap here to enter text\.?", re.I,
)
_EMPTY_VALUE = re.compile(
    r"(?:共计|共|实际)?(?:入组|纳入|随机分配|完成随访)\s*(?:了\s*)?(?:名受试者|例受试者|例患者|例病人)"
    r"|(?:Cmax|Cmin|Tmax|AUC|清除率|半衰期|给药剂量|维持剂量|基线体重|峰浓度|最低浓度|血药浓度)"
    r"\s*(?:为|[:：=])\s*(?:mg/kg|ng/mL|μg/mL|µg/mL|mg/mL|mg/L|L/h|kg|mg|小时)(?=[，。；;、\s）)]|$)",
    re.I,
)
_REPEATED = re.compile(
    r"(纳入|排除|采集|采样|服用|给药|接受|发生|显著|明显|增加|降低|比较|报告|分析|进行|观察到|提示|"
    r"发现|本研究|该研究|本试验|受试者|参与者|药物浓度|见表|见图|结果显示|研究结果|分别为|均为|"
    r"进一步|因此|同时|但是|然而|以及|由于|通过|可以|可能|需要|用于|基于|采用|评估|证明|表明)"
    r"[ \t]*\1"
)
# Restrict connector hints to a single, simple sentence. Do not grade writing style as an error.
_CONNECTOR = re.compile(
    r"(?:^|[。！？；\n])\s*(?P<first>虽然|尽管|即使|如果|因为|由于)"
    r"(?P<premise>[^，,。！？；;\n]{3,70})[,，]\s*"
    r"(?P<second>所以|因此|从而|但是|然而|却|反而|并且|而且)(?P<end>[^，,。！？；;\n]{2,80})(?=[。！？；;\n]|$)"
)
_ILLUSTRATION = re.compile(
    r"示例(?:文本|语句|写法|错误)?|错误(?:消息|提示|示范)|举例|操作指南|排版说明|例如[，,：:]|"
    r"常见问题|模板说明|原样保留|草稿说明|占位符|提示语|故障排查|查找替换|写作规范|"
    r"请勿(?:填写|使用)|如出现|若出现|若显示|“错误\s*[!！]|[‘「]错误\s*[!！]|"
    r"word\s*域|field code|troubleshoot|for example|example of|how to", re.I,
)
_BIB = re.compile(r"参考文献|文献目录|references?\b|bibliography",re.I)
_FORM = re.compile(r"空白(?:表|模板)|填表说明|样表|填写示例|示范文本|访视空表|病例报告表模板|词汇表|术语表|填写指南")
_SHEET_ERROR = re.compile(r"^#(?:REF!|DIV/0!|VALUE!|NAME\?|NUM!|SPILL!|CALC!)$", re.I)
_TERMINATOR = re.compile(r"[。！？!?\n]")
_LIMIT = 120

def _capsule(text, start, end):
    return text[max(0,start-34):min(len(text),end+34)].strip()

def _signals(text, *, prose=True, cell=False):
    if not text or _ILLUSTRATION.search(text) or _FORM.search(text):
        return
    if cell and _SHEET_ERROR.fullmatch(text.strip()):
        yield "FORMULA", "表格异常", "standard", 0, len(text), "表格中保留了计算或引用错误标记，请核实该格的原始数值和计算来源。"
        return
    for match in _BROKEN.finditer(text):
        yield "FIELD", "引用失效", "relaxed", *match.span(), "此处显示了书签或交叉引用的错误信息，引用对象未能正常显示。"
    for match in _FIELDS.finditer(text):
        yield "PLACEHOLDER", "草稿残留", "standard", *match.span(), "此处仍有待填字段或编辑标记，请核对正式报告中是否遗漏了相应内容。"
    if not prose:
        return
    for match in _EMPTY_VALUE.finditer(text):
        yield "VALUE", "疑似漏字", "standard", *match.span(), f"「{match[0]}」中计量单位或人数单位前未见具体数值，请核对原文。"
    for match in _REPEATED.finditer(text):
        window=text[max(match.start()-6,0):match.end()+6]
        if re.search(r"研究报告报告|报告报告期|研究分析分析|分析分析物|分析分析集|观察观察组|比较比较组|给药给药组|给药给药后",window):
            continue
        yield "WORD", "疑似重复", "standard", *match.span(), f"「{match[1]}」在同一句中紧邻重复出现，请核对是否为编辑时叠写。"
    if cell:
        return
    start=run_start=run=0
    previous=""
    for ending in _TERMINATOR.finditer(text):
        current=text[start:ending.end()].strip()
        if current==previous and 10<=len(current)<=320:
            run+=1
        else:
            if run>1:
                yield "SENTENCE", "疑似重复", "standard", run_start, start, f"同一句话在本段连续出现 {run} 次，请核对是否有重复粘贴或被覆盖的内容。"
            run_start,run,previous=start,1,current
        start=ending.end()
    if run>1:
        yield "SENTENCE", "疑似重复", "standard", run_start, start, f"同一句话在本段连续出现 {run} 次，请核对是否有重复粘贴或被覆盖的内容。"
    for match in _CONNECTOR.finditer(text):
        a,b=match["first"],match["second"]
        if a in ("虽然","尽管","即使","如果") and b in ("所以","因此","从而") or (
                a in ("因为","由于") and b in ("但是","然而","却","反而")):
            if re.search(r"尽管|虽然|因为|如果|因此|但是|从而|所以|因而|由此|然而|即使|[“”‘’「」（）]", match["premise"]+match["end"]):
                continue
            yield "CONNECTIVE", "语句衔接", "strict", match.start("first"), match.end(), (
                f"前半句用「{a}」引出条件或背景，后半句用「{b}」承接，两处关联词表达的关系可能不一致。请核实原句的推理方向。"
            )

def check_proof_audit(doc, tables=()):
    result=CheckResult("AI17")
    def visit(text, source, *, cell=False, prose=True):
        for code, category, tier, start, end, reason in _signals(text,cell=cell,prose=prose):
            if len(result.findings) >= _LIMIT:
                result.restricted_gaps.append({"reason":"文字校对线索超过 120 条，超出部分尚未逐条列出。"})
                return False
            ref=source(_capsule(text,start,end))
            ref["offset"]=start
            result.findings.append(make_finding(
                direction="AI17", local_id=f"AI17-{len(result.findings)+1:03d}",
                rule_id="AI17-"+code, severity="Error" if tier=="relaxed" else "Warning",
                category=category, min_tier=tier, source=ref, reason=reason))
        return True
    for unit in doc.units:
        if unit.unread or unit.kind in (KIND_HEADER,KIND_FOOTER,KIND_TABLE_ROW) or _FORM.search(unit.section or ""):
            continue
        if not visit(unit.text,unit.to_source,prose=not _BIB.search(unit.section or "")):
            return result
    for table in tables:
        if _FORM.search(table.caption or ""):
            continue
        for r,row in enumerate([table.header,*table.rows]):
            for c,cell in enumerate(row):
                uid=table.cell_ids.get((r,c))
                if not uid:
                    continue
                def source(quote):
                    return make_source(page=table.page,excerpt=quote,unit_id=uid,locator="table_cell")
                if not visit(cell,source,cell=True):
                    return result
    return result
