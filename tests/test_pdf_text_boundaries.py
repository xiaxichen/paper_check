"""Receipt and location fidelity for AI-reviewed PDF text with lost layout."""

from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))

from server.ai.semantic import verify_candidates
from server.ai.receipt_contract import validate_receipts
from server.ai.review_plan import Target
from server.ai.review_tools import calculate
from server.ai.pipeline import _unit
from server.ai.units import DocumentText


def pdf_lines(*texts):
    """Use the production line classifier with synthetic PDF anchors."""
    units = []
    for line, text in enumerate(texts, 1):
        anchor = SimpleNamespace(locationId=f"loc-pdf-line-1-{line}", excerpt=text, source="text")
        units.append(_unit(anchor, 1, line))
    return DocumentText(units=units, page_count=1)


def verify(doc, *opinions):
    fragments = {f"U{n}": (u, u.text) for n, u in enumerate(doc.units, 1)}
    targets = [Target(k, "main", (k,)) for k in fragments]
    decisions = {r["source"]["id"] for r in opinions}
    rows = [{"id": k, "verdict": "issue" if k in decisions else "clear",
             "evidence": [{"id": k, "quote": text}]} for k, (_, text) in fragments.items()]
    receipts, errors = validate_receipts({"batch": "test", "receipts": rows}, "test", targets, fragments)
    assert not errors and len(receipts) == len(doc.units)
    reply = verify_candidates(opinions, fragments, {}, targets=targets, receipts=receipts)
    assert all(c["status"] == "accepted" for c in reply["candidates"])
    return reply["findings"]


def opinion(doc, first, other=None, *, quote=None, category="疑似重复", reason="AI 判断两处需对照。"):
    return {"category": category, "reason": reason, "severity": "Warning", "minTier": "standard",
            "source": {"id": f"U{first}", "quote": quote or doc.units[first-1].text},
            "related": [] if not other else [{"id": f"U{other}", "quote": doc.units[other-1].text}]}


def test_dotted_abbreviation_keeps_actual_punctuation_issue():
    text = "Record the units, e.g., hours, i.e., elapsed time. Do it., Then repeat."
    doc = pdf_lines(text)
    issues = verify(doc, opinion(doc, 1, quote="., Then", category="标点"))
    assert [item["source"]["offset"] for item in issues] == [text.index("., Then")]


@pytest.mark.parametrize(
    "lines",
    [
        (
            "The following reasons applied:",
            "•",
            "Records were incomplete,",
            "•",
            "Samples were missing.",
        ),
        ("Select a single colour:", "•", "Blue", "•", "Green"),
        ("Results for both groups were similar,", "respectively."),
        ("The response was higher in group A (7/10,", "70%)."),
        ("Additional observations:", "None."),
    ],
)
def test_short_final_line_or_list_continues_the_text(lines):
    doc = pdf_lines(*lines)
    assert doc.units[1].kind == "heading"
    assert [u.text for u in doc.units] == list(lines) and verify(doc) == []


@pytest.mark.parametrize("end", ["Discussion", "•"])
def test_real_heading_or_empty_bullet_leaves_fragment(end):
    doc = pdf_lines("The missing data included:", end)
    issue, = verify(doc, opinion(doc, 1, 2, category="疑似残句", reason="冒号后需要核对。"))
    assert "冒号" in issue["reason"]
    assert issue["related"][0]["excerpt"] == end


def test_repeated_pdf_table_cells_are_not_paragraphs():
    doc = pdf_lines(
        "Visit code",
        "Arm",
        "Baseline sample size",
        "12 (60.0)",
        "8 (40.0)",
        "Control",
        "Baseline sample size",
        "12 (60.0)",
        "5 (25.0)",
        "Follow-up",
    )
    assert doc.units[2].kind == doc.units[3].kind == "paragraph"
    assert verify(doc) == []


def test_short_complete_sentences_in_table_area_are_still_checked():
    sentence = "Sampling was delayed."
    doc = pdf_lines(
        "Group code",
        "Arm",
        "Visits",
        sentence,
        "12 (60.0)",
        "8 (40.0)",
        sentence,
        "Control",
        "Counts",
        "Total",
    )
    issue, = verify(doc, opinion(doc, 4, 7))
    assert issue["source"]["line"] == 4
    assert issue["related"][0]["line"] == 7


