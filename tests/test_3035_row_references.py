"""Round-trip exact, whole-row Word quotations via the production review service."""
from pathlib import Path
import sys

from docx import Document
from openpyxl import load_workbook
import pytest

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parents[1] / "papercheck")]
from material_cases import word, workbook
from test_full_review import MAIN, REF, answer, model, prepare, start
from test_3033_ai_engine import issue, ref
from server.chat_evidence import Evidence
from server.exporter import export_to_docx, export_to_xlsx
from server.office_preview import preview
from server.results import query_results
from server.store import Store


HEAD = ["组别", "入组", "可评价", "完成", "期初", "完成率", "状态", "注释"]
ROW = ["强化随访组甲", "108", "108", "7", "8", "87.5%", "完成全部规定随访",
       "受试者去向已按最终数据集逐例核查，仍待专家确认"]
OTHER = ["强化随访组乙", "108", "108", "6", "8", "75.0%", "尚未完成", "另一组记录"]
PROSE = "摘要称甲组完成率为 90.0%。"
REASON = "请核对摘要和明细中的完成率。"
SPLIT_CASES = ("one-fragment", "multiple-fragments", "over-capacity")


def _report(row=ROW):
    return word("合成报告", [PROSE], [HEAD, row, OTHER])


def _exported_rows(args, folder):
    """Reopen both files and inspect the opinion row, excluding coverage and context tables."""
    excel, doc = folder / "核查.xlsx", folder / "核查.docx"
    export_to_xlsx(*args, str(excel))
    export_to_docx(*args, str(doc))
    book = load_workbook(excel, read_only=True)
    try:
        excel_row, = [row for row in book.active.values if REASON in row]
    finally:
        book.close()
    word_row, = [row for row in Document(doc).tables[1].rows if row.cells[-1].text == REASON]
    return excel_row, [cell.text for cell in word_row.cells]


@pytest.mark.parametrize("primary", [True, False], ids=["source", "related"])
def test_complete_row_keeps_all_physical_cells_and_independent_citations(tmp_path, model, primary):
    service, draft, _ = prepare(tmp_path, {MAIN: _report()})

    def respond(body):
        out = answer(body)
        if body["targets"][0]["kind"] == "main":
            row = next(r for r in body["units"] if r["id"] == "U4")
            assert row["text"] == "  ".join(ROW) and len(row["text"]) == 64
            whole = ref(row["id"], row["text"])
            prose = ref("U2", PROSE)
            other = ref("U5", "108", column=3)
            if primary:
                issue(out, "U4", whole, REASON, refs=[prose, other])
            else:
                issue(out, "U2", prose, REASON, refs=[other, whole, ref("U5", "6", column=4)])
        return out

    model.respond = respond
    done = start(service, draft)
    assert done["status"] == "completed"
    assert done["coverage"]["fullReview"]["groups"]["recheck"]["total"] == 0
    # The next model packet must retain each physical address, including the two 108s.
    prior, = [f for body in model.requests if body.get("finalSynthesis")
              for f in body.get("priorFindings", [])]
    assert [r["column"] for r in prior["evidence"] if r["id"] == "U4"] == list(range(1, 9))
    assert [r["column"] for r in prior["evidence"] if r["id"] == "U5"] == ([3] if primary else [3, 4])
    calls = len(model.requests)
    store = Store(service.store.root)
    args = store, "pilot", done["taskId"], done["resultId"], "strict"
    view = query_results(*args)
    finding, = view["findings"]
    anchors = [finding["source"], *finding["related"]]
    expected = ROW + [PROSE, "108"] if primary else [PROSE, "108", *ROW, "6"]
    assert [a["excerpt"] for a in anchors] == expected
    assert len({a["locationId"] for a in anchors}) == len(expected)
    other = anchors[-1] if primary else anchors[1]
    assert (other["row"], other["col"]) == (2, 2)
    assert "rowQuote" not in other
    assert [a["excerpt"] for a in anchors if "rowQuote" in a] == ROW

    task = store.verify_task_ownership("pilot", done["taskId"])
    evidence = Evidence(store, task)
    owner = {k: task[k] for k in ("projectId", "taskId", "documentVersion", "resultId")}
    contexts = view["contexts"][finding["id"]]
    assert len(contexts) == len(expected)
    for i, (anchor, ctx) in enumerate(zip(anchors, contexts)):
        assert ctx["found"] and ctx["focus"] == expected[i]
        saved = evidence.view(original=anchor)
        assert saved["found"] and saved["excerpt"] == expected[i]
        if "rowQuote" not in anchor:
            continue
        ordinal = i + 1 if primary else i - 1
        assert anchor["rowQuote"] == {"ordinal": ordinal, "total": 8}
        assert f"整行引文 {ordinal}/8 格" in anchor["positionText"]
        assert (anchor["tableNo"], anchor["row"], anchor["col"]) == (1, 1, ordinal - 1)
        assert anchor["locationId"] == f"loc-docx-cell-1-1-{ordinal-1}"
        opened = preview(store, dict(owner, locationId=anchor["locationId"]))
        assert opened["focusApplied"] and opened["focusedText"] == ROW[ordinal-1]
        block, = [b for b in opened["document"]["blocks"] if b["focus"]]
        assert (block["tableNo"], block["row"], block["focusColumn"]) == (1, 2, ordinal)

    for exported in _exported_rows(args, tmp_path):
        assert list(exported[3:5]) == [anchors[0]["positionText"], expected[0]]
        lines = exported[5].splitlines()
        for i, anchor in enumerate(anchors[1:]):
            assert anchor["positionText"] in lines[i] and lines[i].endswith(anchor["excerpt"])
        for col in range(1, 9):
            assert f"第2行第{col}列" in exported[3] + exported[5]
    assert len(model.requests) == calls


