"""Store factories the program test suites run against.

Every program service and store-contract test is parametrized over these, so the
in-memory fake and the production SQLite store are held to identical semantics.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from speccircuit_adapters.program import SQLiteProgramStore
from support.db import migrated_path
from support.program_fakes import InMemoryProgramStore


def _memory(_tmp_path: Path) -> InMemoryProgramStore:
    return InMemoryProgramStore()


def _sqlite(tmp_path: Path) -> SQLiteProgramStore:
    tmp_path.mkdir(parents=True, exist_ok=True)
    return SQLiteProgramStore(migrated_path(tmp_path / "program.sqlite"))


STORE_FACTORIES: dict[str, Callable[[Path], object]] = {"memory": _memory, "sqlite": _sqlite}
