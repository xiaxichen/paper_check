"""3035 bounded Word figure OCR and independent original-figure evidence."""
from io import BytesIO
from pathlib import Path
import sys
from types import SimpleNamespace

from docx import Document
from docx.shared import Inches
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
import pymupdf
import pytest

sys.path[:0] = [str(Path(__file__).parents[1] / "papercheck"), str(Path(__file__).parent)]
from test_full_review import MAIN, answer, model, prepare, start
from test_material_review import citation, intake
from server import ocr, review_scope, source_coverage, docxparse
from server.browser import preview_path
from server.chat_evidence import Evidence, Unavailable
from server.locator import load_locator_index
from server.models import ApiError
from server.office_preview import preview
from server.results import query_results
from server.store import Store, atomic_write_json, read_json

VISIBLE = ("Enrolled 118", "Analysed 108", "Withdrawn 10")


def flow_png():
    with pymupdf.open() as book:
        p = book.new_page(width=540, height=245)
        boxes = [(149, 14, 391, 84), (14, 155, 250, 226), (290, 155, 526, 226)]
        for label, coords in zip(VISIBLE, boxes):
            area = pymupdf.Rect(coords)
            p.draw_rect(area, color=(.1,.2,.35), width=2)
            p.insert_textbox((area.x0, area.y0+21, area.x1, area.y1), label, fontsize=23,
                             fontname="hebo", align=1)
        p.draw_polyline([(132, 155), (132, 115), (408, 115), (408, 155)], width=2)
        p.draw_line((270, 84), (270, 115), width=2)
        return p.get_pixmap(matrix=pymupdf.Matrix(2, 2)).tobytes("png")


def example(change=None):
    doc = Document()
    doc.add_heading("受试者流程复核", 1)
    doc.add_paragraph("本段报告共入组 118 例，完成分析 108 例。")
    picture = doc.add_picture(BytesIO(flow_png()), width=Inches(5.8))
    caption = doc.add_paragraph("图 1 受试者流程图", style="Caption")
    doc.add_paragraph("流程中退出人数可结合图中文字复核。")
    if change:
        change(doc, picture._inline, caption)
    target = BytesIO()
    doc.save(target)
    return target.getvalue()


def inline_example(kind="same-paragraph"):
    def mutate(doc, inline, caption):
        if kind == "table-between":
            caption._p.addprevious(doc.add_table(rows=1, cols=1)._tbl)
            return
        caption.text = "参见图 8 所示。"
        if kind == "same-paragraph":
            doc.paragraphs[2].add_run("同一段仍有普通正文。")
        if kind == "field":
            caption.text = ""
            field = OxmlElement("w:fldSimple")
            field.set(qn("w:instr"), "SEQ Figure")
            run = OxmlElement("w:r")
            text = OxmlElement("w:t")
            text.text = "图 2 PRIVATE_FIELD"
            run.append(text)
            field.append(run)
            caption._p.append(field)
        if kind == "two":
            doc.add_picture(BytesIO(flow_png()), width=Inches(5.8))
    return example(mutate)


def check_inline(tmp_path, model, kind):
    service, draft, view = prepare(tmp_path, {MAIN: inline_example(kind)})
    target, = view["files"][0]["imageTextTargets"]
    assert target["paragraphNo"] == 3 and target["captionParagraphNo"] == 0
    assert view["gaps"]
    model.respond = review
    task = start(service, draft)
    assert task["status"] == "partial", task.get("restrictedNote")
    assert any(g["location"].startswith("第 3 段") for g in task["coverage"]["fullReview"]["gaps"])
    entries = [r for p in model.requests if p["targets"][0]["kind"] == "main" for r in p["units"]]
    if kind == "same-paragraph":
        assert sum(r["text"] == "同一段仍有普通正文。" for r in entries) == 1
    images = [r for r in entries if r.get("figureBlock")]
    assert len(images) == len(VISIBLE) and {r["text"] for r in images} == set(VISIBLE)
    assert all(not r.get("figureLabel") and not r.get("axis")
               and r["position"] == f"第 3 段 · 图内文字块 {r['figureBlock']}" for r in images)
    assert all(k not in str(model.requests) for k in ("iVBOR", ".png", "imageSha256", "PRIVATE_FIELD"))
    store = Store(service.store.root)
    task = store.verify_task_ownership("pilot", task["taskId"])
    record, = task["coverage"]["wordImageRecords"]
    assert record["paragraphNo"] == 3 and record["captionParagraphNo"] == record["figureNo"] == 0
    row, = task["findings"]
    src = row["source"]
    assert src["figureBlock"] and src["paragraphNo"] == 3 and "图0" not in src["positionText"]
    assert all(not src.get(k) for k in ("figureNo", "figureLabel", "axis"))
    assert src["locationId"] == f"loc-docx-image-3-block-{src['figureBlock']}"
    proof = citation(store, task, row)
    assert proof["source"]["wordImageVerified"]
    png = preview_path(store, proof, src["locationId"])
    assert png.name == "inline-0003.png" and png.read_bytes().startswith(b"\x89PNG")
    shown = Evidence(store, task).view(original=src)
    assert shown["image"].startswith("iVBOR") and shown["excerpt"] == VISIBLE[1]
    assert shown["position"] == f"第 3 段 · 图内文字块 {src['figureBlock']}"
    index = docxparse.DocxParseEngine(store).load_index("pilot", task["documentVersion"])
    assert len(index.inlineImages) == 1 and index.inlineImages[0]["paragraphNo"] == 3
    ids = {k:task[k] for k in ("projectId", "taskId", "documentVersion", "resultId")}
    office = preview(store, dict(ids, locationId=src["locationId"]))
    assert office["focusApplied"] and "第 3 段" in office["focusLabel"]
    return store, task, row, proof, images


