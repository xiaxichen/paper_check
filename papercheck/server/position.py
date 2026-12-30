"""Readable source coordinates shared by result rows and both export formats."""
from __future__ import annotations


def format_location(source: dict) -> str:
    """Use only coordinates reliably assigned by the parser for the current layout."""
    label = ""
    row = source.get("rowQuote")
    if (isinstance(row,dict) and type(row.get("ordinal")) is int and type(row.get("total")) is int
            and 1 <= row["ordinal"] <= row["total"]):
        label = f" · 整行引文 {row['ordinal']}/{row['total']} 格"
    if source.get("materialPath") and source.get("materialPosition"):
        return f"{source['materialPath']} · {source['materialPosition']}" + label
    parts = []
    if source.get("reportPath"):
        parts.append(str(source["reportPath"]))
    if source.get("section"):
        parts.append(str(source["section"]))
    elif source.get("sectionNo"):
        parts.append(f"第{source['sectionNo']}章")
    if paragraph := source.get("paragraphNo") or source.get("paragraph"):
        parts.append(f"第{paragraph}段")
    page = source.get("pageNo")
    if not page and not (source.get("sectionNo") or source.get("paragraphNo")):
        page = source.get("page")
    if page:
        parts.append(f"第{page}页")
    if source.get("readingParagraph"):
        parts.append(f"页内识别第{source['readingParagraph']}段")
    line = source.get("lineNo")
    if not line and not any(source.get(k) for k in ("sectionNo","paragraphNo","tableNo","figureNo")):
        line = source.get("line")
    if line and source.get("lineNumberReliable") is not False:
        parts.append(f"第{line}行")
    if source.get("tableNo"):
        parts.append(source.get("tablePath") or f"表{source.get('tableLabel') or source['tableNo']}")
        if source.get("row") is not None and source.get("col") is not None:
            parts.append(f"第{source['row'] + 1}行第{source['col'] + 1}列")
        if source.get("rowLabel"):
            parts.append(f"“{source['rowLabel']}”行")
        if source.get("columnLabel"):
            parts.append(f"“{source['columnLabel']}”列")
    if source.get("figureNo"):
        parts.append(f"图{source.get('figureLabel') or source['figureNo']}")
    if source.get("figureNo") and source.get("axis") in ("x","y"):
        parts.append("横轴" if source["axis"]=="x" else "纵轴")
    elif source.get("figureBlock"):
        parts.append(f"图内文字块 {source['figureBlock']}")
    if source.get("footnoteNo"):
        parts.append(f"脚注{source['footnoteNo']}")
    if place := source.get("preview"):
        span = f"固定预览第{place['page']}页第{place['line']}行"
        if place.get("endPage") and place.get("endLine"):
            span += f"至第{place['endPage']}页第{place['endLine']}行"
        parts.append(span)
    if source.get("extractedBy")=="vision":
        if source.get("visualLabel"):
            parts.append(str(source["visualLabel"]))
        parts.append("AI 读图，按原页核对")
    if source.get("extractedBy")=="ocr":
        parts.append("图像识别，按原图核对")
    parts.extend(str(source[k]) for k in ("table","figure") if source.get(k))
    if "locationId" in source and not parts:
        parts.append(source["locationId"])
    if not parts:
        parts.append("（无定位信息）")
    return "、".join(parts) + label
