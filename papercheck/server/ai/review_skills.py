"""AI task descriptions. Legacy checkpoint labels are for saved history only."""

HISTORY_STEPS = ("AI02", "AI03", "AI04", "AI05", "AI06", "AI10", "AI11", "AI12", "AI13")
_PARENT = {"AI17":"AI02","AI18":"AI03","AI24":"AI03","AI14":"AI04","AI20":"AI04","AI22":"AI04",
           "AI16":"AI06","AI21":"AI11","AI15":"AI13","AI19":"AI13","AI23":"AI13",
           "AI25":"AI13","AI26":"AI13","AI27":"AI13","AI28":"AI13","AI29":"AI04","AI30":"AI13"}

def expand_receipts(receipts):
    expanded=[]
    for r in receipts:
        expanded.append(r)
        expanded.extend(item for item in r.get("additionalChecks",[]) if
                        _PARENT.get(item.get("direction"))==r.get("direction"))
    return expanded


_CAPABILITIES = (
    ("language", "文字和语境", "结合标题、目录、段落和术语，核对错漏、重复及语句衔接。", "专业用语和程序按上下文判断。", "目录标签与正文缺句分别核实。"),
    ("logic", "论证与结论", "对照方法、结果、附录与结论。", "区分人群、时间、终点和统计定义。", "查看结论是否有对应明细。"),
    ("images", "图表与证据", "追查图题、表头、单位、曲线和引用。", "实际获得的图页以覆盖明细为准。", "对照正文与图表中的数值。"),
    ("statistics", "数据与佐证", "对照本轮选定的报告与附件，按需复算。", "缺少原始数据时保留疑点。", "核实汇总比例的分母与来源单元格。"),
    ("integrity", "数据完整性", "检查已提供的记录、曲线及复用线索。", "可疑情况交给专家核实。", "对照实测值、共用来源说明及注释。"),
)


def catalog():
    from .clinical_review import catalog as clinical_catalog
    skills = [{"id": k, "name": name, "directions": ["semantic"], "scope": scope,
               "limit": limit, "example": example}
              for k, name, scope, limit, example in _CAPABILITIES]
    skills[3:3] = clinical_catalog()
    return {"revision": "3035", "skills": skills}
