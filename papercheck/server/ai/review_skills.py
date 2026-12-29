"""Versioned checks in the existing review directions. No user-loaded executable plugins."""
from __future__ import annotations

from dataclasses import dataclass

from .findings import CheckResult

REVISION = "2026.12-8"


@dataclass(frozen=True)
class Skill:
    key: str
    name: str
    directions: tuple[str, ...]
    scope: str
    limit: str
    example: str

    def info(self):
        return dict(id=self.key, name=self.name, directions=list(self.directions),
                    scope=self.scope, limit=self.limit, example=self.example)


SKILLS = (
    Skill("integrity","数据完整性",("AI13","AI15","AI23","AI25","AI26","AI27","AI28","AI30"),
          "核对实测曲线全段或连续区段的重合、样本编号与分组。比对电子日记、成组读数、采集文件名和独立抽样的虚拟队列。",
          "排除共用、配对、复测和填充值。重合仅供复核。文件名相同时，需另查目录与原件。",
          "不同受试者在多个时点的实测浓度和显示精度逐项相同。"),
    Skill("images","图像与图题",("AI05","AI19"),
          "对照图题、坐标和单系列走势。比较整图与镜像重合。启用 PDF 图文复核时另核对患者流程、分组和图内数据。",
          "只比对本稿可定位的图片。局部拼接、复杂裁切和外部图库留给专门取证。",
          "两个不同编号的实测图，左右翻转后整幅像素相同。"),
    Skill("statistics","数值与统计",("AI04","AI14","AI20","AI22","AI29"),
          "复算分中心合计、人数、应答率、双侧 Z 检验和几何均值比。核对分母、分位数、P 值、区间、整数均值与稿内等效界值。",
          "整数均值筛查要求明确的整数数据与相应分母。检验方法、校正和精度会影响结论。",
          "28 人对同一项目分别给出整数评分，报告简单均值 5.19，需核对计分或分母。"),
    Skill("logic","结论与论证",("AI06","AI16"),
          "比较结论和明细、主要终点、预测与实测，核对从相关性到因果、探索到确证、未显著到等效的推断。",
          "对照终点、人群、设计与时间。正式的等效性分析应结合文中界值与区间解释。",
          "仅凭组间差异无统计学意义，直接得出两种制剂等效的结论。"),
    Skill("report","报告完整性",("AI03","AI18","AI24"),
          "检查编号、文内引用、受试者去向及终点报告情况。核对给药与采样间隔、研究日换算和同一行内的事件日期。",
          "缺项只在可读范围内筛查，不查询外部文献。主要终点检查限已识别的指标和完整研究报告。",
          "共入组 100 人，完成 92 人，退出 7 人，尚有 1 人的去向需核对。"),
    Skill("language","文字与衔接",("AI02","AI17"),
          "识别笔误、重复句词、遗漏数值、待填标记、失效引用、表格错误标记及关联词错配。",
          "语句衔接疑点从严格档显示。引用原句、模板和教学示例需按语境判断。",
          "句中仍留有“【待补充】”，或交叉引用显示“错误！未找到引用源”。"),
    Skill("clinical","临床药理",("AI10","AI11","AI12","AI21"),
          "按内容选择临床试验、PPK 和 PBPK 规则，核对受试者与观测数、协变量、单位换算、预测与实测比值方向、验证标准和专业缺项。",
          "专业意见依赖适用地区、报告用途、研究起始时间和原文证据，保留国内或国际依据标识。",
          "同一验证场景既被描述为独立验证，又被列作模型拟合数据。"),
    Skill("semantic","AI 语义复核",("semantic",),
          "结合相邻段落、跨章原文及表格行列，追查指代不清、逻辑断裂、判定变更留痕和结论与证据的差异。",
          "模型单独提出的意见标为 Warning。图文复核将原页与转录核对，AI 读图可按页回看。本机核对引文和位置，过滤主观定性和改写要求。",
          "方法称所有分组由随机序列决定，附录却说同一次分组按出生月份安排。"),
)


def catalog():
    return {"revision":REVISION, "skills":[s.info() for s in SKILLS]}


# Preserve the original nine checkpoint boundaries. Extra checks have their own
# stored receipts; they must not change another direction's evidence or input.
_PARENT = {"AI17":"AI02","AI18":"AI03","AI24":"AI03","AI14":"AI04","AI20":"AI04","AI22":"AI04",
           "AI16":"AI06","AI21":"AI11","AI15":"AI13","AI19":"AI13","AI23":"AI13",
           "AI25":"AI13","AI26":"AI13","AI27":"AI13","AI28":"AI13","AI29":"AI04","AI30":"AI13"}
_NAMES = {"AI14":"统计自洽核对","AI15":"个体记录比对","AI16":"临床论证检查",
          "AI17":"文字疏漏检查","AI18":"报告完整性检查","AI19":"个体图像比对","AI20":"人群与应答率核对",
          "AI21":"药理单位与比值复算","AI22":"统计推断与分布核对","AI23":"主体和分组检查","AI24":"时间线核对",
          "AI25":"电子日记评分与用时核对","AI26":"虚拟队列独立抽样核对",
          "AI27":"多时点成组读数核对","AI28":"采集文件索引核对","AI29":"多中心应答汇总复算",
          "AI30":"个体实测浓度连续区段核对"}
