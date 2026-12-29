"""Execute real product tasks, independently reopen artifacts and record raw evidence."""
from contextlib import contextmanager, nullcontext
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
from unittest.mock import patch

import safety
import fixtures as f
from inspect_inputs import digest, exports, pick, pixels, relative
from transport import SyntheticTransport, stable

import psutil
import pymupdf as mu
from server.ai.pipeline import ReviewPipeline
from server.browser import evidence, preview_path
from server.exporter import export_to_docx, export_to_xlsx
from server.locator import LocatorQuery, load_locator_index
from server.models import ApiError
from server.orchestrator import Orchestrator
from server.results import ResultService
from server.snapshot import SnapshotService
from server.store import Store

LONG=('long','long-control','short-abstract','timeout','limited','exhausted')
ALIASES={'unavailable':'native','limited':'timeout','exhausted':'timeout'}
IDENTITY=('projectId','taskId','documentVersion','resultId')
COVERAGE=('totalPageCount','fixedPreviewPageCount','readablePageCount','ocrPageCount','ocrDetails',
          'restrictedPages','totalUnits','completedUnits','failedUnits','restrictedUnits',
          'chapterReview','modelReview','unverifiedEvidence')


def now():
    return datetime.now().astimezone().isoformat(timespec='seconds')


def safe_error(error):
    text=str(error).replace(str(safety.ROOT),'[项目]')
    text=re.sub(r'/(?:Users|private|var|tmp)/[^\s]+','[临时目录]',text)
    return type(error).__name__+' '+text[:185]


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


@contextmanager
def observe_merges():
    """Inspect call times without replacing the orchestrator, scorer or result service."""
    calls=[]
    watched={Orchestrator._run_check_unit.__code__:'unit',
             Orchestrator._phase_aggregating.__code__:'collect',
             ReviewPipeline.aggregate.__code__:'merge',
             ResultService.finalize.__code__:'finalize'}
    prior=sys.getprofile()
    def record(frame,event,arg):
        if event=='call' and (op:=watched.get(frame.f_code)):
            row={'event':op,'atNs':time.time_ns()}
            if op=='unit':
                row['unit']=frame.f_locals['unit']['unitId']
            calls.append(row)
    sys.setprofile(record)
    try:
        yield calls
    finally:
        sys.setprofile(prior)


@contextmanager
def sample_memory():
    process=psutil.Process()
    readings=[process.memory_info().rss]
    done=threading.Event()
    def collect():
        while not done.wait(.02):
            readings.append(process.memory_info().rss)
    sampler=threading.Thread(target=collect,name='qa-rss',daemon=True)
    values={}
    sampler.start()
    try:
        yield values
    finally:
        done.set()
        sampler.join(3)
        readings.append(process.memory_info().rss)
        values.update(startRssMiB=round(readings[0]/1048576,2),
                      peakRssMiB=round(max(readings)/1048576,2),samples=len(readings),intervalMs=20)


def evidence_query(t,row):
    return {**{k:[t[k]] for k in IDENTITY},'findingId':[row['id']]}


def proofs(store,task):
    service=ResultService(store)
    output=[]
    for row in task['findings']:
        evidence_args=evidence_query(task,row)
        resolved=evidence(store,service,task['taskId'],evidence_args)
        entry={'id':row['id'],'ruleId':row['ruleId'],'sameIds':all(resolved[k]==task[k] for k in IDENTITY),
               'ends':[]}
        for ref in [resolved['source'],*resolved.get('related',[])]:
            if ref.get('previewDpi'):
                img=preview_path(store,resolved,ref['locationId'])
                ref['imageSha256']=digest(img)
            if page:=ref.pop('reviewPage',None):
                point=ref['detail']['preview']
                ref['fixed']={'page':page['page'],'line':point['line'],'matches':page.get('version')==task['documentVersion'],
                              'text':page['lines'][point['line']-1]['text'],'pageHash':stable(page)}
            entry['ends'].append(ref)
        output.append(entry)
    return output


