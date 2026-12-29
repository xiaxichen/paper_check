"""Match whole images of different identified subjects or samples in one report.

Use only the local rendered image or an unmodified embedded Word image. A common
layout, similar shape, chart style or quantitative trend is insufficient.
"""
from __future__ import annotations

from hashlib import sha256
import re

from .figure_reuse import _CAPTION, _Figure, _pdf_measurements
from .findings import CheckResult, make_finding
from .units import KIND_HEADER, KIND_FOOTER, KIND_TABLE_ROW

_TAG = re.compile(
    r"(?P<role>受试者|试验参与者|患者|样本|标本|subject|participant|patient|specimen|sample)"
    r"\s*(?:编号|代码|号|No\.?|ID)?\s*[：:#]?\s*"
    r"(?P<id>(?=[a-z\d_-]{0,20}\d)[a-z\d][a-z\d_-]{0,20})(?![a-z\d_-])",re.I)
_IMAGE = re.compile(
    r"实测|观测|原始|色谱图|波形图|显微图|组织切片|凝胶图|电泳图|实拍|measured|observed|chromatogram|micrograph|photograph",
    re.I)
_EXCLUDE = re.compile(
    r"示例|共用|共享|对照品|图例|图标|示意|空白|重复展示|重复使用|复用|来源于|引自|转载|摘自|取自|同一|"
    r"来自同|共用对照|重绘|示范|教学|模板|占位|模拟|预测|仿真|参考图|局部放大|镜像演示|"
    r"shared|control|adapted|reproduc|example|same\s|predict|simulat|template|mock",
    re.I)
_ROLE = re.compile(r"样本|标本|specimen|sample",re.I)
_ID_DELIM = re.compile(r"^\s*(?:[、,，/与及和或]\s*[a-z]{0,4}\d|至\s*[a-z]{0,4}\d|例|人|名|组|[至～年月日天时分秒周次个岁%％]|毫克|周期|mg\b|kg\b|mL\b|h\b|hours?\b|weeks?\b|days?\b)",re.I)
_LIMIT = 80

def _explained(text):
    for hit in _EXCLUDE.finditer(text):
        prefix=text[max(0,hit.start()-12):hit.start()]
        if not re.search(r"未(?:曾|经|有)?|没有|并非|不(?:曾|存在)?|\b(?:no|not|without)\b",prefix,re.I):
            return True
    return False

def _candidates(doc, index):
    seen=set()
    announced=set()
    candidates=[]
    for u in doc.units:
        if u.unread or u.kind in (KIND_HEADER,KIND_FOOTER,KIND_TABLE_ROW):
            continue
        for clause in re.split(r"[。！？\n]",u.text):
            if not _explained(clause):
                continue
            nums=re.findall(r"(?:图|Fig(?:ure)?\.?)\s*(\d+(?:[.\-–]\d+)*)",clause,re.I)
            if nums:
                announced.update(nums)
    for i,u in enumerate(doc.units):
        match=_CAPTION.match(u.text)
        if (not match or u.unread or match[1] in announced or len(u.text)>260 or
                _explained(u.text) or not _IMAGE.search(u.text) or
                re.search(r"文献|案例|示例|术语|references",u.section or "",re.I)):
            continue
        tags=list(_TAG.finditer(u.text))
        if len(tags)!=1 or _ID_DELIM.search(u.text[tags[0].end():]):
            continue
        if any(_explained(v.text) and re.search(r"^(?:注|图注|说明|图中)|两图|上述|共用|共享|同一",v.text)
               for v in doc.units[max(0,i-2):i+3] if not _CAPTION.match(v.text)):
            continue
        anchor=index.get_unit(u.unit_id)
        if not anchor:
            continue
        role="样本" if _ROLE.search(tags[0]["role"]) else "受试者"
        identifier=tags[0]["id"].rstrip("-_").upper()
        if not 1<=sum(letter.isdigit() for letter in identifier)<=9 or re.search(r"^\d+(?:HR|H|MIN|WK|MG|KG|ML|HR[S]?)$",identifier):
            continue
        key=match[1],role,identifier
        if key not in seen:
            seen.add(key)
            candidates.append((role,_Figure(u,match[1],identifier,anchor.paragraphNo or 0)))
    return candidates

