"""Synthetic two-study demonstration for the desktop's import and evidence checks."""
from io import BytesIO
from pathlib import Path
import json
import zipfile

from docx import Document
from openpyxl import Workbook
import pymupdf


def word(title, paragraphs=(), table=()):
    doc = Document()
    doc.add_heading(title,0)
    for s in paragraphs:
        doc.add_paragraph(s)
    if table:
        box = doc.add_table(rows=len(table),cols=len(table[0]))
        box.style = "Table Grid"
        for row, values in zip(box.rows,table):
            for cell, value in zip(row.cells,values):
                cell.text = str(value)
    f=BytesIO()
    doc.save(f)
    return f.getvalue()


def workbook(rows, sheet="入组统计"):
    book = Workbook()
    book.active.title = sheet
    for row in rows:
        book.active.append(row)
    for n in "ABC":
        book.active.column_dimensions[n].width = 26
    f=BytesIO()
    book.save(f)
    book.close()
    return f.getvalue()


def portable(texts):
    with pymupdf.open() as book:
        page=book.new_page()
        for i,line in enumerate(texts):
            page.insert_text((48,64+i*30),line,fontname="china-s",fontsize=13 if i else 18)
        return book.tobytes()


def examples():
    return {
        "01-临床/临床试验报告.docx":word("临床试验报告（合成示例）",[
            "研究编号 CL-101。研究目的为核对样本量。","研究结果","本研究共纳入118例受试者。",
            "入组统计见附表.xlsx。定义见共用说明.docx。","研究结论","本报告仅用于验证审稿工具。"]),
        "01-临床/附表.xlsx":workbook([["研究编号","纳入人数（例）"],["CL-101",108]]),
        "02-药理/群体药代动力学报告.pdf":portable(["群体药代动力学报告","研究编号 PK-202。",
            "研究结果","本研究共纳入72例受试者。","入组统计见附表.xlsx。定义见共用说明.docx。",
            "研究结论","本报告仅用于验证审稿工具。"]),
        "02-药理/附表.xlsx":workbook([["研究编号","纳入人数（例）"],["PK-202",72]]),
        "共用/共用说明.docx":word("指标定义与支持材料",[
            "纳入人数指符合本研究纳入条件的受试者人数。","各研究分别统计，数据均为合成示例。"]),
        "说明.txt":"本文件用于验证跳过不支持的文件时会向用户说明。\n".encode(),
    }


def archive(entries):
    buf=BytesIO()
    with zipfile.ZipFile(buf,"w",zipfile.ZIP_DEFLATED) as z:
        for name,data in entries.items():
            z.writestr(name,data)
    return buf.getvalue()


def envelope(entries,kind="zip"):
    if kind=="zip":
        entries={"项目材料.zip":archive(entries)}
    header=json.dumps({"kind":kind,"files":[{"path":name,"size":len(raw)}
                               for name,raw in entries.items()]},ensure_ascii=False).encode()
    return len(header).to_bytes(4,"big")+header+b"".join(entries.values())


def issue_fixture(root):
    entries=examples()
    root.mkdir(exist_ok=False,parents=True)
    for path,raw in entries.items():
        p=root/"项目文件夹"/path
        p.parent.mkdir(parents=True,exist_ok=True)
        p.write_bytes(raw)
    (root/"双报告与佐证.zip").write_bytes(archive(entries))
    reports={name:data for name,data in entries.items() if "报告." in name}
    extra={k:v for k,v in entries.items() if k not in reports and not k.endswith(".txt")}
    (root/"01-首次报告.zip").write_bytes(archive(reports))
    (root/"02-补交佐证.zip").write_bytes(archive(extra))
    (root/"第三次提交（修订）").mkdir()
    revision=workbook([["研究编号","纳入人数（例）"],["CL-101",118]])
    (root/"第三次提交（修订）"/"02-补交佐证.zip").write_bytes(archive({"01-临床/附表.xlsx":revision}))


if __name__=="__main__":
    import sys
    issue_fixture(Path(sys.argv[1]))
