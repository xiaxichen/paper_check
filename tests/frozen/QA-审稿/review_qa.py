"""Offline independent acceptance for V1 QA04/QA09. Run with the project venv and -B."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime
from hashlib import sha256
from importlib.metadata import version, PackageNotFoundError
import json
import os
from pathlib import Path
import platform
import re
import sys
import tempfile
import time
from xml.etree import ElementTree as ET
from zipfile import ZipFile

SCRIPTS = Path(__file__).resolve().parent
ROOT = next(p for p in SCRIPTS.parents if (p / 'papercheck/server').is_dir())
PRODUCT = ROOT / 'papercheck'
HERE = ROOT / '验收记录' / '独立复验' / SCRIPTS.name
DIRECTIONS = ('AI02', 'AI03', 'AI04', 'AI05', 'AI06', 'AI10', 'AI11', 'AI12', 'AI13')
TIERS = ('relaxed', 'standard', 'strict')
IDS = [*range(10, 29), 31, 32, *range(48, 57)]
DENIED = Counter()
NETWORK = {
    'socket.connect', 'socket.gethostbyname', 'socket.gethostbyaddr', 'socket.getaddrinfo',
    'socket.bind', 'socket.sendto', 'socket.sendmsg', 'socket.getnameinfo',
}


def offline_guard(event, args):
    if event in NETWORK:
        DENIED['network'] += 1
        raise PermissionError('Network disabled in the QA runner')
    if event == 'open' and args and isinstance(args[0], (str, bytes)):
        p = os.path.abspath(os.fsdecode(args[0]))
        if (p.startswith(str(PRODUCT / 'data') + os.sep)
                or '/.ssh/' in p or '/.aws/' in p or '/.env' in p):
            DENIED['privateFile'] += 1
            raise PermissionError('Private file access disabled in the QA runner')


sys.dont_write_bytecode = True
sys.addaudithook(offline_guard)
sys.path.insert(0, str(PRODUCT))

import pymupdf as mu
import samples
import score
from server.ai.pipeline import ReviewPipeline
from server.exporter import export_to_docx, export_to_xlsx
from server.locator import LocatorQuery, load_locator_index
from server.orchestrator import Orchestrator
from server.results import ResultService
from server.snapshot import SnapshotService
from server.store import Store


def pdf_package():
    """Report the distribution installed in the current desktop or development runtime."""
    try:
        return {"pymupdf-lite": version("pymupdf-lite")}
    except PackageNotFoundError:
        return {"PyMuPDF": version("PyMuPDF")}


def timestamp():
    return datetime.now().astimezone().isoformat(timespec='seconds')


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def stable_hash(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def fingerprint():
    files = [*sorted((PRODUCT/'server').rglob('*.py')), PRODUCT/'requirements.txt']
    files += [*sorted((ROOT/'scripts/ocr').glob('*.swift')), ROOT/'文档自查.app/Contents/MacOS/PapercheckOCR',
              PRODUCT/'server/PapercheckOCR']
    result = {str(p.relative_to(ROOT)): digest(p) for p in files if p.is_file()}
    if os.getenv('PAPERCHECK_OCR_HELPER'):
        result['PAPERCHECK_OCR_HELPER'] = digest(Path(os.environ['PAPERCHECK_OCR_HELPER']))
    return result


def clean(s):
    return re.sub(r'\s+', '', str(s or ''))


def safe_message(error):
    s = str(error).replace(str(ROOT), '[项目]')
    s = re.sub(r'/(?:Users|private|var|tmp)/[^\s’”]+', '[本地路径]', s)
    return f'{type(error).__name__} {s[:240]}'


def specifications():
    specs = {}
    for line in (ROOT/'docs/v1/用例明细.md').read_text(encoding='utf-8').splitlines():
        if not re.match(r'^\| TC\d{2} \|', line):
            continue
        fields = [x.strip() for x in line.strip('|').split('|')]
        n = int(fields[0][2:])
        if n in IDS:
            specs[n] = dict(zip(('id', 'requirement', 'priority', 'scenario', 'input', 'operation', 'expected'), fields))
    if sorted(specs) != IDS:
        raise ValueError('用例清单与本套负责的 30 项不一致')
    return specs


@contextmanager
def trace_calls():
    """Count core calls independently of persisted completion records."""
    seen = []
    watched = {
        Orchestrator._run_check_unit.__code__: 'unit',
        ReviewPipeline.run.__code__: 'rule',
        ResultService.finalize.__code__: 'finalize',
    }
    previous = sys.getprofile()

    def trace(frame, event, value):
        if event == 'call' and (op := watched.get(frame.f_code)):
            local = frame.f_locals
            target = local['unit']['unitId'] if op == 'unit' else local.get('direction', '-')
            seen.append((op, target))

    sys.setprofile(trace)
    try:
        yield seen
    finally:
        sys.setprofile(previous)


class OppositeEvidence(Orchestrator):
    """TC32 only. Keep both real candidates. Swap the order of AI06's existing pair."""
    reversed_pairs = 0

    def _run_check_unit(self, task, unit):
        result = super()._run_check_unit(task, unit)
        if unit['unitId'] == 'AI06':
            result = deepcopy(result)
            for candidate in result.get('findings', []):
                if (candidate.get('ruleId') == 'AI06-CROSS-CHAPTER-SUMMARY'
                        and len(candidate['related']) == 1):
                    candidate['source'], candidate['related'][0] = candidate['related'][0], candidate['source']
                    self.reversed_pairs += 1
        return result


W = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
X = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'


def word_text(element):
    return '\n'.join(''.join(t.text or '' for t in paragraph.iter(W+'t'))
                     for paragraph in element.iter(W+'p'))


def read_input(path):
    """Read independent source text through OOXML and physical PDF content streams."""
    if path.suffix == '.pdf':
        with mu.open(path) as doc:
            # Count the printed lines above each first table, excluding running heads and folios.
            # The manually checked cells use the printed grid on page 2, independent of parse-index.
            check = {}
            if path.name.startswith('园区照明跟踪报告-'):
                check['printedLines'] = [
                    [b[4].strip() for b in sorted(page.get_text('blocks'),key=lambda b:b[1])
                     if 60 < b[1] < limit] for page,limit in [(doc[0],760),(doc[1],250)]]
                check['printedTable1'] = [
                    [clean(doc[1].get_text(clip=mu.Rect(x0,281+29*i,x1,310+29*i)))
                     for x0,x1 in [(46,225),(225,398),(398,550)]] for i in range(5)]
            return {
                **check,
                'format': 'pdf',
                'pages': [page.get_text().strip() for page in doc],
                'images': [[(im['width'], im['height']) for im in page.get_image_info()] for page in doc],
                'imageRects': [[im['bbox'] for im in page.get_image_info()] for page in doc],
                'imagePixels': [[sha256(mu.Pixmap(doc, img[0]).samples).hexdigest()
                                 for img in page.get_images() if img[0]] for page in doc],
                'drawings': [len(page.get_drawings()) for page in doc],
            }
    with ZipFile(path) as z:
        root = ET.fromstring(z.read('word/document.xml'))
        notes = word_text(ET.fromstring(z.read('word/footnotes.xml'))) if 'word/footnotes.xml' in z.namelist() else ''
        tables = [
            [[word_text(cell) for cell in row.findall(W+'tc')] for row in tab.findall(W+'tr')]
            for tab in root.iter(W+'tbl')
        ]
        return {
            'format': 'docx',
            'paragraphs': [word_text(p) for p in root.find(W+'body').findall(W+'p')],
            'tables': tables, 'footnotes': notes.strip(),
            'images': [sha256(z.read(n)).hexdigest() for n in z.namelist() if n.startswith('word/media/')],
        }


