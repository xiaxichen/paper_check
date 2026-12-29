"""Pen-and-paper counterexamples plus service-side evidence, status and resume checks."""
from io import BytesIO
from pathlib import Path
import json,sys
from unittest.mock import patch
import numpy as np
import pymupdf
import pytest
from docx import Document
from docx.shared import Inches

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"papercheck"))
from server.ai import aggregate_review,build_units
from server.ai import semantic,review_skills
from server.ai.pipeline import ReviewPipeline
from server.ai.image_audit import _pixel_keys
from server.locator import LocatorQuery,load_locator_index,validate_anchors
from server.orchestrator import Orchestrator
from server.results import ResultService
from server.snapshot import SnapshotService
from server.store import Store


def _drawing(orientation=0, *, modified=False, empty=False):
    with pymupdf.open() as image:
        page=image.new_page(width=310,height=183)
        page.draw_polyline([(25,20),(25,162),(300,162)],color=(.03,.07,.17))
        if not empty:
            points=[(46,134),(90,44),(152,82),(193,54),(252,117),(283,134)]
            if modified: points[1]=(90,45)
            page.draw_polyline(points,color=(.1,.3,.7),width=2.6)
            for x,y in points:
                page.draw_circle((x,y),4,fill=(.2,.1,.7),color=(.2,.1,.7))
            page.insert_text((134,32),"Measured signal",fontsize=11)
        pix=page.get_pixmap(alpha=False)
        data=np.frombuffer(pix.samples,dtype=np.uint8).reshape(pix.height,pix.width,3)
        if orientation&1:data=data[:,::-1]
        if orientation&2:data=data[::-1]
        return pymupdf.Pixmap(pymupdf.csRGB,pix.width,pix.height,data.tobytes(),False).tobytes("png")

def figures(path,case):
    pair=["图 1 受试者 P101 实测血药浓度","图 2 受试者 P102 实测血药浓度"]
    text="实测图形见图1和图2。"
    if case=="weeks":
        pair=["图1 患者12周实测图","图2 患者24周实测图"]
    if case=="shared":
        text="图1和图2共用同一原始图像用于对照。"
    if case=="independent":
        text="本研究图1和图2未共用图像，经过独立测量。"
    if case=="same":
        pair[1]=pair[1].replace("P102","P101")
    if case=="planned":
        pair[1]+="（模拟）"
    if case=="three":
        pair.append("图 3 受试者 P103 实测血药浓度")
    if case=="disclosed": pair[1]+="（两者共用原图）"
    plots=[_drawing(1 if i and case=="mirror" else 0,modified=i>0 and case=="modified",empty=case=="axes")
           for i in range(len(pair))]
    if path.suffix==".docx":
        d=Document()
        d.add_paragraph(text)
        for i,(c,data) in enumerate(zip(pair,plots)):
            drawing=d.add_picture(BytesIO(data),width=Inches(4))
            if case=="cropped" and i:
                from docx.oxml import OxmlElement
                crop=OxmlElement("a:srcRect");crop.set("l","2300")
                drawing._inline.xpath(".//pic:blipFill")[0].append(crop)
            d.add_paragraph(c)
        d.save(path)
    else:
        with pymupdf.open() as d:
            for idx,(c,data) in enumerate(zip(pair,plots)):
                p=d.new_page(width=420,height=320)
                if not idx:p.insert_text((36,29),text,fontsize=10,fontname="china-s")
                p.insert_image(pymupdf.Rect(36,52,346,235),stream=data)
                p.insert_text((36,253),c,fontsize=11,fontname="china-s")
            d.save(path)

def setup(tmp,path):
    store=Store(tmp/"store")
    s=SnapshotService(store)
    s.create_project("A")
    task,_=s.create_review("A","req",str(path.resolve()))
    repo=ResultService(store)
    return store,repo,Orchestrator(store,repo),task

@pytest.mark.parametrize("case,hit",[
    ("exact",True),("shared",False),("same",False),("planned",False),("modified",False),
    ("weeks",False),("disclosed",False),("independent",True),("axes",False),("three",True),
    ("cropped",False),("mirror",True)])
def test_word_image_edges(tmp_path,case,hit):
    path=tmp_path/"study.docx"
    figures(path,case)
    s,r,orch,t=setup(tmp_path,path)
    result=orch.start_review("A",t["taskId"])
    imgs=[f for f in result["findings"] if f["ruleId"]=="AI19-IMAGE-REPEAT"]
    assert len(imgs)==int(hit),result["coverage"]["directions"].get("AI19")
    if hit:
        img=imgs[0]
        assert img["severity"]=="Warning" and img["minTier"]=="standard"
        assert len(img["related"])==(2 if case=="three" else 1)
        assert "P101" in img["reason"] and "P102" in img["reason"]
        if case=="three":assert "P103" in img["reason"]
        if case=="mirror":assert "左右镜像" in img["reason"]
        assert img["source"]["locationId"] != img["related"][0]["locationId"]
        idx=load_locator_index(s,"A",t["documentVersion"])
        assert not any(m["problems"] for m in validate_anchors(imgs,LocatorQuery(idx)))
        for tier,show in (("relaxed",False),("standard",True),("strict",True)):
            found=r.query("A",t["taskId"],result["resultId"],tier)
            assert any(f["ruleId"]==img["ruleId"] for f in found["findings"]) is show
    if case in ("cropped","axes"):
        assert result["status"]=="partial"
        assert "个体图像比对" in result["restrictedNote"]

