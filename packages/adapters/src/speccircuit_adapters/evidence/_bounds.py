"""Shared bounds and text sanitation for evidence report parsers."""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass

# SARIF, secret-scanner semantics, and other evidence formats are demand-driven future
# scope; only bounded command results, strict generic JSON, and JUnit are normalized here.


@dataclass(frozen=True, slots=True)
class ReportBounds:
    """Hard limits applied while reading and parsing one report artifact."""

    max_report_bytes: int = 8 * 1024 * 1024
    max_elements: int = 200_000
    max_depth: int = 32
    max_failure_names: int = 50
    max_name_length: int = 500

    def __post_init__(self) -> None:
        for name in (
            "max_report_bytes",
            "max_elements",
            "max_depth",
            "max_failure_names",
            "max_name_length",
        ):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if self.max_failure_names > 50:
            raise ValueError("max_failure_names cannot exceed the ReportSummary bound of 50")
        if self.max_name_length > 500:
            raise ValueError("max_name_length cannot exceed the Label bound of 500")


def sanitize_name(value: str, bounds: ReportBounds) -> str:
    """Strip control characters, normalize, and cap the length of a hostile name."""

    cleaned = "".join(
        character
        for character in unicodedata.normalize("NFC", value)
        if unicodedata.category(character) not in {"Cc", "Cf", "Cs", "Co", "Cn"}
    ).strip()
    if not cleaned:
        cleaned = "<unnamed>"
    return cleaned[: bounds.max_name_length]


def bounded_failure_names(names: list[str], bounds: ReportBounds) -> tuple[tuple[str, ...], bool]:
    """Return sorted, de-duplicated, bounded failure names and a truncation marker."""

    ordered = sorted(set(names))
    truncated = len(ordered) > bounds.max_failure_names
    return tuple(ordered[: bounds.max_failure_names]), truncated


__all__ = ["ReportBounds", "bounded_failure_names", "sanitize_name"]
