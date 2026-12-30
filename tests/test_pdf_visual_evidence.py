"""Small independent fixtures for the reading protocol and the evidence hand-off."""

from __future__ import annotations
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
    visual_units,
    strict_json,
)
from server.ai.vision_checks import validate_sources
from server.ai.semantic import verify_candidates, EvidenceError
from server.ai.units import TextUnit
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
    raw = {"kind": "figure", "label": "Flow", **obj}
    parsed = decode_pages(package(raw), [7])[7]["blocks"][0]
    assert parsed == raw
    assert [r[1] for r in parsed["rows"]].count("N=22") == 2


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
    raw = {"pages": [{"id": f"U{i}", "status": "ok", "blocks": [b]}
                     for i, b in enumerate((a, b), 1)]}
    records = decode_pages(json.dumps(raw), [1, 2])
    index = SimpleNamespace(documentVersion="d", units=[], _unit_map={})
    pipe = SimpleNamespace(query=SimpleNamespace(index=index))
    units = visual_units(pipe, {1: {"regions": []}, 2: {"regions": []}}, records, {1: {}, 2: {}})
    assert records[2]["blocks"] == [b] and "Responders" not in str(records[2])
    assert all("Responders" not in u.text for u in units if u.page == 2)
    assert len([u for u in units if "Both arms" in u.text]) == 2


def test_provider_flags_cannot_create_a_printed_reference():
    source = TextUnit(PREFIX + "7-1-1", 7, 0, 0, "paragraph", "name")
    request = {"_printedRef": True, "category": "题注", "severity": "Warning", "minTier": "standard",
               "reason": "请核对名称。", "source": {"id": "U7", "quote": "name"}}
    result = verify_candidates([request], {"U7": (source, "name")}, {})
    assert "_printedRef" not in str(result)
    assert result["findings"][0]["source"]["extractedBy"] == "vision"
    for wrong in (None, [], [{}, {}]):
        assert not verify_candidates([dict(request, source=wrong)], {"U7": (source, "name")}, {})["findings"]


def test_visual_quote_requires_the_read_page_and_local_position():
    quote = "Figure 1 Patient disposition"
    uid = PREFIX + "2-1-title"
    loc = SimpleNamespace(pageNo=2, source="vision", excerpt=quote)
    idx = SimpleNamespace(get_unit=lambda k: loc if k == uid else None)
    records = {2: {"status": "ok"}}
    source = {"unitId": uid, "page": 2, "excerpt": quote}
    validate_sources([source], idx, records)
    for changed in ({"page": 1}, {"excerpt": "Figure 9"}, {"unitId": uid + "-other"}):
        with pytest.raises(EvidenceError):
            validate_sources([{**source, **changed}], idx, records)
    records[2]["status"] = "unclear"
    with pytest.raises(EvidenceError):
        validate_sources([source], idx, records)


def test_caption_fragments_are_bound_only_on_the_same_column_and_baseline():
    def line(t, x, y):
        return SimpleNamespace(excerpt=t, zone="body", bbox=dict(x0=x, x1=x + 14, y0=y, y1=y + 10))

    assert _caption_run(line("表 2", 30, 10), line("名称", 54, 10)) == KIND_TABLE_CAPTION
    assert _caption_run(line("图 A-2", 30, 10), line("名称", 54, 10)) == KIND_FIGURE_CAPTION
    assert _caption_run(line("图 2", 30, 10), line("正文", 250, 10)) is None
    assert _caption_run(line("图 2", 30, 10), line("正文", 54, 30)) is None


@pytest.mark.parametrize("name", ["流转路径", "上游", "路径", "Path", "Parent", "From group"])
def test_flow_node_repeated_on_multiple_edges_is_preserved_verbatim(name):
    actual = {
        "columns": [name, "框内文字"],
        "rows": [
            ["顶端", "N=89 Enrolled"],
            ["N=89 Enrolled→Group A", "N=44 Group A"],
            ["N=89 Enrolled→Group B", "N=45 Group B"],
        ],
    }
    packet = {"kind": "figure", "label": "Flow", **actual}
    observed = decode_pages(package(packet), [7])[7]["blocks"][0]
    assert observed == packet and len(observed["rows"]) == 3