@pytest.mark.parametrize("kind", ["absent", "same-paragraph", "field", "table-between"])
def test_inline_image_has_own_paragraph_and_no_guessed_label(tmp_path, model, vision, kind):
    store, task, row, proof, images = check_inline(tmp_path, model, kind)
    assert vision.calls == 1
    folder = store.cache_dir("pilot") / task["documentVersion"]
    file = folder / "parse-index.json"
    index = read_json(file)
    index["inlineImages"][0]["paragraphNo"] += 1
    atomic_write_json(file, index)
    with pytest.raises((Unavailable, ValueError)):
        Evidence(store, task).view(original=row["source"])
    with pytest.raises(ApiError):
        preview_path(store, proof, row["source"]["locationId"])
    assert vision.calls == 1


def test_identical_images_in_two_paragraphs_are_distinct_sources(tmp_path, model, vision):
    service, draft, view = prepare(tmp_path, {MAIN: inline_example("two")})
    assert view["files"][0]["imageTextParagraphs"] == [3, 6]
    task = start(service, draft)
    assert task["status"] == "partial" and vision.calls == 2
    saved = task["coverage"]["wordImageRecords"]
    assert len(saved) == 2 and saved[0]["imageSha256"] == saved[1]["imageSha256"]
    assert saved[0]["recordHash"] != saved[1]["recordHash"]
    ev = Evidence(service.store, task)
    rows = [r for r in ev.rows[0] if r.location.startswith("loc-docx-image-")]
    assert len(rows) == 6 and len({r.location for r in rows}) == 6


def test_axes_legend_and_repeated_text_stay_distinct(tmp_path, model, vision, monkeypatch):
    from server import ocr_figures
    monkeypatch.setattr(ocr_figures, "plot_frames", lambda *unused: [])
    vision.value.lines = [
        ocr.Observation("Response", pymupdf.Rect(.02, .04, .14, .12), .95),
        ocr.Observation("Treatment", pymupdf.Rect(.59, .27, .76, .33), .93),
        ocr.Observation("Treatment", pymupdf.Rect(.67, .49, .8, .53), .91),
        ocr.Observation("Weeks", pymupdf.Rect(.42, .86, .54, .96), .94),
    ]
    def make_chart(doc, inline, caption):
        caption.text = "图 1 变化曲线"
    service, draft, view = prepare(tmp_path, {MAIN: example(make_chart)})
    task = start(service, draft)
    assert task["status"] == "partial" and vision.calls == 1
    index = load_locator_index(service.store, "pilot", task["documentVersion"])
    assert index.get_unit("loc-docx-axis-1-x").excerpt == "Weeks"
    assert index.get_unit("loc-docx-axis-1-y").excerpt == "Response"
    assert sum(u.excerpt == "Treatment" for u in index.units) == 2
    blocks = [r for p in model.requests if p["targets"][0]["kind"] == "main"
              for r in p["units"] if r.get("figureBlock")]
    assert len(blocks) == 4 and len({b["position"] for b in blocks}) == 4


@pytest.mark.parametrize("risk", ["crop", "linked", "rotate", "floating", "hidden", "hidden-shape",
                                  "duplicate", "multiple-captions", "duplicate-caption", "custom-shape",
                                  "hidden-style", "alpha", "revision"])
