"""AI16. Check clinical inferences against the words and cells of one report.

Require a local premise and claim, explicit endpoint roles, or a direct
table citation. No p-value cutoffs, clinical thresholds or external data
are inferred.
"""
from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
from decimal import Decimal
import re

from .ai04_numeric import ParsedTable
from .findings import CheckResult, SEVERITY_ERROR, SEVERITY_WARNING, make_finding, make_source
from .units import DocumentText, KIND_PARAGRAPH, TextUnit


@dataclass(frozen=True)
class _Piece:
    unit: TextUnit
    text: str
    start: int

    def source(self, note: str) -> dict:
        return {**self.unit.to_source(excerpt=self.text, note=note), "offset": self.start}


def _add(result, rule, category, source, related, reason, *, severity=SEVERITY_WARNING):
    result.findings.append(make_finding(
        direction="AI16", local_id=f"AI16-{len(result.findings) + 1:04d}",
        rule_id=f"AI16-{rule}", severity=severity, min_tier="standard",
        category=category, source=source, related=related, reason=reason,
    ))


_BACKGROUND = re.compile(
    r"参考文献|文献综述|研究背景|既往研究|背景资料|引言|示例|举例|references|bibliography|background", re.I,
)
_NON_ASSERTION = re.compile(
    r"[“”‘’「」『』\"？?]|[\[［【]\s*\d|等(?:人)?报道|既往|外部研究|前人|文献|引自|引用|举例|例如|示例|反例|"
    r"教科书|误以为|误认为|错误|有误|不妥|不当|不严谨|不恰当|不成立|商榷|谨慎|存疑|有争议|"
    r"若|假设|假如|如果|能否|是否|尚待|尚需|有待|仍需|拟(?:于|将|用|以|在|开展)|"
    r"不(?:足|能|宜|应|可|代表|意味|支持|等于|表明|说明|证明|认为|提示|构成|确定|存在|具备)|"
    r"未(?:能|证实|证明|确证|显示|发现因果|支持|认定|表明|获|得到|被|必)|并非|无法|难以|"
    r"没有(?:得到|获|被|证实|证明|得出)|尚难|缺乏证据|无从|无(?:事实|充分|可靠)?依据|"
    r"\bet\s+al\b|\b(?:if|whether|may|might|could|cannot|should|previously|unlikely)\b", re.I,
)
_SCOPE = re.compile(
    r"(?:试验|研究|队列|亚组|场景|情景|阶段|中心|方案|制剂|药物)\s*(?:编号\s*)?"
    r"(?:[甲乙丙丁一二三四五六七八九十]|[A-Z]{1,10}[-_]\d+|[A-Z](?![A-Z0-9])|[A-Z0-9]*\d(?:[-_][A-Z0-9]+)*)"
    r"|(?:[甲乙丙丁]|(?<![A-Za-z])[A-Z](?:[-_]?\d+)?|\d+)\s*(?:组|研究|试验|队列)"
    r"|(?:[ⅠⅡⅢⅣ]|I{1,3}|IV|一|二|三|四|[1-4])期|(?:第\s*)?\d+\s*(?:周期|周|天|日|个月|小时|次?访视)"
    r"|(?:week|day|visit|访视|周期)\s*\d+|(?<![A-Za-z])(?:FAS|PPS|ITT|mITT|NCT\d+|CTR\d+|[DWV]\d+)(?![A-Za-z])"
    r"|基线|给药后\s*\d+(?:\.\d+)?\s*(?:h|min)|治疗前|治疗后|筛选期|随访期"
    r"|成人|儿童|儿科|老年|青少年|健康|患者|男性|女性|孕妇|肝功能不全|肾功能不全"
    r"|高剂量|中剂量|低剂量|餐后|空腹|单次给药|多次给药|稳态|口服|静脉"
    r"|\d+(?:\.\d+)?\s*(?:mg|μg|ug)(?:/kg)?(?![A-Za-z/·*∙⋅])", re.I,
)
_METRIC = re.compile(
    r"(?<![A-Za-z])(?:AUC(?:0[-–](?:t|inf|∞|\d+))?|Cmax|Cmin|Tmax|ORR|PFS|OS|DCR|DOR|HbA1c)"
    r"(?![A-Za-z0-9])", re.I,
)


def _scope(text):
    return frozenset(re.sub(r"\s+", "", token).casefold() for token in _SCOPE.findall(text))


def _same_subject(left, right):
    # A conclusion may refer back to its subject implicitly. A newly named
    # population, study, visit or metric can belong to another comparison.
    scope = _scope(left)
    if not scope:
        right = re.sub(r"患者(?=实际(?:观察|观测|测得|实测))", "", right)
    if not _scope(right).issubset(scope):
        return False
    a = {m.casefold() for m in _METRIC.findall(left)}
    b = {m.casefold() for m in _METRIC.findall(right)}
    return not a or not b or a == b


_LINK = re.compile(
    r"因此|由此|据此|所以|故而?|从而|这(?:一结果)?(?:表明|说明|证明|证实)|足以|即可|可直接|"
    r"可(?:判定|得出|认为|认定|证明|证实|确证)|说明|证明|证实|确证|表明|判定|"
    r"视为|当作|记为|列为|即为|作为|等同于|\b(?:therefore|thus|hence|proves?|establishes?)\b", re.I,
)
_HEDGE = re.compile(
    r"或许|可能|推测|推断|倾向|趋势|仅提示|提示|有望|尚未|仍待|有必要|需(?:要)?(?:验证|检验|研究)|"
    r"考虑|建议|进一步|待核|暂定|拟议|不具|未达|不达|尚无|未见|无证据|不作|排除|"
    r"\b(?:no|not|suggests?|potential|likely|appears?|requires?)\b", re.I,
)
_FORMAL = re.compile(
    r"界值|界限|等效区间|接受范围|等效范围|置信区间|可信区间|双单侧|两个单侧|单侧检验|"
    r"(?:等效|非劣)(?:效)?性?(?:检验|设计|试验|标准|判据|假设)|TOST|\bCI\b|margin|confidence interval", re.I,
)
# Only remove an expressly *absent* margin or analysis from the formal-
# evidence filter. A second, positive margin, TOST or interval still counts.
_MARGIN = r"(?:生物)?(?:等效性?|非劣(?:效性?|性))\s*(?:的)?(?:界值|界限|区间|范围)"
_NO_MARGIN = re.compile(
    rf"(?:没有|并未|未曾|未|不曾)(?:在方案中)?(?:预先|事先|提前)?"
    rf"(?:预设|指定|设定|规定|设置|给出|明确|确定|制定|设)\s*(?:任何|相应的?)?\s*{_MARGIN}"
    rf"|{_MARGIN}(?:在方案中)?(?:并未|未曾|未|没有)(?:预先|事先)?(?:预设|指定|设定|规定|设置|确定|明确)"
    rf"|(?:未|没有|并未)(?:实施|开展|进行|采用)(?:正式的?)?(?:等效性?|非劣效性?)检验"
)
_FAILED_SUPERIORITY = re.compile(
    r"(?:优效性?(?:检验|分析|比较)(?:结果)?(?:不显著|失败|未通过|未达(?:到)?(?:统计学)?显著性?)"
    r"|优效性(?:目标|检验)?未(?:达标|达到预设标准|达到预设目标|获证实)"
    r"|(?:未能|未|没有)(?:证实|证明|显示)(?:治疗的?|试验组的?)?优效性|未达(?:到)?优效性(?:标准|目标))"
)
_MULTIPLICITY = re.compile(r"多重性|多重比较|层级检验|序贯检验|门控|multiplicity", re.I)
_ADDITIONAL_ANALYSIS = re.compile(
    r"调整(?:后|过的)?P值|校正后|"
    r"确证性(?:试验|研究|分析|证据)|独立(?:数据|研究|队列|样本|验证)|因果推断|"
    r"工具变量|孟德尔随机|目标试验|敏感性分析|"
    r"结合|综合|另据|另有|另行|此外|同时|对照验证|实际采集|经验证|"
    r"adjusted|independent(?:ly)?", re.I,
)


