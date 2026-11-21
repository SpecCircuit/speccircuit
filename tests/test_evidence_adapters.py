"""Evidence normalization adapter tests (VK7): strict JUnit, strict JSON, command reports."""

from __future__ import annotations

import json
import socket
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from speccircuit_adapters.evidence import (
    ReportBounds,
    normalize_command_reports,
    parse_generic_json,
    parse_junit,
)
from speccircuit_core.execution import (
    ArtifactRef,
    CommandResult,
    ExecutionAttempt,
    ExecutionResult,
    ReportArtifact,
    SourceRevision,
)
from speccircuit_verification import (
    CheckProposal,
    ClaimCitation,
    PlannedCheck,
    ProtectedRegistry,
    ReportSummary,
    VerificationClaim,
    VerificationRequest,
    build_run_spec,
    evaluate_attempt,
    plan_checks,
)
from support.execution_fakes import InMemoryArtifactStore

FIXTURES = Path(__file__).parent / "fixtures" / "verification" / "reports"
EVIDENCE_SOURCES = (
    Path(__file__).parents[1]
    / "packages"
    / "adapters"
    / "src"
    / "speccircuit_adapters"
    / "evidence"
)
BASE = "a" * 40
HEAD = "b" * 40
NOW = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)
REGISTRY = ProtectedRegistry.installed()
PROFILE = REGISTRY.profile("pilot.python", 1)
POLICY = REGISTRY.policy("pilot.python", 1)
BOUNDS = ReportBounds()
SUITE = ".speccircuit-verification/junit-pytest.xml"
JUNIT_PATH = "reports/junit.xml"
JSON_PATH = "reports/report.json"


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def store_report(store: InMemoryArtifactStore, content: bytes, media_type: str) -> ArtifactRef:
    return store.store(content, media_type=media_type, classification="report")


def junit_from(content: bytes, *, state: str = "present") -> ReportSummary:
    store = InMemoryArtifactStore()
    artifact = store_report(store, content, "application/xml")
    return parse_junit(content, path=JUNIT_PATH, artifact=artifact, state=state, bounds=BOUNDS)


def json_from(content: bytes, *, state: str = "present") -> ReportSummary:
    store = InMemoryArtifactStore()
    artifact = store_report(store, content, "application/json")
    return parse_generic_json(
        content, path=JSON_PATH, artifact=artifact, state=state, bounds=BOUNDS
    )


def counts(summary: ReportSummary) -> dict[str, object]:
    return summary.model_dump(mode="json", by_alias=True, exclude={"artifact"})


# --- JUnit ------------------------------------------------------------------------------


def test_equivalent_junit_from_different_producers_normalizes_identically() -> None:
    summaries = [
        junit_from(fixture(name))
        for name in ("pytest-junit.xml", "node-junit.xml", "jest-junit.xml")
    ]
    expected = {
        "kind": "junit_xml",
        "path": JUNIT_PATH,
        "state": "present",
        "parseStatus": "parsed",
        "parseErrorCode": None,
        "tests": 4,
        "failures": 1,
        "errors": 1,
        "skipped": 1,
        "failureNames": [
            "tests.test_checkout::test_no_double_charge",
            "tests.test_refund::test_audit_record_kept",
        ],
        "failureNamesTruncated": False,
    }
    for summary in summaries:
        assert counts(summary) == expected
    assert len({s.artifact.digest for s in summaries}) == 3