def test_no_capture_for_unsafe_or_uncertain_placement(tmp_path, model, vision, risk):
    def mutate(doc, inline, cap):
        if risk == "crop":
            crop = OxmlElement("a:srcRect")
            crop.set("l", "31000")
            inline.find(".//" + qn("pic:blipFill")).append(crop)
        elif risk == "linked":
            inline.find(".//" + qn("a:blip")).set(qn("r:link"), "rId9000")
        elif risk == "rotate":
            inline.find(".//" + qn("a:xfrm")).set("rot", "5400000")
        elif risk == "floating":
            inline.tag = qn("wp:anchor")
        elif risk == "hidden":
            doc.paragraphs[2].runs[0].font.hidden = True
        elif risk == "hidden-shape":
            inline.find(".//" + qn("wp:docPr")).set("hidden", "1")
        elif risk == "duplicate":
            doc.paragraphs[2].add_run().add_picture(BytesIO(flow_png()))
        elif risk == "multiple-captions":
            doc.paragraphs[1].text = "图 6 另一个说明"
        elif risk == "duplicate-caption":
            doc.add_paragraph("图 1 另一个说明")
        elif risk == "custom-shape":
            inline.find(".//" + qn("a:prstGeom")).set("prst", "ellipse")
        elif risk == "hidden-style":
            from docx.enum.style import WD_STYLE_TYPE
            style = doc.styles.add_style("ConcealedFigure", WD_STYLE_TYPE.CHARACTER)
            style.font.hidden = True
            doc.paragraphs[2].runs[0].style = style
        elif risk == "alpha":
            mark = inline.find(".//" + qn("a:blip"))
            mark.append(OxmlElement("a:alphaModFix"))
        else:
            run = doc.paragraphs[2].runs[0]._r
            wrapper = OxmlElement("w:ins")
            run.addnext(wrapper)
            wrapper.append(run)
    service, draft, view = prepare(tmp_path, {MAIN: example(mutate)})
    assert "imageTextParagraphs" not in view["files"][0], risk
    task = start(service, draft)
    assert task["coverage"]["wordImageRecords"] == []
    assert not vision.calls and VISIBLE[0] not in str(model.requests)
    assert not list((service.store.cache_dir("pilot") / task["documentVersion"]).glob("figure-images/*.png"))


@pytest.mark.parametrize("damage", ["record", "source", "placement", "figure", "bbox", "grant"])
def test_bound_to_this_round_and_pixels(tmp_path, model, vision, damage):
    store, task, row, proof, png, _ = figure_review(tmp_path, model, example())
    path = store.cache_dir("pilot") / task["documentVersion"]
    src = row["source"]
    key = src["locationId"]
    if damage == "grant":
        with store.edit_tasks("pilot") as tasks:
            tasks[0]["scopeGrant"] = "changed"
        task = store.verify_task_ownership("pilot", task["taskId"])
    elif damage in ("record", "source"):
        file = path / "parse-index.json"
        data = read_json(file)
        vis = data["figures"][0]["visual"]
        if damage == "record":
            vis["textLines"][src["figureBlock"]-1]["text"] = "Analysed 118"
        else:
            vis["imageSha256"] = "0"*64
        atomic_write_json(file, data)
    else:
        file = path / "locator-index.json"
        data = read_json(file)
        target = next(u for u in data["units"] if u["locationId"] == key)
        if damage == "placement":
            target["paragraphNo"] += 1
        elif damage == "figure":
            target["figureNo"] += 1
        else:
            target["bbox"]["x0"] += .01
        atomic_write_json(file, data)
    with pytest.raises((Unavailable, ValueError)):
        Evidence(store, task).view(original=src)
    with pytest.raises(ApiError):
        preview_path(store, proof, key)
    assert "figurePreview" not in citation(store, task, row)["source"]
    assert vision.calls == 1


def test_low_scores_and_legacy_reopening(tmp_path, model, vision):
    vision.value.lines[2].confidence = .23
    service, draft, view = prepare(tmp_path, {MAIN: example()})
    task = start(service, draft)
    assert task["status"] == "partial" and task["coverage"]["wordImageRecords"][0]["blocks"] == 2
    assert VISIBLE[2] not in str(model.requests) and VISIBLE[0] in str(model.requests)
    assert "识别存疑" in str(task["coverage"]["fullReview"]["gaps"])
    earlier, (prior,) = intake(tmp_path/"old", {MAIN: example()},
        [{"main": MAIN, "references": [], "modelCallLimit": "all"}])
    with earlier.store.edit_tasks("pilot") as rows:
        rows[0].pop("wordTablesVersion")
        rows[0].pop("wordImageText")
    args = {"projectId":"pilot", "taskId":prior["taskId"], "includeHidden": False}
    view = review_scope.scope(earlier, args)
    assert not view.get("wordImageText") and not view["files"][0].get("imageTextTargets")
    review_scope.scope(earlier, dict(args, fingerprint=view["fingerprint"]), authorize=True)
    model.requests.clear()
    original = start(earlier, prior)
    assert not original["coverage"].get("wordImageRecords")
    assert "figureBlock" not in str(model.requests)
    assert all(not getattr(u, "figureBlock", 0) for u in
               load_locator_index(earlier.store, "pilot", original["documentVersion"]).units)


