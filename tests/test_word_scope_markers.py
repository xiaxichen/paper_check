"""Only empty anchors and previews owned by the same embedded object are redundant."""
from pathlib import Path
from zipfile import ZipFile
import sys

from lxml import etree as ET
from docx import Document
import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"papercheck"))
from server.source_coverage import preflight
from server.word_scope import _W, _M, _BLIP, _OLE, _SHAPE, _VML, bookmark_anchor, WordScope


def obj(paragraph, ident, *, actual=None, kind='Embed', image=True):
    root=ET.SubElement(ET.SubElement(paragraph,_W+"r"),_W+"object")
    if image:
        ET.SubElement(ET.SubElement(root,_SHAPE,id=actual or ident),_VML)
    ET.SubElement(root,_OLE,ShapeID=ident,Type=kind,ProgID="Equation.3")
    return root


def write(source, paragraph, anchors=()):
    d=Document()
    d.add_paragraph("Main paragraph")
    d.element.body.insert(1,paragraph)
    for i,item in enumerate(anchors,2):
        d.element.body.insert(i,item)
    d.save(source)
    return preflight([(source,"synthetic.docx")])


def test_embedded_previews_share_one_diagnostic_per_paragraph(tmp_path):
    p=ET.Element(_W+"p")
    ET.SubElement(ET.SubElement(p,_W+"r"),_W+"t").text="Readable"
    obj(p,"privateShape1")
    obj(p,"privateShape2")
    for v in ("x","y"):
        ET.SubElement(ET.SubElement(ET.SubElement(p,_M+"oMath"),_M+"r"),_M+"t").text=v
    raw=ET.tostring(p)
    path=tmp_path/"fixture.docx"
    data=write(path,p)
    assert len(data["gaps"])==2
    assert {q["location"] for q in data["gaps"]}=={"第 2 段"}
    assert "内嵌对象 2 个" in str(data["gaps"]) and "数学公式 2 个" in str(data["gaps"])
    assert "2 张对象预览图" in str(data["gaps"])
    assert "privateShape" not in str(data) and "Readable" not in str(data)
    assert data["files"][0]["rows"]==2
    with ZipFile(path) as z:
        visibility=WordScope(z)
    element=ET.fromstring(raw)
    visibility.filter(element)
    assert len(list(element.iter(_W+"object")))==2
    assert len(list(element.iter(_VML)))==2
    assert not list(element.iter(_M+"t"))
    assert [r.text for r in element.iter(_W+"t")]==["Readable"]


@pytest.mark.parametrize('mode',['different','link','missing','ambiguous','separate','blip'])
def test_unproved_preview_and_separate_image_are_preserved(tmp_path,mode):
    p=ET.Element(_W+"p")
    item=obj(p,"key",actual="other" if mode=='different' else None,
             kind='Link' if mode=='link' else 'Embed')
    if mode=="missing":
        item.find(_OLE).attrib.pop("ShapeID")
    if mode=="ambiguous":
        ET.SubElement(ET.SubElement(item,_SHAPE,id="key"),_VML)
    if mode=="separate":
        ET.SubElement(ET.SubElement(ET.SubElement(p,_W+"r"),_SHAPE,id="different"),_VML)
    if mode=="blip":
        ET.SubElement(ET.SubElement(p,_W+"r"),_BLIP)
    gaps=write(tmp_path/"test.docx",p)["gaps"]
    assert len(gaps)==2 and "内嵌对象" in str(gaps) and "图片" in str(gaps)


def test_object_without_preview_remains_an_unread_gap(tmp_path):
    p=ET.Element(_W+"p")
    obj(p,"test",image=False)
    gaps=write(tmp_path/"test.docx",p)["gaps"]
    assert len(gaps)==1 and "内嵌对象" in str(gaps) and "合并" not in str(gaps)


def test_only_proven_empty_bookmarks_are_ignored(tmp_path):
    begin=ET.Element(_W+"bookmarkStart",{_W+"id":"1",_W+"name":"PRIVATE_TEST_BOOKMARK"})
    end=ET.Element(_W+"bookmarkEnd",{_W+"id":"1"})
    data=write(tmp_path/"test.docx",ET.Element(_W+"p"),[begin,end])
    assert not data["gaps"] and "PRIVATE_TEST_BOOKMARK" not in str(data)
    assert bookmark_anchor(begin) and bookmark_anchor(end)
    assert len(data["excluded"])==1 and "空白" in data["excluded"][0]["reason"]


@pytest.mark.parametrize("what",["missing-id","bad-id","text","foreign","attributes","element","embedded"])
def test_unknown_or_nonempty_elements_still_reported(tmp_path,what):
    marker=ET.Element(_W+("bookmarkEnd" if what!="foreign" else "sdt"),{_W+"id":"1"})
    if what=="missing-id":marker.attrib.clear()
    if what=="bad-id":marker.set(_W+"id","-")
    if what=="text":marker.text="PRIVATE"
    if what=="attributes":marker.set("unknown","PRIVATE")
    if what=="element":ET.SubElement(marker,_W+"t").text="PRIVATE"
    if what=="embedded":obj(marker,"PRIVATE")
    assert not bookmark_anchor(marker)
    data=write(tmp_path/"test.docx",ET.Element(_W+"p"),[marker])
    assert len(data["gaps"])==1 and "PRIVATE" not in str(data)
