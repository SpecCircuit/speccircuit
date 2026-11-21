"""Tree-sitter indexer for Python and TypeScript/JavaScript source mappings."""

from __future__ import annotations

import posixpath
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

import tree_sitter_python
import tree_sitter_typescript
from tree_sitter import Language, Parser

from .models import DependencyGraph, Edge, GraphError, Node
from .paths import normalize_source_path

_PY_FROM_IMPORT = re.compile(r"^from\s+([^\s]+)\s+import\s+(.+)$", re.S)
_PY_IMPORT = re.compile(r"^import\s+(.+)$", re.S)
_TS_IMPORT_SOURCE = re.compile(r"(?:from\s*)?[\"']([^\"']+)[\"']")
_TS_NAMED_IMPORT = re.compile(r"\{([^}]*)\}")
_TS_NAMESPACE_IMPORT = re.compile(r"\*\s+as\s+([A-Za-z_$][\w$]*)")
_TS_DEFAULT_IMPORT = re.compile(r"^import\s+([A-Za-z_$][\w$]*)")
_IDENTIFIER = re.compile(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*")
_FUNCTION_VALUES = {"arrow_function", "function_expression", "function"}
# Calls whose callback argument is the real definition: const load = useCallback(() => ...).
_FUNCTION_WRAPPERS = {
    "forwardRef",
    "memo",
    "observer",
    "useCallback",
    "useEffectEvent",
    "useEvent",
    "useMemo",
}
_TYPE_DECLARATIONS = {
    "enum_declaration",
    "interface_declaration",
    "type_alias_declaration",
}
_HOOK_CALL = re.compile(r"^(?:React\.)?use[A-Z]\w*$")
_EQUALITY_OPERATORS = {"===", "==", "!==", "!="}
_PY_STRING = re.compile(r"^([rRuU]?)(['\"])(.*)\2$", re.S)
# Literals worth a value node: short enough to be an identifier-like key, not prose.
_VALUE_LITERAL = re.compile(r"^[A-Za-z0-9_$@./:-]{2,100}$")
_MAX_VALUE_NODES = 2_000
_MAX_VALUE_PRODUCERS = 50


@dataclass
class _Import:
    module: str
    symbols: dict[str, str] = field(default_factory=dict)
    namespace: str | None = None


@dataclass
class _Reference:
    owner_id: str
    value: str


@dataclass
class _Literal:
    owner_id: str
    value: str
    start_byte: int
    line: int


@dataclass
class _FileInfo:
    path: str
    language: str
    source: bytes
    file_id: str
    imports: list[_Import] = field(default_factory=list)
    calls: list[_Reference] = field(default_factory=list)
    bases: list[_Reference] = field(default_factory=list)
    # String literals code branches on, and every string literal or object key.
    reads: list[_Literal] = field(default_factory=list)
    literals: list[_Literal] = field(default_factory=list)


class GraphIndexer:
    """Build a dependency graph from an in-memory repository source snapshot."""

    def __init__(self) -> None:
        self._languages: dict[str, Language] = {}

    def index(self, sources: Mapping[str, str]) -> DependencyGraph:
        normalized: dict[str, str] = {}
        for raw_path, source in sources.items():
            path = normalize_source_path(raw_path)
            if path in normalized:
                raise ValueError(f"duplicate normalized source path: {path}")
            normalized[path] = source

        graph = DependencyGraph()
        files: dict[str, _FileInfo] = {}
        for path, source in sorted(normalized.items()):
            language = self._language_name(path)
            line_count = max(1, len(source.splitlines()))
            file_node = graph.add_node(
                Node(
                    kind="file",
                    path=path,
                    name=path,
                    qualified_name=path,
                    start_line=1,
                    end_line=line_count,
                    language=language,
                    metadata={
                        "parse_status": "pending" if language != "unknown" else "unsupported"
                    },
                )
            )
            if language == "unknown":
                continue
            info = _FileInfo(
                path=path,
                language=language,
                source=source.encode(),
                file_id=file_node.id,
            )
            try:
                root = self._parse(info)
                if root.has_error:
                    raise ValueError("tree-sitter reported a syntax error")
                self._walk(graph, info, root, file_node.id, ())
                file_node.metadata["parse_status"] = "ok"
                files[path] = info
            except Exception as exc:  # grammars must never make indexing fatal
                file_node.metadata["parse_status"] = "error"
                graph.errors.append(GraphError(path=path, message=str(exc)))
                for node in list(graph.query_nodes(path=path)):
                    if node.kind != "file":
                        graph.nodes.pop(node.id, None)
                graph.edges = [
                    edge
                    for edge in graph.edges
                    if edge.source in graph.nodes and edge.target in graph.nodes
                ]

        self._resolve_relationships(graph, files, set(normalized))
        self._resolve_values(graph, files)
        return graph

    @staticmethod
    def _language_name(path: str) -> str:
        suffix = PurePosixPath(path).suffix.lower()
        return {
            ".js": "javascript",
            ".jsx": "jsx",
            ".py": "python",
            ".ts": "typescript",
            ".tsx": "tsx",
        }.get(suffix, "unknown")

    def _language(self, name: str) -> Language:
        # JSX is routine in .js files; the TSX grammar parses both JSX and plain JS.
        grammar = {
            "javascript": "tsx",
            "jsx": "tsx",
            "python": "python",
            "typescript": "typescript",
            "tsx": "tsx",
        }[name]
        if grammar not in self._languages:
            capsule = {
                "python": tree_sitter_python.language,
                "typescript": tree_sitter_typescript.language_typescript,
                "tsx": tree_sitter_typescript.language_tsx,
            }[grammar]()
            self._languages[grammar] = (
                capsule if isinstance(capsule, Language) else Language(capsule)
            )
        return self._languages[grammar]

    def _parse(self, info: _FileInfo) -> Any:
        language = self._language(info.language)
        try:
            parser = Parser(language)
        except TypeError:  # tree-sitter 0.23 and older constructor shape
            parser = Parser()
            try:
                parser.language = language
            except AttributeError:
                parser.set_language(language)
        return parser.parse(info.source).root_node

    @staticmethod
    def _text(info: _FileInfo, node: Any) -> str:
        return info.source[node.start_byte : node.end_byte].decode(errors="replace")

    @staticmethod
    def _line_bounds(node: Any) -> tuple[int, int]:
        start = node.start_point.row + 1
        end = node.end_point.row + (1 if node.end_point.column else 0)
        return start, max(start, end)

    def _walk(
        self,
        graph: DependencyGraph,
        info: _FileInfo,
        node: Any,
        owner_id: str,
        scope: tuple[str, ...],
    ) -> None:
        symbol_kind: str | None = None
        name: str | None = None
        next_scope = scope
        if node.type in {"class_definition", "class_declaration", "abstract_class_declaration"}:
            symbol_kind = "class"
            name = self._node_name(info, node)
        elif node.type in {"function_definition", "function_declaration", "method_definition"}:
            symbol_kind = "function"
            name = self._node_name(info, node)
        elif node.type == "variable_declarator":
            value = node.child_by_field_name("value")
            name_node = node.child_by_field_name("name")
            if name_node is not None and name_node.type == "identifier":
                if value is not None and (
                    value.type in _FUNCTION_VALUES or self._wrapped_function(info, value)
                ):
                    symbol_kind = "function"
                elif not scope or (
                    value is not None
                    and value.type == "call_expression"
                    and self._is_hook_call(info, value)
                ):
                    # Module constants and hook results (useMemo data, useState-backed
                    # values) are what reviewers search for by name.
                    symbol_kind = "symbol"
                if symbol_kind is not None:
                    name = self._text(info, name_node)
        elif node.type == "pair":
            value = node.child_by_field_name("value")
            key = node.child_by_field_name("key")
            if (
                value is not None
                and value.type in _FUNCTION_VALUES
                and key is not None
                and key.type in {"property_identifier", "identifier"}
            ):
                symbol_kind = "function"
                name = self._text(info, key)
        elif node.type in _TYPE_DECLARATIONS:
            symbol_kind = "symbol"
            name = self._node_name(info, node)

        child_owner = owner_id
        if symbol_kind is not None and name:
            qualified = ".".join((*scope, name)) if scope else name
            start, end = self._line_bounds(node)
            candidate = Node(
                kind=symbol_kind,
                path=info.path,
                name=name,
                qualified_name=qualified,
                start_line=start,
                end_line=end,
                language=info.language,
            )
            if candidate.id in graph.nodes and graph.nodes[candidate.id] != candidate:
                # Two same-named definitions in one scope (sibling callbacks, overloads):
                # the line keeps both instead of failing the whole file on an ID clash.
                candidate = Node(
                    **{
                        **candidate.model_dump(exclude={"id"}),
                        "qualified_name": f"{qualified}@{start}",
                    }
                )
            symbol = graph.add_node(candidate)
            graph.add_edge(Edge(source=owner_id, target=symbol.id, kind="contains"))
            child_owner = symbol.id
            next_scope = (*scope, name)
            if symbol_kind == "class":
                for base in self._base_names(info, node):
                    info.bases.append(_Reference(owner_id=symbol.id, value=base))

        if info.language == "python" and node.type in {
            "import_statement",
            "import_from_statement",
        }:
            info.imports.extend(self._python_imports(self._text(info, node)))
        elif (
            info.language in {"javascript", "jsx", "typescript", "tsx"}
            and node.type == "import_statement"
        ):
            info.imports.extend(self._typescript_imports(self._text(info, node)))
        elif node.type in {"call", "call_expression", "new_expression"}:
            function = node.child_by_field_name("function") or node.child_by_field_name(
                "constructor"
            )
            if function is not None:
                info.calls.append(
                    _Reference(owner_id=child_owner, value=self._text(info, function))
                )

        self._record_literals(info, node, child_owner)

        for child in node.named_children:
            self._walk(graph, info, child, child_owner, next_scope)

    @classmethod
    def _string_value(cls, info: _FileInfo, node: Any) -> str | None:
        """A plain string literal's value; None for templates, escapes, or f-strings."""

        if node is None or node.type != "string":
            return None
        if info.language == "python":
            match = _PY_STRING.match(cls._text(info, node))
            if match is None or "\\" in match.group(3):
                return None
            return match.group(3)
        if any(child.type != "string_fragment" for child in node.named_children):
            return None
        return "".join(cls._text(info, child) for child in node.named_children)

    def _record_read(self, info: _FileInfo, node: Any, owner_id: str) -> None:
        value = self._string_value(info, node)
        if value is not None:
            info.reads.append(
                _Literal(owner_id, value, node.start_byte, node.start_point.row + 1)
            )

    def _record_literals(self, info: _FileInfo, node: Any, owner_id: str) -> None:
        if node.type == "switch_case":
            self._record_read(info, node.child_by_field_name("value"), owner_id)
        elif node.type == "case_pattern":
            for child in node.named_children:
                self._record_read(info, child, owner_id)
        elif node.type == "binary_expression":
            operator = node.child_by_field_name("operator")
            if operator is not None and self._text(info, operator) in _EQUALITY_OPERATORS:
                left = node.child_by_field_name("left")
                right = node.child_by_field_name("right")
                # typeof x === 'string' compares a type tag, not a domain value.
                if not any(
                    side is not None and side.type == "unary_expression"
                    and self._text(info, side).startswith("typeof")
                    for side in (left, right)
                ):
                    self._record_read(info, left, owner_id)
                    self._record_read(info, right, owner_id)
        elif node.type == "comparison_operator":
            operators = {self._text(info, child) for child in node.children}
            if operators & {"==", "!="}:
                for child in node.named_children:
                    self._record_read(info, child, owner_id)
        if node.type == "string":
            value = self._string_value(info, node)
            if value is not None:
                info.literals.append(
                    _Literal(owner_id, value, node.start_byte, node.start_point.row + 1)
                )
        elif node.type == "property_identifier":
            parent = node.parent
            if parent is not None and parent.type == "pair":
                key = parent.child_by_field_name("key")
                if key is not None and key.start_byte == node.start_byte:
                    info.literals.append(
                        _Literal(
                            owner_id,
                            self._text(info, node),
                            node.start_byte,
                            node.start_point.row + 1,
                        )
                    )

    @staticmethod
    def _resolve_values(graph: DependencyGraph, files: Mapping[str, _FileInfo]) -> None:
        """Link code that branches on a string literal to code that writes the same one.

        Only literals some code reads (a switch case or an equality check) get a node,
        and only when another place in the snapshot produces them, so the node always
        connects two owners. Each value keeps at most ``_MAX_VALUE_PRODUCERS`` producers.
        """

        readers: dict[str, list[tuple[_FileInfo, _Literal]]] = {}
        read_offsets: dict[str, set[int]] = {}
        for path, info in sorted(files.items()):
            for read in info.reads:
                if _VALUE_LITERAL.match(read.value):
                    readers.setdefault(read.value, []).append((info, read))
                    read_offsets.setdefault(path, set()).add(read.start_byte)
        producers: dict[str, set[str]] = {}
        for path, info in sorted(files.items()):
            skipped = read_offsets.get(path, set())
            for literal in info.literals:
                if literal.value in readers and literal.start_byte not in skipped:
                    producers.setdefault(literal.value, set()).add(literal.owner_id)
        created = 0
        for value in sorted(readers):
            reader_owners = {read.owner_id for _, read in readers[value]}
            produced = sorted(producers.get(value, set()) - reader_owners)
            if not produced:
                continue
            if created >= _MAX_VALUE_NODES:
                break
            info, first = readers[value][0]
            node = graph.add_node(
                Node(
                    kind="value",
                    path=info.path,
                    name=value,
                    qualified_name=f"value:{value}",
                    start_line=first.line,
                    end_line=first.line,
                    language=info.language,
                    metadata={
                        "reader_count": len(reader_owners),
                        "producer_count": len(produced),
                    },
                )
            )
            created += 1
            for owner in sorted(reader_owners):
                graph.add_edge(Edge(source=owner, target=node.id, kind="usage"))
            for owner in produced[:_MAX_VALUE_PRODUCERS]:
                graph.add_edge(Edge(source=node.id, target=owner, kind="usage"))

    @classmethod
    def _callee_name(cls, info: _FileInfo, call: Any) -> str:
        function = call.child_by_field_name("function")
        return "" if function is None else cls._text(info, function)

    def _wrapped_function(self, info: _FileInfo, value: Any, depth: int = 0) -> bool:
        if value.type != "call_expression" or depth > 2:
            return False
        if self._callee_name(info, value).split(".")[-1] not in _FUNCTION_WRAPPERS:
            return False
        arguments = value.child_by_field_name("arguments")
        first = arguments.named_children[0] if arguments and arguments.named_children else None
        if first is None:
            return False
        return first.type in _FUNCTION_VALUES or self._wrapped_function(info, first, depth + 1)

    def _is_hook_call(self, info: _FileInfo, call: Any) -> bool:
        return bool(_HOOK_CALL.match(self._callee_name(info, call)))

    def _node_name(self, info: _FileInfo, node: Any) -> str | None:
        name = node.child_by_field_name("name")
        return None if name is None else self._text(info, name)

    def _base_names(self, info: _FileInfo, node: Any) -> list[str]:
        if info.language == "python":
            superclasses = node.child_by_field_name("superclasses")
            if superclasses is None:
                return []
            return [
                value
                for value in _IDENTIFIER.findall(self._text(info, superclasses))
                if value not in {"metaclass"}
            ]
        header = self._text(info, node).split("{", 1)[0]
        bases: list[str] = []
        for match in re.finditer(r"\b(?:extends|implements)\s+([^<{]+)", header):
            for value in match.group(1).split(","):
                candidate = value.strip().split("<", 1)[0].strip()
                if _IDENTIFIER.fullmatch(candidate):
                    bases.append(candidate)
        return bases

    @staticmethod
    def _python_imports(text: str) -> list[_Import]:
        compact = " ".join(text.replace("(", " ").replace(")", " ").split())
        from_match = _PY_FROM_IMPORT.match(compact)
        if from_match:
            symbols: dict[str, str] = {}
            for item in from_match.group(2).split(","):
                parts = item.strip().split(" as ")
                original = parts[0].strip()
                if original != "*":
                    symbols[parts[-1].strip()] = original
            return [_Import(module=from_match.group(1), symbols=symbols)]
        import_match = _PY_IMPORT.match(compact)
        if not import_match:
            return []
        imports: list[_Import] = []
        for item in import_match.group(1).split(","):
            parts = item.strip().split(" as ")
            module = parts[0].strip()
            namespace = parts[-1].strip() if len(parts) > 1 else module.split(".")[0]
            imports.append(_Import(module=module, namespace=namespace))
        return imports

    @staticmethod
    def _typescript_imports(text: str) -> list[_Import]:
        source_match = _TS_IMPORT_SOURCE.search(text)
        if source_match is None:
            return []
        symbols: dict[str, str] = {}
        named = _TS_NAMED_IMPORT.search(text)
        if named:
            for item in named.group(1).split(","):
                parts = re.split(r"\s+as\s+", item.strip())
                if parts and parts[0]:
                    symbols[parts[-1]] = parts[0]
        namespace_match = _TS_NAMESPACE_IMPORT.search(text)
        default_match = _TS_DEFAULT_IMPORT.search(text)
        if default_match and not text.lstrip().startswith("import {"):
            symbols[default_match.group(1)] = "default"
        return [
            _Import(
                module=source_match.group(1),
                symbols=symbols,
                namespace=namespace_match.group(1) if namespace_match else None,
            )
        ]

    def _resolve_relationships(
        self,
        graph: DependencyGraph,
        files: Mapping[str, _FileInfo],
        indexed_paths: set[str],
    ) -> None:
        symbols_by_path: dict[str, list[Node]] = {
            path: [node for node in graph.query_nodes(path=path) if node.kind != "file"]
            for path in files
        }
        for path, info in files.items():
            imported_symbols: dict[str, Node] = {}
            namespaces: dict[str, str] = {}
            for imported in info.imports:
                target_path = self._resolve_import(
                    path, imported.module, info.language, indexed_paths
                )
                if target_path is None or target_path not in files:
                    continue
                target_file = graph.query_nodes(path=target_path, kind="file")[0]
                graph.add_edge(Edge(source=info.file_id, target=target_file.id, kind="import"))
                if imported.namespace:
                    namespaces[imported.namespace] = target_path
                for local, original in imported.symbols.items():
                    target = self._find_symbol(symbols_by_path[target_path], original)
                    if target is not None:
                        imported_symbols[local] = target

            local_symbols = symbols_by_path[path]
            for reference in info.calls:
                target = self._resolve_reference(
                    reference.value, local_symbols, imported_symbols, namespaces, symbols_by_path
                )
                if target is not None and reference.owner_id != target.id:
                    graph.add_edge(Edge(source=reference.owner_id, target=target.id, kind="call"))
            for reference in info.bases:
                target = self._resolve_reference(
                    reference.value, local_symbols, imported_symbols, namespaces, symbols_by_path
                )
                if (
                    target is not None
                    and target.kind == "class"
                    and reference.owner_id != target.id
                ):
                    graph.add_edge(
                        Edge(source=reference.owner_id, target=target.id, kind="inheritance")
                    )

    @staticmethod
    def _find_symbol(symbols: list[Node], name: str) -> Node | None:
        exact = [node for node in symbols if node.qualified_name == name]
        candidates = exact or [node for node in symbols if node.name == name]
        if not candidates:
            return None
        return sorted(candidates, key=lambda node: (node.start_line, node.id))[0]

    def _resolve_reference(
        self,
        raw_value: str,
        local_symbols: list[Node],
        imported_symbols: Mapping[str, Node],
        namespaces: Mapping[str, str],
        symbols_by_path: Mapping[str, list[Node]],
    ) -> Node | None:
        value = raw_value.strip()
        if not _IDENTIFIER.fullmatch(value):
            return None
        if value in imported_symbols:
            return imported_symbols[value]
        if "." in value:
            namespace, rest = value.split(".", 1)
            if namespace in namespaces:
                return self._find_symbol(symbols_by_path[namespaces[namespace]], rest)
        return self._find_symbol(local_symbols, value)

    @staticmethod
    def _resolve_import(
        source_path: str,
        module: str,
        language: str,
        indexed_paths: set[str],
    ) -> str | None:
        parent = PurePosixPath(source_path).parent
        if language == "python":
            leading = len(module) - len(module.lstrip("."))
            remainder = module.lstrip(".").replace(".", "/")
            base = parent
            for _ in range(max(0, leading - 1)):
                base = base.parent
            module_path = base / remainder if leading else PurePosixPath(remainder)
            candidates = [f"{module_path}.py", str(module_path / "__init__.py")]
        else:
            if not module.startswith("."):
                return None
            # PurePosixPath keeps "..", so "a/../b" would never match an indexed path.
            joined = posixpath.normpath(str(parent / module))
            if joined == ".." or joined.startswith("../"):
                return None
            module_path = PurePosixPath(joined)
            candidates = [
                str(module_path),
                *(f"{module_path}{suffix}" for suffix in (".js", ".jsx", ".ts", ".tsx")),
                *(
                    str(module_path / f"index{suffix}")
                    for suffix in (".js", ".jsx", ".ts", ".tsx")
                ),
            ]
        return next((candidate for candidate in candidates if candidate in indexed_paths), None)


Indexer = GraphIndexer


def index_sources(sources: Mapping[str, str]) -> DependencyGraph:
    return GraphIndexer().index(sources)