@pytest.fixture
def vision(monkeypatch):
    for module in (docxparse, source_coverage, review_scope):
        monkeypatch.setattr(module, "sys", SimpleNamespace(platform="darwin"))
    state = SimpleNamespace(calls=0, value=ocr.Reading(lines=[
        ocr.Observation(VISIBLE[0], pymupdf.Rect(.31, .15, .67, .23), .96),
        ocr.Observation(VISIBLE[1], pymupdf.Rect(.12, .7, .42, .78), .94),
        ocr.Observation(VISIBLE[2], pymupdf.Rect(.59, .7, .82, .78), .97),
    ]))
    def read(*args, **kwargs):
        state.calls += 1
        return state.value
    monkeypatch.setattr(ocr, "read_image", read)
    return state


def review(packet):
    result = answer(packet)
    if packet["targets"][0]["kind"] == "main":
        for row in packet["units"]:
            if row["text"] != VISIBLE[1]:
                continue
            rid = row["id"]
            result["findings"].append(dict(targetId=rid, category="复核数值", severity="Warning",
                minTier="strict", reason="请核对流程中的分析人数。", related=[],
                source={"id":rid, "quote":row["text"]}))
            next(r for r in result["receipts"] if r["id"] == rid)["verdict"] = "issue"
    return result


def figure_review(tmp_path, model, doc):
    service, draft, view = prepare(tmp_path, {MAIN: doc})
    assert view["wordImageText"] and view["files"][0]["imageTextParagraphs"] == [3]
    assert view["gaps"] and view["warnings"] and not model.requests
    model.respond = review
    task = start(service, draft)
    assert task["status"] == "partial", task.get("restrictedNote")
    assert task["coverage"]["fullReview"]["gaps"]
    assert task["coverage"]["fullReview"]["groups"]["main"]["confirmed"] == 7
    blocks = [r for p in model.requests if p["targets"][0]["kind"] == "main"
              for r in p["units"] if r.get("figureBlock")]
    assert len(blocks) == 3 and {r["text"] for r in blocks} == set(VISIBLE)
    assert all(r["source"] == "ocr" and r["lineNumberReliable"] is False and
               r["confidence"] >= .5 and "第 3 段" in r["position"] for r in blocks)
    assert len({r["position"] for r in blocks}) == 3
    assert all(key not in str(model.requests) for key in ("imagePath", ".png", "iVBOR", "r:embed", "imageSha256"))
    row, = task["findings"]
    src = row["source"]
    assert src["figureBlock"] and src["paragraphNo"] == 3 and src["figureLabel"] == "1"
    assert src["extractedBy"] == "ocr" and "图内文字块" in src["positionText"]
    store = Store(service.store.root)
    recovered = store.verify_task_ownership("pilot", task["taskId"])
    index = load_locator_index(store, "pilot", task["documentVersion"])
    unit = index.get_unit(src["locationId"])
    assert unit.excerpt == VISIBLE[1] and unit.figureBlock == src["figureBlock"]
    opened = query_results(store, "pilot", task["taskId"], task["resultId"], "strict")
    context, = opened["contexts"][row["id"]]
    assert context["found"] and context["focus"] == VISIBLE[1]
    proof = citation(store, task, row)
    assert proof["source"]["figurePreview"] and proof["source"]["wordImageVerified"]
    original = preview_path(store, proof, src["locationId"])
    assert original.read_bytes().startswith(b"\x89PNG")
    ev = Evidence(store, recovered)
    item = ev.view(original=src)
    assert item["found"] and item["excerpt"] == VISIBLE[1]
    assert item["image"].startswith("iVBOR")
    assert ev.anchors.word_image(unit) == original.read_bytes()
    ids = {k:task[k] for k in ("projectId", "taskId", "documentVersion", "resultId")}
    office = preview(store, dict(ids, locationId=src["locationId"]))
    assert office["focusApplied"] and "第 3 段" in office["focusLabel"]
    return store, recovered, row, proof, original, blocks


def test_visible_flow_text_reopen_and_damaged_original(tmp_path, model, vision):
    store, task, row, proof, png, blocks = figure_review(tmp_path, model, example())
    assert vision.calls == 1
    ev = Evidence(store, task)
    ev._page_image = lambda *args: pytest.fail("model path requested a local image")
    sent = str(ev.initial(row))
    assert VISIBLE[1] in sent and all(k not in sent for k in ("image", "iVBOR", ".png", "imagePath"))
    png.write_bytes(b"bad")
    with pytest.raises(ApiError):
        preview_path(store, proof, row["source"]["locationId"])
    assert "figurePreview" not in citation(store, task, row)["source"]
    ev = Evidence(store, task)
    with pytest.raises(ValueError):
        ev.anchors.word_image(ev.query.index.get_unit(row["source"]["locationId"]))
    assert vision.calls == 1
