"""把既有 QA02 虚构测试稿转换为可在工作台选择的 DOCX，保留原文与表格。"""
from pathlib import Path
from argparse import ArgumentParser
import re

from docx import Document
from docx.shared import Cm, Pt
from docx.enum.section import WD_ORIENT

ROOT=Path(__file__).resolve().parents[1]
SAMPLE=ROOT/"tests/fixtures/clinical/合成样稿-PPK-PBPK-01.md"


def convert(path: Path, source: Path = SAMPLE):
    doc=Document()
    table=None
    for line in source.read_text().splitlines():
        if not line or line.startswith("---"):
            table=None
            continue
        if line.startswith("#"):
            text=line.lstrip("#").strip()
            level=len(line)-len(line.lstrip("#"))
            doc.add_heading(text,level=level-1)
        elif line.startswith("|"):
            if re.match(r"^\|\s*[:\-]",line): continue
            values=[i.strip() for i in line.split("|")[1:-1]]
            if table is None:
                table=doc.add_table(rows=0,cols=len(values))
                table.style="Table Grid"
            cells=table.add_row().cells
            for c,x in zip(cells,values):
                c.text=x
        else:
            doc.add_paragraph(line.removeprefix("- ").removeprefix("> ").replace("**",""))
    for section in doc.sections:
        section.orientation = WD_ORIENT.LANDSCAPE
        section.page_width = Cm(29.7)
        section.page_height = Cm(21)
        section.left_margin = section.right_margin = Cm(1.8)
        section.top_margin = section.bottom_margin = Cm(1.8)
    doc.styles["Normal"].font.size = Pt(11)
    for grid in doc.tables:
        for cell in grid.rows[0].cells:
            for p in cell.paragraphs:
                for run in p.runs:
                    run.bold=True
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as out:
        doc.save(out)


if __name__ == "__main__":
    args=ArgumentParser(description=__doc__)
    args.add_argument("output",type=Path)
    convert(args.parse_args().output)
