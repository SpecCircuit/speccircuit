"""Migration-built SQLite databases for tests.

Stores no longer create tables, so every test database is produced by the real
``speccircuit_adapters.migrations.upgrade``. The suite migrates one template per session and
copies it, which keeps each store-level test fast while still exercising the exact schema
that ``speccircuit-db upgrade`` creates.
"""

from __future__ import annotations

import atexit
import itertools
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from speccircuit_adapters.migrations import upgrade

_TEMPLATE: Path | None = None
_SCRATCH_DIRECTORY: Path | None = None
_SCRATCH_COUNTER = itertools.count(1)


def session_directory(prefix: str) -> Path:
    """A temporary directory deleted when the test process exits, pass or fail.

    These directories outlive any one test, so pytest's ``tmp_path`` cleanup never sees
    them; without this every run left its databases behind in the system temp folder.
    """

    directory = Path(tempfile.mkdtemp(prefix=prefix))
    atexit.register(shutil.rmtree, directory, ignore_errors=True)
    return directory


def _template() -> Path:
    global _TEMPLATE
    if _TEMPLATE is None:
        directory = session_directory("speccircuit-test-schema-")
        path = directory / "template.sqlite"
        upgrade(path, backup_dir=directory / "backups")
        with closing(sqlite3.connect(path)) as connection:
            # Fold the WAL into one file so a byte copy is a complete database.
            connection.execute("PRAGMA journal_mode = DELETE")
        _TEMPLATE = path
    return _TEMPLATE


def migrated_path(path: str | Path) -> Path:
    """Create a head-schema database at ``path`` unless one already exists there."""

    target = Path(path)
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(_template(), target)
    return target


def migrated_url(path: str | Path) -> str:
    """``sqlite:///`` URL of a head-schema database at ``path``."""

    return f"sqlite:///{migrated_path(path)}"


def scratch_database() -> Path:
    """A fresh, uniquely named head-schema database file (replaces ``:memory:``)."""

    global _SCRATCH_DIRECTORY
    if _SCRATCH_DIRECTORY is None:
        _SCRATCH_DIRECTORY = session_directory("speccircuit-test-scratch-")
    return migrated_path(_SCRATCH_DIRECTORY / f"scratch-{next(_SCRATCH_COUNTER)}.sqlite")


def scratch_url() -> str:
    return f"sqlite:///{scratch_database()}"


def migrated_connection() -> sqlite3.Connection:
    """A private in-memory database holding the head schema."""

    connection = sqlite3.connect(":memory:")
    connection.deserialize(_template().read_bytes())
    return connection


__all__ = [
    "migrated_connection",
    "migrated_path",
    "migrated_url",
    "scratch_database",
    "scratch_url",
    "session_directory",
]
