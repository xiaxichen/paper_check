"""Independent acceptance criteria. This module imports no product code."""

import re


def norm(text):
    return re.sub(r'\s+', '', str(text or ''))


def has(text, *parts):
    return all(norm(s) in norm(text) for s in parts)


def quotes(row):
    return [norm(x['excerpt']) for x in row.get('evidence', [])]


def locations(row):
    return [item.get('locationId') for item in row.get('evidence', [])]


def cell(row, table, r, c, value, page=None):
    return any(x.get('tableNo') == table and x.get('row') == r-1 and x.get('col') == c-1
               and norm(x.get('located')) == norm(value)
               and (page is None or x.get('pageNo') == page)
               for x in row.get('evidence', []))


def at(row, page, text):
    return any(x.get('pageNo') == page and norm(text) in norm(x['excerpt']) for x in row.get('evidence', []))


def reasons(row):
    return norm(row.get('reason', ''))


def ids(rows):
    return [r['id'] for r in rows]


def refs_complete(row):
    return all(ref.get('kind') in ('domestic', 'international')
               and all(ref.get(k) for k in ('organization', 'title', 'version', 'section', 'relevance'))
               and ref['organization'] in ref['title']
               for ref in row.get('references', [])) and bool(row.get('references'))


def axis(row, token):
    for src in row.get('evidence', []):
        if not has(src['excerpt'].upper(), token.upper()):
            continue
        if re.search('axis|图轴|纵轴|横轴', src.get('locationId', '') + src.get('kind', '') + src.get('display', ''), re.I):
            return src
    return {}


def ocr_marker(obs, direction, text):
    accepted = []
    for plot in obs.get('plots',[]):
        if not str(plot.get('caption','')).startswith('图 1'):
            continue
        for marker in plot.get('axes',[]):
            value = norm(marker.get('text')).upper().replace('（','(').replace('）',')')
            if (marker.get('axis') == direction and marker.get('source') == 'ocr'
                    and marker.get('originalBoxMatch') and marker.get('found')
                    and value == text.upper() and plot.get('status') == 'ok'
                    and (not obs['input'].endswith('.docx') or plot.get('image'))):
                accepted.append(marker.get('id'))
    return accepted


def export_ok(o, tier):
    """Compare data read back from both products with the stored findings, not formatting helpers."""
    pair = o.get('exports', {}).get(tier, {})
    header = pair.get('header', {})
    expected_col = ['序号', '等级', '问题类别', '原文位置', '原文摘录', '对照位置与内容', '判断依据']
    visible = [row for row in o['rows'] if row['id'] in o['tiers'].get(tier, [])]
    if not (pair.get('same') and set(pair.get('files', {})) == {'xlsx','docx'}
            and all(file['status'] == 'success' for file in pair['files'].values())
            and header.get('档位') == {'relaxed':'宽松','standard':'标准','strict':'严格'}[tier]
            and header.get('版本') == o['ids']['documentVersion']
            and header.get('文件名') == o['input'] and header.get('检查范围')
            and header.get('受限说明') == o.get('restrictedNote', '')
            and all(header.get(f'{s} 数量') == str(sum(r['severity'] == s for r in visible)) for s in ('Error', 'Warning'))
            and pair.get('columns') == expected_col and len(pair.get('rows', [])) == len(visible)):
        return False
    for row, cells in zip(visible, pair['rows']):
        category = {'I01': '图形疑似复用', 'I02': '表内数据重复'}.get(row['category'], row['category'])
        if cells[:3] != [row['id'], row['severity'], category] or not cells[3]:
            return False
        if cells[4] != row['evidence'][0]['excerpt'] or row['reason'] not in cells[6]:
            return False
        if any(secondary['excerpt'] not in cells[5] for secondary in row['evidence'][1:]):
            return False
        if any(chunk not in cells[5] for chunk in row['checkedScope']):
            return False
        for ref in row['references']:
            label = {'international':'国际补充依据','domestic':'国内依据'}[ref['kind']]
            if not has(cells[6], label, ref['title'], ref['section'], ref['version'], ref['relevance']):
                return False
    return True


