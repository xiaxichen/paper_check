"""Model-driven review. Parsing, coverage, provenance and display stay independent."""

from .units import DocumentText, TextUnit, build_units, load_plain_text
from .findings import CheckResult, make_finding, validate_candidate
from .ai07_review import aggregate_review

__all__ = ["DocumentText", "TextUnit", "build_units", "load_plain_text", "aggregate_review",
           "CheckResult", "make_finding", "validate_candidate"]