def test_junit_counts_come_from_testcases_not_suite_attributes() -> None:
    summary = junit_from(fixture("lying-attributes.xml"))
    assert summary.parse_status == "parsed"
    assert (summary.tests, summary.failures, summary.errors, summary.skipped) == (2, 1, 0, 0)
    assert summary.failure_names == ("t::fails",)
    empty = junit_from(fixture("empty-testsuite.xml"))
    assert empty.parse_status == "parsed" and empty.tests == 0
    both = junit_from(
        b'<testsuite><testcase name="x" classname="c"><failure/><error/></testcase></testsuite>'
    )
    assert (both.tests, both.failures, both.errors) == (1, 0, 1)


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("billion-laughs.xml", "xml_doctype_forbidden"),
        ("doctype-only.xml", "xml_doctype_forbidden"),
        ("processing-instruction.xml", "xml_processing_instruction_forbidden"),
        ("malformed.xml", "xml_malformed"),
        ("non-junit-root.xml", "junit_unexpected_root"),
    ],
)
def test_hostile_or_broken_junit_fixtures_are_explicit_parse_failures(name: str, code: str) -> None:
    summary = junit_from(fixture(name))
    assert summary.parse_status == "parse_failed"
    assert summary.parse_error_code == code
    assert (summary.tests, summary.failures, summary.errors, summary.skipped) == (0, 0, 0, 0)
    assert summary.artifact is not None


def test_junit_rejects_unsupported_encodings_and_bombs_stay_bounded() -> None:
    latin = (
        b'<?xml version="1.0" encoding="ISO-8859-1"?><testsuite><testcase name="a"/></testsuite>'
    )
    assert junit_from(latin).parse_error_code == "xml_encoding_unsupported"
    utf16 = '<?xml version="1.0"?><testsuite><testcase name="a"/></testsuite>'.encode("utf-16")
    assert junit_from(utf16).parse_error_code == "xml_encoding_unsupported"
    raw_invalid = b'<testsuite><testcase name="\xff\xfe"/></testsuite>'
    assert junit_from(raw_invalid).parse_error_code == "xml_encoding_unsupported"
    lowercase = b'<!doctype testsuite><testsuite><testcase name="a"/></testsuite>'
    assert junit_from(lowercase).parse_error_code == "xml_doctype_forbidden"

    started = time.monotonic()
    bomb = junit_from(fixture("billion-laughs.xml"))
    assert bomb.parse_error_code == "xml_doctype_forbidden"
    assert time.monotonic() - started < 1.0

    deep = b"<testsuite>" + b"<testsuite>" * 40 + b"</testsuite>" * 40 + b"</testsuite>"
    assert junit_from(deep).parse_error_code == "xml_too_deep"

    small = ReportBounds(max_elements=100)
    many = b"<testsuite>" + b'<testcase name="t"/>' * 200 + b"</testsuite>"
    store = InMemoryArtifactStore()
    artifact = store_report(store, many, "application/xml")
    capped = parse_junit(many, path=JUNIT_PATH, artifact=artifact, state="present", bounds=small)
    assert capped.parse_error_code == "xml_too_many_elements"
    ok = parse_junit(
        many, path=JUNIT_PATH, artifact=artifact, state="present", bounds=ReportBounds()
    )
    assert ok.parse_status == "parsed" and ok.tests == 200


def test_junit_external_entities_cannot_read_files_or_touch_the_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = tmp_path / "secret.txt"
    secret_value = "SECRET-VALUE-6a1f0c"
    secret.write_text(secret_value, encoding="utf-8")
    template = (FIXTURES / "external-entity.xml.template").read_text(encoding="utf-8")
    content = template.replace("{secret_path}", secret.as_posix()).encode("utf-8")

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("network access attempted during report parsing")

    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    summary = junit_from(content)
    assert summary.parse_status == "parse_failed"
    assert summary.parse_error_code == "xml_doctype_forbidden"
    assert secret_value not in summary.model_dump_json()
    assert summary.failure_names == ()


def test_junit_failure_names_are_sanitized_sorted_and_bounded() -> None:
    cases = b"".join(
        (
            f'<testcase classname="c&#9;{index:03d}" name="n​‮{index:03d}"><failure/></testcase>'
        ).encode()
        for index in range(60)
    )
    summary = junit_from(b"<testsuite>" + cases + b"</testsuite>")
    assert summary.parse_status == "parsed"
    assert summary.failures == 60 and summary.tests == 60
    assert len(summary.failure_names) == 50 and summary.failure_names_truncated
    assert list(summary.failure_names) == sorted(summary.failure_names)
    assert all(
        "\t" not in name and "​" not in name and "‮" not in name for name in summary.failure_names
    )
    assert summary.failure_names[0] == "c000::n000"
    control = junit_from(b'<testsuite><testcase name="\x01"><failure/></testcase></testsuite>')
    assert control.parse_error_code == "xml_malformed"
    long_name = (
        b'<testsuite><testcase name="' + b"x" * 2000 + b'"><failure/></testcase></testsuite>'
    )
    assert len(junit_from(long_name).failure_names[0]) == BOUNDS.max_name_length


