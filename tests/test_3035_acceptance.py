"""Independent round trips using synthetic Office files and scripted model replies."""
from io import BytesIO
from pathlib import Path
import sys

from docx import Document
from openpyxl import Workbook, load_workbook
import pytest

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parents[1] / "papercheck")]
from material_cases import word, workbook
from test_full_review import MAIN, REF, answer, command, model, prepare, start
from test_3033_ai_engine import issue, ref
from server.ai.review_tools import MAX_ROUNDS
from server.chat_evidence import Evidence
from server.exporter import export_to_docx, export_to_xlsx
from server.results import query_results
from server.review_scope import disposition
from server.store import Store


@pytest.fixture
def short_window(monkeypatch):
    monkeypatch.setenv("PAPERCHECK_CONTEXT_TOKENS", "26000")
    monkeypatch.setenv("PAPERCHECK_OUTPUT_TOKENS", "5000")


@pytest.mark.parametrize("table", [False, True], ids=["paragraph", "cell"])
def test_supplement_and_saved_context_use_the_same_late_occurrence(tmp_path, model, short_window, table):
    phrase = "完成 7 人"
    text = f"甲组 {phrase}。" + "本组其他无关内容文字。" * 402 + f"乙组 {phrase}。"
    doc = word("总表", table=[["条目", "随访"], ["人数", text]]) if table else word("总表", [text])
    service, draft, _ = prepare(tmp_path, {MAIN: doc})
    cited, final = [], []

    def respond(body):
        # Deliberately omit the decision once, forcing a second packet for this opinion.
        out = answer(body, keep=bool(final))
        if body["targets"][0]["kind"] == "main":
            for part in body["units"]:
                if "乙组" in part["text"]:
                    cited.append(part["id"])
                    coords = {"column": 2, "occurrence": 2} if table else {}
                    issue(out, part["id"], ref(part["id"], phrase, **coords), "核对乙组人数。")
        if body.get("finalSynthesis") and body.get("priorFindings"):
            final.append(body)
        return out

    model.respond = respond
    done = start(service, draft)
    assert done["status"] == "completed"
    part_id, = cited
    original, supplement = final
    for packet in (original, supplement):
        assert packet["priorFindings"][0]["evidence"][0]["id"] == part_id
    assert supplement["targets"][0]["refs"] == [part_id]
    assert any(p["id"] == part_id and "乙组" in p["text"] for p in supplement["units"])

    store = Store(service.store.root)
    view = query_results(store, "pilot", done["taskId"], done["resultId"], "strict")
    finding, = view["findings"]
    assert finding["source"]["offset"] == text.rindex(phrase)
    evidence = Evidence(store, store.verify_task_ownership("pilot", done["taskId"]))
    context = evidence.view(original=finding["source"])["context"]
    focus, = [r for r in context if r["focused"]]
    assert "乙组" in focus["excerpt"] and "甲组" not in focus["excerpt"]
    assert focus["excerpt"][focus["focusStart"]:focus["focusEnd"]] == phrase


@pytest.mark.parametrize("first", [12, 25])
def test_number_in_another_fragment_cannot_validate_a_truncated_receipt(tmp_path, model, short_window, first):
    text = f"甲组 {first} 人。" + "本组其他无关内容文字。" * 321 + "乙组 112 人。"
    service, draft, _ = prepare(tmp_path, {MAIN: word("总表", [text])})

    def respond(body):
        out = answer(body)
        if body["targets"][0]["kind"] == "main":
            for receipt in out["receipts"]:
                evidence, = receipt["evidence"]
                if "乙组 112 人" in evidence["quote"]:
                    assert "甲组" not in evidence["quote"]
                    evidence["quote"] = "12 人"
        return out

    model.respond = respond
    done = start(service, draft)
    assert done["status"] == "partial"
    counts = done["coverage"]["fullReview"]["groups"]["main"]
    assert counts["returned"] == counts["total"] == 2
    assert counts["confirmed"] == 1


@pytest.mark.parametrize("value", ["已排除", "独立 17 人", 237])
def test_sheet_cell_lookup_uses_physical_column_for_text_and_numbers(tmp_path, model, value):
    sheet = workbook([["分组", "状态"], ["备用组", value]], "筛查")
    service, draft, _ = prepare(tmp_path, {MAIN: word("核对", ["见附表。"]), REF: sheet})

    def respond(body):
        out = answer(body)
        if body["targets"][0]["kind"] == "main" and not body.get("lookupResults"):
            out["lookups"] = [dict(targetId="U2", file=1, position="筛查!B2", query=str(value))]
        return out

    model.respond = respond
    assert start(service, draft)["status"] == "completed"
    hit, = [r for body in model.requests for r in body.get("lookupResults", [])]
    assert hit["status"] == "completed"
    assert hit["matches"] == [dict(id="M1R2", column=2, offset=0, length=len(str(value)))]


