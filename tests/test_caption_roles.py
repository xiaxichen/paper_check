"""Cross-format regression for captions, prose references and intentional copies."""
import sys
from pathlib import Path
import pytest
from docx import Document
import pymupdf

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"papercheck"))
from server.caption_role import prose_reference
from server.ocr_layout import caption_label, TABLE_CAPTION, FIGURE_CAPTION
sys.path.insert(0, str(Path(__file__).resolve().parent))
import chat_review_fixture as fixed
from server.ai.units import _classify_block
from server.locator import load_locator_index


@pytest.mark.parametrize("label",["表1","表 1 ","图2","图 3-7 "])
@pytest.mark.parametrize("predicate",[
    "所列区间与原文相符。","仅纳入资料齐全的参加者。",
    "为研究结果，下一条另行说明。","把三项结果放在一起展示。",
    "录自研究人员的登记簿。","摘录了第一个时间点的结果。",
    "显示的六项数据采用同一计数方法。","依据统一条件比较。",
    "按预设规则计算。","给出了纳入的两组。",
    "与表 5 共用对照。","的结果采用前述公式计算。","中列出的日期来自申请表。",
])
def test_sentence_initial_label_is_a_reference(label,predicate):
    s=label+predicate
    assert prose_reference(s)
    assert _classify_block([s],is_header=False,is_footer=False)=="paragraph"
    assert not caption_label(s,TABLE_CAPTION if label.startswith("表") else FIGURE_CAPTION)


@pytest.mark.parametrize("title",[
    "中心患者基线特征","中位浓度与均值","中国研究中心","中央室参数",
    "中性粒细胞计数","中期结果","个体受试者清单",
    "（续）分析结果","用药剂量与间隔","按中心分层的响应率",
    "实际观察值与预测值","为期七天的观察记录","生理参数与模型输出",
])
@pytest.mark.parametrize("prefix",["表 1 ","图 2 "])
def test_caption_remains_a_caption(prefix,title):
    text=prefix+title
    assert not prose_reference(text)
    kind="table_caption" if prefix.startswith("表") else "figure_caption"
    assert _classify_block([text],is_header=False,is_footer=False)==kind
    assert caption_label(text,TABLE_CAPTION if prefix.startswith("表") else FIGURE_CAPTION)


def evaluate(tmp,path,opinions=()):
    store,task,packets=fixed.exercise(tmp,path,opinions)
    index=load_locator_index(store,"trial",task["documentVersion"])
    assert index.taskId==task["taskId"]
    return task["findings"],index,packets[0]["units"]


@pytest.mark.parametrize("before",[True,False])
@pytest.mark.parametrize("kind",["docx","pdf"])
def test_real_file_reference_before_or_after(tmp_path,kind,before):
    path=tmp_path/("report."+kind)
    title="表1  两组基线资料"
    ref="表1仅纳入有有效录像的受试者。"
    rows=[["组别","年龄"],["甲组","31"],["乙组","28"]]
    if kind=="docx":
        doc=Document()
        doc.add_heading("观察条件",1)
        if before:doc.add_paragraph(ref)
        doc.add_paragraph(title,"Caption")
        table=doc.add_table(rows=3,cols=2)
        for i,row in enumerate(rows):
            for j,value in enumerate(row):
                table.cell(i,j).text=value
        if not before:doc.add_paragraph(ref)
        doc.save(path)
    else:
        with pymupdf.open() as d:
            page=d.new_page(width=540,height=700)
            for y,line in [(65,"观察条件"),(95 if before else 300,ref),(130,title)]:
                page.insert_text((40,y),line,fontname="china-s",fontsize=11)
            for i in range(4):page.draw_line((40,145+i*32),(380,145+i*32))
            for x in (40,210,380):page.draw_line((x,145),(x,241))
            for i,row in enumerate(rows):
                for j,v in enumerate(row):page.insert_text((51+j*170,166+i*32),v,fontname="china-s",fontsize=10)
            d.save(path)
    items,index,units=evaluate(tmp_path,path)
    assert not items
    assert any("仅纳入" in r["text"] for r in units)
    assert any("两组基线资料" in r["text"] for r in units)
    assert any(u.kind == "table_cell" and u.excerpt=="31" for u in index.units)


def test_actual_duplicate_table_number_is_reported(tmp_path):
    d=Document()
    d.add_paragraph("先后检查两种口径，见表1。")
    for i,section in enumerate(("入组年龄","采样时间")):
        d.add_paragraph("表1  "+section,"Caption")
        t=d.add_table(rows=2,cols=2)
        for r,values in enumerate([["项目","原始记录"],[section,str(25+i)]]):
            for j,v in enumerate(values):
                t.cell(r,j).text=v
        d.add_paragraph("本部分记录已经复核。")
    p=tmp_path/"twotables.docx";d.save(p)
    duplicate=fixed.issue("表号重复","表1  入组年龄","表1  采样时间",severity="Error")
    hits,_,_=evaluate(tmp_path,p,[duplicate])
    assert hits[0]["severity"]=="Error"
    assert hits[0]["source"]["paragraphNo"] != hits[0]["related"][0]["paragraphNo"]
    assert not evaluate(tmp_path,p)[0]


