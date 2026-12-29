"""Synthetic V1 acceptance inputs. Only the two published lighting PDFs come from the repository."""

from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

import docx
import pymupdf as mu
from docx.opc.constants import RELATIONSHIP_TYPE
from docx.opc.packuri import PackURI
from docx.opc.part import Part
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from xml.sax.saxutils import escape


@dataclass
class Picture:
    data: bytes
    label: str
    w: int = 450
    h: int = 255


@dataclass
class Footnote:
    label: str
    text: str


def native_footnote(doc, note):
    reference = OxmlElement('w:footnoteReference')
    reference.set(qn('w:id'), '1')
    doc.add_paragraph(note.label).add_run()._r.append(reference)
    xml = (
        '<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
        '<w:footnote w:type="continuationSeparator" w:id="0"><w:p><w:r><w:continuationSeparator/>'
        '</w:r></w:p></w:footnote><w:footnote w:id="1"><w:p><w:r><w:footnoteRef/></w:r>'
        f'<w:r><w:t>{escape(note.text)}</w:t></w:r></w:p></w:footnote></w:footnotes>'
    )
    note_part = Part(PackURI('/word/footnotes.xml'),
                     'application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml',
                     xml.encode(), doc.part.package)
    doc.part.relate_to(note_part, RELATIONSHIP_TYPE.FOOTNOTES)


def word(path, blocks):
    """Build a true Word document with ordinary paragraphs, tables, and inline PNGs."""
    document = docx.Document()
    for block in blocks:
        if isinstance(block, list):
            table = document.add_table(rows=len(block), cols=len(block[0]))
            table.style = 'Table Grid'
            for i, row in enumerate(block):
                for j, cell in enumerate(row):
                    table.cell(i, j).text = cell
        elif isinstance(block, Picture):
            document.add_picture(BytesIO(block.data), width=docx.shared.Inches(5.45))
        elif isinstance(block, Footnote):
            native_footnote(document, block)
        elif block.startswith('#'):
            document.add_heading(block[1:], level=1)
        elif block == '\f':
            document.add_page_break()
        else:
            document.add_paragraph(block)
    # Stabilize container timestamps so reruns can identify the exact same fixtures.
    buf = BytesIO()
    document.save(buf)
    with ZipFile(buf) as source, ZipFile(path, 'w') as out:
        for name in source.namelist():
            info = ZipInfo(name, date_time=(2026, 12, 26, 0, 0, 0))
            out.writestr(info, source.read(name), compress_type=ZIP_DEFLATED)
    return path


def pdf(path, pages):
    """Keep physical page breaks and draw actual bordered PDF tables."""
    with mu.open() as document:
        for content in pages:
            page = document.new_page(width=595, height=842)
            if content is None:
                page.draw_rect((45, 50, 550, 730), fill=(.75, .75, .75), color=None)
                continue
            y = 84
            for item in content:
                if isinstance(item, list):
                    width = min(155, 477 / len(item[0]))
                    for row in item:
                        x = 56
                        for cell in row:
                            page.draw_rect((x, y, x+width, y+28), width=.45)
                            page.insert_text((x+5, y+17), cell, fontname='china-s', fontsize=10)
                            x += width
                        y += 28
                    y += 28
                elif isinstance(item, Picture):
                    page.insert_image((58, y, 58+item.w, y+item.h), stream=item.data)
                    y += item.h+23
                elif callable(item):
                    y = item(page, y)
                else:
                    page.insert_text((56, y), item.lstrip('#'), fontname='china-s', fontsize=11)
                    y += 29
                if y > 790:
                    raise ValueError(f'page overflow in {path.name}')
            # PyMuPDF assigns random XObject names even with no_new_id=True.
            # Rename each newly authored image resource and its use consistently.
            for number, image in enumerate(page.get_images()):
                old = '/' + image[7]
                new = f'/QaImage{number+1}'
                resources = int(document.xref_get_key(page.xref, 'Resources')[1].split()[0])
                document.update_object(resources, document.xref_object(resources).replace(old, new))
                for obj in page.get_contents():
                    data = document.xref_stream(obj)
                    if old.encode() in data:
                        document.update_stream(obj, data.replace(old.encode(), new.encode()))
        document.save(path, no_new_id=True, deflate=True)
    return path


