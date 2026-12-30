"""Read-only tools for the full review. Every operand must come from this request."""
from __future__ import annotations

from decimal import DecimalException
import re

from . import semantic
from .review_lookup import MAX_READS, limit_lookup, lookup as _lookup
from .verified_math import OPERATIONS, InvalidCalculation, evaluate, number_literals, source_literal

_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,31}")
MAX_TOOL_REQUESTS = 12
MAX_ROUNDS = 3
_REFERENCE_ERRORS = {
    "invalid":"原文编号缺失或未在本批提供，请先调阅对应原文。",
    "quote":"原始数值的引文未与该处原文逐字吻合，请保留原文中的千分位和符号。",
    "column":"表格列未唯一定位或该格在本批范围外，请核对原文和实际列号。",
    "location":"引文起点与原文不符或引文重复，请核对起点及出现次序。",
    "coordinate":"页码或行号与本批原文不符，请按已提供的位置查证。",
    "number":"原始数值的数字边界不完整，请保留原文的正负号、千分位、小数和百分号。",
    "safety":"引文未通过安全核验，请只引用本批原文中的必要数字。",
}


def instructions():
    """The full-review tool protocol. Positions and identifiers are assigned locally."""
    return """
需要更多证据时在根层 lookups 数组中逐项请求。例 {"targetId":"目标编号","query":"分析集"}、{"targetId":"目标编号","near":"U3","radius":2}、{"targetId":"目标编号","file":1,"position":"统计!B2"}。可用 ids 数组按原编号读取。file 为 0 主稿或附件序号，省略时检索全部获准材料。可按 page 页、section 章、sheet 工作表限定，按 nextOffset 传 offset 续查。lookupResults 给出命中编号及缺口，matches 可查每个命中在片段内的起点和长度，对应文字见 units 和 context。遇到跨片命中时按 matches 中 segments 的次序逐片引用，核实所有片段齐全后再判断。
发现可能的计算差异、准备据此提出意见时，只要所需原始数字齐全、下述操作适用，请先请求复算，就算是简单四则运算也如此。仅对照两个已给出的数字、原文没有计算疑点时无需复算。工具请求和 receipts、findings 并列写在根层，后两者本批为空也请给 []。
复算用 calculations 数组。优先从 units[].numberInputs 或 context[].numberInputs 原样复制所选数字的整个对象到 operands，保留千分位、offset 和表格对应的 column。例 {"targetId":"目标编号","id":"k1","operation":"percent","digits":1,"operands":[{"id":"U1","quote":"7","value":"7","offset":3},{"id":"M1R2","column":2,"quote":"8","value":"8","offset":0}]}。自行填写时按顺序给来源、逐字引文和完整数值，表格加实际列号。同一引文重复时用 occurrence 选第几次或 offset 指定起点（普通文本相对片段，表格相对 column 所指单元格，偏移从 0 起）。同一数值在引文中重复时用 valueOffset 指定它在引文内的起点。digits 可选 0 至 12 位小数。sum 求和、subtract 从首项依次减去后面各项、difference 两项求差、multiply 乘积、divide 或 ratio 相除、percent 分子除以分母乘百、percent_change 按基线和末次求相对变化率、mean 平均、weighted_mean 值和非负权重交替给出、geometric_mean 几何均值、median 中位数、sd 样本标准差、cv 样本标准差除以均值乘百。
请求工具的目标留待下一轮回答，其余照常给出回执，保留 findings 数组。复算前核对口径和单位。对已经取得成功 calculationResults 的该项直接作出判断，勿重复请求，意见用 calculationIds 数组（如 ["k1"]）引用已返回的计算，说明数据来源、算法和结果。证据不足或工具失败时说明缺口。
"""


def calculation_index(results):
    """Calculation IDs are scoped to a target. Never choose between conflicting replies."""
    index, conflicts = {}, set()
    for answer in results:
        if answer.get("status") != "completed":
            continue
        key = answer["targetId"], answer["id"]
        if key in index and index[key] != answer:
            conflicts.add(key)
        else:
            index[key] = answer
    for key in conflicts:
        index.pop(key)
    return index