def wrong_identity(store,task):
    """Check stale versions and an unrelated location using the actual evidence endpoint."""
    if not task['findings']:
        return []
    service=ResultService(store)
    out=[]
    for key,value in [('documentVersion','dv-qa-stale'),('resultId','result-qa-stale'),('locationId','loc-pdf-qa-missing')]:
        q=evidence_query(task,task['findings'][0])
        q[key]=[value]
        try:
            evidence(store,service,task['taskId'],q)
            out.append({'field':key,'rejected':False})
        except ApiError as error:
            out.append({'field':key,'rejected':True,'reason':str(error.code)})
    return out


def impair_preview(store,task,folder):
    """Temporarily damage only the QA store's derived page, then restore the exact bytes."""
    service=ResultService(store)
    target=folder/'review-layout/1.json'
    backup=target.with_name('qa-backup')
    desired=read(target)
    original=digest(target)
    q=evidence_query(task,task['findings'][0])
    outcomes=[]
    target.rename(backup)
    try:
        for name,data in [('missing',None),('bad-json','{'),
                          ('other-version',json.dumps({**desired,'version':'dv-qa-outdated'}))]:
            if data is not None:
                target.write_text(data,encoding='utf-8')
            try:
                ref=evidence(store,service,task['taskId'],q)['source']
                outcomes.append({'fault':name,'pageReturned':'reviewPage' in ref,
                                 **pick(ref,'found','displayText','excerpt','isFallback','previewWarning','detail')})
            except Exception as exc:
                outcomes.append({'fault':name,'error':safe_error(exc)})
    finally:
        backup.replace(target)
    return {'outcomes':outcomes,'restored':digest(target)==original}


def pdf_pages(store,task,index):
    pages=[]
    for p in index['pages']:
        page=pick(p,'pageNo','status','lineNumbersReliable','ocr','figures','restrictedAreas')
        image=store.cache_dir(task['projectId'])/p['pageImagePath']
        if image.is_file() and image.resolve().is_relative_to(store.root):
            pix=mu.Pixmap(str(image))
            page['render']={'px':[pix.width,pix.height],'pixels':pixels(pix),'sha256':digest(image)}
        page['tables']=[pick(t,'rows','cols','tableNo','tableLabel','caption','source','data','bbox') for t in p['tables']]
        page['lines']=[pick(l,'lineNo','bodyLineNo','lineNumberReliable','text','zone','source','bbox') for l in p['textLines']]
        pages.append(page)
    return pages


def table_anchors(query,task,index):
    """Verify every cell against its physical page and literal cell value."""
    checks=[]
    version=task['documentVersion']
    for p in index['pages']:
        for t in p.get('tables',[]):
            check={'pageNo':p['pageNo'],'tableNo':t['tableNo'],'tableLabel':t.get('tableLabel'),
                   'cells':0,'problems':[]}
            groups={}
            for a in query.index.units:
                if a.kind=='table_cell' and a.pageNo==p['pageNo'] and a.tableNo==t['tableNo']:
                    groups.setdefault((a.row,a.col),[]).append(a.locationId)
            for i,row in enumerate(t['data']):
                for j,value in enumerate(row):
                    check['cells']+=1
                    candidates=groups.get((i,j),[])
                    if len(candidates)!=1:
                        check['problems'].append([i,j,'锚点数量',len(candidates)])
                        continue
                    loc=query.locate(candidates[0])
                    ref=loc.detail or {}
                    if not (loc.found and loc.documentVersion==version and loc.excerpt==value
                            and ref.get('pageNo')==p['pageNo'] and ref.get('row')==i and ref.get('col')==j
                            and ref.get('tableLabel')==t.get('tableLabel')
                            and ref.get('bbox')==t['cellBboxes'][i][j] and ref.get('bbox')):
                        check['problems'].append([i,j,loc.displayText,loc.excerpt])
            checks.append(check)
    return checks