def validate_source(source, ref, raw, name):
    """Test actual location and excerpt against the input, separately from product validation."""
    quote = clean(source.get('excerpt'))
    located = clean(ref.excerpt)
    detail = ref.detail or {}
    table_no = source.get('tableNo') or detail.get('tableNo')
    if raw['format'] == 'pdf':
        page = source.get('pageNo') or detail.get('pageNo') or 0
        body = clean(raw['pages'][page-1]) if 1 <= page <= len(raw['pages']) else ''
    elif table_no and table_no <= len(raw['tables']):
        table = raw['tables'][table_no-1]
        row, col = detail.get('row'), detail.get('col')
        body = clean(''.join(table[row])) if isinstance(row, int) and 0 <= row < len(table) else ''
        if not (body and isinstance(col, int) and 0 <= col < len(table[row])
                and located == clean(table[row][col])):
            return False, 'Word 原表格与单元格锚点不匹配'
    elif source.get('footnoteNo'):
        body = clean(raw['footnotes'])
    else:
        paragraph = detail.get('paragraphNo') or source.get('paragraphNo') or 0
        if 1 <= paragraph <= len(raw['paragraphs']) and not source.get('figureNo'):
            body = clean(raw['paragraphs'][paragraph-1])
        else:
            body = clean(''.join(raw['paragraphs']))
    if not ref.found or not ref.displayText or not quote:
        return False, '锚点、显示位置或摘录缺失'
    # The axis on these images is manually verified from the rendered source,
    # never inferred from the abstract, nearby body, or caption.
    if source.get('axis') or detail.get('axis'):
        if (detail.get('source') != 'ocr' or source.get('axis') != detail.get('axis')
                or quote != located or not raw['images']):
            return False, '图轴来源、识别文字或方向未能确认'
        if check_axis_box(raw, source.get('pageNo'), detail['axis'], detail.get('bbox',{}), name):
            if name == 'A' and 'kwh' in quote.lower():
                return True, '原图上方左侧的“月用电量（kWh）”纵轴，坐标核实'
            if '49-image' in name and 'IPRED' in quote and 'ok' not in name and 'count-only' not in name:
                return True, '原图下方居中的 IPRED 横轴，坐标核实'
        return False, '横纵轴标注与原页图形区域有差异'
    if quote in body and located and located in body and (quote in located or located in quote):
        return True, '原件文字与位置吻合'
    return False, '原件文字或单元格与回查摘录有差异'


def check_axis_box(raw, page_no, axis, bbox, name):
    """Use known plot locations on the original input, independently of the application's crop."""
    if not bbox or not {'x0','y0','x1','y1'} <= bbox.keys():
        return False
    if raw['format'] == 'pdf':
        if not page_no or not 0 < page_no <= len(raw['imageRects']):
            return False
        boxes = raw['imageRects'][page_no-1]
        if len(boxes) != 1:
            return False
        left, top, right, bottom = boxes[0]
    else:
        left, top, right, bottom = 0., 0., 1., 1.
    x0, y0, x1, y1 = (bbox[v] for v in ('x0','y0','x1','y1'))
    if not (left <= x0 < x1 <= right and top <= y0 < y1 <= bottom):
        return False
    x, y = ((x0+x1)/2-left)/(right-left), ((y0+y1)/2-top)/(bottom-top)
    if name in ('A','B'):
        return page_no == 3 and axis == 'y' and .04 < x < .22 and .01 < y < .18
    return ('49-image' in name and axis == 'x' and .40 < x < .67 and .81 < y < .99
            and (raw['format'] == 'docx' or page_no == 2))


def inspect_axis_index(store, task, query, raw, name):
    """Require successful reading of corrected controls too, excluding silent misses."""
    folder = store.cache_dir(task['projectId'])/task['documentVersion']
    index = json.loads((folder/'parse-index.json').read_text(encoding='utf-8'))
    arr = [(p.get('pageNo'),f) for p in index['pages'] for f in p.get('figures',[])] if raw['format']=='pdf' else [
        (None, f) for f in index['figures']
    ]
    checks = []
    for page, fig in arr:
        visual = fig.get('visual',{})
        if not visual:
            continue
        dest_image = None
        if raw['format']=='docx' and visual.get('imagePath'):
            local_file = (folder/visual['imagePath']).resolve()
            if local_file.is_relative_to(folder.resolve()) and local_file.is_file():
                p = mu.Pixmap(str(local_file))
                dest_image = {'width':p.width, 'height':p.height, 'sha256':digest(local_file)}
        entry = {'page':page, 'caption':fig.get('caption'), 'status':visual.get('status'), 'scale':visual.get('scale'),
                 'detail':visual.get('detail'), 'ocr':visual.get('ocr'), 'image':dest_image, 'axes':[]}
        for mark in visual.get('axisLabels',[]):
            ref = query.locate(mark.get('locationId',''))
            entry['axes'].append({
                'axis':mark['axis'], 'text':mark['text'], 'source':mark.get('source'),
                'id':mark.get('locationId'), 'confidence':mark.get('confidence'), 'bbox':mark.get('bbox'),
                'found':ref.found and ref.excerpt == mark['text'] and ref.documentVersion == task['documentVersion'],
                'originalBoxMatch':check_axis_box(raw, page,mark['axis'],mark.get('bbox',{}),name),
                'display':ref.displayText,
            })
        checks.append(entry)
    return checks


