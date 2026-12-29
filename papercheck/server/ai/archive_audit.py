"""AI28 在单份稿件的采集索引中核对受试者、日期、设备和原始文件名。"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from itertools import islice
import re
from unicodedata import normalize

from .ai04_numeric import ParsedTable
from .findings import CheckResult, SEVERITY_WARNING, make_finding
from .record_audit import _Cell, _MISSING, _SUBJECT, _affirmed, _identifier, _norm, _section_scope
from .units import (
    DocumentText, KIND_FOOTNOTE, KIND_HEADING, KIND_PARAGRAPH, KIND_TABLE_CAPTION, KIND_TABLE_ROW,
)


# 只比较同一物理表中相同来源角色的原件。文件名是表中原文，全程按字符串处理。
_PERSON = re.compile(r"受试者|患者|参与者|个体|病例|subject|participant|patient")
_DATE = re.compile(
    r"(?:实际|首次)?(?:采集|采样|采录|佩戴|监测|扫描|录制|记录|检查|测量|获取|检测|拍摄|摄取)?"
    r"(?:起始|开始)?(?:日期|日期时间|日期及时间|日|时间|时间戳)|"
    r"(?:acquisition|collection|recording|measurement|scan|wear|capture|start)?date(?:time)?"
)
_DEVICE = re.compile(
    r"(?:采集|采样|监测|佩戴|记录|检测|检查|扫描|拍摄|心电|动态心电|可穿戴|使用|所用|holter|ecg){0,2}"
    r"(?:设备|仪器|记录仪|采集仪|监测仪|记录器|采集器|终端|传感器|扫描仪|仪|机|装置|腕表|手环)"
    r"(?:编号|编码|代码|标识(?:符|号)?|序列号|号|id|sn|s/n)?|"
    r"(?:acquisition|recording|ecg)?(?:device|recorder|sensor|scanner|machine|instrument|monitor)"
    r"(?:id|identifier|no\.?|number|serial(?:number)?|s/n|sn)?"
)
_FILE = re.compile(
    r"(?:原始|原|源|采集|采录|记录|生理|心电图?|脑电图?|动态心电|肌电|波形|影像|图像|信号|数据|"
    r"音频|视频|超声|扫描|设备|归档|存档|ecg|eeg|mri|ct|dicom|holter){0,6}(?:文件(?:名(?:称)?)?|档名)|"
    r"(?:raw|source|original|recording|acquisition|signal|ecg|eeg|waveform|image|data){0,4}file(?:name)?"
)
_ROLE = re.compile(
    r".*(?:项目|类型|类别|角色|通道|模态|用途|来源|部位|方式|研究编号|方案号|研究中心|中心编号|"
    r"阶段|周期|期间|时间窗|采集期|观察期|组别|访视|探头|导联|种类|模式|名称|批次)|研究|中心|方案|数据源|信号|"
    r"(?:file|data|record|signal|acquisition|source|image)?(?:type|role|source|modality|channel|purpose)|"
    r"study(?:id)?|site(?:id)?|period|visit"
)
_ORIGIN = re.compile(
    r"(?:原始)?(?:记录|采集|检查|会话|扫描|文件|来源|事件)(?:编号|标识|号|id)|"
    r"(?:source|session|record|acquisition|file|scan)id"
)
_PATH_HEADER = re.compile(r"路径|目录|文件夹|存放位置|存储位置|归档位置|path|directory|folder|uri|url")
_HEADER_SUFFIX = re.compile(
    r"\((?:月[/.-]日|月日|mm[/.-]dd|yyyy[-/.]?mm[-/.]?dd|sn|s/n|id|\.?(?:ecg|edf|dcm|dicom)|"
    r"仅文件名|不含(?:目录|路径)|filenameonly)\)$"
)
_ACQUISITION = re.compile(
    r"波形|心电|脑电|肌电|影像|图像|信号|扫描|监测|佩戴|采集|采录|生理|超声|音频|视频|"
    r"ecg|eeg|emg|holter|mri|dicom|acquisition|recording|waveform|signal|imaging|image|scan"
)
_RAW = re.compile(r"原始|源文件|源数据|原文件|原图|原片|原件|raw|original|source(?:data|file)")
_INDIVIDUAL = re.compile(
    r"一人一(?:机|台|仪|份)|每人一(?:机|台|仪|份)|(?:逐人|逐例|单独|分别|各自|独立)(?:进行)?"
    r"(?:采集|记录|保存|导出|生成|采录|佩戴|扫描)|individual(?:ly)?(?:acquired|recorded|exported)|"
    r"independent(?:ly)?(?:acquisition|recording|capture|acquired|recorded)|onedeviceper(?:subject|patient)"
)
_SKIP = re.compile(
    r"共享|共用|公用|复用|沿用|共采|同源|合并|拼接|合成|汇合|打包|批量导出|统一导出|集中导出|"
    r"多人一(?:机|份)|多(?:人|例|名受试者).{0,6}(?:一个|同一)文件|"
    r"同一(?:位|名|个|台|份|次)?(?:受试者|患者|设备|记录仪|仪器|采集(?!期|阶段|窗口)|原始|文件(?!名)|波形|记录)|"
    r"同次|重读|复读|重阅|复阅|复判|重复(?:读|阅|导出|使用|列示|引用|分析|记录|测量)|"
    r"再次(?:读|导出)|二次(?:读|导出|处理)|回放|重放|重导出|重分析|拆分|切片导出|"
    r"处理后|派生|衍生|分析结果|缩略图|截图|报告文件|转码|副本|备份|数据缺失|文件缺失|"
    r"未保存|未归档|未佩戴|未记录|文件丢失|文件不存在|"
    r"模板|示例|样例|举例|演示|模拟|教学|培训|练习|虚构|占位|脱敏后重命名|测试(?:用|数据|记录)|"
    r"默认|(?:固定|统一|相同|通用|预设)(?:的)?(?:命名|文件名|文件名称)|固定(?:名称|格式|规则)|"
    r"(?:文件名(?:称)?|命名)(?:规则|格式)?(?:均|都|为|是|采用)?(?:统一|固定|通用|相同规则|允许重复)|"
    r"重置(?:序号|编号|计数)|重新计数|(?:序号|编号|计数).{0,6}(?:重置|从[01]开始)|"
    r"(?:每台|每个|各自|各台).{0,10}(?:命名为|文件名(?:都|均)为|允许重名)|"
    r"(?:完整|实际)?路径(?:确实|已核实|均|各)?(?:不同|有别|不一致)|不同(?:的)?(?:完整)?路径|"
    r"shared|commonfile|pooled|merged?|combined|multisubject|same(?:subject|patient|device|file(?!name)|record|session)|"
    r"repeat(?:ed)?(?:read|export)|re-?(?:read|export|use|analysis)|derived|processed|thumbnail|"
    r"demo(?:nstration)?(?!graph)|teaching|training|template|example|simulation|synthetic|mock|testdata|"
    r"placeholder|default|fixed(?:name|filename|naming)|different(?:full)?paths|missingfile|filenotfound"
)
_NEGATIVE = re.compile(r"(?:并非|未|非|没有|不|无)(?:独立|单独|分别|逐人|原始|采集)|not(?:independent|original|raw)")
_TABLE = re.compile(r"(?:附?表|table)\s*([a-z]?\d+(?:[-.]\d+)*)", re.I)
_BAD_CODE = re.compile(
    r"^(?:group|cohort|arm|site|team|test|demo|dummy|temp|sample|specimen|control|missing|unknown|mock|"
    r"null|none|undefined|na|nd|default|placeholder|blank|nan|other|total|unclear)(?:[-_.]?\d|$)"
)
_BAD_NAME = re.compile(
    r"(?:^|[._-])(?:na|nan|nd|null|none|unknown|missing|unset|empty|test|demo|template|sample|example|"
    r"placeholder|dummy|default|blank|undefined|shared|merged|backup|copy|processed|mock)(?:[._-]|\d|$)|"
    r"未采|缺失|样例|示例|模板|模拟|默认|占位|未知|副本|备份|合并|测试|演示|教学|yyyy|hhmm|xxxx", re.I
)
_FILENAME = re.compile(
    r"([a-z0-9\u3400-\u9fff][a-z0-9\u3400-\u9fff_.-]{6,126})\."
    r"(?:edf|bdf|ecg|eeg|emg|hea|scp|dat|bin|raw|sig|wav|mat|csv|txt|xml|json|h5|hdf5|"
    r"dcm|dicom|ima|nii(?:\.gz)?|nrrd|mha|mhd|tiff?|jpe?g|png|bmp|avi|mp4|mov|acq|tdms|rec|trc|gdf)",
    re.I | re.ASCII,
)


def _excluded(text):
    return _NEGATIVE.search(text) or _affirmed(_SKIP, text)


def _distinctive(name):
    """按原文精确比对。排除单一短序号、占位名、路径、链接和多文件清单。"""
    match = _FILENAME.fullmatch(name)
    if not match or ".." in name or _BAD_NAME.search(name):
        return False
    stem = match[1]
    runs = re.findall(r"[0-9]+", stem)
    digits = "".join(runs)
    if len(set(digits)) < 3:
        return False
    # 含日历日期和附加的时间或序号，或长的组合流水标识。
    if re.search(r"(?:19|20)[0-9]{2}[-_.]?[01][0-9][-_.]?[0-3][0-9]", stem):
        return len(digits) >= 10
    return (len(runs) >= 2 and len(digits) >= 7
            or len(digits) >= 4 and bool(re.search(r"[a-z]+\d+[a-z]+\d+[a-z\d]{3,}", stem, re.I)))


def _code(value, *, device=False):
    raw = _norm(value)
    if device:
        raw = re.sub(r"^(?:设备|仪器|记录仪|采集仪|终端|机|device|recorder)(?:编号|号)?[-_.]?", "", raw)
        if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,23}|[甲乙丙丁]", raw):
            return ""
    else:
        raw = _identifier(raw)
        raw = re.sub(r"^(?:受试者|患者|subject|subj|patient|participant)[-_.]?", "", raw)
    if (not raw or _MISSING.fullmatch(raw) or _BAD_CODE.match(raw) or re.fullmatch(r"0+", raw)
            or raw.startswith(("样本", "样品"))):
        return ""
    compact = re.sub(r"[-_.]", "", raw)
    if _BAD_CODE.match(compact):
        return ""
    # 分段编号先在每段内消掉前导零，兼容 S01-002 和 S1.2 等写法。
    compact = re.sub(r"[-_.]", "", re.sub(r"\d+", lambda m: m[0].lstrip("0") or "0", raw))
    if not device:
        compact = re.sub(r"^[sp](?=\d+$)", "", compact)
    return re.sub(r"\d+", lambda m: m[0].lstrip("0") or "0", compact)


def _day(value):
    """核实日历和时间。月日只在同表同期间、双方均未列年时比较。"""
    text = normalize("NFKC", value).strip()
    text = re.sub(r"(?:[Tt]|\s+)(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?$", "", text)
    text = _norm(text)
    parts = re.fullmatch(r"(?:(\d{4})([-/.]))?(\d{1,2})([-/.])(\d{1,2})", text)
    if parts:
        if parts[2] and parts[2] != parts[4]:
            return
        year, month, day = parts[1], parts[3], parts[5]
    else:
        parts = re.fullmatch(r"(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日?", text)
        if not parts:
            parts = re.fullmatch(r"(\d{4})(\d{2})(\d{2})", text)
        if not parts:
            return
        year, month, day = parts.groups()
    try:
        return bool(year), date(int(year or 2000), int(month), int(day))
    except ValueError:
        return


@dataclass(frozen=True)
class _Columns:
    person: int
    day: int
    device: int
    file: int
    roles: tuple[int, ...]
    origins: tuple[int, ...]

    @property
    def proof(self):
        return self.file, self.person, self.day, self.device


def _columns(headers, context):
    persons, days, devices, files, roles, origins = [], [], [], [], [], []
    for i, h in enumerate(headers):
        if _PATH_HEADER.search(h):
            return
        if (_SUBJECT.fullmatch(h) or re.fullmatch(r"(?:参与者|受试者|患者)(?:编号|编码|代号|号|id)?", h)
                or h == "编号" and _PERSON.search(context)):
            if h == "id" and not _PERSON.search(context):
                return
            persons.append(i)
        elif _DATE.fullmatch(h):
            days.append(i)
        elif _DEVICE.fullmatch(h):
            devices.append(i)
        elif _FILE.fullmatch(h):
            files.append(i)
        elif _ORIGIN.fullmatch(h):
            origins.append(i)
        elif _ROLE.fullmatch(h):
            roles.append(i)
    if len(persons) == len(days) == len(devices) == len(files) == 1:
        return _Columns(persons[0], days[0], devices[0], files[0], tuple(roles), tuple(origins))


def _contexts(doc, tables):
    """只用本表的题注、表头、同节表号引用和相邻文字，不借用其他表的说明。"""
    units = [u for u in doc.units if u.kind in
             (KIND_HEADING, KIND_PARAGRAPH, KIND_TABLE_CAPTION, KIND_FOOTNOTE, KIND_TABLE_ROW)]
    positions = {u.unit_id: i for i, u in enumerate(units) if u.unit_id and not u.unread}
    labels, captions, notes = defaultdict(list), defaultdict(list), defaultdict(list)
    table_pages = set()
    for i, unit in enumerate(units):
        if unit.unread:
            continue
        if unit.kind == KIND_TABLE_CAPTION:
            captions[unit.page, _norm(unit.text)].append(i)
            table_pages.add(unit.page)
        elif unit.kind == KIND_TABLE_ROW:
            table_pages.add(unit.page)
        elif unit.kind in (KIND_PARAGRAPH, KIND_FOOTNOTE):
            refs = set(_TABLE.findall(unit.text))
            if len(refs) == 1:
                labels[refs.pop().casefold()].append(unit)
            elif not refs:
                notes[unit.page].append(unit)
    per_page = Counter(t.page for t in tables)
    for table in tables:
        parts = [table.caption, table.scope_title, *table.header]
        at = positions.get(table.unit_id)
        candidates = captions.get((table.page, _norm(table.caption)), ())
        if at is None and len(candidates) == 1:
            at = candidates[0]
        # 系统补的表号不指向正文。用本表的行锚点找到边界，兼容表后题注。
        span = [positions[loc] for loc in table.cell_ids.values() if loc in positions]
        if at is not None:
            span.append(at)
        if span:
            at = at if at is not None else min(span)
            parts.append(units[at].section or "")
            for edge, step in ((min(span), -1), (max(span), 1)):
                for distance in range(1, 4):
                    i = edge + step * distance
                    if not 0 <= i < len(units):
                        break
                    unit = units[i]
                    if (unit.unread or unit.page != table.page or unit.kind in (KIND_TABLE_CAPTION, KIND_TABLE_ROW)
                            or step < 0 and unit.kind == KIND_FOOTNOTE
                            or step > 0 and unit.kind == KIND_HEADING):
                        break
                    if step > 0 and unit.kind == KIND_PARAGRAPH and not re.match(
                            r"^(?:本表|上表|表注|备注|注[:：])", unit.text.strip()):
                        break
                    if not _TABLE.search(unit.text):
                        parts.append(unit.text)
                    if unit.kind == KIND_HEADING:
                        break
        elif per_page[table.page] == 1 and table.page not in table_pages:
            parts.extend(u.text for u in notes[table.page])
        label = _TABLE.search(table.caption)
        if label and (table.printed_label != "" or not label[1].isdigit()):
            scopes = {_section_scope(s) for s in table.scope_title.split(" / ")}
            if at is not None:
                scopes.add(_section_scope(units[at].section or ""))
            for unit in labels[label[1].casefold()]:
                scope = _section_scope(unit.section or "")
                if not scope or scope in scopes:
                    parts.append(unit.text)
        context = " ".join(_norm(s) for s in parts if s)
        if not _excluded(context) and _ACQUISITION.search(context):
            yield table, context


def _finding(result, table, cols, left, right):
    rows = left, right
    sources = [_Cell(table, row, c).source(f"记录{order}的{label}")
               for c, label in zip(cols.proof, ("原始文件名", "受试者编号", "采集日期", "设备标识"))
               for order, row in zip("一二", rows)]
    a, b = table.rows[left - 1], table.rows[right - 1]
    reason = (f"采集索引中，受试者 {a[cols.person]}（{a[cols.day]}，设备 {a[cols.device]}）"
              f"与 {b[cols.person]}（{b[cols.day]}，设备 {b[cols.device]}）"
              f"都列出原始文件名“{a[cols.file]}”。"
              "只有文件名重合，各目录下可能是不同文件，建议核对完整路径与原始索引，"
              "确认受试者编号、采集日期和设备的对应关系。")
    item = make_finding(
        direction="AI28", local_id=f"AI28-{len(result.findings)+1:04d}", rule_id="AI28-ARCHIVE-NAME",
        severity=SEVERITY_WARNING, category="数据完整性", min_tier="standard",
        source=sources[0], related=sources[1:], reason=reason,
    )
    item["profileCellIds"] = sorted({
        loc for row in (0, *rows) for col in cols.proof if (loc := table.cell_ids.get((row, col)))
    })
    result.findings.append(item)


def _compare(result, table, cols):
    counts = Counter(table.cell_ids.values())
    keys = (*cols.proof, *cols.roles, *cols.origins)
    if any(counts[loc] != 1 for c in keys if (loc := table.cell_ids.get((0, c)))):
        return
    groups = defaultdict(dict)
    for r, row in enumerate(table.rows, 1):
        name = row[cols.file].strip()
        if not _distinctive(name):
            continue
        if any(not (loc := table.cell_ids.get((r, c))) or counts[loc] != 1
               or not row[c].strip() or _MISSING.fullmatch(_norm(row[c])) for c in keys):
            continue
        if any(_excluded(_norm(value)) for c, value in enumerate(row) if c not in cols.proof and value):
            continue
        person, when = _code(row[cols.person]), _day(row[cols.day])
        device = _code(row[cols.device], device=True)
        if not person or not when or not device:
            continue
        roles = tuple(_norm(row[c]) for c in cols.roles)
        origins = tuple(_code(row[c], device=True) for c in cols.origins)
        if all(origins):
            mapping = (person, when[1], device, *origins)
            groups[name, when[0], roles].setdefault(mapping, r)

    for rows in groups.values():
        # 重复映射只保留首行。整组共用任一标识时，直接跳过两两枚举。
        if len(rows) < 2 or any(len(set(column)) == 1 for column in zip(*rows)):
            continue
        for i, right in enumerate(rows):
            match = next((left for left in islice(rows, i)
                          if all(a != b for a, b in zip(left, right))), None)
            if match:
                _finding(result, table, cols, rows[match], rows[right])
                break


def check_archive_audit(doc: DocumentText, tables: list[ParsedTable]) -> CheckResult:
    """按同表同来源的文件名分组，每组至多展示一对可回查的原始单元格。"""
    result = CheckResult("AI28")
    candidates = {id(t): t for t in tables if t.cell_ids and len(t.rows) >= 2 and len(t.header) >= 4
                  and any(_FILE.fullmatch(_HEADER_SUFFIX.sub("", _norm(h))) for h in t.header)}
    if not candidates:
        return result
    for table, context in _contexts(doc, list(candidates.values())):
        if not (_affirmed(_RAW, context) or _affirmed(_INDIVIDUAL, context)):
            continue
        if table.merged_cells or any(len(row) != len(table.header) for row in table.rows):
            continue
        cols = _columns([_HEADER_SUFFIX.sub("", _norm(h)) for h in table.header], context)
        if cols:
            _compare(result, table, cols)
    return result
