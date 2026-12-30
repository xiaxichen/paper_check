"""Bounded traversal of reviewed OOXML tables in the original document order.

A row owns direct cell paragraphs, never the paragraphs of an inner table.
Members carry a human-readable ancestry and a separate internal table number.
Old reviews use their original table reader throughout.
"""
from __future__ import annotations

from copy import copy
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from lxml import etree

from .material_read import _W
from .models import ApiError
from .word_scope import has_text


MAX_DEPTH = 8
MAX_INNER_TABLES = 4096
MAX_GRID_WIDTH = 16_384
MAX_GRID_SLOTS = 2_000_000


def bound_version(task):
    """Reopen only the granted reader. Old histories predate this version field."""
    if (task.get("wordTablesVersion") != 2 or task.get("fullReview") is not True
            or not task.get("scopeGrant") or type(task.get("includeHidden")) is not bool):
        return 1
    from .review_scope import _grant
    try:
        return 2 if task["scopeGrant"] == _grant(task, task["includeHidden"]) else 1
    except (ApiError, ValueError, KeyError, TypeError):
        return 1


@dataclass(frozen=True)
class Address:
    # Positive ids are original body tables. A negative id is the ordinal of
    # an inner table; translate it only once the body table count is known.
    token: int
    path: str
    parent: int = 0
    parent_row: int = 0
    parent_col: int = 0
    ordinal: int = 0

    def number(self, body_tables):
        return self.token if self.token > 0 else body_tables - self.token

    def provenance(self, body_tables):
        if not self.parent:
            return {}
        parent = self.parent if self.parent > 0 else body_tables - self.parent
        return {"tablePath": self.path,
                "parentCell": {"tableNo": parent, "row": self.parent_row, "col": self.parent_col,
                               "innerTable": self.ordinal}}


@dataclass(frozen=True)
class Row:
    address: Address
    number: int
    width: int
    cells: tuple[tuple[int, Any], ...]
    gaps: tuple[str, ...]
    excluded: tuple[str, ...]

    @property
    def location(self):
        return f"{self.address.path} 第 {self.number} 行"


def child_path(title, row, col, ordinal):
    return f"{title} 第 {row} 行第 {col} 列内表 {ordinal}"


def verified_path(tables, no):
    """Reconstruct the path from physical parent coordinates, never free text."""
    if type(no) is not int or not 0 < no <= len(tables):
        raise ValueError("表格编号无效")
    current = tables[no - 1]
    chain = []
    while current.get("tablePath"):
        parent = current["parentCell"]
        if len(chain) >= MAX_DEPTH or not all(type(parent[k]) is int and parent[k]>0 for k in
                                               ("tableNo", "row", "col", "innerTable")):
            raise ValueError("内表位置无效")
        outer = parent["tableNo"]
        if current["tableNo"] != no or outer >= no:
            raise ValueError("内表层级无效")
        above = tables[outer - 1]
        if (above["tableNo"] != outer or len(above["data"]) < parent["row"] or
                len(above["data"][parent["row"] - 1]) < parent["col"]):
            raise ValueError("内表所属单元格无效")
        chain.append((parent,current["tablePath"]))
        no, current = outer, above
    if current.get("parentCell"):
        raise ValueError("内表缺少原文路径")
    path=f"表 {no}"
    for parent,expected in reversed(chain):
        path=child_path(path,parent["row"],parent["col"],parent["innerTable"])
        if path!=expected:
            raise ValueError("内表原文路径不符")
    return path if chain else ""


def reading_order(tables):
    """Interleave each table's rows with its children, preserving physical IDs."""
    children = defaultdict(list)
    for table in tables:
        if parent := table.get("parentCell"):
            children[parent["tableNo"],parent["row"]].append(table)

    def visit(table, depth):
        if depth > MAX_DEPTH:
            raise ValueError("内表层级无效")
        for row in range(len(table["data"])):
            yield table,row
            for child in children.get((table["tableNo"],row+1),()):
                yield from visit(child,depth+1)

    for table in tables:
        if not table.get("parentCell"):
            yield from visit(table,0)


def _number(node, path, default, low):
    element = node.find(path)
    if element is None:
        return default
    raw = element.get(_W + "val", "")
    if not raw.isdecimal() or len(raw) > 6 or not low <= int(raw) <= MAX_GRID_WIDTH:
        raise ValueError("表格网格无效")
    return int(raw)