@pytest.mark.parametrize("case,hit",[("exact",True),("modified",False),("same",False),("shared",False)])
def test_pdf_image_edges(tmp_path,case,hit):
    path=tmp_path/"study.pdf"
    figures(path,case)
    s,r,orch,t=setup(tmp_path,path)
    result=orch.start_review("A",t["taskId"])
    imgs=[f for f in result["findings"] if f["ruleId"]=="AI19-IMAGE-REPEAT"]
    assert len(imgs)==int(hit),result["coverage"]["directions"].get("AI19")
    if imgs:
        assert (imgs[0]["source"]["pageNo"],imgs[0]["related"][0]["pageNo"])==(1,2)
        assert imgs[0]["minTier"]=="standard" and imgs[0]["severity"]=="Warning"

def test_all_transform_keys():
    digests=[_pixel_keys(pymupdf.Pixmap(_drawing(i))) for i in range(4)]
    assert len(set(digests[0]))==4
    for i,values in enumerate(digests):
        assert values[i]==digests[0][0]

def _model_candidate(a,b,reason="请核对两条记录的差异。",category="前后矛盾",same_unit=False):
    d=build_units([{"text":a+"，"+b}] if same_unit else [{"text":a},{"text":b}])
    batch=next(semantic._batches(d))
    return semantic._candidate({"category":category,"source":{"id":"U1","quote":a},
                  "related":[{"id":"U1" if same_unit else "U2","quote":b}],"reason":reason},batch,"1")

@pytest.mark.parametrize("first,second",[
  ("变化量为 -2.46","变化量为 2.46"),("变化量为 24.6","变化量为 2.46"),
  ("变化量为 −4.21","变化量为 4.21"),("变化量为 >2.46","变化量为 <2.46"),
  ("变化量为 20%","变化量为 20‰")])
def test_same_line_preserves_numeric_meaning(first,second):
    f=_model_candidate(first,second,same_unit=True)
    for ref in (f["source"],*f["related"]): ref["locationId"]="loc"
    row,=aggregate_review([{"direction":"semantic","findings":[f]}])["findings"]
    assert [ref["excerpt"] for ref in (row["source"],*row["related"])]==[first,second]

@pytest.mark.parametrize("bad",["作者显然在造假。","必须追责作者伪造数据。","研究者有意隐瞒结果，学术诚信存在严重问题。",
  "The authors manipulated data.","Fraud is confirmed.","数据涉嫌蓄意删减。","数据造 假。","作者故意操纵数据以误导读者。"])
def test_no_misconduct_verdict(bad):
    with pytest.raises(ValueError):
        _model_candidate("受试者 01 的数据为 1.00","受试者 02 的数据为 2.00",bad)

def test_integrity_needs_independent_measurements():
    with pytest.raises(ValueError):
        _model_candidate("01","02",category="数据完整性")
    with pytest.raises(ValueError):
        _model_candidate("受试者01实测浓度3.25","受试者02实测浓度3.25",category="数据完整性")
    first="受试者01实测浓度为1.39、2.26、6.12、3.25"
    second=first.replace("01","02")
    hit=_model_candidate(first,second,reason="无关评论。",category="数据完整性")
    assert hit["severity"]=="Warning" and hit["minTier"]=="standard"
    assert "无关评论" not in hit["reason"] and "4 个" in hit["reason"]
    with pytest.raises(ValueError):
        _model_candidate(first,second+"，共用实测数据",category="数据完整性")

def test_reject_pair_without_shared_topic():
    with pytest.raises(ValueError):
        _model_candidate("本次分组由随机序列决定","归档材料统一使用白色封面")

def test_context_instructions_and_table_ownership():
    d=build_units([{"text":"主要终点采用 PBPK 预测值，结果却称实测。"},{"kind":"table_row","text":"A  2.3  3.4"}])
    d.units[1].cells=(("c0","A"),("c1","2.3"),("c2","3.4"))
    batch=next(semantic._batches(d))
    instruction=semantic._instructions(batch,{})
    assert all(s in instruction for s in ("终点","预设","药理证据","指代","实测"))
    assert semantic._evidence({"id":"U2","quote":"3.4"},batch)["unitId"]=="c2"
    with pytest.raises(ValueError):
        semantic._evidence({"id":"U2","quote":"2.3  3.4"},batch)
    d.units[1].cells=(("c0","2.3"),("c1","2.3"))
    with pytest.raises(ValueError):
        semantic._evidence({"id":"U2","quote":"2.3"},batch)

