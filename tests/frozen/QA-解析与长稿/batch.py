"""Repeatable collection for QA03, TC29 and TC30. No pass/fail decisions in this module."""
from contextlib import redirect_stderr
from datetime import datetime
import io
import json
from pathlib import Path
import platform
import tempfile
import time
from importlib.metadata import version, PackageNotFoundError

import safety
from safety import HERE, ROOT, PRODUCT, OUTPUT
import fixtures
from inspect_inputs import sources, digest, pick, exports, relative
from observe import run_one, ALIASES, IDENTITY, now, safe_error
from transport import stable
import ui_probe
from server.snapshot import SnapshotService
from server import __version__ as app_version

SPEC_NAMES=('用例明细.md','测试计划.md','需求基线.md','独立验收方案.md','接口与联调契约.md')
SCENARIOS=('native','vector','vector-control','unavailable','full','mix','overlay','word','pair',
           'pair-control','columns','long','long-control','short-abstract','timeout','limited','exhausted')


def fingerprint():
    material=[*sorted((PRODUCT/'server').rglob('*.py')),PRODUCT/'requirements.txt',
              *sorted((PRODUCT/'frontend').glob('*')),*sorted((ROOT/'scripts/ocr').glob('*.swift')),
              PRODUCT/'server/PapercheckOCR',ROOT/'文档自查.app/Contents/MacOS/PapercheckOCR']
    return {str(p.relative_to(ROOT)):digest(p) for p in material if p.is_file()}


def qa_fingerprint():
    files=[*sorted(HERE.glob('*.py')),*sorted(HERE.glob('*.mjs'))]
    return {f.name:digest(f) for f in files}


def same_finding(a):
    return {k:a.get(k) for k in ('id','severity','minTier','category','ruleId','reason','directions','source','related')}


def browser_checks(paths,work,dest,retain):
    # The application logs HTTP status codes only. Store the paths and identity fields
    # observed by the independent browser instead of capturing any server environment.
    before={k:digest(paths[k]) for k in ('word','pair','columns','mix')}
    with redirect_stderr(io.StringIO()):
        ui,store=ui_probe.run(paths,work,dest,retain)
    snapshots=SnapshotService(store)
    tasks=[t for p in store.list_projects() for t in snapshots.load_tasks(p['projectId'])]
    ui['jobs']=len(tasks)
    for code,entry in ui['cases'].items():
        name=paths[code].name
        found=[t for t in tasks if t['originalName']==name]
        entry['jobs']=len(found)
        entry['screens']=[{'path':relative(dest/img),'sha256':digest(dest/img)} for img in entry['screens']]
        entry['requests']=ui['requests'][entry['from']:entry['to']]
        if len(found)!=1:
            continue
        t=found[0]
        entry.update(ids=pick(t,*IDENTITY),status=t['status'],model=t['coverage'].get('modelReview'),
                     original=before[code],snapshot=digest(Path(t['snapshotPath'])),after=digest(paths[code]),
                     rows=[same_finding(f) for f in t['findings']])
        if entry.get('downloads'):
            entry['exports']=exports([dest/n for n in entry['downloads']])
    del ui['requests']
    return ui


def pdf_package():
    """Report the distribution installed in the current desktop or development runtime."""
    try:
        return {"pymupdf-lite": version("pymupdf-lite")}
    except PackageNotFoundError:
        return {"PyMuPDF": version("PyMuPDF")}


def runtime():
    return {'os':platform.system(),'macOS':platform.mac_ver()[0],'arch':platform.machine(),
            'python':platform.python_version(),'appVersion':app_version,'ocr':'macOS Vision',
            'model':'进程内合成响应，正文上限 12,000 字或 100 单元，回查上下文 1,800 字或 8 单元',
            'workers':3,'font':'PDF 内建 China-S 及仓库照明 A 稿原字体，DOCX 使用应用固定预览',
            **pdf_package(), **{lib:version(lib) for lib in ('python-docx','openpyxl','numpy','psutil')}}


def collect(build,repeats,dest):
    data={'build':build,'suite':'QA-解析与长稿','startedAt':now(),'repeats':repeats,
          'runtime':runtime(),'sourceSha256':fingerprint(),'probeSha256':qa_fingerprint(),
          'specSha256':{n:digest(ROOT/'docs/v1'/n) for n in SPEC_NAMES},'rounds':[]}
    began=time.monotonic()
    with tempfile.TemporaryDirectory(prefix='.qa-run-',dir=OUTPUT) as scratch:
        temp=Path(scratch)
        paths=fixtures.generate(temp/'inputs')
        data['inputs']=sources(paths,OUTPUT/'样本')
        for trial in range(1,repeats+1):
            work=temp/f'round-{trial}'
            output=dest/f'第{trial}轮'
            this={'round':trial,'startedAt':now(),'observations':{}}
            for name in SCENARIOS:
                code=ALIASES.get(name,name)
                try:
                    rec=run_one(name,paths[code],data['inputs'][code],work,output/'服务导出')
                    rec['semanticSha256']=stable({
                        'status':rec['status'],'rows':[same_finding(a) for a in rec['rows']],
                        'note':rec['note'],'model':rec['coverage'].get('modelReview'),
                        'positions':[[[v.get('displayText'),v.get('excerpt')] for v in proof['ends']]
                                     for proof in rec['evidence']],
                    })
                except Exception as exc:
                    rec={'blocked':safe_error(exc),'status':'阻塞','rows':[]}
                rec['input']=code
                this['observations'][name]=rec
                print(trial,name,rec['status'],len(rec['rows']),rec.get('blocked',''),
                      rec.get('reviewSeconds','-'),flush=True)
            try:
                this['browser']=browser_checks(paths,work,output/'浏览器',trial==1)
            except Exception as exc:
                this['browser']={'blocked':safe_error(exc),'cases':{}}
            ui=this['browser']
            print(trial,'ui',ui.get('version'),ui.get('jobs'),ui.get('blocked',''),
                  [n for n,r in ui.get('cases',{}).items() if r.get('error')],flush=True)
            this['executedAt']=now()
            data['rounds'].append(this)
    changed=[]
    for part,end in [('sourceSha256',fingerprint()),('probeSha256',qa_fingerprint()),
                     ('specSha256',{n:digest(ROOT/'docs/v1'/n) for n in SPEC_NAMES})]:
        before=data[part]
        changed.extend(k for k in sorted(set(before)|set(end)) if before.get(k)!=end.get(k))
    for source in data['inputs'].values():
        if digest(OUTPUT/source['path'])!=source['sha256']:
            changed.append(source['path'])
    data.update(executedAt=now(),elapsedSeconds=round(time.monotonic()-began,3),
                changedDuringRun=changed,stableSource=not changed,denied=dict(safety.DENIED),
                localListeners=list(safety.BINDINGS))
    return data


if __name__=='__main__':
    # Development-stage diagnostic only. It never writes release conclusions.
    dest=OUTPUT/'先导'/('batch-'+datetime.now().strftime('%Y%m%d-%H%M%S'))
    dest.mkdir(parents=True)
    data=collect('V1-RC01 先导',1,dest)
    (dest/'raw.json').write_text(json.dumps(data,ensure_ascii=False,indent=1),encoding='utf-8')
    print(relative(dest),data['changedDuringRun'],data['denied'])