def _coordinates(row):
    """Return physical column indices. gridSpan and vMerge are never copied as evidence."""
    width = _number(row, f"{_W}trPr/{_W}gridBefore", 0, 0)
    cells = []
    for tc in row.iterchildren(_W+"tc"):
        start = width+1
        width += _number(tc, f"{_W}tcPr/{_W}gridSpan", 1, 1)
        if width > MAX_GRID_WIDTH:
            raise ValueError("表格超宽")
        covered = False
        for name in ("vMerge", "hMerge"):
            merge = tc.find(f"{_W}tcPr/{_W}{name}")
            if merge is not None:
                value = merge.get(_W+"val", "continue")
                if value not in ("continue","restart"):
                    raise ValueError("合并标记无效")
                covered |= value == "continue"
        cells.append((start,tc,covered))
    width += _number(row, f"{_W}trPr/{_W}gridAfter", 0, 0)
    if width > MAX_GRID_WIDTH:
        raise ValueError("表格超宽")
    return width, cells


class WordTables:
    """One independent traversal per preflight, parse, material or preview."""

    def __init__(self, visibility):
        self.visibility = visibility
        self.nested = 0
        self.remaining = MAX_INNER_TABLES
        self.slots = 0

    def rows(self, row, table_no, row_no):
        yield from self._visit(self.visibility, row, Address(table_no, f"表 {table_no}"), row_no, 0)

    def _visit(self, visible, row, address, number, depth):
        gaps, excluded = [], []
        try:
            width, cells = _coordinates(row)
            if width > MAX_GRID_SLOTS - self.slots:
                raise ValueError("网格超过限制")
        except (ValueError, OverflowError):
            # Still process the containing field state for subsequent rows.
            visible.filter(row)
            yield Row(address,number,0,(),("表格网格、合并标记或列数异常，已跳过该行。",),())
            return
        self.slots += width
        candidates = []
        for column, tc, covered in cells:
            for i, table in enumerate(list(tc.iterchildren(_W+"tbl")),1):
                # Preserve the exact field position while filtering the outer
                # row. A hidden/revised row clears the marker. A field that
                # crosses it removes the run. Always remove it before any text
                # is read, even if it survives the visibility pass.
                if depth >= MAX_DEPTH or len(candidates) >= self.remaining or covered:
                    if has_text(table):
                        gaps.append("内表超过层级或数量上限，或位于合并延续格，请核对原件。")
                    tc.remove(table)
                    continue
                slot = etree.Element(_W+"p")
                run = etree.SubElement(slot,_W+"r")
                seal = etree.SubElement(run,_W+"t")
                seal.text="."
                tc.replace(table,slot)
                candidates.append((column, i, table, tc, slot, run, seal))
        missing, omitted = visible.filter(row)
        gaps.extend(missing)
        excluded.extend(omitted)
        children = []
        for col,i,table,tc,slot,run,seal in candidates:
            if slot.getparent() is tc:
                tc.remove(slot)
            if run.getparent() is not slot or seal.text != ".":
                continue
            if not any(True for _ in table.iterchildren(_W+"tr")):
                if has_text(table):
                    gaps.append("内表无可读表行，请人工核对。")
                continue
            if any(child.tag != _W+"tr" and has_text(child) for child in table):
                gaps.append("内表有未展开的修订或内容控件，请人工核对。")
            children.append((col,i,table))

        valid = []
        for col,tc,covered in cells:
            if covered:
                if has_text(tc):
                    gaps.append(f"第 {col} 列合并延续格含独立文字，请核对原件。")
                continue
            valid.append((col,tc))
        self.remaining -= len(children)
        yield Row(address,number,width,tuple(valid),tuple(dict.fromkeys(gaps)),tuple(dict.fromkeys(excluded)))
        for col,ordinal,table in children:
            self.nested+=1
            nested=Address(-self.nested, child_path(address.path,number,col,ordinal),
                           address.token,number,col,ordinal)
            local=copy(visible)
            local.field_depth=0
            for i,node in enumerate(table.iterchildren(_W+"tr"),1):
                yield from self._visit(local,node,nested,i,depth+1)
