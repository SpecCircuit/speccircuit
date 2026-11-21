"""Project identity shown by every command-line tool: version, credit, and home page."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from typing import Any

from . import __version__

CREDIT = "SpecCircuit by Anton Nikiforov"
PROJECT_URL = "https://github.com/SpecCircuit/speccircuit"


def version_text(prog: str) -> str:
    """The `--version` output: tool and version, the project credit, and the home page."""

    return f"{prog} {__version__}\n{CREDIT}\n{PROJECT_URL}"


class _VersionAction(argparse.Action):
    """Print `version_text` verbatim; argparse's own version action re-wraps the lines."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: str | Sequence[Any] | None,
        option_string: str | None = None,
    ) -> None:
        print(version_text(parser.prog))
        parser.exit()


def add_version_argument(parser: argparse.ArgumentParser) -> None:
    """Give `parser` a `--version` flag that prints the version and the project credit."""

    parser.add_argument(
        "--version",
        action=_VersionAction,
        nargs=0,
        help="show the version and project credit, then exit",
    )
