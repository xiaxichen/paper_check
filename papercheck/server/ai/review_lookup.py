"""Read-only projection of an already authorized review plan; no external source."""
from __future__ import annotations

from dataclasses import dataclass
import re
from .semantic import safe_text

MAX_READS = 12
_MAX_OFFSET = 2**31-1
_CELL = re.compile(r"[A-Za-z]{1,3}[1-9][0-9]{0,6}")
_PATH = re.compile(r"(?i)(?:[a-z][a-z0-9+.-]*://|[a-z]:[\\/]|(?:^|[\\/])\.\.(?:[\\/]|$)|^[/\\~])")
_FIELDS = {"targetId","file","page","section","sheet","position","ids","near",
           "radius","query","offset","limit"}


def _int(n, lowest=1, highest=_MAX_OFFSET):
    if type(n) is not int or not lowest <= n <= highest:
        raise ValueError("range")
    return n


def _text(value, maximum):
    if not isinstance(value,str) or _PATH.search(value):
        raise ValueError("selector")
    return safe_text(value,limit=maximum)


def _file(value):
    if isinstance(value,str) and re.fullmatch("M[1-9][0-9]{0,2}",value):
        value=int(value[1:])
    return _int(value,0,200)


def _position(key):
    """Canonicalize only the address. Sheet names and scientific terms remain literal."""
    sheet, sep, suffix=key.rpartition("!")
    if sep and _CELL.fullmatch(suffix):
        return sheet+"!"+suffix.upper()
    return key


def _sheet(address):
    return address.rpartition("!")[0]


@dataclass(frozen=True)
class Selector:
    file: int|None = None
    page: int|None = None
    section: int|None = None
    sheet: str|None = None
    position: str|None = None

    @classmethod
    def parse(cls, request):
        data={}
        for key,check in (("file",_file),("page",_int),("section",_int),
                          ("sheet",lambda s:_text(s,128)),
                          ("position",lambda s:_position(_text(s,512)))):
            if key in request:
                data[key]=check(request[key])
        if "sheet" in data and _CELL.fullmatch(data.get("position","")):
            data["position"]=data["sheet"]+"!"+data["position"].upper()
        return cls(**data)

    def accepts(self, file, page, section, sheet):
        return ((self.file is None or self.file==file)
                and (self.page is None or self.page==page)
                and (self.section is None or self.section==section)
                and (self.sheet is None or self.sheet==sheet))


def _source(plan,part):
    return plan.sources[part.partition("P")[0]]


def _coordinates(plan,part):
    src=_source(plan,part)
    if part.startswith("M"):
        match=re.match(r"第 (\d+) 页",src.marker)
        return int(part[1:].partition("R")[0]),int(match[1]) if match else 0,0,_sheet(src.marker)
    unit=src.unit
    if plan.format=="pdf":
        return 0,unit.page,0,""
    return 0,getattr(unit,"source_page",0),getattr(unit,"source_section",unit.page),""


def _by_position(plan,part,wanted):
    """Resolve real, present cells only. A hidden column inside a row range is absent."""
    src=_source(plan,part)
    if src.addresses and "!" in src.marker:
        sheet,_,cell = wanted.rpartition("!")
        if _sheet(src.marker)==sheet and _CELL.fullmatch(cell):
            for n,address in src.addresses.items():
                if cell==address and n in plan.row(part).get("columns",()):
                    return True,n
            return False,None
    return src.marker==wanted or plan.marker(part)==wanted,None


def _parts(request,plan,selector):
    keys=request.get("ids")
    near=request.get("near")
    if "ids" in request:
        if (not isinstance(keys,list) or not 0 < len(keys) <= MAX_READS
                or any(not isinstance(k,str) or k not in plan.fragments for k in keys)
                or any(k in request for k in ("near","query","radius","position"))):
            raise ValueError("ids")
        return list(dict.fromkeys(keys))
    if "near" in request:
        if not isinstance(near,str) or near not in plan.fragments or "position" in request:
            raise ValueError("near")
        radius=_int(request.get("radius",2),1,6)
        file,_,_,sheet=_coordinates(plan,near)
        parts=plan.material_parts if file else plan.main_parts
        center=near
        # Subdivided retries have their own IDs but keep the same immutable origin.
        while center in plan.extra_parts:
            center=plan.extra_parts[center]["parent"]
        i=parts.index(center)
        nearby=[]
        for p in parts[max(i-radius,0):i+radius+1]:
            document,_,_,tab=_coordinates(plan,p)
            if document==file and tab==sheet:
                nearby.append(near if p==center else p)
        return nearby
    if "radius" in request or not any(k in request for k in ("query","page","section","position","sheet","file")):
        raise ValueError("unsupported")
    return (*plan.main_parts,*plan.material_parts)


def _runs(plan, parts):
    """Yield only adjacent, selected ranges from the very same original unit."""
    owner,run=None,[]
    for part in parts:
        src=_source(plan,part)
        unit,text=plan.fragments[part]
        start=plan.offsets[part]
        end=start+len(text)
        if run and (owner is not src or run[-1][2]!=start):
            yield owner,run
            run=[]
        # Especially for a subdivided retry, do not fill gaps from the rest
        # of the paragraph merely because it exists in the local index.
        if (unit is not src.unit or start<0 or not text or not unit.text.startswith(text,start)
                or unit.fragment_ranges.get(part,(start,end))!=(start,end)):
            if run:
                yield owner,run
                run=[]
            continue
        owner=src
        run.append((part,start,end))
    if run:
        yield owner,run


