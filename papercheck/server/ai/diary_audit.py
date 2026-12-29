"""AI25：比对同一明细表中两名受试者的电子日记评分和作答耗时。"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import re
from unicodedata import normalize

from .ai04_numeric import ParsedTable
from .findings import CheckResult, SEVERITY_WARNING, make_finding
from .record_audit import (
    _ASSAY_EXCEPTION, _Cell, _EXCEPTION, _METADATA, _MISSING, _ROW_NOTE, _SUBJECT, _TABLE,
    _affirmed, _comparison_id, _identifier, _norm, _section_scope,
)
from .units import DocumentText, KIND_FOOTNOTE, KIND_HEADING, KIND_PARAGRAPH, KIND_TABLE_CAPTION


# 项目自定复核门槛。显示相同只提示回查原始日记与采集日志。
_MIN_POINTS = 4
_MIN_VALUES = 3
_MIN_CLOCK_POINTS = 3
_DIARY = re.compile(
    r"电子(?:化)?(?:患者|受试者|症状|疼痛|每日|健康|用药|自评)?(?:日记|日志|患者报告结局)|"
    r"e-?diar(?:y|ies)|electronic(?:patient)?diar(?:y|ies)|electronicpatient-?reportedoutcomes?|"
    r"(?<![a-z])e-?pros?(?=diar|record|data|score|entry|entries|response|questionnaire|[^a-z]|$)"
)
_SHORT_NAME = re.compile(r"日记|diar(?:y|ies)")
_MOBILE = re.compile(r"手机|移动端|平板|移动设备|智能终端|smartphone|mobileapp")
_SELF_REPORT = re.compile(r"本人|自行|独立|自己|个人|各自|独自|自填|自评|self-?report")
_MEASURE = re.compile(r"评分|得分|分值|用时|耗时|时长|score|duration")
_AGGREGATE = re.compile(r"组|队列|人群|合并|合计|统计|平均|均数|中位|汇总值|group|cohort|aggregate")
_OTHER_SCOPE = re.compile(
    r"另一(?:项)?(?:试验|研究|项目)|(?:研究|试验|项目|方案)(?:编号|号)?[:#-]?[甲乙丙丁a-z0-9]|"
    r"(?:study|trial|protocol)(?:id)?[:#-]?[a-z0-9]|参考文献|references"
)
_PERSON = re.compile(r"受试|患者|参与者|个体|病例|subject|patient|participant")
_NON_SUBJECT = re.compile(r"^(?:group|arm|cohort|site|team|mean|total|summary|test|mock|demo|dummy)[-_.]?\d")
_SKIP = re.compile(
    r"同一(?:人|受试者|患者|个体|账号|账户|设备|终端|份?(?:日记|问卷|记录)|填报人)|"
    r"同源|共填|代填|代答|代录|补录|补填|纸(?:质|本|笔|版)(?:日记|问卷|填写|填报|作答)|"
    r"(?:未(?:采用|使用)|不(?:使用|含)|非)电子(?:化)?日记|paper(?:based)?diar(?:y|ies)|"
    r"代为(?:填写|填报|作答)|重复编号|编号重复|重复导出|重复记录|不同(?:量表|版本|单位|口径|时点)|"
    r"(?:量表|版本|单位|口径|时点)(?:不一致|不同)|教学|培训|训练|演示|测试(?:用|数据|记录)|"
    r"练习|合成数据|占位|默认|预填|补值|前值|末次观测|合计|组水平|按组统计|组统计|组内汇总|"
    r"按组汇报|组别统计|组内平均|组代表值|各组代表|代理(?:填写|录入)|"
    r"shared|same(?:participant|patient|subject|device|account)|proxy|caregiver|synthetic|"
    r"example|demo(?:nstration)?(?!graph)|teaching|training|mock|testdata|template|prefill|default|"
    r"carryforward|locf|placeholder|aggregate|grouplevel"
)
_ORIGIN = re.compile(
    r"(?:原始记录|来源记录|日记记录|日记|记录|设备|终端|账号|账户|填报人|填写人|录入人|作答人|"
    r"device|account|respondent|entry|record)(?:编号|编码|号|id|no\.?)?|(?:数据来源|来源|source)id"
)
_WHEN = re.compile(
    r"(?:研究|记录|评估|填报|填写|作答|访视|随访|日记|采集)?(?:日|日期|天数|日次|时点|时间点|周次|次序)|"
    r"访视(?:编号|号|次序)?|第几天|(?:study|diary|assessment)?(?:day|date|week|visit|timepoint)(?:num|number)?"
)
_CADENCE = re.compile(
    r"(?:每|逐|各)(?:日|天|晚|夜|晨|早|周|次)|daily|nightly|weekly|morning|evening"
)
_SCORE = re.compile(
    r"(?:电子日记|日记|e-?pro|问卷|量表|症状|疼痛|自评|nrs|vas|睡眠|实际|原始){0,3}"
    r"(?:评分|得分|分值|分数|总分)(?:序列|记录|列表)?|(?:diary|symptom|pain)?scores?(?:sequence|series)?"
)
_DURATION = re.compile(
    r"(?:电子日记|日记|问卷|实际)?(?:填写|填答|填报|填表|答题|作答|答卷|完成|录入)?"
    r"(?:用时|耗时|时长|秒数)(?:序列|记录|列表)?|"
    r"(?:response|completion|entry|filling|answer)?(?:times?|durations?)(?:sequence|series)?"
)
_UNIT = r"毫秒|秒钟?|分钟?|ms|s(?:ec(?:s|onds?)?)?|min(?:s|utes?)?"
_UNIT_SUFFIX = re.compile(rf"(?:\(({_UNIT})\)|\[({_UNIT})\]|/({_UNIT}))$")
_UNIT_COLUMN = re.compile(r"(?:作答|填报|填写)?(?:用时|耗时|时长|时间)单位|(?:response|completion)?(?:time|duration)units?")
_STATED_UNIT = re.compile(r"(?:耗时|用时|时长)(?:的?单位(?:是|为|:)?|以|按)(?:整)?(毫秒|秒|分钟)")
_VALUE = re.compile(rf"([0-9]{{1,8}}(?:\.[0-9]{{1,8}})?)\s*({_UNIT})?")
_SPLIT = re.compile(r"\s*[,;、|/→]\s*|\s+")
_DAY = re.compile(r"(day|d|visit|v|week|w|t|第)?([0-9]{1,5})(日|天|周|次)?")
_CLOCK = re.compile(
    r"(?:本地|本机|设备端?|终端|手机端?|客户端)?(?:原始)?(?:提交|确认)(?:时刻|时间|时间戳)"
    r"(?:\((?:时:分:秒|hh:mm:ss|本地|本机)\))?|(?:local|device)?submissiontime(?:stamp)?"
)
_STAMP = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]")
_TERMINAL = re.compile(r"(?:记录端|终端|设备|手机|采集端|填报端|device|terminal)(?:标识(?:符)?|编号|编码|代码|id|号)")
_ACCOUNT = re.compile(r"(?:个人|登录|填报)?(?:账户|账号|account)(?:编号|代码|标识|id)?")
_CLOCK_PERSON = re.compile(r"(?:两|二|2)(?:人|(?:名|位)?(?:患者|受试者|参与者|观察对象))|"
                           r"不同(?:的)?(?:患者|受试者|个人|参与者)|每(?:位|名)(?:患者|受试者|参与者)|"
                           r"(?:two|different)(?:patients|subjects|participants)")
_INDEPENDENT = re.compile(r"(?:独立|本人|自行|各自|亲自)(?:在[^。；,]{1,12})?(?:完成|操作|作答|填|提交|使用)|"
                          r"各自独立|独立个人|independently")
_DISTINCT_DEVICES = re.compile(r"(?:不同|各自|各人|各用|独立|分别绑定)(?:的)?(?:终端|手机|设备)|"
                              r"(?:设备|终端|手机)(?:编号|标识|id)?(?:各不相同|不同|相互独立)|"
                              r"(?:different|separate|own)(?:devices|phones|terminals)")
_DISTINCT_ACCOUNTS = re.compile(r"(?:个人|各自|独立|专属|不同)(?:的)?(?:账户|账号)|"
                               r"(?:不同|各自)(?:的)?(?:终端|手机|设备)(?:与|和|、|及)(?:账户|账号)|"
                               r"(?:账户|账号)(?:不同|独立)|(?:individual|different|separate|own)accounts")
_LOCAL_STAMP = re.compile(
    r"(?:本地|本机|设备端?|终端|手机端?|客户端)(?:原始|离线)?(?:提交|确认)|"
    r"(?:提交|确认)(?:时刻|时间|时间戳)(?:采用|为|取自|按|来自|\()?(?:本地|本机|设备端|终端)|"
    r"(?:local|device)submissiontime"
)
_CLOCK_SKIP = re.compile(
    r"转存|副本|复核|迁移|源键|去重|复制|备份|镜像|重放|重复导入|同一(?:个)?(?:账号|账户|设备|终端|人)|"
    r"一人多|同一部手机|(?:账户|账号|设备|终端)(?:相同|一致)|相同(?:的)?(?:账户|账号|终端)|"
    r"批量(?:填|提|上|导入)|服务器|平台接收|统一(?:上报|上传|提交|定时)|自动(?:提交|确认)|"
    r"预设|预置|缺省|封顶|限时|强制提交|固定(?:时刻|时间点|秒数|时长)|"
    r"(?:设备|终端|账号|账户|记录端)(?:id|编号|号|标识)?(?:不明|不详|未知|缺失|未记录)|"
    r"server|bulk(?:upload|submit)|batch(?:upload|submit)|preset|copy|backup|replica|migration"
)


def _clock_excluded(text):
    # 区分以接收时间代替提交时间，以及明确声明另存接收时间。
    text = re.sub(r"(?:未|不)(?:以|用|采用)(?:服务器|平台)的?接收(?:时间|时刻)(?:替换|覆盖|代替)提交(?:时间|时刻)|"
                  r"(?:平台|服务器)的?接收(?:时刻|时间)(?:另行|单独|另)(?:记录|保存|留存)", "", text)
    return _excluded(text) or _affirmed(_CLOCK_SKIP, text)


def _clock_context(units, at, label, local):
    """按印刷表号接回被解析为题注的说明句。仅本表的说明可证明个人、终端和账户独立。"""
    if at is not None:
        if at and label:
            u = units[at - 1]
            ref = _TABLE.match(u.text)
            if (not u.unread and u.page == units[at].page and u.kind == KIND_TABLE_CAPTION
                    and ref and set(_TABLE.findall(u.text)) == {label[1]}
                    and re.match(r"\s*(?:把|将|列出|比较|中|所示|展示|并列|记录了)", u.text[ref.end():])):
                local += " " + _norm(u.text)
                at -= 1
        for u in units[at + 1:at + 4]:
            if u.unread or u.page != units[at].page or u.kind == KIND_HEADING:
                break
            if u.kind == KIND_TABLE_CAPTION:
                if label and _TABLE.findall(u.text) == [label[1]]:
                    continue
                break
            if _TABLE.search(u.text):
                break
            local += " " + _norm(u.text)
    if _clock_excluded(local) or not all(_affirmed(p, local) for p in (_CLOCK_PERSON, _INDEPENDENT)):
        return
    prior = _background(units, at) if at is not None else ""
    # 仅当导出说明明确排除练习账户时，忽略前文对操作教学的描述。
    if re.search(r"(?:练习|演示|培训)(?:账号|账户)[^。；;]{0,24}"
                 r"(?:(?<!未)(?<!不)(?<!没有)(?:排除|剔除)|不纳入)", prior):
        prior = re.sub(r"(?:演示|练习|培训)(?:账号|账户|(?=时|一次|操作|使用))", "", prior)
    context = local + " " + prior
    if _clock_excluded(prior) or not _affirmed(_DIARY, context):
        return
    if (_affirmed(_LOCAL_STAMP, context) or
            (re.search(r"本地原始(?:条目|记录)", local) and re.search(r"原始提交(?:时刻|时间)", context))):
        return context


def _excluded(text):
    return any(_affirmed(pattern, text) for pattern in (_EXCEPTION, _ASSAY_EXCEPTION, _SKIP))


def _document_title(text):
    # 总标题末尾的“汇总”也可指汇编个体明细。组统计、表内汇总仍排除。
    return text if _AGGREGATE.search(text) else re.sub(r"(?:汇总(?:报告)?|summary)$", "", text)


def _background(units, at):
    """只回看本节和相邻的采集说明。遇到另一张表、独立研究或不可读段落即止。"""
    parts, headings = [], 0
    for i in range(at - 1, max(at - 16, -1), -1):
        u = units[i]
        if u.unread or u.kind == KIND_TABLE_CAPTION:
            break
        text = _norm(u.text)
        if u.kind == KIND_HEADING:
            if _OTHER_SCOPE.search(text):
                break
            headings += 1
            if headings > 2 and i != 0:
                break
        if u.kind != KIND_FOOTNOTE and not _TABLE.search(u.text):
            parts.append(_document_title(text) if i == 0 else text)
    return " ".join(reversed(parts))


def _nearby(units, at):
    """题注可在表前或表后。表后普通段落可能引出下一张表，须有明确指代。"""
    for direction, limit in ((-1, 3), (1, 2)):
        for distance in range(1, limit + 1):
            i = at + direction * distance
            if not 0 <= i < len(units):
                break
            u = units[i]
            if u.unread or u.page != units[at].page or u.kind == KIND_TABLE_CAPTION:
                break
            if direction < 0 and u.kind == KIND_FOOTNOTE:
                break
            if direction > 0 and u.kind != KIND_FOOTNOTE and not re.match(
                    r"^(?:本表|上表|表注|注[:：])", u.text.strip()):
                break
            if not _TABLE.search(u.text):
                yield _document_title(_norm(u.text)) if i == 0 else _norm(u.text)
            if u.kind == KIND_HEADING:
                break


def _diary_contexts(doc, tables):
    """先把“日记”绑定到本表，再用标题或手机自评方法补全电子采集背景。"""
    units = [u for u in doc.units if u.kind in
             (KIND_HEADING, KIND_PARAGRAPH, KIND_TABLE_CAPTION, KIND_FOOTNOTE)]
    positions = {u.unit_id: i for i, u in enumerate(units) if u.unit_id and not u.unread}
    captions, references, notes = defaultdict(list), defaultdict(list), defaultdict(list)
    title = _norm(units[0].text) if units and units[0].kind in (KIND_HEADING, KIND_PARAGRAPH) else ""
    for i, u in enumerate(units):
        if u.unread:
            continue
        if u.kind == KIND_TABLE_CAPTION:
            captions[u.page, _norm(u.text)].append(i)
        elif u.kind in (KIND_PARAGRAPH, KIND_FOOTNOTE):
            numbers = set(_TABLE.findall(u.text))
            for number in numbers:
                references[number].append((u, len(numbers)))
            if not numbers and u.kind == KIND_FOOTNOTE:
                notes[u.page].append(_norm(u.text))
    seen = set()
    for table in tables:
        if id(table) in seen or not table.cell_ids:
            continue
        seen.add(id(table))
        at = positions.get(table.unit_id)
        choices = captions[table.page, _norm(table.caption)]
        if at is None and len(choices) == 1:
            at = choices[0]
        parts = [_norm(s) for s in (table.caption, *table.header)]
        titles = table.scope_title.split(" / ")
        if at is not None:
            titles.append(units[at].section or "")
            parts.extend(_nearby(units, at))
        else:
            parts.extend(notes[table.page])
        scopes = {_section_scope(text) for text in titles} - {""}
        parts.extend(_document_title(title) if _norm(s) == title else _norm(s) for s in titles)
        # 仅使用原稿表号。内部物理序号可以与手稿中的表号不同。
        label = _TABLE.search(table.caption)
        if label and table.printed_label != "":
            for u, count in references[label[1]]:
                scope = _section_scope(u.section or "")
                if scope and scope not in scopes:
                    continue
                text = _norm(u.text)
                if count == 1 or _excluded(text):
                    parts.append(text)
        local = " ".join(parts)
        if any(_CLOCK.fullmatch(_norm(h)) for h in table.header):
            clock_context = _clock_context(units, at, label if table.printed_label != "" else None, local)
            if clock_context:
                yield table, clock_context
            continue
        if _excluded(local):
            continue
        explicit = _affirmed(_DIARY, local)
        if not explicit and not _affirmed(_SHORT_NAME, local):
            continue
        prior = _background(units, at) if at is not None else ""
        electronic = _affirmed(_DIARY, prior) or (
            _affirmed(_MOBILE, prior) and _affirmed(_SELF_REPORT, prior) and _MEASURE.search(prior))
        if (explicit or electronic) and not (electronic and _excluded(prior)):
            yield table, local


def _cadence(text):
    if text in ("daily", "nightly", "weekly", "morning", "evening"):
        return text
    return {"日": "daily", "天": "daily", "晚": "nightly", "夜": "nightly", "晨": "morning",
            "早": "morning", "周": "weekly", "次": "each"}[text[-1]]


def _unit(label):
    if not label:
        return ""
    if label in {"毫秒", "ms"}:
        return "ms"
    if label.startswith(("分", "min")):
        return "min"
    return "s"


@dataclass(frozen=True, slots=True)
class _Columns:
    subject: int
    score: int
    duration: int
    when: int | None
    unit: str
    unit_col: int | None
    scope: tuple[int, ...]
    origins: tuple[int, ...]
    clock: int | None = None
    terminal: int | None = None
    account: int | None = None

    @property
    def evidence(self):
        cols = (self.subject, self.score, self.duration, self.when, self.clock, self.terminal, self.account)
        return tuple(dict.fromkeys(c for c in cols if c is not None))


def _columns(headers, context):
    subjects, scores, durations, times, scope, origins, units = [], [], [], [], [], [], []
    clocks = [c for c, text in enumerate(headers) if _CLOCK.fullmatch(text)]
    terminals, accounts = [], []
    cadence = set()
    unit = ""
    for c, text in enumerate(headers):
        suffix = _UNIT_SUFFIX.search(text)
        label = next(filter(None, suffix.groups())) if suffix else ""
        base = _CADENCE.sub("", text[:suffix.start()] if suffix else text)
        if c in clocks:
            continue
        if clocks and _TERMINAL.fullmatch(text):
            terminals.append(c)
        elif clocks and _ACCOUNT.fullmatch(text):
            accounts.append(c)
        elif (_SUBJECT.fullmatch(text) or re.fullmatch(r"(?:参与者|主体)(?:编号|编码|id|号)?", text)):
            if text == "id" and not _PERSON.search(context):
                return
            subjects.append(c)
        elif text == "编号" and _PERSON.search(context):
            subjects.append(c)
        elif _WHEN.fullmatch(text.removesuffix("序列")) or (clocks and text in {"观察日", "观察日期", "observationday"}):
            times.append(c)
        elif _UNIT_COLUMN.fullmatch(text):
            units.append(c)
            scope.append(c)
        elif (_SCORE.fullmatch(base) or (clocks and re.fullmatch(
                r"(?:滑条|滑块|量表|症状)?终值|最终评分|(?:slider)?finalvalue", base))) and label in {"", "分"}:
            scores.append(c)
        elif (_DURATION.fullmatch(base) and base not in {"time", "times"}
              or label and re.fullmatch(r"(?:答题|作答|填答|填写|填报|完成)时间", base)):
            if base.endswith(("time", "times")) and not label:
                return
            durations.append(c)
            unit = _unit(label) or ("s" if base.endswith("秒数") else "")
        elif _ORIGIN.fullmatch(text):
            origins.append(c)
        elif not _ROW_NOTE.fullmatch(text) and not _METADATA.fullmatch(text):
            scope.append(c)
        if c in scores or c in durations:
            cadence.update(_cadence(m) for m in _CADENCE.findall(text))
    declared = {_unit(label) for label in _STATED_UNIT.findall(context)}
    if declared:
        if len(declared) > 1 or (unit and unit not in declared):
            return
        unit = declared.pop()
    if clocks:
        if (len(clocks) != 1 or len(times) != 1 or len(terminals) != 1 or len(accounts) > 1
                or (unit and unit != "s")
                or (not subjects and not _affirmed(_DISTINCT_DEVICES, context))
                or (not accounts and not _affirmed(_DISTINCT_ACCOUNTS, context))):
            return
        if not subjects:
            subjects = terminals
    if (len(subjects) == len(scores) == len(durations) == 1 and len(times) <= 1 and len(units) <= 1
            and len(cadence - {"each"}) <= 1):
        return _Columns(subjects[0], scores[0], durations[0], times[0] if times else None,
                        unit, units[0] if units else None, tuple(scope), tuple(origins),
                        clocks[0] if clocks else None, terminals[0] if terminals else None,
                        accounts[0] if accounts else None)


def _time(text):
    raw = _norm(text)
    day = _DAY.fullmatch(raw)
    if day:
        return (day[1] or "") + (day[3] or ""), int(day[2])
    if re.fullmatch(r"[0-9]{4}([-/.])[0-9]{2}\1[0-9]{2}", raw):
        try:
            return "date", date.fromisoformat(re.sub(r"[/.]", "-", raw)).toordinal()
        except ValueError:
            return None


def _values(text, *, duration=False, unit=""):
    """保留数值原有小数位。只接受完整数字序列和相容的显式单位。"""
    raw = normalize("NFKC", text).casefold().strip()
    if (raw.startswith("[") and raw.endswith("]")) or (raw.startswith("(") and raw.endswith(")")):
        raw = raw[1:-1].strip()
    raw = re.sub(rf"(?<=\d)\s+(?={_UNIT})", "", raw)
    numbers = []
    units = set()
    for value in _SPLIT.split(raw):
        token = _VALUE.fullmatch(value)
        if not token:
            return None
        if duration:
            inline = _unit(token[2])
            if Decimal(token[1]) <= 0 or (unit and inline and inline != unit):
                return None
            units.add(unit or inline)
        elif token[2] not in (None, "分"):
            return None
        numbers.append(token[1])
    if len(units) > 1:
        return None
    return tuple(numbers), next(iter(units), "")


@dataclass(slots=True)
class _Profile:
    rows: tuple[int, ...]
    points: tuple
    origins: frozenset
    clocks: tuple[str, ...] = ()


def _profile(table, cols, rows, counts):
    """整段参与核对。任一行含缺项、重复时点或来源不明时，跳过这个编号。"""
    if (len(rows) > 1 and cols.when is None
            or len({_norm(table.rows[r - 1][cols.subject]) for r in rows}) > 1):
        return
    keys = (*cols.evidence, *cols.scope, *cols.origins)
    points, origins, scopes = {}, set(), set()
    clocked = cols.clock is not None
    clocks = {}
    if clocked and len(rows) < _MIN_CLOCK_POINTS:
        return
    for r in rows:
        row = table.rows[r - 1]
        for c in keys:
            loc = table.cell_ids.get((r, c))
            if not loc or counts[loc] != 1 or not row[c].strip() or _MISSING.fullmatch(_norm(row[c])):
                return
        reject = _clock_excluded if clocked else _excluded
        if any(reject(_norm(value)) for c, value in enumerate(row) if c not in cols.evidence and value):
            return
        scope = tuple(_norm(row[c]) for c in cols.scope)
        scopes.add(scope)
        if len(scopes) > 1:
            return
        origins.update((c, _comparison_id(row[c])) for c in cols.origins)
        unit = cols.unit
        if cols.unit_col is not None:
            label = _norm(row[cols.unit_col])
            if not re.fullmatch(_UNIT, label) or (unit and unit != _unit(label)):
                return
            unit = _unit(label)
        scores = _values(row[cols.score])
        times = _values(row[cols.duration], duration=True, unit=unit)
        if not scores or not times or len(scores[0]) != len(times[0]):
            return
        size = len(scores[0])
        if len(rows) > 1 and size != 1:
            return
        if cols.when is None:
            axis = [("order", n) for n in range(1, size + 1)]
        elif size == 1:
            axis = [_time(row[cols.when])]
        else:
            axis = [_time(label) for label in _SPLIT.split(normalize("NFKC", row[cols.when]).strip())]
        if len(axis) != size:
            return
        for key, score, duration in zip(axis, scores[0], times[0]):
            if key is None or key in points:
                return
            if clocked:
                stamp = _norm(row[cols.clock])
                if not _STAMP.fullmatch(stamp) or times[1] != "s":
                    return
                clocks[key] = stamp
            points[key] = (score, duration, times[1], scope, r)
    minimum = _MIN_CLOCK_POINTS if clocked else _MIN_POINTS
    if len(points) < minimum or len({k[0] for k in points}) > 1 or len({p[2] for p in points.values()}) > 1:
        return
    if clocked and (len(set(clocks.values())) < _MIN_VALUES or len({s[-2:] for s in clocks.values()}) < 2):
        return
    pairs = Counter((Decimal(s), Decimal(d)) for s, d, *_ in points.values())
    if (len(pairs) < minimum or 2 * max(pairs.values()) > len(points)
            or len({s for s, _ in pairs}) < _MIN_VALUES
            or len({d for _, d in pairs}) < _MIN_VALUES):
        return
    ordered = sorted(points)
    signature = tuple((key, *points[key][:-1]) for key in ordered)
    return _Profile(tuple(points[key][-1] for key in ordered), signature, frozenset(origins),
                    tuple(clocks[key] for key in ordered) if clocked else ())


def _clock_evidence(table, cols, left, right):
    """取前两日的三字段双侧原格，保留日别和编号供逐格定位。"""
    refs, examples = [], []
    score_label = "终值" if "终值" in table.header[cols.score] else "评分"
    ids = [_Cell(table, p.rows[0], cols.subject).text for p in (left, right)]
    for i in range(2):
        day = _Cell(table, left.rows[i], cols.when).text
        _, score, seconds, *_ = left.points[i]
        examples.append(f"{day}均于 {left.clocks[i]} 提交，{score_label} {score}，用时 {seconds} 秒")
        for c, field in ((cols.clock, "本机提交时刻"), (cols.score, score_label), (cols.duration, "作答用时")):
            for code, profile in zip(ids, (left, right)):
                r = profile.rows[i]
                label = _Cell(table, r, cols.when).text
                refs.append(_Cell(table, r, c).source(f"{code} {label}的{field}"))
    label = "终端标识" if cols.terminal == cols.subject else "受试者编号"
    reason = (f"{label} {ids[0]} 与 {ids[1]} 对应两人独立填写的电子日记。"
              f"{len(left.points)} 个观察日的本机提交时刻、{score_label}和作答用时逐日相同。"
              f"{'。'.join(examples)}。请核对终端及账户对应关系、原始日记与本地提交日志。")
    return refs, reason


def _score_evidence(table, cols, left, right):
    a, b = left.rows[0], right.rows[0]
    sources = []
    for c, label in ((cols.score, "评分"), (cols.subject, "编号"), (cols.duration, "作答耗时"),
                     (cols.when, "记录时点")):
        if c is not None:
            sources.append(_Cell(table, a, c).source(f"记录一的{label}"))
            sources.append(_Cell(table, b, c).source(f"记录二的{label}"))
    if left.rows[-1] != a:
        for c, label in ((cols.score, "评分"), (cols.duration, "作答耗时")):
            sources.append(_Cell(table, left.rows[-1], c).source(f"记录一的末次{label}"))
            sources.append(_Cell(table, right.rows[-1], c).source(f"记录二的末次{label}"))
    examples = []
    for idx, order in ((0, "首次"), (-1, "末次")):
        _, score, duration, unit, _ = left.points[idx]
        if cols.when is not None and left.rows[0] != left.rows[-1]:
            order = _Cell(table, left.rows[idx], cols.when).text
        suffix = {"": "", "s": " 秒", "min": " 分钟", "ms": " 毫秒"}[unit]
        examples.append(f"{order}评分 {score}、耗时 {duration}{suffix}")
    code_a, code_b = (_Cell(table, r, cols.subject).text for r in (a, b))
    reason = (f"编号 {code_a} 与 {code_b} 的电子日记共列出 {len(left.points)} 个时点，"
              f"评分与作答耗时的显示值逐次相同（{'，'.join(examples)}）。"
              "请核对原始日记、受试者编号对应关系及采集日志。")
    return sources, reason


def _finding(result, table, cols, left, right):
    evidence = _clock_evidence if cols.clock is not None else _score_evidence
    sources, reason = evidence(table, cols, left, right)
    item = make_finding(
        direction="AI25", local_id=f"AI25-{len(result.findings)+1:04d}", rule_id="AI25-DIARY-REUSE",
        severity=SEVERITY_WARNING, category="数据完整性", min_tier="standard",
        source=sources[0], related=sources[1:], reason=reason,
    )
    # 仅在本机用于合并证据。两人核实过的记录列与表头，不扩至整行或整表。
    item["profileCellIds"] = sorted({
        loc for r in (0, *left.rows, *right.rows) for c in cols.evidence
        if (loc := table.cell_ids.get((r, c)))
    })
    if cols.clock is not None:
        item["diaryClock"] = True
    result.findings.append(item)


def _clock_origins(table, cols, subjects):
    """一人一端，账号可见时也须一一对应。只有终端号的并列表须恰好两端。"""
    if cols.subject == cols.terminal and len(subjects) != 2:
        return False
    for c in {cols.subject, cols.terminal, cols.account}:
        if c is None:
            continue
        seen = set()
        for rows in subjects.values():
            codes = {_identifier(table.rows[r - 1][c]) for r in rows}
            if len(codes) != 1:
                return False
            code = codes.pop()
            identity = re.sub(r"(?<=[a-z])\.(?=\d)", "", _comparison_id(code))
            if (not code or _NON_SUBJECT.match(code)
                    or re.match(r"(?:unknown|missing|null|na|none|temp)[-_.]?\d", code)
                    or not re.search(r"[1-9]", code) or identity in seen):
                return False
            seen.add(identity)
    return True


def _compare(result, table, cols):
    counts = Counter(table.cell_ids.values())
    if cols.clock is not None and any(not table.cell_ids.get((0, c)) for c in cols.evidence):
        return
    if any(counts[loc] != 1 for c in cols.evidence if (loc := table.cell_ids.get((0, c)))):
        return
    subjects = defaultdict(list)
    for r, row in enumerate(table.rows, 1):
        code = _identifier(row[cols.subject])
        if code and not _NON_SUBJECT.match(code):
            subjects[re.sub(r"(?<=[a-z])\.(?=\d)", "", _comparison_id(code))].append(r)
        elif cols.clock is not None:
            return
    if cols.clock is not None and not _clock_origins(table, cols, subjects):
        return
    seen, reported = defaultdict(dict), set()
    for rows in subjects.values():
        profile = _profile(table, cols, rows, counts)
        if not profile:
            continue
        signature = (len(rows) == 1, profile.points, profile.clocks)
        if signature in reported:
            continue
        group = seen[signature]
        match = next((p for p in group.values() if p.origins.isdisjoint(profile.origins)), None)
        if match:
            _finding(result, table, cols, match, profile)
            reported.add(signature)
        else:
            group.setdefault(profile.origins, profile)


def check_diary_audit(doc: DocumentText, tables: list[ParsedTable]) -> CheckResult:
    """单稿内按物理表核对，不跨表连接编号或截取重合片段。"""
    result = CheckResult("AI25")
    candidates = [t for t in tables if len(t.rows) >= 2 and len(t.header) >= 3
                  and any(re.search(r"评分|得分|分数|分值|总分|score|终值|finalvalue", _norm(h)) for h in t.header)]
    if not candidates:
        return result
    skipped = 0
    for table, context in _diary_contexts(doc, candidates):
        headers = [_norm(h) for h in table.header]
        if any(len(row) != len(headers) for row in table.rows):
            continue
        cols = _columns(headers, context)
        if not cols:
            continue
        if table.merged_cells:
            skipped += 1
            continue
        _compare(result, table, cols)
    if skipped:
        result.notes.append(f"电子日记核对有 {skipped} 张表涉及合并单元格，已跳过这些表的比较。")
    return result
