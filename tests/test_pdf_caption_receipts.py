"""Offline coverage controls for gated text-only caption directories and strict page receipts."""
import json
from pathlib import Path
import sys

import pymupdf
import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"papercheck"))
from server import pdfvision
from server.ai.pdf_review import _read_prompt
from server.ai.vision_checks import page_receipt
from server.ai.vision_records import decode_pages
from server.ai.full_review import _pieces
from server.ai.review_plan import Target
from types import SimpleNamespace
sys.path.insert(0, str(Path(__file__).parent))
from test_pdf_independent import review
from server.ai.units import TextUnit
from server.ai.vision_records import strict_json
from server.review_diagnostics import ReviewFormatError, parse_review

TITLES = ("Figure 1 Population summary", "Figure 2 Visit schedule")


def directory(tmp_path, *, graphic=False, heading="List of figures", line_type="text", extra=()):
    source = tmp_path/"synthetic.pdf"
    rows = [heading,*TITLES,*extra]
    with pymupdf.open() as pdf:
        page=pdf.new_page()
        lines=[]
        for i,text in enumerate(rows):
            page.insert_text((48,45+25*i),text)
            lines.append(dict(text=text,zone="body",source=line_type,lineNo=i+1,
                              bbox=dict(x0=48,y0=31+25*i,x1=200,y1=46+25*i)))
        if graphic:
            page.draw_rect(pymupdf.Rect(30,135,420,340))
        pdf.save(source)
    parsed=dict(pageNo=1,width=595,height=842,status="ok",textLines=lines)
    plan={item["page"]:item for item in pdfvision.plan_pages(dict(pages=[parsed]))}
    return source, plan


def rows(names=TITLES):
    return dict(status='ok',blocks=[dict(kind='text',label="List of figures",
                                  columns=["Printed title"],rows=[[t] for t in names])])


def test_caption_page_is_identified_by_the_model_and_still_needs_page_receipts(tmp_path, review):
    source, plan = directory(tmp_path)
    assert plan[1]["kinds"] == ["figure", "layout"]
    prompt = _read_prompt([1])
    assert "目录" in prompt["messages"][0]["content"]
    assert "目录" not in prompt["messages"][1]["content"]
    def copy_page(path, *args):
        path.write_bytes(source.read_bytes())
    def classify(phase, units, response):
        if phase == "read":
            response["pages"] = [{**rows(), "id": "U1", "pageRole": "directory"}]
    _, task, calls = review(create_pdf=copy_page, respond=classify)
    visual = task["coverage"]["pdfVision"]
    assert visual["details"][0]["captionDirectory"] and visual["reviewedPages"] == [1]
    assert ("read", (1,)) in calls and ("audit", (1,)) in calls


@pytest.mark.parametrize("kwargs", [dict(graphic=True), dict(heading="Figures"), dict(line_type="ocr"),
    dict(extra=("x y z 100 200",)), dict(extra=(TITLES[0],))])
def test_heading_does_not_suppress_images_or_manufacture_an_acknowledgment(tmp_path, kwargs):
    source, _ = directory(tmp_path, **kwargs)
    assert pdfvision.render_png(source, 1).startswith(b"\x89PNG")
    packet = {"pages": [{**rows(), "id": "U1", "pageRole": "mixed", "missing": "图中标注无法辨认。"}]}
    page = decode_pages(json.dumps(packet), [1])[1]
    assert page["status"] == "unclear" and page["pageRole"] == "mixed"
    with pytest.raises(ReviewFormatError):
        page_receipt({}, [1])


def test_boundary_split_keeps_all_fragments_and_order():
    batch = {f"U{k}": (TextUnit(f"p{k}", n, 1, 1, "paragraph", "x"), "x")
             for k, n in enumerate((2, 3, 4, 5, 5, 6), 1)}
    plan = SimpleNamespace(fragments=batch, capacity=32000, row=lambda k: {"id": k, "text": "x"})
    targets = [Target(k, "main", (k,)) for k in batch]
    actual = list(_pieces(plan, targets, 8192, set(range(2,7))))
    assert [[t.key for t in group] for group in actual] == [["U1", "U2", "U3"], ["U4", "U5", "U6"]]


@pytest.mark.parametrize("page_list,missed", [(None, []), ([], []), ([5,5], []), ([True], []), ([4], []),
                                               ([5], [4]), ([5], [5,5])])
def test_format_valid_with_wrong_page_never_acknowledges(page_list, missed):
    raw = json.dumps(dict(findings=[], checkedPages=page_list, unreadablePages=missed))
    parsed = parse_review(raw, full=True)
    with pytest.raises(ReviewFormatError) as exc:
        page_receipt(parsed, [5])
    assert exc.value.code == "page_receipt"
    assert page_receipt({"checkedPages": [5]}, [5]) == {}
    assert set(page_receipt({"checkedPages": [5], "unreadablePages": [5]}, [5])) == {"5"}


@pytest.mark.parametrize("source,kind",[
    ('{"findings":[', "unfinished"),
    ('{"findings":[]} sensitive-echo',"trailing"),
    ('{"findings":[],"sensitive-echo":3,"sensitive-echo":2}',"fields"),
    ('{"findings":[],"x":NaN}',"number"),
    ('{"findings":[],"x":1e400}',"number"),
    ('{"findings":[{"x":"\\udc00"}]}',"unicode"),
    ('{"findings":[{"x":"\\q"}]}',"escape"),
    ('{"findings":[],}',"syntax"),
    ("["*8000+']'*8000,"depth")])
@pytest.mark.parametrize("decoder",[parse_review,strict_json])
def test_invalid_json_gives_bounded_diagnostic_without_repairing_content(source,kind,decoder):
    with pytest.raises(ReviewFormatError) as e:
        decoder(source)
    assert e.value.code=="invalid_json" and e.value.kind==kind
    assert e.value.detail and "sensitive-echo" not in e.value.detail
    assert not ReviewFormatError("invalid_json",kind="sensitive-echo").detail
