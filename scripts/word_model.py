"""A constrained, offline rehearsal for the review UI. No keys and no free text."""
import re
LINES = (
    "文档自查演练稿",
    "本段和下表只用于软件测试。",
    "记录表用 TMAX_REF 标识采样时点。",
    "$PK",
    "CL=THETA(1)*EXP(ETA(1));;",
    "请检查给药频律。。",
    "表中数值均为合成数据。",
)
TABLE = (("Group", "Count", "Visit"), ("A", "108", "1"), ("B", "118", "2"))


def exercise(body):
    units={r["id"]:r["text"] for r in body["units"]}
    allowed={"".join(line.split()) for line in LINES}
    allowed.update("".join(row) for row in TABLE)
    if not units or not all(re.sub(r"[\s|｜]+","",r["text"]) in allowed
                            for r in body["units"] + body.get("context",[])):
        raise ValueError("This local demo accepts only its own synthetic paragraphs.")
    findings=[]
    flagged=set()
    if body["targets"] and body["targets"][0]["kind"]=="main":
        for row in body["units"]:
            for token, category, message in (
                ("TMAX_REF", "语句衔接","演练示例中该字段还没有词条说明，请核对。"),
                ("频律","错字","演练原文中频率的用字疑似有误。"),
                ("。。","标点","演练原文中出现了两个连续的句号。"),
            ):
                if token not in row["text"] or token in row.get("terms", []):
                    continue
                key=row["id"]
                findings.append(dict(targetId=key,category=category,source=dict(id=key,quote=token),
                    reason=message, related=[], severity="Error" if token=="。。" else "Warning",
                    minTier="strict" if token=="TMAX_REF" else "standard"))
                flagged.add(key)
    receipts=[dict(id=t["id"],verdict="issue" if flagged.intersection(t["refs"]) else "clear",
                   quotes={k:units[k] for k in t["refs"]}) for t in body["targets"]]
    return dict(batch=body["batch"],findings=findings,receipts=receipts,
                keepIds=[row["id"] for row in body.get("priorFindings",[])])
