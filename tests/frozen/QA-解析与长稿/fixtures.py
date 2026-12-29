"""Independent, deterministic synthetic QA03 / QA04 fixtures. No product imports."""
from pathlib import Path
from io import BytesIO
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

import pymupdf as mu
import docx
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.opc.constants import RELATIONSHIP_TYPE
from docx.opc.packuri import PackURI
from docx.opc.part import Part

HERE = Path(__file__).resolve().parent
ROOT = next(p for p in HERE.parents if (p / 'papercheck/server').is_dir())
OUTPUT = ROOT / '验收记录' / '独立复验' / HERE.name
A = ROOT/'tests/fixtures/lighting/园区照明跟踪报告-A.pdf'
TC08_ORIGINAL = '本次清点乙组设备数量为 18 台。'
TC08_BODY = ['第二章 设备清点', '本次按组清点在用设备。', TC08_ORIGINAL]
TC08_CAPTION = '表 4 各组设备数量'
TC08_TABLE = [['组别', '数量（台）', '备注'], ['甲', '18', '已核对'],
              ['乙', '16', '已核对'], ['丙', '17', '已核对']]


def txt(p, x, y, value, size=13):
    p.insert_text((x, y), value, fontsize=size, fontname='china-s')


def grid(p, rows, top=190):
    for i in range(len(rows)+1):
        p.draw_line((70,top+36*i),(520,top+36*i),width=.6)
    for j in range(4):
        p.draw_line((70+150*j,top),(70+150*j,top+36*len(rows)),width=.6)
    for i,row in enumerate(rows):
        for j,cell in enumerate(row):
            txt(p,86+150*j,top+23+36*i,cell)


def pair_pdf(path, corrected=False):
    with mu.open() as d:
        for n in range(1,11):
            p=d.new_page()
            txt(p,70,34,'设备巡查报告',10)
            txt(p,263,814,f'第 {n} 页',10)
            if n==2:
                for i,v in enumerate(TC08_BODY):
                    txt(p,70,105+i*32,v)
            elif n==10:
                txt(p,70,105,'附录 设备明细')
                txt(p,70,165,TC08_CAPTION)
                rows=[r.copy() for r in TC08_TABLE]
                if corrected:
                    rows[2][1]='18'
                grid(p,rows)
            elif n in (4,6,8):
                i=n//2-1
                label=['库房','办公室','机房'][i-1]
                txt(p,70,105,label+'巡查')
                txt(p,70,165,f'表 {i} {label}值班情况')
                grid(p,[['班次','区域','状态'],['早班',label,'已完成'],['晚班',label,'已归档']])
            else:
                extra={1:'第一章 巡查目的',3:'巡查项目清单',5:'门禁检查记录',7:'照明检查记录',9:'钥匙交接记录'}
                txt(p,70,105,extra[n])
                txt(p,70,137,'本页记录本次巡查的'+extra[n][-4:]+'。')
        d.save(path,no_new_id=True,deflate=True)
    return path

TC09_LEFT = ['第一章 核查范围','样本按楼栋分别登记。','早班记录设备状态。','归档时间为每周五。','交接人逐份核查。']
TC09_RIGHT = ['第二章 记录方法','本节说明巡查方式。','采集频律为每小时一次。','记录完成后统一归档。','本节资料单独保存。']
TC07_BODY = '本轮采集频律为每小时一次。'
TC07_NOTE = '仅汇总夜班巡查记录。。'
TC07_LINK = '本期巡查记录的汇总口径见脚注。'
TC07_HEADER = ['记录编号','设备区域','值班批次']
TC07_ROWS = [[f'R{n:03d}',f'{(n-1)//6+1}号仓库',f'{(n-1)%6+1}班'] for n in range(1,55)]