def _ranges(src, run, column):
    """Only raw cells are evidence. Omit manufactured row delimiters and labels."""
    begin,end=run[0][1],run[-1][2]
    if not src.cells:
        yield begin,end,None,0
        return
    for col,(uid,value) in sorted(src.cells.items()):
        if column is not None and column!=col:
            continue
        bounds=src.unit.cell_ranges.get(uid)
        if bounds:
            left,right=bounds
            if (left<end and begin<right and 0<=left<right and
                    right-left==len(value) and src.unit.text.startswith(value,left)):
                yield max(begin,left),min(end,right),col,left


def _span(run, start, length, column, cell_start):
    """One counted hit. Coordinates are relative to the fragment or actual cell."""
    segments=[]
    for part,left,right in run:
        if left>=start+length:
            break
        if right<=start:
            continue
        a,b=max(start,left),min(start+length,right)
        piece={"id":part,"offset":a-(cell_start if column is not None else left),"length":b-a}
        if column is not None:
            piece["column"]=column
        segments.append(piece)
    if len(segments)==1:
        return segments[0]
    return {**segments[0],"length":length,"segments":segments}


def _match_ids(match):
    return [s["id"] for s in match["segments"]] if "segments" in match else [match["id"]]


def lookup(request,plan):
    """Paginate literal matches, including repeated occurrences in one passage."""
    missing={"status":"unavailable","ids":[]}
    try:
        if not isinstance(request,dict) or set(request)-_FIELDS:
            raise ValueError("fields")
        selector=Selector.parse(request)
        query=_text(request["query"],160) if "query" in request else None
        offset=_int(request.get("offset",0),0)
        limit=_int(request.get("limit",MAX_READS),1,MAX_READS)
        parts=_parts(request,plan,selector)
    except (ValueError,TypeError,KeyError):
        return {**missing,"reason":"请提供本轮有效的文件号、片段编号、位置或一段查找原文。"}
    eligible, addresses=[],set()
    chosen_column=None
    for part in parts:
        file,page,section,sheet=_coordinates(plan,part)
        if not selector.accepts(file,page,section,sheet):
            continue
        if selector.position:
            same,column=_by_position(plan,part,selector.position)
            if not same:
                continue
            addresses.add((file,part.partition("P")[0]))
            if len(addresses)>1:
                return {**missing,"reason":"该位置对应多份材料或多个位置，请同时指定文件号及工作表。"}
            chosen_column=column
            if column is not None:
                src=_source(plan,part)
                uid=src.cells[column][0]
                bounds=src.unit.cell_ranges.get(uid)
                if not bounds:
                    return {**missing,"reason":"该单元格的原始位置尚未核实。"}
                start=plan.offsets[part]
                if bounds[1]<=start or bounds[0]>=start+len(plan.fragments[part][1]):
                    continue
        eligible.append(part)
    matches=[]
    if query is None:
        selected=eligible[offset:offset+limit]
        total=len(eligible)
    else:
        total=0
        for src,run in _runs(plan,eligible):
            text=src.unit.text
            for begin,end,col,cell_start in _ranges(src,run,chosen_column):
                count=text.count(query,begin,end)
                previous=total
                total+=count
                if total<=offset or previous>=offset+limit or not count:
                    continue
                start=begin
                for i in range(min(count,offset+limit-previous)):
                    pos=text.find(query,start,end)
                    if previous+i>=offset:
                        matches.append(_span(run,pos,len(query),col,cell_start))
                    start=pos+len(query)
        selected=list(dict.fromkeys(p for match in matches for p in _match_ids(match)))
    if not selected:
        if total and offset>=total:
            return {**missing,"reason":"已到查询结果末尾。","total":total,"more":False}
        return {**missing,"reason":"本轮可读的授权范围内未找到对应内容。请核对文件号、位置或原文。"}
    next_offset=offset+(len(matches) if query else len(selected))
    result={"status":"completed","ids":selected,"total":total,"offset":offset,"limit":limit,
            "more":total>next_offset}
    if result["more"]:
        result["nextOffset"]=next_offset
    if selector.position:
        result["position"]=selector.position
    if chosen_column is not None:
        result["column"]=chosen_column
    if matches:
        result["matches"]=matches
    return result


def limit_lookup(row, allowed_ids):
    """In-place projection: never claim an omitted hit was read or skip it on the next page."""
    original=row["ids"]
    if all(k in allowed_ids for k in original):
        return
    split=False
    if "matches" in row:
        complete=[]
        for match in row["matches"]:
            if any(k not in allowed_ids for k in _match_ids(match)):
                split="segments" in match
                break
            complete.append(match)
        row["matches"]=complete
        selected=list(dict.fromkeys(p for m in complete for p in _match_ids(m)))
        count=len(complete)
    else:
        selected=[]
        for k in original:
            if k not in allowed_ids:
                break
            selected.append(k)
        count=len(selected)
    row.update(more=True,ids=selected)
    row["nextOffset"]=row.get("offset",0)+count
    row["reason"]=("本批容量有限，跨片命中未完整送达，仅保留此前的完整结果。"
                   if split else "本批容量有限，仅返回已包含在本批原文中的连续结果。")
    if not selected:
        row["status"]="unavailable"