def read_xlsx(path):
    """Reopen real exports through OOXML, without the product formatter."""
    with ZipFile(path) as z:
        if z.testzip() is not None:
            raise ValueError('Excel 包校验失败')
        strings = []
        if 'xl/sharedStrings.xml' in z.namelist():
            strings = [''.join(el.itertext()) for el in ET.fromstring(z.read('xl/sharedStrings.xml'))]
        root = ET.fromstring(z.read('xl/worksheets/sheet1.xml'))
        rows = {}
        for row in root.iter(X+'row'):
            data = ['']*7
            for cell in row.findall(X+'c'):
                col = ord(cell.get('r')[0])-65
                if not 0 <= col < 7:
                    raise ValueError('额外 Excel 列')
                if cell.find(X+'f') is not None:
                    raise ValueError('清单单元格出现公式')
                value = cell.findtext(X+'v', '')
                if cell.get('t') == 'inlineStr':
                    value = ''.join(t.text or '' for t in cell.iter(X+'t'))
                if cell.get('t') == 's':
                    value = strings[int(value)]
                data[col] = value
            if any(data):
                rows[int(row.get('r'))] = data
        return {'header': {r[0]: r[1] for i, r in rows.items() if i < 8},
                'columns': rows[9], 'rows': [r for i, r in rows.items() if i > 9]}


def read_word(path):
    with ZipFile(path) as z:
        if z.testzip() is not None:
            raise ValueError('Word 包校验失败')
        root = ET.fromstring(z.read('word/document.xml'))
        tables = [
            [[word_text(cell) for cell in row.findall(W+'tc')] for row in table.findall(W+'tr')]
            for table in root.iter(W+'tbl')
        ]
        return {'header': dict(tables[0]), 'columns': tables[1][0], 'rows': tables[1][1:]}


def export_both(store, task, tier, dest, label):
    files, contents = {}, {}
    dest.mkdir(exist_ok=True, parents=True)
    for ext, write, read in [('xlsx', export_to_xlsx, read_xlsx), ('docx', export_to_docx, read_word)]:
        path = dest/f'{label}-{tier}.{ext}'
        result = write(store, task['projectId'], task['taskId'], task['resultId'], tier, path)
        files[ext] = {'path': path.relative_to(dest.parent.parent).as_posix(),
                      'sha256': digest(path), 'status': result['status']}
        contents[ext] = read(path)
    same = contents['xlsx'] == contents['docx']
    return {'files': files, 'same': same, **contents['xlsx'],
            **({} if same else {'word': contents['docx']})}


def sources_of(row):
    return [row['source'], *row.get('related', [])]


