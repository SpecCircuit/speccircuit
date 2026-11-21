"""Strict, bounded JUnit XML normalization.

The parser is stdlib ``xml.etree.ElementTree.iterparse`` hardened by a pre-scan: any
``<!DOCTYPE`` or ``<!ENTITY`` declaration is refused before the expat parser sees the
bytes, so entity expansion and external references are never attempted. Processing
instructions are refused, element count and nesting depth are capped, and only UTF-8 or
ASCII encodings are accepted. Counts come from the ``<testcase>`` elements actually
present; suite attributes are never trusted.
"""

from __future__ import annotations

import re
from io import BytesIO
from typing import Literal
from xml.etree import ElementTree

from speccircuit_core.execution import ArtifactRef
from speccircuit_verification import ReportSummary

from ._bounds import ReportBounds, bounded_failure_names, sanitize_name

_DECLARATION = re.compile(rb"^\s*<\?xml\b(?P<attributes>[^>]*)\?>", re.DOTALL)
_ENCODING = re.compile(rb"""encoding\s*=\s*["']([^"']*)["']""", re.IGNORECASE)
_SUPPORTED_ENCODINGS = frozenset({"utf-8", "utf8", "ascii", "us-ascii"})
_ROOTS = frozenset({"testsuites", "testsuite"})
_FORBIDDEN_MARKUP = (b"<!DOCTYPE", b"<!ENTITY")
_UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff")


def _failed(
    code: str,
    *,
    path: str,
    artifact: ArtifactRef | None,
    state: Literal["present", "truncated"],
) -> ReportSummary:
    return ReportSummary(
        kind="junit_xml",
        path=path,
        state=state,
        parse_status="parse_failed",
        parse_error_code=code,
        artifact=artifact,
    )


def _local_name(tag: object) -> str:
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1]


def _declared_encoding(content: bytes) -> str | None:
    match = _DECLARATION.match(content)
    if match is None:
        return None
    encoding = _ENCODING.search(match.group("attributes"))
    if encoding is None:
        return None
    return encoding.group(1).decode("ascii", errors="replace").strip().casefold()


def parse_junit(
    content: bytes,
    *,
    path: str,
    artifact: ArtifactRef | None,
    state: Literal["present", "truncated"],
    bounds: ReportBounds,
) -> ReportSummary:
    """Normalize one JUnit document into a ``ReportSummary``; never raises on content."""

    def failure(code: str) -> ReportSummary:
        return _failed(code, path=path, artifact=artifact, state=state)

    if len(content) > bounds.max_report_bytes:
        return failure("xml_oversized")
    upper = content.upper()
    if any(marker in upper for marker in _FORBIDDEN_MARKUP):
        return failure("xml_doctype_forbidden")
    if content.startswith(_UTF16_BOMS):
        return failure("xml_encoding_unsupported")
    declared = _declared_encoding(content)
    if declared is not None and declared not in _SUPPORTED_ENCODINGS:
        return failure("xml_encoding_unsupported")
    try:
        content.decode("utf-8")
    except UnicodeDecodeError:
        return failure("xml_encoding_unsupported")

    tests = 0
    failures = 0
    errors = 0
    skipped = 0
    names: list[str] = []
    elements = 0
    depth = 0
    root_checked = False
    try:
        for event, element in ElementTree.iterparse(
            BytesIO(content), events=("start", "end", "pi")
        ):
            if event == "pi":
                return failure("xml_processing_instruction_forbidden")
            if event == "start":
                elements += 1
                if elements > bounds.max_elements:
                    return failure("xml_too_many_elements")
                depth += 1
                if depth > bounds.max_depth:
                    return failure("xml_too_deep")
                if not root_checked:
                    root_checked = True
                    if _local_name(element.tag) not in _ROOTS:
                        return failure("junit_unexpected_root")
                continue
            depth -= 1
            if _local_name(element.tag) != "testcase":
                continue
            tests += 1
            child_names = {_local_name(child.tag) for child in element}
            if "error" in child_names:
                errors += 1
            elif "failure" in child_names:
                failures += 1
            elif "skipped" in child_names:
                skipped += 1
            if "error" in child_names or "failure" in child_names:
                name = sanitize_name(str(element.get("name") or ""), bounds)
                classname = str(element.get("classname") or "").strip()
                label = f"{sanitize_name(classname, bounds)}::{name}" if classname else name
                names.append(label[: bounds.max_name_length])
            element.clear()
    except ElementTree.ParseError:
        return failure("xml_malformed")
    except (ValueError, TypeError, RecursionError):
        return failure("xml_malformed")
    if not root_checked:
        return failure("xml_malformed")

    failure_names, truncated = bounded_failure_names(names, bounds)
    return ReportSummary(
        kind="junit_xml",
        path=path,
        state=state,
        parse_status="parsed",
        tests=tests,
        failures=failures,
        errors=errors,
        skipped=skipped,
        failure_names=failure_names,
        failure_names_truncated=truncated,
        artifact=artifact,
    )


__all__ = ["parse_junit"]
