"""Verification records: claims, targets, protected templates, plans, evidence, decisions.

Four status layers stay separate and are never collapsed into one another:

* executable evidence / check status (``CheckStatus``);
* claim-support assessment (``ClaimSupportStatus``) with evidence provenance;
* protected machine gate status (``GateStatus``) scoped to named requirements or
  publication policy;
* the human review decision, which is only referenced here and never produced.

Every record is frozen, rejects unknown fields, and digests its semantic content with
canonical JSON. Audit timestamps are excluded from deterministic digests.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Any, Literal, get_args

from pydantic import Field, StringConstraints, field_validator, model_validator

from speccircuit_core.execution import (
    ApprovedCommand,
    Argument,
    ArtifactRef,
    ContractModel,
    EnvironmentIdentity,
    EnvironmentSpec,
    ExpectedReport,
    GitObjectId,
    Identifier,
    Label,
    RelativePath,
    ReportKind,
    ReportState,
    ResourceLimits,
    Sha256Hex,
    SourceRevision,
    compute_digest,
    require_utc,
    validate_relative_posix_path,
)

VERIFICATION_SCHEMA_VERSION = 1
MAX_CLAIMS_PER_REQUEST = 64
MAX_PROPOSALS_PER_CLAIM = 8
MAX_CHECKS_PER_PLAN = 64
MAX_TEMPLATES_PER_PROFILE = 64
MAX_PARAMETERS_PER_TEMPLATE = 16
MAX_FAILURE_NAMES = 50

Text = Annotated[str, StringConstraints(min_length=1, max_length=4_000)]
RunId = Annotated[str, StringConstraints(min_length=1, max_length=256)]

CheckStatus = Literal[
    "queued",
    "running",
    "passed",
    "failed",
    "unsupported",
    "incomplete",
    "infrastructure_error",
    "policy_denied",
    "cancelled",
]
CHECK_STATUSES: tuple[CheckStatus, ...] = get_args(CheckStatus)
ClaimSupportStatus = Literal["supported", "contradicted", "inconclusive"]
CLAIM_SUPPORT_STATUSES: tuple[ClaimSupportStatus, ...] = get_args(ClaimSupportStatus)
GateStatus = Literal["requirements_satisfied", "blocked", "inconclusive", "policy_denied"]
GATE_STATUSES: tuple[GateStatus, ...] = get_args(GateStatus)
TargetKind = Literal["behavior", "step", "decision_branch", "loop", "outcome", "general"]
ClaimKind = Literal["defect", "conformance"]
ClaimOrigin = Literal["review_finding", "behavior_change"]
CheckKind = Literal["reproduction", "regression", "static", "generic"]
EvidenceKind = Literal["exit_code", "junit_xml", "json"]
Capability = Literal["network_egress", "credentials", "host_filesystem"]
ParameterType = Literal["string", "integer", "boolean", "relative_path", "identifier"]
ParameterValue = str | int | bool
CheckOrigin = Literal["profile_default", "requirement", "claim_proposal"]
CheckDisposition = Literal["execute", "denied", "unsupported"]
Severity = Literal["info", "low", "medium", "high", "critical"]
SEVERITY_ORDER: dict[str, int] = {
    "info": 0,
    "low": 1,
    "medium": 2,
    "high": 3,
    "critical": 4,
}
ReportParseStatus = Literal["parsed", "parse_failed", "not_parsed"]
EvidenceContributionKind = Literal["supports", "contradicts", "inconclusive"]
GateScopeKind = Literal["protected_requirement", "publication"]
RationaleCode = Literal[
    "check_required_by_requirement",
    "check_planned_from_profile_default",
    "check_planned_from_claim_proposal",
    "check_passed",
    "check_failed",
    "check_unsupported",
    "check_incomplete",
    "check_not_started",
    "process_signaled",
    "process_failed_without_report_failures",
    "resource_limit_exceeded",
    "wall_time_exceeded",
    "evidence_missing",
    "report_missing",
    "report_oversized",
    "report_unreadable",
    "report_truncated",
    "report_parse_failed",
    "report_empty",
    "output_truncated",
    "infrastructure_error",
    "policy_denied_capability",
    "policy_denied_unknown_template",
    "policy_denied_parameters",
    "policy_denied_repository",
    "policy_denied_check_budget",
    "policy_denied_environment",
    "cancelled",
    "claim_supported_by_reproduction",
    "claim_contradicted_by_counterexample",
    "claim_supported_by_conformance",
    "claim_contradicted_by_failure",
    "claim_inconclusive_no_evidence",
    "claim_inconclusive_conflicting_evidence",
    "claim_inconclusive_non_decisive_evidence",
    "gate_requirement_satisfied",
    "gate_requirement_blocked_by_failure",
    "gate_requirement_blocked_by_supported_defect",
    "gate_requirement_inconclusive",
    "gate_requirement_evidence_missing",
    "gate_requirement_policy_denied",
    "gate_publication_requirement_not_satisfied",
    "gate_publication_blocked_by_supported_defect",
    "gate_no_requirements_in_scope",
]
RATIONALE_CODES: tuple[RationaleCode, ...] = get_args(RationaleCode)

_PLACEHOLDER = re.compile(r"\{([A-Za-z0-9_]+)\}")


def _unique(values: tuple[str, ...], label: str) -> tuple[str, ...]:
    if len(values) != len(set(values)):
        raise ValueError(f"{label} must be unique")
    return values


def _sorted_unique(values: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(sorted(set(values)))


def _validate_timestamp(value: datetime) -> datetime:
    return require_utc(value)


class VerificationTarget(ContractModel):
    """Exact semantic target a check or claim is bound to; ``general`` when unmapped."""

    kind: TargetKind
    behavior_id: Identifier | None = None
    behavior_revision: Sha256Hex | None = None
    step_id: Identifier | None = None
    branch: Literal["yes", "no"] | None = None

    @model_validator(mode="after")
    def validate_target(self) -> VerificationTarget:
        bound = self.behavior_id is not None and self.behavior_revision is not None
        if (self.behavior_id is None) != (self.behavior_revision is None):
            raise ValueError("behaviorId and behaviorRevision must be given together")
        if self.kind != "general" and not bound:
            raise ValueError(f"{self.kind} target requires a behavior revision")
        if self.kind in {"step", "loop", "outcome", "decision_branch"} and self.step_id is None:
            raise ValueError(f"{self.kind} target requires a step ID")
        if self.kind in {"behavior", "general"} and self.step_id is not None:
            raise ValueError(f"{self.kind} target cannot carry a step ID")
        if self.kind == "decision_branch" and self.branch is None:
            raise ValueError("decision_branch target requires a branch")
        if self.kind != "decision_branch" and self.branch is not None:
            raise ValueError("only decision_branch targets carry a branch")
        return self


class ProtectedParameterSchema(ContractModel):
    """Typed parameter accepted by a protected template; values never reach a shell."""

    name: Identifier
    type: ParameterType
    required: bool = True
    default: ParameterValue | None = None
    pattern: Annotated[str, StringConstraints(min_length=1, max_length=512)] | None = None
    max_length: int = Field(default=512, ge=1, le=4_096, strict=True)
    minimum: int | None = Field(default=None, strict=True)
    maximum: int | None = Field(default=None, strict=True)
    choices: tuple[Annotated[str, StringConstraints(min_length=1, max_length=256)], ...] | None = (
        None
    )

    @field_validator("pattern")
    @classmethod
    def validate_pattern(cls, value: str | None) -> str | None:
        if value is not None:
            re.compile(value)
        return value

    @model_validator(mode="after")
    def validate_schema(self) -> ProtectedParameterSchema:
        if self.default is not None:
            self.validate_value(self.default)
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ValueError("minimum cannot exceed maximum")
        if self.choices is not None and self.type not in {"string", "identifier"}:
            raise ValueError("choices are only valid for string parameters")
        return self

    def validate_value(self, value: ParameterValue) -> ParameterValue:
        """Return the validated value or raise ``ValueError``."""

        if isinstance(value, bool):
            if self.type != "boolean":
                raise ValueError(f"parameter {self.name} must be {self.type}")
            return value
        if isinstance(value, int):
            if self.type != "integer":
                raise ValueError(f"parameter {self.name} must be {self.type}")
            if self.minimum is not None and value < self.minimum:
                raise ValueError(f"parameter {self.name} is below its minimum")
            if self.maximum is not None and value > self.maximum:
                raise ValueError(f"parameter {self.name} exceeds its maximum")
            return value
        if not isinstance(value, str):
            raise ValueError(f"parameter {self.name} has an unsupported type")
        if self.type in {"integer", "boolean"}:
            raise ValueError(f"parameter {self.name} must be {self.type}")
        if not value or len(value) > self.max_length:
            raise ValueError(f"parameter {self.name} length is out of bounds")
        if "\x00" in value or "\n" in value or "\r" in value:
            raise ValueError(f"parameter {self.name} contains control characters")
        if value.startswith("-"):
            raise ValueError(f"parameter {self.name} must not look like an option")
        if self.type == "relative_path":
            validate_relative_posix_path(value)
        if (
            self.type == "identifier"
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", value) is None
        ):
            raise ValueError(f"parameter {self.name} must be an identifier")
        if self.pattern is not None and re.fullmatch(self.pattern, value) is None:
            raise ValueError(f"parameter {self.name} does not match its pattern")
        if self.choices is not None and value not in self.choices:
            raise ValueError(f"parameter {self.name} is not an allowed choice")
        return value


class ProtectedCheckTemplate(ContractModel):
    """Installed, versioned check definition; agents may select it, never author it."""

    template_id: Identifier
    version: int = Field(ge=1, strict=True)
    title: Label
    kind: CheckKind
    evidence_kind: EvidenceKind
    argv: tuple[Argument, ...] = Field(min_length=1, max_length=64)
    parameters: tuple[ProtectedParameterSchema, ...] = Field(
        default_factory=tuple, max_length=MAX_PARAMETERS_PER_TEMPLATE
    )
    working_directory: RelativePath | None = None
    working_directory_parameter: Identifier | None = None
    expected_reports: tuple[ExpectedReport, ...] = Field(default_factory=tuple)
    timeout_seconds: int | None = Field(default=None, ge=1, le=3_600, strict=True)
    capabilities: tuple[Capability, ...] = Field(default_factory=tuple)
    policy_rule_ids: tuple[Identifier, ...] = Field(default_factory=tuple)

    @field_validator("working_directory")
    @classmethod
    def validate_working_directory(cls, value: str | None) -> str | None:
        return None if value is None else validate_relative_posix_path(value)

    @model_validator(mode="after")
    def validate_template(self) -> ProtectedCheckTemplate:
        names = _unique(tuple(parameter.name for parameter in self.parameters), "parameter names")
        # A fixed executable: placeholders are only allowed after argv[0].
        if _PLACEHOLDER.search(self.argv[0]):
            raise ValueError("the executable cannot be parameterized")
        referenced = {name for argument in self.argv[1:] for name in _PLACEHOLDER.findall(argument)}
        unknown = referenced - set(names)
        if unknown:
            raise ValueError(f"argv references undeclared parameters: {sorted(unknown)}")
        if self.working_directory_parameter is not None:
            if self.working_directory is not None:
                raise ValueError("working directory cannot be both fixed and parameterized")
            schema = next(
                (p for p in self.parameters if p.name == self.working_directory_parameter),
                None,
            )
            if schema is None or schema.type != "relative_path":
                raise ValueError("working directory parameter must be a relative_path parameter")
        if self.evidence_kind != "exit_code" and not any(
            report.kind == self.evidence_kind for report in self.expected_reports
        ):
            raise ValueError("report-based evidence requires a matching expected report")
        if self.capabilities != tuple(sorted(set(self.capabilities))):
            raise ValueError("capabilities must be sorted and unique")
        ApprovedCommand(
            template_id=self.template_id,
            template_version=self.version,
            argv=self.argv,
            working_directory=self.working_directory,
            timeout_seconds=self.timeout_seconds,
            expected_reports=self.expected_reports,
        )
        return self

    def parameter(self, name: str) -> ProtectedParameterSchema | None:
        return next((p for p in self.parameters if p.name == name), None)


class CheckParameter(ContractModel):
    name: Identifier
    value: ParameterValue


class CheckProposal(ContractModel):
    """Agent- or profile-selected template plus typed parameters; nothing executable."""

    template_id: Identifier
    parameters: tuple[CheckParameter, ...] = Field(
        default_factory=tuple, max_length=MAX_PARAMETERS_PER_TEMPLATE
    )

    @model_validator(mode="after")
    def validate_parameters(self) -> CheckProposal:
        names = tuple(parameter.name for parameter in self.parameters)
        _unique(names, "proposal parameter names")
        ordered = tuple(sorted(self.parameters, key=lambda p: p.name))
        object.__setattr__(self, "parameters", ordered)
        return self

    def as_mapping(self) -> dict[str, ParameterValue]:
        return {parameter.name: parameter.value for parameter in self.parameters}


class VerificationProfile(ContractModel):
    """Versioned set of protected templates approved for explicit repositories."""

    schema_version: Literal[VERIFICATION_SCHEMA_VERSION] = VERIFICATION_SCHEMA_VERSION
    profile_id: Identifier
    version: int = Field(ge=1, strict=True)
    title: Label
    approved_repositories: tuple[Label, ...] = Field(min_length=1, max_length=256)
    environment: EnvironmentSpec
    limits: ResourceLimits
    templates: tuple[ProtectedCheckTemplate, ...] = Field(
        min_length=1, max_length=MAX_TEMPLATES_PER_PROFILE
    )
    default_checks: tuple[CheckProposal, ...] = Field(default_factory=tuple)

    @field_validator("schema_version", mode="before")
    @classmethod
    def validate_schema_version_is_integer(cls, value: Any) -> Any:
        if type(value) is not int:
            raise ValueError("schemaVersion must be an integer")
        return value

    @model_validator(mode="after")
    def validate_profile(self) -> VerificationProfile:
        _unique(tuple(template.template_id for template in self.templates), "template IDs")
        _unique(self.approved_repositories, "approved repositories")
        known = {template.template_id for template in self.templates}
        for proposal in self.default_checks:
            if proposal.template_id not in known:
                raise ValueError(
                    f"default check references unknown template {proposal.template_id}"
                )
        return self

    def template(self, template_id: str) -> ProtectedCheckTemplate | None:
        return next((t for t in self.templates if t.template_id == template_id), None)

    def digest(self) -> str:
        return compute_digest(self)


class ProtectedRequirement(ContractModel):
    """Named machine requirement: the listed templates must produce passing evidence."""

    requirement_id: Identifier
    title: Label
    template_ids: tuple[Identifier, ...] = Field(min_length=1, max_length=16)
    block_on_supported_defect_min_severity: Severity | None = None

    @model_validator(mode="after")
    def validate_requirement(self) -> ProtectedRequirement:
        _unique(self.template_ids, "requirement template IDs")
        return self


class PublicationRule(ContractModel):
    """Scoped publication policy composed from named requirements and defect claims."""

    required_requirement_ids: tuple[Identifier, ...] = Field(default_factory=tuple)
    block_on_supported_defect_min_severity: Severity | None = None

    @model_validator(mode="after")
    def validate_rule(self) -> PublicationRule:
        _unique(self.required_requirement_ids, "publication requirement IDs")
        return self


class VerificationPolicy(ContractModel):
    """Versioned protected policy; installed or operator-approved, never repository-owned."""

    schema_version: Literal[VERIFICATION_SCHEMA_VERSION] = VERIFICATION_SCHEMA_VERSION
    policy_id: Identifier
    version: int = Field(ge=1, strict=True)
    title: Label
    denied_capabilities: tuple[Capability, ...] = (
        "credentials",
        "host_filesystem",
        "network_egress",
    )
    max_checks_per_request: int = Field(default=32, ge=1, le=MAX_CHECKS_PER_PLAN, strict=True)
    requirements: tuple[ProtectedRequirement, ...] = Field(default_factory=tuple, max_length=32)
    publication: PublicationRule = Field(default_factory=PublicationRule)

    @field_validator("schema_version", mode="before")
    @classmethod
    def validate_schema_version_is_integer(cls, value: Any) -> Any:
        if type(value) is not int:
            raise ValueError("schemaVersion must be an integer")
        return value

    @model_validator(mode="after")
    def validate_policy(self) -> VerificationPolicy:
        ids = _unique(tuple(r.requirement_id for r in self.requirements), "requirement IDs")
        unknown = set(self.publication.required_requirement_ids) - set(ids)
        if unknown:
            raise ValueError(f"publication references unknown requirements: {sorted(unknown)}")
        if self.denied_capabilities != tuple(sorted(set(self.denied_capabilities))):
            raise ValueError("denied capabilities must be sorted and unique")
        return self

    def requirement(self, requirement_id: str) -> ProtectedRequirement | None:
        return next((r for r in self.requirements if r.requirement_id == requirement_id), None)

    def digest(self) -> str:
        return compute_digest(self)


class ClaimCitation(ContractModel):
    """Where a claim came from; kept for provenance, never for authority."""

    origin: ClaimOrigin
    origin_id: Identifier
    comparison_id: Identifier | None = None
    comparison_content_sha: Sha256Hex | None = None
    review_result_sha: Sha256Hex | None = None
    file: RelativePath | None = None
    start_line: int | None = Field(default=None, ge=1, strict=True)
    end_line: int | None = Field(default=None, ge=1, strict=True)

    @field_validator("file")
    @classmethod
    def validate_file(cls, value: str | None) -> str | None:
        return None if value is None else validate_relative_posix_path(value)

    @model_validator(mode="after")
    def validate_citation(self) -> ClaimCitation:
        if (self.comparison_id is None) != (self.comparison_content_sha is None):
            raise ValueError("comparison ID and content SHA must be given together")
        if self.end_line is not None and self.start_line is None:
            raise ValueError("endLine requires startLine")
        if self.end_line is not None and self.end_line < self.start_line:
            raise ValueError("endLine must not precede startLine")
        return self


class VerificationClaim(ContractModel):
    """A proposition an agent or pipeline made; the kernel assesses, never asserts it."""

    claim_id: Identifier
    kind: ClaimKind
    statement: Text
    citation: ClaimCitation
    severity: Severity | None = None
    target: VerificationTarget | None = None
    proposed_checks: tuple[CheckProposal, ...] = Field(
        default_factory=tuple, max_length=MAX_PROPOSALS_PER_CLAIM
    )


class VerificationRequest(ContractModel):
    """Immutable, fully identified verification input; digest excludes nothing."""

    schema_version: Literal[VERIFICATION_SCHEMA_VERSION] = VERIFICATION_SCHEMA_VERSION
    request_id: Identifier
    run_id: RunId
    source: SourceRevision
    comparison_id: Identifier | None = None
    comparison_content_sha: Sha256Hex | None = None
    claims: tuple[VerificationClaim, ...] = Field(
        default_factory=tuple, max_length=MAX_CLAIMS_PER_REQUEST
    )
    profile_id: Identifier
    profile_version: int = Field(ge=1, strict=True)
    profile_digest: Sha256Hex
    policy_id: Identifier
    policy_version: int = Field(ge=1, strict=True)
    policy_digest: Sha256Hex
    environment: EnvironmentSpec
    limits: ResourceLimits
    deadline: datetime

    @field_validator("schema_version", mode="before")
    @classmethod
    def validate_schema_version_is_integer(cls, value: Any) -> Any:
        if type(value) is not int:
            raise ValueError("schemaVersion must be an integer")
        return value

    @field_validator("deadline")
    @classmethod
    def validate_deadline(cls, value: datetime) -> datetime:
        return _validate_timestamp(value)

    @model_validator(mode="after")
    def validate_request(self) -> VerificationRequest:
        if self.source.revision_artifact is None:
            raise ValueError("a verification request requires a materialized revision artifact")
        if (self.comparison_id is None) != (self.comparison_content_sha is None):
            raise ValueError("comparison ID and content SHA must be given together")
        _unique(tuple(claim.claim_id for claim in self.claims), "claim IDs")
        for claim in self.claims:
            citation = claim.citation
            if citation.comparison_id is not None and (
                citation.comparison_id,
                citation.comparison_content_sha,
            ) != (self.comparison_id, self.comparison_content_sha):
                raise ValueError("claim citation does not match the request comparison")
        return self

    def digest(self) -> str:
        return compute_digest(self)

    def claim(self, claim_id: str) -> VerificationClaim | None:
        return next((c for c in self.claims if c.claim_id == claim_id), None)


class PlannedCheck(ContractModel):
    """Product-expanded check. Denied and unsupported checks stay in the plan, visibly."""

    check_id: Identifier
    template_id: Identifier
    template_version: int = Field(ge=1, strict=True)
    kind: CheckKind
    evidence_kind: EvidenceKind
    origin: CheckOrigin
    disposition: CheckDisposition
    parameters: tuple[CheckParameter, ...] = Field(default_factory=tuple)
    command: ApprovedCommand | None = None
    claim_ids: tuple[Identifier, ...] = Field(default_factory=tuple)
    requirement_ids: tuple[Identifier, ...] = Field(default_factory=tuple)
    target: VerificationTarget | None = None
    rationale_codes: tuple[RationaleCode, ...] = Field(default_factory=tuple)

    @model_validator(mode="after")
    def validate_check(self) -> PlannedCheck:
        if self.disposition == "execute" and self.command is None:
            raise ValueError("executable checks require an approved command")
        if self.disposition != "execute" and self.command is not None:
            raise ValueError("denied or unsupported checks cannot carry a command")
        if self.command is not None and (
            self.command.template_id != self.template_id
            or self.command.template_version != self.template_version
        ):
            raise ValueError("command identity does not match the planned check")
        object.__setattr__(self, "claim_ids", _sorted_unique(self.claim_ids))
        object.__setattr__(self, "requirement_ids", _sorted_unique(self.requirement_ids))
        return self


class CheckPlan(ContractModel):
    """Ordered, digest-bound expansion of one request under one profile and policy."""

    schema_version: Literal[VERIFICATION_SCHEMA_VERSION] = VERIFICATION_SCHEMA_VERSION
    request_id: Identifier
    request_digest: Sha256Hex
    profile_digest: Sha256Hex
    policy_digest: Sha256Hex
    checks: tuple[PlannedCheck, ...] = Field(default_factory=tuple, max_length=MAX_CHECKS_PER_PLAN)

    @field_validator("schema_version", mode="before")
    @classmethod
    def validate_schema_version_is_integer(cls, value: Any) -> Any:
        if type(value) is not int:
            raise ValueError("schemaVersion must be an integer")
        return value

    @model_validator(mode="after")
    def validate_plan(self) -> CheckPlan:
        _unique(tuple(check.check_id for check in self.checks), "check IDs")
        return self

    @property
    def executable_checks(self) -> tuple[PlannedCheck, ...]:
        return tuple(check for check in self.checks if check.disposition == "execute")

    def check(self, check_id: str) -> PlannedCheck | None:
        return next((c for c in self.checks if c.check_id == check_id), None)

    def digest(self) -> str:
        return compute_digest(self)


class ProcessSummary(ContractModel):
    """Bounded process facts copied from a ``CommandResult``; no interpretation."""

    status: Literal["exited", "signaled", "timed_out", "limit_exceeded", "not_started"]
    exit_code: int | None = Field(default=None, strict=True)
    signal: int | None = Field(default=None, ge=1, strict=True)
    duration_ms: int = Field(ge=0, strict=True)
    limit_exceeded: (
        Literal["wall_time", "cpu", "memory", "pids", "writable", "output", "artifacts"] | None
    ) = None


class ReportSummary(ContractModel):
    """Normalized machine report counts; producer-neutral and never a verdict."""

    kind: ReportKind
    path: RelativePath
    state: ReportState
    parse_status: ReportParseStatus
    parse_error_code: Identifier | None = None
    tests: int = Field(default=0, ge=0, strict=True)
    failures: int = Field(default=0, ge=0, strict=True)
    errors: int = Field(default=0, ge=0, strict=True)
    skipped: int = Field(default=0, ge=0, strict=True)
    failure_names: tuple[Label, ...] = Field(default_factory=tuple, max_length=MAX_FAILURE_NAMES)
    failure_names_truncated: bool = False
    artifact: ArtifactRef | None = None

    @field_validator("path")
    @classmethod
    def validate_path(cls, value: str) -> str:
        return validate_relative_posix_path(value)

    @model_validator(mode="after")
    def validate_report(self) -> ReportSummary:
        if self.parse_status == "parsed" and self.state not in {"present", "truncated"}:
            raise ValueError("only present or truncated reports can be parsed")
        if self.parse_status == "parse_failed" and self.parse_error_code is None:
            raise ValueError("parse failures must carry an error code")
        if self.parse_status != "parsed" and (
            self.tests or self.failures or self.errors or self.skipped or self.failure_names
        ):
            raise ValueError("unparsed reports cannot carry counts")
        if self.failures + self.errors + self.skipped > self.tests:
            raise ValueError("report counts exceed the test count")
        if self.artifact is not None and self.artifact.classification != "report":
            raise ValueError("report artifact must be classified as report")
        return self


class NormalizedEvidence(ContractModel):
    """One check's exact executable evidence for one attempt, with full identity."""

    schema_version: Literal[VERIFICATION_SCHEMA_VERSION] = VERIFICATION_SCHEMA_VERSION
    evidence_id: Identifier
    request_id: Identifier
    request_digest: Sha256Hex
    check_id: Identifier
    template_id: Identifier
    template_version: int = Field(ge=1, strict=True)
    check_kind: CheckKind
    evidence_kind: EvidenceKind
    attempt_id: Identifier
    attempt_number: int = Field(ge=1, strict=True)
    source: SourceRevision
    environment: EnvironmentIdentity
    profile_digest: Sha256Hex
    policy_digest: Sha256Hex
    status: CheckStatus
    rationale_codes: tuple[RationaleCode, ...] = Field(default_factory=tuple)
    process: ProcessSummary | None = None
    reports: tuple[ReportSummary, ...] = Field(default_factory=tuple)
    stdout: ArtifactRef | None = None
    stderr: ArtifactRef | None = None
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    missing: bool = False
    truncated: bool = False
    claim_ids: tuple[Identifier, ...] = Field(default_factory=tuple)
    requirement_ids: tuple[Identifier, ...] = Field(default_factory=tuple)
    target: VerificationTarget | None = None
    digest: Sha256Hex
    recorded_at: datetime

    @field_validator("schema_version", mode="before")
    @classmethod
    def validate_schema_version_is_integer(cls, value: Any) -> Any:
        if type(value) is not int:
            raise ValueError("schemaVersion must be an integer")
        return value

    @field_validator("recorded_at")
    @classmethod
    def validate_recorded_at(cls, value: datetime) -> datetime:
        return _validate_timestamp(value)

    @model_validator(mode="after")
    def validate_evidence(self) -> NormalizedEvidence:
        if self.status in {"passed", "failed"} and self.process is None:
            raise ValueError(f"{self.status} evidence requires a process summary")
        if self.status in {"policy_denied", "unsupported"} and self.process is not None:
            raise ValueError(f"{self.status} evidence cannot carry a process summary")
        if self.stdout is not None and self.stdout.classification != "command_stdout":
            raise ValueError("stdout artifact must be classified as command_stdout")
        if self.stderr is not None and self.stderr.classification != "command_stderr":
            raise ValueError("stderr artifact must be classified as command_stderr")
        expected = compute_evidence_digest(self)
        if self.digest != expected:
            raise ValueError("evidence digest does not match its content")
        return self


