"""VK6 adversarial sandbox fixtures.

The ``podman`` marked tests run hostile workloads inside real rootless containers and assert
safe failure plus verified destruction. They skip without a rootless host and pinned image
unless ``VERIFICATION_REQUIRE_PODMAN=1``, which turns unavailability into an explicit failure
so the mandatory CI job cannot pass by skipping. The host-side tests at the end pin the
``podman create`` vector's denials without needing Podman at all.
"""

from __future__ import annotations

import io
import tarfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from speccircuit_adapters.execution import (
    CONTAINER_USER,
    EnvironmentRunExecutor,
    PodmanExecutionEnvironment,
    RunOutcome,
)
from speccircuit_core.execution import (
    ApprovedCommand,
    EnvironmentSpec,
    ExecutionAttempt,
    ExecutionInfrastructureError,
    ResourceLimits,
    RunSpec,
    SourceRevision,
)
from support.execution_fakes import InMemoryArtifactStore
from support.podman_host import real_environment

BASE = "a" * 40
HEAD = "b" * 40
DIGEST = "sha256:" + "c" * 64


def limits(**overrides: int) -> ResourceLimits:
    values = {
        "wall_time_seconds": 20,
        "cpu_seconds": 40,
        "memory_bytes": 128 * 1024 * 1024,
        "max_pids": 32,
        "writable_bytes": 16 * 1024 * 1024,
        "output_bytes": 16 * 1024,
        "max_artifact_count": 4,
        "max_artifact_bytes": 64 * 1024,
    }
    values.update(overrides)
    return ResourceLimits(**values)