def word_preview(query,folder,task,index):
    directory=folder/'review-layout'
    info=read(directory/'index.json')
    pages=[read(directory/f'{n}.json') for n in range(1,info['count']+1)]
    failures=[]
    checked=0
    for loc in query.index.units:
        if loc.kind!='table_cell':
            continue
        checked+=1
        item=query.locate(loc.locationId)
        place=item.detail.get('preview') or {}
        if not item.found or not place or not 1<=place['page']<=len(pages):
            failures.append(loc.locationId)
            continue
        line=pages[place['page']-1]['lines'][place['line']-1]
        values=[part.strip() for part in line['text'].split('│')]
        if not (line['row']==loc.row+1 and len(values)>loc.col and values[loc.col]==item.excerpt):
            failures.append(loc.locationId)
    return {'pages':pages,'matched':info['version']==task['documentVersion'] and info['hash']==task['sourceSha256'],
            'notes':index['footnotes'],'tableCells':checked,'errors':failures}


def receipt_files(folder,chapter_review):
    files=[]
    for role,series in chapter_review.items():
        for record in series['receipts']:
            path=folder/'agent-receipts'/(record['agentId']+'.json')
            track={'agentId':record['agentId'],'role':role,'persisted':path.is_file()}
            if path.is_file():
                item=read(path)
                tag=pick(record,'projectId','taskId','documentVersion','agentId','input','start','end')
                track.update(sha256=digest(path),identity=tag==item['tag'],
                             timings=item['attempts']==record['attempts'],status=item['result']['status'],
                             quotes=[v['source']['excerpt'] for v in item['result'].get('findings',[])])
            files.append(track)
    return files


def duplicate_receipts(store,task):
    pid,tid=task['projectId'],task['taskId']
    receipt=next(e for e in task['executions'] if e['unitId']=='semantic')['result']
    runner=Orchestrator(store)
    out=[]
    for name,unit,body in [('duplicate','semantic',receipt),
                          ('old-version','semantic',{**receipt,'documentVersion':'dv-qa-other'}),
                          ('unknown','qa-stale-unit',{'documentVersion':'dv-qa-other'})]:
        response=runner.submit_receipt(pid,tid,unit,body)
        latest=SnapshotService(Store(store.root)).get_task(pid,tid)
        equal=all(latest.get(k)==task.get(k) for k in (*IDENTITY,'executions','findings','coverage','events'))
        out.append({'type':name,'response':response['receiptType'],'unchanged':equal})
    return out


