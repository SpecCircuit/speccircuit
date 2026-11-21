"""Changed-symbol mapping and directional blast-radius traversal."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping

from pydantic import BaseModel, Field, model_validator

from .models import DependencyGraph
from .paths import normalize_source_path


class LineRange(BaseModel):
    """Inclusive one-based line range."""

    start_line: int
    end_line: int

    @model_validator(mode="after")
    def validate_lines(self) -> LineRange:
        if self.start_line < 1 or self.end_line < self.start_line:
            raise ValueError("line ranges must be positive and ordered")
        return self


class BlastRadiusNode(BaseModel):
    """Directional distances and degree information for one reached node."""

    node_id: str
    up_distance: int | None = None
    down_distance: int | None = None
    in_degree: int
    out_degree: int
    degree: int
    high_fan_out: bool = False


class BlastRadius(BaseModel):
    """A deterministic, deduplicated directional traversal result."""

    seeds: list[str] = Field(default_factory=list)
    nodes: list[BlastRadiusNode] = Field(default_factory=list)
    max_depth: int = 5

    def get(self, node_id: str) -> BlastRadiusNode | None:
        return next((item for item in self.nodes if item.node_id == node_id), None)

    @property
    def node_ids(self) -> list[str]:
        return [item.node_id for item in self.nodes]


def _coerce_range(value: LineRange | tuple[int, int] | list[int]) -> LineRange:
    if isinstance(value, LineRange):
        return value
    return LineRange(start_line=value[0], end_line=value[1])


# Navigation aids for the reviewer, not code dependencies: never seeds, never traversed,
# so they do not change the blast-radius size the attention threshold is set against.
NAVIGATION_KINDS = frozenset({"value"})


def map_changed_ranges(
    graph: DependencyGraph,
    changed_ranges: Mapping[str, Iterable[LineRange | tuple[int, int] | list[int]]],
) -> list[str]:
    """Map changed lines to overlapping symbols, using the file only as fallback."""
    selected: set[str] = set()
    for raw_path, raw_ranges in changed_ranges.items():
        path = normalize_source_path(raw_path)
        ranges = [_coerce_range(item) for item in raw_ranges]
        file_nodes = graph.query_nodes(path=path, kind="file")
        symbols = [
            node
            for node in graph.query_nodes(path=path)
            if node.kind not in {"file", *NAVIGATION_KINDS}
        ]
        overlapping = {
            node.id
            for node in symbols
            if any(
                node.start_line <= changed.end_line and changed.start_line <= node.end_line
                for changed in ranges
            )
        }
        if overlapping:
            selected.update(overlapping)
        elif file_nodes:
            selected.add(file_nodes[0].id)
    return sorted(selected)


def _bfs(graph: DependencyGraph, seeds: set[str], *, incoming: bool, depth: int) -> dict[str, int]:
    distances = {node_id: 0 for node_id in seeds}
    queue = deque(sorted(seeds))
    direction = "incoming" if incoming else "outgoing"
    while queue:
        current = queue.popleft()
        current_depth = distances[current]
        if current_depth >= depth:
            continue
        for neighbor in graph.neighbors(current, direction=direction):
            if neighbor.kind in NAVIGATION_KINDS:
                continue
            candidate = current_depth + 1
            if candidate < distances.get(neighbor.id, candidate + 1):
                distances[neighbor.id] = candidate
                queue.append(neighbor.id)
    return distances


def compute_blast_radius(
    graph: DependencyGraph,
    seeds: Iterable[str],
    *,
    max_depth: int = 5,
    up_depth: int | None = None,
    down_depth: int | None = None,
    high_fan_out_threshold: int = 10,
) -> BlastRadius:
    """Traverse dependencies down and dependents up with independent shortest paths."""
    if max_depth < 0:
        raise ValueError("max_depth cannot be negative")
    up_limit = max_depth if up_depth is None else up_depth
    down_limit = max_depth if down_depth is None else down_depth
    if up_limit < 0 or down_limit < 0:
        raise ValueError("directional depths cannot be negative")
    seed_ids = set(seeds)
    missing = seed_ids.difference(graph.nodes)
    if missing:
        raise KeyError(f"unknown seed nodes: {sorted(missing)}")

    up = _bfs(graph, seed_ids, incoming=True, depth=up_limit)
    down = _bfs(graph, seed_ids, incoming=False, depth=down_limit)
    entries: list[BlastRadiusNode] = []
    for node_id in sorted(set(up) | set(down)):
        incoming = graph.neighbors(node_id, direction="incoming")
        outgoing = graph.neighbors(node_id, direction="outgoing")
        adjacent = {node.id for node in incoming + outgoing}
        entries.append(
            BlastRadiusNode(
                node_id=node_id,
                up_distance=up.get(node_id),
                down_distance=down.get(node_id),
                in_degree=len(incoming),
                out_degree=len(outgoing),
                degree=len(adjacent),
                high_fan_out=len(outgoing) >= high_fan_out_threshold,
            )
        )
    entries.sort(
        key=lambda item: (
            min(
                value
                for value in (item.up_distance, item.down_distance)
                if value is not None
            ),
            item.node_id,
        )
    )
    return BlastRadius(seeds=sorted(seed_ids), nodes=entries, max_depth=max_depth)
