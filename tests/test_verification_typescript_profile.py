"""The TypeScript verification profile, its dependency hydration, and reviewer prompting."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

from speccircuit_adapters.execution import (
    EXTRACT_ARCHIVE_SOURCE,
    PodmanExecutionEnvironment,
    RunOutcome,
    revision_lockfile_digest,
)
from speccircuit_core.execution import ExecutionInfrastructureError
from speccircuit_pr_review.verification_stage import (
    VerificationRollout,
    proposable_templates_prompt,
)
from speccircuit_verification.policy import ProtectedRegistry
from support.execution_fakes import InMemoryArtifactStore
from test_podman_executor import DIGEST, ScriptedPodman, archive, attempt, run_spec

_LOCK = b"lockfileVersion: '9.0'\n"


def _tar(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as bundle:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            bundle.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def test_typescript_profile_and_policy_are_installed_and_valid() -> None:
    registry = ProtectedRegistry.installed()
    profile = registry.profile("pilot.typescript", 1)
    policy = registry.policy("pilot.typescript", 1)

    assert {t.template_id for t in profile.templates} == {
        "js.rstest.reproduce",
        "js.vitest.reproduce",
        "node.test",
        "node.test.reproduce",
        "ts.tsc",
    }
    assert profile.environment.network_mode == "none"
    assert all(not template.capabilities for template in profile.templates)
    assert policy.denied_capabilities == ("credentials", "host_filesystem", "network_egress")
    # Every reproduction is report-based: a runner that cannot start writes no JUnit
    # report, so missing dependencies read as incomplete, never as a failing test.
    for template in profile.templates:
        if template.kind == "reproduction":
            assert template.evidence_kind == "junit_xml"
    # The registry still serves the Python pair unchanged.
    assert registry.profile("pilot.python", 1).profile_id == "pilot.python"


def test_reproduction_targets_accept_test_files_and_refuse_everything_else() -> None:
    profile = ProtectedRegistry.installed().profile("pilot.typescript", 1)
    rstest = profile.template("js.rstest.reproduce")
    assert rstest is not None
    target = rstest.parameter("test_target")
    assert target is not None

    assert target.validate_value("components/Filter/Filter.test.tsx")
    for hostile in (
        "../outside.test.ts",
        "--config=evil.js",
        "components/Filter/Filter.tsx",
        "/abs/Filter.test.ts",
    ):
        with pytest.raises(ValueError):
            target.validate_value(hostile)
    # The fixed wrapper references only the declared parameter.
    assert rstest.argv[:2] == ("node", "-e")
    assert rstest.argv[-1] == "{test_target}"


def test_lockfile_digest_reads_the_root_lockfile_with_and_without_a_prefix() -> None:
    expected = hashlib.sha256(_LOCK).hexdigest()
    plain = _tar({"pnpm-lock.yaml": _LOCK, "pkg/package-lock.json": b"nested"})
    prefixed = _tar({"repo-abc/pnpm-lock.yaml": _LOCK, "repo-abc/src/a.ts": b"x"})

    assert revision_lockfile_digest(plain, strip=False) == expected
    assert revision_lockfile_digest(prefixed, strip=True) == expected
    assert revision_lockfile_digest(_tar({"src/a.ts": b"x"}), strip=False) is None
    assert revision_lockfile_digest(b"not a tar", strip=False) is None


def _environment(tmp_path: Path, dependency_root: Path | None):
    runner = ScriptedPodman()
    environment = PodmanExecutionEnvironment(
        podman_executable="/usr/bin/podman",
        image_digest=DIGEST,
        workspace_root=tmp_path / "workspaces",
        runner=runner,
        dependency_root=dependency_root,
    )
    return environment, runner


def test_matching_dependency_archive_is_streamed_after_the_source(tmp_path: Path) -> None:
    dependencies = tmp_path / "deps"
    dependencies.mkdir()
    deps_archive = _tar({"node_modules/vitest/vitest.mjs": b"export {}"})
    (dependencies / f"{hashlib.sha256(_LOCK).hexdigest()}.tar").write_bytes(deps_archive)
    environment, runner = _environment(tmp_path, dependencies)
    store = InMemoryArtifactStore()
    source = _tar({"pnpm-lock.yaml": _LOCK, "src/a.test.ts": b"test"})
    spec = run_spec(store, archive_ref=archive(store, source))
    handle = environment.create(attempt(spec), spec)
    streamed: list[bytes | None] = []

    def handler(argv, input) -> RunOutcome:
        streamed.append(input)
        assert argv[argv.index("-c") + 1] == EXTRACT_ARCHIVE_SOURCE
        return RunOutcome(0, b"1\n", b"")

    runner.exec_handler = handler
    environment.materialize(handle, spec.source, store)
    assert streamed == [source, deps_archive]

    runner.exec_handler = lambda argv, input: (
        RunOutcome(0, b"1\n", b"") if input == source else RunOutcome(3, b"", b"hardlink\n")
    )
    with pytest.raises(ExecutionInfrastructureError) as rejected:
        environment.materialize(handle, spec.source, store)
    assert rejected.value.failure_code == "dependency_archive_rejected"


def test_no_dependency_root_or_no_match_adds_nothing(tmp_path: Path) -> None:
    store = InMemoryArtifactStore()
    source = _tar({"pnpm-lock.yaml": _LOCK})
    for root in (None, tmp_path / "empty"):
        if root is not None:
            root.mkdir()
        environment, runner = _environment(tmp_path, root)
        spec = run_spec(store, archive_ref=archive(store, source))
        handle = environment.create(attempt(spec), spec)
        streamed: list[bytes | None] = []
        runner.exec_handler = lambda argv, input, seen=streamed: (
            seen.append(input) or RunOutcome(0, b"1\n", b"")
        )
        environment.materialize(handle, spec.source, store)
        assert streamed == [source]


def test_dependency_root_must_be_an_absolute_directory(tmp_path: Path) -> None:
    with pytest.raises(ExecutionInfrastructureError) as invalid:
        _environment(tmp_path, Path("relative/deps"))
    assert invalid.value.failure_code == "dependency_root_invalid"


class _Dependencies:
    def __init__(self, mode: str, profile_id: str) -> None:
        self.registry = ProtectedRegistry.installed()
        self.rollout = VerificationRollout(
            mode=mode,
            profile_id=profile_id,
            policy_id="pilot.typescript",
        )


def test_reviewer_is_told_which_reproduction_templates_exist() -> None:
    text = proposable_templates_prompt(_Dependencies("shadow", "pilot.typescript"))

    assert "(pilot.typescript v1)" in text
    assert "- js.rstest.reproduce:" in text
    assert "- js.vitest.reproduce:" in text
    assert "- node.test.reproduce:" in text
    assert "ts.tsc" not in text  # static checks cannot support a defect claim
    assert "test_target (relative_path, required" in text
    assert proposable_templates_prompt(_Dependencies("disabled", "pilot.typescript")) == ""
    assert proposable_templates_prompt(None) == ""


def _v2_dependencies(mode: str = "shadow") -> _Dependencies:
    dependencies = _Dependencies(mode, "pilot.typescript")
    dependencies.rollout = VerificationRollout(
        mode=mode,
        profile_id="pilot.typescript",
        profile_version=2,
        policy_id="pilot.typescript",
    )
    return dependencies


def test_profile_v2_keeps_v1_and_adds_the_transform_observation() -> None:
    registry = ProtectedRegistry.installed()
    v1 = registry.profile("pilot.typescript", 1)
    v2 = registry.profile("pilot.typescript", 2)

    assert {t.template_id for t in v2.templates} == {
        *(t.template_id for t in v1.templates),
        "js.script.transform",
    }
    for template in v1.templates:
        assert v2.template(template.template_id) == template
    transform = v2.template("js.script.transform")
    assert transform is not None
    # Evidence only: a generic check can never support or contradict a defect claim.
    assert (transform.kind, transform.evidence_kind) == ("generic", "exit_code")
    assert transform.argv[:2] == ("node", "-e")
    assert transform.argv[-2:] == ("{script}", "{arguments}")
    assert not transform.capabilities


def test_transform_parameters_refuse_paths_outside_and_option_injection() -> None:
    transform = ProtectedRegistry.installed().profile("pilot.typescript", 2).template(
        "js.script.transform"
    )
    assert transform is not None
    script = transform.parameter("script")
    arguments = transform.parameter("arguments")
    assert script is not None and arguments is not None

    assert script.validate_value("scripts/iconMigrate.ts")
    assert arguments.validate_value("+dry-run +only close,add apps/Core")
    assert arguments.default == "_"
    for hostile in ("../outside.ts", "/abs/run.ts", "--require=evil.js", "scripts/x.sh"):
        with pytest.raises(ValueError):
            script.validate_value(hostile)
    for hostile in ("--dry-run", "a;rm -rf", "a\nb", "$(id)"):
        with pytest.raises(ValueError):
            arguments.validate_value(hostile)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_transform_wrapper_records_what_a_script_rewrites(tmp_path: Path) -> None:
    transform = ProtectedRegistry.installed().profile("pilot.typescript", 2).template(
        "js.script.transform"
    )
    assert transform is not None
    (tmp_path / "app").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "app" / "Modal.tsx").write_text('const a = <Icon name="close" />;\nconst b = 1;\n')
    (tmp_path / "node_modules" / "skip.js").write_text("close\n")
    (tmp_path / "scripts" / "migrate.mjs").write_text(
        "import fs from 'node:fs';\n"
        "const only = process.argv[process.argv.indexOf('--only') + 1];\n"
        "const text = fs.readFileSync('app/Modal.tsx', 'utf8');\n"
        "fs.writeFileSync('app/Modal.tsx', text.replace('name=\"close\"', 'name=\"xmark\"'));\n"
        "fs.writeFileSync('node_modules/skip.js', 'xmark\\n');\n"
        "process.exit(only === 'close' ? 0 : 3);\n"
    )

    completed = subprocess.run(
        ["node", "-e", transform.argv[2], "scripts/migrate.mjs", "+only close"],
        cwd=tmp_path,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    report_path = tmp_path / ".speccircuit-verification" / "transform-diff.json"
    report = json.loads(report_path.read_text())
    assert report["arguments"] == ["--only", "close"]
    assert report["exitCode"] == 0 and report["changedFileCount"] == 1
    assert report["files"] == [
        {
            "path": "app/Modal.tsx",
            "status": "modified",
            "removedCount": 1,
            "addedCount": 1,
            "removed": ['const a = <Icon name="close" />;'],
            "added": ['const a = <Icon name="xmark" />;'],
        }
    ]
    # The placeholder default means "no arguments"; a failing script's status passes through.
    default = subprocess.run(
        ["node", "-e", transform.argv[2], "scripts/migrate.mjs", "_"],
        cwd=tmp_path,
        capture_output=True,
        check=False,
    )
    assert default.returncode == 3


def test_reviewer_is_told_about_the_transform_observation_on_v2() -> None:
    text = proposable_templates_prompt(_v2_dependencies())

    assert "(pilot.typescript v2)" in text
    assert "- node.test.reproduce:" in text
    assert "Observation templates record evidence without judging a claim." in text
    assert "- js.script.transform:" in text
    assert '"+dry-run +only close,add apps/Core"' in text
    assert "Observation templates" not in proposable_templates_prompt(
        _Dependencies("shadow", "pilot.typescript")
    )


def _authored():
    template = ProtectedRegistry.installed().profile("pilot.typescript", 3).template(
        "js.rstest.authored"
    )
    assert template is not None
    return template


def test_profile_v3_keeps_v2_and_adds_the_authored_test_observation() -> None:
    registry = ProtectedRegistry.installed()
    v2 = registry.profile("pilot.typescript", 2)
    v3 = registry.profile("pilot.typescript", 3)

    assert {t.template_id for t in v3.templates} == {
        *(t.template_id for t in v2.templates),
        "js.rstest.authored",
    }
    for template in v2.templates:
        assert v3.template(template.template_id) == template
    authored = _authored()
    # Evidence only until base-revision runs exist: a test the reviewer wrote for its own
    # finding can never support the claim or reach a gate by itself.
    assert (authored.kind, authored.evidence_kind) == ("generic", "junit_xml")
    assert authored.argv[:2] == ("node", "-e")
    assert authored.argv[-2:] == ("{test_path}", "{test_source}")
    assert not authored.capabilities


def test_authored_test_parameters_confine_the_path_and_refuse_options() -> None:
    authored = _authored()
    path = authored.parameter("test_path")
    source = authored.parameter("test_source")
    assert path is not None and source is not None

    assert path.validate_value("web/useTask.speccircuit-repro.test.ts")
    assert path.validate_value("apps/Insights/hooks/useTask.speccircuit-repro.test.tsx")
    for hostile in (
        "web/useTask.test.ts",  # an existing-style test name could shadow a real test
        "../outside.speccircuit-repro.test.ts",
        "/abs/x.speccircuit-repro.test.ts",
        "--config=evil.speccircuit-repro.test.ts",
        "web/./x.speccircuit-repro.test.ts",
        "web/x.speccircuit-repro.test.sh",
    ):
        with pytest.raises(ValueError):
            path.validate_value(hostile)
    assert source.validate_value("import { test } from '@rstest/core'; test('x', () => {});")
    for hostile in ("line one\nline two", "-r evil", "x" * 4097):
        with pytest.raises(ValueError):
            source.validate_value(hostile)


def test_authored_source_reaches_the_sandbox_as_one_verbatim_argument() -> None:
    from speccircuit_verification import CheckParameter, CheckProposal, build_command
    from speccircuit_verification.planning import resolve_parameters

    authored = _authored()
    test_source = "const s = '{test_path} {directory} $(id) `x`'; test('y', () => {});"
    proposal = CheckProposal(
        template_id="js.rstest.authored",
        parameters=(
            CheckParameter(name="test_path", value="web/a.speccircuit-repro.test.ts"),
            CheckParameter(name="test_source", value=test_source),
        ),
    )

    values, problems = resolve_parameters(authored, proposal)
    command = build_command(authored, values)

    assert problems == ()
    assert command.argv[-2:] == ("web/a.speccircuit-repro.test.ts", test_source)
    assert command.argv[2] == authored.argv[2]


def _fake_rstest(root: Path, status: int) -> None:
    runner = root / "node_modules" / "@rstest" / "core" / "bin"
    runner.mkdir(parents=True)
    (runner / "rstest.js").write_text(
        "const fs = require('node:fs');\n"
        "const target = process.argv[process.argv.length - 1];\n"
        "const text = fs.readFileSync(target, 'utf8').trim();\n"
        "process.stdout.write('banner\\n<?xml version=\"1.0\"?><testsuites>'"
        " + '<testsuite name=\"' + target + '\" tests=\"1\"><testcase name=\"' + text.length"
        " + '\"/></testsuite></testsuites>\\ntrailer');\n"
        f"process.exit({status});\n"
    )


def _run_authored(root: Path, target: str, source: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["node", "-e", _authored().argv[2], target, source],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_authored_wrapper_writes_the_test_runs_it_and_keeps_the_report(tmp_path: Path) -> None:
    (tmp_path / "web").mkdir()
    _fake_rstest(tmp_path, 1)
    source = "test('report loads after success', () => { expect(1).toBe(2); });"

    completed = _run_authored(tmp_path, "web/useTask.speccircuit-repro.test.ts", source)

    assert completed.returncode == 1, completed.stderr
    written = tmp_path / "web" / "useTask.speccircuit-repro.test.ts"
    assert written.read_text() == source + "\n"
    report = (tmp_path / ".speccircuit-verification" / "junit-rstest-authored.xml").read_text()
    assert report.startswith("<?xml") and report.endswith("</testsuites>")
    assert f'name="{len(source)}"' in report


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_authored_wrapper_refuses_existing_missing_and_escaping_paths(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    (workspace / "web").mkdir(parents=True)
    outside.mkdir()
    (workspace / "linked").symlink_to(outside, target_is_directory=True)
    existing = workspace / "web" / "kept.speccircuit-repro.test.ts"
    existing.write_text("original\n")
    _fake_rstest(workspace, 0)

    for target, reason in (
        ("web/kept.speccircuit-repro.test.ts", "already exists"),
        ("missing/x.speccircuit-repro.test.ts", "does not exist"),
        ("linked/x.speccircuit-repro.test.ts", "leaves the workspace"),
    ):
        refused = _run_authored(workspace, target, "test('x', () => {});")
        assert refused.returncode == 2, target
        assert reason in refused.stderr
    assert existing.read_text() == "original\n"
    assert list(outside.iterdir()) == []
    # A refused write leaves no report, so the check reads as incomplete, never failed.
    assert not (workspace / ".speccircuit-verification").exists()


def test_reviewer_is_told_how_to_author_a_test_on_v3() -> None:
    dependencies = _Dependencies("shadow", "pilot.typescript")
    dependencies.rollout = VerificationRollout(
        mode="shadow",
        profile_id="pilot.typescript",
        profile_version=3,
        policy_id="pilot.typescript",
    )
    text = proposable_templates_prompt(dependencies)

    assert "(pilot.typescript v3)" in text
    assert "- js.rstest.authored:" in text
    assert "on one line" in text
    assert ".speccircuit-repro.test.ts" in text
    assert "never commands or configuration" in text
    assert "js.rstest.authored" not in proposable_templates_prompt(_v2_dependencies())