def _pixel_keys(pix):
    import pymupdf
    import numpy as np
    w,h=pix.width,pix.height
    if not pix.colorspace or min(w,h)<75 or w*h>2_500_000 or max(w,h)>6*min(w,h):
        return None
    if pix.colorspace.n!=3:
        pix=pymupdf.Pixmap(pymupdf.csRGB,pix)
    raw=np.frombuffer(pix.samples, dtype=np.uint8).reshape(h,w,pix.n)
    if pix.alpha and not np.all(raw[:,:,3]==255):
        return None
    rgb=raw[:,:,:3]
    # Avoid blank frames and axes. Require visible structure in several interior regions.
    inside=rgb[h//8:h-h//8,w//8:w-w//8]
    ink=inside.min(axis=2)<195
    if not .003<ink.mean()<.97:
        return None
    blocks=[b for band in np.array_split(ink,4,axis=0) for b in np.array_split(band,4,axis=1)]
    if sum(.005<block.mean()<.995 for block in blocks)<4:
        return None
    return tuple((w,h,sha256(np.ascontiguousarray(view).tobytes()).digest()) for view in
                 (rgb,rgb[:,::-1],rgb[::-1,:],rgb[::-1,::-1]))

def _word_images(path, figures):
    import docx
    import pymupdf
    from docx.image.image import Image
    from docx.image.exceptions import UnrecognizedImageError
    file=docx.Document(str(path))
    paragraphs=file.paragraphs
    used=set()
    for fig in figures:
        for pos in (fig.paragraph,fig.paragraph-1,fig.paragraph+1):
            if not (1 <= pos <= len(paragraphs)) or pos in used:
                continue
            p=paragraphs[pos-1]._p
            refs=p.xpath(".//a:blip/@r:embed")
            if not refs:
                continue
            used.add(pos)
            if (len(refs)!=1 or p.xpath(".//a:srcRect/@*") or p.xpath(".//a:blip/*") or
                    p.xpath(".//a:xfrm/@rot|.//a:xfrm/@flipH|.//a:xfrm/@flipV") or
                    refs[0] not in file.part.related_parts):
                break
            try:
                blob=file.part.related_parts[refs[0]].blob
                if len(blob)>18*1024*1024:
                    break
                img=Image.from_blob(blob)
                if img.px_width*img.px_height<=2_500_000:
                    yield fig,_pixel_keys(pymupdf.Pixmap(blob))
            except (UnrecognizedImageError,ValueError,KeyError,RuntimeError):
                pass
            break

def _subject_key(f):
    return re.sub(r"\d+",lambda m:str(int(m[0])),re.sub(r"[_-]","",f.cohort))

def check_image_audit(doc,index,snapshot):
    result=CheckResult("AI19")
    tagged=_candidates(doc,index)
    by_role={}
    for role,fig in tagged:
        by_role.setdefault(role,set()).add(_subject_key(fig))
    eligible={role for role,ids in by_role.items() if len(ids)>=2}
    roles={f.unit.unit_id:k for k,f in tagged if k in eligible}
    all_figs=[f for k,f in tagged if k in eligible]
    if not all_figs:
        result.notes.append("未识别到可比较的不同个体或样本图题。")
        return result
    figs=all_figs[:_LIMIT]
    seen={}
    matches={}
    inspected=0
    transforms=("逐像素一致","经左右镜像后逐像素一致","经上下镜像后逐像素一致","旋转 180° 后逐像素一致")
    pairs=(_pdf_measurements(snapshot,figs,index,measure=_pixel_keys)
           if index.format=="pdf" else _word_images(snapshot,figs))
    for f,keys in pairs:
        if not keys:
            continue
        inspected+=1
        role=roles[f.unit.unit_id]
        for transform,key in zip(transforms,keys):
            previous=seen.get((role,key))
            if previous and previous.label!=f.label and _subject_key(previous)!=_subject_key(f):
                matches.setdefault((role,key),[]).append((f,transform))
                break
        else:
            seen.setdefault((role,keys[0]),f)
    for (role,key),group in matches.items():
        first=seen[role,key]
        pairs_text="，".join(f"图 {item.label}（{role} {item.cohort}）{how}" for item,how in group)
        result.findings.append(make_finding(
            direction="AI19",rule_id="AI19-IMAGE-REPEAT",local_id=f"AI19-{len(result.findings)+1}",
            severity="Warning",min_tier="standard",category="图像重复",
            source=first.unit.to_source(),related=[f.unit.to_source() for f,_ in group],
            reason=(f"与图 {first.label}（{role} {first.cohort}）的"
                    f"{('图像区域' if index.format=='pdf' else '内嵌图片')}（{key[0]} × {key[1]} 像素）相比，"
                    +pairs_text+"。请核对编号、图片来源及是否允许共用。")))
    result.notes.append(f"识别出 {len(all_figs)} 幅候选，取得可比较图像 {inspected} 幅。")
    if inspected < len(all_figs):
        result.restricted_gaps.append({"reason":f"个体图像比对仅取得 {inspected}/{len(all_figs)} 幅可用图像。裁切、复杂版式或图像过大时请核对原图。"})
    return result
