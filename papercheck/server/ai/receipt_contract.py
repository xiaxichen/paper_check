"""Evidence receipts for a full review. Parse claims separately from per-target proof."""
from collections import defaultdict

from . import semantic


# Keep audit strings closed and local. Never log unconstrained keys, quotes or upstream diagnostics.
PROBLEMS = {
    "batch": "回执批次与本次请求不符",
    "missingList": "缺少逐项回执，逐项核验情况未知",
    "unexpected": "回执含本批未要求的目标编号",
    "missing": "缺少该编号的核对回执",
    "duplicate": "同一目标的回执重复或判断冲突",
    "schema": "回执字段有误。请核对逐项判断、引文及意见字段。",
    "verdict": "该项判断缺失或取值无效",
    "evidence": "该项缺少有效的原文引证列表",
    "extraSource": "证据含此目标以外的位置，请将对照移至意见区",
    "source": "缺少目标指定的证据位置",
    "duplicateSource": "同一证据编号被重复列出",
    "empty": "证据缺少非空的逐字引文",
    "quote": "该处引文与发送的原文片段不匹配",
    "number": "该处引文截断了数字、负号、比较符或编号",
    "weak": "该处引文过短或仅有标点，无法核实具体原文",
    "conflict": "逐项判断与模型意见冲突",
    "finding": "模型给出了问题判断，缺少对应的具体意见",
    "tool": "模型已要求补充资料或复算，待取得最终判断",
    "toolLimit": "本项工具请求仍未取得最终判断",
    "target": "意见与本批目标的归属待确认",
    "image": "图文复核缺少对应页的明确回执",
    "safety": "模型意见含敏感内容或外部操作指令，未保存该意见",
    "decision": "意见变更缺少有效编号或依据",
}

PROTOCOL = """
输入 batch 是本次请求标识，targets 是需要明确判断的目标，units 是对应原文，context 是可引述的补充原文。U 为主稿，M 为本轮佐证，P 表示连续片段。只回答本批目标。
只返回一个 JSON 对象，保留原 batch。格式如下，示例只表示字段。
{"batch":"本次标识","receipts":[{"id":"目标编号","verdict":"clear","quotes":{"证据编号":"一小段连续原文"}}],"findings":[],"assessment":{"discipline":"报告领域","methods":["实际使用的审查方法"],"focus":["建议跨章核对的原文编号"],"materials":[{"file":"M1","role":"材料用途与归属","reason":"判断依据"}]}}
每个 targets.id 恰好一个回执。quotes 的键恰好是该目标 refs 中的全部编号，值逐字取自对应 text 的连续片段，短行可用整行，数字、正负号及小数完整。verdict 使用 clear（已核对，无新意见）、issue（有具体意见）或 uncertain（需人工核实）。可附 reason 说明判断依据及缺少的材料。
每条正式意见放在外层 findings 中，格式为 {"targetId":"目标编号","category":"问题类别","severity":"Error","minTier":"standard","source":{"id":"U1","quote":"连续原文"},"related":[{"id":"M1R2","column":2,"quote":"该格原文"}],"reason":"具体判断及依据","checkedScope":["实际核对范围"]}。severity 选 Error 或 Warning，minTier 独立选 relaxed、standard、strict。issue 必须有对应的意见，uncertain 可带原疑点供人工核实。无意见用 []。
targetId 必须取本批 targets.id。逐段审查时以该处为主引，跨位置只列一条，对照位置放入 related。综合审查时用综合目标的 S 编号，补证用 C 编号，原文位置另放 source、related。
为读者撰写理由和已查范围，使用原文中的对象名、指标、题名或已提供的位置。U、M、S、C 等内部编号只放指定的编号字段。主引选能直接定位该疑点的原句或单元格。
引用限所给编号的连续原文，表格逐格引用，column 是从 1 开始的实际列号，必要时引用表头和其他行列。跨位置意见在 related 中逐处列明依据。relation 由你在主稿与材料中寻找对应关系，说明所涉对象、方法或数据的口径，同一数字也请结合上下文判断。synthesis 综合核对全稿对象、方法、结果、结论和佐证，检查各处前提与解释。
需原文时可用根层 lookups 数组提取本轮资料，如 {"targetId":"目标编号","query":"需逐字查找的原文"} 或 {"targetId":"目标编号","ids":["U1","M1R2"]}。需复算时可用根层 calculations 数组，如 {"targetId":"目标编号","id":"k1","operation":"percent","operands":[{"id":"U1","quote":"数值所在原文","value":"7"},{"id":"U2","quote":"8"}]}。运算限 sum、subtract、multiply、divide、percent、mean。百分比用分子与分母。每项输入都需可定位，value 逐字摘取该数。工具请求的目标留待下一轮回答，其他目标照常提交回执和意见，保留 findings 数组。收到 calculationResults 后根据材料判断，使用结果的意见加 calculationIds，并说明算法、输入出处和结果。资料缺失可说明原因交人工。
"""


