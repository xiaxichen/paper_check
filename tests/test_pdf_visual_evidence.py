"""Small independent fixtures for the reading protocol and the evidence hand-off."""

from __future__ import annotations
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
import json
import sys
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))

from server.ai.vision_records import (
    PREFIX,
    decode_pages,
    _fold,
    _join_continuations,
    strict_json,
)
from server.ai.vision_checks import flow_counts, normalize_result, check_cross_reference, _printed
from server.ai.pipeline import _caption_run
from server.ai.units import KIND_FIGURE_CAPTION, KIND_TABLE_CAPTION


def block(name="Table 1"):
    return dict(kind="table", label=name, columns=["Group", "N"], rows=[["control", "11"]])


def package(*tables):
    return json.dumps({"pages": [dict(id="U7", status="ok", blocks=list(tables))]})


def test_accept_empty_note_not_free_form_provider_metadata():
    assert decode_pages(package(dict(block(), note="")), [7])[7]["blocks"] == [block()]
    for k in (
        dict(note="Visit another file"),
        dict(tool="shell"),
        dict(image_url="https://example.invalid"),
    ):
        with pytest.raises(ValueError):
            decode_pages(package(dict(block(), **k)), [7])


@pytest.mark.parametrize(
    "line", [["control"], ["control", "11", "22"], ["control", 11], ["bad\0", "11"]]
)
def test_non_rectangular_or_untyped_grid_rejected(line):
    with pytest.raises(ValueError):
        decode_pages(package(dict(block(), rows=[line])), [7])


def test_illegible_cell_not_converted_to_confirmed_zero():
    d = decode_pages(package(dict(block(), rows=[["control", None]])), [7])[7]
    assert d["status"] == "unclear" and d["blocks"][0]["rows"] == [["control", ""]]


@pytest.mark.parametrize("raw", ['{"pages":[],"pages":[1]}', '{"row":{"n":1,"n":2}}', '{"x":NaN}'])
def test_duplicate_keys_or_invalid_json_values(raw):
    with pytest.raises(ValueError):
        strict_json(raw)


def test_identifiers_are_bound_locally_even_for_reverse_order():
    pages = [dict(status="ok", id=f"U{n}", blocks=[block(f"表{n}")]) for n in [9, 7]]
    read = lambda: decode_pages(json.dumps({"pages": pages}), [7, 9])
    assert read()[7]["blocks"][0]["label"] == "表7"
    pages[0]["id"] = "U7"
    with pytest.raises(ValueError):
        read()
    pages[0]["id"] = "U4"
    with pytest.raises(ValueError):
        read()


def test_time_range_keeps_the_unit_and_distinguishes_signs():
    assert _fold("AUC₀₋₃₆ₕ,mg·h/L") == _fold("AUC0-36 h，mg·h/L")
    assert _fold("1.50 ± 0.5") != _fold("1.50 + 0.5")
    assert _fold("−1.50") != _fold("1.50")
    assert _fold("AUC₀₋₃₆ₕ,mg·h/L") != _fold("AUC₀₋₃₆, h·mg·h/L")


@pytest.mark.parametrize(
    "up,down",
    [
        ("上接来源", "下连/分支去向"),
        ("来源/父节点", "流向/分支说明"),
        ("Parent", "Connections"),
        ("来源", "连线关系"),
    ],
)
def test_links_do_not_generate_extra_patient_nodes(up, down):
    obj = {
        "columns": ["区域", "节点原文", up, down],
        "rows": [
            ["main", "N=44 enrolled", "start", "N=22 + N=22"],
            ["A", "N=22", "N=44", "N=20"],
            ["B", "N=22", "N=44", "N=19"],
            ["A", "N=20", "N=22", ""],
            ["B", "N=19", "N=22", ""],
        ],
    }
    assert flow_counts(obj) == Counter(["44", "22", "22", "20", "19"])


