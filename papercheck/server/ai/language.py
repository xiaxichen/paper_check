"""Exact term offsets are context for the model. Every original passage is preserved."""
from __future__ import annotations


def _word(char):
    return char.isascii() and (char.isalnum() or char == "_")


class TermIndex:
    """Case-sensitive matches against the dictionary frozen for this review."""

    def __init__(self, terms):
        self.root = {}
        for term in terms:
            node = self.root
            for char in term:
                node = node.setdefault(char, {})
            node[""] = True

    def ranges(self, text):
        if not self.root:
            return ()
        found = []
        for start, char in enumerate(text):
            if start and _word(char) and _word(text[start-1]):
                continue
            node = self.root.get(char)
            end = start + 1
            while node:
                if "" in node and (end == len(text) or not _word(text[end-1]) or not _word(text[end])):
                    found.append((start, end))
                if end == len(text):
                    break
                node = node.get(text[end])
                end += 1
        return tuple(found)


def prepare_language(doc, terms=(), styles=None):
    """Annotate literal spans only, without guessing which passages are code or prose."""
    if doc.language_ready:
        return
    index = TermIndex(terms) if terms else None
    doc.term_index = index
    if not isinstance(doc.units, (list, tuple)):
        doc.units = list(doc.units)
    for unit in doc.units:
        unit.term_ranges = index.ranges(unit.text) if index else ()
    doc.language_ready = True


def visible_terms(unit, text):
    """Only send strings already present in this exact authorized fragment."""
    return list(dict.fromkeys(unit.text[a:b] for a, b in unit.term_ranges if unit.text[a:b] in text))
