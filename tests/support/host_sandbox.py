"""A stand-in for the ``podman`` executable that runs ``exec`` calls as host processes.

Tests only. The Podman adapter's own scripts (archive extraction, report directories,
report reader) and the approved command vectors execute for real, with the container
workspace mapped to a temporary host directory. Nothing is isolated, so only fixture
content a test wrote itself may run here. It proves what the adapter asks the container to
do; it proves nothing about the container, which the ``podman``-marked suites cover.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from speccircuit_adapters.execution import CONTAINER_WORKSPACE, RunOutcome


class HostProcessPodman:
    """Runner for ``PodmanExecutionEnvironment`` backed by one host directory."""

    def __init__(self, workspace: Path) -> None:
        workspace.mkdir(parents=True, exist_ok=True)
        self.workspace = workspace
        self.live: set[str] = set()
        self.executed: list[tuple[str, ...]] = []

    def _translate(self, value: str) -> str:
        if value == CONTAINER_WORKSPACE:
            return str(self.workspace)
        if value.startswith(f"{CONTAINER_WORKSPACE}/"):
            return str(self.workspace / value[len(CONTAINER_WORKSPACE) + 1 :])
        return value

    def __call__(
        self,
        argv,
        *,
        input=None,
        timeout=None,
        max_output_bytes=0,
        kill_on_overflow=True,
    ) -> RunOutcome:
        arguments = tuple(argv)[1:]
        subcommand = arguments[0]
        if subcommand == "create":
            name = next(a for a in arguments if a.startswith("--name="))
            self.live.add(name.removeprefix("--name="))
            return RunOutcome(0, b"", b"")
        if subcommand == "rm":
            self.live.discard(arguments[-1])
            return RunOutcome(0, b"", b"")
        if subcommand == "container" and arguments[1] == "exists":
            return RunOutcome(0 if arguments[2] in self.live else 1, b"", b"")
        if subcommand == "inspect":
            return RunOutcome(0, b"false\n", b"")
        if subcommand in {"start", "kill"}:
            return RunOutcome(0, b"", b"")
        if subcommand != "exec":
            raise AssertionError(f"unexpected podman call: {arguments}")
        separator = arguments.index("--")
        workdir = self.workspace
        for flag in arguments[1:separator]:
            if flag.startswith("--workdir="):
                workdir = Path(self._translate(flag.removeprefix("--workdir=")))
        command = [self._translate(value) for value in arguments[separator + 2 :]]
        self.executed.append(tuple(arguments[separator + 2 :]))
        if command[0] == "python3":
            command[0] = sys.executable
        try:
            completed = subprocess.run(
                command,
                cwd=workdir,
                input=input,
                capture_output=True,
                timeout=timeout,
                check=False,
                env={"PATH": os.environ.get("PATH", "")},
            )
        except subprocess.TimeoutExpired:
            return RunOutcome(None, b"", b"", timed_out=True)
        except OSError as error:
            # ``podman exec`` reports a working directory or executable it cannot use
            # as exit 126/127 rather than raising.
            return RunOutcome(127, b"", str(error).encode())
        return RunOutcome(completed.returncode, completed.stdout, completed.stderr)


__all__ = ["HostProcessPodman"]
