"""Read and purge retained prompt bodies.

    uv run python -m speccircuit_api.prompts_cli list <run_id>
    uv run python -m speccircuit_api.prompts_cli show <run_id> [--hash H] [--index N]
    uv run python -m speccircuit_api.prompts_cli purge <run_id>
    uv run python -m speccircuit_api.prompts_cli purge-expired

Retention is off unless ``SPECCIRCUIT_PROMPT_RETENTION_ENABLED=true`` was set for the
run being inspected; runs recorded before that stay hash-only forever.
"""

from __future__ import annotations

import argparse
import json
import sys

from speccircuit_adapters.migrations import require_head
from speccircuit_api.about import add_version_argument
from speccircuit_api.config import Settings
from speccircuit_core.runtime import SQLitePromptStore
from speccircuit_core.sqlite import sqlite_path


def _store() -> SQLitePromptStore:
    settings = Settings()
    path = sqlite_path(settings.database_url)
    require_head(path)
    return SQLitePromptStore(
        path,
        ttl_seconds=settings.prompt_retention_ttl_seconds,
    )


def _render(body: str) -> str:
    """Print a stored wire payload as readable prompt text, not raw JSON."""

    try:
        request = json.loads(body)
    except json.JSONDecodeError:
        return body
    lines = [
        f"model: {request.get('model')}",
        "",
        "=== SYSTEM ===",
        str(request.get("system", "")),
    ]
    for index, message in enumerate(request.get("messages", []), start=1):
        lines.extend(["", f"=== MESSAGE {index} ({message.get('role')}) ==="])
        for block in message.get("content", []):
            kind = block.get("type")
            if kind == "text":
                lines.append(str(block.get("text", "")))
            elif kind == "tool_use":
                lines.append(
                    f"[tool_use {block.get('name')} {json.dumps(block.get('input'))}]"
                )
            elif kind == "tool_result":
                lines.append(f"[tool_result] {block.get('content', '')}")
            else:
                lines.append(f"[{kind}]")
    if tools := request.get("tools"):
        lines.extend(["", f"=== TOOLS === {', '.join(tool['name'] for tool in tools)}"])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    add_version_argument(parser)
    sub = parser.add_subparsers(dest="command", required=True)

    for name in ("list", "show", "purge"):
        command = sub.add_parser(name)
        command.add_argument("run_id")
        if name == "show":
            command.add_argument("--hash", dest="content_hash")
            command.add_argument("--index", type=int, default=1, help="1-based turn number")
            command.add_argument("--raw", action="store_true", help="print the wire JSON")
    sub.add_parser("purge-expired")

    args = parser.parse_args(argv)
    with _store() as store:
        if args.command == "purge-expired":
            print(f"purged {store.purge_expired()} expired prompt(s)")
            return 0
        if args.command == "purge":
            print(f"purged {store.purge_run(args.run_id)} prompt(s) for {args.run_id}")
            return 0

        rows = store.list_for_run(args.run_id)
        if not rows:
            print(
                f"No retained prompts for {args.run_id}. "
                "Retention is opt-in (SPECCIRCUIT_PROMPT_RETENTION_ENABLED=true) and TTL'd.",
                file=sys.stderr,
            )
            return 1

        if args.command == "list":
            for index, row in enumerate(rows, start=1):
                print(f"{index:>3}  {row['content_hash']}  {len(str(row['body'])):>7} bytes")
            return 0

        if args.content_hash:
            match = next(
                (row for row in rows if str(row["content_hash"]).startswith(args.content_hash)),
                None,
            )
            if match is None:
                print(f"No prompt matching {args.content_hash}", file=sys.stderr)
                return 1
        elif 1 <= args.index <= len(rows):
            match = rows[args.index - 1]
        else:
            print(f"--index must be between 1 and {len(rows)}", file=sys.stderr)
            return 1

        body = str(match["body"])
        print(body if args.raw else _render(body))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