def run_one(path, name, raw, work, export_dest=None):
    """Start a real single-file review, reopen its stored result, locate each end and query all tiers."""
    start = time.monotonic()
    before = digest(path)
    store = Store(work/name)
    snapshots = SnapshotService(store)
    project = snapshots.create_project(name='V1 独立合成验收')['projectId']
    task, created = snapshots.create_review(project, 'qa-'+name, str(path.resolve()), '')
    tid = task['taskId']
    runner = (OppositeEvidence if name == '32-reverse' else Orchestrator)(store)
    run_error = ''
    with trace_calls() as calls:
        try:
            runner.start_review(project, tid)
        except Exception as exc:
            run_error = safe_message(exc)
        count_before_views = len(calls)
        reopened = Store(store.root)
        task = SnapshotService(reopened).get_task(project, tid)
        coverage = task['coverage']
        executions = task.get('executions', [])
        rid = task.get('resultId')
        out = {
            'input': path.name, 'sourceSha256': before, 'snapshotSha256': digest(Path(task['snapshotPath'])),
            'ids': {k: task.get(k) for k in ('projectId', 'taskId', 'documentVersion', 'resultId')},
            'created': created, 'status': task['status'], 'runError': run_error,
            'modelReview': coverage.get('modelReview', {}), 'coverage': {
                k: coverage[k] for k in ('totalPageCount', 'totalUnits', 'completedUnits', 'failedUnits',
                                          'restrictedPages', 'restrictedUnits', 'mergeLog') if k in coverage
            },
            'restrictedNote': task.get('restrictedNote', ''),
            'returns': {e['unitId']: {'status': e['status'], 'attempts': e['attempt'],
                                       'count': len(e.get('result', {}).get('findings', [])),
                                       **({'error': safe_message(ValueError(e['error']))} if e.get('error') else {})}
                        for e in executions},
            'rows': [], 'tiers': {}, 'problems': [], 'exports': {},
        }
        if name.startswith(('48-', '49-', '50-', '51-', '52-', '53-', '54-', '55-')) or name in ('A', 'B'):
            wanted = ['AI05'] if name in ('A', 'B') else ['AI10', 'AI11', 'AI12', 'AI13']
            out['directionNotes'] = {d: [n for n in coverage.get('directions', {}).get(d, {}).get('notes', [])
                                         if '内置资料待核定' not in n]
                                     for d in wanted}
        if name.startswith('32-'):
            out['candidatePairs'] = {
                e['unitId']: [[v['unitId'] for v in sources_of(f)] for f in e['result'].get('findings', [])]
                for e in executions if e['unitId'] in ('AI04', 'AI06')
            }
            out['reverseCount'] = getattr(runner, 'reversed_pairs', 0)
        issues = out['problems']
        if not created or not rid or task['status'] not in ('completed', 'partial') or run_error:
            issues.append('单稿实际入口未交付有效结果')
        if rid:
            service = ResultService(reopened)
            saved = service.reload(project, rid)
            out['restrictedNote'] = saved['restrictedNote']
            rows = saved['findings']
            if rows != task['findings'] or any(saved[k] != v for k, v in out['ids'].items()):
                issues.append('任务、版本与持久结果不一致')
            if len({r['id'] for r in rows}) != len(rows):
                issues.append('存在重复编号')
            if any(r['severity'] == 'Error' and r['minTier'] != 'relaxed' for r in rows):
                issues.append('有 Error 未在三档均显示')
            query = LocatorQuery(load_locator_index(reopened, project, task['documentVersion']))
            if name in ('A','B') or name.startswith(('49-image','54-', '31-', '26-vector-')):
                out['plots'] = inspect_axis_index(reopened,task,query,raw,name)
            for finding in rows:
                row = {k: finding.get(k) for k in ('id', 'severity', 'category', 'ruleId', 'minTier', 'reason',
                                                   'checkedScope', 'references', 'directions', 'mergedCount')}
                row['evidence'] = []
                for source in sources_of(finding):
                    ref = query.locate_source(source)
                    matched, why = validate_source(source, ref, raw, name)
                    if not matched or ref.documentVersion != task['documentVersion']:
                        issues.append(f'{row["id"]} {source.get("locationId")} {why}')
                    item = {k: source[k] for k in ('locationId', 'pageNo', 'lineNo', 'sectionNo', 'paragraphNo',
                                                    'tableNo', 'row', 'col', 'figureNo', 'footnoteNo',
                                                    'excerpt', 'note', 'axis', 'extractedBy') if k in source}
                    item.update(located=ref.excerpt, display=ref.displayText, kind=ref.kind, match=matched, test=why)
                    if item.get('axis'):
                        item['axisDetail'] = {k: v for k,v in (ref.detail or {}).items()
                                              if k in ('source','confidence','axis','bbox','figureNo','figureLabel')}
                    row['evidence'].append(item)
                out['rows'].append(row)
            for i, tier in enumerate(TIERS):
                view = service.query(project, tid, rid, tier)
                actual = view['findings']
                out['tiers'][tier] = [row['id'] for row in actual]
                if (actual != [row for row in rows if row['minTier'] in TIERS[:i+1]]
                        or view['findingsCount'] != len(actual)
                        or view['header']['checkedScope'] != coverage):
                    issues.append(f'{tier} 与本轮持久结果不一致')
                if export_dest and (name == '53-intl' or
                                    (tier == 'standard' and name in (
                                        '51-missing', '52-before', '52-on', '52-after',
                                        '52-unknown', '54-same', '55-same'))):
                    try:
                        out['exports'][tier] = export_both(reopened, task, tier, export_dest, name)
                    except Exception as exc:
                        issues.append(f'{tier} 导出异常 {safe_message(exc)}')
            fresh = SnapshotService(Store(store.root)).get_task(project, tid)
            if fresh['coverage']['modelReview'] != out['modelReview'] or fresh['findings'] != rows:
                issues.append('切档或导出改变了结果或模型计数')
    out['sourceAfterSha256'] = digest(path)
    if len({before, out['snapshotSha256'], task['sourceSha256'], out['sourceAfterSha256']}) != 1:
        issues.append('原件或快照在审稿过程中发生变化')
    if out['modelReview'].get('calls') != 0 or out['modelReview'].get('status') != 'disabled':
        issues.append('离线模型计数或配置异常')
    counts = {stage: [x for kind, x in calls if kind == stage] for stage in ('unit', 'rule', 'finalize')}
    out['coreCalls'] = counts
    out['callsAfterReview'] = len(calls)-count_before_views
    if (any(Counter(counts[k]) != Counter(DIRECTIONS) for k in ('unit', 'rule'))
            or counts['finalize'] != ['-'] or len(calls) != count_before_views
            or any(e['status'] != 'completed' for e in executions)
            or Counter(e['unitId'] for e in executions) != Counter(DIRECTIONS)):
        issues.append('审查方向未完整执行一次，或重开、切档、导出发生额外调用')
    out['elapsedSeconds'] = round(time.monotonic()-start, 3)
    return out


