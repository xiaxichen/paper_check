"""AI12 专业缺项与指导原则核查（R07、R14、R24、R26）。

按报告用途主动查找专业上应交代、而作者未预先承诺披露的信息。
R24 流程：从触发原文追到方法、结果、表注和同稿附录；附录已解释
则不报；关键证据页不可读时记受限；仍有具体缺口才列 Warning。

依据口径（临床药理审查规则「依据、档位和例外」）：
- 未注明申报地区时，先核对中国 NMPA/CDE 适用依据，再列国际补充。
- 已注明地区时结合该地区及研究用途选用（region_hint 参数）。
- 同一信息缺口只生成一行；references 按契约 kind/title/version/section/
  relevance 填充，kind=domestic 标「国内依据」、international 标
  「国际补充依据」，国内依据排前。
- 仅有国际补充依据的缺项 minTier=standard。
- 保留适用版本与时间条件（effective_since / effective_until）；
  依据不足以判明适用性时记录限制并排除该条强制判断。
- 专业缺项的措辞限定在「本文未见说明」，实际开展情况留给专家核实。

内置指南资料表（GUIDELINE_TABLE）：仅提取自
docs/v1/临床药理审查规则.md 已有的机构、名称、版本、章节与适用
表述，不虚构任何条款内容。规则文档未给出而按报告用途应核查的
方向，以 pending_tl_review 占位登记（见 PENDING_TL_REVIEW 与
check() 返回的 notes），待 TL 核定后补入；占位条目不参与输出。

模型调用统一走 ModelConsult 适配层；本模块为规则实现，
modelConsult 记 "rule-only"。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .findings import (
    SEVERITY_WARNING,
    CheckResult,
    make_finding,
)
from .model_hook import ModelConsult, coerce_model
from .scope_match import (
    blq_handling, clauses, extract_scopes, parameter_evidence, scope_compatible,
)
from .units import (
    KIND_FIGURE_CAPTION,
    KIND_FOOTNOTE,
    KIND_HEADING,
    KIND_PARAGRAPH,
    KIND_TABLE_CAPTION,
    KIND_TABLE_ROW,
    DocumentText,
    TextUnit,
)

DIRECTION_AI12 = "AI12"

# 专业缺项类别（契约七列口径；BE07/AI07 按 references 判档；
# 标注登记表 S07/S13/S14 期望类别均为「专业缺项」，版本缺项亦归此
# 类别，版本信息保留在 reason 与 references.version）。
CATEGORY_GAP = "专业缺项"

KIND_DOMESTIC = "domestic"
KIND_INTERNATIONAL = "international"

# 七列「判断依据」中的来源标注（契约 §3：界面与两种导出分别标注）。
LABEL_DOMESTIC = "国内依据"
LABEL_INTERNATIONAL = "国际补充依据"

# 未注明申报地区时的默认顺序：先国内 NMPA/CDE，再国际补充。
DEFAULT_REGION = "CN"

# ---------------------------------------------------------------------------
# 内置指南资料表
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GuidelineEntry:
    """一条内置指南资料（契约 references 的完整来源）。

    字段全部取自临床药理审查规则文档的已有表述：
    - organization / title：发布机构与名称（title 含机构与名称）。
    - version：版本（公告号、年版或 Step 日期）。
    - section：章节（规则文档给出的章节表述）。
    - relevance：适用理由（规则文档原文表述，不改写条款内容）。
    - domestic_applicable：国内依据对该缺项方向是否直接适用。
      None 表示规则文档未明示，需 TL 核定（见 PENDING_TL_REVIEW）。
    - effective_since / effective_until：适用时间条件（ISO 日期或
      None）。规则文档仅在版本适用示例中给出 ICH M15 的适用日期。
    - trigger / exclude_when：触发条件与排除条件（关键词正则）。
    """

    entry_id: str
    organization: str
    title: str
    version: str
    section: str
    relevance: str
    kind: str  # domestic | international
    domestic_applicable: bool | None = None
    effective_since: str | None = None
    effective_until: str | None = None
    trigger: re.Pattern[str] | None = None
    exclude_when: re.Pattern[str] | None = None
    source_ref: str = "docs/v1/临床药理审查规则.md"
    note: str = ""

    def to_reference(self, *, extra_note: str = "") -> dict[str, Any]:
        """按契约 references[] 结构填充（kind/title/version/section/relevance）。

        额外字段（非契约必需，供覆盖与判定留痕）：organization、
        domesticApplicable、effectiveSince、effectiveUntil、label、sourceRef。
        """
        ref: dict[str, Any] = {
            "kind": self.kind,
            "title": f"{self.organization}《{self.title}》",
            "version": self.version,
            "section": self.section,
            "relevance": self.relevance,
            "organization": self.organization,
            "domesticApplicable": self.domestic_applicable,
            "label": LABEL_DOMESTIC if self.kind == KIND_DOMESTIC
            else LABEL_INTERNATIONAL,
            "sourceRef": self.source_ref,
        }
        if self.effective_since:
            ref["effectiveSince"] = self.effective_since
        if self.effective_until:
            ref["effectiveUntil"] = self.effective_until
        if extra_note:
            ref["note"] = extra_note
        return ref


def _re(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


# 规则文档「版本适用示例」：NMPA 2026 年第 119 号公告（上海市药监局
# 转载）——M15 适用于 2027 年 6 月 8 日起开始的相关研究。
_M15_EFFECTIVE_SINCE = "2027-06-08"

# 内置指南资料表：逐条对应规则文档中的指南引用与表述。
# 规则文档未明示 domestic_applicable 的条目留 None，登记待 TL 核定。
GUIDELINE_TABLE: tuple[GuidelineEntry, ...] = (
    # ---- C 组：临床试验与临床药理通用 ----
    GuidelineEntry(
        entry_id="NMPA-2019-88",
        organization="国家药监局（NMPA）",
        title="关于适用 E1 等 15 个 ICH 指导原则的公告",
        version="2019 年第 88 号公告",
        section="第二项（申请类型及适用时间）",
        relevance="先核对公告所列的申请类型及适用时间，再审查受试者去向、分析集与安全性报告",
        kind=KIND_DOMESTIC,
        domestic_applicable=None,  # 规则文档未明示对该缺项方向直接适用，待 TL 核定
        trigger=_re(r"(受试者去向|分析集|CONSORT|安全性报告)"),
        source_ref="https://english.nmpa.gov.cn/2019-12/19/c_435306.htm",
    ),
    GuidelineEntry(
        entry_id="ICH-E3",
        organization="ICH",
        title="临床试验报告的结构与内容（E3）",
        version="E3",
        section="第 10、11、12 节",
        relevance="审查受试者去向、分析集与安全性报告",
        kind=KIND_INTERNATIONAL,
        trigger=_re(r"(受试者去向|分析集|CONSORT|安全性报告)"),
        source_ref="https://database.ich.org/sites/default/files/E3_Guideline.pdf",
    ),
    # ---- P 组：PPK / PopPK ----
    GuidelineEntry(
        entry_id="CDE-2020-63-POP",
        organization="国家药监局药品审评中心（CDE）",
        title="群体药代动力学研究技术指导原则（2020 年第 63 号通告发布）",
        version="2020 年第 63 号通告",
        section="附录 1 第 21 页「分析方法」；第四章（二）",
        relevance="明确列出低于定量下限数据的处理说明，并涉及数据影响和方法选择",
        kind=KIND_DOMESTIC,
        domestic_applicable=True,
        trigger=_re(r"(BLQ|BLOQ|低于定量下限|定量下限)", ),
        source_ref="https://www.cqn.com.cn/ms/att/2021-02/09/7b98fbb3-8ed5-47b5-967d-58312f3219d1.pdf#page=23",
    ),
    GuidelineEntry(
        entry_id="FDA-POP-2022",
        organization="FDA",
        title="人群药代动力学研究指导原则（报告内容表）",
        version="2022 年版",
        section="表 1",
        relevance="有助于核对可用数据与最终建模数据的区别",
        kind=KIND_INTERNATIONAL,
        trigger=_re(r"(BLQ|BLOQ|低于定量下限|可用数据|最终建模数据)"),
        source_ref="https://www.fda.gov/media/128793/download#page=18",
    ),
    # ---- B 组：PBPK ----
    GuidelineEntry(
        entry_id="CDE-2020-59-MIDD",
        organization="国家药监局药品审评中心（CDE）",
        title="模型引导的药物研发技术指导原则（2020 年第 59 号通告发布）",
        version="2020 年第 59 号通告",
        section="第五章（三）表 1 及（四）",
        relevance="针对注册支持性完整分析报告讨论数据来源、分析方法、结果的重现和追溯",
        kind=KIND_DOMESTIC,
        domestic_applicable=True,
        trigger=_re(
            r"(关键参数|参数来源|数据来源|估计方法|生理.*参数|模型.*版本|版本.*模型)"
        ),
        source_ref="https://www.cqn.com.cn/ms/att/2021-02/09/e1eb4d49-9b87-4e15-8567-e0c8a673a833.pdf#page=9",
    ),
    GuidelineEntry(
        entry_id="FDA-PBPK-2018",
        organization="FDA",
        title="生理药代动力学（PBPK）模型研究报告指导原则",
        version="2018 年版",
        section="第 III.C–D 节（III.C.2）",
        relevance="建议逐项说明估计参数所用数据来源和估计方法，或提供相应引文",
        kind=KIND_INTERNATIONAL,
        trigger=_re(r"(关键参数|参数来源|数据来源|估计方法|估计参数)"),
        source_ref="https://www.fda.gov/regulatory-information/search-fda-guidance-documents/physiologically-based-pharmacokinetic-analyses-format-and-content-guidance-industry",
    ),
    # EMA is selected only for an explicitly European PBPK filing.
    GuidelineEntry(
        entry_id="EMA-PBPK-2018", organization="EMA",
        title="生理药代动力学建模与模拟报告指南",
        version="EMA/CHMP/458101/2016，2018 年通过，2019-07-01 生效",
        section="第 4.3、4.4.1–4.4.3 节",
        relevance="核对平台版本、系统及药物参数的来源和选择理由",
        kind=KIND_INTERNATIONAL,
        trigger=_re(r"关键参数|参数来源|虚拟人群|模型版本"),
        source_ref="https://www.ema.europa.eu/en/documents/scientific-guideline/guideline-reporting-physiologically-based-pharmacokinetic-pbpk-modelling-and-simulation_en.pdf#page=6",
    ),
    GuidelineEntry(
        entry_id="ICH-M15",
        organization="ICH",
        title="模型引导的药物研发（M15）",
        version="Step 4 终稿（2026-01-29）",
        section="第 4.2 节与附录 2",
        relevance="适用时结合模型引导药物研发的建模与模拟报告要求",
        kind=KIND_INTERNATIONAL,
        effective_since=_M15_EFFECTIVE_SINCE,
        trigger=_re(r"(关键参数|参数来源|数据来源|估计方法|虚拟人群)"),
        note=(
            "中国已公告适用：按 NMPA 2026 年第 119 号公告（上海市药监局转载），"
            f"M15 适用于 {_M15_EFFECTIVE_SINCE} 起开始的相关研究；"
            "稿件仅有撰写日期时保留适用性说明，不作强制判断"
        ),
        source_ref="https://yjj.sh.gov.cn/qtgzwj/20261210/ae96614ecffa4f9099f4b926b5349789.html",
    ),
    GuidelineEntry(
        entry_id="ICH-M12",
        organization="ICH",
        title="药物相互作用研究（M12）",
        version="Step 4 终稿（2024-05-21）",
        section="第 7.5.2 节",
        relevance="涉及药物相互作用时另核对 PBPK 报告的相应要求",
        kind=KIND_INTERNATIONAL,
        trigger=_re(r"(药物相互作用|相互作用|DDI|抑制剂|诱导剂)", ),
        effective_since="2024-10-29",
        note="中国适用时间依据国家药监局 2024 年第 130 号公告，按试验记录时间核对。",
        source_ref="https://www.hunan.gov.cn/zqt/zcsd/202411/t20241104_33491842.html",
    ),
)


@dataclass
class PendingGapItem:
    """规则文档未给出指南条目、按报告用途应核查的缺项方向（占位）。

    不参与输出，仅在 check() 的 notes 中登记，待 TL 核定后补入
    GUIDELINE_TABLE。登记依据：临床药理审查规则「两个专业缺项判例」
    的主动检查要求与分档样例05 的国内无直接条目说明。
    """

    gap_id: str
    topic: str
    report_types: tuple[str, ...]
    domestic_note: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "gapId": self.gap_id,
            "topic": self.topic,
            "reportTypes": list(self.report_types),
            "domesticNote": self.domestic_note,
            "reason": self.reason,
            "status": "pending_tl_review",
        }


# 待 TL 核定清单。
# 1) 虚拟人群构建数据来源方向：规则文档未给出国内条目（分档样例05
#    核定建议），占位登记；当前由 GAP-VIRTUAL-POP-DATA 按仅国际补充
#    口径输出，国内适用性结论请 TL 复核。
PENDING_TL_REVIEW: tuple[PendingGapItem, ...] = (
    PendingGapItem(
        gap_id="PENDING-PPK-VIRTUAL-POP",
        topic="虚拟人群构建的数据来源（体重、酶活性等标化参数来源）",
        report_types=("ppk", "pbpk", "mixed"),
        domestic_note=(
            "已纳入儿科 PBPK 生理参数标化场景。其他虚拟人群来源条款的适用范围待专业复核。"
        ),
        reason=(
            "报告用途涉及儿童/特殊人群外推或情景模拟时，虚拟人群构建的"
            "数据来源属专业上应交代的信息；规则文档未给出国内条目，"
            "占位登记，待 TL 核定后纳入 GUIDELINE_TABLE"
        ),
    ),

)


def pending_review_items() -> list[dict[str, Any]]:
    """待 TL 核定清单（结构化输出，供验收记录与 TL 核定使用）。"""
    return [p.to_dict() for p in PENDING_TL_REVIEW]


# ---------------------------------------------------------------------------
# 报告用途 / 地区 / 时间线索识别
# ---------------------------------------------------------------------------

# 申报地区线索（正文明示时按其选用依据）。
_REGION_NAMES = {
    "NMPA":"CN", "CDE":"CN", "中国":"CN","中国大陆":"CN","国内":"CN","CN":"CN",
    "欧盟":"EU","欧洲":"EU","EMA":"EU","EU":"EU",
    "美国":"US","FDA":"US","US":"US","USA":"US",
    "日本":"JP","PMDA":"JP","JP":"JP",
}
_REGION_ALIASES = "|".join(sorted(_REGION_NAMES, key=len, reverse=True))
_REGION_HINT_RE = re.compile(
    rf"(?:申报地区|申报地|注册地区|上市申请(?:地区|地)|目标市场)\s*(?:为|是|[:：])?\s*"
    rf"(?P<area>{_REGION_ALIASES})(?![A-Za-z])"
    rf"|(?:拟向|向|在)\s*(?:(?:美国|欧盟|日本|中国)\s*(?=FDA|EMA|PMDA|NMPA|CDE))?(?P<agency>{_REGION_ALIASES})\s*(?:申报|提交|注册|递交|申请)", re.I,
)


# 用途线索：注册支持 / 剂量优化 / 处方信息。
_USAGE_RE = re.compile(
    r"(注册上市|注册申请|支持.{0,6}注册|剂量优化|处方信息|用法用量|说明书)",
    re.IGNORECASE,
)

# 研究开始时间线索。
_STUDY_START_RE = re.compile(
    r"(研究开始|入组开始|首例入组|开始入组|研究启动)"
    r"[^\d]{0,12}(\d{4})\s*[年\-/.]\s*(\d{1,2})?(?:\s*[月\-/.]\s*(\d{1,2})?)?"
)

# 撰写日期（仅有撰写日期时，对带适用日期的指南保留适用性说明）。
_WRITE_DATE_RE = re.compile(
    r"(撰写日期|报告日期|出具日期|完成日期)[^\d]{0,8}(\d{4})\s*[年\-/.]\s*(\d{1,2})?"
)


@dataclass
class ReportContext:
    """AI12 判定用的报告上下文。"""

    region: str = DEFAULT_REGION  # 申报地区（默认未注明 → CN 优先口径）
    region_explicit: bool = False  # 正文是否明示申报地区
    region_hint: str = ""  # 正文中的地区线索原文
    usage_registration: bool = False  # 是否注册支持用途
    registration_excluded: bool = False
    usage_dose_optimization: bool = False  # 是否剂量优化/处方信息用途
    study_start: str | None = None  # 研究开始时间（ISO 日期）
    study_start_explicit: bool = False
    write_date: str | None = None  # 撰写/报告日期（ISO 日期）
    report_types: tuple[str, ...] = ("general",)


def _fmt_date(y: str, m: str | None, d: str | None) -> str:
    if not m:
        return f"{y}"
    if not d:
        return f"{y}-{int(m):02d}"
    return f"{y}-{int(m):02d}-{int(d):02d}"


def build_report_context(
    doc: DocumentText,
    *,
    region_hint: str | None = None,
    report_types: tuple[str, ...] | None = None,
) -> ReportContext:
    """从全文识别报告用途、地区线索与时间条件。

    region_hint 参数：调用方（AI10 分派或用户输入）明示地区时传入，
    优先于正文扫描；正文未注明地区时保持默认 CN 优先口径。
    """
    ctx = ReportContext()

    # 地区：显式参数优先，其次正文线索。
    if region_hint:
        raw = region_hint.strip().upper()
        ctx.region = _REGION_NAMES.get(raw, raw)
        ctx.region_explicit = True
        ctx.region_hint = region_hint
    else:
        for u in doc.units:
            if not _is_searchable(u) or u.unread:
                continue
            m = next((m for m in _REGION_HINT_RE.finditer(u.text)
                      if not re.search(r"(?:并未|不|未|无须|无需|排除|并非)\s*$",u.text[:m.start()])),None)
            if m:
                raw = (m.group("area") or m.group("agency")).upper()
                ctx.region = _REGION_NAMES[raw]
                ctx.region_explicit = True
                ctx.region_hint = m.group(0)
                break

    # 用途。
    for u in doc.units:
        if not _is_searchable(u) or u.unread:
            continue
        for clause in re.split(r"[，。；;\n]",u.text):
            excluded = re.search(r"(?:未计划|无意|仅用于内部|并未|不拟|无须|不(?:用于|支持|计划|涉及)|不作为)",clause)
            if re.search(r"注册|上市申请|申报",clause) and excluded:
                ctx.registration_excluded = True
            if excluded or not _USAGE_RE.search(clause):
                continue
            if re.search(r"注册上市|注册申请|支持.{0,6}注册", clause):
                ctx.usage_registration = True
            if re.search(r"(剂量优化|处方信息|用法用量|说明书)", clause):
                ctx.usage_dose_optimization = True

    # 时间条件。
    for u in doc.units:
        if not _is_searchable(u) or u.unread:
            continue
        m = _STUDY_START_RE.search(u.text)
        if m and not ctx.study_start_explicit:
            ctx.study_start = _fmt_date(m.group(2), m.group(3), m.group(4))
            ctx.study_start_explicit = True
        m2 = _WRITE_DATE_RE.search(u.text)
        if m2 and not ctx.write_date:
            ctx.write_date = _fmt_date(m2.group(2), m2.group(3), None)

    if report_types:
        ctx.report_types = tuple(report_types)
    return ctx


def _applicable_at(entry: GuidelineEntry, ctx: ReportContext) -> tuple[bool, str]:
    """按指南适用时间条件判断是否适用，返回 (适用, 说明)。

    - 无时间条件：适用。
    - 研究开始时间已知：按 effective_since 比较。
    - 仅有撰写日期或日期未知：不强制判断，保留适用性说明
      （规则「时间或用途存疑」：记录限制并排除该条强制判断）。
    """
    if not entry.effective_since and not entry.effective_until:
        return True, ""
    if ctx.study_start_explicit and ctx.study_start:
        from datetime import date
        try:
            date.fromisoformat(ctx.study_start)
        except ValueError:
            return True, "研究开始时间仅有年月或日期无效，需核对适用日期，避免据此作强制判断"
        if entry.effective_since and ctx.study_start < entry.effective_since:
            return False, (
                f"研究开始时间 {ctx.study_start} 早于该指南适用日期 "
                f"{entry.effective_since}，不适用"
            )
        if entry.effective_until and ctx.study_start > entry.effective_until:
            return False, f"研究开始时间晚于适用期截止 {entry.effective_until}"
        return True, f"研究开始时间 {ctx.study_start} 在适用期内"
    if ctx.write_date and not ctx.study_start_explicit:
        return True, (
            f"稿件仅有撰写日期 {ctx.write_date}，研究开始时间未知，"
            "保留适用性说明，不作强制判断"
        )
    return True, "研究开始时间未知，保留适用性说明，不作强制判断"


# ---------------------------------------------------------------------------
# 缺项方向定义（按报告用途检查专业缺项）
# ---------------------------------------------------------------------------


@dataclass
class GapDefinition:
    """一个专业缺项方向。

    - trigger_re：触发原文（作者承诺或明确交代某信息的句子）。
    - explanation_re：方法、结果、表注、同稿附录中的等义解释。
      附录已解释则不报（规则「已说明则略过」）。
    - checked_scope：实际核对过的范围（写入 checkedScope）。
    """

    gap_id: str
    name: str
    trigger_re: re.Pattern[str]
    explanation_re: re.Pattern[str]
    # 解释检索的主题词：等义说明单元须同时含主题词，避免无关章节的
    # 偶然措辞（如方法节「最大似然法」含「似然」）误判为已解释。
    topic_re: re.Pattern[str]
    checked_scope: tuple[str, ...]
    report_types: tuple[str, ...] = ("ppk", "pbpk", "mixed")
    # 仅国际补充依据（国内无直接适用条目）的方向。
    # 选择依据时强制先核对国内适用性并留痕，references 仅含国际条目。
    international_only: bool = False
    # 该方向适用的国内依据条目（留痕「已核对国内、无直接条目」）。
    domestic_for_check: tuple[str, ...] = ()


# 缺项一：低于定量下限（BLQ）数据的处理说明。
# 规则文档案例一：触发原文为记载 BLQ 记录数的表格；等义写法含
# BLOQ、替代、排除、剔除、未纳入等处理方式说明。
_GAP_BLQ = GapDefinition(
    gap_id="GAP-BLQ-HANDLING",
    name="低于定量下限数据的处理说明",
    trigger_re=_re(r"(BLQ|BLOQ|低于定量下限)"),
    # 等义解释限定在 BLQ/定量下限语境：处理说明须针对这批记录。
    explanation_re=_re(
        r"((?:BLQ|BLOQ|低于定量下限|定量下限|LLOQ)[^。；\n]{0,40}"
        r"(替代|代入|排除|剔除|未纳入|不纳入|未参与|不参与|计入|设为|置为|删去|删失|似然|M[1-7]法)"
        r"|(替代|代入|排除|剔除|未纳入|不纳入)[^。；\n]{0,30}"
        r"(?:BLQ|BLOQ|低于定量下限|定量下限|LLOQ)"
        # 记录数与“处理方法未说明”等字样只说明存在此类数据。
        r"|LLOQ\s*/\s*2)"
    ),
    topic_re=_re(r"(BLQ|BLOQ|低于定量下限|定量下限|LLOQ)"),
    checked_scope=(
        "方法章节（数据处理/模型方法）",
        "结果章节",
        "相关表注",
        "同稿附录",
    ),
)

# 缺项二：关键参数的数据来源与估计方法。
# 规则文档案例二：触发原文为将关键参数标为拟合最终值的表格；
# 等义解释含数据来源、估计方法、引文出处等。触发限定在「参数」
# 语境（避免普通数值拟合误触发）。
_GAP_PARAM_SOURCE = GapDefinition(
    gap_id="GAP-PARAM-SOURCE",
    name="关键参数的数据来源与估计方法",
    trigger_re=_re(
        r"(关键(生理|药物)?参数[^。；;！？\n]{0,30}(拟合|估计|估算|取自)"
        r"|(?:拟合|估计|估算)[^。；;！？\n]{0,20}(?:关键)?参数)"
    ),
    explanation_re=_re(
        r"(数据来源|取自|来源(?:于|为)?|文献|引文|参考(?:文献)?出处|估计方法|"
        r"估算方法|出处|library|source|PubSim)",
    ),
    topic_re=_re(r"(参数|拟合|估计|估算)"),
    checked_scope=(
        "模型开发章节",
        "参数表脚注",
        "同稿附录",
        "参考文献",
    ),
    report_types=("pbpk", "mixed"),
)

# 普通虚拟人群说明与有明确儿科生理参数标化的场景分开判断。
_PEDIATRIC_PBPK = GuidelineEntry(
    entry_id="CDE-2023-24-PEDIATRIC-PBPK",
    organization="国家药监局药品审评中心（CDE）",
    title="生理药代动力学模型在儿科人群药物研发中应用的技术指导原则",
    version="2023 年第 24 号通告",
    section="第三章（一）数据来源",
    relevance="文中涉及儿科生理参数的调整，需核对相关参数来源及选用理由。",
    kind=KIND_DOMESTIC, domestic_applicable=True,
    source_ref="https://www.cnpharm.com/upload/resources/file/2023/03/29/134974.pdf#page=6",
)
_CHILD = _re(r"儿童|儿科|婴幼儿|新生儿|青少年|(?<![\d.])(?:[1-9]|1[0-7])\s*岁|paediatric|pediatric")
_PHYSIOLOGICAL = _re(r"酶活性|肝重量|器官(?:成熟度|体积|血流)|体重分布|生理参数|器官发育")
_SCALING = _re(r"外推|标化|缩放|校正|换算|调整|构建|分布|发育")

_GAP_VIRTUAL_POP = GapDefinition(
    gap_id="GAP-VIRTUAL-POP-DATA",
    name="虚拟人群构建的数据来源",
    trigger_re=_re(
        r"(虚拟人群|虚拟受试者|virtual\s*(?:population|subject)|"
        r"外推至.{0,12}(?:儿童|儿科|虚拟人群)|儿童.{0,6}外推)"
    ),
    # 等义解释限定在虚拟人群构建语境：构建/标化所用水准的来源说明。
    # 「关键参数取自文献库」属于参数来源方向，不构成本缺项的解释。
    explanation_re=_re(
        r"(标化.{0,20}(?:数据|来源|出处|取自|来自)"
        r"|构建.{0,20}(?:数据|参数|资料|来源|取自|来自)"
        r"|(?:数据|参数|资料).{0,10}(?:来源|取自|来自).{0,30}(?:标化|构建|虚拟人群|儿童)"
        r"|(?:标化|构建|虚拟人群|儿童).{0,30}(?:数据|参数|资料).{0,10}(?:来源|取自|来自)"
        r"|体重.{0,10}(?:分布|数据).{0,12}(?:来源|取自|来自)"
        r"|酶活性.{0,10}(?:数据|参数)?.{0,6}(?:来源|取自|来自)"
        r"|virtual\s*population.{0,40}(?:data|source))",
    ),
    topic_re=_re(r"(虚拟人群|虚拟受试者|标化|外推|儿童|儿科|构建)"),
    checked_scope=(
        "方法章节（PBPK 方法）",
        "结果章节",
        "相关表注",
        "同稿附录",
        "参考文献",
    ),
    report_types=("ppk", "pbpk", "mixed"),
    international_only=True,
    # 未见儿科系统参数信息时该项仅标作补充提醒。
    domestic_for_check=(
        "CDE-2020-63-POP",
        "CDE-2020-59-MIDD",
    ),
)

# 缺项四：模型版本标注（B02 / 版本适用方向）。
# 方法章节使用模型但未注明版本，而附录存在版本说明且未回指。
# 解释检索限定：附录版本说明（含版本说明/模型版本/PPK-V1.0 形态）
# 且该说明未回指方法章节（「正文所述」类措辞）时，方法章节仍属缺口；
# 附录已覆盖且回指时按「已说明则略过」。判定细节由 AI07 复核。
_GAP_MODEL_VERSION = GapDefinition(
    gap_id="GAP-MODEL-VERSION",
    name="模型版本标注",
    trigger_re=_re(r"(PBPK|PPK|生理药代动力学|群体药代动力学).{0,20}(模型|方法)"),
    explanation_re=_re(
        r"(模型版本说明|版本说明|模型版本|模型\s*[vV]\d+|版本(?:为|号)\s*[:：]?\s*"
        r"(?:PPK|PBPK)|(?:PPK|PBPK)\s*[-–]?V\d)",
    ),
    topic_re=_re(r"(版本|PPK|PBPK|模型)"),
    checked_scope=(
        "方法章节（模型方法）",
        "结果章节",
        "同稿附录（版本说明）",
    ),
    report_types=("pbpk", "mixed", "ppk"),
)

GAP_DEFINITIONS: tuple[GapDefinition, ...] = (
    _GAP_BLQ,
    _GAP_PARAM_SOURCE,
    _GAP_VIRTUAL_POP,
    _GAP_MODEL_VERSION,
)


# ---------------------------------------------------------------------------
# 检索工具
# ---------------------------------------------------------------------------

_METHOD_SECTION_RE = re.compile(r"(方法|method)", re.IGNORECASE)
_RESULT_SECTION_RE = re.compile(r"(结果|result)", re.IGNORECASE)


def _is_searchable(u: TextUnit) -> bool:
    """可供文内方法说明检索的文字和表格。"""
    if re.search(r"(?:参考文献|references)", u.section or "", re.IGNORECASE):
        return False
    return u.kind in (
        KIND_HEADING,
        KIND_PARAGRAPH,
        KIND_TABLE_CAPTION,
        KIND_TABLE_ROW,
        KIND_FOOTNOTE,
        KIND_FIGURE_CAPTION,
    )


def _scope_receipt(doc: DocumentText, definition: GapDefinition) -> list[str]:
    """Distinguish the expected places to check from sections actually identifiable in this file."""
    readable=[u for u in doc.units if not u.unread and _is_searchable(u)]
    headings={u.section for u in readable if u.section and u.kind!=KIND_HEADING}
    scopes=[
        ("方法章节",any(_METHOD_SECTION_RE.search(x) for x in headings)),
        ("结果章节",any(_RESULT_SECTION_RE.search(x) for x in headings)),
        ("表注或脚注",any(u.kind==KIND_FOOTNOTE or re.match(r"^(?:图注|表注|注释|注)[：:]",u.text) for u in readable)),
        ("同稿附录",any(u.is_appendix and u.kind!=KIND_HEADING for u in readable)),
    ]
    if definition is _GAP_PARAM_SOURCE:
        # A methods section may contain no model-development text. Likewise a
        # bare heading or an unread appendix is not evidence of a completed check.
        development = re.compile(r"模型(?:的)?(?:开发|构建|建立|构造)|建模(?:过程|方法)|model\s+(?:development|building)",re.I)
        scopes.insert(1, ("模型开发章节", any(development.search(s) for s in headings)))
    available=[k for k,ok in scopes if ok]
    unavailable=[k for k,ok in scopes if not ok]
    checked=[f"已检索本稿 {len(readable)} 个可读文本及表格单元"]
    if available:
        checked.append("其中识别到"+"、".join(available))
    appendices = list(dict.fromkeys(u.section for u in readable
                                    if u.section and u.is_appendix and u.kind != KIND_HEADING))
    if appendices:
        checked.append("已检索同稿附录中的" + "、".join(appendices[:12]))
    if unavailable:
        checked.append("未单独识别出"+"、".join(unavailable))
    if "参考文献" in definition.checked_scope:
        checked.append("只核对本稿中的来源说明，参考文献目录与外部原文未参与匹配")
    return checked


def _section_label(u: TextUnit) -> str:
    """单元所在章节的可读标签。"""
    sec = u.section or ""
    if not sec:
        return f"第 {u.page} 页"
    return f"「{sec}」节" if len(sec) <= 30 else f"第 {u.page} 页「{sec[:30]}…」"


_BLQ_TOPIC = re.compile(r"BLQ|BLOQ|低于定量下限",re.I)


def _blq_observed(unit: TextUnit, part: str) -> bool:
    if unit.kind in (KIND_HEADING, KIND_TABLE_CAPTION, KIND_FIGURE_CAPTION):
        return False
    if not _BLQ_TOPIC.search(part):
        return False
    if re.search(r"^(?:若|如果|当|假设|假如)|(?:若|如果|假设|假如).{0,16}(?:BLO?Q|低于定量下限)"
                 r"|(?:未(?:发现|出现|观察到|检出|见)|没有|无)(?:任何|一例|例|发生|检出|浓度)?"
                 r"(?:BLO?Q|低于定量下限)|(?:BLO?Q|低于定量下限).{0,12}(?:未出现|未检出|均为零|为零)", part, re.I):
        return False
    if re.search(r"(?:BLO?Q|低于定量下限)[^\d，,；。]{0,12}0(?:\.0+)?(?![.\d])\s*(?:条|例|%|％|份|$)"
                 r"|(?<![\d.])0\s*(?:条|例|份)\s*(?:BLO?Q|低于定量下限)", part, re.I):
        return False
    if re.search(r"[1-9]\d*\s*(?:条|例|份|%|％)", part):
        return True
    if re.search(r"术语|定义|释义|缩写|指的是|是指|表示|指低于|即低于|是低于|同义|假设|计划", part):
        return False
    if unit.kind == KIND_TABLE_ROW:
        return bool(re.search(r"(?<![a-zA-Z\d.])[1-9]\d*(?:,\d{3})*(?:\.\d+)?", part))
    return bool(re.search(r"\d|存在|出现|观察到|记录|发生|检出|占比|观测|测量值|若干|共有|有BLO?Q", part, re.I))


@dataclass
class _ScopedGap:
    obj: dict[str, str]
    triggers: list[TextUnit] = field(default_factory=list)
    related: list[TextUnit] = field(default_factory=list)
    missing: str = ""


def _scope_label(obj: dict[str, str]) -> str:
    return "、".join(obj[k] for k in ("study", "version", "group", "analyte", "stage", "parameter") if k in obj)


def _parameter_trigger(part: str, obj: dict[str, str], is_table: bool) -> bool:
    if re.search(r"初始值|初值|起始值|未拟合|未估计|无需估计|计划|拟进行|拟采用|拟估计", part):
        return False
    if not re.search(r"(?:拟合|估计|估算)(?!的?方法|所用数据|步骤)", part):
        return False
    return bool(_GAP_PARAM_SOURCE.trigger_re.search(part)
                or (obj.get("parameter") and (is_table or re.search(
                    r"拟合(?:的|得到的)?(?:最终)?值|拟合最终|估计值|估算值|估计得到|估算得到", part))))


def _declared_version(doc: DocumentText) -> str:
    """Use a unique manuscript model declaration, never a version in a citation."""
    versions = set()
    for unit in doc.units:
        if unit.unread or not _is_searchable(unit):
            continue
        for part in re.split(r"[。；;\n]", unit.text):
            if (re.search(r"(?:本研究|本项目|本次|本文|本报告).{0,25}(?:模型|PBPK)|模型版本", part, re.I)
                    and not re.search(r"取自|来源|引文|文献|初始值|先前|早期", part)):
                versions.update(obj["version"] for obj in extract_scopes(part) if "version" in obj)
    return next(iter(versions)) if len(versions) == 1 else ""


def _labelled_row(unit: TextUnit, header: TextUnit) -> str:
    """Restore column meanings from the actual non-empty cell coordinates."""
    names = {header.cell_positions[k][1]: v for k, v in header.cells if k in header.cell_positions}
    if not names:
        return unit.text
    labels = []
    for cell, value in unit.cells:
        if cell not in unit.cell_positions or re.fullmatch(r"[-—/]+|NA|N/A", value, re.I):
            continue
        name = names.get(unit.cell_positions[cell][1], "")
        if re.search(r"文献|引文|出处|数据来源|估计方法|估算方法|拟合最终值|BLO?Q|低于定量下限", name, re.I):
            labels.append(f"{name}：{value}")
    return unit.text + "  " + "  ".join(labels) if labels else unit.text


def _scoped_gaps(doc: DocumentText, definition: GapDefinition, notes: list[str]) -> list[_ScopedGap]:
    """Index clauses once, then combine only evidence matching a given object."""
    is_blq = definition is _GAP_BLQ
    gaps: dict[tuple, _ScopedGap] = {}
    evidence = []
    captions = {u.unit_id: u.text for u in doc.units if u.kind == KIND_TABLE_CAPTION and not u.unread}
    headers = {}
    version = "" if is_blq else _declared_version(doc)
    for unit in doc.units:
        if (unit.unread or not _is_searchable(unit) or unit.kind == KIND_HEADING
                or unit.text.lstrip().startswith("#") or re.match(r"^\s*(?:参考文献|references)", unit.text, re.I)):
            continue
        context = unit.section or ""
        text = unit.text
        if is_blq and not unit.table_key and not re.search(r"BLO?Q|定量下限|LLOQ", text + context, re.I):
            continue
        if unit.table_key is not None:
            header = headers.setdefault(unit.table_key, unit)
            if header is unit and unit.cells and re.search(r"参数名称|组别|记录数|估计方法|数据来源|引文", unit.text):
                continue
            if header is not unit and re.search(r"参数|组别|队列|版本|来源|方法|记录数|BLO?Q", header.text, re.I):
                context += " " + header.text
                text = _labelled_row(unit, header)
            context += " " + captions.get(unit.table_caption_id, "")
        if version and not any("version" in obj for obj in extract_scopes(context)):
            context += " " + version
        for part in clauses(text):
            if is_blq:
                fields = {"handling"} if blq_handling(part, context) else set()
                triggered = _blq_observed(unit, part)
                if not fields and not triggered:
                    continue
            else:
                fields = parameter_evidence(part)
                if not fields and not re.search(r"拟合|估算|估计", part):
                    continue
            for obj in extract_scopes(part, context):
                if is_blq:
                    obj.pop("parameter", None)
                else:
                    triggered = _parameter_trigger(part, obj, unit.kind == KIND_TABLE_ROW)
                if fields:
                    evidence.append((unit, part, obj, fields))
                if triggered:
                    gap = gaps.setdefault(tuple(sorted(obj.items())), _ScopedGap(obj))
                    if not gap.triggers or gap.triggers[-1] is not unit:
                        gap.triggers.append(unit)
    pending = []
    for gap in gaps.values():
        needed = {"handling"} if is_blq else {"source", "method"}
        for unit, part, candidate, fields in evidence:
            if not (fields & needed) or not scope_compatible(gap.obj, candidate, part):
                continue
            needed.difference_update(fields)
            gap.related.append(unit)
            if not needed:
                notes.append(f"缺项 {definition.gap_id}（{_scope_label(gap.obj)}{definition.name}）："
                             f"已在 {_section_label(unit)} 找到等义说明（「{unit.text[:60]}」），按规则略过。")
                break
        if needed:
            gap.missing = "both" if len(needed) == 2 else next(iter(needed))
            pending.append(gap)
    return pending


_OBSERVED_GROUP = re.compile(
    r"(?:临床|原|既往|多项|各项|[一两二三四五六七八九十\d]+项)(?:临床)?(?:试验|研究)"
    r"|(?:验证|原始|原|入组|扩展|实测|观察|实际|成人|儿童|随访)队列"
    r"|(?:临床|登记|原始|实测|随访|医院)数据库|注册登记资料|参考人群实测数据"
)
_DEMOGRAPHY = re.compile(r"年龄|体重|性别|身高|体表面积|器官容积|器官体积|血流量|生理参数")
_SYNTHETIC_GROUP = re.compile(r"虚拟(?:人群|受试者|成人|儿童|患者|个体|队列)")


def _population_input(text, section=""):
    """Check an affirmative input-to-population link within a single sentence.

    A demographic list alone, a planned data source or an after-the-fact
    comparison with clinical observations does not identify the inputs.
    """
    # In reports with dedicated population sections the heading can supply
    # the subject and the following sentence the actual sampling attributes.
    if _SYNTHETIC_GROUP.search(section or "") and re.search(r"生成|构建|制备|抽样|来源|建立",section):
        for paragraph in text.splitlines():
            if re.search(r"未(?:按|以|依据|选用|使用|采用)|拟于|后续|尚未|可能|未说明|是否|建议|另行确定",paragraph):
                continue
            basis = re.search(
                r"(?:依据|根据|来自|按|使用|取自|选取|以)(?:各|不同|原)?(?:招募(?:区域|地区|中心)|入组(?:地区|人群)|"
                r"实测队列|研究中心|登记人群|临床队列)[^。；;]{0,18}(?:汇总资料|汇总数据|实际分布|统计资料|登记数据)"
                r"[^。；;]{0,24}(?:分层|划分|建立|构建|抽取|生成|分组)",paragraph)
            if basis:
                procedure = paragraph[basis.start():basis.end()+120]
                if (re.search(r"抽取|抽样|匹配|生成",procedure)
                        and len(set(_DEMOGRAPHY.findall(procedure)))>=2):
                    return True
    for sentence in re.split(r"[。；;！？\n]",text):
        if not _SYNTHETIC_GROUP.search(sentence) or not _DEMOGRAPHY.search(sentence):
            continue
        if re.search(r"未按|未使用|未采用|没有|未能|未依据|并未|不采用|未参考|未提供|来源不详|来源未知|"
                     r"待定|(?<!模)拟(?:按|采用|使用)|计划|后续|将来|未来|尚待|尚未|建议|是否|若按",sentence):
            continue
        origin = _OBSERVED_GROUP.search(sentence)
        action = re.search(r"生成|抽取|抽样|构建|建立|匹配|选取|创建",sentence)
        if not origin or not action:
            continue
        trait = _DEMOGRAPHY.search(sentence)
        start = min(origin.start(),action.start(),trait.start())
        end = max(origin.end(),action.end(),trait.end())
        if end-start>85 or re.search(r"验证模型|进行比较|比较了|参数估算结果|无关",sentence[start:end]):
            continue
        # Require an explicit construction basis, not a link inferred from co-occurrence.
        if (re.search(r"按|根据|依据|使用|以|来自|取自|沿用|参考|从",sentence[max(0,origin.start()-14):origin.start()])
                and not re.search(r"验证|对照|用于评价|用于比较|进行比对|比较",sentence[origin.end():trait.start()])):
            return True
    return False


def _search_explanation(
    doc: DocumentText,
    definition: GapDefinition,
) -> TextUnit | None:
    """在方法、结果、表注和同稿附录中查找等义解释。

    解释单元须含实质内容（非纯章节标题），且同时含缺项主题词
    （如附录表注「以 LLOQ/2 替代」同时含 BLQ 主题），避免无关
    章节的偶然措辞或光秃标题误判为已解释。
    """
    for u in doc.units:
        if not _is_searchable(u):
            continue
        if u.unread:
            continue
        # 纯章节标题不构成解释（标题本身不说明任何内容）。
        # Markdown 标题可能被子块分类为 table_row 等，按文本前缀兜底。
        if u.kind == KIND_HEADING or u.text.lstrip().startswith("#"):
            continue
        # 参考文献中的孤立术语不构成解释（规则：沿用实际适用区域）。
        if re.search(r"(参考文献|references)", u.text, re.IGNORECASE) and (
            not u.section or re.search(r"(参考文献|references)", u.section, re.IGNORECASE)
        ):
            continue
        if re.search(
            r"(?:尚未|未|没有|缺少|待)(?:提供|交代|标注|明确|给出|说明|补充|列出|注明)?"
            r"[^。；\n]{0,8}(?:参数来源|数据来源|估计方法|处理方式|处理方法|版本信息|模型版本)"
            r"|(?:数据来源|估计方法|处理方式|模型版本|参数来源)[^。；\n]{0,12}"
            r"(?:未说明|尚不明确|未提供|未给出|缺失|待补|不详|未知|待定|未注明|未列出)",
            u.text
        ):
            continue
        if definition is _GAP_VIRTUAL_POP and _population_input(u.text,u.section):
            return u
        if definition.explanation_re.search(u.text):
            if definition.topic_re.search(u.text):
                return u
    return None


def _restricted_units(doc: DocumentText) -> list[TextUnit]:
    """不可读单元（关键证据页受限判定用）。"""
    return [u for u in doc.units if u.unread]


# ---------------------------------------------------------------------------
# 依据选择
# ---------------------------------------------------------------------------


@dataclass
class ReferenceSelection:
    """一个缺项的 references 选择结果。"""

    references: list[dict[str, Any]] = field(default_factory=list)
    domestic_considered: list[str] = field(default_factory=list)  # 已核对的国内依据及结论
    time_limitations: list[str] = field(default_factory=list)  # 时间条件限制说明
    excluded: list[str] = field(default_factory=list)  # 被排除的依据及理由


def _select_references(
    definition: GapDefinition,
    ctx: ReportContext,
) -> ReferenceSelection:
    """按国内优先、国际补充的顺序选择依据。

    - 未注明地区：先核对中国 NMPA/CDE 适用依据（含不适用理由留痕），
      再列国际补充。
    - 仅有国际补充依据的方向（international_only）：references 全为
      international，minTier=standard。
    - 保留适用版本与时间条件；不适用或日期未知的依据记入限制说明。
    """
    sel = ReferenceSelection()

    # 缺项主题文本（供条目触发模式匹配）。
    topic = f"{definition.gap_id} {definition.name} {definition.checked_scope}"
    gap_topic = definition.gap_id + " " + definition.name

    def _matches(entry: GuidelineEntry) -> bool:
        if entry.trigger is None:
            return True
        probe = f"{topic} {gap_topic} {definition.trigger_re.pattern}"
        return bool(entry.trigger.search(probe)) or bool(
            entry.trigger.search(definition.name)
        )

    candidates = [e for e in GUIDELINE_TABLE if _matches(e)]
    if ctx.registration_excluded and not ctx.usage_registration:
        candidates = [e for e in candidates if e.entry_id not in {
            "CDE-2020-59-MIDD","FDA-PBPK-2018","EMA-PBPK-2018"}]
    if ctx.region != "EU" or not any(k in ctx.report_types for k in ("pbpk","mixed")):
        candidates = [e for e in candidates if e.organization != "EMA"]
    if ctx.region_explicit and ctx.region != "CN":
        # The NMPA implementation date applies to China. Exclude that
        # applicability rule in other jurisdictions instead of extrapolating.
        local_agency = {"EU":"EMA","US":"FDA","JP":"PMDA"}.get(ctx.region)
        candidates = [e for e in candidates if e.kind == KIND_INTERNATIONAL
                      and (e.organization == local_agency or
                           (e.organization == "ICH" and not e.effective_since))]

    domestic = [e for e in candidates if e.kind == KIND_DOMESTIC]
    international = [e for e in candidates if e.kind == KIND_INTERNATIONAL]

    # 国内依据：先核对适用性并留痕（国内优先流程，S14 核对点）。
    if definition.international_only and definition.domestic_for_check and ctx.region=="CN":
        # 该方向国内无直接适用条目（规则文档/核定建议已说明）：
        # 仍逐一核对并记录，证明「先国内后国际」流程已执行。
        by_id = {e.entry_id: e for e in GUIDELINE_TABLE}
        for eid in definition.domestic_for_check:
            e = by_id.get(eid)
            if e is None:
                continue
            ok, why = _applicable_at(e, ctx)
            note = e.note or "本机规则未匹配到直接条目"
            sel.domestic_considered.append(
                f"{e.organization}《{e.title}》（{e.version}）：{note}"
                + (f"；{why}" if why else "")
            )
            sel.excluded.append(f"{e.title}：国内无直接适用条目")
        applicable_domestic: list[GuidelineEntry] = []
    else:
        applicable_domestic = []
        for e in domestic:
            ok, why = _applicable_at(e, ctx)
            if e.domestic_applicable is False:
                sel.domestic_considered.append(
                    f"{e.title}（{e.version}）：{e.note}，无直接适用条目"
                )
                sel.excluded.append(f"{e.title}：国内无直接适用条目")
                continue
            if not ok:
                sel.domestic_considered.append(f"{e.title}（{e.version}）：{why}")
                sel.excluded.append(f"{e.title}：{why}")
                continue
            applicable_domestic.append(e)

    # 国际补充依据。
    applicable_intl: list[GuidelineEntry] = []
    for e in international:
        ok, why = _applicable_at(e, ctx)
        if not ok:
            sel.time_limitations.append(f"{e.title}（{e.version}）：{why}")
            sel.excluded.append(f"{e.title}：{why}")
            continue
        if why:
            sel.time_limitations.append(f"{e.title}（{e.version}）：{why}")
        applicable_intl.append(e)

    # 排序：国内依据在前，其后国际补充（保持稳定顺序）。
    ordered = applicable_domestic + applicable_intl
    for e in ordered:
        sel.references.append(e.to_reference())

    return sel


# ---------------------------------------------------------------------------
# 检查器
# ---------------------------------------------------------------------------


class GuidelineGapChecker:
    """AI12 专业缺项与指导原则检查器。

    输入：DocumentText（BE05 同版索引或固定样例文本装载）。
    可选：region_hint（明示申报地区）、report_types（AI10 分派结果）。
    输出：CheckResult，findings 为候选（Warning，专业缺项/版本类别，
    minTier 按依据口径），notes 记录已核对范围、国内核对结论、
    时间条件限制与待 TL 核定登记。
    """

    def __init__(
        self,
        *,
        model: ModelConsult | None = None,
        region_hint: str | None = None,
        report_types: tuple[str, ...] | None = None,
    ) -> None:
        self.model = coerce_model(model)
        self.region_hint = region_hint
        self.report_types = report_types
        # 本轮受限登记（关键证据页不可读而未作强制判断的缺项）。
        self._restricted_gaps: list[dict[str, Any]] = []

    def check(self, doc: DocumentText) -> CheckResult:
        findings: list[dict[str, Any]] = []
        notes: list[str] = []
        local_counter = [0]

        ctx = build_report_context(
            doc,
            region_hint=self.region_hint,
            report_types=self.report_types,
        )
        notes.append(
            f"报告上下文：地区={'未注明（默认国内 NMPA/CDE 优先）' if not ctx.region_explicit else ctx.region}"
            f"，注册支持用途={'是' if ctx.usage_registration else '否'}，"
            f"剂量优化用途={'是' if ctx.usage_dose_optimization else '否'}，"
            f"研究开始时间={ctx.study_start or '未知'}，"
            f"撰写日期={ctx.write_date or '未知'}"
        )

        restricted = _restricted_units(doc)
        self._restricted_gaps = []
        if restricted:
            notes.append(
                "受限单元：" + "；".join(
                    f"{_section_label(u)}（{u.unread_note or '不可读'}）" for u in restricted
                )
            )

        for definition in GAP_DEFINITIONS:
            if ctx.report_types == ("general",) and definition is not _GAP_BLQ:
                # No domain classifier was supplied in direct checker calls.
                # A non-clinical report's fitted line is not a PBPK parameter.
                from .ai10_ppk import identify_report_type
                actual = tuple(identify_report_type(doc).report_types)
                if not actual or actual == ("general",):
                    continue
                ctx.report_types = actual
            # 报告类型适配。
            if ctx.report_types and ctx.report_types != ("general",):
                if not any(t in definition.report_types for t in ctx.report_types):
                    continue
            self._check_gap(
                doc, ctx, definition, restricted, findings, local_counter, notes
            )

        # 待 TL 核定登记（占位条目不参与输出）。
        for p in PENDING_TL_REVIEW:
            if ctx.report_types and not any(
                t in p.report_types for t in ctx.report_types
            ):
                continue
            notes.append(
                f"待 TL 核定：{p.gap_id}——{p.topic}。{p.domestic_note}。"
                f"占位登记，不输出。"
            )

        # 内置资料表待核定清单（规则文档未给版本/适用性的条目）。
        for e in GUIDELINE_TABLE:
            flags: list[str] = []
            if "待核定" in e.version or e.version.startswith("待"):
                flags.append("版本待核定")
            if e.domestic_applicable is None and e.kind == KIND_DOMESTIC:
                flags.append("国内适用性待核定")
            if e.note:
                flags.append(e.note)
            if flags:
                notes.append(f"内置资料待核定：{e.entry_id}——{'；'.join(flags)}")

        if not findings and not self._restricted_gaps:
            notes.append("本轮未产生专业缺项候选（附录已解释或未触发）。")

        return CheckResult(
            direction=DIRECTION_AI12,
            findings=findings,
            notes=notes,
            restricted_gaps=list(self._restricted_gaps),
        )

    # -- 单缺项检查 ---------------------------------------------------------

    def _check_gap(
        self,
        doc: DocumentText,
        ctx: ReportContext,
        definition: GapDefinition,
        restricted: list[TextUnit],
        findings: list[dict[str, Any]],
        local_counter: list[int],
        notes: list[str],
    ) -> None:
        """对一个缺项方向执行：触发 → 等义解释检索 → 受限判定 → 报出。"""
        if definition in (_GAP_BLQ, _GAP_PARAM_SOURCE):
            for gap in _scoped_gaps(doc, definition, notes):
                self._report_gap(doc, ctx, definition, restricted, findings, local_counter, notes, gap)
            return
        # 1. 触发原文（作者未预先承诺披露，主动查找）。
        triggers = [
            u for u in doc.units
            if _is_searchable(u) and not u.unread
            and definition.trigger_re.search(u.text)
            and (definition is not _GAP_MODEL_VERSION or (
                u.kind != KIND_HEADING and
                not re.fullmatch(r"[^。！？；;，,\n]{1,78}报告\s*(?:[（(]\s*(?:PPK|PBPK|PopPK)\s*[）)])?",
                                 u.text.strip(),re.I) and
                not re.search(r"(?:未使用|未采用|未建立|不涉及|无需使用|不使用).{0,14}(?:PBPK|PPK|药代动力学)",u.text,re.I)
            ))
        ]
        if not triggers:
            return

        # 2. 方法、结果、表注和同稿附录中的等义解释。
        explanation = _search_explanation(doc, definition)
        if explanation is not None:
            notes.append(
                f"缺项 {definition.gap_id}（{definition.name}）：已在 "
                f"{_section_label(explanation)} 找到等义说明"
                f"（「{explanation.text[:60]}…」），按规则略过。"
            )
            return

        self._report_gap(doc, ctx, definition, restricted, findings, local_counter, notes,
                         _ScopedGap({}, triggers))

    def _report_gap(
        self, doc: DocumentText, ctx: ReportContext, definition: GapDefinition,
        restricted: list[TextUnit], findings: list[dict[str, Any]], local_counter: list[int],
        notes: list[str], gap: _ScopedGap,
    ) -> None:
        triggers = gap.triggers
        # 3. 关键证据页不可读：记受限，不作强制判断。
        # 受限判定：存在不可读单元且其所在章节可能含解释（触发章节
        # 或附录章节）时，仅记受限。
        trigger_sections = {t.section for t in triggers if t.section}
        blocked = [
            u for u in restricted
            if not u.section or u.section in trigger_sections
            or _METHOD_SECTION_RE.search(u.section)
            or _RESULT_SECTION_RE.search(u.section)
            or (u.is_appendix and APPENDIX_HINT_RE.search(definition.gap_id + definition.name))
        ]
        if blocked:
            blocked_desc = "；".join(
                f"{_section_label(u)}（{u.unread_note or '不可读'}）" for u in blocked
            )
            notes.append(
                f"缺项 {definition.gap_id}（{definition.name}）：关键证据页不可读"
                f"（{blocked_desc}），该页可能已作说明，"
                "仅记录受限范围，不列缺项。"
            )
            self._restricted_gaps.append(
                {
                    "gapId": definition.gap_id,
                    "name": definition.name,
                    "restrictedUnits": [
                        {"section": u.section, "page": u.page,
                         "note": u.unread_note or "不可读"}
                        for u in blocked
                    ],
                }
            )
            return

        # 4. 依据选择（国内优先、国际补充）。
        sel = _select_references(definition, ctx)
        if definition is _GAP_VIRTUAL_POP:
            # Only link a domestic paediatric source to an explicit physiological
            # extrapolation. Mentions of children or a paper in references alone
            # do not establish this context.
            specific = next((u for u in triggers if _CHILD.search(u.text)
                             and _PHYSIOLOGICAL.search(u.text)
                             and _SCALING.search(u.text)), None)
            foreign = bool(re.search(r"FDA|EMA|PMDA|\b(?:US|EU|JP)\b", ctx.region, re.I))
            if (specific and not foreign
                    and any(_is_searchable(u) and re.search(r"PBPK|生理药代动力学", u.text, re.I)
                            for u in doc.units)):
                sel.references.insert(0, _PEDIATRIC_PBPK.to_reference())
                sel.domestic_considered = ["已匹配儿科生理参数来源说明的适用场景"]
                triggers = [specific]
            elif not foreign:
                sel.domestic_considered = ["当前内置资料未匹配到本场景的专项条目，适用性请由专家核对"]
            else:
                sel.domestic_considered = []
        if not sel.references:
            notes.append(
                f"缺项 {definition.gap_id}（{definition.name}）：触发原文存在，"
                "但内置资料表无适用依据（或全部被时间条件排除），"
                "记录限制并排除强制判断。"
            )
            if sel.excluded:
                notes.append("  排除留痕：" + "；".join(sel.excluded))
            return

        # 5. 列 Warning（措辞限定在「本文未见说明」）。
        # 专业缺项为待判断的具体疑点，一律 Warning、最低档 standard
        # （规则：仅有国际补充依据最低 standard；缺项判例同为 standard）。
        local_counter[0] += 1
        trigger = triggers[0]
        min_tier = "standard"
        scope_details = _scope_receipt(doc,definition)

        name = {"source": "关键参数的数据来源", "method": "关键参数的估计方法"}.get(gap.missing, definition.name)
        label = _scope_label(gap.obj)
        if label:
            name = f"{label}的{name.removeprefix('关键参数的')}"
        reason_parts = [
            (
                f"本文未见说明：{name}。"
                f"{scope_details[0]}，"
                "未见等义写法或另行说明，实际开展情况留给专家核实。"
            )
        ]
        if definition is _GAP_MODEL_VERSION:
            reason_parts.append(
                "本稿可读内容未标明与本次分析对应的模型版本，请核对。"
            )
        if ctx.region_explicit and ctx.region!="CN":
            reason_parts.append(f"按文内明确的申报地区 {ctx.region} 选择补充依据，具体适用性请核对。")
        elif sel.domestic_considered:
            reason_parts.append(
                "国内依据核对：" + "；".join(sel.domestic_considered)
            )
        if ctx.registration_excluded and not ctx.usage_registration:
            reason_parts.append("稿件明示非注册用途。这里只提示可复核的报告信息缺口，适用范围待专业核对。")
        if sel.time_limitations:
            reason_parts.append(
                "适用时间条件：" + "；".join(sel.time_limitations)
            )

        references = list(sel.references)
        finding = make_finding(
            direction=DIRECTION_AI12,
            local_id=f"AI12-{definition.gap_id}-{local_counter[0]:03d}",
            rule_id=f"AI12-GAP-{definition.gap_id}",
            severity=SEVERITY_WARNING,
            category=CATEGORY_GAP,
            min_tier=min_tier,
            source=trigger.to_source(
                note=f"触发原文：{name}"
            ),
            related=[u.to_source(note="同对象已披露的部分说明") for u in gap.related if u is not trigger]
                    + [u.to_source(note="同对象的重复触发原文") for u in triggers[1:] if gap.missing and u not in gap.related],
            checked_scope=scope_details + (
                [f"国内依据核对记录：{'；'.join(sel.domestic_considered)}"]
                if sel.domestic_considered else []
            ),
            references=references,
            reason="\n".join(reason_parts),
        )
        if gap.missing:
            finding["gapObject"] = {**gap.obj, "missing": gap.missing}
        findings.append(finding)
        notes.append(
            f"缺项 {definition.gap_id}（{definition.name}）：触发于 "
            f"{_section_label(trigger)}，已查范围无等义说明，列 Warning"
            f"（依据 {len(references)} 份：国内 {sum(1 for r in references if r['kind'] == KIND_DOMESTIC)}、"
            f"国际补充 {sum(1 for r in references if r['kind'] == KIND_INTERNATIONAL)}）。"
        )


APPENDIX_HINT_RE = re.compile(r"(虚拟人群|版本|数据来源|参数|BLQ|定量下限)")
