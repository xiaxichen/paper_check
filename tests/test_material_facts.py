"""Paired synthetic clinical facts with known scopes, values and source addresses."""
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "papercheck"), str(ROOT / "tests")]
from material_cases import examples, portable, word, workbook
from server.ai.material_facts import compare_rows
from server.material_read import plan_materials, read_material


def row(text, location="U1", fields=()):
    return {"text": text, "location": location, "fields": list(fields)}


def compare(a, b):
    return compare_rows([row(a)], [{"path": "资料/原始记录.docx", "rows": [row(b, "第 3 段")]}])


def read(tmp_path, data, path):
    temp = tmp_path / "snapshot"
    temp.write_bytes(data)
    return read_material(temp, path)


def test_shared_definition_and_same_name_attachments_use_the_correct_individual_study(tmp_path):
    items = []
    docs = {}
    for path, data in examples().items():
        if path.endswith(".txt"):
            continue
        snapshot = tmp_path / f"file-{len(items)}"
        snapshot.write_bytes(data)
        items.append({"file": snapshot, "path": path, "size": len(data)})
        docs[path] = read_material(snapshot, path)
    plan = plan_materials(items)
    assert [r["path"] for r in plan["reports"]] == [
        "01-临床/临床试验报告.docx", "02-药理/群体药代动力学报告.pdf"]
    findings = []
    for report in plan["reports"]:
        main = report["path"]
        refs = [r["path"] for r in report["references"]]
        assert set(refs) == {main.split("/")[0] + "/附表.xlsx", "共用/共用说明.docx"}
        findings.extend(compare_rows(docs[main]["rows"], [docs[p] for p in refs]))
    issue, = findings
    assert issue["sourceId"] == "第 4 段"
    assert issue["path"] == "01-临床/附表.xlsx"
    assert issue["location"] == "入组统计!B2"
    assert issue["severity"] == "Error"
    assert issue["excerpt"] == docs[issue["path"]]["rows"][1]["text"]
    assert "118" in issue["reason"] and "108" in issue["reason"]


@pytest.mark.parametrize("claim", [
    "本研究共纳入118例受试者。", "本研究共纳入 118 例（受试者）。", "本研究共入组 118 人。",
    "受试者总数为118名。", "总例数 118", "入组人数为118例。", "总计118例受试者入组。",
    "本次试验纳入了118位受试者。", "本研究最终纳入118名患者。", "受试者数为118。",
    "本研究入组数118。", "纳入病例数118例。",
])
def test_enrollment_claims_have_verbatim_xlsx_evidence(tmp_path, claim):
    ref = read(tmp_path, workbook([["指标", "人数（例）"], ["纳入", 108]]), "证据/数据.xlsx")
    issue, = compare_rows([row(claim, "U7")], [ref])
    assert issue["sourceId"] == "U7" and issue["severity"] == "Warning"
    assert issue["location"] == "入组统计!B2" and issue["path"] == ref["path"]
    assert issue["excerpt"] == ref["rows"][1]["text"]
    assert "118" in issue["reason"] and "108" in issue["reason"]


@pytest.mark.parametrize("label, value", [
    ("总例数", "108"), ("入组人数（例）", "108"), ("人数", "108"),
    ("受试者人数", "108人"), ("纳入", "108 名"), ("本研究共纳入 数量（例）", "108"),
])
def test_row_fields_keep_the_cell_address(label, value):
    table = row(f"{label}={value}", "统计!A2:C2", [{"location": "统计!C2", "label": label, "value": value}])
    issue, = compare_rows([row("本研究共纳入118例。")], [{"path": "随机.xlsx", "rows": [table]}])
    assert issue["location"] == "统计!C2" and issue["excerpt"] == table["text"]


@pytest.mark.parametrize("data,name,address", [
    (word("统计结果", table=[["指标", "数量", "单位"], ["纳入", 108, "例"]]), "结果.docx", "表 1 第 2 行 第 2 列"),
    (word("摘要", ["本次共入组108人。"]), "摘要.docx", "第 2 段"),
    (portable(["入组清单", "本研究共纳入108例受试者。"]), "清单.pdf", "第 1 页 第 2 行"),
    (workbook([["纳入人数", 108]]), "表.xlsx", "入组统计!B1"),
])
def test_native_evidence_from_each_supported_type(tmp_path, data, name, address):
    ref = read(tmp_path, data, name)
    issue, = compare_rows([row("本研究纳入118例。")], [ref])
    assert issue["location"] == address
    assert issue["excerpt"] in {r["text"] for r in ref["rows"]}
    assert issue["path"] == name


