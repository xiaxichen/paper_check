"""Review only PDF page content. Exclude annotations, widgets and link targets.

A page created by PyMuPDF can expose FreeText annotation strings in a TextPage
as well as on a pixmap. Clear the page's annotation array in the transient PDF
object *before* loading the page. No save, replacement or incremental write is
performed. Callers own their document handle and the existing PDF render lock.
"""
from pathlib import Path

import pymupdf


def annotated(doc, index):
    kind, value = doc.xref_get_key(doc.page_xref(index), "Annots")
    return kind != "null" and value not in ("[]", "null")


def has_annotations(path: Path) -> bool:
    from .pdfvision import _RENDER_LOCK
    with _RENDER_LOCK, pymupdf.open(path) as doc:
        if not doc.is_pdf or doc.needs_pass:
            raise ValueError("无法核对旧版 PDF 的批注范围。")
        return any(annotated(doc,n) for n in range(doc.page_count))


def content_page(doc, index):
    if annotated(doc,index):
        doc.xref_set_key(doc.page_xref(index), "Annots", "null")
        if annotated(doc,index):
            raise ValueError("PDF 批注未能隔离。")
    return doc[index]
