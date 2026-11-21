"""Evidence normalization adapters: bounded command reports, strict JUnit, strict JSON.

Only these three formats are normalized. SARIF and other scanner formats are
demand-driven future scope.
"""

from ._bounds import ReportBounds
from .command import normalize_command_reports, normalize_report
from .generic_json import MAX_JSON_DEPTH, parse_generic_json
from .junit import parse_junit

__all__ = [
    "MAX_JSON_DEPTH",
    "ReportBounds",
    "normalize_command_reports",
    "normalize_report",
    "parse_generic_json",
    "parse_junit",
]