@pytest.mark.parametrize("claim,record,metric", [
    ("筛选了120人。", "筛选人数为126例。", "筛选"),
    ("完成研究共108例。", "完成人数为102例。", "完成"),
    ("共脱落10人。", "退出人数为12例。", "脱落"),
    ("全分析集（FAS）共118例。", "FAS人数108", "FAS"),
    ("符合方案集共118例。", "PPS=108", "PPS"),
    ("本研究共采集 1,200 条采样记录。", "采样记录数=1090", "采样记录"),
    ("浓度观测记录数为1024条。", "浓度观测记录总数为1000条。", "浓度观测记录"),
    ("给药剂量为10 mg。", "剂量=15 mg", "剂量"),
    ("平均体重为61.4 kg。", "体重均值=64.1 kg", "体重"),
    ("AUC0–t为120 ng·h/mL", "AUC0-t=108 ng·h/mL", "AUC"),
    ("AUC0–∞为120 ng·h/mL", "AUC0-inf=108 ng·h/mL", "AUC"),
    ("Cmax为12.3 ng/mL。", "峰浓度为15.1 ng/mL。", "Cmax"),
    ("肝清除率为6 L/h。", "肝清除率为8 L/h。", "CL"),
    ("CL/F=6 L/h。", "表观清除率为8 L/h。", "CL/F"),
    ("某药 CL=6 L/h。", "清除率=200 mL/min。", "换算"),
    ("A组共纳入118例。", "A组纳入108人。", "入组"),
    ("实测Cmax为10 ng/mL", "实测值Cmax=20 ng/mL", "Cmax"),
])
def test_distinct_metric_disagreements(claim, record, metric):
    issue, = compare(claim, record)
    assert metric in issue["reason"] and issue["excerpt"] == record


@pytest.mark.parametrize("claim,field,expected", [
    ("共采集1200条采样记录。", ["采样记录数", 1000, "条"], "采样记录"),
    ("给药剂量为10 mg。", ["剂量", 12, "mg"], "剂量"),
    ("体重为65 kg。", ["体重", 68, "kg"], "体重"),
    ("AUC0–t是120 ng·h/mL", ["AUC0-t", 130, "ng·h/mL"], "AUC"),
    ("峰浓度为13.0 ng/mL。", ["Cmax", 15, "ng/mL"], "Cmax"),
    ("清除率为6 L/h。", ["CL", 8, "L/h"], "CL"),
])
def test_metric_header_and_units_are_read_from_different_columns(tmp_path, claim, field, expected):
    ref = read(tmp_path, workbook([["参数", "数值", "单位"], field], "研究结果"), "数据.xlsx")
    issue, = compare_rows([row(claim)], [ref])
    assert expected in issue["reason"] and issue["location"] == "研究结果!B2"


@pytest.mark.parametrize("claim,record", [
    ("共纳入118例。", "入组人数118人。"),
    ("入组118例。", "入组人数 118.00。"),
    ("本研究共纳入118例。", "筛选108例。"),
    ("本研究共纳入118例。", "完成108人。"),
    ("本研究共纳入118例。", "脱落108例。"),
    ("本研究共纳入118例。", "随机分组108例。"),
    ("本研究共纳入118例。", "最终分析集108例。"),
    ("本研究共纳入118例。", "纳入建模108例。"),
    ("纳入118例。", "其中108例受试者发生不良事件。"),
    ("全分析集共118例。", "符合方案集共108例。"),
    ("SS共118例。", "PPS共108例。"),
    ("本研究计划纳入118例。", "入组人数108。"),
    ("本研究预计纳入118人。", "入组人数108。"),
    ("拟入组118例。", "纳入受试者108人。"),
    ("至少纳入118例。", "入组人数108。"),
    ("本研究纳入约118例。", "入组人数108。"),
    ("本研究纳入118例左右。", "入组人数108。"),
    ("本研究共纳入118例。", "入组率为108%。"),
    ("A组纳入118人。", "B组纳入108人。"),
    ("A组，纳入118人。", "B组，纳入108人。"),
    ("本研究共纳入118人。", "A队列入组108人。"),
    ("队列A入组118人。", "B队列入组108人。"),
    ("高剂量组入组118例。", "低剂量组入组108例。"),
    ("入组人数共118人。", "试验组入组108人。"),
    ("第一阶段共入组118人。", "第二阶段共入组108人。"),
    ("第1周期入组118人。", "第2周期入组108人。"),
    ("研究编号 SYN-001。纳入118例。", "试验编号 SYN-002。纳入108人。"),
    ("试验A纳入118例。", "试验B纳入108例。"),
    ("采样记录数1200条。", "浓度观测记录数1100条。"),
    ("总采样记录数1200条。", "每人采样记录数为12条。"),
    ("体重为65 kg。", "体重为65000 g。"),
    ("平均体重为65 kg。", "体重中位数=63 kg。"),
    ("平均体重为65 kg。", "平均体重为65.4 kg。"),
    ("给药剂量为10 mg。", "剂量为0.01g。"),
    ("给药剂量为10 mg。", "给药剂量为12 mg/kg。"),
    ("给药剂量为10 mg。", "给药剂量为20。"),
    ("本次给药剂量为10–20 mg。", "给药剂量为30 mg。"),
    ("口服给药剂量为10 mg。", "静脉给药剂量为20 mg。"),
    ("AUC0–t为120 ng·h/mL", "AUC0–∞为108 ng·h/mL"),
    ("AUC0–t为120 ng·h/mL", "AUC0–t为0.12 μg·h/mL"),
    ("Cmax为12.3 ng/mL。", "Cmax为12.34 ng/mL。"),
    ("Cmax为12.3 ng/mL。", "Cmax为0.0123 μg/mL。"),
    ("餐后Cmax为10 ng/mL", "空腹Cmax为20 ng/mL"),
    ("预测Cmax为10 ng/mL", "实测Cmax为20 ng/mL"),
    ("肝清除率为6 L/h。", "肾清除率为8 L/h。"),
    ("肝清除率为6 L/h。", "清除率为8 L/h。"),
    ("清除率为6 L/h。", "表观清除率为8 L/h。"),
    ("CL=6 L/h", "CL=100 mL/min"),
    ("CL=6 L/h", "CL=100 mL/min/kg"),
    ("CL=6 L/h", "Cmax=100 ng/mL"),
])
def test_unrelated_or_equivalent_facts_do_not_create_findings(claim, record):
    assert not compare(claim, record)


