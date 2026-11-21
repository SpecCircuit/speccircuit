"""JSON-friendly dependency graph models."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

# A "value" node is a string literal some code branches on (a switch case, an equality
# check); "usage" edges run reader -> value -> producer, so a changed producer's
# dependents include every reader of the literal it writes.
NodeKind = Literal["file", "class", "function", "symbol", "value"]
EdgeKind = Literal["contains", "import", "call", "inheritance", "usage"]


def stable_node_id(kind: NodeKind, path: str, qualified_name: str) -> str:
    """Return a deterministic ID derived only from stable symbol attributes."""
    identity = "\0".join((kind, path, qualified_name)).encode()
    return f"{kind}:{hashlib.sha256(identity).hexdigest()[:20]}"


class Node(BaseModel):
    """A source or external symbol in a dependency graph."""

    id: str = ""
    kind: NodeKind
    path: str
    name: str
    qualified_name: str
    start_line: int = 1
    end_line: int = 1
    language: str
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def set_stable_identity(self) -> Node:
        if self.start_line < 1 or self.end_line < self.start_line:
            raise ValueError("node lines must be positive and ordered")
        self.id = stable_node_id(self.kind, self.path, self.qualified_name)
        return self


class Edge(BaseModel):
    """A directed relationship between two graph nodes."""

    source: str
    target: str
    kind: EdgeKind


class GraphError(BaseModel):
    """A non-fatal indexing error associated with one source path."""

    path: str
    message: str


class DependencyGraph(BaseModel):
    """Mutable dependency graph with deterministic JSON serialization."""

    nodes: dict[str, Node] = Field(default_factory=dict)
    edges: list[Edge] = Field(default_factory=list)
    errors: list[GraphError] = Field(default_factory=list)

    def add(self, item: Node | Edge) -> Node | Edge:
        """Add a node or edge through one convenient entry point."""
        if isinstance(item, Node):
            return self.add_node(item)
        return self.add_edge(item)

    def add_node(self, node: Node) -> Node:
        existing = self.nodes.get(node.id)
        if existing is not None and existing != node:
            raise ValueError(f"node ID collision: {node.id}")
        self.nodes[node.id] = node
        return node

    def add_edge(self, edge: Edge) -> Edge:
        if edge.source not in self.nodes or edge.target not in self.nodes:
            raise ValueError("both edge endpoints must be added before the edge")
        key = (edge.source, edge.target, edge.kind)
        if all((item.source, item.target, item.kind) != key for item in self.edges):
            self.edges.append(edge)
        return edge

    def get_node(self, node_id: str) -> Node | None:
        return self.nodes.get(node_id)

    def query(
        self,
        *,
        path: str | None = None,
        kind: NodeKind | None = None,
        name: str | None = None,
    ) -> list[Node]:
        return self.query_nodes(path=path, kind=kind, name=name)

    def query_nodes(
        self,
        *,
        path: str | None = None,
        kind: NodeKind | None = None,
        name: str | None = None,
    ) -> list[Node]:
        result = self.nodes.values()
        if path is not None:
            result = (node for node in result if node.path == path)
        if kind is not None:
            result = (node for node in result if node.kind == kind)
        if name is not None:
            result = (node for node in result if node.name == name)
        return sorted(result, key=lambda node: (node.path, node.start_line, node.kind, node.id))

    def iter_edges(
        self,
        node_id: str | None = None,
        *,
        direction: Literal["outgoing", "incoming", "both"] = "both",
        kinds: Iterable[EdgeKind] | None = None,
    ) -> list[Edge]:
        allowed = set(kinds) if kinds is not None else None
        result: list[Edge] = []
        for edge in self.edges:
            if allowed is not None and edge.kind not in allowed:
                continue
            matches_node = (
                node_id is None
                or (direction == "outgoing" and edge.source == node_id)
                or (direction == "incoming" and edge.target == node_id)
                or (direction == "both" and node_id in (edge.source, edge.target))
            )
            if matches_node:
                result.append(edge)
        return sorted(result, key=lambda edge: (edge.source, edge.target, edge.kind))

    def neighbors(
        self,
        node_id: str,
        direction: Literal["outgoing", "incoming", "both"] = "outgoing",
    ) -> list[Node]:
        ids: set[str] = set()
        for edge in self.iter_edges(node_id, direction=direction):
            if direction == "outgoing":
                ids.add(edge.target)
            elif direction == "incoming":
                ids.add(edge.source)
            else:
                ids.add(edge.target if edge.source == node_id else edge.source)
        return sorted((self.nodes[item] for item in ids), key=lambda node: (node.path, node.id))

    def to_dict(self) -> dict[str, Any]:
        return {
            "nodes": [
                self.nodes[node_id].model_dump(mode="json") for node_id in sorted(self.nodes)
            ],
            "edges": [edge.model_dump(mode="json") for edge in self.iter_edges()],
            "errors": [
                error.model_dump(mode="json")
                for error in sorted(self.errors, key=lambda item: (item.path, item.message))
            ],
        }

    def serialize(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))

    to_json = serialize

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> DependencyGraph:
        graph = cls()
        for raw_node in value.get("nodes", []):
            graph.add_node(Node.model_validate(raw_node))
        for raw_edge in value.get("edges", []):
            graph.add_edge(Edge.model_validate(raw_edge))
        graph.errors = [GraphError.model_validate(item) for item in value.get("errors", [])]
        return graph

    @classmethod
    def deserialize(cls, value: str) -> DependencyGraph:
        return cls.from_dict(json.loads(value))

    from_json = deserialize