def compute_evidence_digest(evidence: NormalizedEvidence) -> str:
    """Digest every retained field including truncation and missing markers, not the clock."""

    return compute_digest(
        evidence.model_dump(mode="json", by_alias=True, exclude={"digest", "recorded_at"})
    )


class EvidenceContribution(ContractModel):
    evidence_id: Identifier
    check_id: Identifier
    check_kind: CheckKind
    check_status: CheckStatus
    contribution: EvidenceContributionKind


class ClaimSupportAssessment(ContractModel):
    """Deterministic assessment of whether evidence supports or contradicts one claim.

    ``authority`` is a literal reminder in every wire copy: this record never establishes
    semantic truth, defect absence, behavior conformance, or acceptance.
    """

    schema_version: Literal[VERIFICATION_SCHEMA_VERSION] = VERIFICATION_SCHEMA_VERSION
    assessment_id: Identifier
    request_id: Identifier
    request_digest: Sha256Hex
    attempt_id: Identifier | None = None
    claim_id: Identifier
    claim_kind: ClaimKind
    severity: Severity | None = None
    citation: ClaimCitation
    target: VerificationTarget | None = None
    status: ClaimSupportStatus
    rationale_codes: tuple[RationaleCode, ...] = Field(default_factory=tuple)
    evidence: tuple[EvidenceContribution, ...] = Field(default_factory=tuple)
    policy_digest: Sha256Hex
    authority: Literal["evidence_only"] = "evidence_only"
    digest: Sha256Hex
    recorded_at: datetime

    @field_validator("schema_version", mode="before")
    @classmethod
    def validate_schema_version_is_integer(cls, value: Any) -> Any:
        if type(value) is not int:
            raise ValueError("schemaVersion must be an integer")
        return value

    @field_validator("recorded_at")
    @classmethod
    def validate_recorded_at(cls, value: datetime) -> datetime:
        return _validate_timestamp(value)

    @model_validator(mode="after")
    def validate_assessment(self) -> ClaimSupportAssessment:
        _unique(tuple(item.evidence_id for item in self.evidence), "assessment evidence IDs")
        if self.digest != compute_assessment_digest(self):
            raise ValueError("assessment digest does not match its content")
        return self

    @property
    def evidence_ids(self) -> tuple[str, ...]:
        return tuple(item.evidence_id for item in self.evidence)