@dataclass(frozen=True)
class _Inference:
    code: str
    premise: re.Pattern
    claim: re.Pattern
    reason: str


_RULES = (
    _Inference(
        "NONSIG-EQUIVALENCE",
        re.compile(
            r"(?:差异|差别)(?:均)?(?:无|没有|未达|未达到|不具(?:有)?)(?:统计学)?显著(?:性)?(?:意义)?|"
            r"(?:无|没有|未见|未发现|未观察到)(?:统计学)?显著(?:性)?(?:的)?(?:差异|差别)|"
            r"(?:无|没有|未见|不具(?:有)?|未达(?:到)?)统计学意义|(?:无|未见|未发现)统计学差异|"
            rf"(?:差异|差别)(?:均)?不显著|{_FAILED_SUPERIORITY.pattern}|no (?:statistically )?significant difference|"
            r"difference (?:was |is )?not (?:statistically )?significant", re.I,
        ),
        re.compile(
            r"等效(?:性)?(?!检验|研究|试验|范围|界限|界值|评价|标准|设计)|非劣(?:效性?|性)|[非不]劣于|"
            r"\b(?:equivalent|equivalence|non[- ]?inferior(?:ity)?)\b", re.I,
        ),
        "前文报告差异未达统计学显著，后文据此作出等效或非劣效判断。请核对预设界值、效应量区间及相应检验的结果。",
    ),
    _Inference(
        "ASSOCIATION-CAUSAL",
        re.compile(
            r"相关性分析|相关分析|相关系数|(?:显著|高度|密切|正|负|线性|存在|呈|具有)(?:的)?(?:相关|关联)|"
            r"与[^，,。；]{1,24}(?:相关|关联)|\b(?:correlated|associated) with\b", re.I,
        ),
        re.compile(
            r"导致|引起|引发|造成|致使|因果(?:关系|效应|联系)|是.{1,20}的(?:直接)?原因|"
            r"\b(?:causes?|caused|causation|causal relationship)\b", re.I,
        ),
        "前文给出相关或关联结果，后文据此认定了因果关系。请核对研究设计、时间先后、混杂因素处理和其他支持证据。",
    ),
    _Inference(
        "EXPLORATORY-CONFIRM",
        re.compile(
            r"探索性(?:的)?(?:亚组|子组|事后)?(?:分析|研究|试验|结果|终点)|事后(?:亚组)?分析|"
            r"\b(?:exploratory|post[- ]hoc) (?:subgroup )?(?:analysis|analyses|study|trial)\b", re.I,
        ),
        re.compile(
            r"(?:确证|证实|证明|确认|确定|明确).{0,38}(?:有效|疗效|获益|安全|优效|优于|改善|降低|减少|延长|显著)|"
            r"(?:疗效|获益|有效性|安全性).{0,10}(?:确切|确立|确定|已获证实|得到证实|得到确证)|"
            r"(?:有效性|疗效|安全性)的?确证性结论|\b(?:proves?|establishes?|confirms?)\b.{0,45}"
            r"\b(?:efficacy|effective|benefit|safe|safety)\b", re.I,
        ),
        "前文将分析标为探索性或事后分析，后文给出了确证性判断。请核对预设假设、检验顺序和支持这一结论的独立证据。",
    ),
    _Inference(
        "PREDICTION-OBSERVED",
        re.compile(
            r"(?:模型|PBPK|PPK|PopPK)(?:的|分析|模拟|模拟结果|模型)?\s*(?:预测|模拟)|"
            r"虚拟(?:人群|受试者)|模拟(?:数据|结果|值)|模型输出|model[- ]predicted", re.I,
        ),
        re.compile(
            r"(?:实际|临床|人体|受试者|患者)(?:中|已|上|的|实际)?(?:观察|观测|测得|测定|实测)|"
            r"实测值|观测值|实测数据|观测数据|(?:clinically )?observed (?:data|values?)", re.I,
        ),
        "前文给出模型预测或模拟结果，后文将其写成实际观测。请核对受试者、采样记录及对应的实测来源，并标明预测结果的用途。",
    ),
)


def _design_evidence(history, premise):
    """Retain an explicit negative design statement and its original anchor."""
    for piece in reversed(history):
        if piece is premise:
            continue
        if (_NON_ASSERTION.search(piece.text) or not re.search(r"优效|等效|非劣|检验", piece.text)
                or re.search(r"另一项|另外|其他研究|另有|另行", piece.text)):
            break
        if _NO_MARGIN.search(piece.text):
            return piece
    return None


def _check_inference(premise: _Piece, conclusion: _Piece, rule: _Inference, result, context, history):
    left, right = premise.text, conclusion.text
    is_equivalence = rule.code == "NONSIG-EQUIVALENCE"
    assertion = _FAILED_SUPERIORITY.sub("", left) if is_equivalence else left
    if (not rule.claim.search(right) or _HEDGE.search(right)
            or _NON_ASSERTION.search(assertion) or _NON_ASSERTION.search(right)
            or _ADDITIONAL_ANALYSIS.search(left + right) or not _same_subject(left, right)):
        return
    if rule.code in ("NONSIG-EQUIVALENCE", "EXPLORATORY-CONFIRM") and _MULTIPLICITY.search(context):
        return
    related = [premise.source("文中列出的依据")]
    reason = rule.reason
    if is_equivalence:
        if (_FORMAL.search(_NO_MARGIN.sub("", context))
                or re.search(r"不等效|未等效|无等效|进行|开展|采用|拟定|设计|"
                             r"未(?:就|作|做|将|认定|确认|得出|判定|评价|评估|推断)|尚不|不对|暂不|不主张|不声称|不下结论|"
                             r"未有依据|缺(?:少|乏)依据|仍须|待确认|进一步验证|有待确认", right)
                or re.search(r"相关系数|交互作用|基线|组内|偏倚", left)):
            return
        design = _design_evidence(history, premise)
        if design and not _NO_MARGIN.search(left):
            design_scope, compared_scope = _scope(design.text), _scope(left + right)
            if (_FORMAL.search(_NO_MARGIN.sub("", design.text))
                    or (design_scope and compared_scope and not design_scope.issubset(compared_scope)
                        and not compared_scope.issubset(design_scope))):
                return
            related.append(design.source("文中明确说明的设计或检验限制"))
        if _FAILED_SUPERIORITY.search(left) or design or _NO_MARGIN.search(left):
            reason = ("文中依据优效性未获证实或差异未达统计学显著，进一步判定等效或非劣效。"
                      "请核对比较目的、预设界值和对应的区间或检验依据。")
    elif rule.code == "ASSOCIATION-CAUSAL":
        if re.search(r"无(?:显著)?(?:相关|关联)|未见|无因果|因果(?:关系|效应)分析|唯一(?:原因|因素)|"
                     r"随机(?:分配|分组|对照|化)|randomi[sz]ed", left + right, re.I):
            return
        if re.search(r"评估|评价|探索|待确认|分析其|考察|核实|研究其|讨论|检验|理清|厘清|有待|尚待|探讨", right):
            return
    elif rule.code == "PREDICTION-OBSERVED":
        if (not re.search(r"药|临床|受试者|患者|人体|暴露|浓度|P(?:B|op)?PK|AUC|Cmax|Cmin|Tmax", left + right, re.I)
                or re.search(r"比较|比对|对比|验证|相符|一致|吻合|接近|相近|偏差|偏倚|误差|残差|拟合|重现|"
                             r"替代|参考|估计|校准|近似|比值|来源于|符合|检验|覆盖|准确|校验|相关性", right)
                or re.search(r"实测|观测值|观察到|测得|实采", left)):
            return
    category = "结论与明细" if rule.code == "PREDICTION-OBSERVED" else "论证跳跃"
    _add(result, rule.code, category, conclusion.source("待核结论"), related, reason)


