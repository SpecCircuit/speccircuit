"""Standalone blast-radius graph tests."""

from __future__ import annotations

import pytest

from speccircuit_core.graph import (
    GraphIndexer,
    GraphStore,
    compute_blast_radius,
    extract_changed_ranges,
    extract_diff_hunks,
    map_changed_ranges,
    normalize_source_path,
)
from support.db import migrated_path

SOURCES = {
    "py/models.py": (
        "class Base:\n    pass\n\nclass User(Base):\n"
        "    def label(self):\n        return \"user\"\n"
    ),
    "py/service.py": "from .models import User\n\ndef build_user():\n    return User()\n",
    "web/util.ts": (
        "export function formatName(value: string): string {\n"
        "  return value.trim();\n}\n"
    ),
    "web/view.tsx": (
        "import { formatName } from './util';\n\nexport class View {\n"
        "  render(name: string) {\n    return formatName(name);\n  }\n}\n"
    ),
    "web/helper.js": "export function normalize(value) { return value.trim(); }\n",
    "web/card.jsx": (
        "import { normalize } from './helper';\n"
        "export function Card({ value }) { return <span>{normalize(value)}</span>; }\n"
    ),
}


def _node(graph, path: str, name: str):
    return next(node for node in graph.query_nodes(path=path) if node.name == name)


def test_index_extracts_symbols_and_resolves_relationships() -> None:
    graph = GraphIndexer().index(SOURCES)

    assert {node.name for node in graph.query_nodes(kind="file")} == set(SOURCES)
    assert _node(graph, "py/models.py", "User").kind == "class"
    assert _node(graph, "py/models.py", "label").qualified_name == "User.label"
    assert _node(graph, "web/view.tsx", "render").kind == "function"
    assert _node(graph, "web/helper.js", "normalize").language == "javascript"
    assert _node(graph, "web/card.jsx", "Card").language == "jsx"

    service = _node(graph, "py/service.py", "py/service.py")
    models = _node(graph, "py/models.py", "py/models.py")
    view = _node(graph, "web/view.tsx", "web/view.tsx")
    util = _node(graph, "web/util.ts", "web/util.ts")
    edges = {(edge.source, edge.target, edge.kind) for edge in graph.edges}
    assert (service.id, models.id, "import") in edges
    assert (view.id, util.id, "import") in edges
    user = _node(graph, "py/models.py", "User")
    base = _node(graph, "py/models.py", "Base")
    build_user = _node(graph, "py/service.py", "build_user")
    render = _node(graph, "web/view.tsx", "render")
    format_name = _node(graph, "web/util.ts", "formatName")
    card = _node(graph, "web/card.jsx", "Card")
    normalize = _node(graph, "web/helper.js", "normalize")
    assert (user.id, base.id, "inheritance") in edges
    assert (build_user.id, user.id, "call") in edges
    assert (render.id, format_name.id, "call") in edges
    assert (card.id, normalize.id, "call") in edges


def test_changed_mapping_and_directional_blast_radius() -> None:
    graph = GraphIndexer().index(SOURCES)
    format_name = _node(graph, "web/util.ts", "formatName")
    render = _node(graph, "web/view.tsx", "render")

    seeds = map_changed_ranges(graph, {"web/util.ts": [(2, 2)]})
    assert seeds == [format_name.id]
    radius = compute_blast_radius(graph, seeds, max_depth=3, high_fan_out_threshold=1)
    assert radius.get(format_name.id).up_distance == 0
    assert radius.get(render.id).up_distance == 1
    assert radius.get(render.id).down_distance is None
    assert radius.get(render.id).high_fan_out

    downward = compute_blast_radius(graph, [render.id], up_depth=0, down_depth=1)
    assert downward.get(format_name.id).down_distance == 1
    assert downward.get(format_name.id).up_distance is None
    assert compute_blast_radius(graph, [render.id], max_depth=0).node_ids == [render.id]

    fallback = map_changed_ranges(graph, {"web/util.ts": [(20, 20)]})
    assert graph.get_node(fallback[0]).kind == "file"


def test_paths_reject_absolute_and_traversal() -> None:
    assert normalize_source_path("./web//view.tsx") == "web/view.tsx"
    for path in ("/etc/passwd", "../secret", "web/../../secret", r"C:\\secret"):
        with pytest.raises(ValueError):
            normalize_source_path(path)
    with pytest.raises(ValueError):
        GraphIndexer().index({"../escape.py": "pass"})


