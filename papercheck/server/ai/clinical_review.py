"""Optional report-review skills for clinical pharmacology.

These read-only prompts never inspect a file, select a domain from keywords,
query a website, classify an opinion, grade it or change a stored decision.
"""
from __future__ import annotations

from copy import deepcopy
import json

from .guidance import REFERENCES, references_for

REVISION = "3035"

# Short prompts, complete review cards and listing summaries all derive from
# the same records. Examples are counterfactuals, never manuscript evidence.
_SKILLS = {
    "clinical": {
        "name": "临床试验与临床药理",
        "scope": "用于临床研究的受试者去向、终点定义、暴露与安全性报告，先核对报告类型与分析集。",
        "limit": "按研究用途查证。节选、摘要或未提供的附录只说明核查范围。用药与临床处置由专业人员决定。",
        "example": "摘要入组 118 人，药代分析集 108 人。先查是否有 10 人按预设标准排除。",
        "checks": [
            "从摘要追到研究设计、受试者流程图、分析集定义及附录，区分筛选、入组、随机、给药、完成和可评价人数。",
            "按组别、时期、访视、终点和基线定义核对各表分母。区分人数、事件数、样本数和可用记录数，复算注明来源与舍入。",
            "核实有效性和安全性分析集、主要与次要终点、计划分析与探索分析。检查缺失值、偏离、排除及其影响是否已说明。",
            "区分观测值和模型估计。核对给药记录、采样时点、分析物、给药间隔与暴露量单位，警惕同名列表示不同时间窗。",
            "结合区间、局限和可评价范围核对结论。统计证据不足时审视无差异、等效或绝对安全等措辞。",
        ],
        "counterexamples": [
            "同组 8 人发生 12 次事件可以同时成立。",
            "纳入、完成与可评价人数不同，先查退出与排除，再判断是否矛盾。",
        ],
        "referenceIds": ["NMPA-2019-88","ICH-E3"],
    },
    "ppk": {
        "name": "群体药代动力学（PPK）",
        "scope": "用于 PopPK、群体药代模型及其引用。识别版本、输入数据与结论所依赖的模型。",
        "limit": "区分人次与人数、实测与预测、基础与最终模型。按报告用途评价证据充分性，诊断图的数值应有原始标注。",
        "example": "表中为 CL/F，结论引用 CL。先查给药途径、F 的定义与参数变换，再核对单位和数值。",
        "checks": [
            "按研究和队列分别核对原始、排除与最终建模的受试者人数和浓度记录数。查缺失、低于定量下限（BLQ/BQL）、离群值和排除理由。",
            "查程序变量字典、协变量定义及基准值、参数转换公式与单位。区分 CL 与 CL/F、V 与 V/F、方差与变异系数、RSE 与个体间变异。",
            "区分实测 DV、群体预测 PRED、个体预测 IPRED。查模型编号、固定参数、估计精度、收缩及模型适用人群。",
            "对照诊断图、分层标签和模拟说明。区分拟合优度、VPC、pcVPC、重抽样和外部验证分别支持的论点，核实被宣称完成的评价结果。",
            "核对基础、协变量与最终模型的运行版本、参数表、模拟人群及关键结论。模型重跑或不同版本的数字先查对应关系。",
        ],
        "counterexamples": [
            "108 名受试者有 900 条浓度记录，两个计数的对象不同。",
            "PRED 与 IPRED 为不同预测量。相同曲线或相近参数应先查共同来源与图例。",
        ],
        "referenceIds": ["CDE-2020-63-POP","CDE-2020-59-MIDD","FDA-POP-2022","ICH-M15","NMPA-2026-119-M15"],
    },
    "pbpk": {
        "name": "生理药代动力学（PBPK）",
        "scope": "用于 PBPK 模型构建、评价及外推报告。先确认拟解决的问题、平台与模型版本、目标情境和人群。",
        "limit": "儿科指南仅在儿科应用时考虑。涉及药物相互作用时再核 M12。平台已有评价与本研究药物模型验证分别说明。",
        "example": "摘要称独立验证，实际验证图与参数优化共用同一研究。先核实数据分割和外部验证定义。",
        "checks": [
            "按模型用途核对平台及版本、参数表、假设和来源，区分系统参数、药物参数、实测、引文与拟合值。",
            "对照参数优化、验证和预测所用研究及版本。查独立性、验证指标定义和适用范围，区分同一研究中不同数据子集。",
            "查观测与模拟的对象、单位、时间窗、场景及参照组，核实预测/实测比与实测/预测比的方向，核对图例和表头。",
            "核实关键不确定性、敏感性分析与结论的支持范围，查看模型评价所覆盖的人群、机制和外推边界。",
            "儿科外推另查年龄层、系统参数选用及验证资料。相互作用分析另查受试药、合并用药、对照场景及效应比定义。",
        ],
        "counterexamples": [
            "相同研究编号可包含相互独立的数据集，先查分组说明。",
            "成人研究仅讨论儿科研究前景时，儿科 PBPK 指南的资料清单未必适用。",
        ],
        "referenceIds": ["CDE-2020-59-MIDD","CDE-2023-24-PEDIATRIC-PBPK","FDA-PBPK-2018","EMA-PBPK-2018",
                         "ICH-M12","NMPA-2024-130-M12","ICH-M15","NMPA-2026-119-M15"],
    },
    "er": {
        "name": "暴露与效应关系（E-R）",
        "scope": "用于暴露与有效性、安全性或药效终点的分析。查清暴露来源、统计方法、时间顺序和推论范围。",
        "limit": "区分相关、预测与因果。观察性关联可能受混杂及时间顺序影响，避免将单一相关结果推成因果或处置建议。",
        "example": "将第 12 周的暴露估计用于解释第 4 周已发生的事件，先查估计窗口及是否使用事件发生后的信息。",
        "checks": [
            "沿临床数据集、PK 估计与效应终点的合并流程查实际可评价人群、缺失和排除。核实各亚组或终点分母与关键主键说明。",
            "核对暴露来源及单位，区分单次与稳态、AUC 的积分时窗、Cmax、Ctrough、Cavg,ss，区分观测、预测及个体后验估计。",
            "逐项对照终点名、判定阈值、比较符号、基线、应答方向和访视时点。查暴露窗口是否先于所解释的事件。",
            "查同时影响暴露与结局的混杂因素、剂量调整、早退和时间依赖偏倚。核实未调整、调整后、探索性与验证性结果。",
            "核实模型假设、效应量尺度、参照组、区间和拟合或验证证据。对照曲线支持范围、样本密度和结论中的因果、阈值或平台期表述。",
        ],
        "counterexamples": [
            "第 4 周与第 12 周终点、人群或阈值不同，比例可以不同。",
            "调整前后方向相反时先追查协变量与样本构成。观察性相关只支持相应证据范围。",
        ],
        "referenceIds": ["CDE-2025-29-ER","CDE-2020-63-POP","FDA-ER-2003","ICH-E3"],
    },
}