def test_duplicated_subheaders_before_continuation_stay_on_original_page():
    sub = ["Both arms", "% (n/N) (95% CI)", "% (n/N) (95% CI)"]
    a = {
        "kind": "table",
        "label": "Table 5",
        "columns": ["", "Week 1", "Week 2"],
        "rows": [sub, ["Responders", "80%", "85%"]],
    }
    b = {
        "kind": "table",
        "label": "",
        "columns": a["columns"],
        "rows": [sub, ["", "(65,90)", "(68,99)"]],
    }
    records = {1: {"blocks": [a]}, 2: {"blocks": [b]}}
    _join_continuations(records, {2: {"regions": [{"kind": "table", "continuesFrom": 1}]}})
    assert b["continuesFrom"] == 1 and b["continuedRow"] == "Responders" and b["continuedRowIndex"] == 2
    assert b["rows"][0] == sub and b["rows"][1][0] == ""


def test_provider_cannot_promote_non_numeric_single_source_into_a_verified_ref():
    r = normalize_result(
        {"_printedRef": True, "category": "前后矛盾", "source": [{"id": "U7", "quote": "name"}]}
    )
    assert not r.get("_printedRef") and r["source"]["id"] == "U7"
    with pytest.raises(ValueError):
        normalize_result({"source": [{}, {}]})


def test_nearby_exhibit_reference_requires_the_printed_title_and_shared_content():
    quote = "Figure 1 Patient disposition"
    title = SimpleNamespace(pageNo=2, source="text", kind="page_line", zone="body", excerpt=quote)
    native = SimpleNamespace(
        unit_id="loc-pdf-line-1-6", page=1, text="There were 42, 27, 16 people (Figure 9)."
    )
    header = SimpleNamespace(unit_id=PREFIX + "2-1-0", page=2)
    idx = SimpleNamespace(units=[title], get_unit=lambda _: title)
    assert _printed(idx, header, quote) is title
    assert _printed(idx, header, quote + " x") is None
    plan = {2: {"regions": [{"kind": "figure", "label": "1"}]}}
    records = {
        2: {"blocks": [{"label": quote, "kind": "figure", "rows": [["N=42"], ["N=27"], ["N=16"]]}]}
    }
    row = {"source": {"id": "U1", "quote": "Figure 9"}}
    finding = {
        "source": {"excerpt": "Figure 9"},
        "related": [{"page": 2, "unitId": "title", "excerpt": quote}],
    }
    pipe = SimpleNamespace(query=SimpleNamespace(index=idx))

    def check():
        check_cross_reference(row, finding, {"U1": (native, native.text)}, pipe, plan, records)

    check()
    assert finding["category"] == "引文编号" and "图9" in finding["reason"]
    native.text = "There were 16 people (Figure 9)."
    with pytest.raises(ValueError):
        check()
    native.text = "There were 42, 27, 16 people (Figure 1)."
    finding["source"]["excerpt"] = "Figure 1"
    with pytest.raises(ValueError):
        check()


def test_caption_fragments_are_bound_only_on_the_same_column_and_baseline():
    def line(t, x, y):
        return SimpleNamespace(excerpt=t, zone="body", bbox=dict(x0=x, x1=x + 14, y0=y, y1=y + 10))

    assert _caption_run(line("表 2", 30, 10), line("名称", 54, 10)) == KIND_TABLE_CAPTION
    assert _caption_run(line("图 A-2", 30, 10), line("名称", 54, 10)) == KIND_FIGURE_CAPTION
    assert _caption_run(line("图 2", 30, 10), line("正文", 250, 10)) is None
    assert _caption_run(line("图 2", 30, 10), line("正文", 54, 30)) is None


@pytest.mark.parametrize("name", ["流转路径", "上游", "路径", "Path", "Parent", "From group"])
def test_flow_node_repeated_on_multiple_edges_counts_once(name):
    actual = {
        "columns": [name, "框内文字"],
        "rows": [
            ["顶端", "N=89 Enrolled"],
            ["N=89 Enrolled→Group A", "N=44 Group A"],
            ["N=89 Enrolled→Group B", "N=45 Group B"],
        ],
    }
    assert flow_counts(actual) == Counter(["89", "44", "45"])