def test_store_persists_graph_and_serves_snapshots_only(tmp_path) -> None:
    graph = GraphIndexer().index(SOURCES)
    build_user = _node(graph, "py/service.py", "build_user")
    user = _node(graph, "py/models.py", "User")
    store = GraphStore(migrated_path(tmp_path / "graph.sqlite"))
    store.save("run-1", graph, SOURCES)

    assert store.load_graph("run-1").serialize() == graph.serialize()
    assert GraphIndexer().index(dict(reversed(SOURCES.items()))).serialize() == graph.serialize()
    assert store.get_file("run-1", "py/service.py", 2, 3) == "\ndef build_user():\n"
    assert store.get_node("run-1", build_user.id).name == "build_user"
    assert user.id in {node.id for node in store.get_neighbors("run-1", build_user.id, "down", 1)}
    assert store.search_symbol("run-1", "build")[0].id == build_user.id
    with pytest.raises(ValueError):
        store.get_file("run-1", "../../etc/passwd")
    store.close()


def test_parse_failure_keeps_file_node_and_records_error() -> None:
    graph = GraphIndexer().index({"broken.py": "def broken(:\n  pass\n"})
    assert [node.kind for node in graph.nodes.values()] == ["file"]
    assert graph.errors[0].path == "broken.py"


def test_unified_diff_extracts_ranges_and_hunk_text() -> None:
    diff = """diff --git a/web/util.ts b/web/util.ts
--- a/web/util.ts
+++ b/web/util.ts
@@ -1,3 +1,3 @@
 export function formatName(value: string): string {
-  return value.trim();
+  return value.trim().toLowerCase();
 }
"""
    ranges = extract_changed_ranges(diff)
    hunks = extract_diff_hunks(diff)
    assert [(item.start_line, item.end_line) for item in ranges["web/util.ts"]] == [(2, 2)]
    assert hunks["web/util.ts"][0].startswith("@@ -1,3 +1,3 @@")
    assert "+  return value.trim().toLowerCase();" in hunks["web/util.ts"][0]


_VALUE_SOURCES = {
    "lib/IconUtils.ts": (
        "export const getTitle = (name: string) => {\n"
        "  switch (name) {\n"
        "    case 'close':\n"
        "      return intl('Close');\n"
        "    default:\n"
        "      return name;\n"
        "  }\n"
        "};\n"
        "export const isText = (value: unknown) => typeof value === 'string';\n"
    ),
    "lib/map.ts": "export const overrides = {\n  close: {name: 'xmark'},\n};\n",
    "app/Modal.tsx": 'export function Modal() {\n  return <Icon name="close" />;\n}\n',
    "app/Kind.tsx": "export const kind = 'string';\n",
    "tools/kind.py": (
        "def label(kind):\n"
        "    match kind:\n"
        "        case 'close':\n"
        "            return 1\n"
        "    return 2\n"
    ),
}


def test_value_nodes_link_code_that_branches_on_a_literal_to_its_writers() -> None:
    graph = GraphIndexer().index(_VALUE_SOURCES)

    values = graph.query_nodes(kind="value")
    assert [(node.name, node.path, node.start_line) for node in values] == [
        ("close", "lib/IconUtils.ts", 3)
    ]
    value = values[0]
    readers = {node.qualified_name for node in graph.neighbors(value.id, "incoming")}
    writers = {node.qualified_name for node in graph.neighbors(value.id, "outgoing")}
    assert readers == {"getTitle", "label"}
    assert writers == {"Modal", "overrides"}
    # A typeof tag is not a domain value, so 'string' links nothing.
    assert not graph.query_nodes(kind="value", name="string")


def test_value_nodes_never_seed_or_widen_the_blast_radius() -> None:
    graph = GraphIndexer().index(_VALUE_SOURCES)
    plain = GraphIndexer().index(
        {path: source for path, source in _VALUE_SOURCES.items() if path != "tools/kind.py"}
    )

    seeds = map_changed_ranges(graph, {"lib/IconUtils.ts": [(3, 3)]})
    assert all(graph.nodes[seed].kind != "value" for seed in seeds)
    radius = compute_blast_radius(graph, map_changed_ranges(graph, {"lib/map.ts": [(2, 2)]}))
    assert {graph.nodes[item.node_id].kind for item in radius.nodes} <= {"file", "symbol"}
    assert len(radius.nodes) == len(
        compute_blast_radius(plain, map_changed_ranges(plain, {"lib/map.ts": [(2, 2)]})).nodes
    )


def test_parent_relative_imports_resolve_to_import_edges() -> None:
    graph = GraphIndexer().index(
        {
            "scripts/migrate.ts": "import {overrides} from '../lib/map';\n",
            "lib/map.ts": "export const overrides = {};\n",
            "lib/escape.ts": "import {x} from '../../outside';\n",
        }
    )

    imports = {
        (graph.nodes[edge.source].path, graph.nodes[edge.target].path)
        for edge in graph.edges
        if edge.kind == "import"
    }
    assert imports == {("scripts/migrate.ts", "lib/map.ts")}
