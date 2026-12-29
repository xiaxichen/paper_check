"""Shared distinction between a numbered display title and a prose reference."""
import re

DISPLAY_CODE = (r"(?:[A-Za-z]\s*[.．-]?\s*)?\d{1,9}(?:[.．–—-]\d{1,9})*"
                r"(?:[a-zA-Z](?![a-zA-Z0-9]))?(?!\d|[.．–—-]\d)")
TABLE_CITATION = re.compile(r"表\s*("+DISPLAY_CODE+r")")
FIGURE_CITATION = re.compile(r"图\s*("+DISPLAY_CODE+r")")


def display_number(raw: str) -> int | str:
    """Keep all levels and appendix letters. Single numeric keys stay numeric."""
    code = re.sub(r"\s+","",raw).translate(str.maketrans("–—．","--.")).upper()
    return int(code) if code.isdecimal() and len(code)<=9 else code


# Parse an entire printed label, including the suffix. A negative lookahead
# immediately after a variable length number can stop in the middle of it.
_LABEL = re.compile(
    r"^\s*(?:附录|附|续|Appendix)?\s*(?P<kind>图|表|Figure|Fig\.?|Table)\s*"
    r"(?P<label>"+DISPLAY_CODE+r"|[甲乙丙丁戊己庚辛壬癸])",re.I)
_PREDICATE = re.compile(
    r"(?:中(?!心|国|位|央|期|药|度|性|间|等|老年|剂量|医|重度|枢|和抗体)"
    r"|的(?:数据|记录|读数|数值|结果|单位|合计|内容|各|第|两|显示|分析|右|左)"
    r"|(?:只|仅|均|已|还|另|也|则|分别|集中|主要|同时|实际|进一步|依次|未|没有|不再|并未|现)?"
    r"(?:所(?:示|列|述|载|含|用|报|附|记录|引用|展示|给出)|列出|显示|给出|表明|说明了|可见|提示|"
    r"展示|呈现|采用|摘录|取自|摘自|录自|源自|选自|收录|载有|包含|包括|列示|列明|归纳|汇总了|"
    r"沿用|依据|选取|纳入|排除|提供|省略|比较了|反映|共用|共享|描述了|汇集|覆盖|代表|"
    r"列的是|标明|记录了|报告了|对应|可知|见于|指向|用于|为|是|将|把|按|由|根据|对比了)"
    r"|(?:和|与|及|、|以及|至|到)\s*(?:图|表|Figure|Table|Fig\.?)?\s*\d+"
    r"|(?:shows?|lists?|illustrates?|displays?|describes?|provides?|presents?|summari[sz]es?)\b)",re.I)


def styled_caption(text: str, style: str) -> tuple[str,str] | None:
    """A named caption style plus a numbered label is explicit Word metadata.

    Callers additionally check proximity to a real table or figure identity.
    A caption style alone conveys neither the display type nor its number.
    """
    if (style or "").strip().casefold() not in {"caption","题注","题注文本","图题","表题","图表题注"}:
        return None
    match = _LABEL.match(text)
    if not match:
        return None
    kind = "table" if match["kind"].lower() in {"表","table"} else "figure"
    return kind,re.sub(r"\s+","",match["label"]).upper()


def prose_reference(text: str) -> bool:
    """Keep titles such as “表 1 中心分布” distinct from “表 1 中给出了…”.
    A single extracted line may include only the first part of a PDF sentence.
    """
    label = _LABEL.match(text)
    if not label:
        return False
    rest = text[label.end():]
    body = rest.strip()
    if not body or body[0] in "：:—–.．（(【[":
        return False
    # “按批次列出的两次清点结果” describes the object. In “表 1 按批次
    # 列出了清点结果。” the same verb is the predicate of a sentence.
    if (not re.search(r"[。！？；;]",body) and
            re.match(r"^(?:按|根据|使用|经|由|对|以|依|将|采用|纳入|排除)[^，。！？；;]{0,50}"
                     r"(?:列出|得出|汇总|校正|测量|分层|给出|计算|显示|估计|生成|整理|确定|绘制|采集)的\S",body)):
        return False
    complete = bool(re.search(r"[，。！？；;,]",body))
    if not complete and rest[:1].isspace() and body.startswith(
            ("按","由","纳入","为","是","采用","归纳","排除","用于","对应","记录仪","给药","摘录")):
        return bool(re.search(r"所示|所列|记录了|列出|显示|给出|结果为",body))
    if _PREDICATE.match(body):
        return True
    return (not rest[:1].isspace() and bool(re.search(r"[，,。；;].+?[。！？；;]|[。！？；;].{4,}",body)))
