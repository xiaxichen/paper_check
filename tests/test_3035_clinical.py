"""Offline clinical-review contracts. All examples and responses are fictitious.

The tests verify the evidence plumbing, scope and source register. They do not
establish clinical validity, sensitivity, specificity or professional approval.
"""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import sys
from urllib.parse import urlsplit

import pytest

sys.path[:0] = [str(Path(__file__).resolve().parents[1]/"papercheck"),str(Path(__file__).resolve().parent)]
from server.ai.clinical_review import catalog, prompt_for, references_for, selected_skills, skill_cards
from server.ai.guidance import REFERENCES, guide_prompt


def packed(value):
    return json.dumps(value,ensure_ascii=False,separators=(",",":")).encode()


KEYS = ("clinical", "ppk", "pbpk", "er")
PRIMARY = ("NMPA-2019-88", "CDE-2020-63-POP", "CDE-2020-59-MIDD", "CDE-2025-29-ER")
ORIGINAL = {"NMPA-2019-88", "ICH-E3", "CDE-2020-63-POP", "FDA-POP-2022", "CDE-2020-59-MIDD",
            "FDA-PBPK-2018", "EMA-PBPK-2018", "ICH-M15", "ICH-M12", "CDE-2023-24-PEDIATRIC-PBPK"}


def test_existing_ids_are_preserved_and_owning_notice_does_not_replace_technical_source():
    assert ORIGINAL <= set(REFERENCES)
    assert {i["referenceId"] for i in references_for(sorted(ORIGINAL))} == ORIGINAL
    domestic = [i for i in REFERENCES if i.startswith(("CDE-","NMPA-"))]
    for key,ref in REFERENCES.items():
        assert ref["kind"]==("domestic" if key in domestic else "international")
        assert ref["label"]==("国内依据" if key in domestic else "国际补充依据")
        assert all(ref[k].strip() for k in ("title","section","version","relevance","organization"))
        for field in ("sourceRef","noticeRef"):
            if field in ref:
                url=urlsplit(ref[field])
                assert url.scheme=="https" and url.hostname in {
                    "www.cqn.com.cn","www.cnpharm.com","www.cde.org.cn","english.nmpa.gov.cn",
                    "yjj.sh.gov.cn","www.hunan.gov.cn","www.nmpa.gov.cn","database.ich.org",
                    "www.fda.gov","www.ema.europa.eu"}
    for prefix in ("ICH-M12","ICH-M15"):
        assert REFERENCES[prefix]["kind"]=="international"
        assert ".pdf" in REFERENCES[prefix]["sourceRef"]
    assert "2027-06-08" in REFERENCES["NMPA-2026-119-M15"]["relevance"]
    assert "研究开始日期" in REFERENCES["ICH-M15"]["relevance"]
    assert "2024-10-29" in REFERENCES["NMPA-2024-130-M12"]["relevance"]
    assert "受理" in REFERENCES["NMPA-2019-88"]["relevance"]
    assert "儿科" in REFERENCES["CDE-2023-24-PEDIATRIC-PBPK"]["relevance"]
    assert "2025" in REFERENCES["CDE-2025-29-ER"]["version"]
    assert "混杂" in REFERENCES["CDE-2025-29-ER"]["relevance"]


@pytest.mark.parametrize("bad",["ICH-E3",None,42,True,{},["ICH-E3",{}],["UNKNOWN"],["https://example.invalid"]])
def test_unknown_or_supplied_metadata_never_enters_reference_register(bad):
    with pytest.raises(ValueError):
        references_for(bad)
    assert selected_skills(bad)==[]
    assert skill_cards(bad)==[]


def test_only_explicit_ids_can_select_a_card_or_reference():
    assert selected_skills(["ppk","ppk","er","other","clinical",None,{}])==["ppk","er","clinical"]
    assert selected_skills("PPK PBPK 文稿包含药代术语")==[]
    assert skill_cards(["ppk","unsupported"])==[]
    assert skill_cards(["er","er"])[0]["id"]=="er"
    assert len(skill_cards(["er","er"]))==1
    assert len(references_for(["ICH-E3","ICH-E3"]))==1
    before = deepcopy(catalog())
    external = catalog()
    external[0]["checks"].append("UNTRUSTED")
    external[0]["references"][0]["version"]="UNTRUSTED"
    external[0]["referenceIds"].clear()
    temporary=skill_cards(["ppk"])
    temporary[0]["checks"][0]="UNTRUSTED"
    temporary[0]["referenceIds"].clear()
    cite=references_for(["NMPA-2019-88"])
    cite[0]["section"]="UNTRUSTED"
    assert catalog()==before
    assert b"UNTRUSTED" not in packed(skill_cards(["ppk"]))