def test_multiple_studies_in_one_workbook_never_mix_rows(tmp_path):
    ref = read(tmp_path, workbook([["研究编号", "入组人数"], ["ST-001", 108], ["ST-002", 90]]), "附表.xlsx")
    rows = [row("研究编号 ST-001", "U1"), row("本研究纳入118例。", "U2"),
            row("研究编号 ST-002", "U3"), row("本研究纳入90例。", "U4")]
    result, = compare_rows(rows, [ref])
    assert (result["sourceId"], result["location"]) == ("U2", "入组统计!B2")
    assert "90" not in result["reason"]


def test_numeric_columns_outside_the_metric_and_group_are_not_pooled(tmp_path):
    ref = read(tmp_path, workbook([["组别", "纳入人数（例）", "基线年龄（岁）"],
                                   ["A", 108, 31], ["B", 95, 29]]), "附表.xlsx")
    issue, = compare_rows([row("A组纳入118人。"), row("B组纳入95人。", "U2")], [ref])
    assert issue["location"] == "入组统计!B2" and "A组" in issue["reason"]
    assert not compare_rows([row("本研究共纳入118人。")], [ref])


def test_separate_heading_keeps_scope_of_prose():
    main = [row("A组"), row("共入组118人。", "U2")]
    ref = {"path": "记录.docx", "rows": [row("B组"), row("共入组108人。", "P2")]}
    assert not compare_rows(main, [ref])
    ref["rows"][0]["text"] = "A组"
    result, = compare_rows(main, [ref])
    assert result["sourceId"] == "U2"


def test_rounded_volume_and_exact_mass_conversion_in_one_row():
    assert not compare("体重65.1 kg，给药剂量15 mg。", "体重65.13 kg，给药剂量0.015 g。")
    issue, = compare("体重65.1 kg，给药剂量15 mg。", "体重65.16 kg，给药剂量0.015 g。")
    assert "体重" in issue["reason"]


def test_repeated_values_do_not_form_a_cartesian_product():
    main = [row("本研究共入组118例。", f"U{i}") for i in range(2000)]
    ref = {"path": "明细.docx", "rows": [row("纳入108人。", f"第 {i} 段") for i in range(3000)]}
    hit, = compare_rows(main, [ref])
    assert hit["sourceId"] == "U0" and hit["location"] == "第 0 段"


def test_ambiguous_support_values_are_left_for_review():
    ref = {"path": "明细.docx", "rows": [row("纳入108人。", "第 1 段"), row("纳入118人。", "第 2 段")]}
    assert not compare_rows([row("纳入118人。")], [ref])


@pytest.mark.parametrize("title",["第一阶段","第一阶段。","第一阶段："])
def test_nested_arm_heading_never_discards_stage(title):
    def series(stage,n):
        return [row("研究编号 CL-101。"),row(stage),row("甲组"),row(f"共入组{n}例。")]
    main = series(title,118)
    for stage, expected in (("第一阶段",1),("第二阶段",0)):
        matches = compare_rows(main,[{"path":"乙.docx","rows":series(stage,108)}])
        assert len(matches)==expected
        if expected:
            assert "第一阶段" in matches[0]["reason"] and "甲组" in matches[0]["reason"]


def test_bare_study_number_pins_comparison_even_when_unlabelled():
    main = [row("研究编号 CL-101。"),row("共入组118例。")]
    def annex(study):
        return [{"path":"记录.docx","rows":[row(f"{study} 共入组108例。")]}]
    assert len(compare_rows(main,annex("CL-101")))==1
    assert not compare_rows(main,annex("CL-102"))