def diagnostic(axis):
    """Text of the horizontal axis is inside the image pixels only."""
    with mu.open() as image:
        page = image.new_page(width=450, height=255)
        page.draw_polyline([(62, 16), (62, 197), (425, 197)], width=1.5)
        page.insert_text((8, 99), 'OBS', fontsize=17, fontname='hebo')
        page.insert_text((214, 240), axis, fontsize=20, fontname='hebo')
        for i in range(5):
            page.insert_text((59+88*i, 214), str(10*i), fontsize=10)
            page.insert_text((41, 200-43*i), str(10*i), fontsize=10)
        page.draw_line((62, 197), (414, 25), color=(.5, .5, .5))
        for x, y in [(84, 172), (112, 167), (141, 171), (155, 154), (196, 138),
                     (228, 132), (240, 103), (273, 79), (294, 108), (342, 66),
                     (367, 38), (403, 43)]:
            page.draw_circle((x, y), 3.6, color=(0, .28, .49), fill=(.08, .4, .59))
        return Picture(page.get_pixmap(matrix=mu.Matrix(2, 2)).tobytes('png'), axis)


def diagnostic_blocks(kind, variant):
    axis = 'PRED' if variant in ('ok', 'count-only') else 'IPRED'
    n = 108 if variant in ('ok', 'axis-only') else 118
    blocks = [
        '#摘要', f'本次群体药代动力学（PPK）分析最终分析集 {n} 人，另有 2160 条观测。',
        '#方法', '采用非线性混合效应模型。PRED 表示群体预测值，IPRED 表示个体预测值。',
        '#结果', '单面板诊断结果见图 1，分析集人数见附录表 1。',
    ]
    if kind == 'image':
        blocks.append(diagnostic(axis))
    blocks.append('图 1 群体预测值 PRED 与观测值')
    if kind == 'text':
        blocks.append(f'唯一面板的横轴为 {axis}，纵轴为观测值。')
    blocks += ['#附录 A', '表 1 最终分析集', [['分析集', '受试者人数', '观测数'], ['最终分析集', '108', '2160']]]
    return blocks


def vector_chart(page, y):
    """A true vector plot. Increases March to April, decreases across the period."""
    color = (.02, .42, .49)
    page.draw_polyline([(103, y+20), (103, y+183), (508, y+183)], width=1)
    page.insert_text((56, y+10), '月用电量 (kWh)', fontname='china-s', fontsize=10)
    for i in range(4):
        page.draw_line((103, y+183-i*50), (508, y+183-i*50), color=(.72, .73, .74), width=.5)
        page.insert_text((63, y+185-i*50), str(8000+i*1000), fontsize=10)
    points = []
    for i, value in enumerate([10800, 10000, 9600, 10200, 9500, 9000]):
        x = 121+73*i
        page.insert_text((x-7, y+201), f'{i+1}月', fontname='china-s', fontsize=10)
        points.append((x, y+183-(value-8000)/20))
    page.draw_polyline(points, color=color, width=2.4)
    for point in points:
        page.draw_circle(point, 4, color=color, width=2, fill=(1, 1, 1))
    return y+238


def blurred_plot():
    # Entire figure is only 21 by 12 pixels. Its contents cannot be resolved.
    with mu.open() as image:
        page = image.new_page(width=210, height=120)
        page.draw_rect(page.rect, fill=(.87, .87, .87), color=None)
        page.draw_polyline([(15, 15), (15, 102), (195, 102)], color=(.79,)*3, width=6)
        page.draw_polyline([(31, 35), (55, 68), (91, 57), (119, 35), (176, 81)],
                           color=(.78,)*3, width=11)
        return Picture(page.get_pixmap(matrix=mu.Matrix(.1, .1)).tobytes('png'), 'blur')


