"""Five synthetic graph pairs. Exercise AI decisions and inspect the actual saved images."""
from io import BytesIO
from pathlib import Path
import sys

import pymupdf
import pytest
from docx import Document
from docx.shared import Inches

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server.locator import LocatorQuery, load_locator_index
from server.results import ResultService
from server.browser import evidence, preview_path
from server.models import ApiError
import chat_review_fixture as fixed
from test_pdf_independent import review, _evidence


def plot(color, *, different=False, template_only=False):
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=390, height=194)
        page.draw_polyline([(20, 8), (20, 172), (372, 172)], width=1.5)
        if not template_only:
            points = [(62, 103), (133, 62), (216, 55 if different else 82), (273, 107), (335, 140)]
            page.draw_polyline(points, color=color, width=1.4)
            for x, y in points:
                page.draw_line((x, y-15), (x, y+15), width=1.8, color=color)
                for h in (y+15,y-15):
                    page.draw_line((x-6, h), (x+6, h), width=1.8, color=color)
                page.draw_circle((x,y), 4, color=color, fill=color)
        return page.get_pixmap(matrix=pymupdf.Matrix(2, 2)).tobytes("png")


def make_report(path, case):
    labels = ["图 1 独立队列甲实测血药浓度", "图 2 独立队列乙实测血药浓度"]
    images = [plot((0,0,0), template_only=case=="empty"),
              plot((0.1,0.3,0.7), template_only=case=="empty", different=case=="different")]
    if case=="shared":
        labels[1]+="（两图共用对照数据）"
    if case=="same":
        labels[1]=labels[1].replace("乙","甲")
    if path.suffix==".docx":
        doc=Document()
        for title, data in zip(labels, images):
            doc.add_picture(BytesIO(data), width=Inches(5))
            doc.add_paragraph(title)
        doc.save(path)
    else:
        with pymupdf.open() as pdf:
            for title,data in zip(labels,images):
                page=pdf.new_page()
                page.insert_image(pymupdf.Rect(50,80,440,274),stream=data)
                page.insert_text((64,300), title, fontname="china-s", fontsize=13)
            pdf.save(path)
    return labels, images


def _word_round(tmp_path, case, report_issue):
    path = tmp_path/"figures.docx"
    labels, images = make_report(path, case)
    before = path.read_bytes()
    # This workflow sends caption text only. The simulated model asks the
    # expert to compare the images and never claims direct access to them.
    opinions = [fixed.issue("I01", labels[0], labels[1],
                reason="两个独立队列的题注请回查原图，核对 5 处误差棒。")] if report_issue else []
    store, task, packets = fixed.exercise(tmp_path, path, opinions, project="local")
    assert path.read_bytes() == before
    assert all("imagePages" not in packet for packet in packets)
    assert task["status"] == "partial"
    gaps = task["coverage"]["fullReview"]["gaps"]
    charts = [g for g in gaps if "原图线条" in g["reason"]]
    assert len(charts) == 2 and all(f"图 {i}" in charts[i-1]["location"] for i in (1,2))
    for n, original in enumerate(images,1):
        stored = store.cache_dir("local") / task["documentVersion"] / "figure-images" / f"figure-{n:04d}.png"
        assert pymupdf.Pixmap(stored.read_bytes()).samples == pymupdf.Pixmap(original).samples
    return store, task