def _inferences(part: _Piece, previous: _Piece | None, result, adjacent, history):
    """Bind a conclusion to a premise locally. Never scan arbitrary pairs."""
    text = part.text
    link = _LINK.search(text)
    if not link or _NON_ASSERTION.search(_FAILED_SUPERIORITY.sub("", text)):
        return
    # Include the immediately surrounding prose when checking for a formal
    # equivalence analysis across sentence or semicolon breaks.
    context = (part.unit.section or "") + part.unit.text[max(0, part.start - 140):part.start + len(text) + 140]
    before, after = adjacent
    if part.start < 140:
        context += before
    if len(part.unit.text) - part.start - len(text) < 140:
        context += after
    if previous and link.start() == 0:
        for rule in _RULES:
            if rule.premise.search(previous.text):
                _check_inference(previous, part, rule, result, context, history)
        return
    for rule in _RULES:
        match = rule.premise.search(text)
        if not match:
            continue
        pivot = _LINK.search(text, match.end())
        if not pivot:
            continue
        left = _Piece(part.unit, text[:pivot.start()].rstrip("，, \t"), part.start)
        right = _Piece(part.unit, text[pivot.start():], part.start + pivot.start())
        _check_inference(left, right, rule, result, context, history)


# These four assertions carry their own explicit scope ("all patients",
# "entirely due to treatment", etc.). The immediately preceding observation
# can supply the evidence even without an opening 因此 in the conclusion.
_EVENT = r"(?:严重(?:的)?不良(?:事件|反应)|(?<![A-Za-z])SAEs?(?![A-Za-z]))"
_ZERO_EVENT = re.compile(
    rf"(?:未(?:曾)?(?:观察到|监测到|发现|见|记录到?|报告|发生|出现)|没有(?:发生|出现|观察到)?|无)"
    rf"\s*(?:任何|一例|1例|与药物相关的)?\s*{_EVENT}"
    rf"|{_EVENT}\s*(?:发生率|发生人数|发生例数|例数)?\s*(?:为|共|[:：])?\s*(?:零|0(?:\.0+)?)(?![\d.])"
    rf"\s*(?:例|人|件|次|[%％]|[/／]|$)|(?:0|零)\s*例\s*{_EVENT}", re.I,
)
_ENROLLED = re.compile(
    r"(?<![\d.])(?:[1-9]\d{0,6})\s*(?:例|名|人)|(?:[nN]\s*[=＝]|0\s*[/／])\s*[1-9]\d{0,6}|小样本",
)
_ALL_SAFE = re.compile(
    r"(?:绝对|完全|百分之百|100\s*[%％])(?:是)?安全|毫无(?:任何)?风险|(?:无|没有|不存在)任何(?:用药|安全)?风险|"
    r"零风险|风险(?:均)?为(?:零|0)(?![\d.])|绝无(?:任何)?(?:风险|不良反应)",
)
_UNCONTROLLED = re.compile(
    r"单臂|单组(?:研究|试验|设计|前后)|(?:未设(?:置|立)?|没有|无|缺少|缺乏)(?:同期|平行)?对照(?:组)?",
)
_ATTRIBUTION = re.compile(
    r"(?:完全|全部|全都|仅仅?|纯粹|只能|均只)(?:可|能)?(?:归因于|源于|来自|由|因|得益于|归功于)"
    r"|(?:唯一|仅有)(?:的)?(?:原因|因素|解释)|(?:唯一|仅有)的?作用",
)
_THERAPY = r"(?:治疗|用药|干预|给药|药物|研究药|试验药|本品|该药)"
_TREATMENT_CAUSE = re.compile(
    rf"(?:归因于|源于|来自|由|因|得益于|归功于)[^，,]{{0,12}}{_THERAPY}"
    rf"|{_THERAPY}[^，,]{{0,22}}(?:唯一|仅有)(?:的)?(?:原因|因素|解释)"
    rf"|(?:唯一|仅有)(?:的)?(?:原因|因素|解释)[^，,]{{0,10}}{_THERAPY}",
)
_ADULT = re.compile(r"健康成年(?:人|受试者|志愿者)|健康成人|成年(?:人)?健康(?:受试者|志愿者)|成人健康(?:受试者|志愿者)")
_CHILD = re.compile(r"儿童|儿科|患儿|未成年|婴幼儿|新生儿")
_DIRECT_USE = re.compile(
    r"直接(?:采用|使用|应用|沿用|套用|照用|照搬|给予|适用|推广|外推)|(?:完全|同样|普遍)适用|"
    r"无需(?:任何)?(?:调整|换算|改变|验证)|照搬|可(?:以)?(?:沿用|采用|使用)(?:与成人)?(?:相同|同一|成人)",
)
_SAME_PARTICIPANTS = re.compile(
    r"(?:同一(?:批|组|群|名)?|相同(?:一批)?|原(?:有|先)?)的?(?:建模|拟合|训练|开发模型的)?"
    r"(?:受试者|患者|个体|志愿者|病例)|(?:受试者|患者|个体)(?:完全)?(?:相同|重叠|一致)|"
    r"复用(?:了)?(?:建模|拟合|训练)(?:受试者|人群|个体)",
)
_EXTERNAL = re.compile(r"独立(?:的)?外部(?:数据)?验证|外部独立验证|外部验证(?:数据|集|队列)?(?:完全)?独立")
_FIT = re.compile(r"建模|拟合|模型(?:开发|训练|构建|建立)|训练|开发模型")
_REUSE_EXCEPTIONS = re.compile(
    r"拆分|划分|分割|切分|分开|分离|留出|分别抽取|不同(?:的)?(?:数据|队列|受试者|患者|个体|批次|时段|时间|人群)|"
    r"未参与|未(?:曾)?用于|未纳入|未使用|无交集|不重叠|不相同|不一致|各自独立|重复采样|"
    r"内部验证|交叉验证|时间外推|后续访视|独立留样|另(?:行|一|外|有|用|选|取|从|采|设|据)|"
    r"新队列|新数据|新一批|其他(?:患者|个体|受试者|队列)|新招募",
)
_LOCAL_CLAIMS = (
    _Inference("ZERO-EVENT-SAFETY", _ZERO_EVENT, _ALL_SAFE,
               "文中给出的样本未观察到严重不良事件，结论延伸到绝对安全或零风险。"
               "请核对样本量、观察时长和适用人群，区分本次观察与总体风险。"),
    _Inference("SINGLE-ARM-CAUSAL", _UNCONTROLLED, _ATTRIBUTION,
               "研究采用单臂或无对照设计，结论将观察到的变化完全归因于治疗。"
               "请核对比较依据，以及自然病程、合并治疗等其他可能的解释。"),
    _Inference("PEDIATRIC-EXTRAPOLATION", _ADULT, _DIRECT_USE,
               "文中将模型依据限定在健康成人，随后断言可直接用于儿童。"
               "请核对目标年龄、发育相关参数和支持外推的模型评价资料。"),
    _Inference("VALIDATION-REUSE", _SAME_PARTICIPANTS, _EXTERNAL,
               "文中说明拟合与验证涉及同一批受试者，随后将验证称为独立外部验证。"
               "请核对建模和验证数据的来源、受试者划分以及验证方式。"),
)
_LOCAL_CUE = re.compile(r"安全|风险|绝无|归因|唯一|仅有|完全|全部|全都|仅|纯粹|只能|直接|适用|无需|照搬|沿用|采用|使用|验证")
_LOCAL_NEGATIVE = re.compile(
    r"尚未|未(?:曾|进行|完成|通过|开展|实施|验证|认定|达到|将|作出|进行过)|暂未|并不|不是|不可|"
    r"未必|不适用|没有(?:开展|进行|通过|完成)|不再|不建议|不支持|不应|尚无|无从|"
    r"缺[乏少](?:可靠|充分)?(?:依据|支持|证据)|无依据|质疑|尚不明确|仍不明确|不充分|依据有限|"
    r"有待|计划|拟于|拟将|预计|将(?:在|开展|进行|尝试)|未来|探索|待验证|仅供|假说|需要|需另|"
    r"其他研究|另一(?:个|项|组|种|批)?(?:研究|试验|队列|药物|数据|模型)|在别的",
)
_LOCAL_SCOPE = re.compile(
    r"(?:项目|模型(?:版本)?|药品|产品|组别|试验药)\s*(?:[甲乙丙丁]|\d+(?:\.\d+)?|[a-z](?:[-_]?\d+)?(?![a-z]))", re.I,
)


