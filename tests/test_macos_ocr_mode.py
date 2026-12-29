"""An alternate Vision result is marked for a human rather than silently trusted."""
from pathlib import Path
from types import SimpleNamespace
import json
import sys

import pymupdf
import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"papercheck"))
from server import ocr


@pytest.mark.parametrize("alternate",[False,True])
def test_alternate_recognition_keeps_visible_warning(monkeypatch,alternate):
    data={"revision":3,"lines":[{"text":"CL-101 random sequence","confidence":0.93,"bbox":[0,0,1,1]}]}
    if alternate:
        data["fastFallback"]=True
    monkeypatch.setattr(ocr,"WINDOWS",False)
    monkeypatch.setattr(ocr,"_helper",lambda:Path("/synthetic/PapercheckOCR"))
    monkeypatch.setattr(ocr,"low_definition",lambda pix:False)
    output=SimpleNamespace(returncode=0,stdout=json.dumps(data).encode("utf8"))
    monkeypatch.setattr(ocr.subprocess,"run",lambda *a,**k:output)
    pix=SimpleNamespace(tobytes=lambda _:b"synthetic image")
    read=ocr.read_image(pix,pymupdf.Rect(0,0,900,260))
    assert (read.uncertain if alternate else read.lines)[0].text=="CL-101 random sequence"
    assert not alternate or (not read.lines and read.status=="restricted")
    assert bool(read.uncertain)==alternate
    assert ("快速识别" in read.detail)==alternate
    assert bool((read.uncertain if alternate else read.lines)[0].check.get("fastFallback"))==alternate