def run_suite(work, dest, repeats):
    inputs = samples.generate(work/'inputs', ROOT)
    inputs['32-normal'] = inputs['32-reverse']
    observations, origins, repeated = {}, {}, {}
    # Keep generated test files as QA evidence only. Each operational store is temporary.
    evidence_samples = HERE/'样本'
    evidence_samples.mkdir(exist_ok=True)
    for name, path in inputs.items():
        if name not in ('A', 'B'):
            copy_path = evidence_samples/path.name
            if copy_path.exists() and digest(copy_path) != digest(path):
                # Preserve earlier samples from other environments or generator versions.
                copy_path = evidence_samples/(path.stem+'-'+digest(path)[:12]+path.suffix)
            if not copy_path.exists():
                copy_path.write_bytes(path.read_bytes())
        raw = read_input(path)
        origins[name] = {'path': os.path.relpath(path if name in ('A', 'B') else copy_path, HERE),
                         'sha256': digest(path), **raw}
        for trial in range(1, repeats+1):
            try:
                out = run_one(path, name, raw, work/f'round-{trial}', dest if trial == 1 else None)
            except Exception as exc:
                out = {'input': path.name, 'blocked': safe_message(exc), 'rows': [], 'tiers': {},
                       'problems': ['验收脚本或运行环境未能取得完整证据'], 'exports': {}}
            semantic = {k: out.get(k) for k in ('status', 'rows', 'tiers', 'restrictedNote', 'modelReview',
                                                  'candidatePairs', 'reverseCount', 'problems')}
            fingerprint = stable_hash(semantic)
            if trial == 1:
                observations[name] = out
                out['semanticSha256'] = fingerprint
            else:
                same = fingerprint == observations[name]['semanticSha256']
                record = {k: out.get(k) for k in ('ids', 'status', 'elapsedSeconds', 'sourceSha256', 'snapshotSha256',
                                                   'sourceAfterSha256', 'modelReview', 'tiers', 'problems', 'coreCalls')}
                record.update(round=trial, same=same, semanticSha256=fingerprint)
                if not same:
                    record['semantic'] = semantic
                    observations[name]['problems'].append(f'第 {trial} 轮与首轮结果不一致')
                repeated.setdefault(name, []).append(record)
        first = observations[name]
        variant = ' '.join(str(row['id'])+'='+row['ruleId'] for row in first.get('rows', []))
        print(name, first.get('status', '阻塞'), variant, first.get('blocked', ''),
              ' / '.join(first['problems']), flush=True)
    return origins, observations, repeated


