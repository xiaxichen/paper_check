"""Versioned bibliographic index. Models select sources; the index supplies the metadata.

This module never opens URLs, infers a manuscript's discipline, changes a grade,
or retrospectively updates references saved in existing findings.
"""
from __future__ import annotations

_CDE = "国家药监局药品审评中心（CDE）"
_NMPA = "国家药监局（NMPA）"


def _ref(organization, title, version, section, relevance, source, *, notice=""):
    domestic = organization in (_CDE, _NMPA)
    return {
        "kind": "domestic" if domestic else "international",
        "organization": organization,
        "title": f"{organization}《{title}》",
        "version": version, "section": section, "relevance": relevance,
        "label": "国内依据" if domestic else "国际补充依据",
        "sourceRef": source,
        **({"noticeRef": notice} if notice else {}),
    }


# Keep identifiers stable. A Chinese applicability announcement and the
# international technical text are distinct sources, with different dates.
REFERENCES = {
    "NMPA-2019-88": _ref(
        _NMPA, "关于适用 E1 等 15 个 ICH 指导原则的公告", "2019 年第 88 号公告",
        "第二项（E3 及其问答）",
        "先核对新药上市申请类型和受理时间。第二项明确 E3 及问答适用于公告发布满六个月后受理的相关申请。",
        "https://english.nmpa.gov.cn/2019-12/19/c_435306.htm",
    ),
    "ICH-E3": _ref(
        "ICH", "临床试验报告的结构与内容（E3）", "Step 4，1995-11-30",
        "第 10、11、12 节",
        "临床试验报告中，结合受试者去向、分析集、疗效与安全性核实各表分母。",
        "https://database.ich.org/sites/default/files/E3_Guideline.pdf",
    ),
    "CDE-2020-63-POP": _ref(
        _CDE, "群体药代动力学研究技术指导原则", "2020 年第 63 号通告",
        "第四章及附录 1（分析报告和数据提交，正文第 21 页起）",
        "核对受试者与采样记录、低于定量下限数据的处理、参数呈现方式和模型评价说明。",
        "https://www.cqn.com.cn/ms/att/2021-02/09/7b98fbb3-8ed5-47b5-967d-58312f3219d1.pdf#page=23",
        notice="https://www.cde.org.cn/main/news/viewInfoCommon/b3e8205a4749caa0264414514cdf45ac",
    ),
    "FDA-POP-2022": _ref(
        "FDA", "群体药代动力学研究指南", "2022 年 2 月终稿",
        "第 VII.A 节表 1",
        "补充核对纳入与排除的数据、建模方法、参数精度和诊断结果。",
        "https://www.fda.gov/media/128793/download#page=18",
    ),
    "CDE-2020-59-MIDD": _ref(
        _CDE, "模型引导的药物研发技术指导原则", "2020 年第 59 号通告",
        "第五章（三）表 1 及（四）",
        "对支持注册决策的完整模型分析报告，核对数据来源、模型评价、版本及可重复分析的说明。",
        "https://www.cqn.com.cn/ms/att/2021-02/09/e1eb4d49-9b87-4e15-8567-e0c8a673a833.pdf#page=9",
        notice="https://www.cde.org.cn/main/news/viewInfoCommon/23b634adf79ecd4616bb91bcd66815f0",
    ),
    "FDA-PBPK-2018": _ref(
        "FDA", "生理药代动力学分析的格式与内容", "2018 年 8 月终稿",
        "第 III.C–D 节，尤其 III.C.2",
        "补充核对系统及药物参数的来源、估计方法、关键假设、建模和验证使用的数据。",
        "https://www.fda.gov/media/101469/download#page=6",
    ),
    "EMA-PBPK-2018": _ref(
        "EMA", "生理药代动力学建模与模拟报告指南", "EMA/CHMP/458101/2016，2019-07-01 生效",
        "第 4.3、4.4、4.7 节及附录 1",
        "补充核对平台与版本、系统及药物参数来源，以及评价证据是否支持拟用场景。",
        "https://www.ema.europa.eu/en/documents/scientific-guideline/guideline-reporting-physiologically-based-pharmacokinetic-pbpk-modelling-and-simulation_en.pdf#page=6",
    ),
    "ICH-M15": _ref(
        "ICH", "模型引导的药物研发一般原则（M15）", "Step 4，2026-01-29",
        "第 2、3、4.2 节及附录 2",
        "核实预期用途、模型评价和分析报告。境内适用须另查研究开始日期及 NMPA 2026 年第 119 号公告。",
        "https://www.ema.europa.eu/en/documents/scientific-guideline/ich-m15-guideline-general-principles-model-informed-drug-development-step-5_en.pdf#page=12",
    ),
    "ICH-M12": _ref(
        "ICH", "药物相互作用研究（M12）", "Step 4，2024-05-21",
        "第 7.5.2 节",
        "限于使用 PBPK 预测酶或转运体相关药物相互作用的情形，核对模型目的和证据来源。",
        "https://database.ich.org/sites/default/files/ICH_M12_Step4_Guideline_2024_0521.pdf#page=57",
    ),
    "CDE-2023-24-PEDIATRIC-PBPK": _ref(
        _CDE, "生理药代动力学模型在儿科人群药物研发中应用的技术指导原则", "2023 年第 24 号通告",
        "第三章（一）至（四）及第四章",
        "仅限儿科 PBPK 应用。核对年龄层、系统参数来源、验证、稳健性和外推局限。",
        "https://www.cnpharm.com/upload/resources/file/2023/03/29/134974.pdf#page=6",
        notice="https://www.cde.org.cn/main/news/viewInfoCommon/c1ccd4f7d92531ead702938347b75874",
    ),
    "CDE-2025-29-ER": _ref(
        _CDE, "药物暴露-效应关系研究技术指导原则", "2025 年第 29 号通告",
        "第四章（一）至（四）及第六章（四）、（五）、（七）",
        "核对分析数据、暴露指标、效应终点和混杂因素。监管递交报告另核排除理由、评价与局限。",
        "https://www.cnpharm.com/upload/resources/file/2025/07/31/175635.pdf#page=15",
        notice="https://www.cnpharm.com/c/2025-07-31/1077189.shtml",
    ),
    "FDA-ER-2003": _ref(
        "FDA", "暴露与效应关系的研究设计、数据分析和监管应用", "2003 年 4 月终稿",
        "第 VI、VII 节",
        "补充核对暴露与效应模型、假设和报告中的可追溯信息。",
        "https://www.fda.gov/media/71277/download#page=22",
    ),
    "NMPA-2024-130-M12": _ref(
        _NMPA, "关于适用 ICH M12 指导原则及问答文件的公告", "2024 年第 130 号公告",
        "第一项",
        "适用于自 2024-10-29 起开始的相关药物相互作用研究，以试验记录时间点为准。",
        "https://english.nmpa.gov.cn/2025-02/19/c_1073626.htm",
        notice="https://www.hunan.gov.cn/zqt/zcsd/202411/t20241104_33491842.html",
    ),
    "NMPA-2026-119-M15": _ref(
        _NMPA, "关于适用 ICH M15 指导原则的公告", "2026 年第 119 号公告",
        "第一项",
        "境内适用起点为 2027-06-08，以相关研究开始日期核对。此前或日期不明时请保留国际补充标识。",
        "https://yjj.sh.gov.cn/qtgzwj/20261210/ae96614ecffa4f9099f4b926b5349789.html",
        notice="https://www.nmpa.gov.cn/xxgk/ggtg/ypggtg/ypqtggtg/20261209165628139.html",
    ),
}