@pytest.mark.parametrize(("key","ref","terms"),[
    ("clinical","NMPA-2019-88",("分析集","分母","退出","事件数")),
    ("ppk","CDE-2020-63-POP",("BLQ","CL/F","VPC","IPRED","收缩","记录数")),
    ("pbpk","CDE-2020-59-MIDD",("版本","外推","验证","独立","预测/实测","儿科")),
    ("er","CDE-2025-29-ER",("Cavg,ss","暴露窗口","终点","时间","混杂","因果")),
])
def test_scenarios_include_concrete_checks_and_counterexamples(key,ref,terms):
    by_id={row["id"]:row for row in catalog()}
    assert tuple(by_id)==KEYS
    card=by_id[key]
    assert len(card["checks"])>=5 and len(card["counterexamples"])>=2
    assert card["referenceIds"][0]==ref
    assert [r["referenceId"]for r in card["references"]]==card["referenceIds"]
    assert all(card[k] for k in ("scope","name","limit","example","directions"))
    assert all(term in packed(card).decode() for term in terms)
    wire,=skill_cards([key])
    assert wire["checks"]==card["checks"]
    assert wire["referenceIds"]==card["referenceIds"]
    assert len(wire["sourceNotes"])==len(card["referenceIds"])
    for number,label in zip(wire["referenceIds"],wire["sourceNotes"]):
        assert number in label and REFERENCES[number]["section"] in label
        assert REFERENCES[number]["version"] in label
    assert "https://" not in packed(wire).decode()


@pytest.mark.parametrize("stage",["main","material","relation","synthesis","recheck","chat"])
def test_prompt_budget_and_nonclinical_choice(stage):
    for selected in [[],["clinical"],["er","ppk"],list(KEYS),["unknown"],["ppk","malicious"]]:
        for budget in [0,1,340,499,500,950,1200,1600,3500,5200,7500]:
            clean=prompt_for(stage,budget=budget,selected=selected)
            assert len(clean.encode())<=budget
            assert "malicious" not in clean and "https://" not in clean
            if budget<500:
                assert not clean
            elif stage=="chat":
                assert "skillRequests" not in clean and "assessment." not in clean
                assert "checkedScope" not in clean and "sourceRef" not in clean
            else:
                assert "可多选或不用" in clean
                if budget>=950:
                    assert "skillRequests" in clean and "skillResults" in clean
                    assert "clinicalSkills" in clean and "referenceIds" in clean
                    assert "Warning" in clean and "standard" in clean and "国际补充" in clean
                if budget>=1200:
                    assert "checkedScope" in clean and "uncertain" in clean
    assert prompt_for("unknown",budget=7500)==""
    assert prompt_for(stage,budget=None)==""


def test_compact_and_full_reference_windows_never_truncate_a_reference():
    for budget in [0,330,700,1500,3500,5200,7500]:
        prompt=guide_prompt(budget=budget)
        assert len(prompt.encode())<=budget
        assert "https://" not in prompt
        for key,row in REFERENCES.items():
            if key+" " in prompt:
                assert row["title"] in prompt and row["relevance"] in prompt
        for keys in (KEYS,KEYS[:2],["er"],["ppk","er"]):
            cards=skill_cards(keys,budget=budget)
            if cards:
                assert len(packed(cards))<=budget
                assert [i["id"]for i in cards]==list(keys)
                for i in cards:
                    assert len(i["sourceNotes"])==len(i["referenceIds"])
                    assert all(k in REFERENCES for k in i["referenceIds"])
    assert not guide_prompt(ids=[])
    with pytest.raises(ValueError):
        guide_prompt(ids=["unknown"],budget=1500)
    domain=prompt_for("synthesis",budget=3500)
    assert all(k in domain for k in PRIMARY)
    for k in PRIMARY:
        assert REFERENCES[k]["relevance"] in domain
    assert "2027-06-08" in domain and "2024-10-29" in domain
    assert "儿科" in domain