def summary_md(data, report):
    cases, stats = data['cases'], data['stats']
    lines = [
        f'# 审稿独立验收 · {data["build"]}', '',
        f'{data["executedAt"]} 完成。{len(cases)} 条中 {stats["通过"]} 条通过，{stats["失败"]} 条失败，'
        f'{stats["阻塞"]} 条阻塞。共执行 {stats["runs"]} 次单稿任务，使用 {stats["inputs"]} 份不同输入。', '',
        f'执行环境为 macOS {data["runtime"]["macOS"]} {data["runtime"]["arch"]}，Python {data["runtime"]["python"]}。'
        f'源码前后指纹{"一致" if data["stableSource"] else "有变化，待同版重测"}。'
        f'所有轮次模型调用合计 {stats["modelCalls"]} 次，网络审计拦截 {data["denied"].get("network",0)} 次。', '',
        f'逐条比对使用本机规则和系统 Vision。每稿运行 {data["repeats"]} 轮。'
        f'导出首轮的 {stats["exports"]} 个文件，按 OOXML 重新读取并核对。'
        'Word 与 Excel 仅核对文件内容。原生办公软件和桌面界面的操作验收由其他用例记录。', '',
        '## 逐条结果', '',
        '| 用例 | 需求 | 优先级 | 状态 | 实测 |',
        '|---|---|---|---|---|',
    ]
    for case in cases:
        spec = case['details']['specification']
        actual = case['observed'].replace('|','、').replace('\n',' ')
        lines.append(f"| {case['id']} | {spec['requirement']} | {spec['priority']} | {case['status']} | {actual} |")
    lines.extend(['', '## 实测证据', '',
                  f'[{report.name}]({report.name}) 中的 cases 保存规格原文、用例断言和样本名。'
                  'inputs 提供输入路径和原文复核记录，observations 保留首轮实际证据、各档编号和双导出路径。'
                  'repetitions 保存后续任务标识和比对结果。', '',
                  'TC32 先执行真实规则。调序轮只在 AI06 返回时对调已有的两端证据。'
                  '另跑一轮自然顺序作对照。两轮都通过原有汇总和固化入口。', '',
                  '## 偏差和复测', ''])
    abnormal = [case for case in cases if case['status'] != '通过']
    if not abnormal:
        lines.append('本轮 30 项均符合逐条预期。先导期间发现的问题与历史证据另见独立验收目录。')
    for case in abnormal:
        lines.extend([f"### {case['id']}　{case['status']}", '',
                      case['details']['specification']['expected'], ''])
        for check in case['details']['checks']:
            if not check['pass']:
                value = json.dumps(check['actual'], ensure_ascii=False)
                lines.append(f"- {check['sample']}　{check['criterion']}。实测为 {value[:260]}")
        lines.extend(case['details']['blockers'])
        lines.append('')
    return '\n'.join(lines) + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report', type=Path, default=HERE/'results.json')
    parser.add_argument('--build', required=True)
    parser.add_argument('--repeats', type=int, choices=(1,2,3), default=3)
    args = parser.parse_args()
    report = (HERE/args.report if args.report.parent == Path('.') else args.report).resolve()
    if report.suffix != '.json' or not report.is_relative_to(HERE):
        parser.error('--report 请指定本套目录内的 JSON 文件')
    report.parent.mkdir(exist_ok=True,parents=True)
    started_at = timestamp()
    before = fingerprint()
    tools = {f.name:digest(f) for f in sorted(SCRIPTS.glob('*.py'))}
    specs = specifications()
    dest = HERE/'双导出'/(report.stem+'-'+datetime.now().strftime('%Y%m%d-%H%M%S-%f'))
    with tempfile.TemporaryDirectory(dir=HERE, prefix='.local-') as scratch:
        inputs, observations, repeats = run_suite(Path(scratch),dest,args.repeats)
    after = fingerprint()
    evaluation = score.Evaluation(inputs, observations, specs, report.relative_to(HERE).as_posix())
    cases = evaluation.all()
    changed = sorted(p for p in set(before)|set(after) if before.get(p)!=after.get(p))
    changed.extend(f.name for f in SCRIPTS.glob('*.py') if digest(f) != tools.get(f.name))
    stats = {s:sum(c['status'] == s for c in cases) for s in ('通过','失败','阻塞')}
    stats.update(
        inputs=len({v['sha256'] for v in inputs.values()}), runs=len(observations)*args.repeats,
        assertions=sum(len(c['details']['checks']) for c in cases),
        passedAssertions=sum(test['pass'] for c in cases for test in c['details']['checks']),
        exports=sum(2*len(o.get('exports',{})) for o in observations.values()),
        modelCalls=sum(o.get('modelReview',{}).get('calls',0) for o in observations.values()) +
                   sum((item.get('modelReview') or {}).get('calls',0) for group in repeats.values() for item in group),
        differingRepeats=sum(not trial['same'] for group in repeats.values() for trial in group),
        anchors=sum(len(row['evidence']) for o in observations.values() for row in o['rows']),
    )
    record = {
        'build':args.build, 'suite':'QA-审稿', 'executedAt':timestamp(), 'startedAt':started_at,
        'cases':cases, 'stats':stats, 'repeats':args.repeats, 'stableSource':not changed,
        'changedDuringRun':changed, 'sourceSha256':before,
        'probeSha256':tools, 'specSha256':{x:digest(ROOT/'docs/v1'/x) for x in
                                            ('用例明细.md','测试计划.md','需求基线.md','独立验收方案.md','临床药理审查规则.md','AI审查工作包.md')},
        'runtime':{'os':platform.system(),'macOS':platform.mac_ver()[0], 'arch':platform.machine(),
                   'python':platform.python_version(), 'model':'未启用，仅本地规则与本机 Vision',
                   **pdf_package(), **{pkg:version(pkg) for pkg in ('python-docx','openpyxl','numpy')}},
        'denied':dict(DENIED),
        'protocol': [
            '所有样稿均为公开合成照明稿或本套独立生成。每个任务在新建的临时 Store 中建项目、只读快照，模型配置为空。',
            '真实入口包括 SnapshotService.create_review、Orchestrator.start_review、ResultService.reload/query 和 LocatorQuery.locate_source。',
            '每轮重开持久结果并切换三档。通过 Python audit hook 拒绝网络与个人项目读取。函数调用跟踪独立核对规则和固化次数。',
            'TC32 另在已有 AI06 返回值上交换 source 与 related 的位置，保留真实 AI04、AI06 结果和两个独立标点。',
            '首轮通过正式导出入口写入 Excel 和 Word。重新读取 OOXML 后核对摘要、七列、范围、编号、引文与各份来源。',
            '共用 samples 键定位 inputs、observations 及 repetitions。后续轮保存不同任务标识和语义结果摘要，相同时复用首轮正文证据。',
            '表格的 row 和 col 沿用应用原始零起点，display 中的表格行列和正文页行均从 1 起算。',
        ],
        'inputs':inputs, 'observations':observations, 'repetitions':repeats,
    }
    # A report shared with the project owner can be rerun without losing its earlier evidence.
    for path in (report,report.with_suffix('.md')):
        if path.is_file():
            previous = path.with_name(path.stem+'-历史-'+datetime.now().strftime('%Y%m%d-%H%M%S-%f')+path.suffix)
            previous.write_bytes(path.read_bytes())
    report.write_text(json.dumps(record,ensure_ascii=False,indent=2)+'\n', encoding='utf-8')
    report.with_suffix('.md').write_text(summary_md(record,report),encoding='utf-8')
    print('TC', stats, 'source changes',changed, 'blocked accesses',dict(DENIED), flush=True)
    for case in cases:
        if case['status']!='通过':
            print(case['id'],case['status'],case['observed'], flush=True)
    print(report.relative_to(ROOT))
    return int(bool(stats['失败'] or stats['阻塞'] or changed or DENIED))


if __name__ == '__main__':
    sys.exit(main())