def test_blank_cell_does_not_shift_addresses_or_count_as_a_quote(tmp_path, model):
    row = [*ROW[:2], "", *ROW[3:]]
    service, draft, _ = prepare(tmp_path, {MAIN: _report(row)})

    def respond(body):
        out = answer(body)
        if body["targets"][0]["kind"] == "main":
            raw = next(r["text"] for r in body["units"] if r["id"] == "U4")
            issue(out, "U4", ref("U4", raw), REASON)
        return out

    model.respond = respond
    done = start(service, draft)
    assert done["status"] == "completed"
    finding, = done["findings"]
    anchors = [finding["source"], *finding["related"]]
    assert [(a["col"], a["excerpt"]) for a in anchors] == [(i, v) for i, v in enumerate(row) if v]
    assert [a["rowQuote"] for a in anchors] == [dict(ordinal=i, total=7) for i in range(1, 8)]


@pytest.mark.parametrize(("quote", "fields", "column"), [("108", {"column": 3}, 3), ("87.5%", {}, 6)])
def test_one_grounded_cell_stays_one_cell(tmp_path, model, quote, fields, column):
    service, draft, _ = prepare(tmp_path, {MAIN: _report()})

    def respond(body):
        out = answer(body)
        if body["targets"][0]["kind"] == "main":
            issue(out, "U4", ref("U4", quote, **fields), REASON)
        return out

    model.respond = respond
    done = start(service, draft)
    finding, = done["findings"]
    assert finding["source"]["col"] == column - 1 and not finding["related"]
    assert "rowQuote" not in finding["source"]


@pytest.mark.parametrize("case", ["ambiguous", "partial", "wrong-row", "offset", "occurrence",
                                  "column", "page", *SPLIT_CASES, "computed-labels"])
def test_inexact_rows_are_not_published_even_on_recheck(tmp_path, model, monkeypatch, case):
    if case in SPLIT_CASES:
        monkeypatch.setenv("PAPERCHECK_CONTEXT_TOKENS", "26000")
        monkeypatch.setenv("PAPERCHECK_OUTPUT_TOKENS", "5000")
        # In the last case even the initial unverified claim exceeds the recheck budget.
        repeats = 225 if case == "over-capacity" else 80
        row = [*ROW[:-1], ROW[-1] * repeats]
    else:
        row = ROW
    files = {MAIN: _report(row)}
    if case == "computed-labels":
        files[REF] = workbook([HEAD, ROW], "汇总")
    service, draft, _ = prepare(tmp_path, files)
    requested = []

    def respond(body):
        out = answer(body)
        target = body["targets"][0]
        step = "material" if case == "computed-labels" else "main"
        if target["kind"] == step:
            base = "M1R2" if step == "material" else "U4"
            part = next((r for r in body["units"] if r["id"].split("P")[0] == base), None)
            if part is None or requested:
                return out
            key = part["id"]
            if case in SPLIT_CASES:
                assert part["parts"] > 1 and part["part"] == 1
            if case == "computed-labels":
                assert "组别=" in part["text"]
            quote = {"ambiguous": "108", "partial": "108  108", "wrong-row": "  ".join(OTHER),
                     "multiple-fragments": "  ".join(row), "over-capacity": "  ".join(row)}.get(case, part["text"])
            coords = {"column": 2, "offset": 1, "occurrence": 2, "page": 99}
            requested.append(ref(key, quote, **({case: coords[case]} if case in coords else {})))
            issue(out, key, requested[0], REASON)
        elif target["kind"] == "recheck":
            issue(out, target["id"], requested[0], REASON)
        return out

    model.respond = respond
    done = start(service, draft)
    assert len(requested) == 1 and not done["findings"]
    assert done["status"] == "partial"
    review = done["coverage"]["fullReview"]
    item, = [r for r in review["items"] if r["group"] == "recheck"]
    assert item["confirmedParts"] == 0 and review["groups"]["recheck"]["confirmed"] == 0
    if case == "over-capacity":
        assert item["status"] == "pending" and item["currentSent"] == 0
        assert "容量" in item["reason"]
        assert not any(body["targets"][0]["kind"] == "recheck" for body in model.requests)
    else:
        assert item["status"] == "manual" and item["currentSent"] == 1


def test_a_whole_row_is_not_a_calculation_operand(tmp_path, model):
    service, draft, _ = prepare(tmp_path, {MAIN: _report()})

    def respond(body):
        out = answer(body)
        if body["targets"][0]["kind"] == "main" and not body.get("calculationResults"):
            out["calculations"] = [dict(targetId="U4", id="n", operation="sum",
                                        operands=[ref("U4", "  ".join(ROW), value="8")])]
        return out

    model.respond = respond
    done = start(service, draft)
    result, = [r for body in model.requests for r in body.get("calculationResults", [])]
    assert result["status"] == "unavailable" and "value" not in result
    assert done["coverage"]["investigation"]["calculations"] == 0