_HINTS = {
    "clinical": "临床试验核实受试者去向、分析集、人数与事件数、访视、终点、分母及排除。",
    "ppk": "PPK 核实人数与记录数、BLQ、协变量、参数变换、PRED/IPRED、模型版本和诊断。",
    "pbpk": "PBPK 核实参数与平台版本、优化及验证数据独立性、模拟比值方向、敏感性与外推范围。儿科依据限儿科。",
    "er": "E-R 核实暴露定义与时窗、终点阈值、效应方向、混杂及时间先后，区分观察性关联与因果推断。",
}
_PHASES = {
    "main": "先辨报告目的与研究对象。跨章追查的原文编号记入 assessment.focus。",
    "material": "先定位表头、计数单位、工作表与材料版本。按本份佐证的实际内容选用专业方法。",
    "relation": "核实两侧的研究、分析集、时间窗、单位、版本和分母，缺少对应原文先调阅。",
    "synthesis": "追查从摘要、方法、表图与附录到结论的证据。主动找反例及合理解释，核对承诺、遗漏和推断范围。",
    "recheck": "从原疑点及其证据重新核对适用条件、定义和反证，依据不足请说明不确定之处。",
    "chat": "只围绕当前意见和用户问题，先核对本轮原文、对照和必要的反证。专业结论供专家核实。",
}
_INTRO = ("\n按内容选用专业技能，可多选或不用。clinical 临床药理，ppk 群体药代，"
          "pbpk 生理药代，er 暴露与效应。其他文稿按自身领域审阅。")
_MISSING = ("专业缺项须引触发原文及适用依据，查正文、附录和已授权佐证的同义说明与反证。"
            "checkedScope 列实际范围，材料不全用 uncertain 说明缺口。")
_REGION = ("地区未明优先中国 NMPA、CDE。核实用途、日期和人群。仅有国际依据的额外意见标明国际补充，"
           "给 Warning、standard。避免动机定性或治疗建议。")
_REQUEST = ('需细则时根层写 skillRequests，例如 [{"targetId":"本批目标编号","skills":["ppk"]}]。'
            '收到 skillResults 再核对应目标。')
_SELECTION = ("实际采用的小写编号写入 assessment.clinicalSkills。"
              "单条专业意见须注明实际使用的 skillIds 数组。内置依据用 referenceIds，未核实的来源留空。")