def test_manual_repair_starts_new_tool_allowance_for_the_selected_gap_only(tmp_path, model):
    service, draft, _ = prepare(tmp_path, {MAIN: word("主表", ["核对完成数。", "对照资料 9 人。"])})

    def exhaust(body):
        out = answer(body)
        if any(t["id"] == "U2" for t in body["targets"]):
            out["lookups"] = [dict(targetId="U2", query=f"缺失项{len(body.get('lookupResults', []))}")]
        return out

    model.respond = exhaust
    parent = start(service, draft)
    assert parent["status"] == "partial"
    assert parent["coverage"]["investigation"]["lookups"] == MAX_ROUNDS

    def repair(body):
        out = answer(body)
        assert [t["id"] for t in body["targets"]] == ["U2"]
        if not body.get("lookupResults"):
            out["lookups"] = [dict(targetId="U2", query="对照资料")]
        return out

    model.requests.clear()
    model.respond = repair
    fixed = start(service, disposition(service, command(parent, "repair", ["U2"])))
    assert fixed["status"] == "completed" and len(model.requests) == 2
    assert model.requests[-1]["lookupResults"][0]["ids"] == ["U3"]
    records = fixed["coverage"]["investigation"]["records"]
    assert sum(bool(r.get("previousRound")) for r in records) == MAX_ROUNDS
    assert records[-1]["feedback"] == "sent" and not records[-1].get("previousRound")


def _sheet(label, n):
    book = Workbook()
    sheet = book.active
    sheet.title = "统计"
    sheet.append(["项目", "人数", "备注"])
    sheet.append([label, n, "HIDDEN_COLUMN"])
    sheet.append(["HIDDEN_ROW", 2971])
    sheet.row_dimensions[3].hidden = True
    sheet.column_dimensions["C"].hidden = True
    book.create_sheet("隐藏")["A1"] = "HIDDEN_SHEET"
    book["隐藏"].sheet_state = "hidden"
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()


def test_same_named_workbooks_and_verified_citations_survive_both_exports(tmp_path, model):
    files = {MAIN: word("合成分析报告", ["甲组完成率为 60.0%。"]),
             "A/统计.xlsx": _sheet("入组", 16), "B/统计.xlsx": _sheet("完成", 8)}
    service, draft, _ = prepare(tmp_path, files)
    trusted = "CDE-2020-59-MIDD"

    def respond(body):
        out = answer(body)
        assert "HIDDEN_" not in str(body)
        if body["targets"][0]["kind"] != "main":
            return out
        if not body.get("lookupResults"):
            cell = dict(targetId="U2", position="统计!B2")
            out["lookups"] = [cell, dict(cell, file=1), dict(cell, file=2),
                              dict(cell, file=2, position="统计!C2")]
        elif not body.get("calculationResults"):
            # The unqualified address is ambiguous. The last lookup asks for a hidden column.
            assert [r["status"] for r in body["lookupResults"]] == [
                "unavailable", "completed", "completed", "unavailable"]
            out["calculations"] = [dict(targetId="U2", id="rate", operation="percent", digits=1,
                operands=[ref("M2R2", "8", column=2), ref("M1R2", "16", column=2)])]
        else:
            assert body["calculationResults"][0]["value"] == "50.0"
            issue(out, "U2", ref("U2", "60.0%"), "按两份表重核为 50.0%。", calculationIds=["rate"],
                  referenceIds=[trusted], skillIds=["ppk"], reviewBasis={"criterion": "按入组分母核对"},
                  references=[dict(title="自报文献", kind="domestic", referenceId=trusted,
                                   sourceRef="https://example.invalid")])
        return out

    model.respond = respond
    done = start(service, draft)
    assert done["status"] == "completed"
    store = Store(service.store.root)
    args = store, "pilot", done["taskId"], done["resultId"], "strict"
    finding, = query_results(*args)["findings"]
    evidence = Evidence(store, store.verify_task_ownership("pilot", done["taskId"]))
    saved = [evidence.view(original=r) for r in finding["related"]]
    assert [(s["file"], s["position"], s["excerpt"]) for s in saved] == [
        (2, "统计!B2", "8"), (1, "统计!B2", "16")]
    official, unverified = finding["references"]
    assert official["referenceId"] == trusted and unverified["kind"] == "model"
    assert "referenceId" not in unverified and "sourceRef" not in unverified

    xlsx, docx = tmp_path / "意见.xlsx", tmp_path / "意见.docx"
    export_to_xlsx(*args, str(xlsx))
    export_to_docx(*args, str(docx))
    book = load_workbook(xlsx, read_only=True)
    try:
        excel_text = str(list(book.active.values))
    finally:
        book.close()
    word_text = " ".join(cell.text for row in Document(docx).tables[1].rows for cell in row.cells)
    for text in (excel_text, word_text):
        for expected in ("A/统计.xlsx", "B/统计.xlsx", "8 ÷ 16 × 100 = 50.0%", "按入组分母核对",
                         "国内依据", "模型提及，出处待核", "自报文献"):
            assert expected in text
        assert "HIDDEN_" not in text and "example.invalid" not in text