def references_for(ids):
    """Resolve trusted metadata only. An unrecognized ID requires correction."""
    if not isinstance(ids, (tuple, list)):
        raise ValueError("referenceIds")
    if any(not isinstance(k, str) or k not in REFERENCES for k in ids):
        raise ValueError("referenceIds")
    return [dict(REFERENCES[k], referenceId=k) for k in dict.fromkeys(ids)]


def guide_prompt(*, budget=None, ids=None):
    """Whole citation rows in priority order; no source URLs as prompt content."""
    header = ("\n本轮可用依据摘要。先核查报告用途、地区、人群及日期，地区不明优先中国 NMPA、CDE。"
              "仅有国际依据的额外提示标国际补充，建议 Warning、standard。"
              "匹配时在意见 referenceIds 写下列编号。仅据实说明已核范围，避免声称查阅全文。\n")
    sources = references_for(list(REFERENCES) if ids is None else ids)
    if not sources or budget is not None and (type(budget) is not int or budget < len(header.encode())):
        return ""
    pieces = []
    used = len(header.encode())
    for ref in sources:
        line = (f"{ref['referenceId']} {ref['label']} {ref['title']} {ref['version']} "
                f"{ref['section']}。{ref['relevance']}\n")
        size = len(line.encode())
        if budget is not None and size+used > budget:
            continue
        pieces.append(line)
        used += size
    return header + "".join(pieces) if pieces else ""
