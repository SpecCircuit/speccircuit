"""Protected check planning: expand a request into approved argument vectors.

Only installed or operator-approved templates are expanded, using their typed parameter
schemas. Unknown templates, unexpected or invalid parameters, denied capabilities,
unapproved repositories, environment mismatches, and budget overruns produce visibly
denied checks rather than silently dropped ones. Repository content cannot add checks:
every planned check traces to the profile, a named requirement, or a claim proposal.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from speccircuit_core.execution import ApprovedCommand, RunSpec

from .canonical import deterministic_id
from .models import (
    CheckParameter,
    CheckPlan,
    CheckProposal,
    ParameterValue,
    PlannedCheck,
    ProtectedCheckTemplate,
    RationaleCode,
    VerificationPolicy,
    VerificationProfile,
    VerificationRequest,
    VerificationTarget,
)


class PlanningError(ValueError):
    """The request cannot be planned against the supplied profile and policy at all."""


@dataclass
class _Draft:
    template_id: str
    parameters: tuple[CheckParameter, ...]
    origin: str
    claim_ids: set[str] = field(default_factory=set)
    requirement_ids: set[str] = field(default_factory=set)
    target: VerificationTarget | None = None
    conflicting_targets: bool = False


def _render_argument(argument: str, values: dict[str, ParameterValue]) -> str:
    rendered = argument
    for name, value in values.items():
        token = "{" + name + "}"
        if token in rendered:
            rendered = rendered.replace(token, _text(value))
    return rendered


def _text(value: ParameterValue) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def resolve_parameters(
    template: ProtectedCheckTemplate,
    proposal: CheckProposal,
) -> tuple[dict[str, ParameterValue], tuple[str, ...]]:
    """Validate proposal parameters against the template schema.

    Returns the resolved mapping (defaults applied) and a tuple of problems. Any problem
    means the check is denied; the caller never partially applies parameters.
    """

    problems: list[str] = []
    supplied = proposal.as_mapping()
    declared = {parameter.name: parameter for parameter in template.parameters}
    unexpected = sorted(set(supplied) - set(declared))
    if unexpected:
        problems.append(f"unexpected parameters: {unexpected}")
    resolved: dict[str, ParameterValue] = {}
    for name, schema in declared.items():
        if name in supplied:
            try:
                resolved[name] = schema.validate_value(supplied[name])
            except ValueError as error:
                problems.append(str(error))
        elif schema.default is not None:
            resolved[name] = schema.default
        elif schema.required:
            problems.append(f"missing required parameter: {name}")
    return resolved, tuple(problems)


def build_command(
    template: ProtectedCheckTemplate,
    values: dict[str, ParameterValue],
) -> ApprovedCommand:
    """Render the template's argument vector with validated values; no shell involved."""

    argv = (template.argv[0], *(_render_argument(arg, values) for arg in template.argv[1:]))
    working_directory = template.working_directory
    if template.working_directory_parameter is not None:
        selected = values.get(template.working_directory_parameter)
        working_directory = None if selected is None else _text(selected)
    return ApprovedCommand(
        template_id=template.template_id,
        template_version=template.version,
        argv=argv,
        working_directory=working_directory,
        timeout_seconds=template.timeout_seconds,
        expected_reports=template.expected_reports,
    )


def _check_id(request_id: str, template_id: str, parameters: tuple[CheckParameter, ...]) -> str:
    return deterministic_id(
        "chk",
        request_id,
        template_id,
        [parameter.model_dump(mode="json", by_alias=True) for parameter in parameters],
    )


