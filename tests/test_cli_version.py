"""Every command-line tool answers `--version` with the version and the project credit."""

from __future__ import annotations

import importlib

import pytest

from speccircuit_api import __version__
from speccircuit_api.about import CREDIT, PROJECT_URL

_CLI_MODULES = (
    "acceptance",
    "db_cli",
    "deletion",
    "eval_cli",
    "local_review_cli",
    "program_cli",
    "project_deletion",
)


@pytest.mark.parametrize("module_name", _CLI_MODULES)
def test_version_flag_prints_version_and_credit(
    module_name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    parser = importlib.import_module(f"speccircuit_api.{module_name}")._parser()

    # Required arguments and subcommands must not be demanded before --version answers.
    with pytest.raises(SystemExit) as stop:
        parser.parse_args(["--version"])

    assert stop.value.code == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.splitlines() == [f"{parser.prog} {__version__}", CREDIT, PROJECT_URL]


def test_prompts_cli_version_flag(capsys: pytest.CaptureFixture[str]) -> None:
    # This tool is run as `python -m` and builds its parser inside `main`.
    from speccircuit_api import prompts_cli

    with pytest.raises(SystemExit) as stop:
        prompts_cli.main(["--version"])

    assert stop.value.code == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].endswith(f" {__version__}")
    assert lines[1:] == [CREDIT, PROJECT_URL]