def _local_scope(text, ignore):
    return (_scope(text) - ignore) | {
        re.sub(r"\s+", "", token).casefold() for token in _LOCAL_SCOPE.findall(text)
    }


def _local_support(rule, left, right):
    """Require a positive assertion about the same named study or cohort."""
    if (_NON_ASSERTION.search(left) or _NON_ASSERTION.search(right.replace("不存在任何风险", ""))
            or _HEDGE.search(right) or _LOCAL_NEGATIVE.search(left + right)):
        return False
    ignore = {"基线"}
    if rule.code == "ZERO-EVENT-SAFETY":
        if not (_ENROLLED.search(_ZERO_EVENT.sub("", left)) or re.search(r"0\s*[/／]\s*[1-9]\d*", left)):
            return False
        if re.search(r"增加|增多|升高|差异|趋向|资料|数据缺失|无法收集|未收集", left):
            return False
        if not re.search(r"所有|任何人|每位|每一|人人|任何患者|所有人群|全人群|本品|该药|药物|治疗方案|用药", right):
            return False
        if _ENROLLED.search(right) or re.search(r"本组|入组|纳入|本次观察|研究期间|在本研究|样本中|本队列", right):
            return False
        ignore.add("患者")
    elif rule.code == "SINGLE-ARM-CAUSAL":
        if (not re.search(r"研究|试验|设计|项目|对照组|患者|受试者", left)
                or not _TREATMENT_CAUSE.search(right)
                or not re.search(r"改善|变化|降低|下降|升高|缓解|疗效|获益|好转|减轻|提高|增加|减少|延长|差异|缩短", left + right)
                or re.search(r"非单臂|外部对照|历史对照|随机对照|对照队列|合成对照|匹配对照|其他原因|自然病程|可能性", left + right)):
            return False
    elif rule.code == "PEDIATRIC-EXTRAPOLATION":
        if (not re.search(r"模型|建模|拟合|PBPK|PPK|PopPK", left, re.I)
                or not re.search(r"仅|只|限于|限为|均为|全部|全为|完全基于", left)
                or _CHILD.search(left) or not _CHILD.search(right)
                or not re.search(r"给药|方案|用药|剂量|剂型|模型|治疗", right)
                or re.search(r"儿童研究|儿童数据|儿童试验|儿科数据|独立验证|外部验证|验证后|优化后|校正后|调整后|标化后|经验证|"
                             r"发育|成熟度|桥接|体重校正|模拟试验|模拟研究|研究假设|后续研究|用于模拟", right)):
            return False
        ignore.update(("儿童", "儿科", "患者", "健康", "成人"))
    else:
        if (not _FIT.search(left) or "验证" not in left
                or not re.search(r"通过|已(?:经)?(?:完成|进行|开展|实施)|属于|作为|认定|构成|验证(?:已)?(?:成功|完成|通过)|确为", right)
                or _REUSE_EXCEPTIONS.search(left + right)):
            return False
    return _local_scope(right, ignore).issubset(_local_scope(left, ignore))


def _local_claims(part: _Piece, previous: _Piece | None, result):
    """Use two adjacent statements, or split a single explicit local inference."""
    if not _LOCAL_CUE.search(part.text):
        return
    for rule in _LOCAL_CLAIMS:
        claim = rule.claim.search(part.text)
        if not claim:
            continue
        left, right = previous, part
        premise = rule.premise.search(part.text, 0, claim.start())
        if premise:
            boundary = re.search(r"[，,]\s*|因此|据此|由此|从而|故|证明|证实|表明|说明",
                                 part.text[premise.end():claim.start()])
            if not boundary:
                continue
            cut = premise.end() + boundary.start()
            start = cut + (len(boundary[0]) if boundary[0][0] in "，," else 0)
            left = _Piece(part.unit, part.text[:cut], part.start)
            right = _Piece(part.unit, part.text[start:], part.start + start)
        if not left or not rule.premise.search(left.text) or not _local_support(rule, left.text, right.text):
            continue
        category = "结论与明细" if rule.code == "VALIDATION-REUSE" else "论证跳跃"
        _add(result, rule.code, category, right.source("待核结论"),
             [left.source("文中列出的研究条件或数据来源")], rule.reason)


# Safety extrapolation needs an actual chain of statements. An omission
# discovered by searching the manuscript is never a substitute for either
# stated limitation.
_INFANT = r"(?:婴儿|婴幼儿|新生儿|早产儿|(?<!\d)(?:[1-9]|1[01])\s*个?月龄的?(?:患儿|儿童|幼儿))"
_INFANT_POP = re.compile(_INFANT)
_NO_INFANT_DATA = re.compile(
    rf"(?:(?:未曾?|没有|并未)(?:收集|采集|获取|纳入|包含|使用|采用|整合|获得)|无|缺少|缺乏|排除)"
    rf"(?:任何|来自|相关的?|了|了所有)?\s*{_INFANT}[^，,]{{0,10}}(?:数据|资料|样本|记录|观测|病例)"
    rf"|{_INFANT}[^，,]{{0,8}}(?:数据|资料|样本|记录|观测|病例)(?:均|也)?"
    rf"(?:缺失|未收集|未纳入|未提供|未使用|未获得|未采集|被排除)"
)
_MATURATION = (
    r"(?:与年龄相关的|年龄相关的?|婴儿的?|婴幼儿的?)?"
    r"(?:(?:药物代谢|肝药|代谢)?酶(?:活性)?|器官|肝脏?|肾脏?|肝肾功能|代谢|生理|CYP\d[A-Z]\d+)?"
    r"(?:的)?(?:发育)?成熟(?:度|过程|函数|效应|变化|模型)?"
)
_NO_MATURATION = re.compile(
    rf"(?:(?:未曾?|没有|并未|未予)(?:显式|专门)?(?:纳入|考虑|建模|引入|包含|校正|模拟|整合|采用)|忽略了?)"
    rf"(?:了|任何)?\s*{_MATURATION}|{_MATURATION}(?:也|均)?(?:未纳入|未考虑|未建模|未校正|被忽略)"
    rf"|(?:未|没有)将\s*{_MATURATION}(?:纳入|引入|整合)"
)
_INFANT_SUPPORT = re.compile(
    r"另(?:有|外|一|据|行|用)|独立(?:的)?(?:婴儿|婴幼儿|儿童|儿科|新生儿)?(?:数据|证据|队列|验证|临床|试验|研究)|外部验证|"
    r"桥接(?:研究|结果|试验)|校正后|调整后|验证后|优化后|更新后|结合|综合|另建模型|"
    r"(?:婴儿|新生儿|婴幼儿).{0,9}(?:临床试验|实测|临床观察|真实世界|临床验证)|"
    r"补充(?:了|的)?(?:数据|资料|研究)|(?:已|重新)(?:纳入|考虑|校正|收集|获取)|"
    r"(?:并非|并不|未|没有|考虑)忽略|未排除|并非未|并非没有"
)
_INFANT_CERTAINTY = re.compile(
    r"(?:证实|证明|确证|确定|确认|足以认定)[^，,]{0,45}安全(?:性)?(?!性?[问风隐信评])"
    r"|安全性(?:已|已经|得到|获得|得到充分|已获|已被|得以){1,3}(?:证明|证实|确认|确证)"
    r"|(?:完全|绝对)安全"
)
_AGE_RESTRICTION = re.compile(r"(?:模拟|模型|人群|受试者).{0,8}(?:限于|限定|限制|仅|只|均为).{0,14}(?:成人|成年|年龄|岁)")