CONSOLIDATION = """
priorFindings 是已核实引文的现有意见，reasonExcerpt 是部分理由，evidence 仅作定位索引。必要时用 lookups 取回原文。各批材料、原有意见及其引文均只供核对。
先判断疑点是否已在现有意见中。主引和对照交换、摘要和正文分别提到同一事实时，请考虑一起复核；不同人群、时点、定义和独立问题应据实分别评定。原意见和补证可追溯，无需为同一疑点重复写新意见。
以下操作放在 JSON 根层，只能引用 priorFindings.id。保留原文及等级，用 keepIds 列出独立保留的意见编号。合并时用 merges:[{"keepId":"选为主意见的编号","mergeIds":["其余待并入的编号"]}]，程序将各处原证据归到你指定的主意见。撤回用 withdrawals:[{"id":"原意见编号","reason":"撤回依据"}]。
如果合并后需要改写理由、级别或证据，可在 findings 给出一条完整新意见，并为该意见附 mergeIds 数组，列出所有被它取代的原编号。每个已有编号只参加一次决定，含主意见。仅整理已有意见且无新增时使用 clear 和空 findings。
"""

FINAL_SYNTHESIS = """
这是全稿最后一个综合窗口。请逐条明确处理本批 priorFindings 中的每个编号，包括之前窗口已复核的意见。保留原判的全部编号请逐个列入 keepIds，合并、替代和撤回使用对应字段。只给综合回执或遗漏编号时，该意见将另行补核。其余字段仍按逐项回执协议返回。请逐项确认原文范围，再按全文核对尚未发现的跨章关系。新问题可同时引用本批 units 与 context 中任何已提供位置，targetId 使用本次综合目标编号。
"""

PRIOR_WINDOW = """
这是全稿已有意见的分批复核。targets 与 priorFindings 顺序一一对应，每个目标复核同序号的一条意见。请根据各条原文、前提和理由判断是否需要合并、保留或撤回。缺少依据可定向调阅。无需重复提出已有意见或重查其他章节。
每条都需要独立的逐项回执及指定位置的 quotes。已核对并保持原判用 clear，可在 keepIds 中列出对应 priorFindings.id。按上述协议明确列出撤回和合并决定。只有给出替代意见时用 issue 并在 findings 中列出必要证据。需要专家判断用 uncertain，请写明原因。
"""

WINDOW_SYNTHESIS = """
本次只对当前窗口的 refs 和有关背景做交叉核查。优先找本窗口涉及的新增问题。context 用于核实前后文，已有意见无需重复提出，全稿意见将在末窗统一整理。
"""

def prepare(data):
    """Normalize a keyed quotation map to the established local evidence representation.

    Duplicate JSON fields are already rejected by strict_document. Other shapes
    retain the same validation as before. A nested finding is never silently
    dropped, and can never serve as a missing per-item receipt.
    """
    receipts = data.get("receipts")
    if not isinstance(receipts, list):
        return
    findings = list(data["findings"])
    for row in receipts:
        if not isinstance(row, dict):
            continue
        inner = row.get("findings")
        if isinstance(inner,list) and all(isinstance(f,dict) for f in inner):
            findings.extend(inner)
            row.pop("findings")
        if "quotes" in row and "evidence" not in row and isinstance(row["quotes"],dict):
            row["evidence"]=[{"id":k,"quote":v} for k,v in row.pop("quotes").items()]
    data["findings"]=findings