def compute_assessment_digest(assessment: ClaimSupportAssessment) -> str:
    return compute_digest(
        assessment.model_dump(mode="json", by_alias=True, exclude={"digest", "recorded_at"})
    )


class GateScope(ContractModel):
    kind: GateScopeKind
    requirement_id: Identifier | None = None

    @model_validator(mode="after")
    def validate_scope(self) -> GateScope:
        if (self.kind == "protected_requirement") != (self.requirement_id is not None):
            raise ValueError("protected_requirement scopes name exactly one requirement")
        return self

    @property
    def key(self) -> str:
        return self.kind if self.requirement_id is None else f"{self.kind}:{self.requirement_id}"


class CheckGateDecision(ContractModel):
    """Scoped protected machine gate status; never semantic acceptance or merge safety."""

    schema_version: Literal[VERIFICATION_SCHEMA_VERSION] = VERIFICATION_SCHEMA_VERSION
    decision_id: Identifier
    request_id: Identifier
    request_digest: Sha256Hex
    attempt_id: Identifier | None = None
    scope: GateScope
    status: GateStatus
    rationale_codes: tuple[RationaleCode, ...] = Field(default_factory=tuple)
    evidence_ids: tuple[Identifier, ...] = Field(default_factory=tuple)
    assessment_ids: tuple[Identifier, ...] = Field(default_factory=tuple)
    dependent_decision_ids: tuple[Identifier, ...] = Field(default_factory=tuple)
    policy_id: Identifier
    policy_version: int = Field(ge=1, strict=True)
    policy_digest: Sha256Hex
    profile_digest: Sha256Hex
    authority: Literal["protected_machine_gate"] = "protected_machine_gate"
    digest: Sha256Hex
    recorded_at: datetime

    @field_validator("schema_version", mode="before")
    @classmethod
    def validate_schema_version_is_integer(cls, value: Any) -> Any:
        if type(value) is not int:
            raise ValueError("schemaVersion must be an integer")
        return value

    @field_validator("recorded_at")
    @classmethod
    def validate_recorded_at(cls, value: datetime) -> datetime:
        return _validate_timestamp(value)

    @model_validator(mode="after")
    def validate_decision(self) -> CheckGateDecision:
        object.__setattr__(self, "evidence_ids", _sorted_unique(self.evidence_ids))
        object.__setattr__(self, "assessment_ids", _sorted_unique(self.assessment_ids))
        object.__setattr__(
            self, "dependent_decision_ids", _sorted_unique(self.dependent_decision_ids)
        )
        if self.digest != compute_gate_decision_digest(self):
            raise ValueError("gate decision digest does not match its content")
        return self