# --- generic JSON ----------------------------------------------------------------------


def test_valid_generic_json_normalizes_to_counts_and_names() -> None:
    summary = json_from(fixture("valid.json"))
    assert counts(summary) == {
        "kind": "json",
        "path": JSON_PATH,
        "state": "present",
        "parseStatus": "parsed",
        "parseErrorCode": None,
        "tests": 3,
        "failures": 1,
        "errors": 0,
        "skipped": 1,
        "failureNames": ["typecheck"],
        "failureNamesTruncated": False,
    }


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("forbidden-fields.json", "json_forbidden_field"),
        ("forbidden-nested.json", "json_forbidden_field"),
        ("duplicate-keys.json", "json_duplicate_key"),
        ("status-mismatch.json", "json_status_mismatch"),
        ("unknown-key.json", "json_schema_violation"),
        ("deep-nesting.json", "json_too_deep"),
        ("bool-version.json", "json_schema_violation"),
        ("array-root.json", "json_schema_violation"),
        ("duplicate-check-names.json", "json_schema_violation"),
        ("malformed.json", "json_malformed"),
    ],
)
def test_hostile_or_invalid_json_fixtures_are_explicit_parse_failures(name: str, code: str) -> None:
    summary = json_from(fixture(name))
    assert summary.parse_status == "parse_failed"
    assert summary.parse_error_code == code
    assert (summary.tests, summary.failures, summary.skipped) == (0, 0, 0)


def test_generic_json_rejects_nan_bad_encoding_and_runaway_depth() -> None:
    assert (
        json_from(b'{"schemaVersion": NaN, "status": "passed", "checks": []}').parse_error_code
        == "json_malformed"
    )
    assert json_from(b"\xff\xfe{}").parse_error_code == "json_invalid_encoding"
    runaway = b"[" * 100_000
    started = time.monotonic()
    assert json_from(runaway).parse_error_code == "json_too_deep"
    assert time.monotonic() - started < 1.0
    padded = (
        b'{"schemaVersion": 1, "status": "passed", "checks": [], "a":'
        + b"[" * 20
        + b"]" * 20
        + b"}"
    )
    assert json_from(padded).parse_error_code == "json_too_deep"
    smuggled = json.dumps(
        {"schemaVersion": 1, "status": "passed", "checks": [], "Gate_Decision": "blocked"}
    ).encode()
    assert json_from(smuggled).parse_error_code == "json_forbidden_field"
    assert json_from(b'"just a string"').parse_error_code == "json_schema_violation"
    assert json_from(b'{"schemaVersion": 1, "status": "ok", "checks": []}').parse_error_code == (
        "json_schema_violation"
    )
    assert (
        json_from(
            b'{"schemaVersion": 1, "status": "passed", '
            b'"checks": [{"name": "", "status": "passed"}]}'
        ).parse_error_code
        == "json_schema_violation"
    )


# --- command report normalization -------------------------------------------------------


def claim(*proposals: CheckProposal) -> VerificationClaim:
    return VerificationClaim(
        claim_id="claim-suite",
        kind="conformance",
        statement="the suite passes",
        citation=ClaimCitation(origin="review_finding", origin_id="finding-1"),
        proposed_checks=proposals,
    )