def _position(plan, ref, column):
    """Project the precomputed index, never a provider-supplied label or path."""
    key=ref.partition("P")[0]
    src=plan.sources[key]
    marker=plan.marker(ref)
    if column is not None:
        if "!" in src.marker and (src.addresses or {}).get(column):
            marker=src.marker.rpartition("!")[0]+"!"+src.addresses[column]
        else:
            marker=src.marker+f" 第 {column} 列"
    if key.startswith("M"):
        return f"佐证 {int(key[1:].partition('R')[0])} · {marker}"
    return marker


def _operand(ref, evidence, plan):
    if (not isinstance(ref,dict) or set(ref)-{"id","quote","value","valueOffset","offset",
                                             "occurrence","column","page","pageNo","line","lineNo"}
            or "valueOffset" in ref and type(ref["valueOffset"]) is not int):
        raise InvalidCalculation("输入字段或数值起点无效，请直接选用本批提供的原始数值。")
    key,quote=ref.get("id"),ref.get("quote")
    if not isinstance(key,str) or key not in evidence:
        raise InvalidCalculation(_REFERENCE_ERRORS["invalid"])
    if type(quote) is int and abs(quote)<10**48:
        quote=str(quote)
        ref={**ref,"quote":quote}
    if not isinstance(quote,str) or not quote.strip():
        raise InvalidCalculation("缺少对应原始数值的逐字引文。")
    if len(quote)>1200:
        raise InvalidCalculation("引文过长，请缩小到包含完整数字的原文片段。")
    try:
        anchor=semantic._evidence(ref,evidence)
    except semantic.EvidenceError as exc:
        raise InvalidCalculation(_REFERENCE_ERRORS.get(exc.code,"原始数值引文无法核验，请核对原文和位置。")) from None
    unit,_=evidence[key]
    column=None
    if unit.cells:
        uid=anchor["unitId"]
        column=unit.cell_positions[uid][1]+1
        text=next(v for k,v in unit.cells if k==uid)
    else:
        text=unit.text
    start=anchor.get("offset")
    if start is None:
        # Older text and table anchors may lack offsets. Use only an exact
        # unique occurrence. Never let another occurrence justify this one.
        start=text.find(quote)
        if start<0 or text.find(quote,start+1)>=0:
            raise InvalidCalculation("原始数值的引文有多处吻合，请补充上下文、列号或准确偏移。")
    raw,value_at=source_literal(text,start,quote,ref.get("value",quote.strip()),ref.get("valueOffset"))
    selected={"id":key,"quote":quote,"value":raw}
    if column is not None:
        selected["column"]=column
    for name in ("offset","occurrence","valueOffset"):
        if name in ref:
            selected[name]=ref[name]
    if plan is not None:
        # Some compact contexts supply only a short quotation. Rebase it to
        # the original fragment for durable replay, not to another identical
        # word in the full passage. Cell offsets are always cell-relative.
        offset = start if column is not None else start - plan.offsets[key]
        selected.pop("occurrence", None)
        selected.update(position=_position(plan,key,column),valueOffset=value_at,offset=offset)
    return selected


def _number_ranges(key, unit, text):
    """Project a full or compact packet onto its own paragraph or physical cells."""
    start,end=unit.fragment_ranges.get(key,(0,len(unit.text)))
    if not 0<=start<end<=len(unit.text):
        return
    parent=unit.text[start:end]
    if text!=parent:
        # A compact context without a unique parent span is not an address.
        start+=semantic._quote_start(parent,text,{})
        end=start+len(text)
    if not unit.cells:
        yield text,0,len(text),None
        return
    for uid,value in unit.cells:
        if uid not in unit.cell_positions:
            continue
        col=unit.cell_positions[uid][1]+1
        bounds=unit.cell_ranges.get(uid)
        if bounds:
            left,right=bounds
            if (left<end and start<right and 0<=left<right and right-left==len(value)
                    and unit.text.startswith(value,left)):
                yield value,max(0,start-left),min(end,right)-left,col
        elif text==unit.text and value in text:
            # Older, whole rows may lack spans but still have physical cells.
            yield value,0,len(value),col