def run_one(code,path,source,work,dest):
    """Use isolated projects. Keep the actual review and all file mutations outside the source tree."""
    started=time.monotonic()
    store=Store(work/code)
    snapshots=SnapshotService(store)
    pid=snapshots.create_project(name='解析与长稿合成验收')['projectId']
    before=digest(path)
    mtime=path.stat().st_mtime_ns
    transport=SyntheticTransport(code,source.get('paragraphs',[])) if code in LONG else None
    config=transport.activate() if transport else nullcontext('rules-only')
    vision=(patch.dict(os.environ,{'PAPERCHECK_OCR_HELPER':str(work/'missing-ocr-helper')})
            if code=='unavailable' else nullcontext())
    with config as config_id,vision:
        created_task,created=snapshots.create_review(pid,'qa-case-'+code,str(path),config_id)
        tid=created_task['taskId']
        start=now()
        runner=Orchestrator(store,ResultService(store))
        run_error=''
        with (sample_memory() if transport else nullcontext({})) as memory, observe_merges() as clocks:
            try:
                runner.start_review(pid,tid)
            except Exception as exc:
                run_error=safe_error(exc)
        review_seconds=round(time.monotonic()-started,4)
        call_count=len(transport.calls) if transport else 0
        task=snapshots.get_task(pid,tid)
        root=store.cache_dir(pid)/task['documentVersion']
        snap=Path(task['snapshotPath'])
        result={'startedAt':start,'ids':pick(task,*IDENTITY),'created':created,'status':task['status'],
                'sourceBefore':before,'sourceTask':task['sourceSha256'],'snapshot':digest(snap),
                'readOnly':not bool(snap.stat().st_mode&0o222),'reviewSeconds':review_seconds,
                'memory':memory,'runError':run_error,'calls':clocks,
                'events':[pick(e,'sequence','eventType','timestamp','data') for e in task.get('events',[])],
                'coverage':pick(task['coverage'],*COVERAGE),'note':task.get('restrictedNote',''),
                'executions':[pick(e,'unitId','attempt','documentVersion','taskId','status') for e in task.get('executions',[])],
                'rows':task.get('findings',[]),'evidence':[],'problems':[]}
        if transport:
            result['http']=transport.calls
            result['transportProblems']=transport.issues
            result['receipts']=receipt_files(root,task['coverage'].get('chapterReview',{}))
        if not task.get('resultId'):
            result['problems'].append('任务未固化结果')
            return result
        rid=task['resultId']
        files=sorted(store.results_dir(pid).glob('*.json'))
        result['savedResults']=[p.stem for p in files]
        original_hash=digest(store.results_dir(pid)/(rid+'.json'))
        raw=read(root/'parse-index.json')
        result['indexMatches']=(raw['snapshotSha256']==before and raw['documentVersion']==task['documentVersion']
                                and raw['taskId']==tid)
        locator=load_locator_index(store,pid,task['documentVersion'])
        result['locatorMatches']=(locator.documentVersion==task['documentVersion'] and locator.snapshotSha256==before
                                  and locator.taskId==tid)
        query=LocatorQuery(locator)
        if task['format']=='pdf':
            result['pages']=pdf_pages(store,task,raw)
            result['tableAnchors']=table_anchors(query,task,raw)
        if code=='word':
            result['layout']=word_preview(query,root,task,raw)
        key_files=[root/'parse-index.json',root/'locator-index.json',*sorted((root/'review-layout').glob('*.json'))]
        files_before={p.name:digest(p) for p in key_files}
        first=proofs(store,task)
        reopened=Store(store.root)
        restored=SnapshotService(reopened).get_task(pid,tid)
        results=ResultService(reopened)
        saved=results.reload(pid,rid)
        view=results.query(pid,tid,rid,'standard')
        result['standardIds']=[r['id'] for r in view['findings']]
        result['savedMatches']=(all(all(r[k]==task[k] for k in IDENTITY) for r in [restored,saved,view])
                                 and saved['findings']==task['findings']==restored['findings']
                                 and saved['status']==task['status'])
        result['evidence']=proofs(reopened,restored)
        result['sameAfterReopen']=first==result['evidence']
        result['rejected']=wrong_identity(reopened,restored)
        if code in ('timeout','limited'):
            result['lateReceipts']=duplicate_receipts(reopened,restored)
        if code in ('word','pair','columns','mix'):
            dest.mkdir(exist_ok=True,parents=True)
            export_paths=[dest/f'{code}.{ext}' for ext in ('xlsx','docx')]
            for export,file in zip((export_to_xlsx,export_to_docx),export_paths):
                export(reopened,pid,tid,rid,'standard',file)
            result['exports']=exports(export_paths)
        if code=='word':
            result['fallback']=impair_preview(reopened,restored,root)
        result['sameFiles']=files_before=={p.name:digest(p) for p in key_files}
        result['resultUnchanged']=digest(reopened.results_dir(pid)/(rid+'.json'))==original_hash
        result['extraRequests']=(len(transport.calls) if transport else 0)-call_count
        result['sourceAfter']=digest(path)
        result['sameMtime']=mtime==path.stat().st_mtime_ns
        result['elapsedSeconds']=round(time.monotonic()-started,4)
        return result