_CLOCKS = ("儿科 PBPK 条目限相应人群。M12 限药物相互作用，境内看试验记录起点 2024-10-29。"
           "M15 在境内适用于 2027-06-08 起开始的相关研究，日期不明先按国际补充。")
_CHAT_SCOPE = ("区分报告中的事实、专业解释和证据缺口。缺少信息时说明应核对哪些材料。"
               "地区未明优先中国 NMPA、CDE，国际依据标明补充性质。仅讨论报告，避免处置建议。")


def selected_skills(raw):
    """Keep only explicit, recognized model selections in first-use order."""
    if not isinstance(raw, (list, tuple)):
        return []
    return list(dict.fromkeys(k for k in raw if isinstance(k, str) and k in _SKILLS))


def catalog():
    """Author-facing descriptions and complete bibliographic records."""
    return [dict(deepcopy(row), id=key, group="clinical", directions=["semantic"], references=references_for(row["referenceIds"]))
            for key, row in _SKILLS.items()]


def _encoded_size(obj):
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode())


def _line(ref):
    row = REFERENCES[ref]
    return f"{ref} {row['label']} {row['title']} {row['version']} {row['section']}。{row['relevance']}"


def _wire(key, level):
    row = _SKILLS[key]
    value = dict(id=key, name=row["name"], scope=row["scope"], limit=row["limit"])
    if level == 0:
        return dict(value, checks=[_HINTS[key]], referenceIds=[], sourceNotes=[])
    chosen = row["referenceIds"] if level>=3 else row["referenceIds"][:1]
    value.update(referenceIds=list(chosen), sourceNotes=[_line(k) for k in chosen])
    if level >= 2:
        value.update(checks=list(row["checks"]), example=row["example"], counterexamples=list(row["counterexamples"]))
    else:
        value.update(checks=[_HINTS[key]], example=row["example"], counterexamples=[row["counterexamples"][0]])
    return value


def skill_cards(ids, *, budget=6000):
    """Include all requested cards or none. Never cut off a rule or a caveat."""
    chosen = selected_skills(ids)
    if (type(budget) is not int or budget <= 0 or not chosen
            or not all(isinstance(k,str) and k in _SKILLS for k in ids)):
        return []
    cards = [_wire(k, 0) for k in chosen]
    if _encoded_size(cards)>budget:
        return []
    # Give every selected discipline a chance to supply its own domestic
    # source and checks before spending budget on further references.
    for level in (1,2,3):
        for i,k in enumerate(chosen):
            item = _wire(k, level)
            if _encoded_size([*cards[:i],item,*cards[i+1:]])<=budget:
                cards[i] = item
    return cards


def prompt_for(stage, *, budget, selected=()):
    """Build deterministic instructions with a UTF-8 byte cap for a review stage."""
    if type(budget) is not int or budget < 500 or not isinstance(stage,str) or stage not in _PHASES:
        return ""
    chosen = selected_skills(selected)
    parts = []
    remaining = budget
    def add(value):
        nonlocal remaining
        cost = len(value.encode())
        if cost <= remaining:
            parts.append(value)
            remaining -= cost
            return True
        return False
    chat = stage == "chat"
    if chat:
        add("\n"+_PHASES[stage])
        add(_CHAT_SCOPE)
    else:
        add(_INTRO)
        add(_SELECTION)
        add(_REQUEST)
        add(_PHASES[stage])
        add(_REGION)
        add(_MISSING)
    relevant = chosen or ([] if chat else list(_HINTS))
    if chosen:
        add("请重新确认上轮选用方法的适用性。")
    for key in relevant:
        add("\n"+_HINTS[key])
    if stage in ("synthesis","recheck") or (chat and set(chosen).intersection({"ppk","pbpk"})):
        add(_CLOCKS)
    if stage in ("synthesis","recheck") or chosen:
        keys = list(dict.fromkeys(ref for key in relevant for ref in _SKILLS[key]["referenceIds"]))
        first = list(dict.fromkeys(_SKILLS[key]["referenceIds"][0] for key in relevant))
        if not chat and stage in ("synthesis","recheck"):
            # Preserve each discipline's primary source before fitting deeper
            # detail. An ER source must not be crowded out by the PPK annex.
            for ref in first:
                if add("\n"+_line(ref)):
                    keys.remove(ref)
        for i in range(5):
            for key in relevant:
                item = _SKILLS[key]
                if i < len(item["checks"]):
                    title = item["name"] if chat else key
                    add(f"\n{title} · {item['checks'][i]}")
        for key in relevant:
            title = _SKILLS[key]["name"] if chat else key
            add(f"\n{title} 示例 · {_SKILLS[key]['example']}")
        if not chat:
            for ref in keys:
                add("\n"+_line(ref))
    return "".join(parts)