def plan_checks(
    request: VerificationRequest,
    profile: VerificationProfile,
    policy: VerificationPolicy,
) -> CheckPlan:
    """Deterministically expand one request into a ``CheckPlan``."""

    if (profile.profile_id, profile.version, profile.digest()) != (
        request.profile_id,
        request.profile_version,
        request.profile_digest,
    ):
        raise PlanningError("request profile identity does not match the supplied profile")
    if (policy.policy_id, policy.version, policy.digest()) != (
        request.policy_id,
        request.policy_version,
        request.policy_digest,
    ):
        raise PlanningError("request policy identity does not match the supplied policy")

    repository_approved = request.source.repository in profile.approved_repositories
    environment_approved = request.environment == profile.environment

    drafts: dict[tuple[str, tuple[CheckParameter, ...]], _Draft] = {}

    def draft_for(
        proposal: CheckProposal,
        origin: str,
        *,
        claim_id: str | None = None,
        requirement_id: str | None = None,
        target: VerificationTarget | None = None,
    ) -> _Draft:
        key = (proposal.template_id, proposal.parameters)
        draft = drafts.get(key)
        if draft is None:
            draft = _Draft(proposal.template_id, proposal.parameters, origin, target=target)
            drafts[key] = draft
        if claim_id is not None:
            draft.claim_ids.add(claim_id)
            if draft.target is None and not draft.conflicting_targets:
                draft.target = target
            elif target is not None and draft.target != target:
                draft.target = None
                draft.conflicting_targets = True
        if requirement_id is not None:
            draft.requirement_ids.add(requirement_id)
        return draft

    for proposal in profile.default_checks:
        draft_for(proposal, "profile_default")
    for requirement in policy.requirements:
        for template_id in requirement.template_ids:
            draft_for(
                CheckProposal(template_id=template_id),
                "requirement",
                requirement_id=requirement.requirement_id,
            )
    for claim in request.claims:
        for proposal in claim.proposed_checks:
            draft_for(proposal, "claim_proposal", claim_id=claim.claim_id, target=claim.target)

    # Any requirement that names a template already planned from elsewhere must also be
    # linked to it, regardless of insertion order.
    for requirement in policy.requirements:
        for draft in drafts.values():
            if draft.template_id in requirement.template_ids and not draft.parameters:
                draft.requirement_ids.add(requirement.requirement_id)

    checks: list[PlannedCheck] = []
    for index, draft in enumerate(drafts.values()):
        template = profile.template(draft.template_id)
        codes: list[RationaleCode] = []
        if draft.origin == "profile_default":
            codes.append("check_planned_from_profile_default")
        elif draft.origin == "requirement":
            codes.append("check_required_by_requirement")
        else:
            codes.append("check_planned_from_claim_proposal")
        if draft.requirement_ids and "check_required_by_requirement" not in codes:
            codes.append("check_required_by_requirement")

        command: ApprovedCommand | None = None
        disposition = "execute"
        if template is None:
            disposition = "denied"
            codes.append("policy_denied_unknown_template")
            kind, evidence_kind, version = "generic", "exit_code", 1
        else:
            kind, evidence_kind, version = template.kind, template.evidence_kind, template.version
            values, problems = resolve_parameters(
                template, CheckProposal(template_id=draft.template_id, parameters=draft.parameters)
            )
            denied_capabilities = set(template.capabilities) & set(policy.denied_capabilities)
            if problems:
                disposition = "denied"
                codes.append("policy_denied_parameters")
            if denied_capabilities:
                disposition = "denied"
                codes.append("policy_denied_capability")
            if not repository_approved:
                disposition = "denied"
                codes.append("policy_denied_repository")
            if not environment_approved:
                disposition = "denied"
                codes.append("policy_denied_environment")
            if index >= policy.max_checks_per_request:
                disposition = "denied"
                codes.append("policy_denied_check_budget")
            if disposition == "execute":
                command = build_command(template, values)
        checks.append(
            PlannedCheck(
                check_id=_check_id(request.request_id, draft.template_id, draft.parameters),
                template_id=draft.template_id,
                template_version=version,
                kind=kind,
                evidence_kind=evidence_kind,
                origin=draft.origin,  # type: ignore[arg-type]
                disposition=disposition,  # type: ignore[arg-type]
                parameters=draft.parameters,
                command=command,
                claim_ids=tuple(sorted(draft.claim_ids)),
                requirement_ids=tuple(sorted(draft.requirement_ids)),
                target=draft.target,
                rationale_codes=tuple(dict.fromkeys(codes)),
            )
        )
    return CheckPlan(
        request_id=request.request_id,
        request_digest=request.digest(),
        profile_digest=profile.digest(),
        policy_digest=policy.digest(),
        checks=tuple(checks),
    )


def build_run_spec(
    request: VerificationRequest,
    plan: CheckPlan,
    *,
    deadline: datetime | None = None,
) -> RunSpec | None:
    """Build the executor input from a plan; ``None`` when nothing may execute.

    ``deadline`` lets a retry attempt carry its own wall-clock budget while the stored
    request (and therefore the plan, evidence, and decision identities) stays immutable.
    """

    if plan.request_id != request.request_id or plan.request_digest != request.digest():
        raise PlanningError("plan does not belong to the request")
    commands = tuple(check.command for check in plan.executable_checks if check.command)
    if not commands:
        return None
    return RunSpec(
        request_id=request.request_id,
        profile_id=request.profile_id,
        profile_version=request.profile_version,
        policy_digest=request.policy_digest,
        source=request.source,
        environment=request.environment,
        limits=request.limits,
        deadline=request.deadline if deadline is None else deadline,
        commands=commands,
    )


def command_index_for(plan: CheckPlan) -> dict[int, str]:
    """Map executor command indexes back to check IDs in plan order."""

    return {index: check.check_id for index, check in enumerate(plan.executable_checks)}


def deadline_passed(request: VerificationRequest, now: datetime) -> bool:
    return now >= request.deadline


__all__ = [
    "PlanningError",
    "build_command",
    "build_run_spec",
    "command_index_for",
    "deadline_passed",
    "plan_checks",
    "resolve_parameters",
]