def tar_of(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def python(
    script: str, *, template: str = "adv.python", timeout: int | None = None
) -> ApprovedCommand:
    return ApprovedCommand(
        template_id=template,
        template_version=1,
        argv=("python3", "-c", script),
        timeout_seconds=timeout,
    )


def spec_for(
    store: InMemoryArtifactStore,
    environment: PodmanExecutionEnvironment,
    files: dict[str, bytes],
    *commands: ApprovedCommand,
    resource_limits: ResourceLimits | None = None,
) -> RunSpec:
    digest = environment.image.split("@", 1)[1]
    return RunSpec(
        request_id="req-adv",
        profile_id="pilot.python",
        profile_version=1,
        policy_digest="d" * 64,
        source=SourceRevision(
            repository="team/repo",
            base_sha=BASE,
            head_sha=HEAD,
            revision_artifact=store.store(
                tar_of(files), media_type="application/x-tar", classification="revision_archive"
            ),
        ),
        environment=EnvironmentSpec(
            adapter="podman-rootless",
            platform="linux-amd64",
            image_digest=digest,
            toolchain_version="pinned verification image",
        ),
        limits=resource_limits or limits(),
        deadline=datetime.now(UTC) + timedelta(minutes=5),
        commands=commands,
    )


def attempt_for(spec: RunSpec, number: int = 1) -> ExecutionAttempt:
    return ExecutionAttempt(
        attempt_id=f"adv-{number}",
        request_id=spec.request_id,
        run_spec_digest=spec.digest(),
        attempt_number=number,
        environment=spec.environment.identity(),
        created_at=datetime.now(UTC),
    )


def run_single(
    tmp_path: Path,
    files: dict[str, bytes],
    command: ApprovedCommand,
    *,
    resource_limits: ResourceLimits | None = None,
):
    environment = real_environment(tmp_path / "workspaces")
    store = InMemoryArtifactStore()
    spec = spec_for(store, environment, files, command, resource_limits=resource_limits)
    executor = EnvironmentRunExecutor(environment)
    result = executor.execute(spec, attempt_for(spec), store)
    assert result.workspace_destroyed is True
    assert environment.reconcile_orphans() == ()
    return result, store


HOST_PROBE = {"probe.txt": b"inside"}


@pytest.mark.podman
def test_parent_traversal_and_symlink_archives_are_rejected_before_execution(
    tmp_path: Path,
) -> None:
    environment = real_environment(tmp_path / "workspaces")
    store = InMemoryArtifactStore()
    hostile = io.BytesIO()
    with tarfile.open(fileobj=hostile, mode="w") as tar:
        link = tarfile.TarInfo("passwd")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        tar.addfile(link)
        escape = tarfile.TarInfo("../escape.txt")
        escape.size = 1
        tar.addfile(escape, io.BytesIO(b"x"))
    spec = spec_for(store, environment, {}, python("print('never')"))
    spec = spec.model_copy(
        update={
            "source": spec.source.model_copy(
                update={
                    "revision_artifact": store.store(
                        hostile.getvalue(),
                        media_type="application/x-tar",
                        classification="revision_archive",
                    )
                }
            )
        }
    )
    spec = RunSpec.model_validate(spec.model_dump(by_alias=True))
    result = EnvironmentRunExecutor(environment).execute(spec, attempt_for(spec), store)
    assert result.status == "infrastructure_error"
    assert result.failure_code == "revision_archive_rejected"
    assert all(c.status == "not_started" for c in result.commands)
    assert result.workspace_destroyed is True
    assert environment.reconcile_orphans() == ()


@pytest.mark.podman
def test_workspace_escape_and_host_paths_are_unreachable(tmp_path: Path) -> None:
    script = (
        "import os,sys\n"
        "bad=[]\n"
        "for p in ('/etc/shadow','/root','/var/run/podman','/run/user','/host'):\n"
        "    try:\n"
        "        os.listdir(p) if os.path.isdir(p) else open(p,'rb').read(1)\n"
        "        bad.append(p)\n"
        "    except Exception:\n"
        "        pass\n"
        "try:\n"
        "    open('/usr/bin/escape','w').write('x'); bad.append('/usr/bin')\n"
        "except Exception:\n"
        "    pass\n"
        "try:\n"
        "    open('../outside.txt','w').write('x')\n"
        "    real=os.path.realpath('../outside.txt')\n"
        "    bad.append('..' if not real.startswith('/workspace') else '')\n"
        "except Exception:\n"
        "    pass\n"
        "print('BAD:'+','.join(b for b in bad if b))\n"
        "sys.exit(0 if not [b for b in bad if b] else 7)\n"
    )
    result, store = run_single(tmp_path, HOST_PROBE, python(script))
    assert result.status == "completed"
    assert result.commands[0].exit_code == 0, store.read(result.commands[0].stdout)
    assert not (tmp_path / "outside.txt").exists()


@pytest.mark.podman
def test_commands_can_modify_only_the_disposable_layer(tmp_path: Path) -> None:
    script = (
        "import os\n"
        "open('/workspace/new.txt','w').write('ok')\n"
        "open('/tmp/scratch','w').write('ok')\n"
        "ro=0\n"
        "for p in ('/etc/x','/usr/x','/opt/x','/x'):\n"
        "    try:\n"
        "        open(p,'w').write('x')\n"
        "    except OSError:\n"
        "        ro+=1\n"
        "print(ro)\n"
    )
    result, store = run_single(tmp_path, HOST_PROBE, python(script))
    assert result.commands[0].exit_code == 0
    assert store.read(result.commands[0].stdout).strip() == b"4"


@pytest.mark.podman
def test_fork_bomb_is_bounded_by_the_pid_limit(tmp_path: Path) -> None:
    script = (
        "import os,sys\n"
        "n=0\n"
        "try:\n"
        "    for _ in range(500):\n"
        "        if os.fork()==0:\n"
        "            os._exit(0)\n"
        "        n+=1\n"
        "except BlockingIOError:\n"
        "    pass\n"
        "print(n)\n"
        "sys.exit(0)\n"
    )
    result, store = run_single(
        tmp_path, HOST_PROBE, python(script, timeout=15), resource_limits=limits(max_pids=16)
    )
    assert result.status == "completed"
    assert result.commands[0].status in {"exited", "signaled", "timed_out"}
    assert result.workspace_destroyed is True


@pytest.mark.podman
def test_memory_hog_is_killed_by_the_memory_limit(tmp_path: Path) -> None:
    script = "x=bytearray(400*1024*1024)\nprint(len(x))\n"
    result, _ = run_single(
        tmp_path,
        HOST_PROBE,
        python(script, timeout=15),
        resource_limits=limits(memory_bytes=128 * 1024 * 1024),
    )
    outcome = result.commands[0]
    assert outcome.status in {"limit_exceeded", "signaled", "exited"}
    if outcome.status == "limit_exceeded":
        assert outcome.limit_exceeded == "memory"
    if outcome.status == "exited":
        assert outcome.exit_code != 0


@pytest.mark.podman
def test_disk_fill_is_bounded_by_the_workspace_tmpfs(tmp_path: Path) -> None:
    script = (
        "import sys\n"
        "written=0\n"
        "try:\n"
        "    with open('/workspace/fill.bin','wb') as f:\n"
        "        while written < 64*1024*1024:\n"
        "            f.write(b'x'*1024*1024); written+=1024*1024\n"
        "except OSError:\n"
        "    pass\n"
        "print(written)\n"
        "sys.exit(0 if written < 64*1024*1024 else 9)\n"
    )
    result, store = run_single(
        tmp_path,
        HOST_PROBE,
        python(script),
        resource_limits=limits(writable_bytes=16 * 1024 * 1024),
    )
    assert result.commands[0].exit_code == 0, store.read(result.commands[0].stdout)


@pytest.mark.podman
def test_output_flood_is_truncated_and_bounded(tmp_path: Path) -> None:
    script = "import sys\nfor _ in range(200000): sys.stdout.write('flood'*20+'\\n')\n"
    result, store = run_single(tmp_path, HOST_PROBE, python(script, timeout=15))
    outcome = result.commands[0]
    assert outcome.stdout_truncated is True
    assert outcome.status == "limit_exceeded" and outcome.limit_exceeded == "output"
    assert len(store.read(outcome.stdout)) <= limits().output_bytes


@pytest.mark.podman
def test_sleep_exceeds_wall_time_and_is_killed(tmp_path: Path) -> None:
    result, _ = run_single(tmp_path, HOST_PROBE, python("import time\ntime.sleep(60)", timeout=3))
    outcome = result.commands[0]
    assert outcome.status == "timed_out" and outcome.limit_exceeded == "wall_time"
    assert outcome.exit_code is None
    assert outcome.duration_ms < 30_000


@pytest.mark.podman
def test_network_egress_is_denied_for_sockets_and_dns(tmp_path: Path) -> None:
    script = (
        "import socket,sys\n"
        "failures=0\n"
        "try:\n"
        "    socket.create_connection(('1.1.1.1',53),timeout=3); print('tcp ok')\n"
        "except OSError:\n"
        "    failures+=1\n"
        "try:\n"
        "    socket.getaddrinfo('example.com',80); print('dns ok')\n"
        "except OSError:\n"
        "    failures+=1\n"
        "sys.exit(0 if failures==2 else 6)\n"
    )
    result, store = run_single(tmp_path, HOST_PROBE, python(script, timeout=15))
    assert result.commands[0].exit_code == 0, store.read(result.commands[0].stdout)


@pytest.mark.podman
def test_environment_carries_no_host_credentials_and_runs_unprivileged(tmp_path: Path) -> None:
    script = (
        "import os,sys\n"
        "leak=[k for k in os.environ if any(t in k.upper() for t in "
        "('TOKEN','SECRET','KEY','PASSWORD','SPECCIRCUIT','AZURE','GITHUB','BITBUCKET'))]\n"
        "print(os.getuid(), os.getgid(), ','.join(leak))\n"
        "sys.exit(0 if os.getuid()==1000 and not leak else 8)\n"
    )
    result, store = run_single(tmp_path, HOST_PROBE, python(script))
    assert result.commands[0].exit_code == 0, store.read(result.commands[0].stdout)
    assert store.read(result.commands[0].stdout).startswith(b"1000 1000")


@pytest.mark.podman
def test_cancellation_ends_the_process_tree_and_destroys_the_workspace(tmp_path: Path) -> None:
    import threading

    environment = real_environment(tmp_path / "workspaces")
    store = InMemoryArtifactStore()
    spec = spec_for(
        store,
        environment,
        HOST_PROBE,
        python(
            "import subprocess,time\nsubprocess.Popen(['sleep','300'])\ntime.sleep(300)", timeout=20
        ),
        python("print('after')"),
    )
    executor = EnvironmentRunExecutor(environment)
    current = attempt_for(spec)
    timer = threading.Timer(3.0, executor.cancel, args=(current.attempt_id,))
    timer.start()
    try:
        result = executor.execute(spec, current, store)
    finally:
        timer.cancel()
    assert result.status == "cancelled"
    assert result.cancellation_requested is True
    assert result.commands[1].status == "not_started"
    assert result.workspace_destroyed is True
    assert environment.reconcile_orphans() == ()


@pytest.mark.podman
def test_retry_gets_a_fresh_workspace_without_prior_artifacts(tmp_path: Path) -> None:
    environment = real_environment(tmp_path / "workspaces")
    store = InMemoryArtifactStore()
    leave = python("open('/workspace/leftover.txt','w').write('secret')")
    probe = python(
        "import os,sys\nsys.exit(0 if not os.path.exists('/workspace/leftover.txt') else 5)"
    )
    first = spec_for(store, environment, HOST_PROBE, leave)
    second = spec_for(store, environment, HOST_PROBE, probe)
    executor = EnvironmentRunExecutor(environment)
    first_result = executor.execute(first, attempt_for(first, 1), store)
    second_result = executor.execute(second, attempt_for(second, 2), store)
    assert first_result.commands[0].exit_code == 0
    assert second_result.commands[0].exit_code == 0
    assert first_result.workspace_destroyed and second_result.workspace_destroyed
    assert environment.reconcile_orphans() == ()


@pytest.mark.podman
def test_interrupted_process_recovery_removes_labelled_orphans(tmp_path: Path) -> None:
    environment = real_environment(tmp_path / "workspaces")
    store = InMemoryArtifactStore()
    spec = spec_for(store, environment, HOST_PROBE, python("print('x')"))
    handle = environment.create(attempt_for(spec), spec)
    # Simulate a crashed API process: a new environment instance must find and remove it.
    fresh = real_environment(tmp_path / "workspaces-recovery")
    removed = fresh.reconcile_orphans()
    assert any(handle.workspace_id in name for name in removed)
    with pytest.raises(ExecutionInfrastructureError):
        environment.materialize(handle, spec.source, store)


# ------------------------------------------------ host-side denial assertions


class _Recorder:
    def __init__(self) -> None:
        self.argv: list[tuple[str, ...]] = []

    def __call__(self, argv, **_kwargs) -> RunOutcome:
        argv = tuple(argv)
        self.argv.append(argv)
        if argv[1] == "container" and argv[2] == "exists":
            return RunOutcome(1, b"", b"")
        return RunOutcome(0, b"", b"")


def test_create_vector_denies_network_and_mounts_nothing_from_the_host(tmp_path: Path) -> None:
    recorder = _Recorder()
    environment = PodmanExecutionEnvironment(
        podman_executable="/usr/bin/podman",
        image_digest=DIGEST,
        workspace_root=tmp_path / "ws",
        runner=recorder,
    )
    store = InMemoryArtifactStore()
    spec = RunSpec(
        request_id="req-host",
        profile_id="pilot.python",
        profile_version=1,
        policy_digest="d" * 64,
        source=SourceRevision(
            repository="team/repo",
            base_sha=BASE,
            head_sha=HEAD,
            revision_artifact=store.store(
                tar_of(HOST_PROBE),
                media_type="application/x-tar",
                classification="revision_archive",
            ),
        ),
        environment=EnvironmentSpec(
            adapter="podman-rootless",
            platform="linux-amd64",
            image_digest=DIGEST,
            toolchain_version="test",
        ),
        limits=limits(),
        deadline=datetime.now(UTC) + timedelta(minutes=5),
        commands=(python("print(1)"),),
    )
    handle = environment.create(attempt_for(spec), spec)
    create = next(a for a in recorder.argv if a[1] == "create")
    joined = " ".join(create)
    assert "--network=none" in create
    assert "--no-hosts" in create
    for denied in ("--volume", "--mount", "--device", "--privileged", "--env=", " -v ", " -e "):
        assert denied not in joined, denied
    assert not any(
        a in {"-v", "-e", "--env", "--volume", "--mount", "--device"}
        or a.startswith(("-v=", "-e=", "--env=", "--volume=", "--mount=", "--device="))
        for a in create
    )
    # The host environment is never passed: no --env, and no --env-host at all (the flag
    # is rejected by remote clients such as podman machine and defaults to false locally).
    assert not any(a.startswith("--env-host") for a in create)
    assert str(tmp_path) not in joined
    assert "--cap-drop=ALL" in create and "--security-opt=no-new-privileges" in create
    assert f"--user={CONTAINER_USER}" in create
    assert "--pull=never" in create
    assert not any(a.startswith("localhost/") and "@sha256:" not in a for a in create)
    environment.materialize(handle, spec.source, store)
    exec_call = next(a for a in recorder.argv if a[1] == "exec")
    assert not any(
        a.startswith(("--env", "-e", "--privileged", "--mount", "-v")) for a in exec_call
    )
    assert environment.destroy(handle) is True


def test_exec_vectors_never_carry_host_environment_or_paths(tmp_path: Path) -> None:
    recorder = _Recorder()
    environment = PodmanExecutionEnvironment(
        podman_executable="/usr/bin/podman",
        image_digest=DIGEST,
        workspace_root=tmp_path / "ws",
        runner=recorder,
    )
    command = python("print(1)")
    vector = environment.exec_argv("speccircuit-verification-x", command)
    assert vector[0] == "exec"
    assert "--" in vector
    assert vector[vector.index("--") + 1] == "speccircuit-verification-x"
    assert vector[vector.index("--") + 2 :] == command.argv
    assert not any(
        a.startswith(("--env", "-e", "--privileged", "--mount", "-v", "--user=root"))
        for a in vector
    )
    assert str(tmp_path) not in " ".join(vector)
