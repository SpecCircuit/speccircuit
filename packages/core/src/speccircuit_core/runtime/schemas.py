"""Structured, immutable review result schemas."""

from __future__ import annotations

import re
from typing import Any, Literal, get_args

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

FindingCategory = Literal[
    "correctness",
    "missing_tests",
    "architecture",
    "performance",
    "security",
    "unclear_code",
    "reviewer_question",
    "conventions",
]
FindingSeverity = Literal["info", "low", "medium", "high", "critical"]
_VALID_CATEGORIES = frozenset(get_args(FindingCategory))
_LINE_RANGE = re.compile(r"^\s*(\d+)\s*(?:[-:]\s*(\d+)\s*)?$")
_TEMPLATE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
MAX_PROPOSED_CHECKS = 8
MAX_PROPOSAL_PARAMETERS = 16
MAX_CITATIONS = 12
MAX_SUMMARY_CHARS = 800
MAX_REPRODUCTION_CHARS = 2_000
CitationStatus = Literal["unchecked", "verified", "moved", "not_found", "undelivered"]
# Why product code kept a finding out of the reported list.
WithheldReason = Literal["unanchored", "unsupported"]


class ProposedCheck(BaseModel):
    """A reviewer's request to run one protected check template with typed parameters.

    This is a proposal only. The agent selects a template ID and scalar parameters; it
    cannot author shell, executables, expected output, policy, images, or environment.
    The verification kernel validates the selection against installed templates and
    denies anything unknown, so a proposal never executes on its own authority.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    template_id: str = Field(
        min_length=1,
        max_length=128,
        validation_alias=AliasChoices("template_id", "templateId", "template", "check"),
    )
    parameters: dict[str, str | int | bool] = Field(
        default_factory=dict,
        validation_alias=AliasChoices("parameters", "params", "arguments"),
    )

    @field_validator("template_id", mode="before")
    @classmethod
    def normalize_template_id(cls, value: Any) -> Any:
        if isinstance(value, str):
            value = value.strip()
            if _TEMPLATE_ID.fullmatch(value) is None:
                raise ValueError("template_id must be an identifier")
        return value

    @field_validator("parameters", mode="before")
    @classmethod
    def normalize_parameters(cls, value: Any) -> Any:
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError("parameters must be an object")
        if len(value) > MAX_PROPOSAL_PARAMETERS:
            raise ValueError("too many proposal parameters")
        normalized: dict[str, str | int | bool] = {}
        for key, item in value.items():
            if not isinstance(key, str) or _TEMPLATE_ID.fullmatch(key) is None:
                raise ValueError("parameter names must be identifiers")
            if isinstance(item, bool) or (isinstance(item, int) and not isinstance(item, bool)):
                normalized[key] = item
            elif isinstance(item, str):
                stripped = item.strip()
                if not stripped or len(stripped) > 4_096:
                    raise ValueError("parameter values must be non-empty bounded strings")
                normalized[key] = stripped
            else:
                raise ValueError("parameter values must be strings, integers, or booleans")
        return normalized


class Citation(BaseModel):
    """One `path:line` a finding relies on, with the code it quotes from that line.

    The reviewer writes path, line, and quote. ``status`` is set by product code after
    the review, by looking the quote up in the reviewed revision: ``verified`` when it
    is at or near the cited line, ``moved`` when it was found elsewhere (``line`` then
    holds the corrected line and ``cited_line`` the reviewer's), ``not_found`` when the
    quote is not in the file.

    ``precedent`` is the reviewer's claim that this existing line is what the finding's
    ``suggested_change`` is modeled on. It is checked like any other citation.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    path: str = Field(min_length=1, validation_alias=AliasChoices("path", "file"))
    line: int = Field(ge=1)
    quote: str = Field(
        min_length=1, max_length=400, validation_alias=AliasChoices("quote", "code", "text")
    )
    status: CitationStatus = "unchecked"
    cited_line: int | None = Field(default=None, ge=1)
    precedent: bool = False

    @field_validator("path", mode="before")
    @classmethod
    def normalize_path(cls, value: Any) -> Any:
        if isinstance(value, str):
            value = value.strip().removeprefix("./")
        return value

    @field_validator("quote", mode="before")
    @classmethod
    def normalize_quote(cls, value: Any) -> Any:
        # A quote is matched line by line, so keep only its first non-blank line.
        if isinstance(value, str):
            lines = [line.strip() for line in value.strip().splitlines() if line.strip()]
            value = lines[0][:400] if lines else ""
        return value


class ReviewFinding(BaseModel):
    """One normalized review finding."""

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    category: FindingCategory
    severity: FindingSeverity
    file: str | None = Field(default=None, validation_alias=AliasChoices("file", "path"))
    lines: tuple[int, int] | None = Field(
        default=None,
        validation_alias=AliasChoices("lines", "line", "line_range", "lineRange"),
    )
    explanation: str = Field(
        min_length=1,
        validation_alias=AliasChoices("explanation", "body", "message", "description"),
    )
    # The short, human version shown above the explanation; the explanation is its
    # "Details". Optional so older results and a model that omits it still validate.
    summary: str | None = Field(
        default=None, validation_alias=AliasChoices("summary", "short", "headline")
    )
    evidence: tuple[Citation, ...] = Field(
        default=(),
        validation_alias=AliasChoices("evidence", "citations", "references"),
    )
    # How to reproduce the defect by hand. Nothing executes it: it is a recipe, not a
    # result, and no finding text may claim a run that no verification evidence backs.
    reproduction: str | None = Field(
        default=None,
        validation_alias=AliasChoices("reproduction", "repro", "steps_to_reproduce"),
    )
    anchor: str | None = Field(
        default=None,
        validation_alias=AliasChoices("anchor", "changed_line", "changedLine"),
    )
    unverified: tuple[str, ...] = Field(
        default=(),
        validation_alias=AliasChoices("unverified", "not_verified", "notVerified"),
    )
    # Optional: the model sometimes states it only as prose in the explanation, and a
    # missing per-finding estimate must not discard the whole review.
    confidence: float | None = Field(default=None, ge=0, le=1)
    suggested_question: str | None = Field(
        default=None,
        validation_alias=AliasChoices("suggested_question", "suggestedQuestion", "question"),
    )
    suggested_change: str | None = Field(
        default=None,
        max_length=4_000,
        validation_alias=AliasChoices(
            "suggested_change", "suggestedChange", "suggestion", "fix"
        ),
    )
    # Optional typed selections of protected check templates. ``unverified`` prose stays
    # non-authoritative rationale; only these proposals can reach the verification kernel,
    # and the kernel still denies anything not installed.
    proposed_checks: tuple[ProposedCheck, ...] = Field(
        default=(),
        max_length=MAX_PROPOSED_CHECKS,
        validation_alias=AliasChoices("proposed_checks", "proposedChecks", "checks"),
    )

    @field_validator("proposed_checks", mode="before")
    @classmethod
    def normalize_proposed_checks(cls, value: Any) -> Any:
        if value is None:
            return ()
        if isinstance(value, dict):
            value = [value]
        if not isinstance(value, list | tuple):
            raise ValueError("proposed_checks must be a list")
        # A reviewer that writes a bare template name still proposes something typed.
        return tuple(
            {"template_id": item} if isinstance(item, str) else item for item in value
        )

    @field_validator("category", mode="before")
    @classmethod
    def normalize_category(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value
        normalized = value.strip().casefold().replace("-", "_").replace(" ", "_")
        mapped = {
            "clarity": "unclear_code",
            "convention": "conventions",
            "repository_convention": "conventions",
            "question": "reviewer_question",
            "tests": "missing_tests",
            "maintainability": "architecture",
            "maintainable": "architecture",
            "readability": "unclear_code",
            "style": "unclear_code",
            "documentation": "unclear_code",
            "docs": "unclear_code",
        }.get(normalized, normalized)
        # A single off-vocabulary label must not discard an otherwise-valid review:
        # coerce anything still unrecognized to the closest safe bucket.
        return mapped if mapped in _VALID_CATEGORIES else "unclear_code"

    @field_validator("severity", mode="before")
    @classmethod
    def normalize_severity(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value
        normalized = value.strip().casefold()
        return {"informational": "info", "warning": "medium"}.get(normalized, normalized)

    @field_validator("unverified", mode="before")
    @classmethod
    def normalize_unverified(cls, value: Any) -> Any:
        # The model often writes a single caveat as a bare string rather than a
        # list; keep it instead of failing the whole review over the container.
        if value is None:
            return ()
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list | tuple):
            return value
        return tuple(
            stripped
            for item in value
            if isinstance(item, str) and (stripped := item.strip())
        )

    @field_validator("evidence", mode="before")
    @classmethod
    def normalize_evidence(cls, value: Any) -> Any:
        if value is None:
            return ()
        if isinstance(value, dict):
            value = [value]
        if not isinstance(value, list | tuple):
            return value
        # Over-long or malformed citation lists must not discard the review.
        kept = []
        for item in value:
            if len(kept) == MAX_CITATIONS:
                break
            try:
                kept.append(Citation.model_validate(item))
            except ValueError:
                continue
        return tuple(kept)

    @field_validator("summary", mode="before")
    @classmethod
    def normalize_summary(cls, value: Any) -> Any:
        if isinstance(value, str):
            value = " ".join(value.split())
            if len(value) > MAX_SUMMARY_CHARS:
                value = value[: MAX_SUMMARY_CHARS - 1].rstrip() + "…"
            return value or None
        return value

    @field_validator(
        "file", "anchor", "suggested_question", "suggested_change", "reproduction", mode="before"
    )
    @classmethod
    def normalize_optional_text(cls, value: Any) -> Any:
        if isinstance(value, str):
            value = value.strip()
            return value or None
        return value

    @field_validator("reproduction", mode="after")
    @classmethod
    def bound_reproduction(cls, value: str | None) -> str | None:
        return value[:MAX_REPRODUCTION_CHARS] if value else value

    @field_validator("explanation", mode="before")
    @classmethod
    def normalize_explanation(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value

    @field_validator("lines", mode="before")
    @classmethod
    def normalize_lines(cls, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, bool):
            raise ValueError("lines must contain positive integers")
        if isinstance(value, int):
            value = (value, value)
        elif isinstance(value, str):
            match = _LINE_RANGE.fullmatch(value)
            if match is not None:
                start = int(match.group(1))
                value = (start, int(match.group(2) or start))
            else:
                # The model sometimes cites several ranges in one string
                # ("37-40, 68-74"), a comma list, or a unicode dash. Collapse
                # every cited line into the enclosing (min, max) span rather
                # than discarding the whole review over one loose field.
                numbers = [int(found) for found in re.findall(r"\d+", value)]
                if not numbers:
                    raise ValueError("lines must be an integer or an ordered range")
                value = (min(numbers), max(numbers))
        elif isinstance(value, dict):
            start = value.get("start_line", value.get("start"))
            end = value.get("end_line", value.get("end", start))
            value = (start, end)
        elif isinstance(value, list | tuple) and len(value) == 1:
            value = (value[0], value[0])
        if not isinstance(value, list | tuple) or len(value) != 2:
            raise ValueError("lines must contain a start and end line")
        start, end = value
        if (
            isinstance(start, bool)
            or isinstance(end, bool)
            or not isinstance(start, int)
            or not isinstance(end, int)
            or start < 1
            or end < start
        ):
            raise ValueError("lines must be positive and ordered")
        return start, end

    @property
    def body(self) -> str:
        """Compatibility name used by finding projections."""
        return self.explanation


FileVerdictValue = Literal["clean", "findings", "not_reviewed"]


class FileVerdict(BaseModel):
    """The reviewer's explicit verdict on one changed file it was asked to cover."""

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    path: str = Field(min_length=1, validation_alias=AliasChoices("path", "file"))
    verdict: FileVerdictValue = Field(validation_alias=AliasChoices("verdict", "status"))
    note: str | None = Field(
        default=None,
        max_length=1_000,
        validation_alias=AliasChoices("note", "reason", "rationale"),
    )

    @field_validator("path", mode="before")
    @classmethod
    def normalize_path(cls, value: Any) -> Any:
        if isinstance(value, str):
            value = value.strip().split(":", 1)[0].removeprefix("./")
        return value

    @field_validator("verdict", mode="before")
    @classmethod
    def normalize_verdict(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value
        normalized = value.strip().casefold().replace("-", "_").replace(" ", "_")
        return {
            "ok": "clean",
            "no_findings": "clean",
            "reviewed": "clean",
            "has_findings": "findings",
            "issues": "findings",
            "skipped": "not_reviewed",
            "unreviewed": "not_reviewed",
        }.get(normalized, normalized)

    @field_validator("note", mode="before")
    @classmethod
    def normalize_note(cls, value: Any) -> Any:
        if isinstance(value, str):
            value = value.strip()
            return value or None
        return value


class WithheldFinding(BaseModel):
    """A finding product code kept out of the reported list, and why.

    ``unanchored``: its anchor is not a line the pull request's diff shows.
    ``unsupported``: it cites evidence, and every citation is ``not_found`` or
    ``undelivered``.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    reason: WithheldReason
    finding: ReviewFinding


class ReviewResult(BaseModel):
    """Final structured output from a review agent."""

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    findings: tuple[ReviewFinding, ...] = Field(
        default=(), validation_alias=AliasChoices("findings", "issues", "results")
    )
    summary: str = Field(
        min_length=1, validation_alias=AliasChoices("summary", "overall_summary", "overview")
    )
    confidence: float = Field(
        ge=0,
        le=1,
        validation_alias=AliasChoices("confidence", "overall_confidence"),
    )
    file_verdicts: tuple[FileVerdict, ...] = Field(
        default=(),
        validation_alias=AliasChoices("file_verdicts", "fileVerdicts", "coverage"),
    )
    # Set by product code after the review, never taken from the model's answer.
    withheld: tuple[WithheldFinding, ...] = ()

    def verdict_paths(self, *, reviewed_only: bool = True) -> frozenset[str]:
        """Paths this result gave a verdict for (only clean/findings when reviewed_only)."""

        return frozenset(
            item.path
            for item in self.file_verdicts
            if not reviewed_only or item.verdict != "not_reviewed"
        )

    @field_validator("summary", mode="before")
    @classmethod
    def normalize_summary(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value