def test_isolated_duplicate_short_prose_is_retained():
    text = "All records were validated"
    doc = pdf_lines(text, text)
    issue, = verify(doc, opinion(doc, 1, 2))
    assert issue["source"]["excerpt"] == text


def test_dense_unpunctuated_prose_without_columns_is_retained():
    repeated = "The samples were thawed"
    doc = pdf_lines(
        "A technician checked every vial",
        "The labels were intact",
        repeated,
        "Each sample was inspected",
        "The measurements were recorded",
        repeated,
        "The results were exported",
        "The files were archived",
    )
    issue, = verify(doc, opinion(doc, 3, 6))
    assert issue["source"]["excerpt"] == repeated


def test_long_row_labels_embedded_between_statistics():
    label = "Participants who attended both visits during the follow-up period"
    doc = pdf_lines(
        "Arm", "14 (70.0)", label, "10 (50.0)", "3 (15.0)", "8 (40.0)", label, "11 (55.0)", "9 (45.0)"
    )
    assert verify(doc) == []


def test_list_titles_and_repeated_items_have_different_roles():
    title = "Storage conditions"
    item = "Keep the vials cool"
    doc = pdf_lines(
        title,
        "•",
        item,
        "•",
        item,
        "The site submitted its report.",
        title,
        "•",
        "Record the temperature.",
    )
    issue, = verify(doc, opinion(doc, 3, 5))
    assert issue["source"]["excerpt"] == item


@pytest.mark.parametrize(
    "text",
    [
        "80% of participants (8/10) met the criteria and 20% (2/10) did not.",
        "Visits in 9/10 [90%] and 3/4 [75%] of cases were completed.",
        "The rate was 80% (8/10) (95% CI: 50, 98) and 20% (2/10) in controls.",
        "4/5 subjects (95% confidence interval: 40–95).",
        "Median change -15% (2/5 subjects with prior treatment).",
        "甲组 3/5（60%）和乙组 1/5（20%）均符合要求。",
        r"Groups (1,250/2,500, 50\%) and (2/3; 66.7%).",
    ],
)
def test_matching_pairs_and_independent_percentages(text):
    assert verify(pdf_lines(text)) == []


def test_mismatch_is_reported_only_against_its_own_bracketed_percentage():
    text = "Samples were lost in 2/10 [20%] and 3/8 [25%] of observations."
    doc = pdf_lines(text)
    issue, = verify(doc, opinion(doc, 1, quote="3/8 [25%]", category="计算核实",
                                 reason="3 ÷ 8 = 37.5%，原文标注为 25%。"))
    assert "3 ÷ 8 = 37.5%" in issue["reason"]
    assert "标注为 25%" in issue["reason"]
    assert issue["source"]["offset"] == text.index("3/8")


def test_two_wrong_pairs_in_same_sentence_keep_both_offsets():
    text = "Reported 40% (3/10) and 2/4 (35%) compared with 30% (3/10)."
    doc = pdf_lines(text)
    items = verify(doc, opinion(doc, 1, quote="40% (3/10)"), opinion(doc, 1, quote="2/4 (35%)"))
    assert [item["source"]["offset"] for item in items] == [text.index("40%"), text.index("2/4")]


@pytest.mark.parametrize("text", ["(1,000/2,000, 42%)", "(42%; 1,000/2,000)", "1,000÷2,000＝42％"])
def test_mismatch_in_an_explicit_pair_preserves_thousands(text):
    doc = pdf_lines(text)
    request = {"id": "portion", "operation": "percent",
               "operands": [{"id": "U1", "quote": text, "value": n} for n in ("1,000", "2,000")]}
    result = calculate(request, {"U1": (doc.units[0], text)})
    assert result["status"] == "completed" and result["value"] == "50"
    assert [r["value"] for r in result["operands"]] == ["1,000", "2,000"]
    assert verify(doc) == []