def _infant_safety(part: _Piece, history, adjacent, result):
    claim = part.text
    if ("安全" not in claim or not _INFANT_POP.search(claim) or not _INFANT_CERTAINTY.search(claim)
            or not re.search(r"模拟|据此|因此|由此|上述|该模型|预测|PBPK", claim, re.I)
            or not re.search(r"给药|剂量|药物|治疗|该药|用药|制剂|方案|本品|临床", claim)
            or _HEDGE.search(claim) or _NON_ASSERTION.search(claim) or _LOCAL_NEGATIVE.search(claim)
            or re.search(r"不安全|安全性(?:仍|有待|存疑|尚|欠|需|待|未经)|暂不|未必|推断|仅用于|不确定", claim)):
        return False
    clauses = re.split(r"[,，]", re.sub(r"(证实|证明|确定|确认)[,，]", r"\1", claim))
    if not any(_INFANT_POP.search(c) and _INFANT_CERTAINTY.search(c) for c in clauses):
        return False
    tail = part.unit.text[part.start + len(claim):][:140]
    if _INFANT_SUPPORT.search(claim + " " + tail + " " + adjacent[1]):
        return False
    limits, qualifiers = [], []
    data_missing = maturity_missing = False
    for earlier in reversed(history):
        text = earlier.text
        if _NON_ASSERTION.search(text):
            break
        if _ADULT.search(text) and re.search(r"模型|PBPK|PPK|建模", text, re.I):
            if (not data_missing or not maturity_missing or _INFANT_POP.search(text)
                    or not re.search(r"建立|构建|开发|拟合|建模|验证|训练|使用|基于|限于|仅|来自", text)
                    or re.search(r"未(?:使用|纳入|采用|基于)|排除|除外|不同模型", text)):
                break
            ignored = {"健康", "成人", "患者", "儿童", "儿科"}
            base = _local_scope(text, ignored)
            if any(not _local_scope(piece.text, ignored).issubset(base) for piece in [*limits, *qualifiers, part]):
                break
            related = [earlier.source("健康成人模型的开发或评价资料")]
            related.extend(piece.source("婴儿资料或成熟过程的明示限制") for piece in reversed(limits))
            _add(result, "PEDIATRIC-EXTRAPOLATION", "论证跳跃", part.source("婴儿安全性结论"), related,
                 "模型依据来自健康成人，文中又说明缺少婴儿资料、模型未考虑成熟过程，"
                 "随后据模拟结果确认婴儿用药安全。请核对目标月龄、成熟度处理和独立安全性证据。")
            return True
        if _INFANT_SUPPORT.search(text):
            break
        no_data, no_maturity = _NO_INFANT_DATA.search(text), _NO_MATURATION.search(text)
        if no_data or no_maturity:
            data_missing |= bool(no_data)
            maturity_missing |= bool(no_maturity)
            limits.append(earlier)
        elif _AGE_RESTRICTION.search(text):
            qualifiers.append(earlier)
        else:
            break
    return False


# A deliberately closed grammar for P = a * (WT / reference) ^ b. We
# inspect decimal signs and ordering only. No arbitrary expression parsing,
# numeric exponentiation or pharmacokinetic parameter defaults are needed.
_REAL = r"(?:\d{1,9}(?:\.\d{1,9})?|\.\d{1,9})"
_KG = r"(?:kg|千克|公斤)"
_WEIGHT = r"(?:体重|体质量|WT|BW)"
_PK_NAME = (
    r"(?:表观清除率|清除率|表观分布容积|分布容积|吸收速率常数|"
    r"(?:TV)?(?:CL(?:[/／]F)?|V(?:[/／]F|c|p)?|Ka|Q))"
)
_PARAMETER = (
    rf"(?<![A-Za-z0-9_/／])(?P<parameter>{_PK_NAME})(?![A-Za-z0-9_/／])"
    rf"(?:\s*[(（]\s*(?P<alias>{_PK_NAME})\s*[)）])?"
)
_POWER = re.compile(
    rf"{_PARAMETER}\s*[=＝]\s*(?P<scale>{_REAL})\s*(?:[mM]?L(?:[/／]h)?)?\s*[×*·]\s*"
    rf"[（(]\s*{_WEIGHT}\s*[/／÷]\s*(?P<reference>{_REAL})\s*(?P<kg>{_KG})?\s*[)）]"
    rf"\s*(?:\^|\*\*)\s*(?P<open>[（(])?\s*(?P<exponent>[+−-]?{_REAL})"
    r"(?(open)\s*[)）])\s*(?=$|[，,])", re.I,
)
_FROM_WEIGHT = rf"(?P<start>{_REAL})\s*(?P<unit>{_KG})?"
_TO_WEIGHT = rf"(?P<end>{_REAL})\s*{_KG}(?![a-z/])"
_MASS_CHANGE = re.compile(
    rf"{_WEIGHT}\s*(?:从|由|自)\s*{_FROM_WEIGHT}\s*"
    rf"(?P<verb>(?:(?:增加?|上升|提高|升高|升|降(?:低)?|下降|减少|减|变|调|改变)?(?:至|到)|变为|改为))\s*"
    rf"{_TO_WEIGHT}", re.I,
)
_REFERENCE_PAIR = re.compile(
    rf"(?:与|相较于|相比于)\s*(?:参考|基准)?{_WEIGHT}\s*(?:为)?\s*{_FROM_WEIGHT}\s*(?:相比|比较)?\s*"
    rf"[,，]\s*(?:当)?{_WEIGHT}\s*(?:为|是)?\s*{_TO_WEIGHT}", re.I,
)
_UP = ("上升", "升高", "增加", "增大", "提高", "更高", "较高")
_DOWN = ("下降", "降低", "减小", "减少", "下调", "更低", "较低")
_CLAIMED_DIRECTION = re.compile(
    r"^\s*(?:时|后)?\s*[,，]?\s*(?:则|其|该)?\s*(?:该模型|模型)?\s*"
    r"(?:预测|预计|计算)?(?:得到)?(?:的)?\s*(?:群体)?(?:典型)?\s*"
    rf"{_PARAMETER}\s*(?:典型值)?(?:会|将|应|应当)?(?:随之|相应|明显|显著|有所|略有)?"
    rf"(?P<direction>{'|'.join(_UP + _DOWN)})(?:了?\s*{_REAL}\s*[%％])?\s*$", re.I,
)
_FIXED = re.compile(
    r"(?:固定|保持|控制|维持)(?:其余|其他|其它|其[他余]所有|所有其[他余])(?:的)?(?:协变量|变量|因素|条件|参数)"
    r"|(?:其余|其他|其它)(?:协变量|变量|因素|条件|参数)(?:均|都)?(?:保持|维持)?(?:不变|相同|固定|恒定|一致)",
)
_COMPLEX_POWER = re.compile(
    r"交互|耦合|分段|乘以|相乘|再乘|另乘|加上|另加|附加|修正项|联合影响|同步|联动|同时(?:改变|变化|增加|降低)|也随|"
    r"随机效应|个体|实测|观察值|观测值|测得|实际|标准化|归一|每(?:千克|公斤|kg)|单位体重|按体重校正|"
    r"去脂|瘦体重|理想体重|校正体重|肾清除率|肌酐清除率|肝清除率|基因型|对数|倒数|"
    r"未固定|不固定|未保持|并非|不变以外|另一|另对|分层调整|其他研究|其他试验|不同模型|不同人群|不同队列|"
    rf"{_WEIGHT}(?:的)?\s*(?:单位(?:为|是|[:：])?|以|按)\s*(?:g|克|斤|磅|lb)|"
    r"log|exp\s*[(（]|ln\s*[(（]|if\s*[(（]|η|θ|ETA\s*[(（]", re.I,
)
_WEIGHT_UNITS = re.compile(rf"{_WEIGHT}(?:的)?\s*(?:单位(?:为|是|[:：])?|以|按)\s*{_KG}(?:计)?", re.I)
_POWER_NOTE = re.compile(
    rf"(?:其中)?(?:{_WEIGHT}|{_PK_NAME})(?:的)?\s*(?:单位(?:为|是|[:：])?|以|按)\s*"
    rf"(?:{_KG}|[mM]?L(?:[/／]h)?|1[/／]h)(?:计)?", re.I,
)
_PK_KEYS = {"清除率": "CL", "表观清除率": "CL/F", "分布容积": "V", "表观分布容积": "V/F", "吸收速率常数": "KA"}