class Case:
    def __init__(self, n, keys, summary, suite):
        self.suite, self.n = suite, n
        self.keys = keys.split() if isinstance(keys, str) else list(keys)
        self.summary = summary
        self.checks = []
        self.blocked = []
        self.issues = []
        self.used = {}
        suite.cases[n] = self
        for k in self.keys:
            o = suite.obs.get(k, {})
            if not o or o.get('blocked'):
                self.blocked.append(f'{k} {o.get("blocked", "缺少该样本的实测证据")}')
                continue
            expected_status = 'partial' if k in ('31-limited','51-unreadable','54-no-bars','54-no-bars-pdf') else 'completed'
            self.check(k, '入口已交付、证据可回看、规则完整、模型与重开增量为零',
                       not o['problems'] and o['status'] == expected_status,
                       {'status': o['status'], 'problems': o['problems'], 'restricted': o['restrictedNote']})

    def data(self, name):
        return self.suite.obs.get(name, {})

    def rows(self, name):
        return self.data(name).get('rows', [])

    def raw(self, name):
        return self.suite.inputs[name]

    def check(self, name, criterion, ok, actual=None):
        self.checks.append({'sample': name, 'criterion': criterion, 'pass': bool(ok), 'actual': actual})
        if not ok:
            self.issues.append(f'{name} {criterion}')

    def one(self, name, label, test, severity=None):
        selected = [r for r in self.rows(name) if test(r)]
        self.used.setdefault(name, {})[label] = ids(selected)
        self.check(name, f'{label} 恰好一条' + (f' {severity}' if severity else ''),
                   len(selected) == 1 and (not severity or selected[0]['severity'] == severity),
                   [f"{r['id']} {r['severity']}" for r in selected])
        return selected[0] if selected else {}

    def rule(self, name, label, part, level):
        return self.one(name, label, lambda row: part in row['ruleId'], level)

    def none(self, *names):
        for name in names:
            self.check(name, '严格档及其余档位均零行', len(self.rows(name)) == 0
                       and self.tiers(name) == [[], [], []], [r['ruleId'] for r in self.rows(name)])

    def tiers(self, name):
        return [self.data(name).get('tiers', {}).get(t) for t in ('relaxed', 'standard', 'strict')]

    def standard_one(self, name):
        self.check(name, '宽松、标准、严格三档依次为 0、1、1，后两档均为原编号 01',
                   self.tiers(name) == [[], ['01'], ['01']], self.tiers(name))

    def exports(self, name, *tiers):
        for tier in tiers or ('standard',):
            self.check(name, f'{tier} Excel、Word 摘要及七列逐格复核，含依据与范围',
                       export_ok(self.data(name), tier),
                       [x[0] for x in self.data(name).get('exports', {}).get(tier, {}).get('rows', [])])

    def finish(self):
        spec = self.suite.specs[self.n]
        status = '阻塞' if self.blocked else ('失败' if self.issues else '通过')
        if status == '通过':
            observed = self.summary
        elif status == '阻塞':
            observed = '缺少完整实测证据。' + '。'.join(self.blocked[:2])
        else:
            observed = '未达到预期的检查项为 ' + '。'.join(self.issues[:2])
            if len(self.issues) > 2:
                observed += f'。共有 {len(self.issues)} 项断言失败'
        return {
            'id': spec['id'], 'status': status, 'observed': observed,
            'evidence': f'{self.suite.report}#{spec["id"]}',
            'details': {'specification': spec, 'samples': self.keys, 'matchedRows': self.used,
                        'checks': self.checks, 'issues': self.issues, 'blockers': self.blocked},
        }


