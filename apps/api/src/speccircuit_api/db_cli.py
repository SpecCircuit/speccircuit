"""``speccircuit-db``: operator database maintenance (status, upgrade, verify, backup, restore).

Output is one JSON object with fixed, non-sensitive fields: revisions, fingerprints,
digests, row counts, and verifier names. It never prints row content, and it prints a
backup path only because the operator chose that directory. Exit codes: 0 success,
1 verification or integrity failure, 2 refused (unknown, ahead, partial, or locked
schema), 3 invalid arguments or configuration.

The service must be stopped while ``upgrade`` or ``restore`` runs. See
``docs/migration-runbook.md``.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Sequence
from pathlib import Path

from speccircuit_adapters.migrations import (
    BackupRecord,
    BackupVerificationError,
    DigestCheckResult,
    MigrationError,
    MigrationIntegrityError,
    backup,
    inspect,
    restore,
    upgrade,
    verify,
)
from speccircuit_core.sqlite import sqlite_path

from .about import add_version_argument
from .config import Settings

_INTEGRITY_ERRORS = (BackupVerificationError, MigrationIntegrityError)


def _backup_json(record: BackupRecord | None) -> dict[str, object] | None:
    if record is None:
        return None
    return {
        "path": str(record.path),
        "sha256": record.sha256,
        "fingerprint": record.fingerprint,
        "revision": record.revision,
        "row_counts": record.row_counts,
    }


def _checks_json(checks: Sequence[DigestCheckResult]) -> list[dict[str, object]]:
    return [
        {
            "name": check.name,
            "rows_checked": check.rows_checked,
            "failures": check.failures,
        }
        for check in checks
    ]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="speccircuit-db",
        description="Inspect, back up, upgrade, verify, and restore the SpecCircuit database.",
    )
    add_version_argument(parser)
    parser.add_argument(
        "--database",
        help="SQLite file to operate on (default: the file in SPECCIRCUIT_DATABASE_URL)",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="Report the schema revision and fingerprint")
    up = commands.add_parser("upgrade", help="Back up, then migrate to head")
    up.add_argument("--backup-dir", required=True, help="Directory for the verified backup")
    up.add_argument(
        "--adopt-partial-baseline",
        action="store_true",
        help="Create missing tables when every existing one matches exactly",
    )
    commands.add_parser("verify", help="Verify schema, integrity, and stored digests")
    take = commands.add_parser("backup", help="Take a verified online backup")
    take.add_argument("--backup-dir", required=True)
    back = commands.add_parser("restore", help="Replace the database with a verified backup")
    back.add_argument("backup", help="Backup file written by speccircuit-db backup/upgrade")
    back.add_argument(
        "--pre-restore-backup-dir",
        help="Back up the current database here before replacing it",
    )
    return parser


def _run(args: argparse.Namespace, database: Path) -> tuple[int, dict[str, object]]:
    if args.command == "status":
        return 0, {"status": "ok", "schema": inspect(database).as_json()}
    if args.command == "upgrade":
        report = upgrade(
            database,
            backup_dir=args.backup_dir,
            adopt_partial_baseline=args.adopt_partial_baseline,
        )
        return 0, {
            "status": report.status,
            "from_status": report.from_status,
            "from_revision": report.from_revision,
            "to_revision": report.to_revision,
            "applied": list(report.applied),
            "stamped": report.stamped,
            "adopted_objects": list(report.adopted_objects),
            "fingerprint": report.fingerprint,
            "row_counts": report.row_counts,
            "digest_checks": _checks_json(report.digest_checks),
            "backup": _backup_json(report.backup),
        }
    if args.command == "verify":
        result = verify(database)
        return (0 if result.ok else 1), {
            "status": "verified" if result.ok else "failed",
            "schema": result.inspection.as_json(),
            "integrity_ok": result.integrity_ok,
            "foreign_keys_ok": result.foreign_keys_ok,
            "row_counts": result.row_counts,
            "digest_checks": _checks_json(result.digest_checks),
        }
    if args.command == "backup":
        return 0, {"status": "backed_up", "backup": _backup_json(backup(database, args.backup_dir))}
    if args.command == "restore":
        report = restore(
            args.backup,
            database,
            pre_restore_backup_dir=args.pre_restore_backup_dir,
        )
        return 0, {
            "status": "restored",
            "revision": report.revision,
            "fingerprint": report.fingerprint,
            "row_counts": report.row_counts,
            "backup": _backup_json(report.backup),
            "pre_restore_backup": _backup_json(report.pre_restore_backup),
        }
    raise ValueError(f"unknown command {args.command}")


def main(
    argv: Sequence[str] | None = None,
    *,
    settings_factory: Callable[[], Settings] = Settings,
) -> int:
    args = _parser().parse_args(argv)
    try:
        database = Path(args.database or sqlite_path(settings_factory().database_url))
        code, body = _run(args, database)
    except _INTEGRITY_ERRORS as error:
        code, body = 1, {"status": "failed", "category": error.code}
    except MigrationError as error:
        code, body = 2, {"status": "refused", "category": error.code, "reason": str(error)}
    except (ValueError, OSError):
        code, body = 3, {"status": "failed", "category": "invalid_request"}
    print(json.dumps(body, sort_keys=True))
    return code


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
