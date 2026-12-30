"""Bind a requested calculation to exact, already returned quotations in one chat turn."""
from __future__ import annotations

from .ai import semantic
from .ai.verified_math import OPERATIONS, InvalidCalculation, evaluate, locate_value, number


def _cell_at(row, index, raw):
    """Locate the physical cell inside a rendered row. Never use a header as data."""
    # The material reader emits raw cells, or key=value columns. The labels
    # were derived from a separate row and cannot supply operands themselves.
    from .material_read import rendered_cell_ranges
    spans = rendered_cell_ranges(row.text, row.cells, dict(row.headers))
    for address, (start,end) in spans.items():
        if start <= index and index+len(raw) <= end:
            return address
    raise InvalidCalculation("请先按表格实际格址读取数值，再请求复算。")


def _citation(evidence, cid):
    if type(cid) is not int or cid not in evidence.sources or cid not in evidence.catalogue:
        raise InvalidCalculation("请先查阅带有原始数值的本轮引文。")
    source = evidence.sources[cid]
    _, row = evidence.catalogue[cid]
    if (source["digest"] != row.digest() or
            not row.text.startswith(source["excerpt"], source["offset"])):
        raise InvalidCalculation("请重新读取本轮原始位置。")
    return source, row


def _operand(evidence, ref):
    if not isinstance(ref, dict) or set(ref) - {"citationId","quote","value","offset","occurrence","valueOffset"}:
        raise InvalidCalculation("请按本轮引文编号、逐字引文、数值给出输入。")
    cid = ref.get("citationId")
    source, row = _citation(evidence, cid)
    quote = ref.get("quote", source["excerpt"])
    if not isinstance(quote,str) or not quote.strip() or len(quote) > 1200:
        raise InvalidCalculation("请给出不超过 1,200 字的精确短引文。")
    try:
        semantic.safe_text(quote)
        start = source["offset"] + semantic._quote_start(source["excerpt"], quote, ref)
    except semantic.EvidenceError:
        raise InvalidCalculation("引文不唯一或位置不符，请按已显示的原文缩小范围。") from None
    value = ref.get("value",quote.strip())
    if "valueOffset" in ref and type(ref["valueOffset"]) is not int:
        raise InvalidCalculation("请提供有效的数值起点。")
    offset = locate_value(row.text,start,quote,value,ref.get("valueOffset"))
    position = _cell_at(row,start+offset,value) if row.cells else row.position
    return {"citationId":cid,"file":row.file,"position":position,"quote":quote,"value":value,
            "valueOffset":offset,"offset":start-source["offset"]}


def _legacy_operand(evidence, literal):
    """Compatibility with numbers[]. Search citation excerpts only, never a raw file."""
    raw = str(literal)
    number(raw)
    found = {}
    for cid in evidence.sources:
        source,row = _citation(evidence,cid)
        text = source["excerpt"]
        index = text.find(raw)
        while index >= 0:
            absolute = source["offset"] + index
            try:
                locate_value(row.text, absolute, raw, raw)
            except InvalidCalculation:
                pass
            else:
                key = (row.file, row.position, absolute)
                found[key] = {"citationId":cid,"quote":raw,"value":raw,"offset":index}
                if len(found)>1:
                    raise InvalidCalculation("收到多处相同数字，请指定本轮引文编号和对应位置。")
            index = text.find(raw,index+1)
    if not found:
        raise InvalidCalculation("原始数字尚无已核实的引文，请先查阅本轮原文。")
    return _operand(evidence, next(iter(found.values())))


def calculate(evidence, command):
    legacy = "numbers" in command
    field = "numbers" if legacy else "operands"
    op = command.get("operation")
    values = command.get(field)
    if (not isinstance(op, str) or op not in OPERATIONS or
            set(command) - {"op","operation",field,"digits"} or
            not isinstance(values,list) or not 1 <= len(values) <= 32):
        raise InvalidCalculation("请提供支持的运算及 1 至 32 个有引文的数值。")
    if "digits" in command and type(command["digits"]) is not int:
        raise InvalidCalculation("请指定有效的小数位数。")
    resolver = _legacy_operand if legacy else _operand
    operands = [resolver(evidence,v) for v in values]
    result = evaluate(op,operands,command.get("digits"))
    result["result"]=result["value"]+result["unit"]
    citations = " ".join(dict.fromkeys(f"[{x['citationId']}]" for x in operands))
    note = f"已计算{OPERATIONS[op]} · {result['formula']} = {result['result']} · {citations}"
    if "digits" in result:
        note += " · " + result["rounding"]
    return result, note