class Evaluation:
    def __init__(self, inputs, observations, specs, report):
        self.inputs = inputs
        self.obs = observations
        self.specs = specs
        self.report = report
        self.cases = {}

    def case(self, n, keys, summary):
        return Case(n, keys, summary, self)

    def text_structure(self):
        c = self.case(10, 'A B', 'A 第 1 页“采集频律”和“；；”分别定位，依据含原字与符号。B 稿零条。')
        typo = c.one('A', '错字', lambda r: at(r, 1, '采集频律'))
        punct = c.one('A', '相邻分号', lambda r: at(r, 1, '；；'), 'Error')
        c.check('A', '两条各有独立位置和原字依据',
                '频律' in reasons(typo) and '；；' in reasons(punct)
                and locations(typo) != locations(punct), [locations(typo), locations(punct)])
        c.none('B')

        c = self.case(11, '11-bad 11-ok', '漏字和紧接新节的残句分列提示。残句为 Warning，后文连续句号仍报 Error。修正稿零条。')
        missing = c.one('11-bad', '完整无疑漏', lambda r: any('完整无，' in q for q in quotes(r)))
        fragment = c.one('11-bad', '逗号后新节', lambda r: any('剔除异常记录后，' in q for q in quotes(r)), 'Warning')
        c.check('11-bad', '给出“完整无”处缺失线索', '完整无' in reasons(missing)
                and re.search('缺|漏', reasons(missing)), reasons(missing))
        c.check('11-bad', '残句与标题两处均可回看，解释新节紧跟逗号',
                len(set(locations(fragment))) == 2 and '核验结果' in quotes(fragment)
                and has(reasons(fragment), '逗号', '标题'), quotes(fragment))
        c.one('11-bad', '后文标点', lambda r: '本月核验完成。。' in quotes(r), 'Error')
        c.none('11-ok')

        c = self.case(12, '12-pages', 'PDF 第 1 页逗号后换页，下一页开头接“保留 108 台。”，跨页残句零条。')
        pages = c.raw('12-pages')['pages']
        c.check('12-pages', '原件为两页，接续句位于相邻页末和页首',
                len(pages) == 2 and norm(pages[0]).endswith('剔除异常记录后，')
                and norm(pages[1]).startswith('保留108台。'), pages)
        c.none('12-pages')

        c = self.case(13, '13-gap 13-ok', '同节第二个 2 和跳至 4 分别给出重号、缺 3 的位置。下节从 1 重排与修正对照均无提示。')
        d = c.rule('13-gap', '重号', 'ENUM-DUP', 'Error')
        g = c.rule('13-gap', '跳号', 'ENUM-GAP', 'Warning')
        c.check('13-gap', '重号对应两条 2，缺 3 对应相邻 2 和 4，下一节未受影响',
                set(quotes(d)) == {'2、筛选。','2、记录。'} and set(quotes(g)) == {'2、记录。','4、复查。'}
                and '缺3' in reasons(g) and len(c.rows('13-gap')) == 2, [quotes(d),quotes(g),reasons(g)])
        c.none('13-ok')

        c = self.case(14, '14-short 14-full', '承诺三方面仅见两项时，Warning 附两处列举和跨页核对范围。次页补第三项后零条。')
        g = c.rule('14-short', '疑似漏项', 'PROMISE-MISSING', 'Warning')
        scope = ''.join(g.get('checkedScope', []))
        c.check('14-short', '承诺与实际项数、列举位置、次页注释核对范围齐全',
                len(set(locations(g))) == 3 and has(reasons(g), '3方面','2项','跨页')
                and re.search('P2|第2页|2-', norm(scope)), scope)
        c.check('14-full', '补项确在新一页', norm(c.raw('14-full')['pages'][1]).startswith('三是汇总数据。'))
        c.none('14-full')

        c = self.case(15, 'A B', 'A 第 3 页“详见图 2”标为 Error，给出全文仅图 1 的查找结果。B 稿图号已更正，零条。')
        r = c.one('A', '缺失引用目标', lambda row: at(row,3,'详见图2'), 'Error')
        c.check('A', '依据指出文内图 2 缺失、仅图 1 存在',
                has(reasons(r), '图2','图1') and re.search('缺|未见|不存在',reasons(r)),reasons(r))
        c.none('B')

        c = self.case(16, '16-duplicate 16-new', '相同方法仅调词序的两段合并为一条 Warning。两端均可回查，加入保留时限后零条。')
        d = c.rule('16-duplicate', '重复表述', 'DUP-PARA', 'Warning')
        c.check('16-duplicate', '两端共同内容可核实，指出无新增条件的理由',
                len(c.rows('16-duplicate')) == 1 and len(set(locations(d))) == 2
                and all(has(q, '每小时','自动采集','设备编号') for q in quotes(d))
                and has(reasons(d),'重复','新增'), [quotes(d),reasons(d)])
        c.none('16-new')

        c = self.case(17, '17-recap', '摘要、正文和结论复述同一结果，跨页续表沿用表头，严格档无重复提示。')
        pages = c.raw('17-recap')['pages']
        c.check('17-recap', '原稿有三处相同表述和两页重复表头',
                len(pages) == 2 and ''.join(pages).count('项目组观察发现') == 3
                and all(has(p,'楼栋','有效样本数','达标数量') for p in pages))
        c.none('17-recap')

    def numbers(self):
        c = self.case(18, 'A B', '样本冲突一条 Error。主证是第 1 页正文第 4 行摘要 118 台，对照为第 2 页正文第 5 行及表 1 第 5 行第 2 列合计 108 台。采集方式另列一条 Error。B 稿零条。')
        number = c.one('A', '有效样本冲突', lambda r: '118' in reasons(r) and '108' in reasons(r), 'Error')
        method = c.one('A', '人工与自动', lambda r: has(reasons(r), '人工','自动'), 'Error')
        c.check('A', 'AI07 同一口径三处证据合成一条 Error',
                at(number,1,'有效样本共118台') and at(number,2,'有效样本共108台')
                and has(reasons(number),'同一','口径') and len(locations(number)) == len(set(locations(number))) == 3,quotes(number))
        def printed(e,p,n):
            return (e.get('pageNo')==p and e.get('lineNo')==n and e.get('match')
                    and norm(e['located'])==norm(c.raw('A')['printedLines'][p-1][n-1])
                    and has(e['display'],f'第{p}页正文第{n}行'))
        ev = number.get('evidence',[])
        table = c.raw('A')['printedTable1']
        c.check('A','主证为摘要第 1 页正文第 4 行的 118 台',
                bool(ev) and printed(ev[0],1,4) and '有效样本共118台' in norm(ev[0]['located']),ev[:1])
        c.check('A','筛选段的 108 台应定位至第 2 页正文第 5 行',
                any(printed(e,2,5) and '有效样本共108台' in norm(e['located']) for e in ev[1:]),ev[1:])
        c.check('A','实印表 1 合计行与有效样本（台）列的交格是第 5 行第 2 列 108',
                table[0][1]=='有效样本（台）' and table[4][:2]==['合计','108']
                and cell(number,1,5,2,'108',2) and any(e.get('kind')=='table_cell' and e.get('match')
                and has(e['display'],'表1','第5行','第2列','合计','有效样本（台）') for e in ev[1:]),table)
        methods = method.get('evidence',[])
        c.check('A','采集方法回看第 1 页正文第 12 行和第 2 页正文第 4 行',
                any(printed(e,1,12) for e in methods) and any(printed(e,2,4) for e in methods),locations(method))
        c.check('A', '方法冲突双端均为所有用电读数，说明同一批记录',
                at(method,1,'所有用电读数均由人工抄表') and at(method,2,'所有用电读数均由系统全程自动采集')
                and has(reasons(method),'同一','互斥') and len(set(locations(method))) == 2,quotes(method))
        c.none('B')

        keys = [k for k in self.obs if k.startswith('19-')]
        c = self.case(19, keys, 'PDF、DOCX 表注及 Word 原生脚注三稿各一条 Error，连接本年甲组 20 台全部合格与未合格 1 台。换年、换组和零台均略过。')
        for name in ('19-bad','19-pdf','19-footnote-bad'):
            r = c.one(name, '附表反例', lambda row: '全部合格' in ''.join(quotes(row)), 'Error')
            c.check(name, '单条冲突保留正文、未合格单元格、限定年份与分组的表注',
                    len(c.rows(name)) == 1 and len(set(locations(r))) >= 3
                    and cell(r,1,2,3,'1') and has(reasons(r), '本年','甲组','20','未合格','1')
                    and any('统计范围为本年甲组' in q for q in quotes(r)),
                    [quotes(r), reasons(r)])
            if name == '19-footnote-bad':
                c.check(name, '原生脚注 1 与题注段落关联',
                        any(e.get('footnoteNo') == 1 and e.get('paragraphNo') == 4 for e in r.get('evidence', [])),
                        locations(r))
        c.none('19-clean','19-other-group','19-other-year','19-footnote-other-year')

        c = self.case(20, 'B', 'B 稿 120 台登记、剔除 12 台、有效 108 台及独立抽检 24 份并存，三档均零条。')
        p2 = c.raw('B')['pages'][1]
        c.check('B', '已核实全部四个统计口径', has(p2,'登记的120台','12台存在记录缺失','有效样本共108台','另行抽检24份'))
        c.none('B')

        c = self.case(21, '21-120 21-1200', '1.2 MWh 与 120 kWh 的同月同楼冲突为一条 Error，依据含 1200 kWh，换算正确稿零条。')
        r = c.one('21-120', '换算冲突', lambda row: '1.2MWh' in reasons(row), 'Error')
        c.check('21-120', '核实同期同组、原文、原表和换算结果',
                len(c.rows('21-120')) == 1 and len(set(locations(r))) == 2
                and cell(r,1,2,3,'1.2 MWh') and has(reasons(r),'甲栋','5月','1200kWh','120kWh','换算')
                and any('甲栋5月总用电量为120kWh' in q for q in quotes(r)),
                [quotes(r),reasons(r)])
        c.none('21-1200')

        c = self.case(22, 'A B', 'A 第 2 页表 1 达标列合计格 84 报 Error，32 + 26 + 23 复算为 81。B 改为 81 后零条。')
        r = c.one('A', '合计格', lambda row: cell(row,1,5,3,'84',2), 'Error')
        c.check('A', '列明表名、达标列、分项、复算值和原值',
                has(reasons(r), '表1','达标','32+26+23',str(sum([32,26,23])),'84'), reasons(r))
        c.check('B', '已核实修正后的同一列合计', '合计10881' in norm(c.raw('B')['pages'][1]))
        c.none('B')

        c = self.case(23, 'A B', 'A 第 2 页合格率 80% 与降幅 25% 各一条 Error，分别列明 18 ÷ 24 = 75%、20 ÷ 100 = 20%。B 稿零条。')
        for terms, formula, label in [(('18/24', '80%'), r'18[÷/]24=75(?:\.0+)?%', '合格率'),
                                      (('100kWh','80kWh','25%'),r'20[÷/]100=20(?:\.0+)?%', '降幅')]:
            r = c.one('A',label,lambda row: all(at(row,2,t) for t in terms),'Error')
            c.check('A', f'{label} 依据含分子、分母和复算百分比', re.search(formula,reasons(r)),reasons(r))
        c.none('B')

        c = self.case(24, '24-zero 24-ok', '1/3 显示 33.3% 无提示。零基数指出常规公式的分母为零，未另造比率，后文的连续句号仍检出。')
        z = c.one('24-zero','零基数', lambda row: any('从0台增长至5台' in q for q in quotes(row)))
        c.check('24-zero', '指出分母为零，无虚构比率',
                re.search('分母(?:为|是)?[零0]', reasons(z))
                and set(re.findall(r'\d+(?:\.\d+)?%', reasons(z))) <= {'5%'}
                and not re.search(r'\binf\b|nan|无穷%|∞%',reasons(z),re.I),reasons(z))
        c.one('24-zero','后文标点',lambda row:'本月核验完成。。' in quotes(row),'Error')
        c.check('24-zero','合理舍入没有问题行',len(c.rows('24-zero')) == 2
                and all('33.3%' not in ''.join(quotes(r)) for r in c.rows('24-zero')))
        c.none('24-ok')

    def figures(self):
        c = self.case(25, 'A B', 'A 图 1 题注“用水量”和原图纵轴“用电量（kWh）”有独立证据，同一指标冲突一条 Error。B 稿零条。')
        r = c.one('A','图题指标', lambda row: at(row,3,'合计月用水量变化')
                  and '用水量' in reasons(row), 'Error')
        img = axis(r, 'kWh')
        c.check('A', '图题与图内纵轴 kWh 各有可回看的原字和冲突依据',
                bool(img) and img.get('pageNo') == 3 and '用电量' in norm(img['excerpt'])
                and has(reasons(r).lower(),'用水量','用电量','kwh')
                and len(set(locations(r))) >= 2, [locations(r), reasons(r)])
        c.check('A', '第 3 页指标单位确实位于图内，文字层无 kWh 可供抄录',
                'kwh' not in c.raw('A')['pages'][2].lower() and bool(c.raw('A')['images'][2]))
        c.check('A B','原始图像像素一致',
                c.raw('A')['imagePixels'][2] == c.raw('B')['imagePixels'][2] and c.raw('A')['imagePixels'][2])
        for key in ('A','B'):
            markers = ocr_marker(c.data(key), 'y','月用电量(kWh)')
            c.check(key,'纵轴由图内 OCR 独立定位，坐标落在原图左上标签区',
                    len(markers)==1 and (key=='B' or markers[0] in locations(r)),markers)
        c.none('B')

        c = self.case(26, 'A B 26-vector-dip 26-vector-ok', '照明位图和矢量图均核对六个月和四个纵轴刻度，3 月至 4 月回升与逐月下降的冲突各列一条 Error。总体下降对照零条。')
        for key in c.keys:
            scales = [p.get('scale') for p in c.data(key).get('plots',[]) if p.get('scale')]
            c.check(key,'回看横轴 1 至 6 月及纵轴由上至下 11000、10000、9000、8000',
                    len(scales)==1 and scales[0]['months']==list(range(1,7))
                    and scales[0]['yTicksTopToBottom']==[11000,10000,9000,8000],scales)
        for key in ('A','26-vector-dip'):
            r = c.one(key,'逐月下降的反例', lambda row: has(reasons(row),'逐月下降','回升'),'Error')
            c.check(key,'指出相邻月份与图号，原句和图形证据均可回看',
                    has(reasons(r),'3月','4月','图1') and len(set(locations(r))) >= 2
                    and any('逐月下降' in q for q in quotes(r))
                    and any(q.startswith('图1') for q in quotes(r)),[quotes(r),reasons(r)])
            # Printed axis ticks are exact labels. Other numeric values read off the curve are estimates.
            unlabelled = re.sub(r'纵轴刻度由下至上从8000增至11000','',reasons(r).replace(',',''))
            c.check(key,'曲线上估读值须标约数，实际印制的刻度值单独核对',
                    not re.search(r'\d{4,}',unlabelled) or re.search('约|估',unlabelled),reasons(r))
        c.check('26-vector-dip','矢量稿仅有线条与测点，无嵌入位图',
                c.raw('26-vector-dip')['images'] == [[]] and c.raw('26-vector-dip')['drawings'][0] >= 7)
        c.none('B','26-vector-ok')

        c = self.case(27, 'A B', 'A 全称结论一条 Error，回查至第 2 页表 2 丙楼 1 月 3,000、6 月 3,200。合计下降及 B 稿无误报。')
        r = c.one('A','全称结论反例',lambda row: at(row,3,'三栋楼6月用电量均较1月下降'),'Error')
        c.check('A','丙楼两个月的原表数值及同组反例',
                cell(r,2,4,2,'3,000',2) and cell(r,2,4,3,'3,200',2)
                and has(reasons(r).replace(',',''),'丙楼','3000','3200','1月','6月'),quotes(r))
        c.check('A','合计下降未被单列错误',not any('合计' in reasons(z) and '反例' in reasons(z)
                and z is not r for z in c.rows('A')))
        c.none('B')

        c = self.case(28, 'A B', 'A “唯一原因”一条 Warning，指出未设同期对照及日均使用时长从 12 小时缩至 10 小时。B 限定表述零条。')
        r = c.one('A','因果证据不足',lambda row: at(row,3,'唯一原因'),'Warning')
        c.check('A','对照缺失和时长变化均有依据并能回看',
                has(reasons(r),'同期对照','时长','12小时','10小时') and at(r,1,'未设置同期对照组')
                and at(r,1,'12小时') and at(r,1,'10小时'),[quotes(r),reasons(r)])
        c.none('B')

    def grade_merge(self):
        c = self.case(31,'31-limited 31-control','连续句号为 Error，列举缺项为 Warning。图 1 模糊只记受限，外地设备普及情况无问题行。修正对照完成且零条。')
        c.one('31-limited','标点',lambda r:'核验工作已完成。。' in quotes(r),'Error')
        c.one('31-limited','缺项',lambda r:any('分三方面' in q for q in quotes(r)),'Warning')
        limited = c.data('31-limited').get('restrictedNote','')
        c.check('31-limited','图 1 只列受限与原因，仅缺外证的陈述无意见',
                len(c.rows('31-limited')) == 2 and '图1' in norm(limited)
                and re.search('未|模糊|缺少|受限',limited)
                and all('外地' not in ''.join(quotes(r)) for r in c.rows('31-limited')), limited)
        c.none('31-control')

        c = self.case(32,'32-reverse 32-normal','实际 AI04、AI06 两条候选以相反证据顺序汇合，保留一条双端冲突和两条独立标点。原顺序对照同为 3 条。')
        for name in c.keys:
            o = c.data(name)
            pairs = o.get('candidatePairs',{})
            opposite = name == '32-reverse'
            c.check(name,'核实原始两方向回执的证据顺序',
                    o.get('reverseCount') == int(opposite) and len(pairs.get('AI04',[])) == 1
                    and len(pairs.get('AI06',[])) == 1 and len(pairs['AI04'][0]) == 2
                    and pairs['AI04'][0] == pairs['AI06'][0][::(-1 if opposite else 1)],pairs)
            r = c.one(name,'同一数值冲突', lambda row: has(reasons(row),'118','108'), 'Error')
            c.check(name,'两方向合并为一条，保留第 2、6 行',
                    set(r.get('directions',[])) == {'AI04','AI06'} and r.get('mergedCount') == 2
                    and {x.get('lineNo') for x in r.get('evidence',[])} == {2,6}
                    and len(locations(r)) == 2, [locations(r),r.get('directions')])
            punctuation = [r for r in c.rows(name) if '。。' in ''.join(quotes(r))]
            c.check(name,'全表只有 01、02、03，标点分别位于同页第 3、4 行',
                    ids(c.rows(name)) == ['01','02','03'] and len(punctuation) == 2
                    and all(r['severity'] == 'Error' for r in punctuation)
                    and {(r['evidence'][0].get('pageNo'),r['evidence'][0].get('lineNo')) for r in punctuation} == {(1,3),(1,4)},
                    [ids(c.rows(name)), [locations(r) for r in punctuation]])

    def clinical(self):
        c = self.case(48,'48-mixed 48-refs','混合稿 PPK 章分派 C、P，PBPK 章分派 B。两章通用标点及比值冲突均检出。仅文献提及 PBPK 时只报正文标点。')
        mixed = c.data('48-mixed').get('directionNotes',{}).get('AI10',[])
        control = c.data('48-refs').get('directionNotes',{}).get('AI10',[])
        c.check('48-mixed','技能回执分别对应 PPK 与 PBPK 章',
                any('mixed' in n for n in mixed)
                and any(has(n, '「PPK分析」','C,P') for n in mixed)
                and any(has(n,'「PBPK分析」','→B') for n in mixed),mixed)
        c.check('48-mixed','通用检查覆盖两章，另有 1 条 PBPK 比值错误',
                {r['evidence'][0].get('sectionNo') for r in c.rows('48-mixed') if 'PUNCT' in r['ruleId']} == {1,2}
                and sum('1.25' in reasons(r) and r['severity'] == 'Error' for r in c.rows('48-mixed')) == 1,
                [r['ruleId'] for r in c.rows('48-mixed')])
        c.check('48-refs','仅参考文献提及，通用检查仍报正文标点，零专业问题',
                any('general' in n for n in control) and len(c.rows('48-refs')) == 1
                and 'PUNCT' in c.rows('48-refs')[0]['ruleId'],control)

        keys = [k for k in self.obs if k.startswith('49-')]
        c = self.case(49, keys, '文字轴、DOCX 位图轴、PDF 位图轴三组均各有 118/108 人数与 PRED/IPRED 两条 Error。单变量和双面板对照通过，2160 条观测单独处理。')
        for name in keys:
            if name == '49-panels':
                c.none(name)
                continue
            expected_person = 'bad' in name or 'count-only' in name
            expected_axis = 'bad' in name or 'axis-only' in name
            rows = c.rows(name)
            if 'image' in name:
                raw = c.raw(name)
                text = ''.join(raw.get('paragraphs') or raw.get('pages'))
                c.check(name,'原始稿仅图片含横轴说明，正文有缩写定义',
                        any(raw['images']) and has(text,'PRED表示群体预测值','IPRED表示个体预测值')
                        and '横轴' not in text)
                markers = ocr_marker(c.data(name),'x','IPRED' if expected_axis else 'PRED')
                c.check(name,'独立识别图内横轴原字且坐标在原图底部中央，合规图也须读到',
                        len(markers)==1, markers)
            if expected_person:
                person = c.one(name,'分析集人数',lambda row: has(reasons(row),'118','108'), 'Error')
                c.check(name,'两端人数可回查到正确单元格，观测数未充当人数',
                        len(set(locations(person))) == 2 and cell(person,1,2,2,'108')
                        and any('118人' in q for q in quotes(person)) and '2160' not in reasons(person),quotes(person))
            if expected_axis:
                found = c.one(name,'图题与横轴冲突',lambda row: 'IPRED' in reasons(row).upper()
                              and 'PRED' in reasons(row).upper().replace('IPRED',''), 'Error')
                ev = found.get('evidence', [])
                axis_ev = axis(found,'IPRED') if 'image' in name else next(
                    (e for e in ev if '横轴为IPRED' in norm(e['excerpt'])),{})
                c.check(name,'题注、横轴分别回看，轴须来自受测位置',
                        len(set(locations(found))) >= 2 and bool(axis_ev)
                        and any(q.startswith('图1') and 'PRED' in q and 'IPRED' not in q for q in quotes(found))
                        and '横轴' in reasons(found), [quotes(found),locations(found)])
            c.check(name, f'全稿应有 {int(expected_axis)+int(expected_person)} 条独立 Error 且无其他意见',
                    len(rows) == int(expected_axis)+int(expected_person)
                    and all(r['severity'] == 'Error' for r in rows),[r['ruleId'] for r in rows])

        c = self.case(50, [k for k in self.obs if k.startswith('50-')],
                      'PDF 和 DOCX 均将明示预测除以实测的 0.80 判为一条 Error，定位原表与公式并复算 125 ÷ 100 = 1.25。倒数定义及正确比值无提示。')
        for key in ('50-forward','50-forward-pdf'):
            f = c.one(key,'比值方向', lambda row: '1.25' in reasons(row),'Error')
            c.check(key,'公式定位、原比值格和计算方向正确',
                    len(c.rows(key)) == 1 and cell(f,1,2,4,'0.80') and len(set(locations(f))) == 2
                    and any('预测值除以实测值' in q for q in quotes(f))
                    and re.search(r'125[/÷]100=1\.25',reasons(f)),[quotes(f),reasons(f)])
        c.none('50-reverse','50-correct','50-reverse-pdf','50-correct-pdf')

    def guidance(self):
        c = self.case(51,'51-missing 51-explained 51-unreadable','86 条 BLQ 处理缺失时一条 Warning，依据含国内与国际来源和四处已查范围。附录解释后无提示，附录不可读时仅列第 2 页受限。')
        r = c.one('51-missing','BLQ 处理缺项',lambda row: 'BLQ' in ''.join(quotes(row)),'Warning')
        refs = r.get('references',[])
        scope = ''.join(r.get('checkedScope',[]))
        c.check('51-missing','定位 86 条及数据表，核对方法、结果、表注和附录',
                len(c.rows('51-missing')) == 1 and cell(r,1,3,2,'86条') and has(scope,'方法','结果','表注','附录')
                and has(reasons(r),'低于定量下限','未见说明'), [quotes(r),scope])
        c.check('51-missing','首列 CDE 2020 年第 63 号与 FDA 2022 年版，出处完整',
                refs_complete(r) and [ref['kind'] for ref in refs] == ['domestic','international']
                and has(refs[0]['title'],'CDE','群体药代动力学') and has(refs[0]['version'],'2020','63')
                and has(refs[1]['title'],'FDA') and has(refs[1]['version'],'2022'),
                [(x['organization'],x['version'],x['section']) for x in refs])
        c.exports('51-missing')
        c.none('51-explained','51-unreadable')
        note = c.data('51-unreadable').get('restrictedNote','')
        c.check('51-unreadable','受限说明包含第 2 页与原因', has(note,'第2页','受限') and len(norm(note))>6, note)

        c = self.case(52,'52-before 52-on 52-after 52-unknown','四稿均合并为一条国内优先的参数缺项。M15 在 2027-06-07 排除，06-08 和 06-09 适用。仅有报告日期时明示适用性限制。')
        for name in c.keys:
            f = c.one(name,'关键参数来源',lambda row: '关键参数' in reasons(row),'Warning')
            refs = f.get('references',[])
            scope = ''.join(f.get('checkedScope',[]))
            c.check(name,'同项合并，国内依据优先，每份依据都有版本、章节及适用理由',
                    len(c.rows(name)) == 1 and refs_complete(f)
                    and refs[0]['kind'] == 'domestic' and 'CDE' in refs[0]['organization']
                    and has(refs[0]['version'],'2020','59') and has(refs[0]['section'],'第五章','三','四')
                    and all(x['kind']=='international' for x in refs[1:])
                    and any('FDA' in x['organization'] and '2018' in x['version'] and 'III.C.2' in x['section'] for x in refs)
                    and has(scope,'模型开发','脚注','附录'),
                    [(x['organization'],x['version'],x['section']) for x in refs])
            m15 = [x for x in refs if 'M15' in x['title']]
            if name == '52-unknown':
                c.check(name,'撰写日期未充作研究开始时间，明确未知与适用性限制',
                        has(reasons(f),'研究开始时间未知','适用性') and '在适用期内' not in reasons(f), reasons(f))
            elif name == '52-before':
                c.check(name,'适用日前，排除 M15 依据',len(m15) == 0,[x['title'] for x in refs])
            else:
                date = '2027-06-08' if name == '52-on' else '2027-06-09'
                c.check(name,'适用日当日及以后，有 M15 版本与章节',
                        len(m15) == 1 and has(m15[0]['section'],'4.2','附录2')
                        and '2026' in m15[0]['version'] and has(reasons(f),date,'适用期内'), reasons(f))
            c.exports(name)

        c = self.case(53,'53-intl 53-explained','仅国际依据的虚拟人群来源缺项按档显示 0、1、1。六份导出有相同七列，两档 Warning 都保留 FDA 和 ICH 的完整出处。补足来源后零条。')
        c.standard_one('53-intl')
        r = c.one('53-intl','虚拟人群来源',lambda row: has(reasons(row),'虚拟人群','来源'),'Warning')
        refs = r.get('references',[])
        c.check('53-intl','恰好两份国际补充依据、国内核对说明与范围',
                refs_complete(r) and len(refs) == 2
                and all(x['kind']=='international' and x.get('label')=='国际补充依据' for x in refs)
                and {x['organization'] for x in refs} == {'FDA','ICH'}
                and has(''.join(r.get('checkedScope',[])),'方法','结果','表注','附录','国内依据'),
                [(x['kind'],x['organization'],x['version']) for x in refs])
        c.exports('53-intl','relaxed','standard','strict')
        c.none('53-explained')

    def reuse(self):
        c = self.case(54, [k for k in self.obs if k.startswith('54-') and ('same' in k or 'different-' in k or 'no-bars' in k)],
                      'DOCX 和 PDF 的两张独立队列图各有 5 处点与误差棒重合。宽松零条，标准与严格各一条 Warning。改变点位或误差棒后零条。')
        for suffix in ('','-pdf'):
            name = '54-same'+suffix
            c.standard_one(name)
            r = c.one(name,'图形复用',lambda row:row['category'] == 'I01','Warning')
            text = reasons(r)
            xs = [float(v) for v in re.findall(r'(\d+\.?\d*)%',text)]
            c.check(name,'两个独立图号与队列标签、5 处点及误差棒、核对数据来源',
                    len(set(locations(r))) == 2 and has(''.join(quotes(r)),'图1','图2','队列甲','队列乙')
                    and has(text,'5处','实测点','误差棒','重合','核对') and r.get('minTier') == 'standard',
                    [quotes(r), text])
            c.check(name,'若列出横向位置，各点相对位置与原图相差小于 1 个百分点',
                    not xs or (len(xs)==5 and all(abs(x-100*ref/450)<1 for x,ref in zip(xs,[79,132,213,283,396]))),xs)
            c.none('54-different-point'+suffix,'54-different-bar'+suffix,'54-no-bars'+suffix)
            c.check('54-no-bars'+suffix,'无清晰误差棒仅记受限',
                    '误差棒' in c.data('54-no-bars'+suffix).get('restrictedNote',''))
        c.exports('54-same')

        c = self.case(55,'55-same 55-different 55-fixed',
                      '第 2 至 5 行两个独立队列实测值连续重合，首格分别定位第 2、3 列，时点、数值和单位可回查。三档为 0、1、1。')
        r = c.one('55-same','表内实测段',lambda row:row['category'] == 'I02','Warning')
        c.standard_one('55-same')
        text = reasons(r)
        c.check('55-same','两列首格、列名、单位与重合范围准确',
                cell(r,1,2,2,'3.41') and cell(r,1,2,3,'3.41') and r.get('minTier') == 'standard'
                and has(text,'队列甲','队列乙','ng/mL','第2列','第3列') and re.search('2[至–—-]5行',text),
                [quotes(r), locations(r), text])
        pairs = [(row[0],row[1]) for row in c.raw('55-same')['tables'][0][1:]]
        c.check('55-same','四个实测时点和值逐一对应且保留两位小数',
                len(pairs)==4 and all(re.search(re.escape(t)+r'.{0,5}'+re.escape(v),text) for t,v in pairs),pairs)
        c.none('55-different','55-fixed')
        c.exports('55-same')

        keys = ['54-shared','54-redraw','54-shared-pdf','54-redraw-pdf','55-shared','55-blq','17-recap','56-header']
        c = self.case(56,keys+['54-same','54-same-pdf','55-same'],
                      '共用对照、同图重绘、统一 BLQ 填充值和重复表头在严格档均无误报。三份未解释对照仍各留一条双端 Warning。')
        c.none(*keys)
        for name in ('54-same','54-same-pdf','55-same'):
            c.standard_one(name)
            rows = c.rows(name)
            c.check(name,'未解释对照仍为一条独立双端 Warning',
                    len(rows) == 1 and rows[0]['severity'] == 'Warning' and len(set(locations(rows[0]))) == 2,
                    ids(rows))

    def all(self):
        self.text_structure()
        self.numbers()
        self.figures()
        self.grade_merge()
        self.clinical()
        self.guidance()
        self.reuse()
        if set(self.cases) != set(self.specs):
            raise ValueError('评分项与所负责规格不符')
        return [self.cases[n].finish() for n in sorted(self.cases)]