def _pk_key(match):
    keys = {_PK_KEYS.get(s, s.upper().removeprefix("TV").replace("／", "/"))
            for s in (match["parameter"], match["alias"]) if s}
    return keys.pop() if len(keys) == 1 else None


def _power_notation_only(text):
    text = _FIXED.sub("", _POWER_NOTE.sub("", text))
    return bool(re.fullmatch(r"[\s，,]*(?:在)?(?:均|都)?(?:保持|维持)?(?:不变|固定|相同)?(?:时|下)?[\s，,]*", text))


def _power_sources(part: _Piece, history, change):
    # An equation may share the sentence with the claim, or be separated by
    # one pure units/fixed-conditions statement. Every excerpt stays verbatim.
    before = part.text[:change.start()]
    same = _POWER.search(before)
    if same:
        prefix = before[:same.end()].rstrip()
        start = same.end() + len(before[same.end():]) - len(before[same.end():].lstrip("，, "))
        return _Piece(part.unit, prefix, part.start), _Piece(part.unit, part.text[start:], part.start + start), None
    if history:
        if _POWER.search(history[-1].text):
            return history[-1], part, None
        if len(history) >= 2 and _power_notation_only(history[-1].text) and _POWER.search(history[-2].text):
            return history[-2], part, history[-1]
    return None


def _covariate_direction(part: _Piece, history, result):
    """Report only the opposite direction for a positive, one-term power law."""
    text = part.text
    if not re.search(r"kg|千克|公斤", text, re.I):
        return
    moves = [*_MASS_CHANGE.finditer(text), *_REFERENCE_PAIR.finditer(text)]
    if len(moves) != 1:
        return
    move = moves[0]
    target = _CLAIMED_DIRECTION.fullmatch(text[move.end():])
    if not target:
        return
    sources = _power_sources(part, history, move)
    if not sources:
        return
    premise, claim, middle = sources
    expression = _POWER.search(premise.text)
    key = _pk_key(expression)
    if not key or key != _pk_key(target) or not _power_notation_only(premise.text[expression.end():]):
        return
    context = "，".join(p.text for p in (premise, middle, claim) if p)
    fixed = _FIXED.search(context)
    stages = set(re.findall(r"(?:初始|基准|基础|初步|最终|备选|修订|更新|优化(?:前|后)?)(?=的?模型)",context))
    if (not fixed or len(stages)>1 or
            re.search(r"(?:没有|并非|未能|未|无须|无需|并不|不|取消|难以|无法|忽略|未予)(?:充分|完全|严格|全部|直接|再)?\s*$",
                      context[max(0,fixed.start()-12):fixed.start()]) or
            re.search(r"其他协变量(?:不同|未固定|同时改变)|未受控制|未加控制|未予控制",context) or
            not re.search(r"典型|模型|群体|PPK|TVCL|TVV", context, re.I)
            or _NON_ASSERTION.search(context) or _HEDGE.search(context) or _COMPLEX_POWER.search(context)
            or re.search(r"[=＝+*×÷/^／−-]", _POWER_NOTE.sub("", premise.text[:expression.start()]))
            or re.search(r"[=＝+*×÷^−]", claim.text)
            or set(_INFANT_POP.findall(claim.text)) - set(_INFANT_POP.findall(premise.text))
            or not _local_scope(claim.text, set()).issubset(_local_scope(premise.text, set()))):
        return
    if not (move["unit"] or expression["kg"] or _WEIGHT_UNITS.search(context)):
        return
    scale = Decimal(expression["scale"])
    reference = Decimal(expression["reference"])
    exponent = Decimal(expression["exponent"].replace("−", "-"))
    start, end = Decimal(move["start"]), Decimal(move["end"])
    if (min(scale, reference, start, end) <= 0 or start == end
            or reference not in (start, end) or exponent == 0):
        return
    verb = move.groupdict().get("verb", "")
    if ((end > start and re.search(r"减|降", verb)) or (end < start and re.search(r"增|升|提高", verb))):
        return
    increasing = (end > start) == (exponent > 0)
    if (target["direction"] in _UP) == increasing:
        return
    evidence = [premise.source("稿件中的体重幂函数")]
    if middle:
        evidence.append(middle.source("体重单位或固定条件"))
    _add(result, "COVARIATE-DIRECTION", "结论与明细", claim.source("文中所述参数方向"), evidence,
         f"公式中 {key} 的系数为 {scale:f}，参考体重为 {reference:f} kg，体重指数为 {exponent:f}。"
         f"固定其余条件，体重从 {start:f} kg 变为 {end:f} kg 时，{key} 按该式应"
         f"{'上升' if increasing else '下降'}，正文写为“{target['direction']}”。请核对公式与方向用词。",
         severity=SEVERITY_ERROR)


# Compare only affirmative, explicit *primary* declarations from two roles.
# Canonical names let a Chinese name and its abbreviation describe one endpoint.
_ENDPOINTS = {
    "PFS": "无进展生存期|无进展生存时间", "OS": "总生存期|总生存时间",
    "ORR": "客观缓解率|客观应答率|客观反应率", "DCR": "疾病控制率",
    "DOR": "缓解持续时间|缓解持续期", "EFS": "无事件生存期",
    "DFS": "无病生存期", "HbA1c": "糖化血红蛋白", "FPG": "空腹血糖",
    "SBP": "收缩压", "DBP": "舒张压", "AUC": "药时曲线下面积|浓度时间曲线下面积",
    "Cmax": "峰浓度|达峰浓度", "Tmax": "达峰时间", "Cmin": "最低浓度",
}
_ENDPOINT_NAME = re.compile("|".join(
    rf"(?P<{key}>(?<![A-Za-z]){key}(?![A-Za-z0-9])|{names})"
    for key, names in _ENDPOINTS.items()
), re.I)
_PRIMARY = re.compile(
    r"主要(?:疗效|有效性|安全性|研究|临床|药代动力学|药效学|PK)?(?:终点(?:指标)?|评价指标|结局(?:指标)?|指标)"
    r"|primary (?:efficacy |safety )?(?:endpoint|outcome)", re.I,
)
_PLANNED = re.compile(
    r"方案|预设|预先|计划|研究目的|研究目标|研究设计|方法|protocol|prespecified|methods?|objectives?", re.I,
)
_REPORTED = re.compile(
    r"实际|报告的|结果|结论|小结|讨论|总结|reported|results?|findings|conclusions?|discussion", re.I,
)
_MIXED = re.compile(
    r"多(?:个|项|重)?主要|双主要|共同主要|复合|联合终点|多重性|多重比较|层级检验|"
    r"变更|修订|修改|调整为|更改|改为|重新定义|转换|变动|修正案|"
    r"co[- ]?primary|multiple primary|amend(?:ed|ment)|changed", re.I,
)
_MODIFIER = re.compile(r"(?:主要)?(安全性|疗效|有效性|药代动力学|药效学|PK)(?:终点|指标)", re.I)


def _endpoint_scope(part):
    # Remove the outline number before looking for study identifiers.
    heading = re.sub(r"^\s*(?:#+\s*)?\d+(?:[.．]\d+)*[.、]?\s+", "", part.unit.section or "")
    return _scope(_ENDPOINT_NAME.sub("", heading + " " + part.text))


