"""Run under the relocated interpreter with -IB. No project imports or user setup."""
import ctypes
import importlib.metadata
import io
import json
import os
from pathlib import Path
import site
import ssl
import sys
import sysconfig

import docx
import lxml.etree
import numpy
import openpyxl
import pymupdf
import server
import server.app
from server.ai.guidance import REFERENCES
from server.ai.full_review import FullReview
from server.ai.cross_reports import compare
from server.review_chat import ChatService
from server.ai.review_skills import catalog

base = Path(sys.executable).resolve().parents[1]
assert sys.flags.isolated and sys.dont_write_bytecode and not site.ENABLE_USER_SITE
assert Path(sys.prefix).resolve() == base == Path(sys.base_prefix).resolve()
assert Path(sysconfig.get_config_var("BINDIR")).resolve() == base / "bin"
assert all(Path(entry).resolve().is_relative_to(base) for entry in sys.path)
assert all(Path(module.__file__).resolve().is_relative_to(base)
           for module in list(sys.modules.values())
           if getattr(module, "__file__", None) and module.__name__ != "__main__")
assert ssl.create_default_context().cert_store_stats()["x509_ca"] > 0
# Load the framework as the settings implementation does. No Keychain operation.
assert ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")
assert numpy.array_equal(numpy.arange(4).reshape(2, 2) @ [1, 2], [2, 8])
assert numpy.linalg.det(numpy.eye(3)) == 1
with pymupdf.open() as pdf:
    page = pdf.new_page()
    page.insert_text((40, 80), "Packaging check")
    assert "Packaging check" in page.get_text()
    assert page.get_pixmap().width > 0
    from server.ai.pdf_review import PDFReview
    from server.ai.vision_records import decode_pages
    from server.pdf_png import validate_pdf_png
    from server.pdfvision import plan_pages
    assert callable(PDFReview.review)
    assert callable(plan_pages)
    validate_pdf_png(page.get_pixmap(dpi=90).tobytes("png"))
    assert decode_pages('{"pages":[{"id":"U1","status":"empty","blocks":[]}]}',[1])[1]["status"]=="empty"
    # A horizontal-rule table must remain usable without a developer's
    # optional layout package. Exercise production geometry and cell values.
    from server.pdfparse import PDFParseEngine, PageIndex
    import contextlib
    rows = [("Group","Observed","Eligible"),("A","13","12"),("B","11","10"),("Total","24","23")]
    page.insert_text((42,112),"Table 4 Measured data")
    for i, values in enumerate(rows):
        for col, text in enumerate(values):
            page.insert_text((42+col*150,140+i*22),text)
        page.draw_line((38,145+i*22),(470,145+i*22))
    engine=PDFParseEngine(None)
    record=PageIndex(pageNo=1,width=page.rect.width,height=page.rect.height)
    record.textLines=engine._extract_page_text(page,1)
    with contextlib.redirect_stdout(io.StringIO()):
        record.tables=engine._extract_tables(page)
    engine._layout(page,record)
    assert len(record.tables)==1 and record.tables[0].data==[list(r) for r in rows]
    assert record.tables[0].cellBboxes[3][2] and record.tables[0].tableLabel=="4"
word = io.BytesIO()
docx.Document().save(word)
assert docx.Document(word).sections
excel = io.BytesIO()
book = openpyxl.Workbook()
book.active["A1"] = "OK"
book.save(excel)
assert openpyxl.load_workbook(excel).active["A1"].value == "OK"
assert all(callable(obj) for obj in (FullReview, compare, ChatService))
ai_path = Path(server.__file__).parent / "ai"
assert not any(ai_path.glob("*_audit.py"))
assert not any((ai_path / f"{name}.py").exists() for name in (
    "ai02_text", "ai03_structure", "ai04_numeric", "ai05_figure", "ai06_logic", "ai10_ppk",
    "ai11_pbpk", "ai12_guideline", "table_reuse", "figure_reuse", "material_gaps",
    "comparison_facts", "material_facts", "model_hook", "round_clinical", "rules", "scope_match"))
print(json.dumps({
    "architecture": os.uname().machine,
    "service": server.__version__,
    "python": sys.version.split()[0],
    "packages": {item.name: item.version for item in importlib.metadata.distributions()},
    "muPDF": pymupdf.mupdf_version,
    "libxml2": ".".join(map(str, lxml.etree.LIBXML_VERSION)),
    "libxslt": ".".join(map(str, lxml.etree.LIBXSLT_VERSION)),
    "tls": ssl.OPENSSL_VERSION,
    "reviewDirections": ["semantic"],
    "reviewSkills": catalog(),
    "horizontalRuleTableChecked": True,
    "guidelines": [{"id": key, **data} for key, data in REFERENCES.items()],
    "reviewMode": "ai-only",
}, ensure_ascii=False))