def measured_plot(second, variant):
    """Different PNGs with five measured points and independently controlled error bars."""
    with mu.open() as image:
        page = image.new_page(width=450, height=255)
        page.draw_polyline([(51, 21), (51, 218), (429, 218)], width=1.1)
        page.insert_text((14, 13), 'ng/mL', fontsize=10)
        page.insert_text((384, 246), 'Time (h)', fontsize=10)
        color = (.12, .25, .64) if second else (.64, .13, .2)
        page.insert_text((319, 25), 'Cohort B' if second else 'Cohort A', fontsize=12, color=color)
        for i, (x, y, bar) in enumerate([(79, 151, 18), (132, 92, 25), (213, 64, 21),
                                         (283, 112, 23), (396, 172, 16)]):
            if i == 2 and second:
                y += 39 if variant == 'different-point' else 0
                bar += 12 if variant == 'different-bar' else 0
            page.insert_text((x-2, 233), str(i+1), fontsize=9)
            if variant != 'no-bars':
                page.draw_line((x, y-bar), (x, y+bar), color=color, width=1.5)
                for end in (y-bar, y+bar):
                    page.draw_line((x-6, end), (x+6, end), color=color, width=1.5)
            page.draw_circle((x, y), 4.1, color=color, fill=color)
        return Picture(page.get_pixmap(matrix=mu.Matrix(2, 2)).tobytes('png'), variant)


def figure_blocks(variant):
    p1, p2 = measured_plot(False, variant), measured_plot(True, variant)
    if p1.data == p2.data:
        raise ValueError('the two images must be byte-distinct')
    first = ['两组独立队列的结果详见图 1 和图 2。', p1, '图 1 独立队列甲实测血药浓度']
    second = [p2, '图 2 独立队列乙实测血药浓度']
    if variant == 'shared':
        second.append('注：图 1 和图 2 共用同一对照组的实测数据。')
    elif variant == 'redraw':
        second.append('注：图 2 重绘了图 1 的同一组对照数据。')
    return [first, second]


def reuse_blocks(variant):
    table = [['实测时间（h）', '独立队列甲（ng/mL）', '独立队列乙（ng/mL）'],
             ['1.17', '3.41', '3.41'], ['2.39', '7.25', '7.25'],
             ['3.52', '4.67', '4.67'], ['4.81', '1.49', '1.49']]
    notes = {'shared': '注：两组共用对照组的实测记录。',
             'blq': '注：BLQ 记录均使用统一填充值 0.05 ng/mL。',
             'different': '注：各组均单独测定。',
             'fixed': '注：表内时点为固定采样时刻。'}
    if variant == 'different':
        table[3][2] = '5.83'
    if variant == 'blq':
        for row in table[1:]:
            row[1:] = ['0.05', '0.05']
    intro = ['#临床记录', '两组独立队列的实测数据见表 1。', '表 1 各队列实测血药浓度', table]
    return intro + ([notes[variant]] if variant in notes else [])


def appendix_blocks(case):
    group = '乙组' if case == 'other-group' else '甲组'
    year = '上年' if case == 'other-year' else '本年'
    number = '0' if case == 'clean' else '1'
    return ['#正文', '本年甲组 20 台设备全部合格。详见附录表 1。', '#附录 A', '表 1 设备合格情况',
            [['组别', '台数', '未合格台数'], [group, '20', number]],
            f'注：本表统计范围为{year}{group}全部 20 台设备。']


def blq_pages(case):
    heading = ['群体药代动力学完整分析报告', '方法', '采用 NONMEM 开展群体药代动力学分析。',
               '结果', '浓度记录见表 1，补充记录见附录 A。', '表 1 浓度记录',
               [['记录类型', '记录数'], ['总数', '2160 条'], ['BLQ', '86 条']],
               '注：BLQ 指低于定量下限的记录。']
    appendix = ['附录 A', '建模集按采样编号归档。']
    if case == 'explained':
        appendix.append('上述 86 条 BLOQ 记录均以 LLOQ/2 替代。')
    return [heading, None if case == 'unreadable' else appendix]


def version_blocks(when):
    date = {'before': '研究开始于 2027 年 6 月 7 日。', 'on': '研究开始于 2027 年 6 月 8 日。',
            'unknown': '报告日期为 2028 年 6 月 7 日。', 'after': '研究开始于 2027 年 6 月 9 日。'}[when]
    return ['#PBPK 完整分析报告', date, '本分析拟用于支持药物注册上市。',
            '#模型开发', '本节汇总生理药代动力学模型参数。',
            '#结果', '表 1 中关键参数拟合得到最终值。', '表 1 关键参数',
            [['参数', '估计值', '单位'], ['CL', '4', 'L/h']], '注：CL 为清除率。',
            '#附录 B', '正文所述模型版本为 PBPK-V1.3。']


