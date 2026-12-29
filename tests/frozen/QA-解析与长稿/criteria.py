"""Independent acceptance oracle. It consumes serialized observations and source text only."""
from collections import Counter
import re

import fixtures as f
from inspect_inputs import clean
from transport import MODEL

SAMPLES={
    'TC05':['native','vector','vector-control','unavailable'],
    'TC06':['full','mix','overlay'],
    'TC07':['word'],
    'TC08':['pair','pair-control'],
    'TC09':['columns'],
    'TC29':['long','short-abstract','long-control'],
    'TC30':['timeout','limited','exhausted'],
}
NATIVE_TABLES=[
    [['楼栋','有效样本（台）','达标台数（台）'],['甲楼','40','32'],['乙楼','38','26'],['丙楼','30','23'],['合计','108','84']],
    [['楼栋','1 月（kWh）','6 月（kWh）'],['甲楼','4,000','3,000'],['乙楼','3,800','2,800'],
     ['丙楼','3,000','3,200'],['合计','10,800','9,000']],
]
CAPTIONS=['表1各楼有效样本与达标情况','表2各楼有效样本的月用电量']
CHART='图1三栋楼合计月用水量变化'
FIELDS=('projectId','taskId','documentVersion','resultId')
DIRECTIONS={'AI02','AI03','AI04','AI05','AI06','AI10','AI11','AI12','AI13'}
LARGE={'long','short-abstract','long-control','timeout','limited','exhausted'}
UI={'word','pair','columns','mix'}


def specification():
    result={}
    for line in (f.ROOT/'docs/v1/用例明细.md').read_text(encoding='utf-8').splitlines():
        if line.startswith('| TC'):
            parts=[s.strip() for s in line.strip('|').split('|')]
            if parts[0] in SAMPLES:
                result[parts[0]]=dict(zip(('id','requirement','priority','scenario','input','operation','expected'),parts))
    if set(result)!=set(SAMPLES):
        raise ValueError('正式七条用例与本套范围有差异')
    return result


def compact(matrix):
    return [[clean(v) for v in row] for row in matrix]


def inside(box,x,y,tolerance=0):
    if not box:
        return False
    return (box['x0']-tolerance<=x<=box['x1']+tolerance and
            box['y0']-tolerance<=y<=box['y1']+tolerance)


def tags(loc,*parts):
    return all(p in clean(loc) for p in parts)


def matching(rec,needle):
    return [r for r in rec['rows'] if needle in clean(r['source'].get('excerpt'))]


def ends(rec,row):
    return next(e['ends'] for e in rec['evidence'] if e['id']==row['id'])


def download(rec,row):
    return next(a for a in rec['exports']['rows'] if a[0]==row['id'])


def overlap(a,b):
    return max(a['startedNs'],b['startedNs'])<min(a['finishedNs'],b['finishedNs'])


def simultaneous(calls):
    return max((sum(c['startedNs']<=a['startedNs']<c['finishedNs'] for c in calls) for a in calls),default=0)


def physical_marker(marker,width,height):
    x,y,w,h=marker
    return {'x0':x/100*width,'y0':y/100*height,'x1':(x+w)/100*width,'y1':(y+h)/100*height}