@pytest.mark.parametrize("lead,expected",[
    ("以下两段同属同一份报告。先列出原稿，再逐字转录，用于归档核对。",False),
    ("下列两段取自原始记录和逐字转写的电子文本，现并列展示。",False),
    ("下列两段均由不同参与者逐字转写。",True),
    ("下列两段分别由不同医师独立录入。",True),
    ("下列两段未逐字转写。",True),
    ("每份记录均需保留原始文件。",True),
])
def test_intentionally_paired_transcription(lead,expected):
    text="评估员在门诊采样完成后按照时间戳登记，随后依照研究方案重新核对观察时长。" * 4
    texts=[lead,"现场纸本\n"+text,"转写副本\n"+text]
    proposal=fixed.issue("转写核验","现场纸本","转写副本",lead)
    items=fixed.decision(texts,[proposal] if expected else [])
    assert len(items)==int(expected)
    if items:
        assert items[0]["related"][-1]["excerpt"]==lead


@pytest.mark.parametrize("heading,text,yes",[
    ("虚拟受试者生成","根据招募地区的汇总数据建立各层。按层抽取年龄及性别。",True),
    ("虚拟人群的构建","按入组人群的实测资料进行验证。仅比较身高与性别。",False),
    ("仿真条件","按招募区域的汇总资料分层，在组内抽取年龄与身高。",False),
    ("虚拟人群的生成","未按招募区域的汇总资料分层，在组内抽取年龄与身高。",False),
    ("虚拟人群的生成","本项目按招募区域的汇总资料分层，在组内抽取年龄与身高。",True),
    ("虚拟人群的生成","按地区构建人群，资料来源尚未确定。",False),
])
def test_named_section_and_concrete_demographics_together(heading,text,yes):
    proposal=fixed.issue("人群来源",text,heading)
    rows=fixed.decision([heading,text],[proposal] if yes else [],section=heading)
    assert len(rows)==int(yes)
    if rows:
        assert rows[0]["source"]["section"]==heading


@pytest.mark.parametrize("lead",[
    "样品原值详见本研究文末附表乙。","全部结果收录于附件二。","受试者时间点见于附录B。",
])
def test_appendix_pointer_accepts_either_explicit_model_outcome(lead):
    second="附录B登记的是入组资料。"
    row,=fixed.decision([lead,second],[fixed.issue("附录核实",lead,second)])
    assert row["related"][0]["excerpt"]==second
    assert not fixed.decision([lead,second])

@pytest.mark.parametrize("title",[
    "表1　按批次列出的两次清点结果","表 2  按年龄分层的应答率",
    "表1按研究中心列出的统计结果","表3 根据原始记录给出的可评价人数",
    "图 3  由两家实验室分别测量的原始记录","图1 使用单室模型估计的浓度曲线",
])
def test_nominalised_verb_describes_a_title(title):
    assert not prose_reference(title)
    expected="table_caption" if title.startswith("表") else "figure_caption"
    assert _classify_block([title],is_header=False,is_footer=False)==expected


@pytest.mark.parametrize("caption",[
    "表1　按批次列出的两次清点结果","表1 按治疗组给出的入组资料",
    "表1显示的结果与入组资料","表1　采用模型一与模型二的参数比较",
    "表1　各访视时间、采集方法和计数依据",
])
@pytest.mark.parametrize("after",[True,False])
def test_adjacent_styled_table_label_is_not_a_missing_reference(tmp_path,caption,after):
    d=Document()
    d.add_heading("补充方法",level=1)
    d.add_paragraph("本节提供有关原始记录的信息。")
    if not after:d.add_paragraph(caption,"Caption")
    t=d.add_table(rows=2,cols=2)
    for i,values in enumerate([["范围","观测人数"],["东区","51"]]):
        for j,v in enumerate(values):t.cell(i,j).text=v
    if after:d.add_paragraph(caption,"Caption")
    src=tmp_path/"labeled.docx";d.save(src)
    findings,index,_=evaluate(tmp_path,src,[fixed.issue("表题引用",caption)])
    assert findings[0]["source"]["excerpt"]==caption
    assert any(u.tableLabel=="1" for u in index.units if u.kind=="table_cell")


@pytest.mark.parametrize("label",["图 1 所示信号的均值","图1 显示的波形示例","图 1 使用两组数据绘制的趋势图"])
def test_word_figure_caption_preserves_its_role(tmp_path,label):
    d=Document()
    d.add_paragraph("图1所示波形经预处理后用于后续检验。")
    d.add_paragraph(label,"Caption")
    path=tmp_path/"figure.docx";d.save(path)
    findings,index,rows=evaluate(tmp_path,path)
    assert not findings
    assert any(r["text"]==label and r["kind"]=="figure_caption" for r in rows)
    assert any(u.figureLabel=="1" for u in index.units)


def test_neighbor_caption_beats_a_reference_on_the_other_side(tmp_path):
    d=Document()
    d.add_paragraph("表 6 表明试验组信息齐全。")
    t=d.add_table(rows=2,cols=2)
    for i,row in enumerate([["组别","人数"],["试验组","19"]]):
        for j,v in enumerate(row):t.cell(i,j).text=v
    d.add_paragraph("表 6 按不同的组别给出的人数","Caption")
    file=tmp_path/"after.docx";d.save(file)
    findings,index,rows=evaluate(tmp_path,file)
    assert not findings
    assert any(u.tableLabel=="6" for u in index.units if u.kind=="table_cell")
    assert any("试验组信息齐全" in r["text"] for r in rows)