def _pdf_round(review, case, report_issue):
    # The shared fixture byte-compares each real outgoing PNG with the
    # corresponding rendered synthetic page and checks the exact request count.
    labels = []
    def create(path, count, enrolled):
        captions, _ = make_report(path,case)
        labels.extend(captions)

    def respond(phase,units,result):
        if phase == "read":
            for row in result["pages"]:
                number = int(row["id"][1:])
                row["pageRole"] = "figure"
                if case == "empty":
                    row.update(status="unclear", blocks=[], missing="只有空坐标框，未见可核对的误差棒。")
                else:
                    row["blocks"] = [{"kind":"figure", "label":labels[number-1], "columns":["图内观测"],
                                      "rows":[["5 处误差棒"]]}]
        elif report_issue:
            # Test the model's decision on the original images with two
            # independent page-anchored citations to its own transcriptions.
            captions = [next(u for u in units if u.get("source") == "vision" and u["text"] == label)
                        for label in labels]
            assert [u["page"] for u in captions] == [1,2]
            a, b = [{"id":u["id"],"quote":u["text"],"page":u["page"]} for u in captions]
            result["findings"].append({"targetId":a["id"], "category":"I01", "severity":"Warning",
                 "minTier":"standard", "source":a, "related":[b],
                 "reason":"两页图中 5 处误差棒位置一致，请核对独立队列原始记录。"})

    store, task, calls = review(create_pdf=create, count=2, enrolled=0, respond=respond)
    assert [pages for stage,pages in calls if stage=="read"] == [(1,),(2,)]
    coverage = task["coverage"]["pdfVision"]
    if case=="empty":
        assert task["status"] == "partial" and coverage["unreviewedPages"] == [1,2]
    else:
        assert ("audit",(1,2)) in calls
        assert task["status"] == "completed" and coverage["reviewedPages"] == [1,2]
    for page in (1,2):
        record = _evidence(store,task,page)
        assert record["page"] == page and record["pageRole"] == "figure"
        if case == "empty":
            assert record["status"] == "unclear" and "误差棒" in record["missing"]
        else:
            assert record["blocks"][0]["label"] == labels[page-1]
        assert _evidence(store,task,page,True).read_bytes().startswith(b"\x89PNG")
    return store, task


@pytest.mark.parametrize("ext", ["docx", "pdf"])
@pytest.mark.parametrize("case", ["duplicate", "different","shared","same","empty"])
def test_plot_evidence(tmp_path, ext, case, review):
    report_issue = case == "duplicate"
    store, task = (_pdf_round(review,case,report_issue) if ext=="pdf"
                   else _word_round(tmp_path,case,report_issue))
    project = task["projectId"]
    results=ResultService(store)
    result=results.reload(project,task["resultId"])
    matches=[x for x in result["findings"] if x["category"]=="I01"]
    assert result["reviewMode"] == "ai-only"
    assert set(result["coverage"]["directions"]) == {"semantic"}
    assert len(matches)==result["findingsCount"]==int(report_issue)
    if report_issue:
        entry=matches[0]
        assert entry["severity"]=="Warning" and entry["minTier"]=="standard"
        assert "5 处" in entry["reason"]
        query=LocatorQuery(load_locator_index(store, project, task["documentVersion"]))
        assert "甲" in query.locate_source(entry["source"]).excerpt
        assert "乙" in query.locate_source(entry["related"][0]).excerpt
        identity = {k:[task[k]] for k in ("projectId","documentVersion","resultId","taskId")}
        identity["findingId"] = [entry["id"]]
        proof = evidence(store,results,task["taskId"],identity)
        anchors = [proof["source"], *proof["related"]]
        assert all(r["found"] for r in anchors) and len({r["locationId"] for r in anchors})==2
        originals = [preview_path(store,proof,r["locationId"]).read_bytes() for r in anchors]
        assert all(raw.startswith(b"\x89PNG") for raw in originals) and originals[0] != originals[1]
        if ext=="pdf":
            assert entry["ruleId"] == "MODEL-PDF-VISION"
            assert [r["detail"]["pageNo"] for r in anchors] == [1,2]
        else:
            assert [r["detail"]["figureNo"] for r in anchors] == [1,2]
        with pytest.raises(ApiError):
            evidence(store,results,task["taskId"],{**identity,"documentVersion":["other"]})
    for tier in ("relaxed", "standard", "strict"):
        rows=results.query(project,task["taskId"],task["resultId"],tier)["findings"]
        assert any(f["category"]=="I01" for f in rows) == (report_issue and tier!="relaxed")


@pytest.mark.parametrize(("case","report_issue"),[("duplicate",False),("different",True)])
def test_no_image_heuristic_can_override_an_explicit_model_decision(review,case,report_issue):
    store, task = _pdf_round(review,case,report_issue)
    record = ResultService(store).reload(task["projectId"],task["resultId"])
    assert record["findingsCount"] == int(report_issue)