class Evaluation:
    def __init__(self,data,report):
        self.data=data
        self.specs=specification()
        self.report=report
        self.inputs=data['inputs']

    def check(self,criterion,condition,actual=''):
        self.checks.append({'round':self.trial,'sample':self.name,'criterion':criterion,
                            'pass':bool(condition),'actual':actual})

    def evidence_rows(self,rows):
        self.hits[self.name]=[r['id'] for r in rows]

    def shared(self):
        r,s=self.r,self.source
        c=self.check
        target='partial' if self.name in ('unavailable','exhausted') else 'completed'
        c('正式任务完成并按预期标示范围',r['created'] and not r['runError'] and r['status']==target
          and bool(r.get('note'))==(target=='partial'),[r['status'],r.get('note'),r.get('runError')])
        c('只读快照与原件逐字节相同，原件修改时间保持不变',
          r.get('readOnly') and r.get('sameMtime') and all(
              r.get(k)==s['sha256'] for k in ('sourceBefore','sourceTask','sourceAfter','snapshot')),s['sha256'])
        if not r.get('ids',{}).get('resultId'):
            self.check('产生了持久清单',False,r['problems'])
            return False
        ids=r['ids']
        c('重新载入的解析索引、证据索引和持久清单对应同一稿件、版本、任务和结果',
          all(ids.get(k) for k in FIELDS) and r['indexMatches'] and r['locatorMatches'] and r['savedMatches']
          and r['sameAfterReopen'] and r['sameFiles'] and r['resultUnchanged'] and not r['problems'],ids)
        c('同一稿件仅发布一次，持久目录中仅见本轮 1 份结果',
          r['savedResults']==[ids['resultId']] and
          [e['data']['resultId'] for e in r['events'] if e['eventType']=='results_finalized']==[ids['resultId']]
          and sum(e['event']=='finalize' for e in r['calls'])==1,r['savedResults'])
        expected=DIRECTIONS|({'semantic'} if self.name in LARGE else set())
        executions=r['executions']
        c('本地与语义审查方向各运行一次，回执身份一致，分组补查保留在相应方向内',
          Counter(e['unitId'] for e in executions)==Counter(expected)
          and Counter(e['unit'] for e in r['calls'] if e['event']=='unit')==Counter(expected)
          and all(e['status']=='completed' and e['attempt']==1
                  and all(e[k]==ids[k] for k in ('taskId','documentVersion')) for e in executions),
          [e['unitId'] for e in executions])
        c('重开、回看和导出没有新增模型请求',
          not r['extraRequests'] and (self.name in LARGE or
             (r['coverage']['modelReview']['status']=='disabled' and r['coverage']['modelReview']['calls']==0)),
          r['coverage']['modelReview'])
        c('清单原编号唯一，标准档查询结果与持久清单一致',
          [row['id'] for row in r['rows']]==[str(i+1).zfill(2) for i in range(len(r['rows']))]
          and r['standardIds']==[a['id'] for a in r['rows'] if a['minTier']!='strict'],r['standardIds'])
        c('逐条回查全部位置，并验证其他版本、其他结果、无关位置会被拒绝',
          len(r['evidence'])==len(r['rows']) and all(p['sameIds'] and len(p['ends'])==1+len(row['related']) and
           all(v['found'] and v['documentVersion']==ids['documentVersion'] and v['locationId']==src['locationId']
               and v.get('reviewExcerpt')==src['excerpt'] for v,src in zip(p['ends'],[row['source'],*row['related']]))
           for p,row in zip(r['evidence'],r['rows'])) and
          (not r['rows'] or len(r['rejected'])==3 and all(x['rejected'] for x in r['rejected'])),r['rejected'])
        if s['format']=='pdf':
            pages=r['pages']
            c('纸面顺序和逐页图像与原稿 150 dpi 独立渲染像素完全相同',
              len(pages)==s['count'] and all(
                p['pageNo']==orig['pageNo'] and p.get('render',{}).get('pixels')==orig['rendered150']
                for p,orig in zip(pages,s['pages'])),[p['pageNo'] for p in pages])
            c('证据接口实际打开与主证、对照页码相符的原页图',
              all(v.get('imageSha256') and v['imageSha256']==pages[v['detail']['pageNo']-1]['render']['sha256']
                  for p in r['evidence'] for v in p['ends']),sum(len(p['ends']) for p in r['evidence']))
        if self.name in UI:
            out=r['exports']
            c('同轮标准档导出 Excel 和 Word，重读 OOXML 七列和版本均匹配',
              out['match'] and len(out['columns'])==7 and out['header']['版本']==ids['documentVersion']
              and [row[0] for row in out['rows']]==r['standardIds'],[a['path'] for a in out['files']])
        return True

    def screen(self):
        u=self.round['browser']
        if u.get('blocked'):
            self.blockers.append(u['blocked'])
            return None
        key=self.name
        r,s=self.r,self.source
        ui=u.get('cases',{}).get(key,{})
        self.check('真实工作台以仅本地规则送审，浏览器脚本无错误，只有一次上传与启动',
                   not (u['errors'] or ui.get('error')) and ui.get('jobs')==1 and ui['status']=='completed'
                   and ui['model']['calls']==0 and ui['model']['status']=='disabled' and
                   all(sum(req['path']=='/api/reviews/'+action for req in ui['requests'])==1
                       for action in ('upload','start')),[u['errors'],ui.get('error'),ui.get('jobs')])
        if ui.get('error') or ui.get('jobs')!=1:
            return None
        refs=[req['ids'] for req in ui['requests'] if 'ids' in req]
        self.check('网页和服务两次独立送审使用同一输入，网页回看时始终沿用网页本轮的版本标识',
                   s['sha256']==ui['original']==ui['snapshot']==ui['after'] and
                   ui['count']==len(r['standardIds']) and
                   len(refs)>=len(ui['initial']) and all(all(ref[k]==ui['ids'][k] for k in FIELDS) for ref in refs)
                   and all(req['status']<400 for req in ui['requests']) and
                   all(all(b[k]==a[k] for k in b) for a,b in zip(r['rows'],ui['rows'])),ui['ids'])
        self.check('目标行在网页唯一，主证按钮关联有效回查，首次保留截图',
                   all(a.get('matches')==1 and not a.get('gap') and a['cards'] for a in ui['initial'])
                   and (self.trial>1 or ui['screens']),[v['path'] for v in ui['screens']])
        if not all(a.get('cards') for a in ui['initial']):
            return None
        return ui

    def tables(self):
        r=self.r
        tables=r['pages'][1]['tables']
        self.check('第 2 页两张表的表题、两行列头及 30 个单元格均与独立标注相符',
                   [clean(t['caption']) for t in tables]==CAPTIONS and
                   [compact(t['data']) for t in tables]==[compact(m) for m in NATIVE_TABLES] and
                   [len(p['tables']) for p in r['pages']]==[0,2,0], [t['data'] for t in tables])
        self.check('每个单元格有唯一锚点且位置、内容、边界框与对应表格记录一致',
                   sum(a['cells'] for a in r['tableAnchors'])==30 and
                   not any(a['problems'] for a in r['tableAnchors']),r['tableAnchors'])

    def TC05(self):
        r,s,code=self.r,self.source,self.name
        c=self.check
        if code=='unavailable':
            c('切换到缺少 OCR 的环境，仍返回本稿规则结果并显式列出图形核查缺口',
              r['rows'] and tags(r['note'],'第3页','图1','OCR') and 'missing-ocr' not in r['note'],r['note'])
            return
        trends=[v for v in r['rows'] if '逐月下降' in v['source']['excerpt'] and '回升' in v['reason']]
        self.evidence_rows(trends)
        if code.startswith('vector'):
            c('矢量图原件无位图，修正“逐月”为“总体”后曲线冲突清零',
              s['count']==1 and not s['pages'][0]['images'] and s['pages'][0]['drawings']>5 and
              (len(trends)==1 and trends[0]['severity']=='Error' and
               tags(trends[0]['reason'],'3月','4月','纵轴刻度','8000','11000') if code=='vector' else not r['rows']),
              [v['reason'] for v in trends])
            return
        self.tables()
        c('照明 A 稿的月份和纵轴刻度可确认，3 至 4 月回升与逐月下降冲突列 Error',
          len(trends)==1 and trends[0]['severity']=='Error' and
          tags(trends[0]['reason'],'3月','4月','纵轴刻度','8000','11000'),
          [[v['severity'],v['reason']] for v in trends])
        marks=('园区照明改造跟踪报告','样本与用电记录','月度变化与结论')
        counts=[]
        for orig,p in zip(s['pages'],r['pages']):
            source=Counter(clean(line) for line in orig['literalText'].splitlines() if clean(line))
            parsed=Counter(clean(line['text']) for line in p['lines'] if line['source']=='text' and clean(line['text']))
            counts.append({'miss':dict(source-parsed),'extra':dict(parsed-source),'lines':sum(parsed.values())})
        c('全文物理页序、原生文字和页眉页脚逐页核对，没有漏行、重排到其他页或额外文字层',
          s['count']==3 and all(not x['miss'] and not x['extra'] for x in counts)
          and all(any(mark in line['text'] for line in p['lines']) and
                  {l['zone'] for l in p['lines']}>={'header','body','footer'}
                  for mark,p in zip(marks,r['pages'])),counts)
        c('两表在原件文字流中按行逐列出现，列中数字逐字匹配独立标注',
          all(clean(''.join(''.join(row) for row in table)) in clean(s['pages'][1]['literalText'])
              for table in NATIVE_TABLES),[len(x) for x in NATIVE_TABLES])
        figures=r['pages'][2]['figures']
        source_images=s['pages'][2]['images']
        c('第 3 页唯一位图和图 1 题注关联',len(figures)==len(source_images)==1 and
          clean(figures[0]['caption'])==CHART and str(figures[0]['figureLabel'])=='1'
          and clean(r['pages'][2]['lines'][figures[0]['captionLineNo']-1]['text'])==CHART,
          [f['caption'] for f in figures])
        if not figures or not source_images:
            return
        im=source_images[0]
        loc=figures[0]['visual']
        pts=im['curveMarkers']
        y=[a[1] for a in pts]
        c('从原图独立读取 6 个折点，3 至 4 月上升，首月至末月下降；应用原图区域与题注吻合',
          [im['width'],im['height']]==[1800,790] and len(y)==6 and y[2]>y[3] and y[0]<y[5]
          and all(abs(loc['bbox'][name]-n)<.25 for name,n in zip(('x0','y0','x1','y1'),im['rectangles'][0]))
          and len(trends)==1 and any(clean(x['excerpt'])==CHART for x in trends[0]['related']),
          {'pixels':im['pixels'],'markers':pts,'caption':figures[0]['caption']})

    def TC06(self):
        r,s,code=self.r,self.source,self.name
        c=self.check
        self.tables()
        pages=r['pages']
        raw=self.inputs['native']['pages']
        scanned=([1,2,3] if code=='full' else [2])
        discovered=[]
        for p,original in zip(s['pages'],raw):
            if any(im['pixels']==original['rendered216'] for im in p['images']):
                discovered.append(p['pageNo'])
        c('输入扫描位图与照明 A 对应页 216 dpi 渲染逐像素一致，文字层范围符合制样记录',
          discovered==scanned and all(
           (clean(page['literalText'])==(f.TC06_SENTENCE if code=='overlay' else ''))
           if page['pageNo'] in scanned else page['literalText']==raw[page['pageNo']-1]['literalText']
           for page in s['pages']),discovered)
        ocr=r['coverage']['ocrDetails']
        c('系统 Vision 只对相应扫描页执行整页识别，混层页去除同坐标文字',
          [p['pageNo'] for p in ocr]==scanned and r['coverage']['ocrPageCount']==len(scanned) and
          all(p['engine']=='macOS Vision' and p['status']=='ok' and p['usedLineCount']>0 and
              p['mode']==('mixed' if code=='overlay' else 'scan') for p in ocr) and
          (code!='overlay' or ocr[0]['droppedDuplicates']>=1),
          [[p['pageNo'],p['mode'],p['recognizedLineCount'],p['usedLineCount'],p['droppedDuplicates']] for p in ocr])
        dup=[]
        for p in pages:
            for n,line in enumerate(p['lines']):
                box=line['bbox']
                for prev in p['lines'][:n]:
                    other=prev['bbox']
                    if clean(line['text'])==clean(prev['text']) and inside(other,
                            (box['x0']+box['x1'])/2,(box['y0']+box['y1'])/2):
                        dup.append([p['pageNo'],line['text']])
        c('逐页同坐标没有重影，扫描页舍弃精确行号，原生页保留文字层',
          not dup and all((not p['lineNumbersReliable'] and
               all(not line.get('bodyLineNo') and not line.get('lineNumberReliable') for line in p['lines']))
               if p['pageNo'] in scanned else (p['lineNumbersReliable'] and
               any(line['source']=='text' and line.get('bodyLineNo') for line in p['lines']))
               for p in pages),dup)
        chart=[a for a in r['rows'] if '逐月下降' in a['source']['excerpt'] and '回升' in a['reason']]
        if chart:
            item=chart[0]
            c('图形趋势分级注明刻度依据，部分刻度缺失时只提示人工核对',
              (item['severity']=='Warning' and '核对纵轴方向' in item['reason'])
              or (item['severity']=='Error' and tags(item['reason'],'3月','4月','纵轴刻度')),
              [item['severity'],item['reason']])
        cross=pages[1]['lines']
        words=[l for l in cross if '18/24' in clean(l['text'])]
        totals=[l for l in cross if clean(l['text'])=='84']
        c('第 2 页表 1 仅一个 84，独立抽检原句中 24 份、18 份、80% 与 18/24 均可核对',
          len(totals)==len(words)==1 and clean(words[0]['text'])==f.TC06_SENTENCE and
          words[0]['source']==('text' if code=='overlay' else 'ocr'), [w['text'] for w in words])
        found=[]
        for token,xy in [('84',(525,411)),('18/24',(371,702))]:
            hits=matching(r,token)
            found+=hits
            c('清单唯一命中第 2 页 '+token,len(hits)==1,[h['id'] for h in hits])
            if len(hits)!=1:
                continue
            item=hits[0]
            proof=ends(r,item)[0]
            cell=proof['detail']
            c('回查高亮覆盖纸面 '+token+' 所在物理坐标，摘录与位置均可核实',
              item['source'].get('pageNo')==cell.get('pageNo')==2 and token in clean(proof['excerpt'])
              and inside(cell.get('bbox'),*xy) and (token!='84' or
                 (cell['tableLabel'],cell['row'],cell['col'])==('1',4,2))
              and (token!='18/24' or (not cell.get('lineNo') and proof['isFallback'] and
                   clean(item['source']['excerpt'])==f.TC06_SENTENCE)),
              [proof['displayText'],cell.get('bbox'),proof['excerpt']])
        self.evidence_rows(found)
        if code=='mix':
            if ui:=self.screen():
                cards=[a['cards'][0] for a in ui['initial']]
                c('实际工作台两处原页图高亮均覆盖第 2 页独立标注坐标',
                  len(cards)==2 and all('第2页' in clean(v['heading']) and
                    inside(physical_marker(v['marker'],*s['pages'][1]['size']),*pt,1.2)
                    for v,pt in zip(cards,[(525,411),(371,702)])),[a.get('marker') for a in cards])

    def TC07(self):
        r,s=self.r,self.source
        c=self.check
        layout=r['layout']
        pages=layout['pages']
        c('OOXML 包中存在显式分页符、重复表头指令、54 行明细和原生脚注',
          s['pageBreaks']==[4] and s['repeatHeaders']==1 and s['tables']==[[f.TC07_HEADER,*f.TC07_ROWS]]
          and s['notes']==[{'paragraph':7,'note':'1'}] and s['noteText']==f.TC07_NOTE,s['notes'])
        c('固定预览分页符生效，共三页，页码、快照、版本均对应本轮任务',
          layout['matched'] and r['coverage']['fixedPreviewPageCount']==len(pages)==3 and
          all(p['page']==n and p['version']==r['ids']['documentVersion'] for n,p in enumerate(pages,1))
          and pages[1]['lines'][0]['text']=='第二章 巡查批次',[len(p['lines']) for p in pages])
        lines=[line for p in pages for line in p['lines']]
        header=[l for l in lines if l['kind'] in ('header','continued-header')]
        details=[[v.strip() for v in l['text'].split('│')] for l in lines if l['kind']=='row']
        c('续页首行复用原表头，跨页明细保持原序，165 个单元格逐项回查',
          len(header)==2 and pages[2]['lines'][0]==header[1] and header[1]['kind']=='continued-header'
          and all([a.strip() for a in l['text'].split('│')]==f.TC07_HEADER for l in header)
          and details==f.TC07_ROWS and layout['tableCells']==165 and not layout['errors'],
          [len(details),layout['tableCells'],layout['errors'][:3]])
        c('脚注编号、原始 XML 引用所在段落与固定预览正文直接对应',
          len(layout['notes'])==1 and layout['notes'][0]['paragraphRef']==7 and
          layout['notes'][0]['text']==f.TC07_NOTE and lines[-2]['text']==f.TC07_LINK and
          lines[-1]['kind']=='note' and f.TC07_NOTE in lines[-1]['text'],layout['notes'])
        self.evidence_rows(r['rows'])
        expected=[(f.TC07_BODY,1,2),(f.TC07_NOTE,3,22)]
        c('两处预标注证据分别对应正文与脚注',len(r['rows'])==2 and
          [a['source']['excerpt'] for a in r['rows']]==[v[0] for v in expected],r['standardIds'])
        ui=self.screen()
        for n,((quote,page,line),row) in enumerate(zip(expected,r['rows'])):
            proof=ends(r,row)[0]
            fixed=proof['fixed']
            place=f'固定预览第{page}页第{line}行'
            c('重开前后 '+place+' 与证据引用逐字匹配',
              quote in fixed['text'] and proof['excerpt']==quote and fixed['matches']
              and (fixed['page'],fixed['line'])==(page,line)
              and place in clean(proof['displayText']) and
              (n==0 or proof['detail'].get('footnoteNo')==1),[proof['displayText'],fixed['text']])
            item=download(r,row)
            c('双导出完整保留 '+place+' 和原句',
              place in clean(item[3]) and item[4]==quote and (n==0 or '脚注1' in clean(item[3])),item[3:5])
            if ui:
                wide=ui['initial'][n]['cards'][0]
                narrow=wide['narrow']
                again=ui['reopened'][n]['cards'][0]
                c('工作台宽窗、窄窗与历史重开页行、列表编号及高亮一致，'+place,
                  all(v['line']==line and v['numbered']==len(v['lines']) and
                      v['lines']==[l['text'] for l in pages[page-1]['lines']] and
                      len(v['highlight'])==1 and quote in v['highlight'][0] and
                      place in clean(v['position']) and f'第{page}/3页' in clean(v['heading'])
                      for v in (wide,narrow,again)),[v['position'] for v in (wide,narrow,again)])
        if ui:
            out=ui['exports']
            c('工作台历史重开后实际下载的 Excel 与 Word 保持同一版本、七列和证据',
              out['match'] and out['header']['版本']==ui['ids']['documentVersion'] and
              out['rows']==r['exports']['rows'] and out['columns']==r['exports']['columns']
              and sum(req['path'].endswith('/download') for req in ui['requests'])==2,
              [a['path'] for a in out['files']])
        fallback=r['fallback']
        c('预览页缺失、损坏、错版时回落至章节与原句并明确提示，原版可恢复',
          fallback['restored'] and len(fallback['outcomes'])==3 and all(
            v.get('found') and not v['pageReturned'] and v['excerpt']==f.TC07_BODY and v.get('previewWarning')
            and tags(v['displayText'],'第1章','第2段') and '固定预览' not in v['displayText']
            for v in fallback['outcomes']),[v.get('previewWarning',v.get('error')) for v in fallback['outcomes']])

    def TC08(self):
        r,s=self.r,self.source
        c=self.check
        fixed=self.name=='pair-control'
        p2,p10=r['pages'][1],r['pages'][9]
        blocks=[l for l in p2['lines'] if l['zone']=='body']
        c('原件每页均有页眉和页脚，正文从 1 起计，原句在第 2 页正文第 3 行',
          len(r['pages'])==10 and all(
            {v['zone'] for v in page['lines']} >= {'body','header','footer'} and
            all(v['bodyLineNo'] is None for v in page['lines'] if v['zone']!='body')
            for page in r['pages']) and
          [l['text'] for l in blocks]==f.TC08_BODY and [l['bodyLineNo'] for l in blocks]==[1,2,3]
          and f.TC08_ORIGINAL in s['pages'][1]['literalText'],[l['bodyLineNo'] for l in blocks])
        matrix=[line.copy() for line in f.TC08_TABLE]
        if fixed:
            matrix[2][1]='18'
        c('第 10 页展示表号为 4，真实乙行数量列数值与单元格索引相符',
          len(p10['tables'])==1 and p10['tables'][0]['tableLabel']=='4' and
          p10['tables'][0]['data']==matrix and not any(t['problems'] for t in r['tableAnchors']) and
          f.TC08_CAPTION in s['pages'][9]['literalText'] and '\n'.join(matrix[2]) in s['pages'][9]['literalText'],
          p10['tables'][0]['data'] if p10['tables'] else [])
        hits=matching(r,clean(f.TC08_ORIGINAL))
        self.evidence_rows(hits)
        if fixed:
            c('仅将乙组 16 改成 18，目标冲突消失，其他无关 Warning 单列',
              not hits and not any(a['severity']=='Error' or a['category']=='前后矛盾' for a in r['rows']),
              [a['category'] for a in r['rows']])
            return
        c('同一冲突只交付一条 Error，保留一处对照',len(hits)==1 and hits[0]['severity']=='Error'
          and len(hits[0]['related'])==1,[a['id'] for a in hits])
        ui=self.screen()
        if len(hits)!=1 or len(hits[0]['related'])!=1:
            return
        row=hits[0]
        left,right=ends(r,row)
        l,rhs=row['source'],row['related'][0]
        c('原文与回查逐字对应正文第 3 行，第 4 个物理文字块的坐标落在原句上',
          l['excerpt']==left['excerpt']==f.TC08_ORIGINAL and l['pageNo']==2 and
          l['lineNo']==left['detail']['bodyLineNo']==3 and tags(left['displayText'],'第2页','第3行')
          and inside(left['detail']['bbox'],192,164),[left['displayText'],left['excerpt']])
        expected=('第10页','表4','乙','数量')
        c('回查表 4 乙行数量列，保留 16 原值，光标框位于目标格',
          rhs['excerpt']==right['excerpt']=='16' and rhs['pageNo']==10 and rhs['tableLabel']=='4' and
          (rhs.get('row'),rhs.get('col'))==(2,1) and rhs.get('rowLabel')=='乙' and
          rhs.get('columnLabel')=='数量（台）' and tags(right['displayText'],*expected) and
          inside(right['detail']['bbox'],249,278) and not inside(right['detail']['bbox'],249,245) and
          not inside(right['detail']['bbox'],112,278),[right['displayText'],right['excerpt']])
        line=download(r,row)
        c('导出两端含准确的页行、列名与原句',
          tags(line[3],'第2页','第3行') and line[4]==f.TC08_ORIGINAL and tags(line[5],*expected,'16'),line[3:6])
        if ui:
            proof=ui['initial'][0]
            pair=proof['cards']
            c('清单原文、对照按钮和两张页图的高亮范围均对应同一组冲突',
              len(pair)==2 and pair[0]['excerpt']==f.TC08_ORIGINAL and pair[1]['excerpt']=='16'
              and tags(proof['row'][3],'第2页','第3行') and tags(proof['row'][5],*expected,'16')
              and tags(proof.get('relatedJump'),*expected) and all(
                  inside(physical_marker(v['marker'],595,842),*point)
                  for v,point in zip(pair,[(192,164),(249,278)])),[v['position'] for v in pair])

    def TC09(self):
        r,s=self.r,self.source
        c=self.check
        p=r['pages'][0]
        phrase=f.TC09_RIGHT[2]
        c('单张无文字层的双栏扫描图，按左、右栏顺序读取，保留唯一原句',
          not s['pages'][0]['literalText'] and len(s['pages'][0]['images'])==1 and not p['tables']
          and [clean(l['text']) for l in p['lines']]==[clean(v) for v in f.TC09_LEFT+f.TC09_RIGHT],
          [l['text'] for l in p['lines']])
        c('扫描页所有正文片段均放弃不可靠的精确行号',
          not p['lineNumbersReliable'] and all(l['source']=='ocr' and
          not l.get('lineNumberReliable') and not l.get('bodyLineNo') for l in p['lines']),len(p['lines']))
        hits=matching(r,phrase)
        self.evidence_rows(hits)
        c('在右栏第 2 章识别到一条实际错字疑点',len(hits)==1,[a['id'] for a in hits])
        ui=self.screen()
        if len(hits)!=1:
            return
        row=hits[0]
        src=row['source']
        proof=ends(r,row)[0]
        box=proof['detail']['bbox']
        c('原文、章节、页内识别段落和右栏实测坐标可唯一找回目标句',
          src['excerpt']==proof['excerpt']==phrase and src['pageNo']==1 and
          clean(src['section'])=='第二章记录方法' and src.get('readingParagraph',0)>0
          and proof['isFallback'] and not src.get('lineNo') and not src.get('line') and
          not proof['detail']['lineNo'] and inside(box,350,226) and box['x0']>290,
          [proof['displayText'],box])
        locations=[proof['displayText'],download(r,row)[3]]
        if ui:
            initial=ui['initial'][0]
            card=initial['cards'][0]
            locations.extend([initial['row'][3],card['position']])
            c('实际工作台显示原句，页图标示右栏原始位置',
              card['excerpt']==phrase and inside(physical_marker(card['marker'],595,842),350,226),card['marker'])
        c('回查、工作台和双导出均显示页码、章节、识别段落，未编造行号',
          all(tags(v,'第1页','第二章记录方法',f"第{src.get('readingParagraph')}段") and
              not re.search(r'第\s*\d+\s*行',v) for v in locations),locations)

    def long_review(self):
        r,s=self.r,self.source
        c=self.check
        meta=r['coverage']['modelReview']
        chapters=r['coverage']['chapterReview']
        calls=r['http']
        expected_failure=self.name=='exhausted'
        initial=sorted((v for v in calls if v['attempt']==1),key=lambda x:x['first'])
        c('原始 OOXML 的 7 章超出单批容量，实际请求首轮按原顺序逐字完整覆盖，并限制回查范围',
          len(s['chapters'])==7 and s['chars']>24000 and s['count']>300
          and not r['transportProblems'] and
          [i for a in initial for i in range(a['first'],a['last']+1)]==list(range(1,s['count']+1))
          and sum(a['bodyChars'] for a in initial)==s['chars'] and
          all(a['inputMatches'] and a['model']==MODEL and a['bodyChars']<=12000 and a['contextChars']<=1800
              and len(a['contextIds'])<=8 and a['last']-a['first']<100 for a in calls),
          [s['count'],s['chars'],[[a['first'],a['last']] for a in initial]])
        peak=simultaneous(calls)
        c('线程和纳秒起止记录证明不同分组真实并发，且遵守 3 个工作线程的上限',
          2<=peak<=3 and any(a['threadId']!=b['threadId'] and a['first']!=b['first'] and overlap(a,b)
                              for a in initial for b in initial),peak)
        c('模型计数、并行任务汇总和审计端收到的请求数一致',
          meta['calls']==len(calls)==chapters['semantic']['attempts'] and
          meta['status']==('partial' if expected_failure else 'completed'),meta)
        c('仅向合成传输端提交原文单元，记录实际总时长与进程峰值内存',
          not r['transportProblems'] and r['memory']['peakRssMiB']>0 and
          r['memory']['samples']>=2 and r['reviewSeconds']>0,[r['reviewSeconds'],r['memory']])
        times=[]
        for role in ['text','semantic']:
            group=chapters[role]
            jobs=group['receipts']
            covered={n for job in jobs for n in range(job['start'],job['end']+1)}
            seen=[j for j in r['receipts'] if j['role']==role]
            expected_gaps=1 if role=='semantic' and expected_failure else 0
            c(role+' 同一任务与文档版本分配多组，首中末章均有明确、唯一的代理和输入摘要',
              group['total']==len(jobs)==len({j['agentId'] for j in jobs}) and
              len(jobs)>1 and group['workers']==3 and group['reused']==0 and covered==set(range(1,8))
              and len({j['input'] for j in jobs})==len(jobs) and
              all(len(j['input'])==64 and all(j[k]==r['ids'][k] for k in FIELDS[:3])
                  and j['start']<=j['end'] for j in jobs),
              [[j['agentId'],j['start'],j['end']] for j in jobs])
            c(role+' 检查分组回执、任务持久记录和成功缓存中的身份、状态与尝试次数',
              group['restricted']==expected_gaps and group['completed']==len(jobs)-expected_gaps and
              len(seen)==len(jobs) and group['attempts']==sum(len(j['attempts']) for j in jobs) and
              all(j['attempts'] and 1<=len(j['attempts'])<=3 and j['status']==j['attempts'][-1]['status']
                  and j['agentId']==stored['agentId'] and
                  ((stored.get('identity') and stored['timings'] and stored['status']=='completed'
                    and j['status']=='completed') or
                   (expected_gaps and j['status']=='failed' and not stored['persisted']))
                  for j,stored in zip(jobs,seen)),
              [[j['agentId'],j['status'],len(j['attempts'])] for j in jobs])
            times.extend([v for j in jobs for v in j['attempts']])
        expected_jobs=chapters['semantic']['receipts']
        correspondence=[]
        for first,job in zip(initial,expected_jobs):
            attempts=[v for v in calls if v['first']==first['first']]
            correspondence.append(len(attempts)==len(job['attempts']) and
              all(t['startedNs']<=a['startedNs']<a['finishedNs']<=t['finishedNs']
                  and (a['response']=='HTTP 200')==(t['status']=='completed') for t,a in zip(job['attempts'],attempts)))
        c('每次语义分组记录包含对应独立请求和完整返回时段',
          len(initial)==len(expected_jobs) and all(correspondence),correspondence)
        merge=[e for e in r['calls'] if e['event']!='unit']
        c('等待全部回执后再汇合、去重和固化，只有一次合并',
          [e['event'] for e in merge]==['collect','merge','finalize'] and
          all(a['finishedNs']>=a['startedNs']>0 for a in times) and
          max(a['finishedNs'] for a in times)<=merge[0]['atNs']<=merge[1]['atNs']<=merge[2]['atNs'],merge)
        c('疑点未使流程挂起，自动走完索引、审查、汇总和交付',
          [e['data']['to'] for e in r['events'] if e['eventType']=='status_change']
           ==['indexing','reviewing','aggregating',r['status']],r['status'])
        c('每条主证和对照均能沿原始段落号找回对应 OOXML 引文和本轮固定预览',
          all(v.get('fixed',{}).get('matches') and v['excerpt']==v['reviewExcerpt']
              and v['excerpt']==s['paragraphs'][v['detail']['paragraphNo']-1]
              and v['excerpt'] in v['fixed']['text'] for proof in r['evidence'] for v in proof['ends']),
          [v['detail'].get('paragraphNo') for proof in r['evidence'] for v in proof['ends']])

    def TC29(self):
        self.long_review()
        r,s,code=self.r,self.source,self.name
        c=self.check
        self.evidence_rows(r['rows'])
        c('4 个首轮语义批次均成功，无重复送审或额外重试',
          len(r['http'])==4 and all(v['attempt']==1 and v['response']=='HTTP 200' for v in r['http']),
          [v['first'] for v in r['http']])
        if code=='long-control':
            control=s['paragraphs']
            original=self.inputs['long']['paragraphs']
            c('一致稿只修正错字和末章台数，重审结果为零',
              len(control)==len(original) and
              [(a,b) for a,b in zip(original,control) if a!=b]==[
                  (f.TYPO,f.TYPO.replace('频律','频率')),(f.ENDING,f.OPENING)] and not r['rows'],r['standardIds'])
            return
        x=[a for a in r['rows'] if a['severity']=='Error' and
           {v['excerpt'] for v in [a['source'],*a['related']]}=={f.OPENING,f.ENDING}]
        typo=matching(r,f.TYPO)
        c('清单恰好一条跨章冲突和一条中章错字，逐项匹配没有多行或漏行',
          len(r['rows'])==2 and len(x)==len(typo)==1 and x[0]['id']!=typo[0]['id']
          and len(x[0]['related'])==1,[v['ruleId'] for v in r['rows']])
        if len(x)!=1 or len(typo)!=1:
            return
        c('首章 127 台和末章 119 台合并为同一条 Error，区分两端章节',
          {v['detail']['sectionNo'] for v in ends(r,x[0])}=={1,7} and
          tags(x[0]['reason'],'127','119','有效样本'),x[0]['reason'])
        c('第 4 章的“频律”由本地文字分组实际检出，仅存一份成功回执',
          typo[0]['source']['sectionNo']==4 and typo[0]['category']=='错字'
          and sum(f.TYPO in v.get('quotes',[]) for v in r['receipts'] if v['role']=='text')==1,
          typo[0]['source']['excerpt'])
        if code=='short-abstract':
            last=next(a for a in r['http'] if a['last']==s['count'])
            c('短摘要稿在末批实际取回 U2 原句，语义与本地核对共用一条双端冲突',
              'U2' in last['contextIds'] and len(last['returned'])==1 and
              set(x[0]['directions'])>={'AI04','semantic'},[last['contextIds'],x[0]['directions']])

    def TC30(self):
        self.long_review()
        r,code=self.r,self.name
        c=self.check
        self.evidence_rows(r['rows'])
        expected={'timeout':['timeout','HTTP 200'],'limited':['HTTP 429','HTTP 200'],
                  'exhausted':['timeout']*3}[code]
        retry=[a for a in r['http'] if a['first']==101]
        retries=[e['data'] for e in r['events'] if e['eventType']=='chapter_retry']
        c('只补查首次失败的第二批，载荷与原请求一致，其他分组仅 1 次',
          Counter(a['first'] for a in r['http'])==Counter({1:1,101:len(expected),201:1,301:1}) and
          [a['response'] for a in retry]==expected and len({a['bodySha256'] for a in retry})==1
          and [a['attempt'] for a in retry]==list(range(1,len(expected)+1)) and
          retries==[{'agentId':'semantic-00002','attempt':i} for i in range(1,len(expected))],
          [[v['first'],v['last'],v['attempt'],v['response']] for v in r['http']])
        missing=matching(r,f.PROMISE[0])
        c('U200 承诺三方面，U201–U202 只有两项，跨批承诺缺项只报一条 Warning',
          len(missing)==1 and missing[0]['severity']=='Warning' and missing[0]['category']=='疑似遗漏' and
          [a['excerpt'] for a in missing[0]['related']]==f.PROMISE[1:] and
          [v['detail']['paragraphNo'] for v in ends(r,missing[0])]==[200,201,202] and
          len(missing[0]['checkedScope'])>=3,[v['reason'] for v in missing])
        expected_clues=list(f.CLUES)
        if code=='exhausted':
            expected_clues.pop(1)
            c('持续超时共尝试 3 次，清单明确标注第 2 批受限，其余结果正常保留',
              tags(r['note'],'第2批','超时') and r['coverage']['modelReview']['status']=='partial',r['note'])
        else:
            delayed=next(a for a in r['http'] if a['first']==1)
            finished=[e['data']['agentId'] for e in r['events'] if e['eventType']=='chapter_complete'
                      and e['data']['agentId'].startswith('semantic')]
            c('首批等待第二批重试后最后返回，流程保留迟到组且不重复投递',
              delayed.get('waitedForRetry') and delayed['response']=='HTTP 200'
              and delayed['startedNs']<retry[0]['finishedNs']<retry[-1]['finishedNs']<delayed['finishedNs']
              and finished[-1]=='semantic-00001',finished)
            c('完成后重放、旧版本迟到与过期回执均未改变原任务、进度、清单或执行结果',
              len(r['lateReceipts'])==3 and all(v['unchanged'] and v['response'] in ('duplicate','expired')
                                              for v in r['lateReceipts']),r['lateReceipts'])
        all_targets=Counter([*expected_clues,f.PROMISE[0]])
        delivered=Counter(v['source']['excerpt'] for v in r['rows'])
        responses=Counter(v['source']['quote'] for a in r['http'] for v in a['returned'])
        saved=Counter(t for receipt in r['receipts'] if receipt['role']=='semantic' for t in receipt.get('quotes',[]))
        c('逐批对照成功回执和最终清单，真实缺项及各批独有线索各占一行，失败组无伪造结果',
          all_targets==delivered and responses==saved==Counter(expected_clues) and
          all(r['severity']=='Warning' for r in r['rows']),dict(delivered))

    def summary(self,code):
        observations=self.data['rounds'][0]['observations']
        if code=='TC05':
            trend=next((v['severity'] for v in observations['vector']['rows'] if '回升' in v['reason']),'未判定')
            return (f'3 页顺序及原图像素匹配，表 1、表 2 的 30 个单元格均可回查。'
                    f'位图六个折点可核，矢量图 3 至 4 月回升显示为 {trend}。关闭 Vision 后明确提示图 1 受限。')
        if code=='TC06':
            n=observations['overlay']['coverage']['ocrDetails'][0]['droppedDuplicates']
            return (f'全扫描页 1–3、混排页 2 均能回查表 1 合计 84 和含 18/24 的抽检句。'
                    f'附有同坐标文字层的扫描页去除 {n} 处重复，工作台两处原页高亮准确。')
        if code=='TC07':
            return ('正文在固定预览第 1 页第 2 行，脚注在第 3 页第 22 行。跨页 54 行明细、两种窗口宽度、'
                    '重开及双导出一致。缺页、损坏、错版时回退至原句并提示。')
        if code=='TC08':
            others=len(observations['pair-control']['rows'])
            return (f'18 台与 16 台的冲突只列 1 条 Error，原文第 2 页第 3 行，对照第 10 页表 4 乙行数量列。'
                    f'一致稿目标冲突为零，两稿共有 {others} 条独立提示。')
        if code=='TC09':
            pos=observations['columns']['evidence'][0]['ends'][0]['displayText']
            return (f'双栏按左右顺序读取，右栏“采集频律为每小时一次。”唯一命中。{pos}，回看及双导出均无精确行号。')
        if code=='TC29':
            r=observations['long']
            return (f"7 章 {self.inputs['long']['chars']:,} 字，文字分 {r['coverage']['chapterReview']['text']['total']} 组、"
                    f"语义分 4 批，实测最多 {simultaneous(r['http'])} 批重叠。127 与 119 台冲突和中章错字各 1 行。"
                    "短摘要稿合并语义与规则发现，一致稿零行。")
        return ('首批迟到，第二批先超时后成功。4 批共 5 次请求，最终 4 条独有线索与 1 条跨批漏项各保留一次。'
                '429 限流后恢复，持续超时 3 次后标明缺口，另 4 条保留。')

    def case(self,code):
        self.checks=[]
        self.blockers=[]
        self.hits={}
        names=SAMPLES[code]
        digests={}
        for self.round in self.data['rounds']:
            self.trial=self.round['round']
            for self.name in names:
                self.r=self.round['observations'][self.name]
                self.source=self.inputs[self.r['input']]
                if self.r.get('blocked'):
                    self.blockers.append(self.name+' '+self.r['blocked'])
                    continue
                try:
                    if self.shared():
                        getattr(self,code)()
                except (IndexError,KeyError,TypeError,ValueError,StopIteration,AttributeError) as exc:
                    self.check('可获得本用例规定的全部数据和证据',False,
                               f'证据缺失或格式有差异，{type(exc).__name__} {str(exc)[:120]}')
                if self.trial==1:
                    digests[self.name]=self.r['semanticSha256']
                else:
                    self.check('各轮使用新任务和新版本，语义内容、回查位置及数量与首轮一致',
                              self.r['semanticSha256']==digests.get(self.name)
                              and all(len({trial['observations'][self.name].get('ids',{}).get(key)
                                           for trial in self.data['rounds']})==self.data['repeats']
                                      for key in FIELDS),self.r['semanticSha256'])
        if not self.data['stableSource']:
            self.blockers.append('采证期间文件摘要发生变化，需固定版本后复测。')
        if self.data['denied']:
            self.blockers.append('发现离线审计拦截事件，需复核执行范围。')
        failed=[v for v in self.checks if not v['pass']]
        status='失败' if failed else '阻塞' if self.blockers else '通过'
        if failed:
            note='。'.join(dict.fromkeys(v['sample']+' 未满足“'+v['criterion']+'”' for v in failed))[:400]
        elif self.blockers:
            note='。'.join(dict.fromkeys(self.blockers))[:400]
        else:
            note=self.summary(code)
        return {'id':code,'status':status,'observed':note,'evidence':self.report+'#'+code,
                'details':{'specification':self.specs[code],'samples':names,'matchedRows':self.hits,
                           'checks':self.checks,'blockers':list(dict.fromkeys(self.blockers))}}

    def evaluate(self):
        return [self.case(code) for code in SAMPLES]