def raster(page, dst, dpi=216):
    """Place a full-page bitmap without any invisible text layer."""
    target=dst.new_page(width=page.rect.width,height=page.rect.height)
    target.insert_image(target.rect, stream=page.get_pixmap(dpi=dpi,alpha=False).tobytes('png'))
    # PyMuPDF assigns a random resource identifier during insert_image. Only the
    # synthetic scan is touched. Normalize the name, preserving the original pixels.
    images=target.get_images()
    if len(images)!=1:
        raise ValueError('合成扫描页应仅包含一张位图')
    old='/'+images[0][7]
    new='/ScanPage'+str(target.number+1)
    resources=int(dst.xref_get_key(target.xref,'Resources')[1].split()[0])
    dst.update_object(resources,dst.xref_object(resources).replace(old,new))
    for stream in target.get_contents():
        dst.update_stream(stream,dst.xref_stream(stream).replace(old.encode(),new.encode()))


TC06_SENTENCE='另行抽检24份巡检单，其中18份合格，合格率为80%（18/24）。'


def lighting_scans(path, pages, overlay=False):
    with mu.open(A) as src, mu.open() as dest:
        for i,page in enumerate(src):
            if i+1 in pages:
                raster(page,dest)
                if overlay and i==1:
                    dest[-1].insert_text((46,704),TC06_SENTENCE,fontsize=10,
                                         fontname='china-s',render_mode=3)
            else:
                dest.insert_pdf(src,from_page=i,to_page=i)
        dest.save(path,no_new_id=True,deflate=True)
    return path


def columns(path):
    with mu.open() as src, mu.open() as dest:
        p=src.new_page()
        for x,col in ((44,TC09_LEFT),(313,TC09_RIGHT)):
            for i,text in enumerate(col):
                txt(p,x,125+52*i,text,17 if i==0 else 15)
        raster(p,dest)
        dest.save(path,no_new_id=True,deflate=True)
    return path


def write_doc(doc,path):
    buf=BytesIO()
    doc.save(buf)
    with ZipFile(buf) as src, ZipFile(path, 'w') as out:
        for name in sorted(src.namelist()):
            out.writestr(ZipInfo(name, date_time=(2026,12,26,0,0,0)),src.read(name),compress_type=ZIP_DEFLATED)
    return path


def layout(path):
    d=docx.Document()
    d.add_heading('第一章 记录说明',level=1)
    d.add_paragraph(TC07_BODY)
    d.add_paragraph('本期设备巡查批次见表 1。')
    d.add_page_break()
    d.add_heading('第二章 巡查批次',level=1)
    d.add_paragraph('表 1 夜班巡查记录')
    table=d.add_table(0,3)
    table.style='Table Grid'
    for i,values in enumerate([TC07_HEADER,*TC07_ROWS]):
        row=table.add_row()
        for c,value in zip(row.cells,values):
            c.text=value
        if not i:
            row._tr.get_or_add_trPr().append(OxmlElement('w:tblHeader'))
    ref=OxmlElement('w:footnoteReference')
    ref.set(qn('w:id'),'1')
    d.add_paragraph(TC07_LINK).add_run()._r.append(ref)
    xml=('<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
         '<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
         '<w:footnote w:type="continuationSeparator" w:id="0"><w:p><w:r><w:continuationSeparator/>'
         '</w:r></w:p></w:footnote><w:footnote w:id="1"><w:p><w:r><w:footnoteRef/></w:r>'
         f'<w:r><w:t>{TC07_NOTE}</w:t></w:r></w:p></w:footnote></w:footnotes>')
    p=Part(PackURI('/word/footnotes.xml'),
           'application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml',
           xml.encode(), d.part.package)
    d.part.relate_to(p,RELATIONSHIP_TYPE.FOOTNOTES)
    return write_doc(d,path)

