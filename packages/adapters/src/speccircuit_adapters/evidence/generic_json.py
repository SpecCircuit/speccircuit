"""Strict, bounded generic JSON report normalization.

Accepted shape, and nothing else::

    {"schemaVersion": 1, "status": "passed" | "failed",
     "checks": [{"name": "<str>", "status": "passed" | "failed" | "skipped"}, ...]}

Nesting depth, duplicate keys, unknown keys, and any field that could masquerade as a
claim-support assessment, gate decision, or human review decision are refused with an
explicit parse error code. Parsing never raises on content.
"""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from speccircuit_core.execution import ArtifactRef
from speccircuit_verification import ReportSummary

from ._bounds import ReportBounds, bounded_failure_names, sanitize_name

MAX_JSON_DEPTH = 8
_TOP_LEVEL_KEYS = frozenset({"schemaVersion", "status", "checks"})
_CHECK_KEYS = frozenset({"name", "status"})
_TOP_STATUSES = frozenset({"passed", "failed"})
_CHECK_STATUSES = frozenset({"passed", "failed", "skipped"})
# Keys that would let repository output impersonate the kernel's own record layers.
_FORBIDDEN_FIELDS = frozenset(
    {
        "assessment",
        "assessments",
        "claimsupport",
        "claimsupportassessment",
        "claimassessment",
        "gate",
        "gates",
        "gatedecision",
        "gatestatus",
        "checkgatedecision",
        "humandecision",
        "humanreview",
        "humanreviewdecision",
        "reviewdecision",
        "requirementssatisfied",
        "requirementsatisfied",
        "supported",
        "contradicted",
        "inconclusive",
        "blocked",
        "policydenied",
        "authority",
        "digest",
        "decision",
        "decisionid",
        "evidenceid",
        "assessmentid",
    }
)
_KEY_NORMALIZER = re.compile(r"[^a-z0-9]")


class _Rejected(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _normalized_key(key: str) -> str:
    return _KEY_NORMALIZER.sub("", key.casefold())


def _scan_depth(text: str, limit: int) -> None:
    """Linear pre-scan of bracket nesting outside strings; refuses depth over ``limit``."""

    depth = 0
    in_string = False
    escaped = False
    for character in text:
        if in_string:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
            continue
        if character == '"':
            in_string = True
        elif character in "[{":
            depth += 1
            if depth > limit:
                raise _Rejected("json_too_deep")
        elif character in "]}":
            depth -= 1


def _pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    seen: set[str] = set()
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in seen:
            raise _Rejected("json_duplicate_key")
        seen.add(key)
        if _normalized_key(key) in _FORBIDDEN_FIELDS:
            raise _Rejected("json_forbidden_field")
        result[key] = value
    return result


def _reject_forbidden(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if _normalized_key(str(key)) in _FORBIDDEN_FIELDS:
                raise _Rejected("json_forbidden_field")
            _reject_forbidden(item)
    elif isinstance(value, list):
        for item in value:
            _reject_forbidden(item)


def _validate(document: Any, bounds: ReportBounds) -> tuple[list[dict[str, Any]], str]:
    if not isinstance(document, dict):
        raise _Rejected("json_schema_violation")
    _reject_forbidden(document)
    if set(document) != _TOP_LEVEL_KEYS:
        raise _Rejected("json_schema_violation")
    version = document["schemaVersion"]
    if isinstance(version, bool) or not isinstance(version, int) or version != 1:
        raise _Rejected("json_schema_violation")
    status = document["status"]
    if not isinstance(status, str) or status not in _TOP_STATUSES:
        raise _Rejected("json_schema_violation")
    checks = document["checks"]
    if not isinstance(checks, list):
        raise _Rejected("json_schema_violation")
    if len(checks) > bounds.max_elements:
        raise _Rejected("json_too_many_elements")
    names: set[str] = set()
    for check in checks:
        if not isinstance(check, dict) or set(check) != _CHECK_KEYS:
            raise _Rejected("json_schema_violation")
        name = check["name"]
        if not isinstance(name, str) or not name.strip() or len(name) > bounds.max_name_length:
            raise _Rejected("json_schema_violation")
        if name in names:
            raise _Rejected("json_schema_violation")
        names.add(name)
        check_status = check["status"]
        if not isinstance(check_status, str) or check_status not in _CHECK_STATUSES:
            raise _Rejected("json_schema_violation")
    any_failed = any(check["status"] == "failed" for check in checks)
    if (status == "failed") != any_failed:
        raise _Rejected("json_status_mismatch")
    return checks, status


def parse_generic_json(
    content: bytes,
    *,
    path: str,
    artifact: ArtifactRef | None,
    state: Literal["present", "truncated"],
    bounds: ReportBounds,
) -> ReportSummary:
    """Normalize one strict generic JSON report; never raises on content."""

    def failure(code: str) -> ReportSummary:
        return ReportSummary(
            kind="json",
            path=path,
            state=state,
            parse_status="parse_failed",
            parse_error_code=code,
            artifact=artifact,
        )

    if len(content) > bounds.max_report_bytes:
        return failure("json_oversized")
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return failure("json_invalid_encoding")
    try:
        _scan_depth(text, MAX_JSON_DEPTH)
        document = json.loads(text, object_pairs_hook=_pairs_hook, parse_constant=_constant)
        checks, _status = _validate(document, bounds)
    except _Rejected as rejected:
        return failure(rejected.code)
    except RecursionError:
        return failure("json_too_deep")
    except (ValueError, TypeError):
        return failure("json_malformed")

    failed_names = [
        sanitize_name(str(check["name"]), bounds) for check in checks if check["status"] == "failed"
    ]
    failure_names, truncated = bounded_failure_names(failed_names, bounds)
    return ReportSummary(
        kind="json",
        path=path,
        state=state,
        parse_status="parsed",
        tests=len(checks),
        failures=len(failed_names),
        errors=0,
        skipped=sum(1 for check in checks if check["status"] == "skipped"),
        failure_names=failure_names,
        failure_names_truncated=truncated,
        artifact=artifact,
    )


def _constant(name: str) -> Any:
    raise _Rejected("json_malformed")


__all__ = ["MAX_JSON_DEPTH", "parse_generic_json"]