def _endpoint(part: _Piece, declarations, excluded):
    text = part.text
    heading = part.unit.section or ""
    label = _PRIMARY.search(text)
    if not label or _NON_ASSERTION.search(text):
        return
    # Endpoint names such as 空腹血糖 carry no separate fasting designation.
    scope = _endpoint_scope(part)
    if _MIXED.search(heading + " " + text):
        excluded.add(scope)
        return
    second = _PRIMARY.search(text, label.end())
    if second:
        # Both labels in one sentence only form two independent statements
        # when the report explicitly contrasts a design and a result.
        separator = re.search(r"[,，]\s*(?=(?:但|而|实际|结果|研究结果|本研究结果|结论|最终))", text[label.end():second.start()])
        if separator and not _PRIMARY.search(text, second.end()):
            cut = label.end() + separator.start()
            start = label.end() + separator.end()
            if _PLANNED.search(text[:label.start()]) and _REPORTED.search(text[start:second.start()]):
                _endpoint(_Piece(part.unit, text[:cut], part.start), declarations, excluded)
                _endpoint(_Piece(part.unit, text[start:], part.start + start), declarations, excluded)
                return
        excluded.add(scope)
        return
    before = text[:label.start()]
    if re.search(r"原定|不以|并非|未将|未设|非$|不作为|备选|候选|拟议", before):
        return
    rest = text[label.end():]
    if re.search(r"[,，]\s*(?:和|及|与|以及|或)?\s*(?:" + _ENDPOINT_NAME.pattern + ")", rest, re.I):
        excluded.add(scope)
        return
    after = re.split(r"[,，]|次要|次级|secondary", rest, maxsplit=1, flags=re.I)[0]
    # Allow “以 PFS 为主要终点” as well as “主要终点为 PFS”.
    reversed_name = re.search(r"(?:将|以|选取|选定)\s*([^，,]{1,45}?)(?:作为|定为|设为|列为|为)\s*$", before)
    if reversed_name:
        definition = reversed_name[1]
    else:
        definition = re.sub(
            r"^\s*(?:设定为|设为|选定为|确定为|为|是|采用|选取|选用|包括|[:：]|was|is)?\s*", "", after, flags=re.I,
        )
    # AUC time windows belong to the same endpoint family here. Leave
    # comparisons between windows to a review of the sampling schedule.
    definition = re.sub(r"(?i)\bAUC0[-–](?:t|inf|∞|\d+)", "AUC", definition)
    matches = list(_ENDPOINT_NAME.finditer(definition))
    if not matches or re.search(r"未|并非|不包括|不采用|备选|候选|之一", definition):
        return
    if len({m.lastgroup for m in matches}) != 1 or "、" in definition:
        excluded.add(scope)
        return
    # Avoid “主要终点分析未达标，OS …” or a secondary outcome inside an
    # explanation. Accept a time qualifier before the primary variable.
    if not re.fullmatch(
        r"[\s（(]*(?:(?:治疗后|基线后|第)?\s*\d+\s*(?:周|天|日|个月)(?:时)?的?\s*)?(?:中位|平均)?",
        definition[:matches[0].start()],
    ):
        return
    if re.search(r"和|与|及|以及|/|\band\b", definition[matches[-1].end():], re.I):
        excluded.add(scope)
        return
    plan = bool(_PLANNED.search(before))
    report = bool(_REPORTED.search(before))
    if not plan and not report:
        plan = bool(_PLANNED.search(heading))
        report = bool(_REPORTED.search(heading))
        if not plan and not report and re.fullmatch(r"\s*本(?:项)?(?:研究|试验)(?:的)?\s*", before):
            plan = True
    if plan == report:
        return
    variant = _MODIFIER.search(label[0])
    kind = variant[1].casefold() if variant else ""
    declarations[scope, kind][int(report)].setdefault(matches[0].lastgroup, part)


def _compare_endpoints(declarations, excluded, result):
    for (scope, _kind), (plans, reports) in declarations.items():
        if scope in excluded or len(plans) != 1 or len(reports) != 1 or plans.keys() == reports.keys():
            continue
        (planned, design), = plans.items()
        (reported, actual), = reports.items()
        _add(result, "PRIMARY-ENDPOINT", "终点一致性", actual.source("结果或结论中的主要终点"),
             [design.source("文中定义的主要终点")],
             f"稿件将 {planned} 定义为主要终点，结果或结论将 {reported} 列为主要终点。"
             "请核对两处终点名称、主次顺序和方案变更说明。")


# An additional time-point comparison is justified only if the report has
# explicitly classified that same metric at the later-cited visit as secondary.
_SECONDARY = re.compile(r"次(?:要|级)(?:疗效|有效性|安全性|研究|临床|PK)?(?:终点|结局|评价指标|指标)")
_VISIT = re.compile(r"(?:第\s*)?([1-9]\d{0,3})\s*(周|天|日|个月|次访视|小时)(?!期)")
_TIMED_METRIC = re.compile(
    _ENDPOINT_NAME.pattern + r"|(?:总|完全|部分|持续)?(?:应答率|缓解率|有效率|达标率|控制率|复发率|生存率)|症状评分",
    re.I,
)
_TIMED_CLAUSE = re.compile(r"[^，,]+")


def _timed_endpoint(part, timeline, exceptions):
    text = part.text
    heading = part.unit.section or ""
    mixed = _MIXED.search(heading + text)
    if (not mixed and not _VISIT.search(text)) or _NON_ASSERTION.search(text):
        return
    # Keep the trial, population, treatment and analysis set. Remove only the
    # visit itself from the comparison key. It is checked independently below.
    scope = _endpoint_scope(_Piece(part.unit, _VISIT.sub("", text), part.start))
    if mixed:
        exceptions.add(scope)
        return
    design, outcome = bool(_PLANNED.search(heading)), bool(_REPORTED.search(heading))
    for clause in _TIMED_CLAUSE.finditer(text):
        piece = clause[0].strip()
        planned, reported = bool(_PLANNED.search(piece)), bool(_REPORTED.search(piece))
        if planned or reported:
            design, outcome = planned, reported
        if design == outcome:
            continue
        main = _PRIMARY.search(piece)
        minor = _SECONDARY.search(piece)
        if bool(main) == bool(minor) or (minor and outcome):
            continue
        visits = _VISIT.findall(piece)
        names = {m.lastgroup or m[0] for m in _TIMED_METRIC.finditer(piece)}
        if len(visits) != 1 or len(names) != 1 or re.search(r"之一|探索性|原定|备选|候选|自第|至第|未将|未作为|、|与第", piece):
            continue
        number, unit = visits[0]
        when = f"第{number}{unit.replace('日', '天')}"
        name = names.pop()
        key = scope, name
        # The three roles must each have affirmative evidence. Multiple
        # prespecified or reported primary visits make the comparison ambiguous.
        role = 2 if outcome else int(bool(minor))
        original = _Piece(part.unit, piece, part.start + clause.start() + clause[0].index(piece))
        timeline[key][role].setdefault(when, original)


def _compare_timepoints(timeline, exceptions, result):
    for (scope, metric), (primary, secondary, actual) in timeline.items():
        if scope in exceptions or len(primary) != 1 or len(actual) != 1:
            continue
        (intended, plan), = primary.items()
        (reported, statement), = actual.items()
        if intended == reported or intended in secondary or reported not in secondary:
            continue
        _add(result, "ENDPOINT-TIMEPOINT", "终点一致性", statement.source("结果中的主要终点"),
             [secondary[reported].source("同一时点预设为次要终点"), plan.source("预设的主要终点")],
             f"稿件将{metric}的{intended}设为主要终点，{reported}设为次要终点，"
             f"结果却把{reported}列为主要终点。请核对评价时点、主次标记及方案变更说明。")


# Explicit paper table labels are the join key, never the parser's physical
# table index. Ambiguous labels and repeated metric rows are deliberately kept
# ambiguous even if only one row happens to match the number in the prose.
_TABLE = re.compile(r"(?:表|Table)\s*([A-Z]?\d+(?:[.-]\d+)*)(?![\dA-Za-z-])", re.I)
_PK = r"(?:AUC(?:0[-–](?:t|inf|∞|\d+))?|Cmax|Cmin|Tmax)"
_UNIT = r"(?:[mpnuμµ]?g(?:\s*[·*∙⋅]\s*(?:h|min))?\s*[/／]\s*m?L|h|min|小时|分钟)"
_NUMBER = rf"(?P<value>\d{{1,12}}(?:\.\d{{1,12}})?)\s*(?P<unit>{_UNIT})?"
_OBS = r"(?:实测|观测|实际测得)(?:结果|值)?"
_OBSERVATION = re.compile(
    rf"(?:{_OBS}\s*(?:的)?\s*(?P<a>{_PK})|(?<![A-Za-z])(?P<b>{_PK})\s*(?:的)?\s*{_OBS})"
    rf"\s*(?:为|是|[:：=＝])\s*{_NUMBER}(?=\s*(?:$|[,，]))", re.I,
)
_VALUE = re.compile(_NUMBER, re.I)
_COLUMN = re.compile(
    rf"(?P<label>(?:模型)?预测值?|实测值?|观测值?|observed|predicted|{_PK})"
    rf"(?:\s*[(（]\s*(?P<unit>{_UNIT})\s*[)）])?", re.I,
)


