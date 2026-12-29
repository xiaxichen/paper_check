"""Source, pixel, document and export checks without application formatters."""
from hashlib import sha256
import os
from pathlib import Path
import re
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import numpy as np
import pymupdf as mu

import fixtures as f

W='{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
X='{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def clean(s):
    return re.sub(r'\s+','',str(s or ''))


def relative(path):
    return os.path.relpath(path.resolve(), f.OUTPUT)


def pick(d,*keys):
    return {k:d[k] for k in keys if k in d}


def pixels(p):
    return sha256(p.samples).hexdigest()


def curve(pix):
    """Read six marker heights directly from lighting A's teal stroke in the embedded PNG."""
    data=np.frombuffer(pix.samples,dtype=np.uint8).reshape(pix.height,pix.width,pix.n)
    ys,xs=np.where((data[:,:,0]==0)&(data[:,:,1]==111)&(data[:,:,2]==115))
    if len(ys)<100 or pix.width!=1800 or pix.height!=790:
        return []
    centers=[]
    for x in np.linspace(xs.min()+10,xs.max()-10,6):
        y=ys[np.abs(xs-x)<8]
        if len(y)<10:
            return []
        centers.append([round(float(x),2),round(float(np.median(y)),2)])
    return centers


def pdf_source(path):
    result=[]
    with mu.open(path) as pdf:
        for page in pdf:
            images=[]
            for item in page.get_images():
                pix=mu.Pixmap(pdf,item[0])
                images.append({'width':pix.width,'height':pix.height,'pixels':pixels(pix),
                               'rectangles':[list(v) for v in page.get_image_rects(item[0])],
                               'curveMarkers':curve(pix) if path==f.A else []})
            result.append({'pageNo':page.number+1,'size':[page.rect.width,page.rect.height],
                           'literalText':page.get_text().strip(),'images':images,
                           'drawings':len(page.get_drawings()),
                           'rendered150':pixels(page.get_pixmap(dpi=150)),
                           **({'rendered216':pixels(page.get_pixmap(dpi=216))} if path==f.A else {})})
    return {'format':'pdf','count':len(result),'pages':result}


def word_text(el):
    return '\n'.join(''.join(t.text or '' for t in p.iter(W+'t')) for p in el.iter(W+'p'))


def word_tables(xml):
    return [[[word_text(c) for c in r.findall(W+'tc')] for r in tab.findall(W+'tr')]
            for tab in xml.iter(W+'tbl')]


def word_source(path):
    with ZipFile(path) as doc:
        xml=ET.fromstring(doc.read('word/document.xml'))
        paras=xml.find(W+'body').findall(W+'p')
        lines=[word_text(p) for p in paras]
        chapters=[]
        for n,p in enumerate(paras,1):
            style=p.find(W+'pPr/'+W+'pStyle')
            if style is not None and (style.get(W+'val') or '').startswith('Heading'):
                chapters.append({'sectionNo':len(chapters)+1,'paragraphNo':n,'text':lines[n-1]})
        result={'format':'docx','count':len(lines),'paragraphs':lines,'chapters':chapters,
                'chars':sum(map(len,lines)),'tables':word_tables(xml),
                'pageBreaks':[n for n,p in enumerate(paras,1)
                              if any(b.get(W+'type')=='page' for b in p.iter(W+'br'))],
                'repeatHeaders':len(list(xml.iter(W+'tblHeader'))),
                'notes':[{'paragraph':n,'note':a.get(W+'id')} for n,p in enumerate(paras,1)
                         for a in p.iter(W+'footnoteReference')]}
        if 'word/footnotes.xml' in doc.namelist():
            result['noteText']=word_text(ET.fromstring(doc.read('word/footnotes.xml'))).strip()
        return result


def sources(paths, folder):
    originals={}
    folder.mkdir(exist_ok=True,parents=True)
    for name,path in paths.items():
        expected=digest(path)
        if path.is_relative_to(f.ROOT/'tests/fixtures'):
            copy=path
        else:
            copy=folder/path.name
            if copy.exists() and digest(copy)!=expected:
                copy=folder/(path.stem+'-'+expected[:12]+path.suffix)
            if not copy.exists():
                with copy.open('xb') as dst:
                    dst.write(path.read_bytes())
        if digest(copy)!=expected:
            raise ValueError('证据样本的摘要不匹配')
        raw=pdf_source(path) if path.suffix=='.pdf' else word_source(path)
        originals[name]={'path':relative(copy),'sha256':expected,**raw}
    return originals


def read_report(path):
    with ZipFile(path) as z:
        if z.testzip() is not None:
            raise ValueError('导出文件 ZIP 校验失败')
        if path.suffix=='.docx':
            tables=word_tables(ET.fromstring(z.read('word/document.xml')))
            return {'header':dict(tables[0]),'columns':tables[1][0],'rows':tables[1][1:]}
        strings=[]
        if 'xl/sharedStrings.xml' in z.namelist():
            strings=[''.join(si.itertext()) for si in ET.fromstring(z.read('xl/sharedStrings.xml'))]
        sheet=ET.fromstring(z.read('xl/worksheets/sheet1.xml'))
        rows=[]
        for row in sheet.iter(X+'row'):
            cells=['']*7
            for c in row.findall(X+'c'):
                offset=ord(c.get('r')[0])-ord('A')
                if not 0<=offset<=6 or c.find(X+'f') is not None:
                    raise ValueError('清单存在额外列或公式')
                v=c.findtext(X+'v','')
                if c.get('t')=='s':
                    v=strings[int(v)]
                elif c.get('t')=='inlineStr':
                    v=''.join(t.text or '' for t in c.iter(X+'t'))
                cells[offset]=v
            if any(cells):
                rows.append(cells)
        pos=next(i for i,r in enumerate(rows) if r[0]=='序号')
        return {'header':{r[0]:r[1] for r in rows[:pos]},'columns':rows[pos],'rows':rows[pos+1:]}


def exports(paths):
    xlsx,docx=[read_report(p) for p in paths]
    return {**xlsx,'match':xlsx==docx,**({'word':docx} if xlsx!=docx else {}),
            'files':[{'path':relative(p),'sha256':digest(p)} for p in paths]}
