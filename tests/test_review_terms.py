"""Frozen vocabulary, literal context and review decisions. Synthetic input and model replies only."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
from pathlib import Path
import sys

from docx import Document
import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"papercheck"))
from server.ai import semantic
from server import adapters, model_settings
from server.ai.language import TermIndex, prepare_language, visible_terms
from server.ai.review_plan import Target
from server.ai.units import DocumentText, TextUnit
from server.models import ApiError
from server.orchestrator import Orchestrator
from server.review_terms import load_terms, save_terms, normalize_terms, review_vocabulary, bind_terms
from server.snapshot import SnapshotService
from server.store import Store


def doc(*texts, terms=(), styles=None):
    items = [TextUnit(f"p{n}",1,n,n,"paragraph",s) for n,s in enumerate(texts,1)]
    result = DocumentText(items,1)
    prepare_language(result, terms, styles)
    return result


@pytest.fixture
def project(tmp_path):
    store = Store(tmp_path/"store")
    svc = SnapshotService(store)
    for pid in ("a","b"):
        svc.create_project(pid)
    return store,svc


def set_terms(store,pid,words,scope="project"):
    return save_terms(store,pid,scope,words,load_terms(store,pid,scope)["revision"])


@pytest.mark.parametrize("bad",[None,{},True,"a",["123"],["."],["；；"],[""],["  "],[" 0.01 "],
                         ["a\nb"],["a\tb"],["a\u200eb"],["\ud801"],["a"*101],[["a"]],[None]])
def test_invalid_entries(bad):
    with pytest.raises(ApiError):
        normalize_terms(bad)


def test_limits_and_literal_text():
    s=[" 临床 报告 ","C++","IPRED","IPRED","ipred","β-受体","THETA(1)","中文+","[ABC]","A.B","ATP_1"]
    assert normalize_terms(s)==["临床 报告","C++","IPRED","ipred","β-受体","THETA(1)","中文+","[ABC]","A.B","ATP_1"]
    assert len(normalize_terms([f"name{i}" for i in range(2000)]))==2000
    with pytest.raises(ApiError):
        normalize_terms([f"name{i}" for i in range(2001)])
    text="IPRED IPRED1 XIPRED _IPRED ipred IPRED. 中文+ THETA(1) [ABC] A-B A.B"
    spans=TermIndex(["IPRED","中文+","THETA(1)","[ABC]","A.B"]).ranges(text)
    assert [text[a:b] for a,b in spans]==["IPRED","IPRED","中文+","THETA(1)","[ABC]","A.B"]
    nested=TermIndex(["甲乙","乙丙丁","丙丁"]).ranges("甲乙丙丁")
    assert set(nested)=={(0,2),(1,4),(2,4)}


def test_project_scope_revision_and_large_lists(project):
    store,_=project
    rev=load_terms(store,"a","project")["revision"]
    assert set_terms(store,"","ATC BMI".split(),"personal")["scope"]=="personal"
    assert load_terms(store,"a","project")["terms"]==[]
    def submit(n):
        try:
            save_terms(store,"a","project",[f"S{n}"],rev)
            return 200
        except ApiError as ex:
            return ex.http_status
    with ThreadPoolExecutor(6) as pool:
        assert sorted(pool.map(submit,range(6)))==[200]+[409]*5
    assert load_terms(store,"b","project")["terms"]==[]
    assert load_terms(store,"","personal")["terms"]==["ATC","BMI"]
    for pid,scope in (("a","personal"),("","project"),("x","project"),("..","project"),("b","xx")):
        with pytest.raises(ApiError):
            load_terms(store,pid,scope)
    with ExitStack() as cleaning,pytest.raises(ApiError):
        bind_terms(store,"a",[{"projectId":"b"}],cleaning)


def test_settings_and_snapshot_do_not_follow_links(project,tmp_path):
    store,svc=project
    dst=store.project_root("a")/"review-terms.json"
    original=tmp_path/"untouched";original.write_text("unchanged")
    dst.symlink_to(original)
    with pytest.raises(ApiError):
        save_terms(store,"a","project",["A"],"0")
    assert original.read_text()=="unchanged"
    dst.unlink();dst.write_text("broken")
    with pytest.raises(ApiError):
        load_terms(store,"a","project")


def test_freeze_terms_at_submission_and_replay(project,tmp_path,monkeypatch):
    store,svc=project
    d=Document()
    d.add_paragraph("监测血桨浓度。")
    d.add_paragraph("另有频律问题。。")
    src=tmp_path/"alpha.docx";d.save(src)
    set_terms(store,"",["IPRED","专属词语甲"],"personal")
    set_terms(store,"a",["血桨浓度","IPRED"])
    monkeypatch.setattr(adapters, "_profiles", {})
    monkeypatch.setattr(model_settings, "check_profile", lambda _: "connected")
    profile = model_settings.SavedModels(store).configure({
        "endpoint":"http://127.0.0.1:64123/v1", "model":"fixed-terms"})["modelConfigId"]
    def create(pid, rid):
        return svc.create_review(pid, rid, str(src), profile)
    with pytest.raises(ApiError):
        svc.create_review("a", "local", str(src), "rules-only")
    first,new=create("a","req1")
    assert new and first["termCount"]==3
    assert set(review_vocabulary(store,first))=={"IPRED","专属词语甲","血桨浓度"}
    assert "专属词语甲" not in json.dumps(first,ensure_ascii=False)
    set_terms(store,"a",[])
    replay,new=create("a","req1")
    assert not new and replay["termRevision"]==first["termRevision"]
    b,_=create("b","req1")
    assert review_vocabulary(store,b)==("IPRED","专属词语甲")
    second,_=create("a","req2")
    runner=Orchestrator(store)
    requests = []
    def fixed(_, request, timeout):
        body = json.loads(request["messages"][1]["content"])
        requests.append(body)
        texts = {u["id"]: u["text"] for u in body["units"]}
        claims = []
        receipts = []
        for target in body["targets"]:
            refs = target["refs"]
            # On the first pass return zero, even though the paragraph has
            # obvious doubled punctuation. On the second pass report just one
            # language issue, with exactly the grade supplied by the model.
            opinion = (emit_one and target["kind"] == "main" and
                       any("频律" in texts[k] for k in refs))
            receipts.append({"id":target["id"], "verdict":"issue" if opinion else "clear",
                            "quotes":{k:texts[k] for k in refs}})
            if opinion:
                claims.append({"targetId":target["id"], "category":"用字", "reason":"请核对频律的写法。",
                               "source":{"id":next(k for k in refs if "频律" in texts[k]),"quote":"频律"},
                               "severity":"Warning", "minTier":"strict", "related":[]})
        return {"content":json.dumps({"batch":body["batch"], "receipts":receipts, "findings":claims},
                                     ensure_ascii=False)}
    monkeypatch.setattr(adapters.LocalModelGateway, "_post", staticmethod(fixed))
    for task,emit_one,hits in ((first,False,1),(second,True,0)):
        requests.clear()
        complete=runner.start_review("a",task["taskId"])
        assert complete["status"] == "completed"
        assert len(complete["findings"]) == int(emit_one)
        if emit_one:
            finding = complete["findings"][0]
            assert finding["severity"] == "Warning" and finding["minTier"] == "strict"
            assert finding["source"]["excerpt"] == "频律"
        assert complete["coverage"]["languageReview"]["matchedTerms"]==hits
        assert len(requests) >= 2
        shown = {term for request in requests for unit in request["units"] for term in unit.get("terms", [])}
        assert shown == ({"血桨浓度"} if hits else set())
        assert "专属词语甲" not in json.dumps([requests, complete],ensure_ascii=False)
    with ExitStack() as cleaning:
        copy=dict(first,taskId="copy",documentVersion="new-version")
        bind_terms(store,"a",[copy],cleaning,inherit=first)
        assert review_vocabulary(store,copy)==review_vocabulary(store,first)
    old=store.cache_dir("a")/first["documentVersion"]/"review-terms.json"
    old.write_text("{}")
    with pytest.raises(ApiError):
        review_vocabulary(store,first)


def check_model(sample, opinions):
    batch = {f"U{i}": (u, u.text) for i, u in enumerate(sample.units, 1)}
    targets = [Target(key, "main", (key,)) for key in batch]
    receipts = {k: {"verdict":"issue" if any(row["targetId"] == k for row in opinions) else "clear"}
                for k in batch}
    return semantic.verify_candidates(opinions, batch, {}, targets=targets, receipts=receipts)


def decision(line, quote, reason="请核对当前写法。", category="写法", **more):
    return {"targetId":f"U{line}", "source":{"id":f"U{line}","quote":quote}, "category":category,
            "reason":reason, "severity":"Warning", "minTier":"standard", "related":[], **more}


def test_programs_and_real_prose_keep_exact_locations():
    text = ["$PROBLEM STUDY", ";; model", "$DATA ..\\files\\data.csv", "$SUBROUTINE ADVAN2",
            "$PK", "CL=THETA(1)*EXP(ETA(1));;", "$ERROR", "IPRED=F", "$TABLE ID TIME", "ID TIME IPRED",
            "NM-TRAN MESSAGES", "INITIAL ESTIMATE OF OMEGA:", "1.0E+03", "FIRST ESTIMATION WITH RECORD 1.",
            "仍需检查频律。。"]
    sample = doc(*text, terms=("THETA(1)", "IPRED"))
    assert [u.text for u in sample.units] == text
    assert visible_terms(sample.units[5], text[5]) == ["THETA(1)"]
    assert check_model(sample, [])["findings"] == []
    rows = check_model(sample, [decision(6,"THETA(1)"), decision(15,"频律")])["findings"]
    assert [f["source"]["line"] for f in rows] == [6,15]


@pytest.mark.parametrize(("text","line","quote"), [
    (["~~~r","a <- 1","摘要的的结论。。","$TABLE ID TIME","Patient had a fever..",
      "The summary was incomplete..","n=102","p=0.5.."], 3,"的的"),
    (["~~~r","freq <- c(1,2);;","~~~","正文。。"], 2,"freq"),
    (["Smith, A., Jones, R.B., et al., 2020.","应用来源（X Inc.；https://example.org）。",
      "这一段这里重复。。","正文，，结尾。","计算方式："], 5,"计算方式："),
    (["$PK","CL=THETA(1) ; 说明中的的字符。。"],2,"的的"),
    (["报告报告与分析分析是登记的用词，频律仍需核对。。"],1,"频律"),
])
def test_model_controls_code_caption_and_abbreviation_findings(text, line, quote):
    sample = doc(*text,terms=("THETA(1)", "报告报告","分析分析","freq"))
    assert not check_model(sample, [])["findings"]
    answer = check_model(sample, [decision(line,quote)])["findings"]
    assert len(answer) == 1
    assert answer[0]["source"]["line"] == line and answer[0]["source"]["offset"] == text[line-1].index(quote)


def test_merged_pdf_lines_retain_offsets():
    lines = ("$PK","CL=THETA(1);;","普通的的句子。。")
    text = " ".join(lines)
    unit = TextUnit("p",1,1,3,"paragraph",text,sub_lines=lines)
    sample = DocumentText([unit],1)
    prepare_language(sample, ("THETA(1)",))
    findings = check_model(sample, [decision(1, "的的"),decision(1,"。。")])["findings"]
    assert [f["source"]["offset"] for f in findings] == [text.index("的的"),text.index("。。")]


def test_caption_directory_and_actual_duplicate_remain_distinct():
    sample = doc("图 1 标题  8", "图 1 首次绘图", "图 1 另一幅图",
                 styles={1:"table of figures",2:"Caption",3:"Caption"})
    for u in sample.units:
        u.kind = "figure_caption"
    assert not check_model(sample, [])["findings"]
    row = decision(2,"首次绘图",related=[{"id":"U3","quote":"另一幅图"}])
    f, = check_model(sample,[row])["findings"]
    assert {f["source"]["line"],f["related"][0]["line"]} == {2,3}


def test_identical_code_and_paragraphs_keep_physical_sites():
    text = "审查报告须核对每个阶段的受试者人数以及对应的合计值。"
    sample = doc("$PK","CL=THETA(1)*EXP(ETA(1))","$PK","CL=THETA(1)*EXP(ETA(1))",text,text)
    assert not check_model(sample,[])["findings"]
    row = decision(5,text,related=[{"id":"U6","quote":text}])
    f, = check_model(sample,[row])["findings"]
    assert f["source"]["line"] == 5 and f["related"][0]["line"] == 6


def test_identical_cells_require_a_physical_column():
    unit = TextUnit("row",1,3,3,"table_row","分析分析  分析分析",
                    cells=(("a","分析分析"),("b","分析分析")), cell_positions={"a":(0,0),"b":(0,1)})
    sample = DocumentText([unit],1)
    prepare_language(sample, ("分析分析",))
    row = decision(1,"分析分析")
    unresolved = check_model(sample,[row])
    assert not unresolved["findings"] and unresolved["candidates"][0]["code"] == "column"
    row["source"]["column"] = 2
    assert check_model(sample,[row])["findings"][0]["source"]["unitId"] == "b"


@pytest.mark.parametrize(("quote","why","category","legacy_filter"),[
    ("TMAX_REF","TMAX_REF 看起来不连贯。","语句衔接","term"),
    ("本次记录 TMAX_REF。","“TMAX_REF”一词用法可疑。","词语误用","term"),
    ("本次记录 TMAX_REF。","前一个词疑似漏字。","疑似漏字",None),
    ("CL=THETA(1)","程序片段不是完整句子。","疑似残句","program"),
    ("THETA(1)","字母不连贯。","语句衔接","program"),
    ("THETA(1)","与上一段参数值不一致。","语句衔接",None),
    ("THETA(1)","单位和表中的单位存在冲突。","词语误用",None),
    ("0.3","这里的0.3疑为3，可能漏写一位。","错字",None),
    ("WGT","WGT 在上文指基线体重，本段指末次访视体重。","语句衔接",None),
    ("WGT","指标前后含义变化。","词语误用",None),
    ("WGT","同一个名称不能说明两组一致。","结论与明细",None),
    ("WGT","两处记录有实质差异。","前后矛盾",None),
    ("WGT","此处代词的指代不清。","指代不清",None),
])
def test_model_may_keep_a_registered_term_even_for_language_feedback(quote,why,category,legacy_filter):
    sample = doc("本次记录 TMAX_REF。","$PK","CL=THETA(1)","本次记录：0.3mg。","WGT",
                 terms=("TMAX_REF","0.3mg","WGT","绝对不传给模型的其他项目术语"))
    line = next(i for i,u in enumerate(sample.units,1) if quote in u.text)
    assert not check_model(sample,[])["findings"]
    answer = check_model(sample,[decision(line,quote,why,category)])
    finding, = answer["findings"]
    assert finding["source"]["excerpt"] == quote and finding["reason"] == why, legacy_filter
    assert answer["candidates"][0]["status"] == "accepted"
    assert not any("绝对不传给模型" in term for u in sample.units for term in visible_terms(u,u.text))
