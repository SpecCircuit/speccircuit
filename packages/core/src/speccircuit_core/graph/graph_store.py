"""SQLite persistence and snapshot-only graph/file query tools."""

from __future__ import annotations

import sqlite3
from collections import deque
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from speccircuit_core.sqlite import connect_sqlite, require_schema

from .models import DependencyGraph, Node
from .paths import normalize_source_path

Direction = Literal["outgoing", "incoming", "both", "down", "up"]
GRAPH_TABLES: tuple[str, ...] = ("graph_snapshots", "source_snapshots")


class GraphStore:
    """Persist graph JSON and source snapshots without reading repository files."""

    def __init__(self, database: str | Path | sqlite3.Connection) -> None:
        self._owns_connection = not isinstance(database, sqlite3.Connection)
        self._connection = (
            database
            if isinstance(database, sqlite3.Connection)
            else connect_sqlite(database)
        )
        self._connection.execute("PRAGMA foreign_keys = ON")
        try:
            require_schema(self._connection, GRAPH_TABLES, store="graph store")
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        if self._owns_connection:
            self._connection.close()

    def __enter__(self) -> GraphStore:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def save(
        self,
        run_id: str,
        graph: DependencyGraph,
        sources: Mapping[str, str],
    ) -> None:
        if not run_id:
            raise ValueError("run_id must not be empty")
        normalized: dict[str, str] = {}
        for raw_path, source in sources.items():
            path = normalize_source_path(raw_path)
            if path in normalized:
                raise ValueError(f"duplicate normalized source path: {path}")
            normalized[path] = source
        with self._connection:
            self._connection.execute(
                "INSERT OR REPLACE INTO graph_snapshots(run_id, graph_json) VALUES (?, ?)",
                (run_id, graph.serialize()),
            )
            self._connection.execute("DELETE FROM source_snapshots WHERE run_id = ?", (run_id,))
            self._connection.executemany(
                "INSERT INTO source_snapshots(run_id, path, source) VALUES (?, ?, ?)",
                ((run_id, path, source) for path, source in sorted(normalized.items())),
            )

    save_graph = save

    def load_graph(self, run_id: str) -> DependencyGraph | None:
        row = self._connection.execute(
            "SELECT graph_json FROM graph_snapshots WHERE run_id = ?", (run_id,)
        ).fetchone()
        return None if row is None else DependencyGraph.deserialize(row[0])

    def get_file(
        self,
        run_id: str,
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> str | None:
        """Return only persisted source, optionally sliced by inclusive one-based lines."""
        normalized = normalize_source_path(path)
        if start_line is not None and start_line < 1:
            raise ValueError("start_line must be positive")
        if end_line is not None and end_line < 1:
            raise ValueError("end_line must be positive")
        if start_line is not None and end_line is not None and end_line < start_line:
            raise ValueError("end_line must not precede start_line")
        row = self._connection.execute(
            "SELECT source FROM source_snapshots WHERE run_id = ? AND path = ?",
            (run_id, normalized),
        ).fetchone()
        if row is None:
            return None
        source: str = row[0]
        if start_line is None and end_line is None:
            return source
        lines = source.splitlines(keepends=True)
        start = (start_line or 1) - 1
        end = end_line if end_line is not None else len(lines)
        return "".join(lines[start:end])

    def get_node(self, run_id: str, node_id: str) -> Node | None:
        graph = self.load_graph(run_id)
        return None if graph is None else graph.get_node(node_id)

    def get_neighbors(
        self,
        run_id: str,
        node_id: str,
        direction: Direction = "outgoing",
        depth: int = 1,
    ) -> list[Node]:
        if depth < 0:
            raise ValueError("depth cannot be negative")
        graph = self.load_graph(run_id)
        if graph is None or node_id not in graph.nodes:
            return []
        canonical = {"down": "outgoing", "up": "incoming"}.get(direction, direction)
        seen = {node_id}
        queue = deque([(node_id, 0)])
        while queue:
            current, distance = queue.popleft()
            if distance >= depth:
                continue
            for node in graph.neighbors(current, direction=canonical):
                if node.id not in seen:
                    seen.add(node.id)
                    queue.append((node.id, distance + 1))
        seen.remove(node_id)
        return sorted((graph.nodes[item] for item in seen), key=lambda node: (node.path, node.id))

    def search_symbol(self, run_id: str, query: str, limit: int = 20) -> list[Node]:
        if limit < 1:
            return []
        graph = self.load_graph(run_id)
        if graph is None:
            return []
        needle = query.casefold()
        matches = [
            node
            for node in graph.nodes.values()
            if node.kind != "file"
            and (needle in node.name.casefold() or needle in node.qualified_name.casefold())
        ]
        matches.sort(
            key=lambda node: (
                not node.name.casefold().startswith(needle),
                node.qualified_name.casefold(),
                node.path,
            )
        )
        return matches[:limit]