def operand_hints(key, fragment, *, limit=10):
    """Copyable complete literals only. Every hint passes the same verifier as a request."""
    if type(limit) is not int or limit<=0 or not isinstance(key,str) or not _ID.fullmatch(key):
        return []
    evidence={key:fragment}
    hints=[]
    try:
        unit,text=fragment
        if not isinstance(text,str) or not text:
            return []
        for original,start,end,col in _number_ranges(key,unit,text):
            for offset,value in number_literals(original,start,end):
                candidate={"id":key,"quote":value,"value":value,"offset":offset}
                if col is not None:
                    candidate["column"]=col
                try:
                    _operand(candidate,evidence,None)
                except InvalidCalculation:
                    continue
                hints.append(candidate)
                if len(hints)>=limit:
                    return hints
    except (ValueError,TypeError,KeyError,AttributeError,DecimalException,StopIteration):
        return []
    return hints


def calculate(request, evidence, plan=None):
    """Perform bounded operations only over original values verified in this exact packet."""
    key,op=request.get("id"),request.get("operation")
    if not isinstance(key,str) or not _ID.fullmatch(key) or not isinstance(op,str) or op not in OPERATIONS:
        return {"status":"unavailable","reason":"无法识别计算编号或运算。"}
    base={"id":key,"operation":op,"status":"unavailable"}
    args=request.get("operands")
    if set(request)-{"id","operation","operands","digits","targetId"}:
        return {**base,"reason":"请只提供已支持的计算字段。"}
    if not isinstance(args,list) or not 1<=len(args)<=32:
        return {**base,"reason":"缺少可核实的原始输入或输入项过多。"}
    if "digits" in request and type(request["digits"]) is not int:
        return {**base,"reason":"小数位数须为 0 至 12 的整数。"}
    inputs=[]
    for index,ref in enumerate(args,1):
        try:
            inputs.append(_operand(ref,evidence,plan))
        except InvalidCalculation as exc:
            return {**base,"reason":f"第 {index} 个操作数未核实，{exc}"}
        except (ValueError,TypeError,KeyError,DecimalException,StopIteration):
            return {**base,"reason":f"第 {index} 个操作数的原始数值或位置无法核验，请补充逐字引文和列号。"}
    try:
        return {**base,**evaluate(op,inputs,request.get("digits"))}
    except InvalidCalculation as exc:
        return {**base,"reason":str(exc)}
    except (ValueError,TypeError,KeyError,DecimalException,StopIteration):
        return {**base,"reason":"原始数值或位置未通过核验，请补充对应的逐字引文和列号。"}


def resolve(data, targets, evidence, plan):
    """Partition tool responses by target. Only that target needs a follow-up request."""
    by_target = {}
    known = {t.key: t for t in targets}
    for field in ("lookups", "calculations"):
        rows = data.get(field, [])
        if not isinstance(rows, list) or len(rows) > MAX_TOOL_REQUESTS:
            raise ValueError("tool")
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("tool")
            key = row.get("targetId")
            if key is None:
                if len(known) == 1:
                    key = next(iter(known))
                elif field == "calculations" and isinstance(row.get("operands"), list):
                    keys = [r.get("id") for r in row["operands"] if isinstance(r, dict)]
                    key = next((k for k in keys if isinstance(k, str) and k in known), None)
            if not isinstance(key, str) or key not in known:
                raise ValueError("target")
            result = _lookup(row, plan) if field == "lookups" else calculate(row, evidence, plan)
            by_target.setdefault(key, {}).setdefault(field, []).append({**result, "targetId": key})
    return by_target


def usage(reply):
    """Only expose actual nonnegative usage counters from the provider."""
    numbers = reply.get("usage")
    if not isinstance(numbers, dict):
        return {}
    return {k: numbers[k] for k in ("prompt_tokens", "completion_tokens", "total_tokens")
            if type(numbers.get(k)) is int and numbers[k] >= 0}


def total_usage(rows):
    observed = {}
    for row in rows:
        for k, n in usage(row).items():
            observed[k] = observed.get(k, 0) + n
    return observed