def request(store: InMemoryArtifactStore) -> VerificationRequest:
    archive = store.store(
        b"archive", media_type="application/x-tar", classification="revision_archive"
    )
    return VerificationRequest(
        request_id="req-evidence",
        run_id="run-evidence",
        source=SourceRevision(
            repository="speccircuit/fixtures",
            base_sha=BASE,
            head_sha=HEAD,
            revision_artifact=archive,
        ),
        claims=(claim(CheckProposal(template_id="python.pytest")),),
        profile_id=PROFILE.profile_id,
        profile_version=PROFILE.version,
        profile_digest=PROFILE.digest(),
        policy_id=POLICY.policy_id,
        policy_version=POLICY.version,
        policy_digest=POLICY.digest(),
        environment=PROFILE.environment,
        limits=PROFILE.limits,
        deadline=NOW + timedelta(minutes=30),
    )


def suite_check(req: VerificationRequest) -> PlannedCheck:
    plan = plan_checks(req, PROFILE, POLICY)
    return next(check for check in plan.executable_checks if check.template_id == "python.pytest")


def command_result(
    check: PlannedCheck, *, exit_code: int, reports: tuple[ReportArtifact, ...], index: int
) -> CommandResult:
    return CommandResult(
        command_index=index,
        template_id=check.template_id,
        template_version=check.template_version,
        status="exited",
        exit_code=exit_code,
        duration_ms=10,
        reports=reports,
    )


def report_artifact(
    store: InMemoryArtifactStore, content: bytes, *, state: str = "present"
) -> ReportArtifact:
    return ReportArtifact(
        kind="junit_xml",
        path=SUITE,
        state=state,
        artifact=store_report(store, content, "application/xml"),
    )


def test_normalize_command_reports_covers_every_expected_report_state() -> None:
    store = InMemoryArtifactStore()
    req = request(store)
    check = suite_check(req)
    index = 0

    absent = normalize_command_reports(
        check, command_result(check, exit_code=0, reports=(), index=index), store
    )
    assert [(s.path, s.state, s.parse_status) for s in absent] == [(SUITE, "missing", "not_parsed")]

    present = normalize_command_reports(
        check,
        command_result(
            check,
            exit_code=0,
            reports=(report_artifact(store, fixture("pytest-junit.xml")),),
            index=index,
        ),
        store,
    )
    assert present[0].parse_status == "parsed" and present[0].tests == 4

    truncated = normalize_command_reports(
        check,
        command_result(
            check,
            exit_code=0,
            reports=(report_artifact(store, fixture("pytest-junit.xml"), state="truncated"),),
            index=index,
        ),
        store,
    )
    assert truncated[0].state == "truncated" and truncated[0].parse_status == "parsed"

    for state in ("missing", "oversized", "unreadable"):
        passthrough = normalize_command_reports(
            check,
            command_result(
                check,
                exit_code=0,
                reports=(ReportArtifact(kind="junit_xml", path=SUITE, state=state),),
                index=index,
            ),
            store,
        )
        assert passthrough[0].state == state and passthrough[0].parse_status == "not_parsed"
        assert passthrough[0].artifact is None

    # Duplicate report paths are refused by the execution contract itself; the adapter's
    # own duplicate guard is defence in depth and unreachable through a valid result.
    with pytest.raises(ValidationError, match="unique"):
        command_result(
            check,
            exit_code=0,
            reports=(
                report_artifact(store, fixture("pytest-junit.xml")),
                report_artifact(store, fixture("node-junit.xml")),
            ),
            index=index,
        )

    tampered_ref = report_artifact(store, fixture("pytest-junit.xml"))
    store.tamper(tampered_ref.artifact, b"<testsuite/>")
    tampered = normalize_command_reports(
        check, command_result(check, exit_code=0, reports=(tampered_ref,), index=index), store
    )
    assert tampered[0].parse_error_code == "artifact_integrity"
    assert tampered[0].state == "unreadable"

    big = report_artifact(store, b"<testsuite>" + b'<testcase name="a"/>' * 100 + b"</testsuite>")
    small_bounds = ReportBounds(max_report_bytes=64)
    oversized = normalize_command_reports(
        check,
        command_result(check, exit_code=0, reports=(big,), index=index),
        store,
        bounds=small_bounds,
    )
    assert oversized[0].state == "oversized" and oversized[0].parse_status == "not_parsed"

    wrong_kind = normalize_command_reports(
        check,
        command_result(
            check,
            exit_code=0,
            reports=(
                ReportArtifact(kind="json", path=SUITE, state="present", artifact=big.artifact),
            ),
            index=index,
        ),
        store,
    )
    assert wrong_kind[0].parse_error_code == "report_kind_mismatch"

    other = CommandResult(
        command_index=0,
        template_id="python.compileall",
        template_version=1,
        status="exited",
        exit_code=0,
        duration_ms=1,
    )
    with pytest.raises(ValueError, match="does not belong"):
        normalize_command_reports(check, other, store)


