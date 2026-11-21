"""The TS/TSX symbol index covers the definitions React code is actually written with."""

from __future__ import annotations

from speccircuit_core.graph import (
    GraphIndexer,
    extract_changed_ranges,
    map_changed_ranges,
    parse_unified_diff,
)

_COMPONENT = """import {useCallback, useMemo, useState, forwardRef, memo} from 'react';

export interface FilterProps { id: string }
export type FilterValue = string | undefined;
export enum Mode { Single, Multi }
export const DEFAULT_LIMIT = 20;

export function Filter(props: FilterProps) {
  const [value, setValue] = useState<FilterValue>();
  const load = useCallback(async () => { await fetch(props.id); }, [props.id]);
  const datasource = useMemo(() => ({
    getRows: (params: unknown) => load(),
  }), [load]);
  const total = items.map(item => item.size);
  return null;
}

export const Pill = memo(forwardRef(function Pill(props, ref) { return null; }));
"""

_DUPLICATES = """export const columns = [
  {field: 'a', valueFormatter: (p) => p.value},
  {field: 'b', valueFormatter: (p) => p.value},
];
"""


def _names(graph, path: str) -> dict[str, str]:
    return {
        node.qualified_name: node.kind
        for node in graph.nodes.values()
        if node.path == path and node.kind != "file"
    }


def test_react_definitions_are_indexed_by_name() -> None:
    graph = GraphIndexer().index({"Filter.tsx": _COMPONENT})
    names = _names(graph, "Filter.tsx")

    assert not graph.errors
    assert names["Filter"] == "function"
    assert names["Filter.load"] == "function"
    assert names["Filter.datasource"] == "function"
    assert names["Filter.datasource.getRows"] == "function"
    assert names["Pill"] == "function"
    assert names["DEFAULT_LIMIT"] == "symbol"
    assert names["FilterProps"] == "symbol"
    assert names["FilterValue"] == "symbol"
    assert names["Mode"] == "symbol"
    # A plain local computation is not a definition worth a node.
    assert "Filter.total" not in names


def test_same_named_siblings_keep_the_file_instead_of_colliding() -> None:
    graph = GraphIndexer().index({"columns.tsx": _DUPLICATES})
    names = _names(graph, "columns.tsx")

    assert not graph.errors
    assert names["columns"] == "symbol"
    assert names["columns.valueFormatter"] == "function"
    assert names["columns.valueFormatter@3"] == "function"


def test_jsx_in_a_js_file_parses() -> None:
    graph = GraphIndexer().index(
        {"Checkbox.js": "export default function Checkbox() {\n  return <input />;\n}\n"}
    )

    assert not graph.errors
    assert _names(graph, "Checkbox.js") == {"Checkbox": "function"}


def test_bitbucket_diff_prefixes_map_changes_onto_symbols() -> None:
    diff = (
        "diff --git src://web/Filter.tsx dst://web/Filter.tsx\n"
        "--- src://web/Filter.tsx\n"
        "+++ dst://web/Filter.tsx\n"
        "@@ -10,1 +10,1 @@\n"
        "-  const load = useCallback(async () => {}, []);\n"
        "+  const load = useCallback(async () => { await fetch(props.id); }, [props.id]);\n"
    )
    graph = GraphIndexer().index({"web/Filter.tsx": _COMPONENT})

    assert list(parse_unified_diff(diff)) == ["web/Filter.tsx"]
    seeds = map_changed_ranges(graph, extract_changed_ranges(diff))
    seeded = {graph.nodes[seed].qualified_name for seed in seeds}
    assert "Filter.load" in seeded