def test_registry_fail_closed_and_snapshot_counts(tmp_path,monkeypatch):
    d=Document(); d.add_paragraph("研究结论【待填写】。"); path=tmp_path/"draft.docx"; d.save(path)
    s,repo,engine,t=setup(tmp_path,path)
    real=review_skills.execute
    def simulated(key,*args,**kwargs):
        if key=="AI14":raise ValueError("hidden provider path")
        return real(key,*args,**kwargs)
    monkeypatch.setattr(review_skills,"execute",simulated)
    result=engine.start_review("A",t["taskId"])
    assert result["status"]=="partial" and "统计自洽" in result["restrictedNote"]
    assert "hidden provider" not in json.dumps(result,ensure_ascii=False)
    saved=repo.reload("A",result["resultId"])
    skills={a["id"]:a for a in saved["coverage"]["reviewSkills"]["skills"]}
    assert len(skills)==8 and skills["statistics"]["status"]=="limited"
    assert skills["semantic"]["status"]=="inactive"
    assert any(f["ruleId"]=="AI17-PLACEHOLDER" for f in saved["findings"])
    assert next(e for e in result['events'] if e['eventType']=='reviewing_complete')["data"]["hasFindings"]

def test_old_receipt_upgrades_without_another_semantic_pass(tmp_path):
    d=Document();d.add_paragraph("程序错误！未找到引用源。"); path=tmp_path/"draft.docx"; d.save(path)
    s,repo,engine,t=setup(tmp_path,path)
    # Interrupt the job at the next checkpoint, leaving only the pre-upgrade parent result.
    original_start=ReviewPipeline.run
    def pause(pipeline,direction,prior):
        value=original_start(pipeline,direction,prior)
        if direction=="AI02":
            value.pop("additionalChecks",None)
            engine.request_interrupt("A",t["taskId"])
        return value
    with patch.object(ReviewPipeline,"run",pause):
        result=engine.start_review("A",t["taskId"])
        assert result["status"]=="interrupted"
    with patch.object(ReviewPipeline,"_base_check",autospec=True,side_effect=ReviewPipeline._base_check) as record:
        latest=Orchestrator(s,repo).resume_review("A",t["taskId"])
        assert all(call.args[1]!="AI02" for call in record.call_args_list)
    assert latest["status"]=="completed"
    assert [r["ruleId"] for r in latest["findings"]]==["AI17-FIELD"]
    assert latest["coverage"]["modelReview"]["calls"]==0
    assert latest["coverage"]["directions"]["AI17"]["candidateCount"]==1

def test_no_autogenerated_ordinal_as_printed_label(tmp_path):
    d=Document();d.add_paragraph("附录表 1 显示，实测 Cmax 为 2.5 mg/L。")
    d.add_paragraph("另附一份独立计算结果。")
    t=d.add_table(rows=2,cols=3)
    for n,row in enumerate([["参数","预测值（mg/L）","实测值（mg/L）"],["Cmax","2.5","1.7"]]):
        for c,text in enumerate(row):t.cell(n,c).text=text
    path=tmp_path/"draft.docx";d.save(path)
    store,repo,orch,receipt=setup(tmp_path,path)
    task=orch.start_review("A",receipt["taskId"])
    assert not any(f["ruleId"]=="AI16-PREDICTION-OBSERVED" for f in task["findings"])

def test_external_caption_and_stage_differences():
    for text in ("模型参考文献[6]中的图2。","来源见另附补充材料的表2。",
                  "共收集108例受试者的血药浓度记录712条，其中剔除58条。\n\n最终纳入建模的血药浓度记录为654条，涉及103例受试者。"):
        from server.ai import review_plain_text
        assert not [r for v in review_plain_text(text).values() for r in v["findings"] if r["severity"]=="Error"]
    assert any(r["ruleId"]=="AI03-REF-MISSING" for r in review_plain_text("文献[6]的表1与本稿表3不同。")["AI03"]["findings"])


@pytest.mark.parametrize("first,second",[
    ("受试者 S01 在0.50、1.00、2.00、4.00小时的实测浓度为5.1、8.2、4.3、2.5。",
     "受试者 S02 在0.50、1.00、2.00、4.00小时的实测浓度为6.3、7.5、3.1、1.2。"),
    ("受试者01的实测浓度为1.39、2.26、6.12、3.25 ng/mL","受试者02的实测浓度为1.39、2.26、6.12、3.25 mg/mL"),
    ("受试者A01的实测浓度为1.39、2.26、6.12、3.25","受试者A-001的实测浓度为1.39、2.26、6.12、3.25"),
    ("受试者01的实测浓度为1.39、2.26、6.12、3.25、1.3","受试者02的实测浓度为1.39、2.26、6.12、3.25、2.4")
])
def test_shared_clock_or_prefix_is_not_a_common_trajectory(first,second):
    with pytest.raises(ValueError):
        _model_candidate(first,second,category="数据完整性")

@pytest.mark.parametrize("label",["疑似重复","指代不清","前后矛盾","词语误用"])
def test_allegations_do_not_change_with_category(label):
    with pytest.raises(ValueError):
        _model_candidate("本研究使用两组模型","本研究使用三组模型",reason="作者涉嫌窃取他人成果。",category=label)