def compute_gate_decision_digest(decision: CheckGateDecision) -> str:
    return compute_digest(
        decision.model_dump(mode="json", by_alias=True, exclude={"digest", "recorded_at"})
    )


class HumanReviewDecisionRef(ContractModel):
    """Reference to a separately recorded human decision; the kernel never creates one."""

    run_id: RunId
    request_id: Identifier
    attention_request_id: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    decision: Literal["resume", "adjust", "abort"]


__all__ = [
    "CHECK_STATUSES",
    "CLAIM_SUPPORT_STATUSES",
    "GATE_STATUSES",
    "MAX_CHECKS_PER_PLAN",
    "MAX_CLAIMS_PER_REQUEST",
    "MAX_FAILURE_NAMES",
    "MAX_PARAMETERS_PER_TEMPLATE",
    "MAX_PROPOSALS_PER_CLAIM",
    "MAX_TEMPLATES_PER_PROFILE",
    "RATIONALE_CODES",
    "SEVERITY_ORDER",
    "VERIFICATION_SCHEMA_VERSION",
    "Capability",
    "CheckDisposition",
    "CheckGateDecision",
    "CheckKind",
    "CheckOrigin",
    "CheckParameter",
    "CheckPlan",
    "CheckProposal",
    "CheckStatus",
    "ClaimCitation",
    "ClaimKind",
    "ClaimOrigin",
    "ClaimSupportAssessment",
    "ClaimSupportStatus",
    "EvidenceContribution",
    "EvidenceContributionKind",
    "EvidenceKind",
    "GateScope",
    "GateScopeKind",
    "GateStatus",
    "GitObjectId",
    "HumanReviewDecisionRef",
    "NormalizedEvidence",
    "ParameterType",
    "ParameterValue",
    "PlannedCheck",
    "ProcessSummary",
    "ProtectedCheckTemplate",
    "ProtectedParameterSchema",
    "ProtectedRequirement",
    "PublicationRule",
    "RationaleCode",
    "ReportParseStatus",
    "ReportSummary",
    "RunId",
    "Severity",
    "TargetKind",
    "Text",
    "VerificationClaim",
    "VerificationPolicy",
    "VerificationProfile",
    "VerificationRequest",
    "VerificationTarget",
    "compute_assessment_digest",
    "compute_evidence_digest",
    "compute_gate_decision_digest",
]