def _unit_key(value):
    return re.sub(r"\s+", "", value).casefold().replace("μ", "u").replace("／", "/")


def _prediction_rows(tables):
    index = {}
    for table in tables:
        ref = _TABLE.match(table.caption.strip())
        if not ref or table.printed_label is not None and (
            not table.printed_label or table.printed_label.casefold()!=ref[1].casefold()
        ):
            continue
        table_id = ref[1].casefold()
        if table_id in index:
            index[table_id] = {}
            continue
        rows = index[table_id] = {}
        if (_BACKGROUND.search(table.caption) or _NON_ASSERTION.search(table.caption)
                or not table.header or not re.fullmatch(
                    r"(?:(?:PK|药代|药代动力学)\s*)?(?:参数|指标)(?:名称)?|parameter|metric", table.header[0].strip(), re.I)):
            continue
        cols = {}
        for i, h in enumerate(table.header[1:], 1):
            column = _COLUMN.fullmatch(h.strip())
            if not column:
                if re.fullmatch(r"比值|预测值[/／]实测值|ratio", h.strip(), re.I):
                    continue
                break
            name = column["label"].casefold()
            role = "predicted" if name.startswith(("模型", "预测", "predicted")) else "observed"
            if role in cols or _METRIC.fullmatch(name):
                break
            cols[role] = (i, column["unit"])
        else:
            if set(cols) != {"predicted", "observed"}:
                continue
            for pos, row in enumerate(table.rows, 1):
                label = _COLUMN.fullmatch(row[0].strip()) if row else None
                if not label or not _METRIC.fullmatch(label["label"]):
                    continue
                key = label["label"].casefold()
                if key in rows:
                    rows[key] = None
                    continue
                rows[key] = None
                if len(row) != len(table.header) or any((pos,c) in table.merged_cells for c in range(len(row))):
                    continue
                values = []
                for role in ("predicted", "observed"):
                    c, header_unit = cols[role]
                    value = _VALUE.fullmatch(row[c].strip())
                    cell_id = table.cell_ids.get((pos, c))
                    if not value or not cell_id:
                        break
                    units = {_unit_key(u) for u in (header_unit, label["unit"], value["unit"]) if u}
                    if len(units) > 1:
                        break
                    source = make_source(page=table.page, unit_id=cell_id, locator="table_cell", excerpt=row[c],
                                         note=f"{row[0]} 的{table.header[c]}")
                    values.append((Decimal(value["value"]), next(iter(units), ""), source))
                if len(values) == 2 and values[0][2]["unitId"] != values[1][2]["unitId"]:
                    rows[key] = (table.caption, *values)
    return index


def _observed_claim(part: _Piece, index, result):
    text = part.text
    refs = _TABLE.findall(text)
    if (len(refs) != 1 or _NON_ASSERTION.search(text) or _HEDGE.search(text)
            or re.search(r"约|预测|模拟|范围|中位数|均值|校正|比值|标准差|分别|舍入", text)):
        return
    rows = index.get(refs[0].casefold())
    if not rows:
        return
    marks = list(_OBSERVATION.finditer(text))
    if len(marks) != 1 or len(_METRIC.findall(text)) != 1:
        return
    mark = marks[0]
    label = mark["a"] or mark["b"]
    row = rows.get(label.casefold())
    if not row:
        return
    caption, predicted, observed = row
    if (_scope(caption) != _scope(text) or predicted[1] != observed[1]
            or predicted[1] != _unit_key(mark["unit"] or "") or predicted[0] == observed[0]
            or Decimal(mark["value"]) != predicted[0]):
        return
    # A rounded observation can coincide with the prediction at lower precision.
    if abs(predicted[0] - observed[0]) <= Decimal("0.5").scaleb(Decimal(mark["value"]).as_tuple().exponent):
        return
    _add(result, "PREDICTION-OBSERVED", "结论与明细", part.source("正文所称实测值"),
         [observed[2], predicted[2]],
         f"正文将 {label} 的实测值写为 {mark['value']}。所引表 {refs[0]} 同一行的实测值为 {observed[0]}，"
         f"预测值为 {predicted[0]}。正文数字与预测列相同，请核对引用的列和数据来源。")


_SENTENCE = re.compile(r"[^。；;！？!?\n]+[？?]?")
_CUE = re.compile(
    r"差异|差别|统计学|相关|关联|探索性|事后|模型|模拟|虚拟|预测|主要|表\s*[A-Z]?\d|"
    r"优效|等效|非劣|婴儿|早产儿|月龄|成熟|体重|体质量|协变量|WT|BW|PBPK|PPK|[=＝]|其余条件|其他条件|"
    r"次要|次级|严重|SAE|风险|安全|单臂|单组|对照|引起|造成|归因|导致|唯一|完全|全部|"
    r"儿童|儿科|未成年|婴幼儿|新生儿|患儿|健康成|拟合|建模|验证|"
    r"变更|修订|修改|调整为|更改|改为|因此|由此|故|据此|所以|从而|说明|证明|证实|确证|表明|判定|"
    r"primary|significant|exploratory|post[- ]hoc|associated|correlated|model|table\s*\d|therefore|thus|hence",
    re.I,
)


def check_claim_audit(doc: DocumentText, tables: list[ParsedTable]) -> CheckResult:
    """Inspect eligible prose and explicitly cited table rows in linear passes."""
    result = CheckResult("AI16")
    declarations = defaultdict(lambda: ({}, {}))
    excluded = set()
    timeline = defaultdict(lambda: ({}, {}, {}))
    time_exceptions = set()
    index = _prediction_rows(tables)
    history = deque(maxlen=5)
    for pos, unit in enumerate(doc.units):
        if (unit.unread or unit.kind != KIND_PARAGRAPH or _BACKGROUND.search(unit.section or "")
                or not (_CUE.search(unit.text) or _FORMAL.search(unit.text))):
            history.clear()
            continue
        if history and (history[-1].unit.section != unit.section or history[-1].unit.page != unit.page):
            history.clear()
        adjacent = ["", ""]
        for side, i in enumerate((pos - 1, pos + 1)):
            if 0 <= i < len(doc.units):
                other = doc.units[i]
                if (not other.unread and other.kind == KIND_PARAGRAPH
                        and other.section == unit.section and other.page == unit.page):
                    adjacent[side] = other.text[:140] if side else other.text[-140:]
        for match in _SENTENCE.finditer(unit.text):
            text = match[0].strip()
            if not text or len(text) > 350:
                history.clear()
                continue
            part = _Piece(unit, text, match.start() + match[0].index(text))
            previous = history[-1] if history else None
            _inferences(part, previous, result, adjacent, history)
            if not _infant_safety(part, history, adjacent, result):
                _local_claims(part, previous, result)
            _covariate_direction(part, history, result)
            if (_PRIMARY.search(text) or _SECONDARY.search(text)
                    or (_MIXED.search(text) and _VISIT.search(text))):
                _timed_endpoint(part, timeline, time_exceptions)
            if _MIXED.search(text) and _ENDPOINT_NAME.search(text) and not _NON_ASSERTION.search(text):
                excluded.add(_endpoint_scope(part))
            elif _PRIMARY.search(text):
                _endpoint(part, declarations, excluded)
            if index and _TABLE.search(text):
                _observed_claim(part, index, result)
            history.append(part)
    _compare_endpoints(declarations, excluded, result)
    _compare_timepoints(timeline, time_exceptions, result)
    return result
