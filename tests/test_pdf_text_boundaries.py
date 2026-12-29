"""Regression cases for rules applied to PDF lines with lost layout."""

from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))

from server.ai import NumericChecker, StructureChecker, TextChecker, build_units
from server.ai.pipeline import _unit
from server.ai.units import DocumentText


def pdf_lines(*texts):
    """Use the production line classifier with synthetic PDF anchors."""
    units = []
    for line, text in enumerate(texts, 1):
        anchor = SimpleNamespace(locationId=f"loc-pdf-line-1-{line}", excerpt=text, source="text")
        units.append(_unit(anchor, 1, line))
    return DocumentText(units=units, page_count=1)


def hits(checker, doc, rule):
    return [item for item in checker.check(doc).findings if item["ruleId"] == rule]


def test_dotted_abbreviation_keeps_actual_punctuation_issue():
    text = "Record the units, e.g., hours, i.e., elapsed time. Do it., Then repeat."
    issues = hits(TextChecker(), pdf_lines(text), "AI02-PUNCT-DUP")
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
    assert not hits(TextChecker(), doc, "AI02-FRAGMENT")


@pytest.mark.parametrize("end", ["Discussion", "•"])
def test_real_heading_or_empty_bullet_leaves_fragment(end):
    doc = pdf_lines("The missing data included:", end)
    (issue,) = hits(TextChecker(), doc, "AI02-FRAGMENT")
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
    assert not hits(StructureChecker(), doc, "AI03-DUP-PARA")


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
    (issue,) = hits(StructureChecker(), doc, "AI03-DUP-PARA")
    assert issue["source"]["line"] == 4
    assert issue["related"][0]["line"] == 7


def test_isolated_duplicate_short_prose_is_retained():
    text = "All records were validated"
    (issue,) = hits(StructureChecker(), pdf_lines(text, text), "AI03-DUP-PARA")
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
    (issue,) = hits(StructureChecker(), doc, "AI03-DUP-PARA")
    assert issue["source"]["excerpt"] == repeated


def test_long_row_labels_embedded_between_statistics():
    label = "Participants who attended both visits during the follow-up period"
    doc = pdf_lines(
        "Arm", "14 (70.0)", label, "10 (50.0)", "3 (15.0)", "8 (40.0)", label, "11 (55.0)", "9 (45.0)"
    )
    assert not hits(StructureChecker(), doc, "AI03-DUP-PARA")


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
    (issue,) = hits(StructureChecker(), doc, "AI03-DUP-PARA")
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
    assert not hits(NumericChecker(), build_units([{"text": text}]), "AI04-CALC-PCT")


def test_mismatch_is_reported_only_against_its_own_bracketed_percentage():
    text = "Samples were lost in 2/10 [20%] and 3/8 [25%] of observations."
    (issue,) = hits(NumericChecker(), pdf_lines(text), "AI04-CALC-PCT")
    assert "3 ÷ 8 = 37.5%" in issue["reason"]
    assert "标注为 25%" in issue["reason"]
    assert issue["source"]["offset"] == text.index("3/8")


def test_two_wrong_pairs_in_same_sentence_keep_both_offsets():
    text = "Reported 40% (3/10) and 2/4 (35%) compared with 30% (3/10)."
    items = hits(NumericChecker(), pdf_lines(text), "AI04-CALC-PCT")
    assert [item["source"]["offset"] for item in items] == [text.index("3/10"), text.index("2/4")]


@pytest.mark.parametrize("text", ["(1,000/2,000, 42%)", "(42%; 1,000/2,000)", "1,000÷2,000＝42％"])
def test_mismatch_in_an_explicit_pair_preserves_thousands(text):
    (issue,) = hits(NumericChecker(), build_units([{"text": text}]), "AI04-CALC-PCT")
    assert "1,000 ÷ 2,000 = 50.0%" in issue["reason"]
