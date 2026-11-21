"""Snapshot-only tools exposed by the agent runtime."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any, Protocol

from pydantic import JsonValue

from speccircuit_core.graph import GraphStore, normalize_source_path, parse_unified_diff
from speccircuit_core.models import ToolDefinition

from .repository_search import MAX_SEARCH_RESULTS, RepositorySearch

_GRAPH_READ_TOOLS = {"get_node", "get_neighbors", "search_symbol", "get_file", "grep_repo"}
_MAX_LIBRARY_LISTING = 2_000
# A read stays in the conversation and is re-sent on every later turn, so one large
# file costs far more than its own size; past this, the agent pages by line range.
DEFAULT_MAX_READ_CHARS = 24_000
_READ_HINT = (
    " A long file returns only its first part, with truncated, total_lines, and "
    "next_start_line; read further with start_line and end_line."
)


class LibrarySource(Protocol):
    """Read a third-party package's published files at the version the repo locks.

    ``read`` returns ``{"package", "version", "path", "content"}`` for a file, or
    ``{"package", "version", "files"}`` when ``path`` is None. It raises ``LookupError``
    when the package, version, or file cannot be found.
    """

    def read(self, package: str, path: str | None) -> Mapping[str, JsonValue]: ...


def _json(value: JsonValue) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _error(code: str, message: str) -> str:
    return _json({"error": {"code": code, "message": message}})


def _strict_int(value: Any, field: str, *, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{field} must be an integer of at least {minimum}")
    return value


def _bounded_read(
    source: str, start: int | None, end: int | None, limit: int | None
) -> tuple[str, dict[str, JsonValue]]:
    """Slice inclusive one-based lines, then cut at a line boundary to ``limit`` chars."""

    lines = source.splitlines(keepends=True)
    first = start or 1
    selected = lines[first - 1 : end if end is not None else len(lines)]
    content = "".join(selected)
    if limit is None or len(content) <= limit:
        return content, {}
    kept: list[str] = []
    size = 0
    for line in selected:
        if size + len(line) > limit:
            break
        kept.append(line)
        size += len(line)
    if kept:
        content = "".join(kept)
        last = first + len(kept) - 1
    else:
        # A single line over the limit (minified or generated code) is cut mid-line.
        content = selected[0][:limit]
        last = first
    return content, {
        "truncated": True,
        "total_lines": len(lines),
        "returned_lines": [first, last],
        "next_start_line": last + 1,
    }


def _node_data(node: Any) -> dict[str, JsonValue]:
    return node.model_dump(mode="json")


class RuntimeTools:
    """Query one persisted graph/source snapshot and one stored unified diff."""

    def __init__(
        self,
        run_id: str,
        graph_store: GraphStore,
        diff: str = "",
        *,
        fetch_file: Callable[[str], str | None] | None = None,
        max_fetched_files: int = 0,
        library_source: LibrarySource | None = None,
        max_read_chars: int | None = DEFAULT_MAX_READ_CHARS,
        repository_search: RepositorySearch | None = None,
    ) -> None:
        """``fetch_file`` reads a head-revision path the snapshot lacks (None: absent).

        At most ``max_fetched_files`` distinct paths are fetched this way, so an agent
        cannot turn the review into a crawl of the repository. File and library reads
        return at most ``max_read_chars`` characters each (None: unbounded).
        ``repository_search`` adds ``grep_repo``, a bounded text search over the whole
        head revision, and lets ``get_file`` read any file it holds without spending
        the fetch limit.
        """

        if not run_id:
            raise ValueError("run_id must not be empty")
        if max_fetched_files < 0:
            raise ValueError("max_fetched_files must be non-negative")
        if max_read_chars is not None and max_read_chars < 1:
            raise ValueError("max_read_chars must be positive")
        self.run_id = run_id
        self.graph_store = graph_store
        self._diff = diff
        self._fetch_file = fetch_file
        self._max_fetched_files = max_fetched_files
        self._fetched: dict[str, str | None] = {}
        self._library_source = library_source
        self._max_read_chars = max_read_chars
        self._repository_search = repository_search
        self._delivered: dict[str, list[tuple[int, int]]] = {}
        # Reads that came back short of what was asked; each is a gap in the review.
        self.truncated_searches = 0
        self.refused_fetches = 0

    @property
    def delivered(self) -> dict[str, tuple[tuple[int, int], ...]]:
        """Head-revision line ranges each repository path's text was returned for.

        Product code checks citations against it: a quote the reviewer never received
        was written from recall, however well it matches the file.
        """

        return {path: tuple(ranges) for path, ranges in self._delivered.items()}

    def record_delivered(self, path: str, first: int, last: int) -> None:
        """Note lines the reviewer was shown some other way, such as quoted in a prompt."""

        self._deliver(path, first, last)

    def _deliver(self, path: str, first: int, last: int) -> None:
        if last >= first >= 1:
            self._delivered.setdefault(path, []).append((first, last))

    def _deliver_read(
        self, path: str, source: str, start: int | None, end: int | None, bounds: Mapping
    ) -> None:
        returned = bounds.get("returned_lines")
        if isinstance(returned, list) and len(returned) == 2:
            self._deliver(path, int(returned[0]), int(returned[1]))
            return
        total = len(source.splitlines())
        self._deliver(path, start or 1, min(end or total, total))

    @property
    def definitions(self) -> tuple[ToolDefinition, ...]:
        definitions = (
            ToolDefinition(
                name="get_node",
                description="Get one dependency graph node by stable node ID.",
                input_schema={
                    "type": "object",
                    "properties": {"node_id": {"type": "string"}},
                    "required": ["node_id"],
                    "additionalProperties": False,
                },
            ),
            ToolDefinition(
                name="get_neighbors",
                description=(
                    "Get graph neighbors up, down, or in both directions (depth at most 5). "
                    "Besides imports and calls, a node of kind value is a string literal "
                    "some code branches on (a switch case or equality check): its up "
                    "neighbors read it, its down neighbors write the same literal "
                    "elsewhere. From a changed line that writes such a literal, go up "
                    "twice to reach the code that branches on it."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "node_id": {"type": "string"},
                        "direction": {"enum": ["up", "down", "both"]},
                        "depth": {"type": "integer", "minimum": 1, "maximum": 5},
                    },
                    "required": ["node_id"],
                    "additionalProperties": False,
                },
            ),
            ToolDefinition(
                name="search_symbol",
                description=(
                    "Search persisted graph symbols by name, including value nodes for "
                    "string literals code branches on."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
            ),
            ToolDefinition(
                name="get_file",
                description=(
                    "Read a repository-relative path at the pull request's head revision. "
                    "Snapshot files are served directly; any other path in the repository "
                    "(a workspace package, a shared component, build config) is fetched on "
                    "demand within a small per-review limit."
                    if self._fetch_file is not None and self._max_fetched_files
                    else "Read a repository-relative path from the persisted source snapshot."
                )
                + (_READ_HINT if self._max_read_chars is not None else ""),
                input_schema={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "start_line": {"type": "integer", "minimum": 1},
                        "end_line": {"type": "integer", "minimum": 1},
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
            ),
            ToolDefinition(
                name="get_diff_hunk",
                description="Get one zero-based hunk from the stored unified diff.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "hunk_index": {"type": "integer", "minimum": 0},
                    },
                    "required": ["path", "hunk_index"],
                    "additionalProperties": False,
                },
            ),
            ToolDefinition(
                name="list_changed_files",
                description=(
                    "List the files this pull request actually changes, with each file's "
                    "hunk count. Every other tool reaches unchanged context files too, so "
                    "call this first to learn which paths are the change itself."
                ),
                input_schema={
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
            ),
        )
        if self._repository_search is not None:
            definitions = (
                *definitions,
                ToolDefinition(
                    name="grep_repo",
                    description=(
                        "Search every text file at the head revision, changed or not, and "
                        "return matching lines as path, line, and text. Use it to find code "
                        "that reads a value this change produces or renames when no import "
                        "or call links them: a string a script writes into other files, a "
                        "name a switch or lookup table keys on, a translation key, a route, "
                        "an event name. pattern is literal unless regex is true; path_glob "
                        "(for example 'components/**' or '*.tsx') narrows the files. "
                        f"Returns at most {MAX_SEARCH_RESULTS} lines."
                    ),
                    input_schema={
                        "type": "object",
                        "properties": {
                            "pattern": {"type": "string"},
                            "regex": {"type": "boolean"},
                            "path_glob": {"type": "string"},
                            "limit": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": MAX_SEARCH_RESULTS,
                            },
                        },
                        "required": ["pattern"],
                        "additionalProperties": False,
                    },
                ),
            )
        if self._library_source is None:
            return definitions
        return (
            *definitions,
            ToolDefinition(
                name="get_library_file",
                description=(
                    "Read a third-party npm package's published file at the exact version "
                    "the repository lockfile pins (for example react-aria internals or "
                    "ag-grid behavior). Omit path to list the package's files."
                )
                + (_READ_HINT if self._max_read_chars is not None else ""),
                input_schema={
                    "type": "object",
                    "properties": {
                        "package": {"type": "string"},
                        "path": {"type": "string"},
                        "start_line": {"type": "integer", "minimum": 1},
                        "end_line": {"type": "integer", "minimum": 1},
                    },
                    "required": ["package"],
                    "additionalProperties": False,
                },
            ),
        )

    def is_graph_read(self, name: str) -> bool:
        return name in _GRAPH_READ_TOOLS

    def execute(self, name: str, arguments: dict[str, JsonValue]) -> str:
        if not isinstance(arguments, dict):
            return _error("invalid_input", "tool input must be an object")
        handlers = {
            "get_node": self._get_node,
            "get_neighbors": self._get_neighbors,
            "search_symbol": self._search_symbol,
            "get_file": self._get_file,
            "get_diff_hunk": self._get_diff_hunk,
            "list_changed_files": self._list_changed_files,
        }
        if self._library_source is not None:
            handlers["get_library_file"] = self._get_library_file
        if self._repository_search is not None:
            handlers["grep_repo"] = self._grep_repo
        handler = handlers.get(name)
        if handler is None:
            return _error("unknown_tool", f"unknown tool: {name}")
        try:
            return handler(arguments)
        except ValueError as exc:
            return _error("invalid_input", str(exc))
        except Exception:
            return _error("tool_failed", "tool execution failed")

    call = execute

    @staticmethod
    def _check_keys(arguments: dict[str, JsonValue], allowed: set[str]) -> None:
        extra = sorted(set(arguments) - allowed)
        if extra:
            raise ValueError(f"unexpected input fields: {', '.join(extra)}")

    def _get_node(self, arguments: dict[str, JsonValue]) -> str:
        self._check_keys(arguments, {"node_id"})
        node_id = arguments.get("node_id")
        if not isinstance(node_id, str) or not node_id:
            raise ValueError("node_id must be a non-empty string")
        node = self.graph_store.get_node(self.run_id, node_id)
        if node is None:
            return _error("not_found", "node not found")
        return _json({"node": _node_data(node)})

    def _get_neighbors(self, arguments: dict[str, JsonValue]) -> str:
        self._check_keys(arguments, {"node_id", "direction", "depth"})
        node_id = arguments.get("node_id")
        direction = arguments.get("direction", "down")
        if not isinstance(node_id, str) or not node_id:
            raise ValueError("node_id must be a non-empty string")
        if direction not in {"up", "down", "both"}:
            raise ValueError("direction must be up, down, or both")
        depth = min(_strict_int(arguments.get("depth", 1), "depth"), 5)
        nodes = self.graph_store.get_neighbors(self.run_id, node_id, direction, depth)
        return _json({"nodes": [_node_data(node) for node in nodes]})

    def _search_symbol(self, arguments: dict[str, JsonValue]) -> str:
        self._check_keys(arguments, {"query", "limit"})
        query = arguments.get("query")
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must be a non-empty string")
        limit = min(_strict_int(arguments.get("limit", 20), "limit"), 50)
        nodes = self.graph_store.search_symbol(self.run_id, query.strip(), limit)
        return _json({"nodes": [_node_data(node) for node in nodes]})

    def _get_file(self, arguments: dict[str, JsonValue]) -> str:
        self._check_keys(arguments, {"path", "start_line", "end_line"})
        path = arguments.get("path")
        if not isinstance(path, str) or not path:
            raise ValueError("path must be a non-empty string")
        path = normalize_source_path(path)
        start_raw = arguments.get("start_line")
        end_raw = arguments.get("end_line")
        start = None if start_raw is None else _strict_int(start_raw, "start_line")
        end = None if end_raw is None else _strict_int(end_raw, "end_line")
        if start is not None and end is not None and end < start:
            raise ValueError("end_line must not precede start_line")
        source = self.graph_store.get_file(self.run_id, path)
        if source is None and self._repository_search is not None:
            source = self._repository_search.read(path)
        if source is None:
            return self._get_fetched_file(path, start, end)
        content, bounds = _bounded_read(source, start, end, self._max_read_chars)
        self._deliver_read(path, source, start, end, bounds)
        return _json(
            {"content": content, "end_line": end, "path": path, "start_line": start, **bounds}
        )

    def _get_fetched_file(self, path: str, start: int | None, end: int | None) -> str:
        if self._fetch_file is None or not self._max_fetched_files:
            return _error("not_found", "file not found in source snapshot")
        if path not in self._fetched:
            if len(self._fetched) >= self._max_fetched_files:
                self.refused_fetches += 1
                return _error(
                    "fetch_limit",
                    f"file is not in the snapshot and the {self._max_fetched_files}-file "
                    "on-demand fetch limit is spent",
                )
            try:
                self._fetched[path] = self._fetch_file(path)
            except Exception:  # an unreadable path reads as absent, never as a crash
                self._fetched[path] = None
        source = self._fetched[path]
        if source is None:
            return _error("not_found", "file does not exist at the head revision")
        content, bounds = _bounded_read(source, start, end, self._max_read_chars)
        self._deliver_read(path, source, start, end, bounds)
        return _json(
            {
                "content": content,
                "end_line": end,
                "fetched": True,
                "path": path,
                "start_line": start,
                **bounds,
            }
        )

    def _grep_repo(self, arguments: dict[str, JsonValue]) -> str:
        self._check_keys(arguments, {"pattern", "regex", "path_glob", "limit"})
        pattern = arguments.get("pattern")
        regex = arguments.get("regex", False)
        path_glob = arguments.get("path_glob")
        if not isinstance(pattern, str) or not pattern:
            raise ValueError("pattern must be a non-empty string")
        if not isinstance(regex, bool):
            raise ValueError("regex must be a boolean")
        if path_glob is not None and (not isinstance(path_glob, str) or not path_glob):
            raise ValueError("path_glob must be a non-empty string when given")
        limit = min(_strict_int(arguments.get("limit", 50), "limit"), MAX_SEARCH_RESULTS)
        assert self._repository_search is not None
        result = self._repository_search.search(
            pattern, regex=regex, path_glob=path_glob, limit=limit
        )
        for match in result.matches:
            self._deliver(match.path, match.line, match.line)
        payload: dict[str, JsonValue] = {
            "files_with_matches": result.files_with_matches,
            "matches": [
                {"line": match.line, "path": match.path, "text": match.text}
                for match in result.matches
            ],
            "revision": self._repository_search.revision,
        }
        if result.truncated:
            self.truncated_searches += 1
            payload["truncated"] = True
        return _json(payload)

    def _get_library_file(self, arguments: dict[str, JsonValue]) -> str:
        self._check_keys(arguments, {"package", "path", "start_line", "end_line"})
        package = arguments.get("package")
        path = arguments.get("path")
        if not isinstance(package, str) or not package.strip():
            raise ValueError("package must be a non-empty string")
        if path is not None and (not isinstance(path, str) or not path.strip()):
            raise ValueError("path must be a non-empty string when given")
        start_raw = arguments.get("start_line")
        end_raw = arguments.get("end_line")
        start = None if start_raw is None else _strict_int(start_raw, "start_line")
        end = None if end_raw is None else _strict_int(end_raw, "end_line")
        if start is not None and end is not None and end < start:
            raise ValueError("end_line must not precede start_line")
        assert self._library_source is not None
        try:
            result = dict(self._library_source.read(package.strip(), path))
        except LookupError as exc:
            return _error("not_found", str(exc) or "library file not found")
        files = result.get("files")
        if isinstance(files, list):
            kept = files[:_MAX_LIBRARY_LISTING]
            if self._max_read_chars is not None:
                size = 0
                for index, name in enumerate(kept):
                    size += len(str(name)) + 3
                    if size > self._max_read_chars:
                        kept = kept[:index]
                        break
            if len(kept) < len(files):
                result["files"] = kept
                result["truncated"] = True
                result["total_files"] = len(files)
        content = result.get("content")
        if isinstance(content, str):
            sliced, bounds = _bounded_read(content, start, end, self._max_read_chars)
            if start is not None or end is not None or bounds:
                result["content"] = sliced
            result.update(bounds)
        return _json(result)

    def _get_diff_hunk(self, arguments: dict[str, JsonValue]) -> str:
        self._check_keys(arguments, {"path", "hunk_index"})
        path = arguments.get("path")
        index = arguments.get("hunk_index")
        if not isinstance(path, str) or not path:
            raise ValueError("path must be a non-empty string")
        path = normalize_source_path(path)
        index = _strict_int(index, "hunk_index", minimum=0)
        file_diff = parse_unified_diff(self._diff).get(path)
        if file_diff is None or index >= len(file_diff.hunks):
            return _error("not_found", "diff hunk not found")
        hunk = file_diff.hunks[index]
        self._deliver(hunk.path, hunk.new_start, hunk.new_start + hunk.new_count - 1)
        return _json({"hunk": hunk.text, "hunk_index": index, "path": hunk.path})

    def _list_changed_files(self, arguments: dict[str, JsonValue]) -> str:
        self._check_keys(arguments, set())
        parsed = parse_unified_diff(self._diff)
        files = [
            {"hunk_count": len(file_diff.hunks), "path": path}
            for path, file_diff in sorted(parsed.items())
        ]
        return _json({"changed_file_count": len(files), "files": files})