def evaluate(
    store: InMemoryArtifactStore,
    req: VerificationRequest,
    reports_by_state: dict[str, tuple[ReportArtifact, ...]],
    *,
    suite_exit_code: int = 0,
):
    plan = plan_checks(req, PROFILE, POLICY)
    spec = build_run_spec(req, plan)
    attempt = ExecutionAttempt(
        attempt_id="att-1",
        request_id=req.request_id,
        run_spec_digest=spec.digest(),
        attempt_number=1,
        environment=req.environment.identity(),
        created_at=NOW,
    )
    commands: list[CommandResult] = []
    summaries: dict[str, tuple[ReportSummary, ...]] = {}
    for index, check in enumerate(plan.executable_checks):
        if check.template_id == "python.pytest":
            result = command_result(
                check,
                exit_code=suite_exit_code,
                reports=reports_by_state.get("suite", ()),
                index=index,
            )
        else:
            result = command_result(check, exit_code=0, reports=(), index=index)
        commands.append(result)
        summaries[check.check_id] = normalize_command_reports(check, result, store)
    execution = ExecutionResult(
        attempt_id=attempt.attempt_id,
        run_spec_digest=spec.digest(),
        status="completed",
        commands=tuple(commands),
        started_at=NOW,
        finished_at=NOW + timedelta(seconds=1),
        workspace_destroyed=True,
    )
    return evaluate_attempt(req, PROFILE, POLICY, attempt, execution, summaries, recorded_at=NOW)


def suite_evidence(outcome):
    return next(e for e in outcome.evidence if e.template_id == "python.pytest")


def test_end_to_end_parser_failures_and_missing_reports_never_become_passed() -> None:
    store = InMemoryArtifactStore()
    req = request(store)
    healthy = evaluate(
        store,
        req,
        {
            "suite": (
                report_artifact(
                    store,
                    fixture("node-junit.xml")
                    .replace(b"<failure", b"<ok")
                    .replace(b"</failure>", b"</ok>")
                    .replace(b"<error", b"<ok")
                    .replace(b"</error>", b"</ok>"),
                ),
            )
        },
    )
    assert suite_evidence(healthy).status == "passed"
    assert (
        healthy.decision_for("protected_requirement:req.python-suite").status
        == "requirements_satisfied"
    )

    scenarios = {
        "missing": (),
        "billion-laughs": (report_artifact(store, fixture("billion-laughs.xml")),),
        "malformed": (report_artifact(store, fixture("malformed.xml")),),
        "external-entity-doctype": (report_artifact(store, fixture("doctype-only.xml")),),
        "empty": (report_artifact(store, fixture("empty-testsuite.xml")),),
        "truncated": (report_artifact(store, fixture("pytest-junit.xml"), state="truncated"),),
        "oversized": (ReportArtifact(kind="junit_xml", path=SUITE, state="oversized"),),
        "unreadable": (ReportArtifact(kind="junit_xml", path=SUITE, state="unreadable"),),
    }
    for name, reports in scenarios.items():
        outcome = evaluate(store, req, {"suite": reports})
        evidence = suite_evidence(outcome)
        assert evidence.status == "incomplete", name
        assert "check_passed" not in evidence.rationale_codes, name
        assert (
            outcome.decision_for("protected_requirement:req.python-suite").status == "inconclusive"
        ), name
        assert outcome.decision_for("publication").status == "inconclusive", name
        assert next(a.status for a in outcome.assessments) == "inconclusive", name

    failing = evaluate(
        store,
        req,
        {"suite": (report_artifact(store, fixture("pytest-junit.xml")),)},
        suite_exit_code=1,
    )
    assert suite_evidence(failing).status == "failed"
    assert failing.decision_for("protected_requirement:req.python-suite").status == "blocked"
    assert next(a.status for a in failing.assessments) == "contradicted"


