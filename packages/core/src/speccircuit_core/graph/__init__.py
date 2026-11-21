"""Standalone source dependency and blast-radius graph."""

from .blast_radius import (
    BlastRadius,
    BlastRadiusNode,
    LineRange,
    compute_blast_radius,
    map_changed_ranges,
)
from .diff import DiffHunk, FileDiff, extract_changed_ranges, extract_diff_hunks, parse_unified_diff
from .graph_store import GraphStore
from .indexer import GraphIndexer, Indexer, index_sources
from .models import DependencyGraph, Edge, GraphError, Node, stable_node_id
from .paths import normalize_source_path
from .workspace import WorkspaceResolver, split_package_specifier, strip_json_comments

__all__ = [
    "BlastRadius",
    "BlastRadiusNode",
    "DependencyGraph",
    "DiffHunk",
    "Edge",
    "FileDiff",
    "GraphError",
    "GraphIndexer",
    "GraphStore",
    "Indexer",
    "LineRange",
    "Node",
    "WorkspaceResolver",
    "compute_blast_radius",
    "extract_changed_ranges",
    "extract_diff_hunks",
    "index_sources",
    "map_changed_ranges",
    "normalize_source_path",
    "parse_unified_diff",
    "split_package_specifier",
    "stable_node_id",
    "strip_json_comments",
]