OPENING='本次巡查的有效样本共 127 台灯具。'
ENDING='本次巡查的有效样本共 119 台灯具。'
TYPO='中期巡查的采集频律为每小时一次。'
PROMISE=['设备检查分三方面说明。','一是检查应急电源。','二是核实通道照明。']
CLUES={
    '本组现场照度以分贝为计量单位。':'分贝与照度的量纲不同，请核对记录口径。',
    '记录仪转速读数以千瓦为计量单位。':'千瓦是功率单位，此处记录的指标为转速。',
    '门厅的实测距离由温度计测得。':'距离与温度属于不同测量量，设备名称存疑。',
    '本组巡查时长统一用伏特表示。':'伏特对应电压，巡查时长的单位存疑。',
}


def long_doc(path,scenario,short_abstract=False):
    """Seven sections. Each ordinary paragraph carries its own record identifier."""
    import random
    rng=random.Random(41722)
    chapters=['摘要','门厅照明','外廊照明','中期复查','库房照明','应急电源','末期复核']
    places=['东门','西门','南门','北门','装卸平台','大厅','配电间','值班室','休息室','防火门']
    jobs=['核对巡查簿','检查设备清单','确认照明状态','验看警示灯','检查备用灯具','比对历史照片','清点开关','复核电表']
    team=['值班组','安全员','电工','检查员','技术组','工程师','巡查员','负责人']
    comments=['暂未发现异常','原始数据齐全','相关批次均已核验','符合交接要求','核查结果已留存','纸本资料已经入库','记录与原始读数相符']
    docs=docx.Document()
    for n,title in enumerate(chapters):
        docs.add_heading(title,level=1)
        if n==0:
            docs.add_paragraph(OPENING)
        indexes=range(n*48,(n+1)*48)
        if short_abstract and n in (0,1):
            indexes=range(0 if n==0 else 96)
        for i in indexes:
            if scenario=='retry' and i in (8,119,217,318):
                docs.add_paragraph(list(CLUES)[(8,119,217,318).index(i)])
            if scenario!='retry' and i==157:
                docs.add_paragraph(TYPO if scenario=='conflict' else TYPO.replace('频律','频率'))
            a,b,c=rng.sample(places,3)
            d,e=rng.sample(jobs,2)
            g,h=rng.sample(team,2)
            u,v=rng.sample(comments,2)
            docs.add_paragraph(f'巡查记录编号 {70101+i}。{g}先到{a}{d}，其后与{h}一同到{b}{e}。'
                               f'{u}。交接时由{h}把记录送到{c}，完成复核后确认{v}。')
        if n==3 and scenario=='retry':
            for sentence in PROMISE:
                docs.add_paragraph(sentence)
        if n==6:
            docs.add_paragraph(ENDING if scenario=='conflict' else ENDING.replace('119','127'))
    return write_doc(docs,path)


def generate(folder):
    """All writing goes to a fresh QA scratch directory. Evidence copies use a hash on collision."""
    folder.mkdir(parents=True,exist_ok=True)
    vectors=ROOT/'tests/fixtures/lighting'
    data={
        'native':A,
        'vector':vectors/'26-vector-dip.pdf',
        'vector-control':vectors/'26-vector-ok.pdf',
        'full':lighting_scans(folder/'TC06-全扫描.pdf',[1,2,3]),
        'mix':lighting_scans(folder/'TC06-混排.pdf',[2]),
        'overlay':lighting_scans(folder/'TC06-混层.pdf',[2],True),
        'word':layout(folder/'TC07-固定预览.docx'),
        'pair':pair_pdf(folder/'TC08-冲突.pdf'),
        'pair-control':pair_pdf(folder/'TC08-一致.pdf',True),
        'columns':columns(folder/'TC09-双栏扫描.pdf'),
        'long':long_doc(folder/'TC29-跨章.docx','conflict'),
        'long-control':long_doc(folder/'TC29-一致.docx','clean'),
        'short-abstract':long_doc(folder/'TC29-短摘要跨章.docx','conflict',True),
        'timeout':long_doc(folder/'TC30-补查.docx','retry'),
    }
    return data