def test_evidence_digest_covers_truncation_and_missing_markers() -> None:
    store = InMemoryArtifactStore()
    req = request(store)
    content = fixture("pytest-junit.xml")
    artifact = store_report(store, content, "application/xml")
    present = evaluate(
        store,
        req,
        {
            "suite": (
                ReportArtifact(kind="junit_xml", path=SUITE, state="present", artifact=artifact),
            )
        },
    )
    truncated = evaluate(
        store,
        req,
        {
            "suite": (
                ReportArtifact(kind="junit_xml", path=SUITE, state="truncated", artifact=artifact),
            )
        },
    )
    missing = evaluate(store, req, {"suite": ()})
    digests = {
        suite_evidence(present).digest,
        suite_evidence(truncated).digest,
        suite_evidence(missing).digest,
    }
    assert len(digests) == 3
    assert (
        suite_evidence(truncated).truncated
        and "report_truncated" in suite_evidence(truncated).rationale_codes
    )
    assert (
        suite_evidence(missing).missing
        and "report_missing" in suite_evidence(missing).rationale_codes
    )
    assert not suite_evidence(present).truncated and not suite_evidence(present).missing


def test_hostile_reports_cannot_inject_assessment_gate_or_human_fields() -> None:
    store = InMemoryArtifactStore()
    req = request(store)
    smuggled_xml = (
        b'<testsuite gateDecision="requirements_satisfied" claimSupport="supported">'
        b'<testcase name="humanDecision=resume" classname="assessment"><failure/></testcase>'
        b"</testsuite>"
    )
    outcome = evaluate(
        store, req, {"suite": (report_artifact(store, smuggled_xml),)}, suite_exit_code=1
    )
    evidence = suite_evidence(outcome)
    assert evidence.status == "failed"
    serialized = outcome.model_dump_json(by_alias=True)
    assert '"requirements_satisfied"' not in serialized.replace(
        '"status":"requirements_satisfied"', ""
    )
    assert outcome.decision_for("protected_requirement:req.python-suite").status == "blocked"
    assert next(a.status for a in outcome.assessments) == "contradicted"
    for summary in (
        json_from(fixture("forbidden-fields.json")),
        json_from(fixture("forbidden-nested.json")),
    ):
        assert summary.parse_error_code == "json_forbidden_field"
        dumped = summary.model_dump(mode="json")
        assert "gateDecision" not in json.dumps(dumped) and "humanDecision" not in json.dumps(
            dumped
        )


def test_report_bounds_are_validated_and_sarif_is_not_a_supported_kind() -> None:
    with pytest.raises(ValueError):
        ReportBounds(max_report_bytes=0)
    with pytest.raises(ValueError):
        ReportBounds(max_failure_names=51)
    with pytest.raises(ValueError):
        ReportBounds(max_name_length=501)
    mentions: list[str] = []
    for path in sorted(EVIDENCE_SOURCES.glob("*.py")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if "sarif" in line.casefold():
                mentions.append(line.strip())
    assert mentions, "the demand-driven SARIF deferral must be documented in the evidence package"
    for line in mentions:
        # Prose only: never a code literal that could name SARIF as an accepted kind.
        assert '"sarif"' not in line.casefold() and "'sarif'" not in line.casefold(), line
    joined = " ".join(mentions).casefold()
    assert "demand-driven" in joined
    with pytest.raises(ValueError):
        ReportSummary(kind="sarif", path="r.sarif", state="missing", parse_status="not_parsed")