EXTRA_CHECKS = tuple(_PARENT)


def execute(key, doc, tables, *, pipeline=None):
    if key=="AI14":
        from .stat_audit import check_stat_audit
        return check_stat_audit(doc,tables)
    if key=="AI15":
        from .record_audit import check_record_audit
        return check_record_audit(doc,tables)
    if key=="AI16":
        from .claim_audit import check_claim_audit
        return check_claim_audit(doc,tables)
    if key=="AI17":
        from .proof_audit import check_proof_audit
        return check_proof_audit(doc,tables)
    if key=="AI18":
        from .report_audit import check_report_audit
        return check_report_audit(doc,tables,restricted=bool(pipeline and pipeline.input_limited))
    if key=="AI19" and pipeline:
        from .image_audit import check_image_audit
        return check_image_audit(doc,pipeline.query.index,pipeline.snapshot)
    if key=="AI20":
        from .cohort_audit import check_cohort_audit
        return check_cohort_audit(doc,tables)
    if key=="AI21":
        from .pharm_audit import check_pharm_audit
        return check_pharm_audit(doc,tables)
    if key=="AI22":
        from .inference_audit import check_inference_audit
        return check_inference_audit(doc,tables)
    if key=="AI23":
        from .subject_audit import check_subject_audit
        return check_subject_audit(doc,tables)
    if key=="AI24":
        from .timeline_audit import check_timeline_audit
        return check_timeline_audit(doc,tables)
    if key=="AI25":
        from .diary_audit import check_diary_audit
        return check_diary_audit(doc,tables)
    if key=="AI26":
        from .virtual_audit import check_virtual_audit
        return check_virtual_audit(doc,tables)
    if key=="AI27":
        from .composite_audit import check_composite_audit
        return check_composite_audit(doc,tables)
    if key=="AI28":
        from .archive_audit import check_archive_audit
        return check_archive_audit(doc,tables)
    if key=="AI29":
        from .center_audit import check_center_audit
        return check_center_audit(doc,tables)
    if key=="AI30":
        from .series_audit import check_series_audit
        return check_series_audit(doc,tables)
    raise ValueError("未知的审稿技能或缺少图像索引")


def extend_receipt(pipeline, parent, receipt):
    extra=list(receipt.get("additionalChecks",[]))
    done={r.get("direction") for r in extra}
    for key,direction in _PARENT.items():
        if parent != direction or key in done:
            continue
        try:
            result = execute(key,pipeline.doc,pipeline.tables,pipeline=pipeline)
            if not isinstance(result,CheckResult) or result.direction!=key:
                raise ValueError("检查器返回的标识与本次任务不一致")
            item=result.to_dict()
        except Exception:
            # Isolate a checker failure. Never leak a file path or source fragment in an error.
            reason=_NAMES[key]+"未完成，本轮相应范围受限。"
            item=CheckResult(key,restricted_gaps=[{"reason":reason}]).to_dict()
            item["failed"]=True
        extra.append(item)
    if extra:
        receipt["additionalChecks"]=extra
    return receipt


def expand_receipts(receipts):
    expanded=[]
    for r in receipts:
        expanded.append(r)
        expanded.extend(item for item in r.get("additionalChecks",[]) if
                        _PARENT.get(item.get("direction"))==r.get("direction"))
    return expanded


def summarize(receipts, coverage):
    ran={item["direction"]:item for item in receipts}
    summary=catalog()
    for item in summary["skills"]:
        ids=item["directions"]
        gaps=[gap.get("reason") for k in ids for gap in ran.get(k,{}).get("restrictedGaps",[])
              if isinstance(gap,dict) and gap.get("reason")]
        missed=[d for d in ids if d not in ran or ran[d].get("failed")]
        status = "limited" if missed or gaps else "screened"
        detail=""
        if item["id"]=="semantic":
            model=coverage.get("modelReview",{})
            status={"completed":"screened","disabled":"inactive"}.get(model.get("status"),"limited")
            detail=model.get("reason","")
        elif not any(k in ran for k in ids):
            status="inactive"
            detail="本轮未取得该项的执行记录。"
        elif missed:
            detail="本轮只有部分检查取得执行记录。"
        if gaps:
            detail=" ".join(dict.fromkeys(gaps))[:380]
        elif item["id"] in ("integrity","images") and not missed:
            # Report non-identifying coverage notes only, never manuscript snippets.
            keys = ("AI15","AI25") if item["id"]=="integrity" else ("AI19",)
            detail=" ".join(n for k in keys for n in ran[k].get("notes",[]) if n.startswith(
                ("个体记录核对有 ","电子日记核对有 ","未识别到可比较","识别出 ")))[:190]
            if item["id"]=="integrity" and detail:
                status="limited"
        item.update(status=status,detail=detail)
    return summary