def ratio_blocks(mode):
    ratio = '1.25' if mode == 'correct' else '0.80'
    definition = '实测值除以预测值' if mode == 'reverse' else '预测值除以实测值'
    return ['#PBPK 报告', '本研究为生理药代动力学分析。', f'同一场景的比值定义为{definition}。',
            '#结果', '场景结果见表 1。', '表 1 同一场景比值',
            [['场景', '预测值', '实测值', '比值'], ['S1', '125', '100', ratio]]]


def generate(folder, repo):
    """Return all sample names and paths. Store each sample independently of its expected result."""
    folder.mkdir(exist_ok=True, parents=True)
    paths = {}

    def d(key, blocks):
        paths[key] = word(folder / f'{key}.docx', blocks)

    def p(key, pages):
        paths[key] = pdf(folder / f'{key}.pdf', pages)

    for s in 'AB':
        paths[s] = repo / 'tests/fixtures/lighting' / f'园区照明跟踪报告-{s}.pdf'
    d('11-bad', ['#操作流程', '记录须完整无，方可入库。', '剔除异常记录后，', '#核验结果', '本月核验完成。。'])
    d('11-ok', ['#操作流程', '记录须完整无误，方可入库。', '剔除异常记录后，保留 108 台。', '#核验结果', '本月核验完成。'])
    p('12-pages', [['执行流程', '剔除异常记录后，'], ['保留 108 台。', '本轮核验结束。']])
    for key, sequence in [('13-gap', [1, 2, 2, 4]), ('13-ok', [1, 2, 3, 4])]:
        d(key, ['#采集方法'] + [f'{i}、{s}。' for i, s in zip(sequence, ('登记', '筛选', '记录', '复查'))]
          + ['#调查结果', '1、归档。', '2、上报。'])
    intro = ['执行计划', '本次工作分三方面说明。', '一是确定采集时段。', '二是核实设备编号。']
    for variant, supplement in [('short', []), ('full', ['三是汇总数据。'])]:
        p('14-'+variant, [intro, supplement + ['注：记录已归档。', '执行结果', '核查结束。']])
    duplicate = '项目组每小时自动采集各楼用电读数，以设备编号关联各月记录。'
    reordered = '每小时项目组自动采集各楼用电读数，以设备编号关联各月记录。'
    d('16-duplicate', ['#采集方法', duplicate, reordered])
    d('16-new', ['#采集方法', duplicate, reordered[:-1]+'，异常值保留 72 小时。'])
    restatement = '项目组观察发现，园区合计用电量在六个月内下降。'
    header = ['楼栋', '有效样本数', '达标数量']
    p('17-recap', [['摘要', restatement, '结果', restatement, '分楼统计详见表 1。', '表 1 分楼统计',
                    [header, ['甲楼', '40', '32'], ['乙楼', '38', '26']]],
                   ['表 1 分楼统计（续）', [header, ['丙楼', '30', '23'], ['丁楼', '31', '24']],
                    '结论', restatement]])
    for mode in ('bad', 'clean', 'other-year', 'other-group'):
        d('19-'+mode, appendix_blocks(mode))
    for mode in ('bad', 'other-year'):
        blocks = appendix_blocks(mode)
        d('19-footnote-'+mode, blocks[:3] + [Footnote(blocks[3], blocks[-1]), blocks[4]])
    p('19-pdf', [appendix_blocks('bad')[:2], appendix_blocks('bad')[2:]])
    for kwh in ('120', '1200'):
        d('21-'+kwh, ['#摘要', f'甲栋 5 月总用电量为 {kwh} kWh。', '#附录 A', '各楼栋详见表 1。',
                      '表 1 五月总用电量', [['楼栋', '月份', '总用电量'], ['甲栋', '5 月', '1.2 MWh']]])
    d('24-zero', ['#数据变化', '第一批通过率为 33.3%（1/3）。', '第二批从 0 台增长至 5 台，增长率为 5%。', '本月核验完成。。'])
    d('24-ok', ['#数据变化', '第一批通过率为 33.3%（1/3）。', '第二批从 100 台增长至 105 台，增长率为 5%。'])
    for mode, claim in [('dip', '逐月下降'), ('ok', '总体下降')]:
        p('26-vector-'+mode, [['月度记录', vector_chart, '图 1 三栋楼合计月用电量变化',
                              f'如图 1 所示，园区合计用电量从 1 月到 6 月{claim}。']])
    p('31-limited', [['记录核验', '核验工作已完成。。'] + intro[1:] + ['月度记录', blurred_plot(),
                      '图 1 月度用电量', '如图 1 所示，月用电量逐月下降。', '本项目的设备在外地也很常见。']])
    p('31-control', [['记录核验', '核验工作已完成。'] + intro[1:] + ['三是汇总数据。', '月度记录', vector_chart,
                      '图 1 月度用电量', '如图 1 所示，月用电量总体下降。', '本项目的设备在外地也很常见。']])
    p('32-reverse', [['摘要', '本次分析的有效样本共 118 台灯具。', '读数核对完毕。。', '均已归档。。',
                      '样本筛选', '剔除后有效样本共 108 台。']])
    d('48-mixed', ['#PPK 分析', '采用 NONMEM 进行群体药代动力学分析。。',
                   '#PBPK 分析', '本研究用于生理药代动力学模拟，规定比值为预测值除以实测值。',
                   'S1 场景预测值 125，实测值 100，比值为 0.80。。'])
    d('48-refs', ['#概述', '讨论城市道路改造工程。。', '#参考文献', '[1] PBPK 虚拟人群研究。'])
    for kind in ('text', 'image'):
        for variant in ('bad', 'ok', 'axis-only', 'count-only'):
            k = f'49-{kind}-' + variant
            blocks = diagnostic_blocks(kind, variant)
            d(k, blocks)
            if kind == 'image':
                p(k+'-pdf', [blocks[:6], blocks[6:]])
    d('49-panels', ['#PPK 方法', '模型版本为 PPK-V1.3。PRED 表示群体预测值，IPRED 表示个体预测值。', '#结果', '诊断图见图 1。',
                   '图 1 群体预测值 PRED 与个体预测值 IPRED', '左侧面板横轴为 PRED，右侧面板横轴为 IPRED。'])
    for mode in ('forward', 'reverse', 'correct'):
        d('50-'+mode, ratio_blocks(mode))
        p('50-'+mode+'-pdf', [ratio_blocks(mode)])
    for mode in ('missing', 'explained', 'unreadable'):
        p('51-'+mode, blq_pages(mode))
    for mode in ('before', 'on', 'after', 'unknown'):
        d('52-'+mode, version_blocks(mode))
    d('53-intl', ['#PBPK 报告', '研究开始于 2027 年 6 月 9 日。', '本报告使用虚拟人群模拟儿童用药。'])
    d('53-explained', ['#PBPK 报告', '研究开始于 2027 年 6 月 9 日。', '本报告使用虚拟人群模拟儿童用药。',
                      '#附录 A', '构建虚拟人群所用数据取自同稿调查记录。'])
    for mode in ('same', 'shared', 'redraw', 'different-point', 'different-bar', 'no-bars'):
        pages = figure_blocks(mode)
        p('54-'+mode+'-pdf', pages)
        d('54-'+mode, pages[0]+['\f']+pages[1])
    for mode in ('same', 'shared', 'blq', 'different', 'fixed'):
        d('55-'+mode, reuse_blocks(mode))
    heading = ['实测时间（h）', '独立队列甲（ng/mL）', '独立队列乙（ng/mL）']
    p('56-header', [['两组独立队列实测值见表 1。', '表 1 各队列实测血药浓度',
                     [heading, ['1.17', '3.41', '3.42'], ['2.39', '7.25', '6.25']]],
                    ['表 1 各队列实测血药浓度（续）',
                     [heading, ['3.52', '4.67', '4.68'], ['4.81', '1.49', '1.27']]]])
    return paths