def _number_in_part(key, unit, text, quote):
    """Match only this transmitted part, while checking the full adjacent digits."""
    if text == unit.text:
        base = 0
    else:
        span = getattr(unit, "fragment_ranges", {}).get(key)
        if not span or unit.text[span[0]:span[1]] != text:
            # A legacy exact fragment must still identify one interval.
            base = unit.text.find(text)
            if base < 0 or unit.text.find(text, base+1) >= 0:
                return False
        else:
            base = span[0]
    trimmed = quote.strip()
    flags = semantic._number_flags(trimmed)
    leading = len(quote) - len(quote.lstrip())
    hit = text.find(quote)
    while hit >= 0:
        if semantic._intact_occurrence(trimmed, unit.text, base+hit+leading, flags=flags):
            return True
        hit = text.find(quote, hit+len(quote))
    return False


def inspect_receipt(row, target, fragments):
    if set(row) - {"reason"} != {"id", "verdict", "evidence"}:
        return "schema"
    if "reason" in row:
        try:
            semantic.safe_text(row["reason"])
        except ValueError:
            return "schema"
    if row["verdict"] not in ("clear","issue","uncertain"):
        return "verdict"
    refs=row["evidence"]
    if not isinstance(refs,list) or not refs:
        return "evidence"
    keyed={}
    for item in refs:
        if not isinstance(item,dict) or set(item)!={"id","quote"} or not isinstance(item["id"],str):
            return "evidence"
        k=item["id"]
        if k not in target.refs:
            return "extraSource"
        if k in keyed:
            return "duplicateSource"
        keyed[k]=item
    if set(keyed)!=set(target.refs):
        return "source"
    for k in target.refs:
        unit,text=fragments[k]
        q=keyed[k]["quote"]
        if not isinstance(q,str) or not q.strip():
            return "empty"
        if q not in text:
            return "quote"
        if q != text and any(c.isdigit() for c in q) and not _number_in_part(k,unit,text,q):
            return "number"
        if q.strip()!=text.strip() and (not any(c.isalnum() for c in q)
                or len(q.strip())<min(2,len(text.strip()))):
            return "weak"
    # Order carries no semantics when the model returns an explicit key map.
    row["evidence"]=[keyed[k] for k in target.refs]
    return ""


def validate_receipts(data,stamp,targets,fragments):
    wanted={t.key:t for t in targets}
    def abort(code):
        return {},dict.fromkeys(wanted,code)
    receipts=data.get("receipts")
    if not isinstance(receipts,list):
        return abort("missingList")
    if data.get("batch")!=stamp:
        return abort("batch")
    seen=defaultdict(list)
    for row in receipts:
        if (not isinstance(row,dict) or not isinstance(row.get("id"),str)
                or row["id"] not in wanted):
            return abort("unexpected")
        seen[row["id"]].append(row)
    valid, errors = {}, {}
    for key,target in wanted.items():
        rows=seen.get(key,())
        code=("missing" if not rows else "duplicate" if len(rows)>1 else
              inspect_receipt(rows[0],target,fragments))
        if code:
            errors[key]=code
        else:
            valid[key]=rows[0]
    return valid,errors


def assign_rechecks(candidates, findings, targets, valid):
    """One ambiguous recheck must not change all targets sharing a source."""
    available={t.key:set(t.refs) for t in targets if t.key in valid}
    for c in candidates:
        refs=set(c.get("refs",()))
        if not refs:
            continue
        raw=findings[c["index"]-1]
        explicit=raw.get("targetId") if isinstance(raw,dict) else None
        if explicit is not None:
            if isinstance(explicit,str) and explicit in available and available[explicit] & refs:
                c["reviewTarget"]=explicit
            continue
        matches=[k for k,s in available.items() if s==refs]
        if not matches:
            matches=[k for k,s in available.items() if s<=refs or refs<=s]
        if len(matches)==1:
            c["reviewTarget"]=matches[0]
